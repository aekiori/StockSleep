"""Rule snapshots, revision policy and delivery eligibility on the caller's connection."""
from __future__ import annotations

import json
import sqlite3

from . import conditions
from .models import RuleWrite


class Conflict(Exception):
    pass


class NotFound(Exception):
    pass


def condition(row: sqlite3.Row) -> dict:
    requested = json.loads(row["requested_json"])
    return {name: requested[name] for name in ("target_price", "window_minutes", "change_percent", "options", "conditions")
            if name in requested}


_SNAPSHOT = """
SELECT r.*,a.fired_event_id FROM rules r
LEFT JOIN activations a ON a.rule_id=r.rule_id AND a.activation_id=r.activation_id
"""
_RULE_ORDER = " ORDER BY r.registered_at,r.rule_id"


def _rule(row: sqlite3.Row) -> dict:
    return {
        "rule_id": row["rule_id"], "symbol": row["symbol"], "currency": row["currency"],
        **condition(row), "direction": row["direction"],
        "version": row["version"], "activation_id": row["activation_id"],
        "enabled": bool(row["enabled"]), "deleted": bool(row["deleted"]),
        "registered_at": row["registered_at"],
        "triggered": row["fired_event_id"] is not None, "triggered_event_id": row["fired_event_id"],
    }


def all_rules(conn: sqlite3.Connection, device_id: str) -> list[dict]:
    rows = conn.execute(_SNAPSHOT + "WHERE r.device_id=?" + _RULE_ORDER, (device_id,))
    return [_rule(row) for row in rows]


def rules_for(conn: sqlite3.Connection, device_id: str, rule_ids: list[str]) -> list[dict]:
    # The authenticated endpoint bounds the batch. Only placeholder count
    # affects the SQL text. Unknown and foreign IDs produce no row.
    # A paired device owns almost every row. Tell SQLite this so it can
    # seek by rule_id instead of scanning that device's entire history.
    slots = ",".join("?" for _ in rule_ids)
    rows = conn.execute(_SNAPSHOT + f"WHERE likely(r.device_id=?) AND r.rule_id IN ({slots})" + _RULE_ORDER,
                        (device_id, *rule_ids))
    return [_rule(row) for row in rows]


def get_rule(conn: sqlite3.Connection, device_id: str, rule_id: str) -> dict:
    row = conn.execute(_SNAPSHOT + "WHERE r.rule_id=? AND r.device_id=?", (rule_id, device_id)).fetchone()
    if row is None:
        raise NotFound("Rule not found")
    return _rule(row)


def canonical(rule: RuleWrite) -> str:
    return json.dumps(rule.model_dump(), sort_keys=True, separators=(",", ":"))


def check_write(conn: sqlite3.Connection, device_id: str, rule_id: str, rule: RuleWrite,
                requested: str) -> tuple[dict | None, bool]:
    """Return an exact retry's snapshot and whether an older revision needs retiring."""
    prior = conn.execute(_SNAPSHOT + "WHERE r.rule_id=?", (rule_id,)).fetchone()
    if not prior:
        return None, False
    if prior["device_id"] != device_id:
        raise Conflict("Rule belongs to another device")
    if rule.version < prior["version"]:
        raise Conflict("Stale rule version")
    if rule.version == prior["version"]:
        if requested != prior["requested_json"]:
            raise Conflict("Conflicting write at the same rule version")
        return _rule(prior), False
    if prior["deleted"] and not rule.deleted:
        raise Conflict("A deletion tombstone cannot be resurrected; create a new rule")
    if conn.execute("SELECT 1 FROM activations WHERE rule_id=? AND activation_id=?",
                    (rule_id, rule.activation_id)).fetchone():
        raise Conflict("Every new version requires a new activation_id")
    return None, True


def replace_rule(conn: sqlite3.Connection, device_id: str, rule_id: str, rule: RuleWrite,
                 requested: str, now: int, *, retire_previous: bool) -> None:
    if retire_previous:
        conditions.retire(conn, rule_id)
        conn.execute("UPDATE activations SET active=0 WHERE rule_id=?", (rule_id,))
        conn.execute(
            "UPDATE outbox SET status='invalidated' WHERE event_id IN "
            "(SELECT event_id FROM events WHERE rule_id=?) AND status IN ('pending','accepted','sending')",
            (rule_id,),
        )
    # Old databases require a non-null target. For movement rules the
    # empty sentinel is private. requested_json owns the exact condition.
    conn.execute(
        "INSERT INTO rules VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(rule_id) DO UPDATE SET "
        "symbol=excluded.symbol,currency=excluded.currency,target_price=excluded.target_price,"
        "direction=excluded.direction,version=excluded.version,activation_id=excluded.activation_id,"
        "enabled=excluded.enabled,deleted=excluded.deleted,registered_at=excluded.registered_at,"
        "requested_json=excluded.requested_json",
        (rule_id, device_id, rule.symbol, rule.currency, rule.target_price or "", rule.direction,
         rule.version, rule.activation_id, int(rule.enabled), int(rule.deleted), now, requested),
    )
    conn.execute(
        "INSERT INTO activations(rule_id,activation_id,version,registered_at,active) VALUES (?,?,?,?,?)",
        (rule_id, rule.activation_id, rule.version, now, int(rule.enabled and not rule.deleted)),
    )


def record_only(conn: sqlite3.Connection, device_id: str, now: int, *, allow_empty: bool,
                market: int | None = None) -> bool:
    """Check the union of eligible rules at each instant, across every symbol.

    An ended window can match a delayed trade only if its current activation
    was registered by market time, as in Store.ingest. Always protect a rule
    active now, even if the trade predates it. An omitted action is a ring.
    """
    value, = conn.execute("""
        SELECT min(json_extract(requested_json,'$.options.action') IS 'record')
        FROM rules
        WHERE device_id=:device AND enabled=1 AND deleted=0 AND (
            json_extract(requested_json,'$.options.start_at') IS NULL OR
            (json_extract(requested_json,'$.options.start_at')<=:now AND
             json_extract(requested_json,'$.options.end_at')>:now) OR
            (:market IS NOT NULL AND registered_at<=:market AND
             json_extract(requested_json,'$.options.start_at')<=:market AND
             json_extract(requested_json,'$.options.end_at')>:market)
        )
    """, {"device": device_id, "now": now, "market": market}).fetchone()
    return bool(allow_empty) if value is None else bool(value)


def active_symbols(conn: sqlite3.Connection, device_id: str, now: int) -> set[str]:
    # Pre-subscribe for an upcoming start. The matcher excludes pre-start
    # prints from its history. Ended windows no longer need a subscription.
    symbols = set()
    for symbol, peer in conn.execute("""
        SELECT symbol,json_extract(requested_json,'$.options.peer_symbol')
        FROM rules WHERE device_id=? AND enabled=1 AND deleted=0
        AND (json_extract(requested_json,'$.options.end_at') IS NULL
             OR json_extract(requested_json,'$.options.end_at')>?)
    """, (device_id, now)):
        symbols.add(symbol)
        if peer:
            symbols.add(peer)
    return symbols
