"""KIS market data only. Official plaintext WS requires explicit risk acceptance."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Callable

import httpx
from websockets.asyncio.client import connect

from .config import Settings
from .kis_admission import TradeAdmission
from .kis_catalog import KisCatalog, session_anchors, session_status
from .kis_daily import DailyPrices
from .kis_demand import Demand, read_demand
from .kis_protocol import TR_ID, control, subscription
from .models import utc_ms
from .provider import NEW_YORK, ProviderError
from .store import Store


APPROVAL_URL = "https://openapi.koreainvestment.com:9443/oauth2/Approval"
WS_URL = "ws://ops.koreainvestment.com:21000/tryitout/HDFSCNT0"
ACK_TIMEOUT = 10
SILENCE_MS = 90_000
MAX_BACKOFF = 60


async def request_approval(client: httpx.AsyncClient, app_key: str, app_secret: str) -> str:
    """Request an HTTPS approval key only. No WebSocket or subscription here."""
    if not app_key or not app_secret:
        raise ProviderError("kis_credentials_missing")
    try:
        async with asyncio.timeout(10):
            response = await client.post(
                APPROVAL_URL, follow_redirects=False,
                json={"grant_type": "client_credentials", "appkey": app_key, "secretkey": app_secret},
            )
    except Exception:
        # A transport exception may retain the whole request. Raise outside
        # the handler to avoid attaching it to the public exception context.
        response = None
    if response is None:
        raise ProviderError("kis_approval_unavailable")
    if response.status_code != 200:
        raise ProviderError("kis_approval_http_" + str(response.status_code))
    try:
        value = response.json()["approval_key"]
    except (ValueError, KeyError, TypeError, RecursionError):
        value = None
    if not isinstance(value, str) or not value or not value.isascii() or not value.isprintable() or " " in value:
        raise ProviderError("kis_invalid_approval")
    return value


class _PinnedConnection(connect):
    """Reject redirects before an approval key can be sent to another origin."""

    def process_redirect(self, exc: Exception) -> Exception:
        return exc


class KisFeed:
    def __init__(self, settings: Settings, store: Store, catalog: KisCatalog,
                 delivery_ready: Callable[[], bool], clock: Callable[[], int] = utc_ms):
        self.settings, self.store, self.catalog = settings, store, catalog
        self.delivery_ready, self.clock = delivery_ready, clock
        self.daily = DailyPrices(store, catalog, clock)
        self.extra_symbols: Callable[[], set[str]] | None = None
        self.record_only: Callable[[], bool] | None = None
        self.on_gap: Callable[[str, int, int, str], None] | None = None
        self.on_recovered: Callable[[str, int], None] | None = None
        self.wake = asyncio.Event()
        self.state = "not_started"
        self.last_error: str | None = None
        self.connected = False
        self.last_message_at: int | None = None
        self.subscribed: dict[str, str] = {}
        self.subscribed_at: dict[str, int] = {}
        self._admission = TradeAdmission(self)
        # Read-only users (Runtime, watch-kis and health) share these live maps.
        self.raw_at = self._admission.raw_at
        self.observed = self._admission.observed
        self.latest = self._admission.latest
        self.rejections = self._admission.rejections
        self.gap_since = self._admission.gap_since
        self._logger = logging.getLogger("stocksleep.kis.transport")
        self._logger.disabled = True  # Transport frames can contain approval keys.

    @property
    def gap_count(self) -> int:
        return self._admission.gap_count

    @property
    def last_gap(self) -> dict | None:
        return self._admission.last_gap

    @property
    def journal_errors(self) -> int:
        return self._admission.journal_errors

    def transport_ready(self) -> bool:
        now = self.clock()
        return (self.connected and bool(self.subscribed) and self.last_message_at is not None
                and 0 <= now - self.last_message_at < SILENCE_MS
                and self.catalog.current(now, 600_000) and session_status(now) != "unknown")

    def _confirmed(self, symbol: str) -> bool:
        return (symbol in self.subscribed
                and self.subscribed[symbol] == self.catalog.assets.get(symbol, {}).get("tr_key"))

    def confirmed_at(self, symbol: str, key: str) -> int | None:
        if self._confirmed(symbol) and self.subscribed[symbol] == key:
            return self.subscribed_at.get(symbol)
        return None

    def _demand(self, now: int, opening: int | None = None) -> Demand:
        demand = read_demand(self.store, now, opening)
        if self.extra_symbols is not None:
            demand.symbols.update(self.extra_symbols())
        return demand

    def _subscription_demand(self, now: int) -> Demand:
        opening, prior = session_anchors(datetime.fromtimestamp(now / 1000, NEW_YORK).date())
        preopen = opening is not None and prior is not None and now < opening
        return self._demand(now, opening if preopen else None)

    def ready_for(self, symbol: str) -> bool:
        now = self.clock()
        last = self.observed.get(symbol)
        return bool(self.transport_ready() and self._confirmed(symbol) and last
                    and session_status(now) == "regular_open" and self._admission.recent(last, now)
                    and symbol in self._demand(now).symbols)

    def status(self) -> dict:
        now = self.clock()
        session = session_status(now)
        opening, prior = session_anchors(datetime.fromtimestamp(now / 1000, NEW_YORK).date())
        demand = self._demand(now, opening)
        transport = self.transport_ready()
        symbols = {}
        for symbol in sorted(demand.symbols):
            last = self.observed.get(symbol)
            market = last[0].tick.market_time_ms if last else None
            confirmed = self._confirmed(symbol)
            state = ("calendar_unknown" if session == "unknown" else
                     "unsupported_instrument" if self.catalog.assets_fetched_at is not None
                     and symbol not in self.catalog.assets else
                     "market_closed" if session == "closed" else
                     "transport_disconnected" if not transport else
                     "subscription_pending" if not confirmed else
                     "fresh" if last and self._admission.recent(last, now) else "no_recent_eligible_trade")
            symbols[symbol] = {
                "state": state, "subscribed": confirmed,
                "last_trade_received_at": self.raw_at.get(symbol),
                "last_eligible_market_event_time": market,
                "last_eligible_received_at": last[1] if last else None,
                "eligible_trade_age_ms": now - market if market is not None else None,
                "gap_since": self.gap_since.get(symbol),
            }
            if symbol in demand.daily:
                key = self.catalog.assets.get(symbol, {}).get("tr_key")
                symbols[symbol]["open_gap_state"] = self.daily.status(symbol, key, now, opening, prior)
        return {
            "kind": "kis", "feed": TR_ID, "state": self.state, "session": session,
            "transport_encrypted": False, "transport_integrity_verified": False,
            "coverage": "KIS free US trade updates, consolidated coverage unverified",
            "transport_connected": self.connected, "transport_ready": transport,
            "last_message_at": self.last_message_at, "assets_checked_at": self.catalog.assets_fetched_at,
            "calendar_through": "2027-12-31", "max_trade_age_seconds": self.settings.max_trade_age_seconds,
            "gap_count": self.gap_count, "last_gap": self.last_gap,
            "journal_errors": self.journal_errors,
            "open_price_basis": "kis_intraday_open_subject_to_next_day_correction",
            "previous_close_basis": "kis_dailyprice_unadjusted_clos_exact_prior_session",
            "anchor_time_basis": "scheduled_regular_session_boundaries",
            "gap_recovery": "not_backfilled", "correction_support": "no_trade_id_or_retraction_stream",
            "last_error": self.last_error, "rejections": dict(self.rejections), "symbols": symbols,
        }

    def process_frame(self, frame: str) -> list[dict]:
        return self._admission.process_frame(frame)

    async def _receive(self, ws, *, deadline: float | None = None) -> tuple[str, str] | None:
        if deadline is None:
            raw = await ws.recv()
        else:
            # Limit only the idle recv. Never interrupt a pong or processing
            # midway just because the next subscription update is due.
            try:
                async with asyncio.timeout_at(deadline):
                    raw = await ws.recv()
            except TimeoutError:
                return None
        now = self.clock()
        if self.last_message_at is not None and not 0 <= now - self.last_message_at < SILENCE_MS:
            raise ProviderError("kis_receive_timeout")
        if not isinstance(raw, str):
            raise ProviderError("kis_binary_frame")
        self.last_message_at = now
        if raw.startswith("{"):
            result = control(raw)
            if result is None:
                async with asyncio.timeout(self.settings.heartbeat_timeout_seconds):
                    await ws.pong(raw)
            return result
        self.process_frame(raw)
        # A permanently non-empty WebSocket queue must not starve the outbox.
        await asyncio.sleep(0)
        return None

    async def _change(self, ws, approval: str, symbol: str, key: str, subscribe: bool) -> None:
        expected = ("SUBSCRIBE" if subscribe else "UNSUBSCRIBE", key)
        try:
            async with asyncio.timeout(ACK_TIMEOUT):
                await ws.send(subscription(key, approval, subscribe))
                while (response := await self._receive(ws)) is None:
                    pass  # Other confirmed symbols and server pings stay live.
        except TimeoutError:
            raise ProviderError("kis_ack_timeout") from None
        if response != expected:
            raise ProviderError("kis_ack_mismatch")
        self._admission.reset_subscription(symbol, subscribed=subscribe)
        if subscribe:
            self.subscribed_at[symbol] = self.clock()
            self.subscribed[symbol] = key
        else:
            self.subscribed.pop(symbol, None)
            self.subscribed_at.pop(symbol, None)

    async def _approval(self) -> str:
        if (self.settings.provider != "kis" or self.settings.kis_allow_unencrypted_ws is not True
                or not self.settings.live_enabled or self.settings.test_mode):
            raise ProviderError("kis_plaintext_ws_blocked")
        if not self.settings.kis_app_key or not self.settings.kis_app_secret:
            raise ProviderError("kis_credentials_missing")
        return await request_approval(self.catalog.client, self.settings.kis_app_key, self.settings.kis_app_secret)

    def _desired(self, demand: Demand | None = None) -> dict[str, str]:
        if demand is None:
            demand = self._demand(self.clock())
        return {symbol: self.catalog.assets[symbol]["tr_key"]
                for symbol in sorted(demand.symbols) if symbol in self.catalog.assets}

    async def _stream(self, ws, approval: str) -> None:
        loop = asyncio.get_running_loop()
        refresh = None
        next_check = 0.0
        try:
            while True:
                if loop.time() >= next_check or self.wake.is_set():
                    self.wake.clear()
                    now = self.clock()
                    if session_status(now) == "unknown":
                        raise ProviderError("kis_calendar_unknown")
                    if self.last_message_at is not None and not 0 <= now - self.last_message_at < SILENCE_MS:
                        raise ProviderError("kis_receive_timeout")
                    if refresh and refresh.done():
                        refresh.result()
                        refresh = None
                    if not self.catalog.current(now, 600_000):
                        raise ProviderError("kis_stale_master")
                    if not refresh and not self.catalog.current(now):
                        refresh = asyncio.create_task(self.catalog.ensure_assets())
                    demand = self._subscription_demand(now)
                    desired = self._desired(demand)
                    if desired:
                        self.daily.schedule(self.settings, demand)
                    for symbol, key in list(self.subscribed.items()):
                        if desired.get(symbol) != key:
                            await self._change(ws, approval, symbol, key, False)
                    if not desired:
                        return
                    for symbol, key in desired.items():
                        if self.subscribed.get(symbol) != key:
                            await self._change(ws, approval, symbol, key, True)
                    self.state, self.last_error = "subscribed", None
                    next_check = loop.time() + 0.5
                if await self._receive(ws, deadline=next_check) is not None:
                    raise ProviderError("kis_unexpected_ack")
        finally:
            self.connected = False
            if refresh:
                refresh.cancel()
                await asyncio.gather(refresh, return_exceptions=True)

    async def _connection(self) -> None:
        self.state = "connecting"
        approval = await self._approval()
        async with _PinnedConnection(WS_URL, proxy=None, open_timeout=10, close_timeout=3,
                                     ping_interval=self.settings.heartbeat_seconds,
                                     ping_timeout=self.settings.heartbeat_timeout_seconds,
                                     max_size=1_048_576, max_queue=64, logger=self._logger) as ws:
            self.connected = True
            self.last_message_at = None
            self.state = "subscribing"
            await self._stream(ws, approval)

    def _disconnect(self) -> None:
        self.connected = False
        lost = set(self.subscribed)
        self.subscribed.clear()
        self.subscribed_at.clear()
        self._admission.gap(lost, "stream_disconnected")

    async def _wait(self, seconds: float) -> None:
        try:
            async with asyncio.timeout(seconds):
                await self.wake.wait()
        except TimeoutError:
            pass

    async def run(self) -> None:
        backoff = 1
        loop = asyncio.get_running_loop()
        try:
            while True:
                try:
                    self.wake.clear()
                    now = self.clock()
                    demand = self._subscription_demand(now)
                    if not demand.symbols:
                        self.state, self.last_error = "idle_no_active_rules", None
                        backoff = 1
                        await self._wait(5)
                        continue
                    if session_status(now) == "unknown":
                        raise ProviderError("kis_calendar_unknown")
                    if not self.catalog.current(now):
                        await self.catalog.ensure_assets()
                        # Rules and the NY session may have changed during I/O.
                        now = self.clock()
                        demand = self._subscription_demand(now)
                        if not demand.symbols:
                            continue
                        if session_status(now) == "unknown":
                            raise ProviderError("kis_calendar_unknown")
                    if not self._desired(demand):
                        self.state = "no_supported_active_rules"
                        self.last_error = "unsupported_registered_symbol"
                        await self._wait(5)
                        continue
                    self.daily.schedule(self.settings, demand)
                    started = loop.time()
                    try:
                        await self._connection()
                    finally:
                        if self.subscribed and loop.time() - started >= MAX_BACKOFF:
                            backoff = 1
                        self._disconnect()
                    backoff = 1
                except Exception as error:
                    self.state = "disconnected"
                    self.last_error = str(error) if isinstance(error, ProviderError) else "kis_" + type(error).__name__
                    # User edits cannot cause rapid approval reissuance during a failure.
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, MAX_BACKOFF)
        finally:
            self.connected = False
            self.state = "stopped"
            await self.daily.stop()
