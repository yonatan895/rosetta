"""What the job service needs from a connection to a z/OS system, and the errors it knows (ADR-0027).

`service.py` and `results.py` talk to this protocol and to nothing below it. The rules that hold with every connection are theirs:
one submit for an order, the kind and the id proven before output is shown or deleted, nothing told as finished without a proof,
the counts and times, the site's own JOB statement. There are two connections: FTP (`session.py`) and z/OSMF (`zosmf_session.py`,
proposed 2026-12-25). What one of them needs and the other may not is marked with its name here; the service passes over it where a
connection has nothing to do. One that is refused a logon or a place in the middle of a call raises `reports.Refused` itself.
"""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from http.client import HTTPException
from typing import Protocol

from rosetta.mcp.backend import DatasetRow, UpstreamError, ZosBackendError
from rosetta.zos_jobs.joblog import JobLog

RECORD_CHARS = 80
SOURCE_LINES_MAX = 3400

# What ends a call on a connection besides the errors below; a refused logon and a failed TLS are `ZosBackendError` too. A reply
# that is not text ends a session as a broken connection does.
LINK_ERRORS = (ZosBackendError, OSError, EOFError, UnicodeDecodeError)


def log(text: str) -> None:
    """A line for the operator. One that cannot be written never costs the caller what it knows of a job."""
    with contextlib.suppress(OSError, ValueError):
        print(f"zos jobs: {text}", file=sys.stderr, flush=True)


class End(StrEnum):
    """How a read of a data set ended."""

    WHOLE = "whole"  # the data set's own end came, and the server confirmed the transfer
    CUT = "cut"  # by us: the reader wanted no more, or the size limit came
    NOT_READ = "not_read"  # the time was over first


class Said(StrEnum):
    """What the system answered when it did not do what it was asked for. No answer at all is no word of it."""

    NOTHING = "nothing"  # nothing of that name is there
    IN_USE = "in_use"  # not for the moment
    NO_SPACE = "no_space"
    NOT_AUTHORIZED = "not_authorized"  # these add up, and can suspend the user
    REFUSED = "refused"  # any other answer: one that is not known counts as this, and never as silence


def silent(exc: BaseException | None) -> bool:
    """Whether a broken line or a time that was over is behind this error, so that no answer came."""
    while exc is not None:
        if isinstance(exc, (OSError, EOFError, UnicodeDecodeError, HTTPException)):
            return True
        exc = exc.__cause__
    return False


class NotDone(UpstreamError):
    """The system answered, and did not do `what`: an operation of `JobConnection`, or "open"."""

    def __init__(self, what: str, said: Said) -> None:
        super().__init__("the system did not do a step")
        self.what, self.said = what, said


class NotSent(Exception):
    """Not one byte of a transfer went out: `reply` is the server's reply code, or None for a broken connection."""

    def __init__(self, reply: str | None) -> None:
        super().__init__("nothing was sent")
        self.reply = reply


class NoSession(Exception):
    """This service has as many sessions open as it may, and none was given back in time. Nothing was tried."""


class NoCatalog(NotSent):
    """The server's refusal of a new data set speaks of a catalog. No manual at hand prints such a reply."""


class NoSpace(Exception):
    """The server stored no data set: no space."""


class NotStored(UpstreamError):
    """The server took the data and answered that it did not store them."""


class ReplyLost(Exception):
    """The job went out and its outcome is not known. `answered`: a final reply came that is no confirmation;
    otherwise none did."""

    def __init__(self, *, answered: bool) -> None:
        super().__init__("the job was not confirmed")
        self.answered = answered


class NotOurs(Exception):
    """The system lists a job of another name under the number."""


class InUse(UpstreamError):
    """The server answers for the moment only, as while a job holds the data set, and the session goes on."""


class DeletionAsked(Exception):
    """z/OSMF: the system took the order to delete a job's output and does it later. Only a look at the job shows that it did."""


@dataclass(frozen=True, slots=True)
class SpoolJob:
    """A job as JES lists it by its number: its status, how it ended as far as the connection knows, and its visible output files by
    DD name. FTP states a code for the job at most and none for a step, so `results.py` reads those in the job's log.
    z/OSMF can state them: `told` holds what the list said of the end, and the log proves the rest."""

    number: str
    status: str
    completion: str | None
    files: Mapping[str, int]
    told: JobLog | None = None
    # The same files by the step that wrote them, the step of its procedure ("" for none) and the DD name: a program cannot write a file of
    # another step.
    by_step: Mapping[tuple[str, str, str], tuple[int, ...]] = field(default_factory=dict)
    whole: bool = True  # False: the job may have files that are not listed here

    @property
    def ended(self) -> bool:
        return self.status == "OUTPUT"


class JobConnection(Protocol):
    """One session of the jobs' user; to open one may end in `NoSession` or a refused logon. Besides what a method states, each may end in one of `LINK_ERRORS`."""

    @property
    def job_text(self) -> str:
        """The character set of a job's text on its way, by a name that a reader and Python know. `submit` can send no other character, so who
        puts a text of others into a job asks this first. A data set can hold the whole code page over every connection."""

    def write(self, name: str, lines: list[str]) -> None:
        """Store a new data set. `NotSent`, `NoCatalog`, `NoSpace` or `NotStored` when it is not there."""

    def read(self, name: str, max_bytes: int) -> list[str]: ...

    def each_line(self, name: str, on_line: Callable[[str], bool], max_bytes: int) -> End:
        """`InUse` while something else holds the data set."""

    def volume_of(self, name: str) -> str | None: ...

    def kept(self) -> Sequence[DatasetRow]:
        """Every data set under the prefix, or an error: never a part of them."""

    def under(self, path: str) -> tuple[Sequence[str], bool]:
        """The data sets under a path, and whether these are all. After a part of them the session is over. FTP: a refused list looks like an empty
        one, and only `said` tells them apart."""

    def delete(self, name: str) -> bool: ...

    def submit(self, lines: list[str]) -> str:
        """Send one job, once, and return its number. `NotSent`: nothing of it is there. `ReplyLost`: it may be."""

    def find(self, name: str, job_id: str, within_s: float = 0.0) -> str | None:
        """z/OSMF: the number of the user's own job of this name whose own JCL names the id. A new job may not be listed at once, so it is
        looked for again for that long. None is "not known", never "not sent"."""

    def named(self, name: str) -> tuple[Sequence[str], bool]:
        """The numbers of the user's own jobs with this name, whether they wait, run or ended, and whether the system says that these are all."""

    def spool_job(self, number: str, name: str) -> SpoolJob | None:
        """The user's own job under a number, or None where it is not visible. `NotOurs` when it has another name."""

    def each_spool_line(self, job: SpoolJob, ddname: str, on_line: Callable[[str], bool], max_bytes: int) -> End: ...

    def delete_output(self, job: SpoolJob) -> bool:
        """Never for a job that has not ended. True: it is gone. `DeletionAsked`: that is not known yet."""

    @property
    def jobs_refused(self) -> bool:
        """FTP: z/OS refused a command on a job here, so this session asks for no other job, and each reads as one that is not there."""

    def said(self, exc: BaseException | None = None) -> Said | None:
        """What the system answered to the last request, after an operation that raised this or came back with None, False or an empty list. None
        where no answer came, or a good one."""

    def back_to_data_sets(self) -> None:
        """FTP: leave the mode in which every read of a data set would submit it."""

    @property
    def usable(self) -> bool:
        """FTP: a session whose mode is not known reads nothing more."""

    def close(self) -> None: ...
