# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The agent's one client of a gateway (ADR-0017 D4): the network path of the tool-research Splunk
searches and GitLab reads, kept apart from the stage (`answer_tools`), which never holds a client.
`splunk_gateway` and `gitlab_gateway` name the codes each may answer with."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, ClassVar, Final

import httpx2

from rosetta.agent.turn_record import note_parts

AUDIT_TAG_HEADER: Final = "X-Rag-Audit-Tag"
# The longest wait for a connection to the gateway, which is on the cluster's own network.
CONNECT_TIMEOUT_S: Final = 5.0
# How long this client still waits: the gateway fits its queue and the call into it.
TIME_LEFT_HEADER: Final = "X-Rag-Time-Left-Ms"
# A search of an investigation: the Splunk gateway leaves one place free beside it (ADR-0015 D10).
INVESTIGATION_HEADER: Final = "X-Rag-Investigation"
# A search for a tool that the site made: such calls have half of the further searches (ADR-0036).
SITE_TOOL_HEADER: Final = "X-Rag-Site-Tool"


class GatewayCallError(Exception):
    """A failed gateway call: a stable code only, never upstream text. `away` says that no server answered, or only
    with a fault of its own (5xx), so the same call may succeed later."""

    def __init__(self, code: str, *, away: bool = False) -> None:
        super().__init__(code)
        self.code, self.away = code, away


class GatewayClient:
    """JSON-RPC over one POST per call, with the agent's own bearer secret and the user's audit
    tag on every tool call. The secret is never logged or shown (no repr of it)."""

    CODES: ClassVar[frozenset[str]]

    def __init__(self, url: str, secret: str, *, transport: httpx2.AsyncBaseTransport | None = None) -> None:
        self._url = url.rstrip("/") + "/mcp"
        self._secret = secret.strip()
        self._transport = transport
        self._ids = 0

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    async def _rpc(
        self, method: str, params: Mapping[str, Any], tag: str | None, timeout_s: float,
        investigation: bool = False, site_tool: bool = False,
    ) -> Any:
        self._ids += 1
        headers = {"Authorization": f"Bearer {self._secret}", "Accept": "application/json"}
        if tag is not None:
            headers[AUDIT_TAG_HEADER] = tag
            headers[TIME_LEFT_HEADER] = str(max(1, int(timeout_s * 1000)))
        if investigation:
            headers[INVESTIGATION_HEADER] = "1"
        if site_tool:
            headers[SITE_TOOL_HEADER] = "1"
        payload = {"jsonrpc": "2.0", "id": self._ids, "method": method, "params": dict(params)}
        try:
            limits = httpx2.Timeout(timeout_s, connect=min(CONNECT_TIMEOUT_S, timeout_s))
            async with httpx2.AsyncClient(transport=self._transport, timeout=limits,
                                          follow_redirects=False, trust_env=False) as client:
                reply = await client.post(self._url, json=payload, headers=headers)
        except httpx2.ConnectTimeout:  # no connection was made, so nothing was asked of the source
            raise GatewayCallError("upstream_error", away=True) from None
        except httpx2.TimeoutException:
            raise GatewayCallError("timeout", away=True) from None
        except httpx2.HTTPError:
            raise GatewayCallError("upstream_error", away=True) from None
        if reply.status_code in (401, 403):
            raise GatewayCallError("unauthorized")
        if reply.status_code >= 500:
            raise GatewayCallError("upstream_error", away=True)
        try:
            doc = reply.json()
        except ValueError:
            raise GatewayCallError("upstream_error") from None
        if reply.status_code != 200 or not isinstance(doc, dict) or "result" not in doc:
            raise GatewayCallError("upstream_error")
        return doc["result"]

    async def listing(self, timeout_s: float = 10.0) -> dict[str, Mapping[str, Any]]:
        """The gateway's tools for this caller, name to its whole entry (description, input
        schema and, for a Splunk site template, `_meta`)."""
        result = await self._rpc("tools/list", {}, None, timeout_s)
        tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(tools, list):
            raise GatewayCallError("upstream_error")
        return {t["name"]: t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)}

    async def list_tools(self, timeout_s: float = 10.0) -> dict[str, Mapping[str, Any]]:
        """The gateway's tools for this caller, name to input schema."""
        return {name: entry.get("inputSchema") or {} for name, entry in (await self.listing(timeout_s)).items()}

    async def call(
        self, tool: str, arguments: Mapping[str, Any], tag: str, timeout_s: float, *, investigation: bool = False,
        site_tool: bool = False,
    ) -> Mapping[str, Any]:
        """One tool call; an `isError` answer raises its fixed gateway code. `investigation` and
        `site_tool` mark it as a call of one."""
        result = await self._rpc(
            "tools/call", {"name": tool, "arguments": dict(arguments)}, tag, timeout_s, investigation, site_tool)
        note_parts(result)
        if not isinstance(result, dict):
            raise GatewayCallError("upstream_error")
        if result.get("isError"):
            try:
                code = json.loads(result["content"][0]["text"])["code"]
            except (LookupError, TypeError, ValueError, RecursionError):
                code = None
            # upstream_timeout is this client's timeout; upstream_protocol, internal and whatever
            # else this client does not know (another release's word) is upstream_error.
            code = "timeout" if code == "upstream_timeout" else code
            raise GatewayCallError(code if isinstance(code, str) and code in self.CODES else "upstream_error")
        return result
