"""Real SQLite transactions with synthetic trades and a deterministic clock."""
from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from conftest import rule, tick
from stocksleep import storage_rules
from stocksleep.models import RuleWrite
from stocksleep.store import Conflict, DeliveryUnavailable, NotFound, Store


def configured(*, options=None, **kw):
    return RuleWrite(**rule(**kw).model_dump(), options=options or {})


def record(**kw):
    return configured(options={"action": "record"}, **kw)


def scheduled(start, end, action=None, **kw):
    options = {"start_at": start, "end_at": end}
    if action:
        options["action"] = action
    return configured(options=options, **kw)


@pytest.fixture(params=["short", "reused"])
def database(store, request):
    if request.param == "reused":
        store.start_live_io()
    try:
        yield store
    finally:
        store.stop_live_io()


def test_empty_disabled_deleted_and_already_consumed(database, clock):
    s = database
    assert s.record_only() is False and s.record_only(allow_empty=True) is True
    s.write_rule("off", rule(enabled=False))
    s.write_rule("deleted", rule(enabled=False, deleted=True))
    assert not s.record_only() and s.record_only(allow_empty=True)
    s.write_rule("silent", record())
    assert s.record_only() and s.record_only(allow_empty=True)
    assert s.ingest(tick(clock, "100"), 60_000, require_record_only=True)
    assert not s.record_only() and s.record_only(allow_empty=True)
    # A journal-only session can continue after all activations have fired.
    seen = []
    s.on_trade = lambda conn, item, now: seen.append(item.trade_key)
    assert not s.ingest(tick(clock, "10", "journal-only"), 60_000, require_record_only=True)
    assert seen == ["journal-only"] and not s.claim_delivery()


@pytest.mark.parametrize("action", [None, "notify", "record"])
def test_time_boundaries_and_subscription_preparation(database, clock, action):
    s = database
    opening = clock() + 1
    body = scheduled(opening, opening + 10, action)
    body = RuleWrite(**{**body.model_dump(), "options": {
        **body.options, "peer_symbol": "QQQ", "peer_direction": "fall", "peer_percent": "2"}})
    s.write_rule("tomorrow", body)
    assert s.active_symbols() == s.feed_symbols() == {"AAPL", "QQQ"}
    assert not s.record_only() and s.record_only(allow_empty=True)
    for when in (opening, opening + 9):
        clock.value = when
        assert s.record_only() == s.record_only(allow_empty=True) == (action == "record")
    clock.value = opening + 10
    assert not s.active_symbols() and not s.record_only() and s.record_only(allow_empty=True)
    assert s.get_rule("tomorrow")["enabled"]


@pytest.mark.parametrize("action", [None, "notify"])
@pytest.mark.parametrize("timing", ["active", "delayed", "now-only", "future-print"])
def test_guard_blocks_each_clock_across_symbols_and_leaves_no_trace(database, clock, action, timing):
    s = database
    start = clock() + 1_000
    end = start + 5_000
    s.write_rule("ring", scheduled(start, end, action, symbol="QQQ"))
    s.write_rule("rec", record())
    now, market = {"active": (start, start), "delayed": (end, end - 1),
                   "now-only": (start, start - 1), "future-print": (start - 1, start)}[timing]
    clock.value = now
    assert s.record_only() == (now < start or now >= end)
    s.on_events_committed = lambda: pytest.fail("blocked trade woke the outbox")
    s.on_trade = lambda *args: pytest.fail("blocked trade reached journal")
    trade = tick(clock, "95", at=market)
    with pytest.raises(DeliveryUnavailable, match="delivery_not_ready"):
        s.ingest(trade, 300_000, require_record_only=True, only_rule_id="rec")
    with s._connection() as conn:
        assert not conn.in_transaction
        for table in ("watermarks", "observed_trades", "events", "outbox", "condition_windows", "movement_windows"):
            assert not conn.execute("SELECT 1 FROM " + table).fetchall()
    assert all(r["enabled"] and not r["triggered"] for r in s.rules())
    s.on_trade = None
    s.write_rule("ring", rule(symbol="QQQ", activation="off", enabled=False, version=2))
    event, = s.ingest(trade, 300_000, require_record_only=True)
    assert event["rule_id"] == "rec" and event["market_event_time"] == market
    assert not s.outbox_summary()["counts"]


def test_intervening_window_is_not_a_continuous_span(database, clock):
    s = database
    market = clock()
    s.write_rule("rec", record())
    s.write_rule("paused", scheduled(market + 1, market + 2, symbol="QQQ"))
    clock.advance(2)
    assert s.record_only()
    # Neither endpoint is covered, even though the intervening interval was.
    event, = s.ingest(tick(clock, "100", at=market), 60_000, require_record_only=True)
    assert event["rule_id"] == "rec" and s.get_rule("paused")["enabled"]


def test_prestart_print_is_not_a_baseline_and_delayed_normal_trigger_is_preserved(database, clock):
    s = database
    start = clock() + 10
    s.write_rule("record", record(target="1"))
    s.write_rule("rise", RuleWrite(symbol="AAPL", direction="rise", change_percent="5", window_minutes=5,
                                   version=1, activation_id="now", enabled=True,
                                   options={"start_at": start, "end_at": start + 10}))
    assert s.record_only()
    assert not s.ingest(tick(clock, "1.1", "pre"), 60_000, require_record_only=True)
    clock.value = start
    assert not s.record_only() and not s.ingest(tick(clock, "100", "first"), 60_000)
    clock.value = start + 10
    assert s.record_only()
    delayed = tick(clock, "105", "delayed", at=start + 9)
    with pytest.raises(DeliveryUnavailable):
        s.ingest(delayed, 60_000, require_record_only=True)
    event, = s.ingest(delayed, 60_000)
    assert event["reference_price"] == "100" and event["reference_market_event_time"] == start
    assert event["market_event_time"] == start + 9 and event["detected_at"] == clock()
    assert event == s.claim_delivery()[0]["event"]


def test_legacy_ring_and_other_device_are_distinct(database, clock):
    s = database
    other = Store(s.database, "another-device", clock)
    other.write_rule("foreign", rule())
    s.write_rule("first", record())
    assert s.record_only() and not other.record_only()
    assert [r["rule_id"] for r in s.rules()] == ["first"]
    with pytest.raises(Conflict):
        s.check_write("foreign", rule())
    with pytest.raises(NotFound):
        s.get_rule("foreign")
    s.write_rule("legacy", rule(symbol="QQQ"))
    assert not s.record_only() and not s.record_only(allow_empty=True)
    with pytest.raises(DeliveryUnavailable):
        s.ingest(tick(clock, "1"), 60_000, require_record_only=True)


@pytest.mark.parametrize("action", [None, "notify"])
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_expired_guard_agrees_with_matching_at_registration_boundary(database, clock, action, offset):
    s = database
    base = clock()
    s.write_rule("rec", record())
    registered = clock.advance(1_000)
    s.write_rule("alarm", scheduled(base, base + 2_000, action))
    clock.value = base + 3_000
    assert s.record_only()
    delayed = tick(clock, "95", at=registered + offset)
    if offset < 0:
        event, = s.ingest(delayed, 60_000, require_record_only=True)
        assert event["rule_id"] == "rec" and s.get_rule("alarm")["enabled"]
        assert not s.claim_delivery()
    else:
        with pytest.raises(DeliveryUnavailable):
            s.ingest(delayed, 60_000, require_record_only=True)
        assert not s.claim_delivery() and all(row["enabled"] for row in s.rules())
        # With delivery back, that exact tick can trigger the normal rule.
        assert {e["rule_id"] for e in s.ingest(delayed, 60_000)} == {"rec", "alarm"}
        assert [c["event"]["rule_id"] for c in s.claim_delivery()] == ["alarm"]


@pytest.fixture
def waiting_for_writer(database, monkeypatch):
    # sqlite3 trace runs as the SQL statement starts, before BEGIN acquires
    # the second connection's write lock.
    waiting = threading.Event()
    original = database._connection

    @contextmanager
    def trace_begin():
        with original() as conn:
            conn.set_trace_callback(lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)

    monkeypatch.setattr(database, "_connection", trace_begin)
    return waiting


@pytest.mark.parametrize("registration,end,allowed", [
    (999, 2_000, False), (1_000, 2_000, False), (1_001, 2_000, True),
    (1_500, 2_000, True), (3_000, 2_000, True),
    (1_500, 3_000, True), (1_500, 3_001, False), (3_000, 3_001, False),
])
def test_concurrent_new_rule_checks_registration_only_for_market_time(
    database, clock, waiting_for_writer, registration, end, allowed
):
    s = database
    base = clock()
    s.write_rule("rec", record())
    assert s.record_only()
    waiting_for_writer.clear()
    other = Store(s.database, s.device_id, clock)
    written, release = threading.Event(), threading.Event()

    def before_commit(conn, key, body, now):
        written.set()
        assert release.wait(10)

    other.on_rule = before_commit
    seen = []
    s.on_trade = lambda conn, item, now: seen.append(item.trade_key)
    delayed = tick(clock, "95", at=base + 1_000)
    clock.value = base + registration
    with ThreadPoolExecutor(max_workers=2) as pool:
        change = pool.submit(other.write_rule, "q", scheduled(base, base + end, symbol="QQQ"))
        try:
            assert written.wait(5)
            clock.value = base + 3_000
            pending = pool.submit(s.ingest, delayed, 60_000, require_record_only=True)
            assert waiting_for_writer.wait(5)
        finally:
            release.set()
        assert change.result(timeout=5)["registered_at"] == base + registration
        if allowed:
            event, = pending.result(timeout=5)
            assert event["rule_id"] == "rec" and seen == [delayed.trade_key]
        else:
            with pytest.raises(DeliveryUnavailable):
                pending.result(timeout=5)
            assert s.get_rule("rec")["enabled"] and not seen
    # An accepted record consumes the only eligible activation. A blocked
    # delayed trade leaves it armed. An ongoing normal rule still vetoes both.
    assert s.get_rule("rec")["triggered"] is allowed
    assert s.record_only() == (end <= 3_000 and not allowed)
    assert s.record_only(allow_empty=True) == (end <= 3_000)
    assert s.get_rule("q")["enabled"] and not s.claim_delivery()


def test_stale_preflight_and_time_while_waiting_for_write_lock(database, clock, waiting_for_writer):
    s = database
    s.write_rule("rec", record())
    assert s.record_only()
    s.write_rule("new", rule(symbol="QQQ"))
    with pytest.raises(DeliveryUnavailable):
        s.ingest(tick(clock, "100"), 60_000, require_record_only=True)
    start = clock() + 1
    s.write_rule("new", scheduled(start, start + 1, symbol="QQQ", activation="future", version=2))
    assert s.record_only()
    waiting_for_writer.clear()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with sqlite3.connect(s.database, isolation_level=None) as competitor:
            competitor.execute("BEGIN IMMEDIATE")
            pending = pool.submit(s.ingest, tick(clock, "100"), 60_000, require_record_only=True)
            assert waiting_for_writer.wait(3)
            clock.value = start
            competitor.execute("COMMIT")
        competitor.close()
        with pytest.raises(DeliveryUnavailable):
            pending.result(timeout=3)
    assert not s.get_rule("rec")["triggered"]


def test_rule_list_and_eligibility_use_one_query_each(database, clock, monkeypatch):
    s = database
    s.write_rule("a", record())
    s.write_rule("b", record())
    old, = s.ingest(tick(clock, "100"), 60_000, only_rule_id="b")
    s.write_rule("b", record(version=2, activation="fresh"))
    event, = s.ingest(tick(clock, "100", "next"), 60_000, only_rule_id="a")
    for i in range(48):
        s.write_rule(f"c{i:02d}", rule(enabled=False, deleted=i == 0))
    expected = [s.get_rule(k) for k in ("a", "b", *(f"c{i:02d}" for i in range(48)))]
    statements = []
    original = s._connection

    @contextmanager
    def trace():
        with original() as conn:
            conn.set_trace_callback(statements.append)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)

    monkeypatch.setattr(s, "_connection", trace)
    rows = s.rules()
    assert len(statements) == 1 and rows == expected
    assert rows[0]["triggered_event_id"] == event["event_id"]
    assert rows[1]["triggered_event_id"] is None and old["event_id"] != event["event_id"]
    for ids in (["a"], ["not-here"], [r["rule_id"] for r in reversed(expected[:32])]):
        statements.clear()
        assert s.rules_for(ids) == [r for r in expected if r["rule_id"] in ids]
        assert len(statements) == 1 and "JOIN activations" in statements[0] and "r.rule_id IN (" in statements[0]
    statements.clear()
    assert s.rules_for([]) == [] and not statements
    statements.clear()
    assert s.record_only() and len(statements) == 1
    assert "fired_event_id" not in statements[0] and "requested_json" in statements[0]


def test_requested_rule_snapshots_are_local_and_bound_as_values(database, clock):
    s = database
    other = Store(s.database, "second-device", clock)
    other.write_rule("foreign", rule())
    s.write_rule("Z", record())
    s.write_rule("unrequested", rule())
    clock.advance(1)
    s.write_rule("a", rule(enabled=False))
    s.write_rule("deleted", rule(enabled=False, deleted=True))
    event, = s.ingest(tick(clock, "100"), 60_000, only_rule_id="Z")
    ids = ["deleted", "a", "foreign", "Z", "Z", "missing", "z", "a') OR 1=1 --"]
    rows = s.rules_for(ids)
    assert rows == [r for r in s.rules() if r["rule_id"] in ids]
    assert [r["rule_id"] for r in rows] == ["Z", "a", "deleted"]
    assert rows[0]["options"] == {"action": "record"} and rows[0]["triggered_event_id"] == event["event_id"]
    assert rows[2]["deleted"] and not rows[1]["enabled"]
    assert s.rules_for(["foreign", "z", "missing"]) == []
    assert other.rules_for(ids) == [other.get_rule("foreign")]


def test_requested_rules_share_one_snapshot_during_concurrent_rearm(database, clock, monkeypatch):
    s = database
    other = Store(s.database, s.device_id, clock)
    s.write_rule("a", rule())
    s.write_rule("b", record())
    fired, = s.ingest(tick(clock, "100"), 60_000, only_rule_id="b")
    before = s.rules()
    original = storage_rules._rule
    changed = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        def decode(row):
            # A separate SQLite writer commits after the first row is read.
            if row["rule_id"] == "a" and not changed.is_set():
                changed.set()
                body = record(version=2, activation="rearmed")
                pool.submit(other.write_rule, "b", body).result(timeout=5)
            return original(row)

        monkeypatch.setattr(storage_rules, "_rule", decode)
        page = s.rules_for(["b", "a"])
    assert changed.is_set() and page == before
    assert page[1]["triggered_event_id"] == fired["event_id"]
    updated, = s.rules_for(["b"])
    assert updated["version"] == 2 and updated["enabled"] and not updated["triggered"]
