"""The Splunk gateway's configuration file: its templates, what each may hold, and every rule that
stops the gateway at its start because of the file (ADR-0015, ADR-0017 S13; docs/team-tools.md#splunk-gateway).

The gateway loads its file with this (splunk.py), and so do validate and deploy on the bastion
(scripts/airgap/model_config.py): a file the gateway refuses stops the deploy, not the running
gateway. For that it runs on Python 3.9 with the standard library alone, there as a plain module."""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from rosetta.gateways.splunk_catalogue import Catalogue
if TYPE_CHECKING or __package__:
    from rosetta.gateways.config_file import (
        GatewayConfig,
        GatewayConfigError,
        GatewayError,
        config_from_document,
    )
else:  # On the bastion: the file beside this one, whatever `rosetta` the host has installed.
    from config_file import GatewayConfig, GatewayConfigError, GatewayError, config_from_document

GATEWAY: Final = "splunk"
# Splunk's run-query tool fails a search that returns more than 1000 events.
SPLUNK_MAX_EVENTS: Final = 1000

# Splunk's run-query fails a search past one minute, so the backend timeout stays
# below 60 s and under the tool deadline. All searches share the token user's
# `srchJobsQuota` (3 by default): 3 in flight and 60/min across callers, per pod (ADR-0015 D10).
LIMIT_DEFAULTS: Final = {"tool_timeout_s": 60.0, "max_concurrent_total": 3, "rate_per_minute_total": 60}
# Bearer mode: every Open WebUI user is the one caller `service:openwebui`, so
# per-caller limits are instance-wide, sized to the same quota.
BEARER_LIMIT_DEFAULTS: Final = {"max_concurrent_per_user": 3, "rate_per_minute": 60}
_IDENTIFIER_RE: Final = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
# z/OS names: a job or program name, and a data set name of up to 44 characters without a
# member. Upper case only; '#', '$' and '@' are national
# characters and literal inside the template's double quotes; no wildcard, quote or space.
_MVS_NAME_RE: Final = re.compile(r"[A-Z#$@][A-Z0-9#$@]{0,7}")
_MVS_QUALIFIER: Final = r"[A-Z#$@][A-Z0-9#$@-]{0,7}"
_MVS_DATASET_RE: Final = re.compile(rf"{_MVS_QUALIFIER}(?:\.{_MVS_QUALIFIER})+")
_MVS_DATASET_MAX: Final = 44
_STRING_KINDS: Final = {"identifier": (_IDENTIFIER_RE, 64), "mvs_name": (_MVS_NAME_RE, 8),
                        "mvs_dataset": (_MVS_DATASET_RE, _MVS_DATASET_MAX)}
_INDEX_RE: Final = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,79}")
_PARAM_NAME_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")
_TEMPLATE_NAME_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_PLACEHOLDER_RE: Final = re.compile(r"\{([a-z][a-z0-9_]{0,31})\}")
_TIME_PATTERN: Final = r"now|-([1-9][0-9]{0,4})([smhdw])(?:@([smhdw]))?|@([smhdw])"
_TIME_RE: Final = re.compile(_TIME_PATTERN)
_UNIT_S: Final = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}
_TOOL_NAME_RE: Final = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_ARGUMENT_RE: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_MCP_PATH_RE: Final = re.compile(r"(?:/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}){1,8}")
_TEMPLATE_CHARS_RE: Final = re.compile(r"[\x20-\x7e]*")
BUILTIN_PARAMS: Final = ("earliest", "latest", "rows")
PARAM_TYPES: Final = ("identifier", "mvs_name", "mvs_dataset", "enum", "integer", "index")
RESULT_SOURCES: Final = ("auto", "structured", "text_json", "text")

# Template lint (ADR-0015 D3): only the gateway writes the index clause and time
# bounds, so a template may not name them (any case or quoting; =, !=, <, >, :: or IN);
# subsearches, backticks other than allowlisted macro calls and the commands below are
# refused. The token user's role is the boundary.
_TIME_OR_INDEX_RE: Final = re.compile(
    r"(?i)(?<![A-Za-z0-9_.])(?:index|earliest|latest|_index_earliest|_index_latest"
    r"|starttime|endtime|starttimeu|endtimeu|timeformat|searchtimespan[a-z]*"
    r"|(?:start|end)?(?:days|hours|minutes|months)ago|savedsearch|eventtype)"
    r"\s*(?:!=|=|<|>|::|in\b)"
)
_COMMAND_RE: Final = re.compile(r"\|\s*([A-Za-z_][A-Za-z0-9_]*)")
REFUSED_COMMANDS: Final = frozenset(
    {
        # writes, side effects, execution
        "collect", "mcollect", "meventcollect", "tscollect", "outputlookup", "outputcsv",
        "outputtext", "delete", "sendemail", "sendalert", "script", "run", "runshellscript",
        "dump", "map", "localop",
        # reads outside the composed index clause
        "rest", "inputlookup", "inputcsv", "inputintelligence", "loadjob", "savedsearch",
        "tstats", "mstats", "mcatalog", "metadata", "metasearch", "dbinspect", "datamodel",
        "from", "pivot", "eventcount", "mpreview", "msearch", "multisearch", "union", "append",
        "appendcols", "join", "set", "makeresults", "gentimes", "typeahead", "walklex",
        # aliases and add-on commands with the same effect
        "summaryindex", "dbxquery", "dbxoutput", "ldapsearch", "fit", "outputtelemetry",
    }
)  # fmt: skip


# The counting kind of template (ADR-0015, amended 2026-12-22): the gateway writes the whole
# `tstats` command, and the template names only what to filter on and what to count by, as data
# (never SPL). `tstats` itself stays refused in every search text and macro.
COUNT_MAX_FILTERS: Final = 8
COUNT_MAX_VALUES: Final = 16
COUNT_MAX_BY: Final = 4
# What an event is counted under when Splunk's index holds no value of a `by` field for it (the event
# has none, or the field is not indexed); else tstats leaves the event out silently. It is read in
# the rows, so it says what it means.
COUNT_NO_VALUE: Final = "no_indexed_value"
_COUNT_FIELD_RE: Final = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_COUNT_VALUE_RE: Final = re.compile(r"[A-Za-z0-9_.:#$@/ -]{1,128}")
# Words with a meaning in the command's own grammar or for the scope the gateway writes; the
# index and time names of the template lint are refused with them.
_COUNT_RESERVED: Final = frozenset(
    {
        "as", "by", "groupby", "or", "and", "not", "xor", "in", "like", "true", "false", "null",
        "where", "from", "datamodel", "nodename", "sid", "count", "span", "term", "prefix", "cidrmatch",
        "prestats", "local", "append", "summariesonly", "include_reduced_buckets", "allow_old_summaries",
        "chunk_size", "fillnull_value", "splunk_server", "splunk_server_group", "tag",
    }
)  # fmt: skip



# --- time ranges ------------------------------------------------------------------------


def time_bounds(spec: str) -> tuple[int, int]:
    """(least, most) seconds before now a relative time can lie: `-15m` is
    (900, 900); a snap adds up to one unit (`-1d@d` is (86400, 172800)).
    ValueError when `spec` is outside the grammar."""
    match = _TIME_RE.fullmatch(spec)
    if match is None:
        raise ValueError("not a relative time")
    count, unit, snap, bare_snap = match.groups()
    if bare_snap is not None:
        return 0, _UNIT_S[bare_snap]
    if count is None:
        return 0, 0  # now
    base = int(count) * _UNIT_S[unit]
    return base, base + (_UNIT_S[snap] if snap else 0)


def window_fits(earliest: str, latest: str, max_window_s: int) -> bool:
    """Whether every snap of `earliest` lies before `latest` and the widest
    window they can span is at most `max_window_s`."""
    try:
        e_least, e_most = time_bounds(earliest)
        l_least, l_most = time_bounds(latest)
    except ValueError:
        return False
    return e_least >= l_most and e_most > l_least and e_most - l_least <= max_window_s


# --- templates ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Param:
    """One typed template parameter. `values` lists an enum's or an index
    parameter's choices; `default` makes it optional."""

    name: str
    kind: str
    description: str = ""
    values: tuple[str, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    default: str | int | None = None

    def spl_value(self, value: object) -> str:
        """The value as it enters SPL, or `invalid_arguments`: a value outside
        the type is refused, never escaped."""
        if self.kind == "integer":
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or self.minimum is None
                or self.maximum is None
                or not self.minimum <= value <= self.maximum
            ):
                raise GatewayError("invalid_arguments")
            return str(value)
        if not isinstance(value, str):
            raise GatewayError("invalid_arguments")
        if self.kind in _STRING_KINDS:
            pattern, longest = _STRING_KINDS[self.kind]
            ok = len(value) <= longest and pattern.fullmatch(value) is not None
        else:  # enum, index
            ok = value in self.values
        if not ok:
            raise GatewayError("invalid_arguments")
        return value

    def schema(self) -> dict[str, Any]:
        prop: dict[str, Any]
        if self.kind == "integer":
            prop = {"type": "integer", "minimum": self.minimum, "maximum": self.maximum}
        elif self.kind in _STRING_KINDS:
            # Anchored: JSON Schema's pattern is a search; the gateway full-matches.
            pattern, longest = _STRING_KINDS[self.kind]
            prop = {"type": "string", "pattern": f"^{pattern.pattern}$", "maxLength": longest}
        else:
            prop = {"type": "string", "enum": list(self.values)}
        description = self.description
        if self.default is not None:
            description = f"{description} Default: {self.default}.".strip()
        if description:
            prop["description"] = description
        return prop


@dataclass(frozen=True)
class CountFilter:
    """One filter of a counting template: the field equals one of `values`, or the parameter's
    value. `negated`: the field is there and equals none of them; a bare NOT would also keep every
    event without the field, so over a field that is not indexed it would count all events as
    matches. No values and no parameter (the check command's own searches): the field is there, or not."""

    field: str
    values: tuple[str, ...] = ()
    param: str | None = None
    negated: bool = False

    def spl(self, given: Mapping[str, str]) -> str:
        values = self.values if self.param is None else (given[self.param],)
        if not values:
            return f"NOT ({self.field}=*)" if self.negated else f"({self.field}=*)"
        text = " OR ".join(f'{self.field}="{value}"' for value in values)
        return f"({self.field}=* NOT ({text}))" if self.negated else f"({text})"


@dataclass(frozen=True)
class IndexedCount:
    """What a counting template gives: filters, all of which must hold, and the fields to count by."""

    where: tuple[CountFilter, ...]
    by: tuple[str, ...]

    def spl(self, scope: str, given: Mapping[str, str]) -> str:
        """The whole command; `scope` is the index clause and time bounds the gateway wrote."""
        terms = "".join(f" {one.spl(given)}" for one in self.where)
        by = f" by {', '.join(self.by)}" if self.by else ""
        return f'| tstats fillnull_value="{COUNT_NO_VALUE}" count where {scope}{terms}{by}'


@dataclass(frozen=True)
class Template:
    """One site search template (operator-authored, trusted). `search` is the
    SPL after the index clause and time bounds the gateway writes."""

    name: str
    description: str
    search: str
    params: tuple[Param, ...] = ()
    indexes: tuple[str, ...] = ()
    index_param: str | None = None
    max_window_s: int = 86400
    default_earliest: str = "-1h"
    # Whether the operator wrote `default_earliest`: only then is it shown to the agent's planner.
    earliest_set: bool = False
    default_rows: int | None = None
    macros: tuple[MacroCall, ...] = ()
    index_from_macro: bool = False
    # Offered to the agent's caller too (ADR-0017 S13, proposed): only with the operator's mark,
    # inside AGENT_* below; `lag_s` is how far its data can lag behind now, `example` one
    # argument set the site probe runs.
    offer_to_agent: bool = False
    lag_s: int | None = None
    example: tuple[tuple[str, str | int], ...] = ()
    # Set on a counting template: `search` is then only what follows the count.
    count: IndexedCount | None = None

    def param(self, name: str) -> Param:
        for param in self.params:
            if param.name == name:
                return param
        raise KeyError(name)


class SearchFault(GatewayConfigError):
    """A fault in a template's search, and the offset of the character it stands at. The message
    is the start-up error's; only the template check command shows the text around the offset."""

    def __init__(self, message: str, at: int) -> None:
        super().__init__(message)
        self.at = at


def _quoted_mask(text: str, where: str) -> list[bool]:
    """Per character, whether it is inside a double-quoted SPL string (quotes included)."""
    mask: list[bool] = []
    inside = escaped = False
    opened = 0
    for at, char in enumerate(text):
        if inside:
            mask.append(True)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                inside = False
        else:
            inside = char == '"'
            opened = at if inside else opened
            mask.append(inside)
    if inside:
        raise SearchFault(f"{where} has an unbalanced double quote", opened)
    return mask


def split_terms(text: str) -> tuple[str, str]:
    """A template's search terms (before its first pipe outside a string)
    and the rest, which starts with that pipe or is empty."""
    mask = _quoted_mask(text, "a template search")
    for at, char in enumerate(text):
        if char == "|" and not mask[at]:
            return text[:at], text[at:]
    return text, ""


_MACRO_CALL_RE: Final = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_.:-]{0,79})(?:\(([^()`]*)\))?")
_MACRO_NAME_RE: Final = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,79}")
# A macro argument in a template: a parameter placeholder, a literal token,
# or a double-quoted literal with no quote, backslash, comma, pipe, backtick
# or brace (a placeholder is passed bare, never inside a quoted argument).
_MACRO_ARG_RE: Final = re.compile(r'\{[a-z][a-z0-9_]{0,31}\}|[A-Za-z0-9_.:*-]{1,64}|"[^"\\,|`{}]{0,128}"')


@dataclass(frozen=True)
class MacroCall:
    """One allowlisted macro call in a template: its name, its raw argument
    texts (placeholders kept) and whether it sits in the search terms (before
    the first pipe outside a string)."""

    name: str
    args: tuple[str, ...] = ()
    in_terms: bool = True

    @property
    def stanza(self) -> str:
        """The macro's definition name: Splunk names a macro with arguments
        `name(<count>)`."""
        return self.name if not self.args else f"{self.name}({len(self.args)})"


def backtick_spans(text: str, mask: Sequence[bool], where: str) -> list[tuple[int, int]]:
    """The (start, end) of each backtick span outside strings. A backtick
    inside a string or one left open is refused."""
    spans: list[tuple[int, int]] = []
    at = 0
    while (start := text.find("`", at)) >= 0:
        if mask[start]:
            raise SearchFault(f"{where} may not use a backtick inside a string", start)
        end = text.find("`", start + 1)
        if end < 0:
            raise SearchFault(f"{where} has an unbalanced backtick", start)
        spans.append((start, end + 1))
        at = end + 1
    return spans


def parse_macro_call(content: str, allowed_macros: Sequence[str], where: str) -> tuple[str, tuple[str, ...]]:
    """The name and raw arguments of one backtick span's content; refused
    unless it is a call of an allowlisted macro (a comment shape is not)."""
    match = _MACRO_CALL_RE.fullmatch(content)
    if match is None:
        raise GatewayConfigError(f"{where} may use backticks only for allowlisted macro calls")
    name, raw = match.group(1), match.group(2)
    if name not in allowed_macros:
        raise GatewayConfigError(f"{where} uses macro {name} outside allowed_macros")
    if raw is None:
        return name, ()
    args = tuple(raw.split(","))
    if not all(_MACRO_ARG_RE.fullmatch(arg) for arg in args):
        raise GatewayConfigError(f"{where} passes macro {name} an argument outside the allowed forms")
    return name, args


def _first_unquoted_pipe(text: str, mask: Sequence[bool]) -> int:
    for at, char in enumerate(text):
        if char == "|" and not mask[at]:
            return at
    return len(text)


def lint_search(
    text: str, params: Mapping[str, Param], where: str, allowed_macros: Sequence[str] = ()
) -> tuple[set[str], tuple[MacroCall, ...]]:
    """Check one template's SPL; return the parameter names it uses and its
    macro calls. Messages name positions, parameters and macros, never the SPL."""
    if not isinstance(text, str) or len(text) > 4096 or not _TEMPLATE_CHARS_RE.fullmatch(text):
        raise GatewayConfigError(f"{where} must be printable ASCII of at most 4096 characters")
    mask = _quoted_mask(text, where)
    pipe = _first_unquoted_pipe(text, mask)
    used: set[str] = set()
    calls: list[MacroCall] = []
    scrubbed = list(text)
    for start, end in backtick_spans(text, mask, where):
        try:
            name, args = parse_macro_call(text[start + 1 : end - 1], allowed_macros, where)
        except GatewayConfigError as exc:
            raise SearchFault(str(exc), start) from None
        for arg in args:
            if arg.startswith("{"):
                param = params.get(arg[1:-1])
                if param is None:
                    raise SearchFault(f"{where} names an undeclared parameter", start)
                if param.kind == "index":
                    raise SearchFault(f"{where} uses index parameter {param.name} outside index_param", start)
                if param.kind in ("mvs_name", "mvs_dataset"):   # their $ would meet the macro's own $arg$
                    raise SearchFault(f"{where} passes z/OS name parameter {param.name} to a macro", start)
                used.add(param.name)
        calls.append(MacroCall(name, args, in_terms=start < pipe))
        scrubbed[start:end] = " " * (end - start)
    rest = "".join(scrubbed)
    unquoted = "".join(" " if mask[at] else char for at, char in enumerate(rest))
    if "\\" in unquoted:
        raise SearchFault(f"{where} may not use a backslash outside a string", unquoted.index("\\"))
    if bracket := re.search(r"[\[\]]", unquoted):
        raise SearchFault(f"{where} may not use a subsearch", bracket.start())
    open_at: list[int] = []
    for at, char in enumerate(unquoted):
        if char == "(":
            open_at.append(at)
        elif char == ")":
            if not open_at:
                raise SearchFault(f"{where} has unbalanced parentheses", at)
            open_at.pop()
    if open_at:
        raise SearchFault(f"{where} has unbalanced parentheses", open_at[-1])
    if named := _TIME_OR_INDEX_RE.search(rest.replace('"', " ")):
        raise SearchFault(f"{where} may not name an index or a time bound", named.start())
    for command in _COMMAND_RE.finditer(unquoted):
        if command.group(1).lower() in REFUSED_COMMANDS:
            raise SearchFault(f"{where} uses a refused command", command.start(1))
    for match in _PLACEHOLDER_RE.finditer(rest):
        name = match.group(1)
        param = params.get(name)
        if param is None:
            raise SearchFault(f"{where} names an undeclared parameter", match.start())
        if param.kind == "index":
            raise SearchFault(f"{where} uses index parameter {name} outside index_param", match.start())
        if param.kind != "integer" and not mask[match.start()]:
            raise SearchFault(f"{where} must put parameter {name} inside double quotes", match.start())
        used.add(name)
    return used, tuple(calls)


def _param_from_doc(
    name: str, doc: object, allowed_indexes: Sequence[str], where: str
) -> Param:
    if not _PARAM_NAME_RE.fullmatch(name) or name in BUILTIN_PARAMS:
        raise GatewayConfigError(f"{where} has an invalid parameter name")
    at = f"{where}.{name}"
    if not isinstance(doc, dict) or doc.get("type") not in PARAM_TYPES:
        raise GatewayConfigError(f"{at}.type must be one of {', '.join(PARAM_TYPES)}")
    kind = doc["type"]
    allowed = {"type", "description", "default"} | {
        "identifier": set(),
        "mvs_name": set(),
        "mvs_dataset": set(),
        "enum": {"values"},
        "integer": {"minimum", "maximum"},
        "index": {"values"},
    }[kind]
    unknown = sorted(set(doc) - allowed)
    if unknown:
        raise GatewayConfigError(f"{at} has unknown keys: {', '.join(unknown)}")
    description = doc.get("description", "")
    if not isinstance(description, str) or len(description) > 512:
        raise GatewayConfigError(f"{at}.description must be a string of at most 512 characters")
    values: tuple[str, ...] = ()
    minimum = maximum = None
    if kind == "enum":
        raw = doc.get("values")
        if (
            not isinstance(raw, list)
            or not raw
            or not all(isinstance(v, str) and _IDENTIFIER_RE.fullmatch(v) for v in raw)
            or len(set(raw)) != len(raw)
        ):
            raise GatewayConfigError(f"{at}.values must be distinct identifiers")
        values = tuple(raw)
    elif kind == "index":
        raw = doc.get("values", list(allowed_indexes))
        if (
            not isinstance(raw, list)
            or not raw
            or not all(isinstance(v, str) and v in allowed_indexes for v in raw)
            or len(set(raw)) != len(raw)
        ):
            raise GatewayConfigError(f"{at}.values must be distinct entries of allowed_indexes")
        values = tuple(raw)
    elif kind == "integer":
        minimum, maximum = doc.get("minimum"), doc.get("maximum")
        if (
            isinstance(minimum, bool)
            or isinstance(maximum, bool)
            or not isinstance(minimum, int)
            or not isinstance(maximum, int)
            or not -(10**9) <= minimum <= maximum <= 10**9
        ):
            raise GatewayConfigError(f"{at} needs integer minimum <= maximum within 1e9")
    param = Param(name, kind, description, values, minimum, maximum)
    if "default" in doc:
        try:
            param.spl_value(doc["default"])
        except GatewayError:
            raise GatewayConfigError(f"{at}.default is not a valid value") from None
        param = dataclasses.replace(param, default=doc["default"])
    return param


_TEMPLATE_KEYS: Final = frozenset(
    {
        "name",
        "description",
        "search",
        "params",
        "indexes",
        "index_param",
        "max_window_s",
        "default_earliest",
        "default_rows",
        "index_from_macro",
        "offer_to_agent",
        "lag_s",
        "example",
        "tstats",
    }
)

# The bounds of a template offered to the agent's caller (ADR-0017 S13, proposed), checked when
# the configuration loads: its description sits in every planning prompt, so it is short,
# printable and left unchanged by the agent's frame neutraliser; its parameters are of the
# kinds the agent can state and check.
AGENT_PARAM_TYPES: Final = ("identifier", "mvs_name", "mvs_dataset", "enum", "integer")
# How many may be marked is the site's number, one variable the gateway and the agent both read
# (the agent: Settings.tool_research_max_splunk_templates), unset the default, at most the ceiling.
AGENT_TEMPLATES_ENV: Final = "TOOL_RESEARCH_MAX_SPLUNK_TEMPLATES"
AGENT_TEMPLATES_DEFAULT: Final = 12
AGENT_MAX_TEMPLATES: Final = 200
# The templates of one configuration, marked or not.
MAX_TEMPLATES: Final = 256
AGENT_MAX_PARAMS: Final = 6
AGENT_MAX_ENUM_VALUES: Final = 64
AGENT_DESCRIPTION_MAX: Final = 300
AGENT_PARAM_DESCRIPTION_MAX: Final = 120
AGENT_MAX_LAG_S: Final = 7 * 86400
# Printable ASCII without a backtick, an angle bracket or a square bracket.
_AGENT_TEXT_RE: Final = re.compile(r"[ -;=?-Z\\^_a-~]*")
_FRAME_LINE_RE: Final = re.compile(r"(?:begin|end)untrusted(?:z/os|splunk|gitlab)observation")
# The rows' cap line after a result as long as its row cap (the SMF tools' and a site template's).
ROW_CAP_LINE: Final = "The search reached its row cap: more rows may match than are shown."
# What a counting template's result cannot show: a filter over a field Splunk does not index, an
# excluding one included, finds nothing.
COUNT_LINE: Final = "This search counts indexed fields only: no row, or a zero, is not proof that nothing matched."


def repository_tools() -> frozenset[str]:
    """The tool names of the repository's own templates (smf.py), which no site template may take."""
    listed = json.loads(Path(__file__).with_name("smf_templates.json").read_text(encoding="utf-8"))["templates"]
    return frozenset(template["tool"] for template in listed)


def agent_templates_max(environ: Mapping[str, str]) -> int:
    """How many templates this deployment may offer to the agent."""
    raw = environ.get(AGENT_TEMPLATES_ENV, "") or str(AGENT_TEMPLATES_DEFAULT)
    if not re.fullmatch(r"[0-9]{1,4}", raw) or not 1 <= int(raw) <= AGENT_MAX_TEMPLATES:
        raise GatewayConfigError(f"{AGENT_TEMPLATES_ENV} must be an integer in [1, {AGENT_MAX_TEMPLATES}]")
    return int(raw)


def _count_field(value: object, at: str) -> str:
    if (
        not isinstance(value, str)
        or not _COUNT_FIELD_RE.fullmatch(value)
        or value.lower() in _COUNT_RESERVED
        or _TIME_OR_INDEX_RE.match(f"{value}=")
    ):
        raise GatewayConfigError(
            f"{at} must be a plain field name: a letter, then A-Z a-z 0-9 or _, and no name that sets"
            " the index, the time or an option of the command"
        )
    return value


def _count_from_doc(doc: object, params: Mapping[str, Param], where: str) -> IndexedCount:
    """A counting template's `tstats` object: a closed form with no SPL text in it."""
    if not isinstance(doc, dict) or set(doc) - {"where", "by"}:
        raise GatewayConfigError(f'{where} must be an object with only "where" and "by"')
    filters, by = doc.get("where", []), doc.get("by")
    if not isinstance(filters, list) or len(filters) > COUNT_MAX_FILTERS:
        raise GatewayConfigError(f"{where}.where must be a list of at most {COUNT_MAX_FILTERS} filters")
    if not isinstance(by, list) or not 0 < len(by) <= COUNT_MAX_BY:
        raise GatewayConfigError(f"{where}.by must be a list of 1 to {COUNT_MAX_BY} fields")
    names = tuple(_count_field(name, f"{where}.by[{i}]") for i, name in enumerate(by))
    if len(set(names)) != len(names):
        raise GatewayConfigError(f"{where}.by names a field twice")
    built = []
    for i, one in enumerate(filters):
        at = f"{where}.where[{i}]"
        if not isinstance(one, dict) or set(one) - {"field", "values", "param", "not"}:
            raise GatewayConfigError(f'{at} must be an object with only "field", "values" or "param", and "not"')
        if ("values" in one) == ("param" in one):
            raise GatewayConfigError(f'{at} needs exactly one of "values" and "param"')
        field_name, negated = _count_field(one.get("field"), f"{at}.field"), one.get("not", False)
        if not isinstance(negated, bool):
            raise GatewayConfigError(f"{at}.not must be true or false")
        if "param" in one:
            param = params.get(one["param"]) if isinstance(one["param"], str) else None
            if param is None or param.kind == "index":
                raise GatewayConfigError(f"{at}.param must name a declared parameter that is not of type index")
            built.append(CountFilter(field_name, param=param.name, negated=negated))
            continue
        values = one["values"]
        if (
            not isinstance(values, list)
            or not 0 < len(values) <= COUNT_MAX_VALUES
            or not all(isinstance(v, str) and _COUNT_VALUE_RE.fullmatch(v) for v in values)
        ):
            raise GatewayConfigError(
                f"{at}.values must be a list of 1 to {COUNT_MAX_VALUES} texts of A-Z a-z 0-9 _ . : # $ @ / - and"
                " space (no wildcard)"
            )
        built.append(CountFilter(field_name, tuple(values), negated=negated))
    return IndexedCount(tuple(built), names)


def names_a_frame(text: str) -> bool:
    """Whether `text`, in the characters of _AGENT_TEXT_RE, spells a line that opens or closes an
    observation frame: the only delimiter those characters can spell. The agent's own rule
    (agent/prompt_frames.py, held equal by a test) rewrites such a line."""
    return _FRAME_LINE_RE.search(re.sub(r"[ _-]", "", text).lower()) is not None


def _agent_text_ok(text: str, longest: int, *, empty: bool) -> bool:
    """Whether `text` may be shown to the agent's planner as it is (ADR-0017 S13)."""
    return (
        (empty or len(text) > 0)
        and len(text) <= longest
        and _AGENT_TEXT_RE.fullmatch(text) is not None
        and not names_a_frame(text)
    )


def _agent_offer(template: Template, doc: Mapping[str, Any], where: str, max_rows: int) -> Template:
    """`template` with its example, which any template may have for the check command's trial, and its
    agent keys checked: the mark, and for a marked template the S13 bounds and its freshness.
    Messages name keys and positions, never a value."""
    marked = doc.get("offer_to_agent", False)
    if not isinstance(marked, bool):
        raise GatewayConfigError(f"{where}.offer_to_agent must be true or false")
    if not marked:
        if "lag_s" in doc:
            raise GatewayConfigError(f"{where}.lag_s is set only on a template offered to the agent")
        return _with_example(template, doc, where, max_rows) if "example" in doc else template
    if template.name in repository_tools():
        raise GatewayConfigError(f"{where}.name is a repository template's name")
    if template.index_param is not None or any(p.kind not in AGENT_PARAM_TYPES for p in template.params):
        raise GatewayConfigError(
            f"{where} is offered to the agent: parameters must be of type {', '.join(AGENT_PARAM_TYPES[:-1])} or integer"
        )
    if len(template.params) > AGENT_MAX_PARAMS:
        raise GatewayConfigError(f"{where} is offered to the agent: at most {AGENT_MAX_PARAMS} parameters")
    if not _agent_text_ok(template.description, AGENT_DESCRIPTION_MAX, empty=False):
        raise GatewayConfigError(
            f"{where}.description is offered to the agent: 1 to {AGENT_DESCRIPTION_MAX} printable ASCII"
            " characters with no backtick, angle or square bracket and no frame delimiter"
        )
    for param in template.params:
        if not _agent_text_ok(param.description, AGENT_PARAM_DESCRIPTION_MAX, empty=True):
            raise GatewayConfigError(
                f"{where}.params.{param.name}.description is offered to the agent: at most"
                f" {AGENT_PARAM_DESCRIPTION_MAX} of the description's characters"
            )
        if len(param.values) > AGENT_MAX_ENUM_VALUES:
            raise GatewayConfigError(
                f"{where}.params.{param.name} is offered to the agent: at most {AGENT_MAX_ENUM_VALUES} values"
            )
    lag = doc.get("lag_s")
    if lag is not None and (isinstance(lag, bool) or not isinstance(lag, int) or not 1 <= lag <= AGENT_MAX_LAG_S):
        raise GatewayConfigError(f"{where}.lag_s must be an integer in [1, {AGENT_MAX_LAG_S}]")
    if "example" not in doc:
        raise GatewayConfigError(f"{where}.example is required on a template offered to the agent")
    return dataclasses.replace(
        _with_example(template, doc, where, max_rows), offer_to_agent=True, lag_s=lag
    )


def _with_example(template: Template, doc: Mapping[str, Any], where: str, max_rows: int) -> Template:
    example = doc["example"]
    if not _example_ok(template, example, max_rows):
        raise GatewayConfigError(
            f"{where}.example must hold valid values for the template's parameters, window and rows"
        )
    return dataclasses.replace(template, example=tuple(example.items()))


def _example_ok(template: Template, example: object, max_rows: int) -> bool:
    """Whether `example` is one argument set a call of `template` would accept."""
    if not isinstance(example, dict) or not set(example) <= {p.name for p in template.params} | set(BUILTIN_PARAMS):
        return False
    try:
        for param in template.params:
            if param.name in example:
                param.spl_value(example[param.name])
            elif param.default is None:
                return False
    except GatewayError:
        return False
    earliest = example.get("earliest", template.default_earliest)
    latest = example.get("latest", "now")
    rows = example.get("rows", template.default_rows or max_rows)
    return (
        isinstance(earliest, str)
        and isinstance(latest, str)
        and window_fits(earliest, latest, template.max_window_s)
        and not isinstance(rows, bool)
        and isinstance(rows, int)
        and 0 < rows <= max_rows
    )


def template_from_doc(
    doc: object,
    position: int,
    *,
    allowed_indexes: Sequence[str],
    max_window_s: int,
    max_rows: int,
    allowed_macros: Sequence[str] = (),
    where: str | None = None,
) -> Template:
    where = where or f"backend.templates[{position}]"
    if not isinstance(doc, dict):
        raise GatewayConfigError(f"{where} must be an object")
    unknown = sorted(set(doc) - _TEMPLATE_KEYS)
    if unknown:
        raise GatewayConfigError(f"{where} has unknown keys: {', '.join(unknown)}")
    name, description = doc.get("name"), doc.get("description")
    if not isinstance(name, str) or not _TEMPLATE_NAME_RE.fullmatch(name):
        raise GatewayConfigError(f"{where}.name must be a lower-case identifier")
    if not isinstance(description, str) or not 0 < len(description) <= 1024:
        raise GatewayConfigError(f"{where}.description must be 1 to 1024 characters")
    raw_params = doc.get("params", {})
    if not isinstance(raw_params, dict):
        raise GatewayConfigError(f"{where}.params must be an object")
    params = {
        n: _param_from_doc(n, spec, allowed_indexes, f"{where}.params")
        for n, spec in raw_params.items()
    }
    count = _count_from_doc(doc["tstats"], params, f"{where}.tstats") if "tstats" in doc else None
    search = doc.get("search", None if count is None else "")
    if count is not None:
        # Only the pipeline after the count is text: it starts with its pipe, so no term of it can
        # reach the command the gateway writes, and it calls no macro.
        if not isinstance(search, str) or (search and not search.startswith("|")):
            raise SearchFault(f"{where}.search of a tstats template is what follows the count: start it with a pipe", 0)
        if "`" in search:
            raise SearchFault(f"{where}.search of a tstats template may not call a macro", search.index("`"))
        if "indexes" not in doc:
            raise GatewayConfigError(f"{where} is a tstats template: it needs indexes")
    used, calls = lint_search(search, params, f"{where}.search", allowed_macros)  # type: ignore[arg-type]
    if count is not None:
        used |= {one.param for one in count.where if one.param is not None}
    indexes, index_param = doc.get("indexes"), doc.get("index_param")
    from_macro = doc.get("index_from_macro", False)
    if not isinstance(from_macro, bool):
        raise GatewayConfigError(f"{where}.index_from_macro must be true or false")
    if (indexes is not None) + (index_param is not None) + from_macro != 1:
        raise GatewayConfigError(f"{where} needs exactly one of indexes, index_param or index_from_macro")
    if from_macro:
        if not any(call.in_terms for call in calls):
            raise GatewayConfigError(f"{where}.index_from_macro needs a macro call in the search terms")
    elif indexes is not None:
        if (
            not isinstance(indexes, list)
            or not indexes
            or not all(isinstance(i, str) for i in indexes)
            or len(set(indexes)) != len(indexes)
        ):
            raise GatewayConfigError(f"{where}.indexes must be a non-empty list of distinct names")
        if not set(indexes) <= set(allowed_indexes):
            raise GatewayConfigError(f"{where}.indexes names an index outside allowed_indexes")
    else:
        param = params.get(index_param) if isinstance(index_param, str) else None
        if param is None or param.kind != "index":
            raise GatewayConfigError(f"{where}.index_param must name a parameter of type index")
        used.add(index_param)  # type: ignore[arg-type]
    unused = sorted(set(params) - used)
    if unused:
        raise GatewayConfigError(f"{where} declares unused parameters: {', '.join(unused)}")
    window = doc.get("max_window_s", max_window_s)
    if isinstance(window, bool) or not isinstance(window, int) or not 0 < window <= max_window_s:
        raise GatewayConfigError(f"{where}.max_window_s must be in (0, backend.max_window_s]")
    earliest = doc.get("default_earliest", "-1h")
    if not isinstance(earliest, str) or not window_fits(earliest, "now", window):
        raise GatewayConfigError(f"{where}.default_earliest must be a relative time within the window")
    rows = doc.get("default_rows")
    if rows is not None and (
        isinstance(rows, bool) or not isinstance(rows, int) or not 0 < rows <= max_rows
    ):
        raise GatewayConfigError(f"{where}.default_rows must be in [1, backend.max_rows]")
    built = Template(
        name=name,
        description=description,
        search=search,  # type: ignore[arg-type]
        params=tuple(params.values()),
        indexes=tuple(indexes) if indexes is not None else (),
        index_param=index_param,  # type: ignore[arg-type]
        max_window_s=window,
        default_earliest=earliest,
        earliest_set="default_earliest" in doc,
        default_rows=rows,
        macros=calls,
        index_from_macro=from_macro,
        count=count,
    )
    return _agent_offer(built, doc, where, max_rows)


# --- configuration ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MacroSource:
    """Where the start-up macro check reads definitions (ADR-0015 D9): one
    knowledge-object tool call, rows found like run-query rows. All configurable:
    the tool's argument names and row shape are unconfirmed (the site probe shows them)."""

    tool_name: str = "splunk_get_knowledge_objects"
    type_argument: str = "type"
    type_value: str = "macros"
    extra_arguments: Mapping[str, str | int | bool] = field(default_factory=dict)
    result_source: str = "auto"
    result_path: tuple[str, ...] = ("results",)
    name_path: tuple[str, ...] = ("name",)
    definition_path: tuple[str, ...] = ("definition",)
    args_path: tuple[str, ...] = ("args",)
    iseval_path: tuple[str, ...] = ("iseval",)


_MACRO_SOURCE_KEYS: Final = frozenset(f.name for f in dataclasses.fields(MacroSource))


def _key_path(value: object, where: str, *, empty: bool) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or len(value) > 4
        or (not value and not empty)
        or not all(isinstance(k, str) and 0 < len(k) <= 64 for k in value)
    ):
        raise GatewayConfigError(f"{where} must be a list of at most 4 keys")
    return tuple(value)


def _constants(value: object, where: str, reserved: str) -> dict[str, str | int | bool]:
    if not isinstance(value, dict) or len(value) > 16:
        raise GatewayConfigError(f"{where} must be an object of at most 16 keys")
    for key, item in value.items():
        if not _ARGUMENT_RE.fullmatch(key) or key == reserved:
            raise GatewayConfigError(f"{where} has an invalid argument name")
        if not (
            isinstance(item, (bool, int))
            or (isinstance(item, str) and len(item) <= 256 and _TEMPLATE_CHARS_RE.fullmatch(item))
        ):
            raise GatewayConfigError(f"{where}.{key} must be a constant")
    return dict(value)


def macro_source_from_doc(doc: object) -> MacroSource:
    where = "backend.macro_source"
    if not isinstance(doc, dict):
        raise GatewayConfigError(f"{where} must be an object")
    unknown = sorted(set(doc) - _MACRO_SOURCE_KEYS)
    if unknown:
        raise GatewayConfigError(f"{where} has unknown keys: {', '.join(unknown)}")
    out = dict(doc)
    tool_name = out.get("tool_name", "splunk_get_knowledge_objects")
    if not isinstance(tool_name, str) or not _TOOL_NAME_RE.fullmatch(tool_name):
        raise GatewayConfigError(f"{where}.tool_name must be a tool name")
    type_argument = out.get("type_argument", "type")
    if not isinstance(type_argument, str) or not _ARGUMENT_RE.fullmatch(type_argument):
        raise GatewayConfigError(f"{where}.type_argument must be an argument name")
    type_value = out.get("type_value", "macros")
    if not isinstance(type_value, str) or not _IDENTIFIER_RE.fullmatch(type_value):
        raise GatewayConfigError(f"{where}.type_value must be an identifier")
    if out.get("result_source", "auto") not in RESULT_SOURCES[:3]:
        raise GatewayConfigError(f"{where}.result_source must be one of auto, structured, text_json")
    out["extra_arguments"] = _constants(out.get("extra_arguments", {}), f"{where}.extra_arguments", type_argument)
    for key in ("result_path", "name_path", "definition_path", "args_path", "iseval_path"):
        if key in out:
            out[key] = _key_path(out[key], f"{where}.{key}", empty=key == "result_path")
    return MacroSource(**out)


@dataclass(frozen=True)
class SplunkBackend:
    """The `backend` section of the gateway configuration file."""

    base_url: str
    allowed_indexes: tuple[str, ...]
    templates: tuple[Template, ...]
    ca_file: str | None = None
    timeout_s: float = 50.0
    max_response_bytes: int = 4 * 1024 * 1024
    mcp_path: str = "/services/mcp"
    tool_name: str = "splunk_run_query"
    query_argument: str = "query"
    extra_arguments: Mapping[str, str | int | bool] = field(default_factory=dict)
    result_source: str = "auto"
    result_path: tuple[str, ...] = ("results",)
    search_prefix: bool = True
    attribution_comment: bool = True
    max_rows: int = 100
    max_window_s: int = 7 * 86400
    allowed_macros: tuple[str, ...] = ()
    allow_unverified_macros: bool = False
    macro_source: MacroSource = field(default_factory=lambda: MacroSource())
    # What the general search may ask of which source (splunk_catalogue.py); None offers no such tool.
    catalogue: Catalogue | None = None


_BACKEND_KEYS: Final = frozenset(f.name for f in dataclasses.fields(SplunkBackend))


def _check_scalars(doc: Mapping[str, Any]) -> None:
    base_url = doc["base_url"]
    if not isinstance(base_url, str) or not base_url.startswith("https://"):
        raise GatewayConfigError("backend.base_url must be an https URL")
    if any(c in base_url for c in "?#@") or any(c.isspace() for c in base_url):
        raise GatewayConfigError("backend.base_url must be a plain origin and path")
    ca_file = doc.get("ca_file")
    if ca_file is not None and not isinstance(ca_file, str):
        raise GatewayConfigError("backend.ca_file must be a path")
    timeout = doc.get("timeout_s", 50.0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout < 60:
        raise GatewayConfigError("backend.timeout_s must be in (0, 60)")
    for key, low, high in (
        ("max_response_bytes", 1024, 64 * 1024 * 1024),
        ("max_rows", 1, SPLUNK_MAX_EVENTS),
        ("max_window_s", 1, 366 * 86400),
    ):
        value = doc.get(key, 1 if key != "max_response_bytes" else 1024)
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise GatewayConfigError(f"backend.{key} must be an integer in [{low}, {high}]")
    mcp_path = doc.get("mcp_path", "/services/mcp")
    if (
        not isinstance(mcp_path, str)
        or not _MCP_PATH_RE.fullmatch(mcp_path)
        or "/." in mcp_path
    ):
        raise GatewayConfigError("backend.mcp_path must be an absolute path of plain segments")
    tool_name = doc.get("tool_name", "splunk_run_query")
    if not isinstance(tool_name, str) or not _TOOL_NAME_RE.fullmatch(tool_name):
        raise GatewayConfigError("backend.tool_name must be a tool name")
    query_argument = doc.get("query_argument", "query")
    if not isinstance(query_argument, str) or not _ARGUMENT_RE.fullmatch(query_argument):
        raise GatewayConfigError("backend.query_argument must be an argument name")
    for key in ("search_prefix", "attribution_comment"):
        if not isinstance(doc.get(key, True), bool):
            raise GatewayConfigError(f"backend.{key} must be true or false")
    if doc.get("result_source", "auto") not in RESULT_SOURCES:
        raise GatewayConfigError(f"backend.result_source must be one of {', '.join(RESULT_SOURCES)}")


def template_set_faults(
    templates: Sequence[tuple[int, Template]], allow_unverified: bool, most: int = AGENT_TEMPLATES_DEFAULT
) -> list[str]:
    """What is wrong between templates that are each right: (position, template) pairs. `most` is
    how many may be offered to the agent (`agent_templates_max`)."""
    faults = []
    if len({t.name for _, t in templates}) != len(templates):
        faults.append("backend.templates names must be unique")
    if sum(t.offer_to_agent for _, t in templates) > most:
        faults.append(f"backend.templates offers at most {most} templates to the agent")
    # A value the model chose may reach a macro only through a body the start-up check read and
    # linted (ADR-0015 D9): with unverified macros allowed it may not, so the mark refuses them.
    # Nested macros need no rule of their own: they are reached only through a template's call.
    faults += [
        f"backend.templates[{i}] is offered to the agent: it may call a macro only while"
        " backend.allow_unverified_macros is false"
        for i, t in templates if allow_unverified and t.offer_to_agent and t.macros
    ]
    return faults


def backend_from_config(config: GatewayConfig, most: int = AGENT_TEMPLATES_DEFAULT) -> SplunkBackend:
    return backend_from_doc(config.backend, most)


def backend_from_doc(given: Mapping[str, Any], most: int = AGENT_TEMPLATES_DEFAULT) -> SplunkBackend:
    doc = dict(given)
    unknown = sorted(set(doc) - _BACKEND_KEYS)
    if unknown:
        raise GatewayConfigError(f"backend has unknown keys: {', '.join(unknown)}")
    for key in ("base_url", "allowed_indexes", "templates"):
        if key not in doc:
            raise GatewayConfigError(f"backend.{key} is required")
    _check_scalars(doc)
    indexes = doc["allowed_indexes"]
    if (
        not isinstance(indexes, list)
        or not indexes
        or not all(isinstance(i, str) and _INDEX_RE.fullmatch(i) for i in indexes)
        or len(set(indexes)) != len(indexes)
    ):
        raise GatewayConfigError("backend.allowed_indexes must be a non-empty list of index names")
    doc["allowed_indexes"] = tuple(indexes)
    extra = doc.get("extra_arguments", {})
    if not isinstance(extra, dict) or len(extra) > 16:
        raise GatewayConfigError("backend.extra_arguments must be an object of at most 16 keys")
    for key, value in extra.items():
        if not _ARGUMENT_RE.fullmatch(key) or key == doc.get("query_argument", "query"):
            raise GatewayConfigError("backend.extra_arguments has an invalid argument name")
        if not (
            isinstance(value, (bool, int))
            or (isinstance(value, str) and len(value) <= 256 and _TEMPLATE_CHARS_RE.fullmatch(value))
        ):
            raise GatewayConfigError(f"backend.extra_arguments.{key} must be a constant")
    doc["extra_arguments"] = dict(extra)
    macros = doc.get("allowed_macros", [])
    if (
        not isinstance(macros, list)
        or len(macros) > 128
        or not all(isinstance(m, str) and _MACRO_NAME_RE.fullmatch(m) for m in macros)
        or len(set(macros)) != len(macros)
    ):
        raise GatewayConfigError("backend.allowed_macros must be a list of distinct macro names")
    doc["allowed_macros"] = tuple(macros)
    if not isinstance(doc.get("allow_unverified_macros", False), bool):
        raise GatewayConfigError("backend.allow_unverified_macros must be true or false")
    if "macro_source" in doc:
        doc["macro_source"] = macro_source_from_doc(doc["macro_source"])
    path = doc.get("result_path", ["results"])
    if (
        not isinstance(path, list)
        or len(path) > 4
        or not all(isinstance(k, str) and 0 < len(k) <= 64 for k in path)
    ):
        raise GatewayConfigError("backend.result_path must be a list of at most 4 keys")
    doc["result_path"] = tuple(path)
    templates = doc["templates"]
    if not isinstance(templates, list) or not 0 < len(templates) <= MAX_TEMPLATES:
        raise GatewayConfigError(f"backend.templates must be a list of 1 to {MAX_TEMPLATES} templates")
    max_window = doc.get("max_window_s", 7 * 86400)
    max_rows = doc.get("max_rows", 100)
    built = tuple(
        template_from_doc(
            t,
            i,
            allowed_indexes=doc["allowed_indexes"],
            max_window_s=max_window,
            max_rows=max_rows,
            allowed_macros=doc["allowed_macros"],
        )
        for i, t in enumerate(templates)
    )
    for fault in template_set_faults(list(enumerate(built)), doc.get("allow_unverified_macros", False), most):
        raise GatewayConfigError(fault)
    doc["templates"] = built
    if "catalogue" in doc:
        # Here and not above: the catalogue's rules are written over this module's.
        if TYPE_CHECKING or __package__:
            from rosetta.gateways.splunk_catalogue import catalogue_from_doc
        else:
            from splunk_catalogue import catalogue_from_doc
        if doc.get("result_source", "auto") == "text":
            raise GatewayConfigError("backend.catalogue needs rows: backend.result_source may not be text")
        doc["catalogue"] = catalogue_from_doc(doc["catalogue"], doc["allowed_indexes"])
    return SplunkBackend(**doc)


def limit_defaults(mode: str) -> dict[str, float]:
    """The limits a file that leaves them out gets, for the caller mode it is served in."""
    return {**LIMIT_DEFAULTS, **(BEARER_LIMIT_DEFAULTS if mode == "bearer" else {})}


def checked_backend(config: GatewayConfig, most: int) -> SplunkBackend:
    """The `backend` section, and what holds between it and the limits."""
    backend = backend_from_config(config, most)
    if backend.timeout_s >= config.limits.tool_timeout_s:
        # The backend call must end, with the gateway's own code, before the call is cancelled.
        raise GatewayConfigError("backend.timeout_s must be below limits.tool_timeout_s")
    if backend.max_rows > config.limits.max_rows:
        raise GatewayConfigError("backend.max_rows must be at most limits.max_rows")
    return backend


def backend_from_document(doc: object, mode: str, most: int) -> SplunkBackend:
    """The whole file as the gateway takes it at its start in `mode`, or the GatewayConfigError it
    stops with. What only the running pod can see is not checked here: its secrets, the site names,
    the Splunk server and the macros."""
    return checked_backend(config_from_document(
        doc, GATEWAY, require_auth=mode == "oidc", limit_defaults=limit_defaults(mode)), most)
