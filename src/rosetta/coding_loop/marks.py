"""How the end of a run is proven, and what it left (ADR-0028).

A `Proof` brings its own job template. The two here are for a connection that states no return code of a step: later steps of the job
write marks, each with the run's random number, and the return code follows from which of them ran. A connection that states the
return codes itself gets a `Proof` without such steps. Nothing else knows how: the loop, the store and the comparison see `Evidence`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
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
from rosetta.zos_jobs.connection import NotOurs, SpoolJob
from rosetta.zos_jobs.joblog import read_log
from rosetta.zos_jobs.templates import JobTemplate

if TYPE_CHECKING:
    from rosetta.coding_loop.runs import RunSession
    from rosetta.coding_loop.store import Run

TEMPLATE_DIR = Path(__file__).with_name("templates")
_NEEDED = ("ROSETTA BEGUN @ID@ @NONCE@", "ROSETTA DONE @ID@ @NONCE@")
_CODES = {**{str(code): code for code in RETURN_CODES}, "OTHER": ANOTHER_CODE, "ABEND": None}
_CODE_STEPS = ("AB", "MX", *(f"M{code}" for code in RETURN_CODES))
_RECORDS = Evidence(Ran.NOT_KNOWN, unknown=Unknown.RECORDS)
_NO_OUTPUT = Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_OUTPUT)


class Proof(Protocol):
    """The comparison believes `Ran.ENDED` and `Ran.ABNORMAL`, so an implementation owes four things before it says either: the end of
    the job was seen; the job is this run's and no other's; program and input are still what was written (`at.changed`), else it is
    `Ran.CHANGED`; and the output was read to its end or to `OUTPUT_LINES_KEPT` lines, never to fewer. One test puts every proof
    to them."""

    @property
    def template(self) -> JobTemplate: ...

    def look(self, at: RunSession, run: Run, program: Sequence[str], test_input: Sequence[str]) -> Evidence | None:
        """What the run left, or None while no end of its job is seen. What is missing or another's is `Ran.NOT_KNOWN`."""

    def ended(self, at: RunSession, run: Run) -> bool:
        """Whether the end of this run's job is seen, whatever it left. False too when that cannot be told."""

    def drop(self, at: RunSession, run: Run) -> None:
        """Delete what the ended run left outside its own path, and nothing of another job."""


def _template(name: str) -> JobTemplate:
    return JobTemplate(name, (TEMPLATE_DIR / name).read_text(encoding="utf-8"), _NEEDED)


class DataSetMarks:
    """Marks and results are data sets under the run's path, where the program under test can change them too."""

    def __init__(self) -> None:
        self.template = _template("rexx.jcl")

    def look(self, at: RunSession, run: Run, program: Sequence[str], test_input: Sequence[str]) -> Evidence | None:
        kinds = at.kinds(run)
        if "DONE" not in kinds:
            return None
        marks = {kind: at.data_set(run, kind, SAID_LINES_KEPT) for kind in ("DONE", "BEGUN", "RC") if kind in kinds}
        told = _told(run, marks["DONE"], marks.get("BEGUN"), [marks["RC"]] if "RC" in marks else [])
        if told.ran is Ran.NOT_KNOWN:
            return told
        if not {"OUT", "SAID"} <= kinds or at.changed(run, kinds, program, test_input):
            return Evidence(Ran.CHANGED)
        return Evidence(told.ran, told.return_code, tuple(at.data_set(run, "OUT", OUTPUT_LINES_KEPT)),
                        tuple(at.data_set(run, "SAID", SAID_LINES_KEPT)))

    def ended(self, at: RunSession, run: Run) -> bool:
        return "DONE" in at.kinds(run) and at.data_set(run, "DONE", SAID_LINES_KEPT) == [_done(run)]

    def drop(self, at: RunSession, run: Run) -> None:
        pass


class SpoolMarks:
    """Marks and results are files of the job's output. Each is asked for by the step that wrote it: the program under test runs in one
    step only, so it cannot have written those of the others, whatever name or text it gives to its own."""

    def __init__(self) -> None:
        self.template = _template("rexx-spool.jcl")

    def _job(self, at: RunSession, run: Run) -> SpoolJob | None:
        """The run's job once it has ended. `NotOurs` when its number is another job's by now, which can have the same name too."""
        job = at.job(run)
        if job is None or not job.ended:
            return None
        if "JESJCL" not in job.files or not any(run.id in line for line in at.job_file(job, job.files["JESJCL"])):
            raise NotOurs
        return job

    def ended(self, at: RunSession, run: Run) -> bool:
        try:
            return self._job(at, run) is not None
        except NotOurs:
            return False

    def look(self, at: RunSession, run: Run, program: Sequence[str], test_input: Sequence[str]) -> Evidence | None:
        if run.number is None:
            return Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_NUMBER)
        try:
            job = self._job(at, run)
        except NotOurs:
            return _NO_OUTPUT
        if job is None:
            return None

        def written(step: str) -> list[list[str]]:
            return [at.job_file(job, file, OUTPUT_LINES_KEPT) for file in job.by_step.get((step, "SYSUT2"), ())]

        done, begun = written("FIN"), written("BEGUN")
        steps = read_log((line for name in ("JESMSGLG", "JESYSMSG") if name in job.files
                          for line in at.job_file(job, job.files[name])), at.job_name(run)).steps
        program_step = next((step for step in steps if step.name == "GO"), None)
        if not begun and (program_step is None or (program_step.code, program_step.abend) == (None, None)):
            return Evidence(Ran.NOT_STARTED)  # from data sets this cannot be told: the program could have deleted the sign
        if len(done) != 1 or len(begun) != 1:
            return _RECORDS
        told = _told(run, done[0], begun[0], [file for step in _CODE_STEPS for file in written(step)])
        if told.ran is Ran.NOT_KNOWN:
            return told
        output, said = written("OUTC"), written("SAIDC")
        if len(output) > 1 or len(said) > 1:
            return _RECORDS
        if at.changed(run, at.kinds(run), program, test_input):
            return Evidence(Ran.CHANGED)
        # A file without a line can be missing from the list, so one that is not there has none.
        return Evidence(told.ran, told.return_code, tuple(output[0]) if output else (),
                        tuple(said[0][:SAID_LINES_KEPT]) if said else (),
                        program_step.abend if program_step and told.ran is Ran.ABNORMAL else None)

    def drop(self, at: RunSession, run: Run) -> None:
        if (job := self._job(at, run)) is not None:
            at.delete_output(job)


def _done(run: Run) -> str:
    return f"ROSETTA DONE {run.id} {run.secret}"


def _told(run: Run, done: list[str], begun: list[str] | None, codes: list[list[str]]) -> Evidence:
    """What the job's own steps wrote down. Each line holds the run's secret, and one that is not exactly as it should be
    makes the run one of which nothing is known."""
    if done != [_done(run)]:
        return _RECORDS
    if begun != [f"ROSETTA BEGUN {run.id} {run.secret}"] or len(codes) != 1 or len(codes[0]) != 1:
        return _RECORDS
    found = re.fullmatch(rf"ROSETTA RC (\w+) {run.id} {run.secret}", codes[0][0])
    if found is None or found[1] not in _CODES:
        return _RECORDS
    code = _CODES[found[1]]
    return Evidence(Ran.ABNORMAL) if code is None else Evidence(Ran.ENDED, code)
