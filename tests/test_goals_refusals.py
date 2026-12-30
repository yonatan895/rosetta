"""What z/OS refuses to the test runs of a goal (docs/agent.md#goals): the real worker before the real /runs of a connector, on the stand-ins of
test_run_service.py. Refusals can add up against the user of the runs, so none is asked for more often than the documents say."""

from __future__ import annotations

import asyncio
import collections
import inspect

import httpx2
import pytest
from fastapi import FastAPI

from rosetta.coding_loop import run_service
from rosetta.goals.limits import Limits
from rosetta.goals.page import state_of
from rosetta.goals.worker import DAY_S
from rosetta.zos_jobs.connection import JobConnection
from rosetta.zos_jobs.session import JobSession
from rosetta.zos_jobs.zosmf_session import ZosmfJobSession
from tests.helpers_goals import Rig, Script, call, line, resume, said
from tests.test_coding_loop import (  # noqa: F401  (fixtures)
    WRITTEN,
    Replies,
    certs,
    made,
    start_zosmf,
    zos,
)
from tests.test_run_service import site  # noqa: F401

# What a run asks z/OS for, by the operations of JobConnection and what comes before them, and what the page says when it is refused.
ASKED = {
    "logon": "takes no logon of the user of the test runs until an operator acts",
    "open": "did not take a setting of the connection",
    "filter": "did not list the jobs of the test run",
    "write": "did not store the programs and their input",
    "read": "did not give back the programs and their input that it stored",
    "each_line": "did not let the data sets of the test run be read",
    "under": "did not list the data sets of the test runs",
    "submit": "did not take the job of the test run",
    "named": "did not list the jobs of the test run",
    "spool_job": "did not show the job of the test run",
    "each_spool_line": "did not let the output of the job be read",
    "delete": "did not delete the data sets of the test run",
    "delete_output": "did not delete the output of the job"}
JOBS = ("filter", "named", "spool_job", "each_spool_line", "delete_output")  # where the results are data sets nothing rests on these
NO_REQUEST, NOT_OF_A_RUN = {"said", "close", "back_to_data_sets"}, {"volume_of", "kept", "find"}
# Over FTP the reply, and those to what comes before the operations; over z/OSMF the status and the report, for a data set and for a job, and the logon.
REFUSALS = {
    "not authorized": ("550 X fails: User not authorized.", {
        "logon": ("PASS", "530 PASS command failed"), "open": ("SITE FILETYPE=SEQ", "200 User DEMOJOB is not allowed to use FILETYPE=SEQ"),
        "filter": ("SITE JESJOBNAME", "200 User DEMOJOB is not authorized to filter on JESJOBNAME, JESJOBNAME remains DEMOJOB*")}, {
        "restfiles": (500, {"category": 4, "rc": 8, "reason": 0, "details": ["Authorization failed - X"]}),
        "restjobs": (500, {"category": 6, "rc": 12, "reason": 1})}, (401, 8, 1)),
    "another answer": ("550 not now", {
        "logon": ("PASS", "503 not now"), "open": ("SITE SBDATACONN", "500 not now"), "filter": ("SITE JESJOBNAME", "500 not now")}, {
        "restfiles": (403, None), "restjobs": (403, None)}, (500, 8, 99))}


class Refusing(Replies):
    """z/OS as it refuses what one operation sends, a list only once a job is there. Each refused request is written down."""

    def __init__(self, site, monkeypatch, what, kind):  # noqa: F811
        super().__init__(site.zos)
        self.reply, before, self.reports, logon = REFUSALS[kind]
        self.begins, self.its_own = before.get(what, ("nothing", ""))
        self.site, self.what, self.sent, self.logons, self.ended = site, what, [], 0, False
        self.now = bool(site.z) and what == "open"  # there nothing comes before the operations, so all is refused
        connection = ZosmfJobSession if site.z else JobSession
        for name in NOT_OF_A_RUN:
            monkeypatch.delattr(connection, name)
        if what in vars(JobConnection):
            monkeypatch.setattr(connection, what, self.around(getattr(connection, what)))
        site.zos.replies = self
        if site.z:
            site.z.instead, site.z.logon = self, logon if what == "logon" else None
        self.since()

    def around(self, does):
        def asked(*args, **more):
            self.now = self.what not in ("under", "named") or bool(self.site.zos.jobs)
            try:
                return does(*args, **more)
            finally:
                self.now = False
        return asked

    def get(self, line, *default):
        service = line.partition(" ")[2] if self.site.z else ""
        if service in self.reports:
            line = " ".join(self.site.z.requests[-1][:2])
        elif line.startswith(self.begins) and not self.ended:
            self.sent.append(line)
            return self.its_own
        elif service or line.partition(" ")[0] not in ("RETR", "LIST", "STOR", "DELE"):
            return super().get(line, *default)
        if self.ended or not self.now:
            return None if service else super().get(line, *default)
        self.sent.append(line)
        return (False, *self.reports[service]) if service else self.reply

    def since(self):
        """Since the last call: the refused requests, each with its number, and how many logons there were."""
        before, self.logons = self.logons, (self.site.z or self.site.zos).logons
        sent, self.sent = self.sent or ["logon"] * (self.what == "logon" and self.logons - before), []
        return collections.Counter(sent), self.logons - before


class Goal:
    """A goal before the real /runs of a site. Its worker starts anew at every pause, after which its user looks at the page, and once more when it is
    to write down why the task waits: what it learned of z/OS, and how often, stands in the log or nowhere."""

    def __init__(self, site, folder, **limits):  # noqa: F811
        folder.mkdir()
        self.folder, self.limits, self.over, self.dies, self.pages, app = folder, Limits(**limits), asyncio.Event(), False, [], FastAPI()
        run_service.mount(app, site.service())
        self.client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app))
        write = call("write_file", {"name": "REPORT", "text": "\n".join(WRITTEN["rexx"]("SUM"))})
        self.lines = line(call("plan", SUMS)), line(write), line(text="Done.")

    def worker(self):
        rig = Rig(self.folder, Script(*self.lines, second=(HELD_SUM,)), self.limits)
        add = rig.log.add

        def adds(task, *rows):
            if self.dies and any(kind == "stopped" for kind, _ in rows):
                self.dies = False
                self.over.set()
                raise asyncio.CancelledError
            add(task, *rows)

        async def sleep(seconds):
            run_service.time.passed += seconds
            self.over.set()
            await asyncio.Event().wait()
        rig.client, rig.log.clock, rig.log.add, rig.worker._sleep = self.client, lambda: 1e6 + run_service.time.passed, adds, sleep
        return rig

    def says(self, step=lambda rig: None):
        """An order, and worker after worker until the task rests: its state and its page."""
        rig = self.worker()
        step(rig)
        self.dies = True
        for _ in range(200):
            self.pages.append(said(rig.order("result")))
            if (state := state_of(rig.rows())) != "works":
                break
            asyncio.run(self.lives(rig))
            rig.log.close()
            rig = self.worker()
        self.dies = False
        rig.log.close()
        return state, self.pages[-1]

    async def lives(self, rig):
        self.over = asyncio.Event()
        async with rig.working():
            await asyncio.wait([asyncio.ensure_future(one) for one in (rig.rests(), self.over.wait())], return_when=asyncio.FIRST_COMPLETED)

    def tidies_for_a_day(self):
        """The page after it. Who tidies also wakes when a task is stopped or deleted, and when the worker starts anew: here every six hours."""
        rig, until = self.worker(), run_service.time.passed + DAY_S
        while run_service.time.passed < until:
            run_service.time.passed += min(DAY_S / 4, asyncio.run(rig.worker._delete_left())[1])
        page = said(rig.order("result"))
        rig.log.close()
        return page


SUMS = {"goal": "Add the numbers in IN.", "start": "REPORT", "files": [{"name": "REPORT", "language": "rexx", "does": "adds"}],
        "tests": [{"name": "three", "input": "1\n2\n3\n", "output": "6"}], "may_touch": "nothing", "not_tested": "large"}
HELD_SUM = "```\ntest held one, held back\ninput:\n|40\n|2\noutput:\n|42\n```"


# Each on each way. What changes something, and the logon, is refused with both kinds of answer on every way, because each way has its own code for it.
# The rest takes them by turns: on the two ways where all rests on it, it gets one each.
CHANGES = {"logon", "submit", "write", "delete", "delete_output"}
WHATS = ["logon", "open", "filter", *sorted({name for name, one in vars(JobConnection).items() if inspect.isfunction(one) and name[0] != "_"}
                                            - NO_REQUEST - NOT_OF_A_RUN)]
REFUSED = [(way, what, kind) for w, way in enumerate(("data_sets", "spool", "zosmf")) for n, what in enumerate(WHATS)
           for k, kind in enumerate(REFUSALS) if what in CHANGES or (w + n + k) % 2]


@pytest.mark.parametrize("site, what, kind", REFUSED, indirect=["site"])
def test_what_zos_refuses_is_asked_for_a_few_times_and_the_page_names_it(site, tmp_path, monkeypatch, what, kind):  # noqa: F811
    goal = Goal(site, tmp_path / "goal")
    refusing, times, asked = Refusing(site, monkeypatch, what, kind), 1 if kind == "not authorized" or what == "logon" else 3, 0
    for step in (lambda rig: rig.order("new", text="Add the numbers in IN.", system="SYSA"), resume):
        state, page = goal.says(step)
        sent, logons = refusing.since()
        assert logons <= 6
        if site.way == "data_sets" and what in JOBS or site.z and what == "filter":
            asked += sent.total()  # of all runs together; there are two filters
            assert state == "passed" and asked <= times * (2 if what == "filter" else 1)
            continue
        assert (state, max(sent.values(), default=0)) == ("paused", times) and (times > 1 or sent.total() < 2), sent
        assert f"because SYSA {ASKED['under' if site.z and what == 'open' else what]}" in page
        assert ("it says that the user of the test runs is not authorized" in page) is (kind == "not authorized" and what != "logon")
        times = times if what != "logon" else 0  # the connector sends no other one before an operator acts
    if state != "passed":
        goal.says(lambda rig: rig.order("stop"))
    # What is deleted and listed is what a day of tidying asks for: there the next day counts anew. A connector that stopped logons asks for nothing.
    days = (False,) if what == "logon" else (False, False, True) if what in ("delete", "delete_output", "under", "named") else (False, True)
    for refusing.ended in days:
        page = goal.tidies_for_a_day()
        sent, logons = refusing.since()
        assert max(sent.values(), default=0) <= 1 and logons <= 5
        assert not site.names or "Not deleted there yet" in page and not refusing.ended
    assert what == "logon" or state == "passed" or "The data of its test runs on SYSA are deleted." in page


def test_a_system_that_gives_no_answer_for_an_hour_lets_the_task_wait_however_often_the_worker_starts_anew(site, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr("rosetta.goals.goal.SILENT_S", 600.0)
    goal = Goal(site, tmp_path / "goal", look_s=600.0)
    for step in (lambda rig: rig.order("new", text="Add the numbers in IN.", system="SYSA"), resume):
        if site.z:
            site.z.logon = (503, 8, 99)
        else:
            site.zos.replies["PASS"] = "421 not now"
        began, goal.pages = run_service.time.passed, []
        state, page = goal.says(step)
        assert state == "paused" and "Nothing was learned from SYSA for 60 minutes, because its connector has no working connection to it." in page
        assert 3600 < run_service.time.passed - began < 4900
        assert len({found for one in goal.pages if (found := one.partition("Nothing was learned from SYSA since ")[2][:20])}) == 1, "the same hour for each"
    site.zos.replies.clear()
    if site.z:
        site.z.logon = None
    assert goal.says(step)[0] == "passed"
