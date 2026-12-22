# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The caller's model key (docs/agent.md#caller-model-keys): whose key a reasoning-model call carries.

With CALLER_MODEL_KEYS_ENABLED off every call carries the site's LLM_API_KEY, as before. With it
on, each reasoning-model call a request makes (planning, selection, image reads, prompt counts,
the answer) carries the key that request brought: the user's own, else the one of the
user's department from the mounted Secret. The department follows from the user's proven groups
(agent/user_groups.py) and the operator's mapping. The site's key is then never a fallback: the
clients do not hold it.

One slot per HTTP request, bound beside the turn record in a context variable, which tasks and
worker threads copy. The gateway decides what a key may do. A refusal is kept in the slot, so it
ends its own turn's later calls and never touches another caller's. A key is in no message, log
line or repr of this module; the key's class (personal or department) is all that is recorded.

The key travels with each call as its `ModelCredential` (app.model_credential decides it)."""

from __future__ import annotations

import contextvars
import json
import re
from collections.abc import Collection, Iterator, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from rosetta.ports import ModelCredential

if TYPE_CHECKING:
    from rosetta.config import Settings

KEY_HEADER: Final = b"x-model-key"
# Set by the TLS listener itself (agent/serve.py). Never the scope's scheme: a forwarded-protocol
# header can set that one.
TLS_SCOPE_KEY: Final = "rosetta.tls_listener"
# Checked before a header is built: the HTTP library's own error would quote an illegal value.
_KEY_RE = re.compile(r"[A-Za-z0-9._~+/=-]{16,512}")

Source = Literal["personal", "department"]


class ModelKeyRefused(Exception):
    """A reasoning-model call its caller's key does not cover: a fixed code and message.

    Derived from Exception alone, so no transport or parse handler takes it for a fault to
    retry or to answer with a second request."""

    def __init__(self, status: int, code: str, message: str, reason: str = "") -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message
        self.reason = reason  # a fixed word for the server log


def _missing() -> ModelKeyRefused:
    return ModelKeyRefused(401, "model_key_missing", "a model key is required on this deployment")


def _insecure() -> ModelKeyRefused:
    return ModelKeyRefused(400, "model_key_insecure", "a model key is accepted over TLS only")


def _rejected(reason: str = "") -> ModelKeyRefused:
    return ModelKeyRefused(401, "model_key_rejected", "the model key was not accepted", reason)


def _department_unavailable(reason: str) -> ModelKeyRefused:
    return ModelKeyRefused(
        403, "department_key_unavailable", "the department model key is not available", reason)


@dataclass(frozen=True)
class _Credential:
    source: Source
    key: str | None = field(repr=False)


class _Slot:
    """One request's key: what it brought, what that resolved to, and the refusal that ends it."""

    __slots__ = ("_brought", "_tls", "credential", "refused")

    def __init__(self, brought: list[bytes], tls: bool) -> None:
        self._brought = brought
        self._tls = tls
        self.credential: _Credential | None = None
        self.refused: ModelKeyRefused | None = None

    def resolve(self, settings: Settings, groups: Collection[str]) -> _Credential:
        if self.refused is not None:
            raise self.refused
        if self.credential is None:
            try:
                self.credential = self._resolve(settings, groups)
            except ModelKeyRefused as exc:
                self.refused = exc
                raise
        return self.credential

    def _resolve(self, settings: Settings, groups: Collection[str]) -> _Credential:
        brought, self._brought = self._brought, []
        # The first mapped group decides, whatever its entry holds: a wrong entry is reported and
        # not hidden behind the next one.
        entry = next((entry for group, entry in settings.department_key_entries() if group in groups), None)
        if not brought and entry is None:
            raise _missing()
        if not self._tls:
            raise _insecure()
        if brought:
            key = _usable_key(brought[0]) if len(brought) == 1 else None
            if key is None:
                raise _rejected("malformed")
            return _Credential("personal", key)
        assert entry is not None
        return _Credential("department", _department_key(settings, entry))


_SLOT: contextvars.ContextVar[_Slot | None] = contextvars.ContextVar(
    "rosetta_model_key", default=None)


def _usable_key(raw: bytes) -> str | None:
    text = raw.decode("latin-1").strip()
    return text if _KEY_RE.fullmatch(text) else None


def _department_key(settings: Settings, entry: str) -> str:
    """The mounted key of one mapped entry. Read for each request, so a key the operator replaces is
    used without a restart once the kubelet has refreshed the mount."""
    try:
        raw = (Path(settings.department_keys_path) / entry).read_bytes()
    except OSError:
        raw = b""
    key = _usable_key(raw)
    if key is None:
        raise _department_unavailable("no_usable_entry")
    return key


@contextmanager
def bound(scope: MutableMapping[str, Any]) -> Iterator[None]:
    """Bind this request's slot and take the key header out of its scope, so nothing that reads
    the request's headers later can see it."""
    brought = [value for name, value in scope["headers"] if name.lower() == KEY_HEADER]
    scope["headers"] = [pair for pair in scope["headers"] if pair[0].lower() != KEY_HEADER]
    token = _SLOT.set(_Slot(brought, scope.get(TLS_SCOPE_KEY) is True))
    try:
        yield
    finally:
        _SLOT.reset(token)


def client_settings(settings: Settings) -> Settings:
    """The Settings a reasoning-model client is built from: without the site's key while each caller
    brings one, so a call that lost its credential is refused and never made as the site."""
    return settings.model_copy(update={"llm_api_key": None}) if settings.caller_model_keys_enabled else settings


def cookie_jar(settings: Settings) -> CookieJar | None:
    """The cookies of an HTTP client that callers share: with the switch on a jar that takes none, so
    what the gateway sets on one caller's call is on no other's. None is the client's own jar."""
    return CookieJar(DefaultCookiePolicy(allowed_domains=[])) if settings.caller_model_keys_enabled else None


def credential(settings: Settings, groups: Collection[str]) -> ModelCredential:
    """What this request's reasoning-model calls authenticate with, decided once: the agent's own
    key, or with the switch on the caller's. Raises ModelKeyRefused for a request without one."""
    if not settings.caller_model_keys_enabled:
        return ModelCredential(settings.llm_api_key)
    slot = _SLOT.get() or _Slot([], tls=False)
    return ModelCredential((slot.credential or slot.resolve(settings, groups)).key, callers=True)


def still_usable(credential: ModelCredential | None) -> None:
    """Raise the refusal that ended this turn's calls, before one more is sent."""
    if credential is not None and credential.callers and (refused := turn_refusal()) is not None:
        raise refused


def used() -> Source | None:
    """The class of key this request's calls carry; None while the switch is off."""
    slot = _SLOT.get()
    return slot.credential.source if slot is not None and slot.credential is not None else None


def turn_refusal() -> ModelKeyRefused | None:
    """The refusal that ended this request's model calls, for a stage that reports no cause."""
    slot = _SLOT.get()
    return slot.refused if slot is not None else None


def refusal(status: int, body: bytes) -> ModelKeyRefused | None:
    """The gateway's refusal of a caller's key by its error type, whatever the status, else by its
    status; None for any other answer. The gateway's message is never read.

    The type goes first: older LiteLLM releases answer an expired key and a used-up budget with 400,
    the status of a request the deployment got wrong."""
    try:
        error = json.loads(body).get("error")
        kind = str(error.get("type") or "")
    except (ValueError, AttributeError):
        kind = ""
    if kind == "budget_exceeded":
        return ModelKeyRefused(402, "model_key_budget_exceeded", "the model key's budget is used up")
    if kind.endswith("_model_access_denied") or status == 403:
        return ModelKeyRefused(403, "model_key_not_allowed", "the model key may not use this model")
    if kind == "expired_key" or status == 401:
        # The user can replace a personal key and nothing else.
        return _department_unavailable("gateway") if used() == "department" else _rejected("gateway")
    if status == 429:
        return ModelKeyRefused(429, "model_key_rate_limited", "the model key's rate limit was reached")
    return None


def _keep(found: ModelKeyRefused) -> ModelKeyRefused:
    """A rate limit passes; every other refusal ends the turn's later calls without a request."""
    slot = _SLOT.get()
    if slot is not None and found.status != 429:
        slot.refused = found
    return found


async def acheck(response: Any, credential: ModelCredential | None) -> None:
    """Raise the caller's refusal an async client's response states, read before raise_for_status.
    The agent's own key has none: its refusal is the deployment's fault."""
    if credential is not None and credential.callers and response.status_code >= 400:
        found = refusal(response.status_code, await response.aread())
        if found is not None:
            raise _keep(found) from None


def check(response: Any, credential: ModelCredential | None) -> None:
    """`acheck` for a sync client's response."""
    if credential is not None and credential.callers and response.status_code >= 400:
        found = refusal(response.status_code, response.read())
        if found is not None:
            raise _keep(found) from None
