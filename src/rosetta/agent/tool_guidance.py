# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What the tool-research planner is told of the site's own z/OS names and of a request that
brought nothing (ADR-0017, proposed amendment of 2026-12-23). Only with
TOOL_RESEARCH_GUIDANCE_ENABLED.

The names are the operator's configuration, given by a supplier (`listed_names`: the two z/OS
lists the bridge reads by). A name shown widens no permission: the bridge and the security
product decide each read as before. Every other text here is fixed; what the model wrote reaches
a prompt only as a target the tool's grammar passed. No name is logged.
PROPOSED BYTES, PENDING THE MAINTAINER: every text below."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from rosetta.agent.live_state import exact_dataset_name
from rosetta.config import Settings
from rosetta.zos_names import MVS_MEMBER, MVS_QUALIFIER

if TYPE_CHECKING:
    from rosetta.agent.answer_tools import Observation
    from rosetta.agent.splunk_tool import SplunkOffer

DATASET_TOOLS: Final = ("dataset_read", "member_list")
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
    "dataset_read": _BEFORE_LOGON, "member_list": _BEFORE_LOGON,
    "job_status": frozenset({"invalid_request"}),
    "jes_spool_read": frozenset({"invalid_request", "names_held"}),
    **dict.fromkeys(("splunk_search", "read_file", "read_job_log"), frozenset({"invalid_arguments"})),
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

CORRECTIONS_HEADING: Final = "Requests that brought nothing, and what to do next:"
CLOSE: Final = " Close names the site gives: {names}."
CLOSE_TOGETHER: Final = " They can be read in one step."
NONE_CLOSE: Final = " The site gives no close name that is left to try."
READ_TEXTS: Final[Mapping[str, str]] = MappingProxyType({
    "denied": "not on the site's list of readable names; asking again does not change that.",
    "library": "this is a library: name one member of it, as LIBRARY(MEMBER).",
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
    "job_status": (
        'job_status takes either "job_id" (JOB and 5 to 7 digits), or "job_name" and "owner", '
        "each exact and in upper case."
    ),
    "jes_spool_read": (
        'jes_spool_read takes "job_id" (JOB and 5 to 7 digits) and "ddname", which is JESMSGLG '
        "or JESYSMSG."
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
    "read_file": (
        'read_file takes "project" and "file_path", and optionally "ref", each exact: no '
        "wildcard, no leading slash, no blank."
    ),
    "read_job_log": (
        'read_job_log takes "project" and "job_id", the job\'s number without quotes.'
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

_QUALIFIER_RE = re.compile(MVS_QUALIFIER)
_MEMBER_RE = re.compile(MVS_MEMBER)
_WORD_RE = re.compile(r"[A-Z0-9#$@-]+")
_GENERATION_RE = re.compile(r"\([+-]?[0-9]+\)")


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
    """What the answer of a turn whose z/OS read failed is given: the names that fit, and how many
    more do. One prompt statement, and one paragraph the agent writes after the ledger."""

    names: tuple[str, ...]
    more: int = 0

    def _names(self, aside: str = "") -> str:
        if not self.names:
            return ANSWER_NO_NAMES
        more = ANSWER_MORE.format(count=self.more) if self.more else ""
        return ANSWER_NAMES.format(aside=aside, names=", ".join(self.names)) + more

    def statement(self) -> str:
        return self._names(ANSWER_ASIDE) + ANSWER_RULE

    def paragraph(self) -> str:
        return self._names()


def listed_names(settings: Settings) -> tuple[SiteName, ...]:
    """The supplier of names every site with a list has: the bridge's library list, then its exact
    list, each in the site's order. Empty where the site's security product decides."""
    given = ((settings.tool_research_listed_libraries, True), (settings.tool_research_listed_datasets, False))
    return tuple(SiteName(name, library) for raw, library in given
                 for name in dict.fromkeys(raw.split(",")) if name)


def _asked_for(target: str) -> tuple[str, str]:
    """(the last qualifier, the member) of a target as the model wrote it, each empty when it is no
    whole one: what a wildcard or a misspelt name still says of what was meant."""
    dataset, _, rest = target.upper().strip("' ").partition("(")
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
    listing: bool = False, splunk_offers: Sequence[SplunkOffer] = (),
) -> str:
    """The fixed text of a request the agent refused before any call: what was wrong and what the
    tool takes. It repeats nothing the model wrote."""
    if reason != "invalid_arguments" or tool is None:
        return REFUSAL_TEXTS[reason]
    if unnamed:
        return REFUSAL_TEXTS["unnamed_dataset" if tool in DATASET_TOOLS else "unnamed_job"]
    args = args or {}
    if tool == "splunk_search" and set(args) == {"template", "parameters"} and not any(
            offer.name == args["template"] for offer in splunk_offers):
        return REFUSAL_TEXTS["splunk_template"]
    if tool in DATASET_TOOLS:
        name = args.get("dataset" if tool == "dataset_read" else "library")
        if not isinstance(name, str) or (tool == "dataset_read" and set(args) != {"dataset"}):
            return REFUSAL_TEXTS[tool]
        if "*" in name or "%" in name:
            return REFUSAL_TEXTS["wildcard"] + (
                REFUSAL_TEXTS["wildcard_list"] if listing and tool == "dataset_read" else "")
        if _GENERATION_RE.search(name):
            return REFUSAL_TEXTS["generation"]
        if exact_dataset_name(name):
            return REFUSAL_TEXTS[tool]  # a member or another argument beside a library
        return REFUSAL_TEXTS["spelling" if exact_dataset_name(name.strip("' ").upper()) else "grammar"]
    return REFUSAL_TEXTS[tool]


def _brought(target: str, observations: Sequence[Observation]) -> bool:
    """Whether a read of the turn brought what `target` was after: the same member, or for a
    name without one a data set of the same last qualifier."""
    last, member = _asked_for(target)
    return any(
        obs.tool in DATASET_TOOLS and obs.has_content
        and (_asked_for(obs.target)[1] == member if member else _asked_for(obs.target)[0] == last)
        for obs in observations
    )


class Guidance:
    """One turn's guidance: the site's names, the requests refused so far and the corrections
    used. `searched` are the turn's query texts. The names are there only while a data set tool
    is in the turn's catalogue, which holds none for a caller who may not use z/OS."""

    def __init__(
        self, settings: Settings, catalogue: Sequence[str], searched: Sequence[str],
        splunk_offers: Sequence[SplunkOffer] = (), reads_per_step: int = 1,
    ) -> None:
        zos = any(tool in DATASET_TOOLS for tool in catalogue)
        self.names = listed_names(settings) if zos else ()
        self._listing = "member_list" in catalogue
        self._searched, self._offers = tuple(searched), splunk_offers
        self._together = reads_per_step > 1
        self._corrections = 0
        self._refused: list[tuple[int, str | None, str]] = []  # (step, tool, text)
        self._wanted: list[str] = []  # the data set names of refused requests, as written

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

    def given(self) -> str:
        """The site's own names, each of which counts as named (`dataset_named`). The names in a
        text of this module never do."""
        return "\n".join(entry.name for entry in self.names)

    def refused(self, step: int, tool: str | None, args: Mapping[str, Any] | None, reason: str,
                *, unnamed: bool = False) -> None:
        """Note one request the agent refused before any call."""
        text = refusal_text(tool, args, reason, unnamed=unnamed, listing=self._listing,
                            splunk_offers=self._offers)
        self._refused.append((step, tool, text))
        if tool in DATASET_TOOLS and reason == "invalid_arguments":
            name = (args or {}).get("dataset" if tool == "dataset_read" else "library")
            if isinstance(name, str):
                self._wanted.append(name)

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
            close = [] if held else close_names(obs.target, self.names, tried)
            if close:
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
        """What the answer is given: None unless the site gives names and a data set read the turn
        asked for brought nothing that another read of the turn did not bring."""
        failed = [*self._wanted, *(obs.target for obs in observations
                                   if obs.tool in DATASET_TOOLS and not obs.has_content)]
        if not self.names or all(_brought(target, observations) for target in failed):
            return None
        shown, more = fitting(self.names, self._searched, self._attempted(observations))
        return SiteNote(tuple(entry.name for entry in shown), more)
