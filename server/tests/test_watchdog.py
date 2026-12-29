"""Programmed KIS states and a capture-only sender. No remote service or phone."""
import asyncio
import json
import tempfile
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from conftest import RecordingSender, rule
from stocksleep.app import create_app
from stocksleep.models import RuleWrite
from stocksleep.night_calendar import bounds
from stocksleep.watchdog import rule_key
from test_night_integration import command, frame, setup


class Capture(RecordingSender):
    kind = "firebase_admin"

    async def send_watchdog(self, data, token):
        assert token == "synthetic"
        self.messages.append(data)
        return "captured"


@pytest.fixture
def rt(store, clock):
    rt, client = setup(store, clock)
    rt.sender = rt.dispatcher.sender = Capture()
    store.register_device("synthetic")
    rt.outbox_state = "running"
    store.start_live_io()
    try:
        yield rt
    finally:
        rt.night.close()
        store.stop_live_io()
        asyncio.run(client.aclose())


def configure(rt, enabled=True, ident="generation"):
    return command(rt, "watchdog", session_id="night", enabled=enabled, watch_id=ident)


def start(rt):
    rt.store.write_rule("watch-a", rule())
    command(rt, "start", session_id="night")
    asyncio.run(rt.dispatcher.dispatch_once())


def send(rt):
    rt.sender.messages.clear()
    asyncio.run(rt.night.watchdog.send_once())
    return list(rt.sender.messages)


def test_opt_in_bound_to_session_device_and_generation(rt, clock):
    start(rt)
    assert not send(rt)
    result = configure(rt)
    assert result["starts_at"] == clock() and result["ends_at"] == bounds(date(2026, 10, 2))[1]
    assert send(rt) == [dict(kind="watchdog", session_id="night", watch_id="generation",
                             checked_at=str(clock()), valid_until=str(clock() + 75000),
                             rules="34f43a622031a1f2ae8da5983c7195c9")]
    configure(rt, ident="new")
    configure(rt, False)
    assert send(rt)[0]["watch_id"] == "new"
    configure(rt, False, "new")
    assert not send(rt)
    configure(rt)
    command(rt, "stop", session_id="night")
    assert not send(rt)
    with pytest.raises(HTTPException):
        configure(rt)


def test_first_deadline_starts_at_market_open_and_early_close_is_final(rt, clock):
    opening, close = bounds(date(2026, 11, 27))
    clock.value = opening - 120_000
    start(rt)
    plan = configure(rt)
    assert (plan["starts_at"], plan["ends_at"]) == (opening, close)
    assert not send(rt)
    for at in (opening, close - 1, close):
        clock.value = rt.feed.last_message_at = rt.catalog.assets_fetched_at = at
        asyncio.run(rt.dispatcher.dispatch_once())
        messages = send(rt)
        assert bool(messages) == (at < close)
        if messages:
            assert int(messages[0]["valid_until"]) <= close


@pytest.mark.parametrize("issue", ["socket", "gap", "journal", "worker", "token", "stale", "expired", "fired"])
def test_process_alone_cannot_renew(rt, clock, issue):
    start(rt)
    configure(rt)
    assert send(rt)  # confirmed, quiet subscription
    if issue == "socket":
        rt.feed.connected = False
    elif issue == "gap":
        rt.feed.gap_since["AAPL"] = clock()
    elif issue == "journal":
        rt.night.journal_error = True
    elif issue == "worker":
        rt.outbox_state = "error"
    elif issue == "token":
        rt.store.register_device("")
    elif issue == "stale":
        clock.advance(7000)
        rt.feed.last_message_at = clock()
    else:
        assert rt.feed.process_frame(frame(clock, "AAPL", 99, 100))
        assert rt.store.get_rule("watch-a")["triggered"]
        if issue == "expired":
            clock.advance(301000)
            rt.feed.last_message_at = rt.catalog.assets_fetched_at = rt.dispatcher.last_progress_at = clock()
    assert not send(rt)


def test_peer_loss_only_blocks_dependent_rules_and_versions_change_key(rt):
    start(rt)
    rt.store.write_rule("peer", RuleWrite(symbol="AAPL", version=1, activation_id="p", enabled=True,
        direction="rise", window_minutes=5, change_percent="3",
        options={"peer_symbol": "QQQ", "peer_direction": "rise", "peer_percent": "1"}))
    configure(rt)
    peer = rule_key(rt.store.get_rule("peer"))
    first = rule_key(rt.store.get_rule("watch-a"))
    assert set(send(rt)[0]["rules"].split(",")) == {first, peer}
    rt.feed.subscribed.pop("QQQ")
    assert send(rt)[0]["rules"] == first
    rt.store.write_rule("watch-a", rule(version=2, activation="new"))
    next_key = rule_key(rt.store.get_rule("watch-a"))
    assert next_key != first and send(rt)[0]["rules"] == next_key


def test_split_large_sets_and_exclude_non_ring_actions(rt):
    start(rt)
    for n in range(91):
        rt.store.write_rule(f"watch-{n}", rule())
    for action in ("record", "notify"):
        rt.store.write_rule(action, RuleWrite(**rule().model_dump(exclude_none=True), options={"action": action}))
    configure(rt)
    packets = send(rt)
    assert len(packets) == 2
    assert all(len(json.dumps(p)) < 3600 and p["multipart"] == "1" for p in packets)
    assert len({key for p in packets for key in p["rules"].split(",")}) == 92


def test_no_regular_session_no_guess(rt, clock):
    clock.value = bounds(date(2026, 10, 2))[1] + 10_000
    start(rt)
    with pytest.raises(HTTPException):
        configure(rt)
    assert not send(rt)


def test_paired_device_http_round_trip_and_restart(rt, tmp_path, clock):
    # Empty file for settings validation. No Firebase app is initialized.
    key = "paired-fixture-" * 3
    headers = {"Authorization": "Bearer " + key}
    path = f"/v1/devices/{rt.store.device_id}"
    request = dict(op="watchdog", session_id="night", watch_id="fresh", enabled=True)
    with tempfile.NamedTemporaryFile() as empty:
        settings = replace(rt.settings, device_token=key, firebase_service_account=Path(empty.name),
                           database=tmp_path / "http.sqlite3")

        def app():
            return create_app(settings, clock=clock, sender=Capture(), catalog=rt.catalog, start_workers=False)

        with TestClient(app()) as client:
            active = client.app.state.runtime
            active.outbox_state = "running"
            active.store.write_rule("watch-a", rule())
            assert client.put(path, headers=headers, json={"night": {"op": "start", "session_id": "night"}}).is_success
            assert client.put(path, headers=headers, json={"night": request}).status_code == 409
            active.store.register_device("synthetic")
            assert client.put(path, json={"night": request}).status_code == 401
            assert client.put(path, headers=headers, json={"night": {**request, "enabled": "false"}}).status_code == 422
            reply = client.put(path, headers=headers, json={"night": request})
            assert reply.status_code == 200 and reply.json()["starts_at"] == clock()
            assert active.store.device_token() == "synthetic"
        with TestClient(app()) as client:
            active = client.app.state.runtime
            active.outbox_state = "running"
            active.feed.connected, active.feed.last_message_at = True, clock()
            active.feed.subscribed["AAPL"] = "DNASAAPL"
            active.feed.subscribed_at["AAPL"] = clock()
            asyncio.run(active.dispatcher.dispatch_once())
            assert send(active)[0]["watch_id"] == "fresh"
            off = client.put(path, headers=headers, json={"night": {**request, "enabled": False}})
            assert off.is_success and not off.json()["enabled"] and not send(active)
