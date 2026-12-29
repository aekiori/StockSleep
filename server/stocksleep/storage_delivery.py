"""Delivery and ACK transitions. The caller supplies the transaction and timestamp."""
from __future__ import annotations

import json
import sqlite3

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
    rows = conn.execute(
        "SELECT o.*,e.payload FROM outbox o JOIN events e ON o.event_id=e.event_id "
        "JOIN rules r ON e.rule_id=r.rule_id "
        "WHERE o.status IN ('pending','accepted') AND o.next_attempt_at<=? AND e.expires_at>? "
        "AND e.ack_stage IS NULL AND e.source_retracted_at IS NULL "
        "AND e.device_id=? "
        "AND r.deleted=0 AND r.version=e.rule_version AND r.activation_id=e.activation_id "
        "ORDER BY e.detected_at,o.event_id LIMIT ?", (now, now, device_id, limit)
    ).fetchall()
    claimed = []
    for row in rows:
        attempt = row["attempts"] + 1
        conn.execute(
            "UPDATE outbox SET status='sending',attempts=?,next_attempt_at=? WHERE event_id=?",
            (attempt, now + 30_000, row["event_id"]),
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


def complete(conn: sqlite3.Connection, device_id: str, event_id: str, attempt: int, now: int, *,
             message_id: str | None, error_code: str | None, resend_ms: int, skipped: bool) -> None:
    outcome = "skipped" if skipped else "error" if error_code else "fcm_accepted"
    conn.execute(
        "UPDATE outbox_attempts SET completed_at=?,outcome=?,error_code=?,fcm_message_id=? WHERE event_id=? AND attempt=?",
        (now, outcome, error_code, message_id, event_id, attempt),
    )
    # A concurrent OFF/ACK/correction cannot be undone by a send receipt.
    if skipped:
        conn.execute(
            "UPDATE outbox SET status='expired' WHERE event_id=? AND status='sending' AND "
            "event_id IN (SELECT event_id FROM events WHERE expires_at<=?)", (event_id, now)
        )
        return
    conn.execute(
        "INSERT INTO delivery_state(device_id,last_attempt_at,last_accepted_at,last_error,last_error_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(device_id) DO UPDATE SET last_attempt_at=excluded.last_attempt_at,"
        "last_accepted_at=COALESCE(excluded.last_accepted_at,delivery_state.last_accepted_at),"
        "last_error=excluded.last_error,last_error_at=excluded.last_error_at",
        (device_id, now, now if message_id is not None else None, error_code, now if error_code else None),
    )
    conn.execute(
        "UPDATE outbox SET status=?,next_attempt_at=?,last_error=?,"
        "fcm_accepted_at=CASE WHEN ? IS NOT NULL THEN ? ELSE fcm_accepted_at END "
        "WHERE event_id=? AND status='sending'",
        ("pending" if error_code else "accepted", now + resend_ms, error_code, message_id, now, event_id),
    )
