"""Typed read-only z/OS backend protocol, records, errors and selector (ADR-0003, ADR-0012).

All bridge policy — closed tool allowlists, exact dataset/library and JES prefix/DD
allowlists, target grammar validation, attribute guards, byte caps, spool head+tail
windowing, control/bidi stripping, secret and open-PEM redaction, untrusted framing,
logon-failure breaking, stable client error codes, and MCP dispatch — lives strictly
above ``ZosBackend``.

No backend method mutates z/OS state, submits jobs, runs TSO commands, or issues MVS
console commands. Adding a new backend transport is one new class implementing
``ZosBackend`` without changing policy, screening, redaction, framing or MCP dispatch.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final, Literal, Protocol, runtime_checkable

ZOS_BACKEND_ENV: Final = "MCP_ZOS_BACKEND"
DEFAULT_ZOS_BACKEND: Final = "ftp"
ZOSMF: Final = "zosmf"
SUPPORTED_ZOS_BACKENDS: Final[tuple[str, ...]] = ("ftp", ZOSMF)

# Why a list was not read to its end, and every word a cut list can state: its reader (the agent's
# `source_result`) knows each, and one word more fails there first (tests/test_cross_process_contracts.py).
type StopWord = Literal["line_cap", "time_cap"]
type CutWord = Literal["line_cap", "time_cap", "byte_cap", "row_cap", "not_judged", "dot_names"]
ListingForm = Literal["statistics", "load", "names", "unrecognized", "empty"]
Location = Literal["online", "not_online", "unknown"]


class ZosBackendError(Exception):
    """Base error raised by a read-only ``ZosBackend`` implementation."""

    # The source refused the name that was asked for, or has none of it: one reply says both. Counted
    # by `bridge.send_unlisted`, whatever code and text the caller gets.
    name_refused: bool = False


class SourceNotFound(ZosBackendError):
    """The source answered that the name, job, or spool file does not exist or may not be read."""

    name_refused = True


class NotCataloged(SourceNotFound):
    """A search of the catalog showed no such data set. A user who may not search that catalog, or from whom
    names are hidden, is told the same, so it proves no absence."""


class JobNotListed(SourceNotFound):
    """JES gave its list of jobs, made with the filters that were asked for, and no job of this number
    is in it. A refusal (550) is the plain ``SourceNotFound``."""


class FileNotListed(SourceNotFound):
    """JES listed the job and all of its files, and the one asked for is not among them. Nothing was
    refused, so it is no refused name."""

    name_refused = False


class LogonFailed(ZosBackendError):
    """Backend authentication failed (never retried; trips the logon-failure breaker)."""


class TlsError(ZosBackendError):
    """Backend TLS handshake or certificate/hostname verification failed (no fallback)."""


class JesUnavailable(ZosBackendError):
    """The JES query interface is unavailable or refused the request."""


class JobFiltersNotSet(JesUnavailable):
    """The job list was not made with the filters that were asked for, so it proves no absence."""

    def __init__(self, message: str, *, name_refused: bool = False) -> None:
        super().__init__(message)
        self.name_refused = name_refused


# A note on the exception of a logon that ended with a reply that is not text, or with none after its
# password went out: the security product may have counted it (`bridge.LogonBreaker`).
LOGON_MAY_COUNT = "the security product may have counted this logon"


class Timeout(ZosBackendError, TimeoutError):
    """A backend connection or read timed out."""


class UpstreamError(ZosBackendError):
    """Any other backend transport or protocol failure."""


@dataclass(frozen=True, slots=True)
class MemberRow:
    """One member as the source states it: ``changed`` is ``YYYY/MM/DD HH:MM`` or None (no
    statistics), ``lines`` the current line count where the source keeps one."""

    name: str
    changed: str | None = None
    lines: int | None = None
    alias_of: str | None = None  # of a load library: the program that this is another name of


@dataclass(frozen=True, slots=True)
class MemberListing:
    form: ListingForm
    rows: tuple[MemberRow, ...]
    lines_read: int
    left_out: int  # lines that could not be read as a member row
    stopped: bool  # the line ceiling was reached and the rest was not read


@dataclass(frozen=True, slots=True)
class DatasetAttributes:
    """A data set's directory entry; None where the source gave nothing readable."""

    location: Location
    recfm: str | None = None
    lrecl: int | None = None
    blksize: int | None = None
    dsorg: str | None = None


@dataclass(frozen=True, slots=True)
class DatasetRow:
    """One name of a data set list, with what its row says of the data set."""

    name: str
    entry: DatasetAttributes


@dataclass(frozen=True, slots=True)
class DatasetListing:
    rows: tuple[DatasetRow, ...]
    lines_read: int
    left_out: int  # lines that could not be read as a data set
    stopped: StopWord | None  # the rest was not read


type FileKind = Literal["file", "directory", "link", "pipe", "device", "socket", "other"]
# By the first letter of a mode such as drwxr-xr-x, which both connections give; any other one is "other".
FILE_KINDS: Final[Mapping[str, FileKind]] = {
    "-": "file", "d": "directory", "l": "link", "p": "pipe", "b": "device", "c": "device", "s": "socket"}


@dataclass(frozen=True, slots=True)
class FileRow:
    """One entry of a z/OS UNIX directory as the source states it: ``changed`` in the source's own form, without
    the year where it gives none; ``target`` where a link leads."""

    name: str
    kind: FileKind
    size: int | None = None  # bytes, of a file alone
    changed: str | None = None
    target: str = ""


@dataclass(frozen=True, slots=True)
class PathListing:
    """What a path leads to: ``link`` only where a link could not be followed. The rest is of a directory."""

    kind: FileKind
    rows: tuple[FileRow, ...] = ()
    lines_read: int = 0
    left_out: int = 0  # lines that could not be read as an entry
    stopped: StopWord | None = None  # the rest was not read
    dot_names_shown: bool = True  # False: the server may leave out names that begin with a dot


UNKNOWN_ENTRY = DatasetAttributes(location="unknown")
EMPTY_LISTING = MemberListing(form="empty", rows=(), lines_read=0, left_out=0, stopped=False)


@dataclass(frozen=True, slots=True)
class ByteRead:
    """Capped raw byte payload returned by a head-only text read."""

    data: bytes
    truncated: bool


@dataclass(frozen=True, slots=True)
class JobRecord:
    """One row of the job list. `completion` is one of the known forms, or with
    `completion_as_listed` what the row says there, in safe characters; with `class_unclear` its
    first word may be the job's class. `batch` is False for a started task, a TSO session or a job
    group."""

    name: str
    job_id: str
    owner: str
    status: str
    completion: str | None = None
    completion_as_listed: bool = False
    class_unclear: bool = False
    batch: bool = True


@dataclass(frozen=True, slots=True)
class JobListing:
    """What a job list left out beside its rows: the lines that could not be read as a job, and
    whether the server said that its own limit cut the list. With `filters_not_set` (JESOWNER, ...) a
    row that fits is a job, and a missing row is no absence."""

    unread_lines: int = 0
    server_limit: bool = False
    filters_not_set: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SpoolFileInfo:
    """One spool file belonging to a job, from metadata read before any content transfer."""

    spool_id: int
    ddname: str
    byte_count: int | None = None  # as z/OS lists it: over FTP it may count records
    step: str = ""  # that wrote it, and which step of its procedure; "" for none
    procstep: str = ""


@dataclass(frozen=True, slots=True)
class JobDetail:
    """Exact job identity and spool DD table returned before any spool content read."""

    job: JobRecord
    spool_files: tuple[SpoolFileInfo, ...]
    # The server said that its own limit cut this listing, or a row of it could not be read: a file
    # that is not among `spool_files` may be there.
    server_limit: bool = False


@dataclass(frozen=True, slots=True)
class SpoolReadResult:
    """Outcome of a streamed spool read. `ended` is None when the answer did not prove where it ends."""

    complete: bool
    ended: StreamEnd | None = None


# How a streamed data set ended: sent to its end, stopped by the receiver, or past its deadline.
type StreamEnd = Literal["complete", "stopped", "deadline"]


class DirectoryBackend(Protocol):
    """Read-only directory reads of the one z/OS system behind the bridge. Names arrive
    validated and canonical (upper case, no quotes); the prefix is None or 1 to 8 member
    characters. With ``until``, on the clock of the session, a list over the limit of lines is taken to its end, but
    not longer, so that the session goes on. Raise ``SourceNotFound`` for a missing or unreadable name; any other
    exception is mapped to a stable code above."""

    def list_members(self, library: str, prefix: str | None, *, until: float | None = None) -> MemberListing: ...

    def describe_dataset(self, name: str) -> DatasetAttributes: ...

    def list_datasets(self, pattern: str) -> DatasetListing:
        """The cataloged names of one `zos_names.dataset_pattern`. It opens, recalls and mounts
        no data set."""
        ...


@runtime_checkable
class ZosBackend(Protocol):
    """Typed, strictly read-only z/OS backend protocol behind the shared bridge policy layer.

    Covers every closed-allowlist read operation (``dataset_read``, ``job_status``,
    ``jes_spool_read``, ``member_list``, ``dataset_list``, ``dataset_lines``, ``uss_read``, ``uss_list``,
    ``describe_dataset``). Names and identifiers arrive validated and canonicalized.
    Implementations raise only ``ZosBackendError`` subclasses.
    """

    def describe_dataset(self, name: str) -> DatasetAttributes: ...

    def list_members(self, library: str, prefix: str | None, *, until: float | None = None) -> MemberListing: ...

    def list_datasets(self, pattern: str) -> DatasetListing: ...

    def read_dataset(
        self, dataset: str, member: str | None, *, max_bytes: int
    ) -> ByteRead: ...

    def list_path(self, path: str, *, most: int) -> PathListing:
        """What an absolute path of z/OS UNIX leads to, links followed, and at most ``most`` entries when that is a
        directory. It opens no file: a read of a pipe would take its data out of it."""
        ...

    def list_jobs(
        self,
        *,
        job_name: str | None = None,
        owner: str | None = None,
        job_id: str | None = None,
        on_job: Callable[[JobRecord], bool],
    ) -> JobListing: ...

    def describe_job(self, job_id: str) -> JobDetail: ...

    def stream_spool(
        self,
        job_id: str,
        spool_id: str,
        on_chunk: Callable[[bytes], bool],
        *,
        deadline: float | None = None,
        timeout_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> SpoolReadResult: ...

    def stream_dataset(
        self,
        dataset: str,
        member: str | None,
        on_chunk: Callable[[bytes], bool],
        *,
        deadline: float,
        timeout_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
        binary: bool = False,
    ) -> StreamEnd:
        """Send a data set's text from its start into ``on_chunk`` until it ends, ``on_chunk`` returns
        False or ``deadline`` passes. After the last two the session is over. ``binary``: its bytes as they
        are, for the program reader alone (ADR-0030)."""
        ...

    def stream_file(
        self,
        path: str,
        on_chunk: Callable[[bytes], bool],
        *,
        deadline: float,
        timeout_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> StreamEnd:
        """The bytes of one z/OS UNIX file as they are, sent as ``stream_dataset`` sends them, for the reader
        of Java classes (ADR-0031) and for ``uss_read`` (ADR-0035)."""
        ...

    def stopped(self, what: Literal["LIST", "RETR"]) -> bool:
        """Whether this session sends z/OS no further list, or no further read of a data set, since z/OS said "not authorized"
        to one. What is asked for then gets that same answer, which says nothing of its name."""
        ...

    def close(self) -> None:
        """End the session. When it returns, the transport's connection is closed, whatever the
        server answered (or did not); a second call does nothing. Never raises."""
        ...


def parse_zos_backend(raw: str | None) -> str:
    """Validate ``MCP_ZOS_BACKEND``; unset or blank defaults to ``'ftp'``, unknown values
    fail closed."""
    value = DEFAULT_ZOS_BACKEND if raw is None or not raw.strip() else raw.strip().lower()
    if value not in SUPPORTED_ZOS_BACKENDS:
        raise ValueError(
            f"{ZOS_BACKEND_ENV} must be one of: {', '.join(SUPPORTED_ZOS_BACKENDS)}"
        )
    return value
