"""Bounded hosting feasibility trial, never a live market/FCM alarm service.

Runs the actual backend with an empty isolated database, live/test ingress off,
and no Firebase or market credentials. A public trial uses a pinned Cloudflare
Quick Tunnel and ends automatically. It does not establish overnight hosting.
No download, installation, account change, or phone action is performed here.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
CLOUDFLARED_SHA256 = "ea2c9bb2d5017a796b64bf36e605d727accf76a5500014bb12952ce11ae1f932"
PUBLIC_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com\b")


def utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def child_options() -> dict:
    if sys.platform == "linux":
        parent_pid = os.getpid()

        def on_parent_death() -> None:
            # Children must also terminate if their supervising Python exits.
            if ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0) != 0:
                os._exit(125)
            if os.getppid() != parent_pid:
                os._exit(125)

        return {"start_new_session": True, "preexec_fn": on_parent_death}
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def stop(process: subprocess.Popen | None) -> dict:
    if process is None:
        return {"started": False, "stopped": True}
    if process.poll() is None:
        if os.name == "nt":
            # The Windows venv launcher can spawn a second Python process.
            # Stop only this owned tree before terminating its launcher.
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    return {"started": True, "pid": process.pid, "stopped": process.poll() is not None,
            "exit_code": process.returncode}


def http(base: str, path: str, token: str | None = None) -> tuple[int, object]:
    request = Request(base + path)
    if token:
        request.add_header("Authorization", "Bearer " + token)
    # Loopback self-checks never send the trial bearer token to an HTTP proxy.
    opener = build_opener(ProxyHandler({})) if base.startswith("http://127.0.0.1:") else build_opener()
    try:
        with opener.open(request, timeout=3) as response:
            body = response.read(128 * 1024)
            return response.status, json.loads(body)
    except HTTPError as error:
        return error.code, None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="Fresh evidence directory; never overwrites")
    parser.add_argument("--seconds", type=int, default=600, help="5..600 seconds including startup")
    parser.add_argument("--local-only", action="store_true", help="No tunnel or external requests")
    parser.add_argument("--cloudflared", type=Path)
    args = parser.parse_args()
    if not 5 <= args.seconds <= 600:
        parser.error("--seconds must be between 5 and 600")
    if not args.local_only and sys.platform != "linux":
        parser.error("Public trial is qualified only for Linux")
    if not args.local_only:
        if not args.cloudflared or not args.cloudflared.is_file():
            parser.error("Supply the previously approved cloudflared 2026.9.2 Linux amd64 binary")
        if hashlib.sha256(args.cloudflared.read_bytes()).hexdigest() != CLOUDFLARED_SHA256:
            parser.error("cloudflared does not match the official pinned release")
        for name in ("config.yml", "config.yaml"):
            if (Path.home() / ".cloudflared" / name).exists():
                parser.error("Existing Cloudflare configuration found; leave it unchanged")

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    token = secrets.token_urlsafe(48)
    child_env = {key: value for key, value in os.environ.items()
                 if not key.upper().startswith(("STOCKSLEEP_", "TUNNEL_", "CLOUDFLARE_", "CF_", "GOOGLE_", "FIREBASE_"))}
    child_env.update({
        "STOCKSLEEP_DEVICE_ID": "isolated-hosting-trial",
        "STOCKSLEEP_DEVICE_TOKEN": token,
        "STOCKSLEEP_DATABASE": str(output / "empty-trial.sqlite3"),
        "STOCKSLEEP_LIVE_ENABLED": "false", "STOCKSLEEP_TEST_MODE": "false",
        "PYTHONUNBUFFERED": "1",
    })
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    local_url = f"http://127.0.0.1:{port}"
    started = time.monotonic()
    deadline = started + args.seconds
    result = {"started_at_utc": utc(), "scope": "hosting feasibility only",
              "live_enabled": False, "test_ingress_enabled": False,
              "credentials_supplied": False, "phone_effects": False,
              "duration_limit_seconds": args.seconds, "local_only": args.local_only,
              "public_url": None, "local_checks_passed": False, "public_health_verified": False}
    server = tunnel = None
    logs = []
    exit_code = 1
    try:
        log = (output / "server.log").open("wb")
        logs.append(log)
        server = subprocess.Popen([
            sys.executable, "-m", "uvicorn", "stocksleep.app:create_app", "--factory",
            "--host", "127.0.0.1", "--port", str(port), "--workers", "1", "--no-access-log",
        ], cwd=ROOT / "server", env=child_env, stdout=log, stderr=subprocess.STDOUT, **child_options())
        while time.monotonic() < min(deadline, started + 30):
            if server.poll() is not None:
                raise RuntimeError("Server exited during startup; see server.log")
            try:
                status, health = http(local_url, "/health")
                if status == 200:
                    break
            except (URLError, TimeoutError, OSError):
                pass
            time.sleep(0.2)
        else:
            raise RuntimeError("Server startup deadline reached")
        result["local_health"] = health
        assert health["mode"] == "stored_only" and health["monitoring"] is False
        assert health["delivery"]["sender"] == "unconfigured" and health["delivery"]["configured"] is False
        unauthorized, _ = http(local_url, "/v1/rules")
        authorized, rules = http(local_url, "/v1/rules", token)
        assert unauthorized == 401 and authorized == 200 and rules == []
        result.update(local_checks_passed=True, local_health=health,
                      unauthenticated_rules_status=unauthorized, authenticated_rules_status=authorized)
        if not args.local_only:
            tunnel_log = output / "tunnel.log"
            log = tunnel_log.open("wb")
            logs.append(log)
            tunnel = subprocess.Popen([
                str(args.cloudflared.resolve()), "tunnel", "--no-autoupdate",
                "--url", local_url, "--protocol", "http2",
                "--origincert", str(output / "no-account-certificate.pem"),
            ], env={key: value for key, value in child_env.items() if not key.startswith("STOCKSLEEP_")},
                stdout=log, stderr=subprocess.STDOUT, **child_options())
            while time.monotonic() < min(deadline, started + 90):
                if server.poll() is not None or tunnel.poll() is not None:
                    raise RuntimeError("Server or tunnel exited; see retained logs")
                match = PUBLIC_URL.search(tunnel_log.read_text(encoding="utf-8", errors="replace"))
                if match:
                    result["public_url"] = match.group(0)
                    break
                time.sleep(0.5)
            else:
                raise RuntimeError("Quick Tunnel address deadline reached")
        write_json(output / "running.json", result)
        print(json.dumps({"state": "running", "public_url": result["public_url"],
                          "duration_limit_seconds": args.seconds}), flush=True)
        next_check = 0.0
        while time.monotonic() < deadline:
            if server.poll() is not None or (tunnel and tunnel.poll() is not None):
                raise RuntimeError("A supervised process exited before the trial deadline")
            if result["public_url"] and time.monotonic() >= next_check:
                next_check = time.monotonic() + 10
                try:
                    status, public_health = http(result["public_url"], "/health")
                    denied, _ = http(result["public_url"], "/v1/rules")
                    allowed, public_rules = http(result["public_url"], "/v1/rules", token)
                    if (status == 200 and public_health.get("mode") == "stored_only"
                            and public_health.get("monitoring") is False
                            and denied == 401 and allowed == 200 and public_rules == []):
                        result["public_health_verified"] = True
                        result["last_public_health_at_utc"] = utc()
                        write_json(output / "running.json", result)
                except (URLError, TimeoutError, OSError, ValueError):
                    pass
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
        result["completed_bounded_wait"] = True
        exit_code = 0 if args.local_only or result["public_health_verified"] else 1
    except (Exception, KeyboardInterrupt) as error:
        result["error"] = {"type": type(error).__name__, "message": str(error)}
    finally:
        # Only these exact owned child processes are stopped; no name-based kill.
        for name, process in (("tunnel", tunnel), ("server", server)):
            try:
                result[name + "_cleanup"] = stop(process)
            except Exception as error:
                result[name + "_cleanup"] = {"stopped": False, "error_type": type(error).__name__}
                exit_code = 1
        for log in logs:
            log.close()
        # Process termination can return before a Windows venv child releases
        # its listener. Verify the port, allowing bounded shutdown completion.
        close_deadline = time.monotonic() + 5
        while True:
            with socket.socket() as probe:
                probe.settimeout(0.2)
                result["local_port_closed"] = probe.connect_ex(("127.0.0.1", port)) != 0
            if result["local_port_closed"] or time.monotonic() >= close_deadline:
                break
            time.sleep(0.05)
        if not result["local_port_closed"]:
            exit_code = 1
        result.update(ended_at_utc=utc(), elapsed_seconds=time.monotonic() - started, exit_code=exit_code)
        write_json(output / "result.json", result)
        print(json.dumps(result), flush=True)
    return exit_code


def terminate_trial(*_args) -> None:
    raise KeyboardInterrupt()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate_trial)
    raise SystemExit(main())
