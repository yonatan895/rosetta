"""The job around a program (ADR-0028).

For each way to prove the end of a run there is one frame of steps, the same for every language. It finds out which system it is on, makes
the data sets for the output, and writes down that the program begins and what it left. It has a place for the steps of a language that make
a program ready (`@MAKE@`) and one for those that run it (`@RUN@`). A step of the frame behind the first place runs only when that
went well, so what is wrong with a step of the frame is corrected once. That stands in its COND (`@FAILED@`). A COND holds eight tests, and those of
the frame need six. So of more than two steps no COND asks, and one IF statement does for all (`@MADE@`).

A language's own file has both, with the line `@BEGUN@` between them. A program that is one step names `@GO@` and goes on with its own DD
statements. The line `//*PROGRAM` stands for the lines of a program that is steps itself.

The program's step, or one before it, needs the run's `SRC` or `IN`. So a job that still waits when both are deleted does not come to the program.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from rosetta.coding_loop.language import Language
from rosetta.zos_jobs.templates import JobTemplate, TemplateError

OWN_STEPS = "//*PROGRAM"
_IN_COND_MAX = 2
_DIR = Path(__file__).with_name("templates")
_GO = (_DIR / "go.jcl").read_text(encoding="utf-8")
_STEP_RE = re.compile(r"^//(\S+) +EXEC\b", re.MULTILINE)


def steps_of(jcl: str) -> tuple[str, ...]:
    """The names of the steps, in their order."""
    return tuple(_STEP_RE.findall(jcl))


def went_well(makes: Mapping[str, int]) -> dict[str, tuple[str, ...]]:
    """What goes into a frame to ask whether each step that makes a program ready ended with its highest good code or less."""
    if len(makes) <= _IN_COND_MAX:
        return {"FAILED": tuple(f"({most},LT,{step})" for step, most in makes.items()), "MADE": (), "ENDIF": ()}
    tests = " &\n    ".join(f"{step}.RC <= {most}" for step, most in makes.items())
    return {"FAILED": (), "MADE": tuple(f"IF ({tests}) THEN".split("\n")), "ENDIF": ("ENDIF",)}


class Frame:
    def __init__(self, name: str, text: str, needed: tuple[str, ...] = ()) -> None:
        self.name, self._text, self._needed = name, text, needed
        self.steps = frozenset(steps_of(text))

    @classmethod
    def read(cls, name: str, needed: tuple[str, ...]) -> Frame:
        return cls(name, (_DIR / name).read_text(encoding="utf-8"), needed)

    def around(self, language: Language) -> JobTemplate:
        """The whole job for a language."""
        make, begun, run = language.steps.partition("@BEGUN@\n")
        if not begun or steps_of(make) != tuple(language.makes) or self.steps.intersection(steps_of(language.steps)):
            raise TemplateError(f"the steps of {language.name} are not those of its record, or have a name of {self.name}")
        text = self._text.replace("@MAKE@\n", make).replace("@RUN@\n", run).replace("@GO@\n", _GO.replace("@REGION@", language.region))
        return JobTemplate(f"{self.name} with {language.name}", text, self._needed)
