# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Whether a corrected script differs from the first one only where a finding stands, and there only
in its form (docs/agent.md#script-check).

Pure, beside script_check, whose findings say what may correct them (Finding.fix). Outside the
statements that a finding names every line is the same, trailing blanks aside. A named statement of
JCL or HLASM is read twice, by one reader: the corrected one as the system reads it, with nothing
supplied; the first one with the forgiveness its findings ask for, and only in their lines. Both
have to give the same name, operation, operands and remarks. In REXX and C a line may only gain the
quote or bracket a finding misses. No statement goes, and only the closing one that a finding misses
may come.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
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
class _Read:
    """A statement of JCL or HLASM as it was read, or one line that is none."""

    last: int  # the index of its last line
    head: tuple[str, ...] = ()
    operand: str = ""
    remarks: list[str] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)  # comment lines between its lines
    # The system does not read these lines as one whole statement.
    broken: bool = False
    # A comma at its end that nothing follows, as a finding says.
    dangling: bool = False
    # How many of the remarks end before column 72, when the last of them ran into it.
    fitting: int | None = None


@dataclass
class _Forgiven:
    """What the findings on the first version let its reader pass over; the corrected one has none."""

    first_version: bool = False
    lines: frozenset[int] = frozenset()  # the indexes of the lines that a finding on columns names
    heads: dict[int, int] = field(default_factory=dict)  # Check.heads, by index
    ends: dict[int, int] = field(default_factory=dict)  # a statement's first line -> its last

    @classmethod
    def by(cls, check: Check) -> _Forgiven:
        heads = {line - 1: head - 1 for line, head in sorted(check.heads.items())}
        return cls(True, frozenset(finding.line - 1 for finding in check.findings if finding.fix == "layout"),
                   heads, {head: line for line, head in heads.items()})

    def joins(self, index: int, first: int) -> bool:
        return index in self.lines and self.heads.get(index) == first


_STRICT: Final = _Forgiven()


def _odd_place(text: str, at: int, closes: bool | None = None) -> bool:
    """Whether nobody loses a quote or bracket there: inside a word, a closing quote with the rest of
    a text after it, an opening one with a text before it."""
    if at and re.match(r"\w\w", text[at - 1:at + 1]):
        return True
    if closes is None:
        return False
    if closes and text[at - 1] in "'\"":  # an empty text
        return re.match(r"[\s,;)]|$", text[at:]) is None
    return re.match(r"[\w.\\'\"]", text[at:] if closes else text[:at][-1:]) is not None


# ---- JCL --------------------------------------------------------------------------------------

def _jcl_columns(line: str, forgiven: bool) -> tuple[str, bool, str]:
    """The text the system reads of a line, whether column 72 is marked, and what stands beyond."""
    text = card(line)
    marked = text[_LAST:_LAST + 1].strip() != ""
    if forgiven and not (len(text) == _LAST + 1 and text[_LAST - 1] in " ,"):
        return text, False, ""
    if marked and len(text) == _LAST + 1 and (text[_LAST - 1] in " ,"):
        return text[:_LAST], True, ""
    return text[:_LAST], marked, text[_LAST:]


def _jcl(lines: Sequence[str], first: int, forgiven: _Forgiven) -> _Read:
    text, marked, beyond = _jcl_columns(lines[first], first in forgiven.lines)
    if first in forgiven.lines:
        text = text.lstrip()
    found = re.match(r"//(\S*)\s*(\S*)\s*", text)
    if found is None or text.startswith("//*"):
        return _Read(first, (lines[first],))
    read = _Read(first, found.groups())
    if found[2].upper() in ("IF", "ELSE", "ENDIF", "PEND"):
        words = text[found.end():].split()
        while found[2].upper() == "IF" and "THEN" not in [word.upper() for word in words] and (
                lines[read.last + 1:] and re.match(r"// +\S", lines[read.last + 1])):
            read.last += 1
            text, mark, unread = _jcl_columns(lines[read.last], False)
            words += text[2:].split()
            marked, beyond = marked or mark, beyond + unread
        read.operand, read.broken = " ".join(words), marked or beyond.strip() != ""
        return read
    start, quoted = found.end(), False
    while True:
        end, quoted = operand_end(text, start, quoted)
        read.operand += text[start:end]
        # A mark after a value that fills its line is no part of anything.
        read.remarks += (text[end:] + ("" if quoted and len(beyond) == 1 else beyond)).split()
        more = quoted or end > start and text[end - 1] == ","
        # The next line that is no comment line.
        at = read.last + 1
        while at < len(lines) and (lines[at].startswith("//*") or forgiven.first_version and not lines[at]):
            at += 1
        following = lines[at] if at < len(lines) else ""
        if at in forgiven.lines and following.lstrip().startswith("//"):
            following = following.lstrip()
        blank = re.match(r"// +(?=\S)", following)
        begins = blank.end() if blank is not None else 0
        if more and blank is not None and (begins >= 15 if quoted else begins <= 15):
            start = 15 if quoted else begins
        elif forgiven.joins(at, first):
            if blank is None and not re.match(r"\s*(?:[A-Za-z][A-Za-z0-9.]*=|[(),'])", following):
                read.broken = True  # it may as well be a line of data
            if not more and read.operand:
                read.operand += ","
            start = begins or len(following) - len(following.lstrip())
        elif more:
            read.dangling = at in forgiven.lines and not quoted
            read.broken = not read.dangling
            return read
        else:
            # A mark lets the comment go on: what the next line holds is no operand.
            while marked and lines[read.last + 1:] and re.match(r"// +\S", lines[read.last + 1]):
                read.last += 1
                text, marked, beyond = _jcl_columns(lines[read.last], False)
                read.remarks += (text[2:] + beyond).split()
            return read
        if quoted:
            read.operand += " " * (_LAST - len(text))  # the value holds the blanks up to column 71
        read.comments += [line for line in lines[read.last + 1:at] if line]
        read.last = at
        text, marked, beyond = _jcl_columns(following, at in forgiven.lines)


def _swallows(line: str, at: int) -> bool:
    """Whether the value that an apostrophe put in at that place opens or closes holds a wide gap or
    the next keyword: then it more likely ended before."""
    value = line[line.rindex("'", 0, at):at] if line[:at].count("'") % 2 else line[at:].split("'", 1)[0]
    return re.search(r"  |,[A-Z]+=", value) is not None


def _quoted(lines: Sequence[str], first: int, last: int, forgiven: _Forgiven) -> Iterator[_Read]:
    """The readings of a statement with an open apostrophe, with one put in at each place that could
    have lost it, but not inside a word."""
    if last - first > 20:
        return
    for index in range(first, last + 1):
        line = lines[index]
        for at in range(3, len(line) + 1):
            if _odd_place(line, at, closes=line[:at].count("'") % 2 == 1) or _swallows(line, at):
                continue
            read = _jcl([*lines[:index], line[:at] + "'" + line[at:], *lines[index + 1:]], first, forgiven)
            if read.last == last and not read.broken:
                yield read


def _bracketed(old: str, new: str, surplus: int) -> bool:
    """Whether new is old with brackets put in where its count misses them: surplus of ( over ). One
    too many is never taken out, for its other half may be what was lost."""
    if old == new:
        return True
    at = 0
    while at < min(len(old), len(new)) and old[at] == new[at]:
        at += 1
    if surplus > 0:
        return new[at:at + 1] == ")" and old[at:at + 1] in ("", ",", ")") and (
            _bracketed(")" + old[at:], new[at:], surplus - 1))
    return surplus < 0 and new[at:at + 1] == "(" and (at == 0 or old[at - 1] in "=,(") and (
        _bracketed("(" + old[at:], new[at:], surplus + 1))


def _same_jcl(was: _Read, now: _Read, fixes: set[str]) -> bool:
    if (was.head, was.comments) != (now.head, now.comments) or was.broken:
        return False
    operand, remarks = was.operand, list(was.remarks)
    # A blank after a comma inside brackets ended the operand; the rest was read as a comment.
    while (was.dangling or "()" in fixes) and remarks and operand.endswith(",") and (
            operand.count("(") > operand.count(")")):
        operand += remarks.pop(0)
    if remarks != now.remarks:
        return False
    if was.dangling and operand.endswith(",") and operand[:-1] == now.operand:
        return True
    outside = re.sub(r"'[^']*'", "", operand)
    return _bracketed(operand, now.operand,
                      max(-3, min(3, outside.count("(") - outside.count(")"))) if "()" in fixes else 0)


# ---- HLASM ------------------------------------------------------------------------------------

def _hlasm(lines: Sequence[str], first: int, forgiven: _Forgiven) -> _Read:
    line = card(lines[first])
    comment = line.startswith(("*", ".*"))
    found = re.match(r"(\S*)\s*(\S*)\s*", line)
    if found is None or not line:
        return _Read(first, (line,))
    read = _Read(first, ("*",) if comment else found.groups())
    start, ended, quoted = 0 if comment else found.end(), comment, False
    while True:
        marked = line[_LAST:_LAST + 1].strip() != ""
        at = read.last + 1
        following = card(lines[at]) if at < len(lines) else ""
        begins = len(following) - len(following.lstrip())
        if forgiven.first_version:
            joined = forgiven.heads.get(at) == first or comment and marked and begins >= 15
        else:
            joined = marked and begins >= 15
            read.broken = read.broken or marked and not joined or line[_LAST + 1:].strip() != ""
        text = line[:_LAST]
        if marked and not joined and not (len(line) == _LAST + 1 and text[-1] in " ,"):
            # Text that ran into column 72, not a mark after it.
            text = line
        before = len(read.operand)
        if not ended:
            whole = read.operand + text[start:]
            end, quoted, _ = hlasm_field(whole)
            read.operand = whole[:end]
            if text is line and end == len(whole) and len(line) == _LAST + 1:
                read.broken = True  # the last character is a mark or a part of the operand
            ended = not (joined and (end == len(whole) and (marked or quoted) or read.operand.endswith(",")))
            start += max(end - before, 0)
        words = [(word[0], start + word.end()) for word in re.finditer(r"\S+", text[start:])]
        if text is line and marked:
            read.fitting = len(read.remarks) + sum(end <= _LAST for _, end in words)
            if words and set(words[-1][0]) == {words[-1][0][0]}:
                words[-1] = (words[-1][0][0], 0)  # a line of one character, however long
        read.remarks += [word for word, _ in words]
        if not joined:
            read.dangling = forgiven.first_version and marked and read.operand[-1:] == "," != read.operand and (
                not following or re.match(r"\S*\s+[A-Z]", following) is not None)
            return read
        after_comma = not ended and not quoted and read.operand.endswith(",")
        start = begins if forgiven.first_version and after_comma else 15
        start = min(start, begins)
        read.last, line = at, following


def _same_hlasm(was: _Read, now: _Read) -> bool:
    if was.head != now.head or was.broken:
        return False
    if was.operand != now.operand and not (was.dangling and was.operand[:-1] == now.operand):
        return False
    remarks = now.remarks
    if was.fitting is None:
        return was.remarks == remarks
    if remarks and set(remarks[-1]) == {remarks[-1][0]}:
        remarks = [*remarks[:-1], remarks[-1][0]]
    # Only the words that ran into column 72 may go, and no part of a note to verify something.
    return was.remarks == remarks or (
        was.remarks[:was.fitting] == remarks and "VERIFY" not in " ".join(was.remarks).upper()
        and (was.head != ("*",) or remarks != []))


# ---- REXX and C ---------------------------------------------------------------------------------

def _reach(lines: Sequence[str], finding: Finding) -> range:
    """The lines in which a missing quote, bracket or comment end may be put in."""
    last = first = finding.at or finding.line
    if finding.fix == "*/":
        while last < len(lines) and lines[last].lstrip().startswith("*"):
            last += 1
        return range(last, last + 1)
    if finding.fix in (")", "]"):
        while last < len(lines) and not re.search(r"[;{]", lines[last - 1]):
            last += 1
    return range(first, last + 1)


# Strings and comments of one line, then the quote that stays open; a comment that such a quote may
# have swallowed.
_OPEN_QUOTE_RE: Final = {
    "REXX": re.compile(r"'[^']*'|\"[^\"]*\"|/\*.*?\*/|(?P<open>['\"])"),
    "C": re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|/\*.*?\*/|(?P<open>['\"])")}
_NOTE_RE: Final = {"REXX": re.compile(r"/\*.*?\*/"), "C": re.compile(r"/\*.*?\*/|\s//")}
_GOES_ON_RE = re.compile(r"[,\\](?=\s*(?:/\*[^*]*\*/\s*)?$)")


def _gained(language: str, old: str, new: str, findings: Sequence[Finding], settled: Counter[str]) -> bool:
    """Whether the line is the same but for what its findings miss, which settled then counts."""
    if old == new or old.rstrip() == new.rstrip() and not old.rstrip().endswith("\\"):
        return True
    fixes = [finding.fix for finding in findings]
    if "*/" in fixes and new.endswith("*/") and new[:-2].rstrip() == old.rstrip():
        settled["*/"] += 1
        return True
    # A line that goes on in the next one still does.
    if _GOES_ON_RE.findall(old) != _GOES_ON_RE.findall(new):
        return False
    at = 0
    missing = [fix for fix in fixes if fix in ("'", '"', ")", "]")]
    while old[at:].rstrip() != new[at:].rstrip():
        while at < min(len(old), len(new)) and old[at] == new[at]:
            at += 1
        if new[at:at + 1] not in missing or _odd_place(old, at):
            return False
        if new[at] in "'\"":
            opened = next((found.start() for found in _OPEN_QUOTE_RE[language].finditer(old) if found["open"]), len(old))
            if opened == len(old) or opened >= at and re.match(r"[\w.\\'\"]", old[opened + 1:]):
                return False  # none is open, or the one that was there would now close in a text
            if _odd_place(old, at, closes=opened < at) or _NOTE_RE[language].search(old[opened:at]):
                return False  # or it would make a comment a part of the string
        missing.remove(new[at])
        settled[new[at]] += 1
        old = old[:at] + new[at] + old[at:]
        at += 1
    return True


# ---- the whole script ---------------------------------------------------------------------------

def _closes(language: str, line: str, last: int, open_: list[Finding], old: Sequence[str]) -> str:
    """What line closes when it is the closing statement of an earlier finding, else nothing."""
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
        return finding.fix
    return ""


def only_form_changed(before: Check, after: Check, first: str, corrected: str) -> bool:
    """Whether corrected is first with nothing but its findings' form set right. The two checks are
    those of the two texts."""
    language = before.language
    old, new = first.split("\n"), corrected.split("\n")
    if language == "JCL":
        old, new = dedented(old), dedented(new)
    if language in ("JCL", "HLASM"):
        old, new = [line.rstrip() for line in old], [line.rstrip() for line in new]
    mendable = [finding for finding in before.findings if finding.fix]
    open_ = list(mendable)
    within: dict[int, list[Finding]] = {}  # the findings that may be mended in a line
    if language in ("REXX", "C"):
        for finding in mendable:
            for line in _reach(old, finding):
                within.setdefault(line, []).append(finding)
    settled: Counter[str] = Counter()
    forgiven = _Forgiven.by(before)
    at = to = 0
    whole = True  # the statement before is complete, so a line put in after it is read as one
    while to < len(new):
        if language in ("JCL", "HLASM"):
            was, now, same = _step(before, after, forgiven, old, new, at, to)
        else:
            was = now = None
            same = at < len(old) and _gained(
                language, old[at], new[to], within.get(at + 1, []), settled)
        if same:
            at, to = was.last + 1 if was else at + 1, now.last + 1 if now else to + 1
            whole = now is None or not now.broken
            continue
        fix = "" if now is not None and (now.last > to or now.broken) or to + 1 in after.data or not whole else (
            _closes(language, new[to], at, open_, old))
        if not fix:
            return False
        settled[fix] += 1
        to += 1
    # What was put in has to be read as what was missing: each one ends a finding of its kind.
    kinds = Counter(finding.fix for finding in before.findings)
    kinds.subtract(finding.fix for finding in after.findings)
    return at == len(old) and all(count <= kinds[fix] for fix, count in settled.items())


def _step(
    before: Check, after: Check, forgiven: _Forgiven, old: Sequence[str], new: Sequence[str], at: int, to: int,
) -> tuple[_Read | None, _Read, bool]:
    """The statements at two places of a JCL or HLASM script, and whether they are the same."""
    reader = _jcl if before.language == "JCL" else _hlasm
    now = _Read(to) if to + 1 in after.data else reader(new, to, _STRICT)
    if at >= len(old):
        return None, now, False
    was = _Read(at) if at + 1 in before.data else reader(old, at, forgiven)
    if was.last < forgiven.ends.get(at, 0):  # lines that belong to it and could not be read
        was.last, was.broken = forgiven.ends[at], True
    count = was.last - at + 1
    if (at + 1 in before.data) != (to + 1 in after.data):
        return was, now, False
    if list(old[at:at + count]) == list(new[to:to + count]) and now.last < to + count:
        return was, replace(now, last=to + count - 1), True
    named = {finding.fix for finding in before.findings if finding.fix and at <= (finding.at or finding.line) - 1 <= was.last}
    if not named or now.broken:
        return was, now, False
    if before.language == "HLASM":
        return was, now, _same_hlasm(was, now)
    readings = _quoted(old, at, was.last, forgiven) if "'" in named else [was]
    return was, now, any(_same_jcl(reading, now, named) for reading in readings)
