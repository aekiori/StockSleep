"""Synthetic confirmed KIS streams and isolated SQLite. No network or delivery."""
import asyncio
from datetime import date
import threading

import pytest

from conftest import rule, tick
from stocksleep.models import RuleWrite
from stocksleep.night_calendar import bounds
from stocksleep.night_history import History
from stocksleep.night_replay import simulate
from stocksleep.night_report import report
from test_night_integration import command, frame, setup


OPEN, CLOSE = bounds(date(2026, 12, 29))
PREVIOUS = bounds(date(2026, 12, 28))[1] - 1000
WINDOW = {"action": "record", "start_at": OPEN, "end_at": OPEN + 10_000}
PEER = {"peer_symbol": "QQQ", "peer_direction": "rise", "peer_percent": "1"}


@pytest.fixture
def runtime(store, clock):
    clock.value = PREVIOUS - 1000
    instance, client = setup(store, clock)
    try:
        yield instance
    finally:
        instance.night.close()
        asyncio.run(client.aclose())


def advance(runtime, at):
    runtime.clock.value = runtime.feed.last_message_at = runtime.catalog.assets_fetched_at = at


def trade(runtime, symbol, price, total, at, *, seen=None):
    advance(runtime, at if seen is None else seen)
    return runtime.feed.process_frame(frame(lambda: at, symbol, price, total))


def start(runtime, *, peer=False):
    condition = (dict(direction="rise", window_minutes=5, change_percent="3", options={**WINDOW, **PEER})
                 if peer else dict(direction="gte", target_price="105", options=WINDOW))
    watch = RuleWrite(symbol="AAPL", version=1, activation_id="active", enabled=True, **condition)
    runtime.store.write_rule("watch", watch)
    advance(runtime, OPEN - 1000)
    command(runtime, "start", session_id="night")
    advance(runtime, OPEN)
    runtime.night.history.pulse(runtime.feed.subscribed_at)
    return watch


def compare(runtime, watch):
    advance(runtime, OPEN + 10_000)
    runtime.night.history.pulse(runtime.feed.subscribed_at)
    command(runtime, "stop", session_id="night")
    morning = command(runtime, "report")
    row = next(r for r in morning["rules"] if r["rule_id"] == "watch")
    assert not morning["journal_error"] and not runtime.store.outbox_summary()["counts"]
    advance(runtime, CLOSE + 1)
    preview = simulate(runtime.night.history, watch, 1, threading.Event())["days"][0]
    return row, morning["gaps"], preview


@pytest.mark.parametrize("previous_primary", [False, True])
@pytest.mark.parametrize("previous_peer", [False, True])
@pytest.mark.parametrize("peer_first", [False, True])
def test_new_day_keeps_the_other_symbols_new_reference(
        runtime, previous_primary, previous_peer, peer_first):
    # An always-active recording lets the senderless fixture admit pre-window prints.
    runtime.store.write_rule("keep", RuleWrite(**rule(symbol="QQQ", target="1").model_dump(),
                                               options={"action": "record"}))
    if previous_primary:
        trade(runtime, "AAPL", 90, 100, PREVIOUS)
    if previous_peer:
        trade(runtime, "QQQ", 90, 100, PREVIOUS)
    watch = start(runtime, peer=True)
    if peer_first:
        trade(runtime, "QQQ", 100, 10, OPEN)
    trade(runtime, "AAPL", 100, 10, OPEN + 1000)
    if not peer_first:
        trade(runtime, "QQQ", 100, 10, OPEN + 2000)
    trade(runtime, "QQQ", 102, 20, OPEN + 3000)
    events = trade(runtime, "AAPL", 104, 20, OPEN + 4000)
    row, gaps, preview = compare(runtime, watch)
    assert not gaps and not runtime.feed.rejections and not row["partial"] and not preview["partial"]
    assert row["triggered"] and preview["first_at"] == OPEN + 4000
    assert events[0]["reference_price"] == events[0]["evidence"]["peer_reference_price"] == "100"


@pytest.mark.parametrize("prior,late", [(False, True), (True, True), (False, False)])
def test_lost_trade_is_partial_even_before_first_valid_print(runtime, prior, late):
    watch = start(runtime)
    if prior:
        trade(runtime, "AAPL", 98, 10, OPEN)
    events = trade(runtime, "AAPL", 106, 20, OPEN + 1000, seen=OPEN + (7000 if late else 2000))
    if late:
        assert not events and runtime.feed.rejections == {"stale_trade": 1}
        assert runtime.feed.gap_since == {"AAPL": OPEN if prior else OPEN + 1000}
        assert not runtime.feed.ready_for("AAPL")
    trade(runtime, "AAPL", 98, 30, OPEN + 8000)
    row, gaps, preview = compare(runtime, watch)
    assert row["partial"] is preview["partial"] is late
    assert row["triggered"] is preview["triggered"] is (not late)
    assert not runtime.feed.gap_since
    if late:
        assert gaps == [{"symbol": "AAPL", "reason": "stale_trade", "started_at": OPEN if prior else OPEN + 1000,
                         "noticed_at": OPEN + 7000, "ended_at": OPEN + 8000}]
    else:
        assert not gaps


@pytest.mark.parametrize("outside", ["preopen", "before_subscription", "duplicate"])
def test_unusable_first_print_is_not_evidence_of_a_lost_regular_trade(runtime, outside):
    start(runtime)
    at = OPEN + 1000
    if outside == "preopen":
        at = OPEN - 1000
    elif outside == "before_subscription":
        runtime.feed.subscribed_at["AAPL"] = at + 1
    else:
        trade(runtime, "AAPL", 98, 10, at)
        runtime.feed._admission.reset_subscription("AAPL", subscribed=True)
    assert not trade(runtime, "AAPL", 98, 10, at, seen=OPEN + 7000)
    assert not runtime.feed.gap_count and not runtime.feed.observed


def test_unavailable_delivery_between_pulses_marks_first_denied_trade(runtime, monkeypatch):
    watch = start(runtime)
    # Simulate loss of the admission gate between two confirmed snapshots.
    with monkeypatch.context() as patch:
        patch.setattr(runtime.feed, "record_only", lambda: False)
        assert not trade(runtime, "AAPL", 106, 10, OPEN + 1000)
    trade(runtime, "AAPL", 98, 20, OPEN + 2000)
    row, gaps, preview = compare(runtime, watch)
    assert row["partial"] and preview["partial"] and not row["triggered"]
    assert gaps == [{"symbol": "AAPL", "reason": "delivery_not_ready", "started_at": OPEN + 1000,
                     "noticed_at": OPEN + 1000, "ended_at": OPEN + 2000}]


@pytest.mark.parametrize("prior", [False, True])
def test_stale_regular_trade_received_after_close_still_counts(runtime, prior):
    advance(runtime, CLOSE - 10_000)
    watch = RuleWrite(symbol="AAPL", direction="gte", target_price="105", enabled=True,
                      activation_id="active", version=1,
                      options={"action": "record", "start_at": CLOSE - 10_000, "end_at": CLOSE + 1})
    runtime.store.write_rule("watch", watch)
    command(runtime, "start", session_id="close")
    runtime.night.history.pulse(runtime.feed.subscribed_at)
    if prior:
        trade(runtime, "AAPL", 98, 10, CLOSE - 8000)
    trade(runtime, "AAPL", 106, 20, CLOSE - 4000, seen=CLOSE + 2000)
    trade(runtime, "AAPL", 98, 30, CLOSE - 1000, seen=CLOSE + 3000)
    runtime.night.history.pulse(runtime.feed.subscribed_at)
    command(runtime, "stop", session_id="close")
    morning = command(runtime, "report")
    preview = simulate(runtime.night.history, watch, 1, threading.Event())
    assert morning["gap_ms"] == (8000 if prior else 4000)
    assert morning["rules"][0]["partial"] and preview["partial_days"] == 1
    assert not morning["events"] and not preview["triggered_days"]


@pytest.mark.parametrize("has_peer", [False, True])
def test_morning_requires_observations_inside_the_peer_window(runtime, has_peer):
    watch = start(runtime, peer=True)
    trade(runtime, "AAPL", 100, 10, OPEN + 1000)
    if has_peer:
        trade(runtime, "QQQ", 100, 10, OPEN + 2000)
        trade(runtime, "QQQ", 100, 20, OPEN + 3000)
    trade(runtime, "AAPL", 104, 20, OPEN + 4000)
    # A print on the exclusive right boundary cannot supply missing evidence.
    trade(runtime, "QQQ", 102, 30, OPEN + 10_000)
    row, gaps, preview = compare(runtime, watch)
    assert not gaps and not row["triggered"] and not preview["triggered"]
    assert row["partial"] is preview["partial"] is (not has_peer)


@pytest.mark.parametrize("stored,accepted,expected", [
    (None, [20], 20), (40, [20, 40], 20), (20, [], 20), (None, [], None),
])
def test_historical_report_uses_first_successful_completion_without_changing_ack(
        store, clock, stored, accepted, expected):
    history = History(store, True)
    store.write_rule("watch", rule())
    history.begin("night")
    start_at = clock()
    event, = store.ingest(tick(clock, "99"), 60_000)
    event_id = event["event_id"]
    clock.advance(5)
    store.ack(event_id, "received")
    # Reconstruct earlier persisted layouts independently of today's writer:
    # an ACK racing successful completion, retries, or only a legacy timestamp.
    with store._transaction() as conn:
        conn.execute("UPDATE outbox SET fcm_accepted_at=? WHERE event_id=?",
                     (None if stored is None else start_at + stored, event_id))
        for attempt, offset in enumerate([1, *accepted], 1):
            conn.execute("INSERT INTO outbox_attempts(event_id,attempt,started_at,completed_at,outcome,fcm_message_id) "
                         "VALUES(?,?,?,?,?,?)", (event_id, attempt, start_at, start_at + offset,
                                                "error" if offset == 1 else "fcm_accepted",
                                                None if offset == 1 else "offline-id"))
    clock.advance(100)
    with history.reader() as conn:
        result = report(history, conn, dict(session_id="night", started_at=start_at, ended_at=None,
                                            checked_at=clock(), journal_error=False))
    record, = result["events"]
    assert record["delivery_status"] == "acknowledged" and record["received_at"] == start_at + 5
    assert record["fcm_accepted_at"] == (start_at + expected if expected is not None else None)
