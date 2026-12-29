"""Exercise the real authenticated ASGI and relay paths on disposable SQLite files."""
import asyncio
import json
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from conftest import rule, tick
from stocksleep.app import create_app
from stocksleep.models import RuleWrite
from test_relay import TOKEN, relay_settings


PATH = "/v1/devices/unit-device"
HEADERS = {"Authorization": "Bearer " + TOKEN}


def batch(ids):
    return {"night": {"op": "rule_batch", "rule_ids": ids}}


def test_batch_is_authenticated_read_only_and_exact(tmp_path, clock):
    app = create_app(relay_settings(tmp_path, test_mode=True), clock=clock, start_workers=False)
    with TestClient(app) as client:
        store = app.state.store
        store.register_device("synthetic-registration")
        store.write_rule("old", rule(enabled=False, deleted=True))
        store.write_rule("fired", rule())
        store.write_rule("active", rule(target="70"))
        clock.advance()
        store.ingest(tick(clock, "98"), 60_000)
        expected = {r["rule_id"]: r for r in client.get("/v1/rules", headers=HEADERS).json()}
        assert expected["fired"]["triggered"] and expected["old"]["deleted"]
        data = batch(["fired", "unknown", "old", "missing"])
        assert client.put(PATH, json=data).status_code == 401
        assert client.put("/v1/devices/other", json=data, headers=HEADERS).status_code == 403
        with patch.object(store, "rules", side_effect=AssertionError("unexpected full read")):
            response = client.put(PATH, json=data, headers=HEADERS)
            assert response.status_code == 200
            assert response.json()["missing"] == ["unknown", "missing"]
            assert {r["rule_id"]: r for r in response.json()["rules"]} == {
                name: expected[name] for name in ("fired", "old")
            }
            assert client.put(PATH, json=data, headers=HEADERS).json() == response.json()
            assert client.put(PATH, json=batch(["absent"]), headers=HEADERS).json() == {
                "rules": [], "missing": ["absent"]
            }
        for invalid in ([], ["old", "old"], ["x/y"], ["x" * 129], [None], [1], "old",
                        [str(i) for i in range(33)]):
            assert client.put(PATH, json=batch(invalid), headers=HEADERS).status_code == 422
        mixed = {**data, "fcm_token": "do-not-replace"}
        assert client.put(PATH, json=mixed, headers=HEADERS).status_code == 422
        assert store.device_token() == "synthetic-registration"
        assert {r["rule_id"]: r for r in client.get("/v1/rules", headers=HEADERS).json()} == expected


def test_large_rule_lists_fit_relay_in_batches_without_losing_rows(tmp_path, clock):
    app = create_app(relay_settings(tmp_path, test_mode=True), clock=clock, start_workers=False)
    with TestClient(app):
        store = app.state.store
        bridge = app.state.runtime.relay
        ids = [str(i).zfill(128) for i in range(96)]
        body = RuleWrite(symbol="A" * 32, direction="gte", version=2**63 - 1, activation_id="a" * 128,
                         enabled=False, deleted=True, target_price="1" * 128,
                         options={"action": "notify", "hold_seconds": 3600,
                                  "start_at": clock(), "end_at": clock() + 5000,
                                  "volume_multiple": "123456789012.123456789012",
                                  "peer_symbol": "B" * 32, "peer_direction": "rise",
                                  "peer_percent": "123456789012.123456789012"})
        for key in ids:
            store.write_rule(key, body)
        expected = {r["rule_id"]: r for r in app.state.runtime.rule_statuses()}

        async def exercise():
            async with httpx.AsyncClient(base_url="http://stocksleep-core",
                                         transport=httpx.ASGITransport(app=app), headers=HEADERS) as core:
                bridge.core = core
                assert await bridge.execute({"method": "GET", "path": "/v1/rules"}) == (
                    502, {"detail": "Core response too large"})
                found = {}
                for start in range(0, len(ids), 32):
                    page = batch(ids[start:start + 32])
                    assert len(json.dumps(page).encode()) <= 16 * 1024
                    code, result = await bridge.execute({"method": "PUT", "path": PATH, "body": page})
                    assert code == 200 and len(json.dumps(result).encode()) <= 64 * 1024
                    assert result["missing"] == [] and len(result["rules"]) == 32
                    found.update({r["rule_id"]: r for r in result["rules"]})
                assert found == expected

        asyncio.run(exercise())
