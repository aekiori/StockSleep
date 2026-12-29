"""SQLite integration tests using synthetic, pre-admitted TradeTicks."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from decimal import Decimal, localcontext

import pytest

from stocksleep.models import RuleWrite, fcm_data
from stocksleep.movement import MINUTE_NS, price_order
from stocksleep.store import Conflict, Store

from conftest import rule, tick


def movement(direction="rise", *, percent="5", minutes=1, version=1, symbol="AAPL", enabled=True, deleted=False):
    return RuleWrite(symbol=symbol, direction=direction, window_minutes=minutes, change_percent=percent,
                     activation_id=f"activation-{version}", version=version, enabled=enabled, deleted=deleted)


@pytest.mark.parametrize("direction,prices,reference", [
    ("rise", ["103", "100.00", "104", "105"], "100.00"),
    ("fall", ["97", "100.00", "96", "95"], "100.00"),
    ("rise", ["101", "99", "103", "106"], "99"),
    ("fall", ["99", "101", "96", "94"], "101"),
])
def test_interior_extreme_and_skipped_or_exact_threshold(store, clock, direction, prices, reference):
    store.write_rule("m", movement(direction))
    for index, price in enumerate(prices):
        clock.advance(100)
        events = store.ingest(tick(clock, price, str(index)), 60_000)
        if index < 3:
            assert events == []
    event, = events
    assert event["reference_price"] == reference and event["reference_market_event_time"] == clock() - 200
    assert event["trigger_price"] == prices[-1] and event["market_event_time"] == clock()
    assert "target_price" not in event
    assert store.get_rule("m")["triggered_event_id"] == event["event_id"]


@pytest.mark.parametrize("minutes", [1, 390])
@pytest.mark.parametrize("extra_ns", [0, 1])
def test_exact_inclusive_market_ns_boundary_and_no_wall_clock_substitution(store, clock, minutes, extra_ns):
    store.write_rule("m", movement(minutes=minutes))
    start = tick(clock, "100", "start")
    assert store.ingest(start, 60_000) == []
    clock.advance(minutes * 60_000 + 500)
    end = replace(start, price="105", market_time_ns=start.market_time_ns + minutes * MINUTE_NS + extra_ns,
                  trade_key="end")
    events = store.ingest(end, 60_000)
    if extra_ns:
        assert events == []
        event, = store.ingest(replace(end, price="111", trade_key="next"), 60_000)
        assert event["reference_price"] == "105"
    else:
        event, = events
        assert event["reference_price"] == "100" and event["detected_at"] - event["market_event_time"] == 500


@pytest.mark.parametrize("direction,almost,exact", [
    ("rise", "100.000000000000" + "9" * 110, "100.000000000001"),
    ("fall", "99.999999999999" + "0" * 109 + "1", "99.999999999999"),
])
def test_exact_ratio_does_not_round_even_with_low_context(store, clock, direction, almost, exact):
    with localcontext() as ctx:
        ctx.prec = 4
        store.write_rule("precise", movement(direction, percent="0.000000000001"))
        assert store.ingest(tick(clock, "100", "base"), 60_000) == []
        assert store.ingest(tick(clock, almost, "almost"), 60_000) == []
        event, = store.ingest(tick(clock, exact, "exact"), 60_000)
        assert event["trigger_price"] == exact and event["reference_price"] == "100"


def test_sql_price_key_matches_decimal_for_scales_magnitudes_and_equal_representations():
    prices = ["0.01", "0.109", "10", "1", "0.1", "1.0000", "100.1", "10.201", "10.2001", "9.99",
              "0." + "0" * 125 + "1", "9" * 128, "1" + "0" * 127, "0.10000000", "0.10000001"]
    assert sorted(prices, key=price_order) == sorted(prices, key=Decimal)
    assert price_order("1") == price_order("1.00")


def test_only_accepted_after_registration_not_earlier_duplicate_or_reversed(store, clock):
    store.write_rule("m", movement())
    assert store.ingest(tick(clock, "1", "old", at=clock() - 1), 60_000) == []
    clock.advance()
    first = tick(clock, "100", "one")
    assert store.ingest(first, 60_000) == []
    assert store.ingest(replace(first, price="1"), 60_000) == []
    assert store.ingest(replace(first, market_time_ns=first.market_time_ns - 1, price="1", trade_key="late"),
                        60_000) == []
    assert store.ingest(tick(clock, "104", "two"), 60_000) == []
    event, = store.ingest(tick(clock, "105", "three"), 60_000)
    assert event["reference_market_event_time"] == event["market_event_time"] == clock()
    assert event["reference_price"] == "100"


def test_rule_activation_does_not_inherit_earlier_same_instant_even_with_shared_id(store, clock):
    store.write_rule("old", movement())
    assert store.ingest(tick(clock, "100", "a"), 60_000) == []
    store.write_rule("new", movement())
    old, = store.ingest(tick(clock, "110", "b"), 60_000)
    assert old["rule_id"] == "old"
    assert store.write_rule("old", movement())["triggered"]
    assert not store.get_rule("new")["triggered"]
    new, = store.ingest(tick(clock, "116", "c"), 60_000)
    assert new["rule_id"] == "new" and new["reference_price"] == "110"


def test_rule_edit_off_rearm_ack_delete_and_retry_at_same_timestamp(store, clock):
    original = movement()
    store.write_rule("m", original)
    assert store.ingest(tick(clock, "100", "a"), 60_000) == []
    with pytest.raises(Conflict):
        store.write_rule("m", movement(percent="4"))
    store.write_rule("m", movement(version=2, percent="4"))
    assert store.ingest(tick(clock, "110", "b"), 60_000) == []
    store.write_rule("m", movement(version=3, enabled=False))
    assert store.ingest(tick(clock, "1", "off"), 60_000) == []
    armed = movement(version=4)
    store.write_rule("m", armed)
    assert store.ingest(tick(clock, "120", "c"), 60_000) == []
    assert store.check_write("m", armed) == store.write_rule("m", armed)
    event, = store.ingest(tick(clock, "126", "d"), 60_000)
    assert event["rule_version"] == 4 and event["reference_price"] == "120"
    assert store.write_rule("m", armed)["triggered"]
    assert store.ingest(tick(clock, "140", "consumed"), 60_000) == []
    store.write_rule("m", movement(version=5))
    assert store.outbox_summary()["counts"] == {"invalidated": 1}
    assert store.ingest(tick(clock, "150", "e"), 60_000) == []
    store.ack(event["event_id"], "dismissed")
    assert store.get_rule("m")["enabled"]
    store.write_rule("m", movement(version=6, enabled=False, deleted=True))
    assert store.ingest(tick(clock, "190", "f"), 60_000) == []
    with pytest.raises(Conflict, match="tombstone"):
        store.write_rule("m", movement(version=7))
    with pytest.raises(Conflict, match="Stale"):
        store.write_rule("m", original)
    assert store.claim_delivery() == []


def test_no_cross_source_test_or_rule_scoped_ticks(store, clock):
    store.write_rule("m", movement())
    store.write_rule("fixed", rule(target="1"))
    assert store.ingest(tick(clock, "50", "a"), 60_000, only_rule_id="fixed") == []
    assert store.ingest(tick(clock, "100", "b"), 60_000) == []
    assert store.ingest(tick(clock, "200", "b", source="other"), 300_000) == []
    assert store.ingest(replace(tick(clock, "300", "c"), is_test=False), 300_000) == []
    event, = store.ingest(tick(clock, "210", "d", source="other"), 300_000)
    assert event["reference_price"] == "200" and event["is_test"] is False


def test_reset_is_symbol_scoped_preserves_dedup_and_requires_two_new_prints(store, clock):
    for symbol in ("AAPL", "MSFT"):
        store.write_rule(symbol, movement(symbol=symbol))
        assert store.ingest(tick(clock, "100", symbol, symbol=symbol), 60_000) == []
    store.reset_movement_history(set())
    store.reset_movement_history({"AAPL", "ABSENT"})
    other, = store.ingest(tick(clock, "105", "other", symbol="MSFT"), 60_000)
    assert other["rule_id"] == "MSFT"
    assert store.ingest(tick(clock, "100", "AAPL"), 60_000) == []
    assert store.ingest(tick(clock, "110", "fresh"), 60_000) == []
    event, = store.ingest(tick(clock, "116", "next"), 60_000)
    assert event["reference_price"] == "110"


def test_restart_discards_unfired_history_preserves_pending_and_triggered(store, clock):
    store.write_rule("slow", movement(percent="10"))
    store.write_rule("fast", movement())
    assert store.ingest(tick(clock, "100", "a"), 60_000) == []
    first, = store.ingest(tick(clock, "105", "b"), 60_000)
    restarted = Store(store.database, store.device_id, clock)
    restarted.initialize()
    assert restarted.claim_delivery()[0]["event"] == first
    assert restarted.ingest(tick(clock, "100", "a"), 60_000) == []
    assert restarted.ingest(tick(clock, "120", "c"), 60_000) == []
    second, = restarted.ingest(tick(clock, "132", "d"), 60_000)
    assert second["rule_id"] == "slow" and second["reference_price"] == "120"


def test_different_windows_age_each_tick_and_keep_exact_boundary(store, clock):
    store.write_rule("one", movement(minutes=1))
    store.write_rule("two", movement(minutes=2))
    store.ingest(tick(clock, "100", "a"), 60_000)
    clock.advance(60_000)
    store.ingest(tick(clock, "103", "b"), 60_000)
    clock.advance(60_000)
    longer, = store.ingest(tick(clock, "105", "c"), 60_000)
    assert longer["rule_id"] == "two" and longer["reference_price"] == "100"
    with sqlite3.connect(store.database) as conn:
        rows = conn.execute("SELECT trade_key FROM movement_samples s JOIN movement_windows w "
                            "ON w.id=s.window_id WHERE w.rule_id='one' ORDER BY trade_key").fetchall()
    assert rows == [("b",), ("c",)]
    shorter, = store.ingest(tick(clock, "109", "d"), 60_000)
    assert shorter["rule_id"] == "one" and shorter["reference_price"] == "103"


def test_burst_expiry_ignores_stale_extremes_while_incremental_delete_is_incomplete(store, clock):
    store.write_rule("m", movement())
    store.ingest(tick(clock, "100", "first"), 60_000)
    with sqlite3.connect(store.database) as conn:
        window = conn.execute("SELECT id FROM movement_windows").fetchone()[0]
        conn.executemany("INSERT INTO movement_samples VALUES (?,?,?,?,?)", (
            (window, clock() * 1_000_000, f"bulk-{i}", "100", price_order("100")) for i in range(1500)
        ))
    clock.advance(59_000)
    assert store.ingest(tick(clock, "102", "valid"), 60_000) == []
    clock.advance(59_000)
    assert store.ingest(tick(clock, "105", "too-small"), 60_000) == []
    event, = store.ingest(tick(clock, "108", "hit"), 60_000)
    assert event["reference_price"] == "102"
    with sqlite3.connect(store.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM movement_samples WHERE price='100'").fetchone()[0] > 0


def test_maintenance_defers_bulk_deletion_for_first_send_and_preserves_reference_evidence(store, clock):
    store.write_rule("m", movement())
    store.ingest(tick(clock, "100", "ref"), 60_000)
    store.ingest(tick(clock, "101", "ordinary"), 60_000)
    # Bulk fixtures stress deletion limits only. The actual candidate, trigger,
    # outbox, and correction below all follow the normal transaction paths.
    with sqlite3.connect(store.database) as conn:
        window = conn.execute("SELECT id FROM movement_windows").fetchone()[0]
        conn.executemany("INSERT INTO movement_samples VALUES (?,?,?,?,?)", (
            (window, clock() * 1_000_000, f"bulk-{i}", "101", price_order("101")) for i in range(800)
        ))
    event, = store.ingest(tick(clock, "105", "hit"), 60_000)
    store.maintain()
    with sqlite3.connect(store.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM movement_samples").fetchone()[0] == 802
        assert conn.execute("SELECT COUNT(*) FROM movement_windows WHERE rule_id IS NOT NULL").fetchone()[0] == 0
    claimed, = store.claim_delivery()
    store.complete_delivery(event["event_id"], claimed["attempt"], message_id="fixture")
    store.maintain()
    with sqlite3.connect(store.database) as conn:
        assert 0 < conn.execute("SELECT COUNT(*) FROM movement_samples").fetchone()[0] < 802
    clock.advance(86_400_001)
    store.maintain()
    with sqlite3.connect(store.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM movement_samples").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM movement_windows").fetchone()[0] == 0
        assert sorted(row[0] for row in conn.execute("SELECT trade_key FROM observed_trades")) == ["hit", "ref"]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert store.retract("explicit_test", ["ref"], "AAPL", clock() * 1_000_000, "corrected") == 1
    assert store.event(event["event_id"])["retraction_kind"] == "corrected"


@pytest.mark.parametrize("direction,extreme,runner,miss,hit", [
    ("rise", "100", "102", "106", "108"), ("fall", "100", "98", "94", "93"),
])
def test_pending_extreme_cancellation_uses_next_valid_trade(store, clock, direction, extreme, runner, miss, hit):
    store.write_rule("m", movement(direction))
    assert store.ingest(tick(clock, extreme, "extreme"), 60_000) == []
    assert store.ingest(tick(clock, runner, "runner"), 60_000) == []
    assert store.retract("explicit_test", ["extreme", "corrected"], "AAPL", clock() * 1_000_000, "corrected") == 0
    assert store.ingest(tick(clock, extreme, "corrected"), 60_000) == []
    assert store.ingest(tick(clock, miss, "miss"), 60_000) == []
    event, = store.ingest(tick(clock, hit, "hit"), 60_000)
    assert event["reference_price"] == runner


@pytest.mark.parametrize("key", ["reference", "trigger"])
def test_retracted_reference_or_trigger_survives_restart_and_stops_resend(store, clock, key):
    store.write_rule("m", movement())
    store.ingest(tick(clock, "100", "reference"), 60_000)
    event, = store.ingest(tick(clock, "106", "trigger"), 60_000)
    restarted = Store(store.database, store.device_id, clock)
    restarted.initialize()
    restarted.maintain()
    claimed, = restarted.claim_delivery()
    assert claimed["event"] == event
    assert restarted.retract("other", [key], "AAPL", clock() * 1_000_000, "cancelled") == 0
    assert restarted.can_send(event["event_id"])
    assert restarted.retract("explicit_test", [key, key], "AAPL", clock() * 1_000_000, "cancelled") == 1
    assert not restarted.can_send(event["event_id"])
    restarted.complete_delivery(event["event_id"], claimed["attempt"], message_id="fixture")
    assert restarted.event(event["event_id"])["retraction_kind"] == "cancelled"
    assert restarted.get_rule("m")["triggered"] and not restarted.get_rule("m")["enabled"]
    assert restarted.outbox_summary()["counts"] == {"retracted": 1}


def test_outbox_rollback_atomic_wake_after_batch_commit_and_broken_callback(store, clock, caplog):
    store.write_rule("m", movement())
    store.write_rule("fixed", rule(direction="gte", target="105"))
    observed = []

    def wake():
        with sqlite3.connect(store.database) as conn:
            observed.append(conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0])
        raise RuntimeError("private callback details")

    store.on_events_committed = wake
    assert store.ingest(tick(clock, "100", "reference"), 60_000) == []
    with sqlite3.connect(store.database) as conn:
        conn.execute("CREATE TRIGGER reject_alert BEFORE INSERT ON outbox "
                     "BEGIN SELECT RAISE(ABORT,'forced-storage-failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="forced-storage-failure"):
        store.ingest(tick(clock, "105", "trigger"), 60_000)
    with sqlite3.connect(store.database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM movement_references").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM observed_trades").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM movement_windows WHERE rule_id='m'").fetchone()[0] == 1
        assert conn.execute("SELECT SUM(active) FROM activations").fetchone()[0] == 2
        conn.execute("DROP TRIGGER reject_alert")
    assert observed == []
    events = store.ingest(tick(clock, "105", "trigger"), 60_000)
    assert {event["rule_id"] for event in events} == {"m", "fixed"}
    assert observed == [2] and store.outbox_summary()["counts"] == {"pending": 2}
    assert "RuntimeError" in caplog.text and "private callback details" not in caplog.text
    assert store.ingest(tick(clock, "105", "trigger"), 60_000) == [] and observed == [2]


def test_old_schema_exact_requested_json_and_shape_survive_upgrade_and_kind_change(tmp_path, clock):
    # A fresh, isolated copy of the original tables with pre-change JSON.
    # Construct independently of today's RuleWrite and SCHEMA.
    db = tmp_path / "old.db"
    requested = ('{"activation_id":"activation-1","currency":"USD","deleted":false,"direction":"lte",'
                 '"enabled":true,"symbol":"AAPL","target_price":"100","version":1}')
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE rules (
             rule_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, symbol TEXT NOT NULL, currency TEXT NOT NULL,
             target_price TEXT NOT NULL, direction TEXT NOT NULL, version INTEGER NOT NULL,
             activation_id TEXT NOT NULL, enabled INTEGER NOT NULL, deleted INTEGER NOT NULL,
             registered_at INTEGER NOT NULL, requested_json TEXT NOT NULL
            );
            CREATE TABLE activations (
             rule_id TEXT NOT NULL, activation_id TEXT NOT NULL, version INTEGER NOT NULL,
             registered_at INTEGER NOT NULL, active INTEGER NOT NULL, fired_event_id TEXT,
             PRIMARY KEY(rule_id, activation_id), FOREIGN KEY(rule_id) REFERENCES rules(rule_id)
            );
        """)
        conn.execute("INSERT INTO rules VALUES ('legacy','unit','AAPL','USD','100','lte',1,'activation-1',1,0,?,?)",
                     (clock(), requested))
        conn.execute("INSERT INTO activations VALUES ('legacy','activation-1',1,?,1,NULL)", (clock(),))
    store = Store(db, "unit", clock)
    store.initialize()
    assert json.loads(requested) == rule().model_dump()
    fixed = store.check_write("legacy", rule())
    assert fixed == store.write_rule("legacy", rule())
    assert not {"window_minutes", "change_percent"} & fixed.keys()
    event, = store.ingest(tick(clock, "100", "legacy"), 60_000)
    assert set(fcm_data(event)) == {"event_id", "rule_id", "rule_version", "activation_id", "symbol", "currency",
                                    "target_price", "trigger_price", "direction", "market_event_time",
                                    "detected_at", "expires_at", "is_test"}
    assert store.write_rule("legacy", rule())["triggered"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT requested_json FROM rules").fetchone()[0] == requested
    assert "target_price" not in store.write_rule("legacy", movement(version=2))
    assert store.ingest(tick(clock, "120", "first"), 60_000) == []
    fixed = store.write_rule("legacy", rule(version=3, activation="fixed-again"))
    assert fixed["target_price"] == "100" and "window_minutes" not in fixed
    assert store.ingest(tick(clock, "99", "fixed"), 60_000)[0]["direction"] == "lte"
