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
    """One fault: its line in the script, counted from 1, and a sentence for reader and model. A
    name from the script stands in it only in the form its language allows."""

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


_ELLIPSIS_RE = re.compile(r"\.\.\.|…")
_ELIDED = "part of the script is left out"
_JCL_LINE_RE = re.compile(r"//(?:[^\s*]\S*)?\s+(?:JOB|EXEC|DD|PROC)(?:\s|$)")


def check_script(tag: str, code: str) -> Check | None:
    """The check of one fenced block, None when its tag names none of the four languages or its text
    is plainly in another form than the tag says."""
    language = LANGUAGE_OF_TAG.get(tag.lower())
    if language is None:
        return None
    lines = code.split("\n")
    first = next((line for line in lines if line.strip()), "")
    if language != "JCL" and _JCL_LINE_RE.match(first):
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
_JCL_PLAIN_RE = re.compile(r"[A-Z0-9@#$._-]+")
_DLM_RE = re.compile(r"DLM=(?:'((?:[^']|'')+)'|([^,\s']+))")
_SEQUENCE_RE = re.compile(r"[0-9]{8}")


def _card(line: str) -> str:
    """A line without its sequence number."""
    return line[:72].rstrip() if _SEQUENCE_RE.fullmatch(line[72:80]) else line.rstrip()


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
    def __init__(self, check: Check, elided: bool) -> None:
        self.check = check
        self.elided = elided
        self.statement: _Statement | None = None
        self.step: tuple[int, str] | None = None  # the EXEC's line, and the procedure step named last
        self.names: dict[tuple[str, str], int] = {}
        self.job = False
        self.ifs: list[int] = []
        self.proc: int | None = None
        self.control = False  # between CNTL and ENDCNTL
        self.known = False

    def close(self) -> None:
        """The statement read so far is complete."""
        statement, self.statement = self.statement, None
        if statement is None or statement.more or statement.operation == "IF":
            return
        if statement.quoted:
            self.check.add(statement.line, "an apostrophe opened in this statement is not closed.")
        elif not _balanced(statement.operand):
            self.check.add(statement.line, "the parentheses of this statement do not match.")

    def delimiter(self) -> str | None:
        """The end of the in-stream data that the statement just read opens; None when it opens
        none. "" stands for DD * without DLM, which a // ends too."""
        statement = self.statement
        if statement is None or statement.more:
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
            return (named[1] or named[2]).replace("''", "'")
        return "/*" if data else ""

    def _take(self, statement: _Statement, text: str, start: int, number: int) -> None:
        """Read the operand field from start on, then whether the next record continues it."""
        if statement.operation in ("IF", "ELSE", "ENDIF", "PEND"):
            statement.operand += " " + text[start:_LAST]
            statement.more = False
            return
        end, statement.quoted = _operand_end(text, start, statement.quoted)
        if end > _LAST:
            marked = text[_LAST - 1] == "," and len(text) == _LAST + 1
            if not marked:
                self.check.add(number, "the statement runs past column 71; what follows is not read.")
                statement.operand += text[start:end]
                # What the system reads of it is not what was meant: no second finding on it.
                statement.more = text[end - 1] == ","
                return
            end = _LAST
        statement.operand += text[start:end]
        statement.more = (len(text) >= _LAST if statement.quoted
                          else end > start and text[end - 1] == ",")

    def continued(self, number: int, text: str) -> bool:
        """Whether the record continues the open statement; adds what is wrong with it."""
        statement = self.statement
        if statement is None:
            return False
        body = text[2:]
        blank = text.startswith("// ") and body.strip() != ""
        if statement.operation == "IF":
            if blank and not re.search(r"\bTHEN\b", statement.operand.upper()):
                statement.operand += " " + body.strip()
                return True
            return False
        if not statement.more:
            return False
        start = len(text) - len(body.lstrip()) if blank else 0
        if not blank:
            self.check.add(number, "the statement before ends with a comma, and this line does not "
                                   "continue it.")
            statement.more = False
            self.statement = None
            return False
        if statement.quoted:
            if start < 15:
                self.check.add(number, "a value in apostrophes goes on in column 16, not before it.")
            else:
                start = 15
        elif start > 15:
            self.check.add(number, "a continued statement has to start in columns 4 to 16.")
        self._take(statement, text, start, number)
        return True

    def read(self, number: int, text: str) -> None:
        if self.continued(number, text):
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
            if not torn:  # else the line is the rest of the value that was found open
                self._unknown(number, name, word)
            return
        self.known = True
        self._name(number, name.upper())
        statement = self.statement = _Statement(number, word)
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
            self.check.add(number, "this line holds operands, and the statement before it does not end "
                                   "with a comma.")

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
            elif self.job and not self.elided:
                self.check.add(number, "this ENDIF has no IF.")
        elif word == "EXEC":
            self.step = (number, "")
        elif word == "DD" and name and self.step is not None and not self.elided:
            step, _, dd = name.rpartition(".")
            if step:
                self.step = (self.step[0], step)
            if not _JCL_NAME_RE.fullmatch(name):
                return
            key = (f"{self.step[0]} {self.step[1]}", dd)
            if key in self.names:
                self.check.add(number, f"the step already has a DD statement `{dd}` (line {self.names[key]}).")
            else:
                self.names[key] = number

    def end(self) -> None:
        if self.statement is not None and self.statement.more:
            self.statement = None  # shown without its last lines
        self.close()
        if self.job and not self.elided:
            for number in self.ifs:
                self.check.add(number, "this IF has no ENDIF.")
            if self.proc is not None:
                self.check.add(self.proc, "this in-stream procedure has no PEND.")


def _check_jcl(lines: list[str], check: Check) -> bool:
    indent = min((len(line) - len(line.lstrip(" ")) for line in lines if line.strip()), default=0)
    lines = [line[indent:] for line in lines]
    job = _Jcl(check, any(_ELLIPSIS_RE.search(line) for line in lines))
    data: str | None = None
    for number, line in enumerate(lines, 1):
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
            continue
        if not text.startswith("//"):
            if job.known and re.match(r" +//(?:[^\s*]\S*)? +\S", text):
                check.add(number, "a JCL statement starts in column 1.")
            job.continued(number, text)
            continue
        job.read(number, text)
        data = job.delimiter()
    job.end()
    if job.elided:
        check.skipped["duplicate DD names"] = _ELIDED
    return job.known


# ---- REXX -------------------------------------------------------------------------------------

_REXX_TOKEN_RE = re.compile(
    r"(?P<symbol>[A-Za-z0-9@#$_.!?¢£]+)|(?P<open>/\*)|(?P<close>\*/)|(?P<quote>['\"])|(?P<newline>\n)"
    r"|(?P<blank>[ \t\r]+)|(?P<other>.)")
_REXX_COMMENT_RE = re.compile(r"/\*|\*/")


def _rexx_tokens(code: str, check: Check) -> Iterator[tuple[int, str, str]]:
    """(line, kind, text) of every token but blanks and comments; adds the faults of quotes and
    comments, and ends at one that leaves the rest unreadable."""
    at, line = 0, 1
    while at < len(code):
        token = _REXX_TOKEN_RE.match(code, at)
        assert token is not None
        kind, text = token.lastgroup or "other", token[0]
        at = token.end()
        if kind == "open":
            depth, started = 1, line
            while depth:
                mark = _REXX_COMMENT_RE.search(code, at)
                if mark is None:
                    check.add(started, "the comment opened here is not closed.")
                    yield started, "broken", ""
                    return
                depth += 1 if mark[0] == "/*" else -1
                line += code.count("\n", at, mark.end())
                at = mark.end()
            continue
        if kind == "close":
            check.add(line, "this */ closes no comment.")
        elif kind == "quote":
            while True:
                end = code.find(text, at)
                stop = code.find("\n", at)
                if end < 0 or 0 <= stop < end:
                    check.add(line, "a string opened in this line is not closed in it.")
                    yield line, "broken", ""
                    return
                at = end + 1
                if code[at:at + 1] != text:
                    break
                at += 1
            yield line, "string", ""
        elif kind != "blank":
            yield line, kind, text
        if kind == "newline":
            line += 1


def _check_rexx(code: str, check: Check) -> bool:
    opened: list[tuple[str, int]] = []
    start = True  # the next token opens a clause
    condition = False  # the clause is an IF or a WHEN, whose THEN opens another
    last = ""
    broken = False
    pending: tuple[int, str] | None = None  # a keyword, until the next token shows it is no name
    unmatched: list[Finding] = []
    for line, kind, text in _rexx_tokens(code, check):
        if kind == "broken":
            broken = True
            break
        if kind == "newline":
            if last == ",":
                last = ""
                continue
            text = ";"
        if pending is not None:
            keyword_line, word = pending
            pending = None
            if text != "=" and not (word == "END" and text == "("):
                if word == "END":
                    if opened:
                        opened.pop()
                    else:
                        unmatched.append(Finding(keyword_line, "this END closes no DO or SELECT."))
                else:
                    opened.append((word, keyword_line))
        last = text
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
    if _ELLIPSIS_RE.search(code):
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
_NO_LABEL: Final = _words(
    "AMODE RMODE XATTR CATTR ALIAS TITLE PUNCH USING PRINT PUSH POP")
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
    "B BR BE BNE BH BNH BL BNL BZ BNZ BO BNO BP BNP BM BNM BER BNER BHR BNHR BLR BNLR BZR BNZR BOR BNOR "
    "BPR BNPR BMR BNMR J JE JNE JH JNH JL JNL JZ JNZ JO JNO JP JNP JM JNM JNOP JAS JASL JC JCT JCTG JXH "
    "JXLE JLU JLE JLNE JLH JLNH JLL JLNL JLZ JLNZ")
# Operations that no other machine's assembler has.
_HLASM_MARKS: Final = _SECTIONS - {"START", "COM"} | _words(
    "USING DC DS LTORG DCB BALR BASR BAL BASSM STM LM BR LA LARL LHI MVC MVI CLI TM SVC MACRO")
_SYMBOL_RE = re.compile(r"[A-Z@#$_][A-Z0-9@#$_]{0,62}")
# A string with its type and length (C'..', XL4'..', the literal's =CL8'..'), a V or Q constant, an
# attribute's letter, a register number or other digits: none is a name of the module.
_NO_SYMBOL_RE = re.compile(
    r"=?[0-9]*[A-Z]*(?:L\.?(?:[0-9]+|\([^()']*\)))?'(?:[^']|'')*'|=?[VQ](?:L[0-9]+)?\([^()]*\)"
    r"|(?<![A-Z0-9@#$_])(?:[LITKNSDO]')(?=[A-Z@#$_=*])|(?<![A-Z0-9@#$_])[0-9][0-9A-Z]*")
_LITERAL_HEAD_RE = re.compile(r"=[0-9]*[A-Z]+(?:L[0-9]+)?(?=\()")
_RETURN_OPERANDS: Final = {"BR": ("14", "R14"), "BSM": ("0,14", "R0,R14", "0,R14"), "BCR": ("15,14", "15,R14")}


@dataclass
class _Line:
    number: int
    name: str
    operation: str
    operand: str


def _hlasm_operand(text: str, start: int) -> tuple[str, int]:
    """The operand field from start on: to the first blank outside apostrophes, an attribute's
    apostrophe (L'NAME) opening none."""
    at, quoted = start, False
    while at < len(text):
        char = text[at]
        if char == "'":
            attribute = (not quoted and at > start and text[at - 1].upper() in "LITKNSDO"
                         and (at - 1 == start or not re.match(r"[A-Z0-9@#$_&]", text[at - 2].upper()))
                         and re.match(r"[A-Z@#$_=*&]", text[at + 1:at + 2].upper()) is not None
                         and "'" not in text[at + 1:].split(",")[0].split(")")[0].split(" ")[0])
            if not attribute:
                quoted = not quoted
        elif char == " " and not quoted:
            break
        at += 1
    return text[start:at], at


def _hlasm_statements(lines: list[str], check: Check) -> list[_Line]:
    """The statements with their continued operands joined; adds the faults of the columns."""
    out: list[_Line] = []
    current: _Line | None = None
    marked = comma = comment = quoted = False
    marked_at = 0
    for number, line in enumerate(lines, 1):
        if "\t" in line:
            check.skipped["columns and continuation"] = "it holds tab characters"
            marked = comma = False
            current = None
            continue
        text, mark = line[:_LAST].rstrip(), line[_LAST:_LAST + 1].strip()
        start = len(text) - len(text.lstrip())
        if marked:
            if comment:
                # A comment goes on whatever follows; only a statement is lost by it.
                lost = bool(text) and not text.startswith(("*", ".*")) and start < 15
                if lost:
                    check.add(marked_at, "column 72 of this comment is not blank, so the next line is "
                                         "read as part of the comment.")
                else:
                    marked, marked_at = bool(mark), number
                    continue
            elif not text or start < 15:
                check.add(marked_at, "column 72 is not blank, so the next line has to continue this one "
                                     "in column 16; it does not.")
                marked = comma = False
            else:
                if (comma or quoted) and start > 15 and not quoted:
                    check.add(number, "a continued operand starts in column 16.")
                if current is not None and (comma or quoted):
                    more, end = _hlasm_operand(text, 15)
                    current.operand += more
                    comma = more.endswith(",")
                marked, marked_at = bool(mark), number
                continue
        elif comma and text and start == 15 and current is not None:
            check.add(number, f"line {number - 1} ends with a comma and has no mark in column 72, so this "
                              "line does not continue it.")
            comma = False
            continue
        comma = quoted = False
        current = None
        if not text or text.startswith(("*", ".*")):
            comment, marked, marked_at = bool(text), bool(text) and bool(mark), number
            continue
        comment = False
        name = "" if text[0] == " " else text.split(" ", 1)[0]
        rest = text[len(name):]
        at = len(name) + len(rest) - len(rest.lstrip())
        operation = text[at:].split(" ", 1)[0]
        at += len(operation)
        after = text[at:]
        operand, end = "", at
        if after.strip():
            operand, end = _hlasm_operand(text, at + len(after) - len(after.lstrip()))
        current = _Line(number, name.upper(), operation.upper(), operand)
        out.append(current)
        comma = operand.endswith(",")
        quoted = operand.count("'") % 2 == 1 and end >= _LAST
        marked, marked_at = bool(mark), number
    return out


def _symbols(operand: str) -> set[str]:
    text = _NO_SYMBOL_RE.sub(" ", operand.upper())
    text = _LITERAL_HEAD_RE.sub(" ", text)
    return set(_SYMBOL_RE.findall(text))


def _constant_symbols(operand: str) -> set[str]:
    """The names in the address constants of a DC; every other constant names none that counts."""
    found: set[str] = set()
    for constant in re.finditer(r"(?:^|,)[0-9]*(?:A|AD|Y|S)(?:L[0-9]+)?\(((?:[^()']|\([^()']*\))*)\)", operand.upper()):
        found |= _symbols(constant[1])
    return found


def _check_hlasm(lines: list[str], check: Check, *, plain_tag: bool) -> bool:
    """`plain_tag`: the block is tagged asm, which other machines' assemblers use too."""
    statements = _hlasm_statements(lines, check)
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
    if _ELLIPSIS_RE.search(text):
        reason = _ELIDED
    elif "\t" in text:
        reason = "it holds tab characters"
    elif any(operation in ("MACRO", "AIF", "AGO", "OPSYN") or "&" in statement.name + operation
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
            check.skipped["a missing END"] = "it is a part of a module"
    return True


def _check_module(module: list[_Line], check: Check) -> None:
    defined: dict[str, int] = {}
    sections: set[str] = set()
    hidden: set[str] = set()
    for statement in module:
        name, operation = statement.name, statement.operation
        if operation == "YREGS":
            defined.update({f"R{n}": statement.number for n in range(16)})
        elif operation in ("EXTRN", "WXTRN"):
            hidden |= _symbols(re.sub(r"PART\(", "(", statement.operand.upper()))
        if not name or name.startswith(".") or not _SYMBOL_RE.fullmatch(name) or operation in _NO_LABEL:
            continue
        if operation in _SECTIONS:
            sections.add(name)
        elif name in defined:
            check.add(statement.number, f"the label `{name}` is defined twice.")
        else:
            defined[name] = statement.number
    known = _PLAIN | _WITH_SYMBOLS | _QUIET_MACROS | _MACHINE | {"YREGS"}
    if any(statement.operation not in known for statement in module):
        check.skipped["undefined labels"] = "it uses macros or COPY members that the check does not see"
        return
    names = defined.keys() | sections | hidden
    told: set[str] = set()
    for statement in module:
        if statement.operation in _MACHINE or statement.operation in _WITH_SYMBOLS:
            used = _symbols(statement.operand)
        elif statement.operation == "DC":
            used = _constant_symbols(statement.operand)
        else:
            continue
        for symbol in sorted(used - names - told):
            told.add(symbol)
            check.add(statement.number, f"`{symbol}` is not defined in the module.")


# ---- C ----------------------------------------------------------------------------------------

_C_TOKEN_RE = re.compile(
    r"(?P<comment>/\*)|(?P<line>//[^\n]*)|(?P<quote>[\"'])|(?P<open>[({\[])|(?P<close>[)}\]])"
    r"|(?P<newline>\n)|(?P<other>[^/\"'(){}\[\]\n]+|/)")
_C_PAIRS: Final = {")": "(", "}": "{", "]": "["}
_C_OTHER_BRACKETS_RE = re.compile(r"\?\?[<>()/]|<[%:]|[%:]>")
_C_CONDITIONAL_RE = re.compile(r"^[ \t]*#[ \t]*(?:else|elif)\b", re.MULTILINE)
_C_OFF_RE = re.compile(r"^[ \t]*#[ \t]*if[ \t]+0\b", re.MULTILINE)
_C_DIRECTIVE_RE = re.compile(r"[ \t]*#[ \t]*([a-z]*)")


def _c_line_end(code: str, at: int) -> int:
    """The end of the line at stands in, over lines that end with a backslash."""
    while True:
        end = code.find("\n", at)
        if end < 0:
            return len(code)
        if code[end - 1:end] != "\\":
            return end
        at = end + 1


def _check_c(code: str, check: Check) -> bool:
    quotes, braces = RULES["C"]
    if _C_OFF_RE.search(code):
        check.skipped[quotes] = check.skipped[braces] = "the preprocessor leaves parts of it out"
        return True
    opened: list[tuple[str, int]] = []
    mismatch: Finding | None = None
    readable, whole_macros = True, True
    at, line, fresh = 0, 1, True
    while at < len(code):
        if fresh:
            fresh = False
            directive = _C_DIRECTIVE_RE.match(code, at)
            if directive is not None:
                end = _c_line_end(code, directive.end())
                body = code[directive.end():end]
                if "/*" not in body or directive[1] in ("error", "warning"):
                    if directive[1] == "define" and any(
                            body.count(one) != body.count(other) for one, other in ("()", "{}", "[]")):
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
            line += code.count("\n", at, end)
            at = end + 2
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
                mismatch = Finding(line, f"`{text}` does not close the `{opened[-1][0]}` of line {opened[-1][1]}.")
            else:
                mismatch = Finding(line, f"this `{text}` closes nothing.")
        elif kind == "newline":
            line += 1
            fresh = True
    if _ELLIPSIS_RE.search(code):
        check.skipped[braces] = _ELIDED
    elif not readable:
        check.skipped[braces] = "a quote or a comment is open"
    elif not whole_macros or _C_CONDITIONAL_RE.search(code) or _C_OTHER_BRACKETS_RE.search(code):
        check.skipped[braces] = "macros, the preprocessor or trigraphs decide them"
    elif mismatch is not None:
        check.findings.append(mismatch)
    else:
        for bracket, number in opened:
            check.add(number, f"the `{bracket}` opened here is not closed.")
    return True
