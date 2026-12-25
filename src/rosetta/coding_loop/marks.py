"""How the end of a run is proven, and what it left (ADR-0028).

A `Proof` brings the frame of the job (`frame.py`) and asks the program's language for what differs. The two here are for a connection
that states no return code of a step. On the spool the job's own log has the codes. Where a job leaves data sets only there is no log:
then later steps of the job write marks, each with the run's random number, and the return code follows from which of them ran. A connection
that states the codes itself gets a `Proof` without either. Nothing else knows how: the loop, the store and the comparison see `Evidence`.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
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
from rosetta.zos_jobs.joblog import read_log
from rosetta.zos_names import ZOS_SYSTEM

if TYPE_CHECKING:
    from rosetta.coding_loop.runs import RunSession, Trial
    from rosetta.coding_loop.store import Run

_NEEDED = ("//             PARM='ROSETTA @SYSNAME@ @ID@ @NONCE@'", "ROSETTA BEGUN @ID@ @NONCE@")
_CODES = {**{str(code): code for code in RETURN_CODES}, "OTHER": ANOTHER_CODE, "ABEND": None}
_RECORDS = Evidence(Ran.NOT_KNOWN, unknown=Unknown.RECORDS)
_NO_OUTPUT = Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_OUTPUT)


class Proof(Protocol):
    """The comparison believes `Ran.ENDED` and `Ran.ABNORMAL`, so an implementation owes five things before it says either: the end of
    the job was seen; the job is this run's and no other's; the agreed system had it (`at.sysname`), else it is `Ran.ELSEWHERE`;
    program and input are still what was written (`at.changed`), else it is `Ran.CHANGED`; and the output was read to its end or to
    `OUTPUT_LINES_KEPT` lines, never to fewer. For a program that did not run, or not to its end, it asks the language whether the system
    refused it: then it is `Ran.REFUSED` with what was said. One test puts every proof to them, with every language."""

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
    """`Left` of one run."""

    at: RunSession
    run: Run
    trial: Trial
    log: Callable[[str], Sequence[str]] = lambda ddname: ()

    @property
    def path(self) -> str:
        return self.at.path(self.run.id)

    @property
    def program(self) -> Sequence[str]:
        return self.trial.program

    def data_set(self, kind: str) -> Sequence[str]:
        return self.at.data_set(self.run, kind, OUTPUT_LINES_KEPT) if kind in self.at.kinds(self.run) else ()

    def refused(self) -> Evidence | None:
        said = tuple(self.trial.language.refused(self))
        return Evidence(Ran.REFUSED, said=said[:SAID_LINES_KEPT]) if said else None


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
        # Without the mark of its beginning the program was not started, or it deleted the mark. "OTHER" is there in both cases.
        if begun is None and had == at.sysname and (code is None or told == "OTHER"):
            return _Left(at, run, trial).refused() or _RECORDS
        if had != at.sysname or begun != [_begun(run)] or told not in _CODES:
            return _RECORDS
        if not {"OUT", "SAID"} <= kinds or at.changed(run, kinds, trial):
            return Evidence(Ran.CHANGED)
        return Evidence(Ran.ENDED if (ended := _CODES[told]) is not None else Ran.ABNORMAL, ended,
                        tuple(at.data_set(run, "OUT", OUTPUT_LINES_KEPT)), tuple(at.data_set(run, "SAID", SAID_LINES_KEPT)))

    def ended(self, at: RunSession, run: Run) -> bool:
        return "DONE" in at.kinds(run) and at.data_set(run, "DONE", SAID_LINES_KEPT) == [_done(run)]

    def drop(self, at: RunSession, run: Run) -> None:
        pass


class SpoolMarks:
    """The return code is the one in the job's log, and what was written is files of the job's output. Each file is asked for by the step
    that wrote it. So the program under test cannot have written what the frame's steps did, or the log, whatever name or text it gives to
    its own files. It can write lines into the log. They carry a sign, and the system's own line on a step comes after them (`read_log`)."""

    def __init__(self) -> None:
        self.frame = Frame.read("spool.jcl", _NEEDED)

    def _job(self, at: RunSession, run: Run) -> SpoolJob | None:
        """The run's job once it has ended. `NotOurs` when its number is another job's by now, which can have the same name too."""
        job = at.job(run)
        if job is None or not job.ended:
            return None
        if not any(run.id in line for (_, name), files in job.by_step.items() if name == "JESJCL"
                   for file in files for line in at.job_file(job, file)):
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
        steps = at.steps(run, trial)
        own = steps - self.frame.steps - trial.language.makes.keys()  # the program's

        def written(step: str) -> list[list[str]]:
            return [at.job_file(job, file, OUTPUT_LINES_KEPT) for file in job.by_step.get((step, "SYSUT2"), ())]

        def of_log(ddname: str) -> list[str]:
            """What JES lists under the name of a step is that step's own, also with the name of a file of the log."""
            files = [file for (step, name), found in job.by_step.items() if name == ddname and step not in steps for file in found]
            return at.job_file(job, files[-1]) if files else []

        where, begun, left = written("WHERE"), written("BEGUN"), _Left(at, run, trial, of_log)
        log = read_log([*of_log("JESMSGLG"), *of_log("JESYSMSG")], at.job_name(run))
        ran = [step for step in log.steps if step.name in own and (step.code is not None or step.abend)]
        had = _had_it(run, where[0]) if len(where) == 1 else None
        if not begun and not ran and len(where) <= 1:
            if had not in (None, at.sysname):  # its later steps can have failed there, so nothing more is asked for
                return Evidence(Ran.ELSEWHERE, system=had)
            return left.refused() or Evidence(Ran.NOT_STARTED)
        if had != at.sysname or begun != [[_begun(run)]]:  # also two of them, of a job that the system started again
            return _RECORDS
        if log.jcl_error and (refused := left.refused()):
            return refused
        if all(step.code is None for step in log.steps):
            return Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_CODES)
        kinds = at.kinds(run)
        if ran and (not {"OUT", "SAID"} <= kinds or at.changed(run, kinds, trial)):
            return Evidence(Ran.CHANGED)
        if not ran or not all(log.ended_with(step, 0) for step in ("OUTC", "SAIDC")):
            return _RECORDS
        # A file without a line can be missing from the list, so one that is not there has none.
        output, said = ([line for lines in written(step) for line in lines] for step in ("OUTC", "SAIDC"))
        for (step, name), files in job.by_step.items():  # what the program's own steps wrote to the spool
            if step in own and len(said) < SAID_LINES_KEPT:
                said += [f"{step} {name}:", *(line for file in files for line in at.job_file(job, file, SAID_LINES_KEPT))]
        abend = next((step.abend for step in ran if step.abend), None)
        return Evidence(Ran.ABNORMAL if abend else Ran.ENDED, None if abend else max(step.code or 0 for step in ran),
                        tuple(output), tuple(said[:SAID_LINES_KEPT]), abend)

    def drop(self, at: RunSession, run: Run) -> None:
        if (job := self._job(at, run)) is not None:
            at.delete_output(job)


def _done(run: Run) -> str:
    return f"ROSETTA DONE {run.id} {run.secret}"


def _begun(run: Run) -> str:
    return f"ROSETTA BEGUN {run.id} {run.secret}"


def _had_it(run: Run, where: list[str] | None) -> str | None:
    """The name of the system that had the job, as its first steps wrote it down."""
    found = re.fullmatch(rf"ROSETTA WHERE {run.id} {run.secret} ({ZOS_SYSTEM})", where[0]) if where and len(where) == 1 else None
    return found[1] if found else None
