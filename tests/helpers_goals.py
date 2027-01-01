"""A worker of goals to test: a scripted model, a stand-in for the connector (fake_runs) and a search that finds eleven passages. The model
says its lines in order, so what a test shows is the machine and never what a model can do."""

from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import httpx2

from rosetta.agent.live_reads import LiveClients
from rosetta.agent.zowe_mcp import ZoweMCPError, _classify_tool_error
from rosetta.config import Settings
from rosetta.goals import texts
from rosetta.goals.goal import proposal_of
from rosetta.goals.limits import CHARS_A_TOKEN, Limits
from rosetta.goals.log import Log, Row, of
from rosetta.goals.loop import Message, Refused, Reply, unheard
from rosetta.goals.page import state_of
from rosetta.goals.place import Place
from rosetta.goals.reads import Sources
from rosetta.goals.worker import Order, Worker
from rosetta.mcp import bridge
from rosetta.mcp.backend import JobDetail, JobRecord, SpoolFileInfo
from rosetta.mcp.dataset_lines import dataset_lines
from rosetta.regexes import MSG_RE
from tests.fake_runs import Stand
from tests.mock_zos_backend import MockZosBackend

OWNER, OTHER = "a" * 64, "b" * 64
SYSTEMS = {"default": "", "connectors": [
    {"id": "test", "url": "http://connector", "systems": ["SYSA"], "groups": ["ops", "audit"], "hints": [],
     "jobs": {"system": "SYSA", "groups": ["ops", "audit"], "programs": ["awk", "sh"]}}]}
GOAL = "Count the lines of each key. The output begins with REPORT and the name that SITE.NAMES gives."
SECRET = "SECRETKEY"  # stands in the held-back test and nowhere else


def call(name: str, args: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": "x", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def line(*calls: Mapping[str, Any], text: str = "", **more: Any) -> dict[str, Any]:
    return {"calls": list(calls), "text": text, **more}


SECOND = f"""```
test blank lines, held back
input:
|{SECRET} 1
|
|{SECRET} 2
output:
|REPORT KEYS
|{SECRET} 2
```"""
PLAN = {
    "goal": "Count the lines of each key, after the line REPORT KEYS. Empty lines are left out.", "start": "RUN",
    "files": [{"name": "COUNT", "language": "awk", "does": "counts"}, {"name": "RUN", "language": "sh", "does": "the title, then COUNT"}],
    "tests": [{"name": "two keys", "start": "COUNT", "input": "A 1\nB 1\nA 2\n", "output": "A 2\nB 1"},
              {"name": "all together", "input": "A 1\n", "output": "REPORT KEYS\nA 1"}],
    "may_touch": "nothing besides their output", "not_tested": "very large input"}


def count(show: str, only: str = "") -> dict[str, Any]:
    text = f"{only}{{ n[$1]++; if (n[$1] == 1) o[++k] = $1 }}\nEND {{ for (i = 1; i <= k; i++) {show} }}\n"
    return call("write_file", {"name": "COUNT", "text": text})


RUN = call("write_file", {"name": "RUN", "text": "echo REPORT KEYS\nawk -f COUNT\n"})
WRONG, RIGHT = count('print o[i] "=" n[o[i]]'), count("print o[i], n[o[i]]")  # RIGHT but for empty lines
WHOLE = count("print o[i], n[o[i]]", only="NF ")
PLANS = (line(call("manuals_search", {"query": "names of reports"})), line(call("plan", PLAN)))
# Wrong at first, then wrong only where nothing shows it, then right.
WAY = (*PLANS, line(WRONG, RUN), line(call("run_test", {"test": "two keys"})), line(RIGHT), line(call("run_test", {"test": "all together"})),
       line(text="Done."), line(WHOLE), line(text="Done now."))


SHORTER = texts.FROM_HERE.partition("{")[0]  # stands in the last message of a conversation that was compacted


class Script:
    """The model. Which line comes next follows from what it is sent, as with a real one: a request that is made again gets the same."""

    def __init__(self, *lines: Mapping[str, Any] | Callable[[], Mapping[str, Any]], second: Sequence[str | Reply] = (SECOND,),
                 note: str = "MY NOTE") -> None:
        self.lines, self.second, self.note = lines, list(second), note
        self.sent: list[str] = []  # in the conversation, not to the second writer
        self.heard: list[str] = []  # by the second writer
        self.may: list[bool] = []
        self.before = 0  # the lines before the last compaction
        self.offered: list[list[str]] = []  # the names of the tools with each request

    silent_since: float | None = None
    called = "large", "medium"

    async def check(self) -> None:
        pass

    async def ask(self, messages: Sequence[Message], tools: Sequence[Message], may_call: bool, most: int = 0) -> Reply:
        if not tools:
            self.heard.append(messages[-1]["content"])
            second = self.second.pop(0) if len(self.second) > 1 else self.second[0]
            return Reply({"content": second}, answer_tokens=10) if isinstance(second, str) else second
        self.sent.append(json.dumps(messages))
        assert len(self.sent) < 300, "it is asked for ever"
        self.may.append(may_call)
        self.offered.append([tool["function"]["name"] for tool in tools])
        if messages[-1]["content"] == texts.SUM_UP:
            self.before = self.said(messages)
            return Reply({"content": self.note})
        found = self.lines[min(self.said(messages), len(self.lines) - 1)]
        line_ = found() if callable(found) else found
        if not may_call:
            return Reply({"content": line_["text"] or "That is all."}, prompt_tokens=line_.get("size", 1000), answer_tokens=10)
        return Reply({"content": line_["text"], "reasoning_content": "because", "tool_calls": line_["calls"]}, line_.get("cut", ""),
                     line_.get("size", 1000), answer_tokens=10)

    def said(self, messages: Sequence[Message]) -> int:
        begun = max((at for at, one in enumerate(messages) if one["role"] == "user" and SHORTER in one["content"]), default=-1)
        return (self.before if begun >= 0 else 0) + sum(one["role"] == "assistant" for one in messages[begun + 1:])


class Zowe:
    """The reads of a z/OS connector: every data set holds the lines that `text` gives at that moment."""

    def __init__(self, text: Callable[[], str]) -> None:
        self.text, self.asked = text, []  # type: Callable[[], str], list[Mapping[str, str]]

    def call_tool(self, name: str, arguments: Mapping[str, str], timeout_s: float | None = None, **_caller: Any) -> dict[str, Any]:
        self.asked.append(arguments)
        return {"content": [{"type": "text", "text": self.text()}]}


class Site(Zowe):
    """The connector as it is, over data sets and job logs (JESMSGLG) in memory, which a test may change at any time."""

    def __init__(self, files: dict[str, str], logs: dict[str, str] | None = None) -> None:
        super().__init__(lambda: "")
        self.files, self.logs = files, logs or {}

    def call_tool(self, name: str, arguments: Mapping[str, str], timeout_s: float | None = None, **_caller: Any) -> dict[str, Any]:
        self.asked.append({"tool": name, **arguments})
        details = {job: JobDetail(job=JobRecord("PAYROLL", job, "READER", "OUTPUT"), spool_files=[SpoolFileInfo(2, "JESMSGLG")]) for job in self.logs}
        system = MockZosBackend(datasets=dict(self.files), job_details=details, spools={(job, "2"): log for job, log in self.logs.items()})
        config = bridge.FTPConfig(host="h", user="u", password="p", dataset_allowlist=("SITE.NAMES", *self.files), jes_jobname_prefixes=("PAY",), jes_owner_prefixes=("READER",))
        does = {"dataset_read": partial(bridge.dataset_read, system, config=config), "dataset_lines": partial(dataset_lines, system, config),
                "jes_spool_read": partial(bridge.jes_spool_read, system, config=config)}
        result = does[name](**arguments)
        if result["isError"]:
            raise ZoweMCPError(*_classify_tool_error(result["content"]))
        return result


class Honest(Script):
    """It counts what it is sent, as the loop estimates it, and takes nothing that does not fit into its window with the longest answer."""

    window = 262_144

    async def ask(self, messages: Sequence[Message], tools: Sequence[Message], may_call: bool, most: int = 0) -> Reply:
        reply = await super().ask(messages, tools, may_call, most)
        tokens = int(len(json.dumps([messages, tools], ensure_ascii=False)) / CHARS_A_TOKEN)
        assert not tools or tokens + (most or Limits(window=self.window).answer) <= self.window, "the server refuses what does not fit"
        return replace(reply, prompt_tokens=tokens)


async def search(query: str, groups: Collection[str] = ()) -> Sequence[Mapping[str, Any]]:
    await asyncio.sleep(0)  # as one that is far away: others go on meanwhile
    if query == "nothing":
        raise Refused(texts.NO_MANUALS)
    if MSG_RE.fullmatch(query):  # the book has not each of them, but its search always finds something
        known = query if query == "IEC141I" else "IEC998I"
        return [{"cite": "MSGS, p. 1", "title": "Messages", "heading": known, "text": f"{known} means that a record is missing."}]
    return [{"cite": f"BOOK{n}, p. {n}", "title": f"Book {n}", "version": "1", "heading": f"Heading {n}",
             "text": f"Passage {n} on {query if n == 9 else 'reports'}."} for n in range(1, 12)]


@functools.cache
def _settings(**settings: Any) -> Settings:
    """A test starts its worker anew up to dozens of times; reading all settings took a fifth of that."""
    return Settings(_env_file=None, zos_systems=json.dumps(SYSTEMS), **settings)


class Rig:
    """A worker on the log and the runs of `folder`; a second one goes on with both."""

    def __init__(self, folder: Path, model: Script, limits: Limits | None = None, clients: LiveClients | None = None,
                 catalogue: Sequence[str] = (), log: Log | None = None, **settings: Any) -> None:
        self.model, self.stand = model, Stand(folder)
        self.log = log or Log(str(folder / "goals.db"))
        self.settings = _settings(**{"zos_tool_groups": "ops", **settings}).model_copy()  # a test may change its own
        self.sources = Sources(self.settings, clients or LiveClients(), tuple(catalogue), search)
        self.client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.stand))
        self.worker = Worker(self.log, self.sources, limits or Limits(look_s=0.01), model,
                             lambda system: Place(self.client, "http://connector", "t", system), sleep=self._sleep)
        self.task = next((task for task, _ in self.log.all("task")), "")

    async def _sleep(self, seconds: float) -> None:
        await asyncio.sleep(min(seconds, 0.01))

    @asynccontextmanager
    async def working(self) -> AsyncIterator[None]:
        self.worker._changed, self.worker._left = asyncio.Event(), asyncio.Event()  # of this loop: each play has its own
        running = asyncio.create_task(self.worker.run())
        try:
            yield
        finally:
            await self.worker.end([running])

    def order(self, action: str, code: str = "", text: str = "", owner: str = OWNER, groups: Sequence[str] = ("ops",), system: str = "",
              among: Sequence[str] | None = None) -> dict[str, Any]:
        """`among` are the tasks that the chat shows, in place of the code of one."""
        code = code or (self.task if action != "new" and among is None else "")
        found = self.worker.order(Order(action=action, owner=owner, groups=tuple(groups), system=system, code=code, text=text, among=tuple(among or ())))
        if action == "new":
            self.task = found["task"].get("code", "")
        return found

    async def rests(self, within_s: float = 20.0) -> str:
        """The state of the task once it is no longer at work."""
        async with asyncio.timeout(within_s):
            while self.task in self.worker._at_work or (state := state_of(self.rows())) == "works":
                await asyncio.sleep(0.005)
        rows = self.rows()  # and what holds of every play
        assert not [n for n, row in enumerate(rows) if row.kind == "end" and unheard(rows[:n])], "a turn ended over words of its user that no request holds"
        assert texts.OUR_FAULT not in [one["content"] for one in of(rows, "message")], "a call met a fault inside Rosetta"
        return state

    def rows(self) -> list[Row]:
        return self.log.rows(self.task)

    def names(self) -> list[str]:
        """The tests of the newest plan."""
        plan = proposal_of(self.rows())
        assert plan is not None
        return [case.test.name for case in plan.cases]

    def play(self, *steps: Callable[[Rig], object]) -> list[str]:
        """Give each order and wait until the task rests; the state after each."""
        async def played() -> list[str]:
            async with self.working():
                states = []
                for step in steps:
                    step(self)
                    states.append(await self.rests())
                return states
        return asyncio.run(played())


def new(rig: Rig) -> object:
    return rig.order("new", text=GOAL, system="SYSA")


def steer(text: str) -> Callable[[Rig], object]:
    return lambda rig: rig.order("steer", text=text)


def resume(rig: Rig) -> object:
    return rig.order("resume")


def said(found: Mapping[str, Any], kind: str = "") -> str:
    """The words of an answer, all of them or those of one kind."""
    return "\n".join(text for one, lines in found["parts"] if kind in ("", one) for text in lines)
