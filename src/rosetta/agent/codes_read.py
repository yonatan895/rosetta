# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Which codes that only a live read showed are looked up in the manuals (docs/agent.md#codes-read).

The manuals were searched before anything was read, so a code that a read shows had no part in that search. What stands beside a failure is
looked up by code, by a fixed rule, so that no planner has to ask for it. In this order, at most CODES_MAX and none twice: of a job's output the abend codes, then the system's messages, then those in the files of its programs; at last the abend codes in lists of jobs and in
rows of SMF 30. A message counts where it begins a line, in the system's files only among the lines of a step that did not end with 0000.
Those that refused a step or call for an action come before the others and those on the whole job after them; those that tell the course of
every job are left out. A job that a read shows to have ended well has no failure, so its messages are not taken, also not those in the files of
its programs; the code in a dump is, because that is an abnormal end that a program lived through. In the text of a program, in a data set or in a repository a code stands for any reason, so nothing is taken from there."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from typing import Final

from rosetta.agent.live_state import ZosJobLines, ZosJobLog, ZosJobStatus
from rosetta.agent.splunk_tool import SplunkObservation
from rosetta.agent.tools import Observation
from rosetta.agent.user_message import PastedIdentifier
from rosetta.regexes import MSG_RE
from rosetta.zos_joblog import BEFORE, read_ends
from rosetta.zos_names import BATCH_JOB_ID, batch_job_number, split_system

CODES_MAX: Final = 4

# A system code, or a user code of Language Environment. Any other user code is the program's own, and a manual that has the same number
# speaks of another product.
_CODE: Final = r"(?:S([0-9A-F]{3})|(U40[0-9]{2}))(?![0-9A-Z])"
# What the bridge says before a job's log (mcp/step_ends.py).
_SAID_ABEND = re.compile(rf": (?:cancelled, )?abend {_CODE}")
_SAID_REFUSED = re.compile(r": refused before it began \(([^()]+)\)")
_SAID_JOB = re.compile(r"^The job: [^()]+\(([A-Z0-9]+)\)\.$", re.MULTILINE)
_JOB_NAME = re.compile(r"\bjob (\S+) ended")
# A dump tells the code of an abend also where the program went on after it or ended with a code of its own.
_DUMP = re.compile(r"\bSYSTEM COMPLETION CODE\s?=\s?S?([0-9A-F]{3})\b()", re.IGNORECASE)
_LISTED = re.compile(rf"\bABEND[= ]?{_CODE}")
_ROW = re.compile(rf'"abend_code":\s?"{_CODE}')
_LINE_NUMBER = re.compile(r"^[0-9]+[:-] ")
# How the bridge says that a job is over and that a step, or the job, ended with 0000; and each of its words for anything else. A step that was
# not executed, without a condition as the reason, can have been refused by a message that does not name it.
_OVER_WITH_ZERO = re.compile(r": return code 0000$.*, up to the end of the job\.$|^The job: ENDED - RC=0000 \(.*, up to the end of the job\.$", re.MULTILINE | re.DOTALL)
_NOT_WELL = re.compile(r": (?:return code (?!0000$)|(?:cancelled, )?abend|refused before|ended, no|began, no|not executed$)|\(not certain\)|^The job: (?!ENDED - RC=0000 )|"
                       r"[0-9] (?:with (?:an abend|another return code)|not executed)", re.MULTILINE)
_JOB = re.compile(BATCH_JOB_ID)
_LISTED_WELL = re.compile(rf"^\S+ ({BATCH_JOB_ID}) \S+ RC=0+$", re.MULTILINE)
# Before a message stands what `zos_joblog.BEFORE` says, the number of the statement for one on JCL, or the sign of a program's own.
_START = re.compile(rf"{BEFORE}(?:[0-9]+\s+(?=IEFC))?[+@*$ ]*")
_FOR_ACTION: Final = "ACDES"  # the last letter of a message that calls for an action, or tells an error
_NOT_RUN: Final = re.compile(r"\bIEF20[1-6]I\b")
# Messages in the output of jobs that ended well: their course, their logon, data sets given and released, tapes, the head and foot of a dump,
# the end of a utility. The code that they tell of a step is looked up itself.
_COURSE: Final = re.compile(
    r"IEF(?:03[23]|097|12[56]|142|165|170|196|23[3467]|272|28[0-9]|37[3-6]|40[34]|450|472|677|695|882)[A-Z]|IEFA1(?:07|11)I|IEFC(?:001|006|653)I|"
    r"IGD(?:01[0-9]{3}|10[0-9])I|IEC(?:205I|501[AE]|502E|705I)|HASP[A-Z0-9]*|IAT(?!440[45]|48)[0-9]{4}|IRR010I|ICH7000[0-9]I|TSS700[01]I|"
    r"IEA995I|IEE301I|CEE(?:384[56]I|0198S)|IDC(?:000[125]|05[0-9]{2})I|(?:ICE|WER)[0-9]{3}I|IEW(?:2008|2278)I|DSNT4(?:08|1[5-8])I")


def codes_read(observations: Sequence[Observation], held: Callable[[PastedIdentifier], bool]) -> list[PastedIdentifier]:
    """The codes to look up for what was read, the most telling first, without those whose entry the turn holds."""
    output = [one for one in observations if isinstance(one, ZosJobLog | ZosJobLines)]
    found = [code for one in output for code in (*_abends(_SAID_ABEND, one.stated), *_abends(_DUMP, one.body))]
    well = _ended_well(observations)
    output = [one for one in output if _job_of(one.target) not in well]
    of_the_job = [number for one in output if isinstance(one, ZosJobLog) for number in _SAID_JOB.findall(one.stated)]
    numbers = [number for one in output if isinstance(one, ZosJobLog) for number in _of_the_system(one)]
    numbers += [number for one in output if isinstance(one, ZosJobLines)
                for number in _by_weight(_heads(_LINE_NUMBER.sub("", line, count=1) for line in one.body.split("\n")))]
    found += [PastedIdentifier("message_id", number) for number in (*(one for one in numbers if one not in of_the_job), *of_the_job)]
    for one in observations:
        if type(one) is ZosJobStatus or isinstance(one, SplunkObservation):
            found += _abends(_LISTED if one.source == "zos" else _ROW, one.body)
    return [one for one in dict.fromkeys(found) if not held(one)][:CODES_MAX]


def _job_of(target: str) -> tuple[str, int | None]:
    """The system and the number of the job that a read of its output names."""
    system, name = split_system(target)
    job = _JOB.match(name)
    return system, batch_job_number(job[0]) if job else None


def _ended_well(observations: Sequence[Observation]) -> set[tuple[str, int | None]]:
    """The jobs that a log or a list of jobs shows to be over without a failure. One log that tells a failure outweighs the rest."""
    logs = [one for one in observations if isinstance(one, ZosJobLog)]
    well = {_job_of(one.target) for one in logs if _OVER_WITH_ZERO.search(one.stated)}
    well |= {(split_system(one.target)[0], batch_job_number(job)) for one in observations if type(one) is ZosJobStatus
             for job in _LISTED_WELL.findall(one.body)}
    return {job for job in well if job[1] is not None} - {_job_of(one.target) for one in logs if _NOT_WELL.search(one.stated)}


def _abends(form: re.Pattern[str], text: str) -> list[PastedIdentifier]:
    return [PastedIdentifier("system_code", system or user) for system, user in form.findall(text) if system != "000"]


def _heads(lines: Iterable[str]) -> list[str]:
    """The numbers of the messages that begin a line."""
    return [found[1] for line in lines if (start := _START.match(line)) and (found := MSG_RE.match(line, start.end()))]


def _by_weight(numbers: Iterable[str]) -> list[str]:
    """Without those that tell the course of every job, and those that call for an action first."""
    return sorted((one for one in numbers if not _COURSE.fullmatch(one)), key=lambda one: one[-1] not in _FOR_ACTION)


def _of_the_system(log: ZosJobLog) -> list[str]:
    """The messages of a job's log about its failure. A log that shows no step's failure is looked through as a whole: the job may not
    have begun, or the part that shows it may not have been read."""
    refused = [number for ids in _SAID_REFUSED.findall(log.stated) for number in ids.split(", ")]
    name = _JOB_NAME.search(log.stated)
    failed = [line for step in read_ends(log.body.split("\n"), name[1]).steps if step.abend or step.code or (
        step.code is None and not _NOT_RUN.search("\n".join(step.said))) for line in step.said] if name else []
    return [*refused, *_by_weight(_heads(failed or log.body.split("\n")))]
