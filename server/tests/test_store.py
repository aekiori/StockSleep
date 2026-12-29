from __future__ import annotations

import asyncio
import sqlite3
from decimal import Decimal

import pytest

from stocksleep.models import RuleWrite, price_decimal
from stocksleep.sender import OutboxDispatcher, SendError
from stocksleep.store import Conflict, Store

from conftest import RecordingSender, rule, tick


@pytest.mark.parametrize("direction,target,first,second", [
    ("lte", "100", "101", "99.99"),
    ("gte", "100", "99", "100.01"),
    ("lte", "100.0001", "100.0002", "100.0001"),
    ("gte", "100.0001", "100.0000", "100.0001"),
])
def test_skipped_threshold_and_exact_equality(store, clock, direction, target, first, second):
    store.write_rule("rule-1", rule(target=target, direction=direction))
    assert store.ingest(tick(clock, first), 60_000) == []
    clock.advance()
    events = store.ingest(tick(clock, second, "trade-2"), 60_000)
    assert len(events) == 1
    assert events[0]["trigger_price"] == second
    assert events[0]["target_price"] == target
    assert events[0]["expires_at"] == clock() + 60_000
    assert events[0]["is_test"] is True
    assert store.get_rule("rule-1")["enabled"] is False
    assert store.get_rule("rule-1")["triggered"] is True


def test_decimal_precision_is_not_rounded(store, clock):
    target = "1.000000000000000000000000000001"
    higher = "1.000000000000000000000000000002"
    store.write_rule("precise", rule(target=target))
    assert Decimal(higher) > Decimal(target)
    assert store.ingest(tick(clock, higher), 60_000) == []
    clock.advance()
    events = store.ingest(tick(clock, target, "exact"), 60_000)
    assert events[0]["trigger_price"] == target


@pytest.mark.parametrize("price", ["0", "-1", "NaN", "Infinity", "1e-2", " 1.5", "1.", ".5", "01", 1.5])
def test_nonpositive_nondecimal_and_float_prices_rejected(price):
    with pytest.raises(ValueError):
        price_decimal(price)


def test_one_event_per_activation_and_durable_same_tick_dedup(store, clock):
    store.write_rule("rule-1", rule())
    event = store.ingest(tick(clock, "99"), 60_000)[0]
    assert store.ingest(tick(clock, "99"), 60_000) == []
    assert store.ingest(tick(clock, "98", "second"), 60_000) == []
    assert store.get_rule("rule-1")["triggered_event_id"] == event["event_id"]
    restarted = Store(store.database, store.device_id, clock)
    restarted.initialize()
    assert restarted.ingest(tick(clock, "99"), 60_000) == []
    assert restarted.outbox_summary()["counts"] == {"pending": 1}


def test_idempotent_original_write_after_trigger_does_not_rearm(store, clock):
    original = rule()
    store.write_rule("rule-1", original)
    event = store.ingest(tick(clock, "99"), 60_000)[0]
    accepted = store.write_rule("rule-1", original)
    assert accepted["version"] == 1 and accepted["enabled"] is False and accepted["triggered"] is True
    assert store.check_write("rule-1", original) == accepted
    assert store.ingest(tick(clock, "98", "new-print"), 60_000) == []
    assert store.get_rule("rule-1")["triggered_event_id"] == event["event_id"]


def test_observed_tick_cannot_be_reused_even_with_same_millisecond_rearm(store, clock):
    store.write_rule("rule-1", rule(target="90"))
    observed = tick(clock, "95")
    assert store.ingest(observed, 60_000) == []
    store.write_rule("rule-1", rule(version=2, activation="activation-2", target="96"))
    assert store.ingest(observed, 60_000) == []
    assert len(store.ingest(tick(clock, "95", "different-trade-same-instant"), 60_000)) == 1


def test_freshness_after_registration_off_rearm_and_old_market_time(store, clock):
    prior_time = clock()
    clock.advance()
    store.write_rule("rule-1", rule())
    assert store.ingest(tick(clock, "90", "prior", at=prior_time), 60_000) == []
    store.write_rule("rule-1", rule(version=2, activation="off", enabled=False))
    clock.advance()
    assert store.ingest(tick(clock, "90", "off-print"), 60_000) == []
    store.write_rule("rule-1", rule(version=3, activation="rearmed"))
    accepted = store.get_rule("rule-1")
    assert accepted["enabled"] is True and accepted["triggered"] is False
    assert store.ingest(tick(clock, "90", "old-on-new", at=prior_time), 60_000) == []
    clock.advance()
    event = store.ingest(tick(clock, "90", "valid-new"), 60_000)[0]
    assert event["activation_id"] == "rearmed" and event["rule_version"] == 3


def test_versions_activation_history_and_permanent_tombstones(store, clock):
    original = rule()
    store.write_rule("rule-1", original)
    assert store.write_rule("rule-1", original)["version"] == 1
    with pytest.raises(Conflict, match="Conflicting"):
        store.write_rule("rule-1", rule(target="80"))
    with pytest.raises(Conflict, match="activation_id"):
        store.write_rule("rule-1", rule(version=2))
    store.write_rule("rule-1", rule(version=2, activation="deleted", enabled=False, deleted=True))
    with pytest.raises(Conflict, match="Stale"):
        store.write_rule("rule-1", original)
    with pytest.raises(Conflict, match="tombstone"):
        store.write_rule("rule-1", rule(version=3, activation="resurrection"))
    assert store.rules()[0]["deleted"] is True
    clock.advance()
    assert store.ingest(tick(clock, "90"), 60_000) == []


def test_out_of_order_tick_and_same_nanosecond_distinct_trade(store, clock):
    store.write_rule("rule-1", rule())
    assert store.ingest(tick(clock, "101", "newer"), 60_000) == []
    assert store.ingest(tick(clock, "90", "older", at=clock() - 1), 60_000) == []
    assert len(store.ingest(tick(clock, "90", "other-trade"), 60_000)) == 1


def test_simultaneous_rules_produce_distinct_events_and_outbox_rows(store, clock):
    store.write_rule("a", rule(activation="a"))
    store.write_rule("b", rule(activation="b", target="99"))
    events = store.ingest(tick(clock, "98"), 60_000)
    assert {event["rule_id"] for event in events} == {"a", "b"}
    assert len({event["event_id"] for event in events}) == 2
    assert store.outbox_summary()["counts"] == {"pending": 2}


def test_trigger_event_and_outbox_rollback_together_on_storage_failure(store, clock):
    store.write_rule("rule-1", rule())
    with sqlite3.connect(store.database) as conn:
        conn.execute("CREATE TRIGGER reject_outbox BEFORE INSERT ON outbox BEGIN SELECT RAISE(ABORT,'test-storage-failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="test-storage-failure"):
        store.ingest(tick(clock, "90"), 60_000)
    with sqlite3.connect(store.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM observed_trades").fetchone()[0] == 0
        assert conn.execute("SELECT active,fired_event_id FROM activations").fetchone() == (1, None)
        conn.execute("DROP TRIGGER reject_outbox")
    assert store.get_rule("rule-1")["enabled"] is True
    assert len(store.ingest(tick(clock, "90"), 60_000)) == 1


def test_outbox_restarts_resends_same_id_and_ack_stops_it(store, clock):
    store.write_rule("rule-1", rule())
    store.register_device("fixture-registration-token")
    event = store.ingest(tick(clock, "90"), 60_000)[0]
    sender = RecordingSender()
    assert asyncio.run(OutboxDispatcher(store, sender).dispatch_once()) == 1
    assert sender.messages[0]["event_id"] == event["event_id"]
    assert all(isinstance(value, str) for value in sender.messages[0].values())
    assert sender.messages[0]["is_test"] == "true"
    restarted = Store(store.database, store.device_id, clock)
    restarted.initialize()
    assert asyncio.run(OutboxDispatcher(restarted, sender).dispatch_once()) == 0
    clock.advance(5000)
    assert asyncio.run(OutboxDispatcher(restarted, sender).dispatch_once()) == 1
    assert sender.messages[1] == sender.messages[0]
    restarted.ack(event["event_id"], "received")
    clock.advance(5000)
    assert asyncio.run(OutboxDispatcher(restarted, sender).dispatch_once()) == 0
    assert restarted.event(event["event_id"])["ack_stage"] == "received"
    with sqlite3.connect(store.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM outbox_attempts WHERE outcome='fcm_accepted'").fetchone()[0] == 2


def test_restart_recovers_claim_interrupted_before_send_receipt(store, clock):
    store.write_rule("rule-1", rule())
    event = store.ingest(tick(clock, "90"), 60_000)[0]
    claim = store.claim_delivery()[0]
    assert claim["event"]["event_id"] == event["event_id"]
    restarted = Store(store.database, store.device_id, clock)
    restarted.initialize()
    assert restarted.claim_delivery()[0]["event"]["event_id"] == event["event_id"]
    with sqlite3.connect(store.database) as conn:
        assert conn.execute("SELECT outcome FROM outbox_attempts WHERE attempt=1").fetchone()[0] == "interrupted"


def test_old_and_duplicate_acks_are_monotonic_and_do_not_disable_rearm(store, clock):
    store.write_rule("rule-1", rule())
    old = store.ingest(tick(clock, "90"), 60_000)[0]
    clock.advance()
    store.write_rule("rule-1", rule(version=2, activation="new-activation"))
    assert store.ack(old["event_id"], "dismissed")["stage"] == "dismissed"
    assert store.ack(old["event_id"], "playback_requested")["stage"] == "dismissed"
    assert store.ack(old["event_id"], "received")["applied"] is False
    assert store.ack(old["event_id"], "dismissed")["applied"] is False
    assert store.get_rule("rule-1")["enabled"] is True
    assert store.get_rule("rule-1")["activation_id"] == "new-activation"
    clock.advance()
    assert len(store.ingest(tick(clock, "90", "new-trade"), 60_000)) == 1
    with sqlite3.connect(store.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ack_history").fetchone()[0] == 4


def test_pending_expiry_is_preserved_but_never_delivered(store, clock):
    store.write_rule("rule-1", rule())
    store.register_device("fixture-token")
    event = store.ingest(tick(clock, "90"), 60_000)[0]
    clock.advance(60_000)
    sender = RecordingSender()
    assert asyncio.run(OutboxDispatcher(store, sender).dispatch_once()) == 0
    assert sender.messages == []
    assert store.outbox_summary()["counts"] == {"expired": 1}
    assert store.event(event["event_id"])["event_id"] == event["event_id"]
    assert store.get_rule("rule-1")["enabled"] is False


@pytest.mark.parametrize("mutation", ["off", "delete", "ack"])
def test_send_completion_cannot_reverse_inflight_invalidation(store, clock, mutation):
    store.write_rule("rule-1", rule())
    store.register_device("fixture-token")
    event = store.ingest(tick(clock, "90"), 60_000)[0]

    class MutatingSender(RecordingSender):
        async def send(self, payload, token, now_ms):
            if mutation == "ack":
                store.ack(event["event_id"], "dismissed")
            else:
                store.write_rule("rule-1", rule(version=2, activation="new", enabled=False, deleted=mutation == "delete"))
            return await super().send(payload, token, now_ms)

    sender = MutatingSender()
    asyncio.run(OutboxDispatcher(store, sender).dispatch_once())
    assert store.outbox_summary()["counts"] == {"acknowledged" if mutation == "ack" else "invalidated": 1}
    assert store.get_rule("rule-1")["enabled"] is False
    clock.advance(5000)
    assert asyncio.run(OutboxDispatcher(store, sender).dispatch_once()) == 0


def test_invalid_registration_token_is_disabled_until_replaced(store, clock):
    store.write_rule("rule-1", rule())
    store.register_device("old-fixture-token")
    store.ingest(tick(clock, "90"), 60_000)

    class InvalidSender(RecordingSender):
        async def send(self, event, token, now_ms):
            raise SendError("fcm_unregistered", invalid_token=True)

    assert asyncio.run(OutboxDispatcher(store, InvalidSender()).dispatch_once()) == 0
    assert store.device_token() is None
    store.register_device("replacement-fixture-token")
    assert store.device_token() == "replacement-fixture-token"
    store.register_device("")
    assert store.device_token() is None


def test_delivery_failure_health_persists_restart_and_clears_only_after_acceptance(store, clock):
    from stocksleep.app import Runtime
    from stocksleep.config import Settings

    store.write_rule("rule-1", rule())
    store.register_device("fixture-token")
    store.ingest(tick(clock, "90"), 60_000)

    class FirebaseShapeSender(RecordingSender):
        kind = "firebase_admin"  # Explicit test double for readiness contract.
        fail = True

        async def send(self, event, token, now_ms):
            if self.fail:
                raise SendError("fcm_PermissionDeniedError")
            return await super().send(event, token, now_ms)

    sender = FirebaseShapeSender()
    settings = Settings(device_id=store.device_id, database=store.database, test_mode=True)
    runtime = Runtime(settings, store, sender, None, clock)
    runtime.outbox_state = "running"
    # A newly started loop has not yet demonstrated any completed progress.
    assert runtime.delivery_ready() is False
    assert runtime.delivery_can_attempt() is True
    assert asyncio.run(runtime.dispatcher.dispatch_once()) == 0
    assert runtime.delivery_ready() is False
    health = runtime.health()["delivery"]["send_state"]
    assert health["last_error"] == "fcm_PermissionDeniedError" and health["last_error_at"] == clock()
    restarted = Store(store.database, store.device_id, clock)
    restarted.initialize()
    restarted_runtime = Runtime(settings, restarted, sender, None, clock)
    restarted_runtime.outbox_state = "running"
    assert restarted_runtime.delivery_ready() is False
    assert restarted_runtime.delivery_can_attempt() is True
    clock.advance(5000)
    sender.fail = False
    assert asyncio.run(restarted_runtime.dispatcher.dispatch_once()) == 1
    assert restarted_runtime.delivery_ready() is True
    assert restarted.delivery_health()["last_error"] is None
    assert restarted.delivery_health()["last_accepted_at"] == clock()
