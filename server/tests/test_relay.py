from __future__ import annotations

import asyncio
import json
import sqlite3
import traceback
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from stocksleep.app import create_app
from stocksleep.config import Settings
from stocksleep.relay import RelayBridge, RelayHTTPError, allowed_command

from conftest import rule, tick


TOKEN = "isolated-device-authentication-32-characters"
PC_TOKEN = "isolated-pc-authentication-32-characters"
SITE_TOKEN = "isolated-sites-access-32-characters"


def relay_settings(tmp_path, **changes):
    return replace(Settings(device_id="unit-device", device_token=TOKEN,
                            database=tmp_path / "relay.sqlite3", relay_url="https://relay.chatgpt.site",
                            relay_pc_token=PC_TOKEN, relay_sites_token=SITE_TOKEN), **changes)


@pytest.mark.parametrize("url", ["http://relay.chatgpt.site", "https://user:password@relay.chatgpt.site",
                                 "https://relay.chatgpt.site/path", "https://relay.chatgpt.site?token=value",
                                 "https://relay.chatgpt.site#fragment", "https://relay.chatgpt.site:bad"])
def test_only_https_origin_is_admitted(tmp_path, url):
    with pytest.raises(ValueError, match="STOCKSLEEP_RELAY_URL"):
        relay_settings(tmp_path, relay_url=url).validate()


@pytest.mark.parametrize("variant", ["nfkc_authority", "invalid_port"])
def test_malformed_origin_does_not_reflect_secrets_in_exception_or_traceback(tmp_path, variant):
    marker = "SECRET_MARKER"
    url = (f"https://user:{marker}@exa\uff0fmple.com" if variant == "nfkc_authority"
           else f"https://relay.chatgpt.site:{marker}")
    settings = relay_settings(tmp_path, relay_url=url)
    with pytest.raises(ValueError) as caught:
        settings.validate()
    error = caught.value
    rendered = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    assert marker not in str(error)
    assert marker not in rendered
    assert "STOCKSLEEP_RELAY_URL" in str(error)
    assert error.__cause__ is None and error.__suppress_context__


def test_relay_is_opt_in_and_secrets_never_appear_in_settings_repr(tmp_path):
    plain = Settings(device_id="unit-device", device_token=TOKEN, database=tmp_path / "plain.sqlite3")
    plain.validate()
    configured = relay_settings(tmp_path)
    configured.validate()
    assert all(token not in repr(configured) for token in (TOKEN, PC_TOKEN, SITE_TOKEN))
    with pytest.raises(ValueError, match="Relay startup requires"):
        replace(configured, relay_sites_token="").validate()
    with pytest.raises(ValueError, match="nonblank token"):
        replace(configured, relay_sites_token=SITE_TOKEN + "\r\nInjected: yes").validate()


@pytest.mark.parametrize("method,path", [
    ("POST", "/v1/test/trigger"), ("POST", "/v1/test/quote"), ("PUT", "/v1/devices/other-device"),
    ("GET", "https://untrusted.invalid/v1/rules"), ("GET", "//untrusted.invalid/v1/rules"),
    ("GET", "//[broken"), ("PUT", "/v1/rules/%2Fsecret"), ("PUT", "/v1/rules/rule-1?secret=yes"),
    ("GET", "/v1/instruments?q=AAPL&url=http://untrusted.invalid"), ("GET", "/v1/instruments?q="),
    ("GET", "/v1/instruments?q=AAPL#fragment"), ("DELETE", "/v1/rules/rule-1"),
])
def test_inbox_cannot_execute_test_or_arbitrary_requests(method, path):
    assert not allowed_command(method, path, "unit-device")


def test_replay_uses_real_core_rule_versions_and_ack_monotonicity(tmp_path, clock):
    settings = relay_settings(tmp_path, test_mode=True)
    app = create_app(settings, clock=clock, start_workers=False)
    with TestClient(app):
        bridge = app.state.runtime.relay

        async def exercise():
            async with httpx.AsyncClient(base_url="http://stocksleep-core", transport=httpx.ASGITransport(app=app),
                                         headers={"Authorization": "Bearer " + TOKEN}) as core:
                bridge.core = core
                body = rule(target="100.00000000000000000001").model_dump()
                command = {"method": "PUT", "path": "/v1/rules/rule-1", "body": body}
                first = await bridge.execute(command)
                repeated = await bridge.execute(command)
                assert first[0] == repeated[0] == 200
                assert first[1]["rule"] == repeated[1]["rule"]
                assert first[1]["monitoring"] is False
                clock.advance()
                event = app.state.store.ingest(tick(clock, "99"), 60_000)[0]
                ack = {"method": "POST", "path": "/v1/events/" + event["event_id"] + "/ack",
                       "body": {"stage": "dismissed"}}
                dismissed = await bridge.execute(ack)
                assert dismissed[0] == 200
                earlier = await bridge.execute({**ack, "body": {"stage": "received"}})
                assert earlier[0] == 200 and earlier[1]["stage"] == "dismissed"
                deleted = await bridge.execute({**command, "body": rule(
                    version=2, activation="deleted-activation", enabled=False, deleted=True).model_dump()})
                assert deleted[0] == 200 and deleted[1]["rule"]["deleted"]
                stale = await bridge.execute(command)
                assert stale[0] == 409
                assert app.state.store.get_rule("rule-1")["deleted"]
                with sqlite3.connect(settings.database) as database:
                    assert database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
                # Even a core configured for TEST cannot be remotely triggered.
                blocked = await bridge.execute({"method": "POST", "path": "/v1/test/trigger",
                                                "body": {"rule_id": "rule-1"}})
                assert blocked[0] == 400
        asyncio.run(exercise())


def test_lost_receipt_retries_completion_before_claiming_more_work(tmp_path, clock):
    app = create_app(relay_settings(tmp_path), clock=clock, start_workers=False)
    with TestClient(app):
        bridge = app.state.runtime.relay
        calls = []
        completes = []
        claimed = False

        def remote(request):
            nonlocal claimed
            assert request.headers["authorization"] == "Bearer " + PC_TOKEN
            assert request.headers["oai-sites-authorization"] == "Bearer " + SITE_TOKEN
            assert TOKEN not in str(request.headers)
            calls.append(request.url.path)
            body = json.loads(request.content)
            assert body["owner_id"] == bridge.owner_id
            if request.url.path == "/relay/heartbeat":
                assert body["device_id"] == "unit-device" and body["health"]["monitoring"] is False
                return httpx.Response(200, json={"accepted": True})
            if request.url.path == "/relay/claim":
                command = None if claimed else {"id": "command-1", "lease_token": "lease-1", "method": "PUT",
                                               "path": "/v1/rules/rule-1", "body": rule(enabled=False).model_dump()}
                claimed = True
                return httpx.Response(200, json={"command": command})
            completes.append(body)
            return httpx.Response(503 if len(completes) == 1 else 200, json={"accepted": True})

        async def exercise():
            async with httpx.AsyncClient(base_url="https://relay.chatgpt.site", transport=httpx.MockTransport(remote),
                                         headers={"Authorization": "Bearer " + PC_TOKEN,
                                                  "OAI-Sites-Authorization": "Bearer " + SITE_TOKEN},
                                         follow_redirects=False) as cloud, httpx.AsyncClient(
                base_url="http://stocksleep-core", transport=httpx.ASGITransport(app=app),
                headers={"Authorization": "Bearer " + TOKEN}) as core:
                bridge.remote, bridge.core = cloud, core
                await bridge.heartbeat_once()
                with pytest.raises(RelayHTTPError):
                    await bridge.command_once()
                assert bridge._pending is not None
                assert app.state.store.get_rule("rule-1")["enabled"] is False
                await bridge.command_once()
                assert calls == ["/relay/heartbeat", "/relay/claim", "/relay/complete", "/relay/complete", "/relay/claim"]
                assert completes[0] == completes[1]
                assert bridge._pending is None
        asyncio.run(exercise())


def test_cancel_stops_owned_loops_and_failures_do_not_log_secret_bodies(tmp_path, clock, caplog):
    app = create_app(relay_settings(tmp_path), clock=clock, start_workers=False)
    with TestClient(app):
        bridge = RelayBridge(app.state.runtime.settings, app, app.state.runtime.health, clock,
                             remote_transport=httpx.MockTransport(lambda request: httpx.Response(
                                 403, json={"detail": "do not log " + SITE_TOKEN})))

        async def exercise():
            task = asyncio.create_task(bridge.run())
            for _ in range(100):
                if bridge.state == "authentication_failed":
                    break
                await asyncio.sleep(0.005)
            assert bridge.state == "authentication_failed"
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert bridge.state == "stopped" and bridge.remote is None and bridge.core is None
        asyncio.run(exercise())
        assert SITE_TOKEN not in caplog.text and PC_TOKEN not in caplog.text and TOKEN not in caplog.text
