# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""One round of an investigation as data: the causes, the reads, the notes and the checks that decide
the verdict's word. No model call, no read and no wiring; `investigation_log` writes and reads the
log that carries a round to the next. Every word is in `investigation_texts`.

What holds by construction:

- The model names a read and a line NUMBER; the line itself is copied here from the read's text
  (`LineOf`). A note without such a line does not exist.
- `Investigation.finding` counts only reads and notes of this round. What a log carried is of other
  types (`Pointer`, `ReadBefore`) that it never looks at, and a cause's `dropped` counts there only
  when it was said in this round. An edited or forged log can change what is asked and read next and
  how a cause is worded, never the verdict's word.
- A test of a cause is written down with the read's plan, so before its text is known, and holds for
  the wording the cause had then: a cause reworded afterwards is not tested by it.

What it does not show: that a test was a good one, or that a line means what the model says."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, NamedTuple, Protocol

from rosetta.agent.answer_tools import SOURCE_TOOLS, Action, _reject_duplicate_keys
from rosetta.agent.gitlab_tool import GitLabObservation
from rosetta.agent.investigation_texts import (
    FAULT_CAUSE,
    FAULT_NO_READ,
    FAULT_NOTE,
    FAULT_NOTES_MANY,
    FAULT_READ,
    FAULT_READ_AGAIN,
    FAULT_READ_REFUSED,
    FAULT_READS_MANY,
    FAULT_REPLY,
    LINE,
    LINE_IN_PART,
    NOT_SUPPORTED_BECAUSE,
    OTHER_CAUSE,
    REASONS,
    SUPPORTED_MEANS,
    VERDICT_LINES,
    Reason,
    Verdict,
)
from rosetta.agent.live_state import exact_dataset_name
from rosetta.agent.prompt_frames import neutralize_frames
from rosetta.agent.read_parts import source_place
from rosetta.agent.source_result import SourceResult
from rosetta.agent.splunk_tool import shown_target
from rosetta.zos_lines import data_set_of
from rosetta.zos_names import split_system

OTHER: Final = "Z"
LETTERS: Final = "ABCDEFGHIJKLMNOPQRSTUVWXY"
MAX_OPEN_CAUSES: Final = 6
MAX_NOTES_PER_STEP: Final = 9
MAX_READS_PER_STEP: Final = 3
MAX_CLAIMS: Final = 6
MAX_UNREAD: Final = 200
SHORT_CHARS: Final = 160
QUESTION_CHARS: Final = 2000
# Two sources may keep different clocks. Local time and UTC are at most this far apart.
CLOCKS_APART: Final = timedelta(hours=14)

type Side = Literal["for", "against"]
SIDES: Final[tuple[Side, ...]] = ("for", "against")
# (tool, canonical target) of a read that may be made, else the refusal's fixed word
# (`answer_tools.validated_target` with the request's catalogue).
type Validate = Callable[[Action], tuple[str, str] | str]


class LineOf(Protocol):
    """Line `number` (from 1) of a read as its source gave it; None outside the text and for a line
    the agent, the bridge or a gateway wrote."""

    def __call__(self, read: SourceResult, number: int, /) -> str | None: ...


class MapEntry(Protocol):
    """One name of the map a followed member gives (`follow.Entry`): the exact name, what became of
    it, and the target and line where it stands first."""

    @property
    def name(self) -> str: ...
    @property
    def state(self) -> str: ...
    @property
    def found_in(self) -> str: ...
    @property
    def line(self) -> int: ...


def one_line(text: str, limit: int = SHORT_CHARS) -> str:
    """Text of the model or the user as one plain line of at most `limit` characters, with no control,
    format or unassigned character and no delimiter of a prompt frame. Taken twice it is the same."""
    spaced = "".join(" " if ch.isspace() else ch for ch in text)
    kept = "".join(ch for ch in spaced if not unicodedata.category(ch).startswith("C"))
    flat = neutralize_frames(" ".join(kept.split()))
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def name_before(tool: str, target: str) -> str:
    """A read's name as it may be shown before its result, by the rule of the answer's ledger: a z/OS
    target without the texts looked for in it, a search without its parameter values, and "" for every other source, whose target is the
    model's own text until the source has answered."""
    source = SOURCE_TOOLS.get(tool)
    return data_set_of(target) if source == "zos" else shown_target(target) if source == "splunk" else ""


def name_after(observation: SourceResult) -> str:
    """The name of a read that had none before its result: what the ledger shows of a GitLab read
    that brought text, "" for one that brought none."""
    return observation.shown_target or "" if isinstance(observation, GitLabObservation) else ""


class Place(NamedTuple):
    """Where a line stands, as the user and the next round are told: its number at the source or, with
    `in_part`, its count among the lines that were read."""

    line: int
    in_part: bool = False

    @property
    def words(self) -> str:
        return (LINE_IN_PART if self.in_part else LINE).format(number=self.line)


@dataclass(frozen=True, slots=True)
class Cause:
    text: str
    expect: str = ""
    dropped: str = ""  # why it is no longer looked at; "" while it is open
    carried: bool = False  # from a log, not yet named in this round


class Test(NamedTuple):
    """What a read's text would rule out, said before the read, and the cause's wording then."""

    cause: str
    rules_out: str


@dataclass(frozen=True, slots=True)
class Planned:
    tool: str
    target: str
    tests: Mapping[str, Test] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Read:
    planned: Planned
    observation: SourceResult
    name: str  # as the log and the report show it (`name_before`, `name_after`); "" for none
    step: int
    number: int  # among the reads and the searches of this round
    named_in: tuple[int, Place] | None = None  # (read, where) of this round


@dataclass(frozen=True, slots=True)
class Search:
    """A search of the manuals. It takes a number among the reads and is none: what it brings says how
    z/OS works, never what happened, so no note can stand on it."""

    number: int
    passages: int | None  # None: it gave no answer


@dataclass(frozen=True, slots=True)
class Note:
    read: int
    line: int  # of the read's text as the model is shown it; `Investigation.at` says where it stands
    text: str  # copied here from the read
    letter: str
    side: Side
    why: str
    step: int


@dataclass(frozen=True, slots=True)
class ReadBefore:
    """A read an earlier round's log states."""

    tool: str
    name: str
    outcome: str


@dataclass(frozen=True, slots=True)
class Pointer:
    """A note an earlier round's log states: where to look again, never evidence. The line may be
    another one today, so it counts once the model has noted it again from a text read now."""

    side: Side
    letter: str
    name: str
    at: Place
    why: str


@dataclass(frozen=True, slots=True)
class Unread:
    """A name a text holds that was not read; `read`, and `line` of its text, are None when an earlier
    round found it."""

    name: str
    found_in: str
    at: Place
    read: int | None = None
    line: int | None = None


@dataclass(frozen=True, slots=True)
class Taken:
    """What one reply brought. Not `usable`: ask once more (notes and causes it held are kept)."""

    usable: bool
    done: bool = False
    reads: tuple[Planned, ...] = ()
    notes: tuple[Note, ...] = ()
    causes: tuple[str, ...] = ()  # the letters whose log line changed
    faults: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Claim:
    text: str
    notes: tuple[int, ...]  # numbers of this round's notes
    # Excerpts of the manuals that explain it. They decide nothing.
    passages: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class Finding:
    verdict: Verdict
    letter: str | None
    reasons: tuple[Reason, ...] = ()
    claims: tuple[Claim, ...] = ()


def _json_object(content: str) -> dict[str, Any] | None:
    try:
        reply = json.loads(content, object_pairs_hook=_reject_duplicate_keys)
    except (ValueError, RecursionError):
        return None
    return reply if isinstance(reply, dict) else None


def _items(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: object) -> str:
    return one_line(value) if isinstance(value, str) else ""


def _unique(faults: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(faults))


@dataclass
class Investigation:
    question: str
    round: int = 1
    causes: dict[str, Cause] = field(default_factory=lambda: {OTHER: Cause(OTHER_CAUSE)})
    reads: list[Read] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)
    searches: list[Search] = field(default_factory=list)
    unread: dict[str, Unread] = field(default_factory=dict)
    step: int = 0
    # Reads the model was shown only a part of: like a cut read, never a test.
    shown_in_part: set[int] = field(default_factory=set)
    # What the log of the rounds before says (`investigation_log.read_log`).
    read_before: tuple[ReadBefore, ...] = ()
    noted_before: tuple[Pointer, ...] = ()
    round_before_noted: bool = True  # whether the round before brought a note of its own

    def __post_init__(self) -> None:
        self.question = one_line(self.question, QUESTION_CHARS)

    def tally(self, letter: str) -> tuple[int, int]:
        """This round's lines for and against a cause."""
        mine = [note.side for note in self.notes if note.letter == letter]
        return mine.count("for"), mine.count("against")

    def add_read(
        self, planned: Planned, observation: SourceResult, *, named_in: tuple[int, Place] | None = None,
    ) -> int:
        """Take a made read in; its number in this round. Its name is no longer one not read."""
        name, number = name_before(planned.tool, planned.target) or name_after(observation), self.next_number
        self.reads.append(Read(planned, observation, name, self.step, number, named_in))
        self.unread.pop(planned.target, None)
        return number

    def add_search(self, passages: int | None) -> int:
        self.searches.append(Search(self.next_number, passages))
        return self.searches[-1].number

    @property
    def next_number(self) -> int:
        return len(self.reads) + len(self.searches) + 1

    def read_of(self, number: object) -> Read | None:
        """The read with this number; None for a search, another number or no number."""
        return next((read for read in self.reads if type(number) is int and read.number == number), None)

    def at(self, read: int, line: int) -> Place:
        """Where line `line` of the text of this round's read `read` stands."""
        made = self.read_of(read)
        assert made is not None
        return Place(*source_place(made.observation, line))

    def place(self, found_in: str, line: int) -> tuple[int, Place] | None:
        """A line of a target as (read, where it stands) of this round, None when it was not read in it."""
        return next(((read.number, self.at(read.number, line)) for read in self.reads if read.planned.target == found_in), None)

    def not_reached(self, entries: Iterable[MapEntry]) -> tuple[Unread, ...]:
        """Remember the names of a map that stand in a text of this round and were not read, not even
        without success; the new ones. Of a full list the count in the log is a lower bound."""
        new: list[Unread] = []
        made = {read.planned.target for read in self.reads}
        for entry in entries:
            place = self.place(entry.found_in, entry.line)
            read = None if place is None else self.read_of(place[0])
            if (entry.state == "not_reached" and place is not None and read is not None and exact_dataset_name(split_system(entry.name)[1])
                    and entry.name not in self.unread and entry.name not in made and len(self.unread) < MAX_UNREAD):
                new.append(Unread(entry.name, read.name, place[1], read.number, entry.line))
                self.unread[entry.name] = new[-1]
        return tuple(new)

    # --- one reply of a step ---

    def take(self, content: str, line_of: LineOf, validate: Validate, *,
             again: Callable[[tuple[str, str]], bool] = lambda read: False) -> Taken:
        """Take one reply in. A bad cause, note or read costs itself alone. `again` says which read
        may be asked for although it was made (one with the members it uses)."""
        self.step += 1
        reply = _json_object(content)
        if reply is None or not set(reply) <= {"causes", "notes", "next"} or "next" not in reply:
            return Taken(False, faults=(FAULT_REPLY,))
        faults: list[str] = []
        causes = tuple(dict.fromkeys(
            letter for raw in _items(reply.get("causes")) if (letter := self._cause(raw, faults))))
        given = _items(reply.get("notes"))
        if len(given) > MAX_NOTES_PER_STEP:
            faults.append(FAULT_NOTES_MANY.format(most=MAX_NOTES_PER_STEP))
        notes = tuple(note for raw in given[:MAX_NOTES_PER_STEP]
                      if (note := self._note(raw, line_of, faults)) is not None)
        if reply["next"] == "report":
            return Taken(True, True, (), notes, causes, _unique(faults))
        reads = self._reads(_items(reply["next"]), validate, again, faults)
        if not reads:
            faults.append(FAULT_NO_READ)
        return Taken(bool(reads), False, reads, notes, causes, _unique(faults))

    def _cause(self, raw: object, faults: list[str]) -> str:
        """The letter whose line of the log changed, "" for none."""
        given = raw if isinstance(raw, dict) else {}
        letter, text, dropped = given.get("id"), _text(given.get("text")), _text(given.get("dropped"))
        open_now = sum(not cause.dropped and not cause.carried and other not in (letter, OTHER)
                       for other, cause in self.causes.items())
        if (not isinstance(letter, str) or len(letter) != 1 or letter not in LETTERS or not text
                or (not dropped and open_now >= MAX_OPEN_CAUSES)):
            faults.append(FAULT_CAUSE.format(most=MAX_OPEN_CAUSES))
            return ""
        old = self.causes.get(letter)
        self.causes[letter] = Cause(text, _text(given.get("expect")) or (old.expect if old else ""), dropped)
        return "" if old is not None and (old.text, old.dropped) == (text, dropped) else letter

    def _note(self, raw: object, line_of: LineOf, faults: list[str]) -> Note | None:
        given = raw if isinstance(raw, dict) else {}
        read, line, letter = self.read_of(given.get("read")), given.get("line"), given.get("cause")
        side = next((side for side in SIDES if given.get("says") == side), None)
        text = None
        if read is not None and type(line) is int and line >= 1:
            text = line_of(read.observation, line)
        if (read is None or text is None or not text.strip() or side is None or not isinstance(letter, str)
                or letter not in self.causes):
            faults.append(FAULT_NOTE)
            return None
        assert type(line) is int
        if any((n.read, n.line, n.letter, n.side) == (read.number, line, letter, side) for n in self.notes):
            return None  # said before: one line counts once
        note = Note(read.number, line, text, letter, side, _text(given.get("why")), self.step)
        self.notes.append(note)
        return note

    def _reads(self, given: list[Any], validate: Validate, again: Callable[[tuple[str, str]], bool],
               faults: list[str]) -> tuple[Planned, ...]:
        if len(given) > MAX_READS_PER_STEP:
            faults.append(FAULT_READS_MANY.format(most=MAX_READS_PER_STEP))
        made = {(read.planned.tool, read.planned.target) for read in self.reads}
        planned: list[Planned] = []
        for raw in given[:MAX_READS_PER_STEP]:
            if (not isinstance(raw, dict) or not {"tool", "args"} <= set(raw) <= {"tool", "args", "rules_out"}
                    or not isinstance(raw["tool"], str) or not isinstance(raw["args"], dict)):
                faults.append(FAULT_READ)
                continue
            checked = validate(Action("tool", tool=raw["tool"], args=raw["args"]))
            if isinstance(checked, str):
                faults.append(FAULT_READ_REFUSED.format(why=checked.replace("_", " ")))
            elif checked in made and not (again(checked) and checked not in [(p.tool, p.target) for p in planned]):
                faults.append(FAULT_READ_AGAIN)
            else:
                made.add(checked)
                said = raw.get("rules_out")
                planned.append(Planned(*checked, {
                    letter: Test(self.causes[letter].text, what)
                    for letter, value in (said.items() if isinstance(said, dict) else ())
                    if letter in self.causes and letter != OTHER and (what := _text(value))}))
        return tuple(planned)

    # --- the verdict ---

    def finding(self, content: str, passages: Collection[int] = ()) -> Finding | None:
        """The verdict's word, decided here from this round's reads and notes; None for a reply that
        cannot be used. The model names the cause, its statements and two notes, and no word.
        `passages` are the numbers of the manual excerpts it was shown; they never change the word."""
        reply = _json_object(content)
        letter = None if reply is None else reply.get("cause")
        if reply is None or not isinstance(letter, str):
            return None
        claims, without_line = self._claims(_items(reply.get("claims")), passages)
        cause = self.causes.get(letter)
        if letter == OTHER or cause is None or (cause.dropped and not cause.carried):
            return Finding("not_found", None)
        speak_for, against = self.tally(letter)
        if not speak_for or against >= speak_for:
            return Finding("not_found", letter, ("line_against",) if against else ())
        order = self._order(letter, reply.get("cause_note"), reply.get("failure_note"))
        if order == "began_after":
            return Finding("not_found", letter, (order,))
        gaps: list[Reason] = []
        if without_line or not claims:
            gaps.append("statement_without_line")
        if against:
            gaps.append("line_against")
        if not self._tested(letter, cause.text):
            gaps.append("no_test")
        # A cause the model dropped still counts: dropping it is no line against it.
        if any(other != letter and tally[0] and not tally[1]
               for other in self.causes for tally in [self.tally(other)]):
            gaps.append("other_fits")
        if order is not None:
            gaps.append(order)
        return Finding("likely" if gaps else "supported", letter, tuple(gaps), claims)

    def _claims(self, given: list[Any], passages: Collection[int]) -> tuple[tuple[Claim, ...], bool]:
        """The statements, and whether one points at no line or at a note that does not exist."""
        claims: list[Claim] = []
        without_line = False
        for raw in given[:MAX_CLAIMS]:
            text = _text(raw.get("text")) if isinstance(raw, dict) else ""
            if not text:
                continue
            named = _items(raw.get("notes"))
            known = tuple(dict.fromkeys(n for n in named if type(n) is int and 1 <= n <= len(self.notes)))
            without_line |= not named or any(n not in known or type(n) is not int for n in named)
            claims.append(Claim(text, known, tuple(dict.fromkeys(
                n for n in _items(raw.get("passages")) if type(n) is int and n in passages))))
        return tuple(claims), without_line

    def _tested(self, letter: str, wording: str) -> bool:
        """A read said beforehand what would rule this cause out, came whole, was shown whole, and a
        line of it was then noted for the cause."""
        return any(
            (test := read.planned.tests.get(letter)) is not None and test.cause == wording
            and read.observation.shortfall() is None and read.number not in self.shown_in_part
            and any((n.read, n.letter, n.side) == (read.number, letter, "for") for n in self.notes)
            for read in self.reads)

    def _order(
        self, letter: str, cause_note: object, failure_note: object
    ) -> Literal["order_unchecked", "began_after"] | None:
        """Whether the cause's line is dated after the failure's; None when it is not."""
        if (type(cause_note) is not int or type(failure_note) is not int or cause_note == failure_note
                or not all(1 <= n <= len(self.notes) for n in (cause_note, failure_note))):
            return "order_unchecked"
        cause, failure = self.notes[cause_note - 1], self.notes[failure_note - 1]
        began, failed = dated(cause.text), dated(failure.text)
        if (cause.letter, cause.side) != (letter, "for") or began is None or failed is None:
            return "order_unchecked"
        sources = {read.observation.source for note in (cause, failure) if (read := self.read_of(note.read))}
        same_clock = len(sources) == 1 and began.zones == failed.zones and len(began.zones) == 1
        apart = timedelta(0) if same_clock else CLOCKS_APART
        if began.first - failed.last > apart:
            return "began_after"
        ahead = failed.first - began.last
        return None if ahead > apart or (same_clock and ahead == apart) else "order_unchecked"


_DATED: Final = re.compile(
    r"(?<![0-9])([0-9]{4})([-/])([0-9]{2})\2([0-9]{2})[ T]([0-9]{2})([:.])([0-9]{2})(?:\6([0-9]{2}))?(?![0-9])"
    r"(?:[.,][0-9]+)?(Z|[+-][0-9]{2}:?[0-9]{2})?")


class Dated(NamedTuple):
    """The span of the times a line states; a time without seconds is its whole minute."""

    first: datetime
    last: datetime
    zones: frozenset[str]


def dated(text: str) -> Dated | None:
    """Every full date and time of a line, None when it holds none. A line with several states a
    span, so an order that depends on which one is meant is not decided."""
    firsts, lasts, zones = [], [], set()
    for found in _DATED.finditer(text):
        year, _, month, day, hour, _, minute, second, zone = found.groups()
        try:
            # UTC in name only: the zone a line states is kept beside its time.
            at = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second or 0), tzinfo=UTC)
        except ValueError:  # not a date
            continue
        firsts.append(at)
        lasts.append(at if second else at.replace(second=59))
        zones.add(zone or "")
    return Dated(min(firsts), max(lasts), frozenset(zones)) if firsts else None


def verdict_lines(state: Investigation, found: Finding, shown: Callable[[str], str]) -> str:
    """The first line of the report and, under it, what the word means or what is missing. `shown`
    makes the cause's text safe for the chat (`investigation_log.shown`)."""
    cause = "" if found.letter is None else shown(state.causes[found.letter].text)
    lines = [VERDICT_LINES[found.verdict].format(cause=cause)]
    if found.verdict == "supported":
        lines.append(SUPPORTED_MEANS)
    elif reasons := [REASONS[reason].format(letter=found.letter) for reason in found.reasons if reason in REASONS]:
        lines.append(NOT_SUPPORTED_BECAUSE.format(reasons="; ".join(reasons)))
    return "\n\n".join(lines)


def carried(cause: Cause) -> Cause:
    """A cause as the next round starts with it."""
    return replace(cause, expect="", carried=True)
