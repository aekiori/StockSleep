"""Isolated ASGI requests and SDK message construction. No external sender."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from firebase_admin import messaging
from pydantic import ValidationError

from stocksleep.app import create_app
from stocksleep.config import Settings
from stocksleep.models import RuleWrite, fcm_data
from stocksleep.sender import FirebaseSender, OutboxDispatcher

from conftest import RecordingSender, rule, tick


BODY = dict(symbol="AAPL", currency="USD", direction="fall", change_percent="2.50", window_minutes=5,
            version=1, activation_id="fall-1", enabled=True, deleted=False)
TOKEN = "isolated-authentication-fixture-32-characters"
HEADERS = {"Authorization": "Bearer " + TOKEN}


@pytest.fixture
def client(tmp_path, clock):
    settings = Settings(test_mode=True, device_id="unit", device_token=TOKEN, database=tmp_path / "movement.db")
    with TestClient(create_app(settings, clock=clock, sender=RecordingSender(), start_workers=False)) as value:
        yield value


@pytest.mark.parametrize("window", [None, "5", True, 1.0, 0, -1, 391])
def test_window_is_required_strict_integer(window):
    with pytest.raises(ValidationError):
        RuleWrite(**{**BODY, "window_minutes": window})


@pytest.mark.parametrize("pct", [
    None, 1, True, 1.2, "", "0", "0.000", "01", "-1", ".5", "5.", "+1", " 1", "2\n", "1e-5",
    "NaN", "Infinity", "0.0000000000001", "1000000000000", "９.０",
])
def test_invalid_percent(pct):
    with pytest.raises(ValidationError):
        RuleWrite(**{**BODY, "direction": "rise", "change_percent": pct})


@pytest.mark.parametrize("direction,window,pct", [
    ("rise", 390, "999999999999.999999999999"), ("rise", 1, "100"),
    ("fall", 390, "99.999999999999"), ("fall", 1, "0.000000000001"),
])
def test_http_valid_edges_roundtrip_without_extra_keys(client, direction, window, pct):
    body = {**BODY, "direction": direction, "window_minutes": window, "change_percent": pct}
    assert RuleWrite(**body).model_dump() == body
    response = client.put("/v1/rules/movement", json=body, headers=HEADERS)
    assert response.status_code == 200
    result = response.json()
    assert result["monitoring"] is False and result["instrument_validated"] is False
    assert set(result["rule"]) == set(body) | {"rule_id", "registered_at", "triggered", "triggered_event_id"}
    assert result["rule"].items() >= body.items()
    rows = client.get("/v1/rules", headers=HEADERS).json()
    assert rows == [{**result["rule"], "monitoring": False}]


def test_http_rejects_mixed_missing_null_and_out_of_range_conditions(client):
    fixed = rule().model_dump()
    assert "window_minutes" not in fixed and "change_percent" not in fixed
    for bad in (
        {**BODY, "change_percent": "100"}, {**BODY, "change_percent": "100.000000000001"},
        {**BODY, "target_price": None}, {**BODY, "target_price": "9"}, {**BODY, "direction": "gte"},
        {**BODY, "reference_price": "87"}, {**BODY, "direction": "unknown"},
        {**fixed, "change_percent": "1"}, {**fixed, "window_minutes": None},
        {**fixed, "target_price": None}, {**fixed, "target_price": 100},
        {k: v for k, v in fixed.items() if k != "target_price"},
        {k: v for k, v in BODY.items() if k != "window_minutes"},
        {k: v for k, v in BODY.items() if k != "change_percent"},
    ):
        response = client.put("/v1/rules/invalid", json=bad, headers=HEADERS)
        assert response.status_code == 422, bad
    assert client.get("/v1/rules", headers=HEADERS).json() == []


def test_http_exact_fall_test_quote_stale_dedup_retry_and_ack(client, clock):
    path = "/v1/rules/movement"
    assert client.put(path, json=BODY).status_code == 401
    assert client.put(path, json=BODY, headers=HEADERS).status_code == 200
    direct = client.post("/v1/test/trigger", json={"rule_id": "movement"}, headers=HEADERS)
    assert direct.status_code == 409 and "/v1/test/quote" in direct.json()["detail"]

    def quote(key, price, at=None):
        return client.post("/v1/test/quote", headers=HEADERS, json={
            "symbol": "AAPL", "trade_id": key, "price": price,
            "market_event_time": clock() if at is None else at,
        })

    registered = clock()
    clock.advance(70_000)
    for invalid in (registered, clock() + 1):
        assert quote("bad", "1000", invalid).status_code == 422
    assert quote("ref", "10.00", clock() - 60_000).json()["events"] == []
    assert quote("ref", "1").json()["events"] == []
    assert quote("under", "9.7500000000000000000000000000001").json()["events"] == []
    event, = quote("hit", "9.75").json()["events"]
    assert set(event) == {"event_id", "rule_id", "rule_version", "activation_id", "symbol", "currency",
                          "direction", "change_percent", "window_minutes", "reference_price",
                          "reference_market_event_time", "trigger_price", "market_event_time", "detected_at",
                          "expires_at", "is_test"}
    assert event["is_test"] and event["expires_at"] - event["detected_at"] == 60_000
    assert event["reference_price"] == "10.00" and event["trigger_price"] == "9.75"
    assert event["reference_market_event_time"] == clock() - 60_000
    assert event["market_event_time"] == event["detected_at"] == clock()
    assert event["change_percent"] == "2.50" and event["window_minutes"] == 5
    assert fcm_data(event) == {key: ("true" if key == "is_test" else str(value)) for key, value in event.items()}
    assert quote("repeat", "1").json()["events"] == []
    retried = client.put(path, json=BODY, headers=HEADERS).json()["rule"]
    assert retried["triggered_event_id"] == event["event_id"] and not retried["enabled"]
    assert client.put(path, json={**BODY, "change_percent": "3"}, headers=HEADERS).status_code == 409
    assert client.post(f"/v1/events/{event['event_id']}/ack", json={"stage": "dismissed"},
                       headers=HEADERS).json()["stage"] == "dismissed"
    assert client.app.state.store.outbox_summary()["counts"] == {"acknowledged": 1}


def test_live_shaped_movement_uses_sdk_data_only_and_remaining_ttl(store, clock, monkeypatch):
    # Synthetic, pre-admitted trades. Exercise actual queued Admin message
    # construction, replacing the network call before dispatch.
    store.write_rule("live-shape", RuleWrite(**BODY))
    store.register_device("fixture-token")
    ttl = Settings().max_event_age_seconds * 1000
    assert store.ingest(tick(clock, "80", "a", source="fixture:live"), ttl) == []
    clock.advance()
    event, = store.ingest(tick(clock, "78", "b", source="fixture:live"), ttl)
    assert event["is_test"] is False and event["expires_at"] - event["detected_at"] == 300_000
    captured = []

    def capture(message, *, app):
        captured.append(message)
        return "fixture-message"

    monkeypatch.setattr(messaging, "send", capture)
    sender = FirebaseSender.__new__(FirebaseSender)
    sender._app, sender.ready = object(), True
    clock.advance(61_001)
    assert asyncio.run(OutboxDispatcher(store, sender).dispatch_once()) == 1
    message, = captured
    assert message.data == {k: "false" if k == "is_test" else str(v) for k, v in event.items()}
    assert "target_price" not in message.data and message.data["reference_price"] == "80"
    assert message.android.ttl == timedelta(seconds=238)
    assert message.notification is None and message.android.notification is None
    assert message.android.priority == "high" and message.android.collapse_key is None
    assert message.android.restricted_package_name == "com.stocksleep.app"
    clock.advance(238_999)
    assert asyncio.run(OutboxDispatcher(store, sender).dispatch_once()) == 0
    assert len(captured) == 1 and store.outbox_summary()["counts"] == {"expired": 1}
