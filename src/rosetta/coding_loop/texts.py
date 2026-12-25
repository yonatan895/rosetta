"""What a person is told of a coding task, one fixed sentence for each case (ADR-0028; every text proposed 2026-12-24).

A sentence says what was seen. "Passes" always names the agreed tests, never says that a program is right, and a run whose end was
not seen is never told as one that did not take place. What a program or the system wrote is in none of these texts but `finding`.
"""

from __future__ import annotations

from collections.abc import Sequence

from rosetta.coding_loop.evidence import ANOTHER_CODE, Ran, Unknown, compare
from rosetta.coding_loop.standing import furthest
from rosetta.coding_loop.store import LOST_S, End, Leftover, Run, Task, Version, Why

NAMES_TOLD = 10
_LOST_H = f"{LOST_S / 3600:.0f}"

_WHY: dict[Why, str] = {
    Why.ROUNDS: "Stopped after {versions}, the agreed limit.",
    Why.JOBS: "Stopped after {jobs} jobs, the agreed limit.",
    Why.MODEL_CALLS: "Stopped after {calls} answers of the model, the agreed limit.",
    Why.TIME: "Stopped after {minutes} minutes, the agreed limit.",
    Why.SAME_FINDING: "Stopped: two versions in a row had the same finding.",
    Why.SAME_PROGRAM: "Stopped: the model gave a program again that was tried before.",
    Why.NO_PROGRESS: "Stopped: two more versions came no further than the ones before.",
    Why.NO_PROGRAM: "Stopped: two answers of the model in a row held no usable program.",
    Why.NO_ANSWER: "Stopped: the model did not answer, twice in a row.",
    Why.NO_CONNECTION: "Stopped: there was no working connection to {system}. The next run was not sent.",
    Why.LOGON: "Stopped: {system} takes no logon of this service until an operator acts. The next run was not sent.",
    Why.NOT_WRITTEN: "Stopped: the program or its input could not be stored on {system}. The next run was not sent.",
    Why.NOT_SENT: "Stopped: {system} did not take the job of the next run. It did not run.",
    Why.NOT_STARTED: "Stopped: the job {run} ended on {system}, and there is no sign that the program started. The job's own log may "
                     "say why.",
    Why.OTHER_AGREEMENT: "Stopped: what is stored of this task is not what was agreed to for this system. Start it again.",
    Why.FAULT: "Stopped: an error of this service ended the task. Its log has the place for an operator.",
}
_UNKNOWN: dict[Unknown | None, str] = {
    Unknown.NO_END: "no end of it was seen",
    Unknown.NOT_REACHED: "there was then no working connection to look for its end",
    Unknown.RECORDS: "what it should have written down at its end is missing or was changed",
    Unknown.NO_OUTPUT: "its output is not visible to this service",
    Unknown.NO_NUMBER: "the system did not confirm it",
    Unknown.LOGON: "the system then took no logon of this service any more",
}


MEANS = ("\"Passes\" means that for each agreed test an output with the agreed content was read from the data set or the spool file of that "
         "test's own run. It does not say that the program is right, or that it did nothing else.")


def told_end(task: Task) -> str:
    """The end of a task. For one that is not at its end there is no text here."""
    if task.end is None:
        raise ValueError("the task has not ended")
    agreement = task.agreement
    system, tests = agreement.system, len(agreement.tests)
    best = furthest(task)
    if best is not None and best[1].finding == "":  # whatever ended the task after that
        return (f"Version {best[0].n} passes the {tests} agreed tests on {system}. What it does with other input was not "
                f"tested.{_left(task)}")
    last = task.runs[-1] if task.runs else None
    if task.end is End.NOT_KNOWN:
        assert last is not None
        why = _UNKNOWN[last.evidence.unknown if last.evidence else None]
        sent = "was being sent" if last.number is None else "was sent"
        text = (f"The job {_named(last)} {sent} to {system}, and {why}. It is not known whether the program ran, or how it "
                "ended. It was not sent again. Look for this job before you start the task again.")
    elif task.end is End.BY_USER:
        text = "Stopped, as you asked. No further job is sent."
        if last is not None and last.evidence is not None and last.evidence.unknown is Unknown.STOPPED and not last.over:
            text += f" The job {_named(last)} may still run on {system} until its own time limit."
    else:
        assert task.why is not None
        count = len(task.versions)
        text = _WHY[task.why].format(
            system=system, jobs=task.jobs, calls=task.calls, minutes=agreement.minutes, run=_named(last) if last else "",
            versions=f"{count} version{'' if count == 1 else 's'}")
    return text + _furthest(task) + _left(task)


def told_left_over(leftovers: Sequence[Leftover], system: str) -> str:
    """Why no new task starts, for `Yes.TOO_MANY_LEFT`."""
    tried = [one for one in leftovers if one.tried]
    return (f"Not started: {len({one.task for one in tried})} earlier tasks left data sets on {system} that could not be deleted after "
            f"their jobs had ended, and no more are allowed. An operator has to delete them: {_names(tried)}. A new task can start once a "
            "cleaning has found enough of them gone.")


def told_run_goes_on(runs: Sequence[Run], system: str) -> str:
    """Why no new task of this user starts, for `Yes.RUN_GOES_ON`."""
    jobs = " and ".join(_named(run).rstrip(",") for run in runs)
    return (f"Not started: your earlier task has ended, but on {system} its job may still run and hold its data sets: {jobs}. The task "
            f"keeps its place until they can be deleted, which is tried every minute. If that takes longer than {_LOST_H} hours, an "
            "operator should look at the job.")


def _named(run: Run) -> str:
    return run.id if run.number is None else f"{run.id}, {run.number},"


def _furthest(task: Task) -> str:
    best = furthest(task)
    if best is None:
        return " No version was tested to a finding."
    version, found = best
    text = f" No version passes all agreed tests. Version {version.n} came furthest."
    if found.finding is None:
        text += f" It passed {found.passed} of the {len(task.agreement.tests)} agreed tests, and the rest have no result."
    return text


def finding(task: Task) -> str:
    """What was found of the version that came furthest, empty when it passes or nothing is known. It can quote what the program or the
    system wrote."""
    best = furthest(task)
    return (best[1].finding or "") if best else ""


def evidence(task: Task, version: Version) -> list[str]:
    """One line for each agreed test: the job that ran it, and what was read of it."""
    runs = {run.test: run for run in task.runs if run.version == version.n}
    lines = []
    for place, test in task.agreement.in_order():
        run = runs.get(place)
        if run is None or run.sent is None:
            told = "not run"
        elif (seen := run.evidence) is None or seen.ran in (Ran.NOT_KNOWN, Ran.NOT_SENT, Ran.NOT_STARTED):
            told = "no result"
        elif seen.ran is Ran.ABNORMAL:
            told = f"ended abnormally{f', code {seen.code}' if seen.code else ''}"
        else:
            count = f"{len(seen.output)} line{'' if len(seen.output) == 1 else 's'}"
            told = (f"return code {'other than agreed' if seen.return_code == ANOTHER_CODE else seen.return_code}, {count} in OUT, "
                    f"{'as agreed' if compare(test, seen) is None else 'not as agreed'}")
        lines.append(f"{test.name}{'' if test.shown else ', held back'}: {told}{'' if run is None else f' ({_named(run).rstrip(chr(44))})'}")
    return lines


def _left(task: Task) -> str:
    system, tried = task.agreement.system, [one for one in task.left if one.tried]
    going = [one for one in task.left if not one.tried]
    text = ""
    if tried:
        text += (f" Data sets of this task could not be deleted from {system} after the job had ended: {_names(tried)}. The daily cleaning "
                 f"tries again. If they are still there after {_LOST_H} hours, an operator should look at them.")
    if going:
        text += (f" Data sets of this task are still on {system}: {_names(going)}. The job may still run and hold them. They are "
                 f"deleted as soon as that is possible. If they are still there after {_LOST_H} hours, an operator should look at the job.")
    return text


def _names(left: Sequence[Leftover]) -> str:
    more = len(left) - NAMES_TOLD
    return ", ".join(one.name for one in left[:NAMES_TOLD]) + (f" and {more} more" if more > 0 else "")
