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
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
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
from rosetta.agent.live_reads import LiveClients, read_live
from rosetta.agent.live_state import audit_call
from rosetta.agent.prompt_frames import EXCERPTS_DATA, data_close, data_open, neutralize_frames
from rosetta.agent.source_result import SourceRead, SourceResult, utc_now
from rosetta.agent.tool_groups import LIVE_SOURCES, refusal
from rosetta.agent.tool_guidance import Guidance
from rosetta.agent.tools import TOOLS
from rosetta.agent.user_message import conservative_tokens
from rosetta.coding_loop.run_ids import RUN_ID_RE
from rosetta.config import Settings
from rosetta.goals import texts
from rosetta.goals.door import names_in
from rosetta.goals.limits import Limits
from rosetta.goals.log import Log, of, since
from rosetta.goals.loop import Refused, Stop, Tool, room
from rosetta.goals.refused import Statement
from rosetta.goals.rests import FIRST, not_its_own, read_texts
from rosetta.regexes import MSG_RE
from rosetta.tool_names import ALL_SOURCES as SOURCE_TOOLS
from rosetta.tool_names import JAVA_TOOL, MAP_TOOL, PROGRAM_TOOL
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
type Search = Callable[[str], Awaitable[Hits]]


def manuals(client: httpx2.AsyncClient, url: str) -> Search:
    """The search of the agent at `url`, which asks no model."""
    async def search(query: str) -> Sequence[Mapping[str, Any]]:
        try:
            reply = await client.post(f"{url.rstrip('/')}/v1/search", json={"query": query, "limit": PASSAGES + HEADINGS}, timeout=SEARCH_S)
            hits: Sequence[Mapping[str, Any]] = reply.raise_for_status().json()["hits"]
        except (httpx2.HTTPError, ValueError, KeyError):
            raise Refused(texts.NO_MANUALS) from None
        return hits
    return search


type Listed = tuple[LiveClients, tuple[str, ...]]  # what the gateways offer, and the tools that this gives


@dataclass
class Sources:
    """What this worker can read for anybody. The places bound the reads of one source at a time, over all tasks."""

    settings: Settings
    clients: LiveClients
    catalogue: tuple[str, ...]
    search: Search | None
    listed: Callable[[], Awaitable[Listed]] | None = None
    _places: dict[str, asyncio.Semaphore] = field(default_factory=dict)

    async def complete(self) -> None:
        """Ask the gateways again while a tool that the operator listed is missing: one that starts beside this process answers later."""
        wanted = self.settings.tool_research_tool_names() if self.settings.tool_research_enabled else ()
        if self.listed and not set(wanted) <= set(self.catalogue):
            self.clients, self.catalogue = await self.listed()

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
        """The source of a stored read as `permitted` names it now; all that it could be, where the row does not say the account."""
        name, _, system = source.partition(" ")
        config = self.settings.several_systems()
        there = config.known(system) if config and system else ()
        return frozenset(f"{name} {one}" for one in there) or frozenset([source])

    def offered(self, groups: Collection[str], place: str = "") -> list[str]:
        """The tools that a user in these groups may use now, for a task on the system `place`; none for a user without a group."""
        may = {one.partition(" ")[0] for one in self.permitted(groups)} if groups else set()
        nowhere = self._nowhere(groups, place)
        return ["manuals_search"] * bool(may and self.search) + [
            name for name in self.catalogue if SOURCE_TOOLS[name] in may - {"manuals"} and name not in nowhere]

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
        line = offer.line() if offer else splunk_tool.tool_line(self.clients.offers) if tool == splunk_tool.TOOL else TOOLS[tool].line
        return line.removeprefix(f"- {tool}: ").replace(TOOLS[tool].chat_only, "")


    async def hits(self, query: str) -> Sequence[Mapping[str, Any]] | None:
        """What the manuals have for a query, None where it may not be asked."""
        if self.search is None or screen_followup_query(query, set(), self.settings) is not None:
            return None
        async with self.place("manuals"):
            return await self.search(query)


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
            passages, shown = await searched(sources, goal[:FIRST_QUERY_CHARS])
    return "\n\n".join(filter(None, [guide.map_section(()), guide.names_section(()), passages])), shown


async def searched(sources: Sources, query: str) -> tuple[str, Hits]:
    """The best passages of the manuals for a query and the headings of others, for the model; and these passages."""
    if not (hits := await sources.hits(query)):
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
                 else Tool(name, about := self.sources.about(name), _arguments(about, several if SOURCE_TOOLS[name] == "zos" else ()),
                           partial(self._read, name), source=SOURCE_TOOLS[name])
                 for name in self.sources.offered(groups, self.system)]
        return {tool.name: tool for tool in found}

    def about(self) -> str:
        """The step of the work that these tools are for, "" when there are none."""
        tools, turn = self.tools(), self.sources.systems(self._groups())
        zos = any(tool.source == "zos" for tool in tools.values())
        return " ".join(filter(None, [texts.LOOK_FIRST if tools else "", turn.section() if turn and zos else ""]))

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
                ranked = [_best(await self.sources.hits(query) or (), name, most) for query in fresh]
                shown: dict[str, Mapping[str, Any]] = {}
                for hit in filter(None, chain.from_iterable(zip_longest(*ranked))):  # the best of both searches first
                    if (passage := _passage(hit)) not in shown and len(passage) <= room:
                        shown[passage] = hit
                        room -= len(passage)
                if shown:
                    for query in fresh:
                        self._found(query, list(shown.values()), "")
                    found.append(f"{texts.EXPLAINED.format(what=queries[0])}\n{_framed(chr(10).join(shown))}\n{texts.BEST_ONLY.format(n=len(shown))}")
        return "\n".join(found)

    def _down(self, call: str, tool: str, source: str, what: str, came: Sequence[str], got: bool = True, at: str | None = None, **told: Sequence[str]) -> None:
        """Write a read down: `came` is the books of the passages, or how complete a live read was, or why it brought nothing; `told` tells the
        words of its source from ours."""
        what = what.removeprefix(f"{bare(source.partition(' ')[2])}:")  # the source names its system already
        self.log.add(self.task, ("read", {
            "call": call, "tool": tool, "source": source, "what": what, "came": came, "got": got, "at": at or utc_now(), **told}))

    def _found(self, query: str, hits: Hits, call: str) -> None:
        """Write a search of the manuals down, for the task and for the audit (a live read writes its audit line itself). `call` is no call of the
        model where code looked it up."""
        audit_call(self.task, self._owner(), "manuals", "manuals_search", step=int(call[1:]) if call[1:].isdigit() else 0, degraded=None)
        self._down(call, "manuals_search", "manuals", query, list(dict.fromkeys(map(_book, hits))), passages=list(map(_place, hits)))

    async def _search(self, args: dict[str, Any], call: str) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip() or len(args) != 1:
            raise Refused(TOOLS["manuals_search"].usage)
        text, shown = await searched(self.sources, query)
        self._found(query, shown, call)
        return text

    async def _read(self, name: str, args: dict[str, Any], call: str) -> str:
        sources, source, system, place = self.sources, SOURCE_TOOLS[name], "", ""
        where = kept = source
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
        asked = validated_read(Action("tool", name, args), sources.catalogue, sources.clients.offers, sources.clients.schemas)
        if not isinstance(asked, SourceRead):
            raise Refused(texts.PATH_WITH_SPACE if asked == "path_with_space" else TOOLS[name].usage + (texts.THE_REST if system else ""))
        if gitlab_search_refused(asked, sources.settings):
            raise Refused(texts.NOT_SEARCHED)
        if LIST_PROJECTS in sources.catalogue and "project" in asked.sent and not project_named(asked, self._naming_projects(said)):
            raise Refused(texts.WHICH_PROJECT)
        runs = self._runs()
        if source == "zos" and any(word in runs or RUN_ID_RE.fullmatch(word) for word in names_in(_json(asked.sent))):
            raise Refused(texts.A_RUN)
        asked = asked.on(place)
        most = self._room(call)
        async with sources.place(source):
            seen = await read_live(
                sources.settings, sources.clients, asked, self._owner(), request_id=self.task, step=int(call[1:]),
                timeout_s=SOURCES[source].timeout_s(sources.settings), max_chars=most if source == "gitlab" else self.limits.one_result)
        if isinstance(seen, GitLabObservation):
            seen = seen.within(partial(self._fits, most), alone=most == self.limits.one_result)
        text = self._told(seen) if seen.has_content else ""
        self._down(call, name, kept, asked.shown, [seen.outcome if seen.has_content else seen.failure], seen.has_content, seen.acquired_at,
                   ours=not_its_own(seen, text) if text else [], held=[one for one in dict.fromkeys(names_in(text)) if runs.get(one) is False])
        if seen.code == "logon_failed":
            raise Stop("logon", texts.LOGON.format(system=system or "z/OS"))
        if not text:
            raise Refused(f"Nothing was read: {seen.failure}.")
        return text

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


def _arguments(about: str, more: Sequence[str]) -> dict[str, Any]:
    """The names and kinds of a tool's arguments as its own words write them, so that nothing here can differ from them."""
    outer = re.sub(r"\[\{.*?\}\]", "[", about.partition("\n")[0])
    found = {name: {"type": _KINDS[kind]} for name, kind in _ARGUMENT_RE.findall(outer)}
    return {"type": "object", "properties": found | {name: {"type": "string"} for name in more}}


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
