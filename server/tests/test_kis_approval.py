"""The HTTPS-only boundary uses mock responses and synthetic credentials."""

import asyncio
import json
import logging
import traceback
from types import SimpleNamespace

import httpx
import pytest

from stocksleep import kis
from stocksleep.config import Settings
from stocksleep.kis import KisFeed, request_approval
from stocksleep.provider import ProviderError


KEY = "only-a-fixture-app-key"
SECRET = "only-a-fixture-secret"
APPROVAL = "only-a-fixture-approval"
UNTRUSTED = f"upstream payload {KEY} {SECRET} {APPROVAL}"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected network or WebSocket use")
    monkeypatch.setattr(kis, "_PinnedConnection", forbidden)
    monkeypatch.setattr(kis, "connect", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)


def invoke(handler, app_key=KEY, app_secret=SECRET):
    async def exercise():
        # Even a caller with redirection enabled must make only one POST.
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                     follow_redirects=True, trust_env=False) as client:
            return await request_approval(client, app_key, app_secret)
    return asyncio.run(exercise())


def test_https_only_exact_body_success_and_no_logging(caplog):
    received = []

    def respond(request):
        received.append(request)
        return httpx.Response(200, json={"approval_key": APPROVAL, "unexpected": UNTRUSTED})

    with caplog.at_level(logging.DEBUG):
        assert invoke(respond) == APPROVAL
    request, = received
    assert request.method == "POST"
    assert str(request.url) == "https://openapi.koreainvestment.com:9443/oauth2/Approval"
    assert json.loads(request.content) == {"grant_type": "client_credentials",
                                          "appkey": KEY, "secretkey": SECRET}
    assert not any(secret in caplog.text for secret in (KEY, SECRET, APPROVAL))


@pytest.mark.parametrize("failure,reason", [
    ("redirect", "kis_approval_http_307"), ("rejected", "kis_approval_http_403"),
    ("bad_json", "kis_invalid_approval"), ("missing", "kis_invalid_approval"),
    ("shape", "kis_invalid_approval"), ("empty", "kis_invalid_approval"),
    ("whitespace", "kis_invalid_approval"), ("non_ascii", "kis_invalid_approval"),
    ("httpx", "kis_approval_unavailable"), ("timeout", "kis_approval_unavailable"),
    ("other", "kis_approval_unavailable"),
])
def test_approval_errors_hide_bodies_and_transport_exceptions(failure, reason, caplog):
    paths = []

    def reply(request):
        paths.append(str(request.url))
        if failure == "redirect":
            return httpx.Response(307, headers={"Location": "https://example.invalid/" + SECRET}, text=UNTRUSTED)
        if failure == "rejected":
            return httpx.Response(403, text=UNTRUSTED)
        if failure == "httpx":
            raise httpx.ReadError(UNTRUSTED, request=request)
        if failure == "timeout":
            raise TimeoutError(UNTRUSTED)
        if failure == "other":
            raise RuntimeError(UNTRUSTED)
        if failure == "bad_json":
            return httpx.Response(200, text=UNTRUSTED)
        if failure == "missing":
            return httpx.Response(200, json={"error": UNTRUSTED})
        key = {"shape": [UNTRUSTED], "empty": "", "whitespace": UNTRUSTED, "non_ascii": "키" + APPROVAL}
        return httpx.Response(200, json={"approval_key": key[failure]})

    with caplog.at_level(logging.DEBUG), pytest.raises(ProviderError) as caught:
        invoke(reply)
    assert paths == [kis.APPROVAL_URL]
    assert str(caught.value) == reason
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    visible = caplog.text + repr(caught.value) + "".join(traceback.format_exception(caught.value))
    assert not any(value in visible for value in (KEY, SECRET, APPROVAL))


def test_approval_deadline_is_total_and_cancellation_propagates(monkeypatch):
    real_timeout = asyncio.timeout
    deadlines = []

    def short_timeout(seconds):
        deadlines.append(seconds)
        return real_timeout(0.01)

    async def stall(request):
        await asyncio.Event().wait()

    async def cancelled(request):
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "timeout", short_timeout)
    with pytest.raises(ProviderError, match="^kis_approval_unavailable$"):
        invoke(stall)
    assert deadlines == [10]
    with pytest.raises(asyncio.CancelledError):
        invoke(cancelled)


@pytest.mark.parametrize("key,secret", [("", SECRET), (KEY, "")])
def test_missing_credentials_fail_before_post(key, secret):
    with pytest.raises(ProviderError, match="^kis_credentials_missing$"):
        invoke(lambda request: pytest.fail("credentials missing"), key, secret)


@pytest.mark.parametrize("override,expected", [
    ({"live_enabled": False}, "kis_plaintext_ws_blocked"),
    ({"test_mode": True}, "kis_plaintext_ws_blocked"),
    ({"provider": "alpaca"}, "kis_plaintext_ws_blocked"),
    ({"kis_allow_unencrypted_ws": False}, "kis_plaintext_ws_blocked"),
    ({"kis_app_key": ""}, "kis_credentials_missing"),
    ({"kis_app_secret": ""}, "kis_credentials_missing"),
    ({}, None),
])
def test_feed_gate_runs_before_calling_shared_approval(monkeypatch, override, expected):
    inputs = dict(provider="kis", live_enabled=True, kis_allow_unencrypted_ws=True,
                  kis_app_key=KEY, kis_app_secret=SECRET)
    client = object()
    feed = KisFeed(Settings(**{**inputs, **override}), object(), SimpleNamespace(client=client), lambda: False)
    calls = []

    async def shared(*args):
        calls.append(args)
        return APPROVAL

    monkeypatch.setattr(kis, "request_approval", shared)
    if expected:
        with pytest.raises(ProviderError, match="^" + expected + "$"):
            asyncio.run(feed._approval())
        assert calls == []
    else:
        assert asyncio.run(feed._approval()) == APPROVAL
        assert calls == [(client, KEY, SECRET)]
