from __future__ import annotations

import json
import logging
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from . import conditions, movement, storage_delivery, storage_io, storage_rules
from .models import RuleWrite, TradeTick, price_decimal, utc_ms
from .storage_rules import Conflict as Conflict, NotFound as NotFound


class DeliveryUnavailable(Exception):
    """A rule that needs delivery is eligible while the sender is unavailable."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
 device_id TEXT PRIMARY KEY, fcm_token TEXT NOT NULL, token_invalid INTEGER NOT NULL DEFAULT 0,
 updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rules (
 rule_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, symbol TEXT NOT NULL, currency TEXT NOT NULL,
 target_price TEXT NOT NULL, direction TEXT NOT NULL, version INTEGER NOT NULL,
 activation_id TEXT NOT NULL, enabled INTEGER NOT NULL, deleted INTEGER NOT NULL,
 registered_at INTEGER NOT NULL, requested_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS activations (
 rule_id TEXT NOT NULL, activation_id TEXT NOT NULL, version INTEGER NOT NULL,
 registered_at INTEGER NOT NULL, active INTEGER NOT NULL, fired_event_id TEXT,
 PRIMARY KEY(rule_id, activation_id), FOREIGN KEY(rule_id) REFERENCES rules(rule_id)
);
CREATE TABLE IF NOT EXISTS events (
 event_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, rule_id TEXT NOT NULL,
 activation_id TEXT NOT NULL, rule_version INTEGER NOT NULL, payload TEXT NOT NULL,
 source TEXT NOT NULL, trade_key TEXT NOT NULL, detected_at INTEGER NOT NULL,
 expires_at INTEGER NOT NULL, ack_stage TEXT, source_retracted_at INTEGER,
 retraction_kind TEXT, UNIQUE(rule_id, activation_id), FOREIGN KEY(rule_id) REFERENCES rules(rule_id)
);
CREATE TABLE IF NOT EXISTS outbox (
 event_id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending',
 next_attempt_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 fcm_accepted_at INTEGER, last_error TEXT, FOREIGN KEY(event_id) REFERENCES events(event_id)
);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox(status, next_attempt_at);
CREATE TABLE IF NOT EXISTS outbox_attempts (
 event_id TEXT NOT NULL, attempt INTEGER NOT NULL, started_at INTEGER NOT NULL,
 completed_at INTEGER, outcome TEXT, error_code TEXT, fcm_message_id TEXT,
 PRIMARY KEY(event_id, attempt), FOREIGN KEY(event_id) REFERENCES events(event_id)
);
CREATE TABLE IF NOT EXISTS ack_history (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL, stage TEXT NOT NULL,
 observed_at INTEGER NOT NULL, applied INTEGER NOT NULL, FOREIGN KEY(event_id) REFERENCES events(event_id)
);
CREATE TABLE IF NOT EXISTS observed_trades (
 source TEXT NOT NULL, trade_key TEXT NOT NULL, symbol TEXT NOT NULL,
 market_time_ns INTEGER NOT NULL, observed_at INTEGER NOT NULL,
 status TEXT NOT NULL, PRIMARY KEY(source, trade_key)
);
CREATE INDEX IF NOT EXISTS observed_trade_age ON observed_trades(observed_at);
CREATE TABLE IF NOT EXISTS watermarks (
 source TEXT NOT NULL, symbol TEXT NOT NULL, market_time_ns INTEGER NOT NULL,
 PRIMARY KEY(source, symbol)
);
CREATE TABLE IF NOT EXISTS source_changes (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, symbol TEXT NOT NULL,
 trade_keys_json TEXT NOT NULL, market_time_ns INTEGER NOT NULL, observed_at INTEGER NOT NULL,
 kind TEXT NOT NULL, details_json TEXT
);
CREATE TABLE IF NOT EXISTS delivery_state (
 device_id TEXT PRIMARY KEY, last_attempt_at INTEGER NOT NULL, last_accepted_at INTEGER,
 last_error TEXT, last_error_at INTEGER
);
CREATE INDEX IF NOT EXISTS events_by_trade ON events(source, trade_key);
CREATE INDEX IF NOT EXISTS rules_by_symbol ON rules(device_id, symbol, enabled, deleted);
CREATE INDEX IF NOT EXISTS rules_enabled ON rules(device_id,symbol) WHERE enabled=1 AND deleted=0;
""" + movement.SCHEMA + conditions.SCHEMA


class Store:
    def __init__(self, database: Path, device_id: str, clock: Callable[[], int] = utc_ms,
                 trade_retention_ms: int = 86_400_000):
        self.database = database
        self.device_id = device_id
        self.clock = clock
        self.trade_retention_ms = max(86_400_000, trade_retention_ms)
        self._lock = threading.RLock()
        self._initialized_file = None
        self._live: storage_io.LiveConnection | None = None
        # Only attempts explicitly returned by their owner may be recovered
        # while this process is alive. An SDK call can outlive any lease.
        self._returned: dict[tuple[str, int], storage_delivery.SendResult | None] = {}
        self.on_events_committed: Callable[[], None] | None = None
        self.on_rule: Callable[[sqlite3.Connection, str, RuleWrite, int], None] | None = None
        self.on_trade: Callable[[sqlite3.Connection, TradeTick, int], None] | None = None

    def initialize(self) -> None:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            # A restart breaks continuous observation, including in TEST mode.
            # Durable events, their references and trade dedup survive.
            conn.execute("UPDATE movement_windows SET rule_id=NULL WHERE rule_id IS NOT NULL")
            conn.execute("UPDATE condition_windows SET rule_id=NULL WHERE rule_id IS NOT NULL")
            # A process may die after sending and before persisting its receipt.
            # Recover that work with the immutable original event identifier.
            conn.execute(
                "UPDATE outbox SET status='pending', next_attempt_at=? WHERE status='sending'",
                (self.clock(),),
            )
            conn.execute(
                "UPDATE outbox_attempts SET outcome='interrupted' WHERE completed_at IS NULL AND outcome IS NULL"
            )
            if self._uses_server_file():
                self._initialized_file = self.database.stat()

    def _uses_server_file(self) -> bool:
        # In-memory replay and the isolated observer own their connection
        # lifetime. Never open an additional database behind their backs.
        return str(self.database) != ":memory:" and type(self)._connection is Store._connection

    def start_live_io(self) -> None:
        """After initialize(), reuse one connection until the server lifespan ends."""
        with self._lock:
            if not self._uses_server_file():
                return
            if self._initialized_file is None:
                raise RuntimeError("Initialize the Store before starting live I/O")
            if self._live is None:
                self._live = storage_io.LiveConnection(self.database, self._initialized_file)
            else:
                self._live.check(self.database)

    def stop_live_io(self) -> None:
        """Drain an in-flight operation before releasing the process lock."""
        with self._lock:
            if self._live is not None:
                self._live.close()
                self._live = None

    @contextmanager
    def _connection(self):
        with self._lock:
            if self._live is not None:
                with self._live.borrow(self.database) as conn:
                    yield conn
                return
            conn = storage_io.connect(self.database)
            try:
                yield conn
            finally:
                conn.close()

    @contextmanager
    def _transaction(self):
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                # A SQLite trigger or I/O error can already have rolled back.
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def register_device(self, token: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO devices(device_id,fcm_token,updated_at) VALUES (?,?,?) "
                "ON CONFLICT(device_id) DO UPDATE SET fcm_token=excluded.fcm_token, token_invalid=0, updated_at=excluded.updated_at",
                (self.device_id, token, self.clock()),
            )

    def device_token(self) -> str | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT fcm_token FROM devices WHERE device_id=? AND token_invalid=0", (self.device_id,)
            ).fetchone()
            return row[0] if row and row[0] else None

    def delivery_health(self) -> dict:
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM delivery_state WHERE device_id=?", (self.device_id,)).fetchone()
            return {"last_attempt_at": row["last_attempt_at"] if row else None,
                    "last_accepted_at": row["last_accepted_at"] if row else None,
                    "last_error": row["last_error"] if row else None,
                    "last_error_at": row["last_error_at"] if row else None}

    def invalidate_token(self, token: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                "UPDATE devices SET token_invalid=1 WHERE device_id=? AND fcm_token=?", (self.device_id, token)
            )

    def rules(self) -> list[dict]:
        with self._connection() as conn:
            return storage_rules.all_rules(conn, self.device_id)

    def rules_for(self, rule_ids: list[str]) -> list[dict]:
        """Read only requested local rules, including tombstones, in rules() order."""
        if not rule_ids:
            return []
        with self._connection() as conn:
            return storage_rules.rules_for(conn, self.device_id, rule_ids)

    def get_rule(self, rule_id: str) -> dict:
        with self._connection() as conn:
            return storage_rules.get_rule(conn, self.device_id, rule_id)

    def check_write(self, rule_id: str, rule: RuleWrite) -> dict | None:
        """Preflight a retry before optional network validation."""
        requested = storage_rules.canonical(rule)
        with self._connection() as conn:
            retry, _ = storage_rules.check_write(conn, self.device_id, rule_id, rule, requested)
            return retry

    def write_rule(self, rule_id: str, rule: RuleWrite) -> dict:
        requested = storage_rules.canonical(rule)
        with self._transaction() as conn:
            retry, replace = storage_rules.check_write(conn, self.device_id, rule_id, rule, requested)
            if retry is not None:
                return retry
            now = self.clock()
            storage_rules.replace_rule(conn, self.device_id, rule_id, rule, requested, now, retire_previous=replace)
            if self.on_rule is not None:
                self.on_rule(conn, rule_id, rule, now)
            return storage_rules.get_rule(conn, self.device_id, rule_id)

    def record_only(self, *, allow_empty: bool = False) -> bool:
        """Current delivery eligibility. Guarded ingestion repeats this in the write transaction."""
        with self._connection() as conn:
            return storage_rules.record_only(conn, self.device_id, self.clock(), allow_empty=allow_empty)

    def active_symbols(self) -> set[str]:
        with self._connection() as conn:
            return storage_rules.active_symbols(conn, self.device_id, self.clock())

    def feed_symbols(self) -> set[str]:
        # Keep observing corrections for recent triggered trades even though
        # their activations have been consumed. That never rearms the rule.
        with self._connection() as conn:
            recent = conn.execute(
                "SELECT payload FROM events WHERE device_id=? AND source LIKE 'alpaca:%' AND detected_at>=? AND source_retracted_at IS NULL",
                (self.device_id, self.clock() - 86_400_000),
            ).fetchall()
            symbols = storage_rules.active_symbols(conn, self.device_id, self.clock())
            for row in recent:
                event = json.loads(row[0])
                symbols.add(event["symbol"])
                if peer := event.get("options", {}).get("peer_symbol"):
                    symbols.add(peer)
            return symbols

    def reset_movement_history(self, symbols: set[str]) -> None:
        """Called on broken observation or resubscription, before new prints are admitted."""
        if not symbols:
            return
        with self._transaction() as conn:
            for row in conn.execute(
                "SELECT rule_id,symbol,json_extract(requested_json,'$.options.peer_symbol') AS peer "
                "FROM rules WHERE device_id=? AND enabled=1 AND deleted=0", (self.device_id,)
            ).fetchall():
                if row["symbol"] in symbols or row["peer"] in symbols:
                    conditions.retire(conn, row["rule_id"])

    def ingest(self, tick: TradeTick, event_age_ms: int, *, only_rule_id: str | None = None,
               require_record_only: bool = False) -> list[dict]:
        """Caller validates source/session/freshness; the tx enforces activation and dedup."""
        price = price_decimal(tick.price)
        if event_age_ms <= 0:
            raise ValueError("An explicit positive delivery age is required")
        with self._transaction() as conn:
            # Sample the clock after BEGIN IMMEDIATE. An edit or a time-window
            # boundary may have intervened since the feed's advisory check.
            now = self.clock()
            if require_record_only and not storage_rules.record_only(
                conn, self.device_id, now, market=tick.market_time_ms, allow_empty=True
            ):
                raise DeliveryUnavailable("delivery_not_ready")
            if conn.execute(
                "SELECT 1 FROM observed_trades WHERE source=? AND trade_key=?", (tick.source, tick.trade_key)
            ).fetchone():
                return []
            mark = conn.execute(
                "SELECT market_time_ns FROM watermarks WHERE source=? AND symbol=?", (tick.source, tick.symbol)
            ).fetchone()
            if mark and tick.market_time_ns < mark[0]:
                return []
            conn.execute("INSERT INTO observed_trades VALUES (?,?,?,?,?,?)", (
                tick.source, tick.trade_key, tick.symbol, tick.market_time_ns, now, "observed"
            ))
            conn.execute(
                "INSERT INTO watermarks VALUES (?,?,?) ON CONFLICT(source,symbol) DO UPDATE SET market_time_ns=excluded.market_time_ns",
                (tick.source, tick.symbol, tick.market_time_ns),
            )
            if self.on_trade is not None:
                self.on_trade(conn, tick, now)
            first_today = mark is None or mark[0] // movement.DAY_NS < tick.market_time_ns // movement.DAY_NS
            query = (
                "SELECT r.* FROM rules r JOIN activations a ON r.rule_id=a.rule_id AND r.activation_id=a.activation_id "
                "WHERE r.device_id=? AND (r.symbol=? OR json_extract(r.requested_json,'$.options.peer_symbol')=?) "
                "AND r.enabled=1 AND r.deleted=0 AND a.active=1 "
                "AND a.fired_event_id IS NULL AND r.registered_at <= ?"
            )
            parameters: list = [self.device_id, tick.symbol, tick.symbol, tick.market_time_ms]
            if only_rule_id:
                query += " AND r.rule_id=?"
                parameters.append(only_rule_id)
            events = []
            queued = False
            for row in conn.execute(query, parameters).fetchall():
                condition = storage_rules.condition(row)
                match = conditions.evaluate(conn, row, condition, tick, price, first_today=first_today)
                if match is None:
                    continue
                needs_delivery = condition.get("options", {}).get("action") != "record"
                if require_record_only and needs_delivery:
                    # Even a transaction-local callback cannot turn a guarded
                    # journal write into delivery.
                    raise DeliveryUnavailable("delivery_not_ready")
                event = {
                    "event_id": str(uuid.uuid4()), "rule_id": row["rule_id"], "rule_version": row["version"],
                    "activation_id": row["activation_id"], "symbol": row["symbol"], "currency": row["currency"],
                    **condition, "trigger_price": tick.price, "direction": match.winning_direction or row["direction"],
                    "market_event_time": tick.market_time_ms, "detected_at": now, "expires_at": now + event_age_ms,
                    "is_test": tick.is_test,
                }
                conn.execute(
                    "INSERT INTO events(event_id,device_id,rule_id,activation_id,rule_version,payload,source,trade_key,detected_at,expires_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (event["event_id"], self.device_id, row["rule_id"], row["activation_id"], row["version"],
                     json.dumps(event, separators=(",", ":")), tick.source, tick.trade_key, now, event["expires_at"]),
                )
                if match.reference_key is not None:
                    conn.execute(
                        "INSERT INTO movement_references(event_id,source,trade_key) VALUES (?,?,?)",
                        (event["event_id"], tick.source, match.reference_key),
                    )
                conditions.link_evidence(conn, event, tick, match)
                conditions.retire(conn, row["rule_id"])
                # Record-only events consume the activation durably but have
                # no delivery row, including after a restart or a lost reply.
                if needs_delivery:
                    conn.execute(
                        "INSERT INTO outbox(event_id,next_attempt_at) VALUES (?,?)", (event["event_id"], now)
                    )
                    queued = True
                conn.execute(
                    "UPDATE activations SET active=0,fired_event_id=? WHERE rule_id=? AND activation_id=?",
                    (event["event_id"], row["rule_id"], row["activation_id"]),
                )
                conn.execute("UPDATE rules SET enabled=0 WHERE rule_id=?", (row["rule_id"],))
                events.append(event)
        # Outside the transaction and connection lock. Wake once per batch even
        # when several activations fired. Polling still recovers a failed wake.
        wake = self.on_events_committed
        if queued and wake is not None:
            try:
                wake()
            except Exception as error:
                logging.getLogger("stocksleep").error("Outbox wake failed: %s", type(error).__name__)
        return events

    def retract(self, source: str, trade_keys: list[str], symbol: str, market_time_ns: int, kind: str,
                details: dict | None = None) -> int:
        """Preserve the alert history; do not turn a correction into a new live trigger."""
        now = self.clock()
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO source_changes(source,symbol,trade_keys_json,market_time_ns,observed_at,kind,details_json) "
                "VALUES (?,?,?,?,?,?,?)",
                (source, symbol, json.dumps(trade_keys), market_time_ns, now, kind,
                 json.dumps(details, default=str, separators=(",", ":")) if details is not None else None),
            )
            affected = 0
            for key in dict.fromkeys(trade_keys):
                conn.execute(
                    "INSERT INTO observed_trades VALUES (?,?,?,?,?,?) ON CONFLICT(source,trade_key) DO UPDATE SET status=excluded.status",
                    (source, key, symbol, market_time_ns, now, kind),
                )
                conn.execute(
                    "DELETE FROM movement_samples WHERE window_id IN "
                    "(SELECT id FROM movement_windows WHERE source=? AND rule_id IS NOT NULL) AND trade_key=?",
                    (source, key),
                )
                conditions.retract(conn, source, key)
                ids = conn.execute(
                    "SELECT event_id FROM events WHERE source_retracted_at IS NULL AND event_id IN ("
                    "SELECT event_id FROM events WHERE source=? AND trade_key=? UNION "
                    "SELECT event_id FROM movement_references WHERE source=? AND trade_key=? UNION "
                    "SELECT event_id FROM condition_references WHERE source=? AND trade_key=?)",
                    (source, key, source, key, source, key),
                ).fetchall()
                for row in ids:
                    conn.execute(
                        "UPDATE events SET source_retracted_at=?,retraction_kind=? WHERE event_id=?", (now, kind, row[0])
                    )
                    conn.execute(
                        "UPDATE outbox SET status='retracted' WHERE event_id=? AND status IN ('pending','accepted','sending')", (row[0],)
                    )
                affected += len(ids)
            return affected

    def ack(self, event_id: str, stage: str) -> dict:
        with self._transaction() as conn:
            return storage_delivery.ack(conn, self.device_id, event_id, stage, self.clock())

    def event(self, event_id: str) -> dict:
        with self._connection() as conn:
            return storage_delivery.event(conn, self.device_id, event_id)

    def claim_delivery(self, limit: int = 20) -> list[dict]:
        with self._lock:
            self._finish_returned()
            claims = []
            try:
                with self._transaction() as conn:
                    claims = storage_delivery.claim(conn, self.device_id, self.clock(), limit)
            except BaseException:
                # If COMMIT was ambiguous, reconcile the exact claim before
                # another attempt can reuse its number after a rollback.
                for claim in claims:
                    self.interrupt_delivery(claim["event"]["event_id"], claim["attempt"])
                raise
            return claims

    def can_send(self, event_id: str) -> bool:
        with self._connection() as conn:
            return storage_delivery.can_send(conn, self.device_id, event_id, self.clock())

    def complete_delivery(self, event_id: str, attempt: int, *, message_id: str | None = None,
                          error_code: str | None = None, resend_ms: int = 5000, skipped: bool = False,
                          invalid_token: str | None = None) -> None:
        result = storage_delivery.SendResult(self.clock(), message_id, error_code, resend_ms, skipped, invalid_token)
        with self._lock:
            self._returned[event_id, attempt] = result
            self._finish_returned()

    def interrupt_delivery(self, event_id: str, attempt: int) -> None:
        # The DB itself may be unavailable. A known receipt takes precedence
        # over an exception raised while trying to persist that receipt.
        with self._lock:
            self._returned.setdefault((event_id, attempt), None)

    def _finish_returned(self) -> None:
        """Called under _lock. Keep the original result until commit is confirmed."""
        if not self._returned:
            return
        with self._transaction() as conn:
            now = self.clock()
            for (event_id, attempt), result in self._returned.items():
                storage_delivery.complete(conn, self.device_id, event_id, attempt, result, now)
        self._returned.clear()

    def maintain(self) -> None:
        with self._lock:
            self._finish_returned()
        with self._transaction() as conn:
            now = self.clock()
            storage_delivery.expire(conn, now)
            # Dispatch calls maintain() *before* claiming a send. Let the first
            # attempt proceed without waiting for bulk history reclamation.
            if conn.execute(
                "SELECT 1 FROM outbox WHERE status='pending' AND attempts=0 AND next_attempt_at<=? LIMIT 1",
                (now,),
            ).fetchone():
                return
            movement.discard_retired(conn)
            conditions.discard_retired(conn)
            # Keep event-linked identities and all correction evidence. Source IDs
            # are date-qualified; >24h ordinary ticks cannot pass the live-age gate.
            conn.execute(
                "DELETE FROM observed_trades WHERE rowid IN ("
                "SELECT rowid FROM observed_trades WHERE status='observed' AND observed_at<? "
                "AND NOT EXISTS (SELECT 1 FROM events WHERE events.source=observed_trades.source AND events.trade_key=observed_trades.trade_key) "
                "AND NOT EXISTS (SELECT 1 FROM movement_references m WHERE m.source=observed_trades.source AND m.trade_key=observed_trades.trade_key) "
                "AND NOT EXISTS (SELECT 1 FROM condition_references c WHERE c.source=observed_trades.source AND c.trade_key=observed_trades.trade_key) "
                "ORDER BY observed_at LIMIT 2000)",
                (now - self.trade_retention_ms,),
            )

    def outbox_summary(self) -> dict:
        with self._connection() as conn:
            counts = {row[0]: row[1] for row in conn.execute("SELECT status,COUNT(*) FROM outbox GROUP BY status")}
            corrected = conn.execute("SELECT COUNT(*) FROM events WHERE source_retracted_at IS NOT NULL").fetchone()[0]
            return {"counts": counts, "source_retracted_events": corrected}
