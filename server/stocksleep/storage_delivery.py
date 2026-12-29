"""Delivery and ACK transitions. The caller supplies the transaction and timestamp."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field

from .models import ACK_RANK
from .storage_rules import NotFound


def ack(conn: sqlite3.Connection, device_id: str, event_id: str, stage: str, now: int) -> dict:
    row = conn.execute(
        "SELECT * FROM events WHERE event_id=? AND device_id=?", (event_id, device_id)
    ).fetchone()
    if row is None:
        raise NotFound("Event not found")
    prior = row["ack_stage"]
    applied = prior is None or ACK_RANK[stage] > ACK_RANK[prior]
    effective = stage if applied else prior
    conn.execute("INSERT INTO ack_history(event_id,stage,observed_at,applied) VALUES (?,?,?,?)", (
        event_id, stage, now, int(applied)
    ))
    if applied:
        conn.execute("UPDATE events SET ack_stage=? WHERE event_id=?", (stage, event_id))
        conn.execute("UPDATE outbox SET status=? WHERE event_id=?", ("acknowledged", event_id))
    if effective == "dismissed":
        # An old event's ACK has no authority over a newly armed version.
        conn.execute(
            "UPDATE rules SET enabled=0 WHERE rule_id=? AND activation_id=? AND version=?",
            (row["rule_id"], row["activation_id"], row["rule_version"]),
        )
        conn.execute(
            "UPDATE activations SET active=0 WHERE rule_id=? AND activation_id=?", (row["rule_id"], row["activation_id"])
        )
    return {"event_id": event_id, "stage": effective, "applied": applied, "recorded_at": now}


def event(conn: sqlite3.Connection, device_id: str, event_id: str) -> dict:
    row = conn.execute("SELECT * FROM events WHERE event_id=? AND device_id=?", (event_id, device_id)).fetchone()
    if row is None:
        raise NotFound("Event not found")
    return {**json.loads(row["payload"]), "ack_stage": row["ack_stage"],
            "source_retracted_at": row["source_retracted_at"], "retraction_kind": row["retraction_kind"]}


def expire(conn: sqlite3.Connection, now: int) -> None:
    conn.execute(
        "UPDATE outbox SET status='expired' WHERE status IN ('pending','accepted','sending') "
        "AND event_id IN (SELECT event_id FROM events WHERE expires_at <= ?)", (now,)
    )


def claim(conn: sqlite3.Connection, device_id: str, now: int, limit: int) -> list[dict]:
    expire(conn, now)
    # Queue each *turn* by when it became eligible. A retry goes behind work
    # already waiting, but a stream of newer events cannot keep overtaking it.
    # Give a first attempt the tie at the same millisecond.
    rows = conn.execute(
        "SELECT o.*,e.payload FROM outbox o JOIN events e ON o.event_id=e.event_id "
        "JOIN rules r ON e.rule_id=r.rule_id "
        "WHERE o.status IN ('pending','accepted') AND o.next_attempt_at<=? AND e.expires_at>? "
        "AND e.ack_stage IS NULL AND e.source_retracted_at IS NULL "
        "AND e.device_id=? "
        "AND r.deleted=0 AND r.version=e.rule_version AND r.activation_id=e.activation_id "
        "ORDER BY o.next_attempt_at, o.attempts>0, e.detected_at, o.event_id LIMIT ?", (now, now, device_id, limit)
    ).fetchall()
    claimed = []
    for row in rows:
        attempt = row["attempts"] + 1
        conn.execute(
            "UPDATE outbox SET status='sending',attempts=? WHERE event_id=?",
            (attempt, row["event_id"]),
        )
        conn.execute(
            "INSERT INTO outbox_attempts(event_id,attempt,started_at) VALUES (?,?,?)", (row["event_id"], attempt, now)
        )
        claimed.append({"event": json.loads(row["payload"]), "attempt": attempt})
    return claimed


def can_send(conn: sqlite3.Connection, device_id: str, event_id: str, now: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM outbox o JOIN events e ON o.event_id=e.event_id JOIN rules r ON e.rule_id=r.rule_id "
        "WHERE o.event_id=? AND o.status='sending' AND e.device_id=? AND e.expires_at>? AND e.ack_stage IS NULL "
        "AND e.source_retracted_at IS NULL AND r.deleted=0 AND r.version=e.rule_version AND r.activation_id=e.activation_id",
        (event_id, device_id, now),
    ).fetchone()
    return row is not None


@dataclass(frozen=True)
class SendResult:
    observed_at: int
    message_id: str | None
    error_code: str | None
    resend_ms: int
    skipped: bool
    invalid_token: str | None = field(repr=False)


def complete(conn: sqlite3.Connection, device_id: str, event_id: str, attempt: int,
             result: SendResult | None, now: int) -> None:
    """Finish only the attempt the dispatcher relinquished. None means no known outcome."""
    if result is None:
        outcome, observed, error, message = "interrupted", None, None, None
        next_attempt = now
    else:
        observed, error, message = result.observed_at, result.error_code, result.message_id
        outcome = "skipped" if result.skipped else "error" if error else "fcm_accepted"
        next_attempt = observed + result.resend_ms
    changed = conn.execute(
        "UPDATE outbox_attempts SET completed_at=?,outcome=?,error_code=?,fcm_message_id=? "
        "WHERE event_id=? AND attempt=? AND outcome IS NULL AND completed_at IS NULL",
        (observed, outcome, error, message, event_id, attempt),
    )
    if not changed.rowcount:
        # The original transaction may have committed despite an I/O error.
        # A repeated completion must not overwrite history or move a later claim.
        return
    # ACK, OFF, replacement and correction change status in their own transaction.
    # Never resurrect them. A receipt can still be evidence for a terminal row.
    conn.execute(
        "UPDATE outbox SET status=CASE WHEN (SELECT expires_at FROM events WHERE event_id=?)<=? "
        "THEN 'expired' ELSE ? END,next_attempt_at=?,last_error=? "
        "WHERE event_id=? AND attempts=? AND status='sending'",
        (event_id, now, "accepted" if message is not None else "pending", next_attempt, error, event_id, attempt),
    )
    if result is None or result.skipped:
        return
    if result.invalid_token is not None:
        conn.execute(
            "UPDATE devices SET token_invalid=1 WHERE device_id=? AND fcm_token=?",
            (device_id, result.invalid_token),
        )
    if message is not None:
        conn.execute(
            "UPDATE outbox SET fcm_accepted_at=? WHERE event_id=? "
            "AND (fcm_accepted_at IS NULL OR fcm_accepted_at>?)", (observed, event_id, observed)
        )
    conn.execute(
        "INSERT INTO delivery_state(device_id,last_attempt_at,last_accepted_at,last_error,last_error_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(device_id) DO UPDATE SET last_attempt_at=excluded.last_attempt_at,"
        "last_accepted_at=COALESCE(excluded.last_accepted_at,delivery_state.last_accepted_at),"
        "last_error=excluded.last_error,last_error_at=excluded.last_error_at",
        (device_id, observed, observed if message is not None else None, error, observed if error else None),
    )
