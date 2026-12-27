"""What an ended job left behind, and what that says (ADR-0027).

A job leaves its listing and messages in data sets, or on the spool. Both are read by one rule: only an output that was read
to its own end, or a job log that was, leads to a statement about the program. An output that is not there to read is told as
that: it can be gone, or never written, and nothing here saw which.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Protocol

from rosetta.mcp.backend import SourceNotFound
from rosetta.mcp.bridge import screen_zos_text
from rosetta.zos_jobs.connection import End, JobConnection, SpoolJob
from rosetta.zos_jobs.ipcs import DumpScan
from rosetta.zos_jobs.joblog import CANCELLED, JobLog, read_log
from rosetta.zos_jobs.messages import ListingScan, scan
from rosetta.zos_jobs.reports import JobReport, Kind, Part, Reason, Refused, State

# More than the 45 tracks a template gives the longest data set: a read cut at a cap costs the session.
RESULT_MAX_MB = 8
RESULT_MAX_BYTES = RESULT_MAX_MB * 1024 * 1024
# One page is one answer in a chat, whose later questions carry it along.
PART_LINES = 200
# What each kind of job makes for its caller, the part that tells its outcome first; and the step of its template that does.
MADE: dict[Kind, tuple[Part, ...]] = {"assemble": ("LIST", "MSGS"), "disassemble": ("DSM", "LIST"), "dump": ("LIST", "MSGS")}
STEP: dict[Kind, str] = {"assemble": "ASM", "disassemble": "DASM", "dump": "IPCS"}


class PartGone(Refused):
    """An output that JES had listed is not given."""


class Output(Protocol):
    """The output of one ended job. `each` raises `Refused` when the server does not give an output."""

    source: str  # the name of the source, as a listing states it

    def has(self, part: Part) -> bool: ...

    def each(self, part: Part, on_line: Callable[[str], bool]) -> End: ...

    def log(self) -> JobLog | None:
        """What the job's log says, and the list of jobs before it; None where they cannot be asked for."""

    def ended_with_0(self) -> bool:
        """A proof that the disassembler ended with return code 0."""


class DataSetOutput:
    def __init__(self, session: JobConnection, name: Callable[[str], str], job_id: str, kinds: Sequence[str]) -> None:
        self._session = session
        self._name = name
        self._id = job_id
        self._kinds = kinds
        self.source = name("SRC")

    def has(self, part: Part) -> bool:
        return part in self._kinds

    def each(self, part: Part, on_line: Callable[[str], bool]) -> End:
        """"Not found" is no answer here: the data set was listed, or its job has just ended, and the same reply stands for one
        that is in use or not permitted."""
        try:
            return self._session.each_line(self._name(part), on_line, RESULT_MAX_BYTES)
        except SourceNotFound as exc:
            raise Refused(Reason.NOT_READ) from exc

    def log(self) -> JobLog | None:
        return None

    def ended_with_0(self) -> bool:
        lines: list[str] = []
        try:
            whole(lambda on_line: self._session.each_line(self._name("OK"), on_line, RESULT_MAX_BYTES), lines.append)
        except SourceNotFound:
            return False
        return lines == [f"ROSETTA OK {self._id}"]


_FILES: dict[Part, tuple[str, ...]] = {
    "LIST": ("SYSPRINT", "IPCSPRNT"), "MSGS": ("SYSTERM", "SYSTSPRT"), "DSM": ("SYSPUNCH",), "LOG": ("JESMSGLG", "JESYSMSG")}


class SpoolOutput:
    """The output files of a job on the spool, once its own JCL there names the id this service gave it."""

    def __init__(self, session: JobConnection, job: SpoolJob, source: str, job_id: str, job_name: str) -> None:
        self._session = session
        self._job = job
        self._job_name = job_name
        self._files = set(job.files)
        self._log: JobLog | None = None
        self.source = source
        jcl: list[str] = []
        if "JESJCL" not in job.files:
            raise Refused(Reason.NOT_READ if not job.whole else Reason.NOT_OURS if job.files else Reason.NO_OUTPUT)
        whole(lambda on_line: self._each("JESJCL", on_line), jcl.append)
        if not any(job_id in line for line in jcl):
            raise Refused(Reason.NOT_OURS)

    def has(self, part: Part) -> bool:
        return any(name in self._files for name in _FILES[part])

    def _each(self, ddname: str, on_line: Callable[[str], bool]) -> End:
        try:
            return self._session.each_spool_line(self._job, ddname, on_line, RESULT_MAX_BYTES)
        except SourceNotFound as exc:
            self._files.discard(ddname)
            raise PartGone(Reason.NO_OUTPUT if ddname == "JESJCL" else Reason.MISSING) from exc

    def each(self, part: Part, on_line: Callable[[str], bool]) -> End:
        for ddname in _FILES[part]:
            if ddname in self._files and (end := self._each(ddname, on_line)) is not End.WHOLE:
                return end
        return End.WHOLE

    def log(self) -> JobLog | None:
        while self._log is None:
            lines: list[str] = []
            with contextlib.suppress(PartGone):  # then without the file that is gone
                whole(lambda on_line: self.each("LOG", on_line), lines.append)
                self._log = read_log(lines, self._job_name)
                if self._job.told is not None:
                    self._log = self._job.told.completed_by(self._log)
        return self._log

    def ended_with_0(self) -> bool:
        log = self.log()
        return log is not None and log.ended_with(STEP["disassemble"], 0)


def whole(read: Callable[[Callable[[str], bool]], End], on_line: Callable[[str], None]) -> None:
    """Every line of an output, or a refusal: a piece of one says nothing of the program."""
    def every(line: str) -> bool:
        on_line(line)
        return True

    end = read(every)
    if end is not End.WHOLE:
        raise Refused(Reason.TOO_LONG if end is End.CUT else Reason.NOT_READ)


def page(output: Output, part: Part, number: int) -> tuple[tuple[str, ...], bool]:
    """One page, whole, and whether another follows."""
    lines, more, end = _page(output, part, number, lambda line: True)
    if end is End.CUT and not more:
        raise Refused(Reason.TOO_LONG)
    return lines, more


def _page(output: Output, part: Part, number: int, shown: Callable[[str], bool]) -> tuple[tuple[str, ...], bool, End]:
    """The same, and how the read ended. Lines that are not `shown` count for no page."""
    first = (number - 1) * PART_LINES
    lines: list[str] = []
    at = 0
    more = False

    def on_line(line: str) -> bool:
        nonlocal at, more
        if not shown(line):
            return True
        at += 1
        if at <= first:
            return True
        if len(lines) == PART_LINES:
            more = True
            return False
        lines.append(line)
        return True

    end = output.each(part, on_line)
    if end is End.NOT_READ and not more:
        raise Refused(Reason.NOT_READ)
    return tuple(lines), more, end


# Proposed 2026-12-26.
_LEFT_OUT = "Lines that hold storage of the program are left out."
LONGER = f"The listing is longer than the {RESULT_MAX_MB} MB that this service reads, so "


def dump_page(output: Output, part: Part, number: int, job_id: str) -> tuple[tuple[str, ...], bool, None, tuple[str, ...]]:
    """The same of a job that read a dump (ADR-0032), or whose kind is not known: without the storage that nobody asked for, and
    without passwords. What stands before the most that is read is shown: every line of it says something by itself."""
    scan = DumpScan(job_id)
    lines, more, end = _page(output, part, number, scan.logged if part == "LOG" else scan.add)
    over = end is End.CUT and not more
    if over and (part != "LIST" or not lines):
        raise Refused(Reason.TOO_LONG)
    notes = (*([_LEFT_OUT] if scan.left_out else []), *([f"{LONGER}what follows is not shown."] if over else []))
    return _screened(lines, cut=more or over), more, None, notes


def _screened(lines: Sequence[str], *, cut: bool = False) -> tuple[str, ...]:
    return tuple(screen_zos_text("\n".join(lines), cut=cut).split("\n")) if lines else ()


def _dump_outcome(output: Output, report: JobReport) -> JobReport:
    assert report.job_id is not None
    scan, first = DumpScan(report.job_id), _FirstPage()

    def of_listing(line: str) -> None:
        if scan.add(line):
            first.add(line)

    messages: list[str] = []
    cut = False
    if "MSGS" not in report.missing:  # first: a listing that is cut costs the session
        whole(lambda on_line: output.each("MSGS", on_line), messages.append)
    if "LIST" not in report.missing:
        try:
            whole(lambda on_line: output.each("LIST", on_line), of_listing)
        except Refused as refusal:
            if refusal.reason is not Reason.TOO_LONG:
                raise
            cut = True
    for line in messages:
        scan.message(line)
    if "LIST" in report.missing:
        return replace(report, reason=Reason.MISSING, dump=scan.dump(), text=_screened(scan.said))
    dump = replace(scan.dump(), cut=cut)
    if dump.nothing:
        return replace(report, reason=Reason.NO_REPORT, dump=dump, text=_screened(scan.said))
    if dump.section is None:
        return replace(report, dump=dump, text=_screened(scan.lines()))
    return replace(report, dump=dump, text=_screened(first.lines, cut=first.more), more=first.more)


def outcome(output: Output, kind: Kind, report: JobReport) -> JobReport:
    """What the job wrote says of the program; `whole` lets no piece of an output come this far."""
    while True:
        with contextlib.suppress(PartGone):  # then without it, so this ends
            return _outcome(output, kind, report)


def _outcome(output: Output, kind: Kind, report: JobReport) -> JobReport:
    log = output.log()
    missing = tuple(part for part in MADE[kind] if not output.has(part))
    report = replace(report, state=State.READ, reason=None, kind=kind, missing=missing, log_read=log is not None,
                     steps=log.steps if log else (), abend=log.abend if log else None)
    stopped = None if log is None else (
        Reason.CANCELLED if log.cancelled or any(step.abend in CANCELLED for step in log.steps) else
        Reason.JCL_ERROR if log.jcl_error and (log.abend is None or log.abend in CANCELLED) and not any(step.abend for step in log.steps) else None)
    if stopped:
        report = _with_text(output, "LOG", report, stopped)
        return replace(report, text=_screened(report.text, cut=report.more)) if kind == "dump" else report
    if kind == "dump":
        return _dump_outcome(output, report)
    if kind == "disassemble":
        if "DSM" in missing:
            return _with_text(output, "LIST", report, Reason.MISSING)
        found = _with_text(output, "DSM", report, None)
        if found.text:
            return found if output.ended_with_0() else replace(found, reason=Reason.INCOMPLETE)
        return _with_text(output, "LIST", report, Reason.NO_SOURCE)
    terminal: list[str] = []
    if "MSGS" not in missing:
        whole(lambda on_line: output.each("MSGS", on_line), terminal.append)
    if "LIST" in missing:
        return replace(report, reason=Reason.MISSING, terminal=tuple(terminal), messages=scan(terminal, output.source).messages())
    listing = ListingScan(output.source)
    first = _FirstPage()

    def of_listing(line: str) -> None:
        listing.add(line)
        first.add(line)

    whole(lambda on_line: output.each("LIST", on_line), of_listing)
    report = replace(report, terminal=tuple(terminal), messages=listing.messages(), return_code=listing.return_code,
                     flagged=listing.flagged)
    if report.return_code is not None:
        return report
    # The step ended before its summary, or its listing found no more space: the terminal output may say more, and can be
    # empty for the same reason.
    return replace(report, reason=Reason.NO_RETURN_CODE if any(terminal) else Reason.NO_MESSAGES, text=first.lines,
                   more=first.more, messages=max(report.messages, scan(terminal, output.source).messages(), key=len))


class _FirstPage:
    def __init__(self) -> None:
        self._lines: list[str] = []

    def add(self, line: str) -> None:
        if len(self._lines) <= PART_LINES:  # one more than a page tells that another follows
            self._lines.append(line)

    @property
    def lines(self) -> tuple[str, ...]:
        return tuple(self._lines[:PART_LINES])

    @property
    def more(self) -> bool:
        return len(self._lines) > PART_LINES


def _with_text(output: Output, part: Part, report: JobReport, reason: Reason | None) -> JobReport:
    first = _FirstPage()
    if output.has(part):
        whole(lambda on_line: output.each(part, on_line), first.add)
    return replace(report, reason=reason, text=first.lines, more=first.more)
