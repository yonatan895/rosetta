"""What is known of a version from the stored evidence of its runs, and from nothing else (ADR-0028).

The loop judges with it and the sentence at the end is made from it, so what a person reads cannot depend on where the loop was
when a stop, a limit or a restart came.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from rosetta.coding_loop.agreement import Agreement
from rosetta.coding_loop.evidence import Ran, compare
from rosetta.coding_loop.languages import language

if TYPE_CHECKING:
    from rosetta.coding_loop.store import Run, Task, Version

# These tell nothing of the program.
_NOTHING = (Ran.NOT_SENT, Ran.ELSEWHERE, Ran.NOT_STARTED, Ran.NOT_KNOWN)


@dataclass(frozen=True, slots=True)
class Standing:
    """`finding`: empty when every test passed, None while neither that nor a fault is known. `score` counts the tests passed first,
    then how far the next one came. `outcome` is the fault as it was, with what is left out of the finding: it is only compared."""

    passed: int
    score: int
    finding: str | None = None
    place: int | None = None  # the test that has no result yet
    run: Run | None = None  # the run of that test, where there is one
    outcome: str = field(default="", repr=False)


def standing(agreement: Agreement, version: Version, runs: Sequence[Run]) -> Standing:
    own = {run.test: run for run in runs if run.version == version.n}
    passed = 0
    for place, test in agreement.in_order():
        run = own.get(place)
        if run is None or run.evidence is None or run.evidence.ran in _NOTHING:
            if version.finding:  # its text was at fault, so this run is never sent
                return Standing(passed, 3 * passed, version.finding, outcome=version.finding)
            return Standing(passed, 1 + 3 * passed, place=place, run=run)
        if (wrong := compare(test, run.evidence, wrote=language(agreement.language).wrote, quiet=run.quiet)) is not None:
            return Standing(passed, 1 + 3 * passed + wrong.reached, wrong.text, outcome=wrong.outcome)
        passed += 1
    return Standing(passed, 1 + 3 * passed, "")


def furthest(task: Task) -> tuple[Version, Standing] | None:
    """The version with the best score, of two equal ones the later. None when nothing is known of any."""
    known = [(version, found) for version in task.versions
             if (found := standing(task.agreement, version, task.runs)).finding is not None or found.passed]
    return max(known, key=lambda one: (one[1].score, one[0].n), default=None)
