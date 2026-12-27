# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""How the steps of a job ended, from the messages in its log, for the jobs of ADR-0027 and for the reads of any job's log
(mcp/step_ends.py). The forms are those of MVS System Messages, volume 8; a line of another form says nothing here.

A program can write into the log too. In the job log its text has a sign before it (+ or @), or the number of the message that it continues. In
the file of the system's messages it can look like the system's own. There the word on the end of a step is the last one before the system
says that the step is over.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace

# Before a message of the system stands at most a print control character and, in the job log, the time. JES2 writes the number of the job
# behind it, and JES3 tenths of a second (JES3 Messages, "JES3 Messages (IAT) format").
BEFORE = r"[ 01-]?\s*(?:[0-9]{2}[.:]?[0-9]{2}[.:]?[0-9]{2}[.:]?[0-9]{0,2}\s+(?:[A-Z]{1,3}\s*[0-9]+\s+)?)?"
_STEP = r"(?P<job>\S+)(?P<names>(?:\s+[^\s-]\S*){0,2})\s+(?:-\s+)?"  # that of a procedure's step first; a step without a name has none
_CODE_RE = re.compile(rf"{BEFORE}IEF142I\s+{_STEP}STEP WAS EXECUTED - COND CODE\s+(?P<code>[0-9]{{1,4}})")
_NOT_RUN_RE = re.compile(rf"{BEFORE}IEF272I\s+{_STEP}STEP WAS NOT EXECUTED")
_ABEND_RE = re.compile(rf"{BEFORE}IEF450I\s+{_STEP}ABEND=?\s*(?:S(?P<system>[0-9A-F]{{3}}))?[\s,]*(?:U(?P<user>[0-9]{{4}}))?")
_COMPLETION_RE = re.compile(
    rf"{BEFORE}IEF472I\s+{_STEP}COMPLETION CODE - SYSTEM=S?(?P<system>[0-9A-F]{{3}})\s+USER=U?(?P<user>[0-9]{{4}})")
_OVER_RE = re.compile(rf"{BEFORE}IEF373I\s+STEP\s*/")
_JCL_ERROR_RE = re.compile(rf"{BEFORE}IEF(?:C452I|452I|453I)\s.*\bJCL ERROR\b")
# How the system's list of jobs says that a job ended abnormally. FTP and z/OSMF set the code off in their own ways.
_LISTED_ABEND_RE = re.compile(r"ABEND[= ]?(?:S?(?P<system>[0-9A-F]{3})|U?(?P<user>[0-9]{4}))")
# The system codes of an operator's cancel, with a dump and without (JCL Reference, "COND parameter").
CANCELLED = frozenset({"S122", "S222"})


@dataclass(frozen=True, slots=True)
class Step:
    """One step: its return code, or how it ended abnormally (S and a system code, U and a user code). Neither: it was
    not run. `listed`: the system's list of jobs said it, and not the job's log. `within`: the step of a procedure, where `name` is
    the step that calls it. A step without a name has "" there. `said`: the lines of the log from the end of the step before to that of
    this one."""

    name: str
    code: int | None = None
    abend: str | None = None
    listed: bool = False
    within: str | None = None
    said: Sequence[str] = field(default=(), compare=False, repr=False)

    @property
    def label(self) -> str:
        """Its name as JCL refers to it: that of the calling step first."""
        return ".".join(filter(None, (self.name, self.within))) or "a step without a name"


@dataclass(frozen=True, slots=True)
class JobLog:
    steps: tuple[Step, ...]
    jcl_error: bool
    cancelled: bool = False  # as the list of jobs says it; a log shows it by the code of a step
    abend: str | None = None  # the code of the job in that list, which names no step

    def ended_with(self, name: str, code: int) -> bool:
        return any(step.name == name and step.code == code for step in self.steps)

    def completed_by(self, log: JobLog) -> JobLog:
        """This, and of `log` what this leaves open."""
        named = {step.name for step in self.steps}
        return JobLog((*self.steps, *(step for step in log.steps if step.name not in named)), self.jcl_error or log.jcl_error, self.cancelled, self.abend)


def listed_abend(completion: str) -> str | None:
    """The code of an abnormal end in what the list of jobs says of a job or a step."""
    found = _LISTED_ABEND_RE.fullmatch(completion)
    return None if found is None else f"S{found['system']}" if found["system"] else f"U{found['user']}"


def read_log(lines: Iterable[str], job_name: str) -> JobLog:
    """How each step ended, by its name. Of several ends the last one counts: a job that was started again has those of each run. The steps
    of a procedure are each their own, under the name of the step that calls it."""
    log = read_ends(lines, job_name)
    return JobLog(tuple({(step.within, step.name): step for step in log.steps}.values()), log.jcl_error)


def end_in(line: str, job_name: str) -> tuple[Step, bool] | None:
    """The end of a step that a line of the log tells, and whether it is the message of an abnormal end in the job log."""
    for form in (_CODE_RE, _NOT_RUN_RE, _ABEND_RE, _COMPLETION_RE):
        found = form.match(line)
        if found is None or found["job"] != job_name:
            continue
        *within, name = found["names"].split() or [""]
        step = Step(name, within=within[0] if within else None)
        if form is _CODE_RE:
            step = replace(step, code=int(found["code"]))
        elif form is not _NOT_RUN_RE and (found["system"] or found["user"]):
            system = found["system"] if found["system"] not in (None, "000") else None
            step = replace(step, abend=f"S{system}" if system else f"U{found['user']}")
        return step, form is _ABEND_RE
    return None


def read_ends(lines: Iterable[str], job_name: str) -> JobLog:
    """Every end of a step, in their order. Two steps of a job can have one name."""
    ends: list[Step] = []
    told: list[Step] = []  # what is told of a step's end before the system says that the step is over
    abends: list[Step] = []  # those of the job log, which the file of the system's messages has too
    said, ended = list[str](), 0  # the lines since the step before was over, and how many of them stand before the last end
    jcl_error = False
    for line in lines:
        said.append(line)
        jcl_error = jcl_error or _JCL_ERROR_RE.match(line) is not None
        if _OVER_RE.match(line):
            ends += [replace(step, said=said) for step in told[-1:]]
            told, said, ended = [], [], 0
        if told_here := end_in(line, job_name):
            step, ended = replace(told_here[0], said=said[ended:]), len(said)
            (abends if told_here[1] else told).append(step)
    ends += told  # of a log that does not say when a step is over
    return JobLog((*(step for step in abends if step not in ends), *ends), jcl_error)
