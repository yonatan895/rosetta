# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a request for lines of one z/OS data set may ask for (ADR-0012 D2 as proposed 2026-12-24): the
one grammar of the agent, which checks what the model wrote, and of the bridge, which checks again."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

TOOL: Final = "dataset_lines"
FIND_MAX: Final = 3
FIND_MIN_CHARS: Final = 2
FIND_MAX_CHARS: Final = 64
FROM_LINE_MAX: Final = 99_999_999
# The bridge's code for a search it refuses before any FTP command: its code page lacks a character of a text.
NOT_IN_CODE_PAGE: Final = "not_in_code_page"
_BLANK: Final = "[ \\t\\xa0]"
# Characters that common EBCDIC code pages (037, 1047, 500, 273) hold in each other's places, so that the
# server's table may send one as another.
_VARIANT: Final = frozenset("!|\N{CENT SIGN}[]^\N{NOT SIGN}")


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


def _forms(part: str) -> list[str]:
    """The ways one letter may be stored: composed, as its letter and marks, or as it was typed."""
    return list(dict.fromkeys((unicodedata.normalize("NFC", part), unicodedata.normalize("NFD", part), part)))


def _letters(text: str) -> list[str]:
    """A text as typed, each character with the marks that follow it; a blank stands alone."""
    letters: list[str] = []
    for char in text:
        if letters and letters[-1] != " " and unicodedata.combining(unicodedata.normalize("NFD", char)[0]):
            letters[-1] += char
        else:
            letters.append(char)
    return letters


def pattern_of(text: str) -> str:
    """A regular expression for a plain text as a line may hold it: each letter composed, not
    composed or as typed (composing replaces some characters by others); a blank also as a tab or a no-break
    blank, which a reader sees as one, and at a line's end as nothing, since z/OS sends no blanks there.
    No character of the text is special."""
    def any_of(patterns: Iterable[str]) -> str:
        different = list(dict.fromkeys(patterns))
        return different[0] if len(different) == 1 else f"(?:{'|'.join(different)})"

    inner = text.rstrip(" ")
    # The second reading is for letters that compose of characters none of which is a mark.
    return any_of("".join(_BLANK if part == " " else any_of(map(re.escape, _forms(part))) for part in parts)
                  for parts in (_letters(inner), unicodedata.normalize("NFC", inner))) + (
        rf"(?:{_BLANK}|(?=\n)|\Z)" * (len(text) - len(inner)))


def can_occur(text: str, encoding: str) -> bool:
    """Whether a code page holds every character of a text, in upper or lower case, composed, not or as typed."""
    def held(form: str) -> bool:
        try:
            form.encode(encoding)
        except UnicodeEncodeError:
            return False
        return True

    return any(all(any(held(form) for one in {part, part.lower(), part.upper()} if len(one) == len(part) for form in _forms(one))
                   for part in parts) for parts in (_letters(text), unicodedata.normalize("NFC", text)))


def may_differ(text: str) -> str | None:
    """Why a text can stand in a data set in another form than the one looked for, None when it cannot."""
    if any(unicodedata.bidirectional(char) in ("R", "AL") for char in text):
        return "reverse"
    return "variant" if _VARIANT & set(text) else None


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
