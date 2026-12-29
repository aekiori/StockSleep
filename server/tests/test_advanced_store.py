"""Engine checks against an isolated SQLite store. All prints are synthetic."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import date
from decimal import localcontext

import pytest
from pydantic import ValidationError

from stocksleep.kis_catalog import session_anchors
from stocksleep.kis_protocol import parse_print
from stocksleep.models import MAX_MARKET_MS, RuleWrite, TradeTick, fcm_data
from stocksleep.sender import OutboxDispatcher
from stocksleep.store import Conflict, Store

from conftest import RecordingSender, rule


BASE = dict(symbol="AAPL", version=1, activation_id="one", enabled=True)
PEER = dict(peer_symbol="QQQ", peer_direction="rise", peer_percent="2")


def target(**options):
    return RuleWrite(**BASE, target_price="100", direction="gte", options=options)


def move(direction="rise", anchor="activation", **options):
    settings = {"anchor": anchor, **options} if anchor else options
    body = {} if anchor else {"window_minutes": 5}
    return RuleWrite(**BASE, direction=direction, change_percent="5", options=settings, **body)


def trade(store, key, price, *, symbol="AAPL", at=None, source="explicit_test", **extra):
    when = store.clock() if at is None else at
    tick = TradeTick(symbol, price, when * 1_000_000, source, key, is_test=source == "explicit_test", **extra)
    return store.ingest(tick, 60_000 if tick.is_test else 300_000)


@pytest.mark.parametrize("options", [
    None, {"anchor": "activation"}, {"unknown": "x"}, {"action": None}, {"action": "ring"},
    {"volume_multiple": 1.5}, {"volume_multiple": "0"}, {"volume_multiple": "1e2"},
    {"hold_seconds": True}, {"hold_seconds": 0}, {"hold_seconds": 3601}, {"hold_seconds": "2"},
    {"hold_seconds": 1.0}, {"peer_symbol": "AAPL"}, {"peer_percent": "1"},
    {**PEER, "peer_symbol": "AAPL"}, {**PEER, "peer_symbol": "qqq"}, {**PEER, "peer_direction": "gte"},
    {**PEER, "peer_direction": "fall", "peer_percent": "100"}, {**PEER, "peer_percent": "0.0"},
    {"start_at": 0}, {"end_at": 100}, {"start_at": 6, "end_at": 6}, {"start_at": 2, "end_at": 1},
    {"start_at": -1, "end_at": 100}, {"start_at": True, "end_at": 100},
    {"start_at": 0, "end_at": MAX_MARKET_MS + 1}, {"start_at": 0, "end_at": 2**63 - 1},
])
def test_invalid_options(options):
    with pytest.raises(ValidationError):
        RuleWrite(**BASE, target_price="10", direction="lte", options=options)


@pytest.mark.parametrize("fields", [
    {"options": {"anchor": "activation"}, "window_minutes": 1},
    {"options": {"anchor": "open_gap"}, "window_minutes": None},
    {"options": {"anchor": "open_gap", "volume_multiple": "1"}},
    {"options": {"anchor": "unknown"}}, {"options": {"action": "notify"}},
    {"options": {"hold_seconds": 4}, "window_minutes": 5},
    {"options": {"anchor": "activation", "hold_seconds": 2}},
])
def test_movement_and_target_options_do_not_mix(fields):
    with pytest.raises(ValidationError):
        RuleWrite(**BASE, direction="rise", change_percent="1", **fields)


def test_omitted_options_are_the_same_legacy_request(store, clock):
    request = rule()
    with_empty = RuleWrite(**request.model_dump(), options={})
    assert request.model_dump_json() == with_empty.model_dump_json()
    assert "options" not in with_empty.model_dump()
    accepted = store.write_rule("legacy", request)
    assert store.check_write("legacy", with_empty) == accepted
    old, = trade(store, "a", "99")
    for obj in (accepted, old, fcm_data(old)):
        assert not {"options", "evidence"} & obj.keys()


@pytest.mark.parametrize("direction,first,extreme,trigger", [
    ("rise", "103", "100", "105"), ("fall", "97", "100", "95"),
])
def test_trail_tracks_extreme_beyond_rolling_window_and_one_shot(store, clock, direction, first, extreme, trigger):
    request = move(direction)
    row = store.write_rule("trail", request)
    assert row["options"] == {"anchor": "activation"} and "window_minutes" not in row
    assert trade(store, "one", first) == []
    clock.advance()
    stamp = clock()
    assert trade(store, "two", extreme) == []
    clock.advance(6_000_000)
    event, = trade(store, "three", trigger)
    assert event["reference_price"] == extreme and event["reference_market_event_time"] == stamp
    assert event["trigger_price"] == trigger
    data = fcm_data(event)
    assert "evidence" not in data and "window_minutes" not in data
    assert data["options"] == '{"anchor":"activation"}'
    assert store.write_rule("trail", request)["triggered"]
    assert trade(store, "four", trigger) == []


@pytest.mark.parametrize("boundary", ["reset", "new_day", "restart", "edit"])
def test_trailing_state_cannot_bridge_continuity_breaks(store, clock, boundary):
    store.write_rule("trail", move())
    trade(store, "start", "100")
    if boundary == "reset":
        store.reset_movement_history({"AAPL"})
    elif boundary == "new_day":
        clock.advance(86_400_000)
    elif boundary == "restart":
        store = Store(store.database, store.device_id, clock)
        store.initialize()
    else:
        store.write_rule("trail", RuleWrite(**{**move().model_dump(), "version": 2, "activation_id": "new"}))
    assert trade(store, "new", "108") == []
    event, = trade(store, "next", "114")
    assert event["reference_price"] == "108"


def test_half_open_window_excludes_prestart_baselines_and_end(store, clock):
    start, end = clock() + 1, clock() + 5000
    options = dict(start_at=start, end_at=end)
    store.write_rule("m", move(**options))
    store.write_rule("h", target(**options, hold_seconds=5))
    assert store.active_symbols() == {"AAPL"}
    assert trade(store, "before", "1") == []
    clock.advance(1)
    assert trade(store, "start", "100") == []
    clock.advance(4998)
    event, = trade(store, "before-end", "105")
    assert event["reference_market_event_time"] == start
    clock.advance(1)
    assert trade(store, "end", "106") == []
    assert not store.active_symbols() and not store.get_rule("h")["triggered"]


def test_restart_hold_on_violation_and_gap_never_fire_from_clock_alone(store, clock):
    store.write_rule("hold", target(hold_seconds=10))
    for i, price in enumerate(["100", "99", "101"]):
        assert trade(store, str(i), price) == []
        clock.advance(9000)
    store.reset_movement_history({"AAPL"})
    clock.advance(60000)
    store.maintain()
    assert store.claim_delivery() == []
    start = clock()
    assert trade(store, "after", "100") == []
    clock.advance(9999)
    assert trade(store, "near", "110") == []
    clock.advance(1)
    event, = trade(store, "hit", "100")
    assert event["evidence"] == {"hold_started_at": start}
    assert store.retract("explicit_test", ["after"], "AAPL", start * 1_000_000, "cancelled") == 1
    assert store.claim_delivery() == []


@pytest.mark.parametrize("multiple,hit", [("2", True), ("2.000000000001", False)])
def test_two_complete_disjoint_volume_intervals_and_exact_ratio(store, clock, multiple, hit):
    with localcontext() as ctx:
        ctx.prec = 3
        store.write_rule("v", target(volume_multiple=multiple))
        t = clock()
        for i, (offset, shares) in enumerate([(0, 9000), (1, 20), (300000, 30), (300001, 10), (599999, 50)]):
            clock.value = t + offset
            assert trade(store, str(i), "101", volume=shares) == []
        clock.advance(1)
        events = trade(store, "complete", "100", volume=40)
        assert bool(events) == hit
        if hit:
            assert events[0]["evidence"] == {"volume_now": 100, "volume_before": 50}


@pytest.mark.parametrize("break_type", ["no_prior_volume", "missing", "reset", "retracted"])
def test_volume_requires_observed_coverage_and_positive_denominator(store, clock, break_type):
    store.write_rule("v", target(volume_multiple="1"))
    trade(store, "first", "80", volume=10)
    clock.advance(300000)
    if break_type != "no_prior_volume":
        trade(store, "mid", "90", volume=10)
    clock.advance(1)
    if break_type == "missing":
        trade(store, "missing", "90")
    if break_type == "reset":
        store.reset_movement_history({"AAPL"})
    if break_type == "retracted":
        store.retract("explicit_test", ["mid"], "AAPL", clock() * 1_000_000, "corrected")
    clock.advance(299999)
    assert trade(store, "end", "110", volume=100) == []


@pytest.mark.parametrize("key,affected", [
    ("excluded", 0), ("before", 1), ("current", 1), ("later", 0), ("unseen", 0),
])
def test_volume_corrections_respect_interval_and_admission_order_after_cleanup(store, clock, key, affected):
    store.write_rule("v", target(volume_multiple="2"))
    trade(store, "excluded", "90", volume=10)
    clock.advance(300_000)
    trade(store, "before", "99", volume=10)
    clock.advance(300_000)
    trade(store, "current", "99", volume=19)
    event, = trade(store, "hit", "100", volume=1)
    assert not trade(store, "later", "101", volume=11)
    claim, = store.claim_delivery()
    store.maintain()
    with sqlite3.connect(store.database) as conn:
        assert conn.execute("SELECT count(*) FROM condition_samples").fetchone()[0] == 0
    assert store.retract("explicit_test", [key], "AAPL", clock() * 1_000_000, "cancelled") == affected
    assert store.can_send(claim["event"]["event_id"]) == (not affected)
    assert store.get_rule("v")["triggered_event_id"] == event["event_id"]


def test_peer_uses_latest_not_any_hit_no_lookahead_and_same_time_order(store, clock):
    store.write_rule("watch", target(**PEER))
    assert store.active_symbols() == {"AAPL", "QQQ"}
    assert store.feed_symbols() == {"AAPL", "QQQ"}
    assert trade(store, "low", "100", symbol="QQQ") == []
    assert trade(store, "high", "120", symbol="QQQ") == []
    assert trade(store, "latest", "101", symbol="QQQ") == []
    assert trade(store, "a", "100") == []
    assert trade(store, "good", "102", symbol="QQQ") == []
    assert trade(store, "future", "99", symbol="QQQ", at=clock() + 1) == []
    event, = trade(store, "b", "105")
    assert event["evidence"] == dict(peer_price="102", peer_reference_price="100",
                                     peer_at=clock(), peer_reference_at=clock())
    assert store.active_symbols() == set()
    store.maintain()
    assert store.retract("explicit_test", ["low"], "QQQ", clock() * 1_000_000, "corrected") == 1
    assert store.outbox_summary()["counts"] == {"retracted": 1}


@pytest.mark.parametrize("lag,span,hit", [(5000, 300000, True), (5001, 300000, False), (0, 300001, False)])
def test_fresh_peer_and_five_minute_inclusive_window(store, clock, lag, span, hit):
    store.write_rule("watch", target(**{**PEER, "peer_direction": "fall"}))
    trade(store, "base", "100", symbol="QQQ")
    clock.advance(span)
    trade(store, "low", "98", symbol="QQQ")
    clock.advance(lag)
    assert bool(trade(store, "a", "105")) == hit


@pytest.mark.parametrize("gap", ["AAPL", "QQQ"])
def test_peer_and_primary_history_are_both_reset_on_dependency_gap(store, clock, gap):
    store.write_rule("m", move(**PEER))
    trade(store, "base", "100")
    trade(store, "peer", "100", symbol="QQQ")
    store.reset_movement_history({gap})
    trade(store, "peer2", "102", symbol="QQQ")
    assert trade(store, "new", "105") == []
    assert trade(store, "peer3", "105", symbol="QQQ") == []
    event, = trade(store, "hit", "111")
    assert event["reference_price"] == "105" and event["evidence"]["peer_reference_price"] == "102"


def test_blocked_movement_still_enters_window_and_peer_updates_never_fire_primary(store, clock):
    store.write_rule("m", move(anchor=None, **PEER))
    trade(store, "old", "100")
    clock.advance(1000)
    assert trade(store, "blocked", "105") == []
    clock.advance(299001)
    for key, price in [("a", "100"), ("b", "102")]:
        assert trade(store, key, price, symbol="QQQ") == []
    event, = trade(store, "hit", "111")
    assert event["reference_price"] == "105"


def test_three_actions_once_same_tick_no_record_delivery_even_after_restart(store, clock):
    wakes = []
    store.on_events_committed = lambda: wakes.append(clock())
    for name, body in [("stage-a", target(action="notify")), ("stage-b", target()), ("silent", target(action="record"))]:
        store.write_rule(name, body)
    events = trade(store, "hit", "100")
    assert len(events) == 3 and wakes == [clock()]
    assert store.outbox_summary()["counts"] == {"pending": 2}
    assert store.get_rule("silent")["triggered"] and not store.get_rule("silent")["enabled"]
    restarted = Store(store.database, store.device_id, clock)
    restarted.initialize()
    assert restarted.get_rule("silent")["triggered"]
    restarted.register_device("fixture")
    sender = RecordingSender()
    assert asyncio.run(OutboxDispatcher(restarted, sender).dispatch_once()) == 2
    deliveries = {message["rule_id"]: message for message in sender.messages}
    assert set(deliveries) == {"stage-a", "stage-b"}
    assert "options" not in deliveries["stage-b"]
    assert json.loads(deliveries["stage-a"]["options"]) == {"action": "notify"}
    assert trade(restarted, "again", "101") == []


def test_record_only_has_no_wake_or_outbox_even_after_edit(store, clock):
    store.on_events_committed = lambda: pytest.fail("No record-only dispatch")
    store.write_rule("watch", target(action="record"))
    event, = trade(store, "first", "100")
    assert store.event(event["event_id"])["options"]["action"] == "record"
    store.write_rule("watch", rule(activation="next", version=2))
    assert store.outbox_summary()["counts"] == {}
    assert store.claim_delivery() == []


def test_rule_and_tick_hooks_are_transactional_and_retries_do_not_rejournal(store, clock):
    with sqlite3.connect(store.database) as conn:
        conn.execute("CREATE TABLE log(kind,identity,stamp)")

    def changed(c, name, body, now):
        assert c.in_transaction
        c.execute("INSERT INTO log VALUES ('rule',?,?)", (name, now))
        if body.version == 2:
            raise RuntimeError("rule hook rollback")

    def admitted(c, tick, now):
        assert c.in_transaction
        c.execute("INSERT INTO log VALUES ('tick',?,?)", (tick.trade_key, now))
        assert c.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        if tick.price == "777":
            raise RuntimeError("tick hook rollback")

    store.on_rule, store.on_trade = changed, admitted
    body = target(**PEER)
    store.write_rule("m", body)
    store.write_rule("m", body)
    with pytest.raises(Conflict):
        store.write_rule("m", target(action="notify"))
    with pytest.raises(RuntimeError, match="rule hook"):
        store.write_rule("m", rule(activation="off", version=2, enabled=False))
    assert store.get_rule("m")["enabled"]
    with pytest.raises(RuntimeError, match="tick hook"):
        trade(store, "base", "777", symbol="QQQ")
    trade(store, "base", "100", symbol="QQQ")
    trade(store, "base", "99", symbol="QQQ")
    trade(store, "late", "99", symbol="QQQ", at=clock() - 1)
    trade(store, "peak", "102", symbol="QQQ")
    event, = trade(store, "hit", "100")
    assert event["evidence"]["peer_reference_price"] == "100"
    with sqlite3.connect(store.database) as conn:
        assert conn.execute("SELECT kind,identity FROM log ORDER BY rowid").fetchall() == [
            ("rule", "m"), ("tick", "base"), ("tick", "peak"), ("tick", "hit")]


@pytest.mark.parametrize("daily_close", [None, "100"])
def test_kis_opening_requires_calendar_close_and_uses_open_instead_of_latest(store, clock, daily_close):
    # Friday 09:30 ET. The realtime change basis alone cannot prove the
    # previous session's close. Supply a synthetic daily close at the Store
    # boundary in the positive case. KIS integration tests cover its lookup.
    start, prior = session_anchors(date(2026, 10, 2))
    clock.value = start
    store.write_rule("gap", move(anchor="open_gap"))
    fields = ["DNASAAPL", "AAPL", "4", "20261002", "20261002", "093000", "20261002", "223000",
              "105", "106", "100", "102", "2", "2", "2.00", "0", "0", "0", "0", "10", "10",
              "0", "0", "0", "0", "2"]
    item = parse_print(fields)
    assert item.tick.previous_close is None and item.tick.previous_close_at is None
    if daily_close is None:
        assert store.ingest(item.tick, 300_000) == []
        return
    verified = replace(item.tick, previous_close=daily_close, previous_close_at=prior)
    event, = store.ingest(verified, 300_000)
    assert event["evidence"] == {"open_price": "105", "open_at": start}
    assert event["trigger_price"] == "102" and event["reference_price"] == "100"
    assert event["reference_market_event_time"] == prior and "window_minutes" not in event


@pytest.mark.parametrize("reason", ["late", "missing", "wrong_close", "arbitrary_time", "second", "before_arm"])
def test_opening_never_uses_midday_repeat_or_untrusted_anchor(store, clock, reason):
    start, prior = session_anchors(date(2026, 10, 2))
    clock.value = start + int(reason == "before_arm")
    store.write_rule("gap", move(anchor="open_gap"))
    fields = dict(open_at=start, previous_close_at=prior, previous_close="100", open_price="108")
    if reason == "late":
        clock.advance(5_000_000)
    if reason == "missing":
        fields["previous_close"] = None
    if reason == "wrong_close":
        fields["previous_close_at"] = prior - 1
    if reason == "arbitrary_time":
        fields["open_at"] = clock.advance(3_600_000)
    if reason == "second":
        trade(store, "bad", "100")
    assert trade(store, "hit", "108", **fields) == []


@pytest.mark.parametrize("offset,expected", [(0, True), (5_000_000_000, True), (5_000_000_001, False)])
def test_opening_and_peer_may_both_qualify_even_at_identical_timestamps(store, clock, offset, expected):
    start, prior = session_anchors(date(2026, 10, 2))
    clock.value = start
    store.write_rule("gap", move(anchor="open_gap", **PEER))
    # Keep the peer less than a millisecond old in every case so that only
    # the opening deadline can explain the 5s + 1ns rejection.
    peer_at = clock.advance(offset // 1_000_000)
    assert not trade(store, "low", "100", symbol="QQQ")
    assert not trade(store, "high", "102", symbol="QQQ")
    clock.advance(int(bool(offset % 1_000_000)))
    first = TradeTick("AAPL", "95", start * 1_000_000 + offset, "explicit_test", "first", True,
                      open_price="105", previous_close="100", open_at=start, previous_close_at=prior)
    events = store.ingest(first, 60_000)
    assert bool(events) == expected
    if expected:
        assert events[0]["evidence"] == dict(open_price="105", open_at=start, peer_price="102",
                                             peer_reference_price="100", peer_reference_at=peer_at, peer_at=peer_at)


@pytest.mark.parametrize("boundary", ["gap", "restart", "new_rule"])
def test_first_open_is_per_source_symbol_and_session_even_after_reset(store, clock, boundary):
    # Monday after Thanksgiving and the preceding Friday's shortened session.
    start, prior = session_anchors(date(2026, 11, 30))
    assert prior == 1795802400000  # Friday 13:00 ET
    clock.value = start
    request = move(anchor="open_gap")
    store.write_rule("gap", request)
    assert trade(store, "without-basis", "105") == []
    if boundary == "restart":
        store = Store(store.database, store.device_id, clock)
        store.initialize()
    elif boundary == "gap":
        store.reset_movement_history({"AAPL"})
    else:
        store.write_rule("gap", RuleWrite(**{**request.model_dump(), "version": 2, "activation_id": "fresh"}))
    assert trade(store, "too-late", "105", open_price="105", open_at=start,
                 previous_close="100", previous_close_at=prior) == []
    tomorrow, prev = session_anchors(date(2026, 12, 1))
    clock.value = tomorrow
    event, = trade(store, "tomorrow", "105", open_price="105", open_at=tomorrow,
                   previous_close="100", previous_close_at=prev)
    assert event["reference_market_event_time"] == prev
