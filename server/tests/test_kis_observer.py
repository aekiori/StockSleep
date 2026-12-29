"""Offline observation contract. No network, production files, sender or phone."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from stocksleep import kis, kis_observer
from stocksleep.config import Settings
from stocksleep.kis import KisFeed
from stocksleep.kis_catalog import KisCatalog
from stocksleep.kis_observer import observation
from stocksleep.provider import ProviderError
from stocksleep.store import Store

from conftest import rule
from test_kis_catalog import catalog_response
from test_kis_feed import Socket, ack, fields, frame


KEY = "observer-fixture-key"
SECRET = "observer-fixture-secret"


@pytest.fixture(autouse=True)
def deny_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("observer attempted an external connection or loaded production settings")

    monkeypatch.setattr(Settings, "from_env", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", forbidden)
    monkeypatch.setattr(kis, "_PinnedConnection", forbidden)


def observe(path, **changes):
    kwargs = dict(allow_unencrypted_ws=True, max_trade_age_seconds=5, app_key=KEY, app_secret=SECRET)
    return observation(path, **{**kwargs, **changes})


async def only_enter(path, **changes):
    async with observe(path, **changes):
        pytest.fail("unsafe session unexpectedly started")


def test_returns_idle_real_feed_with_no_production_configuration(tmp_path, monkeypatch):
    for key, value in {
        "STOCKSLEEP_DEVICE_ID": "private-device", "STOCKSLEEP_DEVICE_TOKEN": "private-token" * 4,
        "STOCKSLEEP_DATABASE": str(tmp_path.parent / "never-open.sqlite3"),
        "STOCKSLEEP_RELAY_URL": "https://example.invalid", "STOCKSLEEP_RELAY_PC_TOKEN": "private-token",
        "STOCKSLEEP_RELAY_SITES_TOKEN": "private-token", "STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT": "never-open",
        "STOCKSLEEP_KIS_APP_KEY": "private-key", "STOCKSLEEP_KIS_APP_SECRET": "private-secret",
        "STOCKSLEEP_TEST_MODE": "true", "STOCKSLEEP_MAX_TRADE_AGE_SECONDS": "999",
        "HTTP_PROXY": "http://example.invalid", "HTTPS_PROXY": "http://example.invalid",
    }.items():
        monkeypatch.setenv(key, value)

    async def check():
        async with observation(tmp_path, KEY, SECRET, allow_unencrypted_ws=True, max_trade_age_seconds=5) as feed:
            assert type(feed) is KisFeed and type(feed.catalog) is KisCatalog
            assert isinstance(feed.store, Store) and feed.store.ingest.__func__ is Store.ingest
            assert feed.state == "not_started" and not feed.connected and not feed.subscribed
            assert not feed.ready_for("AAPL") and not feed.catalog.assets
            assert feed.store.active_symbols() == set() and feed.store.rules() == []
            assert feed.store.device_token() is None and feed.store.on_events_committed is None
            assert feed.delivery_ready() is True  # Local persistence only.
            assert not feed.catalog.client._trust_env and not feed.catalog.client.follow_redirects
            settings = feed.settings
            assert settings.database == feed.store.database == tmp_path / "kis-observation.sqlite3"
            assert settings.provider == "kis" and settings.live_enabled and not settings.test_mode
            assert settings.kis_app_key == KEY and settings.kis_app_secret == SECRET
            assert settings.max_trade_age_seconds == 5 and settings.kis_allow_unencrypted_ws
            assert settings.firebase_service_account is None and not settings.device_token
            assert not any((settings.relay_url, settings.relay_pc_token, settings.relay_sites_token))
            assert "private-" not in repr(settings) + json.dumps(feed.status())
            assert SECRET not in repr(settings) + json.dumps(feed.status())
            with pytest.raises(ValueError, match="DEVICE_TOKEN"):
                settings.validate()
            with pytest.raises(RuntimeError, match="not_new"):
                feed.store.initialize()
            with pytest.raises(RuntimeError, match="dispatch_forbidden"):
                feed.store.claim_delivery()
        assert feed.state == "stopped" and feed.catalog.client.is_closed
        assert not feed.delivery_ready() and not feed.settings.live_enabled
        assert not feed.settings.kis_app_secret and not feed.settings.kis_app_key
        with pytest.raises(ProviderError, match="blocked"):
            await feed._approval()
        with pytest.raises(RuntimeError, match="closed"):
            feed.store.rules()
        with pytest.raises(RuntimeError, match="not_new"):
            feed.store.initialize()

    asyncio.run(check())
    assert [p.name for p in tmp_path.iterdir()] == ["kis-observation.sqlite3"]
    with pytest.raises(ValueError, match="empty_private_folder"):
        asyncio.run(only_enter(tmp_path))


@pytest.mark.parametrize("changes", [
    {"allow_unencrypted_ws": False}, {"allow_unencrypted_ws": 1}, {"allow_unencrypted_ws": "true"},
    {"max_trade_age_seconds": True}, {"max_trade_age_seconds": "5"}, {"max_trade_age_seconds": 0},
    {"max_trade_age_seconds": -1}, {"app_key": ""}, {"app_secret": ""},
    {"app_key": "replace-with-a-key"}, {"app_secret": "invalid secret"}, {"app_secret": "bad\nsecret"},
])
def test_no_consent_or_invalid_explicit_arguments_never_touch_disk(tmp_path, changes, monkeypatch):
    monkeypatch.setenv("STOCKSLEEP_KIS_ALLOW_UNENCRYPTED_WS", "true")
    with pytest.raises(ValueError) as caught:
        asyncio.run(only_enter(tmp_path, **changes))
    assert not list(tmp_path.iterdir())
    assert SECRET not in str(caught.value) and KEY not in str(caught.value)


@pytest.mark.parametrize("name", [
    "kis-observation.sqlite3", "kis-observation.sqlite3-wal", "kis-observation.sqlite3-shm",
    "kis-observation.sqlite3-journal", ".unrelated", "nested",
])
def test_existing_directory_contents_never_reused_or_overwritten(tmp_path, name):
    occupied = tmp_path / name
    if name == "nested":
        occupied.mkdir()
    else:
        occupied.write_bytes(b"preserve me")
    with pytest.raises(ValueError, match="empty_private_folder"):
        asyncio.run(only_enter(tmp_path))
    assert list(tmp_path.iterdir()) == [occupied]
    assert occupied.is_dir() if name == "nested" else occupied.read_bytes() == b"preserve me"


def test_reject_missing_relative_traversal_and_protected_folders(tmp_path, monkeypatch):
    monkeypatch.setattr(kis_observer, "SERVER_ROOT", tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    for path in (tmp_path / "missing", Path("relative"), tmp_path / "unused" / ".." / "data",
                 data, data / "child", Path(tmp_path.anchor)):
        with pytest.raises(ValueError):
            asyncio.run(only_enter(path))
    assert not list(data.iterdir()) and list(tmp_path.iterdir()) == [data]


def test_reject_reparse_ancestor(tmp_path, monkeypatch):
    # Simulate a Windows junction reported on the parent even in test
    # environments without the privilege required to create one.
    target = tmp_path / "private"
    target.mkdir()
    monkeypatch.setattr(Path, "is_junction", lambda self: self == tmp_path)
    with pytest.raises(ValueError, match="empty_private_folder"):
        asyncio.run(only_enter(target))
    assert not list(target.iterdir())


def test_exclusive_creation_survives_concurrent_path_claim(tmp_path, monkeypatch):
    original = os.open

    def compete(path, flags, mode=0o777, **kwargs):
        if Path(path).parent == tmp_path and Path(path).name == "kis-observation.sqlite3":
            assert flags & os.O_EXCL
            Path(path).write_bytes(b"other session")
        return original(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", compete)
    with pytest.raises(FileExistsError):
        asyncio.run(only_enter(tmp_path))
    assert (tmp_path / "kis-observation.sqlite3").read_bytes() == b"other session"


def test_database_replacement_cannot_redirect_store(tmp_path):
    async def check():
        async with observe(tmp_path) as feed:
            db = feed.store.database
            db.rename(tmp_path / "original.sqlite3")
            db.write_bytes(b"unrelated")
            with pytest.raises(RuntimeError, match="database_changed"):
                feed.store.write_rule("a", rule())
            assert db.read_bytes() == b"unrelated"

    asyncio.run(check())


def test_even_external_device_registration_fails_closed(tmp_path):
    async def check():
        async with observe(tmp_path) as feed:
            with pytest.raises(RuntimeError, match="device_forbidden"):
                feed.store.register_device("fixture-forbidden")
            assert feed.delivery_ready()
            # Simulate contamination from outside the API, in this new test DB only.
            with sqlite3.connect(feed.store.database) as connection:
                connection.execute("INSERT INTO devices VALUES (?,?,0,1)", ("other", "fixture-token"))
            connection.close()
            for method in (feed.delivery_ready, feed.store.device_token):
                with pytest.raises(RuntimeError, match="device_forbidden") as caught:
                    method()
                assert "fixture-token" not in str(caught.value)

    asyncio.run(check())


def test_read_only_database_fails_local_recording_gate(tmp_path, monkeypatch):
    async def check():
        async with observe(tmp_path) as feed:
            original = feed.store._connection

            @contextmanager
            def read_only():
                with original() as conn:
                    conn.execute("PRAGMA query_only=ON")
                    yield conn

            monkeypatch.setattr(feed.store, "_connection", read_only)
            assert feed.store.rules() == []
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                feed.delivery_ready()

    asyncio.run(check())


def test_caller_starts_and_stops_real_ingestion_with_no_dispatch(tmp_path, monkeypatch, clock):
    requests = []
    ws = Socket(ack(), frame(fields(clock(), price="99.9999")))

    def offline(request):
        requests.append(str(request.url))
        if str(request.url) == kis.APPROVAL_URL:
            assert json.loads(request.content) == {
                "grant_type": "client_credentials", "appkey": KEY, "secretkey": SECRET}
            return httpx.Response(200, json={"approval_key": "fixture-approval"})
        return catalog_response(request)

    monkeypatch.setattr(kis, "_PinnedConnection", lambda *args, **kwargs: ws)

    async def check():
        async with observe(tmp_path) as feed:
            feed.clock = feed.catalog.clock = feed.store.clock = clock
            monkeypatch.setattr(feed.catalog.client, "_transport", httpx.MockTransport(offline))
            assert not requests and not ws.sent
            feed.store.write_rule("a", rule())
            assert not requests and not ws.sent
            worker = asyncio.create_task(feed.run())
            try:
                async with asyncio.timeout(4):
                    while not feed.store.get_rule("a")["triggered"]:
                        await asyncio.sleep(0.01)
                assert len(requests) == 4 and requests[-1] == kis.APPROVAL_URL
                assert ws.sent[0]["body"]["input"] == {"tr_id": "HDFSCNT0", "tr_key": "DNASAAPL"}
                assert feed.store.outbox_summary()["counts"] == {"pending": 1}
                assert feed.store.device_token() is None and feed.store.on_events_committed is None
                with sqlite3.connect(feed.store.database) as conn:
                    assert conn.execute("SELECT source FROM events").fetchone() == ("kis:HDFSCNT0",)
                    for table in ("devices", "outbox_attempts", "delivery_state"):
                        assert conn.execute("SELECT COUNT(*) FROM " + table).fetchone() == (0,)
                conn.close()
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        assert ws.closed and feed.catalog.client.is_closed and not feed.delivery_ready()

    asyncio.run(check())


@pytest.mark.parametrize("cancel", [False, True])
def test_body_exception_or_cancellation_closes_client_and_store(tmp_path, cancel):
    async def check():
        entered = asyncio.Event()
        held = []

        async def owner():
            async with observe(tmp_path) as feed:
                held.append(feed)
                entered.set()
                if cancel:
                    await asyncio.Event().wait()
                raise LookupError("fixture")

        task = asyncio.create_task(owner())
        await asyncio.wait_for(entered.wait(), 2)
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else LookupError):
            await task
        feed, = held
        assert feed.catalog.client.is_closed and not feed.delivery_ready()
        with pytest.raises(RuntimeError, match="closed"):
            feed.store.active_symbols()

    asyncio.run(check())


def test_cancellation_during_client_close_still_finishes_cleanup(tmp_path, monkeypatch):
    async def check():
        closing = asyncio.Event()
        release = asyncio.Event()
        held = []

        async def owner():
            async with observe(tmp_path) as feed:
                real_close = feed.catalog.close
                held.append(feed)

                async def wait_and_close():
                    closing.set()
                    await release.wait()
                    await real_close()

                monkeypatch.setattr(feed.catalog, "close", wait_and_close)

        task = asyncio.create_task(owner())
        await asyncio.wait_for(closing.wait(), 2)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert held[0].catalog.client.is_closed and not held[0].delivery_ready()

    asyncio.run(check())
