# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The complete text of a compiled program on its way from the connector to the reader of an answer (ADR-0030, 0031, 0034). It stands
beside what the model gets of the read and never in it: the agent takes it out of the read and puts it beside its answer. One that is longer
than an answer holds comes in parts. Where a part ends is said by its `Place`, which the next request brings back: nothing is kept."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Final, Literal, Self

ARGUMENT: Final = "complete"  # of a request, and of the connector's answer
YES: Final = "yes"
CHARS_MAX: Final = 400_000  # of one text, and of all under one answer
NO_ROOM: Final = "It is not shown: the complete texts under one answer have {most:,} characters together, and those before it leave no room. Ask for it alone."
PROGRAM, SECTION, C_ALL, C_ONE, CLASS, NAMED, METHOD = "pqcfjkm"  # what a request goes on with: all of a program, one section, all its C, ...
_PLACE: Final = r"[1-9][0-9]{0,3}-[pqcfjkm][0-9A-F]{1,8}\.[0-9A-F]{1,8}-[0-9a-f]{8}"
_READ: Final = re.compile(r"([0-9]+)-([a-z])([0-9A-F]+)\.([0-9A-F]+)-([0-9a-f]+)", re.IGNORECASE)
_PART: Final = re.compile(r"part [1-9][0-9]{0,3}(?: of (?:about )?[1-9][0-9]{0,5})?")


@dataclass(frozen=True, slots=True)
class Place:
    """Where a text begins: `part`, counted from 1; `kind`, what is asked for; `unit`, its section, function or method; `at`, the character of
    that one's text; `mark`, of the bytes that the text was made from. Without a kind the beginning of what the request names."""

    part: int = 1
    kind: str = ""
    unit: int = 0
    at: int = 0
    mark: str = ""

    def __str__(self) -> str:
        return f"{self.part}-{self.kind}{self.unit:X}.{self.at:X}-{self.mark}" if self.kind else YES


START: Final = Place()


def wanted(given: object) -> Place | Literal[False] | None:
    """From where on the complete text is asked for, False for not at all; None for a value that says neither. A model writes yes in more
    than one way."""
    said = given.strip() if isinstance(given, str) else given
    if said is False or said is None or isinstance(said, str) and said.lower() in ("", "no", "false"):
        return False if said is not None else None
    if said is True or isinstance(said, str) and said.lower() in (YES, "true"):
        return START
    if not isinstance(said, str) or not re.fullmatch(_PLACE, said, re.IGNORECASE) or (held := _READ.fullmatch(said)) is None:
        return None
    return Place(int(held[1]), held[2].lower(), int(held[3], 16), int(held[4], 16), held[5].lower())


@dataclass(frozen=True, slots=True)
class Complete:
    """`head`: what the text is, how far it can be relied on, how much of it this is and how to get the rest. `text` is "" where there is none, and
    the head then says why. `language`: as a code block names it. `part`: "" for one that is all here, else as "part 2 of about 4". `goes_on`: the
    place that brings the next part, "" for none."""

    title: str
    head: str
    text: str = ""
    language: str = "text"
    part: str = ""
    goes_on: str = ""

    def facts(self) -> dict[str, str]:
        return asdict(self)

    @classmethod
    def of(cls, given: object) -> Self | None:
        """What a connector sent; None for anything that is not in this form."""
        if not isinstance(given, Mapping) or set(given) != {"title", "head", "text", "language", "part", "goes_on"} or not all(isinstance(one, str) for one in given.values()):
            return None
        made = cls(**given)
        return made if (len(made.text) <= CHARS_MAX and made.language.isalnum() and (not made.part or _PART.fullmatch(made.part))
                        and (not made.goes_on or re.fullmatch(_PLACE, made.goes_on))) else None


def within(texts: Sequence[Complete], more: Complete, asked: str = "") -> Complete:
    """The text as it stands behind those that one answer has already: whole, or not at all and saying so. `asked`: the place that it was asked for from."""
    if sum(len(one.text) for one in texts) + len(more.text) <= CHARS_MAX:
        return more
    return Complete(more.title, NO_ROOM.format(most=CHARS_MAX), goes_on="" if asked in ("", YES) else asked)


def carried(result: dict[str, Any], complete: Complete | None) -> dict[str, Any]:
    """The answer of a call with the complete text in its facts."""
    return result if complete is None else {**result, "structuredContent": {**result["structuredContent"], ARGUMENT: complete.facts()}}


# ---- one part of a text ----

TIME_OVER: Final = "the time of one read was over"
ALL: Final = "This is all of it: {total} {units}."
PART: Final = "This is {part}: {count} of {total} {units}, from {first}{begun} to {last}{more}."
LAST: Final = "It is the last part."
NONE: Final = "Nothing of this part is here, because {why}."
ENDS: Final = "It ends there because {why}."
CONTINUE: Final = 'Write "continue" for the next part; one below the other, the parts are the whole text.'
AGAIN: Final = 'Write "continue" to ask for it again.'


@dataclass(frozen=True, slots=True)
class Unit:
    """A section, a function or a method: its `number` in a `Place`, its name for a reader and its size in the program."""

    number: int
    name: str
    size: int


class Stop(Exception):
    """Why no further unit can be told now."""


@dataclass(frozen=True, slots=True)
class Part:
    text: str
    said: str
    part: str = ""
    next: tuple[int, int] | None = None  # the unit and the character of it that come next


def part_of(units: Sequence[Unit], words: str, begin: Place, room: int, told: Callable[[Unit], tuple[str, str]]) -> Part | None:
    """The next characters of the text of all these units, from `begin` on, a blank line between two of them. `told` gives a unit's own heading, which its first
    lines alone have, and its text; it raises `Stop`. A text ends at the end of a line, or of a unit if that is a small one. None when the place is in none of them."""
    first = next((n for n, unit in enumerate(units) if unit.number == begin.unit), None) if begin.kind else 0
    if first is None or not units:
        return None
    out: list[str] = []
    here, at, why, inside, full = first, begin.at, "", False, room
    share = 0.0  # of the unit that is told in part
    while here < len(units):
        try:
            heading, body = (one.rstrip("\n") for one in told(units[here]))
        except Stop as stop:
            why = str(stop)
            break
        before = len(heading) + 1 if heading and not at else 0
        text = f"{heading}\n{body}" if before else body[at:]
        if len(text) <= room:
            out.append(text)
            room -= len(text) + 2
            here, at = here + 1, 0
            continue
        cut = text.rfind("\n", 0, max(0, room) + 1)
        line = cut >= max(before, 1)
        if out and (len(text) <= full // 4 or not line):
            break
        inside = True
        cut = cut if line else room  # a line longer than a whole part
        out.append(text[:cut])
        at += cut - before + line
        share = at / len(body)
        break
    begun = sum(unit.size for unit in units[:first]) + (units[first].size * begin.at / max(1, at) * share if inside and here == first else 0)
    ended, total = sum(unit.size for unit in units[:here]) + (units[here].size * share if inside else 0), sum(unit.size for unit in units)
    if here == len(units):
        words_all = ALL.format(total=len(units), units=words)
        if begin.part == 1:
            return Part("\n\n".join(out), words_all)
        part = f"part {begin.part} of {begin.part}"
    elif out:
        part = f"part {begin.part} of about {min(999_999, begin.part + max(1, math.ceil((total - ended) / max(1.0, ended - begun))))}"
    else:
        return Part("", f"{NONE.format(why=why)} {AGAIN}", f"part {begin.part}", (units[here].number, at))
    last = here if inside else here - 1
    said = PART.format(part=part, count=last - first + 1, total=len(units), units=words, first=units[first].name, begun=", which began in the part before," if begin.at else "",
                       last=units[last].name, more=", which goes on in the next part" if inside else "")
    if here == len(units):
        return Part("\n\n".join(out), f"{said} {LAST}", part)
    return Part("\n\n".join(out), " ".join([said, *([ENDS.format(why=why)] if why else []), CONTINUE]), part, (units[here].number, at))


NO_PLACE: Final = "Nothing is here: this place does not stand in it. Ask for its complete text from the beginning."


def answered(part: Part | None, kind: str, one: str) -> dict[str, Any]:
    """The part as a reading process answers with it. `one`: the name of the section or method, if one alone was asked for."""
    if part is None:
        return {"text": "", "said": NO_PLACE}
    return {"text": part.text, "said": part.said, "part": part.part, "one": one, **({"next": [kind, *part.next]} if part.next else {})}


# ---- what an answer says of it, and what the next question finds there ----

_BELOW: Final = " The complete text below is {part}."
_GOES_ON: Final = ' The complete text below is {part}. Write "continue" for the next one ({place}).'
_AGAIN: Final = ' Its complete text is not shown. Write "continue" to ask for it again ({place}).'
_ALL: Final = " Its complete text stands below."
_NOT: Final = " Its complete text is not shown."


def ledger_words(complete: Complete) -> str:
    """What the line that states the read says of the text, so that the next question finds where it goes on."""
    if not complete.text:
        return _AGAIN.format(place=complete.goes_on) if complete.goes_on else _NOT
    return (_GOES_ON if complete.goes_on else _BELOW if complete.part else _ALL).format(part=complete.part, place=complete.goes_on)


LEDGER: Final = "|".join(re.escape(one).replace(re.escape("{part}"), _PART.pattern).replace(re.escape("{place}"), f"(?P<{name}>{_PLACE})") for name, one in (
    ("next", _GOES_ON), ("again", _AGAIN), ("_", _BELOW), ("_", _ALL), ("_", _NOT)))
