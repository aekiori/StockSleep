from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from typing import Callable
from urllib.parse import parse_qsl, urlsplit

import httpx

from .config import Settings


_ID = r"[A-Za-z0-9_-]{1,128}"


def allowed_command(method: str, path: str, device_id: str) -> bool:
    """A private relay is an API inbox, never a general URL or TEST proxy."""
    if not isinstance(path, str) or len(path) > 1024 or not path.startswith("/"):
        return False
    try:
        parsed = urlsplit(path)
    except ValueError:
        return False
    if parsed.scheme or parsed.netloc or parsed.fragment or "\\" in path:
        return False
    if method == "GET" and parsed.path == "/v1/instruments":
        try:
            query = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return False
        return len(query) == 1 and query[0][0] == "q" and 1 <= len(query[0][1]) <= 64
    if parsed.query:
        return False
    return bool(
        (method == "GET" and parsed.path in {"/health", "/v1/rules"})
        or (method == "PUT" and parsed.path == "/v1/devices/" + device_id)
        or (method == "PUT" and re.fullmatch(r"/v1/rules/" + _ID, parsed.path))
        or (method == "POST" and re.fullmatch(r"/v1/events/" + _ID + r"/ack", parsed.path))
    )


class RelayHTTPError(Exception):
    def __init__(self, status: int):
        self.status = status
        super().__init__("relay_http_error")


class RelayBridge:
    """Outbound HTTPS RPC bridge; prices, SQLite and Firebase stay in the core app.

    Commands can be retried after a lost receipt. Only the existing idempotent
    core operations are admitted. A queue receipt alone is never a core ACK.
    """

    def __init__(self, settings: Settings, app, health: Callable[[], dict], clock: Callable[[], int],
                 *, remote_transport: httpx.AsyncBaseTransport | None = None):
        self.settings, self.app, self.health, self.clock = settings, app, health, clock
        self.owner_id = str(uuid.uuid4())
        self.state = "not_started"
        self.last_contact_at: int | None = None
        self._online = asyncio.Event()
        self._pending: dict | None = None
        self._remote_transport = remote_transport
        self.remote: httpx.AsyncClient | None = None
        self.core: httpx.AsyncClient | None = None

    def status(self) -> dict:
        return {"enabled": True, "state": self.state, "last_contact_at": self.last_contact_at}

    def _failure(self, error: Exception) -> None:
        # HTTP error bodies, URLs, request bodies and authentication never enter logs.
        state = "authentication_failed" if isinstance(error, RelayHTTPError) and error.status in {401, 403} else (
            "owner_conflict" if isinstance(error, RelayHTTPError) and error.status == 409 else "disconnected"
        )
        if self.state != state:
            logging.getLogger("stocksleep").warning("Relay state: %s", state)
        self.state = state
        self._online.clear()

    async def _post(self, path: str, body: dict) -> dict:
        assert self.remote is not None
        response = await self.remote.post(path, json=body)
        if not 200 <= response.status_code < 300:
            raise RelayHTTPError(response.status_code)
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("relay_protocol_error")
        return result

    async def heartbeat_once(self) -> None:
        response = await self._post("/relay/heartbeat", {
            "owner_id": self.owner_id, "device_id": self.settings.device_id, "health": self.health(),
        })
        if response.get("accepted") is not True:
            raise ValueError("relay_protocol_error")
        self.state = "connected"
        self.last_contact_at = self.clock()
        self._online.set()

    async def execute(self, command: dict) -> tuple[int, object]:
        method, path = command.get("method"), command.get("path")
        if not allowed_command(method, path, self.settings.device_id):
            return 400, {"detail": "Unsupported relay command"}
        try:
            body = command.get("body")
            if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > 16 * 1024:
                return 413, {"detail": "Request too large"}
            assert self.core is not None
            # ASGI transport does not enforce HTTP socket timeouts. Bound the
            # actual handler await; an operation already committed may still
            # require an idempotent retry when its response was lost.
            response = await asyncio.wait_for(self.core.request(method, path, json=body), timeout=20)
            result = response.json()
            if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > 64 * 1024:
                return 502, {"detail": "Core response too large"}
            return response.status_code, result
        except asyncio.TimeoutError:
            return 504, {"detail": "PC API response timed out"}
        except asyncio.CancelledError:
            raise
        except Exception:
            return 502, {"detail": "PC API response unavailable"}

    async def _complete_pending(self) -> bool:
        if self._pending is None:
            return True
        try:
            result = await self._post("/relay/complete", self._pending)
        except RelayHTTPError as error:
            if error.status == 409:
                # Expired/replaced leases cannot overwrite a newer receipt.
                self._pending = None
                return False
            raise
        if result.get("accepted") is not True:
            raise ValueError("relay_protocol_error")
        self._pending = None
        return True

    async def command_once(self) -> bool:
        if not await self._complete_pending():
            return False
        response = await self._post("/relay/claim", {"owner_id": self.owner_id})
        command = response.get("command")
        if command is None:
            return False
        if not isinstance(command, dict) or not all(
            isinstance(command.get(field), str) and re.fullmatch(_ID, command[field])
            for field in ("id", "lease_token")
        ):
            raise ValueError("relay_protocol_error")
        status, body = await self.execute(command)
        self._pending = {"owner_id": self.owner_id, "id": command["id"],
                         "lease_token": command["lease_token"], "status": status, "body": body}
        await self._complete_pending()
        return True

    async def _heartbeats(self) -> None:
        while True:
            try:
                await self.heartbeat_once()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._failure(error)
            await asyncio.sleep(2)

    async def _commands(self) -> None:
        while True:
            await self._online.wait()
            try:
                handled = await self.command_once()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._failure(error)
                handled = False
            await asyncio.sleep(0 if handled else 1)

    async def run(self) -> None:
        self.state = "connecting"
        children = []
        try:
            async with httpx.AsyncClient(
                base_url=self.settings.relay_url, timeout=10, follow_redirects=False,
                headers={"Authorization": "Bearer " + self.settings.relay_pc_token,
                         "OAI-Sites-Authorization": "Bearer " + self.settings.relay_sites_token},
                transport=self._remote_transport,
            ) as remote, httpx.AsyncClient(
                base_url="http://stocksleep-core", transport=httpx.ASGITransport(app=self.app),
                headers={"Authorization": "Bearer " + self.settings.device_token}, follow_redirects=False,
            ) as core:
                self.remote, self.core = remote, core
                children = [asyncio.create_task(self._heartbeats()), asyncio.create_task(self._commands())]
                await asyncio.gather(*children)
        finally:
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            self.remote = self.core = None
            self.state = "stopped"
            self._online.clear()
