"""What a person is told of the end of a coding task, one fixed sentence for each (ADR-0028; every text proposed 2026-12-24).

A sentence says what was seen. "Passes" always names the agreed tests, never says that a program is right, and a run whose end was
not seen is never told as one that did not take place.
"""

from __future__ import annotations

from collections.abc import Sequence

from rosetta.coding_loop.evidence import Unknown
from rosetta.coding_loop.standing import furthest
from rosetta.coding_loop.store import LOST_S, End, Leftover, Run, Task, Why

NAMES_TOLD = 10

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
}
_UNKNOWN: dict[Unknown | None, str] = {
    Unknown.NO_END: "no end of it was seen",
    Unknown.NOT_REACHED: "there was then no working connection to look for its end",
    Unknown.RECORDS: "what it should have written down at its end is missing or was changed",
    Unknown.NO_OUTPUT: "its output is not visible to this service",
    Unknown.NO_NUMBER: "the system did not confirm it",
    Unknown.LOGON: "the system then took no logon of this service any more",
}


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
        if last is not None and last.evidence is not None and last.evidence.unknown is Unknown.STOPPED:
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
    return (f"Not started: earlier tasks left data sets on {system} that could not be deleted, and their number is at its limit. An "
            f"operator has to delete them, or end the jobs that hold them: {_names([one.name for one in leftovers])}. New tasks "
            "start again once a cleaning found them gone.")


def _named(run: Run) -> str:
    return run.id if run.number is None else f"{run.id}, {run.number},"


def _furthest(task: Task) -> str:
    best = furthest(task)
    if best is None:
        return " No version was tested to a finding."
    version, found = best
    text = f" No version passes all agreed tests. Version {version.n} came furthest."
    if found.finding is None:
        return text + f" It passed {found.passed} of the {len(task.agreement.tests)} agreed tests, and the rest have no result."
    return text + f" What was found of it: {found.finding}"


def _left(task: Task) -> str:
    if not task.left:
        return ""
    return (f" Data sets of this task are still on {task.agreement.system}: {_names(task.left)}. The daily cleaning tries to delete "
            f"them. If they are still there after {LOST_S / 3600:.0f} hours, an operator should look at them and at the job.")


def _names(names: Sequence[str]) -> str:
    more = len(names) - NAMES_TOLD
    return ", ".join(names[:NAMES_TOLD]) + (f" and {more} more" if more > 0 else "")
