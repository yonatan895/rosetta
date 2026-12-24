"""What an ended job left behind, and what that says (ADR-0027).

A job leaves its listing and messages in data sets, or on the spool. Both are read by one rule: only an output that was read
to its own end, or a job log that was, leads to a statement about the program.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Protocol

from rosetta.mcp.backend import SourceNotFound
from rosetta.zos_jobs.joblog import CANCELLED, JobLog, read_log
from rosetta.zos_jobs.messages import ListingScan, scan
from rosetta.zos_jobs.reports import JobReport, Kind, Part, Reason, Refused, State
from rosetta.zos_jobs.session import End, JobSession, SpoolJob

# More than the 45 tracks a template gives the longest data set: a read cut at a cap costs the session.
RESULT_MAX_MB = 8
RESULT_MAX_BYTES = RESULT_MAX_MB * 1024 * 1024
PART_LINES = 600
# The step of the disassembler in its templates.
_DISASSEMBLY = "DASM"


class Output(Protocol):
    """The output of one ended job. `each` raises `Refused` when the server does not give an output."""

    source: str  # the name of the source, as a listing states it
    kind: Kind

    def has(self, part: Part) -> bool: ...

    def each(self, part: Part, on_line: Callable[[str], bool]) -> End: ...

    def log(self) -> JobLog | None:
        """The job's log; None where it cannot be asked for."""

    def ended_with_0(self) -> bool:
        """A proof that the disassembler ended with return code 0."""


class DataSetOutput:
    def __init__(self, session: JobSession, name: Callable[[str], str], job_id: str, kinds: Sequence[str]) -> None:
        self._session = session
        self._name = name
        self._id = job_id
        self._kinds = kinds
        self.source = name("SRC")
        self.kind: Kind = "assemble" if "MSGS" in kinds else "disassemble"

    def has(self, part: Part) -> bool:
        return part in self._kinds

    def each(self, part: Part, on_line: Callable[[str], bool]) -> End:
        """"Not found" is no answer here: the job made each of its data sets, and the same reply stands for one that is in use
        or not permitted."""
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
    "LIST": ("SYSPRINT",), "MSGS": ("SYSTERM",), "DSM": ("SYSPUNCH",), "LOG": ("JESMSGLG", "JESYSMSG")}


class SpoolOutput:
    """The output files of a job on the spool, once its own JCL there names the id this service gave it."""

    def __init__(self, session: JobSession, job: SpoolJob, source: str, job_id: str, job_name: str) -> None:
        self._session = session
        self._job = job
        self._job_name = job_name
        self._log: JobLog | None = None
        self.source = source
        jcl: list[str] = []
        if "JESJCL" not in job.files:
            raise Refused(Reason.NOT_OURS if job.files else Reason.NO_OUTPUT)
        whole(lambda on_line: self._each("JESJCL", on_line), jcl.append)
        if not any(job_id in line for line in jcl):
            raise Refused(Reason.NOT_OURS)
        self.kind: Kind = "disassemble" if any("//SYSPUNCH " in line for line in jcl) else "assemble"

    def has(self, part: Part) -> bool:
        return any(name in self._job.files for name in _FILES[part])

    def _each(self, ddname: str, on_line: Callable[[str], bool]) -> End:
        try:
            return self._session.each_spool_line(self._job, ddname, on_line, RESULT_MAX_BYTES)
        except SourceNotFound as exc:
            raise Refused(Reason.NO_OUTPUT) from exc

    def each(self, part: Part, on_line: Callable[[str], bool]) -> End:
        """An output without a line can be missing from the list, so one that is not there has none."""
        for ddname in _FILES[part]:
            if ddname in self._job.files and (end := self._each(ddname, on_line)) is not End.WHOLE:
                return end
        return End.WHOLE

    def log(self) -> JobLog | None:
        if self._log is None:
            lines: list[str] = []
            whole(lambda on_line: self.each("LOG", on_line), lines.append)
            self._log = read_log(lines, self._job_name)
        return self._log

    def ended_with_0(self) -> bool:
        log = self.log()
        return log is not None and log.ended_with(_DISASSEMBLY, 0)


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

    end = output.each(part, on_line)
    if end is not End.WHOLE and not more:
        raise Refused(Reason.TOO_LONG if end is End.CUT else Reason.NOT_READ)
    return tuple(lines), more


def outcome(output: Output, report: JobReport) -> JobReport:
    """What the job wrote says of the program; `whole` lets no piece of an output come this far."""
    log = output.log()
    report = replace(report, state=State.READ, reason=None, steps=log.steps if log else ())
    if log and any(step.abend in CANCELLED for step in log.steps):
        return _with_text(output, "LOG", report, Reason.CANCELLED)
    if log and log.jcl_error and not any(step.abend for step in log.steps):
        return _with_text(output, "LOG", report, Reason.JCL_ERROR)
    if output.kind == "disassemble":
        found = _with_text(output, "DSM", report, None)
        if found.text:
            return found if output.ended_with_0() else replace(found, reason=Reason.INCOMPLETE)
        return _with_text(output, "LIST", report, Reason.NO_SOURCE)
    terminal: list[str] = []
    whole(lambda on_line: output.each("MSGS", on_line), terminal.append)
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
    whole(lambda on_line: output.each(part, on_line), first.add)
    return replace(report, reason=reason, text=first.lines, more=first.more)
