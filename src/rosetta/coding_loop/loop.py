"""The state machine of a coding task (ADR-0028): one prompt a round, one job for each test, and code that compares, counts and
ends. The model is a function from a prompt to a text; it submits nothing, sees no test that is held back and cannot say that it
is done.

Every step reads the task from the store and does the next single thing, so a worker that was killed goes on where the rows
say. Only a run whose row was not marked as sent is ever sent.
"""

from __future__ import annotations

import sqlite3
import time
import traceback
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from rosetta.coding_loop.answer import CUTS, Cut, NoProgram, block_of, cut_twice, records
from rosetta.coding_loop.evidence import Evidence, Ran, Unknown
from rosetta.coding_loop.languages import language
from rosetta.coding_loop.prompt import NO_ANSWER, Prompt, for_round
from rosetta.coding_loop.runs import NotReady, NotShown, RunJobs, RunSession, Trial
from rosetta.coding_loop.standing import standing
from rosetta.coding_loop.store import LOST_S, Damaged, End, Run, Task, Version, Why, Work
from rosetta.zos_jobs.connection import LINK_ERRORS, NotSent, log

# Asked with a prompt and the seconds that the task has left. `Cut` is an answer that the server cut, any other exception one that did not come.
type Model = Callable[[Prompt, float], str]

POLL_S = 2.0
_PAUSE_MAX_S = 60.0
TRIES = 3  # to reach the system before a run is sent, and to look for its end once the time is over
_LOOK_S = 60.0  # what a look or a cleaning may take when the task has no time left
_CUT = "(The rest is longer than the 2 MB that this service reads.)"  # proposed 2026-12-26
_NOT_RUN: dict[Ran, Why] = {Ran.NOT_SENT: Why.NOT_SENT, Ran.ELSEWHERE: Why.ELSEWHERE, Ran.NOT_STARTED: Why.NOT_STARTED}


class Loop:
    """Works on the tasks of one store, one after another. `sqlite3.Error` comes through: what is not stored is not done, and
    the next call goes on from what is. Any other error that nothing here expects ends the one task that it came from."""

    def __init__(self, work: Work, runs: RunJobs, model: Model, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self._work = work
        self._runs = runs
        self._model = model
        self._sleep = sleep
        self._failed = 0  # attempts in a row that did not reach the system
        self._thought = ""  # by the model for the next version, until an answer was cut: not stored, so after a restart it begins anew

    def work_once(self) -> bool:
        """Look after the runs of ended tasks, then bring the oldest task at work to its end. False when there is none. To be called
        about once a minute then, so that what a stopped run holds is freed soon."""
        self._look_after(all_of_them=False, within_s=_LOOK_S)
        task_id = self._work.next()
        if task_id is None:
            return False
        self._failed, self._thought = 0, ""
        try:
            while True:
                task = self._work.task(task_id)
                if task.state == "ended":
                    log(f"coding task={task.id} end={task.end} why={task.why} versions={len(task.versions)} jobs={task.jobs} "
                        f"calls={task.calls}")
                    return True
                self._step(task)
        except sqlite3.Error:
            raise
        except Damaged:
            self._work.abandon(task_id, Why.OTHER_AGREEMENT)
            log(f"coding task={task_id} its stored agreement is not the one that was agreed to")
        except Exception as exc:  # noqa: BLE001 - else it came again at each call, and no other task had its turn
            self._work.abandon(task_id, Why.FAULT)
            log(f"coding task={task_id} ended by an unexpected error={type(exc).__name__} at {place(exc)}")
        return True

    def clean(self, *, within_s: float) -> bool:
        """Try again to delete whatever runs of ended tasks left on the system, once a day: whether nothing is left. What is still there
        after a day is logged for an operator."""
        done = self._look_after(all_of_them=True, within_s=within_s)
        left = self._work.leftovers()
        for one in left:
            if self._work.now() - one.since >= LOST_S:
                log(f"coding run={one.run} job={one.number} still there after a day: {one.name}: an operator should look at it")
        return done and not left

    def _look_after(self, *, all_of_them: bool, within_s: float) -> bool:
        """Clean up what runs of ended tasks left. No task at work is touched, and whatever fails here ends none. Whether each of these
        runs could be looked at. Each has a session of its own: after a refusal a session sends nothing of that kind any more (ADR-0012),
        and the next run can be another user's."""
        runs = self._work.to_look_after(all_of_them=all_of_them)
        until, failed = time.monotonic() + within_s, 0
        try:
            for run in runs:
                with self._runs.session(until - time.monotonic()) as at:
                    self._work.looked(run.id)
                    try:
                        self._clean(at, run)
                    except (sqlite3.Error, NotReady):
                        raise
                    except Exception as exc:  # noqa: BLE001 - it can be this run's alone, so the others have their turn
                        log(f"coding run={run.id} not cleaned: error={type(exc).__name__}")
                        failed += 1
                        if failed >= TRIES:
                            break
        except (NotReady, *LINK_ERRORS) as exc:
            log(f"coding runs not cleaned: error={type(exc).__name__}")
            return False
        return not failed

    def _clean(self, at: RunSession, run: Run) -> None:
        """Delete what a run left, and store what is still there: as something that could not be deleted when the run's job is known to
        have ended, else as something that the job may still hold."""
        if not run.over and at.ended(run):
            self._work.over(run.id)
            run = replace(run, over=True)
        names, whole = at.clear(run)
        # The output of a job that the user is told to look for, or whose log can say why, stays. Any other goes before the store says that
        # nothing is there any more: nobody comes back for it then.
        if run.over and run.evidence and (run.evidence.ran not in (Ran.NOT_KNOWN, Ran.NOT_STARTED) or run.evidence.unknown is Unknown.STOPPED):
            at.drop(run)
        for one in self._work.leave(run.id, names, whole=whole, tried=run.over):
            log(f"coding run={one.run} job={one.number} left on the system: {one.name}")

    # One step

    def _left(self, task: Task) -> float:
        started = task.started if task.started is not None else self._work.now()
        return started + task.agreement.minutes * 60 - self._work.now()

    def _speaks(self, task: Task) -> bool:
        """Whether this system has the language of the task, and one of the site's own as its self-test has passed with it."""
        spoken = self._runs.languages.get(task.agreement.language)
        return spoken is not None and self._work.proven(spoken.name, spoken.own)

    def _step(self, task: Task) -> None:
        if (run := task.open_run) is not None:
            if not self._speaks(task):  # what its job leaves can be read in its language only
                return self._work.abandon(task.id, Why.OTHER_AGREEMENT)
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
        if task.agreement.system != self._runs.system.name or not self._speaks(task):
            return self._work.end(task.id, End.STOPPED, Why.OTHER_AGREEMENT)
        if last and found and found.place is not None:
            if (fault := language(task.agreement.language).fault(last.program.split("\n"))) is not None:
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
            answer = self._model(for_round(task, self._thought), self._left(task))
        except Cut as cut:
            log(f"coding task={task.id} call={call} cut={cut.how}")
            self._thought = cut.thought
            return self._work.call_failed(task.id, call, str(cut))
        except Exception as exc:  # noqa: BLE001 - whatever the function fails with, no answer came
            log(f"coding task={task.id} call={call} error={what_failed(exc)}")
            return self._work.call_failed(task.id, call, NO_ANSWER)
        spoken = language(task.agreement.language)
        try:
            program = records("\n".join(spoken.repair(block_of(answer).split("\n"))))
        except NoProgram as fault:
            return self._work.call_failed(task.id, call, str(fault))
        text = "\n".join(program)
        if any(version.program == text for version in task.versions):
            return self._work.end(task.id, End.STOPPED, Why.SAME_PROGRAM)
        self._thought = ""
        return self._work.add_version(task.id, call, text, spoken.start(program))

    # A run

    def _run(self, task: Task, version: Version, place: int, run: Run | None) -> None:
        if task.jobs >= task.agreement.jobs:
            return self._work.end(task.id, End.STOPPED, Why.JOBS)
        if self._left(task) <= 0:
            return self._work.end(task.id, End.STOPPED, Why.TIME)
        test = task.agreement.tests[place]
        if run is None:
            return self._work.add_run(task.id, version.n, place, held=None if test.shown else test.content)
        trial = _trial(task, version, place)
        try:
            with self._runs.session(self._left(task)) as at:
                if (fault := at.fault(trial)) is not None:
                    return self._work.judge(task.id, version.n, fault, 0)
                # Only what this task's own runs left is touched here: what others left costs it no time and cannot fail it. This program
                # could read an input that is held back in this task and write it, so while one may be there, the model is told
                # nothing that the program wrote.
                for left in self._work.own_runs_left(task.id):
                    if left.id != run.id:
                        self._clean(at, left)
                at.clear(run)  # what an attempt before this one wrote; nothing is stored of it, because it is written again now
                quiet = self._work.held_input_left(task, run.id)
                at.write(run, trial)
                if not self._work.send(task.id, run.id, quiet=quiet):
                    return None  # the user's stop was first
                try:
                    number = at.submit(run, trial)
                except NotSent:
                    return self._work.evidence(run.id, Evidence(Ran.NOT_SENT))
                if number is not None:
                    self._work.number(run.id, number)
        except (NotReady, *LINK_ERRORS) as exc:
            # After `send` the next step finds an open run, looks for it and never comes back here.
            why = exc.why if isinstance(exc, NotReady) else Why.NO_CONNECTION
            log(f"coding task={task.id} run={run.id} not ready: {why} error={type(exc).__name__}")
            self._failed += 1
            final = (isinstance(exc, NotReady) and exc.final) or self._failed >= TRIES
            if final and self._work.task(task.id).open_run is None:
                return self._work.end(task.id, End.STOPPED, why)
            self._pause()
            return None
        self._failed = 0
        return None

    def _pause(self) -> None:
        """Longer after each failure in a row, so that a short outage ends no task."""
        self._sleep(min(POLL_S * 4 ** self._failed, _PAUSE_MAX_S))

    def _await(self, task: Task, run: Run) -> None:
        """Look for the end of a run that was sent, until the task's time is over or the user says stop. The last look is always after
        that, also when the worker comes back much later: what the job left may be there."""
        trial = _trial(task, task.version(run.version), run.test)
        evidence: Evidence | None = None
        tries = hidden = 0
        while evidence is None:
            over = self._over(task)
            try:
                with self._runs.session(max(self._left(task), _LOOK_S)) as at:
                    if run.number is None and (number := at.find(run)) is not None:
                        self._work.number(run.id, number)
                        run = replace(run, number=number)
                    evidence = self._look(task, at, run, trial)
            except NotReady:
                evidence = Evidence(Ran.NOT_KNOWN, unknown=Unknown.LOGON)
            except LINK_ERRORS as exc:
                log(f"coding task={task.id} run={run.id} not read yet: error={type(exc).__name__}")
                self._failed += 1
                tries += over is not None
                hidden = hidden + 1 if isinstance(exc, NotShown) else 0  # in a row: no later look will see it either
                if TRIES in (tries, hidden):
                    evidence = Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_OUTPUT if hidden else Unknown.NOT_REACHED)
                else:
                    self._pause()
        self._work.evidence(run.id, evidence)
        log(f"coding task={task.id} run={run.id} job={run.number} ran={evidence.ran} unknown={evidence.unknown}"
            + (f" system={evidence.system}" if evidence.system else ""))
        self._tidy(task, replace(run, evidence=evidence, over=evidence.ran is not Ran.NOT_KNOWN))

    def _over(self, task: Task) -> Unknown | None:
        """Why a run is not waited for any longer."""
        if self._work.stopped(task.id):
            return Unknown.STOPPED
        return Unknown.NO_END if self._left(task) <= 0 else None

    def _look(self, task: Task, at: RunSession, run: Run, trial: Trial) -> Evidence:
        """Look again and again in one session."""
        while True:
            over = self._over(task)  # before the look, so that one look follows it
            evidence = at.look(run, trial)
            self._failed = 0
            if evidence is not None:
                return evidence
            if over is not None:
                return Evidence(Ran.NOT_KNOWN, unknown=over)
            self._sleep(POLL_S)

    def _tidy(self, task: Task, run: Run) -> None:
        """Best effort, so that nothing stands on the system longer than needed: it is tried again before the task's next run, and
        after its end."""
        try:
            with self._runs.session(_LOOK_S) as at:
                self._keep(at, task, run)
                self._clean(at, run)
        except (NotReady, *LINK_ERRORS) as exc:
            log(f"coding run={run.id} not cleaned: error={type(exc).__name__}")

    def _keep(self, at: RunSession, task: Task, run: Run) -> None:
        """Keep the listing of the version for its users. Nothing depends on it, so one that cannot be read is only logged."""
        kind = language(task.agreement.language).listing
        if not (kind and run.over) or self._work.kept(task.id, run.version):
            return
        try:
            lines, whole = at.all_of(run, kind) if kind in at.kinds(run) else ([], True)
        except LINK_ERRORS as exc:
            log(f"coding run={run.id} its listing was not read: error={type(exc).__name__}")
            return
        if lines:
            self._work.keep(task.id, run.version, lines if whole else [*lines, _CUT])


def _trial(task: Task, version: Version, place: int) -> Trial:
    test = task.agreement.tests[place]
    return Trial(language(task.agreement.language), tuple(version.program.split("\n")), version.start, test.input, test.argument)


def what_failed(exc: BaseException) -> str:
    """The error of a model call for the log: its type, and the status that a gateway answered with. Its message could quote the prompt."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return type(exc).__name__ + (f" status={status}" if isinstance(status, int) else "")


def place(exc: BaseException) -> str:
    """Where an error was raised, for the log: a message could hold a text of the task."""
    at = traceback.extract_tb(exc.__traceback__)[-1]
    return f"{Path(at.filename).name}:{at.lineno}"


def _over(task: Task) -> Why | None:
    """Whether another round would help, from what the last ones found."""
    versions = task.versions
    # An answer that was cut says nothing of what the model can write, so it counts by itself.
    others = [fault for fault in task.faults if fault not in CUTS.values()]
    if cut_twice(task.faults) or len(others) >= 2:
        return Why.NO_ANSWER if others[1:] and others[-1] == NO_ANSWER else Why.NO_PROGRAM
    if task.calls >= task.agreement.model_calls:
        return Why.MODEL_CALLS
    if len(versions) >= task.agreement.rounds:
        return Why.ROUNDS
    # Compared is what was found, not what was told of it.
    if len(versions) > 1 and len({standing(task.agreement, version, task.runs).outcome for version in versions[-2:]}) == 1:
        return Why.SAME_FINDING
    scores = [version.score or 0 for version in versions]
    if len(scores) > 2 and max(scores[-2:]) <= max(scores[:-2]):
        return Why.NO_PROGRESS
    return None
