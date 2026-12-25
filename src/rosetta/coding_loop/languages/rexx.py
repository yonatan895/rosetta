"""REXX (ADR-0028): an exec, copied into a library and started by the plain interpreter or by batch TSO/E.

Nothing here judges what a program does: which data sets, commands and programs it may use is the security product's to say.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from rosetta.agent.script_check import check_script
from rosetta.agent.script_repair import repaired
from rosetta.coding_loop.language import IN_OUT, ONCE, PATH, TIME, Language
from rosetta.zos_jobs.connection import RECORD_CHARS

PLAIN, WITH_TSO = "plain", "tso"
_COMMENT_RE = re.compile(r"/\*|\*/")
# The external functions that only a TSO/E address space has (TSO/E REXX Reference, "TSO/E external functions"): MVSVAR, SETLANG,
# STORAGE and SYSCPUS are in every one.
_NEEDS_TSO_RE = re.compile(
    r"\bADDRESS\s+(['\"]?)TSO\1(?![\w@#$])|(?<![\w@#$.])(?:GETMSG|LISTDSI|MSG|OUTTRAP|PROMPT|SYSDSN|SYSVAR|TRAPMSG)\(",
    re.IGNORECASE)


def _fault(lines: Sequence[str]) -> str | None:
    check = check_script("rexx", "\n".join(lines))
    if check is None or not check.findings:
        return None
    return "The program was not run. " + " ".join(f"Line {found.line}: {found.text}" for found in check.findings[:5])


def _start(lines: Sequence[str]) -> str:
    """This rule decides, from the text: batch TSO/E when the exec says ADDRESS TSO or calls a function that only TSO/E has, else the plain
    interpreter, which reaches less. A wrong choice costs a failed test and nothing else: both run as the same user, in the same job, with
    the same limits."""
    return WITH_TSO if _NEEDS_TSO_RE.search(_without_comments("\n".join(lines))) else PLAIN


def _call(start: str, argument: str) -> tuple[str, str]:
    interpreter, member = ("IKJEFT1B", "%PROGRAM") if start == WITH_TSO else ("IRXJCL", "PROGRAM")
    return interpreter, f"{member} {argument}".rstrip()


def _without_comments(code: str) -> str:
    kept: list[str] = []
    at = depth = 0
    for mark in _COMMENT_RE.finditer(code):
        if depth == 0:
            kept.append(code[at : mark.start()])
        depth = max(0, depth + (1 if mark[0] == "/*" else -1))
        at = mark.end()
    return " ".join([*kept, code[at:] if depth == 0 else ""])


LANGUAGE = Language(
    name="rexx", title="REXX", tag="rexx",
    steps=Path(__file__).with_suffix(".jcl").read_text(encoding="utf-8"), makes={"LIB": 0},
    start=_start, call=_call, fault=_fault,
    refused=lambda left: (),  # an exec is only copied: the interpreter reads it when it runs
    how=f"""\
{ONCE}
{IN_OUT}
  Read and write with EXECIO. The number on EXIT is the return code.
- Without TSO/E. A program that needs TSO/E commands or functions says ADDRESS TSO, and is then run in batch TSO/E.
- What it writes with SAY is not compared. You see its first lines when a shown test fails.
{TIME}
{PATH}
- A line has at most {RECORD_CHARS} characters, without tabs.""",
    wrote="It wrote with SAY, or the system wrote for it", repair=lambda lines: repaired("rexx", lines).lines,
    copies=("/* REXX */", "ADDRESS TSO", "'EXECIO * DISKR IN (STEM L. FINIS'", "'EXECIO' L.0 'DISKW OUT (STEM L. FINIS'", "EXIT RC"))
