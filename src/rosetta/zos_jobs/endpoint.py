"""`POST /jobs` of a connector: the one way to the job library (ADR-0027, docs/agent.md#zos-jobs).

A connector serves it only where the deployment gives it a jobs block (`MCP_JOBS`); without one `rosetta.mcp` never loads this
package. It is no tool of the bridge: `tools/list` does not name it and `/mcp` does not reach it, so nothing that may read can
order a job. It stands behind the same bearer token, in the one process that has the user's password, and shares that process's
count of refused logons and its limit of sessions. Who may order is the agent's to check.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable, Mapping
from typing import Any, cast

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from rosetta.mcp.bridge import FTPConfig, LogonBreaker, SessionCap
from rosetta.zos_jobs.jobstatement import JobStatement
from rosetta.zos_jobs.reports import JobReport, Kind, Part
from rosetta.zos_jobs.service import JobService
from rosetta.zos_jobs.session import log
from rosetta.zos_jobs.system import JobSystem, ServiceUser
from rosetta.zos_jobs.texts import (
    next_page,
    shown,
    told,
    told_delete,
    told_jobs,
    told_part,
    told_test,
)

PATH = "/jobs"
WITHIN_S_MAX = 120.0
# Results go by their age also where nobody orders another job.
CLEAN_EVERY_S = 6 * 3600.0
PARTS: dict[str, Part] = {"listing": "LIST", "messages": "MSGS", "source": "DSM", "log": "LOG"}


def job_system(text: str, config: FTPConfig, breaker: LogonBreaker, sessions: SessionCap | None) -> JobSystem:
    """The system of a jobs block, reached as the reads reach it. `ValueError` for a block that cannot be used."""
    try:
        held = json.loads(text)
        return JobSystem(
            name=held["system"], host=config.host, port=config.port, transport=config.transport_mode,
            plain_ftp_accepted=config.plain_ftp_accepted, ca_file=config.ca_file, timeout_s=config.timeout_s,
            user=ServiceUser(config.user.upper(), config.password, breaker), sessions=sessions,
            prefix=held["prefix"], volume=held["volume"], job_prefix=held["job_prefix"],
            job_statement=JobStatement.parse(held["job_card"]), results=held["results"], code_page=held["code_page"],
            macro_libraries=tuple(held["macro_libraries"]), step_libraries=tuple(held["step_libraries"]),
            volume_hints=held["volume_hints"], max_kept=held["max_kept"])
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("MCP_JOBS is not the jobs block that the deployment renders") from exc


def _reported(report: JobReport) -> dict[str, Any]:
    return {"text": " ".join(filter(None, (told(report), next_page(report)))), "lines": shown(report), "id": report.job_id,
            "submitted": report.submitted}


def answer(service: JobService, asked: Mapping[str, Any]) -> dict[str, Any]:
    """One call as `text`, the fixed sentences, and `lines`, what the system holds. `KeyError`, `TypeError` or `ValueError` for a
    request that is none, before anything is sent."""
    within_s = min(WITHIN_S_MAX, max(1.0, float(asked.get("within_s", 30))))

    def named(key: str) -> str:
        value = asked[key]
        if not isinstance(value, str):
            raise TypeError(key)
        return value

    def kind() -> Kind:
        if asked["kind"] not in ("assemble", "disassemble"):
            raise ValueError("kind")
        return cast(Kind, asked["kind"])

    match asked["action"]:
        case "assemble":
            libraries = asked.get("macro_libraries")
            if libraries is not None and not (isinstance(libraries, list) and all(isinstance(one, str) for one in libraries)):
                raise ValueError("macro_libraries")
            return _reported(service.assemble(named("source"), within_s=within_s, macro_libraries=libraries))
        case "disassemble":
            section = named("section") if asked.get("section") else None
            return _reported(service.disassemble(named("library"), named("module"), section, within_s=within_s))
        case "result":
            return _reported(service.result(named("id"), within_s=within_s))
        case "part":
            part, page = PARTS[named("part")], int(asked.get("page", 1))
            found = service.part(named("id"), part, page, within_s=within_s)
            text = told_part(found, service.name, named("id").strip().upper(), part, page)
            return {"text": text, "lines": list(found.lines), "id": named("id")}
        case "jobs":
            first, *rows = told_jobs(service.jobs(within_s=within_s))
            return {"text": first, "lines": rows, "id": None}
        case "delete":
            return {"text": told_delete(service.delete(named("id"), within_s=within_s)), "lines": [], "id": named("id")}
        case "jcl":
            return {"text": f"The job as {service.name} would get it now, with an example id. Nothing was sent.",
                    "lines": service.jcl(kind()), "id": None}
        case "self-test":
            test = service.self_test(within_s=within_s)
            return {"text": "\n".join(told_test(test)), "lines": [], "id": test.job_id, "ok": test.failed is None}
    raise ValueError("action")


def _clean_by_age(service: JobService, wait: Callable[[float], object]) -> None:
    while True:
        wait(CLEAN_EVERY_S)
        gone = service.clean(within_s=60)
        log(f"system={service.name} cleaning deleted={gone}")


def mount(app: FastAPI, config: FTPConfig, breaker: LogonBreaker, sessions: SessionCap | None, text: str) -> None:
    service = JobService(job_system(text, config, breaker, sessions))
    threading.Thread(target=_clean_by_age, args=(service, threading.Event().wait), daemon=True).start()

    @app.post(PATH)
    async def jobs(request: Request) -> JSONResponse:
        try:
            asked = await request.json()
            if asked["system"] != service.name:
                return JSONResponse({"code": "wrong_system", "message": "this connector runs no jobs on that system"}, status_code=409)
            # A caller that goes away stops nothing: a job that is being sent is sent once and has its id on the system.
            return JSONResponse(await asyncio.to_thread(answer, service, asked))
        except (KeyError, TypeError, ValueError):
            return JSONResponse({"code": "invalid_request", "message": "the request is no order for a job"}, status_code=400)
