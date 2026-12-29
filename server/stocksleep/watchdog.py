"""Short-lived, opt-in KIS confirmations. Only the phone can decide to wake the user."""
from __future__ import annotations

import asyncio
import hashlib
import logging

from .night_calendar import sessions
from .storage_rules import all_rules


def rule_key(rule: dict) -> str:
    # Identifiers cannot contain '/'. Both endpoints fingerprint the exact local
    # activation so one healthy subscription cannot renew another rule.
    identity = f"{rule['rule_id']}/{rule['version']}/{rule['activation_id']}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


def window(rule, start, end):
    opts = rule.get("options") or {}
    if (not rule["enabled"] or rule["deleted"] or rule["triggered"] or opts.get("action")
            or max(start, opts.get("start_at", 0)) >= min(end, opts.get("end_at", end))):
        return False
    return True


def confirmed(rule, symbols):
    opts = rule.get("options") or {}
    for symbol in (rule["symbol"], opts.get("peer_symbol")):
        if not symbol:
            continue
        state = symbols.get(symbol, {})
        # A quiet stock with a verified subscription is distinct from a
        # disconnected feed or an explicitly observed, still-open gap.
        if (not state.get("subscribed") or state.get("gap_since") is not None or
                state.get("state") not in ("fresh", "no_recent_eligible_trade")):
            return False
    return (opts.get("anchor") != "open_gap"
            or symbols[rule["symbol"]].get("open_gap_state") == "daily_verified")


class Watchdog:
    def __init__(self, service):
        self.service = service
        self.history = service.history
        self.wake = asyncio.Event()
        with self.history.store._connection() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS night_watchdogs(
                session_id TEXT PRIMARY KEY REFERENCES night_sessions(id) ON DELETE CASCADE,
                watch_id TEXT NOT NULL, starts_at INTEGER NOT NULL, ends_at INTEGER NOT NULL)""")

    def configure(self, cmd):
        runtime = self.service.runtime
        h = self.history
        if cmd.enabled and (not self.service.feed or h.scope[1] or not runtime.delivery_can_attempt()):
            raise ValueError("Live delivery unavailable")
        with h.store._transaction() as conn:
            if not cmd.enabled:
                conn.execute("DELETE FROM night_watchdogs WHERE session_id=? AND watch_id=? "
                             "AND session_id IN (SELECT id FROM night_sessions WHERE device=? AND test=?)",
                             (cmd.session_id, cmd.watch_id, *h.scope))
                return {"enabled": False, "session_id": cmd.session_id, "watch_id": cmd.watch_id}
            now = h.clock()
            session = h.latest(conn, cmd.session_id)
            if (not session or session["ended"] is not None or not session["started"] <= now < session["deadline"]):
                raise ValueError("A live night and configured delivery are required")
            interval = next(sessions(now, session["deadline"]), None)
            if not interval or not any(window(r, *interval) for r in all_rules(conn, h.scope[0])):
                raise ValueError("No regular-session ring window")
            conn.execute("INSERT OR REPLACE INTO night_watchdogs VALUES(?,?,?,?)",
                         (cmd.session_id, cmd.watch_id, *interval))
        self.wake.set()
        return {"enabled": True, "session_id": cmd.session_id, "watch_id": cmd.watch_id,
                "checked_at": now, "starts_at": interval[0], "ends_at": interval[1]}

    async def send_once(self):
        h = self.history
        runtime = self.service.runtime
        now = h.clock()
        with h.reader() as conn:
            row = conn.execute(
                "SELECT w.* FROM night_watchdogs w JOIN night_sessions s ON s.id=w.session_id "
                "WHERE s.device=? AND s.test=0 AND s.ended IS NULL AND s.deadline>? "
                "AND w.starts_at<=? AND w.ends_at>?", (h.scope[0], now, now, now)).fetchone()
        if (row is None or h.scope[1] or not self.service.feed or not runtime.delivery_ready()
                or self.service.journal_error):
            return
        status = self.service.feed.status()
        if not status["transport_ready"] or status["session"] != "regular_open":
            return
        token = h.store.device_token()
        if not token:
            return
        # Fired activations no longer qualify, even if their outbox entry is
        # still pending, stuck in sending or expired without reaching the phone.
        keys = [rule_key(r) for r in h.store.rules()
                if window(r, now, now + 1) and confirmed(r, status["symbols"])]
        # Leave ample space for FCM's data and envelope. Multipart proofs are
        # independent, never collapse chunks of the same observation together.
        for offset in range(0, len(keys), 90):
            if h.clock() >= min(now + 75_000, row["ends_at"]):
                break
            data = {"kind": "watchdog", "session_id": row["session_id"], "watch_id": row["watch_id"],
                    "checked_at": str(now), "valid_until": str(min(now + 75_000, row["ends_at"])),
                    "rules": ",".join(keys[offset:offset + 90])}
            if len(keys) > 90:
                data["multipart"] = "1"
            await runtime.sender.send_watchdog(data, token)

    async def run(self):
        while True:
            self.wake.clear()
            try:
                await self.send_once()
            except Exception as exc:
                # No retry queue and no interference with price delivery.
                logging.getLogger("stocksleep").warning("Night confirmation failed: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=60)
            except TimeoutError:
                pass
