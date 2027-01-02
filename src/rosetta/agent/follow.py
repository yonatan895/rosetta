# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""One z/OS member read together with the members it uses (docs/agent.md#members-together;
ADR-0017, amendment accepted 2026-12-24). Only with TOOL_RESEARCH_FOLLOW_ENABLED.

"follow" opens nothing itself. Every read goes through the caller's "read", which makes the checks of
an ordinary read, one at a time; each comes back as its own observation. "member_references" says
which names stand in a text; this module decides which of them are read, within "Limits", and keeps
the map: one entry for each name, also for those not read, with where it stands and why.
Where z/OS gives one answer for a member that is missing and one that may not be read, a library is asked
for its member list ("list_first") before a member of it is asked for when others follow it in the search,
and otherwise once a name was missed: a library that gave its list can be read, so a member not on the
list is missing, and no further name is refused to find that out.
An error in the following of names ends the following and never the turn ("_unfollowed").
"fit" says after the shares of a prompt are known how much of each member the model gets.
Approved bytes (2026-12-24): every text here and in member_references.NOT_FOLLOWED."""

from __future__ import annotations

import asyncio
import logging
import re
from bisect import bisect_left
from collections import deque
from collections.abc import Awaitable, Callable, Generator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import zip_longest
from types import MappingProxyType
from typing import Any, Final, Literal

from rosetta.agent.live_state import (
    LISTING_NOT_SHOWN_LINE,
    LIVE_CAP_MARKER,
    NAME_REFUSED,
    TRUNCATION_SUFFIX,
    ZosListing,
    ZosObservation,
    dataset_request,
    library_request,
)
from rosetta.agent.member_references import (
    BY_RULE,
    NOT_FOLLOWED,
    OPEN_END,
    Brought,
    Changed,
    Reference,
    Scope,
    Site,
    TooMuch,
    What,
    read,
    what_is,
)
from rosetta.agent.prompt_frames import neutralize_frames
from rosetta.agent.source_result import SourceRead, SourceResult
from rosetta.site_map import SiteMap, System
from rosetta.zos_names import bare, exact_dataset_name, on_system, split_system

logger = logging.getLogger(__name__)

TOOL: Final = "dataset_read"
LISTING_TOOL: Final = "member_list"
ARGUMENT: Final = "with_members"
# The bounds of one call and how many a question may have (ADR-0017 as amended 2026-12-24).
READS_MAX: Final = 12
LEVELS_MAX: Final = 4
REFUSED_NAMES_MAX: Final = 2
NO_ANSWERS_MAX: Final = 2
CALLS_MAX: Final = 1
ENTRIES_MAX: Final = 100  # names of one map listed one by one; more are counted
# Members that one readable library did not hold, one after another, after which none is asked of it
# without a list: the bridge counts further ones against the person (mcp/refused_names.py
# GOOD_REFUSALS_MAX). Where a list can be had it is asked for after the first.
MISSES_MAX: Final = 2
# Characters of a cut text below which the model is told that it has none of it: three lines.
ROOM_MIN_CHARS: Final = 240

State = Literal["read", "not_found", "not_readable", "refused", "not_followed", "not_reached"]
Stop = Literal["finished", "reads_used_up", "question_reads", "levels", "refused_names", "logon_refused", "source_busy", "source_off",
               "time", "too_much", "names_held", "error"]
STATES: Final[Mapping[State, str]] = MappingProxyType({
    "read": "read", "not_found": "not found", "not_readable": "not found, or may not be read", "refused": "refused", "not_followed": "not followed",
    "not_reached": "not reached"})
# Why names were left, as the reader and the prompts are told; "finished" says nothing.
STOPS: Final[Mapping[Stop, str]] = MappingProxyType({
    "reads_used_up": "the limit of reads for one request was reached",
    "question_reads": "the limit of live reads for one question was reached",
    "levels": "the limit of levels was reached",
    "refused_names": "two requests were refused or found nothing",
    "names_held": "too many names were refused before, so no new name is tried for now",
    "logon_refused": "the z/OS logon is blocked",
    "source_busy": "z/OS gave no answer twice",
    "source_off": "z/OS cannot be read now",
    "time": "the time allowed for live reads ran out",
    "too_much": "the members hold more statements than one request follows",
    "error": "there was an error in this service",
})
_REFUSED_CODES: Final = NAME_REFUSED | {"denied", "invalid_request"}
_STOP_CODES: Final[Mapping[str, Stop]] = MappingProxyType({
    "logon_failed": "logon_refused", "names_held": "names_held", "unauthorized": "source_off",
    "tls_error": "source_off", "not_configured": "source_off", "dry_run": "source_off"})
# What a member writes is shown in these characters only: it can open no frame, tag or list line.
_NOT_SHOWN: Final = re.compile(r"[^A-Za-z0-9#$@&%._()*+=',/ -]")
WRITTEN_MAX: Final = 80
_COUNTED: Final = NAME_REFUSED | {"not_on_spool"}  # what the bridge counts against the person (mcp/refused_names.py)
_NOT_GIVEN: Final = NAME_REFUSED | {"not_found"}  # the search goes on in the next library

OFFER: Final = (
    'dataset_read also takes "with_members": true beside "dataset", once for a question and in a reply '
    'with this one read, for example {"tool": "dataset_read", "args": {"dataset": "HLQ.NAME.PDS(MEMBER)", '
    '"with_members": true}}. The member is then read together with the members it uses, without a step for each: '
    "of JCL its procedures, INCLUDE members and control members; of a LOADxx or IEASYSxx member the members it "
    "names; of a REXX the ones it calls. Use it when the answer depends on what a job or a system start uses. For "
    "a job, name the member that holds its JCL. A member already read can be named again this way."
)
HEADING: Final = "{root} and the names it leads to. Code found them in the texts that were read; each line gives the place:"
ENTRY: Final = "- {name}: {state}{reason}{place}"
PLACE: Final = "; {how} in {member} line {line}{more}"
MORE_PLACES: Final = " and {count} more"
PART: Final = "only its first part, so names after that are missing here"
PASSED: Final = "after {names} did not give it"
UNCHECKED: Final = "{names} could not be checked, so the job may use a member there"
ALSO_ASKED: Final = "also looked for: {names}"
# What the model got of a member that was read. Lines are the member's own.
IN_FULL: Final = "read in full"
IN_PART: Final = "read in part ({shown} of {total} lines)"
IN_PART_CUT: Final = "read in part ({shown} of more than {total} lines)"
NO_ROOM: Final = "read but left out for space"
CHANGED_HEADING: Final = "Values given in place of a procedure's own:"
CHANGED: Final = "- &{symbol} is {value}, not {default}; {member} line {line}"
BY_RULE_TEXTS: Final[Mapping[str, str]] = MappingProxyType({
    "program": "Programs, whose source is not followed: {names}.",
    "data_set": "Data sets named without a member, not read: {names}.",
    "parameter": "Parameters for which no member is known here: {names}.",
})
NAMES_SHOWN_MAX: Final = 12
AND_MORE: Final = " and {count} more"
LEFT_OUT: Final = "- {count} more names, not listed here"
OWN_TEXT: Final = "Names inside control members, and in data after DD *, are not looked for."
STOPPED: Final = "Not everything was followed: {why}."
RULE: Final = (
    "Nothing is known of what a name above holds when it was not read or was left out for space: say so, and never "
    "state its content. Of a name read in part, only the lines given here are known. The names are given with the "
    "changed values already filled in."
)
LINE: Final = "Read {root} and {used} it uses{how}."
ALL_IN_FULL: Final = ", all in full"
COUNT_IN_FULL: Final = "{count} in full"
COUNT_IN_PART: Final = "{count} in part"
COUNT_NO_ROOM: Final = "{count} left out for space ({names})"
ROOT_IN_PART: Final = "Only a part of {root} itself was used."
ROOT_NO_ROOM: Final = "The text of {root} itself was left out for space."
# The ledger line of a member that was read and then left out.
NO_ROOM_LINE: Final = "z/OS read of {target} not used{when}, outcome: {outcome}: its text was left out for space."
LINE_NONE: Final = "Read {root}. It was searched for {what}, and none of them was read."
SOUGHT: Final[Mapping[What, str]] = MappingProxyType({
    "jcl": "its procedures, INCLUDE members and the members its DD statements name",
    "load": "the members its statements name", "ieasys": "the members its parameters name", "rexx": "the execs it calls"})
# Of a text in which no name was looked for.
NOT_SOUGHT: Final[Mapping[What, str]] = MappingProxyType({
    "skeleton": "It is an ISPF skeleton, from which JCL is made, so it was not searched for members it uses.",
    "other": "It was not searched for members it uses: only JCL, LOADxx, IEASYSxx and REXX are."})
SUMMARY: Final = "What {root} uses, and where each name stands"
# Of a member that was looked for in several kinds of library (`find`).
FOUND_IN: Final = "{member} was looked for in these kinds of library: {kinds}."
FOUND: Final = "{name} is the first that holds it, and the one that was read."
FOUND_READ: Final = "{name} was read."
FOUND_HELD: Final = "{name} holds it, and its text could not be read."
FOUND_BEFORE: Final = "These come before it in the order and could not be seen, so the member meant may be there: {names}."
FOUND_NONE: Final = "None of these kinds of library was seen to hold {member}: {kinds}."
FOUND_ALSO: Final = "A member of that name is also there, and was not read: {names}."
FOUND_ALSO_READ: Final = "A member of that name was also read: {names}."
FOUND_UNSURE: Final = "Whether it is there could not be seen: {names}."
FOUND_LEFT: Final = "Not looked at, because {why}: {names}."
FOUND_REFUSED: Final = "names were refused before"
# After an error in the following: the one line of the reader, and of the prompts.
UNFOLLOWED: Final = "Read {root}. The names in it were not followed, because of an error in this service."
UNFOLLOWED_RULE: Final = "Say so, and never state what a name in it holds unless its text is given here."


@dataclass(frozen=True)
class Limits:
    """What one call may still use."""

    reads: int = READS_MAX  # fewer than this: what the question has left
    levels: int = LEVELS_MAX
    names: int = REFUSED_NAMES_MAX  # refused in the turn, after which a look in several kinds sends none but to a library that can be read


@dataclass(frozen=True)
class Shown:
    """How much of one read's own text a prompt holds: the "lines" that stand there whole; "cut" says
    that the read itself was cut at its size limit, so that the member has more lines than were
    counted; "some" that a part of its text is there, though it may be no whole line."""

    lines: int
    total: int
    cut: bool = False
    some: bool = False

    @property
    def words(self) -> str:
        if not self.lines and not self.some:
            return NO_ROOM
        if self.lines >= self.total and not self.cut:
            return IN_FULL
        return (IN_PART_CUT if self.cut else IN_PART).format(shown=self.lines, total=self.total)


@dataclass(frozen=True)
class Entry:
    """One name of the map: the exact name, or what was written where none could be made; the
    first place it stands at and how many more there are; its level, the member asked for being 1."""

    name: str
    state: State
    reason: str = ""  # a word of NOT_FOLLOWED or STOPS, or the outcome code of a read
    detail: str = ""
    how: str = ""
    found_in: str = ""
    line: int = 0
    level: int = 1
    places: int = 1
    note: str = ""

    def text(self, shown: Shown | None = None) -> str:
        """The entry as one line; "shown" is what the prompt holds of a name that was read."""
        why = NOT_FOLLOWED.get(self.reason, "").format(detail=self.detail) if self.state == "not_followed" else (
            STOPS.get(self.reason, "") if self.state == "not_reached" else "")  # type: ignore[call-overload]
        why = why or (ZosObservation._TEXTS[self.reason][1] if self.reason in ZosObservation._TEXTS else "")
        reasons = ", ".join(one for one in (why, self.note) if one)
        more = MORE_PLACES.format(count=self.places - 1) if self.places > 1 else ""
        return ENTRY.format(
            name=self.name, state=shown.words if shown and self.state == "read" else STATES[self.state], reason=f" ({reasons})" if reasons else "",
            place=PLACE.format(how=self.how, member=self.found_in, line=self.line, more=more) if self.found_in else "")


@dataclass(frozen=True)
class Followed:
    """What one call gave: the reads it made, in order, each an observation of its own whose
    "body" lines are the ones an entry's line number counts; the map; why it stopped."""

    root: str
    observations: tuple[ZosObservation, ...]
    entries: tuple[Entry, ...]
    changed: tuple[Changed, ...] = ()
    stop: Stop = "finished"
    refused_names: int = 0
    left_out: int = 0
    # By name, what the prompt that is meant holds of each text that was read; empty: not said.
    shown: Mapping[str, Shown] = field(default_factory=dict)
    what: What = "jcl"  # the member asked for

    @property
    def root_read(self) -> bool:
        """Whether the member asked for has a text here. Without one nothing was followed: the call
        was an ordinary read that brought nothing."""
        return bool(self.entries) and self.entries[0].state == "read"

    @property
    def outcome(self) -> str:
        """The outcome of the read of the member asked for; "complete" for one read before."""
        first = next((one for one in self.observations if one.target == self.root), None)
        return first.outcome if first is not None else "complete" if self.root_read else "unavailable"

    def of(self, state: State) -> list[Entry]:
        return [one for one in self.entries if one.state == state]

    def map_text(self) -> str:
        """The map: every name, what was changed, and what is not followed by rule."""
        ruled = {reason: list(dict.fromkeys(one.name for one in self.entries if one.reason == reason))
                 for reason in BY_RULE_TEXTS}
        return "\n".join([
            *(one.text(self.shown.get(one.name)) for one in self.entries if one.reason not in BY_RULE),
            *([LEFT_OUT.format(count=self.left_out)] if self.left_out else []),
            *([CHANGED_HEADING] if self.changed else []),
            *(CHANGED.format(symbol=one.symbol, value=_shown(one.value), default=_shown(one.default), member=one.found_in, line=one.line)
              for one in self.changed),
            *(BY_RULE_TEXTS[reason].format(names=_some(names)) for reason, names in ruled.items() if names),
            NOT_SOUGHT.get(self.what, OWN_TEXT), *([STOPPED.format(why=STOPS[self.stop])] if self.stop != "finished" else []),
        ])

    def statement(self) -> str:
        """The section of the planning prompt and of the answer prompt."""
        if self.stop == "error":
            return f"{UNFOLLOWED.format(root=self.root)} {UNFOLLOWED_RULE}"
        return "\n".join([HEADING.format(root=self.root), self.map_text(), RULE])

    def paragraph(self) -> str:
        """What the reader sees after the list of reads: one line, and the map folded beneath."""
        short = self.root.partition("(")[2].removesuffix(")") or self.root
        used = [one.name for one in self.of("read") if one.name != self.root]
        parts = [LINE.format(root=short, used=f"{len(used)} member{'' if len(used) == 1 else 's'}", how=self._how(used))
                 if used else f"Read {short}. {NOT_SOUGHT[self.what]}" if self.what in NOT_SOUGHT else LINE_NONE.format(root=short, what=SOUGHT[self.what])]
        if self.stop == "error":
            parts = [UNFOLLOWED.format(root=short)]
        whole = self.shown.get(self.root)
        if whole is not None and whole.words != IN_FULL:
            parts.append((ROOT_NO_ROOM if whole.words == NO_ROOM else ROOT_IN_PART).format(root=short))
        if self.stop == "error":
            return " ".join(parts)
        for state in ("not_found", "not_readable", "refused", "not_reached", "not_followed"):
            names = list(dict.fromkeys(one.name for one in self.entries if one.state == state and one.reason not in BY_RULE))
            if names:
                parts.append(f"{len(names)} {STATES[state]}: {_some(names, 3)}.")
        if self.stop != "finished":
            parts.append(STOPPED.format(why=STOPS[self.stop]))
        safe = self.map_text().replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        fence = "~~~"
        return (f"{' '.join(parts)}\n\n<details>\n<summary>{SUMMARY.format(root=short)}</summary>\n\n"
                f"{fence}\n{safe}\n{fence}\n</details>")

    def _how(self, used: Sequence[str]) -> str:
        """How much of the members the model got, in the reader's words."""
        words = {name: self.shown[name].words for name in used if name in self.shown}
        if len(words) < len(used):
            return ""
        full = sum(one == IN_FULL for one in words.values())
        if full == len(used):
            return ALL_IN_FULL
        none = [name for name, one in words.items() if one == NO_ROOM]
        part = len(used) - full - len(none)
        return ": " + ", ".join(filter(None, (
            COUNT_IN_FULL.format(count=full) if full else "", COUNT_IN_PART.format(count=part) if part else "",
            COUNT_NO_ROOM.format(count=len(none), names=_some(none, 3)) if none else "")))

    def ledger_line(self, read: SourceResult, omitted: int) -> str:
        """The ledger's line of one read of the turn: its own, but for a member of this call whose
        text did not reach the prompt."""
        shown = self.shown.get(read.target)
        if shown is None or shown.words != NO_ROOM or not isinstance(read, ZosObservation) or read.tool != TOOL:
            return read.ledger_line(omitted)
        return NO_ROOM_LINE.format(target=read.target, when=read._when, outcome=read.outcome)

    def on(self, system: str) -> Followed:
        """The same with every z/OS name on `system`, at a site with several; as it is without one."""
        def there(name: str) -> str:
            return on_system(system, name) if exact_dataset_name(name) else name

        return self if not system else replace(
            self, root=there(self.root),
            observations=tuple(replace(one, target=on_system(system, one.target)) for one in self.observations),
            entries=tuple(replace(one, name=there(one.name), found_in=there(one.found_in)) for one in self.entries),
            changed=tuple(replace(one, found_in=there(one.found_in)) for one in self.changed))

    def names(self) -> str:
        """The exact names code established, each of which counts as named to a later read."""
        return "\n".join(one.name for one in self.entries if one.state != "not_followed")


def _own_text(one: SourceResult) -> str:
    return one.body.removesuffix(LIVE_CAP_MARKER).removesuffix(TRUNCATION_SUFFIX)


def shown_in(one: SourceResult, block: str, escape: Callable[[str], str] = neutralize_frames) -> Shown:
    """How many of the read's own lines stand in `block`, in their order: counted in the text the
    model gets, so it holds whichever part of the read was chosen for it."""
    own = escape(_own_text(one)).rstrip("\n").split("\n")
    places: dict[str, list[int]] = {}
    for at, line in enumerate(own):
        places.setdefault(line, []).append(at)
    found = following = 0
    for line in block.split("\n"):
        here = places.get(line, ())
        next_one = bisect_left(here, following)
        if next_one < len(here):
            found, following = found + 1, here[next_one] + 1
    return Shown(found, len(own), one.outcome == "truncated")


def fit(followed: Followed, reads: Sequence[SourceResult], blocks: Sequence[str], omitted: Sequence[int],
        ) -> tuple[Followed, list[str], list[int]]:
    """The map as the answer prompt holds the reads, given each read's block and the characters cut
    from it: a member of which less than `ROOM_MIN_CHARS` is left loses its block and is named as left
    out, for a few characters of a text tell the model nothing and look like a read."""
    members = {one.name for one in followed.of("read")}
    kept: list[str] = []
    cuts: list[int] = []
    shown: dict[str, Shown] = {}
    for one, block, cut in zip(reads, blocks, omitted, strict=True):
        if one.target in members and isinstance(one, ZosObservation) and one.tool == TOOL:
            if cut and len(one.body) - cut < ROOM_MIN_CHARS:
                cut, block = len(one.body), ""
            held = shown_in(one, block)
            # A line longer than the room is shown without its end: a part, and no whole line.
            shown[one.target] = replace(held, some=True) if block else replace(held, lines=0)
        cuts.append(cut)
        if block:
            kept.append(block)
    return replace(followed, shown=shown), kept, cuts


def in_heads(followed: Followed, reads: Iterable[SourceResult], max_chars: int, escape: Callable[[str], str],
             lines_shown: Sequence[Mapping[int, bool] | None] = ()) -> Followed:
    """The map as a planning prompt holds the reads: the first `max_chars` characters of each, or with
    the notes key the part of it with `lines_shown` (by place, each line's number and whether it is whole; None: its
    first characters)."""
    members = {one.name for one in followed.of("read")}

    def held(one: SourceResult, lines: Mapping[int, bool] | None) -> Shown:
        if lines is None:
            head = one.head_block(max_chars, escape)
            return replace(shown_in(one, head, escape), some=head != one.head_block(0, escape))
        total = len(_own_text(one).rstrip("\n").split("\n"))
        own = [whole for number, whole in lines.items() if number <= total]
        return Shown(sum(own), total, one.outcome == "truncated", some=bool(own))

    return replace(followed, shown={
        one.target: held(one, lines) for one, lines in zip_longest(reads, lines_shown)
        if one is not None and one.target in members and isinstance(one, ZosObservation) and one.tool == TOOL})


def longest(followed: Followed) -> Followed:
    """The map at its longest: what its room is reckoned with before the shares are known."""
    most = Shown(10**7 - 1, 10**7, cut=True)
    return replace(followed, shown={one.name: most for one in followed.of("read")})


def _shown(written: str) -> str:
    return _NOT_SHOWN.sub("?", written[:WRITTEN_MAX])


def _some(names: Sequence[str], most: int = NAMES_SHOWN_MAX) -> str:
    more = AND_MORE.format(count=len(names) - most) if len(names) > most else ""
    return ", ".join(names[:most]) + more


def _system_of(site: SiteMap, systems: Sequence[System], target: str) -> System | None:
    """The one system whose library "target" is, else the one that is meant; None when that is not one."""
    library = target.partition("(")[0]
    of = [one for one in site.systems if any(library in site.libraries(role, one) for role in site.roles)]
    of = of if len(of) == 1 else [one for one in systems if one in of] if of else list(systems)
    return of[0] if len(of) == 1 else None


def site_of(site: SiteMap | None, systems: Sequence[System], target: str) -> Site:
    """What the site map gives for reading on from "target"; nothing when its system is not known."""
    if site is None or (system := _system_of(site, systems, target)) is None:
        return Site()
    orders = {role.name: site.libraries(role, system) for role in site.roles}
    return Site(system.symbols, next((orders[role.name] for role in site.roles if role.called("PROCLIB")), ()),
                tuple(orders.values()))


def for_step(site: SiteMap | None, on: str, said: Sequence[str], target: str) -> dict[str, object]:
    """The same for the connector, which reads a step of a job through by itself: also the link list, and which libraries hold the sources of
    the programs of which. "on" is the system that is asked, at a site with several connectors; else it is the one that the user's messages
    ("said") are about, as for a member that is followed. Empty when the system is not known."""
    if site is None:
        return {}
    there = tuple(one for one in site.systems if on in ("", one.name))
    if (system := _system_of(replace(site, systems=there), there if on else site.meant(said)[0], target)) is None:
        return {}
    orders = {role.name: list(site.libraries(role, system)) for role in site.roles}
    named = {word: next((orders[role.name] for role in site.roles if role.called(word)), []) for word in ("PROCLIB", "LINKLIB")}
    sources: dict[str, list[str]] = {}
    for role in site.roles:
        for library in orders[role.name] if role.sources else ():  # one library can be of two kinds
            sources[library] = list(dict.fromkeys([*sources.get(library, ()), *(one for name in role.sources for one in orders[name])]))
    return {"system": system.name, "symbols": dict(system.symbols), "procedures": named["PROCLIB"], "link": named["LINKLIB"], "sources": sources}


@dataclass(frozen=True)
class _Next:
    """One text still to be read through for names."""

    target: str
    path: tuple[str, ...]
    what: What | None = None
    scope: Scope | None = None
    libraries: tuple[str, ...] = ()


type _Asking[T] = Generator[tuple[SourceRead, Reference], ZosObservation | None, T]


def _named(library: str, member: str = "", *, listed: bool = False) -> SourceRead:
    """The read of a member (of a data set, without one), or the list of the members that begin so. A
    reference holds exact names alone (`member_references`)."""
    asked = library_request({"library": library, "prefix": member or "*"}) if listed else dataset_request(
        {"dataset": f"{library}({member})" if member else library})
    assert asked is not None
    return asked


@dataclass
class _Walk:
    """The decisions of one call, without a wait: a generator hands out each read to make and the name
    it is for."""

    site: Site
    limits: Limits
    seen: dict[str, ZosObservation]
    listings: dict[str, ZosListing] = field(default_factory=dict)  # by target, of this question
    list_first: bool = False
    entries: dict[tuple[str, str, str], Entry] = field(default_factory=dict)
    queue: deque[_Next] = field(default_factory=deque)
    changed: list[Changed] = field(default_factory=list)
    stop: Stop = "finished"
    refused: int = 0
    unanswered: int = 0
    reads: int = 0
    left_out: int = 0
    # Libraries that gave a text or a list in this question, that refused their list, and the members
    # in a row that one did not hold.
    readable: set[str] = field(default_factory=set)
    closed: set[str] = field(default_factory=set)
    misses: dict[str, int] = field(default_factory=dict)
    looked_for: dict[str, set[str]] = field(default_factory=dict)  # by library
    what: What = "jcl"  # the member asked for

    def enter(self, one: Entry) -> None:
        key = (one.name, one.state, one.detail)
        known = self.entries.get(key)
        if known is not None:
            self.entries[key] = replace(known, places=known.places + 1)
        elif len(self.entries) < ENTRIES_MAX or one.state == "read":
            self.entries[key] = one
        else:
            self.left_out += 1

    def note(self, target: str, observation: ZosObservation) -> None:
        """What one read or listing says of going on."""
        self.reads += 1
        library = target.partition("(")[0]
        code = observation.code or ""
        if observation.has_content:
            self.readable.add(library)
            self.misses.pop(library, None)
            return
        if code in NAME_REFUSED and library in self.readable:
            self.misses[library] = self.misses.get(library, 0) + 1
            return
        # It stays counted when a list then shows that the name was only missing: the bridge keeps it.
        self.refused += code in _REFUSED_CODES
        self.unanswered += code in ("timeout", "upstream_error", "tool_error")
        if code in _STOP_CODES:
            self.stop = _STOP_CODES[code]
        elif self.refused >= REFUSED_NAMES_MAX:
            self.stop = "refused_names"
        elif self.unanswered >= NO_ANSWERS_MAX:
            self.stop = "source_busy"

    def ask(self, asked: SourceRead, one: Reference, level: int) -> _Asking[ZosObservation | Stop]:
        """One read or listing, or why none is made."""
        if self.stop != "finished":
            return self.stop
        if level > self.limits.levels:
            return "levels"
        if self.reads >= self.limits.reads:
            return "reads_used_up" if self.limits.reads >= READS_MAX else "question_reads"
        answer = yield asked, one
        if answer is None:
            self.stop = "time"
            return self.stop
        self.note(asked.key, answer)
        return answer

    def listed(self, library: str, member: str) -> bool | None:
        """Whether a list of this question has the member; None when none can say."""
        self.looked_for.setdefault(library, set()).add(member)
        said = None
        for target in (f"{library}(*)", f"{library}({member}*)"):
            listing = self.listings.get(target)
            if listing is not None and member in listing.named:
                return True
            if listing is not None and listing.named_all:
                said = False
        return said

    def list_wanted(self, library: str, member: str, further: bool) -> SourceRead | None:
        """The list to ask for before a member of this library is, None when none is needed: where the
        search may go on after it, where a name was missed in it, and, for a library not known to be
        readable, where any name was refused. Of a list that was cut, the part with this name."""
        if not self.list_first or library in self.closed or self.listed(library, member) is not None:
            return None
        missed = library in self.misses
        if f"{library}(*)" not in self.listings:
            return _named(library, listed=True) if (
                further or missed or self.refused and library not in self.readable) else None
        part = _named(library, member, listed=True)
        return part if missed and part.key not in self.listings else None

    def list_of(self, wanted: SourceRead | None, one: Reference, level: int) -> _Asking[ZosObservation | Stop | None]:
        """Ask for this list, if any. None when it came or was refused, else why there is no answer."""
        listing = (yield from self.ask(wanted, one, level)) if wanted else None
        if wanted is None or listing is None or isinstance(listing, str):
            return listing
        if isinstance(listing, ZosListing) and listing.has_content:
            self.listings[wanted.key] = listing
        elif listing.code in _NOT_GIVEN:
            self.closed.add(wanted.sent["library"])
        else:
            return listing
        return None

    def fetch(self, one: Reference, path: tuple[str, ...]) -> _Asking[tuple[str, ZosObservation] | None]:
        """Read what one name stands for in its search order. The first library that holds it is the
        one in use, so the search ends at a library that is not known or gave no answer, and says so
        where an earlier one may hold the name without this service seeing it."""
        level = len(path) + 1
        base = Entry(_shown(one.written), "not_followed", one.reason, _shown(one.detail), _shown(one.how), one.found_in,
                     one.line, level)
        if one.reason:
            self.enter(base)
            return None
        passed: list[str] = []
        unchecked: list[str] = []

        def ended(state: State, reason: str, name: str, *notes: str) -> None:
            before = [text.format(names=_some(names)) for text, names in ((PASSED, passed), (UNCHECKED, unchecked))
                      if names and state not in ("not_found", "not_readable")]
            self.enter(replace(base, name=name, state=state, reason=reason, note=", ".join([*before, *notes])))

        for place, library in enumerate(one.libraries):
            if library is None:
                ended("not_followed", "order", one.member)
                return None
            target = f"{library}({one.member})"
            if target in path:
                ended("read", "", target)
                return None
            observation = self.seen.get(target)
            # The member asked for is an ordinary read: no list is asked for it.
            if observation is None and path:
                no_list = yield from self.list_of(self.list_wanted(
                    library, one.member, one.open_end or place + 1 < len(one.libraries)), one, level)
                if isinstance(no_list, str):
                    ended("not_reached", no_list, target)
                    return None
                observation = no_list
            if observation is None:
                if library in self.closed:
                    unchecked.append(target)
                    continue
                if self.list_first and self.listed(library, one.member) is False:
                    passed.append(target)
                    continue
                if path and library in self.readable and self.misses.get(library, 0) >= MISSES_MAX and self.stop == "finished":
                    self.stop = "refused_names"
                answer = yield from self.ask(_named(library, one.member), one, level)
                if isinstance(answer, str):
                    ended("not_reached", answer, target)
                    return None
                observation = self.seen[target] = answer
                if path and answer.code in NAME_REFUSED and library not in self.readable:
                    yield from self.list_of(self.list_wanted(library, one.member, True), one, level)
            if observation.has_content:
                ended("read", "", target, *([PART] if observation.outcome == "truncated" else []))
                return target, observation
            code = observation.code or ""
            if code not in _NOT_GIVEN:
                ended("refused" if observation.outcome == "denied" or code in _STOP_CODES else "not_reached", code, target)
                return None
            missing = library in self.readable and self.listed(library, one.member) is not True
            (passed if code == "not_found" or missing else unchecked).append(target)
        asked = [f"{library}({one.member})" for library in one.libraries]
        ended("not_readable" if unchecked else "not_found", "", asked[0],
              *([ALSO_ASKED.format(names=_some(asked[1:]))] if asked[1:] else []), *([OPEN_END] if one.open_end else []))
        return None

    def remember(self, held: Sequence[ZosObservation]) -> None:
        """The z/OS calls the turn made before this one."""
        # The answers with a text first: a name refused in a library that can be read is only missing.
        for one in sorted(held, key=lambda one: not one.has_content):
            self.note(one.target, one)
            if isinstance(one, ZosListing) and one.has_content:
                self.listings[one.target] = one
            elif one.tool == TOOL:
                self.seen[one.target] = one
        # Only the refused names among them bear on this call, and the last ones a library did not hold.
        self.reads, self.unanswered, self.stop = 0, 0, "finished"
        self.misses.clear()
        for one in held:
            library = one.target.partition("(")[0]
            if one.has_content:
                self.misses.pop(library, None)
            elif one.code in NAME_REFUSED:
                self.misses[library] = self.misses.get(library, 0) + 1

    def result(self, root: str, made: Sequence[ZosObservation]) -> Followed:
        return Followed(
            root, tuple(one.only(self.looked_for.get(one.target.partition("(")[0], ()))
                        if isinstance(one, ZosListing) and one.has_content else one for one in made),
            tuple(self.entries.values()), tuple(dict.fromkeys(self.changed)), self.stop, self.refused, self.left_out, what=self.what)

    def run(self, root: str) -> _Asking[None]:
        library, _, member = root.partition("(")
        asked = Reference("", root, "", 0, member.removesuffix(")"), (library,))
        if member:
            found = yield from self.fetch(asked, ())
        else:  # a sequential data set: its one name is the whole of it
            observation = self.seen.get(root) or (yield _named(root), asked)
            if observation is not None and root not in self.seen:
                self.note(root, observation)
            self.enter(Entry(root, "read" if observation and observation.has_content else "not_reached",
                             observation.code or "" if observation else "time"))
            found = (root, observation) if observation and observation.has_content else None
        if found is not None:
            self.queue.append(_Next(root, (root,)))
            self.seen[root] = found[1]
        while self.queue:
            yield from self.through(self.queue.popleft())
        if self.stop == "finished":
            for reason in ("levels", "question_reads", "reads_used_up"):
                if any(one.state == "not_reached" and one.reason == reason for one in self.entries.values()):
                    self.stop = reason

    def through(self, one: _Next) -> _Asking[None]:
        """Every name of one text. An INCLUDE's text goes in at its place; a procedure or another
        member is read at once and gone through after this text is done."""
        body = _own_text(self.seen[one.target])
        what = one.what if one.what == "procedure" else what_is(one.target, body)
        if len(one.path) == 1:
            self.what = what
        scope = one.scope or Scope()
        scope.changed = self.changed
        reading = read(body, what, one.target, self.site, scope, one.libraries)
        brought: Brought | None = None
        paths = {one.target: one.path}
        try:
            while True:
                reference = reading.send(brought)
                brought = None
                # An in-stream procedure of the job stands in a member that this text did not bring.
                path = paths.get(reference.found_in, one.path)
                found = yield from self.fetch(reference, path)
                if found is None:
                    continue
                target, observation = found
                if reference.how == "INCLUDE":
                    paths[target] = (*path, target)
                    brought = Brought(target, _own_text(observation), observation.outcome != "truncated")
                elif reference.what == "procedure" or reference.what in ("ieasys", "rexx"):
                    order = tuple(name for name in reference.libraries if name is not None)
                    self.queue.append(_Next(target, (*path, target), reference.what, reference.scope, order))
        except StopIteration:
            pass
        except TooMuch:
            self.stop = "too_much"
            self.queue.clear()


def refused_names(made: Iterable[ZosObservation]) -> int:
    """How many names of these calls the bridge counts against the person: none of a library that was read before it."""
    readable: set[str] = set()
    count = 0
    for one in made:
        library = one.target.partition("(")[0]
        if one.has_content:
            readable.add(library)
        else:
            count += library not in readable and one.code in _COUNTED
    return count


type Stands = Literal["read", "there", "absent", "unknown", "left"]


@dataclass(frozen=True)
class Found:
    """What is known of one member in several kinds of library: how it stands with each name that was looked at, in their order, why some
    were left, and what the calls of this look asked for."""

    member: str
    kinds: tuple[str, ...]
    stands: Mapping[str, Stands]
    stop: Stop
    sent: frozenset[str]

    def those(self, *stands: Stands) -> list[str]:
        return [name for name, one in self.stands.items() if one in stands]

    @property
    def read(self) -> str:
        """The name whose text stands for the member; "" for none."""
        return next(iter(self.those("read")), "")

    def text(self) -> str:
        """What the reader and the prompts are told. "First" only where each name before it was seen not to hold the member."""
        read, there, names = self.those("read"), self.those("there"), [*self.stands]
        if not read and not there:
            on = ", ".join(dict.fromkeys(filter(None, (split_system(name)[0] for name in names))))
            head, before = [FOUND_NONE.format(member=f"{self.member} on {on}" if on else self.member, kinds=_some(self.kinds))], []
        else:
            name = (read or there)[0]
            earlier = names[:names.index(name)]
            before = [one for one in earlier if self.stands[one] in ("unknown", "left")]
            first = not any(self.stands[one] != "absent" for one in earlier)
            head = [FOUND_IN.format(member=self.member, kinds=_some(self.kinds)),
                    (FOUND_HELD if not read else FOUND if first else FOUND_READ).format(name=name)]
        why = STOPS[self.stop] if self.stop != "refused_names" and self.stop in STOPS else FOUND_REFUSED
        return " ".join([*head, *(text.format(names=_some(some), why=why) for text, some in (
            (FOUND_BEFORE, before), (FOUND_ALSO_READ, read[1:]), (FOUND_ALSO, there if read else there[1:]),
            (FOUND_UNSURE, [one for one in self.those("unknown") if one not in before]),
            (FOUND_LEFT, [one for one in self.those("left") if one not in before])) if some)])


@dataclass
class Search:
    """The look for one member in several kinds of library, one system after the other, each kind in its search order. How it stands with a
    library is worked out each time from all that the turn's calls showed ("made", in their order) and kept nowhere else. So nothing is asked
    for twice, a further look starts from what is known, and the names refused count over the whole turn."""

    member: str
    kinds: tuple[str, ...]
    groups: Sequence[tuple[str, Sequence[Sequence[str]]]]  # a system ("" at a site with one connector), and by kind its libraries
    limits: Limits
    list_first: bool
    made: list[ZosObservation] = field(default_factory=list)
    stop: Stop = "finished"
    sent: set[str] = field(default_factory=set)

    def _of(self, library: str) -> list[ZosObservation]:
        return [one for one in self.made if one.target.partition("(")[0] == library]

    def _stands(self, library: str) -> Stands:
        target, of = f"{library}({self.member})", self._of(library)
        if any(one.tool == TOOL and one.target == target and one.has_content for one in of):
            return "read"
        lists = [one for one in of if isinstance(one, ZosListing) and one.has_content and one.target in (
            f"{library}(*)", f"{library}({self.member}*)")]
        if any(self.member in one.named for one in lists) or any(one.target == target and one.has_content for one in of):
            return "there"
        return "absent" if any(one.named_all for one in lists) else "unknown"  # only a whole list shows that a member is not there

    def _may_ask(self, library: str) -> bool:
        if self.stop not in ("finished", "refused_names"):
            return False
        if len(self.sent) >= self.limits.reads:
            self.stop = "reads_used_up" if self.limits.reads >= READS_MAX else "question_reads"
            return False
        since = self._of(library)[::-1]
        last = next((n for n, one in enumerate(since) if one.has_content), None)
        if refused_names(self.made) < self.limits.names if last is None else sum(one.code in NAME_REFUSED for one in since[:last]) < MISSES_MAX:
            return True
        self.stop = "refused_names"
        return False

    def _look(self, system: str, library: str, read: bool) -> Generator[SourceRead, ZosObservation | None, Stands]:
        """How it stands with one library: its list is asked for, and then, with "read", the text."""
        name = on_system(bare(system), library)
        for listed in (True, False):
            stands, of = self._stands(name), self._of(name)
            asked = _named(library, self.member, listed=listed)
            asked = asked.on(system) if system else asked
            no_list = any(isinstance(one, ZosListing) and not one.has_content and one.code != "denied" for one in of)
            if stands in ("read", "absent") or any((one.tool, one.target) == (asked.tool, asked.key) for one in of) or (
                    stands == "there" if listed else not read) or stands == "unknown" and (no_list or listed and not self.list_first):
                continue
            if not self._may_ask(name):
                return "left" if stands == "unknown" else stands
            answer = yield asked
            if answer is None:
                self.stop = "time"
                return "left" if stands == "unknown" else stands
            self.sent.add(asked.key)
            self.made.append(answer)
            unanswered = sum(one.target in self.sent and one.code in ("timeout", "upstream_error", "tool_error") for one in self.made)
            self.stop = _STOP_CODES.get(answer.code or "", "source_busy" if unanswered >= NO_ANSWERS_MAX else self.stop)
        return self._stands(name)

    def walk(self) -> Generator[SourceRead, ZosObservation | None, Found]:
        """Read the first library that holds the member, and ask the other kinds of that system only whether they hold it too; nothing is
        read where one of them was read before, or where the first that holds it cannot be."""
        stands: dict[str, Stands] = {}
        for system, kinds in self.groups:
            of = on_system(bare(system), "")
            read = not any(self._stands(of + library) == "read" for libraries in kinds for library in libraries)
            held = False
            for libraries in kinds:
                for library in libraries:
                    target = f"{of}{library}({self.member})"
                    if target not in stands:
                        stands[target] = yield from self._look(system, library, read and not held)
                    if stands[target] in ("read", "there"):
                        held = True
                        break
            if held:
                break
        return Found(self.member, self.kinds, stands, self.stop, frozenset(self.sent))

    def known(self, made: Iterable[ZosObservation] = (), *, asks: bool = True) -> Found | None:
        """What is known now, after the calls "made"; None where a further one would still be sent, which without "asks" none is."""
        self.made = [*made] or self.made
        now = replace(self, sent={*self.sent}, limits=self.limits if asks else Limits(reads=0))
        try:
            next(now.walk())
        except StopIteration as end:
            found: Found = end.value
            if asks:
                self.stop = found.stop
            return replace(found, stop=self.stop)
        return None


def _steps(walk: _Walk, root: str, held: Sequence[ZosObservation], site: Callable[[], Site]) -> _Asking[None]:
    walk.site = site()
    walk.remember(held)
    yield from walk.run(root)


def _unfollowed(root: str, made: Sequence[ZosObservation], held: Sequence[ZosObservation]) -> Followed:
    """After an error: the member asked for as an ordinary read, and with it the reads made until then."""
    first = next((one for one in (*made, *held) if one.target == root and one.tool == TOOL), None)
    entry = Entry(root, "read") if first and first.has_content else Entry(root, "not_reached")
    # No row of a member list was looked for by a map that is not there.
    return Followed(root, tuple(
        replace(one, outcome="truncated", code="row_cap", body=LISTING_NOT_SHOWN_LINE.format(n=one.members))
        if isinstance(one, ZosListing) and one.has_content else one for one in made), (entry,), stop="error")


def _step(steps: _Asking[None], answer: ZosObservation | None) -> tuple[SourceRead, Reference] | None:
    try:
        return steps.send(answer)
    except StopIteration:
        return None


async def follow(
    root: str, read_one: Callable[[SourceRead], Awaitable[ZosObservation]], *, site: Callable[[], Site] = Site,
    held: Sequence[ZosObservation] = (), limits: Limits | None = None, more_time: Callable[[], bool] = lambda: True,
    on_read: Callable[[str, Reference], None] | None = None, list_first: bool = False,
) -> Followed:
    """Read "root" and the members it uses. "read_one(asked)" makes one read or member list with
    every check of an ordinary one, and is awaited alone; no read starts once "more_time" is false.
    "held" are the turn's z/OS calls so far, in their order: none is made again, the text of one is gone
    through, and the names refused among them count. "on_read" is told the name and where it stands just
    before each read. "list_first": the bridge cannot tell a missing member from one that may not be read,
    and member lists may be read. Nothing is repeated after a failure. An error in anything but a read
    itself leaves the read of "root" as an ordinary one, and says that its names were not followed."""
    walk = _Walk(Site(), limits or Limits(), {}, list_first=list_first)
    steps = _steps(walk, root, held, site)
    made: list[ZosObservation] = []
    answer: ZosObservation | None = None
    while True:
        try:
            # A large member is read through beside the event loop, which other turns share.
            wanted = await asyncio.to_thread(_step, steps, answer)
            if wanted is None:
                followed = walk.result(root, made)
                # Its texts are made once here, where an error of theirs still ends in an ordinary read.
                followed.statement(), longest(followed).paragraph(), followed.names()
                return followed
            asked, reference = wanted
            in_time = more_time()
            if in_time and on_read is not None:
                on_read(asked.key, reference)
        except Exception as exc:  # noqa: BLE001
            # The type only: the message of an error could hold a name or a line of a member.
            logger.warning("tool research follow call failed (%s)", type(exc).__name__)
            break
        answer = await read_one(asked) if in_time else None
        if answer is not None:
            made.append(answer)
    if not any(one.target == root and one.tool == TOOL for one in (*made, *held)) and more_time():
        made.append(await read_one(_named(root)))
    return _unfollowed(root, made, held)


async def follow_there(
    root: SourceRead, read_one: Callable[[SourceRead], Awaitable[ZosObservation]], *, held: Sequence[ZosObservation] = (),
    on_read: Callable[[str, Reference], None] | None = None, **options: Any,
) -> Followed:
    """`follow` for a root that carries its system, at a site with several: every member is read on that
    system, reads of another one count for nothing here, and what comes back names the system throughout.
    A root without a system is `follow` itself."""
    system, name = root.system, root.sent["dataset"]

    def bare(one: ZosObservation) -> ZosObservation:
        return replace(one, target=split_system(one.target)[1])

    async def there(asked: SourceRead) -> ZosObservation:
        return bare(await read_one(asked.on(system)))

    def told(target: str, reference: Reference) -> None:
        if on_read is not None:
            on_read(on_system(system, target), replace(reference, found_in=on_system(system, reference.found_in)))

    if not system:
        return await follow(name, read_one, held=held, on_read=on_read, **options)
    return (await follow(name, there, held=[bare(one) for one in held if split_system(one.target)[0] == system],
                         on_read=told, **options)).on(system)


async def find(search: Search, read_one: Callable[[SourceRead], Awaitable[ZosObservation]], more_time: Callable[[], bool]) -> Found:
    """Make the calls of a look in several kinds of library, one at a time, each with the checks of an ordinary read."""
    walk, answer = search.walk(), None
    while True:
        try:
            asked = walk.send(answer)
        except StopIteration as end:
            found: Found = end.value
            return found
        answer = await read_one(asked) if more_time() else None


def taken(args: Mapping[str, Any] | None) -> tuple[Mapping[str, Any] | None, bool]:
    """The arguments of a dataset_read without the member argument, and whether it asks for the
    members; an argument of another value stays, and is refused as one that is not known."""
    if args is None or args.get(ARGUMENT) is not True:
        return args, False
    return {key: value for key, value in args.items() if key != ARGUMENT}, True
