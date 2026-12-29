"""Isolated functional tests. No phone, internet, credentials or sound."""
import asyncio
import json
from dataclasses import replace
from datetime import date, datetime
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import RecordingSender, rule, tick
from stocksleep.app import Runtime, create_app
from stocksleep.config import Settings
from stocksleep.kis_catalog import KisCatalog
from stocksleep.models import RuleWrite, TradeTick
from stocksleep.night import NightRequest
from stocksleep.night_history import History, MINUTE, bounds
from stocksleep.night_replay import simulate
from stocksleep.provider import NEW_YORK
from stocksleep.relay import RelayBridge

TOKEN = "night-test-paired-device-never-a-real-credential"
HEADERS = {"Authorization": "Bearer " + TOKEN}
DEVICE = "/v1/devices/unit"
SESSION = "bedtime-session"


def night(client, op, **kwargs):
    result = client.put(DEVICE, headers=HEADERS, json={"night": {"op": op, **kwargs}})
    assert result.status_code == 200, result.text
    return result.json()


def put(client, key="a", **changes):
    body = {**rule().model_dump(), **changes}
    if body["direction"] in {"rise", "fall"}:
        del body["target_price"]
    response = client.put("/v1/rules/" + key, headers=HEADERS, json=body)
    assert response.status_code == 200, response.text
    return response.json()["rule"]


@pytest.fixture
def settings(tmp_path):
    return Settings(device_id="unit", device_token=TOKEN, test_mode=True, database=tmp_path / "night.db")


@pytest.fixture
def client(settings, clock):
    with TestClient(create_app(settings, clock=clock, sender=RecordingSender(), start_workers=False)) as c:
        yield c


def test_paired_device_commands_are_separate_from_token_registration(client, clock):
    assert night(client, "report")["rules"] == []
    assert not night(client, "status")["sleep_prevented"]
    assert client.put(DEVICE, headers=HEADERS, json={"fcm_token": "dummy"}).status_code == 200
    begin = {"night": {"op": "start", "session_id": SESSION}}
    assert client.put(DEVICE, json=begin).status_code == 401
    assert client.put(DEVICE + "x", json=begin, headers=HEADERS).status_code == 403
    assert client.put(DEVICE, json=begin, headers=HEADERS).status_code == 409
    for bad in [{**begin, "fcm_token": "dummy2"}, {"night": {"op": "stop"}},
                {"night": {"op": "simulate", "rule": {}, "days": 21}}, {"night": {"op": "status", "x": 4}}]:
        assert client.put(DEVICE, json=bad, headers=HEADERS).status_code == 422
    put(client)
    a = night(client, "start", session_id=SESSION)
    assert a["active"] and a["is_test"]
    assert "QQQ" in client.app.state.runtime.night.history.extra_symbols()
    clock.advance()
    assert night(client, "start", session_id=SESSION)["started_at"] == a["started_at"]
    for op in ("start", "stop"):
        assert client.put(DEVICE, json={"night": {"op": op, "session_id": "different"}},
                          headers=HEADERS).status_code == 409
    assert not night(client, "stop", session_id=SESSION)["active"]
    assert not night(client, "start", session_id=SESSION)["active"]
    assert night(client, "status")["ended_at"] == clock()
    assert not client.app.state.runtime.night.history.extra_symbols()
    assert client.app.state.store.get_rule("a")["enabled"]
    assert client.app.state.store.device_token() == "dummy"


def test_history_includes_actual_moves_silent_and_timeline_not_duplicate(client, clock):
    put(client, "low", target_price="99")
    put(client, "fall", direction="fall", window_minutes=5, change_percent="3", options={"action": "record"})
    night(client, "start", session_id=SESSION)
    store = client.app.state.store
    store.ingest(tick(clock, "105"), 60000)
    clock.advance(300_000)
    last = tick(clock, "98.7", "b")
    events = store.ingest(last, 60000)
    assert not store.ingest(last, 60000)
    assert len(events) == 2
    assert store.outbox_summary()["counts"] == {"pending": 1}
    live = next(e for e in events if e["rule_id"] == "low")
    for stage in ["received", "playback_requested", "dismissed", "received"]:
        clock.advance()
        store.ack(live["event_id"], stage)
    result = night(client, "report")
    assert result["is_test"] and result["active"]
    assert all(item["samples"] == 2 and item["triggered"] and item["partial"] for item in result["rules"])
    by_rule = {x["rule_id"]: x for x in result["rules"]}
    assert by_rule["fall"]["max_move_percent"] == "6"
    assert by_rule["low"]["low"] == "98.7" and by_rule["low"]["high"] == "105"
    logged = next(e for e in result["events"] if e["action"] == "record")
    assert logged["delivery_status"] == "recorded" and logged["fcm_accepted_at"] is None
    alarm = next(e for e in result["events"] if e["action"] == "ring")
    assert alarm["received_at"] == live["detected_at"] + 1000
    assert alarm["dismissed_at"] == live["detected_at"] + 3000
    assert alarm["playback_requested_at"] == live["detected_at"] + 2000
    assert all("token" not in k for k in alarm)


def test_replacement_never_rewrites_previous_period(client, clock):
    put(client, symbol="AAPL", target_price="1")
    night(client, "start", session_id=SESSION)
    store = client.app.state.store
    store.ingest(tick(clock, "98"), 60000)
    clock.advance()
    put(client, symbol="TSLA", version=2, activation_id="b", target_price="2")
    clock.advance()
    store.ingest(tick(clock, "99", "second"), 60000)
    store.ingest(tick(clock, "88", "third", symbol="TSLA"), 60000)
    views = {r["symbol"]: r for r in night(client, "report")["rules"]}
    assert views["AAPL"]["high"] == "98" and views["AAPL"]["retired_at"] == clock() - 1000
    assert views["TSLA"]["high"] == "88"
    assert client.app.state.runtime.night.history.extra_symbols() == {"TSLA", "QQQ"}


def test_overlapping_gaps_no_bridged_maximum_no_silence_as_outage(client, clock):
    for key in ("AAPL", "TSLA"):
        put(client, key, symbol=key, direction="rise", window_minutes=5, change_percent="15")
    night(client, "start", session_id=SESSION)
    store = client.app.state.store
    history = client.app.state.runtime.night.history
    store.ingest(tick(clock, "100"), 60000)
    clock.advance(120000)
    store.ingest(tick(clock, "103", "b"), 60000)
    assert night(client, "report")["gap_count"] == 0
    mark = clock()
    clock.advance(1000)
    history.gap("AAPL", mark, clock(), "stream_disconnected")
    history.gap("TSLA", mark + 500, clock(), "stream_disconnected")
    store.reset_movement_history({"AAPL", "TSLA"})
    clock.advance(3000)
    store.ingest(tick(clock, "130", "c"), 60000)
    history.recovered("TSLA", clock())
    report = night(client, "report")
    assert report["gap_ms"] == 4000 and report["gap_count"] == 2
    a = next(row for row in report["rules"] if row["symbol"] == "AAPL")
    assert a["max_move_percent"] == "3" and not a["triggered"] and a["partial"]


def test_recovery_preserves_session_and_has_blind_interval(settings, clock):
    with TestClient(create_app(settings, clock=clock, start_workers=False)) as c:
        put(c)
        started = night(c, "start", session_id=SESSION)
        c.app.state.store.ingest(tick(clock, "103"), 60_000)
    clock.advance(12_000)
    with TestClient(create_app(settings, clock=clock, start_workers=False)) as c:
        assert night(c, "status")["active"]
        c.app.state.store.ingest(tick(clock, "102", "after-restart"), 60_000)
        report = night(c, "report")
        assert report["gap_ms"] == 12000 and report["gaps"][0]["reason"] == "process_restart"
        assert report["rules"][0]["samples"] == 2
        clock.value = started["ends_at"] + 2000
        assert night(c, "report")["ended_at"] == started["ends_at"]
        assert not c.app.state.runtime.night.history.extra_symbols()


def test_chart_is_bounded_by_event_order_and_gap(client, clock):
    put(client, direction="gte", target_price="105")
    store = client.app.state.store
    start = clock()
    for i in range(11):
        clock.value = start + i * MINUTE
        store.ingest(replace(tick(clock, str(200 + i), "q" + str(i), symbol="QQQ"), volume=50), 60000)
        events = store.ingest(replace(tick(clock, "105" if i == 10 else "100", str(i)),
                                      volume=100 if i <= 5 else 200), 60000)
    event_id = events[0]["event_id"]
    store.ingest(tick(clock, "800", "after"), 60000)
    data = night(client, "context", event_id=event_id)
    assert len(data["points"]) == 11 and data["points"][-1][1] == "105"
    assert data["change_percent"] == "5" and data["volume_multiple"] == "2"
    assert data["peers"][0]["symbol"] == "QQQ" and data["peers"][0]["change_percent"] == "2.439024"
    assert client.put(DEVICE, headers=HEADERS, json={"night": {"op": "context", "event_id": "unknown"}}).status_code == 404


def test_replay_uses_same_activations_and_never_creates_outbox(client, clock):
    store = client.app.state.store
    put(client, "unchanged", target_price="9")
    opening, close = bounds(local_day_for_fixture(clock))
    clock.value = opening
    store.ingest(tick(clock, "100"), 60000)
    clock.advance(120000)
    store.ingest(tick(clock, "103", "b"), 60000)
    clock.value = close + 60_000
    body = {"symbol": "AAPL", "direction": "rise", "change_percent": "3", "window_minutes": 5}
    result = night(client, "simulate", rule=body, days=20)
    deadline = time.monotonic() + 10
    while result["pending"]:
        assert time.monotonic() < deadline
        time.sleep(.025)
        result = night(client, "result", job_id=result["job_id"])
    assert result["observed_days"] == result["partial_days"] == result["triggered_days"] == 1
    assert result["missing_days"] == 19 and result["peak_hour_et"] == 9
    assert result["alternatives"] == [{"change_percent": str(p), "triggered_days": 0} for p in (4, 5)]
    assert store.outbox_summary()["counts"] == {}
    assert len(store.rules()) == 1 and store.get_rule("unchanged")["enabled"]
    with store._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def local_day_for_fixture(clock):
    return datetime.fromtimestamp(clock() / 1000, NEW_YORK).date()


def test_replay_refuses_to_bridge_disconnect_and_does_not_invent_complete_days(store, clock):
    h = History(store, True)
    opening, close = bounds(local_day_for_fixture(clock))
    clock.value = opening
    store.ingest(tick(clock, "100"), 60000)
    clock.advance()
    h.gap("AAPL", opening, clock(), "volume_discontinuity")
    clock.advance()
    store.ingest(tick(clock, "95", "second"), 60000)
    clock.value = close + 1000
    condition = RuleWrite(symbol="AAPL", direction="fall", options={"anchor": "activation"}, change_percent="3",
                          activation_id="a", version=1, enabled=True)
    summary = simulate(h, condition, 2, threading.Event())
    assert summary["observed_days"] == 1 and summary["triggered_days"] == 0
    assert summary["complete_days"] == 0 and summary["partial_days"] == 1


def test_short_day_and_holiday_are_respected():
    assert bounds(date(2026, 12, 25)) is None
    start, end = bounds(date(2026, 12, 24))
    assert end - start == 210 * MINUTE
    assert bounds(date(2032, 1, 2)) is None


def test_real_relay_command_envelope_routes_to_paired_night_service(settings, clock):
    async def run():
        app = create_app(settings, clock=clock, start_workers=False)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture", headers=HEADERS
        ) as core:
            relay = RelayBridge(settings, app, app.state.runtime.health, clock)
            relay.core = core
            app.state.store.write_rule("one", rule())
            command = {"method": "PUT", "path": DEVICE, "body": {"night": {"op": "start", "session_id": SESSION}}}
            status, body = await relay.execute(command)
            assert status == 200 and body["active"] and body["is_test"]
            status, body = await relay.execute({**command, "body": {"night": {"op": "report"}}})
            assert status == 200 and body["rules"][0]["samples"] == 0 and body["rules"][0]["partial"]
    asyncio.run(run())
