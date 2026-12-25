"""What is judged of a model's answer and of a REXX program before it is sent (ADR-0028).

Nothing here judges what a program does: which data sets, commands and programs it may use is the security product's to say.
"""

from __future__ import annotations

import re

from rosetta.agent.script_check import check_script
from rosetta.zos_jobs.connection import RECORD_CHARS, SOURCE_LINES_MAX
from rosetta.zos_jobs.reports import Reason, Refused
from rosetta.zos_jobs.service import check_source

PLAIN, WITH_TSO = "IRXJCL", "IKJEFT1B"
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_COMMENT_RE = re.compile(r"/\*|\*/")
# Every TSO/E external function but SETLANG and STORAGE, which every address space has (TSO/E REXX Reference, "Writing execs
# that run in the TSO/E address space").
_NEEDS_TSO_RE = re.compile(
    r"\bADDRESS\s+(['\"]?)TSO\1(?![\w@#$])|(?<![\w@#$.])(?:GETMSG|LISTDSI|MSG|MVSVAR|OUTTRAP|PROMPT|SYSCPUS|SYSDSN|SYSVAR"
    r"|TRAPMSG)\(", re.IGNORECASE)


class NoProgram(Exception):
    """The answer holds no program that can be taken. The text is for the model and holds nothing of the answer."""


def block_of(answer: str, whole: str = "the whole program") -> str:
    """The one fenced block of an answer, which was asked to hold `whole`. Whatever else the answer says, that the program is right
    too, is not read."""
    blocks: list[list[str]] = []
    fence = ""
    for line in answer.replace("\r\n", "\n").split("\n"):
        found = _FENCE_RE.match(line)
        if fence:
            if found and found[1].startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
            else:
                blocks[-1].append(line)
        elif found:
            fence = found[1]
            blocks.append([])
    if fence:
        raise NoProgram(f"Your last answer broke off inside its fenced code block. Answer with {whole} in one block.")
    if len(blocks) != 1:
        count = "no fenced code block" if not blocks else f"{len(blocks)} fenced code blocks"
        raise NoProgram(f"Your last answer held {count}. Answer with {whole} in exactly one.")
    if not any(line.strip() for line in blocks[0]):
        raise NoProgram(f"The fenced code block of your last answer was empty. Answer with {whole} in it.")
    return "\n".join(blocks[0])


def records(program: str) -> list[str]:
    """The lines as they are stored on z/OS. `NoProgram` says why a program cannot be stored unchanged."""
    try:
        return check_source(program)
    except Refused as refusal:
        raise NoProgram({
            Reason.TOO_MANY_LINES: f"The program has more than {SOURCE_LINES_MAX} lines, so it was not run.",
            Reason.LINE_TOO_LONG: f"Line {refusal.line} of the program is longer than {RECORD_CHARS} characters, so it was not run.",
            Reason.CHARACTER: f"Line {refusal.line} of the program holds a tab or a character that the code page does not have, "
                              "so it was not run.",
        }.get(refusal.reason, "The program is empty.")) from None


def form_fault(lines: list[str]) -> str | None:
    """Faults that are certain from the text alone, so that no job is spent on them."""
    check = check_script("rexx", "\n".join(lines))
    if check is None or not check.findings:
        return None
    return "The program was not run. " + " ".join(f"Line {found.line}: {found.text}" for found in check.findings[:5])


def runner_of(lines: list[str]) -> str:
    """The program that runs the exec. This rule decides, from the text: batch TSO/E when the exec says ADDRESS TSO or calls a
    function that only TSO/E has, else the plain one, which reaches less. A wrong choice costs a failed test and nothing else:
    both run as the same user, in the same job, with the same limits."""
    return WITH_TSO if _NEEDS_TSO_RE.search(_without_comments("\n".join(lines))) else PLAIN


def _without_comments(code: str) -> str:
    kept: list[str] = []
    at = depth = 0
    for mark in _COMMENT_RE.finditer(code):
        if depth == 0:
            kept.append(code[at : mark.start()])
        depth = max(0, depth + (1 if mark[0] == "/*" else -1))
        at = mark.end()
    return " ".join([*kept, code[at:] if depth == 0 else ""])
