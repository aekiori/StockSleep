from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from stocksleep.models import RuleWrite, TradeTick, fcm_data
from stocksleep.store import Store


class Clock:
    def __init__(self):
        self.value = int(datetime(2026, 10, 2, 15, 0, tzinfo=timezone.utc).timestamp()) * 1000

    def __call__(self):
        return self.value

    def advance(self, milliseconds=1000):
        self.value += milliseconds
        return self.value


class RecordingSender:
    ready = True
    kind = "recording_test_fixture"

    def __init__(self):
        self.messages = []

    async def send(self, event, token, now_ms):
        assert event["expires_at"] > now_ms
        self.messages.append(fcm_data(event))
        return "fixture-message-" + str(len(self.messages))

    def close(self):
        pass


def rule(*, version=1, activation="activation-1", target="100", direction="lte", enabled=True,
         deleted=False, symbol="AAPL"):
    return RuleWrite(symbol=symbol, target_price=target, direction=direction, version=version,
                     activation_id=activation, enabled=enabled, deleted=deleted)


def tick(clock, price, identity="trade-1", *, symbol="AAPL", source="explicit_test", at=None):
    return TradeTick(symbol, price, (clock() if at is None else at) * 1_000_000,
                     source, identity, is_test=source == "explicit_test")


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path: Path, clock):
    value = Store(tmp_path / "server.sqlite3", "unit-device", clock)
    value.initialize()
    return value
