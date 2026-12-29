"""Offline disk and concurrency checks. Only temporary test databases are used."""
from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from conftest import RecordingSender, rule, tick
from stocksleep.app import create_app
from stocksleep.config import Settings
from stocksleep.night_replay import ReplayStore
from stocksleep.process_lock import SingleProcessLock
from stocksleep.store import DeliveryUnavailable, Store


@pytest.fixture
def live(store):
    store.start_live_io()
    try:
        yield store
    finally:
        store.stop_live_io()


def test_connection_reuse_is_explicit_cross_thread_and_releases_handles(store, clock, monkeypatch):
    opened = []
    raw = sqlite3.connect

    def tracked(*args, **kwargs):
        handle = raw(*args, **kwargs)
        opened.append(handle)
        return handle

    monkeypatch.setattr(sqlite3, "connect", tracked)
    assert store.rules() == [] and store.active_symbols() == set()
    assert len(opened) == 2
    for closed in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            closed.execute("SELECT 1")
    store.start_live_io()
    try:
        store.start_live_io()
        with store._connection() as conn:
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda i: store.write_rule(str(i), rule()), range(8)))
            results = list(pool.map(lambda _: store.ingest(tick(clock, "75"), 60_000), range(8)))
            assert sorted(map(len, results)) == [0] * 7 + [8]
            assert all(row["triggered"] for row in store.rules())
            claims = [row for batch in pool.map(lambda _: store.claim_delivery(2), range(6)) for row in batch]
            assert len({row["event"]["event_id"] for row in claims}) == len(claims) == 8
            assert not store.active_symbols() and not store.feed_symbols()
            assert len(opened) == 3
            pool.submit(store.stop_live_io).result(timeout=3)
    finally:
        store.stop_live_io()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[-1].execute("SELECT 1")
    assert len(store.rules()) == 8 and len(opened) == 4
    original = store.database
    # Windows denies renaming an open SQLite file.
    original.rename(original.with_suffix(".released"))


def test_callback_committed_outside_lock_and_nested_read_sees_only_committed_data(live, clock):
    seen = []

    def changed(conn, key, body, now):
        assert conn.in_transaction
        assert conn.execute("SELECT count(*) FROM rules").fetchone()[0] == 1
        assert live.rules() == []
        with pytest.raises(RuntimeError, match="during an operation"):
            live.stop_live_io()

    live.on_rule = changed
    live.write_rule("a", rule())
    with ThreadPoolExecutor(max_workers=1) as pool:
        def wake():
            # A callback under the RLock would prevent this independent reader.
            seen.append(pool.submit(live.outbox_summary).result(timeout=3))

        live.on_events_committed = wake
        live.ingest(tick(clock, "100"), 60_000)
    assert seen == [{"counts": {"pending": 1}, "source_retracted_events": 0}]


@pytest.mark.parametrize("abort", ["ABORT", "ROLLBACK"])
def test_rollback_errors_do_not_poison_next_operation_or_commit_partial_tick(live, clock, abort):
    live.write_rule("a", rule())
    with live._connection() as con:
        con.execute(f"CREATE TRIGGER stop BEFORE INSERT ON outbox BEGIN SELECT RAISE({abort},'offline failure'); END")
    wakes = []
    live.on_events_committed = lambda: wakes.append(clock())
    with pytest.raises(sqlite3.IntegrityError, match="offline failure"):
        live.ingest(tick(clock, "100"), 60_000)
    assert not wakes and live.get_rule("a")["enabled"]
    with live._connection() as con:
        assert not con.in_transaction
        for name in ("events", "outbox", "watermarks", "observed_trades"):
            assert con.execute("SELECT COUNT(*) FROM " + name).fetchone()[0] == 0
        assert con.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert con.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        con.execute("DROP TRIGGER stop")
    event, = live.ingest(tick(clock, "100"), 60_000)
    assert wakes == [clock()] and live.claim_delivery()[0]["event"] == event


def test_database_replacement_cannot_redirect_the_reconnect(live, tmp_path):
    original = live.database
    other = tmp_path / "unrelated.db"
    other.write_bytes(b"keep")
    live.database = other
    with pytest.raises(sqlite3.OperationalError, match="changed"):
        live.rules()
    live.database = original
    # Deliberately force the writer to close. Replace the test file while
    # closed to exercise identity checks even on Windows.
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        with live._transaction() as conn:
            conn.execute("SELECT * FROM missing_table")
    saved = original.rename(tmp_path / "saved.db")
    with pytest.raises(sqlite3.OperationalError, match="unavailable"):
        live.register_device("fixture")
    assert not original.exists()
    other.rename(original)
    with pytest.raises(sqlite3.OperationalError, match="changed"):
        live.write_rule("a", rule())
    assert original.read_bytes() == b"keep"
    original.rename(other)
    saved.rename(original)
    assert live.rules() == [] and live.device_token() is None


def test_replacement_between_initialize_and_live_open_is_rejected(store, tmp_path):
    store.database.rename(tmp_path / "original.db")
    store.database.write_bytes(b"different file")
    with pytest.raises(sqlite3.OperationalError, match="changed"):
        store.start_live_io()
    assert store.database.read_bytes() == b"different file"


def test_uncommitted_raw_connection_state_cannot_leak_into_the_next_call(live):
    with live._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO devices VALUES (?, 'discarded', 0, 0)", (live.device_id,))
    assert live.device_token() is None
    live.register_device("saved")
    assert live.device_token() == "saved"


@pytest.mark.parametrize("fail_close", [True, False])
def test_app_lifespan_releases_database_and_process_lock_after_shutdown(tmp_path, clock, fail_close):
    # Actual lifespan in TEST mode, local ASGI and no feed or credentials.
    settings = Settings(test_mode=True, device_id="unit", device_token="test-bearer-for-lifespan-only-0000",
                        database=tmp_path / "시험 #1.db")

    class Sender(RecordingSender):
        def close(self):
            if fail_close:
                raise RuntimeError("simulated sender close")

    app = create_app(settings, clock=clock, sender=Sender(), start_workers=True)
    sessions = []

    def run():
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            store = app.state.store
            for _ in range(2):
                with store._connection() as conn:
                    sessions.append(conn)
            assert sessions[0] is sessions[1]
            with pytest.raises(RuntimeError, match="one worker"):
                SingleProcessLock(settings.database).acquire()

    if fail_close:
        with pytest.raises(RuntimeError, match="simulated sender close"):
            run()
    else:
        run()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        sessions[0].execute("SELECT 1")
    lock = SingleProcessLock(settings.database)
    lock.acquire()
    lock.release()
    settings.database.rename(tmp_path / "released.db")


def test_drain_before_stop_and_no_partial_journal(live, clock):
    entered, release, stopping = threading.Event(), threading.Event(), threading.Event()

    def admit(conn, trade, now):
        entered.set()
        assert release.wait(5)

    def shutdown():
        stopping.set()
        live.stop_live_io()

    live.on_trade = admit
    live.write_rule("one", rule())
    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(live.ingest, tick(clock, "80"), 60_000)
        assert entered.wait(3)
        stopped = pool.submit(shutdown)
        try:
            assert stopping.wait(3) and not stopped.done()
            with closing(sqlite3.connect(live.database)) as reader:
                assert reader.execute("SELECT COUNT(*) FROM observed_trades").fetchone()[0] == 0
        finally:
            release.set()
        event, = writing.result(timeout=3)
        stopped.result(timeout=3)
    assert live.get_rule("one")["triggered_event_id"] == event["event_id"]


def test_intervening_edit_must_obtain_a_new_delivery_decision(live, clock):
    # Independent SQLite connections. This change cannot be prevented by
    # the RLock on the ingesting Store, so the transaction must repeat the gate.
    other = Store(live.database, live.device_id, clock)
    assert live.record_only(allow_empty=True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(other.write_rule, "ring", rule()).result(timeout=3)
    with pytest.raises(DeliveryUnavailable):
        live.ingest(tick(clock, "70"), 60_000, require_record_only=True)
    assert live.get_rule("ring")["enabled"] and not live.claim_delivery()
    assert live.ingest(tick(clock, "70"), 60_000)


def test_replay_uses_only_its_private_database(clock, monkeypatch):
    replay = ReplayStore(clock())
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("extra replay connection"))
    try:
        replay.start_live_io()
        replay.write_rule("a", rule())
        replay.stop_live_io()
        assert replay.get_rule("a")["enabled"]
    finally:
        replay.memory.close()
