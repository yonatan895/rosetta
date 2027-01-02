# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Which Open WebUI groups the user behind a request is in (docs/agent.md#user-groups).

The docs Pipe reads them from Open WebUI's group table for the user the server signed in, and
states them in one header signed with a key only the Pipe and the agent hold. The signature covers
the route, the audit tag, the exact body, a time and a nonce, so it serves one request. This module checks it and
decides nothing: a consumer looks the names up in the operator's configuration.

Everything but a proven statement is no groups. The cause is one fixed word; a group name is never
logged. What is proven is that the Pipe read these groups for this request, not that the identity
provider says so today: who can change that table is ADR-0017's group-statement amendment."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Final

from rosetta.agent.live_state import AUDIT_TAG_HEADER, usable_pipe_secret

HEADER: Final = b"x-rosetta-groups"
VERSION: Final = "v1"
# The Pipe's longest header: with every other header of its request it stays under the 16 KiB the
# HTTP server takes. A longer list is stated as too long, never cut.
HEADER_MAX: Final = 8192
# How far the stated time may lie before or after the request's arrival on this pod's clock.
CLOCK_TOLERANCE_S: Final = 60.0
# How long after its arrival a request may still be checked (it can wait for a slot first), and so
# how long past its window a used statement is remembered.
CHECK_WITHIN_S: Final = 600.0
# Used statements remembered at once. Only the Pipe's own signed ones enter; when full, new ones are
# refused and none is forgotten early.
USED_MAX: Final = 20_000
# What the Pipe may state in place of a list.
_STATED_CAUSES: Final = frozenset({"lookup_failed", "ambiguous_name", "too_long"})


def statement(key: bytes, groups: Iterable[str], path: str, body: bytes, *, audit_tag: str = "") -> str:
    """The header for one request of a process that holds the key, as the docs Pipe writes it for a user."""
    stated = base64.urlsafe_b64encode(json.dumps({"groups": sorted(groups)}).encode()).decode("ascii")
    stamp, nonce = str(int(time.time())), secrets.token_hex(16)
    signed = signature(key, stamp, nonce, path, audit_tag, hashlib.sha256(body).hexdigest(), stated)
    return f"{VERSION}.{stamp}.{nonce}.{stated}.{signed}"


@dataclass(frozen=True)
class UserGroups:
    """The proven group names; else none, and `cause` says why in one fixed word. True only with a
    name, so `if user_groups` never passes for a user in no group."""

    names: frozenset[str] = frozenset()
    cause: str | None = None

    def __bool__(self) -> bool:
        return bool(self.names)


def signature(
    key: bytes, stamp: str, nonce: str, path: str, audit_tag: str, body_sha256: str, statement: str
) -> str:
    """HMAC-SHA256 over every part, one per line; no part can hold a line end. The audit tag is ""
    on a call without one."""
    text = f"{VERSION}\n{stamp}\n{nonce}\n{path}\n{audit_tag}\n{body_sha256}\n{statement}"
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).hexdigest()


class GroupStatements:
    """Checks the statements of one process: the keys it takes and the statements already used.

    `previous` is the key being replaced, so the agent can restart before Open WebUI does."""

    def __init__(
        self, key: str | None, previous: str | None = None, *, clock: Callable[[], float] = time.time
    ) -> None:
        self._keys = tuple(k for k in (usable_pipe_secret(key), usable_pipe_secret(previous)) if k)
        self._clock = clock
        self._lock = threading.Lock()
        self._used: dict[str, float] = {}  # signature -> when it can be forgotten

    def of(
        self, headers: Iterable[tuple[bytes, bytes]], path: str, body: bytes | bytearray,
        *, waited_s: float = 0.0,
    ) -> UserGroups:
        """The groups stated for the request with this path and body, which arrived `waited_s` ago."""
        if not self._keys:
            return UserGroups(cause="not_configured")
        sent = [(name.lower(), value) for name, value in headers]
        values = [value for name, value in sent if name == HEADER]
        if not values:
            return UserGroups(cause="absent")
        if len(values) != 1 or len(values[0]) > HEADER_MAX:
            return UserGroups(cause="malformed")
        parts = values[0].decode("latin-1").split(".")
        if len(parts) != 5 or parts[0] != VERSION:
            return UserGroups(cause="malformed")
        _, stamp, nonce, statement, presented = parts
        tag = b",".join(value for name, value in sent if name == AUDIT_TAG_HEADER).decode("latin-1")
        digest = hashlib.sha256(body).hexdigest()
        # Every key is compared (no early exit), before any part is read.
        matches = [hmac.compare_digest(
            signature(key, stamp, nonce, path, tag, digest, statement).encode(), presented.encode("latin-1"))
            for key in self._keys]
        if not any(matches):
            return UserGroups(cause="signature")
        return self._signed(stamp, statement, presented, waited_s)

    def _signed(self, stamp: str, statement: str, mac: str, waited_s: float) -> UserGroups:
        try:
            stated_at = float(int(stamp))
            stated = json.loads(base64.urlsafe_b64decode(statement))
            cause, names = stated.get("cause"), stated.get("groups")
        except (ValueError, AttributeError):
            return UserGroups(cause="malformed")
        now = self._clock()
        if waited_s > CHECK_WITHIN_S:
            return UserGroups(cause="late")
        if abs(now - waited_s - stated_at) > CLOCK_TOLERANCE_S:
            return UserGroups(cause="clock")
        with self._lock:
            self._used = {used: until for used, until in self._used.items() if until >= now}
            if mac in self._used:
                return UserGroups(cause="used")
            if len(self._used) >= USED_MAX:
                return UserGroups(cause="store_full")
            self._used[mac] = stated_at + CLOCK_TOLERANCE_S + CHECK_WITHIN_S
        if cause is not None:
            return UserGroups(cause=cause if cause in _STATED_CAUSES else "malformed")
        if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
            return UserGroups(cause="malformed")
        return UserGroups(frozenset(names))
