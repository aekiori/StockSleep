from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from stocksleep.app import create_app
from stocksleep.config import Settings
from stocksleep.models import RuleWrite
from stocksleep.provider import AlpacaCatalog, AlpacaFeed, ProviderError, calendar_sessions, conditions_eligible, epoch_ms, timestamp_ns
from stocksleep.sender import SendError

from conftest import RecordingSender, rule


ASSET = {"symbol": "AAPL", "name": "Apple Inc.", "exchange": "NASDAQ", "class": "us_equity",
         "status": "active", "tradable": True}


def timestamp(milliseconds, fraction_ns=0):
    instant = datetime.fromtimestamp(milliseconds // 1000, timezone.utc)
    return instant.strftime("%Y-%m-%dT%H:%M:%S") + f".{milliseconds % 1000 * 1_000_000 + fraction_ns:09d}Z"


def trade(clock, *, at=None, price="99", identity=10, conditions=None, kind="t"):
    return {"T": kind, "S": "AAPL", "x": "V", "i": identity, "p": Decimal(price), "s": 100,
            "c": ["@"] if conditions is None else conditions, "z": "C", "t": timestamp(clock() if at is None else at)}


def make_feed(store, clock):
    settings = Settings(device_id=store.device_id, device_token="fixture-token-longer-than-32-characters", database=store.database,
                        live_enabled=True, alpaca_key_id="unit-key", alpaca_secret_key="unit-secret", alpaca_feed="iex",
                        max_trade_age_seconds=5, max_event_age_seconds=120)
    catalog = AlpacaCatalog(settings, clock, httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500))))
    catalog.assets = {"AAPL": ASSET.copy()}
    catalog.assets_fetched_at = clock()
    day = datetime.fromtimestamp(clock() // 1000, timezone.utc).date()
    catalog.sessions = calendar_sessions([{"date": day.isoformat(), "open": "09:30", "close": "16:00"}])
    catalog.calendar_start, catalog.calendar_end = day - timedelta(days=1), day + timedelta(days=7)
    catalog.calendar_fetched_at = clock()
    feed = AlpacaFeed(settings, store, catalog, lambda: True, clock)
    feed.authenticated, feed.subscribed = True, {"AAPL"}
    feed.stream_epoch_ms = clock() - 20_000
    feed.last_transport_at = clock()
    return feed


def test_rfc3339_nanoseconds_and_offsets_preserve_order(clock):
    assert timestamp_ns("2026-10-02T15:00:00.123456789Z") == clock() * 1_000_000 + 123_456_789
    assert timestamp_ns("2026-10-02T11:00:00.123456789-04:00") == timestamp_ns("2026-10-02T15:00:00.123456789Z")
    assert timestamp_ns("2026-10-02T15:00:00.000000002Z") > timestamp_ns("2026-10-02T15:00:00.000000001Z")
    with pytest.raises(ValueError):
        timestamp_ns("2026-10-02T15:00:00")


def test_actual_calendar_handles_dst_holiday_and_early_close():
    sessions = calendar_sessions([
        {"date": "2026-01-02", "open": "09:30", "close": "16:00"},
        {"date": "2026-07-02", "open": "09:30", "close": "13:00"},
    ])
    assert sessions[date(2026, 1, 2)].opens_at == epoch_ms(datetime(2026, 1, 2, 14, 30, tzinfo=timezone.utc))
    assert sessions[date(2026, 7, 2)].opens_at == epoch_ms(datetime(2026, 7, 2, 13, 30, tzinfo=timezone.utc))
    assert sessions[date(2026, 7, 2)].closes_at == epoch_ms(datetime(2026, 7, 2, 17, 0, tzinfo=timezone.utc))
    assert date(2026, 7, 3) not in sessions


@pytest.mark.parametrize("tape,conditions,eligible", [
    ("A", [" "], True), ("B", [" ", "F"], True), ("C", ["@", "F"], True),
    ("C", ["B"], True), ("A", ["B"], False), ("C", ["@", "I"], False),
    ("C", ["T"], False), ("C", ["Z"], False), ("C", ["P"], False),
    ("C", ["9"], False), ("O", ["@"], False), ("C", ["UNKNOWN"], False),
    ("C", [], False), ("C", "@", False), ("A", ["@"], False),
])
def test_condition_rules_are_tape_specific_and_strictest_wins(tape, conditions, eligible):
    assert conditions_eligible(tape, conditions) is eligible


def test_rest_catalog_filters_supported_active_tradable_assets_and_uses_calendar(clock, tmp_path):
    requests = []

    def response(request):
        requests.append((request.url.path, dict(request.url.params)))
        assert request.headers["APCA-API-KEY-ID"] == "unit-key"
        if request.url.path == "/v2/assets":
            return httpx.Response(200, json=[ASSET, {**ASSET, "symbol": "OTC", "exchange": "OTC"},
                                           {**ASSET, "symbol": "INACTIVE", "status": "inactive"},
                                           {**ASSET, "symbol": "NO", "tradable": False},
                                           {**ASSET, "symbol": "BTC", "class": "crypto"}])
        return httpx.Response(200, json=[{"date": "2026-10-02", "open": "09:30", "close": "13:00"}])

    settings = Settings(device_id="unit", device_token="unit-token-at-least-32-characters", database=tmp_path / "catalog.db",
                        alpaca_key_id="unit-key", alpaca_secret_key="unit-secret")
    catalog = AlpacaCatalog(settings, clock, httpx.AsyncClient(transport=httpx.MockTransport(response)))

    async def verify():
        instruments = await catalog.search("apple")
        assert instruments == [{"symbol": "AAPL", "name": "Apple Inc.", "exchange": "NASDAQ", "currency": "USD"}]
        assert await catalog.validate_instrument("AAPL") is True
        with pytest.raises(ProviderError, match="unsupported"):
            await catalog.validate_instrument("OTC")
        await catalog.ensure_calendar()
        assert catalog.regular_session(clock()) is True
        assert catalog.regular_session(epoch_ms(datetime(2026, 10, 2, 17, 0, tzinfo=timezone.utc))) is True
        assert catalog.regular_session(epoch_ms(datetime(2026, 10, 2, 17, 0, 0, 1000, tzinfo=timezone.utc))) is False
        assert catalog.calendar_known(clock()) is True
        clock.advance(3_600_001)
        assert catalog.calendar_known(clock()) is False
        await catalog.client.aclose()

    asyncio.run(verify())
    assert requests[0] == ("/v2/assets", {"status": "active", "asset_class": "us_equity"})
    assert requests[1][0] == "/v2/calendar" and "start" in requests[1][1] and "end" in requests[1][1]


def test_decode_uses_decimal_and_first_live_print_can_trigger_without_last_price_poll(store, clock):
    store.write_rule("a", rule(target="99.123456789123456789"))
    feed = make_feed(store, clock)
    raw = '[{"T":"t","S":"AAPL","x":"V","i":10,"p":99.123456789123456789,"s":100,"c":["@"],"z":"C","t":"2026-10-02T15:00:00Z"}]'
    message = feed.decode(raw)[0]
    assert message["p"] == Decimal("99.123456789123456789")
    assert feed.ready_for("AAPL") is False
    events = feed.process_message(message)
    assert len(events) == 1 and events[0]["is_test"] is False
    assert events[0]["trigger_price"] == "99.123456789123456789"
    assert events[0]["expires_at"] - events[0]["detected_at"] == 120_000
    assert feed.ready_for("AAPL") is True
    assert feed.status()["coverage"] == "IEX exchange only"
    assert store.feed_symbols() == {"AAPL"} and store.active_symbols() == set()


@pytest.mark.parametrize("failure", ["transport", "calendar", "asset", "subscription", "delivery", "stale", "future", "reconnect", "condition"])
def test_live_feed_failures_do_not_emit(store, clock, failure):
    store.write_rule("a", rule())
    feed = make_feed(store, clock)
    message = trade(clock)
    if failure == "transport":
        feed.last_transport_at = clock() - 28_000
    elif failure == "calendar":
        feed.catalog.calendar_fetched_at = clock() - 3_600_001
    elif failure == "asset":
        feed.catalog.assets.clear()
    elif failure == "subscription":
        feed.subscribed.clear()
    elif failure == "delivery":
        feed.delivery_ready = lambda: False
    elif failure == "stale":
        message["t"] = timestamp(clock() - 5001)
    elif failure == "future":
        message["t"] = timestamp(clock() + 1001)
    elif failure == "reconnect":
        feed.stream_epoch_ms = clock()
        message["t"] = timestamp(clock() - 1)
    elif failure == "condition":
        message["c"] = ["@", "I"]
    assert feed.process_message(message) == []
    assert store.get_rule("a")["enabled"] is True
    assert store.outbox_summary()["counts"] == {}
    assert sum(feed.rejections.values()) >= 1


def test_trade_before_activation_registration_is_not_triggered_even_when_fresh(store, clock):
    before = clock()
    clock.advance()
    store.write_rule("a", rule())
    feed = make_feed(store, clock)
    assert feed.process_message(trade(clock, at=before)) == []
    assert store.get_rule("a")["enabled"] is True
    assert len(feed.process_message(trade(clock, identity=11))) == 1


def test_pre_postmarket_prints_and_future_float_parse_are_rejected(store, clock):
    clock.value = epoch_ms(datetime(2026, 10, 2, 13, 29, 59, tzinfo=timezone.utc))
    store.write_rule("a", rule())
    feed = make_feed(store, clock)
    assert feed.process_message(trade(clock)) == []
    assert feed.rejections["outside_regular_session"] == 1
    clock.value = epoch_ms(datetime(2026, 10, 2, 20, 0, 0, 1000, tzinfo=timezone.utc))
    feed.catalog.assets_fetched_at = feed.catalog.calendar_fetched_at = clock()
    feed.last_transport_at = clock()
    assert feed.process_message(trade(clock, identity=11)) == []
    assert feed.rejections["outside_regular_session"] == 2
    clock.value = epoch_ms(datetime(2026, 10, 2, 15, 0, tzinfo=timezone.utc))
    feed.catalog.assets_fetched_at = feed.catalog.calendar_fetched_at = feed.last_transport_at = clock()
    message = trade(clock, identity=12)
    message["p"] = 99.01
    assert feed.process_message(message) == []
    assert feed.rejections["malformed_message"] == 1


@pytest.mark.parametrize("kind", ["c", "x"])
def test_correction_cancel_preserves_fired_evidence_blocks_resend_and_is_not_new_trigger(store, clock, kind):
    store.write_rule("a", rule())
    feed = make_feed(store, clock)
    event = feed.process_message(trade(clock))[0]
    corrected = {"T": kind, "S": "AAPL", "x": "V", "t": timestamp(clock()), "oi": 10, "ci": 11, "i": 10}
    assert feed.process_message(corrected) == []
    evidence = store.event(event["event_id"])
    assert evidence["source_retracted_at"] == clock()
    assert evidence["retraction_kind"] == ("corrected" if kind == "c" else "cancelled")
    assert store.outbox_summary()["counts"] == {"retracted": 1}
    assert store.get_rule("a")["triggered"] is True and store.get_rule("a")["enabled"] is False
    with sqlite3.connect(store.database) as conn:
        row = conn.execute("SELECT kind,details_json FROM source_changes").fetchone()
        assert row[0] == ("corrected" if kind == "c" else "cancelled")
        assert json.loads(row[1])["T"] == kind
    store.write_rule("a", rule(version=2, activation="new"))
    assert feed.process_message(trade(clock, identity=11 if kind == "c" else 10)) == []
    assert store.get_rule("a")["enabled"] is True


def test_out_of_order_stream_print_cannot_trigger_and_transport_ping_does_not_prove_trade_freshness(store, clock):
    store.write_rule("a", rule())
    feed = make_feed(store, clock)
    assert feed.process_message(trade(clock, price="101")) == []
    older = trade(clock, price="90", identity=11)
    older["t"] = timestamp(clock(), fraction_ns=1)
    newer = trade(clock, price="101", identity=12)
    newer["t"] = timestamp(clock(), fraction_ns=2)
    assert feed.process_message(newer) == []
    assert feed.process_message(older) == []
    clock.advance(5001)
    feed.last_transport_at = clock()
    assert feed.transport_ready() is True and feed.ready_for("AAPL") is False
    assert feed.status()["symbols"]["AAPL"]["state"] == "no_recent_eligible_trade"


def test_subscription_wait_preserves_trades_from_other_subscribed_symbols(store, clock):
    store.write_rule("a", rule())
    feed = make_feed(store, clock)

    class Websocket:
        def __init__(self):
            self.frames = [
                '[{"T":"t","S":"AAPL","x":"V","i":10,"p":99.0,"s":100,"c":["@"],"z":"C","t":"2026-10-02T15:00:00Z"}]',
                '[{"T":"subscription","trades":["AAPL","TSLA"]}]',
            ]

        async def recv(self):
            return self.frames.pop(0)

    asyncio.run(feed._confirmed(Websocket(), "subscription"))
    assert store.get_rule("a")["triggered"] is True
    assert feed.subscribed == {"AAPL", "TSLA"}


def test_provider_error_response_does_not_expose_body_or_credential(clock, tmp_path):
    settings = Settings(device_id="unit", device_token="unit-token-longer-than-32-characters", database=tmp_path / "state.db",
                        alpaca_key_id="unit-key", alpaca_secret_key="unit-secret")
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(403, text="unit-secret sensitive provider body")))
    catalog = AlpacaCatalog(settings, clock, client)
    with pytest.raises(ProviderError) as raised:
        asyncio.run(catalog.search("AAPL"))
    assert str(raised.value) == "alpaca_rest_http_403"
    asyncio.run(client.aclose())


@pytest.mark.parametrize("cause", ["sparse", "resubscribe", "transport", "delivery", "stale"])
def test_alpaca_movement_continuity_is_distinct_from_lack_of_recent_trades(store, clock, cause):
    store.write_rule("rise", RuleWrite(symbol="AAPL", direction="rise", change_percent="3", window_minutes=5,
                                       version=1, activation_id="rising", enabled=True))
    feed = make_feed(store, clock)
    assert feed.process_message(trade(clock, price="100")) == []
    if cause == "resubscribe":
        feed._apply_subscription([{"T": "subscription", "trades": []}])
        feed._apply_subscription([{"T": "subscription", "trades": ["AAPL"]}])
    elif cause == "delivery":
        feed.delivery_ready = lambda: False
        assert feed.process_message(trade(clock, identity=11)) == []
        feed.delivery_ready = lambda: True
    elif cause == "transport":
        feed.authenticated = False
        assert feed.process_message(trade(clock, identity=11)) == []
        feed.authenticated = True
    elif cause == "stale":
        assert feed.process_message(trade(clock, at=clock() - 6000, identity=11)) == []
    clock.advance(120_000)
    feed.last_transport_at = clock()
    assert not feed.ready_for("AAPL")
    events = feed.process_message(trade(clock, price="103", identity=12))
    if cause == "sparse":
        assert len(events) == 1 and events[0]["reference_price"] == "100"
    else:
        assert events == []
        event, = feed.process_message(trade(clock, price="107", identity=13))
        assert event["reference_price"] == "103"


def test_normal_personal_policy_reaches_the_real_adapter_event_payload(store, clock):
    store.write_rule("a", rule())
    feed = make_feed(store, clock)
    feed.settings = replace(feed.settings, max_event_age_seconds=Settings().max_event_age_seconds)
    event = feed.process_message(trade(clock))[0]
    assert event["expires_at"] - event["detected_at"] == 300_000
    assert event["is_test"] is False
    assert feed.settings.max_trade_age_seconds == 5


def test_live_ingress_and_delivery_recover_after_failed_event_has_expired(store, clock):
    from stocksleep.app import Runtime

    class FirebaseShapeSender(RecordingSender):
        kind = "firebase_admin"  # Explicit readiness test double, no network.
        fail = True

        async def send(self, event, token, now_ms):
            if self.fail:
                raise SendError("fcm_PermissionDeniedError")
            return await super().send(event, token, now_ms)

    store.write_rule("a", rule())
    store.register_device("fixture-token")
    feed = make_feed(store, clock)
    settings = replace(feed.settings, max_event_age_seconds=1)
    sender = FirebaseShapeSender()
    runtime = Runtime(settings, store, sender, feed.catalog, clock)
    runtime.outbox_state = "running"
    runtime.feed = feed
    feed.settings = settings
    feed.delivery_ready = runtime.delivery_can_attempt
    failed_event = feed.process_message(trade(clock))[0]
    assert asyncio.run(runtime.dispatcher.dispatch_once()) == 0
    assert runtime.delivery_ready() is False
    clock.advance(1001)
    assert asyncio.run(runtime.dispatcher.dispatch_once()) == 0
    assert store.outbox_summary()["counts"] == {"expired": 1}
    assert runtime.delivery_ready() is False and runtime.delivery_can_attempt() is True
    store.write_rule("a", rule(version=2, activation="new-activation"))
    assert runtime.monitoring(store.get_rule("a")) is False
    # A new qualifying live-source fixture still persists its event while the
    # public health is degraded; recovery doesn't require a disabled test route.
    recovery_event = feed.process_message(trade(clock, identity=11))[0]
    assert recovery_event["event_id"] != failed_event["event_id"]
    sender.fail = False
    assert asyncio.run(runtime.dispatcher.dispatch_once()) == 1
    assert runtime.delivery_ready() is True
    assert store.outbox_summary()["counts"] == {"expired": 1, "accepted": 1}
    assert sender.messages[0]["event_id"] == recovery_event["event_id"]
