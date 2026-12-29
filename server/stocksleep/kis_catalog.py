"""Read-only KIS US master files and the published joint equity schedule."""

from __future__ import annotations

import asyncio
import io
import zipfile
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from typing import Callable

import httpx

from .models import SYMBOL_PATTERN, utc_ms
from .provider import NEW_YORK, ProviderError, epoch_ms


# Scheduled equity sessions only. Checked 2026-12-23 against both calendars:
# https://www.nyse.com/trade/hours-calendars
# https://www.nasdaq.com/market-activity/stock-market-holiday-schedule
# Never extrapolate a year (e.g. NYSE already lists 2028, Nasdaq does not).
HOLIDAYS = {
    2026: {101, 119, 216, 403, 525, 619, 703, 907, 1126, 1225},
    2027: {101, 118, 215, 326, 531, 618, 705, 906, 1125, 1224},
}
EARLY_CLOSES = {2026: {1127, 1224}, 2027: {1126}}
EXCHANGES = {"NAS": "NASDAQ", "NYS": "NYSE", "AMS": "AMEX"}
MASTER_URL = "https://new.real.download.dws.co.kr/common/master/"
MAX_ZIP = 4 * 1024 * 1024
MAX_FILE = 16 * 1024 * 1024


OPEN_TIME = time(9, 30)


def _close_time(day: date) -> time | None:
    mmdd = day.month * 100 + day.day
    if day.weekday() >= 5 or mmdd in HOLIDAYS[day.year]:
        return None
    return time(13) if mmdd in EARLY_CLOSES[day.year] else time(16)


def session_status(at_ms: int) -> str:
    local = datetime.fromtimestamp(at_ms / 1000, NEW_YORK)
    if local.year not in HOLIDAYS or local.year not in EARLY_CLOSES:
        return "unknown"
    close = _close_time(local.date())
    return "regular_open" if close and OPEN_TIME <= local.time() <= close else "closed"


@lru_cache(maxsize=32)
def session_anchors(day: date) -> tuple[int | None, int | None]:
    """Scheduled open and preceding scheduled close, never execution timestamps."""
    if day.year not in HOLIDAYS or day.year not in EARLY_CLOSES or not _close_time(day):
        return None, None
    opening = epoch_ms(datetime.combine(day, OPEN_TIME, NEW_YORK))
    prior = day - timedelta(days=1)
    while prior.year in HOLIDAYS and prior.year in EARLY_CLOSES:
        if close := _close_time(prior):
            return opening, epoch_ms(datetime.combine(prior, close, NEW_YORK))
        prior -= timedelta(days=1)
    return opening, None  # Do not extrapolate the preceding year's schedule.


def parse_master(code: str, content: bytes) -> list[dict]:
    """KIS stocks_info/overseas_stock_code.py, CP949 tab-separated .COD.
    Only read the expected member in memory. Ignore price and account fields.
    """
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        members = archive.infolist()
        if (len(members) != 1 or members[0].filename.upper() != code + "MST.COD"
                or not 0 < members[0].file_size <= MAX_FILE):
            raise ValueError("master layout")
        raw = archive.read(members[0])
    results = []
    for line in raw.decode("cp949").splitlines():
        if not line:
            continue
        fields = [field.strip() for field in line.split("\t")]
        if len(fields) != 24 or fields[0] != "US" or fields[2] != code:
            raise ValueError("master schema")
        symbol, realtime, korean, english, kind, currency = fields[4:10]
        if kind not in {"2", "3"} or currency != "USD" or not SYMBOL_PATTERN.fullmatch(symbol):
            continue
        # No speculative translation of tickers such as BRK/B to BRK.B.
        if realtime != code + symbol or len(realtime) + 1 > 16:
            continue
        results.append({"symbol": symbol, "name": korean or english or symbol, "english": english,
                        "exchange": EXCHANGES[code], "currency": currency, "tr_key": "D" + realtime})
    if not results:
        raise ValueError("empty master")
    return results


class KisCatalog:
    def __init__(self, clock: Callable[[], int] = utc_ms, client: httpx.AsyncClient | None = None):
        self.clock = clock
        self.client = client or httpx.AsyncClient(timeout=10.0, trust_env=False, follow_redirects=False)
        self._owns_client = client is None
        self._lock = asyncio.Lock()
        self.assets: dict[str, dict] = {}
        self.assets_fetched_at: int | None = None

    def current(self, at_ms: int, ttl_ms: int = 300_000) -> bool:
        return self.assets_fetched_at is not None and 0 <= at_ms - self.assets_fetched_at < ttl_ms

    async def _download(self, code: str) -> list[dict]:
        url = MASTER_URL + code.lower() + "mst.cod.zip"
        content = bytearray()
        async with self.client.stream("GET", url, follow_redirects=False) as response:
            if response.status_code != 200:
                raise ProviderError("kis_master_http_" + str(response.status_code))
            async for chunk in response.aiter_bytes():
                if len(content) + len(chunk) > MAX_ZIP:
                    raise ProviderError("kis_master_too_large")
                content.extend(chunk)
        return await asyncio.to_thread(parse_master, code, bytes(content))

    async def ensure_assets(self) -> None:
        async with self._lock:
            if self.current(self.clock()):
                return
            try:
                async with asyncio.timeout(15):
                    rows = await asyncio.gather(*(self._download(code) for code in EXCHANGES),
                                                return_exceptions=True)
                full = {}
                ambiguous = set()
                for market in rows:
                    if isinstance(market, BaseException):
                        raise market
                    for asset in market:
                        symbol = asset["symbol"]
                        if symbol in full:
                            ambiguous.add(symbol)
                        full[symbol] = asset
                for symbol in ambiguous:
                    del full[symbol]
                if not full:
                    raise ValueError("empty combined master")
            except ProviderError:
                raise
            except (httpx.HTTPError, TimeoutError):
                raise ProviderError("kis_master_unavailable") from None
            except Exception:
                raise ProviderError("kis_master_invalid_schema") from None
            self.assets = full
            self.assets_fetched_at = self.clock()

    async def validate_instrument(self, symbol: str) -> bool:
        await self.ensure_assets()
        if symbol not in self.assets:
            raise ProviderError("unsupported_or_nontradable_us_equity")
        return True

    async def search(self, query: str) -> list[dict]:
        needle = query.strip().casefold()
        if not needle:
            return []
        await self.ensure_assets()
        matched = [asset for asset in self.assets.values() if any(
            needle in asset[key].casefold() for key in ("symbol", "english", "name")
        )]
        matched.sort(key=lambda a: (a["symbol"].casefold() != needle,
                                    needle not in {a["name"].casefold(), a["english"].casefold()},
                                    not a["symbol"].casefold().startswith(needle), a["symbol"]))
        return [{k: a[k] for k in ("symbol", "name", "exchange", "currency")} for a in matched[:25]]

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()
