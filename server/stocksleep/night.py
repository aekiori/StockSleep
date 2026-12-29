"""Night session lifecycle, feed integration and background maintenance."""
from __future__ import annotations

import asyncio
import json
import logging
import os

from .filings import Filings
from .kis import KisFeed
from .night_api import NightRequest, handle_request
from .night_archive import compact_once, cutoff
from .night_history import History, PULSE_MS
from .night_replay import ReplayJobs
from .night_report import report
from .store import NotFound
from .watchdog import Watchdog


class NightService:
    def __init__(self, runtime):
        self.runtime = runtime
        self.history = History(runtime.store, runtime.settings.test_mode)
        self.jobs = ReplayJobs(self.history)
        self.filings = Filings(os.environ.get("STOCKSLEEP_SEC_CONTACT", "") if runtime.settings.live_enabled else "")
        self.feed = runtime.feed if isinstance(runtime.feed, KisFeed) else None
        self.watchdog = Watchdog(self)
        self.journal_error = False
        self.archive_error = False
        # run-pc-server owns the real Windows idle-sleep request, for the entire
        # manual LIVE process. Do not advertise an injected flag in test mode.
        self.keep_awake = os.name == "nt" and os.environ.get("STOCKSLEEP_LAUNCHER_AWAKE") == "1"
        if self.feed:
            self.feed.on_gap = self.history.gap
            self.feed.on_recovered = self.history.recovered
            self.feed.extra_symbols = self.history.extra_symbols
            self.feed.record_only = self.record_only
            self.history.subscription_time = self.feed.subscribed_at.get

    def record_only(self):
        return self.runtime.store.record_only(allow_empty=bool(self.history.extra_symbols()))

    def _status(self, conn, session_id):
        h = self.history
        now = h.clock()
        session = h.latest(conn, session_id)
        if session_id and session is None:
            raise NotFound("Unknown night")
        ended = session["ended"] if session else None
        if session and ended is None and now >= session["deadline"]:
            ended = session["deadline"]
        status = ("test" if h.scope[1] else "active" if self.keep_awake
                  else "inactive" if os.name == "nt" else "unsupported")
        return {"checked_at": now, "is_test": bool(h.scope[1]), "sleep_status": status,
                "sleep_prevented": status == "active", "active": bool(session and ended is None),
                "session_id": session["id"] if session else None, "started_at": session["started"] if session else None,
                "ends_at": session["deadline"] if session else None, "ended_at": ended,
                "archive_error": self.archive_error,
                "journal_error": self.journal_error or bool(self.feed and self.feed.journal_errors)}

    def handle(self, request: NightRequest):
        return handle_request(self, request)

    async def observe(self):
        while True:
            try:
                confirmed = {}
                if self.feed and self.feed.transport_ready() and (
                    self.runtime.delivery_can_attempt() or self.record_only()
                ):
                    confirmed = {s: at for s, at in self.feed.subscribed_at.items() if self.feed._confirmed(s)}
                self.history.pulse(confirmed)
                self.journal_error = False
            except Exception as exc:
                self.journal_error = True
                logging.getLogger("stocksleep").error("Night coverage interrupted: %s", type(exc).__name__)
            await asyncio.sleep(PULSE_MS / 1000)

    def maintain_once(self):
        """Write at most one closed-session rollup or compact one block per invocation."""
        h = self.history
        limit = cutoff(h.clock())
        if limit is None:
            return False
        with h.reader() as conn:
            row = conn.execute(
                "SELECT id FROM night_sessions s WHERE device=? AND test=? AND ended<? AND NOT EXISTS "
                "(SELECT 1 FROM night_summaries m WHERE m.session_id=s.id) ORDER BY ended LIMIT 1",
                (*h.scope, limit)).fetchone()
            if row:
                status = self._status(conn, row["id"])
                summary = report(h, conn, status)
        if row:
            # Preserve the historical view. Interactive reports still merge
            # current acknowledgements and include evidence of later corrections.
            body = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
            with h.store._transaction() as conn:
                conn.execute("INSERT OR IGNORE INTO night_summaries VALUES(?,?,?)",
                             (row["id"], status["checked_at"], body))
            return True
        return compact_once(h) > 0

    async def maintain_history(self):
        """Never block the socket on compression. Drain in-flight work before releasing the DB lock."""
        delay = 10
        while True:
            await asyncio.sleep(delay)
            operation = asyncio.create_task(asyncio.to_thread(self.maintain_once))
            try:
                worked = await asyncio.shield(operation)
                self.archive_error = False
                delay = 0.5 if worked else 300
            except asyncio.CancelledError:
                await asyncio.gather(operation, return_exceptions=True)
                raise
            except Exception as exc:
                self.archive_error = True
                delay = 300
                logging.getLogger("stocksleep").error("History retention interrupted: %s", type(exc).__name__)

    def close(self):
        self.jobs.close()
        self.runtime.store.on_rule = self.runtime.store.on_trade = None
