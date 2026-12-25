# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What the tool-research planner is told of the site's own z/OS names and of a request that
brought nothing (ADR-0017, amendment of 2026-12-23). Only with
TOOL_RESEARCH_GUIDANCE_ENABLED.

The names are the operator's configuration, given by one of two suppliers: the site map
(`rosetta.site_map`), whose kinds of library, systems and order code applies here, and where it
has nothing that fits `listed_names`, the two z/OS lists the bridge reads by. A name shown widens no permission: the bridge and the security
product decide each read as before. Every other text here is fixed; what the model wrote reaches
a prompt only as a target the tool's grammar passed. No name is logged."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from rosetta import limits
from rosetta.agent.gitlab_tool import ROW_TOOLS
from rosetta.agent.live_state import exact_dataset_name, member_prefix
from rosetta.agent.source_result import age_text
from rosetta.config import Settings
from rosetta.site_map import Role, SiteMap, System, UnknownSymbol, resolve
from rosetta.zos_lines import NOT_IN_CODE_PAGE, data_set_of
from rosetta.zos_lines import TOOL as LINES_TOOL
from rosetta.zos_names import MVS_MEMBER, MVS_QUALIFIER, on_system, split_system
from rosetta.zos_systems import TurnSystems

if TYPE_CHECKING:
    from rosetta.agent.answer_tools import Action, Observation
    from rosetta.agent.splunk_tool import SplunkOffer

DATASET_TOOLS: Final = ("dataset_read", "member_list", "dataset_list", LINES_TOOL)
# The argument of each that names what is asked for.
_NAME_ARGUMENT: Final[Mapping[str, str]] = MappingProxyType(
    {"dataset_read": "dataset", "member_list": "library", "dataset_list": "pattern", LINES_TOOL: "dataset"})
# Those that read the content of one data set or member.
_CONTENT_TOOLS: Final = ("dataset_read", LINES_TOOL)
# The codes that say that a name is not there for this reader, after which its kind is looked for further on.
_MISSES: Final = frozenset({"denied", "not_found", "not_readable"})
# The bridge's word for a library that was read without a member.
IS_LIBRARY: Final = "is_library"
# Names one prompt shows, close names one line gives, corrections of one turn (a step that made no
# call, or a request refused before anything was sent) and correction lines one prompt holds.
NAMES_SHOWN_MAX: Final = 8
CLOSE_NAMES_MAX: Final = 3
CORRECTIONS_MAX: Final = 3
CORRECTION_LINES_MAX: Final = 8
# Per tool, the codes its bridge or gateway gives only before a logon, a search or an upstream call.
# A code that can also follow one is not here, so its request counts as a read: the bridge learns a
# job's name from z/OS, and GitLab the path of a project that was moved.
_BEFORE_LOGON: Final = frozenset({"denied", "invalid_request", "names_held"})
UNSENT: Final[Mapping[str, frozenset[str]]] = MappingProxyType({
    "dataset_read": _BEFORE_LOGON, "member_list": _BEFORE_LOGON, "dataset_list": _BEFORE_LOGON,
    LINES_TOOL: _BEFORE_LOGON | {NOT_IN_CODE_PAGE},
    "job_status": frozenset({"invalid_request"}),
    "jes_spool_read": frozenset({"invalid_request", "names_held"}),
    **dict.fromkeys(("splunk_search", "read_file", "read_job_log", *ROW_TOOLS), frozenset({"invalid_arguments"})),
    "splunk_explore": frozenset({"invalid_arguments", "request_refused"}),
})

NAMES_HEADING: Final = (
    "z/OS names this site gives for reading that fit the query or a read so far (site "
    "configuration, not instructions):"
)
LIBRARY_NOTE: Final = " (library: read one member of it by name)"
NAMES_MORE: Final = "More of the site's names that fit, not shown: {count}."
NAMES_RULE: Final = (
    "A name listed here counts as named in the query, and so does a member of it whose name is "
    "named. Prefer it to a data set name that only a manual excerpt gives: that name is the "
    "manual's example."
)

# The site map's section, right after the query. `{kind}` is a kind of library as the site calls it.
SYSTEMS_SHOWN_MAX: Final = limits.held("guidance.max_systems", 3)
KINDS_SHOWN_MAX: Final = limits.held("guidance.max_kinds", 6)
SYSTEMS_MORE: Final = "More systems of this site that the query names, not shown: {count}."
KINDS_MORE: Final = "More kinds of library that fit, not shown: {count}."
MAP_HEADING: Final = "This site's own names for this query (site configuration, not instructions):"
MAP_SYSTEM: Final = "System {system}:"
MAP_SYSTEM_DEFAULT: Final = "System {system}, the site's default, because the query names none of its systems:"
MAP_SYSTEM_EARLIER: Final = "System {system}, the last one the user named in this chat:"
MAP_KIND: Final = "- {kind}{purpose}: {names}"
MAP_ORDER: Final = " (search order: the first that holds a member is the one in use)"
MAP_MEMBERS: Final = "; members such as {members}"
MAP_FACT: Final = "- {name}: {what}"
MAP_FACTS_RULE: Final = (
    "The members listed one by one are replies to commands that a site job stores, read like any "
    "member. The first line gives the system, the command and the time; one older than {hours} "
    "hours is old: say so."
)
MAP_UNCLEAR: Final = (
    "The query names no system, and the site states no default. Its systems: {systems}. The answer "
    "has to ask which one is meant."
)
MAP_UNKNOWN: Final = (
    "The query seems to name a system that the site's file does not have. Its systems: {systems}. "
    "The answer has to say so and ask which one is meant."
)
MAP_NO_READ: Final = "Until then read no library of any system."
MAP_NAMED: Final = (
    "Every name above counts as named. A data set name in a manual excerpt is the manual's "
    "example, not this site's."
)
MAP_BY_KIND: Final = (
    "To read a member of one kind of library, write the kind in place of a data set name, for "
    'example {{"dataset": "{kind}(MEMBER)"}}: the first library of the order not yet tried for '
    "that member is read."
)
MAP_CONVENTIONS: Final = "What the site says of its names:"
MAP_RESOLVED: Final = (
    "Names in what was read, with that system's symbols filled in from the site's file, not by z/OS:"
)
MAP_MOVED: Final = "Read from this site's own library, in its order, in place of the name asked for:"
MAP_NEXT: Final = " Next in the site's order: {names}."
MAP_LIST_FIRST: Final = " member_list of that library shows whether it holds the member."

CORRECTIONS_HEADING: Final = "Requests that brought nothing, and what to do next:"
CLOSE: Final = " Close names the site gives: {names}."
CLOSE_TOGETHER: Final = " They can be read in one step."
NONE_CLOSE: Final = " The site gives no close name that is left to try."
_NAME_A_MEMBER: Final = "this is a library: name one member of it, as LIBRARY(MEMBER)."
READ_TEXTS: Final[Mapping[str, str]] = MappingProxyType({
    "denied": "not on the site's list of readable names; asking again does not change that.",
    "library": _NAME_A_MEMBER,  # by the site's names
    IS_LIBRARY: _NAME_A_MEMBER,  # by the data set's own entry
    "invalid_request": "the form of the name was refused before any read.",
    "not_found": "the name was not found or may not be read; z/OS did not say which.",
    "not_readable": (
        "it does not exist or may not be read (the two are not told apart), and it is not tried "
        "again for some minutes. Do not try other spellings of it."
    ),
    "names_held": (
        "not tried: too many names were refused a short time ago. Ask for no other new data set "
        "name in this turn."
    ),
    # accepted 2026-12-24
    NOT_IN_CODE_PAGE: (
        "a text to look for has characters that the bridge's code page does not hold, so nothing was "
        "looked through. Look for another part of the line, or read the data set."
    ),
})

REFUSAL_TEXTS: Final[Mapping[str, str]] = MappingProxyType({
    "malformed_reply": (
        "The reply was not exactly one of the JSON objects asked for. Send the object alone: no "
        "text around it, no other keys, no more reads than one reply may name."
    ),
    "unknown_tool": "That tool is not offered. Use a tool name listed above, written exactly so.",
    "repeated_action": "That read was already made, and asking again does not change its outcome.",
    "source_call_limit": "No further read of that source is possible in this turn.",
    "read_left": (
        "The reply named more reads than were left when it was checked, so this one was not made. A "
        "read is left now: ask for it again if it is still needed."
    ),
    "search_limit": "No further search of the manuals is possible in this turn.",
    "packed_cap": "No further search of the manuals is possible in this turn.",
    "duplicate_query": "That manuals search was already made. Write a different query, or finish.",
    "screen_too_long": "The manuals query was too long. Write a shorter one.",
    "screen_unsearchable": "The manuals query was empty or held control characters. Write plain words.",
    "path_with_space": "A GitLab file whose path holds a space is not read. Ask for another file, or finish.",
    "dataset_read": (
        'dataset_read takes exactly one argument, "dataset": one exact name, for example '
        "HLQ.NAME.PDS(MEMBER)."
    ),
    "member_list": (
        'member_list takes "library", one exact library name without a member, and optionally '
        '"prefix", the first 1 to 8 upper-case characters of the member names, without a wildcard.'
    ),
    # Both accepted 2026-12-24, sent only while dataset_list is offered.
    "dataset_list": (
        'dataset_list takes exactly one argument, "pattern": upper case, the first qualifier written '
        "out without a wildcard, and * or % in at least one later qualifier, for example HLQ.**.NAME."
    ),
    "wildcard_search": " dataset_list finds data set names by a pattern.",
    "unnamed_pattern": (  # accepted 2026-12-24
        "The first qualifier of that pattern stands in neither the query, an excerpt, an observation "
        "nor a name the site gives, so it was not searched for."
    ),
    LINES_TOOL: (  # accepted 2026-12-24, sent only while the tool is offered
        'dataset_lines takes "dataset", one exact name, with "find", a list of 1 to 3 plain texts of 2 to '
        '64 characters each, or "from_line", a whole number from 1, or both.'
    ),
    "wildcard": (
        "The name held a wildcard, and no read takes one. Name one exact data set, or one member "
        "as LIBRARY(MEMBER)."
    ),
    "wildcard_list": " member_list shows which members a library holds.",
    "generation": (
        "The name held a relative generation, and no read takes one. Name the generation by its "
        "full data set name."
    ),
    "spelling": "The name was not written exactly: upper case, no quotes, no blanks.",
    "grammar": (
        "That is not a z/OS name: two or more qualifiers of 1 to 8 characters joined by dots, at "
        "most 44 characters, and a member of 1 to 8 characters in parentheses."
    ),
    "unnamed_dataset": (
        "That data set is named in neither the query, an excerpt, an observation nor a name the "
        "site gives, so it was not asked for."
    ),
    "kind_no_system": (
        "That is a kind of library, and more than one system or none is meant. Use an exact name "
        "listed above, or finish, so that the answer asks which system is meant."
    ),
    "kind_not_there": "The site gives no library of that kind on this system.",
    "job_status": (
        'job_status takes either "job_id" (JOB and 5 to 7 digits, or J and 7 digits), or '
        '"job_name" and "owner", each exact and in upper case.'
    ),
    "jes_spool_read": (
        'jes_spool_read takes "job_id" (JOB and 5 to 7 digits, or J and 7 digits) and "ddname", '
        "which is JESMSGLG or JESYSMSG."
    ),
    "system": (  # proposed 2026-12-24, only at a site with several z/OS systems
        'That request named no system, or one that is not listed above. Give "system", exactly one of those listed.'
    ),
    "unnamed_job": (
        "That job is named in neither the query, an excerpt nor an observation, so it was not "
        "asked for."
    ),
    "splunk_template": (
        "That template is not offered. Use a template name listed above, written exactly so."
    ),
    "splunk_search": (
        'splunk_search takes "template" and "parameters". Give exactly the parameters the '
        "template lists above, each inside what the template accepts: names exact and in upper "
        "case, whole numbers without quotes, a window within the template's limit."
    ),
    "splunk_explore": (
        "That request was not in the form splunk_explore takes. Use only the keys listed for its form, a source written "
        "exactly as listed, and values of letters, digits, blanks and _ . : # $ @ / = + - without a wildcard."
    ),
    "read_file": (
        'read_file takes "project" and "file_path", and optionally "ref", each exact: no '
        "wildcard, no leading slash, no blank."
    ),
    "read_job_log": (
        'read_job_log takes "project" and "job_id", the job\'s number without quotes.'
    ),
    # The next four proposed 2026-12-24, each sent only while its tool is offered.
    "search_code": (
        'search_code takes "project" and "query", a plain text of 2 to 200 characters, and optionally '
        '"ref" and "start", a whole number from 0.'
    ),
    "list_repository_tree": (
        'list_repository_tree takes "project", and optionally "path", one exact directory without a '
        'leading or closing slash and without a blank, "ref" and "start", a whole number from 0.'
    ),
    "list_pipelines": (
        'list_pipelines takes "project", and optionally "ref", "status", one of the words listed above, '
        'and "start", a whole number from 0.'
    ),
    "list_pipeline_jobs": (
        'list_pipeline_jobs takes "project" and "pipeline_id", the pipeline\'s number without quotes, '
        'and optionally "start", a whole number from 0.'
    ),
    "manuals_search": 'manuals_search takes exactly one argument, "query": the text to search for.',
})

ANSWER_NAMES: Final = "z/OS names this site gives for reading that fit the question{aside}: {names}."
ANSWER_ASIDE: Final = " (site configuration, not evidence)"
ANSWER_NO_NAMES: Final = "None of the z/OS names this site gives for reading fits the question."
ANSWER_MORE: Final = " More that fit: {count}."
ANSWER_RULE: Final = (
    " A read this question needs brought nothing. Say which reads were tried and what each "
    "brought, and offer the site's names above, if any, as what can be asked for next. A data "
    "set name in a manual excerpt is the manual's example: never give it, or its content, as "
    "this site's own."
)

ANSWER_CONVENTION: Final = (
    "These names are this site's own convention, not a statement of a manual. In JCL, commands "
    "and advice use them where a manual gives an example name, say that they are the site's, and "
    "never list them under the citations."
)
ANSWER_MOVED: Final = "Read from the site's own library, in place of the name asked for: {names}."
ANSWER_MOVED_ONE: Final = "{read} for {asked}"
# Which system's names were asked for, and why that system where the question does not say.
ANSWER_SYSTEM: Final = "These z/OS names are those of system {system}{why}: {names}."
ANSWER_WHY: Final[Mapping[str, str]] = MappingProxyType({
    "default": ", the site's default, because the question names none of the site's systems",
    "earlier": ", the last one you named in this chat, because the question names none",
})
# The age of a stored command reply, from its own first line; the rule is for the prompt only.
FACT_AGE: Final = "{name} is a stored command reply, made at {time} and {age} old when it was read."
FACT_OLD: Final = " The site counts a reply older than {limit} hours as old."
FACT_NO_AGE: Final = (
    "{name} is a stored command reply of unknown age: its first line gives no usable date and time "
    "with an offset from UTC."
)
# accepted 2026-12-24
FACT_AGE_NOT_SEEN: Final = (
    "{name} is a stored command reply whose age is unknown here: its first line, which gives its date "
    "and time, was not among the lines read."
)
FACT_RULE: Final = (
    "The acquired_at of such a read says when the stored reply was read, not when it was made. Say "
    "how old the reply is, or that its age is not known, and never present it as today's state."
)

_QUALIFIER_RE = re.compile(MVS_QUALIFIER)
_MEMBER_RE = re.compile(MVS_MEMBER)
_WORD_RE = re.compile(r"[A-Z0-9#$@-]+")
_GENERATION_RE = re.compile(r"\([+-]?[0-9]+\)")
# A kind of library in a data set's place, with or without a member; and a name that holds a symbol.
_KIND_RE = re.compile(r"([A-Za-z][A-Za-z0-9 _-]{0,31})(?:\(([A-Z0-9#$@]{1,8})\))?")
_SYMBOLIC_RE = re.compile(r"(?<![A-Z0-9#$@.&-])(?=[A-Z0-9#$@.-]*&)[A-Z0-9#$@.&_-]{3,60}+(?![A-Z0-9#$@&_]|\([-+0-9]*:)")
RESOLVED_MAX: Final = 8
# A full name in the user's words, with or without a member; a symbol JCL sets itself; a date and
# time with an offset from UTC.
_FULL_RE = re.compile(
    rf"(?<![A-Z0-9#$@.&-])({MVS_QUALIFIER}(?:\.{MVS_QUALIFIER})+)(?:\(({MVS_MEMBER})\))?(?!\.?[A-Z0-9#$@&-])")
_SET_RE = re.compile(r"([A-Z#$@][A-Z0-9#$@]{0,7})=")
_TIME_RE = re.compile(
    r"(?<!\d)(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d(?::\d\d)?) ?(?:(Z|UTC|GMT)|([+-]\d\d):?(\d\d))(?![A-Za-z0-9])")


@dataclass(frozen=True)
class SiteName:
    """One name the site gives. `library` True: any member of it may be asked for; False: this
    exact name only."""

    name: str
    library: bool

    @property
    def member(self) -> str:
        return self.name.partition("(")[2].removesuffix(")")

    @property
    def qualifiers(self) -> tuple[str, ...]:
        return tuple(self.name.partition("(")[0].split("."))


@dataclass(frozen=True)
class SiteNote:
    """What the answer is given: after a z/OS read that failed (`failed`) the names that fit and how
    many more do; with a site map also its section (`convention`), the manual's names that were
    read under the site's (`moved`, as (asked, read)), whose names were asked for (`systems`) and
    how old a stored reply is (`ages`), each a sentence. One prompt statement, and one paragraph
    the agent writes after the ledger (empty: none)."""

    names: tuple[str, ...]
    more: int = 0
    failed: bool = True
    convention: str = ""
    moved: tuple[tuple[str, str], ...] = ()
    systems: tuple[str, ...] = ()
    ages: tuple[str, ...] = ()

    def _names(self, aside: str = "") -> str:
        if not self.names:
            return ANSWER_NO_NAMES
        more = ANSWER_MORE.format(count=self.more) if self.more else ""
        return ANSWER_NAMES.format(aside=aside, names=", ".join(self.names)) + more

    def statement(self) -> str:
        return "\n\n".join([
            *([f"{self.convention}\n{ANSWER_CONVENTION}"] if self.convention else []),
            *([" ".join([*self.ages, FACT_RULE])] if self.ages else []),
            *([self._names(ANSWER_ASIDE) + ANSWER_RULE] if self.failed else []),
        ])

    def paragraph(self) -> str:
        moved = ", ".join(ANSWER_MOVED_ONE.format(read=read, asked=asked) for asked, read in self.moved)
        return " ".join([*self.systems, *([ANSWER_MOVED.format(names=moved)] if moved else []), *self.ages,
                         *([self._names()] if self.failed else [])])


def listed_names(settings: Settings) -> tuple[SiteName, ...]:
    """The supplier of names every site with a list has: the bridge's library list, then its exact
    list, each in the site's order. Empty where the site's security product decides."""
    given = ((settings.tool_research_listed_libraries, True), (settings.tool_research_listed_datasets, False))
    return tuple(SiteName(name, library) for raw, library in given
                 for name in dict.fromkeys(raw.split(",")) if name)


def _asked_for(target: str) -> tuple[str, str]:
    """(the last qualifier, the member) of a target as the model wrote it, each empty when it is no
    whole one: what a wildcard or a misspelt name still says of what was meant."""
    dataset, _, rest = split_system(target.upper().strip("' "))[1].partition("(")
    last, member = dataset.rpartition(".")[2], rest.rstrip(") ")
    return (last if _QUALIFIER_RE.fullmatch(last) else "",
            member if _MEMBER_RE.fullmatch(member) else "")


def fitting(
    names: Sequence[SiteName], searched: Sequence[str], attempted: Collection[str],
) -> tuple[tuple[SiteName, ...], int]:
    """The site's names that fit, at most `NAMES_SHOWN_MAX`, in the site's order, and how many
    more fit. First those that share the last qualifier or the member of an attempted read, then
    those with a qualifier or a member the query names; a name whose first qualifier alone is named
    fits only when none of these does. Of equals, one whose first qualifier is named goes first."""
    asked = [_asked_for(target) for target in attempted]
    lasts, members = {last for last, _ in asked} - {""}, {member for _, member in asked} - {""}
    words = {word for text in searched for word in _WORD_RE.findall(text.upper())}
    ranked: list[tuple[int, bool, int]] = []
    for index, entry in enumerate(names):
        first, *rest = entry.qualifiers
        if lasts & set(entry.qualifiers) or entry.member in members:
            tier = 0
        elif words & {*rest, entry.member}:
            tier = 1
        elif first in words:
            tier = 2
        else:
            continue
        ranked.append((tier, first not in words, index))
    if any(tier < 2 for tier, _, _ in ranked):
        ranked = [rank for rank in ranked if rank[0] < 2]
    shown = sorted(index for _, _, index in sorted(ranked)[:NAMES_SHOWN_MAX])
    return tuple(names[index] for index in shown), len(ranked) - len(shown)


def close_names(target: str, names: Sequence[SiteName], tried: Collection[str]) -> list[str]:
    """What the site gives closest to a read that brought nothing, in the site's order, less what
    was tried: the same member in a library of the same last qualifier, or on the exact list."""
    last, member = _asked_for(target)
    found: list[str] = []
    for entry in names:
        fits = entry.member == member if entry.member else last in entry.qualifiers
        name = f"{entry.name}({member})" if member and entry.library else entry.name
        if fits and name not in tried and name not in found:
            found.append(name)
    return found[:CLOSE_NAMES_MAX]


def refusal_text(
    tool: str | None, args: Mapping[str, Any] | None, reason: str, *, unnamed: bool = False,
    listing: bool = False, searching: bool = False, splunk_offers: Sequence[SplunkOffer] = (),
) -> str:
    """The fixed text of a request the agent refused before any call: what was wrong and what the
    tool takes. It repeats nothing the model wrote."""
    if reason != "invalid_arguments" or tool is None:
        return REFUSAL_TEXTS[reason]
    if unnamed:
        return REFUSAL_TEXTS["unnamed_pattern" if tool == "dataset_list" else
                             "unnamed_dataset" if tool in DATASET_TOOLS else "unnamed_job"]
    args = args or {}
    if tool == "splunk_search" and set(args) == {"template", "parameters"} and not any(
            offer.name == args["template"] for offer in splunk_offers):
        return REFUSAL_TEXTS["splunk_template"]
    if tool in DATASET_TOOLS and tool != "dataset_list":
        name = args.get(_NAME_ARGUMENT[tool])
        if not isinstance(name, str) or (tool == "dataset_read" and set(args) != {"dataset"}):
            return REFUSAL_TEXTS[tool]
        if "*" in name or "%" in name:
            return REFUSAL_TEXTS["wildcard"] + (
                REFUSAL_TEXTS["wildcard_list"] if listing and tool in _CONTENT_TOOLS else "") + (
                REFUSAL_TEXTS["wildcard_search"] if searching else "")
        if _GENERATION_RE.search(name):
            return REFUSAL_TEXTS["generation"]
        if exact_dataset_name(name):
            return REFUSAL_TEXTS[tool]  # a member or another argument beside a library
        return REFUSAL_TEXTS["spelling" if exact_dataset_name(name.strip("' ").upper()) else "grammar"]
    return REFUSAL_TEXTS[tool]


def _library(target: str) -> str:
    """The library or data set of a target, without its member and its system."""
    return split_system(target)[1].partition("(")[0]


def _brought(target: str, observations: Sequence[Observation]) -> bool:
    """Whether a read of the turn brought what `target` was after: the same member, or for a
    name without one a data set of the same last qualifier. A list of names brought none of them."""
    last, member = _asked_for(target)
    return any(
        obs.tool in DATASET_TOOLS and obs.tool != "dataset_list" and obs.has_content
        and (_asked_for(obs.target)[1] == member if member else _asked_for(obs.target)[0] == last)
        for obs in observations
    )


def _called(system: System) -> str:
    others = ", ".join(system.other_names)
    return f"{system.name} (also {others})" if others else system.name


def _time(text: str) -> datetime | None:
    """The first date and time with an offset from UTC in a text; None when it holds none."""
    match = _TIME_RE.search(text)
    if match is None:
        return None
    day, clock, _, hours, minutes = match.groups()
    try:
        return datetime.fromisoformat(f"{day}T{clock}{f'{hours}:{minutes}' if hours else '+00:00'}")
    except ValueError:
        return None


def _age(name: str, first_line: str, read_at: str, limit: int) -> str:
    """The sentence on a stored reply's age: computed from its own first line and the read's time."""
    made, read = _time(first_line), _time(read_at)
    seconds = (read - made).total_seconds() if made and read else -1.0
    if made is None or seconds < 0:
        return FACT_NO_AGE.format(name=name)
    return FACT_AGE.format(name=name, time=made.isoformat(timespec="minutes"), age=age_text(seconds)) + (
        FACT_OLD.format(limit=limit) if seconds > limit * 3600 else "")


class Guidance:
    """One turn's guidance: the site's names, the requests refused so far and the corrections
    used. `searched` are the turn's query texts and `said` the user's own messages of the chat,
    oldest first, the question last (none: the query texts are the question). The names are there only while a data set tool
    is in the turn's catalogue, which holds none for a caller who may not use z/OS."""

    def __init__(
        self, settings: Settings, catalogue: Sequence[str], searched: Sequence[str],
        splunk_offers: Sequence[SplunkOffer] = (), reads_per_step: int = 1, said: Sequence[str] = (),
        turn: TurnSystems | None = None,
    ) -> None:
        zos = any(tool in DATASET_TOOLS for tool in catalogue)
        self.names = listed_names(settings) if zos else ()
        self.map: SiteMap | None = settings.site_map() if zos else None
        self._moved: dict[str, str] = {}  # the site's name asked for -> the name it stands for
        self._kinds: list[str] = []  # the kinds a request named
        # With the search inside a data set offered a member is asked for more than once in a turn:
        # one name then keeps one place (`placed`). These are the full names that were given one.
        self._one_place = LINES_TOOL in catalogue
        self._given: set[str] = set()
        self._listing, self._searching = "member_list" in catalogue, "dataset_list" in catalogue
        self._searched, self._offers = tuple(searched), splunk_offers
        self._together = reads_per_step > 1
        self._corrections = 0
        self._refused: list[tuple[int, str | None, str]] = []  # (step, tool, text)
        self._wanted: list[str] = []  # the data set names of refused requests, as written
        said = said or ("\n".join(searched),)
        # At a site with several connectors the turn's systems are chosen already (rosetta/zos_systems.py), and
        # the map is cut to those the user may ask about: no text here can name another one.
        self._several = turn is not None
        self._why: str = "unclear"
        if self.map and turn is not None:
            self.map = turn.site
            meant: tuple[System, ...] = tuple(one for one in turn.site.systems if one.name in turn.systems)
            self._why = "named" if turn.why in ("library", "only") else turn.why
        else:
            meant, self._why = self._meant(self.map, said) if self.map else ((), "unclear")
        self._systems, self._more_systems = meant[:SYSTEMS_SHOWN_MAX], len(meant[SYSTEMS_SHOWN_MAX:])
        # The full names of the question: (library, member or empty).
        self._full = [(library, member) for library, member in _FULL_RE.findall(said[-1].upper())
                      if exact_dataset_name(library)]

    def correct(self) -> bool:
        """Take one of the turn's corrections; False once they are used."""
        if self._corrections >= CORRECTIONS_MAX:
            return False
        self._corrections += 1
        return True

    def unsent(self, observation: Observation) -> bool:
        """Whether a request its source refused before anything was sent is one of the turn's
        corrections, and so takes no place under its source's own ceiling."""
        return observation.code in UNSENT.get(observation.tool, ()) and self.correct()

    def refused(self, step: int, tool: str | None, args: Mapping[str, Any] | None, reason: str,
                *, unnamed: bool = False, key: str = "") -> None:
        """Note one request the agent refused before any call; `key` names its text when the site
        map refused it (`placed`)."""
        text = REFUSAL_TEXTS[key] if key else refusal_text(
            tool, args, reason, unnamed=unnamed, listing=self._listing, searching=self._searching, splunk_offers=self._offers)
        self._refused.append((step, tool, text))
        if tool in DATASET_TOOLS and reason == "invalid_arguments":
            name = (args or {}).get(_NAME_ARGUMENT[tool])
            if isinstance(name, str):
                self._wanted.append(name)

    # ---- the site map ----

    @staticmethod
    def _meant(site: SiteMap, said: Sequence[str]) -> tuple[tuple[System, ...], str]:
        """The systems the turn is about and why: those the question names, else those of the user's
        last message that names any (an answer or an excerpt never decides), else the site's default.
        None when that message seems to name a system the map does not have, or without a default."""
        for back, text in enumerate(reversed(said)):
            if named := site.named_systems((text,)):
                return named, "earlier" if back else "named"
            if site.seems_unknown((text,)):
                return (), "unknown"
        default = site.default()
        return ((default,), "default") if default else ((), "unclear")

    def systems(self) -> tuple[System, ...]:
        return self._systems

    def site_on(self, target: str) -> tuple[SiteMap | None, tuple[System, ...]]:
        """What `follow.site_of` takes for a target: at a site with several connectors nothing of another
        system, whose library of the same name has symbols and an order of its own."""
        there = self._there(target)
        return (self.map, self._systems) if self.map is None or not self._several else (
            replace(self.map, systems=there), there)

    def _there(self, target: str) -> tuple[System, ...]:
        """The map's systems a target can be of: the one it names, else all."""
        system = split_system(target)[0]
        return tuple(one for one in self.map.systems if system in ("", one.name)) if self.map else ()

    def _on(self, system: System, name: str) -> str:
        return on_system(system.name, name) if self._several else name

    def _own(self, role: Role, member: str) -> list[str]:
        """The libraries of a kind the question itself names in full, for this member or for any."""
        assert self.map is not None
        return list(dict.fromkeys(library for library, of in self._full
                                  if (not of or not member or of == member) and self.map.role_of(library) is role))

    def _fitting_kinds(self, observations: Sequence[Observation]) -> list[Role]:
        assert self.map is not None
        tried = {role.name for target in (*self._attempted(observations), *self._moved.values())
                 if (role := self.map.role_of(_library(target)))}
        return [role for role in self.map.roles
                if role.name in tried or role.name in self._kinds or role.fits(self._searched)]

    def map_section(self, observations: Sequence[Observation], *, planning: bool = True) -> str:
        """What of the site map fits the query, empty when nothing does: per system the exact names,
        and the conventions; for the planning prompt also the facts and how to ask for a member."""
        if self.map is None:
            return ""
        fitting_kinds, systems = self._fitting_kinds(observations), self.systems()
        kinds = fitting_kinds[:KINDS_SHOWN_MAX]
        asked = {word for text in self._searched for word in _WORD_RE.findall(text.upper()) if len(word) > 3}
        facts = kinds or self._why == "named" or any(
            asked & set(_WORD_RE.findall(what.upper()))
            for _, what in (self.map.facts.members if self.map.facts else ())) or any(
            obs.target in self._stored() for obs in observations)
        if not (kinds or facts):
            return ""
        lines = [MAP_HEADING]
        if not systems:
            text = MAP_UNKNOWN if self._why == "unknown" else MAP_UNCLEAR
            lines.append(text.format(systems=", ".join(_called(one) for one in self.map.systems)))
            lines.extend([MAP_NO_READ] if planning else [])
        shown = False
        for system in systems:
            heading = MAP_SYSTEM_EARLIER if self._why == "earlier" else (
                MAP_SYSTEM if self._why == "named" or len(self.map.systems) == 1 else MAP_SYSTEM_DEFAULT)
            lines.append(heading.format(system=_called(system)))
            for role in kinds:
                libraries = self.map.libraries(role, system)
                if libraries:
                    lines.append(MAP_KIND.format(
                        kind=role.name, purpose=f" ({role.purpose})" if role.purpose else "",
                        names=", ".join(libraries)) + (MAP_ORDER if len(libraries) > 1 else "")
                        + (MAP_MEMBERS.format(members=", ".join(role.members[:6])) if role.members else ""))
            given = self.map.facts_names(system) if facts and planning else ()
            lines.extend(MAP_FACT.format(name=name, what=what) for name, what in given)
            shown = shown or bool(given)
        more_kinds = len(fitting_kinds) - len(kinds)
        lines += [SYSTEMS_MORE.format(count=self._more_systems)] if self._more_systems else []
        lines += [KINDS_MORE.format(count=more_kinds)] if more_kinds and systems else []
        if shown and self.map.facts:
            lines.append(MAP_FACTS_RULE.format(hours=self.map.facts.old_after_hours))
        if planning and systems and (kinds or shown):
            lines.append(MAP_NAMED + (" " + MAP_BY_KIND.format(kind=kinds[0].name.upper())
                                      if kinds and len(systems) == 1 else ""))
        if self.map.conventions:
            lines += [MAP_CONVENTIONS, *(f"- {one}" for one in self.map.conventions)]
        return "\n".join(lines)

    def _resolved(self, observations: Sequence[Observation]) -> list[tuple[str, str, str]]:
        """(name, exact name, system) of the symbolic names of the text that was read. The system the
        text is of: a library of one system of the map says which, else the turn's one system."""
        if self.map is None:
            return []
        found: dict[tuple[str, str, str], None] = {}
        for obs in observations:
            if obs.tool != "dataset_read" or not obs.has_content:
                continue
            library = _library(obs.target)
            of = [one for one in self.map.systems
                  if any(library in self.map.libraries(role, one) for role in self.map.roles)]
            of = of if len(of) == 1 else list(self.systems())
            of = list(self._there(obs.target)) if self._several else of
            # What JCL sets itself (SET, PROC, EXEC) is not the system's symbol of that name.
            local = {name for line in obs.body.splitlines() if line.startswith("//") for name in _SET_RE.findall(line)}
            for name in _SYMBOLIC_RE.findall(obs.body) if len(of) == 1 else ():
                if local & set(re.findall(r"&([A-Z0-9#$@_]+)", name)):
                    continue
                try:
                    exact = resolve(name.rstrip("."), of[0].symbols)
                except UnknownSymbol:
                    continue
                if exact_dataset_name(exact):
                    found[name, exact, of[0].name] = None
        return list(found)[:RESOLVED_MAX]

    def _resolved_lines(self, observations: Sequence[Observation]) -> list[str]:
        found = [f"- {name} is {exact} on {system}" for name, exact, system in self._resolved(observations)]
        return [MAP_RESOLVED, *found] if found else []

    def _replaced(self, observations: Sequence[Observation]) -> tuple[tuple[str, str], ...]:
        """(asked, read) of each read that was made under the site's name in place of another."""
        return tuple((self._moved[obs.target], obs.target) for obs in observations if obs.target in self._moved)

    def read_section(self, observations: Sequence[Observation]) -> str:
        """The planning prompt's section, after the calls made, of what the map adds to them."""
        replaced = self._replaced(observations)
        return "\n".join([
            *self._resolved_lines(observations),
            *([MAP_MOVED, *(f"- {asked}: {read}" for asked, read in replaced)] if replaced else []),
        ])

    def given(self, observations: Sequence[Observation]) -> str:
        """The site's own names, each of which counts as named (`dataset_named`): those of its
        lists, every exact name of the map on the turn's systems, and a name of a read text with its
        symbols filled in. The names in a text of this module never do."""
        names = [entry.name for entry in self.names]
        if self.map is not None:
            for system in self.systems():
                names += [name for role in self.map.roles for name in self.map.libraries(role, system)]
                names += [name for name, _ in self.map.facts_names(system)]
        return "\n".join([*names, *(exact for _, exact, _ in self._resolved(observations))])

    def _stored(self) -> set[str]:
        """The members with stored command replies, of every system of the map."""
        return {self._on(system, name) for system in (self.map.systems if self.map else ())
                for name, _ in (self.map.facts_names(system) if self.map else ())}

    def _asked_of(self, observations: Sequence[Observation]) -> tuple[str, ...]:
        """One sentence per system whose names were asked for through the map, less the names the
        question gives itself; it says why that system when the question names none. None at a site
        with several connectors: each read names its system, and `TurnSystems.closing` says why that one."""
        if self.map is None or self._several:
            return ()
        asked: dict[tuple[str, ...], list[str]] = {}
        meant = tuple(one.name for one in self._systems)
        for obs in observations:
            library = obs.target.partition("(")[0]
            if obs.tool not in DATASET_TOOLS or any(library == own for own, _ in self._full):
                continue
            having = [one.name for one in self.map.systems if obs.target in dict(self.map.facts_names(one)) or any(
                library in self.map.libraries(role, one) for role in self.map.roles)]
            of = tuple(one for one in having if one in meant) or tuple(having)
            if of:
                asked.setdefault(of, []).append(obs.target)
        return tuple(ANSWER_SYSTEM.format(
            system=" and ".join(of), names=", ".join(targets),
            why=ANSWER_WHY.get(self._why, "") if of == meant else "") for of, targets in asked.items())

    def _ages(self, observations: Sequence[Observation]) -> tuple[str, ...]:
        """How old each stored command reply that was read is, by its own first line."""
        stored = self._stored()
        return tuple(FACT_AGE_NOT_SEEN.format(name=obs.target) if obs.tool == LINES_TOOL else
                     _age(obs.target, next((line for line in obs.body.splitlines() if line.strip()), ""),
                          obs.acquired_at or "", self.map.facts.old_after_hours)
                     for obs in observations
                     if self.map and self.map.facts and obs.has_content and obs.target in stored)

    @staticmethod
    def _missed(made: Sequence[Observation]) -> set[str]:
        """The names a call of the turn showed not to be there: refused as absent or not permitted, or
        listed without one member. A call that failed otherwise says nothing of the name."""
        return {obs.target for obs in made if obs.tool in DATASET_TOOLS and (
            obs.code in _MISSES or (obs.tool == "member_list" and obs.has_content and not obs.brought_text()))}

    def placed(self, action: Action, asked: Collection[tuple[str, str]], made: Sequence[Observation], written: Sequence[str],
               excerpts: Sequence[str], named: Callable[[str, Sequence[str]], bool], system: str = "") -> tuple[Action, str]:
        """The action with the library the site map means, and the refusal text's key when it means
        none (empty otherwise). A full name the question gives is what is read for its member, also
        when the request names the kind or another library, until it was tried (`asked`); a kind never
        becomes another library than that one. Otherwise two requests are placed: a kind of library
        in a data set's place, and a manual's name for a kind (`Role.example`) that neither the user
        nor a read gives (`named` in `written`). Either becomes the first library of the site's order
        not yet tried for that member. So does a library of the map that no excerpt names while an
        earlier one of its order was not tried and none held the member (`made`). Every other request
        is returned as it came. With the search inside a data set offered, one name keeps the first
        place it was given for the whole turn, whichever tool asks, until a call showed that it is not
        there (`_missed`); a query to the manuals gives no place. `system` is the one the request goes to, at a
        site with several connectors: only its libraries and what was tried there count."""
        content = action.tool in _CONTENT_TOOLS
        key = _NAME_ARGUMENT[action.tool or ""] if content or action.tool == "member_list" else None
        name = (action.args or {}).get(key or "")
        if self.map is None or key is None or not isinstance(name, str):
            return action, ""
        match = _KIND_RE.fullmatch(name)
        if match:
            library, member = match.group(1), match.group(2) or ""
            role = next((one for one in self.map.roles if one.called(library)), None)
            if role is not None and not member and content:
                return action, action.tool or ""
        elif exact_dataset_name(name):
            library, _, rest = name.partition("(")
            member, role = rest.removesuffix(")"), self.map.role_of(library)
            if not (member or action.tool == "member_list"):
                return action, ""
        else:
            return action, ""
        if role is None:
            return action, ""
        self._kinds.append(role.name)
        prefix = member_prefix((action.args or {}).get("prefix")) or ""

        def called(one: str) -> str:
            return f"{one}({member})" if content else f"{one}({prefix}*)"

        def target(one: str) -> str:
            return on_system(system, called(one))

        here = tuple(one for one in self.map.systems if one.name == system) if system else self.map.systems
        meant = here if system else self.systems()
        asked_as = on_system(system, name)

        tried = ({data_set_of(one) for tool, one in asked if tool in DATASET_TOOLS} if self._one_place
                 else {one for _, one in asked})
        gone = self._missed(made) if self._one_place else tried
        kept = asked_as in self._given
        own = self._own(role, member)
        if library in own:
            return action, ""
        left = [one for one in own if target(one) not in (gone if match or kept else tried)]
        if left or (own and match):
            mine = (left or own)[0]
            if self._one_place and not match:
                self._given.add(asked_as)
            return replace(action, args={
                **(action.args or {}), key: called(mine) if content else mine}), ""
        ours = any(library in self.map.libraries(role, one) for one in here)
        if not match and not kept and (
                not (ours or role.example(library)) or named(library, written)
                or (named(library, excerpts) and not role.example(library))
                or any(entry.name.partition("(")[0] == library for entry in self.names)):
            return action, ""
        orders = [self.map.libraries(role, one) for one in meant]
        if ours and orders:
            orders = [one for one in orders if library in one]
            found = {obs.target for obs in made if obs.has_content}
            if not orders or not kept and any(
                    any(target(name) in found for name in one)
                    or all(target(name) in tried for name in one[:one.index(library)]) for one in orders):
                return action, ""
        if len(orders) != 1:
            return action, "kind_no_system"
        order = orders[0]
        if not order:
            return action, "kind_not_there"
        placed = next((one for one in order if target(one) not in gone), order[-1])
        value = called(placed) if content else placed
        if not match and placed != library:
            self._moved[target(placed)] = name
            if self._one_place:
                self._given.add(asked_as)
        return replace(action, args={**(action.args or {}), key: value}), ""

    def _next(self, obs: Observation, tried: Collection[str]) -> str:
        """After a miss in a library of the map: the next one of its kind. One name only: where the
        security product decides, each further miss counts against the person."""
        library, _, rest = split_system(obs.target)[1].partition("(")
        role = self.map.role_of(library) if self.map else None
        if self.map is None or role is None or obs.tool not in _CONTENT_TOOLS:
            return ""
        for system in self._there(obs.target) if self._several else self.systems():
            order = self.map.libraries(role, system)
            left = [f"{one}({rest}" for one in order if self._on(system, f"{one}({rest}") not in tried]
            if left and (library in order or library in self._own(role, rest.rstrip(")"))):
                return MAP_NEXT.format(names=left[0]) + (MAP_LIST_FIRST if self._listing else "")
        return ""

    def first_read(self, made: Sequence[Observation]) -> str | None:
        """Whether the first z/OS data set read the model chose brought content (`hit` or `miss`);
        None without a map or such a read. A closed word: no name."""
        first = next((obs for obs in made if obs.tool in DATASET_TOOLS), None)
        return None if self.map is None or first is None else "hit" if first.has_content else "miss"

    # ---- the turn's requests ----

    def _attempted(self, observations: Sequence[Observation]) -> list[str]:
        return [*self._wanted, *(obs.target for obs in observations if obs.tool in DATASET_TOOLS)]

    def names_section(self, observations: Sequence[Observation]) -> str:
        """The planning prompt's section of the site's names that fit, empty when none does."""
        shown, more = fitting(self.names, self._searched, self._attempted(observations))
        if not shown:
            return ""
        return "\n".join([
            NAMES_HEADING,
            *(f"- {entry.name}{LIBRARY_NOTE if entry.library else ''}" for entry in shown),
            *([NAMES_MORE.format(count=more)] if more else []),
            NAMES_RULE,
        ])

    def corrections_section(self, observations: Sequence[Observation], offered: Collection[str] = ()) -> str:
        """The planning prompt's section of what brought nothing and what to do next: the refused
        requests, then each z/OS data set read that failed, the latest last. No close name is given
        while the bridge holds new names. `offered` are the tools this prompt offers: a read refused
        at its ceiling is possible again when the reads beside it turned out to cost none."""
        tried = {obs.target for obs in observations}
        held = any(obs.code == "names_held" for obs in observations)
        limit = REFUSAL_TEXTS["source_call_limit"]
        lines = list(dict.fromkeys(
            f"- step {step}: {REFUSAL_TEXTS['read_left'] if text == limit and tool in offered else text}"
            for step, tool, text in self._refused))
        for obs in observations:
            text = self._read_text(obs)
            if not text:
                continue
            if obs.code in (NOT_IN_CODE_PAGE, IS_LIBRARY):  # the name was not at fault
                if obs.code == IS_LIBRARY and self._listing:
                    text += REFUSAL_TEXTS["wildcard_list"]
                lines.append(f"- {obs.target}: {text}")
                continue
            following = "" if held else self._next(obs, tried)
            close = [] if held or following else close_names(obs.target, self.names, tried)
            if following:
                text += following
            elif close:
                text += CLOSE.format(names=", ".join(close))
                text += CLOSE_TOGETHER if self._together and len(close) > 1 else ""
            elif self.names and not held:
                text += NONE_CLOSE
            lines.append(f"- {obs.target}: {text}")
        return "\n".join([CORRECTIONS_HEADING, *lines[-CORRECTION_LINES_MAX:]]) if lines else ""

    def _read_text(self, obs: Observation) -> str:
        if obs.tool not in DATASET_TOOLS or obs.has_content or obs.code is None:
            return ""
        library = any(entry.library and entry.name == obs.target for entry in self.names)
        return READ_TEXTS["library"] if obs.code == "denied" and library else READ_TEXTS.get(obs.code, "")

    def note(self, observations: Sequence[Observation]) -> SiteNote | None:
        """What the answer is given: with a site map whatever of it fits the query, so that advice
        and JCL use the site's names; else None unless the site gives names and a data set read the
        turn asked for brought nothing that another read of the turn did not bring."""
        failed = [*self._wanted, *(obs.target for obs in observations
                                   if obs.tool in DATASET_TOOLS and not obs.has_content)]
        missed = any(not _brought(target, observations) for target in failed)
        if self.map is not None and (
                section := self.map_section(observations, planning=False)):
            names = dict.fromkeys(self._on(system, name) for system in self.systems()
                                  for role in self._fitting_kinds(observations)
                                  for name in self.map.libraries(role, system))
            return SiteNote(
                tuple(names)[:NAMES_SHOWN_MAX], max(0, len(names) - NAMES_SHOWN_MAX), failed=missed,
                convention="\n".join([section, *self._resolved_lines(observations)]),
                moved=self._replaced(observations), systems=self._asked_of(observations),
                ages=self._ages(observations))
        if not self.names or not missed:
            return None
        shown, more = fitting(self.names, self._searched, self._attempted(observations))
        return SiteNote(tuple(entry.name for entry in shown), more)
