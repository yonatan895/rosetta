# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""One step of a job with all that it leads to (ADR-0033): its program, found as z/OS finds it, or the one that a launcher such as IKJEFT01
starts; the programs that this one calls; which DD statement they use; the members of the same names in the site's source libraries;
and what could not be found out, and why. All of it in the one session of the call map."""

from __future__ import annotations

import itertools
import re
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from rosetta.agent import member_references as jcl
from rosetta.mcp import bridge
from rosetta.mcp.backend import MemberRow, ZosBackend
from rosetta.mcp.program_map import _doubtful, _leads, _Library, _Program, _Walk, _Way
from rosetta.program_reader import asked as request
from rosetta.program_reader import links
from rosetta.program_reader.enterprise_cobol.views import HERE, Link
from rosetta.program_reader.text import first
from rosetta.tool_names import MAP_TOOL as TOOL

TEXTS_MAX: Final = 20  # members of JCL and of commands read for one map
ROWS_MAX: Final = 240  # of one table
QUIET_MAX: Final = 8  # sections of one program that call nothing outside it, each in a line of its own
NAMES_MAX: Final = 12  # behind one reason
BINDER: Final = "IEWBLIT"  # a name of the binder's own, which every program with Language Environment leaves open
type Read = Callable[[str, str], str | None]  # the text of a member
type Row = tuple[str, ...]

# What the map of a step says (decided 2026-12-28 by the coordinator under the maintainer's delegation).
HEAD: Final = "Step {step} of {job} runs {what} ({where})."
LEGEND: Final = (
    "It shows what stands in the JCL and in the load modules now, not what ran. ? marks a call that is not certain: the name was found, not that this program "
    "is meant. A source is a member with the name of the section or of its program. Its date is no proof: a copy keeps an old date, and saving it without a change sets a new one."
)
SEARCHED: Final = "Libraries searched for programs, in this order: {libraries}. Not searched: the link pack area{link}."
NO_LINK: Final = " and the link list, which the site map does not name"
STEPS: Final = 'Steps of {job}, one of which "step" can name:'
NO_STEP: Final = "{job} has no step {step}. "
MANY: Final = "{step} stands for more than one step. "
SAME: Final = "not changed since the compile: fits, not proven"
LATER: Final = "changed after the compile: does not fit, unless only saved again"
SAME_DAY: Final = "changed on the day of the compile: open"
NO_DATE: Final = "no date to compare: open"
PATCHED: Final = "; patched by SPZAP on {day}, which no source shows"
NOT_IN_JCL: Final = "not in this step: the program allocates it itself, or cannot open it"
NOT_SEEN: Final = "no use seen"
# Reasons, each with the names it holds for.
NO_SOURCE: Final = "no source member of this name in {libraries}"
NO_LIBRARIES: Final = "no source library is known for {library}"
NO_NAME: Final = "the name of the called program is not in the module; its source or its input tells it"
NO_CALL: Final = "needed from outside the module, and no call was seen"
NOT_WHOLE: Final = "not looked through to the end, so calls and files can be missing"
NOT_BEFORE: Final = "found, but {libraries} stands before it and was not searched"
SYSTEMS: Final = "the step names no library, so it comes from the link pack area or the link list"
IN_EXEC: Final = "what an exec calls is not followed; its text tells it"
NO_EXEC: Final = "no exec of this name in SYSEXEC and SYSPROC"
NO_PROGRAM: Final = "neither PARM nor SYSTSIN names a program"
NO_PREFIX: Final = "its library is named without the prefix of the job's user"
# DD names that the system, the run-time library or a launcher uses: that no program read here names them says nothing.
OF_SYSTEM: Final = frozenset(
    ["STEPLIB", "JOBLIB", "SYSUDUMP", "SYSABEND", "SYSMDUMP", "CEEDUMP", "CEEOPTS", "SYSOUT", "SYSPRINT", "SYSDBOUT", "SYSTSPRT", "SYSTSIN", "SYSEXEC", "SYSPROC", "ISPLLIB", "DFSRESLB", "IMS", "IEFRDER"])


# --- which program a step runs: some programs only start another one, whose name stands in PARM or behind a DD

@dataclass(frozen=True, slots=True)
class Run:
    """One start of a program or an exec; with both names a command, which is a program or else an exec."""

    how: str
    program: str = ""
    exec: str = ""
    libraries: tuple[str, ...] = ()  # searched before those of the step
    said: str = ""  # plan, PSB, arguments
    why: str = ""  # nothing of it can be looked for


TSO: Final = frozenset(["IKJEFT01", "IKJEFT1A", "IKJEFT1B"])
IMS: Final = "DFSRRC00"
REXX: Final = "IRXJCL"
_IMS_PROGRAM: Final = frozenset(["DLI", "DBB", "BMP", "IFP", "ULU", "UDR"])  # the region types whose second value is a program
_NAME: Final = r"[A-Z@#$][A-Z0-9@#$]{0,7}"
_CALL: Final = re.compile(rf"CALL\s+(?:'([^'()]+)\(({_NAME})\)'|\*\(({_NAME})\)|[^\s'()]*\(({_NAME})\))\s*(?:'([^']*)')?", re.IGNORECASE)
_EXEC: Final = re.compile(rf"(?:EX|EXEC)\s+'([^'()]+)\(({_NAME})\)'", re.IGNORECASE)
_DSN: Final = re.compile(r"DSN\b(?:.*\bS(?:YSTEM)?\((\w+)\))?", re.IGNORECASE)
_KEYED: Final = {name: re.compile(rf"\b{word}\(\s*('?)([^')]*)'?\s*\)", re.IGNORECASE)
                 for name, word in (("program", "PROG(?:RAM)?"), ("plan", "PLAN"), ("library", "LIB(?:RARY)?"), ("PARM", "PARMS?"))}
_ISPF: Final = re.compile(rf"ISPSTART\b.*\b(PGM|CMD)\(%?({_NAME})", re.IGNORECASE)
_NO_START: Final = frozenset(  # commands of TSO itself
    ["ALLOC", "ALLOCATE", "ALTLIB", "ATTRIB", "CANCEL", "DEL", "DELETE", "EXECUTIL", "FREE", "LISTA", "LISTALC", "LISTBC", "LISTC", "LISTCAT", "LISTD", "LISTDS", "LOGOFF", "OUTPUT", "PRINTDS", "PROF", "PROFILE", "RECEIVE", "RENAME", "SEND", "STATUS", "SUBMIT", "TIME", "TRANSMIT", "TSOLIB", "XMIT"])


def commands(records: Sequence[str]) -> Iterator[tuple[int, str]]:
    """TSO commands with the number of their first record. One that ends with - or + goes on in the next; the last 8 of 80 characters are a number."""
    text, begun = "", 0
    for number, record in enumerate(records, 1):
        line = re.sub(r"/\*.*?(?:\*/|$)", " ", record[:72] if re.fullmatch("[0-9]{8}", record[72:80]) else record).strip()
        text, begun = (text + line, begun) if text else (line, number)
        if text.endswith(("-", "+")):
            text = text[:-1] + " "
            continue
        if text:
            yield begun, text
        text = ""
    if text.strip():
        yield begun, text.strip()


def of_tso(records: Sequence[str], where: str) -> Iterator[Run]:
    system = ""  # inside the command DSN, whose RUN starts a program
    for number, text in commands(records):
        at, word = f"in {where} line {number}", text.split()[0].upper()
        if system and word == "RUN":
            quoted, said = {}, {}
            for name, rule in _KEYED.items():
                quoted[name], said[name] = (match[1], match[2].strip()) if (match := rule.search(text)) else ("", "")
            about = f"DB2 {system}, plan {said['plan'] or said['program']}" + (f", PARM {said['PARM']}" if said["PARM"] else "")
            yield Run(f"RUN {at}", said["program"].upper(), libraries=(said["library"].upper(),) if quoted["library"] else (), said=about,
                      why=NO_PROGRAM if not said["program"] else NO_PREFIX if said["library"] and not quoted["library"] else "")
        elif match := _DSN.match(text):
            system = match[1].upper() if match[1] else "of the site's default"
        elif word == "END":
            system = ""
        elif match := _CALL.match(text):
            library, member, standard, alone, parm = match.groups()
            yield Run(f"CALL {at}", (member or standard or alone).upper(), libraries=(library.upper(),) if library else (),
                      said=f"PARM {parm}" if parm else "", why=NO_PREFIX if alone else "")
        elif match := _EXEC.match(text):
            yield Run(f"EXEC {at}", exec=match[2].upper(), libraries=(match[1].upper(),))
        elif match := _ISPF.match(text):
            program = match[1].upper() == "PGM"
            yield Run(f"ISPSTART {at}", match[2].upper() if program else "", "" if program else match[2].upper())
        elif not system and word not in _NO_START and re.fullmatch(f"%?{_NAME}", word):
            yield Run(f"command {at}", "" if word[0] == "%" else word, word.lstrip("%"), said=text[len(word):].strip())


# --- the steps of a job

@dataclass(frozen=True, slots=True)
class Ran:
    """The EXEC of a program with what the EXEC of its procedure puts in place."""

    path: str  # RUN, or CALC.RUN in a procedure
    step: jcl.Step
    by: jcl.Step | None  # the EXEC of the procedure
    parm: str
    dds: tuple[jcl.Dd, ...]
    libraries: tuple[jcl.Dd, ...]  # STEPLIB, else JOBLIB

    def of(self, *names: str) -> tuple[str, ...]:
        """The data sets behind DD names, in their order."""
        return tuple(dd.data_set for name in names for dd in self.dds if dd.name == name and dd.data_set)


def steps_of(job: jcl.Job) -> Iterator[Ran]:
    def inside(step: jcl.Step, by: jcl.Step | None, is_first: bool) -> Iterator[Ran]:
        if step.procedure and step.inside:
            for number, one in enumerate(step.inside):
                yield from inside(one, step, not number)
            return
        given = [dd for key, dd in (by.given if by else ()) if key == step.name or is_first and not key]
        places: dict[str, dict[int, jcl.Dd]] = {}
        for dd in (*step.dds, *given):
            if dd.data_set or dd.said or dd.place not in places.get(dd.name, {}):  # an empty one leaves what stands there
                places.setdefault(dd.name, {})[dd.place] = dd
        dds = tuple(dd for them in places.values() for _, dd in sorted(them.items()))
        parm = step.parm
        if by is not None:  # PARM without a step is for the first one, and takes that of the others away
            parm = by.parms.get(step.name, step.parm if "" not in by.parms else by.parms[""] if is_first else "")
        own = tuple(dd for dd in dds if dd.name == "STEPLIB") or tuple(dd for dd in job.dds if dd.name == "JOBLIB")
        yield Ran(".".join(filter(None, (by.name if by else "", step.name))) or "(no name)", step, by, parm, dds, own)
    for one in job.steps:
        yield from inside(one, None, False)


def runs_of(ran: Ran, read: Read) -> list[Run]:
    """What a step runs: its own program, or what that one is told to start."""
    program = ran.step.program
    if program in TSO:
        found = list(of_tso([ran.parm], "PARM")) if ran.parm else []
        for dd in (dd for dd in ran.dds if dd.name == "SYSTSIN"):
            library, _, member = dd.data_set.partition("(")
            text = dd.data if dd.data is not None else (read(library, member[:-1]) or "").split("\n") if member else ()
            found += of_tso(text, "SYSTSIN" if dd.data is not None else dd.data_set) if text else [Run("SYSTSIN", why=f"{dd.data_set or dd.said} was not read")]
        return found or [Run(program, why=NO_PROGRAM)]
    if program == IMS:
        region, name, psb = (value.strip().upper() for value in (ran.parm + ",,").split(",")[:3])
        if region in _IMS_PROGRAM and name:
            return [Run(f"{program}, region type {region}", name, said=f"PSB {psb or name}")]
    if program == REXX and (match := re.match(rf"({_NAME})(?:\s+(.*))?$", ran.parm, re.IGNORECASE)):
        return [Run(program, exec=match[1].upper(), said=match[2] or "")]
    return [Run("EXEC PGM", program, said=f"PARM {ran.parm}" if ran.parm else "", why=ran.step.fault)]


# --- reading the JCL, and the lists of the text libraries

@dataclass
class Reading:
    """The JCL of one member with its procedures and INCLUDE members, and what of it was not read."""

    walk: _Walk
    site: request.SiteFacts
    open: dict[str, list[str]] = field(default_factory=dict)  # by the reason, the names it holds for
    texts: dict[str, str | None] = field(default_factory=dict)
    libraries: dict[str, _Library] = field(default_factory=dict)

    def left(self, why: str, name: str) -> None:
        if name not in (names := self.open.setdefault(why, [])):
            names.append(name)

    def in_doubt(self, way: _Way, name: str) -> None:
        if way.unless:
            self.left(NOT_BEFORE.format(libraries=", ".join(way.unless)), name)

    def text(self, library: str, member: str) -> str | None:
        name = f"{library}({member})"
        if name not in self.texts:
            self.texts[name] = None
            if len(self.texts) > TEXTS_MAX or not self.walk.goes_on():
                self.left(self.walk.over or f"the limit of {TEXTS_MAX} members was reached", name)
            elif isinstance(got := self.walk.text_of(library, member), bridge.ToolError):
                self.left(self.walk.why(got), name)
            else:
                self.texts[name] = got[0]
                if not got[1]:
                    self.left("only its first part was read", name)
        return self.texts[name]

    def row(self, library: str, member: str) -> MemberRow | None:
        """A member as the list of its library of texts shows it, None also where nobody knows; that is said."""
        held = self.libraries.setdefault(library, _Library(library, text=True))
        if isinstance(why := self.walk.holds(held, member), str):
            self.left(f"its members are not known, {why}", library)
        return (held.members or {}).get(member)

    def found(self, one: jcl.Reference) -> tuple[str, str] | None:
        """The name and the text of a procedure or an INCLUDE member. A library that is not known ends the search: it could hold another one."""
        known = [library for library in itertools.takewhile(lambda one: one is not None, one.libraries) if library]
        for library in known:
            if self.row(library, one.member) is not None:
                text = self.text(library, one.member)
                return None if text is None else (f"{library}({one.member})", text)
        why = "; ".join([f"not in {', '.join(known)}", *([jcl.OPEN_END] if one.open_end else [])]) if len(known) == len(one.libraries) else jcl.NOT_FOLLOWED["order"]
        self.left(why, f"{one.how} {one.member} of {one.found_in}")
        return None

    def jobs(self, target: str, text: str) -> list[jcl.Job]:
        site, scope = jcl.Site(self.site.symbols, self.site.procedures), jcl.Scope()
        waiting: deque[tuple[str, jcl.What, str, jcl.Scope]] = deque([(text, "jcl", target, scope)])
        while waiting:
            text, what, found_in, inner = waiting.popleft()
            reading = jcl.read(text, what, found_in, site, inner)
            back: jcl.Brought | None = None
            while (one := next(reading, None) if back is None else reading.send(back)) is not None:
                back = None
                if one.how in ("EXEC", "INCLUDE", "JCLLIB") and one.reason:
                    self.left(jcl.NOT_FOLLOWED[one.reason].format(detail=one.detail), f"{one.how} {one.written} of {one.found_in} line {one.line}")
                elif one.what in ("jcl", "procedure") and one.member and (there := self.found(one)) is not None:
                    if one.what == "jcl":
                        back = *there, True
                    elif one.scope is not None:
                        waiting.append((there[1], "procedure", there[0], one.scope))
        return scope.jobs


# --- the sources

def judged(compiled: str, row: MemberRow) -> str:
    """What the dates say of a source; to the minute where the program itself has the time of its compile."""
    if not compiled or not row.changed:
        return NO_DATE
    changed = row.changed.replace("/", "-")
    if changed[:10] != compiled[:10] or len(compiled) > 10:
        return LATER if changed > compiled[:16] else SAME
    return SAME_DAY


def sources_of(reading: Reading, library: str, names: Sequence[str], compiled: str = "", patched: str = "") -> list[Row]:
    """The members with the name of a section, or with another one of these names, in the source libraries that belong to a load library."""
    if not (known := reading.site.sources.get(library)):
        reading.left(NO_LIBRARIES.format(library=library), names[0])
        return []
    found = [(f"{one}({name})", row) for name in names for one in known if (row := reading.row(one, name)) is not None]
    if not found:
        reading.left(NO_SOURCE.format(libraries=", ".join(known)), " or ".join(names))
    also = PATCHED.format(day=patched) if patched else ""
    return [("" if number else names[0], "" if number else compiled or "not known", member, row.changed or "", judged(compiled, row) + also)
            for number, (member, row) in enumerate(found)]


# --- the text

def _table(head: Row, rows: Sequence[Row]) -> list[str]:
    """Columns as wide as their longest entry."""
    if not rows:
        return ["none"]
    shown = [head, *rows[:ROWS_MAX]]
    wide = [max(len(row[n]) for row in shown) for n in range(len(head))]
    return [*("  ".join(cell.ljust(size) for cell, size in zip(row, wide, strict=True)).rstrip() for row in shown),
            *([f"and {len(rows) - ROWS_MAX} more"] if len(rows) > ROWS_MAX else [])]


class _Tree:
    """The programs of a step below each other, each told where it is met first."""

    def __init__(self, reading: Reading) -> None:
        self.reading = reading
        self.rows: list[Row] = []
        self.told = set[int]()

    def add(self, program: _Program, label: str, asked: str, about: str = "", depth: int = 0) -> None:
        where = program.library + (f", an alias of {program.name}" if asked != program.name else "")
        sections = program.facts["sections"]
        alone = depth and len(sections) == 1 and sections[0]["name"] == program.name
        if program.number in self.told:
            self.rows.append(("  " * depth + label, where, "above"))
            return
        self.told.add(program.number)
        self.rows.append(("  " * depth + label, where, self.made(sections[0]) if alone else about))
        callers = {link.to.partition("+")[0]: one["name"] for one in sections for link in one["links"] if link.way == HERE and link.to}
        out = [(section["name"] or "(no name)", list(self.calls(section, program)), section) for section in sections]
        quiet = [name for name, calls, _ in out if not calls]
        for name, calls, section in out:
            if not alone and (calls or len(quiet) <= QUIET_MAX):
                by = f", called by {callers[name]}" if callers.get(name, name) != name else ""
                self.rows.append(("  " * (depth + 1) + f"section {name}{by}", "", self.made(section)))
            for link in calls:
                self.follow(link, program, depth + 1 + (not alone))
        if len(quiet) > QUIET_MAX:
            self.rows.append(("  " * (depth + 1) + f"and {len(quiet)} sections that call nothing outside", "", ""))
        for one in program.facts["needs"]:
            if not one.startswith((*links.RUN_TIME, BINDER)):
                self.reading.left(NO_CALL, f"{one} ({program.name})")
        for one in program.facts["left"]:
            self.reading.left(NOT_WHOLE, f"{one or '(no name)'} of {program.name}")

    def calls(self, section: Mapping[str, Any], program: _Program) -> Iterator[Link]:
        """Those that lead out of the module, each program once for each way to call it."""
        seen = set[tuple[str, str]]()
        for link in section["links"]:
            if not _leads(link) or link.way == HERE or link.to.startswith(links.RUN_TIME):
                continue
            if not link.to:
                self.reading.left(NO_NAME, f"{link.how} at {section['name']}+{link.at:04X} of {program.name}{f' by {link.by}' if link.by else ''}")
            if (link.how, link.to) not in seen:
                seen.add((link.how, link.to))
                yield link

    def follow(self, link: Link, program: _Program, depth: int) -> None:
        way = program.to.get(link.to, _Way())
        label = f"{link.how} {link.to or '(no name)'}{' ?' if link.to and _doubtful(link, way) else ''}"
        self.reading.in_doubt(way, f"{link.to} ({program.name})")
        if way.program is not None:
            self.add(way.program, label, link.to, depth=depth)
            return
        self.rows.append(("  " * depth + label, "not followed", ""))
        if way.why:
            self.reading.left(way.why, f"{link.to} ({link.how} in {program.name})")

    @staticmethod
    def made(section: Mapping[str, Any]) -> str:
        dbrm = next((f"SQL of DBRM {link.to or 'not known'}" for link in section["links"] if link.how == "SQL"), "")
        return ", ".join(filter(None, (section["made"], section["when"], dbrm)))


def _of_step(reading: Reading, target: str, one: Ran) -> list[str]:
    walk, step, link = reading.walk, one.step, reading.site.link
    where = f"{step.found_in} line {step.line}" + (f", called in {one.by.found_in} line {one.by.line}" if one.by else "")
    what = f"procedure {step.procedure}, which was not read" if step.procedure else f"PGM={step.program}" + (f", COND={step.cond}" if step.cond else "")
    out = [HEAD.format(step=one.path, job=target, what=what, where=where)]
    if step.procedure:
        return [*out, *_not_resolved(reading)]
    if unread := step.unread or (one.by.unread if one.by else ""):
        reading.left("not read in full, and may change this step", unread)
    for dd in one.libraries:
        if not dd.data_set:
            reading.left("no library is known behind it", f"{dd.name}, {dd.said}")
    order = [*(dd.data_set for dd in one.libraries if dd.data_set), *link]
    out += [LEGEND, SEARCHED.format(libraries=", ".join(order) or "none, the step names none", link="" if link else NO_LINK)]
    tree, unread_programs = _Tree(reading), list[tuple[str, str]]()
    for run in runs_of(one, reading.text):
        about = run.how + (f", {run.said}" if run.said else "")
        if run.why:
            tree.rows.append((run.program or run.exec or "(no name)", "not followed", about))
            reading.left(run.why, run.program or run.exec or run.how)
            continue
        if run.program:
            walk.libraries = [walk.library(name) for name in dict.fromkeys([*run.libraries, *(one.of("ISPLLIB") if run.how.startswith("ISPSTART") else ()), *order])]
            before = len(walk.programs)
            way = walk.follow(run.program, first=True)
            reading.in_doubt(way, run.program)
            if way.program is not None:
                if len(walk.programs) > before:
                    walk.run(way.program)
                tree.add(way.program, run.program, run.program, about)
                continue
            if way.library or not run.exec:
                tree.rows.append((run.program, f"{way.library}, not read" if way.library else "not found", about))
                reading.left(way.why if walk.libraries else SYSTEMS, run.program)
                if way.library:
                    unread_programs.append((way.library, run.program))
                continue
        place = run.libraries or one.of("SYSEXEC", "SYSPROC")
        holds = next((name for name in place if reading.row(name, run.exec) is not None), "")
        tree.rows.append((f"{'command' if run.program else 'exec'} {run.exec}", holds or "not found", about))
        reading.left(IN_EXEC if holds else NO_EXEC, f"{holds}({run.exec})" if holds else run.exec)
    out += ["", "Programs:", *_table(("Name", "Library", "Made by, or started by"), tree.rows)]
    of_sources, used = list[Row](), dict[str, list[str]]()
    for program in walk.programs:
        named = [section["name"] for section in program.facts["sections"] if section["name"]]
        for section in program.facts["sections"]:
            if section["name"]:  # of a program with another name than its sections, the first section can come from the member of that name
                also = [program.name] if section["name"] == named[0] and program.name not in named else []
                of_sources += sources_of(reading, program.library, [section["name"], *also], section["when"], section["patched"])
            for file in section["files"]:
                used.setdefault(file.partition(" ")[0], []).append(program.name)
    for library, name in unread_programs:
        of_sources += sources_of(reading, library, [name])
    by = {name: first(list(dict.fromkeys(them)), 6) for name, them in used.items()}
    names = {dd.name for dd in one.dds}
    rows = [("" if dd.place else dd.name, dd.data_set or dd.said, "" if dd.place else by.get(dd.name, "" if dd.name in OF_SYSTEM else NOT_SEEN)) for dd in one.dds]
    rows += ((name, NOT_IN_JCL, them) for name, them in by.items() if name not in names)
    return [*out, *_not_resolved(reading), "", "Sources:", *_table(("Section", "Compiled", "Member", "Changed", "By the dates"), of_sources),
            "", "DD statements:", *_table(("DD", "Data set", "Used by, of the programs read"), rows)]


def _not_resolved(reading: Reading) -> list[str]:
    """In front of the long tables: of a long text a model can be shown the beginning only, and this tells it what to look for next."""
    return ["", "Not resolved:", *([f"- {why}: {first(names, NAMES_MAX)}" for why, names in reading.open.items()] or ["- nothing that was looked for"])]


def _told(reading: Reading, target: str, text: str, step: str) -> list[str]:
    them = [one for job in reading.jobs(target, text) for one in steps_of(job)]
    fits = [[one for one in them if step in name(one)] for name in (  # the name in full, a part of it, the program
        lambda one: (one.path,), lambda one: (one.step.name, one.by.name if one.by else ""), lambda one: (one.step.program,))]
    chosen = next(filter(None, fits), []) if step else them
    if len(chosen) == 1:
        return _of_step(reading, target, chosen[0])
    rows = [(one.path, f"PGM={one.step.program}" if one.step.program else f"procedure {one.step.procedure}, not read",
             "; ".join(f"{run.program or run.exec or run.why} ({run.how})" for run in runs_of(one, reading.text) if run.program != one.step.program))
            for one in chosen or them]
    return [(NO_STEP if step and not chosen else MANY if step else "").format(job=target, step=step) + STEPS.format(job=target), *_table(("Step", "Runs", "Starts"), rows),
            *_not_resolved(reading)]


def step_map(
    backend: ZosBackend, config: bridge.FTPConfig, args: Mapping[str, Any], caller: str | None, *, clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """The text of the map. An error only when the member that holds the JCL is not read; of all else it says why it is missing."""
    try:
        wanted = request.map_asked(args)
        dsn, member = bridge._check_dataset_policy(config, wanted.job if wanted else "")
        if wanted is None or member is None:
            raise bridge._InvalidParamsError("job takes the member that holds the JCL")
        target = bridge.canonical_dataset_name(dsn, member)
        walk = _Walk(backend, config, (), caller, clock, own=wanted.site.sources)
        got = walk.text_of(dsn, member)
        if isinstance(got, bridge.ToolError):
            return got
        reading = Reading(walk, wanted.site)
        if not got[1]:
            reading.left("only its first part was read", target)
        text, room = "\n".join(_told(reading, target, got[0], wanted.step)), bridge._spool_budget(config.max_bytes)[0] // 2
        whole = not walk.cut and len(text) <= room
        return {**bridge._tool_result(text if len(text) <= room else text[:room].rpartition("\n")[0], frame_tool=TOOL, frame_target=target),
                "structuredContent": {"truncated": not whole}}
    except Exception as exc:  # noqa: BLE001 — mapped to stable codes
        return bridge._failure(exc)
