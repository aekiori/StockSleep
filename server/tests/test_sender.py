from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from firebase_admin import messaging

from stocksleep.sender import FirebaseSender, SendError

from conftest import rule, tick


def test_real_admin_message_is_high_priority_data_only_explicit_ttl_and_no_collapse_key(store, clock, monkeypatch):
    store.write_rule("a", rule())
    event = store.ingest(tick(clock, "99"), 120_000)[0]
    captured = []

    def capture(message, *, app):
        captured.append(message)
        return "projects/unit/messages/unit-message"

    monkeypatch.setattr(messaging, "send", capture)
    sender = FirebaseSender.__new__(FirebaseSender)
    sender._app = object()
    clock.advance(1234)
    message_id = asyncio.run(sender.send(event, "fixture-registration-token", clock()))
    assert message_id == "projects/unit/messages/unit-message"
    message = captured[0]
    assert message.notification is None and message.android.notification is None
    assert message.android.priority == "high"
    assert message.android.collapse_key is None
    assert message.android.ttl == timedelta(seconds=118)
    assert message.android.restricted_package_name == "com.stocksleep.app"
    assert message.data["expires_at"] == str(event["expires_at"])
    assert message.data["is_test"] == "true"
    assert all(isinstance(value, str) for value in message.data.values())
    assert "fixture-registration-token" not in message.data.values()


def test_expired_event_never_calls_firebase(store, clock, monkeypatch):
    store.write_rule("a", rule())
    event = store.ingest(tick(clock, "99"), 60_000)[0]
    monkeypatch.setattr(messaging, "send", lambda *args, **kwargs: pytest.fail("Expired event was sent"))
    sender = FirebaseSender.__new__(FirebaseSender)
    sender._app = object()
    clock.advance(60_000)
    with pytest.raises(SendError, match="expired_before_send"):
        asyncio.run(sender.send(event, "fixture-token", clock()))


@pytest.mark.parametrize("multipart, collapse_key", [(False, "stocksleep-watchdog"), (True, None)])
def test_watchdog_is_normal_priority_data_only_and_does_not_collapse_distinct_parts(
        monkeypatch, multipart, collapse_key):
    captured = []

    def capture(message, *, app):
        captured.append(message)
        return "fixture-watchdog"

    monkeypatch.setattr(messaging, "send", capture)
    sender = FirebaseSender.__new__(FirebaseSender)
    sender._app = object()
    payload = {"session_id": "fixture", **({"multipart": "1"} if multipart else {})}
    assert asyncio.run(sender.send_watchdog(payload, "fixture-token")) == "fixture-watchdog"
    message, = captured
    assert message.data == payload and message.token == "fixture-token"
    assert message.notification is None and message.android.notification is None
    assert message.android.priority == "normal" and message.android.ttl == timedelta(seconds=75)
    assert message.android.collapse_key == collapse_key
    assert message.android.restricted_package_name == "com.stocksleep.app"


def test_firebase_error_body_is_sanitized(store, clock, monkeypatch):
    store.write_rule("a", rule())
    event = store.ingest(tick(clock, "99"), 60_000)[0]

    def fail(*args, **kwargs):
        raise ValueError("sensitive credential and token contents")

    monkeypatch.setattr(messaging, "send", fail)
    sender = FirebaseSender.__new__(FirebaseSender)
    sender._app = object()
    with pytest.raises(SendError) as raised:
        asyncio.run(sender.send(event, "fixture-token", clock()))
    assert str(raised.value) == "fcm_ValueError"
