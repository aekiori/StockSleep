from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from firebase_admin import messaging

from stocksleep.config import LIVE_EVENT_AGE_SECONDS, Settings
from stocksleep.sender import FirebaseSender, OutboxDispatcher, SendError
from stocksleep.store import Store

from conftest import rule, tick


@pytest.mark.parametrize("environment_value", [None, "", "300"])
def test_personal_delivery_policy_is_300_in_normal_settings_and_environment(monkeypatch, environment_value):
    assert Settings().max_event_age_seconds == LIVE_EVENT_AGE_SECONDS == 300
    if environment_value is None:
        monkeypatch.delenv("STOCKSLEEP_MAX_EVENT_AGE_SECONDS", raising=False)
    else:
        monkeypatch.setenv("STOCKSLEEP_MAX_EVENT_AGE_SECONDS", environment_value)
    assert Settings.from_env().max_event_age_seconds == 300


@pytest.mark.parametrize("override", [60, 301, None])
def test_live_mode_rejects_a_different_personal_delivery_policy(override):
    settings = Settings(device_id="fixture-device", device_token="fixture-personal-token-at-least-32-characters",
                        live_enabled=True, max_event_age_seconds=override)
    with pytest.raises(ValueError, match="MAX_EVENT_AGE_SECONDS must be 300"):
        settings.validate()


def test_delivery_allowance_does_not_supply_the_unresolved_trade_freshness():
    settings = Settings(device_id="fixture-device", device_token="fixture-personal-token-at-least-32-characters",
                        live_enabled=True)
    assert settings.max_event_age_seconds == 300 and settings.max_trade_age_seconds is None
    with pytest.raises(ValueError, match="MAX_TRADE_AGE_SECONDS"):
        settings.validate()


def live_shaped_event(store, clock):
    # Explicit local fixture of the live-source payload; no provider is called.
    store.register_device("fixture-registration-token")
    store.write_rule("personal-alert", rule())
    return store.ingest(tick(clock, "99", source="alpaca:iex"), Settings().max_event_age_seconds * 1000)[0]


def fixture_admin_sender(monkeypatch, captured):
    # Exercise actual Admin message construction with every send replaced.
    def capture(message, *, app):
        captured.append(message)
        return "projects/fixture/messages/accepted"

    monkeypatch.setattr(messaging, "send", capture)
    sender = FirebaseSender.__new__(FirebaseSender)
    sender._app = object()
    sender.ready = True
    return sender


@pytest.mark.parametrize("delay_ms,remaining_ttl_seconds", [(61_001, 238), (299_000, 1), (299_999, 0)])
def test_pending_event_survives_restart_after_one_minute_and_uses_remaining_300_second_ttl(
        store, clock, monkeypatch, delay_ms, remaining_ttl_seconds):
    event = live_shaped_event(store, clock)
    assert event["expires_at"] - event["detected_at"] == 300_000
    assert event["is_test"] is False
    clock.advance(delay_ms)
    restarted = Store(store.database, store.device_id, clock)
    restarted.initialize()
    captured = []
    sender = fixture_admin_sender(monkeypatch, captured)
    assert asyncio.run(OutboxDispatcher(restarted, sender).dispatch_once()) == 1
    assert restarted.outbox_summary()["counts"] == {"accepted": 1}
    assert len(captured) == 1
    message = captured[0]
    assert message.android.ttl == timedelta(seconds=remaining_ttl_seconds)
    assert message.android.priority == "high" and message.notification is None
    assert message.data["event_id"] == event["event_id"]
    assert message.data["detected_at"] == str(event["detected_at"])
    assert message.data["expires_at"] == str(event["expires_at"])
    assert message.data["is_test"] == "false"
    assert restarted.get_rule("personal-alert")["enabled"] is False


@pytest.mark.parametrize("delay_ms", [300_000, 300_001])
def test_exact_five_minute_expiry_blocks_new_sends_without_rearming_or_erasing_history(
        store, clock, monkeypatch, delay_ms):
    event = live_shaped_event(store, clock)
    clock.advance(delay_ms)
    captured = []
    sender = fixture_admin_sender(monkeypatch, captured)
    assert asyncio.run(OutboxDispatcher(store, sender).dispatch_once()) == 0
    assert captured == [] and store.outbox_summary()["counts"] == {"expired": 1}
    assert store.claim_delivery() == [] and store.can_send(event["event_id"]) is False
    assert store.event(event["event_id"])["event_id"] == event["event_id"]
    assert store.get_rule("personal-alert")["enabled"] is False
    with pytest.raises(SendError, match="expired_before_send"):
        asyncio.run(sender.send(event, "fixture-registration-token", clock()))
    assert captured == []
