"""The one prompt of a round (ADR-0028; every text proposed 2026-12-24).

It holds the request, the shown tests, the last program and the last finding, and no conversation. Of a test that is held back it
holds that there is one, and nothing else: `for_round` never touches one.
"""

from __future__ import annotations

from dataclasses import dataclass

from rosetta.coding_loop.agreement import OUTPUT_CHARS, AgreedTest
from rosetta.coding_loop.store import Task
from rosetta.zos_jobs.connection import RECORD_CHARS

NO_ANSWER = "no answer came"  # the fault of a model call that gave none; the next prompt does not mention it

SYSTEM = f"""\
You write one REXX program for z/OS. Answer with the whole program in one fenced code block. You do not run it: it is run on a
test system, and its results are compared with agreed results. What was found comes back to you, and you correct the program.

How the program is run:
- In a batch job, once for each test, with the test's argument.
- DD IN holds the test's input, in records of {RECORD_CHARS} characters. Write the result to DD OUT, in records of up to {OUTPUT_CHARS} characters.
  Read and write with EXECIO. The number on EXIT is the return code.
- Without TSO/E. A program that needs TSO/E commands or functions says ADDRESS TSO, and is then run in batch TSO/E.
- What it writes with SAY is not compared. You see its first lines when a shown test fails.
- It ends after 30 seconds of processor time. No one answers a question that it asks.
- DD PATH holds one line: the beginning of a data set name. The program may make data sets of its own under it. They are deleted
  after the run. Do not change the ones that are there already. The user of the job may be allowed to write nowhere else.
- A line has at most {RECORD_CHARS} characters, without tabs."""


@dataclass(frozen=True, slots=True)
class Prompt:
    system: str
    user: str


def for_round(task: Task) -> Prompt:
    parts = [f"The request:\n{task.agreement.request}"]
    shown = [test for test in task.agreement.tests if test.shown]
    parts += [_test(test) for test in shown]
    held = len(task.agreement.tests) - len(shown)
    parts.append(f"{held} more {'test is' if held == 1 else 'tests are'} held back. Of a failure there you learn "
                 "only that it happened, and whether the program ended abnormally.")
    if task.versions:
        last = task.versions[-1]
        parts.append(f"Your last program, version {last.n}:\n```rexx\n{last.program}\n```")
        parts.append(f"What was found:\n{last.finding}")
    if task.fault and task.fault != NO_ANSWER:
        parts.append(task.fault)
    parts.append("Correct the program." if task.versions else "Write the program.")
    return Prompt(SYSTEM, "\n\n".join(parts))


def _test(test: AgreedTest) -> str:
    lines = [f"Test {test.name}:"]
    if test.argument:
        lines.append(f"argument: {test.argument}")
    lines += _block("input", test.input) + _block("agreed output", test.output)
    lines.append(f"agreed return code: {test.return_code}")
    for part in test.not_compared:
        where = "every line" if part.line is None else f"line {part.line}"
        lines.append(f"not compared: columns {part.first} to {part.last} of {where} of the output")
    return "\n".join(lines)


def _block(what: str, content: tuple[str, ...]) -> list[str]:
    if not content:
        return [f"{what}: no line"]
    count = f"{len(content)} line{'' if len(content) == 1 else 's'}"
    return [f"{what}, {count}, each behind a |:", *(f"|{line}" for line in content)]
