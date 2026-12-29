"""Exact rolling movement rules, using the caller's SQLite transaction.

The feed admits only valid regular-session prints. Store also enforces time
order, identity and registration. Each window holds *prior* admitted prints
for one activation and source. Keep the runners-up so cancelling an extreme
can expose the next valid price without a rescan or a synthetic trade.
"""
from __future__ import annotations

import sqlite3
from decimal import Decimal

from .models import TradeTick


MINUTE_NS = 60_000_000_000
DAY_NS = MINUTE_NS * 1440
RECLAIM_BATCH = 512
SCHEMA = """
CREATE TABLE IF NOT EXISTS movement_windows (
 id INTEGER PRIMARY KEY, rule_id TEXT, activation_id TEXT NOT NULL,
 source TEXT NOT NULL, is_test INTEGER NOT NULL,
 UNIQUE(rule_id, activation_id, source, is_test)
);
CREATE TABLE IF NOT EXISTS movement_samples (
 window_id INTEGER NOT NULL REFERENCES movement_windows(id),
 market_time_ns INTEGER NOT NULL, trade_key TEXT NOT NULL, price TEXT NOT NULL,
 price_order TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS movement_by_time ON movement_samples(window_id, market_time_ns);
CREATE INDEX IF NOT EXISTS movement_by_price ON movement_samples(window_id, price_order, market_time_ns);
CREATE INDEX IF NOT EXISTS movement_by_trade ON movement_samples(window_id, trade_key);
CREATE TABLE IF NOT EXISTS movement_references (
 event_id TEXT PRIMARY KEY REFERENCES events(event_id), source TEXT NOT NULL, trade_key TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS movement_reference_trade ON movement_references(source, trade_key);
"""


def price_order(value: str) -> str:
    # Validated plain, unsigned decimal. Equal integer widths sort by digits,
    # then by fractional digits, including the shorter equal-prefix case.
    # Never cast a price to a SQLite float or normalize via Decimal context.
    whole, _, fraction = value.partition(".")
    return f"{len(whole):03d}{whole}.{fraction.rstrip('0')}"


def meets_change(direction: str, current: Decimal, reference: str, percent: str) -> bool:
    # Cross-multiply integers. Even a 128-character price one unit below the
    # threshold must stay below it regardless of the thread's Decimal context.
    current_n, current_d = current.as_integer_ratio()
    ref_n, ref_d = Decimal(reference).as_integer_ratio()
    pct_n, pct_d = Decimal(percent).as_integer_ratio()
    change = current_n * ref_d - ref_n * current_d
    if direction == "fall":
        change = -change
    return change * 100 * pct_d >= pct_n * ref_n * current_d


def evaluate(conn: sqlite3.Connection, rule: sqlite3.Row, condition: dict,
             tick: TradeTick, price: Decimal, *, eligible: bool = True) -> sqlite3.Row | None:
    """Return the matching reference, or record this tick for future comparisons."""
    rows = [(1, {**condition, "direction": rule["direction"]})]
    hit = evaluate_ordered(conn, rule, rows, tick, price, eligible=eligible)
    return hit[1] if hit else None


def evaluate_ordered(conn: sqlite3.Connection, rule: sqlite3.Row, rows: list[tuple[int, dict]],
                     tick: TradeTick, price: Decimal, *, eligible: bool = True) -> tuple[int, sqlite3.Row] | None:
    """All rows use the same prior prints. Retain the longest range and insert this print at most once."""
    identity = (rule["rule_id"], rule["activation_id"], tick.source, tick.is_test)
    window = conn.execute(
        "SELECT id FROM movement_windows WHERE rule_id=? AND activation_id=? AND source=? AND is_test=?",
        identity,
    ).fetchone()
    # US regular sessions lie within one UTC date. Even a replay without an
    # explicit overnight disconnect must not carry a trailing extreme forward.
    day = tick.market_time_ns // DAY_NS * DAY_NS
    def start(row):
        return max(day, tick.market_time_ns - row["window_minutes"] * MINUTE_NS) if "window_minutes" in row else day

    cutoff = min(start(row) for _, row in rows)
    if window and not conn.execute(
        "SELECT 1 FROM movement_samples WHERE window_id=? AND market_time_ns>=? LIMIT 1", (window[0], cutoff)
    ).fetchone():
        # The first print after a long silence must not synchronously delete
        # an entire previous session's worth of samples.
        conn.execute("UPDATE movement_windows SET rule_id=NULL WHERE id=?", (window[0],))
        window = None
    if window is None:
        window_id = conn.execute(
            "INSERT INTO movement_windows(rule_id,activation_id,source,is_test) VALUES (?,?,?,?)", identity
        ).lastrowid
    else:
        window_id = window[0]
        # A burst of prints may age out together. Limit synchronous deletion.
        # The price index includes market time so any still-expired candidates
        # can be skipped without loading their full rows or sorting the window.
        conn.execute(
            "DELETE FROM movement_samples WHERE rowid IN (SELECT rowid FROM movement_samples "
            "WHERE window_id=? AND market_time_ns<? ORDER BY market_time_ns LIMIT ?)",
            (window_id, cutoff, RECLAIM_BATCH),
        )
        # The watermark admits different prints at the same instant in
        # transaction order. Query before inserting the current print.
        references = {}
        for index, row in rows:
            if not eligible:
                break  # A blocked crossing is still a valid sample for later comparisons.
            direction, left = row["direction"], start(row)
            if (direction, left) not in references:
                order = "ASC" if direction == "rise" else "DESC"
                references[direction, left] = conn.execute(
                    "SELECT price,market_time_ns,trade_key FROM movement_samples INDEXED BY movement_by_price "
                    f"WHERE window_id=? AND market_time_ns>=? ORDER BY price_order {order} LIMIT 1",
                    (window_id, left),
                ).fetchone()
            reference = references[direction, left]
            if reference and meets_change(direction, price, reference["price"], row["change_percent"]):
                return index, reference
    conn.execute(
        "INSERT INTO movement_samples(window_id,market_time_ns,trade_key,price,price_order) VALUES (?,?,?,?,?)",
        (window_id, tick.market_time_ns, tick.trade_key, tick.price, price_order(tick.price)),
    )
    return None


def retire(conn: sqlite3.Connection, rule_id: str) -> None:
    # Detach immediately. A large deletion must not delay committing an alert.
    conn.execute("UPDATE movement_windows SET rule_id=NULL WHERE rule_id=?", (rule_id,))


def discard_retired(conn: sqlite3.Connection, limit: int = RECLAIM_BATCH) -> None:
    """Reclaim detached windows incrementally in the existing maintenance loop."""
    windows = conn.execute(
        "SELECT id FROM movement_windows WHERE rule_id IS NULL LIMIT 64"
    ).fetchall()
    for window in windows:
        removed = conn.execute(
            "DELETE FROM movement_samples WHERE rowid IN "
            "(SELECT rowid FROM movement_samples WHERE window_id=? ORDER BY market_time_ns LIMIT ?)",
            (window[0], limit),
        ).rowcount
        limit -= removed
        if not limit:
            return
        conn.execute("DELETE FROM movement_windows WHERE id=?", (window[0],))
