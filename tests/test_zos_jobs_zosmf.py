"""The job library over z/OSMF (rosetta.zos_jobs.zosmf_session): the same service as over FTP, against the stand-in of
tests/fake_zosmf.py. That was written from IBM's books; no real z/OSMF ever ran a job of ours."""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from rosetta.mcp import __main__ as mcp_main
from rosetta.mcp.bridge import LogonBreaker, _LogonBreakerOpen, session_cap
from rosetta.mcp.zosmf_backend import Refusal, ZosmfService
from rosetta.zos_jobs import service as jobs
from rosetta.zos_jobs.connection import Said
from rosetta.zos_jobs.jobstatement import JobStatement
from rosetta.zos_jobs.reports import Reason, State
from rosetta.zos_jobs.service import JobService
from rosetta.zos_jobs.system import JobSystem, ServiceUser
from rosetta.zos_jobs.texts import told, told_delete, told_jobs
from rosetta.zos_jobs.zosmf_session import ZosmfJobSession, _ListedJob
from tests.fake_zosmf import (
    LOGON,
    NEVER,
    PASSWORD,
    USER,
    DataSet,
    Job,
    SpoolFile,
    Zosmf,
    fixed,
    from_ebcdic,
    variable,
)
from tests.helpers_job_cleaning import no_cleaning_of_jobs  # noqa: F401  (fixture)
from tests.test_mcp_ftp_bridge import certs  # noqa: F401  (fixture)
from tests.test_mcp_zosmf import _config, _server_side
from tests.test_zos_jobs import (
    BLOCK,
    LISTED,
    PREFIX,
    SOURCE,
    SOURCE_BACK,
    STATEMENT,
    Clock,
    Machine,
    spooled,
)


@pytest.fixture
def start(certs, monkeypatch) -> Iterator[Callable[..., tuple[Zosmf, ZosmfService]]]:  # noqa: F811
    """Start a stand-in and what the process keeps for its one user there."""
    monkeypatch.setattr(jobs, "POLL_S", 0.02)
    monkeypatch.setattr(jobs, "_WAIT_RESERVE_S", 0.1)
    started = []

    def begin(style: str = "book", **config: Any) -> tuple[Zosmf, ZosmfService]:
        z = Zosmf(style)
        port = z.start(_server_side(certs))
        started.append(z)
        return z, ZosmfService(_config(backend="zosmf", port=port, ca_file=str(certs["ca_crt"]), **config), LogonBreaker(backend="zosmf"))

    yield begin
    for z in started:
        z.stop()


def service(zosmf: ZosmfService, clock: Clock | None = None, **changes: Any) -> JobService:
    system = JobSystem(**{
        "name": "SYSA", "host": zosmf.config.host, "user": ServiceUser(USER, "", LogonBreaker()), "prefix": PREFIX, "volume": "WORK01",
        "job_prefix": "DEMO", "job_statement": JobStatement.parse(STATEMENT), "results": "spool"} | changes)
    return JobService(system, partial(ZosmfJobSession, service=zosmf), now=clock or Clock())


def leaves(run: Callable[[Any, str, str], None], **ends: Any) -> Callable[[Zosmf, Job], None]:
    """What a job of the FTP tests leaves in their dictionaries, as data sets and output files of this system; `ends`: how z/OSMF lists it."""
    def does(z: Zosmf, job: Job) -> None:
        job_id = next(line.split()[-1] for line in job.jcl if line.startswith("ROSETTA DONE "))
        work = next(found[1] for line in job.jcl if (found := re.search(r"DSN=(.*)\.J\w+\.DONE,", line)))
        there = SimpleNamespace(data={}, jobs=[job.jcl], spool={}, number=lambda: job.number)
        run(there, job_id, work)
        z.sets |= {name: DataSet(name, volume=volume, records=fixed(lines)) for name, (volume, lines) in there.data.items()}
        for shown in there.spool.values():
            job.status, job.ended = shown.status, "CC 0008"
            job.files = [SpoolFile(n, ddname, variable(lines)) for n, (ddname, lines) in enumerate(shown.files, 1)]
        for name, value in ends.items():
            setattr(job, name, value)
    return does


def machine(there: Any, job_id: str, work: str) -> None:
    """The job as MVS runs it, from the JCL that arrived."""
    runs = Machine(there, work, job_id)
    runs.run(there.jobs[-1])
    spooled(runs.files, log=runs.log, done=False)(there, job_id, work)


# Where a request breaks. A read that got no answer at all is asked once more by the reading client, whose tests hold that.
WHERE = {False: ("half",), True: ("before", "half", "after")}


def asked(z: Zosmf, method: str, service: str) -> int:
    return sum(one == method and path.startswith(f"/zosmf/{service}/") for one, path, _ in z.requests)


@pytest.mark.parametrize("route, style", [("data_sets", "seen"), ("spool", "book")])
def test_a_job_lives_over_zosmf_and_is_told_as_over_ftp(start, route, style):
    z, zosmf = start(style)
    sets, others = dict(z.sets), list(z.jobs)
    z.run = leaves(machine)
    system = service(zosmf, results=route)
    source = SOURCE + ("é" * 80 + "\n") * 40  # each é is two bytes on the way and one there
    report = system.assemble(source, within_s=5, macro_libraries=["DEMO.MACLIB"])
    assert told(report) == "Assembled on SYSA, job JOB04711: return code 8, 1 statement flagged."
    assert [(m.code, m.line) for m in report.messages] == [("ASMA044E", 2)]
    stored = z.sets[f"{PREFIX}.D26357.{report.job_id}.SRC"]
    assert [from_ebcdic(record).rstrip() for record in stored.records] == source.splitlines()
    # What the internal reader got is the filled template, to the letter, with no header that a JES could refuse.
    [sent] = z.submitted
    assert [line.replace(report.job_id, "J00A0000").replace(f"DEMO{report.job_id[-4:]}", "DEMO0000") for line in sent] == (
        system.jcl("assemble", macro_libraries=["DEMO.MACLIB"]))
    [headers] = [headers for method, path, headers in z.requests if (method, path) == ("PUT", "/zosmf/restjobs/jobs")]
    assert {name: value for name, value in headers.items() if name.startswith("X-IBM")} == {
        "X-IBM-Intrdr-Mode": "TEXT", "X-IBM-Intrdr-Recfm": "F", "X-IBM-Intrdr-Lrecl": "80", "X-IBM-Intrdr-File-Encoding": "IBM-1047"}
    # Another process knows the id only, and the number where a data set keeps it.
    later = service(zosmf, results=route)
    assert told(later.result(report.job_id, within_s=5)) == told(report).replace(", job JOB04711" if route == "data_sets" else "", "")
    assert later.part(report.job_id, "LIST", 1, within_s=5).lines[-1] == " Return Code 008"
    assert told_jobs(later.jobs(within_s=5))[1].startswith(f"{report.job_id}: assembly, sent 2026-12-23 09:04 UTC, ended")
    assert told_delete(later.delete(report.job_id, within_s=5)) == f"What the job {report.job_id} left on SYSA was deleted."
    assert z.sets == sets and [job.name for job in z.jobs[len(others):]] == ([] if route == "spool" else [f"DEMO{report.job_id[-4:]}"])
    # Everything that changes the system lies under the prefix or is the one job, and one logon served all calls.
    changes = {(method, re.sub(rf"/{re.escape(PREFIX)}\.D26357\.{report.job_id}\.\w+$", "/OURS", path)) for method, path, _ in z.requests if method != "GET"}
    assert changes == {("POST", LOGON), ("PUT", "/zosmf/restjobs/jobs")} | {(method, "/zosmf/restfiles/ds/OURS") for method in ("POST", "PUT", "DELETE")} | (
        {("DELETE", f"/zosmf/restjobs/jobs/DEMO{report.job_id[-4:]}/JOB04711")} if route == "spool" else set())
    assert z.logons == 1


def test_a_request_broken_anywhere_never_sends_a_job_twice_or_hides_one(start):
    """Every request of a whole call, broken before it is done, half-way in its answer and before its answer. The judge is what the
    server holds: a job that is there is told with its result, and the next calls find all of it and take all of it away."""
    z, zosmf = start()
    sets, others = dict(z.sets), list(z.jobs)
    z.run = leaves(spooled(LISTED))

    def play(number, where, within_s=5.0):
        z.sets, z.jobs, z.submitted, z.requests, z.breaks = dict(sets), list(others), [], [], (number, where)
        fresh = ZosmfService(zosmf.config, LogonBreaker(backend="zosmf"))
        return service(fresh).assemble(SOURCE, within_s=within_s)

    play(0, "")
    calls = [(method, path) for method, path, _ in z.requests]
    wrong = []
    for number, call in enumerate(calls, 1):
        for where in WHERE[call[0] != "GET"]:
            unsent = call == ("PUT", "/zosmf/restjobs/jobs") and where == "before"
            report = play(number, where, 0.6 if unsent else 5.0)
            z.breaks, sent = (0, ""), len(z.submitted)
            right = (report.state, report.return_code) == (State.READ, 8) if sent else report.submitted == ("unknown" if unsent else "no")
            right = right and "in this request only" not in told(report)  # a later one finds the job by its name
            if report.state is State.REFUSED and call[0] != "GET":
                right = right and z.sets == sets
            if sent and number >= calls.index(("PUT", "/zosmf/restjobs/jobs")) + 1:  # before it nothing was left that a later call meets
                found = service(zosmf).result(report.job_id, within_s=5)
                service(zosmf).delete(report.job_id, within_s=5)
                right = right and (found.return_code, z.sets, z.jobs) == (8, sets, others)
            right = right and sent <= 1
            if not right:
                wrong.append((number, call, where, sent, report))
    assert wrong == [], "\n".join(map(str, wrong))
    assert {method for method, _ in calls} == {"POST", "PUT", "GET"} and len(calls) > 12


_FAILED_LOOK = {"category": 6, "rc": 8, "reason": 1, "message": "Failed to obtain the status of the submitted job"}
_UNKNOWN = ("The job was sent to SYSA, and the answer was no confirmation. It is not known whether the job ran. It was not sent again. "
            "Ask: result of {}.")
_NOT_TAKEN = "SYSA did not take the job. The source was stored, and nothing ran."
_DONE = "Assembled on SYSA, job JOB04711: return code 8, 1 statement flagged."


@pytest.mark.parametrize("answer, run, sentence", [
    ((True, 500, _FAILED_LOOK), leaves(spooled(LISTED)), _DONE),
    ((True, 201, {"jobname": "DEMO"}), leaves(spooled(LISTED)), _DONE),
    ((False, 500, "<html>Internal error</html>"), None, _UNKNOWN),
    ((True, 500, _FAILED_LOOK), lambda _z, job: job.jcl.__setitem__(slice(None), ["//DEMO JOB (1),'ANOTHER ONE'"]), _UNKNOWN),
    ((False, 400, {"category": 6, "rc": 4, "reason": 13}), None, _NOT_TAKEN),
    ((False, 500, {"category": 6, "rc": 12, "reason": 2}), None, _NOT_TAKEN),
    ((False, 401, None), None, _NOT_TAKEN),
], ids=["error, and the job is there", "no number", "error, and no job is seen", "a job of the same name", "no job card", "the user may not submit",
        "token is spent"])
def test_an_answer_that_confirms_no_job_is_settled_by_looking_and_never_by_sending_again(start, answer, run, sentence):
    z, zosmf = start()
    z.instead["PUT restjobs"], z.run, z.unseen = answer, run or z.run, 2
    report = service(zosmf).assemble(SOURCE, within_s=5 if sentence is _DONE else 0.6)
    assert told(report) == sentence.format(report.job_id)
    assert asked(z, "PUT", "restjobs") == 1


def test_a_job_of_another_owner_is_none_of_ours_whatever_its_number_and_name(start):
    z, zosmf = start()
    ran = leaves(spooled(LISTED))
    z.run = lambda _z, job: (ran(_z, job), setattr(job, "owner", "ANOTHER"))
    report = service(zosmf).assemble(SOURCE, within_s=2)
    assert told(report) == f"What stands on the spool of SYSA under the job's number does not name {report.job_id}, so it is not shown."


@pytest.mark.parametrize("sent", [False, True], ids=["before a job", "after the submit"])
def test_one_refused_logon_stops_the_jobs_and_the_reads(start, sent):
    z, zosmf = start()
    system = service(zosmf)
    assert told_jobs(system.jobs(within_s=5)) == ["This service keeps no job on SYSA."]

    def refuse(*_: object) -> None:
        z.password = "another"
        z.tokens.clear()
    if sent:
        z.run = refuse
        assert told(system.assemble(SOURCE, within_s=0.6)).startswith("The job was sent to SYSA, job JOB04711. This request could not see whether")
    else:
        refuse()
        assert told(system.assemble(SOURCE, within_s=5)).startswith("SYSA refused the logon of this service. No other logon is sent")
    assert told(system.assemble(SOURCE, within_s=5)).startswith("This service sends no logon to SYSA until an operator acts.")
    with pytest.raises(_LogonBreakerOpen):
        zosmf.open()
    assert (z.logons, len(z.submitted)) == (2, int(sent))


@pytest.mark.parametrize("looks, answer, sentence, line", [
    (2, None, "What the job {} left on SYSA was deleted.", ""),
    (0, (True, 200, {"status": "0"}), "What the job {} left on SYSA was deleted.", ""),
    (NEVER, None, "The deletion of {0} on SYSA was asked for, and its output was still there when this request ended. Ask again: delete {0}.", ""),
    (0, (False, 500, {"category": 6, "rc": 12, "reason": 3}), "SYSA refused to delete what the job {} left. Nothing was deleted.",
     "z/OSMF did not confirm: the deletion of a job's output status=500 category=6 rc=12 reason=3"),
    (0, (False, 200, {"status": "156"}), "SYSA refused to delete what the job {} left. Nothing was deleted.", "a job's output status=200"),
], ids=["done later", "done at once", "not done in time", "no permission for CIM", "the document says no"])
def test_a_deletion_is_told_as_done_only_when_the_job_is_gone(start, capsys, looks, answer, sentence, line):
    z, zosmf = start()
    before = dict(z.sets), list(z.jobs)
    z.run, z.purge_looks = leaves(spooled(LISTED)), looks
    system = service(zosmf)
    job_id = system.assemble(SOURCE, within_s=5).job_id
    if answer:
        z.instead["DELETE restjobs"] = answer
    assert told_delete(system.delete(job_id, within_s=0.6 if looks is NEVER else 5)) == sentence.format(job_id)
    assert line in capsys.readouterr().err
    if not sentence.startswith("What the job"):  # then all of it is still there, and to ask again ends it
        assert looks is NEVER or told(system.result(job_id, within_s=5)) == _DONE
        z.instead.clear()
        z.purge_looks = 0
        for job in z.jobs:
            job.looks = None
        assert told_delete(system.delete(job_id, within_s=5)) == f"What the job {job_id} left on SYSA was deleted."
    assert (z.sets, z.jobs) == before


def test_a_deletion_broken_anywhere_is_finished_by_asking_again(start):
    z, zosmf = start()
    before = dict(z.sets), list(z.jobs)
    z.run = leaves(spooled(LISTED))
    system = service(zosmf)
    job_id = system.assemble(SOURCE, within_s=5).job_id
    there = dict(z.sets), list(z.jobs)

    def play(number, where):
        z.sets, z.jobs, z.requests, z.breaks = dict(there[0]), list(there[1]), [], (number, where)
        z.jobs[-1].looks = None
        report = system.delete(job_id, within_s=5)
        z.breaks = (0, "")
        return report

    assert play(0, "").reason is None
    calls = [(method, path) for method, path, _ in z.requests]
    ordered = next(number for number, (method, path) in enumerate(calls, 1) if method == "DELETE" and "/restjobs/" in path)
    wrong = []
    for number, (method, path) in enumerate(calls, 1):
        for where in WHERE[method != "GET"]:
            first = play(number, where)
            last = system.delete(job_id, within_s=5) if first.reason else first
            looks_on = first.reason is None or method == "DELETE" or number < ordered
            if not looks_on or last.left or last.reason not in (None, Reason.UNKNOWN_ID) or (z.sets, z.jobs) != before:
                wrong.append((number, method, path, where, first, last))
    assert wrong == [], "\n".join(map(str, wrong))


def test_cleaning_by_age_asks_once_and_does_not_wait_for_the_end(start):
    z, zosmf = start()
    clock = Clock()
    z.run, z.purge_looks = leaves(spooled(LISTED)), NEVER
    system = service(zosmf, clock)
    assert system.assemble(SOURCE, within_s=5).state is State.READ
    clock.at += timedelta(days=1, minutes=5)
    assert system.clean(within_s=5) == 3
    assert asked(z, "DELETE", "restjobs") == 1 and z.requests[-1][0] == "DELETE"


@pytest.mark.parametrize("ends, sentence", [
    ({"steps": [("DASM", "CC 0000")]}, "Disassembled on SYSA, job JOB04711."),
    ({"steps": [("DASM", "CC 0008")]}, "Step DASM ended with return code 8. Ask: listing of {}."),
    ({"steps": [("DASM", "ABEND S0C4")]}, "Step DASM ended abnormally, code S0C4. Ask: listing of {}."),
    ({"steps": [("DASM", "ABENDU0016")]}, "Step DASM ended abnormally, code U0016. Ask: listing of {}."),
    ({"ended": "ABEND S806"}, "The job ended abnormally, code S806. The job's log does not show how step DASM ended. Ask: listing of {}."),
    ({"steps": [("DASM", "ABEND S0C4")], "ended": "ABEND S0C4"}, "return code 0, so the source may be incomplete. Step DASM ended abnormally, code S0C4. Ask: listing of {}."),
    ({"steps": [("DASM", "FLUSHED")]}, "Step DASM was not run. Ask: listing of {}."),
    ({"steps": [("DASM", "CC 0000"), ("DASM", "CC 0000")]}, "The job's log does not show how step DASM ended. Ask: listing of {}."),
    ({"steps": [("DASM", "ENDED WELL")], "ended": "CC 0000"}, "The job's log does not show how step DASM ended. Ask: listing of {}."),
    ({"ended": "CANCELED"}, "The job {} was cancelled on SYSA, job JOB04711."),
    ({"ended": "JCL ERROR"}, "the system reports a JCL error. It uses the same words for a job that was cancelled while it waited. Ask: log of {}."),
], ids=["0", "8", "system abend", "user abend", "abend of the job", "abend of both", "not run", "listed twice", "an unknown word", "cancelled", "JCL error"])
def test_the_list_of_jobs_says_how_a_step_ended_where_the_log_is_silent(start, ends, sentence):
    z, zosmf = start()
    z.run = leaves(spooled(SOURCE_BACK, log=()), **ends)
    report = service(zosmf).disassemble("PROD.LOAD", "PGM1", None, within_s=5)
    assert told(report).endswith(sentence.format(report.job_id))


@pytest.mark.parametrize("faults, state", [({"no_end"}, State.READ), ({"no_end", "cut"}, State.FINISHED)], ids=["whole", "cut"])
def test_an_output_without_a_proven_end_is_whole_only_with_every_record_that_is_listed(start, faults, state):
    z, zosmf = start()
    z.run = leaves(spooled(LISTED))
    job_id = service(zosmf).assemble(SOURCE, within_s=5).job_id
    z.faults |= faults
    report = service(zosmf).result(job_id, within_s=5)
    assert report.state is state and (report.return_code, bool(report.messages)) == ((8, True) if state is State.READ else (None, False))


def test_a_status_that_z_osmf_cannot_tell_is_no_job_that_still_runs(start):
    z, zosmf = start()
    z.run = leaves(spooled(LISTED), status=None)
    system = service(zosmf)
    report = system.assemble(SOURCE, within_s=0.6)
    assert told(report) == f"The job was sent to SYSA, job JOB04711. This request could not see whether it ended. Ask: result of {report.job_id}."
    assert told_delete(system.delete(report.job_id, within_s=5)) == "SYSA did not do a step that is needed. This request sent no job."
    assert asked(z, "DELETE", "restjobs") == asked(z, "DELETE", "restfiles") == 0
    assert not ZosmfJobSession.delete_output(None, _ListedJob("JOB04711", "ACTIVE", None, {}))  # the request would cancel it


def test_a_job_that_is_waited_for_leaves_the_places_to_others(start):
    z, zosmf = start(max_sessions=1, timeout_s=0.5)
    places = session_cap(zosmf.config)
    system = service(zosmf, sessions=places)
    waits = threading.Thread(target=system.assemble, args=(SOURCE,), kwargs={"within_s": 20})
    waits.start()
    while waits.is_alive() and asked(z, "GET", "restjobs") < 2:
        time.sleep(0.01)
    read = places.arrive()
    read.take()  # the one place there is, while the job is waited for
    assert told_jobs(system.jobs(within_s=2)) == [
        "All sessions that this service may have with SYSA are in use, so nothing was sent. Try again in a moment."]
    read.give_back()
    assert len(told_jobs(system.jobs(within_s=2))) == 2 and waits.is_alive()
    leaves(spooled(LISTED))(z, z.jobs[-1])  # it ends
    waits.join()


def test_a_data_set_that_is_not_given_yet_is_asked_for_again(start):
    """As while the job holds it. How z/OSMF words that is not known, so every answer without a text is taken so."""
    z, zosmf = start()

    def run(z, job):
        leaves(machine)(z, job)
        z.instead["GET restfiles"] = (False, 500, {"category": 4, "rc": 8, "reason": 0})
        threading.Timer(0.3, z.instead.clear).start()
    z.run = run
    assert told(service(zosmf, results="data_sets").assemble(SOURCE, within_s=5)) == _DONE


@pytest.mark.parametrize("answer", [
    (False, 500, {"category": 4, "rc": 8, "reason": 0, "details": ["Authorization failed"]}),
    (False, 200, {"items": [{"dsname": f"{PREFIX}.NOTES"}], "returnedRows": 1, "totalRows": 2}),
], ids=["refused", "cut"])
def test_a_list_that_is_refused_or_cut_is_not_told_as_no_jobs(start, answer):
    z, zosmf = start()
    z.instead["GET restfiles"] = answer
    system = service(zosmf)
    assert told_jobs(system.jobs(within_s=5)) == ["SYSA did not do a step that is needed. This request sent no job."]
    assert system.assemble(SOURCE, within_s=5).state is State.REFUSED and z.submitted == []


@pytest.mark.parametrize("status, numbers, details, said", [
    (500, (6, 12, 2), "", Said.NOT_AUTHORIZED), (500, (6, 12, 3), "", Said.NOT_AUTHORIZED), (403, (3, 12, 1), "", Said.NOT_AUTHORIZED),
    (500, (4, 8, 0), "LMINIT ERROR\nNOT AUTHORIZED TO USE X", Said.NOT_AUTHORIZED), (400, (6, 4, 10), "", Said.NOTHING), (404, (6, 8, 7), "", Said.NOTHING),
    (500, (4, 8, 0), "DATA SET X ALREADY IN USE, TRY LATER", Said.IN_USE), (500, (6, 8, 1), "", Said.REFUSED), (404, (None, None, None), "", Said.REFUSED),
    (500, (2, 4, 1), "", None), (503, (None, None, None), "", None)])
def test_the_numbers_of_an_answer_say_why_a_request_was_not_done(status, numbers, details, said):
    """As the Programming Guide has them. What is not known is a refusal, and only a server that has no time is none."""
    session = ZosmfJobSession.__new__(ZosmfJobSession)
    session.refusal = Refusal(status, numbers, details)
    assert session.said() is said


def test_the_jobs_of_a_name_are_all_of_them_only_when_every_row_could_be_read(start):
    z, zosmf = start()
    z.jobs = [Job("DEMO9A1B", "JOB00007", USER, "OUTPUT", "CC 0000"), Job("DEMO9A1B", "JOB00008", "OTHER", "OUTPUT", "CC 0000"),
              Job("DEMO9A1B", "JOB00009", USER, "INPUT", None), Job("DEMO9A1C", "JOB00010", USER, "ACTIVE", None)]
    session = ZosmfJobSession(service(zosmf)._system, zosmf)
    assert (session.named("DEMO9A1B"), session.named("DEMO9A1D")) == ((["JOB00007", "JOB00009"], True), ([], True))
    z.jobs[0].number = "?"
    assert session.named("DEMO9A1B") == (["JOB00009"], False)


@pytest.mark.parametrize("request_, left, line", [
    ("POST restfiles", 0, "a new data set status=500 category=8 rc=900 reason=7"),
    ("PUT restfiles", 1, "the lines of a data set status=500 category=8 rc=900 reason=7")], ids=["not created", "not filled"])
def test_a_source_that_is_not_stored_is_told_and_leaves_nothing(start, capsys, request_, left, line):
    z, zosmf = start()
    sets = dict(z.sets)
    z.instead[request_] = (False, 500, {"category": 8, "rc": 900, "reason": 7, "message": "Dynamic allocation Error"})
    assert told(service(zosmf).assemble(SOURCE, within_s=5)) == "SYSA did not store the source. This request sent no job."
    assert line in capsys.readouterr().err
    assert z.sets == sets and asked(z, "DELETE", "restfiles") == left and z.submitted == []


def test_the_bridge_starts_with_both_and_they_share_one_logon(start, monkeypatch):
    z, zosmf = start()
    z.run = leaves(machine)
    for name, value in {"MCP_ZOS_BACKEND": "zosmf", "MCP_ZOSMF_HOST": "localhost", "MCP_ZOSMF_PORT": str(zosmf.config.port),
                        "MCP_ZOSMF_CA_FILE": str(zosmf.config.ca_file), "MCP_FTP_USER": USER, "MCP_FTP_PASSWORD": PASSWORD,
                        "MCP_BRIDGE_AUTH_TOKEN": "tok", "MCP_DATASET_ALLOWLIST": "PROD.NEXT", "MCP_JOBS": json.dumps(BLOCK | {"results": "spool"})}.items():
        monkeypatch.setenv(name, value)
    apps: list[Any] = []
    monkeypatch.setattr(mcp_main, "serve_http", lambda app, *_: apps.append(app))
    assert mcp_main.main(["--transport", "http"]) == 0
    client = TestClient(apps[0], headers={"Authorization": "Bearer tok"})
    read = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "dataset_read", "arguments": {"dataset": "PROD.NEXT"}}}
    assert "NEXT" in client.post("/mcp", json=read).json()["result"]["content"][0]["text"]
    first, *stages = client.post("/jobs", json={"system": "SYSA", "action": "self-test", "within_s": 20}).json()["text"].splitlines()
    assert first.startswith("Self-test on SYSA, id ") and first.endswith(", job JOB04711:")
    assert [stage.rpartition(": ")[2] for stage in stages] == ["ok"] * 9
    assert z.logons == 1
