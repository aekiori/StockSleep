"""Manual real-HTTPS verification using the existing Windows PC launcher.

Inputs: --config <read-only dotenv> --output <new artifact directory>.
Uses a new empty SQLite DB and only OFF audit rules. LIVE and TEST must be
false. Firebase, KIS and Alpaca credentials must be empty. No FCM registration,
quote, alarm, mock transport or fake clock is used. Outputs omit credentials,
personal IDs, bodies, configuration paths and exception URLs.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager, redirect_stderr
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.parse import urlsplit
import uuid

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "scripts" / "run-pc-server.py"
PYTHON = ROOT / "server" / ".venv" / "Scripts" / "python.exe"
AUDIT_PREFIX = "sites-relay-audit-"
PRICE_ONE = "123.456789012345678901234567890123456789"
PRICE_TWO = "123.456789012345678901234567890123456788"
WORK_SECONDS, TOTAL_SECONDS, HTTP_SECONDS = 150, 180, 30
sys.dont_write_bytecode = True


class AuditFailure(Exception):
    """Only fixed non-sensitive codes may be supplied."""


class SafeParser(argparse.ArgumentParser):
    def error(self, _message):
        self.exit(2, "StockSleep relay verification: invalid_arguments\n")


def load_launcher():
    spec = importlib.util.spec_from_file_location("stocksleep_audit_launcher", LAUNCHER)
    if spec is None or spec.loader is None:
        raise AuditFailure("launcher_module_unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextmanager
def pinned_config(api, path):
    # FILE_SHARE_READ allows child reads but prohibits writing/replacing this
    # configuration while a server using it is owned by this verification.
    create = api.k.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x80000000, 1, None, 3, 0x80, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise AuditFailure("config_cannot_be_pinned_read_only")
    try:
        yield
    finally:
        api.k.CloseHandle(handle)


def read_configuration(path):
    try:
        from dotenv import dotenv_values
        if path.stat().st_size > 64 * 1024:
            raise AuditFailure("config_size_limit")
        text = path.read_text(encoding="utf-8-sig")
        with redirect_stderr(io.StringIO()):
            values = dotenv_values(stream=io.StringIO(text), interpolate=False)
    except AuditFailure:
        raise
    except Exception:
        raise AuditFailure("config_unreadable_or_dependencies_missing") from None
    if any(not re.fullmatch(r"STOCKSLEEP_[A-Z0-9_]+", key) for key in values):
        raise AuditFailure("unsupported_config_fields")
    if any("$" + "{" in (value or "") for value in values.values()):
        raise AuditFailure("config_interpolation_not_allowed")
    for key in ("STOCKSLEEP_LIVE_ENABLED", "STOCKSLEEP_TEST_MODE"):
        if (values.get(key) or "").strip().lower() != "false":
            raise AuditFailure("live_and_test_must_be_explicitly_false")
    for key in ("STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT", "STOCKSLEEP_ALPACA_KEY_ID",
                "STOCKSLEEP_ALPACA_SECRET_KEY", "STOCKSLEEP_ALPACA_FEED"):
        if key not in values or (values[key] or "").strip():
            raise AuditFailure("firebase_and_alpaca_fields_must_be_explicitly_empty")
    if any(values.get(key) for key in ("STOCKSLEEP_KIS_APP_KEY", "STOCKSLEEP_KIS_APP_SECRET")):
        raise AuditFailure("kis_credentials_not_allowed_for_relay_audit")
    if (values.get("STOCKSLEEP_KIS_ALLOW_UNENCRYPTED_WS") or "false").strip().lower() != "false":
        raise AuditFailure("kis_stream_not_allowed_for_relay_audit")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", values.get("STOCKSLEEP_DEVICE_ID") or ""):
        raise AuditFailure("invalid_device_configuration")
    for key in ("STOCKSLEEP_DEVICE_TOKEN", "STOCKSLEEP_RELAY_PC_TOKEN", "STOCKSLEEP_RELAY_SITES_TOKEN"):
        token = values.get(key) or ""
        if len(token) < 32 or any(c.isspace() for c in token) or token.startswith("replace-with-"):
            raise AuditFailure("invalid_auth_configuration")
    if values["STOCKSLEEP_DEVICE_TOKEN"] == values["STOCKSLEEP_RELAY_PC_TOKEN"]:
        raise AuditFailure("device_and_pc_auth_must_be_distinct")
    try:
        origin = urlsplit(values.get("STOCKSLEEP_RELAY_URL") or "")
        origin.port
        if (origin.scheme != "https" or not origin.hostname or origin.username is not None
                or origin.password is not None or origin.query or origin.fragment or origin.path not in ("", "/")):
            raise ValueError
    except ValueError:
        raise AuditFailure("invalid_https_origin") from None
    values["STOCKSLEEP_RELAY_URL"] = values["STOCKSLEEP_RELAY_URL"].rstrip("/")
    return values


class Artifact:
    def __init__(self, output, started):
        self.output, self.started, self.records = output, started, []
        self.log = (output / "observations.jsonl").open("x", encoding="utf-8")

    def record(self, event, **safe_fields):
        item = {"at_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "elapsed_seconds": round(time.monotonic() - self.started, 3), "event": event, **safe_fields}
        self.records.append(item)
        self.log.write(json.dumps(item, ensure_ascii=True, sort_keys=True) + "\n")
        self.log.flush()
        print("StockSleep relay verification: " + event, flush=True)

    def require(self, condition, check):
        self.record("check", name=check, passed=bool(condition))
        if not condition:
            raise AuditFailure(check)

    def finish(self, outcome, failure, cleanup, database, rule_id):
        sources = ["scripts/verify-sites-relay.py", "scripts/run-pc-server.py",
                   "server/stocksleep/app.py", "server/stocksleep/relay.py",
                   "server/stocksleep/models.py", "server/stocksleep/config.py",
                   "server/stocksleep/store.py", "server/stocksleep/process_lock.py", "server/stocksleep/sender.py"]
        fingerprints = []
        for name in sources:
            try:
                digest = hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
            except OSError:
                digest = None
            fingerprints.append({"path": name, "sha256": digest})
        summary = {"elapsed_seconds": round(time.monotonic() - self.started, 3), "outcome": outcome,
                   "failure_code": failure, "cleanup": cleanup,
                   "actual_https_response_observed": any(r["event"] == "http_response" and r.get("https") for r in self.records),
                   "clock": "real", "d1": "deployed endpoint; no direct D1 inspection",
                   "database": "pc-data/stocksleep.sqlite3", "database_exists": database.is_file(),
                   "database_contains_private_pairing_metadata": True,
                   "audit_rule_id": rule_id, "audit_prefix": AUDIT_PREFIX,
                   "live_enabled": False, "test_mode": False, "firebase_configured": False, "alpaca_configured": False,
                   "fcm_registration_requested": False, "quote_or_alarm_requested": False,
                   "source_sha256": fingerprints, "observations": self.records,
                   "claim_ceiling": "HTTPS relay to isolated stored-only PC; no LIVE, FCM, phone or listening verdict"}
        (self.output / "result.json").write_text(json.dumps(summary, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
        self.log.close()


class OwnedLauncher:
    def __init__(self, module, api, config, data_dir, deadline, artifact):
        self.module, self.api, self.config, self.data_dir = module, api, config, data_dir
        self.deadline, self.artifact, self.job, self.sink = deadline, artifact, None, None
        self.launches = self.verified_stops = 0

    def start(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 5 or self.job is not None:
            raise AuditFailure("cannot_start_owned_launcher")
        self.module.ensure_port_free()
        environment = {key: value for key, value in os.environ.items()
                       if not key.upper().startswith(("STOCKSLEEP_", "UVICORN_", "FIREBASE_", "GOOGLE_"))
                       and key.upper() != "WEB_CONCURRENCY"}
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        command = [str(PYTHON), "-B", str(LAUNCHER), "--config", str(self.config),
                   "--data-dir", str(self.data_dir), "--max-restarts", "0", "--seconds", str(round(remaining, 3))]
        self.job = self.module.WindowsJob(self.api)
        self.sink = open(os.devnull, "ab", buffering=0)
        try:
            self.job.start(command, environment, ROOT, self.sink)
            self.launches += 1
            self.artifact.record("owned_launcher_started", instance=self.launches,
                                 creation_time_job_assignment=True, max_restarts=0, loopback=True, port=8765)
        except BaseException:
            self.close()
            raise

    def alive(self):
        return self.job is not None and self.job.poll() is None

    def close(self):
        if self.job is None:
            return
        job, sink = self.job, self.sink
        self.job = self.sink = None
        try:
            # Existing close() terminates this Job Object only and checks empty
            # membership within its bounded ten-second wait.
            job.close()
            self.verified_stops += 1
            self.artifact.record("owned_launcher_stopped", instance=self.launches, owned_tree_empty=True)
        finally:
            if sink is not None:
                sink.close()


def read_db(database):
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1) as connection:
        connection.row_factory = sqlite3.Row
        counts = {name: connection.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]
                  for name in ("rules", "activations", "devices", "events", "outbox", "outbox_attempts")}
        rows = [dict(row) for row in connection.execute("SELECT * FROM rules")]
        counts["active_activations"] = connection.execute("SELECT COUNT(*) FROM activations WHERE active <> 0").fetchone()[0]
        return rows, counts


def safe_health(body, online=None):
    if not isinstance(body, dict):
        return False
    delivery, provider, relay = body.get("delivery", {}), body.get("provider", {}), body.get("relay", {})
    valid = (body.get("status") == "available" and body.get("mode") == "stored_only"
             and body.get("is_test") is False and body.get("monitoring") is False
             and isinstance(delivery, dict) and delivery.get("configured") is False
             and delivery.get("device_registered") is False and delivery.get("ready") is False
             and isinstance(provider, dict) and provider.get("transport_ready") is False)
    return valid and (online is None or isinstance(relay, dict) and relay.get("pc_online") is online)


async def verify(owned, values, database, deadline, artifact, rule_id):
    import httpx

    logging.getLogger("httpx").disabled = True
    logging.getLogger("httpcore").disabled = True
    base = values["STOCKSLEEP_RELAY_URL"]
    device_token, pc_token = values["STOCKSLEEP_DEVICE_TOKEN"], values["STOCKSLEEP_RELAY_PC_TOKEN"]
    service_token = values["STOCKSLEEP_RELAY_SITES_TOKEN"]
    async with httpx.AsyncClient(timeout=HTTP_SECONDS, follow_redirects=False) as external, \
            httpx.AsyncClient(timeout=HTTP_SECONDS, follow_redirects=False, trust_env=False) as local:

        async def request(label, method, path, body=None, *, app_auth="device", local_only=False, request_id=None):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AuditFailure("work_deadline")
            headers = {"Cache-Control": "no-cache"}
            if not local_only:
                headers["OAI-Sites-Authorization"] = "Bearer " + service_token
            if app_auth is not None:
                headers["Authorization"] = "Bearer " + (pc_token if app_auth == "pc" else device_token)
            headers["X-StockSleep-Request-Id"] = request_id or str(uuid.uuid4())
            payload = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
            client = local if local_only else external
            origin = "http://127.0.0.1:8765" if local_only else base

            async def exchange():
                async with client.stream(method, origin + path, headers=headers, content=payload,
                                         follow_redirects=False) as response:
                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > 128 * 1024:
                            raise AuditFailure("response_size_limit")
                        chunks.append(chunk)
                    try:
                        decoded = json.loads(b"".join(chunks))
                    except (ValueError, UnicodeError):
                        decoded = None
                    return response.status_code, decoded, response.headers.get("cache-control", "")

            started = time.monotonic()
            try:
                status, result, cache = await asyncio.wait_for(exchange(), timeout=min(HTTP_SECONDS, remaining))
            except AuditFailure:
                raise
            except asyncio.TimeoutError:
                artifact.record("http_request_failed", name=label, failure_code="http_timeout")
                raise AuditFailure("http_timeout") from None
            except Exception:
                artifact.record("http_request_failed", name=label, failure_code="http_transport_failed")
                raise AuditFailure("http_transport_failed") from None
            artifact.record("http_response", name=label, status=status, https=not local_only,
                            elapsed_ms=round((time.monotonic() - started) * 1000), redirected=False)
            return status, result, cache

        async def ready(label):
            until = min(deadline, time.monotonic() + 40)
            while time.monotonic() < until:
                if not owned.alive():
                    raise AuditFailure("owned_launcher_exited_before_ready")
                try:
                    status, health, _ = await request(label + "_local", "GET", "/health", local_only=True)
                except AuditFailure as error:
                    if error.args != ("http_transport_failed",):
                        raise
                    await asyncio.sleep(0.5)
                    continue
                relay = health.get("relay", {}) if isinstance(health, dict) else {}
                if status == 200 and isinstance(relay, dict) and relay.get("state") == "connected":
                    artifact.require(safe_health(health), label + "_local_stored_only")
                    remote_status, remote, cache = await request(label + "_site", "GET", "/health")
                    if remote_status == 200 and safe_health(remote, True):
                        artifact.require("private" in cache.lower() and "no-store" in cache.lower(), label + "_private_no_store")
                        artifact.record("pc_relay_ready", phase=label, pc_online=True, stored_only=True)
                        return
                    if remote_status in (401, 403):
                        raise AuditFailure("site_auth_rejected")
                await asyncio.sleep(0.5)
            raise AuditFailure("pc_relay_ready_timeout")

        def snapshot(expected_body):
            rows, counts = read_db(database)
            matching = [row for row in rows if row["rule_id"] == rule_id]
            artifact.require(len(matching) == 1 and len(rows) == 1, "only_audit_rule_in_sqlite")
            row = matching[0]
            artifact.require(row["device_id"] == values["STOCKSLEEP_DEVICE_ID"], "sqlite_paired_device_binding")
            artifact.require(all(row[key] == expected_body[key] for key in
                                 ("target_price", "version", "activation_id", "symbol", "currency", "direction"))
                             and bool(row["enabled"]) is False and bool(row["deleted"]) is expected_body["deleted"],
                             "sqlite_exact_off_rule_applied")
            artifact.require(counts["devices"] == counts["events"] == counts["outbox"] == counts["outbox_attempts"] == 0
                             and counts["active_activations"] == 0, "no_fcm_events_outbox_or_active_activations")
            return row, counts

        async def write(label, body, expected=200, request_id=None):
            status, result, _ = await request(label, "PUT", "/v1/rules/" + rule_id, body, request_id=request_id)
            artifact.require(status == expected, label + "_status")
            if expected == 200:
                artifact.require(isinstance(result, dict) and result.get("monitoring") is False
                                 and result.get("is_test") is False and result.get("instrument_validated") is False,
                                 label + "_stored_only_response")
                accepted = result.get("rule", {})
                artifact.require(isinstance(accepted, dict) and all(accepted.get(key) == body[key] for key in
                                     ("target_price", "version", "activation_id", "enabled", "deleted")),
                                 label + "_exact_response")
                row, counts = snapshot(body)
                artifact.record("rule_confirmed_in_sqlite_after_http_response", phase=label,
                                version=row["version"], enabled=False, deleted=bool(row["deleted"]),
                                decimal_string_exact=True, activation_count=counts["activations"])
                return row
            return None

        owned.start()
        await ready("initial")
        rows, counts = read_db(database)
        artifact.require(not rows and all(value == 0 for value in counts.values()), "new_database_empty")
        status, listing, _ = await request("initial_rules", "GET", "/v1/rules")
        artifact.require(status == 200 and listing == [], "initial_https_rules_empty")
        status, _, _ = await request("missing_app_auth", "GET", "/health", app_auth=None)
        artifact.require(status == 401, "service_access_does_not_replace_app_auth")
        status, _, _ = await request("pc_auth_on_device_api", "GET", "/health", app_auth="pc")
        artifact.require(status == 401, "pc_auth_rejected_on_device_api")
        status, _, _ = await request("device_auth_on_pc_api", "POST", "/relay/claim",
                                     {"owner_id": AUDIT_PREFIX + "wrong-owner"}, app_auth="device")
        artifact.require(status == 401, "device_auth_rejected_on_pc_api")
        wrong_device = AUDIT_PREFIX + "wrong-device"
        if wrong_device == values["STOCKSLEEP_DEVICE_ID"]:
            wrong_device += "-other"
        status, _, _ = await request("other_device", "PUT", "/v1/devices/" + wrong_device, {"fcm_token": ""})
        artifact.require(status == 404, "other_device_route_rejected")
        for name in ("trigger", "quote"):
            status, _, _ = await request("blocked_test_" + name, "POST", "/v1/test/" + name, {})
            artifact.require(status == 404, "test_" + name + "_route_rejected")

        body = {"symbol": "SSAUDIT", "currency": "USD", "target_price": PRICE_ONE, "direction": "gte",
                "version": 1, "activation_id": AUDIT_PREFIX + "activation-" + uuid.uuid4().hex,
                "enabled": False, "deleted": False}
        first_request_id = str(uuid.uuid4())
        first = await write("off_rule_create", body, request_id=first_request_id)
        replay = await write("same_request_receipt_replay", body, request_id=first_request_id)
        artifact.require(replay["registered_at"] == first["registered_at"], "receipt_replay_does_not_reapply")
        replay = await write("core_idempotent_replay_new_request", body)
        artifact.require(replay["registered_at"] == first["registered_at"]
                         and read_db(database)[1]["activations"] == 1, "core_replay_preserves_registration_and_activation")
        conflict = {**body, "target_price": PRICE_TWO}
        await write("request_id_body_conflict", conflict, 409, first_request_id)
        await write("same_version_conflict", conflict, 409)
        snapshot(body)
        edit = {**body, "version": 2, "target_price": PRICE_TWO,
                "activation_id": AUDIT_PREFIX + "activation-" + uuid.uuid4().hex}
        await write("off_rule_edit", edit)
        await write("stale_version_conflict", body, 409)
        snapshot(edit)

        site_status, site_error, _ = await request("instrument_unavailable_site", "GET", "/v1/instruments?q=SSAUDIT")
        core_status, core_error, _ = await request("instrument_unavailable_core", "GET", "/v1/instruments?q=SSAUDIT", local_only=True)
        artifact.require(site_status == core_status == 503 and isinstance(site_error, dict)
                         and site_error == core_error, "instrument_core_503_json_preserved")
        missing_event = AUDIT_PREFIX + "missing-event-" + uuid.uuid4().hex
        ack_path = "/v1/events/" + missing_event + "/ack"
        site_status, site_error, _ = await request("missing_ack_site", "POST", ack_path, {"stage": "dismissed"})
        core_status, core_error, _ = await request("missing_ack_core", "POST", ack_path, {"stage": "dismissed"}, local_only=True)
        artifact.require(site_status == core_status == 404 and isinstance(site_error, dict)
                         and site_error == core_error, "missing_event_core_404_json_preserved")

        deleted = {**edit, "version": 3, "deleted": True,
                   "activation_id": AUDIT_PREFIX + "activation-" + uuid.uuid4().hex}
        tombstone = await write("off_rule_delete", deleted)
        await write("tombstone_resurrection_conflict", {**deleted, "version": 4, "deleted": False,
                    "activation_id": AUDIT_PREFIX + "activation-" + uuid.uuid4().hex}, 409)
        snapshot(deleted)
        status, listing, _ = await request("read_deleted_rule", "GET", "/v1/rules")
        artifact.require(status == 200 and isinstance(listing, list) and len(listing) == 1
                         and listing[0].get("rule_id") == rule_id and listing[0].get("deleted") is True
                         and listing[0].get("enabled") is False and listing[0].get("monitoring") is False,
                         "deleted_off_tombstone_visible")

        owned.close()
        stopped = time.monotonic()
        await asyncio.sleep(15.5)
        offline_until = min(deadline, stopped + 30)
        while True:
            status, remote, _ = await request("stopped_pc_health", "GET", "/health")
            if status == 200 and safe_health(remote, False):
                break
            if time.monotonic() >= offline_until:
                raise AuditFailure("stopped_pc_health_not_offline")
            await asyncio.sleep(0.5)
        artifact.record("stopped_pc_health_confirmed", real_seconds_since_stop=round(time.monotonic() - stopped, 3),
                        pc_online=False, monitoring=False, delivery_ready=False, provider_transport_ready=False)
        status, _, _ = await request("new_command_while_offline", "GET", "/v1/rules")
        artifact.require(status == 503, "offline_new_command_rejected")
        snapshot(deleted)

        owned.start()
        await ready("restart")
        restored, _ = snapshot(deleted)
        artifact.require(restored["registered_at"] == tombstone["registered_at"], "same_database_tombstone_persists_after_restart")
        status, listing, _ = await request("read_after_restart", "GET", "/v1/rules")
        artifact.require(status == 200 and isinstance(listing, list) and len(listing) == 1
                         and listing[0].get("rule_id") == rule_id and listing[0].get("version") == 3
                         and listing[0].get("target_price") == PRICE_TWO and listing[0].get("deleted") is True
                         and listing[0].get("monitoring") is False, "https_read_persists_after_restart")
        artifact.record("verification_complete", audit_rule_deleted=True, audit_rule_enabled=False)


def sanitize_server_log(path, values):
    if not path.is_file():
        return
    lifecycle = re.compile(r"^INFO:\s+(?:Started server process \[\d+\]|Waiting for application (?:startup|shutdown)\.|"
                           r"Application (?:startup|shutdown) complete\.|Shutting down|Finished server process \[\d+\]|"
                           r"Uvicorn running on http://127\.0\.0\.1:8765 \(Press CTRL\+C to quit\))$")
    state = re.compile(r"^(?:Relay state: (?:authentication_failed|owner_conflict|disconnected)|Outbox worker error: outbox_[A-Za-z0-9_]+)$")
    private = [values[key] for key in ("STOCKSLEEP_DEVICE_ID", "STOCKSLEEP_DEVICE_TOKEN",
               "STOCKSLEEP_RELAY_PC_TOKEN", "STOCKSLEEP_RELAY_SITES_TOKEN", "STOCKSLEEP_RELAY_URL")]
    safe, omitted = [], 0
    with path.open("r", encoding="utf-8", errors="replace") as source:
        for line in source:
            text = line.rstrip("\r\n")
            if not any(value in text for value in private) and (lifecycle.fullmatch(text) or state.fullmatch(text)):
                safe.append(text)
            else:
                omitted += 1
    # This log was created inside the new, verification-owned output directory.
    path.write_text("Sanitized lifecycle/state log; other lines omitted: " + str(omitted) + "\n"
                    + "\n".join(safe) + "\n", encoding="utf-8")


def wait_for_port_free(launcher, overall_deadline, artifact):
    # Job emptiness and exclusive bindability are separate observed invariants.
    # Retain the existing SO_EXCLUSIVEADDRUSE check; permit only bounded socket
    # teardown time, with no process discovery or termination.
    until = min(time.monotonic() + 10, overall_deadline)
    attempts = 0
    while time.monotonic() < until:
        attempts += 1
        try:
            launcher.ensure_port_free()
        except launcher.LauncherError:
            remaining = until - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.1, remaining))
        else:
            artifact.record("loopback_port_bind_confirmed", retries=attempts - 1)
            return
    artifact.record("loopback_port_bind_failed", retries=max(0, attempts - 1),
                    failure_code="loopback_port_bind_timeout")
    raise AuditFailure("loopback_port_bind_timeout")


def main(argv=None):
    parser = SafeParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="Read-only explicit dotenv configuration.")
    parser.add_argument("--output", required=True, type=Path, help="New artifact directory; existing directories are refused.")
    args = parser.parse_args(argv)
    started = time.monotonic()
    artifact = owned = database = None
    failure, outcome, cleanup = None, "failed", "not_started"
    rule_id = AUDIT_PREFIX + uuid.uuid4().hex
    try:
        if os.name != "nt" or not PYTHON.is_file():
            raise AuditFailure("existing_windows_server_python_required")
        launcher = load_launcher()
        api = launcher.WinAPI()
        config = args.config.expanduser().resolve()
        with pinned_config(api, config):
            values = read_configuration(config)
            output = args.output.expanduser().resolve()
            try:
                output.mkdir(parents=True, exist_ok=False)
            except OSError:
                raise AuditFailure("output_must_be_a_new_directory") from None
            artifact = Artifact(output, started)
            artifact.record("configuration_safety_confirmed", live_enabled=False, test_mode=False,
                            firebase_empty=True, alpaca_empty=True, config_pinned_read_only=True)
            data_dir = output / "pc-data"
            database = data_dir / "stocksleep.sqlite3"
            # Actual backend Settings validation is reused without creating a
            # sender/catalog/worker. The explicit data override prevents use of
            # either a personal config DB or the launcher's default DB.
            selected = argparse.Namespace(config=config, data_dir=data_dir)
            _, selected_database = launcher.prepare(selected, api)
            artifact.require(database.is_absolute() and selected_database == database
                             and not database.exists(), "explicit_new_absolute_database")
            deadline = started + WORK_SECONDS
            owned = OwnedLauncher(launcher, api, config, data_dir, deadline, artifact)
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AuditFailure("work_deadline")
                asyncio.run(asyncio.wait_for(verify(owned, values, database, deadline, artifact, rule_id), remaining))
                outcome = "passed"
            except asyncio.TimeoutError:
                failure = "work_deadline"
            except AuditFailure as error:
                failure = error.args[0]
            except KeyboardInterrupt:
                failure = "interrupted"
            except Exception:
                failure = "unexpected_runtime_failure"
            finally:
                try:
                    owned.close()
                    cleanup = "owned_tree_verified_empty" if owned.launches else "not_started"
                    wait_for_port_free(launcher, started + TOTAL_SECONDS, artifact)
                    artifact.record("cleanup_verified", owned_tree_empty=bool(owned.launches),
                                    loopback_port_free=True, launches=owned.launches, verified_stops=owned.verified_stops)
                except AuditFailure as error:
                    cleanup, outcome, failure = "cleanup_not_verified", "failed", failure or error.args[0]
                except Exception:
                    cleanup, outcome, failure = "cleanup_not_verified", "failed", failure or "cleanup_not_verified"
                try:
                    sanitize_server_log(data_dir / "server.log", values)
                    if database.is_file():
                        rows, counts = read_db(database)
                        audit = next((row for row in rows if row["rule_id"] == rule_id), None)
                        safe = ((audit is None or not audit["enabled"]) and counts["devices"] == 0
                                and counts["events"] == counts["outbox"] == counts["outbox_attempts"] == counts["active_activations"] == 0)
                        artifact.record("final_database_state", audit_rule_present=audit is not None,
                                        audit_rule_enabled=bool(audit["enabled"]) if audit else False,
                                        audit_rule_deleted=bool(audit["deleted"]) if audit else False,
                                        no_delivery_material=bool(safe))
                        if not safe:
                            outcome, failure = "failed", failure or "unsafe_final_database_state"
                    if time.monotonic() - started > TOTAL_SECONDS:
                        outcome, failure = "failed", failure or "overall_180_second_limit_exceeded"
                    if failure:
                        artifact.record("verification_failed", failure_code=failure)
                    artifact.finish(outcome, failure, cleanup, database, rule_id)
                except Exception:
                    outcome, failure = "failed", failure or "artifact_finalization_failed"
                    print("StockSleep relay verification: artifact_finalization_failed", file=sys.stderr, flush=True)
            return 0 if outcome == "passed" else 1
    except (AuditFailure, KeyboardInterrupt) as error:
        code = error.args[0] if isinstance(error, AuditFailure) else "interrupted"
        if artifact is not None and not artifact.log.closed:
            try:
                artifact.record("verification_failed", failure_code=code)
                artifact.finish("failed", code, cleanup, database or artifact.output / "pc-data" / "stocksleep.sqlite3", rule_id)
            except Exception:
                artifact.log.close()
        print("StockSleep relay verification: " + code, file=sys.stderr, flush=True)
        return 2
    except Exception:
        if artifact is not None and not artifact.log.closed:
            try:
                artifact.record("verification_failed", failure_code="setup_failed")
                artifact.finish("failed", "setup_failed", cleanup, database or artifact.output / "pc-data" / "stocksleep.sqlite3", rule_id)
            except Exception:
                artifact.log.close()
        print("StockSleep relay verification: setup_failed", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
