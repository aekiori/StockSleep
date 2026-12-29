"""Prepare one dated, unadjusted KIS daily close for an armed opening rule.

Uses the feed's own HTTPS-only KIS client. No order or account identifiers,
WS key, disk token cache, alternate provider or intraday reconstruction.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from time import monotonic
from typing import Callable

import httpx

from .conditions import OPEN_FRESH_NS
from .config import Settings
from .kis_catalog import EXCHANGES, KisCatalog, session_anchors
from .kis_demand import Demand, needs_close, read_demand
from .kis_protocol import SEOUL, Print
from .models import SYMBOL_PATTERN, price_decimal
from .provider import NEW_YORK, ProviderError, epoch_ms
from .store import Store


TOKEN_URL = "https://openapi.koreainvestment.com:9443/oauth2/tokenP"
DAILY_URL = "https://openapi.koreainvestment.com:9443/uapi/overseas-price/v1/quotations/dailyprice"
DAILY_TR = "HHDFS76240000"
MAX_AGE_MS = 10 * 3_600_000  # Only the target NY morning, never the prior evening.
TOKEN_RETRY = 61.0
DAILY_RETRY = 60.0
DAILY_INTERVAL = 1.0
REQUEST_TIMEOUT = 8.0


@dataclass(frozen=True)
class DailyClose:
    key: str
    opening: int
    previous_at: int
    price: str
    fetched_at: int


def _anchors(ms: int):
    return session_anchors(datetime.fromtimestamp(ms / 1000, NEW_YORK).date())


def _enabled(settings: Settings) -> bool:
    return (settings.provider == "kis" and settings.live_enabled is True and not settings.test_mode
            and settings.kis_allow_unencrypted_ws is True and bool(settings.kis_app_key and settings.kis_app_secret))


def _token_lifetime(body: dict, now: int) -> tuple[str, int]:
    # KIS may return an existing token. Never assume a fresh 24 hours.
    token = body.get("access_token")
    if (not isinstance(token, str) or not 0 < len(token) <= 8192 or not token.isascii()
            or not token.isprintable() or " " in token
            or str(body.get("token_type", "Bearer")).lower() != "bearer"):
        raise ProviderError("daily_invalid_token")
    limits = []
    if "expires_in" in body:
        seconds = body["expires_in"]
        if type(seconds) is not int or seconds <= 0:
            raise ProviderError("daily_invalid_token")
        limits.append(now + min(seconds, 86_400) * 1000)
    if "access_token_token_expired" in body:
        try:
            expires = datetime.strptime(body["access_token_token_expired"], "%Y-%m-%d %H:%M:%S")
            limits.append(epoch_ms(expires.replace(tzinfo=SEOUL)))
        except (ValueError, TypeError, OverflowError):
            raise ProviderError("daily_invalid_token") from None
    if not limits or min(limits) <= now + 60_000:
        raise ProviderError("daily_token_expired")
    return token, min(*limits, now + 86_400_000) - 60_000


def _closing_price(body: dict, key: str, date: str) -> str:
    # KIS examples_llm/overseas_stock/dailyprice/{dailyprice,chk_dailyprice}.py
    # MODP=0 means unadjusted. Never take the first row without matching XYMD.
    if body.get("rt_cd") != "0":
        raise ProviderError("daily_request_rejected")
    identity = body.get("output1")
    if isinstance(identity, list) and len(identity) == 1:
        identity = identity[0]
    if not isinstance(identity, dict) or identity.get("rsym") != key:
        raise ProviderError("daily_instrument_mismatch")
    rows = body.get("output2")
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ProviderError("daily_invalid_rows")
    matches = [row for row in rows if row.get("xymd") == date]
    if len(matches) != 1:
        raise ProviderError("daily_date_missing" if not matches else "daily_date_ambiguous")
    value = matches[0].get("clos")
    try:
        price_decimal(value)
    except ValueError:
        raise ProviderError("daily_invalid_close") from None
    return value


async def _json(client: httpx.AsyncClient, url: str, timeout: float, **kwargs) -> dict:
    # Only callers below select the URL. Do not expose HTTPX exceptions,
    # request headers, provider messages or token payloads via health/logs.
    if url not in {TOKEN_URL, DAILY_URL} or timeout <= 0:
        raise ProviderError("daily_not_prepared")
    kind = "token" if url == TOKEN_URL else "daily"
    reason = kind + "_unavailable"
    try:
        async with asyncio.timeout(timeout):
            async with client.stream("POST" if url == TOKEN_URL else "GET", url,
                                     follow_redirects=False, **kwargs) as response:
                if response.status_code != 200:
                    reason = kind + "_http_" + str(response.status_code)
                else:
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > 512 * 1024:
                            reason = "daily_response_too_large"
                            break
                        data.extend(chunk)
                    else:
                        body = json.loads(data)
                        if isinstance(body, dict):
                            return body
    except Exception:
        pass
    raise ProviderError(reason)


class DailyPrices:
    """One bounded background request sequence at a time, owned by KisFeed.run."""

    def __init__(self, store: Store, catalog: KisCatalog, clock: Callable[[], int]):
        self.store, self.catalog, self.clock = store, catalog, clock
        self.cache: dict[str, DailyClose] = {}
        self._issues: dict[str, tuple[int, str]] = {}
        self._retry: dict[str, float] = {}
        self._next_request = self._next_token = 0.0
        self._token = ""
        self._expires = 0
        self._task: asyncio.Task | None = None

    def required(self, opening: int | None) -> set[str]:
        if opening is None:
            return set()
        return read_demand(self.store, self.clock(), opening).daily

    def _eligible(self, symbol: str, key: str, opening: int) -> bool:
        now = self.clock()
        return (now < opening and _anchors(now)[0] == opening and self.catalog.current(now, 600_000)
                and self.catalog.assets.get(symbol, {}).get("tr_key") == key
                and needs_close(self.store, symbol, opening))

    def _valid(self, symbol, key, opening, prior, now) -> bool:
        entry = self.cache.get(symbol)
        if not (entry and entry.key == key and entry.opening == opening and entry.previous_at == prior
                and prior is not None and prior < entry.fetched_at < opening
                and entry.fetched_at <= now and opening - entry.fetched_at <= MAX_AGE_MS
                and _anchors(entry.fetched_at)[0] == opening):
            return False
        try:
            price_decimal(entry.price)
        except ValueError:
            return False
        return True

    def status(self, symbol, key, now, opening, prior):
        if prior is None:
            return "daily_prior_session_unknown"
        issue = self._issues.get(symbol)
        if issue and issue[0] == opening:
            return issue[1]
        if self._valid(symbol, key, opening, prior, now):
            return "daily_verified"
        if symbol in self.cache:
            return "daily_stale_or_mismatched"
        return "daily_close_missing" if now >= opening else "daily_pending"

    def attach(self, item: Print, now: int) -> Print:
        """Called only for the first admissible print of a new trading day."""
        tick = item.tick
        opening, prior = _anchors(tick.market_time_ms)
        if opening is None or not needs_close(self.store, tick.symbol, opening):
            return item
        reason = self.status(tick.symbol, item.key, now, opening, prior)
        if not self._valid(tick.symbol, item.key, opening, prior, now):
            if reason in {"daily_pending", "daily_loading"}:
                reason = "daily_close_missing"
        elif tick.market_time_ns - opening * 1_000_000 > OPEN_FRESH_NS:
            reason = "opening_print_late"
        elif tick.open_at != opening or tick.open_price is None:
            reason = "opening_price_missing"
        else:
            price = self.cache[tick.symbol].price
            if item.comparison_basis is not None and Decimal(item.comparison_basis) != price_decimal(price):
                reason = "daily_comparison_mismatch"
            else:
                self._issues.pop(tick.symbol, None)
                return replace(item, tick=replace(tick, previous_close=price, previous_close_at=prior))
        self._issues[tick.symbol] = opening, reason
        return item

    def schedule(self, settings: Settings, demand: Demand | None = None) -> None:
        # Never wait for a token, rate limiter or daily response on the WS loop.
        now = self.clock()
        opening, prior = _anchors(now)
        if (not _enabled(settings) or opening is None or prior is None or now >= opening or now <= prior
                or not self.catalog.current(now, 600_000) or (self._task and not self._task.done())):
            return
        when = monotonic()
        if when < self._next_request or (now >= self._expires and when < self._next_token):
            return
        required = demand.daily if demand and demand.opening == opening else self.required(opening)
        for symbol in sorted(required):
            key = self.catalog.assets.get(symbol, {}).get("tr_key", "")
            if (not SYMBOL_PATTERN.fullmatch(symbol) or key[1:4] not in EXCHANGES
                    or key != "D" + key[1:4] + symbol or self._valid(symbol, key, opening, prior, now)
                    or when < self._retry.get(symbol, 0)):
                continue
            self._issues[symbol] = opening, "daily_loading"
            self._task = asyncio.create_task(self._prepare(settings, symbol, key, opening, prior))
            return

    async def _prepare(self, settings, symbol, key, opening, prior):
        reason = "daily_unavailable"
        try:
            if not _enabled(settings) or not self._eligible(symbol, key, opening):
                self._issues[symbol] = opening, "daily_not_prepared"
                return
            now = self.clock()
            if now >= self._expires:
                self._next_token = monotonic() + TOKEN_RETRY
                body = await _json(self.catalog.client, TOKEN_URL, min(REQUEST_TIMEOUT, (opening - now) / 1000),
                                   json={"grant_type": "client_credentials", "appkey": settings.kis_app_key,
                                         "appsecret": settings.kis_app_secret})
                self._token, self._expires = _token_lifetime(body, now)
                if not self._eligible(symbol, key, opening):
                    self._issues[symbol] = opening, "daily_not_prepared"
                    return
            if self.clock() >= self._expires:
                self._issues[symbol] = opening, "daily_not_prepared"
                return
            self._next_request = monotonic() + DAILY_INTERVAL
            date = datetime.fromtimestamp(prior / 1000, NEW_YORK).strftime("%Y%m%d")
            body = await _json(
                self.catalog.client, DAILY_URL, min(REQUEST_TIMEOUT, (opening - self.clock()) / 1000),
                headers={"authorization": "Bearer " + self._token, "appkey": settings.kis_app_key,
                         "appsecret": settings.kis_app_secret, "custtype": "P", "tr_id": DAILY_TR,
                         "tr_cont": "", "content-type": "application/json; charset=utf-8"},
                params={"AUTH": "", "EXCD": key[1:4], "SYMB": symbol, "GUBN": "0", "BYMD": date, "MODP": "0"},
            )
            price = _closing_price(body, key, date)
            if not self._eligible(symbol, key, opening):
                self._issues[symbol] = opening, "daily_not_prepared"
                return
            self.cache[symbol] = DailyClose(key, opening, prior, price, self.clock())
            self._issues.pop(symbol, None)
            self._retry.pop(symbol, None)
            return
        except ProviderError as error:
            reason = str(error)
        except Exception:
            pass
        if reason in {"daily_http_401", "daily_http_403"}:
            self._token, self._expires = "", 0
        self._issues[symbol] = opening, reason
        self._retry[symbol] = monotonic() + DAILY_RETRY

    async def stop(self):
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None
        self._token, self._expires = "", 0
        self.cache.clear()
        self._issues.clear()
        self._retry.clear()
