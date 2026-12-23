"""The composer of the general Splunk search (ADR-0015 D2 as amended, proposed): a request of checked
parts and the site's catalogue in, one search out. It sends nothing and reads no clock.

A request is data: a form, a source, fields by the catalogue's names, values, a time and a number of
rows. No part of it is search text. A value is refused outside its kind's characters, never escaped,
and stands only inside double quotes; every field name in the search is the catalogue's own. The
index and the time are written here, and the rest passes the lint every site template passes
(splunk.lint_search).

What a search silently leaves out is what makes a right one misleading, so:
- a group whose event lacks the field is counted under NO_VALUE, never dropped;
- a filter that an event without the field can neither pass nor fail (`_Filter.lossy`) counts those events, in
  one row of its own (`left_out`) or, where rows are events, by a second search;
- numbers are compared as numbers, whatever zeros an event writes before them;
- an event that no source of `around` accounts for is shown as such.

Times come from Splunk as seconds and are turned into the site's time by the gateway; days and hours are
computed from the site's zone rule, so the Splunk user's own time zone never matters."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo

from rosetta.gateways.config_file import GatewayConfigError
from rosetta.gateways.splunk_catalogue import (
    _ALWAYS_INDEXED,
    CLOCK,
    VALUE_RES,
    Catalogue,
    Field,
    Source,
)
from rosetta.gateways.splunk_file import (
    _TIME_RE,
    COUNT_NO_VALUE,
    CountFilter,
    IndexedCount,
    lint_search,
)

FORMS: Final = ("rows", "top", "over_time", "seen", "compare", "around")
OPS: Final = ("is", "is_not", "starts_with", "exists", "at_least", "at_most", "word")
MEASURES: Final = ("sum", "avg", "min", "max", "dc")
MAX_ROWS: Final = 100
DEFAULT_ROWS: Final = 50
MAX_FILTERS: Final = 8
MAX_VALUES: Final = 16
MAX_BY: Final = 3
MAX_SHOW: Final = 12
MAX_AROUND: Final = 4
EVERY_MINUTES: Final = (1, 5, 15, 30, 60, 240, 1440)
WHAT_CHARS: Final = 200
DAY_S: Final = 86400
# The groups one count beside the search may bring.
COUNT_ROWS: Final = 100
# A group's value where the event has no such field. Splunk's own counting form uses its own word.
NO_VALUE: Final = "no_value"
_ANY: Final = frozenset({"form", "source", "filters", "rows"})
_WINDOW: Final = frozenset({"earliest", "latest"})
_TAKES: Final[Mapping[str, frozenset[str]]] = {
    "rows": _ANY | _WINDOW | {"show", "order"},
    "top": _ANY | _WINDOW | {"by", "measure", "min_count"},
    "over_time": _ANY | _WINDOW | {"by", "measure", "every_minutes"},
    "seen": _ANY | _WINDOW | {"by", "min_count"},
    "compare": _ANY | {"by", "measure", "before", "after", "only"},
    "around": (_ANY - {"source"}) | {"sources", "at", "minutes"},
}
KEYS: Final = frozenset().union(*_TAKES.values())
_EXACT_RE: Final = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2})?(?:Z|[+-][0-9]{2}:?[0-9]{2})?)?")
_WEEKDAYS: Final = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")


class Refused(Exception):
    """A request that is not run. The text is for the model: fixed words, numbers and the catalogue's
    own open names, never anything the request held."""


def need(ok: object, why: str) -> None:
    if not ok:
        raise Refused(why)


# --- time ------------------------------------------------------------------------------------


def moment(spec: object, now: int, zone: ZoneInfo) -> int:
    """The second a request's time names, at most a day ahead: relative as in a site template, with its
    snaps in the site's zone, or an exact date and time, in the site's zone unless it states its own
    offset."""
    try:
        return min(_moment(spec, now, zone), now + DAY_S)
    except (OverflowError, ValueError):
        raise Refused("that date or time does not exist") from None


def _moment(spec: object, now: int, zone: ZoneInfo) -> int:
    need(isinstance(spec, str) and len(spec) <= 32, "a time is a text such as -4h, -1d@d, now or 2026-01-31T14:30")
    assert isinstance(spec, str)
    if (match := _TIME_RE.fullmatch(spec)) is not None:
        count, unit, snap, bare = match.groups()
        at = datetime.fromtimestamp(now, zone)
        if count is not None:
            if unit in ("d", "w"):  # calendar days: the same time of day over a clock change
                at = (at.replace(tzinfo=None) - timedelta(days=int(count) * (7 if unit == "w" else 1))).replace(tzinfo=zone)
            else:
                at = datetime.fromtimestamp(now - int(count) * {"s": 1, "m": 60, "h": 3600}[unit], zone)
        return _snapped(at, snap or bare)
    need(_EXACT_RE.fullmatch(spec), "a time is relative, such as -4h, -1d@d or now, or exact, such as 2026-01-31T14:30")
    at = datetime.fromisoformat(spec)
    return int((at if at.tzinfo is not None else at.replace(tzinfo=zone)).timestamp())


def _snapped(at: datetime, unit: str | None) -> int:
    if unit is None or unit == "s":
        return int(at.timestamp())
    if unit in ("m", "h"):
        # On the clock of the moment itself, so an hour that occurs twice snaps to its own start.
        past = at.second + (at.minute * 60 if unit == "h" else 0)
        return int(at.timestamp()) - past
    day = at.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    if unit == "w":  # Splunk's week starts on Sunday
        day = (day.replace(tzinfo=None) - timedelta(days=(day.weekday() + 1) % 7)).replace(tzinfo=at.tzinfo)
    return int(day.timestamp())


def shown_time(seconds: float, zone: ZoneInfo) -> str:
    return datetime.fromtimestamp(int(seconds), zone).isoformat()


def _offset(seconds: int, zone: ZoneInfo) -> int:
    found = datetime.fromtimestamp(seconds, zone).utcoffset()
    return 0 if found is None else int(found.total_seconds())


def offset_steps(zone: ZoneInfo, start: int, end: int) -> list[tuple[int, int]]:
    """The site's offsets from UTC between two times: (the first second after it, the offset)."""
    steps: list[tuple[int, int]] = []
    low = start
    while low < end:
        high = min(low + DAY_S, end)
        if _offset(low, zone) != _offset(high, zone):
            a, b = low, high
            while b - a > 1:
                middle = (a + b) // 2
                a, b = (middle, b) if _offset(middle, zone) == _offset(low, zone) else (a, middle)
            steps.append((b, _offset(low, zone)))
        low = high
    return [*steps, (end, _offset(end, zone))]


@dataclass(frozen=True)
class Window:
    start: int
    end: int

    def text(self, zone: ZoneInfo) -> str:
        return f"from {shown_time(self.start, zone)} to {shown_time(self.end, zone)}"

    @property
    def spl(self) -> str:
        return f"earliest={self.start} latest={self.end}"


# --- a composed search -------------------------------------------------------------------------


@dataclass(frozen=True)
class Column:
    """One column of the answer: its name in the search, its name in the rows, how it is read."""

    spl: str
    name: str
    read: str = "text"


@dataclass(frozen=True)
class Composed:
    """One request turned into searches. `spl` is the search; `left_spl` counts the events a filter could not
    test, where the rows are events. `price` is the most `spl` and `left_spl` read by the catalogue's events a
    day, as if no filter narrowed them: how rare a value is, only the index can say. `first` asks it, one
    count for each source and period; `uncounted` is the part of the price it cannot answer for, and
    `reading` how often each event is read. `advice` says what may pass, for a number of events."""

    form: str
    sources: tuple[Source, ...]
    windows: tuple[Window, ...]
    spl: str
    rows: int
    columns: tuple[Column, ...]
    price: int
    uncounted: int = 0
    reading: int = 1
    from_index: bool = False
    fields: tuple[str, ...] = ()
    lossy: tuple[str, ...] = ()
    left_spl: str | None = None
    first: tuple[str, ...] = ()
    # For each source, the filters that name where events come from, not what they say, and the systems asked for:
    # whether a feed was running is asked with these.
    feeds: tuple[tuple[CountFilter, ...], ...] = ()
    asked: tuple[tuple[str, ...], ...] = ()
    # The first indexed field held to a value, the rarest by the catalogue: what an empty answer asks after.
    held: tuple[Field, CountFilter] | None = None
    notes: tuple[str, ...] = ()
    advice: Callable[[float], str] = lambda _events: ""


@dataclass(frozen=True)
class _Filter:
    field: Field | None
    op: str
    values: tuple[str, ...]

    @property
    def number(self) -> bool:
        return self.field is not None and self.field.kind == "number"

    @property
    def lossy(self) -> bool:
        """Whether an event that holds nothing to compare neither passes nor fails."""
        return self.op in ("is_not", "at_least", "at_most") or (
            self.op == "is" and self.number and self.field is not None and self.field.digits is None)

    @property
    def lost(self) -> str:
        """What an event lacks that the filter could not test."""
        assert self.field is not None
        return f"number in {self.field.name}" if self.number else self.field.name

    @property
    def by_index(self) -> bool:
        """Whether the index alone can decide it."""
        return self.field is not None and self.op in ("is", "is_not", "starts_with", "exists") and (
            self.field.indexed if self.op == "exists" else self.field.narrows)

    def terms(self, source: Source) -> str | None:
        """What the search itself can look for; None for a filter that only its events can decide."""
        if self.op == "word":
            return "(" + " OR ".join(f'"{v}"' for v in self.values) + ")"
        assert self.field is not None
        if self.lossy:
            return None
        return self.counted().spl({}) if self.op != "exists" else f"({self.field.splunk}=*)"

    def counted(self) -> CountFilter:
        assert self.field is not None
        values = tuple(f"{v}*" for v in self.values) if self.op == "starts_with" else self.values
        return CountFilter(self.field.splunk, values, negated=self.op == "is_not")

    def verdict(self) -> str:
        """For a lossy filter: "y" when the event passes, "n" when it does not, "-" with nothing to compare."""
        assert self.field is not None
        name = f"'{self.field.splunk}'"
        if self.op in ("is", "is_not") and self.number:
            # Without the zeros of a stated width: in an expression a number stands as one.
            same = " OR ".join(f"tonumber({name})={plain_number(v)}" for v in self.values)
            passes, fails = ("y", "n") if self.op == "is" else ("n", "y")
            return f'case(isnull(tonumber({name})),"-",{same},"{passes}",true(),"{fails}")'
        if self.op == "is_not":
            listed = ",".join(f'"{v.lower()}"' for v in self.values)
            return f'case(isnull({name}),"-",in(lower({name}),{listed}),"n",true(),"y")'
        sign = ">=" if self.op == "at_least" else "<="
        return f'case(isnull(tonumber({name})),"-",tonumber({name}){sign}{self.values[0]},"y",true(),"n")'

    @property
    def share(self) -> float:
        """The part of the source's events one value typically selects, to order filters by: no price rests on it."""
        if self.field is None or self.op != "is" or not self.field.narrows:
            return 1.0
        return min(1.0, (self.field.share or 1.0) * len(self.values))


def plain_number(value: str) -> str:
    return Field("", "", "number").written(value)


def _whole_word(phrase: str) -> str:
    """The pattern of a phrase between word ends, as the index splits words. A sign stands in a class of
    its own, so it needs no backslash and means only itself."""
    plain = "".join(c if c.isalnum() or c == " " else f"[{c}]" for c in phrase.lower())
    return f"(^|[^a-z0-9]){plain}([^a-z0-9]|$)"


def _names(fields: Sequence[Field]) -> str:
    return ", ".join(f.name for f in fields)


def _open(source: Source, name: object, use: str) -> Field:
    found = source.fields.get(name) if isinstance(name, str) else None
    if found is None or not found.open:
        # One sentence for a hidden field and for one that does not exist: which it is stays unsaid.
        raise Refused(f"{use} names a field that is not open in source {source.name}; its fields: {_names(source.opened)}")
    return found


def _texts(values: object) -> tuple[str, ...]:
    need(isinstance(values, list) and len(values) <= MAX_VALUES, f"values is a list of at most {MAX_VALUES} values")
    assert isinstance(values, list)
    out = [str(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v for v in values]
    need(all(isinstance(v, str) for v in out), "a value is a text or a number")
    return tuple(dict.fromkeys(out))


_KIND_TEXT: Final = {
    "name": "1 to 64 letters, digits and _ . : # $ @ / - with no blank and no wildcard",
    "number": "a plain number",
    "text": "whole words, 1 to 64 letters, digits, blanks and _ . : # $ @ / = + - with no wildcard",
}


def _filter(source: Source, one: object) -> _Filter:
    need(isinstance(one, dict) and set(one) <= {"field", "op", "values"}, 'a filter has "field", "op" and "values"')
    assert isinstance(one, dict)
    op = one.get("op", "is")
    need(op in OPS if isinstance(op, str) else False, f"op is one of {', '.join(OPS)}")
    values = _texts(one.get("values", []))
    if op == "word":
        need(source.word_search is not None, f"word search is not open for source {source.name}")
        need(one.get("field") in (None, source.word_search), f"word looks in {source.word_search} only")
        need(values and all(VALUE_RES["text"].fullmatch(v) for v in values), f"word takes {_KIND_TEXT['text']}")
        assert source.word_search is not None
        return _Filter(source.fields[source.word_search], op, values)
    field = _open(source, one.get("field"), "a filter")
    if op == "exists":
        need(not values, "exists takes no values")
        return _Filter(field, op, ())
    need(values, f"{op} needs values")
    if op in ("at_least", "at_most"):
        need(field.kind == "number" and len(values) == 1, f"{op} takes one number, on a field of kind number")
    elif op == "starts_with":
        need(field.kind == "name" and all(len(v) >= 3 for v in values), "starts_with takes at least 3 characters, on a"
             " field of kind name")
    else:
        need(field.kind != "text", f"{field.name} holds free text: use word")
    need(all(VALUE_RES[field.kind].fullmatch(v) for v in values), f"a value of {field.name} is {_KIND_TEXT[field.kind]}")
    if field.kind == "number":
        try:
            values = tuple(dict.fromkeys(field.written(v) if op in ("is", "is_not") else plain_number(v) for v in values))
        except ValueError:
            raise Refused(f"a value of {field.name} is a whole number of at most {field.digits} digits") from None
    return _Filter(field, op, values)


def _select(source: Source) -> str:
    return " ".join(one.spl({}) for one in source.select)


def _index(source: Source) -> str:
    return f'index="{source.index}"'


def _checked(text: str) -> str:
    """`text`, once it passed the lint of every site template."""
    try:
        lint_search(text, {}, "the composed search")
    except GatewayConfigError:
        raise Refused("the request has too many parts for one search; use fewer filters, values or fields") from None
    return text


def count_spl(
    source: Source, window: Window, where: Sequence[CountFilter], *, select: Sequence[CountFilter] | None = None,
    by: str = "sourcetype",
) -> str:
    """How many of the source's events pass `where`, from the index alone, in the accepted counting
    form (ADR-0015, amended 2026-12-22): grouped by one field, usually the sourcetype every event has.
    `select` stands in for the source's own terms where the index does not know them all."""
    count = IndexedCount((*(source.select if select is None else select), *where), (by,))
    _checked(" ".join(one.spl({}) for one in count.where))
    return count.spl(f"{_index(source)} {window.spl}", {}) + f" | head {COUNT_ROWS}"


def _hours(seconds: float) -> str:
    if seconds >= 3600:
        return f"{int(seconds // 3600)} hours" if seconds >= 7200 else "1 hour"
    return f"{max(1, int(seconds // 60))} minutes"


def _advice(form: str, catalogue: Catalogue, sources: Sequence[Source], held: Sequence[_Filter],
            seconds: float, events: float) -> str:
    """What may make a search of so many events pass: a time range of so much, an indexed filter by name,
    which is counted first, or the counting form that reads no event."""
    ways = []
    passes = seconds * catalogue.max_events / events
    if form == "around":
        if passes >= 120:
            ways.append(f"at most {int(passes // 120)} minutes around the time")
        ways += ["fewer sources"] if len(sources) > 1 else []
    elif passes >= 60:
        ways.append(f"{'two periods of together' if form == 'compare' else 'a time range of'} at most {_hours(passes)}")
    source = sources[0]
    done = {f.field.name for f in held if f.field is not None and f.op == "is"}
    if len(sources) == 1:
        narrow = [f for f in source.opened if source.countable and f.narrows and f.share and f.name not in done
                  and events * f.share <= catalogue.max_events]
        if narrow:
            ways.append(f"a filter (is) on one of the indexed fields {_names(narrow)}")
    if source.countable and form in ("top", "over_time", "seen"):
        ways.append("form top without a measure, with only indexed fields in by and in filters"
                    f" ({_names([f for f in source.opened if f.narrows])}), which reads no events")
    return "; or ".join(ways) if ways else "a shorter time range together with a filter on an indexed field"


def _clock(zone: ZoneInfo, windows: Sequence[Window]) -> str:
    steps = offset_steps(zone, windows[0].start, windows[-1].end)
    parts = [f"_time<{until},{offset}" for until, offset in steps[:-1]]
    offset = f"case({','.join(parts)},true(),{steps[-1][1]})" if parts else str(steps[-1][1])
    return f"t_off={offset}, t_loc=_time+t_off"


_CLOCK_SPL: Final = {
    "day": "floor(t_loc/86400)", "weekday": "(floor(t_loc/86400)+4)%7", "hour": "floor((t_loc%86400)/3600)",
}


class _Search:
    """The parts of one request that every form shares."""

    def __init__(self, catalogue: Catalogue, request: Mapping[str, Any], now: int, without: Sequence[str]) -> None:
        self.catalogue, self.request, self.now, self.without = catalogue, request, now, without
        self.form: str = request["form"]
        self.notes: list[str] = []
        self.sources = self._sources()
        self.source = self.sources[0]
        self.windows = self._windows()
        rows = request.get("rows", DEFAULT_ROWS)
        need(type(rows) is int and 0 < rows <= MAX_ROWS, f"rows is a whole number from 1 to {MAX_ROWS}")
        self.rows: int = rows
        given = request.get("filters", [])
        need(isinstance(given, list) and len(given) <= MAX_FILTERS, f"filters is a list of at most {MAX_FILTERS} filters")
        self.per_source = [[_filter(source, one) for one in given] for source in self.sources]
        for built in self.per_source:
            # The system first, then what the index narrows, then the rest.
            built.sort(key=lambda f: (f.field is None or f.field.name != self.source.system_field, f.share == 1.0))
        self.filters = self.per_source[0]
        self.lossy = [f for f in self.filters if f.lossy]
        self.used: dict[str, None] = dict.fromkeys(
            f.field.name for f in self.filters if f.field is not None)
        for source, built in zip(self.sources, self.per_source, strict=True):
            for one in {f.field.name: f.field for f in built if f.field is not None and not f.lossy}.values():
                if one.digits is not None and any(f.field is one and f.op == "is" for f in built):
                    self.notes.append(f"Only events that write {one.name} with {one.digits} digits are found.")
                if one.present is not None and one.present < 1:
                    self.notes.append(f"By the catalogue about {max(0.1, round(one.present * 100, 1)):g}% of the events of"
                                      f" {source.name} have {one.name}; the others are not in this result.")
        for one in {f.field.name: f.field for f in self.lossy if f.op == "is" and f.field is not None}.values():
            self.notes.append(f"The filter on {one.name} compares the number in every event read, so it did not make the search"
                              " smaller.")

    def _sources(self) -> tuple[Source, ...]:
        known = self.catalogue.sources
        names = self.request.get("sources") if self.form == "around" else [self.request.get("source")]
        need(isinstance(names, list) and 0 < len(names) <= MAX_AROUND and all(isinstance(n, str) for n in names)
             and set(names) <= set(known) and len(set(names)) == len(names),
             f"{f'sources is a list of 1 to {MAX_AROUND}' if self.form == 'around' else 'source is one'} of:"
             f" {', '.join(known)}")
        assert isinstance(names, list)
        return tuple(known[n] for n in names)

    def _period(self, given: Mapping[str, Any], usual: str) -> Window:
        zone = self.catalogue.zone
        start, end = moment(given.get("earliest", usual), self.now, zone), moment(given.get("latest", "now"), self.now, zone)
        need(start < end, "the start of the time range must be before its end")
        need(start < self.now, "the time range is in the future")
        return Window(start, end)

    def _windows(self) -> tuple[Window, ...]:
        request = self.request
        found: tuple[Window, ...]
        if self.form == "around":
            minutes = request.get("minutes", 10)
            need(type(minutes) is int and 0 < minutes <= 60, "minutes is a whole number from 1 to 60")
            at = moment(request.get("at"), self.now, self.catalogue.zone)
            need(at - minutes * 60 < self.now, "the time is in the future")
            found = (Window(at - minutes * 60, at + minutes * 60),)
        elif self.form == "compare":
            periods = []
            for name in ("before", "after"):
                given = request.get(name)
                need(isinstance(given, dict) and set(given) == {"earliest", "latest"},
                     'compare takes "before" and "after", each {"earliest": ..., "latest": ...}')
                assert isinstance(given, dict)
                periods.append(self._period(given, "-1d"))
            first, second = periods
            need(first.end <= second.start, '"before" must end when "after" starts, or earlier')
            if abs((first.end - first.start) - (second.end - second.start)) > 60:
                self.notes.append("The two periods are not equally long.")
            found = (first, second)
        else:
            found = (self._period(request, self.source.usual),)
        for source in self.sources:
            need(found[0].start >= self.now - (source.kept_days + 1) * DAY_S,
                 f"source {source.name} is kept for {source.kept_days} days in Splunk; what is older is gone from it, which"
                 " does not show that nothing happened then")
        return found

    # --- price ---

    def _seconds(self, window: Window) -> int:
        """The time a window covers, up to now: later there is nothing to read."""
        return max(1, min(window.end, self.now) - window.start)

    def price(self) -> tuple[float, float, tuple[str, ...], int]:
        """(the events read when no filter narrows them, the part of them no count can answer for, the counts
        that tell the rest, how often each event is read)."""
        # The events a filter could not test are counted by a second search of the same size.
        reading = 2 if self.form == "rows" and self.lossy else 1
        whole = unknown = 0.0
        first = []
        for source, filters in zip(self.sources, self.per_source, strict=True):
            where = [f.counted() for f in filters if f.by_index and not f.lossy]
            for window in self.windows:
                reads = source.events_per_day * self._seconds(window) / DAY_S * reading
                whole += reads
                if source.countable and where:
                    first.append(count_spl(source, window, where))
                else:
                    unknown += reads
        return whole, unknown, tuple(first), reading

    def feeds(self) -> dict[str, Any]:
        """The filters that name where events come from: the source's system, and what Splunk itself writes
        of an event's origin."""
        feeds, asked = [], []
        for source, filters in zip(self.sources, self.per_source, strict=True):
            named = [(f.op, f.field.name, f.counted()) for f in filters if f.field is not None
                     and f.op in ("is", "is_not", "starts_with")
                     and (f.field.name == source.system_field or f.field.splunk in _ALWAYS_INDEXED)]
            systems = [counted.values for op, name, counted in named if op == "is" and name == source.system_field]
            feeds.append(tuple(counted for _, _, counted in named))
            asked.append(systems[0] if len(systems) == 1 else ())
        return {"feeds": tuple(feeds), "asked": tuple(asked)}

    def held(self) -> list[_Filter]:
        """The filters that hold an indexed field to values, the rarest first, the system last."""
        found = [f for f in self.filters if f.op == "is" and f.field is not None and f.field.narrows]
        return sorted(found, key=lambda f: (f.field is not None and f.field.name == self.source.system_field, f.share))

    # --- text ---

    def by(self, most: int, *, least: int = 0) -> list[str]:
        given = self.request.get("by", [])
        given = [given] if isinstance(given, str) else given
        need(isinstance(given, list) and least <= len(given) <= most and all(isinstance(n, str) for n in given)
             and len(set(given)) == len(given), f"by is a list of {least} to {most} different fields")
        for name in given:
            if name not in CLOCK:
                self.used[_open(self.source, name, "by").name] = None
        return list(given)

    def measure(self) -> tuple[str, str] | None:
        """(the function, the expression of the value), None when events are counted."""
        given = self.request.get("measure")
        if given is None:
            return None
        need(isinstance(given, dict) and set(given) == {"what", "field"} and isinstance(given["what"], str)
             and given["what"] in MEASURES, f'measure is {{"what": one of {", ".join(MEASURES)}, "field": a field}}')
        what, name = given["what"], given["field"]
        if isinstance(name, str) and name in CLOCK:
            need(what == "dc", f"{name} can only be counted (dc)")
            return what, _CLOCK_SPL[name]
        field = _open(self.source, name, "measure")
        self.used[field.name] = None
        need(what == "dc" or field.kind == "number", f"{what} needs a field of kind number")
        return what, f"'{field.splunk}'" if what == "dc" else f"tonumber('{field.splunk}')"

    def scope(self) -> str:
        names = sorted({_index(source) for source in self.sources})
        index = names[0] if len(names) == 1 else f"({' OR '.join(names)})"
        if len(self.windows) == 1:
            return f"{index} {self.windows[0].spl}"
        return f"{index} ({' OR '.join(f'({w.spl})' for w in self.windows)})"

    def terms(self, source: Source, filters: Sequence[_Filter]) -> str:
        """The source's own terms, the filters', and the systems the caller found silent, which are left out;
        "" stands for the events that name no system."""
        text = " ".join([_select(source), *(t for f in filters if (t := f.terms(source)) is not None)])
        if self.without:
            system = source.fields[source.system_field or ""].splunk
            named = tuple(value for value in self.without if value)
            text += f" ({system}=*)" if "" in self.without else ""
            text += f" NOT {CountFilter(system, named).spl({})}" if named else ""
        return text

    def body(self, *, clock: bool, untested: bool | None = None) -> str:
        """The terms and the steps every form starts with. The events a lossy filter cannot test stay,
        marked `left_out`; `untested` keeps only those (True) or only the tested ones (False)."""
        text = self.terms(self.source, self.filters)
        for one in self.filters:
            if one.op == "word" and one.field is not None:
                # The word is looked for in the whole event; only the opened text may decide, or a
                # word search would tell of a hidden field.
                found = " OR ".join(f"match(lower('{one.field.splunk}'),\"{_whole_word(v)}\")" for v in one.values)
                text += f" | where {found}"
        if self.lossy:
            text += f" | eval t_ok={'.'.join(f.verdict() for f in self.lossy)} | where NOT like(t_ok,\"%n%\")"
            text += ' | eval left_out=if(like(t_ok,"%-%"),1,0)'
            if untested is not None:
                text += f" | where left_out={int(untested)}"
        if clock:
            text += f" | eval {_clock(self.catalogue.zone, self.windows)}"
        return text

    def group(self, name: str) -> tuple[str, Column]:
        """The assignment of one group's column: an event without the field gets NO_VALUE, and one that
        is left out joins no group."""
        spl = f"g_{name}"
        value = _CLOCK_SPL[name] if name in CLOCK else f"coalesce('{self.source.fields[name].splunk}',\"{NO_VALUE}\")"
        return (f'{spl}=if(left_out=1,"-",{value})' if self.lossy else f"{spl}={value}",
                Column(spl, name, name if name in CLOCK else "text"))

    def composed(self, text: str, columns: Sequence[Column], *, rows: int | None = None) -> Composed:
        price, uncounted, first, reading = self.price()
        held = self.held()
        seconds = sum(map(self._seconds, self.windows))
        rows = self.rows if rows is None else rows
        return Composed(
            form=self.form, sources=self.sources, windows=self.windows,
            # One row more than asked says whether there are more, and one is the events left out.
            spl=f"search {self.scope()} {_checked(text)} | head {rows + 1 + bool(self.lossy)}",
            rows=rows, columns=tuple(columns), price=int(price), uncounted=int(uncounted), reading=reading,
            fields=tuple(self.used), lossy=tuple(dict.fromkeys(f.lost for f in self.lossy)), first=first,
            held=(held[0].field, held[0].counted()) if held and held[0].field is not None else None,
            notes=tuple(self.notes), **self.feeds(),
            advice=lambda events: _advice(self.form, self.catalogue, self.sources, self.filters, seconds, max(1.0, events)),
        )


def compose(catalogue: Catalogue, request: object, now: int, without: Sequence[str] = ()) -> Composed:
    """The search of `request` at `now`; Refused, with what to change, when any part is outside the
    catalogue or its own rule. The price is stated, not judged: the caller may first count. `without` are
    systems of its source whose events a comparison leaves out, each a value of kind name or ""."""
    assert all(not value or VALUE_RES["name"].fullmatch(value) for value in without)
    need(isinstance(request, dict), "the request is one JSON object")
    assert isinstance(request, dict)
    form = request.get("form")
    need(isinstance(form, str) and form in FORMS, f"form is one of {', '.join(FORMS)}")
    assert isinstance(form, str)
    extra = set(request) - _TAKES[form]
    if extra:
        named = sorted(str(k) for k in extra if k in KEYS)
        raise Refused(f"form {form} takes only {', '.join(sorted(_TAKES[form]))}"
                      + (f", not {', '.join(named)}" if named else ""))
    search = _Search(catalogue, request, now, without)
    return _FORMS[form](search)


def _rows(search: _Search) -> Composed:
    source, given = search.source, search.request.get("show")
    show = [f.name for f in source.opened[:8]] if given is None else given
    need(isinstance(show, list) and 0 < len(show) <= MAX_SHOW and all(isinstance(n, str) for n in show)
         and len(set(show)) == len(show), f"show is a list of 1 to {MAX_SHOW} different fields")
    # The time is always shown, whatever the request calls it.
    fields = [_open(source, name, "show") for name in show if name not in ("time", "_time")]
    order = search.request.get("order", "newest")
    need(order in ("newest", "oldest") if isinstance(order, str) else False, "order is newest or oldest")
    columns = [Column("t_when", "time", "time"), *(Column(f"g_{f.name}", f.name) for f in fields)]
    search.used.update(dict.fromkeys(f.name for f in fields))
    shown = "".join(f", g_{f.name}='{f.splunk}'" for f in fields)
    text = search.body(clock=False, untested=False if search.lossy else None)
    text += f" | sort {search.rows + 1} {'-' if order == 'newest' else '+'}num(_time) | eval t_when=_time{shown}"
    text += f" | table {', '.join(c.spl for c in columns)}"
    found = search.composed(text, columns)
    if search.lossy:
        left = _checked(search.body(clock=False, untested=True) + " | stats count AS n_events")
        found = replace(found, left_spl=f"search {search.scope()} {left} | head 1")
    return found


def _min_count(search: _Search, *, marked: bool = True) -> str:
    """The step that keeps the larger groups, and the row of the events left out where there is one."""
    least = search.request.get("min_count")
    if least is None:
        return ""
    need(type(least) is int and 0 < least < 10**9, "min_count is a whole number above 0")
    search.notes.append(f"Only groups of at least {least} events are listed.")
    return f" | where n_events>={least}" + (" OR left_out=1" if search.lossy and marked else "")


def _grouped(search: _Search, names: Sequence[str], columns: Sequence[Column]) -> str:
    """The BY clause of a form: the left-out mark first, then its columns."""
    fields = [*(["left_out"] if search.lossy else []), *(c.spl for c in columns), *names]
    return f" BY {', '.join(fields)}" if fields else ""


def _figures(measure: tuple[str, str] | None) -> tuple[str, str, list[Column]]:
    """(the assignment before, the functions, the columns) of a count or a measure. A measure states
    how many of the group's events held a number, for the rest are in no sum."""
    events = Column("n_events", "events", "number")
    if measure is None:
        return "", "count AS n_events", [events]
    what, value = measure
    return (f", m_value={value}", f"count AS n_events, {what}(m_value) AS n_value, count(m_value) AS n_with",
            [Column("n_value", "value", "number"), events, Column("n_with", "with_value", "number")])


def _left_first(search: _Search) -> str:
    return "-num(left_out), " if search.lossy else ""


def _top(search: _Search) -> Composed:
    names = search.by(MAX_BY, least=1)
    measure = search.measure()
    if (counted := _from_index(search, names, measure)) is not None:
        return counted
    built = [search.group(name) for name in names]
    columns = [column for _, column in built]
    extra, functions, figures = _figures(measure)
    text = search.body(clock=True) + f" | eval {', '.join(a for a, _ in built)}{extra}"
    text += f" | stats {functions}{_grouped(search, [], columns)}{_min_count(search)}"
    if measure is None:
        order = "-num(n_events)"
    else:
        # A group without any number comes last, whichever way the values are sorted.
        text += " | eval t_none=if(isnull(n_value),1,0)"
        order = f"+num(t_none), {'+' if measure[0] == 'min' else '-'}num(n_value)"
    text += f" | sort {search.rows + 2} {_left_first(search)}{order}"
    return search.composed(text, [*columns, *figures])


def _from_index(search: _Search, names: Sequence[str], measure: object) -> Composed | None:
    """The count whose groups and filters are all indexed, in the accepted counting form: it reads no
    event, so it has no price. None when any part needs the events."""
    source = search.source
    groups = [source.fields[name] for name in names if name not in CLOCK]
    if (
        measure is not None or len(groups) != len(names) or not source.countable or not all(f.indexed for f in groups)
        or not all(f.by_index for f in search.filters)
    ):
        return None
    where = [one.counted() for one in search.filters]
    count = IndexedCount((*source.select, *where), tuple(f.splunk for f in groups))
    _checked(" ".join(one.spl({}) for one in count.where))
    columns = [*(Column(f.splunk, f.name) for f in groups), Column("n_events", "events", "number")]
    after = f"| rename count AS n_events{_min_count(search, marked=False)} | sort {search.rows + 1} -num(n_events)"
    text = f'{count.spl(f"{_index(source)} {search.windows[0].spl}", {})} {_checked(after)}'
    left = None
    if search.lossy:
        # What fails the other filters is not asked after; what lacks any excluded field is left out.
        keep = [f.counted() for f in search.filters if not f.lossy]
        missing = [CountFilter(f.field.splunk, negated=True) for f in search.lossy if f.field is not None]
        if len({one.field for one in missing}) == 1:
            left = count_spl(source, search.windows[0], [*keep, missing[0]])
    held = search.held()
    return Composed(
        form=search.form, sources=search.sources, windows=search.windows, spl=f"{text} | head {search.rows + 1}",
        rows=search.rows, columns=tuple(columns), price=0, from_index=True, fields=tuple(search.used),
        lossy=tuple(dict.fromkeys(f.lost for f in search.lossy)), left_spl=left, **search.feeds(),
        held=(held[0].field, held[0].counted()) if held and held[0].field is not None else None, notes=tuple(search.notes),
    )


def _over_time(search: _Search) -> Composed:
    names = search.by(1)
    every = search.request.get("every_minutes", 60)
    need(type(every) is int and every in EVERY_MINUTES, f"every_minutes is one of {', '.join(map(str, EVERY_MINUTES))}")
    window = search.windows[0]
    periods = (window.end - window.start) // (every * 60) + 1
    if periods > search.rows:
        fits = next((e for e in EVERY_MINUTES if (window.end - window.start) // (e * 60) + 1 <= search.rows), None)
        raise Refused(f"that is {periods} periods and rows allows {search.rows}: use "
                      + (f"every_minutes {fits}" if fits else f"at most {search.rows - 1} days")
                      + (f", or rows up to {MAX_ROWS}" if search.rows < MAX_ROWS else ""))
    whole_days = every == 1440
    period = "floor(t_loc/86400)" if whole_days else f"floor(t_loc/{every * 60})*{every * 60}-t_off"
    built = [(f"g_period={f'if(left_out=1,0,{period})' if search.lossy else period}",
              Column("g_period", "period", "day" if whole_days else "time")), *(search.group(name) for name in names)]
    columns = [column for _, column in built]
    extra, functions, figures = _figures(search.measure())
    text = search.body(clock=True) + f" | eval {', '.join(a for a, _ in built)}{extra}"
    text += f" | stats {functions}{_grouped(search, [], columns)}"
    text += f" | sort {search.rows + 2} {_left_first(search)}+num(g_period)"
    search.notes.append("A period without any event has no row; the first and the last period may be cut by the time range.")
    return search.composed(text, [*columns, *figures])


def _seen(search: _Search) -> Composed:
    built = [search.group(name) for name in search.by(MAX_BY)]
    columns = [column for _, column in built]
    clock = any(column.read in CLOCK for column in columns)
    text = search.body(clock=clock) + (f" | eval {', '.join(a for a, _ in built)}" if built else "")
    text += f" | stats count AS n_events, min(_time) AS n_first, max(_time) AS n_last{_grouped(search, [], columns)}"
    text += f" | where n_events>0{_min_count(search)} | sort {search.rows + 2} {_left_first(search)}-num(n_last)"
    return search.composed(text, [*columns, Column("n_first", "first_seen", "time"), Column("n_last", "last_seen", "time"),
                                  Column("n_events", "events", "number")])


def _compare(search: _Search) -> Composed:
    built = [search.group(name) for name in search.by(MAX_BY, least=1)]
    columns = [column for _, column in built]
    measure, only = search.measure(), search.request.get("only")
    need(only in (None, "before", "after") if only is None or isinstance(only, str) else False, "only is before or after")
    first, second = search.windows
    text = search.body(clock=True)
    # Each event is given its period by its own time, so a time range Splunk read otherwise adds nothing.
    text += (f' | eval t_period=case(_time>={first.start} AND _time<{first.end},"b",'
             f'_time>={second.start} AND _time<{second.end},"a",true(),"-") | where t_period!="-"')
    text += f" | eval {', '.join(a for a, _ in built)}, c_before=if(t_period=\"b\",1,0), c_after=if(t_period=\"a\",1,0)"
    functions = "sum(c_before) AS n_before, sum(c_after) AS n_after"
    figures = [Column("n_before", "events_before", "number"), Column("n_after", "events_after", "number")]
    compared = "n_after-n_before"
    if measure is not None:
        what, value = measure
        text += f' | eval m_value={value} | eval m_before=if(t_period="b",m_value,null()), m_after=if(t_period="a",m_value,null())'
        functions += f", {what}(m_before) AS v_before, {what}(m_after) AS v_after"
        figures = [Column("v_before", "before", "number"), Column("v_after", "after", "number"),
                   Column("n_change", "change", "number"), *figures]
        compared = "v_after-v_before"
    else:
        figures.append(Column("n_change", "change", "number"))
    text += f" | stats {functions}{_grouped(search, [], columns)}"
    if only is not None:
        gone = "n_after" if only == "before" else "n_before"
        text += f" | where {gone}=0" + (" OR left_out=1" if search.lossy else "")
        search.notes.append(f'Only groups with events in "{only}" and none in the other period are listed.')
    text += f" | eval n_change={compared}, t_size=coalesce(abs(n_change),n_before+n_after)"
    text += f" | sort {search.rows + 2} {_left_first(search)}-num(t_size)"
    return search.composed(text, [*columns, *figures])


def _around(search: _Search) -> Composed:
    for built in search.per_source:
        need(all(f.op in ("is", "starts_with", "exists") for f in built), "around takes only the filters is, starts_with"
             " and exists")
    parts, names, whats = [], [], []
    for source, filters in zip(search.sources, search.per_source, strict=True):
        parts.append(f"({search.terms(source, filters)})")
        match = [f"lower(index)=\"{source.index.lower()}\"" if len(search.sources) > 1 else "true()"]
        match += [f"in(lower('{one.field}'),{','.join(chr(34) + v.lower() + chr(34) for v in one.values)})"
                  for one in source.select]
        names.append(f'{" AND ".join(match)},"{source.name}"')
        fields = [source.fields[n] for n in source.summary] or list(source.opened[:4])
        search.used.update(dict.fromkeys(f.name for f in fields))
        # coalesce: one missing part must not make the whole text empty and drop the event.
        joined = '." ".'.join(f"\"{f.name}=\".coalesce('{f.splunk}',\"-\")" for f in fields)
        whats.append(f't_source="{source.name}",{joined}')
    text = parts[0] if len(parts) == 1 else f"({' OR '.join(parts)})"
    text += f' | eval t_source=case({",".join(names)},true(),"unmatched")'
    text += f' | eval t_what=substr(case({",".join(whats)},true(),"-"),1,{WHAT_CHARS})'
    text += " | stats count AS n_events, min(_time) AS n_first, max(_time) AS n_last BY t_source, t_what"
    text += f" | sort {search.rows + 1} +num(n_events), +num(n_first)"
    search.notes.append("The rarest come first. What is near in time is not a cause.")
    return search.composed(text, [
        Column("t_source", "source"), Column("t_what", "what"), Column("n_first", "first_seen", "time"),
        Column("n_last", "last_seen", "time"), Column("n_events", "events", "number")])


_FORMS: Final = {"rows": _rows, "top": _top, "over_time": _over_time, "seen": _seen, "compare": _compare,
                 "around": _around}


# --- reading the answer ------------------------------------------------------------------------


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        found = float(value)
    except ValueError:
        return None
    return found if abs(found) < 1e15 else None


def _read(value: object, how: str, zone: ZoneInfo) -> object:
    if value is None or value == "":
        return NO_VALUE
    if how == "text":
        return NO_VALUE if value == COUNT_NO_VALUE else value
    number = _number(value)
    if number is None:
        return value
    if how == "time":
        return shown_time(number, zone)
    if how == "day":
        return (date(1970, 1, 1) + timedelta(days=int(number))).isoformat()
    if how == "weekday":
        return _WEEKDAYS[int(number) % 7]
    return int(number) if number == int(number) else round(number, 6)


@dataclass(frozen=True)
class Answer:
    rows: tuple[Mapping[str, object], ...]
    more: bool
    left_out: int


def read_rows(composed: Composed, found: Sequence[Mapping[str, Any]], zone: ZoneInfo) -> Answer:
    """The rows under the catalogue's names with their times in the site's zone, whether more matched
    than were asked for, and the events a filter could not test. Nothing but the search's own columns is
    taken from a row."""
    rows, left = [], 0
    for row in found:
        if composed.lossy and _number(row.get("left_out")) == 1:
            both = (_number(row.get(key)) or 0 for key in ("n_events", "n_before", "n_after"))
            left += int(sum(both))
            continue
        rows.append({c.name: _read(row.get(c.spl), c.read, zone) for c in composed.columns})
    return Answer(tuple(rows[: composed.rows]), len(rows) > composed.rows, left)
