# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The part of a long read that matters, and a fair share of the answer prompt for every read
(ADR-0017, amendment accepted 2026-12-24, "the planner sees and remembers"). Only with
TOOL_RESEARCH_NOTES_ENABLED.

Plain functions with every size as an argument, no state and no model call. `rank_lines` weighs the
lines of a text once, in time linear in its length but for one sort of the lines that match;
`Ranked.part` then chooses, for any size, the start of the text (the end of a CI job log) and the
lines that hold a name, a number, a code or a time looked for, with the lines around them, and
states what it left out. `whole_part` is a read with every line numbered, for a planning prompt.
`fair_shares` divides a budget; `fair_blocks` does both for the answer prompt, where a read that
fits is the block it always was.
Approved bytes (2026-12-24): the four texts below, which stand inside a read's frame."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from math import sqrt
from typing import Final, NamedTuple, Self

from rosetta.agent.prompt_frames import neutralize_frames
from rosetta.agent.source_result import SourceResult
from rosetta.agent.user_message import conservative_tokens
from rosetta.zos_names import names_apart

LINES_LINE: Final = "[lines in all: {total}, not shown: {left}]"
LINES_PARTLY_LINE: Final = "[lines in all: {total}, not shown: {left}, shown in part: {partly}]"
GAP_LINE: Final = "[lines {first} to {last} not shown]"
PIECE_LINE: Final = "[line {number}, characters {first} to {last} of {length}]"

# A longer line is weighed and shown in pieces of this many characters (a record of a search or a
# listing only when it does not fit whole); lines shown on each side of one that matches; the part
# of the room the start of the text takes before any match; names one read lends to the others.
PIECE_CHARS: Final = 400
AROUND: Final = 2
HEAD_PART: Final = 3
NAMES_PER_READ: Final = 5000
# Matches in a row that did not fit after which no further one is tried.
_MISSES_MAX: Final = 64

_TOKEN: Final = re.compile(
    r"(?P<date>\d{4}[-/.]\d\d[-/.]\d\d)(?!\d)T?"
    r"|(?P<time>\d{1,2}([:.])\d\d)(?:\3\d\d)?(?!\d)"
    r"|(?P<word>[\w#$@]+)"
)
_SEPARATORS: Final = re.compile(r"[-/.:]")

# What a match is worth: a name, number, code or time of the question; of the read's own arguments
# and of the notes; one that another read holds too. An ordinary word of the question or of a note
# counts least. Each is divided by the root of the number of lines that hold it.
_ASKED: Final = 6.0
_NAMED: Final = 4.0
_ELSEWHERE: Final = 2.0
_WORD: Final = 1.0
_FIRST: Final = 1000.0


class _Token(NamedTuple):
    key: str
    start: int
    end: int
    name: bool   # a name, number, code or time; else an ordinary word
    digits: bool


def _tokens(text: str) -> Iterator[_Token]:
    for match in _TOKEN.finditer(text):
        start, end = match.span()
        word = match.group("word")
        if word is None:
            kind = "date" if match.group("date") else "time"
            yield _Token(f"{kind} {_SEPARATORS.sub('-', match.group(kind)).zfill(5)}", start, end, True, True)
        elif word.isdigit():
            number = word.lstrip("0")
            if len(number) >= 2:
                yield _Token(number, start, end, len(number) >= 3, True)
        elif len(word) >= 3:
            digits = any(ch.isdigit() for ch in word)
            if digits or word.isupper() or len(word) >= 4:
                yield _Token(word.casefold(), start, end, digits or word.isupper(), digits)


def names_in(text: str, most: int = NAMES_PER_READ) -> frozenset[str]:
    """The names, numbers, codes and times of a read's text that another read may share, the first
    `most` of them; one holding a digit is marked, for it says more."""
    found: set[str] = set()
    for token in _tokens(text):
        if token.name:
            found.add(token.key)
            if len(found) >= most:
                break
    return frozenset(found)


def looked_for(
    question: Iterable[str] = (), arguments: Iterable[str] = (), notes: Iterable[str] = (),
    elsewhere: Iterable[str] = (),
) -> dict[str, float]:
    """What to look for in a read, each with its worth: the texts of the question, the read's own
    arguments, the notes, and names other reads hold (`names_in`)."""
    worth: dict[str, float] = {
        key: _ELSEWHERE if any(ch.isdigit() for ch in key) else _WORD for key in elsewhere}
    for texts, name in ((notes, _NAMED), (arguments, _NAMED), (question, _ASKED)):
        for text in texts:
            for token in _tokens(names_apart(text)):
                worth[token.key] = max(worth.get(token.key, 0.0), name if token.name else _WORD)
    return worth


# Characters of a line, as (line from 1, from character, to character).
type Span = tuple[int, int, int]


class Piece(NamedTuple):
    """Characters `start` to `end` of line `number` (from 1), which is `length` long."""

    number: int
    start: int
    end: int
    length: int
    text: str

    @property
    def whole(self) -> bool:
        return self.start == 0 and self.end == self.length


@dataclass(frozen=True)
class Part:
    """The chosen pieces of a text of `total` lines, in order."""

    pieces: tuple[Piece, ...]
    total: int
    numbered: bool = False

    def spans(self) -> dict[int, tuple[int, int]]:
        """Each line shown, whole or in part, with the first span of it that is shown."""
        spans: dict[int, tuple[int, int]] = {}
        for piece in self.pieces:
            spans.setdefault(piece.number, (piece.start, piece.end))
        return spans

    @property
    def not_shown(self) -> int:
        return self.total - len({piece.number for piece in self.pieces})

    @property
    def complete(self) -> bool:
        """Whether every line is there, whole."""
        return self.not_shown == 0 and all(piece.whole for piece in self.pieces)

    def left_out(self) -> list[tuple[int, int]]:
        """The runs of lines of which nothing is shown, as (first, last)."""
        runs, before = [], 0
        for number in [*(piece.number for piece in self.pieces), self.total + 1]:
            if number > before + 1:
                runs.append((before + 1, number - 1))
            before = number
        return runs

    @property
    def text(self) -> str:
        """The pieces with what is missing stated: nothing is stated when nothing is missing."""
        partly = len({piece.number for piece in self.pieces if not piece.whole})
        lines = [(LINES_PARTLY_LINE if partly else LINES_LINE).format(
            total=self.total, left=self.not_shown, partly=partly)] if partly or self.not_shown else []
        if not self.pieces:
            return "\n".join(lines)
        gaps = {first: last for first, last in self.left_out()}
        before = 0
        for piece in self.pieces:
            if before + 1 in gaps and piece.number != before:
                lines.append(GAP_LINE.format(first=before + 1, last=gaps[before + 1]))
            lines.append(_written(piece, self.numbered))
            before = piece.number
        if before < self.total:
            lines.append(GAP_LINE.format(first=before + 1, last=self.total))
        return "\n".join(lines)


def _written(piece: Piece, numbered: bool) -> str:
    if not piece.whole:
        return PIECE_LINE.format(number=piece.number, first=piece.start + 1, last=piece.end,
                                 length=piece.length) + "\n" + piece.text
    return f"{piece.number}: {piece.text}" if numbered else piece.text


def _joined(pieces: Iterable[Piece]) -> Iterator[Piece]:
    """Pieces of one line that touch, as one."""
    held: Piece | None = None
    for piece in pieces:
        if held is not None and held.number == piece.number and held.end == piece.start:
            held = held._replace(end=piece.end, text=held.text + piece.text)
            continue
        if held is not None:
            yield held
        held = piece
    if held is not None:
        yield held


def _own_lines(total: int, price: Callable[[str], int], pieces: bool) -> tuple[int, int]:
    """The price of the line on what is missing (with `pieces` it can name lines shown in part) and
    of the line at a gap, in a text of `total` lines."""
    return (price((LINES_PARTLY_LINE if pieces else LINES_LINE).format(total=total, left=total, partly=total) + "\n"),
            price(GAP_LINE.format(first=total, last=total) + "\n"))


class Ranked:
    """A text's pieces with the order in which its matches are taken (`rank_lines`): `starts` holds
    where each piece begins, as (line from 0, character); a line's last piece ends with it."""

    def __init__(self, lines: list[str], starts: list[tuple[int, int]], order: list[int],
                 price: Callable[[str], int], numbered: bool, from_end: bool, start_first: bool) -> None:
        self._lines, self._starts, self._order, self.total = lines, starts, order, len(lines)
        self._price, self._numbered, self._from_end = price, numbered, from_end
        self._summary, self._gap = _own_lines(self.total, price, len(starts) > len(lines))
        self._start_first = start_first

    def _piece(self, at: int) -> Piece:
        line, start = self._starts[at]
        text = self._lines[line]
        following = self._starts[at + 1] if at + 1 < len(self._starts) else (line + 1, 0)
        end = following[1] if following[0] == line else len(text)
        return Piece(line + 1, start, end, len(text), text[start:end])

    def _cost(self, group: Sequence[int], chosen: Collection[int]) -> int:
        """What taking `group`, neighbours in the text, adds: a piece that continues the one before it
        needs no line of its own about its place, and lines beside chosen ones, or at an end of the
        text, open no further gap (`part` has set one aside)."""
        cost = 0
        for at in group:
            piece = self._piece(at)
            joined = piece.start > 0 and (at - 1 in chosen or at - 1 in group)
            cost += self._price((piece.text if joined else _written(piece, self._numbered)) + "\n")
        beside = any(near in chosen or near in (-1, len(self._starts)) for at in group for near in (at - 1, at + 1))
        return cost if beside else cost + self._gap

    def part(self, limit: int) -> Part:
        """The part that costs at most `limit`, its own lines about what is missing included; no
        line at all when not even one fits."""
        left = limit - self._summary - self._gap
        chosen: set[int] = set()
        count = len(self._starts)
        head = iter(range(count - 1, -1, -1) if self._from_end else range(count))
        waiting = next(head, None)

        def start(room: int) -> None:
            nonlocal left, waiting
            while waiting is not None:
                if waiting not in chosen:
                    cost = self._cost((waiting,), chosen)
                    if cost > room:
                        return
                    chosen.add(waiting)
                    room -= cost
                    left -= cost
                waiting = next(head, None)

        if not self._order or self._start_first:
            start(left // HEAD_PART if self._order else left)
        misses = 0
        for at in self._order:
            if misses >= _MISSES_MAX or left <= 0:
                break
            if at in chosen:
                continue
            around = [near for near in range(max(0, at - AROUND), min(count, at + AROUND + 1))
                      if near not in chosen]
            for group in (around, [at]):
                cost = self._cost(group, chosen)
                if cost <= left:
                    chosen.update(group)
                    left -= cost
                    misses = 0
                    break
            else:
                misses += 1
        start(left)
        return Part(tuple(_joined(map(self._piece, sorted(chosen)))), self.total, self._numbered)


def split_lines(text: str) -> list[str]:
    """The lines of a read's text; a line end at its end opens no further line."""
    lines = text.split("\n")
    if len(lines) > 1 and not lines[-1]:
        lines.pop()
    return lines


def rank_lines(
    text: str, worth: Mapping[str, float], *, price: Callable[[str], int] = len, numbered: bool = False,
    from_end: bool = False, whole: Callable[[int, str], bool] = lambda number, line: len(line) <= PIECE_CHARS,
    piece_chars: int = PIECE_CHARS, first: Collection[Span] = (), start_first: bool = True,
) -> Ranked:
    """Weigh the lines of `text` by what of `worth` (`looked_for`) each holds. A line that
    `whole` (its number, the line) does not take whole is taken in pieces of `piece_chars`. `first` are
    spans taken before any match; with `start_first` the start of the text has a part of the room
    before the matches."""
    lines = split_lines(text)
    starts: list[tuple[int, int]] = []
    held: list[tuple[int, str]] = []   # (piece, what it holds), once each
    holding: Counter[str] = Counter()
    score: dict[int, float] = {}
    before: dict[int, list[Span]] = {}
    for span in first:
        before.setdefault(span[0], []).append(span)
    for number, line in enumerate(lines):
        base, length = len(starts), len(line)
        if whole(number + 1, line):
            size = max(1, length)
            starts.append((number, 0))
        else:
            size = piece_chars
            starts.extend((number, start) for start in range(0, length, size))
        for _, begin, stop in before.get(number + 1, ()):
            for at in range(base + min(begin, max(0, length - 1)) // size,
                            base + max(0, min(stop, length) - 1) // size + 1):
                score[at] = _FIRST
        if not worth or not line:
            continue
        seen: set[tuple[int, str]] = set()
        for key, start, end, _, _ in _tokens(line):
            if key in worth:
                # A name cut between two pieces is in both.
                for at in (base + start // size, base + (end - 1) // size):
                    if (at, key) not in seen:
                        seen.add((at, key))
                        held.append((at, key))
                        holding[key] += 1
    each = {key: worth[key] / sqrt(count) for key, count in holding.items()}
    for at, key in held:
        score[at] = score.get(at, 0.0) + each[key]
    # Best first; equal ones stay in the order of the text.
    order = sorted(sorted(score), key=score.__getitem__, reverse=True)
    return Ranked(lines, starts, order, price, numbered, from_end, start_first)


def rank_read(
    read: SourceResult, worth: Mapping[str, float], *, limit: int, price: Callable[[str], int] = len,
    numbered: bool = False, first: Collection[Span] = (),
) -> Ranked:
    """`rank_lines` for one read, by its source's own rules: of a search or a listing the fixed
    lines around its records are taken first, then the records that match, and a record is cut only
    when it does not fit `limit` with those lines; a CI job log is read from its end."""
    records = read.records
    if not records:
        return rank_lines(read.body, worth, price=price, numbered=numbered, from_end=read.keeps_end, first=first)
    lines = split_lines(read.body)

    def cost(number: int, line: str) -> int:
        return price(_written(Piece(number, 0, len(line), len(line), line), numbered) + "\n")

    fixed = [(number, line) for number, line in enumerate(lines, 1) if number not in records]
    summary, gap = _own_lines(len(lines), price, False)
    room = limit - summary - gap - sum(cost(number, line) for number, line in fixed)

    def fits(number: int, line: str) -> bool:
        # Records before it and after it: a second gap.
        between = records.start < number < records.stop - 1
        return number not in records or cost(number, line) + (gap if between else 0) <= room

    return rank_lines(read.body, worth, price=price, numbered=numbered, whole=fits, start_first=False,
                      first=[*((number, 0, len(line)) for number, line in fixed), *first])


def whole_part(read: SourceResult) -> Part:
    """Every line of `read`, whole and after its number."""
    lines = split_lines(read.body)
    return Part(tuple(Piece(number, 0, len(line), len(line), line) for number, line in enumerate(lines, 1)),
                len(lines), numbered=True)


def relevant_part(
    read: SourceResult, worth: Mapping[str, float], limit: int, *, numbered: bool = True,
    price: Callable[[str], int] = len,
) -> Part:
    """The part of `read` that matters, in at most `limit` characters (or what `price` counts):
    its lines with their numbers in `read.body`, and what was left out (`Part.left_out`)."""
    return rank_read(read, worth, limit=limit, price=price, numbered=numbered).part(limit)


def source_line(read: SourceResult, number: int) -> str | None:
    """Line `number` (from 1) of a read as its source gave it; None outside the text, and for a
    line that the agent, the bridge or a gateway wrote."""
    lines = split_lines(read.body) if read.has_content else []
    if not 1 <= number <= len(lines):
        return None
    line = lines[number - 1]
    start = sum(len(before) + 1 for before in lines[: number - 1])
    return line if read.own_line(number, line, start) else None


# What the bridge and the gateways write for a secret. A private key of many lines is one of these.
REDACTED: Final = "[REDACTED]"


def source_place(read: SourceResult, number: int) -> tuple[int, bool]:
    """Line `number` of a read's text counted among the lines its source gave, and whether something may
    be missing before it. A bridge or gateway states how many bytes it left out, never how many lines,
    so after a gap, in a text of which only the end was read and after a redaction the count is not the
    line's number at the source."""
    if number in read.records:
        return number - read.records.start + 1, read.outcome != "complete"
    if 1 <= number <= len(lines := split_lines(read.body)) and (stated := read.number_at_source(lines[number - 1])):
        return stated, False
    count, start, missing = 0, 0, False
    for at, line in enumerate(split_lines(read.body), 1):
        own = read.own_line(at, line, start)
        count += own
        missing |= not own
        if at == number:
            break
        missing |= REDACTED in line
        start += len(line) + 1
    return max(1, count), missing


def fair_shares(needs: Sequence[int], total: int, floors: Sequence[int] | None = None) -> list[int]:
    """`total` divided over `needs`: every one gets the same share, one that needs less gives the
    rest to the others, and none gets less than its floor (0 when not given) or more than its need."""
    least = [min(need, floor) for need, floor in zip(needs, floors or [0] * len(needs), strict=True)]

    def at(level: int) -> list[int]:
        return [min(need, max(floor, level)) for need, floor in zip(needs, least, strict=True)]

    low, high = 0, max(needs, default=0)
    while low < high:
        middle = (low + high + 1) // 2
        if sum(at(middle)) <= total:
            low = middle
        else:
            high = middle - 1
    return at(low)


def _omitted(read: SourceResult, part: Part) -> int:
    """The characters cut, as the ledger counts them: 0 only when every line is there, whole. Of a
    list of records, those after as many records as are shown whole: a piece of one is not one."""
    if part.complete:
        return 0
    records = read.records
    if records:
        shown = sum(piece.whole and piece.number in records for piece in part.pieces)
        return max(1, len(read.body) - len("\n".join(split_lines(read.body)[: records.start - 1 + shown])))
    omitted = len(read.body) - sum(
        piece.end - piece.start + (piece.end == piece.length) for piece in part.pieces)
    if omitted < len(read.body) and not read.brought_text(omitted) and any(
            piece.text.strip() for piece in part.pieces):
        # The ledger judges a cut text by its start (a log's by its end), which here is blank
        # while a line further on is shown.
        return 1
    return max(1, omitted)


def _inert_tokens(text: str) -> int:
    return conservative_tokens(neutralize_frames(text))


def _cut_block(
    read: SourceResult, worth: Mapping[str, float], budget: int, first: Collection[Span],
) -> tuple[str, int]:
    """The read's block within `budget` tokens, priced as the prompt carries it (neutralised)."""
    size = budget - conservative_tokens(read.cut_block("", 1)) - conservative_tokens(read.lead)
    # Whether a record fits is asked of the text the prompt carries; the lines of a long text are
    # priced as they are and the whole is measured below.
    ranked = rank_read(read, worth, limit=size, first=first,
                       price=_inert_tokens if read.records else conservative_tokens)
    while True:
        part = ranked.part(max(0, size))
        omitted = _omitted(read, part)
        block = read.cut_block(neutralize_frames(read.lead + part.text), omitted)
        over = conservative_tokens(block) - budget
        if over <= 0 or not part.pieces:
            return block, omitted
        size = min(size - over, size * 9 // 10)


def fair_blocks(
    reads: Sequence[SourceResult], budget: int, *, question: Sequence[str] = (),
    noted: Mapping[int, Collection[Span]] | None = None,
) -> list[tuple[str, int]]:
    """Each read's block for the answer prompt and the characters cut from it, all of them within
    `budget` tokens (or, where the budget is below that, each at its smallest: its header and how
    many lines it has). A read that fits its share is the block it always was. `noted` are, per
    place in `reads`, the spans of its lines kept before any other."""
    whole = [read.prompt_block(max(1, conservative_tokens(read.body) * 40)) for read in reads]
    needs = [conservative_tokens(block) for block, _ in whole]
    floors = [
        conservative_tokens(read.cut_block(
            neutralize_frames(read.lead + Part((), len(split_lines(read.body))).text), len(read.body)))
        if read.cuttable else need for read, need in zip(reads, needs, strict=True)]
    # What a tool of the site computed has the room that the reads leave (ADR-0036).
    computed = [read.source == "site" for read in reads]
    shares = fair_shares([0 if theirs else need for need, theirs in zip(needs, computed, strict=True)],
                         budget - sum(floor for floor, theirs in zip(floors, computed, strict=True) if theirs), floors)
    if any(computed):
        shares = [ours or theirs for ours, theirs in zip(shares, fair_shares(
            [need if theirs else 0 for need, theirs in zip(needs, computed, strict=True)], budget - sum(shares), floors), strict=True)]
    names = [names_in(read.body) for read in reads]
    everywhere = Counter(name for held in names for name in held)
    blocks: list[tuple[str, int]] = []
    for at, (read, share) in enumerate(zip(reads, shares, strict=True)):
        if share >= needs[at]:
            blocks.append(whole[at])
            continue
        worth = looked_for(question, (read.target,), (), others(everywhere, names[at]))
        blocks.append(_cut_block(read, worth, share, (noted or {}).get(at, ())))
    return blocks


def others(everywhere: Mapping[str, int], own: Collection[str]) -> list[str]:
    """The names that a read other than the one holding `own` holds."""
    return [name for name, count in everywhere.items() if count > (name in own)]


class TurnReads(tuple[SourceResult, ...]):
    """The reads of a turn whose answer prompt shares its room fairly, with the places the
    planner noted, by place in the turn. Places only: none of the planner's words."""

    noted: Mapping[int, frozenset[Span]]

    def __new__(cls, reads: Iterable[SourceResult], noted: Mapping[int, frozenset[Span]]) -> Self:
        made = super().__new__(cls, reads)
        made.noted = noted
        return made

    def blocks(
        self, today: Sequence[tuple[str, int]], question: Sequence[str], room: int = 0,
    ) -> list[tuple[str, int]]:
        """`today`, the block and the characters cut of each read that brought text, in order, with
        the `room` in tokens they were cut to, or what they take of it, shared fairly (`fair_blocks`).
        As they are where that would take more, or in so little room that a read which shows text
        would show none: no answer is lost to it."""
        kept = [(at, read) for at, read in enumerate(self) if read.has_content]
        # In very little room the frames alone take more than the room.
        budget = max(room, sum(conservative_tokens(block) for block, _ in today))
        fair = fair_blocks([read for _, read in kept], budget, question=question,
                           noted={place: self.noted.get(at, frozenset()) for place, (at, _) in enumerate(kept)})
        lost = any(read.brought_text(before) and not read.brought_text(after)
                   for (_, read), (_, before), (_, after) in zip(kept, today, fair, strict=True))
        return list(today) if lost or sum(conservative_tokens(block) for block, _ in fair) > budget else fair
