# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The complete text of a compiled program as it leaves the connector (ADR-0030, 0031, 0034): screened like every other text of z/OS, within
its limit, and beside the answer of the read that brought the program. It is made for this request and kept nowhere: a longer one goes on from
the place that the next request names, in the same text made again."""

from __future__ import annotations

import functools
import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from rosetta.mcp import bridge
from rosetta.program_reader import complete
from rosetta.program_reader.complete import CHARS_MAX, Complete, Place

ROOM: Final = CHARS_MAX - 10_000  # for which a part is made: hiding a secret can make it longer
READER: Final = ("{title}, as Rosetta's program reader tells it from the bytes of the file. It is not the source: comments, and names that the compiler did not keep, are "
                 "not in the file. A line with ... at its end is cut, and asterisks can stand for hidden secrets.")
NOT_MADE: Final = "The complete text of {title} is not here: {why}."
TOO_LONG: Final = "reading all of it takes longer, or needs more storage, than one read has. Ask for the complete text of one of its parts: a section of a program, a method of a class"
CHANGED: Final = ("Nothing is shown of {title}: it is not what the part before was made from. It was changed in between, or Rosetta or the decompiler was. "
                  "Ask for its complete text from the beginning.")


@functools.lru_cache
def _made_by() -> bytes:
    """The state of the readers: another release can tell the same program in other words."""
    readers = Path(complete.__file__).parent
    return hashlib.sha256(b"".join(one.read_bytes() for one in sorted(readers.rglob("*.py")))).digest()


def mark(*made_from: bytes) -> str:
    """What a part is made from, in short: the next one goes on only in the same."""
    return hashlib.sha256(b"".join(hashlib.sha256(one).digest() for one in (*made_from, _made_by()))).hexdigest()[:8]


def screened(title: str, head: list[str], text: str = "", language: str = "text", part: str = "", goes_on: str = "") -> Complete:
    return Complete(title, bridge.screen_zos_text("\n".join(filter(None, head))), text, language, part, goes_on)


def changed(title: str) -> Complete:
    return screened(title, [CHANGED.format(title=title)])


def of_reader(title: str, begin: Place, data: bytes, read: Callable[[int], dict[str, Any]] | None) -> Complete:
    """What a reading process of its own says of all of it, from `begin` on. `read`: for so many characters; None where no time is left for one.
    A text that grew over the limit when its secrets were hidden is asked for once more, shorter. It costs no more than this text."""
    made_from = mark(data)
    if begin.kind and begin.mark != made_from:
        return changed(title)
    answer: dict[str, Any] = read(ROOM) if read else {}
    if read and len(text := bridge.screen_zos_text(str(answer.get("text", "")))) > CHARS_MAX:
        answer = read(ROOM * ROOM // (2 * len(text)))
    text = bridge.screen_zos_text(str(answer.get("text", "")))
    if "said" not in answer or len(text) > CHARS_MAX:
        return screened(title, [NOT_MADE.format(title=title, why=TOO_LONG)], goes_on=str(begin) if begin.kind else "")
    title = f"{title} {answer['one']}" if answer.get("one") else title
    kind, unit, at = answer.get("next") or ("", 0, 0)
    goes_on = str(Place(begin.part + bool(text), kind, unit, at, made_from)) if kind else ""
    if not text:
        return screened(title, [str(answer["said"])], part=str(answer.get("part", "")), goes_on=goes_on)
    return screened(title, [str(answer["said"]), READER.format(title=title)], text, part=str(answer["part"]), goes_on=goes_on)
