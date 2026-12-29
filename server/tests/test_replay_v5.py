"""Offline engine and snapshot checks. No external feed, phone or sender is started."""
import asyncio
from collections import OrderedDict
from datetime import date
import threading
from unittest.mock import patch

import pytest

from conftest import rule, tick
from stocksleep.models import RuleWrite
from stocksleep.night_calendar import bounds
from stocksleep.night_history import History, MINUTE
from stocksleep.night_replay import ReplayJobs, ReplayStore, _day, simulate
from stocksleep.night_report import report
from test_night_integration import frame, setup

OPEN, CLOSE = bounds(date(2026, 12, 28))
LEFT = OPEN + 180 * MINUTE
RIGHT = LEFT + 5 * MINUTE


def seeded(store, clock):
    clock.value = OPEN
    history = History(store, True)
    with store._transaction() as conn:
        for minute in range(390):
            at = OPEN + minute * MINUTE
            history.admit(conn, tick(clock, "100", str(minute), at=at), at)
        conn.execute("INSERT INTO night_coverage VALUES(?,?,?,?,?,?)",
                     (*history.scope, "AAPL", history._segments["AAPL"], OPEN, CLOSE))
    clock.value = CLOSE + 500
    return history


def movement(**extra):
    return RuleWrite(symbol="AAPL", version=1, activation_id="one", enabled=True,
                     direction="rise", window_minutes=5, change_percent="3",
                     options={"start_at": LEFT, "end_at": RIGHT, **extra})


def test_new_session_skips_expired_rules_but_keeps_future_windows(store, clock):
    clock.value = RIGHT
    history = History(store, True)
    store.write_rule("expired", movement())
    with pytest.raises(ValueError, match="Enable and sync"):
        history.begin("empty")
    upcoming = movement(start_at=RIGHT + MINUTE, end_at=RIGHT + 2 * MINUTE)
    store.write_rule("future", upcoming.model_copy(update={"symbol": "TSLA", "activation_id": "two"}))
    history.begin("next")
    assert history.extra_symbols() == {"TSLA", "QQQ"}
    store.write_rule("expired-later", movement().model_copy(update={"activation_id": "three"}))
    assert history.extra_symbols() == {"TSLA", "QQQ"}


@pytest.mark.parametrize("target, calls", [("100", 1), ("70", 5)])
def test_reads_only_requested_interval_and_preserves_first_hit(store, clock, target, calls, monkeypatch):
    h = seeded(store, clock)
    active = RuleWrite(**rule(target=target).model_dump(), options={"start_at": LEFT, "end_at": RIGHT})
    seen = []
    original = ReplayStore.ingest

    def counted(self, sample, *args, **kwargs):
        seen.append(sample.market_time_ms)
        return original(self, sample, *args, **kwargs)

    monkeypatch.setattr(ReplayStore, "ingest", counted)
    row = simulate(h, active, 1, threading.Event())["days"][0]
    assert row["samples"] == 5 and not row["partial"]
    assert row["first_at"] == (LEFT if calls == 1 else None)
    assert seen == [LEFT + i * MINUTE for i in range(calls)]


def test_inclusive_start_exclusive_end_and_sparse_prints(store, clock):
    clock.value = OPEN
    h = History(store, True)
    for at, price in ((LEFT - 1, "80"), (LEFT, "100"), (LEFT + 120_000, "103"), (RIGHT, "150")):
        store.ingest(tick(clock, price, str(at), at=at), 60_000)
    clock.value = CLOSE + 1
    with h.reader() as conn:
        row, hits = _day(h, conn, movement().model_dump(), OPEN, CLOSE, threading.Event())
    assert row["samples"] == 2 and hits == {0: LEFT + 120_000}
    assert row["partial"]


def test_lost_peer_before_first_in_range_peer_resets_primary(store, clock):
    h = History(store, True)
    clock.value = LEFT
    store.ingest(tick(clock, "100", "a"), 60_000)
    clock.advance()
    h.gap("QQQ", LEFT, clock(), "peer_disconnect")
    for symbol, price in (("QQQ", "100"), ("QQQ", "102"), ("AAPL", "106")):
        clock.advance()
        store.ingest(tick(clock, price, str(clock()), symbol=symbol), 60_000)
    clock.value = CLOSE + 1
    pair = movement(peer_symbol="QQQ", peer_direction="rise", peer_percent="1")
    result = simulate(h, pair, 1, threading.Event())
    assert result["triggered_days"] == 0 and result["partial_days"] == 1


def test_complete_day_is_reused_only_while_observations_and_coverage_match(store, clock):
    h = seeded(store, clock)
    day_cache = OrderedDict()

    def run(r):
        return simulate(h, r, 1, threading.Event(), cache=day_cache)

    first = run(movement())
    assert not first["triggered_days"] and len(day_cache) == 1
    first["days"][0]["samples"] = 999
    with patch.object(ReplayStore, "ingest", side_effect=AssertionError("duplicate replay")):
        assert run(movement())["days"][0]["samples"] == 5
    with store._transaction() as conn:
        h.admit(conn, tick(clock, "104", "late", at=RIGHT - 1), RIGHT - 1)
    assert run(movement())["triggered_days"] == 1
    assert not run(rule(target="70"))["triggered_days"]
    h.gap("AAPL", RIGHT - 2000, RIGHT - 1999, "gap")
    assert run(movement())["partial_days"] == 1


def test_new_request_after_result_rechecks_late_data(store, clock):
    h = seeded(store, clock)
    jobs = ReplayJobs(h)
    try:
        first = jobs.submit(movement(), 1)
        jobs.jobs[first][-1].result(timeout=10)
        assert jobs.submit(movement(), 1) == first
        assert not jobs.fetch(first)["triggered_days"]
        with store._transaction() as conn:
            h.admit(conn, tick(clock, "104", "late", at=RIGHT - 1), RIGHT - 1)
        second = jobs.submit(movement(), 1)
        assert second != first
        jobs.jobs[second][-1].result(timeout=10)
        assert jobs.fetch(second)["triggered_days"] == 1
        assert not jobs.fetch(first)["triggered_days"]
    finally:
        jobs.close()


def test_report_coalesces_price_ranges_and_keeps_events_separate(store, clock):
    h = History(store, True)
    clock.value = LEFT
    for index, change in enumerate(["3", "5"]):
        body = movement(action="notify" if index == 0 else "record").model_dump()
        store.write_rule(str(index), RuleWrite.model_validate({**body, "change_percent": change}))
    h.begin("both")
    store.ingest(tick(clock, "100", "start"), 60_000)
    clock.advance()
    store.ingest(tick(clock, "104", "end"), 60_000)
    with h.reader() as conn, patch.object(h, "prices", wraps=h.prices) as prices:
        status = dict(session_id="both", started_at=LEFT, ended_at=None, checked_at=clock(), journal_error=False)
        result = report(h, conn, status)
    assert prices.call_count == 1
    assert {r["change_percent"]: r["triggered"] for r in result["rules"]} == {"3": True, "5": False}
    assert [item["action"] for item in result["events"]] == ["notify"]


def test_batch_health_does_not_repeat_readiness_per_rule_or_cache_across_calls(store, clock):
    clock.value = OPEN + MINUTE
    runtime, client = setup(store, clock)
    try:
        for i in range(20):
            store.write_rule(str(i), RuleWrite(**rule(target="70").model_dump(), options={"action": "record"}))
        clock.advance()
        runtime.feed.last_message_at = clock()
        runtime.feed.process_frame(frame(clock, "AAPL", 100, 10))
        with patch.object(store, "record_only", wraps=store.record_only) as gate, \
                patch.object(runtime.feed, "status", wraps=runtime.feed.status) as snapshot:
            assert all(r["monitoring"] for r in runtime.rule_statuses())
            assert gate.call_count == snapshot.call_count == 1
            # A subset of records must still respect a live push rule on
            # another page. No per-page delivery override is allowed.
            store.write_rule("push", rule(symbol="QQQ"))
            subset = runtime.rule_statuses(["0", "1"])
            assert len(subset) == 2 and not any(r["monitoring"] for r in subset)
            assert gate.call_count == snapshot.call_count == 2
            store.write_rule("push", rule(symbol="QQQ", enabled=False, version=2, activation="off"))
            assert all(r["monitoring"] for r in runtime.rule_statuses(["0", "1"]))
            assert gate.call_count == snapshot.call_count == 3
            clock.advance(5001)
            assert not any(r["monitoring"] for r in runtime.rule_statuses())
            assert gate.call_count == snapshot.call_count == 4
    finally:
        runtime.night.close()
        asyncio.run(client.aclose())
