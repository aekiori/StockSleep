"""Synthetic clocks, isolated SQLite and local ASGI. No live subscription or push."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from firebase_admin import messaging

from stocksleep.app import create_app
from stocksleep.config import Settings
from stocksleep.kis_catalog import session_anchors
from stocksleep.models import MAX_MARKET_MS, RuleWrite, TradeTick, fcm_data
from stocksleep.night_history import History, bounds
from stocksleep.night_replay import simulate
from stocksleep.sender import FirebaseSender, OutboxDispatcher

from conftest import RecordingSender


BASE = dict(symbol="AAPL", version=1, activation_id="advanced", enabled=True)
PEER = dict(peer_symbol="QQQ", peer_direction="rise", peer_percent="2")
DAY = date(2026, 10, 2)


def test_advanced_http_wire_idempotence_conflict_and_test_quote(tmp_path, clock):
    token = "unit-fixture-token-for-local-asgi-only"
    config = Settings(test_mode=True, device_id="unit", device_token=token, database=tmp_path / "test.db")
    app = create_app(config, clock=clock, sender=RecordingSender(), start_workers=False)
    body = {**BASE, "direction": "gte", "target_price": "100",
            "options": {"hold_seconds": 1, "action": "notify", "end_at": MAX_MARKET_MS, "start_at": clock()}}
    with TestClient(app, headers={"Authorization": "Bearer " + token}) as client:
        response = client.put("/v1/rules/watch", json=body)
        assert response.status_code == 200 and response.json()["rule"]["options"] == body["options"]
        assert client.get("/v1/rules").json()[0]["options"] == body["options"]
        invalid = {**BASE, "direction": "fall", "change_percent": "2",
                   "options": {"volume_multiple": "2", "anchor": "open_gap"}}
        assert client.put("/v1/rules/invalid", json=invalid).status_code == 422
        conflict = {**body, "options": {"action": "record"}}
        assert client.put("/v1/rules/watch", json=conflict).status_code == 409
        assert client.post("/v1/test/trigger", json={"rule_id": "watch"}).status_code == 409
        first = {"symbol": "AAPL", "price": "100.00", "trade_id": "first"}
        start = clock()
        assert client.post("/v1/test/quote", json=first).json()["events"] == []
        clock.advance(1_000)
        assert client.post("/v1/test/quote", json=first).json()["events"] == []
        event, = client.post("/v1/test/quote", json={**first, "trade_id": "second"}).json()["events"]
        assert event["options"] == body["options"] and event["evidence"] == {"hold_started_at": start}
        assert event["expires_at"] - event["detected_at"] == 60_000 and event["is_test"]
        again = client.put("/v1/rules/watch", json=body).json()["rule"]
        assert again["triggered_event_id"] == event["event_id"] and not again["enabled"]
        assert app.state.store.claim_delivery()[0]["event"] == event


@pytest.mark.parametrize("kind", ["activation", "open_gap", "rolling", "combined", "combined-gap"])
def test_live_matcher_and_history_replay_same_outcome_without_live_writes(store, clock, kind):
    opening, close = bounds(DAY)
    clock.value = opening
    history = History(store, True)
    options = {"start_at": opening, "end_at": opening + 1_800_000, "action": "record"}
    terms = dict(direction="rise", change_percent="3")
    if kind.startswith("combined"):
        options.update(hold_seconds=10, volume_multiple="2", **PEER)
        terms = dict(direction="gte", target_price="103")
    elif kind == "rolling":
        terms["window_minutes"] = 5
    else:
        options["anchor"] = kind
    rule = RuleWrite(**BASE, **terms, options=options)
    store.write_rule("real", rule)
    history.begin("fixture")
    events = []

    def admit(stamp, symbol, price, shares=None, **more):
        clock.value = opening + stamp
        tick = TradeTick(symbol, price, clock() * 1_000_000, "explicit_test", f"{symbol}-{stamp}",
                         True, volume=shares, **more)
        events.extend(store.ingest(tick, 60_000))
        assert store.ingest(tick, 60_000) == []

    if kind == "open_gap":
        _, prior = session_anchors(DAY)
        admit(1_000, "AAPL", "98", 12, open_price="103", open_at=opening,
              previous_close="100", previous_close_at=prior)
    else:
        admit(0, "AAPL", "100", 12)
        admit(300_000, "AAPL", "101", 50)
        admit(400_000, "QQQ", "100")
        if kind == "combined-gap":
            clock.advance(5_000)
            history.gap("QQQ", clock(), clock(), "stream_disconnected")
            store.reset_movement_history({"QQQ"})
        admit(590_000, "AAPL", "103", 40)
        admit(599_000, "QQQ", "102")
        admit(600_000, "AAPL", "105", 60)
    expected = {"activation": 590_000, "open_gap": 1_000, "combined": 600_000, "rolling": 600_000}
    first_at = opening + expected[kind] if kind in expected else None
    assert [event["market_event_time"] for event in events] == ([] if first_at is None else [first_at])
    before = store.rules()
    clock.value = close + 1_000
    result = simulate(history, rule, 1, threading.Event())
    assert result["triggered_days"] == len(events)
    assert result["days"][0]["first_at"] == first_at and result["partial_days"] == 1
    assert store.rules() == before and store.claim_delivery() == []
    with sqlite3.connect(store.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == len(events)
        assert conn.execute("SELECT COUNT(*) FROM night_ticks").fetchone()[0] == (1 if kind == "open_gap" else 6)


def test_large_valid_message_and_all_fields_size_bound(store, clock, monkeypatch):
    # Max-width ids, symbols, prices, ratios, epoch and integer evidence.
    symbol, peer = "A" * 32, "Q" * 32
    tiny, large = "0." + "0" * 125 + "1", "9" * 128
    ratio = "999999999999.999999999999"
    options = dict(volume_multiple=ratio, peer_symbol=peer, peer_percent=ratio, peer_direction="rise",
                   action="notify", start_at=clock(), end_at=MAX_MARKET_MS)
    body = RuleWrite(symbol=symbol, direction="rise", change_percent=ratio, window_minutes=390,
                     version=2**63 - 1, activation_id="v" * 128, enabled=True, options=options)
    store.write_rule("r" * 128, body)
    start = clock()
    events = []
    for at, name, price, volume in [
        (0, symbol, tiny, 1), (300_000, symbol, tiny, 1_000_000), (599_000, peer, tiny, 1),
        (600_000, peer, large, 1), (600_000, symbol, large, 9_000_000_000_000_000_000),
    ]:
        clock.value = start + at
        tick = TradeTick(name, price, clock() * 1_000_000, "offline", name + str(at), volume=volume)
        events.extend(store.ingest(tick, 300_000))
    event, = events
    store.register_device("fixture")
    captured = []

    def inspect(message, *, app):
        captured.append(message)
        return "offline-message"

    # Construct a real Admin SDK message without credentials or network I/O.
    monkeypatch.setattr(messaging, "send", inspect)
    sender = FirebaseSender.__new__(FirebaseSender)
    sender._app, sender.ready = object(), True
    assert asyncio.run(OutboxDispatcher(store, sender).dispatch_once()) == 1
    message, = captured
    assert message.data == fcm_data(event) and all(isinstance(x, str) for x in message.data.values())
    assert json.loads(message.data["options"]) == options
    assert json.loads(message.data["evidence"]) == event["evidence"]
    assert message.android.ttl == timedelta(seconds=300) and message.notification is None

    def size(data):
        return len(json.dumps(data, separators=(",", ":")).encode("utf-8"))

    # A conservative envelope even including mutually exclusive fields.
    upper = dict(message.data, target_price=large, is_test="false")
    upper["options"] = json.dumps({**options, "anchor": "activation", "hold_seconds": 3600})
    upper["evidence"] = json.dumps({**event["evidence"], "open_price": large, "open_at": MAX_MARKET_MS,
                                    "hold_started_at": MAX_MARKET_MS, "volume_before": 2**63 - 1})
    for key in ("market_event_time", "detected_at", "expires_at", "reference_market_event_time"):
        upper[key] = str(2**63 - 1)
    print("synthetic data bytes", size(message.data), "conservative envelope", size(upper))
    assert size(message.data) < size(upper) < 4096
