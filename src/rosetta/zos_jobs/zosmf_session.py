"""The jobs' user over z/OSMF, a `JobConnection` (ADR-0027 as amended, proposed 2026-12-25): one request for each step.

It reads as the reads of this process do: with their client, their token and their count of refused logons. What changes the
system is here and nowhere in `rosetta.mcp`: a data set is created, written or deleted, a job is submitted, its output is deleted.
None of these requests is sent twice, but for one that got status 401: nobody was let in, so nothing was done, and it is sent once more
with a new token. A submit is not even then.

It was written from IBM's books and tested with a stand-in only, never with a real z/OSMF. So an answer that is no confirmation is told
as none, a refusal is named by numbers in the operator's log, and what the books leave open is not concluded from.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import re
import time
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final, NamedTuple

from rosetta.mcp.backend import (
    DatasetRow,
    LogonFailed,
    SourceNotFound,
    UpstreamError,
    ZosBackendError,
)
from rosetta.mcp.bridge import _LogonBreakerOpen, current_call_deadline
from rosetta.mcp.zosmf_backend import (
    _CSRF,
    _JSON,
    Refusal,
    ZosmfService,
    ZosmfSession,
    _broken,
    _Connection,
    _is,
    _job_path,
    _quoted,
    _report,
    _text,
)
from rosetta.zos_jobs.connection import (
    RECORD_CHARS,
    DeletionAsked,
    End,
    InUse,
    NotOurs,
    NotSent,
    NotStored,
    ReplyLost,
    Said,
    SpoolJob,
    silent,
)
from rosetta.zos_jobs.joblog import JobLog, Step
from rosetta.zos_jobs.reports import Reason, Refused
from rosetta.zos_jobs.system import JobSystem
from rosetta.zos_names import batch_job_number, listed_job_id, same_batch_job

# Five tracks hold 3,490 records of 80 in blocks of 27,920, more than SOURCE_LINES_MAX.
_SOURCE: Final = {"dsorg": "PS", "alcunit": "TRK", "primary": 5, "secondary": 0, "recfm": "FB", "lrecl": RECORD_CHARS, "blksize": RECORD_CHARS * 349, "unit": "3390"}
# With these numbers z/OSMF says that the internal reader got no job: it is none, a header of ours does not fit the system's JES, or the user
# may not submit (6, 12, 2).
_NOTHING_SUBMITTED: Final = frozenset({(6, 4, 13), (6, 4, 16), (6, 4, 17), (6, 4, 31), (6, 12, 2)})
# The job is in, and only its status did not come in time.
_SUBMITTED: Final = (6, 8, 1)
# What the numbers of an error say, as far as the books have them (z/OSMF Programming Guide, "Error reporting categories"): the user may not read
# an output, submit, or have a job deleted, or not use the data set service or a file; there is no such job, output, member or data set.
_NOT_AUTHORIZED: Final = frozenset({(6, 12, 1), (6, 12, 2), (6, 12, 3), (3, 12, 1), (6, 8, 0x5B6F0002)})
_NOTHING: Final = frozenset({(6, 4, 10), (6, 4, 12), (6, 8, 0x20C), (6, 8, 0x1708020A)})
_WAIT_OVER: Final = (2, 4, 1)  # its own
_NOT_NOW: Final = frozenset({429, 502, 503, 504})  # who answers is not z/OS, or it has no time
_IN_USE_RE = re.compile(r"\bIN USE\b|\bALLOCATED TO ANOTHER\b|\bUSED EXCLUSIVELY\b")
# Every status there is. The book writes null for one that "cannot be determined", and that is no sign that a job still runs.
_STATUSES: Final = frozenset({"INPUT", "ACTIVE", "OUTPUT"})
_JCL_MAX_BYTES: Final = 64 * 1024
_FIND_AGAIN_S = 2.0
_CODE_RE = re.compile(r"CC ([0-9]{1,5})")
_ABEND_RE = re.compile(r"ABEND ?(S[0-9A-F]{3}|U[0-9]{4})")


class _Answer(NamedTuple):
    status: int
    document: dict[str, Any]  # empty when there is none that can be read
    txid: str | None

    @property
    def good(self) -> bool:
        return 200 <= self.status < 300

    @property
    def numbers(self) -> tuple[int | None, ...]:
        return tuple(value if type(value := self.document.get(name)) is int else None for name in ("category", "rc", "reason"))


@dataclass(frozen=True, slots=True)
class _ListedJob(SpoolJob):
    path: str = ""
    records: Mapping[int, object] = field(default_factory=dict)  # how many each output file holds, by its id


def _shown(line: bytes) -> str:
    return line.decode("utf-8", "replace").rstrip("\r ")


class ZosmfJobSession(ZosmfSession):
    """The work of one call. A data set request takes one of the process's few places and gives it back at once, so a job that is waited
    for holds none; a question about jobs takes none, because z/OSMF starts no address space for it."""

    job_text = "ASCII"  # which other characters its request takes, and with which header, only a real z/OSMF can show

    def __init__(self, system: JobSystem, service: ZosmfService) -> None:
        super().__init__(service)
        self._config = replace(service.config, code_page=system.code_page)
        self._system = system

    # ---- one request

    def _renew(self) -> None:
        try:
            super()._renew()
        except LogonFailed as exc:
            raise Refused(Reason.LOGON_REFUSED) from exc
        except _LogonBreakerOpen as exc:
            raise Refused(Reason.LOGON_STOPPED) from exc

    @contextlib.contextmanager
    def _place(self) -> Iterator[None]:
        call = current_call_deadline()
        slot = self._system.sessions.arrive(None if call is None else call.remaining()) if self._system.sessions else None
        try:
            if slot:
                slot.take()
        except TimeoutError as exc:
            raise Refused(Reason.NO_SESSION) from exc
        try:
            yield
        finally:
            if slot:
                slot.give_back()

    def _connected(self) -> _Connection:
        """A connection whose server is proven. An error means that not one byte of a request went out."""
        conn = self._service.connection(self._service.left(self._config.timeout_s))
        try:
            conn.connect()
        except OSError as exc:
            fault = _broken(conn, exc, checking=True)
            conn.__exit__()
            raise fault from exc
        return conn

    def _send(self, conn: _Connection, method: str, path: str, headers: Mapping[str, str], body: bytes | None) -> _Answer:
        conn.request(method, path, body=body, headers={**_CSRF, "Cookie": self._token, **headers})
        reply = conn.getresponse()
        return _Answer(reply.status, _report(reply) if _is(_JSON, reply) else {}, reply.getheader("X-IBM-Txid"))

    def _change(self, method: str, path: str, headers: Mapping[str, str] | None = None, body: bytes | None = None) -> _Answer:
        self.refusal = None
        while True:
            with self._connected() as conn:
                try:
                    answer = self._send(conn, method, path, headers or {}, body)
                except (OSError, http.client.HTTPException) as exc:
                    raise _broken(conn, exc) from exc
            if answer.status != 401 or self._logged_on:
                return answer
            self._renew()

    def _change_data_set(self, method: str, name: str, headers: Mapping[str, str] | None = None, body: bytes | None = None) -> _Answer:
        with self._place():
            return self._change(method, f"/zosmf/restfiles/ds/{_quoted(name)}", headers, body)

    def _not_done(self, what: str, answer: _Answer) -> None:
        category, rc, reason = answer.numbers
        self.refusal = Refusal.of(answer.status, answer.document)
        self._unclear(what, "z/OSMF did not confirm", status=answer.status, category=category, rc=rc, reason=reason, txid=answer.txid)

    # ---- data sets

    def write(self, name: str, lines: list[str]) -> None:
        """Create a data set and fill it. Where it goes is the site's storage rules' to say, and `volume_of` tells. The name is this
        call's own, so what a failure may have left of it is deleted; where z/OSMF refused to create it there is nothing of ours."""
        made = None
        try:
            made = self._change_data_set("POST", name, {"Content-Type": "application/json"},
                                         json.dumps({**_SOURCE, "volser": self._system.volume}).encode())
            if not made.good:
                self._not_done("a new data set", made)
                raise NotStored("z/OSMF did not store a data set")
            filled = self._change_data_set("PUT", name, {
                "Content-Type": "text/plain; charset=UTF-8", "X-IBM-Data-Type": f"text;fileEncoding={self._config.code_page}"},
                "".join(f"{line}\n" for line in lines).encode())
            if not filled.good:
                self._not_done("the lines of a data set", filled)
                raise NotStored("z/OSMF did not store a data set")
        except (ZosBackendError, Refused):
            if made is None or made.good:
                with contextlib.suppress(ZosBackendError, Refused):
                    self.delete(name)
            raise

    def read(self, name: str, max_bytes: int) -> list[str]:
        """The lines of a data set, at most `max_bytes` characters of it, without trailing blanks. UTF-8 takes up to two bytes for one."""
        with self._place():
            data = self.read_dataset(name, None, max_bytes=2 * max_bytes).data
        lines = [_shown(line) for line in data.split(b"\n")]
        return lines[:-1] if lines and not lines[-1] else lines

    def each_line(self, name: str, on_line: Callable[[str], bool], max_bytes: int) -> End:
        path, headers = self._data_set(name, None)
        with self._place():
            try:
                return self._each("data set", path, headers, on_line, max_bytes)
            except UpstreamError as exc:
                if exc.__cause__ is None:  # an answer, and not a connection that broke: how z/OSMF words "in use" is not known
                    raise InUse(str(exc)) from exc
                raise

    def _each(self, what: str, path: str, headers: dict[str, str], on_line: Callable[[str], bool], max_bytes: int, records: object = None) -> End:
        """Every line to `on_line` until it returns False, `max_bytes` came or the call's time is over. Whole is a text whose answer proves
        its end, or one with as many lines as the job list counts records: IBM's book shows such an answer without a length."""
        call = current_call_deadline()
        rest = b""
        size = count = 0

        def accept(chunk: bytes) -> bool:
            nonlocal rest, size, count
            size += len(chunk)
            *whole, rest = (rest + chunk).split(b"\n")
            count += len(whole)
            return all(on_line(_shown(line)) for line in whole) and size <= max_bytes

        ended = self._text_of(what, path, accept, self._config.timeout_s if call is None else call.remaining(), headers)
        if ended == "stopped":
            return End.CUT
        if rest:
            count += 1
            on_line(_shown(rest))
        return End.WHOLE if ended == "complete" or (ended is None and count == records) else End.NOT_READ

    def volume_of(self, name: str) -> str | None:
        try:
            with self._place():
                row = self._row_of(name)
        except (SourceNotFound, UpstreamError):
            return None
        return _text(row, "vol") if self._entry(row).location == "online" else None

    def kept(self) -> Sequence[DatasetRow]:
        rows, whole = self._listed(self._system.prefix)
        if not whole:
            raise UpstreamError("the list of kept jobs could not be read whole")
        return rows

    def under(self, path: str) -> tuple[Sequence[str], bool]:
        rows, whole = self._listed(path)
        return tuple(row.name for row in rows), whole

    def _listed(self, path: str) -> tuple[Sequence[DatasetRow], bool]:
        self.fault = {}
        try:
            with self._place():
                listing = self.list_datasets(f"{path}.**")
        except SourceNotFound as exc:
            if self.fault:  # an answer with an error status is no empty list
                raise UpstreamError("the list of kept data sets was refused") from exc
            return (), True
        return listing.rows, not (listing.stopped or listing.left_out)

    def delete(self, name: str) -> bool:
        answer = self._change_data_set("DELETE", name)
        if answer.status in (200, 204):  # and not 202, which promises it for later
            return True
        self._not_done("the deletion of a data set", answer)
        return False

    # ---- jobs

    def submit(self, lines: list[str]) -> str:
        """One request, whatever comes of it. Nothing was sent only where the server was not reached, let nobody in or says by its numbers
        that the reader got no job. Any other end may have left the job there: z/OSMF also answers with an error when
        the job is in and only its status did not come in time."""
        job = "\n".join(lines).encode(self.job_text)
        try:
            conn = self._connected()
        except ZosBackendError as exc:
            raise NotSent(None) from exc
        with conn:
            try:
                answer = self._send(conn, "PUT", "/zosmf/restjobs/jobs", {
                    "Content-Type": "text/plain", "X-IBM-Intrdr-Mode": "TEXT", "X-IBM-Intrdr-Recfm": "F", "X-IBM-Intrdr-Lrecl": str(RECORD_CHARS),
                    "X-IBM-Intrdr-File-Encoding": self._system.code_page}, job)
            except Exception as exc:
                self._unclear("a submit", "no answer from z/OSMF")
                raise ReplyLost(answered=False) from exc
        number, name = listed_job_id(_text(answer.document, "jobid")), _text(answer.document, "jobname")
        if answer.good and batch_job_number(number) is not None and lines[0].startswith(f"//{name} "):
            return number
        self._not_done("a submit", answer)
        if answer.status == 401 or answer.numbers in _NOTHING_SUBMITTED:
            raise NotSent(str(answer.status))
        raise ReplyLost(answered=True)

    def named(self, name: str) -> tuple[list[str], bool]:
        rows, unread, cut = self._job_rows(owner=self._system.user.name, prefix=name)
        return [number for row in rows if batch_job_number(number := _text(row, "jobid")) is not None], not (unread or cut)

    def find(self, name: str, job_id: str, within_s: float = 0.0) -> str | None:
        until = time.monotonic() + within_s
        while True:
            for number in self.named(name)[0]:
                if self._names_id(_job_path(name, number), job_id):
                    return listed_job_id(number)
            if time.monotonic() + _FIND_AGAIN_S > until:
                return None
            time.sleep(_FIND_AGAIN_S)

    def _names_id(self, path: str, job_id: str) -> bool:
        jcl = b""

        def accept(chunk: bytes) -> bool:
            nonlocal jcl
            jcl += chunk
            return len(jcl) < _JCL_MAX_BYTES

        with contextlib.suppress(SourceNotFound):
            self._text_of("job log", f"{path}/files/JCL/records?{self._as_text()}", accept, self._config.timeout_s, {})
        return job_id.encode() in jcl

    def _as_text(self) -> str:
        return urllib.parse.urlencode({"mode": "text", "fileEncoding": self._config.code_page})

    def spool_job(self, number: str, name: str) -> SpoolJob | None:
        path = _job_path(name, number)
        try:
            row = self._rows("job", f"{path}?step-data=Y", 1)[0][0]
            if _text(row, "jobname") != name or not same_batch_job(_text(row, "jobid"), number):
                raise self._unusable("job", field="jobname or jobid")
            if _text(row, "owner") not in ("", self._system.user.name):
                raise NotOurs
            if (status := _text(row, "status")) not in _STATUSES:
                raise self._unusable("job", field="status", value=status or "null")
            files, more = self._files_of(path) if status == "OUTPUT" else ([], False)
        except SourceNotFound:
            return None
        files.sort(key=lambda file: file["id"])  # of two with one name, the later: a job that was started again has written both
        by_step: dict[tuple[str, str, str], tuple[int, ...]] = {}
        for file in files:
            key = (_text(file, "stepname"), _text(file, "procstep"), _text(file, "ddname"))
            by_step[key] = (*by_step.get(key, ()), file["id"])
        ended = _text(row, "retcode")
        return _ListedJob(number, status, ended if ended not in ("", "NULL") else None, {_text(file, "ddname"): file["id"] for file in files},
                          told=_told(row), by_step=by_step, whole=not more, path=path, records={file["id"]: file.get("record-count") for file in files})

    def each_spool_line(self, job: SpoolJob, ddname: str, on_line: Callable[[str], bool], max_bytes: int) -> End:
        assert isinstance(job, _ListedJob)
        file = job.files[ddname]
        return self._each("job log", f"{job.path}/files/{file}/records?{self._as_text()}", {}, on_line, max_bytes, job.records[file])

    def delete_output(self, job: SpoolJob) -> bool:
        """Ask for the deletion of a job that ended; for another one the same request is a cancel. No answer is taken as the proof that
        it is done: the books say that JES does it later, and of some systems that it does it at once."""
        assert isinstance(job, _ListedJob)
        if not job.ended:
            return False
        answer = self._change("DELETE", job.path)
        # A feedback document states the outcome of its own: 0 is a success.
        if answer.good and str(answer.document.get("status", "0")) == "0":
            raise DeletionAsked
        self._not_done("the deletion of a job's output", answer)
        return False

    def said(self, exc: BaseException | None = None) -> Said | None:
        found = self.refusal
        if silent(exc) or found and (found.status in _NOT_NOW or found.numbers == _WAIT_OVER):
            return None
        if found is None:
            return Said.REFUSED if exc is not None and not isinstance(exc, ReplyLost) else None
        if found.numbers in _NOT_AUTHORIZED or re.search(r"\bAUTHORIZATION FAILED\b|\bNOT AUTHORIZED\b", found.details):
            return Said.NOT_AUTHORIZED
        if found.numbers in _NOTHING or found.status == 404 and found.numbers[0] == 6:
            return Said.NOTHING
        if _IN_USE_RE.search(found.details):
            return Said.IN_USE
        return None if found.numbers == _SUBMITTED and isinstance(exc, ReplyLost) else Said.REFUSED

    # ---- FTP needs these

    jobs_refused = False

    def back_to_data_sets(self) -> None:
        """No mode to leave."""

    @property
    def usable(self) -> bool:
        """Each request has a connection of its own."""
        return True


def _told(row: dict[str, Any]) -> JobLog:
    """How the job and its steps ended, in the words that IBM's book gives. Another word says nothing here, and neither does a step
    that stands there twice, as after a restart: which of the two counts no book says, and the job's log does."""
    steps: dict[str, Step | None] = {}
    words = [_text(row, "retcode")]
    listed = row.get("step-data")
    for one in listed if isinstance(listed, list) else ():
        if not isinstance(one, dict):
            continue
        name, how = _text(one, "step-name"), _text(one, "completion")
        words.append(how)
        code, abend = _CODE_RE.fullmatch(how), _ABEND_RE.fullmatch(how)
        known = code or abend or how == "FLUSHED"
        step = Step(name, int(code[1]) if code else None, abend[1] if abend else None, listed=True) if name and known else None
        steps[name] = step if name not in steps else None
    return JobLog(tuple(filter(None, steps.values())), words[0] == "JCL ERROR", "CANCELED" in words)
