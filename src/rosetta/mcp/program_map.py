# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The call map of a program (ADR-0033): from one program to those that it calls, level by level, in one session, each
read once by the program reader. A library's directory says where a program is, so none is asked for that is not there."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from rosetta.mcp import bridge, program_text
from rosetta.mcp.backend import ZosBackend
from rosetta.mcp.refused_names import AskedName
from rosetta.program_reader import asked as request
from rosetta.program_reader import links
from rosetta.program_reader.enterprise_cobol.views import Link
from rosetta.tool_names import MAP_TOOL as TOOL

PROGRAMS_MAX: Final = 20
STEP_S: Final = 1.0  # with less time than this no further program is begun
PLACES_MAX: Final = 6  # of one call
LINES_MAX: Final = 60  # of one program, and of one list
_ORDER: Final = {"show": "links", "section": "", "offset": 0, "there": "", "room": 1 << 20}
# After these nothing more is asked of z/OS in this request.
_ENDS: Final = frozenset({bridge.TIMEOUT, bridge.LOGON_FAILED, bridge.TLS_ERROR, bridge.NAMES_HELD})

# What the map says (PROPOSED 2026-12-27, PENDING THE MAINTAINER).
HEAD: Final = "Call map of {target}. Programs read: {read}. Libraries searched for the programs that are called, in this order: {libraries}."
LEGEND: Final = (
    "It shows what stands in the load modules, not what ran. A number behind -> is the program below with that number. ? marks what is not certain: "
    "of a call by a field, only the names are told that the program itself puts there. 'Called by' counts the programs of this map only; "
    "no other program was searched for callers."
)
WHY: Final[Mapping[str, str]] = {
    bridge.DENIED: "the lists of this connector do not permit it",
    bridge.NOT_FOUND: "z/OS did not give it: it does not exist, or the z/OS user may not read it",
    bridge.NOT_READABLE: "z/OS did not give it: it does not exist, or the z/OS user may not read it",
    bridge.NOT_CATALOGED: "z/OS did not give it: it does not exist, or the z/OS user may not read it",
    bridge.NAMES_HELD: "too many names were refused a short time ago",
    bridge.NOT_ONLINE: "it is not on disk",
    bridge.TIMEOUT: "the time was over",
    "program_object": "it is a program object, whose layout is not published",
    "not_a_program": "it is no load module",
    "program_not_whole": "it did not arrive whole",
    "program_too_large": "it is too large or takes too long to be read",
}
FAILED: Final = "the read failed"
NOT_THERE: Final = "not in the libraries searched"
NO_MEMBER: Final = "this is no name of a member"
LIMIT: Final = "the limit of {most} programs was reached"
NO_TIME: Final = "no time was left"
UNKNOWN: Final = "the name is not known"
TABLES: Final = "the tables stand in the DBRM and in DB2, not in the program"


@dataclass(slots=True)
class _Library:
    name: str
    why: str = ""  # nothing is read from it
    members: frozenset[str] | None = None
    whole: bool = True
    closed: str = ""  # z/OS refused one of its members: no other one is asked for


@dataclass(slots=True)
class _Program:
    number: int
    name: str
    library: str
    facts: dict[str, Any]
    to: dict[str, str] = field(default_factory=dict)  # the program or the reason behind each name it calls
    callers: list[int] = field(default_factory=list)


def _list_of(library: str) -> AskedName:
    """The list of a library as a source of its own: that it was given does not show that a member may be read."""
    return AskedName(f"{library}(*)", f"{library}(*)")


class _Walk:
    def __init__(self, backend: ZosBackend, config: bridge.FTPConfig, wanted: request.MapAsked, caller: str | None, clock: Callable[[], float]) -> None:
        self.backend, self.config, self.clock = backend, config, clock
        self.caller = caller if bridge.DATASETS in config.security_product_decides else None
        call = bridge.current_call_deadline()
        self.until = clock() + (program_text.READ_MAX_S if call is None else call.remaining() - program_text.MARGIN_S)
        self.libraries = [_Library(bridge.parse_dataset_target(one)[0]) for one in wanted.libraries]
        self.programs: list[_Program] = []
        self.found: dict[tuple[str, str], _Program | str] = {}
        self.over = ""  # why nothing more is read

    def left(self) -> float:
        return self.until - self.clock()

    def ask[T](self, name: AskedName, call: Callable[[], T]) -> tuple[T | None, dict[str, Any]]:
        """What z/OS gives, or the error result. Each name goes through the limits on refused names."""
        got: list[T] = []

        def send() -> dict[str, Any]:
            try:
                got.append(call())
                return {"isError": False}
            except Exception as exc:  # noqa: BLE001 — mapped to stable codes
                return bridge._failure(exc)

        result = send() if self.caller is None else bridge.send_unlisted(self.config, name, self.caller, send)
        return (got[0] if got else None), result

    def why(self, result: Mapping[str, Any]) -> str:
        code = getattr(result, "code", "")
        said = WHY.get(code, FAILED)
        if code in _ENDS or code not in WHY:  # a session that failed in a way not known here gives no other program
            self.over = self.over or said
        return said

    # --- the libraries

    def holds(self, library: _Library, member: str) -> bool:
        if library.members is None and not library.why:
            self.look_into(library)
        if library.why or library.members is None:
            return False
        if member in library.members or library.whole:
            return member in library.members
        listing, result = self.ask(_list_of(library.name), lambda: self.backend.list_members(library.name, member))
        if listing is None:
            self.why(result)
            return False
        return any(row.name == member for row in listing.rows)

    def look_into(self, library: _Library) -> None:
        name = library.name
        try:
            bridge._check_member_list_policy(self.config, name, None)
        except Exception as exc:  # noqa: BLE001 — mapped to stable codes
            library.why = self.why(bridge._failure(exc))
            return

        def look() -> tuple[dict[str, Any] | None, Any]:
            refusal = program_text.no_load_library(self.backend, name)
            listed = refusal is None or getattr(refusal, "code", "") == "program_object"
            return refusal, self.backend.list_members(name, None) if listed else None

        seen, result = self.ask(_list_of(name), look)
        if seen is None:
            library.why = self.why(result)
            return
        refusal, listing = seen
        if refusal is not None:
            library.closed = self.why(refusal)
        if listing is None:
            library.why = library.closed
            return
        library.members = frozenset(row.name for row in listing.rows)
        library.whole = not listing.stopped and not listing.left_out

    # --- the programs

    def read(self, dsn: str, member: str, *, look: bool = False) -> dict[str, Any]:
        """The facts of one program, or an error result. `look`: at the library's own entry first."""
        try:
            bridge._check_dataset_policy(self.config, dsn, member)
        except Exception as exc:  # noqa: BLE001 — mapped to stable codes
            return bridge._failure(exc)
        if not program_text.READERS.acquire(timeout=max(0.0, self.left())):
            return bridge._failure(TimeoutError("other programs are being read"))
        try:
            data, size = bytearray(), 0

            def take(chunk: bytes) -> bool:
                nonlocal size
                size += len(chunk)
                if size <= program_text.MEMBER_MAX_BYTES:
                    data.extend(chunk)
                return True  # to its end: a transfer that is stopped ends the session, which the next program needs

            def transfer() -> str | dict[str, Any]:
                if look and (refusal := program_text.no_load_library(self.backend, dsn)) is not None:
                    return refusal
                return self.backend.stream_dataset(dsn, member, take, deadline=self.clock() + min(self.config.spool_stream_max_s, self.left()),
                                                   timeout_s=self.config.timeout_s, clock=self.clock, binary=True)

            ended, result = self.ask(AskedName(bridge.canonical_dataset_name(dsn, member), dsn), transfer)
            if ended is None or isinstance(ended, dict):
                return result if ended is None else ended
            if ended != "complete":
                return bridge._failure(TimeoutError("the program did not arrive in time"))
            if size > program_text.MEMBER_MAX_BYTES:
                return program_text.refused("program_too_large")
            # One slow program leaves half of the time to the others.
            answer = program_text.told(self.config, bridge.canonical_dataset_name(dsn, member), bytes(data), {"name": member, **_ORDER}, max(self.left() / 2, STEP_S))
        finally:
            program_text.READERS.release()
        return program_text.refused(answer["code"]) if "code" in answer else {"isError": False, "facts": links.read(answer["text"])}

    def follow(self, name: str, caller: _Program) -> str:
        """The number of the program that a name leads to, read now if it was not yet; else why it is not followed."""
        if not bridge._MEMBER_RE.fullmatch(name):
            return NO_MEMBER
        for library in self.libraries:
            known = self.found.get((library.name, name))
            if known is None and self.over:
                return self.over
            if known is None and not self.holds(library, name):
                if self.over:
                    return self.over
                continue
            if known is None:
                known = self.found[library.name, name] = self.begin(library, name)
            if isinstance(known, str):
                return known
            if caller.number not in known.callers:
                known.callers.append(caller.number)
            return str(known.number)
        return NOT_THERE

    def begin(self, library: _Library, name: str) -> _Program | str:
        if library.closed or self.over:
            return library.closed or self.over
        if len(self.programs) >= PROGRAMS_MAX:
            return LIMIT.format(most=PROGRAMS_MAX)
        if self.left() < STEP_S:
            self.over = NO_TIME
            return NO_TIME
        read = self.read(library.name, name)
        if read["isError"]:
            said = self.why(read)
            if getattr(read, "code", "") in (bridge.NOT_FOUND, bridge.NOT_READABLE):
                library.closed = said
            return said
        return self.add(name, library.name, read["facts"])

    def add(self, name: str, library: str, facts: dict[str, Any]) -> _Program:
        program = _Program(len(self.programs) + 1, name, library, facts)
        self.programs.append(program)
        return program

    def run(self, first: _Program) -> None:
        self.found[first.library, first.name] = first
        waiting = deque([first])
        while waiting:
            program = waiting.popleft()
            inside = set(program.facts["inside"])
            for section in program.facts["sections"]:
                for link in section["links"]:
                    if not link.to or link.to in program.to or not _leads(link) or link.to.startswith(links.RUN_TIME):
                        continue
                    if link.to in inside and not link.by and not link.how.startswith("CICS"):
                        continue
                    before = len(self.programs)
                    program.to[link.to] = self.follow(link.to, program)
                    waiting.extend(self.programs[before:])


def _leads(link: Link) -> bool:
    """Whether it names a program, and not a file, a map or a statement of SQL."""
    return link.how in ("CALL", "LINK", "XCTL", "LOAD", "ATTACH", "CICS LINK", "CICS XCTL", "CICS LOAD")


def _places(them: list[Link], section: str) -> str:
    return "at " + ", ".join(f"{section}+{one.at:04X}" for one in them[:PLACES_MAX]) + (f" and {len(them) - PLACES_MAX} more" if len(them) > PLACES_MAX else "")


def _grouped(found: list[Link]) -> list[list[Link]]:
    groups: dict[tuple[str, str, str, bool], list[Link]] = {}
    for one in found:
        groups.setdefault((one.how, one.to, one.by, one.sure), []).append(one)
    return list(groups.values())


def _lines(program: _Program) -> list[str]:
    facts, inside = program.facts, set(program.facts["inside"])
    made = [f"{one['name'] or '(no name)'}{f' ({one['made']})' if one['made'] else ''}" for one in facts["sections"]]
    called = f", called by {', '.join(map(str, program.callers))}" if program.callers else ""
    out, run_time = [f"{program.number}. {program.name} in {program.library}{called}. Sections: {', '.join(made[:LINES_MAX]) or 'none'}{f' and {len(made) - LINES_MAX} more' if len(made) > LINES_MAX else ''}"], set[str]()
    lines: list[str] = []
    for section in facts["sections"]:
        name = section["name"] or "(no name)"
        for them in _grouped([one for one in section["links"] if _leads(one)]):
            one = them[0]
            if one.to.startswith(links.RUN_TIME):
                run_time.add(one.to)
                continue
            doubt = "" if one.sure else " ?"
            by = f" by {one.by}" if one.by else ""
            if not one.to:
                lines.append(f"{one.how}{by} {_places(them, name)}{doubt} -> not followed: {UNKNOWN}")
                continue
            to = program.to.get(one.to, "")
            where = "in this program" if one.to in inside and not to else to if to.isdigit() else f"not followed: {to}"
            lines.append(f"{one.how} {one.to}{by} {_places(them, name)}{doubt} -> {where}")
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
            lines.append(f"Files of {name} by DD name: {'; '.join(section['files'][:LINES_MAX])}")
        if section["more"]:
            lines.append(f"{name}: {section['more']} more calls and files are not shown")
    if len(lines) > LINES_MAX:
        lines[LINES_MAX:] = [f"and {len(lines) - LINES_MAX} more lines; zos_program_text shows them"]
    if needs := [one for one in facts["needs"] if not one.startswith(links.RUN_TIME)]:
        lines.append(f"Names it needs from outside, with no call seen: {', '.join(needs[:LINES_MAX])}")
    if run_time := run_time | {one for one in facts["needs"] if one.startswith(links.RUN_TIME)}:
        lines.append(f"Run-time library, CICS or DB2, not followed: {', '.join(sorted(run_time)[:LINES_MAX])}")
    if facts["left"]:
        lines.append(f"Not looked through, too long or no time: {', '.join(one or '(no name)' for one in facts['left'][:LINES_MAX])}")
    return out + [f"   {one}" for one in lines or ["no call and no file was found"]]


def program_map(
    backend: ZosBackend, config: bridge.FTPConfig, args: Mapping[str, Any], caller: str | None, *, clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """The text of the map. An error only when the first program is not read; of every other one the map says why."""
    try:
        wanted = request.map_asked(args)
        if wanted is None:
            raise bridge._InvalidParamsError("no call map is asked for")
        dsn, member = bridge._check_dataset_policy(config, wanted.library, wanted.member)
        assert member is not None
        walk = _Walk(backend, config, wanted, caller, clock)
        first = walk.read(dsn, member, look=True)
        if first["isError"]:
            return first
        walk.run(walk.add(member, dsn, first["facts"]))
        out = [HEAD.format(target=bridge.canonical_dataset_name(dsn, member), read=len(walk.programs), libraries=", ".join(one.name for one in walk.libraries)), LEGEND]
        out += [f"Not searched: {one.name}, {one.why}." for one in walk.libraries if one.why]
        for program in walk.programs:
            out += _lines(program)
        room = bridge._spool_budget(config.max_bytes)[0] // 2
        text = "\n".join(out)
        whole = len(text) <= room
        if not whole:
            text = text[:room].rpartition("\n")[0]
        followed = not walk.over and all(said != LIMIT.format(most=PROGRAMS_MAX) for program in walk.programs for said in program.to.values())
        return {**bridge._tool_result(text, frame_tool=TOOL, frame_target=bridge.canonical_dataset_name(dsn, member)),
                "structuredContent": {"truncated": not (whole and followed and not any(program.facts["left"] for program in walk.programs))}}
    except Exception as exc:  # noqa: BLE001 — mapped to stable codes
        return bridge._failure(exc)
