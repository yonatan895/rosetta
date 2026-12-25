"""The limits of the coding loop, each a named setting (ADR-0028). First values, to be adjusted once a model was measured."""

from __future__ import annotations

from dataclasses import dataclass, fields


@dataclass(frozen=True, slots=True)
class Limits:
    """The first four are part of what the user agrees to, so a change here reaches only later tasks. How many model calls the
    site's key pays for one user a day follows from them: `model_calls` times `tasks_a_day`."""

    rounds: int = 6  # versions of the program
    jobs: int = 40
    model_calls: int = 8
    minutes: int = 30  # from the start of the work, not from the yes
    tasks_at_a_time: int = 1  # of one user
    tasks_a_day: int = 10  # of one user, in the last 24 hours
    proposals: int = 5  # of one user, that wait for a yes; the oldest goes
    keep_days: int = 30  # a task, its programs and its results
    tasks_left_over: int = 5  # of all users: tasks with data sets that could not be deleted once their run had ended. At this number none starts

    def __post_init__(self) -> None:
        for field in fields(self):
            if getattr(self, field.name) < 1:
                raise ValueError(f"{field.name} must be at least 1")
