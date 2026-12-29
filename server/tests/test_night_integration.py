"""Programmed HDFSCNT0 inputs for the in-process KIS path, not a live-market or phone test."""
import asyncio
import json
import threading
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from stocksleep import __version__
from stocksleep.app import Runtime
from stocksleep.config import Settings
from stocksleep.filings import Filings, summarize
from stocksleep.kis_catalog import KisCatalog
from stocksleep.kis_daily import DAILY_URL, TOKEN_URL
from stocksleep.models import RuleWrite
from stocksleep.night import NightRequest
from stocksleep.night_history import MINUTE, bounds
from stocksleep.night_replay import simulate
from stocksleep.provider import NEW_YORK
from stocksleep.sender import DisabledSender


def frame(clock, symbol, price, total, size=10):
    dt = datetime.fromtimestamp(clock()/1000, NEW_YORK)
    korea = dt.astimezone(ZoneInfo("Asia/Seoul"))
    diff = int(price) - 100
    values = [f"DNAS{symbol}", symbol, "4", dt.strftime("%Y%m%d"), dt.strftime("%Y%m%d"),
              dt.strftime("%H%M%S"), korea.strftime("%Y%m%d"), korea.strftime("%H%M%S"),
              "103", "200", "80", str(price), "2" if diff > 0 else "5" if diff < 0 else "3",
              f"{diff:+d}" if diff else "0", f"{diff:+d}" if diff else "0", "0", "0", "0", "0",
              str(size), str(total), "0", "0", "0", "0", "2"]
    return "0|HDFSCNT0|001|" + "^".join(values)


def setup(store, clock, responder=None):
    def offline(request):
        pytest.fail("No outside request permitted")

    client = httpx.AsyncClient(transport=httpx.MockTransport(responder or offline))
    catalog = KisCatalog(clock, client=client)
    catalog.assets = {s: {"symbol": s, "tr_key": f"DNAS{s}"} for s in ("AAPL", "QQQ")}
    catalog.assets_fetched_at = clock()
    # No create_app or external launcher. The fixture supplies observations to
    # the production parser, connection guards, matcher, journal and reports.
    runtime = Runtime(Settings(device_id=store.device_id, database=store.database, provider="kis",
                               live_enabled=True, max_trade_age_seconds=5, kis_app_key="fixture-key",
                               kis_app_secret="fixture-secret", kis_allow_unencrypted_ws=True),
                      store, DisabledSender(), catalog, clock)
    feed = runtime.feed
    feed.connected, feed.last_message_at = True, clock()
    feed.subscribed.update({s: a["tr_key"] for s, a in catalog.assets.items()})
    feed.subscribed_at.update({s: clock() for s in feed.subscribed})
    return runtime, client


def command(runtime, op, **kw):
    return runtime.night.handle(NightRequest(night={"op": op, **kw}))


def test_record_no_sender_kis_to_session_to_simulation_claim_limits(store, clock):
    opening, close = bounds(date(2026, 12, 28))
    clock.value = opening - 20_000
    requests = []
    def provider(req):
        requests.append(req.url.path)
        if str(req.url) == TOKEN_URL:
            return httpx.Response(200, json={"access_token": "fixture-only", "expires_in": 86400})
        assert str(req.url).split("?")[0] == DAILY_URL
        assert req.url.params["BYMD"] == "20261224" and req.url.params["MODP"] == "0"
        return httpx.Response(200, json={"rt_cd": "0", "output1": {"rsym": "DNASAAPL"},
            "output2": [{"xymd": "20261223", "clos": "98"}, {"xymd": "20261224", "clos": "100"}]})
    runtime, client = setup(store, clock, provider)
    try:
        draft = {"symbol": "AAPL", "change_percent": "3", "direction": "rise", "activation_id": "v1",
                 "enabled": True, "version": 1, "options": {"anchor": "open_gap", "action": "record"}}
        store.write_rule("opening", RuleWrite(**draft))
        queued = RuleWrite(**{**draft, "options": {"action": "record", "anchor": "activation"}, "change_percent": "9"})
        store.write_rule("tracking", queued)
        command(runtime, "start", session_id="first")
        assert set(runtime.feed._desired()) == {"QQQ", "AAPL"}
        async def prefetch():
            runtime.feed.daily.schedule(runtime.settings)
            await runtime.feed.daily._task
        asyncio.run(prefetch())
        assert len(requests) == 2 and runtime.feed.daily.cache["AAPL"].price == "100"
        clock.value = opening + 1000
        runtime.feed.last_message_at = clock()
        events = runtime.feed.process_frame(frame(clock, "AAPL", 103, 100))
        assert len(events) == 1 and events[0]["reference_price"] == "100"
        assert events[0]["evidence"]["open_price"] == "103"
        assert runtime.monitoring(store.get_rule("tracking"))
        assert not store.outbox_summary()["counts"]
        clock.advance(2000)
        runtime.feed.process_frame(frame(clock, "AAPL", 100, 110))
        clock.advance(1000)
        # Artificial volume discontinuity, no crossing is allowed over it.
        assert not runtime.feed.process_frame(frame(clock, "AAPL", 110, 180))
        report = command(runtime, "report")
        assert report["gap_count"] == 1 and report["gap_ms"] == 1000
        assert report["gaps"][0]["reason"] == "volume_discontinuity"
        assert not runtime.feed.journal_errors
        rows = {item["rule_id"]: item for item in report["rules"]}
        assert rows["opening"]["max_move_percent"] == "3" and rows["opening"]["triggered"]
        assert rows["tracking"]["max_move_percent"] == "0" and not rows["tracking"]["triggered"]
        history = runtime.night.history
        clock.value = close + 20_000
        assert not command(runtime, "status")["active"]
        opening_replay = simulate(history, RuleWrite(**draft), 1, threading.Event())
        assert opening_replay["triggered_days"] == 1 and opening_replay["days"][0]["first_at"] == opening + 1000
        assert simulate(history, queued, 1, threading.Event())["triggered_days"] == 0
        assert len(store.rules()) == 2 and store.get_rule("tracking")["enabled"]
        assert not store.outbox_summary()["counts"]
    finally:
        runtime.night.close()
        asyncio.run(client.aclose())


def test_time_restricted_history_and_both_peer_and_volume_crossings(store, clock):
    opening, close = bounds(date(2026, 12, 28))
    clock.value = opening
    runtime, client = setup(store, clock)
    try:
        rule = RuleWrite(symbol="AAPL", direction="rise", change_percent="3", window_minutes=5, enabled=True,
                         activation_id="multi", version=1, options={"action": "record", "peer_symbol": "QQQ",
                         "peer_direction": "rise", "peer_percent": "2", "volume_multiple": "2",
                         "start_at": opening, "end_at": opening + 12*MINUTE})
        store.write_rule("combined", rule)
        command(runtime, "start", session_id="combined")
        total = 0
        for i in range(11):
            clock.value = opening + i*MINUTE
            runtime.feed.last_message_at = clock()
            runtime.catalog.assets_fetched_at = clock()
            runtime.feed.process_frame(frame(clock, "QQQ", 102 if i == 10 else 100, (i+1)*10))
            size = 20 if i > 5 else 10
            total += size
            events = runtime.feed.process_frame(frame(clock, "AAPL", 103 if i == 10 else 100, total, size))
            if i < 10:
                assert not events
        assert events[0]["evidence"]["volume_before"] == 50
        assert events[0]["evidence"]["volume_now"] == 100
        assert events[0]["evidence"]["peer_price"] == "102"
        data = command(runtime, "context", event_id=events[0]["event_id"])
        assert data["change_percent"] == "3" and data["peers"][0]["change_percent"] == "2"
        assert data["volume_multiple"] == "2"
        clock.value = close + 20_000
        moved = rule.model_dump()
        moved["options"]["start_at"] += 86_400_000
        moved["options"]["end_at"] += 86_400_000
        outcome = simulate(runtime.night.history, RuleWrite(**moved), 1, threading.Event())
        assert outcome["triggered_days"] == 1 and outcome["days"][0]["first_at"] == opening+10*MINUTE
        assert store.outbox_summary()["counts"] == {}
    finally:
        runtime.night.close()
        asyncio.run(client.aclose())


def test_filings_opt_in_public_identity_cache_and_safe_provenance():
    calls = []
    day = date(2026, 12, 28)
    metadata = {"cik": "0000123456", "tickers": ["ABCD"], "filings": {"recent": {
        "form": ["8-K", "10-Q", "4", "8-K"], "items": ["2.02,9.01", "", "", ""],
        "filingDate": ["2026-12-26", "2026-10-02", "2026-12-23", "2026-12-25"],
        "accessionNumber": ["0000123456-26-012345", "", "", "../invalid"]}}}

    def supply(req):
        calls.append(req)
        assert req.headers["User-Agent"] == f"StockSleep/{__version__} test@example.invalid"
        assert "Authorization" not in req.headers and not req.url.query
        if req.url.host == "www.sec.gov" and req.url.path == "/files/company_tickers.json":
            return httpx.Response(200, json={"0": {"ticker": "ABCD", "cik_str": 123456}})
        assert str(req.url) == "https://data.sec.gov/submissions/CIK0000123456.json"
        return httpx.Response(200, json=metadata)

    transport = httpx.MockTransport(supply)
    assert Filings("", transport).lookup("ABCD", day) == ("not_configured", [])
    assert not calls
    reader = Filings("test@example.invalid", transport)
    state, items = reader.lookup("ABCD", day)
    assert state == "ok" and len(items) == 1
    assert items[0]["summary"] == "주요 경영사항 · 경영 실적"
    assert items[0]["url"].endswith("/123456/0000123456-26-012345-index.html")
    assert reader.lookup("ABCD", day) == (state, items) and len(calls) == 2
    assert reader.lookup("ZZZZ", day) == ("no_match", []) and len(calls) == 2
    assert not summarize(metadata, 123455, "ABCD", day)
    assert not summarize(metadata, 123456, "ZZZZ", day)
