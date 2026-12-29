"""HDFSCNT0 fixtures exercise the production parser and SQLite rule engine.

No real socket, credential, notification library or user database is needed.
"""

import asyncio
import json
from datetime import datetime

import httpx
import pytest

from stocksleep import kis
from stocksleep.app import Runtime
from stocksleep.kis_catalog import session_anchors
from stocksleep.kis_daily import DailyClose
from stocksleep.kis_protocol import parse_print
from stocksleep.models import RuleWrite, TradeTick, fcm_data
from stocksleep.provider import NEW_YORK, epoch_ms
from stocksleep.sender import DisabledSender

from conftest import rule
from test_kis_feed import APPROVAL, KEY, PING, Socket, ack, create_feed, fields, frame, movement


def instant(utc):
    return epoch_ms(datetime.fromisoformat(utc))


def opening(at, *, last="103.00", first="103.00", sign="2", diff="3.00", rate="3.00", total=9001):
    result = fields(at, price=last, total=total, size=87)
    result[8:11] = [first, "110", "90"]
    result[12:15] = [sign, diff, rate]
    return result


def prepared(feed, at, price="100.00"):
    # A dated synthetic daily response. The real HTTPS sequence and its
    # failure paths are exercised with MockTransport in test_kis_advanced_daily.
    start, prior = session_anchors(datetime.fromtimestamp(at / 1000, NEW_YORK).date())
    feed.daily.cache["AAPL"] = DailyClose(KEY, start, prior, price, start - 1000)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("KIS advanced tests must remain offline")
    monkeypatch.setattr(kis, "_PinnedConnection", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", forbidden)


@pytest.mark.parametrize("opened,previous", [
    ("2026-03-09T13:30:00Z", "2026-03-06T21:00:00Z"),  # spring EDT
    ("2026-11-02T14:30:00Z", "2026-10-30T20:00:00Z"),  # autumn EST
    ("2026-04-06T13:30:00Z", "2026-04-02T20:00:00Z"),  # Good Friday
    ("2026-11-27T14:30:00Z", "2026-11-25T21:00:00Z"),  # Thanksgiving
    ("2026-11-30T14:30:00Z", "2026-11-27T18:00:00Z"),  # early close
    ("2026-12-28T14:30:00Z", "2026-12-24T18:00:00Z"),  # early close + holiday
    ("2027-01-04T14:30:00Z", "2026-12-31T21:00:00Z"),  # year boundary
    ("2027-11-29T14:30:00Z", "2027-11-26T18:00:00Z"),
])
def test_regular_session_boundaries_are_not_claimed_as_print_times(opened, previous):
    at = instant(opened) + 12_000
    item = parse_print(opening(at))
    assert item.tick.open_at == instant(opened) < item.tick.market_time_ms == at
    assert session_anchors(datetime.fromtimestamp(at / 1000, NEW_YORK).date()) == (instant(opened), instant(previous))
    assert item.tick.open_price == "103.00" and item.comparison_basis == "100.00"
    assert item.tick.previous_close_at is item.tick.previous_close is None
    assert item.tick.volume == item.volume == 87 and item.total == 9001
    assert item.tick.trade_key.endswith(":DNASAAPL:9001")


@pytest.mark.parametrize("stamp", [
    "2026-12-25T15:00:00Z", "2026-12-24T18:00:01Z", "2026-12-29T14:29:59Z", "2028-01-03T15:00:00Z",
])
def test_unreviewed_or_out_of_session_times_have_no_opening_anchors(stamp):
    tick = parse_print(opening(instant(stamp))).tick
    assert tick.open_price is tick.previous_close is tick.open_at is tick.previous_close_at is None


def test_unreviewed_previous_year_and_legacy_trade_do_not_get_fabricated_fields():
    at = instant("2026-01-02T14:30:00Z")
    tick = parse_print(opening(at)).tick
    assert tick.open_at == at and tick.previous_close is None and tick.previous_close_at is None
    old = TradeTick("AAPL", "12", at * 1_000_000, "fixture", "trade")
    assert old.volume is old.open_price is old.previous_close is old.open_at is old.previous_close_at is None


@pytest.mark.parametrize("last,sign,diff,rate,expected", [
    ("103.00", "2", "+3", "+3.00", "100.00"),
    ("97.00", "5", "3", "3.00", "100.00"),  # absolute values, direction unique
    ("97.0001", "5", "-2.9999", "-3.00", "100.0000"),
    ("99.99", "3", "0", "0.00", "99.99"),
    ("100.01", "2", "0.01", "+0.01", "100.00"),
    ("102.00", "2", "3.00", "3.03", "99.00"),  # rounded rate, use exact DIFF
    ("100.000000000000000000000000000031", "2", "+0.000000000000000000000000000021", "0.00",
     "100.000000000000000000000000000010"),
])
def test_previous_basis_requires_compatible_exact_amount_and_reported_rate(clock, last, sign, diff, rate, expected):
    item = parse_print(opening(clock(), last=last, sign=sign, diff=diff, rate=rate))
    assert item.comparison_basis == expected
    assert item.tick.previous_close is item.tick.previous_close_at is None
    assert item.tick.price == last


@pytest.mark.parametrize("sign,diff,rate", [
    ("", "3", "3"), ("X", "3", "3"), ("3", "3", "3"), ("3", "0", "1"),
    ("2", "-3", "3.00"), ("5", "+3", "3.00"), ("2", "3", "-3.00"),
    ("2", "3", ""), ("2", "", "3.00"), ("2", "0", "0"), ("2", "1e0", "3"),
    ("2", "NaN", "3.00"), ("2", "3.00", "Infinity"), ("2", "300", "3"),
    ("2", "3", "3.01"), ("2", "0.01", "0.01"), ("2", "9" * 129, "100.00"),
])
def test_missing_conflicting_or_ambiguous_basis_does_not_block_price_or_volume(clock, sign, diff, rate):
    item = parse_print(opening(clock(), sign=sign, diff=diff, rate=rate))
    assert item.comparison_basis is None
    tick = item.tick
    assert tick.previous_close is None and tick.previous_close_at is None
    assert tick.price == "103.00" and tick.volume == 87


@pytest.mark.parametrize("first", ["", "NaN", "0", "-3", "3e2", "111.00"])
def test_invalid_open_does_not_fall_back_to_first_observed_trade(clock, first):
    tick = parse_print(opening(clock(), first=first)).tick
    assert tick.open_price is tick.open_at is None
    assert tick.price == "103.00" and tick.previous_close is None


def option_rule(options, *, symbol="AAPL", direction="lte", **terms):
    return RuleWrite(symbol=symbol, direction=direction, options=options, version=1,
                     activation_id="advanced", enabled=True, **terms)


@pytest.mark.parametrize("direction,price,sign,amount,rate", [
    ("rise", "103.00", "2", "3.00", "3.00"), ("fall", "97.00", "5", "-3.00", "-3.00"),
])
def test_actual_open_gap_through_store_and_wire(store, clock, direction, price, sign, amount, rate):
    clock.value = instant("2026-12-28T14:29:59Z")
    store.write_rule("gap", option_rule({"anchor": "open_gap"}, direction=direction, change_percent="3"))
    feed = create_feed(store, clock)
    at = clock.advance()
    prepared(feed, at)
    data = opening(at, first=price, last=price, sign=sign, diff=amount, rate=rate)
    event, = feed.process_frame(frame(data, data))
    assert event["market_event_time"] == at and event["expires_at"] == at + 300_000
    assert event["trigger_price"] == price and event["reference_price"] == "100.00"
    assert event["reference_market_event_time"] == instant("2026-12-24T18:00:00Z")
    assert event["evidence"] == {"open_at": at, "open_price": price}
    wire = fcm_data(event)
    assert json.loads(wire["evidence"]) == event["evidence"]
    assert json.loads(wire["options"]) == {"anchor": "open_gap"}
    assert "window_minutes" not in wire and "target_price" not in wire
    assert store.outbox_summary()["counts"] == {"pending": 1}
    assert feed.rejections["duplicate_or_reversed_volume"] == 1


def test_first_print_at_five_seconds_compares_provider_open_not_last(store, clock):
    clock.value = instant("2026-12-28T14:30:00Z")
    store.write_rule("gap", option_rule({"anchor": "open_gap"}, direction="rise", change_percent="3"))
    feed = create_feed(store, clock)
    prepared(feed, clock())
    data = opening(clock.advance(5000), first="103.00", last="100.00", sign="3", diff="0", rate="0")
    event, = feed.process_frame(frame(data))
    assert event["trigger_price"] == "100.00" and event["evidence"]["open_price"] == "103.00"
    assert event["market_event_time"] == event["evidence"]["open_at"] + 5000


@pytest.mark.parametrize("case", ["late", "below_threshold_open", "absent_daily", "no_prior_session", "bad_first"])
def test_no_retroactive_open_trigger_but_ordinary_target_still_fires(store, clock, case):
    clock.value = instant("2026-01-02T14:30:00Z" if case == "no_prior_session" else "2026-12-28T14:30:00Z")
    store.write_rule("gap", option_rule({"anchor": "open_gap"}, direction="rise", change_percent="3"))
    store.write_rule("ordinary", rule(direction="gte", target="103"))
    feed = create_feed(store, clock)
    if case not in {"absent_daily", "no_prior_session"}:
        prepared(feed, clock(), "99" if case == "bad_first" else "100")
    if case == "late":
        clock.advance(6000)
    data = opening(clock())
    if case == "below_threshold_open":
        data[8] = "102.00"
    event, = feed.process_frame(frame(data))
    assert event["rule_id"] == "ordinary" and not {"options", "evidence"}.intersection(fcm_data(event))
    if case == "bad_first":
        prepared(feed, clock())
        assert feed.process_frame(frame(opening(clock(), total=9088))) == []
    assert store.get_rule("gap")["enabled"]


def test_volume_rule_compares_only_execution_sizes_over_two_continuous_windows(store, clock):
    store.write_rule("v", option_rule({"volume_multiple": "2"}, target_price="100"))
    feed = create_feed(store, clock)
    total = 900_000
    for minute in range(11):
        if minute:
            clock.advance(60_000)
        feed.last_message_at = feed.catalog.assets_fetched_at = clock()
        size = 10 if minute <= 5 else 20
        total += size
        events = feed.process_frame(frame(fields(clock(), size=size, total=total)))
        if minute < 10:
            assert events == []
    event, = events
    assert event["evidence"] == {"volume_before": 50, "volume_now": 100}
    assert feed.gap_count == 0


def test_record_only_is_explicit_and_cannot_consume_normal_activations(store, clock):
    store.write_rule("record", option_rule({"action": "record"}, target_price="100"))
    feed = create_feed(store, clock)
    feed.delivery_ready = lambda: False
    data = frame(fields(clock()))
    for callback in (None, lambda: False, lambda: "true"):
        feed.record_only = callback
        assert feed.process_frame(data) == []
    assert feed.rejections["delivery_not_ready"] == 3
    feed.record_only = lambda: True
    store.write_rule("normal", rule())
    assert feed.process_frame(data) == [] and feed.rejections["delivery_not_ready"] == 4
    assert store.get_rule("record")["enabled"] and store.get_rule("normal")["enabled"]
    store.write_rule("normal", rule(version=2, activation="off", enabled=False))
    event, = feed.process_frame(data)
    assert event["options"]["action"] == "record" and store.get_rule("record")["triggered"]
    assert store.outbox_summary()["counts"] == {}
    assert not feed.ready_for("AAPL") and feed.status()["symbols"] == {}
    feed.extra_symbols = lambda: {"AAPL"}
    assert feed.ready_for("AAPL")
    assert feed.process_frame(frame(fields(clock.advance(), total=1010))) == []
    assert feed.observed["AAPL"][0].total == 1010
    assert store.outbox_summary()["counts"] == {}


def attach_journal(feed):
    journal = []
    feed.on_recovered = lambda *row: journal.append(("recovered", *row))
    feed.on_gap = lambda *row: journal.append(("gap", *row))
    return journal


def test_journal_closes_gap_only_after_accepted_trade_and_not_ack_or_ping(store, clock):
    store.write_rule("rise", movement())
    feed = create_feed(store, clock)
    journal = attach_journal(feed)
    first = clock()
    assert feed.process_frame(frame(fields(first))) == []
    assert journal == [("recovered", "AAPL", first)]
    assert feed.process_frame(frame(fields(clock.advance(), total=1010))) == []
    start = clock()
    assert feed.process_frame(frame(fields(clock(), total=1010))) == []
    assert feed.process_frame(frame(fields(clock() - 1000, total=1020))) == []
    for _ in range(2):
        clock.advance(60_000)
        asyncio.run(feed._receive(Socket(PING)))
    assert not feed.ready_for("AAPL") and len(journal) == 1
    noticed = clock()
    feed._disconnect()
    feed.connected = True
    asyncio.run(feed._change(Socket(ack()), APPROVAL, "AAPL", KEY, True))
    assert not feed.ready_for("AAPL")
    feed._disconnect()
    feed.connected = True
    asyncio.run(feed._change(Socket(PING, ack()), APPROVAL, "AAPL", KEY, True))
    assert feed.process_frame(frame(fields(clock(), price="NaN", total=1020))) == []
    assert journal[1:] == [("gap", "AAPL", start, noticed, "stream_disconnected")]
    recovered = clock.advance()
    assert feed.process_frame(frame(fields(recovered, price="103", total=1020))) == []
    assert journal[2:] == [("recovered", "AAPL", recovered)]
    assert feed.last_gap["ended_at"] == recovered and feed.gap_count == 1
    event, = feed.process_frame(frame(fields(clock.advance(), price="107", total=1030)))
    assert event["reference_price"] == "103" and len(journal) == 3


def test_volume_discontinuity_ends_gap_on_same_print_and_restarts_windows(store, clock):
    store.write_rule("rise", movement())
    feed = create_feed(store, clock)
    calls = attach_journal(feed)
    start = clock()
    feed.process_frame(frame(fields(clock())))
    now = clock.advance()
    assert feed.process_frame(frame(fields(now, price="105", total=1200))) == []
    assert calls[1:] == [("gap", "AAPL", start, now, "volume_discontinuity"), ("recovered", "AAPL", now)]
    assert feed.gap_count == 1 and feed.last_gap["ended_at"] == now and not feed.gap_since
    assert feed.observed["AAPL"][0].tick.volume == 10
    trigger, = feed.process_frame(frame(fields(clock.advance(), price="109", total=1210)))
    assert trigger["reference_price"] == "105"


def test_failed_journal_never_leaks_or_preserves_invalid_history(store, clock, caplog):
    store.write_rule("rise", movement())
    feed = create_feed(store, clock)

    def broken(*args):
        raise RuntimeError("private-test-error")

    feed.on_gap = feed.on_recovered = broken
    feed.process_frame(frame(fields(clock())))
    assert feed.process_frame(frame(fields(clock.advance(), price="NaN", total=1010))) == []
    assert not feed.ready_for("AAPL")
    assert feed.process_frame(frame(fields(clock.advance(), price="103", total=1020))) == []
    assert feed.ready_for("AAPL") and feed.status()["journal_errors"] == 3
    assert "private-test-error" not in caplog.text + json.dumps(feed.status())


def test_clock_and_volume_session_reset_are_not_missing_trades(store, clock):
    store.write_rule("rise", movement())
    feed = create_feed(store, clock)
    calls = attach_journal(feed)
    feed.process_frame(frame(fields(clock())))
    clock.value = instant("2026-10-05T13:30:00Z")
    feed.last_message_at = feed.catalog.assets_fetched_at = clock()
    assert feed.process_frame(frame(fields(clock(), price="105", total=15))) == []
    clock.value = instant("2026-10-05T20:00:01Z")
    feed.last_message_at = feed.catalog.assets_fetched_at = clock()
    assert feed.process_frame(frame(fields(clock(), price="109", total=25))) == []
    feed._disconnect()
    assert not [item for item in calls if item[0] == "gap"]
    assert not feed.gap_count and store.get_rule("rise")["enabled"]


def test_a_disconnect_before_the_new_days_first_print_never_counts_the_weekend(store, clock):
    store.write_rule("rise", movement())
    feed = create_feed(store, clock)
    calls = attach_journal(feed)
    feed.process_frame(frame(fields(clock())))
    start = instant("2026-10-05T13:30:00Z")
    clock.value = start + 8000
    feed._disconnect()
    assert calls[-1] == ("gap", "AAPL", start, clock(), "stream_disconnected")


def test_reconfirmed_exchange_uses_its_own_persisted_volume_and_blocks_replays(store, clock):
    store.write_rule("rise", movement())
    feed = create_feed(store, clock)
    calls = attach_journal(feed)
    assert feed.process_frame(frame(fields(clock()))) == []
    for key, total in (("DNYSAAPL", 90), (KEY, 1000)):
        previous = feed.subscribed["AAPL"]
        asyncio.run(feed._change(Socket(ack(previous, "UNSUBSCRIBE SUCCESS")), APPROVAL, "AAPL", previous, False))
        feed.catalog.assets["AAPL"]["tr_key"] = key
        asyncio.run(feed._change(Socket(ack(key)), APPROVAL, "AAPL", key, True))
        assert feed.process_frame(frame(fields(clock(), key=key, total=total))) == []
    assert not feed.ready_for("AAPL") and feed.rejections["duplicate_or_reversed_volume"] == 1
    assert len(calls) == 2 and not feed.gap_count
    assert feed.process_frame(frame(fields(clock(), total=1010))) == []
    assert feed.ready_for("AAPL") and len(calls) == 3


def test_per_symbol_recovery_and_peer_gap_invalidate_only_affected_windows(store, clock):
    store.write_rule("both", option_rule({"peer_symbol": "IBM", "peer_direction": "rise",
                                          "peer_percent": "3"}, target_price="100"))
    feed = create_feed(store, clock)
    feed.extra_symbols = lambda: {"IBM", "AAPL", "UNSUPPORTED"}
    assert feed._desired() == {"AAPL": KEY, "IBM": "DNYSIBM"}
    assert feed.status()["symbols"]["UNSUPPORTED"]["state"] == "unsupported_instrument"
    calls = attach_journal(feed)
    asyncio.run(feed._change(Socket(ack("DNYSIBM")), APPROVAL, "IBM", "DNYSIBM", True))
    assert not calls

    def ibm(price, volume):
        return fields(clock(), price=price, total=volume, key="DNYSIBM", symbol="IBM")

    feed.process_frame(frame(ibm("100", 100), fields(clock(), price="101")))
    assert {entry[1] for entry in calls} == {"AAPL", "IBM"}
    feed._disconnect()
    assert {entry[1] for entry in calls[2:] if entry[0] == "gap"} == {"AAPL", "IBM"}
    feed.connected = True
    for symbol, key in feed._desired().items():
        asyncio.run(feed._change(Socket(ack(key)), APPROVAL, symbol, key, True))
    assert len(calls) == 4
    clock.advance()
    assert feed.process_frame(frame(ibm("103", 110))) == []
    assert set(feed.gap_since) == {"AAPL"}
    assert feed.process_frame(frame(fields(clock(), price="99", total=1010))) == []
    assert not feed.gap_since and calls[4:] == [("recovered", s, clock()) for s in ("IBM", "AAPL")]
    clock.advance()
    assert feed.process_frame(frame(ibm("107", 120))) == []
    event, = feed.process_frame(frame(fields(clock(), price="99", total=1020)))
    assert event["evidence"]["peer_reference_price"] == "103"
    assert event["evidence"]["peer_price"] == "107"
    assert feed.ready_for("IBM") and feed.ready_for("AAPL")


def test_production_night_journal_receives_volume_gaps_and_post_trigger_prints(store, clock):
    supplied = create_feed(store, clock, subscribed=False)
    runtime = Runtime(supplied.settings, store, DisabledSender(), supplied.catalog, clock)
    feed = runtime.feed
    feed.connected = True
    feed.last_message_at = clock()
    asyncio.run(feed._change(Socket(ack()), APPROVAL, "AAPL", KEY, True))
    store.write_rule("watch", option_rule({"action": "record"}, target_price="103"))
    history = runtime.night.history
    history.begin("kis-night")
    assert not runtime.delivery_can_attempt() and feed.record_only()
    first = clock()
    event, = feed.process_frame(frame(opening(first)))
    assert event["options"]["action"] == "record" and not store.active_symbols()
    assert feed.ready_for("AAPL") and not store.outbox_summary()["counts"]
    assert {"AAPL", "QQQ"} <= set(feed.status()["symbols"])
    lost = clock.advance()
    feed._disconnect()
    feed.connected = True
    asyncio.run(feed._change(Socket(ack()), APPROVAL, "AAPL", KEY, True))
    with history.reader() as conn:
        gap = conn.execute("SELECT * FROM night_gaps WHERE symbol='AAPL'").fetchone()
        assert gap["started"] == first and gap["noticed"] == lost and gap["ended"] is None
        assert gap["reason"] == "stream_disconnected"
    second = clock.advance()
    assert feed.process_frame(frame(opening(second, total=9088))) == []
    with history.reader() as conn:
        ticks = conn.execute("SELECT * FROM night_ticks ORDER BY id").fetchall()
        assert len(ticks) == 2 and ticks[0]["segment"] != ticks[1]["segment"]
        assert ticks[0]["volume"] == 87 and ticks[0]["previous_close"] is None
        assert ticks[0]["open_price"] == "103.00" and ticks[0]["open_at"] < first
        assert conn.execute("SELECT ended FROM night_gaps").fetchone()[0] == second
        assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    history.stop("kis-night")
    assert not feed._desired() and not feed.ready_for("AAPL") and feed.status()["symbols"] == {}
    assert runtime.sender.kind == "unconfigured" and feed.journal_errors == 0



def test_restart_duplicate_or_reversed_first_print_cannot_close_persisted_gap(store, clock):
    store.write_rule("rise", movement())
    first = create_feed(store, clock)
    assert first.process_frame(frame(fields(clock(), total=1000))) == []
    store.initialize()
    restarted = create_feed(store, clock)
    calls = attach_journal(restarted)
    for at, total in [(clock(), 1000), (clock(), 990), (clock() - 1000, 1010)]:
        assert restarted.process_frame(frame(fields(at, total=total))) == []
        assert not calls and not restarted.ready_for("AAPL")
    assert restarted.process_frame(frame(fields(clock(), total=1010))) == []
    assert calls == [("recovered", "AAPL", clock())] and restarted.ready_for("AAPL")



def test_run_extra_only_subscription_then_deliberate_unsubscribe_and_idle(store, clock, monkeypatch):
    # Only the HTTP/WS boundaries are fixtures. Runtime scheduling, protocol
    # ACKs and the real Store must still work when no ordinary rules remain.
    approved = []

    def approve(request):
        assert str(request.url) == kis.APPROVAL_URL
        approved.append(True)
        return httpx.Response(200, json={"approval_key": APPROVAL})

    ws = Socket(ack("DNYSIBM"))
    monkeypatch.setattr(kis, "_PinnedConnection", lambda *a, **kw: ws)
    feed = create_feed(store, clock, approve, subscribed=False)
    calls = attach_journal(feed)
    watched = set()
    feed.extra_symbols = lambda: watched
    feed.delivery_ready = lambda: False
    feed.record_only = lambda: True

    async def until(predicate):
        async with asyncio.timeout(4):
            while not predicate():
                await asyncio.sleep(0.01)

    async def exercise():
        worker = asyncio.create_task(feed.run())
        try:
            await until(lambda: feed.state == "idle_no_active_rules")
            assert not approved and not feed._desired() and not feed.status()["symbols"]
            watched.add("IBM")
            feed.wake.set()
            await until(lambda: feed.state == "subscribed")
            assert len(approved) == 1 and not feed.ready_for("IBM") and not calls
            ws.frames.put_nowait(frame(fields(clock(), key="DNYSIBM", symbol="IBM")))
            await until(lambda: feed.ready_for("IBM"))
            assert feed.status()["symbols"]["IBM"]["state"] == "fresh"
            watched.clear()
            feed.wake.set()
            ws.frames.put_nowait(PING)
            await until(lambda: len(ws.sent) == 2)
            ws.frames.put_nowait(ack("DNYSIBM", "UNSUBSCRIBE SUCCESS"))
            await until(lambda: feed.state == "idle_no_active_rules")
            assert not feed.subscribed and not feed.ready_for("IBM") and not feed.gap_count
            assert [m["header"]["tr_type"] for m in ws.sent] == ["1", "2"]
            assert calls == [("recovered", "IBM", clock())] and ws.closed
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            await feed.catalog.client.aclose()

    asyncio.run(exercise())
    assert store.outbox_summary()["counts"] == {}
