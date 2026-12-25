"""The statements of JCL that stands between the steps of a job of ours (ADR-0028).

The forms are those of MVS JCL Reference: "Format of statements", "Continuing statements", "DD statement" (* parameter, DATA parameter, DLM
parameter), "JES2 control statements" and "JES3 control statements".
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from rosetta.zos_jobs.jobstatement import (
    _JES3_COLUMNS,
    _JES3_RE,
    _JES3_REFUSED,
    JCL_LAST_COLUMN,
)

# In the place of an operation: a line that holds none, a statement for JES, and a line that is no statement at all.
NULL, FOR_JES, STRAY = "//", "/*", ""

_FIELD_RE = re.compile(r"(?:[^\s']|'[^']*(?:'|$))*")  # operands go on to the first blank outside apostrophes
_THEN_RE = re.compile(r"\bTHEN\b")
_DLM_RE = re.compile(r"(?:^|,)DLM=('(?:[^']|'')*'|[^,]*)")
_JES2_RE = re.compile(r"/\*[A-Z$]")
_JES3 = {*_JES3_COLUMNS, *_JES3_REFUSED}  # its commands begin with //** and are comments behind a JOB statement
_READER_RE = re.compile(r"/\*(?:DEL|EOF|PURGE|SCAN)\b")  # the internal reader finds these in data too
_CALLED_RE = re.compile(r"(?:PROC=)?([^,=]+)(?:,|$)")


@dataclass(slots=True)
class Statement:
    line: int
    text: str  # its first line
    operation: str
    name: str = ""
    operand: str = ""
    step: str = ""  # the EXEC statement to which it belongs, or its own name if it is one
    procedure: str = ""  # the one in whose definition it stands
    going: bool = False  # its last line asks for another one
    remark: bool = False  # and only for the rest of a comment
    ends: tuple[str, ...] = ()  # how a line begins that ends its data; nothing for one without data, or whose data ended as it should

    @property
    def calls(self) -> str:
        """The procedure that an EXEC statement calls."""
        found = _CALLED_RE.match(self.operand) if self.operation == "EXEC" else None
        return found[1] if found else ""

    def _take(self, text: str, marked: bool) -> None:
        """The operands of one more line. `marked`: it has a mark in column 72, by which a comment goes on."""
        if self.operation == "IF":
            self.operand += f" {text.strip()}"
            self.going = marked or _THEN_RE.search(self.operand) is None
            return
        if self.remark or self.operation in ("ELSE", "ENDIF", "PEND"):  # what stands behind them is a comment
            text = ""
        quoted = self.operand.count("'") % 2
        found = _FIELD_RE.match(f"'{text}" if quoted else text.lstrip())
        assert found is not None
        self.operand += found[0][quoted:]
        more = self.operand.count("'") % 2 == 1 or self.operand.endswith(",")
        self.going, self.remark = marked or more, marked and not more
        first = self.operand.partition(",")[0]
        if self.operation == "DD" and not self.going and first in ("*", "DATA"):
            named = _DLM_RE.search(self.operand)
            own = named[1] if named else "/*"
            if own.startswith("'"):
                own = own[1:-1].replace("''", "'").replace("&&", "&")
            # With a DLM of another length the job fails, so no line ends the data.
            self.ends = (own if len(own) == 2 else "\n", *(["//"] if first == "*" else []))


def statements(lines: Sequence[str]) -> list[Statement]:
    """All of them, and the lines that are none. Comments and data are left out."""
    found: list[Statement] = []
    at: Statement | None = None
    step = procedure = ""
    for number, line in enumerate(lines, 1):
        if at and at.ends and not _READER_RE.match(line):
            if line.startswith(at.ends[0]):
                at.ends = ()
                if not _JES2_RE.match(line):
                    continue
            elif not line.startswith(at.ends[1:]):
                continue
            _end(at)
        statement = _JES3_RE.match(line)
        text, marked = line[2:JCL_LAST_COLUMN].rstrip(), line[JCL_LAST_COLUMN:JCL_LAST_COLUMN + 1].strip() != ""
        if _JES2_RE.match(line) or statement and statement[1] in _JES3:
            found.append(Statement(number, line, FOR_JES))
        elif line.startswith("//*") or line.rstrip() == "/*":
            pass
        elif at and at.going and line.startswith("// ") and text:
            at._take(text, marked)
        else:
            name, operation, operands = _fields(text) if line.startswith("//") else ("", STRAY, "")
            at = Statement(number, line[:JCL_LAST_COLUMN].rstrip(), operation, name)
            at._take(operands, marked)
            found.append(at)
            if operation == "EXEC":
                step = name
            elif operation == "PROC":
                step, procedure = "", name
            at.step, at.procedure = step, procedure
            if operation == "PEND":
                step = procedure = ""
    if at:
        _end(at)
    return found


def _fields(text: str) -> tuple[str, str, str]:
    name, _, rest = text.partition(" ")
    operation, _, operands = rest.strip().partition(" ")
    return name, operation or (STRAY if name else NULL), operands


def _end(at: Statement) -> None:
    """A // ends the data of DD *. With a delimiter of its own that is so for JES2 only, so that data has no end."""
    if at.ends == ("/*", "//"):
        at.ends = ()
