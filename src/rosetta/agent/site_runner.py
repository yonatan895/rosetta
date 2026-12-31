# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The agent's client of the runner of the site's tools (ADR-0036; site_tools/service.py), and the one place that knows which there are.

The list is asked for in a task of its own, so that nothing waits for it, not even the start. The runner is not trusted: each form is
read here again by the contract, and an answer that is late, too long, of another contract or not in the form is an empty list. A
log line has counts and fixed words, never a word of a tool."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, Final

import httpx2

from rosetta.agent.site_tool import SiteTool
from rosetta.logs import json_log
from rosetta.site_tools import contract

log = logging.getLogger("agent")

ASK_EVERY_S: Final = 30.0
LIST_TIMEOUT_S: Final = 45.0  # reading twenty new tools takes the runner some seconds
CONNECT_TIMEOUT_S: Final = 5.0
LIST_MAX: Final = 4 << 20
OUTCOME_MAX: Final = 1 << 20
_VERSION: Final = re.compile(r"[0-9a-f]{12}")
# What the runner says with a status other than 200, as a code of `site_tool.SiteToolObservation`.
_CODES: Final[Mapping[str, str]] = MappingProxyType({"busy": "busy", "not_offered": "gone", "other_version": "gone"})


class RunnerError(Exception):
    """No outcome; `code` is one of the observation's."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def tools_of(listing: object) -> dict[str, SiteTool]:
    """The tools of a list, each by its name: none at all where the list is not one of this contract."""
    given = listing.get("tools") if isinstance(listing, dict) and listing.get("contract") == contract.CONTRACT else None
    if not isinstance(given, list) or len(given) > contract.TOOLS_MAX:
        raise RunnerError("bad_answer")
    found: dict[str, SiteTool] = {}
    for one in given:
        if not isinstance(one, dict) or not isinstance(version := one.get("version"), str) or not _VERSION.fullmatch(version):
            continue
        form, problems = contract.tool_form(json.dumps({"contract": contract.CONTRACT, **{key: value for key, value in one.items() if key != "version"}}))
        if not problems and form["name"] not in found:
            found[form["name"]] = SiteTool(MappingProxyType(form), version)
    return found


class SiteRunner:
    def __init__(self, url: str, *, transport: httpx2.AsyncBaseTransport | None = None) -> None:
        self._url, self._transport = url.rstrip("/"), transport
        self.tools: Mapping[str, SiteTool] = MappingProxyType({})  # replaced and never changed

    async def keep(self) -> None:
        """Ask for the list again and again, for as long as the process runs."""
        said = ""
        while True:
            fault, tools = "", {}
            try:
                listing = await self._ask("GET", "/v1/tools", None, LIST_TIMEOUT_S, LIST_MAX)
                tools = await asyncio.to_thread(tools_of, listing)
            except RunnerError as error:
                fault = error.code
            except Exception as error:  # noqa: BLE001 — whatever it is, there are no tools of the site now and all else goes on
                fault = type(error).__name__
            self.tools = MappingProxyType(tools)
            if (now := json.dumps([fault, sorted((one.name, one.version) for one in tools.values())])) != said:
                said = now
                log.info(json_log("site_tools", "listed", tools=len(tools), **({"fault": fault} if fault else {})))
            await asyncio.sleep(ASK_EVERY_S)

    async def run(self, tool: SiteTool, arguments: Mapping[str, Any], made: Sequence[Mapping[str, Any]], now: str, timeout_s: float) -> Any:
        """One run of this version with the reads made so far. What comes back is still to be checked."""
        return await self._ask("POST", "/v1/run", {
            "tool": tool.name, "version": tool.version, "arguments": arguments, "made": made, "now": now}, timeout_s, OUTCOME_MAX)

    async def draft(self, name: str, files: Sequence[str], call: Mapping[str, Any] | None = None, timeout_s: float = LIST_TIMEOUT_S) -> Any:
        """The form of a draft (site_drafts.py) or what is wrong with it; with `call` one run of it, as `run` gives one."""
        return await self._ask("POST", "/v1/draft", {"folder": name, "files": files, **(call or {})}, timeout_s, OUTCOME_MAX)

    @staticmethod
    def tool_of(form: object) -> SiteTool | None:
        """One tool as a list would have it, by the same rules."""
        return next(iter(tools_of({"contract": contract.CONTRACT, "tools": [form]}).values()), None)

    async def _ask(self, method: str, path: str, body: Mapping[str, Any] | None, timeout_s: float, most: int) -> Any:
        limits = httpx2.Timeout(timeout_s, connect=min(CONNECT_TIMEOUT_S, timeout_s))
        content = None if body is None else await asyncio.to_thread(lambda: json.dumps(body, ensure_ascii=False).encode("utf-8", "replace"))
        answer = bytearray()
        try:
            async with asyncio.timeout(timeout_s):  # also of an answer that comes in drops
                async with httpx2.AsyncClient(transport=self._transport, timeout=limits, follow_redirects=False, trust_env=False) as client, client.stream(
                        method, self._url + path, content=content, headers={"Content-Type": "application/json", "Accept-Encoding": "identity"}) as reply:
                    async for part in reply.aiter_bytes():
                        answer += part
                        if len(answer) > most:
                            raise RunnerError("bad_answer")
                    status = reply.status_code
        except (TimeoutError, httpx2.HTTPError):
            raise RunnerError("away") from None
        try:
            told = await asyncio.to_thread(json.loads, bytes(answer))
        except (ValueError, RecursionError):
            told = None
        if status != 200:
            code = told.get("code") if isinstance(told, dict) else None
            raise RunnerError(_CODES.get(code, "away") if isinstance(code, str) else "away")
        if told is None:
            raise RunnerError("bad_answer")
        return told
