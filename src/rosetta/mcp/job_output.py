"""The output of one job under the DD names that a site lists beside the two logs (ADR-0012 D2 as amended
2026-12-26): which files the job has, and the lines of one of them.

A dump can have a hundred thousand lines, so a file is read as `dataset_lines` reads a data set: once, from
its start, in blocks that are forgotten. The job's own list of files is looked at first, and no file is
opened whose DD name there is not one that may be read."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any, Final

from rosetta.mcp import bridge
from rosetta.mcp.backend import (
    FileNotListed,
    JobDetail,
    SpoolFileInfo,
    StreamEnd,
    UpstreamError,
    ZosBackend,
)
from rosetta.mcp.dataset_lines import (
    LOOKED_THROUGH_LINE,
    MARGIN_CHARS,
    LineScan,
    render,
    room_for_lines,
    take,
)
from rosetta.mcp.step_ends import StepEnds
from rosetta.zos_lines import LinesWanted, lines_wanted

TOOL: Final = "jes_spool_read"
# What a read without a text or a line to begin at shows of a longer file.
FIRST_LINES: Final = 150
LAST_LINES: Final = 50

# Fixed lines of a result (PROPOSED 2026-12-26, sent only where a site lists DD names).
FILES_LINE = "Files of this job that can be read here: {n}. A size is in bytes or in records, as z/OS lists it."
FILE_ROW = "spool_id {id}: {dd}{step}{procstep}{size}"
FILE_LINE = "This file of {job} is {row}{among}."
AMONG = ", one of {n} files {dd} of this job"
OTHER_FILES_LINE = "Other files of this job: {n}. Their DD names are not on the site's list, so they cannot be read here."
# What COBOL's DISPLAY makes of a signed number: the sign stands in the last digit, } and J to R for 0 to 9 and minus.
SQLCODE_LINE = "SQLCODE {shown} is the number {value}: COBOL shows the sign of a number in its last digit."
_SQLCODE: Final = re.compile(r"\bSQLCODE\b[^0-9+-]{0,12}(?P<shown>0*(?P<digits>[0-9]{1,4})(?P<last>[}J-R]))(?![0-9A-Z])")
# Of SQLCODE -805, in the order of Db2's own text for it.
PACKAGE_LINE = "The package name {shown}: location {location}, collection {collection}, program {program}, consistency token {token}."
_PACKAGE: Final = re.compile(r"\bPACKAGE NAME\W{1,5}(?P<shown>(?P<location>\w{1,128})\.(?P<collection>\w{1,128})\.(?P<program>[\w$#@]{1,8})\.(?P<token>[0-9A-F]{16}))\b", re.ASCII)
JCL: Final = "JESJCL"
STATEMENTS_LINE = "The first number of a row counts the lines of this file; the one behind it, if there is one, is the number of the JCL statement."
JCL_LINE = ("One of them is JESJCL, not read: it lists the JCL statements of this job and of the procedures it calls. The site can let it be read: "
            "ZOS_READ_SPOOL_DDS, or spool_dds of this system. JESYSMSG also has the DD names "
            "that were allocated, unless the job's MSGLEVEL left them out.")
FILES_NOT_SHOWN_LINE = "Files not shown: {n}."
FILES_MISSING_LINE = "The job may have more files: z/OS did not list them all, or a line of its list could not be read."
SEVERAL_LINE = ('The job has {n} files {dd}, so none was read. Name the one of the step in question by its "spool_id" beside '
                '"ddname".')
NO_FILE_LINE = ("z/OS lists no file {dd} of this job: it was not written, it was printed or deleted since, or the "
                "z/OS user may not see it.")
STATE_LINES = {
    "ACTIVE": "The job is still running: a file may still grow, and files may be missing.",
    **dict.fromkeys(("INPUT", "HELD"), "The job has not run yet, so its programs have written nothing."),
}
PARTS_SHOWN_LINE = 'Lines shown: {shown}. For other lines ask again with "from_line", or with "find" for a text.'
HEADINGS_LINE = "Headings of a dump, each with the line where it first stands: {found}."
AGAIN = " ({n} times, last {last})"

# Headings that Language Environment (CEEDUMP) and z/OS (SYSUDUMP, SYSABEND) print at the start of a line.
HEADINGS: Final = (
    "CEE3DMP", "Information for enclave", "Information for thread", "Registers on Entry to CEE3DMP", "Traceback",
    "Condition Information for Active Routines", "Parameters, Registers, and Variables for Active Routines",
    "Control Blocks for Active Routines", "Storage for Active Routines", "Control Blocks Associated with the Thread",
    "Enclave variables", "Enclave Control Blocks", "Enclave Storage", "File Status and Attributes",
    "Run-Time Options Report", "Runtime Options Report", "Process Control Blocks",
    "Additional Language Specific Information",
    "COMPLETION CODE", "PSW AT ENTRY TO ABEND", "REGS AT ENTRY TO ABEND", "ACTIVE RBS", "LOAD LIST", "SAVE AREA TRACE",
    "ACTIVE LOAD MODULES", "DUMP INDEX", "END OF DUMP",
)
_HEADING: Final = re.compile(rf"^[ 01+-]? *({'|'.join(map(re.escape, HEADINGS))})\b", re.MULTILINE | re.IGNORECASE)
_AS_PRINTED: Final = {heading.upper(): heading for heading in HEADINGS}


class OutputScan(LineScan):
    """Reads a file to its end and keeps its first lines, its last ones, and where headings of a dump stand.
    Of all between them nothing is shown, so nothing of it is screened either."""

    def __init__(self, encoding: str, *, ceiling: int, room: int) -> None:
        self._for_last = room // 4
        super().__init__(LinesWanted(), encoding, ceiling=ceiling, room=room - self._for_last)
        self.headings: dict[str, tuple[int, int, int]] = {}  # heading -> (its first line, its last, how many)

    @property
    def _ended(self) -> bool:
        return self.stop == "long_line"

    def _block(self, end: int, *, more: bool) -> None:
        before, begin = self.last, self._at
        self.last += self._text.count("\n", begin, end) + (self._text[end - 1] != "\n")
        number, counted = before + 1, begin
        for found in _HEADING.finditer(self._text, begin, end):
            number, counted = number + self._text.count("\n", counted, found.start()), found.start()
            heading = _AS_PRINTED[found[1].upper()]
            first, _, times = self.headings.get(heading, (number, number, 0))
            self.headings[heading] = (first, number, times + 1)
        if before < FIRST_LINES and not self.full:
            upto = begin
            for _ in range(before, min(self.last, FIRST_LINES)):
                upto = self._text.find("\n", upto, end) + 1 or end
            lines = self._screened(min(len(self._text), upto + MARGIN_CHARS), more=more)
            offset = self._text.count("\n", 0, begin) - before - 1  # of line n in `lines`
            self._show([(n, lines[n + offset]) for n in range(before + 1, min(self.last, FIRST_LINES) + 1)])
        if end == len(self._text) and not more:
            begin = end
            for _ in range(LAST_LINES):
                begin = self._text.rfind("\n", 0, max(0, begin - 1)) + 1
            self._drop(begin)  # only the last lines, and what stands before them, are screened
            lines = self._screened(len(self._text), more=False)[-LAST_LINES:]
            self._room, self.full = self._room + self._for_last, False
            self._show([(self.last - back, line) for back, line in enumerate(reversed(lines))])
            self.full = False

    def _show(self, lines: list[tuple[int, str]]) -> None:
        """Take these lines in, one by one, up to one that is there or does not fit."""
        for number, line in lines:
            if number in self.rows or not self._keep([(number, line, 0)]):
                return
            self.rows[number] = (self.rows[number][0], True)

    def read_on(self, numbers: list[int], end: str) -> list[str]:
        if len(numbers) == self.last:
            return super().read_on(numbers, end)
        breaks = [at for at in range(1, len(numbers)) if numbers[at] > numbers[at - 1] + 1]
        parts = [numbers[a:b] for a, b in zip([0, *breaks], [*breaks, len(numbers)], strict=True)]
        said = [LOOKED_THROUGH_LINE.format(first=1, last=self.last, end=end),
                PARTS_SHOWN_LINE.format(shown=" and ".join(f"{part[0]} to {part[-1]}" for part in parts))]
        if self.headings:
            said.append(HEADINGS_LINE.format(found="; ".join(
                f"{heading} {first}{AGAIN.format(n=times, last=last) if times > 1 else ''}"
                for heading, (first, last, times) in self.headings.items())))
        return said


def _row(file: SpoolFileInfo) -> str:
    return FILE_ROW.format(
        id=file.spool_id, dd=file.ddname.upper(), step=file.step and f", step {file.step}",
        procstep=file.procstep and f", procedure step {file.procstep}", size="" if file.byte_count is None else f", size {file.byte_count}")


def _listed(detail: JobDetail, readable: list[SpoolFileInfo], notes: list[str], target: str, max_bytes: int) -> dict[str, Any]:
    """The files of the job that may be read; of the others only how many there are."""
    others = len(detail.spool_files) - len(readable)
    rows = [_row(one) for one in readable]
    head = [*notes, FILES_LINE.format(n=len(rows)), *([OTHER_FILES_LINE.format(n=others)] if others else []),
            *([JCL_LINE] if any(one.ddname.upper() == JCL and one not in readable for one in detail.spool_files) else [])]
    body, shown = bridge._rows_within(
        head, rows, lambda count: [FILES_NOT_SHOWN_LINE.format(n=len(rows) - count)] if count < len(rows) else [], max_bytes)
    return {**bridge._tool_result(body, frame_tool=TOOL, frame_target=target), "structuredContent": {
        "files": len(rows), "other_files": others, "truncated": shown < len(rows) or detail.server_limit}}


def job_output(
    backend: ZosBackend, config: bridge.FTPConfig, job_id: str, spool_id: str | None = None, ddname: str | None = None,
    find: object = None, from_line: object = None, *, clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """`jes_spool_read` where a site lists DD names: the job's files, or one of them. Of several files of one
    name none is taken: each can be of another step. A log is read as it is without such a list."""
    try:
        jid, sid, dd = bridge._check_jes_spool_policy(config, job_id, spool_id, ddname)
        wanted = lines_wanted(find, from_line)
        if sid is not None and dd is None:
            return bridge.jes_spool_read(backend, jid, sid, config=config, clock=clock)
        detail = bridge.job_to_read(backend, config, jid)
        readable = [one for one in detail.spool_files
                    if one.spool_id >= 1 and one.ddname.upper() in bridge.ALLOWED_JES_DDS.union(config.spool_dds)]
        of_dd = [one for one in readable if one.ddname.upper() == dd]
        named = [one for one in of_dd if sid is None or int(sid) == one.spool_id]
        if not named and (sid or (dd and detail.server_limit)):
            raise UpstreamError("the job's files were not all listed") if detail.server_limit else FileNotListed("no such file")
        notes = [line for state, line in STATE_LINES.items() if detail.job.status.upper() == state]
        notes += [FILES_MISSING_LINE] if detail.server_limit else []
        if len(named) != 1:
            if dd is not None:
                notes.append(SEVERAL_LINE.format(n=len(named), dd=dd) if named else NO_FILE_LINE.format(dd=dd))
            return _listed(detail, readable, notes, f"{jid}({dd})" if dd else jid, config.max_bytes)
        [file] = named
        if wanted is None and dd in bridge.ALLOWED_JES_DDS:
            return bridge.jes_spool_read(backend, jid, str(file.spool_id), config=config, clock=clock, detail=detail)
        notes.append(FILE_LINE.format(job=jid, row=_row(file), among=AMONG.format(n=len(of_dd), dd=dd) if len(of_dd) > 1 else ""))
        room = room_for_lines(config)
        scan = (OutputScan(config.encoding, ceiling=config.spool_stream_max_bytes, room=room) if wanted is None
                else LineScan(wanted, config.encoding, ceiling=config.spool_stream_max_bytes, room=room))

        ends = StepEnds(detail.job.name, file.ddname.upper(), config.encoding) if dd in bridge.ALLOWED_JES_DDS else None

        def stream(feed: Callable[[bytes], bool], **limits: Any) -> StreamEnd:
            feed = ends.watching(feed) if ends else feed
            ended = backend.stream_spool(detail.job.job_id.upper(), str(file.spool_id), feed, **limits).ended
            if ended is None:
                raise UpstreamError("the answer does not say where it ends")
            if ends:
                ends.finish(whole=ended == "complete")
            return ended

        take(scan, stream, config, clock or getattr(backend, "clock", None) or time.monotonic)
        if ends:
            # In the room kept for fixed lines. `notes` says when the job still runs, and which of several files it is.
            notes += bridge.steps_told(ends, config, running=False)
        lines = [line for _, (line, _) in sorted(scan.rows.items())]
        notes += [STATEMENTS_LINE] if dd == JCL else []
        notes += list(dict.fromkeys(PACKAGE_LINE.format(**found.groupdict()) for line in lines for found in _PACKAGE.finditer(line)))[:5]
        notes += list(dict.fromkeys(
            SQLCODE_LINE.format(shown=found["shown"], value=-int(f"{found['digits']}{'}JKLMNOPQR'.index(found['last'])}"))
            for line in lines for found in _SQLCODE.finditer(line)))[:5]
        return render(scan, wanted or LinesWanted(), f"{jid}.{file.spool_id}({dd})", config.spool_stream_max_bytes,
                      tool=TOOL, notes=notes)
    except Exception as exc:  # noqa: BLE001 — mapped to stable codes
        return bridge._failure(exc)
