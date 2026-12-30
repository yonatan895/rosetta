# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The complete text of a compiled program as it leaves the connector (ADR-0030, 0031, 0034): screened like every other text of z/OS, within
its limit, and beside the answer of the read that brought the program. It is made for this request and kept nowhere."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Final

from rosetta.mcp import bridge
from rosetta.program_reader.complete import CHARS_MAX, Complete, cut_at_line

ROOM: Final = CHARS_MAX - 10_000  # for which a text is made: hiding a secret can make it longer
CUT: Final = "This is not everything: the text is cut at {most:,} characters."
READER: Final = ("{title}, as Rosetta's program reader tells it from the bytes of the file. It is not the source: comments, and names that the compiler did not keep, are "
                 "not in the file. A line with ... at its end is cut, and asterisks can stand for hidden secrets.")
NOT_MADE: Final = "The complete text of {title} is not here: {why}."
TOO_LONG: Final = "reading all of it takes longer, or needs more storage, than one read has. Ask for the complete text of one of its parts: a section of a program, a method of a class"


def screened(title: str, head: list[str], text: str, language: str = "text") -> Complete:
    said, whole = bridge.screen_zos_text("\n".join(filter(None, head))), bridge.screen_zos_text(text)
    shown = cut_at_line(whole, CHARS_MAX)
    return Complete(title, said if len(shown) == len(whole) else f"{said}\n{CUT.format(most=CHARS_MAX)}", shown, language)


def of_reader(title: str, read: Callable[[], dict[str, Any]] | None) -> Complete:
    """What a reading process of its own says of all of it. `read`: None where no time is left for one. It costs no more than this text."""
    answer = read() if read else {}
    if not answer.get("text"):
        return screened(title, [NOT_MADE.format(title=title, why=str(answer.get("missing") or TOO_LONG).rstrip("."))], "")
    return screened(title, [READER.format(title=title), str(answer.get("missing", ""))], str(answer["text"]))
