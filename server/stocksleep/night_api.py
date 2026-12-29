"""Private device operations transported by the paired device's existing PUT route."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import Field, StrictBool, StrictInt, ValidationError, field_validator

from .models import ID_PATTERN, RequestModel, RuleWrite
from .night_archive import ArchiveError
from .night_history import local_day
from .night_report import context, report
from .store import NotFound


Identifier = Annotated[str, Field(pattern=ID_PATTERN.pattern)]


class Status(RequestModel):
    op: Literal["status"]


class SessionChange(RequestModel):
    op: Literal["start", "stop"]
    session_id: Identifier


class WatchChange(RequestModel):
    op: Literal["watchdog"]
    session_id: Identifier
    watch_id: Identifier
    enabled: StrictBool


class Report(RequestModel):
    op: Literal["report"]
    session_id: Identifier | None = None


class Context(RequestModel):
    op: Literal["context", "filings"]
    event_id: Identifier


class Simulate(RequestModel):
    op: Literal["simulate"]
    rule: dict
    days: StrictInt = Field(default=20, ge=1, le=20)


class Result(RequestModel):
    op: Literal["result"]
    job_id: Identifier


class RuleBatch(RequestModel):
    """Bound both the request and the reply on the existing paired-device route."""
    op: Literal["rule_batch"]
    rule_ids: list[Identifier] = Field(min_length=1, max_length=32)

    @field_validator("rule_ids")
    @classmethod
    def unique_ids(cls, ids: list[str]) -> list[str]:
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate rule id")
        return ids


class NightRequest(RequestModel):
    night: Annotated[Status | SessionChange | WatchChange | Report | Context | Simulate | Result | RuleBatch,
                     Field(discriminator="op")]


def handle_request(service, request: NightRequest):
    """Translate transport errors here so the feed lifecycle does not depend on HTTP."""
    cmd = request.night
    try:
        if isinstance(cmd, WatchChange):
            return service.watchdog.configure(cmd)
        if isinstance(cmd, RuleBatch):
            rows = service.runtime.rule_statuses(cmd.rule_ids)
            found = {row["rule_id"] for row in rows}
            return {"rules": rows, "missing": [key for key in cmd.rule_ids if key not in found]}
        if cmd.op == "filings":
            event = service.runtime.store.event(cmd.event_id)
            if (not service.runtime.settings.live_enabled or event["is_test"]
                    or event.get("options", {}).get("action") is not None):
                raise HTTPException(409, "Available only for live ring events")
            status, items = service.filings.lookup(event["symbol"], local_day(service.history.clock()))
            return {"event_id": cmd.event_id, "symbol": event["symbol"], "status": status, "items": items}
        if isinstance(cmd, Simulate):
            # A saved rule id/version is never a replay write authority.
            rule = RuleWrite.model_validate({**cmd.rule, "version": 1, "enabled": True, "deleted": False,
                                            "activation_id": "simulation"})
            for k in ("start_at", "end_at"):
                if (rule.options or {}).get(k, 0) > 253_402_214_400_000:
                    raise HTTPException(422, "Unsupported simulation date")
            return service.jobs.fetch(service.jobs.submit(rule, cmd.days))
        if isinstance(cmd, Result):
            return service.jobs.fetch(cmd.job_id)
        if isinstance(cmd, SessionChange):
            if cmd.op == "start":
                if not service.feed and not service.runtime.settings.test_mode:
                    raise HTTPException(409, "Night monitoring requires the live KIS server")
                service.history.begin(cmd.session_id)
            else:
                service.history.stop(cmd.session_id)
            if service.feed:
                service.feed.wake.set()
        with service.history.reader() as conn:
            if isinstance(cmd, Context):
                return context(service.history, conn, cmd.event_id)
            status = service._status(conn, getattr(cmd, "session_id", None))
            return report(service.history, conn, status) if isinstance(cmd, Report) else status
    except ArchiveError:
        raise HTTPException(503, "Historical data could not be verified") from None
    except (NotFound, KeyError):
        raise HTTPException(404, "No matching record") from None
    except ValidationError:
        raise HTTPException(422, "Invalid simulation condition") from None
    except ValueError:
        raise HTTPException(409, "Check active rules, dates and session state") from None
