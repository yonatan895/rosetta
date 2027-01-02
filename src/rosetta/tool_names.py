# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The tools of tool research by name, each with the source whose permission, limits and slots it
uses (ADR-0017 D3). A new name is a new decision record. What the agent knows of each stands in
agent/tools.py. Standard library only, Python 3.9 and nothing of the package: the bastion loads this
file by its path (scripts/airgap/tunables.py), and `operator_keys.py --write` writes the names from it
into the chart, its schema, common.sh and airgap.env.example.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType

SOURCES: Mapping[str, str] = MappingProxyType({
    "dataset_read": "zos",
    "manuals_search": "manuals",
    "splunk_search": "splunk",
    "read_file": "gitlab",
    "read_job_log": "gitlab",
    "member_list": "zos",
    "job_status": "zos",
    "jes_spool_read": "zos",
    "splunk_explore": "splunk",
    "dataset_list": "zos",
    "dataset_lines": "zos",
    "search_code": "gitlab",
    "list_repository_tree": "gitlab",
    "list_pipelines": "gitlab",
    "list_pipeline_jobs": "gitlab",
    "list_issues": "gitlab",
    "get_issue": "gitlab",
    "list_issue_notes": "gitlab",
    "list_commits": "gitlab",
    "list_merge_requests": "gitlab",
    "get_merge_request": "gitlab",
    "get_merge_request_diffs": "gitlab",
    "list_projects": "gitlab",
    "uss_read": "zos",
    "uss_list": "zos",
})
JOB_TOOLS = ("job_status", "jes_spool_read")
# A text file and a directory of z/OS UNIX (ADR-0035). No list of the site names a path, so both are for a site
# whose security product alone decides about data sets.
FILE_TOOLS = USS_READ, USS_LIST = "uss_read", "uss_list"
# The program reader (ADR-0030) is no name of an operator's list: its own key adds it to the tools of the site.
PROGRAM_TOOL = "zos_program_text"
JAVA_TOOL = "zos_java_text"
# The call map (ADR-0033): a second key adds it beside the program reader.
MAP_TOOL = "zos_program_map"
# The one name for every tool that a site made itself (ADR-0036), which has no source of its own: each of its reads is one of the others.
SITE_TOOL = "site_tool"
ALL_SOURCES: Mapping[str, str] = MappingProxyType({**SOURCES, PROGRAM_TOOL: "zos", JAVA_TOOL: "zos", MAP_TOOL: "zos", SITE_TOOL: "site"})

# What a tool of the site may ask for beside these: what the operator wrote of a system. It is no tool: no planner has it, no source is asked.
SITE_MAP = "site_map"


def for_site_tools(offered: Iterable[str]) -> list[str]:
    """The reads that a tool of the site may declare where these tools are offered: with one of data sets, as in a prompt, the site map too;
    also where the site has none, for there the read says so."""
    names = [*offered]
    return [*names, SITE_MAP] if {*names} & {*ZOS_TOOLS} - {*JOB_TOOLS, *FILE_TOOLS} else names


def of(source: str) -> tuple[str, ...]:
    """The source's tools as the refusals name them: those of z/OS that read data sets before those that read jobs."""
    return tuple(sorted((tool for tool, its in SOURCES.items() if its == source), key=JOB_TOOLS.__contains__))


ZOS_TOOLS = of("zos")


def listed(names: Iterable[str], word: str = "and") -> str:
    """The names as a sentence lists them: a, b and c."""
    *first, last = names
    return f"{', '.join(first)} {word} {last}" if first else last
