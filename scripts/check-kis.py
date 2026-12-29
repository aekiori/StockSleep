"""Check the saved Windows KIS credentials with one HTTPS request.

This command requests and discards a real WebSocket approval key. It has no
subscription mode, does not read the relay settings and never starts a server.
Use run-pc-server.py --check-config for a fully offline check.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys

import httpx

SCRIPTS = Path(__file__).resolve().parent
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS.parent / "server")]

from kis_credentials import CredentialError, read_keys
from stocksleep.kis import request_approval
from stocksleep.provider import ProviderError


async def check() -> str:
    key, secret = read_keys()
    async with httpx.AsyncClient(timeout=10.0, trust_env=False, follow_redirects=False) as client:
        # No approval key in the return value, output, environment or on disk.
        await request_approval(client, key, secret)
    return "approval_received"


def main(argv: list[str]) -> int:
    if argv != ["--https-only"]:
        print("Usage: check-kis.py --https-only  (requests a real KIS approval key over HTTPS)")
        return 2
    try:
        outcome = asyncio.run(check())
    except CredentialError:
        outcome = "saved_credentials_unavailable"
    except ProviderError as error:
        # Only emit known codes, even if a future adapter includes response text.
        code = str(error)
        outcome = code if re.fullmatch(
            r"kis_(approval_http_[1-5][0-9]{2}|invalid_approval|approval_unavailable)", code
        ) else "provider_error"
    except Exception:
        outcome = "check_failed"
    print(json.dumps({
        "at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "check": "kis_https_approval_only",
        "outcome": outcome,
    }))
    return 0 if outcome == "approval_received" else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
