# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The tools of tool research, one record for each (ADR-0017 D3): what the loop, its prompts and its
refusals need of a tool. Its name and its source stand in rosetta/tool_names.py, which the settings read too.

A literal table inside the release: nothing is added to it while the agent runs, and no tool is made
from what a gateway lists. A field stands here only because two places read it, or because it takes the
place of a chain of conditions."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from types import MappingProxyType
from typing import Any, Final

from rosetta.agent.gitlab_tool import GitLabObservation, gitlab_request
from rosetta.agent.live_state import (
    ZosDatasetList,
    ZosJobLog,
    ZosJobStatus,
    ZosLines,
    ZosListing,
    ZosObservation,
    dataset_request,
    job_request,
    library_request,
    lines_request,
    pattern_request,
    spool_request,
)
from rosetta.agent.source_result import SourceRead
from rosetta.agent.splunk_explore import ExploreObservation, explore_request
from rosetta.agent.splunk_tool import SplunkObservation, SplunkOffer, template_request

# A site-source read of one request: a z/OS read, a Splunk search or a GitLab read.
type Observation = ZosObservation | SplunkObservation | GitLabObservation


@dataclass(frozen=True, slots=True)
class ToolRecord:
    """`check` makes the read that a planner's arguments ask for, None of arguments that are not exactly the
    tool's own; it is given what the Splunk gateway offers and the schemas the GitLab gateway lists too.
    `kind` is what a call of it comes to, answered or not; None for a manuals search, which brings excerpts.
    `line` is what a planning prompt says of the tool, each byte of it part of the prompt; none for the
    two Splunk searches, whose line is written from what the gateway offers, in the form that fits the
    step (`splunk_lines`, `splunk_explore`)."""

    check: Callable[[Mapping[str, Any], Sequence[SplunkOffer], Mapping[str, Mapping[str, Any]]], SourceRead | None]
    kind: type[Observation] | None
    line: str = ""


def _query(args: Mapping[str, Any], *_: object) -> SourceRead | None:
    """A query and nothing else (ADR-0013 D2); the loop then applies the user-query screens."""
    query = args.get("query")
    return SourceRead("manuals_search", query, {"query": query}) if len(args) == 1 and isinstance(query, str) else None


TOOLS: Final[Mapping[str, ToolRecord]] = MappingProxyType({
    "dataset_read": ToolRecord(dataset_request, ZosObservation, line=(
        '- dataset_read: reads one z/OS dataset or PDS member by its exact name. '
        'Arguments: {"dataset": "<exact upper-case name, for example HLQ.NAME.DATA or '
        'HLQ.NAME.PDS(MEMBER)>"}. No wildcards, quotes, generation references or member lists.'
    )),
    "member_list": ToolRecord(library_request, ZosListing, line=(
        "- member_list: lists the members of one z/OS library (partitioned dataset) by its exact "
        "name, newest changed first, with each member's changed date and line count where the "
        'library keeps them. Arguments: {"library": "<exact upper-case library name, for example '
        'HLQ.NAME.PDS>"}, optionally "prefix": "<first 1 to 8 characters of the member names>". '
        "Use it for a library named in the query, an excerpt or an observation when the exact "
        "member name is not known. A list shows which members exist and when they changed, not "
        "which one the system uses. No wildcards, quotes, members or names written with a symbol."
    )),
    # Accepted 2026-12-24, as the texts of dataset_lines: sent only while the tool is listed.
    "dataset_list": ToolRecord(pattern_request, ZosDatasetList, line=(
        "- dataset_list: finds z/OS data set names by a pattern whose first qualifier is written "
        'out. Arguments: {"pattern": "<upper-case pattern, for example HLQ.**.NAME>"}. After the '
        "first qualifier, * stands for any characters of one qualifier, % for one character, and "
        "** alone between dots for any number of qualifiers. Use it when the query, an excerpt or "
        "an observation gives the first qualifier but not the whole name; then read one exact "
        "name of the list. A list shows names, not content, and not which one the system uses."
    )),
    "dataset_lines": ToolRecord(lines_request, ZosLines, line=(
        "- dataset_lines: looks inside one z/OS dataset or PDS member for the lines that hold a text, "
        "also far beyond what dataset_read returns, or reads it on from a line. Arguments: "
        '{"dataset": "<exact upper-case name, as for dataset_read>", "find": ["<plain text>"]}, with 1 to '
        "3 texts of 2 to 64 characters. A line that holds any of them comes with its number and the 3 "
        "lines before and after it. Upper and lower case count as the same, and no character is a "
        'wildcard. Optionally "from_line": <number>, the first line to look at; without "find" the lines '
        "from there on are returned. Use it for a long listing, log or member when dataset_read was cut "
        "or only some lines matter."
    )),
    # The two job tools (ADR-0017 D3, amendment of 2026-12-20): PROPOSED BYTES, PENDING THE MAINTAINER,
    # sent only while the tool is listed.
    "job_status": ToolRecord(job_request, ZosJobStatus, line=(
        "- job_status: reads the status of one z/OS batch job (job name, job id, status and "
        'completion code). Arguments: {"job_id": "<exact upper-case job id, JOB and 5 to 7 '
        'digits or J and 7 digits>"}, or {"job_name": "<exact job name>", "owner": "<exact owner user id>"} for the '
        "jobs of that name and owner. Use it for a job named in the query, an excerpt or an "
        "observation. No wildcards, prefixes or partial names. The list may leave out jobs, so it "
        "never shows that no other job exists."
    )),
    "jes_spool_read": ToolRecord(spool_request, ZosJobLog, line=(
        "- jes_spool_read: reads one log file of one z/OS batch job by its exact job id: "
        "JESMSGLG (the job log: start, end, completion and abend messages) or JESYSMSG (the "
        "system messages: allocations and step completion codes). Long logs come as their "
        'first and last lines. Arguments: {"job_id": "<exact upper-case job id>", "ddname": '
        '"JESMSGLG" or "JESYSMSG"}. Use it for a job id named in the query, an excerpt or an '
        "observation. No other spool file, wildcards or job names."
    )),
    "splunk_search": ToolRecord(template_request, SplunkObservation),
    "splunk_explore": ToolRecord(explore_request, ExploreObservation),
    "read_file": ToolRecord(partial(gitlab_request, "read_file"), GitLabObservation, line=(
        "- read_file: reads one text file from a GitLab project by its exact path. Arguments: "
        '{"project": "<exact project path, for example group/project>", "file_path": "<exact '
        'path of the file in the repository, for example ci/build.yml>"}, optionally "ref": '
        '"<branch, tag or commit SHA>" (the default branch when omitted). Use it for a file '
        "named in the query, an excerpt or an observation. No wildcards, directory listings or "
        "searches."
    )),
    "read_job_log": ToolRecord(partial(gitlab_request, "read_job_log"), GitLabObservation, line=(
        "- read_job_log: reads the end of one CI job's log from a GitLab project. Arguments: "
        '{"project": "<exact project path, for example group/project>", "job_id": <job '
        "number>}. Use it for a job named by its number in the query, an excerpt or an "
        "observation."
    )),
    "manuals_search": ToolRecord(_query, None, line=(
        "- manuals_search: searches the IBM manuals once more, in the scope of the question, "
        'with one query you write. Arguments: {"query": "<concise search query>"}. Use it for '
        "a message ID, parameter, control block or component named in an excerpt or an "
        "observation and not covered by the excerpts. No filters, scope or other keys. It returns "
        "the best matches, never every match."
    )),
})
