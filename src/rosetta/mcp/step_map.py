# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""One step of a job with all that it leads to (ADR-0033): its program, found as z/OS finds it, or the one that a launcher such as IKJEFT01
starts; the programs that this one calls; which DD statement they use; the members of the same names in the site's source libraries;
and what could not be found out, and why. All of it in the one session of the call map.

A search has three answers: there, not there, or not known, for a library in front could not be searched (`Sought`). What is not known and what was
left out goes to one place, `Gaps`, from which both the words and `truncated` are made."""

from __future__ import annotations

import re
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final

from rosetta.agent import member_references as jcl
from rosetta.mcp import bridge, read_rows
from rosetta.mcp.backend import MemberRow, ZosBackend
from rosetta.mcp.job_steps import NO_LIBRARY, Ran, steps_of
from rosetta.mcp.program_map import (
    BINDER,
    NOT_ASKED,
    Sought,
    _doubtful,
    _leads,
    _Library,
    _Program,
    _Walk,
    _Way,
    as_alias,
    call,
    charted,
    give_rows,
    row,
)
from rosetta.program_reader import asked as request
from rosetta.program_reader import chart, links
from rosetta.program_reader.enterprise_cobol.views import HERE, Link
from rosetta.program_reader.text import first
from rosetta.tool_names import MAP_TOOL as TOOL
from rosetta.zos_names import exact_dataset_name

TEXTS_MAX: Final = 20  # members of JCL and of commands read for one map
ROWS_MAX: Final = 240  # of one table
QUIET_MAX: Final = 8  # sections of one program that call nothing outside it, each in a line of its own; more of them share one, with their names
QUIET_NAMES: Final = 60
NAMES_MAX: Final = 12  # behind one reason
REASONS_MAX: Final = 60
DOUBTS_MAX: Final = 6  # about one step, and of what decides whether it runs
USERS_MAX: Final = 6  # programs that use one DD statement
ALIKE_MAX: Final = 60  # names of the run-time library
type Read = Callable[[str, str], tuple[str, bool] | None]  # the text of a member, and whether that is all of it
type Row = tuple[str, ...]

# What the map of a step says (decided 2026-12-28 and 2026-12-29 by the coordinator under the maintainer's delegation).
HEAD: Final = "Step {step} of {job} runs {what} ({where})."
UNDER: Final = " Whether it runs is decided by {places}."
DOUBT: Final = " It is not certain that z/OS takes this step so: {doubts}."
IN_DOUBT: Final = "it is not certain that z/OS takes this step so"
ODD: Final = "Not worked out: {what}; what follows may differ."
LEGEND: Final = (
    "It shows what stands in the JCL and in the load modules now, not what ran. ? marks what is not certain: the name was found, not that this program "
    "is meant. A source is a member with the name of the section or of its program. Its date is no proof: a copy keeps an old date, and saving it without a change sets a new one."
)
SYSTEM: Final = "Symbols, procedure libraries, link list and source libraries of the system are those of {system} in the site map."
NO_SYSTEM: Final = "Symbols, procedure libraries, link list and source libraries of the system are not known: there is no site map, or not one system of it is meant."
LPA: Final = "the link pack area"
LINK_LIST: Final = "the link list"
OUTSIDE: Final = "no library of the step"  # these two hold what the step's own libraries do not
SEARCHED: Final = f"Libraries for programs, in this order: {{libraries}}. Not searched: {LPA}{{link}}."
NOT_SEARCHED: Final = "{library} (not searched: {why})"
NOT_FOR_ALL: Final = "{library} (not searched for every name: {why})"
BEFORE_LINK: Final = f", into which z/OS looks before {LINK_LIST}, and what the site map does not name of that list"
NO_LINK: Final = f" and {LINK_LIST}, which the site map does not name"
LINK_NOT_KNOWN: Final = f" and {LINK_LIST}, which is not known here"
FIRST: Final = " For {program} and what it calls {libraries} was searched first."
NOT_THERE: Final = (
    "not in {where}: z/OS takes it from {rest}, or the call fails; a copy in another library is not used, unless the program opens that library itself")
STEPS: Final = 'Steps of {job}, one of which "step" can name:'
NO_STEP: Final = "{job} has no step {step}. "
NO_STEP_SEEN: Final = "No step {step} was found, and not all of {job} is known, see below. "
MANY: Final = "{step} stands for more than one step. "
SAME: Final = "not changed since the compile: fits, not proven"
LATER: Final = "changed after the compile: does not fit, unless only saved again"
SAME_DAY: Final = "changed on the day of the compile: open"
NO_DATE: Final = "no date to compare: open"
PATCHED: Final = "; patched by SPZAP on {day}, which no source shows"
NOT_IN_JCL: Final = "not in the JCL of this step: the program or a command such as ALLOC allocates it, or it cannot be opened"
NOT_IN_READ: Final = "not in what was read of this step; {unread} can have it"
NOT_SEEN: Final = "no use seen"
ALIKE: Final = "Not followed, for their names begin like those of the run-time library, CICS or DB2: {names}."
NEEDED: Final = "Needed from outside with no call seen, with names of that kind: {names}."
# Reasons, each with the names it holds for: what is not known,
NOT_LISTED: Final = "its members are not known, {why}"
NO_SOURCE: Final = "no source member of this name in {libraries}"
SOURCE_NOT_SOUGHT: Final = "a source can stand in what was not searched ({libraries})"
NO_LIBRARIES: Final = "no source library is known for {library}"
NO_NAME: Final = "the name of the called program is not in the module; its source or its input tells it"
NO_CALL: Final = "needed from outside the module, and no call was seen"
NOT_BEFORE: Final = "found behind what was not searched ({libraries})"
BEHIND: Final = "{what} was found in {library}, behind what was not searched ({libraries})"  # a doubt on a step
NOT_IN: Final = "not in {libraries}"
NOT_SOUGHT: Final = "not searched for it: {libraries}"
SKELETON: Final = "it is an ISPF skeleton, from which JCL is made, so its steps are not told"
NO_JOB: Final = "it does not begin with JCL, so it may be no job, and the steps are those of the JCL in it"
ONLY_DEFINED: Final = "it only defines procedures, and no step calls them"
OF_JCLLIB: Final = "a library of JCLLIB that is not known"
UNKNOWN: Final = "its name is not known"
SYSTEMS: Final = f"the step names no library, so it comes from {LPA} or {LINK_LIST}"
IN_EXEC: Final = "what an exec calls is not followed; its text tells it"
NO_EXEC: Final = "no exec of this name in {libraries}"
NO_COMMAND: Final = "no program of this name in the libraries that were searched"
NO_EXECS: Final = "the step has no library for an exec behind {names}"
NOT_READ: Final = "{what} was not read"
NO_PROGRAM: Final = "neither PARM nor SYSTSIN names a program"
NOT_CLEAR: Final = "what it starts is not worked out here"
AT_RUN_TIME: Final = "the DD name is set when the program runs"
NO_PREFIX: Final = "its library is named without the prefix of the job's user"
IN_DD: Final = "its PARM stands behind DD {dd}, which is not worked out here"
SYMBOL_LEFT: Final = "a symbol in its name is not filled in here"
TOO_DEEP: Final = f"z/OS does not accept procedures that call each other over more than {jcl.NESTED_MAX} levels"
# and what was left out.
NOT_WHOLE: Final = "not looked through to the end, so calls and files can be missing"
MORE: Final = f"only {links.FACTS_MAX} calls and {links.FACTS_MAX} files of a section are told, so more are missing"
FIRST_PART: Final = "only its first part was read"
MEMBERS: Final = "the limit of {most} members was reached"
REASONS: Final = "and {more} more reasons"
ROWS: Final = "only the first {most} lines of a table are shown"
STATEMENTS: Final = f"more than {jcl.STATEMENTS_MAX} statements with its procedures, so not all of them were gone through"
CUT: Final = "The rest of the map is left out: it is longer than one answer can be."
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
    odd: str = ""  # as it stands, for its form is not carried out here: it can start a program, or change what the others find

    @property
    def unknown(self) -> bool:
        """What it starts is not known, so the step is not told as a whole. That commands which were all read start nothing is known."""
        return self.why not in ("", NO_PROGRAM)


TSO: Final = frozenset(["IKJEFT01", "IKJEFT1A", "IKJEFT1B"])
IMS: Final = "DFSRRC00"
REXX: Final = "IRXJCL"
_IMS_PROGRAM: Final = frozenset(["DLI", "DBB", "BMP", "IFP", "ULU", "UDR"])  # the region types whose second value is a program, and its third a PSB
_IMS_DBD: Final = frozenset(["ULU", "UDR"])  # ... or a DBD
_NAME: Final = r"[A-Z@#$][A-Z0-9@#$]{0,7}"
_TSOEXEC: Final = re.compile(r"^TSOEXEC\s+", re.IGNORECASE)  # starts the command behind it
# The forms of commands that are carried out, each in full: one that is written otherwise is "odd".
_STRING: Final = "'((?:[^']|'')*)'"
_EXEC: Final = rf"EX(?:EC)?\s+'([^'()]+)\(({_NAME})\)'(?:\s*{_STRING})?(?:\s+(?:EXEC|LIST|NOLIST|PROMPT|NOPROMPT))*"
_STARTS: Final = {word: re.compile(form, re.IGNORECASE) for word, form in {
    "DSN": rf"DSN(?:\s+S(?:YSTEM)?\(\s*({_NAME})\s*\))?(?:\s+(?:RETRY|TEST)\(\s*[0-9]+\s*\))*",
    "CALL": rf"CALL\s+(?:'([^'()]+)\(({_NAME})\)'|\*\(({_NAME})\)|[^\s'()]*\(({_NAME})\))(?:\s*{_STRING})?",
    "EX": _EXEC,
    "EXEC": _EXEC,
    "ISPSTART": rf"ISPSTART\s+(?:PGM\(({_NAME})\)(?:\s+PARM\(([^()]*)\))?|CMD\((%?)({_NAME})(\s[^()]*)?\))"
                r"(?:\s+(?:NOLOGO|PASSLIB|NEWAPPL(?:\([A-Z0-9]+\))?|(?:BDISPMAX|BREDIMAX|BATSCRW|BATSCRD)\([0-9]+\)))*",
}.items()}
_KEYED: Final = re.compile(rf"\s*([A-Z]+)\(\s*(?:{_STRING}|([^'()]*))\s*\)", re.IGNORECASE)
_RUN: Final = {"PROGRAM": "program", "PROG": "program", "PLAN": "plan", "LIBRARY": "library", "LIB": "library", "PARMS": "parm", "PARM": "parm"}
_OF_DSN: Final = frozenset(["BIND", "DCLGEN", "FREE", "REBIND", "SPUFI"])  # its own commands beside RUN and END; else it takes those of TSO
_NO_START: Final = frozenset(  # commands of TSO itself that start nothing and change nothing of what is found
    ["CANCEL", "DEL", "DELETE", "LISTA", "LISTALC", "LISTBC", "LISTC", "LISTCAT", "LISTD", "LISTDS", "OUTPUT", "PRINTDS", "PROF", "PROFILE", "RECEIVE", "SEND", "STATUS", "SUBMIT", "TIME", "TRANSMIT", "XMIT"])
_CHANGES: Final = frozenset(["ALLOC", "ALLOCATE", "ALTLIB", "ATTRIB", "EXECUTIL", "FREE", "LOGOFF", "RENAME", "TSOLIB"])  # ... and those that can


def commands(records: Sequence[str]) -> Iterator[tuple[int, str]]:
    """TSO commands with the number of their first record. One that ends with - or + goes on in the next, behind + without its first blanks; the last
    8 of 80 characters are a number."""
    text, begun, goes_on = "", 0, ""
    for number, record in enumerate((*records, ""), 1):
        line = re.sub(r"/\*.*?(?:\*/|$)", " ", record[:72] if re.fullmatch("[0-9]{8}", record[72:80]) else record).rstrip()
        text, begun = (text + (line.lstrip() if goes_on == "+" else line), begun) if goes_on else (line, number)
        goes_on = text[-1] if text.endswith(("-", "+")) else ""
        if goes_on:
            text = text[:-1]
        elif text.strip():
            yield begun, text.strip()
    if text.strip() and goes_on:
        yield begun, text.strip()


def _keys(text: str) -> dict[str, tuple[str, bool]] | None:
    """KEY(value) and KEY('value') of RUN, and whether the value has apostrophes; None where anything else stands there."""
    found, at = dict[str, tuple[str, bool]](), 0
    while at < len(text):
        if (match := _KEYED.match(text, at)) is None or match[1].upper() not in _RUN:
            return None
        found[_RUN[match[1].upper()]] = (match[2].replace("''", "'"), True) if match[2] is not None else (match[3].strip(), False)
        at = match.end()
    return found


def of_tso(inputs: Iterable[tuple[Sequence[str] | None, str]]) -> Iterator[Run]:
    """What the commands start. TSO reads its inputs as one; one without records was not read, and can hold any command."""
    system, lost = "", False  # inside the command DSN, whose RUN starts a program
    for records, where in inputs:
        if records is None:
            lost = True
            yield Run("SYSTSIN", why=NOT_READ.format(what=where))
        for number, text in commands(records or ()):
            text = _TSOEXEC.sub("", text)
            at, word = f"in {where} line {number}", text.split()[0].upper()
            match = _STARTS[word].fullmatch(text) if word in _STARTS else None
            if word == "RUN" and (system or lost):
                held = _keys(text[len(word):]) or {}
                (program, _), (plan, _), (library, quoted), (parm, _) = (held.get(key, ("", False)) for key in ("program", "plan", "library", "parm"))
                about = f"DB2 {system or 'not known'}, plan {plan or program}" + (f", PARM {parm}" if parm else "")
                yield Run(f"RUN {at}", program.upper(), libraries=(library.upper(),) if quoted else (), said=about, why=NO_PREFIX if library and not quoted else "") if program else Run(at, odd=text)
            elif match is None:
                if word == "END":
                    system = ""
                elif word in _STARTS or word in _CHANGES and not (system and word in _OF_DSN) or not (known := re.fullmatch(f"%?{_NAME}", word)) and not (system and word[0] in "-*"):
                    yield Run(at, odd=text)
                    system = "not known" if word == "DSN" else system
                elif known and word not in _NO_START and not (system and word in _OF_DSN):
                    yield Run(f"command {at}", "" if word[0] == "%" else word, word.lstrip("%"), said=text[len(word):].strip())
            elif word == "DSN":
                system = match[1].upper() if match[1] else "of the site's default"
            elif word == "CALL":
                library, member, standard, alone, parm = match.groups()
                yield Run(at, odd=text) if parm and parm != parm.upper() else Run(
                    f"CALL {at}", (member or standard or alone).upper(), libraries=(library.upper(),) if library else (),
                    said=f"PARM {parm.replace("''", "'")}" if parm else "", why=NO_PREFIX if alone else "")
            elif word == "ISPSTART":
                program, parm, alone, command, rest = (one or "" for one in match.groups())
                yield Run(f"ISPSTART {at}", (program or ("" if alone else command)).upper(), command.upper(), said=f"PARM {parm}" if parm else rest.strip())
            else:
                yield Run(f"EXEC {at}", exec=match[2].upper(), libraries=(match[1].upper(),), said=(match[3] or "").replace("''", "'"))


def runs_of(ran: Ran, read: Read) -> list[Run]:
    """What a step runs: its own program, or what that one is told to start."""
    program, parm, behind = ran.program.text, ran.parm, ran.parm_dd.text
    if ran.program.why:
        return [Run("EXEC PGM", program, why=ran.program.why)]
    if program not in (*TSO, IMS, REXX):
        return [Run("EXEC PGM", program, said=f"PARM {parm.text}" if parm.text else f"PARM in DD {behind}" if behind else "")]
    found = [Run(program, program, why=IN_DD.format(dd=behind))] if behind else []
    if program in TSO:
        inputs: list[tuple[Sequence[str] | None, str]] = [([parm.text], "PARM")] if parm.text else []
        for file in ran.dds.of("SYSTSIN"):
            library, _, member = file.data_set.partition("(")
            text, whole = (read(library, member[:-1]) if member and not file.library.why else None) or (None, True)
            records = text if text is None else text.split("\n") if whole else text.split("\n")[:-1]  # the last one can be cut
            inputs.append((file.data, "SYSTSIN") if file.data is not None else (() if file.nothing else records, file.data_set or file.text))
            inputs += [] if whole else [(None, f"the rest of {file.data_set}")]
        if any(one.last == "SYSTSIN" for one in ran.dds.unread):  # its data can go on there
            inputs.append((None, ran.dds.missing))
        found += of_tso(inputs)
        if ran.dds.missing and not ran.dds.of("SYSTSIN"):
            found.append(Run("SYSTSIN", why=NOT_IN_READ.format(unread=ran.dds.missing)))
    elif program == IMS:
        region, name, psb = (value.strip().upper() for value in (parm.text + ",,").split(",")[:3])
        if region in _IMS_PROGRAM and name:
            found.append(Run(f"{program}, region type {region}", name, said=f"DBD {psb}" if region in _IMS_DBD else f"PSB {psb or name}"))
    elif match := re.match(rf"({_NAME})(?:\s+(.*))?$", parm.text, re.IGNORECASE):
        found.append(Run(program, exec=match[1].upper(), said=match[2] or ""))
    if program in TSO and all(run.odd for run in found):
        found.append(Run(program, why=NOT_CLEAR if found else NO_PROGRAM))
    elif not found:
        found = [Run("EXEC PGM", program, said=f"PARM {parm.text}" if parm.text else ""), Run(f"of {program}", odd=f"PARM {parm.text}" if parm.text else "the PARM that is missing")]
    return [_named(run, parm.why) for run in found]


def _named(run: Run, why: str) -> Run:
    """Nothing is looked for under a name in which a symbol is left, or in a library whose name is none."""
    if run.why or run.odd:
        return run
    if "&" in "".join((run.program, run.exec, *run.libraries)):
        return replace(run, why=why or SYMBOL_LEFT)
    return run if all(exact_dataset_name(library) for library in run.libraries) else replace(run, why=jcl.NOT_FOLLOWED["form"])


# --- what is not told

class Gaps:
    """The one place for what the map does not tell. `left`: something is not known, for a reason. `short`: something was left out; and `few` and
    `table` alone shorten a list. The list of the reasons and `cut`, that the map is not whole, are both made from here."""

    def __init__(self) -> None:
        self.open: dict[str, list[str]] = {}
        self.cut = False

    def left(self, why: str, *names: str, by: str = "") -> None:
        """`by`: the reason in short, where `why` says more. Of what was not even asked for more could be known, so the map is not whole."""
        self.cut |= (by or why) in NOT_ASKED
        held = self.open.setdefault(why, [])
        held += [name for name in dict.fromkeys(names) if name not in held]

    def short(self, why: str, *names: str) -> None:
        self.cut = True
        self.left(why, *names)

    def few(self, names: Sequence[str], most: int, between: str = ", ") -> str:
        self.cut |= len(names) > most
        return first(names, most, between)

    def table(self, head: Row, rows: Sequence[Row], what: str) -> list[str]:
        """Columns as wide as their longest entry."""
        if not rows:
            return ["none"]
        if more := len(rows[ROWS_MAX:]):
            self.short(ROWS.format(most=ROWS_MAX), f"{more} more of {what}")
        shown = [head, *rows[:ROWS_MAX]]
        wide = [max(len(row[n]) for row in shown) for n in range(len(head))]
        return ["  ".join(cell.ljust(size) for cell, size in zip(row, wide, strict=True)).rstrip() for row in shown] + ([f"and {more} more"] if more else [])

    def told(self) -> list[str]:
        """In front of the long tables: of a long text a model can be shown the beginning only, and this tells it what to look for next."""
        said = [f"- {why}: {self.few(names, NAMES_MAX)}" for why, names in self.open.items()]
        if len(said) > REASONS_MAX:
            self.cut = True
            said[REASONS_MAX:] = [f"- {REASONS.format(more=len(said) - REASONS_MAX)}"]
        return ["", "Not resolved:", *(said or ["- nothing that was looked for"])]


def _missing(searched: Iterable[str], unless: Iterable[str], there: str = NOT_IN) -> str:
    """Why a name was not found: it is not in the libraries that were searched, and nobody knows of the others."""
    return "; ".join([text.format(libraries=", ".join(names)) for text, names in ((there, [*searched]), (NOT_SOUGHT, [*unless])) if names])


# --- reading the JCL, and the lists of the libraries with texts

@dataclass
class Reading:
    """The JCL of one member with its procedures and INCLUDE members, and the libraries of texts."""

    walk: _Walk
    site: request.SiteFacts
    gaps: Gaps = field(default_factory=Gaps)
    texts: dict[str, tuple[str, bool] | None] = field(default_factory=dict)
    libraries: dict[str, _Library] = field(default_factory=dict)
    defined: list[str] = field(default_factory=list)  # procedures of a member without a step
    sketch: chart.Sketch | None = None  # of the one step that is told, whose name is
    told: str = ""
    rows: list[dict[str, Any]] = field(default_factory=list)  # what this step starts, as data
    why: str = ""  # no one step is told, in a word of the contract (read_rows)

    def text(self, library: str, member: str) -> tuple[str, bool] | None:
        """The text of a member, and whether that is all of it."""
        name = f"{library}({member})"
        if name not in self.texts:
            self.texts[name] = None
            if len(self.texts) > TEXTS_MAX or not self.walk.goes_on():
                self.gaps.short(self.walk.over or MEMBERS.format(most=TEXTS_MAX), name)
            elif isinstance(got := self.walk.text_of(library, member), bridge.ToolError):
                self.gaps.left(self.walk.why(got), name)
            else:
                self.texts[name] = got
                if not got[1]:
                    self.gaps.short(FIRST_PART, name)
        return self.texts[name]

    def place(self, one: jcl.Told) -> _Library:
        """A library of texts to search. One that is not known holds its reason in place of members."""
        return _Library(one.text, why=one.why, text=True) if one.why else self.libraries.setdefault(one.text, _Library(one.text, text=True))

    def not_listed(self, library: str, why: str) -> None:
        if exact_dataset_name(library):  # else the reason stands where the name does
            self.gaps.left(NOT_LISTED.format(why=why), library, by=why)

    def sought(self, places: Iterable[_Library], name: str) -> Sought:
        found = self.walk.sought(places, name)
        for library, why in found.unless.items():
            self.not_listed(library, why)
        return found

    def in_doubt(self, unless: Iterable[str], name: str) -> None:
        if libraries := ", ".join(unless):
            self.gaps.left(NOT_BEFORE.format(libraries=libraries), name)

    def found(self, one: jcl.Reference) -> jcl.Brought | None:
        """A procedure or an INCLUDE member."""
        places = [self.place(jcl.Told(library or OF_JCLLIB, "" if library else UNKNOWN)) for library in one.libraries]
        sought, what = self.sought(places, one.member), f"{one.how} {one.member}"
        if sought.library is not None:
            library = sought.library.name
            text = self.text(library, one.member)
            doubt = BEHIND.format(what=what, library=library, libraries=", ".join(sought.unless)) if sought.unless else ""
            return None if text is None else jcl.Brought(f"{library}({one.member})", *text, doubt)
        why = _missing((place.name for place in places if place.name not in sought.unless), sought.unless)
        self.gaps.left("; ".join([why, *([jcl.OPEN_END] if one.open_end else [])]), f"{what} of {one.found_in}")
        return None

    def jobs(self, target: str, text: str, whole: bool) -> list[jcl.Job]:
        site, scope = jcl.Site(self.site.symbols, self.site.procedures), jcl.Scope()
        waiting: deque[tuple[jcl.Brought, jcl.What, jcl.Scope]] = deque([(jcl.Brought(target, text, whole), "jcl", scope)])
        try:
            while waiting:
                member, what, inner = waiting.popleft()
                reading = jcl.read(member.text, what, member.member, site, inner, cut=not member.whole)
                back: jcl.Brought | None = None
                while (one := _next(reading, back)) is not None:
                    back = None
                    if one.reason and (one.how in ("EXEC", "INCLUDE", "JCLLIB") or one.reason == "statement"):
                        self.gaps.left(jcl.NOT_FOLLOWED[one.reason].format(detail=one.detail), f"{one.how} {one.written} of {one.found_in} line {one.line}")
                    elif one.what not in ("jcl", "procedure") or not one.member:
                        continue
                    elif one.scope is not None and one.scope.depth > jcl.NESTED_MAX:
                        self.gaps.left(TOO_DEEP, f"{one.how} {one.member} of {one.found_in} line {one.line}")
                    elif (there := self.found(one)) is None:
                        continue
                    elif one.scope is None:
                        back = there
                    else:
                        one.scope.doubts += filter(None, [there.doubt])
                        waiting.append((there, "procedure", one.scope))
        except jcl.TooMuch:
            self.gaps.short(STATEMENTS, target)
        self.defined = [] if any(job.steps for job in scope.jobs) else [*scope.in_stream]
        return scope.jobs


def _next(reading: jcl.Reading, back: jcl.Brought | None) -> jcl.Reference | None:
    try:
        return reading.send(back)
    except StopIteration:
        return None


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
        reading.gaps.left(NO_LIBRARIES.format(library=library), names[0])
        return []
    found: list[tuple[str, MemberRow]] = []
    unless: dict[str, str] = {}
    for name in names:
        for one in known:
            held = reading.place(jcl.Told(one))
            there = reading.walk.holds(held, name)
            if there is True:
                found.append((f"{one}({name})", (held.members or {})[name]))
            elif there:
                unless[one] = there
                reading.not_listed(one, there)
    if unless:
        reading.gaps.left(SOURCE_NOT_SOUGHT.format(libraries=", ".join(unless)), " or ".join(names))
    if not found and (searched := [one for one in known if one not in unless]):
        reading.gaps.left(NO_SOURCE.format(libraries=", ".join(searched)), " or ".join(names))
    also = PATCHED.format(day=patched) if patched else ""
    return [("" if number else names[0], "" if number else compiled or "not known", member, row.changed or "", judged(compiled, row) + also)
            for number, (member, row) in enumerate(found)]


# --- the text

class _Tree:
    """The programs of a step below each other, each told where it is met first."""

    def __init__(self, reading: Reading) -> None:
        self.walk, self.reading, self.gaps = reading.walk, reading, reading.gaps
        self.rows: list[Row] = []
        self.told: dict[int, list[str]] = {}  # with the libraries that were searched when its calls were told
        self.differ: list[str] = []  # programs that are met again where others are searched
        self.alike: dict[str, dict[str, str]] = {}  # by the program that calls them: names like those of the run-time library, with the library that has them
        self.needed = set[str]()  # such names of which no call was seen

    def add(self, program: _Program, label: str, asked: str, about: str = "", depth: int = 0) -> None:
        where = program.library + as_alias(program, asked)
        sections = program.facts["sections"]
        alone = depth and len(sections) == 1 and sections[0]["name"] == program.name
        order = [library.name for library in self.walk.libraries]
        if program.number in self.told:
            self.rows.append(("  " * depth + label, where, f"{about}, above" if about else "above"))
            if self.told[program.number] != order and program.to:
                self.differ.append(program.name)
            return
        self.told[program.number] = order
        self.rows.append(("  " * depth + label, where, self.made(sections[0]) if alone else about))
        callers: dict[str, dict[str, None]] = {}  # by the section that is called; those without a name are not told
        for one in sections:
            for link in one["links"]:
                if link.way == HERE and link.to and one["name"] not in ("", link.to.partition("+")[0]):
                    callers.setdefault(link.to.partition("+")[0], {})[one["name"]] = None
        out = [(section["name"] or "(no name)", list(self.calls(section, program)), section) for section in sections]
        quiet = [name for name, calls, _ in out if not calls]
        for name, calls, section in out:
            if not alone and (calls or len(quiet) <= QUIET_MAX):
                by = f", called by {self.gaps.few([*callers[name]], USERS_MAX)}" if name in callers else ""
                self.rows.append(("  " * (depth + 1) + f"section {name}{by}", f"part of {program.name}", self.made(section)))
            for link in calls:
                self.follow(link, program, depth + 1 + (not alone))
            if section["more"]:
                self.gaps.short(MORE, f"{section['more']} in {name} of {program.name}")
        if len(quiet) > QUIET_MAX:
            self.rows.append(("  " * (depth + 1) + f"and {len(quiet)} sections that call nothing outside", f"part of {program.name}", self.gaps.few(quiet, QUIET_NAMES)))
        for one in program.facts["needs"]:
            if self.walk.alike(one, ask=False):
                self.needed.add(one)
            elif not one.startswith(BINDER):
                self.gaps.left(NO_CALL, f"{one} ({program.name})")
        for one in program.facts["left"]:
            self.gaps.short(NOT_WHOLE, f"{one or '(no name)'} of {program.name}")

    def calls(self, section: Mapping[str, Any], program: _Program) -> Iterator[Link]:
        """Those that lead out of the module, each program once for each way to call it."""
        seen = set[tuple[str, str]]()
        for link in section["links"]:
            if not _leads(link) or link.way == HERE:
                continue
            if link.to and link.to not in program.to:  # the walk took it for a name of the run-time library
                held = next((one.name for one in self.walk.libraries if link.to in (one.members or {})), "")
                self.alike.setdefault(program.name, {})[link.to] = f"{link.to} of {held}" if held else link.to
                continue
            if not link.to:
                self.gaps.left(NO_NAME, f"{link.how} at {section['name']}+{link.at:04X} of {program.name}{f' by {link.by}' if link.by else ''}")
            if (link.how, link.to) not in seen:
                seen.add((link.how, link.to))
                yield link

    def follow(self, link: Link, program: _Program, depth: int) -> None:
        way = program.to.get(link.to, _Way())
        label = f"{link.how} {link.to or '(no name)'}{' ?' if link.to and _doubtful(link, way) else ''}"
        self.reading.in_doubt(way.unless, f"{link.to} ({program.name})")
        if way.program is not None:
            self.add(way.program, label, link.to, depth=depth)
            return
        self.rows.append(("  " * depth + label, "not followed", ""))
        if way.why:
            self.gaps.left(way.why, f"{link.to} ({link.how} in {program.name})")

    def of_run_time(self) -> list[str]:
        names = "; ".join(f"{self.gaps.few([*them.values()], ALIKE_MAX)} ({program})" for program, them in self.alike.items())
        return [*([ALIKE.format(names=names)] if names else []), *([NEEDED.format(names=self.gaps.few(sorted(self.needed), ALIKE_MAX))] if self.needed else [])]

    @staticmethod
    def made(section: Mapping[str, Any]) -> str:
        dbrm = next((f"SQL of DBRM {link.to or 'not known'}" for link in section["links"] if link.how == "SQL"), "")
        return ", ".join(filter(None, (section["made"], section["when"], dbrm)))


def nowhere(link: Sequence[str]) -> Callable[[Mapping[str, str]], str]:
    """Why a program was not found, and what that means for the step. `link`: the libraries of the link list, where they are known."""
    outside = LPA if link else f"{LPA} or {LINK_LIST}"

    def said(unless: Mapping[str, str]) -> str:
        if them := [one for one, why in unless.items() if one not in (LPA, LINK_LIST) and why != NO_LIBRARY]:  # DUMMY holds nothing, and that is known
            return NOT_THERE.format(where="the libraries that were searched", rest=f"{', '.join(them)} (not searched for it), from {outside}")
        return NOT_THERE.format(where="the step's libraries nor in what the site map names of the link list" if link else "the step's libraries", rest=f"{outside} or the rest of that list" if link else outside)
    return said


def _searched(order: Iterable[_Library], site: request.SiteFacts) -> str:
    """Made after the walk, which finds out which of them could not be searched."""
    said = [(NOT_FOR_ALL if one.members is not None else NOT_SEARCHED).format(library=one.name, why=why) if (why := one.why or one.missed) else one.name
            for one in {one.name: one for one in order}.values() if one.name not in (LPA, LINK_LIST)]
    return SEARCHED.format(libraries=", ".join(said) or "none, the step names none", link=BEFORE_LINK if site.link else LINK_NOT_KNOWN if site == request.SiteFacts() else NO_LINK)


def _facts_of(site: request.SiteFacts) -> list[str]:
    """Whose symbols and libraries the map uses."""
    return [SYSTEM.format(system=site.system)] if site.system else [NO_SYSTEM] if site == request.SiteFacts() else []


def _of_step(reading: Reading, target: str, one: Ran) -> list[str]:
    walk, gaps, site = reading.walk, reading.gaps, reading.site
    called = one.procedure.text or one.procedure.why
    what = f"procedure {one.procedure.text}, of which no step was read" if called else f"PGM={one.program.text}" + (f", COND={one.cond.text}" if one.cond.text else "")
    odd, doubts = ([why for why in one.doubts if why.startswith(jcl.ODD) == of_form] for of_form in (True, False))

    def head() -> list[str]:
        """Made last: also a command can be of a form that is not carried out. A step that is not certain is not told as a whole."""
        gaps.cut |= bool(odd or doubts)
        said = HEAD.format(step=one.path, job=target, what=what, where=one.where) + (UNDER.format(places=gaps.few(one.under, DOUBTS_MAX)) if one.under else "")
        said += DOUBT.format(doubts=gaps.few(doubts, DOUBTS_MAX, "; ")) if doubts else ""
        return [said, *([ODD.format(what=gaps.few([why.removeprefix(jcl.ODD) for why in dict.fromkeys(odd)], DOUBTS_MAX, "; "))] if odd else [])]
    for operand, value in (("PARM ", one.parm), ("PARM in DD ", one.parm_dd), ("COND=", one.cond)):
        if value.why:
            gaps.left(value.why, operand + value.text)
    if called:
        gaps.cut = True
        return [*head(), *_facts_of(site), *gaps.told()]

    def places(them: Iterable[jcl.Told]) -> list[_Library]:
        return [_Library(place.text, why=place.why) if place.why else walk.library(place.text) for place in them]
    its = places(one.libraries)
    order = [*its, _Library(LPA, why=OUTSIDE), *(map(walk.library, site.link) if site.link else [_Library(LINK_LIST, why=OUTSIDE)])]
    tree, not_read, first_said = _Tree(reading), list[tuple[str, str]](), ""
    begin: chart.Key = ("step",)
    sketch = reading.sketch = chart.Sketch(begin)
    sketch.box(begin, f"step {one.path}", target, kind="start")
    reading.told = one.path
    for run in runs_of(one, reading.text):
        if run.odd:
            odd.append(jcl.not_carried(run.odd, run.how))
            continue
        about, says = run.how + (f", {run.said}" if run.said else ""), run.how.partition(" in ")[0]
        if run.why:
            if name := run.program or run.exec:
                sketch.arrow(begin, sketch.box(("gone", name, "", run.why), name, chart.NOT_FOLLOWED, kind="gone"), says, False)
            tree.rows.append((run.program or run.exec or "(no name)", "not followed", about))
            reading.rows.append({**row("EXEC", run.program or run.exec, _Way(), False), "why": "not_searched" if run.program or run.exec else "no_name"})
            (gaps.short if run.unknown else gaps.left)(run.why, run.program or run.exec or run.how)
            continue
        unless: Mapping[str, str] = {}
        if run.program:
            own = [*map(walk.library, run.libraries), *(places(one.dds.libraries("ISPLLIB")) if run.how.startswith("ISPSTART") else ())]
            first_said += FIRST.format(program=run.program, libraries=", ".join(library.name for library in own)) if own else ""
            walk.libraries = [*{library.name: library for library in (*own, *order)}.values()]
            before = len(walk.programs)
            way, unless = walk.follow(run.program, first=True), walk.sought(walk.libraries, run.program).unless
            if way.program is not None or way.library or not run.exec:
                found = way.program is not None or way.library
                if found:
                    reading.in_doubt(way.unless, run.program)
                label = run.program + (" ?" if found and way.unless else "")
                call(sketch, begin, way, run.program, says, False)
                reading.rows.append(row("EXEC", run.program, way, True))
                if way.program is None:
                    tree.rows.append((label, f"{way.library}, not read" if way.library else "not found", about))
                    gaps.left(way.why if own or its or site.link else SYSTEMS, run.program)
                    not_read += [(way.library, run.program)] if way.library else []
                    continue
                if len(walk.programs) > before:
                    walk.run(way.program)
                tree.add(way.program, label, run.program, about)
                if run.how.startswith("CALL") and run.libraries and way.program.library not in run.libraries:
                    odd.append(jcl.not_carried(f"{run.program}, which is not in {run.libraries[0]}, by", run.how))
                if tree.differ:
                    odd.append(jcl.not_carried(f"what {', '.join(tree.differ)} calls with the libraries of", run.how))
                    tree.differ = []
                continue
        behind = ("SYSEXEC", *(["SYSPROC"] if run.how != REXX else []))  # outside TSO only the first one is searched
        execs = [reading.place(jcl.Told(name)) for name in run.libraries] or [reading.place(told) for told in one.dds.libraries(*behind)]
        sought = reading.sought(execs, run.exec)
        unless, kind = {**unless, **sought.unless}, "command" if run.program else "exec"
        if sought.library is not None:
            tree.rows.append((f"{kind} {run.exec}{' ?' if unless else ''}", sought.library.name, about))
            sketch.arrow(begin, sketch.box(("exec", sought.library.name, run.exec), f"{kind} {run.exec}", chart.NOT_FOLLOWED, library=sought.library.name, kind="gone"), says, not unless)
            gaps.left(IN_EXEC, f"{sought.library.name}({run.exec})")
            reading.in_doubt(unless, run.exec)
            reading.rows.append({**row("EXEC", run.exec, _Way(library=sought.library.name), not unless), "why": "exec"})
            continue
        tree.rows.append((f"{kind} {run.exec}", "not found", about))
        reading.rows.append({**row("EXEC", run.exec, _Way(), False), "why": "not_searched" if unless else "not_found"})
        sketch.arrow(begin, sketch.box(("gone", run.exec, kind), f"{kind} {run.exec}", chart.NOT_FOUND, kind="gone"), says, not unless)
        searched = [library.name for library in execs if library.name not in sought.unless]
        whys = [NO_COMMAND if run.program else "", "" if execs else NO_EXECS.format(names=" or ".join(behind)), _missing(searched, unless, NO_EXEC)]
        (gaps.short if unless else gaps.left)("; ".join(filter(None, whys)), run.exec)  # what an exec that was not read starts is not known
        if run.program:  # neither a command of TSO nor one of the libraries that were searched
            odd.append(jcl.not_carried(f"{run.exec} {run.said}".strip(), run.how.removeprefix("command ")))
    sketch.certain = not (odd or doubts)
    sketch.left_of(IN_DOUBT, [*doubts, *odd])
    for why, them in gaps.open.items():  # what is told from here on is of sources and files, not of calls
        sketch.left(why, *them)
    of_sources, used = list[Row](), dict[str, list[str]]()
    for program in walk.programs:
        named = [section["name"] for section in program.facts["sections"] if section["name"]]
        for section in program.facts["sections"]:
            if section["name"]:  # of a program with another name than its sections, the first section can come from the member of that name
                also = [program.name] if section["name"] == named[0] and program.name not in named else []
                of_sources += sources_of(reading, program.library, [section["name"], *also], section["when"], section["patched"])
            for file in section["files"]:
                if file[:1].islower():
                    gaps.left(AT_RUN_TIME, f"a file of {section['name']} ({program.name})")
                else:
                    used.setdefault(file.partition(" ")[0], []).append(program.name)
    for library, name in not_read:
        of_sources += sources_of(reading, library, [name])
    by = {name: gaps.few(list(dict.fromkeys(them)), USERS_MAX) for name, them in used.items()}
    names, unread = {file.name for file in one.dds.files}, one.dds.missing
    files = [("" if file.place else file.name, file.text, by.get(file.name, "" if file.name in OF_SYSTEM else NOT_SEEN) if file.read and not file.place else "") for file in one.dds.files]
    files += ((name, NOT_IN_READ.format(unread=unread) if unread else NOT_IN_JCL, them) for name, them in by.items() if name not in names)
    programs = gaps.table(("Name", "Library", "Made by, or started by"), tree.rows, "the programs")
    sources = gaps.table(("Section", "Compiled", "Member", "Changed", "By the dates"), of_sources, "the sources")
    dds = gaps.table(("DD", "Data set", "Used by, of the programs read"), files, "the DD statements")
    run_time = tree.of_run_time()
    return [*head(), LEGEND, " ".join([_searched(order, site) + first_said, *_facts_of(site)]), "", "Programs:", *programs, *([""] if run_time else []), *run_time, *gaps.told(),
            "", "Sources:", *sources, "", "DD statements:", *dds]


def _told(reading: Reading, target: str, text: str, whole: bool, step: str) -> list[str]:
    gaps = reading.gaps
    if not whole:
        gaps.short(FIRST_PART, target)
    skeleton = jcl.what_is(target, text) == "skeleton"
    if skeleton:
        gaps.left(SKELETON, target)
    elif not jcl.begins_with_jcl(text):
        gaps.left(NO_JOB, target)
    them = [] if skeleton else [one for job in reading.jobs(target, text, whole) for one in steps_of(job)]
    all_known = not gaps.open and not any(one.doubts for one in them)
    fits = [[one for one in them if fit(one)] for fit in (  # the name in full, a part of it, the program
        lambda one: one.path == step, lambda one: step in one.names, lambda one: one.program.text == step)]
    chosen = next(filter(None, fits), []) if step else them
    if len(chosen) == 1:
        return _of_step(reading, target, chosen[0])
    gaps.cut |= bool(gaps.open)  # more steps can stand in what was not read
    rows: list[Row] = []
    for one in chosen or them:
        runs = runs_of(one, reading.text)
        gaps.cut |= any(run.unknown for run in runs)
        doubts = [*one.doubts, *(jcl.not_carried(run.odd, run.how) for run in runs if run.odd)]
        for doubt in doubts:
            gaps.short(doubt, one.path)
        for run in runs:
            if run.why and (run.program or run.exec):
                gaps.left(run.why, f"{run.program or run.exec} of {one.path}")
        rows.append((one.path + (" ?" if doubts else ""),
                     f"procedure {one.procedure.text}, of which no step was read" if one.procedure.text or one.procedure.why else f"PGM={one.program.text}",
                     "; ".join(f"{run.program or run.exec or run.why} ({run.how})" for run in runs if run.program != one.program.text and not run.odd)))
    if reading.defined:
        gaps.left(ONLY_DEFINED, *reading.defined)
    reading.why = "not_one" if chosen else "not_readable"
    begin = "" if not step else MANY if chosen else NO_STEP if all_known else NO_STEP_SEEN
    steps = gaps.table(("Step", "Runs", "Starts"), rows, "the steps")
    return [begin.format(job=target, step=step) + STEPS.format(job=target), *steps, *(["", *facts] if (facts := _facts_of(reading.site)) else []), *gaps.told()]


def step_map(
    backend: ZosBackend, config: bridge.FTPConfig, args: Mapping[str, Any], caller: str | None, *, clock: Callable[[], float] = time.monotonic,
    further: bool = False,
) -> dict[str, Any]:
    """The text of the map. An error only when the member that holds the JCL is not read; of all else it says why it is missing."""
    try:
        wanted = request.map_asked(args)
        dsn, member = bridge._check_dataset_policy(config, wanted.job if wanted else "")
        if wanted is None or member is None:
            raise bridge._InvalidParamsError("job takes the member that holds the JCL")
        target = bridge.canonical_dataset_name(dsn, member)
        walk = _Walk(backend, config, (), caller, clock, own=wanted.site.sources, nowhere=nowhere(wanted.site.link), step=True, further=further)
        got = walk.text_of(dsn, member)
        if isinstance(got, bridge.ToolError):
            return got
        reading = Reading(walk, wanted.site)
        text, room = "\n".join(_told(reading, target, *got, wanted.step)), bridge._spool_budget(config.max_bytes)[0] // 2
        whole = not (walk.cut or reading.gaps.cut) and len(text) <= room
        if reading.why:
            read_rows.give(lambda: {"why": reading.why})
        else:
            certain = reading.sketch is not None and reading.sketch.certain
            give_rows(walk, not (walk.cut or reading.gaps.cut), [{**one, "certain": one["certain"] and certain} for one in reading.rows])
        if len(text) > room:
            text = text[:room - len(CUT) - 1]
            text = f"{text.rpartition('\n')[0] or text}\n{CUT}"
        result = {**bridge._tool_result(text, frame_tool=TOOL, frame_target=target), "structuredContent": {"truncated": not whole}}
        return result if reading.sketch is None else charted(result, walk, reading.sketch, f"step {reading.told} of {target}", whole)
    except Exception as exc:  # noqa: BLE001 — mapped to stable codes
        return bridge._failure(exc)
