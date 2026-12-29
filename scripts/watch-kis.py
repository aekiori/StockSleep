"""Read real KIS US trades into a throwaway, device-free StockSleep store.

Only the diagnostic rules below are armed. They exercise the actual price and
movement engine. No Firebase, relay, paired device, operational DB or simulation
is involved. Plaintext WS exposes the subscription key and lacks price integrity.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

SCRIPTS = Path(__file__).resolve().parent
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS.parent / "server")]

from kis_credentials import CredentialError, read_keys
from stocksleep.kis_catalog import session_status
from stocksleep.kis_observer import observation
from stocksleep.models import RuleWrite, SYMBOL_PATTERN, utc_ms
from stocksleep.provider import ProviderError


def report(stage, **fields):
    print(json.dumps(dict(at_utc=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                          stage=stage, **fields)), flush=True)


def safe_code(error):
    if error is None:
        return None
    return error if re.fullmatch(r"[a-zA-Z0-9_]{1,64}", error) else "unknown_error"


def add_rules(store, symbol):
    # The target is intentionally easy for most US stocks. The opposite
    # condition keeps the subscription active after individual rules fire.
    for direction in ("gte", "lte", "rise", "fall"):
        condition = (dict(target_price="0.01") if direction in ("lte", "gte")
                     else dict(window_minutes=1, change_percent="0.001"))
        store.write_rule(direction, RuleWrite(symbol=symbol, direction=direction, version=1,
                                              activation_id=direction, enabled=True, **condition))


def measurement(feed, symbol):
    # Only record aggregate timings and the inputs to individual triggers.
    # Never dump a full provider frame, control response, key or HTTP exception.
    with closing(sqlite3.connect(feed.store.database.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT observed_at - market_time_ns / 1000000 FROM observed_trades "
                          "WHERE source='kis:HDFSCNT0' AND symbol=? ORDER BY 1", (symbol,)).fetchall()
        attempts = db.execute("SELECT count(*) FROM outbox_attempts").fetchone()[0]
        devices = db.execute("SELECT count(*) FROM devices").fetchone()[0]
    events = []
    for rule in feed.store.rules():
        if rule["triggered"]:
            record = feed.store.event(rule["triggered_event_id"])
            events.append({name: record[name] for name in (
                "direction", "target_price", "change_percent", "window_minutes",
                "reference_price", "reference_market_event_time", "trigger_price",
                "market_event_time", "detected_at", "expires_at") if name in record})
    age = [row[0] for row in rows]
    stats = ({"min": age[0], "p50": age[(len(age)-1)//2],
              "p95": age[(95*len(age)-1)//100], "max": age[-1]} if age else None)
    return dict(accepted=len(rows), event_to_store_ms=stats, triggers=events,
                outbox=feed.store.outbox_summary()["counts"], devices=devices, send_attempts=attempts,
                gaps=feed.gap_count, rejections={safe_code(k): v for k, v in feed.rejections.items()})


async def run(feed, symbol, seconds, *, exercise_reconnect=False):
    await feed.catalog.validate_instrument(symbol)
    add_rules(feed.store, symbol)
    report("ready", symbol=symbol, session=session_status(utc_ms()), seconds=seconds,
           max_trade_age_seconds=feed.settings.max_trade_age_seconds,
           transport="plaintext_ws", destination="isolated_sqlite_only",
           exercise_reconnect=exercise_reconnect)
    # Only this disposable instance may be interrupted. Capture its actual
    # socket, leaving approval, subscriptions, parsing and backoff unchanged.
    current_socket = None
    if exercise_reconnect:
        original_stream = feed._stream

        async def observed_stream(ws, approval):
            nonlocal current_socket
            current_socket = ws
            try:
                return await original_stream(ws, approval)
            finally:
                current_socket = None

        feed._stream = observed_stream
    interrupted_socket = None
    interrupted_at = recovered_ms = None
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    task = asyncio.create_task(feed.run())
    subscribed = False
    last_state, latest, next_output = None, None, 0
    errors = []
    try:
        while True:
            now = loop.time()
            state = (feed.state, safe_code(feed.last_error), symbol in feed.subscribed)
            if state != last_state:
                report("feed", state=state[0], reason=state[1], subscribed=state[2])
                subscribed |= state[2]
                # last_error survives "connecting" until the next ACK.
                # Count a failed connection only once, at disconnection.
                if state[0] == "disconnected" and state[1]:
                    errors.append(state[1])
                last_state = state
            if task.done():
                await task
                break
            if now >= end or (len(errors) >= 2 and not subscribed):
                break
            if exercise_reconnect and current_socket is not None and feed.ready_for(symbol):
                if interrupted_at is None and now >= end - seconds * 0.75:
                    interrupted_at = loop.time()
                    interrupted_socket = current_socket
                    report("local_disconnect", symbol=symbol, before=measurement(feed, symbol)["accepted"])
                    await interrupted_socket.close()
                    continue
                if interrupted_at is not None and recovered_ms is None and current_socket is not interrupted_socket:
                    recovered_ms = round((loop.time() - interrupted_at) * 1000)
                    report("fresh_trade_after_reconnect", elapsed_ms=recovered_ms)
            if symbol in feed.observed and now >= next_output:
                trade, received = feed.observed[symbol]
                if trade.tick.trade_key != latest:
                    report("trade", symbol=symbol, price=trade.tick.price,
                           market_ms=trade.tick.market_time_ms, observed_ms=received)
                    latest = trade.tick.trade_key
                    next_output = now + 5
            await asyncio.sleep(min(0.1, end - now))
        summary = measurement(feed, symbol)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if exercise_reconnect:
            del feed._stream
    report("summary", symbol=symbol, subscribed=subscribed, errors=errors,
           disconnected=not feed.connected, reconnect_to_fresh_ms=recovered_ms, **summary)
    return 0 if (subscribed and summary["accepted"] and not feed.connected and
                 (not exercise_reconnect or recovered_ms is not None) and
                 summary["devices"] == summary["send_attempts"] == 0) else 1


async def watch(args):
    key, secret = read_keys()
    with tempfile.TemporaryDirectory(prefix="stocksleep-observe-") as temp:
        async with observation(Path(temp).resolve(), key, secret,
                               allow_unencrypted_ws=args.allow_unencrypted_ws,
                               max_trade_age_seconds=args.max_trade_age_seconds) as feed:
            return await run(feed, args.symbol, args.seconds, exercise_reconnect=args.exercise_reconnect)


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--symbol", default="AAPL", type=str.upper)
    parser.add_argument("--seconds", type=int, default=30)
    parser.add_argument("--max-trade-age-seconds", type=int, default=5)
    parser.add_argument("--exercise-reconnect", action="store_true",
                        help="Close this observation socket once, then check for a fresh trade on a new socket")
    parser.add_argument("--allow-unencrypted-ws", action="store_true", required=True,
                        help="Allow the separate approval key and symbol to travel in clear text")
    args = parser.parse_args(argv)
    if not SYMBOL_PATTERN.fullmatch(args.symbol) or not (1 <= args.seconds <= 3600 and
                                                         1 <= args.max_trade_age_seconds <= 300):
        parser.error("Use one US ticker, 1-3600 seconds and a trade age of 1-300 seconds.")
    try:
        return asyncio.run(watch(args))
    except CredentialError:
        report("failed", reason="saved_credentials_unavailable")
    except ProviderError as error:
        report("failed", reason=safe_code(str(error)))
    except Exception as error:
        report("failed", reason=type(error).__name__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
