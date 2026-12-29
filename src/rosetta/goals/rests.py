"""What an expected output or a report rests on: the model copies a piece of what it read, and code finds the line (ADR-0029)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import NamedTuple

from rosetta.agent.prompt_frames import EXCERPTS_DATA, data_close
from rosetta.agent.source_result import SourceResult
from rosetta.goals import texts
from rosetta.goals.agreement import Rests
from rosetta.goals.door import heard, is_notice
from rosetta.goals.log import Row, of
from rosetta.goals.loop import CUT_LINE
from rosetta.goals.place import evidence_of

FIRST = "first"  # stands for the id of a call where code looked something up before the model's first
PIECE_MIN, PIECE_MOST = 4, 200  # signs of a piece, and those of them that are looked for
LINE_CHARS, BESIDE_CHARS = 300, 120  # of a line as the page shows it, and on each side of the piece where the line is longer
_ENDS = (CUT_LINE, data_close(EXCERPTS_DATA), texts.ALSO_FOUND.partition("{")[0])  # nothing below belongs to the passage above


class Source(NamedTuple):
    """A text in which a piece may stand."""

    name: str  # for the user
    text: str
    packed: str  # the same without blanks, line ends and capitals
    manual: bool


def _source(name: str, lines: Iterable[str], manual: bool = False) -> Source:
    text = "\n".join(lines)
    return Source(name, text, _packed(text), manual)


def _packed(text: str) -> str:
    return "".join(text.split()).casefold()


def not_its_own(seen: SourceResult, text: str) -> list[str]:
    """The lines of a read, as the model gets it, that its source did not write: the frame, a count, a note of a connector. They can repeat what
    the model asked for."""
    own = set(seen.own_lines)
    return [line for line in dict.fromkeys(text.split("\n")) if line not in own]


def read_texts(rows: Sequence[Row], users: str) -> Iterator[Source]:
    """The words of the user, then what was read of the site and then of the manuals as the model got it, the newest first. Nothing that Rosetta
    wrote is in it."""
    rows = heard(rows)
    came = {body["tool_call_id"]: body["content"] for body in of(rows, "message") if body["role"] == "tool"}
    came[FIRST] = of(rows[next((at for at, row in enumerate(rows) if row.kind == "start"), 0):], "question")[0]["content"]
    came[""] = "\n".join(body["content"] for body in of(rows, "message") if body["role"] != "assistant")  # looked up for a run, whose words it stands under
    reads = [(body, came.get(body["call"], "").split("\n")) for body in reversed(of(rows, "read")) if body["got"]]
    ours: dict[str, set[str]] = {}  # of each call: one that was made again after a restart has more than one row, and any of them may be the one it got
    for body, _ in reads:
        ours.setdefault(body["call"], set()).update(body.get("ours", ()))
    yield _source(texts.YOUR_WORDS, [users])
    for body, lines in reads:
        if body["source"] != "manuals":
            yield _source(f"{body['what']} ({texts.source_name(body['source'])})",
                          (line for line in lines if line not in ours[body["call"]] and not line.startswith(CUT_LINE) and not is_notice(line)))
    for body, lines in reads:
        if body["source"] == "manuals":
            passages, at = dict[str, list[str]](), ""
            told = None if body["call"] else {*body.get("told", ())}
            for line in lines:
                if told is not None and line not in told and not line.startswith(_ENDS):
                    continue
                at = line if line in body["passages"] else "" if line.startswith(_ENDS) else at
                if at and line != at:
                    passages.setdefault(at, []).append(line)
            yield from (_source(name, text, manual=True) for name, text in passages.items())


def run_texts(rows: Sequence[Row]) -> Iterator[Source]:
    """What the runs that the model saw gave and what the system said of them, the newest first. Only a report may rest on them: a test that rests
    on a run of its program shows nothing."""
    seen = {body["id"] for body in of(rows, "job") if body["shown"]}
    for row in reversed(rows):
        if row.kind == "ran" and row.body["id"] in seen:
            found = evidence_of(row.body["evidence"])
            yield _source(texts.A_TEST_RUN.format(at=f"{datetime.fromtimestamp(row.at, UTC):%Y-%m-%d %H:%M} UTC"), (*found.output, *found.said))


def with_source(places: Sequence[Source], one: Rests) -> Rests:
    """With the whole lines that hold the words which the model named, and where they stand; as it is when they stand nowhere, so no source can be
    made up. Blanks, line ends and capitals do not count, so a piece that was copied badly is found too, but never inside another word."""
    signs, key = "".join(one.text.split())[:PIECE_MOST], _packed(one.text)[:PIECE_MOST]
    begins, ends = (r"(?<!\w)" if re.match(r"\w", signs) else ""), (r"(?!\w)" if re.search(r"\w$", signs) and len(signs) < PIECE_MOST else "")
    looked_for = re.compile(begins + r"\s*".join(map(re.escape, signs)) + ends, re.IGNORECASE)
    for place in places if len(signs) >= PIECE_MIN else ():
        if key in place.packed and (at := looked_for.search(place.text)):
            return replace(one, text=_lines(place, at.start(), at.end()), source=place.name)
    return replace(one, text=_short(" ".join(one.text.split())))


def _lines(place: Source, first: int, last: int) -> str:
    """The whole lines around these signs. Of a manual also the line before and the one after: it breaks its sentences, and says "not" in the other."""
    text = place.text
    begin, end = text.rfind("\n", 0, first) + 1, len(text) if (at := text.find("\n", last)) < 0 else at
    left, right = (begin, end) if end - begin <= LINE_CHARS else (max(begin, first - BESIDE_CHARS), min(end, last + BESIDE_CHARS))
    whole = "..." * (left > begin) + text[left:right] + "..." * (right < end)
    before, after = (next((line for line in lines if line.strip()), "") if place.manual else "" for lines in (
        reversed(text[:begin].split("\n")), text[end:].split("\n")))
    return "\n".join(" ".join(line.split()) for line in ("..." * (len(before) > LINE_CHARS) + before[-LINE_CHARS:], whole, _short(after)) if line)


def _short(text: str) -> str:
    return text if len(text) <= LINE_CHARS else text[:LINE_CHARS] + "..."
