# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What one program calls and which files, maps and DBRMs it uses, as facts for the call map (ADR-0033): the findings of
the overview, one by one instead of in words."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any, Final

from rosetta.program_reader.enterprise_cobol import is_yours
from rosetta.program_reader.enterprise_cobol.views import HERE, OPEN, Compiled, Link
from rosetta.program_reader.load_module import Section
from rosetta.program_reader.text import Text, maker

# How the names of the run-time libraries of the compilers, of CICS and of DB2 begin: the binder adds their sections.
RUN_TIME: Final = ("CEE", "CELQ", "DFH", "DSN", "EDC", "IBM", "IGZ", "ILB")
FACTS_MAX: Final = 300  # of one section, each kind
SECTIONS_MAX: Final = 200
_BY_SERVICE: Final = re.compile(r"(LINK|XCTL|LOAD|ATTACH)(?: '([^']*)')?( \(at first\))?")
_DAY: Final = re.compile(r"([0-9]{4}) day ([0-9]{3})")
_DYNAMIC: Final = "run-time routine COBVEC+100"  # of COBOL: a CALL by the name in a field
type _OfCobol = tuple[list[Link], list[str], bool, str]  # its calls, its files, whether some can be missing, and when it was compiled


def told(t: Text, until: float, program: str = "") -> tuple[str, bool]:
    """The facts as JSON, and whether every section was looked through to its end. The section with the name of the `program` is told whatever that
    begins like."""
    m = t.m
    own = [s for s in m.sections.values() if s.code and (s.name == program or not (s.name.startswith(RUN_TIME) and s.length))]
    of_cobol: dict[int, _OfCobol] = {}
    late = set[int]()

    def follow(s: Section) -> None:
        if (answer := t.told(s, _ask)) is not None:
            of_cobol[s.number] = answer
        elif is_yours(m, s) and t.until is not None and time.monotonic() > t.until:
            late.add(s.number)
        else:
            t.flow(s.number)

    looked, left = t.look(own[:SECTIONS_MAX], until, follow)
    left += own[SECTIONS_MAX:]
    sections, seen = [], set[str]()
    for s in looked:
        made, when = (maker(s.compilers[0]).partition(" (")[0], _day(s.compilers[0])) if s.compilers else ("", "")
        if (cobol := of_cobol.get(s.number)) is not None:
            found, files, unread, when = cobol
        elif unread := s.number in late:
            found, files = [], []
        else:
            unread = bool(t.unread(s))  # a CALL by the name in a field is not seen then
            words = t.cobol(s.number)
            found = list(_of_instructions(t, s))
            files = [*(words.files if words else ()), *(t.dcb(d) for d in sorted(t.dcbs) if s.holds(d))]
        if unread:
            left.append(s)
        seen |= {one.to for one in found if one.way == OPEN}
        sections.append({"name": s.name or (f"(no name, at {s.at:X})" if s.within else ""), "made": made, "when": when,
                         "patched": _day(s.patches[-1]) or "a day not known" if s.patches else "",
                         "links": [list(one) for one in found[:FACTS_MAX]], "files": [_file(one) for one in files[:FACTS_MAX]],
                         "more": max(len(found) - FACTS_MAX, 0) + max(len(files) - FACTS_MAX, 0)})
    return json.dumps({"sections": sections, "needs": sorted(set(m.externals.values()) - {""} - seen), "left": [s.name for s in left], **_names(t)}), not left


def _names(t: Text) -> dict[str, Any]:
    """Of a program object with aliases: its own name, and where it is entered by each of these."""
    own, *aliases = [*t.m.names] or [""]
    return {"own": own, "aliases": {name: "" if (at := t.m.names[name]) is None else t.place_of(at) for name in aliases}} if aliases else {}


def _file(said: str) -> str:
    """A file by its DD name first, whichever reader told it."""
    said = re.sub("[^ -~]+", "", said)
    if of_cobol := re.match(r"FILE F:(\S*)\s+", said):
        return f"{of_cobol[1]} ({', '.join(filter(None, re.split(' {2,}', said[of_cobol.end():])))})"
    if older := re.match(r"(\S*): DD (\S+), ", said):
        return f"{older[2]} ({older[1]}, {said[older.end():]})"
    return said


def _day(said_by_binder: str) -> str:
    """The day in one of the binder's records of a section, "" where it has none."""
    said = _DAY.search(said_by_binder)
    return (date(int(said[1]), 1, 1) + timedelta(int(said[2]) - 1)).isoformat() if said else ""


def _ask(one: Compiled) -> _OfCobol:
    c = one.views[0].p.compiled  # to the second, in the head of the program
    when = f"{c[:4]}-{c[4:6]}-{c[6:8]} {c[8:10]}:{c[10:12]}:{c[12:14]}" if re.fullmatch("[0-9]{14}", c) else ""
    return ([link for view in one.views for link in view.links()], [file for view in one.views for file in view.files],
            any(view.unread() for view in one.views), when)


def _of_instructions(t: Text, s: Section) -> Iterator[Link]:
    f, words, outside = t.flow(s.number), t.cobol(s.number), set(t.m.externals.values())
    for at in sorted(f.calls.keys() | f.code.keys()):
        i = f.code.get(at)
        if i is None:
            continue
        sure = at in f.sure
        if i.name == "SVC":
            if service := _BY_SERVICE.fullmatch(t.service(i, f.regs[at], f)):
                how, name, first = service.groups()
                yield Link(how, (name or "").strip(), "a name in the program" if first else "", at - s.at, sure and not first)
            continue
        if at not in f.calls or at in f.asks:
            continue
        value = f.calls[at]
        said = words.statement(value, f.regs[at], lambda at, length: "") if words else None
        if said:
            if said == _DYNAMIC:
                yield Link("CALL", "", "a field", at - s.at, False)
        elif value and value[0] == "ext" and value[1] in outside:
            yield Link("CALL", str(value[1]), at=at - s.at, sure=sure, way=OPEN)
        elif value and value[0] == "at" and (there := t.m.section_at(value[1])) is not None:
            if there.number != s.number:
                yield Link("CALL", t.label(value[1], s), at=at - s.at, sure=sure, way=HERE)
        elif ", file " not in (called := t.called(value, s, f)):
            yield Link("CALL", "", called, at - s.at, sure)


def read(text: str) -> dict[str, Any]:
    """The facts again, on the connector's side."""
    facts: dict[str, Any] = json.loads(text)
    for section in facts["sections"]:
        section["links"] = [Link(*one) for one in section["links"]]
    return facts
