"""The configuration file of a team-tool gateway: its fixed errors and every rule of the file that
no gateway owns alone (docs/team-tools.md#gateway-runtime).

The gateways load it at their start (common.py), and on the bastion validate and deploy load it
through scripts/airgap/model_config.py, so one set of rules decides both. For that it runs on
Python 3.9 with the standard library alone; it may import only modules that do too."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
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


# --- configuration --------------------------------------------------------------


_OPTIONAL_LIMITS: Final = frozenset({"max_concurrent_total", "rate_per_minute_total"})


@dataclass(frozen=True)
class Limits:
    """Per-gateway caps. Every field is a positive bound."""

    tool_timeout_s: float = 30.0
    max_request_bytes: int = 64 * 1024
    max_result_bytes: int = 64 * 1024
    max_rows: int = 200
    max_field_chars: int = 4096
    max_string_arg_chars: int = 1024
    # The site's own caps per pod, below the gateway's (`CallLimits`); None means none (Splunk
    # has a default for each, ADR-0015 D10).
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
    """One gateway's configuration: the limits and the gateway's own `backend` section
    (validated by the gateway module)."""

    gateway: str
    limits: Limits = field(default_factory=Limits)
    backend: Mapping[str, Any] = field(default_factory=dict)


_LIMIT_KEYS: Final = frozenset(f.name for f in fields(Limits))
_TOP_KEYS: Final = frozenset({"gateway", "limits", "backend"})
# What a file written for a release with a second caller also holds. It is taken and not read, so
# the site keeps one file for both releases; `unread_keys` lets validate and deploy say so.
_UNREAD_TOP_KEYS: Final = ("auth", "token_exchange")
_UNREAD_LIMITS: Final = ("rate_per_minute", "max_concurrent_per_user")


def unread_keys(doc: Mapping[str, Any]) -> list[str]:
    """The keys of an accepted file that are not read."""
    limits = doc.get("limits") or {}
    return [*(key for key in _UNREAD_TOP_KEYS if key in doc),
            *(f"limits.{key}" for key in _UNREAD_LIMITS if key in limits)]


def config_from_document(
    doc: object,
    gateway: str,
    *,
    limit_defaults: Mapping[str, Any] | None = None,
) -> GatewayConfig:
    """Validate a parsed configuration for `gateway`. Unknown keys are refused: a misspelt limit
    must not fall back to its default."""
    if set(limit_defaults or {}) - _LIMIT_KEYS:
        raise ValueError("limit_defaults names an unknown limit")
    if not isinstance(doc, dict):
        raise GatewayConfigError("the configuration must be a JSON object")
    unknown = sorted(set(doc) - _TOP_KEYS - set(_UNREAD_TOP_KEYS))
    if unknown:
        raise GatewayConfigError(f"unknown top-level keys: {', '.join(unknown)}")
    if doc.get("gateway") != gateway:
        raise GatewayConfigError("gateway does not name this gateway")
    limits_doc = {} if doc.get("limits") is None else doc["limits"]
    if not isinstance(limits_doc, dict):
        raise GatewayConfigError("limits must be an object")
    unknown = sorted(set(limits_doc) - _LIMIT_KEYS - set(_UNREAD_LIMITS))
    if unknown:
        raise GatewayConfigError(f"limits has unknown keys: {', '.join(unknown)}")
    stated = {key: value for key, value in limits_doc.items() if key in _LIMIT_KEYS}
    backend = doc.get("backend", {})
    if not isinstance(backend, dict):
        raise GatewayConfigError("backend must be an object")
    limits = Limits(**{**dict(limit_defaults or {}), **stated})
    return GatewayConfig(gateway, limits, backend)
