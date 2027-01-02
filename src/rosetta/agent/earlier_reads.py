# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Earlier reads of a chat for the tool-research planner (ADR-0017 D1, proposed amendment of
2026-12-16): the reads that earlier answers of the chat state in their agent-written ledgers, as
names and outcomes only, behind a site key that is off by default.

The history is client-supplied text. Only what the agent's own writers can produce is read:
the ledger that opens a tool-research answer (`answer_tools.ToolLedger.text`, its lines the
source observations' `ledger_line`) and the Docs path's one z/OS read notice
(`live_state.ZosObservation.notice`). Each line is matched by a closed grammar built from the
writers' own tables (markers, outcome triples, name grammars); anything else is dropped whole,
never repaired. A read is listed only when this request could name it itself: its tool is in
the request's catalogue, a Splunk target re-validates against the templates offered to the
request, and a GitLab target passes the gateway's listed schema exactly as a planner's own
arguments do. Every number is read from ASCII digits only, and the entry point never raises: any
error drops the whole list for the turn, which then goes on as with the key off. A read whose
rendered line the prompt's neutraliser would change is not listed, so what is parsed is what is
shown. Read text, an answer's prose, planning replies and manuals searches are never taken. The
list authorises nothing: a target named in it is validated by the loop exactly as a
target the user names (allowlists, ceilings, argument screens, trap screen). Where the site's security
product decides alone, a listed z/OS target counts as named, as the list's heading says (`zos_targets`).

Because the parse pins the ledger's wording, a changed ledger line breaks this grammar; the
round-trip tests in tests/test_earlier_reads.py drive every writer and fail on such a change."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from rosetta.agent import follow, gitlab_tool, live_state, splunk_tool
from rosetta.agent.answer_tools import (
    EARLIER_READ_AGE,
    EARLIER_READ_LINE,
    EARLIER_READ_NO_AGE,
    EARLIER_READ_WHEN,
    EARLIER_READS_NOW,
    LEDGER_HEADER,
    MAX_MANUALS_SEARCHES,
    MAX_SOURCE_CALLS,
    STOP_SENTENCES,
    _neutralize,
)
from rosetta.agent.elsewhere import NAME_KEPT, NOT_ASKED
from rosetta.agent.source_result import age_text, seconds_since
from rosetta.agent.splunk_tool import SiteOffer, SplunkOffer
from rosetta.config import Settings
from rosetta.logs import error_type
from rosetta.ports import ChatMessage
from rosetta.program_reader.asked import FUNCTION_CHARACTER, SECTION_CHARACTER
from rosetta.program_reader.complete import ARGUMENT as COMPLETE
from rosetta.program_reader.complete import LEDGER
from rosetta.program_reader.java.asked import exact_path
from rosetta.zos_files import directory_wanted
from rosetta.zos_names import ZOS_SYSTEM, exact_dataset_name, split_system

log = logging.getLogger(__name__)

# The most entries a planning prompt lists; TOOL_RESEARCH_EARLIER_READS_MAX can only lower it.
# Two turns of the twelve reads one answer makes unless the site raises the total; a kept summary of
# a chat holds as many. It does not follow a raised total: every planning prompt would pay for it.
MAX_EARLIER_READS: Final = 24
# Work bounds on the client-supplied history. Messages: the answer's own window
# (Settings.chat_history_messages), assistant messages only. Lines: a ledger holds its header, at most
# one line per source call, per member a follow call read and per manuals search, and one stop line; a longer one is not the
# writer's and is dropped. Characters: the longest line the writer emits is under 1,500 (a GitLab
# read with a long project path and a shown file path of 256 characters), so a line over
# MAX_LINE_CHARS is dropped before any pattern reads it, and a message is read only up to
# SCAN_CHARS, which holds the longest ledger plus the history notice before it.
MAX_LEDGER_LINES: Final = MAX_SOURCE_CALLS + follow.CALLS_MAX * follow.READS_MAX + MAX_MANUALS_SEARCHES + 1
MAX_LINE_CHARS: Final = 2048
SCAN_CHARS: Final = 1024 + MAX_LEDGER_LINES * (MAX_LINE_CHARS + 1)

SOURCE_WORDS: Final = {"zos": "z/OS", "splunk": "Splunk", "gitlab": "GitLab"}
# What a message is trimmed of before its first paragraph is read: ASCII white space only.
_ASCII_SPACE: Final = " \t\r\n"
# Numbers are converted only from these ASCII forms (str.isdigit also admits other scripts'
# digits, which int() then refuses or reads): a window in days, a lag in seconds, a job id.
_DAYS: Final = re.compile(r"[1-9][0-9]{0,2}", re.ASCII)
_NUMBER: Final = re.compile(r"[1-9][0-9]{0,3}", re.ASCII)
_JOB: Final = re.compile(r"[1-9][0-9]{0,18}", re.ASCII)

# The acquisition time as every source writes it (UTC to the second).
_TIME: Final = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
_WHEN: Final = rf"(?:, acquired_at (?P<at>{_TIME}))?"
_FAILED: Final = r"outcome: (?P<outcome>[a-z_]+) \((?P<code>[a-z_]+)\): (?P<message>[A-Za-z0-9/,;:' -]+)\."
_ZOS_MARK: Final = re.escape(live_state.ZOS_OBSERVATION_MARKER)

_ZOS_READ: Final = re.compile(
    rf"{_ZOS_MARK} (?P<target>[^ ]+): read from z/OS{_WHEN}, "
    r"outcome: (?P<outcome>complete|truncated)\.(?P<cut> Only part of the text was used\.)?",
    re.ASCII,
)
_ZOS_PROGRAM: Final = re.compile(
    rf"{_ZOS_MARK} (?P<target>[^ ]+): program (?:(?P<map>map)|overview|(?:place|part) (?:{SECTION_CHARACTER}+ )?[0-9A-F]+|(?P<c>as C)(?: of {FUNCTION_CHARACTER}+| at (?:{SECTION_CHARACTER}+ )?[0-9A-F]+)?) read from z/OS{_WHEN}, "
    rf"outcome: (?P<outcome>complete|truncated)\.(?P<cut> Only part of the text was used\.|{re.escape(live_state.NOTHING_TOLD)}|{re.escape(live_state.NO_C)})?(?P<stated>{LEDGER})?",
    re.ASCII,
)
_ZOS_JAVA: Final = re.compile(
    rf"{_ZOS_MARK} (?P<target>[^ ]+): Java (?:overview|line|part)(?P<of>(?: [^ ]+){{0,2}})(?: (?:line|from) [0-9]+)? read from z/OS{_WHEN}, "
    rf"outcome: (?P<outcome>complete|truncated)\.(?P<cut> Only part of the text was used\.)?(?P<stated>{LEDGER})?",
    re.ASCII,
)
_ZOS_LISTING: Final = re.compile(
    rf"{_ZOS_MARK} (?P<target>[^ ]+): member list read from z/OS{_WHEN}, outcome: "
    r"(?:(?P<outcome>truncated) \(members shown: [0-9]+; more exist\)\. Only part of the list was used\."
    r"|(?P<whole>complete) \(members: [0-9]+, with a changed date: [0-9]+\)\.)"
    rf"(?: {re.escape(live_state.LISTING_UNREAD)})?",
    re.ASCII,
)
_ZOS_DATASETS: Final = re.compile(
    rf"{_ZOS_MARK} (?P<target>[^ ]+): (?P<of>data set|directory) list read from z/OS{_WHEN}, outcome: "
    r"(?:(?P<outcome>truncated) \(names shown: [0-9]+; more may exist(?:, not permitted and left out: [0-9]+)?\)\. "
    r"Only part of the list was used\."
    r"|(?P<whole>complete) \(names: [0-9]+(?:, not permitted and left out: [0-9]+)?\)\.)"
    rf"(?: {re.escape(live_state.DATASETS_UNREAD)})?",
    re.ASCII,
)
_ZOS_LINES: Final = re.compile(
    rf"{_ZOS_MARK} (?P<target>[^ ]+): lines (?:"
    rf"searched in z/OS{_WHEN}, outcome: (?:(?P<whole>complete) \(lines looked through: (?:[0-9]+ to [0-9]+|none), lines found: [0-9]+\)\."
    r"|(?P<outcome>truncated) \(lines looked through: (?:[0-9]+ to [0-9]+|none), lines found: [0-9]+, shown: [0-9]+\)\. "
    r"(?:Only part was looked through or shown|Other lines may hold it and not be found)\.)"
    rf"|read from z/OS{_WHEN.replace('?P<at>', '?P<read_at>')}, outcome: (?:(?P<read_whole>complete) \(lines: (?:[0-9]+ to [0-9]+|none)\)\."
    r"|(?P<read_part>truncated) \(lines: (?:[0-9]+ to [0-9]+|none)\)\. Only part of the (?P<of>data set|file) was read\.))",
    re.ASCII,
)
_THERE_ONLY: Final = re.escape(live_state.THERE_ONLY).replace(re.escape("{system}"), ZOS_SYSTEM)
_ZOS_FAILED: Final = re.compile(rf"z/OS read of (?P<of>lines of |program map of |program |Java file |UNIX file |UNIX directory )?(?P<target>[^ ]+) not used{_WHEN}, {_FAILED}(?P<there>{_THERE_ONLY})?", re.ASCII)
_DOCS_MANUALS_ONLY: Final = " This answer uses the manuals only."

_SPLUNK_WINDOW: Final = r"the last day|the last [1-9][0-9]{0,2} days|the window from [^ ]+ to [^ ]+"
_SPLUNK_LAG: Final = re.escape(splunk_tool.SITE_LAG_LINE).replace(re.escape("{lag}"), "(?P<lag>[1-9][0-9]{0,6})")
_SPLUNK_LIMITS: Final = "|".join(re.escape(text) for text in sorted(splunk_tool.limits_texts(), key=len, reverse=True))
_STEP_ENDS: Final = "|".join(re.escape(line) for line in splunk_tool.STEP_ENDS_LINES.values())
_SPLUNK_READ: Final = re.compile(
    rf"{re.escape(splunk_tool.SPLUNK_OBSERVATION_MARKER)} (?P<target>[^:]+): searched Splunk over "
    rf"(?P<window>{_SPLUNK_WINDOW}){_WHEN}, outcome: (?P<outcome>complete|truncated)"
    rf"(?:: not seen in the window\.(?: (?:{_STEP_ENDS}))?"
    r"|(?P<rows> \(rows: [0-9]+(?: of [0-9]+ received)?\)\.)"
    r"(?P<cut> Only part of the result was used\.)?)"
    rf"(?: {_SPLUNK_LAG})?(?P<counted> {re.escape(splunk_tool.SITE_COUNT_LINE)})?(?: (?P<limits>{_SPLUNK_LIMITS}))?",
    re.ASCII,
)
_SPLUNK_FAILED: Final = re.compile(
    rf"Splunk search (?P<target>[^:]+): the search gave no answer{_WHEN}, {_FAILED}",
    re.ASCII,
)

_GITLAB_READ: Final = re.compile(
    rf"{re.escape(gitlab_tool.GITLAB_OBSERVATION_MARKER)} "
    r"(?P<target>project=(?P<project>[^ ]+) (?:file=(?P<file>[^ ]+)|job=(?P<job>[^ ]+)|issue=(?P<issue>[^ ]+)|"
    r"merge_request=(?P<merge>[^ ]+))): "
    rf"read from GitLab{_WHEN}, "
    r"outcome: (?P<outcome>complete|truncated)\.(?P<cut> Only part of the text was used\.)?",
    re.ASCII,
)
_STOPS: Final = frozenset(f"The investigation ended early: {s}." for s in STOP_SENTENCES.values())


@dataclass(frozen=True, slots=True)
class EarlierRead:
    """One read an earlier answer states: its source, tool, target as the ledger names it,
    outcome, and acquisition time when the line carries one. Names and outcomes only."""

    source: str
    tool: str
    target: str
    outcome: str
    acquired_at: str | None = None

    def line(self) -> str:
        """The read as the planning prompt lists it (answer_tools.EARLIER_READ_LINE)."""
        when = "" if self.acquired_at is None else EARLIER_READ_WHEN.format(acquired_at=self.acquired_at)
        return EARLIER_READ_LINE.format(
            source=SOURCE_WORDS[self.source], tool=self.tool, target=self.target,
            outcome=self.outcome, when=when,
        )


def dated_lines(reads: Sequence[EarlierRead], now: str) -> tuple[str, ...]:
    """The planning prompt's lines of the listed reads with the age of each, and the time now; none
    for no read."""
    ages = [seconds_since(read.acquired_at, now) for read in reads]
    lines = [read.line() + (EARLIER_READ_NO_AGE if age is None else EARLIER_READ_AGE.format(age=age_text(age)))
             for read, age in zip(reads, ages, strict=True)]
    return (*lines, EARLIER_READS_NOW.format(now=now)) if lines else ()


def zos_targets(reads: Sequence[EarlierRead]) -> tuple[str, ...]:
    """The data sets, libraries and paths the listed reads name, each with its system where the site has several.
    Of a pattern its first qualifier alone: the rest was the model's own choice when it was asked for
    (`answer_tools.dataset_named`). A Splunk or GitLab target is a request's arguments and names none."""
    return tuple(read.target.partition(".")[0] if read.tool == live_state.ZosDatasetList.tool else read.target
                 for read in reads if read.source == "zos")


def _failed_ok(match: re.Match[str], table: Mapping[str, tuple[str, str]]) -> bool:
    """A failed read's outcome, code and fixed text are one row of its source's table."""
    row = table.get(match.group("code"))
    return row is not None and (match.group("outcome"), match.group("message")) == row


def _zos_tool(target: str) -> str | None:
    """dataset_read for one exact name, member_list for a canonical listing target, dataset_list for
    a pattern, else None."""
    if not (target.isascii() and target.isprintable()):
        return None
    name = split_system(target)[1]
    library, _, members = name.partition("(")
    asked = (live_state.dataset_request({"dataset": name})
             or live_state.library_request({"library": library, "prefix": members.removesuffix(")")})
             or live_state.pattern_request({"pattern": name}))
    return asked.tool if asked is not None and asked.key == name else None


def _zos_named(name: str) -> tuple[str | None, str]:
    """The tool and target of a ledger line's name, no tool for one that no writer writes so."""
    target = live_state.ledger_target(name)
    tool = _zos_tool(target)
    return (tool if tool is not None and live_state.ledger_name(tool, target) == name else None), target


def _path_ok(tool: str, target: str) -> bool:
    """A z/OS UNIX path as the request of this tool writes it."""
    path = split_system(target)[1]
    return directory_wanted({"path": path}) == path if tool == live_state.ZosDirectory.tool else exact_path(path)


def _file_read(tool: str, match: re.Match[str], outcome: str, at: str | None) -> EarlierRead | None:
    target = match.group("target")
    return _shown(EarlierRead("zos", tool, target, outcome, at)) if _path_ok(tool, target) else None


def _cut_matches(match: re.Match[str]) -> bool:
    """The cut sentence stands exactly when the outcome is truncated, as the writers put it."""
    return (match.group("cut") is not None) == (match.group("outcome") == "truncated")


def _splunk_ok(
    target: str, window: str | None, lag: str | None, counted: bool, limits: str | None,
    offers: Sequence[SplunkOffer],
) -> bool:
    """A target one of the request's offered templates accepts unchanged, with the window and
    lag, counting and limits lines its writer states for it (`window` None: a search that gave no
    answer states none). An SMF target is checked again as the search it names (splunk_tool.template_request); a
    site template's shown target names an offered site template and a window it admits."""
    if not (target.isascii() and target.isprintable()):
        return False
    parts = target.split(" ")
    offer = next((o for o in offers if o.name == parts[0]), None)
    if isinstance(offer, SiteOffer):
        if limits is not None or len(parts) != 3 or not parts[1].startswith("earliest=") or not parts[2].startswith("latest="):
            return False
        earliest, latest = parts[1][9:], parts[2][7:]
        if not splunk_tool.window_fits(earliest, latest, offer.max_window_s):
            return False
        stated_lag = str(offer.lag_s) if offer.lags_into(latest) else None
        return window is None or (window == f"the window from {earliest} to {latest}" and lag == stated_lag
                                  and counted == offer.counts_indexed)
    if offer is None or lag is not None or counted:
        return False
    given: dict[str, Any] = dict(part.partition("=")[::2] for part in parts[1:])
    if _DAYS.fullmatch(given.get("days", "")) is None:
        return False
    given["days"] = int(given["days"])
    for name in getattr(offer, "numbers", ()):
        if name in given:
            if _NUMBER.fullmatch(given[name]) is None:
                return False
            given[name] = int(given[name])
    asked = splunk_tool.template_request({"template": offer.name, "parameters": given}, offers)
    if asked is None or asked.key != target:
        return False
    return window is None or (window == splunk_tool.window_text(given["days"])
                              and limits == splunk_tool.limits_text(offer.name))


def _gitlab_ok(match: re.Match[str], schemas: Mapping[str, Mapping[str, object]] | None) -> bool:
    """A project and a file path, job id, issue or merge request number that pass the gateway's listed schema and the agent's
    grammar exactly as a planner's own arguments do (gitlab_tool.gitlab_request); a shown path
    cut after SHOWN_VALUE_MAX characters is checked as its kept part, so a schema pattern the kept
    part does not meet drops the line."""
    if schemas is None:
        return False
    project, path, job = match.group("project"), match.group("file"), match.group("job")
    args: dict[str, object]
    if path is not None:
        tool = gitlab_tool.READ_FILE
        cut = path.endswith(gitlab_tool.SHOWN_CUT)
        kept = path[: -len(gitlab_tool.SHOWN_CUT)] if cut else path
        if len(kept) > gitlab_tool.SHOWN_VALUE_MAX or (cut and len(kept) != gitlab_tool.SHOWN_VALUE_MAX):
            return False
        # A cut path is checked as its kept part; one cut just after a "/" as the part before it.
        args = {"project": project, "file_path": kept.removesuffix("/") if cut else kept}
    else:
        tool, name = (gitlab_tool.READ_JOB_LOG, "job_id") if job is not None else (
            gitlab_tool.GET_ISSUE if match.group("issue") is not None else gitlab_tool.GET_MERGE, "iid")
        number = job or match.group("issue") or match.group("merge")
        if _JOB.fullmatch(number) is None:
            return False
        cut = False
        args = {"project": project, name: int(number)}
    asked = gitlab_tool.gitlab_request(tool, args, (), schemas)
    return asked is not None and (cut or asked.key == match.group("target"))


def _shown(read: EarlierRead) -> EarlierRead | None:
    """The read when the prompt shows its line unchanged; None when the planning prompt's
    neutraliser would rewrite it, so a listed read is always exactly the parsed one."""
    line = read.line()
    return read if _neutralize(line) == line else None


def parse_line(
    line: str, splunk_offers: Sequence[SplunkOffer] = (),
    gitlab_schemas: Mapping[str, Mapping[str, object]] | None = None,
) -> EarlierRead | None:
    """The read one ledger line states, None for a line that names none (a manuals search, a
    GitLab read without text) or that no writer emits for this request's offers and schemas.
    Nothing is trimmed or repaired."""
    if len(line) > MAX_LINE_CHARS:
        return None
    for pattern, kind in ((_ZOS_READ, live_state.ZosObservation), (_ZOS_LISTING, live_state.ZosListing),
                          (_ZOS_DATASETS, live_state.ZosDatasetList)):
        match = pattern.fullmatch(line)
        if match is not None:
            outcome = match.group("outcome") or match.group("whole")
            if match.groupdict().get("of") == "directory":
                return _file_read(live_state.ZosDirectory.tool, match, outcome, match.group("at"))
            tool, target = _zos_named(match.group("target"))
            if tool is None or tool != kind.tool:
                return None
            if pattern is _ZOS_READ and not _cut_matches(match):
                return None
            return _shown(EarlierRead("zos", tool, target, outcome, match.group("at")))
    match = _ZOS_LINES.fullmatch(line)
    if match is not None:
        outcome = next(filter(None, match.group("whole", "outcome", "read_whole", "read_part")))
        of_a_file = split_system(match.group("target"))[1].startswith("/")
        if match.group("of") not in (None, "file" if of_a_file else "data set"):
            return None
        if of_a_file:
            return _file_read(live_state.ZosFile.tool, match, outcome, match.group("read_at")) if match.group("read_whole", "read_part") != (None, None) else None
        if not exact_dataset_name(split_system(match.group("target"))[1]):
            return None
        return _shown(EarlierRead("zos", live_state.ZosLines.tool, match.group("target"), outcome,
                                  match.group("at") or match.group("read_at")))
    for pattern, tool, named in ((_ZOS_PROGRAM, live_state.ZosProgram.tool, exact_dataset_name),
                                 (_ZOS_JAVA, live_state.ZosJava.tool, exact_path)):
        match = pattern.fullmatch(line)
        if match is not None:
            target = match.group("target")
            if not named(split_system(target)[1]) or not _cut_matches(match):
                return None
            if match.groupdict().get("map"):
                tool = live_state.ZosProgramMap.tool
            return _shown(EarlierRead("zos", tool, target, match.group("outcome"), match.group("at")))
    match = _ZOS_FAILED.fullmatch(line)
    if match is not None:
        tool, target = _zos_named(match.group("target"))
        if match.group("of") == "Java file ":
            tool = live_state.ZosJava.tool if exact_path(split_system(target)[1]) else None
        elif file_tool := {"UNIX file ": live_state.ZosFile.tool, "UNIX directory ": live_state.ZosDirectory.tool}.get(match.group("of") or ""):
            tool = file_tool if _path_ok(file_tool, target) else None
        elif match.group("of"):
            other = {"program ": live_state.ZosProgram.tool, "program map of ": live_state.ZosProgramMap.tool}.get(
                match.group("of"), live_state.ZosLines.tool)
            tool = other if tool == live_state.ZosObservation.tool else None
        system = split_system(target)[0] if match.group("outcome") == "not_found" else ""
        if tool is None or not _failed_ok(match, live_state._OUTCOMES) or (match.group("there") or "") != (
                live_state.THERE_ONLY.format(system=system) if system else ""):
            return None
        return _shown(EarlierRead("zos", tool, target, match.group("outcome"), match.group("at")))
    match = _SPLUNK_READ.fullmatch(line)
    if match is not None:
        if not _splunk_ok(match.group("target"), match.group("window"), match.group("lag"),
                          match.group("counted") is not None, match.group("limits"), splunk_offers):
            return None
        if match.group("rows") is not None and not _cut_matches(match):
            return None
        return _shown(EarlierRead("splunk", splunk_tool.TOOL, match.group("target"), match.group("outcome"),
                                  match.group("at")))
    match = _SPLUNK_FAILED.fullmatch(line)
    if match is not None:
        target = match.group("target")
        if not _splunk_ok(target, None, None, False, None, splunk_offers) or not _failed_ok(match, splunk_tool._OUTCOMES):
            return None
        return _shown(EarlierRead("splunk", splunk_tool.TOOL, target, match.group("outcome"), match.group("at")))
    match = _GITLAB_READ.fullmatch(line)
    if match is not None:
        if not _gitlab_ok(match, gitlab_schemas) or not _cut_matches(match):
            return None
        tool = {"file": gitlab_tool.READ_FILE, "job": gitlab_tool.READ_JOB_LOG, "issue": gitlab_tool.GET_ISSUE,
                "merge": gitlab_tool.GET_MERGE}[next(kind for kind in ("file", "job", "issue", "merge") if match.group(kind) is not None)]
        return _shown(EarlierRead("gitlab", tool, match.group("target"), match.group("outcome"), match.group("at")))
    return None


def _ledger_reads(paragraph: str, offers: Sequence[SplunkOffer],
                  schemas: Mapping[str, Mapping[str, object]] | None) -> list[EarlierRead]:
    """The reads of an answer's opening paragraph when it is the agent's ledger: the header,
    then lines numbered from 1 in order, the last of which may be the stop sentence."""
    lines = paragraph.split("\n")
    if lines[0] != LEDGER_HEADER or not 1 < len(lines) <= MAX_LEDGER_LINES + 1:
        return []
    reads: list[EarlierRead] = []
    for index, line in enumerate(lines[1:], start=1):
        if index == len(lines) - 1 and line in _STOPS:
            continue
        prefix = f"{index}. "
        if not line.startswith(prefix):
            continue
        read = parse_line(line[len(prefix):], offers, schemas)
        if read is not None and not any(f" ({code}): " in line for code in (NOT_ASKED, NAME_KEPT)):  # nothing was sent, and nothing is known of it
            reads.append(read)
    return reads


def _notice_read(paragraph: str) -> EarlierRead | None:
    """The Docs path's one z/OS read notice: a read's line, a read without text ending with the
    manuals-only sentence."""
    if "\n" in paragraph:
        return None
    if paragraph.endswith(_DOCS_MANUALS_ONLY):
        read = parse_line(paragraph[: -len(_DOCS_MANUALS_ONLY)])
        return read if read is not None and read.outcome not in ("complete", "truncated") else None
    read = parse_line(paragraph)
    return read if read is not None and read.outcome in ("complete", "truncated") else None


def answer_reads(
    content: str, splunk_offers: Sequence[SplunkOffer] = (),
    gitlab_schemas: Mapping[str, Mapping[str, object]] | None = None,
) -> list[EarlierRead]:
    """The reads one earlier answer states where the agent writes them: its first paragraph, or
    its second after exactly the z/OS history notice. Raw message text, not the answer prompt's
    copy, which is cut at `chat_max_prior_turn_chars`: a read can be listed whose line the
    answer model does not see."""
    head = content[:SCAN_CHARS].strip(_ASCII_SPACE)
    first, _, rest = head.partition("\n\n")
    if first == live_state.ZOS_HISTORY_NOTICE:
        first = rest.partition("\n\n")[0]
    if first.startswith(LEDGER_HEADER):
        return _ledger_reads(first, splunk_offers, gitlab_schemas)
    read = _notice_read(first)
    if read is None or read.source != "zos" or read.tool != live_state.ZosObservation.tool:
        return []
    return [read]


def earlier_reads(
    history: Sequence[ChatMessage], settings: Settings, catalogue: Collection[str],
    splunk_offers: Sequence[SplunkOffer] = (),
    gitlab_schemas: Mapping[str, Mapping[str, object]] | None = None, systems: Collection[str] = ("",),
) -> tuple[EarlierRead, ...]:
    """The earlier reads a planning prompt lists, oldest first: from the assistant messages in
    the answer's history window, each read whose tool is in this request's `catalogue` (and
    whose Splunk template is among `splunk_offers`, whose GitLab target passes
    `gitlab_schemas`), each target once at its latest statement, the newest at most
    `tool_research_earlier_reads_max` (never more than MAX_EARLIER_READS). Empty with the key
    off. `systems` are the turn's z/OS systems at a site with several: a read of another one, or of a time when
    the site had one, is not listed. Never raises: any error empties the list and logs one line naming the error's type."""
    if not settings.tool_research_earlier_reads_enabled:
        return ()
    try:
        found: list[EarlierRead] = []
        for message in history[-settings.chat_history_messages():]:
            if message.role == "assistant" and isinstance(message.content, str):
                found.extend(answer_reads(message.content, splunk_offers, gitlab_schemas))
        latest: dict[tuple[str, str], EarlierRead] = {}
        for read in found:
            if read.tool in catalogue and (read.source != "zos" or split_system(read.target)[0] in systems):
                latest.pop((read.tool, read.target), None)
                latest[(read.tool, read.target)] = read
        kept = list(latest.values())
        most = min(MAX_EARLIER_READS, settings.tool_research_earlier_reads_max)
        return tuple(kept[-most:])
    except Exception as exc:  # noqa: BLE001 - client-supplied history must never cost the turn its answer
        log.warning("earlier reads not listed (%s)", error_type(exc))
        return ()


# The planning prompt's section on a complete text that goes on (PROPOSED 2026-12-30): each line is the request itself.
GOES_ON: Final = (
    "The complete text of a program below an earlier answer goes on. When the user asks to continue, for the next part or for the rest, make exactly this "
    "request, once:")


def goes_on(history: Sequence[ChatMessage], settings: Settings, catalogue: Collection[str]) -> tuple[str, tuple[str, ...]]:
    """How the complete texts that are not at their end go on, as a section of the planning prompt, and the programs that it names; "" where none is open. They are those
    of the newest answer that has one which no later answer went on with or ended: a complete text of another program in between ends none. It stands without the key of
    the earlier reads, since the user asks for it by a word that names nothing. The history is the client's: a line counts only in its writer's own form, and the
    request made from it is checked like any other."""
    later: set[tuple[str, str]] = set()  # the texts that an answer behind this one has
    for message in reversed(history[-settings.chat_history_messages():]):
        lines = message.content[:SCAN_CHARS].strip(_ASCII_SPACE).split("\n\n", 2) if message.role == "assistant" and isinstance(message.content, str) else []
        opening = next((part for part in lines[:2] if part.startswith(LEDGER_HEADER)), "")
        stated = [match.groupdict() for line in opening.split("\n")[1:MAX_LEDGER_LINES + 1] if len(line) <= MAX_LINE_CHARS
                  for match in [_ZOS_PROGRAM.fullmatch(line.partition(". ")[2]) or _ZOS_JAVA.fullmatch(line.partition(". ")[2])] if match is not None and match["stated"]]
        found: dict[str, str] = {}
        texts: set[tuple[str, str]] = set()
        for match in stated:
            system, name = split_system(match["target"])
            of = (match.get("of") or "").split()[:1]  # the class; a program has its C beside its other text
            texts.add(text := (match["target"], match.get("c") or "".join(of)))
            place = {COMPLETE: match["next"] or match["again"]}
            library, _, member = name.partition("(")
            read = None if place[COMPLETE] is None or text in later else (
                live_state.program_request({"library": library, "member": member.removesuffix(")"), **place}, c=True) if "of" not in match else
                live_state.java_request({"path": name, **({"class": of[0]} if of and not name.endswith(".class") else {}), **place}))
            if read is not None and read.tool in catalogue:
                found[json.dumps({"tool": read.tool, "args": {**read.sent, **({"system": system} if system else {})}})] = match["target"]
        if found:
            return "\n".join([GOES_ON, *map(_neutralize, found)]), tuple(found.values())
        later |= texts
    return "", ()
