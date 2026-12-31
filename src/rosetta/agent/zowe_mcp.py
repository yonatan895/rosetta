"""Agent-side MCP client for the read-only FTP bridge (ADR-0003, ADR-0012).

Sync Streamable-HTTP JSON-RPC (tools/list, tools/call); callers offload with
asyncio.to_thread. `ZoweMCPError` carries fixed messages and stable codes only,
never upstream `isError` text or exception bodies (ADR-0012)."""

from __future__ import annotations

import itertools
import logging
import math
import os
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import httpx2
from opentelemetry import propagate

from rosetta.agent.turn_record import note_parts
from rosetta.config import new_http_client
from rosetta.logs import error_type, json_log
from rosetta.program_reader.asked import wait_s
from rosetta.tool_names import JAVA_TOOL, MAP_TOOL, PROGRAM_TOOL, ZOS_TOOLS
from rosetta.zos_names import bare
from rosetta.zos_systems import ZosSystems

if TYPE_CHECKING:
    from rosetta.config import Settings

log = logging.getLogger("agent")

# Mirrors the bridge's closed tool set (mcp/bridge.CLOSED_TOOLS, test-pinned): the z/OS tools of tool
# research, the readers of programs (ADR-0030) and Java classes (ADR-0031) and the call map of a program (ADR-0033). A bridge that registers any subset of it starts the agent
# cleanly; a tool outside it is reported at start-up and never called. Which tool is called is the
# caller's rule: the ordinary read plans the reads only, and the lists, the search inside a data
# set and the read of a z/OS UNIX file are called only by tool research when the operator lists them. Adding a tool needs a new decision
# record (ADR-0003).
ALLOWLIST = (*ZOS_TOOLS, PROGRAM_TOOL, JAVA_TOOL, MAP_TOOL)

_MCP_PATH = "/mcp"
# The job orders of a user (ADR-0027): a path of its own and no tool, so no planner and no catalogue ever names it.
_JOBS_PATH = "/jobs"
# How long the start waits for the tool lists of several connectors, asked at the same time.
START_TIMEOUT_S = 5.0
# What a connector may need after the time of an order: its last FTP step, and the answer.
JOB_REPLY_S = 8.0

_BRIDGE_ERROR_MAP: dict[str, tuple[str, str]] = {
    "not_found": ("not_found", "requested z/OS target was not found"),
    "denied": ("denied", "z/OS target is not permitted"),
    "not_readable": ("not_readable", "z/OS target was not found or is not permitted"),
    "names_held": ("names_held", "z/OS bridge sends no new name for now"),
    "not_asked": ("not_asked", "z/OS bridge keeps the names that are left for other requests"),
    "logon_failed": ("logon_failed", "z/OS FTP authentication failed"),
    "tls_error": ("tls_error", "z/OS FTPS verification failed"),
    "timeout": ("timeout", "z/OS bridge request timed out"),
    "jes_unavailable": ("jes_unavailable", "z/OS JES interface is unavailable"),
    "not_text": ("not_text", "z/OS data set is not text"),
    "not_online": ("not_online", "z/OS data set is not on disk"),
    "is_library": ("is_library", "z/OS data set is a library and no member was named"),
    "not_on_spool": ("not_on_spool", "z/OS JES lists no such job"),
    "not_cataloged": ("not_cataloged", "z/OS catalog shows no such data set"),
    "not_in_code_page": ("not_in_code_page", "z/OS bridge cannot look for this text"),
    "not_a_program": ("not_a_program", "z/OS member is not a load module"),
    "program_not_whole": ("program_not_whole", "z/OS program did not arrive whole"),
    "program_too_large": ("program_too_large", "z/OS program is too large to be read"),
    "not_java": ("not_java", "z/OS UNIX file is no Java class"),
    "java_damaged": ("java_damaged", "z/OS UNIX file did not arrive whole"),
    "java_too_large": ("java_too_large", "z/OS UNIX file is too large to be read"),
    "is_directory": ("is_directory", "z/OS UNIX path is a directory"),
    "not_a_directory": ("not_a_directory", "z/OS UNIX path is no directory"),
    "not_a_file": ("not_a_file", "z/OS UNIX path is no regular file"),
    "file_not_text": ("file_not_text", "z/OS UNIX file is not text"),
    "invalid_params": ("invalid_request", "z/OS bridge request parameters were invalid"),
    "not_configured": ("not_configured", "z/OS bridge is not configured"),
    "upstream_error": ("upstream_error", "z/OS bridge request failed"),
}


# The two of them that name FTP, for a bridge whose own words name no FTP: it reads over z/OSMF.
_NOT_FTP = {"logon_failed": "z/OS authentication failed", "tls_error": "z/OS server verification failed"}


class ZoweMCPError(Exception):
    """Client-visible tool-call failure: stable code and fixed message only. `away` as in `GatewayCallError`."""

    def __init__(self, code: str, message: str, *, away: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.away = away


def _classify_tool_error(content: list) -> tuple[str, str]:
    """Map the first text item's code prefix to a fixed pair; never echo its text."""
    for item in content:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            prefix = item["text"].split(":", 1)[0].strip()
            mapped = _BRIDGE_ERROR_MAP.get(prefix)
            if mapped is not None:
                if prefix in _NOT_FTP and item["text"].startswith(f"{prefix}: z/OS "):
                    return prefix, _NOT_FTP[prefix]
                return mapped
            break
    return "tool_error", "z/OS bridge tool call failed"


class HttpZoweMCP:
    """Production client: JSON-RPC POSTs to the FTP bridge."""

    def __init__(
        self,
        settings: Settings,
        client: httpx2.Client | None = None,
    ) -> None:
        self._settings = settings
        self._base_url = (settings.zowe_mcp_base_url or "").rstrip("/")
        self._auth_token = (settings.zowe_mcp_auth_token or "").strip() or None
        self._timeout = settings.zowe_mcp_timeout_s
        self._client = client
        # Calls come from worker threads, several at once when a step names several reads:
        # the first use builds the one client under this lock.
        self._first_use = threading.Lock()
        self._ids = itertools.count(1)

    def _http(self) -> httpx2.Client:
        with self._first_use:
            if self._client is None:
                self._client = new_http_client(self._timeout, self._settings.http_connect_retries)
            return self._client

    def _wait(self, bound: float) -> httpx2.Timeout:
        """`bound` for one call. The client's own connect attempts share the configured timeout, so a
        connector that takes no connection costs that once and not once per attempt."""
        connect = min(bound, self._timeout) / (self._settings.http_connect_retries + 1)
        return httpx2.Timeout(bound, connect=connect)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._auth_token is not None:
            headers["Authorization"] = f"Bearer {self._auth_token}"
        try:
            propagate.inject(headers)
        except Exception:  # noqa: BLE001 — fail-open, request proceeds untraced
            log.debug("otel egress inject failed; continuing untraced")
        return headers

    def order_job(self, system: str, request: Mapping[str, object], within_s: float) -> dict:
        """One order for a job, sent once: the client's own retries are of connections that were never made. `ZoweMCPError` with the
        code `not_sent` when nothing can have run, and `unknown` when the connector had the order and gave no answer that can be
        read. The connector gets `within_s` for its work and some seconds more to say how it ended."""
        try:
            resp = self._http().post(f"{self._base_url}{_JOBS_PATH}", json={"system": system, "within_s": within_s, **request},
                                     headers=self._headers(), timeout=self._wait(within_s + JOB_REPLY_S))
            if 400 <= resp.status_code < 500:
                raise ZoweMCPError("not_sent", "z/OS connector did not take the order")
            resp.raise_for_status()
            data = resp.json()
            if not (isinstance(data["text"], str) and all(isinstance(line, str) for line in data["lines"])):
                raise ValueError("not an answer to an order")
            return data
        except (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout) as exc:
            raise ZoweMCPError("not_sent", "z/OS connector was not reached") from exc
        except (httpx2.HTTPStatusError, httpx2.RequestError, ValueError, KeyError, TypeError) as exc:
            raise ZoweMCPError("unknown", "z/OS connector gave no answer to an order") from exc

    def _post(self, payload: dict, timeout_s: float | None = None, longer: float = 0.0) -> dict:
        headers = self._headers()
        try:
            resp = self._http().post(
                f"{self._base_url}{_MCP_PATH}", json=payload, headers=headers,
                timeout=self._wait(self._timeout if timeout_s is None else min(self._timeout + longer, timeout_s)),
            )
            if resp.status_code in (401, 403):
                raise ZoweMCPError("unauthorized", "live state authentication failed")
            resp.raise_for_status()
            data = resp.json()
        except ZoweMCPError:
            raise
        except httpx2.ReadTimeout as exc:
            # The request was sent and no answer came in time: the bridge's own word for it.
            raise ZoweMCPError(*_BRIDGE_ERROR_MAP["timeout"], away=True) from exc
        except (httpx2.HTTPStatusError, httpx2.RequestError, ValueError) as exc:
            away = exc.response.status_code >= 500 if isinstance(exc, httpx2.HTTPStatusError) else isinstance(exc, httpx2.RequestError)
            raise ZoweMCPError("upstream_error", "live state request failed", away=away) from exc
        if not isinstance(data, dict) or "result" not in data:
            raise ZoweMCPError("upstream_error", "live state request failed")
        return data["result"]

    def list_tools(self, timeout_s: float | None = None) -> list[str]:
        """Server-registered tool names (startup allowlist assertion input)."""
        result = self._post(
            {"jsonrpc": "2.0", "id": next(self._ids), "method": "tools/list", "params": {}}, timeout_s
        )
        tools = result.get("tools")
        if not isinstance(tools, list):
            raise ZoweMCPError("upstream_error", "live state request failed")
        names = [t.get("name") for t in tools if isinstance(t, dict)]
        return [n for n in names if isinstance(n, str)]

    def call_tool(
        self, name: str, arguments: dict[str, str], timeout_s: float | None = None,
        *, caller: str | None = None, system: str | None = None, further: bool = False, rows: bool = False,
    ) -> dict:
        """One allowlisted tool call; isError and transport failures raise ZoweMCPError.
        `timeout_s` can only shorten the configured timeout. `caller` is the audit tag the
        bridge counts refused names by, sent only while it has no list of names of its own;
        `system` the one the call is for, which the bridge refuses when it does not speak for it;
        `further` marks a look that nobody asked for there; `rows` asks for what was read as data
        too, as `data` of the structured content."""
        if name not in ALLOWLIST:
            raise ZoweMCPError("invalid_request", "tool is not allowlisted")
        params: dict[str, object] = {"name": name, "arguments": arguments}
        meta: dict[str, object] = {key: value for key, value in (
            ("rosetta/audit-tag", caller), ("rosetta/system", system), ("rosetta/further", further), ("rosetta/rows", rows)) if value}
        # A request for C is worked on by the decompiler behind the connector, which is told how long somebody waits.
        longer = wait_s(arguments) if name == PROGRAM_TOOL else 0.0
        if longer:
            timeout_s = min(self._timeout + longer, math.inf if timeout_s is None else timeout_s)
            meta["rosetta/within-s"] = max(1, int(timeout_s))
        if meta:
            params["_meta"] = meta
        result = self._post(
            {"jsonrpc": "2.0", "id": next(self._ids), "method": "tools/call", "params": params},
            timeout_s, longer,
        )
        note_parts(result)
        if not isinstance(result, dict) or not isinstance(result.get("content"), list):
            raise ZoweMCPError("upstream_error", "live state request failed")
        if result.get("isError"):
            code, message = _classify_tool_error(result["content"])
            raise ZoweMCPError(code, message)
        return result

    def close(self) -> None:
        if self._client is not None and hasattr(self._client, "close"):
            self._client.close()


class SystemsZoweMCP:
    """The clients of several connectors as one: the system a call is for, by its name in the file, says which
    connector gets it, and the connector gets the system alone. Each connector has its own HTTP client, token
    and timeout, so one that hangs or refuses holds up no call to another."""

    def __init__(self, systems: ZosSystems, clients: Mapping[str, HttpZoweMCP],
                 count: Callable[[str, str], None] = lambda connector, outcome: None) -> None:
        self._systems, self._clients, self._count = systems, clients, count
        self._listed: list[str] | None = None
        self._said: set[str] = set()  # the connectors of which the log says that they gave no list

    def list_tools(self) -> list[str]:
        """The tools that every connector which answers registers, asked once for the life of the
        process and of all at the same time. One that gives no answer is logged by its id and left out:
        it is read again as soon as it answers a call. None that answers raises a fault, of one that may answer later if there is one. The readers of
        programs and Java classes are a connector's own: listed when the site switched them on for any of them."""
        if self._listed is not None:
            return self._listed
        fault: ZoweMCPError | None = None
        found: list[list[str]] = []
        with ThreadPoolExecutor(len(self._clients)) as pool:
            asked = {name: pool.submit(client.list_tools, START_TIMEOUT_S) for name, client in self._clients.items()}
        for name, answer in asked.items():
            try:
                if not (tools := answer.result()):
                    raise ZoweMCPError("no_tools", "z/OS connector lists no tool yet", away=True)
                found.append(tools)
            except ZoweMCPError as exc:
                fault = exc if fault is None or exc.away else fault
                if name not in self._said:
                    log.warning(json_log("lifespan", "zos_connector_unreachable", connector=name, error=exc.code))
                self._said.add(name)
        if not found:
            raise fault or ZoweMCPError("upstream_error", "live state request failed")
        self._listed = [tool for tool in found[0] if tool not in (PROGRAM_TOOL, JAVA_TOOL, MAP_TOOL) and all(tool in tools for tools in found)]
        self._listed += [tool for tool, there in ((PROGRAM_TOOL, self._systems.programs_read), (JAVA_TOOL, self._systems.java_read),
                                                  (MAP_TOOL, self._systems.maps_read)) if there]
        return self._listed

    def call_tool(
        self, name: str, arguments: dict[str, str], timeout_s: float | None = None,
        *, caller: str | None = None, system: str | None = None, further: bool = False, rows: bool = False,
    ) -> dict:
        connector = self._systems.connector_of(system or "")
        if connector is None:
            raise ZoweMCPError("invalid_request", "no z/OS connector speaks for this system")
        if name == PROGRAM_TOOL and not connector.program_reader:
            raise ZoweMCPError("programs_not_read", "z/OS connector reads no programs")
        if name == JAVA_TOOL and not connector.java_reader:
            raise ZoweMCPError("java_not_read", "z/OS connector reads no Java classes")
        if name == MAP_TOOL and not (connector.program_reader and connector.program_map):
            raise ZoweMCPError("no_program_map", "z/OS connector gives no call maps")
        outcome = "upstream_error"
        try:
            result = self._clients[connector.id].call_tool(
                name, arguments, timeout_s, caller=caller, system=bare(system or ""), further=further, rows=rows)
            outcome = "complete"
            return result
        except ZoweMCPError as exc:
            outcome = exc.code
            raise
        finally:
            self._count(connector.id, outcome)

    def order_job(self, system: str, request: Mapping[str, object], within_s: float) -> dict:
        """An order for the one system on which a connector runs jobs (`Connector.jobs`), and for no other of its systems."""
        connector = self._systems.connector_of(system)
        if connector is None or connector.jobs is None or connector.jobs.system != bare(system):
            raise ZoweMCPError("not_sent", "no z/OS connector runs jobs on this system")
        outcome = "upstream_error"
        try:
            reply = self._clients[connector.id].order_job(bare(system), request, within_s)
            outcome = "complete"
            return reply
        finally:
            self._count(connector.id, outcome)

    def close(self) -> None:
        for client in self._clients.values():
            client.close()


def build_zowe_mcp(
    settings: Settings, client: httpx2.Client | None = None,
) -> HttpZoweMCP | SystemsZoweMCP | None:
    """Single dispatch point for zowe flags: off -> None; on without a base URL raises. With several
    systems (ZOS_SYSTEMS) each connector gets a client and a token of its own."""
    if not settings.zowe_mcp_enabled:
        return None
    systems = settings.several_systems()
    if systems is not None:
        # Here: metrics imports the answer path, which imports this module.
        from rosetta.agent.metrics import record_zos_call

        clients = {}
        for one in systems.connectors:
            token = os.environ.get(one.token_variable, "").strip()
            if not token:
                raise RuntimeError(f"ZOS_SYSTEMS names the connector {one.id}, and {one.token_variable} is unset")
            clients[one.id] = HttpZoweMCP(settings.model_copy(update={
                "zowe_mcp_base_url": one.url, "zowe_mcp_auth_token": token}), client)
        return SystemsZoweMCP(systems, clients, record_zos_call)
    if not settings.zowe_mcp_base_url:
        raise RuntimeError(
            "ZOWE_MCP_ENABLED is true but ZOWE_MCP_BASE_URL is unset. "
            "Point it at the bridge sidecar, or disable the flag."
        )
    return HttpZoweMCP(settings, client)


def probe_zowe_mcp(zowe_mcp: HttpZoweMCP | SystemsZoweMCP) -> str | None:
    """Startup tools/list check: None when tools exist and all are allowlisted, else a warning.
    Warn-only: live state is opt-in, so a bad bridge must not stop the agent listening."""
    try:
        names = zowe_mcp.list_tools()
    except Exception as exc:  # noqa: BLE001
        return error_type(exc)
    extras = [n for n in names if n not in ALLOWLIST]
    if extras:
        return f"bridge registers non-allowlisted tools: {sorted(extras)}"
    if not names:
        return "bridge registered zero tools"
    return None
