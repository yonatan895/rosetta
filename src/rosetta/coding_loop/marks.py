"""How the end of a run is proven, and what it left (ADR-0028).

A `Proof` brings the frame of the job (`frame.py`) and asks the program's language for what differs. The two here are for a connection
that states no return code of a step. On the spool the job's own log has the codes. Where a job leaves data sets only there is no log:
then later steps of the job write marks, each with the run's random number, and the return code follows from which of them ran. A connection
that states the codes itself gets a `Proof` without either. Nothing else knows how: the loop, the store and the comparison see `Evidence`.
"""

from __future__ import annotations

import functools
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from rosetta.coding_loop.agreement import RETURN_CODES
from rosetta.coding_loop.evidence import (
    ANOTHER_CODE,
    OUTPUT_LINES_KEPT,
    SAID_LINES_KEPT,
    Evidence,
    Ran,
    Unknown,
)
from rosetta.coding_loop.frame import Frame
from rosetta.zos_jobs.connection import NotOurs, SpoolJob
from rosetta.zos_jobs.joblog import CANCELLED, Step, read_ends
from rosetta.zos_names import ZOS_SYSTEM

if TYPE_CHECKING:
    from rosetta.coding_loop.runs import RunSession, Trial
    from rosetta.coding_loop.store import Run

_NEEDED = ("//             PARM='ROSETTA @SYSNAME@ @ID@ @NONCE@'", "ROSETTA BEGUN @ID@ @NONCE@")
_CODES = {**{str(code): code for code in RETURN_CODES}, "OTHER": ANOTHER_CODE, "ABEND": None}
# Text in ASCII that was read as EBCDIC: its blanks, digits and signs became control characters, and nothing of it a letter or a digit. In the
# first column a control character can be for a printer.
_FOREIGN_RE = re.compile(r" *[^ A-Za-z0-9]*[\x00-\x08\x10-\x1f\x80-\x84\x86-\x9f]")
_RECORDS = Evidence(Ran.NOT_KNOWN, unknown=Unknown.RECORDS)
_NO_OUTPUT = Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_OUTPUT)


class Proof(Protocol):
    """The comparison believes `Ran.ENDED` and `Ran.ABNORMAL`, so an implementation owes five things before it says either: the end of
    the job was seen; the job is this run's and no other's; the agreed system had it (`at.sysname`), else it is `Ran.ELSEWHERE`;
    program and input are still what was written (`at.changed`), else it is `Ran.CHANGED`; and the output was read to its end or to
    `OUTPUT_LINES_KEPT` lines, never to fewer. Only after an abnormal end it may be missing: no output passes then. For a program that did not
    run, or not to its end, it asks the language whether the system refused it: then it is `Ran.REFUSED` with what was said. For one that did
    not start it asks what the system lacks (`Language.lacks`). For one that ended with a return code it asks whether the system refused a part
    of it (`Language.refused_part`): then it is that too, with the code, and so it is when nobody can tell, because what the language reads for
    that (`Left.whole`) is missing, was not read to its end or is no text. And it asks what the job left on the end (`Language.ended`). One test
    puts every proof to them, with every language."""

    @property
    def frame(self) -> Frame:
        """The job's steps. Before the one that starts the program they compare the name of the system with `@SYSNAME@`, and on another
        system they do not start it: what is seen afterwards would come too late."""

    def look(self, at: RunSession, run: Run, trial: Trial) -> Evidence | None:
        """What the run left, or None while no end of its job is seen. What is missing or another's is `Ran.NOT_KNOWN`."""

    def ended(self, at: RunSession, run: Run) -> bool:
        """Whether the end of this run's job is seen, whatever it left. False too when that cannot be told."""

    def drop(self, at: RunSession, run: Run) -> None:
        """Delete what the ended run left outside its own path, and nothing of another job."""


@dataclass(frozen=True)
class _Left:
    """`Left` of one run. `unread` has the data sets in which `whole` could not see all that the system said, and why."""

    at: RunSession
    run: Run
    trial: Trial
    log: Callable[[str], Sequence[str]] = lambda ddname: ()
    steps: Sequence[Step] = ()
    unread: list[tuple[str, Unknown]] = field(default_factory=list)

    @property
    def path(self) -> str:
        return self.at.path(self.run.id)

    @property
    def job(self) -> str:
        return self.at.job_name(self.run)

    @property
    def program(self) -> Sequence[str]:
        return self.trial.program

    def not_started(self) -> Evidence:
        if refused := self.refused():
            return refused
        lacks = self.trial.language.lacks(self)
        return Evidence(Ran.NOT_STARTED, said=(lacks,) if lacks else ())

    def data_set(self, kind: str) -> Sequence[str]:
        return self.at.data_set(self.run, kind, OUTPUT_LINES_KEPT) if kind in self.at.kinds(self.run) else ()

    def whole(self, kind: str) -> Sequence[str]:
        if kind not in self.at.kinds(self.run):  # no step wrote it, or the program deleted it, or it is not in a list that was cut
            self.unread.append((kind, Unknown.NO_OUTPUT))
            return ()
        lines, all_there = self.at.all_of(self.run, kind)
        if not all_there or any(_FOREIGN_RE.match(line, 1) for line in lines):
            self.unread.append((kind, Unknown.RECORDS if all_there else Unknown.TOO_LONG))
        return lines

    def refused(self, code: int | None = None) -> Evidence | None:
        """What the system said against the program, or against a part of one that ended with this code. That one was also refused as long as
        nobody can tell."""
        said = tuple((self.trial.language.refused if code is None else self.trial.language.refused_part)(self))
        if said or code is None:
            return Evidence(Ran.REFUSED, code, said=said[:SAID_LINES_KEPT]) if said else None
        return next((Evidence(Ran.REFUSED, code, said=(kind,), unknown=why) for kind, why in self.unread), None)


class DataSetMarks:
    """Marks and results are data sets under the run's path, where the program under test can change them too."""

    def __init__(self) -> None:
        self.frame = Frame.read("data-sets.jcl", (*_NEEDED, "ROSETTA DONE @ID@ @NONCE@"))

    def look(self, at: RunSession, run: Run, trial: Trial) -> Evidence | None:
        kinds = at.kinds(run)
        if "DONE" not in kinds:
            return None
        done, where, begun, code = (at.data_set(run, kind, SAID_LINES_KEPT) if kind in kinds else None for kind in ("DONE", "WHERE", "BEGUN", "RC"))
        had = _had_it(run, where)
        if done != [_done(run)] or had is None:
            return _RECORDS
        # Each mark holds the run's secret, and one that is not exactly as it should be makes the run one of which nothing is known.
        found = re.fullmatch(rf"ROSETTA RC (\w+) {run.id} {run.secret}", code[0]) if code and len(code) == 1 else None
        told = found[1] if found else None
        if begun is None and had != at.sysname and code is None:
            return Evidence(Ran.ELSEWHERE, system=had)
        # Without the mark of its beginning the program was not started, or it deleted the mark. These two words are there in both cases,
        # so all that is told is that there is no sign of its start.
        if begun is None and had == at.sysname and (code is None or told in ("OTHER", "ABEND")):
            return _Left(at, run, trial).not_started()
        if had != at.sysname or begun != [_begun(run)] or told not in _CODES:
            return _RECORDS
        if not {"OUT", "SAID"} <= kinds or at.changed(run, kinds, trial):
            return Evidence(Ran.CHANGED)
        ended, left = _CODES[told], _Left(at, run, trial)
        if ended is not None and (refused := left.refused(ended)):
            return refused
        said = (*trial.language.ended(left, ended), *at.data_set(run, "SAID", SAID_LINES_KEPT))
        return Evidence(Ran.ENDED if ended is not None else Ran.ABNORMAL, ended, tuple(at.data_set(run, "OUT", OUTPUT_LINES_KEPT)), said[:SAID_LINES_KEPT])

    def ended(self, at: RunSession, run: Run) -> bool:
        return "DONE" in at.kinds(run) and at.data_set(run, "DONE", SAID_LINES_KEPT) == [_done(run)]

    def drop(self, at: RunSession, run: Run) -> None:
        pass


class SpoolMarks:
    """The return code is the highest of the program's steps in the job's log, and what was written is files of the job's output. Each file is
    asked for by the step that wrote it. So the program under test cannot have written what the frame's steps did, or the log, whatever name
    or text it gives to its own files. It can write lines into the log, but not the last one on a step (`read_ends`). The JOB statement asks
    for the system's lines (`require_one_run`)."""

    def __init__(self) -> None:
        self.frame = Frame.read("spool.jcl", _NEEDED)

    def _job(self, at: RunSession, run: Run) -> SpoolJob | None:
        """The run's job once it has ended. `NotOurs` when its number is another job's by now, which can have the same name too."""
        job = at.job(run)
        if job is None or not job.ended:
            return None
        if not any(run.id in line for file in _of_the_job(job, "JESJCL") for line in at.job_file(job, file)):
            raise NotOurs
        return job

    def ended(self, at: RunSession, run: Run) -> bool:
        try:
            return self._job(at, run) is not None
        except NotOurs:
            return False

    def look(self, at: RunSession, run: Run, trial: Trial) -> Evidence | None:
        if run.number is None:
            return Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_NUMBER)
        try:
            job = self._job(at, run)
        except NotOurs:
            return _NO_OUTPUT
        if job is None:
            return None
        # An output that is not listed, or not with the name of its step, would count as an empty one.
        if not job.whole or ("", "", "SYSUT2") in job.by_step:
            return _NO_OUTPUT

        def written(step: str) -> list[list[str]]:
            return [at.job_file(job, file, OUTPUT_LINES_KEPT) for file in job.by_step.get((step, "", "SYSUT2"), ())]

        @functools.cache
        def of_log(ddname: str) -> Sequence[str]:
            files = _of_the_job(job, ddname)
            return at.job_file(job, files[-1]) if files else []

        where, begun = written("WHERE"), written("BEGUN")
        log = read_ends([*of_log("JESMSGLG"), *of_log("JESYSMSG")], at.job_name(run))
        # The program's are all but those of the job around it. The names of steps that a procedure brings stand in the log only.
        around = self.frame.steps | trial.language.makes.keys()
        own = [step for step in log.steps if step.within or step.name not in around]
        ours = {step.name: step for step in log.steps if step not in own}
        ran = [step for step in own if step.code is not None or step.abend]
        abend = next((step.abend for step in ran if step.abend), None)
        left = _Left(at, run, trial, of_log, own)
        had = _had_it(run, where[0]) if len(where) == 1 else None
        if not begun and not ran and len(where) <= 1:
            if had not in (None, at.sysname):  # its later steps can have failed there, so nothing more is asked for
                return Evidence(Ran.ELSEWHERE, system=had)
            return left.not_started()
        # Also two of them, of a job that the system started again, and two steps with one name of the frame: one can be the program's.
        if had != at.sysname or begun != [[_begun(run)]] or len(ours) + len(own) != len(log.steps):
            return _RECORDS
        if log.jcl_error and abend is None and (refused := left.refused()):
            return refused
        if all(step.code is None for step in log.steps):
            return Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_CODES)
        kinds = at.kinds(run)
        if ran and (not {"OUT", "SAID"} <= kinds or at.changed(run, kinds, trial)):
            return Evidence(Ran.CHANGED)
        # No step runs after a cancel, nor after a step that took all the time of the job. Of the two only the second is the program's doing.
        whole = all(step in ours and ours[step].code == 0 for step in ("BEGUN", "OUTC", "SAIDC"))
        if not own or not whole and abend in (None, *CANCELLED):
            return _RECORDS
        # A file without a line can be missing from the list, so one that is not there has none.
        output, wrote = ([line for lines in written(step) for line in lines] for step in ("OUTC", "SAIDC"))
        code = None if abend else max(step.code or 0 for step in own)
        if code is not None and (refused := left.refused(code)):
            return refused
        said = [*trial.language.ended(left, code), *wrote]
        said += _printed(at, job, [step for step in own if step.name not in around], SAID_LINES_KEPT - len(said))
        return Evidence(Ran.ABNORMAL if abend else Ran.ENDED, code, tuple(output), tuple(said[:SAID_LINES_KEPT]), abend)

    def drop(self, at: RunSession, run: Run) -> None:
        if (job := self._job(at, run)) is not None:
            at.delete_output(job)


def _of_the_job(job: SpoolJob, ddname: str) -> tuple[int, ...]:
    """Its own files with this name. JES lists them under a name of its own, before all others: steps of the frame wrote to the spool before
    the program did. A list can have the system's messages under no name, and a step of a program always has one."""
    _, step, within = min(((files[0], *key[:2]) for key, files in job.by_step.items()), default=(0, "", ""))
    return job.by_step.get((step, within, ddname)) or job.by_step.get(("", "", ddname), ())


def _printed(at: RunSession, job: SpoolJob, own: Sequence[Step], room: int) -> list[str]:
    """What the program's steps wrote to the spool, that of the step with the worst end first. A file gets half of the lines that are
    left at most, and the last one all."""
    worst: dict[str, float] = {}
    for one in own:
        worst[one.label] = max(worst.get(one.label, 0), math.inf if one.abend else one.code or 0)
    files = [(label, name, file) for (step, within, name), found in job.by_step.items()
             if (label := Step(step, within=within).label) in worst for file in found]
    files.sort(key=lambda file: -worst[file[0]])
    lines: list[str] = []
    for n, (step, name, file) in enumerate(files, 1):
        share = (room - len(lines)) // (1 if n == len(files) else 2)
        if share > 1:
            lines += [f"{step} {name}:", *at.printed(job, file, share - 1)]
    return lines


def _done(run: Run) -> str:
    return f"ROSETTA DONE {run.id} {run.secret}"


def _begun(run: Run) -> str:
    return f"ROSETTA BEGUN {run.id} {run.secret}"


def _had_it(run: Run, where: list[str] | None) -> str | None:
    """The name of the system that had the job, as its first steps wrote it down."""
    found = re.fullmatch(rf"ROSETTA WHERE {run.id} {run.secret} ({ZOS_SYSTEM})", where[0]) if where and len(where) == 1 else None
    return found[1] if found else None
