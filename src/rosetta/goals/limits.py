"""The limits of a goal, each a named setting (ADR-0029). Proposed values, to be adjusted once real goals were measured."""

from __future__ import annotations

from dataclasses import dataclass, fields


@dataclass(frozen=True, slots=True)
class Limits:
    """Work is counted, not time: a task may wait for a job, for the model or for its user. The first four are a part of what the user
    agrees to, so a change here reaches only later proposals."""

    calls: int = 300  # reads, runs and all other calls of tools, over the whole goal
    jobs: int = 60  # every check takes one for each agreed test, and as many are kept for the last check
    hand_ins: int = 6  # each time the model says that it is done, after a yes
    tokens: int = 20_000_000  # sent and answered, over all model calls of the goal
    source_calls: int = 100  # to one source
    hours: float = 12.0  # of work since the user's last order: only against a hang
    window: int = 262_144  # tokens: the model's window, or this much of a larger one
    result_chars: int = 40_000  # of one result, and twice that for all of one step; the model asks for the rest by line
    run_minutes: float = 60.0  # then no end of a run is waited for any more
    clear_minutes: float = 10.0  # for the data of a run to be deleted, before the task rests and says what is left
    look_s: float = 5.0
    tasks_of_a_user: int = 1  # at work at the same time
    tasks_at_once: int = 3  # of all users
    open_of_a_user: int = 5  # tasks that have not ended, those that wait for their user among them
    rights_hours: float = 24.0  # after the user's last order, reads are made with their groups no longer
    keep_days: int = 30

    def __post_init__(self) -> None:
        for one in fields(self):
            if getattr(self, one.name) <= 0:
                raise ValueError(f"{one.name} must be above 0")

    @property
    def one_result(self) -> int:
        """Characters, less in a small window."""
        return min(self.result_chars, self.window // 6)

    @property
    def conversation(self) -> int:
        """Tokens after which a new one begins. The longest answer (3/20 of the window), the results of one step (2/15) and the note for the
        new one with its own answer still fit behind it."""
        return self.window * 11 // 20

    def agreed(self) -> dict[str, int]:
        return {"calls": self.calls, "jobs": self.jobs, "hand_ins": self.hand_ins, "tokens": self.tokens}
