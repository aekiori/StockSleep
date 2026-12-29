"""Lossless cold storage in the same SQLite transaction as the original rows.

Keep 20 closed sessions plus five in the indexed journal. Only archive while
the market is closed. All acknowledgements, events, rules and gaps stay live.
A cold read uses the caller's WAL snapshot and a connection-local temp view.
"""
from __future__ import annotations

import hashlib
import json
import zlib

from .kis_catalog import session_status
from .night_calendar import closed_sessions

KEEP_SESSIONS = 25
BLOCK_ROWS = 512
SCHEMA = """
CREATE TABLE IF NOT EXISTS night_tick_archive(
 block_id INTEGER PRIMARY KEY, device TEXT NOT NULL, test INTEGER NOT NULL,
 low_ns INTEGER NOT NULL, high_ns INTEGER NOT NULL, low_seen INTEGER NOT NULL, high_seen INTEGER NOT NULL,
 row_count INTEGER NOT NULL, digest BLOB NOT NULL, payload BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS night_cold_stamp ON night_tick_archive(device,test,high_ns);
CREATE INDEX IF NOT EXISTS night_cold_seen ON night_tick_archive(device,test,high_seen);
CREATE TABLE IF NOT EXISTS night_summaries(
 session_id TEXT PRIMARY KEY REFERENCES night_sessions(id), recorded INTEGER NOT NULL, body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS night_ended ON night_sessions(device,test,ended);
"""
# Keep a fixed format. A future schema change must not silently drop new columns.
_COLUMNS = ("id", "device", "test", "symbol", "source", "trade_key", "stamp", "seen", "price",
            "volume", "open_price", "previous_close", "open_at", "previous_close_at", "segment")
_MARKS = ",".join("?" for _ in _COLUMNS)


class ArchiveError(RuntimeError):
    """Corruption is an error, never an empty market day."""


def cutoff(now):
    if session_status(now) != "closed" or session_status(now + 60_000) != "closed":
        return None
    periods = list(closed_sessions(now, KEEP_SESSIONS))
    return periods[-1][0] if len(periods) == KEEP_SESSIONS else None


def _decode(block):
    try:
        data = zlib.decompress(block["payload"])
        if hashlib.sha256(data).digest() != block["digest"]:
            raise ArchiveError("History checksum mismatch")
        rows = json.loads(data)
        if len(rows) != block["row_count"] or not 0 < len(rows) <= BLOCK_ROWS or any(
            len(row) != len(_COLUMNS) or row[1:3] != [block["device"], block["test"]] for row in rows
        ):
            raise ArchiveError("Invalid history scope or size")
        return rows
    except (zlib.error, TypeError, ValueError) as exc:
        raise ArchiveError("Unreadable history block") from exc


def _pending(conn):
    return conn.execute(
        "SELECT 1 FROM outbox WHERE status IN ('pending','sending') LIMIT 1"
    ).fetchone() is not None


def _rows(cursor):
    if tuple(field[0] for field in cursor.description) != _COLUMNS:
        raise ArchiveError("Unexpected journal schema")
    return [list(row) for row in cursor]


def compact_once(history, *, batch=BLOCK_ROWS):
    """Move at most one bounded batch, verifying persisted bytes before removing hot copies."""
    if not 1 <= batch <= BLOCK_ROWS:
        raise ValueError("Invalid batch size")
    limit = cutoff(history.clock())
    if limit is None:
        return 0
    with history.reader() as conn:
        if _pending(conn):
            return 0
        # The global last id is a permanent high-water mark for SQLite rowid
        # allocation, including if no newer print exists for this device.
        rows = _rows(conn.execute(
            "SELECT * FROM night_ticks WHERE device=? AND test=? AND seen<? AND stamp<? "
            "AND id < (SELECT MAX(id) FROM night_ticks) ORDER BY seen,symbol,id LIMIT ?",
            (*history.scope, limit, limit * 1_000_000, batch)))
    if not rows:
        return 0
    raw = json.dumps(rows, separators=(",", ":"), ensure_ascii=False).encode()
    compressed = zlib.compress(raw, level=6)
    keys = [r[0] for r in rows]
    stamps = [r[6] for r in rows]
    seen = [r[7] for r in rows]
    placeholders = ",".join("?" for _ in keys)
    with history.store._transaction() as conn:
        if cutoff(history.clock()) != limit or _pending(conn):
            return 0
        existing = _rows(conn.execute(
            f"SELECT * FROM night_ticks WHERE id IN ({placeholders}) ORDER BY seen,symbol,id", keys))
        if existing != rows:
            return 0
        block_id = conn.execute(
            "INSERT INTO night_tick_archive(device,test,low_ns,high_ns,low_seen,high_seen,row_count,digest,payload) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (*history.scope, min(stamps), max(stamps), min(seen), max(seen), len(rows),
             hashlib.sha256(raw).digest(), compressed)).lastrowid
        block = conn.execute("SELECT * FROM night_tick_archive WHERE block_id=?", (block_id,)).fetchone()
        if _decode(block) != rows:
            raise ArchiveError("Unverified history block")
        removed = conn.execute(f"DELETE FROM night_ticks WHERE id IN ({placeholders})", keys).rowcount
        if removed != len(rows):
            raise ArchiveError("Archive write conflict")
    return removed


def restore_window(conn, scope, start, end, *, seen=None):
    """Expose overlapping blocks in this reader only. main remains open in mode=ro."""
    params = [*scope, start * 1_000_000, (end + 1) * 1_000_000 - 1]
    window = "(high_ns>=? AND low_ns<=?)"
    if seen is not None:
        window += " OR (high_seen>=? AND low_seen<=?)"
        params.extend(seen)
    sql = f" FROM night_tick_archive WHERE device=? AND test=? AND ({window})"
    if not conn.execute("SELECT 1" + sql + " LIMIT 1", params).fetchone():
        return
    # SQLite query_only also prevents TEMP operations. The production reader
    # opens the underlying database read-only independently of this pragma.
    was_query_only = conn.execute("PRAGMA query_only").fetchone()[0]
    try:
        conn.execute("PRAGMA query_only=OFF")
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS cold_ticks AS SELECT * FROM main.night_ticks WHERE 0")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS temp.cold_id ON cold_ticks(id)")
        conn.execute("CREATE INDEX IF NOT EXISTS temp.cold_price ON cold_ticks(device,test,symbol,stamp,id)")
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS loaded_blocks(block_id INTEGER PRIMARY KEY)")
        for block in conn.execute("SELECT *" + sql +
                                  " AND block_id NOT IN (SELECT block_id FROM temp.loaded_blocks)", params):
            conn.executemany(f"INSERT INTO temp.cold_ticks VALUES({_MARKS})", _decode(block))
            conn.execute("INSERT INTO temp.loaded_blocks VALUES(?)", (block["block_id"],))
        conn.execute("CREATE TEMP VIEW IF NOT EXISTS night_ticks AS "
                     "SELECT * FROM main.night_ticks UNION ALL SELECT * FROM temp.cold_ticks")
    finally:
        if was_query_only:
            conn.execute("PRAGMA query_only=ON")
