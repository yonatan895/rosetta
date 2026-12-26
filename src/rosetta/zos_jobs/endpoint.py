"""`POST /jobs` of a connector: the one way to the job library (ADR-0027, docs/agent.md#zos-jobs).

A connector serves it only where the deployment gives it a jobs block (`MCP_JOBS`); without one `rosetta.mcp` never loads this
package. It is no tool of the bridge: `tools/list` does not name it and `/mcp` does not reach it, so nothing that may read can
order a job. It stands behind the same bearer token, in the one process that has the user's password, and shares that process's
count of refused logons and its limit of sessions. Who may order is the agent's to check.
"""

from __future__ import annotations

import asyncio
import functools
import json
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, cast

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from rosetta.mcp.backend import ZOSMF
from rosetta.mcp.bridge import FTPConfig, LogonBreaker, SessionCap
from rosetta.mcp.zosmf_backend import ZosmfService
from rosetta.zos_jobs.connection import JobConnection, log
from rosetta.zos_jobs.jobstatement import JobStatement
from rosetta.zos_jobs.reports import JobReport, Kind, Part
from rosetta.zos_jobs.service import JobService
from rosetta.zos_jobs.session import JobSession
from rosetta.zos_jobs.system import DumpSettings, JobSystem, ServiceUser
from rosetta.zos_jobs.texts import (
    next_page,
    rows_of,
    shown,
    told,
    told_delete,
    told_jobs,
    told_part,
    told_test,
)
from rosetta.zos_jobs.zosmf_session import ZosmfJobSession

if TYPE_CHECKING:
    from rosetta.coding_loop.service import Programs

PATH = "/jobs"
WITHIN_S_MAX = 120.0
# Results go by their age also where nobody orders another job. The first time is soon: a connector can be started again more often than every
# six hours, and only this cleaning takes old output from the spool. It is not at once, so that one that fails again and again sends no password.
CLEAN_FIRST_S, CLEAN_EVERY_S = 600.0, 6 * 3600.0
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
            volume_hints=held["volume_hints"], max_kept=held["max_kept"],
            dumps=DumpSettings(tuple(held["dumps"]["miglib"]), tuple(held["dumps"]["parmlib"])) if "dumps" in held else None)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("MCP_JOBS is not the jobs block that the deployment renders") from exc


def _reported(report: JobReport) -> dict[str, Any]:
    return {"text": " ".join(filter(None, (told(report), next_page(report)))), "lines": shown(report), "id": report.job_id,
            "submitted": report.submitted}


def order(service: JobService, asked: Mapping[str, Any], programs: Programs | None = None) -> Callable[[], dict[str, Any]]:
    """What a request asks for, ready to run: `text`, the fixed sentences, and `lines`, what the system holds. `KeyError`, `TypeError`
    or `ValueError` for a request that is none, here and never while it runs: the agent takes a refused request as one that sent nothing."""
    if programs is not None and str(asked["action"]).startswith("program-"):
        return programs.order(asked)
    within_s = min(WITHIN_S_MAX, max(1.0, float(asked.get("within_s", 30))))

    def named(key: str) -> str:
        value = asked[key]
        if not isinstance(value, str):
            raise TypeError(key)
        return value

    def kind() -> Kind:
        if asked["kind"] not in ("assemble", "disassemble", *(["dump"] if service.reads_dumps else [])):
            raise ValueError("kind")
        return cast(Kind, asked["kind"])

    match asked["action"]:
        case "assemble":
            libraries = asked.get("macro_libraries")
            if libraries is not None and not (isinstance(libraries, list) and all(isinstance(one, str) for one in libraries)):
                raise ValueError("macro_libraries")
            source = named("source")
            return lambda: _reported(service.assemble(source, within_s=within_s, macro_libraries=libraries))
        case "disassemble":
            library, module, section = named("library"), named("module"), named("section") if asked.get("section") else None
            return lambda: _reported(service.disassemble(library, module, section, within_s=within_s))
        case "dump" if service.reads_dumps:
            name, section, address, asid = named("dump"), *(named(key) if asked.get(key) else None for key in ("section", "address", "asid"))
            length = int(asked["length"]) if asked.get("length") is not None else None
            return lambda: _reported(service.dump(name, section, address=address, asid=asid, length=length, within_s=within_s))
        case "result":
            job_id = named("id")
            return lambda: _reported(service.result(job_id, within_s=within_s))
        case "part":
            job_id, part, page = named("id"), PARTS[named("part")], int(asked.get("page", 1))

            def read() -> dict[str, Any]:
                found = service.part(job_id, part, page, within_s=within_s)
                return {"text": told_part(found, service.name, job_id.strip().upper(), part, page), "lines": list(found.lines), "id": job_id}
            return read
        case "jobs":
            def listed() -> dict[str, Any]:
                first, *lines = told_jobs(jobs := service.jobs(within_s=within_s))
                return {"text": first, "lines": lines, "id": None, "rows": rows_of(jobs)}
            return listed
        case "delete":
            job_id = named("id")
            return lambda: {"text": told_delete(service.delete(job_id, within_s=within_s)), "lines": [], "id": job_id}
        case "jcl":
            made = programs.jcl if programs is not None and asked["kind"] == "program" else functools.partial(service.jcl, kind())
            return lambda: {"text": f"The job as {service.name} would get it now, with an example id. Nothing was sent.",
                            "lines": made(), "id": None}
        case "self-test":
            def tested() -> dict[str, Any]:
                until = time.monotonic() + within_s
                with ThreadPoolExecutor(1) as beside:  # a model can think for a while
                    checked = beside.submit(programs.check, within_s) if programs is not None else None
                    test = service.self_test(within_s=within_s)
                    more: list[str] = []
                    good = test.failed is None
                    if programs is not None:  # its runs come after the job, because a second session may not be free
                        more, ran = programs.try_runs(until - time.monotonic() if good else 0)
                        good = good and ran
                if checked is not None:
                    lines, fine = checked.result()
                    more, good = lines + more, good and fine
                return {"text": "\n".join(told_test(test) + more), "lines": [], "id": test.job_id, "ok": good}
            return tested
    raise ValueError("action")


def _clean_by_age(service: JobService, wait: Callable[[float], object]) -> None:
    wait(CLEAN_FIRST_S)
    while True:
        gone = service.clean(within_s=60)
        log(f"system={service.name} cleaning deleted={gone}")
        wait(CLEAN_EVERY_S)


def _connect(config: FTPConfig, zosmf: ZosmfService | None) -> Callable[[JobSystem], JobConnection]:
    """The jobs go the way the reads go, and over z/OSMF with what the reads keep: one token, one count of refused logons."""
    if config.backend != ZOSMF:
        return JobSession.open
    if zosmf is None:
        raise ValueError("jobs over z/OSMF need the connection of the reads")
    return functools.partial(ZosmfJobSession, service=zosmf)


def _programs(system: JobSystem, held: Mapping[str, Any] | None, connect: Callable[[JobSystem], JobConnection]) -> Programs | None:
    """The programs that a model writes for this system, where its jobs block has them; else their package is not loaded."""
    if held is None:
        return None
    from rosetta.coding_loop.service import programs_of
    try:
        programs = programs_of(system, held, connect)
    except (KeyError, TypeError) as exc:
        raise ValueError("MCP_JOBS holds no programs block that the deployment renders") from exc
    programs.start()
    return programs


def mount(app: FastAPI, config: FTPConfig, breaker: LogonBreaker, sessions: SessionCap | None, text: str,
          zosmf: ZosmfService | None = None) -> None:
    system, connect = job_system(text, config, breaker, sessions), _connect(config, zosmf)
    service, programs = JobService(system, connect), _programs(system, json.loads(text).get("programs"), connect)
    threading.Thread(target=_clean_by_age, args=(service, threading.Event().wait), daemon=True).start()
    if programs is not None:
        from rosetta.coding_loop import run_service
        run_service.mount(app, run_service.RunService(programs.runs, programs.offers))

    @app.post(PATH)
    async def jobs(request: Request) -> JSONResponse:
        try:
            asked = await request.json()
            if asked["system"] != service.name:
                return JSONResponse({"code": "wrong_system", "message": "this connector runs no jobs on that system"}, status_code=409)
            ordered = order(service, asked, programs)
        except (KeyError, TypeError, ValueError):
            return JSONResponse({"code": "invalid_request", "message": "the request is no order for a job"}, status_code=400)
        # A caller that goes away stops nothing: a job that is being sent is sent once and has its id on the system.
        return JSONResponse(await asyncio.to_thread(ordered))
