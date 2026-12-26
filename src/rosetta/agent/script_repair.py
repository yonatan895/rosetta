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
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import zip_longest
from textwrap import TextWrapper
from typing import Final

from rosetta.agent.script_check import (
    _BEHIND_16,
    _FIELD_MACROS,
    _KEYWORD_RE,
    _LABEL,
    _LAST,
    _MACHINE,
    _NO_OPERAND,
    _PLAIN,
    _QUIET_MACROS,
    _REGISTER_RE,
    _REXX_COMMENT_RE,
    _RUNS_PAST,
    _SYMBOL_RE,
    _UNDEFINED,
    _WITH_SYMBOLS,
    Check,
    Finding,
    _balanced,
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


def _goes_on(remark: str, comma: bool) -> bool:
    """Whether what stands behind the blank that ends an operand can be more of it: then the blank may be one too many."""
    return re.match(r"\S*[,(]|(?:\d*[A-Z](?:L\d+)?)?'" if comma else r",|[-+*/][\w(]", remark) is not None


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
_OPERAND_RE = re.compile(r"(?!\d+\.$)[\w@#$&(=',](?!\*)[^:;\"?!]*$|" + _KEYWORD_RE.pattern + "|.?'", re.IGNORECASE)  # a * can begin a comment
_LONE_MARK_RE = re.compile(r"(.*?)(?:(?:^|\s{2,})[Xx*+-])+")  # a mark, wherever it stands behind the operand
_JOINED_MARK_RE = re.compile(r".*=.*,[*+-]")  # right behind the comma of a keyword operand
# With one of these the assembler has other columns, or it does not read each line as a statement.
_OTHER_LINES: Final = {"ICTL", "AGO", "AIF", "AREAD", "AINSERT", "REPRO"}
_AS_BASE_RE = re.compile(r"\((?:[^()]*,)?R(?:1[0-5]|[0-9])\)")  # in an address
_USED_RE = re.compile(r"(?<![\w@#$&.'])R(?:1[0-5]|[0-9])(?![\w@#$'=])")
_BORDER: Final = "*-=_+ "
_NO_MARK: Final = "',()=.&"  # in column 72 one of these is text
_NO_WORDS: Final = _NO_OPERAND | {"DC", "DS", "EQU", "ORG", "YREGS"}  # of a sentence
_OWN: Final = _ORDINARY | _QUIET_MACROS | _FIELD_MACROS | _NO_WORDS | {"COPY"}
_REGISTERS: Final = {"BASSM", "BSM", "CKSM", "CLCL", "CLCLE", "CLST", "EPSW", "IPM", "MVCL", "MVCLE", "MVST", "SPM", "SRST"}  # all operands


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
    """Whether a line can be nothing but the next operand, because its first word is no operation and has an operand's form."""
    text = lines[at].strip() if at < len(lines) and lines[at].startswith(" ") else ""
    word = text[:_hlasm_field(text, 0, False)[0]]
    return _OPERATION_RE.fullmatch(word) is None and _OPERAND_RE.match(word) is not None


def _is_own(lines: Sequence[str], at: int, names: AbstractSet[str]) -> bool:
    """Whether a line that the assembler reads as a part of the one before, for the sign in its column 72, is none for
    certain: a comment, nothing, or a statement that cannot be the words of a remark, as COPY R1 TO R2 can: where two
    blanks stand before its operand, or signs in it."""
    line = lines[at] if at < len(lines) else ""
    if not line or line.startswith(("*", ".*")):
        return True
    if (found := _HEAD_RE.match(line)) is None or (operation := found[1].upper()) not in _OWN:
        return False
    start = found.end()
    end, quoted, outside = _hlasm_field(line, start, False)
    operand, wide = line[start:end], start == len(line) or line[start - 2:start] == "  "
    signs = re.search(r"[,('=*].", operand) is not None
    if len(operation) > 4 and not wide:  # one blank is enough to reach column 16
        return (operation in _NO_WORDS or signs and not quoted and outside.count("(") == outside.count(")")
                or operation in ("AMODE", "RMODE") and line.partition(" ")[0] in names)
    return wide and (operation in _NO_WORDS or signs or operand in names or re.search(r"\d", operand) is not None
                     or operation == "END" and not operand)


def _is_behind(line: str) -> bool:
    """Whether a line that begins behind column 16 can be a statement or a comment, and not the next operand."""
    words = line.split(None, 2)
    return line[15:16] == " " and (_OPERAND_RE.match(words[0]) is None or _OPERATION_RE.fullmatch(words[0]) is not None
                                   and (len(words) > 1 or words[0].upper() in _OWN))


def _hlasm_statement(lines: Sequence[str], first: int, names: AbstractSet[str]) -> tuple[int, list[str]] | None:
    """Where the statement that begins in this line ends, and its new lines. It is read without regard to
    columns: an operand ends at its first blank, and behind a comma the next line belongs to it when that can
    be nothing else. None when there are two ways to read it. `names`: what stands in column 1 of the text."""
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
            end, still, _ = _hlasm_field(text, start, quoted)
            if end > _LAST and line[_LAST] not in _NO_MARK:
                # The operand fills the line. In column 72 stands more of it, or a mark, with a name of the text behind it?
                if len(line) == _LAST + 1 and line[_LAST - 1] == ",":
                    text, end = line[:_LAST], _LAST  # a mark, if an operand follows
                elif len(line) == _LAST + 1 or len(line) == RECORD and line[_LAST + 1:].isalnum():
                    return None
            elif _JOINED_MARK_RE.fullmatch(text, start, end) and not right and _only_operand(lines, at + 1):
                end -= 1
            quoted = still
        operand += text[start:end]
        remark = text[end:].strip()
        filled, comma = right and end == _LAST, operand.endswith(",") and operand != ","
        # Behind the blank: a remark, or the next operand?
        if _goes_on(remark, comma) or _KEYWORD_RE.match(remark) and (comma or operation not in _ORDINARY):
            return None
        if (comma or len(line) == _LAST + 1) and (lone := _LONE_MARK_RE.fullmatch(remark)):
            remark = lone[1]
        parts.append(_Part(text[:start] if at == first else " " * 15, text[start:end], remark,
                           len(text) - len(text[end:].lstrip())))
        at += 1
        if not (filled or comma):
            break
        if quoted and not filled or not right and not _only_operand(lines, at) or comma and right and _is_behind(lines[at]):
            return None
        start = len(lines[at]) - len(lines[at].lstrip()) if comma and not quoted else 15
    outside = _hlasm_field(operand, 0, False)[2]
    if (quoted or right or outside.count("(") != outside.count(")")
            or line[_LAST:_LAST + 1].strip() and not _is_own(lines, at, names)):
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
    begins, names = [read.number for read in reader.out], {line.partition(" ")[0] for line in cards} - {""}
    for number in sorted({finding.line for finding in reader.check.findings} | _too_long(cards)):
        if cards[number - 1].startswith(("*", ".*")):
            line, behind = cards[number - 1], "".join(cards[number:number + 1])
            # Else the comment can go on there, or it is a statement, as *PROCESS is for the assembler.
            if (number > text.at and (behind[:15].strip() or not behind) and line[1:2] in _BORDER
                    and (not line[_LAST:_LAST + 1].strip() or not line.strip(_BORDER) or _is_own(cards, number, names))):
                text.replace(number - 1, number, _shorter(line))
        elif place := bisect_right(begins, number):
            while place > 1 and _only_operand(cards, begins[place - 1] - 1):
                place -= 1
            first = begins[place - 1] - 1
            if first >= text.at and (read := _hlasm_statement(cards, first, names)):
                text.replace(first, *read)
    return text.whole()


def _hlasm_labels(lines: list[str]) -> list[str]:
    """The labels that the check calls wrong, in their form. With a colon it is one if a statement uses it: any other
    can be the first word of a remark. Alone in its line one gets DS 0H, if a branch goes to it and a machine
    instruction follows: before data that would give it another length, before a macro perhaps another address, and a field
    that has lost its DS is no place in the code."""
    told = _texts("hlasm", lines)
    reader = _HlasmReader(Check("HLASM"))
    reader.read(lines)
    names, new = Counter(_meant_label(read) or read.name for read in reader.out), list(lines)
    uses = [(read.operation, set(_SYMBOL_RE.findall(_hlasm_field(read.operand.upper(), 0, False)[2])))
            for read in reader.out if read.operation in _MACHINE | _WITH_SYMBOLS | {"DC"}]
    used = set[str]().union(*(names for _, names in uses))
    targets = set[str]().union(*(names for operation, names in uses if operation in _MACHINE and operation[0] in "BJ"))
    for read, behind in zip_longest(reader.out, reader.out[1:]):
        label, line = _meant_label(read), lines[read.number - 1]
        if _LABEL.format(label) not in told or names[label] > 1:
            continue
        if not read.name:
            indent = len(line) - len(line.lstrip())
            line = line[indent:indent + len(label)] + " " * indent + line[indent + len(label):]
        elif read.operation:
            line = line.replace(":", " ", 1) if label in used else line
        elif label in targets and behind and behind.operation in _MACHINE and _card(line).upper() == read.name:
            head = f"{line[:len(label)]:<8} DS    0H"
            line = head + line[len(head):] if len(head) <= _LAST else line
        new[read.number - 1] = line
    return new


def _all_registers(operation: str) -> bool:
    """Whether the last operand of a machine instruction is a register, and no address or number."""
    return operation in _REGISTERS or operation in _MACHINE and operation.endswith("R") and operation != "TR"


def _hlasm_registers(lines: list[str]) -> list[str]:
    """An EQU for each register name that is used and not defined, when the check is certain of one of them, one is
    used as a register, and the module does not number them in a way of its own."""
    if _texts("hlasm", lines).isdisjoint(_UNDEFINED.format(f"R{number}") for number in range(16)):
        return lines
    reader = _HlasmReader(Check("HLASM"))
    reader.read(lines)
    own = {name: (read.operation, read.operand.split(",")[0]) for read in reader.out
           if _REGISTER_RE.fullmatch(name := _meant_label(read) or read.name)}
    ends = [read.number for read in reader.out if read.operation == "END"]
    # Behind LR, for USING or in the brackets of an address it is one; MVC R1,R2 alone can mean two fields that are not there.
    certain = any(_all_registers(read.operation) and _USED_RE.match(read.operand.upper())
                  or read.operation in _OWN and (_USED_RE if read.operation == "USING" else _AS_BASE_RE).search(read.operand.upper())
                  for read in reader.out)
    # And with an EQU nobody would see that B R1 is no BR R1.
    wrong = any(read.operation in _MACHINE and not _all_registers(read.operation)
                and _REGISTER_RE.fullmatch(read.operand.upper().rpartition(",")[2]) for read in reader.out)
    if wrong or not certain or len(ends) != 1 or any(told != ("EQU", name[1:]) for name, told in own.items()):
        return lines
    used = {name for read in reader.out
            for name in _USED_RE.findall(_hlasm_field(read.operand.upper(), 0, False)[2])}
    numbers = sorted(int(name[1:]) for name in used - own.keys())
    return [*lines[:ends[0] - 1], *(f"{f'R{number}':<8} EQU   {number}" for number in numbers),
            *lines[ends[0] - 1:]]


# ---- REXX -------------------------------------------------------------------------------------

# A /* that opens no comment for certain: in the sign of a comment in JCL, in quotes, and before a comma or a bracket.
_PLAIN_MARK_RE = re.compile(r"(?<=/)/\*|(?<=')/\*(?=')|(?<=\")/\*(?=\")|/\*(?=[,;)])")
_RUN_RE = re.compile(r"([-*=_+#. ])\1{3,}")
_TEMPLATE_RE = re.compile(r"\b(?:PARSE|PULL|ARG)\b(?!\()", re.IGNORECASE)  # a string there is a pattern
_NAMED_RE = re.compile(r"\b(?:CALL|SIGNAL|ADDRESS)\s*$", re.IGNORECASE)  # and behind these it is a name
# An exec that reads its own lines, and not only the one that has failed.
_OWN_LINES_RE = re.compile(r"\bSOURCELINE\b(?!\s*\(\s*SIGL\s*\))", re.IGNORECASE)


def _rexx_comments(lines: list[str]) -> list[str]:
    """A /* that is plainly the text of a comment gets a blank, so that the comment ends at its first */. With more behind
    that in the line, or with another */ before the next comment, this need not be the end that was meant; a line that
    begins with the sign can be a comment of its own; and behind a / the sign is the text of a comment that has ended."""
    code, at = "\n".join(lines), 0
    while (opened := next((start for kind, start, _ in _rexx_parts(code[at:]) if kind == "open"), None)) is not None:
        at += opened
        start, end = at + 2, code.find("*/", at + 2)
        text, behind = code[start:end], code[end + 2:]
        marks, following = text.count("/*"), _REXX_COMMENT_RE.search(behind)
        if (end < 0 or not marks or len(_PLAIN_MARK_RE.findall(text)) < marks or behind.partition("\n")[0].strip()
                or following is not None and following[0] == "*/" or re.search(r"\n\s*//?\*", text) or code[:at].endswith("/")):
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
            out += _rexx_clause(code[first:start].split("\n"), first == 0)
            first = end
        if kind not in ("blank", "comment"):
            last = code[start:end]
    return [*out, *_rexx_clause(code[first:].split("\n"), first == 0)]


def _rexx_clause(lines: list[str], top: bool) -> list[str]:
    """`top`: the first of these lines is the first one of the exec."""
    at = 0
    while at < len(lines):
        behind = len(lines) - at - 1  # so many lines stay as they are, whatever becomes of this one
        new = lines
        while at < len(new) - behind:
            if len(new[at]) <= RECORD:
                at += 1
            elif (step := _rexx_line(new, at, top)) is not None:
                at, new = step
            else:
                break
        else:
            lines = new
        at = len(lines) - behind
    return lines


def _rexx_line(lines: list[str], at: int, top: bool) -> tuple[int, list[str]] | None:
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
    top = top and not clause  # line 1 says that this is an exec: nothing goes before it, and a remark in it is divided
    if top and kind == "comment" and line[:max(0, start)].rstrip().endswith(","):
        return None
    if not top and kind == "comment" and start > indent and end == len(line):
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
    if broken is None or top and "REXX" in line.upper() and "REXX" not in broken[0].upper():
        return None
    return at, [*lines[:at], *broken, *lines[at + 1:]]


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
        if (kind == "string" and line[end:end + 1].upper() not in ("X", "B", "(") and cut > len(lead) + 1
                and not _NAMED_RE.search(line[:start]) and line[start + 1:cut].strip() and line[cut:end - 1].strip()):
            return f"{line[:cut]}{line[start]} || ,", f"{lead}{line[start]}{line[cut:]}"
    return None


# ---- JCL --------------------------------------------------------------------------------------

_JCL_HEAD_RE = re.compile(r"//\S*\s+(JOB|EXEC|DD|OUTPUT|PROC|SET|INCLUDE|JCLLIB)\s+")
_NEXT: Final = "//" + " " * 13


def _jcl_comment(text: str, column: int) -> list[str]:
    return _wrapped(text, "//* ")


def _jcl_remark(line: str) -> bool:
    """Whether a line of comment is nothing else: with a letter or a sign behind the //*, or with the %% of a variable, it
    can be a statement for JES3, or for a scheduler."""
    return line[3:4] in ("", " ", "*", "-", "=", "_") and "%%" not in line


def _jcl_shorter(line: str) -> list[str]:
    text = line[3:]
    if len(line) <= RECORD or not _jcl_remark(line):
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
    parts, operand = list[_Part](), ""
    for number in numbers:
        line = lines[number - 1]
        start = found.end() if number == numbers[0] else len(line) - len(line[2:].lstrip())
        end, quoted = _operand_end(line, start, False)
        comma, remark = line[start:end].endswith(","), line[end:].strip()
        if (not line.startswith("//") or quoted or start == len(line) or number != numbers[-1] and not comma
                or _goes_on(remark, comma) or _KEYWORD_RE.match(remark)
                # A sign in column 72 behind the operand can be a mark, and words behind column 16 can be a remark.
                or len(line) == end == _LAST + 1 and line[_LAST] not in _NO_MARK
                or operand and start > 15 and _balanced(operand) and not (line[start] in "('" and found[1] == "JOB"
                                                                       or _KEYWORD_RE.match(line, start))):
            return None
        operand += line[start:end]
        parts.append(_Part(line[:start] if start < 16 or number == numbers[0] else _NEXT, line[start:end], remark,
                           len(line) - len(line[end:].lstrip())))
    laid = _laid_out(parts, _NEXT, _jcl_comma, _jcl_comment)
    comments = [lines[number - 1] for number in range(numbers[0], numbers[-1]) if number not in numbers]
    if laid is None or not _balanced(operand) or not all(map(_jcl_remark, comments)):
        return None
    between = [part for line in comments for part in _jcl_shorter(line)]
    # Nothing may stand before a JOB statement, or before the first one of a procedure.
    return [*laid[1], *laid[0], *between] if found[1] in ("JOB", "PROC") else [*between, *laid[0], *laid[1]]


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
    # With a number in its first line an exec is read without the columns 73 to 80, and some execs read their own lines.
    kept = form == "rexx" and (any(_card(line) != line for line in text[:1]) or _OWN_LINES_RE.search("\n".join(text)))
    if check is not None and check.language == form.upper() and not kept:
        for step, words in _STEPS.get(form, ()):
            new = step(step(text))  # a line that was read as part of the one before can have a fault of its own
            after = check_script(form, "\n".join(new))
            # A finding that is gone because the check now skips its rule is not put right: dots that begin a line of comment.
            if new != text and after is not None and after.skipped.keys() <= check.skipped.keys():
                changed.append(f"{words} ({_where(text, new)})")
                text, check = new, after
    return Repaired(tuple(text if changed else lines), tuple(changed), tuple(check.findings) if check else ())
