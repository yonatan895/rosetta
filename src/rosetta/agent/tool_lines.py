# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Which form of the tools' lines one planning prompt holds (ADR-0017 S13, amendment accepted
2026-12-24).

Some tools' lines can be written shorter: the Splunk templates, whole or by name. There is one rule
for all of them, applied to each planning step's own prompt, with its reads, notes and returned
lines, by the check that would otherwise refuse that prompt: the usual form when it fits, else the
longest form that does, at last the prompt without the tool. So a tool's lines never end the
planning of a turn that would go on without the tool."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Final

from rosetta.ports import ChatMessage, Tokenizer

# Every form a tool's line can take, the usual one first, each shorter than the one before it.
type Forms = Sequence[Callable[[], str]]
# The step's prompt with these lines (tool -> line); a tool of `Forms` with no line here is not
# offered. None when no tool would be left to offer.
type Write = Callable[[Mapping[str, str]], list[ChatMessage] | None]
# Whether a prompt fits, by the model's counter, or by the safe price with None. Never raises.
type Fits = Callable[[list[ChatMessage], Tokenizer | None], bool]

# The longest a turn waits, all its steps together, for counts of shorter forms. Past it they are
# chosen by the safe price, which can only choose a shorter one than needed.
SHORTER_COUNTS_S: Final = 2.0


@dataclass(frozen=True)
class Chosen:
    """The prompt a step sends, and per tool of `Forms` which of its forms stands in it (0 the
    usual one, None the tool is not offered in this step), and those lines. `write` is the place of the
    prompt taken among the `writes` of `choose`."""

    messages: list[ChatMessage]
    forms: Mapping[str, int | None]
    write: int = 0
    lines: Mapping[str, str] = field(default_factory=dict)


class ToolLines:
    """The rule above, for the planning steps of one turn."""

    def __init__(self, fits: Fits, tokenizer: Tokenizer | None) -> None:
        self._fits, self._tokenizer = fits, tokenizer
        self._left = SHORTER_COUNTS_S if tokenizer is not None else 0.0

    async def choose(self, forms: Mapping[str, Forms], *writes: Write) -> Chosen | None:
        """The step's prompt, None when it fits in no form. `writes` are the prompts to prefer, in
        order: each is tried with the usual forms, one count each; only the last is then tried with
        shorter ones. Of several tools the first is brought to its shortest form before the next is
        shortened, and all of them before the first is left out. The others then start again from their
        usual forms: they stand as they would without that tool."""
        for place, write in enumerate(writes):
            found = await self._counted(write, forms, dict.fromkeys(forms, 0))
            if found is not None:
                return replace(found, write=place)
        last, write, tools = len(writes) - 1, writes[-1], list(forms)
        for out in range(len(tools)):
            # With every tool the usual forms were counted above; without the first `out` they were not.
            rungs = _ladder(forms, tools[:out])[0 if out else 1:]
            at = await self._longest(write, forms, rungs, others=out + 1 < len(tools))
            messages = None if at is None else write(_lines(forms, rungs[at]))
            if at is not None and messages is not None:
                return Chosen(messages, rungs[at], last, _lines(forms, rungs[at]))
        found = await self._counted(write, forms, dict.fromkeys(forms)) if forms else None
        return found and replace(found, write=last)

    async def beside(self, chosen: Chosen, tool: str, lines: Forms, write: Write) -> Chosen:
        """The prompt chosen for the other tools with the longest of these lines that fits beside it, without them where none does.
        So a tool that comes last changes nothing of the prompt that there would be without it."""
        def holds(at: int, counter: Tokenizer | None) -> bool:
            messages = write({**chosen.lines, tool: lines[at]()})
            return messages is not None and self._fits(messages, counter)

        for at in range(len(lines)):
            held = await self._in_time(holds, at)
            if await asyncio.to_thread(holds, at, None) if held is None else held:
                messages = write({**chosen.lines, tool: lines[at]()})
                assert messages is not None
                return replace(chosen, messages=messages, forms={**chosen.forms, tool: at})
        return chosen

    async def _longest(self, write: Write, forms: Mapping[str, Forms], rungs: Sequence[Mapping[str, int | None]],
                       others: bool) -> int | None:
        """The first of `rungs`, longest first, that fits; None when none does. With `others` there are
        tools to go on with, so one count first asks whether the shortest fits at all."""
        def holds(at: int, counter: Tokenizer | None) -> bool:
            messages = write(_lines(forms, rungs[at]))
            return messages is not None and self._fits(messages, counter)

        def first_by_price() -> int:
            low, high = 0, len(rungs)
            while low < high:
                middle = (low + high) // 2
                low, high = (low, middle) if holds(middle, None) else (middle + 1, high)
            return high

        # The safe price asks nobody. The server's counts can then only show that a longer form fits.
        low, high = 0, await asyncio.to_thread(first_by_price) if rungs else 0
        if others and rungs and high == len(rungs):
            if not await self._in_time(holds, high - 1):
                return None
            high -= 1
        while low < high:
            # The largest power of two on the longer side: no form then takes more counts than an even
            # halving, and "none of them" takes fewer.
            middle = low + (1 << (high - low).bit_length() - 1) - 1
            held = await self._in_time(holds, middle)
            if held is None:
                break
            low, high = (low, middle) if held else (middle + 1, high)
        return high if high < len(rungs) else None

    async def _in_time(self, holds: Callable[[int, Tokenizer | None], bool], at: int) -> bool | None:
        """Whether the form at `at` fits by the model's counter; None once the turn's time for that is spent."""
        if self._left <= 0:
            return None
        asked = time.monotonic()
        try:
            async with asyncio.timeout(self._left):
                held = await asyncio.to_thread(holds, at, self._tokenizer)
        except TimeoutError:
            self._left = 0.0
            return None
        self._left -= time.monotonic() - asked
        return held

    async def _counted(self, write: Write, forms: Mapping[str, Forms],
                       form: Mapping[str, int | None]) -> Chosen | None:
        """The prompt in `form` when it fits by the model's counter, however long that takes: the
        count a turn makes for each planning step anyway."""
        messages = write(_lines(forms, form))
        if messages is None or not await asyncio.to_thread(self._fits, messages, self._tokenizer):
            return None
        return Chosen(messages, form, lines=_lines(forms, form))


def _lines(forms: Mapping[str, Forms], form: Mapping[str, int | None]) -> dict[str, str]:
    return {tool: forms[tool][at]() for tool, at in form.items() if at is not None}


def _ladder(forms: Mapping[str, Forms], left_out: Sequence[str]) -> list[dict[str, int | None]]:
    """The forms without the tools `left_out`, longest first: the usual one of every other tool, then the first
    of them brought to its shortest, then the next."""
    now: dict[str, int | None] = {tool: None if tool in left_out else 0 for tool in forms}
    rungs = [now]
    for tool, lines in forms.items():
        for at in range(1, len(lines)) if tool not in left_out else ():
            now = {**now, tool: at}
            rungs.append(now)
    return rungs
