"""MCP framing for the FTP bridge: JSON-RPC dispatch, tool schemas, transports.

Unknown methods are -32601, bad tool input -32602; tool failures are MCP `isError`
results (bridge.py). stdio logs to stderr only; HTTP runs blocking FTP I/O in
`asyncio.to_thread`. Security controls: ADR-0012; tracing is default-off, fail-open."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hmac
import json
import os
import re
import sys
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Final

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from opentelemetry import trace

from rosetta import call_parts, zos_files, zos_lines
from rosetta import tracing as tracing_mod
from rosetta.mcp import bridge, program_c, program_text, read_rows
from rosetta.mcp.backend import ZOSMF, ZosBackend, ZosBackendError
from rosetta.mcp.bridge import FTPConfig, LogonBreaker
from rosetta.mcp.dataset_lines import dataset_lines
from rosetta.mcp.java_text import java_text
from rosetta.mcp.job_output import job_output
from rosetta.mcp.program_map import PROGRAMS_MAX, program_map
from rosetta.mcp.step_map import step_map
from rosetta.mcp.uss_files import uss_list, uss_read
from rosetta.program_reader.asked import LIBRARIES_MAX
from rosetta.program_reader.asked import SHOWS as PROGRAM_SHOWS
from rosetta.program_reader.asked import C as SHOW_C
from rosetta.tool_names import JAVA_TOOL, MAP_TOOL, PROGRAM_TOOL, USS_LIST, USS_READ

if TYPE_CHECKING:
    from rosetta.mcp.zosmf_backend import ZosmfService

ConnectFn = Callable[[FTPConfig], Any]

# Proxy tracer: no-op until setup_tracing installs the real provider (the
# sidecar sets OTEL_EXPORTER_OTLP_ENDPOINT + OTEL_SERVICE_NAME).
tracer = trace.get_tracer("mainframe-ftp-bridge")

PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")
SERVER_INFO = {"name": "mainframe-ftp-bridge", "version": "0.1.0"}

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
# The tools/call `_meta` key that carries the agent's audit tag (agent/zowe_mcp.py sends it).
CALLER_META = "rosetta/audit-tag"
# And the one that carries the z/OS system a call is for, at a site with several.
SYSTEM_META = "rosetta/system"
# How many seconds the agent waits for the answer to a request for C (mcp/program_c.py).
WITHIN_META = "rosetta/within-s"
# And the one that marks a look on this system that nobody asked for (`refused_names.RefusedNames.ask`).
FURTHER_META = "rosetta/further"
# And the one that asks for what was read as data beside the text (`read_rows`).
ROWS_META = "rosetta/rows"


def _error(id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}}


def _ok(id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": id, "result": result}


def _str_arg(args: dict, name: str, required: bool = False, default: str = "") -> str | None:
    """Validated string arg, or None signalling an INVALID_PARAMS reply."""
    value = args.get(name, default)
    if not isinstance(value, str):
        return None
    if required and not value.strip():
        return None
    return value


def _extract_tool_args(name: str, args: dict, config: FTPConfig) -> dict[str, Any]:
    """Type-validate arguments before policy check or FTP connect."""
    if name == "dataset_read":
        dataset = _str_arg(args, "dataset", required=True)
        member = _str_arg(args, "member")
        if dataset is None or member is None:
            raise ValueError("dataset (required) and member (optional) must be strings")
        return {"dataset": dataset, "member": member or None}
    if name == "job_status":
        job_name = _str_arg(args, "job_name")
        owner = _str_arg(args, "owner")
        job_id = _str_arg(args, "job_id")
        if job_name is None or owner is None or job_id is None:
            raise ValueError("job_name, owner, and job_id must be strings when provided")
        return {
            "job_name": job_name or None,
            "owner": owner or None,
            "job_id": job_id or None,
        }
    if name == "jes_spool_read":
        job_id = _str_arg(args, "job_id", required=True)
        spool_id = _str_arg(args, "spool_id")
        ddname = _str_arg(args, "ddname")
        if job_id is None or spool_id is None or ddname is None:
            raise ValueError("job_id and spool_id (required) must be strings")
        if config.spool_dds:
            return {"job_id": job_id, "spool_id": spool_id or None, "ddname": ddname or None,
                    "find": args.get("find"), "from_line": args.get("from_line")}
        if not ddname and not spool_id:   # a read by spool id, as before the DD name
            raise ValueError("job_id and spool_id (required) must be strings")
        if ddname and spool_id:
            raise ValueError("jes_spool_read takes exactly one of spool_id and ddname")
        return {"job_id": job_id, "spool_id": spool_id or None, "ddname": ddname or None}
    if name == "member_list":
        library = _str_arg(args, "library", required=True)
        prefix = _str_arg(args, "prefix")
        if library is None or prefix is None or set(args) - {"library", "prefix"}:
            raise ValueError("library (required) and prefix (optional) are strings; nothing else")
        return {"library": library, "prefix": prefix or None}
    if name == "dataset_list":
        pattern = _str_arg(args, "pattern", required=True)
        if pattern is None or set(args) - {"pattern"}:
            raise ValueError("pattern (required) is a string; nothing else")
        return {"pattern": pattern}
    if name == zos_lines.TOOL:
        dataset = _str_arg(args, "dataset", required=True)
        if dataset is None or set(args) - {"dataset", "find", "from_line"}:
            raise ValueError("dataset (required) is a string, beside it find and from_line; nothing else")
        return {"dataset": dataset, "find": args.get("find"), "from_line": args.get("from_line")}
    if name == MAP_TOOL and "job" in args:
        if not _str_arg(args, "job", required=True):
            raise ValueError("job is a string")
        return dict(args)
    if name in (PROGRAM_TOOL, MAP_TOOL):
        if not _str_arg(args, "library", required=True) or not _str_arg(args, "member", required=True):
            raise ValueError("library and member (required) are strings")
        return dict(args)
    if name == USS_LIST:
        path = zos_files.directory_wanted(args)
        return dict(args) if path is None else {"path": path}  # one directory is one name, with its slash or without
    if name in (JAVA_TOOL, USS_READ):
        if not _str_arg(args, "path", required=True):
            raise ValueError("path (required) is a string")
        return dict(args)
    raise KeyError(name)


def _open_backend(config: bridge.FTPConfig, connect: ConnectFn) -> ZosBackend:
    """Open one backend handle through ``connect``: ``ZosBackend`` instances pass through
    unchanged; legacy raw-FTP handles and ``ftplib`` errors adapt via ``ftp_backend`` only
    when needed (so non-FTP backends never import ``ftplib``)."""
    try:
        handle = connect(config)
    except (ZosBackendError, bridge._LogonBreakerOpen):
        raise
    except Exception as exc:
        if "ftplib" in sys.modules:
            from rosetta.mcp.ftp_backend import translate_ftp_error

            raise translate_ftp_error(exc) from exc
        raise
    if isinstance(handle, ZosBackend):
        return handle
    from rosetta.mcp.ftp_backend import FTPSession

    return FTPSession(handle, config)


def _run_tool(
    name: str,
    args: dict,
    config: bridge.FTPConfig,
    connect: ConnectFn,
    breaker: LogonBreaker | None = None,
    *,
    session_call: bridge.SessionCall | None = None,
    deadline: float | None = None,
    caller: str | None = None,
    system: object = None,
    within_s: object = None,
    further: bool = False,
) -> dict:
    """Dispatch one tools/call: unknown tools and bad args raise KeyError/ValueError (-32602);
    policy denials and backend failures return isError tool results with stable codes.

    With `call_timeout_s` set, a call that passed the policy check runs under its total deadline
    (`deadline`, the monotonic time the endpoint stamped at the call's arrival; else
    `call_timeout_s` from now): once it passes, every wait of the session is cut, the session is
    closed, and a call without its result answers `timeout` (`bridge.CallDeadline`). Unset: no total deadline. With `session_call` (the session cap,
    `MCP_FTP_MAX_SESSIONS`) the call takes a session slot before its connection is opened, then
    the logon slot within what is left of the same deadline, and gives the session slot back
    after the backend's close(), when its connection is closed. No slot by the deadline is the
    `timeout` a logon-slot wait answers. A name only the security product decides about is sent
    under `caller`'s limits (`bridge.send_unlisted`), so a bridge that leaves any kind of name to
    the product refuses every call without a caller, and so does zos_java_text, whose paths no list names. A `further`
    call is one that nobody asked for on this system: it gets half of those limits, a call map with each of its names. A bridge that speaks for named systems
    (`config.systems`) refuses a call for any other one, and a bridge without names a call that names
    one, before a session is opened: a call sent to the wrong connector reads nothing."""
    if name not in config.enabled_tools:
        raise KeyError(name)
    if (system not in config.systems) if config.systems else system is not None:
        print("mcp bridge: a call for a system this bridge does not speak for was refused", file=sys.stderr, flush=True)
        raise ValueError("not a system of this bridge")
    if caller is None and (config.security_product_decides or name == JAVA_TOOL):
        print("mcp bridge: a call that named no caller was refused", file=sys.stderr, flush=True)
        raise ValueError("no caller named")
    parsed_args = _extract_tool_args(name, args, config)
    came = time.monotonic() if deadline is None or config.call_timeout_s is None else deadline - config.call_timeout_s

    policy_error = bridge.validate_tool_policy(name, parsed_args, config)
    if policy_error is not None:
        return policy_error
    asked = bridge.asked_name(name, parsed_args, config)
    if name == MAP_TOOL:  # it sends each of its names through the caller's limits itself
        parsed_args = {"asked": parsed_args, "caller": caller, "further": further}
    send = functools.partial(
        _send_call, name, parsed_args, config, connect, breaker, session_call, deadline
    )
    result = send() if asked is None or caller is None else bridge.send_unlisted(config, asked, caller, send, further=further)
    if isinstance(result, program_c.Masked):  # z/OS has answered and the session is closed: the rest is the decompiler's
        return program_c.told(config, result, came + program_c.within_s(config, within_s))
    return result


def _send_call(
    name: str,
    parsed_args: dict[str, Any],
    config: bridge.FTPConfig,
    connect: ConnectFn,
    breaker: LogonBreaker | None,
    session_call: bridge.SessionCall | None,
    deadline: float | None,
) -> dict:
    """A call that passed the policy, under its total deadline when it has one."""
    if deadline is None and config.call_timeout_s is not None:
        deadline = time.monotonic() + config.call_timeout_s
    if deadline is None:
        return _call_in_session(name, parsed_args, config, connect, breaker, session_call, None)
    call = bridge.CallDeadline(deadline)
    with call.running():
        result = _call_in_session(name, parsed_args, config, connect, breaker, session_call, call)
    if call.missed:
        return bridge._tool_error(*bridge._classify_error(TimeoutError("the call's deadline passed")))
    return result


def _call_in_session(
    name: str,
    parsed_args: dict[str, Any],
    config: bridge.FTPConfig,
    connect: ConnectFn,
    breaker: LogonBreaker | None,
    session_call: bridge.SessionCall | None,
    call: bridge.CallDeadline | None,
) -> dict:
    """The session part of one call: the cap's slot when there is a cap, then one session, under
    `call` (the total deadline) when there is one."""
    if session_call is None:
        if call is None:
            return _read_in_session(name, parsed_args, config, connect, breaker, config.timeout_s)

        def opening(cfg: FTPConfig) -> Any:
            call.refuse_if_passed()
            return connect(cfg)

        logon_wait_s = min(config.timeout_s, call.remaining())
        return _read_in_session(name, parsed_args, config, opening, breaker, logon_wait_s)
    try:
        session_call.take()
    except TimeoutError as exc:
        code, message = bridge._classify_error(exc)
        return bridge._tool_error(code, message)

    def opening_counted(cfg: FTPConfig) -> Any:
        session_call.refuse_if_left()
        if call is not None:
            call.refuse_if_passed()
        return connect(cfg)

    left_s = session_call.remaining()
    try:
        return _read_in_session(
            name, parsed_args, config, opening_counted, breaker,
            left_s if call is None else min(left_s, call.remaining()),
        )
    finally:
        # _read_in_session ended with the backend's close(): its connection is closed now.
        session_call.give_back()


def _read_in_session(
    name: str,
    parsed_args: dict[str, Any],
    config: bridge.FTPConfig,
    connect: ConnectFn,
    breaker: LogonBreaker | None,
    logon_wait_s: float,
) -> dict:
    """Open one session, run the tool in it and end it with QUIT."""
    # Only session setup (connect + logon) holds a breaker slot; the read
    # below runs outside it, so concurrent reads stay concurrent. Over z/OSMF most sessions log on to
    # nothing, and one that does takes the slot itself: a slot without a logon would clear the count.
    try:
        if breaker is None or config.backend == ZOSMF:
            with call_parts.during("session"):
                backend = _open_backend(config, connect)
        else:
            with breaker.logon_slot(wait_s=logon_wait_s), call_parts.during("session"):
                backend = _open_backend(config, connect)
    except Exception as exc:  # noqa: BLE001 — mapped to stable error codes
        return bridge._failure(exc)

    call_parts.enter("source")
    try:
        result = _read(name, parsed_args, config, backend)
        call = bridge.current_call_deadline()
        if call is not None:
            call.complete()
        return result
    finally:
        # Best-effort close only.
        with contextlib.suppress(Exception), call_parts.during("session"):
            backend.close()
        call_parts.enter(None)


def _read(name: str, parsed_args: dict[str, Any], config: bridge.FTPConfig, backend: Any) -> dict:
    """The tool's result from an open session."""
    if name == "dataset_read":
        return bridge.dataset_read(
            backend, parsed_args["dataset"], parsed_args["member"], config=config
        )
    if name == "job_status":
        return bridge.job_status(
            backend,
            job_name=parsed_args["job_name"],
            owner=parsed_args["owner"],
            job_id=parsed_args["job_id"],
            config=config,
        )
    if name == "jes_spool_read" and config.spool_dds:
        return job_output(backend, config, **parsed_args)
    if name == "jes_spool_read":
        return bridge.jes_spool_read(
            backend, parsed_args["job_id"], parsed_args["spool_id"],
            ddname=parsed_args["ddname"], config=config,
        )
    if name == "member_list":
        return bridge.member_list(backend, config, parsed_args["library"], parsed_args["prefix"])
    if name == "dataset_list":
        return bridge.dataset_list(backend, config, parsed_args["pattern"])
    if name == zos_lines.TOOL:
        return dataset_lines(
            backend, config, parsed_args["dataset"], parsed_args["find"], parsed_args["from_line"])
    if name == PROGRAM_TOOL:
        return program_text.program_text(backend, config, parsed_args)
    if name == JAVA_TOOL:
        return java_text(backend, config, parsed_args)
    if name == USS_READ and (asked := zos_files.file_wanted(parsed_args)) is not None:
        return uss_read(backend, config, *asked)
    if name == USS_LIST:
        return uss_list(backend, config, parsed_args["path"])
    if name == MAP_TOOL:
        return (step_map if "job" in parsed_args["asked"] else program_map)(
            backend, config, parsed_args["asked"], parsed_args["caller"], further=parsed_args["further"])
    raise KeyError(name)


# `config.enabled_tools` selects the active tools (ADR-0012 D7).
TOOL_SCHEMAS: dict[str, dict] = {
    "dataset_read": {
        "description": "Read an allowlisted z/OS sequential dataset or PDS member "
        "(TYPE A, EBCDIC converted; exact allowlist only, no PDS member listing).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dataset": {"type": "string", "description": "Fully qualified dataset name"},
                "member": {"type": "string", "description": "PDS member name (omit for sequential)"},
            },
            "required": ["dataset"],
        },
    },
    "job_status": {
        "description": "Query one exact batch job (exact job_id) or the jobs of one exact job_name, optionally of one owner, "
        "within the configured JES prefix allowlist.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_name": {"type": "string"},
                "owner": {"type": "string"},
                "job_id": {"type": "string"},
            },
        },
    },
    "jes_spool_read": {
        "description": "Read one DD-scoped spool file (JESMSGLG or JESYSMSG only) of an "
        "allowlisted job (JOBID.n, or the job and the DD name), verified via LIST before RETR.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string"},
                "spool_id": {"type": "string", "description": "Numeric spool file id"},
                "ddname": {
                    "type": "string",
                    "description": "JESMSGLG or JESYSMSG, instead of spool_id",
                },
            },
            "required": ["job_id"],
        },
    },
    "member_list": {
        "description": "List the members of one library on the operator's library list, newest "
        "changed first (member name, changed date and line count where the library keeps "
        "statistics). Optional member-name prefix; no wildcard, no other data set.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "library": {
                    "type": "string",
                    "description": "Exact library (partitioned dataset) name, no member",
                },
                "prefix": {
                    "type": "string",
                    "description": "Optional member-name prefix, 1 to 8 characters",
                },
            },
            "required": ["library"],
            "additionalProperties": False,
        },
    },
    "dataset_list": {
        "description": "List the cataloged data set names that fit one pattern, by name, each with "
        "whether it is on disk. The first qualifier is written out; no data set is opened or "
        "recalled.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "FIRST.**.LAST: * for characters of one qualifier, % for one "
                    "character, ** for any number of qualifiers; none in the first qualifier",
                },
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    zos_lines.TOOL: {
        "description": "Look through one permitted z/OS data set or member and return only the lines "
        "that hold one of up to three plain texts (upper and lower case alike, no wildcard), each with "
        "its number and the lines around it, or the lines from a given number on.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dataset": {"type": "string", "description": "Exact data set name, or LIBRARY(MEMBER)"},
                "find": {
                    "type": "array",
                    "items": {
                        "type": "string", "minLength": zos_lines.FIND_MIN_CHARS,
                        "maxLength": zos_lines.FIND_MAX_CHARS,
                    },
                    "minItems": 1,
                    "maxItems": zos_lines.FIND_MAX,
                },
                "from_line": {"type": "integer", "minimum": 1, "maximum": zos_lines.FROM_LINE_MAX},
            },
            "required": ["dataset"],
            "additionalProperties": False,
        },
    },
    PROGRAM_TOOL: {
        "description": "Read one load module of a load library and return a text about it: what the program holds, "
        "the instructions around one offset, or the lines of one section. Nothing of the program runs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "library": {"type": "string", "description": "Exact load library name, no member"},
                "member": {"type": "string", "description": "Program name"},
                "show": {"type": "string", "enum": list(PROGRAM_SHOWS), "description": "overview when omitted"},
                "section": {"type": "string", "description": "A section of the program, for place and part"},
                "offset": {"type": "string", "description": "Hexadecimal, in the section named, else in the program"},
                "bytes_at_psw": {"type": "string", "description": "For place: the storage a dump shows at that place, not the PSW itself, hexadecimal"},
                "complete": {"type": "string", "description": "yes, with overview, part or c: the complete text too, for the reader of the answer, in structuredContent; or the goes_on of its last part, for the next one"},
            },
            "required": ["library", "member"],
            "additionalProperties": False,
        },
    },
    MAP_TOOL: {
        "description": "Start at one load module of a load library, or at one step of a job, and return its call map: which programs it calls and those "
        f"call, up to {PROGRAMS_MAX}, the files, DBRMs and CICS commands of each, and what was not followed. Of a step also its DD statements and the "
        "source members of the same names. Nothing of them runs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "library": {"type": "string", "description": "Exact load library name, no member"},
                "member": {"type": "string", "description": "Program name"},
                "libraries": {
                    "type": "array", "items": {"type": "string"}, "maxItems": LIBRARIES_MAX,
                    "description": "Exact load libraries in which the programs called are searched, in this order; library when omitted",
                },
                "job": {"type": "string", "description": "Instead of library and member: the exact name, with its member, of a job or a procedure"},
                "step": {"type": "string", "description": "With job: the step's name, STEP.PROCSTEP in a procedure, or its program; the steps when omitted"},
                "site": {"type": "object", "description": "With job, from the agent only: symbols, procedures, link and sources of the site map"},
            },
            "additionalProperties": False,
        },
    },
    JAVA_TOOL: {
        "description": "Read one compiled Java class of a z/OS UNIX file, a class file or a jar, and return a text about it: "
        "what it holds, the instructions of a source line, or those of a method. Nothing of it runs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path of the .class or .jar file"},
                "class": {"type": "string", "description": "Full class name; which classes a jar holds when omitted"},
                "method": {"type": "string", "description": "Method name, with its parameter types in brackets where several share it"},
                "line": {"type": ["integer", "string"], "description": "Source line, as a stack trace gives it"},
                "offset": {"type": ["integer", "string"], "description": "Where a longer text goes on, as the text before said"},
                "complete": {"type": "string", "description": "yes, without line: the complete text too, for the reader of the answer, in structuredContent; or the goes_on of its last part, for the next one"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    USS_READ: {
        "description": "Read one text file of z/OS UNIX, in UTF-8 or EBCDIC, as numbered lines, from the first or from a given one on. "
        "Only a regular file is opened.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path of the file"},
                "from_line": {"type": "integer", "minimum": 1, "maximum": zos_lines.FROM_LINE_MAX, "description": "First line to show"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    USS_LIST: {
        "description": "List one directory of z/OS UNIX: names, types, sizes and times of change.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Absolute path of the directory"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
}


def _schema(name: str, config: FTPConfig) -> dict:
    """What tools/list states of a tool: jes_spool_read takes more where the site lists DD names, zos_program_text where it has a decompiler."""
    if name == PROGRAM_TOOL and config.decompiler_url:
        entry = TOOL_SCHEMAS[name]
        properties = entry["inputSchema"]["properties"]
        return {"description": entry["description"].replace("Nothing of", "Or C of one function, made by a decompiler. Nothing of"), "inputSchema": {
            **entry["inputSchema"], "properties": {**properties, "show": {**properties["show"], "enum": [*PROGRAM_SHOWS, SHOW_C]},
                                                   "section": {**properties["section"], "description": "A section of the program, for place, part and c"},
                                                   "function": {"type": "string", "description": "For c: a function by its name, in place of section and offset"}}}}
    if name != "jes_spool_read" or not config.spool_dds:
        return TOOL_SCHEMAS[name]
    text, lines = {"type": "string"}, TOOL_SCHEMAS[zos_lines.TOOL]["inputSchema"]["properties"]
    return {
        "description": "List the spool files of one job under the DD names " + ", ".join(("JESMSGLG, JESYSMSG", *config.spool_dds))
        + ", or read one of them: its first and last lines, or those that hold a text or stand from a line on.",
        "inputSchema": {"type": "object", "required": ["job_id"], "properties": {
            "job_id": text, "ddname": text, "spool_id": text, "find": lines["find"], "from_line": lines["from_line"]}},
    }


def _meta(params: dict) -> dict:
    meta = params.get("_meta")
    return meta if isinstance(meta, dict) else {}


def _caller(params: dict) -> str | None:
    """The agent's audit tag of the person asking (`_meta`), for the limits on refused names only;
    None without a well-formed one."""
    tag = _meta(params).get(CALLER_META)
    return tag if isinstance(tag, str) and re.fullmatch(r"[0-9a-f]{64}", tag) else None


def _system(params: dict) -> object:
    """The z/OS system the call names (`_meta`), None when it names none."""
    return _meta(params).get(SYSTEM_META)


def _further(params: dict) -> bool:
    """Whether the call is a look on this system that nobody asked for (`_meta`)."""
    return _meta(params).get(FURTHER_META) is True


def _result_bytes(result: dict) -> int:
    """Count text bytes across result content (ids/counts on spans, never
    dataset/spool text)."""
    total = 0
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                total += len(item["text"].encode("utf-8", errors="replace"))
    return total


def handle_request(
    message: Any,
    config: FTPConfig,
    connect: ConnectFn,
    parent_context: Any | None = None,
    breaker: LogonBreaker | None = None,
    *,
    session_call: bridge.SessionCall | None = None,
    deadline: float | None = None,
    parts: call_parts.CallParts | None = None,
) -> dict | None:
    """Handle one decoded JSON-RPC message. Returns None for notifications
    (no reply) and for anything that must not produce output. `deadline`: a tools/call's
    total deadline as stamped at its arrival (`_run_tool`); `parts`: its time, measured from
    there on, which the result carries in its `_meta`."""
    if not isinstance(message, dict):
        return _error(None, INVALID_REQUEST, "request must be an object")
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}
    if not isinstance(method, str):
        return _error(msg_id, INVALID_REQUEST, "missing method")
    if not isinstance(params, dict):
        return _error(msg_id, INVALID_PARAMS, "params must be an object")

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        requested = params.get("protocolVersion", PROTOCOL_VERSION)
        negotiated = requested if requested in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
        return _ok(
            msg_id,
            {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        )
    if method == "ping":
        return _ok(msg_id, {})
    if method == "tools/list":
        return _ok(
            msg_id,
            {
                "tools": [
                    {"name": name, **_schema(name, config)}
                    for name in config.enabled_tools
                    if name in TOOL_SCHEMAS
                ]
            },
        )
    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(tool_name, str) or tool_name not in config.enabled_tools:
            return _error(msg_id, INVALID_PARAMS, "unknown or disabled tool")
        if not isinstance(arguments, dict):
            return _error(msg_id, INVALID_PARAMS, "arguments must be an object")
        # Access log: tool name only (never args, content, or credentials).
        # Tests and operators grep this to prove what the bridge served.
        print(f"mcp tools/call name={tool_name}", file=sys.stderr, flush=True)
        t0 = time.monotonic()
        with tracer.start_as_current_span(
            "tools.call",
            context=parent_context,
            attributes={"mcp.tool": tool_name},
        ) as span:
            try:
                with call_parts.measured(parts), read_rows.asked(_meta(params).get(ROWS_META) is True) as found:
                    result = _run_tool(
                        tool_name, arguments, config, connect, breaker=breaker,
                        session_call=session_call, deadline=deadline, caller=_caller(params),
                        system=_system(params), within_s=_meta(params).get(WITHIN_META), further=_further(params),
                    )
                    if isinstance(result, bridge.ToolError) and result.code == bridge.LOGON_FAILED:
                        program_text.KEPT.clear()
                    result = read_rows.beside(bridge.in_words_of(config, result), found)
            except (KeyError, ValueError) as exc:
                return _error(msg_id, INVALID_PARAMS, f"invalid tool call: {exc}")
            span.set_attributes(
                {
                    "mcp.bytes_out": _result_bytes(result),
                    "mcp.elapsed_ms": int((time.monotonic() - t0) * 1000),
                    "mcp.is_error": bool(result.get("isError")),
                }
            )
        return _ok(msg_id, result if parts is None else {**result, "_meta": parts.meta()})
    return _error(msg_id, METHOD_NOT_FOUND, f"unsupported method: {method}")


def serve_stdio(
    config: FTPConfig,
    connect: ConnectFn,
    *,
    breaker: LogonBreaker | None = None,
) -> None:
    """Newline-delimited JSON-RPC loop. stdout carries replies only;
    everything else (including tracebacks) goes to stderr."""
    active_breaker = breaker or LogonBreaker()
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            sys.stdout.write(json.dumps(_error(None, PARSE_ERROR, "invalid JSON")) + "\n")
            sys.stdout.flush()
            continue
        try:
            reply = handle_request(message, config, connect, breaker=active_breaker)
        except Exception as exc:  # noqa: BLE001 — framing must never die
            print(f"mcp bridge error: {type(exc).__name__}", file=sys.stderr)
            reply = _error(
                message.get("id") if isinstance(message, dict) else None, -32000, "internal error"
            )
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


SAMPLE_RATIO: Final = 1.0


def sample_ratio_from_env() -> float:
    """OTEL_SAMPLE_RATIO clamped to [0, 1]; garbage means keep-all (1.0)."""
    try:
        return max(0.0, min(1.0, float(os.environ.get("OTEL_SAMPLE_RATIO", SAMPLE_RATIO))))
    except ValueError:
        return SAMPLE_RATIO


def _expected_bearer(token: str) -> bytes:
    return f"Bearer {token.strip()}".encode()


def _valid_bearer(supplied: str, expected: bytes) -> bool:
    if not supplied.startswith("Bearer "):
        return False
    token = supplied[len("Bearer ") :].strip()
    if not token:
        return False
    return hmac.compare_digest(f"Bearer {token}".encode(), expected)


async def _tell_when_caller_leaves(request: Request, call: bridge.SessionCall) -> None:
    """Tell `call` when its HTTP client goes away: after the body, the server's next message for
    the request is `http.disconnect`. Cancelled when the call has ended."""
    with contextlib.suppress(Exception):
        while (await request.receive())["type"] != "http.disconnect":
            pass
        call.caller_left()


def create_app(
    config: FTPConfig,
    connect: ConnectFn,
    *,
    auth_token: str | None = None,
    breaker: LogonBreaker | None = None,
    jobs: str | None = None,
    zosmf: ZosmfService | None = None,
) -> FastAPI:
    """Streamable-HTTP transport: unary JSON-RPC POSTs at /mcp, run in a worker thread.
    With `auth_token`, constant-time bearer auth on every path but `GET /healthz` and
    `GET /readyz`, which answers 503 while logons are stopped, so the pod shows it;
    `POST /admin/reset-logon-breaker` lets logons start again. `jobs`, a system's jobs block, adds
    the route of the job library (ADR-0027), over z/OSMF with the reads' `zosmf`; without it that library is not even loaded."""
    expected_auth: bytes | None = None
    if auth_token is not None:
        if not auth_token.strip():
            raise RuntimeError("MCP_BRIDGE_AUTH_TOKEN must not be empty")
        expected_auth = _expected_bearer(auth_token)

    active_breaker = breaker or LogonBreaker()
    sessions = bridge.session_cap(config)
    app = FastAPI(
        title="mainframe-ftp-bridge",
        version=SERVER_INFO["version"],
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        tracing_mod.setup_tracing(
            os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"),
            sample_ratio=sample_ratio_from_env(),
        )
        yield
        tracing_mod.shutdown_tracing()

    app.router.lifespan_context = lifespan

    if expected_auth is not None:
        expected_bytes = expected_auth

        @app.middleware("http")
        async def authorize(request: Request, call_next):  # type: ignore[no-untyped-def]
            if request.url.path in ("/healthz", "/readyz") and request.method == "GET":
                return await call_next(request)
            supplied = request.headers.get("authorization", "")
            if not _valid_bearer(supplied, expected_bytes):
                return JSONResponse(
                    {"code": "unauthorized", "message": "a valid bridge token is required"},
                    status_code=401,
                )
            return await call_next(request)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"status": "ok", "logon_breaker_open": active_breaker.is_open()}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        stopped = active_breaker.is_open()
        return JSONResponse({"status": "logons_stopped" if stopped else "ok"}, status_code=503 if stopped else 200)

    @app.post("/admin/reset-logon-breaker")
    async def reset_logon_breaker() -> JSONResponse:
        done = active_breaker.reset()
        return JSONResponse({"status": "reset" if done else "not_reset"}, status_code=200 if done else 503)

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> JSONResponse:
        try:
            message = await request.json()
        except ValueError:
            return JSONResponse(_error(None, PARSE_ERROR, "invalid JSON"), status_code=400)
        parent_ctx = tracing_mod.parent_context(request.headers)
        parts = call_parts.CallParts()
        # The call's total deadline starts here, before the request queues for a worker thread
        # (and for a session slot): the agent's wait for this reply started earlier still.
        deadline = None if config.call_timeout_s is None else time.monotonic() + config.call_timeout_s
        session_call: bridge.SessionCall | None = None
        watcher: asyncio.Task[None] | None = None
        if sessions is not None:
            # Every request gets one, so no tool call can reach a session without it.
            session_call = sessions.arrive(within_s=config.call_timeout_s)
            watcher = asyncio.create_task(_tell_when_caller_leaves(request, session_call))
        try:
            reply = await asyncio.to_thread(
                handle_request,
                message,
                config,
                connect,
                parent_context=parent_ctx,
                breaker=active_breaker,
                session_call=session_call,
                deadline=deadline,
                parts=parts,
            )
        except Exception:  # noqa: BLE001 — framing must never die
            reply = _error(
                message.get("id") if isinstance(message, dict) else None, -32000, "internal error"
            )
        finally:
            if watcher is not None:
                watcher.cancel()
        if reply is None:
            return JSONResponse({}, status_code=202)
        return JSONResponse(reply)

    if jobs is not None:
        if expected_auth is None:
            raise ValueError("jobs need the bearer token")
        from rosetta.zos_jobs.endpoint import mount

        mount(app, config, active_breaker, sessions, jobs, zosmf)
    return app
