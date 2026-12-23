"""The catalogue of the general Splunk search (ADR-0015 D2 as amended, proposed): what the model may
ask of which source. It is the `catalogue` section of the gateway's own configuration file, written by
the site and read once at start; a wrong one stops the start with the place and the reason.

Everything is on the safe side until the file says otherwise: a field is hidden until it is opened,
a source has no word search until a field of text is named for it, and a field counts as indexed only
where the file says so (`--check-catalogue --run` compares that with Splunk). Contract:
docs/team-tools.md#splunk-explore.

The gateway reads it as a part of its file (splunk_file.py), and so do validate and deploy on the bastion:
it runs on Python 3.9 with the standard library alone, there as a plain module beside that one."""

from __future__ import annotations

import io
import re
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final
from zoneinfo import ZoneInfo

if TYPE_CHECKING or __package__:
    from rosetta.gateways.config_file import GatewayConfigError
    from rosetta.gateways.splunk_file import (
        _COUNT_FIELD_RE,
        _COUNT_RESERVED,
        _INDEX_RE,
        _TIME_OR_INDEX_RE,
        CountFilter,
        _agent_text_ok,
        time_bounds,
    )
else:  # On the bastion: the files beside this one, whatever `rosetta` the host has installed.
    from config_file import GatewayConfigError
    from splunk_file import (
        _COUNT_FIELD_RE,
        _COUNT_RESERVED,
        _INDEX_RE,
        _TIME_OR_INDEX_RE,
        CountFilter,
        _agent_text_ok,
        time_bounds,
    )

# The most events one search may read, unless the file sets its own.
MAX_EVENTS: Final = 2_000_000
MAX_SOURCES: Final = 12
MAX_FIELDS: Final = 40
MAX_SELECT: Final = 4
MAX_EXAMPLES: Final = 5
MAX_SUMMARY: Final = 6
ABOUT_MAX: Final = 160
MAX_DIGITS: Final = 12
KINDS: Final = ("name", "number", "text")
# What a value of a kind may hold. Refused outside it, never escaped or repaired: no quote, pipe,
# bracket, backslash, backtick, wildcard, comma or line break, and ASCII only.
VALUE_RES: Final[Mapping[str, re.Pattern[str]]] = {
    "name": re.compile(r"[A-Za-z0-9_.:#$@/-]{1,64}"),
    "number": re.compile(r"-?[0-9]{1,12}(?:\.[0-9]{1,6})?"),
    "text": re.compile(r"[A-Za-z0-9_.:#$@/=+-](?:[A-Za-z0-9_.:#$@/=+ -]{0,62}[A-Za-z0-9_.:#$@/=+-])?"),
}
# Groups the gateway computes from an event's time, in the site's time zone.
CLOCK: Final = ("day", "weekday", "hour")
# Column names of the results, which no field may take.
_COLUMNS: Final = frozenset({
    *CLOCK, "time", "period", "events", "value", "with_value", "first_seen", "last_seen", "before", "after",
    "change", "events_before", "events_after", "source", "what",
})
# Fields Splunk writes at index time for every event.
_ALWAYS_INDEXED: Final = frozenset({"sourcetype", "source", "host"})
_NAME_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")
# A field's name in Splunk: letters, digits, "_" and dots between parts, so that it is one word of a
# search and one single-quoted name in an expression.
_SPLUNK_NAME_RE: Final = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}(?:\.[A-Za-z0-9_]{1,64}){0,4}")
_SELECT_VALUE_RE: Final = re.compile(r"[A-Za-z0-9_.:#$@/-]{1,128}")
_SOURCE_KEYS: Final = frozenset({
    "about", "index", "select", "events_per_day", "kept_days", "usual", "system_field", "summary",
    "word_search", "fields", "check", "note",
})
_FIELD_KEYS: Final = frozenset({
    "splunk_name", "kind", "about", "open", "indexed", "share", "present", "digits", "examples", "note",
})


@dataclass(frozen=True)
class Field:
    """One field of a source: `name` is the model's word for it, `splunk` Splunk's. `share` is the part of
    the source's events one typical value selects, a guide for what a refusal proposes and never a proof;
    `present` the part that holds the field at all. `digits` is the one width in which every event writes this
    number, with leading zeros."""

    name: str
    splunk: str
    kind: str
    about: str = ""
    open: bool = False
    indexed: bool = False
    share: float | None = None
    present: float | None = None
    digits: int | None = None
    examples: tuple[str, ...] = ()

    @property
    def narrows(self) -> bool:
        """Whether the index finds the events that hold one value: of a number, which Splunk's index keeps as
        text, only where every event writes it in one width."""
        return self.indexed and (self.kind != "number" or self.digits is not None)

    def written(self, value: str) -> str:
        """A number as Splunk is asked for it: in the field's width, else without a zero that says nothing.
        ValueError when the width cannot hold it."""
        sign, plain = value[:1] == "-", value.lstrip("-")
        whole, _, part = plain.partition(".")
        whole, part = whole.lstrip("0") or "0", part.rstrip("0")
        if self.digits is not None:
            if part or len(whole) > self.digits or (sign and whole != "0"):
                raise ValueError("not a number of the field's width")
            return whole.zfill(self.digits)
        plain = f"{whole}.{part}" if part else whole
        return f"-{plain}" if sign and plain != "0" else plain


@dataclass(frozen=True)
class KnownAnswer:
    """A search whose answer the person who wrote the file knows: `field` holds `value` since `earliest`."""

    field: str
    value: str
    earliest: str


@dataclass(frozen=True)
class Source:
    name: str
    about: str
    index: str
    select: tuple[CountFilter, ...]
    events_per_day: int
    kept_days: int
    usual: str
    fields: Mapping[str, Field]
    system_field: str | None = None
    summary: tuple[str, ...] = ()
    word_search: str | None = None
    check: KnownAnswer | None = None

    @property
    def opened(self) -> tuple[Field, ...]:
        """The fields a request may name, the system first, then in the file's order."""
        found = [f for f in self.fields.values() if f.open]
        return tuple(sorted(found, key=lambda f: f.name != self.system_field))

    @property
    def countable(self) -> bool:
        """Whether the index alone tells this source's events from the others of its index."""
        indexed = {f.splunk for f in self.fields.values() if f.indexed} | _ALWAYS_INDEXED
        return all(one.field in indexed for one in self.select)


def zone_from_rule(rule: str) -> ZoneInfo:
    """The time zone of a POSIX TZ rule, such as `EST5EDT,M3.2.0,M11.1.0`, the form z/OS UNIX uses too.
    The image holds no time zone database, so a zone's name could not be read; the rule is handed to
    ZoneInfo as the end rule of an otherwise empty zone file. ValueError when it is no such rule."""
    if not isinstance(rule, str) or not re.fullmatch(r"[A-Za-z]{3,8}[-+0-9][A-Za-z0-9+,./:-]{0,60}", rule):
        raise ValueError("not a POSIX time zone rule")
    # RFC 8536: a header and a body of no transition and one type, twice, and the rule between line ends.
    block = b"TZif2" + bytes(15) + struct.pack(">6l", 0, 0, 0, 0, 1, 4) + struct.pack(">lbb", 0, 0, 0) + b"UTC\0"
    return ZoneInfo.from_file(io.BytesIO(block + block + b"\n" + rule.encode("ascii") + b"\n"), key=rule)


@dataclass(frozen=True)
class Catalogue:
    zone: ZoneInfo
    max_events: int
    sources: Mapping[str, Source]


def _fail(where: str, why: str) -> GatewayConfigError:
    return GatewayConfigError(f"{where} {why}")


def _object(doc: object, where: str, keys: frozenset[str], needed: Sequence[str]) -> Mapping[str, Any]:
    if not isinstance(doc, dict):
        raise _fail(where, "must be an object")
    unknown = sorted(str(k) for k in set(doc) - keys)
    if unknown:
        raise _fail(where, f"has unknown keys: {', '.join(unknown)}")
    missing = [key for key in needed if key not in doc]
    if missing:
        raise _fail(where, f"needs {', '.join(missing)}")
    if "note" in doc and not isinstance(doc["note"], str):
        raise _fail(where, "note must be text")
    return doc


def _about(doc: Mapping[str, Any], where: str, *, empty: bool) -> str:
    """Text the agent's planner reads as it is, so it is short, printable and changes no frame."""
    text = doc.get("about", "")
    if not isinstance(text, str) or not _agent_text_ok(text, ABOUT_MAX, empty=empty):
        raise _fail(f"{where}.about", f"must be {0 if empty else 1} to {ABOUT_MAX} printable ASCII characters with no"
                                      " backtick, angle or square bracket")
    return text


def _whole(doc: Mapping[str, Any], key: str, where: str, low: int, high: int) -> int:
    value = doc[key]
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _fail(f"{where}.{key}", f"must be a whole number from {low} to {high}")
    return value


def _part(doc: Mapping[str, Any], key: str, where: str) -> float | None:
    if key not in doc:
        return None
    value = doc[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 1:
        raise _fail(f"{where}.{key}", "must be a part of the events: above 0, at most 1")
    return float(value)


def _yes(doc: Mapping[str, Any], key: str, where: str) -> bool:
    value = doc.get(key, False)
    if not isinstance(value, bool):
        raise _fail(f"{where}.{key}", "must be true or false")
    return value


def _named(value: object, where: str) -> str:
    """A field's name in Splunk; none that sets the index, the time or a word of the search language."""
    if (
        not isinstance(value, str) or not _SPLUNK_NAME_RE.fullmatch(value) or value.lower() in _COUNT_RESERVED
        or _TIME_OR_INDEX_RE.match(f"{value}=")
    ):
        raise _fail(where, "must be a plain Splunk field name: a letter, then letters, digits, _ and dots, and no name"
                           " that sets the index, the time or an option of a search")
    return value


def _field(name: object, doc: object, where: str) -> Field:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or name in _COLUMNS:
        raise _fail(where, "names a field that is not lower-case letters, digits and _ (at most 32), or that is a"
                           " column name of the results")
    at = f"{where}.{name}"
    given = _object(doc, at, _FIELD_KEYS, ("splunk_name", "kind"))
    if given["kind"] not in KINDS:
        raise _fail(f"{at}.kind", f"must be one of {', '.join(KINDS)}")
    indexed = _yes(given, "indexed", at)
    splunk = _named(given["splunk_name"], f"{at}.splunk_name")
    if indexed and not _COUNT_FIELD_RE.fullmatch(splunk):
        raise _fail(f"{at}.indexed", "must be false for a name with a dot: such a field cannot be counted from the index")
    share, present = _part(given, "share", at), _part(given, "present", at)
    digits = _whole(given, "digits", at, 1, MAX_DIGITS) if "digits" in given else None
    if digits is not None and given["kind"] != "number":
        raise _fail(f"{at}.digits", "is set only on a field of kind number")
    one = Field(name, splunk, given["kind"], _about(given, at, empty=True), _yes(given, "open", at), indexed, share, present,
                digits)
    if share is not None and not one.narrows:
        raise _fail(f"{at}.share", "is set only on an indexed field, and on a number only with digits: another one does not make"
                                   " a search smaller")
    examples = given.get("examples", [])
    if (
        not isinstance(examples, list) or len(examples) > MAX_EXAMPLES
        or not all(isinstance(v, str) and VALUE_RES[given["kind"]].fullmatch(v) for v in examples)
    ):
        raise _fail(f"{at}.examples", f"must be a list of at most {MAX_EXAMPLES} values of the field's kind")
    if examples and not one.open:
        raise _fail(f"{at}.examples", "is set only on an open field")
    return replace(one, examples=tuple(examples))


def _select(doc: object, where: str) -> tuple[CountFilter, ...]:
    if not isinstance(doc, dict) or not 0 < len(doc) <= MAX_SELECT or "sourcetype" not in doc:
        raise _fail(where, f"must name sourcetype, and at most {MAX_SELECT} fields in all, each with a list of values")
    built = []
    for position, (name, values) in enumerate(doc.items()):
        _named(name, f"{where} field {position + 1}")
        if (
            not isinstance(values, list) or not 0 < len(values) <= 8
            or not all(isinstance(v, str) and _SELECT_VALUE_RE.fullmatch(v) for v in values)
        ):
            raise _fail(f"{where}.{name}", "must be a list of 1 to 8 values of A-Z a-z 0-9 _ . : # $ @ / -")
        built.append(CountFilter(name, tuple(values)))
    return tuple(built)


def _source(name: object, doc: object, allowed_indexes: Sequence[str], where: str) -> Source:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise _fail(where, "names a source that is not lower-case letters, digits and _ (at most 32)")
    at = f"{where}.{name}"
    given = _object(doc, at, _SOURCE_KEYS,
                    ("about", "index", "select", "events_per_day", "kept_days", "fields"))
    if not isinstance(given["index"], str) or not _INDEX_RE.fullmatch(given["index"]) or given["index"] not in allowed_indexes:
        raise _fail(f"{at}.index", "must be one of backend.allowed_indexes")
    if not isinstance(given["fields"], dict) or not 0 < len(given["fields"]) <= MAX_FIELDS:
        raise _fail(f"{at}.fields", f"must be an object of 1 to {MAX_FIELDS} fields")
    fields = {n: _field(n, spec, f"{at}.fields") for n, spec in given["fields"].items()}
    taken: dict[str, str] = {}
    for one in fields.values():
        if one.splunk in taken:
            # Two names for one field would let an open one show what the other hides.
            raise _fail(f"{at}.fields.{one.name}", f"names the same Splunk field as {taken[one.splunk]}")
        taken[one.splunk] = one.name
    opened = {n for n, one in fields.items() if one.open}
    if not opened:
        raise _fail(f"{at}.fields", 'opens no field: set "open": true on those every member of the group may read')

    usual = given.get("usual", "-1d")
    try:
        if not isinstance(usual, str) or time_bounds(usual)[0] <= 0:
            raise ValueError
    except ValueError:
        raise _fail(f"{at}.usual", "must be a relative time before now, such as -4h") from None

    def refer(key: str, value: object, kinds: Sequence[str]) -> str:
        if not isinstance(value, str) or value not in opened or fields[value].kind not in kinds:
            raise _fail(f"{at}.{key}", f"must name an open field of kind {' or '.join(kinds)}")
        return value

    system = refer("system_field", given["system_field"], ("name",)) if "system_field" in given else None
    if system is not None and not fields[system].indexed:
        raise _fail(f"{at}.system_field", "must name an indexed field")
    word = refer("word_search", given["word_search"], ("text",)) if "word_search" in given else None
    summary = given.get("summary", [])
    if not isinstance(summary, list) or len(summary) > MAX_SUMMARY or len(set(map(str, summary))) != len(summary):
        raise _fail(f"{at}.summary", f"must be a list of at most {MAX_SUMMARY} different open fields")
    summary = [refer("summary", one, KINDS) for one in summary]
    check = None
    if "check" in given:
        known = _object(given["check"], f"{at}.check", frozenset({"field", "value", "earliest", "note"}),
                        ("field", "value", "earliest"))
        field = refer("check.field", known["field"], ("name", "number"))
        if not isinstance(known["value"], str) or not VALUE_RES[fields[field].kind].fullmatch(known["value"]):
            raise _fail(f"{at}.check.value", "must be a value of the field's kind")
        try:
            if not isinstance(known["earliest"], str) or time_bounds(known["earliest"])[0] <= 0:
                raise ValueError
        except ValueError:
            raise _fail(f"{at}.check.earliest", "must be a relative time before now, such as -1d") from None
        check = KnownAnswer(field, known["value"], known["earliest"])
    return Source(
        name=name, about=_about(given, at, empty=False), index=given["index"], select=_select(given["select"], f"{at}.select"),
        events_per_day=_whole(given, "events_per_day", at, 1, 10**11),
        kept_days=_whole(given, "kept_days", at, 1, 3660), usual=usual, fields=fields, system_field=system,
        summary=tuple(summary), word_search=word, check=check,
    )


def catalogue_from_doc(doc: object, allowed_indexes: Sequence[str], where: str = "backend.catalogue") -> Catalogue:
    """The checked catalogue. Messages name the place and the rule; a name appears only once it
    passed its own rule, and a value never."""
    given = _object(doc, where, frozenset({"time_zone", "max_events", "sources", "note"}), ("time_zone", "sources"))
    try:
        zone = zone_from_rule(given["time_zone"])
    except ValueError:
        raise _fail(f"{where}.time_zone", "must be the site's POSIX time zone rule, such as UTC0 or"
                                          " EST5EDT,M3.2.0,M11.1.0") from None
    sources = given["sources"]
    if not isinstance(sources, dict) or not 0 < len(sources) <= MAX_SOURCES:
        raise _fail(f"{where}.sources", f"must be an object of 1 to {MAX_SOURCES} sources")
    return Catalogue(
        zone=zone,
        max_events=_whole(given, "max_events", where, 1, 10**9) if "max_events" in given else MAX_EVENTS,
        sources={n: _source(n, spec, allowed_indexes, f"{where}.sources") for n, spec in sources.items()},
    )


# --- what the model reads of it ---------------------------------------------------------------

# The most characters of the sources' lines in the tool's description, which stands in every
# planning prompt that offers the tool. Each source keeps at least its head at MAX_SOURCES sources.
DESCRIPTION_MAX: Final = 6000


def _field_text(one: Field, *, full: bool) -> str:
    marks = [one.kind] if one.kind != "name" else []
    marks += ["indexed" if one.narrows else "indexed for by only"] if one.indexed else []
    text = one.name + (f" ({', '.join(marks)})" if marks else "")
    if one.about:
        text += f" = {one.about}"
    if full and one.examples:
        text += f", such as {', '.join(one.examples)}"
    return text


def _source_text(source: Source, *, full: bool, room: int | None = None) -> tuple[str, int]:
    """One source's line and how many of its open fields the room left out, which the line says."""
    text = (
        f"{source.name}: {source.about} About {source.events_per_day} events a day, kept {source.kept_days} days."
        f" Usual start {source.usual}."
    )
    if source.system_field:
        text += f" Give {source.system_field} when it is known."
    if source.word_search:
        text += f" Word search in {source.word_search}."
    named = [_field_text(f, full=full) for f in source.opened]
    kept = len(named)

    def line() -> str:
        rest = len(named) - kept
        more = f"; and {rest} more not listed here for lack of room" if rest else ""
        return f"{text} Fields: {'; '.join(named[:kept])}{more}."

    while room is not None and kept > 1 and len(line()) > room:
        kept -= 1
    return line(), len(named) - kept


def describe(catalogue: Catalogue) -> tuple[str, int]:
    """The sources as the model reads them, one line each, within DESCRIPTION_MAX, and how many open
    fields that left out. Examples go first, then the last fields of a source over its even share;
    the line of such a source says how many are not listed."""
    sources = list(catalogue.sources.values())
    for full in (True, False):
        lines = [_source_text(s, full=full)[0] for s in sources]
        if sum(len(line) + 1 for line in lines) <= DESCRIPTION_MAX:
            return "\n".join(lines), 0
    share = DESCRIPTION_MAX // len(sources) - 1
    cut = [_source_text(s, full=False, room=share) for s in sources]
    return "\n".join(line for line, _ in cut), sum(left for _, left in cut)
