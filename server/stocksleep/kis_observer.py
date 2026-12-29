"""Isolated KIS observation, never a phone monitor or a delivery worker.

The caller owns the private, newly created directory and the lifetime of any
feed.run() / feed._connection() task. Stop and await that task before leaving.
Only the diagnostic database can receive events, including live-shaped outbox
rows. No device, dispatcher, Firebase, relay or production settings are loaded.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import AsyncIterator

from .config import SERVER_ROOT, Settings
from .kis import KisFeed
from .kis_catalog import KisCatalog
from .store import Store


_DATABASE = "kis-observation.sqlite3"


def _reserve(folder: Path) -> tuple[Path, os.stat_result]:
    """Refuse aliases, occupied directories and existing SQLite sidecars."""
    if (not isinstance(folder, Path) or not folder.is_absolute() or ".." in folder.parts
            or folder.drive.startswith("\\\\") or folder == Path(folder.anchor)
            or folder.is_relative_to(SERVER_ROOT / "data")):
        raise ValueError("kis_observation_unsafe_folder")
    if (not folder.is_dir() or folder.resolve(strict=True) != folder
            or any(parent.is_symlink() or parent.is_junction() for parent in (folder, *folder.parents))
            or any(folder.iterdir())):
        raise ValueError("kis_observation_requires_empty_private_folder")
    database = folder / _DATABASE
    # Exclusive creation is the final arbiter if another caller races us.
    fd = os.open(database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        identity = os.fstat(fd)
    finally:
        os.close(fd)
    if set(folder.iterdir()) != {database}:
        raise ValueError("kis_observation_folder_changed")
    return database, identity


class _ObservationStore(Store):
    """Use the normal Store transaction and ingestion path with a finite lifetime."""

    def __init__(self, database: Path, identity: os.stat_result, max_age: int):
        super().__init__(database, "kis-observation", trade_retention_ms=max_age * 1000)
        self._original = database
        self._identity = identity
        self._closed = False
        self._initialized = False

    def initialize(self) -> None:
        with self._lock:
            if self._closed or self._initialized:
                raise RuntimeError("kis_observation_store_not_new")
            self._initialized = True
            super().initialize()

    @contextmanager
    def _connection(self):
        # Store normally opens a new SQLite connection per operation. Do not
        # let a retained reference reopen the file or create a replacement.
        with self._lock:
            if self._closed:
                raise RuntimeError("kis_observation_closed")
            path = self.database
            if path != self._original or path.resolve(strict=True) != self._original:
                raise RuntimeError("kis_observation_database_changed")
            current = path.stat()
            if not os.path.samestat(current, self._identity) or current.st_nlink != 1:
                raise RuntimeError("kis_observation_database_changed")
            with super()._connection() as connection:
                yield connection

    def register_device(self, token: str) -> None:
        raise RuntimeError("kis_observation_device_forbidden")

    def device_token(self) -> None:
        self.recording_ready()
        return None

    def claim_delivery(self, limit: int = 20) -> list[dict]:
        raise RuntimeError("kis_observation_dispatch_forbidden")

    def recording_ready(self) -> bool:
        # This is the feed's local persistence gate, not FCM readiness. Check
        # the entire devices table without reading a token into Python.
        if self._closed:
            return False
        # BEGIN IMMEDIATE checks writer access without creating a test row.
        with self._transaction() as conn:
            if conn.execute("SELECT 1 FROM devices LIMIT 1").fetchone() is not None:
                raise RuntimeError("kis_observation_device_forbidden")
        return True

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self.on_events_committed = None


@asynccontextmanager
async def observation(folder: Path, app_key: str, app_secret: str, *, allow_unencrypted_ws: bool,
                      max_trade_age_seconds: int) -> AsyncIterator[KisFeed]:
    """Yield an idle real KIS feed with an empty, one-use local SQLite store.

    No network activity is initiated here. The caller registers isolated
    rules and starts and stops the feed. A recorded event cannot wake a phone.
    """
    if allow_unencrypted_ws is not True:
        raise ValueError("kis_plaintext_ws_blocked")
    if type(max_trade_age_seconds) is not int or max_trade_age_seconds <= 0:
        raise ValueError("kis_observation_invalid_trade_age")
    if any(not isinstance(value, str) or not value or not value.isascii() or not value.isprintable()
           or " " in value or value.startswith("replace-with-") for value in (app_key, app_secret)):
        raise ValueError("kis_observation_invalid_credentials")

    database, identity = _reserve(folder)
    store = _ObservationStore(database, identity, max_trade_age_seconds)
    catalog = None
    feed = None
    try:
        store.initialize()
        store.recording_ready()
        # A feed-only configuration deliberately has no server bearer or
        # Firebase marker and cannot pass the production Settings.validate().
        settings = Settings(provider="kis", live_enabled=True, database=database,
                            device_id=store.device_id, kis_app_key=app_key, kis_app_secret=app_secret,
                            kis_allow_unencrypted_ws=True, max_trade_age_seconds=max_trade_age_seconds)
        catalog = KisCatalog()
        feed = KisFeed(settings, store, catalog, store.recording_ready)
        yield feed
    finally:
        store.close()
        if feed is not None:
            feed.connected = False
            feed.settings = replace(settings, live_enabled=False, kis_allow_unencrypted_ws=False,
                                    kis_app_key="", kis_app_secret="")
            feed.state = "stopped"
        if catalog is not None:
            closing = asyncio.create_task(catalog.close())
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                await closing
                raise
