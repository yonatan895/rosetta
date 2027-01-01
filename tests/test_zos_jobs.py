"""The job library against a stand-in z/OS FTP server on real sockets (ADR-0027). In FILETYPE=JES a STOR submits there,
and so does a RETR of a data set. Its replies are marked: [UG page] stands in the z/OS 2.2 IP User's Guide, [guess] in no
manual at hand."""
from __future__ import annotations

import ast
import contextlib
import fnmatch
import ftplib
import io
import itertools
import json
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from rosetta import zos_joblog
from rosetta.mcp.backend import UpstreamError
from rosetta.mcp.bridge import DEFAULT_ENABLED_TOOLS, CallDeadline, FTPConfig, LogonBreaker
from rosetta.mcp.ftp_backend import FTPSession, connect_backend
from rosetta.mcp.server import create_app
from rosetta.zos_jobs import operate, results
from rosetta.zos_jobs import service as jobs
from rosetta.zos_jobs.connection import NotDone, Said
from rosetta.zos_jobs.endpoint import _clean_by_age
from rosetta.zos_jobs.jobstatement import JobStatement, JobStatementError
from rosetta.zos_jobs.messages import scan
from rosetta.zos_jobs.reports import Reason, Stage, State
from rosetta.zos_jobs.service import JobService
from rosetta.zos_jobs.session import JobSession, SpoolJob
from rosetta.zos_jobs.system import JobSystem, ServiceUser
from rosetta.zos_jobs.templates import TEMPLATE_DIR, TemplateError
from rosetta.zos_jobs.texts import told, told_delete, told_jobs, told_part, told_test
from tests.helpers_job_cleaning import no_cleaning_of_jobs  # noqa: F401  (fixture)
from tests.test_mcp_ftp_bridge import certs  # noqa: F401  (fixture)

PREFIX = "DEMO.SYSA.WORK"
SOURCE = "DEMO     CSECT\n         LA    1,SAVEARX\n/*\n//X EXEC PGM=OTHER\n         END\n"
HEADER = "Volume Unit    Referred Ext Used Recfm Lrecl BlkSz Dsorg Dsname"
UNKNOWN_SETTING = "200-Unrecognized parameter\r\n200 ok"  # [guess]
STATEMENT = """\
//@JOB@ JOB (1234,'A B'),'@ID@',CLASS=A,
//* a comment may stand between
//             MSGCLASS=X,MSGLEVEL=(1,1)
"""
JOB_HEADER = "JOBNAME  JOBID    OWNER    STATUS CLASS"  # [UG 133]
FILE_HEADER = "         ID  STEPNAME PROCSTEP C DDNAME   BYTE-COUNT"  # [UG 133]


def listing(source_name):
    return ["1                      High Level Assembler Option Summary          Page 1",
            "0  Loc  Object Code  Stmt  Source Statement",
            " 000000 0000 0000            2         LA    1,SAVEARX",
            " ** ASMA044E Undefined symbol - SAVEARX",
            "1DEMO                                                       Page 2",
            "  Active Usings: None", "0  Loc  Object Code  Stmt  Source Statement",
            f" ** ASMA435I Record 2 in {source_name} on volume: WORK01",
            "0     1 Statement Flagged in this Assembly          8 was Highest Severity Code",
            " Return Code 008"]


def assembled(zos, job_id, work):
    """The job as it should run: listing, messages, and the finished record of its last step."""
    zos.data[f"{work}.{job_id}.LIST"] = ("WORK01", listing(f"{work}.{job_id}.SRC"))
    zos.data[f"{work}.{job_id}.MSGS"] = ("WORK01", [" ASMA044E Undefined symbol - SAVEARX"])
    zos.data[f"{work}.{job_id}.DONE"] = ("WORK01", [f"ROSETTA DONE {job_id}"])


def never_ends(zos, job_id, work):
    pass


def over_tls(conn):
    return isinstance(conn, ssl.SSLSocket)


class OnSpool:
    """A job as JES shows it: its files are pairs of a DD name and its lines."""

    def __init__(self, files=(), status="OUTPUT", completion="RC=0008", name="DEMO0001"):
        self.files, self.status, self.completion, self.name = list(files), status, completion, name

    def listed(self, number):
        rows = [JOB_HEADER, f"{self.name:<8} {number} DEMOJOB  {self.status:<6} A        {self.completion}"]  # [UG 133]
        if self.status in ("ACTIVE", "OUTPUT"):
            rows += ["--------", FILE_HEADER]
            rows += [f"         {n:03} STEP1             X {dd:<8} {sum(map(len, lines)):>9}"
                     for n, (dd, lines) in enumerate(self.files, 1)]
            rows.append(f"{len(self.files)} spool files")
        return rows


def held_port():
    """A port, held by a socket that never listens. The machine gives it to nobody else while the socket is open, and a server that is told
    to use it can."""
    held = socket.socket()
    held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    held.bind(("127.0.0.1", 0))
    return held


class Zos:
    """One system: its data sets, the jobs its internal reader got, its spool, and a fault to play once."""

    def __init__(self, run=assembled, tls=None):
        self.tls = tls
        self.data, self.jobs, self.commands, self.logons = {}, [], [], 0
        self.run, self.volume, self.replies = run, "WORK01", {}
        self.spool = {}
        self.fault = (0, "")  # (number of a command, before | during | after): the connection breaks there
        self.after_submit = lambda: None
        self.on = {}  # what happens elsewhere when a command comes
        self._held = held_port()  # so that after `close` who calls this system is refused, and reaches no other process
        self.port = self._held.getsockname()[1]
        self._listener = socket.create_server(("127.0.0.1", self.port))
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        with contextlib.suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)  # else the connection that accept() waits for still gets through
        self._listener.close()

    def _accept(self):
        with contextlib.suppress(OSError):
            while True:
                conn, _ = self._listener.accept()
                threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _data(self, passive, conn):
        data, _ = passive.accept()
        return self.tls.wrap_socket(data, server_side=True) if over_tls(conn) else data

    def number(self):
        """The number of the job that came last."""
        return f"JOB{4710 + len(self.jobs):05}"

    def named(self, pattern):
        """The jobs that JES lists by their names, with their numbers."""
        return [(number, job) for number, job in self.spool.items() if fnmatch.fnmatch(job.name, pattern)]

    def _reader(self, lines):
        self.jobs.append(lines)
        done = next((line.split()[-1] for line in lines if line.startswith("ROSETTA DONE ")), None)
        if done and lines[-1] == "/*":
            self.run(self, done, next(found[1] for line in lines if (found := re.search(r"DSN=(.*)\.J\w+\.DONE,", line))))

    def _serve(self, conn):
        filetype, listed = "SEQ", "*"
        # One port for all data of a session: a port for each transfer uses up the host's, as each stays taken for a minute.
        with conn, socket.create_server(("127.0.0.1", 0)) as passive, contextlib.suppress(OSError):
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.sendall(b"220 stand-in\r\n")
            stream = conn.makefile("rb")
            while line := stream.readline().decode().rstrip("\r\n"):
                self.commands.append(line)
                self.on.pop(line, lambda: None)()
                number, where = self.fault
                at = where if number == len(self.commands) else ""
                if at == "before":
                    return
                verb, _, rest = line.partition(" ")
                name = rest.strip("'")
                # A reply that starts with + is the final one, after the data arrived.
                reply = self.replies.get(line) or self.replies.get(verb) or ""
                if verb == "USER":
                    listed = f"{rest}*"  # JES shows the jobs whose name starts with the user's, until told otherwise
                if verb == "PASS":
                    self.logons += 1
                if line == "AUTH TLS":
                    conn.sendall(b"234 go\r\n")
                    conn = self.tls.wrap_socket(conn, server_side=True)
                    stream = conn.makefile("rb")
                    continue
                if verb == "PASV":
                    passive.setblocking(False)
                    with contextlib.suppress(BlockingIOError):  # of a transfer that was refused
                        while True:
                            passive.accept()[0].close()
                    passive.setblocking(True)
                    port = passive.getsockname()[1]
                    reply = f"227 ok (127,0,0,1,{port >> 8},{port & 255})"
                elif reply and not reply.startswith("+"):
                    pass
                elif verb == "SITE":
                    filetype = rest.removeprefix("FILETYPE=") if rest.startswith("FILETYPE=") else filetype
                    listed = rest.removeprefix("JESJOBNAME=") if rest.startswith("JESJOBNAME=") else listed
                    reply = "200 SITE command was accepted"
                elif verb == "DELE" and filetype == "JES":
                    found = self.spool.pop(name, None)
                    reply = "250 Cancel Successful" if found else "550 no such job"  # [UG 145], [guess]
                elif verb == "DELE":
                    reply = "250 deleted" if self.data.pop(name, None) else "550 not found"  # [guess]
                elif verb == "STOR":
                    conn.sendall(b"125 Sending Job to JES Internal Reader FIXrecfm 80\r\n")  # [UG 142]
                    with self._data(passive, conn) as data:
                        got = data.recv(120) if at == "during" else data.makefile("rb").read()
                        if over_tls(data):
                            data.unwrap()
                    lines = [part.rstrip() for part in got.decode("latin-1").split("\r\n")[:-1]]
                    if filetype == "JES":
                        self._reader(lines)
                        self.after_submit()
                        reply = reply[1:] or f"250-It is known to JES as {self.number()}\r\n250 Transfer completed successfully."  # [UG 142]
                    elif reply:
                        reply = reply[1:]
                    else:
                        self.data[name] = (self.volume, lines)
                        reply = "250 Transfer completed successfully."
                elif verb in ("RETR", "LIST"):
                    number, _, file = name.partition(".")
                    begins = "125 go"
                    if verb == "LIST" and filetype == "JES" and not name:
                        rows = [job.listed(number)[1] for number, job in self.named(listed)]
                        out = [JOB_HEADER, *rows] if rows else None
                        begins = f"125 List started OK for JESJOBNAME={listed}, JESSTATUS=ALL and JESOWNER=DEMOJOB"  # [UG 133]
                        absent = f"250 No tasks found for JESJOBName={listed}, JESSTATUS=ALL and JESOwner=DEMOJOB"  # [UG 146]
                    elif verb == "LIST" and filetype == "JES":
                        job = self.spool.get(name)
                        out = job.listed(name) if job and fnmatch.fnmatch(job.name, listed) else None
                        # [UG 146], printed there for a list by owner; for one job "an error reply" [UG 139].
                        absent = "250 No tasks found for JESJOBName=DEMOJOB*, JESSTATUS=ALL and JESOwner=DEMOJOB"
                    elif filetype == "JES" and file.isdigit():
                        files = self.spool[number].files if number in self.spool else []
                        out = files[int(file) - 1][1] if int(file) <= len(files) else None
                        absent = f"550 Index {file} is greater than number of spool files for {number}"  # [UG 145]
                    elif verb == "LIST":
                        absent = "550 nothing found"  # [guess]
                        pattern = re.escape(name).replace(r"\*\*", ".*")
                        found = sorted(key for key in self.data if re.fullmatch(pattern, key))
                        rows = [f"{self.data[key][0]} 3390   2026/12/24  1    5  FB      80 27920  PS  '{key}'"
                                for key in found]
                        out = [HEADER, *rows] if rows else None
                    else:
                        absent = "550 nothing found"  # [guess]
                        out = self.data[name][1] if name in self.data else None
                        if out is not None and filetype == "JES":
                            self._reader(out)
                    if out is None:
                        reply = absent
                    else:
                        conn.sendall(f"{begins}\r\n".encode())
                        sent = "".join(f"{part}\r\n" for part in out).encode("latin-1")
                        with self._data(passive, conn) as data:
                            data.sendall(sent[: len(sent) // 2] if at == "during" else sent)
                            if over_tls(data):
                                data.unwrap()
                        reply = reply[1:] or "250 done"
                else:
                    reply = {"USER": "331 password", "PASS": "230 on", "QUIT": "221 bye"}.get(verb, "200 ok")
                if at:
                    return
                conn.sendall(f"{reply}\r\n".encode(errors="surrogateescape"))


class Clock:
    def __init__(self):
        self.at = datetime(2026, 12, 23, 9, 4, tzinfo=UTC)

    def __call__(self):
        return self.at


class Pauses(threading.local):
    """The time of the job service. A pause between two looks passes at once, or lasts until `held` is set."""

    passed, held = 0.0, None

    def monotonic(self):
        return time.monotonic() + self.passed

    def sleep(self, seconds):
        if self.held:
            self.held.wait(5)
        self.passed += seconds


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(jobs, "time", Pauses())
    monkeypatch.setattr(jobs, "CallDeadline", partial(CallDeadline, clock=jobs.time.monotonic))


@pytest.fixture
def user(tmp_path):
    return ServiceUser("DEMOJOB", "s3cret", LogonBreaker(state_file=tmp_path / "logons"))


@pytest.fixture
def zos():
    system = Zos()
    yield system
    system.close()


def service(zos, user, clock=None, **changes):
    return JobService(JobSystem(**{
        "name": "SYSA", "host": "127.0.0.1", "port": zos.port, "user": user, "prefix": PREFIX, "volume": "WORK01",
        "job_prefix": "DEMO", "job_statement": JobStatement.parse(STATEMENT), "transport": "plain",
        "plain_ftp_accepted": True, "timeout_s": 2.0} | changes), JobSession.open,
        now=clock or Clock())


def test_a_source_is_assembled_and_its_messages_name_the_users_lines(zos, user):
    report = service(zos, user).assemble(SOURCE, within_s=5, macro_libraries=["demo.maclib", "SYS1.MACLIB"])
    assert (report.state, report.submitted, report.job, report.return_code, report.flagged) == (
        State.READ, "yes", "JOB04711", 8, 1)
    assert [(m.code, m.text, m.line) for m in report.messages] == [("ASMA044E", "Undefined symbol - SAVEARX", 2)]
    assert zos.data[f"{PREFIX}.D26357.{report.job_id}.SRC"][1] == SOURCE.splitlines()
    [jcl] = zos.jobs
    # Nothing of the source is in the job, and its libraries are the caller's, in order.
    assert "//X EXEC PGM=OTHER" not in jcl and jcl.count("/*") == 1
    at = jcl.index("//SYSLIB   DD DISP=SHR,DSN=DEMO.MACLIB")
    assert jcl[at + 1] == "//         DD DISP=SHR,DSN=SYS1.MACLIB"
    assert jcl[:3] == [f"//DEMO{report.job_id[-4:]} JOB (1234,'A B'),'{report.job_id}',CLASS=A,", *STATEMENT.splitlines()[1:]]
    assert max(map(len, jcl)) <= 71 and not any("STEPLIB" in line for line in jcl)
    assert told(report) == "Assembled on SYSA, job JOB04711: return code 8, 1 statement flagged."
    assert told(replace(report, flagged=None)) == "Assembled on SYSA, job JOB04711: return code 8."


def test_over_ftps_the_source_and_the_job_arrive_whole(user, certs):  # noqa: F811
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certs["good_crt"], certs["good_key"])
    with contextlib.closing(Zos(tls=tls)) as zos:
        changes = {"transport": "ftps", "plain_ftp_accepted": False, "ca_file": str(certs["ca_crt"])}
        assert service(zos, user, **changes).assemble(SOURCE, within_s=5).state is State.READ
        assert "PROT P" in zos.commands and zos.jobs[0][-1] == "/*"
        zos.replies = {"PROT P": "534 Server is not willing to accept security mechanism on this connection"}
        with pytest.raises(NotDone) as refused:  # each time after a logon, so it is no silence
            JobSession.open(service(zos, user, **changes)._system)
        assert (refused.value.what, refused.value.said) == ("open", Said.REFUSED)


@pytest.mark.parametrize("reply, said", [
    ("550 Command RETR fails: access to X is denied by server.", Said.NOT_AUTHORIZED), ("451 System completion code and reason: 913-38", Said.NOT_AUTHORIZED),
    ("552 Command LIST fails: X does not exist.", Said.NOTHING), ("550 No data sets found.", Said.NOTHING),
    ("550 Index 5 is greater than number of spool files for JOB00067", Said.NOTHING), ("451 Data set is out of space.", Said.NO_SPACE),
    ("550 X used exclusively by someone else.", Said.IN_USE), ("450 Data set X is allocated to another job and is unavailable for RETR command.", Said.IN_USE),
    ("550 SVC99 RETURN CODE=4 S99INFO=0 S99ERROR=528 HEX=0210 S99ERSN code 0.", Said.IN_USE), ("550 Unable to obtain data set list", Said.REFUSED),
    ("426 Connection closed; transfer aborted.", None), ("550 LIST command terminated due to server shutdown in progress", None), ("250 List completed successfully.", None)])
def test_a_reply_says_why_a_request_was_not_done(reply, said):
    """As IP and SNA Codes has the replies of the server. What is not known is a refusal, and only what a line or a server that goes says is none."""
    session = JobSession.__new__(JobSession)
    session._ftp = SimpleNamespace(said=reply)
    assert session.said() is said


def test_a_module_of_any_library_is_disassembled_and_read_in_parts(zos, user):
    def run(zos, job_id, work):
        zos.data[f"{work}.{job_id}.DSM"] = ("WORK01", [f"L{n}" for n in range(700)])
        zos.data[f"{work}.{job_id}.LIST"] = ("WORK01", ["1 a listing"])
        zos.data[f"{work}.{job_id}.OK"] = ("WORK01", [f"ROSETTA OK {job_id}"])
        zos.data[f"{work}.{job_id}.DONE"] = ("WORK01", [f"ROSETTA DONE {job_id}"])
    zos.run = run
    system = service(zos, user)
    report = system.disassemble("other.team.load", "payx01", "MAIN", within_s=5)
    assert (report.state, len(report.text), report.more) == (State.READ, 200, True)
    assert "//SYSLIB   DD DISP=SHR,DSN=OTHER.TEAM.LOAD" in zos.jobs[0]
    assert zos.data[f"{PREFIX}.D26357.{report.job_id}.SRC"][1] == ["PAYX01 MAIN"]
    rest = system.part(report.job_id, "DSM", 4, within_s=5)
    assert (rest.lines[0], len(rest.lines), rest.more) == ("L600", 100, False)
    assert told(report) == "Disassembled on SYSA, job JOB04711."
    mark = f"{PREFIX}.D26357.{report.job_id}.OK"
    zos.data[mark] = ("WORK01", [])  # as a full disk can leave it
    for _ in range(2):
        cut = system.result(report.job_id, within_s=5)
        assert (cut.state, cut.reason, len(cut.text)) == (State.READ, Reason.INCOMPLETE, 200)
        assert "so the source may be incomplete. The job's own log may say why. Ask: listing of" in told(cut)
        zos.data.pop(mark, None)


CALLS = 54  # the commands of one whole call


def test_a_connection_broken_at_any_point_never_sends_a_job_twice_or_hides_one(zos, tmp_path):
    """Every command of a whole call, broken before it is done, half-way through its data and before its reply. The judge
    is the server's own list of jobs, and the next call works."""
    unanswered, following = tmp_path / "logons", {}

    def play(fault):
        zos.data, zos.jobs, zos.commands, zos.fault = {}, [], [], fault
        unanswered.unlink(missing_ok=True)
        user = ServiceUser("DEMOJOB", "s3cret", LogonBreaker(state_file=unanswered))
        report = service(zos, user).assemble(SOURCE, within_s=5)
        sent = len(zos.jobs)
        zos.fault = (0, "")
        # The next call meets what this one left: the logons without an answer, and data sets.
        left = (unanswered.exists() and unanswered.read_text(), *(name.rpartition(".")[2] for name in zos.data))
        if left not in following:
            following[left] = service(zos, user).assemble(SOURCE, within_s=5).state
        return report, sent, following[left]

    assert play((0, ""))[1:] == (1, State.READ)
    commands = zos.commands[: zos.commands.index("QUIT") + 1]
    wrong = []
    for number, command in enumerate(commands, 1):
        for where in ("before", "during", "after") if command.startswith(("STOR", "RETR", "LIST")) else ("before", "after"):
            report, sent, after = play((number, where))
            told_right = {"no": sent == 0, "yes": sent == 1, "unknown": sent <= 1}[report.submitted]
            if not told_right or after is not State.READ:
                wrong.append((number, where, report, sent, after))
    assert wrong == [], "\n".join(map(str, wrong))
    assert len(commands) == CALLS and len(following) > 3, following


@pytest.mark.parametrize("reply, reason, sentence", [
    (None, Reason.REPLY_LOST, "The job was being sent to SYSA, and no confirmation came."),
    ("+550 not accepted", Reason.NOT_CONFIRMED, "The job was sent to SYSA, and the answer was no confirmation."),
    ("+250 Transfer completed successfully.", Reason.NOT_CONFIRMED,
     "The job was sent to SYSA, and the answer was no confirmation."),
], ids=["no reply", "an error", "no job number"])
@pytest.mark.parametrize("ran", [True, False], ids=["the job ran", "nothing of it is seen"])
def test_a_job_without_a_confirmation_is_looked_for_and_never_sent_again(zos, user, ran, reply, reason, sentence):
    submit = f"STOR '{PREFIX}.JOB'"

    def broken():
        raise OSError  # the server has the whole job, and its reply never comes
    zos.run = assembled if ran else never_ends
    if reply:
        zos.replies = {submit: reply}
    else:
        zos.after_submit = broken
    report = service(zos, user).assemble(SOURCE, within_s=5)
    assert len(zos.jobs) == 1
    if ran:
        assert (report.state, report.submitted, report.return_code) == (State.READ, "yes", 8)
    else:
        assert (report.state, report.submitted, report.reason) == (State.LATE, "unknown", reason)
        assert told(report) == (f"{sentence} It is not known whether the job ran. It was not sent again. "
                                f"Ask: result of {report.job_id}.")


CUT = "+250-JESENTRYLIMIT of 2 reached. Additional entries not displayed\r\n250 List completed successfully."
NOT_HIS = "200 User DEMOJOB is not authorized to filter on JESJOBNAME, JESJOBNAME remains DEMOJOB*"


@pytest.mark.parametrize("name, replies, found", [
    ("DEMO9A1B", {}, (["JOB00007", "JOB00009"], True)), ("DEMO9A1C", {}, ([], True)), ("DEMO9A1B", {"LIST": CUT}, (["JOB00007", "JOB00009"], False)),
    ("DEMO9A1B", {"SITE JESJOBNAME=DEMO*": NOT_HIS, "SITE JESJOBNAME=DEMO9A1B": NOT_HIS}, Said.NOT_AUTHORIZED),
    ("DEMO9A1B", {"SITE JESJOBNAME=DEMO*": "500 not now", "SITE JESJOBNAME=DEMO9A1B": "500 not now"}, Said.REFUSED), ("DEMO9A1D", {}, (["JOB00011"], False)),
], ids=["all", "none", "the list was cut", "a name that the user may not ask for", "a name that is not taken", "a row that cannot be read"])
def test_the_jobs_of_a_name_are_all_of_them_only_when_the_server_says_so(zos, user, name, replies, found):
    zos.spool = {"JOB00007": OnSpool(name="DEMO9A1B"), "JOB00008": OnSpool(name="DEMO0001"), "JOB00009": OnSpool(status="INPUT", name="DEMO9A1B"),
                 "JOB00010": OnSpool(name="DEMO9A1D"), "JOB00011": OnSpool(name="DEMO9A1D")}
    zos.spool["JOB00010"].listed = lambda number: [JOB_HEADER, f"DEMO9A1D {number}          OUTPUT A        RC=0000"]  # no owner
    zos.replies = replies
    with contextlib.closing(JobSession.open(service(zos, user)._system)) as session:
        if isinstance(found, Said):  # it would be a list of the wrong jobs
            with pytest.raises(UpstreamError) as refused:
                session.named(name)
            assert session.said(refused.value) is found
            return
        assert session.named(name) == found
        assert replies or session.spool_job("JOB00008", "DEMO0001").ended  # a job of another name is found as before


GOES = "550 LIST command terminated due to server shutdown in progress"


@pytest.mark.parametrize("ask", [
    lambda session: session.kept(), lambda session: session.under(PREFIX), lambda session: session.spool_job("JOB00007", "DEMO0001")], ids=["kept", "under", "job"])
def test_a_list_that_a_server_which_shuts_down_did_not_give_is_no_empty_one(zos, user, ask):
    zos.spool = {"JOB00007": OnSpool(name="DEMO0001")}
    zos.replies = {"LIST": GOES}
    with contextlib.closing(JobSession.open(service(zos, user)._system)) as session, pytest.raises((UpstreamError, ftplib.Error)):
        ask(session)


def test_no_filter_that_can_be_refused_is_asked_for_where_the_jobs_are_listed_without_it(zos, user):
    with contextlib.closing(JobSession.open(service(zos, replace(user, name="DEMO"))._system)) as session:
        session.named("DEMO9A1B")
    assert "LIST" in zos.commands and not any("JESJOBNAME" in one for one in zos.commands)


# The calls of the library's own functions after a job was sent, until the caller has its result.
STEPS = {"data_sets": 107, "spool": 110}


@pytest.mark.parametrize("route", STEPS)
def test_whatever_fails_after_the_submit_the_caller_gets_the_id(zos, user, route):
    """Every call of a function of the library after the job was sent raises once, the first of those from one place."""
    system = service(zos, user, results=route)
    if route == "spool":
        zos.run = spooled(SOURCE_BACK, log=("IEF142I DEMOJOBA DASM - STEP WAS EXECUTED - COND CODE 0000",))
    library = (str(Path(jobs.__file__).parent), zos_joblog.__file__)  # with the reader of the log, which the bridge uses too

    def play(at):
        zos.data, zos.jobs, zos.spool, called = {}, [], {}, []

        def trace(frame, _event, _arg):
            if zos.jobs and frame.f_code.co_filename.startswith(library) and frame.f_code.co_name not in ("log", "<genexpr>"):
                called.append((frame.f_code.co_name, *(() if at else (line for _, line in traceback.walk_stack(frame)))))
                if len(called) == at:
                    raise RuntimeError("planted")
        before = sys.gettrace()
        sys.settrace(trace)
        try:
            if route == "spool":
                return system.disassemble("A.LOAD", "M", within_s=5), called
            return system.assemble(SOURCE, within_s=5), called
        finally:
            sys.settrace(before)

    report, called = play(0)
    assert (report.state, len(called)) == (State.READ, STEPS[route]), called
    assert {"back_to_data_sets", "_wait", "_read", "_outcome", "close"} <= {name for name, *_ in called}
    for at in {place: number for number, place in reversed([*enumerate(called, 1)])}.values():
        report, _ = play(at)
        assert zos.jobs[0][-2] == f"ROSETTA DONE {report.job_id}", (at, called[at - 1])
        assert route != "spool" or report.state is State.READ or JOB in zos.spool, (at, called[at - 1])
        assert (report.submitted, report.job, len(zos.jobs)) == ("yes", "JOB04711", 1), (at, called[at - 1])


def test_a_log_that_cannot_be_written_costs_nothing(zos, user, monkeypatch):
    class Full:
        def write(self, _text):
            raise OSError(28, "No space left on device")
    monkeypatch.setattr(sys, "stderr", Full())
    assert service(zos, user).assemble(SOURCE, within_s=5).state is State.READ


def test_a_job_that_never_ends_is_late_then_lost_also_after_a_restart(zos, user):
    clock = Clock()
    clock.at = datetime(2026, 12, 23, 23, 59, 59, tzinfo=UTC)  # an age counts from the end of an id's four minutes, here midnight
    zos.run = never_ends
    report = service(zos, user, clock).assemble(SOURCE, within_s=5)
    assert (report.state, report.submitted, report.job) == (State.LATE, "yes", "JOB04711")
    restarted = service(zos, user, clock)
    clock.at += timedelta(minutes=30)
    assert restarted.result(report.job_id, within_s=5).state is State.LATE
    clock.at += timedelta(seconds=1)
    assert restarted.result(report.job_id, within_s=5).state is State.LOST
    assembled(zos, report.job_id, f"{PREFIX}.D26357")
    assert restarted.result(report.job_id.lower(), within_s=5).return_code == 8
    assert restarted.result("J7KZZZZZ", within_s=5).reason is Reason.UNKNOWN_ID
    assert len(zos.jobs) == 1


@pytest.mark.parametrize("reply, once", [("550 {} User not authorized.", True), ("+550 {} User not authorized.", True), ("550 {} not found", False)],
                         ids=["refused", "refused after the list began", "missing"])
def test_an_order_that_waits_asks_once_for_a_job_that_z_os_refuses(zos, user, reply, once):
    zos.run = spooled((), status="ACTIVE", done=False)
    zos.replies = {f"LIST {JOB}": reply.format(f"RETR fails: NODE1.DEMOJOB.DEMOJOBA.{JOB}.")}
    report = service(zos, user, results="spool").assemble(SOURCE, within_s=5)
    looks = sum(line.startswith("RETR") and "DONE" in line for line in zos.commands)  # that record is only missing
    assert (report.state, looks > 2, zos.commands.count(f"LIST {JOB}")) == (State.LATE, True, 1 if once else looks)


@pytest.mark.parametrize("replies, state, reason", [
    ({"STOR": "+451 the data set ended with D37"}, State.REFUSED, Reason.NO_SPACE),
    ({"STOR": "+451 local error"}, State.REFUSED, Reason.WRITE_FAILED),
    ({"SITE FILETYPE=SEQ": UNKNOWN_SETTING}, State.REFUSED, Reason.FTP_FAILED),
    ({"SITE NOTRUNCATE": UNKNOWN_SETTING}, State.REFUSED, Reason.FTP_FAILED),
    ({"SITE FILETYPE=JES": "500 not permitted"}, State.WRITTEN, Reason.FTP_FAILED),
    ({f"STOR '{PREFIX}.JOB'": "550 not permitted"}, State.WRITTEN, Reason.SUBMIT_REFUSED),
], ids=["disk full", "not stored", "file type unknown", "long lines could be cut", "no JES", "submit not permitted"])
def test_what_the_server_does_not_do_is_said_and_nothing_runs(zos, user, replies, state, reason):
    zos.replies = replies
    report = service(zos, user).assemble(SOURCE, within_s=2)
    assert (report.state, report.reason, report.submitted, zos.jobs) == (state, reason, "no", [])


@pytest.mark.parametrize("reply", [UNKNOWN_SETTING, "200 User DEMOJOB is not allowed to use FILETYPE=SEQ", "200 r" + chr(0xDCE9)],
                         ids=["not set", "not allowed", "a reply that is not text"])
def test_a_session_left_in_jes_mode_reads_nothing(zos, user, reply):
    """There a RETR of a data set submits it, so the result is read on a new session."""
    def jes_stays():
        zos.replies["SITE FILETYPE=SEQ"] = reply
    zos.after_submit = jes_stays
    report = service(zos, user).assemble(SOURCE, within_s=5)
    assert (report.state, report.submitted, len(zos.jobs), zos.logons) == (State.ACCEPTED, "yes", 1, 2)
    assert told(report) == ("The job was sent to SYSA, job JOB04711. This request could not see whether it ended. "
                            f"Ask: result of {report.job_id}.")


def test_time_that_is_over_is_not_told_as_a_missing_connection(zos, user):
    report = service(zos, user).assemble(SOURCE, within_s=0)
    assert (report.state, report.reason, zos.jobs) == (State.REFUSED, Reason.NO_TIME, [])


def test_a_source_that_arrives_changed_is_deleted_and_not_submitted(zos, user):
    class Changing(dict):
        def __setitem__(self, name, value):
            super().__setitem__(name, (value[0], [value[1][0], "changed", *value[1][2:]]))
    zos.data = Changing()
    report = service(zos, user).assemble(SOURCE, within_s=2)
    assert (report.reason, report.line, zos.jobs, zos.data) == (Reason.READ_BACK_DIFFERS, 2, [], {})


def test_another_volume_and_a_program_call_are_said_and_the_job_runs(zos, user):
    zos.volume = "SHR001"
    report = service(zos, user, volume_hints={"SHR001": "shared with another system"}).assemble(
        "* SETAF in a comment\n&A       SETAF 'PGM',1\n         END", within_s=5)
    assert (report.state, report.notes) == (State.READ, (
        "Line 2 uses SETAF, which calls a program while the source is assembled.",
        "The source is on volume SHR001, not on WORK01 as configured.",
        "Volume SHR001: shared with another system."))


@pytest.mark.parametrize("messages, reason, codes, sentence", [
    ([" ASMA044E Undefined symbol - SAVEARX"], Reason.NO_RETURN_CODE, ["ASMA044E"],
     "but its listing stops before the assembler's return code. More may be flagged than its messages say."),
    ([], Reason.NO_MESSAGES, [],
     "but its listing stops before the assembler's return code and there are no messages to read, so what was flagged is not known."),
], ids=["with messages", "messages empty too"])
def test_a_listing_that_stops_early_is_told_as_that(zos, user, messages, reason, codes, sentence):
    def no_more_space(zos, job_id, work):
        assembled(zos, job_id, work)
        zos.data[f"{work}.{job_id}.LIST"] = ("WORK01", listing("")[:3])
        zos.data[f"{work}.{job_id}.MSGS"] = ("WORK01", messages)
    zos.run = no_more_space
    report = service(zos, user).assemble(SOURCE, within_s=5)
    assert (report.state, report.reason, report.return_code, len(report.text)) == (State.READ, reason, None, 3)
    assert [m.code for m in report.messages] == codes
    assert told(report) == (f"The job {report.job_id} ended on SYSA, job JOB04711, {sentence} "
                            f"Ask: listing of {report.job_id}. The job's own log may say why.")


def test_a_disassembly_without_a_source_offers_its_listing(zos, user):
    def nothing(zos, job_id, work):
        for kind, lines in (("DSM", []), ("LIST", ["1 no such module"]), ("DONE", [f"ROSETTA DONE {job_id}"])):
            zos.data[f"{work}.{job_id}.{kind}"] = ("WORK01", lines)
    zos.run = nothing
    system = service(zos, user)
    report = system.disassemble("A.LOAD", "M", within_s=5)
    for seen in (report, system.result(report.job_id, within_s=5)):
        assert (seen.state, seen.reason, seen.text) == (State.READ, Reason.NO_SOURCE, ("1 no such module",))
        assert "ended on SYSA" in told(seen) and "and left no disassembled source. Ask: listing of" in told(seen)


def test_a_list_made_before_the_job_ended_is_not_told_as_missing_results(zos, user, monkeypatch):
    system = service(zos, user)
    report = system.assemble(SOURCE, within_s=5)
    real, calls = JobSession.kept, []

    def older_first(session):
        calls.append(1)
        return tuple(row for row in real(session) if len(calls) > 1 or row.name.endswith("SRC"))
    monkeypatch.setattr(JobSession, "kept", older_first)
    assert (system.result(report.job_id, within_s=5).return_code, len(calls)) == (8, 2)


@pytest.mark.parametrize("kind, ending, state, reason", [
    ("LIST", "the time is over", State.FINISHED, Reason.NOT_READ),
    ("LIST", "+451 aborted", State.FINISHED, Reason.FTP_FAILED),
    ("LIST", "550 in use", State.FINISHED, Reason.NOT_READ),
    ("LIST", "longer than the limit", State.FINISHED, Reason.TOO_LONG),
    ("MSGS", "425 no data connection", State.FINISHED, Reason.FTP_FAILED),
    ("DSM", "the time is over", State.FINISHED, Reason.NOT_READ),
    ("DSM", "+550 failed", State.FINISHED, Reason.NOT_READ),
    # Without the finished record it is open whether the job ended; "550" also stands for one that is not there yet.
    ("DONE", "the time is over", State.ACCEPTED, None),
    ("DONE", "425 no data connection", State.ACCEPTED, None),
    ("DONE", "+550 failed", State.ACCEPTED, None),
    ("DONE", "550 not there", State.LATE, None),
])
def test_a_result_that_is_not_read_to_its_end_says_nothing_of_the_program(zos, user, monkeypatch, kind, ending, state, reason):
    """Whatever ends a read early. The next look, without the fault, has the whole result."""
    def run(zos, job_id, work):
        assembled(zos, job_id, work)
        if kind == "DSM":
            del zos.data[f"{work}.{job_id}.MSGS"]
            zos.data[f"{work}.{job_id}.DSM"] = ("WORK01", ["L1       CSECT", "         DC    A(0)", "         END"])
            zos.data[f"{work}.{job_id}.OK"] = ("WORK01", [f"ROSETTA OK {job_id}"])
        if ending[0] in "+45":
            zos.replies[f"RETR '{work}.{job_id}.{kind}'"] = ending
    zos.run = run
    system = service(zos, user)
    begin = system.disassemble if kind == "DSM" else system.assemble
    real = FTPSession.stream_dataset
    with monkeypatch.context() as patched:
        if ending == "the time is over":
            patched.setattr(FTPSession, "stream_dataset", lambda self, name, member, on_chunk, *, deadline, timeout_s: real(
                self, name, member, on_chunk, deadline=time.monotonic() if name.endswith(kind) else deadline,
                timeout_s=timeout_s))
        if ending == "longer than the limit":
            patched.setattr(results, "RESULT_MAX_BYTES", 30)
        report = begin(*(("A.LOAD", "M") if kind == "DSM" else (SOURCE,)), within_s=5)
        part = system.part(report.job_id, "LIST" if kind == "DONE" else kind, 1, within_s=2)
    assert (report.state, report.reason, report.submitted) == (state, reason, "yes")
    assert (report.return_code, report.messages, report.text) == (None, (), ())
    if reason:
        assert (part.lines, part.reason) == ((), reason)
    zos.replies = {}
    whole = system.result(report.job_id, within_s=5)
    assert (whole.state, whole.reason, whole.return_code) == (State.READ, None, None if kind == "DSM" else 8)


def at_once(*calls):
    """What each call gives, all of them started together."""
    given = [None] * len(calls)
    threads = [threading.Thread(target=lambda at=at, call=call: given.__setitem__(at, call())) for at, call in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return given


@pytest.mark.parametrize("route", ["data_sets", "spool"])
def test_of_two_jobs_sent_at_once_one_hangs_and_the_other_neither_waits_for_it_nor_shows_it(zos, user, monkeypatch, route):
    def run(zos, job_id, work):
        hangs = len(zos.jobs) == 1
        if route == "spool":
            spooled(LISTED, done=not hangs, status="ACTIVE" if hangs else "OUTPUT")(zos, job_id, work)
        elif not hangs:
            assembled(zos, job_id, work)
    zos.run = run
    system = service(zos, user, results=route)  # its clock stands still, so both orders are of one moment
    ended = []
    monkeypatch.setattr(Pauses, "held", threading.Event())  # the first one waits for its job until the second is served

    def order():
        ended.append(system.assemble(SOURCE, within_s=5))
        Pauses.held.set()
    at_once(order, order)
    second, first = ended
    assert (first.state, first.messages, first.text) == (State.LATE, (), ())
    assert (second.state, second.reason, second.return_code) == (State.READ, None, 8)
    names = [jcl[0].split()[0] for jcl in zos.jobs]
    assert names == [f"//DEMO{report.job_id[-4:]}" for report in (first, second)] and len(set(names)) == 2
    assert (first.job, second.job) == ("JOB04711", "JOB04712")


def test_a_caller_that_gets_no_turn_to_send_is_told_to_try_again(zos, user, monkeypatch):
    monkeypatch.setattr(jobs, "BUSY_WAIT_S", 0.1)
    system = service(zos, user)
    with system._one_job:
        assert told(system.assemble(SOURCE, within_s=1)) == "Another job is being sent to SYSA. Try again in a moment."
        test = system.self_test(within_s=1)
    assert (test.done, zos.jobs) == ((), [])
    assert told_test(test)[1] == "Logon: not tried: another job of this service is being sent; try again in a moment"


def test_an_id_whose_end_is_taken_is_made_anew_and_nothing_is_overwritten(zos, user, monkeypatch):
    """The end is the end of the job's name too."""
    taken = f"{PREFIX}.D26357.J00DAAAA.SRC"
    zos.data[taken] = ("WORK01", ["another one's"])
    drawn = iter("AAAA" "AAAA" "AAAB")
    monkeypatch.setattr(jobs.secrets, "choice", lambda _of: next(drawn))
    assert service(zos, user).assemble(SOURCE, within_s=5).job_id.endswith("AAAAB")
    assert zos.data[taken][1] == ["another one's"]


def test_a_refused_logon_stops_every_system_of_the_user_and_outlives_the_process(zos, user, tmp_path):
    zos.replies["PASS"] = "530 not accepted"
    with contextlib.closing(Zos()) as other:
        assert service(zos, user).assemble(SOURCE, within_s=2).reason is Reason.LOGON_REFUSED
        stopped = service(other, user, name="SYSB").assemble(SOURCE, within_s=2)
        assert told(stopped) == ("This service sends no logon to SYSB until an operator acts. Its log says why. "
                                 "This request sent no job.")
        again = replace(user, logons=LogonBreaker(state_file=tmp_path / "logons"))
        system = service(other, again, name="SYSB")
        assert system.assemble(SOURCE, within_s=2).reason is Reason.LOGON_STOPPED
        assert (zos.logons, other.logons, "s3cret" in repr(again)) == (1, 0, False)
        assert again.logons.reset()
        assert system.assemble(SOURCE, within_s=5).state is State.READ


def test_own_data_sets_older_than_a_day_go_and_nothing_else(zos, user):
    # The clock says 09:04. An id holds its four minutes: 3Q ends at 09:00, 3R at 09:04.
    # What is left of a job whose deletion was not finished is in no list of jobs and takes no place.
    kept = ["D26356.J3RAAAAA.SRC", "D26356.J3RABBBB.LIST", "D26356.OTHER.SRC", "NOTES.TEXT"]
    # Of an old job a part can be gone already, so nothing is told from the rest.
    zos.data[f"{PREFIX}.D26356.J3QAAAAA.SRC"] = ("WORK01", ["x"])
    assert service(zos, user).result("J3QAAAAA", within_s=5).reason is Reason.UNKNOWN_ID
    old = [f"D26356.J3QAAAAA.{kind}" for kind in ("SRC", "DONE", "LIST")]
    for name in (*old, *kept):
        zos.data[f"{PREFIX}.{name}"] = ("WORK01", ["x"])
    system = service(zos, user, max_kept=2)
    assert system.clean(within_s=5) == 3
    assert [line for line in zos.commands if line.startswith("DELE")] == [f"DELE '{PREFIX}.{name}'" for name in old]
    assert sorted(zos.data) == [f"{PREFIX}.{name}" for name in kept]
    assert system.assemble(SOURCE, within_s=5).state is State.READ
    full = system.assemble(SOURCE, within_s=5)
    assert (full.reason, len(zos.jobs)) == (Reason.TOO_MANY_KEPT, 1)
    assert told(full) == ("SYSA already keeps as many jobs as it may, and each goes after a day. Nothing was sent. To free a place, ask: "
                          "jobs on SYSA, then: delete, with the id of one that nobody needs.")


@pytest.mark.parametrize("source, reason, line", [
    ("\n \n", Reason.EMPTY, None),
    ("A\n" * 3401, Reason.TOO_MANY_LINES, None),
    ("A\n" + "B" * 81, Reason.LINE_TOO_LONG, 2),
    ("A\n\tB", Reason.CHARACTER, 2),
    ("A\nB\n* " + chr(0x5D0), Reason.CHARACTER, 3),
], ids=["empty", "too many lines", "long line", "tab", "not in the code page"])
def test_a_source_that_cannot_arrive_unchanged_is_refused_with_its_line(zos, user, source, reason, line):
    report = service(zos, user).assemble(source, within_s=2)
    assert (report.reason, report.line, zos.commands) == (reason, line, [])


@pytest.mark.parametrize("library, module", [("A.B,DISP=OLD", "M"), ("A.B", "M\n//X EXEC PGM=Y")],
                         ids=["library", "module"])
def test_only_a_name_gets_into_a_job(zos, user, library, module):
    assert service(zos, user).disassemble(library, module, within_s=2).reason is Reason.BAD_NAME
    assert zos.commands == []


@pytest.mark.parametrize("old, new", [
    ("TIME=(0,30)", "TIME=(0,30),PARM='COPYRIGHT\n//             OK'"),
    ("@VOL@", "@SOURCE@"),
    ("ROSETTA DONE @ID@", "DONE"),
    ("DSN=@LIBRARY@", "DSN=@LIBRARY@,UNIT=3390"),
    ("//ASM  ", "//X JOB 1\n//ASM  "),
    ("RECFM=FBA", "SYSOUT=A"),
    ("ROSETTA OK @ID@", "OK"),
], ids=["copyright option", "unknown name", "no finished record", "past column 71 with a long name", "a job statement",
        "another output class", "no mark of return code 0"])
def test_a_template_that_breaks_a_promise_fails_at_the_start(zos, user, tmp_path, monkeypatch, old, new):
    for name in ("assemble.jcl", "disassemble.jcl", "self-test.jcl"):
        (tmp_path / name).write_text((TEMPLATE_DIR / name).read_text().replace(old, new))
    monkeypatch.setattr(jobs, "TEMPLATE_DIR", tmp_path)
    with pytest.raises(TemplateError):
        service(zos, user)


def test_a_record_of_another_data_set_is_never_given_as_the_users_line():
    found = scan([" ** ASMA029E Incorrect register - 25",
                  " ** ASMA435I Record 10 in DEMO.MACLIB(LOADREG) on volume: LIB001",
                  " ** ASMA254I *** MNOTE ***     131+  12,*** OPERAND MISSING            02-CHECKIT",
                  "                  132         DROP  11",
                  " ** ASMA045W Register not used - 11",
                  " ** ASMA435I Record 26 in DEMO.SRC on volume: WORK01"], "DEMO.SRC")
    assert [(m.code, m.text, m.line, m.origin, m.origin_record) for m in found.messages()] == [
        ("ASMA029E", "Incorrect register - 25", None, "DEMO.MACLIB(LOADREG)", 10),
        ("ASMA254I", "*** OPERAND MISSING", None, None, None),
        ("ASMA045W", "Register not used - 11", 26, None, None)]


def test_words_of_the_users_own_source_are_no_message():
    found = scan(["0  Loc  Object Code  Stmt  Source Statement",
                  "                              1 * ASMA044E Undefined symbol was here",
                  "                              2 * 7 Statements Flagged in this Assembly",
                  "* ASMA044E Undefined symbol was here",
                  "0    10 Statements Flagged in this Assembly", " Return Code 000"], "DEMO.SRC")
    assert (found.messages(), found.flagged, found.return_code) == ((), 10, 0)


def test_the_read_only_bridge_never_loads_the_job_library():
    done = subprocess.run([sys.executable, "-c", (
        "import sys, rosetta.mcp.__main__, rosetta.mcp.server, rosetta.mcp.ftp_backend, rosetta.mcp.site_probe\n"
        "sys.exit(any(name.startswith('rosetta.zos_jobs') for name in sys.modules))")], check=False)
    assert done.returncode == 0


def test_the_rules_of_a_job_know_no_connection():
    """So that each connection to z/OS is one `JobConnection` and no other rule."""
    imported = {name: {node.module if isinstance(node, ast.ImportFrom) else alias.name
                       for node in ast.walk(ast.parse((Path(jobs.__file__).parent / f"{name}.py").read_text()))
                       if isinstance(node, ast.Import | ast.ImportFrom) for alias in node.names}
                for name in ("connection", "service", "results", "reports", "texts")}
    below = {"ftplib", "rosetta.mcp.ftp_backend", "rosetta.zos_jobs.session", "rosetta.mcp.zosmf_backend", "rosetta.zos_jobs.zosmf_session"}
    assert not {name: found & below for name, found in imported.items() if found & below}


BLOCK = {"system": "SYSA", "prefix": PREFIX, "volume": "WORK01", "job_prefix": "DEMO", "job_card": STATEMENT, "results": "data_sets",
         "code_page": "IBM-1047", "macro_libraries": ["SYS1.MACLIB"], "step_libraries": [],
         "volume_hints": {}, "max_kept": 20}


def connector(zos, tmp_path, jobs=BLOCK, timeout_s=2.0):
    """The bridge of one system as its pod starts it, and a way to ask it for a job."""
    config = FTPConfig(host="127.0.0.1", port=zos.port, user="demojob", password="s3cret", timeout_s=timeout_s, transport_mode="plain",
                       plain_ftp_accepted=True, max_sessions=1, enabled_tools=DEFAULT_ENABLED_TOOLS, systems=("SYSA",),
                       security_product_decides=frozenset({"datasets", "jobs"}))
    client = TestClient(create_app(config, connect_backend, auth_token="t" * 32, breaker=LogonBreaker(state_file=tmp_path / "count"),
                                   jobs=jobs and json.dumps(jobs)), headers={"Authorization": "Bearer " + "t" * 32})

    def ask(action, **more):
        return client.post("/jobs", json={"system": "SYSA", "action": action, "within_s": 5} | more)
    return client, ask


def test_a_connector_runs_jobs_on_a_route_of_its_own_and_only_with_a_jobs_block(zos, tmp_path, monkeypatch):
    client, ask = connector(zos, tmp_path)
    plain, asks_plain = connector(zos, tmp_path, None)
    listing_of_tools = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    assert client.post("/mcp", json=listing_of_tools).json() == plain.post("/mcp", json=listing_of_tools).json()
    assert asks_plain("assemble", source=SOURCE).status_code == 404
    assert client.post("/jobs", json={"system": "SYSA", "action": "jobs"}, headers={"Authorization": "Bearer no"}).status_code == 401
    for wrong in ({"system": "SYSB"}, {"source": 5}, {"macro_libraries": "A.B"}, {"action": "submit"}, {"within_s": "soon"}):
        assert ask(**{"action": "assemble", "source": SOURCE} | wrong).status_code in (400, 409)
    assert zos.jobs == [] and zos.logons == 0
    # One session at a time is all this connector may have, so each call gives its own back.
    done = ask("assemble", source=SOURCE).json()
    assert done["text"] == "Assembled on SYSA, job JOB04711: return code 8, 1 statement flagged."
    assert done["lines"] == ["Line 2: ASMA044E Undefined symbol - SAVEARX"] and len(zos.jobs) == 1
    page = ask("part", id=done["id"], part="listing").json()
    assert (page["text"], page["lines"][-1]) == (f"The listing of {done['id']} on SYSA.", " Return Code 008")
    assert ask("jobs").json()["lines"][0].startswith(f"{done['id']}: assembly, sent ")
    assert ask("jcl", kind="disassemble").json()["lines"][0].startswith("//DEMO0000 JOB ") and len(zos.jobs) == 1
    assert ask("delete", id=done["id"]).json()["text"].endswith("was deleted.") and zos.data == {}
    # An error once the work began is no refused request: the agent would tell that nothing was sent.
    with monkeypatch.context() as broken, pytest.raises(ValueError, match="in the work"):
        broken.setattr(JobService, "assemble", lambda *_args, **_more: float("in the work"))
        ask("assemble", source=SOURCE)
    zos.replies = {"PASS": "530 PASS command failed"}  # [UG 100]
    assert "refused the logon" in ask("jobs").json()["text"]
    zos.replies = {}
    # A refused logon of a job stops the reads of the same user, and the other way round.
    assert client.get("/readyz").status_code == 503
    assert "sends no logon" in ask("assemble", source=SOURCE).json()["text"] and zos.logons == 5


def test_a_call_that_gets_no_session_says_that_all_are_in_use(zos, tmp_path, monkeypatch):
    zos.run = never_ends
    monkeypatch.setattr(Pauses, "held", threading.Event())
    _, ask = connector(zos, tmp_path, timeout_s=0.5)  # one session, and a call waits 0.5 s for it
    first = threading.Thread(target=ask, args=("assemble",), kwargs={"source": SOURCE})
    first.start()
    while not zos.jobs:
        time.sleep(0.01)
    calls = [("assemble", {"source": SOURCE}), ("result", {"id": "J00A0000"}), ("part", {"id": "J00A0001", "part": "log"}), ("jobs", {}),
             ("delete", {"id": "J00A0002"})]
    texts = [reply.json()["text"] for reply in at_once(*[partial(ask, action, **more) for action, more in calls])]
    Pauses.held.set()
    first.join()
    assert texts == ["All sessions that this service may have with SYSA are in use, so nothing was sent. Try again in a moment."] * 5
    assert (len(zos.jobs), zos.logons) == (1, 1)


def test_the_operator_prints_the_jcl_and_runs_the_self_test_through_the_running_service(zos, tmp_path, monkeypatch, capsys):
    client, _ = connector(zos, tmp_path)
    monkeypatch.setattr(operate.urllib.request, "urlopen", lambda asked, timeout: io.BytesIO(
        client.post("/jobs", content=asked.data, headers=dict(asked.header_items())).content))
    monkeypatch.setenv("MCP_BRIDGE_AUTH_TOKEN", "t" * 32)
    assert operate.main(["jcl"]) == 2 and "no jobs block" in capsys.readouterr().out
    monkeypatch.setenv("MCP_JOBS", json.dumps(BLOCK))
    assert operate.main(["jcl", "disassemble"]) == 0 and zos.logons == 0
    first, card, *_ = capsys.readouterr().out.splitlines()
    assert first == "The job as SYSA would get it now, with an example id. Nothing was sent." and card.startswith("//DEMO0000 JOB ")
    assert operate.main(["jcl", "program"]) == 2 and "no programs are written for this connector" in capsys.readouterr().out
    assert operate.main(["self-test"]) == 0 and capsys.readouterr().out.splitlines()[-1] == "Output deleted: ok"
    zos.replies = {"PASS": "530 PASS command failed"}  # [UG 100]
    assert operate.main(["self-test"]) == 1 and "Logon: failed: the logon was refused" in capsys.readouterr().out


def test_a_long_source_says_how_to_go_on(zos, tmp_path):
    def run(zos, job_id, work):
        for kind, lines in (("DSM", [f"L{n}" for n in range(201)]), ("LIST", ["1"]), ("OK", [f"ROSETTA OK {job_id}"]),
                            ("DONE", [f"ROSETTA DONE {job_id}"])):
            zos.data[f"{work}.{job_id}.{kind}"] = ("WORK01", lines)
    zos.run = run
    _, ask = connector(zos, tmp_path)
    done = ask("disassemble", library="A.LOAD", module="M").json()
    assert done["text"] == f"Disassembled on SYSA, job JOB04711. This is its first page. For the next one ask: source of {done['id']} page 2."
    assert (len(done["lines"]), ask("part", id=done["id"], part="source", page=2).json()["lines"]) == (200, ["L200"])


ONE_LINE = "//@JOB@ JOB (1),'@ID@',MSGCLASS=X"


@pytest.mark.parametrize("text, line, words", [
    ("", 1, "must start with"),
    ("//DEMOJOBA JOB (1),'@ID@',MSGCLASS=X", 1, "must start with"),
    ("//* first a comment\n" + ONE_LINE, 1, "must start with"),
    (ONE_LINE.replace("@ID@", "ME"), 1, "@ID@ is missing"),
    (ONE_LINE.replace("'@ID@'", "ME") + "\n//* @ID@", 2, "@ID@ is missing"),
    (ONE_LINE + ",\n// NOTIFY=@ID@", 2, "@ID@ stands there a second time"),
    (ONE_LINE + "\n//* @JOB@", 2, "@JOB@ stands there a second time"),
    ("//@JOB@ JOB (1),'@ID@',CLASS=A", 1, "MSGCLASS is missing"),
    ("//@JOB@ JOB (1,MSGCLASS=X),'@ID@ ,MSGCLASS=X'", 1, "MSGCLASS is missing"),
    ("//@JOB@ JOB (1),'@ID@',MSGCLASS=,CLASS=A", 1, "MSGCLASS is missing"),
    (ONE_LINE + ",CLASS=A,NOTIFY=SOMEBODY,REGION=0M", 1, "past column 71"),
    (ONE_LINE + ",", 1, "no line continues it"),
    (ONE_LINE + ",\n//* a comment", 1, "no line continues it"),
    (ONE_LINE + ",\n//" + " " * 14 + "CLASS=A", 2, "column 4 to 16"),
    (ONE_LINE + ",\n//CLASS=A", 2, "must continue it"),
    (ONE_LINE + "\n// CLASS=A", 2, "does not end with a comma"),
    (ONE_LINE + ",USER='A\n// B'", 1, "apostrophes"),
    (ONE_LINE + "\n//@JOB@ JOB (1)", 2, "one JOB statement only"),
    (ONE_LINE + "\n//STEP EXEC PGM=IEFBR14", 2, "steps come from the template"),
    (ONE_LINE + "\n//JOBLIB DD DISP=SHR,DSN=A.B", 2, "steps come from the template"),
    (ONE_LINE + "\n//P PROC", 2, "steps come from the template"),
    (ONE_LINE + "\n//", 2, "steps come from the template"),
    (ONE_LINE + ",\n//*MAIN ORG=A\n// CLASS=A", 2, "JES3 ignores its statements between"),
    (ONE_LINE + "\n//*MAIN", 2, "//*MAIN has no parameter"),
    (ONE_LINE + "\n//*MAIN ORG=@ID@", 2, "@ID@ stands there a second time"),
    (ONE_LINE + "\n//*MAIN ORG=" + "A" * 61, 2, "past column 72"),
    (ONE_LINE + "\n//*MAIN ORG=A " + "x" * 58, 2, "a comment goes past column 71"),
    (ONE_LINE + "\n//*MAIN ORG=A,", 2, "no line continues it"),
    (ONE_LINE + "\n//*MAIN ORG=A, why\n//*CLASS=B", 2, "without a comment"),
    (ONE_LINE + "\n//*MAIN ORG=A,\n//* CLASS=B", 3, "in column 4"),
    (ONE_LINE + "\n//*MAIN ORG=A,\n// CLASS=B", 3, "in column 4"),
    (ONE_LINE + "\n//*MAIN ORG=A,\n//*FORMAT PR,DDNAME=", 3, "in column 4"),
    (ONE_LINE + "\n//*MAIN ORG=A,\n//*DATASET DDNAME=ASM.SYSIN", 3, "in column 4"),
    (ONE_LINE + "\n//*MAIN SETUP=(A.B,\n//*A.C)", 2, "the list of SETUP cannot go on"),
    (ONE_LINE + "\n//*NET NETID=A,DEVPOOL=(ANY,\n//*3390,1)", 2, "the list of DEVPOOL cannot go on"),
    (ONE_LINE + "\n//*NETACCT ACCT=1,\n//*ROOM=2", 2, "write a second"),
    (ONE_LINE + "\n//*DATASET DDNAME=ASM.SYSIN", 2, "//*DATASET does not belong here: it brings data"),
    (ONE_LINE + "\n//*ENDDATASET", 2, "//*ENDDATASET does not belong here: it brings data"),
    (ONE_LINE + "\n//*PROCESS OUTSERV", 2, "//*PROCESS does not belong here: it replaces"),
    (ONE_LINE + "\n//*ENDPROCESS", 2, "//*ENDPROCESS does not belong here: it replaces"),
    (ONE_LINE + "\n//*ROUTE XEQ NODE1", 2, "a second JOB statement"),
    (ONE_LINE + "\n//**VARY,280,OFFLINE", 2, "operator command"),
    (ONE_LINE + "\n//*MIAN CLASS=A", 2, "none of the JES3 statements known here"),
    (ONE_LINE + "\n/*MAIN CLASS=A", 2, "JES3 statements start with //*"),
    (ONE_LINE + "\n/*JOBPARM S=ANY", 2, "JES2 control statement"),
    (ONE_LINE + "\nCLASS=A", 2, "must start with //"),
    (ONE_LINE + "\n//*\tx", 2, "outside ASCII"),
])
def test_a_job_statement_that_is_more_or_less_than_one_is_refused_with_its_line(text, line, words):
    with pytest.raises(JobStatementError, match=re.escape(words)) as refused:
        JobStatement.parse(text)
    assert refused.value.line == line and str(refused.value).startswith(f"job statement, line {line}: ")


@pytest.mark.parametrize("on_job, behind, names, systems", [
    (",SYSTEM=(SY1,SY2)", "", True, ("SY1", "SY2")), (",SCHENV=TEST", "", True, ()), (",SYSTEM=ANY", "", False, ()),
    ("", "//*MAIN FAILURE=CANCEL,\n//*SYSTEM=(SY1,\n//*SY2)", True, ("SY1", "SY2")), ("", "//* SYSTEM=SY1", False, ()),
    (",SYSTEM=(-SY1,SY2)", "//*MAIN SYSTEM=/SY3", False, ()),
    # What the JOB statement says is what JES3 goes by.
    (",SYSTEM=SY1,CLASS=A", "//*MAIN SYSTEM=SY2", True, ("SY1",)), (",SYSAFF=M1", "//*MAIN SYSTEM=SY2,FAILURE=CANCEL", True, ())])
def test_a_job_statement_tells_whether_it_names_a_system(on_job, behind, names, systems):
    statement = JobStatement.parse(f"{ONE_LINE}{on_job}\n{behind}")
    assert (statement.names_system, statement.systems) == (names, systems)


def test_the_example_of_a_job_statement_is_one():
    example = JobStatement.parse((TEMPLATE_DIR / "job-statement.example").read_text())
    assert example.systems == ("TESTSYS",)
    example.require_one_run(spool=True)  # it serves programs too
    assert example.render("DEMOJOBA", "J7KAAAAA")[0] == "//DEMOJOBA JOB (ACCOUNT),'J7KAAAAA',CLASS=A,MSGCLASS=X,"
    # Values are the site's, a comment behind the parameters too.
    JobStatement.parse("//@JOB@ JOB (1),'IT''S @ID@',MSGCLASS=X, first\n// CLASS=NONE second")


def test_the_jes3_statements_for_a_whole_job_pass_unchanged(zos, user):
    """The forms are those of the JCL Reference, "JES3 control statements". A value of the JOB statement may stand there again."""
    behind = [
        "//*NETACCT PNAME='A B',ACCT=1", "//*NETACCT ROOM=2",
        "//*NET NETID=N1,RELEASE=(JOB35,JOB27Z,", "//*WRITJB,JOBABC)",
        "//*******", "//* a comment",
        "//*MAIN SYSTEM=SY1,LINES=(5,C),SETUP=(ASM.SYSLIB),", "//*FAILURE=RESTART,CLASS=B a comment",
        "//*MAIN ORG=" + "A" * 60,  # to column 72
        "//*FORMAT PR,DDNAME=JESMSGLG,DEST=ANYLOCAL,", "//*COPIES=2",
        "//*OPERATOR THIS, IS A TEXT" + " TO COLUMN 80" * 4]
    statement = JobStatement.parse("\n".join([ONE_LINE + ",SYSTEM=SY2", *behind]))
    jcl = service(zos, user, job_statement=statement).jcl("assemble")
    assert jcl[1 : len(behind) + 1] == behind and jcl[len(behind) + 1].startswith("//CLEAN ")


JOB = "JOB04711"


def spooled(files, log=("IEF142I DEMOJOBA ASM - STEP WAS EXECUTED - COND CODE 0008",), of=None, done=True, **shown):
    """A job that leaves its output on the spool. The messages are those of System Messages 8; the dash behind the step's
    name is [guess]."""
    def run(zos, job_id, work):
        jcl = [f"        1 {line}".replace(job_id, of or job_id) for line in zos.jobs[-1] if line.startswith("//")]
        named = {"name": f"DEMO{job_id[-4:]}"} | shown
        messages = [line.replace("DEMOJOBA", named["name"]) for line in log]
        zos.spool[zos.number()] = OnSpool([("JESMSGLG", ["J E S  J O B  L O G"]), ("JESJCL", jcl), ("JESYSMSG", messages), *files], **named)
        if done:
            zos.data[f"{work}.{job_id}.DONE"] = ("WORK01", [f"ROSETTA DONE {job_id}"])
    return run


LISTED = (("SYSPRINT", listing("")), ("SYSTERM", [" ASMA044E Undefined symbol - SAVEARX"]))
SOURCE_BACK = (("SYSPUNCH", ["L1       CSECT", "         END"]), ("SYSPRINT", ["1 a listing"]))


class Machine:
    """Runs the JCL of a job step by step as MVS does in what matters here: a new data set that exists already ends the job with
    a JCL error, and a job that the system starts again begins with its first step. What a run left stays; that the output of
    both runs stands on the spool is [guess]."""

    def __init__(self, zos, work, job_id):
        self.zos, self.work, self.job_id = zos, work, job_id
        self.files, self.log = [], []
        self.written = {"ASM": {"SYSPRINT": listing(f"{work}.{job_id}.SRC"), "SYSTERM": [" ASMA044E Undefined symbol"]},
                        "DASM": {"SYSPUNCH": ["L1       CSECT", "         END"], "SYSPRINT": ["1 a listing"]}}

    def run(self, jcl, stops_in=None):
        text = re.sub(r",\n// +", ",", "\n".join(jcl))
        for step in re.split(r"\n(?=//\w+ +EXEC )", text)[1:]:
            name, dds = step.split()[0][2:], re.findall(r"^//(\w+) +DD +(\S+)", step, re.MULTILINE)
            named = {dd: found[1] for dd, rest in dds if (found := re.search(r"DSN=([^,]+)", rest))}
            if any("DISP=(NEW," in rest and named[dd] in self.zos.data for dd, rest in dds):
                self.log += [f"IEF272I DEMOJOBA {name} - STEP WAS NOT EXECUTED", "IEF453I DEMOJOBA - JOB FAILED - JCL ERROR"]
                return
            written = self.written.get(name, {"SYSUT2": re.findall(r"^ROSETTA .*", step, re.MULTILINE)})
            for dd, rest in dds:
                lines = written.get(dd, [])[: 1 if name == stops_in else None]
                if "DISP=(NEW," in rest:
                    self.zos.data[named[dd]] = ("WORK01", lines)
                elif "SYSOUT=*" in rest:
                    self.files.append((dd, lines))
            if name == stops_in:
                return
            for dd, rest in dds:
                if "DISP=(MOD,DELETE)" in rest:
                    self.zos.data.pop(named[dd], None)
            self.log.append(f"IEF142I DEMOJOBA {name} - STEP WAS EXECUTED - COND CODE {'0008' if name == 'ASM' else '0000'}")


@pytest.mark.parametrize("route, kind, stops_in", [
    ("data_sets", "assemble", "ASM"), ("data_sets", "assemble", "FIN"), ("data_sets", "disassemble", "DASM"),
    ("data_sets", "disassemble", "OK"), ("spool", "assemble", "ASM"), ("spool", "assemble", "FIN"),
    ("spool", "disassemble", "DASM")])
def test_a_job_that_the_system_starts_again_ends_in_the_report_of_a_whole_run(zos, user, route, kind, stops_in):
    def run(zos, job_id, work):
        machine = Machine(zos, work, job_id)
        for stop in (stops_in, None):
            machine.run(zos.jobs[-1], stop)
        spooled(machine.files, log=machine.log, done=False)(zos, job_id, work)
    zos.run = run
    system = service(zos, user, results=route)
    if kind == "assemble":
        report = system.assemble(SOURCE, within_s=5)
        assert (report.state, report.reason, report.return_code) == (State.READ, None, 8)
        assert [(m.code, m.line) for m in report.messages] == [("ASMA044E", 2)]
    else:
        report = system.disassemble("A.LOAD", "M", within_s=5)
        assert (report.state, report.reason, report.text) == (State.READ, None, ("L1       CSECT", "         END"))
    assert len(zos.jobs) == 1


def in_jes_mode(commands):
    found, jes = [], False
    for command in commands:
        if command.startswith("SITE FILETYPE="):
            jes = command.endswith("JES")
        elif jes and command.split()[0] not in ("TYPE", "PASV", "QUIT", "NOOP"):
            found.append(command)
    return found


@pytest.mark.parametrize("of_user, prefix, asked", [("DEMOJOB", "DEMO", ["SITE JESJOBNAME=DEMO*"]), ("DEMOJOB", "T1", ["SITE JESJOBNAME=T1*"]),
                                                    ("DEMO", "DEMO", [])], ids=["part of the user's name", "another one", "the user's name"])
def test_a_result_on_the_spool_is_found_by_its_id_and_stays_until_somebody_deletes_it(zos, user, of_user, prefix, asked):
    user = replace(user, name=of_user)
    log = "IEF142I {} ASM - STEP WAS EXECUTED - COND CODE 0008"

    def run(zos, job_id, work):
        name = zos.jobs[-1][0].split()[0][2:]
        spooled(LISTED, log=(log.format(name), f"IEF142I {name} FIN - STEP WAS EXECUTED - COND CODE 0000"), name=name)(zos, job_id, work)
    zos.run = run
    changes = {"results": "spool", "job_prefix": prefix}
    report = service(zos, user, **changes).assemble(SOURCE, within_s=5)
    assert (report.state, report.reason, report.return_code, report.flagged, report.job) == (State.READ, None, 8, 1, JOB)
    assert [(step.name, step.code, step.abend) for step in report.steps] == [("ASM", 8, None), ("FIN", 0, None)]
    assert [m.line for m in report.messages] == [None]  # the listing names another data set than this job's source
    assert [line for line in zos.jobs[0] if "SYSOUT" in line] == [
        "//SYSPRINT DD SYSOUT=*,DCB=(RECFM=FBA,LRECL=133)", "//SYSTERM  DD SYSOUT=*,DCB=(RECFM=FBA,LRECL=133)"]
    # In JES mode a name of a data set would submit it, so only this job's number is ever sent there.
    allowed = rf"STOR '{PREFIX}\.JOB'|LIST {JOB}|RETR {JOB}\.\d"
    sent = [command for command in in_jes_mode(zos.commands) if not command.startswith("SITE ")]
    assert sent and all(re.fullmatch(allowed, command) for command in sent), sent
    assert [command for command in zos.commands if "JESJOBNAME" in command] == asked
    later = service(zos, user, **changes)  # another process, which has the id only
    assert (later.result(report.job_id, within_s=5).return_code, set(zos.spool)) == (8, {JOB})
    assert later.part(report.job_id, "LOG", 1, within_s=5).lines[1] == log.format(prefix + report.job_id[len(prefix) - 8:])
    for _reader in range(2):
        whole = later.part(report.job_id, "LIST", 1, within_s=5)
        assert (list(whole.lines), whole.more) == (listing(""), False)
    assert told_part(whole, "SYSA", report.job_id, "LIST", 1) == f"The listing of {report.job_id} on SYSA."
    assert told_delete(later.delete(report.job_id, within_s=5)) == f"What the job {report.job_id} left on SYSA was deleted."
    assert (zos.spool, zos.data) == ({}, {})
    assert later.result(report.job_id, within_s=5).reason is later.delete(report.job_id, within_s=5).reason is Reason.UNKNOWN_ID


@pytest.mark.parametrize("log, reason, words", [
    ("IEF142I DEMOJOBA DASM - STEP WAS EXECUTED - COND CODE 0000", None, "Disassembled on SYSA, job JOB04711."),
    ("IEF142I DEMOJOBA DASM - STEP WAS EXECUTED - COND CODE 0000\nIEF142I DEMOJOBA DASM - STEP WAS EXECUTED - COND CODE 0004", Reason.INCOMPLETE,
     "may be incomplete. The job's log shows return code 4 for step DASM. Ask:"),
    ("IEF142I DEMOJOBA FIN - STEP WAS EXECUTED - COND CODE 0000", Reason.INCOMPLETE,
     "may be incomplete. The job's log does not show how step DASM ended. Ask:"),
    ("IEF450I DEMOJOBA DASM - ABEND=SD37 U0000 REASON=00000004", Reason.INCOMPLETE,
     "may be incomplete. Step DASM ended abnormally, code SD37. Ask:"),
], ids=["code 0", "code 4 after a restart", "no code", "no space"])
def test_only_a_return_code_0_makes_a_source_on_the_spool_whole(zos, user, log, reason, words):
    zos.run = spooled(SOURCE_BACK, log=log.splitlines())
    system = service(zos, user, results="spool")
    report = system.disassemble("A.LOAD", "M", within_s=5)
    assert (report.state, report.reason, report.text) == (State.READ, reason, ("L1       CSECT", "         END"))
    assert words in told(report)
    source = system.part(report.job_id, "DSM", 1, within_s=5)
    assert (source.lines, len(source.notes)) == (report.text, 0 if reason is None else 1)
    assert system.part(report.job_id, "LIST", 1, within_s=5).lines == ("1 a listing",)
    assert reason is None or source.notes[0].endswith("so this source may be incomplete.")


STEP_SEEN = {
    "0": "IEF142I DEMOJOBA {} - STEP WAS EXECUTED - COND CODE 0000", "8": "IEF142I DEMOJOBA {} - STEP WAS EXECUTED - COND CODE 0008",
    "abend": "IEF450I DEMOJOBA {} - ABEND=S0C4 U0000 REASON=00000004", "not run": "IEF272I DEMOJOBA {} - STEP WAS NOT EXECUTED.",
    "silent": "of {} nothing"}
STEP_TOLD = {
    "0": " The job's log shows return code 0 for step {}.", "8": " The job's log shows return code 8 for step {}.",
    "abend": " Step {} ended abnormally, code S0C4.", "not run": " Step {} was not run.",
    "silent": " The job's log does not show how step {} ended."}
CLASS = " can have been printed or deleted. The output class is MSGCLASS in the JOB statement that the site wrote."


def sentence(route, kind, step, first, second):
    """What is told, from the state of the output that tells the outcome (listing or source) and of the other one."""
    ended = "The job J7KX0001 ended on SYSA" + (", job JOB04711" if route == "spool" else "")
    done = "on SYSA" + (", job JOB04711" if route == "spool" else "")
    seen = STEP_TOLD[step].format("ASM" if kind == "assemble" else "DASM") if route == "spool" else " The job's own log may say why."
    wrote = route == "spool" and step in ("0", "8")
    if first == "cut" or (second == "cut" and (kind == "assemble" or first != "whole")):
        return f"{ended}, but its result was not read to the end. Ask again: result of J7KX0001."
    if kind == "assemble":
        if first == "whole":
            also = " Its output of messages is not visible to this service." if second == "absent" else ""
            return f"Assembled {done}: return code 8, 1 statement flagged.{also}"
        if first == "empty":
            known = ("return code. More may be flagged than its messages say." if second == "whole" else
                     "return code and there are no messages to read, so what was flagged is not known.")
            return f"{ended}, but its listing stops before the assembler's {known} Its listing is empty.{seen}"
        if second == "absent":
            gone = f" They{CLASS}" if wrote else ""
            return f"{ended}, but its listing and its output of messages are not visible to this service.{gone}{seen}"
        return f"{ended}, but its listing is not visible to this service.{f' It{CLASS}' if wrote else ''}{seen}"
    listed = {"whole": " Ask: listing of J7KX0001.", "cut": " Ask: listing of J7KX0001.", "empty": " Its listing is empty.",
              "absent": " Its listing is not visible to this service."}[second]
    if first == "whole":
        if step == "0":
            return f"Disassembled {done}.{listed if second == 'absent' else ''}"
        ask = " Ask: listing of J7KX0001." if second == "empty" else listed
        return (f"{ended} and left a disassembled source, but there is no sign that the disassembler ended with return code 0, so the "
                f"source may be incomplete.{seen}{ask}")
    if first == "empty":
        return f"{ended}, and left no disassembled source.{listed}{seen}"
    if second == "absent":
        gone = f" They{CLASS}" if wrote else ""
        return f"{ended}, but its disassembled source and its listing are not visible to this service.{gone}{seen}"
    gone = f" It{CLASS}" if wrote and step == "0" else ""
    return f"{ended}, but its disassembled source is not visible to this service.{gone}{seen}{listed if second == 'whole' else ''}"


@pytest.mark.parametrize("route, kind, sentences", [
    ("data_sets", "assemble", 16), ("data_sets", "disassemble", 20), ("spool", "assemble", 40), ("spool", "disassemble", 56)])
def test_each_state_of_a_jobs_output_has_its_sentence_and_reading_deletes_nothing(zos, user, route, kind, sentences):
    """Every state of both outputs, with every way the step can end that the sentence tells apart. The job's JCL on the spool
    is what MSGLEVEL=0 leaves: the JOB statement (JCL Reference, "MSGLEVEL parameter")."""
    job_id, letter = "J7KX0001", "A" if kind == "assemble" else "D"
    job_id = job_id.replace("X", letter)
    base = f"{PREFIX}.D26357.{job_id}"
    parts = ("LIST", "MSGS") if kind == "assemble" else ("DSM", "LIST")
    dds = {"LIST": "SYSPRINT", "MSGS": "SYSTERM", "DSM": "SYSPUNCH"}
    text = {"LIST": listing("") if kind == "assemble" else ["1 a listing"], "MSGS": [" ASMA044E Undefined symbol"], "DSM": ["         END"]}
    steps = list(STEP_SEEN) if route == "spool" else ["0", "8"] if kind == "disassemble" else ["8"]
    played, wrong = 0, []
    for step, *states in itertools.product(steps, *[("whole", "empty", "absent", "cut")] * 2):
        due = sentence(route, kind, step, *states)
        if step != steps[0] and due == sentence(route, kind, steps[0], *states):
            continue
        there = {part: [] if state == "empty" else text[part] for part, state in zip(parts, states, strict=True) if state != "absent"}
        cut = [part for part, state in zip(parts, states, strict=True) if state == "cut"]
        zos.data = {f"{base}.{name}": ("WORK01", [line]) for name, line in (("SRC", "x"), ("DONE", f"ROSETTA DONE {job_id}"))}
        zos.spool = {}
        if route == "spool":
            zos.data[f"{base}.{JOB}"] = ("WORK01", ["x"])
            zos.spool[JOB] = OnSpool([("JESJCL", [f"        1 //DEMO0001 JOB (1),'{job_id}',MSGCLASS=X,MSGLEVEL=0"]),
                                      ("JESYSMSG", [STEP_SEEN[step].format("ASM" if kind == "assemble" else "DASM").replace("DEMOJOBA", "DEMO0001")]),
                                      *((dds[part], lines) for part, lines in there.items())])
            zos.replies = {f"RETR {JOB}.{3 + list(there).index(part)}": "+451 aborted" for part in cut}
        else:
            zos.data |= {f"{base}.{part}": ("WORK01", lines) for part, lines in there.items()}
            if kind == "disassemble" and step == "0":
                zos.data[f"{base}.OK"] = ("WORK01", [f"ROSETTA OK {job_id}"])
            zos.replies = {f"RETR '{base}.{part}'": "+451 aborted" for part in cut}
        kept = (dict(zos.data), dict(zos.spool))
        system = service(zos, user, results=route)
        said = told(system.result(job_id, within_s=5)).replace(job_id, "J7KX0001")
        if said != due:
            wrong.append((step, states, said, due))
        for part in parts:
            if part not in there:
                given = system.part(job_id, part, 1, within_s=5)
                assert (given.lines, given.reason) == ((), Reason.MISSING)
        assert (zos.data, zos.spool) == kept
        played += 1
    assert not wrong, "\n".join(map(str, wrong[:10]))
    assert played == sentences
    if route == "spool":  # the self-test's letter, or any other: the id does not say what the job was for
        zos.data = {name.replace(job_id, "J7KS0001"): (volume, [line.replace(job_id, "J7KS0001") for line in lines])
                    for name, (volume, lines) in kept[0].items()}
        zos.spool, zos.replies = kept[1], {}
        zos.spool[JOB].files = [(dd, [line.replace(job_id, "J7KS0001") for line in lines]) for dd, lines in zos.spool[JOB].files]
        report = system.result("J7KS0001", within_s=5)
        assert (report.reason, report.text, "nothing was deleted" in told(report)) == (Reason.NO_KIND, (), True)
        assert system.part("J7KS0001", "LOG", 1, within_s=5).lines and JOB in zos.spool


def test_an_output_that_goes_between_the_list_and_the_read_is_told_as_missing(zos, user):
    zos.run = spooled(LISTED)
    zos.replies = {f"RETR {JOB}.4": f"550 No spool files available for {JOB}"}  # [UG 148]
    report = service(zos, user, results="spool").assemble(SOURCE, within_s=5)
    assert (report.reason, report.missing, [m.code for m in report.messages]) == (Reason.MISSING, ("LIST",), ["ASMA044E"])


@pytest.mark.parametrize("job, state, reason, words", [
    ({"files": LISTED, "log": ["IEF452I DEMOJOBA - JOB NOT RUN - JCL ERROR"], "completion": "(JCL error)", "done": False},
     State.READ, Reason.JCL_ERROR, "the system reports a JCL error. It uses the same words for a job that was cancelled"),
    ({"files": [], "log": ["IEF452I DEMOJOBA - JOB NOT RUN - JCL ERROR"], "completion": "ABEND=S222"}, State.READ, Reason.JCL_ERROR, "the system reports a JCL error."),
    ({"files": LISTED[:1], "log": ["IEF450I DEMOJOBA ASM - ABEND S222 REASON=00000000"], "completion": "ABEND=222"},
     State.READ, Reason.CANCELLED, "was cancelled on SYSA, job JOB04711. Step ASM ended abnormally, code S222."),
    ({"files": [], "log": ["IEF472I DEMOJOBA ASM - COMPLETION CODE - SYSTEM=806 USER=0000 REASON=00000004"]},
     State.READ, Reason.MISSING, "its output of messages are not visible to this service. Step ASM ended abnormally, code S806."),
    ({"files": [], "log": [], "completion": "ABEND=806"}, State.READ, Reason.MISSING, "The job ended abnormally, code S806. The job's log does not show how step ASM ended."),
    ({"files": [], "log": [], "completion": "ABEND=U0016"}, State.READ, Reason.MISSING, "The job ended abnormally, code U0016. "),
    ({"files": LISTED, "status": "HELD", "completion": "", "done": False}, State.LATE, Reason.HELD, "is held on SYSA"),
    ({"files": LISTED, "status": "ACTIVE", "completion": "STEP=ASM", "done": False}, State.LATE, None, "no sign yet that it ended"),
    ({"files": LISTED, "name": "DEMOJOBB"}, State.FINISHED, Reason.NOT_OURS, "so it is not shown."),
    ({"files": LISTED, "of": "J7KZZZZZ"}, State.FINISHED, Reason.NOT_OURS, "so it is not shown."),
], ids=["JCL error", "JCL error of a job listed as cancelled", "cancelled", "abend", "abend in the list only", "user abend in the list only", "held", "active", "another job's name", "another job's id"])
def test_a_job_that_did_not_run_to_its_end_is_told_as_what_jes_shows(zos, user, job, state, reason, words):
    zos.run = spooled(**job)
    report = service(zos, user, results="spool").assemble(SOURCE, within_s=5)
    assert (report.state, report.reason, report.submitted, report.return_code) == (state, reason, "yes", None)
    assert words in told(report)
    if state is not State.READ:
        assert (report.text, report.messages, report.steps) == ((), (), ())
    assert not any(command.startswith("DELE") for command in zos.commands)


def test_a_job_that_the_list_shows_as_cancelled_keeps_its_return_code_where_its_listing_is_whole(zos, user):
    zos.run = spooled(LISTED, log=(), completion="ABEND=S222")
    report = service(zos, user, results="spool").assemble(SOURCE, within_s=5)
    assert (report.state, report.reason, report.return_code, report.flagged) == (State.READ, None, 8, 1)
    assert "return code 8, 1 statement flagged. The job ended abnormally, code S222." in told(report)


@pytest.mark.parametrize("how, reason", [
    ("not listed", Reason.NO_OUTPUT), ("refused", Reason.NO_OUTPUT), ("listed without files", Reason.NO_OUTPUT),
    ("files gone", Reason.NO_OUTPUT), ("cut", Reason.FTP_FAILED), ("no number", Reason.NO_NUMBER), ("no row read", Reason.NOT_READ)])
def test_an_ended_job_without_visible_output_is_told_as_that(zos, user, how, reason):
    def run(zos, job_id, work):
        spooled(LISTED)(zos, job_id, work)
        if how == "not listed":
            del zos.spool[JOB]
        elif how == "listed without files":
            zos.spool[JOB].files = []
        elif how == "no row read":  # so nothing shows whose output this is
            zos.spool[JOB].files = [(f"{ddname[:7]}?", lines) for ddname, lines in zos.spool[JOB].files]
        zos.replies = {
            "refused": {f"LIST {JOB}": "550 LIST fails: NODE1.DEMOJOB.DEMOJOBA.JOB04711. User not authorized."},  # [UG 141], for RETR
            "files gone": {f"RETR {JOB}.2": f"550 No spool files available for {JOB}"},  # [UG 148]
            "cut": {f"RETR {JOB}.4": "+451 aborted"},  # [guess]
        }.get(how, {})
    zos.run = run
    if how == "no number":
        zos.replies = {f"STOR '{PREFIX}.JOB'": "+250 Transfer completed successfully."}
    system = service(zos, user, results="spool")
    report = system.assemble(SOURCE, within_s=5)
    assert (report.state, report.reason, report.submitted) == (State.FINISHED, reason, "yes")
    assert (report.return_code, report.messages, report.text, report.steps) == (None, (), (), ())
    if reason is Reason.NO_OUTPUT:
        assert "none of its output is visible to this service" in told(report)
    assert system.part(report.job_id, "LIST", 1, within_s=2).reason is reason
    assert len(zos.jobs) == 1
    if how == "no row read":  # what may still be there is not told as deleted
        assert (system.delete(report.job_id, within_s=2).reason, JOB in zos.spool, len(zos.data)) == (reason, True, 3)


def test_a_refused_delete_leaves_the_result_readable(zos, user):
    zos.replies = {f"DELE {JOB}": "550 DELE fails: NODE1.DEMOJOB.DEMOJOBA.JOB04711. User not authorized."}  # [UG 145]
    zos.run = spooled(LISTED)
    system = service(zos, user, results="spool")
    job_id = system.assemble(SOURCE, within_s=5).job_id
    assert told_delete(system.delete(job_id, within_s=5)) == f"SYSA refused to delete what the job {job_id} left. Nothing was deleted."
    assert system.result(job_id, within_s=5).return_code == 8
    zos.replies = {f"DELE '{PREFIX}.D26357.{job_id}.DONE'": "550 in use"}
    assert told_delete(system.delete(job_id, within_s=5)) == (
        f"The job {job_id} was deleted on SYSA. 1 of its data sets could not be; they go after a day.")
    assert system.result(job_id, within_s=5).reason is Reason.UNKNOWN_ID


@pytest.mark.parametrize("route", ["data_sets", "spool"])
def test_a_job_is_not_deleted_while_it_is_read_or_runs_and_not_read_while_it_is_deleted(zos, user, route):
    zos.run = spooled(LISTED) if route == "spool" else assembled
    system = service(zos, user, results=route)
    job_id = system.assemble(SOURCE, within_s=5).job_id
    seen = []
    listing_read = f"RETR {JOB}.4" if route == "spool" else f"RETR '{PREFIX}.D26357.{job_id}.LIST'"
    source_gone = f"DELE '{PREFIX}.D26357.{job_id}.SRC'"
    zos.on = {listing_read: lambda: seen.extend(at_once(lambda: system.delete(job_id, within_s=5), lambda: system.result(job_id, within_s=5)))}
    assert (system.result(job_id, within_s=5).return_code, seen[0].reason, seen[1].return_code) == (8, Reason.IN_USE, 8)
    zos.on = {source_gone: lambda: seen.append(system.result(job_id, within_s=5))}
    assert (system.delete(job_id, within_s=5).reason, seen[2].reason) == (None, Reason.UNKNOWN_ID)
    assert (zos.data, zos.spool) == ({}, {})
    # A job that has not ended is not deleted: on the spool the command would cancel it.
    zos.run = spooled(LISTED, status="ACTIVE", done=False) if route == "spool" else never_ends
    clock = Clock()
    running = service(zos, user, clock, results=route)
    job_id = running.assemble(SOURCE, within_s=5).job_id
    assert "so nothing was deleted" in told_delete(running.delete(job_id, within_s=5))
    clock.at += timedelta(minutes=34)
    assert running.delete(job_id, within_s=5).reason is (Reason.NOT_ENDED if route == "spool" else None)


@pytest.mark.parametrize("route, commands", [("data_sets", 20), ("spool", 29)])
def test_a_delete_that_breaks_at_any_point_never_leaves_a_result_that_reads_as_another(zos, user, route, commands):
    zos.run = spooled(LISTED) if route == "spool" else assembled
    job_id = service(zos, user, results=route).assemble(SOURCE, within_s=5).job_id
    data, spool = zos.data, zos.spool
    wrong = []

    def play(fault):
        zos.data, zos.spool, zos.commands, zos.fault = dict(data), dict(spool), [], fault
        system = service(zos, ServiceUser("DEMOJOB", "s3cret", LogonBreaker()), results=route)
        system.delete(job_id, within_s=5)
        sent, zos.fault = len(zos.commands), (0, "")
        after = system.result(job_id, within_s=5)
        again = system.delete(job_id, within_s=5).reason
        return replace(after, looked_at=None, job_id=None), again, sent
    for number in range(commands + 1):
        for where in ("before", "after") if number else ("",):
            after, again, sent = play((number, where))
            if not number:
                assert (after.reason, sent) == (Reason.UNKNOWN_ID, commands)
            elif not (after.return_code == 8 and after.reason is None or after.reason in (Reason.UNKNOWN_ID, Reason.NO_OUTPUT)):
                wrong.append((number, where, after))
            if again not in (None, Reason.UNKNOWN_ID) or zos.data or zos.spool:
                wrong.append((number, where, again, set(zos.data), set(zos.spool)))
    assert not wrong, "\n".join(map(str, wrong))


def test_the_jobs_that_are_kept_are_listed_without_a_name(zos, user):
    clock = Clock()
    system = service(zos, user, clock, results="spool")
    assert told_jobs(system.jobs(within_s=5)) == ["This service keeps no job on SYSA."]
    zos.run = spooled(LISTED)
    first = system.assemble(SOURCE, within_s=5).job_id
    clock.at += timedelta(minutes=10)
    zos.run = never_ends
    second = system.disassemble("A.LOAD", "M", within_s=5).job_id
    zos.data[f"{PREFIX}.D26357.J00A0000.LIST"] = ("WORK01", ["x"])  # its deletion began
    zos.data[f"{PREFIX}.D26356.J2AA0000.SRC"] = ("WORK01", ["x"])  # older than a day
    head = "Jobs of this service kept on SYSA: 2 of at most 20. Each goes after a day."
    ended = f"{first}: assembly, sent 2026-12-23 09:04 UTC, ended, job JOB04711"
    waiting = f"{second}: disassembly, sent 2026-12-23 09:12 UTC, no sign of its end yet, job JOB04712"
    assert told_jobs(system.jobs(within_s=5)) == [head, waiting, ended]
    clock.at += timedelta(minutes=33)
    assert told_jobs(system.jobs(within_s=5)) == [head, waiting.replace("end yet", "end after 30 minutes"), ended]


@pytest.mark.parametrize("shown, deleted", [
    ({}, True), ({"status": "ACTIVE"}, False), ({"name": "DEMOJOBB"}, False), ({"of": "J7KZZZZZ"}, False)],
    ids=["ours", "still active", "another name", "another id"])
def test_old_output_is_deleted_only_when_it_is_this_services(zos, user, shown, deleted):
    clock = Clock()
    zos.run = spooled(LISTED, **shown)
    system = service(zos, user, clock, results="spool")
    job_id = system.assemble(SOURCE, within_s=5).job_id
    clock.at += timedelta(days=1, minutes=5)
    with system._alone(job_id):
        assert system.clean(within_s=5) == 0
    assert system.clean(within_s=5) == 3  # the source, the number and the finished record
    assert (zos.data, JOB in zos.spool) == ({}, not deleted)
    session = JobSession.open(system._system)
    assert not session.delete_output(SpoolJob(JOB, "INPUT", None, {}))  # there the command would cancel the job
    session.close()
    assert zos.commands[-1] == "QUIT" and f"DELE {JOB}" not in zos.commands[-4:]


def test_one_old_job_that_may_not_be_deleted_does_not_keep_the_others(zos, user):
    """A session sends no deletion after a refused one."""
    zos.data = {f"{PREFIX}.D26356.J2AA000{n}.SRC": ("WORK01", ["x"]) for n in range(3)}
    first, refused, system = next(iter(zos.data)), "550 DELE fails: User not authorized.", service(zos, user)
    zos.replies = {"DELE": refused}
    assert system.clean(within_s=5) == 0 and sum(line.startswith("DELE") for line in zos.commands) == 1
    zos.replies = {f"DELE '{first}'": refused}
    for _ in range(60):  # one cleaning reaches each of the others at an even chance
        if len(zos.data) > 1:
            system.clean(within_s=5)
    assert list(zos.data) == [first]


@pytest.mark.parametrize("command, always, gone, left", [
    ("LIST {}", False, [9, 3], 1), ("RETR {}.2", False, [9, 3], 1), ("DELE {}", False, [9, 3], 1), ("DELE {}", True, [9, 3], 4),
    ("SITE JESJOBNAME=DEMO*", True, [12, 0], 4)], ids=["list", "read", "deletion", "every deletion for good", "the filter for good"])
def test_a_job_that_z_os_refuses_does_not_cost_the_output_of_the_others(zos, user, command, always, gone, left):
    """The cleaning's session asks for no job after it, so the numbers of the others wait for a later one, but two days at most."""
    clock = Clock()
    zos.run, system = spooled(LISTED), service(zos, user, clock, results="spool")
    for _ in range(4):
        system.assemble(SOURCE, within_s=5)
    clock.at += timedelta(days=1, minutes=5)
    zos.replies = {command.format(number): "550 fails: User not authorized." for number in zos.spool}
    deleted = [system.clean(within_s=5)]  # of each job its source, its finished record and its number
    if always:
        clock.at += timedelta(days=2)
    else:
        zos.replies = {}
    deleted.append(system.clean(within_s=5))
    assert (deleted, zos.data, len(zos.spool)) == (gone, {}, left)


def test_the_first_cleaning_comes_soon_after_the_start_of_the_connector(zos, user):
    zos.data, seen = {f"{PREFIX}.D26356.J2AA0000.SRC": ("WORK01", ["x"])}, []

    def wait(seconds):
        seen.append((seconds < 1000, len(zos.data)))
        if len(seen) == 3:
            raise TimeoutError
    with pytest.raises(TimeoutError):
        _clean_by_age(service(zos, user), wait)
    assert seen == [(True, 1), (False, 0), (False, 0)]


def test_an_order_does_not_ask_for_an_old_number_before_its_own_job(zos, user):
    """The number can be another user's job by now. After that refusal the session would not ask for its own."""
    old = f"{PREFIX}.D26356.J2AA0000"
    zos.data = {f"{old}.SRC": ("WORK01", ["x"]), f"{old}.JOB00007": ("WORK01", ["x"])}
    zos.replies = {"LIST JOB00007": "550 RETR fails: NODE1.OTHER.PAY.JOB00007. User not authorized."}
    zos.run = spooled(LISTED)
    system = service(zos, user, results="spool")
    assert system.assemble(SOURCE, within_s=5).return_code == 8
    assert (f"{old}.SRC" in zos.data, f"{old}.JOB00007" in zos.data) == (False, True)
    assert system.clean(within_s=5) == 1 and f"{old}.JOB00007" not in zos.data


def test_the_jcl_can_be_seen_without_sending_anything(zos, user):
    system = service(zos, user, results="spool", step_libraries=("DEMO.ASM",))
    jcl = system.jcl("assemble", macro_libraries=["demo.maclib"])
    system.assemble(SOURCE, within_s=5, macro_libraries=["demo.maclib"])
    submitted = zos.jobs[0]
    job_id = submitted[-2].split()[-1]
    assert [line.replace(job_id, "J00A0000").replace(f"DEMO{job_id[-4:]}", "DEMO0000") for line in submitted] == jcl
    assert "//SYSLIB   DD DISP=SHR,DSN=A.LOAD" in system.jcl("disassemble", library="a.load")
    with pytest.raises(ValueError, match="not a valid z/OS name"):
        system.jcl("disassemble", library="A.B,DISP=OLD")


@pytest.mark.parametrize("route, fault, failed, reason", [
    ("spool", None, None, None),
    ("data_sets", None, None, None),
    ("spool", ("PASS", "530 no"), Stage.LOGON, Reason.LOGON_REFUSED),
    # How a server refuses a new data set, or says that no catalog takes its name, is [guess].
    ("spool", ("STOR", "550 no"), Stage.CREATE, Reason.WRITE_FAILED),
    ("spool", ("STOR", "+550 no"), Stage.CREATE, Reason.WRITE_FAILED),
    ("data_sets", ("STOR", "550 not cataloged: no user catalog"), Stage.CREATE, Reason.NO_CATALOG),
    ("data_sets", ("STOR", "+452 insufficient space"), Stage.CREATE, Reason.NO_SPACE),
    ("spool", ("STOR", "+250 stored, and no catalog knows it"), Stage.READ_BACK, Reason.NOT_FOUND),
    ("data_sets", ("RETR", "550 not authorized"), Stage.READ_BACK, Reason.NOT_FOUND),
    ("spool", ("DELE", "550 no"), Stage.ERASE, Reason.NOT_DELETED),
    ("spool", (f"STOR '{PREFIX}.JOB'", "550 no"), Stage.SUBMIT, Reason.SUBMIT_REFUSED),
    ("spool", "not listed", Stage.OUTPUT_SEEN, Reason.NO_OUTPUT),
    ("spool", "never ends", Stage.JOB_SEEN, Reason.NOT_SEEN),
    ("data_sets", "never ends", Stage.JOB_SEEN, Reason.NOT_SEEN),
    ("spool", "still active", Stage.OUTPUT_SEEN, Reason.NOT_ENDED),
    ("spool", "without files", Stage.OUTPUT_SEEN, Reason.NO_OUTPUT),
    ("spool", "another line", Stage.OUTPUT_READ, Reason.READ_BACK_DIFFERS),
    ("spool", "no record", Stage.OUTPUT_READ, Reason.NO_RECORD),
    ("spool", (f"DELE {JOB}", "550 no"), Stage.DELETE, Reason.NOT_DELETED),
])
def test_the_self_test_names_the_stage_that_fails(zos, user, route, fault, failed, reason):
    def run(zos, job_id, work):
        if fault == "never ends":
            return
        line = "something else" if fault == "another line" else f"ROSETTA TEST {job_id}"
        spooled([("SYSUT2", [line])], log=["IEF142I DEMOJOBA TEST - STEP WAS EXECUTED - COND CODE 0000"], done=fault != "no record", status="ACTIVE" if fault == "still active" else "OUTPUT")(
            zos, job_id, work)
        if fault == "not listed":
            del zos.spool[JOB]
        elif fault == "without files":
            zos.spool[JOB].files = []
    zos.run = run
    if isinstance(fault, tuple):
        zos.replies = dict([fault])
    test = service(zos, user, results=route).self_test(within_s=5)
    stages = list(Stage)
    assert (test.failed, test.reason) == (failed, reason)
    assert list(test.done) == (stages[: stages.index(failed)] if failed else stages)
    lines = told_test(test)
    assert [line.rpartition(": ")[2] == "ok" for line in lines[1:]] == [stage in test.done for stage in stages]
    if failed is None:
        assert (zos.data, zos.spool if route == "spool" else {}) == ({}, {})
        assert not any(".SRC" in line for line in zos.jobs[0])  # no data set of a source; an id may hold the letters
    elif failed is not Stage.DELETE:
        assert lines[-1] == "Output deleted: not tried"
    assert len(zos.jobs) == (stages.index(failed or Stage.DELETE) > stages.index(Stage.SUBMIT))


@pytest.mark.parametrize("route", ["data_sets", "spool"])
def test_everything_that_is_created_or_deleted_lies_under_the_prefix(zos, user, route):
    """By the service's own commands and by the DD statements of its jobs, with a prefix of two qualifiers."""
    def run(zos, job_id, work):
        machine = Machine(zos, work, job_id)
        machine.run(zos.jobs[-1])
        spooled(machine.files, log=machine.log, done=False)(zos, job_id, work)
    zos.run = run
    system = service(zos, user, results=route, prefix="DEMO.WORK")
    assert system.assemble(SOURCE, within_s=5).return_code == 8
    assert system.disassemble("A.LOAD", "M", within_s=5).reason is None
    assert system.self_test(within_s=5).failed is None
    changed = [name for line in zos.commands if (name := line.partition(" ")[2]) and line[:4] in ("STOR", "DELE")]
    for jcl in zos.jobs:
        changed += re.findall(r"DSN=([^,]+),DISP=\((?:NEW|MOD)", re.sub(r",\n// +", ",", "\n".join(jcl)))
    assert len(changed) > 15 and [name for name in changed if not name.strip("'").startswith("DEMO.WORK.")] == [
        "JOB04713"] * (route == "spool")  # of the self-test, which was read


@pytest.mark.parametrize("route, more, code, remarks", [
    ("spool", "", True, []), ("spool", ",COND=(4,LT)", False, ["COND=", "MSGLEVEL"]), ("data_sets", ",COND=((8,LT),(4,EQ))", True, ["COND="]),
    ("data_sets", ",ACCT='COND='", False, [])])
def test_the_self_test_says_what_the_job_statement_leaves_out(zos, user, route, more, code, remarks):
    def run(zos, job_id, work):
        spooled([("SYSUT2", [f"ROSETTA TEST {job_id}"])],
                log=["IEF142I DEMOJOBA TEST - STEP WAS EXECUTED - COND CODE 0000"] if code else ["no step"])(zos, job_id, work)
    zos.run = run
    test = service(zos, user, results=route, job_statement=JobStatement.parse(ONE_LINE + more)).self_test(within_s=2)
    notes = [line for line in told_test(test) if line.startswith("Note: ")]
    assert (test.failed, len(notes)) == (None, len(remarks))
    assert all(words in note for words, note in zip(remarks, notes, strict=True))
