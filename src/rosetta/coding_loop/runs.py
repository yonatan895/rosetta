"""One run of a program on the test system, as a job of the job library's user (ADR-0028).

The program and the test input are written as new data sets and read back; the job copies the program into a library and runs it. All
data sets of a run stand under `<prefix>.<id>`, and the program may make others there. What a run left is read once, given back as
`Evidence`, and deleted before another run starts.

This module knows the job library's `JobConnection` and nothing below it. How the end of a run is proven is a `Proof` (`marks.py`).
"""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Callable, Iterator, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import replace
from typing import Literal

from rosetta.coding_loop.agreement import OUTPUT_CHARS
from rosetta.coding_loop.evidence import Evidence
from rosetta.coding_loop.marks import DataSetMarks, Proof, SpoolMarks
from rosetta.coding_loop.rexx import WITH_TSO
from rosetta.coding_loop.store import Run, Why
from rosetta.mcp.backend import LogonFailed, SourceNotFound, UpstreamError
from rosetta.mcp.bridge import CallDeadline, _LogonBreakerOpen
from rosetta.zos_jobs.connection import (
    LINK_ERRORS,
    RECORD_CHARS,
    End,
    JobConnection,
    NoSession,
    NoSpace,
    NotOurs,
    NotSent,
    NotStored,
    ReplyLost,
    SpoolJob,
)
from rosetta.zos_jobs.jobstatement import JobStatementError
from rosetta.zos_jobs.system import JobSystem

_READ_MAX_BYTES = 2 * 1024 * 1024  # more than the tracks that a template gives OUT
_CLEAR_PASSES = 20


class NotReady(Exception):
    """The run was not sent. `final`: trying again changes nothing."""

    def __init__(self, why: Why, *, final: bool = False) -> None:
        super().__init__(why.value)
        self.why = why
        self.final = final


class RunJobs:
    """The run jobs of one test system, over connections that `connect` opens. `system` holds the JOB statement that these jobs get,
    which can be another one than that of the assembly jobs; `jes` says which job entry system reads it."""

    def __init__(self, system: JobSystem, connect: Callable[[JobSystem], JobConnection], jes: Literal["JES2", "JES3"],
                 proof: Proof | None = None) -> None:
        self.system = system
        self.connect = connect
        self.proof: Proof = proof or (SpoolMarks() if system.results == "spool" else DataSetMarks())
        if system.job_statement.has_cond:
            raise JobStatementError(1, "COND on the JOB statement would end a run before its result is written down")
        if jes == "JES3":
            _need_no_restart(system.job_statement.render(system.job_name("J00A0000"), "J00A0000"))
        self.jcl("J00A0000", "0" * 16, WITH_TSO, "X" * 40)  # a configured value that does not fit is an error now

    def jcl(self, run_id: str, secret: str, runner: str, argument: str) -> list[str]:
        """The finished job. Nothing is sent."""
        system = self.system
        member = "%PROGRAM" if runner == WITH_TSO else "PROGRAM"
        return [*system.job_statement.render(system.job_name(run_id), run_id), *self.proof.template.render({
            "ID": run_id, "NONCE": secret, "WORK": system.prefix, "VOL": system.volume, "RUNNER": runner,
            "PARM": f"{member} {argument}".rstrip()})]

    @contextlib.contextmanager
    def session(self, within_s: float) -> Iterator[RunSession]:
        """A session with the system for at most `within_s`. It logs on at its first use."""
        with CallDeadline(time.monotonic() + within_s).running():
            session = RunSession(self)
            try:
                yield session
            finally:
                session.close()


class RunSession:
    def __init__(self, jobs: RunJobs) -> None:
        self._jobs = jobs
        self._system = jobs.system
        self._open: JobConnection | None = None

    def close(self) -> None:
        if self._open is not None:
            self._open.close()
            self._open = None

    def _at(self) -> JobConnection:
        """The connection, a new one after an end that a cut transfer made."""
        if self._open is not None and not self._open.usable:
            self.close()
        if self._open is None:
            try:
                self._open = self._jobs.connect(self._system)
            except (LogonFailed, _LogonBreakerOpen) as exc:
                raise NotReady(Why.LOGON, final=True) from exc
            except NoSession as exc:  # like a system that is not reached: it is tried again
                raise UpstreamError("no session of the jobs' user was free") from exc
        return self._open

    def _path(self, run_id: str) -> str:
        return f"{self._system.prefix}.{run_id}"

    # Before the job is sent

    def clear(self, ended: AbstractSet[str], lost: AbstractSet[str]) -> tuple[dict[str, str], bool]:
        """Delete all that stands under the paths of the runs `ended`. Of the runs `lost` only the program and the input go, so that
        a job that still waits cannot start late; one that runs holds them. The data sets of both that are still there, each with
        its run, and whether that is all of them."""
        prefix = f"{self._system.prefix}."
        left: dict[str, str] = {}
        for _ in range(_CLEAR_PASSES):
            names, whole = self._at().under(self._system.prefix)
            left, gone = {}, False
            for name in names:
                run_id, _, rest = name.removeprefix(prefix).partition(".")
                if run_id not in ended | lost:
                    continue
                if (run_id in ended or rest in ("SRC", "IN")) and self._at().delete(name):
                    gone = True
                else:
                    left[name] = run_id
            if whole or not gone:
                return left, whole
        return left, False

    def write(self, run: Run, program: Sequence[str], test_input: Sequence[str]) -> None:
        for kind, lines in (("SRC", list(program)), ("IN", list(test_input))):
            name = f"{self._path(run.id)}.{kind}"
            try:
                self._at().write(name, lines)
            except (NoSpace, NotStored) as exc:
                raise NotReady(Why.NOT_WRITTEN) from exc
            except NotSent as exc:
                raise NotReady(Why.NOT_WRITTEN if exc.reply else Why.NO_CONNECTION) from exc
            if self._at().read(name, len(lines) * (RECORD_CHARS + 2) + 1024) != lines:
                raise NotReady(Why.NOT_WRITTEN)

    def submit(self, run: Run, runner: str, argument: str) -> str | None:
        """Send the job, once. Its number, or None without a confirmation: then it may run. `NotSent` when the server has
        nothing of it."""
        jcl = self._jobs.jcl(run.id, run.secret, runner, argument)
        at = self._at()
        try:
            return at.submit(jcl)
        except ReplyLost:
            return None
        finally:
            at.back_to_data_sets()

    # Afterwards

    def look(self, run: Run, program: Sequence[str], test_input: Sequence[str]) -> Evidence | None:
        """What the run left, or None while no end of its job is seen."""
        return self._jobs.proof.look(self, run, program, test_input)

    def drop(self, run: Run) -> None:
        """Best effort: nothing reads it again."""
        with contextlib.suppress(NotOurs, *LINK_ERRORS):
            self._jobs.proof.drop(self, run)

    # What a proof reads

    def job_name(self, run: Run) -> str:
        return self._system.job_name(run.id)

    def kinds(self, run: Run) -> set[str]:
        """The last parts of the names of the data sets under the run's path."""
        path = self._path(run.id)
        names, _ = self._at().under(path)
        return {name.removeprefix(f"{path}.") for name in names}

    def changed(self, run: Run, kinds: AbstractSet[str], program: Sequence[str], test_input: Sequence[str]) -> bool:
        """The run's program or input is not what was written: the program under test may have changed it, or something else."""
        return any(kind not in kinds or self.data_set(run, kind, len(lines) + 1) != list(lines)
                   for kind, lines in (("SRC", program), ("IN", test_input)))

    def data_set(self, run: Run, kind: str, keep: int) -> list[str]:
        """The first `keep` lines. An error, also "not found" for a name that was just listed, says nothing of the run."""
        try:
            return _first(lambda on_line: self._at().each_line(f"{self._path(run.id)}.{kind}", on_line, _READ_MAX_BYTES), keep)
        except SourceNotFound as exc:
            raise UpstreamError("a data set of the run could not be read") from exc

    def job(self, run: Run) -> SpoolJob | None:
        """Raises `NotOurs`."""
        return None if run.number is None else self._at().spool_job(run.number, self.job_name(run))

    def job_file(self, job: SpoolJob, file: int, keep: int | None = None) -> list[str]:
        """The first `keep` lines of one output file, by its number, or all."""
        only = replace(job, files={"": file})
        return _first(lambda on_line: self._at().each_spool_line(only, "", on_line, _READ_MAX_BYTES), keep)

    def delete_output(self, job: SpoolJob) -> None:
        self._at().delete_output(job)


def _first(read: Callable[[Callable[[str], bool]], End], keep: int | None) -> list[str]:
    lines: list[str] = []

    def on_line(line: str) -> bool:
        lines.append(line[:OUTPUT_CHARS])
        return keep is None or len(lines) < keep

    end = read(on_line)
    if end is End.NOT_READ or (end is End.CUT and (keep is None or len(lines) < keep)):
        raise UpstreamError("an output of the run was not read to its end")
    return lines


def _need_no_restart(lines: list[str]) -> None:
    """JES3 starts a job again after a system failure unless its //*MAIN statement or its class says otherwise (JCL Reference,
    //*MAIN statement, FAILURE), and the class cannot be seen here."""
    found: list[str] = []
    in_main = False
    for line in lines:
        if in_main:  # the line before ended with a comma, and the checked statement goes on here
            operands = line[3:].split(" ")[0]
        elif line.startswith("//*MAIN "):
            operands = line.removeprefix("//*MAIN").split()[0]
        else:
            continue
        in_main = operands.endswith(",")
        found += re.findall(r"(?:^|,)FAILURE=([A-Z]+)", operands)
    if found != ["CANCEL"]:
        raise JobStatementError(len(lines), "a program under test must not be started again after a system failure: JES3 needs "
                                            "one line //*MAIN FAILURE=CANCEL behind the JOB statement")
