"""An asyncio loop whose clock jumps to the next timer once nothing is ready: waits of minutes
take no time and end in the order of their times. Sockets and threads are not for it."""

from __future__ import annotations

import asyncio
import heapq
import random
from collections.abc import Coroutine
from typing import Any


class VirtualLoop(asyncio.SelectorEventLoop):
    """With `busy`, the clock may also run on to a timer up to 50 ms away while work is ready, as on
    a busy machine: only so do a result and the end of the wait for it meet."""

    def __init__(self, busy: random.Random | None = None) -> None:
        super().__init__()
        self._now = 0.0
        self._busy = busy

    def time(self) -> float:
        return self._now

    def _run_once(self) -> None:
        loop: Any = self
        timers = loop._scheduled
        while timers and timers[0]._cancelled:
            heapq.heappop(timers)._scheduled = False
            loop._timer_cancelled_count -= 1
        late = self._busy is not None and timers and timers[0]._when - self._now <= 0.05 and self._busy.random() < 0.5
        if timers and (late or not loop._ready):
            self._now = max(self._now, timers[0]._when)
        super()._run_once()  # type: ignore[misc]


def run_virtual[T](main: Coroutine[object, object, T], busy: random.Random | None = None) -> T:
    """`asyncio.run` on that loop."""
    with asyncio.Runner(loop_factory=lambda: VirtualLoop(busy)) as runner:
        return runner.run(main)
