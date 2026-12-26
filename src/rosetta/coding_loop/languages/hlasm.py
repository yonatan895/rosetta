"""HLASM (ADR-0028; every text proposed 2026-12-25): a program that is assembled, bound and started from a library of its own job.

Nothing here judges what a program does: which data sets, services and modes it may use is the security product's to say.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from pathlib import Path

from rosetta.agent.script_check import check_script
from rosetta.agent.script_repair import repaired
from rosetta.coding_loop.language import IN_OUT, ONCE, PATH, TIME, Language, Left
from rosetta.mcp.backend import UpstreamError
from rosetta.zos_jobs.binder import binder_errors
from rosetta.zos_jobs.messages import scan

TOLD_MAX = 10  # messages of the assembler or the binder
# The two statements that win over the options of our own steps: with them an error can go without its message and without a return code
# (HLASM Programmer's Guide, "Precedence of assembler options"; Language Reference, "ACONTROL instruction").
_HIDES_RE = re.compile(r"\*PROCESS\s.*\bOVERRIDE\b|(?![*]|[.][*])\S*\s+ACONTROL\s+\S*\bFLAG\([^)]*\b\d", re.IGNORECASE)
# What stands in the listing before a statement of the source itself: a print control character, its place and its code if it has them, and its
# number. After the number of a generated or copied one stands a sign (HLASM Programmer's Guide, "Source and object section").
_BEFORE_RE = re.compile(r".[0-9A-F\s]{6,8}\s.*\d\s")
_PLACE_RE = re.compile(r".([0-9A-F]{6,8})\s")
# Statements that make no code. What the listing shows before some of them, such as EQU, is no place of theirs.
_NO_CODE = frozenset(("", "DSECT", "COM", "END", "EQU", "USING", "DROP", "ORG", "ENTRY", "EXTRN", "WXTRN", "AMODE", "RMODE", "PRINT", "TITLE", "SPACE",
                      "EJECT", "PUSH", "POP"))

# How a program mostly ends that does not reach its own end (MVS System Codes).
_MEANS = {
    "S013": "a data set could not be opened",
    "S0C1": "it came to something that is no instruction",
    "S0C4": "it used storage that is not its own",
    "S0C6": "an address or a register did not fit the instruction",
    "S0C7": "a field held no packed decimal number",
    "S0C9": "it divided by zero, or the quotient was too large",
    "S0CB": "it divided by zero, or the quotient was too large",
    "S322": "its time was over",
    "S806": "a module that it called was not found",
    **dict.fromkeys(("SB37", "SD37", "SE37"), "a data set was full"),
}
_NO_DUMP = (f"The system made no dump, so the code is not known. That is usual for S322 ({_MEANS['S322']}), S806 ({_MEANS['S806']}), and SB37, "
            f"SD37 and SE37 ({_MEANS['SB37']}).")
# The head of a dump, with one blank between its words. The module of the PSW is named before its address or after its offset. Two products
# that many systems have, Fault Analyzer and Abend-AID, take the place of the dump, but not in a step with their DD statements IDIOFF and
# ABNLIGNR.
_CODE_RE = re.compile(r"COMPLETION CODE (SYSTEM|USER) ?= ?([0-9A-F]+)")
_PSW_RE = re.compile(r"\bILC (\d+) INTC ([0-9A-F]+)\b")
_MODULE_RE = re.compile(r"PSW LOAD MODULE (?:= ?(\S+) )?ADDRESS ?= ?[0-9A-F]+ OFFSET ?= ?([0-9A-F]+)(?:.{0,40}?\bNAME ?= ?(\S+))?")
DUMP_HEAD = 20  # lines
# The interruptions after which the PSW points at the instruction and not behind it (Tools and Service Aids, "Analysis Procedure"). So it does
# when the time was over.
_AT_ITSELF = {0x10, 0x11, 0x38, 0x39, 0x3A, 0x3B}


def _fault(lines: Sequence[str]) -> str | None:
    if jcl := next((number for number, line in enumerate(lines, 1) if line.startswith("//")), None):
        wrong = [f"Line {jcl}: this is JCL. Give the source alone."]
    elif not any(_operation(line) == "END" for line in lines):
        wrong = ["The source has no END statement, so it may be cut off."]
    else:
        wrong = [f"Line {number}: this can hide messages of the assembler." for number, line in enumerate(lines, 1) if _HIDES_RE.match(line)]
        check = check_script("hlasm", "\n".join(lines))
        wrong += [f"Line {found.line}: {found.text}" for found in check.findings] if check else []
    return "The program was not run. " + " ".join(wrong[:5]) if wrong else None


def _operation(line: str) -> str:
    """What a line of the source asks for, in capital letters; nothing of a comment."""
    words = line[:71].split()
    at = 0 if line.startswith(" ") else 1
    return "" if line.startswith(("*", ".*")) or len(words) <= at else words[at].upper()


def _pieces(left: Left) -> Iterator[tuple[int, list[str]]]:
    """Of the listing what stands from one line of the program to the next, with that line's number, 0 before the first one. A few lines of a
    program are not listed, such as TITLE."""
    at, piece = 0, list[str]()
    for line in left.data_set("LISTING"):
        shown = line.rstrip()
        for number, own in enumerate(left.program[at:], at + 1):
            own = own.rstrip()
            if own and shown.endswith(own) and _BEFORE_RE.fullmatch(shown[: -len(own)]):
                yield at, piece
                at, piece = number, []
                break
        piece.append(line)
    yield at, piece


def _refused(left: Left) -> list[str]:
    """The errors that the binder found, or else the assembler's, because the binder runs after a good assembly only. An MNOTE is told whatever
    its severity: its number does not show it."""
    said = []
    for error in binder_errors(left.data_set("BOUND")):
        line = _line_with(left.program, error.unresolved) if error.unresolved else None
        said.append((f"Line {line}: " if line else "") + f"{error.code} {error.text}")
    for number, piece in () if said else _pieces(left):
        for message in scan(piece, left.source).messages():
            if message.code[-1] in "ESC" or message.code == "ASMA254I":
                place = message.line or number
                where = (f"Line {place}" if place else "Before line 1") + (f", in {message.origin}" if message.origin else "")
                said.append(f"{where}: {message.code} {message.text}")
    return said if len(said) <= TOLD_MAX else [*said[:TOLD_MAX], f"Not shown: {len(said) - TOLD_MAX} more."]


def _line_with(program: Sequence[str], name: str) -> int | None:
    uses = re.compile(rf"(?![*]|[.][*]).*(?<![\w@#$]){re.escape(name)}(?![\w@#$])", re.IGNORECASE)
    return next((number for number, line in enumerate(program, 1) if uses.match(line)), None)


def _ended(left: Left, code: int | None) -> Sequence[str]:
    """Of an abnormal end: its code, what that means, and the statement if it was one of the program's own."""
    if code is not None:
        return ()
    logged = next((step.abend for step in left.steps if step.abend), None)
    try:
        head = " ".join(" ".join(left.data_set("DUMP")[:DUMP_HEAD]).split())
        dumped = _CODE_RE.search(head)
        abend = logged or (dumped[1][0] + dumped[2] if dumped else None)
        if abend is None:
            return () if head else [_NO_DUMP]
        return [abend + (f" ({_MEANS[abend]})" if abend in _MEANS else "") + _where(left, head, abend)]
    except UpstreamError:  # then the end is told without it
        return ()


def _where(left: Left, head: str, abend: str) -> str:
    module, psw = _MODULE_RE.search(head), _PSW_RE.search(head)
    name = module and (module[1] or module[3])
    if module and psw and name == left.name:
        at_itself = abend == "S322" or int(psw[2], 16) in _AT_ITSELF
        if line := _line_at(left, int(module[2], 16) - (0 if at_itself else int(psw[1]))):
            return f", in line {line}: {left.program[line - 1][:71].strip()}"
    elif name:
        return f", in the module {name}."
    return ". A GET or PUT to a data set that is not open can end so." if abend == "S0C1" else "."


def _line_at(left: Left, offset: int) -> int | None:
    """The line of the program whose code stands at this place of the module: the last one that begins there or before. The places go on from
    one control section to the next (option THREAD), and those of a DSECT are none in the module. None when the listing was not read to END:
    then the statement may be a later one. None too when lines follow END: the assembler takes them for another module, whose places begin
    at 0 again (option BATCH). And none when the code may be that of a later statement without a place: a macro call has none when a message
    stands behind it (PRINT NOGEN)."""
    first: int | None = None
    nearest, line, passed, in_module, operation = 0, None, False, True, ""
    for number, piece in _pieces(left):
        if operation == "END":
            return None
        if number > 1 and left.program[number - 2][71:72].strip():  # it belongs to the statement of the line before
            continue
        operation = _operation(left.program[number - 1]) if number else ""
        if operation in ("DSECT", "COM", "END"):  # END shows the place of the entry point
            in_module = False
        elif operation in ("START", "CSECT", "RSECT", "LOCTR"):
            in_module = True
        if not number or not in_module or operation in _NO_CODE:
            continue
        if not passed and not _PLACE_RE.match(piece[0]):
            line = None
        place = next((int(found[1], 16) for shown in piece if (found := _PLACE_RE.match(shown))), None)
        if place is not None:
            first = place if first is None else first
            passed = place - first > offset
            if nearest <= place - first <= offset:
                nearest, line = place - first, number
    return line if operation == "END" else None


_ALONE = "- It is assembled with the system's macro libraries and bound without any other module. Both must end with 0 or 4.\n"

LANGUAGE = Language(
    name="hlasm", title="HLASM", tag="hlasm",
    steps=Path(__file__).with_suffix(".jcl").read_text(encoding="utf-8"), makes={"ASM": 4, "BIND": 4},
    start=lambda lines: "", call=lambda start, argument: ("PROGRAM", argument), fault=_fault, refused=_refused,
    how=f"""\
{ONCE}
{IN_OUT}
  Read and write with QSAM: DSORG=PS, MACRF=GM or MACRF=PM, and EODAD for IN. Leave RECFM, LRECL and BLKSIZE out of a DCB: the data
  sets have them. A record of OUT has 133 bytes. Fill it with blanks, and begin it with the result, not with a print control character.
{_ALONE}\
- Its DCBs must be below 16 MB, so leave out RMODE.
- Use standard linkage: save the registers, take the base register from R15, and have a save area of your own in R13. At the end restore
  the registers, put the return code into R15 and return with BR 14.
- R1 points to a fullword with the address of the argument: a halfword with its length, 0 for none, and then its text.
- What it writes to DD SYSPRINT, in records like those of OUT, is not compared. You see its first lines when a shown test fails. You do
  not see a WTO.
{TIME}
{PATH}
- A statement stands in columns 1 to 71. One that is longer has a mark in column 72 and goes on in column 16. Use no tabs.
- The source ends with END. It has no *PROCESS OVERRIDE and no ACONTROL FLAG with a number: they hide messages of the assembler.""",
    alone=(_ALONE,), beside="""\
- It is assembled with the system's macro libraries and bound with the load modules that it calls. Both must end with 0 or 4.
- Its CSECT has the name of the file. CALL NAME calls another load module, which the binder joins to it, and LINK EP=NAME one that is found
  when it runs. R1 points to a list of addresses, and R15 has the return code afterwards.""",
    wrote="What is known of its end, and what it wrote to SYSPRINT", ended=_ended, repair=lambda lines: repaired("hlasm", lines).lines,
    copies=(
        "* HLASM",
        "COPYIN   CSECT",
        "         SAVE  (14,12)",
        "         LR    12,15",
        "         USING COPYIN,12",
        "         LA    2,SAVEAREA",
        "         ST    13,4(,2)",
        "         ST    2,8(,13)",
        "         LR    13,2",
        "         OPEN  (IN,(INPUT),OUT,(OUTPUT))",
        "NEXT     GET   IN,LINE",
        "         PUT   OUT,LINE",
        "         B     NEXT",
        "DONE     CLOSE (IN,,OUT)",
        "         L     13,4(,13)",
        "         RETURN (14,12),RC=0",
        "SAVEAREA DC    18F'0'",
        "LINE     DC    CL133' '",
        "IN       DCB   DDNAME=IN,DSORG=PS,MACRF=GM,EODAD=DONE",
        "OUT      DCB   DDNAME=OUT,DSORG=PS,MACRF=PM",
        "         END   COPYIN",
    ))
