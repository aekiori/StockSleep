"""Isolated Windows lifecycle verification; local HTTP only, no real credentials.

Run using server/.venv/Scripts/python.exe -B scripts/tests/test_pc_server_launcher.py.
Each run creates a new artifacts directory, retaining its logs and source receipt.
The fixture config contains only a disposable random bearer and OFF-mode values.
"""
from __future__ import annotations

import argparse
import ast
import ctypes as C
from contextlib import closing, redirect_stdout
from ctypes import wintypes as W
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import venv


sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "run-pc-server.py"
PYTHON = ROOT / "server" / ".venv" / "Scripts" / "python.exe"
sys.path.insert(0, str(SCRIPT.parent))
sys.path.insert(0, str(ROOT / "server"))
import kis_credentials

spec = importlib.util.spec_from_file_location("pc_launcher", SCRIPT)
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)
ARTIFACTS: Path
OBSERVATIONS: list[dict] = []
FIXTURE_TOKENS: list[str] = []


def observe(test: str, **facts):
    OBSERVATIONS.append({"test": test, **facts})


def child_environment():
    # Explicitly remove inherited production configuration before starting every
    # fixture process. Uvicorn's dotenv loading is never requested.
    return {key: value for key, value in os.environ.items()
            if not key.upper().startswith(("STOCKSLEEP_", "UVICORN_"))
            and key.upper() != "WEB_CONCURRENCY"}


def eventually(predicate, timeout=12, message="Timed out waiting for fixture state"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(message)


def port_closed():
    with socket.socket() as probe:
        probe.settimeout(0.2)
        return probe.connect_ex(("127.0.0.1", 8765)) != 0


def http(path, *, token=None, method="GET", body=None):
    headers = {}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request("http://127.0.0.1:8765" + path,
                                     data=data, headers=headers, method=method)
    # Prevent inherited system proxy settings from routing fixture HTTP remotely.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=1) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def ready():
    try:
        status, body = http("/health")
        return body if status == 200 else None
    except (OSError, ValueError):
        return None


class Fixture:
    def __init__(self, name):
        self.directory = ARTIFACTS / name
        self.directory.mkdir()
        self.data = self.directory / "data"
        self.config = self.directory / "fixture.env"
        self.token = secrets.token_urlsafe(36)
        FIXTURE_TOKENS.append(self.token)
        self.device_id = "pc-fixture-" + secrets.token_hex(8)
        self.rule_id = "off-rule-" + secrets.token_hex(8)
        self.activation = "fixture-" + secrets.token_hex(8)
        self.config.write_text(
            "# DISPOSABLE LOCAL VERIFICATION ONLY. No production config is read.\n"
            f"STOCKSLEEP_DEVICE_ID={self.device_id}\n"
            f"STOCKSLEEP_DEVICE_TOKEN={self.token}\n"
            "STOCKSLEEP_LIVE_ENABLED=false\n"
            "STOCKSLEEP_TEST_MODE=false\n"
            "STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT=\n"
            "STOCKSLEEP_ALPACA_KEY_ID=\n"
            "STOCKSLEEP_ALPACA_SECRET_KEY=\n"
            "STOCKSLEEP_ALPACA_FEED=\n", encoding="utf-8")

    def args(self, **changes):
        values = dict(config=self.config, data_dir=self.data, keep_awake=False,
                      max_restarts=1, restart_delay=1, seconds=None)
        values.update(changes)
        return argparse.Namespace(**values)

    def rule(self):
        return {"symbol": "AAPL", "currency": "USD", "target_price": "123.4500",
                "direction": "gte", "version": 1, "activation_id": self.activation,
                "enabled": False, "deleted": False}


class HeldProcess:
    """Hold an OS process handle after proving membership in this test's job."""
    def __init__(self, api, job, pid):
        self.api, self.pid = api, pid
        # No global process inventory or PID-only killing. Open while it is in
        # the fixture job, validate membership, then retain that exact handle.
        self.handle = api.k.OpenProcess(0x00100000 | 0x1000 | 0x0001, False, pid)
        api.check(self.handle, "OpenProcess fixture")
        try:
            assigned = W.BOOL()
            api.check(api.k.IsProcessInJob(self.handle, job.handle, C.byref(assigned)),
                      "IsProcessInJob fixture")
            if not assigned.value:
                raise AssertionError("Refusing to act on a process outside the fixture job")
        except BaseException:
            self.close()
            raise

    def terminate(self):
        self.api.k.TerminateProcess.argtypes = [W.HANDLE, W.UINT]
        self.api.k.TerminateProcess.restype = W.BOOL
        self.api.check(self.api.k.TerminateProcess(self.handle, 91), "TerminateProcess fixture")

    def exited(self):
        return self.api.k.WaitForSingleObject(self.handle, 0) == 0

    def close(self):
        if self.handle:
            self.api.k.CloseHandle(self.handle)
            self.handle = None


class RunningLauncher:
    """An additional test-owned job guarantees cleanup even if assertions fail."""
    def __init__(self, fixture, name="launcher", **options):
        self.fixture = fixture
        self.api = launcher.WinAPI()
        self.job = launcher.WindowsJob(self.api)
        self.path = fixture.directory / (name + ".log")
        self.log = self.path.open("ab", buffering=0)
        args = fixture.args(**options)
        command = [str(PYTHON), "-B", str(SCRIPT), "--config", str(args.config),
                   "--data-dir", str(args.data_dir), "--max-restarts", str(args.max_restarts),
                   "--restart-delay", str(args.restart_delay)]
        if args.keep_awake:
            command.append("--keep-awake")
        for flag in ("check_config", "require_existing_db", "watchdog", "use_kis_keys"):
            if getattr(args, flag, False):
                command.append("--" + flag.replace("_", "-"))
        if args.seconds is not None:
            command += ["--seconds", str(args.seconds)]
        try:
            self.job.start(command, child_environment(), ROOT, self.log)
        except BaseException:
            self.close()
            raise

    def text(self):
        return self.path.read_text(encoding="utf-8", errors="replace")

    def launch_pid(self):
        match = re.search(r"launcher_started pid=(\d+)", self.text())
        return int(match.group(1)) if match else None

    def server_pid(self, attempt=0):
        match = re.search(rf"server_process_started pid=(\d+) attempt={attempt}(?:\s|$)", self.text())
        return int(match.group(1)) if match else None

    def hold(self, pid):
        return HeldProcess(self.api, self.job, pid)

    def hold_members(self):
        return [self.hold(pid) for pid in self.job.members()]

    def wait_exit(self, timeout=15):
        eventually(lambda: self.job.poll() is not None, timeout, "Launcher did not exit")
        return self.job.poll()

    def close(self):
        try:
            self.job.close()
        finally:
            self.log.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


@unittest.skipUnless(os.name == "nt", "Actual Windows process ownership is required")
class LauncherTests(unittest.TestCase):
    def assert_safe_log(self, text):
        for token in FIXTURE_TOKENS:
            # Use assertTrue to avoid failure output reflecting the bearer value.
            self.assertTrue(token not in text, "Fixture bearer leaked into a process log")

    def assert_off_health(self, body):
        self.assertEqual(body["mode"], "stored_only")
        self.assertIs(body["is_test"], False)
        self.assertIs(body["monitoring"], False)
        self.assertEqual(body["delivery"]["sender"], "unconfigured")
        self.assertIs(body["delivery"]["configured"], False)
        self.assertIs(body["delivery"]["ready"], False)
        self.assertEqual(body["provider"]["state"], "live_disabled")

    def test_01_syntax_and_preparation_preserve_modes_and_external_db(self):
        ast.parse(SCRIPT.read_text(encoding="utf-8"))
        fixture = Fixture("01-preparation")
        api = launcher.WinAPI()
        # Pure preparation only: injected inherited values must neither supply
        # credentials nor override this fixture's explicit OFF/OFF modes.
        with patch.dict(os.environ, {"STOCKSLEEP_LIVE_ENABLED": "true",
                                     "STOCKSLEEP_TEST_MODE": "true",
                                     "STOCKSLEEP_INHERITED_PROBE": "discard-me",
                                     "UVICORN_WORKERS": "7", "WEB_CONCURRENCY": "7"}):
            original = os.environ.copy()
            environment, database = launcher.prepare(fixture.args(), api)
            self.assertTrue(dict(os.environ) == original, "Preparation did not restore the original environment")
        self.assertEqual(environment["STOCKSLEEP_LIVE_ENABLED"], "false")
        self.assertEqual(environment["STOCKSLEEP_TEST_MODE"], "false")
        self.assertNotIn("STOCKSLEEP_INHERITED_PROBE", environment)
        self.assertNotIn("UVICORN_WORKERS", environment)
        self.assertNotIn("WEB_CONCURRENCY", environment)
        self.assertEqual(database, fixture.data / "stocksleep.sqlite3")
        # An explicitly selected absolute DB is preserved when --data-dir is absent.
        chosen = fixture.directory / "chosen" / "explicit.sqlite3"
        fixture.config.write_text(fixture.config.read_text() + f"STOCKSLEEP_DATABASE={chosen}\n")
        _, accepted = launcher.prepare(fixture.args(data_dir=None), api)
        self.assertEqual(accepted, chosen)
        # Blank database entries default to LOCALAPPDATA without reading an old DB.
        fixture.config.write_text(fixture.config.read_text().replace(str(chosen), ""))
        with patch.dict(os.environ, {"LOCALAPPDATA": str(fixture.directory / "fake-localappdata")}):
            _, default = launcher.prepare(fixture.args(data_dir=None), api)
        self.assertEqual(default, fixture.directory / "fake-localappdata" / "StockSleep" / "data" / "stocksleep.sqlite3")
        self.assertFalse(default.exists())
        observe(self._testMethodName, inherited_configuration_discarded=True,
                explicit_modes_preserved=True, explicit_db_preserved=True, default_db_resolved_without_opening=True)

    def test_02_missing_settings_are_secret_free_and_start_no_server(self):
        fixture = Fixture("02-config-errors")
        fixture.config.write_text(fixture.config.read_text().replace("STOCKSLEEP_TEST_MODE=false\n", ""))
        with RunningLauncher(fixture) as running:
            self.assertEqual(running.wait_exit(), 2)
            text = running.text()
            self.assertIn("explicitly set STOCKSLEEP_TEST_MODE", text)
            self.assertNotIn("server_process_started", text)
            self.assert_safe_log(text)
        # Existing core validation rejects missing bearer using a field-only error.
        fixture.config.write_text(fixture.config.read_text() + "STOCKSLEEP_TEST_MODE=false\nSTOCKSLEEP_DEVICE_TOKEN=short\n")
        with RunningLauncher(fixture, name="invalid-token") as running:
            self.assertEqual(running.wait_exit(), 2)
            text = running.text()
            self.assertIn("STOCKSLEEP_DEVICE_TOKEN", text)
            self.assertNotIn("server_process_started", text)
            self.assert_safe_log(text)
        self.assertTrue(port_closed())
        observe(self._testMethodName, no_child_server=True, secret_free_validation=True)

    def test_03_real_launch_auth_restart_persistence_and_bounded_cleanup(self):
        self.assertTrue(port_closed(), "Fixture port is occupied; no existing process will be touched")
        fixture = Fixture("03-restart-persistence")
        with RunningLauncher(fixture, seconds=12, keep_awake=True) as running:
            health = eventually(ready)
            self.assert_off_health(health)
            self.assertEqual(http("/v1/rules")[0], 401)
            self.assertEqual(http("/v1/rules", token="invalid-fixture-auth")[0], 401)
            self.assertEqual(http("/v1/rules", token=fixture.token), (200, []))
            def check_idle_request():
                code, state = http("/v1/devices/" + fixture.device_id, token=fixture.token,
                                   method="PUT", body={"night": {"op": "status"}})
                self.assertEqual(code, 200)
                self.assertIs(state["sleep_prevented"], True)
                self.assertEqual(state["sleep_status"], "active")
                self.assertIs(state["active"], False)
            check_idle_request()
            self.assertEqual(http("/v1/test/trigger", token=fixture.token, method="POST",
                                  body={"rule_id": fixture.rule_id})[0], 404)
            status, accepted = http("/v1/rules/" + fixture.rule_id, token=fixture.token,
                                    method="PUT", body=fixture.rule())
            self.assertEqual(status, 200)
            self.assertIs(accepted["rule"]["enabled"], False)
            self.assertIs(accepted["monitoring"], False)
            first_pid = eventually(running.server_pid)
            before = running.hold_members()
            self.assertGreaterEqual(len(before), 4, "Expected outer/real launcher and venv/server descendants")
            try:
                first = running.hold(first_pid)
                failed_at = time.monotonic()
                try:
                    first.terminate()  # Kill only the already verified fixture-owned venv server root.
                    eventually(first.exited)
                finally:
                    first.close()
                next_pid = eventually(lambda: running.server_pid(1))
                elapsed = time.monotonic() - failed_at
                self.assertNotEqual(first_pid, next_pid)
                self.assertGreaterEqual(elapsed, 1.0)
                self.assert_off_health(eventually(ready))
                check_idle_request()
                status, rules = http("/v1/rules", token=fixture.token)
                self.assertEqual(status, 200)
                self.assertEqual(len(rules), 1)
                self.assertEqual(rules[0]["rule_id"], fixture.rule_id)
                self.assertEqual(rules[0]["activation_id"], fixture.activation)
                self.assertEqual(rules[0]["target_price"], "123.4500")
                self.assertEqual(rules[0]["version"], 1)
                self.assertIs(rules[0]["enabled"], False)
                after = running.hold_members()
                try:
                    self.assertEqual(running.wait_exit(timeout=16), 0)
                    eventually(lambda: all(process.exited() for process in before + after))
                    eventually(port_closed)
                finally:
                    for process in after:
                        process.close()
                text = running.text()
                self.assertEqual(text.count("server_process_started"), 2)
                self.assertEqual(text.count("restart_wait"), 1)
                self.assertIn("keep_awake_enabled", text)
                self.assertIn("keep_awake_restored", text)
                self.assert_safe_log(text)
                self.assert_safe_log((fixture.data / "server.log").read_text())
                observe(self._testMethodName, initial_pid=first_pid, restarted_pid=next_pid,
                        restart_delay_seconds=round(elapsed, 3), unauthorized_status=401,
                        authenticated_status=200, rule_persisted=True, attempts=2,
                        owned_processes_before=len(before), owned_processes_after=len(after),
                        all_owned_process_handles_exited=True, port_closed=True,
                        keep_awake_native_apply_and_restore_succeeded=True,
                        awake_status_before_and_after_child_restart=True)
            finally:
                for process in before:
                    process.close()

    def test_04_competing_launcher_does_not_touch_the_owner(self):
        fixture = Fixture("04-single-instance")
        with RunningLauncher(fixture, seconds=6) as owner:
            self.assert_off_health(eventually(ready))
            with RunningLauncher(fixture, name="competitor", seconds=2) as competitor:
                self.assertEqual(competitor.wait_exit(), 2)
                self.assertIn("Another PC launcher owns this database", competitor.text())
                self.assertNotIn("server_process_started", competitor.text())
                self.assert_safe_log(competitor.text())
            self.assertIsNone(owner.job.poll())
            self.assert_off_health(ready())
            self.assertEqual(owner.wait_exit(), 0)
            eventually(port_closed)
            observe(self._testMethodName, competitor_exit=2, owner_survived=True, port_closed=True)

    def abrupt_exit(self, name, kill_outer):
        fixture = Fixture(name)
        api = launcher.WinAPI()
        sentinel_job = launcher.WindowsJob(api)
        sentinel_log = (fixture.directory / "unrelated-sentinel.log").open("ab", buffering=0)
        sentinel_job.start([str(PYTHON), "-B", "-c", "import time; time.sleep(30)"],
                           child_environment(), ROOT, sentinel_log)
        try:
            with RunningLauncher(fixture, seconds=20) as running:
                self.assert_off_health(eventually(ready))
                actual_pid = eventually(running.launch_pid)
                outer_pid = running.job.pid
                self.assertNotEqual(actual_pid, outer_pid, "This environment did not exercise the venv redirector branch")
                handles = running.hold_members()
                victim = running.hold(outer_pid if kill_outer else actual_pid)
                try:
                    victim.terminate()
                    eventually(lambda: all(process.exited() for process in handles), timeout=12)
                    eventually(port_closed)
                    self.assertIsNone(sentinel_job.poll())
                    self.assertTrue(sentinel_job.members())
                    self.assert_safe_log(running.text())
                    observe(name, outer_launcher_pid=outer_pid, real_launcher_pid=actual_pid,
                            terminated_pid=victim.pid, owned_process_count=len(handles),
                            all_owned_process_handles_exited=True, port_closed=True,
                            unrelated_sentinel_survived=True,
                            scenario="outer_venv_abrupt_exit" if kill_outer else "actual_launcher_abrupt_exit")
                finally:
                    victim.close()
                    for process in handles:
                        process.close()
        finally:
            sentinel_job.close()
            sentinel_log.close()

    def test_05_launcher_abrupt_death_closes_server_tree_only(self):
        self.abrupt_exit("05-launcher-death", kill_outer=False)

    def test_06_outer_venv_death_closes_server_tree(self):
        self.abrupt_exit("06-outer-venv-death", kill_outer=True)

    def test_07_nonfinite_duration_is_rejected(self):
        fixture = Fixture("07-nonfinite")
        with RunningLauncher(fixture, seconds=float("nan")) as running:
            self.assertEqual(running.wait_exit(), 2)
            self.assertNotIn("launcher_started", running.text())
            self.assert_safe_log(running.text())
        observe(self._testMethodName, invalid_duration_rejected=True, no_server_started=True)

    def test_08_offline_check_never_starts_or_initializes_a_database(self):
        fixture = Fixture("08-config-check")
        with RunningLauncher(fixture, check_config=True) as running:
            self.assertEqual(running.wait_exit(), 0)
            self.assertIn("configuration_checked mode=stored_only database_exists=False", running.text())
            self.assertNotIn("launcher_started", running.text())
            self.assert_safe_log(running.text())
        with RunningLauncher(fixture, name="missing", require_existing_db=True) as running:
            self.assertEqual(running.wait_exit(), 2)
            self.assertIn("Expected an existing SQLite file", running.text())
            self.assertNotIn("server_process_started", running.text())
        self.assertFalse(fixture.data.exists())
        fixture.data.mkdir()
        database = fixture.data / "stocksleep.sqlite3"
        database.write_bytes(b"not a database")
        with self.assertRaises(launcher.LauncherError):
            launcher.check_existing_database(database)
        import sqlite3
        other = fixture.data / "paired.sqlite3"
        with sqlite3.connect(other) as conn:
            conn.execute("CREATE TABLE fixture (id INTEGER)")
        conn.close()
        launcher.check_existing_database(other)
        self.assertTrue(port_closed())
        observe(self._testMethodName, no_process_or_db_created=True,
                stale_path_refused=True, non_sqlite_refused=True, sqlite_header_accepted=True)

    def test_09_watchdog_requires_continuous_failure_and_resets_after_recovery(self):
        watch = launcher.LocalWatchdog(0)
        for now in range(5, 65, 5):
            self.assertFalse(watch.observe(now, False))
        self.assertFalse(watch.observe(65, True))
        self.assertFalse(watch.observe(70, False))
        self.assertFalse(watch.observe(670, False))  # No samples while asleep.
        for now in range(675, 730, 5):
            self.assertFalse(watch.observe(now, False))
        self.assertTrue(watch.observe(730, False))
        for now in range(735, 1335, 5):
            self.assertFalse(watch.observe(now, True))
            self.assertFalse(watch.stable(now))
        self.assertFalse(watch.observe(1335, True))
        self.assertTrue(watch.stable(1335))
        self.assertFalse(watch.observe(1935, True))
        self.assertFalse(watch.stable(1935))
        observe(self._testMethodName, simulated_monotonic_seconds=True, gap_breaks_streak=True,
                failed_after_seconds=60, healthy_budget_reset_seconds=600)

    def test_10_watchdog_recovers_a_live_process_with_no_api(self):
        """First child is a local 503 fixture. The replacement is real Uvicorn.

        Only the first watchdog has short observation intervals. No user
        settings, external connection, server route or real sender is used.
        """
        self.assertTrue(port_closed())
        fixture = Fixture("10-watchdog")
        args = fixture.args(seconds=8, watchdog=True, require_existing_db=False)
        api = launcher.WinAPI()
        environment, database = launcher.prepare(args, api)
        original_start = launcher.WindowsJob.start
        original_watch = launcher.LocalWatchdog
        real_probe = launcher.local_api_responding
        children, observations = [], []

        def start(job, command, environment, cwd, log):
            if not children:
                command = [str(PYTHON), "-B", "-c",
                           "from http.server import BaseHTTPRequestHandler,HTTPServer\n"
                           "class Unavailable(BaseHTTPRequestHandler):\n"
                           " def do_GET(self): self.send_error(503)\n"
                           "HTTPServer(('127.0.0.1',8765),Unavailable).serve_forever()"]
            original_start(job, command, environment, cwd, log)
            children.append(job.pid)

        def watch_factory(now):
            watch = original_watch(now)
            watch.interval = 0.3
            watch.next_check = now + 0.5
            if len(children) == 1:
                watch.timeout = 1.2
            return watch

        def probe():
            result = real_probe()
            observations.append((len(children), result))
            return result

        with patch.object(launcher.WindowsJob, "start", start), patch.object(
            launcher, "LocalWatchdog", watch_factory
        ), patch.object(launcher, "local_api_responding", probe), patch.object(
            launcher.signal, "signal"
        ), patch.object(launcher, "report") as reports:
            self.assertEqual(launcher.supervise(args, api, environment, database), 0)
        self.assertEqual(len(children), 2)
        self.assertIn("local_api_unresponsive", [c.args[0] for c in reports.call_args_list])
        self.assertIn((1, False), observations)
        self.assertIn((2, True), observations)
        self.assertTrue(database.is_file())
        log = (fixture.data / "server.log").read_text()
        self.assertIn("503", log)
        self.assert_safe_log(log)
        eventually(port_closed)
        observe(self._testMethodName, first_child_http_503_fixture=True, shortened_failure_period_seconds=1.2,
                restarted_to_real_uvicorn=True, offline_mode_responding=True, child_pids=children,
                probes=observations, port_closed=True)

    def test_11_windows_key_store_and_launcher_opt_in(self):
        fixture = Fixture("11-kis-local")
        key, secret = secrets.token_urlsafe(36), secrets.token_urlsafe(48)
        FIXTURE_TOKENS.extend([key, secret])
        with patch.dict(os.environ, {"LOCALAPPDATA": str(fixture.directory / "profile")}):
            path = kis_credentials.key_file()
            self.assertTrue(path.is_relative_to(fixture.directory))
            with self.assertRaises(kis_credentials.CredentialError):
                kis_credentials.read_keys()
            for invalid in ("", "two words", "secret\n", "a" * 4097, key):
                with self.assertRaises(kis_credentials.CredentialError):
                    kis_credentials.save_keys(key, invalid)
            self.assertFalse(path.exists())
            kis_credentials.save_keys(key, secret)
            self.assertTrue(kis_credentials.read_keys() == (key, secret))
            sealed = path.read_bytes()
            self.assertTrue(key.encode() not in sealed and secret.encode() not in sealed)
            with self.assertRaises(FileExistsError):
                kis_credentials.save_keys(secret, key)
            self.assertTrue(kis_credentials.read_keys() == (key, secret))
            with RunningLauncher(fixture, check_config=True, use_kis_keys=True) as running:
                self.assertEqual(running.wait_exit(), 0)
                self.assertIn("mode=stored_only", running.text())
                self.assertIn("provider=kis kis_credentials_present=True", running.text())
                self.assertNotIn("server_process_started", running.text())
                self.assert_safe_log(running.text())
            with RunningLauncher(fixture, name="no-opt-in", check_config=True) as running:
                self.assertEqual(running.wait_exit(), 0)
                self.assertIn("kis_credentials_present=False", running.text())
                self.assert_safe_log(running.text())
            kis_credentials.save_keys(secret, key, replace=True)
            self.assertTrue(kis_credentials.read_keys() == (secret, key))
            path.write_bytes(b"invalid-fixture-file")
            with RunningLauncher(fixture, name="invalid-key-file", check_config=True, use_kis_keys=True) as running:
                self.assertEqual(running.wait_exit(), 2)
                self.assertIn("Cannot open Windows KIS credentials", running.text())
                self.assert_safe_log(running.text())
            self.assertFalse(fixture.data.exists())
        observe(self._testMethodName, windows_dpapi_roundtrip=True, isolated_profile=True,
                opted_in_only=True, silent_replacement_prevented=True, corrupted_file_rejected=True,
                live_enabled=False, server_started=False)

    def test_12_relay_audit_rejects_keys_and_stream_even_with_live_off(self):
        # Only call the offline configuration reader. Never run the HTTPS audit.
        module = importlib.util.spec_from_file_location("relay_audit", SCRIPT.with_name("verify-sites-relay.py"))
        audit = importlib.util.module_from_spec(module)
        module.loader.exec_module(audit)
        fixture = Fixture("12-audit-boundary")
        config = fixture.config.read_text() + (
            "STOCKSLEEP_PROVIDER=kis\nSTOCKSLEEP_RELAY_URL=https://fixture.invalid\n"
            f"STOCKSLEEP_RELAY_PC_TOKEN={secrets.token_urlsafe(36)}\n"
            f"STOCKSLEEP_RELAY_SITES_TOKEN={secrets.token_urlsafe(36)}\n"
        )
        fixture.config.write_text(config)
        self.assertEqual(audit.read_configuration(fixture.config)["STOCKSLEEP_PROVIDER"], "kis")
        for setting in ("APP_KEY=fixture-key", "APP_SECRET=fixture-secret", "ALLOW_UNENCRYPTED_WS=true"):
            fixture.config.write_text(config + "STOCKSLEEP_KIS_" + setting + "\n")
            with self.assertRaises(audit.AuditFailure):
                audit.read_configuration(fixture.config)
        observe(self._testMethodName, offline_reader_only=True, key_and_stream_rejected=True)

    def test_13_firebase_opt_in_is_offline_or_explicit(self):
        from stocksleep import config
        fixture = Fixture("13-firebase-local")
        profile = fixture.directory / "profile"
        marker = profile / "StockSleep/firebase-service-account.json"
        marker.parent.mkdir(parents=True)
        marker.write_text("fixture only: not a credential")
        api = launcher.WinAPI()
        with patch.dict(os.environ, {"LOCALAPPDATA": str(profile)}):
            self.assertEqual(launcher.local_firebase_path(), marker)
            # A fixture under artifacts is not an allowable real key path.
            with self.assertRaisesRegex(launcher.LauncherError, "outside the workspace"):
                launcher.prepare(fixture.args(check_config=True, use_firebase=True), api)
            with patch.object(config, "WORKSPACE_ROOT", fixture.directory / "other-project"):
                with self.assertRaisesRegex(launcher.LauncherError, "validate-firebase"):
                    launcher.prepare(fixture.args(use_firebase=True), api)
                output = io.StringIO()
                with redirect_stdout(output):
                    env, _ = launcher.prepare(fixture.args(check_config=True, use_firebase=True), api)
                self.assertEqual(env["STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT"], str(marker))
                self.assertIn("mode=stored_only", output.getvalue())
                self.assertNotIn(str(marker), output.getvalue())
                self.assertFalse(fixture.data.exists())
                fixture.config.write_text(fixture.config.read_text().replace(
                    "STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT=", "STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT=other"))
                with self.assertRaisesRegex(launcher.LauncherError, "either"):
                    launcher.prepare(fixture.args(check_config=True, use_firebase=True), api)
        observe(self._testMethodName, explicit_path_only=True, no_server_or_db=True)

    def test_14_firebase_probe_never_delivers_or_starts_workers(self):
        import firebase_admin
        from firebase_admin import credentials, messaging
        from stocksleep import config

        fixture = Fixture("14-firebase-dry-run")
        marker = fixture.directory / "StockSleep/firebase-service-account.json"
        marker.parent.mkdir()
        account = {"type": "service_account", "project_id": "test-firebase",
                   "client_email": "app@test-firebase.iam.gserviceaccount.com",
                   "token_uri": "https://oauth2.googleapis.com/token"}
        marker.write_text(json.dumps(account))
        client = fixture.directory / "android/app/google-services.json"
        client.parent.mkdir(parents=True)
        client.write_text(json.dumps({"project_info": {"project_id": "test-firebase"},
                                     "client": [{"client_info": {"android_client_info": {
                                         "package_name": "com.stocksleep.app"}}}]}))
        db = fixture.directory / "paired.sqlite3"
        token = secrets.token_urlsafe(40)
        FIXTURE_TOKENS.append(token)
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE devices(device_id TEXT, fcm_token TEXT, token_invalid INTEGER)")
            conn.execute("INSERT INTO devices VALUES(?,?,0)", (fixture.device_id, token))
            conn.commit()
        original = db.read_bytes()
        fixture.config.write_text(fixture.config.read_text() + f"STOCKSLEEP_DATABASE={db}\n")
        output = io.StringIO()
        with (patch.dict(os.environ, {"LOCALAPPDATA": str(fixture.directory)}),
              patch.object(launcher, "ROOT", fixture.directory),
              patch.object(config, "WORKSPACE_ROOT", fixture.directory / "other-project"),
              patch.object(credentials, "Certificate"),
              patch.object(firebase_admin, "initialize_app") as initialize,
              patch.object(firebase_admin, "delete_app") as delete,
              patch.object(messaging, "send", return_value="simulated") as send,
              patch.object(launcher, "supervise") as supervise,
              redirect_stdout(output)):
            self.assertEqual(launcher.main(["--config", str(fixture.config), "--validate-firebase"]), 0)
            send.assert_called_once()
            self.assertIs(send.call_args.kwargs["dry_run"], True)
            self.assertIs(send.call_args.kwargs["app"], initialize.return_value)
            message = send.call_args.args[0]
            self.assertTrue(message.token == token)
            self.assertEqual(message.data, {"stocksleep_probe": "validate_only"})
            self.assertEqual(message.android.restricted_package_name, "com.stocksleep.app")
            delete.assert_called_once_with(initialize.return_value)
            supervise.assert_not_called()
            self.assert_safe_log(output.getvalue())
            self.assertEqual(db.read_bytes(), original)
            env = {"STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT": str(marker), "STOCKSLEEP_DEVICE_ID": fixture.device_id}
            send.side_effect = RuntimeError(token)
            with self.assertRaises(launcher.LauncherError) as failure:
                launcher.validate_firebase(env, db)
            self.assert_safe_log(str(failure.exception))
            self.assertEqual(delete.call_count, 2)
            send.reset_mock()
            with self.assertRaisesRegex(launcher.LauncherError, "paired device"):
                launcher.validate_firebase(dict(env, STOCKSLEEP_DEVICE_ID="missing"), db)
            marker.write_text(json.dumps(dict(account, token_uri="https://invalid.example/token")))
            with self.assertRaisesRegex(launcher.LauncherError, "Android project"):
                launcher.validate_firebase(env, db)
            send.assert_not_called()
        observe(self._testMethodName, synthetic_firebase=True, dry_run_only=True, paired_database_unchanged=True)

    def test_15_personal_live_launch_and_preflight_use_same_in_memory_settings(self):
        # Exercise CLI selection only. Replace the Windows supervisor before creating a LIVE environment.
        from stocksleep import config
        fixture = Fixture("15-personal")
        db = fixture.directory / "paired.sqlite3"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE devices(device_id TEXT, fcm_token TEXT, token_invalid INTEGER)")
            conn.execute("INSERT INTO devices VALUES(?,?,0)", (fixture.device_id, secrets.token_urlsafe(32)))
            conn.commit()
        marker = fixture.directory / "StockSleep/firebase-service-account.json"
        marker.parent.mkdir()
        marker.write_text("fixture only")
        fixture.config.write_text(fixture.config.read_text() + (
            f"STOCKSLEEP_DATABASE={db}\nSTOCKSLEEP_PROVIDER=kis\nSTOCKSLEEP_MAX_EVENT_AGE_SECONDS=300\n"
            f"STOCKSLEEP_RELAY_PC_TOKEN={secrets.token_urlsafe(36)}\n"
            f"STOCKSLEEP_RELAY_SITES_TOKEN={secrets.token_urlsafe(36)}\n"
            "STOCKSLEEP_RELAY_URL=https://fixture.invalid\n"))
        base = fixture.config.read_bytes()
        key, secret = secrets.token_urlsafe(36), secrets.token_urlsafe(40)
        FIXTURE_TOKENS.extend([key, secret])
        command = ["--config", str(fixture.config), "--personal-live", "--allow-unencrypted-ws",
                   "--max-trade-age-seconds", "5", "--require-existing-db", "--watchdog", "--keep-awake"]
        output = io.StringIO()
        with (patch.dict(os.environ, {"LOCALAPPDATA": str(fixture.directory)}),
              patch.object(config, "WORKSPACE_ROOT", fixture.directory / "other-project"),
              patch.object(kis_credentials, "read_keys", return_value=(key, secret)),
              patch.object(launcher, "firebase_certificate") as check_key,
              patch.object(launcher, "supervise", return_value=0) as supervise,
              redirect_stdout(output)):
            self.assertEqual(launcher.main(command + ["--check-config"]), 0)
            supervise.assert_not_called()
            self.assertIn("mode=live", output.getvalue())
            self.assertIn("trade_age_seconds=5", output.getvalue())
            self.assert_safe_log(output.getvalue())
            self.assertEqual(launcher.main(command), 0)
            supervise.assert_called_once()
            args, _, env, selected = supervise.call_args.args
            self.assertTrue(args.watchdog and args.keep_awake)
            self.assertEqual(selected, db)
            self.assertEqual(check_key.call_count, 2)
            self.assertTrue(check_key.call_args_list[0].args[0] == env)
            self.assertEqual(env["STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT"], str(marker))
            self.assertEqual(env["STOCKSLEEP_LIVE_ENABLED"], "true")
            self.assertEqual(env["STOCKSLEEP_TEST_MODE"], "false")
            self.assertEqual(env["STOCKSLEEP_KIS_ALLOW_UNENCRYPTED_WS"], "true")
            self.assertEqual(env["STOCKSLEEP_MAX_TRADE_AGE_SECONDS"], "5")
            self.assertEqual(env["STOCKSLEEP_MAX_EVENT_AGE_SECONDS"], "300")
            self.assertTrue(env["STOCKSLEEP_KIS_APP_KEY"] == key)
            self.assertTrue(fixture.config.read_bytes() == base)
            for override in ({"allow_unencrypted_ws": False}, {"max_trade_age_seconds": 0},
                             {"validate_firebase": True}, {"data_dir": fixture.data}, {"personal_live": False}):
                with self.subTest(override=override), self.assertRaises(launcher.LauncherError):
                    launcher.prepare(argparse.Namespace(**(vars(args) | override)), launcher.WinAPI())
            fixture.config.write_bytes(base + b"STOCKSLEEP_KIS_ALLOW_UNENCRYPTED_WS=false\n")
            with self.assertRaisesRegex(launcher.LauncherError, "conflicts"):
                launcher.prepare(args, launcher.WinAPI())
        observe(self._testMethodName, synthetic_credentials=True, supervisor_stubbed=True,
                live_options_reached_supervisor=True, preflight_matches=True, startup_blocked_without_opt_in=True)

    def test_16_windows_cmd_forwards_live_and_offline_arguments(self):
        # Run the unmodified .cmd against a disposable Python argv recorder. No credentials or server.
        root = Fixture("16-manual command").directory
        scripts = root / "scripts"
        scripts.mkdir()
        venv.EnvBuilder(with_pip=False).create(root / "server/.venv")
        shutil.copyfile(SCRIPT.with_name("StockSleep-Live.cmd"), scripts / "StockSleep-Live.cmd")
        (scripts / SCRIPT.name).write_text(
            "import json, sys\nprint('RECORDED=' + json.dumps(sys.argv[1:]))\n", encoding="ascii")
        for options, expected_exit in (([], 0), (["--check-config"], 0), (["--bad"], 2),
                                       (["--check-config", "--bad"], 2)):
            with self.subTest(options=options):
                result = subprocess.run(
                    [os.environ["COMSPEC"], "/d", "/c", r"scripts\StockSleep-Live.cmd", *options],
                    cwd=root, env=child_environment(), capture_output=True, stdin=subprocess.DEVNULL,
                    timeout=12, text=True, errors="replace")
                self.assertEqual(result.returncode, expected_exit)
                records = [line.removeprefix("RECORDED=") for line in result.stdout.splitlines()
                           if line.startswith("RECORDED=")]
                if expected_exit:
                    self.assertFalse(records)
                    continue
                self.assertEqual(len(records), 1)
                forwarded = json.loads(records[0])
                self.assertEqual(forwarded[0], "--config")
                self.assertEqual(Path(forwarded[1]).resolve(), root / "server/.env.pc-relay")
                self.assertEqual(forwarded[2:], ["--personal-live", "--allow-unencrypted-ws",
                                 "--max-trade-age-seconds", "5", "--require-existing-db",
                                 "--watchdog", "--keep-awake", *options])
                self.assertEqual("real phone alarms" in result.stdout, not options)
        observe(self._testMethodName, windows_cmd=True, stub_launcher=True,
                checked_argument_forwarding=True, malformed_arguments_rejected=True)


def main():
    global ARTIFACTS
    if os.name != "nt":
        raise SystemExit("This verification requires actual Windows.")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    ARTIFACTS = ROOT / "artifacts" / ("pc-launcher-verification-" + stamp + "-" + secrets.token_hex(4))
    ARTIFACTS.mkdir(parents=True)
    sources = [SCRIPT, SCRIPT.with_name("verify-sites-relay.py"), SCRIPT.with_name("kis_credentials.py"),
               SCRIPT.with_name("StockSleep-KIS.cmd"), SCRIPT.with_name("StockSleep-Live.cmd"),
               Path(__file__).resolve()] + sorted((ROOT / "server" / "stocksleep").glob("*.py"))
    manifest = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources}
    started = datetime.now(timezone.utc).isoformat()
    with (ARTIFACTS / "verification.log").open("w", encoding="utf-8") as output:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(LauncherTests)
        result = unittest.TextTestRunner(stream=output, verbosity=2).run(suite)
    final_manifest = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources}
    receipt = {"started_at": started, "finished_at": datetime.now(timezone.utc).isoformat(),
               "platform": "Windows", "windows_version": str(sys.getwindowsversion()),
               "python_version": sys.version, "tested_source_sha256": manifest,
               "source_unchanged_after_run": manifest == final_manifest,
               "tests_run": result.testsRun, "failures": len(result.failures), "errors": len(result.errors),
               "skipped": len(result.skipped), "successful": result.wasSuccessful(),
               "fixture_modes": {"live_enabled": False, "test_mode": False},
               "external_market_or_fcm_actions": False, "phone_actions": False,
               "observations": OBSERVATIONS}
    (ARTIFACTS / "receipt.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Artifacts: {ARTIFACTS}")
    print(f"Tests: {result.testsRun}; failures: {len(result.failures)}; errors: {len(result.errors)}; skipped: {len(result.skipped)}")
    print("Result: " + ("PASS" if result.wasSuccessful() else "FAIL"))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
