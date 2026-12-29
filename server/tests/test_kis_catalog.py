"""Explicit public-master and calendar fixtures. No broker, FCM or live server."""

import asyncio
import io
import zipfile
from dataclasses import replace
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from stocksleep.app import create_app
from stocksleep.config import Settings
from stocksleep.kis_catalog import EXCHANGES, MASTER_URL, KisCatalog, parse_master, session_status
from stocksleep.provider import ProviderError, epoch_ms

from conftest import RecordingSender, rule


TOKEN = "fixture-device-token-at-least-32-characters"
HEADERS = {"Authorization": "Bearer " + TOKEN}


def row(code, symbol, korean="애플", english="APPLE INC", kind="2", currency="USD", realtime=None):
    fields = ["US", "22", code, "market", symbol, realtime or code + symbol,
              korean, english, kind, currency] + [""] * 14
    return "\t".join(fields)


def archive(code, *rows, filename=None):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as stream:
        stream.writestr(filename or code + "MST.COD", "\r\n".join(rows).encode("cp949"))
    return output.getvalue()


def catalog_response(request):
    assert request.method == "GET"
    assert str(request.url).startswith(MASTER_URL)
    assert not {"authorization", "appkey", "appsecret", "secretkey"}.intersection(request.headers)
    code = request.url.path.split("/")[-1][:3].upper()
    assert str(request.url) == MASTER_URL + code.lower() + "mst.cod.zip"
    symbols = {"NAS": row("NAS", "AAPL"), "NYS": row("NYS", "IBM", "IBM", "IBM"),
               "AMS": row("AMS", "SPY", "에스피와이", "SPDR", kind="3")}
    return httpx.Response(200, content=archive(code, symbols[code], row(code, "AMBIG"),
                                              row(code, "BAD", realtime="INVALID"),
                                              row(code, "CNY", currency="CNY"), row(code, "IDX", kind="1"),
                                              row(code, "WRT", kind="4"), row(code, "BRK/B")))


@pytest.mark.parametrize("stamp,expected", [
    ("2025-12-31T15:00:00Z", "unknown"), ("2028-01-03T15:00:00Z", "unknown"),
    ("2026-03-06T14:29:59Z", "closed"), ("2026-03-06T14:30:00Z", "regular_open"),
    ("2026-03-09T13:30:00Z", "regular_open"), ("2026-11-02T13:30:00Z", "closed"),
    ("2026-11-02T21:00:00Z", "regular_open"), ("2026-11-02T21:00:00.001Z", "closed"),
    ("2026-07-02T19:59:00Z", "regular_open"), ("2026-07-03T15:00:00Z", "closed"),
    ("2026-07-04T15:00:00Z", "closed"), ("2026-04-03T14:30:00Z", "closed"),
    ("2026-11-27T18:00:00Z", "regular_open"), ("2026-11-27T18:00:01Z", "closed"),
    ("2026-12-24T18:00:01Z", "closed"), ("2027-03-26T14:00:00Z", "closed"),
    ("2027-06-18T14:00:00Z", "closed"), ("2027-07-05T15:00:00Z", "closed"),
    ("2027-11-26T18:00:00Z", "regular_open"), ("2027-11-26T18:00:01Z", "closed"),
    ("2027-12-24T15:00:00Z", "closed"), ("2027-12-31T15:00:00Z", "regular_open"),
])
def test_joint_nasdaq_nyse_schedule_and_new_york_dst(stamp, expected):
    assert session_status(epoch_ms(datetime.fromisoformat(stamp))) == expected


def test_published_zip_identity_and_layout():
    with pytest.raises(ValueError):
        parse_master("NAS", archive("NAS", row("NAS", "AAPL"), filename="../NASMST.COD"))
    with pytest.raises(ValueError):
        parse_master("NAS", archive("NAS", row("AMS", "SPY")))
    with pytest.raises(ValueError):
        parse_master("NAS", archive("NAS", row("NAS", "AAPL") + "\tnew"))


def test_public_catalog_three_markets_identity_cache_refresh_and_schema_failure(clock):
    requests = []
    failure = None

    def handle(request):
        requests.append(str(request.url))
        if failure and "nysmst" in str(request.url):
            return failure
        return catalog_response(request)

    async def exercise():
        nonlocal failure
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            catalog = KisCatalog(clock, client)
            await asyncio.gather(catalog.ensure_assets(), catalog.ensure_assets())
            assert len(requests) == len(EXCHANGES)
            assert {k: v["tr_key"] for k, v in catalog.assets.items()} == {
                "AAPL": "DNASAAPL", "IBM": "DNYSIBM", "SPY": "DAMSSPY"}
            assert await catalog.validate_instrument("IBM")
            assert await catalog.search("apple") == await catalog.search("애플") == [
                {"symbol": "AAPL", "exchange": "NASDAQ", "name": "애플", "currency": "USD"}]
            for symbol in ["AMBIG", "BRK.B", "BRK/B", "WRT", "IDX", "BAD", "CNY"]:
                with pytest.raises(ProviderError, match="unsupported"):
                    await catalog.validate_instrument(symbol)
            fetched = catalog.assets_fetched_at
            clock.advance(300_000)
            for failure, reason in [(httpx.Response(503, text="secret"), "kis_master_http_503"),
                                    (httpx.Response(200, content=b"bad"), "kis_master_invalid_schema")]:
                with pytest.raises(ProviderError, match=reason):
                    await catalog.search("IBM")
                assert catalog.assets_fetched_at == fetched
            failure = None
            assert await catalog.validate_instrument("SPY")
            assert catalog.assets_fetched_at == clock()

    asyncio.run(exercise())


def test_kis_real_catalog_selection_no_alpaca_and_http_contract(clock, tmp_path, monkeypatch):
    settings = Settings(provider="kis", device_id="unit", device_token=TOKEN, database=tmp_path / "kis.db")
    with TestClient(create_app(settings, clock=clock, start_workers=False)) as client:
        runtime = client.app.state.runtime
        assert isinstance(runtime.catalog, KisCatalog)
        assert runtime.feed is None
        assert runtime.catalog.client._trust_env is False
        assert runtime.catalog.client.follow_redirects is False
        monkeypatch.setattr(runtime.catalog.client, "_transport", httpx.MockTransport(catalog_response))
        status = client.get("/health").json()
        assert status["provider"]["kind"] == "kis" and not status["monitoring"]
        search = client.get("/v1/instruments?q=SPY", headers=HEADERS)
        assert search.json()[0]["exchange"] == "AMEX"
        body = rule().model_dump()
        accepted = client.put("/v1/rules/a", json=body, headers=HEADERS).json()
        assert accepted["instrument_validated"] and not accepted["monitoring"]
        unknown = client.put("/v1/rules/b", json={**body, "symbol": "MISSING"}, headers=HEADERS)
        assert unknown.status_code == 422
        clock.advance(300_001)
        monkeypatch.setattr(runtime.catalog.client, "_transport", httpx.MockTransport(
            lambda request: httpx.Response(403, text="not for the user")))
        refused = client.get("/v1/instruments?q=IBM", headers=HEADERS)
        assert refused.status_code == 503 and "not for the user" not in refused.text
        assert not client.put("/v1/rules/a", json=body, headers=HEADERS).json()["instrument_validated"]
        assert client.put("/v1/rules/a", json=rule(version=2, enabled=False, activation="off").model_dump(),
                          headers=HEADERS).status_code == 200


def test_env_kis_is_explicit_and_plaintext_is_never_implicit(monkeypatch, tmp_path):
    for key, value in {
        "PROVIDER": "KIS", "KIS_APP_KEY": "fixture-key", "KIS_APP_SECRET": "fixture-secret",
        "DEVICE_ID": "unit", "DEVICE_TOKEN": TOKEN, "DATABASE": str(tmp_path / "state.db"),
        "LIVE_ENABLED": "true", "TEST_MODE": "false", "MAX_TRADE_AGE_SECONDS": "5",
        "MAX_EVENT_AGE_SECONDS": "300",
    }.items():
        monkeypatch.setenv("STOCKSLEEP_" + key, value)
    name = "STOCKSLEEP_KIS_ALLOW_UNENCRYPTED_WS"
    monkeypatch.delenv(name, raising=False)
    settings = Settings.from_env()
    assert settings.provider == "kis" and not settings.kis_allow_unencrypted_ws
    assert settings.kis_app_key not in repr(settings) and settings.kis_app_secret not in repr(settings)
    with pytest.raises(ValueError, match="plaintext"):
        create_app(settings)
    monkeypatch.setenv(name, "1")
    with pytest.raises(ValueError, match="true or false"):
        Settings.from_env()
    monkeypatch.setenv(name, "true")
    allowed = Settings.from_env()
    assert allowed.kis_allow_unencrypted_ws
    with pytest.raises(ValueError, match="KIS_APP_KEY"):
        replace(allowed, kis_app_key="", kis_app_secret="").validate()
    with pytest.raises(ValueError, match="KIS credentials"):
        replace(allowed, kis_app_secret="").validate()
    with pytest.raises(ValueError, match="MAX_TRADE_AGE_SECONDS"):
        replace(allowed, max_trade_age_seconds=None).validate()
    with pytest.raises(ValueError, match="MAX_EVENT_AGE_SECONDS"):
        replace(allowed, max_event_age_seconds=60).validate()
    with pytest.raises(ValueError, match="STOCKSLEEP_PROVIDER"):
        replace(allowed, provider="other").validate()
    with pytest.raises(ValueError, match="FIREBASE"):
        replace(allowed, firebase_service_account=None).validate()
