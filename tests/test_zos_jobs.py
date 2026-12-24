"""The job library against a stand-in z/OS FTP server on real sockets (ADR-0027). The server is written from the
documented replies: a STOR in FILETYPE=JES submits, and so does a RETR there."""
from __future__ import annotations

import contextlib
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rosetta.mcp.ftp_backend import FTPSession
from rosetta.zos_jobs import service as jobs
from rosetta.zos_jobs.messages import scan
from rosetta.zos_jobs.service import JobService, Reason, State
from rosetta.zos_jobs.system import JobSystem, ServiceUser, UserHeld
from rosetta.zos_jobs.templates import TEMPLATE_DIR, TemplateError
from rosetta.zos_jobs.texts import told
from tests.test_mcp_ftp_bridge import _generate_tls_fixtures

PREFIX = "DEMO.SYSA.WORK"
SOURCE = "DEMO     CSECT\n         LA    1,SAVEARX\n/*\n//X EXEC PGM=OTHER\n         END\n"
HEADER = "Volume Unit    Referred Ext Used Recfm Lrecl BlkSz Dsorg Dsname"
UNKNOWN_SETTING = "200-Unrecognized parameter\r\n200 ok"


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


class Zos:
    """One system: its data sets, the jobs its internal reader got, and a fault to play once."""

    def __init__(self, run=assembled, tls=None):
        self.tls = tls
        self.data, self.jobs, self.commands, self.logons = {}, [], [], 0
        self.run, self.volume, self.replies = run, "WORK01", {}
        self.fault = (0, "")  # (number of a command, before | during | after): the connection breaks there
        self.after_submit = lambda: None
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self._listener.close()

    def _accept(self):
        with contextlib.suppress(OSError):
            while True:
                conn, _ = self._listener.accept()
                threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _data(self, passive, conn):
        data, _ = passive.accept()
        return self.tls.wrap_socket(data, server_side=True) if over_tls(conn) else data

    def _reader(self, lines):
        self.jobs.append(lines)
        done = next((line.split()[-1] for line in lines if line.startswith("ROSETTA DONE ")), None)
        if done and lines[-1] == "/*":
            source = next(line for line in lines if line.startswith("//SYSIN") and ".SRC" in line)
            self.run(self, done, re.sub(r".*DSN=(.*)\.J\w+\.SRC$", r"\1", source))

    def _serve(self, conn):
        filetype, passive = "SEQ", None
        with conn, contextlib.suppress(OSError):
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.sendall(b"220 stand-in\r\n")
            stream = conn.makefile("rb")
            while line := stream.readline().decode().rstrip("\r\n"):
                self.commands.append(line)
                number, where = self.fault
                at = where if number == len(self.commands) else ""
                if at == "before":
                    return
                verb, _, rest = line.partition(" ")
                name = rest.strip("'")
                # A reply that starts with + is the final one, after the data arrived.
                reply = self.replies.get(line) or self.replies.get(verb) or ""
                if verb == "PASS":
                    self.logons += 1
                if line == "AUTH TLS":
                    conn.sendall(b"234 go\r\n")
                    conn = self.tls.wrap_socket(conn, server_side=True)
                    stream = conn.makefile("rb")
                    continue
                if verb == "PASV":
                    passive = socket.create_server(("127.0.0.1", 0))
                    port = passive.getsockname()[1]
                    reply = f"227 ok (127,0,0,1,{port >> 8},{port & 255})"
                elif reply and not reply.startswith("+"):
                    pass
                elif verb == "SITE":
                    filetype = rest.removeprefix("FILETYPE=") if rest.startswith("FILETYPE=") else filetype
                    reply = "200 SITE command was accepted"
                elif verb == "DELE":
                    reply = "250 deleted" if self.data.pop(name, None) else "550 not found"
                elif verb == "STOR":
                    conn.sendall(b"125 go\r\n")
                    with self._data(passive, conn) as data:
                        got = data.recv(120) if at == "during" else data.makefile("rb").read()
                        if over_tls(data):
                            data.unwrap()
                    lines = [part.rstrip() for part in got.decode("latin-1").split("\r\n")[:-1]]
                    if filetype == "JES":
                        self._reader(lines)
                        self.after_submit()
                        reply = reply[1:] or "250-It is known to JES as JOB04711\r\n250 Transfer completed successfully."
                    elif reply:
                        reply = reply[1:]
                    else:
                        self.data[name] = (self.volume, lines)
                        reply = "250 Transfer completed successfully."
                elif verb in ("RETR", "LIST"):
                    if verb == "LIST":
                        pattern = re.escape(name).replace(r"\*\*", ".*")
                        found = sorted(key for key in self.data if re.fullmatch(pattern, key))
                        rows = [f"{self.data[key][0]} 3390   2026/12/24  1    5  FB      80 27920  PS  '{key}'"
                                for key in found]
                        out = [HEADER, *rows] if rows else None
                    else:
                        out = self.data[name][1] if name in self.data else None
                        if out is not None and filetype == "JES":
                            self._reader(out)
                    if out is None:
                        reply = "550 nothing found"
                    else:
                        conn.sendall(b"125 go\r\n")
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


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(jobs, "POLL_S", 0.02)
    monkeypatch.setattr(jobs, "_WAIT_RESERVE_S", 0.1)


@pytest.fixture
def user(tmp_path):
    (tmp_path / "password").write_text("s3cret\n")
    held = ServiceUser("DEMOJOB", tmp_path / "password", tmp_path / "logons")
    yield held
    held.close()


@pytest.fixture
def zos():
    system = Zos()
    yield system
    system.close()


def service(zos, user, clock=None, **changes):
    return JobService(JobSystem(**{
        "name": "SYSA", "host": "127.0.0.1", "port": zos.port, "user": user, "prefix": PREFIX, "volume": "WORK01",
        "job_name": "DEMOJOBA", "transport": "plain", "plain_ftp_accepted": True, "timeout_s": 2.0} | changes),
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
    assert max(map(len, jcl)) <= 71 and not any("STEPLIB" in line for line in jcl)
    assert told(report) == "Assembled on SYSA, job JOB04711: return code 8, 1 statement flagged."
    assert told(replace(report, flagged=None)) == "Assembled on SYSA, job JOB04711: return code 8."


def test_over_ftps_the_source_and_the_job_arrive_whole(user, tmp_path):
    certs = _generate_tls_fixtures(tmp_path)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certs["good_crt"], certs["good_key"])
    with contextlib.closing(Zos(tls=tls)) as zos:
        changes = {"transport": "ftps", "plain_ftp_accepted": False, "ca_file": str(certs["ca_crt"])}
        assert service(zos, user, **changes).assemble(SOURCE, within_s=5).state is State.READ
        assert "PROT P" in zos.commands and zos.jobs[0][-1] == "/*"


def test_a_module_of_any_library_is_disassembled_and_read_in_parts(zos, user):
    def run(zos, job_id, work):
        zos.data[f"{work}.{job_id}.DSM"] = ("WORK01", [f"L{n}" for n in range(700)])
        zos.data[f"{work}.{job_id}.DONE"] = ("WORK01", [f"ROSETTA DONE {job_id}"])
    zos.run = run
    system = service(zos, user)
    report = system.disassemble("other.team.load", "payx01", "MAIN", within_s=5)
    assert (report.state, len(report.text), report.more) == (State.READ, 600, True)
    assert "//SYSLIB   DD DISP=SHR,DSN=OTHER.TEAM.LOAD" in zos.jobs[0]
    assert zos.data[f"{PREFIX}.D26357.{report.job_id}.SRC"][1] == ["PAYX01 MAIN"]
    rest = system.part(report.job_id, "DSM", 2, within_s=5)
    assert (rest.lines[0], len(rest.lines), rest.more) == ("L600", 100, False)


CALLS = 54  # the commands of one whole call


def test_a_connection_broken_at_any_point_never_sends_a_job_twice_or_hides_one(zos, tmp_path):
    """Every command of a whole call, broken before it is done, half-way and before its reply. The judge is the
    server's own list of jobs, and the next call works."""
    (tmp_path / "password").write_text("s3cret")
    played = 0

    def play(fault, within_s=0.6):
        nonlocal played
        played += 1
        zos.data, zos.jobs, zos.commands, zos.fault = {}, [], [], fault
        with contextlib.closing(ServiceUser("DEMOJOB", tmp_path / "password", tmp_path / f"logons{played}")) as user:
            report = service(zos, user).assemble(SOURCE, within_s=within_s)
            sent = len(zos.jobs)
            zos.fault = (0, "")
            return report, sent, service(zos, user).assemble(SOURCE, within_s=5).state

    assert play((0, ""), within_s=5)[1:] == (1, State.READ)
    calls = zos.commands.index("QUIT") + 1
    wrong = []
    for number in range(1, calls + 1):
        for where in ("before", "during", "after"):
            report, sent, following = play((number, where))
            told_right = {"no": sent == 0, "yes": sent == 1, "unknown": sent <= 1}[report.submitted]
            if not told_right or following is not State.READ:
                wrong.append((number, where, report, sent, following))
    assert wrong == [], "\n".join(map(str, wrong))
    assert (calls, played) == (CALLS, 1 + 3 * CALLS)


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
    report = service(zos, user).assemble(SOURCE, within_s=5 if ran else 0.6)
    assert len(zos.jobs) == 1
    if ran:
        assert (report.state, report.submitted, report.return_code) == (State.READ, "yes", 8)
    else:
        assert (report.state, report.submitted, report.reason) == (State.LATE, "unknown", reason)
        assert told(report) == (f"{sentence} It is not known whether the job ran. It was not sent again. "
                                f"Ask: result of {report.job_id}.")


STEPS = 98  # the calls of the library's own functions after a job was sent, until the caller has its result


def test_whatever_fails_after_the_submit_the_caller_gets_the_id(zos, user):
    """Every call of a function of the library after the job was sent raises once."""
    system = service(zos, user)
    library = str(Path(jobs.__file__).parent)

    def play(at):
        zos.data, zos.jobs, called = {}, [], []

        def trace(frame, _event, _arg):
            if zos.jobs and frame.f_code.co_filename.startswith(library) and frame.f_code.co_name != "log":
                called.append(frame.f_code.co_name)
                if len(called) == at:
                    raise RuntimeError("planted")
        before = sys.gettrace()
        sys.settrace(trace)
        try:
            return system.assemble(SOURCE, within_s=5), called
        finally:
            sys.settrace(before)

    report, called = play(0)
    assert (report.state, len(called)) == (State.READ, STEPS), called
    assert {"back_to_data_sets", "_wait", "_read", "_outcome", "close"} <= set(called)
    for at in range(1, len(called) + 1):
        report, _ = play(at)
        [source] = [name for name in zos.data if name.endswith(".SRC")]
        assert source.split(".")[-2] == report.job_id, (at, called[at - 1])
        assert (report.submitted, report.job, len(zos.jobs)) == ("yes", "JOB04711", 1), (at, called[at - 1])


def test_a_log_that_cannot_be_written_costs_nothing(zos, user, monkeypatch):
    class Full:
        def write(self, _text):
            raise OSError(28, "No space left on device")
    monkeypatch.setattr(sys, "stderr", Full())
    assert service(zos, user).assemble(SOURCE, within_s=5).state is State.READ


def test_a_job_that_never_ends_is_late_then_lost_also_after_a_restart(zos, user):
    clock = Clock()
    zos.run = never_ends
    report = service(zos, user, clock).assemble(SOURCE, within_s=0.5)
    assert (report.state, report.submitted, report.job) == (State.LATE, "yes", "JOB04711")
    restarted = service(zos, user, clock)
    clock.at += timedelta(minutes=29)
    assert restarted.result(report.job_id, within_s=5).state is State.LATE
    clock.at += timedelta(minutes=4)
    assert restarted.result(report.job_id, within_s=5).state is State.LOST
    assembled(zos, report.job_id, f"{PREFIX}.D26357")
    assert restarted.result(report.job_id.lower(), within_s=5).return_code == 8
    assert restarted.result("J7KZZZZZ", within_s=5).reason is Reason.UNKNOWN_ID
    assert len(zos.jobs) == 1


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


@pytest.mark.parametrize("reply", [UNKNOWN_SETTING, "200 r" + chr(0xDCE9)], ids=["not set", "a reply that is not text"])
def test_a_session_left_in_jes_mode_reads_nothing(zos, user, reply):
    """There a RETR of a data set submits it, so the result is read on a new session."""
    def jes_stays():
        zos.replies["SITE FILETYPE=SEQ"] = reply
    zos.after_submit = jes_stays
    report = service(zos, user).assemble(SOURCE, within_s=0.5)
    assert (report.state, report.submitted, len(zos.jobs), zos.logons) == (State.ACCEPTED, "yes", 1, 2)
    assert told(report) == ("The job was sent to SYSA, job JOB04711. This request could not see whether it ended. "
                            f"Ask: result of {report.job_id}.")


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
     "but its listing stops before the assembler's return code and its messages are missing, so what was flagged is not known."),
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
    del zos.data[f"{PREFIX}.D26357.{report.job_id}.DSM"]  # as in a list made before the job ran: its kind is not known
    unknown = system.result(report.job_id, within_s=5)
    assert (unknown.state, unknown.reason) == (State.FINISHED, Reason.NOT_READ)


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
            patched.setattr(jobs, "RESULT_MAX_BYTES", 30)
        report = begin(*(("A.LOAD", "M") if kind == "DSM" else (SOURCE,)), within_s=0.4)
        part = system.part(report.job_id, "LIST" if kind == "DONE" else kind, 1, within_s=2)
    assert (report.state, report.reason, report.submitted) == (state, reason, "yes")
    assert (report.return_code, report.messages, report.text) == (None, (), ())
    if reason:
        assert (part.lines, part.reason) == ((), reason)
    zos.replies = {}
    whole = system.result(report.job_id, within_s=5)
    assert (whole.state, whole.reason, whole.return_code) == (State.READ, None, None if kind == "DSM" else 8)


def test_of_two_callers_one_sends_and_the_other_is_told_to_try_again(zos, user, monkeypatch):
    monkeypatch.setattr(jobs, "BUSY_WAIT_S", 0.1)
    zos.run = never_ends
    system = service(zos, user)
    reports = []
    callers = [threading.Thread(target=lambda: reports.append(system.assemble(SOURCE, within_s=1))) for _ in range(2)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join()
    assert sorted(report.state for report in reports) == [State.LATE, State.REFUSED]
    assert len(zos.jobs) == 1


def test_a_refused_logon_stops_every_system_of_the_user_and_outlives_the_process(zos, user, tmp_path):
    zos.replies["PASS"] = "530 not accepted"
    with contextlib.closing(Zos()) as other:
        assert service(zos, user).assemble(SOURCE, within_s=2).reason is Reason.LOGON_REFUSED
        stopped = service(other, user, name="SYSB").assemble(SOURCE, within_s=2)
        assert told(stopped) == ("This service sends no logon to SYSB until an operator acts. Its log says why. "
                                 "This request sent no job.")
        with pytest.raises(UserHeld):
            ServiceUser("DEMOJOB", tmp_path / "password", tmp_path / "logons")
        user.close()
        with contextlib.closing(ServiceUser("DEMOJOB", tmp_path / "password", tmp_path / "logons")) as again:
            system = service(other, again, name="SYSB")
            assert system.assemble(SOURCE, within_s=2).reason is Reason.LOGON_STOPPED
            assert (zos.logons, other.logons) == (1, 0)
            assert again.logons.reset()
            assert system.assemble(SOURCE, within_s=5).state is State.READ


def test_own_data_sets_older_than_a_day_go_and_nothing_else(zos, user):
    # The clock says 09:04. An id holds its two minutes: 7J ends at 09:04, 7L at 09:08.
    kept = ["D26356.J7LAAAAA.SRC", "D26356.OTHER.SRC", "NOTES.TEXT"]
    for name in ("D26356.J7IAAAAA.SRC", "D26356.J7IAAAAA.LIST", *kept):
        zos.data[f"{PREFIX}.{name}"] = ("WORK01", ["x"])
    system = service(zos, user, max_kept=2)
    assert system.clean(within_s=5) == 2
    assert sorted(zos.data) == [f"{PREFIX}.{name}" for name in kept]
    assert system.assemble(SOURCE, within_s=5).state is State.READ
    assert system.assemble(SOURCE, within_s=5).reason is Reason.TOO_MANY_KEPT
    assert len(zos.jobs) == 1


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
    ("", ""),
], ids=["copyright option", "unknown name", "no finished record", "past column 71 with a long name", "a value not in its form"])
def test_a_template_or_a_value_that_breaks_a_promise_fails_at_the_start(zos, user, tmp_path, monkeypatch, old, new):
    for name in ("assemble.jcl", "disassemble.jcl"):
        (tmp_path / name).write_text((TEMPLATE_DIR / name).read_text().replace(old, new))
    monkeypatch.setattr(jobs, "TEMPLATE_DIR", tmp_path)
    if old:
        with pytest.raises(TemplateError):
            service(zos, user)
    else:
        service(zos, user, account="A-1")
        with pytest.raises(TemplateError):
            service(zos, user, account="A B")


def test_a_record_of_another_data_set_is_never_given_as_the_users_line():
    found = scan([" ** ASMA029E Incorrect register - 25",
                  " ** ASMA435I Record 10 in DEMO.MACLIB(LOADREG) on volume: LIB001",
                  " ** ASMA254I *** MNOTE ***",
                  "                  131+  12,*** OPERAND MISSING            02-CHECKIT",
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
