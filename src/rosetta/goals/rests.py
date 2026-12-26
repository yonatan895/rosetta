"""What an expected output or a proposed answer rests on: the model copies a piece of what it read, and code finds the line (ADR-0029)."""

from __future__ import annotations

import re
from collections.abc import Sequence

from rosetta.goals import texts
from rosetta.goals.log import Row, of

PIECE_MIN, PIECE_MOST, LINE_CHARS = 4, 200, 300  # signs of a piece, those of them that are looked for, and of a line as the page shows it


def line_with(rows: Sequence[Row], users: str, piece: str) -> str:
    """The whole line that holds a piece, with its source: the words of the user first, then the site, then the manuals. Blanks, line ends and
    capitals do not count, so a piece that was copied badly is found too. "" when it stands nowhere, so no source can be made up."""
    signs = "".join(piece.split())[:PIECE_MOST]
    if len(signs) < PIECE_MIN:
        return ""
    looked_for = re.compile(r"\s*".join(map(re.escape, signs)), re.IGNORECASE)
    came = {body["tool_call_id"]: body["content"] for body in of(rows, "message") if body["role"] == "tool"}
    read = sorted((body for body in of(rows, "read") if body["got"]), key=lambda body: body["source"] == "manuals")
    places = [(texts.YOUR_WORDS, users), *(  # the first two lines of a live read are its frame
        (body["what"], came.get(body["call"], "").split("\n", 2)[-1]) if body["source"] != "manuals" else (texts.IN_MANUALS, came.get(body["call"], ""))
        for body in read), (texts.FIRST_READ, str(of(rows, "question")[0]["content"]))]
    for name, text in places:
        if found := looked_for.search(text):
            begin, end = text.rfind("\n", 0, found.start()) + 1, text.find("\n", found.end())
            line = text[begin:end if end > 0 else None]
            cut = max(0, found.start() - begin - LINE_CHARS // 3) if len(line) > LINE_CHARS else 0
            return f"{name}: {' '.join(line[cut:cut + LINE_CHARS].split())}"
    return ""
