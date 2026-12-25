"""The coding loop inside the job service of its test system (ADR-0028, decision 16; docs/agent.md#programs).

That process has the only password of the system, its count of refused logons and its limit of sessions, so the loop is one thread there
and no service of its own. The chat's orders come over `POST /jobs` like those for jobs. They read and write the store alone, so each is
answered at once and does nothing twice when it is sent twice; what follows from a yes is the thread's to do.

A fault of the store, the model or the loop ends no other work of the process: it is logged, and tried again after a minute or at the
next yes.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from rosetta.coding_loop import proposal, texts
from rosetta.coding_loop.agreement import CODE_CHARS, Agreement, NotUsable
from rosetta.coding_loop.gateway import GatewayModel
from rosetta.coding_loop.limits import Limits
from rosetta.coding_loop.loop import Loop, Model, place, what_failed
from rosetta.coding_loop.prompt import Prompt
from rosetta.coding_loop.rexx import PLAIN
from rosetta.coding_loop.runs import RunJobs
from rosetta.coding_loop.store import Damaged, TaskStore, WorkerHeld, Yes
from rosetta.config import Settings
from rosetta.zos_jobs.connection import JobConnection, log
from rosetta.zos_jobs.form import check_programs
from rosetta.zos_jobs.system import JobSystem

# How a part of an answer is shown: a sentence of ours, our text form in a block, a program, or what was read from the system.
Kind = Literal["say", "form", "rexx", "data"]
type Part = tuple[Kind, list[str]]
type Answer = dict[str, Any]  # `parts`, and `at` where they hold what was read from the system: when it was read
type Order = Callable[[], Answer]

IDLE_S = 60.0
CLEAN_EVERY_S = 86400.0
CLEAN_S = 60.0
_OWNER_RE = re.compile(r"[0-9a-f]{64}")  # the audit tag of a signed-in user, never a name
_CODE_RE = re.compile(rf"[0-9a-f]{{{CODE_CHARS}}}")


def _say(text: str) -> Answer:
    return {"parts": [("say", [text])]}


def _proposal(agreement: Agreement) -> Answer:
    return {"parts": [("say", [texts.PROPOSED]), ("form", proposal.write(agreement)), ("say", texts.told_proposal(agreement))]}


class Programs:
    """The programs that are written on one test system. Thread-safe; `start` begins the work."""

    def __init__(self, runs: RunJobs, model: Model, path: Path, limits: Limits) -> None:
        self.system = runs.system.name
        self._runs, self._model, self._path, self._limits = runs, model, path, limits
        self._store: TaskStore | None = None
        self._opening = threading.Lock()
        self._agreed = threading.Event()
        self._cleaned = float("-inf")

    def start(self) -> None:
        threading.Thread(target=self._work_forever, name="programs", daemon=True).start()

    # The orders

    def order(self, asked: Mapping[str, Any]) -> Order:
        """What a request asks for, ready to run. `KeyError` or `ValueError` for a request that is none, here and never while it runs."""
        owner, code = str(asked["owner"]), None if asked.get("id") is None else str(asked["id"])
        if not _OWNER_RE.fullmatch(owner) or not (code is None or _CODE_RE.fullmatch(code)):
            raise ValueError("owner or id")

        def ordered(act: Callable[[TaskStore], Answer]) -> Order:
            return lambda: {"text": "", "lines": [], "id": code} | self._answered(act)
        match asked["action"]:
            case "program-propose":
                text = str(asked["text"])
                return ordered(lambda store: self._propose(store, owner, text))
            case "program-agree" if code is not None:
                return ordered(lambda store: self._agree(store, owner, code))
            case "program-list":
                return ordered(lambda store: self._list(store, owner))
            case "program-result":
                return ordered(lambda store: self._result(store, owner, code))
            case "program-stop":
                return ordered(lambda store: self._stop(store, owner, code))
        raise ValueError("action")

    def _answered(self, act: Callable[[TaskStore], Answer]) -> Answer:
        try:
            return act(self._opened())
        except Damaged:
            return _say(texts.DAMAGED)
        except Exception as exc:  # noqa: BLE001 - its own message could hold a text of the user, which no log may
            log(f"system={self.system} programs: the store failed: error={type(exc).__name__} at {place(exc)}")
            return _say(texts.NO_STORE.format(system=self.system))

    def _propose(self, store: TaskStore, owner: str, text: str) -> Answer:
        try:
            request, tests = proposal.read(text)
            agreement = Agreement.propose(self.system, request, tests or (), self._limits)
        except NotUsable as fault:
            return _say(texts.NOT_PROPOSED.format(fault=fault))
        store.propose(owner, agreement)
        return _proposal(agreement)

    def _agree(self, store: TaskStore, owner: str, code: str) -> Answer:
        yes = store.agree(owner, code)
        if yes is Yes.RUN_GOES_ON:
            return _say(texts.told_run_goes_on(store.going(owner), self.system))
        if yes is Yes.TOO_MANY_LEFT:
            return _say(texts.told_left_over(store.leftovers(), self.system))
        if yes is Yes.STARTED:
            self._agreed.set()
            task = store.find(owner, code)
            assert task is not None
            log(f"coding task={task.id} agreed to: code={code}")  # the agent's log says by whom
            return _say(texts.told_yes(yes, self.system, code, self._limits, before=store.before(task.id), minutes=task.agreement.minutes))
        told = _say(texts.told_yes(yes, self.system, code, self._limits))
        if yes is not Yes.ALREADY:
            return told
        now = self._result(store, owner, code)
        return now | {"parts": told["parts"] + now["parts"]}

    def _list(self, store: TaskStore, owner: str) -> Answer:
        if not (listed := store.newest(owner, texts.LISTED)):
            return _say(texts.NONE.format(system=self.system))
        parts: list[Part] = [("say", [texts.LIST.format(system=self.system)]), ("form", texts.told_list(listed))]
        if any(one.state == "working" for one in listed) and (task := store.find(owner)) is not None:
            parts.append(("say", [texts.told_progress(task, store.before(task.id), store.now())]))
        return {"parts": parts}

    def _result(self, store: TaskStore, owner: str, code: str | None) -> Answer:
        task = store.find(owner, code)
        if task is None:
            return _say((texts.NOT_FOUND if code else texts.NONE).format(system=self.system, code=code, days=self._limits.keep_days))
        if task.state == "proposed":
            return _proposal(task.agreement)
        if task.ended is None:
            return _say(texts.told_progress(task, store.before(task.id), store.now()))
        if task.best is None:
            return _say(texts.told_end(task))
        version, found = task.version(task.best), texts.finding(task)
        parts: list[Part] = [("say", [texts.told_end(task)] + ([] if found else [texts.MEANS]))]
        if found:
            parts += [("say", [texts.FOUND.format(n=version.n)]), ("data", found.split("\n"))]
        parts += [("say", [texts.PROGRAM.format(n=version.n)]), ("rexx", version.program.split("\n")),
                  ("say", [texts.RUNS]), ("form", texts.evidence(task, version))]
        # All of it was read from the system by then.
        return {"parts": parts, "at": f"{datetime.fromtimestamp(task.ended, UTC):%Y-%m-%dT%H:%M:%SZ}"}

    def _stop(self, store: TaskStore, owner: str, code: str | None) -> Answer:
        task = store.find(owner, code)
        if task is None or not store.stop(owner, task.agreement.code):
            return _say(texts.NOT_STOPPED.format(system=self.system))
        return _say(texts.STOPPED.format(system=self.system, code=task.agreement.code))

    # The operator's side

    def jcl(self) -> list[str]:
        """The job of one run, with an example id and no random number. Nothing is sent."""
        return self._runs.jcl("J00A0000", "0" * 16, PLAIN, "")

    def check(self, within_s: float) -> tuple[list[str], bool]:
        """Whether the store can be written and the model answers: what the self-test of the jobs cannot see."""
        lines, good = [], True
        for what, tried in (("the store of programs", self._try_store), ("the model that writes programs", lambda: self._try_model(within_s))):
            try:
                tried()
                lines.append(f"{what}: ok")
            except Exception as exc:  # noqa: BLE001 - each way to fail is one line for the operator
                lines.append(f"{what}: failed: {what_failed(exc)}")
                good = False
        return lines, good

    def _try_store(self) -> None:
        self._opened().purge()

    def _try_model(self, within_s: float) -> None:
        if not self._model(Prompt("Answer with one word.", "Say yes."), within_s).strip():
            raise ValueError("empty")

    # The work

    def _opened(self) -> TaskStore:
        with self._opening:
            if self._store is None:
                self._store = TaskStore(self._path, self._limits)
            return self._store

    def _work_forever(self) -> None:
        while True:
            try:
                self._work()
            except WorkerHeld:
                log(f"system={self.system} programs: another process works on the store, so this one waits")
            except Exception as exc:  # noqa: BLE001 - the next try goes on from what is stored
                log(f"system={self.system} programs: the work broke off: error={type(exc).__name__} at {place(exc)}")
            self._rest()

    def _rest(self) -> None:
        """A minute, or until the next yes. What was stored before the clearing is found by the look that follows it."""
        self._agreed.wait(IDLE_S)
        self._agreed.clear()

    def _work(self) -> None:
        store = self._opened()
        with store.work() as work:
            loop = Loop(work, self._runs, self._model)
            while True:
                if time.monotonic() - self._cleaned >= CLEAN_EVERY_S:
                    self._cleaned = time.monotonic()  # first, so that a cleaning that fails keeps no program waiting
                    done = loop.clean(within_s=CLEAN_S)
                    log(f"system={self.system} programs: daily cleaning deleted={store.purge()} nothing_left={done}")
                while loop.work_once():
                    pass
                self._rest()


def programs_of(system: JobSystem, held: Mapping[str, Any], connect: Callable[[JobSystem], JobConnection]) -> Programs:
    """The programs of a jobs block that has them. `KeyError`, `TypeError` or `ValueError` for a block that cannot be used."""
    check_programs(prefix=held["prefix"], tasks_a_day=held["tasks_a_day"], keep_days=held["keep_days"])
    return Programs(RunJobs(system, connect, held["prefix"]), GatewayModel(Settings()), Path(held["path"]),
                    Limits(tasks_a_day=held["tasks_a_day"], keep_days=held["keep_days"]))
