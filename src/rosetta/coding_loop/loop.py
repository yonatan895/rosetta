"""The state machine of a coding task (ADR-0028): one prompt a round, one job for each test, and code that compares, counts and
ends. The model is a function from a prompt to a text; it submits nothing, sees no test that is held back and cannot say that it
is done.

Every step reads the task from the store and does the next single thing, so a worker that was killed goes on where the rows
say. Only a run whose row was not marked as sent is ever sent.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from rosetta.coding_loop.evidence import Evidence, Ran, Unknown
from rosetta.coding_loop.prompt import NO_ANSWER, Prompt, for_round
from rosetta.coding_loop.rexx import NoProgram, form_fault, program_of, records, runner_of
from rosetta.coding_loop.runs import NotReady, RunJobs, RunSession
from rosetta.coding_loop.standing import standing
from rosetta.coding_loop.store import LOST_S, Damaged, End, Run, Task, Version, Why, Work
from rosetta.zos_jobs.connection import LINK_ERRORS, NotSent, log

# Asked with a prompt and the seconds that the task has left. Any exception is an answer that did not come.
type Model = Callable[[Prompt, float], str]

POLL_S = 2.0
TRIES = 3  # to reach the system before a run is sent, and to look for its end once the time is over
_LOOK_S = 60.0  # what a look or a cleaning may take when the task has no time left
_NOT_RUN: dict[Ran, Why] = {Ran.NOT_SENT: Why.NOT_SENT, Ran.NOT_STARTED: Why.NOT_STARTED}


class Loop:
    """Works on the tasks of one store, one after another. `sqlite3.Error` comes through: what is not stored is not done, and
    the next call goes on from what is."""

    def __init__(self, work: Work, runs: RunJobs, model: Model, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self._work = work
        self._runs = runs
        self._model = model
        self._sleep = sleep
        self._tries = 0

    def work_once(self) -> bool:
        """Bring the oldest task at work to its end. False when there is none."""
        task_id = self._work.next()
        if task_id is None:
            return False
        self._tries = 0
        while True:
            try:
                task = self._work.task(task_id)
            except Damaged:
                self._work.abandon(task_id)
                log(f"coding task={task_id} its stored agreement is not the one that was agreed to")
                return True
            if task.state == "ended":
                log(f"coding task={task.id} end={task.end} why={task.why} versions={len(task.versions)} jobs={task.jobs} "
                    f"calls={task.calls}")
                return True
            self._step(task)

    def clean(self, *, within_s: float) -> bool:
        """Delete what runs left on the system, once a day: whether nothing is left. Runs whose end is not known are left alone for a
        day. After it, what is still there is logged for an operator."""
        try:
            with self._runs.session(within_s) as at:
                whole = self._clear(at)
        except (NotReady, *LINK_ERRORS):
            return False
        left = self._work.leftovers()
        for one in left:
            if self._work.now() - one.since >= LOST_S:
                log(f"coding run={one.run} job={one.number} still there after a day: {one.name}: an operator should look at it")
        return whole and not left

    def _clear(self, at: RunSession) -> bool:
        """Delete what no run needs any more, and store what is still there. Whether the whole list was seen."""
        left, whole = at.clear(*self._work.left())
        for one in self._work.leave(left, whole=whole):
            log(f"coding run={one.run} job={one.number} left on the system: {one.name}")
        return whole

    # One step

    def _left(self, task: Task) -> float:
        started = task.started if task.started is not None else self._work.now()
        return started + task.agreement.minutes * 60 - self._work.now()

    def _step(self, task: Task) -> None:
        if (run := task.open_run) is not None:
            return self._await(task, run)
        # What the stored runs tell comes before a stop, a limit or another reason to end.
        last = task.versions[-1] if task.versions else None
        found = standing(task.agreement, last, task.runs) if last else None
        if last and found and last.finding is None and found.finding is not None:
            return self._work.judge(task.id, last.n, found.finding, found.score)
        if last and last.finding == "":
            return self._work.end(task.id, End.PASSES)
        evidence = found.run.evidence if found and found.run else None
        if evidence and evidence.ran is Ran.NOT_KNOWN and evidence.unknown is not Unknown.STOPPED:
            return self._work.end(task.id, End.NOT_KNOWN)
        if task.stop:
            return self._work.end(task.id, End.BY_USER)
        if evidence:
            return self._work.end(task.id, End.STOPPED, _NOT_RUN[evidence.ran])
        if task.started is None:
            return self._work.start(task.id)
        if task.agreement.system != self._runs.system.name:
            return self._work.end(task.id, End.STOPPED, Why.OTHER_AGREEMENT)
        if last and found and found.place is not None:
            if (fault := form_fault(last.program.split("\n"))) is not None:
                return self._work.judge(task.id, last.n, fault, 0)
            return self._run(task, last, found.place, found.run)
        if (over := _over(task)) is not None:
            return self._work.end(task.id, End.STOPPED, over)
        if self._left(task) <= 0:
            return self._work.end(task.id, End.STOPPED, Why.TIME)
        return self._write(task)

    def _write(self, task: Task) -> None:
        """Ask the model for the next version."""
        call = self._work.begin_call(task.id)
        try:
            answer = self._model(for_round(task), self._left(task))
        except Exception as exc:  # noqa: BLE001 - whatever the function fails with, no answer came
            log(f"coding task={task.id} call={call} error={type(exc).__name__}")
            return self._work.call_failed(task.id, call, NO_ANSWER)
        try:
            program = records(program_of(answer))
        except NoProgram as fault:
            return self._work.call_failed(task.id, call, str(fault))
        text = "\n".join(program)
        if any(version.program == text for version in task.versions):
            return self._work.end(task.id, End.STOPPED, Why.SAME_PROGRAM)
        return self._work.add_version(task.id, call, text, runner_of(program))

    # A run

    def _run(self, task: Task, version: Version, place: int, run: Run | None) -> None:
        if task.jobs >= task.agreement.jobs:
            return self._work.end(task.id, End.STOPPED, Why.JOBS)
        if self._left(task) <= 0:
            return self._work.end(task.id, End.STOPPED, Why.TIME)
        if run is None:
            return self._work.add_run(task.id, version.n, place, held=not task.agreement.tests[place].shown)
        test = task.agreement.tests[place]
        program = version.program.split("\n")
        try:
            with self._runs.session(self._left(task)) as at:
                # What an earlier run left stops no other. But this program could read an input that is held back and write it, so
                # while one may be there, the model is told nothing that the program wrote.
                quiet = not self._clear(at) or self._work.held_input_left()
                at.write(run, program, test.input)
                if not self._work.send(task.id, run.id, quiet=quiet):
                    return None  # the user's stop was first
                try:
                    number = at.submit(run, version.runner, test.argument)
                except NotSent:
                    return self._work.evidence(run.id, Evidence(Ran.NOT_SENT))
                if number is not None:
                    self._work.number(run.id, number)
        except (NotReady, *LINK_ERRORS) as exc:
            # After `send` the next step finds an open run, looks for it and never comes back here.
            why = exc.why if isinstance(exc, NotReady) else Why.NO_CONNECTION
            log(f"coding task={task.id} run={run.id} not ready: {why} error={type(exc).__name__}")
            self._tries += 1
            final = (isinstance(exc, NotReady) and exc.final) or self._tries >= TRIES
            if final and self._work.task(task.id).open_run is None:
                return self._work.end(task.id, End.STOPPED, why)
            self._sleep(POLL_S)
            return None
        self._tries = 0
        return None

    def _await(self, task: Task, run: Run) -> None:
        """Look for the end of a run that was sent, until the task's time is over or the user says stop. The last look is always after
        that, also when the worker comes back much later: what the job left may be there."""
        program = task.version(run.version).program.split("\n")
        test = task.agreement.tests[run.test]
        evidence: Evidence | None = None
        tries = 0
        while evidence is None:
            over = self._over(task)
            try:
                with self._runs.session(max(self._left(task), _LOOK_S)) as at:
                    evidence = self._look(task, at, run, program, test.input)
            except NotReady:
                evidence = Evidence(Ran.NOT_KNOWN, unknown=Unknown.LOGON)
            except LINK_ERRORS as exc:
                log(f"coding task={task.id} run={run.id} not read yet: error={type(exc).__name__}")
                tries += over is not None
                if tries >= TRIES:
                    evidence = Evidence(Ran.NOT_KNOWN, unknown=Unknown.NOT_REACHED)
                else:
                    self._sleep(POLL_S)
        self._work.evidence(run.id, evidence)
        log(f"coding task={task.id} run={run.id} job={run.number} ran={evidence.ran} unknown={evidence.unknown}")
        self._tidy(run, evidence)

    def _over(self, task: Task) -> Unknown | None:
        """Why a run is not waited for any longer."""
        if self._work.stopped(task.id):
            return Unknown.STOPPED
        return Unknown.NO_END if self._left(task) <= 0 else None

    def _look(self, task: Task, at: RunSession, run: Run, program: list[str], test_input: tuple[str, ...]) -> Evidence:
        """Look again and again in one session."""
        while True:
            over = self._over(task)  # before the look, so that one look follows it
            if (evidence := at.look(run, program, test_input)) is not None:
                return evidence
            if over is not None:
                return Evidence(Ran.NOT_KNOWN, unknown=over)
            self._sleep(POLL_S)

    def _tidy(self, run: Run, found: Evidence) -> None:
        """Best effort, so that nothing stands on the system longer than needed: the next run and the daily cleaning do it again."""
        try:
            with self._runs.session(_LOOK_S) as at:
                self._clear(at)
                if found.ran is not Ran.NOT_KNOWN:
                    at.drop(run)
        except (NotReady, *LINK_ERRORS) as exc:
            log(f"coding run={run.id} not cleaned: error={type(exc).__name__}")


def _over(task: Task) -> Why | None:
    """Whether another round would help, from what the last ones found."""
    versions = task.versions
    if task.faults >= 2:
        return Why.NO_ANSWER if task.fault == NO_ANSWER else Why.NO_PROGRAM
    if task.calls >= task.agreement.model_calls:
        return Why.MODEL_CALLS
    if len(versions) >= task.agreement.rounds:
        return Why.ROUNDS
    if len(versions) > 1 and versions[-1].finding == versions[-2].finding:
        return Why.SAME_FINDING
    scores = [version.score or 0 for version in versions]
    if len(scores) > 2 and max(scores[-2:]) <= max(scores[:-2]):
        return Why.NO_PROGRESS
    return None
