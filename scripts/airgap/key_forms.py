"""How the text of an operator key is read, by the type or the form of its row (key_table.py).

A reader takes the key's name and its text and gives the value that the rules and the chart use, or raises
ValueError with the key's one refusal: a fixed message with the key and its range. The text itself is shown
only by the few refusals that end with "got". A reader of a form is given "" for a key that is unset and has
no default. Standard library only."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import sys
from collections.abc import Callable, Mapping
from fractions import Fraction
from typing import Any

try:
    from scripts.airgap.key_table import OPERATOR_KEYS_BY_NAME
    from scripts.airgap.tunables import parse_strict_bool, shown
except ModuleNotFoundError:
    # Run as a file (`python3 -I`): the sibling, searched after the standard library.
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    from key_table import OPERATOR_KEYS_BY_NAME  # type: ignore[no-redef]
    from tunables import parse_strict_bool, shown  # type: ignore[no-redef]


def _text(_key: str, raw: str) -> str:
    return raw


def _whole_number(key: str, raw: str) -> int:
    row = OPERATOR_KEYS_BY_NAME[key]
    least, most = row.min_value, row.max_value
    with contextlib.suppress(ValueError):  # more digits than Python converts
        if re.fullmatch(r"[0-9]+", raw) and int(raw) >= least and (most is None or int(raw) <= most):  # type: ignore[operator]
            return int(raw)
    raise ValueError(f"{key} must be a positive integer (got {raw!r})" if most is None
                     else f"{key} must be an integer from {least} to {most}")


def _number(key: str, raw: str, written: str = r"[0-9]+(?:\.[0-9]+)?") -> int | float:
    row = OPERATOR_KEYS_BY_NAME[key]
    if not re.fullmatch(written, raw) or not row.min_value <= float(raw) <= row.max_value:  # type: ignore[operator]
        raise ValueError(f"{key} must be a number from {shown(row.min_value)} to {shown(row.max_value)}")  # type: ignore[arg-type]
    return float(raw) if "." in raw else int(raw)


def _seconds(key: str, raw: str) -> int | float:
    """At most three decimals, as the chart and the pods take them."""
    return _number(key, raw, r"[0-9]{1,3}(?:\.[0-9]{1,3})?")


def _choice(key: str, raw: str) -> str:
    allowed = OPERATOR_KEYS_BY_NAME[key].allowed_values
    if raw not in allowed:
        raise ValueError(f"{key} must be {', '.join(allowed[:-1])} or {allowed[-1]}")
    return raw


def _user_id(key: str, raw: str) -> int | None:
    if raw == "":
        return None
    if not re.fullmatch(r"[0-9]+", raw) or not raw.strip("0"):
        raise ValueError(f"{key} must be a positive integer (got {raw!r})")
    most = OPERATOR_KEYS_BY_NAME[key].max_value
    if len(raw.lstrip("0")) > 9 or int(raw) > most:  # type: ignore[operator]
        raise ValueError(f"{key} must be at most {most} (got {raw!r})")
    return int(raw)


# --- switches that are read another way than the strict one of parse_strict_bool ---


def _optional_switch(key: str, raw: str) -> bool | None:
    """Unset follows the part it belongs to."""
    try:
        return None if raw == "" else parse_strict_bool(key, raw, False)
    except ValueError:
        raise ValueError(f"{key} must be true/false (got {raw!r})") from None


def lenient_bool(raw: str) -> bool:
    """A switch without a check of its spelling: only a truthy one turns it on (the agent treats any
    rendering but "true" as off)."""
    return raw.lower() in ("true", "1", "yes")


# --- addresses and quantities ---


def address(key: str, raw: str) -> str:
    """The address of a model: it stands in plain text in the rendered manifests, so it may not carry a sign-in."""
    if raw and not raw.startswith(("http://", "https://")):
        raise ValueError(f"{key} must begin with http:// or https://")
    if raw and "@" in re.split(r"[/?#]", raw.split("//", 1)[1], maxsplit=1)[0]:
        raise ValueError(f"{key} must not hold a user name or a password; store gateway keys in the cluster "
                         "Secret named by GATEWAY_API_KEY_SECRET")
    return raw


def _collector(key: str, raw: str) -> str | None:
    """Where traces go: "" is the bundled OpenObserve (ADR-0006), None is nowhere."""
    if raw.lower() in ("off", "none", "false", "0"):
        return None
    if raw and not raw.startswith(("http://", "https://")):
        raise ValueError(f"{key} must be http(s) or off/none/false/0, got {raw!r}")
    return raw


_UNITS = {"": Fraction(1), "m": Fraction(1, 1000), "Ki": Fraction(2**10), "Mi": Fraction(2**20), "Gi": Fraction(2**30),
          "Ti": Fraction(2**40)}


def quantity(raw: str) -> Fraction:
    """A CPU or byte quantity that its reader took, as an exact number."""
    number = raw.rstrip("mKiMGT")
    return Fraction(number) * _UNITS[raw[len(number):]]


def _cpu(key: str, raw: str) -> str:
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,3})?|[0-9]+m", raw) or not quantity(raw):
        raise ValueError(f"{key} must be a positive CPU quantity (whole or decimal cores, or millicores with an m suffix)")
    return raw


def _bytes(key: str, raw: str) -> str:
    if raw and (not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:Ki|Mi|Gi|Ti)", raw) or not quantity(raw)):
        raise ValueError(f"{key} must be a positive quantity with a unit (Ki, Mi, Gi or Ti)")
    return raw


# --- lists, times and the model's own arguments ---


def _lines(_key: str, raw: str) -> list[str]:
    return [item for item in (part.strip(" \t") for part in re.split(r"[,\n]", raw)) if item]


def _time(key: str, raw: str) -> str:
    if re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", raw) is None:
        raise ValueError(f"{key} must be a time HH:MM from 00:00 to 23:59")
    return raw


REASONING_EFFORTS = OPERATOR_KEYS_BY_NAME["LLM_REASONING_EFFORT_SIMPLE"].allowed_values


def _effort(key: str, raw: str) -> str:
    if raw not in REASONING_EFFORTS:
        raise ValueError(f"{key} must be {'/'.join(REASONING_EFFORTS)}")
    return raw


def _efforts(key: str, raw: str) -> str:
    """The efforts that the model is served with, the lowest first in whatever order they are written: the
    chart's schema takes that order alone."""
    parts = [part.strip() for part in raw.split(",")]
    if not set(parts) <= set(REASONING_EFFORTS) or len(set(parts)) != len(parts):
        raise ValueError(f"{key} must list distinct {'/'.join(REASONING_EFFORTS)} values")
    return ",".join(effort for effort in REASONING_EFFORTS if effort in parts)


# The rules of rosetta.model_args for LLM_EXTRA_BODY, which the bastion cannot import; tests hold both in step.
EXTRA_BODY_MAX_CHARS = 4096
EXTRA_BODY_PROTECTED_KEYS = ("model", "messages", "stream", "stream_options")
EXTRA_BODY_OWNED_KEYS = {
    "max_tokens": "LLM_RESERVED_OUTPUT_TOKENS and the thinking reserves",
    "max_completion_tokens": "LLM_RESERVED_OUTPUT_TOKENS and the thinking reserves",
    "temperature": "LLM_TEMPERATURE",
    "reasoning_effort": "LLM_EFFORT_TRANSPORT and the effort settings",
}


def _yaml_escapes(encoded: str) -> str:
    """ASCII JSON with each surrogate pair in YAML's 8-digit form: the chart's YAML reader refuses JSON's."""

    def pair(match: re.Match[str]) -> str:
        if match.group(1) is None:
            return match.group(0)  # an escaped backslash, kept as is
        high, low = int(match.group(1), 16), int(match.group(2), 16)
        return f"\\U{0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00):08X}"

    return re.sub(r"\\\\|\\u(d[89ab][0-9a-f]{2})\\u(d[c-f][0-9a-f]{2})", pair, encoded)


def yaml_json_string(text: str) -> str:
    """`text` as a JSON string YAML reads back byte-exact (`_yaml_escapes`), DEL escaped too."""
    return _yaml_escapes(json.dumps(text, ensure_ascii=True)).replace("\x7f", "\\u007f")


class JsonObject(dict):
    """An operator-supplied JSON object carried into the release values: arbitrary text, so the
    values serializer writes it as one JSON flow mapping (YAML reads JSON), not block keys."""

    def flow(self) -> str:
        """ASCII JSON with each surrogate-pair escape in YAML's 8-digit form."""
        return _yaml_escapes(json.dumps(self, ensure_ascii=True))


def unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs) or "" in result:
        raise ValueError("duplicate or empty key")
    return result


def reject_json_constant(_name: str) -> object:
    raise ValueError("non-finite number")


def _finite_json(value: object) -> bool:
    """Finite, and integers exact through the chart: Helm reads every number
    as a 64-bit float, which would silently change a larger integer."""
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return abs(value) <= 2**53
    return all(map(_finite_json, value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()))


def _request_body(key: str, raw: str) -> dict | None:
    """LLM_EXTRA_BODY; None for no field at all."""
    raw = raw.strip()
    if raw == "":
        return None
    shape = f"{key} must be one JSON object with unique, nonempty keys and finite numbers (integers within 2^53)"
    if len(raw) > EXTRA_BODY_MAX_CHARS:
        raise ValueError(f"{key} must be at most {EXTRA_BODY_MAX_CHARS} characters")
    try:
        body = json.loads(raw, object_pairs_hook=unique_json_object, parse_constant=reject_json_constant)
        # An unpaired surrogate escape cannot be sent as a request body.
        json.dumps(body, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        raise ValueError(shape) from None
    if not isinstance(body, dict) or not _finite_json(body):
        raise ValueError(shape)
    for field in EXTRA_BODY_PROTECTED_KEYS:
        if field in body:
            raise ValueError(f"{key} must not set the protected field {field}")
    for field, owner in EXTRA_BODY_OWNED_KEYS.items():
        if field in body:
            raise ValueError(f"{key} must not set {field}; use {owner}")
    if not isinstance(body.get("chat_template_kwargs", {}), dict):
        raise ValueError(f"{key} chat_template_kwargs must be a JSON object")
    return JsonObject(body) if body else None


# By the row's form, else by its type.
READERS: Mapping[str, Callable[[str, str], Any]] = {
    "str": _text, "path": _text, "secret-ref": _text, "int": _whole_number, "float": _number, "enum": _choice,
    "bool": lambda key, raw: parse_strict_bool(key, raw, False),
    "any": _text, "seconds": _seconds, "user id": _user_id, "address": address, "collector": _collector,
    "optional switch": _optional_switch, "lenient switch": lambda _key, raw: lenient_bool(raw),
    "only true": lambda _key, raw: raw == "true",
    "cpu": _cpu, "bytes": _bytes, "lines": _lines, "time": _time, "effort": _effort, "efforts": _efforts,
    "request body": _request_body,
}
