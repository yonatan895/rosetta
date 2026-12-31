# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Where a turn looks on when its question names no z/OS system (docs/agent.md#several-zos-systems; ADR-0017,
amendment of 2026-12-29).

Code chose the first system of such a turn (`rosetta.zos_systems`), so what is not found there may lie on another
one. It is looked for once on each other connector, in the same step: the systems of one connector are read through
one z/OS user on one host, so they are one place to look in. Each look is an ordinary read, audited and listed as
one. It counts in the reads of a question and not as a call that the planner made, and its connector keeps half of
the names that may be refused for those that people ask for (mcp/refused_names.py). `not_looked_for` says what was
not looked for where, so that no answer hides it."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final

from rosetta.agent.live_state import JOBS_NONE_LINE, ZosObservation, ZosRows, longer_wait
from rosetta.agent.source_result import SourceRead
from rosetta.agent.splunk_tool import SplunkObservation
from rosetta.agent.tools import TOOLS, Observation
from rosetta.site_map import System
from rosetta.tool_names import JAVA_TOOL, MAP_TOOL, PROGRAM_TOOL, USS_LIST
from rosetta.zos_names import split_system
from rosetta.zos_systems import NAME_IT, NOT_LOOKED_FOR, TurnSystems, listed

if TYPE_CHECKING:
    from rosetta.agent.tool_guidance import Guidance

# The code of a look that its connector did not make.
NOT_ASKED: Final = "not_asked"
# The same of a name that neither the user nor a read gave, on the system it was asked for on (ADR-0017 S57).
NAME_KEPT: Final = "name_kept"
_KEPT_BACK: Final = frozenset({NOT_ASKED, NAME_KEPT})
# Codes of a connector that does not answer, whatever is asked for.
NO_CONNECTION: Final = frozenset({"timeout", "logon_failed", "tls_error", "not_configured", "unauthorized"})
# Codes of a thing that z/OS has and that cannot be read as it was asked for.
NOT_READ_SO: Final = frozenset({"not_text", "is_library", "not_a_program", "program_not_whole", "program_too_large", "not_java", "java_damaged",
                                "java_too_large", "is_directory", "not_a_directory", "not_a_file", "file_not_text"})
# Names that one sentence of an answer gives; more are counted.
NAMES_SAID_MAX: Final = 6
AND_MORE: Final = "{count} more"


def missed(made: Observation) -> bool:
    """Whether what a read asked for may lie on another system. Its own shows no such data set, member, path or job: there is none, or the
    user may not read it, for which z/OS has one word; an empty list shows it too. Or it is not on disk there, or the call brought no word
    of z/OS on it. A log that a listed job does not have is on no other system."""
    if not isinstance(made, ZosObservation) or made.code in NOT_READ_SO or made.code == NAME_KEPT:
        return False
    if made.has_content:
        return JOBS_NONE_LINE in made.body if made.tool == "job_status" else isinstance(made, ZosRows) and not made.members and made.tool != USS_LIST  # a directory without entries is there
    return (made.tool, made.outcome, made.code) != ("jes_spool_read", "not_found", "not_found")


def answered(made: Observation) -> bool:
    """Whether z/OS said something of what was asked for, if only that it shows no such name."""
    return made.has_content or made.outcome == "not_found" or made.code in NOT_READ_SO or made.code == "not_online"


def logon_refused(made: Sequence[Observation]) -> bool:
    """Whether a logon was refused in this turn. Then nothing is looked for elsewhere: the systems may share the users of one security
    product, which suspends a user after a few refused logons."""
    return any(one.code == "logon_failed" for one in made)


def take_in(made: list[Observation], result: Observation) -> None:
    """A read among those of the turn: in the place of the same look, where that was held back, so that no answer says of one name both that
    it was asked for on a system and that it was not."""
    at = next((n for n, one in enumerate(made) if one.code in _KEPT_BACK and (one.tool, one.target) == (result.tool, result.target)), len(made))
    made[at:at + 1] = [result]


def asked_on(turn: TurnSystems, tool: str | None, args: Mapping[str, Any] | None,
             made: Sequence[Observation]) -> tuple[tuple[dict[str, Any], str] | None, bool]:
    """A z/OS request and its system, as `TurnSystems.take` gives them, and whether what is not found there is looked for on the others:
    where the question names no system. What a text read on one system names belongs to it, as the data sets of a job do, and is looked for
    there alone. A request that names no system goes to that one, else to the one whose site list alone holds the library, else, in place of
    the default, to the one that the rows of Splunk show, else to the first that has the tool."""
    taken, able = turn.take(args), _able(turn, tool)
    if taken is None or not turn.open:
        return taken, taken is not None and turn.may_lie_elsewhere
    name, member = _asked_for(taken[0])
    of = _one(split_system(one.target)[0] for one in made if isinstance(one, ZosObservation) and one.has_content and not missed(one)
              and text_names(one.plain, name or member))
    if turn.names_one(args):
        return taken, taken[1] != of
    if of in able:
        return (taken[0], of), False
    site = turn.site
    system = _one(one.name for one in site.systems for role in site.roles if name in site.libraries(role, one))
    if not system and turn.why == "default":
        system = shown_by_rows(turn.site.systems, {name, member} - {""}, made)
    return (taken[0], system if system in able else able[0] if able else turn.first), True


def looks(turn: TurnSystems, guide: Guidance | None, reads: Sequence[SourceRead], asked: Collection[SourceRead],
          made: Sequence[Observation]) -> list[SourceRead]:
    """The reads that look for what these missed, none on a connector that was asked for it already, or that did not answer in this turn. A
    call map, which is many reads, is made only where it is asked for, and C, which takes long to make, once z/OS said that the program is
    not there: a call that ran out of its time can have found it."""
    found: list[SourceRead] = []
    if logon_refused(made):
        return found
    silent = {turn.lane(split_system(one.target)[0]) for one in made if isinstance(one, ZosObservation) and one.code in NO_CONNECTION}
    for read in (one for one in reads if one.tool != MAP_TOOL and not (longer_wait(one) and _no_word_on(one, made))):
        for system in turn.others(split_system(read.key)[0]):
            library = guide.library_on(read, system, asked) if guide is not None else ""
            if library is None or system not in _able(turn, read.tool) or turn.lane(system) in silent:
                continue
            there = _there(read, system, library)
            if not any(one.tool == there.tool and split_system(one.key)[1] == split_system(there.key)[1]
                       and turn.lane(split_system(one.key)[0]) == turn.lane(system) for one in (*asked, *found)):
                found.append(there)
    return found


def _no_word_on(read: SourceRead, made: Sequence[Observation]) -> bool:
    """Whether the last call for this name brought no word of z/OS on it."""
    last = next((one for one in reversed(made) if (one.tool, one.target) == (read.tool, read.shown)), None)
    return last is not None and last.outcome == "unavailable" and last.code != "not_online"


def not_looked_for(turn: TurnSystems, guide: Guidance | None, made: Sequence[Observation], looked_for: Collection[SourceRead]) -> str:
    """The sentences on what a system did not show, or gave no answer to, and which others were not asked for it. `looked_for` are the reads
    of the turn of which `asked_on` says that it is looked for on every system."""
    def name_of(tool: str, target: str) -> str:
        return (guide.kind_asked(tool, target) if guide is not None else "") or split_system(target)[1]

    asked: dict[str, set[str]] = {}
    unseen: dict[str, set[str]] = {}
    for one in made:
        system, name = split_system(one.target)[0], name_of(one.tool, one.target)
        if not isinstance(one, ZosObservation) or one.code in _KEPT_BACK:
            continue
        asked.setdefault(name, set()).add(turn.lane(system))
        if missed(one):
            unseen.setdefault(name, set()).add(system)
        else:
            unseen.setdefault(name, set()).discard(system)
    left: dict[tuple[tuple[str, ...], str], list[str]] = {}
    for tool, name in dict.fromkeys((one.tool, name_of(one.tool, one.shown)) for one in looked_for):
        others = turn.left_out(asked[name]) if unseen.get(name) else ()
        cannot = [one for one in others if one in turn.systems and one not in _able(turn, tool)]
        for systems, advice in ([one for one in others if one not in cannot], NAME_IT), (cannot, ""):
            if systems:
                left.setdefault((tuple(turn.names.get(one, one) for one in systems), advice), []).append(name)
    return " ".join(NOT_LOOKED_FOR.format(systems=listed(systems), names=listed(
        names if len(names) <= NAMES_SAID_MAX else [*names[:NAMES_SAID_MAX], AND_MORE.format(count=len(names) - NAMES_SAID_MAX)])) + advice
        for (systems, advice), names in left.items())


def _able(turn: TurnSystems, tool: str | None) -> tuple[str, ...]:
    """The systems of the turn that have a tool."""
    return {PROGRAM_TOOL: turn.programs, JAVA_TOOL: turn.java, MAP_TOOL: turn.maps}.get(tool or "", turn.systems)


def _asked_for(args: Mapping[str, Any]) -> tuple[str, str]:
    """The name of what a request asks for, "" for a kind of library or a pattern, and the member."""
    whole = next((str(args[key]) for key in ("dataset", "library", "job_id", "job_name", "path") if key in args), "")
    name, _, member = whole.partition("(") if "path" not in args else (whole, "", "")
    kind = any(key in args for key in ("dataset", "library")) and "." not in name
    return "" if kind else name, (member.rstrip(")") or str(args.get("member", ""))).upper()


def text_names(text: str, name: str) -> bool:
    """Whether a text gives a name, whole: no part of a longer one."""
    return bool(name) and re.search(rf"(?<![\w#$@.&/-]){re.escape(name)}(?![\w#$@/-]|\.[\w#$@])", text) is not None


def _one(found: Iterable[str]) -> str:
    """The one of these; "" for none or several."""
    return names.pop() if len(names := set(found)) == 1 else ""


def _rows(made: SplunkObservation) -> Iterator[dict[str, str]]:
    for line in made.body.splitlines() if made.has_content else ():
        try:
            row = json.loads(line) if line.startswith("{") else None
        except ValueError:
            continue
        if isinstance(row, dict):
            yield {column: str(value).strip().upper() for column, value in row.items()}


def shown_by_rows(systems: Sequence[System], names: Collection[str], made: Sequence[Observation]) -> str:
    """The one of these systems in the rows that hold one of these names, or in all rows where none does. The built-in searches show it in
    the column `system`. In a search of the site's own it is a column that holds a system in every row and none of the names: a step or a
    job may be called as a system is."""
    known = {name.upper(): one.name for one in systems for name in (one.name, *one.other_names)}
    shown: list[tuple[bool, list[str]]] = []
    for one in (one for one in made if isinstance(one, SplunkObservation)):
        rows = list(_rows(one))
        columns = {"system"} if one.of_smf else {
            column for column in set().union(*rows) if all(row.get(column) in known and row[column] not in names for row in rows)}
        shown += [(not set(names).isdisjoint(row.values()), [known[row[column]] for column in columns if row.get(column) in known]) for row in rows]
    of_these = [there for holds, there in shown if holds]
    return _one(system for there in of_these or [there for _, there in shown] for system in there)


def _there(read: SourceRead, system: str, library: str) -> SourceRead:
    """The same request on another system, there for `library` in place of the one that it names ("": as it is)."""
    shown, key, sent = split_system(read.shown)[1], split_system(read.key)[1], dict(read.sent)
    if library:
        named, argument = shown.partition("(")[0], TOOLS[read.tool].names
        shown, key, sent[argument] = (library + str(text).removeprefix(named) for text in (shown, key, sent[argument]))
    return replace(read, key=key, shown=shown, sent=sent, further=True).on(system)
