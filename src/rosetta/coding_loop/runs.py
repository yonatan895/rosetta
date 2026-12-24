"""One run of a program on the test system, as a job of the job library's user (ADR-0028).

The program and the test input are written as new data sets and read back; the job copies the program into a library, runs
it, and its own later steps write down how it ended. All data sets of a run stand under `<prefix>.<id>`, and the program may
make others there. What a run left is read once, given back as `Evidence`, and deleted before another run starts.
"""

from __future__ import annotations

import contextlib
import ftplib
import re
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Literal

from rosetta.coding_loop.agreement import OUTPUT_CHARS, RETURN_CODES
from rosetta.coding_loop.evidence import (
    ANOTHER_CODE,
    OUTPUT_LINES_KEPT,
    SAID_LINES_KEPT,
    Evidence,
    Ran,
    Unknown,
)
from rosetta.coding_loop.rexx import WITH_TSO
from rosetta.coding_loop.store import Run, Why
from rosetta.mcp.backend import LogonFailed, SourceNotFound, UpstreamError, ZosBackendError
from rosetta.mcp.bridge import CallDeadline, _LogonBreakerOpen
from rosetta.zos_jobs.joblog import read_log
from rosetta.zos_jobs.jobstatement import JobStatementError
from rosetta.zos_jobs.session import (
    RECORD_CHARS,
    End,
    JobSession,
    NoSpace,
    NotOurs,
    NotSent,
    ReplyLost,
    SpoolJob,
)
from rosetta.zos_jobs.system import JobSystem, PasswordUnreadable
from rosetta.zos_jobs.templates import Template

TEMPLATE_DIR = Path(__file__).with_name("templates")
_BEGUN, _DONE = "ROSETTA BEGUN @ID@ @NONCE@", "ROSETTA DONE @ID@ @NONCE@"
_CODES = {**{str(code): code for code in RETURN_CODES}, "OTHER": ANOTHER_CODE, "ABEND": None}
_CODE_STEPS = ("AB", "MX", *(f"M{code}" for code in RETURN_CODES))
_READ_MAX_BYTES = 2 * 1024 * 1024  # more than the tracks that a template gives OUT
_CLEAR_PASSES = 20

# What a step of FTP can fail with while nothing was sent, or after: the next look can work.
LINK_ERRORS = (ZosBackendError, ftplib.Error, OSError, EOFError, UnicodeDecodeError)


class NotReady(Exception):
    """The run was not sent. `final`: trying again changes nothing."""

    def __init__(self, why: Why, *, final: bool = False) -> None:
        super().__init__(why.value)
        self.why = why
        self.final = final


class RunJobs:
    """The run jobs of one test system. `system` holds the JOB statement that these jobs get, which can be another one than
    that of the assembly jobs; `jes` says which job entry system reads it."""

    def __init__(self, system: JobSystem, jes: Literal["JES2", "JES3"]) -> None:
        self.system = system
        if jes == "JES3":
            _need_no_restart(system.job_statement.render(system.job_name, "J00A0000"))
        name = "rexx-spool.jcl" if system.results == "spool" else "rexx.jcl"
        self._template = Template(name, (TEMPLATE_DIR / name).read_text(encoding="utf-8"), (_BEGUN, _DONE))
        self.jcl("J00A0000", "0" * 16, WITH_TSO, "X" * 40)  # a configured value that does not fit is an error now

    def jcl(self, run_id: str, secret: str, runner: str, argument: str) -> list[str]:
        """The finished job. Nothing is sent."""
        system = self.system
        member = "%PROGRAM" if runner == WITH_TSO else "PROGRAM"
        return [*system.job_statement.render(system.job_name, run_id), *self._template.render({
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
        self._open: JobSession | None = None

    def close(self) -> None:
        if self._open is not None:
            self._open.close()
            self._open = None

    def _at(self) -> JobSession:
        """The session, a new one after an end that a cut transfer or an unconfirmed setting made."""
        if self._open is not None and not self._open.usable:
            self.close()
        if self._open is None:
            try:
                self._open = JobSession.open(self._system)
            except (LogonFailed, _LogonBreakerOpen, PasswordUnreadable) as exc:
                raise NotReady(Why.LOGON, final=True) from exc
        return self._open

    def _path(self, run_id: str) -> str:
        return f"{self._system.prefix}.{run_id}"

    # Before the job is sent

    def clear(self, ended: frozenset[str], lost: frozenset[str]) -> bool:
        """Delete all that stands under the paths of the runs `ended`: whether nothing is left there. Of the runs `lost` only
        the program and the input go, so that a job that still waits cannot start late; one that runs holds them."""
        prefix = f"{self._system.prefix}."
        for _ in range(_CLEAR_PASSES):
            names, whole = self._at().under(self._system.prefix)
            gone = left = 0
            for name in names:
                run_id, _, rest = name.removeprefix(prefix).partition(".")
                if run_id in ended:
                    deleted = self._at().delete(name)
                    gone, left = gone + deleted, left + (not deleted)
                elif run_id in lost and rest in ("SRC", "IN"):
                    self._at().delete(name)
            if whole and not left:
                return True
            if not gone:
                return False
        return False

    def write(self, run: Run, program: Sequence[str], test_input: Sequence[str]) -> None:
        for kind, lines in (("SRC", list(program)), ("IN", list(test_input))):
            name = f"{self._path(run.id)}.{kind}"
            try:
                self._at().write(name, lines)
            except (NoSpace, ftplib.Error) as exc:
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
        if self._system.results == "spool":
            return self._on_spool(run, program, test_input)
        path = self._path(run.id)
        names, _ = self._at().under(path)
        kinds = {name.removeprefix(f"{path}.") for name in names}
        if "DONE" not in kinds:
            return None
        marks = {kind: self._data_set(run, kind, SAID_LINES_KEPT) for kind in ("DONE", "BEGUN", "RC") if kind in kinds}
        told = _told_by_marks(run, marks["DONE"], marks.get("BEGUN"), [marks["RC"]] if "RC" in marks else [])
        if told.ran not in (Ran.ENDED, Ran.ABNORMAL):
            return told
        if not {"OUT", "SAID"} <= kinds or self._changed(run, kinds, program, test_input):
            return Evidence(Ran.CHANGED)
        return _with(told, output=self._data_set(run, "OUT", OUTPUT_LINES_KEPT), said=self._data_set(run, "SAID", SAID_LINES_KEPT))

    def _on_spool(self, run: Run, program: Sequence[str], test_input: Sequence[str]) -> Evidence | None:
        """Each file is asked for by the step that wrote it: the program under test runs in one step only, so it cannot have
        written the files of the others, whatever name or text it gives to its own."""
        if run.number is None:
            return Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_NUMBER)
        no_output = Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_OUTPUT)
        try:
            job = self._at().spool_job(run.number)
        except NotOurs:
            return no_output
        if job is None or not job.ended:
            return None
        if "JESJCL" not in job.files or not any(run.id in line for line in self._file(job, job.files["JESJCL"])):
            return no_output  # a number alone can be another job's by now

        def written(step: str) -> list[list[str]]:
            return [self._file(job, file, OUTPUT_LINES_KEPT) for file in job.by_step.get((step, "SYSUT2"), ())]

        done, begun = written("FIN"), written("BEGUN")
        steps = read_log((line for name in ("JESMSGLG", "JESYSMSG") if name in job.files
                          for line in self._file(job, job.files[name])), self._system.job_name).steps
        program_step = next((step for step in steps if step.name == "GO"), None)
        if not begun and (program_step is None or (program_step.code, program_step.abend) == (None, None)):
            return Evidence(Ran.NOT_STARTED)  # from data sets this cannot be told: the program could have deleted the sign
        if len(done) != 1 or len(begun) > 1:
            return Evidence(Ran.NOT_KNOWN, unknown=Unknown.RECORDS)
        told = _told_by_marks(run, done[0], begun[0] if begun else None, [file for step in _CODE_STEPS for file in written(step)])
        if told.ran not in (Ran.ENDED, Ran.ABNORMAL):
            return told
        output, said = written("OUTC"), written("SAIDC")
        if len(output) > 1 or len(said) > 1:
            return Evidence(Ran.NOT_KNOWN, unknown=Unknown.RECORDS)
        path = self._path(run.id)
        names, _ = self._at().under(path)
        if self._changed(run, {name.removeprefix(f"{path}.") for name in names}, program, test_input):
            return Evidence(Ran.CHANGED)
        # A file without a line can be missing from the list, so one that is not there has none.
        return _with(told, output=output[0] if output else [], said=(said[0] if said else [])[:SAID_LINES_KEPT],
                     code=program_step.abend if program_step and told.ran is Ran.ABNORMAL else None)

    def drop_output(self, run: Run) -> None:
        """Delete the job's output on the spool, once its evidence is stored. Best effort: nothing reads it again."""
        if self._system.results == "spool" and run.number is not None:
            with contextlib.suppress(NotOurs, *LINK_ERRORS):
                job = self._at().spool_job(run.number)
                if job is not None:
                    self._at().delete_output(job)

    def _changed(self, run: Run, kinds: Iterable[str], program: Sequence[str], test_input: Sequence[str]) -> bool:
        """The run's program or input is not what was written: the program under test may have changed it, or something else."""
        return any(kind not in kinds or self._data_set(run, kind, len(lines) + 1) != list(lines)
                   for kind, lines in (("SRC", program), ("IN", test_input)))

    def _data_set(self, run: Run, kind: str, keep: int) -> list[str]:
        """The first `keep` lines. An error, also "not found" for a name that was just listed, says nothing of the run."""
        try:
            return _first(lambda on_line: self._at().each_line(f"{self._path(run.id)}.{kind}", on_line, _READ_MAX_BYTES), keep)
        except SourceNotFound as exc:
            raise UpstreamError("a data set of the run could not be read") from exc

    def _file(self, job: SpoolJob, file: int, keep: int | None = None) -> list[str]:
        return _first(lambda on_line: self._at().each_line_of_file(job, file, on_line, _READ_MAX_BYTES), keep)


def _first(read: Callable[[Callable[[str], bool]], End], keep: int | None) -> list[str]:
    lines: list[str] = []

    def on_line(line: str) -> bool:
        lines.append(line[:OUTPUT_CHARS])
        return keep is None or len(lines) < keep

    end = read(on_line)
    if end is End.NOT_READ or (end is End.CUT and (keep is None or len(lines) < keep)):
        raise UpstreamError("an output of the run was not read to its end")
    return lines


def _with(told: Evidence, *, output: list[str], said: list[str], code: str | None = None) -> Evidence:
    return Evidence(told.ran, told.return_code, tuple(output), tuple(said), code)


def _told_by_marks(run: Run, done: list[str], begun: list[str] | None, codes: list[list[str]]) -> Evidence:
    """What the job's own steps wrote down. Each line holds the run's secret, and one that is not exactly as it should be
    makes the run one of which nothing is known."""
    records = Evidence(Ran.NOT_KNOWN, unknown=Unknown.RECORDS)
    if done != [f"ROSETTA DONE {run.id} {run.secret}"]:
        return records
    if begun != [f"ROSETTA BEGUN {run.id} {run.secret}"] or len(codes) != 1 or len(codes[0]) != 1:
        return records
    found = re.fullmatch(rf"ROSETTA RC (\w+) {run.id} {run.secret}", codes[0][0])
    if found is None or found[1] not in _CODES:
        return records
    code = _CODES[found[1]]
    return Evidence(Ran.ABNORMAL) if code is None else Evidence(Ran.ENDED, code)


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

