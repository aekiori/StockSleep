"""Saved-trade simulation across full and partial synthetic trading days.
The fixture writes accepted rows directly, so this measures replay and reporting
only. It cannot establish KIS coverage, FCM latency or overnight reliability.
"""
from datetime import date, timedelta

import threading

from stocksleep.models import RuleWrite, TradeTick
from stocksleep.night_history import History, MINUTE, bounds
from stocksleep.night_replay import simulate


def test_twenty_regular_sessions_and_short_day_without_missing_equals_zero(store, clock):
    history = History(store, True)
    epoch = date(2026, 12, 28)
    clock.value = bounds(epoch)[1] + 1000
    day = epoch
    dates = []
    while len(dates) < 20:
        if bounds(day):
            dates.append(day)
        day -= timedelta(days=1)
    assert date(2026, 12, 25) not in dates and date(2026, 12, 24) in dates
    with store._transaction() as conn:
        for index, day in enumerate(dates):
            if index == 7:
                continue  # an entirely missing session
            start, end = bounds(day)
            segment = history._segment("AAPL")
            for minute, at in enumerate(range(start, end + 1, MINUTE)):
                price = "100" if minute != 30 else "104" if index % 2 == 0 else "102"
                sample = TradeTick("AAPL", price, at*1000000, "explicit_test", f"day-{index}-{minute}", True)
                history.admit(conn, sample, at)
            conn.execute("INSERT INTO night_coverage VALUES(?,?,?,?,?,?)",
                         (*history.scope, "AAPL", segment, start, end-60_000 if index == 5 else end))
            history._segments.clear()
    body = dict(symbol="AAPL", direction="rise", change_percent="3", window_minutes=5,
                activation_id="demo", version=1, enabled=True)
    result = simulate(history, RuleWrite(**body), 20, threading.Event())
    assert result["requested_days"] == 20
    assert result["observed_days"] == 19
    assert result["complete_days"] == 18
    assert result["partial_days"] == result["missing_days"] == 1
    assert result["triggered_days"] == 10 and result["peak_hour_et"] == 10
    assert result["alternatives"] == [{"change_percent": "4", "triggered_days": 10},
                                       {"change_percent": "5", "triggered_days": 0}]
    assert result["days"][1]["samples"] == 211
    assert result["days"][0]["samples"] == 391
    assert result["days"][7]["samples"] == 0 and result["days"][7]["partial"]
    assert not store.outbox_summary()["counts"] and not store.rules()
    del body["window_minutes"]
    no_daily_price = simulate(history, RuleWrite(**body, options={"anchor": "open_gap"}), 20, threading.Event())
    assert no_daily_price["complete_days"] == 0
    assert all(day["reason"] == "missing_opening_reference" for day in no_daily_price["days"])
