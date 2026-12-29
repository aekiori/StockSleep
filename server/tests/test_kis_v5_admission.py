"""Offline integration of HDFSCNT0, the real Store and the night journal.

All clocks, subscriptions, frames and readiness flags are test inputs. No
network, sender, phone or user database is part of these tests.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import httpx
import pytest

from stocksleep import kis
from stocksleep.kis_catalog import session_anchors
from stocksleep.kis_daily import DailyClose
from stocksleep.kis_demand import needs_close
from stocksleep.models import RuleWrite

from conftest import rule
from test_kis_advanced import option_rule
from test_kis_feed import KEY
from test_night_integration import frame, setup


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No KIS or delivery connection permitted")

    monkeypatch.setattr(kis, "_PinnedConnection", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", forbidden)


@pytest.fixture
def runtime(store, clock):
    store.start_live_io()
    instance, client = setup(store, clock)
    try:
        yield instance
    finally:
        instance.night.close()
        asyncio.run(client.aclose())
        store.stop_live_io()


def counts(store):
    with store._connection() as conn:
        return tuple(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in
                     ("observed_trades", "watermarks", "night_ticks", "events", "outbox"))


def timed_normal(start, end, *, enabled=True, deleted=False, action=None):
    base = rule(symbol="QQQ", activation="normal", enabled=enabled, deleted=deleted).model_dump()
    options = {"start_at": start, "end_at": end}
    if action:
        options["action"] = action
    return RuleWrite(**base, options=options)


@pytest.mark.parametrize("state,subscribed,allowed", [
    ("absent", False, True), ("disabled", False, True), ("deleted", False, True),
    ("expired", False, True), ("at_end", False, True), ("future", True, True),
    ("at_start", True, False), ("active", True, False), ("notify", True, False),
])
def test_record_only_uses_effective_windows_not_subscription_or_switch(
        runtime, store, clock, state, subscribed, allowed):
    feed = runtime.feed
    store.write_rule("record", option_rule({"action": "record"}, target_price="100"))
    now = clock() + 8000
    if state != "absent":
        start = {"future": now + 1, "at_start": now}.get(state, clock())
        end = {"expired": now - 7000, "at_end": now}.get(state, now + 30_000)
        store.write_rule("q", timed_normal(start, end, enabled=state not in ("disabled", "deleted"),
                                           deleted=state == "deleted", action="notify" if state == "notify" else None))
    clock.value = now
    feed.last_message_at = now
    assert set(feed._desired()) == ({"AAPL", "QQQ"} if subscribed else {"AAPL"})
    assert not runtime.delivery_can_attempt() and runtime.night.record_only() is allowed
    events = feed.process_frame(frame(clock, "AAPL", 100, 100))
    assert [event["rule_id"] for event in events] == (["record"] if allowed else [])
    assert counts(store) == ((1, 1, 1, 1, 0) if allowed else (0, 0, 0, 0, 0))
    assert feed.rejections == ({} if allowed else {"delivery_not_ready": 1})
    assert store.get_rule("record")["triggered"] is allowed
    if state != "absent":
        assert not store.get_rule("q")["triggered"]


def test_late_print_in_ended_window_is_rolled_back_and_breaks_continuity(runtime, store, clock):
    feed = runtime.feed
    store.write_rule("move", option_rule({"action": "record"}, direction="rise",
                                         window_minutes=5, change_percent="3"))
    store.write_rule("q", timed_normal(clock() + 1000, clock() + 3000))
    first = clock()
    assert not feed.process_frame(frame(clock, "AAPL", 100, 100))
    delayed = frame(lambda: first + 2000, "AAPL", 104, 110)
    clock.advance(4000)
    assert runtime.night.record_only() and store.active_symbols() == {"AAPL"}
    assert not feed.process_frame(delayed)
    assert feed.rejections == {"delivery_not_ready": 1}
    assert counts(store) == (1, 1, 1, 0, 0)
    assert not feed.ready_for("AAPL") and feed.gap_since == {"AAPL": first}
    with store._connection() as conn:
        assert conn.execute("SELECT market_time_ns FROM watermarks").fetchone()[0] == first * 1_000_000
        assert tuple(conn.execute("SELECT started,noticed,ended,reason FROM night_gaps").fetchone()) == (
            first, clock(), None, "delivery_not_ready")
    # The first print after the denied one cannot cross from the old 100.
    assert not feed.process_frame(frame(clock, "AAPL", 104, 120))
    assert feed.ready_for("AAPL") and feed.last_gap["ended_at"] == clock()
    recovered = clock()
    clock.advance()
    event, = feed.process_frame(frame(clock, "AAPL", 108, 130))
    assert (event["reference_price"], event["reference_market_event_time"]) == ("104", recovered)
    assert counts(store) == (3, 1, 3, 1, 0)


@pytest.mark.parametrize("intervention", ["edit", "window_opens"])
def test_guard_rechecks_current_rules_after_advisory_check(runtime, store, clock, intervention):
    feed = runtime.feed
    store.write_rule("record", option_rule({"action": "record"}, target_price="100"))
    next_rule = timed_normal(clock() + 1000, clock() + 5000)
    if intervention == "window_opens":
        store.write_rule("q", next_rule)
    data = frame(clock, "AAPL", 100, 100)
    with ThreadPoolExecutor(max_workers=1) as editor:
        def check_then_change():
            result = runtime.night.record_only()
            assert result is True
            if intervention == "edit":
                # A real second thread must be able to commit a rule before
                # Store.ingest. A feed-held Store lock would deadlock it.
                editor.submit(store.write_rule, "q", rule(symbol="QQQ")).result(timeout=5)
            else:
                clock.advance()
            return result

        feed.record_only = check_then_change
        assert not feed.process_frame(data)
    assert not feed.observed and feed.rejections == {"delivery_not_ready": 1}
    assert counts(store) == (0, 0, 0, 0, 0)
    assert store.get_rule("q")["enabled"] and store.get_rule("record")["enabled"]
    store.write_rule("q", rule(symbol="QQQ", activation="off", version=2, enabled=False))
    feed.record_only = runtime.night.record_only
    event, = feed.process_frame(data)
    assert event["rule_id"] == "record" and counts(store) == (1, 1, 1, 1, 0)


def test_delivery_ready_does_not_consult_record_only_or_change_ingest_contract(runtime, store, clock, monkeypatch):
    feed = runtime.feed
    store.write_rule("normal", rule())
    feed.delivery_ready = lambda: True  # Readiness boundary only. Never run a dispatcher.
    feed.record_only = lambda: pytest.fail("Record-only check while delivery is ready")
    ingest = store.ingest

    def ordinary(tick, ttl):
        assert ttl == 300_000
        return ingest(tick, ttl)

    monkeypatch.setattr(store, "ingest", ordinary)
    event, = feed.process_frame(frame(clock, "AAPL", 100, 100))
    assert event["rule_id"] == "normal" and counts(store) == (1, 1, 1, 1, 1)


def test_date_transition_drops_old_high_water_volume_and_expired_mixed_rule(runtime, store, clock):
    feed = runtime.feed
    opening, previous = session_anchors(date(2026, 12, 28))
    # Previous Thursday was an early close. Friday was a holiday.
    clock.value = previous - 10_000
    feed.last_message_at = feed.catalog.assets_fetched_at = clock()
    store.write_rule("move", option_rule({"action": "record", "anchor": "activation"},
                                         direction="rise", change_percent="3"))
    store.write_rule("q", timed_normal(previous - 5000, previous))
    assert not feed.process_frame(frame(clock, "AAPL", 100, 9000))
    assert feed.observed["AAPL"][0].total == 9000
    clock.value = opening
    feed.last_message_at = feed.catalog.assets_fetched_at = clock()
    assert store.active_symbols() == {"AAPL"} and runtime.night.record_only()
    assert not feed.process_frame(frame(clock, "AAPL", 110, 10))
    assert feed.observed["AAPL"][0].total == 10 and not feed.gap_count
    assert not feed.rejections and store.get_rule("move")["enabled"]
    clock.advance()
    event, = feed.process_frame(frame(clock, "AAPL", 114, 20))
    assert event["reference_price"] == "110" and event["reference_market_event_time"] == opening
    assert counts(store) == (3, 1, 3, 1, 0)


def test_master_refresh_can_remove_last_rule_before_any_approval(runtime, store, clock, monkeypatch):
    feed = runtime.feed
    feed._disconnect()
    feed.catalog.assets_fetched_at = None
    store.write_rule("normal", rule())
    seen = []

    async def refresh():
        seen.append("refresh")
        store.write_rule("normal", rule(version=2, activation="off", enabled=False))
        feed.catalog.assets_fetched_at = clock()

    async def idle(seconds):
        seen.append(feed.state)
        raise asyncio.CancelledError

    monkeypatch.setattr(feed.catalog, "ensure_assets", refresh)
    monkeypatch.setattr(feed, "_wait", idle)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(feed.run())
    assert seen == ["refresh", "idle_no_active_rules"] and not feed.subscribed


def test_single_preopen_snapshot_and_indexed_first_print_recheck(runtime, store, clock, monkeypatch):
    feed = runtime.feed
    opening, previous = session_anchors(date(2026, 12, 28))
    clock.value = opening - 10_000
    feed.last_message_at = feed.catalog.assets_fetched_at = clock()
    store.write_rule("open", option_rule(
        {"action": "record", "anchor": "open_gap", "start_at": opening,
         "end_at": opening + 60_000, "peer_symbol": "QQQ", "peer_direction": "rise", "peer_percent": "2"},
        change_percent="3", direction="rise"))
    store.write_rule("ended", option_rule(
        {"anchor": "open_gap", "start_at": clock(), "end_at": opening},
        symbol="QQQ", change_percent="3", direction="rise"))
    store.write_rule("keep", option_rule({"action": "record"}, target_price="1"))
    feed.daily.cache["AAPL"] = DailyClose(KEY, opening, previous, "100", clock())
    feed.extra_symbols = lambda: {"UNSUPPORTED"}
    expected = store.active_symbols() | feed.extra_symbols()
    assert expected == {"AAPL", "QQQ", "UNSUPPORTED"}
    assert needs_close(store, "AAPL", opening) and not needs_close(store, "QQQ", opening)
    monkeypatch.setattr(store, "rules", lambda: pytest.fail("Full rule snapshots on KIS path"))
    statements = []
    with store._connection() as conn:
        conn.set_trace_callback(statements.append)

    demand = feed._subscription_demand(clock())
    assert demand.symbols == expected and demand.daily == {"AAPL"}
    assert set(feed._desired(demand)) == {"AAPL", "QQQ"}
    feed.daily.schedule(feed.settings, demand)
    assert feed.daily._task is None
    assert len([s for s in statements if s.strip().startswith("SELECT")]) == 1
    statements.clear()
    status = feed.status()["symbols"]
    assert set(status) == expected and status["AAPL"]["open_gap_state"] == "daily_verified"
    assert "open_gap_state" not in status["QQQ"]
    assert len([s for s in statements if s.strip().startswith("SELECT")]) == 1
    # Change the rule after preparing the snapshot. The old daily close
    # must not enter the journal for the remaining ordinary rule.
    store.write_rule("open", rule(version=2, activation="off", enabled=False))
    clock.value = opening
    assert feed._subscription_demand(clock()).symbols == store.active_symbols() | feed.extra_symbols()
    statements.clear()
    assert not feed.process_frame(frame(clock, "AAPL", 103, 100))
    assert feed.observed["AAPL"][0].tick.previous_close is None
    checks = [s for s in statements if "open_gap" in s and "FROM rules" in s]
    assert len(checks) == 1 and "symbol='AAPL'" in checks[0]
    assert counts(store) == (1, 1, 1, 0, 0)


def test_no_per_rule_sql_growth_in_steady_record_only_admission(runtime, store, clock, monkeypatch):
    feed = runtime.feed
    store.write_rule("record", option_rule({"action": "record"}, target_price="1"))
    monkeypatch.setattr(store, "rules", lambda: pytest.fail("Full rule snapshots on KIS path"))
    statements = []
    with store._connection() as conn:
        conn.set_trace_callback(statements.append)
    assert not feed.process_frame(frame(clock, "AAPL", 100, 100))
    counts_by_size = []
    for size, total in [(1, 110), (10, 120), (50, 130)]:
        for index in range(1 if size <= 10 else 10, size):
            store.write_rule(f"off-{index}", rule(enabled=False))
        clock.advance()
        statements.clear()
        assert not feed.process_frame(frame(clock, "AAPL", 100, total))
        assert feed.observed["AAPL"][0].total == total
        selects = [s for s in statements if s.strip().startswith("SELECT")]
        counts_by_size.append(len(selects))
        assert not any("SELECT fired_event_id FROM activations" in s for s in selects)
    assert len(set(counts_by_size)) == 1 and counts_by_size[0] <= 5
    assert not feed.rejections and counts(store) == (4, 1, 4, 0, 0)
