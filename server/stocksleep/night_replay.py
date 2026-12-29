"""Replay only locally recorded regular-session trades through the production Store.

Each replay has a private, in-memory database. It has no device registration,
credentials, dispatcher, sender, production callbacks or effect on live activations.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .conditions import OPEN_FRESH_NS
from .models import PERCENT_PATTERN, RuleWrite, TradeTick
from .night_archive import restore_window
from .night_calendar import bounds, closed_sessions, local_day
from .night_history import History, dependencies
from .provider import NEW_YORK
from .store import Store


class ReplayStore(Store):
    """Same SQL, activation/reset path and matcher. Only connection lifetime differs."""
    def __init__(self, now):
        self.now = now
        super().__init__(Path(":memory:"), "isolated-replay", lambda: self.now)
        self.memory = sqlite3.connect(":memory:", isolation_level=None)
        self.memory.row_factory = sqlite3.Row
        self.memory.execute("PRAGMA foreign_keys=ON")
        self.initialize()

    @contextmanager
    def _connection(self):
        yield self.memory


def _variants(body):
    yield body
    if "change_percent" not in body:
        return
    for increment in (1, 2):
        value = Decimal(body["change_percent"]) + increment
        if body["direction"] == "fall" and value >= 100:
            continue
        text = format(value, "f")
        if PERCENT_PATTERN.fullmatch(text):
            yield {**body, "change_percent": text}


def _shift(body, opening):
    options = body.get("options") or {}
    if "start_at" not in options:
        return body
    start = datetime.fromtimestamp(options["start_at"] / 1000, NEW_YORK)
    end = datetime.fromtimestamp(options["end_at"] / 1000, NEW_YORK)
    offset = local_day(opening) - start.date()
    # A post-midnight end can belong to the following ET date. Anchor on
    # the date of the opening when the interval started after market close.
    if start.hour >= 16 and start.date() < end.date():
        offset -= timedelta(days=1)
    return {**body, "options": {**options, "start_at": int((start + offset).timestamp() * 1000),
                                "end_at": int((end + offset).timestamp() * 1000)}}


def _day(history, conn, body, opening, close, cancelled, *, cache=None):
    versions = list(_variants(_shift(body, opening)))
    options = versions[0].get("options", {})
    start, end = max(opening, options.get("start_at", opening)), min(close, options.get("end_at", close + 1) - 1)
    symbols = sorted(dependencies(body))
    row = {"date": local_day(opening).isoformat(), "samples": 0, "partial": True, "triggered": False, "first_at": None}
    fired = {}
    if end < start:
        return row, fired
    restore_window(conn, history.scope, start, end)
    # The observation journal is append-only. Recheck coverage and exact
    # identities on every lookup, including late prints and new peer data.
    signatures = {s: tuple(conn.execute(
        "SELECT count(*),max(id) FROM night_ticks WHERE device=? AND test=? AND symbol=? "
        "AND stamp BETWEEN ? AND ?", (*history.scope, s, start * 1_000_000,
                                      (end + 1) * 1_000_000 - 1)).fetchone()) for s in symbols}
    row["samples"] = signatures[body["symbol"]][0]
    row["partial"] = not all(signatures[s][0] and history.covered(conn, s, start, end) for s in symbols)
    cache_key = None
    if cache is not None and not row["partial"]:
        cache_key = (history.scope, opening, close, json.dumps(versions[0], sort_keys=True),
                     tuple(signatures.items()))
        if cache_key in cache:
            cache.move_to_end(cache_key)
            stored, hits = cache[cache_key]
            return stored.copy(), hits.copy()
    if options.get("anchor") == "open_gap":
        # No previous-session daily close, missing opening print or opening
        # outside the schedule is "unknown", never a complete non-hit.
        first = next(history.ticks(conn, (body["symbol"],), opening, min(close, opening + OPEN_FRESH_NS // 1_000_000)), None)
        if (not first or not first["previous_close"] or not first["open_price"]
                or first["open_at"] != opening or first["stamp"] - opening * 1_000_000 > OPEN_FRESH_NS
                or start > opening):
            row["partial"] = True
            row["reason"] = "missing_opening_reference"
            return row, fired
    if not row["samples"]:
        return row, fired
    if cancelled.is_set():
        raise InterruptedError("Replay stopped")
    engine = ReplayStore(opening)
    try:
        for idx, variant in enumerate(versions):
            engine.write_rule(str(idx), RuleWrite.model_validate(
                {**variant, "activation_id": f"simulation-{idx}", "version": 1, "deleted": False, "enabled": True}))
        last_segments = {}
        gaps = iter(conn.execute(
            "SELECT symbol,noticed FROM night_gaps WHERE device=? AND test=? AND noticed BETWEEN ? AND ? "
            "ORDER BY noticed,id", (*history.scope, opening, close)))
        gap = next(gaps, None)
        # The condition gate excludes pre-start prints before it seeds any
        # history. A first valid minute needs no hidden warm-up interval.
        # Keep gap observation timestamps independent from exchange timestamps.
        for sample in history.ticks(conn, symbols, start, end):
            if cancelled.is_set():
                raise InterruptedError("Replay stopped")
            engine.now = sample["seen"]
            while gap and gap["noticed"] <= sample["seen"]:
                if last_segments and gap["symbol"] in symbols:
                    engine.reset_movement_history({gap["symbol"]})
                    # All threshold variants share the same dependencies. A
                    # lost peer may have had no in-range print before the gap.
                    last_segments.clear()
                gap = next(gaps, None)
            symbol = sample["symbol"]
            segment = sample["segment"]
            if last_segments.get(symbol, segment) != segment:
                engine.reset_movement_history({symbol})
            last_segments[symbol] = segment
            tick = TradeTick(symbol, sample["price"], sample["stamp"], sample["source"], sample["trade_key"],
                             is_test=bool(sample["test"]), volume=sample["volume"], open_price=sample["open_price"],
                             previous_close=sample["previous_close"], open_at=sample["open_at"],
                             previous_close_at=sample["previous_close_at"])
            for event in engine.ingest(tick, 300_000):
                fired[int(event["rule_id"])] = event["market_event_time"]
                if event["rule_id"] == "0" and "condition_index" in event:
                    row["condition_index"] = event["condition_index"]
            if len(fired) == len(versions):
                break
        row.update(triggered=0 in fired, first_at=fired.get(0))
    finally:
        engine.memory.close()
    if cache_key is not None:
        cache[cache_key] = (row.copy(), fired.copy())
        if len(cache) > 128:
            cache.popitem(last=False)
    return row, fired


def simulate(history: History, rule: RuleWrite, days: int, cancelled: threading.Event, *, cache=None):
    body = rule.model_dump()
    now = history.clock()
    observed = []
    hours, totals = Counter(), Counter()
    for window in closed_sessions(now, days):
        if cancelled.is_set():
            raise InterruptedError("Replay stopped")
        # Release the read snapshot after each closed day, allowing WAL checkpoints.
        with history.reader() as conn:
            row, fired = _day(history, conn, body, *window, cancelled, cache=cache)
        observed.append(row)
        totals.update(fired.keys())
        if 0 in fired:
            hours[datetime.fromtimestamp(fired[0] / 1000, NEW_YORK).hour] += 1
    count = sum(r["samples"] > 0 for r in observed)
    complete = sum(not r["partial"] for r in observed)
    return {"pending": False, "is_test": bool(history.scope[1]), "symbol": body["symbol"], "requested_days": days,
            "observed_days": count, "complete_days": complete, "triggered_days": totals[0],
            "partial_days": count - complete, "missing_days": days - count,
            "calendar_unknown_days": days - len(observed),
            "peak_hour_et": hours.most_common(1)[0][0] if hours else None, "days": observed,
            "alternatives": [{"change_percent": variant["change_percent"], "triggered_days": totals[idx]}
                             for idx, variant in enumerate(_variants(body)) if idx]}


class ReplayJobs:
    """One queued or running job per personal server. Do not block the Sites command loop."""
    def __init__(self, history):
        self.history = history
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stocksleep-replay")
        self.cancelled = threading.Event()
        self.lock = threading.Lock()
        self.jobs = {}
        self.served = set()
        self.daily = OrderedDict()  # Accessed only by the one replay worker.

    def submit(self, rule, days):
        with self.lock:
            self._prune()
            # Reopening a long-running mobile preview should pick up its result,
            # not start another multi-day replay. Only closed sessions are used.
            now = self.history.clock()
            day = local_day(now)
            window = bounds(day)
            fingerprint = (json.dumps(rule.model_dump(), sort_keys=True), days, day,
                           bool(window and window[1] < now))
            for job_id, (_, request, task) in self.jobs.items():
                if request == fingerprint and job_id not in self.served and (
                        not task.done() or task.exception() is None):
                    return job_id
                if not task.done():
                    raise ValueError("Simulation in progress")
            job_id = str(uuid.uuid4())
            task = self.executor.submit(simulate, self.history, rule, days, self.cancelled,
                                        cache=self.daily)
            self.jobs[job_id] = (time.monotonic(), fingerprint, task)
            return job_id

    def _prune(self):
        for key, (at, _, task) in list(self.jobs.items()):
            if task.done() and (time.monotonic() - at > 1800 or len(self.jobs) > 24):
                del self.jobs[key]
                self.served.discard(key)

    def fetch(self, job_id):
        with self.lock:
            self._prune()
            if job_id not in self.jobs:
                raise KeyError("Unknown simulation")
            task = self.jobs[job_id][-1]
            if not task.done():
                return {"pending": True, "job_id": job_id}
            # A later preview must recheck coverage and any newly admitted
            # prints. Repeated fetches of this job retain the original result.
            self.served.add(job_id)
            return task.result()

    def close(self):
        self.cancelled.set()
        self.executor.shutdown(wait=True, cancel_futures=True)
