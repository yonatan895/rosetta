"""The z/OS data set name grammar (ADR-0012 D1, D2), shared by the docs-path read target, the
search's dotted-name phrase match (docs/retrieval.md#dotted-name-phrase) and the name sweep
(docs/retrieval.md#name-sweep); and the batch job id grammar (ADR-0012 D2), shared by the bridge
and the agent.

ASCII classes, no IGNORECASE, so a Unicode look-alike never folds into a name. Outside the
extraction rules (ingest/rules_version.py): nothing stored is derived from it.
"""

from __future__ import annotations

import re

MVS_QUALIFIER = r"[A-Z#$@][A-Z0-9#$@-]{0,7}"
# A member, procedure or program name: one to eight characters, not starting with a digit.
MVS_MEMBER = r"[A-Z#$@][A-Z0-9#$@]{0,7}"
# A data set name (group 1) and an optional member (group 2).
MVS_NAME_RE = re.compile(
    rf"({MVS_QUALIFIER}(?:\.{MVS_QUALIFIER})+)(\({MVS_MEMBER}\))?"
)
MVS_DSN_MAX = 44

# A pattern of data set names (ADR-0012 D2 as proposed 2026-12-24): the first qualifier is written
# out, and each later one holds `*` (any characters of it) and `%` (one character), or is `**` alone
# (any number of qualifiers), as the FTP server reads them.
_DSN_PATTERN_RE = re.compile(rf"{MVS_QUALIFIER}(?:\.[A-Z#$@*%][A-Z0-9#$@*%-]{{0,7}})+")


def dataset_pattern(text: str) -> str | None:
    """The upper-case pattern `text` states, or None when it is none: a first qualifier with a
    wildcard or alone would search other people's names, or everything, and a name without a
    wildcard is a name to read."""
    pattern = text.strip(" ").upper() if text.isascii() else ""
    inner = any("**" in qualifier and qualifier != "**" for qualifier in pattern.split("."))
    wild = "*" in pattern or "%" in pattern
    return pattern if wild and len(pattern) <= MVS_DSN_MAX and not inner and _DSN_PATTERN_RE.fullmatch(pattern) else None


def matches_dataset_pattern(pattern: str, name: str) -> bool:
    """Whether the upper-case `name` fits a `dataset_pattern`. A last qualifier `*` stands for any
    number of qualifiers, as on the server."""
    parts, names = pattern.split("."), name.split(".")
    reached = {0}  # how many qualifiers of the name the pattern so far can cover
    for index, part in enumerate(parts):
        if part == "**" or (part == "*" and index == len(parts) - 1):
            reached = set(range(min(reached), len(names) + 1)) if reached else reached
            continue
        one = re.compile("".join({"*": ".*", "%": "."}.get(char, re.escape(char)) for char in part))
        reached = {at + 1 for at in reached if at < len(names) and one.fullmatch(names[at])}
    return len(names) in reached

# A batch job's id. JES writes eight characters: JOB and five digits, or J and seven. Which one
# depends on the job's number and on the system, which can write every number the second way, so two
# ids are one job when their numbers are equal. JOB and six or seven digits is what a person writes.
BATCH_JOB_ID = r"(?:JOB[0-9]{5,7}|J[0-9]{7})"
_BATCH_JOB_ID_RE = re.compile(BATCH_JOB_ID)
# Rows of the job list that are no batch job: a started task, a TSO session, a job group.
_OTHER_JOB_ID_RE = re.compile(r"(?:(?:STC|TSU)[0-9]{5,7}|[STG][0-9]{7})")


def batch_job_number(job_id: str) -> int | None:
    """The number of an upper-case batch job id, None for anything else."""
    return int(job_id.lstrip("JOB")) if _BATCH_JOB_ID_RE.fullmatch(job_id) else None


def same_batch_job(one: str, other: str) -> bool:
    number = batch_job_number(one)
    return number is not None and number == batch_job_number(other)


def listed_job_id(job_id: str) -> str:
    """A batch job id in eight characters: JOB with six or seven digits becomes J with seven."""
    number = batch_job_number(job_id)
    return job_id if number is None or len(job_id) == 8 else f"J{number:07d}"


def other_job_id(job_id: str) -> bool:
    return _OTHER_JOB_ID_RE.fullmatch(job_id) is not None
