"""What the system said against JCL that stands between the steps of a job of ours, with the statement that it means (ADR-0028).

The messages are those of MVS System Messages, volumes 7 and 8, and of JES3 Messages. The listing of a job's statements is described in MVS JCL
Reference, "Identification of Statements in Job Log".
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass

from rosetta.zos_jobs.jcltext import Statement
from rosetta.zos_jobs.joblog import Step
from rosetta.zos_jobs.jobstatement import JCL_LAST_COLUMN

_ID = r"(?:[A-Z]{3,5}[0-9]{2,5}[A-Z]|IAT[0-9]{4}|\$HASP[0-9]+)"
_MESSAGE_RE = re.compile(rf"[ 01-]?\s*({_ID})\s+\S")
# Messages that come with every step or job, or that `read_log` reads. None of them says why something failed.
_EACH_RE = re.compile(
    r"IEF(?:03[23]|142|20[26]|23[67]|272|28[58]|37[3-6]|40[34]|45[023]|472)I|IEFA111I|IEFC(?:00[12]|037|039|452|653)I|IGD10[0-9]I|IEA995I"
    r"|ICH70001I|IRR010I|TSS700[01]I|IAT.*|\$HASP.*")
_LINES = 3  # of one message
# Under the heading "STMT NO. MESSAGE": what was found before the job began.
_CONVERTER_RE = re.compile(rf"(?:[ 01-](?=\s))?\s*([0-9]+)\s+({_ID})\s+\S")
# JES3 looks for the data sets of a job before it starts it, and ends the job when one is not there.
_LOOKS_RE = re.compile(r"(?<![\w+@])IAT4401\s+LOCATE FOR STEP=([^,\s]+),?\s*DD=([^,\s]+),?\s+(DSN=\S+)")
_NOT_THERE_RE = re.compile(r"(?<![\w+@])(IAT440[345]\s.*\S)")
_VOLUME_OF_RE = re.compile(r"INVALID FOR [^,\s]*,\s*([^,\s]+),\s*(\S+)")
# A print control character, the number of a statement on its first line, and the sign of where the line comes from: // for the job's own
# text, ++ for a procedure in it, XX for one of a library, and +/ or X/ for a DD statement of either that the job overrides.
_LISTED_RE = re.compile(r"(?:[ 01+-](?=\s))?\s*(?:([0-9]+)\s+)?(//|\+\+|\+/|XX|X/)(.*)")


def messages(lines: Iterable[str]) -> list[list[str]]:
    """The messages among lines of the log that can say why something failed, each with its next lines. What the system says of every step is
    left out, and what a program wrote."""
    told: list[list[str]] = []
    goes_on = False
    for line in lines:
        text = " ".join(line.split())
        if text[:1] in ("", "+", "@"):
            continue
        if found := _MESSAGE_RE.match(line):
            if goes_on := _EACH_RE.fullmatch(found[1]) is None:
                told.append([" ".join(line[found.start(1):].split())])
        elif goes_on and len(told[-1]) < _LINES:
            told[-1].append(text)
    return told


def before_the_job(lines: Iterable[str]) -> Iterator[tuple[int, str]]:
    """What was found wrong before the job began: each message with the number of its statement."""
    for line in lines:
        if (found := _CONVERTER_RE.match(line)) and not _EACH_RE.fullmatch(found[2]):
            yield int(found[1]), " ".join(line[found.start(2):].split())


def not_there(lines: Iterable[str]) -> Iterator[tuple[str, str, str]]:
    """The same of the data sets that JES3 did not find: step, DD statement and message."""
    step = dd = name = ""
    for line in lines:
        if looks := _LOOKS_RE.search(line):
            step, dd, name = looks.groups()
        elif found := _NOT_THERE_RE.search(line):
            volume = _VOLUME_OF_RE.search(line)
            yield (volume[1], volume[2], found[1]) if volume else (step, dd, f"{found[1]}, {name}")


@dataclass(frozen=True, slots=True)
class Place:
    line: int  # of the program
    text: str
    called: bool = False  # the statement stands in the procedure of a library that the one in this line calls


def meant(program: Sequence[Statement], step: Step, message: str) -> Place | None:
    """The statement that a message on a step means: the DD statement that it names, else the one of the step."""
    calls = next((one for one in program if one.operation == "EXEC" and one.name == step.name and not one.procedure), None)
    if calls is None:
        return None
    dds = [one for one in program if one.step == step.name and not one.procedure and one is not calls]
    at = calls
    if step.within:  # a DD statement behind the call that names the step of the procedure comes first
        dds = [one for one in dds if one.name.startswith(f"{step.within}.")]
        own = [one for one in program if one.procedure == calls.calls and one.step == step.within]
        at, dds = own[0] if own else calls, dds + own[1:]
    named = {one.name.rpartition(".")[2]: number for number, one in reversed(list(enumerate(dds))) if one.name and one.operation == "DD"}
    for word in re.finditer(r"([A-Z0-9@#$]+)(?:\s*\+\s*([0-9]+))?", message.partition(step.name)[2]):
        if word[1] in named:  # and the number of one that is concatenated to it
            at = dds[min(named[word[1]] + int(word[2] or 0), len(dds) - 1)]
            break
    return Place(at.line, at.text)


class Listing:
    """The statements of a job as its log shows them. `behind` is the line of ours before the program, and `first` its number, 0 when the
    log does not show it."""

    def __init__(self, listing: Iterable[str], program: Sequence[Statement], behind: str) -> None:
        self.first = 0
        self._places: dict[int, Place] = {}
        own, called, calls = list(program), list[Statement](), 0
        for shown in listing:
            found = _LISTED_RE.match(shown)
            if found is None:
                continue
            number, sign, rest = found.groups()
            text = f"//{rest}"[:JCL_LAST_COLUMN].rstrip()
            if not self.first:
                self.first = int(number or 0) if text == behind else 0
                continue
            if sign == "++" and re.match(r"//\S+ +PROC\b", text):
                called = [one for one in program if one.procedure == text[2:].split()[0]]
            one = _taken({"//": own, "++": called, "+/": called}.get(sign, []), text)
            if one and one.operation == "EXEC" and sign == "//":
                calls = one.line
            if number and (one or sign != "//"):
                self._places[int(number)] = Place(one.line, text) if one else Place(calls, text, called=True)

    def place(self, number: int) -> Place | None:
        return self._places.get(number)


def _taken(waiting: list[Statement], text: str) -> Statement | None:
    """The next statement with this text. Each is listed once, in its order but for DD statements that override others."""
    found = next((at for at, one in enumerate(waiting) if one.text == text), None)
    return None if found is None else waiting.pop(found)
