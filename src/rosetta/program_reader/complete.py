# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The complete text of a compiled program on its way from the connector to the reader of an answer (ADR-0030, 0031, 0034). It stands
beside what the model gets of the read and never in it: the agent takes it out of the read and puts it beside its answer."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any, Final, Self

ARGUMENT: Final = "complete"  # of a request, and of the connector's answer
YES: Final = "yes"
CHARS_MAX: Final = 400_000  # of one text, and of all under one answer
NO_ROOM: Final = "It is not shown: the complete texts under one answer have {most:,} characters together, and those before it leave no room. Ask for it alone."


def wanted(given: object) -> bool | None:
    """Whether the complete text is asked for; None for a value that says neither. A model writes yes in more than one way."""
    said = given.strip().lower() if isinstance(given, str) else given
    return True if said is True or said in (YES, "true") else False if said is False or said in ("", "no", "false") else None


@dataclass(frozen=True, slots=True)
class Complete:
    """`head`: what the text is, how far it can be relied on, what is missing and how to get that. `text` is "" where there is none, and
    the head then says why. `language`: as a code block names it."""

    title: str
    head: str
    text: str = ""
    language: str = "text"

    def facts(self) -> dict[str, str]:
        return asdict(self)

    @classmethod
    def of(cls, given: object) -> Self | None:
        """What a connector sent; None for anything that is not in this form."""
        if not isinstance(given, Mapping) or set(given) != {"title", "head", "text", "language"} or not all(isinstance(one, str) for one in given.values()):
            return None
        made = cls(**given)
        return made if len(made.text) <= CHARS_MAX and made.language.isalnum() else None


def within(texts: list[Complete], more: Complete) -> Complete:
    """The text as it stands behind those that one answer has already: whole, or not at all and saying so."""
    if sum(len(one.text) for one in texts) + len(more.text) <= CHARS_MAX:
        return more
    return Complete(more.title, NO_ROOM.format(most=CHARS_MAX))


def cut_at_line(text: str, most: int) -> str:
    """The text up to the last line that ends within so many characters."""
    return text if len(text) <= most else text[: max(0, text.rfind("\n", 0, most + 1))]


def carried(result: dict[str, Any], complete: Complete | None) -> dict[str, Any]:
    """The answer of a call with the complete text in its facts."""
    return result if complete is None else {**result, "structuredContent": {**result["structuredContent"], ARGUMENT: complete.facts()}}
