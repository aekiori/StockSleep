"""Real Store/dispatcher with an artificial clock, isolated SQLite and no network."""
from __future__ import annotations

import asyncio
import sqlite3
import threading
from contextlib import contextmanager

import pytest
from firebase_admin import messaging

from conftest import RecordingSender, rule, tick
from stocksleep.models import RuleWrite
from stocksleep.sender import FirebaseSender, OutboxDispatcher, SendError


@pytest.fixture
def live(store):
    store.start_live_io()
    try:
        store.register_device("fixture-token")
        yield store
    finally:
        store.stop_live_io()


def queue(store, clock, name="wake"):
    store.write_rule(name, rule(activation=name))
    event, = store.ingest(tick(clock, "98", name), 300_000)
    return event


def test_lost_acks_and_slow_notice_retries_do_not_starve_the_grouped_alarm(live, clock):
    for name, target in (("n1", "100"), ("n2", "99")):
        live.write_rule(name, RuleWrite(symbol="AAPL", direction="lte", target_price=target,
                                        enabled=True, activation_id=name, version=1, options={"action": "notify"}))
    live.write_rule("wake", RuleWrite(symbol="AAPL", direction="any", enabled=True, activation_id="wake",
                                      version=1, conditions=[
                                          dict(direction="rise", window_minutes=1, change_percent="2"),
                                          dict(direction="fall", window_minutes=1, change_percent="2")]))
    start = clock()
    calls = []
    first, = live.ingest(tick(clock, "100", "t1"), 300_000)
    events = [first]

    class SlowSender(RecordingSender):
        async def send(self, event, token, now_ms):
            assert now_ms < event["expires_at"] == event["detected_at"] + 300_000
            calls.append((event["event_id"], now_ms - start))
            if len(calls) == 1:
                for price in ("99", "98"):
                    clock.advance()
                    more, = live.ingest(tick(clock, price, price), 300_000)
                    events.append(more)
            clock.value = now_ms + 8000
            return "fixture-accepted"

    dispatcher = OutboxDispatcher(live, SlowSender())
    while clock() < start + 302_000:
        assert asyncio.run(dispatcher.dispatch_once()) > 0
    assert [e["rule_id"] for e in events] == ["n1", "n2", "wake"]
    assert events[2]["condition_index"] == 2
    assert calls[:3] == [(e["event_id"], 8000 * i) for i, e in enumerate(events)]
    assert all(sum(identity == e["event_id"] for identity, _ in calls) > 1 for e in events)
    assert live.outbox_summary()["counts"] == {"expired": 3}
    with live._connection() as conn:
        assert conn.execute("SELECT fcm_accepted_at FROM outbox WHERE event_id=?",
                            (events[2]["event_id"],)).fetchone()[0] == start + 24_000
    assert live.delivery_health()["last_accepted_at"] == clock()


def test_a_ready_retry_gets_a_turn_even_with_a_continuous_supply_of_first_sends(live, clock):
    original = queue(live, clock)
    sender = RecordingSender()
    assert asyncio.run(OutboxDispatcher(live, sender).dispatch_once()) == 1
    clock.advance(5000)
    queue(live, clock, "new-0")  # tie with the retry

    class BusySender(RecordingSender):
        async def send(self, event, token, now_ms):
            result = await super().send(event, token, now_ms)
            live.ack(event["event_id"], "received")
            clock.advance(1)
            queue(live, clock, f"new-{len(self.messages)}")
            return result

    busy = BusySender()
    assert asyncio.run(OutboxDispatcher(live, busy).dispatch_once()) == 20
    assert busy.messages[0]["rule_id"] == "new-0"
    assert busy.messages[1]["event_id"] == original["event_id"]
    assert len({message["event_id"] for message in busy.messages}) == 20


@pytest.mark.parametrize("stage", ["before_send", "accepted", "rejected"])
@pytest.mark.parametrize("change, status", [
    (None, "accepted"), ("ack", "acknowledged"), ("off", "invalidated"), ("delete", "invalidated"),
    ("rearm", "invalidated"), ("correction", "retracted"), ("expiry", "expired"),
])
def test_interrupted_sqlite_attempt_recovers_only_if_still_eligible(live, clock, monkeypatch, stage, change, status):
    event = queue(live, clock)
    identity = event["event_id"]
    first = clock()

    class Sender(RecordingSender):
        async def send(self, event, token, now_ms):
            result = await super().send(event, token, now_ms)
            if stage == "rejected" and len(self.messages) == 1:
                raise SendError("fixture-error")
            return result

    sender = Sender()
    dispatcher = OutboxDispatcher(live, sender)
    if stage == "before_send":
        original = live.can_send

        def interrupt_once(key):
            monkeypatch.setattr(live, "can_send", original)
            with live._connection() as conn:
                conn.set_progress_handler(lambda: 1, 1)
            return original(key)

        monkeypatch.setattr(live, "can_send", interrupt_once)
    else:
        with live._connection() as conn:
            conn.execute("CREATE TRIGGER reject_receipt BEFORE UPDATE ON outbox_attempts "
                         "BEGIN SELECT RAISE(ABORT,'receipt write failed'); END")
    with pytest.raises(sqlite3.Error, match="interrupted|receipt write failed"):
        asyncio.run(dispatcher.dispatch_once())
    assert live.outbox_summary()["counts"] == {"sending": 1}
    if stage != "before_send":
        with pytest.raises(sqlite3.IntegrityError, match="receipt write failed"):
            live.maintain()  # a second failed reconciliation must retain the receipt
        with live._connection() as conn:
            conn.execute("DROP TRIGGER reject_receipt")
    if change == "ack":
        live.ack(identity, "dismissed")
    elif change in {"off", "delete", "rearm"}:
        live.write_rule("wake", rule(version=2, activation="new", enabled=change == "rearm", deleted=change == "delete"))
    elif change == "correction":
        assert live.retract("explicit_test", ["wake"], "AAPL", first * 1_000_000, "correction") == 1
    clock.advance(300_000 if change == "expiry" else 1000)
    # A replacement dispatcher in the same process also reconciles the original
    # attempt. Keep the receipt's original backoff, time and immutable event ID.
    replacement = OutboxDispatcher(live, sender)
    assert asyncio.run(replacement.dispatch_once()) == int(change is None and stage == "before_send")
    clock.advance(4000)
    assert asyncio.run(replacement.dispatch_once()) == int(change is None and stage != "before_send")
    assert live.outbox_summary()["counts"] == {status: 1}
    assert [m["event_id"] for m in sender.messages] == [identity] * ((stage != "before_send") + (change is None))
    with live._connection() as conn:
        attempt = conn.execute("SELECT * FROM outbox_attempts WHERE attempt=1").fetchone()
        receipt = conn.execute("SELECT fcm_accepted_at FROM outbox").fetchone()[0]
    assert attempt["outcome"] == {"before_send": "interrupted", "accepted": "fcm_accepted", "rejected": "error"}[stage]
    if stage == "accepted":
        assert receipt == attempt["completed_at"] == first
    elif change:
        assert receipt is None
    assert live.get_rule("wake")["enabled"] is (change == "rearm")


@pytest.mark.parametrize("stage", ["claim", "completion"])
def test_ambiguous_commit_and_delayed_completion_cannot_overwrite_a_new_attempt(live, clock, monkeypatch, stage):
    event = queue(live, clock)
    key = event["event_id"]
    transaction = live._transaction

    @contextmanager
    def lost_return():
        with transaction() as conn:
            yield conn
        raise sqlite3.OperationalError("synthetic lost COMMIT reply")

    if stage == "completion":
        live.claim_delivery()
    with monkeypatch.context() as patch:
        patch.setattr(live, "_transaction", lost_return)
        with pytest.raises(sqlite3.OperationalError, match="lost COMMIT"):
            if stage == "claim":
                live.claim_delivery()
            else:
                live.complete_delivery(key, 1, message_id="real-receipt")
    clock.advance(5000)
    claim, = live.claim_delivery()
    assert claim == {"event": event, "attempt": 2}
    live.complete_delivery(key, 1, error_code="late-error")
    assert live.can_send(key) and live.delivery_health()["last_error"] is None
    with live._connection() as conn:
        row = conn.execute("SELECT outcome,fcm_message_id FROM outbox_attempts WHERE attempt=1").fetchone()
    assert tuple(row) == (("interrupted", None) if stage == "claim" else ("fcm_accepted", "real-receipt"))


def test_live_sdk_call_is_never_reclaimed_on_elapsed_time_or_cancellation(live, clock, monkeypatch):
    event = queue(live, clock)
    started = asyncio.Event()
    release = threading.Event()
    calls = []
    sender = FirebaseSender.__new__(FirebaseSender)
    sender._app, sender.ready = object(), True

    async def exercise():
        loop = asyncio.get_running_loop()

        def block(message, *, app):
            calls.append(message.data["event_id"])
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            return "fixture-result"

        monkeypatch.setattr(messaging, "send", block)
        owner = asyncio.create_task(OutboxDispatcher(live, sender).dispatch_once())
        try:
            await asyncio.wait_for(started.wait(), 3)
            clock.advance(31_000)
            assert live.claim_delivery() == []
            owner.cancel()
            await asyncio.sleep(0)
            assert not owner.done()
            owner.cancel()
            await asyncio.sleep(0)
            assert not owner.done()
            assert await OutboxDispatcher(live, sender).dispatch_once() == 0
            assert calls == [event["event_id"]]
            live.ack(event["event_id"], "received")
        finally:
            release.set()
            await asyncio.gather(owner, return_exceptions=True)
        assert owner.cancelled()
        assert await OutboxDispatcher(live, sender).dispatch_once() == 0
        assert live.outbox_summary()["counts"] == {"acknowledged": 1}
        with live._connection() as conn:
            assert conn.execute("SELECT fcm_accepted_at FROM outbox").fetchone()[0] == clock()
            assert conn.execute("SELECT fcm_message_id FROM outbox_attempts").fetchone()[0] == "fixture-result"

    asyncio.run(exercise())
