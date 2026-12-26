# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The form of a JCL, REXX, HLASM or C script, by fixed rules (docs/agent.md#script-check).

Pure: text in, findings out; nothing is run, compiled or sent, and no text leaves in a log. A rule
is here only when its fault is certain from the text alone. What the text does not show (a macro, a
COPY member, an elided part) is never held against it: the rule is not applied, and Check.skipped
says which and why. So no finding does not mean that a script is right.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Final, Literal

type Language = Literal["JCL", "REXX", "HLASM", "C"]

LANGUAGE_OF_TAG: Final[dict[str, Language]] = {
    "jcl": "JCL", "rexx": "REXX", "hlasm": "HLASM", "asm": "HLASM", "assembler": "HLASM",
    "c": "C", "metalc": "C",
}
# What each language is checked for, as the reader is told; Check.skipped takes from the same words.
RULES: Final[dict[Language, tuple[str, ...]]] = {
    "JCL": ("columns and continuation", "statement form and names", "duplicate DD names"),
    "REXX": ("quotes and comments", "DO, SELECT and END"),
    "HLASM": ("columns and continuation", "duplicate labels", "undefined labels", "a missing END"),
    "C": ("quotes and comments", "braces and parentheses"),
}


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# Statement text ends in column 71; 72 marks a continuation, 73 to 80 hold sequence numbers.
_LAST: Final = 71


@dataclass(frozen=True)
class Finding:
    """One fault: its line in the script, counted from 1, and a sentence for reader and model, which
    names both causes where the text shows two. A name from the script stands in it only in the form
    its language allows."""

    line: int
    text: str


@dataclass
class Check:
    language: Language
    findings: list[Finding] = field(default_factory=list)
    # A rule of RULES that was not applied, with the reason.
    skipped: dict[str, str] = field(default_factory=dict)

    def add(self, line: int, text: str) -> None:
        self.findings.append(Finding(line, text))

    def applied(self) -> tuple[str, ...]:
        return tuple(rule for rule in RULES[self.language] if rule not in self.skipped)


# Dots for a part left out: counted only where the language gives them no meaning, never in a
# string, in-stream data or a parameter list, and in a comment only when it stands alone on its line
# and begins with them ("/* ... the rest ... */", not "/* loading... */").
_ELLIPSIS_RE = re.compile(r"\.\.\.|…")
_OMISSION_RE = re.compile(r"(?://\*|/\*+|//|\.?\*+)\s*(?:\.\.\.|…)")
_ELIDED = "part of the script is left out"
_JCL_LINE_RE = re.compile(r"//(?:[^\s*]\S*)?\s+(?:JOB|EXEC|DD|PROC)(?:\s|$)")


def _omits(code: str, start: int, end: int) -> bool:
    """Whether the comment from start to end stands alone and says that a part is left out."""
    line_end = code.find("\n", end)
    return (_OMISSION_RE.match(code, start) is not None
            and not code[code.rfind("\n", 0, start) + 1:start].strip()
            and not code[end:line_end if line_end >= 0 else len(code)].strip())


def check_script(tag: str, code: str) -> Check | None:
    """The check of one fenced block, None when its tag names none of the four languages or its text
    is plainly in another form than the tag says."""
    language = LANGUAGE_OF_TAG.get(tag.lower())
    if language is None:
        return None
    lines = code.split("\n")
    first = next((line for line in lines if line.strip()), "")
    if language != "JCL" and _JCL_LINE_RE.match(first) and not (language == "C" and first[2].isspace()):  # there it begins a comment
        language = "JCL"  # a job that holds the script as in-stream data
    check = Check(language)
    if language == "JCL":
        known = _check_jcl(lines, check)
    elif language == "REXX":
        known = _check_rexx(code, check)
    elif language == "HLASM":
        known = _check_hlasm(lines, check, plain_tag=tag.lower() != "hlasm")
    else:
        known = _check_c(code, check)
    if not known:
        return None
    check.findings.sort(key=lambda finding: finding.line)
    return check


# ---- JCL --------------------------------------------------------------------------------------

_JCL_OPERATIONS: Final = _words(
    "JOB EXEC DD PROC PEND SET IF ELSE ENDIF INCLUDE JCLLIB OUTPUT CNTL ENDCNTL XMIT COMMAND NOTIFY "
    "SCHEDULE EXPORT JOBGROUP GJOB JOBSET SJOB ENDSET AFTER BEFORE CONCURRENT ENDGROUP")
_JCL_NAME_RE = re.compile(r"[A-Z@#$][A-Z0-9@#$]{0,7}(?:\.[A-Z@#$][A-Z0-9@#$]{0,7})?")
_NO_COMMA: Final = "this line holds operands, and the statement before it does not end with a comma."
_RUNS_PAST: Final = "the statement runs past column 71; what follows is not read."
_BEHIND_16: Final = (
    "the statement before ends with a comma, and this line starts after column 16: either the comma is one too many, or "
    "this line holds the next operand and has to start in columns 4 to 16.")
_JCL_PLAIN_RE = re.compile(r"[A-Z0-9@#$._-]+")
_THEN_RE = re.compile(r"\bTHEN\b", re.IGNORECASE)
_DLM_RE = re.compile(r"DLM=(?:'((?:[^']|'')+)'|([^,\s']+))")
_SEQUENCE_RE = re.compile(r"[0-9]{8}")


def _card(line: str) -> str:
    """A line without its sequence number."""
    return line[:72].rstrip() if _SEQUENCE_RE.fullmatch(line[72:80]) else line.rstrip()


def _dedented(lines: list[str]) -> list[str]:
    indent = min((len(line) - len(line.lstrip(" ")) for line in lines if line.strip()), default=0)
    return [line[indent:] for line in lines]


def _operand_end(text: str, start: int, quoted: bool) -> tuple[int, bool]:
    """Where the operand field that starts at start ends (its first blank outside apostrophes),
    and whether an apostrophe is still open there."""
    at = start
    while at < len(text):
        char = text[at]
        if char == "'":
            quoted = not quoted
        elif char == " " and not quoted:
            break
        at += 1
    return at, quoted


@dataclass
class _Statement:
    line: int
    operation: str
    operand: str = ""
    quoted: bool = False
    more: bool = False  # the next record has to continue it
    full: bool = False  # its last record is filled to column 71
    remark: bool = False  # a mark in column 72 lets its comment go on in the next record
    then: bool = False  # an IF whose THEN was read


def _balanced(operand: str) -> bool:
    depth, quoted = 0, False
    for char in operand:
        if char == "'":
            quoted = not quoted
        elif not quoted and char in "()":
            depth += 1 if char == "(" else -1
            if depth < 0:
                return False
    return depth == 0


class _Jcl:
    def __init__(self, check: Check) -> None:
        self.check = check
        self.elided = False
        self.whole: list[Finding] = []  # findings that hold only when no part is left out
        self.statement: _Statement | None = None
        self.step: tuple[int, str] | None = None  # the EXEC's line, and the procedure step named last
        self.names: dict[tuple[str, str], int] = {}
        self.job = False
        self.ifs: list[int] = []
        self.proc: int | None = None
        self.control = False  # between CNTL and ENDCNTL
        self.known = False
        self.parts: dict[int, list[int]] = {}  # the lines of each statement, by its first one
        self.comments: set[int] = set()  # and those of comments

    def close(self) -> None:
        """The statement read so far is complete."""
        statement, self.statement = self.statement, None
        if statement is None or statement.more:
            return
        if statement.quoted:
            self.check.add(statement.line, "an apostrophe opened in this statement is not closed.")
        elif not _balanced(statement.operand):
            self.check.add(statement.line, "the parentheses of this statement do not match.")

    def delimiter(self) -> str | None:
        """The end of the in-stream data that the statement just read opens; None when it opens
        none. "" stands for DD * without DLM, which a // ends too."""
        statement = self.statement
        if statement is None or statement.more or statement.remark:
            return None
        data = statement.operation == "XMIT"
        if statement.operation == "DD":
            head = statement.operand.split(",", 1)[0].upper()
            if head not in ("*", "DATA"):
                return None
            data = head == "DATA"
        elif not data:
            return None
        named = _DLM_RE.search(statement.operand)
        if named is not None:
            return named[1].replace("''", "'").replace("&&", "&") if named[1] else named[2]
        return "/*" if data else ""

    def _take(self, statement: _Statement, text: str, start: int, number: int) -> None:
        """Read the operand field from start on, then whether the next record continues it."""
        if statement.operation in ("IF", "ELSE", "ENDIF", "PEND", "ENDCNTL"):
            # An expression, or nothing but a remark: neither is read as operands.
            statement.then = _THEN_RE.search(text, start) is not None
            return
        already = "'" if statement.quoted else ""
        end, quoted = _operand_end(text, start, statement.quoted)
        if end > _LAST:
            head, open_at_71 = _operand_end(text[:_LAST], start, statement.quoted)
            # One character in column 72 is a mark, after a comma or inside a value in apostrophes.
            marked = len(text) == _LAST + 1 and head == _LAST and (
                text[_LAST - 1] == "," or open_at_71 and text[_LAST] != "'")
            if not marked:
                self.check.add(number, _RUNS_PAST)
                statement.quoted = quoted
                statement.operand += text[start:end]
                # What the system reads of it is not what was meant: no second finding on it.
                statement.more = text[end - 1] == ","
                statement.full = False
                return
            end, quoted = _LAST, open_at_71
        statement.quoted = quoted
        statement.operand += text[start:end]
        if _ELLIPSIS_RE.search(re.sub(r"'[^']*(?:'|$)", "", already + text[start:end])):
            self.elided = True
        statement.more = quoted or (end > start and text[end - 1] == ",")
        statement.full = len(text) >= _LAST
        statement.remark = not statement.more and len(text) == _LAST + 1

    def continued(self, number: int, text: str) -> bool:
        """Whether the record continues the open statement; adds what is wrong with it."""
        statement = self.statement
        if statement is None:
            return False
        body = text[2:]
        blank = text.startswith("// ") and body.strip() != ""
        if statement.operation == "IF":
            goes_on = blank and not statement.then
            statement.then = statement.then or _THEN_RE.search(body) is not None
            return goes_on
        if statement.remark and blank:
            statement.remark = len(text) == _LAST + 1
            return True
        start = len(text) - len(body.lstrip()) if blank else 0
        if not statement.more:
            if statement.quoted or not blank or ")" not in text[start:].split(" ", 1)[0] or (
                    statement.operand.count("(") <= statement.operand.count(")")):
                return False
            # A bracket is open, so this can only be its rest.
            self.check.add(number, _NO_COMMA)
            statement.operand += ","
            self._take(statement, text, start, number)
            return True
        if statement.quoted and (not blank or start < 15 and not statement.full):
            statement.more = False  # the value was meant to end before
            return False
        if not blank:
            self.check.add(number, "the statement before ends with a comma, and this line does not continue it: "
                                   "either the comma is one too many, or the line with the next operand is missing, or "
                                   "this line holds it and has to start with // and a blank.")
            statement.more = False
            self.statement = None
            return False
        if statement.quoted:
            if start < 15:
                self.check.add(number, "the line before leaves a value in apostrophes open: either its closing "
                                       "apostrophe is missing, or the value has to go on in column 16.")
            else:
                start = 15
        elif start > 15:
            self.check.add(number, _BEHIND_16)
        self._take(statement, text, start, number)
        return True

    def read(self, number: int, text: str) -> None:
        if self.continued(number, text):
            if self.statement is not None:
                self.parts[self.statement.line].append(number)
            return
        torn = self.statement is not None and self.statement.quoted
        self.close()
        body = text[2:]
        name, _, rest = body.partition(" ")
        rest_start = 2 + len(name) + 1 + len(rest) - len(rest.lstrip())
        operation = text[rest_start:].split(" ", 1)[0]
        if not name and not operation:
            self.step = None  # the null statement
            return
        word = operation.upper()
        if word not in _JCL_OPERATIONS:
            if _ELLIPSIS_RE.search(name + word):
                self.elided = True
            if not torn:  # else the line is the rest of the value that was found open
                self._unknown(number, name, word)
            return
        self.known = True
        self._name(number, name.upper())
        statement = self.statement = _Statement(number, word)
        self.parts[number] = [number]
        after = text[rest_start + len(operation):]
        start = len(text) - len(after.lstrip()) if after.strip() else len(text)
        self._take(statement, text, start, number)
        self._structure(number, name.upper(), word)

    def _unknown(self, number: int, name: str, word: str) -> None:
        if self.control or not self.known or not word:
            return
        if name:
            # A command carries no name; a placeholder or a scheduler's mark is not judged.
            if _JCL_NAME_RE.fullmatch(name) and re.fullmatch(r"[A-Z]+", word):
                self.check.add(number, f"`{word}` is not a JCL operation.")
        elif re.match(r"[A-Z][A-Z0-9.]*=", word):
            self.check.add(number, _NO_COMMA)

    def _name(self, number: int, name: str) -> None:
        if name and _JCL_PLAIN_RE.fullmatch(name) and name.count(".") < 2 and not _JCL_NAME_RE.fullmatch(name):
            self.check.add(number, f"the name `{name}` is not valid: 1 to 8 letters, digits, @, # or $, "
                                   "and no digit first.")

    def _structure(self, number: int, name: str, word: str) -> None:
        if word == "JOB":
            self.job = True
            self.step = None
        elif word == "PROC":
            self.proc = number
        elif word == "PEND":
            self.proc = self.step = None
        elif word in ("CNTL", "ENDCNTL"):
            self.control = word == "CNTL"
        elif word == "IF":
            self.ifs.append(number)
        elif word == "ENDIF":
            if self.ifs:
                self.ifs.pop()
            elif self.job:
                self.whole.append(Finding(number, "this ENDIF has no IF."))
        elif word == "EXEC":
            self.step = (number, "")
        elif word == "DD" and name and self.step is not None:
            step, _, dd = name.rpartition(".")
            if step:
                self.step = (self.step[0], step)
            if not _JCL_NAME_RE.fullmatch(name):
                return
            key = (f"{self.step[0]} {self.step[1]}", dd)
            if key in self.names:
                self.whole.append(Finding(
                    number, f"the step already has a DD statement `{dd}` (line {self.names[key]})."))
            else:
                self.names[key] = number

    def end(self) -> None:
        statement = self.statement
        if statement is not None and statement.more and (statement.full or not statement.quoted):
            self.statement = None  # shown without its last lines
        self.close()
        if self.elided:
            return
        self.check.findings += self.whole
        if self.job:
            for number in self.ifs:
                self.check.add(number, "this IF has no ENDIF.")
            if self.proc is not None:
                self.check.add(self.proc, "this in-stream procedure has no PEND.")


def _check_jcl(lines: list[str], check: Check) -> bool:
    return _read_jcl(lines, check).known


def _read_jcl(lines: list[str], check: Check) -> _Jcl:
    job = _Jcl(check)
    data: str | None = None
    for number, line in enumerate(_dedented(lines), 1):
        text = _card(line)
        if data is not None:
            if data == "" and text.startswith("//"):
                data = None
            else:
                if text.startswith(data or "/*"):
                    data = None
                continue
        if "\t" in text:
            check.skipped["columns and continuation"] = "it holds tab characters"
            job.statement = None
            continue
        if text.startswith(("//*", "/*")) or not text:
            job.elided = job.elided or text.startswith("//*") and _OMISSION_RE.match(text) is not None
            job.comments |= {number} if text.startswith("//*") else set()
            continue
        if not text.startswith("//"):
            if job.known and re.match(r" +//(?:[^\s*]\S*)? +\S", text):
                check.add(number, "a JCL statement starts in column 1.")
                text = text.lstrip()
            else:
                job.elided = job.elided or _ELLIPSIS_RE.match(text.strip()) is not None
                job.continued(number, text)
                continue
        job.read(number, text)
        data = job.delimiter()
    job.end()
    if job.elided:
        check.skipped["duplicate DD names"] = _ELIDED
    return job


# ---- REXX -------------------------------------------------------------------------------------

_REXX_TOKEN_RE = re.compile(
    r"(?P<symbol>[A-Za-z0-9@#$_.!?¢£]+)|(?P<open>/\*)|(?P<close>\*/)|(?P<quote>['\"])|(?P<newline>\n)"
    r"|(?P<blank>[ \t\r]+)|(?P<other>.)")
_REXX_COMMENT_RE = re.compile(r"/\*|\*/")


def _rexx_parts(code: str) -> Iterator[tuple[str, int, int]]:
    """Every piece of an exec with its place: a comment and a string whole, the first one that does not end as
    "open" or "quote", and nothing behind that."""
    at = 0
    while at < len(code):
        token = _REXX_TOKEN_RE.match(code, at)
        assert token is not None
        kind, start, at = token.lastgroup or "other", at, token.end()
        if kind == "open":
            depth = 1
            while depth:
                mark = _REXX_COMMENT_RE.search(code, at)
                if mark is None:
                    yield kind, start, len(code)
                    return
                depth += 1 if mark[0] == "/*" else -1
                at = mark.end()
            kind = "comment"
        elif kind == "quote":
            while True:
                end = code.find(token[0], at)
                stop = code.find("\n", at)
                if end < 0 or 0 <= stop < end:
                    yield kind, start, len(code)
                    return
                at = end + 1
                if code[at:at + 1] != token[0]:
                    break
                at += 1
            kind = "string"
        yield kind, start, at


def _rexx_tokens(code: str, check: Check) -> Iterator[tuple[int, str, str]]:
    """(line, kind, text) of every token but blanks and comments; adds the faults of quotes and
    comments, and ends at one that leaves the rest unreadable."""
    line = 1
    for kind, start, end in _rexx_parts(code):
        if kind in ("open", "quote"):
            check.add(line, "the comment opened here is not closed." if kind == "open"
                      else "a string opened in this line is not closed in it.")
            yield line, "broken", ""
        elif kind == "comment":
            line += code.count("\n", start, end)
            if _omits(code, start, end):
                yield line, "omission", ""
        elif kind == "close":
            check.add(line, "this */ closes no comment.")
        elif kind != "blank":
            yield line, kind, "" if kind == "string" else code[start:end]
            line += kind == "newline"


def _rexx_joined(tokens: Iterator[tuple[int, str, str]]) -> Iterator[tuple[int, str, str]]:
    """The tokens without each comma that ends a line and that line's end: together they are a
    blank, so the clause goes on."""
    comma: tuple[int, str, str] | None = None
    for token in tokens:
        if comma is not None and token[1] != "omission":
            held, comma = comma, None
            if token[1] == "newline":
                continue
            yield held
        if token[2] == ",":
            comma = token
        else:
            yield token


def _check_rexx(code: str, check: Check) -> bool:
    opened: list[tuple[str, int]] = []
    start = True  # the next token opens a clause
    condition = False  # the clause is an IF or a WHEN, whose THEN opens another
    broken = False
    pending: tuple[int, str] | None = None  # a keyword, until the next token shows it is no name
    unmatched: list[Finding] = []
    elided = False
    for line, kind, text in _rexx_joined(_rexx_tokens(code, check)):
        if kind == "broken":
            broken = True
            break
        if kind == "omission":
            elided = True
            continue
        # A symbol of dots alone; dots inside a longer symbol belong to a compound name.
        elided = elided or text == "…" or len(text) >= 3 and not text.strip(".")
        if kind == "newline":
            text = ";"
        if pending is not None:
            keyword_line, word = pending
            pending = None
            if text not in ("=", ":") and not (word == "END" and text == "("):  # else a variable or a label
                if word == "END":
                    if opened:
                        opened.pop()
                    else:
                        unmatched.append(Finding(keyword_line, "this END closes no DO or SELECT."))
                else:
                    opened.append((word, keyword_line))
        if text == ";" or text == ":":
            start, condition = True, False
            continue
        word = text.upper() if kind == "symbol" else ""
        if start:
            if word in ("DO", "SELECT", "END"):
                pending = (line, word)
            condition = condition or word in ("IF", "WHEN")
            start = word in ("ELSE", "OTHERWISE", "THEN")
        elif word == "THEN" and condition:
            start, condition = True, False
    if pending is not None and not broken:
        if pending[1] == "END" and opened:
            opened.pop()
        elif pending[1] == "END":
            unmatched.append(Finding(pending[0], "this END closes no DO or SELECT."))
        else:
            opened.append((pending[1], pending[0]))
    rule = "DO, SELECT and END"
    if elided:
        check.skipped[rule] = _ELIDED
    elif broken:
        check.skipped[rule] = "a quote or a comment is open"
    else:
        check.findings += unmatched
        for word, line in opened:
            check.add(line, f"this {word} has no END.")
    return True


# ---- HLASM ------------------------------------------------------------------------------------

_SECTIONS: Final = _words(
    "CSECT DSECT RSECT START COM LOCTR")
_UNDEFINED: Final = "`{}` is not defined in the module."
_NO_LABEL: Final = _words(
    "AMODE RMODE XATTR CATTR ALIAS TITLE PUNCH USING PRINT PUSH POP")
_LABEL: Final = (
    "the label `{}` is not in its form: a label starts in column 1 and has no colon, and an operation stands behind it in "
    "the same line.")
# Assembler instructions whose operand names no symbol of the module, or none that can be read here.
_PLAIN: Final = _words(
    "TITLE PRINT SPACE EJECT PUSH POP AMODE RMODE LTORG CNOP PUNCH REPRO ACONTROL ADATA EXTRN WXTRN "
    "XATTR CATTR ALIAS DS DC MNOTE CEJECT CSECT DSECT RSECT START COM LOCTR DROP")
_WITH_SYMBOLS: Final = _words(
    "EQU USING ORG END ENTRY")
# Macros of z/OS that define no name but their own label: calling one hides nothing. A macro that is
# not here may define any name.
_QUIET_MACROS: Final = _words(
    "SAVE RETURN WTO ABEND OPEN CLOSE GET PUT PUTX CHECK DCB GETMAIN FREEMAIN STORAGE LINK LOAD DELETE "
    "XCTL WAIT POST CALL SNAP STIMER TPUT TGET ENQ DEQ ESTAE ESTAEX SETRP TIME")
# Others that define names of fields and constants, but none of a register.
_FIELD_MACROS: Final = _words(
    "IHAPSA IKJTCB CVT IHAASCB IHAASXB IHASDWA IHADCB DCBD IEFTIOT1 IEFJFCBN IEFUCBOB IEZJSCB IKJCPPL IHARB "
    "IEANTASM SYSSTATE ACB RPL EXLST GENCB MODCB SHOWCB TESTCB POINT READ WRITE NOTE BLDL FIND STOW RDJFCB "
    "WTOR STIMERM TTIMER EXTRACT ISGENQ DSPSERV ALESERV CONVTOD STCKCONV")
_REGISTER_RE = re.compile(r"R(?:1[0-5]|[0-9])")
_IN_BRACKETS_RE = re.compile(r"\((R(?:1[0-5]|[0-9]))\)")  # an operand of a macro that is a register
_MACHINE: Final = _words(
    "A AH AHI AFI AG AGF AGFR AGHI AGR AGSI AL ALC ALCR ALFI ALG ALGR ALR AP AR ASI AY BAKR BAL BALR BAS "
    "BASR BASSM BC BCR BCT BCTG BCTR BCTGR BRAS BRASL BRC BRCL BRCT BRCTG BRXH BRXLE BSM BXH BXLE C CDS "
    "CDSG CFI CG CGF CGFR CGHI CGR CH CHI CIJ CGIJ CGRJ CL CLC CLCL CLCLE CLFI CLG CLGR CLGRJ CLI CLIJ "
    "CLM CLR CLRJ CLST CP CR CRJ CS CSG CVB CVBG CVD CVDG D DL DP DR DSG DSGR ED EDMK EPSW EX EXRL IC ICM "
    "ICMH IILF IIHF IPM L LA LAE LAM LARL LAY LB LCR LG LGF LGFI LGFR LGH LGHI LGR LH LHI LHR LHRL LLC "
    "LLCR LLGC LLGF LLGFR LLGT LLGTR LLH LLIHF LLILF LM LMG LMH LNR LOCR LOCG LPR LR LRL LRV LT LTG LTGR "
    "LTR LY M MGHI MH MHI MP MR MS MSFI MSG MSGR MSR MVC MVCIN MVCL MVCLE MVCK MVHI MVGHI MVHHI MVI MVIY "
    "MVN MVO MVST MVZ N NC NG NGR NI NILF NIHF NILH NILL NR NOP NOPR O OC OG OGR OI OILF OILL OR PACK PR "
    "RISBG RLL RLLG S SG SGR SGF SGFR SH SL SLA SLDA SLDL SLG SLGR SLL SLLG SLR SP SPM SR SRA SRAG SRDA "
    "SRDL SRL SRLG SRP SRST ST STAM STC STCK STCKE STCKF STCM STCMH STG STH STM STMG STMH STRL STY SVC SY "
    "TM TMH TML TMLL TMLH TP TR TRE TROO TRT UNPK UNPKU X XC XG XGR XI XILF XR ZAP "
    "AGHIK AGRK AHIK AHY ALCG ALCGR ALGF ALGFI ALGFR ALGRK ALGSI ALRK ALSI ALY ARK BRXHG BRXLG BXHG BXLEG CDSY "
    "CGFI CGFRL CGHRL CGHSI CGIB CGIT CGRB CGRL CGRT CHRL CHSI CHY CIB CIT CKSM CLCLU CLFHSI CLFIT CLGF CLGFI "
    "CLGFR CLGFRL CLGHRL CLGHSI CLGIB CLGIJ CLGIT CLGRB CLGRL CLGRT CLHHSI CLHRL CLIB CLIY CLMH CLMY CLRB CLRL "
    "CLRT CLY CPYA CRB CRL CRT CSY CUSE CVBY CVDY DLG DLGR DLR DSGF DSGFR EAR EPAIR EPAR EREG EREGG ESAIR ESAR "
    "ESTA FLOGR IAC ICMY ICY IIHH IIHL IILH IILL IPK IPTE ISKE IVSK LAA LAAG LAAL LAALG LAEY LAMY LAN LAO LAX "
    "LBR LCGR LCTL LCTLG LD LDR LDY LE LER LEY LGB LGBR LGFRL LGHR LGHRL LGRL LHY LLGCR LLGFRL LLGH LLGHR LLHR "
    "LLHRL LLIHH LLIHL LLILH LLILL LNGR LOC LOCGHI LOCHI LPGR LPSW LPSWE LRA LRAG LRAY LRVG LRVGR LRVH LRVR "
    "LTGF LTGFR LZDR LZER ML MLG MLGR MLR MSGF MSGFI MSGFR MSTA MSY MVCDK MVCLU MVCOS MVCP MVCS MVCSK MVPG NGRK "
    "NIHH NIHL NIY NRK NY OGRK OIHF OIHH OIHL OILH OIY ORK OY PC PKA PKU PLO POPCNT PT PTI RISBGN RNSBG ROSBG "
    "RXSBG SAC SACF SAR SCK SCKC SGRK SHY SIGP SLAG SLAK SLB SLBG SLBGR SLBR SLFI SLGF SLGFI SLGFR SLGRK SLLK "
    "SLRK SLY SPKA SPT SPX SRAK SRK SRLK SRSTU SSAIR SSAR SSKE SSM STAMY STAP STCKC STCMY STCTG STCTL STCY STD "
    "STDY STE STEY STFL STFLE STGRL STHY STIDP STNSM STOC STOCG STOSM STPT STPX STRV STRVG STRVH STSI TAR TB "
    "TMHH TMHL TPROT TRACE TRACG TRAP2 TRAP4 TROT TRTO TRTR TRTT TS UNPKA UPT XGRK XIHF XIY XRK XY "
    "B BR BE BNE BH BNH BL BNL BZ BNZ BO BNO BP BNP BM BNM BER BNER BHR BNHR BLR BNLR BZR BNZR BOR BNOR "
    "BPR BNPR BMR BNMR J JE JNE JH JNH JL JNL JZ JNZ JO JNO JP JNP JM JNM JNOP JAS JASL JC JCT JCTG JXH "
    "JXLE JLU JLE JLNE JLH JLNH JLL JLNL JLZ JLNZ")
# Operations that no other machine's assembler has.
_HLASM_MARKS: Final = _SECTIONS - {"START", "COM"} | _words(
    "USING DC DS LTORG DCB BALR BASR BAL BASSM STM LM BR LA LARL LHI MVC MVI CLI TM SVC MACRO")
_SYMBOL_RE = re.compile(r"[A-Z@#$_][A-Z0-9@#$_]{0,62}")
_KEYWORD_RE = re.compile(r"[A-Z@#$][A-Z0-9@#$.]*=", re.IGNORECASE)
# These take no operand: what follows on the line is a remark.
_NO_OPERAND: Final = _words("PR LTORG EJECT CSECT DSECT RSECT COM LOCTR ANOP MEND MEXIT")
_RETURN_OPERANDS: Final = {"BR": ("14", "R14"), "BSM": ("0,14", "R0,R14", "0,R14"), "BCR": ("15,14", "15,R14")}


@dataclass
class _Line:
    number: int
    name: str
    operation: str
    operand: str


# The apostrophe of an attribute reference (L'NAME) opens no string: one letter stands before it and a
# name after it. Strings are typed C, X, B, F and so on, or have digits, a sign or a blank after it.
_ATTRIBUTE_RE = re.compile(r"(?<![A-Z0-9@#$_])[LTKNISDOM]'(?=[A-Z@#$_=*&]|$)", re.IGNORECASE)


def _hlasm_field(text: str, start: int, quoted: bool) -> tuple[int, bool, str]:
    """Where the part of an operand field from start on ends (its first blank outside a string),
    whether a string is still open there, and what of the part stands outside strings. `quoted`: one is
    open at start."""
    outside: list[str] = []
    for at in range(start, len(text)):
        char = text[at]
        if char == "'":
            if quoted or at == 0 or not _ATTRIBUTE_RE.match(text, at - 1):
                quoted = not quoted
        elif not quoted:
            if char == " ":
                return at, False, "".join(outside)
            outside.append(char)
    return len(text), quoted, "".join(outside)


_MARK: Final = (
    "column 72 is not blank, so the next line is read as a part of this statement, and it does not start "
    "in column 16: either the text of this line runs too far, or the next line has to go on in column 16.")
_COMMA_AND_MARK: Final = (
    "this line ends with a comma and has a mark in column 72, and the next line does not go on in column 16: "
    "either the comma and the mark are too many, or the line with the next operand is missing, or the next line "
    "holds it and has to start there.")


class _HlasmReader:
    """Reads the lines of a module into statements, with the faults of their columns."""

    def __init__(self, check: Check) -> None:
        self.check = check
        self.out: list[_Line] = []
        self.current: _Line | None = None
        self.elided = False
        self.comma = False  # the operand ends with a comma, so another follows
        self.runs = False  # the operand fills the line to column 71 and goes on in the next
        self.quoted = False  # a string of the operand is open where it was read to

    def _take(self, piece: str, *, marked: bool) -> None:
        """More of the current statement's operand field, up to column 71."""
        assert self.current is not None
        before = self.current.operand[-2:]  # an apostrophe is judged by the two characters before it
        text = before + (piece if marked else piece.rstrip())
        end, self.quoted, outside = _hlasm_field(text, len(before), self.quoted)
        self.current.operand += text[len(before):end]
        self.comma = text[:end].endswith(",") and self.current.operand != "," and not self.quoted
        self.runs = marked and end == len(text) and bool(self.current.operand)
        self.elided = self.elided or _ELLIPSIS_RE.search(outside) is not None

    def _open(self, number: int, text: str, line: str, *, marked: bool) -> None:
        name = "" if text[0] == " " else text.split(" ", 1)[0]
        rest = text[len(name):]
        at = len(name) + len(rest) - len(rest.lstrip())
        operation = text[at:].split(" ", 1)[0]
        at += len(operation)
        self.current = _Line(number, name.upper(), operation.upper(), "")
        self.out.append(self.current)
        self.elided = self.elided or _ELLIPSIS_RE.search(name + operation) is not None
        if self.out[1:] and (key := _KEYWORD_RE.match(operation)):
            self.check.add(number, f"`{key[0]}` stands where the operation belongs. If this line continues the "
                                   "statement before, the line before has to end its operand with a comma and to have "
                                   "a mark in column 72, and this line has to start in column 16.")
        self.comma = self.runs = self.quoted = False
        after = text[at:]
        if after.strip() and operation.upper() not in _NO_OPERAND:
            self._take(line[at + len(after) - len(after.lstrip()):_LAST], marked=marked)

    def read(self, lines: list[str]) -> None:
        marked = comment = False
        marked_at = 0
        for number, line in enumerate([*lines, ""], 1):  # behind the last line stands as little as in an empty one
            if "\t" in line:
                self.check.skipped["columns and continuation"] = "it holds tab characters"
                self.current, marked, self.comma = None, False, False
                continue
            text, mark = line[:_LAST].rstrip(), bool(line[_LAST:_LAST + 1].strip())
            start = len(text) - len(text.lstrip())
            current = self.current
            if marked and comment:
                if not text or start >= 15:  # the comment goes on, as it was meant
                    marked, marked_at = mark, number
                    continue
                # Another comment is not lost by it, but the message for it is an error too.
                self.check.add(marked_at, "column 72 of this comment is not blank, so the next line is "
                                          "read as part of the comment (message ASMA144E).")
            elif current is not None and (marked or (self.comma and start == 15 and text)):
                goes_on = self.comma or self.runs
                if not marked:
                    self.check.add(number, f"line {number - 1} ends with a comma and has no mark in column 72, "
                                           "so this line does not continue it: either the mark is missing, or the "
                                           "comma is one too many.")
                elif text and start < 15 or not text and goes_on and not (mark and self.quoted):
                    self.check.add(marked_at, _COMMA_AND_MARK if self.comma else _MARK)
                    marked = goes_on = False
                elif self.comma and start > 15:
                    self.check.add(number, "the line before ends with a comma and a mark in column 72, and this line "
                                           "starts after column 16: what stands there is read as a remark.")
                if marked or goes_on:
                    if goes_on:
                        self._take(line[start if self.comma else min(start, 15):_LAST], marked=mark)
                    marked, marked_at = mark, number
                    continue
            self.current, self.comma, self.runs = None, False, False
            marked, marked_at = mark, number
            comment = text.startswith(("*", ".*"))
            self.elided = self.elided or comment and _OMISSION_RE.match(text) is not None
            if not text:
                marked = False
            elif not comment:
                self._open(number, text, line, marked=mark)


class _Unread(Exception):
    """An operand field that is not read to its end: nothing is said of its names."""


_TERM_RE = re.compile(
    r"(?P<string>(?:C[AEU]?|G|X|B)'(?:[^']|'')*')|(?P<attribute>[LTKNISDOM]'(?=[A-Z@#$_=*]))"
    r"|(?P<qualifier>[A-Z@#$_][A-Z0-9@#$_]*\.(?=[A-Z@#$_]))|(?P<name>[A-Z@#$_][A-Z0-9@#$_]*)"
    r"|(?P<number>[0-9]+(?![A-Z0-9@#$_]))|(?P<literal>=)|(?P<open>\()|(?P<close>\))|(?P<comma>,)"
    r"|(?P<operator>[+*/-])")
_DIGITS_RE = re.compile(r"[0-9]+")
_TYPE_RE = re.compile(r"C[AEU]?|G|X|B|P|Z|FD?|H|E[HBD]?|D[HBD]?|L[HBDQ]?|AD?|Y|SY?|VD?|QY?|JD?|RD?")
_MODIFIER_RE = re.compile(r"L\.?(?=[0-9(])|[SE][+-]?(?=[0-9(])")
_VALUE_RE = re.compile(r"'(?:[^']|'')*'")
_OUTSIDE_RE = re.compile(r"\([^()']*\)")


class _Operands:
    """The names in one operand field, each with the number of its operand; _Unread when any part of
    the field is not understood."""

    def __init__(self, text: str) -> None:
        self.text = text.upper()
        self.at = 0
        self.names: list[tuple[int, str]] = []
        self.index = 0

    def _match(self, pattern: re.Pattern[str]) -> str | None:
        found = pattern.match(self.text, self.at)
        if found is None:
            return None
        self.at = found.end()
        return found[0]

    def expressions(self, *, inner: bool = False) -> None:
        """Expressions with commas between them: the whole field, or up to the closing bracket."""
        depth = 0
        while self.at < len(self.text):
            term = _TERM_RE.match(self.text, self.at)
            if term is None:
                raise _Unread
            self.at = term.end()
            kind = term.lastgroup
            if kind == "name":
                self.names.append((self.index, term[0]))
            elif kind == "literal":
                self.constant(value=True)
            elif kind == "open":
                depth += 1
            elif kind == "close":
                if depth == 0:
                    if inner:
                        return
                    raise _Unread
                depth -= 1
            elif kind == "comma" and depth == 0 and not inner:
                self.index += 1
        if inner or depth:
            raise _Unread

    def _factor(self) -> None:
        if self._match(_DIGITS_RE) is None and self.text.startswith("(", self.at):
            self.at += 1
            self.expressions(inner=True)

    def constant(self, *, value: bool) -> None:
        """One constant of a DC, or a literal without its equal sign, which needs a value."""
        self._factor()
        kind = self._match(_TYPE_RE)
        if kind is None:
            raise _Unread
        while self._match(_MODIFIER_RE) is not None:
            self._factor()
        address = kind[0] in "AYSVQJR"
        if not address and self._match(_VALUE_RE) is not None:
            return
        if address and self.text.startswith("(", self.at):
            if kind[0] not in "AYS":  # names of other modules, sections and classes
                if self._match(_OUTSIDE_RE) is None:
                    raise _Unread
                return
            self.at += 1
            self.expressions(inner=True)
        elif value:
            raise _Unread

    def constants(self) -> None:
        self.constant(value=False)
        while self.at < len(self.text):
            if self.text[self.at] != ",":
                raise _Unread
            self.at += 1
            self.constant(value=False)


def _used(statement: _Line) -> set[str]:
    """The names of the module that a statement's operands use."""
    if statement.operation in _QUIET_MACROS:
        return set(_IN_BRACKETS_RE.findall(_hlasm_field(statement.operand.upper(), 0, False)[2]))
    if statement.operation not in _MACHINE | _WITH_SYMBOLS | {"DC"} or not statement.operand:
        return set()
    operands = _Operands(statement.operand)
    if statement.operation == "DC":
        operands.constants()
    else:
        operands.expressions()
    # The later operands of EQU are types, those of END describe the translator.
    most = {"EQU": 3, "END": 1}.get(statement.operation, len(statement.operand) + 1)
    return {name for index, name in operands.names if index < most}


def _check_hlasm(lines: list[str], check: Check, *, plain_tag: bool) -> bool:
    """`plain_tag`: the block is tagged asm, which other machines' assemblers use too."""
    reader = _HlasmReader(check)
    reader.read(lines)
    statements = reader.out
    operations = [statement.operation for statement in statements]
    known = _HLASM_MARKS if plain_tag else _HLASM_MARKS | _MACHINE | _QUIET_MACROS
    if known.isdisjoint(operations):
        return False
    text = "\n".join(lines)
    reason = None
    if "ICTL" in operations:
        # Other columns than the ordinary ones: nothing read above holds.
        check.findings.clear()
        for rule in RULES["HLASM"]:
            check.skipped[rule] = "it sets its own columns"
        return True
    if reader.elided:
        reason = _ELIDED
    elif "\t" in text:
        reason = "it holds tab characters"
    elif any(operation in ("MACRO", "AIF", "AGO") or "&" in statement.name + operation
             for operation, statement in zip(operations, statements, strict=True)):
        reason = "it holds macro definitions or conditional assembly"
    elif not any(operation in ("CSECT", "RSECT", "START") for operation in operations):
        reason = "it is a part of a module"
    if reason is not None:
        for rule in RULES["HLASM"][1:]:
            check.skipped[rule] = reason
        return True
    module: list[_Line] = []
    for statement in statements:
        module.append(statement)
        if statement.operation == "END":
            _check_module(module, check)
            module = []
    if module:
        for rule in RULES["HLASM"][1:3]:
            check.skipped[rule] = "it has no END"
        # Whole but for its END: a control section, a return in it, and data after that.
        seen = [
            "opens" if statement.operation in ("CSECT", "RSECT", "START")
            else "returns" if (statement.operation in ("PR", "RETURN")
                               or statement.operand.upper() in _RETURN_OPERANDS.get(statement.operation, ()))
            else "data" if statement.operation in ("DC", "DS", "LTORG") else ""
            for statement in module]
        if "opens" in seen and "returns" in seen and "data" in seen[seen.index("returns"):]:
            check.add(module[-1].number, "the module has no END statement after its last line.")
        else:
            check.skipped["a missing END"] = "it may be a part of a module"
    return True


def _meant_label(statement: _Line) -> str:
    """The label that stands alone in its line, has a colon, or stands where the operation belongs. Of the last ones only
    the name of a register is one for certain, before EQU: any other word there may be a macro."""
    name, operation = statement.name, statement.operation
    if not name and _REGISTER_RE.fullmatch(operation) and statement.operand.upper() == "EQU":
        return operation
    label = name.removesuffix(":")
    return label if _SYMBOL_RE.fullmatch(label) and (label != name or not operation) else ""


def _check_module(module: list[_Line], check: Check) -> None:
    known = _PLAIN | _WITH_SYMBOLS | _QUIET_MACROS | _MACHINE | {"YREGS"}
    uses, unread = list[tuple[int, set[str]]](), False
    for statement in module:
        try:
            uses.append((statement.number, _used(statement)))
        except _Unread:
            unread = True
    used = set[str]().union(*(names for _, names in uses))
    defined: dict[str, int] = {}
    others: set[str] = set()  # sections, names of other modules, labels of operations not known here
    operations = set[str]()
    for statement in module:
        name, operation = statement.name, statement.operation
        label = _meant_label(statement)
        # A word alone that nothing uses, or that is an operation, may be one in the wrong column.
        if label and (label != name or label in used and label not in known | _FIELD_MACROS):
            check.add(statement.number, _LABEL.format(label))
            name, operation = label, operation if name and operation else "EQU"
        operations.add(operation)
        if operation == "YREGS":
            defined.update({f"R{n}": statement.number for n in range(16)})
        elif operation in ("EXTRN", "WXTRN"):
            others.update(_SYMBOL_RE.findall(statement.operand.upper()))
        if not name or name.startswith(".") or not _SYMBOL_RE.fullmatch(name) or operation in _NO_LABEL:
            continue
        if operation in _SECTIONS or operation not in known:
            others.add(name)
        elif name in defined:
            check.add(statement.number, f"the label `{name}` is defined twice.")
        else:
            defined[name] = statement.number
    rule = "undefined labels"
    hidden = operations - known
    if hidden:
        check.skipped[rule] = "it uses operations that the check does not know, such as macros or COPY"
    if hidden - _FIELD_MACROS:
        return
    if unread:
        check.skipped[rule] = "it has an operand that the check cannot read to its end"
    told = defined.keys() | others
    for number, names in uses:
        for symbol in sorted(names - told):
            if not (hidden or unread) or _REGISTER_RE.fullmatch(symbol):
                check.add(number, _UNDEFINED.format(symbol))
        told |= names


# ---- C ----------------------------------------------------------------------------------------

_C_TOKEN_RE = re.compile(
    r"(?P<comment>/\*)|(?P<line>//)|(?P<quote>[\"'])|(?P<open>[({\[])|(?P<close>[)}\]])"
    r"|(?P<newline>\n)|(?P<dots>\.\.\.|…)|(?P<other>[^/\"'(){}\[\]\n.…]+|[/.])")
_C_PAIRS: Final = {")": "(", "}": "{", "]": "["}
_C_TRIGRAPHS: Final = {"=": "#", "'": "^", "(": "[", ")": "]", "<": "{", ">": "}", "!": "|", "-": "~"}
_C_DIGRAPH_RE = re.compile(r"<[%:]|[%:]>")
_C_CONDITIONAL_RE = re.compile(r"^[ \t]*#[ \t]*(?:else|elif)\b", re.MULTILINE)
_C_IF_RE = re.compile(r"^[ \t]*#[ \t]*if", re.MULTILINE)
_C_OFF_RE = re.compile(r"^[ \t]*#[ \t]*if[ \t]+0\b", re.MULTILINE)
_C_DIRECTIVE_RE = re.compile(r"[ \t]*#[ \t]*([a-z]*)")
_C_BODY_RE = re.compile(r"/\*.*?\*/|\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'|\\\n|(?P<end>\n|//|/\*)", re.DOTALL)
# A line that is nothing but a name in capitals, or a call of one: a macro that may hold a bracket.
# A line of more than 200 characters counts by its name alone, so the time stays linear.
_C_MACRO_LINE_RE = re.compile(
    r"^[ \t]*([A-Z_][A-Z0-9_]{2,})(?:(?=.{200})|(?:[ \t]*\(.{0,200}\))?[ \t]*(?://.*|/\*.{0,200}\*/[ \t]*)?$)", re.MULTILINE)


def _c_line_end(code: str, at: int) -> int:
    """The end of the line at stands in, over lines that end with a backslash."""
    while True:
        end = code.find("\n", at)
        if end < 0:
            return len(code)
        if code[end - 1:end] != "\\":
            return end
        at = end + 1


def _c_directive(code: str, at: int) -> tuple[int, str]:
    """The end of the directive whose name ends at at, and its text without comments and strings."""
    kept: list[str] = []
    while True:
        found = _C_BODY_RE.search(code, at)
        kept.append(code[at:found.start() if found else len(code)])
        if found is None:
            return len(code), "".join(kept)
        at = found.end()
        if found["end"] == "\n":
            return at - 1, "".join(kept)
        if found["end"] == "//":
            return _c_line_end(code, at), "".join(kept)
        if found["end"] == "/*":  # never closed: the ordinary reading says so
            return found.start(), "".join(kept)


def _check_c(code: str, check: Check) -> bool:
    quotes, braces = RULES["C"]
    if _C_OFF_RE.search(code):
        check.skipped[quotes] = check.skipped[braces] = "the preprocessor leaves parts of it out"
        return True
    if "??/" in code:
        check.skipped[quotes] = check.skipped[braces] = "it holds the trigraph ??/"
        return True
    code = re.sub(r"\?\?([='()<>!-])", lambda found: _C_TRIGRAPHS[found[1]], code)
    opened: list[tuple[str, int]] = []
    mismatch: Finding | None = None
    readable, whole_macros, elided, digraphs, as_text = True, True, False, False, False
    own_macros: set[str] = set()
    at, line, fresh = 0, 1, True
    while at < len(code):
        if fresh:
            fresh = False
            directive = _C_DIRECTIVE_RE.match(code, at)
            if directive is not None:
                if directive[1] in ("error", "warning"):
                    end, body = _c_line_end(code, directive.end()), ""
                else:
                    end, body = _c_directive(code, directive.end())
                if directive[1] == "define":
                    own_macros.update(re.findall(r"^\s*(\w+)", body))
                    as_text = as_text or "#" in body
                    if any(body.count(one) != body.count(other) for one, other in ("()", "{}", "[]")):
                        whole_macros = False
                line += code.count("\n", at, end)
                at = end
                continue
        token = _C_TOKEN_RE.match(code, at)
        assert token is not None
        kind, text = token.lastgroup, token[0]
        at = token.end()
        if kind == "comment":
            end = code.find("*/", at)
            if end < 0:
                check.add(line, "the comment opened here is not closed.")
                readable = False
                break
            elided = elided or _omits(code, token.start(), end + 2)
            line += code.count("\n", at, end)
            at = end + 2
        elif kind == "line":
            end = _c_line_end(code, at)
            elided = elided or _omits(code, token.start(), end)
            line += code.count("\n", at, end)
            at = end
        elif kind == "quote":
            closed = re.compile(rf"(?:[^{text}\\\n]|\\(?:.|\n))*{text}").match(code, at)
            if closed is None:
                what = "string" if text == '"' else "character constant"
                check.add(line, f"a {what} opened in this line is not closed in it.")
                readable = False
                break
            line += closed[0].count("\n")
            at = closed.end()
        elif kind == "open":
            opened.append((text, line))
        elif kind == "close" and mismatch is None:
            if opened and opened[-1][0] == _C_PAIRS[text]:
                opened.pop()
            elif opened:
                bracket, number = opened[-1]
                mismatch = Finding(line, f"`{text}` does not close the `{bracket}` of line {number}.")
            else:
                mismatch = Finding(line, f"this `{text}` closes nothing.")
        elif kind == "newline":
            line += 1
            fresh = True
        elif kind == "dots":
            # A parameter list, a range of an array and a range of a case have dots of their own.
            before = code[code.rfind("\n", 0, at) + 1:at]
            elided = elided or not (opened and opened[-1][0] in "([" or re.match(r"\s*case\b", before))
        elif kind == "other":
            digraphs = digraphs or _C_DIGRAPH_RE.search(text) is not None
    if elided:
        reason = _ELIDED
    elif not readable:
        reason = "a quote or a comment is open"
    elif not whole_macros:
        reason = "a macro of it opens or closes them"
    elif _C_CONDITIONAL_RE.search(code):
        reason = "the preprocessor chooses between parts of it"
    elif digraphs:
        reason = "it writes brackets as digraphs"
    elif mismatch is None and not opened:
        return True
    elif _C_IF_RE.search(code):  # one of them may stand in a part that is left out
        reason = "the preprocessor chooses between parts of it"
    elif as_text:
        reason = "a macro of it turns code into text"
    elif any(name not in own_macros for name in _C_MACRO_LINE_RE.findall(code)):
        reason = "a macro that the check does not see may open or close them"
    else:
        if mismatch is not None:
            check.findings.append(mismatch)
        else:
            for bracket, number in opened:
                check.add(number, f"the `{bracket}` opened here is not closed.")
        return True
    check.skipped[braces] = reason
    return True
