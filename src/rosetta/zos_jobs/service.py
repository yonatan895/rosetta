"""The life of one job on a test system (ADR-0027): write the source, read it back, submit a fixed template, wait for
the finished record, read the messages and the listing.

There is no list of jobs here. A job's id holds the time it was made, its data sets are on z/OS under a name that
holds the day, and the finished record is the job's own last step, so an id alone finds a job again after a restart.
A job is submitted at most once for an id, and nothing here submits again after a lost reply: that is said instead.
"""

from __future__ import annotations

import contextlib
import ftplib
import re
import secrets
import string
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal

from rosetta.mcp.backend import (
    LogonFailed,
    SourceNotFound,
    TlsError,
    UpstreamError,
    ZosBackendError,
)
from rosetta.mcp.bridge import CallDeadline, _LogonBreakerOpen
from rosetta.zos_jobs.messages import AssemblerMessage, ListingScan, scan
from rosetta.zos_jobs.session import (
    RECORD_CHARS,
    SOURCE_LINES_MAX,
    End,
    JobSession,
    NoSpace,
    NotSent,
    ReplyLost,
    in_use,
    log,
)
from rosetta.zos_jobs.system import JobSystem, PasswordUnreadable, library_name, module_name
from rosetta.zos_jobs.templates import TEMPLATE_DIR, Template

type Kind = Literal["assemble", "disassemble"]
type Part = Literal["LIST", "MSGS", "DSM"]

BUSY_WAIT_S = 5.0
POLL_S = 1.0
# The wait for the finished record ends this long before the call does, so that the call still ends its session.
_WAIT_RESERVE_S = 1.0
LOST_AFTER = timedelta(minutes=30)
KEEP_FOR = timedelta(days=1)
# Data sets a call for a job deletes before its own work; `clean` has no such limit.
CLEAN_PER_CALL = 25
# More than the 45 tracks a template gives the longest data set: a read cut at a cap costs the session.
RESULT_MAX_MB = 8
RESULT_MAX_BYTES = RESULT_MAX_MB * 1024 * 1024
PART_LINES = 600
MACRO_LIBRARIES_MAX = 20

_BASE36 = string.digits + string.ascii_uppercase
_SLOT = timedelta(minutes=2)
_ID_RE = re.compile(r"J([0-9A-Z]{2})[A-Z][0-9A-Z]{4}")
# The data sets each template makes, besides the finished record.
_MADE: dict[Kind, tuple[str, ...]] = {"assemble": ("SRC", "LIST", "MSGS"), "disassemble": ("SRC", "LIST", "DSM")}
_KEPT_RE = re.compile(rf"\.D([0-9]{{5}})\.({_ID_RE.pattern})\.(SRC|LIST|MSGS|DSM|DONE)")
# SETAF and SETCF call a program while the source is assembled.
_CALLS_PROGRAM_RE = re.compile(r"(?!\.?\*)\S*\s+(SETAF|SETCF)(?:\s|\Z)", re.IGNORECASE)

# A reply that is not text ends a session as a broken connection does.
_LINK_ERRORS = (ZosBackendError, ftplib.Error, OSError, EOFError, UnicodeDecodeError)


class State(StrEnum):
    REFUSED = "refused"  # nothing was submitted; at most a source is left, which the cleaning takes
    WRITTEN = "written"  # the source is on z/OS and reads back the same; the job was not submitted
    ACCEPTED = "accepted"  # sent, or perhaps sent; this call could not see whether it ended
    FINISHED = "finished"  # the finished record is there; the result was not read to its end, so nothing is said of it
    READ = "read"
    LATE = "late"  # sent, or perhaps sent; the system was asked and has no finished record
    LOST = "lost"  # no finished record half an hour after the id was made


class Reason(StrEnum):
    EMPTY = "empty"
    TOO_MANY_LINES = "too_many_lines"
    LINE_TOO_LONG = "line_too_long"
    CHARACTER = "character"
    BAD_NAME = "bad_name"
    BUSY = "busy"
    TOO_MANY_KEPT = "too_many_kept"
    UNKNOWN_ID = "unknown_id"
    LOGON_REFUSED = "logon_refused"
    LOGON_STOPPED = "logon_stopped"  # no logon was sent; the bridge's breaker logs which of its reasons it was
    NO_PASSWORD = "no_password"
    TLS = "tls"
    NO_ANSWER = "no_answer"
    FTP_FAILED = "ftp_failed"
    NO_SPACE = "no_space"
    WRITE_FAILED = "write_failed"
    READ_BACK_DIFFERS = "read_back_differs"
    SUBMIT_REFUSED = "submit_refused"
    REPLY_LOST = "reply_lost"
    NOT_CONFIRMED = "not_confirmed"  # the submit was answered, with an error or without a job's number
    NOT_READ = "not_read"
    TOO_LONG = "too_long"
    NO_RETURN_CODE = "no_return_code"
    NO_MESSAGES = "no_messages"  # neither a return code nor messages
    NO_SOURCE = "no_source"


@dataclass(frozen=True, slots=True)
class JobReport:
    """What is known of one job when the call ends. `submitted` is "unknown" after a submit without a confirmation
    until the job's finished record is seen."""

    state: State
    system: str
    submitted: Literal["no", "yes", "unknown"] = "no"
    job_id: str | None = None
    job: str | None = None  # the number JES gave; known only to the call that submitted
    reason: Reason | None = None
    line: int | None = None  # the user's line that a refusal is about
    notes: tuple[str, ...] = ()
    return_code: int | None = None
    flagged: int | None = None
    messages: tuple[AssemblerMessage, ...] = ()
    terminal: tuple[str, ...] = ()  # the job's short output, as it stands
    text: tuple[str, ...] = ()  # a disassembly's source, or a listing that tells no outcome: its first part
    more: bool = False  # `part` has more of `text`
    looked_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PartReport:
    """`lines` with `more` false are the last ones. A piece of a page is never given: then `reason` is set."""

    lines: tuple[str, ...]
    more: bool
    reason: Reason | None = None


@dataclass(frozen=True, slots=True)
class _Kept:
    day: str
    job_id: str
    kinds: tuple[str, ...]


class _Refused(Exception):
    def __init__(self, reason: Reason, line: int | None = None) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.line = line


def check_source(source: str) -> list[str]:
    """The records of a source, or a refusal with the number of the first line that cannot be one. A line is never
    cut and a character never replaced."""
    lines = [line.rstrip(" ") for line in source.replace("\r\n", "\n").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    if not lines:
        raise _Refused(Reason.EMPTY)
    if len(lines) > SOURCE_LINES_MAX:
        raise _Refused(Reason.TOO_MANY_LINES)
    for number, line in enumerate(lines, 1):
        # The code pages offered hold the characters of ISO 8859-1; a control character, a tab too, is no text.
        if any(ord(char) > 0xFF or ord(char) < 0x20 or 0x7F <= ord(char) < 0xA0 for char in line):
            raise _Refused(Reason.CHARACTER, number)
        if len(line) > RECORD_CHARS:
            raise _Refused(Reason.LINE_TOO_LONG, number)
    return lines


def _made_at(day: str, job_id: str) -> datetime | None:
    """When an id was made, at the latest; None when the two are no day and id of ours."""
    found = _ID_RE.fullmatch(job_id)
    slot = int(found[1], 36) if found else 720
    if slot >= 720:
        return None
    try:
        return datetime.strptime(day, "%y%j").replace(tzinfo=UTC) + (slot + 1) * _SLOT
    except ValueError:
        return None


def _new_id(now: datetime) -> str:
    slot = (now.hour * 60 + now.minute) // 2
    letter = secrets.choice(string.ascii_uppercase)  # so that no id reads as a job number, J and seven digits
    return f"J{_BASE36[slot // 36]}{_BASE36[slot % 36]}{letter}{''.join(secrets.choice(_BASE36) for _ in range(4))}"


@dataclass(slots=True)
class _Known:
    """What is known of the job a call sends, kept where an exception does not take it away."""

    report: JobReport | None = None


class JobService:
    """The jobs of one test system. Build one for each system; thread-safe. Every call ends within the time its
    caller gives, and raises nothing for a failure of the system, the network or the logon: the report says it."""

    def __init__(self, system: JobSystem, *, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._system = system
        self._now = now
        self._one_job = threading.Lock()
        self._templates: dict[Kind, Template] = {
            "assemble": Template.read(TEMPLATE_DIR / "assemble.jcl"),
            "disassemble": Template.read(TEMPLATE_DIR / "disassemble.jcl"),
        }
        # A configured value that does not fit is an error now, not at the first job.
        longest = "A2345678." * 4 + "A2345678"
        for template in self._templates.values():
            template.render(self._values("26001", "J00A0000") | {"MACLIBS": (longest,), "LIBRARY": longest})

    def assemble(self, source: str, *, within_s: float, macro_libraries: Sequence[str] | None = None) -> JobReport:
        """Assemble `source`. `macro_libraries` replaces the system's default ones, in the caller's order."""
        try:
            lines = check_source(source)
            named = self._system.macro_libraries if macro_libraries is None else macro_libraries
            libraries = tuple(name for name in map(library_name, named) if name)
            if len(libraries) != len(named) or len(named) > MACRO_LIBRARIES_MAX:
                raise _Refused(Reason.BAD_NAME)
        except _Refused as refusal:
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
            return self._refusal(_Refused(Reason.BAD_NAME))
        return self._run("disassemble", [f"{name} {csect}".rstrip()], {"LIBRARY": dsn}, (), within_s)

    def result(self, job_id: str, *, within_s: float) -> JobReport:
        """What a job left behind, looked at once. It needs the id only."""
        try:
            with self._call(within_s), self._session() as session:
                kept = self._find(session, job_id)
                return self._read(session, kept, JobReport(State.ACCEPTED, self._system.name, "unknown", kept.job_id))
        except _Refused as refusal:
            return self._refusal(refusal)
        except _LINK_ERRORS as exc:
            return self._refusal(_Refused(_why(exc)))

    def part(self, job_id: str, kind: Part, number: int, *, within_s: float) -> PartReport:
        """The `number`th `PART_LINES` lines, from 1, of a job's listing, messages or disassembled source."""
        try:
            with self._call(within_s), self._session() as session:
                kept = self._find(session, job_id)
                if kind not in kept.kinds or number < 1:
                    raise _Refused(Reason.UNKNOWN_ID)
                return PartReport(*_part(session, self._name(kept, kind), number))
        except _Refused as refusal:
            return PartReport((), False, refusal.reason)
        except _LINK_ERRORS as exc:
            return PartReport((), False, _why(exc))

    def clean(self, *, within_s: float) -> int | None:
        """Delete the data sets of this service that are older than a day. How many went, or None when the system
        could not be asked. Run once a day; a call for a job cleans too."""
        try:
            with self._call(within_s), self._session() as session:
                return self._clean(session, self._kept(session), None)[1]
        except (_Refused, *_LINK_ERRORS):
            return None

    # One call

    @contextlib.contextmanager
    def _call(self, within_s: float) -> Iterator[CallDeadline]:
        with CallDeadline(time.monotonic() + within_s).running() as deadline:
            yield deadline

    @contextlib.contextmanager
    def _session(self) -> Iterator[JobSession]:
        session = self._open()
        try:
            yield session
        finally:
            session.close()

    def _open(self) -> JobSession:
        try:
            return JobSession.open(self._system)
        except LogonFailed as exc:
            raise _Refused(Reason.LOGON_REFUSED) from exc
        except _LogonBreakerOpen as exc:
            raise _Refused(Reason.LOGON_STOPPED) from exc
        except PasswordUnreadable as exc:
            log(f"the password file of user {self._system.user.name} cannot be read; no logon was sent")
            raise _Refused(Reason.NO_PASSWORD) from exc

    def _refusal(self, refusal: _Refused) -> JobReport:
        return JobReport(State.REFUSED, self._system.name, reason=refusal.reason, line=refusal.line)

    def _name(self, kept: _Kept, kind: str) -> str:
        return f"{self._system.prefix}.D{kept.day}.{kept.job_id}.{kind}"

    def _values(self, day: str, job_id: str) -> dict[str, str | tuple[str, ...]]:
        system = self._system
        return {
            "ID": job_id, "WORK": f"{system.prefix}.D{day}", "VOL": system.volume, "JOB": system.job_name,
            "SYS": system.name, "ACCT": system.account, "CLASS": system.job_class,
            "MSGCLASS": system.message_class, "STEPLIBS": system.step_libraries,
        }

    # What is kept

    def _kept(self, session: JobSession) -> list[_Kept]:
        """The jobs under the prefix. A data set whose name is not of this service's own form is not ours: it is
        neither counted nor ever deleted."""
        found: dict[tuple[str, str], list[str]] = {}
        for row in session.kept():
            own = _KEPT_RE.fullmatch(row.name.removeprefix(self._system.prefix))
            if own and _made_at(own[1], own[2]) is not None:
                found.setdefault((own[1], own[2]), []).append(own[4])
        return [_Kept(day, job_id, tuple(kinds)) for (day, job_id), kinds in sorted(found.items())]

    def _find(self, session: JobSession, job_id: str) -> _Kept:
        wanted = job_id.strip().upper()
        kept = [entry for entry in self._kept(session) if entry.job_id == wanted]
        if not kept:
            raise _Refused(Reason.UNKNOWN_ID)
        return kept[-1]

    def _age(self, kept: _Kept) -> timedelta:
        made = _made_at(kept.day, kept.job_id)
        assert made is not None  # `_kept` lists no other
        return self._now() - made

    def _clean(self, session: JobSession, kept: list[_Kept], limit: int | None) -> tuple[list[_Kept], int]:
        """Delete what is older than a day, the source last: while it is there the job is still counted."""
        left: list[_Kept] = []
        deleted = 0
        for entry in kept:
            if self._age(entry) <= KEEP_FOR:
                left.append(entry)
                continue
            stay = []
            for kind in sorted(entry.kinds, key=lambda kind: kind == "SRC"):
                if (limit is not None and deleted >= limit) or not session.delete(self._name(entry, kind)):
                    stay.append(kind)
                else:
                    deleted += 1
            if stay:
                left.append(replace(entry, kinds=tuple(stay)))
        if deleted:
            log(f"system={self._system.name} deleted {deleted} data sets older than a day")
        return left, deleted

    # One job

    def _run(self, kind: Kind, lines: list[str], names: dict[str, str | tuple[str, ...]], notes: tuple[str, ...],
             within_s: float) -> JobReport:
        known = _Known()
        try:
            with self._call(within_s) as deadline:
                if not self._one_job.acquire(timeout=max(0.0, min(BUSY_WAIT_S, deadline.remaining()))):
                    return self._refusal(_Refused(Reason.BUSY))
                try:
                    known.report = self._job(kind, lines, names, notes, deadline, known)
                finally:
                    self._one_job.release()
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
             deadline: CallDeadline, known: _Known) -> JobReport:
        session: JobSession | None = None
        try:
            try:
                session = self._open()
                entry, notes = self._write(session, lines, notes)
            except _Refused as refusal:
                return self._refusal(refusal)
            except (NotSent, *_LINK_ERRORS) as exc:
                return self._refusal(_Refused(_why(exc)))
            written = JobReport(State.WRITTEN, self._system.name, job_id=entry.job_id, notes=notes)
            jcl = self._templates[kind].render(self._values(entry.day, entry.job_id) | names)
            # From here on the job may be there, until something says otherwise.
            sent = replace(written, state=State.ACCEPTED, submitted="unknown", reason=Reason.REPLY_LOST)
            known.report = sent
            try:
                job = session.submit(jcl)
            except NotSent as exc:
                return replace(written, reason=Reason.SUBMIT_REFUSED if exc.reply else _why(exc))
            except ReplyLost as exc:
                known.report = replace(sent, reason=Reason.NOT_CONFIRMED if exc.answered else Reason.REPLY_LOST)
            else:
                known.report = replace(sent, submitted="yes", job=job, reason=None)
                session.back_to_data_sets()
            return self._wait(session, replace(entry, kinds=_MADE[kind]), known.report, deadline, known)
        finally:
            if session is not None:
                session.close()

    def _write(self, session: JobSession, lines: list[str], notes: tuple[str, ...]) -> tuple[_Kept, tuple[str, ...]]:
        """The source as a new data set that reads back the same, and what is to be said of its volume."""
        kept, _ = self._clean(session, self._kept(session), CLEAN_PER_CALL)
        if len(kept) >= self._system.max_kept:
            raise _Refused(Reason.TOO_MANY_KEPT)
        now = self._now()
        job_id = _new_id(now)
        while any(entry.job_id == job_id for entry in kept):
            job_id = _new_id(now)
        entry = _Kept(now.strftime("%y%j"), job_id, ("SRC",))
        name = self._name(entry, "SRC")
        try:
            session.write(name, lines)
        except NoSpace as exc:
            raise _Refused(Reason.NO_SPACE) from exc
        except (NotSent, ftplib.Error) as exc:
            answered = exc.reply if isinstance(exc, NotSent) else True
            raise _Refused(Reason.WRITE_FAILED if answered else Reason.NO_ANSWER) from exc
        back = session.read(name, len(lines) * (RECORD_CHARS + 2) + 1024)
        if back != lines:
            session.delete(name)
            differs = next((at for at, (sent, got) in enumerate(zip(lines, back, strict=False), 1) if sent != got),
                           min(len(lines), len(back)) + 1)
            raise _Refused(Reason.READ_BACK_DIFFERS, differs)
        return entry, notes + self._volume_notes(session.volume_of(name))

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

    def _wait(self, session: JobSession, entry: _Kept, report: JobReport, deadline: CallDeadline,
              known: _Known) -> JobReport:
        """Look for the finished record until it is there or the call's time is over: on the session that submitted
        while it can still read, then on one more, which reads and submits nothing."""
        for again in (False, True):
            if again:
                session.close()
            if deadline.remaining() <= _WAIT_RESERVE_S:
                break
            try:
                with self._session() if again else contextlib.nullcontext(session) as current:
                    while current.reads_data_sets and deadline.remaining() > _WAIT_RESERVE_S:
                        known.report = report = self._read(current, entry, report)
                        if report.state is State.READ or report.reason is Reason.TOO_LONG:
                            return report
                        time.sleep(max(0.0, min(POLL_S, deadline.remaining() - _WAIT_RESERVE_S)))
            except (_Refused, *_LINK_ERRORS):
                continue
        return report

    def _read(self, session: JobSession, kept: _Kept, report: JobReport) -> JobReport:
        """One look: the finished record, then what the job wrote. Without an answer about the record, what was known
        stays. Only the record says that a job ended: a job that was cancelled can leave a listing too."""
        record: list[str] = []
        try:
            end = _each(session, self._name(kept, "DONE"), record.append)
        except SourceNotFound:
            end = End.NOT_READ if record else End.WHOLE
        except UpstreamError as exc:
            if not in_use(exc):
                raise
            end = End.NOT_READ
        if end is not End.WHOLE:
            return report
        report = replace(report, looked_at=self._now())
        if record[:1] != [f"ROSETTA DONE {kept.job_id}"]:
            return replace(report, state=State.LOST if self._age(kept) >= LOST_AFTER else State.LATE)
        report = replace(report, state=State.FINISHED, submitted="yes")
        try:
            return self._outcome(session, kept, report)
        except _Refused as refusal:
            return replace(report, reason=refusal.reason)
        except _LINK_ERRORS as exc:
            return replace(report, reason=_why(exc))

    def _outcome(self, session: JobSession, kept: _Kept, report: JobReport) -> JobReport:
        """What the job wrote says of the program, from data sets that were read to their own end; `_whole` lets no
        other read come this far."""
        report = replace(report, state=State.READ, reason=None)
        source = self._name(kept, "SRC")
        listing = ListingScan(source)
        terminal: list[str] = []
        lines: list[str] = []

        def first_page(line: str) -> None:
            if len(lines) <= PART_LINES:  # one more than a page tells that another follows
                lines.append(line)

        def of_listing(line: str) -> None:
            listing.add(line)
            first_page(line)

        if "MSGS" in kept.kinds:
            _whole(session, self._name(kept, "MSGS"), terminal.append)
        else:
            _whole(session, self._name(kept, "DSM"), first_page)
            if lines:
                return replace(report, text=tuple(lines[:PART_LINES]), more=len(lines) > PART_LINES)
        _whole(session, self._name(kept, "LIST"), of_listing)
        report = replace(report, terminal=tuple(terminal), messages=listing.messages(),
                         return_code=listing.return_code, flagged=listing.flagged)
        if report.return_code is not None:
            return report
        # The step ended before its summary, or its listing found no more space: the terminal output may say more,
        # and can be empty for the same reason.
        reason = (Reason.NO_SOURCE if "MSGS" not in kept.kinds
                  else Reason.NO_RETURN_CODE if any(terminal) else Reason.NO_MESSAGES)
        return replace(report, reason=reason, text=tuple(lines[:PART_LINES]), more=len(lines) > PART_LINES,
                       messages=max(report.messages, scan(terminal, source).messages(), key=len))


def _each(session: JobSession, name: str, on_line: Callable[[str], None]) -> End:
    def every(line: str) -> bool:
        on_line(line)
        return True

    return session.each_line(name, every, RESULT_MAX_BYTES)


def _whole(session: JobSession, name: str, on_line: Callable[[str], None]) -> None:
    """Every line of one of a finished job's data sets, or a refusal: a piece of one says nothing of the program. Nor
    does "not found": the job made each of them, and the same reply stands for one that is in use or not permitted."""
    try:
        end = _each(session, name, on_line)
    except SourceNotFound as exc:
        raise _Refused(Reason.NOT_READ) from exc
    if end is not End.WHOLE:
        raise _Refused(Reason.TOO_LONG if end is End.CUT else Reason.NOT_READ)


def _part(session: JobSession, name: str, number: int) -> tuple[tuple[str, ...], bool]:
    """One page, whole, and whether another follows."""
    first = (number - 1) * PART_LINES
    lines: list[str] = []
    at = 0
    more = False

    def on_line(line: str) -> bool:
        nonlocal at, more
        at += 1
        if at <= first:
            return True
        if len(lines) == PART_LINES:
            more = True
            return False
        lines.append(line)
        return True

    try:
        end = session.each_line(name, on_line, RESULT_MAX_BYTES)
    except SourceNotFound as exc:
        raise _Refused(Reason.NOT_READ) from exc
    if end is not End.WHOLE and not more:
        raise _Refused(Reason.TOO_LONG if end is End.CUT else Reason.NOT_READ)
    return tuple(lines), more


def _why(exc: BaseException) -> Reason:
    if isinstance(exc, TlsError):
        return Reason.TLS
    link: BaseException | None = exc
    while link is not None:
        if isinstance(link, (OSError, EOFError)):
            return Reason.NO_ANSWER
        link = link.__cause__
    return Reason.FTP_FAILED
