"""Wire format of KIS [실시간-007] for free US HDFSCNT0 trade updates."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from .kis_catalog import session_anchors, session_status
from .models import SYMBOL_PATTERN, TradeTick, price_decimal
from .provider import NEW_YORK, ProviderError, epoch_ms


TR_ID = "HDFSCNT0"
SEOUL = ZoneInfo("Asia/Seoul")
FIELD_COUNT = 26
VOLUME = re.compile(r"[0-9]{1,12}")
SIGNED_DECIMAL = re.compile(r"[+-]?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")


def subscription(key: str, approval: str, subscribe: bool) -> str:
    return json.dumps({
        "header": {"approval_key": approval, "tr_type": "1" if subscribe else "2",
                   "custtype": "P", "content-type": "utf-8"},
        "body": {"input": {"tr_id": TR_ID, "tr_key": key}},
    })


def control(raw: str) -> tuple[str, str] | None:
    """Return the acknowledged action and instrument. None requires a Pong."""
    try:
        message = json.loads(raw)
        header = message["header"]
        if header["tr_id"] == "PINGPONG" and message.get("body") is None:
            return None
        if header["tr_id"] != TR_ID or header.get("encrypt") != "N":
            raise ProviderError("kis_unexpected_channel")
        body = message["body"]
        if body["rt_cd"] != "0":
            # Neither provider text nor key material may reach health or logs.
            raise ProviderError("kis_subscription_rejected")
        key = header["tr_key"]
        if not isinstance(key, str):
            raise ValueError
        action, result = body["msg1"].split()
        if action not in {"SUBSCRIBE", "UNSUBSCRIBE"} or result != "SUCCESS":
            raise ValueError
        return action, key
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        raise ProviderError("kis_invalid_control") from None


def records(frame: str) -> list[list[str]]:
    parts = frame.split("|")
    if (len(parts) != 4 or parts[:2] != ["0", TR_ID]
            or not re.fullmatch(r"[0-9]{1,4}", parts[2])):
        raise ProviderError("kis_invalid_frame")
    count = int(parts[2])
    fields = parts[3].removesuffix("^").split("^")
    if count < 1 or len(fields) != count * FIELD_COUNT:
        raise ProviderError("kis_invalid_count")
    return [fields[i:i + FIELD_COUNT] for i in range(0, len(fields), FIELD_COUNT)]


@dataclass(frozen=True)
class Print:
    tick: TradeTick
    key: str
    day: str
    volume: int
    total: int
    # May be adjusted for corporate actions. It can veto an inconsistent
    # daily CLOS, but can never supply a TradeTick previous-close anchor.
    comparison_basis: str | None = None


def _comparison_basis(last: Decimal, sign: str, diff: str, rate: str) -> str | None:
    """Infer KIS's previous-day comparison basis only from consistent fields.

    HDFSCNT0 has no BASE field. DIFF is a price change, RATE is percent.
    Check the KIS ordinary up/flat/down convention against the numbers.
    An unsigned pair that fits *both* directions cannot establish a close.
    Never use the rounded percentage itself to reconstruct a price.
    """
    if sign not in {"2", "3", "5"} or any(
            len(value) > 128 or not SIGNED_DECIMAL.fullmatch(value) for value in (diff, rate)):
        return None
    with localcontext() as ctx:
        # Exact differences and cross-products, including long valid LAST values.
        ctx.prec = 400
        amount, percent = abs(Decimal(diff)), abs(Decimal(rate))
        if sign == "3":
            return format(last, "f") if not amount and not percent else None
        up = sign == "2"
        if not amount or any(value.startswith("-" if up else "+") for value in (diff, rate)):
            return None
        # Accept at most half a hundredth of a percentage point of display
        # rounding. Preserve more precise reported percentages when supplied.
        tolerance = Decimal(5).scaleb(min(-2, percent.as_tuple().exponent) - 1)

        def fits(base: Decimal) -> bool:
            return base > 0 and abs(amount * 100 - percent * base) <= tolerance * base

        base = last - amount if up else last + amount
        signed = any(value.startswith(("+", "-")) for value in (diff, rate))
        if not fits(base) or (not signed and fits(last + amount if up else last - amount)):
            return None
        result = format(base, "f")
        return result if len(result) <= 128 else None


def parse_print(fields: list[str]) -> Print:
    # https://apiportal.koreainvestment.com/apiservice-apiservice?/tryitout/HDFSCNT0
    # MTYP=2 is regular, 1 and 3 are extended hours. Independent ET gate in feed.
    if fields[25] != "2":
        raise ProviderError("non_regular_market_type")
    key, symbol, _, day, local_day, local_time, korea_day, korea_time = fields[:8]
    if not SYMBOL_PATTERN.fullmatch(symbol) or key != "D" + key[1:4] + symbol or key[1:4] not in {
        "NAS", "NYS", "AMS"
    }:
        raise ProviderError("invalid_instrument")
    try:
        # Portal length entries for XYMD/KYMD say 6. Also accept YYYYMMDD,
        # with full year anchored by TYMD (8) and secondary date/time in KST.
        if (not re.fullmatch(r"[0-9]{8}", day) or local_day not in (day, day[2:])
                or not re.fullmatch(r"[0-9]{6}", local_time)):
            raise ValueError
        local = datetime.strptime(day + local_time, "%Y%m%d%H%M%S").replace(tzinfo=NEW_YORK)
        korea = local.astimezone(SEOUL)
        if (korea_day not in {korea.strftime("%Y%m%d"), korea.strftime("%y%m%d")}
                or korea_time != korea.strftime("%H%M%S")):
            raise ValueError
        market_ms = epoch_ms(local)
    except (ValueError, OverflowError, OSError):
        raise ProviderError("invalid_trade_time") from None
    price = fields[11]
    try:
        last = price_decimal(price)
    except ValueError:
        raise ProviderError("invalid_price") from None
    if not VOLUME.fullmatch(fields[19]) or not VOLUME.fullmatch(fields[20]):
        raise ProviderError("invalid_volume")
    size, total = int(fields[19]), int(fields[20])
    if not 0 < size <= total:
        raise ProviderError("invalid_volume")
    # Primary field definitions: examples_llm/overseas_stock/delayed_ccnl/
    # chk_delayed_ccnl.py in koreainvestment/open-trading-api. KIS explicitly
    # warns that the intraday US OPEN can be corrected the following day.
    # Invalid supplemental fields must not suppress ordinary valid LAST trades.
    opening = comparison = open_at = None
    if session_status(market_ms) == "regular_open":
        start, _ = session_anchors(local.date())
        try:
            first, high, low = (price_decimal(value) for value in fields[8:11])
        except ValueError:
            pass
        else:
            if low <= first <= high and low <= last <= high:
                opening, open_at = fields[8], start
        comparison = _comparison_basis(last, *fields[12:15])
    # The source has no exchange trade ID. The same cumulative volume in a
    # session cannot produce another alert by changing price or seconds.
    tick = TradeTick(symbol, price, market_ms * 1_000_000, "kis:" + TR_ID, f"{day}:{key}:{total}",
                     volume=size, open_price=opening, open_at=open_at)
    return Print(tick, key, day, size, total, comparison)
