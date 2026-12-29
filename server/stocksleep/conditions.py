"""Transactional condition evaluation shared by Store ingestion and isolated replay.

Callers admit regular-session prints and signal interruptions. Never infer a
new trade from a timer, a peer update or accumulated volume alone.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from . import movement
from .models import MOVEMENT_DIRECTIONS, TradeTick, price_decimal


FIVE_MINUTES = 5 * movement.MINUTE_NS
PEER_FRESH_NS = 5_000_000_000
OPEN_FRESH_NS = 5_000_000_000
NEW_YORK = ZoneInfo("America/New_York")
SCHEMA = """
CREATE TABLE IF NOT EXISTS condition_windows (
 id INTEGER PRIMARY KEY, rule_id TEXT, activation_id TEXT NOT NULL,
 source TEXT NOT NULL, is_test INTEGER NOT NULL, market_day INTEGER NOT NULL,
 hold_start INTEGER, hold_key TEXT, volume_start INTEGER,
 UNIQUE(rule_id, activation_id, source, is_test)
);
CREATE TABLE IF NOT EXISTS condition_samples (
 id INTEGER PRIMARY KEY, window_id INTEGER NOT NULL REFERENCES condition_windows(id),
 kind TEXT NOT NULL, market_ns INTEGER NOT NULL, trade_key TEXT NOT NULL,
 value TEXT NOT NULL, price_order TEXT
);
CREATE INDEX IF NOT EXISTS condition_time ON condition_samples(window_id, kind, market_ns);
CREATE INDEX IF NOT EXISTS condition_price ON condition_samples(window_id, kind, price_order, market_ns);
CREATE INDEX IF NOT EXISTS condition_trade ON condition_samples(window_id, trade_key);
CREATE TABLE IF NOT EXISTS condition_references (
 event_id TEXT NOT NULL REFERENCES events(event_id), source TEXT NOT NULL, trade_key TEXT NOT NULL,
 PRIMARY KEY(source,trade_key,event_id)
);
CREATE TABLE IF NOT EXISTS condition_volume_ranges (
 event_id TEXT PRIMARY KEY REFERENCES events(event_id), source TEXT NOT NULL,
 symbol TEXT NOT NULL, through_ns INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS condition_volume_end ON condition_volume_ranges(source,symbol,through_ns);
"""


@dataclass
class Match:
    evidence: dict = field(default_factory=dict)
    reference_key: str | None = None
    support_keys: list[str] = field(default_factory=list)
    winning_direction: str | None = None


def retire(conn, rule_id: str) -> None:
    movement.retire(conn, rule_id)
    conn.execute("UPDATE condition_windows SET rule_id=NULL WHERE rule_id=?", (rule_id,))


def retract(conn, source, key):
    # Corrections are not new prints. Peer extrema can be recomputed from
    # remaining samples. A corrected cumulative history needs fresh coverage.
    conn.execute(
        "UPDATE condition_windows SET hold_start=NULL,hold_key=NULL "
        "WHERE source=? AND rule_id IS NOT NULL AND hold_key=?", (source, key)
    )
    conn.execute(
        "UPDATE condition_windows SET volume_start=NULL WHERE source=? AND rule_id IS NOT NULL AND EXISTS "
        "(SELECT 1 FROM condition_samples s WHERE s.window_id=condition_windows.id "
        "AND s.trade_key=? AND s.kind='volume')", (source, key)
    )
    conn.execute(
        "DELETE FROM condition_samples WHERE window_id IN "
        "(SELECT id FROM condition_windows WHERE source=? AND rule_id IS NOT NULL) "
        "AND trade_key=? AND kind='peer'", (source, key)
    )
    # Resolve a volume dependency on cancellation, not by copying every
    # contributing trade to the outbox transaction. The trigger's observed
    # order excludes later prints at the same market timestamp. A trade that
    # was never seen has a new rowid and cannot invalidate a prior event.
    conn.execute(
        "INSERT OR IGNORE INTO condition_references(event_id,source,trade_key) "
        "SELECT v.event_id,t.source,t.trade_key FROM observed_trades t "
        "JOIN condition_volume_ranges v ON v.source=t.source AND v.symbol=t.symbol "
        "AND v.through_ns>=t.market_time_ns AND v.through_ns<t.market_time_ns+? "
        "JOIN events e ON e.event_id=v.event_id "
        "JOIN observed_trades fired ON fired.source=e.source AND fired.trade_key=e.trade_key "
        "WHERE t.source=? AND t.trade_key=? AND t.rowid<=fired.rowid",
        (2 * FIVE_MINUTES, source, key),
    )


def link_evidence(conn, event: dict, tick: TradeTick, match: Match) -> None:
    if "volume_now" in match.evidence:
        conn.execute(
            "INSERT INTO condition_volume_ranges(event_id,source,symbol,through_ns) VALUES (?,?,?,?)",
            (event["event_id"], tick.source, tick.symbol, tick.market_time_ns),
        )
    if match.support_keys:
        conn.executemany(
            "INSERT INTO condition_references(event_id,source,trade_key) VALUES (?,?,?)",
            ((event["event_id"], tick.source, key) for key in match.support_keys),
        )


def discard_retired(conn) -> None:
    limit = movement.RECLAIM_BATCH
    for row in conn.execute("SELECT id FROM condition_windows WHERE rule_id IS NULL LIMIT 64").fetchall():
        limit -= conn.execute(
            "DELETE FROM condition_samples WHERE id IN "
            "(SELECT id FROM condition_samples WHERE window_id=? LIMIT ?)", (row[0], limit)
        ).rowcount
        if not limit:
            return
        conn.execute("DELETE FROM condition_windows WHERE id=?", (row[0],))


def _window(conn, rule, tick):
    identity = rule["rule_id"], rule["activation_id"], tick.source, tick.is_test
    day = tick.market_time_ns // movement.DAY_NS
    row = conn.execute(
        "SELECT * FROM condition_windows WHERE rule_id=? AND activation_id=? AND source=? AND is_test=?",
        identity,
    ).fetchone()
    if row and row["market_day"] == day:
        return row
    if row:
        if row["market_day"] > day:  # A delayed print from the other symbol.
            return None
        conn.execute("UPDATE condition_windows SET rule_id=NULL WHERE id=?", (row["id"],))
    return conn.execute(
        "INSERT INTO condition_windows(rule_id,activation_id,source,is_test,market_day) "
        "VALUES (?,?,?,?,?) RETURNING *", (*identity, day),
    ).fetchone()


def _trim(conn, window_id, kind, before):
    conn.execute(
        "DELETE FROM condition_samples WHERE id IN (SELECT id FROM condition_samples "
        "WHERE window_id=? AND kind=? AND market_ns<? ORDER BY market_ns LIMIT ?)",
        (window_id, kind, before, movement.RECLAIM_BATCH),
    )


def _volume(conn, window, tick, multiple, result):
    """Two disjoint market-time intervals (t-10m,t-5m] and (t-5m,t].

    Cumulative sums need only two indexed predecessor lookups. The first
    admitted share count establishes observation coverage, never a backfill.
    """
    wid = window["id"]
    if type(tick.volume) is not int or not 0 < tick.volume <= 2**63 - 1:
        conn.execute("UPDATE condition_windows SET volume_start=NULL WHERE id=?", (wid,))
        return False
    at = tick.market_time_ns

    def predecessor(instant):
        return conn.execute(
            "SELECT market_ns,value FROM condition_samples WHERE window_id=? AND kind='volume' "
            "AND market_ns<=? ORDER BY market_ns DESC,id DESC LIMIT 1", (wid, instant)
        ).fetchone()

    last = predecessor(at)
    total = (int(last["value"]) if last else 0) + tick.volume
    conn.execute(
        "INSERT INTO condition_samples(window_id,kind,market_ns,trade_key,value) VALUES (?,'volume',?,?,?)",
        (wid, at, tick.trade_key, str(total)),
    )
    if window["volume_start"] is None:
        conn.execute("UPDATE condition_windows SET volume_start=? WHERE id=?", (at, wid))
    oldest = predecessor(at - 2 * FIVE_MINUTES)
    if not oldest:
        return False
    # Keep the predecessor itself for a sparse interval.
    _trim(conn, wid, "volume", oldest["market_ns"])
    if window["volume_start"] is None or at - window["volume_start"] < 2 * FIVE_MINUTES:
        return False
    middle = predecessor(at - FIVE_MINUTES)
    before, current = int(middle["value"]) - int(oldest["value"]), total - int(middle["value"])
    numerator, denominator = Decimal(multiple).as_integer_ratio()
    if not (0 < before <= 2**63 - 1 and 0 < current <= 2**63 - 1 and current * denominator >= before * numerator):
        return False
    result.evidence.update(volume_now=current, volume_before=before)
    return True


def _peer(conn, wid, tick, options, result):
    # Select as of the *primary* print. A future-dated peer print that has
    # already arrived must never influence either endpoint.
    at = tick.market_time_ns
    _trim(conn, wid, "peer", at - PEER_FRESH_NS - FIVE_MINUTES)
    latest = conn.execute(
        "SELECT * FROM condition_samples WHERE window_id=? AND kind='peer' "
        "AND market_ns BETWEEN ? AND ? ORDER BY market_ns DESC,id DESC LIMIT 1",
        (wid, at - PEER_FRESH_NS, at),
    ).fetchone()
    if not latest:
        return False
    direction = options["peer_direction"]
    order = "ASC" if direction == "rise" else "DESC"
    reference = conn.execute(
        "SELECT * FROM condition_samples INDEXED BY condition_price WHERE window_id=? AND kind='peer' "
        f"AND market_ns>=? AND id<? ORDER BY price_order {order} LIMIT 1",
        (wid, latest["market_ns"] - FIVE_MINUTES, latest["id"]),
    ).fetchone()
    if not reference or not movement.meets_change(
        direction, Decimal(latest["value"]), reference["value"], options["peer_percent"]
    ):
        return False
    result.evidence.update(
        peer_price=latest["value"], peer_reference_price=reference["value"],
        peer_at=latest["market_ns"] // 1_000_000, peer_reference_at=reference["market_ns"] // 1_000_000,
    )
    result.support_keys.extend((latest["trade_key"], reference["trade_key"]))
    return True


def _hold(conn, window, tick, seconds, target_met, result):
    if not target_met:
        if window["hold_start"] is not None:
            conn.execute("UPDATE condition_windows SET hold_start=NULL,hold_key=NULL WHERE id=?", (window["id"],))
        return False
    start = window["hold_start"]
    if start is None:
        conn.execute("UPDATE condition_windows SET hold_start=?,hold_key=? WHERE id=?",
                     (tick.market_time_ns, tick.trade_key, window["id"]))
        return False
    if tick.market_time_ns - start < seconds * 1_000_000_000:
        return False
    result.evidence["hold_started_at"] = start // 1_000_000
    result.support_keys.append(window["hold_key"])
    return True


def _opening(tick, rule, condition, result):
    # Use the provider's scheduled opening and preceding session, including
    # early closes and holidays. A sparse first quote at noon is ineligible.
    # Import here since the provider also imports Store.
    from .kis_catalog import session_anchors

    if (type(tick.open_at) is not int or type(tick.previous_close_at) is not int
            or not 0 <= tick.market_time_ns - tick.open_at * 1_000_000 <= OPEN_FRESH_NS
            or tick.open_at < max(rule["registered_at"], condition["options"].get("start_at", 0))):
        return False
    try:
        opened = datetime.fromtimestamp(tick.open_at // 1000, NEW_YORK)
        if session_anchors(opened.date()) != (tick.open_at, tick.previous_close_at):
            return False
        opening = price_decimal(tick.open_price)
        price_decimal(tick.previous_close)
    except (ValueError, OSError, OverflowError):
        return False
    if not movement.meets_change(rule["direction"], opening, tick.previous_close, condition["change_percent"]):
        return False
    condition.update(reference_price=tick.previous_close, reference_market_event_time=tick.previous_close_at)
    result.evidence.update(open_price=tick.open_price, open_at=tick.open_at)
    return True


def _first_match(conn, rule, condition, tick, price):
    # Stop collecting candidates at the first successful target. Only preceding
    # movement rows could beat it. If no target matched, preserve every range.
    rows = condition["conditions"]
    rolling = []
    winner = None
    for index, row in enumerate(rows, 1):
        direction = row["direction"]
        if direction in MOVEMENT_DIRECTIONS:
            rolling.append((index, row))
        else:
            target = price_decimal(row["target_price"])
            if (price <= target if direction == "lte" else price >= target):
                winner = index
                break
    hit = movement.evaluate_ordered(conn, rule, rolling, tick, price) if rolling else None
    result = Match()
    if hit:
        winner, ref = hit
        result.reference_key = ref["trade_key"]
        condition.update(reference_price=ref["price"], reference_market_event_time=ref["market_time_ns"] // 1_000_000)
    if winner is None:
        return None
    selected = rows[winner - 1]
    result.winning_direction = selected["direction"]
    # The event carries only the winning condition, bound to the parent revision.
    del condition["conditions"]
    condition.update({k: v for k, v in selected.items() if k != "direction"}, condition_index=winner)
    return result


def evaluate(conn: sqlite3.Connection, rule: sqlite3.Row, condition: dict,
             tick: TradeTick, price: Decimal, *, first_today: bool) -> Match | None:
    if rule["direction"] == "any":
        return _first_match(conn, rule, condition, tick, price)
    options = condition.get("options", {})
    if "start_at" in options and not options["start_at"] <= tick.market_time_ms < options["end_at"]:
        return None
    result = Match()
    eligible = True
    if "hold_seconds" in options or "volume_multiple" in options or "peer_symbol" in options:
        window = _window(conn, rule, tick)
        if window is None:
            return None
        if tick.symbol == options.get("peer_symbol"):
            conn.execute(
                "INSERT INTO condition_samples(window_id,kind,market_ns,trade_key,value,price_order) "
                "VALUES (?,'peer',?,?,?,?)",
                (window["id"], tick.market_time_ns, tick.trade_key, tick.price, movement.price_order(tick.price)),
            )
            return None
        # Update every independent condition, even on a tick that won't fire.
        if "volume_multiple" in options:
            eligible = _volume(conn, window, tick, options["volume_multiple"], result)
        if "peer_symbol" in options:
            eligible = _peer(conn, window["id"], tick, options, result) and eligible
    direction = rule["direction"]
    if direction in MOVEMENT_DIRECTIONS:
        if options.get("anchor") == "open_gap":
            if not (first_today and eligible and _opening(tick, rule, condition, result)):
                return None
        else:
            ref = movement.evaluate(conn, rule, condition, tick, price, eligible=eligible)
            if ref is None:
                return None
            result.reference_key = ref["trade_key"]
            condition.update(reference_price=ref["price"], reference_market_event_time=ref["market_time_ns"] // 1_000_000)
    else:
        target = price_decimal(rule["target_price"])
        meets = price <= target if direction == "lte" else price >= target
        if "hold_seconds" in options:
            meets = _hold(conn, window, tick, options["hold_seconds"], meets, result)
        if not (meets and eligible):
            return None
    if result.evidence:
        condition["evidence"] = result.evidence
    return result
