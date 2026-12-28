"""The z/OS data set name grammar (ADR-0012 D1, D2), shared by the docs-path read target, the
search's dotted-name phrase match (docs/retrieval.md#dotted-name-phrase) and the name sweep
(docs/retrieval.md#name-sweep); the batch job id grammar (ADR-0012 D2), shared by the bridge
and the agent; and where Hebrew written onto a name ends (`names_apart`), for every reader of the
names in a person's words.

ASCII classes, no IGNORECASE, so a Unicode look-alike never folds into a name. Outside the
extraction rules (ingest/rules_version.py): nothing stored is derived from it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import TypeGuard

MVS_QUALIFIER = r"[A-Z#$@][A-Z0-9#$@-]{0,7}"
# A member, procedure or program name: one to eight characters, not starting with a digit.
MVS_MEMBER = r"[A-Z#$@][A-Z0-9#$@]{0,7}"
# A data set name (group 1) and an optional member (group 2).
MVS_NAME_RE = re.compile(
    rf"({MVS_QUALIFIER}(?:\.{MVS_QUALIFIER})+)(\({MVS_MEMBER}\))?"
)
MVS_DSN_MAX = 44


def exact_dataset_name(name: object) -> TypeGuard[str]:
    """Whether `name` is, as a whole and unchanged, one ASCII dataset or member name of the
    ADR-0012 D2 grammar. Nothing is trimmed, unquoted or case-folded."""
    if not isinstance(name, str) or not name.isascii():
        return False
    match = MVS_NAME_RE.fullmatch(name)
    return match is not None and len(match.group(1)) <= MVS_DSN_MAX


# Hebrew writes "in", "to", "from", "of", "the", "and" and "that" onto the next word, straight or with a
# hyphen or a maqaf between, and an ending onto the word before it. A qualifier may hold a hyphen itself and
# \b takes a Hebrew letter for a letter, so a reader of whole names would see another name there, or none.
HEBREW_JOINERS = "-\N{HEBREW PUNCTUATION MAQAF}"
_HEBREW = "[\N{HEBREW LETTER ALEF}-\N{HEBREW LETTER TAV}]"
_HEBREW_LETTER_RE = re.compile(_HEBREW)
_HEBREW_RUN = rf"{_HEBREW}++(?:[{HEBREW_JOINERS}]++{_HEBREW}++)*+"
_NAME_CHAR = "[A-Za-z0-9#$@]"
# A quote around a name, also the two signs that a Hebrew keyboard has for ' and ".
_QUOTE = "['\"`\N{HEBREW PUNCTUATION GERESH}\N{HEBREW PUNCTUATION GERSHAYIM}]"
_PLAIN_QUOTES = str.maketrans("\N{HEBREW PUNCTUATION GERESH}\N{HEBREW PUNCTUATION GERSHAYIM}", "'\"")
# Where the two touch: Hebrew that begins a word, up to the name, and a name, up to Hebrew that ends the word;
# the group is what joins them. Hebrew inside a name, or behind a path, a value's sign or a system's colon,
# belongs to what stands there: nothing is cut, and the word is no name, as before.
_SEAM_RE = re.compile(
    rf"(?<![{HEBREW_JOINERS}\w#$@.&%+)/\\=])(?<!{_NAME_CHAR}:){_HEBREW_RUN}([{HEBREW_JOINERS}]?)(?={_QUOTE}?{_NAME_CHAR})"
    rf"|(?<=[A-Za-z0-9#$@)\]]){_QUOTE}?+([{HEBREW_JOINERS}]?+)"
    rf"(?={_HEBREW_RUN}(?![{HEBREW_JOINERS}]*+(?:[\w#$@&(=/\\%*+]|[.:]{_NAME_CHAR})))"
)


def seam_parts(text: str) -> list[str]:
    """The text cut where Hebrew and a name touch: the pieces at the even places, and at the odd ones what
    joined them (a hyphen, a maqaf or nothing). Together they are the text."""
    parts: list[str] = []
    at = 0
    for seam in _SEAM_RE.finditer(text):
        start, end = seam.span(seam.lastindex or 0)
        parts += [text[at:start], text[start:end]]
        at = end
    return [*parts, text[at:]]


def names_apart(text: str) -> str:
    """The text as a reader of names takes it: a blank wherever Hebrew touches a name, and ' and " for the
    Hebrew signs of them. One without a Hebrew letter is returned as it is. For reading names only: never
    shown, searched for or screened. It cuts and never joins, so a name in it stands in the text too."""
    if text.isascii() or _HEBREW_LETTER_RE.search(text) is None:
        return text
    return " ".join(seam_parts(text)[::2]).translate(_PLAIN_QUOTES)


# The name of a z/OS system, and what a site with several puts before each z/OS target it reads
# (docs/agent.md#several-zos-systems): `SYSA:OPS.PROCLIB(PAYJOB)`. No data set name, pattern or job id
# holds a colon, so the prefix is told from a name without knowing whether the site has several.
ZOS_SYSTEM = r"[A-Z0-9#$@]{1,8}"
_ON_SYSTEM_RE = re.compile(rf"({ZOS_SYSTEM}):(.+)", re.DOTALL)


def on_system(system: str, target: str) -> str:
    """A target on a system, as every log, ledger and citation names it; the target alone without one."""
    return f"{system}:{target}" if system else target


def split_system(target: str) -> tuple[str, str]:
    """The system and the target of `on_system`; the system is empty where none is named."""
    match = _ON_SYSTEM_RE.fullmatch(target)
    return (match[1], match[2]) if match else ("", target)


# Where several z/OS accounts read one system, the entry of the systems file stands behind it: `SYST as pay`
# (rosetta/zos_systems.py). No target carries it.
AS = " as "
ZOS_ACCOUNT = rf"{ZOS_SYSTEM}(?:{AS}[a-z][a-z0-9-]{{0,15}})?"


def bare(system: str) -> str:
    """The system alone, `SYST` of `SYST as pay`."""
    return system.partition(AS)[0]


def logged_system(system: str) -> dict[str, str]:
    """A system as the fields of a log line, with the connector where several have it."""
    name, _, connector = system.partition(AS)
    return {"system": name} | ({"connector": connector} if connector else {})


# A pattern of data set names (ADR-0012 D2 as amended 2026-12-24): the first qualifier is written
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


# How many DD names of job output a site may list for one z/OS user.
SPOOL_DDS_MAX = 16


def spool_dds(listed: str | Iterable[str]) -> tuple[str, ...]:
    """The DD names that a site lists beside a job's two logs (ADR-0012 D2 as amended 2026-12-26), upper
    case: judged by their syntax alone, and none with a wildcard. `ValueError` for any other list."""
    names = [name.strip().upper() for name in (listed.split(",") if isinstance(listed, str) else listed)]
    found = tuple(dict.fromkeys(name for name in names if name))
    if len(found) > SPOOL_DDS_MAX or not all(re.fullmatch(MVS_MEMBER, name) for name in found):
        raise ValueError(f"the DD names of job output are at most {SPOOL_DDS_MAX}, each 1 to 8 of A-Z 0-9 # $ @, the first no digit")
    return found
