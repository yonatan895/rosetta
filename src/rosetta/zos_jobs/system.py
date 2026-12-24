"""One test system and the one z/OS user of its jobs, as parameter objects (ADR-0027).

Nothing here is global: each system has its own `JobSystem`, and systems that one user logs on to share that
user's one `ServiceUser`, so a refused logon on one stops the logons to all.
"""

from __future__ import annotations

import fcntl
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from rosetta.mcp.bridge import LogonBreaker
from rosetta.zos_jobs.jobstatement import JobStatement
from rosetta.zos_names import MVS_DSN_MAX, MVS_MEMBER, MVS_QUALIFIER

# What stands behind the prefix: a day, a job id and a kind, or the job's number, .D26357.J7K2QHMN.JOB04711.
_NAME_TAIL = len(".D26357.J7K2QHMN.JOB04711")
_DSN_RE = re.compile(rf"{MVS_QUALIFIER}(?:\.{MVS_QUALIFIER})+")
_USER_RE = re.compile(r"[A-Z0-9#$@]{1,8}")
_VOLUME_RE = re.compile(r"[A-Z0-9#$@]{1,6}")
# EBCDIC code pages that hold exactly the characters of ISO 8859-1, the page of the FTP connection. So a
# character is in the source's page when it is in that one.
CODE_PAGES = frozenset({"IBM-1047", "IBM-037", "IBM-500"})
NETWORK_CODE_PAGE = "ISO8859-1"


class UserHeld(Exception):
    """Another process holds this z/OS user."""


class PasswordUnreadable(Exception):
    """The user's password file cannot be read or is empty, so no logon was tried."""


def library_name(text: str) -> str | None:
    """The upper-case data set name `text` states, or None. The only judgement on a library a caller names: whether
    the job may read it is the security product's to say."""
    name = text.strip(" ").upper() if text.isascii() else ""
    return name if len(name) <= MVS_DSN_MAX and _DSN_RE.fullmatch(name) else None


def module_name(text: str) -> str | None:
    name = text.strip(" ").upper() if text.isascii() else ""
    return name if re.fullmatch(MVS_MEMBER, name) else None


class ServiceUser:
    """The z/OS user of the jobs. The process that builds one holds the user until `close` or its own end: a second
    one gets `UserHeld`, so one process has the password and one count of refused logons decides. The count
    is `LogonBreaker`'s: a refused logon, or two in a row without an answer, stops every logon of this user until an
    operator acts. `state_file` keeps it over a restart. The password is read from its file for each logon."""

    def __init__(self, name: str, password_file: Path, state_file: Path) -> None:
        if not _USER_RE.fullmatch(name):
            raise ValueError("the service user must be a z/OS user name in upper case")
        self.name = name
        self._password_file = password_file
        self._held = open(f"{state_file}.held", "w", encoding="ascii")  # noqa: SIM115 - held while the user is
        try:
            fcntl.flock(self._held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._held.close()
            raise UserHeld("another process holds this z/OS user") from exc
        self.logons = LogonBreaker(state_file=state_file)

    def __repr__(self) -> str:
        return f"ServiceUser({self.name})"

    def password(self) -> str:
        try:
            password = self._password_file.read_text(encoding="utf-8").rstrip("\r\n")
        except (OSError, UnicodeDecodeError) as exc:
            raise PasswordUnreadable from exc
        if not password.isprintable() or not password:
            raise PasswordUnreadable
        return password

    def close(self) -> None:
        self._held.close()


@dataclass(frozen=True, slots=True)
class JobSystem:
    """One test system: how to reach it, where the jobs' data sets go, and what fills the fixed templates.

    `job_statement` is the site's own text; `job_name` goes into its first place. `results` says where a job leaves its
    listing and messages: in data sets under the prefix, or on the spool, in the output class of `job_statement`.

    `prefix` is the address the service writes under, not a fence: what the user may read, write or submit is the
    security product's to say. `macro_libraries` is what an assembly gets when its caller names none.
    `volume_hints` says what is known of a volume ("shared with another system"); a source that lands on one is
    reported with it and runs."""

    name: str
    host: str
    user: ServiceUser
    prefix: str
    volume: str
    job_name: str
    job_statement: JobStatement
    results: Literal["data_sets", "spool"] = "data_sets"
    port: int = 21
    transport: Literal["ftps", "plain"] = "ftps"
    plain_ftp_accepted: bool = False
    ca_file: str | None = None
    timeout_s: float = 15.0
    code_page: str = "IBM-1047"
    macro_libraries: tuple[str, ...] = ("SYS1.MACLIB", "SYS1.MODGEN")
    step_libraries: tuple[str, ...] = ()
    volume_hints: Mapping[str, str] = field(default_factory=dict)
    max_kept: int = 20

    def __post_init__(self) -> None:
        if not _DSN_RE.fullmatch(self.prefix) or len(self.prefix) + _NAME_TAIL > MVS_DSN_MAX:
            raise ValueError(f"prefix must be a data set name of two or more qualifiers and at most "
                             f"{MVS_DSN_MAX - _NAME_TAIL} characters")
        if not _VOLUME_RE.fullmatch(self.volume):
            raise ValueError("volume must be a volume serial")
        if not re.fullmatch(MVS_MEMBER, self.job_name):
            raise ValueError("job_name must be a job name in upper case")
        if self.code_page not in CODE_PAGES:
            raise ValueError(f"code_page must be one of: {', '.join(sorted(CODE_PAGES))}")
        if any(library_name(name) != name for name in (*self.macro_libraries, *self.step_libraries)):
            raise ValueError("a library must be a data set name in upper case")
        if self.max_kept < 1:
            raise ValueError("max_kept must be at least 1")
