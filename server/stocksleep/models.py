from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal

from pydantic import (
    BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_serializer, model_validator,
)


PRICE_PATTERN = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")
PERCENT_PATTERN = re.compile(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,12})?")
MOVEMENT_DIRECTIONS = {"rise", "fall"}
# The wire uses epoch milliseconds. The market watermark and journal store
# nanoseconds in signed SQLite INTEGERs, including during isolated replay.
MAX_MARKET_MS = (2**63 - 1) // 1_000_000
SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z0-9.-]{0,31}$")
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
ACK_RANK = {"received": 1, "playback_requested": 2, "playback_failed": 3, "suppressed": 4, "dismissed": 5}


def utc_ms() -> int:
    return time.time_ns() // 1_000_000


def price_decimal(value: str) -> Decimal:
    # Accept decimal strings, never convert a JSON float or round for comparison.
    if not isinstance(value, str) or len(value) > 128 or not PRICE_PATTERN.fullmatch(value):
        raise ValueError("Price must be a positive plain decimal string")
    try:
        price = Decimal(value)
    except InvalidOperation:
        raise ValueError("Price must be a positive plain decimal string") from None
    if not price.is_finite() or price <= 0:
        raise ValueError("Price must be a positive plain decimal string")
    return price


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def positive_ratio(value: str | None, *, fall: bool = False) -> None:
    if not value or not PERCENT_PATTERN.fullmatch(value) or Decimal(value) <= 0:
        raise ValueError("Use a positive plain decimal string (12+12 digits max)")
    if fall and Decimal(value) >= 100:
        raise ValueError("A fall percentage must be below 100")


class RuleOptions(RequestModel):
    anchor: Literal["activation", "open_gap"] | None = None
    hold_seconds: StrictInt | None = Field(default=None, ge=1, le=3600)
    volume_multiple: str | None = None
    peer_symbol: str | None = None
    peer_direction: Literal["rise", "fall"] | None = None
    peer_percent: str | None = None
    start_at: StrictInt | None = Field(default=None, ge=0, le=MAX_MARKET_MS)
    end_at: StrictInt | None = Field(default=None, ge=0, le=MAX_MARKET_MS)
    action: Literal["record", "notify"] | None = None

    @model_validator(mode="after")
    def validate_options(self) -> RuleOptions:
        if any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Omit unused options instead of supplying null")
        if self.volume_multiple is not None:
            if self.anchor == "open_gap":
                raise ValueError("The opening trade has no preceding ten minutes of regular-session volume")
            positive_ratio(self.volume_multiple)
        if self.start_at is not None or self.end_at is not None:
            if self.start_at is None or self.end_at is None or self.start_at >= self.end_at:
                raise ValueError("Provide start_at and a later end_at")
        if {"peer_symbol", "peer_direction", "peer_percent"} & self.model_fields_set:
            if not self.peer_symbol or not SYMBOL_PATTERN.fullmatch(self.peer_symbol) or not self.peer_direction:
                raise ValueError("Provide a valid peer_symbol, peer_direction and peer_percent together")
            positive_ratio(self.peer_percent, fall=self.peer_direction == "fall")
        return self


class ConditionRow(RequestModel):
    """One basic row. Identity, action and activation belong to its parent only."""
    direction: Literal["lte", "gte", "rise", "fall"]
    target_price: str | None = None
    window_minutes: StrictInt | None = Field(default=None, ge=1, le=390)
    change_percent: str | None = None

    @model_validator(mode="after")
    def check_row(self) -> ConditionRow:
        if self.direction in MOVEMENT_DIRECTIONS:
            if "target_price" in self.model_fields_set or self.window_minutes is None:
                raise ValueError("A rolling row requires minutes and no target")
            positive_ratio(self.change_percent, fall=self.direction == "fall")
        else:
            if self.model_fields_set != {"direction", "target_price"}:
                raise ValueError("A target row only accepts target_price")
            # Same decimal bounds as the editor, including on a 32-rule batch.
            positive_ratio(self.target_price)
        return self

    @model_serializer(mode="wrap")
    def serialize_row(self, handler):
        return {k: v for k, v in handler(self).items() if v is not None}


class RuleWrite(RequestModel):
    symbol: str
    currency: Literal["USD"] = "USD"
    target_price: str | None = None
    direction: Literal["lte", "gte", "rise", "fall", "any"]
    conditions: list[ConditionRow] | None = Field(default=None, min_length=2, max_length=8)
    window_minutes: StrictInt | None = Field(default=None, ge=1, le=390)
    change_percent: str | None = None
    version: StrictInt = Field(ge=1, le=9_223_372_036_854_775_807)
    activation_id: str = Field(min_length=1, max_length=128, pattern=ID_PATTERN.pattern)
    enabled: StrictBool
    deleted: StrictBool = False
    options: dict | None = None

    @field_validator("options")
    @classmethod
    def validate_options(cls, value: dict | None) -> dict | None:
        if value is None:
            raise ValueError("Omit unused options")
        return RuleOptions.model_validate(value).model_dump(exclude_none=True) or None

    @field_validator("symbol")
    @classmethod
    def validate_symbol(cls, value: str) -> str:
        if not SYMBOL_PATTERN.fullmatch(value):
            raise ValueError("Use an uppercase supported US equity symbol")
        return value

    @model_validator(mode="after")
    def validate_condition(self) -> RuleWrite:
        # Even an explicit null for an inapplicable field is a mixed protocol.
        options = self.options or {}
        if self.direction == "any":
            if not self.conditions or {"target_price", "window_minutes", "change_percent"} & self.model_fields_set:
                raise ValueError("Provide the complete ordered list instead of a top-level condition")
            if options.keys() - {"action"}:
                raise ValueError("Grouped conditions share one action and cannot use advanced filters")
            return self
        if "conditions" in self.model_fields_set:
            raise ValueError("Only grouped rules can contain conditions")
        if options.get("peer_symbol") == self.symbol:
            raise ValueError("Choose a peer distinct from the watched symbol")
        if self.direction in MOVEMENT_DIRECTIONS:
            if "target_price" in self.model_fields_set or "hold_seconds" in options:
                raise ValueError("Movement rules omit target_price and hold_seconds")
            if "anchor" in options:
                if "window_minutes" in self.model_fields_set:
                    raise ValueError("Anchored rules omit window_minutes")
            elif self.window_minutes is None:
                raise ValueError("Rolling movement rules require window_minutes")
            positive_ratio(self.change_percent, fall=self.direction == "fall")
        else:
            if ({"window_minutes", "change_percent"} & self.model_fields_set
                    or self.target_price is None or "anchor" in options):
                raise ValueError("Target rules require target_price and omit movement fields")
            price_decimal(self.target_price)
        return self

    @model_serializer(mode="wrap")
    def serialize_rule(self, handler):
        # Also preserve the exact pre-movement canonical requested_json on retry.
        return {key: value for key, value in handler(self).items() if value is not None}

    @field_validator("deleted")
    @classmethod
    def validate_deleted(cls, value: bool, info) -> bool:
        if value and info.data.get("enabled"):
            raise ValueError("A deleted rule cannot be enabled")
        return value


class DeviceWrite(RequestModel):
    # Empty clears delivery registration while still permitting rule/tombstone
    # sync before a Firebase project has been configured on Android.
    fcm_token: str = Field(default="", max_length=4096)

    @field_validator("fcm_token")
    @classmethod
    def validate_token(cls, value: str) -> str:
        if value and (not value.strip() or any(char.isspace() for char in value)):
            raise ValueError("FCM token cannot be blank or contain whitespace")
        return value


class AckWrite(RequestModel):
    stage: Literal["received", "playback_requested", "dismissed", "suppressed", "playback_failed"]


class TestTrigger(RequestModel):
    rule_id: str = Field(pattern=ID_PATTERN.pattern)


class TestQuote(RequestModel):
    symbol: str = Field(pattern=SYMBOL_PATTERN.pattern)
    price: str
    trade_id: str = Field(default="", max_length=128, pattern=r"^[A-Za-z0-9_-]*$")
    market_event_time: StrictInt | None = Field(default=None, ge=0)

    @field_validator("price")
    @classmethod
    def validate_price(cls, value: str) -> str:
        price_decimal(value)
        return value


@dataclass(frozen=True)
class TradeTick:
    symbol: str
    price: str
    market_time_ns: int
    source: str
    trade_key: str
    is_test: bool = False
    volume: int | None = None
    open_price: str | None = None
    previous_close: str | None = None
    open_at: int | None = None
    previous_close_at: int | None = None

    @property
    def market_time_ms(self) -> int:
        return self.market_time_ns // 1_000_000


def fcm_data(event: dict) -> dict[str, str]:
    condition = (
        ("change_percent", "reference_price", "reference_market_event_time")
        if event["direction"] in MOVEMENT_DIRECTIONS else ("target_price",)
    )
    fields = (
        "event_id", "rule_id", "rule_version", "activation_id", "symbol", "currency",
        *condition, "trigger_price", "direction", "market_event_time", "detected_at", "expires_at",
    )
    data = {name: str(event[name]) for name in fields}
    if "window_minutes" in event:
        data["window_minutes"] = str(event["window_minutes"])
    if "condition_index" in event:
        data["condition_index"] = str(event["condition_index"])
    for name in ("options", "evidence"):
        if event.get(name):
            data[name] = json.dumps(event[name], separators=(",", ":"), sort_keys=True)
    data["is_test"] = "true" if event["is_test"] else "false"
    return data
