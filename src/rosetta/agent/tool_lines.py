# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Which form of the tools' lines one planning prompt holds (ADR-0017 S13, proposed amendment of
2026-12-23).

Some tools' lines can be written shorter: the Splunk templates, whole or by name. There is one rule
for all of them, applied to each planning step's own prompt, with its reads, notes and returned
lines, by the check that would otherwise refuse that prompt: the usual form when it fits, else the
longest form that does, at last the prompt without the tool. So a tool's lines never end the
planning of a turn that would go on without the tool."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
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
    usual one, None the tool is not offered in this step)."""

    messages: list[ChatMessage]
    forms: Mapping[str, int | None]


class ToolLines:
    """The rule above, for the planning steps of one turn."""

    def __init__(self, fits: Fits, tokenizer: Tokenizer | None) -> None:
        self._fits, self._tokenizer = fits, tokenizer
        self._left = SHORTER_COUNTS_S if tokenizer is not None else 0.0

    async def choose(self, forms: Mapping[str, Forms], *writes: Write) -> Chosen | None:
        """The step's prompt, None when it fits in no form. `writes` are the prompts to prefer, in
        order: each is tried with the usual forms, one count each; only the last is then tried with
        shorter ones. Of several tools the first is brought to its shortest form before the next is
        shortened, and all of them before the first is left out."""
        for write in writes:
            found = await self._counted(write, forms, dict.fromkeys(forms, 0))
            if found is not None:
                return found
        shorter, without = _ladder(forms)
        write = writes[-1]

        def holds(at: int, counter: Tokenizer | None) -> bool:
            messages = write(_lines(forms, shorter[at]))
            return messages is not None and self._fits(messages, counter)

        def first_by_price() -> int:
            low, high = 0, len(shorter)
            while low < high:
                middle = (low + high) // 2
                low, high = (low, middle) if holds(middle, None) else (middle + 1, high)
            return high

        # The safe price asks nobody. The server's counts can then only show that a longer form fits.
        low, high = 0, await asyncio.to_thread(first_by_price) if shorter else 0
        while low < high and self._left > 0:
            middle, asked = (low + high) // 2, time.monotonic()
            try:
                async with asyncio.timeout(self._left):
                    held = await asyncio.to_thread(holds, middle, self._tokenizer)
            except TimeoutError:
                self._left = 0.0
                break
            self._left -= time.monotonic() - asked
            low, high = (low, middle) if held else (middle + 1, high)
        if high < len(shorter):
            messages = write(_lines(forms, shorter[high]))
            return None if messages is None else Chosen(messages, shorter[high])
        for form in without:
            found = await self._counted(write, forms, form)
            if found is not None:
                return found
        return None

    async def _counted(self, write: Write, forms: Mapping[str, Forms],
                       form: Mapping[str, int | None]) -> Chosen | None:
        """The prompt in `form` when it fits by the model's counter, however long that takes: the
        count a turn makes for each planning step anyway."""
        messages = write(_lines(forms, form))
        if messages is None or not await asyncio.to_thread(self._fits, messages, self._tokenizer):
            return None
        return Chosen(messages, form)


def _lines(forms: Mapping[str, Forms], form: Mapping[str, int | None]) -> dict[str, str]:
    return {tool: forms[tool][at]() for tool, at in form.items() if at is not None}


def _ladder(forms: Mapping[str, Forms]) -> tuple[list[dict[str, int | None]], list[dict[str, int | None]]]:
    """Every form shorter than the usual one, longest first: those that offer every tool, then those
    that leave tools out."""
    now: dict[str, int | None] = dict.fromkeys(forms, 0)
    shorter: list[dict[str, int | None]] = []
    for tool, lines in forms.items():
        for at in range(1, len(lines)):
            now = {**now, tool: at}
            shorter.append(now)
    without = []
    for tool in forms:
        now = {**now, tool: None}
        without.append(now)
    return shorter, without
