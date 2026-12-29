from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from stocksleep.app import Runtime, create_app
from stocksleep.config import Settings
from stocksleep.process_lock import SingleProcessLock

from conftest import RecordingSender, rule, tick


TOKEN = "unit-test-personal-token-32-characters-minimum"
HEADERS = {"Authorization": "Bearer " + TOKEN}


def test_outbox_commit_during_scan_stays_latched_until_next_scan(store, clock):
    store.register_device("fixture-fcm")
    store.write_rule("fixed", rule())
    sender = RecordingSender()
    runtime = Runtime(Settings(outbox_poll_seconds=30), store, sender, None, clock)
    original = runtime.dispatcher.dispatch_once
    sent = asyncio.Event()

    async def scan():
        runtime.dispatcher.dispatch_once = send
        assert await original() == 0
        events = await asyncio.to_thread(store.ingest, tick(clock, "90"), 60_000)
        assert len(events) == 1
        # The callback can run before this first dispatch returns.
        await asyncio.sleep(0)
        return 0

    async def send():
        count = await original()
        sent.set()
        return count

    async def exercise():
        runtime.dispatcher.dispatch_once = scan
        task = asyncio.create_task(runtime.run_outbox())
        try:
            await asyncio.wait_for(sent.wait(), 2)
            assert len(sender.messages) == 1
            return store.on_events_committed
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    delayed_callback = asyncio.run(exercise())
    assert runtime.outbox_state == "stopped" and store.on_events_committed is None
    delayed_callback()  # A thread that copied the callback before shutdown.


@pytest.fixture
def settings(tmp_path):
    return Settings(device_id="unit-device", device_token=TOKEN, database=tmp_path / "api.sqlite3", test_mode=True)


@pytest.fixture
def client(settings, clock):
    app = create_app(settings, clock=clock, sender=RecordingSender(), start_workers=False)
    with TestClient(app) as value:
        yield value


def put(client, **changes):
    return client.put("/v1/rules/rule-1", json=rule(**changes).model_dump(), headers=HEADERS)


def test_auth_single_device_and_empty_fcm_registration(client):
    assert client.get("/v1/rules").status_code == 401
    assert client.get("/v1/rules", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.put("/v1/devices/other", json={"fcm_token": "fixture"}, headers=HEADERS).status_code == 403
    cleared = client.put("/v1/devices/unit-device", json={"fcm_token": ""}, headers=HEADERS)
    assert cleared.status_code == 200 and cleared.json()["fcm_registered"] is False
    assert put(client).status_code == 200
    response = put(client, version=2, activation="delete", enabled=False, deleted=True)
    assert response.status_code == 200 and response.json()["monitoring"] is False
    assert client.app.state.store.device_token() is None
    assert "fcm_token" not in cleared.json()
    assert TOKEN not in client.get("/health").text


def test_validation_errors_never_reflect_registration_token(client):
    secret_input = "sensitive-registration-token with-whitespace"
    response = client.put("/v1/devices/unit-device", json={"fcm_token": secret_input}, headers=HEADERS)
    assert response.status_code == 422 and secret_input not in response.text
    assert "input" not in response.json()["detail"][0]


def test_test_trigger_contract_same_version_retry_consumed_and_ack(client, clock):
    registered = put(client)
    assert registered.status_code == 200
    assert registered.json()["monitoring"] is False
    assert registered.json()["instrument_validated"] is False
    assert registered.json()["is_test"] is True
    clock.advance()
    triggered = client.post("/v1/test/trigger", json={"rule_id": "rule-1"}, headers=HEADERS)
    assert triggered.status_code == 200
    event = triggered.json()["event"]
    assert set(event) == {"event_id", "rule_id", "rule_version", "activation_id", "symbol", "currency", "target_price",
                          "trigger_price", "direction", "market_event_time", "detected_at", "expires_at", "is_test"}
    assert event["expires_at"] - event["detected_at"] == 60_000
    assert event["is_test"] is True and isinstance(event["market_event_time"], int)
    retried = put(client)
    assert retried.status_code == 200
    assert retried.json()["rule"]["enabled"] is False
    assert retried.json()["rule"]["triggered"] is True
    assert retried.json()["rule"]["triggered_event_id"] == event["event_id"]
    assert client.post("/v1/test/trigger", json={"rule_id": "rule-1"}, headers=HEADERS).status_code == 409
    for stage in ["dismissed", "received"]:
        response = client.post(f"/v1/events/{event['event_id']}/ack", json={"stage": stage}, headers=HEADERS)
        assert response.status_code == 200 and response.json()["stage"] == "dismissed"


def test_version_conflict_tombstone_and_plain_rule_list(client):
    assert put(client).status_code == 200
    assert put(client, target="101").status_code == 409
    assert put(client, version=2, activation="delete", enabled=False, deleted=True).status_code == 200
    assert put(client).status_code == 409
    assert put(client, version=3, activation="invalid-undo").status_code == 409
    rows = client.get("/v1/rules", headers=HEADERS).json()
    assert isinstance(rows, list) and len(rows) == 1
    assert rows[0]["deleted"] is True and rows[0]["monitoring"] is False


def test_authenticated_quote_route_has_exact_threshold_and_duplicate_behavior(client):
    assert put(client, target="10.01").status_code == 200
    payload = {"symbol": "AAPL", "price": "10.02", "trade_id": "first"}
    assert client.post("/v1/test/quote", json=payload).status_code == 401
    assert client.post("/v1/test/quote", json=payload, headers=HEADERS).json()["events"] == []
    payload.update(price="10.01", trade_id="second")
    first = client.post("/v1/test/quote", json=payload, headers=HEADERS).json()
    assert len(first["events"]) == 1 and first["events"][0]["is_test"] is True
    assert client.post("/v1/test/quote", json=payload, headers=HEADERS).json()["events"] == []


@pytest.mark.parametrize("direction", ["rise", "fall"])
def test_movement_trigger_requires_real_test_quote_history(client, direction):
    body = {"symbol": "AAPL", "direction": direction, "change_percent": "3", "window_minutes": 5,
            "version": 1, "activation_id": "move", "enabled": True}
    assert client.put("/v1/rules/move", json=body, headers=HEADERS).status_code == 200
    result = client.post("/v1/test/trigger", json={"rule_id": "move"}, headers=HEADERS)
    assert result.status_code == 409 and "/v1/test/quote" in result.json()["detail"]
    assert client.app.state.store.get_rule("move")["enabled"]
    assert client.app.state.store.outbox_summary()["counts"] == {}


def test_numeric_prices_future_and_stale_test_quotes_rejected(client, clock):
    payload = rule().model_dump()
    payload["target_price"] = 100.01
    assert client.put("/v1/rules/numeric", json=payload, headers=HEADERS).status_code == 422
    for market_at in [clock() + 1, clock() - 60_001]:
        response = client.post("/v1/test/quote", json={"symbol": "AAPL", "price": "10", "market_event_time": market_at}, headers=HEADERS)
        assert response.status_code == 422


def test_test_routes_off_by_default_and_unconfigured_search_truthful(settings, clock):
    app = create_app(replace(settings, test_mode=False), clock=clock, start_workers=False)
    with TestClient(app) as client:
        assert put(client).status_code == 200
        for path, payload in [("trigger", {"rule_id": "rule-1"}), ("quote", {"symbol": "AAPL", "price": "10"})]:
            assert client.post("/v1/test/" + path, json=payload, headers=HEADERS).status_code == 404
        assert client.get("/v1/instruments?q=AAPL", headers=HEADERS).status_code == 503
        health = client.get("/health").json()
        assert health["mode"] == "stored_only" and health["is_test"] is False
        assert health["monitoring"] is False and health["provider"]["transport_connected"] is False
        assert health["delivery"]["max_event_age_seconds"] == 300
        assert health["delivery"]["configured"] is False


def test_live_startup_requires_explicit_trade_age_feed_credentials_and_real_sender(settings):
    with pytest.raises(ValueError, match="MAX_TRADE_AGE_SECONDS"):
        create_app(replace(settings, test_mode=False, live_enabled=True))
    with pytest.raises(ValueError, match="mutually exclusive"):
        create_app(replace(settings, live_enabled=True))
    with pytest.raises(ValueError, match="iex or sip"):
        create_app(replace(settings, alpaca_feed="delayed_sip"))
    with pytest.raises(ValueError, match="random token"):
        create_app(replace(settings, device_token="replace-with-this-placeholder"))


def test_http_restart_preserves_trigger_and_outbox(settings, clock):
    event_id = None
    for iteration in range(2):
        with TestClient(create_app(settings, clock=clock, start_workers=False)) as client:
            if iteration == 0:
                assert put(client).status_code == 200
                event_id = client.post("/v1/test/trigger", json={"rule_id": "rule-1"}, headers=HEADERS).json()["event"]["event_id"]
            else:
                rules = client.get("/v1/rules", headers=HEADERS).json()
                assert rules[0]["triggered_event_id"] == event_id and rules[0]["enabled"] is False
                assert client.get("/health").json()["outbox"]["counts"] == {"pending": 1}
                assert client.post(f"/v1/events/{event_id}/ack", json={"stage": "dismissed"}, headers=HEADERS).status_code == 200
    with sqlite3.connect(settings.database) as conn:
        assert conn.execute("SELECT ack_stage FROM events").fetchone()[0] == "dismissed"


def test_second_process_lock_fails_and_release_allows_restart(settings):
    first = SingleProcessLock(settings.database)
    second = SingleProcessLock(settings.database)
    first.acquire()
    try:
        with pytest.raises(RuntimeError, match="one worker"):
            second.acquire()
    finally:
        first.release()
    second.acquire()
    second.release()
