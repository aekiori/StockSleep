"""Synchronous KIS trade admission, continuity and recovery.

Only acknowledged, timely regular-session prints may reach the store. Socket
management supplies the current subscription epoch, never an inferred fill.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime
from typing import Callable, Protocol

from .config import Settings
from .kis_catalog import session_anchors, session_status
from .kis_daily import DailyPrices
from .kis_protocol import Print, parse_print, records
from .models import TradeTick
from .provider import NEW_YORK, ProviderError
from .store import DeliveryUnavailable, Store


class AdmissionContext(Protocol):
    """Live bindings. Session settings, subscriptions and callbacks can change."""

    settings: Settings
    store: Store
    daily: DailyPrices
    clock: Callable[[], int]
    delivery_ready: Callable[[], bool]
    record_only: Callable[[], bool] | None
    on_gap: Callable[[str, int, int, str], None] | None
    on_recovered: Callable[[str, int], None] | None

    def transport_ready(self) -> bool: ...

    def confirmed_at(self, symbol: str, key: str) -> int | None: ...


class TradeAdmission:
    def __init__(self, context: AdmissionContext):
        self.context = context
        self.store = context.store
        self.journal_errors = 0
        self.raw_at: dict[str, int] = {}
        self.observed: dict[str, tuple[Print, int]] = {}
        # Keep order checks across observation resets. SQLite separately
        # persists identities and event-time watermarks across process death.
        self.latest: dict[str, Print] = {}
        self.rejections: Counter[str] = Counter()
        self.gap_count = 0
        self.last_gap: dict | None = None
        self.gap_since: dict[str, int] = {}

    def reset_subscription(self, symbol: str, *, subscribed: bool) -> None:
        self.store.reset_movement_history({symbol})
        self.observed.pop(symbol, None)
        if not subscribed:
            self.gap_since.pop(symbol, None)

    def recent(self, last: tuple[Print, int], now: int) -> bool:
        item, received = last
        age = (self.context.settings.max_trade_age_seconds or 0) * 1000
        return (0 <= now - item.tick.market_time_ms <= age and 0 <= now - received <= age
                and item.day == datetime.fromtimestamp(now / 1000, NEW_YORK).strftime("%Y%m%d"))

    def _journal(self, callback: Callable | None, *args) -> None:
        if callback is not None:
            try:
                callback(*args)
            except Exception:
                # A reporting failure must never skip a history reset, undo
                # delivery or expose an exception carrying private content.
                self.journal_errors += 1
                logging.getLogger("stocksleep.kis").error("KIS observation journal write failed")

    def gap(self, symbols: set[str], reason: str, *, missed_at: int | None = None) -> None:
        if not symbols:
            return
        now = self.context.clock()
        anchor = now if missed_at is None else missed_at
        opening, _ = session_anchors(datetime.fromtimestamp(anchor / 1000, NEW_YORK).date())
        regular = session_status(anchor) == "regular_open"
        for symbol in symbols:
            last = self.observed.pop(symbol, None)
            if symbol not in self.gap_since and opening is not None and regular:
                # The previous day's last print cannot start this session's gap.
                self.gap_since[symbol] = min(now, max(opening, last[1] if last else anchor))
                self.gap_count += 1
                self.last_gap = {"symbol": symbol, "started_at": self.gap_since[symbol],
                                 "noticed_at": now, "reason": reason, "ended_at": None,
                                 "crossings_may_have_been_missed": True}
                self._journal(self.context.on_gap, symbol, self.gap_since[symbol], now, reason)
        self.store.reset_movement_history(symbols)

    def _check_first_print(self, item: Print) -> bool:
        # Store.ingest returns [] both for a duplicate and for an accepted
        # trade without a match. After a restart reject replays *before*
        # declaring recovery. Only the first print per instrument needs this lookup.
        tick = item.tick
        with self.store._connection() as conn:
            mark = conn.execute(
                "SELECT market_time_ns FROM watermarks WHERE source=? AND symbol=?",
                (tick.source, tick.symbol),
            ).fetchone()
            if mark is None:
                return True
            if tick.market_time_ns < mark[0]:
                raise ProviderError("out_of_order")
            # The parser builds day:key:total. Restrict the primary-key range
            # to this day and instrument, comparing totals numerically.
            prefix = f"{item.day}:{item.key}:"
            maximum = conn.execute(
                "SELECT MAX(CAST(substr(trade_key,?) AS INTEGER)) FROM observed_trades "
                "WHERE source=? AND trade_key>=? AND trade_key<?",
                (len(prefix) + 1, tick.source, prefix, prefix + ":"),
            ).fetchone()[0]
            if maximum is not None and item.total <= maximum:
                raise ProviderError("duplicate_or_reversed_volume")
            return datetime.fromtimestamp(mark[0] // 1_000_000_000, NEW_YORK).strftime("%Y%m%d") != item.day

    def _validate(self, item: Print, now: int) -> bool:
        """Validate the frame and return whether it's the first print today."""
        tick = item.tick
        symbol, market = tick.symbol, tick.market_time_ms
        subscribed_at = self.context.confirmed_at(symbol, item.key)
        if subscribed_at is None:
            raise ProviderError("unconfirmed_instrument")
        self.raw_at[symbol] = now
        if not self.context.transport_ready():
            raise ProviderError("provider_not_ready")
        if market < subscribed_at:
            raise ProviderError("before_subscription")
        if market > now + self.context.settings.future_tolerance_ms:
            raise ProviderError("future_trade")
        if (session_status(market) != "regular_open"
                or item.day != datetime.fromtimestamp(now / 1000, NEW_YORK).strftime("%Y%m%d")):
            raise ProviderError("outside_regular_session")
        max_age = self.context.settings.max_trade_age_seconds
        if not max_age or now - market > max_age * 1000:
            # A replay after reconnect is not proof of a lost first trade.
            if symbol not in self.observed and symbol not in self.gap_since:
                self._check_sequence(item)
            raise ProviderError("stale_trade")
        return self._check_sequence(item)

    def _check_sequence(self, item: Print) -> bool:
        symbol, market = item.tick.symbol, item.tick.market_time_ms
        high = self.latest.get(symbol)
        if high:
            if market < high.tick.market_time_ms:
                raise ProviderError("out_of_order")
            if item.day == high.day and item.key == high.key and item.total <= high.total:
                raise ProviderError("duplicate_or_reversed_volume")
        if high is None or item.key != high.key:
            return self._check_first_print(item)
        return item.day != high.day

    def _ingest(self, tick: TradeTick) -> list[dict]:
        if not self.context.settings.max_event_age_seconds:
            raise ProviderError("missing_ttl")
        ttl_ms = self.context.settings.max_event_age_seconds * 1000
        if self.context.delivery_ready():
            return self.store.ingest(tick, ttl_ms)
        record_only = self.context.record_only
        if record_only is None or record_only() is not True:
            raise ProviderError("delivery_not_ready")
        try:
            # Only the write transaction can rule out an intervening edit
            # or a normal rule active at the time of a delayed print.
            return self.store.ingest(tick, ttl_ms, require_record_only=True)
        except DeliveryUnavailable:
            raise ProviderError("delivery_not_ready") from None

    def _admit(self, item: Print) -> list[dict]:
        symbol, now = item.tick.symbol, self.context.clock()
        if self._validate(item, now):
            item = self.context.daily.attach(item, now)
        last = self.observed.get(symbol)
        if last:
            previous = last[0]
            # A sparse symbol can go minutes between prints on a healthy
            # stream. Per-print freshness cannot shorten the user's window.
            # Movement and condition windows already enforce market-day
            # boundaries. Resetting the entire rule on each leg's first print
            # would also erase the other leg's new-day reference.
            if item.day == previous.day and item.total - previous.total != item.volume:
                # A skipped, aggregated or corrected volume is ambiguous.
                # Retain the new qualifying price, never bridge the interval.
                self.gap({symbol}, "volume_discontinuity")
        events = self._ingest(item.tick)
        self.latest[symbol] = item
        self.observed[symbol] = item, now
        recovered = self.gap_since.pop(symbol, None) is not None
        if recovered and self.last_gap and self.last_gap["symbol"] == symbol:
            self.last_gap = {**self.last_gap, "ended_at": now}
        if recovered or last is None:
            # First print also closes a persisted gap after a process restart.
            # A subscription ACK or a responsive heartbeat is insufficient.
            self._journal(self.context.on_recovered, symbol, now)
        return events

    def process_frame(self, frame: str) -> list[dict]:
        events = []
        for fields in records(frame):
            item = None
            try:
                item = parse_print(fields)
                events.extend(self._admit(item))
            except ProviderError as error:
                reason = str(error)
                self.rejections[reason] += 1
                symbol = fields[1]
                if item is not None and reason in {"stale_trade", "delivery_not_ready"}:
                    # A verified regular print can be missed before a single
                    # observation, between pulses, or just after market close.
                    if symbol not in self.gap_since:
                        self.gap({symbol}, reason, missed_at=item.tick.market_time_ms)
                elif symbol in self.observed and reason not in {
                    "duplicate_or_reversed_volume", "out_of_order", "non_regular_market_type",
                    "unconfirmed_instrument", "before_subscription",
                }:
                    self.gap({symbol}, reason)
        return events
