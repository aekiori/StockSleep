"""Calendar shared by replay, reports and long-term retention."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Iterator

from .kis_catalog import EARLY_CLOSES, HOLIDAYS, session_anchors
from .provider import NEW_YORK


def bounds(day: date) -> tuple[int, int] | None:
    """Use exactly the supported KIS calendar. Never infer an unknown year."""
    if day.year not in HOLIDAYS or day.year not in EARLY_CLOSES:
        return None
    md = day.month * 100 + day.day
    opening, _ = session_anchors(day)
    if opening is None:
        return None
    close = time(13) if md in EARLY_CLOSES[day.year] else time(16)
    return opening, int(datetime.combine(day, close, NEW_YORK).timestamp()) * 1000


def local_day(ms: int) -> date:
    return datetime.fromtimestamp(ms / 1000, NEW_YORK).date()


def sessions(start: int, end: int) -> Iterator[tuple[int, int]]:
    day = local_day(start)
    while day <= local_day(end):
        interval = bounds(day)
        if interval and interval[1] >= start and interval[0] <= end:
            yield max(start, interval[0]), min(end, interval[1])
        day += timedelta(days=1)


def closed_sessions(now: int, count: int) -> Iterator[tuple[int, int]]:
    """Newest first. Stop at an unknown calendar instead of guessing trading days."""
    day = local_day(now)
    while count and day.year in HOLIDAYS and day.year in EARLY_CLOSES:
        window = bounds(day)
        if window and window[1] < now:
            yield window
            count -= 1
        day -= timedelta(days=1)
