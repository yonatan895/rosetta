"""What is taken of a model's answer (ADR-0028)."""

from __future__ import annotations

import re
from collections.abc import Sequence

from rosetta.zos_jobs.connection import RECORD_CHARS, SOURCE_LINES_MAX
from rosetta.zos_jobs.reports import Reason, Refused
from rosetta.zos_jobs.service import check_source

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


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


def records(program: str) -> Sequence[str]:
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
