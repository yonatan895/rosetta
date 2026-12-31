# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The tools of tool research, one record for each (ADR-0017 D3): what the loop, its prompts and its
refusals need of a tool. Its name and its source stand in rosetta/tool_names.py, which the settings read too.

A literal table inside the release: nothing is added to it while the agent runs, and no tool is made
from what a gateway lists. A field stands here only because two places read it, or because it takes the
place of a chain of conditions."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from types import MappingProxyType
from typing import Any, Final, Literal

from rosetta.agent.gitlab_tool import (
    GitLabChanges,
    GitLabComments,
    GitLabDiffs,
    GitLabIssue,
    GitLabIssues,
    GitLabMerge,
    GitLabObservation,
    GitLabProjects,
    GitLabRows,
    gitlab_request,
)
from rosetta.agent.live_state import (
    JOB_LOG_DDS,
    ZosDatasetList,
    ZosDirectory,
    ZosFile,
    ZosJava,
    ZosJobLog,
    ZosJobStatus,
    ZosLines,
    ZosListing,
    ZosObservation,
    ZosProgram,
    ZosProgramMap,
    dataset_request,
    directory_request,
    file_request,
    java_request,
    job_request,
    library_request,
    lines_request,
    map_request,
    output_request,
    pattern_request,
    program_request,
    spool_request,
)
from rosetta.agent.site_tool import USAGE as SITE_TOOL_USAGE
from rosetta.agent.site_tool import SiteToolObservation, site_request
from rosetta.agent.source_result import SourceRead
from rosetta.agent.splunk_explore import ExploreObservation, explore_request
from rosetta.agent.splunk_tool import SplunkObservation, SplunkOffer, template_request
from rosetta.config import Settings
from rosetta.tool_names import JAVA_TOOL, MAP_TOOL, PROGRAM_TOOL, SITE_TOOL, USS_LIST, USS_READ
from rosetta.zos_lines import NOT_IN_CODE_PAGE
from rosetta.zos_names import spool_dds
from rosetta.zos_systems import TurnSystems

# A site-source read of one request: a z/OS read, a Splunk search or a GitLab read; or what a tool of the site made of such reads.
type Observation = ZosObservation | SplunkObservation | GitLabObservation | SiteToolObservation

_BEFORE_LOGON: Final = frozenset({"denied", "invalid_request", "names_held", "name_kept"})
_UNCHECKED: Final = frozenset({"invalid_arguments"})


@dataclass(frozen=True, slots=True)
class ToolRecord:
    """`check` makes the read that a planner's arguments ask for, None of arguments that are not exactly the
    tool's own; it is given what the Splunk gateway offers and the schemas the GitLab gateway lists too.
    `kind` is what a call of it comes to, answered or not; None for a manuals search, which brings excerpts.
    `line` is what a planning prompt says of the tool, each byte of it part of the prompt; none for the
    two Splunk searches, whose line is written from what the gateway offers, in the form that fits the
    step (`splunk_lines`, `splunk_explore`). `usage` is what the planner is told after arguments that
    `check` refused, each byte part of the prompt too. `names` is the argument that names data sets of
    z/OS, one, a library or a pattern; "" where there is none. `unsent` are the codes that the bridge or
    the gateway gives only before a logon, a search or an upstream call. A code that can also follow one
    is not among them, so its request counts as a read: the bridge learns a job's name from z/OS, and
    GitLab the path of a project that was moved. `chat_only` is the part of `line` that is not true in a goal,
    which has of a read what it was shown."""

    check: Callable[[Mapping[str, Any], Sequence[SplunkOffer], Mapping[str, Mapping[str, Any]]], SourceRead | None]
    kind: type[Observation] | None
    line: str = ""
    usage: str = ""
    names: Literal["", "dataset", "library", "pattern"] = ""
    unsent: frozenset[str] = frozenset()
    chat_only: str = ""


def _query(args: Mapping[str, Any], *_: object) -> SourceRead | None:
    """A query and nothing else (ADR-0013 D2); the loop then applies the user-query screens."""
    query = args.get("query")
    return SourceRead("manuals_search", query, {"query": query}) if len(args) == 1 and isinstance(query, str) else None


TOOLS: Final[Mapping[str, ToolRecord]] = MappingProxyType({
    "dataset_read": ToolRecord(dataset_request, ZosObservation, names="dataset", unsent=_BEFORE_LOGON, line=(
        '- dataset_read: reads one z/OS dataset or PDS member by its exact name. '
        'Arguments: {"dataset": "<exact upper-case name, for example HLQ.NAME.DATA or '
        'HLQ.NAME.PDS(MEMBER)>"}. No wildcards, quotes, generation references or member lists.'
    ), usage=(
        'dataset_read takes exactly one argument, "dataset": one exact name, for example '
        "HLQ.NAME.PDS(MEMBER)."
    )),
    "member_list": ToolRecord(library_request, ZosListing, names="library", unsent=_BEFORE_LOGON, line=(
        "- member_list: lists the members of one z/OS library (partitioned dataset) by its exact "
        "name, newest changed first, with each member's changed date and line count where the "
        'library keeps them. Arguments: {"library": "<exact upper-case library name, for example '
        'HLQ.NAME.PDS>"}, optionally "prefix": "<first 1 to 8 characters of the member names>". '
        "Use it for a library named in the query, an excerpt or an observation when the exact "
        "member name is not known. A list shows which members exist and when they changed, not "
        "which one the system uses. No wildcards, quotes, members or names written with a symbol."
    ), usage=(
        'member_list takes "library", one exact library name without a member, and optionally '
        '"prefix", the first 1 to 8 upper-case characters of the member names, without a wildcard.'
    )),
    # Accepted 2026-12-24, as the texts of dataset_lines: sent only while the tool is listed.
    "dataset_list": ToolRecord(pattern_request, ZosDatasetList, names="pattern", unsent=_BEFORE_LOGON, line=(
        "- dataset_list: finds z/OS data set names by a pattern whose first qualifier is written "
        'out. Arguments: {"pattern": "<upper-case pattern, for example HLQ.**.NAME>"}. After the '
        "first qualifier, * stands for any characters of one qualifier, % for one character, and "
        "** alone between dots for any number of qualifiers. Use it when the query, an excerpt or "
        "an observation gives the first qualifier but not the whole name; then read one exact "
        "name of the list. A list shows names, not content, and not which one the system uses."
    ), usage=(
        'dataset_list takes exactly one argument, "pattern": upper case, the first qualifier written '
        "out without a wildcard, and * or % in at least one later qualifier, for example HLQ.**.NAME."
    )),
    "dataset_lines": ToolRecord(lines_request, ZosLines, names="dataset", unsent=_BEFORE_LOGON | {NOT_IN_CODE_PAGE}, line=(
        "- dataset_lines: looks inside one z/OS dataset or PDS member for the lines that hold a text, "
        "also far beyond what dataset_read returns, or reads it on from a line. Arguments: "
        '{"dataset": "<exact upper-case name, as for dataset_read>", "find": ["<plain text>"]}, with 1 to '
        "3 texts of 2 to 64 characters. A line that holds any of them comes with its number and the 3 "
        "lines before and after it. Upper and lower case count as the same, and no character is a "
        'wildcard. Optionally "from_line": <number>, the first line to look at; without "find" the lines '
        "from there on are returned. Use it for a long listing, log or member when dataset_read was cut "
        "or only some lines matter."
    ), usage=(
        'dataset_lines takes "dataset", one exact name, with "find", a list of 1 to 3 plain texts of 2 to '
        '64 characters each, or "from_line", a whole number from 1, or both.'
    )),
    # The lines of the two job tools (ADR-0017 D3, amendment of 2026-12-20): PROPOSED BYTES, PENDING THE
    # MAINTAINER, sent only while the tool is listed.
    "job_status": ToolRecord(job_request, ZosJobStatus, unsent=frozenset({"invalid_request", "name_kept"}), line=(
        "- job_status: reads the status of one z/OS batch job (job name, job id, status and "
        'completion code). Arguments: {"job_id": "<exact upper-case job id, JOB and 5 to 7 '
        'digits or J and 7 digits>"}, or {"job_name": "<exact job name>"} for the jobs of that name, optionally with '
        '"owner": "<exact owner user id>". Use it for a job named in the query or an observation, not for a name that '
        "only an excerpt gives; by its name also for a job that runs, waits or never started, since Splunk knows only steps that "
        "ended. Job numbers are used again: when the job of a number has another name than the one asked about, look for "
        "the job by its name. No wildcards, prefixes or partial names. The list may leave out jobs, so it "
        "never shows that no other job exists."
    ), usage=(
        'job_status takes either "job_id" (JOB and 5 to 7 digits, or J and 7 digits), or '
        '"job_name", optionally with "owner", each exact and in upper case.'
    )),
    "jes_spool_read": ToolRecord(spool_request, ZosJobLog, unsent=frozenset({"invalid_request", "names_held", "name_kept"}), line=(
        "- jes_spool_read: reads one log file of one z/OS batch job by its exact job id: "
        "JESMSGLG (the job log: start, end, completion and abend messages) or JESYSMSG (the "
        "system messages: allocations and step completion codes). Long logs come as their "
        'first and last lines. Arguments: {"job_id": "<exact upper-case job id>", "ddname": '
        '"JESMSGLG" or "JESYSMSG"}. Use it for a job id named in the query, an excerpt or an '
        "observation. No other spool file, wildcards or job names."
    ), usage=(
        'jes_spool_read takes "job_id" (JOB and 5 to 7 digits, or J and 7 digits) and "ddname", '
        "which is JESMSGLG or JESYSMSG."
    )),
    # PROPOSED BYTES, PENDING THE MAINTAINER, sent only while the site's key for the program reader is on (ADR-0030).
    PROGRAM_TOOL: ToolRecord(program_request, ZosProgram, names="library", unsent=_BEFORE_LOGON | {"programs_not_read"}, line=(
        "- zos_program_text: reads one compiled program, a load module of a z/OS load library, and says in text what it holds. "
        "Nothing of it runs, and the text is not its source. Arguments: "
        '{"library": "<exact upper-case load library, for example HLQ.NAME.LOAD>", "member": "<program name>"}, optionally '
        '"show": "<overview, place or part>", "section": "<a section of the program>", "offset": "<hexadecimal digits>" and '
        '"bytes_at_psw": "<hexadecimal digits>". overview, also when show is omitted: its sections with compiler and date, the '
        "files, the programs it calls and the texts in it. place, with an offset: the instructions around it, which one failed "
        "and where its fields were set. part: the lines from an offset on. An offset counts from the start of the section named, "
        "as in a message that gives a compile unit offset, and without a section from the start of the program. With bytes_at_psw, "
        "the storage that a dump shows at that place, not the PSW itself, place says whether this is the program that ran. Use it for a program that failed "
        "when a message or a dump gives an offset, or when its source is not at hand; its library stands in the job's STEPLIB or JOBLIB. "
        'Only when the user asks to see the program itself, its source, code or listing, add "complete": "yes": the reader then gets the complete '
        "text of the program, or of the section named with part, below your answer. Never add it to explain a failure."
    ), usage=(
        'zos_program_text takes "library", one exact load library without a member, and "member"; optionally "show", which is '
        'overview, place or part, "section" and "offset", in hexadecimal digits, for place and part, and "bytes_at_psw", in '
        'hexadecimal digits, for place. place needs an offset. "complete", which is "yes", the place of a next part, or left out, goes with overview and part.'
    )),
    # Decided 2026-12-28 by the coordinator under the maintainer's delegation, sent only while the site's keys for programs and for call maps are on (ADR-0033).
    MAP_TOOL: ToolRecord(map_request, ZosProgramMap, names="library", unsent=_BEFORE_LOGON | {"no_program_map"}, line=(
        "- zos_program_map: says which programs a step of a job runs, which those call, and so on, up to 20 programs of z/OS load "
        "libraries, with the step's libraries and DD statements, the source members of the same names, and what could not be resolved "
        'and why. Nothing of them runs. Arguments: {"job": "<exact member that holds the job or the procedure, for example '
        'HLQ.NAME.JCL(MEMBER)>", "step": "<step name, STEP.PROCSTEP in a called procedure, or the name after PGM=>"}; without "step" the '
        'steps are listed. Or, for one compiled program with the places of its calls, its DD names, DBRMs and CICS commands: {"library": '
        '"<exact upper-case load library, for example HLQ.NAME.LOAD>", "member": "<program name>"}, optionally "libraries": ["<exact load '
        'library>"], up to 8 in which the called programs are searched, in this order. Use it first when a job, a step or a program '
        "must be understood as a whole; then read the sources that it names, and with zos_program_text what has none."
    ), usage=(
        'zos_program_map takes "job", one exact library member, and optionally "step"; or "library", one exact load library without a '
        'member, and "member", optionally with "libraries", a list of up to 8 different exact load libraries.'
    )),
    # PROPOSED BYTES, PENDING THE MAINTAINER, sent only while the site's key for Java classes is on (ADR-0031).
    JAVA_TOOL: ToolRecord(java_request, ZosJava, unsent=_BEFORE_LOGON | {"java_not_read"}, line=(
        "- zos_java_text: reads one compiled Java class from a z/OS UNIX file, a .class file or one class of a .jar, and says in "
        "text what it holds. Nothing of it runs, and the text is not its source. Arguments: "
        '{"path": "<exact absolute path, upper and lower case as on the system>"}, optionally "class": "<full class name, for example '
        'com.example.pay.PayRun>", which a jar needs, "method": "<method name>", "line": <line number> and "offset": <number>. '
        "path alone: what the class holds, or which classes are in the jar. line: the instructions of that source line and what "
        "they call; for a line of a stack trace such as at com.example.pay.PayRun.post(PayRun.java:212) give class, method and line. "
        "method without line: its instructions. offset: where a long text goes on. Use it for a Java program that failed or whose "
        "source is not at hand; its path stands in the job's CLASSPATH or in the script that starts it. Only when the user asks to see the class "
        'itself, its source, code or listing, add "complete": "yes": the reader then gets the complete text of the class, or of the method named, below your '
        "answer. Never add it to explain a failure."
    ), usage=(
        'zos_java_text takes "path", one absolute path of a .class or .jar file without a wildcard; optionally "class", its full '
        'name, "method", and either "line" or "offset", a whole number. "complete", which is "yes", the place of a next part, or left out, does not go with "line".'
    )),
    # PROPOSED BYTES of 2026-12-30, PENDING THE MAINTAINER, each sent only while its tool is listed (ADR-0035).
    USS_READ: ToolRecord(file_request, ZosFile, unsent=_BEFORE_LOGON, line=(
        "- uss_read: reads one text file of z/OS UNIX, as lines with their numbers. Arguments: "
        '{"path": "<exact absolute path, upper and lower case as on the system>"}, optionally "from_line": <number>, the first '
        "line to show, to read a longer file on. Use it for a configuration file, a script or a log when the query, an excerpt "
        "or an observation gives its path or its directory. No wildcards, and no data set names."
    ), usage=(
        'uss_read takes "path", one absolute path of a file without a wildcard, a blank or "..", and optionally "from_line", a '
        "whole number from 1."
    )),
    USS_LIST: ToolRecord(directory_request, ZosDirectory, unsent=_BEFORE_LOGON, line=(
        "- uss_list: lists one directory of z/OS UNIX: name, type, size and time of change of each entry, not what the "
        'directories in it hold. Arguments: {"path": "<exact absolute path of the directory>"}. Use it when the directory is '
        "known but not the name of the file. A name that it shows counts as named. A list shows names, not content. No wildcards."
    ), usage=(
        'uss_list takes exactly one argument, "path": one absolute path of a directory without a wildcard, a blank or "..".'
    )),
    "splunk_search": ToolRecord(template_request, SplunkObservation, unsent=_UNCHECKED, usage=(
        'splunk_search takes "template" and "parameters". Give exactly the parameters the '
        "template lists above, each inside what the template accepts: names exact and in upper "
        "case, whole numbers without quotes, a window within the template's limit."
    )),
    "splunk_explore": ToolRecord(explore_request, ExploreObservation, unsent=_UNCHECKED | {"request_refused"}, usage=(
        "That request was not in the form splunk_explore takes. Use only the keys listed for its form, a source written "
        "exactly as listed, and values of letters, digits, blanks and _ . : # $ @ / = + - without a wildcard."
    )),
    "read_file": ToolRecord(partial(gitlab_request, "read_file"), GitLabObservation, unsent=_UNCHECKED, line=(
        "- read_file: reads one text file from a GitLab project by its exact path. Arguments: "
        '{"project": "<exact project path, for example group/project>", "file_path": "<exact '
        'path of the file in the repository, for example ci/build.yml>"}, optionally "ref": '
        '"<branch, tag or commit SHA>" (the default branch when omitted). Use it for a file '
        "named in the query, an excerpt or an observation. No wildcards, directory listings or "
        "searches."
    ), usage=(
        'read_file takes "project" and "file_path", and optionally "ref", each exact: no '
        "wildcard, no leading slash, no blank."
    )),
    "read_job_log": ToolRecord(partial(gitlab_request, "read_job_log"), GitLabObservation, unsent=_UNCHECKED, line=(
        "- read_job_log: reads the end of one CI job's log from a GitLab project. Arguments: "
        '{"project": "<exact project path, for example group/project>", "job_id": <job '
        "number>}. Use it for a job named by its number in the query, an excerpt or an "
        "observation."
    ), usage=(
        'read_job_log takes "project" and "job_id", the job\'s number without quotes.'
    )),
    "search_code": ToolRecord(partial(gitlab_request, "search_code"), GitLabRows, unsent=_UNCHECKED, line=(
        "- search_code: searches the files of one GitLab project for a text and returns the places "
        "that hold it: the path, the number of the first line shown and the lines around the match. "
        'Arguments: {"project": "<exact project path, for example group/project>", "query": "<plain '
        'text of 2 to 200 characters, for example PAYROLL1>"}, optionally "ref": "<branch or tag>" '
        '(the default branch when omitted) and "start": <number> for the next matches. Use it when a '
        "name is known (a job, program, data set or message) but not the file that holds it. The path "
        "of a match counts as named. A search that finds nothing shows only that this project and "
        "branch hold no match."
    ), usage=(
        'search_code takes "project" and "query", a plain text of 2 to 200 characters, and optionally '
        '"ref" and "start", a whole number from 0.'
    )),
    "list_repository_tree": ToolRecord(partial(gitlab_request, "list_repository_tree"), GitLabRows, unsent=_UNCHECKED, line=(
        "- list_repository_tree: lists the files and directories of one directory of a GitLab "
        "project, not of the directories below it. Arguments: "
        '{"project": "<exact project path, for example group/project>"}, optionally "path": "<exact '
        'directory without a leading or closing slash, for example ci/jobs>" (the top directory when '
        'omitted), "ref": "<branch or tag>" (the default branch when omitted) and "start": <number> '
        "for the next entries. Use it when the directory is known but not the name of the file. Type "
        "blob is a file, type tree a directory. The path of an entry counts as named."
    ), usage=(
        'list_repository_tree takes "project", and optionally "path", one exact directory without a '
        'leading or closing slash and without a blank, "ref" and "start", a whole number from 0.'
    )),
    "list_pipelines": ToolRecord(partial(gitlab_request, "list_pipelines"), GitLabRows, unsent=_UNCHECKED, line=(
        "- list_pipelines: lists the CI pipelines of one GitLab project, newest first: number, "
        "status, branch, source, time and commit. Arguments: "
        '{"project": "<exact project path, for example group/project>"}, optionally "ref": "<branch '
        'or tag>", "status": "<one of created, pending, running, success, failed, canceled, skipped, '
        'manual, scheduled>" and "start": <number> for the next pipelines. Use it to find the pipeline '
        "of a failed or a recent run. The number of a pipeline it shows counts as named."
    ), usage=(
        'list_pipelines takes "project", and optionally "ref", "status", one of the words listed above, '
        'and "start", a whole number from 0.'
    )),
    "list_pipeline_jobs": ToolRecord(partial(gitlab_request, "list_pipeline_jobs"), GitLabRows, unsent=_UNCHECKED, line=(
        "- list_pipeline_jobs: lists the jobs of one CI pipeline of a GitLab project: number, name, "
        "stage, status and times. Arguments: "
        '{"project": "<exact project path, for example group/project>", "pipeline_id": <pipeline '
        'number, for example 4711>}, optionally "start": <number> for the next jobs. Use it for a '
        "pipeline named by its number in the query, an excerpt or an observation, to find the job "
        "whose log matters. The number of a job it shows counts as named."
    ), usage=(
        'list_pipeline_jobs takes "project" and "pipeline_id", the pipeline\'s number without quotes, '
        'and optionally "start", a whole number from 0.'
    )),
    # PROPOSED BYTES of 2026-12-27, PENDING THE MAINTAINER, each sent only while its tool is offered.
    "list_issues": ToolRecord(partial(gitlab_request, "list_issues"), GitLabIssues, unsent=_UNCHECKED, line=(
        "- list_issues: finds issues of one GitLab project, newest first: number (iid), title, state, labels, times and "
        'how many comments. Arguments: {"project": "<exact project path, for example group/project>"}, optionally '
        '"search": "<one to three words, for example PAYROLL1>", "state": "<one of opened, closed, all>" (all when '
        'omitted), "labels": "<exact labels with commas between them>", "order_by": "<created_at or updated_at>" '
        '(created_at when omitted) and "start": <number> for the next issues. Use it to find out whether a problem was '
        "seen, decided or solved before. An issue is found when its title or its description holds every word; comments "
        "are not searched. A name with dots, for example PAY.PROD.LOAD, is one word: it is found whole or by its beginning, "
        "never by a part from its middle. So search for one name or code first, and for another one when nothing is found. The number of "
        "an issue it shows counts as named. A search that finds nothing shows only that these words found nothing there."
    ), usage=(
        'list_issues takes "project", and optionally "search", a plain text of 2 to 200 characters, "state", which is '
        'opened, closed or all, "labels", "order_by", which is created_at or updated_at, and "start", a whole number from 0.'
    )),
    "get_issue": ToolRecord(partial(gitlab_request, "get_issue"), GitLabIssue, unsent=_UNCHECKED, line=(
        "- get_issue: reads one issue of a GitLab project: title, state, labels, times and description, without its "
        'comments. Arguments: {"project": "<exact project path, for example group/project>", "iid": <issue number, for '
        "example 12>}. Use it for an issue named by its number in the query, an excerpt or an observation."
    ), usage=(
        'get_issue takes "project" and "iid", the issue\'s number without quotes.'
    )),
    "list_issue_notes": ToolRecord(partial(gitlab_request, "list_issue_notes"), GitLabComments, unsent=_UNCHECKED, chat_only=(
        ", and the answer is written from all of them, also where only the first ones are shown here"
    ), line=(
        "- list_issue_notes: reads the comments on one issue of a GitLab project, oldest first. Arguments: "
        '{"project": "<exact project path, for example group/project>", "iid": <issue number, for example 12>}, '
        'optionally "sort": "<asc or desc>" (desc: newest first) and "start": <number> for the next comments. Use it for '
        "what was found out or done about an issue; how it ended often stands in the newest comments. One read brings up to "
        "20 comments, and the answer is written from all of them, also where only the first ones are shown here. Read on "
        "with the next start while more exist and the query needs the whole discussion."
    ), usage=(
        'list_issue_notes takes "project" and "iid", the issue\'s number without quotes, and optionally "sort", which is '
        'asc or desc, and "start", a whole number from 0.'
    )),
    "list_commits": ToolRecord(partial(gitlab_request, "list_commits"), GitLabChanges, unsent=_UNCHECKED, line=(
        "- list_commits: lists the commits of one GitLab project, newest first: id, title and time. "
        'Arguments: {"project": "<exact project path, for example group/project>"}, optionally '
        '"ref": "<branch>" (the default branch when omitted), "path": "<one file or directory>", "since": '
        '"<time, for example 2026-12-01T00:00:00Z>", "until": "<time>" and "start": <number> for the next commits. Use it '
        "for what changed before something failed: give the path of the program or JCL when it is known, and the time of "
        "the failure as until. The id of a commit it shows counts as named."
    ), usage=(
        'list_commits takes "project", and optionally "ref", "path", "since" and "until", each a time like '
        '2026-12-01T00:00:00Z, and "start", a whole number from 0.'
    )),
    "list_merge_requests": ToolRecord(partial(gitlab_request, "list_merge_requests"), GitLabChanges, unsent=_UNCHECKED, line=(
        "- list_merge_requests: finds merge requests of one GitLab project, newest first: number (iid), title, state, "
        'branches and times. Arguments: {"project": "<exact project path, for example group/project>"}, optionally '
        '"search": "<one to three words>", "state": "<one of opened, closed, merged, all>" (all when omitted), '
        '"target_branch": "<branch it merges into>", "order_by": "<created_at or updated_at>" (created_at when omitted) '
        'and "start": <number> for the next ones; or "commit": "<commit id>", alone or with state and target_branch, for '
        "the one that a commit came by. Use it for a change known by its subject or by a commit. By words one is found when its title or "
        "its description holds every word. The number of a merge request it shows counts as named."
    ), usage=(
        'list_merge_requests takes "project", and optionally "search", a plain text of 2 to 200 characters, "state", which '
        'is opened, closed, merged or all, "target_branch", "order_by", which is created_at or updated_at, and "start", a '
        'whole number from 0; or "project" with "commit", a commit id of 7 to 64 digits and letters a to f, and only "state", '
        '"target_branch" and "start" beside it.'
    )),
    "get_merge_request": ToolRecord(partial(gitlab_request, "get_merge_request"), GitLabMerge, unsent=_UNCHECKED, line=(
        "- get_merge_request: reads one merge request of a GitLab project: title, state, branches, times and description, "
        'without the changed lines. Arguments: {"project": "<exact project path, for example group/project>", "iid": '
        "<merge request number, for example 12>}. Use it for why something was changed."
    ), usage=(
        'get_merge_request takes "project" and "iid", the merge request\'s number without quotes.'
    )),
    "get_merge_request_diffs": ToolRecord(partial(gitlab_request, "get_merge_request_diffs"), GitLabDiffs, unsent=_UNCHECKED, chat_only=(
        " The answer is written from all files of a read, also where only the first ones are shown here."
    ), line=(
        "- get_merge_request_diffs: reads the lines that one merge request of a GitLab project changed, file by file. "
        'Arguments: {"project": "<exact project path, for example group/project>", "iid": <merge request number, for '
        'example 12>}, optionally "start": <number> for the next files. Use it for what exactly was changed. The answer is '
        "written from all files of a read, also where only the first ones are shown here."
    ), usage=(
        'get_merge_request_diffs takes "project" and "iid", the merge request\'s number without quotes, and optionally '
        '"start", a whole number from 0.'
    )),
    "list_projects": ToolRecord(partial(gitlab_request, "list_projects"), GitLabProjects, unsent=_UNCHECKED, chat_only=(
        ", or finish when nothing tells them apart, so that the answer asks which one is meant"
    ), line=(
        "- list_projects: finds GitLab projects by name, among those that can be read here: exact path, name, beginning of the "
        "description, default branch, last activity and whether it is archived. Those with the words in their name stand first, "
        'then the last active. Arguments: {"search": "<one or two words of the name, for example payroll>"}, optionally "start": '
        '<number> for the next projects; without "search" it lists every project that can be read. Use it when the query means a '
        "project or repository without its exact path. A project is found when its name, the last part of its path or its "
        "description holds every word, also as a part of a longer word; the names of its groups are not searched. The path of a "
        "project it shows counts as named. When several fit, take the one that the query fits best, or finish when nothing tells "
        "them apart, so that the answer asks which one is meant."
    ), usage=(
        'list_projects takes "search", a plain text of 2 to 200 characters, and "start", a whole number from 0, both optional.'
    )),
    "manuals_search": ToolRecord(_query, None, line=(
        "- manuals_search: searches the IBM manuals once more, in the scope of the question, "
        'with one query you write. Arguments: {"query": "<concise search query>"}. Use it for '
        "a message ID, parameter, control block or component named in an excerpt or an "
        "observation and not covered by the excerpts. No filters, scope or other keys. It returns "
        "the best matches, never every match."
    ), usage='manuals_search takes exactly one argument, "query": the text to search for.'),
    # Every tool that the site made itself (ADR-0036). The loop puts the check of those that a turn offers in its place.
    SITE_TOOL: ToolRecord(partial(site_request, {}), SiteToolObservation, usage=SITE_TOOL_USAGE),
})
# zos_program_text where the site has a decompiler (ADR-0034), which is off by default.
_WITH_C: Final = replace(TOOLS[PROGRAM_TOOL], check=partial(program_request, c=True), line=TOOLS[PROGRAM_TOOL].line.replace(
    "<overview, place or part>", "<overview, place, part or c>").replace("With bytes_at_psw, the storage", (
        'c, for a program that a C compiler made, also one that the other shows do not read: one function as C, beside its instructions where those can be read, by "function": "<its name, as a traceback gives '
        'it>" or by an offset, and with neither the list of its functions. A decompiler makes it from the machine code, so it is not the source; its head says how '
        "far it was checked. It can take a minute. With bytes_at_psw, the storage")).replace(
        "the section named with part, below", "the section named with part, or with c the C of all its functions or of the one named, below"), usage=TOOLS[PROGRAM_TOOL].usage.replace(
            "overview, place or part, ", "overview, place, part or c, ").replace("for place and part", "for place, part and c").replace("goes with overview and part", "goes with overview, part and c")
    + ' c also takes "function", the name of one function, in place of "section" and "offset".')


def records(settings: Settings) -> Mapping[str, ToolRecord]:
    """`TOOLS` as this site has them."""
    return MappingProxyType({**TOOLS, PROGRAM_TOOL: _WITH_C}) if settings.zowe_mcp_enabled and settings.zowe_mcp_program_c else TOOLS


# The tools that take the name of a data set, a library or a pattern of names.
DATASET_TOOLS: Final = tuple(name for name, tool in TOOLS.items() if tool.names)


def tools_for(settings: Settings, systems: TurnSystems | None) -> Mapping[str, ToolRecord]:
    """The tools of one turn: `TOOLS`, and where the site lists DD names of job output, of any of the turn's
    systems at a site with several, a jes_spool_read that takes and names them. Where programs or Java classes
    may be read on some of these systems only, their tool names those (all PROPOSED BYTES, PENDING THE MAINTAINER)."""
    tools = records(settings)
    if systems is not None:
        dds = systems.spool_dds
        for name, what, there in ((PROGRAM_TOOL, "Programs", systems.programs), (JAVA_TOOL, "Java classes", systems.java),
                                  (MAP_TOOL, "Call maps", systems.maps)):
            if there and set(there) != set(systems.systems):
                tools = MappingProxyType({**tools, name: replace(
                    tools[name], line=f"{tools[name].line} {what} can be read on {' and '.join(there)} only.")})
    else:
        dds = spool_dds(settings.zowe_mcp_spool_dds) if settings.zowe_mcp_enabled else ()
    if not dds:
        return tools
    logs = TOOLS["jes_spool_read"]
    return MappingProxyType({**tools, "jes_spool_read": replace(logs, check=partial(output_request, dds), unsent=logs.unsent | {
        NOT_IN_CODE_PAGE}, line=(
        "- jes_spool_read: reads one spool file of one z/OS batch job by its exact job id: JESMSGLG (the job log: start, "
        "end, completion and abend messages), JESYSMSG (the system messages: allocations and step completion codes) or "
        f"output of its programs under the DD name {' or '.join(dds)}. "
        'Arguments: {"job_id": "<exact upper-case job id>"} alone lists the files with their step and size; with "ddname": '
        '"<one of these names>" one file is read: a long one comes as its first and last lines, with the line numbers of the '
        'headings of a dump. Optionally "spool_id": <number> from the list, when several files have that name, and '
        '"from_line": <number> or "find": ["<plain text>"], 1 to 3 texts of 2 to 64 characters, for other lines of the file. '
        "Use it for a job id named in the query, an excerpt or an observation. No other spool file, wildcards or job names."
    ), usage=(
        'jes_spool_read takes "job_id" (JOB and 5 to 7 digits, or J and 7 digits), alone or with "ddname", which is '
        f"{', '.join((*JOB_LOG_DDS, *dds[:-1]))} or {dds[-1]}. Beside \"ddname\" it also takes \"spool_id\", a whole number "
        'without quotes, "find", a list of 1 to 3 plain texts of 2 to 64 characters each, and "from_line", a whole number from 1.'
    ))})
