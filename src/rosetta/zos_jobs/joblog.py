"""How the steps of a job ended, from the messages in its log (ADR-0027). The forms are those of MVS System Messages,
volume 8; a line of another form says nothing here, nor does one with the sign that MVS puts before the text of a program without
authorization (+ or @)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace

_STEP = r"(?P<job>\S+)\s+(?:(?P<within>\S+)\s+)?(?P<step>[^\s-]\S*)\s+(?:-\s+)?"
_CODE_RE = re.compile(rf"(?<![\w+@])IEF142I\s+{_STEP}STEP WAS EXECUTED - COND CODE\s+(?P<code>[0-9]{{1,4}})")
_NOT_RUN_RE = re.compile(rf"(?<![\w+@])IEF272I\s+{_STEP}STEP WAS NOT EXECUTED")
_ABEND_RE = re.compile(rf"(?<![\w+@])IEF450I\s+{_STEP}ABEND=?\s*(?:S(?P<system>[0-9A-F]{{3}}))?[\s,]*(?:U(?P<user>[0-9]{{4}}))?")
_COMPLETION_RE = re.compile(
    rf"(?<![\w+@])IEF472I\s+{_STEP}COMPLETION CODE - SYSTEM=S?(?P<system>[0-9A-F]{{3}})\s+USER=U?(?P<user>[0-9]{{4}})")
_JCL_ERROR_RE = re.compile(r"(?<![\w+@])IEF(?:C452I|452I|453I)\s.*\bJCL ERROR\b")
# The system codes of an operator's cancel, with a dump and without (JCL Reference, "COND parameter").
CANCELLED = frozenset({"S122", "S222"})


@dataclass(frozen=True, slots=True)
class Step:
    """One step: its return code, or how it ended abnormally (S and a system code, U and a user code). Neither: it was
    not run. `listed`: the system's list of jobs said it, and not the job's log. `within`: the step of a procedure, where `name` is
    the step that calls it."""

    name: str
    code: int | None = None
    abend: str | None = None
    listed: bool = False
    within: str | None = None


@dataclass(frozen=True, slots=True)
class JobLog:
    steps: tuple[Step, ...]
    jcl_error: bool
    cancelled: bool = False  # as the list of jobs says it; a log shows it by the code of a step

    def ended_with(self, name: str, code: int) -> bool:
        return any(step.name == name and step.code == code for step in self.steps)

    def completed_by(self, log: JobLog) -> JobLog:
        """This, and of `log` what this leaves open."""
        named = {step.name for step in self.steps}
        return JobLog((*self.steps, *(step for step in log.steps if step.name not in named)), self.jcl_error or log.jcl_error, self.cancelled)


def read_log(lines: Iterable[str], job_name: str) -> JobLog:
    """Of a step with several messages the last one counts: a job that was started again has them of each run. The steps of a procedure
    are each their own, under the name of the step that calls it."""
    steps: dict[tuple[str | None, str], Step] = {}
    jcl_error = False
    for line in lines:
        jcl_error = jcl_error or _JCL_ERROR_RE.search(line) is not None
        for form in (_CODE_RE, _NOT_RUN_RE, _ABEND_RE, _COMPLETION_RE):
            found = form.search(line)
            if found is None or found["job"] != job_name:
                continue
            step = Step(found["step"], within=found["within"])
            if form is _CODE_RE:
                step = replace(step, code=int(found["code"]))
            elif form is not _NOT_RUN_RE and (found["system"] or found["user"]):
                system = found["system"] if found["system"] not in (None, "000") else None
                step = replace(step, abend=f"S{system}" if system else f"U{found['user']}")
            steps[found["within"], step.name] = step
            break
    return JobLog(tuple(steps.values()), jcl_error)
