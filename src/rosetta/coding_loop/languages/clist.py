"""CLIST (ADR-0028): a command list, copied into a library and started by batch TSO/E.

TSO/E goes on behind most of what it does not take, and the return code does not tell. So its messages are read, by their numbers. They come to
the same file as what the program writes with WRITE, and a line of its own that begins with such a number looks like one. Nothing here judges what
a program does: which data sets, commands and programs it may use is the security product's to say.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from textwrap import indent

from rosetta.coding_loop.language import IN_OUT, ONCE, PATH, TIME, Language, Left

LAST_COLUMN = 72  # of a record of 80 characters TSO/E takes the last eight for a line number
LINES_TOLD = 14
# PROFILE as the first command, because the numbers are off for a new user. IKJEFT1A and IKJEFT1B would not give the code of EXIT.
_STARTS = "IKJEFT01", "PROFILE MSGID"
# The messages on a command that is not there or is none, and those of EXEC on a statement (TSO/E Messages). Two of the latter speak of
# something else: IKJ56529I of the test's argument, and IKJ56546I shows the options of CONTROL.
_NUMBER = r"IKJ56(?!529|546)(?:479|5[0-4]\d|550|584|62[123])I"
_REFUSED_RE = re.compile(rf"[ 01+-]? *({_NUMBER} .*)")
_LIKE_ONE_RE = re.compile(rf"\bWRITE(?:NR)? +(?:&(?:NR)?STR\( *)?{_NUMBER}\b", re.IGNORECASE)
_STATEMENT_RE = re.compile(r"\bSTMT (\d+)\b")
_SHOWN_BEFORE = ("IKJ56541I", "IKJ56545I")  # the line before one of these is its statement, with the values in it
_PROFILE_RE = re.compile(r"\bPROF(?:ILE)?\b", re.IGNORECASE)
_NO_NUMBERS_RE = re.compile(r"\bNOMS(?:G(?:ID?)?)?\b", re.IGNORECASE)  # TSO/E takes the first letters of an operand for it
_COMMENT_RE = re.compile(r"/\*.*?(?:\*/|$)")  # it ends with its line at the latest


def _faults(lines: Sequence[str]) -> Iterator[tuple[int, str]]:
    codes = [_COMMENT_RE.sub(lambda comment: " " * len(comment[0]), line).rstrip() for line in lines]
    if "REXX" in "".join(lines[:1]).upper():
        yield 1, "a program with the word REXX in its first line, in a comment too, is run as a REXX exec. Write a CLIST without that word there."
    for number, code in enumerate(codes, 1):
        if len(code) > LAST_COLUMN:
            yield number, f"what stands behind column {LAST_COLUMN} is not read. Go on in the next line, with + at the end of this one."
    for number, statement in _statements(codes):
        # Two searches, because one for both words would begin again at each PROFILE of a long statement.
        if (profile := _PROFILE_RE.search(statement)) and _NO_NUMBERS_RE.search(statement, profile.end()):
            yield number, "leave NOMSGID out. It takes the numbers from the system's messages, by which a statement is found that the system did not take."
        if _LIKE_ONE_RE.search(statement):
            yield number, ("begin what WRITE writes here with another word. A line that begins with the number of such a message cannot be told from "
                           "the message.")


def _statements(codes: Iterable[str]) -> Iterator[tuple[int, str]]:
    """Each statement in one piece, with the number of its first line. A sign at the end of a line joins it with the next one."""
    first, text = 0, ""
    for number, code in enumerate(codes, 1):
        first, text = first or number, text + code.rstrip("+-")
        if not code.endswith(("+", "-")):
            yield first, text
            first, text = 0, ""


def _fault(lines: Sequence[str]) -> str | None:
    wrong = sorted(_faults(lines))[:5]
    return "The program was not run. " + " ".join(f"Line {number}: {text}" for number, text in wrong) if wrong else None


def _refused_part(left: Left) -> list[str]:
    said = left.data_set("SAID")
    told: dict[tuple[str, str], None] = {}  # once each: a statement can stand in a loop
    for at, line in enumerate(said):
        if (found := _REFUSED_RE.match(line)) is None:
            continue
        message, where = " ".join(found[1].split()), ""
        if (statement := _STATEMENT_RE.search(message)) and 1 <= (number := int(statement[1])) <= len(left.program):
            where = f"Line {number}: {left.program[number - 1].strip()}"
        elif message.startswith(_SHOWN_BEFORE) and at:
            where = said[at - 1].strip()
        told[where, message] = None
    return [line for where, message in told for line in ((where, f"  {message}") if where else (message,))][:LINES_TOLD]


_COPIES = """\
PROC 0
CONTROL NOFLUSH ASIS
SET EOF = NO
ERROR DO
  SET RC = &LASTCC
  IF &RC = 400 THEN SET EOF = YES
  ELSE DO
    WRITE ERROR &RC
    EXIT CODE(12)
  END
  RETURN
END
OPENFILE IN INPUT
OPENFILE OUT OUTPUT
GETFILE IN
DO WHILE &EOF = NO
  SET OUT = &SYSNSUB(1,&IN)
  PUTFILE OUT
  GETFILE IN
END
CLOSFILE IN
CLOSFILE OUT
EXIT CODE(0)"""

LANGUAGE = Language(
    name="clist", title="CLIST", tag="clist",
    steps=Path(__file__).with_suffix(".jcl").read_text(encoding="utf-8"), makes={"LIB": 0},
    start=lambda lines: "", call=lambda start, argument: _STARTS, fault=_fault,
    refused=lambda left: (),  # it is only copied: TSO/E reads it when it runs
    refused_part=_refused_part, errs=("PROC 0", "CONTROL NOSUCH", "EXIT CODE(0)"),
    how=f"""\
{ONCE}
  PROC, the first statement, takes the argument as a user types it behind the name, in capitals: PROC 1 A one word, PROC 0 LIMIT(10) the form
  LIMIT(5). The program does not run when a test gives no word for A.
{IN_OUT}
  This program copies IN to OUT. Its ERROR routine knows the end of IN by the code 400, and ends the program at any other one, that of a
  command too:
{indent(_COPIES, "    ")}
- In &IN alone an ampersand of the record begins a variable, and an operator such as - is computed. &SYSNSUB(1,&IN) takes the record as it is.
- A record has blanks up to its end, and with them it is no number. Write SET N = &IN, test &DATATYPE(&N) = NUM, and compute with &N.
- End with EXIT CODE(n): n is the return code. A program that only ends has the code of its last command.
- A test fails when the system does not take a statement or a command, even if the program goes on. You see the message. Do not switch
  messages off, and begin no line of WRITE with the number of one, because the two look alike.
- What it writes with WRITE is not compared. You see its first lines when a shown test fails.
{TIME}
{PATH}
  Read it like IN. SET L = &SYSINDEX(&STR( ),&PATH) - 1 gives the length of the name, and &SUBSTR(1:&L,&PATH) the name without blanks.
- A line has at most {LAST_COLUMN} characters, without tabs. Write statements in capitals. A + at the end of a line continues it.""",
    wrote="It wrote with WRITE, or the system wrote for it",
    copies=tuple(_COPIES.split("\n")))
