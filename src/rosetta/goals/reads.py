"""What a goal reads: the manuals through the agent's own search, and the live tools of the chat by their own records, each with the rights
that the groups of its user have at that moment (ADR-0029).

What is held back from the model does not come in through a read either: the data and jobs of runs are refused by name, and a line that
names a run with a held-back test, or holds a record of one, is left out and counted.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from itertools import chain, zip_longest
from typing import Any

import httpx2

from rosetta.agent import splunk_explore, splunk_tool
from rosetta.agent.answer_research import screen_followup_query
from rosetta.agent.answer_tools import SOURCES, Action, code_search_refused, validated_read
from rosetta.agent.live_reads import LiveClients, read_live
from rosetta.agent.live_state import audit_call
from rosetta.agent.prompt_frames import EXCERPTS_DATA, data_close, data_open, neutralize_frames
from rosetta.agent.source_result import SourceRead, utc_now
from rosetta.agent.tool_groups import LIVE_SOURCES, refusal
from rosetta.agent.tool_guidance import Guidance
from rosetta.agent.tools import TOOLS
from rosetta.coding_loop.run_ids import RUN_ID_RE
from rosetta.config import Settings
from rosetta.goals import texts
from rosetta.goals.agreement import Proposal, test_of
from rosetta.goals.limits import Limits
from rosetta.goals.log import Log, Row, of, since
from rosetta.goals.loop import Refused, Stop, Tool
from rosetta.goals.refused import Statement
from rosetta.regexes import MSG_RE
from rosetta.tool_names import SOURCES as SOURCE_TOOLS
from rosetta.zos_systems import ARGUMENT, TurnSystems, every

PASSAGES, HEADINGS = 8, 40  # of one search of the manuals: shown whole, and by their headings
WORDS, BESIDE = 2, 5  # beside a finding: the messages and codes looked up, and the passages of each search for a refused statement
SEARCH_S = 60.0
SEARCH_WAITS_S = (2.0, 10.0, 30.0)
FIRST_QUERY_CHARS = 500  # of the goal, in the search before the first turn
HELD_RECORD_MIN = 4  # characters: a shorter record of a held-back test says nothing
# How a tool's line writes an argument: its name, then a text, a list, a number or an object.
_ARGUMENT_RE = re.compile(r'"(\w+)": (["\[<{])')
_KINDS = {'"': "string", "[": "array", "<": "integer", "{": "object"}

Search = Callable[[str], Awaitable[Sequence[Mapping[str, Any]]]]


def manuals(client: httpx2.AsyncClient, url: str, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> Search:
    """The search of the agent at `url`, which asks no model."""
    async def search(query: str) -> Sequence[Mapping[str, Any]]:
        for wait in (*SEARCH_WAITS_S, None):
            try:
                reply = await client.post(f"{url.rstrip('/')}/v1/search", json={"query": query, "limit": PASSAGES + HEADINGS}, timeout=SEARCH_S)
                if reply.status_code < 300:
                    hits: Sequence[Mapping[str, Any]] = reply.json()["hits"]
                    return hits
                if reply.status_code < 500 and reply.status_code != 429:
                    break
            except (httpx2.HTTPError, ValueError, KeyError):
                pass
            if wait is not None:
                await sleep(wait)
        raise Refused(texts.NO_MANUALS)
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
        """The sources that a user in these groups may read, as a read is written down: "manuals", "splunk", or a z/OS system by its name."""
        live = [source for source in LIVE_SOURCES if refusal(self.settings, source, groups) is None]
        if (config := self.settings.several_systems()) is not None and "zos" in live:
            live = [one for one in live if one != "zos"] + [f"zos {system}" for system in config.permitted(groups)]
        return frozenset(["manuals", *live])

    def offered(self, groups: Collection[str]) -> list[str]:
        """The tools that a user in these groups may use now; none for a user without a group."""
        may = {one.partition(" ")[0] for one in self.permitted(groups)} if groups else set()
        return ["manuals_search"] * bool(may and self.search) + [name for name in self.catalogue if SOURCE_TOOLS[name] in may - {"manuals"}]

    def systems(self, groups: Collection[str]) -> TurnSystems | None:
        """The systems that the model may name in a z/OS read, None where there is only one."""
        config = self.settings.several_systems()
        return every(config, self.settings.site_map(), groups) if config else None

    def about(self, tool: str) -> str:
        """What the chat's planner is told of a tool, without its name before it."""
        offer = splunk_explore.offered(self.clients.offers) if tool == splunk_explore.TOOL else None
        line = offer.line() if offer else splunk_tool.tool_line(self.clients.offers) if tool == splunk_tool.TOOL else TOOLS[tool].line
        return line.removeprefix(f"- {tool}: ")


async def first_look(sources: Sources, groups: Collection[str], goal: str) -> tuple[str, list[str]]:
    """What code puts in front of the first turn of a goal: the site's names that fit its words, and what the manuals hold for them. The
    second text names the books that this is from."""
    tools, passages = sources.offered(groups), ""
    books: list[str] = []
    if not tools:
        return "", books
    guide = Guidance(sources.settings, tools, (goal,), turn=sources.systems(groups))
    if "manuals_search" in tools:
        with contextlib.suppress(Refused):
            passages, books = await searched(sources, goal[:FIRST_QUERY_CHARS])
    return "\n\n".join(filter(None, [guide.map_section(()), guide.names_section(()), passages])), books


async def searched(sources: Sources, query: str) -> tuple[str, list[str]]:
    """The best passages of the manuals for a query and the headings of others, for the model; and the books of the passages."""
    if sources.search is None or screen_followup_query(query, set(), sources.settings) is not None:
        raise Refused(texts.NOT_SEARCHED)
    async with sources.place("manuals"):
        hits = await sources.search(query)
    if not hits:
        raise Refused(texts.NOTHING_FOUND)
    shown, more = hits[:PASSAGES], hits[PASSAGES:]
    headings: dict[str, list[str]] = {}
    for hit in more:
        headings.setdefault(_book(hit), []).append(str(hit["heading"]))
    others = "\n".join(f"- {book}: {'; '.join(dict.fromkeys(names))}" for book, names in headings.items())
    text = "\n\n".join(map(_passage, shown)) + (f"\n\n{texts.ALSO_FOUND.format(n=len(more))}\n{others}" if more else "")
    return f"{_framed(text)}\n{texts.BEST_ONLY.format(n=len(shown))}", list(dict.fromkeys(map(_book, shown)))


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
                 for name in self.sources.offered(groups)]
        return {tool.name: tool for tool in found}

    def about(self) -> str:
        """The step of the work that these tools are for, "" when there are none."""
        tools, turn = self.tools(), self.sources.systems(self._groups())
        zos = any(tool.source == "zos" for tool in tools.values())
        return " ".join(filter(None, [texts.LOOK_FIRST if tools else "", turn.section() if turn and zos else ""]))

    async def first_look(self, goal: str) -> str:
        text, books = await first_look(self.sources, self._groups(), goal)
        if books:
            self._found(goal[:FIRST_QUERY_CHARS], books)
        return text

    async def explained(self, said: Sequence[str], code: str, statements: Sequence[Statement]) -> str:
        """What the manuals say of a finding: of its messages and its abend code, and of each statement that was refused, asked as it stands
        and by its name. What the conversation holds already is not looked up again."""
        if "manuals_search" not in self.tools() or self.sources.search is None:
            return ""
        before = {body["what"] for body in of(since(self.log.rows(self.task, "start", "read"), "start"), "read")}
        words = [*(name for line in said for name in MSG_RE.findall(line)), *([f"system completion code {code[1:]}"] if code.startswith("S") else [])]
        found: list[str] = []
        with contextlib.suppress(Refused):  # the manuals cannot be searched now
            for word in [word for word in dict.fromkeys(words) if word not in before][:WORDS]:
                hit = next((hit for hit in await self._hits(word) if word.rpartition(" ")[2] in f"{hit['heading']} {hit['text']}"), None)
                if hit is not None:
                    self._found(word, [_book(hit)])
                    found.append(f"{texts.EXPLAINED.format(what=word)}\n{_framed(_passage(hit))}")
            for one in statements:
                queries = [query for query in dict.fromkeys((one.text, one.name)) if query and query not in before]
                if not queries:
                    continue
                ranked = [_best(await self._hits(query), one.name) for query in queries]
                room = self.limits.one_result * 3 // 4 - sum(map(len, found))
                shown: dict[str, str] = {}
                for passage, book in filter(None, chain.from_iterable(zip_longest(*ranked))):  # the best of both searches first
                    if len(passage) <= room - sum(map(len, shown)):
                        shown[passage] = book
                if not shown:
                    break
                before.update(queries)
                for query in queries:
                    self._found(query, list(dict.fromkeys(shown.values())))
                found.append(f"{texts.EXPLAINED.format(what=one.text)}\n{_framed(chr(10).join(shown))}\n{texts.BEST_ONLY.format(n=len(shown))}")
        return "\n".join(found)

    async def _hits(self, query: str) -> Sequence[Mapping[str, Any]]:
        """What the manuals have for a query that code makes."""
        if self.sources.search is None or screen_followup_query(query, set(), self.sources.settings) is not None:
            return ()
        async with self.sources.place("manuals"):
            return await self.sources.search(query)

    def _down(self, tool: str, source: str, what: str, came: Sequence[str], got: bool = True, at: str | None = None) -> None:
        """Write a read down: `came` is the books of the passages, or how complete a live read was, or why it brought nothing."""
        self.log.add(self.task, ("read", {"tool": tool, "source": source, "what": what, "came": came, "got": got, "at": at or utc_now()}))

    def _found(self, query: str, books: Sequence[str], call: str = "c0") -> None:
        """Write a search of the manuals down, for the task and for the audit (a live read writes its audit line itself)."""
        audit_call(self.task, self._owner(), "manuals", "manuals_search", step=int(call[1:]), degraded=None)
        self._down("manuals_search", "manuals", query, books)

    async def _search(self, args: dict[str, Any], call: str) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip() or len(args) != 1:
            raise Refused(TOOLS["manuals_search"].usage)
        text, books = await searched(self.sources, query)
        self._found(query, books, call)
        return text

    async def _read(self, name: str, args: dict[str, Any], call: str) -> str:
        sources, source, where, system = self.sources, SOURCE_TOOLS[name], SOURCE_TOOLS[name], ""
        rows, groups = self.log.rows(self.task), self._groups()
        if source == "zos" and (turn := sources.systems(groups)) is not None:
            there = turn.take(args) or turn.take({**args, ARGUMENT: self.system})
            if there is None:
                raise Refused(turn.section())
            args, system = there
            where = f"zos {system}"
        if where not in sources.permitted(groups):
            raise Refused(texts.NO_RIGHT)
        asked = validated_read(Action("tool", name, args), sources.catalogue, sources.clients.offers, sources.clients.schemas)
        if not isinstance(asked, SourceRead):
            raise Refused(texts.PATH_WITH_SPACE if asked == "path_with_space" else TOOLS[name].usage)
        if code_search_refused(asked, sources.settings):
            raise Refused(texts.NOT_SEARCHED)
        runs = self._runs()
        if source == "zos" and any(word in runs or RUN_ID_RE.fullmatch(word) for word in _words(_json(asked.sent))):
            raise Refused(texts.A_RUN)
        asked = asked.on(system)
        async with sources.place(source):
            seen = await read_live(
                sources.settings, sources.clients, asked, self._owner(), request_id=self.task, step=int(call[1:]),
                timeout_s=SOURCES[source].timeout_s(sources.settings), max_chars=self.limits.one_result)
        self._down(name, where, asked.shown, [seen.outcome if seen.has_content else seen.failure], seen.has_content, seen.acquired_at)
        if seen.code == "logon_failed":
            raise Stop("logon", texts.READ_LOGON.format(system=system or "z/OS"))
        if not seen.has_content:
            raise Refused(f"Nothing was read: {seen.failure}.")
        return self._without_held(seen.prompt_block(self.limits.one_result // 3)[0], rows, {name for name, shown in runs.items() if not shown})

    def _owner(self) -> str:
        return str(self.log.rows(self.task, "task")[0].body["owner"])

    def _runs(self) -> dict[str, bool]:
        """The ids, job names and job numbers of all runs of this worker, each with whether the model may see that run."""
        shown = {body["id"]: body["shown"] for _, (_, body, _) in self.log.all("job")}
        jobs = {str(name): shown[body["id"]] for _, (_, body, _) in self.log.all("ran") for name in (body["job"] or {}).values() if name}
        return jobs | shown

    def _without_held(self, text: str, rows: Sequence[Row], runs: Collection[str]) -> str:
        known = _json([row.body for row in rows if row.kind in ("start", "question", "message")])
        tests = [test_of(one) for one in rows[0].body["tests"]] + [
            case.test for body in of(rows, "proposal") for case in Proposal.from_text(body["text"]).cases]
        held = {word for test in tests if not test.shown for record in (*test.input, *test.output)
                if len(word := record.strip()) >= HELD_RECORD_MIN and _json(word)[1:-1] not in known}
        lines = text.split("\n")
        kept = [line for line in lines if not any(word in line for word in held) and not any(word in runs for word in _words(line))]
        return "\n".join(kept) + (f"\n{texts.LEFT_OUT.format(n=len(lines) - len(kept))}" if len(kept) < len(lines) else "")


def _arguments(about: str, more: Sequence[str]) -> dict[str, Any]:
    """The names and kinds of a tool's arguments as its own words write them, so that nothing here can differ from them."""
    outer = re.sub(r"\[\{.*?\}\]", "[", about.partition("\n")[0])
    found = {name: {"type": _KINDS[kind]} for name, kind in _ARGUMENT_RE.findall(outer)}
    return {"type": "object", "properties": found | {name: {"type": "string"} for name in more}}


def _best(hits: Sequence[Mapping[str, Any]], name: str) -> list[tuple[str, str]]:
    """The first passages of a search, each with its book; those that hold the name of the statement come before all others."""
    holds = re.compile(rf"(?<![\w@#$-]){re.escape(name)}(?![\w@#$-])", re.IGNORECASE)
    return sorted(((_passage(hit), _book(hit)) for hit in hits), key=lambda one: holds.search(one[0]) is None)[:BESIDE]


def _book(hit: Mapping[str, Any]) -> str:
    return " ".join(filter(None, [str(hit["title"]), str(hit.get("version") or "")]))


def _passage(hit: Mapping[str, Any]) -> str:
    return f"{hit['cite']}\n{hit['heading']}\n{hit['text']}"


def _framed(text: str) -> str:
    return f"{data_open(EXCERPTS_DATA)}\n{neutralize_frames(text)}\n{data_close(EXCERPTS_DATA)}"


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _words(text: str) -> list[str]:
    return re.findall(r"[A-Z0-9#$@]+", text.upper())
