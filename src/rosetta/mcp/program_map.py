# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The call map of a program (ADR-0033): from one program to those that it calls, level by level, in one session, each
read once by the program reader. A library's directory says where a program is, so none is asked for that is not there."""

from __future__ import annotations

import contextlib
import sys
import time
from collections import deque
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Final, cast

from rosetta.mcp import bridge, program_text, read_rows
from rosetta.mcp.backend import MemberListing, MemberRow, ZosBackend
from rosetta.mcp.refused_names import AskedName
from rosetta.program_reader import asked as request
from rosetta.program_reader import chart, links
from rosetta.program_reader.enterprise_cobol.views import HERE, OPEN, Link
from rosetta.program_reader.text import first
from rosetta.tool_names import MAP_TOOL as TOOL

PROGRAMS_MAX: Final = 20
STEP_S: Final = 1.0  # with less time than this no further list or program is begun
PLACES_MAX: Final = 6  # of one call
LINES_MAX: Final = 60  # of one program, and of one list
BINDER: Final = "IEWBLIT"  # a name of the binder's own, which every program with Language Environment leaves open
_ORDER: Final = {"show": "links", "section": "", "offset": 0, "there": "", "room": 1 << 20}

# What the map says (PROPOSED 2026-12-27, PENDING THE MAINTAINER).
HEAD: Final = "Call map of {target}. Programs read: {read}. Libraries for the programs that are called, in this order: {libraries}."
LEGEND: Final = (
    "It shows what stands in the load modules, not what ran. A number behind -> is the program below with that number. ? marks what is not certain: "
    "of a call by a field, only the names are told that the program itself puts there; of a name left open, the binder put no address there, and the program is "
    "looked for by its name. 'Called by' counts the programs of this map only, with ? where only such calls lead there; no other program was searched for callers."
)
_NOT_GIVEN: Final = "z/OS did not give it: for example it does not exist, or the z/OS user may not read it"
# Why one program or library was not read, by the code of what was answered for it.
WHY: Final[Mapping[str, str]] = {
    bridge.DENIED: "the lists of this connector do not permit it",
    bridge.NOT_FOUND: _NOT_GIVEN,
    bridge.NOT_READABLE: _NOT_GIVEN,
    bridge.NOT_CATALOGED: _NOT_GIVEN,
    bridge.NAMES_HELD: "too many names were refused a short time ago",
    bridge.NOT_ASKED: "not asked for: names were refused a short time ago, and nobody gave this one",
    bridge.NOT_ONLINE: "it is not on disk, or its entry does not say so",
    bridge.TIMEOUT: "the time for it was over",
    "not_a_program": "it is no load module that can be read",
    "program_not_whole": "it did not arrive whole",
    "program_too_large": "it is too large, or the time was too short to read it",
}
FAILED: Final = "the read failed"
NO_LIBRARY: Final = "its entry does not show a load library"
NOT_THERE: Final = "not in the libraries searched"
NO_MEMBER: Final = "this is no name of a member"
UNKNOWN: Final = "the name is not known"
TABLES: Final = "the tables stand in the DBRM and in DB2, not in the program"
NO_ANSWER: Final = "its list is not whole, and the question for one name was not answered"
# Why something was not asked for: nothing is known of it then, and the map is not whole.
LIMIT: Final = "the limit of {most} programs was reached"
FOREIGN: Final = "in {library}, for which no source library is known"
NO_TIME: Final = "no time was left"
STOPPED: Final = "not asked for: z/OS refused another name in this session"
CLOSED: Final = "not asked for: z/OS did not give another program of this library"
ENDED: Final = "not asked for: a read before it failed or took too long"
NOT_ASKED: Final = frozenset({NO_TIME, STOPPED, CLOSED, ENDED, WHY[bridge.NAMES_HELD], WHY[bridge.NOT_ASKED]})


@dataclass(slots=True)
class _Library:
    name: str
    why: str = ""  # it is not searched
    members: dict[str, MemberRow] | None = None
    text: bool = False  # it holds JCL or sources, no programs
    whole: bool = True
    asked: dict[str, bool | str] = field(default_factory=dict)  # of a list that is not whole: what was asked for by its name
    closed: str = ""  # why no other member of it is read
    missed: str = ""  # why it was not searched for a name that was looked for


@dataclass(slots=True)
class _Program:
    number: int
    name: str
    library: str
    facts: dict[str, Any]
    to: dict[str, _Way] = field(default_factory=dict)  # where each name leads that is not in the program itself
    callers: dict[int, bool] = field(default_factory=dict)  # by their number, and whether one of their calls is certain


@dataclass(frozen=True, slots=True)
class _Way:
    """Where a name leads: to a program of the map, or why to none."""

    program: _Program | None = None
    why: str = ""
    unless: tuple[str, ...] = ()  # libraries in front of the program's own, of which nobody knows whether they have the name
    library: str = ""  # where a program stands that was not read
    elsewhere: bool = False  # it was not found, and something was not searched for it


@dataclass(frozen=True, slots=True)
class Sought:
    """What a search through libraries in their order found. It has three answers: a `library` holds the name; none does; or it is not known, for
    `unless` has libraries that could not be searched, with the reasons: all of them, or those in front of the one that holds the name."""

    library: _Library | None
    unless: Mapping[str, str]


def _nowhere(unless: Mapping[str, str]) -> str:
    return NOT_THERE + (f"; not searched for it: {', '.join(unless)}" if unless else "")


def _list_of(library: str) -> AskedName:
    """The list of a library as a source of its own: that it was given does not show that a member may be read."""
    return AskedName(f"{library}(*)", f"{library}(*)")


class _Walk:
    """`own`: the libraries whose programs are followed, empty: all. `nowhere`: what is said of a program that was not found, from what was not
    searched for it. `step`: for the map of a step, which can run and call programs of the site with any name."""

    def __init__(self, backend: ZosBackend, config: bridge.FTPConfig, libraries: Iterable[str], caller: str | None, clock: Callable[[], float],
                 own: Collection[str] = (), nowhere: Callable[[Mapping[str, str]], str] = _nowhere, step: bool = False, further: bool = False) -> None:
        self.backend, self.config, self.clock, self.further = backend, config, clock, further
        self.caller = caller if bridge.DATASETS in config.security_product_decides else None
        call = bridge.current_call_deadline()
        self.until = clock() + (program_text.READ_MAX_S if call is None else call.remaining() - program_text.MARGIN_S)
        self.known: dict[str, _Library] = {}  # each library once, so that its directory is listed once
        self.libraries = [self.library(bridge.parse_dataset_target(one)[0]) for one in libraries]
        self.own, self.nowhere, self.step = own, nowhere, step
        self.programs: list[_Program] = []
        self.found: dict[tuple[str, str], _Way] = {}
        self.over = ""  # why nothing more is asked of z/OS
        self.cut = False  # something was not asked for, or not answered

    def left(self) -> float:
        return self.until - self.clock()

    def library(self, name: str) -> _Library:
        return self.known.setdefault(name, _Library(name))

    def goes_on(self) -> bool:
        """Whether z/OS may be asked for more."""
        if not self.over and self.left() < STEP_S:
            self.over = NO_TIME
        return not self.over

    def ask[T](self, name: AskedName, call: Callable[[], T | dict[str, Any]]) -> T | bridge.ToolError:
        """What z/OS gives, or the error result, also where `call` returns one: nothing was read then. Each name goes
        through the limits on refused names, and none is asked for that the session would answer itself."""
        got: list[T] = []

        def send() -> dict[str, Any]:
            try:
                given = call()
            except Exception as exc:  # noqa: BLE001 — mapped to stable codes
                return bridge._failure(exc)
            if isinstance(given, bridge.ToolError):
                return given
            got.append(cast(T, given))
            return {"isError": False}

        result = send() if self.caller is None else bridge.send_unlisted(self.config, name, self.caller, send, further=self.further)
        if self.backend.stopped("RETR"):
            self.over = self.over or STOPPED
        return got[0] if got else cast(bridge.ToolError, result)

    def why(self, result: bridge.ToolError) -> str:
        said = WHY.get(result.code, FAILED)
        if self.step and result.code in ("program_too_large", "program_not_whole"):  # with more room or time it could be read
            self.cut = True
        elif result.code in (bridge.NAMES_HELD, bridge.NOT_ASKED):
            self.over, self.cut = said, True
        elif result.code == bridge.TIMEOUT or result.code not in WHY:  # nobody knows what such a session still gives
            self.over, self.cut = self.over or ENDED, True
        return said

    # --- the libraries

    def sought(self, libraries: Iterable[_Library], name: str) -> Sought:
        """The one search for a name: the first library in the order that holds it."""
        unless: dict[str, str] = {}
        for library in libraries:
            held = (library.name, name) in self.found or self.holds(library, name)
            if held is True:
                return Sought(library, unless)
            if held:
                unless[library.name] = held
        return Sought(None, unless)

    def alike(self, name: str, *, ask: bool = True) -> bool:
        """Whether a name is taken for one of the run-time library, of CICS or of DB2, whose names begin alike. A program of the site can have such a
        name too: a step's map looks for it first where the sources are known. Without `ask` only in the lists that are there."""
        if not name.startswith(links.RUN_TIME):
            return False
        return not self.step or not any(self.holds(one, name) is True if ask else name in (one.members or {}) for one in self.libraries if one.name in self.own)

    def holds(self, library: _Library, member: str) -> bool | str:
        """Whether a program stands in a library, or why nobody knows."""
        held = self._holds(library, member)
        if isinstance(held, str):
            library.missed = library.missed or held
        return held

    def _holds(self, library: _Library, member: str) -> bool | str:
        if library.members is None and not library.why:
            self.look_into(library)
        if library.members is None:
            return library.why or self.over
        if member in library.members or library.whole:
            return member in library.members
        if member not in library.asked:
            if self.backend.stopped("LIST"):
                return STOPPED
            if not self.goes_on():
                return self.over
            library.asked[member] = self.named(library, member)
        return library.asked[member]

    def named(self, library: _Library, member: str) -> bool | str:
        listing = self.ask(_list_of(library.name), lambda: self.backend.list_members(library.name, member, until=self.until))
        if isinstance(listing, bridge.ToolError):
            self.why(listing)
        elif rows := [row for row in listing.rows if row.name == member]:
            library.members = {**(library.members or {}), member: rows[0]}
            return True
        elif not listing.stopped and not listing.left_out:
            return False
        self.cut = True
        return NO_ANSWER

    def entry(self, library: _Library) -> dict[str, Any] | None:
        """Why the members of a library are not listed; None for one of its kind on disk."""
        if not library.text:
            return program_text.no_load_library(self.backend, library.name)
        return bridge.entry_for_read(self.config, self.backend, library.name, "ANY")[1]

    def look_into(self, library: _Library) -> None:
        name = library.name
        try:
            bridge._check_member_list_policy(self.config, name, None)
        except Exception as exc:  # noqa: BLE001 — mapped to stable codes
            library.why = self.why(cast(bridge.ToolError, bridge._failure(exc)))
            return
        if self.backend.stopped("LIST"):
            library.why = STOPPED
            return
        if not self.goes_on():
            return

        def look() -> MemberListing | dict[str, Any]:
            return self.entry(library) or self.backend.list_members(name, None, until=self.until)

        listing = self.ask(_list_of(name), look)
        if isinstance(listing, bridge.ToolError):
            library.why = NO_LIBRARY if listing.code == "not_a_program" else self.why(listing)
            return
        library.members = {row.name: row for row in listing.rows}
        library.whole = not listing.stopped and not listing.left_out

    # --- the programs

    def read(self, dsn: str, member: str, *, look: bool = False) -> dict[str, Any] | str | bridge.ToolError:
        """The facts of one program, why nothing of it is told, or an error result. `look`: at the library's own entry first."""
        try:
            bridge._check_dataset_policy(self.config, dsn, member)
            if not program_text.READERS.acquire(timeout=max(0.0, self.left())):
                raise TimeoutError("other programs are being read")
        except Exception as exc:  # noqa: BLE001 — mapped to stable codes
            return bridge._failure(exc)
        try:
            data, size = bytearray(), 0

            def take(chunk: bytes) -> bool:
                nonlocal size
                size += len(chunk)
                if size <= program_text.MEMBER_MAX_BYTES:
                    data.extend(chunk)
                return True  # to its end: a transfer that is stopped ends the session, which the next program needs

            def transfer() -> bool | dict[str, Any]:
                if look and (refusal := program_text.no_load_library(self.backend, dsn)) is not None:
                    return refusal
                if self.backend.stream_dataset(dsn, member, take, deadline=self.clock() + min(self.config.spool_stream_max_s, self.left()),
                                               timeout_s=self.config.timeout_s, clock=self.clock, binary=True) != "complete":
                    raise TimeoutError("the program did not arrive in time")
                return True

            if isinstance(ended := self.ask(AskedName(bridge.canonical_dataset_name(dsn, member), dsn), transfer), bridge.ToolError):
                return ended
            if size > program_text.MEMBER_MAX_BYTES:
                return program_text.refused("program_too_large")
            # One slow program leaves half of the time to the others.
            order = {"name": member, **_ORDER, **({"section": member} if self.step else {})}  # its own section, whatever that is called
            answer = program_text.told(self.config, bridge.canonical_dataset_name(dsn, member), bytes(data), order, max(self.left() / 2, STEP_S))
        finally:
            program_text.READERS.release()
        if "why" in answer:
            return str(answer["why"])
        if "code" not in answer:
            with contextlib.suppress(ValueError):  # longer than the room for it, so it was cut
                return links.read(answer["text"])
        self.cut |= answer.get("code") == "program_too_large"  # with more time it might have been read
        return program_text.refused(answer.get("code", "program_too_large"))

    def text_of(self, dsn: str, member: str) -> tuple[str, bool] | bridge.ToolError:
        """The text of one member, as its statements are read and not as it is shown, and whether that is all of it, or an error result."""
        data, size = bytearray(), 0

        def take(chunk: bytes) -> bool:
            nonlocal size
            size += len(chunk)
            data.extend(chunk[:max(0, self.config.max_bytes - len(data))])
            return True

        def read() -> tuple[str, bool] | dict[str, Any]:
            bridge._check_dataset_policy(self.config, dsn, member)
            if (refused := bridge.entry_for_read(self.config, self.backend, dsn, member)[1]) is not None:
                return refused
            if self.backend.stream_dataset(dsn, member, take, deadline=self.clock() + min(self.config.spool_stream_max_s, self.left()),
                                           timeout_s=self.config.timeout_s, clock=self.clock) != "complete":
                raise TimeoutError("the member did not arrive in time")
            whole = size == len(data)
            text = bridge.blanked_zos_text(data.decode(self.config.encoding, errors="replace"), cut=not whole)
            return text if whole else text.rpartition("\n")[0], whole  # a name of which the end is missing is another name

        return self.ask(AskedName(bridge.canonical_dataset_name(dsn, member), dsn), read)

    def follow(self, name: str, *, first: bool = False) -> _Way:
        """The program that a name leads to, read now if it was not yet; else why it is not followed. What is known
        already is used, also when nothing more is asked for. `first`: the program that a step runs, which is read wherever it is."""
        if not bridge._MEMBER_RE.fullmatch(name):
            return _Way(why=NO_MEMBER)
        sought = self.sought(self.libraries, name)
        unasked = [why for why in sought.unless.values() if why in NOT_ASKED]
        self.cut |= bool(unasked)
        if (library := sought.library) is None:
            return _Way(why=unasked[0] if unasked else self.nowhere(sought.unless), elsewhere=bool(sought.unless))
        if (way := self.found.get((library.name, name))) is None:
            assert library.members is not None
            real = library.members[name].alias_of or name
            if (way := self.found.get((library.name, real))) is None and self.own and not first and library.name not in self.own:
                return _Way(why=FOREIGN.format(library=library.name), library=library.name, unless=tuple(sought.unless))  # not kept: the step can run it later
            way = way or self.begin(library, real)
            self.found[library.name, name] = self.found[library.name, real] = way
        self.cut |= way.why in NOT_ASKED
        return replace(way, unless=tuple(sought.unless))

    def begin(self, library: _Library, name: str) -> _Way:
        there = library.name
        if library.closed or self.over:
            return _Way(why=library.closed or self.over, library=there)
        if len(self.programs) >= PROGRAMS_MAX:
            self.cut = True
            return _Way(why=LIMIT.format(most=PROGRAMS_MAX), library=there)
        if not self.goes_on():
            return _Way(why=self.over, library=there)
        read = self.read(there, name)
        if isinstance(read, str):
            return _Way(why=read, library=there)
        if isinstance(read, bridge.ToolError):
            if read.code in (bridge.NOT_FOUND, bridge.NOT_READABLE):
                library.closed = CLOSED
            elif read.code == bridge.UPSTREAM_ERROR and self.answers(library):
                library.closed, self.cut = CLOSED, True
                return _Way(why=FAILED, library=there)
            return _Way(why=self.why(read), library=there)
        return _Way(self.add(name, there, read))

    def answers(self, library: _Library) -> bool:
        """Whether z/OS still answers after a transfer that failed: then only the programs of that library are left out."""
        return self.goes_on() and not isinstance(self.ask(_list_of(library.name), lambda: self.entry(library) or True), bridge.ToolError)

    def add(self, name: str, library: str, facts: dict[str, Any]) -> _Program:
        program = _Program(len(self.programs) + 1, name, library, facts)
        self.programs.append(program)
        return program

    def run(self, first: _Program) -> None:
        self.found[first.library, first.name] = _Way(first)
        waiting = deque([first])
        while waiting:
            program = waiting.popleft()
            for section in program.facts["sections"]:
                for link in section["links"]:
                    if not link.to or not _leads(link) or link.way == HERE or link.to not in program.to and self.alike(link.to):
                        continue
                    if link.to not in program.to:
                        before = len(self.programs)
                        program.to[link.to] = self.follow(link.to)
                        waiting.extend(self.programs[before:])
                    way = program.to[link.to]
                    if way.program is not None:
                        way.program.callers[program.number] = way.program.callers.get(program.number, False) or not _doubtful(link, way)


def _leads(link: Link) -> bool:
    """Whether it names a program, and not a file, a map or a statement of SQL."""
    return link.how in ("CALL", "LINK", "XCTL", "LOAD", "ATTACH", "CICS LINK", "CICS XCTL", "CICS LOAD")


def _doubtful(link: Link, way: _Way | None = None) -> bool:
    return not link.sure or link.way == OPEN or way is not None and bool(way.unless)


def as_alias(program: _Program, asked: str) -> str:
    """What is said of a program that is asked for by another name than its own, "" for that. The list of its library says which name is its own,
    but not every server marks an alias there; the list in a program object does, and says where the program is entered by it."""
    aliases = program.facts.get("aliases", {})
    own = program.name if asked != program.name else program.facts["own"] if asked in aliases else ""
    return own and f", an alias of {own}, {f'entered at {place}' if (place := aliases.get(asked)) else 'which can have an entry of its own'}"


def _places(them: list[Link], section: str) -> str:
    return "at " + first([f"{section}+{one.at:04X}" for one in them], PLACES_MAX)


def _grouped(found: list[Link]) -> list[list[Link]]:
    """The same call at several places; a certain and a doubtful one are not the same."""
    groups: dict[Link, list[Link]] = {}
    for one in found:
        groups.setdefault(one._replace(at=0), []).append(one)
    return list(groups.values())


def _lines(program: _Program) -> tuple[list[str], bool]:
    """What the map says of one program, and whether that is all that is known of it."""
    facts, whole = program.facts, not program.facts["left"]

    def few(them: list[str], between: str = ", ") -> str:
        nonlocal whole
        whole = whole and len(them) <= LINES_MAX
        return first(them, LINES_MAX, between)

    made = [f"{one['name'] or '(no name)'}{f' ({one['made']})' if one['made'] else ''}" for one in facts["sections"]]
    called = f", called by {', '.join(f'{number}{'' if sure else ' ?'}' for number, sure in program.callers.items())}" if program.callers else ""
    run_time, lines = set[str](), list[str]()
    for section in facts["sections"]:
        name = section["name"] or "(no name)"
        for them in _grouped([one for one in section["links"] if _leads(one)]):
            one = them[0]
            if one.to.startswith(links.RUN_TIME):
                run_time.add(one.to)
                continue
            way = None if one.way == HERE else program.to.get(one.to)
            if one.way == HERE:
                where = "in this program"
            elif way is None:
                where = f"not followed: {UNKNOWN}"
            elif way.program is None:
                where = f"not followed: {way.why}"
            else:
                there = way.program
                where = str(there.number) + as_alias(there, one.to)
                where += f", if it is not in {' or '.join(way.unless)}, not searched for it" if way.unless else ""
            what = " ".join(filter(None, (one.how, one.to, one.by and f"by {one.by}"))) + (", left open," if one.way == OPEN else "")
            lines.append(f"{what} {_places(them, name)}{' ?' if _doubtful(one, way) else ''} -> {where}")
        for them in _grouped([one for one in section["links"] if one.how.startswith("CICS") and not _leads(one)]):
            one = them[0]
            lines.append(f"{one.how} {f'{one.to} by {one.by}' if one.to and one.by else one.to or one.by} {_places(them, name)}{'' if one.sure else ' ?'}")
        dbrms: dict[str, list[Link]] = {}
        for one in section["links"]:
            if one.how == "SQL":
                dbrms.setdefault(one.to, []).append(one)
        for dbrm, them in dbrms.items():
            kinds = ", ".join(sorted({one.by for one in them}))
            lines.append(f"DB2: DBRM {dbrm or 'not known'}, {kinds} {_places(them, name)}{'' if all(one.sure for one in them) else ' ?'}; {TABLES}")
        if section["files"]:
            lines.append(f"Files of {name} by DD name: {few(section['files'], '; ')}")
        if section["more"]:
            whole = False
            lines.append(f"{name}: {section['more']} more calls and files are not shown")
    if len(lines) > LINES_MAX:
        whole = False
        lines[LINES_MAX:] = [f"and {len(lines) - LINES_MAX} more lines; zos_program_text shows them"]
    if needs := [one for one in facts["needs"] if not one.startswith(links.RUN_TIME)]:
        lines.append(f"Names it needs from outside, with no call seen: {few(needs)}")
    if run_time := run_time | {one for one in facts["needs"] if one.startswith(links.RUN_TIME)}:
        lines.append(f"Run-time library, CICS or DB2, not followed: {few(sorted(run_time))}")
    if facts["left"]:
        lines.append(f"Not looked through to the end, so calls and files can be missing: {few([one or '(no name)' for one in facts['left']])}")
    title = f"{program.number}. {program.name} in {program.library}{as_alias(program, program.name)}{called}. Sections: {few(made) or 'none'}"
    return [title, *(f"   {one}" for one in lines or ["no call and no file was found"])], whole


# --- the calls of a map as data (read_rows)

ROWS_MAX: Final = 2000
# The word of the contract for each reason why a program was not read. Any other is what the reader says of a program that it refuses.
WORDS: Final[Mapping[str, str]] = {
    WHY[bridge.DENIED]: "refused", _NOT_GIVEN: "not_readable", WHY[bridge.NOT_ONLINE]: "not_online", WHY[bridge.TIMEOUT]: "limit",
    WHY["program_too_large"]: "limit", WHY["program_not_whole"]: "unavailable", FAILED: "unavailable", NO_MEMBER: "not_found",
    LIMIT.format(most=PROGRAMS_MAX): "limit", NO_TIME: "limit", **dict.fromkeys(NOT_ASKED - {NO_TIME}, "not_asked")}


def row(how: str, name: str, way: _Way, certain: bool, program: str = "", library: str = "") -> dict[str, Any]:
    """One call: of the program that stands first, or of the step itself."""
    if way.program is not None:
        why, to, to_library = "", way.program.name, way.program.library
    else:
        there = way.library and way.why == FOREIGN.format(library=way.library)
        why = "other_library" if there else WORDS.get(way.why) or ("wrong_kind" if way.library else "not_searched" if way.elsewhere else "not_found")
        to, to_library = name if way.library else "", way.library
    return {"program": program, "library": library, "how": how, "name": name, "to": to, "to_library": to_library,
            "certain": certain and not way.unless, "why": why}


def rows_of(walk: _Walk) -> list[dict[str, Any]]:
    """Each call of the programs that were read, in their order. One inside a module leads to that program itself."""
    rows = []
    for program in walk.programs:
        its = {"program": program.name, "library": program.library}
        for link in (link for section in program.facts["sections"] for link in section["links"] if _leads(link)):
            if link.way == HERE:
                rows.append(row(link.how, link.to or link.by, _Way(program), link.sure, **its))
            elif not link.to or link.to not in program.to:  # its name is not in the module, or is taken for one of the run-time library
                rows.append({**row(link.how, link.to, _Way(), not _doubtful(link), **its), "why": "run_time" if link.to else "no_name"})
            else:
                rows.append(row(link.how, link.to, program.to[link.to], not _doubtful(link), **its))
    return rows


def give_rows(walk: _Walk, whole: bool, first: Collection[dict[str, Any]] = ()) -> None:
    def found() -> dict[str, Any]:
        rows = [{key: bridge.marked(value) if isinstance(value, str) else value for key, value in one.items()} for one in (*first, *rows_of(walk))]
        return {"rows": rows[:ROWS_MAX], "whole": whole and len(rows) <= ROWS_MAX}
    read_rows.give(found)


# --- the chart of a map (decision 8)

ALIKE: Final = "not followed, for the names begin like those of the run-time library, CICS or DB2"
NOT_LOOKED: Final = "not looked through to the end, so calls can be missing"
NAMELESS: Final = "the name of the called program is not in the module"
NEEDED: Final = "needed from outside a program, with no call seen"
MORE: Final = "more calls or files than are told of a section"
NOT_SEARCHED: Final = "not searched for every name: {why}"
PROGRAM: Final[chart.Key] = (1,)  # where the map of a program begins: the first one that it reads


def draw(walk: _Walk, sketch: chart.Sketch) -> None:
    """The programs that were read and each call of them that was found, from what the walk holds. A call that stays in its program is none of these."""
    for program in walk.programs:
        sketch.box((program.number,), program.name, *([chart.IN_PART] if program.facts["left"] else []), library=program.library,
                   kind="start" if sketch.start == (program.number,) else "program")
    for program in walk.programs:
        for section in program.facts["sections"]:
            for link in section["links"]:
                if not _leads(link) or link.way == HERE:
                    continue
                if link.to and link.to not in program.to:  # taken for a name of the run-time library
                    sketch.left(ALIKE, f"{link.to} ({link.how} in {program.name})")
                    continue
                call(sketch, (program.number,), program.to[link.to] if link.to else _Way(why=UNKNOWN), link.to, "" if link.how == "CALL" else link.how, not link.sure or link.way == OPEN)


def call(sketch: chart.Sketch, start: chart.Key, way: _Way, name: str, says: str, doubtful: bool) -> None:
    """The arrow of one call, and the box of a program that was not read."""
    sure = not doubtful and not way.unless
    if way.program is not None:
        sketch.arrow(start, (way.program.number,), ", ".join(filter(None, (says, "" if name == way.program.name else f"as {name}"))), sure)
        return
    state = chart.NOT_READ if way.library else chart.NO_NAME if not name else chart.NOT_SOUGHT if way.why in NOT_ASKED else chart.NOT_FOUND
    end = sketch.box(("gone", name, way.library, state, *(() if name else start)), *([name] if name else []), state, library=way.library, kind="gone")
    sketch.arrow(start, end, says, sure and bool(name))


def _points(walk: _Walk, sketch: chart.Sketch) -> None:
    """What the map of a program does not know. That of a step has it in one place of its own."""
    for library in walk.known.values():
        if why := library.why or library.missed:
            sketch.left(NOT_SEARCHED.format(why=why), library.name)
    for program in walk.programs:
        sections = [(section["name"] or "(no name)", section) for section in program.facts["sections"]]
        sketch.left_of(NAMELESS, [f"{link.how} at {name}+{link.at:04X} of {program.name}{f' by {link.by}' if link.by else ''}"
                                  for name, section in sections for link in section["links"] if _leads(link) and link.way != HERE and not link.to])
        for name, way in program.to.items():
            if way.program is None:
                sketch.left(way.why, f"{name} (of {program.name})")
        sketch.left_of(NOT_LOOKED, [f"{one or '(no name)'} of {program.name}" for one in program.facts["left"]])
        sketch.left_of(NEEDED, [f"{one} ({program.name})" for one in program.facts["needs"] if not one.startswith((*links.RUN_TIME, BINDER))])
        sketch.left_of(MORE, [f"{section['more']} in {name} of {program.name}" for name, section in sections if section["more"]])


def charted(result: dict[str, Any], walk: _Walk, sketch: chart.Sketch, title: str, whole: bool) -> dict[str, Any]:
    """The answer with the chart beside its text. The text is the same with and without one, also when no chart can be made."""
    try:
        draw(walk, sketch)
        if sketch.start == PROGRAM:
            _points(walk, sketch)
        sketch.whole = whole
        made = chart.drawn(sketch, title, bridge.screen_zos_text)
    except Exception as exc:  # noqa: BLE001 — the map is worth more than its picture
        print(f"mcp bridge: a call map has no chart: {type(exc).__name__}", file=sys.stderr, flush=True)
        return result
    return result if made is None else {**result, "structuredContent": {**result["structuredContent"], chart.ARGUMENT: made.facts()}}


def program_map(
    backend: ZosBackend, config: bridge.FTPConfig, args: Mapping[str, Any], caller: str | None, *, clock: Callable[[], float] = time.monotonic,
    further: bool = False,
) -> dict[str, Any]:
    """The text of the map. An error only when the first program is not read; of every other one the map says why. `further`: nobody gave
    its names, so each of them has half of the limits on refused names."""
    try:
        wanted = request.map_asked(args)
        if wanted is None:
            raise bridge._InvalidParamsError("no call map is asked for")
        dsn, member = bridge._check_dataset_policy(config, wanted.library, wanted.member)
        assert member is not None
        walk = _Walk(backend, config, wanted.libraries, caller, clock, further=further)
        read = walk.read(dsn, member, look=True)
        if isinstance(read, bridge.ToolError):
            return read
        target = bridge.canonical_dataset_name(dsn, member)
        if isinstance(read, str):
            read_rows.give(lambda: {"why": "wrong_kind"})
            return program_text.not_read(TOOL, target, read)
        walk.run(walk.add(member, dsn, read))
        out = [HEAD.format(target=target, read=len(walk.programs), libraries=", ".join(one.name for one in walk.libraries)), LEGEND]
        out += [f"Not searched: {one.name}, {one.why}." for one in walk.libraries if one.why]
        out += [f"Not searched for every name: {one.name}, {NO_ANSWER}." for one in walk.libraries if NO_ANSWER in one.asked.values()]
        whole = not walk.cut
        for program in walk.programs:
            lines, all_of_it = _lines(program)
            out += lines
            whole &= all_of_it
        give_rows(walk, whole)
        room = bridge._spool_budget(config.max_bytes)[0] // 2
        text = "\n".join(out)
        if len(text) > room:
            whole, text = False, text[:room].rpartition("\n")[0]
        result = {**bridge._tool_result(text, frame_tool=TOOL, frame_target=target),
                  "structuredContent": {"truncated": not whole}}
        return charted(result, walk, chart.Sketch(PROGRAM), target, whole)
    except Exception as exc:  # noqa: BLE001 — mapped to stable codes
        return bridge._failure(exc)
