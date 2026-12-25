"""What the assembler said, with the user's own line numbers (ADR-0027).

A diagnostic stands under its statement, and `ASMA435I Record n in <data set>` after the last one of a statement names
the record it came from (option FLAG(RECORD)). The source is written one record for each line, so a record of
the source's own data set is the user's line. A record of any other data set is a macro's or a copy member's: it is named
as that, and no line of the user's is guessed. Statement numbers are never used: they also count generated statements.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace

# The assembler's own lines start at the line's start, after the print control character. Words of the user's source
# stand after a statement number, and in a comment after an asterisk.
_START = r"^(?:[01+-](?![0-9]))?\s*"
_DIAGNOSTIC_RE = re.compile(_START + r"(?:\*\*\s+)?(ASMA[0-9]{3}[A-Z])\s+(.*)")
_RECORD_RE = re.compile(r"^Record\s+([0-9]+)\s+in\s+(\S+)")
# The line of a generated or written MNOTE: its statement number, then severity and text.
_MNOTE_RE = re.compile(r"^.?\s*[0-9]+\+?\s+(?:[0-9]{1,3}|\*)?,(.*?)(?:\s{2,}[0-9]{2}-\S+)?\s*$")
_RETURN_CODE_RE = re.compile(_START + r"Return Code\s+([0-9]{1,3})\s*$", re.IGNORECASE)
_FLAGGED_RE = re.compile(_START + r"(No|[0-9]+)\s+Statements?\s+Flagged\s+in\s+this\s+Assembly\b", re.IGNORECASE)
_HEADING_END_RE = re.compile(r"\bLoc\s+Object\s+Code\b", re.IGNORECASE)
_HEADING_LINES = 6
MESSAGES_MAX = 500


@dataclass(frozen=True, slots=True)
class AssemblerMessage:
    """One diagnostic. `line` is the user's line, None when it is not known; `origin` is the other data set, with its
    member, that the flagged record `origin_record` came from."""

    code: str
    text: str
    line: int | None = None
    origin: str | None = None
    origin_record: int | None = None


class ListingScan:
    """The diagnostics, the return code and the count of flagged statements of a listing, line by line, so that a
    long one is never held. The lines still carry their print control character."""

    def __init__(self, source_name: str) -> None:
        self._source = source_name
        self._messages: list[AssemblerMessage] = []
        self._waiting: list[AssemblerMessage] = []  # directly above, not yet told where they came from
        self._mnote = False
        self._heading = 0
        self.return_code: int | None = None
        self.flagged: int | None = None

    def add(self, line: str) -> None:
        if not line.strip():
            return
        found = _DIAGNOSTIC_RE.search(line)
        if found is None and self._in_heading(line):
            return
        self._heading = 0
        if found is None:
            if self._mnote and (note := _MNOTE_RE.match(line)):
                self._waiting[-1] = replace(self._waiting[-1], text=note[1].strip())
            self._settle()
            if code := _RETURN_CODE_RE.match(line):
                self.return_code = max(self.return_code or 0, int(code[1]))
            elif count := _FLAGGED_RE.search(line):
                self.flagged = (self.flagged or 0) + (0 if count[1].upper() == "NO" else int(count[1]))
            return
        self._mnote = False
        code_name, text = found[1], found[2].strip()
        record = _RECORD_RE.match(text) if code_name == "ASMA435I" else None
        if record is None:
            self._waiting.append(AssemblerMessage(code_name, text))
            self._mnote = code_name == "ASMA254I"
        elif record[2] == self._source:
            self._settle(line=int(record[1]))
        else:
            self._settle(origin=record[2], origin_record=int(record[1]))

    def _in_heading(self, line: str) -> bool:
        """A page heading can stand between a diagnostic and its record: it starts a new page (print control 1)."""
        if line[0] == "1":
            self._heading = _HEADING_LINES
        if not self._heading:
            return False
        self._heading = 0 if _HEADING_END_RE.search(line) else self._heading - 1
        return True

    def _settle(self, *, line: int | None = None, origin: str | None = None, origin_record: int | None = None) -> None:
        self._mnote = False
        waiting, self._waiting = self._waiting, []
        for message in waiting:
            message = replace(message, line=line, origin=origin, origin_record=origin_record)
            if message not in self._messages and len(self._messages) < MESSAGES_MAX:
                self._messages.append(message)

    def messages(self) -> tuple[AssemblerMessage, ...]:
        self._settle()
        return tuple(self._messages)


def scan(lines: Iterable[str], source_name: str) -> ListingScan:
    result = ListingScan(source_name)
    for line in lines:
        result.add(line)
    return result
