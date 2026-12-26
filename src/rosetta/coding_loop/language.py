"""What a language is to the coding loop (ADR-0028).

One loop works on the programs of every language. What differs between them stands in a record for each and nowhere else: the loop, the
store, the comparison, the orders and the texts ask the record and name no language. A record is a module's in `languages/`, or `described.py`
makes it from a file, ours or a site's.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from rosetta.coding_loop.agreement import OUTPUT_CHARS
from rosetta.zos_jobs.connection import RECORD_CHARS
from rosetta.zos_jobs.joblog import Step

# What a model is told of a program that the step GO starts (`templates/go.jcl`), as far as it holds in every language.
ONCE = "- In a batch job, once for each test, with the test's argument."
IN_OUT = (f"- DD IN holds the test's input, in records of {RECORD_CHARS} characters. Write the result to DD OUT, in records of up to "
          f"{OUTPUT_CHARS} characters.")
TIME = "- It ends after 30 seconds of processor time. No one answers a question that it asks."
PATH = """\
- DD PATH holds one line: the beginning of a data set name. The program may make data sets of its own under it. They are deleted
  after the run. Do not change the ones that are there already. The user of the job may be allowed to write nowhere else."""


class Left(Protocol):
    """What a job left that can say why the system refused its program, or how the program ended."""

    @property
    def path(self) -> str:
        """The beginning of the names of the run's data sets."""

    @property
    def job(self) -> str:
        """The name of the run's job."""

    @property
    def name(self) -> str:
        """The program's own name, by which it is started."""

    @property
    def source(self) -> str:
        """The name of the data set that holds its lines."""

    @property
    def program(self) -> Sequence[str]: ...

    def data_set(self, kind: str) -> Sequence[str]:
        """The first lines of the data set with this last part of its name in the language's steps, as many as an output can have; none when
        it is not there."""

    def whole(self, kind: str) -> Sequence[str]:
        """Every line, with all its columns, of one in which the system says what it refuses. No test passes when `refused_part` asks for one
        that is not there or that nobody can read to its end."""

    def log(self, ddname: str) -> Sequence[str]:
        """The lines of a file of the job's own log, a program's among them (`joblog.py`); none where the way to the system shows no log."""

    @property
    def steps(self) -> Sequence[Step]:
        """How each step of the program ended, those of procedures too, as the job's log tells it; none where there is no log."""


@dataclass(frozen=True, slots=True)
class Language:
    name: str  # in an order, the agreement, its code, the store and the settings
    title: str  # in a sentence
    tag: str  # of its fenced block
    # The steps, as `frame.py` takes them, and those among them that make a program ready to run, each with the highest return code that is
    # still good.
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
    wrote: str  # begins what a program wrote besides OUT, after the lines of `ended`
    copies: tuple[str, ...]  # a program that writes its input as it is, for the self-test
    # The lines of an answer with their form put right, as far as that is certain. This is the program from then on: it is stored, run and
    # shown. What stays wrong is for `fault` to say.
    repair: Callable[[Sequence[str]], Sequence[str]] = lambda lines: lines
    # Asked when a program ended, with its return code, or None after an abnormal end: what the job left that says where and why. It stands in
    # the finding, and two findings that differ in it are not the same. The code itself is told without it, as far as the log has it.
    ended: Callable[[Left, int | None], Sequence[str]] = lambda left, code: ()
    # Asked when a program ended with a return code: what the system said against a part of it, in any step. With any of it no test passes,
    # whatever the code and the output are, because the system may have gone on without that part. Nothing in a language where it never does.
    refused_part: Callable[[Left], Sequence[str]] = lambda left: ()
    errs: tuple[str, ...] = ()  # with `refused_part`: a program of which the system does not take a part, for the self-test
    use: str = ""  # what a user is told behind the program: how it runs outside of this service, where that is not plain
    use_beside: str = ""  # goes behind `use` where a run can have several files
    alone: tuple[str, ...] = ()  # the parts of `how` that hold only for a program without other files
    beside: str = ""  # what the model is told besides, where a run can have several files: how a program starts the others
    listing: str = ""  # the last part of the name of a data set of a step in `makes`. Its users may read afterwards what stands there
    region: str = "64M"  # of the step GO
    # Asked when a program did not start and nothing was said against it: what the system lacks for every program of this language, in a
    # sentence for a person, without its full stop. It ends the task and counts against no version. Empty when the job found no such thing.
    lacks: Callable[[Left], str] = lambda left: ""
    # The checksum of a description that is the site's own. Nothing is agreed to, written or run in it before its self-test has passed with that.
    own: str = ""

    @property
    def about(self) -> str:
        """`how` for a program that can be one of several files."""
        text = f"{self.how}\n"
        for part in self.alone:
            text = text.replace(part, "")
        return text.rstrip("\n")
