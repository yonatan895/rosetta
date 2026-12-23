# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Whether a corrected script differs from the first one only where a finding stands, and there only
in its form (docs/agent.md#script-check).

Pure, beside script_check, whose findings say what may correct them (Finding.fix). Outside the
statements that a finding names every line is the same, trailing blanks aside. Inside one the
operation, the names and the values are the same text in the same order; what may differ is where
its lines end, the marks, the commas between its lines, or the quote or bracket that was missing. No
statement goes, and only the closing one that a finding misses may come.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from rosetta.agent.script_check import Check, Finding, card, dedented, hlasm_field, operand_end

_LAST: Final = 71
# A closing statement that stands on a line of its own; the group is the name it may carry.
_CLOSING: Final[dict[tuple[str, str], re.Pattern[str]]] = {
    ("JCL", "ENDIF"): re.compile(r"//(?:[A-Z@#$][A-Z0-9@#$]{0,7})?()\s+ENDIF(?:\s.*)?"),
    ("JCL", "PEND"): re.compile(r"//(?:[A-Z@#$][A-Z0-9@#$]{0,7})?()\s+PEND(?:\s.*)?"),
    ("HLASM", "END"): re.compile(r"\s+END(?:\s+([A-Z@#$_][A-Z0-9@#$_]*))?(?:\s+,?\s*.*)?", re.IGNORECASE),
    ("REXX", "END"): re.compile(r"\s*END(?:\s+([A-Z@#$_!?][A-Z0-9@#$_!?.]*))?\s*;?\s*(?:/\*[^*/]*\*/)?", re.IGNORECASE),
    ("C", "}"): re.compile(r"\s*\}()\s*;?\s*(?://[^\\]*|/\*[^*/]*\*/)?"),
    ("REXX", "*/"): re.compile(r"\s*\*+/()\s*"),
    ("C", "*/"): re.compile(r"\s*\*+/()\s*"),
}


@dataclass
class _Unit:
    """A statement with its lines, or one line where the language or the check names none."""

    first: int
    lines: list[str]

    @property
    def last(self) -> int:
        return self.first + len(self.lines) - 1


def _units(check: Check, lines: Sequence[str]) -> list[_Unit]:
    units: list[_Unit] = []
    place: dict[int, int] = {}  # a statement's first line -> its unit
    for number, line in enumerate(lines, 1):
        head = check.heads.get(number, 0)
        if head and head != number and head in place:
            # Comments between the lines of a statement belong to it.
            unit = units[place[head]]
            for between in units[place[head] + 1:]:
                unit.lines += between.lines
            del units[place[head] + 1:]
            unit.lines.append(line)
            continue
        if head == number:
            place[number] = len(units)
        units.append(_Unit(number, [line]))
    return units


def _within(old: str, new: str, put_in: str, left_out: str, most: int) -> bool:
    """Whether new is old with at most that many of the given characters put in or left out."""
    at = 0
    while at < min(len(old), len(new)) and old[at] == new[at]:
        at += 1
    old, new = old[at:], new[at:]
    if not old and not new:
        return True
    if most == 0:
        return False
    return (new != "" and new[0] in put_in and _within(old, new[1:], put_in, left_out, most - 1)
            or old != "" and old[0] in left_out and _within(old[1:], new, put_in, left_out, most - 1))


@dataclass
class _Parts:
    """A statement of JCL or HLASM without its layout."""

    head: tuple[str, ...]
    operand: str
    remarks: list[str]
    comments: list[str]


def _jcl_parts(lines: Sequence[str]) -> _Parts:
    head: tuple[str, ...] = ()
    operand, remarks, comments, quoted, filled = "", [], [], False, 0
    for index, line in enumerate(lines):
        text = card(line)
        if len(text) == _LAST + 1 and (text[_LAST - 1] in " ," or quoted):
            text = text[:_LAST].rstrip()  # a mark
        if text.startswith("//*"):
            comments.append(text)
            continue
        if index == 0:
            found = re.match(r"\s*//(\S*)\s*(\S*)\s*", text)
            head = found.groups() if found else (text,)
            start = found.end() if found else len(text)
        else:
            start = 2 if text.startswith("//") else 0
            start += len(text[start:]) - len(text[start:].lstrip())
            if quoted and start >= 15:
                operand += " " * (_LAST - filled)
                start = 15
            elif not quoted and operand and not operand.endswith(",") and text[start:]:
                operand += ","
        end, quoted = operand_end(text, start, quoted)
        operand += text[start:end]
        remarks += text[end:].split()
        filled = min(len(text), _LAST)
    return _Parts(head, operand, remarks, comments)


def _hlasm_parts(lines: Sequence[str]) -> _Parts:
    first = lines[0]
    if first.startswith("*"):
        return _Parts((first[:_LAST].rstrip(),), "", [], [])
    found = re.match(r"(\S*)\s*(\S*)\s*", first)
    head = found.groups() if found else (first,)
    operand, remarks = "", []
    ended = False
    for index, line in enumerate(lines):
        whole = line[:_LAST + 1].rstrip() if re.fullmatch(r"[0-9]{8}", line[72:80]) else line
        marked = whole[_LAST:_LAST + 1].strip() != "" and (
            index < len(lines) - 1 or len(whole) == _LAST + 1 and whole[_LAST - 1] == " ")
        if marked:
            whole = whole[:_LAST]
        if index == 0:
            start = found.end() if found else len(whole)
        else:
            start = len(whole) - len(whole.lstrip())
            if start > 15 and hlasm_field(operand)[1]:
                start = 15
        before = len(operand)
        if ended and not operand.endswith(","):
            remarks += whole[start:].split()
            continue
        joined = operand + whole[start:]
        end = hlasm_field(joined)[0]
        ended = end < len(joined) or len(whole) < _LAST
        operand = joined[:end]
        remarks += joined[max(end, before):].split()
    return _Parts(head, operand, remarks, [])


def _same_statement(language: str, old: _Unit, new: _Unit, findings: Sequence[Finding]) -> bool:
    if language == "JCL":
        before, after = _jcl_parts(old.lines), _jcl_parts(new.lines)
    else:
        before, after = _hlasm_parts(old.lines), _hlasm_parts(new.lines)
    if before.head != after.head or before.comments != after.comments:
        return False
    if language == "HLASM":
        # A remark that ran into column 72 may be shorter; it is no part of the program.
        return (before.operand.rstrip(",") == after.operand.rstrip(",")
                and after.remarks == before.remarks[:len(after.remarks)])
    # A blank after a comma inside brackets ended the operand; the rest was read as a comment.
    while before.remarks and before.operand.endswith(",") and before.operand.count("(") > before.operand.count(")"):
        before.operand += before.remarks.pop(0)
    fixes = [finding.fix for finding in findings]
    return before.remarks == after.remarks and _within(
        before.operand.rstrip(","), after.operand.rstrip(","),
        "'" * ("'" in fixes) + "()" * ("()" in fixes), "()" * ("()" in fixes), 3 if "()" in fixes else 1)


def _reach(lines: Sequence[str], finding: Finding) -> range:
    """The lines in which a missing quote, bracket or comment end may be put in (REXX and C)."""
    last = first = finding.at or finding.line
    if finding.fix == "*/":
        while last < len(lines) and lines[last].lstrip().startswith("*"):
            last += 1
    elif finding.fix in (")", "]"):
        while last < len(lines) and not re.search(r"[;{]", lines[last - 1]):
            last += 1
    return range(first, last + 1)


def _same_line(old: str, new: str, findings: Sequence[Finding]) -> bool:
    if any(finding.fix == "*/" for finding in findings) and new.endswith("*/"):
        return new[:-2].rstrip() == old
    characters = "".join(finding.fix for finding in findings if len(finding.fix) == 1)
    return _within(old, new, characters, "", len(characters))


def _closes(language: str, line: str, last: int, open_: list[Finding], old: Sequence[str]) -> bool:
    """Whether line is the closing statement of an earlier finding, which it then settles."""
    for finding in open_:
        pattern = _CLOSING.get((language, finding.fix))
        found = pattern.fullmatch(line) if pattern is not None else None
        if found is None or last < finding.line or len(line) > _LAST:
            continue
        if finding.fix == "*/" and last != _reach(old, finding)[-1]:
            continue
        name = (found[1] or "").upper()
        # A name on an END is the loop's own, or the section's.
        named = old[finding.line - 1] if language == "REXX" else "\n".join(old)
        if name and name not in re.findall(r"[A-Z0-9@#$_!?.]+", named.upper()):
            continue
        open_.remove(finding)
        return True
    return False


def only_form_changed(before: Check, after: Check, first: str, corrected: str) -> bool:
    """Whether corrected is first with nothing but its findings' form set right. The two checks are
    those of the two texts."""
    language = before.language
    old, new = first.split("\n"), corrected.split("\n")
    if language == "JCL":
        old, new = dedented(old), dedented(new)
    old, new = [line.rstrip() for line in old], [line.rstrip() for line in new]
    left, right = _units(before, old), _units(after, new)
    mendable = [finding for finding in before.findings if finding.fix]
    open_ = list(mendable)
    at = last = 0
    for unit in right:
        if at < len(left):
            was = left[at]
            if language in ("JCL", "HLASM"):
                named = [finding for finding in mendable if was.first <= (finding.at or finding.line) <= was.last]
                same = was.lines == unit.lines or bool(named) and _same_statement(language, was, unit, named)
                same = same and (was.first in before.data) == (unit.first in after.data)
            else:
                named = [finding for finding in mendable if was.first in _reach(old, finding)]
                same = _same_line(was.lines[0], unit.lines[0], named)
            if same:
                at, last = at + 1, was.last
                continue
        statement = language not in ("JCL", "HLASM") or unit.first in after.heads
        if len(unit.lines) > 1 or not statement or not _closes(language, unit.lines[0], last, open_, old):
            return False
    return at == len(left)
