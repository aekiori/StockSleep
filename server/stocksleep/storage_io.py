"""SQLite lifetime for a single running, process-locked StockSleep server."""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path


def connect(database: Path, *, live: bool = False) -> sqlite3.Connection:
    # A runtime connection opens only an existing database. Every use of the
    # cross-thread handle is serialized by the owning Store's RLock.
    if live:
        conn = sqlite3.connect(database.as_uri() + "?mode=rw", timeout=5, isolation_level=None,
                               uri=True, check_same_thread=False)
    else:
        conn = sqlite3.connect(database, timeout=5, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=FULL")
        return conn
    except BaseException:
        conn.close()
        raise


class LiveConnection:
    """Use only under the Store lock. Reopen on the next operation after a DB error.

    Never retry a failed write here. Its commit outcome could be ambiguous.
    """

    def __init__(self, database: Path, initialized: os.stat_result):
        self.path = database.absolute()
        self.identity = initialized
        self.conn: sqlite3.Connection | None = None
        self.borrowed = False
        self.check(database)
        self._open()

    def check(self, database: Path) -> None:
        try:
            if self.path == database.absolute() and os.path.samestat(self.identity, self.path.stat()):
                return
        except OSError as exc:
            raise sqlite3.OperationalError("StockSleep database unavailable") from exc
        raise sqlite3.OperationalError("StockSleep database changed")

    def _open(self) -> sqlite3.Connection:
        conn = connect(self.path, live=True)
        try:
            self.check(self.path)
        except BaseException:
            conn.close()
            raise
        self.conn = conn
        return conn

    def close(self) -> None:
        if self.borrowed:
            raise RuntimeError("Cannot close the database during an operation")
        if self.conn is not None:
            conn, self.conn = self.conn, None
            conn.close()

    @contextmanager
    def borrow(self, database: Path):
        self.check(database)
        if self.borrowed:
            # A synchronous hook re-entering a read must see committed state,
            # just as it would on an ordinary short-lived connection.
            nested = connect(self.path, live=True)
            try:
                self.check(database)
                yield nested
            finally:
                nested.close()
            return
        conn = self.conn if self.conn is not None else self._open()
        self.borrowed = True
        try:
            try:
                yield conn
            finally:
                # Preserve the implicit rollback formerly provided by close()
                # for raw connection users. Store transactions commit explicitly.
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
        except sqlite3.Error:
            self.conn = None
            conn.close()
            raise
        finally:
            self.borrowed = False
