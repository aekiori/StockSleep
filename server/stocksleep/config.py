from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


SERVER_ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_ROOT = SERVER_ROOT.parent
FCM_MAX_TTL_SECONDS = 28 * 24 * 60 * 60
# Confirmed personal policy: a live alert may arrive up to five minutes after
# detection. This does not authorize stale market trades or extend TEST events.
LIVE_EVENT_AGE_SECONDS = 300


def _boolean(name: str, default: bool = False) -> bool:
    value = os.getenv(name, str(default)).strip().lower()
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false")
    return value == "true"


def _positive_optional(name: str, *, default: int | None = None) -> int | None:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError:
        raise ValueError(f"{name} must be a positive integer") from None
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return parsed


@dataclass(frozen=True)
class Settings:
    device_id: str = ""
    device_token: str = field(default="", repr=False)
    database: Path = SERVER_ROOT / "data" / "stocksleep.sqlite3"
    test_mode: bool = False
    live_enabled: bool = False
    firebase_service_account: Path | None = field(default=None, repr=False)
    max_event_age_seconds: int | None = LIVE_EVENT_AGE_SECONDS
    max_trade_age_seconds: int | None = None
    provider: str = "alpaca"  # Preserve the behavior of pre-selector configs.
    kis_app_key: str = field(default="", repr=False)
    kis_app_secret: str = field(default="", repr=False)
    kis_allow_unencrypted_ws: bool = False
    alpaca_feed: str = ""
    alpaca_key_id: str = field(default="", repr=False)
    alpaca_secret_key: str = field(default="", repr=False)
    alpaca_trading_url: str = "https://paper-api.alpaca.markets"
    relay_url: str = ""
    relay_pc_token: str = field(default="", repr=False)
    relay_sites_token: str = field(default="", repr=False)
    future_tolerance_ms: int = 1000
    outbox_poll_seconds: float = 0.5
    resend_seconds: int = 5
    heartbeat_seconds: int = 15
    heartbeat_timeout_seconds: int = 10

    @classmethod
    def from_env(cls) -> Settings:
        database = Path(os.getenv("STOCKSLEEP_DATABASE", "data/stocksleep.sqlite3"))
        if not database.is_absolute():
            database = SERVER_ROOT / database
        credentials_path = os.getenv("STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT", "").strip()
        return cls(
            device_id=os.getenv("STOCKSLEEP_DEVICE_ID", "").strip(),
            device_token=os.getenv("STOCKSLEEP_DEVICE_TOKEN", ""),
            database=database,
            test_mode=_boolean("STOCKSLEEP_TEST_MODE"),
            live_enabled=_boolean("STOCKSLEEP_LIVE_ENABLED"),
            firebase_service_account=Path(credentials_path) if credentials_path else None,
            max_event_age_seconds=_positive_optional("STOCKSLEEP_MAX_EVENT_AGE_SECONDS", default=LIVE_EVENT_AGE_SECONDS),
            max_trade_age_seconds=_positive_optional("STOCKSLEEP_MAX_TRADE_AGE_SECONDS"),
            provider=os.getenv("STOCKSLEEP_PROVIDER", "alpaca").strip().lower(),
            kis_app_key=os.getenv("STOCKSLEEP_KIS_APP_KEY", ""),
            kis_app_secret=os.getenv("STOCKSLEEP_KIS_APP_SECRET", ""),
            kis_allow_unencrypted_ws=_boolean("STOCKSLEEP_KIS_ALLOW_UNENCRYPTED_WS"),
            alpaca_feed=os.getenv("STOCKSLEEP_ALPACA_FEED", "").strip().lower(),
            alpaca_key_id=os.getenv("STOCKSLEEP_ALPACA_KEY_ID", ""),
            alpaca_secret_key=os.getenv("STOCKSLEEP_ALPACA_SECRET_KEY", ""),
            alpaca_trading_url=os.getenv(
                "STOCKSLEEP_ALPACA_TRADING_URL", "https://paper-api.alpaca.markets"
            ).rstrip("/"),
            relay_url=os.getenv("STOCKSLEEP_RELAY_URL", "").strip().rstrip("/"),
            relay_pc_token=os.getenv("STOCKSLEEP_RELAY_PC_TOKEN", ""),
            relay_sites_token=os.getenv("STOCKSLEEP_RELAY_SITES_TOKEN", ""),
        )

    def validate(self) -> None:
        if not self.device_id or len(self.device_id) > 128:
            raise ValueError("STOCKSLEEP_DEVICE_ID is required (maximum 128 characters)")
        if len(self.device_token) < 32 or self.device_token.startswith("replace-with-"):
            raise ValueError("STOCKSLEEP_DEVICE_TOKEN must be a personal random token of at least 32 characters")
        if self.live_enabled and self.test_mode:
            raise ValueError("Test mode and live ingestion are mutually exclusive")
        if self.provider not in {"alpaca", "kis"}:
            raise ValueError("STOCKSLEEP_PROVIDER must be alpaca or kis")
        if bool(self.kis_app_key) != bool(self.kis_app_secret) or any(
            key and (not key.isascii() or not key.isprintable() or " " in key or key.startswith("replace-with-"))
            for key in (self.kis_app_key, self.kis_app_secret)
        ):
            raise ValueError("Both KIS credentials must be configured together, without whitespace")
        if bool(self.alpaca_key_id) != bool(self.alpaca_secret_key):
            raise ValueError("Both Alpaca credential fields must be configured together")
        if self.alpaca_feed and self.alpaca_feed not in {"iex", "sip"}:
            raise ValueError("Only explicitly selected iex or sip feeds are supported")
        if self.alpaca_trading_url not in {
            "https://paper-api.alpaca.markets", "https://api.alpaca.markets"
        }:
            raise ValueError("Alpaca Trading URL must be an official HTTPS Alpaca endpoint")
        if self.max_event_age_seconds is not None and not (
            0 < self.max_event_age_seconds <= FCM_MAX_TTL_SECONDS
        ):
            raise ValueError("Delivery age must be between 1 second and FCM's 28-day TTL limit")
        if self.max_trade_age_seconds is not None and self.max_trade_age_seconds <= 0:
            raise ValueError("Trade age must be a positive integer")
        if self.live_enabled:
            if self.max_event_age_seconds != LIVE_EVENT_AGE_SECONDS:
                raise ValueError("STOCKSLEEP_MAX_EVENT_AGE_SECONDS must be 300 for the confirmed personal live-delivery policy")
            required = {
                "STOCKSLEEP_MAX_TRADE_AGE_SECONDS": self.max_trade_age_seconds,
                "STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT": self.firebase_service_account,
            }
            if self.provider == "kis":
                if self.kis_allow_unencrypted_ws is not True:
                    raise ValueError("KIS LIVE blocked: approval key and prices would travel over plaintext WS. "
                                     "STOCKSLEEP_KIS_ALLOW_UNENCRYPTED_WS requires explicit risk acceptance")
                required["STOCKSLEEP_KIS_APP_KEY and STOCKSLEEP_KIS_APP_SECRET"] = self.kis_app_key
            else:
                required["STOCKSLEEP_ALPACA_FEED"] = self.alpaca_feed
                required["STOCKSLEEP_ALPACA_KEY_ID and STOCKSLEEP_ALPACA_SECRET_KEY"] = self.alpaca_key_id
            missing = [name for name, value in required.items() if not value]
            if missing:
                raise ValueError("Live startup requires explicit configuration: " + ", ".join(missing))
        if self.firebase_service_account:
            path = self.firebase_service_account.resolve()
            if not self.firebase_service_account.is_absolute():
                raise ValueError("Firebase credentials require an absolute external path")
            if path.is_relative_to(WORKSPACE_ROOT):
                raise ValueError("Keep Firebase service-account credentials outside the workspace")
            if not path.is_file():
                raise ValueError("Configured external Firebase credential file does not exist")
        if self.relay_url or self.relay_pc_token or self.relay_sites_token:
            if not all((self.relay_url, self.relay_pc_token, self.relay_sites_token)):
                raise ValueError("Relay startup requires STOCKSLEEP_RELAY_URL, STOCKSLEEP_RELAY_PC_TOKEN and STOCKSLEEP_RELAY_SITES_TOKEN")
            try:
                origin = urlsplit(self.relay_url)
                origin.port
            except ValueError:
                # urllib's malformed-authority errors can include the original
                # netloc, including inline credentials. Never expose that input
                # through startup exceptions or their displayed traceback.
                raise ValueError("STOCKSLEEP_RELAY_URL must be a valid HTTPS origin without path, query or credentials") from None
            if (origin.scheme != "https" or not origin.hostname or origin.username is not None
                    or origin.password is not None or origin.query or origin.fragment or origin.path not in {"", "/"}):
                raise ValueError("STOCKSLEEP_RELAY_URL must be an HTTPS origin without path, query or credentials")
            for name, value in (("STOCKSLEEP_RELAY_PC_TOKEN", self.relay_pc_token),
                                ("STOCKSLEEP_RELAY_SITES_TOKEN", self.relay_sites_token)):
                if len(value) < 32 or any(character.isspace() for character in value):
                    raise ValueError(name + " must be a nonblank token of at least 32 characters")

    @property
    def mode(self) -> str:
        return "test" if self.test_mode else "live" if self.live_enabled else "stored_only"
