"""Manual Windows supervisor for the existing StockSleep backend.

No scheduled task, service, tunnel, global power change, or configuration file
is created. The selected dotenv file is read only when this script runs.
Ctrl+C stops the owned server tree. --seconds provides a bounded manual run.
--check-config validates offline. --watchdog also recovers a persistently
unresponsive local API. Neither option installs an automatic startup task.
"""
from __future__ import annotations

import argparse
import ctypes as C
from ctypes import wintypes as W
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import http.client
import io
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time


ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
PYTHON = SERVER / ".venv" / "Scripts" / "python.exe"
sys.dont_write_bytecode = True


class LauncherError(Exception):
    """Only explicitly safe messages may be included in this exception."""


def report(event: str, **numbers) -> None:
    # Callers supply fixed event names and process/status numbers, never config.
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    fields = " ".join(f"{key}={value}" for key, value in numbers.items())
    print(f"{stamp} {event}" + (" " + fields if fields else ""), flush=True)


class BasicLimits(C.Structure):
    _fields_ = [("ProcessTime", C.c_int64), ("JobTime", C.c_int64),
                ("Flags", W.DWORD), ("MinWorkingSet", C.c_size_t),
                ("MaxWorkingSet", C.c_size_t), ("ActiveLimit", W.DWORD),
                ("Affinity", C.c_size_t), ("Priority", W.DWORD), ("Scheduling", W.DWORD)]


class IOCounters(C.Structure):
    _fields_ = [(name, C.c_uint64) for name in
                ("ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes", "OtherBytes")]


class ExtendedLimits(C.Structure):
    _fields_ = [("Basic", BasicLimits), ("IO", IOCounters),
                ("ProcessMemory", C.c_size_t), ("JobMemory", C.c_size_t),
                ("PeakProcessMemory", C.c_size_t), ("PeakJobMemory", C.c_size_t)]


class StartupInfo(C.Structure):
    _fields_ = [("cb", W.DWORD), ("reserved", W.LPWSTR), ("desktop", W.LPWSTR),
                ("title", W.LPWSTR), ("x", W.DWORD), ("y", W.DWORD),
                ("cx", W.DWORD), ("cy", W.DWORD), ("chars_x", W.DWORD),
                ("chars_y", W.DWORD), ("fill", W.DWORD), ("flags", W.DWORD),
                ("show", W.WORD), ("reserved_size", W.WORD), ("reserved2", C.c_void_p),
                ("stdin", W.HANDLE), ("stdout", W.HANDLE), ("stderr", W.HANDLE)]


class StartupInfoEx(C.Structure):
    _fields_ = [("startup", StartupInfo), ("attributes", C.c_void_p)]


class ProcessInfo(C.Structure):
    _fields_ = [("process", W.HANDLE), ("thread", W.HANDLE), ("pid", W.DWORD), ("tid", W.DWORD)]


class ProcessBasicInfo(C.Structure):
    _fields_ = [("reserved1", C.c_void_p), ("peb", C.c_void_p),
                ("reserved2", C.c_void_p * 2), ("pid", C.c_size_t), ("parent_pid", C.c_size_t)]


class WinAPI:
    def __init__(self):
        if os.name != "nt":
            raise LauncherError("This launcher requires Windows 10/11.")
        self.k = C.WinDLL("kernel32", use_last_error=True)
        definitions = {
            "CreateJobObjectW": ([C.c_void_p, W.LPCWSTR], W.HANDLE),
            "SetInformationJobObject": ([W.HANDLE, C.c_int, C.c_void_p, W.DWORD], W.BOOL),
            "QueryInformationJobObject": ([W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.c_void_p], W.BOOL),
            "TerminateJobObject": ([W.HANDLE, W.UINT], W.BOOL),
            "CloseHandle": ([W.HANDLE], W.BOOL),
            "InitializeProcThreadAttributeList": ([C.c_void_p, W.DWORD, W.DWORD, C.POINTER(C.c_size_t)], W.BOOL),
            "UpdateProcThreadAttribute": ([C.c_void_p, W.DWORD, C.c_size_t, C.c_void_p,
                                           C.c_size_t, C.c_void_p, C.c_void_p], W.BOOL),
            "DeleteProcThreadAttributeList": ([C.c_void_p], None),
            "CreateProcessW": ([W.LPCWSTR, W.LPWSTR, C.c_void_p, C.c_void_p, W.BOOL, W.DWORD,
                               C.c_void_p, W.LPCWSTR, C.POINTER(StartupInfoEx), C.POINTER(ProcessInfo)], W.BOOL),
            "ResumeThread": ([W.HANDLE], W.DWORD),
            "WaitForSingleObject": ([W.HANDLE, W.DWORD], W.DWORD),
            "GetExitCodeProcess": ([W.HANDLE, C.POINTER(W.DWORD)], W.BOOL),
            "IsProcessInJob": ([W.HANDLE, W.HANDLE, C.POINTER(W.BOOL)], W.BOOL),
            "GetCurrentProcess": ([], W.HANDLE),
            "DuplicateHandle": ([W.HANDLE, W.HANDLE, W.HANDLE, C.POINTER(W.HANDLE),
                                 W.DWORD, W.BOOL, W.DWORD], W.BOOL),
            "OpenProcess": ([W.DWORD, W.BOOL, W.DWORD], W.HANDLE),
            "GetProcessTimes": ([W.HANDLE, C.POINTER(W.FILETIME), C.POINTER(W.FILETIME),
                                 C.POINTER(W.FILETIME), C.POINTER(W.FILETIME)], W.BOOL),
            "SetThreadExecutionState": ([W.DWORD], W.DWORD),
            "GetDriveTypeW": ([W.LPCWSTR], W.UINT),
        }
        for name, (args, result) in definitions.items():
            function = getattr(self.k, name)
            function.argtypes, function.restype = args, result

    def check(self, success, operation):
        if not success:
            raise LauncherError(f"{operation} failed (Windows error {C.get_last_error()}).")

    def duplicate(self, handle):
        result = W.HANDLE()
        current = self.k.GetCurrentProcess()
        self.check(self.k.DuplicateHandle(current, handle, current, C.byref(result), 0, True, 2),
                   "DuplicateHandle")
        return result.value


class WindowsJob:
    """Non-inheritable kill-on-close job; owns handles, never kills by PID."""

    def __init__(self, api):
        self.api, self.process, self.pid = api, None, None
        self.handle = api.k.CreateJobObjectW(None, None)
        api.check(self.handle, "CreateJobObject")
        limits = ExtendedLimits()
        limits.Basic.Flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE; no breakaway flags.
        try:
            api.check(api.k.SetInformationJobObject(self.handle, 9, C.byref(limits), C.sizeof(limits)),
                      "SetInformationJobObject")
        except BaseException:
            api.k.CloseHandle(self.handle)
            self.handle = None
            raise

    def start(self, command, environment, cwd, log):
        import msvcrt

        attributes = None
        copied_handles = []
        info = ProcessInfo()
        with open(os.devnull, "rb") as null_input:
            try:
                stdin = self.api.duplicate(msvcrt.get_osfhandle(null_input.fileno()))
                copied_handles.append(stdin)
                stdout = self.api.duplicate(msvcrt.get_osfhandle(log.fileno()))
                copied_handles.append(stdout)
                size = C.c_size_t()
                self.api.k.InitializeProcThreadAttributeList(None, 2, 0, C.byref(size))
                attributes = C.create_string_buffer(size.value)
                self.api.check(self.api.k.InitializeProcThreadAttributeList(attributes, 2, 0, C.byref(size)),
                               "InitializeProcThreadAttributeList")
                # Creation-time assignment closes the create-before-assign parent-death
                # gap as well as the venv redirector's descendant-before-assign race.
                job_list = (W.HANDLE * 1)(self.handle)
                handle_list = (W.HANDLE * 2)(stdin, stdout)
                for name, value in [(0x0002000D, job_list), (0x00020002, handle_list)]:
                    self.api.check(self.api.k.UpdateProcThreadAttribute(
                        attributes, 0, name, value, C.sizeof(value), None, None),
                        "UpdateProcThreadAttribute")
                startup = StartupInfoEx()
                startup.startup.cb = C.sizeof(startup)
                startup.startup.flags = 0x100  # STARTF_USESTDHANDLES
                startup.startup.stdin = stdin
                startup.startup.stdout = startup.startup.stderr = stdout
                startup.attributes = C.cast(attributes, C.c_void_p)
                command_line = C.create_unicode_buffer(subprocess.list2cmdline([str(x) for x in command]))
                environment_block = C.create_unicode_buffer(
                    "\0".join(f"{key}={value}" for key, value in sorted(environment.items(), key=lambda x: x[0].upper())) + "\0\0")
                flags = 0x00080000 | 0x00000400 | 0x00000004 | 0x08000000
                self.api.check(self.api.k.CreateProcessW(
                    str(command[0]), command_line, None, None, True, flags, environment_block,
                    str(cwd), C.byref(startup), C.byref(info)), "CreateProcess")
                self.process, self.pid = info.process, info.pid
                assigned = W.BOOL()
                self.api.check(self.api.k.IsProcessInJob(self.process, self.handle, C.byref(assigned)),
                               "IsProcessInJob")
                if not assigned.value:
                    raise LauncherError("Server process has no verified Job Object ownership.")
                if self.api.k.ResumeThread(info.thread) == 0xFFFFFFFF:
                    raise LauncherError("ResumeThread failed.")
            except BaseException:
                self.stop()
                raise
            finally:
                if info.thread:
                    self.api.k.CloseHandle(info.thread)
                if attributes is not None:
                    self.api.k.DeleteProcThreadAttributeList(attributes)
                for handle in copied_handles:
                    self.api.k.CloseHandle(handle)

    def poll(self):
        if self.process is None:
            return None
        state = self.api.k.WaitForSingleObject(self.process, 0)
        if state == 258:  # WAIT_TIMEOUT, not a potentially ambiguous exit code.
            return None
        if state != 0:
            raise LauncherError("WaitForSingleObject failed.")
        code = W.DWORD()
        self.api.check(self.api.k.GetExitCodeProcess(self.process, C.byref(code)), "GetExitCodeProcess")
        return code.value

    def members(self):
        slots = 16
        while slots <= 65536:
            class ProcessList(C.Structure):
                _fields_ = [("assigned", W.DWORD), ("count", W.DWORD), ("pids", C.c_size_t * slots)]
            value = ProcessList()
            if self.api.k.QueryInformationJobObject(self.handle, 3, C.byref(value), C.sizeof(value), None):
                return list(value.pids[:value.count])
            if C.get_last_error() != 234:  # ERROR_MORE_DATA
                raise LauncherError("QueryInformationJobObject failed.")
            slots *= 2
        raise LauncherError("Job Object membership exceeds the bounded inspection capacity.")

    def stop(self):
        if self.handle:
            self.api.check(self.api.k.TerminateJobObject(self.handle, 130), "TerminateJobObject")
            deadline = time.monotonic() + 10
            while self.members():
                if time.monotonic() >= deadline:
                    raise LauncherError("Owned server tree has not exited after termination.")
                time.sleep(0.05)

    def close(self):
        try:
            self.stop()
        finally:
            if self.process:
                self.api.k.CloseHandle(self.process)
                self.process = None
            if self.handle:
                self.api.k.CloseHandle(self.handle)
                self.handle = None


class ParentWatch:
    """Watch the original parent handle, including an outer venv redirector."""

    def __init__(self, api):
        self.api, self.handle = api, None
        query = C.WinDLL("ntdll").NtQueryInformationProcess
        query.argtypes = [W.HANDLE, C.c_uint, C.c_void_p, W.ULONG, C.c_void_p]
        query.restype = C.c_long
        basic = ProcessBasicInfo()
        current = api.k.GetCurrentProcess()
        if query(current, 0, C.byref(basic), C.sizeof(basic), None) != 0 or not basic.parent_pid:
            raise LauncherError("Cannot identify the original launcher parent.")
        self.handle = api.k.OpenProcess(0x00100000 | 0x1000, False, basic.parent_pid)
        if not self.handle:
            raise LauncherError("Launcher parent is unavailable.")
        try:
            if self.creation_time(self.handle) > self.creation_time(current):
                raise LauncherError("Original parent exited before its handle could be opened.")
        except BaseException:
            self.close()
            raise

    def creation_time(self, handle):
        values = [W.FILETIME() for _ in range(4)]
        self.api.check(self.api.k.GetProcessTimes(handle, *(C.byref(x) for x in values)), "GetProcessTimes")
        return (values[0].dwHighDateTime << 32) | values[0].dwLowDateTime

    def alive(self):
        result = self.api.k.WaitForSingleObject(self.handle, 0)
        if result not in (0, 258):
            raise LauncherError("Parent handle wait failed.")
        return result == 258

    def close(self):
        if self.handle:
            self.api.k.CloseHandle(self.handle)
            self.handle = None


@contextmanager
def keep_awake(api, enabled):
    previous = None
    if enabled:
        previous = api.k.SetThreadExecutionState(0x80000001)  # CONTINUOUS | SYSTEM_REQUIRED; display may sleep.
        api.check(previous, "SetThreadExecutionState")
        report("keep_awake_enabled")
    try:
        yield
    finally:
        if previous is not None:
            api.check(api.k.SetThreadExecutionState(previous | 0x80000000), "RestoreThreadExecutionState")
            report("keep_awake_restored")


@contextmanager
def single_launcher(database):
    import msvcrt

    handle = database.with_suffix(database.suffix + ".pc-launcher.lock").open("a+b")
    try:
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise LauncherError("Another PC launcher owns this database.") from None
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        handle.close()


def check_existing_database(database):
    """Prevent accidental first-run initialization after moving a paired PC."""
    try:
        with database.open("rb") as source:
            if source.read(16) == b"SQLite format 3\x00":
                return
    except OSError:
        pass
    raise LauncherError("Expected an existing SQLite file. Check STOCKSLEEP_DATABASE before starting this paired server.")


def local_firebase_path() -> Path:
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    if not local.is_absolute() or local.drive.startswith("\\\\"):
        raise LauncherError("Select a local Windows profile for the Firebase key.")
    return local / "StockSleep" / "firebase-service-account.json"


def firebase_certificate(environment):
    """Check the local Android package and sender project offline."""
    from firebase_admin import credentials

    try:
        account = json.loads(Path(environment["STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT"]).read_text("utf-8"))
        android = json.loads((ROOT / "android/app/google-services.json").read_text("utf-8"))
        project = android["project_info"]["project_id"]
        if (account["type"] != "service_account" or account["project_id"] != project
                or account["token_uri"] != "https://oauth2.googleapis.com/token"
                or not account["client_email"].endswith("@" + project + ".iam.gserviceaccount.com")
                or not any(client["client_info"]["android_client_info"]["package_name"] == "com.stocksleep.app"
                           for client in android["client"])):
            raise ValueError
        return credentials.Certificate(account)
    except Exception:
        raise LauncherError("Cannot verify the local service account against the Android project.") from None


def paired_fcm_token(environment, database):
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
            row = conn.execute(
                "SELECT fcm_token FROM devices WHERE device_id=? AND token_invalid=0",
                (environment["STOCKSLEEP_DEVICE_ID"].strip(),),
            ).fetchone()
        if not row or not row[0]:
            raise ValueError
        return row[0]
    except Exception:
        raise LauncherError("A paired device with a current FCM token is required.") from None


def validate_firebase(environment, database):
    """Ask FCM to validate a non-alarm payload. Never start workers or call the live sender."""
    import firebase_admin
    from firebase_admin import messaging

    certificate = firebase_certificate(environment)
    token = paired_fcm_token(environment, database)
    app = None
    try:
        app = firebase_admin.initialize_app(certificate, options={"httpTimeout": 10}, name="stocksleep-validate")
        probe = messaging.Message(token=token, data={"stocksleep_probe": "validate_only"},
                                  android=messaging.AndroidConfig(restricted_package_name="com.stocksleep.app"))
        if not messaging.send(probe, dry_run=True, app=app):
            raise ValueError
    except Exception as error:
        # Credential paths, key details, FCM responses and registration tokens are private.
        raise LauncherError("FCM validation failed: " + type(error).__name__) from None
    finally:
        if app is not None:
            firebase_admin.delete_app(app)
    report("firebase_validated", project_matches=True, dry_run=True, server_started=False)


def prepare(args, api):
    """Read only the chosen config; no implicit .env or inherited StockSleep values."""
    if not PYTHON.is_file():
        raise LauncherError("The existing server/.venv Python executable is missing.")
    try:
        from dotenv import dotenv_values
    except ImportError:
        raise LauncherError("Run this script with the existing server/.venv Python.") from None
    try:
        text = args.config.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise LauncherError("The selected configuration file is missing, unreadable, or not UTF-8.") from None
    values = dotenv_values(stream=io.StringIO(text), interpolate=False)
    if any(not re.fullmatch(r"STOCKSLEEP_[A-Z0-9_]+", key) for key in values):
        raise LauncherError("The configuration contains an unsupported field name; use STOCKSLEEP_* fields.")
    if any(re.search(r"\$\{", value or "") for value in values.values()):
        raise LauncherError("Configuration interpolation is unsupported; provide literal values.")
    for name in ("STOCKSLEEP_LIVE_ENABLED", "STOCKSLEEP_TEST_MODE"):
        if not values.get(name):
            raise LauncherError(f"The selected configuration must explicitly set {name}.")
    configured_database = (values.get("STOCKSLEEP_DATABASE") or "").strip()
    if args.data_dir is not None:
        database = args.data_dir.expanduser().resolve() / "stocksleep.sqlite3"
    elif configured_database:
        database = Path(configured_database).expanduser()
        if not database.is_absolute():
            raise LauncherError("STOCKSLEEP_DATABASE must be absolute for PC hosting; use --data-dir for an explicit override.")
        database = database.resolve()
    else:
        local = os.environ.get("LOCALAPPDATA")
        if not local:
            raise LauncherError("LOCALAPPDATA is unavailable; select an explicit --data-dir.")
        database = Path(local) / "StockSleep" / "data" / "stocksleep.sqlite3"
    if api.k.GetDriveTypeW(database.anchor) not in (2, 3):  # Local removable/fixed disk only.
        raise LauncherError("The selected database must be on a local disk, not a network drive.")
    environment = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith(("STOCKSLEEP_", "UVICORN_")) and key.upper() != "WEB_CONCURRENCY"}
    environment.update({key: value or "" for key, value in values.items()})
    environment["STOCKSLEEP_DATABASE"] = str(database)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    validate_only = getattr(args, "validate_firebase", False)
    personal_live = getattr(args, "personal_live", False)
    age = getattr(args, "max_trade_age_seconds", None)
    allow_ws = getattr(args, "allow_unencrypted_ws", False)
    if personal_live:
        if validate_only or not allow_ws or not age or age < 1:
            raise LauncherError("Personal LIVE requires --allow-unencrypted-ws and a positive --max-trade-age-seconds.")
        if (args.data_dir is not None or not configured_database or not values.get("STOCKSLEEP_RELAY_URL")
                or (values.get("STOCKSLEEP_PROVIDER") or "").strip().lower() != "kis"
                or any(values[name].strip().lower() != "false" for name in (
                    "STOCKSLEEP_LIVE_ENABLED", "STOCKSLEEP_TEST_MODE"))):
            raise LauncherError("Personal LIVE requires a stored-only KIS relay configuration with its paired database.")
        # The base file stays offline. Never silently overrule a conflicting explicit policy.
        if any((values.get(name) or "").strip().lower() not in ("", wanted) for name, wanted in (
                ("STOCKSLEEP_MAX_TRADE_AGE_SECONDS", str(age)), ("STOCKSLEEP_KIS_ALLOW_UNENCRYPTED_WS", "true"))):
            raise LauncherError("The base configuration conflicts with the personal LIVE policy.")
        environment.update(STOCKSLEEP_LIVE_ENABLED="true", STOCKSLEEP_KIS_ALLOW_UNENCRYPTED_WS="true",
                           STOCKSLEEP_MAX_TRADE_AGE_SECONDS=str(age))
    elif age is not None or allow_ws:
        raise LauncherError("KIS transport and age overrides require --personal-live.")
    if getattr(args, "use_firebase", False) or validate_only or personal_live:
        if environment.get("STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT", "").strip():
            raise LauncherError("Choose either the Windows Firebase key or a configured Firebase path.")
        environment["STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT"] = str(local_firebase_path())
    if getattr(args, "use_kis_keys", False) or personal_live:
        if environment.get("STOCKSLEEP_PROVIDER", "").strip().lower() not in {"", "kis"}:
            raise LauncherError("Select STOCKSLEEP_PROVIDER=kis before using the Windows KIS key file.")
        if any(environment.get(name) for name in ("STOCKSLEEP_KIS_APP_KEY", "STOCKSLEEP_KIS_APP_SECRET")):
            raise LauncherError("Choose either the Windows KIS key file or configured KIS fields, not both.")
        from kis_credentials import CredentialError, read_keys
        try:
            key, secret = read_keys()
        except CredentialError:
            raise LauncherError("Cannot open Windows KIS credentials. Run scripts/StockSleep-KIS.cmd as this Windows user.") from None
        environment.update(STOCKSLEEP_PROVIDER="kis", STOCKSLEEP_KIS_APP_KEY=key,
                           STOCKSLEEP_KIS_APP_SECRET=secret)
    # Validate through the actual backend settings, without initializing Firebase,
    # a catalog, a DB, or any live worker. Restore this process's environment.
    original = os.environ.copy()
    try:
        os.environ.clear()
        os.environ.update(environment)
        sys.path.insert(0, str(SERVER))
        from stocksleep.config import Settings
        try:
            settings = Settings.from_env()
            settings.validate()
        except ValueError as error:
            raise LauncherError(str(error)) from None  # Backend messages identify fields, never values.
    finally:
        os.environ.clear()
        os.environ.update(original)
    if getattr(args, "require_existing_db", False) or validate_only or personal_live:
        check_existing_database(database)
    if personal_live:
        firebase_certificate(environment)
        paired_fcm_token(environment, database)
    if getattr(args, "check_config", False):
        # Check only local settings and paths. A valid configuration is not
        # evidence of market access, live monitoring, or phone delivery.
        report("configuration_checked", mode=settings.mode, database_exists=database.is_file(),
               provider=settings.provider, kis_credentials_present=bool(settings.kis_app_key and settings.kis_app_secret),
               relay_configured=bool(settings.relay_url),
               firebase_path_configured=bool(settings.firebase_service_account),
               trade_age_configured=settings.max_trade_age_seconds is not None,
               trade_age_seconds=settings.max_trade_age_seconds, server_started=False,
               event_age_seconds=settings.max_event_age_seconds)
    elif not validate_only:
        if getattr(args, "use_firebase", False) and settings.mode == "stored_only":
            raise LauncherError("Use --validate-firebase to check FCM without enabling TEST or LIVE.")
        database.parent.mkdir(parents=True, exist_ok=True)
    return environment, database


def local_api_responding():
    """Direct loopback only. No proxy, credentials, response logging or redirects."""
    connection = http.client.HTTPConnection("127.0.0.1", 8765, timeout=1.5)
    try:
        connection.request("GET", "/health", headers={"Connection": "close"})
        response = connection.getresponse()
        if response.status != 200:
            return False
        body = json.loads(response.read(256 * 1024 + 1))
        # The exchange being closed, no ticks, a relay outage or a disabled
        # sender must never create a process restart loop.
        return isinstance(body, dict) and body.get("status") == "available"
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return False
    finally:
        connection.close()


class LocalWatchdog:
    """Use monotonic time and repeated observations, including after PC sleep."""
    interval = 5
    timeout = 60
    stable_period = 600

    def __init__(self, now):
        self.next_check = now + self.interval
        self.first_failure = self.healthy_since = None
        self.failures = 0

    def observe(self, now, responsive):
        if now - self.next_check > 2 * self.interval:
            # A gap in supervision (e.g. a suspended laptop) proves neither
            # healthy uptime nor a sustained failure of the owned process.
            self.healthy_since = self.first_failure = None
            self.failures = 0
        self.next_check = now + self.interval
        if responsive:
            self.first_failure, self.failures = None, 0
            if self.healthy_since is None:
                self.healthy_since = now
            return False
        self.healthy_since = None
        if self.first_failure is None:
            self.first_failure = now
        self.failures += 1
        return self.failures >= 3 and now - self.first_failure >= self.timeout

    def stable(self, now):
        return self.healthy_since is not None and now - self.healthy_since >= self.stable_period


def ensure_port_free():
    try:
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(("127.0.0.1", 8765))
    except OSError:
        raise LauncherError("Local port 8765 is already in use; no existing process was touched.") from None


def supervise(args, api, environment, database):
    stop = threading.Event()
    for name in ("SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: stop.set())
    parent = ParentWatch(api)
    deadline = time.monotonic() + args.seconds if args.seconds else None
    command = [str(PYTHON), "-B", "-m", "uvicorn", "stocksleep.app:create_app", "--factory",
               "--host", "127.0.0.1", "--port", "8765", "--workers", "1",
               "--no-access-log", "--log-level", "info"]
    report("launcher_started", pid=os.getpid())
    try:
        with single_launcher(database), keep_awake(api, args.keep_awake):
            # Signal only after Windows accepted the launcher's own continuous
            # system request. The owning thread lives until the child job ends.
            environment = dict(environment)
            environment["STOCKSLEEP_LAUNCHER_AWAKE"] = "1" if args.keep_awake else "0"
            restarts = 0
            while not stop.is_set() and parent.alive():
                if args.require_existing_db or getattr(args, "personal_live", False):
                    check_existing_database(database)
                ensure_port_free()
                with (database.parent / "server.log").open("ab", buffering=0) as log:
                    job = WindowsJob(api)
                    try:
                        job.start(command, environment, SERVER, log)
                        report("server_process_started", pid=job.pid, attempt=restarts)
                        watchdog = LocalWatchdog(time.monotonic()) if args.watchdog else None
                        stalled = False
                        while job.poll() is None and parent.alive() and not stop.is_set():
                            now = time.monotonic()
                            if deadline is not None and now >= deadline:
                                stop.set()
                                break
                            if watchdog and now >= watchdog.next_check:
                                responsive = local_api_responding()
                                now = time.monotonic()
                                if watchdog.observe(now, responsive):
                                    stalled = True
                                    report("local_api_unresponsive", failures=watchdog.failures)
                                    break
                                if restarts and watchdog.stable(now):
                                    restarts = 0
                                    report("restart_budget_restored")
                            stop.wait(0.1)
                        code = job.poll()
                    finally:
                        job.close()
                    report("server_tree_stopped")
                if stop.is_set() or not parent.alive():
                    return 0
                if not stalled:
                    report("server_process_exited", exit_code=code)
                if code == 0 and not stalled:
                    return 0
                if restarts >= args.max_restarts:
                    raise LauncherError("Server restart budget exhausted; inspect its local server.log.")
                delay = min(60, args.restart_delay * 2 ** min(restarts, 6))
                restarts += 1
                report("restart_wait", seconds=delay, restart=restarts)
                wait_until = time.monotonic() + delay
                while time.monotonic() < wait_until and not stop.is_set() and parent.alive():
                    if deadline is not None and time.monotonic() >= deadline:
                        stop.set()
                        break
                    stop.wait(0.1)
            return 0
    finally:
        parent.close()
        report("launcher_stopped")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="Explicit UTF-8 dotenv file; its values are never printed.")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--check-config", action="store_true", help="Validate offline and exit without starting services or creating a database.")
    checks.add_argument("--validate-firebase", action="store_true", help="Ask FCM to validate the local key and paired token with dry_run=True. No phone delivery or server startup.")
    parser.add_argument("--use-firebase", action="store_true", help="Select the StockSleep service account under LOCALAPPDATA for TEST, LIVE or offline --check-config.")
    parser.add_argument("--personal-live", action="store_true", help="Run the paired KIS relay with both local credentials, real monitoring and real FCM. Leaves the base file unchanged.")
    parser.add_argument("--allow-unencrypted-ws", action="store_true", help="Accept exposure of the KIS approval key and symbols and possible price tampering for this personal LIVE process.")
    parser.add_argument("--max-trade-age-seconds", type=int, help="Positive maximum age of an incoming KIS trade for personal LIVE.")
    parser.add_argument("--use-kis-keys", action="store_true", help="Select KIS and read the current user's Windows-protected key pair. Does not enable LIVE.")
    parser.add_argument("--require-existing-db", action="store_true", help="Require an existing SQLite header before starting a paired installation.")
    parser.add_argument("--watchdog", action="store_true", help="Restart after >=60s of local API failures. Restore restart budget after 10 minutes of healthy probes.")
    parser.add_argument("--data-dir", type=Path, help="Explicit DB-directory override; otherwise absolute config DB or LOCALAPPDATA/StockSleep/data.")
    parser.add_argument("--keep-awake", action="store_true", help="Prevent idle system sleep only while running; does not prevent manual sleep/power-off.")
    parser.add_argument("--max-restarts", type=int, default=3, help="Maximum failed-server restarts; default 3.")
    parser.add_argument("--restart-delay", type=float, default=5, help="Initial delay >=1s, exponential up to60s; default5s.")
    parser.add_argument("--seconds", type=float, help="Optional positive duration for a bounded manual run.")
    args = parser.parse_args(argv)
    if (args.max_restarts < 0 or not math.isfinite(args.restart_delay) or args.restart_delay < 1
            or (args.seconds is not None and (not math.isfinite(args.seconds) or args.seconds <= 0))):
        parser.error("restart count must be >=0, restart delay >=1s, and duration >0")
    try:
        api = WinAPI()
        environment, database = prepare(args, api)
        if args.check_config:
            return 0
        if args.validate_firebase:
            validate_firebase(environment, database)
            return 0
        return supervise(args, api, environment, database)
    except LauncherError as error:
        print("StockSleep launcher: " + str(error), file=sys.stderr, flush=True)
        return 2
    except Exception as error:
        # OS/library exception bodies can include private config paths or values.
        print("StockSleep launcher failed: " + type(error).__name__, file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
