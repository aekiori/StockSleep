"""Exercise the PC path without a provider account, handset or network traffic.

The KIS socket and HTTP replies are synthetic and the Firebase SDK send is
intercepted. The actual feed loop, API, database, outbox worker and Admin
message builder run together. No invocation of this file enables the PC server.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import threading
import time
from zoneinfo import ZoneInfo

import httpx
import pytest
from firebase_admin import messaging

from stocksleep import kis
from stocksleep.app import create_app
from stocksleep.config import Settings
from stocksleep.kis_catalog import KisCatalog
from stocksleep.relay import RelayBridge
from stocksleep.sender import FirebaseSender


class MarketSocketFixture:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def send(self, data):
        message = json.loads(data)
        header = message["header"]
        subscription = message["body"]["input"]
        assert header["approval_key"] == "fixture-approval"
        assert subscription == {"tr_id": "HDFSCNT0", "tr_key": "DNASAAPL"}
        self.requests.append(header["tr_type"])
        verb = {"1": "SUBSCRIBE", "2": "UNSUBSCRIBE"}[header["tr_type"]]
        self.queue.put_nowait(json.dumps({
            "header": {**subscription, "encrypt": "N"},
            "body": {"rt_cd": "0", "msg1": verb + " SUCCESS"},
        }))

    async def recv(self):
        return await self.queue.get()

    def price(self, at, price, cumulative):
        date = datetime.fromtimestamp(at / 1000, ZoneInfo("America/New_York"))
        korean = date.astimezone(ZoneInfo("Asia/Seoul"))
        fields = [
            "DNASAAPL", "AAPL", "4", date.strftime("%Y%m%d"), date.strftime("%Y%m%d"),
            date.strftime("%H%M%S"), korean.strftime("%Y%m%d"), korean.strftime("%H%M%S"),
            "100", "103", "100", price, "2", "3", "3", "0", "0", "0", "0",
            "100", str(cumulative), "0", "0", "0", "0", "2",
        ]
        self.queue.put_nowait("0|HDFSCNT0|001|" + "^".join(fields))


async def until(condition):
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.005)


def test_kis_frame_to_admin_message_and_dismissal(tmp_path, clock, monkeypatch):
    """Set a deliberately long poll. The second print must wake the sender."""
    def approve(request):
        assert request.method == "POST" and str(request.url) == kis.APPROVAL_URL
        return httpx.Response(200, json={"approval_key": "fixture-approval"})

    async def exercise(marker):
        ws = MarketSocketFixture()
        monkeypatch.setattr(kis, "_PinnedConnection", lambda *args, **kwargs: ws)
        settings = Settings(
            device_id="unit", device_token="offline-test-pairing-for-market-delivery",
            database=tmp_path / "pc.sqlite3", live_enabled=True, provider="kis",
            kis_app_key="fixture-key", kis_app_secret="fixture-secret", kis_allow_unencrypted_ws=True,
            firebase_service_account=marker, max_trade_age_seconds=5, outbox_poll_seconds=30,
        )
        sent = []

        def capture(message, *, app):
            sent.append((message, time.perf_counter_ns()))
            return "fixture-accepted"

        monkeypatch.setattr(messaging, "send", capture)
        sender = FirebaseSender.__new__(FirebaseSender)
        sender._app, sender.ready = object(), True
        monkeypatch.setattr(sender, "close", lambda: None)
        async with httpx.AsyncClient(transport=httpx.MockTransport(approve)) as provider:
            catalog = KisCatalog(clock, client=provider)
            catalog.assets = {"AAPL": {"symbol": "AAPL", "name": "Fixture", "english": "Fixture",
                                       "tr_key": "DNASAAPL", "exchange": "NASDAQ", "currency": "USD"}}
            catalog.assets_fetched_at = clock()
            app = create_app(settings, clock=clock, sender=sender, catalog=catalog)
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://pc-fixture",
                headers={"Authorization": "Bearer " + settings.device_token},
            ) as client:
                runtime = app.state.runtime
                bridge = RelayBridge(settings, app, runtime.health, clock)
                bridge.core = client
                await until(lambda: runtime.dispatcher.last_checked_at is not None)
                assert isinstance(runtime.feed, kis.KisFeed)
                assert not runtime.health()["monitoring"]

                async def relay(method, path, body):
                    status, response = await bridge.execute({"method": method, "path": path, "body": body})
                    assert status == 200, response
                    return response

                await relay("PUT", "/v1/devices/unit", {"fcm_token": "fixture-target"})
                rule = {"symbol": "AAPL", "direction": "rise", "window_minutes": 5,
                        "change_percent": "3.00", "activation_id": "arm-1", "version": 1,
                        "enabled": True, "deleted": False, "currency": "USD"}
                registered = await relay("PUT", "/v1/rules/rise-1", rule)
                assert registered["instrument_validated"] and not registered["monitoring"]
                await until(lambda: runtime.feed.state == "subscribed")
                assert ws.requests == ["1"]
                ws.price(clock.advance(1000), "100.0000", 100)
                await until(lambda: runtime.feed.ready_for("AAPL"))
                assert runtime.health()["monitoring"] and not sent
                start = time.perf_counter_ns()
                ws.price(clock.advance(1000), "103.0000", 200)
                await until(lambda: app.state.store.outbox_summary()["counts"] == {"accepted": 1})
                assert len(sent) == 1
                message, arrived = sent[0]
                assert message.android.priority == "high"
                assert message.android.ttl == timedelta(seconds=300)
                assert message.token == "fixture-target"
                data = message.data
                assert data["is_test"] == "false"  # Synthetic inputs exercised the LIVE wire format.
                assert data["reference_price"] == "100.0000" and data["trigger_price"] == "103.0000"
                assert data["change_percent"] == "3.00" and data["window_minutes"] == "5"
                assert int(data["market_event_time"]) - int(data["reference_market_event_time"]) == 1000
                assert "target_price" not in data
                retry = await relay("PUT", "/v1/rules/rise-1", rule)
                assert not retry["rule"]["enabled"] and retry["rule"]["triggered_event_id"] == data["event_id"]
                ack = await relay("POST", "/v1/events/" + data["event_id"] + "/ack", {"stage": "dismissed"})
                assert ack["stage"] == "dismissed" and not runtime.health()["monitoring"]
                print(json.dumps({"fixture": "synthetic_kis_to_mock_sdk", "poll_seconds": 30,
                                  "enqueue_frame_to_mock_send_ms": round((arrived - start) / 1e6, 3),
                                  "rule": rule, "data": data, "ack": ack["stage"]}))
            assert app.state.store.on_events_committed is None

    # Only the real settings validator sees the path. The injected sender
    # never reads a certificate or initializes a Firebase app.
    with tempfile.TemporaryDirectory() as directory:
        marker = Path(directory) / "not-a-credential.json"
        marker.write_text("{}", encoding="utf-8")
        asyncio.run(exercise(marker))


@pytest.mark.parametrize("notify", [True, False])
def test_background_commit_wakes_worker_and_missed_wake_still_polls(tmp_path, clock, notify):
    from conftest import RecordingSender, rule, tick

    async def exercise():
        sender = RecordingSender()
        settings = Settings(device_id="unit", device_token="offline-test-pairing-for-market-delivery",
                            test_mode=True, database=tmp_path / "offline.db",
                            outbox_poll_seconds=30 if notify else 0.2)
        app = create_app(settings, clock=clock, sender=sender)
        async with app.router.lifespan_context(app):
            store, runtime = app.state.store, app.state.runtime
            store.register_device("fixture-device")
            store.write_rule("fixed", rule())
            await until(lambda: runtime.dispatcher.last_checked_at is not None)
            main_thread = threading.get_ident()
            if not notify:
                store.on_events_committed = None

            def commit():
                assert threading.get_ident() != main_thread
                return store.ingest(tick(clock, "99"), 60000)

            events = await asyncio.to_thread(commit)
            await until(lambda: len(sender.messages) > 0)
            assert [item["event_id"] for item in sender.messages] == [events[0]["event_id"]]
            assert not store.get_rule("fixed")["enabled"]
        assert store.on_events_committed is None

    asyncio.run(exercise())


def test_accelerated_regular_session_with_sparse_prints_and_close(store, clock):
    """Advance exchange time only. This does not establish overnight uptime.

    Exercise KIS frame admission, window eviction, the closing print, the
    300-second delivery lifetime and overnight separation. Subscription,
    reference directory refresh and sender readiness are supplied fixtures.
    """
    from stocksleep.models import RuleWrite

    async def exercise():
        clock.value = int(datetime(2026, 10, 2, 9, 30, tzinfo=ZoneInfo("America/New_York")).timestamp()) * 1000
        start = clock()
        store.write_rule("watch", RuleWrite(symbol="AAPL", direction="rise", change_percent="3",
                                            window_minutes=5, version=1, activation_id="a", enabled=True))
        store.write_rule("overnight", RuleWrite(symbol="AAPL", direction="fall", change_percent="10",
                                                window_minutes=390, version=1, activation_id="b", enabled=True))
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda _: pytest.fail("No external calls in accelerated session"))) as client:
            catalog = KisCatalog(clock, client)
            catalog.assets = {"AAPL": {"tr_key": "DNASAAPL"}}
            feed = kis.KisFeed(Settings(max_trade_age_seconds=5, provider="kis"), store, catalog, lambda: True, clock)
            ws = MarketSocketFixture()
            feed.connected = True
            await feed._change(ws, "fixture-approval", "AAPL", "DNASAAPL", True)
            for minute in range(391):
                clock.value = start + 60000 * minute
                if minute % 5 == 0:
                    catalog.assets_fetched_at = clock()
                # An earlier low must drop out of the rolling window.
                price = "103" if minute == 390 else "100" if minute == 385 else "101"
                ws.price(clock(), price, 100 * (minute + 1))
                await feed._receive(ws)
                if minute % 30 == 0:
                    store.maintain()
            assert feed.ready_for("AAPL")
            assert store.outbox_summary()["counts"] == {"pending": 1}
            event = store.claim_delivery(limit=1)[0]["event"]
            assert event["reference_market_event_time"] == start + 385 * 60000
            assert event["market_event_time"] == start + 390 * 60000
            assert event["expires_at"] - event["detected_at"] == 300000
            ws.price(clock.advance(1000), "80", 39200)
            await feed._receive(ws)
            assert not feed.ready_for("AAPL")
            assert feed.rejections["outside_regular_session"] == 1
            clock.advance(299000)
            store.maintain()
            assert store.outbox_summary()["counts"] == {"expired": 1}
            assert store.get_rule("overnight")["enabled"]
            feed._disconnect()
            clock.value = start + 3 * 86400000  # Following Monday at the open.
            catalog.assets_fetched_at = clock()
            feed.connected = True
            feed.last_message_at = None
            await feed._change(ws, "fixture-approval", "AAPL", "DNASAAPL", True)
            ws.price(clock(), "80", 100)
            await feed._receive(ws)
            assert feed.ready_for("AAPL") and store.get_rule("overnight")["enabled"]
            assert store.outbox_summary()["counts"] == {"expired": 1}
            print(json.dumps({"fixture": "accelerated_session", "minutes": 390, "prints_in_session": 391,
                              "trigger_at_exact_close": True, "post_close_rejected": True,
                              "monday_first_print_rebased": True, "real_elapsed_overnight": False}))

    asyncio.run(exercise())
