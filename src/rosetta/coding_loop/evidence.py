"""What one run left, as it is stored once and never changed (ADR-0028)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rosetta.coding_loop.agreement import AgreedTest
    from rosetta.zos_jobs.joblog import Step

OUTPUT_LINES_MAX = 2000
# One more line than an agreed output can have tells that there are more.
OUTPUT_LINES_KEPT = OUTPUT_LINES_MAX + 1
SAID_LINES_KEPT = 40
ANOTHER_CODE = -1  # a return code that is none of `RETURN_CODES`
_STORED = ("ran", "return_code", "output", "said", "code", "unknown", "system")


class Ran(StrEnum):
    ENDED = "ended"
    ABNORMAL = "abnormal"
    CHANGED = "changed"  # it ended, and the program or the test input on the system is not what was written there
    # The system refused the program, or, where it has a return code, a part of it: `said` holds what it said. With `unknown` too nobody can
    # tell, and `said` holds the name of the data set that would.
    REFUSED = "refused"
    NOT_SENT = "not_sent"  # the server took nothing of the job
    ELSEWHERE = "elsewhere"  # another system than the agreed one had the job, which therefore did not start the program
    NOT_STARTED = "not_started"  # the job ended, and there is no sign that the program started
    NOT_KNOWN = "not_known"


class Unknown(StrEnum):
    """Why nothing is known of a run."""

    NO_END = "no_end"  # a look for it, the last one after the time was over, found no end of the job
    NOT_REACHED = "not_reached"  # the time was over, and there was no working connection to look for it
    RECORDS = "records"  # what the job's own steps should have left is missing or says something else
    NO_OUTPUT = "no_output"  # the job ended, and JES does not show its output, or not all of it, or shows that of another job
    NO_CODES = "no_codes"  # the job's log shows no return code of any step
    TOO_LONG = "too_long"  # the job's log, or an output, is longer than what is read of a file
    NO_NUMBER = "no_number"  # the results are on the spool, and the submit was not confirmed
    LOGON = "logon"  # the system takes no logon any more
    STOPPED = "stopped"  # a look after the user's stop found no end of the job


@dataclass(frozen=True, slots=True)
class Evidence:
    ran: Ran
    return_code: int | None = None
    output: tuple[str, ...] = ()
    said: tuple[str, ...] = ()
    code: str | None = None  # of an abnormal end, where the job's log tells it
    unknown: Unknown | None = None
    system: str | None = None  # the other system's own name, where it was `ELSEWHERE`
    file: str | None = None  # of a run with several files, the one that was `REFUSED`
    steps: tuple[Step, ...] = field(default=(), compare=False)  # how those of the program ended, where the job's log is read

    @property
    def text(self) -> str:
        """What the loop stores. Its runs have one file, and what their steps told stands in `said`."""
        return json.dumps({name: getattr(self, name) for name in _STORED}, ensure_ascii=False)

    @classmethod
    def from_text(cls, text: str) -> Evidence:
        data = json.loads(text)
        return cls(**{**data, "ran": Ran(data["ran"]), "output": tuple(data["output"]), "said": tuple(data["said"]),
                      "unknown": Unknown(data["unknown"]) if data["unknown"] else None})


@dataclass(frozen=True, slots=True)
class Fault:
    """Why a run does not pass. `reached` orders the faults of one test: -1 for a program that the system refused, whole or in part, 0 for an
    abnormal end, 1 for another return code, 2 for another output. `text` is what may be told; `outcome` is the whole of it, which only the
    loop compares and nobody reads."""

    text: str
    reached: int
    outcome: str = field(repr=False)


# Why nobody can tell whether the system refused a part of a program that ended, and what the program can do about it.
_UNREAD = {
    Unknown.NO_OUTPUT: ("is missing", "The program must delete no data set of the run."),
    Unknown.TOO_LONG: ("is longer than the 2 MB that are read of it", "The program must write less, or be shorter."),
}


def unread(evidence: Evidence) -> str:
    assert evidence.unknown is not None
    return f"the data set {evidence.said[0]}, in which the system says what it refuses, {_UNREAD[evidence.unknown][0]}"


def compare(test: AgreedTest, evidence: Evidence, *, wrote: str = "It wrote", quiet: bool = False) -> Fault | None:
    """The first difference between a run that ended and what was agreed, or None. The text of a test that is held back says only
    that it failed and whether the program ended abnormally. `wrote` begins what the program wrote besides its output (`Language.wrote`).
    `quiet`: nothing that it wrote is in the text."""
    found = _fault(test, evidence, wrote, False)
    if found is None:
        return None
    outcome, reached = found
    if test.shown:
        told = _fault(test, evidence, wrote, quiet)
        assert told is not None
        return Fault(told[0], reached, outcome)
    how = "ended abnormally" if evidence.ran is Ran.ABNORMAL else "did not give the agreed result"
    return Fault(f"All shown tests pass. In a test that is held back the program {how}. Read the request again: which input does "
                 "the program not handle?", reached, outcome)


def _fault(test: AgreedTest, evidence: Evidence, wrote: str, quiet: bool) -> tuple[str, int] | None:
    said = "".join(f"\n  {line}" for line in evidence.said)
    refused = evidence.ran is Ran.REFUSED and evidence.return_code is None
    said = f"\n{'The system said' if refused else wrote}:{said}" if said else ""
    if quiet:
        said = "\nWhat the program wrote is not shown, because input of a test that is held back may still be on the system."
    if refused:
        return f"Test {test.name}: the system refused the program, so it did not run to its end.{said}", -1
    if evidence.ran is Ran.REFUSED and evidence.unknown:
        return (f"Test {test.name}: {unread(evidence)}. So nobody can tell whether the system refused a part of the program, and the test "
                f"does not pass, whatever the result. {_UNREAD[evidence.unknown][1]}"), -1
    if evidence.ran is Ran.REFUSED:  # its messages come to a file into which the program writes too
        return (f"Test {test.name}: the system refused a part of the program, or the program wrote a line that begins like the system's message on "
                f"that. The two look alike, so the test does not pass, whatever the result.{said}\nIf the line is the program's own, put a word in "
                "front of it."), -1
    if evidence.ran is Ran.CHANGED:
        return (f"Test {test.name}: after the run the program or its input was not what it was before, or a data set of the run was "
                f"missing. The program must change none of them but OUT.{said}"), 0
    if evidence.ran is Ran.ABNORMAL:
        code = f", code {evidence.code}" if evidence.code else ""
        return (f"Test {test.name}: the program ended abnormally{code}.{said}", 0)
    if evidence.return_code != test.return_code:
        got = "is none of 0, 4, 8, 12, 16 and 20" if evidence.return_code == ANOTHER_CODE else f"is {evidence.return_code}"
        return (f"Test {test.name}: the return code {got}, and {test.return_code} was agreed.{said}", 1)
    got_lines = [test.compared(line, at) for at, line in enumerate(evidence.output, 1)]
    agreed = [test.compared(line, at) for at, line in enumerate(test.output, 1)]
    if got_lines == agreed:
        return None
    at = next((at for at, (one, other) in enumerate(zip(got_lines, agreed, strict=False)) if one != other),
              min(len(got_lines), len(agreed)))

    def shown(lines: list[str]) -> str:
        return f'"{lines[at]}"' if at < len(lines) else "missing"

    if quiet:
        return (f"Test {test.name}: line {at + 1} of OUT is not the agreed one, and {shown(agreed)} was agreed.{said}", 2)
    return (f"Test {test.name}: line {at + 1} of OUT is {shown(got_lines)}, and {shown(agreed)} was agreed.{said}", 2)
