"""What is taken of a model's answer (ADR-0028)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from rosetta.zos_jobs.connection import RECORD_CHARS, SOURCE_LINES_MAX
from rosetta.zos_jobs.reports import Reason, Refused
from rosetta.zos_jobs.service import check_source

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
THINKING: Final = ("reasoning_content", "reasoning")  # how servers name what a model thinks, beside its answer
# Why a server ends an answer before its end, as it names it, and what the model is told.
CUTS: Final = {
    "length": "Your last answer reached the length limit before it was whole, so nothing of it was taken. What you think counts towards that limit: "
              "settle only what is still open, briefly, and then write the whole answer.",
    "repetition": "The model server cut your last answer because it repeated the same characters, so nothing of it was taken. Do not write out long rows "
                  "of equal characters.",
}


class NoProgram(Exception):
    """The answer holds no program that can be taken. The text is for the model and holds nothing of the answer."""


class Cut(NoProgram):
    """The server cut the answer before its block was whole. `how` is one of `CUTS`; `thought` is what the model had thought by then, to go on from."""

    def __init__(self, how: str, thought: str = "") -> None:
        super().__init__(CUTS[how])
        self.how, self.thought = how, thought if how == "length" else ""


def cut_twice(faults: Sequence[str]) -> str:
    """How the server cut the last of two or more answers, one of `CUTS`; "" where it did not cut two."""
    cuts = [how for fault in faults for how, told in CUTS.items() if fault == told]
    return cuts[-1] if len(cuts) >= 2 else ""


def thought_of(message: Mapping[str, Any]) -> str:
    """What the model thought, in a message or a part of one."""
    return next((message[name] for name in THINKING if isinstance(message.get(name), str)), "")


def block_of(answer: str, whole: str = "the whole program", *, ended: str = "", thought: str = "") -> str:
    """The one fenced block of an answer, which was asked to hold `whole`. Whatever else the answer says, that the program is right
    too, is not read. `ended` is why it ended, by the server's word: without a whole block one that was cut is a `Cut`."""
    try:
        return _block_of(answer, whole)
    except NoProgram:
        if ended in CUTS:
            raise Cut(ended, thought) from None
        raise


def _block_of(answer: str, whole: str) -> str:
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
