"""The state machine of a coding task (ADR-0028): one prompt a round, one job for each test, and code that compares, counts and
ends. The model is a function from a prompt to a text; it submits nothing, sees no test that is held back and cannot say that it
is done.

Every step reads the task from the store and does the next single thing, so a worker that was killed goes on where the rows
say. Only a run whose row was not marked as sent is ever sent.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from rosetta.coding_loop.evidence import Evidence, Ran, Unknown, compare
from rosetta.coding_loop.prompt import NO_ANSWER, Prompt, for_round
from rosetta.coding_loop.rexx import NoProgram, form_fault, program_of, records, runner_of
from rosetta.coding_loop.runs import LINK_ERRORS, NotReady, RunJobs, RunSession
from rosetta.coding_loop.store import Damaged, End, Run, Task, Version, Why, Work
from rosetta.zos_jobs.session import NotSent, log

# Asked with a prompt and the seconds that the task has left. Any exception is an answer that did not come.
type Model = Callable[[Prompt, float], str]

POLL_S = 2.0
TRIES = 3  # to reach the system before a run is sent
_ENDS: dict[Ran, tuple[End, Why | None]] = {
    Ran.NOT_KNOWN: (End.NOT_KNOWN, None),
    Ran.NOT_SENT: (End.STOPPED, Why.NOT_SENT),
    Ran.NOT_STARTED: (End.STOPPED, Why.NOT_STARTED),
}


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
        """Delete what runs left on the system, once a day. Runs whose end is not known are left alone for a day."""
        try:
            with self._runs.session(within_s) as at:
                return at.clear(*self._work.left())
        except (NotReady, *LINK_ERRORS):
            return False

    # One step

    def _left(self, task: Task) -> float:
        started = task.started if task.started is not None else self._work.now()
        return started + task.agreement.minutes * 60 - self._work.now()

    def _step(self, task: Task) -> None:
        if (run := task.open_run) is not None:
            return self._await(task, run)
        if task.stop:
            return self._work.end(task.id, End.BY_USER)
        if task.started is None:
            return self._work.start(task.id)
        if task.agreement.system != self._runs.system.name:
            return self._work.end(task.id, End.STOPPED, Why.OTHER_AGREEMENT)
        if task.versions and task.versions[-1].finding is None:
            return self._judge(task, task.versions[-1])
        if (over := _over(task)) is not None:
            return self._work.end(task.id, *over)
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

    def _judge(self, task: Task, version: Version) -> None:
        """The next test of a version, or its finding. The score counts the tests passed first, then how far the next one came."""
        if (fault := form_fault(version.program.split("\n"))) is not None:
            return self._work.judge(task.id, version.n, fault, 0)
        passed = 0
        for place, test in task.agreement.in_order():
            run = next((run for run in task.runs if (run.version, run.test) == (version.n, place)), None)
            if run is None or run.evidence is None:
                return self._run(task, version, place, run)
            if run.evidence.ran in _ENDS:
                return self._work.end(task.id, *_ENDS[run.evidence.ran])
            if (wrong := compare(test, run.evidence)) is not None:
                return self._work.judge(task.id, version.n, wrong.text, 1 + 3 * passed + wrong.reached)
            passed += 1
        return self._work.judge(task.id, version.n, "", 1 + 3 * passed)

    # A run

    def _run(self, task: Task, version: Version, place: int, run: Run | None) -> None:
        if task.jobs >= task.agreement.jobs:
            return self._work.end(task.id, End.STOPPED, Why.JOBS)
        if self._left(task) <= 0:
            return self._work.end(task.id, End.STOPPED, Why.TIME)
        if run is None:
            return self._work.add_run(task.id, version.n, place)
        test = task.agreement.tests[place]
        program = version.program.split("\n")
        try:
            with self._runs.session(self._left(task)) as at:
                # Nothing of an earlier run may be there for this program to read, above all no input that is held back.
                if not at.clear(*self._work.left()):
                    raise NotReady(Why.NOT_CLEARED)
                at.write(run, program, test.input)
                if not self._work.send(task.id, run.id):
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
        """Look for the end of a run that was sent, until the task's time is over or the user says stop."""
        program = task.version(run.version).program.split("\n")
        test = task.agreement.tests[run.test]
        evidence: Evidence | None = None
        unknown = Unknown.NO_END
        while evidence is None:
            if self._work.stopped(task.id):
                unknown = Unknown.STOPPED
                break
            left = self._left(task)
            if left <= 0:
                break
            try:
                with self._runs.session(left) as at:
                    evidence = self._look(task, at, run, program, test.input)
            except NotReady:
                unknown = Unknown.LOGON
                break
            except LINK_ERRORS as exc:
                log(f"coding task={task.id} run={run.id} not read yet: error={type(exc).__name__}")
                self._sleep(POLL_S)
        found = evidence or Evidence(Ran.NOT_KNOWN, unknown=unknown)
        self._work.evidence(run.id, found)
        log(f"coding task={task.id} run={run.id} job={run.number} ran={found.ran} unknown={found.unknown}")
        self._tidy(run, found)

    def _look(self, task: Task, at: RunSession, run: Run, program: list[str], test_input: tuple[str, ...]) -> Evidence | None:
        """Look again and again in one session."""
        while not self._work.stopped(task.id) and self._left(task) > 0:
            if (evidence := at.look(run, program, test_input)) is not None:
                return evidence
            self._sleep(POLL_S)
        return None

    def _tidy(self, run: Run, found: Evidence) -> None:
        """Best effort, so that nothing stands on the system longer than needed: the next run and the daily cleaning do it again."""
        try:
            with self._runs.session(60.0) as at:
                at.clear(*self._work.left())
                if found.ran is not Ran.NOT_KNOWN:
                    at.drop_output(run)
        except (NotReady, *LINK_ERRORS) as exc:
            log(f"coding run={run.id} not cleaned: error={type(exc).__name__}")


def _over(task: Task) -> tuple[End, Why | None] | None:
    """Whether another round would help, from what the last ones found."""
    versions = task.versions
    if versions and versions[-1].finding == "":
        return End.PASSES, None
    if task.faults >= 2:
        return End.STOPPED, Why.NO_ANSWER if task.fault == NO_ANSWER else Why.NO_PROGRAM
    if task.calls >= task.agreement.model_calls:
        return End.STOPPED, Why.MODEL_CALLS
    if len(versions) >= task.agreement.rounds:
        return End.STOPPED, Why.ROUNDS
    if len(versions) > 1 and versions[-1].finding == versions[-2].finding:
        return End.STOPPED, Why.SAME_FINDING
    scores = [version.score or 0 for version in versions]
    if len(scores) > 2 and max(scores[-2:]) <= max(scores[:-2]):
        return End.STOPPED, Why.NO_PROGRESS
    return None
