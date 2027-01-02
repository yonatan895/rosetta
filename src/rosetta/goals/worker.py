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
import sqlite3
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import asdict, replace
from functools import partial
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from rosetta.coding_loop.agreement import (
    TESTS_MAX,
    AgreedTest,
    NotUsable,
    check_answer,
    check_test,
)
from rosetta.coding_loop.proposal import read as read_request
from rosetta.goals import texts
from rosetta.goals.agreement import ALL_TESTS_MAX, check_goal, plain
from rosetta.goals.goal import (
    Goal,
    asked,
    given_up,
    left_of,
    planned_anew,
    proposal_of,
    silence,
    tests_of,
    told_of,
)
from rosetta.goals.limits import Limits
from rosetta.goals.log import TURN, Log, Row, of, since
from rosetta.goals.loop import Message, Reply, Stop, broken_off, go, question
from rosetta.goals.model import GoalModel, NoTools, not_ready, status_of
from rosetta.goals.page import (
    DAY_S,
    ENDED,
    LAST,
    LIVE,
    RESUMES,
    SMALL,
    Page,
    about,
    context,
    line,
    page,
    seen,
    state_of,
    when,
)
from rosetta.goals.place import REFUSED, NotReady, Place
from rosetta.goals.reads import Reads, Sources
from rosetta.goals.second import second_tests
from rosetta.logs import error_type, json_log
from rosetta.zos_names import bare

log = logging.getLogger("goals")
AGAIN_S = 600.0
CHECK_AGAIN_S = 60.0
_WITHOUT_RE = re.compile(r"(?i)without (.+)")
_LEADS_RE = re.compile(r"([0-9a-f]{8})(?![\w#$@])\W*", re.IGNORECASE)  # the code of a task before the words for it


class Order(BaseModel):
    """What a user wrote, with the user's tag and proven groups."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["new", "steer", "resume", "result", "context", "stop", "delete", "mine", "list"]
    owner: str = Field(pattern=r"^[0-9a-f]{64}$")
    groups: tuple[str, ...] = Field(default=(), max_length=1000)
    system: str = Field(default="", max_length=28)  # as its user names it: with the entry behind it who has it with several accounts
    code: str = Field(default="", pattern=r"^(?:[0-9a-f]{8})?$")  # of a task
    among: tuple[Annotated[str, Field(pattern=r"^[0-9a-f]{8}$")], ...] = Field(default=(), max_length=1000)  # those that its chat shows, the newest first
    text: str = Field(default="", max_length=texts.TEXT_CHARS_MAX)  # the goal, or words to a task

    def row(self, text: str = "", typed: str = "") -> tuple[str, Mapping[str, Any]]:
        """`text` is what reaches the models of it, `typed` all of it, which never does: a held-back test may stand in it."""
        said = {name: value for name, value in (("text", text), ("typed", typed)) if value}
        return "order", {"what": self.action, "groups": sorted(self.groups), **said}


class Worker:
    def __init__(self, log_: Log, sources_: Sources, limits: Limits, model: GoalModel, place_of: Callable[[str], Place],
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.log, self.sources, self.limits, self.model, self._place_of, self._sleep = log_, sources_, limits, model, place_of, sleep
        self._at_work: dict[str, asyncio.Task[None]] = {}
        self._changed, self._left = asyncio.Event(), asyncio.Event()
        self._not_ready = ""  # why nothing can begin, and since when

    def _systems(self, groups: Collection[str]) -> Mapping[str, str]:
        """The systems on which a user in these groups may have programs written, as this user names them, each with its name in the systems file."""
        config = self.sources.settings.several_systems()
        return {name: place for name, place in config.job_systems(groups).items() if place in config.programs} if config else {}

    def _where(self, rows: Sequence[Row]) -> tuple[str, ...]:
        """The system of a task by its name in the systems file now, with the account with which it began; none where that is there no more."""
        config = self.sources.settings.several_systems()
        return config.known(rows[0].body["system"]) if config else ()

    def _kept(self, system: str) -> str:
        """The same for a row, from the name in the systems file."""
        config = self.sources.settings.several_systems()
        return config.kept(system) if config else system

    def _may(self, rows: Sequence[Row], groups: Collection[str]) -> bool:
        """Whether a user in these groups may have programs written on the system of a task, and with the account of the task."""
        return bool(there := self._where(rows)) and set(there) <= set(self._systems(groups).values())

    def _gone(self, rows: Sequence[Row], groups: Collection[str], text: str = "") -> str:
        """What to say when they may not: `text`, unless they may with another account."""
        system = bare(rows[0].body["system"])
        return (texts.ACCOUNT_GONE if system in map(bare, self._systems(groups)) else text).format(system=system)

    def _lost(self, rows: Sequence[Row], groups: Collection[str]) -> str:
        """The same of what a task has read: where they have a system, but not with the account with which it was read there, or may not read each manual;
        "" for none."""
        if not self.sources.all_readable(of(rows, "read"), groups):
            return texts.MANUALS_GONE
        may = self.sources.permitted(groups)
        lost = next((bare(one) for one in (body["source"] for body in of(rows, "read")) if bare(one) in map(bare, may) and not self.sources.known(one) <= may), "")
        return lost and texts.ACCOUNT_GONE.format(system=lost.partition(" ")[2])

    def _sees(self, rows: Sequence[Row], order: Order) -> bool:
        """Its owner, and from its first run on, because that is on their system too, also everybody else, as long as they may order on the system
        and read what it has read."""
        return ((rows[0].body["owner"] == order.owner or bool(of(rows, "job"))) and self._may(rows, order.groups)
                and frozenset().union(*(self.sources.known(body["source"]) for body in of(rows, "read"))) <= self.sources.permitted(order.groups)
                and self.sources.all_readable(of(rows, "read"), order.groups))

    def _named_for(self, rows: Sequence[Row], order: Order) -> Sequence[Row]:
        """The rows of a task for a page: its system stands in them as the reader names it."""
        there = self._where(rows)
        name = next((name for name, place in self._systems(order.groups).items() if there == (place,)), bare(rows[0].body["system"]))
        return [rows[0]._replace(body={**rows[0].body, "system": name}), *rows[1:]]

    # The orders

    def order(self, order: Order) -> dict[str, Any]:
        if order.action in ("mine", "list"):
            return {"tasks": self._list(order)}
        found = self._new(order) if order.action == "new" else self._about(order)
        self._changed.set()
        log.info(json_log("goals", "order", order=order.action, task=found.task.get("code"), state=found.task.get("state"), audit_tag=order.owner))
        return {"parts": found.parts, "orders": found.orders, "task": found.task}

    def _waits(self, task: str, rows: Sequence[Row]) -> bool:
        return state_of(rows) == "works" and task not in self._at_work

    def _page(self, task: str, order: Order, said: str = "") -> Page:
        rows = self.log.rows(task)
        owns = rows[0].body["owner"] == order.owner
        found = page(task, self._named_for(rows, order), self._sees(rows, order), owns, self.limits, self._waits(task, rows))
        said = said or ("" if not owns else self._lost(rows, order.groups) if self._may(rows, order.groups) else self._gone(rows, order.groups))
        if not said and found.task["state"] == "works":
            at, quiet, system = self.model.silent_since, silence(rows), bare(rows[0].body["system"])
            said = self._not_ready or (texts.MODEL_SILENT.format(at=when(at)) if at else texts.CONNECTOR_SILENT.format(
                system=system, at=when(quiet[0]), minutes=f"{self.limits.run_minutes:g}", why=texts.why_not(system, quiet[2])) if quiet else "")
        if said:
            found.parts.insert(0, ("say", [said]))
        return found

    def _list(self, order: Order) -> list[dict[str, Any]]:
        """The user's own tasks, or all of a system on which this user may order; the newest first."""
        place = self._systems(order.groups).get(order.system)

        def there(task: str) -> bool:
            return place in self._where(rows := self.log.rows(task, "task")) and self._may(rows, order.groups)
        tasks = sorted(((header.at, task) for task, header in self.log.all("task") if (
            header.body["owner"] == order.owner if order.action == "mine" else there(task))), reverse=True)
        small = [(task, self.log.rows(task, *SMALL)) for _, task in tasks[:texts.LISTED]]
        return [line(task, self._named_for(rows, order), self._sees(rows, order), self._waits(task, rows)) for task, rows in small]

    def _own(self, owner: str) -> list[str]:
        return [task for task, header in self.log.all("task") if header.body["owner"] == owner]

    def _new(self, order: Order) -> Page:
        may = self._systems(order.groups)
        if order.system not in may:
            return _said(texts.NOT_ON.format(system=order.system, systems=", ".join(may) or "no system"))
        try:
            goal, tests = _apart(order.text, check_goal)
        except NotUsable as fault:
            return _said(texts.NOT_TAKEN.format(fault=fault))
        header = {"owner": order.owner, "system": self._kept(may[order.system]), "goal": goal, "tests": [asdict(test) for test in tests]}
        for task in self._own(order.owner):
            rows = self.log.rows(task, *SMALL)
            same = self._where(rows) == (may[order.system],) and rows[0].body | {"system": header["system"]} == json.loads(json.dumps(header))
            if same and (state_of(rows) not in ENDED or not seen(rows)):
                self.log.add(task, order.row())
                return self._page(task, order, texts.GIVEN_BEFORE.format(at=when(rows[0].at)) if state_of(rows) in ENDED else "")
        used = {task for task, _ in self.log.all("task")}
        task = next(code for code in iter(lambda: secrets.token_hex(4), None) if code not in used)
        self.log.add(task, ("task", header), order.row())
        return self._page(task, order)

    def _meant(self, order: Order) -> tuple[str, Page | None]:
        """The task of an order: the one with its code, or the one of its chat that it fits; else what to say. A stop looks at all tasks of its user
        where the chat shows none, because it must not be lost. Of others only what the chat shows can be meant, and never changed."""
        if order.code:
            return order.code, None
        mine = {task: state_of(self.log.rows(task, *SMALL)) for task in self._own(order.owner)}
        here = [task for task in dict.fromkeys(order.among) if task in mine]
        others = [task for task in dict.fromkeys(order.among) if task not in mine and order.action in ("result", "context", "stop") and (
            rows := self.log.rows(task)) and self._may(rows, order.groups)]
        live = [task for task in here if mine[task] in LIVE]
        if order.action == "stop":
            fits = live or [*others, *(task for task, state in mine.items() if state in LIVE)]
        elif order.action == "resume":
            fits = [task for task in here if mine[task] in RESUMES]
        elif order.action in ("result", "context"):
            fits = (live or here or others)[:1]
        else:
            fits = here if order.action == "delete" or live != here[:1] else live
        if not fits:
            return ((here or order.among)[0], None) if here or order.among else ("", _said(texts.NO_TASK_HERE))
        if len(fits) == 1 and fits[0] in mine and (fits[0] in here or not order.among) or order.action in ("result", "context"):
            return fits[0], None
        lines = {"steer": "/steer {}: <your words>"}.get(order.action, f"/{order.action} {{}}")
        page_ = _said(texts.WHICH_TASK)
        page_.say("\n".join(f"- `{lines.format(task)}`: {about(rows) if task in mine else texts.SOMEBODYS}" for task in fits if (rows := self.log.rows(task, "task"))))
        page_.orders += [lines.format(task) for task in fits] if order.action == "stop" else []
        return "", page_

    def _steered(self, task: str, rows: Sequence[Row], order: Order) -> str:
        """What its user says to it, at any time: words, which the models read, tests, of which they learn what `told_of` says, or the names of tests
        that are wrong. The plan that stands is then made anew by code."""
        state, typed = state_of(rows), order.text.strip()
        last = next(row for row in reversed(rows) if row.kind == "order")
        if not typed:
            return texts.NOTHING_SAID
        if typed.casefold() == texts.GOES_ON and state in RESUMES and state != "asks":
            return self._resumed(task, rows, order)
        if typed == last.body.get("typed"):  # its user has seen nothing of the task since
            if state != "works":
                self.log.add(task, order.row())
            return "\n".join([texts.TAKEN.format(at=when(last.at)), *([texts.SAME_WORDS] if state == "asks" else [])])
        stands, before = proposal_of(rows), tests_of(rows)[0]
        cases = stands.cases if stands else ()
        if cases and (named := _WITHOUT_RE.fullmatch(typed)):
            return self._taken_out(task, rows, order, named[1])
        there = {replace(test, name="") for test in ([case.test for case in cases if case.start == stands.start] if stands else before)}
        try:
            words, given = _apart(typed, check_answer, stands.start if stands else "")
            tests = [test for test in given if replace(test, name="") not in there]
            if given and not tests and not words:
                raise NotUsable("the task has each of these tests already")
            if len(before) + len(tests) > TESTS_MAX or len(cases) + len(tests) > ALL_TESTS_MAX:
                raise NotUsable(f"a task may have at most {TESTS_MAX} tests of yours, and {ALL_TESTS_MAX} in all")
        except NotUsable as fault:
            return texts.NOT_SENT.format(fault=fault)
        words = words if given else typed
        if state == "asks" and not words and not any(test.shown for test in tests):
            return texts.ANSWER_FIRST
        if stands and not of(since(list(rows), "question"), "asked"):  # a question has numbers of its own
            words = stands.quoted(words)
        anew = planned_anew(rows, stands, tests) if stands and tests else None
        told = told_of(tests, sum(not test.shown for test in (*before, *tests)) if tests else 0)
        self.log.add(task, order.row(words, typed), *([("tests", {"tests": [asdict(test) for test in tests]})] if tests else []),
                     question("\n\n".join(filter(None, (words, *told, texts.PLANNED_ANEW if anew else "")))), *([("proposal", anew)] if anew else []))
        return ""

    def _taken_out(self, task: str, rows: Sequence[Row], order: Order, text: str) -> str:
        """The tests that its user takes for wrong count no more, whoever wrote them."""
        stands = proposal_of(rows)
        assert stands is not None
        names, held = [case.test.name for case in stands.cases], [case.test.name for case in stands.held]
        out, unknown = _named(text, names)
        if unknown or not out:
            return texts.NO_SUCH_TEST.format(name=unknown, names=", ".join(names))
        if len(set(out)) == len(names):
            return texts.TOO_FEW
        unseen = len(set(out) & set(held))
        left = [*(name for name in out if name not in held), *([texts.UNSEEN.format(n=unseen)] if unseen else [])]
        self.log.add(task, order.row("", order.text.strip()), ("wrong", {"tests": [asdict(case.test) for case in stands.cases if case.test.name in out]}),
                     ("proposal", planned_anew(rows, stands, out=out)), question(texts.TAKEN_OUT.format(names=", ".join(left))))
        return ""

    def _resumed(self, task: str, rows: Sequence[Row], order: Order) -> str:
        """Its user wants it to go on and says no more. After a pause, which broke nothing off, the model need not hear of it."""
        state = state_of(rows)
        goes_on = {"paused": ("goes_on", None), "asks": question(texts.WITHOUT_ANSWER)}.get(state, question(texts.GOES_ON))
        self.log.add(task, order.row(), *([goes_on] if state in RESUMES else []))
        return "" if state in RESUMES or state == "works" else texts.NOTHING_TO_RESUME

    def _about(self, order: Order) -> Page:
        """Words, a stop or a deletion by the owner, whatever groups they have now, or a look or a stop by whoever may order on the system."""
        if order.action == "steer" and not order.code and (leads := _LEADS_RE.match(order.text)) and leads[1].lower() in self._own(order.owner):
            order = order.model_copy(update={"code": leads[1].lower(), "text": order.text[leads.end():]})
        task, unclear = self._meant(order)
        if unclear:
            return unclear
        rows = self.log.rows(task)
        owns = bool(rows) and rows[0].body["owner"] == order.owner
        if not owns and not (rows and order.action in ("result", "context", "stop") and self._may(rows, order.groups)):
            return _said(texts.NO_TASK.format(code=task, days=self.limits.keep_days))
        state = state_of(rows)
        if order.action in ("steer", "resume"):
            said = (self._steered if order.action == "steer" else self._resumed)(task, rows, order)
            found = self._page(task, order, said)
            if order.action == "steer" and not said:
                found.parts.insert(0, ("say", [texts.HEARD]))
            return found
        if order.action == "delete" and task in self._at_work:
            return self._page(task, order, texts.AT_WORK)
        if order.action == "delete":
            self._drop([task])
            self._left.set()
            return _said(texts.DELETED.format(code=task))
        if order.action == "stop" and state not in ENDED:
            text = texts.STOPPED if owns else texts.STOPPED_BY_OTHER.format(system=bare(rows[0].body["system"]))
            self.log.add(task, *([order.row()] if owns else []), *given_up(rows), *broken_off(rows), ("stopped", {"reason": "user", "text": text}))
            working = self._at_work.get(task)
            if not (working and working.cancel()):  # else its end wakes who deletes, because until then its run counts as waited for
                self._left.set()
        elif owns and state != "stopped":
            self.log.add(task, order.row())  # the user's groups as they are now
        if order.action == "context" and self._sees(rows, order):
            return context(task, self._named_for(self.log.rows(task), order), owns, self.limits, self.model.called, self._waits(task, rows))
        return self._page(task, order)

    def _drop(self, tasks: Sequence[str]) -> None:
        """All of them, but for the ids of runs that may have left something: z/OS does not list a run whose job is still on its way."""
        for task in tasks:
            rows = self.log.rows(task)
            for run, (number, _) in left_of(rows).items():
                self.log.add(run, ("left", {"system": rows[0].body["system"], "number": number}))
        self.log.drop(tasks)

    # The work

    async def run(self) -> None:
        """Work on what waits, for ever, once the model server showed that it takes tool calls. Until then the pages say why it does not."""
        why, since = "", 0.0
        while True:
            try:
                await self.model.check()
                break
            except Exception as fault:  # noqa: BLE001 - it is asked again
                if (now := not_ready(fault)) != why:
                    why, since = now, self.log.clock()
                self._not_ready = why.format(at=when(since))
                if isinstance(fault, NoTools):
                    log.error(json_log("goals", "no_tool_calls"))
                else:
                    log.warning(json_log("goals", "model_not_checked", error=error_type(fault), status=status_of(fault)))
            await self._sleep(CHECK_AGAIN_S)
        self._not_ready = ""
        async with asyncio.TaskGroup() as group:  # a task that cannot even write down how it ended ends them all, and the process is started anew
            while True:
                self._start(group)
                await self._changed.wait()
                self._changed.clear()

    def _start(self, group: asyncio.TaskGroup) -> None:
        """Begin what waits, the oldest first; one user has one task at work at a time."""
        found: dict[str, list[Row]] = {}
        for task, row in self.log.all("task", *TURN, "end", "stopped"):
            found.setdefault(task, []).append(row)
        busy = {found[task][0].body["owner"] for task in self._at_work if task in found}
        for _, task in sorted((rows[-1].at, task) for task, rows in found.items() if rows[0].kind == "task" and self._waits(task, rows)):
            owner = found[task][0].body["owner"]
            if len(self._at_work) < self.limits.tasks_at_once and owner not in busy:
                busy.add(owner)
                self._at_work[task] = group.create_task(self._work(task))
                self._at_work[task].add_done_callback(partial(self._rests, task))

    def _rests(self, task: str, work: asyncio.Task[None]) -> None:
        """It is at work no more. Not at the end of `_work`, which never begins when a stop comes before its first step."""
        del self._at_work[task]
        self._changed.set()
        if work.cancelled():
            self._left.set()

    async def _work(self, task: str) -> None:
        """Until its turn ends. What lets it wait for its user is a row too, but for a stop, which has one already, and an end of the worker,
        after which it goes on."""
        try:
            await self._turn(task)
        except Stop as stop:
            self.log.add(task, ("stopped", {"reason": stop.reason, "text": stop.text}))
        except sqlite3.Error:  # a log that cannot be written: another process goes on from what it holds
            raise
        except Exception as fault:
            log.error(json_log("goals", "task_failed", task=task), exc_info=fault)
            self.log.add(task, ("stopped", {"reason": "fault", "text": texts.FAULT}))

    async def _turn(self, task: str) -> None:
        rows = self.log.rows(task)
        there, limits = self._where(rows), self.limits
        system = there[0] if len(there) == 1 else ""
        may = partial(self._may_go_on, task, system)

        async def ask(messages: Sequence[Message], tools: Sequence[Message], may_call: bool, most: int = 0) -> Reply:
            may()
            reply = await self.model.ask(messages, tools, may_call, most)
            may()  # the wait may have been long
            return reply

        async def ask_second(messages: Sequence[Message]) -> Reply:
            reply = await ask(messages, (), False)
            self.log.add(task, reply.used)
            return reply

        may()
        place = self._place_of(system)
        reads = Reads(self.sources.of_now(), self.log, task, system, limits)
        spoken = await asked(self.log, task, place.system, place.spoken, lambda _: True, limits, self._sleep, may)
        if not spoken.languages:
            raise Stop("connector", texts.LACKS.format(system=place.system, said="Its connector names none."))
        goal = Goal(self.log, task, place, spoken, partial(second_tests, ask_second), reads.explained, limits, self._sleep, may)
        if not of(rows, "start"):
            self.log.add(task, *goal.begin(reads.about(), await reads.first_look(rows[0].body["goal"])))
        await go(self.log, task, ask, {**reads.tools(), **goal.tools()}, limits, goal.gate, goal.begins)

    def _may_go_on(self, task: str, system: str) -> None:
        """`Stop` when the user's last order is too old to act for them, or their groups may no longer order on this system, by its name in the
        systems file, or have another account now where the task has read."""
        rows = self.log.rows(task, "task", "order", "read")
        last = next(row for row in reversed(rows) if row.kind == "order")
        if self.log.clock() - last.at > self.limits.rights_hours * 3600:
            raise Stop("rights", texts.RIGHTS_OLD.format(hours=f"{self.limits.rights_hours:g}"))
        if system not in self._systems(last.body["groups"]).values():
            raise Stop("rights", self._gone(rows, last.body["groups"], texts.RIGHTS_GONE))
        if lost := self._lost(rows, last.body["groups"]):
            raise Stop("rights", lost)

    async def end(self, others: Sequence[asyncio.Task[None]]) -> None:
        """The process ends: every task stops where it is, and its rows say how it goes on."""
        for one in (tasks := [*others, *self._at_work.values()]):
            one.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def tidy(self) -> None:
        """Every day, and after a stop: drop old tasks, and delete what runs left on z/OS, but not the run that a task still waits for."""
        while True:
            self._left.clear()
            last = {task: row.at for task, row in self.log.all(*LAST)}  # the newest of each
            old = [task for task, at in last.items() if self.log.clock() - at > self.limits.keep_days * DAY_S and task not in self._at_work]
            self._drop(old)
            self._drop_first_form()
            left, wait = await self._delete_left()
            log.info(json_log("goals", "tidy", dropped=len(old), left=left))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._left.wait(), wait)

    def _drop_first_form(self) -> None:
        """The same rule for the tasks of an earlier release, all at once: nobody can delete one of them from here."""
        try:
            if self.log.drop_first_form(self.limits.keep_days * DAY_S):
                log.info(json_log("goals", "earlier_store_removed"))
        except (sqlite3.Error, OSError) as fault:  # it stays, and nothing waits for it
            log.warning(json_log("goals", "earlier_store_not_read", error=error_type(fault)))

    async def _delete_left(self) -> tuple[int, float]:
        """Delete what runs left for which no task waits. How many of them are not known to be gone, a system that did not name them all as one more,
        and after how long to look again."""
        config, left, wait = self.sources.settings.several_systems(), 0, DAY_S
        for system in config.programs if config else ():
            place, known, again = self._place_of(system), self._ended(system), 0.0
            name = self._kept(system)
            tried = [row.at + DAY_S - self.log.clock() for row in self.log.rows(name, "kept")]  # the list itself, when it was refused
            if tried and tried[-1] > 0:
                left, wait = left + 1, min(wait, tried[-1])
                continue
            try:
                there, whole = await place.left()
                if tried:
                    self.log.drop([name])
                for run in dict.fromkeys([*known, *there]):
                    if run not in self._awaited() and (again := await self._cleared(system, place, run, known.get(run))):
                        left, wait = left + 1, min(wait, again)
                again = 0.0 if whole else AGAIN_S
            except NotReady as fault:
                again = AGAIN_S
                if fault.why in REFUSED:
                    self.log.add(name, ("kept", {"id": name, "why": fault.why, "what": fault.what, "left": []}))
                    again = DAY_S
            if again:
                left, wait = left + 1, min(wait, again)
        return left, wait

    async def _cleared(self, system: str, place: Place, run: str, known: _Ended | None) -> float:
        """Delete what a run left, and write down when it is gone. Else after how long it is tried again: what z/OS refused to delete, or still held
        after a day, only once a day, because refusals add up."""
        now = self.log.clock()
        one = known or _Ended("", None, False, now)
        tried = [row.at for row in self.log.rows(one.task or run, "kept") if row.body["id"] == run]
        if tried and now < tried[-1] + DAY_S:
            return tried[-1] + DAY_S - now
        kept = await place.delete(run, one.number)
        has_task = bool(self.log.rows(one.task, "task"))  # else it was dropped, perhaps just now, and the rows of the run stand under its own id
        if kept:
            if known is None:
                self.log.add(run, ("left", {"system": self._kept(system), "number": None}))
            if now < one.at + DAY_S and not kept.refused(one.over):
                return AGAIN_S
            self.log.add(one.task if has_task else run, ("kept", {"id": run, "why": kept.why, "what": kept.what, "left": list(kept.names)}))
            return DAY_S
        if has_task:
            self.log.add(one.task, ("cleared", {"id": run}))
        elif known:
            self.log.drop([run])
        return 0.0

    def _awaited(self) -> set[str]:
        """The runs that a task still waits for, or deletes itself because it is at work."""
        ran = {body["id"] for _, (_, body, _) in self.log.all("ran")}
        return {body["id"] for task, (_, body, _) in self.log.all("job") if body["id"] not in ran or task in self._at_work}

    def _ended(self, system: str) -> dict[str, _Ended]:
        """The runs on this system whose data may be there still although nobody waits for them."""
        found = {run: _Ended("", row.body["number"], False, row.at) for run, row in self.log.all("left") if self._where([row]) == (system,)}
        for task, _ in self.log.all("task"):
            if task not in self._at_work and self._where(self.log.rows(task, "task")) == (system,):
                rows = self.log.rows(task, "job", "ran", "cleared")
                at = {body["id"]: at for kind, body, at in rows if kind == "ran"}
                found |= {run: _Ended(task, *one, at[run]) for run, one in left_of(rows).items() if run in at}
        return found


class _Ended(NamedTuple):
    """A run for which nobody waits."""

    task: str  # none when it was dropped, or never known here
    number: str | None  # of its job
    over: bool  # its end is known
    at: float  # since when nobody waits


def _named(text: str, names: Sequence[str]) -> tuple[list[str], str]:
    """Which of these names a text holds, with commas between them, and the first word of it that is none."""
    wanted = [part.strip(" \t\r\n.;`'\"*").lower() for part in text.split(",")]
    known = {name.lower(): name for name in names}
    return [known[one] for one in wanted if one in known], next((one for one in wanted if one and one not in known), "")


def _apart(text: str, check: Callable[[str], None], start: str = "") -> tuple[str, list[AgreedTest]]:
    """The words of a user, once `check` finds nothing of a test in them, and the tests that stand under a line "tests:". `NotUsable` says what is
    wrong with either."""
    words, tests = read_request(text, start)
    check(words)
    found = [replace(test, name=plain(test.name)) for test in tests or ()]
    if tests is not None and not found:
        raise NotUsable('there is no test under "tests:"')
    if len(found) > TESTS_MAX:
        raise NotUsable(f"there may be at most {TESTS_MAX} tests")
    for number, test in enumerate(found, 1):
        check_test(test, number)
    if len({test.name.lower() for test in found}) != len(found):
        raise NotUsable("two tests have the same name")
    return words, found


def _said(text: str) -> Page:
    return Page([("say", [text])])
