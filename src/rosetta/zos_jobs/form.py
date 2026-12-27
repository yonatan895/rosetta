"""What the settings of one system's jobs must look like (ADR-0027): the one set of rules for the service and for the deploy.

Standard library only, nothing of the package and Python 3.9: the deploy loads this file on the operator's host. Form only. Whether a library may be read
or a data set written is the security product's to say.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence

# The names of rosetta/zos_names.py, written again for the deploy; a test pins them.
MVS_QUALIFIER = r"[A-Z#$@][A-Z0-9#$@-]{0,7}"
MVS_MEMBER = r"[A-Z#$@][A-Z0-9#$@]{0,7}"
MVS_DSN_MAX = 44
# What stands behind the prefix: a day, a job id and a kind, or the job's number, .D26357.J7KAQHMN.JOB04711.
_NAME_TAIL = len(".D26357.J7KAQHMN.JOB04711")
PREFIX_MAX = MVS_DSN_MAX - _NAME_TAIL
# Of the runs of programs that a model wrote (ADR-0028): a run's id, and a name of the program's own choice.
RUNS_PREFIX_MAX = MVS_DSN_MAX - len(".J7K2QHMN.A2345678")
_DSN_RE = re.compile(rf"{MVS_QUALIFIER}(?:\.{MVS_QUALIFIER})+")
_VOLUME_RE = re.compile(r"[A-Z0-9#$@]{1,6}")
# The rest of a job's name is the end of its id, so that no two jobs have one name and wait for each other.
_JOB_PREFIX_RE = re.compile(r"[A-Z#$@][A-Z0-9#$@]{0,3}")
# EBCDIC code pages that hold exactly the characters of ISO 8859-1, the page of the FTP connection. So a
# character is in the source's page when it is in that one.
CODE_PAGES = frozenset({"IBM-1047", "IBM-037", "IBM-500"})
RESULTS = ("data_sets", "spool")
# How many jobs are kept at once where the site sets no number. In data sets one job holds up to 56 tracks of the work volume
# for its day, 20 jobs about 75 cylinders. On the spool it holds 7 tracks there, and its output is what LINES= lets it be.
KEPT_DEFAULT = {"data_sets": 20, "spool": 60}
KEPT_MAX = 200
DUMP_LIBRARIES_MAX = 20
# Our languages of the programs that a model writes (ADR-0028), each with the `results` by which the end of such a program can be proven.
# `rosetta/coding_loop/languages/` has a module or a file for each. One that a site describes itself can be proven by both.
LANGUAGES = {"rexx": ("data_sets", "spool"), "hlasm": ("data_sets", "spool"), "jcl": ("spool",), "clist": ("data_sets", "spool"),
             "cobol": ("data_sets", "spool"), "java": ("data_sets", "spool"), "c": ("data_sets", "spool")}
# The settings that one of them needs besides, with its name. Each is a path in z/OS UNIX, short enough for a line of a job.
PATHS = {"java_sdk": "java", "java_directory": "java"}
UNIX_PATH = r"/[A-Za-z0-9._/-]{1,59}"
# Of these programs: for each user, and in days.
TASKS_A_DAY_MAX = 1000
KEEP_DAYS_MAX = 3650
_SYSNAME_RE = re.compile(r"[A-Z0-9#$@]{1,8}")


class FormError(ValueError):
    """A setting that cannot be used. `field` is its name."""

    def __init__(self, field: str, text: str) -> None:
        super().__init__(f"{field} {text}")
        self.field = field
        self.text = text


def library_name(text: str) -> str | None:
    """The upper-case data set name `text` states, or None. The only judgement on a library a caller names: whether
    the job may read it is the security product's to say."""
    name = text.strip(" ").upper() if text.isascii() else ""
    return name if len(name) <= MVS_DSN_MAX and _DSN_RE.fullmatch(name) else None


def module_name(text: str) -> str | None:
    name = text.strip(" ").upper() if text.isascii() else ""
    return name if re.fullmatch(MVS_MEMBER, name) else None


def check_dumps(*, miglib: Sequence[str], parmlib: Sequence[str]) -> None:
    """The same for the libraries that IPCS takes from the system that wrote the dumps (ADR-0032)."""
    for field, names in (("miglib", miglib), ("parmlib", parmlib)):
        if len(names) > DUMP_LIBRARIES_MAX:
            raise FormError(field, f"may hold at most {DUMP_LIBRARIES_MAX} data set names")
        if any(library_name(name) != name for name in names):
            raise FormError(field, "must hold data set names in upper case")


def check_programs(*, prefix: str, sysname: str, languages: Sequence[str], results: str, tasks_a_day: int, keep_days: int,
                   described: Iterable[str] = (), paths: Mapping[str, str] | None = None) -> None:
    """The same for the programs that a model writes and this system runs (ADR-0028). `results` is that of its jobs, `described` are the
    languages that come with their descriptions, and `paths` has those of `PATHS` that are set."""
    known, paths = {**dict.fromkeys(described, RESULTS), **LANGUAGES}, paths or {}
    if not _DSN_RE.fullmatch(prefix) or len(prefix) > RUNS_PREFIX_MAX:
        raise FormError("prefix", f"must be a data set name of two or more qualifiers and at most {RUNS_PREFIX_MAX} characters")
    if not _SYSNAME_RE.fullmatch(sysname):
        raise FormError("sysname", "must be the system's own name, 1 to 8 characters in upper case")
    if not languages or len(set(languages)) != len(languages) or not known.keys() >= set(languages):
        raise FormError("languages", f"must be a list with one or more of: {', '.join({**LANGUAGES, **known})}")
    for name in languages:
        if results not in known[name]:
            raise FormError("languages", f"cannot hold {name} here: programs in it need results: {' or '.join(known[name])}")
    for field, name in PATHS.items():
        if (name in languages or field in paths) and not re.fullmatch(UNIX_PATH, paths.get(field, "")):
            raise FormError(field, "must be a path in z/OS UNIX that begins with / and has at most 60 characters: letters, digits and . _ - /. "
                                   f"Programs in {name} need it")
    for field, value, most in (("tasks_a_day", tasks_a_day, TASKS_A_DAY_MAX), ("keep_days", keep_days, KEEP_DAYS_MAX)):
        if not 1 <= value <= most:
            raise FormError(field, f"must be a number from 1 to {most}")


def check(*, prefix: str, volume: str, job_prefix: str, code_page: str, results: str, macro_libraries: Sequence[str],
          step_libraries: Sequence[str], max_kept: int) -> None:
    """Raise `FormError` for the first setting that cannot be used."""
    if not _DSN_RE.fullmatch(prefix) or len(prefix) > PREFIX_MAX:
        raise FormError("prefix", f"must be a data set name of two or more qualifiers and at most {PREFIX_MAX} characters")
    if not _VOLUME_RE.fullmatch(volume):
        raise FormError("volume", "must be a volume serial")
    if not _JOB_PREFIX_RE.fullmatch(job_prefix):
        raise FormError("job_prefix", "must be the first one to four characters of a job name, in upper case")
    if code_page not in CODE_PAGES:
        raise FormError("code_page", f"must be one of: {', '.join(sorted(CODE_PAGES))}")
    if results not in RESULTS:
        raise FormError("results", f"must be one of: {', '.join(RESULTS)}")
    for field, names in (("macro_libraries", macro_libraries), ("step_libraries", step_libraries)):
        if any(library_name(name) != name for name in names):
            raise FormError(field, "must hold data set names in upper case")
    if not 1 <= max_kept <= KEPT_MAX:
        raise FormError("max_kept", f"must be a number from 1 to {KEPT_MAX}")
