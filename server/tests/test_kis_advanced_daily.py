"""Synthetic KIS HTTPS and WebSocket boundaries. No real credentials or I/O."""

import asyncio
import json
import logging
import threading
from dataclasses import replace

import httpx
import pytest

from stocksleep import kis, kis_daily
from stocksleep.app import Runtime
from stocksleep.kis_daily import DailyClose
from stocksleep.kis_protocol import parse_print
from stocksleep.night_replay import simulate
from stocksleep.sender import DisabledSender

from conftest import rule
from test_kis_advanced import instant, opening, option_rule
from test_kis_feed import APPROVAL, APP_KEY, SECRET, KEY, Socket, ack, create_feed, frame


START = instant("2026-12-28T14:30:00Z")
PRIOR = instant("2026-12-24T18:00:00Z")
ACCESS = "synthetic-daily-access-token"
TOKEN = "https://openapi.koreainvestment.com:9443/oauth2/tokenP"
DAILY = "https://openapi.koreainvestment.com:9443/uapi/overseas-price/v1/quotations/dailyprice"


@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected network access in daily fixtures")
    monkeypatch.setattr(kis, "_PinnedConnection", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", forbidden)


def arm(store, symbol="AAPL", **options):
    store.write_rule("open-" + symbol, option_rule({"anchor": "open_gap", "action": "record", **options},
                                                 symbol=symbol, direction="rise", change_percent="3"))


def token(**overrides):
    return httpx.Response(200, json={"access_token": ACCESS, "expires_in": 86400,
                                     "token_type": "Bearer", **overrides})


def prices(key=KEY, price="100.0000", **changes):
    return httpx.Response(200, json={"rt_cd": "0", "output1": {"rsym": key},
                                     "output2": [{"xymd": "20261228", "clos": "777"},
                                                 {"xymd": "20261224", "clos": price},
                                                 {"xymd": "20261223", "clos": "999"}], **changes})


async def prepare(feed):
    feed.daily.schedule(feed.settings)
    if feed.daily._task:
        await feed.daily._task


def state(feed):
    return feed.status()["symbols"]["AAPL"]["open_gap_state"]


def test_real_feed_run_prepares_daily_then_journals_only_verified_first_print(store, clock, monkeypatch):
    clock.value = START - 10_000
    ws = Socket(ack())
    monkeypatch.setattr(kis, "_PinnedConnection", lambda *args, **kwargs: ws)
    requests = []
    release = asyncio.Event()

    async def provider(request):
        url = str(request.url.copy_with(query=None))
        requests.append(url)
        if url == kis.APPROVAL_URL:
            assert "authorization" not in request.headers
            return httpx.Response(200, json={"approval_key": APPROVAL})
        if url == TOKEN:
            assert request.method == "POST" and "authorization" not in request.headers
            assert json.loads(request.content) == {"grant_type": "client_credentials",
                                                   "appkey": APP_KEY, "appsecret": SECRET}
            return token()
        assert url == DAILY and request.method == "GET"
        assert request.headers["authorization"] == "Bearer " + ACCESS
        assert request.headers["appkey"] == APP_KEY and request.headers["appsecret"] == SECRET
        assert request.headers["tr_id"] == "HHDFS76240000" and request.headers["custtype"] == "P"
        assert dict(request.url.params) == {"EXCD": "NAS", "SYMB": "AAPL", "AUTH": "",
                                            "BYMD": "20261224", "GUBN": "0", "MODP": "0"}
        assert not any(x in str(request.url) for x in (ACCESS, APP_KEY, SECRET))
        await release.wait()
        return prices()

    async def until(check):
        async with asyncio.timeout(4):
            while not check():
                await asyncio.sleep(0.005)

    async def run():
        supplied = create_feed(store, clock, provider, subscribed=False)
        runtime = Runtime(supplied.settings, store, DisabledSender(), supplied.catalog, clock)
        feed = runtime.feed
        worker = asyncio.create_task(feed.run())
        try:
            await until(lambda: feed.state == "idle_no_active_rules")
            assert requests == []
            arm(store)
            store.write_rule("keep", option_rule({"action": "record"}, target_price="1"))
            feed.wake.set()
            await until(lambda: DAILY in requests and feed.state == "subscribed")
            assert state(feed) == "daily_loading"
            assert all(value not in json.dumps(ws.sent) for value in (SECRET, APP_KEY, ACCESS))
            # A pending HTTPS response must not block a socket heartbeat.
            ws.frames.put_nowait('{"header":{"tr_id":"PINGPONG"}}')
            await until(lambda: ws.pongs)
            release.set()
            await until(lambda: "AAPL" in feed.daily.cache)
            assert state(feed) == "daily_verified"
            assert feed.daily.cache["AAPL"] == DailyClose(KEY, START, PRIOR, "100.0000", clock())
            clock.value = START + 1000
            ws.frames.put_nowait(frame(opening(clock()), opening(clock(), total=9088)))
            await until(lambda: feed.observed.get("AAPL") and feed.observed["AAPL"][0].total == 9088)
            event = store.event(store.get_rule("open-AAPL")["triggered_event_id"])
            assert event["reference_price"] == "100.0000" and event["reference_market_event_time"] == PRIOR
            assert event["evidence"]["open_at"] == START and not store.outbox_summary()["counts"]
            with runtime.night.history.reader() as conn:
                rows = conn.execute("SELECT previous_close,previous_close_at FROM night_ticks ORDER BY id")
                assert list(map(tuple, rows)) == [("100.0000", PRIOR), (None, None)]
            assert requests.count(TOKEN) == requests.count(DAILY) == 1
            assert all(x not in json.dumps(feed.status()) for x in (SECRET, APP_KEY, ACCESS, APPROVAL))
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            runtime.night.close()
            await supplied.catalog.client.aclose()
        assert not feed.daily.cache and not feed.daily._token and feed.daily._task is None

    asyncio.run(run())


@pytest.mark.parametrize("case", [
    "empty", "normal", "disabled", "outside_window", "unknown_symbol", "test", "live_off", "not_kis",
    "no_key", "no_secret", "no_ws_consent", "after_open", "holiday", "unknown_prior", "stale_master",
])
def test_no_daily_request_without_authorized_preopen_activation(store, clock, case):
    clock.value = {"after_open": START, "holiday": instant("2026-12-25T13:00:00Z"),
                   "unknown_prior": instant("2026-01-02T13:00:00Z")}.get(case, START - 20_000)
    feed = create_feed(store, clock)
    changes = {"test": {"test_mode": True}, "live_off": {"live_enabled": False},
               "not_kis": {"provider": "alpaca"}, "no_key": {"kis_app_key": ""},
               "no_secret": {"kis_app_secret": ""}, "no_ws_consent": {"kis_allow_unencrypted_ws": False}}
    feed.settings = replace(feed.settings, **changes.get(case, {}))
    if case == "normal":
        store.write_rule("ordinary", rule())
    elif case == "outside_window":
        arm(store, start_at=START + 1, end_at=START + 5000)
    elif case == "disabled":
        arm(store)
        store.write_rule("open-AAPL", rule(version=2, activation="off", enabled=False))
    elif case != "empty":
        arm(store, "UNKNOWN" if case == "unknown_symbol" else "AAPL")
    if case == "stale_master":
        feed.catalog.assets_fetched_at -= 600_000
    asyncio.run(prepare(feed))
    assert feed.daily._task is None and not feed.daily.cache


@pytest.mark.parametrize("reason,updates", [
    ("daily_date_missing", {"output2": [{"xymd": "20261228", "clos": "100"}]}),
    ("daily_date_missing", {"output2": [{"xymd": "20261223", "clos": "100"}]}),
    ("daily_date_ambiguous", {"output2": [{"xymd": "20261224", "clos": "100"}] * 2}),
    ("daily_instrument_mismatch", {"output1": {"rsym": "DNYSAAPL"}}),
    ("daily_instrument_mismatch", {"output1": {"rsym": "DNASMSFT"}}),
    ("daily_instrument_mismatch", {"output1": {}}),
    ("daily_invalid_rows", {"output2": [None]}),
    ("daily_invalid_close", {"output2": [{"xymd": "20261224", "clos": "NaN"}]}),
    ("daily_invalid_close", {"output2": [{"xymd": "20261224", "clos": 100}]}),
    ("daily_invalid_close", {"output2": [{"xymd": "20261224", "clos": "0"}]}),
    ("daily_request_rejected", {"rt_cd": "1", "msg1": SECRET}),
])
def test_bad_daily_response_blocks_only_opening_and_exposes_safe_reason(store, clock, reason, updates):
    clock.value = START - 1000
    arm(store)
    store.write_rule("ordinary", rule(target="103"))
    feed = create_feed(store, clock, lambda req: token() if str(req.url) == TOKEN else prices(**updates))
    asyncio.run(prepare(feed))
    assert not feed.daily.cache and state(feed) == reason
    ordinary, = feed.process_frame(frame(opening(clock.advance())))
    assert ordinary["rule_id"] == "ordinary" and store.get_rule("open-AAPL")["enabled"]
    assert state(feed) == reason and feed.observed["AAPL"][0].tick.previous_close is None
    assert feed.ready_for("AAPL") and not feed.gap_count and SECRET not in json.dumps(feed.status())


@pytest.mark.parametrize("case,reason", [
    ("no_cache", "daily_close_missing"), ("wrong_day", "daily_stale_or_mismatched"),
    ("wrong_prior", "daily_stale_or_mismatched"), ("late_fetch", "daily_stale_or_mismatched"),
    ("stale", "daily_stale_or_mismatched"), ("different_key", "daily_stale_or_mismatched"),
    ("adjusted", "daily_comparison_mismatch"), ("late_print", "opening_print_late"),
    ("bad_open", "opening_price_missing"), ("bad_cache", "daily_stale_or_mismatched"),
])
def test_missing_stale_or_adjusted_close_never_falls_back_to_diff(store, clock, case, reason):
    clock.value = START - 1000
    arm(store)
    feed = create_feed(store, clock)
    good = DailyClose(KEY, START, PRIOR, "100", clock())
    changes = {"wrong_day": {"opening": START - 86400000}, "wrong_prior": {"previous_at": PRIOR - 1},
               "stale": {"fetched_at": START - 86400000}, "late_fetch": {"fetched_at": START},
               "different_key": {"key": "DNYSAAPL"}, "adjusted": {"price": "101"},
               "bad_cache": {"price": "Infinity"}}
    if case != "no_cache":
        feed.daily.cache["AAPL"] = replace(good, **changes.get(case, {}))
    clock.value = START + (6000 if case == "late_print" else 0)
    row = opening(clock(), first="0" if case == "bad_open" else "103.00")
    assert parse_print(row).tick.previous_close is None
    assert feed.process_frame(frame(row)) == [] and state(feed) == reason
    assert feed.observed["AAPL"][0].tick.previous_close_at is None
    feed.daily.cache["AAPL"] = good
    assert feed.process_frame(frame(opening(clock(), total=9088))) == []
    assert feed.observed["AAPL"][0].tick.previous_close is None and store.get_rule("open-AAPL")["enabled"]


def test_invalid_ws_comparison_cannot_replace_supported_daily_price(store, clock):
    clock.value = START - 1000
    arm(store)
    feed = create_feed(store, clock)
    feed.daily.cache["AAPL"] = DailyClose(KEY, START, PRIOR, "99", clock())
    event, = feed.process_frame(frame(opening(clock.advance(), diff="", rate="")))
    assert event["reference_price"] == "99" and event["trigger_price"] == "103.00"


@pytest.mark.parametrize("kind,expected", [
    ("token_redirect", "token_http_307"), ("daily_redirect", "daily_http_307"),
    ("token_timeout", "token_unavailable"), ("daily_timeout", "daily_unavailable"),
    ("token_bad", "daily_invalid_token"), ("expired", "daily_token_expired"),
    ("token_missing_expiry", "daily_token_expired"), ("malformed", "daily_unavailable"),
    ("oversize", "daily_response_too_large"), ("forbidden", "daily_http_403"),
])
def test_errors_rate_limited_without_secret_leaks_or_redirects(store, clock, caplog, kind, expected):
    clock.value = START - 300_000
    arm(store)
    urls = []
    untrusted = " ".join((SECRET, APP_KEY, ACCESS, APPROVAL))

    def response(request):
        url = str(request.url.copy_with(query=None))
        assert url in {TOKEN, DAILY}
        urls.append(url)
        if url == TOKEN and not kind.startswith("token_") and kind != "expired":
            return token()
        if kind.endswith("redirect"):
            return httpx.Response(307, headers={"location": "https://example.invalid/" + SECRET}, text=untrusted)
        if kind.endswith("timeout"):
            raise httpx.ReadTimeout(untrusted, request=request)
        if kind == "token_bad":
            return token(access_token=untrusted)
        if kind == "expired":
            return token(access_token_token_expired="2026-12-28 22:00:00")
        if kind == "token_missing_expiry":
            return httpx.Response(200, json={"access_token": ACCESS})
        if kind == "oversize":
            return httpx.Response(200, content=b"x" * 600_000)
        return httpx.Response(403 if kind == "forbidden" else 200, text=untrusted)

    async def run():
        feed = create_feed(store, clock, response)
        feed.catalog.client.follow_redirects = True
        for _ in range(4):
            await prepare(feed)
        assert state(feed) == expected and not feed.daily.cache
        assert urls == ([TOKEN] if kind.startswith("token_") or kind == "expired" else [TOKEN, DAILY])
        assert not any(x in json.dumps(feed.status()) + caplog.text for x in (SECRET, APP_KEY, ACCESS, APPROVAL))
        await feed.daily.stop()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())



def test_throttle_one_token_shared_across_exchanges_and_per_day_cache(store, clock, monkeypatch):
    clock.value = START - 60_000
    arm(store)
    arm(store, "IBM")
    store.write_rule("plain", rule(symbol="SPY"))
    elapsed = [10.0]
    monkeypatch.setattr(kis_daily, "monotonic", lambda: elapsed[0])
    requests = []

    def provider(req):
        requests.append(req)
        if str(req.url) == TOKEN:
            return token()
        params = req.url.params
        return prices(key="D" + params["EXCD"] + params["SYMB"])

    async def run():
        feed = create_feed(store, clock, provider)
        feed.catalog.assets["SPY"] = {"tr_key": "DAMSSPY"}
        for _ in range(4):
            await prepare(feed)
        assert list(feed.daily.cache) == ["AAPL"] and len(requests) == 2
        elapsed[0] += 1
        await prepare(feed)
        assert len(requests) == 3 and set(feed.daily.cache) == {"AAPL", "IBM"}
        assert requests[-1].url.params["EXCD"] == "NYS" and requests[-1].url.params["SYMB"] == "IBM"
        assert requests[-1].headers["authorization"] == "Bearer " + ACCESS
        elapsed[0] += 100
        await prepare(feed)
        assert len(requests) == 3
        # The next NY morning has a different previous session and an expired
        # token. Neither yesterday's cache nor the old authorization can pass.
        clock.advance(86_400_000)
        feed.catalog.assets_fetched_at = clock()
        assert state(feed) == "daily_stale_or_mismatched"
        await prepare(feed)
        assert [req.method for req in requests] == ["POST", "GET", "GET", "POST", "GET"]
        assert requests[-1].url.params["BYMD"] == "20261228"
        assert feed.daily.cache["AAPL"].price == "777"
        await feed.daily.stop()

    asyncio.run(run())


@pytest.mark.parametrize("at_token", [True, False])
def test_failure_retry_deadlines_and_no_request_burst(store, clock, monkeypatch, at_token):
    clock.value = START - 300_000
    arm(store)
    now = [0.0]
    monkeypatch.setattr(kis_daily, "monotonic", lambda: now[0])
    calls = []

    def provider(req):
        calls.append(req.method)
        if req.method == "POST":
            return httpx.Response(503) if at_token and len(calls) == 1 else token()
        return httpx.Response(503) if not at_token and len(calls) == 2 else prices()

    async def run():
        feed = create_feed(store, clock, provider)
        await prepare(feed)
        now[0] = 59
        await prepare(feed)
        assert calls == (["POST"] if at_token else ["POST", "GET"])
        now[0] = 61
        await prepare(feed)
        assert calls == (["POST", "POST", "GET"] if at_token else ["POST", "GET", "GET"])
        assert state(feed) == "daily_verified"
        await feed.daily.stop()

    asyncio.run(run())


@pytest.mark.parametrize("stop", ["disabled", "late_token", "late_daily", "cancel"])
def test_rule_disabled_or_open_passed_during_fetch_cannot_prime_cache(store, clock, stop):
    clock.value = START - 10_000
    arm(store)
    calls = []
    entered = asyncio.Event()
    hold = asyncio.Event()

    async def provider(req):
        calls.append(req.method)
        if req.method == "POST":
            if stop == "disabled":
                store.write_rule("open-AAPL", rule(version=2, activation="off", enabled=False))
            elif stop == "late_token":
                clock.value = START
            return token()
        if stop == "cancel":
            entered.set()
            await hold.wait()
        clock.value = START
        return prices()

    async def run():
        feed = create_feed(store, clock, provider)
        feed.daily.schedule(feed.settings)
        task = feed.daily._task
        if stop == "cancel":
            await asyncio.wait_for(entered.wait(), 2)
            await feed.daily.stop()
            assert task.cancelled() and not feed.daily._token
        else:
            await task
        assert not feed.daily.cache
        assert calls == (["POST"] if stop in {"disabled", "late_token"} else ["POST", "GET"])
        await feed.daily.stop()

    asyncio.run(run())


def test_prepared_price_not_attached_after_activation_removed_or_to_restart_replay(store, clock):
    clock.value = START - 1000
    arm(store)
    feed = create_feed(store, clock)
    feed.daily.cache["AAPL"] = DailyClose(KEY, START, PRIOR, "100", clock())
    store.write_rule("open-AAPL", rule(version=2, activation="off", enabled=False))
    store.write_rule("ordinary", rule(target="1"))
    assert feed.process_frame(frame(opening(clock.advance()))) == []
    assert feed.observed["AAPL"][0].tick.previous_close is None
    store.initialize()
    restarted = create_feed(store, clock)
    restarted.daily.cache.update(feed.daily.cache)
    arm_again = option_rule({"anchor": "open_gap", "action": "record"}, direction="rise", change_percent="3")
    store.write_rule("another", arm_again)
    assert restarted.process_frame(frame(opening(clock(), total=9088))) == []
    assert restarted.observed["AAPL"][0].tick.previous_close is None
    assert store.get_rule("another")["enabled"]



def test_no_opening_rule_means_no_stored_close_and_a_partial_opening_replay(store, clock):
    clock.value = START - 10_000
    supplied = create_feed(store, clock)
    runtime = Runtime(supplied.settings, store, DisabledSender(), supplied.catalog, clock)
    feed = runtime.feed
    feed.connected, feed.last_message_at = True, clock()
    feed.subscribed["AAPL"], feed.subscribed_at["AAPL"] = KEY, clock()
    try:
        store.write_rule("tracking", option_rule({"action": "record"}, target_price="1"))
        asyncio.run(prepare(feed))
        assert feed.daily._task is None and not feed.daily.cache
        clock.value = START
        assert feed.process_frame(frame(opening(clock()))) == []
        with runtime.night.history.reader() as conn:
            price, at = conn.execute("SELECT previous_close, previous_close_at FROM night_ticks").fetchone()
            assert price is at is None
        clock.value = instant("2026-12-28T21:00:20Z")
        proposal = option_rule({"anchor": "open_gap"}, direction="rise", change_percent="3")
        replay = simulate(runtime.night.history, proposal, 1, threading.Event())
        assert replay["complete_days"] == 0 and replay["partial_days"] == 1 and not replay["triggered_days"]
        assert replay["days"][0]["reason"] == "missing_opening_reference"
        assert not store.outbox_summary()["counts"]
    finally:
        runtime.night.close()
        asyncio.run(supplied.catalog.client.aclose())


def test_daily_timeout_releases_background_task_and_leaves_first_trade_usable(store, clock, monkeypatch):
    clock.value = START - 1000
    arm(store)
    store.write_rule("target", rule(target="103"))
    monkeypatch.setattr(kis_daily, "REQUEST_TIMEOUT", 0.05)

    async def provider(req):
        if req.method == "POST":
            return token()
        await asyncio.Event().wait()
        pytest.fail("Expected deadline cancellation")

    feed = create_feed(store, clock, provider)
    asyncio.run(prepare(feed))
    assert state(feed) == "daily_unavailable" and feed.daily._task.done()
    target, = feed.process_frame(frame(opening(clock.advance())))
    assert target["rule_id"] == "target" and store.get_rule("open-AAPL")["enabled"]
    assert not feed.rejections and not feed.gap_count
