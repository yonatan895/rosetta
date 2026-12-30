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
from rosetta.program_reader.complete import CHARS_MAX, LACKS, Complete, Place

ROOM: Final = CHARS_MAX - 10_000  # for which a part is made: hiding a secret can make it longer
WIDTH: Final = 240  # of a line of a listing
MORE: Final = "      + "
READER: Final = ("{title}, as Rosetta's program reader tells it from the bytes of the file. It is not the source: comments, and names that the compiler did not keep, are "
                 "not in the file. Left out of this text is data that no statement names, but for readable texts in a program told as machine instructions; so a constant that a COBOL "
                 "program or a Java class holds and does not use is not here, nor are annotations of Java. A line that begins with + goes on with the one above it, and asterisks can stand for hidden secrets.")
NOT_MADE: Final = "The complete text of {title} is not here: {why}."
TOO_LONG: Final = f"reading all of it takes longer, or needs more storage, than one read has. {complete.BY_OFFSET.rstrip('.')}"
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


def screened(title: str, head: list[str], text: str = "", language: str = "text", part: str = "", goes_on: str = "", lacks: str = "") -> Complete:
    return Complete(title, bridge.screen_zos_text("\n".join(filter(None, head))), text, language, part, goes_on, lacks)


def changed(title: str) -> Complete:
    return screened(title, [CHANGED.format(title=title)])


def folded(text: str) -> str:
    """The lines of a listing at a width that a page shows: a long one goes on in the lines below it. Taken together again it is the line as it was."""
    out: list[str] = []
    for line in text.split("\n"):
        while len(line) > WIDTH:
            cut = max(line.rfind(" ", WIDTH // 2, WIDTH), line.rfind(",", WIDTH // 2, WIDTH)) + 1 or WIDTH
            out.append(line[:cut])
            line = MORE + line[cut:]
        out.append(line)
    return "\n".join(out)


def of_reader(title: str, begin: Place, data: bytes, read: Callable[[int, str], dict[str, Any]] | None) -> Complete:
    """What a reading process of its own says of all of it, from `begin` on. `read`: for so many characters, and with the mark of what it is made from;
    None where no time is left for one. Its lines are divided when their secrets are hidden, so that none is hidden by half. A text that grew over
    the limit by that is asked for once more, shorter. It costs no more than this text."""
    made_from = mark(data)
    answer: dict[str, Any] = read(ROOM, made_from) if read else {}
    if read and len(text := folded(bridge.screen_zos_text(str(answer.get("text", ""))))) > CHARS_MAX:
        answer = read(ROOM * ROOM // (2 * len(text)), made_from)
    if answer.get("changed"):
        return changed(title)
    text = folded(bridge.screen_zos_text(str(answer.get("text", ""))))
    if "said" not in answer or len(text) > CHARS_MAX:
        return screened(title, [NOT_MADE.format(title=title, why=TOO_LONG)], goes_on=str(begin) if begin.kind else "")
    title = f"{title} {answer['one']}" if answer.get("one") else title
    goes_on, part = str(answer.get("next", "")), str(answer.get("part", ""))
    if not text:
        return screened(title, [str(answer["said"])], part=part, goes_on=goes_on)
    return screened(title, [str(answer["said"]), READER.format(title=title)], text, part=part, goes_on=goes_on, lacks=str(answer.get("lacks", LACKS)))
