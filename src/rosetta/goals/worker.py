"""The worker of the goals: it takes a user's orders, works on a few tasks at once and says what a user may see (ADR-0029).

The log is its only state. A worker that starts goes on with every task that has not ended, and an order that comes twice does nothing
twice. A task is shown to those who may order programs on its system and may use every source that it has read.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any, Protocol

from rosetta.coding_loop.agreement import TESTS_MAX, NotUsable, check_request, check_test
from rosetta.coding_loop.proposal import read as read_request
from rosetta.goals import texts
from rosetta.goals.agreement import Proposal
from rosetta.goals.goal import Goal, TimeOver, agreed, answered, proposal_of
from rosetta.goals.limits import Limits
from rosetta.goals.log import Log, Row, newest, of
from rosetta.goals.loop import Message, Reply, Stop, go
from rosetta.goals.model import NoTools
from rosetta.goals.page import ENDED, SMALL, Page, line, page, sources, state_of, when
from rosetta.goals.place import NotReady, Place
from rosetta.goals.reads import Reads, Sources
from rosetta.goals.second import second_tests
from rosetta.logs import error_type, json_log

log = logging.getLogger("goals")
AGAIN_S, DAY_S = 600.0, 86_400.0
CHECK_AGAIN_S = 60.0
_YES = re.compile(r"\W*(?:(?:yes|i agree|agreed?|ok|okay|go ahead|start(?: it)?|do it|please|כן|מאשרת?|מסכים|מסכימה|בסדר|אוקיי?|קדימה|בבקשה)\b\W*)+",
                  re.IGNORECASE)


class Model(Protocol):
    @property
    def silent_since(self) -> float | None: ...

    async def ask(self, messages: Sequence[Message], tools: Sequence[Message], may_call: bool) -> Reply: ...

    async def check(self) -> None: ...


@dataclass(frozen=True)
class Order:
    """What a user wrote, with the user's tag and proven groups. `code` names a proposal to agree to, else a task."""

    action: str
    owner: str
    groups: tuple[str, ...] = ()
    system: str = ""
    code: str = ""
    text: str = ""  # the goal, an answer, or the names of held-back tests to leave out

    @property
    def row(self) -> tuple[str, Mapping[str, Any]]:
        return "order", {"what": self.action, "groups": sorted(self.groups), **({"text": self.text.strip()} if self.action == "answer" else {})}


class Worker:
    def __init__(self, log_: Log, sources_: Sources, limits: Limits, model: Model, place_of: Callable[[str], Place],
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.log, self.sources, self.limits, self.model, self._place_of, self._sleep = log_, sources_, limits, model, place_of, sleep
        self._at_work: dict[str, asyncio.Task[None]] = {}
        self._changed, self._left = asyncio.Event(), asyncio.Event()
        self.closed = ""  # why no goal is taken

    def _systems(self, groups: Collection[str]) -> tuple[str, ...]:
        """The systems on which a user in these groups may have programs written."""
        config = self.sources.settings.several_systems()
        return tuple(one for one in config.job_systems(groups) if one in config.programs) if config else ()

    def _sees(self, rows: Sequence[Row], groups: Collection[str]) -> bool:
        return rows[0].body["system"] in self._systems(groups) and set(sources(rows)) <= self.sources.permitted(groups)

    # The orders

    def order(self, order: Order) -> dict[str, Any]:
        if order.action in ("mine", "list"):
            return {"tasks": self._list(order)}
        found = {"new": self._new, "agree": self._agree}.get(order.action, self._about)(order)
        self._changed.set()
        log.info(json_log("goals", "order", order=order.action, task=found.task.get("code"), state=found.task.get("state"), audit_tag=order.owner))
        return {"parts": found.parts, "orders": found.orders, "task": found.task}

    def _waits(self, task: str, rows: Sequence[Row]) -> bool:
        return state_of(rows) == "works" and task not in self._at_work

    def _page(self, task: str, order: Order, said: str = "") -> Page:
        rows = self.log.rows(task)
        found = page(task, rows, self._sees(rows, order.groups), rows[0].body["owner"] == order.owner, self._waits(task, rows))
        if (silent := self.model.silent_since) and not said and found.task["state"] == "works":
            said = texts.SILENT.format(at=when(silent))
        if said:
            found.parts.insert(0, ("say", [said]))
        return found

    def _list(self, order: Order) -> list[dict[str, Any]]:
        """The user's own tasks, or all of a system on which this user may order; the newest first."""
        may = self._systems(order.groups)
        tasks = sorted(((header.at, task) for task, header in self.log.all("task") if (
            header.body["owner"] == order.owner if order.action == "mine" else order.system == header.body["system"] in may)), reverse=True)
        small = [(task, self.log.rows(task, *SMALL)) for _, task in tasks[:texts.LISTED]]
        return [line(task, rows, self._sees(rows, order.groups), self._waits(task, rows)) for task, rows in small]

    def _own(self, owner: str) -> list[str]:
        return [task for task, header in self.log.all("task") if header.body["owner"] == owner]

    def _new(self, order: Order) -> Page:
        may = self._systems(order.groups)
        if order.system not in may:
            return _said(texts.NOT_ON.format(system=order.system, systems=", ".join(may) or "no system"))
        if self.closed:
            return _said(self.closed)
        try:
            goal, brought = read_request(order.text)
            check_request(goal)
            if len(brought or ()) > TESTS_MAX:
                raise NotUsable(f"there may be at most {TESTS_MAX} tests")
            for number, test in enumerate(brought or (), 1):
                check_test(test, number)
            if len({test.name for test in brought or ()}) != len(brought or ()):
                raise NotUsable("two tests have the same name")
        except NotUsable as fault:
            return _said(texts.NOT_TAKEN.format(fault=fault))
        header = {"owner": order.owner, "system": order.system, "goal": goal, "tests": [asdict(test) for test in brought or ()]}
        open_ = {task: rows for task in self._own(order.owner) if state_of(rows := self.log.rows(task, *SMALL)) not in ENDED}
        for task, rows in open_.items():
            if rows[0].body == json.loads(json.dumps(header)):
                return self._page(task, order)
        if len(open_) >= self.limits.open_of_a_user:
            orders = [f"result of task {task}" for task in open_]
            return _said(texts.TOO_MANY.format(n=len(open_), orders=", ".join(f"`{one}`" for one in orders)), orders)
        used = {task for task, _ in self.log.all("task")}
        task = next(code for code in iter(lambda: secrets.token_hex(4), None) if code not in used)
        self.log.add(task, ("task", header), order.row)
        return self._page(task, order)

    def _agree(self, order: Order) -> Page:
        for task in self._own(order.owner):
            header, *proposals = self.log.rows(task, "task", "proposal")
            if header.body["system"] in self._systems(order.groups) and any(
                    Proposal.from_text(one.body["text"]).code == order.code for one in proposals):
                return self._page(task, order, self._agreed(task, self.log.rows(task), order))
        return _said(texts.NO_PROPOSAL.format(code=order.code))

    def _agreed(self, task: str, rows: Sequence[Row], order: Order) -> str:
        """The yes to a proposal, or to the rest of it once a held-back test failed twice and is left out as wrong; else why it was not
        taken."""
        proposal, state = proposal_of(rows), state_of(rows)
        if proposal is None or proposal.code != order.code:
            return texts.CHANGED.format(code=order.code)
        held = [case.test.name for case in proposal.held]
        out, unknown = _named(order.text, held)
        if unknown:
            return texts.NOT_HELD.format(name=order.text, names=", ".join(held))
        if state != "proposes" and not (state == "doubts" and out):
            return "" if agreed(rows) else texts.NOT_NOW
        if state == "proposes" and out and len(out) == len(held):
            return texts.ONE_STAYS
        if proposal.without(out).against():
            return texts.NOT_ALL
        if state == "doubts":
            said, out = texts.YES_TO_THE_REST, list(dict.fromkeys([*(newest(rows, "yes") or {"without": ()})["without"], *out]))
        else:
            said = texts.YES.format(code=order.code, without=texts.WITHOUT.format(n=len(out)) if out else "")
        self.log.add(task, order.row, ("yes", {"code": order.code, "without": out}), ("question", {"role": "user", "content": said}))
        return ""

    def _about(self, order: Order) -> Page:
        """An answer, a stop or a deletion by the owner, whatever groups they have now, or a look at the result by whoever may order on the
        system."""
        rows = self.log.rows(order.code)
        owns = bool(rows) and rows[0].body["owner"] == order.owner
        if not rows or not owns and rows[0].body["system"] not in self._systems(order.groups):
            return _said(texts.NO_TASK.format(code=order.code))
        if not owns:
            return self._page(order.code, order) if order.action == "result" else _said(texts.NOT_YOURS.format(code=order.code))
        state, said = state_of(rows), ""
        if order.action == "answer":
            said = (texts.AT_WORK if state == "works" else texts.HAS_ENDED if state == "stopped" else texts.NO_WORDS if not order.text.strip()
                    else texts.NOT_A_YES if state == "proposes" and _YES.fullmatch(order.text) else "")
            if not said:
                self.log.add(order.code, order.row, ("question", {"role": "user", "content": order.text.strip()}))
        elif order.action == "stop" and state not in ENDED:
            self.log.add(order.code, order.row, ("stopped", {"reason": "user", "text": texts.STOPPED, "final": True}))
            if working := self._at_work.get(order.code):
                working.cancel()
            self._left.set()
        elif order.action == "delete":
            if state != "works":
                self.log.drop([order.code])
                self._left.set()
                return _said(texts.DELETED.format(code=order.code))
            said = texts.STOP_FIRST
        elif state != "stopped":
            self.log.add(order.code, order.row)  # the user's groups as they are now
        return self._page(order.code, order, said)

    # The work

    async def run(self) -> None:
        """Work on what waits, for ever, once the model server showed that it takes tool calls."""
        while not self.closed:
            try:
                await self.model.check()
                break
            except NoTools as fault:
                self.closed = str(fault)
                log.error(json_log("goals", "no_tool_calls"))
            except Exception as fault:  # noqa: BLE001 - it is asked again
                log.warning(json_log("goals", "model_not_checked", error=error_type(fault)))
                await self._sleep(CHECK_AGAIN_S)
        async with asyncio.TaskGroup() as group:  # a task that cannot even write down how it ended ends them all, and the process is started anew
            while not self.closed:
                self._start(group)
                await self._changed.wait()
                self._changed.clear()

    def _start(self, group: asyncio.TaskGroup) -> None:
        """Begin what waits, the oldest first; one user has one task at work at a time."""
        found: dict[str, list[Row]] = {}
        for task, row in self.log.all("task", "question", "end", "stopped"):
            found.setdefault(task, []).append(row)
        for _, task in sorted((rows[-1].at, task) for task, rows in found.items() if rows[0].kind == "task" and self._waits(task, rows)):
            at_work = Counter(found[one][0].body["owner"] for one in self._at_work if one in found)
            if len(self._at_work) < self.limits.tasks_at_once and at_work[found[task][0].body["owner"]] < self.limits.tasks_of_a_user:
                self._at_work[task] = group.create_task(self._work(task))

    async def _work(self, task: str) -> None:
        """Until its turn ends. What ends it otherwise is a row too, but for a stop by its user, which has one already, and an end of the
        worker, after which it goes on."""
        try:
            await self._turn(task)
        except Stop as stop:
            self.log.add(task, ("stopped", {"reason": stop.reason, "text": stop.text, "final": stop.final}))
        except Exception as fault:  # noqa: BLE001 - its user can let it go on
            log.error(json_log("goals", "task_failed", task=task, error=error_type(fault)))
            self.log.add(task, ("stopped", {"reason": "fault", "text": texts.FAULT, "final": False}))
        finally:
            self._at_work.pop(task, None)
            self._changed.set()

    async def _turn(self, task: str) -> None:
        await self.sources.complete()
        rows = self.log.rows(task)
        system, proposal = rows[0].body["system"], agreed(rows)
        limits = replace(self.limits, **dict(proposal.limits)) if proposal else self.limits

        async def ask(messages: Sequence[Message], tools: Sequence[Message], may_call: bool) -> Reply:
            self._may_go_on(task, system)
            reply = await self.model.ask(messages, tools, may_call)
            self._may_go_on(task, system)  # the wait may have been long
            return reply

        async def ask_second(messages: Sequence[Message]) -> Reply:
            reply = await ask(messages, (), False)
            self.log.add(task, reply.used)
            return reply

        place, reads = self._place_of(system), Reads(self.sources, self.log, task, system, limits)
        try:
            spoken = await answered(place, place.spoken, self.log.clock() + limits.run_minutes * 60, self.log.clock, limits.look_s, self._sleep)
        except TimeOver:
            raise Stop("connector", texts.NO_CONNECTOR.format(system=system), final=False) from None
        if not spoken.languages:
            raise Stop("connector", texts.NO_LANGUAGE.format(system=system), final=False)
        goal = Goal(self.log, task, place, spoken, lambda *said: second_tests(ask_second, *said), limits, reads.explained, sleep=self._sleep)
        if not of(rows, "start"):
            self.log.add(task, *goal.begin(reads.about(), await reads.first_look(rows[0].body["goal"])))
        await go(self.log, task, ask, {**reads.tools(), **goal.tools()}, limits, goal.gate, goal.state)

    def _may_go_on(self, task: str, system: str) -> None:
        """`Stop` when the user's last order is too old to act for them, or their groups may no longer order on this system."""
        last = self.log.rows(task, "order")[-1]
        if self.log.clock() - last.at > self.limits.rights_hours * 3600:
            raise Stop("rights", texts.RIGHTS_OLD.format(hours=f"{self.limits.rights_hours:g}"), final=False)
        if system not in self._systems(last.body["groups"]):
            raise Stop("rights", texts.RIGHTS_GONE.format(system=system), final=False)

    async def end(self, others: Sequence[asyncio.Task[None]]) -> None:
        """The process ends: every task stops where it is, and its rows say how it goes on."""
        for one in (tasks := [*others, *self._at_work.values()]):
            one.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def tidy(self) -> None:
        """Every day, and after a stop: drop old tasks, and delete what runs left on z/OS, but not the run that a task still waits for."""
        while True:
            self._left.clear()
            last = {task: row.at for task, row in self.log.all("task", "order", "end", "stopped")}  # the newest of each
            old = [task for task, at in last.items() if self.log.clock() - at > self.limits.keep_days * DAY_S and task not in self._at_work]
            self.log.drop(old)
            left = await self._delete_left()
            log.info(json_log("goals", "tidy", dropped=len(old), left=left))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._left.wait(), AGAIN_S if left else DAY_S)

    async def _delete_left(self) -> int:
        """How many runs, or systems that gave no answer, are still to be looked at."""
        config, left = self.sources.settings.several_systems(), 0
        for system in config.programs if config else ():
            place = self._place_of(system)
            try:
                for run in await place.left():
                    left += run not in self._awaited() and bool(await place.delete(run, None))
            except NotReady:
                left += 1
        return left

    def _awaited(self) -> set[str]:
        """The runs that a task still waits for."""
        ended = {body["id"] for _, (_, body, _) in self.log.all("ran")}
        return {body["id"] for task, (_, body, _) in self.log.all("job") if body["id"] not in ended
                and state_of(self.log.rows(task, "question", "end", "stopped")) != "stopped"}


def _named(text: str, names: Sequence[str]) -> tuple[list[str], str]:
    """Which of these names a text holds, and what else it holds besides commas, quotes and the words "and" and "test"."""
    rest, found = " ".join(text.lower().split()), []
    for name in sorted(names, key=len, reverse=True):
        if name.lower() in rest:
            rest = rest.replace(name.lower(), " ", 1)
            found.append(name)
    return found, re.sub(r"[\s,;.`'\"*]|\b(?:and|tests?)\b", "", rest)


def _said(text: str, orders: Sequence[str] = ()) -> Page:
    found = Page(orders=list(orders))
    found.say(text)
    return found
