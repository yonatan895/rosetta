# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Puts the form of an HLASM, REXX or JCL text right, without a model (docs/agent.md#script-check).

Pure, like the check beside it: lines in; lines out, in words what was changed, and what the check still
finds. A repair starts only at a fault that the check is certain of, or at a line that is longer than a
record, so every other text stays as it is. It is made only where the text can be read in one way, and it
moves or marks what stands there: what the text says stays the same. All other faults stay findings.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import zip_longest
from textwrap import TextWrapper
from typing import Final

from rosetta.agent.script_check import (
    _BEHIND_16,
    _KEYWORD_RE,
    _LABEL,
    _LAST,
    _MACHINE,
    _NO_OPERAND,
    _PLAIN,
    _REGISTER_RE,
    _RUNS_PAST,
    _SYMBOL_RE,
    _UNDEFINED,
    _WITH_SYMBOLS,
    Check,
    Finding,
    _card,
    _hlasm_field,
    _HlasmReader,
    _meant_label,
    _operand_end,
    _read_jcl,
    _rexx_parts,
    check_script,
)

RECORD: Final = 80  # characters of a line that can be stored
_PLACES: Final = 8  # in one sentence


@dataclass(frozen=True, slots=True)
class Repaired:
    lines: tuple[str, ...]
    changed: tuple[str, ...]  # in words, with the numbers of the new lines; empty when nothing was changed
    findings: tuple[Finding, ...]  # what the check still finds


@dataclass
class _Text:
    """A text of which parts are replaced, from its beginning on."""

    lines: Sequence[str]
    at: int = 0  # how many of them are in `out`
    out: list[str] = field(default_factory=list)
    cards: list[str] = field(init=False)  # the lines without the numbers in their columns 73 to 80

    def __post_init__(self) -> None:
        self.cards = [line if len(line) > RECORD else _card(line) for line in self.lines]

    def replace(self, first: int, end: int, new: Sequence[str]) -> None:
        """The numbers stay where they are. Nothing is replaced where a number can be the end of a word, or has no room."""
        old = list(zip(self.lines[first:end], self.cards[first:end], strict=True))
        numbers = [line[_LAST + 1:] if line != card else "" for line, card in old][:len(new)]
        if (any(line != card and " " not in line[_LAST - 1:_LAST + 1] for line, card in old)
                or any(number and len(line) > _LAST + 1 for line, number in zip(new, numbers, strict=False))):
            return
        self.out += [*self.lines[self.at:first],
                     *(f"{line:<{_LAST + 1}}{number}" if number else line
                       for line, number in zip_longest(new, numbers, fillvalue=""))]
        self.at = end

    def whole(self) -> list[str]:
        return [*self.out, *self.lines[self.at:]]


@dataclass
class _Part:
    """What one line holds of a statement of JCL or HLASM."""

    head: str  # up to the operand
    operand: str
    remark: str
    column: int  # where the remark begins


def _wrapped(text: str, head: str) -> list[str]:
    return TextWrapper(_LAST, initial_indent=head, subsequent_indent=head, break_on_hyphens=False).wrap(text)


def _laid_out(parts: Sequence[_Part], head: str, cut: Callable[[str], int],
              comment: Callable[[str, int], list[str]]) -> tuple[list[str], list[str]] | None:
    """The remarks that have no room behind their operand, as lines of comment, and the statement's lines.
    `head` begins a line that is added; `cut` says how much of a long operand stays in its line."""
    above, out = list[str](), list[str]()
    for part in parts:
        line, rest = part.head, part.operand
        while len(line) + len(rest) > _LAST:
            most = cut(rest[:max(0, _LAST - len(line))])
            if not most:
                return None
            out.append(line + rest[:most])
            line, rest = head, rest[most:]
        line = (line + rest).rstrip()
        column = min(part.column, _LAST - len(part.remark))
        if part.remark and column > len(line):
            line = f"{line:<{column}}{part.remark}"
        elif part.remark:
            above += comment(part.remark, column)
        out.append(line)
    return above, out


# ---- HLASM ------------------------------------------------------------------------------------

# Only the operand of a macro call may go on behind a comma that stands before column 71.
_ORDINARY: Final = _MACHINE | _PLAIN | _WITH_SYMBOLS
_LINES_MAX: Final = 10  # of an ordinary statement
_HEAD_RE = re.compile(r"\S*\s+(\S+)\s*")
_OPERATION_RE = re.compile(r"[A-Z@#$_&][\w@#$&.]*", re.IGNORECASE)
_LONE_MARK_RE = re.compile(r"(.*?)(?:(?:^|\s{2,})[Xx*+-])+")  # a mark, wherever it stands behind the operand
_JOINED_MARK_RE = re.compile(r".*=.*,[*+-]")  # right behind the comma of a keyword operand
# With one of these the assembler has other columns, or it does not read each line as a statement.
_OTHER_LINES: Final = {"ICTL", "AGO", "AIF", "AREAD", "AINSERT", "REPRO"}
_USED_RE = re.compile(r"(?<![\w@#$&.'])R(?:1[0-5]|[0-9])(?![\w@#$'=])")
_BORDER: Final = "*-=_+ "


def _hlasm_comment(text: str, column: int) -> list[str]:
    text = text.lstrip("* ")
    if len(text) < _LAST - 1:
        return [f"{'*':<{max(2, min(column, _LAST - len(text)))}}{text}".rstrip()]
    return _wrapped(text, "* ")


def _shorter(line: str) -> list[str]:
    """A line of comment that ends before column 72: the border of a box moves to the left, words go to a
    line below."""
    if not line[_LAST - 1:].strip(_BORDER) or not line[_LAST - 2:].strip(" X"):  # or the mark of a statement that was put out
        return [line[:_LAST - 1] + line[-1]]
    mark = ".*" if line.startswith(".*") else "*"
    text = line[len(mark):].rstrip(_BORDER) if line.endswith(" *") else line[len(mark):]
    return _wrapped(text.strip(), mark + " " * max(1, len(text) - len(text.lstrip())))


def _only_operand(lines: Sequence[str], at: int) -> bool:
    """Whether a line can be nothing but the next operand, because its first word is no operation."""
    text = lines[at].strip() if at < len(lines) and lines[at].startswith(" ") else ""
    return text != "" and _OPERATION_RE.fullmatch(text[:_hlasm_field(text, 0, False)[0]]) is None


def _hlasm_statement(lines: Sequence[str], first: int) -> tuple[int, list[str]] | None:
    """Where the statement that begins in this line ends, and its new lines. It is read without regard to
    columns: an operand ends at its first blank, and behind a comma the next line belongs to it when that can
    be nothing else. None when there are two ways to read it."""
    found = _HEAD_RE.match(lines[first])
    # The operands of EXEC CICS and EXEC SQL have blanks between them.
    if found is None or found[1].upper() == "EXEC" or _OPERATION_RE.fullmatch(found[1]) is None:
        return None
    operation, at, start, operand, quoted = found[1].upper(), first, found.end(), "", False
    parts: list[_Part] = []
    while True:
        line = lines[at]
        # Here the assembler goes on in the next line, as it was meant.
        right = (len(line) == _LAST + 1 and at + 1 < len(lines)
                 and not lines[at + 1][:15].strip() and lines[at + 1].strip() != "")
        text, end = line[:_LAST] if right else line, start
        if operation not in _NO_OPERAND:
            end, quoted, _ = _hlasm_field(text, start, quoted)
            if _JOINED_MARK_RE.fullmatch(text, start, end) and not right and _only_operand(lines, at + 1):
                end -= 1
        operand += text[start:end]
        remark = text[end:].strip()
        filled, comma = right and end == _LAST, operand.endswith(",") and operand != ","
        # A keyword behind a blank: a remark, or the next operand of a macro call?
        if _KEYWORD_RE.match(remark) and (comma or operation not in _ORDINARY):
            return None
        if (comma or len(line) == _LAST + 1) and (lone := _LONE_MARK_RE.fullmatch(remark)):
            remark = lone[1]
        parts.append(_Part(text[:start] if at == first else " " * 15, text[start:end], remark,
                           len(text) - len(text[end:].lstrip())))
        at += 1
        if not (filled or comma):
            break
        if quoted and not filled or not right and not _only_operand(lines, at):
            return None
        start = len(lines[at]) - len(lines[at].lstrip()) if comma and not quoted else 15
    if quoted or right:
        return None
    above = list[str]()
    if ordinary := operation in _ORDINARY:
        above = [line for part in parts[:-1] if part.remark for line in _hlasm_comment(part.remark, part.column)]
        parts = [_Part(parts[0].head, operand, parts[-1].remark, parts[-1].column)]
    laid = _laid_out(parts, " " * 15, lambda piece: len(piece) if ordinary else _last_comma(piece) or len(piece),
                     _hlasm_comment)
    if laid is None or ordinary and len(laid[1]) > _LINES_MAX:
        return None
    return at, [*above, *laid[0], *(f"{line:<{_LAST}}X" for line in laid[1][:-1]), laid[1][-1]]


def _last_comma(piece: str) -> int:
    """How much of a piece of operand goes up to its last comma outside a string; 0 without one."""
    return next((place for place in range(len(piece), 0, -1)
                 if piece[place - 1] == "," and not _hlasm_field(piece[:place], 0, False)[1]), 0)


def _hlasm_columns(lines: list[str]) -> list[str]:
    reader, text = _HlasmReader(Check("HLASM")), _Text(lines)
    cards = text.cards
    reader.read(cards)
    if reader.check.skipped or not _OTHER_LINES.isdisjoint(read.operation for read in reader.out):
        return lines
    begins = [read.number for read in reader.out]
    for number in sorted({finding.line for finding in reader.check.findings} | _too_long(cards)):
        if cards[number - 1].startswith(("*", ".*")):
            behind = "".join(cards[number:number + 1])
            if number > text.at and (behind[:15].strip() or not behind):  # else the comment goes on there
                text.replace(number - 1, number, _shorter(cards[number - 1]))
        elif place := bisect_right(begins, number):
            while place > 1 and _only_operand(cards, begins[place - 1] - 1):
                place -= 1
            first = begins[place - 1] - 1
            if first >= text.at and (read := _hlasm_statement(cards, first)):
                text.replace(first, *read)
    return text.whole()


def _hlasm_labels(lines: list[str]) -> list[str]:
    """The labels that the check calls wrong, in their form. Alone in its line one gets DS 0H, if a branch goes to it and a
    machine instruction follows: before data that would give it another length, before a macro perhaps another address,
    and a field that has lost its DS is no place in the code."""
    told = _texts("hlasm", lines)
    reader = _HlasmReader(Check("HLASM"))
    reader.read(lines)
    names, new = Counter(_meant_label(read) or read.name for read in reader.out), list(lines)
    targets = {name for read in reader.out if read.operation in _MACHINE and read.operation[0] in "BJ"
               for name in _SYMBOL_RE.findall(read.operand.upper())}
    for read, behind in zip_longest(reader.out, reader.out[1:]):
        label, line = _meant_label(read), lines[read.number - 1]
        if _LABEL.format(label) not in told or names[label] > 1:
            continue
        if not read.name:
            indent = len(line) - len(line.lstrip())
            line = line[indent:indent + len(label)] + " " * indent + line[indent + len(label):]
        elif read.operation:
            line = line.replace(":", " ", 1)
        elif label in targets and behind and behind.operation in _MACHINE and _card(line).upper() == read.name:
            head = f"{line[:len(label)]:<8} DS    0H"
            line = head + line[len(head):] if len(head) <= _LAST else line
        new[read.number - 1] = line
    return new


def _hlasm_registers(lines: list[str]) -> list[str]:
    """An EQU for each register name that is used and not defined, when the check is certain of one of them and
    the module does not number them in a way of its own."""
    if _texts("hlasm", lines).isdisjoint(_UNDEFINED.format(f"R{number}") for number in range(16)):
        return lines
    reader = _HlasmReader(Check("HLASM"))
    reader.read(lines)
    own = {name: (read.operation, read.operand.split(",")[0]) for read in reader.out
           if _REGISTER_RE.fullmatch(name := _meant_label(read) or read.name)}
    ends = [read.number for read in reader.out if read.operation == "END"]
    if len(ends) != 1 or any(told != ("EQU", name[1:]) for name, told in own.items()):
        return lines
    used = {name for read in reader.out
            for name in _USED_RE.findall(_hlasm_field(read.operand.upper(), 0, False)[2])}
    numbers = sorted(int(name[1:]) for name in used - own.keys())
    return [*lines[:ends[0] - 1], *(f"{f'R{number}':<8} EQU   {number}" for number in numbers),
            *lines[ends[0] - 1:]]


# ---- REXX -------------------------------------------------------------------------------------

_PLAIN_MARK_RE = re.compile(r"(?<=/)/\*|/\*(?=[,).;'\"])")
_RUN_RE = re.compile(r"([-*=_+#. ])\1{3,}")
_TEMPLATE_RE = re.compile(r"\b(?:PARSE|PULL|ARG)\b(?!\()", re.IGNORECASE)  # a string there is a pattern


def _rexx_comments(lines: list[str]) -> list[str]:
    """A /* that is plainly the text of a comment gets a blank, so that the comment ends at its first */."""
    code, at = "\n".join(lines), 0
    while (opened := next((start for kind, start, _ in _rexx_parts(code[at:]) if kind == "open"), None)) is not None:
        at += opened
        start, end = at + 2, code.find("*/", at + 2)
        text = code[start:end]
        marks = text.count("/*")
        if end < 0 or not marks or "\n" in text and len(_PLAIN_MARK_RE.findall(text)) < marks:
            break
        new = text.replace("/*", "/ *")
        if "\n" not in text and new.endswith(" " * (marks + 1)):
            new = new[:-marks]
        code = code[:start] + new + code[end:]
    return code.split("\n")


def _rexx_records(lines: list[str]) -> list[str]:
    """Clause by clause: only the lines that a comma or a comment joins to a line say how it is divided."""
    code, out, first, last = "\n".join(lines), list[str](), 0, ""
    for kind, start, end in _rexx_parts(code):
        if code[start:end] == "\n" and last != ",":
            out += _rexx_clause(code[first:start].split("\n"))
            first = end
        if kind not in ("blank", "comment"):
            last = code[start:end]
    return [*out, *_rexx_clause(code[first:].split("\n"))]


def _rexx_clause(lines: list[str]) -> list[str]:
    at = 0
    while at < len(lines):
        behind = len(lines) - at - 1  # so many lines stay as they are, whatever becomes of this one
        new = lines
        while at < len(new) - behind:
            if len(new[at]) <= RECORD:
                at += 1
            elif (step := _rexx_line(new, at)) is not None:
                at, new = step
            else:
                break
        else:
            lines = new
        at = len(lines) - behind
    return lines


def _rexx_line(lines: list[str], at: int) -> tuple[int, list[str]] | None:
    """The text with less of this line in one line, and from where on to look at it again."""
    begin, line = sum(len(before) + 1 for before in lines[:at]), lines[at]
    code = "\n".join(lines)
    every = list(_rexx_parts(code))
    parts = [(kind, start - begin, end - begin) for kind, start, end in every
             if end > begin and start < begin + len(line)]
    kind, start, end = parts[-1]
    if kind in ("open", "quote") or parts[0][1] < 0 and parts[1:]:
        return None
    # A row of blanks or of border characters has more of them than it needs.
    over = len(line) - RECORD
    rows = [(row.end() - row.start(), row.start()) for part, first, last in parts if part in ("blank", "comment")
            for row in _RUN_RE.finditer(line, max(0, first), min(last, len(line)))]
    if rows and (row := max(rows))[0] >= over + 3:
        return at + 1, [*lines[:at], line[:row[1]] + line[row[1] + over:], *lines[at + 1:]]
    # The clause begins in this line, or in one before that ends with a comma.
    clause, signs = at, [code[first:last] for part, first, last in every
                         if last <= begin and part not in ("blank", "comment")]
    while signs[-2:] == [",", "\n"]:
        signs = signs[:len(signs) - 1 - signs[-2::-1].index("\n")] if "\n" in signs[:-1] else []
        clause -= 1
    indent = len(line) - len(line.lstrip())
    if kind == "comment" and start > indent and end == len(line):
        remark = " " * max(0, min(indent, RECORD - end + start)) + line[start:]
        return clause, [*lines[:clause], remark, *lines[clause:at], line[:start].rstrip(), *lines[at + 1:]]
    if kind == "comment":
        lead = " " * (start + 3) if start >= 0 else " " * indent + "* " * line.lstrip().startswith("* ")
        cut = line.rfind(" ", max(start + 3, len(lead)), RECORD + 1)
        broken = (line[:cut].rstrip(), lead + line[cut:].lstrip()) if cut >= 0 else None
    else:
        lead = " " * (indent if clause < at else indent + 2)
        template = _TEMPLATE_RE.search("\n".join(lines[clause:at + 1])) is not None
        alone = any(part == "string" and last - first > RECORD - len(lead) for part, first, last in parts)
        broken = None if alone else _rexx_break(line, parts, lead)
        broken = broken or (None if template else _rexx_cut(line, parts, lead))
    return None if broken is None else (at, [*lines[:at], *broken, *lines[at + 1:]])


def _rexx_break(line: str, parts: Sequence[tuple[str, int, int]], lead: str) -> tuple[str, str] | None:
    """The line in two, with a comma behind the first: at a blank, behind || or behind a comma, if possible so
    that the rest fits into one line, and in few brackets. The comma and the end of the line are a blank, and one
    more changes nothing there."""
    depth, places = 0, list[tuple[bool, int, int, int]]()
    for kind, start, end in parts:
        char = line[start:end] if kind == "other" else ""
        depth += (char == "(") - (char == ")")
        bars = char == "|" and line[start - 1:end] == "||" and line[end:end + 1] != "|"
        cut = start if kind == "blank" else end
        rest = line[end:].lstrip()
        if ((kind == "blank" or bars or char == ",") and end > len(lead) and cut <= RECORD - 2
                and rest[:1] not in "=<>\\&|+-*/%,"):  # a line that begins with an operator is hard to read
            places.append((len(lead) + len(rest) <= RECORD, -depth, cut, end))
    if not places:
        return None
    *_, cut, end = max(places)
    return f"{line[:cut]} ,", lead + line[end:].lstrip()


def _rexx_cut(line: str, parts: Sequence[tuple[str, int, int]], lead: str) -> tuple[str, str] | None:
    """The line in two within a string, between two of its words: 'a b' is 'a ' || 'b' wherever a value with a
    blank in it can stand."""
    for kind, start, end in reversed(parts):
        cut = line.rfind(" ", start + 1, RECORD - 6) + 1
        if (kind == "string" and line[end:end + 1].upper() not in ("X", "B") and cut > len(lead) + 1
                and line[start + 1:cut].strip() and line[cut:end - 1].strip()):
            return f"{line[:cut]}{line[start]} || ,", f"{lead}{line[start]}{line[cut:]}"
    return None


# ---- JCL --------------------------------------------------------------------------------------

_JCL_HEAD_RE = re.compile(r"//\S*\s+(JOB|EXEC|DD|OUTPUT|PROC|SET|INCLUDE|JCLLIB)\s+")
_NEXT: Final = "//" + " " * 13


def _jcl_comment(text: str, column: int) -> list[str]:
    return _wrapped(text, "//* ")


def _jcl_shorter(line: str) -> list[str]:
    text = line[3:]
    if len(line) <= RECORD or text[:1].isalpha():  # with a letter there it can be a statement for JES3
        return [line]
    return _wrapped(text.strip(), "//*" + " " * max(1, len(text) - len(text.lstrip())))


def _jcl_comma(piece: str) -> int:
    """How much of a piece of operand goes up to its last comma outside apostrophes; 0 without one."""
    return next((place for place in range(len(piece), 0, -1)
                 if piece[place - 1] == "," and not _operand_end(piece[:place], 0, False)[1]), 0)


def _jcl_columns(lines: list[str]) -> list[str]:
    check, text = Check("JCL"), _Text(lines)
    cards = text.cards
    job = _read_jcl(cards, check)
    if all(line[:1] in ("", " ") for line in lines):
        return lines
    statement = {number: first for first, numbers in job.parts.items() for number in range(first, numbers[-1] + 1)}
    wrong = {finding.line for finding in check.findings if finding.text in (_RUNS_PAST, _BEHIND_16)}
    for number in sorted(wrong | _too_long(cards)):
        first = statement.get(number, 0)
        if first > text.at and (new := _jcl_statement(cards, job.parts[first])):
            text.replace(first - 1, job.parts[first][-1], new)
        elif not first and number in job.comments:
            text.replace(number - 1, number, _jcl_shorter(cards[number - 1]))
    return text.whole()


def _jcl_statement(lines: Sequence[str], numbers: Sequence[int]) -> list[str] | None:
    """The new lines of the statement that stands in these."""
    found = _JCL_HEAD_RE.match(lines[numbers[0] - 1])
    if found is None:
        return None
    parts = list[_Part]()
    for number in numbers:
        line = lines[number - 1]
        start = found.end() if number == numbers[0] else len(line) - len(line[2:].lstrip())
        end, quoted = _operand_end(line, start, False)
        comma, remark = line[start:end].endswith(","), line[end:].strip()
        if (not line.startswith("//") or quoted or start == len(line) or number != numbers[-1] and not comma
                or _KEYWORD_RE.match(remark)):
            return None
        parts.append(_Part(line[:start] if start < 16 or number == numbers[0] else _NEXT, line[start:end], remark,
                           len(line) - len(line[end:].lstrip())))
    laid = _laid_out(parts, _NEXT, _jcl_comma, _jcl_comment)
    if laid is None:
        return None
    between = [part for number in range(numbers[0], numbers[-1]) if number not in numbers
               for part in _jcl_shorter(lines[number - 1])]
    # Nothing may stand before a JOB statement.
    return [*laid[1], *laid[0], *between] if found[1] == "JOB" else [*between, *laid[0], *laid[1]]


# ---- all of them ------------------------------------------------------------------------------

_STEPS: Final[dict[str, tuple[tuple[Callable[[list[str]], list[str]], str], ...]]] = {
    "hlasm": (
        (_hlasm_columns, "text was moved into its columns: 1 to 71, a mark in 72, a continued operand from 16 on"),
        (_hlasm_labels, "a label was put right: in column 1, without a colon, with an operation behind it (DS 0H)"),
        (_hlasm_registers, "an EQU was added for each register name that had none")),
    "rexx": (
        (_rexx_comments, "a /* in the text of a comment got a blank, so that the comment ends"),
        (_rexx_records, "lines of more than 80 characters were divided or shortened")),
    "jcl": ((_jcl_columns, "text was moved into its columns: 1 to 71, a continued operand from one of 4 to 16 on"),),
}


def _too_long(lines: Sequence[str]) -> set[int]:
    return {number for number, line in enumerate(lines, 1) if len(line) > RECORD}


def _texts(form: str, lines: Sequence[str]) -> set[str]:
    check = check_script(form, "\n".join(lines))
    return {finding.text for finding in check.findings} if check else set()


def _where(old: Sequence[str], new: Sequence[str]) -> str:
    """The new lines that the old text does not have."""
    places = [f"{start + 1} to {end}" if end > start + 1 else f"{start + 1}"
              for kind, _, _, start, end in SequenceMatcher(None, old, new).get_opcodes()
              if kind != "equal"]
    if len(places) > _PLACES:
        places[_PLACES:] = [f"{len(places) - _PLACES} more"]
    word = "line" if len(places) == 1 and " " not in places[0] else "lines"
    return f"{word} {', '.join(places[:-1])}{' and ' if places[1:] else ''}{places[-1]}"


def repaired(form: str, lines: Sequence[str]) -> Repaired:
    """The text with its form put right. `form` is a tag of the check; without a repair for it, or when the
    text is of another language, all lines stay as they are."""
    text, changed = [line.rstrip(" ") for line in lines], list[str]()
    check = check_script(form, "\n".join(text))
    # With a number in its first line an exec is read without the columns 73 to 80.
    numbered = form == "rexx" and any(_card(line) != line for line in text[:1])
    if check is not None and check.language == form.upper() and not numbered:
        for step, words in _STEPS.get(form, ()):
            new = step(step(text))  # a line that was read as part of the one before can have a fault of its own
            if new != text:
                changed.append(f"{words} ({_where(text, new)})")
                text = new
        if changed:
            check = check_script(form, "\n".join(text))
    return Repaired(tuple(text if changed else lines), tuple(changed), tuple(check.findings) if check else ())
