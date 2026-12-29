from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Callable
from zoneinfo import ZoneInfo

import httpx
from websockets.asyncio.client import connect

from .config import Settings
from .models import TradeTick, price_decimal, utc_ms
from .store import Store


NEW_YORK = ZoneInfo("America/New_York")
UTC_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
RFC3339 = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})$")
SUPPORTED_EXCHANGES = {"AMEX", "ARCA", "BATS", "NYSE", "NASDAQ", "NYSEARCA"}
# Alpaca's documented minute close update rules, intersected with regular
# session. Any disallowing or unknown condition rejects the whole trade.
# https://docs.alpaca.markets/us/docs/market-data-faq
CLOSE_UPDATING_CONDITIONS = {
    "A": {" ", "E", "F", "K", "L", "O", "X", "5", "6"},
    "B": {" ", "E", "F", "K", "L", "O", "X", "5", "6"},
    "C": {"@", "A", "B", "D", "F", "K", "L", "O", "X", "Y", "5", "6"},
}


class ProviderError(Exception):
    """A sanitized code, never the provider's response body or credentials."""


def timestamp_ns(value: str) -> int:
    match = RFC3339.fullmatch(value)
    if not match:
        raise ValueError("Invalid RFC3339 trade timestamp")
    head, fraction, offset = match.groups()
    instant = datetime.fromisoformat(head + ("+00:00" if offset == "Z" else offset))
    seconds = (instant.astimezone(timezone.utc) - UTC_EPOCH).days * 86400
    seconds += (instant.astimezone(timezone.utc) - UTC_EPOCH).seconds
    return seconds * 1_000_000_000 + int((fraction or "0").ljust(9, "0"))


def epoch_ms(instant: datetime) -> int:
    elapsed = instant.astimezone(timezone.utc) - UTC_EPOCH
    return (elapsed.days * 86400 + elapsed.seconds) * 1000 + elapsed.microseconds // 1000


def conditions_eligible(tape: str, conditions: list[str]) -> bool:
    # Missing conditions are unknown, not regular sale. Do not infer eligibility.
    allowed = CLOSE_UPDATING_CONDITIONS.get(tape, set())
    return (isinstance(conditions, list) and bool(conditions)
            and all(isinstance(condition, str) and condition in allowed for condition in conditions))


@dataclass(frozen=True)
class Session:
    date: date
    opens_at: int
    closes_at: int


def calendar_sessions(rows: list[dict]) -> dict[date, Session]:
    sessions = {}
    for row in rows:
        day = date.fromisoformat(row["date"])
        opens = datetime.combine(day, time.fromisoformat(row["open"]), tzinfo=NEW_YORK)
        closes = datetime.combine(day, time.fromisoformat(row["close"]), tzinfo=NEW_YORK)
        if closes <= opens:
            raise ValueError("Invalid Alpaca market calendar")
        sessions[day] = Session(day, epoch_ms(opens), epoch_ms(closes))
    return sessions


class AlpacaCatalog:
    """Read-only assets and actual exchange calendar; never places orders."""

    def __init__(self, settings: Settings, clock: Callable[[], int] = utc_ms,
                 client: httpx.AsyncClient | None = None):
        self.settings, self.clock = settings, clock
        self.client = client or httpx.AsyncClient(timeout=10.0)
        self._owns_client = client is None
        self.assets: dict[str, dict] = {}
        self.assets_fetched_at: int | None = None
        self.sessions: dict[date, Session] = {}
        self.calendar_fetched_at: int | None = None
        self.calendar_start: date | None = None
        self.calendar_end: date | None = None
        self._asset_lock = asyncio.Lock()
        self._calendar_lock = asyncio.Lock()

    async def _get(self, path: str, params: dict | None = None):
        if not self.settings.alpaca_key_id or not self.settings.alpaca_secret_key:
            raise ProviderError("alpaca_credentials_unconfigured")
        try:
            response = await self.client.get(
                self.settings.alpaca_trading_url + path, params=params,
                headers={"APCA-API-KEY-ID": self.settings.alpaca_key_id,
                         "APCA-API-SECRET-KEY": self.settings.alpaca_secret_key},
            )
        except httpx.HTTPError as error:
            raise ProviderError("alpaca_rest_" + type(error).__name__) from None
        if response.status_code != 200:
            raise ProviderError("alpaca_rest_http_" + str(response.status_code))
        try:
            return json.loads(response.content, parse_float=Decimal)
        except (ValueError, TypeError):
            raise ProviderError("alpaca_rest_invalid_json") from None

    @staticmethod
    def supported(asset: dict) -> bool:
        return (
            asset.get("class") == "us_equity" and asset.get("status") == "active"
            and asset.get("tradable") is True and asset.get("exchange") in SUPPORTED_EXCHANGES
            and asset.get("currency", "USD") == "USD"
        )

    async def ensure_assets(self, *, force: bool = False) -> None:
        async with self._asset_lock:
            now = self.clock()
            if not force and self.assets_fetched_at is not None and now - self.assets_fetched_at < 300_000:
                return
            rows = await self._get("/v2/assets", {"status": "active", "asset_class": "us_equity"})
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ProviderError("alpaca_assets_invalid_schema")
            self.assets = {row["symbol"]: row for row in rows if self.supported(row) and isinstance(row.get("symbol"), str)}
            self.assets_fetched_at = now

    async def validate_instrument(self, symbol: str) -> bool:
        await self.ensure_assets()
        if symbol not in self.assets:
            raise ProviderError("unsupported_or_nontradable_us_equity")
        return True

    async def search(self, query: str) -> list[dict]:
        await self.ensure_assets()
        needle = query.casefold().strip()
        rows = [asset for asset in self.assets.values()
                if needle in asset["symbol"].casefold() or needle in asset.get("name", "").casefold()]
        rows.sort(key=lambda row: (row["symbol"].casefold() != needle,
                                   not row["symbol"].casefold().startswith(needle), row["symbol"]))
        return [{"symbol": row["symbol"], "name": row.get("name", row["symbol"]),
                 "exchange": row["exchange"], "currency": "USD"} for row in rows[:25]]

    async def ensure_calendar(self) -> None:
        async with self._calendar_lock:
            now = self.clock()
            today = datetime.fromtimestamp(now / 1000, timezone.utc).astimezone(NEW_YORK).date()
            if self.calendar_known(now) and self.calendar_fetched_at is not None and now - self.calendar_fetched_at < 300_000:
                return
            start, end = today - timedelta(days=1), today + timedelta(days=7)
            rows = await self._get("/v2/calendar", {"start": start.isoformat(), "end": end.isoformat()})
            try:
                if not isinstance(rows, list):
                    raise ValueError("Calendar response is not a list")
                parsed = calendar_sessions(rows)
            except (KeyError, TypeError, ValueError):
                raise ProviderError("alpaca_calendar_invalid_schema") from None
            self.sessions = parsed
            self.calendar_start, self.calendar_end = start, end
            self.calendar_fetched_at = now

    def calendar_known(self, now_ms: int) -> bool:
        today = datetime.fromtimestamp(now_ms / 1000, timezone.utc).astimezone(NEW_YORK).date()
        return (
            self.calendar_fetched_at is not None and self.calendar_start is not None and self.calendar_end is not None
            and self.calendar_start <= today <= self.calendar_end
            and 0 <= now_ms - self.calendar_fetched_at <= 3_600_000
        )

    def regular_session(self, market_time_ms: int) -> bool:
        day = datetime.fromtimestamp(market_time_ms / 1000, timezone.utc).astimezone(NEW_YORK).date()
        session = self.sessions.get(day)
        # Closing-auction prints at the official close are allowed; later prints
        # are not. Trade condition T/U rejects even at that instant.
        return session is not None and session.opens_at <= market_time_ms <= session.closes_at

    def session_status(self, now_ms: int) -> str:
        if not self.calendar_known(now_ms):
            return "unknown"
        return "regular_open" if self.regular_session(now_ms) else "closed"

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()


class AlpacaFeed:
    def __init__(self, settings: Settings, store: Store, catalog: AlpacaCatalog,
                 delivery_ready: Callable[[], bool], clock: Callable[[], int] = utc_ms):
        self.settings, self.store, self.catalog = settings, store, catalog
        self.clock, self.delivery_ready = clock, delivery_ready
        self.state = "not_started"
        self.last_error: str | None = None
        self.authenticated = False
        self.subscribed: set[str] = set()
        self.subscribed_at: dict[str, int] = {}
        self.stream_epoch_ms: int | None = None
        self.last_transport_at: int | None = None
        self.last_message_at: int | None = None
        self.last_trade_received_at: dict[str, int] = {}
        self.last_eligible_trade_time: dict[str, int] = {}
        self.last_eligible_received_at: dict[str, int] = {}
        self.disconnected_at: int | None = None
        self.gap_count = 0
        self.last_gap: dict | None = None
        self.rejections: Counter[str] = Counter()
        self.wake = asyncio.Event()
        self._logger = logging.getLogger("stocksleep.alpaca.transport")
        # DEBUG frames contain authentication messages. Never enable frame logs.
        self._logger.setLevel(logging.WARNING)

    def transport_ready(self) -> bool:
        now = self.clock()
        max_heartbeat_age = (self.settings.heartbeat_seconds + self.settings.heartbeat_timeout_seconds + 2) * 1000
        return (self.authenticated and self.last_transport_at is not None
                and 0 <= now - self.last_transport_at <= max_heartbeat_age
                and self.catalog.calendar_known(now))

    def detection_ready_for(self, symbol: str) -> bool:
        # Can consume the first fresh print without pretending an older print
        # proves the current feed. Public monitoring state is stricter below.
        now = self.clock()
        return (self.transport_ready() and symbol in self.subscribed and symbol in self.catalog.assets
                and self.catalog.assets_fetched_at is not None
                and 0 <= now - self.catalog.assets_fetched_at <= 600_000)

    def ready_for(self, symbol: str) -> bool:
        now = self.clock()
        latest = self.last_eligible_trade_time.get(symbol)
        age = self.settings.max_trade_age_seconds
        return (self.detection_ready_for(symbol) and self.catalog.regular_session(now)
                and latest is not None and age is not None and 0 <= now - latest <= age * 1000)

    def status(self) -> dict:
        now = self.clock()
        symbols = {}
        for symbol in sorted(self.store.active_symbols() | set(self.last_trade_received_at)):
            market_at = self.last_eligible_trade_time.get(symbol)
            age = now - market_at if market_at is not None else None
            state = "fresh" if self.ready_for(symbol) else (
                "transport_disconnected" if not self.transport_ready() else
                "market_closed" if self.catalog.session_status(now) == "closed" else "no_recent_eligible_trade"
            )
            symbols[symbol] = {"subscribed": symbol in self.subscribed,
                               "last_trade_received_at": self.last_trade_received_at.get(symbol),
                               "last_eligible_market_event_time": market_at,
                               "last_eligible_received_at": self.last_eligible_received_at.get(symbol),
                               "eligible_trade_age_ms": age, "state": state}
        return {
            "kind": "alpaca", "feed": self.settings.alpaca_feed,
            "coverage": "IEX exchange only" if self.settings.alpaca_feed == "iex" else "US consolidated SIP",
            "state": self.state, "transport_connected": self.authenticated,
            "transport_ready": self.transport_ready(), "last_transport_at": self.last_transport_at,
            "last_message_at": self.last_message_at, "calendar_checked_at": self.catalog.calendar_fetched_at,
            "session": self.catalog.session_status(now), "max_trade_age_seconds": self.settings.max_trade_age_seconds,
            "reconnect_gap_count": self.gap_count, "last_gap": self.last_gap,
            "gap_recovery": "not_backfilled; a crossing during a gap may have been missed",
            "last_error": self.last_error, "rejections": dict(self.rejections), "symbols": symbols,
        }

    def trade_key(self, symbol: str, exchange: str, trade_id, time_ns: int) -> str:
        day = datetime.fromtimestamp(time_ns // 1_000_000_000, timezone.utc).astimezone(NEW_YORK).date()
        return f"{day.isoformat()}:{symbol}:{exchange}:{trade_id}"

    def _reset_observation(self, symbols: set[str]) -> None:
        if not symbols:
            return
        self.store.reset_movement_history(symbols)
        for symbol in symbols:
            self.last_eligible_trade_time.pop(symbol, None)
            self.last_eligible_received_at.pop(symbol, None)

    def _break_continuity(self, symbol: str) -> None:
        if symbol in self.last_eligible_trade_time:
            self._reset_observation({symbol})

    def process_message(self, message: dict) -> list[dict]:
        now = self.clock()
        self.last_message_at = now
        kind = message.get("T")
        if kind not in {"t", "c", "x"}:
            return []
        try:
            symbol = message["S"]
            market_ns = timestamp_ns(message["t"])
            exchange = message["x"]
            if not isinstance(symbol, str) or not isinstance(exchange, str):
                raise ValueError("Trade identity invalid")
            source = "alpaca:" + self.settings.alpaca_feed
            if kind in {"c", "x"}:
                ids = [message["oi"], message["ci"]] if kind == "c" else [message["i"]]
                if any(not isinstance(identity, int) or isinstance(identity, bool) or identity < 0 for identity in ids):
                    raise ValueError("Invalid corrected trade identity")
                keys = [self.trade_key(symbol, exchange, identity, market_ns) for identity in ids]
                evidence_keys = {"T", "S", "x", "t", "z", "oi", "op", "os", "oc", "ci", "cp", "cs", "cc", "i", "p", "s", "a"}
                evidence = {key: value for key, value in message.items() if key in evidence_keys}
                affected = self.store.retract(source, keys, symbol, market_ns,
                                              "corrected" if kind == "c" else "cancelled", evidence)
                self.rejections["correction_or_cancel"] += 1
                self.rejections["previous_alert_source_retracted"] += affected
                return []
            self.last_trade_received_at[symbol] = now
            market_ms = market_ns // 1_000_000
            if not self.detection_ready_for(symbol):
                self._break_continuity(symbol)
                self.rejections["provider_not_ready"] += 1
                return []
            if not self.delivery_ready():
                self._break_continuity(symbol)
                self.rejections["delivery_not_ready"] += 1
                return []
            if (self.stream_epoch_ms is None or market_ms < self.stream_epoch_ms
                    or market_ms < self.subscribed_at.get(symbol, 0)):
                self.rejections["before_connection_epoch"] += 1
                return []
            max_age = self.settings.max_trade_age_seconds
            if max_age is None or now - market_ms > max_age * 1000:
                self._break_continuity(symbol)
                self.rejections["stale_trade"] += 1
                return []
            if market_ms > now + self.settings.future_tolerance_ms:
                self.rejections["future_trade"] += 1
                return []
            if not self.catalog.regular_session(market_ms):
                self.rejections["outside_regular_session"] += 1
                return []
            if not conditions_eligible(message["z"], message["c"]):
                self.rejections["ineligible_condition"] += 1
                return []
            if not isinstance(message["p"], (Decimal, int)) or isinstance(message["p"], bool):
                raise ValueError("Provider price was not parsed as Decimal")
            price = format(message["p"], "f")
            price_decimal(price)
            if not isinstance(message["s"], int) or isinstance(message["s"], bool) or message["s"] <= 0:
                raise ValueError("Nonpositive trade size")
            if not isinstance(message["i"], int) or isinstance(message["i"], bool) or message["i"] < 0:
                raise ValueError("Invalid trade identity")
            tick = TradeTick(symbol, price, market_ns, source,
                             self.trade_key(symbol, exchange, message["i"], market_ns))
            latest = self.last_eligible_trade_time.get(symbol)
            if latest is not None and market_ms >= latest and (
                datetime.fromtimestamp(latest / 1000, NEW_YORK).date()
                != datetime.fromtimestamp(market_ms / 1000, NEW_YORK).date()
            ):
                self._break_continuity(symbol)
            if latest is None or market_ms >= latest:
                self.last_eligible_trade_time[symbol] = market_ms
                self.last_eligible_received_at[symbol] = now
            if self.settings.max_event_age_seconds is None:
                raise ValueError("Live delivery age unconfigured")
            return self.store.ingest(tick, self.settings.max_event_age_seconds * 1000)
        except (KeyError, TypeError, ValueError, OverflowError):
            self.rejections["malformed_message"] += 1
            return []

    @staticmethod
    def decode(raw: str | bytes) -> list[dict]:
        payload = json.loads(raw, parse_float=Decimal)
        if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
            raise ProviderError("alpaca_ws_invalid_schema")
        return payload

    async def _heartbeat(self, websocket) -> None:
        while True:
            await asyncio.sleep(self.settings.heartbeat_seconds)
            pong = await websocket.ping()
            await asyncio.wait_for(pong, self.settings.heartbeat_timeout_seconds)
            self.last_transport_at = self.clock()

    async def _confirmed(self, websocket, expected: str) -> list[dict]:
        # Authentication has a documented 10-second deadline; don't wait
        # indefinitely for an auth/subscription acknowledgment.
        deadline = asyncio.get_running_loop().time() + 8
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise ProviderError("alpaca_ws_ack_timeout")
            raw = await asyncio.wait_for(websocket.recv(), remaining)
            messages = self.decode(raw)
            self.last_message_at = self.clock()
            confirmed = False
            for message in messages:
                if message.get("T") == "error":
                    code = message.get("code")
                    raise ProviderError("alpaca_ws_error_" + str(code) if isinstance(code, int) else "alpaca_ws_error")
                if expected == "authenticated" and message.get("T") == "success" and message.get("msg") == "authenticated":
                    confirmed = True
                if expected == "subscription" and message.get("T") == "subscription":
                    self._apply_subscription([message])
                    confirmed = True
                elif expected == "subscription" and self.authenticated:
                    # Other symbols keep arriving while subscriptions change.
                    # Preserve those trades instead of dropping entire frames
                    # while waiting for an acknowledgment.
                    self.process_message(message)
            if confirmed:
                return messages

    def _apply_subscription(self, messages: list[dict]) -> None:
        for message in messages:
            if message.get("T") == "subscription":
                trades = message.get("trades", [])
                if not isinstance(trades, list) or any(not isinstance(symbol, str) for symbol in trades):
                    raise ProviderError("alpaca_ws_invalid_subscription")
                confirmed = set(trades)
                changed = confirmed ^ self.subscribed
                self._reset_observation(changed)
                for symbol in changed:
                    if symbol in confirmed:
                        self.subscribed_at[symbol] = self.clock()
                    else:
                        self.subscribed_at.pop(symbol, None)
                self.subscribed = confirmed

    async def _idle_wait(self, seconds: float) -> None:
        self.wake.clear()
        try:
            await asyncio.wait_for(self.wake.wait(), seconds)
        except TimeoutError:
            pass

    async def _connection(self, wanted: set[str]) -> None:
        url = f"wss://stream.data.alpaca.markets/v2/{self.settings.alpaca_feed}"
        self.state = "connecting"
        async with connect(url, open_timeout=10, close_timeout=3, ping_interval=None,
                           max_size=4_194_304, max_queue=64, logger=self._logger) as websocket:
            await websocket.send(json.dumps({"action": "auth", "key": self.settings.alpaca_key_id,
                                             "secret": self.settings.alpaca_secret_key}))
            await self._confirmed(websocket, "authenticated")
            self.authenticated = True
            self.stream_epoch_ms = self.clock()
            self.last_transport_at = self.clock()
            self.last_error = None
            if self.disconnected_at is not None:
                self.gap_count += 1
                self.last_gap = {"started_at": self.disconnected_at, "ended_at": self.stream_epoch_ms,
                                 "crossings_may_have_been_missed": True}
                self.disconnected_at = None
            await websocket.send(json.dumps({"action": "subscribe", "trades": sorted(wanted)}))
            self._apply_subscription(await self._confirmed(websocket, "subscription"))
            if not wanted <= self.subscribed:
                raise ProviderError("alpaca_ws_subscription_unconfirmed")
            self.state = "subscribed"
            heartbeat = asyncio.create_task(self._heartbeat(websocket))
            try:
                while True:
                    if heartbeat.done():
                        heartbeat.result()
                        raise ProviderError("alpaca_heartbeat_stopped")
                    now = self.clock()
                    # Catalog/calendar errors cause a reconnect and false
                    # readiness; don't continue indefinitely with stale data.
                    await self.catalog.ensure_calendar()
                    await self.catalog.ensure_assets()
                    desired = self.store.feed_symbols()
                    unsupported = desired - set(self.catalog.assets)
                    if unsupported:
                        self.rejections["unsupported_registered_symbol"] += len(unsupported)
                    desired &= set(self.catalog.assets)
                    add, remove = desired - self.subscribed, self.subscribed - desired
                    if remove:
                        await websocket.send(json.dumps({"action": "unsubscribe", "trades": sorted(remove)}))
                        self._apply_subscription(await self._confirmed(websocket, "subscription"))
                    if add:
                        await websocket.send(json.dumps({"action": "subscribe", "trades": sorted(add)}))
                        self._apply_subscription(await self._confirmed(websocket, "subscription"))
                        if not desired <= self.subscribed:
                            raise ProviderError("alpaca_ws_subscription_unconfirmed")
                    if not desired:
                        self.state = "idle_no_active_rules"
                        return
                    try:
                        raw = await asyncio.wait_for(websocket.recv(), 1)
                    except TimeoutError:
                        continue
                    for message in self.decode(raw):
                        if message.get("T") == "error":
                            code = message.get("code")
                            raise ProviderError("alpaca_ws_error_" + str(code) if isinstance(code, int) else "alpaca_ws_error")
                        if message.get("T") == "subscription":
                            self._apply_subscription([message])
                        else:
                            self.process_message(message)
            finally:
                self.authenticated = False
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)

    async def run(self) -> None:
        backoff = 1
        while True:
            try:
                wanted = self.store.feed_symbols()
                if not wanted:
                    self.state = "idle_no_active_rules"
                    await self._idle_wait(1)
                    continue
                await self.catalog.ensure_assets()
                await self.catalog.ensure_calendar()
                unsupported = wanted - set(self.catalog.assets)
                if unsupported:
                    self.last_error = "unsupported_registered_symbol"
                wanted &= set(self.catalog.assets)
                if not wanted:
                    self.state = "no_supported_active_rules"
                    await self._idle_wait(5)
                    continue
                try:
                    await self._connection(wanted)
                finally:
                    self.authenticated = False
                    lost, self.subscribed = self.subscribed, set()
                    self.subscribed_at.clear()
                    self._reset_observation(lost)
                backoff = 1
            except asyncio.CancelledError:
                self.state = "stopped"
                raise
            except Exception as error:
                self.state = "disconnected"
                self.last_error = str(error) if isinstance(error, ProviderError) else "alpaca_" + type(error).__name__
                if self.disconnected_at is None:
                    self.disconnected_at = self.clock()
                await self._idle_wait(backoff)
                backoff = min(backoff * 2, 30)
