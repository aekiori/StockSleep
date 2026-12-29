"""Read the KIS subscription set and opening requirements in one snapshot."""

from __future__ import annotations

from dataclasses import dataclass

from .store import Store


@dataclass
class Demand:
    symbols: set[str]
    opening: int | None
    daily: set[str]


_ENABLED = "device_id=:device AND enabled=1 AND deleted=0"
_AT_OPEN = """
    registered_at<=:opening AND json_extract(requested_json,'$.options.anchor')='open_gap'
    AND (json_extract(requested_json,'$.options.start_at') IS NULL OR
         (json_extract(requested_json,'$.options.start_at')<=:opening AND
          json_extract(requested_json,'$.options.end_at')>:opening))
"""


def read_demand(store: Store, now: int, opening: int | None) -> Demand:
    if opening is None:
        # The steady intraday subscription loop needs no opening information.
        return Demand(store.active_symbols(), None, set())
    symbols, daily = set(), set()
    with store._connection() as conn:
        rows = conn.execute(f"""
            SELECT symbol, json_extract(requested_json,'$.options.peer_symbol'),
                   json_extract(requested_json,'$.options.end_at'), ({_AT_OPEN})
            FROM rules WHERE {_ENABLED}
        """, {"device": store.device_id, "opening": opening})
        for symbol, peer, end, at_open in rows:
            # As in Store.active_symbols, pre-subscribe ahead of start_at.
            # A peer needs a subscription, never the primary's daily close.
            if end is None or now < end:
                symbols.add(symbol)
                if peer:
                    symbols.add(peer)
            if at_open:
                daily.add(symbol)
    return Demand(symbols, opening, daily)


def needs_close(store: Store, symbol: str, opening: int) -> bool:
    # Recheck after awaits and at the first print. An earlier subscription
    # snapshot does not authorize using a removed or replaced opening rule.
    with store._connection() as conn:
        return conn.execute(
            f"SELECT 1 FROM rules WHERE {_ENABLED} AND symbol=:symbol AND {_AT_OPEN} LIMIT 1",
            {"device": store.device_id, "symbol": symbol, "opening": opening},
        ).fetchone() is not None
