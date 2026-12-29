from __future__ import annotations

import asyncio
import hmac
import logging
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Annotated, Callable

from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import __version__
from .config import Settings
from .kis import KisFeed
from .kis_catalog import KisCatalog
from .kis_protocol import TR_ID as KIS_TR_ID
from .models import AckWrite, DeviceWrite, ID_PATTERN, RuleWrite, TestQuote, TestTrigger, TradeTick, utc_ms
from .night import NightRequest, NightService
from .process_lock import SingleProcessLock
from .provider import AlpacaCatalog, AlpacaFeed, ProviderError
from .relay import RelayBridge
from .sender import DisabledSender, FirebaseSender, OutboxDispatcher, Sender
from .store import Conflict, NotFound, Store


class Runtime:
    def __init__(self, settings: Settings, store: Store, sender: Sender, catalog: AlpacaCatalog | KisCatalog | None,
                 clock: Callable[[], int]):
        self.settings, self.store, self.sender, self.catalog, self.clock = settings, store, sender, catalog, clock
        self.dispatcher = OutboxDispatcher(store, sender, resend_seconds=settings.resend_seconds)
        self.feed: AlpacaFeed | KisFeed | None = None
        if settings.live_enabled and catalog:
            if settings.provider == "kis":
                self.feed = KisFeed(settings, store, catalog, self.delivery_can_attempt, clock)
            else:
                self.feed = AlpacaFeed(settings, store, catalog, self.delivery_can_attempt, clock)
        self.outbox_state = "starting"
        self.outbox_error: str | None = None
        self.relay: RelayBridge | None = None
        self.night = NightService(self)

    def delivery_can_attempt(self, *, registered: bool | None = None) -> bool:
        if not self.sender.ready or self.sender.kind != "firebase_admin" or self.outbox_state != "running":
            return False
        return bool(self.store.device_token()) if registered is None else registered

    def _delivery_status(self):
        progress = self.dispatcher.worker_health(self.settings.outbox_poll_seconds)
        registered = bool(self.store.device_token())
        send_state = self.store.delivery_health()
        ready = self.delivery_can_attempt(registered=registered) and progress["ready"] and send_state["last_error"] is None
        return {"sender": self.sender.kind, "configured": self.sender.ready,
                "device_registered": registered, "ready": ready,
                "worker_state": self.outbox_state, "last_checked_at": self.dispatcher.last_checked_at,
                "worker_progress": progress, "last_error": self.outbox_error,
                "send_state": send_state, "max_event_age_seconds": self.settings.max_event_age_seconds,
                "test_event_age_seconds": 60 if self.settings.test_mode else None}

    def delivery_ready(self) -> bool:
        return self._delivery_status()["ready"]

    def _monitor_check(self, *, provider=None, ready=None):
        """One readiness snapshot per HTTP response. Never persist it across requests."""
        now = self.clock()
        feed = self.feed
        records = None
        fresh = {}

        def available(symbol):
            if provider is not None and isinstance(feed, KisFeed):
                info = provider["symbols"].get(symbol, {})
                return provider["transport_ready"] and info.get("state") == "fresh"
            if symbol not in fresh:
                fresh[symbol] = feed.ready_for(symbol)
            return fresh[symbol]

        def check(rule):
            nonlocal ready, records
            if not self.settings.live_enabled or not feed or not rule["enabled"] or rule["deleted"]:
                return False
            options = rule.get("options") or {}
            if "start_at" in options and not options["start_at"] <= now < options["end_at"]:
                return False
            if options.get("anchor") == "open_gap":
                first = feed.observed.get(rule["symbol"]) if isinstance(feed, KisFeed) else None
                if not first or first[0].tick.previous_close is None:
                    return False
            if ready is None:
                ready = self.delivery_ready()
            if not ready:
                if options.get("action") != "record":
                    return False
                if records is None:
                    records = self.night.record_only()
                if not records:
                    return False
            return available(rule["symbol"]) and ("peer_symbol" not in options or available(options["peer_symbol"]))

        return check

    def monitoring(self, rule: dict) -> bool:
        return self._monitor_check()(rule)

    def rule_statuses(self, rule_ids: list[str] | None = None) -> list[dict]:
        rules = self.store.rules() if rule_ids is None else self.store.rules_for(rule_ids)
        provider = self.feed.status() if isinstance(self.feed, KisFeed) else None
        check = self._monitor_check(provider=provider)
        return [{**rule, "monitoring": check(rule)} for rule in rules]

    def health(self) -> dict:
        rules = self.store.rules()
        provider = self.feed.status() if self.feed else {
            "kind": self.settings.provider if self.catalog else "unconfigured",
            "state": "test_mode" if self.settings.test_mode else "live_disabled",
            "feed": KIS_TR_ID if self.settings.provider == "kis" else self.settings.alpaca_feed or None,
            "transport_connected": False, "transport_ready": False,
        }
        delivery = self._delivery_status()
        check = self._monitor_check(provider=provider, ready=delivery["ready"])
        return {
            "status": "available", "checked_at": self.clock(), "mode": self.settings.mode,
            "is_test": self.settings.test_mode, "monitoring": any(check(rule) for rule in rules),
            "provider": provider,
            "delivery": delivery,
            "outbox": self.store.outbox_summary(),
            "relay": self.relay.status() if self.relay else {"enabled": False, "state": "unconfigured"},
        }

    async def run_outbox(self) -> None:
        loop = asyncio.get_running_loop()
        committed = asyncio.Event()

        def notify() -> None:
            # A synchronous FastAPI handler may commit on another thread,
            # including as lifespan shutdown detaches the callback.
            try:
                loop.call_soon_threadsafe(committed.set)
            except RuntimeError:
                if not loop.is_closed():
                    raise

        self.store.on_events_committed = notify
        self.outbox_state = "running"
        try:
            while True:
                # Clear before the durable scan. A commit during dispatch must
                # still wake the next scan, even if it precedes wait().
                committed.clear()
                try:
                    sent = await self.dispatcher.dispatch_once()
                    if sent >= 20:  # A full dispatcher batch may leave more work.
                        committed.set()
                    self.outbox_error = None
                    self.outbox_state = "running"
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self.outbox_state = "error"
                    self.outbox_error = "outbox_" + type(error).__name__
                    logging.getLogger("stocksleep").error("Outbox worker error: %s", self.outbox_error)
                try:
                    async with asyncio.timeout(self.settings.outbox_poll_seconds):
                        await committed.wait()
                except TimeoutError:
                    pass  # Periodic retry, maintenance and recovery fallback.
        finally:
            if self.store.on_events_committed is notify:
                self.store.on_events_committed = None
            # Cancellation can arrive in dispatch_once or in the wait.
            # Neither exit may leave a stopped task advertising running state.
            self.outbox_state = "stopped"


def create_app(settings: Settings | None = None, *, clock: Callable[[], int] = utc_ms,
               sender: Sender | None = None, catalog: AlpacaCatalog | KisCatalog | None = None,
               start_workers: bool = True) -> FastAPI:
    """App factory used by uvicorn and isolated, source-bound tests."""
    settings = settings or Settings.from_env()
    settings.validate()
    store = Store(settings.database, settings.device_id, clock,
                  trade_retention_ms=(settings.max_trade_age_seconds or 0) * 1000)
    lock = SingleProcessLock(settings.database)
    supplied_sender = sender
    supplied_catalog = catalog
    runtime: Runtime | None = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal runtime
        lock.acquire()
        cleanup = AsyncExitStack()
        cleanup.callback(lock.release)
        cleanup.callback(store.stop_live_io)
        tasks = []
        try:
            store.initialize()
            if start_workers:
                store.start_live_io()
            actual_sender = supplied_sender or (
                FirebaseSender(settings.firebase_service_account) if settings.firebase_service_account else DisabledSender()
            )
            # Firebase Admin's synchronous delete_app closes messaging via asyncio.run.
            # Wait for it outside this loop, even if another shutdown step failed.
            cleanup.push_async_callback(asyncio.to_thread, actual_sender.close)
            actual_catalog = supplied_catalog
            if actual_catalog is None:
                if settings.provider == "kis":
                    actual_catalog = KisCatalog(clock)
                elif settings.alpaca_key_id and settings.alpaca_secret_key:
                    actual_catalog = AlpacaCatalog(settings, clock)
            if actual_catalog is not None:
                cleanup.push_async_callback(actual_catalog.close)
            runtime = Runtime(settings, store, actual_sender, actual_catalog, clock)
            cleanup.callback(runtime.night.close)
            app.state.runtime = runtime
            app.state.store = store
            if settings.relay_url:
                runtime.relay = RelayBridge(settings, app, runtime.health, clock)
            if start_workers:
                tasks.append(asyncio.create_task(runtime.run_outbox()))
                tasks.append(asyncio.create_task(runtime.night.observe()))
                if runtime.night.feed:
                    tasks.append(asyncio.create_task(runtime.night.watchdog.run()))
                if settings.live_enabled:
                    tasks.append(asyncio.create_task(runtime.night.maintain_history()))
                if runtime.feed:
                    tasks.append(asyncio.create_task(runtime.feed.run()))
                if runtime.relay:
                    tasks.append(asyncio.create_task(runtime.relay.run()))
            else:
                runtime.outbox_state = "not_started"
            yield
        finally:
            try:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                await cleanup.aclose()

    app = FastAPI(title="StockSleep", version=__version__, lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, error: RequestValidationError):
        # FastAPI's default response includes the rejected input. A malformed
        # FCM token must not be reflected into a response or a support log.
        errors = [{"loc": list(item["loc"]), "type": item["type"], "msg": item["msg"]}
                  for item in error.errors()]
        return JSONResponse(status_code=422, content={"detail": errors})

    def authenticated(authorization: Annotated[str | None, Header()] = None) -> None:
        if authorization is None:
            raise HTTPException(401, "Bearer authentication required", headers={"WWW-Authenticate": "Bearer"})
        scheme, separator, supplied = authorization.partition(" ")
        valid = separator and scheme.lower() == "bearer" and hmac.compare_digest(
            supplied.encode("utf-8"), settings.device_token.encode("utf-8")
        )
        if not valid:
            raise HTTPException(401, "Invalid device authentication", headers={"WWW-Authenticate": "Bearer"})

    auth = [Depends(authenticated)]

    def current() -> Runtime:
        if runtime is None:
            raise HTTPException(503, "Server startup has not completed")
        return runtime

    def test_only() -> None:
        if not settings.test_mode:
            raise HTTPException(404, "Test endpoints are disabled")

    @app.get("/health")
    def health():
        return current().health()

    @app.put("/v1/devices/{device_id}", dependencies=auth)
    async def register_device(device_id: str, body: DeviceWrite | NightRequest):
        if device_id != settings.device_id:
            raise HTTPException(403, "This server accepts its paired device only")
        if isinstance(body, NightRequest):
            # Keep the KIS socket and 5-second relay heartbeat responsive. Session
            # mutations run on this loop so the feed's wake signal is thread-safe.
            night = current().night
            if body.night.op in ("start", "stop", "watchdog"):
                return night.handle(body)
            return await asyncio.to_thread(night.handle, body)
        store.register_device(body.fcm_token)
        return {"device_id": device_id, "registered": True,
                "fcm_registered": bool(body.fcm_token), "registered_at": clock()}

    @app.get("/v1/instruments", dependencies=auth)
    async def instruments(q: str = Query(min_length=1, max_length=64)):
        service = current()
        if service.catalog is None:
            raise HTTPException(503, "Real instrument search requires a configured market provider")
        try:
            return await service.catalog.search(q)
        except ProviderError as error:
            raise HTTPException(503, str(error)) from None

    @app.get("/v1/rules", dependencies=auth)
    def rules():
        return current().rule_statuses()

    @app.put("/v1/rules/{rule_id}", dependencies=auth)
    async def put_rule(body: RuleWrite, rule_id: str = Path(pattern=ID_PATTERN.pattern)):
        service = current()
        instrument_validated = False
        try:
            existing = store.check_write(rule_id, body)
        except Conflict as error:
            raise HTTPException(409, str(error)) from None
        if existing is not None:
            # A response-lost retry remains idempotent when the provider is
            # temporarily unavailable or this activation has already fired.
            validated = bool(service.catalog and body.symbol in service.catalog.assets
                             and (body.options or {}).get("peer_symbol", body.symbol) in service.catalog.assets
                             and service.catalog.assets_fetched_at is not None
                             and 0 <= clock() - service.catalog.assets_fetched_at <= 300_000)
            return {"rule": existing, "monitoring": service.monitoring(existing),
                    "instrument_validated": validated, "is_test": settings.test_mode}
        if service.catalog and body.enabled and not body.deleted:
            try:
                instrument_validated = await service.catalog.validate_instrument(body.symbol)
                if peer := (body.options or {}).get("peer_symbol"):
                    instrument_validated = await service.catalog.validate_instrument(peer) and instrument_validated
            except ProviderError as error:
                # Never reject an OFF/delete because a provider is offline.
                # New activations cannot claim a supported live symbol without
                # the provider's actual master list.
                raise HTTPException(422 if str(error) == "unsupported_or_nontradable_us_equity" else 503, str(error)) from None
        elif settings.live_enabled and body.enabled and not body.deleted:
            raise HTTPException(503, "Live instrument validation unavailable")
        try:
            accepted = store.write_rule(rule_id, body)
        except Conflict as error:
            raise HTTPException(409, str(error)) from None
        if service.feed:
            service.feed.wake.set()
        return {"rule": accepted, "monitoring": service.monitoring(accepted),
                "instrument_validated": bool(instrument_validated), "is_test": settings.test_mode}

    @app.post("/v1/events/{event_id}/ack", dependencies=auth)
    def ack(body: AckWrite, event_id: str = Path(pattern=ID_PATTERN.pattern)):
        try:
            return store.ack(event_id, body.stage)
        except NotFound as error:
            raise HTTPException(404, str(error)) from None

    @app.post("/v1/test/trigger", dependencies=auth)
    def test_trigger(body: TestTrigger):
        test_only()
        try:
            rule = store.get_rule(body.rule_id)
        except NotFound as error:
            raise HTTPException(404, str(error)) from None
        if rule["direction"] == "any":
            raise HTTPException(409, "Grouped rules require a real comparison. Use /v1/test/quote")
        if rule["direction"] in {"rise", "fall"}:
            raise HTTPException(409, "Movement rules require a price history. Use /v1/test/quote")
        if set(rule.get("options", {})) - {"action"}:
            raise HTTPException(409, "Advanced conditions require observed trades. Use /v1/test/quote")
        if not rule["enabled"] or rule["deleted"]:
            raise HTTPException(409, "Test requires an enabled, nondeleted activation")
        now = clock()
        tick = TradeTick(rule["symbol"], rule["target_price"], now * 1_000_000,
                         "explicit_test", "trigger-" + uuid.uuid4().hex, is_test=True)
        events = store.ingest(tick, 60_000, only_rule_id=body.rule_id)
        if not events:
            raise HTTPException(409, "Activation was already fired or invalidated")
        return {"event": events[0], "queued": rule.get("options", {}).get("action") != "record", "is_test": True,
                "monitoring": False, "delivery_ready": current().sender.ready and bool(store.device_token())}

    @app.post("/v1/test/quote", dependencies=auth)
    def test_quote(body: TestQuote):
        test_only()
        now = clock()
        market_at = now if body.market_event_time is None else body.market_event_time
        # Test quotes exercise exact comparison and persisted duplicate handling,
        # but never silently relax age or clock checks.
        if market_at > now or now - market_at > 60_000:
            raise HTTPException(422, "Test quote must be from the last 60 seconds and cannot be future-dated")
        tick = TradeTick(body.symbol, body.price, market_at * 1_000_000, "explicit_test",
                         "quote-" + (body.trade_id or uuid.uuid4().hex), is_test=True)
        events = store.ingest(tick, 60_000)
        return {"events": events, "is_test": True, "monitoring": False, "observed_at": now}

    return app
