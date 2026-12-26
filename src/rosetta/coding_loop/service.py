"""The coding loop inside the job service of its test system (ADR-0028, decision 16; docs/agent.md#programs).

That process has the only password of the system, its count of refused logons and its limit of sessions, so the loop is one thread there
and no service of its own. The chat's orders come over `POST /jobs` like those for jobs. They read and write the store alone, so each is
answered at once and does nothing twice when it is sent twice; what follows from a yes is the thread's to do.

A fault of the store, the model or the loop ends no other work of the process: it is logged, and tried again after a minute or at the
next yes.
"""

from __future__ import annotations

import json
import math
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rosetta.coding_loop import proposal, texts
from rosetta.coding_loop.agreement import CODE_CHARS, Agreement, NotUsable, checksum
from rosetta.coding_loop.described import described
from rosetta.coding_loop.evidence import Evidence, Ran, Unknown
from rosetta.coding_loop.gateway import GatewayModel
from rosetta.coding_loop.language import Language
from rosetta.coding_loop.languages import KNOWN, language
from rosetta.coding_loop.limits import Limits
from rosetta.coding_loop.loop import POLL_S, Loop, Model, place, what_failed
from rosetta.coding_loop.prompt import Prompt
from rosetta.coding_loop.runs import NotReady, RunJobs, RunSession, Trial
from rosetta.coding_loop.store import Damaged, Run, Task, TaskStore, Why, WorkerHeld, Yes
from rosetta.config import Settings
from rosetta.zos_jobs.connection import LINK_ERRORS, JobConnection, NotSent, log
from rosetta.zos_jobs.form import PATHS, check_programs
from rosetta.zos_jobs.results import PART_LINES
from rosetta.zos_jobs.system import JobSystem

# How a part of an answer is shown, and its lines: a sentence of ours ("say"), our text form in a block ("form"), what was read from the
# system ("data"), or a program, under the tag of its language.
type Part = tuple[str, list[str]]
type Answer = dict[str, Any]  # `parts`, and `at` where they hold what was read from the system: when it was read
type Order = Callable[[], Answer]

IDLE_S = 60.0
CLEAN_EVERY_S = 86400.0
CLEAN_S = 60.0
_OWNER_RE = re.compile(r"[0-9a-f]{64}")  # the audit tag of a signed-in user, never a name
_CODE_RE = re.compile(rf"[0-9a-f]{{{CODE_CHARS}}}")
# The self-test's own runs: always one id, no task's, so that the next one finds what a broken one left.
_TRY_ID = "J00T0000"


def _trial(one: Language, program: tuple[str, ...]) -> Trial:
    return Trial(one, program, one.start(program), input=("1", "2"))


def _tries(one: Language) -> Iterator[tuple[str, Trial, Ran]]:
    """What the self-test runs in a language: its name, the run, and how it must end."""
    yield f"a run of a {one.title} program", _trial(one, one.copies), Ran.ENDED
    if one.errs:
        yield f"a fault in a {one.title} program is seen", _trial(one, one.errs), Ran.REFUSED


def _say(text: str) -> Answer:
    return {"parts": [("say", [text])]}


def _read_by(task: Task) -> str:
    """When all that is kept of an ended task had been read from the system."""
    assert task.ended is not None
    return f"{datetime.fromtimestamp(task.ended, UTC):%Y-%m-%dT%H:%M:%SZ}"


def _proposal(agreement: Agreement) -> Answer:
    return {"parts": [("say", [texts.PROPOSED]), ("form", proposal.write(agreement)), ("say", texts.told_proposal(agreement))]}


class Programs:
    """The programs that are written on one test system. Thread-safe; `start` begins the work."""

    def __init__(self, runs: RunJobs, model: Model, path: Path, limits: Limits) -> None:
        self.system = runs.system.name
        self.runs, self._model, self._path, self._limits = runs, model, path, limits
        self._store: TaskStore | None = None
        self._opening = threading.Lock()
        self._agreed = threading.Event()
        self._cleaned = float("-inf")
        self._trying = threading.Lock()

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
            case "program-propose" if asked["language"] in self.runs.languages:
                name, text = asked["language"], str(asked["text"])
                return ordered(lambda store: self._propose(store, owner, name, text))
            case "program-agree" if code is not None:
                return ordered(lambda store: self._agree(store, owner, code))
            case "program-list" | "program-mine" as which:
                return ordered(lambda store: self._list(store, owner, mine=which == "program-mine"))
            case "program-result":
                return ordered(lambda store: self._result(store, owner, code))
            case "program-listing" if (page := int(asked.get("page", 1))) > 0:
                return ordered(lambda store: self._listing(store, owner, code, page))
            case "program-stop":
                return ordered(lambda store: self._stop(store, owner, code))
            case "program-delete" if code is not None:
                return ordered(lambda store: self._delete(store, owner, code))
        raise ValueError("action")

    def _answered(self, act: Callable[[TaskStore], Answer]) -> Answer:
        try:
            return act(self._opened())
        except Damaged:
            return _say(texts.DAMAGED)
        except Exception as exc:  # noqa: BLE001 - its own message could hold a text of the user, which no log may
            log(f"system={self.system} programs: the store failed: error={type(exc).__name__} at {place(exc)}")
            return _say(texts.NO_STORE.format(system=self.system))

    def offers(self, name: str) -> bool:
        """Whether programs in this language may be run: one that the site describes only as its self-test proved it."""
        return self._opened().proven(name, language(name).own)

    def _closed(self, name: str) -> Answer | None:
        return None if self.offers(name) else _say(texts.NOT_TRIED.format(title=language(name).title, system=self.system))

    def _propose(self, store: TaskStore, owner: str, name: str, text: str) -> Answer:
        if closed := self._closed(name):
            return closed
        try:
            request, tests = proposal.read(text)
            agreement = Agreement.propose(self.system, name, request, tests or (), self._limits)
        except NotUsable as fault:
            return _say(texts.NOT_PROPOSED.format(fault=fault))
        store.propose(owner, agreement)
        return _proposal(agreement)

    def _agree(self, store: TaskStore, owner: str, code: str) -> Answer:
        if (waits := store.waits(owner, code)) and (closed := self._closed(waits.agreement.language)):
            return closed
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

    def _list(self, store: TaskStore, owner: str, *, mine: bool) -> Answer:
        if not (listed := store.newest(owner, texts.LISTED, mine=mine)):
            return _say((texts.NONE_OF_YOURS if mine else texts.NONE).format(system=self.system, orders=self._orders())) | {"rows": []}
        parts: list[Part] = [("say", [(texts.YOURS if mine else texts.LIST).format(system=self.system)]), ("form", texts.told_list(listed))]
        if any(one.mine and one.state == "working" for one in listed) and (task := store.find(owner)) is not None:
            parts.append(("say", [texts.told_progress(task, store.before(task.id), store.now())]))
        return {"parts": parts, "rows": texts.rows_of(listed)}

    def _result(self, store: TaskStore, owner: str, code: str | None) -> Answer:
        task = store.find(owner, code)
        if task is None:
            return _say((texts.NOT_FOUND if code else texts.NONE_OF_YOURS).format(
                system=self.system, code=code, days=self._limits.keep_days, orders=self._orders()))
        if task.state == "proposed":
            return _proposal(task.agreement)
        if task.ended is None:
            return _say(texts.told_progress(task, store.before(task.id), store.now()))
        agreed: list[Part] = [("say", [texts.AGREED]), ("form", proposal.write(task.agreement))]
        if task.best is None:
            return {"parts": [("say", [texts.told_end(task)]), *agreed]}
        version, found = task.version(task.best), texts.finding(task)
        parts: list[Part] = [("say", [texts.told_end(task)] + ([] if found else [texts.MEANS]))]
        if found:
            parts += [("say", [texts.FOUND.format(n=version.n)]), ("data", found.split("\n"))]
        spoken = language(task.agreement.language)
        behind = [*filter(None, [spoken.use]), *([texts.LISTING_KEPT.format(code=task.agreement.code, system=self.system)]
                                                 if store.listing(task.id, version.n) else [])]
        parts += [("say", [texts.PROGRAM.format(n=version.n)]), (spoken.tag, version.program.split("\n")),
                  *([("say", behind)] if behind else []), ("say", [texts.RUNS]), ("form", texts.evidence(task, version)), *agreed]
        return {"parts": parts, "at": _read_by(task)}

    def _listing(self, store: TaskStore, owner: str, code: str | None, page: int) -> Answer:
        task = store.find(owner, code)
        if task is None or task.ended is None:
            return self._result(store, owner, code)  # what is to be said of it so far
        lines = store.listing(task.id, task.best) if task.best else None
        if lines is None:
            return _say(texts.NO_LISTING.format(code=task.agreement.code))
        told = texts.told_listing(task, page, math.ceil(len(lines) / PART_LINES))
        shown = lines[(page - 1) * PART_LINES:page * PART_LINES]
        return {"parts": [("say", [told]), ("data", [*shown])], "at": _read_by(task)} if shown else _say(told)

    def _orders(self) -> str:
        return " or ".join(f"`{proposal.order(name, self.system)}`" for name in self.runs.languages)

    def _stop(self, store: TaskStore, owner: str, code: str | None) -> Answer:
        stopped = store.stop(owner, code)
        if stopped is None:
            return _say((texts.NOT_AT_WORK if code else texts.NOT_STOPPED).format(system=self.system, code=code))
        return _say(texts.STOPPED.format(system=self.system, code=stopped))

    def _delete(self, store: TaskStore, owner: str, code: str) -> Answer:
        done = store.delete(owner, code)
        log(f"system={self.system} programs: delete code={code}: {done}")  # the agent's log says by whom
        return _say(texts.told_delete(done, self.system, code, self._limits.keep_days))

    # The operator's side

    def jcl(self) -> list[str]:
        """The job of one run in each language, with an example id and no random number. Nothing is sent."""
        return [line for one in self.runs.languages.values() for line in self.runs.jcl("J00A0000", "0" * 16, _trial(one, one.copies))]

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

    def try_runs(self, within_s: float) -> tuple[list[str], bool]:
        """For each language a line on a run of a program that copies its input, sent and read as those of a task, and on one that has a fault
        where the system may go on behind it, and whether all were good. They show what the self-test of the jobs cannot: the path of the
        runs, what makes a program ready and starts it, to which system the jobs come, and that such a fault is seen. None is sent without a
        second left, or when it could meet something of the one before."""
        until, lines, good, free = time.monotonic() + within_s, [], True, True
        with self._trying:
            for one in sorted(self.runs.languages.values(), key=self._open):  # first those that wait for it
                passed = True
                for what, trial, ends in _tries(one):
                    told, fine = "not tried", False
                    if free and until - time.monotonic() > 1:
                        told, fine, free = self._tried(trial, ends, until)
                    lines.append(f"{what}: {told}")
                    passed = passed and fine
                if passed and one.own:
                    try:
                        self._opened().prove(one.name, one.own)
                    except Exception as exc:  # noqa: BLE001 - as in `check`
                        lines.append(f"what is kept of the self-test of {one.title}: failed: {what_failed(exc)}")
                        passed = False
                good = good and passed
        return lines, good

    def _open(self, one: Language) -> bool:
        """Whether programs are written in it. A store that fails keeps no language from its self-test, and `check` tells of it."""
        try:
            return self._opened().proven(one.name, one.own)
        except Exception:  # noqa: BLE001 - as in `check`
            return False

    def _tried(self, trial: Trial, ends: Ran, until: float) -> tuple[str, bool, bool]:
        """What to tell of the run, whether it was good, and whether another one with its id can follow and may end otherwise."""
        run = Run(_TRY_ID, 1, 0, secrets.token_hex(8).upper(), time.time(), None, None, quiet=False)
        try:
            with self.runs.session(until - time.monotonic()) as at:
                at.clear(replace(run, over=True))
                at.write(run, trial)
                run = replace(run, number=at.submit(run, trial))
                seen = self._seen(at, run, trial, until)
                log(f"system={self.system} programs: self-test run={run.id} job={run.number} ran={seen.ran}")
                good = seen.ran is ends and seen.unknown is None and (ends is Ran.REFUSED or (seen.return_code, seen.output) == (0, trial.input))
                left, _ = at.clear(replace(run, over=seen.ran is not Ran.NOT_KNOWN))
                if good:
                    at.drop(run)
        except NotReady as exc:
            stored = f"its program and input could not be stored under {self.runs.prefix}"
            return f"failed: {stored if exc.why is Why.NOT_WRITTEN else exc.why}", False, False
        except (NotSent, *LINK_ERRORS) as exc:
            return f"failed: {what_failed(exc)}", False, False
        if not good or left:
            free = not left and seen.ran is not Ran.ELSEWHERE and seen.unknown is not Unknown.NO_END
            return f"failed: {texts.told_try(run, seen, self.runs.sysname, left, errs=ends is Ran.REFUSED)}", False, free
        # What was seen of a fault is what the model gets, so an operator can tell whether a site's own language names the right line.
        saw = ": " + " ".join(map(str.strip, seen.said)) if ends is Ran.REFUSED else ""
        return f"ok, on {self.runs.sysname}{saw}", True, True

    def _seen(self, at: RunSession, run: Run, trial: Trial, until: float) -> Evidence:
        while (seen := at.look(run, trial)) is None:
            if time.monotonic() + POLL_S > until:
                return Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_END)
            time.sleep(POLL_S)
        return seen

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
            loop = Loop(work, self.runs, self._model)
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
    paths = {name: held[name] for name in PATHS if name in held}
    check_programs(prefix=held["prefix"], sysname=held["sysname"], languages=held["languages"], results=system.results,
                   tasks_a_day=held["tasks_a_day"], keep_days=held["keep_days"], described=held["described"], paths=paths)
    for name, one in held["described"].items():
        KNOWN[name] = replace(described(name, one), own=checksum(json.dumps(one, sort_keys=True)) if name in held["own"] else "")
    runs = RunJobs(system, connect, held["prefix"], held["sysname"], [KNOWN[name] for name in held["languages"]], paths=paths)
    return Programs(runs, GatewayModel(Settings()), Path(held["path"]), Limits(tasks_a_day=held["tasks_a_day"], keep_days=held["keep_days"]))
