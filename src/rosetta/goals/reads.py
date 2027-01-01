"""What a goal reads: the manuals through the agent's own search, and the live tools of the chat by their own records, each with the rights
that the groups of its user have at that moment (ADR-0029).

The data and jobs of runs are refused by name, because a held-back test could be read there. A read is written down as it came: what of it the
model gets is the door's to say.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import sys
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cache, partial
from itertools import chain, zip_longest
from typing import Any

import httpx2

from rosetta.agent import splunk_explore, splunk_tool
from rosetta.agent.answer_research import screen_followup_query
from rosetta.agent.answer_tools import (
    SOURCES,
    Action,
    NamingTexts,
    gitlab_search_refused,
    project_named,
    validated_read,
)
from rosetta.agent.gitlab_tool import LIST_PROJECTS, GitLabIssue, GitLabObservation, GitLabRows
from rosetta.agent.live_reads import LiveClients, LiveTools, read_live
from rosetta.agent.live_state import audit_call, longer_wait
from rosetta.agent.manual_access import Access
from rosetta.agent.prompt_frames import EXCERPTS_DATA, data_close, data_open, neutralize_frames
from rosetta.agent.source_result import (
    SourceRead,
    SourceResult,
    age_text,
    seconds_since,
    utc_now,
)
from rosetta.agent.tool_groups import LIVE_SOURCES, refusal
from rosetta.agent.tool_guidance import Guidance
from rosetta.agent.tools import TOOLS, records
from rosetta.agent.user_groups import HEADER, UserGroups, statement
from rosetta.agent.user_message import conservative_tokens
from rosetta.coding_loop.run_ids import RUN_ID_RE
from rosetta.config import Settings
from rosetta.goals import copies, copy_texts, texts
from rosetta.goals.door import Door, names_in
from rosetta.goals.limits import Limits
from rosetta.goals.log import COPY, Log, Row, of, since
from rosetta.goals.loop import Refused, Stop, Tool, room
from rosetta.goals.refused import Statement
from rosetta.goals.rests import FIRST, not_its_own, read_texts
from rosetta.regexes import MSG_RE
from rosetta.tool_names import ALL_SOURCES as SOURCE_TOOLS
from rosetta.tool_names import JAVA_TOOL, MAP_TOOL, PROGRAM_TOOL
from rosetta.zos_lines import TOOL as LINES_TOOL
from rosetta.zos_lines import LinesWanted, lines_wanted
from rosetta.zos_names import bare
from rosetta.zos_systems import ARGUMENT, TurnSystems, every

PASSAGES, HEADINGS = 8, 40  # of one search of the manuals: shown whole, and by their headings
WORDS, BESIDE = 2, 5  # beside a finding: the messages and codes looked up, and the passages of each search for a refused statement
SEARCH_S = 60.0
FIRST_QUERY_CHARS = 500  # of the goal, in the search before the first turn
# How a tool's line writes an argument: its name, then a text, a list, a number or an object.
_ARGUMENT_RE = re.compile(r'"(\w+)": (["\[<{])')
_KINDS = {'"': "string", "[": "array", "<": "integer", "{": "object"}

type Hits = Sequence[Mapping[str, Any]]
type Search = Callable[[str, Collection[str]], Awaitable[Hits]]


def manuals(client: httpx2.AsyncClient, url: str, key: str | None = None) -> Search:
    """The search of the agent at `url`, which asks no model. With a `key`, while readers are limited (ADR-0037), it states the groups of the user, and
    each hit then has the `labels` of the whole answer."""
    def asked(body: dict[str, Any], groups: Collection[str]) -> dict[str, Any]:
        if key is None:
            return {"json": body}
        content = json.dumps(body).encode()
        return {"content": content, "headers": {
            "content-type": "application/json", HEADER.decode(): statement(key.strip().encode(), groups, "/v1/search", content)}}

    async def search(query: str, groups: Collection[str]) -> Hits:
        try:
            reply = await client.post(f"{url.rstrip('/')}/v1/search", timeout=SEARCH_S, **asked({"query": query, "limit": PASSAGES + HEADINGS}, groups))
            found = reply.raise_for_status().json()
            hits: Hits = found["hits"]
            return hits if key is None else [{**hit, "labels": found["labels"]} for hit in hits]
        except (httpx2.HTTPError, ValueError, KeyError):
            raise Refused(texts.NO_MANUALS) from None
    return search


@dataclass
class Sources:
    """What this worker can read for anybody. The places bound the reads of one source at a time, over all tasks."""

    settings: Settings
    clients: LiveClients
    catalogue: tuple[str, ...]
    search: Search | None
    facts: Mapping[str, Any] | None = None  # what `/healthz` says of the live tools; None while the mode is off
    access: Access | None = None  # who may read which manuals (ADR-0037); None: everybody reads all
    _places: dict[str, asyncio.Semaphore] = field(default_factory=dict)

    def offer(self, tools: LiveTools) -> None:
        """For the turns that begin from now on."""
        self.clients, self.catalogue, self.facts = tools.clients, tools.catalogue, tools.facts(self.settings)

    def of_now(self) -> Sources:
        """The same for one turn, which keeps the tools that it began with."""
        return replace(self)

    def place(self, source: str) -> asyncio.Semaphore:
        return self._places.setdefault(source, asyncio.Semaphore(max(1, SOURCES[source].in_flight(self.settings))))

    def permitted(self, groups: Collection[str]) -> frozenset[str]:
        """The sources that a user in these groups may read: "manuals", "splunk", or a z/OS system by its name in the systems file, which a stored
        read has with its account."""
        live = [source for source in LIVE_SOURCES if refusal(self.settings, source, groups) is None]
        if (config := self.settings.several_systems()) is not None and "zos" in live:
            live = [one for one in live if one != "zos"] + [f"zos {system}" for system in config.permitted(groups).values()]
        return frozenset(["manuals", *live])

    def known(self, source: str) -> frozenset[str]:
        """The source of a stored read as `permitted` names it now, or as it stands there where that account is there no more."""
        name, _, system = source.partition(" ")
        config = self.settings.several_systems()
        there = config.known(system) if config and system else ()
        return frozenset(f"{name} {one}" for one in there) or frozenset([source])

    def all_readable(self, reads: Iterable[Mapping[str, Any]], groups: Collection[str]) -> bool:
        """Whether a user in these groups may read every manual that these reads found. One from before there was a limit does not say which those were."""
        if self.access is None:
            return True
        may = self.access.scope(UserGroups(frozenset(groups))).labels
        return may is None or all("labels" in body and may.issuperset(body["labels"]) for body in reads if body["source"] == "manuals")

    def offered(self, groups: Collection[str], place: str = "") -> list[str]:
        """The tools that a user in these groups may use now, for a task on the system `place`; none for a user without a group."""
        may = {one.partition(" ")[0] for one in self.permitted(groups)} if groups else set()
        nowhere = self._nowhere(groups, place)
        found = [name for name in self.catalogue if SOURCE_TOOLS[name] in may - {"manuals"} and name not in nowhere]
        if self.settings.goals_keep_reads and "dataset_read" in found:
            found = [name for name in found if name != LINES_TOOL]  # dataset_read then shows lines too, and reads on with it
        return ["manuals_search"] * bool(may and self.search) + found

    def _nowhere(self, groups: Collection[str], place: str) -> Collection[str]:
        """The readers of programs and classes that are on at no system which the task can read, with the account that it has there."""
        if (turn := self.systems(groups, place)) is None:
            return ()
        there = {turn.place(turn.names.get(bare(name), name)) for name in turn.permitted}
        config = turn.config
        return [name for name, on in ((PROGRAM_TOOL, config.programs_read), (JAVA_TOOL, config.java_read), (MAP_TOOL, config.maps_read)) if there.isdisjoint(on)]

    def systems(self, groups: Collection[str], place: str = "", said: Sequence[str] = ()) -> TurnSystems | None:
        """The systems that the model may name in a z/OS read, None where there is only one."""
        config = self.settings.several_systems()
        return every(config, self.settings.site_map(), groups, place, said) if config else None

    def about(self, tool: str) -> str:
        """What the chat's planner is told of a tool, without its name before it and without what holds in the chat only."""
        offer = splunk_explore.offered(self.clients.offers) if tool == splunk_explore.TOOL else None
        line = offer.line() if offer else splunk_tool.tool_line(self.clients.offers) if tool == splunk_tool.TOOL else records(self.settings)[tool].line
        return line.removeprefix(f"- {tool}: ").replace(TOOLS[tool].chat_only, "")


    async def hits(self, query: str, groups: Collection[str]) -> Hits | None:
        """What the manuals have for a query of a user in these groups, None where it may not be asked."""
        if self.search is None or screen_followup_query(query, set(), self.settings) is not None:
            return None
        async with self.place("manuals"):
            return await self.search(query, groups)


def _guide(sources: Sources, tools: Sequence[str], groups: Collection[str], goal: str, place: str) -> Guidance:
    return Guidance(sources.settings, tools, (goal,), turn=sources.systems(groups, place, (goal,)))


async def first_look(sources: Sources, groups: Collection[str], goal: str, place: str = "") -> tuple[str, Hits]:
    """What code puts in front of the first turn of a goal: the site's names that fit its words, and what the manuals hold for them, with
    the passages that this shows."""
    tools, passages = sources.offered(groups, place), ""
    shown: Hits = ()
    if not tools:
        return "", shown
    guide = _guide(sources, tools, groups, goal, place)
    if "manuals_search" in tools:
        with contextlib.suppress(Refused):
            passages, shown = await searched(sources, goal[:FIRST_QUERY_CHARS], groups)
    return "\n\n".join(filter(None, [guide.map_section(()), guide.names_section(()), passages])), shown


async def searched(sources: Sources, query: str, groups: Collection[str]) -> tuple[str, Hits]:
    """The best passages of the manuals for a query and the headings of others, for the model; and these passages."""
    if not (hits := await sources.hits(query, groups)):
        raise Refused(texts.NOT_SEARCHED if hits is None else texts.NOTHING_FOUND)
    shown, more = hits[:PASSAGES], hits[PASSAGES:]
    headings: dict[str, list[str]] = {}
    for hit in more:
        headings.setdefault(_book(hit), []).append(str(hit["heading"]))
    others = "\n".join(f"- {book}: {'; '.join(dict.fromkeys(names))}" for book, names in headings.items())
    text = "\n\n".join(map(_passage, shown)) + (f"\n\n{texts.ALSO_FOUND.format(n=len(more))}\n{others}" if more else "")
    return f"{_framed(text)}\n{texts.BEST_ONLY.format(n=len(shown))}", shown


class Reads:
    """The reads of one task."""

    def __init__(self, sources: Sources, log: Log, task: str, system: str, limits: Limits) -> None:
        self.sources, self.log, self.task, self.system, self.limits = sources, log, task, system, limits

    def _groups(self) -> Collection[str]:
        """The user's, as they were proven at the last order."""
        return frozenset(self.log.rows(self.task, "order")[-1].body["groups"])

    def tools(self) -> dict[str, Tool]:
        groups = self._groups()
        several = [ARGUMENT] if self.sources.systems(groups) else []
        found = [Tool(name, texts.MANUALS, {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}, self._search,
                      source="manuals") if name == "manuals_search"
                 else Tool(name, about := self.sources.about(name), _arguments(about, several if SOURCE_TOOLS[name] == "zos" else (), self._keeps(name)),
                           partial(self._read, name), source=SOURCE_TOOLS[name])
                 for name in self.sources.offered(groups, self.system)]
        return {tool.name: tool for tool in found}

    def about(self) -> str:
        """The step of the work that these tools are for, "" when there are none."""
        tools, turn = self.tools(), self.sources.systems(self._groups())
        zos = any(tool.source == "zos" for tool in tools.values())
        kept = any(map(self._keeps, tools))
        return " ".join(filter(None, [texts.LOOK_FIRST if tools else "", copy_texts.KEEPS if kept else "", turn.section() if turn and zos else ""]))

    def _keeps(self, tool: str) -> bool:
        return self.sources.settings.goals_keep_reads and tool in copies.TOOLS

    async def first_look(self, goal: str) -> str:
        text, shown = await first_look(self.sources, self._groups(), goal, self.system)
        if shown:
            self._found(texts.GOAL_WORDS, shown, FIRST)
        return text

    async def explained(self, said: Sequence[str], code: str, statements: Sequence[Statement]) -> str:
        """What the manuals say of a finding: of its messages and its abend code, and of each statement that was refused, asked as it stands
        and by its name. What the conversation holds already is not looked up again."""
        if "manuals_search" not in self.tools():
            return ""
        asked = {body["what"] for body in of(since(self.log.rows(self.task, "start", "read"), "start"), "read")}
        words = [*(name for line in said for name in MSG_RE.findall(line)), *([f"system completion code {code[1:]}"] if code.startswith("S") else [])]
        about = [((word,), word.rpartition(" ")[2], 1) for word in [word for word in dict.fromkeys(words) if word not in asked][:WORDS]]
        found: list[str] = []
        room = self.limits.one_result * 3 // 4
        with contextlib.suppress(Refused):  # the manuals cannot be searched now
            for queries, name, most in [*about, *(((one.text, one.name), one.name, BESIDE) for one in statements)]:
                fresh = [query for query in dict.fromkeys(queries) if query and query not in asked]
                asked.update(fresh)
                ranked = [_best(await self.sources.hits(query, self._groups()) or (), name, most) for query in fresh]
                shown: dict[str, Mapping[str, Any]] = {}
                for hit in filter(None, chain.from_iterable(zip_longest(*ranked))):  # the best of both searches first
                    if (passage := _passage(hit)) not in shown and len(passage) <= room:
                        shown[passage] = hit
                        room -= len(passage)
                if shown:
                    text = chr(10).join(shown)
                    for query in fresh:
                        self._found(query, list(shown.values()), "", told=neutralize_frames(text).split("\n"))
                    found.append(f"{texts.EXPLAINED.format(what=queries[0])}\n{_framed(text)}\n{texts.BEST_ONLY.format(n=len(shown))}")
        return "\n".join(found)

    def _down(self, call: str, tool: str, source: str, what: str, came: Sequence[str], got: bool = True, at: str | None = None, text: Sequence[str] = (),
              **told: object) -> None:
        """Write a read down: `came` is the books of the passages, or how complete a live read was, or why it brought nothing; `told` tells the
        words of its source from ours, and what of it is kept: the lines `text`."""
        what = what.removeprefix(f"{bare(source.partition(' ')[2])}:")  # the source names its system already
        self.log.add(self.task, ("read", {
            "call": call, "tool": tool, "source": source, "what": what, "came": came, "got": got, "at": at or utc_now(), **told}),
            *([(COPY + call, list(text))] if text else []))

    def _found(self, query: str, hits: Hits, call: str, **told: Any) -> None:
        """Write a search of the manuals down, for the task and for the audit (a live read writes its audit line itself). `call` is no call of the
        model where code looked it up; "" stands beside a run, and `told` then has the lines of the passages."""
        if self.sources.access is not None:
            told["labels"] = sorted({label for hit in hits for label in hit["labels"]})
        audit_call(self.task, self._owner(), "manuals", "manuals_search", step=int(call[1:]) if call[1:].isdigit() else 0, degraded=None)
        self._down(call, "manuals_search", "manuals", query, list(dict.fromkeys(map(_book, hits))), passages=list(map(_place, hits)), **told)

    async def _search(self, args: dict[str, Any], call: str) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip() or len(args) != 1:
            raise Refused(TOOLS["manuals_search"].usage)
        text, shown = await searched(self.sources, query, self._groups())
        self._found(query, shown, call)
        return text

    async def _read(self, name: str, args: dict[str, Any], call: str) -> str:
        sources, source, system, place = self.sources, SOURCE_TOOLS[name], "", ""
        where = kept = source
        look, fresh, kept_too = None, False, self._keeps(name) and copies.keeps(name, args)
        if kept_too:
            args, look, fresh = _look(name, args)
        groups = self._groups()
        said = [body.get("typed") or body.get("goal", "") for _, body, _ in self.log.rows(self.task, "task", "order")]
        if source == "zos" and (turn := sources.systems(groups, self.system, said)) is not None:
            there = turn.take(args) or turn.take({**args, ARGUMENT: bare(self.system)})
            if there is None:
                raise Refused(turn.section())
            args, system = there
            if system not in turn.names:
                raise Refused(texts.WHICH_ACCOUNT.format(system=system, systems=", ".join(name for name in turn.permitted if bare(name) == system)))
            place = turn.place(system)
            where, kept = f"zos {place}", f"zos {turn.config.kept(place)}"
        if where not in sources.permitted(groups):
            raise Refused(texts.NO_RIGHT)
        asked = validated_read(Action("tool", name, args), sources.catalogue, sources.clients.offers, sources.clients.schemas, records(sources.settings))
        if not isinstance(asked, SourceRead):
            raise Refused(texts.PATH_WITH_SPACE if asked == "path_with_space" else records(sources.settings)[name].usage + (texts.THE_REST if system else ""))
        if gitlab_search_refused(asked, sources.settings):
            raise Refused(texts.NOT_SEARCHED)
        if LIST_PROJECTS in sources.catalogue and "project" in asked.sent and not project_named(asked, self._naming_projects(said)):
            raise Refused(texts.WHICH_PROJECT)
        runs = self._runs()
        if source == "zos" and any(word in runs or RUN_ID_RE.fullmatch(word) for word in names_in(_json(asked.sent))):
            raise Refused(texts.A_RUN)
        asked = asked.on(place)
        most = self._room(call)
        if kept_too:
            return await self._once(asked, args, look, fresh, call, kept, system, most, runs)
        seen = await self._live(asked, call, most)
        if isinstance(seen, GitLabObservation):
            seen = seen.within(partial(self._fits, most), alone=most == self.limits.one_result)
        text = self._told(seen) if seen.has_content else ""
        self._down(call, name, kept, asked.shown, [seen.outcome if seen.has_content else seen.failure], seen.has_content, seen.acquired_at,
                   ours=not_its_own(seen, text) if text else [], held=[one for one in dict.fromkeys(names_in(text)) if runs.get(one) is False])
        _brought(seen, system)
        return text

    async def _live(self, asked: SourceRead, call: str, most: int) -> SourceResult:
        sources, source = self.sources, SOURCE_TOOLS[asked.tool]
        async with sources.place(source):
            return await read_live(
                sources.settings, sources.clients, asked, self._owner(), said=(), request_id=self.task, step=int(call[1:]),  # it names its system itself
                timeout_s=SOURCES[source].timeout_s(sources.settings) + longer_wait(asked), max_chars=most if source == "gitlab" else self.limits.one_result)

    async def _once(self, asked: SourceRead, args: Mapping[str, Any], look: LinesWanted | None, fresh: bool, call: str, source: str, system: str, most: int,
                    runs: Mapping[str, bool]) -> str:
        """A look at a file, which `_read` has checked as a read: from what is kept of it where that answers, else from its source, and that is kept.
        A call that was made before the worker ended is answered from what it brought then."""
        rows, file = self.log.rows(self.task), f"{asked.tool} {asked.key}"
        reads = {body["call"]: body for body in of(rows, "read")}
        there = copies.standing(rows).get((source, file), [])
        before = reads.get(call, {})
        first: Mapping[str, Any] | None = reads[before["copy"]] if "copy" in before else before if "kept" in before else None
        further = None
        if first is None and there and not fresh:
            first = next((one for one in reversed(there) if copies.holds(one, look)), None)
            if first is None and (further := self._further(asked, args, look)) is None:
                first = there[0]
        if first is not None:
            text, at, came = copies.Text(self.log.rows(self.task, COPY + first["call"])[0].body, first["kept"]["first"], first["kept"]["ends"]), first["at"], first["came"]
        else:
            seen = await self._live(further or asked, call, most)
            if not seen.has_content:
                self._down(call, asked.tool, source, asked.shown, [seen.failure], False, seen.acquired_at, ours=[], held=[], file=file)
                _brought(seen, system)
            text, at, came = copies.text_of(seen), seen.acquired_at or utc_now(), [seen.outcome]
        kind = TOOLS[asked.tool].kind
        assert kind is not None  # each of `copies.TOOLS` has one
        result = kind.failed(asked, "timeout", at)  # its frame and its name, around the lines that are shown
        told: dict[str, Any] = {"file": file}
        full = ""
        if first is None:
            used = sum(body["kept"]["chars"] for body in reads.values() if "kept" in body)
            full = copy_texts.NOT_ENDED if not copies.ended(seen, text) else (
                copy_texts.TOO_LARGE if text.chars > self.limits.copy_chars or used + text.chars > self.limits.copies_chars else "")
            if further:
                told["part"] = True
            if not full and text.lines and not (further and (look and look.find or further.tool == copies.SPOOL)):
                told["kept"] = {"first": text.first, "lines": len(text.lines), "ends": text.ends, "chars": text.chars}
        elif first["call"] != call:
            told |= {"copy": first["call"], "as_of": at}
        if first is None and "kept" not in told and (further or look is None):  # as a read that nothing is kept of
            shown = self._told(seen)
            ours = not_its_own(seen, shown)
        else:
            on = LinesWanted((), text.last + 1)
            how = "" if text.ends else "find or from_line" if asked.tool in copies.LOGS else f"from_line {on.from_line}, or with find"
            notes = [copy_texts.ONLY_PART, *([copy_texts.READ_ON.format(how=how)] if how and self._further(asked, args, on) else [])]
            shown, ours = copies.shown(result, text, look, min(most, self.limits.first_view) if look is None else most, self._hides(), notes,
                                       self._as_of(rows, first, at, before) if first and "copy" in told else "")
        shown += f"\n{full}" * bool(full and not further)
        if before.get("call") != call or first is None:
            name = (replace(result, outcome="complete", code=None).shown_target or "") if isinstance(result, GitLabObservation) else asked.shown
            self._down(call, asked.tool, source, name, came, True, utc_now() if "copy" in told else at, text.lines if "kept" in told else (),
                       ours=ours, held=[one for one in dict.fromkeys(names_in(shown)) if runs.get(one) is False], **told)
        return shown

    def _further(self, asked: SourceRead, args: Mapping[str, Any], look: LinesWanted | None) -> SourceRead | None:
        """The read that brings of a file what is not kept of it, where a tool can."""
        if look is None:
            return None
        name = LINES_TOOL if asked.tool == "dataset_read" else asked.tool
        found = validated_read(Action("tool", name, {**args, **look.arguments()}), self.sources.catalogue, self.sources.clients.offers, self.sources.clients.schemas)
        return found.on(asked.system) if isinstance(found, SourceRead) else None

    def _as_of(self, rows: Sequence[Row], first: Mapping[str, Any], at: str, before: Mapping[str, Any]) -> str:
        """How old a copy is, before all that is shown of it; for a look that was made `before`, how old it was then."""
        came, looked = (next((n for n, row in enumerate(rows) if row.kind == "read" and row.body is one), len(rows)) for one in (first, before))
        since = copy_texts.WROTE_SINCE if of(rows[came:looked], "question") else ""
        return copy_texts.FROM_KEPT.format(at=at, age=age_text(seconds_since(at, before.get("at") or utc_now()) or 0), since=since)

    def _hides(self) -> Callable[[str], bool]:
        """Tells whether the door would take a line out; it is asked only of lines that are cut."""
        @cache
        def door() -> Door:
            (made := Door()).heard(self.log.rows(self.task))
            return made
        return lambda line: door().hides(line)

    def _naming_projects(self, said: Sequence[str]) -> NamingTexts:
        """Of the whole task: what its user typed, what the reads brought and the site map that the goal began with."""
        groups = self._groups()
        guide = _guide(self.sources, self.sources.offered(groups, self.system), groups, said[0], self.system)
        return NamingTexts(said, [one.text for one in read_texts(self.log.rows(self.task), "")], guide.map_section(()))

    def _room(self, call: str) -> int:
        """The characters that the loop leaves of the result of this call, which shares them with the others of its step."""
        said = (one.get("tool_calls") or () for one in reversed(of(self.log.rows(self.task), "message")))
        return room(self.limits, next((len(calls) for calls in said if any(one["id"] == call for one in calls)), 1))

    def _told(self, seen: SourceResult) -> str:
        """What the model gets of a read. What `within` made to fit is not cut again, and under a list stands where it goes on."""
        if isinstance(seen, GitLabRows):
            return f"{seen.prompt_block(sys.maxsize)[0]}\n{neutralize_frames(seen.ledger_line(shown=False))}"
        return seen.prompt_block(sys.maxsize if isinstance(seen, GitLabIssue) else self.limits.one_result // 3)[0]

    def _fits(self, most: int, seen: SourceResult, lone: bool) -> bool:
        """Whether the loop leaves a read whole. Several rows are also held to the tokens of every other read; a lone one, of which a second
        request could give no more, is not."""
        return len(text := self._told(seen)) <= most and (lone or conservative_tokens(text) <= self.limits.one_result // 3)

    def _owner(self) -> str:
        return str(self.log.rows(self.task, "task")[0].body["owner"])

    def _runs(self) -> dict[str, bool]:
        """The ids, job names and job numbers of all runs of this worker, each with whether the model may see that run."""
        shown = {body["id"]: body["shown"] for _, (_, body, _) in self.log.all("job")}
        jobs = {str(name): shown[body["id"]] for _, (_, body, _) in self.log.all("ran") for name in (body["job"] or {}).values() if name}
        return jobs | shown


def _look(name: str, args: Mapping[str, Any]) -> tuple[dict[str, Any], LinesWanted | None, bool]:
    """The arguments that name a file, the lines of it that are wanted, and whether it must be read anew."""
    looked, fresh = {key: args[key] for key in ("find", "from_line") if args.get(key) is not None}, args.get("fresh") or False
    if (look := lines_wanted(**looked)) is None and looked or not isinstance(fresh, bool):
        raise Refused(copy_texts.KEEP_USAGE.format(tool=name))
    return {key: value for key, value in args.items() if key not in ("find", "from_line", "fresh")}, look, fresh


def _brought(seen: SourceResult, system: str) -> None:
    """Go on only with a read that brought something."""
    if seen.code == "logon_failed":
        raise Stop("logon", texts.LOGON.format(system=system or "z/OS"))
    if not seen.has_content:
        raise Refused(f"Nothing was read: {seen.failure}.")


def _arguments(about: str, more: Sequence[str], keeps: bool = False) -> dict[str, Any]:
    """The names and kinds of a tool's arguments as its own words write them, so that nothing here can differ from them. Of a file that is kept also
    what is wanted of it."""
    outer = re.sub(r"\[\{.*?\}\]", "[", about.partition("\n")[0])
    found = {name: {"type": _KINDS[kind]} for name, kind in _ARGUMENT_RE.findall(outer)}
    looks = {"find": {"type": "array", "items": {"type": "string"}, "description": copy_texts.FIND}, "from_line": {"type": "integer", "description": copy_texts.FROM_LINE},
             "fresh": {"type": "boolean", "description": copy_texts.FRESH}} if keeps else {}
    return {"type": "object", "properties": found | {name: {"type": "string"} for name in more} | looks}


def _best(hits: Hits, name: str, most: int) -> Hits:
    """The first passages of a search, those that hold the name before all others. Where one is enough it must hold it."""
    holds = re.compile(rf"(?<![\w@#$-])S?{re.escape(name)}(?![\w@#$-])", re.IGNORECASE)  # an abend code is written with an S or without
    ranked = sorted(hits, key=lambda hit: holds.search(_passage(hit)) is None)[:most]
    return ranked if most > 1 else [hit for hit in ranked if holds.search(_passage(hit))]


def _book(hit: Mapping[str, Any]) -> str:
    return " ".join(filter(None, [str(hit["title"]), str(hit.get("version") or "")]))


def _place(hit: Mapping[str, Any]) -> str:
    """Book and page as an answer cites them, with the release, because the same message says another thing in another one."""
    return texts.PLACE.format(cite=hit["cite"], release=release) if (release := hit.get("version")) else str(hit["cite"])


def _passage(hit: Mapping[str, Any]) -> str:
    return f"{_place(hit)}\n{hit['heading']}\n{hit['text']}"


def _framed(text: str) -> str:
    return f"{data_open(EXCERPTS_DATA)}\n{neutralize_frames(text)}\n{data_close(EXCERPTS_DATA)}"


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)
