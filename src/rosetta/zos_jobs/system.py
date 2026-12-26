"""One test system and the one z/OS user of its jobs, as parameter objects (ADR-0027).

Nothing here is global: each system has its own `JobSystem`, and systems that one user logs on to share that
user's one `ServiceUser`, so a refused logon on one stops the logons to all.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from rosetta.mcp.bridge import LogonBreaker, SessionCap
from rosetta.zos_jobs import form
from rosetta.zos_jobs.jobstatement import JobStatement

_USER_RE = re.compile(r"[A-Z0-9#$@]{1,8}")
NETWORK_CODE_PAGE = "ISO8859-1"


@dataclass(frozen=True)
class ServiceUser:
    """The z/OS user of the jobs, as the one process that holds the password has it. `logons` is that process's own count: a
    refused logon, or two in a row without an answer, stops every logon of this user, for a read too, until an operator acts."""

    name: str
    password: str = field(repr=False)
    logons: LogonBreaker = field(repr=False)

    def __post_init__(self) -> None:
        if not _USER_RE.fullmatch(self.name):
            raise ValueError("the service user must be a z/OS user name in upper case")


@dataclass(frozen=True, slots=True)
class DumpSettings:
    """Where IPCS finds its programs and its parameters, if not where this system has its own (ADR-0032): copies of SYS1.MIGLIB and
    SYS1.PARMLIB of the system that wrote the dumps, the one to search first in front."""

    miglib: tuple[str, ...] = ()
    parmlib: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        form.check_dumps(miglib=self.miglib, parmlib=self.parmlib)


@dataclass(frozen=True, slots=True)
class JobSystem:
    """One test system: how to reach it, where the jobs' data sets go, and what fills the fixed templates.

    `job_statement` is the site's own text. A job's name goes into its first place: `job_prefix` and the end of the job's id, so
    that no two jobs have one name and wait for each other. `results` says where a job leaves its listing and
    messages: in data sets under the prefix, or on the spool, in the output class of `job_statement`.

    `prefix` is the address the service writes under, not a fence: what the user may read, write or submit is the
    security product's to say. `macro_libraries` is what an assembly gets when its caller names none.
    `volume_hints` says what is known of a volume ("shared with another system"); a source that lands on one is
    reported with it and runs."""

    name: str
    host: str
    user: ServiceUser
    prefix: str
    volume: str
    job_prefix: str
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
    max_kept: int = form.KEPT_DEFAULT["data_sets"]
    sessions: SessionCap | None = None  # the process's limit of sessions, where it has one
    dumps: DumpSettings | None = None  # None: no job reads a dump here

    def __post_init__(self) -> None:
        form.check(prefix=self.prefix, volume=self.volume, job_prefix=self.job_prefix, code_page=self.code_page, results=self.results,
                   macro_libraries=self.macro_libraries, step_libraries=self.step_libraries, max_kept=self.max_kept)

    def job_name(self, job_id: str) -> str:
        return self.job_prefix + job_id[len(self.job_prefix) - 8:]
