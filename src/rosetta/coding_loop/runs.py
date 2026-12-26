"""One run of a program on the test system, as a job of the job library's user (ADR-0028).

The program and the test input are written as new data sets and read back; the job makes the program ready and runs it. All data sets of a
run stand under `<prefix>.<id>`, and the program may make others there. What a run left is read once, given back as `Evidence`, and
deleted before another run starts.

This module knows the job library's `JobConnection` and nothing below it, and no language. How the end of a run is proven is a `Proof`
(`marks.py`).
"""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from typing import Any, cast

from rosetta.coding_loop.agreement import ARGUMENT_CHARS_MAX, OUTPUT_CHARS
from rosetta.coding_loop.evidence import Evidence, Ran, Unknown
from rosetta.coding_loop.frame import ONE, OWN_STEPS, File, went_well
from rosetta.coding_loop.language import Language
from rosetta.coding_loop.marks import DataSetMarks, Proof, SpoolMarks, files_of_the_job
from rosetta.coding_loop.store import Run, Why
from rosetta.mcp.backend import LogonFailed, SourceNotFound, Timeout, UpstreamError
from rosetta.mcp.bridge import CallDeadline, _LogonBreakerOpen
from rosetta.zos_jobs.connection import (
    LINK_ERRORS,
    RECORD_CHARS,
    DeletionAsked,
    End,
    JobConnection,
    NoSession,
    NoSpace,
    NotDone,
    NotOurs,
    NotSent,
    NotStored,
    ReplyLost,
    Said,
    SpoolJob,
)
from rosetta.zos_jobs.reports import Reason, Refused
from rosetta.zos_jobs.system import JobSystem
from rosetta.zos_jobs.templates import TemplateError

_READ_MAX_BYTES = 2 * 1024 * 1024  # more than the tracks that a template gives OUT
_CLEAR_PASSES = 20
_FIND_S = 30.0  # a run whose job is not found ends the task, so it is worth a wait; a look at what it left follows in the same session
_LONGER = "\N{HORIZONTAL ELLIPSIS}"  # behind the part that is read of a longer record. No agreed output can hold it, so such a record never passes
_NO_SESSION = "no session of the jobs' user was free"
STORED_RE = re.compile("SRC[1-9]?|IN")  # the last parts of the names of what is written before the job is sent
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
    name: str = ONE
    others: tuple[File, ...] = ()  # what the program can start. They are made ready before it, in this order

    @property
    def files(self) -> tuple[File, ...]:
        """All files, the one that is started as the last. The name of an only one is not needed, and stands nowhere."""
        return (*self.others, File(self.name if self.others else ONE, self.language, self.program))

    @property
    def stored(self) -> dict[str, tuple[str, ...]]:
        """What is written before the job is sent, in this order, by the last part of its name. The input comes last: without it no job was sent."""
        programs = {f"SRC{n if self.others else ''}": one.program for n, one in enumerate(self.files, 1)}
        return programs | {"IN": self.input}


@dataclass(frozen=True, slots=True)
class Listed:
    """The jobs of one run on the system."""

    going: list[SpoolJob]  # they wait or run. Such a job does not show whose it is, so its name counts
    ended: list[SpoolJob]
    cut: list[SpoolJob]  # ended, and the last step does not stand in it: a connection broke while it was sent, or the site lets JES show no steps
    whole: bool  # the system says that there are no others


class OtherRun(Exception):
    """A job with this id was sent with other files, or another input."""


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
        system, layout, name = self.system, self.proof.frame.layout(trial.files), trial.files[-1].name
        program, parameter = trial.language.call(trial.start, trial.argument)
        if program == ONE:
            program = name
        else:
            parameter = re.sub(rf"\A(%?){ONE}\b", rf"\g<1>{name}", parameter)
        steps = layout.template.render({
            "ID": run_id, "NONCE": secret, "SYSNAME": self.sysname, "WORK": self.prefix, "VOL": system.volume, "PGM": program,
            "PARM": parameter, "ARGUMENT": trial.argument, "START": trial.start, **self.paths, **went_well(layout.makes),
            "MACLIBS": system.macro_libraries, "STEPLIBS": system.step_libraries})
        return [*system.job_statement.render(system.job_name(run_id), run_id),
                *(line for one in steps for line in (trial.program if one == OWN_STEPS else (one,)))]

    @contextlib.contextmanager
    def session(self, within_s: float, *, counted: bool = False) -> Iterator[RunSession]:
        """A session with the system for at most `within_s`. It logs on at its first use, and over z/OSMF again when its token has ended. `counted`:
        whoever asks counts what the system refuses, so that is `NotDone` and no failure of the line."""
        with CallDeadline(time.monotonic() + within_s).running():
            session = RunSession(self, counted=counted)
            try:
                yield session
            except Refused as exc:
                if exc.reason is Reason.NO_SESSION:
                    raise UpstreamError(_NO_SESSION) from exc
                raise NotReady(Why.LOGON, final=True) from exc
            finally:
                session.close()


class _Counted:
    """A connection of which every operation, also one that is new, says what the system refused: it raises `NotDone`. A deletion comes back with
    False and is only noted, because the next one is still worth a try; not after "not authorized", which is asked for once. A refused list is no
    empty one."""

    def __init__(self, connection: JobConnection, refused: dict[str, Said]) -> None:
        self._connection, self._refused, self.last = connection, refused, ""

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._connection, name)
        if name in ("said", "back_to_data_sets", "close") or not callable(found):
            return found

        def asked(*args: Any, **more: Any) -> Any:
            fault, result, said = None, False, self._refused.get(name)
            self.last = name
            if said is not Said.NOT_AUTHORIZED:
                try:
                    result = found(*args, **more)
                except (NotSent, NoSpace, ReplyLost, *LINK_ERRORS) as exc:
                    fault = exc
                said = self._connection.said(fault) if fault or result in (None, False, ((), True)) else None
            if said in (Said.NOT_AUTHORIZED, Said.NO_SPACE, Said.REFUSED):
                self._refused[name] = said
                if fault or name not in ("delete", "delete_output"):
                    raise NotDone(name, said) from fault
            if fault:
                raise fault
            return result
        return asked


class RunSession:
    def __init__(self, jobs: RunJobs, *, counted: bool = False) -> None:
        self._jobs = jobs
        self._system = jobs.system
        self._counted = counted
        self._open: JobConnection | None = None
        self.refused: dict[str, Said] = {}  # by the name of the operation, when this is counted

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
            if self._counted:
                self._open = cast(JobConnection, _Counted(self._open, self.refused))
        return self._open

    def not_done(self, exc: Exception) -> NotDone | None:
        """What the system answered to the last request, when an answer and no broken line is behind this error of a counted session."""
        if isinstance(exc, NotDone) or not isinstance(self._open, _Counted):
            return None
        said = self._open.said(exc)
        return NotDone(self._open.last, said if said is Said.IN_USE else Said.REFUSED) if said else None

    def path(self, run_id: str) -> str:
        return f"{self._jobs.prefix}.{run_id}"

    def under(self, run_id: str | None = None) -> tuple[Sequence[str], bool]:
        """The data sets of one run, or of all, and whether these are all."""
        return self._at().under(self._jobs.prefix if run_id is None else self.path(run_id))

    # Before the job is sent

    def fault(self, trial: Trial) -> str | None:
        """What this connection cannot send of a program that stands in its job, in words for the model and the user."""
        if OWN_STEPS not in trial.language.steps:
            return None
        text = self._at().job_text
        wrong = [f"Line {number}: {char} (U+{ord(char):04X})." for number, line in enumerate(trial.program, 1)
                 if (char := next((one for one in line if not one.encode(text, "ignore")), None))]
        return _NOT_CARRIED.format(text=text, wrong=" ".join(wrong[:5])) if wrong else None

    def clear(self, run: Run, *, stored_only: bool = False) -> tuple[tuple[str, ...], bool]:
        """Delete what stands under the path of one run. What is still there, and whether that is all of it. The program and the input go
        first: a job that waits or is started again then finds nothing to run. While one that is not known to have ended holds one of
        them, nothing else of it is touched. `stored_only`: nothing else at all, because what a job made keeps a second one out."""
        first = re.compile(rf"{re.escape(self.path(run.id))}\.(?:{STORED_RE.pattern})")
        names: list[str] = []
        for _ in range(_CLEAR_PASSES):
            found, whole = self.under(run.id)
            if stored_only:
                found = [name for name in found if first.fullmatch(name)]
            names = [name for name in found if first.fullmatch(name) and not self._at().delete(name)]
            rest = [name for name in found if not first.fullmatch(name)]
            if run.over or (whole and not names):
                rest = [name for name in rest if not self._at().delete(name)]
            names += rest
            if whole or len(names) == len(found):
                return tuple(names), whole
        return tuple(names), False

    def write(self, run: Run, trial: Trial) -> None:
        for kind, lines in trial.stored.items():
            name = f"{self.path(run.id)}.{kind}"
            try:
                self._at().write(name, list(lines))
            except (NoSpace, NotStored) as exc:
                raise NotReady(Why.NOT_WRITTEN) from exc
            except NotSent as exc:
                raise NotReady(Why.NOT_WRITTEN if exc.reply else Why.NO_CONNECTION) from exc
            if self._at().read(name, len(lines) * (RECORD_CHARS + 2) + 1024) != list(lines):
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
        """The last parts of the names of the data sets under the run's path. A part of them is an error: one that is missing says something."""
        names, whole = self.under(run.id)
        if not whole:
            raise UpstreamError("the list of a run's data sets was cut")
        return {name.removeprefix(f"{self.path(run.id)}.") for name in names}

    def changed(self, run: Run, kinds: AbstractSet[str], trial: Trial) -> bool:
        """A program of the run or its input is not what was written: the program under test may have changed it, or something else."""
        return any(kind not in kinds or self.data_set(run, kind, len(lines) + 1) != list(lines) for kind, lines in trial.stored.items())

    def data_set(self, run: Run, kind: str, keep: int) -> list[str]:
        """The first `keep` lines. An error, also "not found" for a name that was just listed, says nothing of the run."""
        return _first(lambda on_line: self._each_line(run, kind, on_line), keep)

    def all_of(self, run: Run, kind: str) -> tuple[list[str], bool]:
        """Every line with all its columns, and whether these are all lines: of a longer data set only the first 2 MB are read."""
        return _all(lambda on_line: self._each_line(run, kind, on_line))

    def _each_line(self, run: Run, kind: str, on_line: Callable[[str], bool]) -> End:
        try:
            return self._at().each_line(f"{self.path(run.id)}.{kind}", on_line, _READ_MAX_BYTES)
        except SourceNotFound as exc:
            raise UpstreamError("a data set of the run could not be read") from exc

    def job(self, run: Run) -> SpoolJob | None:
        """Raises `NotOurs`."""
        return None if run.number is None else self._at().spool_job(run.number, self.job_name(run))

    def jobs(self, run: Run) -> Listed:
        """The jobs of a run that the system lists. `OtherRun`."""
        numbers, whole = self._at().named(self.job_name(run))
        listed = Listed([], [], [], whole)
        last = re.compile(rf"//{self._jobs.proof.frame.last} +EXEC\b")
        for number in dict.fromkeys(filter(None, (run.number, *numbers))):
            with contextlib.suppress(NotOurs):
                if (job := self.job(replace(run, number=number))) is None:
                    continue
                if not job.ended:
                    listed.going.append(job)
                    continue
                jcl = self.jcl(job)
                if not jcl and not job.whole:
                    raise NotShown("it is not known whose job this is")
                self.same(run, jcl)
                if any(run.id in line for line in jcl):
                    (listed.ended if any(map(last.search, jcl)) else listed.cut).append(job)
        return listed

    def jcl(self, job: SpoolJob) -> list[str]:
        """The statements of a job that ended. They hold the id of its run."""
        return [line for file in files_of_the_job(job, "JESJCL") for line in self.job_file(job, file)]

    def same(self, run: Run, lines: Sequence[str]) -> None:
        """`OtherRun` where another random number stands behind the run's id: that number is made of all that is to be run."""
        sent = {found[1] for line in lines if (found := re.search(rf"\b{run.id} ([0-9A-F]{{16}})\b", line))}
        if sent and run.secret not in ("", *sent):
            raise OtherRun

    def job_file(self, job: SpoolJob, file: int, keep: int | None = None) -> list[str]:
        """The first `keep` lines of one output file, by its number, or all."""
        return _first(lambda on_line: self._each_spool_line(job, file, on_line), keep)

    def all_of_file(self, job: SpoolJob, file: int) -> tuple[list[str], bool]:
        """`all_of` one output file."""
        return _all(lambda on_line: self._each_spool_line(job, file, on_line))

    def _each_spool_line(self, job: SpoolJob, file: int, on_line: Callable[[str], bool]) -> End:
        try:
            return self._at().each_spool_line(replace(job, files={"": file}), "", on_line, _READ_MAX_BYTES)
        except SourceNotFound as exc:
            raise NotShown("a file of the job's output could not be read") from exc

    def printed(self, job: SpoolJob, file: int, keep: int) -> list[str]:
        """`job_file` of one that only adds to a finding. Where the system answers and this file still cannot be read, a line says so, and
        the rest of the finding stands."""
        try:
            return self.job_file(job, file, keep)
        except LINK_ERRORS as exc:
            if isinstance(exc, NotDone) and exc.said is Said.NOT_AUTHORIZED:
                raise
            self._at().under(self._jobs.prefix)  # an error here is the connection's: then all of it is looked at again
            return ["(this file could not be read)"]

    def delete_output(self, job: SpoolJob) -> bool:
        """False: the system refused it."""
        with contextlib.suppress(DeletionAsked):  # nothing here waits for it
            return self._at().delete_output(job)
        return True


def _in_time(end: End) -> End:
    """How a read ended. One whose time was over is a silence and no answer of the system."""
    if end is End.NOT_READ:
        raise Timeout("an output of the run was not read to its end")
    return end


def _all(read: Callable[[Callable[[str], bool]], End]) -> tuple[list[str], bool]:
    lines: list[str] = []

    def on_line(line: str) -> bool:
        lines.append(line)
        return True

    end = _in_time(read(on_line))
    return lines, end is End.WHOLE


def _first(read: Callable[[Callable[[str], bool]], End], keep: int | None) -> list[str]:
    lines: list[str] = []

    def on_line(line: str) -> bool:
        lines.append(line if len(line) <= OUTPUT_CHARS else line[:OUTPUT_CHARS] + _LONGER)
        return keep is None or len(lines) < keep

    end = _in_time(read(on_line))
    if end is End.CUT and (keep is None or len(lines) < keep):
        raise TooLong("an output of the run is too long")
    return lines
