"""The second writer: a separate call that sees the request and what was read of the site, never a word, a file or a test of the model, and
writes tests, some of them held back from the model (ADR-0029). Its words go to the user and to the log, and what is held back never to the model.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace

from rosetta.coding_loop.agreement import AgreedTest, NotUsable
from rosetta.coding_loop.answer import NoProgram, block_of
from rosetta.coding_loop.prompt import for_tests
from rosetta.coding_loop.proposal import read_tests
from rosetta.goals.agreement import Proposal, plain
from rosetta.goals.loop import Message, Reply

TRIES = 2

Ask = Callable[[Sequence[Message]], Awaitable[Reply]]  # one call of the model without tools, counted for the goal


async def second_tests(ask: Ask, title: str, request: str, fit: Callable[[Sequence[AgreedTest]], Proposal]) -> Proposal:
    """The proposal with the tests that it wrote. `NotUsable` when no try gave tests that can be used; its text never goes to the model."""
    last, reason = "", ""
    for _ in range(TRIES):
        prompt = for_tests(title, request, last, reason)
        reply = await ask([{"role": "system", "content": prompt.system}, {"role": "user", "content": prompt.user}])
        last = str(reply.message.get("content") or "")
        try:
            tests = [replace(test, name=plain(test.name)) for test in read_tests(block_of(last, "all tests"))]
            if all(test.shown for test in tests):
                raise NotUsable("no test is held back: write \", held back\" behind the name of the last one")
            return fit(tests)
        except (NotUsable, NoProgram) as fault:
            reason = str(fault)
    raise NotUsable(reason)
