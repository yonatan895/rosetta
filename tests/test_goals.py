"""Goals (docs/agent.md#goals, ADR-0029): from the order to tested programs, over the log, the loop, the gate and the pages. The model is a
script, so a test shows what holds whatever a model does, and not what a model can do."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable, Sequence
from itertools import pairwise
from pathlib import Path
from typing import Any

import httpx2
import pytest

from rosetta.agent.live_reads import LiveClients
from rosetta.agent.zowe_mcp import ZoweMCPError
from rosetta.config import Settings
from rosetta.goals import texts
from rosetta.goals.limits import Limits
from rosetta.goals.log import Log, Row, of
from rosetta.goals.loop import Reply, Stop
from rosetta.goals.model import WAITS_S, GoalModel, NoTools
from rosetta.goals.page import state_of
from rosetta.goals.reads import first_look
from tests.helpers_goals import (
    GOAL,
    OTHER,
    PROPOSAL,
    PROPOSES,
    RIGHT,
    RUN,
    SECOND,
    SECRET,
    WAY,
    WHOLE,
    WRONG,
    Rig,
    Script,
    Zowe,
    agree,
    call,
    line,
    new,
    said,
)

SMALL = {"look_s": 0.01, "clear_minutes": 0.001}


def answer(text: str) -> Callable[[Rig], object]:
    return lambda rig: rig.order("answer", text=text)


def tool_texts(rig: Rig) -> list[str]:
    return [body["content"] for body in of(rig.rows(), "message") if body["role"] == "tool"]


def test_a_goal_ends_in_programs_that_passed_every_agreed_test(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    rig = Rig(tmp_path, Script(*WAY))
    assert rig.play(new) == ["proposes"]
    assert not rig.stand.started(), "nothing runs before the yes"
    assert SECRET in said(rig.order("result")), "the user sees the held-back test before the yes"
    assert rig.play(agree) == ["passed"]
    page = rig.order("result")
    assert said(page).index("Not tested") < said(page).index("**Tested.**") and page["orders"] == []
    assert [file["name"] for file in page["task"]["files"]] == ["COUNT", "RUN"] and "NF {" in page["task"]["files"][0]["text"]
    sent = rig.model.sent
    assert all(later.startswith(earlier[:-1]) for earlier, later in pairwise(sent)), "every request repeats the one before"
    assert SECRET not in "".join(sent) and "blank lines" not in "".join(sent), "nothing of the held-back test is ever sent"
    assert "The held-back test failed" in sent[-1] and "A=2" in sent[-1], "but that it failed, and what a shown test gave"
    assert GOAL in rig.model.heard[0] and "Empty lines are left out" not in rig.model.heard[0], "the second writer hears the user alone"
    works = [body["work"] for body in of(rig.rows(), "job")]
    assert len(works) == len(set(works)) == len(rig.stand.started()) and not list(rig.stand.folder.iterdir()), "each work once, nothing left"
    for text in (SECRET, "Passage 1", "REPORT KEYS", "Count the lines"):
        assert text not in caplog.text
    assert "**Tested.**" in said(rig.order("stop")) and "8 of 60 test runs, 2 of 6 hand-ins" in said(rig.order("result")), "a late stop takes nothing back"
    rig.order("answer", text="Sort the keys.")
    assert "did not pass" not in said(rig.order("stop")), "these files did"


def test_when_only_a_held_back_test_fails_twice_the_user_says_who_is_wrong(tmp_path: Path) -> None:
    expects_too_much = SECOND.replace(f"|{SECRET} 2\n```", f"|{SECRET} 3\n```")
    rig = Rig(tmp_path, Script(*PROPOSES, line(WHOLE, RUN), line(text="Done."), line(text="I find nothing wrong."), line(text="Handed in again."),
                               second=[expects_too_much]))
    assert rig.play(new, agree) == ["proposes", "doubts"]
    found = rig.order("result")
    assert f"|{SECRET} 3" in said(found, "form") and "passed all" not in said(found)
    assert said(found).count(f'line 2 of OUT is "{SECRET} 2", and "{SECRET} 3" was agreed') == 1 and "is held back the program" not in said(found)
    assert SECRET not in "".join(rig.model.sent) and len([text for text in of(rig.rows(), "message") if "held-back test failed" in text["content"]]) == 1
    assert "at least one held-back test must stay" not in said(rig.order("agree", rig.proposed(), "Blank lines")), "here the last one may go"
    assert rig.play(lambda rig: None) == ["passed"]
    assert "You left these tests out when you agreed: blank lines." in said(rig.order("result"))


def test_a_run_needs_a_yes_to_the_newest_proposal(tmp_path: Path) -> None:
    trial = call("run_test", {"start": "COUNT", "input": "A 1\n"})
    other = {**PROPOSAL, "goal": f"{PROPOSAL['goal']} The keys are sorted."}
    rig = Rig(tmp_path, Script(line(trial), line(call("propose", PROPOSAL), WHOLE, RUN, trial), line(text="Proposed."),
                               line(call("propose", other), trial, call("run_test", {"test": "two keys"})), line(text="Changed."),
                               line(trial), line(text="Done.")))
    assert rig.play(new) == ["proposes"]
    first = rig.proposed()
    assert rig.play(agree) == ["proposes"] and rig.proposed() != first
    assert not rig.stand.started() and tool_texts(rig).count(texts.BEFORE_YES) == 4
    assert "was changed since" in said(rig.order("agree", first)) and "was changed" not in said(rig.order("result"))
    assert "To agree, write the line" in said(rig.order("answer", text="Yes, go ahead."))
    assert not of(rig.rows(), "question")[2:], "neither was a yes"
    assert rig.play(agree) == ["passed"] and len(rig.stand.started()) == 4


def test_passed_is_said_of_exactly_the_files_that_ran(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*PROPOSES, line(WHOLE, RUN), line(text="Done."), line(WRONG), line(text="Changed as you wished.")),
              Limits(hand_ins=1, **SMALL))
    assert rig.play(new, agree, answer("Write = between key and count.")) == ["proposes", "passed", "not_finished"]
    page = said(rig.order("result"))
    assert "They did not pass" in page and "not tested" in page and "**Tested.**" not in page


@pytest.mark.parametrize("after", range(3, 75, 9))
def test_a_killed_worker_goes_on_and_does_no_work_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: int) -> None:
    class Killed(BaseException):
        pass

    count = [0]

    class Dying(Log):
        def add(self, task: str, *rows: Any) -> None:
            if count[0] >= after:
                raise Killed
            super().add(task, *rows)
            count[0] += 1
            if count[0] == after and after % 2:  # after the row was written, or before the next one
                raise Killed

    async def until_killed(rig: Rig) -> None:
        async with rig.working():
            while count[0] < after and state_of(rig.rows() or [Row("task", {}, 0)]) == "works":
                await asyncio.sleep(0.002)

    first = Rig(tmp_path, Script(*WAY), log=Dying(str(tmp_path / "goals.db")))
    try:
        new(first)
        asyncio.run(until_killed(first))
        if state_of(first.rows()) == "proposes" and count[0] < after:
            agree(first)
            asyncio.run(until_killed(first))
    except Killed:
        pass
    first.log.close()
    second = Rig(tmp_path, Script(*WAY))
    if state_of(second.rows()) in ("works", "proposes"):
        second.play(lambda rig: None)
    if state_of(second.rows()) == "proposes":
        second.play(agree)
    works = [body["work"] for body in of(second.rows(), "job")]
    assert state_of(second.rows()) == "passed" and len(works) == len(set(works)) == len(second.stand.started()) == 8
    assert not list(second.stand.folder.iterdir()) and len(of(second.rows(), "proposal")) == 1


@pytest.mark.parametrize(("limits", "at_once", "made", "says"), [
    ({"calls": 5}, 3, 5, "calls are used up"),
    ({"tokens": 4000}, 1, 4, "tokens are used up"),
    ({"hours": 3.0}, 1, 4, "worked for 3 hours"),
    ({"source_calls": 2, "calls": 6}, 3, 2, "may ask manuals 2 times"),
])
def test_a_model_that_never_ends_is_ended_by_each_limit(tmp_path: Path, limits: dict[str, Any], at_once: int, made: int, says: str) -> None:
    hours = [0.0]

    class Slow(Script):
        async def ask(self, *asked: Any) -> Reply:
            hours[0] += 0.8
            return await super().ask(*asked)

    again = line(*[call("manuals_search", {"query": "x"})] * at_once, text="What I have.")
    rig = Rig(tmp_path, Slow(again), Limits(**{**SMALL, **limits}), log=Log(str(tmp_path / "goals.db"), clock=lambda: hours[0] * 3600))
    assert rig.play(new) == ["not_finished"]
    assert sum("Passage 1" in text for text in tool_texts(rig)) == made and says in rig.model.sent[-1] and not rig.model.may[-1]
    assert "What I have." in said(rig.order("result"))


def test_the_runs_of_the_last_check_are_kept_and_no_run_is_made_beyond_the_limit(tmp_path: Path) -> None:
    tries = [call("run_test", {"start": "COUNT", "input": f"{n}\n"}) for n in range(4)]
    rig = Rig(tmp_path, Script(*PROPOSES, line(RIGHT, RUN), line(*tries), line(text="Done."), line(text="Once more.")), Limits(jobs=5, **SMALL))
    assert rig.play(new, agree) == ["proposes", "not_finished"]
    assert len(rig.stand.started()) == 5 and tool_texts(rig).count(texts.KEPT.format(n=3)) == 2
    page = said(rig.order("result"))
    assert "not tested" in page and "5 of 5 test runs" in page and texts.USED_UP in page and "To go on with it" not in page


def test_a_full_window_goes_on_from_what_was_written_down(tmp_path: Path) -> None:
    lines = [*PROPOSES, line(WRONG, RUN), line(call("run_test", {"test": "two keys"}), size=9000), line(WHOLE), line(text="Done.")]

    class Counting(Script):
        def said(self, messages: Sequence[Any]) -> int:  # the new conversation begins where the old one ended
            return super().said(messages) + (5 if "MY NOTE" in messages[1]["content"] else 0)

    rig = Rig(tmp_path, Counting(*lines), Limits(window=10_000, **SMALL))
    assert rig.play(new, agree) == ["proposes", "passed"]
    start = of(rig.rows(), "start")[-1][1]["content"]
    assert GOAL in start and "print o[i] \"=\"" in start and "names of reports" in start and "the user agreed to it" in start
    assert "Held back from you: 1." in start and SECRET not in "".join(rig.model.sent)


def test_a_run_whose_place_had_a_fault_is_made_once_more_and_never_passes(tmp_path: Path) -> None:
    rig = Rig(tmp_path / "once", Script(*PROPOSES, line(WHOLE, RUN), line(text="Done.")))
    rig.stand.lose = 1
    assert rig.play(new, agree) == ["proposes", "passed"] and len(rig.stand.started()) == 4
    rig = Rig(tmp_path / "always", Script(*PROPOSES, line(WHOLE, RUN), line(text="Done.")))
    rig.stand.lose = 99
    assert rig.play(new, agree) == ["proposes", "not_finished"] and len(rig.stand.started()) == 4
    assert "two keys: not tested" in said(rig.order("result")) and "failed" not in tool_texts(rig)[-1]


def zos(text: Callable[[], str]) -> dict[str, Any]:
    """A worker that may also read data sets."""
    return {"clients": LiveClients(zowe=Zowe(text)), "catalogue": ("dataset_read",), "zowe_mcp_enabled": True,
            "zowe_mcp_security_product_decides": "datasets"}


def test_no_call_shows_the_model_a_held_back_test_or_its_run(tmp_path: Path) -> None:
    def everything() -> str:
        runs = [f"{run} ran as DEMO{run[-4:]}" for run in rig.stand.started()]
        return "\n".join(["REPORT KEYS", f"left by somebody: {SECRET} 1", *runs, "the end"])

    def run_id(shown: bool) -> str:
        return next(body["id"] for body in reversed(of(rig.rows(), "job")) if body["shown"] is shown)

    read = call("dataset_read", {"dataset": "SITE.NAMES"})
    rig = Rig(tmp_path, Script(*PROPOSES, line(RIGHT, RUN), line(text="Done."), line(read, call("run_test", {"test": "blank lines"})),
                               lambda: line(call("dataset_read", {"dataset": f"U.{run_id(False)}.IN"})), line(WHOLE), line(text="Done.")),
              **zos(everything))
    assert rig.play(new, agree) == ["proposes", "passed"]
    by_name, listed, refused = tool_texts(rig)[-4:-1]
    assert by_name == texts.NO_TEST.format(name="blank lines", names="two keys, all together")
    assert "the end" in listed and "2 lines are left out" in listed and listed.count(" ran as DEMO") == 2
    assert refused == texts.A_RUN and len(rig.sources.clients.zowe.asked) == 1  # type: ignore[union-attr]
    assert SECRET not in "".join(rig.model.sent)


def test_reads_are_made_with_the_groups_of_the_last_order(tmp_path: Path) -> None:
    read = call("dataset_read", {"dataset": "SITE.NAMES"})

    def after_the_groups_changed() -> dict[str, Any]:
        rig.order("result", groups=("audit",))
        return line(read)

    rig = Rig(tmp_path, Script(line(read), after_the_groups_changed, line(call("stop_here", {"why": "No right."})), line(text="I stop.")),
              **zos(lambda: "KEYS"))
    assert rig.play(new) == ["not_finished"]
    assert "KEYS" in tool_texts(rig)[0] and tool_texts(rig)[1] == texts.NO_RIGHT
    assert len(rig.sources.clients.zowe.asked) == 1 and "No right." in said(rig.order("result"))  # type: ignore[union-attr]


def test_a_gateway_that_starts_later_than_the_worker_is_asked_again(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(line(text="No.")), **zos(lambda: ""), tool_research_enabled=True, tool_research_tools="dataset_read",
              request_deadline_s=1200)
    offers = [(rig.sources.clients, ("dataset_read",)), (LiveClients(), ())]

    async def listed() -> tuple[LiveClients, tuple[str, ...]]:
        return offers.pop()
    rig.sources.catalogue, rig.sources.listed = (), listed
    rig.play(new, answer("And now?"), answer("And now?"))
    assert ["dataset_read" in sent for sent in rig.model.offered] == [False, True, True] and offers == []


def test_a_connector_that_is_silent_or_can_run_nothing_lets_the_task_wait_for_its_user(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(line(text="No.")), Limits(run_minutes=0.001, **SMALL))
    there, rig.client = rig.client, httpx2.AsyncClient(transport=httpx2.MockTransport(lambda _request: httpx2.Response(502)))
    assert rig.play(new) == ["paused"] and texts.NO_CONNECTOR.format(system="SYSA") in said(rig.order("result"))
    rig.client = httpx2.AsyncClient(transport=httpx2.MockTransport(lambda _request: httpx2.Response(200, json={"languages": [], "together": ""})))
    assert rig.play(answer("go on")) == ["paused"] and texts.NO_LANGUAGE.format(system="SYSA") in said(rig.order("result"))
    rig.client = there
    assert rig.play(answer("go on")) == ["not_finished"]


def test_a_log_that_cannot_be_written_ends_the_worker_instead_of_asking_the_model_again(tmp_path: Path) -> None:
    class Full(Log):
        def add(self, task: str, *rows: Any) -> None:
            if any(kind in ("used", "stopped") for kind, _ in rows):
                raise sqlite3.OperationalError("database or disk is full")
            super().add(task, *rows)

    rig = Rig(tmp_path, Script(line(text="No.")), log=Full(str(tmp_path / "goals.db")))

    async def ended() -> bool:
        new(rig)
        running = asyncio.create_task(rig.worker.run())
        await asyncio.wait([running], timeout=2)
        return running.done() or not running.cancel()
    assert asyncio.run(ended()) and len(rig.model.sent) == 1


def test_a_refused_logon_ends_the_task_and_is_not_tried_again(tmp_path: Path) -> None:
    def refused() -> str:
        raise ZoweMCPError("logon_failed", "")

    read = call("dataset_read", {"dataset": "SITE.NAMES"})
    rig = Rig(tmp_path / "read", Script(line(read)), **zos(refused))
    assert rig.play(new) == ["stopped"] and "refused the logon" in said(rig.order("result"))
    rig.play(answer("go on"))
    assert len(rig.sources.clients.zowe.asked) == 1  # type: ignore[union-attr]
    rig = Rig(tmp_path / "run", Script(*PROPOSES, line(WHOLE, RUN), line(text="Done.")))
    rig.play(new)
    rig.stand.refuse = {"code": "not_ready", "why": "logon", "final": True, "message": "the logon was refused"}
    assert rig.play(agree, answer("go on")) == ["stopped", "stopped"] and rig.stand.refused == 1
    assert "the logon was refused" in said(rig.order("result"))


def test_a_task_waits_when_its_user_stayed_away_or_lost_the_right_to_order(tmp_path: Path) -> None:
    hours = [0.0]
    rig = Rig(tmp_path, Script(*PROPOSES, line(WHOLE, RUN), line(text="Done.")), log=Log(str(tmp_path / "goals.db"), clock=lambda: hours[0] * 3600))
    rig.play(new)
    agree(rig)
    hours[0] = 25.0
    assert rig.play(lambda rig: None) == ["paused"] and "more than 24 hours old" in said(rig.order("result")) and not rig.stand.started()
    assert rig.play(answer("go on")) == ["passed"]
    rig = Rig(tmp_path / "groups", Script(*PROPOSES, line(WHOLE, RUN), line(text="Done.")))
    rig.play(new)
    agree(rig)
    rig.order("result", groups=("others",))
    assert rig.play(lambda rig: None) == ["paused"] and "may no longer have programs written for SYSA" in rig.rows()[-1].body["text"]
    assert not rig.stand.started()


def test_who_sees_a_task_and_who_may_change_it(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(line(call("dataset_read", {"dataset": "SITE.NAMES"})), *PROPOSES), **zos(lambda: "KEYS"))
    rig.play(new)
    code = rig.proposed()

    def seen(owner: str, *groups: str) -> str:
        return said(rig.order("result", owner=owner, groups=groups))
    assert "What will be built" in seen(OTHER, "ops") and rig.order("result", owner=OTHER)["orders"] == []
    assert "read all that it read: the manuals, z/OS SYSA." in seen(OTHER, "audit") and "What will be built" not in seen(OTHER, "audit")
    assert rig.order("list", owner=OTHER, groups=("audit",), system="SYSA")["tasks"][0]["about"] == ""
    assert "There is no task" in seen(OTHER, "others") and rig.order("list", owner=OTHER, groups=("others",), system="SYSA")["tasks"] == []
    before = len(rig.rows())
    for action, text in (("agree", ""), ("answer", "Do it otherwise."), ("stop", ""), ("delete", "")):
        found = said(rig.order(action, code if action == "agree" else "", text, owner=OTHER))
        assert "Nothing was done" in found
    assert len(rig.rows()) == before and rig.order("list", owner=OTHER, system="SYSA")["tasks"][0]["state"] == "proposes"
    assert "stopped on request" in said(rig.order("stop", groups=())) and "is deleted" in said(rig.order("delete", groups=()))
    assert rig.log.all("task") == []


def test_the_same_goal_again_is_the_same_task_and_open_ones_are_counted(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*PROPOSES), Limits(open_of_a_user=2, **SMALL))
    first = rig.order("new", text=GOAL, system="SYSA")["task"]["code"]
    assert rig.order("new", text=GOAL, system="SYSA")["task"]["code"] == first
    assert rig.order("new", text="Another.", system="SYSA")["task"]["code"] != first
    assert "2 tasks of yours have not ended" in said(rig.order("new", text="A third.", system="SYSA"))
    assert "You may give goals for: SYSA" in said(rig.order("new", text=GOAL, system="SYSB"))
    assert [one["about"] for one in rig.order("mine")["tasks"]] == ["Another.", GOAL[:57].rstrip() + "..."]
    rig.model.silent_since = 60.0
    assert "gives no answer since 1970-01-01 00:01 UTC" in said(rig.order("result", first))


def test_tidying_deletes_what_runs_left_but_not_a_run_that_is_waited_for(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*PROPOSES))
    rig.play(new)
    waits = {"id": "J1AT0001", "mark": "0" * 16, "work": "c9", "shown": True, "test": "two keys", "run": {}}
    rig.log.add(rig.task, ("job", waits), ("question", {"role": "user", "content": "go on"}))
    for run in ("J1AT0001", "J1AT0002"):
        (rig.stand.folder / run).mkdir()
        (rig.stand.folder / run / "run.json").touch()
    assert asyncio.run(rig.worker._delete_left()) == 0
    assert [one.name for one in rig.stand.folder.iterdir()] == ["J1AT0001"]
    rig.order("stop")
    assert asyncio.run(rig.worker._delete_left()) == 0 and not list(rig.stand.folder.iterdir())


def test_every_call_gets_an_answer_that_says_what_was_wrong(tmp_path: Path) -> None:
    broken = {"id": "x", "type": "function", "function": {"name": "ask_user", "arguments": "{\"question"}}
    rig = Rig(tmp_path, Script(line(broken, call("submit", {}), call("write_file", {"name": "A", "text": "B"})), line(WHOLE, cut=True), line(),
                               line(call("ask_user", {"question": "Which?"})), line(text="I wait.")))
    assert rig.play(new) == ["asks"]
    wrong, unknown, no_file = tool_texts(rig)[:3]
    assert wrong.startswith("The arguments were not one JSON object") and 'no tool "submit"' in unknown and "nothing is proposed yet" in no_file
    assert [text in rig.model.sent[-1] for text in (texts.CUT, texts.EMPTY)] == [True, True]
    assert rig.order("result")["task"]["question"] == "Which?"


def test_done_without_a_file_is_not_done(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*PROPOSES, line(text="Done.")))
    assert rig.play(new, agree) == ["proposes", "not_finished"] and not rig.stand.started()
    assert [body["content"] for body in of(rig.rows(), "message") if body["role"] == "user"] == [
        texts.NOT_FINISHED.format(fault="COUNT, RUN are not written yet")] * (Limits().hand_ins - 1)


def test_a_question_to_the_user_holds_no_other_task_up(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(line(call("ask_user", {"question": "Which?"})), line(text="I wait.")))
    assert rig.play(new) == ["asks"]
    asks = rig.task
    rig.worker.model = Script(*WAY)
    assert rig.play(lambda rig: rig.order("new", text=f"{GOAL} Now.", system="SYSA"), agree) == ["proposes", "passed"]
    assert rig.task != asks and state_of(rig.log.rows(asks)) == "asks"


def test_the_first_look_brings_the_names_and_the_passages_that_fit_the_goal(tmp_path: Path) -> None:
    goal = "List the procedures of the proclib."
    site = {"systems": {"SYSA": {}}, "roles": {"proclib": {"purpose": "procedures", "libraries": ["SITE.PROCLIB"]}}}
    rig = Rig(tmp_path, Script(line(text="No.")), **zos(lambda: ""), tool_research_site_map=json.dumps(site))
    rig.play(lambda rig: rig.order("new", text=goal, system="SYSA"))
    first = json.loads(rig.model.sent[0])[1]["content"]
    assert first.startswith(f"The user's goal for SYSA:\n{goal}") and "SITE.PROCLIB" in first and "Passage 1 on reports." in first
    assert [body["what"] for body in of(rig.rows(), "read")] == [goal]
    assert asyncio.run(first_look(rig.sources, (), goal)) == ("", ""), "a user without a group reads nothing"


def test_a_failed_run_brings_once_what_the_manuals_say_of_its_message(tmp_path: Path) -> None:
    fails, runs = call("write_file", {"name": "RUN", "text": "echo IEC141I 013-18 >&2\nexit 12\n"}), call("run_test", {"test": "all together"})
    rig = Rig(tmp_path, Script(*PROPOSES, line(WHOLE, fails), line(runs, runs), line(RUN), line(text="Done.")))
    assert rig.play(new, agree) == ["proposes", "passed"]
    assert ["IEC141I means that a record is missing." in text for text in tool_texts(rig)[-3:]] == [True, False, False]


def test_a_file_is_stored_in_the_form_of_its_language_and_the_system_says_what_it_cannot_run(tmp_path: Path) -> None:
    three = {**PROPOSAL, "files": [*PROPOSAL["files"], {"name": "LONG", "language": "hlasm", "does": "nothing"}]}
    text = f"LONG     CSECT\n         BR    14{' ' * 20}this comment runs past the column in which a statement ends\n         END"
    rig = Rig(tmp_path, Script(line(call("propose", three)), line(text="Proposed."), line(WHOLE, RUN, call("write_file", {"name": "LONG", "text": text})),
                               line(call("run_test", {"test": "two keys"})), line(text="Done.")))
    assert rig.play(new, agree) == ["proposes", "not_finished"]
    told, ran = tool_texts(rig)[-2:]
    assert "Its form was put right before it was stored: " in told and "cannot run" not in told and "LONG was not run." in ran
    assert max(map(len, of(rig.rows(), "file")[-1]["text"].split("\n"))) < 72


def test_nothing_is_proposed_without_a_held_back_test_and_the_users_own_is_one(tmp_path: Path) -> None:
    rig = Rig(tmp_path / "none", Script(*PROPOSES, second=[f"I cannot write {SECRET}."]))
    assert rig.play(new) == ["not_finished"] and tool_texts(rig)[1] == texts.NO_SECOND.format(start="RUN")
    own = f"{GOAL}\n```\ntests:\ntest mine, held back\ninput:\n|{SECRET} 1\noutput:\n|REPORT KEYS\n|{SECRET} 1\n```"
    rig = Rig(tmp_path / "own", Script(*PROPOSES, line(WHOLE, RUN), line(text="Done.")))
    assert rig.play(lambda rig: rig.order("new", text=own, system="SYSA"), agree) == ["proposes", "passed"]
    assert rig.model.heard == [] and SECRET not in "".join(rig.model.sent) and "The user also holds one test back" in rig.model.sent[0]
    assert "so no test may stand in it" in said(rig.order("new", text=own.replace("tests:\n", ""), system="SYSA")) and rig.task == ""


# The model server

TOOL = {"type": "function", "function": {"name": "t", "description": "", "parameters": {}}}


def stream(*deltas: dict[str, Any], finish: str = "stop") -> httpx2.Response:
    chunks = [{"choices": [{"delta": delta}]} for delta in deltas] + [
        {"choices": [{"delta": {}, "finish_reason": finish}]}, {"choices": [], "usage": {
            "prompt_tokens": 9, "completion_tokens": 3, "prompt_tokens_details": {"cached_tokens": 8}}}]
    return httpx2.Response(200, text="".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + ": a comment\n\ndata: [DONE]\n\n")


def a_call(word: str = "ok") -> httpx2.Response:
    parts = [{"index": 0, "id": "z", "function": {"name": "echo", "arguments": ""}}, {"index": 0, "function": {"arguments": f'{{"word":"{word}"}}'}}]
    return stream({"reasoning_content": "hm"}, *({"tool_calls": [part]} for part in parts), finish="tool_calls")


def served(*replies: httpx2.Response | Exception) -> tuple[GoalModel, list[dict[str, Any]], list[float]]:
    bodies: list[dict[str, Any]] = []
    waits: list[float] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        found = replies[len(bodies) - 1]
        if isinstance(found, Exception):
            raise found
        return found

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    settings = Settings(_env_file=None, llm_base_url="http://model/v1", llm_api_key="k", llm_model_reasoning="m")
    return GoalModel(settings, httpx2.AsyncClient(transport=httpx2.MockTransport(reply)), sleep), bodies, waits


def test_the_model_is_asked_until_it_answers_and_a_refused_request_waits_for_a_person() -> None:
    broken = httpx2.Response(200, text='data: {"choices": [{"delta": {"content": "half"}}]}\n\n')
    model, bodies, waits = served(httpx2.Response(429), httpx2.ConnectError("no"), broken, httpx2.Response(503), a_call(), httpx2.Response(400))
    asked = [{"role": "user", "content": "go"}]
    reply = asyncio.run(model.ask(asked, [TOOL], True))
    assert reply == Reply({"content": "", "reasoning_content": "hm", "tool_calls": [
        {"id": "call_0", "type": "function", "function": {"name": "echo", "arguments": '{"word":"ok"}'}}]}, False, 9, 8, 3)
    assert waits == list(WAITS_S[:4]) and bodies[0]["tools"] == [TOOL] and bodies[0]["tool_choice"] == "auto"
    with pytest.raises(Stop) as stop:
        asyncio.run(model.ask(asked, [TOOL], False))
    assert not stop.value.final and "code 400" in stop.value.text and bodies[-1]["tools"] == [TOOL] and bodies[-1]["tool_choice"] == "none"


def test_no_goal_is_taken_from_a_model_server_without_tool_calls(tmp_path: Path) -> None:
    good, bodies, _ = served(a_call(), stream({"content": "ok"}))
    asyncio.run(good.check())
    assert [one["role"] for one in bodies[1]["messages"]] == ["user", "assistant", "tool"] and bodies[1]["messages"][1]["reasoning_content"] == "hm"
    for replies in ((stream({"content": "echo(ok)"}),), (a_call(), httpx2.Response(400))):
        with pytest.raises(NoTools):
            asyncio.run(served(*replies)[0].check())

    class Without(Script):
        async def check(self) -> None:
            raise NoTools(texts.NO_TOOLS)

    rig = Rig(tmp_path, Without(line()))
    asyncio.run(rig.worker.run())
    assert said(rig.order("new", text=GOAL, system="SYSA")) == texts.NO_TOOLS and rig.log.all("task") == []
