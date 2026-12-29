"""Read-only summaries of subscribed prints. Missing prices never imply a non-hit."""
from __future__ import annotations

from collections import deque
from decimal import Decimal
import json

from .conditions import OPEN_FRESH_NS
from .night_archive import restore_window
from .night_history import MINUTE, History, decimal_text, dependencies, sessions, signed_move, union_ms
from .store import NotFound


def _extrema(ticks, body: dict, start: int, end: int):
    direction = body["direction"]
    anchor = body.get("options", {}).get("anchor")
    upward = direction == "rise"
    window = body.get("window_minutes", 0) * MINUTE * 1_000_000
    count = 0
    low = high = best = None
    segment = None
    queue = deque()
    for row in ticks:
        stamp = row["stamp"]
        ms = stamp // 1_000_000
        if ms > end:
            break
        current = row["segment"], stamp // 86_400_000_000_000
        if segment != current:
            queue.clear()
            segment = current
        price = Decimal(row["price"])
        if ms >= start:
            count += 1
            low = price if low is None else min(low, price)
            high = price if high is None else max(high, price)
        if direction not in ("rise", "fall"):
            continue
        if anchor == "open_gap":
            if (count != 1 or not row["open_price"] or not row["previous_close"] or row["open_at"] is None
                    or row["open_at"] < start or not 0 <= stamp - row["open_at"] * 1_000_000 <= OPEN_FRESH_NS):
                continue
            diff = signed_move(row["open_price"], row["previous_close"])
        else:
            if window:
                while queue and queue[0][0] < stamp - window:
                    queue.popleft()
            reference = queue[0][1] if queue else None
            if anchor == "activation":
                if reference is None or (price < reference if upward else price > reference):
                    queue.clear()
                    queue.append((stamp, price))
            else:
                while queue and (queue[-1][1] >= price if upward else queue[-1][1] <= price):
                    queue.pop()
                queue.append((stamp, price))
            if reference is None:
                continue
            diff = signed_move(price, reference)
        if ms >= start:
            move = diff if upward else -diff
            best = max(best or Decimal(0), move)
    return {"low": format(low, "f") if low is not None else None, "high": format(high, "f") if high is not None else None,
            "samples": count, "max_move_percent": decimal_text(best)}


def _event(conn, row, action):
    body = json.loads(row["payload"])
    result = {k: body[k] for k in ("event_id", "rule_id", "symbol", "trigger_price", "market_event_time", "detected_at")}
    if "condition_index" in body:
        result["condition_index"] = body["condition_index"]
    stamps = dict(conn.execute("SELECT stage,min(observed_at) FROM ack_history WHERE event_id=? GROUP BY stage",
                               (row["event_id"],)))
    result.update({stage + "_at": stamps.get(stage) for stage in
                   ("received", "playback_requested", "playback_failed", "dismissed", "suppressed")})
    status = row["status"]
    if status in {"pending", "accepted", "sending"} and row["expires_at"] <= row["report_now"]:
        status = "expired"
    return {**result, "action": action, "delivery_status": status or ("recorded" if action == "record" else "unknown"),
            "fcm_accepted_at": row["fcm_accepted_at"], "retracted_at": row["source_retracted_at"]}


def _bounded(report):
    """Leave room for intermediary JSON whitespace and its completion envelope."""
    while len(json.dumps(report, ensure_ascii=False).encode("utf-8")) > 55_000:
        longest = max(("events", "rules", "gaps"), key=lambda name: len(report[name]))
        report[longest].pop()
        report["truncated"] = True
    return report


def report(history: History, conn, status: dict):
    start = status["started_at"]
    now = status["checked_at"]
    answer = {**status, "elapsed_ms": 0, "gap_count": 0, "gap_ms": 0, "truncated": False,
              "rules": [], "events": [], "gaps": []}
    if start is None:
        return answer
    end = status["ended_at"] if status["ended_at"] is not None else now
    answer["elapsed_ms"] = max(end - start, 0)
    restore_window(conn, history.scope, start - 24 * 60 * MINUTE, end)
    regular = list(sessions(start, end))
    answer["market_ms"] = union_ms(regular)
    entries = conn.execute("SELECT * FROM night_rules WHERE session_id=? ORDER BY registered DESC, rowid DESC",
                           (status["session_id"],)).fetchall()
    relevant = {}
    metrics = {}
    coverage = {}
    ranges = []
    for entry in entries:
        body = json.loads(entry["body"])
        opt = body.get("options", {})
        left = max(start, entry["registered"], opt.get("start_at", start))
        right = min(end, entry["retired"] if entry["retired"] is not None else end, opt.get("end_at", end + 1) - 1)
        for symbol in dependencies(body):
            relevant.setdefault(symbol, []).append((left, right))
        if len(answer["rules"]) >= 64:
            answer["truncated"] = True
            continue
        origin = max(entry["registered"], opt.get("start_at", entry["registered"]), left - 24 * 60 * MINUTE)
        symbol = body["symbol"]
        # Two alert levels often share the same range and reference prices.
        # Keep thresholds, actions, event identities and peer coverage separate.
        def measure(condition):
            begin = origin if opt.get("anchor") == "activation" else max(origin, left - condition.get("window_minutes", 0) * MINUTE)
            key = (symbol, begin, left, right, condition["direction"], condition.get("window_minutes"), opt.get("anchor"))
            if key not in metrics:
                metrics[key] = _extrema(history.prices(conn, symbol, begin, right), condition, left, right)
            return metrics[key]

        stats = measure(body)
        if "conditions" in body:
            stats = {**stats, "conditions": body["conditions"],
                     "max_moves": [measure(item)["max_move_percent"] for item in body["conditions"]]}
        # Older outboxes could miss an acceptance racing an ACK or retain
        # only the latest retry. Recover the earliest successful completion
        # without changing delivery state or inferring acceptance from an ACK.
        row = conn.execute(
            "SELECT e.*,o.status,COALESCE((SELECT MIN(a.completed_at) FROM outbox_attempts a "
            "WHERE a.event_id=e.event_id AND a.outcome='fcm_accepted'),o.fcm_accepted_at) AS fcm_accepted_at,"
            "? AS report_now FROM events e LEFT JOIN outbox o USING(event_id) "
            "WHERE e.device_id=? AND e.rule_id=? AND e.activation_id=? AND e.detected_at BETWEEN ? AND ?",
            (now, history.scope[0], entry["rule_id"], entry["activation"], start, end),
        ).fetchone()
        action = opt.get("action", "ring")
        if row is not None:
            event = _event(conn, row, action)
            answer["events"].append(event)
            if "condition_index" in event:
                stats = {**stats, "condition_index": event["condition_index"]}
        intervals = list(sessions(left, right)) if right >= left else []
        full = bool(not status["journal_error"] and stats["samples"] and intervals)
        for dep in dependencies(body):
            for a, b in intervals:
                if not full:
                    break
                if (dep, a, b) not in coverage:
                    coverage[dep, a, b] = history.covered(conn, dep, a, b)
                full = coverage[dep, a, b]
        if opt.get("anchor") == "open_gap" and stats["max_move_percent"] is None:
            full = False
        answer["rules"].append({
            **{k: body[k] for k in ("symbol", "direction", "target_price", "change_percent", "window_minutes", "options")
               if k in body}, **stats, "rule_id": entry["rule_id"], "activation_id": entry["activation"],
            "action": action, "triggered": row is not None, "partial": not bool(full),
            "from_at": left, "until_at": right, "retired_at": entry["retired"],
        })
    # Restrict gaps to the regular market and to periods concerning this rule.
    # A single disconnect affecting several symbols contributes time only once.
    for row in conn.execute("SELECT * FROM night_gaps WHERE device=? AND test=? AND started<=? "
                            "AND (ended IS NULL OR ended>=?) ORDER BY noticed DESC", (*history.scope, end, start)):
        stop = min(end, row["ended"]) if row["ended"] is not None else end
        intervals = [(max(a, left, row["started"]), min(b, right, stop))
                     for left, right in relevant.get(row["symbol"], ()) for a, b in regular]
        intervals = [(a, b) for a, b in intervals if a < b]
        if not intervals:
            continue
        ranges.extend(intervals)
        answer["gap_count"] += 1
        if len(answer["gaps"]) >= 100:
            answer["truncated"] = True
            continue
        answer["gaps"].append({"symbol": row["symbol"], "reason": row["reason"],
                               "started_at": min(a for a, _ in intervals), "noticed_at": row["noticed"],
                               "ended_at": max(b for _, b in intervals) if row["ended"] is not None and row["ended"] <= end else None})
    answer["gap_ms"] = union_ms(ranges)
    answer["events"].sort(key=lambda item: item["detected_at"], reverse=True)
    return _bounded(answer)


def _series(history, conn, symbol, end, before_id):
    # Read up to the triggering insertion, including same-second trades in order.
    # A later trade with an older exchange timestamp cannot change a past chart.
    rows = conn.execute(
        "SELECT stamp,price,segment,volume FROM night_ticks "
        "WHERE device=? AND test=? AND symbol=? AND stamp BETWEEN ? AND ? "
        "AND id<=? ORDER BY stamp DESC,id DESC",
        (*history.scope, symbol, (end - 10 * MINUTE - 5000) * 1_000_000, (end + 1) * 1_000_000 - 1, before_id),
    )
    points = {}
    earliest = last = segment = reference = None
    current_volume = prior_volume = 0
    valid_volume = True
    for row in rows:
        at = row["stamp"] // 1_000_000
        if segment is None:
            last, segment = (at, row["price"]), row["segment"]
        if row["segment"] != segment:
            break
        if end - at >= 5 * MINUTE and reference is None and end - at <= 5 * MINUTE + 5000:
            reference = row["price"]
        if end - at < 10 * MINUTE:
            valid_volume &= row["volume"] is not None
            if end - at < 5 * MINUTE:
                current_volume += row["volume"] or 0
            else:
                prior_volume += row["volume"] or 0
        earliest = at
        if end - at <= 10 * MINUTE:
            points.setdefault((end - at) // 5000, [at, row["price"]])
    fresh = last is not None and end - last[0] <= 5000
    complete = bool(fresh and earliest <= end - 10 * MINUTE)
    return {"symbol": symbol, "as_of": last[0] if last else None,
            "points": list(reversed(points.values())),
            "partial": not complete,
            "change_percent": decimal_text(signed_move(last[1], reference)) if fresh and reference else None,
            "volume_multiple": decimal_text(Decimal(current_volume) / Decimal(prior_volume))
            if valid_volume and complete and prior_volume else None}


def context(history: History, conn, event_id: str):
    record = conn.execute("SELECT * FROM events WHERE event_id=? AND device_id=?", (event_id, history.scope[0])).fetchone()
    if record is None:
        raise NotFound("No matching event")
    event = json.loads(record["payload"])
    if bool(event["is_test"]) != bool(history.scope[1]):
        raise NotFound("No observed event history")
    at = event["market_event_time"]
    restore_window(conn, history.scope, at - 10 * MINUTE - 5000, at,
                   seen=(event["detected_at"] - MINUTE, event["detected_at"]))
    tick = conn.execute("SELECT id FROM night_ticks WHERE device=? AND test=? AND source=? AND trade_key=? "
                        "AND seen<=? ORDER BY id DESC LIMIT 1",
                        (*history.scope, record["source"], record["trade_key"], event["detected_at"])).fetchone()
    if tick is None:
        raise NotFound("No observed event history")
    own = _series(history, conn, event["symbol"], at, tick[0])
    peers = []
    preferred = event.get("options", {}).get("peer_symbol")
    candidates = [preferred, "QQQ"]
    candidates.extend(item[0] for item in conn.execute(
        "SELECT DISTINCT symbol FROM night_ticks WHERE device=? AND test=? AND seen BETWEEN ? AND ? "
        "AND id<=? ORDER BY symbol LIMIT 12", (*history.scope, event["detected_at"] - MINUTE, event["detected_at"], tick[0])))
    for symbol in dict.fromkeys(candidates):
        if not symbol or symbol == event["symbol"] or len(peers) >= 5:
            continue
        peer = _series(history, conn, symbol, at, tick[0])
        if peer["as_of"] is not None:
            peers.append({key: peer[key] for key in ("symbol", "change_percent", "as_of")})
    return {**own, "event_id": event_id, "peers": peers, "is_test": event["is_test"]}
