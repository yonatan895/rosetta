"""The second writer: a separate call that sees the request and what was read of the site, never a word, a file or a test of the model, and
writes tests, some of them held back from the model (ADR-0029). Its words go to the user and to the log, and what is held back never to the model.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace

from rosetta.coding_loop.agreement import AgreedTest, NotUsable
from rosetta.coding_loop.answer import Cut, NoProgram, block_of, thought_of
from rosetta.coding_loop.prompt import for_tests
from rosetta.coding_loop.proposal import read_tests
from rosetta.goals.agreement import Proposal, plain
from rosetta.goals.loop import Message, Reply

TRIES = 2

Ask = Callable[[Sequence[Message]], Awaitable[Reply]]  # one call of the model without tools, counted for the goal


async def second_tests(ask: Ask, title: str, request: str, fit: Callable[[Sequence[AgreedTest]], Proposal]) -> Proposal:
    """The plan with the tests that it wrote. `NotUsable` when no try gave tests that can be used; its text never goes to the model. `Cut` when the
    server cut its answers: they say nothing of what it can write, so they count by themselves."""
    last, reason, thought, cuts, others = "", "", "", 0, 0
    while True:
        prompt = for_tests(title, request, last, reason, thought)
        reply = await ask([{"role": "system", "content": prompt.system}, {"role": "user", "content": prompt.user}])
        last = str(reply.message.get("content") or "")
        try:
            tests = block_of(last, "all tests", ended=reply.cut, thought=thought_of(reply.message))
            return fit([replace(test, name=plain(test.name)) for test in read_tests(tests)])
        except Cut as cut:
            reason, thought, cuts = str(cut), cut.thought, cuts + 1
            if cuts == TRIES:
                raise
        except (NotUsable, NoProgram) as fault:
            reason, thought, others = str(fault), "", others + 1
            if others == TRIES:
                raise NotUsable(reason) from None
