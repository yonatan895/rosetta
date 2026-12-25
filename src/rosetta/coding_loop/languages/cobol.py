"""COBOL (ADR-0028; every text proposed 2026-12-25): a program that is compiled, bound and started from a library of its own job.

The compiler's release is not asked for: what is used here of its options, data sets and messages is the same in release 4 and release 6 of
Enterprise COBOL. Nothing here judges what a program does, which is the security product's to say.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path

from rosetta.coding_loop.agreement import OUTPUT_CHARS
from rosetta.coding_loop.language import IN_OUT, ONCE, PATH, TIME, Language, Left
from rosetta.mcp.backend import UpstreamError
from rosetta.zos_jobs.binder import binder_errors
from rosetta.zos_jobs.connection import RECORD_CHARS

TOLD_MAX = 10  # messages of the compiler, the binder or Language Environment
# A statement with options for the compiler. It stands before a program, and its line is not counted in the numbers of messages (Programming
# Guide, "Specifying compiler options in the PROCESS (CBL) statement"). Its options win over those of our own step.
_OPTIONS_RE = re.compile(r"(?:[0-9].{5})?\s*(?:CBL|PROCESS)\s[^.]*", re.IGNORECASE)
_FLAG_RE = re.compile(r"\b(?:NO)?F(?:LAG)?\b", re.IGNORECASE)
# The first line of a message, behind a print control character if there is one: in the listing the number of its line, if it has one, then its
# code, whose last letter says how bad it is, and its text (Programming Guide, "Format of compiler diagnostic messages"; Run-Time Messages).
_MESSAGE_RE = re.compile(r".?\s*(?:([0-9]+)\s+)?((?:IGY[A-Z]{2}[0-9]{4}-|IGZ[0-9]{4}|CEE[0-9]{4})([IWESCU]))\s+(\S.*)")
# Where an error was at run time: the name of a program, the number of the line if the program has it, and addresses. Those and a relative
# location differ from one version of a program to the next, though the same is wrong.
_PLACE_RE = re.compile(r" From (?:compile unit|entry point) (\S+)(?:.* at statement ([0-9]+))?.*", re.IGNORECASE)
_LOCATION_RE = re.compile(r" at relative location X'[0-9A-F]+'", re.IGNORECASE)
_NAME_RE = re.compile(r"\bPROGRAM-ID\s*\.\s*['\"]?([\w-]+)", re.IGNORECASE)
_CALL_RE = re.compile(r".{6}[^*/].*?\bCALL\s+(['\"])(.+?)\1", re.IGNORECASE)  # in a line that is no comment
_SILENT = "Language Environment wrote no message. That is usual for S322 (its time was over), and for SB37, SD37 and SE37 (a data set was full)."


def _fault(lines: Sequence[str]) -> str | None:
    if jcl := next((number for number, line in enumerate(lines, 1) if line.startswith("//")), None):
        wrong = [f"Line {jcl}: this is JCL. Give the source alone."]
    else:
        wrong = [f"Line {number}: {text}" for number, line in enumerate(lines, 1) if (text := _unseen(line))]
    return "The program was not run. " + " ".join(wrong[:5]) if wrong else None


def _unseen(line: str) -> str | None:
    """What would go wrong without a message of the compiler."""
    if _OPTIONS_RE.fullmatch(line) and _FLAG_RE.search(line):
        return "FLAG can hide messages of the compiler."
    if line[72:].strip() and line[6:7] not in ("*", "/") and "*>" not in line[:72]:
        return "the compiler does not read what stands behind column 72."
    return None


def _counted(program: Sequence[str]) -> list[int]:
    """The lines as the compiler counts them, without those that hold options for it."""
    return [number for number, line in enumerate(program, 1) if not _OPTIONS_RE.fullmatch(line)]


def _line(counted: Sequence[int], number: str | None) -> int | None:
    return counted[int(number) - 1] if number and 0 < int(number) <= len(counted) else None


def _whole(lines: Iterable[str], letters: str) -> Iterator[tuple[str | None, str]]:
    """The number of its line, if it names one first, and the text of each message, which goes on in lines that are indented further."""
    number, text = None, ""
    for line in filter(None, map(str.rstrip, lines)):
        begun = _MESSAGE_RE.fullmatch(line)
        if text and not begun and line[:6].isspace():
            text = f"{text} {' '.join(line.split())}"
            continue
        if text:
            yield number, text
        number, text = (begun[1], f"{begun[2]} {' '.join(begun[4].split())}") if begun and begun[3] in letters else (None, "")
    if text:
        yield number, text


def _refused(left: Left) -> list[str]:
    """What the compiler said against the program, or the binder, which runs after a good compilation only."""
    counted, found = _counted(left.program), list[tuple[int | None, str]]()
    for number, text in _whole(left.data_set("LISTING"), "ESU"):
        text, same, others = text.partition(" Same message on line: ")
        found.append((_line(counted, number), text + (f" The same is wrong in {len(others.split())} more places." if same else "")))
    found += [(_line_that_calls(left.program, error.unresolved), f"{error.code} {error.text}") for error in binder_errors(left.data_set("BOUND"))]
    return _told(left.program, found)


def _line_that_calls(program: Sequence[str], name: str | None) -> int | None:
    return next((number for number, line in enumerate(program, 1) if (call := _CALL_RE.match(line)) and _short(call[2]) == name), None)


def _ended(left: Left, code: int | None) -> Sequence[str]:
    """What was said while the program ran. A program that takes an error for its own to handle can end with any code."""
    try:
        said = left.data_set("MESSAGES")
    except UpstreamError:  # then the end is told without it
        return ()
    names = {_short(name) for name in _NAME_RE.findall("\n".join(line[6:72] for line in left.program))}
    counted, found = _counted(left.program), list[tuple[int | None, str]]()
    for _, text in _whole(said, "WESC"):
        text, at = _LOCATION_RE.sub("", text), None
        if place := _PLACE_RE.search(text):
            ours, text = _short(place[1]) in names, text[:place.start()]
            at = _line(counted, place[2]) if ours else None
            text += "" if ours else f" That was in {place[1]}, which is not in this source."
        found.append((at, text))
    return _told(left.program, found) or ([_SILENT] if code is None else ())


def _short(name: str) -> str:
    """A program's name as the compiler gives it to the outside unless the site has it otherwise (PGMNAME(COMPAT))."""
    return name.upper().replace("-", "0")[:8]


def _told(program: Sequence[str], found: Iterable[tuple[int | None, str]]) -> list[str]:
    """Each message once, under its line of the program."""
    messages, under = list(dict.fromkeys(found)), dict[int | None, list[str]]()
    for line, text in messages[:TOLD_MAX]:
        under.setdefault(line, []).append(text)
    told = [shown for line, texts in under.items()
            for shown in ([f"Line {line}: {program[line - 1].strip()}", *(f"  {text}" for text in texts)] if line else texts)]
    return told if len(messages) <= TOLD_MAX else [*told, f"Not shown: {len(messages) - TOLD_MAX} more."]


# The options of the step COB are short forms, because a PARM has 100 characters. TEST and NOOPT let a message at run time name the line that
# failed, and SSR lets a wrong subscript be such a message. OBJ, NOD and NOTERM ask for an object module and for nothing that needs a DD
# statement more. NODYN lets a program find another one of its source. OUT keeps what a program displays apart from the messages, and from
# those of a sort. NONUM numbers the lines as they stand. The others keep the listing short, so that no message is behind the lines that are
# read. All else is as the system's owners set it.
LANGUAGE = Language(
    name="cobol", title="COBOL", tag="cobol",
    # The compiler may have changed or left out what it gives severity E, so what would run is not what one reads.
    steps=Path(__file__).with_suffix(".jcl").read_text(encoding="utf-8"), makes={"COB": 4, "BIND": 4},
    # The part of a PARM behind its last slash is for Language Environment (Programming Guide of that, "COBOL compatibility considerations").
    start=lambda lines: "", call=lambda start, argument: ("PROGRAM", f"{argument}/" if "/" in argument else argument),
    fault=_fault, refused=_refused,
    how=f"""\
{ONCE}
{IN_OUT}
  Write ASSIGN TO S-IN and ASSIGN TO S-OUT, because IN alone is a reserved word. Give both files RECORDING MODE F, BLOCK CONTAINS 0
  RECORDS, and records of exactly {RECORD_CHARS} and {OUTPUT_CHARS} characters, or OPEN ends with file status 39. Begin a record of OUT with the result, not
  with a print control character, and write it without ADVANCING.
- It is compiled with Enterprise COBOL and bound with Language Environment. Both must end with 0 or 4. There are no copybooks.
- All of it is in this one source. If that holds several programs, the first one is started, and each ends with END PROGRAM.
- The argument comes with PROCEDURE DIVISION USING, as a group of the LINKAGE SECTION: its length, PIC S9(4) COMP, 0 for none, and then
  its text. Read no more of the text than that.
- Put the return code into RETURN-CODE and end with GOBACK.
- What it writes with DISPLAY is not compared. You see its first lines when a shown test fails.
{TIME}
{PATH}
- Fixed form: a comment has * in column 7, names of divisions, sections and paragraphs begin in column 8, and statements stand in columns
  12 to 72. Nothing stands behind column 72. Use no tabs.
- The compiler's release is not known. Leave out what only new ones have, such as comments with *> and the function TRIM.""",
    wrote="What is known of its end, and what it wrote with DISPLAY", ended=_ended,
    copies=(
        "       IDENTIFICATION DIVISION.",
        "       PROGRAM-ID. COPYIN.",
        "       ENVIRONMENT DIVISION.",
        "       INPUT-OUTPUT SECTION.",
        "       FILE-CONTROL.",
        "           SELECT INPUT-FILE ASSIGN TO S-IN.",
        "           SELECT OUTPUT-FILE ASSIGN TO S-OUT.",
        "       DATA DIVISION.",
        "       FILE SECTION.",
        "       FD  INPUT-FILE RECORDING MODE F BLOCK CONTAINS 0 RECORDS.",
        "       01  INPUT-RECORD PIC X(80).",
        "       FD  OUTPUT-FILE RECORDING MODE F BLOCK CONTAINS 0 RECORDS.",
        "       01  OUTPUT-RECORD PIC X(133).",
        "       PROCEDURE DIVISION.",
        "           OPEN INPUT INPUT-FILE OUTPUT OUTPUT-FILE.",
        "       NEXT-LINE.",
        "           READ INPUT-FILE AT END GO TO LAST-LINE.",
        "           WRITE OUTPUT-RECORD FROM INPUT-RECORD.",
        "           GO TO NEXT-LINE.",
        "       LAST-LINE.",
        "           CLOSE INPUT-FILE OUTPUT-FILE.",
        "           GOBACK.",
    ))
