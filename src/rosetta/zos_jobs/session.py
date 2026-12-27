"""One FTP session of the jobs' user, a `JobConnection`: write, read back, submit, read, delete (ADR-0027).

It logs on through the bridge's `ftp_backend.connect` and reads through its `FTPSession`; what writes is here and
nowhere in `rosetta.mcp`. In FILETYPE=JES a RETR of a data set can submit that data set as a job, and a STOR always
does, so no data set is read or stored until the server confirmed FILETYPE=SEQ. In JES mode this session sends one
submit, and otherwise only a job's number: LIST, RETR of one of its output files, DELE.
"""

from __future__ import annotations

import contextlib
import fnmatch
import ftplib
import re
import ssl
import time
from collections.abc import Callable, Iterator
from typing import Any, Literal

from rosetta.mcp.backend import (
    DatasetRow,
    LogonFailed,
    SourceNotFound,
    UpstreamError,
    ZosBackendError,
)
from rosetta.mcp.bridge import FTPConfig, SessionCall, current_call_deadline
from rosetta.mcp.directory import parse_dataset_entry
from rosetta.mcp.ftp_backend import (
    FTPSession,
    _files_left_out,
    _is_level2_header,
    _names_a_job,
    _parse_job_line,
    _parse_spool_table_line,
    connect,
    site_reply,
    translate_ftp_error,
)
from rosetta.zos_jobs.connection import (
    RECORD_CHARS,
    End,
    InUse,
    NoCatalog,
    NoSession,
    NoSpace,
    NotDone,
    NotOurs,
    NotSent,
    NotStored,
    ReplyLost,
    Said,
    SpoolJob,
    log,
    silent,
)
from rosetta.zos_jobs.joblog import JobLog, listed_abend
from rosetta.zos_jobs.system import NETWORK_CODE_PAGE, JobSystem
from rosetta.zos_names import batch_job_number, listed_job_id, same_batch_job

# Five tracks hold 3,490 records of 80 in blocks of 27,920, more than SOURCE_LINES_MAX.
SOURCE_TRACKS = 5

# Without every one of these the text could be cut, wrapped or changed on its way.
_WRITE_SITES = ("RECFM=FB", f"LRECL={RECORD_CHARS}", "NOTRUNCATE", "NOWRAPRECORD", "NOSBSUB", "CONDDISP=DELETE")
_KNOWN_AS_RE = re.compile(r"known to JES as\s+([A-Z0-9]+)", re.IGNORECASE)
# What a list of jobs was made of, as the reply to it says. A user who may not set a filter gets the one that holds instead (IP User's Guide,
# "Changing JESSTATUS, JESJOBNAME, and JESOWNER filters").
_FILTERS_RE = re.compile(r"JESJOBNAME=(\S+), JESSTATUS=(\S+) and JESOWNER=(\S+)", re.IGNORECASE)
# How a full disk may be told: the reply code for it, or the system's abend codes for space.
_NO_SPACE_RE = re.compile(r"^[45]52|\b[BDE]37\b|\b(?:no|out of|insufficient)\b.{0,20}\bspace\b", re.IGNORECASE)

# How a name that no catalog takes may be told.
_NO_CATALOG_RE = re.compile(r"\bcatalog", re.IGNORECASE)
# The words of the server's replies (IP and SNA Codes, "FTP reply codes"), the first that fits: the numbers before them do not tell these apart.
_SAID = (
    (Said.NOT_AUTHORIZED, re.compile(r"\bnot (?:authorized|allowed to)\b|\baccess to\b.{1,80}\bis denied\b|\b913-", re.IGNORECASE | re.DOTALL)),
    (Said.NOTHING, re.compile(r"\bno such\b|\b(?:no(?! space)|not|nothing|cannot)\b.{0,40}\b(?:found|find|exist|available)\b|\bgreater than number of\b", re.IGNORECASE)),
    (Said.NO_SPACE, _NO_SPACE_RE),
    # HEX=0210 is what dynamic allocation says of a data set that another job has.
    (Said.IN_USE, re.compile(r"\bin use\b|\bbusy\b|\bused exclusively\b|\ballocated to another\b|\bHEX=0*210\b", re.IGNORECASE)))
# The connection goes, of the session or of the data, or the server does.
_GOES_AWAY_RE = re.compile(r"42[156]|.*\bserver shutdown in progress", re.IGNORECASE | re.DOTALL)


# A reply that is not text ends a session as a broken connection does.
_LINK_ERRORS = (ftplib.Error, OSError, EOFError, UnicodeDecodeError)


class _OnlyReply(Exception):
    """A LIST was answered at once, without a data connection."""


def _reply_code(exc: BaseException) -> str | None:
    text = str(exc)[:3]
    return text if isinstance(exc, ftplib.Error) and text.isdigit() else None


def _in_use(exc: BaseException) -> bool:
    return isinstance(exc.__cause__, ftplib.error_temp) and _reply_code(exc.__cause__) != "421"


@contextlib.contextmanager
def _own_errors() -> Iterator[None]:
    """No error of `ftplib` leaves this module: the service knows those of `connection.py` only."""
    try:
        yield
    except ftplib.Error as exc:
        raise UpstreamError("the FTP server did not do a step") from exc


def _quoted(name: str) -> str:
    return f"'{name}'"


class JobSession:
    job_text = NETWORK_CODE_PAGE  # and that of every data set

    def __init__(self, system: JobSystem, ftp: Any, config: FTPConfig) -> None:
        self._system = system
        self._ftp = ftp
        self._reader = FTPSession(ftp, config)
        self._mode: Literal["SEQ", "JES"] | None = None  # as the server confirmed it last; None: not known
        self._filtered = False
        self._told = False  # that a list of files was not whole
        self._slot: SessionCall | None = None

    @classmethod
    def open(cls, system: JobSystem) -> JobSession:
        """Log on, counted by the user's own `LogonBreaker`, and set data sets and the code page."""
        config = FTPConfig(
            host=system.host, port=system.port, user=system.user.name, password=system.user.password,
            timeout_s=system.timeout_s, transport_mode=system.transport,
            plain_ftp_accepted=system.plain_ftp_accepted, ca_file=system.ca_file)
        call = current_call_deadline()
        slot = system.sessions.arrive(None if call is None else call.remaining()) if system.sessions else None
        try:
            if slot:
                slot.take()
        except TimeoutError as exc:
            raise NoSession from exc
        try:
            session = cls(system, connect(config, breaker=system.user.logons), config)
        except BaseException as exc:
            if slot:
                slot.give_back()
            if isinstance(exc, ZosBackendError) or not isinstance(exc, _LINK_ERRORS):
                raise
            fault = translate_ftp_error(exc)
            if isinstance(exc, ftplib.Error) and not isinstance(fault, LogonFailed) and not _GOES_AWAY_RE.match(str(exc)):
                fault = NotDone("open", Said.REFUSED)
            raise fault from exc
        session._slot = slot
        try:
            session._require("FILETYPE=SEQ", f"SBDATACONN=({system.code_page},{NETWORK_CODE_PAGE})")
            session._mode = "SEQ"
        except BaseException as exc:
            said = session.said(exc)
            session.close()
            if said and isinstance(exc, UpstreamError):
                raise NotDone("open", said) from exc
            raise
        return session

    def close(self) -> None:
        with contextlib.suppress(Exception):  # nothing that was read or sent depends on it
            self._reader.close()
        if self._slot:
            self._slot.give_back()

    def _require(self, *operands: str) -> None:
        for operand in operands:
            try:
                code, confirmed = site_reply(self._ftp, operand)
            except _LINK_ERRORS as exc:
                raise translate_ftp_error(exc) from exc
            if not confirmed:
                log(f"SITE {operand} unconfirmed reply_code={code}")
                raise UpstreamError("a setting of the FTP session was not confirmed")

    def _switch(self, mode: Literal["SEQ", "JES"]) -> None:
        if self._mode == mode:
            return
        if self._mode is None:
            raise UpstreamError("the mode of the FTP session is not known")
        self._mode = None
        self._require(f"FILETYPE={mode}")
        self._mode = mode
        # JES lists the user's own jobs, and of those the ones whose name starts with the user's. Asked only where that
        # leaves the jobs out: it can need a right of its own. A refusal shows as a job that is not listed.
        if mode == "JES" and not self._filtered and not self._system.job_prefix.startswith(self._system.user.name):
            self._filtered = True
            with contextlib.suppress(ftplib.Error):
                site_reply(self._ftp, f"JESJOBNAME={self._system.job_prefix}*")

    def _store(self, target: str, lines: list[str]) -> str:
        """Send `lines` and return the final reply. `NotSent` when the transfer did not open, so that the server
        has none of them; any other exception leaves it open what the server has."""
        try:
            self._ftp.voidcmd("TYPE A")
            conn = self._ftp.transfercmd(f"STOR {target}")
        except _LINK_ERRORS as exc:
            raise NotSent(_reply_code(exc)) from exc
        with conn:
            conn.sendall("".join(f"{line}\r\n" for line in lines).encode(self.job_text))
            if isinstance(conn, ssl.SSLSocket):
                conn.unwrap()
        reply: str = self._ftp.voidresp()
        return reply

    def write(self, name: str, lines: list[str]) -> None:
        """Store a new data set of 80-character records. Where it goes is asked for, not required: the site's
        storage rules may decide otherwise, and `volume_of` tells."""
        self._switch("SEQ")
        self._require(*_WRITE_SITES)
        for operand in (f"BLKSIZE={RECORD_CHARS * 349}", f"VOLUME={self._system.volume}", "UNIT=3390", "TRACKS",
                        f"PRIMARY={SOURCE_TRACKS}", "SECONDARY=0"):
            with contextlib.suppress(ftplib.error_temp):
                site_reply(self._ftp, operand)
        try:
            self._store(_quoted(name), lines)
        except (ftplib.Error, NotSent) as exc:
            told = str(exc.__cause__ if isinstance(exc, NotSent) else exc)
            if _NO_SPACE_RE.search(told):
                raise NoSpace from exc
            if _NO_CATALOG_RE.search(told):
                raise NoCatalog(exc.reply if isinstance(exc, NotSent) else _reply_code(exc)) from exc
            if isinstance(exc, NotSent):
                raise
            raise NotStored("the FTP server did not store a data set") from exc

    @_own_errors()
    def volume_of(self, name: str) -> str | None:
        """The volume the server's listing shows for `name`; None when no row says so."""
        self._switch("SEQ")
        lines: list[str] = []
        try:
            self._ftp.retrlines(f"LIST {_quoted(name)}", lines.append)
        except (ftplib.error_perm, ftplib.error_temp):
            return None
        rows = [line for line in lines if line.strip()]
        # The volume is the first column of both listing headers the parser knows.
        return rows[1].split()[0] if parse_dataset_entry(rows, name).location == "online" else None

    def submit(self, lines: list[str]) -> str:
        """Send one job, once, and return its number. `NotSent`: the server has nothing of it. `ReplyLost`: it may
        have the job. The session reads nothing after it until `back_to_data_sets`."""
        self._mode = None
        try:
            self._require("FILETYPE=JES")
        except ZosBackendError as exc:
            raise NotSent(None) from exc
        try:
            reply = self._store(_quoted(f"{self._system.prefix}.JOB"), lines)
        except NotSent:
            raise
        except Exception as exc:
            # Whatever ended it, some of the job may be there. A refusal after the text went out is no proof that none of it reached the internal reader.
            log(f"the reply to a submit was lost or was no confirmation reply_code={_reply_code(exc)}")
            raise ReplyLost(answered=_reply_code(exc) is not None) from exc
        known = _KNOWN_AS_RE.search(reply)
        if known is None or batch_job_number(known[1].upper()) is None:
            log("the reply to a submit names no job")
            raise ReplyLost(answered=True)
        return listed_job_id(known[1].upper())

    def find(self, name: str, job_id: str, within_s: float = 0.0) -> str | None:
        """Not known: over FTP a job is asked for by its number only."""
        return None

    @property
    def jobs_refused(self) -> bool:
        return any(verb != "SITE" and mode == "FILETYPE=JES" for verb, mode in self._ftp.refused)

    def said(self, exc: BaseException | None = None) -> Said | None:
        reply = str(self._ftp.said)
        if silent(exc) or _GOES_AWAY_RE.match(reply):
            return None
        failed = reply.startswith(("4", "5")) or exc is not None and not isinstance(exc, ReplyLost)
        return next((said for said, words in _SAID if words.search(reply)), Said.REFUSED) if failed else None

    def back_to_data_sets(self) -> None:
        """After a submit. Not confirmed, the session reads nothing more, and `usable` says so."""
        with contextlib.suppress(ZosBackendError):
            self._require("FILETYPE=SEQ")
            self._mode = "SEQ"

    @property
    def usable(self) -> bool:
        return self._mode is not None

    def kept(self) -> tuple[DatasetRow, ...]:
        """Every data set under the prefix. An incomplete list is an error: the count of kept jobs rests on it."""
        self._switch("SEQ")
        try:
            listing = self._reader.list_datasets(f"{self._system.prefix}.**")
        except SourceNotFound:
            return ()
        if listing.stopped or listing.left_out:
            raise UpstreamError("the list of kept jobs could not be read whole")
        return listing.rows

    def under(self, path: str) -> tuple[tuple[str, ...], bool]:
        """The data sets under `path`, and whether the list came to its end. After one that was cut the session is over."""
        self._switch("SEQ")
        try:
            listing = self._reader.list_datasets(f"{path}.**")
        except SourceNotFound:
            return (), True
        if listing.stopped:
            self._mode = None
        return tuple(row.name for row in listing.rows), not listing.stopped

    def read(self, name: str, max_bytes: int) -> list[str]:
        """The lines of a data set, at most `max_bytes` of it, without trailing blanks."""
        self._switch("SEQ")
        return _lines(self._reader.read_dataset(name, None, max_bytes=max_bytes).data)

    def each_line(self, name: str, on_line: Callable[[str], bool], max_bytes: int) -> End:
        """Every line of a data set to `on_line` until it returns False, `max_bytes` came or the running call's time is
        over. After any end but `WHOLE` the session is over, and an error means as little as `NOT_READ`: what
        `on_line` got until then is a piece."""
        self._switch("SEQ")

        def stream(on_chunk: Callable[[bytes], bool], deadline: float) -> bool:
            return self._reader.stream_dataset(name, None, on_chunk, deadline=deadline,
                                               timeout_s=self._system.timeout_s) == "complete"

        try:
            return self._each(stream, on_line, max_bytes)
        except UpstreamError as exc:
            if _in_use(exc):
                raise InUse(str(exc)) from exc
            raise

    def _each(self, stream: Callable[[Callable[[bytes], bool], float], bool], on_line: Callable[[str], bool],
              max_bytes: int) -> End:
        call = current_call_deadline()
        left = self._system.timeout_s if call is None else call.remaining()
        rest = b""
        size = 0
        going = True

        def on_chunk(chunk: bytes) -> bool:
            nonlocal rest, size, going
            size += len(chunk)
            *whole, rest = (rest + chunk).split(b"\n")
            going = all(on_line(line.decode("latin-1").rstrip("\r ")) for line in whole) and size <= max_bytes
            return going

        if not stream(on_chunk, time.monotonic() + left):
            self._mode = None
            return End.NOT_READ if going else End.CUT
        if rest:
            on_line(rest.decode("latin-1").rstrip("\r "))
        return End.WHOLE

    @_own_errors()
    def named(self, name: str) -> tuple[list[str], bool]:
        self._switch("JES")
        lines: list[str] = []
        user = self._system.user.name
        if not name.startswith(user):  # as in `_switch`
            with contextlib.suppress(ftplib.Error):
                site_reply(self._ftp, f"JESJOBNAME={name}")
        filtered = self._ftp.said
        try:
            said = _list(self._ftp, "LIST", lines.append)
        except ftplib.error_perm:
            if self.said() is not Said.NOTHING:
                raise
            said = self._ftp.said
        said = " ".join(said.split()).upper()
        held = _FILTERS_RE.search(said)
        if held and not fnmatch.fnmatchcase(name, held[1]):  # these are other jobs, and what was said of the filter is the refusal
            self._ftp.said = filtered
            raise UpstreamError("the filter for the jobs of a name was refused")
        if not name.startswith(user):
            with contextlib.suppress(ftplib.Error):
                site_reply(self._ftp, f"JESJOBNAME={self._system.job_prefix}*")
        rows = [_parse_job_line(line) for line in lines if _names_a_job(line)]
        if rows and not any(map(_is_level2_header, lines)):
            raise UpstreamError("the list of jobs has no heading, so its columns are not known")
        return ([row["job_id"] for row in rows if row and row["batch"] and (row["name"], row["owner"]) == (name, user)],
                held is not None and held[2] == "ALL" and held[3] in (user, "*") and None not in rows and "JESENTRYLIMIT" not in said)

    @_own_errors()
    def spool_job(self, number: str, name: str) -> SpoolJob | None:
        """The job JES lists under `number`, or None: it is not there, or not for this user to see, which the server
        does not always tell apart. `NotOurs` when its name is not `name`, the one it was sent with."""
        self._switch("JES")
        lines: list[str] = []
        try:
            reply = _list(self._ftp, f"LIST {number}", lines.append)
        except ftplib.error_perm as exc:
            if _reply_code(exc) != "550" or _GOES_AWAY_RE.match(str(exc)):
                raise
            return None
        rows = [row for line in lines if (row := _parse_job_line(line)) and same_batch_job(row["job_id"], number)]
        if not rows:
            if any(map(_names_a_job, lines)):
                raise UpstreamError("the job's row could not be read")
            return None
        if not any(map(_is_level2_header, lines)):
            raise UpstreamError("the list of jobs has no heading, so its columns are not known")
        if rows[0]["name"] != name:
            raise NotOurs
        files: dict[str, int] = {}
        by_step: dict[tuple[str, str, str], tuple[int, ...]] = {}
        for line in lines:
            if found := _parse_spool_table_line(line):
                files[found.ddname] = found.spool_id  # of two with one name, the later: a job that was started again has written both
                key = (found.step, found.within, found.ddname)
                by_step[key] = (*by_step.get(key, ()), found.spool_id)
        unread, cut = _files_left_out(lines, reply)
        if (unread or cut) and not self._told:
            self._told = True  # once: a job is looked at every few seconds
            log(f"job={number} the list of its files is not whole: rows not read: {unread}, cut by the server: {cut}")
        abend = listed_abend(rows[0]["completion"] or "")
        return SpoolJob(number, rows[0]["status"], rows[0]["completion"], files, told=JobLog((), False, abend=abend) if abend else None,
                        by_step=by_step, whole=not (unread or cut))

    def each_spool_line(self, job: SpoolJob, ddname: str, on_line: Callable[[str], bool], max_bytes: int) -> End:
        """`each_line` of one output file of a job that `spool_job` found."""
        self._switch("JES")

        def stream(on_chunk: Callable[[bytes], bool], deadline: float) -> bool:
            return self._reader.stream_spool(job.number, str(job.files[ddname]), on_chunk, deadline=deadline,
                                             timeout_s=self._system.timeout_s).complete

        return self._each(stream, on_line, max_bytes)

    def delete_output(self, job: SpoolJob) -> bool:
        """Delete all output of a job. Never for a job that has not ended: there the same command cancels it."""
        if not job.ended:
            return False
        self._switch("JES")
        try:
            self._ftp.delete(job.number)
        except ftplib.Error:
            return False
        return True

    @_own_errors()
    def delete(self, name: str) -> bool:
        self._switch("SEQ")
        try:
            self._ftp.delete(_quoted(name))
        except (ftplib.error_perm, ftplib.error_temp):
            return False  # gone already, or in use: the next cleaning finds it
        return True


def _list(ftp: Any, command: str, on_line: Callable[[str], Any]) -> str:
    """A LIST that finds nothing can be answered at once with its final reply (IP User's Guide, "JES examples"), where
    ftplib would wait for another one. What the server said before the list and after it."""
    before, send, said = vars(ftp).get("sendcmd"), ftp.sendcmd, list[str]()

    def watched(sent: str) -> str:
        reply: str = send(sent)
        if sent == command:
            said.append(reply)
            if reply.startswith("2"):
                raise _OnlyReply
        return reply

    ftp.sendcmd = watched
    try:
        said.append(ftp.retrlines(command, on_line))
    except _OnlyReply:
        pass
    finally:
        if before is None:
            del ftp.sendcmd
        else:
            ftp.sendcmd = before
    return "\n".join(said)


def _lines(data: bytes) -> list[str]:
    lines = [line.rstrip("\r ") for line in data.decode("latin-1").split("\n")]
    return lines[:-1] if lines and not lines[-1] else lines
