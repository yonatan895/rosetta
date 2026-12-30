"""What a person is told of a coding task, one fixed sentence for each case (ADR-0028; every text proposed 2026-12-24).

A sentence says what was seen. "Passes" always names the agreed tests, never says that a program is right, and a run whose end was
not seen is never told as one that did not take place. What a program or the system wrote is in none of these texts but `finding`.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from rosetta.coding_loop.agreement import Agreement
from rosetta.coding_loop.answer import cut_twice
from rosetta.coding_loop.evidence import ANOTHER_CODE, Evidence, Ran, Unknown, compare, unread
from rosetta.coding_loop.languages import language
from rosetta.coding_loop.limits import Limits
from rosetta.coding_loop.standing import furthest
from rosetta.coding_loop.store import (
    LOST_S,
    Delete,
    End,
    Leftover,
    Listed,
    Run,
    Task,
    Version,
    Why,
    Yes,
)

NAMES_TOLD = 10
LISTED = 10  # programs of one list
_REQUEST_CHARS = 60  # of a request, in the list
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
    Why.ELSEWHERE: "Stopped: the job {run} came to the system {other} and not to {system}, the one that you agreed to, so it did not "
                   "start the program. Ask the operators of this service to send its jobs to {system} only.",
    Why.NOT_STARTED: "Stopped: the job {run} ended, and there is no sign that the program started. The job's own log may say why.",
    Why.OTHER_AGREEMENT: "Stopped: this service no longer runs what was agreed to. It is for another system, its language is not set for this "
                         "one any more or was described anew, or what is stored of it was changed. Propose it again.",
    Why.FAULT: "Stopped: an error of this service ended the task. Its log has the place for an operator.",
}
# In the place of `Why.NO_PROGRAM`, by why the server cut the last of the answers.
_CUT = {
    "length": "Stopped: two answers of the model were cut before the program was whole, the last one at its length limit, which counts what the model thinks "
              "too. The operators of this service can give it more room with `LLM_THINKING_RESERVE_TOKENS_COMPLEX`. An order for a smaller program needs less.",
    "repetition": "Stopped: two answers of the model were cut before the program was whole, the last one because it repeated the same characters.",
}
_LACKS = "Stopped: the job {run} ended before the program started. {lacks}."
_UNKNOWN: dict[Unknown | None, str] = {
    Unknown.NO_END: "no end of it was seen",
    Unknown.NOT_REACHED: "there was then no working connection to look for its end",
    Unknown.RECORDS: "what it should have written down at its end is missing or was changed",
    Unknown.NO_OUTPUT: "its output is not visible to this service",
    Unknown.NO_CODES: "its log shows no return code of a step",
    Unknown.TOO_LONG: "its log or output is longer than the 2 MB that this service reads",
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
        text = "Stopped on request. No further job is sent."
        if last is not None and last.evidence is not None and last.evidence.unknown is Unknown.STOPPED and not last.over:
            text += f" The job {_named(last)} may still run on {system} until its own time limit."
    else:
        assert task.why is not None
        count = len(task.versions)
        lacks = "".join(last.evidence.said) if task.why is Why.NOT_STARTED and last and last.evidence else ""
        cut = cut_twice(task.faults) if task.why is Why.NO_PROGRAM else ""
        text = (_LACKS if lacks else _CUT[cut] if cut else _WHY[task.why]).format(
            system=system, jobs=task.jobs, calls=task.calls, minutes=agreement.minutes, run=_named(last) if last else "",
            other=last.evidence.system if last and last.evidence else "",
            versions=f"{count} version{'' if count == 1 else 's'}", lacks=lacks)
    return text + _furthest(task) + _left(task)


def told_proposal(agreement: Agreement) -> list[str]:
    """What stands under a proposal that is shown."""
    system = agreement.system
    return [
        (f"If you agree, a model writes the program and corrects it from what is found: at most {agreement.rounds} versions, {agreement.jobs} "
         f"jobs and {agreement.model_calls} answers of the model, within {agreement.minutes} minutes. The model that writes the program reads "
         "all of the request, as it stands above, and the tests that are not held back. Of a test that is held back it learns only that the "
         "program failed there, and whether it ended abnormally."),
        (f"Each run is a job that first looks which system it is on, and it starts the program on {system} only. There the program can do "
         "whatever the user of these jobs may do, by mistake too."),
        (f"Only you see this proposal. If you agree, everybody who may have programs written on {system} sees the program, with its request, "
         "its tests and its results, and may stop or delete it. A test that is held back is shown to nobody before the end."),
        f"To agree, write: `agree {agreement.code} on {system}`",
        "To change something, send the text above again with your changes. It gets another code.",
    ]


NOT_PROPOSED = "Not proposed: {fault}."
PROPOSED = "Proposed, and nothing runs yet. This is what you would agree to:"
_ORDER = " on {system}, the newest first, with the time of the proposal in UTC:"
YOURS = "Your programs" + _ORDER
LIST = "The programs of everybody" + _ORDER
FOUND = "What was found of version {n}:"
PROGRAM = "Version {n} of the program:"
RUNS = "What was read of its runs:"
LISTING_KEPT = "Its listing is kept too. To read it, write: `listing of program {code} on {system}`."  # proposed 2026-12-26, as the next one
NO_LISTING = "No listing of program {code} is kept."
AGREED = "What was agreed:"
_PROPOSE = " To propose one, write {orders} and under it what the program is to do."
NONE = "There is no program on {system}." + _PROPOSE
NONE_OF_YOURS = "You have no program on {system}. `programs on {system}` lists those of everybody." + _PROPOSE
NOT_FOUND = ("There is no program with the code {code} on {system}. A program is kept for {days} days, and only its owner sees one that is "
             "not agreed to.")
DAMAGED = "What is stored of this program is not what was proposed, so it is not shown. Propose it again."
NOT_STOPPED = ("None of your programs is at work on {system}, so there was nothing to stop. To stop one of another user, name its code: "
               "`programs on {system}` lists them.")
_SHOWS_END = " `result of program {code} on {system}` shows how it ended."
NOT_AT_WORK = "No program with the code {code} is at work on {system}, so there was nothing to stop. If one is still kept," + _SHOWS_END
STOPPED = ("The work on program {code} stops. No further job is sent for it. One that is on {system} already goes on until its own end, and "
           "its data sets are deleted then." + _SHOWS_END)
NO_STORE = ("The service on {system} cannot read or write what it keeps of programs, so nothing was started or changed. Its log has the "
            "reason for an operator.")
_ASK = "Nothing comes by itself. Ask with `status of my programs on {system}` or `result of program {code} on {system}`."
_TO_STOP = " To stop it, write `stop program {code} on {system}`."
_STEER = " Ask again with `result of program {code} on {system}`." + _TO_STOP
_YES: dict[Yes, str] = {
    Yes.STARTED: "You agreed to program {code}, and its work begins{after}. It takes up to {minutes} minutes. " + _ASK
                 + _TO_STOP,
    Yes.ALREADY: "You agreed to program {code} before, so nothing was started again. `result of program {code} on {system}` shows how far it is.",
    Yes.TOO_MANY_NOW: "Not started: another one of your programs is at work on {system}, and {at_a_time} at a time is allowed. Wait for its "
                      "end, or write `stop program on {system}`. Then write `agree {code} on {system}` again.",
    Yes.TOO_MANY_TODAY: "Not started: you had {a_day} programs written on {system} in the last 24 hours, and no more are allowed.",
    Yes.UNKNOWN: "Not started: no proposal with the code {code} waits for your yes on {system}. Your {proposals} newest ones wait, for {days} "
                 "days. Propose it again, and agree to the code that you see then.",
}


_DELETE: dict[Delete, str] = {
    Delete.DONE: "Program {code} was deleted, with all that this service kept of it.",
    Delete.AT_WORK: "Not deleted: program {code} is at work on {system}. Write `stop program {code} on {system}` first.",
    Delete.LEFT: "Not deleted: a job of program {code} may still run on {system}, or data sets of it are still there, and only this program's "
               "record names them. Try again when they are gone. `result of program {code} on {system}` names them.",
    Delete.UNKNOWN: NOT_FOUND,
}


def told_delete(done: Delete, system: str, code: str, days: int) -> str:
    return _DELETE[done].format(system=system, code=code, days=days)


def told_yes(yes: Yes, system: str, code: str, limits: Limits, *, before: int = 0, minutes: int = 0) -> str:
    """The answer to a yes, but for `RUN_GOES_ON` and `TOO_MANY_LEFT`, which name what is in the way."""
    after = f" after {before} other{'' if before == 1 else 's'} that came first" if before else ""
    return _YES[yes].format(system=system, code=code, after=after, minutes=minutes, at_a_time=limits.tasks_at_a_time,
                            a_day=limits.tasks_a_day, proposals=limits.proposals, days=limits.keep_days)


def told_listing(task: Task, page: int, pages: int) -> str:  # proposed 2026-12-26
    """What stands over a page of the listing of the version that came furthest, or in the place of a page behind the last one."""
    code, system = task.agreement.code, task.agreement.system
    if page > pages:
        return f"The listing of program {code} on {system} has only {pages} page{'' if pages == 1 else 's'}."
    more = f" For the next page write: `listing of program {code} page {page + 1} on {system}`." if page < pages else ""
    return f"The listing of version {task.best} of program {code} on {system}, page {page} of {pages}.{more}"


def told_list(listed: Sequence[Listed]) -> list[str]:
    """One line for each program: its code, when it was proposed (UTC), whether it is the asking user's, how far it is, its language, and
    how its request begins."""
    return [f"{one.code}  {datetime.fromtimestamp(one.created, UTC):%Y-%m-%d %H:%M}  {'yours' if one.mine else '-':<5}  {_state(one):<18}  {one.language}  {_begins(one)}"
            for one in listed]


def rows_of(listed: Sequence[Listed]) -> list[dict[str, Any]]:
    """The same programs for a list that holds other tasks too."""
    return [{"at": one.created, "what": f"{language(one.language).title} program", "state": _state(one), "id": one.code, "about": _begins(one)}
            for one in listed]


def _state(one: Listed) -> str:
    working = "waits for its turn" if one.started is None else "at work"
    return {"proposed": "waits for your yes", "working": working}.get(one.state) or _ENDS[one.end]


def _begins(one: Listed) -> str:
    said = " ".join(one.request.split())
    return said if len(said) <= _REQUEST_CHARS else f"{said[:_REQUEST_CHARS - 3]}..."


_ENDS: dict[End | None, str] = {End.PASSES: "passes its tests", End.STOPPED: "stopped", End.NOT_KNOWN: "end not known", End.BY_USER: "stopped on request"}


def told_progress(task: Task, before: int, now: float) -> str:
    """How far a task at work is, and how to steer it."""
    agreement, code = task.agreement, task.agreement.code
    if task.stop:
        return f"The work on program {code} stops, as was asked. It ends with its present step." + _SHOWS_END.format(code=code, system=agreement.system)
    steer = _STEER.format(code=code, system=agreement.system)
    if task.started is None:
        return f"Program {code} waits for its turn" + (f", after {before} other{'' if before == 1 else 's'}." if before else ".") + steer
    left = max(0, math.ceil(agreement.minutes - (now - task.started) / 60))
    return (f"Program {code} is at work. So far: {len(task.versions)} of {agreement.rounds} versions, {task.jobs} of {agreement.jobs} jobs, "
            f"{task.calls} of {agreement.model_calls} answers of the model. Minutes left: {left} of {agreement.minutes}." + steer)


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
            "keeps its place until they can be deleted. That is tried about once a minute, but not while another task is at work. If it "
            f"takes longer than {_LOST_H} hours, an operator should look at the job.")


NOT_TRIED = ("Nothing was done. Your site describes {title} itself, and the self-test has not passed with this description on {system} yet. The "
             "operators of this service run it.")


def told_try(run: Run, seen: Evidence, sysname: str, left: Sequence[str], *, errs: bool = False) -> str:
    """For the operator: why the run of the self-test was not good. Its program copies its input, or `errs`: it has a fault to be seen."""
    if seen.ran is Ran.ELSEWHERE:
        return (f"its job {_named(run)} came to the system {seen.system}, and `sysname` says {sysname}, so it did not start the program. If "
                f"{seen.system} is the right one, set `sysname` to it. If not, let `job_card` name {sysname}")
    if seen.ran is Ran.NOT_KNOWN:
        why = ". The JOB statement asks for them, so something on that system leaves them out" if seen.unknown is Unknown.NO_CODES else ""
        return f"its job {_named(run)} was sent, and {_UNKNOWN[seen.unknown]}{why}"
    if left:
        return f"its job {_named(run)} ran on {sysname}, and these data sets could not be deleted: {', '.join(left)}"
    if seen.ran is Ran.NOT_STARTED and seen.said:
        return f"its job {_named(run)} ended before its program started. {seen.said[0]}"
    if seen.unknown:
        return f"its job {_named(run)} ended, and {unread(seen)}"
    wrote = f". It wrote: {' '.join(line.strip() for line in seen.said)[:300]}" if seen.said else ""
    if errs:
        return (f"its job {_named(run)} ended, and no message was found on the fault in its program. A user's program with such a fault could "
                f"pass its tests, so leave the language out of `languages`{wrote}")
    if seen.ran is Ran.REFUSED:
        part = "" if seen.return_code is None else "a part of "
        return f"its job {_named(run)} ended, and the system refused {part}its program: {' '.join(line.strip() for line in seen.said)}"
    return f"its job {_named(run)} ended without the copy that its program should make. Its log may say why{wrote}"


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
        elif (seen := run.evidence) is None or seen.ran in (Ran.NOT_KNOWN, Ran.NOT_SENT, Ran.ELSEWHERE, Ran.NOT_STARTED):
            told = "no result"
        elif seen.ran is Ran.REFUSED:
            told = ("refused by the system" if seen.return_code is None else "ended, and a message says that a part of it was refused"
                    if seen.unknown is None else "ended, and nobody can tell whether a part of it was refused")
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
