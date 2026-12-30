# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""How much a reader tells (ADR-0030, 0031). What a model gets of a program is short: long values and lists are cut there, each in the place that writes it.
While a complete text is made none of these bounds holds, and what cannot be told all the same is written down here, for the head of that text."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Final

NO_BOUND: Final = 1 << 30  # lines and characters of a complete text
FAR: Final = 4000  # entries of a table of addresses, characters of a text at an address
LIST: Final = 256  # entries of a list of parameters, which can stand without its end


class Complete:
    """The making of one complete text. `until`: when its time is over. `stopped`: why the reading broke off, so that no text may be made from it.
    `short`: a reader failed for want of storage, and another one told the text."""

    def __init__(self, until: float) -> None:
        self.until, self.stopped, self.short = until, "", False
        self._lacks: dict[str, None] = {}

    def lack(self, what: str) -> None:
        self._lacks[what] = None

    def over(self, why: str) -> bool:
        if time.monotonic() > self.until:
            self.stopped = why
        return bool(self.stopped)

    def lacks(self) -> tuple[str, ...]:
        """What was written down since this was asked last."""
        said, self._lacks = tuple(self._lacks), {}
        return said


_NOW: Final[ContextVar[Complete | None]] = ContextVar("complete", default=None)


def complete() -> Complete | None:
    return _NOW.get()


@contextmanager
def all_of_it(until: float) -> Iterator[Complete]:
    made = Complete(until)
    before = _NOW.set(made)
    try:
        yield made
    finally:
        _NOW.reset(before)


def most(bound: int, all_of_it: int = NO_BOUND) -> int:
    """How many of them are told: `bound`, and all in a complete text."""
    return bound if _NOW.get() is None else all_of_it


def lack(what: str) -> None:
    """Something that is not told, in a few words; only a complete text says so in its head."""
    if (made := _NOW.get()) is not None:
        made.lack(what)
