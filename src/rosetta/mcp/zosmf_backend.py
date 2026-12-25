# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The z/OSMF connection behind ``ZosBackend`` (ADR-0012 as amended, proposed 2026-12-25): reads only.

z/OSMF is z/OS's own HTTPS service. One service user logs on once, at the authentication service, inside the
logon breaker that the FTP connection uses too; every other request carries the token of that logon. The
server's certificate is always checked. No redirect is followed. Each request has one total time and
each answer one most size. Nothing is recalled: every request that could open a data set forbids it.

It was written from IBM's books and tested with a stand-in only, never with a real z/OSMF. So it reads the few
fields it needs, ignores all others, and names what it did not understand in one log line by status, numbers
and field names, never with text of the server, a name that was asked for, the password or the token."""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import math
import re
import socket
import ssl
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from typing import Any, Final, Self

from rosetta import call_parts
from rosetta.mcp.backend import (
    LOGON_MAY_COUNT,
    UNKNOWN_ENTRY,
    ByteRead,
    DatasetAttributes,
    DatasetListing,
    DatasetRow,
    JobDetail,
    JobListing,
    JobRecord,
    ListingForm,
    LogonFailed,
    MemberListing,
    MemberRow,
    SourceNotFound,
    SpoolFileInfo,
    SpoolReadResult,
    StreamEnd,
    Timeout,
    TlsError,
    UpstreamError,
    ZosBackendError,
)
from rosetta.mcp.bridge import FTPConfig, LogonBreaker, current_call_deadline
from rosetta.mcp.ftp_backend import _shut, build_verified_tls_context
from rosetta.zos_names import batch_job_number, matches_dataset_pattern

JOBS_MAX: Final = 1000  # the most a job list can hold; nothing in it says that it was cut
# The most bytes of an answer: of one that reports a fault, and of a list by the rows that were asked for.
REPORT_MAX_BYTES: Final = 64 * 1024
ROW_MAX_BYTES: Final = 2 * 1024
_CHUNK: Final = 8192
_SAID_MAX: Final = 5  # lines of one call about answers that were not understood
_LOGON_PATH: Final = "/zosmf/services/authenticate"
_CSRF: Final = {"X-CSRF-ZOSMF-HEADER": "1"}  # without this header z/OSMF refuses every request
_NO_RECALL: Final = {"X-IBM-Migrated-Recall": "error"}
_DISK = re.compile(r"33[389]0|9345")
_TAPE = re.compile(r"3[45]\d\d.*")
_VOLUME = re.compile(r"[A-Z0-9#$@]{1,6}")
_MEMBER = re.compile(r"[A-Z#$@][A-Z0-9#$@]{0,7}")
_JOB_WORD = re.compile(r"[A-Z0-9#$@]{1,8}")
_STATUS = re.compile(r"[A-Z ]{1,16}")
# How a job ended, in the words z/OSMF documents beside its codes.
_END_WORDS: Final = frozenset({"CANCELED", "CONV ABEND", "CONV ERROR", "JCL ERROR", "SEC ERROR", "SYS FAIL"})
# Every field that is read of any answer. All others are dropped while the answer is parsed.
_FIELDS: Final = frozenset({
    "items", "moreRows", "dsname", "migr", "vol", "dev", "recfm", "lrecl", "blksz", "dsorg",
    "member", "m4date", "mtime", "cnorc", "amode", "rmode",
    "jobname", "jobid", "owner", "status", "retcode", "id", "ddname", "byte-count",
    "category", "rc", "reason", "details", "returnCode", "reasonCode", "zosmf_version", "zos_version",
})


class _Connection(http.client.HTTPConnection):
    """The connection of one request. When its time is over a timer shuts the socket, so a server that sends
    a byte now and then holds no call longer. TLS always, with the certificate and its name checked."""

    def __init__(self, host: str, port: int, tls: ssl.SSLContext, limit_s: float) -> None:
        super().__init__(host, port, timeout=limit_s)
        self._tls_context = tls
        self.over = False
        self.tls_version: str | None = None
        self._timer = self._armed(limit_s)

    def _armed(self, limit_s: float) -> threading.Timer:
        timer = threading.Timer(limit_s, self._cut)
        timer.daemon = True
        timer.start()
        return timer

    def _cut(self) -> None:
        self.over = True
        _shut(self.sock)

    def start_again(self, limit_s: float) -> None:
        """A new total time from now on."""
        self._timer.cancel()
        if self.over:
            raise TimeoutError("the request's time was over")
        if self.sock is not None:
            self.sock.settimeout(limit_s)
        self._timer = self._armed(limit_s)

    def connect(self) -> None:
        plain = socket.create_connection((self.host, self.port), self.timeout)
        try:
            plain.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            secured = self._tls_context.wrap_socket(plain, server_hostname=self.host, do_handshake_on_connect=False)
        except BaseException:
            plain.close()
            raise
        self.sock = secured
        if self.over:  # the timer had no socket to shut yet
            _shut(secured)
        secured.do_handshake()
        self.tls_version = secured.version()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self._timer.cancel()
        self.close()


class ZosmfService:
    """What the process keeps for its one z/OS user: the settings, the checked TLS and the token between calls."""

    def __init__(self, config: FTPConfig, breaker: LogonBreaker) -> None:
        self.config = config
        self._breaker = breaker
        self._tls = build_verified_tls_context(config.ca_file)
        self._turn = threading.Lock()
        self._token: str | None = None

    def __repr__(self) -> str:
        return "ZosmfService()"

    def why_stopped(self) -> str | None:
        """Why no logon is sent, None while one may be."""
        return self._breaker.why_stopped()

    def open(self, _config: FTPConfig | None = None) -> ZosmfSession:
        """A session for one call, with a token: the bridge's `connect`."""
        return ZosmfSession(self)

    def left(self, most_s: float) -> float:
        """Seconds the next wait may take: `most_s`, or what the running call has left."""
        call = current_call_deadline()
        seconds = most_s if call is None else min(most_s, call.remaining())
        if seconds <= 0:
            raise Timeout("the call's time was over")
        return seconds

    def connection(self, limit_s: float) -> _Connection:
        return _Connection(self.config.host, self.config.port, self._tls, limit_s)

    def greet(self) -> str | None:
        """Agree on TLS and check the certificate, and send nothing: the version of TLS."""
        with self.connection(self.config.timeout_s) as conn:
            try:
                conn.connect()
            except OSError as exc:
                raise _broken(conn, exc, checking=True) from exc
            return conn.tls_version

    def token(self, spent: str | None = None) -> tuple[str, bool]:
        """(the token, whether this call logged on for it). One logon serves all calls that wait for one;
        `spent` is the token that the server no longer takes."""
        if not self._turn.acquire(timeout=self.left(self.config.timeout_s)):
            raise Timeout("no logon in time")
        try:
            if self._token is not None and self._token != spent:
                return self._token, False
            self._token = None
            self._token = self._log_on()
            return self._token, True
        finally:
            self._turn.release()

    def _log_on(self) -> str:
        """The one place that sends the password. Only a token is a success. Whatever else is answered may be a
        refusal that the security product counted, so it stops further logons; only 503, the service is
        not available, says that nobody judged the password. No answer counts as the FTP logon's does."""
        config = self.config
        with (self._breaker.logon_slot(wait_s=self.left(config.timeout_s)),
              self.connection(self.left(config.timeout_s)) as conn):
            sent = False
            try:
                conn.connect()
                self.left(1.0)
                # From here the answer is waited for past the call's own time: a refusal has to be counted.
                conn.start_again(config.timeout_s)
                user = base64.b64encode(f"{config.user}:{config.password}".encode()).decode("ascii")
                sent = True
                conn.request("POST", _LOGON_PATH, headers={**_CSRF, "Authorization": f"Basic {user}", "Content-Length": "0"})
                reply = conn.getresponse()
            except (OSError, http.client.HTTPException) as exc:
                if sent:
                    exc.add_note(LOGON_MAY_COUNT)
                raise _broken(conn, exc, checking=not sent) from exc
            token = _token_of(reply) if reply.status == 200 else None
            if token is not None:
                return token
            # Inside the breaker's block, which takes an end without an exception for a success.
            report = _report(reply)
            numbers = " ".join(f"{name}={report[name]}" for name in ("returnCode", "reasonCode") if type(report.get(name)) is int)
            _say(f"mcp bridge: the z/OSMF logon got no token: status={reply.status} {numbers}".rstrip())
            if reply.status == 503:
                raise UpstreamError("z/OSMF is not available")
            raise LogonFailed("z/OSMF logon failed")


class ZosmfSession:
    """The work of one call: one request at a time, each with a connection of its own."""

    def __init__(self, service: ZosmfService) -> None:
        self._service = service
        self._config = service.config
        self._token, self._logged_on = service.token()
        self._names: dict[str, tuple[str, str]] = {}  # job number asked for -> its name and number as listed
        self._said: set[str] = set()
        self.fault: dict[str, int | str] = {}  # the numbers of the last answer with an error status, for the site check

    # ---- one request

    def _unclear(self, what: str, **facts: object) -> None:
        """One line for the operator on an answer that was not understood."""
        shown = " ".join(f"{name}={re.sub(r'[^A-Za-z0-9 ._*?-]', '?', str(value))[:40]}" for name, value in facts.items() if value is not None)
        line = f"mcp bridge: z/OSMF answer not understood: {what} {shown}".rstrip()
        if line not in self._said and len(self._said) < _SAID_MAX:
            self._said.add(line)
            _say(line)

    @contextlib.contextmanager
    def _ask(self, what: str, path: str, *, limit_s: float | None = None, headers: dict[str, str] | None = None
             ) -> Iterator[tuple[http.client.HTTPResponse, _Connection]]:
        """The answer to one GET. A spent token is replaced once, unless this call has logged on already; a
        connection that broke before any answer is tried once more. Nothing else is asked for twice."""
        tried = False
        while True:
            wait = self._service.left(self._config.timeout_s if limit_s is None else limit_s)
            call_parts.enter("source")
            with self._service.connection(wait) as conn:
                checking = True
                try:
                    conn.connect()
                    checking = False
                    conn.request("GET", path, headers={
                        **_CSRF, "Cookie": self._token, "X-IBM-Response-Timeout": str(max(5, min(600, math.ceil(wait)))), **(headers or {})})
                    reply = conn.getresponse()
                except (OSError, http.client.HTTPException) as exc:
                    fault = _broken(conn, exc, checking=checking)
                    if tried or not isinstance(fault, UpstreamError):
                        raise fault from exc
                    tried = True
                    continue
                if reply.status == 401 and not self._logged_on:
                    self._token, self._logged_on = self._service.token(self._token)
                    continue
                if reply.status not in (200, 204, 206):
                    raise self._fault(what, reply)
                call_parts.enter("transfer")
                try:
                    yield reply, conn
                except (OSError, http.client.HTTPException) as exc:
                    raise _broken(conn, exc) from exc
                return

    def _fault(self, what: str, reply: http.client.HTTPResponse) -> ZosBackendError:
        """An answer with an error status, by its numbers. "Not found" is said only where the report itself says
        that the name is not there, or that this user may not have it; anything else is a failed request."""
        report = _report(reply)
        category, rc, reason = key = tuple(report[name] if type(report.get(name)) is int else None for name in ("category", "rc", "reason"))
        details = report.get("details")
        self.fault = {name: value for name, value in (
            ("http_status", reply.status), ("category", category), ("rc", rc),
            ("reason_code", None if reason is None else f"{reason & 0xFFFFFFFF:08X}")) if value is not None}
        denied = isinstance(details, list) and any("AUTHORIZATION FAILED" in str(line).upper() for line in details)
        if what in ("jobs", "job files", "job log"):
            if key in ((6, 4, 10), (6, 4, 12), (6, 12, 1)):  # no such job, no such file, not permitted
                return SourceNotFound("no such job or file, or not permitted")
        elif denied or key == (6, 8, 0x20C) or (reply.status == 404 and category == 6):
            return SourceNotFound("no such name, or not permitted")
        self._unclear(what, status=reply.status, category=category, rc=rc, reason=self.fault.get("reason_code"),
                      txid=reply.getheader("X-IBM-Txid"))
        if key == (2, 4, 1):
            return Timeout("z/OSMF's own wait was over")
        fault = UpstreamError("z/OSMF request failed")
        # It may be a refusal in a form that is not known: the limits on refused names count it.
        fault.name_refused = category == 4 or reply.status == 403
        return fault

    def _document(self, what: str, path: str, rows: int, headers: dict[str, str] | None = None) -> Any:
        """The JSON of one answer; None when it says that there is nothing (204)."""
        most = REPORT_MAX_BYTES + rows * ROW_MAX_BYTES
        with self._ask(what, path, headers=headers) as (reply, conn):
            body = reply.read(most + 1)
            if conn.over:
                raise TimeoutError("the answer was cut")
            if reply.status == 204:
                return None
            document = _json_or_none(body) if len(body) <= most else None
            if document is None:
                self._unclear(what, status=reply.status, field="size" if len(body) > most else "body", bytes=len(body))
                raise UpstreamError("z/OSMF answer is no JSON of the size asked for")
            return document

    def _items(self, what: str, path: str, key: str, rows: int, headers: dict[str, str] | None = None
               ) -> tuple[list[dict[str, Any]], int, bool]:
        """(the rows that have a name, how many have none, whether more follow)."""
        document = self._document(what, path, rows, {"X-IBM-Max-Items": str(rows), "X-IBM-Attributes": "base", **(headers or {})})
        if document is None:
            return [], 0, False
        items = document.get("items") if isinstance(document, dict) else None
        if not isinstance(items, list):
            self._unclear(what, field="items")
            raise UpstreamError("z/OSMF list has no rows")
        named = [item for item in items if isinstance(item, dict) and isinstance(item.get(key), str)]
        if len(named) < len(items):
            self._unclear(what, field=key, rows=len(items) - len(named))
        return named, len(items) - len(named), document.get("moreRows") is True or len(items) >= rows

    # ---- the directory

    def _entry(self, row: dict[str, Any]) -> DatasetAttributes:
        """On disk only when three fields say so: not migrated, one volume, a disk unit."""
        migrated, volume, unit = _text(row, "migr"), _text(row, "vol"), _text(row, "dev")
        if migrated == "YES" or volume in ("MIGRAT", "ARCIVE"):
            return DatasetAttributes(location="not_online")
        if migrated != "NO" or not _VOLUME.fullmatch(volume) or not _DISK.fullmatch(unit):
            if volume != "*VSAM*" and not _TAPE.fullmatch(unit):
                self._unclear("data set entry", migr=migrated or "none", vol="given" if volume else "none", dev=unit or "none")
            return UNKNOWN_ENTRY
        lrecl, blksize = (int(size) if re.fullmatch(r"\d{1,9}", size := _text(row, name), re.ASCII) else None for name in ("lrecl", "blksz"))
        return DatasetAttributes("online", _text(row, "recfm") or None, lrecl, blksize, _text(row, "dsorg") or None)

    def describe_dataset(self, name: str) -> DatasetAttributes:
        query = urllib.parse.urlencode({"dslevel": name, "start": name})
        rows, unread, _ = self._items("data set entry", f"/zosmf/restfiles/ds?{query}", "dsname", 2)
        for row in rows:
            if _text(row, "dsname") == name:
                return self._entry(row)
        if unread:
            raise UpstreamError("the data set's row could not be read")
        raise SourceNotFound("no such data set")

    def list_datasets(self, pattern: str) -> DatasetListing:
        """z/OSMF adds ".**" to every pattern. A last `*` or `**` of ours is covered by that, so it is not sent;
        a name that fits only the added part is dropped here and is no row that could not be read."""
        level = urllib.parse.urlencode({"dslevel": re.sub(r"(\.\*{1,2})+$", "", pattern)})
        rows, unread, more = self._items("data set list", f"/zosmf/restfiles/ds?{level}", "dsname", self._config.listing_max_lines)
        fitting = tuple(DatasetRow(name, self._entry(row)) for row in rows if matches_dataset_pattern(pattern, name := _text(row, "dsname")))
        if not fitting and not more and not unread:
            raise SourceNotFound("no data set fits the pattern")
        return DatasetListing(fitting, len(rows) + unread, unread, "line_cap" if more else None)

    def list_members(self, library: str, prefix: str | None) -> MemberListing:
        path = f"/zosmf/restfiles/ds/{_quoted(library)}/member"
        if prefix:
            path += f"?{urllib.parse.urlencode({'pattern': prefix + '*'})}"
        items, unread, more = self._items("member list", path, "member", self._config.listing_max_lines, _NO_RECALL)
        rows: list[MemberRow] = []
        load = False
        for item in items:
            name = _text(item, "member")
            if not _MEMBER.fullmatch(name):
                unread += 1
                continue
            load = load or "amode" in item or "rmode" in item  # only a library of programs has them
            changed, lines = f"{item.get('m4date')} {item.get('mtime')}", item.get("cnorc")
            known = re.fullmatch(r"\d{4}/\d\d/\d\d \d\d:\d\d", changed, re.ASCII) is not None
            rows.append(MemberRow(name, changed if known else None, lines if known and type(lines) is int else None))
        total = len(items) + (unread - (len(items) - len(rows)))
        if not rows:
            return MemberListing("unrecognized" if unread else "empty", (), total, unread, more)
        form: ListingForm = "load" if load else "statistics" if any(row.changed for row in rows) else "names"
        return MemberListing(form, tuple(rows), total, unread, more)

    # ---- content

    def _text_of(self, what: str, path: str, accept: Callable[[bytes], bool], limit_s: float, headers: dict[str, str]) -> StreamEnd | None:
        """Send a text into `accept` as UTF-8. "complete" only when the answer itself proves its end, by its
        length or its last chunk; None for one that ended and has neither. `http.client` raises on an answer
        cut before its end. A character that the code page lacks arrives as SUB: it is marked as unreadable."""
        received = False
        with self._ask(what, path, limit_s=limit_s, headers={"Content-Type": "text/plain; charset=UTF-8", **headers}) as (reply, conn):
            proven = reply.length is not None or reply.chunked
            try:
                while chunk := reply.read1(_CHUNK):
                    received = True
                    if not accept(chunk.replace(b"\x1a", b"\xef\xbf\xbd")):
                        return "stopped"
            except (OSError, http.client.HTTPException):
                if conn.over and received:
                    return "deadline"
                raise
            if conn.over:  # a cut connection can read as an end
                if received:
                    return "deadline"
                raise TimeoutError("the answer did not start in time")
            if reply.length:  # `read1` ends quietly on a short answer
                raise http.client.IncompleteRead(b"")
            if not proven:
                self._unclear(what, field="Content-Length")
                return None
            return "complete"

    def _data_set(self, dataset: str, member: str | None) -> tuple[str, dict[str, str]]:
        page = self._config.code_page
        path = f"/zosmf/restfiles/ds/{_quoted(dataset)}" + (f"({_quoted(member)})" if member else "")
        return path, {**_NO_RECALL, "X-IBM-Data-Type": f"text;fileEncoding={page}" if page else "text"}

    def read_dataset(self, dataset: str, member: str | None, *, max_bytes: int) -> ByteRead:
        data = bytearray()

        def accept(chunk: bytes) -> bool:
            room = max_bytes - len(data)
            data.extend(chunk[:room])
            return len(chunk) <= room

        path, headers = self._data_set(dataset, member)
        ended = self._text_of("data set", path, accept, self._config.timeout_s, headers)
        if ended == "deadline":
            raise Timeout("the data set did not end in time")
        return ByteRead(bytes(data), ended != "complete")

    def stream_dataset(
        self, dataset: str, member: str | None, on_chunk: Callable[[bytes], bool], *, deadline: float,
        timeout_s: float = 15.0, clock: Callable[[], float] = time.monotonic,
    ) -> StreamEnd:
        path, headers = self._data_set(dataset, member)
        ended = self._text_of("data set", path, on_chunk, deadline - clock(), headers)
        if ended is None:  # its reader would take it for the end of the data set
            raise UpstreamError("the answer does not say where it ends")
        return ended

    def read_uss(self, path: str, *, max_bytes: int) -> ByteRead:
        raise UpstreamError("z/OS UNIX files are not read")

    # ---- jobs

    def _job_rows(self, **query: str) -> tuple[list[dict[str, Any]], int, bool]:
        """(the rows that name a job, how many do not, whether the list may be cut)."""
        document = self._document("jobs", f"/zosmf/restjobs/jobs?{urllib.parse.urlencode({**query, 'max-jobs': JOBS_MAX})}", JOBS_MAX)
        if document is None:
            return [], 0, False
        if not isinstance(document, list):
            self._unclear("jobs", field="body")
            raise UpstreamError("z/OSMF job list is no list")
        rows = [row for row in document if isinstance(row, dict) and all(_JOB_WORD.fullmatch(_text(row, name)) for name in ("jobname", "jobid", "owner"))]
        if len(rows) < len(document):
            self._unclear("jobs", field="jobname, jobid or owner", rows=len(document) - len(rows))
        return rows, len(document) - len(rows), len(document) >= JOBS_MAX

    @staticmethod
    def _record(row: dict[str, Any]) -> JobRecord:
        """A job in the words that the FTP connection uses, so that one job reads alike on both."""
        ended, status, number = _text(row, "retcode"), _text(row, "status"), _text(row, "jobid")
        shown: str | None = None
        as_listed = False
        if found := re.fullmatch(r"CC (\d{1,5})", ended, re.ASCII):
            shown = f"RC={found[1]}"
        elif found := re.fullmatch(r"ABEND ?(?:S([0-9A-F]{3})|(U\d{4}))", ended, re.ASCII):
            shown = f"ABEND={found[1] or found[2]}"
        elif ended and ended != "NULL":
            as_listed, shown = ended not in _END_WORDS, re.sub(r"[^A-Z0-9 =.,:()/+*_#$@-]", "?", ended)[:40]
        return JobRecord(_text(row, "jobname"), number, _text(row, "owner"), status if _STATUS.fullmatch(status) else "UNKNOWN",
                         shown, as_listed, batch=batch_job_number(number) is not None)

    def _by_number(self, job_id: str) -> tuple[list[dict[str, Any]], int, bool]:
        """A job by its number, in the form asked for and then in the other one (JOB00123, J0000123)."""
        number = batch_job_number(job_id)
        forms = [job_id] if number is None else dict.fromkeys([job_id, f"JOB{number:05d}", f"J{number:07d}"])
        unread, cut = 0, False
        for form in forms:
            if len(form) > 8:
                continue
            rows, more_unread, more_cut = self._job_rows(owner="*", jobid=form)
            unread, cut = unread + more_unread, cut or more_cut
            if rows:
                return rows, unread, cut
        return [], unread, cut

    def list_jobs(
        self, *, job_name: str | None = None, owner: str | None = None, job_id: str | None = None,
        on_job: Callable[[JobRecord], bool],
    ) -> JobListing:
        rows, unread, cut = self._by_number(job_id) if job_id else self._job_rows(owner=owner or "*", prefix=job_name or "*")
        for row in rows:
            if not on_job(self._record(row)):
                break
        return JobListing(unread, cut)

    def describe_job(self, job_id: str) -> JobDetail:
        rows, unread, _ = self._by_number(job_id)
        if not rows:
            raise UpstreamError("the job's row could not be read") if unread else SourceNotFound("no such job")
        job = self._record(rows[0])
        self._names[job.job_id] = (job.name, job.job_id)
        files = self._document("job files", f"{_job_path(job.name, job.job_id)}/files", JOBS_MAX)
        if not isinstance(files, list):
            self._unclear("job files", field="body")
            raise UpstreamError("z/OSMF list of a job's files is no list")
        found = tuple(
            SpoolFileInfo(row["id"], _text(row, "ddname"), row["byte-count"] if type(row.get("byte-count")) is int else None)
            for row in files if isinstance(row, dict) and type(row.get("id")) is int and _JOB_WORD.fullmatch(_text(row, "ddname")))
        if len(found) < len(files):
            self._unclear("job files", field="id or ddname", rows=len(files) - len(found))
        return JobDetail(job, found, server_limit=len(found) < len(files))

    def stream_spool(
        self, job_id: str, spool_id: str, on_chunk: Callable[[bytes], bool], *, deadline: float | None = None,
        timeout_s: float = 15.0, clock: Callable[[], float] = time.monotonic,
    ) -> SpoolReadResult:
        if job_id not in self._names:
            self.describe_job(job_id)
        query = f"?{urllib.parse.urlencode({'mode': 'text', 'fileEncoding': self._config.code_page})}" if self._config.code_page else ""
        ended = self._text_of("job log", f"{_job_path(*self._names[job_id])}/files/{int(spool_id)}/records{query}", on_chunk,
                              timeout_s if deadline is None else deadline - clock(), {})
        return SpoolReadResult(complete=ended == "complete")

    # ---- the rest

    def release(self) -> tuple[str | None, str | None]:
        """(z/OSMF's version, z/OS's version), None where the answer gives none: the site check asks for them."""
        document = self._document("info", "/zosmf/info", 1)
        found = [value if isinstance(document, dict) and isinstance(value := document.get(name), str)
                 and re.fullmatch(r"[A-Za-z0-9.]{1,16}", value) else None for name in ("zosmf_version", "zos_version")]
        return found[0], found[1]

    def close(self) -> None:
        """Nothing to end: each request closed its connection, and the token serves the next call."""


def _say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _broken(conn: _Connection, exc: Exception, *, checking: bool = False) -> ZosBackendError:
    """What a request that got no whole answer is; `checking`: it ended before TLS was agreed."""
    if conn.over or isinstance(exc, TimeoutError):
        return Timeout("z/OSMF did not answer in time")
    if checking and isinstance(exc, ssl.SSLError):
        return TlsError("z/OSMF server verification failed")
    return UpstreamError("the connection to z/OSMF broke")


def _known(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    return {name: value for name, value in pairs if name in _FIELDS}


def _json_or_none(body: bytes) -> Any:
    try:
        return json.loads(body, object_pairs_hook=_known)
    except (ValueError, RecursionError):
        return None


def _report(reply: http.client.HTTPResponse) -> dict[str, Any]:
    """The error report of an answer, empty when it has none that can be read."""
    try:
        document = _json_or_none(reply.read(REPORT_MAX_BYTES))
    except (OSError, http.client.HTTPException):
        return {}
    return document if isinstance(document, dict) else {}


def _token_of(reply: http.client.HTTPResponse) -> str | None:
    """The cookie that is the token, as "name=value"; never logged."""
    cookies = [line.partition(";")[0].strip() for line in reply.headers.get_all("Set-Cookie") or ()]
    for name in ("LtpaToken2", "jwtToken"):
        for cookie in cookies:
            if re.fullmatch(rf"{name}=[!-+\--:<-~]{{1,8192}}", cookie):  # printable, no blank, comma or semicolon
                return cookie
    return None


def _text(row: dict[str, Any], name: str) -> str:
    value = row.get(name)
    return value.strip().upper() if isinstance(value, str) else ""


def _quoted(name: str) -> str:
    return urllib.parse.quote(name, safe="")  # #, $ and @ must be encoded


def _job_path(name: str, number: str) -> str:
    return f"/zosmf/restjobs/jobs/{_quoted(name)}/{_quoted(number)}"
