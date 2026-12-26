# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The titles that a page break leaves in a listing are no lines of it (docs/agent.md#listing-titles).

Manuals print them at the foot of a page, and the stored text keeps them, because search uses their words. So they
stand in the middle of a program that runs over a page break, and a model copies what it is shown.
"""

from __future__ import annotations

import re
from bisect import bisect
from typing import Final

from rosetta.ingest.chunk import _CODE_LINE_RE

# Told by its number. A title without one, such as a topic's ("SELECT"), can be a statement of the program.
_CHAPTER_RE: Final = re.compile(r"(?i)(?:chapter|appendix|part) (?:\d+|[a-z]|[ivxlc]+)[.:] ")
# Code stands directly on one side and in this many lines on the other, where a caption or data may come first.
_REACH: Final = 3


def _is_code(line: str) -> bool:
    return _CODE_LINE_RE.search(line) is not None or (line.rstrip().endswith(";") and len(line.split()) <= 6)


def without_page_titles(text: str, heading: str) -> str:
    """`text` without the lines in a listing that are exactly the title of the chapter it is from, and without a
    topic's title directly beside them. `heading` is the passage's path of titles; a line of change bars counts as
    blank."""
    titles = set(heading.split(" > "))
    chapters = {title for title in titles if _CHAPTER_RE.match(title)}
    if not chapters:
        return text
    lines = text.split("\n")
    words = [" ".join(line.split()) for line in lines]
    others = [at for at, line in enumerate(words) if line not in titles and line.strip(" |")]
    # The titles of one page break stand between the same two lines of text.
    place = {at: bisect(others, at) for at, line in enumerate(words) if line in titles}

    def in_listing(here: int) -> bool:
        before, after = ([_is_code(lines[at]) for at in side] for side in (
            others[max(0, here - _REACH):here], others[here:here + _REACH]))
        return any(before) and any(after) and (before[-1] or after[0])

    breaks = {here for at, here in place.items() if words[at] in chapters and in_listing(here)}
    return "\n".join(line for at, line in enumerate(lines) if place.get(at) not in breaks)
