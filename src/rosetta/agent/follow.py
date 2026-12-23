# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""One z/OS member read together with the members it uses (docs/agent.md#members-together;
ADR-0017, amendment proposed 2026-12-23). Only with TOOL_RESEARCH_FOLLOW_ENABLED.

"follow" opens nothing itself. Every read goes through the caller's "read", which makes the checks of
an ordinary read, one at a time; each comes back as its own observation. "member_references" says
which names stand in a text; this module decides which of them are read, within "Limits", and keeps
the map: one entry for each name, also for those not read, with where it stands and why.
PROPOSED BYTES, PENDING THE MAINTAINER: every text here and in member_references.NOT_FOLLOWED."""

from __future__ import annotations

import asyncio
import re
from collections import deque
from collections.abc import Awaitable, Callable, Generator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Final, Literal

from rosetta.agent.live_state import LIVE_CAP_MARKER, TRUNCATION_SUFFIX, ZosObservation
from rosetta.agent.member_references import (
    BY_RULE,
    NOT_FOLLOWED,
    Changed,
    Reference,
    Scope,
    Site,
    TooMuch,
    What,
    read,
    what_is,
)
from rosetta.site_map import SiteMap, System

TOOL: Final = "dataset_read"
ARGUMENT: Final = "with_members"
# The bounds of one call and how many a question may have (ADR-0017 as proposed 2026-12-23).
READS_MAX: Final = 12
LEVELS_MAX: Final = 4
REFUSED_NAMES_MAX: Final = 2
NO_ANSWERS_MAX: Final = 2
CALLS_MAX: Final = 1
ENTRIES_MAX: Final = 100  # names of one map listed one by one; more are counted

State = Literal["read", "not_found", "refused", "not_followed", "not_reached"]
Stop = Literal["finished", "reads_used_up", "levels", "refused_names", "logon_refused", "source_busy", "source_off",
               "time", "too_much"]
STATES: Final[Mapping[State, str]] = MappingProxyType({
    "read": "read", "not_found": "not found", "refused": "refused", "not_followed": "not followed",
    "not_reached": "not reached"})
# Why names were left, as the reader and the prompts are told; "finished" says nothing.
STOPS: Final[Mapping[Stop, str]] = MappingProxyType({
    "reads_used_up": "the limit of members for one request was reached",
    "levels": "the limit of levels was reached",
    "refused_names": "two names were refused",
    "logon_refused": "the z/OS logon is blocked",
    "source_busy": "z/OS gave no answer twice",
    "source_off": "z/OS cannot be read now",
    "time": "the time allowed for live reads ran out",
    "too_much": "the members hold more statements than one request follows",
})
_REFUSED_CODES: Final = frozenset({"denied", "invalid_request", "not_readable"})
_STOP_CODES: Final[Mapping[str, Stop]] = MappingProxyType({
    "logon_failed": "logon_refused", "names_held": "refused_names", "unauthorized": "source_off",
    "tls_error": "source_off", "not_configured": "source_off", "dry_run": "source_off"})
# What a member writes is shown in these characters only: it can open no frame, tag or list line.
_NOT_SHOWN: Final = re.compile(r"[^A-Za-z0-9#$@&%._()*+=',/ -]")
WRITTEN_MAX: Final = 80
_NOT_GIVEN: Final = frozenset({"not_found", "not_readable"})  # the search goes on in the next library

OFFER: Final = (
    'dataset_read also takes "with_members": true beside "dataset", once in this investigation and in a reply '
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
OPEN_END: Final = "the system's own libraries, which are not known here, were not searched"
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
    "Nothing is known of what a name above holds when it was not read: say that it was not read, and never state its "
    "content. The names are given with the changed values already filled in."
)
LINE: Final = "Read {root} and {used} it uses."
LINE_NONE: Final = "Read {root}, and none of the members it uses."
SUMMARY: Final = "What {root} uses, and where each name stands"


@dataclass(frozen=True)
class Limits:
    """What one call may still use. "refused_names" are those of earlier calls."""

    reads: int = READS_MAX
    levels: int = LEVELS_MAX
    refused_names: int = 0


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

    def text(self) -> str:
        """The entry as one line."""
        why = NOT_FOLLOWED.get(self.reason, "").format(detail=self.detail) if self.state == "not_followed" else (
            STOPS.get(self.reason, "") if self.state == "not_reached" else "")  # type: ignore[call-overload]
        why = why or (ZosObservation._TEXTS[self.reason][1] if self.reason in ZosObservation._TEXTS else "")
        reasons = ", ".join(one for one in (why, self.note) if one)
        more = MORE_PLACES.format(count=self.places - 1) if self.places > 1 else ""
        return ENTRY.format(
            name=self.name, state=STATES[self.state], reason=f" ({reasons})" if reasons else "",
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
            *(one.text() for one in self.entries if one.reason not in BY_RULE),
            *([LEFT_OUT.format(count=self.left_out)] if self.left_out else []),
            *([CHANGED_HEADING] if self.changed else []),
            *(CHANGED.format(symbol=one.symbol, value=_shown(one.value), default=_shown(one.default), member=one.found_in, line=one.line)
              for one in self.changed),
            *(BY_RULE_TEXTS[reason].format(names=_some(names)) for reason, names in ruled.items() if names),
            OWN_TEXT, *([STOPPED.format(why=STOPS[self.stop])] if self.stop != "finished" else []),
        ])

    def statement(self) -> str:
        """The section of the planning prompt and of the answer prompt."""
        return "\n".join([HEADING.format(root=self.root), self.map_text(), RULE])

    def paragraph(self) -> str:
        """What the reader sees after the list of reads: one line, and the map folded beneath."""
        short = self.root.partition("(")[2].removesuffix(")") or self.root
        used = len(self.of("read")) - 1
        parts = [LINE.format(root=short, used=f"{used} member{'' if used == 1 else 's'}") if used > 0
                 else LINE_NONE.format(root=short)]
        for state in ("not_found", "refused", "not_reached", "not_followed"):
            names = list(dict.fromkeys(one.name for one in self.entries if one.state == state and one.reason not in BY_RULE))
            if names:
                parts.append(f"{len(names)} {STATES[state]}: {_some(names, 3)}.")
        if self.stop != "finished":
            parts.append(STOPPED.format(why=STOPS[self.stop]))
        safe = self.map_text().replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        fence = "~~~"
        return (f"{' '.join(parts)}\n\n<details>\n<summary>{SUMMARY.format(root=short)}</summary>\n\n"
                f"{fence}\n{safe}\n{fence}\n</details>")

    def names(self) -> str:
        """The exact names code established, each of which counts as named to a later read."""
        return "\n".join(one.name for one in self.entries if one.state != "not_followed")


def _shown(written: str) -> str:
    return _NOT_SHOWN.sub("?", written[:WRITTEN_MAX])


def _some(names: Sequence[str], most: int = NAMES_SHOWN_MAX) -> str:
    more = AND_MORE.format(count=len(names) - most) if len(names) > most else ""
    return ", ".join(names[:most]) + more


def site_of(site: SiteMap | None, systems: Sequence[System], target: str) -> Site:
    """What the site map gives for reading on from "target": the one system whose library it is, else
    the turn's one system; nothing when that is not one."""
    if site is None:
        return Site()
    library = target.partition("(")[0]
    of = [one for one in site.systems if any(library in site.libraries(role, one) for role in site.roles)]
    of = of if len(of) == 1 else [one for one in systems if one in of] if of else list(systems)
    if len(of) != 1:
        return Site()
    orders = {role.name: site.libraries(role, of[0]) for role in site.roles}
    return Site(of[0].symbols, next((orders[role.name] for role in site.roles if role.called("PROCLIB")), ()),
                tuple(orders.values()))


@dataclass(frozen=True)
class _Next:
    """One text still to be read through for names."""

    target: str
    path: tuple[str, ...]
    what: What | None = None
    scope: Scope | None = None
    libraries: tuple[str, ...] = ()


@dataclass
class _Walk:
    """The decisions of one call, without a wait: a generator hands out each read to make."""

    site: Site
    limits: Limits
    seen: dict[str, ZosObservation]
    entries: dict[tuple[str, str, str], Entry] = field(default_factory=dict)
    queue: deque[_Next] = field(default_factory=deque)
    changed: list[Changed] = field(default_factory=list)
    stop: Stop = "finished"
    refused: int = 0
    unanswered: int = 0
    reads: int = 0
    left_out: int = 0

    def enter(self, one: Entry) -> None:
        key = (one.name, one.state, one.detail)
        known = self.entries.get(key)
        if known is not None:
            self.entries[key] = replace(known, places=known.places + 1)
        elif len(self.entries) < ENTRIES_MAX or one.state == "read":
            self.entries[key] = one
        else:
            self.left_out += 1

    def note(self, observation: ZosObservation) -> None:
        """What one read says of going on."""
        self.reads += 1
        code = observation.code or ""
        if observation.has_content:
            return
        self.refused += code in _REFUSED_CODES
        self.unanswered += code in ("timeout", "upstream_error", "tool_error")
        if code in _STOP_CODES:
            self.stop = _STOP_CODES[code]
        elif self.refused >= REFUSED_NAMES_MAX:
            self.stop = "refused_names"
        elif self.unanswered >= NO_ANSWERS_MAX:
            self.stop = "source_busy"

    def fetch(self, one: Reference, path: tuple[str, ...]) -> Generator[tuple[str, Reference], ZosObservation | None,
                                                                    tuple[str, ZosObservation] | None]:
        """Read what one name stands for in its search order. The first library that holds it is the
        one in use, so the search ends at a library that is not known or could not be asked."""
        level = len(path) + 1
        base = Entry(_shown(one.written), "not_followed", one.reason, _shown(one.detail), _shown(one.how), one.found_in,
                     one.line, level)
        if one.reason:
            self.enter(base)
            return None
        passed: list[str] = []

        def ended(state: State, reason: str, name: str, *notes: str) -> None:
            before = [PASSED.format(names=_some(passed))] if passed and name not in passed else []
            self.enter(replace(base, name=name, state=state, reason=reason, note=", ".join([*before, *notes])))

        for library in one.libraries:
            if library is None:
                ended("not_followed", "order", one.member)
                return None
            target = f"{library}({one.member})"
            if target in path:
                ended("read", "", target)
                return None
            observation = self.seen.get(target)
            if observation is None:
                stop: Stop | None = (
                    self.stop if self.stop != "finished" else "levels" if level > self.limits.levels
                    else "reads_used_up" if self.reads >= self.limits.reads else None)
                if stop is None:
                    observation = yield target, one
                    if observation is None:
                        self.stop = stop = "time"
                    else:
                        self.seen[target] = observation
                        self.note(observation)
                if observation is None:
                    ended("not_reached", stop or "time", target)
                    return None
            if observation.has_content:
                ended("read", "", target, *([PART] if observation.outcome == "truncated" else []))
                return target, observation
            code = observation.code or ""
            if code not in _NOT_GIVEN:
                ended("refused" if observation.outcome == "denied" or code in _STOP_CODES else "not_reached", code, target)
                return None
            passed.append(target)
        ended("not_found", observation.code or "" if observation else "", passed[0],
              *([f"also asked for: {_some(passed[1:])}"] if passed[1:] else []), *([OPEN_END] if one.open_end else []))
        return None

    def run(self, root: str) -> Generator[tuple[str, Reference], ZosObservation | None]:
        library, _, member = root.partition("(")
        asked = Reference("", root, "", 0, member.removesuffix(")"), (library,))
        if member:
            found = yield from self.fetch(asked, ())
        else:  # a sequential data set: its one name is the whole of it
            observation = self.seen.get(root) or (yield root, asked)
            if observation is not None and root not in self.seen:
                self.note(observation)
            self.enter(Entry(root, "read" if observation and observation.has_content else "not_reached",
                             observation.code or "" if observation else "time"))
            found = (root, observation) if observation and observation.has_content else None
        if found is not None:
            self.queue.append(_Next(root, (root,)))
            self.seen[root] = found[1]
        while self.queue:
            yield from self.through(self.queue.popleft())
        leftover = next((one.reason for one in self.entries.values() if one.state == "not_reached"
                         and one.reason in ("reads_used_up", "levels")), None)
        if self.stop == "finished" and leftover is not None:
            self.stop = "reads_used_up" if leftover == "reads_used_up" else "levels"

    def through(self, one: _Next) -> Generator[tuple[str, Reference], ZosObservation | None]:
        """Every name of one text. An INCLUDE's text goes in at its place; a procedure or another
        member is read at once and gone through after this text is done."""
        body = self.seen[one.target].body.removesuffix(LIVE_CAP_MARKER).removesuffix(TRUNCATION_SUFFIX)
        what = one.what if one.what == "procedure" else what_is(one.target, body)
        scope = one.scope or Scope()
        scope.changed = self.changed
        reading = read(body, what, one.target, self.site, scope, one.libraries)
        brought: tuple[str, str] | None = None
        paths = {one.target: one.path}
        try:
            while True:
                reference = reading.send(brought)
                brought = None
                path = paths[reference.found_in]
                found = yield from self.fetch(reference, path)
                if found is None:
                    continue
                target, observation = found
                if reference.how == "INCLUDE":
                    paths[target] = (*path, target)
                    brought = (target, observation.body)
                elif reference.what == "procedure" or reference.what in ("ieasys", "rexx"):
                    order = tuple(name for name in reference.libraries if name is not None)
                    self.queue.append(_Next(target, (*path, target), reference.what, reference.scope, order))
        except StopIteration:
            pass
        except TooMuch:
            self.stop = "too_much"
            self.queue.clear()


def _step(steps: Generator[tuple[str, Reference], ZosObservation | None], answer: ZosObservation | None,
          ) -> tuple[str, Reference] | None:
    try:
        return steps.send(answer)
    except StopIteration:
        return None


def refused_among(made: Iterable[ZosObservation]) -> int:
    """How many names z/OS or the approved list refused among these reads."""
    return sum(one.code in _REFUSED_CODES for one in made)


async def follow(
    root: str, read_one: Callable[[str, str], Awaitable[ZosObservation]], *, site: Site | None = None,
    held: Iterable[ZosObservation] = (), limits: Limits | None = None, more_time: Callable[[], bool] = lambda: True,
    on_read: Callable[[str, Reference], None] | None = None,
) -> Followed:
    """Read "root" and the members it uses. "read_one(tool, target)" makes one read with every check
    of an ordinary one, and is awaited alone; no read starts once "more_time" is false. "held" are the
    reads made before: none is made again, and the text of one is gone through. "on_read" is told the
    name and where it stands just before each read. Nothing is repeated after a failure."""
    limits = limits or Limits()
    walk = _Walk(site or Site(), limits, {one.target: one for one in held if one.tool == TOOL}, refused=limits.refused_names)
    made: list[ZosObservation] = []
    steps = walk.run(root)
    answer: ZosObservation | None = None
    # A large member is read through beside the event loop, which other turns share.
    while (wanted := await asyncio.to_thread(_step, steps, answer)) is not None:
        answer = None
        if more_time():
            if on_read is not None:
                on_read(*wanted)
            answer = await read_one(TOOL, wanted[0])
            made.append(answer)
    return Followed(root, tuple(made), tuple(walk.entries.values()), tuple(dict.fromkeys(walk.changed)), walk.stop,
                    walk.refused, walk.left_out)


def taken(args: Mapping[str, Any] | None) -> tuple[Mapping[str, Any] | None, bool]:
    """The arguments of a dataset_read without the member argument, and whether it asks for the
    members; an argument of another value stays, and is refused as one that is not known."""
    if args is None or args.get(ARGUMENT) is not True:
        return args, False
    return {key: value for key, value in args.items() if key != ARGUMENT}, True
