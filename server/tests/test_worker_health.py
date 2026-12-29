from __future__ import annotations

import asyncio
from dataclasses import replace

from stocksleep.app import Runtime
from stocksleep.config import Settings
from stocksleep.sender import OutboxDispatcher

from conftest import rule, tick


class FirebaseShapeSender:
    """Readiness fixture only. No SDK, credentials, or network call."""

    ready = True
    kind = "firebase_admin"

    async def send(self, event, token, now_ms):
        return "projects/fixture/messages/accepted"

    def close(self):
        pass


class FreshFeedFixture:
    """Keep provider state fixed so these tests isolate delivery health."""

    def ready_for(self, symbol):
        return True

    def status(self):
        return {"kind": "explicit_readiness_fixture", "state": "fixture"}


def make_runtime(store, clock, sender=None):
    store.register_device("fixture-token")
    store.write_rule("watched", rule(target="90"))
    settings = Settings(device_id=store.device_id, database=store.database,
                        live_enabled=True, max_event_age_seconds=60, max_trade_age_seconds=5)
    runtime = Runtime(settings, store, sender or FirebaseShapeSender(), None, clock)
    runtime.feed = FreshFeedFixture()
    runtime.outbox_state = "running"
    return runtime


def test_progress_budget_assumptions_match_the_pinned_admin_sdk():
    # Verify the external timeout/retry facts used for the health budget. The
    # SDK is imported without constructing credentials or a Firebase app.
    from firebase_admin import _http_client

    retry = _http_client.DEFAULT_RETRY_CONFIG
    assert _http_client.DEFAULT_TIMEOUT_SECONDS == 120
    assert (retry.connect, retry.read, retry.status) == (1, 1, 4)
    assert OutboxDispatcher.SEND_PROGRESS_BUDGET_SECONDS == 1800


def test_idle_worker_staleness_hides_monitoring_and_fresh_progress_recovers(store, clock):
    runtime = make_runtime(store, clock)
    assert asyncio.run(runtime.dispatcher.dispatch_once()) == 0
    assert runtime.health()["delivery"]["ready"] is True
    assert runtime.monitoring(store.get_rule("watched")) is True
    clock.advance(5001)
    health = runtime.health()
    assert health["delivery"]["ready"] is False
    assert health["monitoring"] is False
    assert runtime.delivery_can_attempt() is True
    assert health["delivery"]["worker_progress"]["state"] == "idle_progress_stale"
    assert asyncio.run(runtime.dispatcher.dispatch_once()) == 0
    assert runtime.delivery_ready() is True
    assert runtime.monitoring(store.get_rule("watched")) is True


def test_never_checked_worker_and_actual_loop_error_are_unready_then_recover(store, clock, monkeypatch):
    runtime = make_runtime(store, clock)
    assert runtime.delivery_ready() is False
    original_maintain = store.maintain
    failed = asyncio.Event()
    recovered = asyncio.Event()

    def fail_once():
        monkeypatch.setattr(store, "maintain", maintained)
        failed.set()
        raise RuntimeError("fixture-maintenance-failure")

    def maintained():
        original_maintain()
        recovered.set()

    monkeypatch.setattr(store, "maintain", fail_once)
    runtime.settings = replace(runtime.settings, outbox_poll_seconds=0.01)

    async def exercise():
        worker = asyncio.create_task(runtime.run_outbox())
        try:
            await asyncio.wait_for(failed.wait(), 1)
            health = runtime.health()
            assert health["delivery"]["worker_state"] == "error"
            assert health["delivery"]["last_error"] == "outbox_RuntimeError"
            assert health["delivery"]["ready"] is False and health["monitoring"] is False
            await asyncio.wait_for(recovered.wait(), 1)
            assert runtime.delivery_ready() is True
            assert runtime.monitoring(store.get_rule("watched")) is True
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        assert runtime.outbox_state == "stopped"
        assert runtime.delivery_ready() is False

    asyncio.run(exercise())


def test_normal_inflight_send_stays_ready_until_event_expiry_without_cancelling_or_rearming(store, clock):
    started = asyncio.Event()
    release = asyncio.Event()

    class AwaitingSender(FirebaseShapeSender):
        calls = 0

        async def send(self, event, token, now_ms):
            self.calls += 1
            started.set()
            await release.wait()
            return await super().send(event, token, now_ms)

    sender = AwaitingSender()
    runtime = make_runtime(store, clock, sender)
    store.write_rule("sending", rule())
    event = store.ingest(tick(clock, "95"), 60_000)[0]

    async def exercise():
        pending = asyncio.create_task(runtime.dispatcher.dispatch_once())
        try:
            await asyncio.wait_for(started.wait(), 1)
            clock.advance(10_000)
            health = runtime.health()
            assert health["delivery"]["ready"] is True
            assert health["monitoring"] is True
            assert health["delivery"]["worker_progress"]["state"] == "awaiting_send"
            assert health["delivery"]["worker_progress"]["send_deadline_at"] == event["expires_at"]
            clock.advance(50_000)
            health = runtime.health()
            assert health["delivery"]["ready"] is False and health["monitoring"] is False
            assert runtime.delivery_can_attempt() is True
            assert not pending.done() and sender.calls == 1
            assert store.outbox_summary()["counts"] == {"sending": 1}
            assert store.get_rule("sending")["triggered"] is True
            assert store.get_rule("sending")["enabled"] is False
        finally:
            release.set()
            await pending
        assert store.outbox_summary()["counts"] == {"expired": 1}
        assert runtime.delivery_ready() is True
        assert runtime.monitoring(store.get_rule("watched")) is True
        assert store.get_rule("sending")["enabled"] is False

    asyncio.run(exercise())


def test_send_progress_budget_also_bounds_long_lived_events(store, clock):
    started = asyncio.Event()
    release = asyncio.Event()

    class AwaitingSender(FirebaseShapeSender):
        async def send(self, event, token, now_ms):
            started.set()
            await release.wait()
            return await super().send(event, token, now_ms)

    runtime = make_runtime(store, clock, AwaitingSender())
    store.write_rule("sending", rule())
    event = store.ingest(tick(clock, "95"), 3_600_000)[0]

    async def exercise():
        pending = asyncio.create_task(runtime.dispatcher.dispatch_once())
        try:
            await asyncio.wait_for(started.wait(), 1)
            progress = runtime.health()["delivery"]["worker_progress"]
            assert progress["send_progress_budget_seconds"] == 1800
            assert progress["send_deadline_at"] < event["expires_at"]
            clock.advance(1_799_999)
            assert runtime.delivery_ready() is True
            clock.advance(1)
            assert runtime.delivery_ready() is False
            assert runtime.health()["delivery"]["worker_progress"]["state"] == "send_progress_stale"
            assert runtime.delivery_can_attempt() is True and not pending.done()
        finally:
            release.set()
            await pending
        assert runtime.delivery_ready() is True

    asyncio.run(exercise())


def test_each_attempt_refreshes_progress_during_a_slow_batch(store, clock):
    sender = FirebaseShapeSender()
    runtime = make_runtime(store, clock, sender)
    for identity in ["first", "second"]:
        store.write_rule(identity, rule())
    events = store.ingest(tick(clock, "95"), 120_000)
    assert len(events) == 2
    observed = []

    async def slow_send(event, token, now_ms):
        observed.append(runtime.health()["delivery"]["worker_progress"])
        clock.advance(10_000)
        # Acknowledge these fixtures so the existing 5s resend policy does not
        # turn a deliberately slow two-event batch into repeated deliveries.
        store.ack(event["event_id"], "received")
        return "projects/fixture/messages/" + event["event_id"]

    sender.send = slow_send
    assert asyncio.run(runtime.dispatcher.dispatch_once()) == 2
    assert len(observed) == 2
    assert observed[1]["last_progress_at"] - observed[0]["last_progress_at"] == 10_000
    assert all(row["state"] == "awaiting_send" and row["ready"] for row in observed)
    assert runtime.health()["delivery"]["worker_progress"]["last_progress_at"] == clock()
    assert runtime.delivery_ready() is True
