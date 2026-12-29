from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from .models import fcm_data
from .store import Store


class SendError(Exception):
    def __init__(self, code: str, *, invalid_token: bool = False):
        self.code = code
        self.invalid_token = invalid_token
        super().__init__(code)


class _AcceptedOnCancel(asyncio.CancelledError):
    """The dispatcher is stopping, but the SDK has returned a real receipt."""

    def __init__(self, message_id: str):
        super().__init__()
        self.message_id = message_id


class Sender(Protocol):
    ready: bool
    kind: str

    async def send(self, event: dict, token: str, now_ms: int) -> str: ...
    async def send_watchdog(self, data: dict[str, str], token: str) -> str: ...
    def close(self) -> None: ...


class DisabledSender:
    ready = False
    kind = "unconfigured"

    async def send(self, event: dict, token: str, now_ms: int) -> str:
        raise SendError("sender_unconfigured")

    async def send_watchdog(self, data: dict[str, str], token: str) -> str:
        raise SendError("sender_unconfigured")

    def close(self) -> None:
        pass


class FirebaseSender:
    """Real Admin SDK delivery; FCM acceptance is not device/audio confirmation."""

    kind = "firebase_admin"

    def __init__(self, service_account: Path):
        import firebase_admin
        from firebase_admin import credentials

        try:
            self._app = firebase_admin.initialize_app(
                credentials.Certificate(str(service_account)), name="stocksleep-" + uuid4().hex
            )
        except Exception as error:
            # Neither certificate content nor an SDK error body belongs in logs.
            raise RuntimeError("Firebase initialization failed: " + type(error).__name__) from None
        self.ready = True

    async def send(self, event: dict, token: str, now_ms: int) -> str:
        from firebase_admin import messaging

        remaining_ms = event["expires_at"] - now_ms
        if remaining_ms <= 0:
            raise SendError("expired_before_send")
        # Never allow FCM to retain a push beyond this event's expiry. A TTL of
        # zero in the final subsecond means deliver immediately or discard.
        ttl = timedelta(seconds=remaining_ms // 1000)
        message = messaging.Message(
            token=token, data=fcm_data(event),
            android=messaging.AndroidConfig(
                priority="high", ttl=ttl, restricted_package_name="com.stocksleep.app"
            ),
        )
        return await self._send_message(message)

    async def send_watchdog(self, data: dict[str, str], token: str) -> str:
        """Replaceable, short-lived heartbeat. Never use the price alert wire format."""
        from firebase_admin import messaging

        return await self._send_message(messaging.Message(
            token=token, data=data,
            android=messaging.AndroidConfig(
                priority="normal", ttl=timedelta(seconds=75),
                collapse_key=None if data.get("multipart") == "1" else "stocksleep-watchdog",
                restricted_package_name="com.stocksleep.app",
            ),
        ))

    async def _send_message(self, message) -> str:
        from firebase_admin import messaging

        operation = asyncio.create_task(asyncio.to_thread(messaging.send, message, app=self._app))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            # Cancelling an await cannot stop the synchronous SDK thread.
            # Drain it before releasing the attempt or closing the Firebase app.
            drain = asyncio.gather(operation, return_exceptions=True)
            while not drain.done():
                try:
                    await asyncio.shield(drain)
                except asyncio.CancelledError:
                    continue
            receipt, = drain.result()
            if isinstance(receipt, str):
                raise _AcceptedOnCancel(receipt) from None
            raise
        except messaging.UnregisteredError:
            raise SendError("fcm_unregistered", invalid_token=True) from None
        except Exception as error:
            raise SendError("fcm_" + type(error).__name__) from None

    def close(self) -> None:
        import firebase_admin

        self.ready = False
        firebase_admin.delete_app(self._app)


class OutboxDispatcher:
    # Health-only budget for one operation in the pinned Admin SDK: its 120s
    # socket timeout can apply to both connect/read, with an initial request,
    # one connect retry, one read retry, and four status retries. Another 120s
    # allows backoff/scheduling. This is a conservative progress policy, not a
    # guaranteed SDK wall-clock limit. Auth refresh or server throttling can run
    # longer; report degraded health without cancelling that underlying call.
    SEND_PROGRESS_BUDGET_SECONDS = 120 * (2 * (1 + 1 + 1 + 4) + 1)

    def __init__(self, store: Store, sender: Sender, *, resend_seconds: int = 5):
        self.store = store
        self.sender = sender
        self.resend_seconds = resend_seconds
        self.last_checked_at: int | None = None
        self.last_progress_at: int | None = None
        self.sending_event_id: str | None = None
        self.send_started_at: int | None = None
        self.send_deadline_at: int | None = None

    def worker_health(self, poll_seconds: float) -> dict:
        now = self.store.clock()
        # The normal idle loop polls every 0.5s. Allow ten poll intervals and a
        # minimum 5s scheduling margin, rather than treating one delayed poll
        # as failure. A real send has its separate, longer progress deadline.
        idle_budget_ms = max(5000, int(poll_seconds * 10 * 1000))
        age = now - self.last_progress_at if self.last_progress_at is not None else None
        if age is None:
            state, ready = "never_checked", False
        elif age < 0:
            state, ready = "clock_regressed", False
        elif self.send_deadline_at is not None:
            ready = now < self.send_deadline_at
            state = "awaiting_send" if ready else "send_progress_stale"
        else:
            ready = age <= idle_budget_ms
            state = "fresh" if ready else "idle_progress_stale"
        return {
            "state": state, "ready": ready, "last_progress_at": self.last_progress_at,
            "progress_age_ms": age, "idle_progress_budget_ms": idle_budget_ms,
            "send_progress_budget_seconds": self.SEND_PROGRESS_BUDGET_SECONDS,
            "sending_event_id": self.sending_event_id, "send_started_at": self.send_started_at,
            "send_deadline_at": self.send_deadline_at,
        }

    async def dispatch_once(self) -> int:
        self.last_checked_at = self.store.clock()
        self.store.maintain()
        token = self.store.device_token()
        self.last_progress_at = self.store.clock()
        if not self.sender.ready or not token:
            return 0
        sent = 0
        # Claim one at a time so a network stall doesn't lease the entire queue.
        for _ in range(20):
            claims = self.store.claim_delivery(limit=1)
            if not claims:
                break
            claim = claims[0]
            event, attempt = claim["event"], claim["attempt"]
            event_id = event["event_id"]
            try:
                if not self.store.can_send(event_id):
                    self.store.complete_delivery(event_id, attempt, skipped=True)
                    continue
                self.sending_event_id = event_id
                self.send_started_at = self.store.clock()
                self.last_progress_at = self.send_started_at
                self.send_deadline_at = min(
                    event["expires_at"], self.send_started_at + self.SEND_PROGRESS_BUDGET_SECONDS * 1000
                )
                try:
                    message_id = await self.sender.send(event, token, self.store.clock())
                except SendError as error:
                    delay = min(30_000, self.resend_seconds * 1000 * 2 ** min(attempt - 1, 3))
                    self.store.complete_delivery(
                        event_id, attempt, error_code=error.code, resend_ms=delay,
                        invalid_token=token if error.invalid_token else None,
                    )
                    if error.invalid_token:
                        break
                else:
                    self.store.complete_delivery(
                        event_id, attempt, message_id=message_id, resend_ms=self.resend_seconds * 1000
                    )
                    sent += 1
            except _AcceptedOnCancel as cancelled:
                # Preserve a known acceptance, including after a concurrent
                # phone ACK. A DB failure must not swallow task cancellation.
                try:
                    self.store.complete_delivery(
                        event_id, attempt, message_id=cancelled.message_id, resend_ms=self.resend_seconds * 1000
                    )
                except Exception as error:
                    logging.getLogger("stocksleep").error("Shutdown receipt write failed: %s", type(error).__name__)
                raise
            except BaseException:
                self.store.interrupt_delivery(event_id, attempt)
                raise
            finally:
                self.last_progress_at = self.store.clock()
                self.sending_event_id = self.send_started_at = self.send_deadline_at = None
        self.last_progress_at = self.store.clock()
        return sent
