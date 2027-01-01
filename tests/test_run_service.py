"""`/runs` of a connector: runs that a worker elsewhere orders (ADR-0028).

Three ways lead to the system: FTP with the results in data sets, FTP with the results on the spool, and z/OSMF. The connections are the real ones, and
the system is the stand-in of test_coding_loop.py. The worker is played here: it asks again for each answer that it did not get."""

from __future__ import annotations

import collections
import dataclasses
import re
import socket
import threading
import time

import pytest

from rosetta.coding_loop import run_service, service
from rosetta.coding_loop.languages import KNOWN, language
from rosetta.coding_loop.run_ids import new_run
from rosetta.coding_loop.run_service import RunService, _Answer
from rosetta.coding_loop.runs import RunSession
from rosetta.goals.texts import WHY_NOT
from rosetta.mcp.backend import UpstreamError
from rosetta.mcp.ftp_backend import FTPSession
from rosetta.zos_jobs.form import LANGUAGES
from rosetta.zos_jobs.session import JobSession
from tests.helpers_job_cleaning import no_cleaning_of_jobs  # noqa: F401  (fixture)
from tests.test_coding_loop import (  # noqa: F401  (fixtures)
    OTHERS,
    PREFIX,
    STOR_JOB,
    WRITTEN,
    Mainframe,
    SpooledJob,
    World,
    behind_zosmf,
    certs,
    made,
    start_zosmf,
    zos,
)
from tests.test_coding_loop_chat import block
from tests.test_zos_jobs import connector

ADDS = (("ADD", "hlasm", "SUM"), ("REPORT", "rexx", "STARTS ADD"))


def order(*files, input=("1", "2", "3"), **more):
    """What a worker sends for one run. The last file is started."""
    run = new_run()
    files = [{"name": name, "language": spoken, "text": "\n".join(WRITTEN[spoken](what) if isinstance(what, str) else what)} for name, spoken, what in files]
    return {"system": "SYSA", "id": run.id, "mark": run.mark, "files": files, "start": files[-1]["name"], "argument": "", "input": list(input)} | more


class Clock:
    """The time of the service, in which a pause passes at once."""

    def __init__(self):
        self.passed = 0.0

    def monotonic(self):
        return time.monotonic() + self.passed

    def sleep(self, seconds):
        self.passed += seconds


class Site:
    """A test system behind its connector, on one of three ways. `broken` breaks the connection at a request, by its number."""

    def __init__(self, tmp_path, zos, way, start_zosmf):  # noqa: F811
        self.zos, self.way, self.z, service = zos, way, None, None
        if way == "zosmf":
            self.z, service = behind_zosmf(zos, start_zosmf)
        self.world = World(tmp_path / "w", zos, "data_sets" if way == "data_sets" else "spool", zosmf=service)

    def service(self):
        """The part of a new process: it remembers nothing."""
        runs = self.world.runs()
        runs.languages = {name: language(name) for name, routes in LANGUAGES.items() if self.world.route in routes}
        return RunService(runs, lambda name: True)

    def reset(self):
        self.zos.reset()
        if self.z:
            self.z.sets, self.z.jobs, self.z.requests = {OTHERS: self.z.sets[OTHERS]}, [], []

    @staticmethod
    def path(asked):
        return f"{PREFIX}.{asked['id']}"

    @property
    def requests(self):
        return self.z.requests if self.z else self.zos.commands

    def breaks(self, number=0, where=""):
        """The connection breaks at the request with this number: before it is done, during it, or before its answer comes."""
        if self.z:
            self.z.breaks = number, {"during": "half"}.get(where, where)
        else:
            self.zos.fault = number, where

    @property
    def names(self):
        """What stands there now besides the data set of another service."""
        return (set(self.z.sets if self.z else self.zos.data) - {OTHERS}) | (set() if self.way == "data_sets" else {
            job.name for job in (self.z.jobs if self.z else self.zos.spool.values())})


@pytest.fixture(params=["data_sets", "spool", "zosmf"])
def site(request, tmp_path, zos, made, start_zosmf, monkeypatch):  # noqa: F811
    monkeypatch.setattr(run_service, "time", Clock())
    return Site(tmp_path, zos, request.param, start_zosmf)


def now():
    return run_service.time.monotonic()


class Killed(BaseException):
    """The connector's process is over."""


class Worker:
    """What a worker does for one run. It gets no answer when the connector is `killed` at a request to the system: then it sends the same again,
    to a new process that remembers nothing."""

    def __init__(self, site, asked, killed=0):
        self.site, self.asked, self.killed, self.service, self.answers = site, asked, killed, site.service(), []

    def ask(self, call, *args):
        """The answer, or None."""
        for _ in range(3):
            code = None
            try:
                answer = getattr(self.service, call)(*args, now())
            except _Answer as exc:
                code, answer = exc.body["code"], exc.body
            except Killed:
                pass
            if self.killed and len(self.site.requests) >= self.killed:
                self.killed, self.service = 0, self.site.service()
                self.site.breaks()
                if call == "look":  # a worker that does not know where it stood begins with the order
                    self.service.start(self.asked, now())
                continue
            assert code in (None, "not_ready", "not_read") and not answer.get("final") and (code is None or answer["why"] == "no_connection"), answer
            self.answers.append(answer)
            if code is None:
                return answer
        raise AssertionError(self.answers)

    def works(self):
        """The evidence of the run, after which it is deleted."""
        for _ in range(20):
            job = self.ask("start", self.asked)["job"]
            seen = self.ask("look", self.asked)
            while seen["state"] in ("waiting", "running") and seen["job"]["number"]:
                seen = self.ask("look", self.asked)
            if seen["evidence"]:
                assert (seen["state"] == "not_known") is (seen["evidence"]["ran"] == "not_known")
                self.delete(job["number"])
                return seen["evidence"]
        raise AssertionError(self.answers)

    def delete(self, number=None):
        for _ in range(5):
            if self.ask("delete", self.asked["id"], number)["gone"]:
                return
        raise AssertionError(self.answers)


def requests_of(site, asked):
    """Those of an undisturbed run, and what it found."""
    evidence = Worker(site, asked).works()
    return [one if isinstance(one, str) else f"{one[0]} {one[1]}" for one in site.requests], evidence


CHANGES = re.compile("STOR|DELE|PUT|POST /zosmf/restfiles")  # the requests that change something on the system


def test_a_connector_that_is_killed_after_any_step_never_runs_a_program_twice_or_loses_what_it_found(site, monkeypatch):
    """A new process has only the system to go by, and a request that changes nothing there leaves it as the one before did."""
    asked, connect, points = order(("REPORT", "rexx", "SUM"), input=["1"] * 60), socket.create_connection, 0  # longer than what comes before a break

    def connects(*args, **more):
        if worker.killed and len(site.requests) >= worker.killed:
            raise Killed
        return connect(*args, **more)
    worker = Worker(site, asked)
    monkeypatch.setattr(socket, "create_connection", connects)
    site.reset()
    requests, evidence = requests_of(site, asked)
    assert evidence["ran"] == "ended" and evidence["output"] == ("60",)
    for number, request in enumerate(requests, 1):
        for where in ("during", "after") if request.startswith("STOR") else ("after",) if CHANGES.match(request) else ():
            site.reset()
            site.breaks(number, where)
            worker = Worker(site, asked, killed=number)
            found = worker.works()
            assert (found, len(site.zos.ran), site.names) == (evidence, 1, set()), (request, where, worker.answers)
            assert not worker.killed
            points += 1
    assert points > 10


def test_a_run_goes_from_its_order_to_its_evidence_and_nothing_is_left(site):
    asked, service = order(*ADDS), site.service()
    sent = service.start(asked, now())
    number = sent["job"]["number"]
    assert sent == {"id": asked["id"], "job": {"name": f"DEMO{asked['id'][-4:]}", "number": number}} and number
    assert service.start(asked, now()) == sent and len(site.zos.jobs) == 1
    seen = service.look(asked, now())
    assert seen == sent | {"state": "done", "evidence": {
        "ran": "ended", "return_code": 0, "output": ("6",), "whole": True, "said": ("HERE IS SUMUP",), "code": None, "file": None,
        "unknown": None, "system": None}}
    assert service.delete(asked["id"], number, now()) == {"gone": True, "left": []}
    assert site.names == set()


def test_a_connection_that_breaks_at_any_request_is_no_finding(site):
    """The same process goes on, and what it could not read it does not take for something that is not there."""
    asked = order(("REPORT", "rexx", "SUM"))
    site.reset()
    requests, evidence = requests_of(site, asked)
    seen, told = collections.Counter(), 0
    for number, request in enumerate(requests, 1):
        kind = re.sub(r"[^. /']*(?:J\w{7}|JOB\d+)[^. /']*", "*", request)
        if site.z:  # one file of the output and one data set stand for all of them: over FTP each has its turn, and what asks for them is the same
            kind = re.sub(r"files/\d+|(?<=DELETE /zosmf/restfiles).*", "", kind)
        seen[kind] += 1
        if not (CHANGES.match(request) or re.match("LIST|RETR|GET", request)) or seen[kind] > (1 if site.z else 2):
            continue
        for where in (("after",) if site.z else ("before", "after")) if CHANGES.match(request) else ("during",):
            site.reset()
            site.breaks(number, where)
            worker = Worker(site, asked)
            assert (worker.works(), len(site.zos.ran), site.names) == (evidence, 1, set()), (request, where, worker.answers)
            told += any("code" in one for one in worker.answers)
    assert told > 6


class Queue:
    """JES of the stand-in: a job waits until the test lets it `run`, and it is listed when it is not `late`."""

    def __init__(self, zos):  # noqa: F811
        self.zos, self.waits, self.late, named = zos, [], False, zos.named
        zos.execute = self.comes
        zos.named = lambda pattern: [] if self.late else named(pattern)

    def comes(self, lines, number):
        self.waits.append((lines, number))
        self.zos.spool[number] = SpooledJob(lines)
        self.zos.spool[number].status = "INPUT"

    def run(self):
        Mainframe.execute(self.zos, *self.waits.pop(0))


@pytest.fixture(params=["data_sets", "spool"])
def ftp(request, tmp_path, zos, monkeypatch):  # noqa: F811
    monkeypatch.setattr(run_service, "time", Clock())
    return Site(tmp_path, zos, request.param, None)


def test_a_run_is_waited_for_and_its_order_can_come_again_at_any_time(ftp):
    queue, asked, service = Queue(ftp.zos), order(("REPORT", "rexx", "SUM")), ftp.service()
    sent = service.start(asked, now())
    for process in (service, ftp.service()):  # also one that remembers nothing
        assert process.start(asked, now()) == sent
        assert process.look(asked, now()) == sent | {"state": "waiting", "evidence": None}
    assert refused(service.start, asked | {"input": ["9"]}) == (409, "other_run")  # as long as the job waits, only this process knows
    ftp.zos.start(*queue.waits[0])  # and holds its data sets now
    assert ftp.service().start(asked, now()) == sent
    assert service.look(asked | {"wait_s": 20}, now()) == sent | {"state": "running", "evidence": None}
    left = ftp.service().delete(asked["id"], None, now())
    assert not left["gone"] and {f"{ftp.path(asked)}.IN", f"{sent['job']['name']} {sent['job']['number']}"} <= set(left["left"])
    ftp.zos.finish(asked["id"])
    assert (len(ftp.zos.jobs), len(ftp.zos.ran)) == (1, 0)
    queue.run()
    assert service.delete(asked["id"], None, now()) == {"gone": True, "left": []} and ftp.names == set()


def test_a_look_can_stay_for_the_end_and_misses_none_that_comes_between_two_reads(ftp, monkeypatch):
    queue, asked, service, pauses = Queue(ftp.zos), order(("REPORT", "rexx", "SUM")), ftp.service(), []
    service.start(asked, now())
    monkeypatch.setattr(run_service.time, "sleep", pauses.append)
    monkeypatch.setattr(run_service.time, "monotonic", lambda: time.monotonic() + sum(pauses))
    assert service.look(asked | {"wait_s": 7}, now())["state"] == "waiting" and len(pauses) == 3

    def comes():
        queue.late = False
        queue.run()
    queue.late, ftp.zos.on[f"LIST '{ftp.path(asked)}.**'"] = True, comes  # just then it is listed, begins and ends
    assert service.look(asked, now())["state"] == "done"


def test_a_call_ends_before_its_worker_gives_up(ftp, monkeypatch):
    asked, service = order(("REPORT", "rexx", "SUM")), ftp.service()
    ftp.zos.on[f"RETR '{ftp.path(asked)}.IN'"] = lambda: run_service.time.sleep(run_service.START_S)
    assert refused(service.start, asked) == (503, "not_ready") and ftp.zos.jobs == []  # later it would send nothing any more
    with service._known[asked["id"]].calls, pytest.raises(_Answer) as said:
        service.look(asked, now() - run_service.LOOK_S)
    assert (said.value.status, said.value.body["code"], said.value.body["why"]) == (503, "not_read", "busy")
    assert service.start(asked, now())["job"]["number"] and len(ftp.zos.jobs) == 1
    read = "stream_spool" if ftp.way == "spool" else "stream_dataset"
    whole = getattr(FTPSession, read)
    monkeypatch.setattr(FTPSession, read, lambda *args, **more: whole(*args, **more | {"deadline": time.monotonic()}))
    with pytest.raises(_Answer) as said:
        service.look(asked, now())
    assert said.value.body["why"] == "no_connection", "an output that was not read in time is not refused"


def test_a_run_that_is_deleted_while_it_waits_starts_nothing_any_more(ftp):
    queue, asked, service = Queue(ftp.zos), order(("REPORT", "rexx", "SUM")), ftp.service()
    job = service.start(asked, now())["job"]
    assert service.delete(asked["id"], None, now()) == {"gone": False, "left": [f"{job['name']} {job['number']}"], "why": "in_use"}
    assert refused(service.start, asked) == (409, "deleted")  # it was on its way for long
    queue.run()
    assert ftp.zos.ran == [] and ftp.names != set()
    assert ftp.service().left(now()) == {"ids": [asked["id"]], "whole": True}
    assert ftp.service().delete(asked["id"], None, now()) == {"gone": True, "left": []} and ftp.names == set()


def test_a_second_job_of_a_run_starts_nothing_and_says_nothing(ftp):
    """The answer to the first one was lost with the process, and the system did not list the job yet."""
    queue, asked = Queue(ftp.zos), order(("REPORT", "rexx", "SUM"))
    queue.late, ftp.zos.replies[STOR_JOB] = True, "+426 aborted"
    service = ftp.service()
    assert [service.start(asked, now())["job"]["number"] for _ in range(2)] == [None, None] and len(ftp.zos.jobs) == 1  # it knows that it sent one
    assert service.look(asked, now())["state"] == "waiting"
    ftp.service().start(asked, now())
    queue.late = False
    first, second = [number for _, number in queue.waits]
    assert ftp.service().start(asked, now())["job"]["number"] == first
    queue.run()
    found = ftp.service().look(asked, now())
    queue.run()
    named = ftp.zos.named
    for listed in (named, lambda pattern: named(pattern)[::-1]):
        ftp.zos.named = listed
        seen = ftp.service().look(asked, now())
        assert (seen["state"], seen["evidence"]) == ("done", found["evidence"]) and found["evidence"]["output"] == ("6",)
        # What data sets tell is not of one job, so the number can be that of the other one there.
        assert seen["job"]["number"] in ((first, second) if ftp.way == "data_sets" else (first,))
    assert len(ftp.zos.ran) == 1 and first != second
    assert ftp.service().delete(asked["id"], None, now())["gone"] and ftp.names == set()


def test_a_process_that_was_overtaken_leaves_what_keeps_a_second_job_out(site, monkeypatch):
    """It has seen that nothing of the run is there. Before it writes the files, a new one gets the same order and its job runs to the end."""
    asked, service, changed = order(("REPORT", "rexx", "SUM")), site.service(), RunSession.changed

    def late(session, *args):
        monkeypatch.setattr(RunSession, "changed", changed)
        site.service().start(asked, now())
        return changed(session, *args)
    monkeypatch.setattr(RunSession, "changed", late)
    service.start(asked, now())
    assert (Worker(site, asked).works()["output"], len(site.zos.ran), site.names) == (("6",), 1, set())


def test_a_job_that_did_not_start_the_program_hides_no_other_job_of_the_run(ftp):
    """The second one overtook the first, and came to another system. With data sets that uses up the run, and on the spool the first still counts."""
    queue, asked = Queue(ftp.zos), order(("REPORT", "rexx", "SUM"))
    queue.late, ftp.zos.replies[STOR_JOB] = True, "+426 aborted"
    for _ in range(2):
        ftp.service().start(asked, now())
    queue.late, ftp.zos.system = False, "SYSB"
    queue.waits.reverse()
    queue.run()
    ftp.zos.system, seen = "SYSA", ftp.service().look(asked, now())
    queue.run()
    after = ftp.service().look(asked, now())
    if ftp.way == "data_sets":
        assert (seen["evidence"]["ran"], seen["evidence"]["system"], after["evidence"], ftp.zos.ran) == ("elsewhere", "SYSB", seen["evidence"], [])
    else:
        assert (seen["state"], after["evidence"]["ran"], after["job"]["number"], len(ftp.zos.ran)) == ("waiting", "ended", "JOB00001", 1)


def test_two_orders_of_one_run_at_the_same_time_send_one_job(ftp):
    asked, service, answers = order(("REPORT", "rexx", "SUM")), ftp.service(), []
    again = threading.Thread(target=lambda: answers.append(service.start(asked, now())))
    ftp.zos.on[STOR_JOB] = lambda: (again.start(), again.join(0.3))  # it waits for the first one, else it is through by then
    answers.append(service.start(asked, now()))
    again.join(10)
    assert answers[0] == answers[1] and len(ftp.zos.jobs) == 1


def test_a_job_that_came_in_part_is_no_finding(ftp):
    """The connection broke while it was sent. If nothing of it began, the run is sent again, and else its end is not known."""
    asked = order(("REPORT", "rexx", "SUM"))
    ftp.reset()
    _, evidence = requests_of(ftp, asked)
    [job], reader, found = ftp.zos.jobs, ftp.zos._reader, []
    for cut in [at for at, line in enumerate(job) if " EXEC " in line]:
        ftp.reset()
        ftp.zos._reader = lambda lines, cut=cut: reader(lines if ftp.zos.jobs else lines[:cut])
        ftp.zos.replies[STOR_JOB] = "+426 aborted"
        worker = Worker(ftp, asked)
        worker.service.start(asked, now())
        worker.service = ftp.service()
        found.append(worker.works())
        assert found[-1] == evidence or found[-1]["unknown"] == "no_end", (job[cut], found[-1])
        assert len(ftp.zos.ran) <= 1 and ftp.names == set(), job[cut]
    assert found[0] == evidence and found[-1]["unknown"] == "no_end"


def refused(call, *args):
    with pytest.raises(_Answer) as said:
        call(*args, now())
    return said.value.status, said.value.body["code"]


@pytest.mark.parametrize("change", [{"input": ["1", "2"]}, {"argument": "X"}, {"start": "ADD"}, {"mark": "0" * 16},
                                    {"files": order(("ADD", "hlasm", "SUM-1"), ADDS[1])["files"]}],
                         ids=lambda change: next(iter(change)))
def test_an_id_that_comes_with_another_order_is_not_that_run(site, change):
    asked, service = order(*ADDS), site.service()
    other = asked | change
    service.start(asked, now())
    for process in (service, site.service()):  # its job tells it to one that was started again
        assert refused(process.start, other) == refused(process.look, other) == (409, "other_run")
    assert len(site.zos.ran) == 1 and service.look(asked, now())["state"] == "done"


def test_a_job_from_before_the_settings_changed_is_not_read_by_the_new_ones(ftp):
    asked, volume, without = order(("REPORT", "rexx", "SUM")), ftp.service(), ftp.service()
    ftp.service().start(asked, now())
    volume._runs.system = dataclasses.replace(volume._runs.system, volume="WORK02")
    del without._runs.languages["rexx"]
    assert refused(volume.start, asked) == refused(volume.look, asked) == refused(without.look, asked) == (409, "other_run")
    assert ftp.service().look(asked, now())["state"] == "done"


@pytest.mark.parametrize("program, state, tells", [
    ("IS CANCELLED", "not_known", {"unknown": {"data_sets": "no_end", "spool": "records"}}), ("FILLS", "done", {"ran": "ended", "whole": False}),
    ("OVERWRITES ALL", "not_known", {"unknown": {"data_sets": "records"}}), ("ABEND", "done", {"ran": "abnormal", "code": {"spool": "S322"}}),
    ("LACKS", "done", {"ran": "not_started", "said": ("The user of these jobs has no access to z/OS UNIX, and Java needs it",)}),
])
def test_what_is_not_known_is_told_as_that(ftp, program, state, tells):
    asked, service = order(("REPORT", "java" if program == "LACKS" else "rexx", program)), ftp.service()
    service.start(asked, now())
    seen = service.look(asked, now())
    if program == "OVERWRITES ALL" and ftp.way == "spool":
        state, tells = "done", {"ran": "changed"}  # there it cannot reach what tells its end
    assert seen["state"] == state and len(seen["evidence"]["output"]) <= 2000
    for key, value in tells.items():
        assert seen["evidence"][key] == (value.get(ftp.way) if isinstance(value, dict) else value)


def test_a_run_of_which_nothing_is_left_has_no_end_and_is_not_sent_again(ftp):
    """The program deleted all that is there of its run, and JES has no output of its job any more."""
    asked, service = order(("REPORT", "rexx", "SUM")), ftp.service()
    sent = service.start(asked, now())
    ftp.zos.spool.clear()
    assert ftp.service().start(asked, now())["job"]["number"] is None and len(ftp.zos.jobs) == 1  # what it made still stands there
    ftp.zos.data = {OTHERS: ftp.zos.data[OTHERS]}
    assert service.start(asked, now()) == sent and len(ftp.zos.jobs) == 1
    seen = service.look(asked, now())
    assert (seen["state"], seen["evidence"]["ran"], seen["evidence"]["unknown"]) == ("not_known", "not_known", "no_end")


def test_a_job_that_went_without_a_trace_is_sent_again_and_not_for_ever(ftp):
    asked, service, ftp.zos.lost = order(("REPORT", "rexx", "SUM")), ftp.service(), True
    for _ in range(9):
        service.start(asked, now())
        run_service.time.sleep(run_service.LISTED_S)
        assert service.look(asked, now()) == {"id": asked["id"], "job": {"name": f"DEMO{asked['id'][-4:]}", "number": None}, "state": "waiting", "evidence": None}
    assert len(ftp.zos.jobs) == run_service.TRIES


def test_where_the_system_lists_no_jobs_the_data_sets_tell_the_end(ftp, monkeypatch):
    def refuses(*args):
        raise UpstreamError("not authorized")
    asked, service = order(("REPORT", "rexx", "SUM")), ftp.service()
    for name in ("named", "spool_job"):
        monkeypatch.setattr(JobSession, name, refuses)
    if ftp.way == "spool":  # there is no other way to the end, so nothing is begun
        assert refused(service.start, asked) == (503, "not_ready") and ftp.zos.jobs == []
        return
    ftp.zos.lost = True
    for seconds, jobs in ((0, 1), (run_service.LISTED_S, 1), (run_service.SEND_AGAIN_S, 2)):  # it can only wait for it
        run_service.time.sleep(seconds)
        service.start(asked, now())
        assert service.look(asked, now())["state"] == "waiting" and len(ftp.zos.jobs) == jobs
    ftp.zos.execute(ftp.zos.jobs[0], "JOB00001")
    other = asked | {"input": ["9"]}
    assert refused(ftp.service().start, other) == refused(ftp.service().look, other) == (409, "other_run")
    assert service.look(asked, now())["state"] == "done" and service.delete(asked["id"], None, now())["gone"]


@pytest.mark.parametrize("cut", ["under", "named"])
def test_a_list_that_was_cut_does_not_show_that_nothing_is_left(ftp, monkeypatch, cut):
    asked, whole = order(("REPORT", "rexx", "SUM")), getattr(JobSession, cut)
    job = ftp.service().start(asked, now())["job"]
    monkeypatch.setattr(JobSession, cut, lambda session, name: (whole(session, name)[0], False))
    if cut == "under":
        assert refused(ftp.service().look, asked) == (503, "not_read")
        said, kept = ftp.service().delete(asked["id"], None, now()), sorted(ftp.zos.data.keys() - {OTHERS})
        assert said == {"gone": False, "left": [*kept, ftp.path(asked)], "why": "in_use"} and kept
        assert not any(re.search(r"\.(SRC|IN)$", name) for name in kept)
        return
    left = [job["name"]] if ftp.way == "spool" else []
    assert ftp.service().delete(asked["id"], None, now()) == ({"gone": False, "left": left, "why": "in_use"} if left else {"gone": True, "left": []})
    assert ftp.service().delete(asked["id"], job["number"], now()) == {"gone": True, "left": []}  # by its number a job is found without a list


def test_an_output_that_is_still_there_is_not_gone(site):
    asked, service = order(("REPORT", "rexx", "SUM")), site.service()
    job = service.start(asked, now())["job"]
    left = [] if site.way == "data_sets" else [f"{job['name']} {job['number']}"]
    if site.z:
        site.z.purge_looks = 6
    for reply, why in (("", {"why": "in_use"}),) if site.z else (("550 not authorized", {"why": "not_authorized", "what": "delete_output"}),
                                                                 ("550 not now", {"why": "refused", "what": "delete_output"})):
        site.zos.replies[f"DELE {job['number']}"] = reply
        assert service.delete(asked["id"], job["number"], now()) == ({"gone": False, "left": left} | why if left else {"gone": True, "left": []})
    if site.z:  # there it goes a little later
        assert any(service.delete(asked["id"], None, now())["gone"] for _ in range(5)) and site.names == set()
        asked, site.z.purge_looks = order(("REPORT", "rexx", "SUM")), 1
        service.start(asked, now())
        assert service.delete(asked["id"], None, now())["gone"]


def test_deleting_a_run_touches_nothing_of_another(ftp):
    """Their jobs can have one name: it holds only the end of an id."""
    (first, second), service = (order(("REPORT", "rexx", "SUM"), id=one) for one in ("J0AG9XYZ", "J1BG9XYZ")), ftp.service()
    numbers = [service.start(one, now())["job"]["number"] for one in (first, second)]
    ftp.zos.data[f"{PREFIX}.J00R0000.OUT"] = ("WORK01", [])  # of the other loop of this connector
    assert service.left(now()) == {"ids": [first["id"], second["id"]], "whole": True}
    for number in (numbers[1], None):
        assert service.delete(first["id"], number, now()) == {"gone": True, "left": []}
    assert service.look(second, now())["state"] == "done" and service.left(now())["ids"] == [second["id"]]


def test_a_refused_logon_ends_every_call_until_a_person_acts(ftp):
    asked, service, ftp.zos.replies["PASS"] = order(("REPORT", "rexx", "SUM")), ftp.service(), "530 not accepted"
    for call, *args in ((service.start, asked), (service.look, asked), (service.delete, asked["id"], None), (service.left,)):
        with pytest.raises(_Answer) as said:
            call(*args, now())
        assert (said.value.status, said.value.body["why"], said.value.body["final"]) == (503, "logon", True)
    assert ftp.zos.logons == 1


@pytest.mark.parametrize(("reply", "why", "what"), [
    ("450 Data set X is allocated to another job and is unavailable for LIST command.", "in_use", "under"), ("421 The server goes.", "no_connection", None)])
def test_what_is_in_use_is_told_as_that_and_not_as_a_connection_that_failed(ftp, reply, why, what):
    ftp.zos.replies["LIST"] = reply
    with pytest.raises(_Answer) as answer:
        ftp.service().left(now())
    assert (answer.value.body["code"], answer.value.body["why"], answer.value.body.get("what")) == ("not_read", why, what)


@pytest.mark.parametrize(("verb", "reply", "why"), [
    ("STOR", "550 STOR fails: X. User not authorized.", "not_authorized"), ("STOR", "452 X: no space available on the volume", "no_space"),
    ("STOR", "550 not now", "refused"), (STOR_JOB, "550 not now", "refused"),
    ("DELE", "550 DELE fails: X. User not authorized.", "not_authorized"), ("DELE", "550 not now", "refused")])
def test_what_the_system_refuses_is_said_with_its_reason_and_sent_once_in_a_call(ftp, verb, reply, why):
    """The worker counts these answers, so none of them may stand for several tries."""
    (asked, ran), service = (order(("REPORT", "rexx", "SUM")) for _ in range(2)), ftp.service()
    if verb == "DELE":
        service.start(ran, now())
        ftp.zos.data[f"{ftp.path(asked)}.IN"] = ("WORK01", [])  # what a transfer left that broke goes before the next one
    ftp.zos.replies[verb] = reply
    ftp.zos.commands.clear()
    with pytest.raises(_Answer) as answer:
        service.start(asked, now())
    assert (answer.value.status, answer.value.body["code"], answer.value.body["why"], answer.value.body["final"]) == (503, "not_ready", why, False)
    assert len([one for one in ftp.zos.commands if one.startswith(verb)]) == 1
    if verb == "DELE":
        ftp.zos.commands.clear()
        said, sent = service.delete(ran["id"], None, now()), [one for one in ftp.zos.commands if one.startswith(verb)]
        assert not said["gone"] and said["left"] and said["why"] == why
        assert sent and len(set(sent)) == len(sent) and (why != "not_authorized" or len(sent) == (2 if ftp.way == "spool" else 1)), sent
    assert {why, "no_connection", "logon", "busy", "fault", "in_use"} <= WHY_NOT.keys(), "the worker has words for each"


def test_a_job_that_was_refused_after_its_text_went_out_is_not_sent_again_at_once(ftp):
    """JES may have it and not list it yet."""
    queue, asked, service = Queue(ftp.zos), order(("REPORT", "rexx", "SUM")), ftp.service()
    queue.late, ftp.zos.replies[STOR_JOB] = True, "+550 not now"
    assert refused(service.start, asked) == (503, "not_ready")
    assert service.start(asked, now())["job"]["number"] is None and len(ftp.zos.jobs) == 1


@pytest.mark.parametrize("ftp", ["spool"], indirect=True)
def test_what_a_program_printed_is_missing_in_the_finding_but_a_refusal_where_nobody_may_read_it(ftp):
    """With a finding each run would ask once more for what is not authorized."""
    asked, service = order(("REPORT", "rexx", "PRINTS, ENDS 12")), ftp.service()
    file = f"RETR {service.start(asked, now())['job']['number']}.6"
    ftp.zos.replies[file] = "550 not now"
    assert service.look(asked, now())["evidence"]["said"][:2] == ("GO SYSPRINT:", "(this file could not be read)")
    ftp.zos.replies[file] = "550 X fails: User not authorized."
    with pytest.raises(_Answer) as answer:
        service.look(asked, now())
    assert (answer.value.body["why"], answer.value.body["what"]) == ("not_authorized", "each_spool_line")


@pytest.mark.parametrize("hides", ["file", "row"])
def test_an_output_that_the_system_does_not_have_is_a_finding_of_its_own(ftp, monkeypatch, hides):
    asked, service, listed = order(("REPORT", "rexx", "SUM")), ftp.service(), SpooledJob.listed
    number = service.start(asked, now())["job"]["number"]
    if hides == "file":
        ftp.zos.replies[f"RETR {number}.2"] = "550 No spool files available for the job"
    else:  # then nothing shows whose job it is
        monkeypatch.setattr(SpooledJob, "listed", lambda job, number: [row.replace("JESJCL", "JES?CL") for row in listed(job, number)])
    seen = service.look(asked, now())
    if ftp.way == "data_sets":  # there no finding needs it
        assert seen["evidence"]["output"] == ("6",) and service.delete(asked["id"], None, now())["gone"]
    else:
        assert (seen["state"], seen["evidence"]["unknown"]) == ("not_known", "no_output")
        assert refused(service.delete, asked["id"], None) == (503, "not_read")


@pytest.mark.parametrize("site", ["zosmf"], indirect=True)
def test_a_character_that_cannot_stand_in_a_job_is_told_before_anything_is_sent(site):
    asked = order(("DAILY", "jcl", ("//ONLY     EXEC PGM=PROGRAM,PARM='SUM'", "//* FÜR A")))
    with pytest.raises(_Answer) as said:
        site.service().start(asked, now())
    assert (said.value.status, said.value.body["file"], site.names, site.zos.jobs) == (400, "DAILY", set(), [])
    assert said.value.body["message"].startswith(
        "DAILY was not run. It stands in the text of its job, and that goes to this system in ASCII only. Line 2: Ü (U+00DC). Leave")


ONE = {"name": "SUMUP", "language": "rexx", "text": "/* REXX */\nSUM"}
JCL = "//ONLY     EXEC PGM=PROGRAM"


@pytest.mark.parametrize("change, file, says", [
    ({"files": []}, None, "Nothing was run. A run has 1 to 9 files."),
    ({"files": [ONE | {"name": "sum-up"}], "start": "sum-up"}, "sum-up",
     "Nothing was run. The name of a file has 1 to 8 characters, A to Z and 0 to 9, and a letter comes first."),
    ({"files": [ONE, ONE]}, "SUMUP", "Nothing was run. Two files have the name SUMUP."),
    ({"start": "REPORT"}, None, "Nothing was run. The file to start is not among the files."),
    ({"argument": "IT'S"}, None, "Nothing was run. The argument must have at most 40 characters, without an apostrophe or an ampersand."),
    ({"input": ["1", "x" * 81]}, None, "Nothing was run. Line 2 of the input is longer than 80 characters."),
    ({"files": [ONE | {"language": "pascal"}]}, "SUMUP", "SUMUP cannot be run: its language cannot be used on SYSA."),
    ({"files": [ONE, ONE | {"name": "OWN", "language": "made"}]}, "OWN", "OWN cannot be run: its language cannot be used on SYSA before its self-test has passed."),
    ({"files": [ONE, {"name": "DAILY", "language": "jcl", "text": JCL}]}, "DAILY",
     "DAILY was not run. No other file can start a program in its language, so it can only be the one that is started."),
    ({"files": [ONE, ONE | {"name": "CHECK", "language": "clist", "text": "PROC 0\nEXIT CODE(0)"}]}, "CHECK",
     ("CHECK was not run. The file that starts it must issue the command PROFILE MSGID first: without it a statement that the system does not take "
      "is not seen.")),
    ({"files": [ONE | {"text": " \n"}]}, "SUMUP", "SUMUP was not run. It is empty."),
    ({"files": [ONE | {"text": "/* REXX */\n" + "x" * 81}]}, "SUMUP", "SUMUP was not run. Line 2 is longer than 80 characters."),
    ({"files": [ONE | {"language": "hlasm", "text": "* NO END"}]}, "SUMUP", "SUMUP was not run. The source has no END statement, so it may be cut off."),
    ({"files": [ONE, {"name": "DAILY", "language": "jcl", "text": JCL.replace("ONLY", "LIBS")}], "start": "DAILY"}, "DAILY",
     "DAILY was not run. The job around it has steps with these names already: LIBS. Give its steps others."),
])
def test_what_cannot_be_run_is_told_the_model_in_words_and_nothing_is_sent(tmp_path, zos, made, change, file, says):  # noqa: F811
    site = Site(tmp_path, zos, "spool", None)
    service = site.service()
    service._runs.languages["made"], service._offers = language("made"), lambda name: name != "made"
    with pytest.raises(_Answer) as said:
        service.start({"system": "SYSA", "id": "J5ZG9A1B", "mark": "8F3A61C09D27E4B5", "files": [ONE], "start": "SUMUP", "argument": "", "input": ["1"]} | change, now())
    assert said.value.body == {"code": "cannot_run", "message": says, "file": file}
    assert said.value.status == 400 and zos.commands == []


def test_the_connector_puts_files_in_the_order_and_the_way_in_which_they_can_start_each_other(tmp_path, zos):  # noqa: F811
    """The binder joins a program only to one that is made already, and what one exec needs of TSO/E it needs also where another one calls it."""
    service = Site(tmp_path, zos, "spool", None).service()

    def read(*files):
        run = new_run()
        return service._read({"system": "SYSA", "id": run.id, "mark": run.mark, "start": files[0][0], "argument": "", "input": [],
                              "files": [{"name": name, "language": spoken, "text": text} for name, spoken, text in files]})[1]

    def calls(name, *others):
        return name, "hlasm", "\n".join([f"{name:<8} CSECT", *(f"         CALL  {one}" for one in others), "         END"])
    assert [one.name for one in read(calls("A", "B", "C"), calls("C", "D"), calls("B", "C"), calls("D")).files] == ["D", "C", "B", "A"]
    assert [one.name for one in read(calls("A", "B"), calls("C", "B"), calls("B", "C")).files] == ["C", "B", "A"]  # each needs the other
    plain, of_tso, asks = ("PLAIN", "rexx", "/* REXX */\nCALL OTHER"), ("OTHER", "rexx", "/* REXX */\nADDRESS TSO 'TIME'"), "ADDRESS TSO 'profile  msgid'"
    clist = ("CHECK", "clist", "PROC 0\nEXIT CODE(0)")
    assert [read(*files).start.split()[0] for files in ((plain,), (plain, of_tso), ((*plain[:2], f"/* REXX */\n{asks}"), clist), (clist,))] == [
        "IRXJCL", "IKJEFT1B", "IKJEFT1B", "IKJEFT01"]


def test_the_model_is_told_how_each_file_runs_and_how_they_start_each_other(tmp_path, zos):  # noqa: F811
    service = Site(tmp_path, zos, "spool", None).service()
    told = service.about(now())
    for one in told["languages"]:
        spoken = language(one["name"])
        assert one == {"name": spoken.name, "title": spoken.title, "about": spoken.about, "wrote": spoken.wrote, "only_started": spoken.name in ("jcl", "java"),
                       "use": f"{spoken.use}{spoken.use_beside}"}
        assert f"{spoken.title}:\n{spoken.beside}" in told["together"]
        rest = spoken.how
        for part in spoken.alone:  # what holds only for a program without other files
            assert part in spoken.how and part.strip() not in spoken.about
            rest = rest.replace(part, "")
        assert rest == spoken.about
        # The examples are programs that this connector takes.
        example = [line for line in spoken.beside.split("\n") if line.startswith("    ")]
        assert not example or spoken.fault([line.removeprefix(" " * (len(example[0]) - len(example[0].lstrip()))) for line in example]) is None
    assert {one["name"] for one in told["languages"] if language(one["name"]).alone} == {"cobol", "hlasm", "c"}
    assert "REXX in the library of DD SYSEXEC, HLASM and COBOL and C in the library of DD STEPLIB, CLIST in the library of DD SYSPROC." in told["together"]
    assert "No other file can start one in JCL or Java." in told["together"]
    service._offers = lambda name: name == "jcl"
    assert ([one["name"] for one in service.about(now())["languages"]], service.about(now())["together"]) == (["jcl"], "")


def test_the_routes_are_there_with_a_programs_block_only_and_behind_the_token(tmp_path, zos, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(run_service, "time", Clock())
    monkeypatch.setattr(service.Programs, "start", lambda programs: monkeypatch.setattr(service, "started", programs, raising=False))
    for name in ("LLM_BASE_URL", "LLM_MODEL_REASONING", "LLM_API_KEY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9/v1")
    monkeypatch.setitem(KNOWN, "rexx", language("rexx"))  # the block puts its own record there, for the whole process
    client, plain = connector(zos, tmp_path, block(tmp_path, own=["rexx"]))[0], connector(zos, tmp_path)[0]
    asked, on = order(("REPORT", "rexx", "SUM")), {"system": "SYSA"}
    assert plain.post("/runs", json=asked).status_code == 404
    assert client.post("/runs", json=asked, headers={"Authorization": "Bearer no"}).status_code == 401
    for wrong, status, code in (
            ({"system": "SYSB"}, 409, "wrong_system"), ({"id": "J0RUN000"}, 400, "invalid_request"), ({"mark": "0"}, 400, "invalid_request"),
            ({"files": [{"name": "REPORT"}]}, 400, "invalid_request"), ({"input": "1"}, 400, "invalid_request"), ({}, 400, "cannot_run")):
        said = client.post("/runs", json=asked | wrong)
        assert (said.status_code, said.json()["code"]) == (status, code), wrong
    assert client.post("/runs", content=b"no json").status_code == client.delete("/runs/J0RUN000", params=on).status_code == 400
    assert client.get("/runs/left").status_code == 400 and zos.commands == []
    assert client.get("/runs", params=on).json() == {"languages": [], "together": ""}
    service.started._opened().prove("rexx", language("rexx").own)  # its self-test has passed
    assert [one["name"] for one in client.get("/runs", params=on).json()["languages"]] == ["rexx"]
    sent = client.post("/runs", json=asked)
    job = {"id": asked["id"], "job": {"name": f"DEMO{asked['id'][-4:]}", "number": zos.number()}}
    assert (sent.status_code, sent.json()) == (202, job)
    assert client.post("/runs/look", json=asked).json() == job | {"state": "done", "evidence": {
        "ran": "ended", "return_code": 0, "output": ["6"], "whole": True, "said": [], "code": None, "file": None, "unknown": None, "system": None}}
    assert client.get("/runs/left", params=on).json() == {"ids": [asked["id"]], "whole": True}
    assert client.delete(f"/runs/{asked['id']}", params=on | {"number": zos.number()}).json() == {"gone": True, "left": []}
    with monkeypatch.context() as patched:
        patched.setattr(run_service.RunService, "left", lambda service, came: {}["TEXT OF AN ORDER"])
        said = client.get("/runs/left", params=on)
    assert (said.status_code, said.json()["why"]) == (503, "fault") and "TEXT" not in said.text + capsys.readouterr().err
    zos.close()
    said = client.post("/runs", json=asked | {"id": "J5ZG9A1B"})
    assert (said.status_code, said.json()) == (503, {
        "code": "not_ready", "message": "The run may not have been sent. Send the same again later: it runs only once.", "why": "no_connection", "final": False})
