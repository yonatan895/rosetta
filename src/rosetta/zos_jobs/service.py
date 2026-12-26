"""The life of one job on a test system (ADR-0027): write the source, read it back, submit a fixed template behind the
site's JOB statement, wait for the job's end, read what it left.

There is no list of jobs here. A job's id holds the time it was made and what the job is for, its data sets are on
z/OS under a name that holds the day, and the finished record is the job's own last step, so an id alone finds a job again after a restart. Where
the results are on the spool, one more data set has the job's number as its last qualifier.
A job is submitted at most once for an id, and nothing here submits again after a lost reply: that is said instead.
"""

from __future__ import annotations

import contextlib
import re
import secrets
import string
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from rosetta.mcp.backend import (
    LogonFailed,
    SourceNotFound,
    TlsError,
    ZosBackendError,
)
from rosetta.mcp.bridge import CallDeadline, _LogonBreakerOpen, current_call_deadline
from rosetta.zos_jobs import ipcs
from rosetta.zos_jobs.connection import (
    LINK_ERRORS,
    RECORD_CHARS,
    SOURCE_LINES_MAX,
    DeletionAsked,
    InUse,
    JobConnection,
    NoCatalog,
    NoSession,
    NoSpace,
    NotOurs,
    NotSent,
    NotStored,
    ReplyLost,
    SpoolJob,
    log,
)
from rosetta.zos_jobs.form import library_name, module_name
from rosetta.zos_jobs.reports import (
    DeleteReport,
    JobList,
    JobReport,
    JobRow,
    Kind,
    Part,
    PartReport,
    Reason,
    Refused,
    SelfTest,
    Stage,
    State,
)
from rosetta.zos_jobs.results import (
    MADE,
    DataSetOutput,
    Output,
    SpoolOutput,
    dump_page,
    outcome,
    page,
    whole,
)
from rosetta.zos_jobs.system import JobSystem
from rosetta.zos_jobs.templates import FINISHED, RETURN_CODE_0, TEMPLATE_DIR, JobTemplate
from rosetta.zos_names import batch_job_number

# One caller at a time writes and submits, which takes a few seconds; nobody waits while another one's job runs.
BUSY_WAIT_S = 20.0
POLL_S = 1.0
# The wait for the finished record ends this long before the call does, so that the call still ends its session.
_WAIT_RESERVE_S = 1.0
LOST_AFTER = timedelta(minutes=30)
KEEP_FOR = timedelta(days=1)
# Data sets a call for a job deletes before its own work; `clean` has no such limit.
CLEAN_PER_CALL = 25
MACRO_LIBRARIES_MAX = 20

_BASE36 = string.digits + string.ascii_uppercase
# The second character of an id is a digit, which the name of a job seldom has there: a slot this long makes 360 a day, 00 to 9Z.
_SLOT = timedelta(minutes=4)
_ID_RE = re.compile(r"J([0-9][0-9A-Z])[A-Z][0-9A-Z]{4}")
# The letter in the middle of an id says what the job is for. A letter, so that no id reads as a job number, J and seven digits.
_LETTER: dict[Kind, str] = {"assemble": "A", "disassemble": "D", "dump": "T"}
_TEST_LETTER = "S"
# The data sets each template makes, besides the finished record.
_MADE: dict[Kind, tuple[str, ...]] = {"assemble": ("SRC", "LIST", "MSGS"), "disassemble": ("SRC", "LIST", "DSM", "OK"),
                                      "dump": ("SRC", "LIST", "MSGS")}
_KEPT_RE = re.compile(
    rf"\.D([0-9]{{5}})\.({_ID_RE.pattern})\.(SRC|LIST|MSGS|DSM|OK|DONE|JOB[0-9]{{5}}|J[0-9]{{7}})")
# The output file that the self-test's job writes.
_TEST_OUTPUT = "SYSUT2"
# What no further look within the same call changes.
_SETTLED = frozenset({Reason.TOO_LONG, Reason.NOT_OURS, Reason.NO_NUMBER, Reason.NO_KIND})
_MAYBE_INCOMPLETE = "There is no sign that the disassembler ended with return code 0, so this source may be incomplete."
# SETAF and SETCF call a program while the source is assembled.
_CALLS_PROGRAM_RE = re.compile(r"(?!\.?\*)\S*\s+(SETAF|SETCF)(?:\s|\Z)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _Kept:
    day: str
    job_id: str
    kinds: tuple[str, ...]
    found: str | None = None  # the job's number where no data set keeps it and the connection found the job by its name

    @property
    def number(self) -> str | None:
        """The job's number, where a data set keeps it or the job was found."""
        return next((kind for kind in self.kinds if batch_job_number(kind) is not None), self.found)

    def in_order(self) -> list[str]:
        """The kinds in the order they are deleted in. The source first: a job without it is being deleted, and nothing is told
        from what is left of it. The number last: it leads to the output on the spool."""
        return sorted(self.kinds, key=lambda kind: (kind != "SRC") + (kind == self.number))


def check_source(source: str) -> list[str]:
    """The records of a source, or a refusal with the number of the first line that cannot be one. A line is never
    cut and a character never replaced."""
    lines = [line.rstrip(" ") for line in source.replace("\r\n", "\n").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    if not lines:
        raise Refused(Reason.EMPTY)
    if len(lines) > SOURCE_LINES_MAX:
        raise Refused(Reason.TOO_MANY_LINES)
    for number, line in enumerate(lines, 1):
        # The code pages offered hold the characters of ISO 8859-1; a control character, a tab too, is no text.
        if any(ord(char) > 0xFF or ord(char) < 0x20 or 0x7F <= ord(char) < 0xA0 for char in line):
            raise Refused(Reason.CHARACTER, number)
        if len(line) > RECORD_CHARS:
            raise Refused(Reason.LINE_TOO_LONG, number)
    return lines


def _made_at(day: str, job_id: str) -> datetime | None:
    """When an id was made, at the latest; None when the two are no day and id of ours."""
    found = _ID_RE.fullmatch(job_id)
    if not found:
        return None
    try:
        return datetime.strptime(day, "%y%j").replace(tzinfo=UTC) + (int(found[1], 36) + 1) * _SLOT
    except ValueError:
        return None


def _new_id(now: datetime, letter: str) -> str:
    slot = (now.hour * 60 + now.minute) // 4
    return f"J{_BASE36[slot // 36]}{_BASE36[slot % 36]}{letter}{''.join(secrets.choice(_BASE36) for _ in range(4))}"


@dataclass(slots=True)
class _Known:
    """What is known of the job a call sends, kept where an exception does not take it away."""

    report: JobReport | None = None


@dataclass(slots=True)
class _Testing:
    """How far the self-test came, kept where an exception does not take it away."""

    done: list[Stage] = field(default_factory=list)
    job: str | None = None
    remarks: list[Reason] = field(default_factory=list)


class JobService:
    """The jobs of one test system. Build one for each system; thread-safe. Every call ends within the time its
    caller gives, and raises nothing for a failure of the system, the network or the logon: the report says it."""

    def __init__(self, system: JobSystem, connect: Callable[[JobSystem], JobConnection], *, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._system = system
        self._connect = connect
        self._now = now
        self._one_job = threading.Lock()
        self._delete_refused = False  # told once
        # Nobody reads a job while it is deleted, and nobody deletes one that is read.
        self._use = threading.Lock()
        self._readers: Counter[str] = Counter()
        self._deleting: set[str] = set()
        spool = system.results == "spool"
        route = "-spool" if spool else ""
        self._templates: dict[str, JobTemplate] = {
            "assemble": JobTemplate.read(TEMPLATE_DIR / f"assemble{route}.jcl"),
            "disassemble": JobTemplate.read(TEMPLATE_DIR / f"disassemble{route}.jcl",
                                         (FINISHED,) if spool else (FINISHED, RETURN_CODE_0)),
            "self-test": JobTemplate.read(TEMPLATE_DIR / "self-test.jcl"),
        }
        if system.dumps is not None:
            self._templates["dump"] = JobTemplate.read(TEMPLATE_DIR / f"dump{route}.jcl")
        # A configured value that does not fit is an error now, not at the first job.
        longest = "A2345678." * 4 + "A2345678"
        for template in self._templates:
            self._jcl(template, "26001", "J00A0000", {"MACLIBS": (longest,), "LIBRARY": longest}, ipcs.look(longest))

    @property
    def name(self) -> str:
        return self._system.name

    @property
    def reads_dumps(self) -> bool:
        return self._system.dumps is not None

    def _kind(self, job_id: str) -> Kind | None:
        """What a job was for, whatever this system runs now; None for the self-test and for a kind that this release does not know.
        Its JCL on the spool cannot say: MSGLEVEL can leave the steps out there."""
        return next((kind for kind, letter in _LETTER.items() if letter == job_id[3:4]), None)

    def jcl(self, kind: Kind, *, library: str | None = None, macro_libraries: Sequence[str] | None = None) -> list[str]:
        """The finished job as it would be submitted now, with an example id. Nothing is sent. `ValueError` for a name
        that is none, and for a kind that this system has not."""
        if kind not in self._templates:
            raise ValueError("this system runs no such job")
        dsn = library_name("EXAMPLE.LOAD" if library is None else library)
        try:
            if dsn is None:
                raise Refused(Reason.BAD_NAME)
            names: dict[str, str | tuple[str, ...]] = {
                "MACLIBS": self._macro_libraries(macro_libraries), "LIBRARY": dsn}
        except Refused as exc:
            raise ValueError("one of the names is not a valid z/OS name") from exc
        return self._jcl(kind, self._now().strftime("%y%j"), f"J00{_LETTER[kind]}0000", names, ipcs.look("EXAMPLE.DUMP"))

    def assemble(self, source: str, *, within_s: float, macro_libraries: Sequence[str] | None = None) -> JobReport:
        """Assemble `source`. `macro_libraries` replaces the system's default ones, in the caller's order."""
        try:
            lines = check_source(source)
            libraries = self._macro_libraries(macro_libraries)
        except Refused as refusal:
            return self._refusal(refusal)
        notes = tuple(
            f"Line {number} uses {found[1].upper()}, which calls a program while the source is assembled."
            for number, line in enumerate(lines, 1) if (found := _CALLS_PROGRAM_RE.match(line)))
        return self._run("assemble", lines, {"MACLIBS": libraries}, notes, within_s)

    def disassemble(self, library: str, module: str, section: str | None = None, *, within_s: float) -> JobReport:
        """Disassemble one control section of a module, the first one when none is named."""
        dsn, name = library_name(library), module_name(module)
        csect = module_name(section) if section else ""
        if dsn is None or name is None or csect is None:
            return self._refusal(Refused(Reason.BAD_NAME))
        return self._run("disassemble", [f"{name} {csect}".rstrip()], {"LIBRARY": dsn}, (), within_s)

    def dump(self, name: str, section: str | None = None, *, address: str | None = None, asid: str | None = None, length: int | None = None,
             within_s: float) -> JobReport:
        """Let IPCS read a dump: a first look, or one report of `ipcs.SECTIONS` (ADR-0032). `ValueError` where no dump is read."""
        if not self.reads_dumps:
            raise ValueError("this system reads no dumps")
        try:
            look = ipcs.look(name, section, address, asid, length)
        except Refused as refusal:
            return replace(self._refusal(refusal), kind="dump")
        return replace(self._run("dump", [look.record()], {}, (), within_s, look), kind="dump")

    def _macro_libraries(self, named: Sequence[str] | None) -> tuple[str, ...]:
        named = self._system.macro_libraries if named is None else named
        libraries = tuple(name for name in map(library_name, named) if name)
        if len(libraries) != len(named) or len(named) > MACRO_LIBRARIES_MAX:
            raise Refused(Reason.BAD_NAME)
        return libraries

    def result(self, job_id: str, *, within_s: float) -> JobReport:
        """What a job left behind, looked at once. It needs the id only, and changes nothing."""
        deadline = CallDeadline(time.monotonic() + within_s)
        wanted = job_id.strip().upper()
        try:
            with deadline.running(), self._reading(wanted), self._session() as session:
                kept = self._find(session, wanted)
                return self._read(session, kept, JobReport(
                    State.ACCEPTED, self._system.name, "yes" if kept.number else "unknown", kept.job_id, kept.number))
        except Refused as refusal:
            return self._refusal(refusal)
        except LINK_ERRORS as exc:
            return self._refusal(Refused(_why(exc, deadline)))

    def part(self, job_id: str, kind: Part, number: int, *, within_s: float) -> PartReport:
        """The `number`th page, from 1, of a job's listing, messages, disassembled source or, on the spool, log."""
        deadline = CallDeadline(time.monotonic() + within_s)
        wanted = job_id.strip().upper()
        try:
            with deadline.running(), self._reading(wanted), self._session() as session:
                output = self._output(session, self._find(session, wanted))
                if not output.has(kind) or number < 1:
                    raise Refused(Reason.MISSING)
                if self._kind(wanted) not in ("assemble", "disassemble"):  # what is not known can hold a dump
                    return PartReport(*dump_page(output, kind, number, wanted))
                notes: tuple[str, ...] = () if kind != "DSM" or output.ended_with_0() else (_MAYBE_INCOMPLETE,)
                lines, more = page(output, kind, number)
                return PartReport(lines, more, notes=notes)
        except Refused as refusal:
            return PartReport((), False, refusal.reason)
        except LINK_ERRORS as exc:
            return PartReport((), False, _why(exc, deadline))

    def jobs(self, *, within_s: float) -> JobList:
        """The jobs of this service that are still kept, the newest first. Who sent one is not known here."""
        try:
            with CallDeadline(time.monotonic() + within_s).running(), self._session() as session:
                kept = [entry for entry in self._kept(session) if "SRC" in entry.kinds and self._age(entry) <= KEEP_FOR]
        except Refused as refusal:
            return JobList(self._system.name, reason=refusal.reason)
        except LINK_ERRORS as exc:
            return JobList(self._system.name, reason=_why(exc, None))
        rows = [JobRow(entry.job_id, "self-test" if entry.job_id[3] == _TEST_LETTER else self._kind(entry.job_id), self._now() - self._age(entry) - _SLOT, entry.number,
                       "ended" if "DONE" in entry.kinds else "no_end" if self._age(entry) >= LOST_AFTER else "waiting")
                for entry in kept]
        return JobList(self._system.name, tuple(sorted(rows, key=lambda row: row.sent, reverse=True)), self._system.max_kept)

    def delete(self, job_id: str, *, within_s: float) -> DeleteReport:
        """Delete what an ended job left, on the spool too. One that shows no end can be deleted when it counts as lost."""
        deadline = CallDeadline(time.monotonic() + within_s)
        wanted = job_id.strip().upper()
        report = DeleteReport(self._system.name, wanted)
        begun = False
        try:
            with deadline.running(), self._alone(wanted) as free, contextlib.ExitStack() as stack:
                if not free:
                    raise Refused(Reason.IN_USE)
                session = stack.enter_context(self._session())
                kept = self._find(session, wanted, begun_too=True)
                begun = "SRC" not in kept.kinds
                self._refuse_not_ended(session, kept)
                begun = self._delete_spool(session, kept) or begun
                first, *others = kept.in_order()
                if not session.delete(self._name(kept, first)):
                    raise Refused(Reason.NOT_DELETED)
                begun = True
                report = replace(report, left=sum(not session.delete(self._name(kept, kind)) for kind in others))
        except Refused as refusal:
            report = replace(report, reason=refusal.reason, begun=begun)
        except LINK_ERRORS as exc:
            report = replace(report, reason=_why(exc, deadline), begun=begun)
        log(f"system={report.system} id={report.job_id} deleted={report.reason is None} left={report.left} reason={report.reason}")
        return report

    def clean(self, *, within_s: float) -> int | None:
        """Delete the data sets of this service that are older than a day, and the output on the spool that belongs to them.
        How many data sets went, or None when the system could not be asked. A call for a job cleans too, without the spool."""
        try:
            with CallDeadline(time.monotonic() + within_s).running(), self._session() as session:
                return self._clean(session, self._kept(session), None)[1]
        except (Refused, *LINK_ERRORS):
            return None

    def self_test(self, *, within_s: float) -> SelfTest:
        """Create, read and delete one data set under the prefix, then send one tiny job that copies a line and go through every
        stage of a job's life. At the end it deletes what the job left; what a failed test leaves is the cleaning's."""
        deadline = CallDeadline(time.monotonic() + within_s)
        now = self._now()
        kept = _Kept(now.strftime("%y%j"), _new_id(now, _TEST_LETTER), ("DONE",))
        test = _Testing(remarks=[Reason.COND] if self._system.job_statement.has_cond else [])
        reason: Reason | None = None
        try:
            with deadline.running(), contextlib.ExitStack() as turn:
                turn.enter_context(self._one_at_a_time(deadline))
                with self._session() as session:
                    test.done.append(Stage.LOGON)
                    self._test_prefix(session, self._name(kept, "SRC"), test)
                    test.job = session.submit(self._jcl("self-test", kept.day, kept.job_id, {}))
                    test.done.append(Stage.SUBMIT)
                    turn.close()
                    self._test(session, kept, test.job, test, deadline)
        except Refused as refusal:
            reason = refusal.reason
        except NoSpace:
            reason = Reason.NO_SPACE
        except NoCatalog:
            reason = Reason.NO_CATALOG
        except NotSent as exc:
            refused = Reason.SUBMIT_REFUSED if Stage.ERASE in test.done else Reason.WRITE_FAILED
            reason = refused if exc.reply else _why(exc, deadline)
        except ReplyLost as exc:
            reason = Reason.NOT_CONFIRMED if exc.answered else Reason.REPLY_LOST
        except NotOurs:
            reason = Reason.NOT_OURS
        except LINK_ERRORS as exc:
            reason = _why(exc, deadline)
        result = SelfTest(self._system.name, kept.job_id, test.job, tuple(test.done), reason, tuple(test.remarks))
        log(f"system={result.system} self-test id={result.job_id} job={result.job} failed={result.failed} reason={reason}")
        return result

    def _test_prefix(self, session: JobConnection, name: str, test: _Testing) -> None:
        """What the service itself does under the prefix, the one place where its user must be able to write."""
        line = "ROSETTA TEST"
        try:
            session.write(name, [line])
        except NotStored as exc:
            raise Refused(Reason.WRITE_FAILED) from exc
        test.done.append(Stage.CREATE)
        try:
            back = session.read(name, 1024)
        except SourceNotFound as exc:
            raise Refused(Reason.NOT_FOUND) from exc
        if back != [line]:
            raise Refused(Reason.READ_BACK_DIFFERS)
        test.done.append(Stage.READ_BACK)
        if not session.delete(name):
            raise Refused(Reason.NOT_DELETED)
        test.done.append(Stage.ERASE)

    def _test(self, session: JobConnection, kept: _Kept, number: str, test: _Testing, deadline: CallDeadline) -> None:
        session.back_to_data_sets()
        spool = self._system.results == "spool"
        if spool:
            self._keep_number(session, kept, number)
        reason = Reason.NOT_SEEN
        while deadline.remaining() > _WAIT_RESERVE_S:
            job = session.spool_job(number, self._system.job_name(kept.job_id)) if spool else None
            if job is not None:
                if Stage.JOB_SEEN not in test.done:
                    test.done.append(Stage.JOB_SEEN)
                reason = Reason.NO_OUTPUT if job.ended else Reason.NOT_ENDED
                if job.ended and _TEST_OUTPUT in job.files:
                    test.done.append(Stage.OUTPUT_SEEN)
                    self._test_output(session, kept, job, test)
                    if not self._finished_record(session, kept):
                        raise Refused(Reason.NO_RECORD)
                    test.done.append(Stage.OUTPUT_READ)
                    session.delete(self._name(kept, number))
                    if not self._delete_output(session, kept, job) or not session.delete(self._name(kept, "DONE")):
                        raise Refused(Reason.NOT_DELETED)
                    test.done.append(Stage.DELETE)
                    return
            elif spool and Stage.JOB_SEEN not in test.done and self._finished_record(session, kept):
                # It ran, and JES shows nothing of it: its output class may be emptied at once.
                test.done.append(Stage.JOB_SEEN)
                reason = Reason.NO_OUTPUT
            elif not spool and self._finished_record(session, kept):
                # Here the record is the only sign of the job, and the output of its kind that this route reads.
                test.done += [Stage.JOB_SEEN, Stage.OUTPUT_SEEN, Stage.OUTPUT_READ]
                if not session.delete(self._name(kept, "DONE")):
                    raise Refused(Reason.NOT_DELETED)
                test.done.append(Stage.DELETE)
                return
            time.sleep(max(0.0, min(POLL_S, deadline.remaining() - _WAIT_RESERVE_S)))
        raise Refused(reason)

    def _test_output(self, session: JobConnection, kept: _Kept, job: SpoolJob, test: _Testing) -> None:
        seen = self._own_output(session, kept, job).log()
        if seen is None or not any(step.name == "TEST" and step.code is not None for step in seen.steps):
            test.remarks.append(Reason.NO_STEP_CODES)
        lines: list[str] = []
        whole(lambda on_line: session.each_spool_line(job, _TEST_OUTPUT, on_line, 1024), lines.append)
        if [line.strip() for line in lines] != [f"ROSETTA TEST {kept.job_id}"]:
            raise Refused(Reason.READ_BACK_DIFFERS)

    # One call

    @contextlib.contextmanager
    def _reading(self, job_id: str) -> Iterator[None]:
        with self._use:
            if job_id in self._deleting:
                raise Refused(Reason.UNKNOWN_ID)
            self._readers[job_id] += 1
        try:
            yield
        finally:
            with self._use:
                self._readers[job_id] -= 1
                if not self._readers[job_id]:
                    del self._readers[job_id]

    @contextlib.contextmanager
    def _alone(self, job_id: str) -> Iterator[bool]:
        """Whether nobody else reads or deletes this job; while it holds, nobody can begin to."""
        with self._use:
            free = job_id not in self._readers and job_id not in self._deleting
            if free:
                self._deleting.add(job_id)
        try:
            yield free
        finally:
            if free:
                with self._use:
                    self._deleting.remove(job_id)

    @contextlib.contextmanager
    def _one_at_a_time(self, deadline: CallDeadline) -> Iterator[None]:
        if not self._one_job.acquire(timeout=max(0.0, min(BUSY_WAIT_S, deadline.remaining()))):
            raise Refused(Reason.BUSY)
        try:
            yield
        finally:
            self._one_job.release()

    @contextlib.contextmanager
    def _session(self) -> Iterator[JobConnection]:
        session = self._open()
        try:
            yield session
        finally:
            session.close()

    def _open(self) -> JobConnection:
        try:
            return self._connect(self._system)
        except NoSession as exc:
            raise Refused(Reason.NO_SESSION) from exc
        except LogonFailed as exc:
            raise Refused(Reason.LOGON_REFUSED) from exc
        except _LogonBreakerOpen as exc:
            raise Refused(Reason.LOGON_STOPPED) from exc

    def _refusal(self, refusal: Refused) -> JobReport:
        return JobReport(State.REFUSED, self._system.name, reason=refusal.reason, line=refusal.line)

    def _name(self, kept: _Kept, kind: str) -> str:
        return f"{self._system.prefix}.D{kept.day}.{kept.job_id}.{kind}"

    def _jcl(self, template: str, day: str, job_id: str, names: Mapping[str, str | tuple[str, ...]],
             look: ipcs.Look | None = None) -> list[str]:
        system = self._system
        values: dict[str, str | tuple[str, ...]] = {
            "ID": job_id, "WORK": f"{system.prefix}.D{day}", "VOL": system.volume, "STEPLIBS": system.step_libraries}
        if system.dumps is not None and look is not None:
            values |= {"PREFIX": system.prefix, "MIGLIBS": system.dumps.miglib, "PARMLIBS": system.dumps.parmlib, "DUMP": look.dump,
                       "REPORTS": look.commands(job_id)}
        return [*system.job_statement.render(system.job_name(job_id), job_id),
                *self._templates[template].render({**values, **names})]

    # What is kept

    def _kept(self, session: JobConnection) -> list[_Kept]:
        """The jobs under the prefix. A data set whose name is not of this service's own form is not ours: it is
        neither counted nor ever deleted."""
        found: dict[tuple[str, str], list[str]] = {}
        for row in session.kept():
            own = _KEPT_RE.fullmatch(row.name.removeprefix(self._system.prefix))
            if own and _made_at(own[1], own[2]) is not None:
                found.setdefault((own[1], own[2]), []).append(own[4])
        return [_Kept(day, job_id, tuple(kinds)) for (day, job_id), kinds in sorted(found.items())]

    def _find(self, session: JobConnection, job_id: str, *, begun_too: bool = False) -> _Kept:
        """Of an older one, or one whose deletion began (`begun_too`), some data sets can be gone, so nothing is told from the rest."""
        kept = [entry for entry in self._kept(session) if entry.job_id == job_id and self._age(entry) <= KEEP_FOR
                and (begun_too or "SRC" in entry.kinds)]
        if not kept:
            raise Refused(Reason.UNKNOWN_ID)
        if self._system.results == "spool" and kept[-1].number is None:
            return replace(kept[-1], found=session.find(self._system.job_name(job_id), job_id))
        return kept[-1]

    def _age(self, kept: _Kept) -> timedelta:
        made = _made_at(kept.day, kept.job_id)
        assert made is not None  # `_kept` lists no other
        return self._now() - made

    def _clean(self, session: JobConnection, kept: list[_Kept], limit: int | None) -> tuple[list[_Kept], int]:
        """Delete what is older than a day, but nothing that is being read. Each time in another order: after one refused deletion the
        session sends no more of them (ADR-0012), and the same job would always keep those behind it."""
        left: list[_Kept] = []
        deleted = 0
        for entry in secrets.SystemRandom().sample(kept, len(kept)):
            with self._alone(entry.job_id) as free:
                if self._age(entry) <= KEEP_FOR or not free:
                    left.append(entry)
                    continue
                stay = []
                for kind in entry.in_order():
                    # The number, and so the output on the spool, waits for the next `clean` in a call for a job: it can be another user's job
                    # by now. z/OS refuses that one, and then this session would not ask for the call's own job. It waits too once z/OS
                    # has refused a job in this session, which then asks for no other. Not for long: where no output may be deleted, the
                    # numbers would pile up.
                    waits = kind == entry.number and (limit is not None or session.jobs_refused and self._age(entry) <= 3 * KEEP_FOR)
                    if waits or (limit is not None and deleted >= limit) or not session.delete(self._name(entry, kind)):
                        stay.append(kind)
                    else:
                        deleted += 1
                if stay:
                    left.append(replace(entry, kinds=tuple(stay)))
                elif entry.number:
                    self._delete_old_output(session, entry)
        if deleted:
            log(f"system={self._system.name} deleted {deleted} data sets older than a day")
        return left, deleted

    # The output on the spool

    def _own_output(self, session: JobConnection, kept: _Kept, job: SpoolJob) -> SpoolOutput:
        """`Refused` unless the job's own JCL on the spool names the id: a number alone can be another job's by now."""
        return SpoolOutput(session, job, self._name(kept, "SRC"), kept.job_id, self._system.job_name(kept.job_id))

    def _output(self, session: JobConnection, kept: _Kept) -> Output:
        if kept.number is None:
            if self._system.results == "spool" and not {"LIST", "MSGS", "DSM"} & set(kept.kinds):
                raise Refused(Reason.NO_NUMBER)
            return DataSetOutput(session, lambda kind: self._name(kept, kind), kept.job_id, kept.kinds)
        try:
            job = self._spool_job(session, kept, kept.number)
        except NotOurs as exc:
            raise Refused(Reason.NOT_OURS) from exc
        if job is not None and not job.ended:
            raise Refused(Reason.NOT_ENDED)
        if job is None:
            raise Refused(Reason.NO_OUTPUT)
        return self._own_output(session, kept, job)

    def _spool_job(self, session: JobConnection, kept: _Kept, number: str) -> SpoolJob | None:
        return session.spool_job(number, self._system.job_name(kept.job_id))

    def _refuse_not_ended(self, session: JobConnection, kept: _Kept) -> None:
        job = None
        if kept.number is not None:
            with contextlib.suppress(NotOurs):
                job = self._spool_job(session, kept, kept.number)
        if job is not None:
            if not job.ended:
                raise Refused(Reason.NOT_ENDED)
        elif self._age(kept) < LOST_AFTER and "SRC" in kept.kinds and not self._finished_record(session, kept):
            raise Refused(Reason.NOT_SEEN)

    def _delete_spool(self, session: JobConnection, kept: _Kept) -> bool:
        """Delete the job's output on the spool, if it is still there and this job's. Whether there was one."""
        if kept.number is None:
            return False
        try:
            job = self._spool_job(session, kept, kept.number)
            if job is None:
                return False
            self._own_output(session, kept, job)
        except NotOurs:
            return False
        except Refused as refusal:
            if refusal.reason not in (Reason.NOT_OURS, Reason.NO_OUTPUT):
                raise
            return False
        if not self._delete_output(session, kept, job):
            raise Refused(Reason.NOT_DELETED)
        return True

    def _delete_output(self, session: JobConnection, kept: _Kept, job: SpoolJob, *, wait: bool = True) -> bool:
        """Delete the output of a job that was just proven to be this one. A refusal changes nothing else."""
        try:
            if session.delete_output(job):
                return True
        except DeletionAsked:
            if wait:
                self._until_gone(session, kept, job.number)
            return True
        if not self._delete_refused:
            self._delete_refused = True
            log(f"system={self._system.name} id={kept.job_id} job={job.number}: its output on the spool was not deleted; "
                "this is said once")
        return False

    def _until_gone(self, session: JobConnection, kept: _Kept, number: str) -> None:
        """Look until JES shows none of the output, or `Refused` when this call's time ends first. A look without an answer shows nothing."""
        deadline = current_call_deadline()
        while True:
            try:
                job = self._spool_job(session, kept, number)
                if job is None or job.ended and not job.files:
                    return
            except NotOurs:
                return
            except LINK_ERRORS:
                pass
            if deadline is None or deadline.remaining() <= _WAIT_RESERVE_S + POLL_S:
                raise Refused(Reason.DELETION_ASKED)
            time.sleep(POLL_S)

    def _delete_old_output(self, session: JobConnection, kept: _Kept) -> None:
        """Best effort, once, after the job's data sets went: so an output that cannot be deleted never blocks a job."""
        assert kept.number is not None
        with contextlib.suppress(NotOurs, Refused, ZosBackendError):
            job = self._spool_job(session, kept, kept.number)
            if job is not None and job.ended and job.files:
                self._own_output(session, kept, job)
                self._delete_output(session, kept, job, wait=False)

    # One job

    def _run(self, kind: Kind, lines: list[str], names: dict[str, str | tuple[str, ...]], notes: tuple[str, ...],
             within_s: float, look: ipcs.Look | None = None) -> JobReport:
        known = _Known()
        deadline = CallDeadline(time.monotonic() + within_s)
        try:
            with deadline.running():
                known.report = self._job(kind, lines, names, notes, deadline, known, look)
        except Refused as refusal:
            if known.report is None:
                return self._refusal(refusal)
        except Exception as exc:
            if known.report is None:
                raise
            # The job may be running, so whatever failed here, the caller gets its id.
            log(f"system={self._system.name} id={known.report.job_id} error={type(exc).__name__}")
        report = known.report
        log(f"system={self._system.name} id={report.job_id} job={report.job} state={report.state} "
            f"submitted={report.submitted} reason={report.reason}")
        return report

    def _job(self, kind: Kind, lines: list[str], names: dict[str, str | tuple[str, ...]], notes: tuple[str, ...],
             deadline: CallDeadline, known: _Known, look: ipcs.Look | None) -> JobReport:
        with contextlib.ExitStack() as stack, contextlib.ExitStack() as turn:
            turn.enter_context(self._one_at_a_time(deadline))
            try:
                session = self._open()
                stack.callback(session.close)
                entry, notes = self._write(session, _LETTER[kind], lines, notes)
            except (NotSent, *LINK_ERRORS) as exc:
                raise Refused(_why(exc, deadline)) from exc
            if look is not None:
                notes = ()  # of the volume of a source, and there is none
            stack.enter_context(self._reading(entry.job_id))
            written = JobReport(State.WRITTEN, self._system.name, job_id=entry.job_id, notes=notes)
            jcl = self._jcl(kind, entry.day, entry.job_id, names, look)
            kinds = _MADE[kind] if self._system.results == "data_sets" else ("SRC",)
            # From here on the job may be there, until something says otherwise.
            sent = replace(written, state=State.ACCEPTED, submitted="unknown", reason=Reason.REPLY_LOST)
            known.report = sent
            try:
                job = session.submit(jcl)
            except NotSent as exc:
                return replace(written, reason=Reason.SUBMIT_REFUSED if exc.reply else _why(exc, deadline))
            except ReplyLost as exc:
                known.report = replace(sent, reason=Reason.NOT_CONFIRMED if exc.answered else Reason.REPLY_LOST)
            else:
                known.report = replace(sent, submitted="yes", job=job, reason=None)
                session.back_to_data_sets()
                if self._system.results == "spool":
                    kinds = (*kinds, job, "DONE")  # known in this call, whether or not the next line works
                    known.report = replace(known.report, notes=notes + self._keep_number(session, entry, job))
            turn.close()  # the next caller can send while this one waits
            return self._wait(session, replace(entry, kinds=kinds), known.report, deadline, known)

    def _write(self, session: JobConnection, letter: str, lines: list[str],
               notes: tuple[str, ...]) -> tuple[_Kept, tuple[str, ...]]:
        """The source as a new data set that reads back the same, and what is to be said of its volume."""
        kept, _ = self._clean(session, self._kept(session), CLEAN_PER_CALL)
        if sum("SRC" in entry.kinds for entry in kept) >= self._system.max_kept:  # those that `jobs` lists
            raise Refused(Reason.TOO_MANY_KEPT)
        now = self._now()
        job_id = _new_id(now, letter)
        # The last four characters are the end of the job's name too, and jobs of one name would wait for each other.
        while any(entry.job_id[-4:] == job_id[-4:] for entry in kept):
            job_id = _new_id(now, letter)
        entry = _Kept(now.strftime("%y%j"), job_id, ("SRC",))
        name = self._name(entry, "SRC")
        try:
            session.write(name, lines)
        except NoSpace as exc:
            raise Refused(Reason.NO_SPACE) from exc
        except (NotSent, NotStored) as exc:
            answered = exc.reply if isinstance(exc, NotSent) else True
            raise Refused(Reason.WRITE_FAILED if answered else Reason.NO_ANSWER) from exc
        back = session.read(name, len(lines) * (RECORD_CHARS + 2) + 1024)
        if back != lines:
            session.delete(name)
            differs = next((at for at, (sent, got) in enumerate(zip(lines, back, strict=False), 1) if sent != got),
                           min(len(lines), len(back)) + 1)
            raise Refused(Reason.READ_BACK_DIFFERS, differs)
        return entry, notes + self._volume_notes(session.volume_of(name))

    def _keep_number(self, session: JobConnection, entry: _Kept, job: str) -> tuple[str, ...]:
        """The job's number as the name of a data set, so that its id finds its output after this call too."""
        try:
            session.write(self._name(entry, job), [f"ROSETTA JOB {entry.job_id} {job}"])
        except (NoSpace, NotSent, Refused, *LINK_ERRORS):
            with contextlib.suppress(Refused, *LINK_ERRORS):
                if session.find(self._system.job_name(entry.job_id), entry.job_id) == job:
                    return ()  # as a later request will find it
            text = f"The number {job} could not be stored on {self._system.name}, so its result can be read in this request only."
            return (text,)
        return ()

    def _volume_notes(self, volume: str | None) -> tuple[str, ...]:
        """Said, never refused: where a data set of this user may lie is the site's to decide."""
        if volume is None:
            return ("The volume of the source could not be read from the list.",)
        notes = []
        if volume != self._system.volume:
            notes.append(f"The source is on volume {volume}, not on {self._system.volume} as configured.")
        if hint := self._system.volume_hints.get(volume):
            notes.append(f"Volume {volume}: {hint}.")
        return tuple(notes)

    def _wait(self, session: JobConnection, entry: _Kept, report: JobReport, deadline: CallDeadline,
              known: _Known) -> JobReport:
        """Look for the finished record until it is there or the call's time is over: on the session that submitted
        while it can still read, then on one more, which reads and submits nothing. The session is kept between looks: to give
        it back would send the user's password again for each look, and one refusal in a bad moment stops the whole user."""
        for again in (False, True):
            if again:
                session.close()
            if deadline.remaining() <= _WAIT_RESERVE_S:
                break
            try:
                with self._session() if again else contextlib.nullcontext(session) as current:
                    while current.usable and deadline.remaining() > _WAIT_RESERVE_S:
                        if report.submitted == "unknown":
                            entry, report = self._settle(current, entry, report)
                        known.report = report = self._read(current, entry, report)
                        if report.state is State.READ or report.reason in _SETTLED:
                            return report
                        time.sleep(max(0.0, min(POLL_S, deadline.remaining() - _WAIT_RESERVE_S)))
            except (Refused, *LINK_ERRORS):
                continue
        return report

    def _settle(self, session: JobConnection, kept: _Kept, report: JobReport) -> tuple[_Kept, JobReport]:
        """After a submit without a confirmation: a job that is there was sent. Not found is not known, and nothing is sent again."""
        number = None
        with contextlib.suppress(Refused, *LINK_ERRORS):
            number = session.find(self._system.job_name(kept.job_id), kept.job_id)
        if number is None:
            return kept, report
        report = replace(report, submitted="yes", job=number, reason=None)
        if self._system.results == "spool":
            kept = replace(kept, kinds=(*kept.kinds, number, "DONE"))
            report = replace(report, notes=report.notes + self._keep_number(session, kept, number))
        return kept, report

    def _read(self, session: JobConnection, kept: _Kept, report: JobReport) -> JobReport:
        """One look: whether the job ended, then what it wrote. Without an answer about its end, what was known stays."""
        if kept.number is not None:
            return self._read_spool(session, kept, report)
        ended = self._finished_record(session, kept)
        if ended is None:
            return report
        report = replace(report, looked_at=self._now())
        if not ended:
            return self._not_ended(kept, report)
        return self._outcome(session, kept, None, replace(report, state=State.FINISHED, submitted="yes"))

    def _read_spool(self, session: JobConnection, kept: _Kept, report: JobReport) -> JobReport:
        """The same where the results are on the spool. JES says whether the job ended; where it shows no such job the
        finished record does."""
        assert kept.number is not None
        try:
            job = self._spool_job(session, kept, kept.number)
        except NotOurs:
            return replace(report, state=State.FINISHED, reason=Reason.NOT_OURS, looked_at=self._now())
        if job is None:
            ended = self._finished_record(session, kept)
            if ended is None:
                return report
            report = replace(report, looked_at=self._now())
            if not ended:
                return self._not_ended(kept, report)
        else:
            report = replace(report, looked_at=self._now(), submitted="yes")
            if not job.ended:
                held = job.status == "HELD" or job.completion == "-HELD-"
                return replace(report, state=State.LATE, reason=Reason.HELD if held else None)
        report = replace(report, state=State.FINISHED, submitted="yes", reason=Reason.NO_OUTPUT)
        return report if job is None or job.whole and not job.files else self._outcome(session, kept, job, report)

    def _finished_record(self, session: JobConnection, kept: _Kept) -> bool | None:
        """Whether the job's last step wrote its record; None without an answer. Only this and JES say that a job ended:
        one that was cancelled can leave a listing too."""
        record: list[str] = []
        try:
            whole(lambda on_line: session.each_line(self._name(kept, "DONE"), on_line, 1024), record.append)
        except Refused:
            return None
        except SourceNotFound:
            return None if record else False
        except InUse:
            return None
        return record[:1] == [f"ROSETTA DONE {kept.job_id}"]

    def _not_ended(self, kept: _Kept, report: JobReport) -> JobReport:
        return replace(report, state=State.LOST if self._age(kept) >= LOST_AFTER else State.LATE)

    def _outcome(self, session: JobConnection, kept: _Kept, job: SpoolJob | None, report: JobReport) -> JobReport:
        kind = self._kind(kept.job_id)
        if kind is None:
            return replace(report, reason=Reason.NO_KIND)
        try:
            if job is None and not set(MADE[kind]) <= set(kept.kinds):
                kept = self._find(session, kept.job_id)  # the list can be older than the job's end
            output: Output = self._own_output(session, kept, job) if job else self._output(session, kept)
            report = replace(outcome(output, kind, report), look_again=self._system.dumps is not None)
        except Refused as refusal:
            return replace(report, reason=refusal.reason)
        except LINK_ERRORS as exc:
            return replace(report, reason=_why(exc, current_call_deadline()))
        return report


def _why(exc: BaseException, deadline: CallDeadline | None) -> Reason:
    if deadline is not None and deadline.remaining() <= 0:
        return Reason.NO_TIME
    if isinstance(exc, TlsError):
        return Reason.TLS
    link: BaseException | None = exc
    while link is not None:
        if isinstance(link, (OSError, EOFError)):
            return Reason.NO_ANSWER
        link = link.__cause__
    return Reason.FTP_FAILED
