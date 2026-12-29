"""Exercise only the isolated pytest store. No user history or wall-clock market calls."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
import json
import sqlite3
import threading

import pytest
from fastapi import HTTPException

from conftest import RecordingSender, rule, tick
from stocksleep.app import Runtime
from stocksleep.config import Settings
from stocksleep.night import NightRequest
from stocksleep.night_archive import ArchiveError, compact_once, cutoff, restore_window
from stocksleep.night_calendar import bounds, closed_sessions, local_day
from stocksleep.night_history import History, MINUTE
from stocksleep.night_replay import _day
from stocksleep.provider import NEW_YORK


OLD = bounds(date(2026, 10, 2))
NEW = bounds(date(2026, 12, 28))
REST = NEW[1] + 60_000


def request(service, op, **kwargs):
    return service.handle(NightRequest(night={"op": op, **kwargs}))


def fixture(store, clock):
    clock.value = OLD[0]
    runtime = Runtime(Settings(database=store.database, device_id=store.device_id, test_mode=True),
                      store, RecordingSender(), None, clock)
    service = runtime.night
    store.write_rule("ring", rule(target="95"))
    request(service, "start", session_id="old")
    for i in range(12):
        clock.value = OLD[0] + i * MINUTE
        store.ingest(tick(clock, str(100 + i), f"q{i}", symbol="QQQ"), 60_000)
        events = store.ingest(tick(clock, "95" if i == 11 else "110", f"a{i}"), 60_000)
    event_id = events[0]["event_id"]
    clock.advance()
    request(service, "stop", session_id="old")
    store.ack(event_id, "received")
    clock.value = NEW[0]
    store.ingest(tick(clock, "93", "hot"), 60_000)
    clock.value = REST
    return service, event_id


def test_market_boundary_and_retention_buffer():
    assert cutoff(NEW[0]) is None
    assert cutoff(NEW[0] - 30_000) is None
    assert cutoff(NEW[1]) is None
    periods = list(closed_sessions(REST, 25))
    assert len(periods) == 25 and periods[0] == NEW
    assert periods[1] == bounds(date(2026, 12, 24))
    assert cutoff(REST) == periods[-1][0]
    assert local_day(cutoff(REST)) < local_day(periods[19][0])
    for year in (2026, 2035):
        assert cutoff(int(datetime(year, 1, 4, 20, tzinfo=NEW_YORK).timestamp() * 1000)) is None


def test_round_trip_across_blocks_and_reopen(store, clock):
    service, event_id = fixture(store, clock)
    history = service.history
    before = request(service, "report", session_id="old")
    chart = request(service, "context", event_id=event_id)
    assert chart["peers"] and not chart["partial"]
    with history.reader() as conn:
        original = [tuple(r) for r in conn.execute("SELECT * FROM night_ticks ORDER BY id")]
        replay = _day(history, conn, rule(target="95").model_dump(), *OLD, threading.Event())
    assert service.maintain_once()
    with history.reader() as conn:
        saved = conn.execute("SELECT body FROM night_summaries WHERE session_id='old'").fetchone()
        assert json.loads(saved[0]) == before
    assert compact_once(history, batch=5) == 5
    assert request(service, "report", session_id="old") == before
    assert request(service, "context", event_id=event_id) == chart
    while compact_once(history, batch=5):
        pass
    with history.reader() as conn:
        assert conn.execute("SELECT COUNT(*) FROM night_ticks").fetchone()[0] == 1
        assert conn.execute("SELECT SUM(row_count) FROM night_tick_archive").fetchone()[0] == 24
        for _ in range(2):
            restore_window(conn, history.scope, *OLD)
            assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
            assert [tuple(r) for r in conn.execute("SELECT * FROM night_ticks ORDER BY id")] == original
        assert _day(history, conn, rule(target="95").model_dump(), *OLD, threading.Event()) == replay
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM night_ticks")
    service.close()
    store.initialize()
    other = Runtime(Settings(database=store.database, device_id=store.device_id, test_mode=True),
                    store, RecordingSender(), None, clock).night
    try:
        assert not other.maintain_once()
        assert request(other, "report", session_id="old") == before
        assert request(other, "context", event_id=event_id) == chart
        store.ack(event_id, "dismissed")
        assert request(other, "report", session_id="old")["events"][0]["dismissed_at"] == REST
        with other.history.reader() as conn:
            initial = json.loads(conn.execute("SELECT body FROM night_summaries").fetchone()[0])
            assert initial["events"][0]["dismissed_at"] is None
    finally:
        other.close()


def test_old_reader_keeps_snapshot_across_live_writer_compaction(store, clock):
    service, event_id = fixture(store, clock)
    store.start_live_io()
    history = service.history
    try:
        before = request(service, "context", event_id=event_id)
        with history.reader() as reader, ThreadPoolExecutor(max_workers=1) as workers:
            hot = [tuple(r) for r in reader.execute("SELECT * FROM night_ticks ORDER BY id")]
            assert workers.submit(compact_once, history).result(timeout=5) == 24
            assert not reader.execute("SELECT 1 FROM night_tick_archive").fetchone()
            restore_window(reader, history.scope, *OLD)
            assert [tuple(r) for r in reader.execute("SELECT * FROM night_ticks ORDER BY id")] == hot
            with history.reader() as later:
                assert later.execute("SELECT count(*) FROM night_ticks").fetchone()[0] == 1
                restore_window(later, history.scope, *OLD)
                assert [tuple(r) for r in later.execute("SELECT * FROM night_ticks ORDER BY id")] == hot
            assert request(service, "context", event_id=event_id) == before
    finally:
        service.close()
        store.stop_live_io()


def test_failure_rolls_back_insert_and_originals_then_corruption_is_not_a_non_hit(store, clock):
    service, event_id = fixture(store, clock)
    try:
        with store._transaction() as conn:
            conn.execute("CREATE TRIGGER block_delete BEFORE DELETE ON night_ticks "
                         "BEGIN SELECT RAISE(ABORT,'failure fixture'); END")
        with pytest.raises(sqlite3.IntegrityError):
            compact_once(service.history)
        with store._transaction() as conn:
            assert conn.execute("SELECT count(*) FROM night_ticks").fetchone()[0] == 25
            assert not conn.execute("SELECT 1 FROM night_tick_archive").fetchone()
            conn.execute("DROP TRIGGER block_delete")
        assert compact_once(service.history) == 24
        with store._transaction() as conn:
            conn.execute("UPDATE night_tick_archive SET digest=zeroblob(32)")
        with service.history.reader() as conn:
            with pytest.raises(ArchiveError):
                restore_window(conn, service.history.scope, *OLD)
            assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        for op, args in (("report", {"session_id": "old"}), ("context", {"event_id": event_id})):
            with pytest.raises(HTTPException) as failure:
                request(service, op, **args)
            assert failure.value.status_code == 503
    finally:
        service.close()


def test_id_high_water_pending_delivery_and_scopes(store, clock):
    clock.value = OLD[0]
    history = History(store, True)
    store.write_rule("waiting", rule(target="100"))
    event, = store.ingest(tick(clock, "100", "fire"), 60_000)
    clock.advance()
    store.ingest(tick(clock, "100", "another"), 60_000)
    clock.value = REST
    assert compact_once(history) == 0
    store.ack(event["event_id"], "received")
    assert compact_once(history) == 1
    assert compact_once(history) == 0
    store.ingest(tick(clock, "100", "tail"), 60_000)
    with history.reader() as conn:
        assert [r[0] for r in conn.execute("SELECT id FROM night_ticks ORDER BY id")] == [2, 3]
        restore_window(conn, (store.device_id, 0), *OLD)
        assert conn.execute("SELECT COUNT(*) FROM night_ticks").fetchone()[0] == 2
        restore_window(conn, history.scope, *OLD)
        assert [r[0] for r in conn.execute("SELECT id FROM night_ticks ORDER BY id")] == [1, 2, 3]
