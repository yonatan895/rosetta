"""FTP/FTPS ``ZosBackend`` implementation for the read-only z/OS MCP bridge (ADR-0003, ADR-0012).

All ``ftplib`` wire logic lives in this module: verified ``AUTH TLS`` + ``PROT P`` or
owner-accepted plain FTP, explicit passive mode (``set_pasv(True)``), ``TYPE A`` text
transfers (``TYPE I`` for the program reader, ADR-0030, and for z/OS UNIX files, ADR-0031 and ADR-0035), ``SITE NOTRAILINGBLANKS`` and
``SITE SBSENDEOL=CRLF`` pins, ``SITE FILETYPE=JES`` queries, quoted ``name_forms``
probing, and ``FtpDirectory``. Credentials never enter error strings, logs or results.
"""

from __future__ import annotations

import contextlib
import ftplib
import re
import socket
import ssl
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Literal, NamedTuple, Self

from opentelemetry import trace

from rosetta import call_parts
from rosetta.mcp.backend import (
    EMPTY_LISTING,
    LOGON_MAY_COUNT,
    UNKNOWN_ENTRY,
    ByteRead,
    DatasetAttributes,
    DatasetListing,
    JesUnavailable,
    JobDetail,
    JobFiltersNotSet,
    JobListing,
    JobNotListed,
    JobRecord,
    LogonFailed,
    MemberListing,
    NotCataloged,
    PathListing,
    SourceNotFound,
    SpoolFileInfo,
    SpoolReadResult,
    StopWord,
    StreamEnd,
    Timeout,
    TlsError,
    UpstreamError,
    ZosBackendError,
)
from rosetta.mcp.bridge import (
    SPOOL_STREAM_DEFAULT_S,
    TAIL_LOOKBEHIND_BYTES,
    FTPConfig,
    LogonBreaker,
    _OpenKey,
    _spool_budget,
    _SpoolCapture,
    current_call_deadline,
)
from rosetta.mcp.directory import (
    DESCRIBE_MAX_LINES,
    LISTING_MAX_LINES,
    linked_path,
    parse_dataset_entry,
    parse_dataset_listing,
    parse_member_listing,
    parse_path_listing,
)
from rosetta.mcp.name_forms import FormRefused, NameForms, NameFormUse, transfer_opened
from rosetta.zos_names import batch_job_number, other_job_id, same_batch_job

# SITE pins before every text read (one operand per SITE): strip fixed-record trailing
# blanks, pin CRLF record ends (the spool window cuts on them). Unverified on site: D8.
TEXT_FORMAT_SITES: tuple[str, ...] = ("NOTRAILINGBLANKS", "SBSENDEOL=CRLF")
# SITE settings before a data set list (ADR-0012 D2 as amended 2026-12-24): recall no migrated data
# set, mount no volume, and list whole names, not the next qualifier only. All must be confirmed.
NO_RECALL_SITES: tuple[str, ...] = ("NOAUTORECALL", "NOAUTOMOUNT")
DATASET_LIST_SITES: tuple[str, ...] = (*NO_RECALL_SITES, "DATASETMODE")
# Bytes a list may hold for each line it may have: a row is about 100 characters.
LIST_LINE_BYTES = 256
# How many paths one look at a z/OS UNIX path may ask for, each where the link before it leads.
LINKS_MAX = 5

_RECV_CHUNK = 8192
# How long the end of a session waits for the reply to QUIT, and a read cut at a cap for the reply to
# ABOR, however long the FTP waits are. Neither reply says anything the call uses and a server answers
# in one round trip; a second also covers a lost packet sent again. Then the connection is closed,
# which ends the session for the server too.
QUIT_WAIT_S = 1.0
_JES_IDENT_RE = re.compile(r"^[A-Z#$@][A-Z0-9#$@]{0,7}$")
# What stands after a job row's class (ADR-0012 D2): a return code or an abend code, a fixed word,
# the step an active job is in, and the count of its files. Anything else is shown as listed.
_COMPLETION_CODE_RE = re.compile(r"RC=[0-9]{1,5}|ABEND=[SU]?[0-9A-F]{3,4}")
_COMPLETION_TEXTS = frozenset({"JCL ERROR", "SYS FAIL", "-DUP-", "-HELD-"})
_COMPLETION_WORDS = frozenset({"RC", "CC", "ABEND", "JCL", "SYS", "SEC", "CONV", "CANCELED", "CANCELLED"})
_ACTIVE_STEP_RE = re.compile(r"STEP=\s*\S*\s+PROC=\s*\S*\s+CPUT=\s*\S*\s+ELAPT=\s*\S*")
_SPOOL_COUNT_RE = re.compile(r"\b[0-9]+ +SPOOL +FILES?\b", re.IGNORECASE)
_JOB_CLASS_RE = re.compile(r"[A-Z0-9#$@]{1,8}")
_UNFINISHED_STATUSES = frozenset({"INPUT", "HELD", "ACTIVE"})
_JOB_STATUSES = _UNFINISHED_STATUSES | {"OUTPUT"}
# The class starts seven or eight characters after the status does, by the server's layout; what
# starts further on is no class.
_CLASS_COLUMN_LAST = 8
_UNSAFE_COMPLETION_RE = re.compile(r"[^A-Z0-9 =.,:()/+*_#$@-]")
COMPLETION_MAX = 40
# The server's own limit on the entries of one list, said beside the rows or in the final reply.
_SERVER_LIMIT_RE = re.compile(r"\bJESENTRYLIMIT\s+of\s+[0-9]+\s+reached\b", re.IGNORECASE)
# The whole reply to a SITE command that was carried out. z/OS refuses a job filter with code 200
# too ("User x is not authorized to filter on JESOWNER, JESOWNER remains x"), so any other text, in
# any language, confirms nothing (IP User's Guide, "JES security").
_SITE_ACCEPTED_RE = re.compile(r"200 site command was accepted\.?", re.IGNORECASE)
# How the FTP server of z/OS words an access that its own check refuses: with 550 for a name, with 200
# for a job filter. What is not there has other words (IP and SNA Codes, FTPD reply codes; IP User's
# Guide, "JES security"), and so has an open that fails after that check (abend 913).
_NOT_AUTHORIZED = "not authorized"
# The filters a list was made with, as the replies to LIST name them: "125 List started OK for
# JESJOBNAME=x, JESSTATUS=x and JESOWNER=x", "250 No tasks found for JESJOBName=x, ...".
_JOB_FILTER_RE = re.compile(r"\b(JESOWNER|JESJOBNAME|JESSTATUS)\s*=\s*([^\s,]+)", re.IGNORECASE)
_LEVEL2_HEADER = ("JOBNAME", "JOBID", "OWNER", "STATUS", "CLASS")
# A row of a job's files: the id, the step and the step of its procedure that wrote the file, the class, the DD name, a count.
# The manual prints two tables (IP User's Guide, "JES examples") and does not say which JES has which: one counts bytes; the
# other counts records, names no step for the system's messages and has a last column for a comment. Both are read by their
# columns, because a step can be blank, and a row in other columns by its words.
_SPOOL_DD = r"\S +(?P<dd>[A-Z#$@][A-Z0-9#$@]{0,7})"
_SPOOL_ROW_RE = re.compile(rf"\s*(?P<id>[0-9]+) (?P<step>.{{8}}) (?P<within>.{{8}}) {_SPOOL_DD}(?: +(?P<size>[0-9]+)(?: .*)?)?\s*")
_SPOOL_WORDS_RE = re.compile(rf"\s*(?P<id>[0-9]+)(?: +(?P<step>\S+)(?: +(?P<within>\S+))??)?? +{_SPOOL_DD}(?: +(?P<size>[0-9]+))?\s*")

# The server's reply when no member matches the pattern. Read only on the member listing,
# after the entry showed the library on disk, and only in this exact form; any other 550
# stays "not found" (absent and not permitted look alike).
_NO_MEMBERS_REPLY = re.compile(r"550 no members found\.?", re.IGNORECASE)
# The same for a list of data sets, by one whole name or by a pattern: the search of the catalog showed none.
_NO_DATA_SETS_REPLY = re.compile(r"550 no data sets found\.?", re.IGNORECASE)
# A server that goes ends a command with these words, whatever the number (IP and SNA Codes, FTPD reply codes).
_SHUTS_DOWN_RE = re.compile(r"\bserver shutdown in progress", re.IGNORECASE)

_ABSENT = object()


class _LineCeiling(Exception):
    pass


class _NoMembers(Exception):
    pass


class _StopListing(Exception):
    pass


class _NothingListed(Exception):
    """The one reply to a LIST that opened no data connection."""


def _is_530_error(exc: Exception) -> bool:
    return isinstance(exc, ftplib.error_perm) and str(exc).strip().startswith("530")


def _logon_refused(exc: Exception) -> bool:
    """A reply to `USER`, `PASS` or `ACCT` other than success, one with an unknown code or none
    included. Only 421 says the service itself is not available; every other one, 530 for an
    address the site does not permit included, may be the security product refusing this user."""
    return isinstance(exc, ftplib.Error) and not str(exc).startswith("421")


def _of_a_name(exc: BaseException) -> bool:
    """A 550, which says that a name is not there or not for this user. A server that shuts down ends a command with the same
    number, and then nothing is known of what was asked for."""
    reply = str(exc).strip()
    return isinstance(exc, ftplib.error_perm) and reply.startswith("550") and not _SHUTS_DOWN_RE.search(reply)


def translate_ftp_error(exc: Exception) -> ZosBackendError:
    """Map an ``ftplib`` / socket / TLS exception to a typed ``ZosBackendError`` without
    leaking upstream replies or credentials."""
    if isinstance(exc, ZosBackendError):
        return exc
    if _is_530_error(exc):
        return LogonFailed("FTP logon failed")
    if isinstance(exc, ssl.SSLError):
        return TlsError("FTPS server verification failed")
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return Timeout("FTP operation timed out")
    if _of_a_name(exc):
        return SourceNotFound("no such dataset, member, path, job, or spool file")
    return UpstreamError("FTP request failed")


def name_refused(exc: BaseException) -> bool:
    """A permanent reply that may be about the name: a missing or refused name (550, here
    ``SourceNotFound``) or any other 5xx outside the 53x family (logon, account and security
    states: 530, 532, 534, 535, ...). A server that cannot parse a name form answers with such
    a reply (a 501), as one that has no such name does. A transient reply, the reply of a server
    that shuts down, a timeout, a socket or TLS failure is never one."""
    if isinstance(exc, SourceNotFound):
        return True
    return isinstance(exc, ftplib.error_perm) and not str(exc).strip().startswith("53") and not _SHUTS_DOWN_RE.search(str(exc))


def name_missing(exc: BaseException) -> bool:
    """A refusal that reads as ``not_found`` (550): the answer ``auto`` gives when every
    known form was refused and one of them was refused this way."""
    return isinstance(exc, SourceNotFound) or _of_a_name(exc)


class NameCommand:
    """The one name-carrying command (a RETR or LIST) of a ``NameForm.send`` attempt. Leaving
    with a permanent refusal (``name_refused``) of that command itself, before its transfer
    opened, raises ``FormRefused``, the only reply on which ``auto`` tries another form.
    Anything else leaves unchanged: a refusal of a command the session sent before it (TYPE,
    PASV, EPSV, SITE), a final reply after the transfer opened or data arrived, a 53x reply,
    a transient reply, a socket or TLS failure. To know which command was sent last, the
    session's own ``sendcmd``, ``transfercmd`` and (ftplib) ``putcmd`` are watched while the
    block runs and restored after; a test double whose ``retrlines`` is the command itself
    counts its own failure as the command's."""

    _WATCHED = ("sendcmd", "putcmd", "transfercmd")

    def __init__(self, ftp: Any, command: str) -> None:
        self._ftp = ftp
        self._command = command
        self._last: str | None = None
        self._opened = False
        self._saved: dict[str, object] = {}

    def data(self) -> None:
        """Data of the transfer arrived: a later reply is no refusal of the name."""
        self._opened = True

    def __enter__(self) -> Self:
        instance = vars(self._ftp)
        for name in self._WATCHED:
            original = getattr(self._ftp, name, None)
            if original is not None:
                self._saved[name] = instance.get(name, _ABSENT)
                instance[name] = self._watch(name, original)
        return self

    def _watch(self, name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        def watched(*args: Any, **kwargs: Any) -> Any:
            if args:
                self._last = str(args[0])
            result = original(*args, **kwargs)
            if name == "transfercmd":
                self._opened = True
                if self._last == self._command:
                    transfer_opened()  # the server accepted the name (name_forms.py)
            return result

        return watched

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        instance = vars(self._ftp)
        for name, before in self._saved.items():
            if before is _ABSENT:
                instance.pop(name, None)
            else:
                instance[name] = before
        if (
            exc is not None
            and not self._opened
            and self._last in (None, self._command)
            and name_refused(exc)
        ):
            raise FormRefused(exc) from None


class FtpDirectory:
    """The FTP directory implementation: one ``LIST`` in the default (MVS) file type per read,
    on an exact quoted name or on the library with the one pattern this class writes; no CWD and no
    other verb. Only ``list_datasets``, and the second look of ``describe_dataset``, send SITE settings before it. On the member listing the exact "no members found" reply is an
    empty listing; any other 550 is ``SourceNotFound``; other replies propagate. Names are
    written through ``forms`` (a fixed form: one LIST; ``auto``: see name_forms.py). The entry
    LIST learns a data set form only from a reply that names the exact data set; the member
    LIST learns a member form only from a listing it can read; "no members found" learns
    nothing and tries no other."""

    def __init__(self, ftp: Any, *, forms: NameForms, use: NameFormUse | None = None,
                 max_lines: int = LISTING_MAX_LINES, max_s: float = SPOOL_STREAM_DEFAULT_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._ftp = ftp
        self._max_lines = max_lines
        self._max_s = max_s
        self._clock = clock
        self._forms = forms
        self._use = use

    def list_members(self, library: str, prefix: str | None, *, until: float | None = None) -> MemberListing:
        pattern = f"{prefix}*" if prefix else "*"

        def send(name: str) -> MemberListing:
            command = f"LIST {name}"
            with NameCommand(self._ftp, command) as watch:
                lines, stopped = self._list(
                    command, self._max_lines, stop=until is None, members=True, on_line=watch.data, until=until
                )
            return parse_member_listing(lines, stopped=stopped)

        try:
            return self._forms.member.send(
                library,
                pattern,
                send,
                missing=name_missing,
                use=self._use,
                proves=lambda listing: listing.form != "unrecognized",
            )
        except _NoMembers:
            return EMPTY_LISTING

    def describe_dataset(self, name: str) -> DatasetAttributes:
        def send(wire: str) -> DatasetAttributes:
            command = f"LIST {wire}"
            with NameCommand(self._ftp, command) as watch:
                lines, overflow = self._list(
                    command, DESCRIBE_MAX_LINES, stop=False, on_line=watch.data
                )
            return UNKNOWN_ENTRY if overflow else parse_dataset_entry(lines, name)

        try:
            return self._forms.dataset.send(
                name,
                None,
                send,
                missing=name_missing,
                use=self._use,
                proves=lambda entry: entry.location != "unknown",
            )
        except SourceNotFound:
            if (library := self._by_its_members(name)) is None:
                raise
            return library

    def _by_its_members(self, name: str) -> DatasetAttributes | None:
        """What the list of its members proves of a data set whose own entry z/OS refused with 550; None for nothing. Some
        libraries are refused by their name alone while ``LIST 'NAME(*)'`` works. That list opens the library, so it is sent
        only once z/OS has confirmed that it recalls and mounts nothing. A member that it shows is on disk, and only the
        columns of a load library tell a record format, the undefined one."""
        for operand in NO_RECALL_SITES:
            code, confirmed = site_reply(self._ftp, operand)
            if not confirmed:
                print(f"mcp bridge: SITE {operand} unconfirmed reply_code={code}; no member list was sent", file=sys.stderr, flush=True)
                return None
        try:
            listing = self.list_members(name, None, until=self._clock() + self._max_s)
        except (SourceNotFound, ftplib.error_perm) as exc:
            if not name_refused(exc):
                raise
            return None
        if not listing.rows:
            return None
        return DatasetAttributes(location="online", recfm="U" if listing.form == "load" else None, dsorg="PO")

    def list_datasets(self, pattern: str) -> DatasetListing:
        """One LIST of a validated pattern, read for at most ``max_s`` and ``max_lines``; the session
        ends after a list cut at either. Cut before its first name it is a timeout."""
        for operand in DATASET_LIST_SITES:
            code, confirmed = site_reply(self._ftp, operand)
            if not confirmed:
                print(f"mcp bridge: SITE {operand} unconfirmed reply_code={code}; no data set list was sent",
                      file=sys.stderr, flush=True)
                raise UpstreamError("a setting of the data set list was not confirmed")
        deadline = self._clock() + self._max_s

        def send(name: str) -> DatasetListing:
            command = f"LIST {name}"
            with NameCommand(self._ftp, command):
                try:
                    lines, stopped = self._lines_of(command, self._max_lines, deadline)
                except ftplib.error_perm as exc:
                    if _NO_DATA_SETS_REPLY.fullmatch(str(exc).strip()):
                        raise NotCataloged("no data set fits the pattern") from None
                    raise
            listing = parse_dataset_listing(lines, stopped=stopped)
            if stopped == "time_cap" and not listing.rows:
                raise Timeout("the data set list did not start in time")
            return listing

        return self._forms.dataset.send(
            pattern, None, send, missing=name_missing, use=self._use, proves=lambda listing: bool(listing.rows))

    def _lines_of(self, command: str, most: int, deadline: float) -> tuple[list[str], StopWord | None]:
        """The lines of one LIST, at most ``most`` of them and none after the deadline. Cut at either, the session
        ends and the last line, which may be half a row, is dropped."""
        text = bytearray()
        ends = 0

        def accept(chunk: bytes) -> bool:
            nonlocal ends
            text.extend(chunk)
            ends += chunk.count(b"\n")
            return ends <= most and len(text) <= most * LIST_LINE_BYTES

        outcome = _receive(self._ftp, command, accept, deadline=deadline, timeout_s=self._max_s, clock=self._clock)
        *lines, last = text.decode("latin-1").split("\n")
        if outcome == "complete":
            self._ftp.voidresp()
            return ([*lines, last] if last.strip() else lines), None
        with contextlib.suppress(Exception):  # the session ends here
            self._ftp.close()
        return lines[:most], "line_cap" if outcome == "stopped" else "time_cap"

    def list_path(self, path: str, most: int) -> PathListing:
        """One LIST of a validated path, and while it shows a symbolic link one more of where that leads. A link whose
        target may not be sent (`linked_path`) is asked for with a slash behind it, which z/OS follows to a directory alone."""
        deadline, at = self._clock() + self._max_s, path
        for _ in range(LINKS_MAX):
            behind = len(at) > 1 and at.endswith("/")
            try:
                lines, stopped = self._lines_of(f"LIST {at}", most, deadline)
            except ftplib.error_perm as exc:
                if behind and _of_a_name(exc):  # the link is there and leads to no directory that can be listed
                    break
                raise
            if stopped == "time_cap" and not lines:
                raise Timeout("the directory did not start in time")
            listing, target = parse_path_listing(lines, at, stopped=stopped)
            if listing.kind != "link":
                return listing
            if behind:
                break
            at = linked_path(at, target) or f"{at}/"
        return PathListing("link")

    def _list(
        self,
        command: str,
        cap: int,
        *,
        stop: bool,
        members: bool = False,
        on_line: Callable[[], None] | None = None,
        until: float | None = None,
    ) -> tuple[list[str], bool]:
        """At most ``cap`` lines of one listing. With ``stop`` a longer listing is aborted (the
        session ends after it), and so is one that sends lines past ``until``; without, the rest is
        received and dropped, so the session stays in step for a read that follows."""
        lines: list[str] = []
        overflow = False

        def collect(line: str) -> None:
            nonlocal overflow
            if on_line is not None:
                on_line()
            if until is not None and self._clock() > until:
                raise _LineCeiling
            if len(lines) < cap:
                lines.append(line)
                return
            if stop:
                raise _LineCeiling
            overflow = True

        try:
            self._ftp.retrlines(command, collect)
        except _LineCeiling:
            _abort(self._ftp)
            return lines, True
        except ftplib.error_perm as exc:
            reply = str(exc).strip()
            if members and _NO_MEMBERS_REPLY.fullmatch(reply):
                raise _NoMembers from None
            if not members and _NO_DATA_SETS_REPLY.fullmatch(reply):
                raise NotCataloged("no such data set") from None
            if _of_a_name(exc):
                raise SourceNotFound("no such data set or member") from None
            raise
        return lines, overflow


def ftp_directory(ftp: Any, config: FTPConfig, use: NameFormUse | None = None,
                  clock: Callable[[], float] = time.monotonic) -> FtpDirectory:
    """The FTP directory backend writing names in the process's forms (``config.name_forms``)."""
    return FtpDirectory(ftp, forms=config.name_forms, use=use, max_lines=config.listing_max_lines,
                        max_s=config.spool_stream_max_s, clock=clock)


def build_verified_tls_context(ca_file: str | None = None) -> ssl.SSLContext:
    """Strict server-verifying TLS context for FTPS (ADR-0012 D5), never ftplib's
    unverified default context."""
    ctx = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH, cafile=ca_file)
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


@dataclass(frozen=True, slots=True)
class TransportProbeResult:
    """Outcome of the one-time logon-free FTP/FTPS connectivity probe."""

    host: str
    port: int
    outcome: Literal["ftps_verified", "ftps_unverified", "plain_only", "unreachable"]
    recommended_mode: Literal["ftps", "plain"] | None


def probe_transport(
    host: str,
    port: int = 21,
    *,
    timeout_s: float = 15.0,
    ca_file: str | None = None,
    ftp_cls: type[ftplib.FTP_TLS] | None = None,
) -> TransportProbeResult:
    """Logon-free connectivity probe (ADR-0012 D5): tests verified ``AUTH TLS`` on the control
    port, then ``QUIT``; never sends ``USER`` or ``PASS``."""
    cls = ftp_cls or ftplib.FTP_TLS
    ctx = build_verified_tls_context(ca_file)
    ftp = cls(context=ctx)
    try:
        try:
            ftp.connect(host, port, timeout=timeout_s)
        except (OSError, ftplib.Error):
            return TransportProbeResult(
                host=host, port=port, outcome="unreachable", recommended_mode=None
            )
        try:
            ftp.auth()
        except (ssl.SSLError, ssl.CertificateError):
            return TransportProbeResult(
                host=host, port=port, outcome="ftps_unverified", recommended_mode=None
            )
        except ftplib.error_perm:
            return TransportProbeResult(
                host=host, port=port, outcome="plain_only", recommended_mode="plain"
            )
        except (OSError, ftplib.Error):
            return TransportProbeResult(
                host=host, port=port, outcome="ftps_unverified", recommended_mode=None
            )
        return TransportProbeResult(
            host=host, port=port, outcome="ftps_verified", recommended_mode="ftps"
        )
    finally:
        with contextlib.suppress(Exception):
            ftp.quit()
        with contextlib.suppress(Exception):
            ftp.close()


def connect(
    config: FTPConfig,
    factory: type[ftplib.FTP] = ftplib.FTP,
    *,
    breaker: LogonBreaker | None = None,
    progress: list[str] | None = None,
) -> Any:
    """Open one FTP/FTPS session for a tool call, inside ``breaker``'s logon slot when given;
    always passive (mandatory behind OpenShift EgressIP SNAT). ``ftps`` completes verified
    ``AUTH TLS`` before login, never falls back, and sends ``PROT P``."""
    stages: list[str] = [] if progress is None else progress
    if breaker is None:
        return _open_session(config, factory, stages)
    with breaker.logon_slot(wait_s=config.timeout_s):
        return _open_session(config, factory, stages)


def _shut(sock: object) -> None:
    """Shut a socket down for both directions (never close: its own thread still owns it), which
    wakes a read blocked on it; a socket already closed is left alone."""
    if isinstance(sock, socket.socket):
        with contextlib.suppress(OSError):
            socket.socket.shutdown(sock, socket.SHUT_RDWR)


def _answered(ftp: Any, command: Literal["quit", "abort"]) -> bool:
    """Send QUIT or ABOR and wait for its reply, at most ``QUIT_WAIT_S`` in all and never more than
    half of what the call has left, so what was read still reaches the caller. Without a reply in
    that time the connection is shut and logged, and the caller closes it."""
    sock = getattr(ftp, "sock", None)  # None: a read cut short has closed it already
    deadline = current_call_deadline()
    wait_s = QUIT_WAIT_S if deadline is None else min(QUIT_WAIT_S, max(0.0, deadline.remaining() / 2))
    cut = threading.Event()

    def cut_off() -> None:
        cut.set()
        _shut(sock)

    # Shut from outside: a socket timeout would start again with every byte the server sends.
    timer = threading.Timer(wait_s, cut_off)
    timer.daemon = True
    replied = True
    try:
        timer.start()
        getattr(ftp, command)()
    except ftplib.Error:  # answered, with a refusal; or half a line, when it was cut
        pass
    except Exception:  # noqa: BLE001 — best effort: nothing read depends on it
        replied = False
    finally:
        timer.cancel()
    if replied and not cut.is_set():
        return True
    if sock is not None:
        name = "QUIT" if command == "quit" else "ABOR"
        print(f"mcp bridge: FTP session closed without an answer to {name}", file=sys.stderr, flush=True)
    return False


def _abort(ftp: Any) -> None:
    """End a transfer that was cut at a cap. What was read stands whatever the server does: without
    an answer to ABOR the connection is closed here, and no QUIT follows."""
    if not _answered(ftp, "abort"):
        with contextlib.suppress(Exception):
            ftp.close()


def _cut_at_deadline(ftp: Any, pass_reply_s: float) -> None:
    """Tie `ftp` to the running call's deadline (`bridge.CallDeadline`), when there is one.
    Every control reply read (`getline`, where the object has one) and every data connection
    opened (`transfercmd`) asks the deadline before and after; when it passes, its timer shuts
    down the control socket and the open data connection, so a read blocked on either (a server
    that keeps sending a byte now and then) ends at once. ftplib reads a cut line as a reply, so
    the read after the cut raises, and the call answers `timeout`. One exception: once a PASS
    has gone out, its reply may still be read past the deadline, up to the deadline plus
    `pass_reply_s` (one per-step wait) in all, so a refusal on its way is read and the logon
    breaker counts it (ADR-0012 D9); the cut is obeyed at the next command, or at that bound.
    Instance attributes only, as `NameCommand` watches the same methods (it saves and restores
    whatever is there)."""
    deadline = current_call_deadline()
    if deadline is None:
        return
    data: list[object] = []
    lock = threading.Lock()
    # While a PASS reply is awaited: the monotonic time the cut waits for, and its timer.
    grace: dict[str, Any] = {"until": None, "timer": None}

    def shut_all() -> None:
        _shut(getattr(ftp, "sock", None))
        for conn in data:
            _shut(conn)

    def in_grace() -> bool:
        until = grace["until"]
        return until is not None and time.monotonic() < until

    def stop() -> None:
        with lock:
            left = 0.0 if grace["until"] is None else grace["until"] - time.monotonic()
            if left > 0:
                later = threading.Timer(left, shut_all)
                later.daemon = True
                grace["timer"] = later
                later.start()
                return
        shut_all()

    instance = vars(ftp)
    putline = getattr(ftp, "putline", None)
    if putline is not None:

        def bounded_putline(line: str) -> Any:
            if line.startswith("PASS "):
                with lock:
                    grace["until"] = time.monotonic() + max(0.0, deadline.remaining()) + pass_reply_s
            elif grace["until"] is not None:
                with lock:
                    grace["until"] = None
                    later, grace["timer"] = grace["timer"], None
                if later is not None:
                    later.cancel()
                if deadline.passed:
                    shut_all()
                    raise TimeoutError("the call's deadline passed")
            return putline(line)

        instance["putline"] = bounded_putline
    getline = getattr(ftp, "getline", None)
    if getline is not None:

        def bounded_getline() -> Any:
            if not in_grace():
                deadline.refuse_if_passed()
            line = getline()
            if not in_grace():
                deadline.refuse_if_passed()
            return line

        instance["getline"] = bounded_getline
    transfercmd = ftp.transfercmd

    def bounded_transfercmd(*args: Any, **kwargs: Any) -> Any:
        deadline.refuse_if_passed()
        conn = transfercmd(*args, **kwargs)
        data[:] = [conn]
        if deadline.passed:  # passed while it opened: its stop ran before the connection was here
            _shut(conn)
        return conn

    instance["transfercmd"] = bounded_transfercmd
    deadline.on_pass(stop)


def _open_session(config: FTPConfig, factory: type[ftplib.FTP], progress: list[str]) -> Any:
    if config.transport_mode == "ftps":
        ctx = build_verified_tls_context(config.ca_file)
        ftp: Any = ftplib.FTP_TLS(context=ctx)
        _cut_at_deadline(ftp, config.timeout_s)
        try:
            ftp.connect(config.host, config.port, timeout=config.timeout_s)
            progress.append("connected")
            try:
                ftp.auth()
            except (ssl.SSLError, ftplib.error_perm, ftplib.error_temp, OSError) as exc:
                raise TlsError("FTPS verification failed") from exc
            progress.append("tls")
        except Exception:
            with contextlib.suppress(Exception):
                ftp.close()
            raise
    else:
        if not config.plain_ftp_accepted:
            raise ValueError("plain FTP requires explicit owner acceptance")
        ftp = factory()
        _cut_at_deadline(ftp, config.timeout_s)
        try:
            ftp.connect(config.host, config.port, timeout=config.timeout_s)
            progress.append("connected")
        except Exception:
            with contextlib.suppress(Exception):
                ftp.close()
            raise

    try:
        if config.transport_mode == "ftps":
            # TLS was already established and verified by ftp.auth() above.
            ftp.login(config.user, config.password, secure=False)
        else:
            ftp.login(config.user, config.password)
    except Exception as exc:
        with contextlib.suppress(Exception):
            ftp.close()
        if _logon_refused(exc):
            raise LogonFailed("FTP logon failed") from exc
        # A reply came that is not text, or the last one read asked for the password or the account,
        # so that went out and its own reply was not read.
        if isinstance(exc, UnicodeDecodeError) or getattr(ftp, "lastresp", "").startswith("3"):
            exc.add_note(LOGON_MAY_COUNT)
        raise
    progress.append("logon")

    try:
        if config.transport_mode == "ftps" and isinstance(ftp, ftplib.FTP_TLS):
            ftp.prot_p()
            progress.append("protected")
        ftp.set_pasv(True)
        progress.append("passive")
        # ftplib takes a listing for UTF-8, and one national character in it would end the read.
        ftp.encoding = "latin-1"
        _stop_after_a_refusal(ftp)
    except Exception:
        with contextlib.suppress(Exception):
            ftp.close()
        raise
    return ftp


def _stop_after_a_refusal(ftp: Any) -> None:
    """A security product can count what it refuses in one session. So once z/OS has said that a
    command is not authorized, in its first reply or its last, no other of its kind is sent in this
    session: each gets the same reply from here, which says nothing of the name that it asked for.
    The job filters are one kind; RETR, LIST, STOR and DELE are one each for data sets and one each
    for jobs (ADR-0012). `said` is the last reply."""
    send, receive, refused = ftp.sendcmd, ftp.getmultiline, dict[tuple[str, str] | None, str]()
    mode, kind = "FILETYPE=SEQ", None  # of the last command

    def sendcmd(cmd: str) -> str:
        nonlocal mode, kind
        verb, _, operand = cmd.partition(" ")
        if operand.startswith("FILETYPE="):
            mode = operand
        kind = (verb, mode) if verb in ("RETR", "LIST", "STOR", "DELE") or operand.startswith("JES") else None
        if (reply := refused.get(kind)) is None:
            return str(send(cmd))
        ftp.said = reply
        if reply.startswith("5"):
            raise ftplib.error_perm(reply)
        return reply

    def getmultiline() -> str:
        ftp.said = reply = str(receive())
        if kind and _NOT_AUTHORIZED in reply.lower():
            refused[kind] = reply
        return reply

    ftp.sendcmd, ftp.getmultiline, ftp.refused, ftp.said = sendcmd, getmultiline, refused, ""


def _pin_text_format(ftp: Any) -> tuple[str, ...]:
    """Send the ``TEXT_FORMAT_SITES`` pins; return the names not confirmed (a capacity loss,
    not a security failure). Kept out of ``connect`` so a SITE failure never trips the
    breaker."""
    unconfirmed: list[str] = []
    for operand in TEXT_FORMAT_SITES:
        code, confirmed = site_reply(ftp, operand)
        if confirmed:
            continue
        name = operand.split("=", 1)[0]
        unconfirmed.append(name)
        print(f"mcp bridge: SITE {name} unconfirmed reply_code={code}", file=sys.stderr, flush=True)
    if unconfirmed:
        trace.get_current_span().set_attribute("mcp.ftp.site_unconfirmed", ",".join(unconfirmed))
    return tuple(unconfirmed)


def site_reply(ftp: Any, operand: str) -> tuple[str, bool]:
    """Send ``SITE <operand>``; return (reply code or ``???``, confirmed) without the text.
    Confirmed: 200 with no "unrecognized" line (z/OS may 200 an ignored operand; ADR-0012 D8), nor one
    that the user is not allowed to use it. A 5xx is unconfirmed; a 4xx or socket error propagates."""
    try:
        reply = ftp.sendcmd(f"SITE {operand}")
    except ftplib.error_perm as exc:
        reply = str(exc)
    code = reply[:3] if reply[:3].isdigit() else "???"
    return code, reply.startswith("200") and not any(word in reply.lower() for word in ("unrecogni", "not allowed to use"))


def _receive(
    ftp: Any,
    command: str,
    accept: Callable[[bytes], bool],
    *,
    deadline: float | None = None,
    timeout_s: float = 15.0,
    clock: Callable[[], float] = time.monotonic,
    binary: bool = False,
) -> Literal["complete", "stopped", "deadline"]:
    """The receive loop of every read, in TYPE A unless ``binary`` (retrbinary knows no deadline;
    retrlines drops record ends and refuses lines over 8 KiB). ``accept`` returns False to stop
    (``"stopped"``); a spent ``deadline`` returns ``"deadline"``; the caller ends the
    transfer."""
    ftp.sendcmd("TYPE I" if binary else "TYPE A")
    outcome: Literal["complete", "stopped", "deadline"] = "complete"
    with ftp.transfercmd(command) as conn:
        while True:
            if deadline is not None:
                remaining = deadline - clock()
                if remaining <= 0:
                    outcome = "deadline"
                    break
                conn.settimeout(min(timeout_s, remaining))
            try:
                chunk = conn.recv(_RECV_CHUNK)
            except TimeoutError:
                if deadline is not None and clock() >= deadline:
                    outcome = "deadline"
                    break
                raise
            if not chunk:
                break
            call_parts.enter("transfer")
            if not accept(chunk):
                outcome = "stopped"
                break
        if outcome == "complete" and isinstance(conn, ssl.SSLSocket):
            conn.unwrap()
    call_parts.enter("source")
    return outcome


def _capped_retr(ftp: Any, command: str, max_bytes: int) -> tuple[bytes, bool]:
    """Head-only TYPE A receive aborting past max_bytes. Returns (payload, truncated)."""
    buf = bytearray()

    def accept(chunk: bytes) -> bool:
        room = max_bytes - len(buf)
        buf.extend(chunk[:room])
        return len(chunk) <= room

    truncated = _receive(ftp, command, accept) == "stopped"
    if truncated:
        _abort(ftp)
    else:
        ftp.voidresp()
    return bytes(buf), truncated


def retr_name(ftp: Any, name: str, max_bytes: int) -> tuple[bytes, bool]:
    """``_capped_retr`` of ``RETR <name>`` with that RETR as the name-carrying command: a
    permanent refusal of the RETR itself, before its transfer opened, is ``FormRefused``."""
    command = f"RETR {name}"
    with NameCommand(ftp, command):
        return _capped_retr(ftp, command, max_bytes)


@dataclass(slots=True)
class JobFilters:
    """The filters asked for, and the settings that no reply confirmed or one contradicted. Only the
    server's security product decides who may filter; this only reads what it answered."""

    asked: dict[str, str]
    unconfirmed: tuple[str, ...]

    def read(self, reply: str) -> None:
        """The filters a reply to LIST names are the ones in force, whatever SITE answered. A value cut
        short contradicts nothing."""
        named = _filters_named(reply)
        if other := tuple(name for name, value in named.items() if not self.asked[name].startswith(value)):
            self.unconfirmed = other
        elif named == self.asked:
            self.unconfirmed = ()

    def report(self) -> None:
        if self.unconfirmed:
            print(f"mcp bridge: job filters not confirmed: {', '.join(self.unconfirmed)}", file=sys.stderr, flush=True)

    def require(self, missing: ZosBackendError) -> None:
        """Refuse to call a job absent while a filter is not confirmed. `missing` is the error the
        reply is with confirmed filters: whether z/OS refused the name does not depend on them."""
        if self.unconfirmed:
            self.report()
            raise JobFiltersNotSet("the job filters were not confirmed", name_refused=missing.name_refused)


def _filters_named(reply: str) -> dict[str, str]:
    return {name.upper(): value.rstrip(".").upper() for name, value in _JOB_FILTER_RE.findall(reply)}


def _nothing_matched(reply: str) -> bool:
    """The final reply of a list that no job fits: it says so, or, in other words, names the filters."""
    return reply.startswith("250") and ("no tasks found" in reply.lower() or len(_filters_named(reply)) == 3)


def _jes_mode(session: FTPSession, owner: str = "*", job_name: str = "*") -> JobFilters:
    asked = {"JESOWNER": owner or "*", "JESJOBNAME": job_name or "*", "JESSTATUS": "ALL"}
    try:
        unconfirmed = tuple(
            name for name, value in {"FILETYPE": "JES", **asked}.items()
            if not _SITE_ACCEPTED_RE.fullmatch(session.ftp.sendcmd(f"SITE {name}={value}").strip())
        )
    except ftplib.error_perm as exc:
        # A 550 here means the JES interface refused — not a missing job
        # (RETR 550s still map to SourceNotFound / NOT_FOUND).
        raise JesUnavailable(str(exc)) from exc
    return JobFilters(asked, unconfirmed)


def _jes_list(ftp: Any, filters: JobFilters, command: str, collect: Callable[[str], Any]) -> str:
    """One LIST in JES mode; its final reply. The first reply names the filters in force. Where no job
    fits it can be the only one, with no data connection, and ftplib would wait for another."""
    instance = vars(ftp)
    before, send = instance.get("sendcmd", _ABSENT), ftp.sendcmd

    def watched(cmd: str) -> str:
        reply: str = send(cmd)
        if cmd == command:
            filters.read(reply)
            if _nothing_matched(reply):
                raise _NothingListed(reply)
        return reply

    instance["sendcmd"] = watched
    try:
        reply = ftp.retrlines(command, collect) or ""
    except _NothingListed as only:
        return str(only)
    finally:
        if before is _ABSENT:
            instance.pop("sendcmd", None)
        else:
            instance["sendcmd"] = before
    filters.read(reply)
    return reply


def _known_completion(text: str) -> tuple[bool, str | None]:
    """(known, completion) of what stands after a job row's class; the step an active job is in is
    known and is no completion."""
    if not text or _ACTIVE_STEP_RE.fullmatch(text):
        return True, None
    bare = text.removeprefix("(").removesuffix(")")
    if _COMPLETION_CODE_RE.fullmatch(text):
        return True, text
    return (True, bare) if bare in _COMPLETION_TEXTS else (False, None)


def _parse_completion(row: str) -> tuple[str | None, bool, bool]:
    """(completion, as listed, may start with the class) from a job row, from its status on. Only a
    known form is a code; anything else is what the row says, in safe characters and cut, never raw
    line text. The class comes first and may be blank: a word is the class when it stands in that
    column and the rest of the row is understood with it. ADR-0012 D2 names the forms and their source."""
    row = _SPOOL_COUNT_RE.sub(lambda count: " " * len(count[0]), row.upper())
    status, *tokens = row.split()
    text = " ".join(tokens)
    unclear = False
    if tokens and _JOB_CLASS_RE.fullmatch(tokens[0]) and tokens[0] not in _COMPLETION_WORDS:
        in_column = row.index(tokens[0], len(status)) <= _CLASS_COLUMN_LAST
        rest = " ".join(tokens[1:])
        known, completion = _known_completion(rest)
        if in_column and rest and known:
            return completion, False, False
        if in_column and (len(tokens[0]) == 1 or (not rest and status in _UNFINISHED_STATUSES)):
            text = rest
        else:
            unclear = in_column
    known, completion = _known_completion(text)
    if known:
        return completion, False, False
    shown = _UNSAFE_COMPLETION_RE.sub("?", text)
    return shown if len(shown) <= COMPLETION_MAX else shown[:COMPLETION_MAX] + "...", True, unclear


def _parse_job_line(line: str) -> dict[str, Any] | None:
    """Parse one JES LIST row, of a batch job or another kind; None for any other line. A row whose
    owner is blank, so that its status stands in the owner's place, is not read as another owner's."""
    parts = line.split(None, 4)
    if len(parts) < 4:
        return None
    job_id, owner, status = (part.upper() for part in parts[1:4])
    batch = batch_job_number(job_id) is not None
    if not batch and not other_job_id(job_id):
        return None
    if owner in _JOB_STATUSES and status not in _JOB_STATUSES:
        return None
    completion, as_listed, class_unclear = _parse_completion(line.split(None, 3)[3])
    return {
        "name": parts[0].upper(),
        "job_id": job_id,
        "owner": owner,
        "status": status,
        "completion": completion,
        "completion_as_listed": as_listed,
        "class_unclear": class_unclear,
        "batch": batch,
        "raw": line,
    }


def _job_record(parsed: dict[str, Any]) -> JobRecord:
    return JobRecord(**{name: value for name, value in parsed.items() if name != "raw"})


def _is_job_list_furniture(line: str) -> bool:
    """A line every job list may hold beside its rows: blank, a rule, a heading, a file count."""
    text = line.strip()
    return set(text) <= {"-"} or _is_level2_header(line) or _SPOOL_COUNT_RE.fullmatch(text) is not None


def _names_a_job(line: str) -> bool:
    """A line of a job's row, whether or not the row can be read: a job id in the second column."""
    parts = line.upper().split(None, 2)
    return len(parts) > 1 and (batch_job_number(parts[1]) is not None or other_job_id(parts[1]))


def _names_a_spool_file(line: str) -> bool:
    """A row of a job's file table, whether or not it can be read: a number in the first column."""
    parts = line.split(None, 1)
    return len(parts) > 1 and parts[0].isdigit() and _SPOOL_COUNT_RE.fullmatch(line.strip()) is None


def _is_level2_header(line: str) -> bool:
    """The JESINTERFACELEVEL=2 LIST header; at level 1 the columns differ
    (no OWNER) and would be misread, so the JES tools require it."""
    return [p.upper() for p in line.split()[:5]] == list(_LEVEL2_HEADER)


class _SpoolRow(NamedTuple):
    spool_id: int
    ddname: str
    size: int | None  # in bytes or in records, so only a hint
    step: str  # "" for none
    within: str  # the step of its procedure; "" for none


def _parse_spool_table_line(line: str) -> _SpoolRow | None:
    """One row of a job's file table at JESINTERFACELEVEL=2; None for any other line, and for a row that cannot be read."""
    row = _SPOOL_ROW_RE.fullmatch(line.upper()) or _SPOOL_WORDS_RE.fullmatch(line.upper())
    if row is None:
        return None
    step, within = ((row[name] or "").strip() for name in ("step", "within"))
    return _SpoolRow(int(row["id"]), row["dd"], int(row["size"]) if row["size"] else None, step, within)


def _files_left_out(lines: list[str], reply: str) -> tuple[int, bool]:
    """What the list of a job's files lacks: how many of its rows could not be read, and whether the server cut it."""
    unread = sum(_names_a_spool_file(line) and _parse_spool_table_line(line) is None for line in lines)
    return unread, any(_SERVER_LIMIT_RE.search(line) for line in (*lines, reply))


def _report_name_forms(use: NameFormUse) -> None:
    """Under ``auto`` only: one stderr line and span attributes with the closed name of the
    form each kind last sent and the number of name-bearing commands (never a name or form
    text)."""
    line = use.line()
    if line is None:
        return
    print(line, file=sys.stderr, flush=True)
    attributes: dict[str, str | int] = {"mcp.ftp.name_commands": use.commands}
    attributes.update({f"mcp.ftp.name_form.{kind}": token for kind, token in use.forms.items()})
    trace.get_current_span().set_attributes(attributes)


@dataclass
class FTPSession:
    """One logged-in FTP/FTPS session implementing the read-only ``ZosBackend`` protocol."""

    ftp: Any = field(repr=False)
    config: FTPConfig = field(repr=False)
    clock: Callable[[], float] = field(default_factory=lambda: time.monotonic, repr=False)
    # The name forms this call sent (closed names and a count; logged under `auto` only).
    name_use: NameFormUse = field(default_factory=NameFormUse, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)

    def describe_dataset(self, name: str) -> DatasetAttributes:
        try:
            return ftp_directory(self.ftp, self.config, self.name_use).describe_dataset(name)
        except ZosBackendError:
            raise
        except Exception as exc:
            raise translate_ftp_error(exc) from exc

    def stopped(self, what: Literal["LIST", "RETR"]) -> bool:
        return (what, "FILETYPE=SEQ") in getattr(self.ftp, "refused", ())  # kept by `_stop_after_a_refusal`

    def list_members(self, library: str, prefix: str | None, *, until: float | None = None) -> MemberListing:
        try:
            return ftp_directory(self.ftp, self.config, self.name_use, self.clock).list_members(
                library, prefix, until=until
            )
        except ZosBackendError:
            raise
        except Exception as exc:
            raise translate_ftp_error(exc) from exc

    def list_datasets(self, pattern: str) -> DatasetListing:
        try:
            return ftp_directory(self.ftp, self.config, self.name_use, self.clock).list_datasets(pattern)
        except ZosBackendError:
            raise
        except Exception as exc:
            raise translate_ftp_error(exc) from exc

    def read_dataset(
        self, dataset: str, member: str | None, *, max_bytes: int
    ) -> ByteRead:
        """TYPE A read of a validated data set or member: the SITE pins once, then RETR in
        the process's name form (by default the whole fully qualified name in one pair of
        quotes, member included: ``'LIB(MEMBER)'``); under ``auto``, see name_forms.py."""
        try:
            _pin_text_format(self.ftp)
            raw, truncated = self.config.name_forms.of(member is not None).send(
                dataset,
                member,
                lambda name: retr_name(self.ftp, name, max_bytes),
                missing=name_missing,
                use=self.name_use,
            )
        except ZosBackendError:
            raise
        except Exception as exc:
            raise translate_ftp_error(exc) from exc
        return ByteRead(data=raw, truncated=truncated)

    def list_path(self, path: str, *, most: int) -> PathListing:
        try:
            return ftp_directory(self.ftp, self.config, clock=self.clock).list_path(path, most)
        except ZosBackendError:
            raise
        except Exception as exc:
            raise translate_ftp_error(exc) from exc

    def list_jobs(
        self,
        *,
        job_name: str | None = None,
        owner: str | None = None,
        job_id: str | None = None,
        on_job: Callable[[JobRecord], bool],
    ) -> JobListing:
        """Stream JESINTERFACELEVEL=2 job records until EOF or ``on_job`` returns False. A list by
        id also holds the job's files, so there only a line with a job id can be an unread row. A
        line before the heading is no row, its columns being unknown, and counts like the others.
        `filters_not_set` names the filters that were not confirmed."""
        try:
            filters = _jes_mode(self, owner or "*", job_name or "*")
            saw_header = server_limit = False
            unread = 0
            reply = ""

            def _collect(line: str) -> None:
                nonlocal saw_header, server_limit, unread
                if not saw_header and _is_level2_header(line):
                    saw_header = True
                    return
                parsed = _parse_job_line(line) if saw_header else None
                if parsed is None:
                    if _SERVER_LIMIT_RE.search(line):
                        server_limit = True
                    elif _names_a_job(line) if job_id else not _is_job_list_furniture(line):
                        unread += 1
                    return
                if not on_job(_job_record(parsed)):
                    raise _StopListing

            try:
                reply = _jes_list(self.ftp, filters, f"LIST {job_id}" if job_id else "LIST", _collect)
            except _StopListing:
                _abort(self.ftp)
            except ftplib.error_perm as exc:
                filters.require(translate_ftp_error(exc))
                raise
            if not saw_header and (unread or not _nothing_matched(reply)):
                no_header = JesUnavailable("LIST lacks the JESINTERFACELEVEL=2 header")
                filters.require(no_header)
                raise no_header
            filters.report()
            return JobListing(
                unread, server_limit or _SERVER_LIMIT_RE.search(reply) is not None,
                tuple(name for name in filters.unconfirmed if name in filters.asked))  # a JES list proves FILETYPE
        except ZosBackendError:
            raise
        except Exception as exc:
            raise translate_ftp_error(exc) from exc

    def describe_job(self, job_id: str) -> JobDetail:
        """Read one job's JESINTERFACELEVEL=2 identity and spool DD table via ``LIST <job_id>``."""
        try:
            filters = _jes_mode(self)
            lines: list[str] = []
            try:
                reply = _jes_list(self.ftp, filters, f"LIST {job_id}", lines.append)
            except ftplib.error_perm as exc:
                filters.require(translate_ftp_error(exc))
                raise
            if not any(_is_level2_header(line) for line in lines) and (lines or not _nothing_matched(reply)):
                raise JesUnavailable("LIST lacks the JESINTERFACELEVEL=2 header")
            job_info: JobRecord | None = None
            files: dict[int, _SpoolRow] = {}
            for line in lines:
                parsed_job = _parse_job_line(line)
                if parsed_job is not None and same_batch_job(parsed_job["job_id"], job_id):
                    job_info = _job_record(parsed_job)
                    continue
                file = _parse_spool_table_line(line)
                if file is not None:
                    files[file.spool_id] = file
            unread_files, limited = _files_left_out(lines, reply)
            if job_info is None:
                unread = limited or any(_names_a_job(line) and _parse_job_line(line) is None for line in lines)
                missing = UpstreamError("the job's row could not be read") if unread else JobNotListed("no such job")
                filters.require(missing)
                raise missing
            spool_files = tuple(
                SpoolFileInfo(one.spool_id, one.ddname, one.size, one.step, one.within) for one in files.values()
            )
            return JobDetail(job=job_info, spool_files=spool_files, server_limit=limited or unread_files > 0)
        except ZosBackendError:
            raise
        except Exception as exc:
            raise translate_ftp_error(exc) from exc

    def stream_spool(
        self,
        job_id: str,
        spool_id: str,
        on_chunk: Callable[[bytes], bool],
        *,
        deadline: float | None = None,
        timeout_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> SpoolReadResult:
        """Stream one spool file in TYPE A into ``on_chunk``; closes both connections without
        ABOR or reply wait when stopped early or past ``deadline``."""
        try:
            _pin_text_format(self.ftp)
            outcome = _receive(
                self.ftp,
                f"RETR {job_id}.{spool_id}",
                on_chunk,
                deadline=deadline,
                timeout_s=timeout_s,
                clock=clock,
            )
            if outcome == "complete":
                self.ftp.voidresp()
                return SpoolReadResult(complete=True, ended=outcome)
            with contextlib.suppress(Exception):  # the session ends here
                self.ftp.close()
            return SpoolReadResult(complete=False, ended=outcome)
        except ZosBackendError:
            raise
        except Exception as exc:
            raise translate_ftp_error(exc) from exc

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
        """Stream a validated data set or member in TYPE A into ``on_chunk``, pinned and named as
        ``read_dataset`` does, or ``binary`` in TYPE I, which needs no pins. Stopped early or past ``deadline``, both connections are closed without
        ABOR or reply wait: the call's session ends there, and the next call logs on as it always does."""

        def send(name: str) -> StreamEnd:
            command = f"RETR {name}"
            with NameCommand(self.ftp, command):
                outcome = _receive(
                    self.ftp, command, on_chunk, deadline=deadline, timeout_s=timeout_s, clock=clock, binary=binary)
                if outcome == "complete":
                    self.ftp.voidresp()
                    return outcome
            with contextlib.suppress(Exception):  # the session ends here
                self.ftp.close()
            return outcome

        try:
            if not binary:
                _pin_text_format(self.ftp)
            return self.config.name_forms.of(member is not None).send(
                dataset, member, send, missing=name_missing, use=self.name_use)
        except ZosBackendError:
            raise
        except Exception as exc:
            raise translate_ftp_error(exc) from exc

    def stream_file(
        self, path: str, on_chunk: Callable[[bytes], bool], *, deadline: float, timeout_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> StreamEnd:
        """Stream a validated absolute path in TYPE I. A name that begins with a slash is a z/OS UNIX file to the
        server, whatever its current directory is. Stopped early the session ends as in ``stream_dataset``."""
        try:
            outcome = _receive(
                self.ftp, f"RETR {path}", on_chunk, deadline=deadline, timeout_s=timeout_s, clock=clock, binary=True)
            if outcome == "complete":
                self.ftp.voidresp()
                return outcome
        except ZosBackendError:
            raise
        except Exception as exc:
            raise translate_ftp_error(exc) from exc
        with contextlib.suppress(Exception):  # the session ends here
            self.ftp.close()
        return outcome

    def close(self) -> None:
        """End the session once: ``QUIT`` with a short bound (`_answered`), then the connection
        closed whatever the server answered (ftplib closes it only after an answered QUIT), then
        the ``auto`` name-form report. A second call sends nothing."""
        if self._closed:
            return
        self._closed = True
        try:
            try:
                _answered(self.ftp, "quit")
            finally:
                with contextlib.suppress(Exception):
                    self.ftp.close()
        finally:
            _report_name_forms(self.name_use)

    # Low-level FTP helper retained for site_probe.py and wire-level tests.

    def read_spool(self, command: str, *, size_hint: int | None = None) -> _SpoolCapture:
        """Start-and-end windowed text read on a raw FTP RETR command (used by site_probe)."""
        cfg = self.config
        _, head_budget, tail_budget = _spool_budget(cfg.max_bytes)
        capture = _SpoolCapture(
            head_cap=head_budget,
            tail_keep=tail_budget + TAIL_LOOKBEHIND_BYTES,
            ceiling=cfg.spool_stream_max_bytes,
            head_only=size_hint is not None and size_hint > cfg.spool_stream_max_bytes,
            keys=_OpenKey(cfg.encoding),
        )
        _pin_text_format(self.ftp)
        outcome = _receive(
            self.ftp,
            command,
            capture.accept,
            deadline=self.clock() + cfg.spool_stream_max_s,
            timeout_s=cfg.timeout_s,
            clock=self.clock,
        )
        if outcome == "complete":
            self.ftp.voidresp()
            capture.complete = True
        else:
            with contextlib.suppress(Exception):  # the session ends here
                self.ftp.close()
        return capture


FtpZosBackend = FTPSession


def connect_backend(config: FTPConfig) -> FtpZosBackend:
    """Open one authenticated FTP/FTPS session and wrap it as a ``ZosBackend``."""
    try:
        ftp = connect(config)
    except ZosBackendError:
        raise
    except Exception as exc:
        raise translate_ftp_error(exc) from exc
    return FtpZosBackend(ftp, config)
