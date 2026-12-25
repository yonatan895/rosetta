"""An asyncio loop on which the agent's waits take no time: while nothing is ready, no worker thread owes a
result and no socket is open, its clock jumps to the next timer. Timers end in the order of their times, work
takes the time it takes, and a loop with an open socket keeps the real clock until `nothing_more_arrives`."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from concurrent.futures import Executor, ThreadPoolExecutor
from typing import Any

import pytest
from fastapi.testclient import TestClient

from rosetta.agent import answer_research, answer_tools, turn_record

_real = time.monotonic
_loop: AgentLoop


class AgentLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__()
        self.jumps = False
        self.silent = False  # nothing more arrives on the open sockets
        self._ahead = 0.0
        self._at_work = 0  # worker threads that owe a result; one in `thread_sleep` owes none
        self._asleep: set[threading.Event] | None = set()  # None once the threads are to end
        selector: Any = self._selector  # type: ignore[attr-defined]
        select = selector.select

        def jump(timeout: float | None = None) -> list:
            # Without a socket the loop's own wake-up pipe is the one thing to select on.
            skips = (self.jumps and timeout is not None and not self._at_work
                     and (self.silent or len(selector.get_map()) == 1))
            events = select(0 if skips else timeout)
            if skips and not events:
                self._ahead += timeout or 0.0
            return events

        selector.select = jump

    def time(self) -> float:
        return _real() + self._ahead

    def run_in_executor(self, executor: Executor | None, func: Callable[..., Any], *args: Any) -> asyncio.Future:  # type: ignore[override]
        if executor is None:
            executor = self._default_executor = self._default_executor or ThreadPoolExecutor()
        work = executor.submit(func, *args)
        result = asyncio.wrap_future(work, loop=self)
        self._at_work += 1

        def ended() -> None:
            self._at_work -= 1

        # Called after the callback that hands the result over, so no jump comes between them.
        work.add_done_callback(lambda _work: self.call_soon_threadsafe(ended))
        return result

    def sleep_in_thread(self, seconds: float) -> None:
        over = threading.Event()

        def wake() -> None:
            self._at_work += 1
            over.set()

        def sleep() -> None:
            if self._asleep is None:
                over.set()
                return
            self._asleep.add(over)
            self.call_later(seconds, wake)
            self._at_work -= 1

        self.call_soon_threadsafe(sleep)
        over.wait()

    async def shutdown_default_executor(self, timeout: float | None = None) -> None:
        asleep, self._asleep, self.jumps = self._asleep or (), None, False
        for over in asleep:
            over.set()
        await super().shutdown_default_executor(timeout)


@contextlib.contextmanager
def _on_the_clock_of(loop: AgentLoop) -> Iterator[None]:
    """Everything the agent reads the time from is `loop`'s clock, which jumps."""
    global _loop
    _loop = loop
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(time, "monotonic", loop.time)
        # Defaults, read when the functions were made.
        for stage in (answer_research.run_research, answer_tools.run_tool_research):
            patch.setitem(stage.__kwdefaults__, "clock", loop.time)
        patch.setattr(turn_record.TurnRecord.__init__, "__defaults__", (loop.time,))
        loop.jumps = True
        try:
            yield
        finally:
            loop.jumps = False


def run[T](main: Coroutine[object, object, T]) -> T:
    """`asyncio.run` on that loop."""
    runner = asyncio.Runner(loop_factory=AgentLoop)
    with _on_the_clock_of(runner.get_loop()), runner:  # type: ignore[arg-type]
        return runner.run(main)


@contextlib.contextmanager
def no_waits(client: TestClient) -> Iterator[None]:
    """What the requests of `client` wait for takes no time. Its app was started with
    `backend_options={"loop_factory": AgentLoop}`."""
    async def running() -> AgentLoop:
        return asyncio.get_running_loop()  # type: ignore[return-value]

    assert client.portal is not None
    with _on_the_clock_of(client.portal.call(running)):
        yield


def nothing_more_arrives() -> None:
    """The peers of the open sockets have sent all they will send. For a server in another thread."""
    _loop.call_soon_threadsafe(setattr, _loop, "silent", True)


def thread_sleep(seconds: float) -> None:
    """`time.sleep` on that clock, in a worker thread."""
    _loop.sleep_in_thread(seconds)
