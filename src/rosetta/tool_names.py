# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The tools of tool research by name, each with the source whose permission, limits and slots it
uses (ADR-0017 D3). A new name is a new decision record. What the agent knows of each stands in
agent/tools.py. Standard library only, Python 3.9 and nothing of the package, so that a script of
the bastion can load this file by its path.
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
})
JOB_TOOLS = ("job_status", "jes_spool_read")
# As the refusals name them: the tools that read data sets, then those that read jobs.
ZOS_TOOLS = tuple(sorted((tool for tool, source in SOURCES.items() if source == "zos"), key=JOB_TOOLS.__contains__))


def listed(names: Iterable[str], word: str = "and") -> str:
    """The names as a sentence lists them: a, b and c."""
    *first, last = names
    return f"{', '.join(first)} {word} {last}" if first else last
