"""Protocol fixtures only. No KIS approval, quote, account or Firebase network call."""

import asyncio
import json
import logging
import sqlite3
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from stocksleep import kis
from stocksleep.app import Runtime
from stocksleep.config import Settings
from stocksleep.kis import KisFeed
from stocksleep.kis_catalog import KisCatalog
from stocksleep.kis_protocol import parse_print, records
from stocksleep.models import RuleWrite
from stocksleep.provider import NEW_YORK, ProviderError, epoch_ms

from conftest import RecordingSender, rule


PING = '{"header":{"tr_id":"PINGPONG"}}'
KEY = "DNASAAPL"
APPROVAL = "fixture-ws-approval"
APP_KEY = "fixture-http-key"
SECRET = "fixture-http-secret"


def ack(key=KEY, msg="SUBSCRIBE SUCCESS", code="0", channel="HDFSCNT0", encrypt="N"):
    return json.dumps({"header": {"tr_id": channel, "tr_key": key, "encrypt": encrypt},
                       "body": {"rt_cd": code, "msg1": msg}})


def fields(ms, price="100", total=1000, size=10, key=KEY, symbol="AAPL", market="2"):
    local = datetime.fromtimestamp(ms // 1000, NEW_YORK)
    korean = local.astimezone(ZoneInfo("Asia/Seoul"))
    return [key, symbol, "4", local.strftime("%Y%m%d"), local.strftime("%Y%m%d"), local.strftime("%H%M%S"),
            korean.strftime("%Y%m%d"), korean.strftime("%H%M%S"),
            "1", "999", "0.01", price, "2", "0", "0", "50", "150", "123", "234",
            str(size), str(total), "10000", "11", "12", "42", market]


def frame(*rows):
    return "0|HDFSCNT0|%03d|" % len(rows) + "^".join("^".join(row) for row in rows)


def movement():
    return RuleWrite(symbol="AAPL", direction="rise", window_minutes=5, change_percent="3",
                     version=1, activation_id="rise-1", enabled=True)


class Socket:
    """In-memory transport boundary. A drained script waits until cancelled."""

    def __init__(self, *messages):
        self.frames = asyncio.Queue()
        for message in messages:
            self.frames.put_nowait(message)
        self.sent, self.pongs = [], []
        self.closed = False

    async def send(self, value):
        self.sent.append(json.loads(value))

    async def recv(self):
        message = await self.frames.get()
        if isinstance(message, BaseException):
            raise message
        return message

    async def pong(self, payload):
        self.pongs.append(payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True


def create_feed(store, clock, handler=None, *, subscribed=True):
    settings = Settings(device_id=store.device_id, database=store.database, provider="kis",
                        kis_app_key=APP_KEY, kis_app_secret=SECRET, kis_allow_unencrypted_ws=True,
                        live_enabled=True, max_trade_age_seconds=5)
    transport = httpx.MockTransport(handler or (lambda request: pytest.fail("Unexpected HTTP call")))
    catalog = KisCatalog(clock, httpx.AsyncClient(transport=transport, trust_env=False))
    catalog.assets = {"AAPL": {"tr_key": KEY}, "IBM": {"tr_key": "DNYSIBM"}}
    catalog.assets_fetched_at = clock()
    feed = KisFeed(settings, store, catalog, lambda: True, clock)
    if subscribed:
        feed.connected = True
        feed.last_message_at = clock()
        feed.subscribed = {"AAPL": KEY}
        feed.subscribed_at = {"AAPL": clock() - 20_000}
    return feed


@pytest.mark.parametrize("broken", [
    "1|HDFSCNT0|001|encrypted", "0|HDFSASP0|001|wrong", "0|HDFSCNT0|001|incomplete",
    "0|HDFSCNT0|000|", "0|HDFSCNT0|x|x", "0|HDFSCNT0|001|x|y",
])
def test_invalid_data_frame_closes_the_stream(broken):
    with pytest.raises(ProviderError):
        records(broken)


@pytest.mark.parametrize("index,value,reason", [
    (0, "DNYSAAPL", "unconfirmed_instrument"), (0, "RBAQAAPL", "invalid_instrument"),
    (1, "TSLA", "invalid_instrument"), (3, "20261001", "invalid_trade_time"),
    (4, "20261003", "invalid_trade_time"), (5, "256000", "invalid_trade_time"),
    (6, "20261002", "invalid_trade_time"), (7, "123456", "invalid_trade_time"),
    (11, "0", "invalid_price"), (11, "NaN", "invalid_price"), (11, "1e2", "invalid_price"),
    (19, "0", "invalid_volume"), (19, "-10", "invalid_volume"), (20, "9", "invalid_volume"),
    (20, "1.2", "invalid_volume"), (25, "1", "non_regular_market_type"),
    (25, "3", "non_regular_market_type"), (25, "unknown", "non_regular_market_type"),
])
def test_only_verified_identity_regular_trade_and_positive_volume(store, clock, index, value, reason):
    store.write_rule("watched", rule())
    feed = create_feed(store, clock)
    data = fields(clock())
    data[index] = value
    assert feed.process_frame(frame(data)) == []
    assert feed.rejections[reason] == 1 and store.outbox_summary()["counts"] == {}
    assert not feed.ready_for("AAPL")


def test_trade_time_anchors_korea_rollover_and_six_digit_dates(clock):
    data = fields(clock())
    assert data[3:8] == ["20261002", "20261002", "110000", "20261003", "000000"]
    data[4], data[6] = data[4][2:], data[6][2:]
    assert parse_print(data).tick.market_time_ms == clock()


def test_distinct_same_second_execs_decimal_order_and_source_persistence(store, clock):
    store.write_rule("a", rule(target="99.123456789123456789"))
    feed = create_feed(store, clock)
    assert feed.process_frame(frame(fields(clock(), "99.123456789123456790"))) == []
    assert feed.ready_for("AAPL")
    for total in [1000, 990]:
        assert feed.process_frame(frame(fields(clock(), "90", total))) == []
    assert feed.process_frame(frame(fields(clock() - 1000, "90", 1010))) == []
    assert feed.rejections == {"duplicate_or_reversed_volume": 2, "out_of_order": 1}
    result, = feed.process_frame(frame(fields(clock(), "99.123456789123456789", 1010),
                                       fields(clock(), "90", 1020)) + "^")
    assert result["trigger_price"] == "99.123456789123456789"
    assert result["market_event_time"] == clock()
    assert result["expires_at"] == clock() + 300_000 and not result["is_test"]
    with sqlite3.connect(store.database) as conn:
        assert conn.execute("SELECT source,trade_key FROM events").fetchone() == (
            "kis:HDFSCNT0", "20261002:DNASAAPL:1010")
        assert conn.execute("SELECT COUNT(*) FROM observed_trades").fetchone() == (3,)
    store.initialize()
    assert store.outbox_summary()["counts"] == {"pending": 1}
    store.write_rule("a", rule(activation="rearm", version=2))
    restarted = create_feed(store, clock)
    assert restarted.process_frame(frame(fields(clock(), "90", 1010))) == []
    assert store.get_rule("a")["enabled"] and store.outbox_summary()["counts"] == {"invalidated": 1}


def test_registration_and_ack_inside_a_second_exclude_ambiguous_prints(store, clock):
    feed = create_feed(store, clock)
    clock.advance(1)
    store.write_rule("fixed", rule())
    assert feed.process_frame(frame(fields(clock()))) == []
    feed.subscribed_at["AAPL"] = clock()
    assert feed.process_frame(frame(fields(clock(), total=1010))) == []
    assert feed.rejections["before_subscription"] == 1
    clock.advance(999)
    assert len(feed.process_frame(frame(fields(clock(), total=1020)))) == 1


@pytest.mark.parametrize("why", ["delivery", "stale", "future", "unknown", "closed", "disconnected", "master"])
def test_health_and_detection_gates(store, clock, why):
    if why in {"closed", "unknown"}:
        clock.value = epoch_ms(datetime.fromisoformat(
            "2026-12-24T18:00:01Z" if why == "closed" else "2028-01-03T15:00:00Z"))
    store.write_rule("fixed", rule())
    feed = create_feed(store, clock)
    at = clock()
    if why == "delivery":
        feed.delivery_ready = lambda: False
    elif why == "stale":
        clock.advance(5001)
    elif why == "future":
        at += 2000
    elif why == "master":
        feed.catalog.assets_fetched_at -= 600_001
    elif why == "disconnected":
        feed.connected = False
    assert feed.process_frame(frame(fields(at))) == []
    assert not feed.ready_for("AAPL") and store.get_rule("fixed")["enabled"]
    assert sum(feed.rejections.values()) == 1


def test_sparse_trades_with_live_pings_keep_user_window_beyond_trade_freshness(store, clock):
    store.write_rule("rise", movement())
    feed = create_feed(store, clock)
    ws = Socket(PING, PING)
    assert feed.process_frame(frame(fields(clock()))) == []
    for _ in range(2):
        clock.advance(60_000)
        asyncio.run(feed._receive(ws))
        assert feed.transport_ready() and not feed.ready_for("AAPL")
        assert feed.status()["symbols"]["AAPL"]["state"] == "no_recent_eligible_trade"
    assert ws.pongs == [PING, PING] and feed.gap_count == 0
    event, = feed.process_frame(frame(fields(clock(), "103", 1010)))
    assert event["reference_price"] == "100" and event["trigger_price"] == "103"
    assert event["market_event_time"] - event["reference_market_event_time"] == 120_000


@pytest.mark.parametrize("gap", ["reconnect", "unsubscribe", "volume", "delivery", "stale", "malformed"])
def test_detectable_gap_retires_old_movement_baseline_only(store, clock, gap):
    store.write_rule("rise", movement())
    feed = create_feed(store, clock)
    assert feed.process_frame(frame(fields(clock()))) == []
    clock.advance()
    if gap == "reconnect":
        feed._disconnect()
        assert not feed.ready_for("AAPL")
        feed.connected = True
        asyncio.run(feed._change(Socket(ack()), APPROVAL, "AAPL", KEY, True))
    elif gap == "unsubscribe":
        asyncio.run(feed._change(Socket(ack(msg="UNSUBSCRIBE SUCCESS")), APPROVAL, "AAPL", KEY, False))
        asyncio.run(feed._change(Socket(ack()), APPROVAL, "AAPL", KEY, True))
    elif gap == "delivery":
        feed.delivery_ready = lambda: False
        assert feed.process_frame(frame(fields(clock(), "103", 1010))) == []
        feed.delivery_ready = lambda: True
    elif gap == "stale":
        assert feed.process_frame(frame(fields(clock() - 7000, "103", 1010))) == []
    elif gap == "malformed":
        assert feed.process_frame(frame(fields(clock(), "NaN", 1010))) == []
    total = 1030 if gap == "volume" else 1010
    assert feed.process_frame(frame(fields(clock(), "103", total))) == []
    if gap != "unsubscribe":
        assert feed.last_gap["ended_at"] == clock() and feed.gap_count == 1
    event, = feed.process_frame(frame(fields(clock(), "107", total + 10)))
    assert event["reference_price"] == "103"


@pytest.mark.parametrize("response", [
    ack(key="DNYSIBM"), ack(msg="UNSUBSCRIBE SUCCESS"), ack(channel="HDFSASP0"),
    ack(code="1", msg=SECRET), ack(encrypt="Y"), ack(msg="SUBSCRIBE FAILURE"),
    ack(msg=""), "{}", '{"header":null}',
])
def test_ack_must_match_tr_id_key_and_action_and_errors_are_sanitized(store, clock, response):
    feed = create_feed(store, clock, subscribed=False)
    with pytest.raises(ProviderError) as raised:
        asyncio.run(feed._change(Socket(response), APPROVAL, "AAPL", KEY, True))
    assert not feed.subscribed and SECRET not in str(raised.value)


def test_ack_timeout_ping_and_interleaved_other_symbol_while_subscribing(store, clock, monkeypatch):
    store.write_rule("a", rule())
    feed = create_feed(store, clock)
    ws = Socket(PING, frame(fields(clock())), ack("DNYSIBM"))
    asyncio.run(feed._change(ws, APPROVAL, "IBM", "DNYSIBM", True))
    assert store.get_rule("a")["triggered"] and ws.pongs == [PING]
    assert feed.subscribed["IBM"] == "DNYSIBM" and not feed.ready_for("IBM")
    monkeypatch.setattr(kis, "ACK_TIMEOUT", 0.01)
    with pytest.raises(ProviderError, match="ack_timeout"):
        asyncio.run(feed._change(Socket(PING), APPROVAL, "IBM", "DNYSIBM", False))


@pytest.mark.parametrize("override", [{"kis_allow_unencrypted_ws": False}, {"kis_allow_unencrypted_ws": "true"},
                                      {"live_enabled": False}, {"test_mode": True}, {"provider": "alpaca"}])
def test_no_approval_request_or_socket_without_explicit_live_acceptance(store, clock, override, monkeypatch):
    feed = create_feed(store, clock, subscribed=False)
    feed.settings = replace(feed.settings, **override)
    monkeypatch.setattr(kis, "_PinnedConnection", lambda *a, **kw: pytest.fail("unexpected socket"))
    with pytest.raises(ProviderError, match="blocked"):
        asyncio.run(feed._connection())


def test_approval_redirect_and_response_bodies_never_forwarded(store, clock, caplog):
    requests = []

    def redirect(request):
        requests.append(request)
        return httpx.Response(307, headers={"Location": "https://example.invalid"}, text=SECRET)

    feed = create_feed(store, clock, redirect, subscribed=False)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ProviderError, match="kis_approval_http_307") as error:
            asyncio.run(feed._approval())
    assert len(requests) == 1 and str(requests[0].url) == kis.APPROVAL_URL
    assert SECRET not in str(error.value) + caplog.text
    failure = RuntimeError("untrusted redirect")
    assert kis._PinnedConnection.process_redirect(None, failure) is failure


def test_approval_outage_uses_bounded_backoff_and_omits_provider_text(store, clock, monkeypatch):
    store.write_rule("a", rule())
    delays = []
    feed = create_feed(store, clock, lambda request: httpx.Response(503, text=SECRET), subscribed=False)
    monkeypatch.setattr(kis, "_PinnedConnection", lambda *a, **kw: pytest.fail("unexpected socket"))

    async def record(delay):
        delays.append(delay)
        assert not feed.connected and not feed.ready_for("AAPL")
        assert feed.last_error == "kis_approval_http_503" and SECRET not in json.dumps(feed.status())
        if len(delays) == 8:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", record)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(feed.run())
    assert delays == [1, 2, 4, 8, 16, 32, 60, 60]
    assert feed.state == "stopped"


def test_kis_late_first_quote_does_not_make_an_inactive_worker_ready(store, clock):
    feed = create_feed(store, clock)
    store.register_device("fixture-token")
    store.write_rule("a", rule(target="98"))
    runtime = Runtime(feed.settings, store, RecordingSender(), feed.catalog, clock)
    runtime.feed = feed
    assert feed.process_frame(frame(fields(clock()))) == [] and feed.ready_for("AAPL")
    assert not runtime.health()["monitoring"]


def test_silence_timeout_and_reconnect_with_real_runtime_store_and_outbox(store, clock, monkeypatch, caplog):
    # HTTP approval, WebSocket I/O and the Firebase boundary are fixtures.
    # Runtime, request construction, ACK gating, decoding and SQLite are real.
    requests, connections = [], []

    def approve(request):
        assert str(request.url) == "https://openapi.koreainvestment.com:9443/oauth2/Approval"
        assert request.method == "POST"
        assert json.loads(request.content) == {
            "grant_type": "client_credentials", "appkey": APP_KEY, "secretkey": SECRET}
        requests.append(request)
        return httpx.Response(200, json={"approval_key": APPROVAL})

    first, second = Socket(), Socket()
    sockets = iter((first, second))

    def socket(url, **kwargs):
        assert url == "ws://ops.koreainvestment.com:21000/tryitout/HDFSCNT0"
        assert kwargs["proxy"] is None and kwargs["logger"].disabled
        assert kwargs["open_timeout"] == 10 and kwargs["close_timeout"] == 3
        assert kwargs["ping_interval"] == 15 and kwargs["ping_timeout"] == 10
        connections.append(url)
        return next(sockets)

    class Sender(RecordingSender):
        kind = "firebase_admin"  # Readiness fixture, does not invoke the SDK.

    supplied = create_feed(store, clock, approve, subscribed=False)
    runtime = Runtime(replace(supplied.settings, outbox_poll_seconds=30), store, Sender(), supplied.catalog, clock)
    feed = runtime.feed
    assert isinstance(feed, KisFeed)
    monkeypatch.setattr(kis, "_PinnedConnection", socket)
    store.register_device("test-device")
    store.write_rule("rise", movement())
    store.write_rule("fixed", rule(target="95"))

    async def until(condition):
        async with asyncio.timeout(4):
            while not condition():
                await asyncio.sleep(0.005)

    async def exercise():
        workers = [asyncio.create_task(runtime.run_outbox()), asyncio.create_task(feed.run())]
        try:
            await until(lambda: first.sent)
            assert not runtime.health()["monitoring"]
            first.frames.put_nowait(frame(fields(clock(), "90")))
            first.frames.put_nowait(ack())
            await until(lambda: feed.subscribed)
            assert not runtime.health()["monitoring"]
            assert store.get_rule("fixed")["enabled"] and feed.rejections["unconfirmed_instrument"] == 1
            first.frames.put_nowait(frame(fields(clock())))
            await until(lambda: feed.ready_for("AAPL"))
            assert runtime.health()["monitoring"]
            clock.advance(90_001)
            feed.wake.set()
            assert not runtime.health()["monitoring"]
            await until(lambda: first.closed)
            assert feed.last_error == "kis_receive_timeout"
            assert feed.last_gap["ended_at"] is None and not feed.subscribed
            await until(lambda: second.sent)
            second.frames.put_nowait(ack())
            await until(lambda: feed.subscribed)
            assert not runtime.health()["monitoring"]
            clock.advance(999)
            second.frames.put_nowait(frame(fields(clock(), "103", 1010)))
            await until(lambda: feed.ready_for("AAPL"))
            assert feed.last_gap["ended_at"] == clock()
            assert store.get_rule("rise")["enabled"]  # No cross-disconnect reference.
            second.frames.put_nowait(frame(fields(clock(), "107", 1020), fields(clock(), "95", 1030)))
            await until(lambda: len(runtime.sender.messages) == 2)
            assert {event["direction"] for event in runtime.sender.messages} == {"rise", "lte"}
            assert all(event["is_test"] == "false" for event in runtime.sender.messages)
            assert store.outbox_summary()["counts"] == {"accepted": 2}
            assert not runtime.health()["monitoring"]
            assert not any(value in json.dumps(runtime.health()) for value in (APP_KEY, SECRET, APPROVAL))
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            await supplied.catalog.client.aclose()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(exercise())
    assert len(requests) == len(connections) == 2
    for ws in (first, second):
        assert ws.closed
        assert ws.sent[0] == {"header": {"approval_key": APPROVAL, "custtype": "P",
                                        "tr_type": "1", "content-type": "utf-8"},
                              "body": {"input": {"tr_id": "HDFSCNT0", "tr_key": KEY}}}
    assert feed.state == "stopped" and not feed.connected and not feed.subscribed
    assert store.on_events_committed is None
    assert not any(value in caplog.text for value in (APP_KEY, SECRET, APPROVAL))
