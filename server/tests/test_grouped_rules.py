"""Atomic any-of rules on a disposable Store and in-process ASGI. No live quotes, sockets or pushes."""
import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from conftest import tick, rule
from stocksleep.app import create_app
from stocksleep.models import RuleWrite, fcm_data
from stocksleep.night_history import bounds
from stocksleep.night_replay import simulate
from stocksleep.store import Store, Conflict
from test_night_integration import setup, frame, command
from test_relay import relay_settings
from test_rule_batches_v5 import HEADERS, PATH, batch


UP = {"direction": "rise", "window_minutes": 1, "change_percent": "1"}
DOWN = {**UP, "direction": "fall"}
HIGH = {"direction": "gte", "target_price": "101"}
LOW = {"direction": "lte", "target_price": "99"}


def body(rows=(UP, DOWN), **extra):
    return dict(symbol="AAPL", currency="USD", direction="any", enabled=True, deleted=False,
                activation_id="on-1", version=1, conditions=list(rows)) | extra


@pytest.mark.parametrize("changes", [
    {"conditions": None}, {"conditions": []}, {"conditions": [HIGH]}, {"conditions": [UP]*9},
    {"direction": "rise", **{k: v for k, v in UP.items() if k != "direction"}},
    {"target_price": None}, {"window_minutes": 1}, {"change_percent": "1"},
    {"options": {"anchor": "activation"}}, {"options": {"hold_seconds": 3}},
    {"options": {"volume_multiple": "2"}}, {"options": {"start_at": 1, "end_at": 9}},
    {"options": {"peer_symbol": "SPY", "peer_direction": "rise", "peer_percent": "1"}},
    *({"conditions": [HIGH, bad]} for bad in (
        {**UP, "target_price": None}, {**UP, "window_minutes": True}, {**UP, "window_minutes": 391},
        {**DOWN, "change_percent": "100"}, {**LOW, "target_price": "01"},
        {**UP, "options": {"action": "notify"}}, {**LOW, "enabled": True}, {**LOW, "change_percent": None},
        {"direction": "any", "conditions": [UP, DOWN]}, {"direction": "rise", "change_percent": "1"},
    ))
])
def test_group_rejects_partial_rows_and_advanced_options(changes):
    with pytest.raises(ValidationError):
        RuleWrite.model_validate(body(**changes))


@pytest.mark.parametrize("rows,price,index", [
    ([UP, DOWN], "99", 2), ([UP, DOWN], "101", 1),
    ([UP, HIGH], "101", 1), ([HIGH, UP], "101", 1),
    ([LOW, DOWN], "99", 1), ([DOWN, LOW], "99", 1),
    ([UP, UP], "105", 1), ([LOW, HIGH], "102", 2),
    ([{**UP, "change_percent": "3"}, DOWN, HIGH], "102", 3),
])
def test_order_one_shared_activation_one_emission_and_no_rearm_after_restart(store, clock, rows, price, index):
    request = RuleWrite.model_validate(body(rows))
    assert request.model_dump() == body(rows)
    receipt = store.write_rule("group", request)
    assert receipt["conditions"] == rows and store.active_symbols() == {"AAPL"}
    assert not store.ingest(tick(clock, "100", "base"), 60_000)
    event, = store.ingest(tick(clock, price, "hit"), 60_000)
    assert event.items() >= rows[index-1].items() and event["condition_index"] == index
    assert event["activation_id"] == "on-1" and "conditions" not in event
    assert ("reference_price" in event) == ("change_percent" in rows[index-1])
    assert fcm_data(event)["condition_index"] == str(index)
    assert not store.ingest(tick(clock, "10", "different"), 60_000)
    recovered = Store(store.database, store.device_id, clock)
    recovered.initialize()
    retry = recovered.write_rule("group", request)
    assert not retry["enabled"] and retry["triggered_event_id"] == event["event_id"]
    assert not recovered.ingest(tick(clock, "1000", "later"), 60_000)
    assert recovered.outbox_summary()["counts"] == {"pending": 1}
    assert not recovered.active_symbols()
    assert recovered.ack(event["event_id"], "received")["stage"] == "received"


def test_multiple_ranges_have_one_prior_sample_per_print_and_reset_together(store, clock):
    rows = [UP, {**UP, "window_minutes": 5, "change_percent": "3"}, {**DOWN, "change_percent": "7"}]
    store.write_rule("g", RuleWrite(**body(rows)))
    assert not store.ingest(tick(clock, "100", "a"), 60_000)
    clock.advance(61_000)
    assert not store.ingest(tick(clock, "102.99", "b"), 60_000)
    with store._connection() as conn:
        assert conn.execute("SELECT count(*) FROM movement_samples").fetchone()[0] == 2
    clock.advance(239_000)
    event, = store.ingest(tick(clock, "103", "c"), 60_000)
    assert event["condition_index"] == 2 and event["reference_price"] == "100"
    store.write_rule("g", RuleWrite(**body(rows, version=2, activation_id="on-2")))
    assert not store.ingest(tick(clock, "90", "d"), 60_000)
    store.reset_movement_history({"AAPL"})
    assert not store.ingest(tick(clock, "200", "e"), 60_000)
    event, = store.ingest(tick(clock, "186", "f"), 60_000)
    assert event["condition_index"] == 3 and event["reference_price"] == "200"


def test_concurrent_crossings_produce_one_parent_outbox(store, clock):
    store.write_rule("g", RuleWrite(**body()))
    store.ingest(tick(clock, "100", "a"), 60_000)
    other = Store(store.database, store.device_id, clock)
    barrier = threading.Barrier(2)
    def submit(engine, price):
        barrier.wait(timeout=10)
        return engine.ingest(tick(clock, price, price), 60_000)
    with ThreadPoolExecutor(2) as pool:
        up, down = pool.submit(submit, store, "101"), pool.submit(submit, other, "99")
        first, = up.result() + down.result()
    assert first["condition_index"] in (1, 2)
    assert store.get_rule("g")["triggered_event_id"] == first["event_id"]
    assert store.outbox_summary()["counts"] == {"pending": 1}


def test_atomic_edit_delete_retries_and_rollback_keep_prior_unchanged(store, clock):
    original = store.write_rule("g", RuleWrite(**body()))
    store.write_rule("unrelated", rule(enabled=False))
    assert not store.ingest(tick(clock, "100", "a"), 60_000)
    with pytest.raises(Conflict):
        store.write_rule("g", RuleWrite(**body([DOWN, UP])))
    new = RuleWrite(**body([LOW, HIGH], version=2, activation_id="changed"))
    with patch.object(store, "on_rule", side_effect=RuntimeError("synthetic failure after writing")):
        with pytest.raises(RuntimeError):
            store.write_rule("g", new)
    assert store.get_rule("g") == original
    event, = store.ingest(tick(clock, "101", "b"), 60_000)
    assert event["direction"] == "rise"
    store.write_rule("g", new)
    assert not store.can_send(event["event_id"])
    store.write_rule("g", RuleWrite(**body([LOW, HIGH], version=3, activation_id="off", enabled=False)))
    assert not store.ingest(tick(clock, "200", "c"), 60_000)
    store.write_rule("g", RuleWrite(**body([LOW, HIGH], version=4, activation_id="deleted", enabled=False, deleted=True)))
    with pytest.raises(Conflict):
        store.write_rule("g", RuleWrite(**body(version=5, activation_id="again")))
    assert not store.get_rule("unrelated")["enabled"] and store.get_rule("g")["deleted"]


def test_record_kis_to_morning_and_replay_with_first_row_tie(store, clock):
    opening, close = bounds(date(2026, 12, 28))
    clock.value = opening
    runtime, client = setup(store, clock)
    try:
        draft = RuleWrite(**body([UP, HIGH, DOWN], options={"action": "record"}))
        store.write_rule("g", draft)
        command(runtime, "start", session_id="one")
        first = frame(clock, "AAPL", 100, 100)
        assert not runtime.feed.process_frame(first)
        clock.advance()
        event, = runtime.feed.process_frame(frame(clock, "AAPL", 101, 110))
        assert event["condition_index"] == 1 and event["direction"] == "rise"
        assert event["options"] == {"action": "record"} and not store.outbox_summary()["counts"]
        report = command(runtime, "report")
        summary, = report["rules"]
        assert summary["condition_index"] == report["events"][0]["condition_index"] == 1
        assert summary["conditions"] == [UP, HIGH, DOWN] and summary["max_moves"] == ["1", None, "0"]
        assert report["events"][0]["delivery_status"] == "recorded"
        clock.value = close + 20_000
        result = simulate(runtime.night.history, draft, 1, threading.Event())
        assert result["triggered_days"] == 1 and result["days"][0]["condition_index"] == 1
        assert not store.outbox_summary()["counts"]
    finally:
        runtime.night.close()
        asyncio.run(client.aclose())


def test_asgi_rejects_partial_then_one_notify_and_ack(tmp_path, clock):
    app = create_app(relay_settings(tmp_path, test_mode=True), clock=clock, start_workers=False)
    with TestClient(app, headers=HEADERS) as api:
        request = body([UP, DOWN, HIGH], options={"action": "notify"})
        receipt = api.put("/v1/rules/g", json=request).json()["rule"]
        assert receipt["conditions"] == request["conditions"]
        bad = body([UP, {"direction": "gte"}], version=2, activation_id="wrong")
        assert api.put("/v1/rules/g", json=bad).status_code == 422
        assert api.get("/v1/rules").json() == [dict(receipt, monitoring=False)]
        assert api.post("/v1/test/trigger", json={"rule_id": "g"}).status_code == 409
        for price in ("100", "99"):
            reply = api.post("/v1/test/quote", json=dict(symbol="AAPL", price=price, trade_id=price)).json()
        event, = reply["events"]
        assert event["condition_index"] == 2 and fcm_data(event)["options"] == '{"action":"notify"}'
        assert api.put("/v1/rules/g", json=request).json()["rule"]["triggered"]
        reply = api.post(f"/v1/events/{event['event_id']}/ack", json={"stage": "received"})
        assert reply.status_code == 200 and reply.json()["stage"] == "received"
        assert app.state.store.outbox_summary()["counts"] == {"acknowledged": 1}


def test_largest_32_groups_fit_current_relay(tmp_path, clock):
    app = create_app(relay_settings(tmp_path, test_mode=True), clock=clock, start_workers=False)
    with TestClient(app):
        bridge = app.state.runtime.relay
        ids = [str(i).zfill(128) for i in range(32)]
        biggest = RuleWrite(**body([{**UP, "window_minutes": 390, "change_percent": "9"*12+"."+"9"*12}]*8,
                            activation_id="a"*128, version=2**63-1, symbol="A"*32, options={"action": "notify"}))
        for key in ids:
            app.state.store.write_rule(key, biggest)
        async def exercise():
            async with httpx.AsyncClient(base_url="http://stocksleep-core",
                    transport=httpx.ASGITransport(app=app), headers=HEADERS) as service:
                bridge.core = service
                status, response = await bridge.execute(dict(method="PUT", path=PATH, body=batch(ids)))
                assert status == 200 and len(response["rules"]) == 32
                size = len(json.dumps(response).encode())
                print("32x8 grouped batch", size, "bytes with spacing")
                assert size < 64*1024
        asyncio.run(exercise())
