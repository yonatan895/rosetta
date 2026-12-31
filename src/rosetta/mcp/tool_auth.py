"""Who may call a gateway (contract: docs/team-tools.md): the agent alone, by one shared secret.

Which user a call is for, and whether that user may use the source, the agent decides before it
calls (docs/agent.md#tool-groups); the gateway is told who by the audit tag."""

from __future__ import annotations

import hmac
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, MutableMapping
from dataclasses import dataclass
from typing import Any, Final

UNAUTHENTICATED: Final = "unauthenticated"
_REFUSAL: Final = json.dumps({"code": UNAUTHENTICATED, "message": "authentication is required"}).encode()
_SCOPE_KEY: Final = "tool_auth.principal"
_OPENWEBUI_PREFIX: Final = b"x-openwebui-"
SERVICE_SUB_PREFIX: Final = "service:"

ASGIApp = Callable[
    [MutableMapping[str, Any], Callable[[], Awaitable[Any]], Callable[[Any], Awaitable[None]]],
    Awaitable[None],
]

log = logging.getLogger("tool_auth")


class AuthError(Exception):
    """A request without a verified caller."""


@dataclass(frozen=True)
class Principal:
    """A verified caller."""

    sub: str


def principal_from_scope(scope: MutableMapping[str, Any]) -> Principal:
    """The Principal `AgentCallerMiddleware` verified for this request. Raises
    AuthError when absent, so an app mounted without the middleware (or on an
    exempt path) can never act for an anonymous caller."""
    principal = scope.get(_SCOPE_KEY)
    if not isinstance(principal, Principal):
        raise AuthError(UNAUTHENTICATED)
    return principal


def _bearer(headers: Iterable[tuple[bytes, bytes]]) -> str | None:
    values = [value for name, value in headers if name.lower() == b"authorization"]
    if len(values) != 1:
        return None
    scheme, _, token = values[0].decode("latin-1").strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token or " " in token:
        return None
    return token


def _log_decision(gateway: str, sub: str | None, decision: str) -> None:
    level = logging.INFO if decision == "allow" else logging.WARNING
    log.log(level, json.dumps({"action": "tool_auth", "gateway": gateway, "sub": sub, "decision": decision}))


async def _refuse(kind: str, send: Callable[[Any], Awaitable[None]], *, presented: bool) -> None:
    if kind != "http":
        await send({"type": "websocket.close", "code": 1008})
        return
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(_REFUSAL)).encode()),
               (b"www-authenticate", b'Bearer error="invalid_token"' if presented else b"Bearer")]
    await send({"type": "http.response.start", "status": 401, "headers": headers})
    await send({"type": "http.response.body", "body": _REFUSAL})


AUDIT_TAG_HEADER: Final = b"x-rag-audit-tag"
AUDIT_TAG_SCOPE_KEY: Final = "tool_auth.audit_tag"
_AUDIT_TAG_RE: Final = re.compile(rb"[0-9a-f]{64}")


def audit_tag_from_scope(scope: MutableMapping[str, Any]) -> str | None:
    """The audit tag `AgentCallerMiddleware` admitted for this request, None when the agent sent
    none: a tag is never read from a header past that middleware."""
    tag = scope.get(AUDIT_TAG_SCOPE_KEY)
    return tag if isinstance(tag, str) else None


# How long the agent still waits for its answer, in milliseconds.
TIME_LEFT_HEADER: Final = b"x-rag-time-left-ms"
TIME_LEFT_SCOPE_KEY: Final = "tool_auth.time_left_s"
_TIME_LEFT_RE: Final = re.compile(rb"[1-9][0-9]{0,6}")


def time_left_from_scope(scope: MutableMapping[str, Any]) -> float | None:
    """The seconds `AgentCallerMiddleware` read for this request, None when the agent stated
    none or not one plain number."""
    left = scope.get(TIME_LEFT_SCOPE_KEY)
    return left if isinstance(left, float) else None


# The agent's mark on a search of an investigation (ADR-0015 D10, amendment accepted 2026-12-24). It
# can only lower what the call may take, so it needs no proof: any value counts.
INVESTIGATION_HEADER: Final = b"x-rag-investigation"
INVESTIGATION_SCOPE_KEY: Final = "tool_auth.investigation"


def investigation_from_scope(scope: MutableMapping[str, Any]) -> bool:
    """Whether `AgentCallerMiddleware` read the mark on this request."""
    return scope.get(INVESTIGATION_SCOPE_KEY) is True


# Its mark on a search for a tool that the site made (ADR-0036). It too can only lower what the call may take.
SITE_TOOL_HEADER: Final = b"x-rag-site-tool"
SITE_TOOL_SCOPE_KEY: Final = "tool_auth.site_tool"


def site_tool_from_scope(scope: MutableMapping[str, Any]) -> bool:
    """Whether `AgentCallerMiddleware` read that mark on this request."""
    return scope.get(SITE_TOOL_SCOPE_KEY) is True


# What only the agent says about a call: read here and forwarded to no app as a header.
_AGENT_HEADERS: Final = frozenset({AUDIT_TAG_HEADER, TIME_LEFT_HEADER, INVESTIGATION_HEADER, SITE_TOOL_HEADER})


class AgentCallerMiddleware:
    """The one check in front of a gateway (ADR-0017 D4). A request whose single bearer token equals
    the agent's secret, compared in constant time, is the caller `service:<caller>`; any other is
    refused here, whatever else it says about itself. An audit tag (`X-Rag-Audit-Tag`, 64 lower-case
    hex) must be exactly one well-formed value, else the request is refused too; the app reads it from
    the scope to attribute the call and refuses a tool call without one. The time the agent still
    waits (`X-Rag-Time-Left-Ms`) and its marks on a search of an investigation
    (`X-Rag-Investigation`) and for a tool of the site (`X-Rag-Site-Tool`) go to the scope too. None of these headers and no `X-OpenWebUI-*` header
    reaches the app. `exempt_paths` skip the check and get no Principal."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        gateway: str,
        secret: str,
        caller: str,
        exempt_paths: frozenset[str] = frozenset(),
    ) -> None:
        if not isinstance(secret, str) or len(secret.strip()) < 32 or secret != secret.strip():
            raise ValueError("the agent secret must be at least 32 characters, without surrounding space")
        for name, value in (("gateway", gateway), ("caller", caller)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        self.app = app
        self.gateway = gateway
        self._secret = secret.encode("utf-8")
        self.principal = Principal(sub=SERVICE_SUB_PREFIX + caller)
        self.exempt_paths = exempt_paths

    def __repr__(self) -> str:  # never the secret
        return f"AgentCallerMiddleware(gateway={self.gateway!r}, sub={self.principal.sub!r})"

    async def __call__(
        self,
        scope: MutableMapping[str, Any],
        receive: Callable[[], Awaitable[Any]],
        send: Callable[[Any], Awaitable[None]],
    ) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            await self.app(scope, receive, send)
            return
        headers = list(scope.get("headers", ()))
        forwarded = [
            (n, v) for n, v in headers
            if not n.lower().startswith(_OPENWEBUI_PREFIX)
            and n.lower() not in _AGENT_HEADERS
        ]
        if kind == "http" and scope.get("path") in self.exempt_paths:
            await self.app({**scope, "headers": forwarded}, receive, send)
            return
        token = _bearer(headers)
        if token is None or not hmac.compare_digest(token.encode("utf-8"), self._secret):
            _log_decision(self.gateway, None, UNAUTHENTICATED)
            await _refuse(kind, send, presented=token is not None)
            return
        tags = [value for name, value in headers if name.lower() == AUDIT_TAG_HEADER]
        if len(tags) > 1 or (tags and _AUDIT_TAG_RE.fullmatch(tags[0]) is None):
            _log_decision(self.gateway, self.principal.sub, UNAUTHENTICATED)
            await _refuse(kind, send, presented=True)
            return
        _log_decision(self.gateway, self.principal.sub, "allow")
        left = [value for name, value in headers if name.lower() == TIME_LEFT_HEADER]
        stated = len(left) == 1 and _TIME_LEFT_RE.fullmatch(left[0]) is not None
        await self.app(
            {**scope, "headers": forwarded, _SCOPE_KEY: self.principal,
             AUDIT_TAG_SCOPE_KEY: tags[0].decode("ascii") if tags else None,
             TIME_LEFT_SCOPE_KEY: int(left[0]) / 1000 if stated else None,
             INVESTIGATION_SCOPE_KEY: any(name.lower() == INVESTIGATION_HEADER for name, _ in headers),
             SITE_TOOL_SCOPE_KEY: any(name.lower() == SITE_TOOL_HEADER for name, _ in headers)},
            receive, send,
        )
