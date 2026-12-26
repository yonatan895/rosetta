"""One run of a program on the test system, as a job of the job library's user (ADR-0028).

The program and the test input are written as new data sets and read back; the job makes the program ready and runs it. All data sets of a
run stand under `<prefix>.<id>`, and the program may make others there. What a run left is read once, given back as `Evidence`, and
deleted before another run starts.

This module knows the job library's `JobConnection` and nothing below it, and no language. How the end of a run is proven is a `Proof`
(`marks.py`).
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace

from rosetta.coding_loop.agreement import ARGUMENT_CHARS_MAX, OUTPUT_CHARS
from rosetta.coding_loop.evidence import Evidence, Ran, Unknown
from rosetta.coding_loop.frame import OWN_STEPS, went_well
from rosetta.coding_loop.language import Language
from rosetta.coding_loop.marks import DataSetMarks, Proof, SpoolMarks
from rosetta.coding_loop.store import Run, Why
from rosetta.mcp.backend import LogonFailed, SourceNotFound, UpstreamError
from rosetta.mcp.bridge import CallDeadline, _LogonBreakerOpen
from rosetta.zos_jobs.connection import (
    LINK_ERRORS,
    RECORD_CHARS,
    DeletionAsked,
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
from rosetta.zos_jobs.reports import Reason, Refused
from rosetta.zos_jobs.system import JobSystem
from rosetta.zos_jobs.templates import TemplateError

_READ_MAX_BYTES = 2 * 1024 * 1024  # more than the tracks that a template gives OUT
_CLEAR_PASSES = 20
_FIND_S = 30.0  # a run whose job is not found ends the task, so it is worth a wait; a look at what it left follows in the same session
_NO_SESSION = "no session of the jobs' user was free"
_NOT_CARRIED = ("The program was not run. It stands in the text of its job, and that goes to this system in {text} only. {wrong} Leave such "
                "characters out of comments. Write NE or \\= for \N{NOT SIGN}=, and hexadecimal constants in data.")


class TooLong(UpstreamError):
    """A file is longer than what is read of one, and another look would find the same."""


class NotShown(UpstreamError):
    """The system answers, and does not let a file of the job's output be read that it lists."""


@dataclass(frozen=True, slots=True)
class Trial:
    """What a run is to run: a program in its language, with the input and the argument of one test."""

    language: Language
    program: tuple[str, ...]
    start: str  # as the language judged it from the program
    input: tuple[str, ...] = ()
    argument: str = ""


class NotReady(Exception):
    """The run was not sent. `final`: trying again changes nothing."""

    def __init__(self, why: Why, *, final: bool = False) -> None:
        super().__init__(why.value)
        self.why = why
        self.final = final


class RunJobs:
    """The run jobs of one test system, over connections that `connect` opens, for programs in these `languages`. The runs have a `prefix`
    of their own. `sysname` is the name that the system has for itself, by which each job finds out whether it is there. `paths` are the
    settings that a language needs besides (`PATHS` of `zos_jobs/form.py`), and each stands under its name in capitals in a job.
    `JobStatementError` for a JOB statement that could run a program twice or lose its result."""

    def __init__(self, system: JobSystem, connect: Callable[[JobSystem], JobConnection], prefix: str, sysname: str,
                 languages: Sequence[Language], proof: Proof | None = None, paths: Mapping[str, str] | None = None) -> None:
        self.system = system
        self.connect = connect
        self.prefix = prefix
        self.sysname = sysname
        self.paths = {name.upper(): path for name, path in (paths or {}).items()}
        self.languages = {one.name: one for one in languages}
        self.proof: Proof = proof or (SpoolMarks() if system.results == "spool" else DataSetMarks())
        system.job_statement.require_one_run(spool=system.results == "spool")
        for one in languages:  # a configured value that does not fit is an error now, and so is a language that would drop what was agreed
            argument = "X" * ARGUMENT_CHARS_MAX
            if not any(argument in line for line in self.jcl("J00A0000", "0" * 16, Trial(one, one.copies, one.start(one.copies), argument=argument))):
                raise TemplateError(f"the job of {one.name} does not hold the argument of a test")

    def jcl(self, run_id: str, secret: str, trial: Trial) -> list[str]:
        """The finished job. Nothing is sent."""
        system, language = self.system, trial.language
        program, parameter = language.call(trial.start, trial.argument)
        steps = self.proof.frame.around(language).render({
            "ID": run_id, "NONCE": secret, "SYSNAME": self.sysname, "WORK": self.prefix, "VOL": system.volume, "PGM": program,
            "PARM": parameter, "ARGUMENT": trial.argument, "START": trial.start, **self.paths, **went_well(language.makes),
            "MACLIBS": system.macro_libraries, "STEPLIBS": system.step_libraries})
        return [*system.job_statement.render(system.job_name(run_id), run_id),
                *(line for one in steps for line in (trial.program if one == OWN_STEPS else (one,)))]

    @contextlib.contextmanager
    def session(self, within_s: float) -> Iterator[RunSession]:
        """A session with the system for at most `within_s`. It logs on at its first use, and over z/OSMF again when its token has ended."""
        with CallDeadline(time.monotonic() + within_s).running():
            session = RunSession(self)
            try:
                yield session
            except Refused as exc:
                if exc.reason is Reason.NO_SESSION:
                    raise UpstreamError(_NO_SESSION) from exc
                raise NotReady(Why.LOGON, final=True) from exc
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
                raise UpstreamError(_NO_SESSION) from exc
        return self._open

    def path(self, run_id: str) -> str:
        return f"{self._jobs.prefix}.{run_id}"

    # Before the job is sent

    def fault(self, trial: Trial) -> str | None:
        """What this connection cannot send of a program that stands in its job, in words for the model and the user."""
        if OWN_STEPS not in trial.language.steps:
            return None
        text = self._at().job_text
        wrong = [f"Line {number}: {char} (U+{ord(char):04X})." for number, line in enumerate(trial.program, 1)
                 if (char := next((one for one in line if not one.encode(text, "ignore")), None))]
        return _NOT_CARRIED.format(text=text, wrong=" ".join(wrong[:5])) if wrong else None

    def clear(self, run: Run) -> tuple[tuple[str, ...], bool]:
        """Delete what stands under the path of one run. What is still there, and whether that is all of it. The program and the input go
        first: a job that waits or is started again then finds nothing to run. While one that is not known to have ended holds one of
        them, nothing else of it is touched."""
        path = self.path(run.id)
        first = (f"{path}.SRC", f"{path}.IN")
        names: list[str] = []
        for _ in range(_CLEAR_PASSES):
            found, whole = self._at().under(path)
            names = [name for name in found if name in first and not self._at().delete(name)]
            rest = [name for name in found if name not in first]
            if run.over or (whole and not names):
                rest = [name for name in rest if not self._at().delete(name)]
            names += rest
            if whole or len(names) == len(found):
                return tuple(names), whole
        return tuple(names), False

    def write(self, run: Run, trial: Trial) -> None:
        for kind, lines in (("SRC", list(trial.program)), ("IN", list(trial.input))):
            name = f"{self.path(run.id)}.{kind}"
            try:
                self._at().write(name, lines)
            except (NoSpace, NotStored) as exc:
                raise NotReady(Why.NOT_WRITTEN) from exc
            except NotSent as exc:
                raise NotReady(Why.NOT_WRITTEN if exc.reply else Why.NO_CONNECTION) from exc
            if self._at().read(name, len(lines) * (RECORD_CHARS + 2) + 1024) != lines:
                raise NotReady(Why.NOT_WRITTEN)

    def submit(self, run: Run, trial: Trial) -> str | None:
        """Send the job, once. Its number, or None without a confirmation: then it may run. `NotSent` when the server has
        nothing of it."""
        jcl = self._jobs.jcl(run.id, run.secret, trial)
        at = self._at()
        try:
            return at.submit(jcl)
        except ReplyLost:
            return None
        finally:
            at.back_to_data_sets()

    # Afterwards

    def find(self, run: Run) -> str | None:
        """The number of its job, where no confirmation came. None is "not known"."""
        return self._at().find(self.job_name(run), run.id, _FIND_S)

    def look(self, run: Run, trial: Trial) -> Evidence | None:
        """What the run left, or None while no end of its job is seen."""
        try:
            return self._jobs.proof.look(self, run, trial)
        except TooLong:
            return Evidence(Ran.NOT_KNOWN, unknown=Unknown.TOO_LONG)

    def ended(self, run: Run) -> bool:
        return self._jobs.proof.ended(self, run)

    def drop(self, run: Run) -> None:
        """Best effort: nothing reads it again."""
        with contextlib.suppress(NotOurs, *LINK_ERRORS):
            self._jobs.proof.drop(self, run)

    # What a proof reads

    @property
    def sysname(self) -> str:
        return self._jobs.sysname

    def job_name(self, run: Run) -> str:
        return self._system.job_name(run.id)

    def kinds(self, run: Run) -> set[str]:
        """The last parts of the names of the data sets under the run's path."""
        path = self.path(run.id)
        names, _ = self._at().under(path)
        return {name.removeprefix(f"{path}.") for name in names}

    def changed(self, run: Run, kinds: AbstractSet[str], trial: Trial) -> bool:
        """The run's program or input is not what was written: the program under test may have changed it, or something else."""
        return any(kind not in kinds or self.data_set(run, kind, len(lines) + 1) != list(lines)
                   for kind, lines in (("SRC", trial.program), ("IN", trial.input)))

    def data_set(self, run: Run, kind: str, keep: int) -> list[str]:
        """The first `keep` lines. An error, also "not found" for a name that was just listed, says nothing of the run."""
        return _first(lambda on_line: self._each_line(run, kind, on_line), keep)

    def all_of(self, run: Run, kind: str) -> tuple[list[str], bool]:
        """Every line with all its columns, and whether these are all lines: of a longer data set only the first 2 MB are read."""
        lines: list[str] = []

        def on_line(line: str) -> bool:
            lines.append(line)
            return True

        end = self._each_line(run, kind, on_line)
        if end is End.NOT_READ:
            raise UpstreamError("a data set of the run was not read to its end")
        return lines, end is End.WHOLE

    def _each_line(self, run: Run, kind: str, on_line: Callable[[str], bool]) -> End:
        try:
            return self._at().each_line(f"{self.path(run.id)}.{kind}", on_line, _READ_MAX_BYTES)
        except SourceNotFound as exc:
            raise UpstreamError("a data set of the run could not be read") from exc

    def job(self, run: Run) -> SpoolJob | None:
        """Raises `NotOurs`."""
        return None if run.number is None else self._at().spool_job(run.number, self.job_name(run))

    def job_file(self, job: SpoolJob, file: int, keep: int | None = None) -> list[str]:
        """The first `keep` lines of one output file, by its number, or all."""
        only = replace(job, files={"": file})
        try:
            return _first(lambda on_line: self._at().each_spool_line(only, "", on_line, _READ_MAX_BYTES), keep)
        except SourceNotFound as exc:
            raise NotShown("a file of the job's output could not be read") from exc

    def printed(self, job: SpoolJob, file: int, keep: int) -> list[str]:
        """`job_file` of one that only adds to a finding. Where the system answers and this file still cannot be read, a line says so, and
        the rest of the finding stands."""
        try:
            return self.job_file(job, file, keep)
        except LINK_ERRORS:
            self._at().under(self._jobs.prefix)  # an error here is the connection's: then all of it is looked at again
            return ["(this file could not be read)"]

    def delete_output(self, job: SpoolJob) -> None:
        with contextlib.suppress(DeletionAsked):  # nothing here waits for it
            self._at().delete_output(job)


def _first(read: Callable[[Callable[[str], bool]], End], keep: int | None) -> list[str]:
    lines: list[str] = []

    def on_line(line: str) -> bool:
        lines.append(line[:OUTPUT_CHARS])
        return keep is None or len(lines) < keep

    end = read(on_line)
    if end is End.NOT_READ:
        raise UpstreamError("an output of the run was not read to its end")
    if end is End.CUT and (keep is None or len(lines) < keep):
        raise TooLong("an output of the run is too long")
    return lines
