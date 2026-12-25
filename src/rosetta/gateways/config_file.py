"""The configuration file of a team-tool gateway: its fixed errors and every rule of the file that
no gateway owns alone (docs/team-tools.md#gateway-runtime).

The gateways load it at their start (common.py), and on the bastion validate and deploy load it
through scripts/airgap/model_config.py, so one set of rules decides both. For that it runs on
Python 3.9 with the standard library alone; it may import only modules that do too."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Final

# Tool-level failures: fixed text, stable codes. Every gateway's codes live in
# this one table, so codes never collide or drift.
ERRORS: Final[dict[str, str]] = {
    "invalid_arguments": "the tool arguments are not valid",
    "rate_limited": "too many tool calls; try again later",
    "busy": "other tool calls are still running; try again shortly",
    "not_found": "the requested item was not found",
    "upstream_refused": "the backend refused the gateway",
    "upstream_unavailable": "the backend is unavailable",
    "upstream_timeout": "the backend did not answer in time",
    "upstream_too_large": "the backend answer is too large",
    "upstream_error": "the backend could not answer this request",
    "internal": "the tool failed",
    "project_not_allowed": "the project is not available through this gateway",
    "binary_content": "the file is not text",
    "upstream_protocol": "the backend did not answer in the expected protocol",
    "search_refused": "the backend refused or could not finish the search; try a narrower time range",
}


# Why a backend call brought nothing, for the decision log: no connection was made; the backend
# asked for fewer calls (429); it was overloaded (503); Splunk's limit of searches at once, or a
# disk limit, was reached; no answer came in time; a connection broke after the request was sent;
# any other status; an error of the protocol, or of the search itself, in no form known here.
CAUSES: Final = frozenset({
    "not_connected", "rate", "overloaded", "search_quota", "disk_quota", "timeout", "broken",
    "status", "rpc_error", "search_error",
})


class GatewayError(Exception):
    """A refused or failed tool call with a fixed client-facing message. `cause` is the
    operator's finer class of it, one of `CAUSES`, for the decision log only. `after_s` is how
    long after the request a refusal, or the failure to connect, came."""

    def __init__(self, code: str, cause: str | None = None, retry_after_s: float | None = None) -> None:
        if code not in ERRORS or (cause is not None and cause not in CAUSES):
            raise ValueError("unknown gateway error code")
        super().__init__(code)
        self.code = code
        self.message = ERRORS[code]
        self.cause = cause
        self.retry_after_s = retry_after_s
        self.after_s = math.inf


class GatewayConfigError(Exception):
    """A configuration error at start-up. Messages name keys, never values."""


# --- callers --------------------------------------------------------------------

# Asymmetric algorithms only, with the JWK kty (and curve) each requires; HS* and
# `none` are absent on purpose: a gateway only holds the IdP's public keys.
KEY_TYPES: Final[dict[str, tuple[str, str | None]]] = {
    "RS256": ("RSA", None),
    "ES256": ("EC", "P-256"),
}
ACCESS_TOKEN_TYPE: Final = "urn:ietf:params:oauth:token-type:access_token"


def string_set(name: str, value: object) -> frozenset[str]:
    """Non-empty strings; a bare str is refused (it would split into characters)."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise ValueError(f"{name} must be a set of strings, not a single string")  # noqa: TRY004 - config errors are ValueError
    items = frozenset(value)
    if any(not isinstance(item, str) or not item for item in items):
        raise ValueError(f"{name} must hold non-empty strings")
    return items


def _seconds(name: str, value: object, *, low: float, high: float = math.inf, low_open: bool = False) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    if value < low or (low_open and value == low) or value > high:
        raise ValueError(f"{name} is out of range")


def _https(name: str, value: object) -> None:
    if not isinstance(value, str) or not value.startswith("https://"):
        raise ValueError(f"{name} must be an https URL")


@dataclass(frozen=True)
class GatewayAuthConfig:
    """Per-gateway verification policy: exactly one JWKS source (https `jwks_url` or
    pinned `jwks_file`). Empty `allowed_groups` denies every caller; an `aud` naming
    `audience` or any `accepted_audiences` passes, but `require_single_audience` refuses
    an `aud` list of more than one entry."""

    gateway: str
    issuer: str
    audience: str
    jwks_url: str | None = None
    jwks_file: Path | None = None
    group_claim: str = "groups"
    allowed_groups: frozenset[str] = field(default_factory=frozenset)
    accepted_audiences: frozenset[str] | None = None
    require_single_audience: bool = False
    algorithms: tuple[str, ...] = ("RS256",)
    leeway_s: float = 30.0
    jwks_ttl_s: float = 300.0
    jwks_min_refetch_s: float = 30.0
    jwks_max_stale_s: float = 3600
    jwks_timeout_s: float = 5.0

    def __post_init__(self) -> None:
        for name in ("gateway", "issuer", "audience", "group_claim"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if (self.jwks_url is None) == (self.jwks_file is None):
            raise ValueError("configure exactly one of jwks_url or jwks_file")
        if self.jwks_url is not None:
            _https("jwks_url", self.jwks_url)
        algorithms = tuple(self.algorithms)
        if not algorithms or any(alg not in KEY_TYPES for alg in algorithms):
            raise ValueError(f"algorithms must be a non-empty subset of {sorted(KEY_TYPES)}")
        object.__setattr__(self, "algorithms", algorithms)
        object.__setattr__(self, "allowed_groups", string_set("allowed_groups", self.allowed_groups))
        if self.accepted_audiences is not None:
            accepted = string_set("accepted_audiences", self.accepted_audiences)
            if not accepted:
                raise ValueError("accepted_audiences must be non-empty when set")
            object.__setattr__(self, "accepted_audiences", accepted)
        _seconds("leeway_s", self.leeway_s, low=0, high=300)
        _seconds("jwks_max_stale_s", self.jwks_max_stale_s, low=0)
        for name in ("jwks_ttl_s", "jwks_min_refetch_s", "jwks_timeout_s"):
            _seconds(name, getattr(self, name), low=0, low_open=True)

    @property
    def audiences(self) -> frozenset[str]:
        """Every audience value that names this gateway."""
        return frozenset({self.audience}) | (self.accepted_audiences or frozenset())


@dataclass(frozen=True)
class TokenExchangeConfig:
    """RFC 8693 token exchange for one gateway. The client secret is read
    from the environment variable `client_secret_env` (a Secret reference),
    never stored in configuration."""

    token_endpoint: str
    client_id: str
    client_secret_env: str
    audience: str
    subject_token_type: str = ACCESS_TOKEN_TYPE
    requested_token_type: str = ACCESS_TOKEN_TYPE
    timeout_s: float = 5.0

    def __post_init__(self) -> None:
        _https("token_endpoint", self.token_endpoint)
        for name in ("client_id", "client_secret_env", "audience", "subject_token_type", "requested_token_type"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        _seconds("timeout_s", self.timeout_s, low=0, low_open=True)


# --- configuration --------------------------------------------------------------


_OPTIONAL_LIMITS: Final = frozenset({"max_concurrent_total", "rate_per_minute_total"})


@dataclass(frozen=True)
class Limits:
    """Per-gateway caps. Every field is a positive bound."""

    rate_per_minute: int = 30
    max_concurrent_per_user: int = 1
    tool_timeout_s: float = 30.0
    max_request_bytes: int = 64 * 1024
    max_result_bytes: int = 64 * 1024
    max_rows: int = 200
    max_field_chars: int = 4096
    max_string_arg_chars: int = 1024
    # Gateway-wide caps over all callers, per pod; None means none. Set where the
    # backend credential is shared (Splunk, ADR-0015 D10).
    max_concurrent_total: int | None = None
    rate_per_minute_total: int | None = None

    def __post_init__(self) -> None:
        for f in fields(self):
            value = getattr(self, f.name)
            if f.name in _OPTIONAL_LIMITS:
                if value is not None and (
                    isinstance(value, bool) or not isinstance(value, int) or value <= 0
                ):
                    raise GatewayConfigError(f"limits.{f.name} must be a positive integer")
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise GatewayConfigError(f"limits.{f.name} must be a number")
            if f.type == "int" and not isinstance(value, int):
                raise GatewayConfigError(f"limits.{f.name} must be an integer")
            if not math.isfinite(value) or value <= 0:
                raise GatewayConfigError(f"limits.{f.name} must be positive")


@dataclass(frozen=True)
class GatewayConfig:
    """One gateway's configuration: caller verification, the optional token
    exchange, the limits and the gateway's own `backend` section (validated
    by the gateway module)."""

    gateway: str
    auth: GatewayAuthConfig | None
    exchange: TokenExchangeConfig | None = None
    limits: Limits = field(default_factory=Limits)
    backend: Mapping[str, Any] = field(default_factory=dict)


_AUTH_LISTS: Final = frozenset({"accepted_audiences", "allowed_groups", "algorithms"})
_AUTH_KEYS: Final = frozenset(f.name for f in fields(GatewayAuthConfig)) - {"gateway"}
_EXCHANGE_KEYS: Final = frozenset(f.name for f in fields(TokenExchangeConfig))
_LIMIT_KEYS: Final = frozenset(f.name for f in fields(Limits))
_TOP_KEYS: Final = frozenset({"gateway", "auth", "token_exchange", "limits", "backend"})


def _section(
    doc: Mapping[str, Any], key: str, allowed: frozenset[str], *, required: bool
) -> dict[str, Any]:
    value = doc.get(key)
    if value is None:
        if required:
            raise GatewayConfigError(f"{key} is required")
        return {}
    if not isinstance(value, dict):
        raise GatewayConfigError(f"{key} must be an object")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise GatewayConfigError(f"{key} has unknown keys: {', '.join(unknown)}")
    return dict(value)


def config_from_document(
    doc: object,
    gateway: str,
    *,
    require_auth: bool = True,
    limit_defaults: Mapping[str, Any] | None = None,
) -> GatewayConfig:
    """Validate a parsed configuration for `gateway`. Unknown keys (a misspelt limit
    must not fall back to its default) and empty `allowed_groups` are refused;
    `auth` may be absent only with `require_auth=False` (bearer mode, ADR-0014)."""
    if set(limit_defaults or {}) - _LIMIT_KEYS:
        raise ValueError("limit_defaults names an unknown limit")
    if not isinstance(doc, dict):
        raise GatewayConfigError("the configuration must be a JSON object")
    unknown = sorted(set(doc) - _TOP_KEYS)
    if unknown:
        raise GatewayConfigError(f"unknown top-level keys: {', '.join(unknown)}")
    if doc.get("gateway") != gateway:
        raise GatewayConfigError("gateway does not name this gateway")
    auth = _section(doc, "auth", _AUTH_KEYS, required=require_auth)
    for key in _AUTH_LISTS & set(auth):
        items = auth[key]
        if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
            raise GatewayConfigError(f"auth.{key} must be a list of strings")
        auth[key] = tuple(items) if key == "algorithms" else frozenset(items)
    if (auth or require_auth) and not auth.get("allowed_groups"):
        raise GatewayConfigError("auth.allowed_groups must name at least one group")
    if not isinstance(auth.get("require_single_audience", False), bool):
        raise GatewayConfigError("auth.require_single_audience must be true or false")
    if "jwks_file" in auth:
        if not isinstance(auth["jwks_file"], str):
            raise GatewayConfigError("auth.jwks_file must be a path")
        auth["jwks_file"] = Path(auth["jwks_file"])
    exchange_doc = _section(doc, "token_exchange", _EXCHANGE_KEYS, required=False)
    limits_doc = _section(doc, "limits", _LIMIT_KEYS, required=False)
    backend = doc.get("backend", {})
    if not isinstance(backend, dict):
        raise GatewayConfigError("backend must be an object")
    try:
        auth_config = GatewayAuthConfig(gateway=gateway, **auth) if auth else None
        exchange = TokenExchangeConfig(**exchange_doc) if exchange_doc else None
    except (TypeError, ValueError, OSError) as exc:
        # tool_auth's messages name fields only; TypeError is a missing field.
        raise GatewayConfigError(
            f"invalid auth or token_exchange: {type(exc).__name__}: {exc}"
        ) from None
    limits = Limits(**{**dict(limit_defaults or {}), **limits_doc})
    return GatewayConfig(gateway, auth_config, exchange, limits, backend)
