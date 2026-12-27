"""The limits of a goal, each a named setting (ADR-0029). Proposed values, to be adjusted once real goals were measured."""

from __future__ import annotations

from dataclasses import dataclass

WINDOW = 262_144


@dataclass(frozen=True, slots=True)
class Limits:
    """Work is counted, not time: a task may wait for a job, for the model or for its user. The first four count for the whole goal."""

    calls: int = 300  # reads, runs and all other calls of tools, over the whole goal
    # Every check takes one for each agreed test (8 to 16 of them, seen so far), and as many are kept for the last check. A model made 25 to 35
    # tries before the first check, and once 94 with one check in between.
    jobs: int = 200
    hand_ins: int = 6  # of files that changed, between two words of its user
    tokens: int = 20_000_000  # sent and answered, over all model calls of the goal
    # Tokens: the model's window, or this much of a larger one; goals.window_tokens in the systems file sets another. The conversation, the files in a
    # new one and what the second writer hears of the site grow with it, one result does not.
    window: int = WINDOW
    run_minutes: float = 60.0  # for z/OS to end a run, and to delete what it left; then the task goes on without it, or rests
    look_s: float = 5.0
    tasks_at_once: int = 3  # of all users, one of each
    rights_hours: float = 24.0  # after the user's last order the task rests, because it acts with their rights
    keep_days: int = 30
    # Of what is read once and kept with its task (goals/copies.py), in characters. No connector gives more than the first in one read, and 5 GiB
    # hold some hundred tasks that are full. What is beyond is shown and not kept.
    copy_chars: int = 1_000_000
    copies_chars: int = 10_000_000  # of one task, with those that a later read took the place of

    @property
    def one_result(self) -> int:
        """Characters of one result, and twice that for all of one step; the model asks for the rest by line."""
        return min(self.window, WINDOW) * 3 // 20

    @property
    def first_view(self) -> int:
        """Characters that a long text shows at first when it is kept: the rest is looked up."""
        return self.one_result // 3

    @property
    def conversation(self) -> int:
        """Tokens after which a new one begins. The longest answer (3/20 of the window), the results of one step (2/15) and the note for the
        new one with its own answer still fit behind it."""
        return self.window * 11 // 20

    def agreed(self) -> dict[str, int]:
        """What a proposal names, so that its user agrees to it; a change here reaches only later proposals."""
        return {"calls": self.calls, "jobs": self.jobs}
