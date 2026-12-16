# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Earlier reads of a chat for the tool-research planner (ADR-0017 D3 as amended 2026-12-16,
proposed): the reads that earlier answers of the chat state in their agent-written ledgers, as
names and outcomes only, behind a site key that is off by default.

The history is client-supplied text. Only what the agent's own writers can produce is read:
the ledger that opens a tool-research answer (`answer_tools.ToolLedger.text`, its lines the
source observations' `ledger_line`) and the Docs path's one z/OS read notice
(`live_state.ZosObservation.notice`). Each line is matched by a closed grammar built from the
writers' own tables (markers, outcome triples, name grammars); anything else is dropped whole,
never repaired. Read text, an answer's prose, planning replies and manuals searches are never
taken. The list authorises nothing: a target named in it is validated by the loop exactly as a
target the model writes from nowhere (allowlists, ceilings, argument screens, trap screen).

Because the parse pins the ledger's wording, a changed ledger line breaks this grammar; the
round-trip tests in tests/test_earlier_reads.py drive every writer and fail on such a change."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from rosetta.agent import gitlab_tool, live_state, splunk_tool
from rosetta.agent.answer_tools import (
    EARLIER_READ_LINE,
    EARLIER_READ_WHEN,
    LEDGER_HEADER,
    MAX_MANUALS_SEARCHES,
    MAX_SOURCE_CALLS,
    STOP_SENTENCES,
)
from rosetta.agent.prompt_frames import neutralize_frames
from rosetta.config import Settings
from rosetta.ports import ChatMessage

# The most entries a planning prompt lists; TOOL_RESEARCH_EARLIER_READS_MAX can only lower it.
# Two turns of the per-turn source-call ceiling (answer_tools.MAX_SOURCE_CALLS).
MAX_EARLIER_READS: Final = 2 * MAX_SOURCE_CALLS
# Work bounds on the client-supplied history. Messages: the answer's own window
# (Settings.chat_max_turns), assistant messages only. Lines: a ledger holds its header, at most
# one line per source call and per manuals search, and one stop line; a longer one is not the
# writer's and is dropped. Characters: the longest line the writer emits is under 1,500 (a GitLab
# read with a long project path and a shown file path of 256 characters), so a line over
# MAX_LINE_CHARS is dropped before any pattern reads it, and a message is read only up to
# SCAN_CHARS, which holds the longest ledger plus the history notice before it.
MAX_LEDGER_LINES: Final = MAX_SOURCE_CALLS + MAX_MANUALS_SEARCHES + 1
MAX_LINE_CHARS: Final = 2048
SCAN_CHARS: Final = 1024 + MAX_LEDGER_LINES * (MAX_LINE_CHARS + 1)

_SOURCE_WORDS: Final = {"zos": "z/OS", "splunk": "Splunk", "gitlab": "GitLab"}

# The acquisition time as every source writes it (UTC to the second).
_TIME: Final = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
_WHEN: Final = rf"(?:, acquired_at (?P<at>{_TIME}))?"
_FAILED: Final = r"outcome: (?P<outcome>[a-z_]+) \((?P<code>[a-z_]+)\): (?P<message>[A-Za-z/,' -]+)\."
_ZOS_MARK: Final = re.escape(live_state.ZOS_OBSERVATION_MARKER)

_ZOS_READ: Final = re.compile(
    rf"{_ZOS_MARK} (?P<target>[^ ]+): read from z/OS{_WHEN}, "
    r"outcome: (?P<outcome>complete|truncated)\.(?P<cut> Only part of the text was used\.)?"
)
_ZOS_LISTING: Final = re.compile(
    rf"{_ZOS_MARK} (?P<target>[^ ]+): member list read from z/OS{_WHEN}, outcome: "
    r"(?:(?P<outcome>truncated) \(members shown: [0-9]+; more exist\)\. Only part of the list was used\."
    r"|(?P<whole>complete) \(members: [0-9]+, with a changed date: [0-9]+\)\.)"
)
_ZOS_FAILED: Final = re.compile(rf"z/OS read of (?P<target>[^ ]+) not used{_WHEN}, {_FAILED}")
_DOCS_MANUALS_ONLY: Final = " This answer uses the manuals only."

_SPLUNK_WINDOW: Final = r"the last day|the last [1-9][0-9]{0,2} days|the window from [^ ]+ to [^ ]+"
_SPLUNK_LAG: Final = re.escape(splunk_tool.SITE_LAG_LINE).replace(re.escape("{lag}"), "(?P<lag>[1-9][0-9]{0,6})")
_SPLUNK_READ: Final = re.compile(
    rf"{re.escape(splunk_tool.SPLUNK_OBSERVATION_MARKER)} (?P<target>[^:]+): searched Splunk over "
    rf"(?P<window>{_SPLUNK_WINDOW}){_WHEN}, outcome: (?P<outcome>complete|truncated)"
    r"(?:: not seen in the window\.|(?P<rows> \(rows: [0-9]+(?: of [0-9]+ received)?\)\.)"
    r"(?P<cut> Only part of the result was used\.)?)"
    rf"(?: {_SPLUNK_LAG})?"
)
_SPLUNK_FAILED: Final = re.compile(
    rf"Splunk search (?P<target>[^:]+): the search gave no answer{_WHEN}, {_FAILED}"
)
# An SMF template's canonical target (splunk_tool.validated_target): its name, then its
# parameters, then the window in days; a site template's shown target (splunk_tool.shown_target):
# its name and window only.
_SMF_NAME: Final = re.compile(r"[a-z][a-z0-9-]{0,63}")
_SMF_PARAM: Final = re.compile(r"(?P<key>[a-z][a-z0-9_]{0,31})=(?P<value>[^ =]+)")
_SPLUNK_TIME: Final = re.compile(splunk_tool._TIME_PATTERN)

_GITLAB_READ: Final = re.compile(
    rf"{re.escape(gitlab_tool.GITLAB_OBSERVATION_MARKER)} "
    r"(?P<target>project=(?P<project>[^ ]+) (?:file=(?P<file>[^ ]+)|job=(?P<job>0|-?[1-9][0-9]{0,18}))): "
    rf"read from GitLab{_WHEN}, "
    r"outcome: (?P<outcome>complete|truncated)\.(?P<cut> Only part of the text was used\.)?"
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
            source=_SOURCE_WORDS[self.source], tool=self.tool, target=self.target,
            outcome=self.outcome, when=when,
        )


def _failed_ok(match: re.Match[str], table: Mapping[str, tuple[str, str]]) -> bool:
    """A failed read's outcome, code and fixed text are one row of its source's table."""
    row = table.get(match.group("code"))
    return row is not None and (match.group("outcome"), match.group("message")) == row


def _zos_tool(target: str) -> str | None:
    """dataset_read for one exact name, member_list for a canonical listing target, else None."""
    if live_state.exact_dataset_name(target):
        return live_state.ZosObservation.tool
    library, paren, rest = target.partition("(")
    if paren and rest.endswith("*)"):
        prefix = rest[:-2] or None
        if live_state.listing_target(library, prefix) == target:
            return live_state.ZosListing.tool
    return None


def _cut_matches(match: re.Match[str]) -> bool:
    """The cut sentence stands exactly when the outcome is truncated, as the writers put it."""
    return (match.group("cut") is not None) == (match.group("outcome") == "truncated")


def _splunk_target(target: str, window: str, lag: str | None) -> bool:
    """A canonical SMF target with its window in days, or a site template's name and window."""
    parts = target.split(" ")
    if len(parts) == 3 and parts[1].startswith("earliest=") and parts[2].startswith("latest="):
        name, earliest, latest = parts[0], parts[1][9:], parts[2][7:]
        return (splunk_tool._SITE_NAME_RE.fullmatch(name) is not None
                and _SPLUNK_TIME.fullmatch(earliest) is not None
                and _SPLUNK_TIME.fullmatch(latest) is not None
                and window == f"the window from {earliest} to {latest}")
    if lag is not None or len(parts) < 2 or _SMF_NAME.fullmatch(parts[0]) is None:
        return False
    days_key, _, days = parts[-1].partition("=")
    if days_key != "days" or not days.isdigit() or days != str(int(days)):
        return False
    if not 1 <= int(days) <= splunk_tool.WINDOW_CEILING_DAYS or window != splunk_tool.window_text(int(days)):
        return False
    for part in parts[1:-1]:
        param = _SMF_PARAM.fullmatch(part)
        if param is None or not any(
                splunk_tool.valid_value(kind, param.group("value")) for kind in splunk_tool.KIND_TEXT):
            return False
    return True


def _path_char(ch: str) -> bool:
    return ch == "/" or ch in gitlab_tool._PATH_MARKS or unicodedata.category(ch)[0] in "LNM"


def _gitlab_target(match: re.Match[str]) -> bool:
    """A project as the agent sends one, and a file path as the ledger shows it (cut after
    SHOWN_VALUE_MAX characters with SHOWN_CUT) or a job number; unchanged by the frame rule."""
    project, path = match.group("project"), match.group("file")
    if not (project.isascii() and project.isprintable()):
        return False
    if path is not None:
        cut = path.endswith(gitlab_tool.SHOWN_CUT)
        kept = path[: -len(gitlab_tool.SHOWN_CUT)] if cut else path
        if cut and not (len(kept) == gitlab_tool.SHOWN_VALUE_MAX and all(map(_path_char, kept))):
            return False
        if not cut and not (len(kept) <= gitlab_tool.SHOWN_VALUE_MAX and gitlab_tool.path_allowed(kept)):
            return False
    target = match.group("target")
    return neutralize_frames(target) == target


def parse_line(line: str) -> EarlierRead | None:
    """The read one ledger line states, None for a line that names none (a manuals search, a
    GitLab read without text) or that no writer emits. Nothing is trimmed or repaired."""
    if len(line) > MAX_LINE_CHARS:
        return None
    for pattern, listing in ((_ZOS_READ, False), (_ZOS_LISTING, True)):
        match = pattern.fullmatch(line)
        if match is not None:
            target = match.group("target")
            tool = _zos_tool(target)
            outcome = match.group("outcome") or match.group("whole")
            if tool != (live_state.ZosListing.tool if listing else live_state.ZosObservation.tool):
                return None
            if not listing and not _cut_matches(match):
                return None
            return EarlierRead("zos", tool, target, outcome, match.group("at"))
    match = _ZOS_FAILED.fullmatch(line)
    if match is not None:
        tool = _zos_tool(match.group("target"))
        if tool is None or not _failed_ok(match, live_state._OUTCOMES):
            return None
        return EarlierRead("zos", tool, match.group("target"), match.group("outcome"), match.group("at"))
    match = _SPLUNK_READ.fullmatch(line)
    if match is not None:
        if not _splunk_target(match.group("target"), match.group("window"), match.group("lag")):
            return None
        if match.group("rows") is not None and not _cut_matches(match):
            return None
        return EarlierRead("splunk", splunk_tool.TOOL, match.group("target"), match.group("outcome"),
                           match.group("at"))
    match = _SPLUNK_FAILED.fullmatch(line)
    if match is not None:
        target = match.group("target")
        parts = target.split(" ")
        window = (f"the window from {parts[1][9:]} to {parts[2][7:]}" if len(parts) == 3
                  and parts[1].startswith("earliest=") and parts[2].startswith("latest=")
                  else splunk_tool.window_text(splunk_tool.target_days(target)))
        if not _splunk_target(target, window, None) or not _failed_ok(match, splunk_tool._OUTCOMES):
            return None
        return EarlierRead("splunk", splunk_tool.TOOL, target, match.group("outcome"), match.group("at"))
    match = _GITLAB_READ.fullmatch(line)
    if match is not None:
        if not _gitlab_target(match) or not _cut_matches(match):
            return None
        tool = gitlab_tool.READ_FILE if match.group("file") is not None else gitlab_tool.READ_JOB_LOG
        return EarlierRead("gitlab", tool, match.group("target"), match.group("outcome"), match.group("at"))
    return None


def _ledger_reads(paragraph: str) -> list[EarlierRead]:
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
        read = parse_line(line[len(prefix):])
        if read is not None:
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


def answer_reads(content: str) -> list[EarlierRead]:
    """The reads one earlier answer states where the agent writes them: its first paragraph, or
    its second after exactly the z/OS history notice."""
    head = content[:SCAN_CHARS].strip()
    first, _, rest = head.partition("\n\n")
    if first == live_state.ZOS_HISTORY_NOTICE:
        first = rest.partition("\n\n")[0]
    if first.startswith(LEDGER_HEADER):
        return _ledger_reads(first)
    read = _notice_read(first)
    if read is None or read.source != "zos" or read.tool != live_state.ZosObservation.tool:
        return []
    return [read]


def earlier_reads(history: Sequence[ChatMessage], settings: Settings) -> tuple[EarlierRead, ...]:
    """The earlier reads a planning prompt lists, oldest first: from the assistant messages in
    the answer's history window, each target once at its latest statement, the newest at most
    `tool_research_earlier_reads_max` (never more than MAX_EARLIER_READS). Empty with the key off."""
    if not settings.tool_research_earlier_reads_enabled:
        return ()
    found: list[EarlierRead] = []
    for message in history[-settings.chat_max_turns:]:
        if message.role == "assistant" and isinstance(message.content, str):
            found.extend(answer_reads(message.content))
    latest: dict[tuple[str, str], EarlierRead] = {}
    for read in found:
        latest.pop((read.tool, read.target), None)
        latest[(read.tool, read.target)] = read
    kept = list(latest.values())
    most = min(MAX_EARLIER_READS, settings.tool_research_earlier_reads_max)
    return tuple(kept[-most:])

