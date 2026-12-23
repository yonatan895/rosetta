"""The general Splunk search as the agent's tool (ADR-0015 D2 as amended, proposed): offered to the
agent's caller while the gateway's configuration holds a `catalogue`.

One call: compose the request (splunk_compose.py), judge its price before anything is sent, count
from the index first where the price rests on a filter that may be rare, search, and say in fixed
words what the rows leave out and what an empty answer means. A refusal is an answer, not an
error: it says what would pass. The searches of one call run one after the other in the call's own
slot, and each beside the first counts in the gateway's rates.

The audit line names the form, the sources and the fields by the catalogue's names, and never a value."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final

from rosetta.gateways.common import GatewayError, Tool, ToolContext, ToolOutput
from rosetta.gateways.splunk import (
    COUNT_LINE,
    ROW_CAP_LINE,
    attribution_comment,
    result_output,
    run_search,
)
from rosetta.gateways.splunk_catalogue import Catalogue, Source, describe
from rosetta.gateways.splunk_compose import (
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

if TYPE_CHECKING:
    from rosetta.gateways.splunk import SplunkMcpClient

log = logging.getLogger("gateway.splunk")

TOOL_NAME: Final = "splunk_explore"
# How the line after the frame starts when no search was run (the agent reads it: splunk_explore.py there).
REFUSED_PREFIX: Final = "The search was not run: "
# The same after the gateway asked the index for a count: that call reached Splunk, so it is a call made.
COUNTED_PREFIX: Final = "After a count from the index the search was not run: "
# The longest one count beside the main search may take, and the time kept free before the caller is
# answered whatever happens; with less than LEAST_S left, nothing more is asked.
COUNT_TIMEOUT_S: Final = 10.0
MARGIN_S: Final = 1.0
LEAST_S: Final = 1.0

# PROPOSED TEXTS, PENDING THE MAINTAINER: what the model reads after the rows.
TOO_WIDE: Final = "it would read about {events} events and one search may read {most}. It would pass with {advice}."
TOO_WIDE_COUNTED: Final = (
    "the index counts {events} events for its indexed filters and one search may read {most}. It would pass with {advice}."
)
NOT_COUNTED: Final = (
    "it may read about {events} events, one search may read {most}, and the count that could have shown fewer gave no"
    " answer. It would pass with {advice}."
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
SPEAKS: Final = "Source {source} has {events} events in that time range, so its feed was running."
SPEAKS_TYPE: Final = "The sourcetype of source {source} has {events} events in that time range."
NOT_ASKED: Final = "Whether source {source} has any event in that time range could not be checked."
NEVER_SEEN: Final = (
    "By Splunk's index no event of the last {days} days holds that {field}: it may be written differently there, for"
    " example SB37 and not B37, or with leading zeros. Form top by {field} shows how values are written."
)
SEEN_ELSEWHEN: Final = "That {field} does occur in the last {days} days, in {events} events."
NO_PROOF: Final = "This does not show that it did not happen."
NO_ROW_OF: Final = "No row came from {sources}; whether that feed was running was not checked."


def tool_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"request": {"type": "object", "description": "One request of checked parts."}},
        "required": ["request"],
        "additionalProperties": False,
    }


class _Call:
    """One call's searches, one after the other."""

    def __init__(self, client: SplunkMcpClient, catalogue: Catalogue, ctx: ToolContext) -> None:
        self.client, self.backend, self.catalogue, self.ctx = client, client.backend, catalogue, ctx
        self.searches = 0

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

    async def number(self, spl: str) -> int | None:
        """The events one counting search finds; None when it was not asked or gave no answer."""
        loop = asyncio.get_running_loop()
        left_s = min(COUNT_TIMEOUT_S, self.backend.timeout_s)
        if self.ctx.ends_at is not None:
            left_s = min(left_s, self.ctx.ends_at - loop.time() - MARGIN_S)
        if left_s < LEAST_S or self.ctx.abandoned.is_set() or not self.ctx.again():
            return None
        self.searches += 1
        deadline = loop.time() + left_s
        try:
            async with asyncio.timeout_at(deadline):
                result = await self.client.run_query(self._whole(spl), deadline)
            found = result_output(self.backend, result, 100).rows
        except (TimeoutError, GatewayError):
            return None
        return None if found is None else _total(found)

    async def events_of(self, source: Source, window: Window) -> str:
        """The sentence about whether the source has any event in the window."""
        select = source.select if source.countable else tuple(s for s in source.select if s.field == "sourcetype")
        found = await self.number(count_spl(source, window, (), select=select))
        if found is None:
            return NOT_ASKED.format(source=source.name)
        if found == 0:
            return SILENT.format(source=source.name, window=window.text(self.catalogue.zone))
        return (SPEAKS if source.countable else SPEAKS_TYPE).format(source=source.name, events=found)

    async def nothing(self, composed: Composed, now: int) -> list[str]:
        """What an empty answer means: a silent feed, a value that never occurs, or neither."""
        lines = [NOTHING]
        for source in composed.sources:
            for window in composed.windows:
                lines.append(await self.events_of(source, window))
        silent = any(" has no event at all " in line for line in lines)
        if composed.held is not None and composed.sources[0].countable and not silent:
            field, held = composed.held
            source = composed.sources[0]
            kept = Window(now - source.kept_days * DAY_S, now)
            seen = await self.number(count_spl(source, kept, (held,)))
            if seen is not None:
                lines.append((SEEN_ELSEWHEN if seen else NEVER_SEEN).format(
                    field=field.name, days=source.kept_days, events=seen))
        return [*lines, NO_PROOF]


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


def _refusal(reason: str, *, counted: bool = False) -> ToolOutput:
    text = f"{COUNTED_PREFIX if counted else REFUSED_PREFIX}{reason}{'' if reason.endswith('.') else '.'}"
    return ToolOutput(rows=[], continuation=lambda _shown: text)


async def _too_wide(call: _Call, composed: Composed) -> tuple[str | None, bool]:
    """(why the search may not run, whether the index already says that nothing matches)."""
    most = call.catalogue.max_events
    if composed.price <= most:
        return None, False
    facts = {"most": most, "advice": composed.advice}
    if composed.first is None:
        return TOO_WIDE.format(events=composed.price, **facts), False
    counted = await call.number(composed.first)
    if counted is None:
        return NOT_COUNTED.format(events=composed.price, **facts), False
    reads = counted * (2 if composed.left_spl else 1)
    if reads > most:
        return TOO_WIDE_COUNTED.format(events=reads, **facts), False
    return None, counted == 0


async def _after(call: _Call, composed: Composed, answer: Answer, now: int) -> list[str]:
    """The fixed lines after the rows."""
    lines = [WINDOW_LINE.format(window=" and ".join(w.text(call.catalogue.zone) for w in composed.windows))]
    left: int | None = answer.left_out
    if composed.lossy:
        if composed.left_spl is not None:
            left = await call.number(composed.left_spl)
        elif composed.from_index:
            left = None
        fields = " or ".join(composed.lossy)
        if left is None:
            lines.append(LEFT_UNKNOWN.format(fields=fields))
        elif left:
            lines.append(LEFT_LINE.format(events=left, fields=fields))
    if not answer.rows:
        lines += await call.nothing(composed, now)
    elif composed.form == "compare":
        for window, key in zip(composed.windows, ("events_before", "events_after"), strict=True):
            if not any(row.get(key) for row in answer.rows):
                lines.append(await call.events_of(composed.sources[0], window))
    elif composed.form == "around" and not answer.more:
        absent = [s.name for s in composed.sources if all(row["source"] != s.name for row in answer.rows)]
        lines += [NO_ROW_OF.format(sources=", ".join(absent))] if absent else []
    if any(NO_VALUE in row.values() for row in answer.rows):
        lines.append(NO_VALUE_LINE)
    lines += composed.notes
    if composed.from_index:
        lines.append(COUNT_LINE)
    if answer.more:
        lines.append(ROW_CAP_LINE)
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
            answer = read_rows(composed, [] if nothing else await call.rows(composed), catalogue.zone)
            text = " ".join(await _after(call, composed, answer, now))
            decision = "rows" if answer.rows else "nothing"
            return ToolOutput(rows=answer.rows, continuation=lambda _shown: text)
        finally:
            log.info(json.dumps({**line, "decision": decision, "searches": call.searches}))

    return [Tool(name=TOOL_NAME, description=describe(catalogue)[0], input_schema=tool_schema(), handler=handler,
                 meta={"explore_sources": {s.name: [f.name for f in s.opened] for s in catalogue.sources.values()}})]
