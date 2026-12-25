"""What a language is to the coding loop (ADR-0028).

One loop works on the programs of every language. What differs between them stands in a record for each and nowhere else: the loop, the
store, the comparison, the orders and the texts ask the record and name no language. The table of the languages is `LANGUAGES` of
`zos_jobs/form.py`; `languages/` has a module for each with its record, and beside it the steps of its programs (`frame.py`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from rosetta.coding_loop.agreement import OUTPUT_CHARS
from rosetta.zos_jobs.connection import RECORD_CHARS

# What a model is told of a program that the step GO starts (`templates/go.jcl`), as far as it holds in every language.
ONCE = "- In a batch job, once for each test, with the test's argument."
IN_OUT = (f"- DD IN holds the test's input, in records of {RECORD_CHARS} characters. Write the result to DD OUT, in records of up to "
          f"{OUTPUT_CHARS} characters.")
TIME = "- It ends after 30 seconds of processor time. No one answers a question that it asks."
PATH = """\
- DD PATH holds one line: the beginning of a data set name. The program may make data sets of its own under it. They are deleted
  after the run. Do not change the ones that are there already. The user of the job may be allowed to write nowhere else."""


class Left(Protocol):
    """What a job left that can say why the system refused its program."""

    @property
    def path(self) -> str:
        """The beginning of the names of the run's data sets."""

    @property
    def program(self) -> Sequence[str]: ...

    def data_set(self, kind: str) -> Sequence[str]:
        """The lines of the data set with this last part of its name; none when it is not there."""

    def log(self, ddname: str) -> Sequence[str]:
        """The lines of a file of the job's own log, which no program can write; none where the way to the system shows no log."""


@dataclass(frozen=True, slots=True)
class Language:
    name: str  # in an order, the agreement, its code, the store and the settings
    title: str  # in a sentence
    tag: str  # of its fenced block
    # The steps, as `frame.py` takes them, and those among them that make a program ready to run, two at most, each with the highest return
    # code that is still good.
    steps: str
    makes: Mapping[str, int]
    # How a program is started, judged from its lines. It is stored with each version, and only `call` reads it.
    start: Callable[[Sequence[str]], str]
    # The program that the step GO starts, and its PARM, from that and a test's argument.
    call: Callable[[str, str], tuple[str, str]]
    # What is certainly wrong with a program from its text alone, in words for the model, so that no job is spent on it.
    fault: Callable[[Sequence[str]], str | None]
    # Asked when a program did not run, or not to its end: what the system said against it, each message with the program's own line. Nothing
    # when that speaks against no part of the program: then the fault is ours or the site's.
    refused: Callable[[Left], Sequence[str]]
    how: str  # what the model that writes a program is told of how it runs
    wrote: str  # begins what a program wrote besides OUT
    copies: tuple[str, ...]  # a program that writes its input as it is, for the self-test
