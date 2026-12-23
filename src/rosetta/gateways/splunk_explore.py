"""The general Splunk search as the agent's tool (ADR-0015 D2 as amended, proposed): offered to the
agent's caller while the gateway's configuration holds a `catalogue`.

One call: compose the request (splunk_compose.py), judge its price before anything is sent, count
from the index first wherever only a filter could make the search small enough, search, and say in fixed
words what the rows leave out and what an empty answer means. A comparison first asks the index which systems
sent events in both periods: one that did not is left out, for nothing is gone there that a silent feed
does not explain. A refusal is an answer, not an error: it says what may pass. The searches of one call run
one after the other in the call's own slot, and each beside the first counts in the gateway's rates.

The audit line names the form, the sources and the fields by the catalogue's names, and never a value."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Final

from rosetta.gateways.common import Tool, ToolContext, ToolOutput
from rosetta.gateways.config_file import GatewayError
from rosetta.gateways.splunk import attribution_comment, result_output, run_search
from rosetta.gateways.splunk_catalogue import MAX_FIELDS, VALUE_RES, Catalogue, describe
from rosetta.gateways.splunk_compose import (
    COUNT_ROWS,
    DAY_S,
    FORMS,
    NO_VALUE,
    Answer,
    Composed,
    Refused,
    Window,
    compose,
    count_spl,
    read_rows,
)
from rosetta.gateways.splunk_file import COUNT_LINE, COUNT_NO_VALUE, ROW_CAP_LINE

if TYPE_CHECKING:
    from rosetta.gateways.splunk import SplunkMcpClient

log = logging.getLogger("gateway.splunk")

TOOL_NAME: Final = "splunk_explore"
# How the line after the frame starts when no search was run (the agent reads it: splunk_explore.py there).
REFUSED_PREFIX: Final = "The search was not run: "
# The same after the gateway asked the index for a count: that call reached Splunk, so it is a call made.
COUNTED_PREFIX: Final = "After a count from the index the search was not run: "
# The longest one count beside the main search may take, or several of one purpose together, and the time kept free before the caller is
# answered whatever happens; with less than LEAST_S left, nothing more is asked.
COUNT_TIMEOUT_S: Final = 10.0
MARGIN_S: Final = 1.0
LEAST_S: Final = 1.0
# The most characters of a note. The agent writes it into one line of its answer beside what was asked for, and
# reads no line above 2,048 characters back from a chat (a test holds the two together).
NOTE_MAX: Final = 1440

# PROPOSED TEXTS, PENDING THE MAINTAINER: what the model reads after the rows.
TOO_WIDE: Final = "it would read about {events} events and one search may read {most}. It may pass with {advice}."
TOO_WIDE_COUNTED: Final = (
    "it would read {events} events and one search may read {most}. It may pass with {advice}."
)
NOT_COUNTED: Final = (
    "it may read about {events} events, one search may read {most}, and the count that could have shown fewer gave no"
    " answer. It may pass with {advice}."
)
WINDOW_LINE: Final = "Time range {window}, in the site's time."
LEFT_LINE: Final = "{events} events have no {fields}, so that filter could not test them: they are not in these rows."
LEFT_UNKNOWN: Final = "Events that have no {fields} are not in these rows; how many could not be counted."
NO_VALUE_LINE: Final = NO_VALUE + " stands for events that have no such field."
NOTHING: Final = "No event matched."
SILENT: Final = (
    "Source {source} has no event at all in the time range {window}: its feed may be late or stopped, or its name in the"
    " catalogue may be wrong, so nothing can be concluded."
)
SILENT_OF: Final = (
    "Source {source} has no event at all from {feed} in the time range {window}: that feed may be late or stopped, or the"
    " name may be written differently, so nothing can be concluded about it."
)
# Where the note is too long otherwise: what may explain a silent feed is left out, never that it is silent.
SILENT_SHORT: Final = "Source {source} has no event at all in the time range {window}, so nothing can be concluded."
SILENT_OF_SHORT: Final = (
    "Source {source} has no event at all from {feed} in {when}, so nothing can be concluded about it."
)
SPEAKS: Final = "Source {source} has {events} events in that time range, so its feed was running."
SPEAKS_OF: Final = "Source {source} has {events} events from {feed} in that time range, so that feed was running."
SPEAKS_FROM: Final = "Source {source} has {events} events in that time range, from {feed}. Of any other {field} nothing is known."
SPEAKS_TYPE: Final = (
    "The sourcetype of source {source} has {events} events in that time range; whether they are of this source was not checked."
)
COMPARE_WITHOUT: Final = (
    "The rows leave out {feed}: source {source} has no event at all from it in the period {window}, so nothing can be"
    " concluded about what changed or is gone there."
)
COMPARE_NOTHING: Final = (
    "Nothing was compared: source {source} has no event at all from {feed} in the period {window}, so nothing can be"
    " concluded about what changed or is gone."
)
COMPARE_UNKNOWN: Final = (
    "Whether every feed was running in both periods could not be checked, so a group without events in one period does not"
    " show that it is gone."
)
NOT_ASKED: Final = "Whether source {source} has any event in that time range could not be checked."
NEVER_SEEN: Final = (
    "By Splunk's index no event of the last {days} days holds that {field}: it may be written differently there, for"
    " example SB37 and not B37, or with leading zeros. Form top by {field} shows how values are written."
)
NEVER_SEEN_SHORT: Final = "By Splunk's index no event of the last {days} days holds that {field}."
SEEN_ELSEWHEN: Final = "That {field} does occur in the last {days} days, in {events} events."
NO_PROOF: Final = "This does not show that it did not happen."
NO_ROW_OF: Final = "No row came from {sources}; whether that feed was running was not checked."
LEFT_AWAY: Final = "Further remarks on this search, left out for space: {count}."
LEFT_AWAY_NARROWS: Final = " Of these, {count} say what else is not in this result."


def tool_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"request": {"type": "object", "description": "One request of checked parts."}},
        "required": ["request"],
        "additionalProperties": False,
    }


# A system's name that may stand in a line of the gateway; another one is not repeated.
_SYSTEM_RE: Final = re.compile(r"[A-Za-z0-9#$@_-]{1,16}")
_SYSTEMS_NAMED: Final = 8


@dataclass(frozen=True)
class Said:
    """One statement of a note: its forms, each shorter than the one before. A `spare` one may be left out as a
    whole; what is silent, not compared, not tested or not checked is none. One that `narrows` says which
    events or groups are not in the rows: it goes last, and the note says that such a one is left out."""

    forms: tuple[str, ...]
    spare: bool = False
    narrows: bool = False


def note_of(lines: Sequence[Said]) -> str:
    """The statements as one note of at most NOTE_MAX characters. One that is too long names fewer systems and
    fields and counts the others, then gives shorter reasons, and then leaves spare statements out, the last
    first, and says how many. The last statement stays the last: the agent reads the row cap there."""
    texts: list[str] = []
    for at in range(max(len(line.forms) for line in lines)):
        texts = [line.forms[min(at, len(line.forms) - 1)] for line in lines]
        if len(" ".join(texts)) <= NOTE_MAX:
            break
    spare = sorted((at for at, line in enumerate(lines) if line.spare), key=lambda at: (not lines[at].narrows, at))
    kept, gone = texts, set[int]()
    while spare and len(" ".join(kept)) > NOTE_MAX:
        gone.add(spare.pop())
        narrowing = sum(lines[at].narrows for at in gone)
        away = LEFT_AWAY.format(count=len(gone)) + (LEFT_AWAY_NARROWS.format(count=narrowing) if narrowing else "")
        kept = [away if at == min(gone) else text for at, text in enumerate(texts) if at not in gone or at == min(gone)]
    return " ".join(kept)


def _feed_said(field: str, systems: Sequence[str], most: int = _SYSTEMS_NAMED) -> str:
    """Systems in the gateway's own words: "" is the events that name none."""
    named = [s for s in systems if _SYSTEM_RE.fullmatch(s)][:most]
    more = len([s for s in systems if s]) - len(named)
    parts = [f"{field} {', '.join(named)}"] if named else []
    parts += [f"{more} {'more' if named else 'whose name is not shown'}"] if more else []
    return " and ".join([*parts, *([f"events without {field}"] if "" in systems else [])])


def _of_feeds(text: str, feeds: Callable[[int], str], *, short: str = "", spare: bool = False, **facts: Any) -> Said:
    """A statement about feeds: with the names a note usually holds, then with one, then in its short form."""
    fewer = feeds(1)
    return Said((text.format(feed=feeds(_SYSTEMS_NAMED), **facts), text.format(feed=fewer, **facts),
                 *([short.format(feed=fewer, **facts)] if short else [])), spare)


@dataclass(frozen=True)
class Feed:
    """What the index knows of a source in one time range: its events, by system where the source names them
    (in upper case, "" for the events that name none)."""

    total: int
    systems: Mapping[str, int]


class _Call:
    """One call's searches, one after the other."""

    def __init__(self, client: SplunkMcpClient, catalogue: Catalogue, ctx: ToolContext) -> None:
        self.client, self.backend, self.catalogue, self.ctx = client, client.backend, catalogue, ctx
        self.searches = 0
        self._feeds: dict[str, Feed | None] = {}

    def _whole(self, spl: str) -> str:
        if not self.backend.search_prefix:
            spl = spl.removeprefix("search ")
        if self.backend.attribution_comment:
            spl += " " + attribution_comment(self.ctx.sub_hash, self.ctx.request_id)
        return spl

    async def rows(self, composed: Composed) -> Sequence[Mapping[str, Any]]:
        self.searches += 1
        result = await run_search(self.client, self._whole(composed.spl), self.ctx)
        found = result_output(self.backend, result, composed.rows + 2).rows
        if found is None:
            raise GatewayError("upstream_protocol")
        return found

    def count_ends(self) -> float:
        """When a count that starts now, or several of one purpose, must have ended."""
        return asyncio.get_running_loop().time() + min(COUNT_TIMEOUT_S, self.backend.timeout_s)

    async def number(self, spl: str, ends_at: float | None = None) -> int | None:
        """The events one counting search finds; None when it was not asked or gave no answer."""
        found = await self.counts(spl, ends_at)
        return None if found is None else _total(found)

    async def counts(self, spl: str, ends_at: float | None = None) -> Sequence[Mapping[str, Any]] | None:
        """The rows of one counting search; None when it was not asked or gave no answer."""
        loop = asyncio.get_running_loop()
        left_s = (self.count_ends() if ends_at is None else ends_at) - loop.time()
        if self.ctx.ends_at is not None:
            left_s = min(left_s, self.ctx.ends_at - loop.time() - MARGIN_S)
        if left_s < LEAST_S or self.ctx.abandoned.is_set() or not self.ctx.again():
            return None
        self.searches += 1
        deadline = loop.time() + left_s
        try:
            async with asyncio.timeout_at(deadline):
                result = await self.client.run_query(self._whole(spl), deadline)
            return result_output(self.backend, result, COUNT_ROWS).rows
        except (TimeoutError, GatewayError):
            return None

    async def feed(self, composed: Composed, at: int, window: Window, ends_at: float | None = None) -> Feed | None:
        """Whether the feeds the request asks of were running: the events of source number `at` under the filters that
        name where events come from, and no other. Asked once for a time range."""
        source = composed.sources[at]
        select = source.select if source.countable else tuple(s for s in source.select if s.field == "sourcetype")
        by = source.fields[source.system_field].splunk if source.system_field else "sourcetype"
        spl = count_spl(source, window, composed.feeds[at], select=select, by=by)
        if spl not in self._feeds:
            rows = await self.counts(spl, ends_at)
            total = None if rows is None or len(rows) >= COUNT_ROWS else _total(rows)
            systems: dict[str, int] = {}
            for row in rows or () if source.system_field else ():
                name = str(row.get(by, COUNT_NO_VALUE))
                name = "" if name == COUNT_NO_VALUE else name.upper()
                systems[name] = systems.get(name, 0) + (_total([row]) or 0)
            self._feeds[spl] = None if total is None else Feed(total, systems)
        return self._feeds[spl]

    def _of(self, composed: Composed, at: int, most: int = _SYSTEMS_NAMED) -> str:
        """The feeds the request asks of, in words; "" when it asks of the whole source."""
        source, asked = composed.sources[at], composed.asked[at]
        if asked and source.system_field:
            return _feed_said(source.system_field, asked, most)
        names = [f.name for f in source.fields.values() if f.splunk in {one.field for one in composed.feeds[at]}]
        more = [f"{len(names) - most} more"] if len(names) > most else []
        return f"the {' and '.join([*names[:most], *more])} asked for" if names else ""

    async def feed_lines(self, composed: Composed, at: int, window: Window, stated: bool = False) -> tuple[list[Said], bool]:
        """What is known of a source's feeds in a time range, and whether one asked of was silent; `stated`: the
        note names the silent ones already."""
        source, asked = composed.sources[at], composed.asked[at]
        feed, of = await self.feed(composed, at, window), self._of(composed, at)
        field = source.system_field or ""
        facts: dict[str, Any] = {"source": source.name, "window": window.text(self.catalogue.zone)}
        # With one time range the note has named it; with two each statement says which.
        when = "that time range" if len(composed.windows) == 1 else f"the time range {facts['window']}"
        if feed is None:
            return [Said((NOT_ASKED.format(**facts),))], False
        if feed.total == 0 and not of:
            return [Said((SILENT.format(**facts), SILENT_SHORT.format(**facts)), stated)], True
        if feed.total == 0:
            return [_of_feeds(SILENT_OF, lambda most: self._of(composed, at, most), short=SILENT_OF_SHORT, spare=stated,
                              when=when, **facts)], True
        silent = [s for s in asked if s.upper() not in feed.systems]
        spoke = [s for s in asked if s not in silent]
        lines = [_of_feeds(SILENT_OF, lambda most: _feed_said(field, silent, most), short=SILENT_OF_SHORT, spare=stated,
                           when=when, **facts)] if silent else []
        if not source.countable:
            lines.append(Said((SPEAKS_TYPE.format(events=feed.total, **facts),), True))
        elif of:
            lines.append(_of_feeds(
                SPEAKS_OF, lambda most: _feed_said(field, spoke, most) if spoke else self._of(composed, at, most),
                spare=True, events=feed.total, **facts))
        elif field:
            lines.append(_of_feeds(SPEAKS_FROM, lambda most: _feed_said(field, sorted(feed.systems), most), spare=True,
                                   events=feed.total, field=field, **facts))
        else:
            lines.append(Said((SPEAKS.format(events=feed.total, **facts),), True))
        return lines, bool(silent)

    async def both_periods(self, composed: Composed) -> tuple[list[Said], tuple[str, ...], bool]:
        """Before a comparison: (what it says of silent feeds, the systems it must leave out, whether anything is left to
        compare). A system counts as silent when either period holds no event of it at all."""
        source, ends_at = composed.sources[0], self.count_ends()
        feeds = [await self.feed(composed, 0, window, ends_at) for window in composed.windows]
        periods = list(zip(composed.windows, feeds, strict=True))
        lines = [] if source.countable and None not in feeds else [Said((COMPARE_UNKNOWN,))]
        facts: dict[str, Any] = {"source": source.name}
        empty = [w for w, feed in periods if feed is not None and feed.total == 0]
        if empty:
            of = f"any {source.system_field}" if source.system_field else "its feed"
            return [_of_feeds(COMPARE_NOTHING, lambda most: self._of(composed, 0, most) or of,
                              window=w.text(self.catalogue.zone), **facts) for w in empty], (), False
        if source.system_field is None or None in feeds:
            return lines, (), True
        every = dict.fromkeys(s.upper() for s in composed.asked[0])
        every |= dict.fromkeys(s for _, feed in periods if feed is not None for s in sorted(feed.systems))
        silent: list[str] = []
        said = []
        for window, feed in periods:
            absent = [s for s in every if feed is not None and s not in feed.systems]
            silent += absent
            if absent:
                said.append((partial(_feed_said, source.system_field, absent), window.text(self.catalogue.zone)))
        # A name that no search may hold cannot be left out of one.
        left = set(every) - set(silent)
        runs = bool(left) and all(not s or VALUE_RES["name"].fullmatch(s) for s in silent)
        text = COMPARE_WITHOUT if runs else COMPARE_NOTHING
        return ([*(_of_feeds(text, feeds, window=window, **facts) for feeds, window in said), *lines],
                tuple(dict.fromkeys(silent)), runs)

    async def nothing(self, composed: Composed, now: int, stated: bool) -> list[Said]:
        """What an empty answer means: a silent feed, a value that never occurs, or neither. `stated`: the note
        names the silent feeds already."""
        lines, silent = [Said((NOTHING,))], False
        for at in range(len(composed.sources)):
            for window in composed.windows:
                said, quiet = await self.feed_lines(composed, at, window, stated)
                lines += said
                silent = silent or quiet
        if composed.held is not None and composed.sources[0].countable and not silent:
            field, held = composed.held
            source = composed.sources[0]
            kept = Window(now - source.kept_days * DAY_S, now)
            seen = await self.number(count_spl(source, kept, (held,)))
            if seen is not None:
                lines.append(Said(tuple(
                    text.format(field=field.name, days=source.kept_days, events=seen)
                    for text in ((SEEN_ELSEWHEN,) if seen else (NEVER_SEEN, NEVER_SEEN, NEVER_SEEN_SHORT)))))
        return [*lines, Said((NO_PROOF,))]


def _total(rows: Sequence[Mapping[str, Any]]) -> int | None:
    """The sum of the rows' counts; None when a row holds none, for a part is not the whole."""
    total = 0
    for row in rows:
        value = row.get("count", row.get("n_events"))
        try:
            total += int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
    return total


# A list of the catalogue's names in a refusal.
_LISTED_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,31}(?:, [a-z][a-z0-9_]{0,31})+")


def refusal_text(reason: str, *, counted: bool = False) -> str:
    """Why a search was not run, in at most NOTE_MAX characters: its lists hold as many names as fit, and count the others."""
    text = whole = f"{COUNTED_PREFIX if counted else REFUSED_PREFIX}{reason}{'' if reason.endswith('.') else '.'}"
    for most in range(MAX_FIELDS, 0, -1):
        if len(text) <= NOTE_MAX:
            break

        def fewer(found: re.Match[str], most: int = most) -> str:
            names = found[0].split(", ")
            return found[0] if len(names) <= most else f"{', '.join(names[:most])} and {len(names) - most} more"

        text = _LISTED_RE.sub(fewer, whole)
    return text


def _refusal(reason: str, *, counted: bool = False) -> ToolOutput:
    text = refusal_text(reason, counted=counted)
    return ToolOutput(rows=[], continuation=lambda _shown: text)


async def _too_wide(call: _Call, composed: Composed) -> tuple[str | None, bool]:
    """(why the search may not run, whether the index already says that nothing matches). How rare a value is
    in the catalogue is no proof: a search that only its filters could make small enough is counted first."""
    most = call.catalogue.max_events
    if composed.price <= most:
        return None, False
    if composed.uncounted > most or not composed.first:
        return TOO_WIDE.format(events=composed.price, most=most, advice=composed.advice(composed.price)), False
    counted, ends_at = 0, call.count_ends()
    for spl in composed.first:
        found = await call.number(spl, ends_at)
        if found is None:
            return NOT_COUNTED.format(events=composed.price, most=most, advice=composed.advice(composed.price)), False
        counted += found
    reads = counted * composed.reading + composed.uncounted
    if reads > most:
        return TOO_WIDE_COUNTED.format(events=reads, most=most, advice=composed.advice(reads)), False
    return None, counted == 0 and not composed.uncounted


async def _after(call: _Call, composed: Composed, answer: Answer | None, now: int, compared: Sequence[Said],
                 stated: bool, counted_none: bool) -> list[Said]:
    """The fixed statements after the rows; `answer` None for a comparison that was not made. `compared` are those
    about its two periods, `stated` whether they name every silent system, and `counted_none` says that only the
    index was asked and it counts nothing."""
    lines = [Said((WINDOW_LINE.format(window=" and ".join(w.text(call.catalogue.zone) for w in composed.windows)),)), *compared]
    if answer is None:
        return [*lines, Said((NO_PROOF,))]
    left: int | None = answer.left_out
    if composed.lossy and not counted_none:
        if composed.left_spl is not None:
            left = await call.number(composed.left_spl)
        elif composed.from_index:
            left = None
        fields = [" or ".join(composed.lossy)]
        fields += [f"{composed.lossy[0]} or {len(composed.lossy) - 1} more"] if len(composed.lossy) > 2 else []
        if left is None:
            lines.append(Said(tuple(LEFT_UNKNOWN.format(fields=one) for one in fields)))
        elif left:
            lines.append(Said(tuple(LEFT_LINE.format(events=left, fields=one) for one in fields)))
    if not answer.rows:
        lines += await call.nothing(composed, now, stated)
    else:
        for at, asked in enumerate(composed.asked):
            if len(asked) > 1 and composed.form != "compare":
                # Rows of one system say nothing of another that was asked for too.
                said, silent = await call.feed_lines(composed, at, composed.windows[0])
                lines += said if silent else []
        if composed.form == "around" and not answer.more:
            absent = [s.name for s in composed.sources if all(row["source"] != s.name for row in answer.rows)]
            lines += [Said((NO_ROW_OF.format(sources=", ".join(absent)),))] if absent else []
    if any(NO_VALUE in row.values() for row in answer.rows):
        lines.append(Said((NO_VALUE_LINE,)))
    lines += [Said((one,), True, one.startswith("Only ") or one.endswith("not in this result.")) for one in composed.notes]
    if composed.from_index or counted_none:
        lines.append(Said((COUNT_LINE,)))
    if answer.more:
        lines.append(Said((ROW_CAP_LINE,)))
    return lines


def explore_tools(client: SplunkMcpClient, clock: Callable[[], float] = time.time) -> list[Tool]:
    """The general search, or nothing while the configuration holds no catalogue."""
    catalogue = client.backend.catalogue
    if catalogue is None:
        return []

    async def handler(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
        request, now = args["request"], int(clock())
        call = _Call(client, catalogue, ctx)
        line: dict[str, object] = {"action": "splunk_explore", "request_id": ctx.request_id, "sub_hash": ctx.sub_hash,
                                   "form": request.get("form") if request.get("form") in FORMS else "unknown"}
        decision = "failed"
        try:
            try:
                composed = compose(catalogue, request, now)
            except Refused as exc:
                decision = "request_refused"
                return _refusal(str(exc))
            line |= {"sources": [s.name for s in composed.sources], "fields": list(composed.fields),
                     "from_index": composed.from_index, "price": composed.price}
            reason, nothing = await _too_wide(call, composed)
            if reason is not None:
                decision = "price_refused"
                return _refusal(reason, counted=call.searches > 0)
            compared, without, runs = list[Said](), tuple[str, ...](), True
            if composed.form == "compare" and not nothing:
                compared, without, runs = await call.both_periods(composed)
                composed = compose(catalogue, request, now, without) if without and runs else composed
            found = await call.rows(composed) if runs and not nothing else []
            answer = read_rows(composed, found, catalogue.zone) if runs else None
            text = note_of(await _after(call, composed, answer, now, compared, bool(without), nothing))
            rows = answer.rows if answer is not None else ()
            decision = "rows" if rows else "nothing" if runs else "not_compared"
            return ToolOutput(rows=rows, continuation=lambda _shown: text)
        finally:
            log.info(json.dumps({**line, "decision": decision, "searches": call.searches}))

    return [Tool(name=TOOL_NAME, description=describe(catalogue)[0], input_schema=tool_schema(), handler=handler,
                 meta={"explore_sources": {s.name: [f.name for f in s.opened] for s in catalogue.sources.values()}})]
