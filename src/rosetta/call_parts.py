# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Where the time of one source call went (docs/agent.md#turn-record), as the gateway or the
z/OS bridge that served it measured it: which one part the call was in at any moment, so the
parts never overlap and add up to the time measured. The figures travel to the agent in the
call result's `_meta` (`META_KEY`), which a peer that does not know them ignores; without them
the agent records none. Whole numbers under closed names only, never a word of the source."""

from __future__ import annotations

import contextvars
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Final

META_KEY: Final = "rosetta/call-parts"
# Waiting for a slot; opening, logging on to and ending the session with the source; the source at
# work, up to the first byte of its answer; that answer arriving; pausing before a further try.
PARTS: Final = ("queue", "session", "source", "transfer", "pause")
# The tries made, and what the source's own server said of its work: how long the search ran
# (milliseconds), the events it scanned and the events it matched.
COUNTS: Final = ("tries", "run_ms", "scanned", "events")
_MOST: Final = 10**15

_CALL: contextvars.ContextVar[CallParts | None] = contextvars.ContextVar("rosetta_call_parts", default=None)


class CallParts:
    """The parts of one call, measured from now on; the call starts in `queue`."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._seconds: dict[str, float] = {}
        self._part: str | None = "queue"
        self._since = clock()
        self._fixed = False
        self.counts: dict[str, int] = {}

    def enter(self, part: str | None) -> None:
        """The call is in `part` from now on (None: in no part of the source's)."""
        if self._fixed:
            return
        now = self._clock()
        if self._part is not None:
            self._seconds[self._part] = self._seconds.get(self._part, 0.0) + now - self._since
        self._part, self._since = part, now

    @contextmanager
    def during(self, part: str) -> Iterator[None]:
        """All of the block is `part`, whatever is entered inside it."""
        if self._fixed:
            yield
            return
        before = self._part
        self.enter(part)
        self._fixed = True
        try:
            yield
        finally:
            self._fixed = False
            self.enter(before)

    def meta(self) -> dict[str, dict[str, int]]:
        """The figures up to now, as the result's `_meta` carries them."""
        seconds = dict(self._seconds)
        if self._part is not None:
            seconds[self._part] = seconds.get(self._part, 0.0) + self._clock() - self._since
        return {META_KEY: {**{f"{part}_ms": int(s * 1000) for part, s in seconds.items()}, **self.counts}}


@contextmanager
def measured(parts: CallParts | None) -> Iterator[None]:
    """Make `parts` the call that `enter` and `during` speak of (None: they do nothing), for the
    block and the tasks and threads it starts."""
    token = _CALL.set(parts)
    try:
        yield
    finally:
        _CALL.reset(token)


def enter(part: str | None) -> None:
    call = _CALL.get()
    if call is not None:
        call.enter(part)


@contextmanager
def during(part: str) -> Iterator[None]:
    call = _CALL.get()
    if call is None:
        yield
        return
    with call.during(part):
        yield


def count(name: str, value: int) -> None:
    call = _CALL.get()
    if call is not None and name in COUNTS:
        call.counts[name] = value


def figures(result: object) -> tuple[dict[str, int], dict[str, int]]:
    """The parts (`queue_ms` and so on) and the counts a call result carries: the closed names
    with whole numbers from zero, anything else left out."""
    meta = result.get("_meta") if isinstance(result, Mapping) else None
    found: Any = meta.get(META_KEY) if isinstance(meta, Mapping) else None
    if not isinstance(found, Mapping):
        return {}, {}

    def kept(names: tuple[str, ...]) -> dict[str, int]:
        return {name: value for name in names
                if type(value := found.get(name)) is int and 0 <= value <= _MOST}

    return kept(tuple(f"{part}_ms" for part in PARTS)), kept(COUNTS)
