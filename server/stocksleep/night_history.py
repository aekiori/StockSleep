"""Device-scoped observations. Only ticks already admitted by Store enter this journal."""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal, localcontext

from .night_archive import SCHEMA as ARCHIVE_SCHEMA
from .night_calendar import bounds, local_day, sessions
from .models import RuleWrite, TradeTick
from .store import Store

MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
PULSE_MS = 5_000
SCHEMA = """
CREATE TABLE IF NOT EXISTS night_sessions(
 id TEXT PRIMARY KEY, device TEXT NOT NULL, test INTEGER NOT NULL,
 started INTEGER NOT NULL, deadline INTEGER NOT NULL, ended INTEGER, last_seen INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS night_running ON night_sessions(device,test) WHERE ended IS NULL;
CREATE TABLE IF NOT EXISTS night_rules(
 session_id TEXT NOT NULL REFERENCES night_sessions(id), rule_id TEXT NOT NULL,
 activation TEXT NOT NULL, body TEXT NOT NULL, registered INTEGER NOT NULL, retired INTEGER,
 PRIMARY KEY(session_id,rule_id,activation)
);
CREATE TABLE IF NOT EXISTS night_ticks(
 id INTEGER PRIMARY KEY, device TEXT NOT NULL, test INTEGER NOT NULL, symbol TEXT NOT NULL,
 source TEXT NOT NULL, trade_key TEXT NOT NULL, stamp INTEGER NOT NULL,
 seen INTEGER NOT NULL, price TEXT NOT NULL, volume INTEGER, open_price TEXT,
 previous_close TEXT, open_at INTEGER, previous_close_at INTEGER, segment TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS night_by_time ON night_ticks(device,test,symbol,stamp);
CREATE INDEX IF NOT EXISTS night_by_key ON night_ticks(device,test,source,trade_key);
CREATE INDEX IF NOT EXISTS night_by_seen ON night_ticks(device,test,seen,symbol);
CREATE TABLE IF NOT EXISTS night_gaps(
 id INTEGER PRIMARY KEY, device TEXT NOT NULL, test INTEGER NOT NULL, symbol TEXT NOT NULL,
 started INTEGER NOT NULL, noticed INTEGER NOT NULL, ended INTEGER, reason TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS night_gap_open ON night_gaps(device,test,symbol) WHERE ended IS NULL;
CREATE INDEX IF NOT EXISTS night_gap_time ON night_gaps(device,test,noticed);
CREATE TABLE IF NOT EXISTS night_coverage(
 device TEXT NOT NULL, test INTEGER NOT NULL, symbol TEXT NOT NULL, segment TEXT NOT NULL,
 started INTEGER NOT NULL, seen INTEGER NOT NULL, PRIMARY KEY(device,test,symbol,segment)
);
"""


def dependencies(body: dict) -> set[str]:
    symbols = {body["symbol"]}
    if peer := body.get("options", {}).get("peer_symbol"):
        symbols.add(peer)
    return symbols


def decimal_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    # Display only. The engine never uses report/sparkline rounding for a trigger.
    if value == 0:
        return "0"
    return format(value, ".6f").rstrip("0").rstrip(".") or "0"


def signed_move(price: str, base: str) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 150
        return (Decimal(price) - Decimal(base)) * 100 / Decimal(base)


def union_ms(intervals: list[tuple[int, int]]) -> int:
    total, cursor = 0, 0
    for start, end in sorted(intervals):
        total += max(0, end - max(cursor, start))
        cursor = max(cursor, end)
    return total


class History:
    def __init__(self, store: Store, test: bool):
        self.store = store
        self.scope = (store.device_id, int(test))
        self.clock = store.clock
        self._segments: dict[str, str] = {}
        self._subscriptions: dict[str, int] = {}
        self._run = uuid.uuid4().hex
        self._serial = 0
        self._session_symbols: frozenset[str] = frozenset()
        self._deadline = 0
        self.subscription_time = lambda symbol: None
        with store._connection() as conn:
            conn.executescript(SCHEMA + ARCHIVE_SCHEMA)
        with store._transaction() as conn:
            now = self.clock()
            # A crash does not produce a final KIS disconnect callback.
            for row in conn.execute(
                "SELECT symbol,MAX(seen) AS last FROM night_coverage WHERE device=? AND test=? GROUP BY symbol",
                self.scope,
            ).fetchall():
                if row["last"] >= now - DAY:
                    self._gap(conn, row["symbol"], row["last"], now, "process_restart")
            active = self._active(conn)
            if active is not None:
                for symbol in self._symbols(conn, active["id"]):
                    self._gap(conn, symbol, active["last_seen"], min(now, active["deadline"]), "process_restart")
                self._expire(conn, now)
                self._load_symbols(conn)
        store.on_trade = self.admit
        store.on_rule = self.changed

    @contextmanager
    def reader(self):
        # Reports and replay use a WAL snapshot, never the ingestion mutex.
        conn = sqlite3.connect(self.store.database.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            yield conn
        finally:
            conn.close()

    def _active(self, conn):
        return conn.execute(
            "SELECT * FROM night_sessions WHERE device=? AND test=? AND ended IS NULL", self.scope
        ).fetchone()

    def latest(self, conn, session_id=None):
        predicate, params = (" AND id=?", (*self.scope, session_id)) if session_id else ("", self.scope)
        return conn.execute("SELECT * FROM night_sessions WHERE device=? AND test=?" + predicate
                            + " ORDER BY started DESC,rowid DESC LIMIT 1", params).fetchone()

    def _symbols(self, conn, session_id):
        symbols = set()
        for item in conn.execute("SELECT body FROM night_rules WHERE session_id=? AND retired IS NULL", (session_id,)):
            symbols.update(dependencies(json.loads(item[0])))
        return symbols

    def _load_symbols(self, conn):
        active = self._active(conn)
        self._deadline = active["deadline"] if active else 0
        self._session_symbols = frozenset(self._symbols(conn, active["id"])) if active else frozenset()

    def extra_symbols(self):
        # The session retains triggered observations until morning. An explicit
        # OFF/delete/edit retires the previous entry immediately.
        if not self._session_symbols or self.clock() >= self._deadline:
            return set()
        return set(self._session_symbols) | {"QQQ"}

    def _expire(self, conn, now):
        result = conn.execute("UPDATE night_sessions SET ended=deadline WHERE device=? AND test=? "
                              "AND ended IS NULL AND deadline<=?", (*self.scope, now))
        if result.rowcount:
            self._load_symbols(conn)

    def begin(self, session_id: str):
        now = self.clock()
        deadline = now + 12 * HOUR
        for day in (local_day(now), local_day(now) + timedelta(days=1)):
            interval = bounds(day)
            if interval and now <= interval[1]:
                deadline = min(deadline, interval[1] + 10_000)
                break
        with self.store._transaction() as conn:
            self._expire(conn, now)
            if self.latest(conn, session_id):
                return
            if self._active(conn) or conn.execute("SELECT 1 FROM night_sessions WHERE id=?", (session_id,)).fetchone():
                raise ValueError("A different session already exists")
            # Keep future windows so the feed can subscribe before their start.
            # A window that has already ended cannot seed a new session.
            rules = conn.execute("""
                SELECT rule_id,activation_id,requested_json,registered_at
                FROM rules WHERE device_id=? AND enabled=1 AND deleted=0
                AND (json_extract(requested_json,'$.options.end_at') IS NULL
                     OR json_extract(requested_json,'$.options.end_at')>?)
            """, (self.scope[0], now)).fetchall()
            if not rules:
                raise ValueError("Enable and sync at least one rule")
            conn.execute("INSERT INTO night_sessions VALUES(?,?,?,?,?,NULL,?)",
                         (session_id, *self.scope, now, deadline, now))
            for row in rules:
                conn.execute("INSERT INTO night_rules VALUES(?,?,?,?,?,NULL)",
                             (session_id, row["rule_id"], row["activation_id"], row["requested_json"], row["registered_at"]))
            self._load_symbols(conn)

    def stop(self, session_id: str):
        now = self.clock()
        with self.store._transaction() as conn:
            self._expire(conn, now)
            row = self.latest(conn, session_id)
            if row is None:
                raise ValueError("Unknown session")
            conn.execute("UPDATE night_sessions SET ended=? WHERE id=? AND ended IS NULL",
                         (max(now, row["started"]), session_id))
            self._load_symbols(conn)

    def changed(self, conn, rule_id, rule: RuleWrite, now):
        if now >= self._deadline:
            return
        session = self._active(conn)
        if session is None:
            return
        conn.execute("UPDATE night_rules SET retired=? WHERE session_id=? AND rule_id=? AND retired IS NULL",
                     (now, session["id"], rule_id))
        end = (rule.options or {}).get("end_at")
        if rule.enabled and not rule.deleted and (end is None or now < end):
            conn.execute("INSERT INTO night_rules VALUES(?,?,?,?,?,NULL)",
                         (session["id"], rule_id, rule.activation_id, rule.model_dump_json(), now))
        self._load_symbols(conn)

    def _gap(self, conn, symbol, started_at, noticed_at, reason):
        conn.execute("INSERT OR IGNORE INTO night_gaps(device,test,symbol,started,noticed,reason) VALUES(?,?,?,?,?,?)",
                     (*self.scope, symbol, min(started_at, noticed_at), noticed_at, reason))
        self._segments.pop(symbol, None)

    def gap(self, symbol, started_at, noticed_at, reason):
        with self.store._transaction() as conn:
            self._gap(conn, symbol, started_at, noticed_at, reason)

    def recovered(self, symbol, now):
        # An admitted tick also closes a persisted gap from a previous process.
        with self.store._transaction() as conn:
            conn.execute("UPDATE night_gaps SET ended=? WHERE device=? AND test=? AND symbol=? AND ended IS NULL",
                         (now, *self.scope, symbol))

    def _segment(self, symbol):
        subscribed = self.subscription_time(symbol)
        if self._subscriptions.get(symbol) != subscribed:
            self._segments.pop(symbol, None)
            self._subscriptions[symbol] = subscribed
        if symbol not in self._segments:
            self._serial += 1
            self._segments[symbol] = f"{self._run}:{self._serial}"
        return self._segments[symbol]

    def admit(self, conn, tick: TradeTick, now: int):
        if int(tick.is_test) != self.scope[1]:
            return
        segment = self._segment(tick.symbol)
        conn.execute(
            "INSERT INTO night_ticks(device,test,symbol,source,trade_key,stamp,seen,price,volume,open_price,"
            "previous_close,open_at,previous_close_at,segment) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*self.scope, tick.symbol, tick.source, tick.trade_key, tick.market_time_ns, now,
             tick.price, tick.volume, tick.open_price, tick.previous_close, tick.open_at, tick.previous_close_at, segment),
        )
        conn.execute("UPDATE night_gaps SET ended=? WHERE device=? AND test=? AND symbol=? AND ended IS NULL",
                     (now, *self.scope, tick.symbol))

    def pulse(self, confirmed: dict[str, int]):
        """Persist confirmed stream coverage separately from sporadic eligible prints."""
        now = self.clock()
        if not confirmed and not self._deadline and not self._segments:
            return
        with self.store._transaction() as conn:
            self._expire(conn, now)
            if self._deadline:
                conn.execute("UPDATE night_sessions SET last_seen=? WHERE device=? AND test=? AND ended IS NULL",
                             (now, *self.scope))
            for symbol in tuple(self._segments):
                if symbol not in confirmed:
                    self._segments.pop(symbol, None)
            for symbol, since in confirmed.items():
                segment = self._segment(symbol)
                row = conn.execute("SELECT seen FROM night_coverage WHERE device=? AND test=? AND symbol=? AND segment=?",
                                   (*self.scope, symbol, segment)).fetchone()
                if row and now - row[0] > PULSE_MS * 3:
                    self._gap(conn, symbol, row[0], now, "observation_interrupted")
                    segment = self._segment(symbol)
                conn.execute("INSERT INTO night_coverage VALUES(?,?,?,?,?,?) "
                             "ON CONFLICT(device,test,symbol,segment) DO UPDATE SET seen=excluded.seen",
                             (*self.scope, symbol, segment, max(now - PULSE_MS, min(now, since)), now))

    def ticks(self, conn, symbols, start, end):
        slots = ",".join("?" for _ in symbols)
        return conn.execute(
            "SELECT symbol,price,stamp,source,trade_key,seen,segment,test,volume,open_price,"
            "previous_close,open_at,previous_close_at FROM night_ticks "
            f"WHERE device=? AND test=? AND symbol IN ({slots}) "
            "AND stamp BETWEEN ? AND ? ORDER BY " + ("stamp,id" if len(symbols) == 1 else "id"),
            (*self.scope, *symbols, start * 1_000_000, (end + 1) * 1_000_000 - 1),
        )

    def prices(self, conn, symbol, start, end):
        return conn.execute(
            "SELECT price,stamp,segment,open_price,previous_close,open_at FROM night_ticks "
            "WHERE device=? AND test=? AND symbol=? AND stamp BETWEEN ? AND ? ORDER BY stamp,id",
            (*self.scope, symbol, start * 1_000_000, (end + 1) * 1_000_000 - 1),
        )

    def covered(self, conn, symbol, start, end) -> bool:
        """A continuous subscription AND a print in the requested regular interval.

        A peer may be subscribed all night without a single usable observation.
        Test each dependency independently in reports and previews.
        """
        if end < start:
            return False
        if conn.execute("SELECT 1 FROM night_gaps WHERE device=? AND test=? AND symbol=? "
                        "AND started<=? AND (ended IS NULL OR ended>?) LIMIT 1",
                        (*self.scope, symbol, end, start)).fetchone():
            return False
        if not conn.execute(
            "SELECT 1 FROM night_coverage WHERE device=? AND test=? AND symbol=? AND started<=? AND seen>=? LIMIT 1",
            (*self.scope, symbol, start, end)).fetchone():
            return False
        return bool(conn.execute(
            "SELECT 1 FROM night_ticks WHERE device=? AND test=? AND symbol=? AND stamp BETWEEN ? AND ? LIMIT 1",
            (*self.scope, symbol, start * 1_000_000, (end + 1) * 1_000_000 - 1)).fetchone())
