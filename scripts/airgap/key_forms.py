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
import ssl
import sys
from collections.abc import Callable, Mapping
from fractions import Fraction
from typing import Any

try:
    from scripts.airgap.key_table import OPERATOR_KEYS_BY_NAME
    from scripts.airgap.tunables import parse_strict_bool, shown, tool_names
except ModuleNotFoundError:
    # Run as a file (`python3 -I`): the sibling, searched after the standard library.
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    from key_table import OPERATOR_KEYS_BY_NAME  # type: ignore[no-redef]
    from tunables import parse_strict_bool, shown, tool_names  # type: ignore[no-redef]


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


# --- names, lists and times ---


def _shaped(pattern: str, said: str, longest: int = 0) -> Callable[[str, str], str]:
    """The reader of a text that has one shape."""
    shape = re.compile(pattern)

    def read(key: str, raw: str) -> str:
        if raw and (shape.fullmatch(raw) is None or 0 < longest < len(raw)):
            raise ValueError(f"{key} must {said}")
        return raw

    return read


def _distinct(key: str, items: list[str], one: str) -> list[str]:
    if len(set(items)) != len(items):
        raise ValueError(f"{key} must not repeat a {one}")
    return items


def _namespaces(key: str, raw: str) -> list[str]:
    names = raw.split(",") if raw else []
    if any(re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", name) is None for name in names):
        raise ValueError(f"{key} must be comma-separated namespace names (lowercase DNS-1123 labels, no spaces)")
    return _distinct(key, names, "namespace")


def _cidrs(key: str, raw: str) -> list[str]:
    networks = [part.strip() for part in raw.split(",") if part.strip()]
    for network in networks:
        if re.fullmatch(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}/(?:[0-9]|[12][0-9]|3[0-2])", network) is None or any(
                int(part) > 255 for part in network.split("/")[0].split(".")):
            raise ValueError(f"{key} must be comma-separated IPv4 CIDRs")
    return _distinct(key, networks, "CIDR")


def _port(key: str, raw: str) -> int:
    if re.fullmatch(r"[0-9]{1,5}", raw) is None or not 1 <= int(raw) <= 65535:
        raise ValueError(f"{key} must be a TCP port from 1 to 65535")
    return int(raw)


# The roles-claim value the IdP issues to every signed-in user (docs/deploy.md): revocation through the IdP needs a
# roles claim on every sign-in. It, or *, in a role list would admit every signed-in user.
BASELINE_ROLE = "signed-in"


def _roles(key: str, raw: str) -> str:
    if raw and re.fullmatch(r"[^,\s]+(?:,[^,\s]+)*", raw) is None:
        raise ValueError(f"{key} must be a comma-separated list of role names")
    if {"*", BASELINE_ROLE} & set(raw.split(",")):
        raise ValueError(f"{key} must not contain * or {BASELINE_ROLE} (the baseline role every signed-in user carries)")
    return raw


def items(raw: str) -> list[str]:
    """The parts between commas or line ends, without the blanks around them."""
    return [item.strip() for item in re.split(r"[,\n]", raw) if item.strip()]


def _lines(_key: str, raw: str) -> list[str]:
    return [item for item in (part.strip(" \t") for part in re.split(r"[,\n]", raw)) if item]


# --- z/OS: the bridge's own rules (src/rosetta/mcp), which the bastion cannot import; tests hold both against each other ---

# Written in place of a list: the site's security product alone decides which names the bridge's z/OS user may
# read (ADR-0012 D2 as amended). A word, never an empty key: a lost line must not widen what is read. It is no valid
# data set name or prefix, which has at most 8 characters before a dot.
SECURITY_PRODUCT = "security-product"
ZOS_DEFAULT_TOOLS = ("dataset_read",)
# The pilot subset, and beside it the lists and the search inside a data set (ADR-0012 D2 as amended). The
# member listing needs the library list; a data set list shows only names either list permits, and the bridge
# starts with neither empty; the search reads what dataset_read may read.
ZOS_APPROVED_TOOLS = (*ZOS_DEFAULT_TOOLS, *tool_names.JOB_TOOLS)
ZOS_LISTING_TOOLS = tuple(tool for tool in tool_names.ZOS_TOOLS if tool not in (*ZOS_APPROVED_TOOLS, *tool_names.FILE_TOOLS))
ZOS_ADMITTED = (f"{', '.join(ZOS_APPROVED_TOOLS)} (ADR-0012 D7), {tool_names.listed(ZOS_LISTING_TOOLS)} "
                f"(ADR-0012 D2 as amended), {tool_names.listed(tool_names.FILE_TOOLS)} (ADR-0035)")
_QUALIFIER, _MEMBER = r"[A-Z#$@][A-Z0-9#$@-]{0,7}", r"[A-Z#$@][A-Z0-9#$@]{0,7}"
_NAME_FORM = "be a quoted name form of at most 32 characters: {}, optionally after //, and otherwise only the characters ' ( ) /"


def _upper_names(raw: str, shape: str, refusal: str) -> list[str]:
    """The names in upper case, each once."""
    names = items(raw)
    if any(not name.isascii() or re.fullmatch(shape, name.upper()) is None for name in names):
        raise ValueError(f"{refusal}; names are not shown")
    return list(dict.fromkeys(name.upper() for name in names))


def data_sets(key: str, raw: str) -> list[str]:
    return _upper_names(raw, rf"(?=[^(]{{1,44}}(?:\(|$)){_QUALIFIER}(?:\.{_QUALIFIER}){{0,21}}(?:\({_MEMBER}\))?",
                        f"{key} must hold exact dataset or PDS(MEMBER) names, comma-separated (no wildcard, quote, relative "
                        "generation or blank inside a name)")


def libraries(key: str, raw: str) -> list[str]:
    return _upper_names(raw, rf"(?=.{{1,44}}$){_QUALIFIER}(?:\.{_QUALIFIER}){{0,21}}",
                        f"{key} must hold exact library names, comma-separated (no member, wildcard, quote, relative "
                        "generation or blank inside a name)")


def job_prefixes(key: str, raw: str) -> list[str]:
    prefixes = items(raw)
    if any(not prefix.isascii() or re.fullmatch(_MEMBER, prefix.upper()) is None for prefix in prefixes):
        raise ValueError(f"{key} must hold exact prefixes of 1 to 8 characters, comma-separated (no wildcard); values are "
                         "not shown")
    return list(dict.fromkeys(prefix.upper() for prefix in prefixes))


def _dd_names(key: str, raw: str) -> list[str] | None:
    """None without any, so that nothing is written of them."""
    return _upper_names(raw, _MEMBER, f"{key} must hold DD names of 1 to 8 characters, comma-separated (no wildcard)") or None


def _or_security_product(read: Callable[[str, str], list[str]]) -> Callable[[str, str], list[str]]:
    return lambda key, raw: [] if raw.strip() == SECURITY_PRODUCT else read(key, raw)


def _bridge_tools(key: str, raw: str) -> list[str]:
    tools = list(dict.fromkeys(items(raw)))
    if not tools or not set(tools) <= set(tool_names.ZOS_TOOLS):
        raise ValueError(f"{key} must be a subset of {ZOS_ADMITTED}; any other tool stays unapproved")
    return tools


def _nodes(key: str, raw: str) -> list[str] | None:
    """A required node affinity on kubernetes.io/hostname, case kept; None leaves scheduling as it is."""
    nodes = items(raw)
    if any(re.fullmatch(r"[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?", node) is None for node in nodes):
        raise ValueError(f"{key} must hold node names, comma-separated, each the node's kubernetes.io/hostname label value (1 to 63 "
                         "letters, digits, '-', '_' or '.', beginning and ending with a letter or digit); names are not shown")
    return list(dict.fromkeys(nodes)) or None


def is_ipv4(text: str) -> bool:
    return re.fullmatch(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}", text) is not None and all(int(part) <= 255 for part in text.split("."))


def _ipv4(key: str, raw: str) -> str:
    if raw and not is_ipv4(raw):
        raise ValueError(f"{key} must be one IPv4 address (no prefix length)")
    return raw


def _port_range(key: str, raw: str) -> dict[str, int]:
    ends = re.fullmatch(r"([0-9]{1,5})-([0-9]{1,5})", raw)
    if raw and (ends is None or not 1 <= int(ends[1]) <= int(ends[2]) <= 65535):
        raise ValueError(f"{key} must be FIRST-LAST, two TCP ports with FIRST not above LAST (the server's FTP.DATA "
                         "PASSIVEDATAPORTS)")
    return {"first": int(ends[1]), "last": int(ends[2])} if ends else {}


def _codec(key: str, raw: str) -> str:
    try:
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}", raw) is None:
            raise LookupError
        "".encode(raw)
    except LookupError:
        raise ValueError(f"{key} must be a Python text codec name such as latin-1 or utf-8") from None
    return raw


# --- the site's names for the Splunk gateway's SMF templates (ADR-0017 D3) ---
# One key holds the names of one source, name=value pairs with exactly the names of that source. The gateway's data file
# owns the rule for a field name and what a source may have besides. No text shows a name or a value of the site.

_SMF_COMMON = ("index", "sourcetype", "retention_days", "job")
SMF_NAMES: dict[str, tuple[str, ...]] = {
    "smf30": (*_SMF_COMMON, "step", "procstep", "program", "completion", "abend", "subtype"),
    "smf14_15": (*_SMF_COMMON, "dataset", "record_type"),
    "smf62_64": (*_SMF_COMMON, "dataset", "record_type"),
}
SMF_KEYS = {source: next(row.name for row in OPERATOR_KEYS_BY_NAME.values() if row.helm_path == f"toolResearch.splunk.smf.{source}")
            for source in SMF_NAMES}
_SMF_SHAPES = {
    "index": (r"[A-Za-z0-9_][A-Za-z0-9_-]{0,79}", "must be 1 to 80 of A-Z, a-z, 0-9, '_' or '-', not starting with '-'"),
    "sourcetype": (r"[A-Za-z0-9_.:-]{1,128}", "must be 1 to 128 of A-Z, a-z, 0-9, '_', '.', ':' or '-'"),
    "retention_days": (r"0{0,2}[1-9]|0?[1-9][0-9]|[12][0-9]{2}|3[0-5][0-9]|36[0-6]", "must be an integer from 1 to 366"),
}


def smf_data(key: str) -> Any:
    """One block of the gateway's SMF data file, in this checkout."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir, "src", "rosetta", "gateways",
                               "smf_templates.json"), encoding="utf-8") as handle:
            return json.load(handle)[key]
    except (OSError, ValueError, KeyError):
        raise ValueError("the Splunk gateway's SMF templates file (src/rosetta/gateways/smf_templates.json) "
                         "is missing or unreadable in this checkout") from None


def smf_field_name_ok(field: str, value: str) -> bool:
    """Whether `value` may name the SMF site field `field` under the gateway's rule."""
    rule, lower = smf_data("site_field_names"), value.lower()
    if re.fullmatch(rule["pattern"], value) is None or lower in rule["reserved"] or re.fullmatch(rule["reserved_pattern"], lower):
        return False
    return lower not in rule["template_names"] or lower == rule["own_names"].get(field)


def _smf_names(key: str, raw: str) -> dict[str, object] | None:
    """None offers none of the source's templates."""
    if not raw.strip():
        return None
    source = next(source for source, name in SMF_KEYS.items() if name == key)
    wanted, optional = SMF_NAMES[source], smf_data("sources")[source].get("optional", {})
    names: dict[str, object] = {}
    for item in filter(None, (part.strip() for part in raw.split(","))):
        name, _, value = (part.strip() for part in item.partition("="))
        if not name or not value:
            raise ValueError(f"{key} must be comma-separated name=value pairs; the value is not shown")
        if name not in (*wanted, *optional):
            also = f", and optionally {', '.join(optional)}" if optional else ""
            raise ValueError(f"{key} may name only {', '.join(wanted)}{also}; the other name is not shown")
        if name in names:
            raise ValueError(f"{key} names one of its site names twice; the value is not shown")
        pattern = optional.get(name, {}).get("pattern", "")
        shape, said = _SMF_SHAPES.get(name, (pattern, f"must match {pattern}"))
        if shape and re.fullmatch(shape, value) is None:
            raise ValueError(f"{key} {name} {said}; the value is not shown")
        if not shape and not smf_field_name_ok(name, value):
            raise ValueError(f"{key} {name} must be a field name: a letter, then up to 63 of A-Z, a-z, 0-9, "
                             "'_' or single dots between them, and none of the names the Splunk gateway refuses (site_field_names in "
                             "src/rosetta/gateways/smf_templates.json: search keywords, index and time "
                             "modifiers, and the templates' own names); the value is not shown")
        names[name] = int(value) if name == "retention_days" else value
    missing = [name for name in wanted if name not in names]
    if missing:
        raise ValueError(f"{key} must name each of {', '.join(wanted)}; missing: {', '.join(missing)}")
    for name, need in ((name, optional[name]["needs"]) for name in names if "needs" in optional.get(name, {})):
        if need["name"] not in names:
            raise ValueError(f"{key} {name} needs {need['name']}: {need['why']}")
    return {name: names[name] for name in (*wanted, *optional) if name in names}


# --- the files of the site ---


def _file(key: str, path: str) -> str:
    """The exact text of a file of the site: its bytes as UTF-8, line endings kept."""
    if not path:
        return ""
    try:
        with open(path, "rb") as handle:
            text = handle.read().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise ValueError(f"{key} is unreadable (a UTF-8 text file is required)") from None
    if not text.strip():
        raise ValueError(f"{key} is blank")
    return text


_PEM_BLOCK = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----\r?\n(.*?)-----END \1-----", re.DOTALL)


def certificates(key: str, text: str) -> str:
    """Only PEM certificates with whitespace between them, each of which OpenSSL loads.
    files/openwebui/ca_trust.py applies the same rule to the IdP's bundle in the pod."""
    blocks = list(_PEM_BLOCK.finditer(text))
    try:
        if not blocks or _PEM_BLOCK.sub("", text).strip() or any(block.group(1) != "CERTIFICATE" for block in blocks):
            raise ValueError
        for block in blocks:
            der = ssl.PEM_cert_to_DER_cert(block.group(0) + "\n")
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=der)
    except (ValueError, ssl.SSLError):
        raise ValueError(f"{key} must hold only PEM certificates that load "
                         "(-----BEGIN CERTIFICATE----- blocks, no key or other text)") from None
    return text


def _certificate_file(key: str, path: str) -> str:
    return certificates(key, _file(key, path)) if path else ""


FILES = ("file", "certificates")  # the forms whose value is what the file holds


# --- the model's own arguments ---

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
    "str": _text, "path": _text, "int": _whole_number, "float": _number, "enum": _choice,
    "bool": lambda key, raw: parse_strict_bool(key, raw, False),
    "secret-ref": _shaped(r"[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?", "be a DNS-subdomain Secret name", 253),
    "any": _text, "seconds": _seconds, "user id": _user_id, "address": address, "collector": _collector,
    "optional switch": _optional_switch, "lenient switch": lambda _key, raw: lenient_bool(raw),
    "only true": lambda _key, raw: raw == "true",
    "cpu": _cpu, "bytes": _bytes, "lines": _lines, "effort": _effort, "efforts": _efforts,
    "request body": _request_body, "namespaces": _namespaces, "cidrs": _cidrs, "port": _port, "roles": _roles,
    "file": _file, "certificates": _certificate_file,
    "data key": _shaped(r"[-._a-zA-Z0-9]+", "be a Secret data key (letters, digits, '-', '_', '.')", 253),
    "data sets": _or_security_product(data_sets), "libraries": libraries, "job names": _or_security_product(job_prefixes),
    "job owners": job_prefixes, "DD names": _dd_names, "bridge tools": _bridge_tools, "nodes": _nodes, "IPv4": _ipv4, "port range": _port_range,
    "SMF names": _smf_names, "tools": lambda _key, raw: list(dict.fromkeys(items(raw))), "codec": _codec, "sessions": lambda key, raw: _whole_number(key, raw) or None,
    "z/OS host": _shaped(r"[A-Za-z0-9](?:[-A-Za-z0-9.]*[A-Za-z0-9])?", "be a host name or an IPv4 address (no scheme, port or path)", 253),
    "transport": _shaped("ftps|plain", "be ftps or plain: the operator pins the transport, with no fallback (ADR-0012 D5)"),
    "data set form": _shaped(r"auto|(?://)?'\{dsn\}'", _NAME_FORM.format("{dsn} between two quotes"), 32),
    "member form": _shaped(r"auto|(?://)?'\{dsn\}(?:\(\{member\}\)'|'\(\{member\}\))", _NAME_FORM.format(
        "{dsn} after the opening quote and ({member}) right after {dsn} or after the closing quote"), 32),
    "code page": _shaped(r"IBM-[0-9]{3,5}", "be written as IBM-1047 is: IBM- and 3 to 5 digits"),  # of z/OSMF
    "digest": _shaped(r"[0-9a-f]{64}", "be a digest: 64 digits of 0 to 9 and a to f"),
    "time": _shaped(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", "be a time HH:MM from 00:00 to 23:59"),
    "volume": _shaped(r"[1-9][0-9]*(?:Mi|Gi|Ti)", "be a quantity such as 10Gi (Mi, Gi or Ti)"),
    "host name": _shaped(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)+",
                         "be a lowercase DNS host name (no scheme or path)", 253),
    "provider address": _shaped(r"https://[^\s/]+(?:/\S*)?/\.well-known/openid-configuration",
                                "be the https://.../.well-known/openid-configuration URL of the identity team's client"),
    "client id": _shaped(r"[^\s,]+", "not contain spaces or commas", 255),
    "claim": _shaped(r"[A-Za-z0-9_:/.-]+", "be a claim name (letters, digits, _ : / . -)"),
    "scopes": _shaped(r"(?=(?:\S+ )*openid(?: |$))[A-Za-z0-9_:/.-]+(?: [A-Za-z0-9_:/.-]+)*",
                      "be space-separated scope names including openid"),
}
