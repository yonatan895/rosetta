# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a request for lines of one z/OS data set may ask for (ADR-0012 D2 as proposed 2026-12-24): the
one grammar of the agent, which checks what the model wrote, and of the bridge, which checks again."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

TOOL: Final = "dataset_lines"
FIND_MAX: Final = 3
FIND_MIN_CHARS: Final = 2
FIND_MAX_CHARS: Final = 64
FROM_LINE_MAX: Final = 99_999_999


@dataclass(frozen=True, slots=True)
class LinesWanted:
    """Plain texts to look for, upper and lower case alike, and the first line to look at."""

    find: tuple[str, ...] = ()
    from_line: int = 1

    def arguments(self) -> dict[str, Any]:
        return {**({"find": list(self.find)} if self.find else {}),
                **({"from_line": self.from_line} if self.from_line > 1 or not self.find else {})}


def _plain(text: object) -> bool:
    return (isinstance(text, str) and text.isprintable() and len(text) <= FIND_MAX_CHARS
            and len(text.strip()) >= FIND_MIN_CHARS)


def lines_wanted(find: object = None, from_line: object = None) -> LinesWanted | None:
    """The request these two arguments make, None when they make none: 1 to `FIND_MAX` plain texts, a
    first line, or both. A text stands for itself: it is no pattern, and no character of it is special."""
    if find is None and from_line is None:
        return None
    texts = [] if find is None else find
    if not isinstance(texts, list) or (find is not None and not 1 <= len(texts) <= FIND_MAX) or not all(map(_plain, texts)):
        return None
    first = 1 if from_line is None else from_line
    if isinstance(first, bool) or not isinstance(first, int) or not 1 <= first <= FROM_LINE_MAX:
        return None
    return LinesWanted(tuple(dict.fromkeys(texts)), first)


def lines_target(name: str, wanted: LinesWanted) -> str:
    """One string for one request, which tells a repeated one: the data set's name, a blank and the
    arguments. What follows the blank is the model's text: it stands in no log, ledger or header."""
    return f"{name} {json.dumps(wanted.arguments(), separators=(',', ':'))}"


def data_set_of(target: str) -> str:
    """The data set or member a z/OS target names, without the rest of a `lines_target`."""
    return target.partition(" ")[0]


def lines_arguments(target: str) -> dict[str, Any] | None:
    """The bridge arguments of a `lines_target` (its inverse), else None."""
    name, _, rest = target.partition(" ")
    try:
        given = json.loads(rest)
    except (ValueError, RecursionError):
        return None
    if not isinstance(given, Mapping) or not set(given) <= {"find", "from_line"}:
        return None
    wanted = lines_wanted(given.get("find"), given.get("from_line"))
    if wanted is None or lines_target(name, wanted) != target:
        return None
    return {"dataset": name, **wanted.arguments()}
