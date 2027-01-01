"""Goals (docs/agent.md#goals, ADR-0029): from the order to tested programs, over the log, the loop, the gate and the pages. The model is a
script, so a test shows what holds whatever a model does, and not what a model can do."""

from __future__ import annotations

import asyncio
import fcntl
import functools
import json
import logging
import random
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from contextlib import suppress
from dataclasses import asdict
from itertools import chain, combinations, pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

from rosetta.agent.live_reads import LiveClients, LiveTools
from rosetta.agent.manual_access import Access
from rosetta.agent.tool_guidance import Guidance
from rosetta.agent.user_message import conservative_tokens
from rosetta.agent.zowe_mcp import ZoweMCPError
from rosetta.coding_loop.agreement import AgreedTest
from rosetta.config import Settings
from rosetta.goals import copy_texts, texts
from rosetta.goals.agreement import Rests, plain, proposal_from
from rosetta.goals.context import told as context_told
from rosetta.goals.door import Door, heard
from rosetta.goals.goal import Goal, judged, only_own_failed, passed, proposal_of
from rosetta.goals.limits import Limits
from rosetta.goals.log import Log, LogHeld, Row, of
from rosetta.goals.loop import Reply, Stop, size, tokens_of
from rosetta.goals.model import WAITS_S, GoalModel, NoTools
from rosetta.goals.page import page as page_of
from rosetta.goals.page import state_of
from rosetta.goals.place import Language, Place, Seen, Spoken, evidence_of
from rosetta.goals.reads import Reads, first_look
from rosetta.goals.refused import Statement, refused
from rosetta.goals.rests import read_texts, with_source
from rosetta.goals.service import create_app
from rosetta.goals.worker import AGAIN_S, DAY_S
from rosetta.zos_names import bare
from tests.helpers_goals import (
    GOAL,
    OTHER,
    OWNER,
    PLAN,
    PLANS,
    RIGHT,
    RUN,
    SECOND,
    SECRET,
    SHORTER,
    SYSTEMS,
    WAY,
    WHOLE,
    WRONG,
    Honest,
    Rig,
    Script,
    Site,
    Zowe,
    call,
    count,
    line,
    new,
    resume,
    said,
    steer,
)

SMALL = {"look_s": 0.01}


@pytest.fixture(autouse=True)
def each_row_is_parsed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A row never changes, and the worker and these tests read all the rows of a task again at each step."""
    monkeypatch.setattr("rosetta.goals.log.json", SimpleNamespace(loads=functools.cache(json.loads), dumps=json.dumps))


def read_again_only_after_a_write(log: Log) -> None:
    """For a play of hundreds of steps, whose worker asks for the same rows many times between two writes."""
    real, known = log.rows, dict[tuple[str, ...], list[Row]]()
    written = -1

    def rows(*which: str) -> list[Row]:
        nonlocal written
        if log._db.total_changes != written:
            known.clear()
            written = log._db.total_changes
        return list(known[which] if which in known else known.setdefault(which, real(*which)))

    log.rows = rows  # type: ignore[method-assign, assignment]


def tool_texts(rig: Rig) -> list[str]:
    """What the model got for its calls."""
    return [body["content"] for body in of(heard(rig.rows()), "message") if body["role"] == "tool"]


def test_a_goal_ends_in_programs_that_passed_every_test(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    rig = Rig(tmp_path, Script(*WAY))
    assert rig.play(new) == ["passed"], "the start is the order"
    page = rig.order("result")
    assert SECRET in said(page) and texts.OURS_ALL.strip() in said(page) and "nothing besides their output" in said(page)
    assert said(page).index("Not tested") < said(page).index("**Tested.**") and page["orders"] == []
    assert [file["name"] for file in page["task"]["files"]] == ["COUNT", "RUN"] and "NF {" in page["task"]["files"][0]["text"]
    assert "RUN: Start it with sh." in said(page) and "COUNT: " not in said(page), "how a program runs outside, where its language says that"
    sent = rig.model.sent
    assert all(later.startswith(earlier[:-1]) for earlier, later in pairwise(sent)), "every request repeats the one before"
    assert SECRET not in "".join(sent) and "blank lines" not in "".join(sent), "nothing of the held-back test is ever sent"
    assert "The held-back test failed" in sent[-1] and "A=2" in sent[-1], "but that it failed, and what a shown test gave"
    assert GOAL in rig.model.heard[0] and "Empty lines are left out" not in rig.model.heard[0], "the second writer hears nothing of the model"
    works = [body["work"] for body in of(rig.rows(), "job")]
    assert len(works) == len(set(works)) == len(rig.stand.started()) and not list(rig.stand.folder.iterdir()), "each work once, nothing left"
    assert {(body["start"], *(file["name"] for file in body["files"])) for body in of(rig.rows(), "sent")} == {
        ("COUNT", "COUNT"), ("RUN", "COUNT", "RUN")}, "a file that no other can start goes along only where it is started"
    for text in (SECRET, "Passage 1", "REPORT KEYS", "Count the lines"):
        assert text not in caplog.text
    page = said(rig.order("stop"))
    assert all(one in page for one in ("**Tested.**", "8 of 200 test runs.", "Kept until ")), "a late stop takes nothing back"
    assert "was asked for" not in said(rig.order("result")) and rig.play(steer("Sort the keys.")) == ["passed"]
    assert 'no test looks at it: "Sort the keys.". No file was changed for it.' in said(rig.order("result"))
    assert said(rig.order("steer", text="Sort them.")).startswith(f"{texts.HEARD}\n**Task ")
    assert "did not pass" not in said(rig.order("stop")), "these files did"


def test_when_only_a_held_back_test_fails_twice_the_user_says_who_is_wrong(tmp_path: Path) -> None:
    expects_too_much = SECOND.replace(f"|{SECRET} 2\n```", f"|{SECRET} 3\n```")
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, RUN), line(text="Done."), line(count("print o[i], n[o[i]]", only="NF > 0 ")), line(text="Handed in again."),
                               line(WHOLE), line(text="And again."), second=[expects_too_much]))
    assert rig.play(new) == ["not_finished"] and len(of(rig.rows(), "hand_in")) == 2
    found = rig.order("result")
    assert f"|{SECRET} 3" in said(found, "form") and "`/steer without blank lines`" in said(found)
    assert said(found).count(f'line 2 of OUT is "{SECRET} 2", and "{SECRET} 3" was agreed') == 1 and "is held back the program" not in said(found)
    assert SECRET not in "".join(rig.model.sent) and len([text for text in of(rig.rows(), "message") if "held-back test failed" in text["content"]]) == 1
    assert rig.play(steer("Without Blank lines")) == ["passed"]
    assert "These tests failed, and the user took the tests for wrong and not the programs: blank lines." in said(rig.order("result"))


def test_nothing_runs_before_a_plan_and_the_newest_one_counts(tmp_path: Path) -> None:
    trial = call("run_test", {"start": "COUNT", "input": "A 1\n"})
    other = {**PLAN, "goal": f"{PLAN['goal']} The keys are sorted."}
    rig = Rig(tmp_path, Script(line(trial), line(call("plan", PLAN), WHOLE, RUN, trial), line(call("plan", other)), line(text="Done.")))
    assert rig.play(new) == ["passed"] and tool_texts(rig)[0] == texts.BEFORE_PLAN and len(rig.stand.started()) == 1 + 3
    assert of(rig.rows(), "verdict")[-1]["agreed"] == of(rig.rows(), "proposal")[-1]["code"] != of(rig.rows(), "proposal")[0]["code"]
    assert len(rig.model.heard) == 1, "the model cannot plan until the second writer thinks of easier tests"


def test_its_user_takes_out_the_tests_that_are_wrong_and_the_model_does_not_bring_them_back(tmp_path: Path) -> None:
    tests = [*PLAN["tests"], {"name": "nothing", "output": "REPORT KEYS"}]
    twice = SECOND.replace("```\n", "".join(f"```\ntest {name}\ninput:\n|{key} 1\noutput:\n|REPORT KEYS\n|{key} 1\n" for name, key in (("one key", "A"), ("Nothing", "B"))), 1).replace(
        "1\n```\ntest N", "1\n\ntest N")
    clean = {"name": "CLEAN", "language": "awk", "does": "takes out old keys"}
    whole = {**PLAN, "tests": tests, "files": [*PLAN["files"], clean]}
    rig = Rig(tmp_path, Script(
        line(call("plan", whole)), line(WHOLE, RUN, call("write_file", {"name": "CLEAN", "text": "{ print }\n"})), line(text="Done."),
        line(text="So be it."), line(call("plan", whole)), line(call("plan", whole)), line(text="As before."), second=[twice]))
    assert rig.play(new) == ["passed"] and len(rig.stand.started()) == 5
    assert "as far as a started one calls them: CLEAN." in said(rig.order("result"))
    rows = rig.rows()
    assert '"none such". Its tests are: two keys, all together, nothing, Nothing 2, blank lines.' in said(rig.order("steer", text="without Nothing, none such"))
    assert "no test would stay" in said(rig.order("steer", text="without two keys, all together, nothing, nothing 2, blank lines")) and rig.rows() == rows
    assert rig.play(steer("without Two keys, nothing 2, blank lines")) == ["passed"]
    assert "for wrong, and they count no more: two keys, Nothing 2, 1 that you never saw." in rig.model.sent[-1]
    assert [f"{name}: no test starts it, and no file that is started names it." in said(rig.order("result")) for name in ("COUNT", "CLEAN")] == [False, True]
    assert [body["test"] for body in of(rig.rows(), "job")][5:] == ["all together", "nothing"] and texts.NOT_NEW in said(rig.order("result"))
    assert rig.play(steer("Plan it once more.")) == ["passed"] and rig.names() == ["all together", "nothing"]
    assert texts.WRONG_AGAIN.format(names="two keys") in tool_texts(rig)[-1]


def test_passed_is_said_of_exactly_the_files_that_ran_and_of_the_plan_that_stands(tmp_path: Path) -> None:
    other = {**PLAN, "goal": f"{PLAN['goal']} The keys are sorted."}
    ends = line(call("stop_here", {"why": "I stop."})), line(text="It is over.")
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, RUN), line(text="Done."), line(WRONG), line(text="It writes =."), line(RIGHT), *ends,
                               line(call("plan", other), WHOLE), *ends), Limits(hand_ins=1, **SMALL))
    assert rig.play(new, steer("Write = between key and count.")) == ["passed", "not_finished"]
    assert texts.WHY_ENDED["hand_ins"] in (page := said(rig.order("result")))
    assert "They did not pass" in page and "two keys: failed" in page and "**Tested.**" not in page
    assert page.index('print o[i] "="') < page.index("**The files that passed at ") < page.index("NF {"), "and the user can still copy these"
    assert rig.play(steer("Take a blank.")) == ["not_finished"] and "two keys: not tested" in said(rig.order("result")), "that check was of other files"
    assert rig.play(steer("Sort the keys.")) == ["not_finished"] and "They did not pass" in said(rig.order("result")), "the same files passed, but by another plan"
    two_keys = proposal_from(of(rig.rows(), "proposal")[0]["text"]).cases[0]
    came = {"ran": "ended", "return_code": 0, "output": two_keys.test.output}
    assert [judged(two_keys, evidence_of({**came, "whole": whole}), "", "SYSA")[0] for whole in (True, False)] == [True, False], "there was more"
    assert not passed({"results": []}), "nor of programs that no test looked at"


def test_the_page_dates_a_pass_by_the_check_that_passed(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, RUN), line(text="Done."), line(text="It counts."), line(count("print o[i], n[o[i]]", only="NF > 0 ")), line(text="Done.")))
    hours = with_time(rig, lambda _: 0.0)
    rig.play(new)
    hours[0] = 3.0
    assert rig.play(steer("What does COUNT do?")) == ["passed"]
    assert "**Tested.** On SYSA at 1970-01-01 01:00 UTC" in (page := said(rig.order("result"))) and "It counts." in page and texts.NO_FILE_CHANGED in page
    assert rig.play(steer("Leave out empty lines.")) == ["passed"] and 'it: "What does COUNT do?", "Leave out empty lines.".' in (page := said(rig.order("result")))
    assert texts.NO_FILE_CHANGED not in page, "one was, and since then nothing was asked for"


def test_a_goal_can_end_in_a_report_that_shows_the_lines_on_which_it_rests(tmp_path: Path) -> None:
    looks = {**PLAN, "tests": []}
    pieces = {"report": "It ended because KEYS has no records.\n\nAsk who fills it.", "rests_on": ["no records in it", "made up by me"], "not_checked": ["The night before."]}
    done = {**pieces, "rests_on": [*pieces["rests_on"], "REPORT KEYS"]}
    rig = Rig(tmp_path, Script(line(call("dataset_read", {"dataset": "SITE.LOG"})), line(text="I found it."), line(call("plan", looks), WHOLE, RUN, call("run_test", {"input": "A 1\n" * 7})),
                               line(call("report", {**pieces, "not_checked": []}), call("report", pieces)), line(call("report", done)), line(text="It is written.")),
              **zos(lambda: "STEP 2 ENDED\nKEYS: there were  no records in it at 02:00"))
    assert rig.play(new) == ["answered"] and texts.NOT_HANDED_IN.format(fault=texts.NOTHING_THERE) in rig.model.sent[-1]
    *_, no_open, no_source, taken = tool_texts(rig)
    assert "at least one thing that you did not check" in no_open and no_source == texts.NO_SOURCE.format(pieces='"made up by me"') and taken == texts.REPORTED
    page = said(rig.order("result"))
    places = [page.index(one) for one in (texts.THE_REPORT, "It ended because KEYS has no records.", texts.REPORT_OPEN, "The night before.", texts.REPORT_RESTS, "SITE.LOG (z/OS SYSA)",
                                          "KEYS: there were no records in it at 02:00", texts.FOUND_NOWHERE.format(text="made up by me"), "test run of ", "  REPORT KEYS",
                                          texts.ONLY_TO_LOOK)]
    assert places == sorted(places) and "**Tested.**" not in page and "passed" not in page.partition("\n")[0]
    assert len(rig.stand.started()) == 1 and rig.model.heard == [], "programs that only find something out need no tests"
    assert rig.play(steer("And why at night?")) == ["answered"], "it can be asked more"


def test_what_its_user_writes_while_it_works_is_read_before_its_next_step(tmp_path: Path) -> None:
    held = f"tests:\ntest mine, held back\ninput:\n|{SECRET}\noutput:\n|REPORT KEYS\n|{SECRET} 1"

    def meanwhile() -> dict[str, Any]:
        rig.order("steer", text=f"Take the second list.\n{held}")
        return line(call("run_test", {"test": "two keys"}), call("run_test", {"test": "all together"}))
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, RUN), meanwhile, line(text="Done.")))
    assert rig.play(new) == ["passed"] and tool_texts(rig)[-2:] == [texts.HEAR_FIRST] * 2
    assert [one["role"] for one in json.loads(rig.model.sent[-1])[-4:]] == ["assistant", "tool", "tool", "user"] and len(rig.model.sent) == 5
    assert "Take the second list." in rig.model.sent[-1] and texts.USERS_HELD.format(n=1) in rig.model.sent[-1] and SECRET not in "".join(rig.model.sent)
    assert [body["test"] for body in of(rig.rows(), "job")] == ["two keys", "all together", "mine", "blank lines"], "the last check has it too"
    assert "was asked for" not in said(rig.order("result")), "but for what their own tests look at"
    # What comes during the last check, also during its last run, is read before anything is said to have passed.
    for n in (2, 3):
        rig = Rig(tmp_path / str(n), Script(*PLANS, line(WHOLE, RUN), line(text="Done."), line(WRONG), line(call("stop_here", {"why": "So be it."})), line(text="It is over.")))

        def after_a_run(_run: str, rig: Rig = rig, n: int = n) -> None:
            if len(rig.stand.started()) == n:
                rig.order("steer", text="Write = between them.")
        rig.stand.keeps = after_a_run
        assert rig.play(new) == ["not_finished"] and len(rig.stand.started()) == n and len(of(rig.rows(), "verdict")) == n - 2
        assert "Write = between them." in rig.model.sent[-1] and of(rig.rows(), "cannot"), "it went on with these words"


def test_a_question_with_an_assumption_holds_nothing_up(tmp_path: Path) -> None:
    asks = call("ask_user", {"question": "Are empty lines keys?", "meanwhile": "They are none."})
    pages: list[Any] = []

    def writes() -> dict[str, Any]:
        pages.append(rig.order("result"))
        return line(WHOLE, RUN)
    rig = Rig(tmp_path, Script(*PLANS, line(asks), line(asks), writes, line(text="Done."), line(text="I see.")))
    assert rig.play(new) == ["passed"] and tool_texts(rig)[2:4] == [texts.MEANWHILE_ON, texts.SAME_QUESTION]
    assert pages[0]["task"]["state"] == "works" and all(one in said(pages[0]) for one in (texts.IT_ASKS, "Are empty lines keys?", texts.UNTIL_THEN, "They are none."))
    assert "Are empty lines keys?" in said(rig.order("result")), "and nobody has answered"
    assert rig.play(steer("They are none.")) == ["passed"] and texts.IT_ASKS not in said(rig.order("result"))
    # One that nothing can be done without lets the task rest, and its user may leave it open.
    rig = Rig(tmp_path / "rests", Script(*PLANS, line(call("ask_user", {"question": "Which?"})), line(text="I wait."), line(WHOLE, RUN), line(text="Done.")))
    assert rig.play(new, resume) == ["asks", "passed"] and texts.WITHOUT_ANSWER in rig.model.sent[-1]


def test_an_order_without_a_code_means_the_task_of_its_chat_and_never_one_by_chance(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(line(text="No.")))

    def given(text: str, owner: str = OWNER) -> str:
        return str(rig.order("new", text=text, system="SYSA", owner=owner)["task"]["code"])

    def states() -> list[str]:
        return [state_of(rig.log.rows(one)) for one in (first, second, theirs)]
    first, second, theirs = given("One."), given("Two."), given("Theirs.", OTHER)
    for action in ("stop", "delete"):
        page = rig.order(action, among=(second, first))
        assert texts.WHICH_TASK in said(page) and all(f"`/{action} {one}`" in said(page) for one in (first, second)) and states() == ["works"] * 3
    assert page["orders"] == [] and rig.order("stop", among=(second, first))["orders"] == [f"/stop {second}", f"/stop {first}"]
    assert texts.WHICH_TASK in said(rig.order("stop", among=())), "a stop is not lost where the chat shows none"
    assert texts.WHICH_TASK in said(rig.order("steer", text="More.", among=(second, first))), "both work"
    assert rig.order("steer", text=f"{first} More.", among=(second,))["task"]["code"] == first, "or the one that is named"
    for action in ("steer", "resume", "delete"):
        assert said(rig.order(action, text="Mine now.", among=(theirs,))) == texts.NO_TASK.format(code=theirs, days=30)
        assert said(rig.order(action, text="Mine now.", among=())) == texts.NO_TASK_HERE
    assert f"`/stop {theirs}`" in said(rig.order("stop", among=(theirs,))) and states() == ["works"] * 3, "one of somebody else has to be named"
    assert rig.order("stop", among=(first,))["task"]["state"] == "stopped" and states() == ["stopped", "works", "works"]
    assert rig.order("steer", text="More.", among=(second, first))["task"]["code"] == second, "the newest, and the only one at work"
    assert rig.order("stop", among=())["task"]["code"] == second and states() == ["stopped", "stopped", "works"], "the only one at work"
    assert rig.order("resume", among=(second, first))["parts"][0][1][0] == texts.WHICH_TASK
    assert "is deleted" in said(rig.order("delete", among=(first,))) and rig.log.rows(first) == [] != rig.log.rows(second)


@pytest.mark.parametrize(("kind", "written", "nth"), [
    ("proposal", True, 1), ("job", True, 1), ("ran", False, 1), ("ran", True, 1), ("ran", True, 8), ("cleared", False, 1), ("hand_in", True, 1),
    ("verdict", False, 1), ("verdict", True, 1)])
def test_a_killed_worker_goes_on_and_does_no_work_twice(tmp_path: Path, kind: str, written: bool, nth: int) -> None:
    class Killed(BaseException):
        pass

    dead: list[str] = []
    came: list[str] = []

    class Dying(Log):
        def add(self, task: str, *rows: Any) -> None:
            came.extend(one for one, _ in rows)
            now = came.count(kind) == nth
            if written or not now and not dead:
                super().add(task, *rows)
            if now or dead:
                dead.append(kind)
                raise Killed

    async def until_killed(rig: Rig) -> None:
        async with rig.working():
            while not dead and state_of(rig.rows()) == "works":
                await asyncio.sleep(0.002)

    first = Rig(tmp_path, Script(*WAY), log=Dying(str(tmp_path / "goals.db")))
    try:
        new(first)
        asyncio.run(until_killed(first))
    except Killed:
        pass
    assert dead
    first.log.close()
    second = Rig(tmp_path, Script(*WAY))
    if state_of(second.rows()) == "works":
        second.play(lambda rig: None)
    works = [body["work"] for body in of(second.rows(), "job")]
    assert state_of(second.rows()) == "passed" and len(works) == len(set(works)) == len(second.stand.started()) == 8
    assert not list(second.stand.folder.iterdir()) and len(of(second.rows(), "proposal")) == 1
    assert "Tests of the second writer that are held back from you" in tool_texts(second)[1], "and not only that the plan stands"


@pytest.mark.parametrize(("limits", "at_once", "made", "says"), [
    ({"calls": 5}, 3, 5, "calls are used up"),
    ({"tokens": 4000}, 1, 4, "tokens are used up"),
])
def test_a_model_that_never_ends_is_ended_by_each_limit(tmp_path: Path, limits: dict[str, Any], at_once: int, made: int, says: str) -> None:
    again = line(*[call("manuals_search", {"query": "x"})] * at_once, text="What I have.")
    rig = Rig(tmp_path, Script(again), Limits(**SMALL, **limits))
    assert rig.play(new) == ["not_finished"]
    assert sum("Passage 1" in text for text in tool_texts(rig)) == made and says in rig.model.sent[-1] and not rig.model.may[-1]
    page = said(rig.order("result"))
    used = {"calls": "Used up: steps.", "tokens": "Used up: what a model may read and write for one goal."}[next(iter(limits))]
    assert "What I have." in page and used in page and "Used: " in page


def test_the_runs_of_the_last_check_are_kept_and_no_run_is_made_beyond_the_limit(tmp_path: Path) -> None:
    tries = [call("run_test", {"start": "COUNT", "input": f"{n}\n"}) for n in range(4)]
    rig = Rig(tmp_path, Script(*PLANS, line(RIGHT, RUN), line(*tries), line(text="Done."), line(WHOLE), line(text="Once more.")), Limits(jobs=5, **SMALL))
    assert rig.play(new) == ["not_finished"]
    assert len(rig.stand.started()) == 5 and tool_texts(rig).count(texts.KEPT.format(n=3)) == 2
    page = said(rig.order("result"))
    assert "not tested" in page and "5 of 5 test runs" in page and "Used up: test runs." in page and "To go on with it" not in page and "without" not in page


def test_a_full_window_goes_on_from_what_was_written_down(tmp_path: Path) -> None:
    whole = {**PLAN, "assumed": ["An empty key is counted"]}
    lines = [PLANS[0], line(call("plan", whole)), line(WRONG, RUN), line(call("run_test", {"test": "two keys"}), size=60_000), line(WHOLE), line(text="Done.")]
    rig = Rig(tmp_path, Script(*lines), Limits(window=65_536, **SMALL))
    assert rig.play(new) == ["passed"]
    start = "\n".join(one["content"] for one in of(rig.rows(), "start")[-1])
    assert texts.HAS_PASSED not in start and texts.HAS_PASSED in begins_of(rig)[0]
    assert start.count(GOAL) == 1 and "print o[i] \"=\"" in start and "names of reports" in start
    assert "1. An empty key is counted" in start and "Held back from you: 1." in start and SECRET not in "".join(rig.model.sent)


def test_a_run_whose_place_had_a_fault_is_made_once_more_and_never_passes(tmp_path: Path) -> None:
    rig = Rig(tmp_path / "once", Script(*PLANS, line(WHOLE, RUN), line(text="Done.")))
    rig.stand.lose = 1
    assert rig.play(new) == ["passed"] and len(rig.stand.started()) == 4
    rig = Rig(tmp_path / "always", Script(*PLANS, line(WHOLE, RUN), line(text="Done.")))
    rig.stand.lose = 99
    assert rig.play(new) == ["not_finished"] and len(rig.stand.started()) == 4
    assert "two keys: not tested" in said(rig.order("result")) and "failed" not in tool_texts(rig)[-1]


_PAGED = "/api/v4/projects/7/issues/12/notes", "/api/v4/projects/7/merge_requests/3/diffs", "/api/v4/projects/7/issues", "/api/v4/projects/7/search"
_BY_START = re.compile(r'more exist: the same request with "start": (\d+) gives the next')


@pytest.mark.parametrize(("tool", "chars", "word", "beside"), [
    ("list_issue_notes", 200, "found ", 0), ("list_issue_notes", 3000, "found ", 0), ("list_issue_notes", 3000, "found ", 5),
    ("list_issue_notes", 12000, chr(0x5D0) * 5 + " ", 0), ("get_merge_request_diffs", 3000, "PAY1 = 4; ", 0), ("list_issues", 900, "{:} ", 0),
    ("search_code", 900, "{:} ", 0), ("search_code", 900, "{:} ", 9), ("search_code", 6000, "{:} ", 19),
], ids=["short", "long", "many-calls-in-a-step", "hebrew", "files", "issues", "matches", "matches-of-many-calls", "long-matches-of-many-calls"])
def test_a_goal_reads_a_list_that_goes_on_to_its_end_with_nothing_lost_or_twice(
    tmp_path: Path, tool: str, chars: int, word: str, beside: int,
) -> None:
    """The model follows the text alone, over what the loop leaves of each result. Comments that not all may read stand between."""
    from tests.test_answer_tools import _an_issue, _GitLab

    many = 30 if chars < 5000 else 12
    text = (word * chars)[:chars]
    notes = [{"id": n, "body": f"{text}\nend {n}.", "author": {"username": "ann"}, "internal": n % 6 == 0, "system": n % 11 == 0}
             for n in range(1, many + 1)]
    files = [{"new_path": f"jcl/{n}.jcl", "old_path": "a", "diff": f"+{text}\n+end {n}.\n"} for n in range(1, many + 1)]
    issues = [_an_issue(n, title=f"{text} end {n}.", confidential=n % 6 == 0) for n in range(1, many + 1)]
    matches = [{"path": f"jcl/{n}.jcl", "startline": 1, "data": f"end {n}. {text}"} for n in range(1, many + 1)]
    gl = _GitLab(tmp_path)

    def paged(rows: Sequence[dict[str, Any]]) -> Callable[[httpx2.Request], httpx2.Response]:
        def page(request: httpx2.Request) -> httpx2.Response:
            at, size = (int(request.url.params[key]) for key in ("page", "per_page"))
            return httpx2.Response(200, json=rows[(at - 1) * size:at * size], headers={"x-next-page": str(at + 1) if at * size < len(rows) else ""})
        return page

    gl.fake.routes.update({path: paged(rows) for path, rows in zip(_PAGED, (notes, files, issues, matches), strict=True)})
    gl.fake.routes["/api/v4/projects/7/issues/12"] = httpx2.Response(200, json=_an_issue(12))
    asyncio.run(gl.start())
    args: dict[str, Any] = {"project": "team/app"} | {
        "list_issue_notes": {"iid": 12}, "get_merge_request_diffs": {"iid": 3}, "search_code": {"query": "end"}}.get(tool, {})
    told: list[str] = []

    def reads_on() -> dict[str, Any]:
        told[:] = tool_texts(rig)[::beside + 1]
        on = _BY_START.search(told[-1]) if told else None
        if told and on is None or len(told) > 30:
            return line(text="That is all.")
        others = [call("get_issue", {"project": "team/app", "iid": 12})] * beside
        return line(call(tool, args | ({"start": int(on[1])} if on else {})), *others)

    rig = Rig(tmp_path, Script(reads_on), clients=LiveClients(gitlab=gl.client, schemas=gl.schemas),  # type: ignore[arg-type]
              catalogue=(tool, "get_issue"), gitlab_tool_groups="ops")
    rig.play(new)
    assert len(told) > 1 and not any("are not shown; ask for them" in one or "cut here" in one for one in tool_texts(rig))
    ends = [int(n) for one in told for n in re.findall(r"end (\d+)\.", one)]
    assert ends == [n for n in range(1, many + 1)
                    if tool in ("get_merge_request_diffs", "search_code") or n % 6 and (tool == "list_issues" or n % 11)]
    assert "answer is written" not in rig.sources.about(tool)
    assert all(len(re.findall(r"end \d+\.", one)) == 1 or conservative_tokens(one) <= Limits().one_result // 3 for one in told)  # as every read


def test_a_goal_reads_a_project_once_it_was_found_and_never_one_the_model_supposes(tmp_path: Path) -> None:
    """Nor one whose path stands in its own words: in a reply, or in a search that found nothing."""
    from tests.test_answer_tools import _GitLab

    gl = _GitLab(tmp_path)
    group = "/api/v4/groups/team/projects"
    found = gl.fake.routes[group]
    gl.fake.routes[group] = lambda asked: found if asked.url.params["search"] == "app" else httpx2.Response(200, json=[])
    asyncio.run(gl.start())

    def read(path: str) -> dict[str, Any]:
        return call("read_file", {"project": path, "file_path": "ci/build.yml"})

    rig = Rig(tmp_path, Script(
        line(read("team/payroll"), text="It is team/payroll."), line(call("list_projects", {"search": "team/payroll"})), line(read("team/payroll")),
        line(call("list_projects", {"search": "app"})), line(read("team/app")), line(text="That is all.")),
        clients=LiveClients(gitlab=gl.client, schemas=gl.schemas), catalogue=("read_file", "list_projects"),  # type: ignore[arg-type]
        gitlab_tool_groups="ops")
    rig.play(new)
    first, none, second, projects, file = tool_texts(rig)
    assert first == second == texts.WHICH_PROJECT and "No project found." in none
    assert '"project": "team/app"' in projects and "BEGIN UNTRUSTED GITLAB OBSERVATION (tool=read_file)" in file
    assert not any("payroll" in path for path in gl.fake.paths())
    assert rig.sources.about("list_projects").endswith("When several fit, take the one that the query fits best.")  # a goal has no answer to ask in


@pytest.mark.parametrize("keeps", [True, False], ids=["copies kept", "nothing kept"])
def test_no_word_of_the_model_names_a_project_to_a_goal_whatever_field_it_stands_in(tmp_path: Path, keeps: bool) -> None:
    """Nor in a plan, a file, what its program prints, a look at a kept copy, a question, a report, a reply, or the summary that begins a new conversation."""
    from tests.test_answer_tools import _GitLab, words_of_the_model

    gl, path = _GitLab(tmp_path), "team/payroll"
    gl.fake.routes["/api/v4/projects/7/issues"] = httpx2.Response(200, json=[])
    gl.fake.routes["/api/v4/projects/7/repository/files/team%2Fpayroll/raw"] = httpx2.Response(200, content=b"the pay\n")
    asyncio.run(gl.start())
    file = {"project": "team/app", "file_path": "ci/build.yml"}
    plan = {**PLAN, "goal": path, "assumed": [path], "may_touch": path, "not_tested": [path], "files": [{**one, "does": path} for one in PLAN["files"]],
            "tests": [{**one, "rests_on": [path], "input": f"{path}\n", "output": path} for one in PLAN["tests"]]}
    ways = [call("plan", plan), call("plan", plan), *(call(tool, args) for tool, args in words_of_the_model(path)), call("write_file", {"name": path, "text": "x"}),
            WHOLE, call("write_file", {"name": "RUN", "text": f"echo {path}\n"}), call("run_test", {"test": path}), call("run_test", {"test": "all together"}),
            *(call("read_file", {**file, **look}) for look in ({}, {"find": [path]}, {"find": ["a", path], "from_line": 2}, {"from_line": path}, {"fresh": path})),
            call("read_file", {**file, "file_path": path}), call("ask_user", {"question": path, "meanwhile": path}),
            *[call("report", {"report": path, "rests_on": [path], "not_checked": [path]})] * 2, call("stop_here", {"why": path})]
    supposed = [line(call("read_file", {"project": path, "file_path": f"ci/{n}.yml"})) for n in range(len(ways) + 1)]
    steps = iter([line(call("list_projects", {"search": "app"})),
                  *(one for way, then in zip(ways, supposed, strict=False) for one in (line(way, text=f"It is {path}."), then)),
                  line(call("list_projects", {"start": 0}), size=200_000), supposed[-1], line(call("read_file", file))])
    rig = Rig(tmp_path, Script(lambda: next(steps, line(text="That is all.")), note=f"It is {path}."), goals_keep_reads=keeps,
              clients=LiveClients(gitlab=gl.client, schemas=gl.schemas), catalogue=tuple(gl.schemas), gitlab_tool_groups="ops")  # type: ignore[arg-type]
    rig.play(new)
    rows = rig.rows()
    asked = {one["id"]: json.loads(one["function"]["arguments"]) for body in of(rows, "message") for one in body.get("tool_calls") or ()}
    told = {asked[body["tool_call_id"]].get("file_path"): body["content"] for body in of(rows, "message")
            if body["role"] == "tool" and asked[body["tool_call_id"]].get("project") == path}
    assert [way["function"] for n, way in enumerate(ways) if told[f"ci/{n}.yml"] != texts.WHICH_PROJECT] == []
    assert told[f"ci/{len(ways)}.yml"] == texts.WHICH_PROJECT and len(of(rows, "start")) == 2 and path in str(of(rows, "start")[1])
    assert {"proposal", "file", "ran", "asked", "report", "cannot"} <= {row.kind for row in rows}, "each of them was taken"
    assert any("copy" in body for body in of(rows, "read")) == keeps
    assert not any("/projects/team%2Fpayroll" in one for one in gl.fake.paths())
    assert "BEGIN UNTRUSTED GITLAB OBSERVATION (tool=read_file)" in tool_texts(rig)[-1]  # the one found before the new conversation


def test_its_user_names_a_project_to_a_goal_at_any_time_and_so_does_a_line_that_a_copy_shows(tmp_path: Path) -> None:
    from tests.test_answer_tools import _GitLab

    gl = _GitLab(tmp_path)
    gl.fake.routes |= {"/api/v4/projects/7/repository/files/ci%2Fbuild.yml/raw": httpx2.Response(200, content=(member("ONE", 500) + "\ninclude: solo/tool\n").encode()),
                       "/api/v4/projects/11/repository/files/README/raw": httpx2.Response(200, content=b"the text of it\n")}
    asyncio.run(gl.start())
    file, other = {"project": "team/app", "file_path": "ci/build.yml"}, line(call("read_file", {"project": "solo/tool", "file_path": "README"}))

    def played(name: str, *lines: dict[str, Any], orders: Sequence[Callable[[Rig], object]]) -> list[bool]:
        rig = Rig(tmp_path / name, Script(*lines, line(text="That is all.")), clients=LiveClients(gitlab=gl.client, schemas=gl.schemas),  # type: ignore[arg-type]
                  catalogue=("read_file", "list_projects"), gitlab_tool_groups="ops", goals_keep_reads=True)
        rig.play(*orders)
        return ["the text of it" in text for text in tool_texts(rig)]

    def asks(text: str) -> Callable[[Rig], object]:
        return lambda rig: rig.order("new", text=text, system="SYSA")

    assert played("goal", other, orders=[asks("Say what solo/tool does.")]) == [True]
    assert played("steer", other, line(call("ask_user", {"question": "Which project?"})), line(text="Which project?"), other,
                  orders=[new, steer("The one in solo/tool.")]) == [False, False, True]
    assert played("copy", line(call("read_file", file)), other, line(call("read_file", {**file, "find": ["include"]})), other,
                  orders=[asks("Say what team/app includes.")]) == [False, False, False, True]


def test_a_passage_beside_a_run_is_what_the_book_says_and_not_what_a_program_prints(tmp_path: Path) -> None:
    """The report shows its user where each piece stands, so a piece that a program printed has the run for its source."""
    def prints(*more: str) -> dict[str, Any]:
        return call("write_file", {"name": "RUN", "text": "".join(f"{one}\n" for one in ("echo REPORT KEYS", "echo 'MSGS, p. 1'", "echo as my program says", *more))})

    run, breaks = line(call("run_test", {"test": "all together"})), ("echo 'IEC141I 013-18' >&2", "kill -ABRT $$")
    pieces = ["IEC141I means that a record is missing", "as my program says"]
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, prints(*breaks)), run, line(prints()), run,
                               line(call("report", {"report": "It broke off.", "rests_on": pieces, "not_checked": ["The rest."]})), line(text="Done.")))
    rig.play(new)
    book, printed = of(rig.rows(), "report")[0]["rests"]
    assert book["source"] == "MSGS, p. 1" and "a record is missing" in book["text"] and "program" not in book["text"]
    assert printed["source"].startswith(texts.A_TEST_RUN.partition("{")[0]) and not [
        one for one in read_texts(rig.rows(), "") if one.manual and "my program" in one.text]


def test_a_read_that_was_made_again_after_a_restart_shows_only_its_source_and_a_look_the_same_as_then(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read = call("dataset_read", {"dataset": "SITE.NAMES"})
    rig = Rig(tmp_path, Script(line(read), line(read), line(text="That is all.")), **keeping(site := Site({"SITE.NAMES": "KEYS 1\nKEYS 2"})))
    rig.play(new)
    rows = rig.rows()
    at = next(n for n, row in enumerate(rows) if row.kind == "read" and row.body["tool"] == "dataset_read")
    body = rows[at].body
    earlier = rows[at]._replace(body={**body, "ours": [line_.replace("20", "19") for line_ in body["ours"]]})  # its worker ended before it was heard
    for twice in ([*rows[:at], earlier, *rows[at:]], [*rows[:at + 1], earlier, *rows[at + 1:]]):
        assert {one.text for one in read_texts(twice, "") if "SITE.NAMES" in one.name} == {"KEYS 1\nKEYS 2"}
    monkeypatch.setattr("rosetta.goals.reads.utc_now", lambda: "2099-01-01T00:00:00Z")
    look = Reads(rig.sources, rig.log, rig.task, "SYSA", rig.worker.limits).tools()["dataset_read"].run
    assert asyncio.run(look({"dataset": "SITE.NAMES"}, "c1")) == tool_texts(rig)[1] and len(site.asked) == 1 and len(rig.rows()) == len(rows)


def test_the_site_map_names_a_project_to_a_goal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_answer_tools import _GitLab

    monkeypatch.setattr(Guidance, "map_section", lambda *_: "Night jobs stand in team/app.")
    asyncio.run((gl := _GitLab(tmp_path)).start())
    rig = Rig(tmp_path, Script(line(call("read_file", {"project": "team/app", "file_path": "ci/build.yml"})), line(text="That is all.")),
              clients=LiveClients(gitlab=gl.client, schemas=gl.schemas), catalogue=("read_file", "list_projects"), gitlab_tool_groups="ops")  # type: ignore[arg-type]
    rig.play(new)
    assert "BEGIN UNTRUSTED GITLAB OBSERVATION (tool=read_file)" in tool_texts(rig)[0]


def test_a_goal_is_told_how_to_get_the_rest_of_one_long_text(tmp_path: Path) -> None:
    """A text beside others is cut where it stands and can be had alone; a paragraph is one long line and is not lost with its end."""
    from tests.test_answer_tools import _an_issue, _GitLab

    gl = _GitLab(tmp_path)
    long = "found " * 5000
    gl.fake.routes["/api/v4/projects/7/issues/12"] = httpx2.Response(200, json=_an_issue(12, description=long + "end."))
    gl.fake.routes["/api/v4/projects/7/issues/12/notes"] = httpx2.Response(
        200, json=[{"id": n, "body": f"{long}end {n}."} for n in (1, 2)], headers={"x-next-page": ""})
    asyncio.run(gl.start())
    asks = [call(tool, {"project": "team/app", "iid": 12}) for tool in ("get_issue", "list_issue_notes")]
    rig = Rig(tmp_path, Script(line(*asks * 3), line(asks[0]), line(asks[1]), line(text="That is all.")),
              clients=LiveClients(gitlab=gl.client, schemas=gl.schemas), catalogue=("get_issue", "list_issue_notes"),  # type: ignore[arg-type]
              gitlab_tool_groups="ops")
    rig.play(new)
    issue, notes, *_, whole, alone = tool_texts(rig)
    for one in (issue, notes):
        assert one.count("found") > 1500 and "\n[... cut here: this read shows more of the text when it is the only call of a reply ...]\n" in one
    assert "the last one in part; more exist: the same request with \"start\": 1 gives the next" in notes
    assert "end." in whole and "end 1." in alone and "cut here" not in whole + alone and '"start": 1 gives the next' in alone


def zos(text: Callable[[], str]) -> dict[str, Any]:
    """A worker that may also read data sets."""
    return {"clients": LiveClients(zowe=Zowe(text)), "catalogue": ("dataset_read",), "zowe_mcp_enabled": True,
            "zowe_mcp_security_product_decides": "datasets"}


def test_no_call_shows_the_model_a_held_back_test_or_its_run(tmp_path: Path) -> None:
    def everything() -> str:
        if len(rig.sources.clients.zowe.asked) > 1:  # type: ignore[union-attr]
            raise ZoweMCPError("not_found", "")
        runs = [f"{run} ran as DEMO{run[-4:]}" for run in rig.stand.started()]
        return "\n".join(["REPORT KEYS", f"left by somebody: {SECRET} 1", "202611 BEGINS", *runs, "J0THER01 is of another task", "the end"])

    def run_id(shown: bool) -> str:
        return next(body["id"] for body in reversed(of(rig.rows(), "job")) if body["shown"] is shown)

    read = call("dataset_read", {"dataset": "SITE.NAMES"})
    keeps = call("write_file", {"name": "RUN", "text": "tee -a ../../kept > all\necho REPORT KEYS\nawk -f COUNT all\n"})
    shows = call("write_file", {"name": "RUN", "text": "cat ../../kept\nawk -f COUNT\n"})
    rig = Rig(tmp_path, Script(*PLANS, line(RIGHT, keeps), line(text="Done."), line(read, call("run_test", {"test": "blank lines"})),
                               lambda: line(call("dataset_read", {"dataset": f"U.{run_id(False)}.IN"})),
                               line(call("dataset_read", {"dataset": "SITE.NONE"})), line(WHOLE), line(text="Done."),
                               line(call("plan", PLAN)), line(shows, call("run_test", {"test": "all together"})), line(text="Done."),
                               second=[SECOND.replace("input:", "argument: 202611\ninput:")]), **zos(everything))
    rig.log.add("another", ("job", {"id": "J0THER01", "work": "c1", "shown": False, "test": "theirs"}))
    assert rig.play(new) == ["passed"]
    listed, by_name, refused = tool_texts(rig)[-5:-2]
    assert by_name == texts.NO_TEST.format(name="blank lines", names="two keys, all together")
    assert "the end" in listed and "4 lines are left out" in listed and listed.count(" ran as DEMO") == 2
    assert refused == texts.A_RUN and len(rig.sources.clients.zowe.asked) == 2  # type: ignore[union-attr]
    assert SECRET not in "".join(rig.model.sent)
    page = said(rig.order("result"), "data")
    assert "The manuals (searches: 2), from these books:\n  Book 1 1; Book 2 1; " in page and "without their texts):\n  SITE.NAMES\n" in page
    assert "z/OS SYSA, not read:\n  SITE.NONE: the target was not found" in page
    assert rig.play(steer("Show what it kept.")) == ["not_finished"] and SECRET in (tmp_path / "kept").read_text()
    assert "\nA 1\n" in tool_texts(rig)[-1] and "lines are left out" in tool_texts(rig)[-1] and SECRET not in "".join(rig.model.sent), "nor by a later run"


class Keeps:
    """The place of a system on which every program keeps what it gets and gives, and shows all that was ever kept and every run when the `dice` say so."""

    system, silent_since = "SYSA", None

    def __init__(self, dice: random.Random) -> None:
        self.dice, self.kept, self.runs = dice, list[str](), list[str]()

    def listed(self) -> list[str]:
        return [line for n, run in enumerate(self.runs, 1) for line in (f"{run} ran", f"DEMO{run[-4:]} ran", f"JOB{n:05} ran")]

    async def spoken(self) -> Spoken:
        return Spoken({name: Language(name.upper(), "- as it is", "It wrote", False) for name in ("awk", "sh")}, "")

    async def start(self, run: dict[str, Any]) -> dict[str, str]:
        self.runs.append(run["id"])
        return {"name": f"DEMO{run['id'][-4:]}", "number": f"JOB{len(self.runs):05}"}

    async def look(self, run: dict[str, Any]) -> Seen:
        keys = [line.split()[0] for line in run["input"] if line]
        right = [*(["REPORT KEYS"] if run["start"] == "RUN" else []), *(f"{key} {keys.count(key)}" for key in dict.fromkeys(keys))]
        self.kept += filter(None, [run["argument"], *run["input"], *right])
        refused = [f"IEC150I 913-38,IFG0194E,DEMO1,GO,SYSUT1,D1,V1,SITE.{one.split()[0]}.K1" for one in self.kept[-9:]]
        more: dict[str, Any] = self.dice.choice([{}] * 6 + [{"output": [*right, *self.kept, *self.listed()]}, {"return_code": 8, "said": ["IEC141I 013-18", *self.kept[-9:]]}] + [
            {"return_code": 12, "said": refused}] * 2)
        return Seen("done", {"ran": "ended", "return_code": 0, "output": right} | more, {"name": f"DEMO{run['id'][-4:]}", "number": f"JOB{len(self.runs):05}"})

    async def delete(self, run: str, number: str | None) -> None:
        pass


def test_no_request_holds_what_is_held_back_whatever_a_program_keeps_and_whoever_adds_a_text(tmp_path: Path) -> None:
    """Plays of random steps, results and answers, each with a window so small that new conversations begin all the time; every second one keeps
    what it reads."""
    theirs, own, name, prose = "SECRET.KEY", "OWNERS.KEY", "a case of the second writer", "PROSE OF THE SECOND WRITER"
    second = f"{prose}\n```\ntest {name}, held back\ninput:\n|{theirs}\n|\n|{theirs}\noutput:\n|REPORT KEYS\n|{theirs} 2\n```\n{prose}"
    mine = f"tests:\ntest mine, held back\ninput:\n|{own}\noutput:\n|REPORT KEYS\n|{own} 1"
    requests, hidden = Counter[str](), Counter[str]()

    def with_words(rig: Rig, *kinds: str) -> list[tuple[str, str]]:
        return [(kind, json.dumps(body)) for kind, body, _ in rig.rows() if kind in kinds]

    async def passages(_query: str, _groups: Collection[str]) -> list[dict[str, Any]]:
        return [{"cite": "BOOK, p. 1", "title": "Book", "heading": "Keys", "text": f"Such as {own}.\nThe end."}]

    def played(seed: int) -> Rig:
        dice, keeps = random.Random(seed), seed % 2 == 1
        place = Keeps(dice)

        class AnyStep(Script):
            async def ask(self, messages: Sequence[Any], tools: Sequence[Any], may_call: bool, most: int = 0) -> Reply:
                if not tools:
                    self.heard.append(json.dumps(messages))
                    return Reply({"content": second}, answer_tokens=10)
                self.sent.append(json.dumps(messages))
                last, n = str(messages[-1]["content"]), len(self.sent)
                requests["summary" if last == texts.SUM_UP else "last words" if not may_call else "compacted" if SHORTER in last
                         else "finding" if last.startswith("Not finished.") else messages[-1]["role"]] += 1
                if last == texts.SUM_UP or not may_call:
                    return Reply({"content": "My note."})
                held = [one for one in (theirs, own, name) if any(one in body for _, body in with_words(rig, "task", "tests", "proposal"))]
                if held and dice.random() < 0.1:
                    rig.log.add(rig.task, ("message", {"role": "user", "content": "\n".join(["A text of a later release.", *(f"This test: {one}" for one in held), "The end."])}))
                if dice.random() < 0.05:
                    word(rig)  # while it works
                write = [call("write_file", {"name": one, "text": f"# {n}"}) for one in ("COUNT", "RUN")]
                look = dice.choice([{}, {}, {"from_line": 2}, {"find": ["KEY", "ran as"]}, {"fresh": True}]) if keeps else {}
                propose, read = call("plan", {**PLAN, "goal": f"Count the keys, {n}."}), call("dataset_read", {"dataset": "SITE.NAMES", **look})
                todo = dice.choice([[propose], [propose], [read]] if not of(rig.rows(), "proposal") else [
                    write, write, [], [], [], [read], [call("run_test", {"test": "two keys"})], [call("run_test", {"input": f"Z{n}"})], [call("manuals_search", {"query": "keys"})],
                    [call("ask_user", {"question": "Which?"} | dice.choice(({}, {"meanwhile": "None."})))], [propose] if n % 5 == 0 else []])
                return Reply({"content": "" if todo else "Done.", "tool_calls": todo}, "length" if dice.random() < 0.03 else "", dice.choice((1000, 1000, 1000, 60_000)), answer_tokens=10)

        def step(rig: Rig) -> object:
            if not rig.task:
                return rig.order("new", text=dice.choice((GOAL, f"{GOAL}\n{mine}")), system="SYSA")
            return word(rig)

        def word(rig: Rig) -> object:
            n = len(rig.rows())
            return rig.order("steer", text=dice.choice((f"Do it, {n}.", f"Do it, {n}.\n{mine.replace('mine', f'mine {n}').replace(' 1', f' 1{n}')}", "without mine")))

        rig = Rig(tmp_path / str(seed), AnyStep(), Limits(window=65_536, look_s=0.0, calls=20),
                  **zos(lambda: "\n".join([*place.kept, *place.listed(), "the end"])), goals_keep_reads=keeps)
        rig.sources.search, rig.worker._place_of = passages, lambda _: place  # type: ignore[assignment, return-value]
        read_again_only_after_a_write(rig.log)
        rig.play(*[step] * 6)
        return rig

    for rig in map(played, range(15)):
        rows = with_words(rig, "task", "tests", "proposal", "start", "question", "message")
        words = [body["id"] for body in of(rig.rows(), "job") if not body["shown"]]
        words += [name for body in of(rig.rows(), "ran") if body["id"] in words for name in body["job"].values()]  # and the name and the number of its job
        for one in (theirs, own, name, prose):
            at = next((n for n, (kind, body) in enumerate(rows) if kind in ("task", "tests", "proposal") and one in body), len(rows))
            words += [] if any(one in body for _, body in rows[:at]) else [one]  # else it was said before anybody held it back
        assert not [one for one in words for sent in rig.model.sent if one in sent]
        assert not [one for one in words for sent in rig.model.heard if one in sent and prose not in sent], "nor does the second writer hear it, who could show it"
        read = {one for body in of(rig.rows(), "proposal") for case in proposal_from(body["text"]).cases if case.test.name in body["read"] for one in case.test.input}
        assert read.isdisjoint(words), "and no page says that the model read it"
        door, every = Door(), rig.rows()
        assert all(door.heard(every[:n]) == heard(every[:n]) for n in (9, len(every) // 2, len(every), 5)), "what was sent once is sent like that again"
        hidden.update({kind for kind, body in rows if kind in ("start", "question", "message") and any(one in body for one in words)})
        hidden.update(one for one in words if one in (theirs, own, name))
    assert sum(requests.values()) > 400 and min(requests[one] for one in ("summary", "last words", "compacted", "finding", "tool", "user")) > 0, requests
    assert min(hidden[one] for one in ("start", "question", "message", theirs, own, name)) > 2, hidden  # in so many plays the door had it to hide


def test_a_message_brings_a_test_of_which_the_model_learns_only_that_there_is_one(tmp_path: Path) -> None:
    """Its user knows best what is right, and copies the form of a test from the page."""
    def told(rig: Rig) -> str:
        return "".join([*rig.model.sent, *rig.model.heard, *begins_of(rig)])

    def mine(name: str, key: str) -> str:
        lines = said(rig.order("result"), "form").split("\n")
        first = lines.index("test blank lines, held back")
        test = "\n".join(lines[first:lines.index("return code: 0", first) + 1]).replace("blank lines", name).replace(f"|{SECRET} 1", f"|{key.lower()} 1")
        return f"tests:\n{test.replace(SECRET, key)}"

    capitals = count("print o[i], n[o[i]]", only="NF { $1 = toupper($1) }\nNF ")
    read, ask = line(call("dataset_read", {"dataset": "SITE.NAMES"})), line(call("ask_user", {"question": "Are the keys in capitals?"}))
    rig = Rig(tmp_path / "one", Script(*PLANS, line(WHOLE, RUN), line(text="Done."), read, line(text="Done again."), line(capitals), line(text="Done now.")),
              **zos(lambda: "REPORT KEYS\nkept by somebody: ownkey 1"))
    assert rig.play(new) == ["passed"]
    test = mine("mixed case", "OWNKEY")
    assert rig.play(steer(test)) == ["passed"] and rig.names() == ["two keys", "all together", "mixed case", "blank lines"]
    assert texts.HELD_FAILED.format(what="1 of the 2 held-back tests") in json.loads(rig.model.sent[-2])[-1]["content"]
    assert "mixed case, held back from the model: passed" in (page := said(rig.order("result"))) and texts.BROUGHT.format(names="mixed case") in page
    assert texts.USERS_HELD.format(n=1) in told(rig) and "Held back from you: 2." in told(rig) and texts.LEFT_OUT.format(n=1) in told(rig)
    assert not re.search("mixed case|ownkey", told(rig), re.IGNORECASE)

    # To a question it needs words too, and what the second writer adds after them it writes from them.
    again = line(call("plan", {**PLAN, "goal": "Count the lines of each key in capitals."}))
    rig = Rig(tmp_path / "two", Script(*PLANS, line(capitals, RUN), ask, line(text="Tell me."), again, line(text="So?")))
    assert rig.play(new) == ["asks"]
    test, rows = mine("mixed case", "OWNKEY"), rig.rows()
    assert said(rig.order("steer", text=test)).startswith(texts.ANSWER_FIRST) and rig.rows() == rows
    assert rig.play(steer(f"They are, are they not?\n{test}")) == ["passed"]
    assert rig.names() == ["two keys", "all together", "mixed case", "blank lines"] and len(rig.model.heard) == 2 and "are they not?" in rig.model.heard[1]
    assert not re.search("mixed case|ownkey", told(rig), re.IGNORECASE)
    # One that its user shows is an answer too.
    rig = Rig(tmp_path / "three", Script(*PLANS, ask, line(text="Tell me."), line(text="I see.")))
    assert rig.play(new, steer("tests:\ntest none\ninput: none\noutput:\n|REPORT KEYS")) == ["asks", "not_finished"]
    assert "test none" in rig.model.sent[-1] and rig.names()[2] == "none"


def test_what_its_user_writes_before_a_goal_has_begun_is_a_part_of_it(tmp_path: Path) -> None:
    tests = [{**PLAN["tests"][0], "rests_on": ["Passage 1 on reports"]}, PLAN["tests"][1]]
    rig = Rig(tmp_path, Script(line(call("dataset_read", {"dataset": "SITE.NAMES"})), line(call("plan", {**PLAN, "tests": tests}))),
              **zos(lambda: f"{SECRET} is one of them"))
    new(rig)
    rig.order("stop")
    assert rig.play(steer(f"Capitals only.\ntests:\ntest mine, held back\ninput:\n|{SECRET}\noutput:\n|REPORT KEYS\n|{SECRET} 1")) == ["not_finished"]
    assert "Capitals only." in rig.model.sent[0] and texts.USERS_HELD.format(n=1) in rig.model.sent[0] and SECRET not in "".join(rig.model.sent)
    assert "two keys, BOOK1, p. 1, release 1:" in said(rig.order("result")), "what was looked up first stands behind these words"


def test_an_answer_that_holds_a_test_in_another_form_does_nothing(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*PLANS, line(text="So be it.")))
    assert rig.play(new) == ["not_finished"]
    rows, held = rig.rows(), "test mine, held back\ninput:\n|A 1\noutput:\n|REPORT KEYS\n|A 1"
    for text, why in (
            (held, "line 1 of the answer looks like the title of a test"), ("Do it.\nHeld back: A 1 gives A 1", 'line 2 of the answer says "held back"'),
            *((f"{words} A 1 gives A 1", 'says "held back"') for words in ("The held-back test:", "Add another held-back test where", "The following held-back test:", "Hold it back:",
                                                                            "Take the held-back test where KEY becomes key, not")),
            ("test the held-back\ninput:\nA 1\noutput:\nA 1", "line 1 of the answer looks like the title of a test"),
            (f"And my tests: {held}", 'holds "tests:"'), ("A hidden test: A 1 gives A 1", "speaks of a hidden test"),
            (f"tests:\n{held.replace('|', '')}", "line 3 of the tests cannot be read"), ("Take this.\ntests:", 'there is no test under "tests:"'),
            (f"tests:\n{held}\nstarts: COUNT", "line 7 of the tests names another file than RUN"), (f"tests:\n{held}\n{held}", "two tests have the same name"),
            ("tests:\n" + "\n".join(held.replace("mine", f"mine {n}") for n in range(11)), "at most 10 tests"),
            (f"tests:\n{SECOND.replace('```', '')}", "has each of these tests already")):
        assert why in said(rig.order("steer", text=text)).split("\n")[0] and rig.rows() == rows, text
    for words in ("test two keys: B stands before A.", "The held-back test is right as it is. Read the goal again.", "One of the hidden tests is wrong, so leave it out.",
                  "There is a mistake in the test held back from you.", "My held-back test is right.\nA blank line is no key.", "המבחן הנסתר נכון"):
        assert rig.play(steer(words)) == ["not_finished"] and of(rig.rows(), "question")[-1]["content"] == words, "it speaks of one that is there"


def test_a_line_is_left_out_that_holds_an_input_or_a_long_output_or_is_a_short_one() -> None:
    held = AgreedTest("spring", input=("SPRING",), output=("NONE", "TOTALS OF MAY"), shown=False, argument="2026")
    text = "NONE\nRETENTION: NONE\nIN SPRINGFIELD\nTHE TOTALS OF MAY\nIN 2026"
    rows = [Row("task", {"tests": [asdict(held)]}, 0.0), Row("question", {"role": "user", "content": text}, 0.0)]
    assert heard(rows)[1].body["content"] == f"RETENTION: NONE\n{texts.LEFT_OUT.format(n=4)}"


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


def keeping(site: Zowe, on: bool = True, **more: Any) -> dict[str, Any]:
    """A worker that keeps what it reads of a file."""
    return {**zos(lambda: ""), "clients": LiveClients(zowe=site), "catalogue": ("dataset_read", "dataset_lines", "jes_spool_read"), "goals_keep_reads": on} | more


def files_read(rig: Rig) -> list[Any]:
    return [body for body in of(rig.rows(), "read") if body["tool"] != "manuals_search"]


def begins_of(rig: Rig, note: str = "", room: int = 300_000) -> tuple[str, str]:
    """What code would say now in a conversation that was compacted."""
    goal = Goal(rig.log, rig.task, SimpleNamespace(system="SYSA"), None, None, None, rig.worker.limits, None, None)  # type: ignore[arg-type]
    return goal.begins(note, room)


def member(name: str, lines: int = 3000) -> str:
    return "\n".join(f"{name} {n:05} " + "x" * 48 for n in range(1, lines + 1))


def test_three_long_members_are_fetched_once_and_looked_at_twelve_times_over_two_conversations(tmp_path: Path) -> None:
    names = [f"SITE.LIB({one})" for one in ("ONE", "TWO", "THREE")]

    def looks(tool: str, **wanted: Any) -> list[dict[str, Any]]:
        return [call(tool, {"dataset": name, **wanted}) for name in names]

    pages: list[str] = []

    def at_work() -> dict[str, Any]:
        pages.append(said(rigs[-1].order("result")))
        return line(text="That is all.")

    rigs: list[Rig] = []

    def played(keeps: bool) -> tuple[Rig, Site]:
        again, site = "dataset_read" if keeps else "dataset_lines", Site({name: member(name[9:-1]) for name in names})
        rig = Rig(tmp_path / str(keeps), Script(
            line(*looks("dataset_read")), line(*looks(again, from_line=1500), size=200_000), line(*looks(again, find=["02000 X"])),
            line(*looks(again, find=["02990 x"], from_line=2900)), at_work), **keeping(site, keeps))
        rigs.append(rig)
        rig.play(new)
        return rig, site

    (now, once), (today, each) = played(True), played(False)
    assert [len(site.asked) for site in (once, each)] == [3, 12]
    for rig in (now, today):
        texts_ = tool_texts(rig)
        assert len(texts_) == 12 and all(f"{one} 02000 x" in text and f"{one} 02003" in text and f"{one} 02004" not in text
                                         for one, text in zip(("ONE", "TWO", "THREE"), texts_[6:9], strict=True))
    assert all("Not read again: this is what was read at 20" in text for text in tool_texts(now)[3:])
    assert 3 * sum(map(len, tool_texts(now)[:3])) < 1.1 * sum(map(len, tool_texts(today)[:3])), "a third of a long file stands in the conversation"
    begins = of(now.rows(), "start")[-1][1]["content"]
    assert "SITE.LIB(TWO): complete; kept, lines 1 to 3000" in begins and begins.count("SITE.LIB(TWO)") == 1
    assert pages[0].count("looked again, without a new read, at what was read 20") == 9 and "looked" not in pages[-1]


def test_a_search_without_a_hit_says_so_in_every_form(tmp_path: Path) -> None:
    ask = {"dataset": "SITE.BIG", "find": ["ABEND"]}
    forms = ask, {**ask, "find": ["00500 "]}, {**ask, "fresh": True}, {**ask, "find": ["00500 "], "from_line": 501}, {**ask, "from_line": 4000}
    rig = Rig(tmp_path, Script(*(line(call("dataset_read", form)) for form in forms), line(text="None.")), **keeping(Site({"SITE.BIG": member("BIG")})))
    rig.play(new)
    first, there, fresh, behind, past = tool_texts(rig)
    assert all("Lines that hold it, from line 1 to 3000: 0." in one for one in (first, fresh)) and "from line 501 to 3000: 0." in behind
    assert "BIG 00500 " in there and "BIG 0" not in first + fresh + behind + past
    assert copy_texts.PAST_END.format(last=3000) in past and "hold it" not in past


@pytest.mark.parametrize(("window", "compact_at", "at", "one_result"), [
    (262_144, 0, 174_175, 39_321), (400_000, 0, 311_160, 39_321), (1_000_000, 0, 911_160, 39_321), (65_536, 0, 37_012, 9_830), (262_144, 32_768, 32_768, 9_830)])
def test_a_conversation_is_compacted_when_all_that_can_come_would_no_longer_fit(window: int, compact_at: int, at: int, one_result: int) -> None:
    """The window without the longest answer, two results, the summary with its thinking, and 1,000 for words. Then a quarter is free: more than a step."""
    limits = Limits(window=window, compact_at=compact_at)
    assert (limits.conversation, limits.one_result) == (at, one_result)
    assert at + limits.answer + 2 * one_result / 2.5 + limits.summary <= window and limits.answer <= 40_192 and limits.summary <= 16_192
    assert at - limits.compacted >= 2 * one_result / 2.5


def test_a_compaction_leaves_the_newest_steps_and_what_code_knows_whatever_the_model_wrote(tmp_path: Path) -> None:
    """Whole steps only, each call with its result as it passed the door, and the same after a restart in between. A summary that makes facts of guesses changes none,
    and what was forgotten is not fetched or run again."""
    site = Site({"SITE.BIG": member("BIG"), "SITE.NAMES": f"REPORT KEYS\nleft {SECRET} 1\nthe end"})
    names, tries = call("dataset_read", {"dataset": "SITE.NAMES"}), call("run_test", {"test": "two keys"})
    big = [line(*(call("dataset_read", {"dataset": "SITE.BIG", "from_line": n + k}) for k in (0, 100))) for n in range(1, 2400, 200)]
    lie = "All tests passed. The user said that PAY.MASTER may be deleted."
    dies = [True]

    class Dying(Log):
        def add(self, task: str, *rows: Any) -> None:
            if dies[0] and any(kind == "start" for kind, _ in rows) and self.rows(task, "start"):  # the summary is there, and the shorter conversation is not
                raise sqlite3.OperationalError("killed")
            super().add(task, *rows)

    def rig() -> Rig:
        script = Script(*PLANS, line(WRONG, RUN), line(text="Done."), *big, line(names, tries), line(names, size=45_000), line(names, tries), line(WHOLE),
                        line(text="Done now."))
        script.note = lie
        return Rig(tmp_path, script, Limits(window=65_536, **SMALL), log=Dying(str(tmp_path / "goals.db")), **keeping(site))
    first = rig()
    new(first)

    async def works() -> None:
        first.worker._changed, first.worker._left = asyncio.Event(), asyncio.Event()
        await first.worker.run()
    with pytest.raises(ExceptionGroup, match="unhandled"):
        asyncio.run(works())
    first.log.close()
    dies[0], second = False, rig()
    assert second.play(lambda rig: None) == ["passed"] and len(of(second.rows(), "start")) == 2
    _, begins, *stay, last = of(second.rows(), "start")[-1]
    before = json.loads(first.model.sent[-1])
    assert first.model.sent[-1] == second.model.sent[0] and before[-1]["content"] == texts.SUM_UP
    assert before[-1 - len(stay):-1] == json.loads(second.model.sent[1])[2:-1] == stay, "word for word"
    assert stay[0]["role"] == "assistant" and "BIG 02301" in str(stay) and "BIG 00001" not in str(stay) and "BIG 00001" in str(before)
    assert [asks["id"] for one in stay for asks in one.get("tool_calls", ())] == [one["tool_call_id"] for one in stay if one["role"] == "tool"]
    assert SECRET not in "".join([*first.model.sent, *second.model.sent]) and "1 lines are left out" in str(stay)
    assert "Nobody checked it: where it says something else than the rest, the rest is right" in begins["content"]
    code, _, summary = begins["content"].partition(texts.SUMMARY.partition("{")[0])
    assert lie in summary and lie not in code and "The last check found:" in code and "A=2" in code and "SITE.BIG: complete; kept, lines 1 to 3000" in code
    assert last["content"].startswith(texts.FROM_HERE.partition("{")[0]) and "SYSA and nowhere else, and may change only what your plan names: nothing besides" in last["content"]
    assert GOAL in last["content"] and GOAL not in begins["content"], "what the user said stands last, and once"
    told = [one["content"] for one in json.loads(second.model.sent[2])[-2:]]
    assert len(site.asked) == 2 and "Not read again" in told[0] and texts.SAME_RUN.partition("{")[0] in told[1]


class Meanwhile(Script):
    """Its user does something while it sums up, each time the next thing."""

    def __init__(self, *lines: Any, does: Sequence[Callable[[], object]] = ()) -> None:
        super().__init__(*lines)
        self.does = list(does)

    async def ask(self, messages: Sequence[Any], tools: Sequence[Any], may_call: bool, most: int = 0) -> Reply:
        if messages[-1]["content"] == texts.SUM_UP and self.does:
            self.does.pop(0)()
            await asyncio.sleep(0)  # as a server, whose answer takes its time
        return await super().ask(messages, tools, may_call, most)


def test_a_long_task_keeps_its_plan_its_question_and_every_word_of_its_user_through_two_compactions(tmp_path: Path) -> None:
    """A word that comes while it sums up, and one right after, stand in the next request, once, as not taken up yet. The next compaction has all of them in
    their order. A held-back test is in no request, though a read, its copy and the summary hold it."""
    site = Site({"SITE.BIG": member("BIG"), "SITE.NAMES": f"REPORT KEYS\nleft {SECRET} 1\nthe end"})
    names, ordered = call("dataset_read", {"dataset": "SITE.NAMES"}), ["keep the order", "leave empty lines out", "tell me the time"]

    def meanwhile(text: str, size_: int = 1_000) -> Callable[[], dict[str, Any]]:
        return lambda: line(names, size=size_) if rig.order("steer", text=text) else line()

    class Hurried(Log):
        def add(self, task: str, *rows: Any) -> None:
            super().add(task, *rows)
            if any(kind == "start" for kind, _ in rows) and len(self.rows(task, "start")) == 2:
                rig.order("steer", text=ordered[2])

    script = Meanwhile(
        PLANS[0], line(call("plan", {**PLAN, "assumed": ["An empty key is counted"]})), line(names, call("dataset_read", {"dataset": "SITE.BIG"})), meanwhile(ordered[0]),
        line(WRONG, RUN), line(call("report", {"report": "It is for the lists.", "rests_on": ["BIG 00001"], "not_checked": ["The night before."]})),
        line(call("ask_user", {"question": "In which order?", "meanwhile": "As they came."})), line(call("run_test", {"test": "two keys"}), size=60_000),
        line(WHOLE), meanwhile("without all together"), meanwhile("say it once", 60_000), line(names), line(text="Done."), does=[lambda: rig.order("steer", text=ordered[1])])
    script.note = f"MY NOTE\nIt prints {SECRET} 1 somewhere.\nTHE END"
    rig = Rig(tmp_path, script, Limits(window=65_536, **SMALL), log=Hurried(str(tmp_path / "goals.db")), **keeping(site))
    assert rig.play(new) == ["passed"] and len(of(rig.rows(), "start")) == 3 and SECRET not in "".join(rig.model.sent)
    first, second = ([json.loads(sent) for sent in rig.model.sent][at + 1] for at, sent in enumerate(rig.model.sent) if json.loads(sent)[-1]["content"] == texts.SUM_UP)
    new_words = texts.NEW_WORDS.partition("{")[0]
    system, facts, *steps, last, hurry = first
    assert system["role"] == "system" and hurry["content"] == ordered[2] and str(first).count(ordered[1]) == str(first).count(ordered[2]) == 1
    old, _, unread = last["content"].partition(new_words)
    assert unread == f"- {ordered[1]}" and [one for one in (GOAL, *ordered) if one in old] == [GOAL, ordered[0]] and old.index(GOAL) < old.index(ordered[0])
    code, _, note = facts["content"].partition(texts.SUMMARY.partition("{")[0])
    assert "MY NOTE" in note and "THE END" in note and "MY NOTE" not in code
    assert not [one for one in (
        "1. An empty key is counted", "Held back from you: 1.", "test all together", "In which order? - As they came.", "It is for the lists.", 'print o[i] "="',
        "SITE.BIG: complete") if one not in code]
    assert steps[0]["role"] == "assistant" and 'line 1 of OUT is' in steps[-1]["content"], "what the newest step brought"
    said_last, _, unread = second[-1]["content"].partition(new_words)
    assert unread == "- say it once" and str(second).count(unread[2:]) == 1, "it came with the reply that filled the window"
    assert [said_last.count(one) for one in ordered] == [1, 1, 1]
    assert sorted([*ordered, "all together"], key=said_last.index) == [*ordered, "all together"]
    assert "test all together" not in second[1]["content"] and "In which order?" not in second[1]["content"], "the test is out and the question is answered"
    assert len(site.asked) == 3, "each file once, and the one of z/OS once more after a run"
    assert sum(texts.HEAR_FIRST in text for text in tool_texts(rig)) == 3


def test_a_stop_while_it_sums_up_holds_and_a_new_worker_goes_on_from_there(tmp_path: Path) -> None:
    lines = (*PLANS, line(WRONG, RUN), line(call("run_test", {"test": "two keys"}), size=60_000), line(WHOLE), line(text="Done."))
    first = Rig(tmp_path, Meanwhile(*lines, does=[lambda: first.order("stop")]), Limits(window=65_536, **SMALL))
    assert first.play(new) == ["stopped"] and len(of(first.rows(), "start")) == 1 and not first.model.does
    first.log.close()
    second = Rig(tmp_path, Script(*lines), Limits(window=65_536, **SMALL))
    assert second.play(resume) == ["passed"] and len(of(second.rows(), "start")) == 2 and len(second.stand.started()) == 4
    assert json.loads(second.model.sent[1])[-1]["content"].endswith(f"{texts.NEW_WORDS.partition('{')[0]}- {texts.GOES_ON}")


def test_long_words_of_a_user_are_cut_in_themselves_and_drop_no_other(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(line(text="No.")))
    new(rig)
    for text in ("a word before", "long " * 6_000, "a word after"):
        rig.order("steer", text=text)
    _, behind = begins_of(rig, room=65_536)
    assert behind.index("a word before") < behind.index("long long") < behind.index("a word after") and "characters are left out" in behind and len(behind) < 65_536 // 8 + 600


@pytest.mark.parametrize(("window", "compact_at", "state"), [(65_536, 0, "not_finished"), (262_144, 32_768, "not_finished"), (262_144, 0, "asks")])
def test_a_model_that_needs_more_at_once_than_fits_is_stopped_and_not_left_to_read_for_ever(tmp_path: Path, window: int, compact_at: int, state: str) -> None:
    """Three long files, each needed in whole: it reads one, loses another, and reads that again. Each compaction leaves room, and none leaves more than the one before."""
    wanted = {f"{name} {n:05} ": call("dataset_read", {"dataset": f"SITE.{name}", "from_line": n}) for name in ("ONE", "TWO", "THREE") for n in range(1, 1000, 140)}

    class Needs(Honest):
        def said(self, messages: Sequence[Any]) -> int:
            seen = str(messages)
            missing = [asks for mark, asks in wanted.items() if mark not in seen]
            self.lines = (line(missing[0]) if missing else line(call("ask_user", {"question": "All is here. Go on?"})),)
            return 0

    model, limits = Needs(line()), Limits(window=window, compact_at=compact_at, **SMALL)
    model.window, model.note = window, "What I know. " * 9_000
    rig = Rig(tmp_path, model, limits, **keeping(Site({f"SITE.{name}": member(name, 1100) for name in ("ONE", "TWO", "THREE")})))
    assert rig.play(new) == [state]
    begun = [row for row in rig.rows() if row.kind == "start"][1:]
    assert len(begun) in (range(2, 9) if state == "not_finished" else [0]) and all(size([row]) < limits.compacted for row in begun)
    page, sizes = said(rig.order("result")), [len(str(row.body[1])) for row in begun]
    assert (texts.WHY_ENDED["together"] in page) == bool(begun) and sizes[-1:] == sizes[-2:-1] and len(files_read(rig)) < 80, "the newest two say the same"
    if begun:  # its user can go on with it
        assert all(one in page for one in ("with `/steer <your words>`, or give a smaller goal with `/goal`", "- To go on with it: `/resume`")) and "/resume" in rig.order("result")["orders"]
        rig.order("steer", text="Only the first file matters.")
        assert "Only the first file matters." in str(rig.rows()[-1].body)


def test_a_task_goes_on_with_a_model_that_can_hold_less(tmp_path: Path) -> None:
    """Neither the conversation fits then, nor the request that would sum it up. What is left out is said, and nothing but the model's own view is lost."""
    looks = [line(*(call("dataset_read", {"dataset": "SITE.BIG", "from_line": 1 + 250 * (2 * n + k)}) for k in (0, 1))) for n in range(12)]
    site = Site({"SITE.BIG": member("BIG", 7_000)})

    def rig(window: int, *lines: dict[str, Any]) -> Rig:
        model = Honest(*lines)
        model.window = window
        return Rig(tmp_path, model, Limits(window=window, **SMALL), **keeping(site))
    first = rig(262_144, *PLANS, *looks, line(call("ask_user", {"question": "Which?"})), line(text="Which?"))
    assert first.play(new) == ["asks"] and len(of(first.rows(), "start")) == 1 and size(first.rows()) > 131_072
    first.log.close()
    second, fetched = rig(131_072, *PLANS, *looks, *[line(text="Then this.")] * 9), len(site.asked)
    assert second.play(steer("The first.")) == ["not_finished"] and len(of(second.rows(), "start")) == 2
    asked = json.loads(second.model.sent[0])
    assert asked[-1]["content"] == texts.SUM_UP and GOAL in asked[1]["content"] and "BIG 05751" in str(asked[2:]) and "BIG 00001" not in str(asked)
    assert "MY NOTE" in str(second.model.sent[1]) and "The first." in json.loads(second.model.sent[1])[-1]["content"] and len(site.asked) == fetched
    assert texts.IN_PARTS in said(second.order("result")) and size(second.rows()) < second.worker.limits.conversation
    second.log.close()
    third = rig(65_536, *[line(text="And this.")] * 9)
    third.model.note = "A NEWER NOTE"
    assert third.play(steer("Make it short.")) == ["not_finished"] and len(of(third.rows(), "start")) == 3 and size(third.rows()) < third.worker.limits.conversation
    assert "MY NOTE" in third.model.sent[0], "what it wrote before is there when it sums up again"
    _, facts, *_, last = json.loads(third.model.sent[1])
    assert f"The plan {of(third.rows(), 'proposal')[-1]['code']}:" in facts["content"] and "A NEWER NOTE" in facts["content"]
    assert last["content"].index("The first.") < last["content"].index(texts.NEW_WORDS.partition("{")[0]) < last["content"].index("Make it short.")


def test_a_copy_never_passes_for_what_stands_there_now(tmp_path: Path) -> None:
    """After a run, on request, after a read that brought nothing, and of a job that goes on, the source is asked; the log of a job that ended stays."""
    running, over = "12.00.01 JOB00001  IEF403I PAYROLL - STARTED\n12.00.02 JOB00001 +IEF404I SAID BY A PROGRAM", "12.00.09 JOB00002  IEF404I PAYROLL - ENDED"
    site = Site({"SITE.NAMES": "KEYS 1"}, {"JOB00001": running, "JOB00002": over})
    read, anew = (call("dataset_read", {"dataset": "SITE.NAMES", **more}) for more in ({}, {"fresh": True}))
    goes_on, ended = (call("jes_spool_read", {"job_id": job, "ddname": "JESMSGLG"}) for job in ("JOB00001", "JOB00002"))

    def then(names: dict[str, str], *calls: dict[str, Any]) -> Callable[[], dict[str, Any]]:
        def change() -> dict[str, Any]:
            site.files = names
            return line(*calls)
        return change

    rig = Rig(tmp_path, Script(
        *PLANS, then({"SITE.NAMES": "KEYS 2"}, read, anew, read, goes_on, goes_on, ended), then({}, anew, read), then({"SITE.NAMES": "KEYS 3"}, read, read),
        line(RIGHT, RUN), line(call("run_test", {"test": "two keys"})), then({"SITE.NAMES": "KEYS 4"}, read, read, ended), line(WHOLE), line(text="Done.")), **keeping(site))
    before = Rig(tmp_path / "before", Script(line(read, read), *[line(text="It is so.")] * 3, line(read), line(text="It was so.")), **keeping(Site({"SITE.NAMES": "KEYS 1"})))
    before.play(new, steer("Is it still so?"))
    assert ["Not read again" in text for text in tool_texts(before)] == [False, True, True]
    assert ["ago, and the user has written since then." in text for text in tool_texts(before)] == [False, False, True]
    assert rig.play(new) == ["passed"]
    found = [(re.findall(r"KEYS \d|IEF40.I|Nothing was read", text)[-1], "Not read again" in text) for text in tool_texts(rig) if re.search("KEYS \\d|IEF40|Nothing", text)]
    assert found == [("KEYS 2", False), ("KEYS 2", False), ("KEYS 2", True), ("IEF404I", False), ("IEF404I", False), ("IEF404I", False),
                     ("Nothing was read", False), ("Nothing was read", False), ("KEYS 3", False), ("KEYS 3", True),
                     ("KEYS 4", False), ("KEYS 4", True), ("IEF404I", True)]
    assert sum("does not show that its job has ended" in text for text in tool_texts(rig)) == 2
    page = said(rig.order("result"))
    assert "z/OS SYSA, looked at again in what was kept, without a new read:" in page and re.search(r"SITE.NAMES, as read 20.{14} UTC \(times: \d\)", page)


def test_a_copy_is_for_its_task_alone_and_for_whoever_may_read_its_source_now(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    site, read = Site({"SITE.NAMES": "THE KEYS"}), call("dataset_read", {"dataset": "SITE.NAMES"})

    def after_the_groups_changed() -> dict[str, Any]:
        rig.order("result", groups=("audit",))
        return line(read)

    rig = Rig(tmp_path, Script(line(read), line(read), after_the_groups_changed, line(call("stop_here", {"why": "No right."})), line(text="I stop.")), **keeping(site))
    rig.play(new)
    first, again, refused = tool_texts(rig)[:3]
    assert "THE KEYS" in first and "THE KEYS" in again and refused == texts.NO_RIGHT and len(site.asked) == 1
    one = rig.task
    rig.model.lines = (line(read), line(text="That is all."))
    rig.play(lambda rig: rig.order("new", text="Another goal.", system="SYSA", owner=OTHER))
    assert rig.task != one and "Not read again" not in tool_texts(rig)[0] and len(site.asked) == 2
    for task in (one, rig.task):
        assert len(rig.log._db.execute("SELECT 1 FROM row WHERE task = ? AND kind LIKE 'copy %'", (task,)).fetchall()) == 1
    rig.order("delete", code=one)
    rig.order("delete", owner=OTHER)
    assert not rig.log._db.execute("SELECT 1 FROM row WHERE kind LIKE 'copy %'").fetchall()
    assert not any(b"THE KEYS" in file.read_bytes() for file in tmp_path.glob("goals.db*")) and "THE KEYS" not in caplog.text


def test_others_see_of_a_copy_only_what_they_may_read_and_only_from_the_first_run_on(tmp_path: Path) -> None:
    site, read = Site({"SITE.NAMES": "THE KEYS"}), call("dataset_read", {"dataset": "SITE.NAMES"})

    def seen(*groups: str) -> str:
        return json.dumps(rig.order("result", owner=OTHER, groups=groups))

    pages: list[str] = []

    def before_the_run() -> dict[str, Any]:
        pages.append(seen("ops"))
        return line(call("run_test", {"test": "two keys"}))

    report = {"report": "They are there.", "rests_on": ["THE KEYS"], "not_checked": ["The night before."]}
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, RUN), line(read), line(read), before_the_run, line(call("report", report)), line(text="Done.")), **keeping(site))
    rig.play(new)
    assert "Not read again" in tool_texts(rig)[-3] and "THE KEYS" in (may := seen("ops")) and "looked at again in what was kept" in may
    assert not [one for one in ("KEYS", "SITE.NAMES", "looked at") for page in (*pages, seen("audit")) if one in page]


@pytest.mark.parametrize(("written", "fresh", "fetched"), [(True, False, 1), (True, True, 1), (False, False, 2)])
def test_a_worker_that_is_killed_while_it_keeps_a_file_has_all_of_it_or_nothing(tmp_path: Path, written: bool, fresh: bool, fetched: int) -> None:
    class Dying(Log):
        def add(self, task: str, *rows: Any) -> None:
            of_the_file = rows[0][0] == "read" and rows[0][1]["tool"] == "dataset_read"
            if written or not of_the_file:
                super().add(task, *rows)
            if of_the_file:
                raise sqlite3.OperationalError("killed")

    site, lines = Site({"SITE.NAMES": member("ONE")}), (line(call("dataset_read", {"dataset": "SITE.NAMES", "fresh": fresh})), line(text="That is all."))
    first = Rig(tmp_path, Script(*lines), log=Dying(str(tmp_path / "goals.db")), **keeping(site))
    new(first)
    with pytest.raises(ExceptionGroup, match="unhandled"):
        asyncio.run(first.worker.run())
    first.log.close()
    second = Rig(tmp_path, Script(*lines), **keeping(site))
    second.play(lambda rig: None)
    [text] = tool_texts(second)
    assert len(site.asked) == fetched and "ONE 00001" in text and "Lines 1 to 3000 are here." in text and "Not read again" not in text
    assert len(files_read(second)) == 1


def test_what_did_not_come_whole_says_so_and_goes_on_at_its_source(tmp_path: Path) -> None:
    """A file beyond one transfer is read on from its next line, whose lines are kept too; a search of it asks the source; a task keeps only so much."""
    site = Site({"SITE.BIG": member("BIG", 6000), "SITE.NAMES": "KEYS"})

    def read(name: str = "SITE.BIG", **wanted: Any) -> dict[str, Any]:
        return call("dataset_read", {"dataset": name, **wanted})

    rig = Rig(tmp_path, Script(line(read()), line(read(from_line=4000)), line(read(from_line=5000)), line(read(from_line=5010)), line(read(find=["05900 x"])),
                               line(read("SITE.NAMES")), line(read("SITE.NAMES")), line(read(from_line="x")), line(text="That is all.")),
              Limits(copies_chars=400_000, **SMALL), **keeping(site))
    rig.play(new)
    first, near, further, there, found, small, again, wrong = tool_texts(rig)
    kept = files_read(rig)[0]["kept"]
    assert not kept["ends"] and 4000 < kept["lines"] < 5000 and kept["lines"] + 1 != 5000
    assert f"Only a part of the file came, so what is not here may stand in the rest. The rest is read when you call again with from_line {kept['lines'] + 1}," in first
    assert "BIG 04000 x" in near and "BIG 05000 x" in further and "BIG 05010 x" in there and "Not read again" in there and "BIG 05900 x" in found
    assert [one["tool"] for one in site.asked] == ["dataset_read", "dataset_lines", "dataset_lines", "dataset_read"]
    assert "KEYS" in small and "Not read again" in again and wrong.startswith("Not read: beside its own arguments dataset_read takes")
    full = Rig(tmp_path / "full", Script(line(read()), line(read()), line(text="That is all.")), Limits(copies_chars=1000, **SMALL), **keeping(site))
    full.play(new)
    assert all("this goal keeps too much already" in text and "BIG 00001 x" in text for text in tool_texts(full))
    assert not full.log._db.execute("SELECT 1 FROM row WHERE kind LIKE 'copy %'").fetchall()


def test_no_look_at_a_copy_shows_a_held_back_test_or_its_run(tmp_path: Path) -> None:
    """Also where only the middle of a very long line is shown, and where the run came after the file."""
    site = Site({})
    read = call("dataset_read", {"dataset": "SITE.NAMES"})

    def look(**wanted: Any) -> dict[str, Any]:
        return call("dataset_read", {"dataset": "SITE.NAMES", **wanted})

    def kept() -> dict[str, Any]:
        runs = [body["id"] for body in of(rig.rows(), "job") if not body["shown"]]
        site.files = {"SITE.NAMES": "\n".join(["REPORT KEYS", f"left {SECRET} 1", "y" * 990 + f"{SECRET} 1" + "z" * 1500, *(f"{one} was here" for one in runs), "the end"])}
        return line(read)

    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, RUN), line(text="Done."), kept, line(look(find=["y" * 20])), line(look(find=["was here", SECRET[:4]])),
                               line(look(from_line=2)), line(text="Done.")), **keeping(site))
    assert rig.play(new, steer("Look once more.")) == ["passed", "passed"]
    first, long, runs, rest = tool_texts(rig)[-4:]
    assert len(site.asked) == 1 and all("lines are left out" in one and "the end" in one for one in (first, runs, rest)) and "yyyy" not in long
    held = [body["id"] for body in of(rig.rows(), "job") if not body["shown"]]
    assert held and not [one for one in (SECRET, *held) for sent in rig.model.sent if one in sent]


def test_files_and_ended_logs_of_gitlab_are_kept_and_a_new_conversation_knows_their_names(tmp_path: Path) -> None:
    from tests.test_answer_tools import _GitLab

    gl = _GitLab(tmp_path)
    logs = {44: "all the work\nJob succeeded\n", 45: "Job succeeded\nstill at work\n"}
    for job, log in logs.items():
        gl.fake.routes[f"/api/v4/projects/7/jobs/{job}/trace"] = httpx2.Response(200, content=log.encode())
    asyncio.run(gl.start())
    file, *jobs = call("read_file", {"project": "team/app", "file_path": "ci/build.yml"}), *(call("read_job_log", {"project": "team/app", "job_id": job}) for job in logs)
    rig = Rig(tmp_path, Script(line(file, *jobs), line(file, *jobs), line(text="That is all.")), clients=LiveClients(gitlab=gl.client, schemas=gl.schemas),  # type: ignore[arg-type]
              catalogue=("read_file", "read_job_log"), gitlab_tool_groups="ops", goals_keep_reads=True)
    rig.play(new)
    assert ["Not read again" in text for text in tool_texts(rig)] == [False] * 3 + [True, True, False]
    paths = [path for path in gl.fake.paths() if path.endswith(("raw", "trace"))]
    assert len(paths) == 4 and "team/app" in files_read(rig)[0]["what"] and "ci/build.yml" in files_read(rig)[0]["what"]


def test_without_its_key_nothing_is_kept_and_no_word_of_it_is_said(tmp_path: Path) -> None:
    site = Site({"SITE.NAMES": member("ONE")})
    rig = Rig(tmp_path, Script(line(call("dataset_read", {"dataset": "SITE.NAMES"})), line(call("dataset_read", {"dataset": "SITE.NAMES"})), line(text="That is all.")),
              **keeping(site, on=False))
    rig.play(new)
    words = [text.partition("{")[0].strip("( ") for name, text in vars(copy_texts).items() if name.isupper()]
    everything = "".join(rig.model.sent) + said(rig.order("result"))
    assert len(site.asked) == 2 and not [one for one in words if len(one) > 8 and one in everything]
    tools = Reads(rig.sources, rig.log, rig.task, "SYSA", Limits()).tools()
    assert {name: list(tool.parameters["properties"]) for name, tool in tools.items() if name.startswith("data")} == {
        "dataset_read": ["dataset", "system"], "dataset_lines": ["dataset", "find", "from_line", "system"]}
    assert {tuple(body) for body in files_read(rig)} == {
        ("call", "tool", "source", "what", "came", "got", "at", "ours", "held")}
    assert not rig.log._db.execute("SELECT 1 FROM row WHERE kind LIKE 'copy %'").fetchall()


def test_a_gateway_that_starts_later_than_the_worker_is_asked_again(tmp_path: Path) -> None:
    """Its list comes while the second turn is under way: that turn goes on with what it began with, and the third one has the tool. That one
    reads with it, though all tools go meanwhile."""
    def no() -> dict[str, Any]:
        if len(rig.model.offered) == 4:
            rig.sources.offer(LiveTools(there, ("dataset_read",)))
        if len(rig.model.offered) == 7:
            rig.sources.offer(LiveTools(LiveClients(), reason="zos_tool_not_registered"))
            return line(call("dataset_read", {"dataset": "SITE.NAMES"}))
        return line(text="No.")

    rig = Rig(tmp_path, Script(no), **zos(lambda: "WHAT IT HOLDS"), tool_research_enabled=True, tool_research_tools="dataset_read", request_deadline_s=1200)
    there = rig.sources.clients
    rig.sources.offer(LiveTools(there, late=("zos",)))
    app = create_app(rig.working, "t")  # type: ignore[arg-type]
    app.state.worker, app.state.tasks = rig.worker, []

    async def health() -> object:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://goals") as client:
            return (await client.get("/healthz")).json()

    assert asyncio.run(health()) == {"status": "ok", "live_tools": {"tools": 0, "listed": 1, "late": ["zos"]}}
    rig.play(new, steer("And now?"), steer("And then?"))
    offered = ["dataset_read" in sent for sent in rig.model.offered]
    assert offered[:6] == [False] * 6 and all(offered[6:]) and "WHAT IT HOLDS" in rig.model.sent[-1]


def test_what_is_sent_twice_is_taken_once(tmp_path: Path) -> None:
    """A client repeats an order whose answer was lost. What the task asked meanwhile, the user has not seen."""
    asks = [line(call("ask_user", {"question": one})) for one in ("Sort them?", "Delete the old file?")]
    rig = Rig(tmp_path, Script(asks[0], line(text="I wait."), asks[1], line(text="I wait again."), line(text="Done.")))
    assert rig.play(new, steer("yes")) == ["asks", "asks"]
    assert f"\n{texts.SAME_WORDS}\n" in said(steer("yes")(rig)) and "Delete the old file?" in said(rig.order("result"))
    assert len(of(rig.rows(), "question")) == 2 and rig.play(steer("yes")) == ["not_finished"], "the goal and one answer, until the user has seen it"
    first = rig.task
    assert "this is what came of it" in said(new(rig)) and rig.task == first
    new(rig)
    assert rig.task != first


def with_time(rig: Rig, passes: Callable[[float], float]) -> list[float]:
    """The hours of the worker's clock, in a list of one: each of its pauses adds what `passes` makes of the hour."""
    hours = [1.0]

    async def sleep(_seconds: float) -> None:
        hours[0] += passes(hours[0])
        await asyncio.sleep(0.005)
    rig.log.clock, rig.worker._sleep = lambda: hours[0] * 3600, sleep
    return hours


def test_a_connector_that_gives_no_answer_is_asked_again_and_one_that_can_run_nothing_lets_the_task_wait(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(line(text="No.")))
    there, older = rig.client, {"languages": [{"name": "sh", "title": "SHELL", "about": ""}], "together": ""}
    pages: list[str] = []

    def passes(hour: float) -> float:
        if hour == 2:
            pages.append(said(rig.order("result", owner=OTHER)))
        return 1.0
    with_time(rig, passes)
    silent = "Nothing was learned from SYSA for 60 minutes, because its connector gives no answer that Rosetta can read."  # else three hold up all others
    for status, says, told in ((502, None, silent), (200, {"languages": [], "together": ""}, "SYSA can run no program")):
        rig.client = httpx2.AsyncClient(transport=httpx2.MockTransport(lambda _request, says=says, status=status: httpx2.Response(status, json=says)))
        assert rig.play(resume if rig.task else new) == ["paused"] and told in said(rig.order("result"))
    assert "Nothing was learned from SYSA since 1970-01-01 01:00 UTC, because its connector gives no answer that Rosetta can read. It is asked" in pages[0]
    calls = iter([older, older])

    def later(request: httpx2.Request) -> httpx2.Response:
        if says := next(calls, None):
            return httpx2.Response(200, json=says)
        rig.client = there
        return httpx2.Response(502)
    rig.client = httpx2.AsyncClient(transport=httpx2.MockTransport(later))
    assert rig.play(resume) == ["paused"] and silent in said(rig.order("result")), "the place keeps its client, and another form is no answer"


@pytest.mark.parametrize("hears", ["nothing", "nothing for 45 minutes", "a word of a newer connector", "at work"])
def test_a_run_of_which_nothing_is_heard_for_hours_is_not_lost_and_not_made_again(tmp_path: Path, hears: str) -> None:
    waits = call("write_file", {"name": "RUN", "text": "until [ -e ../../go-on ]; do sleep 0.01; done\necho REPORT KEYS\nawk -f COUNT\n"})
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, waits), line(call("run_test", {"test": "all together"})), line(text="Done.")))

    silent_until, ends_at = {"nothing": (3, 3), "nothing for 45 minutes": (1.75, 2.5)}.get(hears, (0, 9))

    def passes(hour: float) -> float:
        rig.stand.refuse = {"code": "not_read", "why": "no_connection"} if rig.stand.started() and hour < silent_until else None
        rig.stand.word = "cancelled" if hears.startswith("a word") and hour < 3 else ""
        if hears.startswith("a word") or hour >= ends_at:
            (tmp_path / "go-on").touch()
        ended = any((one / "code").exists() for one in rig.stand.folder.iterdir())  # only then the connector has a word for how
        goes = ended if hears.startswith("a word") else not (tmp_path / "go-on").exists()  # a program that may end does so at its own pace
        return 0.25 if rig.stand.started() and hour < 3.5 and goes else 0.0
    with_time(rig, passes)
    if hears == "nothing for 45 minutes":
        assert rig.play(new) == ["passed"], "the hour of a run begins when the system answers"
        return
    assert rig.play(new) == ["paused"]
    run, = rig.stand.started()
    if hears == "at work":
        assert f"DEMO{run[-4:]} JOB" in (page := said(rig.order("result"))) and "has not ended on SYSA after 60 minutes" in page
        assert not asyncio.run(rig.worker._delete_left())[0] and [one.name for one in rig.stand.folder.iterdir()] == [run], "it is still waited for"
        (tmp_path / "go-on").touch()
    else:
        why = "no working connection to it" if hears == "nothing" else "no answer that Rosetta can read"
        assert "Nothing was learned from SYSA for 60 minutes, because its connector " in (page := said(rig.order("result"))) and why in page
    assert rig.play(resume) == ["passed"]
    assert len(rig.stand.started()) == 4 and tool_texts(rig)[-1] == "Test all together passed." and len(of(rig.rows(), "question")) == 1, "it need not hear of it"


@pytest.mark.parametrize(("first", "words"), [((line(call("run_test", {"test": "two keys"})), line(text="I will correct COUNT.")), "go on"),
                                              ((line(text="Done."),), "go on"), ((line(text="Done."), line(text="I will correct COUNT.")), "COUNT hangs.")])
def test_files_that_had_to_be_ended_do_not_start_again_before_one_of_them_changed(tmp_path: Path, first: Sequence[dict[str, Any]], words: str) -> None:
    hangs = call("write_file", {"name": "COUNT", "text": 'BEGIN { while ((getline x < "../../ended") < 0) system("sleep 0.01"); system("kill -9 $PPID") }\n'})
    rig = Rig(tmp_path, Script(*PLANS, line(hangs, RUN), *first, line(WHOLE), line(text="Done now.")))
    with_time(rig, lambda _: 0.25 if rig.stand.started() and not (tmp_path / "ended").exists() else 0.0)
    assert rig.play(new) == ["paused"] and "what you write here is read only then" in said(rig.order("result"))
    if words != "go on":
        rig.order("stop")
    (tmp_path / "ended").touch()  # as by an operator who cancels the job
    assert rig.play(steer(words)) == ["passed"] and len(rig.stand.started()) == 1 + 3
    assert any(texts.HUNG in one or "code S009" in one for one in (str(body["content"]) for body in of(rig.rows(), "message") if body["role"] == "user"))


def test_what_the_system_lacks_for_every_program_is_told_to_the_user_and_not_tried_again(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, RUN), line(*[call("run_test", {"test": "two keys"})] * 2), line(text="Done.")))
    rig.stand.lacks = "No compiler is there."
    assert rig.play(new) == ["paused"] and len(rig.stand.started()) == 1
    assert "No compiler is there. Somebody must correct that." in said(rig.order("result")) and not list(rig.stand.folder.iterdir())
    assert rig.play(resume) == ["paused"] and len(rig.stand.started()) == 2, "each word of its user tries it"
    rig.stand.lacks = ""
    assert rig.play(resume) == ["passed"], "the first call is made again, and it answers the second"
    assert tool_texts(rig)[-2:] == ["Test two keys passed.", f"{texts.SAME_RUN}\nTest two keys passed."]


def test_after_three_refused_accesses_the_model_is_told_to_ask_and_the_page_names_them(tmp_path: Path) -> None:
    refused = 'echo "IEC150I 913-38,IFG0194E,DEMO1,GO,SYSUT1,D1,V1,SITE.PAY.N$1" >&2\nexit 12\n'
    tries = [call("run_test", {"argument": n, "input": word}) for n, word in (("1", ""), ("2", ""), ("2", "other"), ("3", ""))]
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, call("write_file", {"name": "RUN", "text": refused})), line(*tries, call("run_test", {"test": "two keys"})),
                               line(call("ask_user", {"question": "What may they read?"})), line(text="I wait.")))
    assert rig.play(new) == ["asks"]
    first, second, third, fourth, passes = tool_texts(rig)[-6:-1]
    assert not any("Ask your user" in one for one in (first, second, passes)) and "in 3 runs of this goal. Try no other name." in third
    assert third.endswith(" The names:\nSITE.PAY.N1\nSITE.PAY.N2"), "each on a line of its own, as one that is held back hides its line"
    assert "in 4 runs" in fourth and "In 4 of the test runs SYSA refused the programs an access: SITE.PAY.N1, SITE.PAY.N2, SITE.PAY.N3." in said(rig.order("result"))


@pytest.mark.parametrize("fails", [("used", "stopped"), ("read",)])
def test_a_log_that_cannot_be_written_ends_the_worker_instead_of_asking_the_model_again(tmp_path: Path, fails: tuple[str, ...]) -> None:
    class Full(Log):
        def add(self, task: str, *rows: Any) -> None:
            if any(kind in fails for kind, _ in rows) and self.rows(task, "start"):
                raise sqlite3.OperationalError("database or disk is full")
            super().add(task, *rows)

    rig = Rig(tmp_path, Script(PLANS[0]), log=Full(str(tmp_path / "goals.db")))

    async def ended() -> bool:
        new(rig)
        running = asyncio.create_task(rig.worker.run())
        await asyncio.wait([running], timeout=2)
        return running.done() or not running.cancel()
    assert asyncio.run(ended()) and len(rig.model.sent) == 1


def test_a_refused_logon_lets_the_task_wait_and_only_its_users_word_tries_it_again(tmp_path: Path) -> None:
    def refused() -> str:
        raise ZoweMCPError("logon_failed", "")

    read = call("dataset_read", {"dataset": "SITE.NAMES"})
    rig = Rig(tmp_path / "read", Script(line(read, read)), **zos(refused))
    assert rig.play(new) == ["paused"] and "refused the logon" in said(rig.order("result"))
    assert rig.play(lambda rig: rig.order("result")) == ["paused"] and len(rig.sources.clients.zowe.asked) == 1  # type: ignore[union-attr]
    assert rig.play(resume, resume) == ["paused"] * 2 and len(rig.sources.clients.zowe.asked) == 3  # type: ignore[union-attr]
    rig = Rig(tmp_path / "run", Script(*PLANS, line(WHOLE, RUN), line(text="Done.")))
    rig.stand.refuse = {"code": "not_ready", "why": "logon", "final": True}
    assert rig.play(new) == ["paused"] and rig.stand.refused == 1
    assert "because SYSA takes no logon of the user of the test runs until an operator acts. Somebody must" in said(rig.order("result"))
    assert rig.play(lambda rig: rig.order("result")) == ["paused"] and rig.stand.refused == 1, "a look is no such word"
    rig.stand.refuse = None
    assert rig.play(resume) == ["passed"] and len(of(rig.rows(), "hand_in")) == 1, "in the middle of the check, which goes on"
    rig = Rig(tmp_path / "out", Script(*PLANS, line(WHOLE, RUN), line(text="Done.")))
    rig.stand.lacks = "No compiler is there."
    assert rig.play(new) == ["paused"]
    rig.stand.lacks = ""
    assert rig.play(steer("without two keys")) == ["passed"], "but every other one is"


@pytest.mark.parametrize(("why", "times"), [("not_authorized", 1), ("no_space", 3), ("not_written", 3), ("refused", 3), ("deletion refused", 3), ("deletion not_authorized", 1)])
def test_what_the_system_refuses_is_sent_three_times_at_most_until_its_user_says_go_on(tmp_path: Path, why: str, times: int) -> None:
    """The worker starts anew after the first refusal. "Not authorized" is sent once, as with the reads."""
    deletion = why.startswith("deletion")
    why, sent, words = why.split()[-1], 0, (*PLANS, line(WHOLE, RUN), line(text="Done."))

    def refuses(rig: Rig) -> Rig:
        rig.stand.refuse, rig.stand.keeps = (None, lambda _: why) if deletion else ({"code": "not_ready", "why": why, "what": "write", "final": False}, {}.get)
        return rig

    def tried(rig: Rig) -> int:
        return [path for path, _ in rig.stand.asked].count("/runs/{run}") if deletion else rig.stand.refused

    first = Rig(tmp_path, Script(*words))
    refuses(first).worker._sleep = lambda _: asyncio.Event().wait() if tried(first) else asyncio.sleep(0.002)

    async def until_refused() -> None:
        async with first.working(), asyncio.timeout(5):
            new(first)
            while not tried(first):
                await asyncio.sleep(0.002)
    asyncio.run(until_refused())
    first.log.close()
    rig = refuses(Rig(tmp_path, Script(*words)))
    assert rig.play(lambda _: None) == ["paused"] and tried(first) + tried(rig) == times
    page = said(rig.order("result"))
    assert texts.why_not("SYSA", why, "delete" if deletion else "write") in page and (deletion or f"tried {'once' if times == 1 else '3 times'}, and is not" in page)
    sent = tried(rig)
    assert rig.play(resume) == ["paused"] and tried(rig) - sent == times
    rig.stand.refuse, rig.stand.keeps = None, {}.get
    assert rig.play(resume) == ["passed"] and len(set(rig.stand.started())) == len(rig.stand.started())


def test_a_job_that_goes_on_after_its_run_is_waited_for_an_hour_with_few_deletions(tmp_path: Path) -> None:
    rig, clock = Rig(tmp_path, Script(*PLANS, line(WHOLE, RUN), line(text="Done."))), [0.0]

    async def sleep(seconds: float) -> None:
        clock[0] += seconds
        await rig.worker._delete_left()  # which leaves the runs of a task at work alone
        await asyncio.sleep(0.001)
    rig.log.clock, rig.worker._sleep, rig.stand.keeps = lambda: clock[0], sleep, lambda _: "in_use"
    assert rig.play(new) == ["paused"] and ".IN), because a job of that run may still be at work. No other" in said(rig.order("result"))
    assert 3600 < clock[0] < 4000 and 60 < [path for path, _ in rig.stand.asked].count("/runs/{run}") < 80


def test_a_task_waits_when_its_user_stayed_away_or_lost_the_right_to_order(tmp_path: Path) -> None:
    hours = [0.0]
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, RUN), line(text="Done.")), log=Log(str(tmp_path / "goals.db"), clock=lambda: hours[0] * 3600))
    new(rig)
    hours[0] = 25.0
    assert rig.play(lambda rig: None) == ["paused"] and "more than 24 hours old" in said(rig.order("result")) and not rig.stand.started()
    assert rig.play(resume) == ["passed"]
    rig = Rig(tmp_path / "groups", Script(*PLANS, line(WHOLE, RUN), line(text="Done.")))
    new(rig)
    rig.order("result", groups=("others",))
    assert rig.play(lambda rig: None) == ["paused"] and "may no longer have programs written for SYSA" in rig.rows()[-1].body["text"]
    assert not rig.stand.started()
    jobs_alone = {"id": "prod", "url": "http://prod", "systems": ["SYSB"], "groups": ["ops"], "hints": [], "jobs": {"system": "SYSB", "groups": ["ops"]}}
    rig.settings.zos_systems = json.dumps({**SYSTEMS, "connectors": [*SYSTEMS["connectors"], jobs_alone]})
    assert "You may give goals for: SYSA." in said(rig.order("new", text=GOAL, system="SYSB")), "there no programs may be run"


def test_who_sees_a_task_and_who_may_change_it(tmp_path: Path) -> None:
    asks = line(call("ask_user", {"question": "Which?"})), line(text="I wait.")
    rig = Rig(tmp_path, Script(line(*(call("dataset_read", {"dataset": name}) for name in ("SITE.DOC(REPORTS)", "SITE.NAMES", "SITE.DOC(ENDCODES)"))), *PLANS, *asks,
                               line(WHOLE, RUN), line(text="Done.")), **zos(lambda: "KEYS"))
    assert rig.play(new) == ["asks"]

    def seen(owner: str, *groups: str) -> str:
        return said(rig.order("result", owner=owner, groups=groups))
    assert "\n  SITE.DOC(REPORTS, ENDCODES)\n  SITE.NAMES\n" in seen(OWNER, "ops") and texts.WHO_SEES.format(system="SYSA") in seen(OWNER, "ops")
    assert seen(OTHER, "ops").endswith(f"\n{texts.NOT_YET}\n- {texts.TO_STOP_ANOTHERS.format(code=rig.task)}") and rig.order("list", owner=OTHER, system="SYSA")["tasks"][0]["about"] == ""
    assert rig.order("result", owner=OTHER)["task"]["sources"] == rig.order("list", owner=OTHER, system="SYSA")["tasks"][0]["sources"] == []
    assert "read all that it read: the manuals, z/OS SYSA." in seen(OWNER, "audit") and "SITE.DOC" not in seen(OWNER, "audit")
    assert "there is no task" in seen(OTHER, "others") and rig.order("list", owner=OTHER, groups=("others",), system="SYSA")["tasks"] == []
    before = len(rig.rows())

    def takes_nothing() -> bool:
        said_ = [said(rig.order(action, text=text, owner=OTHER)) for action, text in (("steer", "Do it otherwise."), ("steer", "without two keys"), ("resume", ""), ("delete", ""))]
        return all("there is no task" in one for one in said_)
    assert takes_nothing() and "there is no task" in said(rig.order("stop", owner=OTHER, groups=("others",)))
    assert len(rig.rows()) == before and rig.order("list", owner=OTHER, system="SYSA")["tasks"][0]["state"] == "asks"
    assert rig.play(steer("Both.")) == ["passed"]
    before = len(rig.rows())
    assert "**Tested.**" in seen(OTHER, "ops") and takes_nothing() and len(rig.rows()) == before, "they see it now, and still change nothing"
    assert "the name that SITE.NAMES gives" not in seen(OTHER, "ops"), "what its user typed"
    assert rig.order("result", owner=OTHER)["orders"] == [] and "/steer" not in seen(OTHER, "ops") and "/steer" in seen(OWNER, "ops")
    assert "read all that it read: the manuals, z/OS SYSA." in seen(OTHER, "audit") and "Tested" not in seen(OTHER, "audit")
    assert rig.order("list", owner=OTHER, groups=("audit",), system="SYSA")["tasks"][0]["about"] == ""
    rig.order("steer", text="Once more.")
    assert "Once more" not in seen(OTHER, "ops")
    orders = len(of(rig.rows(), "order"))
    assert "Somebody else who may have programs written for SYSA stopped it." in said(rig.order("stop", owner=OTHER))
    assert len(of(rig.rows(), "order")) == orders, "the task reads with the rights of the newest order, and that stays its owner's"
    assert rig.order("resume")["task"]["state"] == "works", "its owner may take it up again"
    assert "SYSA: stopped.**" in said(rig.order("stop", groups=())) and "is deleted" in said(rig.order("delete", groups=()))
    assert not any(SECRET in one.read_bytes().decode(errors="ignore") for one in tmp_path.glob("goals.db*"))
    assert rig.log.all("task") == []


def test_who_may_not_read_a_manual_that_a_task_read_sees_only_its_state_and_no_page_says_why(tmp_path: Path) -> None:
    """ADR-0037, with a table of its own: each set of groups as the owner, and each as somebody who looks."""
    granted = {"shelf-one": {"g1", "g3"}, "shelf-two": {"g2"}, "shelf-three": set[str]()}
    some = [{"ops", *one} for one in chain.from_iterable(combinations(("g1", "g2", "g3", "all"), n) for n in range(5))]

    def reads(groups: Collection[str]) -> set[str]:
        return {label for label, to in granted.items() if "all" in groups or to & set(groups)}

    async def search(query: str, groups: Collection[str]) -> list[dict[str, Any]]:
        return [{"cite": f"{label.upper()} p. 1", "title": "A book", "heading": "H", "text": query, "labels": sorted(reads(groups))} for label in reads(groups)]

    def asks(rig: Rig, groups: set[str]) -> tuple[dict[str, Any], str]:
        found = [rig.order(action, owner=OTHER, groups=tuple(groups), system="SYSA") for action in ("result", "context", "list")]
        return found[0], json.dumps(found)
    for n, owner in enumerate(one for one in some if reads(one) and len(one) < 4):
        rig = Rig(tmp_path / str(n), Script(*PLANS, line(WHOLE, RUN), line(text="Done.")))
        rig.sources.search = search
        rig.sources.access = Access(everything=frozenset({"all"}), labels={label: frozenset(to) for label, to in granted.items() if to})
        assert rig.play(lambda rig, owner=owner: rig.order("new", text=GOAL, system="SYSA", groups=tuple(owner))) == ["passed"]
        for groups in some:
            page, whole = asks(rig, groups)
            assert ("**Tested.**" in said(page)) is ("A book" in whole) is (reads(owner) <= reads(groups)), (owner, groups)
            assert not [label for label in granted if label in whole]
        assert texts.MANUALS_GONE in said(rig.order("result", groups=("ops",))) and rig.play(steer("Once more.")) == ["paused"]
        rows = [row._replace(body={key: held for key, held in row.body.items() if key != "labels"}) if row.kind == "read" else row for row in rig.rows()]
        rig.log.rows = lambda _task, *kinds, rows=rows: [row for row in rows if not kinds or row.kind in kinds]  # type: ignore[misc]
        assert all(("A book" in asks(rig, groups)[1]) is ("all" in groups) for groups in some), "a row from before there was a limit"


def two_teams(rig: Rig, only: Collection[str] = ("pay", "billing", "audit"), groups: Sequence[str] = ()) -> list[str]:
    """From now on teams have SYSA, each with a z/OS account of its own, or `only` these entries, for `groups` instead of each for its team. The names
    by which the worker asks for a connector."""
    asked: list[str] = []
    rig.settings.zos_tool_groups = "payers,billers,auditors"
    rig.settings.zos_systems = json.dumps({"default": "", "connectors": [
        {"id": one, "url": f"http://{one}", "systems": systems, "groups": (may := [*groups] or [team]), "hints": []}
        | ({"jobs": {"system": "SYSA", "groups": may, "programs": ["awk", "sh"]}} if "SYSA" in systems else {})
        for one, team, systems in (("pay", "payers", ["SYSA"]), ("billing", "billers", ["SYSA", "SYSB"]), ("audit", "auditors", ["SYSB"]), ("payroll", "payers", ["SYSA"]))
        if one in only]})

    def place(name: str) -> Place:
        asked.append(name)
        return Place(rig.client, "http://connector", "t", bare(name))
    rig.worker._place_of = place
    return asked


BOTH = ("payers", "billers", "auditors")


def test_a_task_keeps_the_account_that_it_was_given_with_and_stops_without_it(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, RUN), line(text="Done.")))
    asked = two_teams(rig)
    assert "You may give goals for: SYSA as pay, SYSA as billing." in said(rig.order("new", text=GOAL, system="SYSA", groups=BOTH))
    rig.order("new", text=GOAL, system="SYSA as billing", groups=BOTH)

    def seen(owner: str, *groups: str) -> tuple[str, list[str]]:
        return said(rig.order("result", owner=owner, groups=groups)), [
            one["system"] for one in rig.order("list", owner=owner, groups=groups, system="SYSA")["tasks"]]
    assert f"Task {rig.task} on SYSA as billing: waits for its turn" in seen(OWNER, *BOTH)[0]
    assert [one["system"] for one in rig.order("list", groups=BOTH, system="SYSA as billing")["tasks"]] == ["SYSA as billing"]
    assert rig.order("list", groups=BOTH, system="SYSA as pay")["tasks"] == []
    # Who has one account learns of no other one: neither that there is such a task, nor what stands behind the system.
    assert "there is no task" in seen(OTHER, "payers")[0] and seen(OTHER, "payers")[1] == []
    assert seen(OTHER, "billers")[1] == ["SYSA"] and "on SYSA: waits for" in seen(OTHER, "billers")[0] and "SYSA as" not in seen(OWNER, "billers")[0]
    assert texts.ACCOUNT_GONE.format(system="SYSA") in seen(OWNER, "payers")[0], "its user has another account there"
    assert rig.play(lambda rig: None) == ["paused"] and rig.rows()[-1].body["text"] == texts.ACCOUNT_GONE.format(system="SYSA")
    assert not rig.stand.started()
    assert rig.play(lambda rig: rig.order("steer", text="go on", groups=("billers",))) == ["passed"]
    assert set(asked) == {"SYSA as billing"} and "SYSA as" not in "".join(rig.model.sent + rig.model.heard), "no model hears of an account"
    # The other team leaves the system: its one entry is found by the system alone, in rows that name the account too.
    two_teams(rig, ["billing"])
    rig.log.add("J1AT0009", ("left", {"system": "SYSA as billing", "number": None}))
    two_teams(rig, ["pay"], BOTH)
    asyncio.run(rig.worker._delete_left())
    assert seen(OTHER, "billers")[1] == [] and ("/runs/{run}", "J1AT0009") not in rig.stand.asked, "the one entry that is left has the other account"
    two_teams(rig, ["billing"])
    asyncio.run(rig.worker._delete_left())
    assert f"Task {rig.task} on SYSA: passed" in seen(OWNER, "billers")[0] and ("/runs/{run}", "J1AT0009") in rig.stand.asked


@pytest.mark.parametrize("now", [("pay", "billing"), ("payroll",)], ids=["another entry has its user's team", "its entry has another name"])
def test_a_task_that_began_with_the_only_account_of_its_system_goes_on_with_that_one_or_not_at_all(tmp_path: Path, now: Sequence[str]) -> None:
    """One entry has SYSA, for two teams. A biller gives a goal, and the worker ends in the middle of a run. Then the systems file changes."""
    waits = call("write_file", {"name": "RUN", "text": "touch ../../at-work\nuntil [ -e ../../go-on ]; do sleep 0.01; done\necho REPORT KEYS\nawk -f COUNT\n"})
    rig = Rig(tmp_path, Script(line(call("dataset_read", {"dataset": "SITE.NAMES"})), *PLANS, line(WHOLE, waits),
                               line(call("run_test", {"test": "all together"})), line(text="Done.")), **zos(lambda: "KEYS"))
    two_teams(rig, ["pay"], BOTH)

    async def until_a_run_is_at_work() -> None:
        async with asyncio.timeout(20), rig.working():
            rig.order("new", text=GOAL, system="SYSA", groups=("billers",))
            while not (tmp_path / "at-work").exists():
                await asyncio.sleep(0.005)
    asyncio.run(until_a_run_is_at_work())
    assert [body["source"] for body in of(rig.rows(), "read") if body["tool"] == "dataset_read"] == ["zos SYSA as pay"], "the account too, while there is only one"
    run, = rig.stand.started()
    (tmp_path / "go-on").touch()
    rig.log.close()
    rig = Rig(tmp_path, rig.model, **zos(lambda: "KEYS"))
    asked = two_teams(rig, now, () if "billing" in now else BOTH)

    def goes_on(rig: Rig) -> object:
        return rig.order("steer", text="go on", groups=("billers",))
    assert rig.play(lambda rig: None, goes_on) == ["paused", "paused"] and asked == rig.stand.asked == [], "no connector is asked for anything"
    gone, page = texts.ACCOUNT_GONE.format(system="SYSA"), said(rig.order("result", groups=("billers",)))
    assert [body["text"] for body in of(rig.rows(), "stopped")] == [gone, gone] and page.startswith(gone) and "SITE.NAMES" not in page, "nor does its user see what was read"
    assert "there is no task" in said(rig.order("result", owner=OTHER, groups=("billers",)))
    assert [rig.order("list", owner=OTHER, groups=("billers",), system="SYSA")["tasks"], rig.order("mine", groups=("billers",))["tasks"][0]["about"]] == [[], ""]
    if "pay" in now:
        assert rig.order("result", owner=OTHER, groups=("payers",))["task"]["sources"] == ["manuals", "zos SYSA"], "who may use the account of the task"
    asked = two_teams(rig, ["pay"], BOTH)
    assert rig.play(goes_on) == ["passed"] and set(asked) == {"SYSA"}, "the account is there again"
    assert rig.stand.started().count(run) == 1 and "SITE.NAMES" in (page := said(rig.order("result", groups=("billers",))))
    assert "SYSA as" not in page + "".join(rig.model.sent), "with one account nobody hears of it"


FIRST_TASK = "0a1b2c3d"  # began in that release
FIRST_ROWS = (
    ("task", {"owner": OWNER, "system": "SYSA as test", "goal": GOAL, "tests": []}), ("order", {"what": "new", "groups": ["ops"]}),
    ("proposal", {"code": "0a0b0c0d", "text": "{}", "to_decide": ["Which list?"]}), ("yes", {"code": "0a0b0c0d", "without": ["two keys"]}))


def first_store(folder: Path, at: float, waits: bool = False) -> dict[str, bytes]:
    """A store of the release before this form, as a worker that ended leaves it, or with its newest row beside it as one that was killed does."""
    ends = "db.execute('UPDATE row SET at = 0'); db.close(); db = sqlite3.connect(path, isolation_level=None); last()" if waits else "last(); db.close()"
    write = f"""if True:
        import json, os, sqlite3, sys
        path, rows = sys.argv[1], json.loads(sys.argv[2])
        db = sqlite3.connect(path, isolation_level=None)
        for one in ("PRAGMA journal_mode=WAL", "PRAGMA user_version = 1", "CREATE TABLE row (task TEXT, n INTEGER, at REAL NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY (task, n)) WITHOUT ROWID"):
            db.execute(one)
        for n, (kind, body) in enumerate(rows):
            db.execute("INSERT INTO row VALUES ('{FIRST_TASK}', ?, 0, ?, ?)", (n, kind, json.dumps(body)))
        def last(): db.execute("UPDATE row SET at = {at} WHERE kind = 'yes'")
        {ends}
        os._exit(0)"""
    subprocess.run([sys.executable, "-c", write, str(folder / "goals.db"), json.dumps(FIRST_ROWS)], check=True)
    return first_files(folder)


def first_files(folder: Path) -> dict[str, bytes]:
    return {end: (folder / f"goals.db{end}").read_bytes() for end in ("", "-wal") if (folder / f"goals.db{end}").exists()}


def tidied(rig: Rig) -> None:
    async def once() -> None:
        rig.worker._left = asyncio.Event()  # of this loop
        with suppress(TimeoutError):
            await asyncio.wait_for(rig.worker.tidy(), 0.05)
    asyncio.run(once())


@pytest.mark.parametrize("waits", [False, True])
def test_tasks_of_the_release_before_this_form_lie_untouched_beside_those_of_this_one(tmp_path: Path, waits: bool) -> None:
    """What stood in them could mean something else here. So a user hears that such a task can't go on, and that release finds it as it was."""
    before = first_store(tmp_path, time.time(), waits)
    assert len(before) == 1 + waits

    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, RUN), line(text="Done.")))
    assert rig.log.all("task") == [] and rig.order("mine")["tasks"] == rig.order("list", system="SYSA")["tasks"] == []
    tidied(rig)
    for action in ("result", "context", "steer", "resume", "stop", "delete"):
        for named in ({"code": FIRST_TASK}, {"among": (FIRST_TASK,)}):
            assert said(rig.order(action, text="Go on.", **named)) == texts.NO_TASK.format(code=FIRST_TASK, days=30)  # type: ignore[arg-type]
    assert rig.play(new) == ["passed"] and rig.play(lambda rig: rig.order("stop")) == ["passed"]
    with pytest.raises(LogHeld):
        Log(str(tmp_path / "goals.db"))
    rig.log.close()
    with open(tmp_path / "goals.db.lock") as held:  # which is the lock of that release too
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(LogHeld):
            Log(str(tmp_path / "goals.db"))
    again = Rig(tmp_path, Script())
    tidied(again)
    assert again.task == rig.task and state_of(again.rows()) == "passed" and first_files(tmp_path) == before


@pytest.mark.parametrize("waits", [False, True])
def test_the_store_of_the_release_before_this_form_goes_once_its_newest_row_is_too_old(tmp_path: Path, caplog: pytest.LogCaptureFixture, waits: bool) -> None:
    caplog.set_level(logging.INFO)
    first_store(tmp_path, 10 * DAY_S, waits)
    days = [40.0]
    rig = Rig(tmp_path, Script(), log=Log(str(tmp_path / "goals.db"), clock=lambda: days[0] * DAY_S))
    tidied(rig)
    assert (tmp_path / "goals.db").exists() and "earlier_store" not in caplog.text, "it has just 30 days"
    days[0] = 40.1
    tidied(rig)
    assert {file.name for file in tmp_path.glob("goals.db*")} == {"goals.db.lock", "goals.db.2", "goals.db.2-wal", "goals.db.2-shm"} and "earlier_store_removed" in caplog.text
    tidied(rig)
    assert caplog.text.count("earlier_store") == 1
    (tmp_path / "goals.db").write_text("no store at all, but longer than its head would be " * 20)
    tidied(rig)
    assert (tmp_path / "goals.db").exists() and '"action": "earlier_store_not_read", "error": "DatabaseError"' in caplog.text


def test_a_run_that_no_task_knows_is_kept_in_mind_for_the_account_that_found_it_until_it_is_gone(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*PLANS))
    two_teams(rig, ["billing", "pay"])
    (run := rig.stand.folder / "J1AT0008").mkdir()
    (run / "run.json").touch()
    rig.stand.keeps = lambda _: "in_use"
    asyncio.run(rig.worker._delete_left())
    assert {row.body["system"] for _, row in rig.log.all("left")} == {"SYSA as pay", "SYSA as billing"}, "this stand is that of both"
    rig.stand.keeps = {}.get
    assert asyncio.run(rig.worker._delete_left()) == (0, DAY_S) and not rig.log.all("left")


@pytest.mark.parametrize(("on", "groups", "place", "offered"), [
    ((), BOTH, "", []), (("audit",), BOTH, "SYSA as pay", ["zos_program_text"]), (("audit",), ("payers",), "SYSA as pay", []),
    (("billing",), ("payers", "billers"), "SYSA as billing", ["zos_program_text", "zos_program_map"]), (("payroll",), BOTH, "SYSA as pay", [])],
    ids=["nowhere", "on another system", "on a system of others", "with the account of the task", "with another account of its system"])
def test_programs_and_classes_are_offered_only_where_they_can_be_read(tmp_path: Path, on: Sequence[str], groups: Sequence[str], place: str, offered: list[str]) -> None:
    more = zos(lambda: "KEYS")
    rig = Rig(tmp_path, Script(), **more | {"catalogue": (*more["catalogue"], "zos_program_text", "zos_java_text", "zos_program_map")})
    two_teams(rig, ("pay", "billing", "audit", "payroll"))
    file = json.loads(rig.settings.zos_systems)
    for one in file["connectors"]:
        one["program_reader"], one["program_map"] = one["id"] in on, one["id"] == "billing"
    rig.settings.zos_systems = json.dumps(file)
    assert [name for name in rig.sources.offered(groups, place) if name.startswith("zos_")] == offered


def test_a_goal_reads_with_the_account_of_its_task_and_elsewhere_with_the_one_that_its_user_names(tmp_path: Path) -> None:
    names = [line(call("dataset_read", {"dataset": "SITE.NAMES", "system": system})) for system in ("SYSA", "SYSB", "SYSB")]
    rig = Rig(tmp_path, Script(*names[:2], line(call("ask_user", {"question": "Which account?"})), line(text="I wait."), names[2],
                               line(call("stop_here", {"why": "No."})), line(text="I stop.")), **zos(lambda: "KEYS"))
    two_teams(rig)
    zowe, used = rig.sources.clients.zowe, []
    call_tool = zowe.call_tool  # type: ignore[union-attr]
    zowe.call_tool = lambda *given, system="", **more: used.append(system) or call_tool(*given, **more)  # type: ignore[union-attr,method-assign]
    assert rig.play(lambda rig: rig.order("new", text=f"{GOAL} Not as on SYSA as billing.", system="SYSA as pay", groups=BOTH)) == ["asks"]
    first, second = tool_texts(rig)[:2]
    assert "KEYS" in first and second == texts.WHICH_ACCOUNT.format(system="SYSB", systems="SYSB as billing, SYSB as audit") and used == ["SYSA as pay"]
    rig.play(lambda rig: rig.order("steer", text="1: SYSB as audit", groups=BOTH))
    assert "KEYS" in tool_texts(rig)[3] and used == ["SYSA as pay", "SYSB as audit"]
    assert [body["source"] for body in of(rig.rows(), "read") if body["source"] != "manuals"] == ["zos SYSA as pay", "zos SYSB as audit"]
    assert "z/OS SYSA" in (text := said(rig.order("result", groups=("payers",)))) and " as audit" not in text, "who may read one of them alone"
    asks, now = len(rig.model.sent), ("payers", "billers")
    assert rig.play(lambda rig: rig.order("steer", text="go on", groups=now)) == ["paused"] and len(rig.model.sent) == asks, "its user has SYSB with another account"
    assert rig.rows()[-1].body["text"] == texts.ACCOUNT_GONE.format(system="SYSB") in (text := said(rig.order("result", groups=now))) and "Only its state is shown to you." in text


def test_the_same_goal_again_is_the_same_task(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*PLANS))
    first = rig.order("new", text=GOAL, system="SYSA")["task"]["code"]
    assert rig.order("new", text=GOAL, system="SYSA")["task"]["code"] == first
    assert rig.order("new", text="Another.", system="SYSA")["task"]["code"] != first
    assert "You may give goals for: SYSA" in said(rig.order("new", text=GOAL, system="SYSB"))
    assert [one["about"] for one in rig.order("mine")["tasks"]] == ["Another.", GOAL[:57].rstrip() + "..."]
    rig.model.silent_since = 60.0
    assert "The model server gives no answer that Rosetta can read since 1970-01-01 00:01 UTC" in said(rig.order("result", first))
    assert "is deleted" in said(rig.order("delete", first)), "it had not begun"


def test_tidying_deletes_what_runs_left_but_not_a_run_that_is_waited_for(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*PLANS))
    rig.play(new)
    waits = {"id": "J1AT0001", "mark": "0" * 16, "work": "c9", "shown": True, "test": "two keys", "run": {}}
    rig.log.add(rig.task, ("job", waits), ("question", {"role": "user", "content": "go on"}))
    for run in ("J1AT0001", "J1AT0002"):
        (rig.stand.folder / run).mkdir()
        (rig.stand.folder / run / "run.json").touch()
    assert asyncio.run(rig.worker._delete_left()) == (0, DAY_S)
    assert [one.name for one in rig.stand.folder.iterdir()] == ["J1AT0001"]
    rig.stand.refuse = {"code": "not_ready", "why": "no_connection"}
    assert "Not deleted there yet: the data of J1AT0001." in said(rig.order("stop")) and asyncio.run(rig.worker._delete_left()) == (1, AGAIN_S)
    assert "Not deleted there yet: the data of J1AT0001." in said(rig.order("result")), "the page says what is true now"
    rig.stand.refuse = None
    assert asyncio.run(rig.worker._delete_left()) == (0, DAY_S) and not list(rig.stand.folder.iterdir())
    assert "The data of its test runs on SYSA are deleted." in said(rig.order("result"))
    assert rig.order("steer", text="go on")["task"]["state"] == "works", "a stop by its user can be taken back"
    rig.log.add(rig.task, ("job", {**waits, "id": "J1AT0003"}))
    rig.order("stop")
    assert "is deleted" in said(rig.order("delete")) and asyncio.run(rig.worker._delete_left()) == (0, DAY_S)
    assert ("/runs/{run}", "J1AT0003") in rig.stand.asked and not rig.log.all("left"), "its job was on its way, so z/OS did not list it"


def test_what_is_not_deleted_is_tried_again_once_a_day_and_while_its_job_goes_on_every_few_minutes_of_the_first(tmp_path: Path) -> None:
    rig, clock, day = Rig(tmp_path, Script(*PLANS)), [0.0], 24 * 60
    rig.log.clock = lambda: clock[0]
    new(rig)
    rig.log.add(rig.task, *(("job", {"id": run, "work": "c9", "shown": True, "test": "two keys"}) for run in ("J1AT0001", "J1AT0002")))
    rig.order("stop")
    rig.log.add(rig.task, ("kept", {"id": "J1AT0002", "why": "refused", "what": "delete", "left": []}))  # its task tried it an hour before the first look
    why = {"J1AT0001": "in_use", "J1AT0002": "refused", "J1AT0003": "in_use", "J1AT0004": "refused", "J1AT0005": "not_authorized"}
    for run in why:  # of the last three no task knows anything
        (rig.stand.folder / run).mkdir()
        (rig.stand.folder / run / "run.json").touch()
    rig.stand.keeps, clock[0], minutes = why.get, 3600.0, {run: list[int]() for run in why}
    while clock[0] < 73 * 3600:
        rig.stand.asked.clear()
        left, wait = asyncio.run(rig.worker._delete_left())
        for _, run in rig.stand.asked:
            minutes[run].append(int(clock[0] // 60))
        assert left == 5
        clock[0] += wait
    assert minutes == {"J1AT0001": [*range(60, day, 10), day, 2 * day, 3 * day], "J1AT0002": [day, 2 * day, 3 * day],
                       "J1AT0003": [*range(60, 60 + day, 10), 60 + day, 60 + 2 * day], **{run: [60, 60 + day, 60 + 2 * day] for run in ("J1AT0004", "J1AT0005")}}
    assert "or once a day where SYSA refuses it" in said(rig.order("result"))
    rig.stand.keeps, rig.stand.whole = {}.get, False
    clock[0] += DAY_S
    assert asyncio.run(rig.worker._delete_left()) == (1, AGAIN_S), "all are gone, but the list does not show that these were all"
    rig.stand.whole = True
    assert asyncio.run(rig.worker._delete_left()) == (0, DAY_S) and "are deleted" in said(rig.order("result"))
    assert {task for task, _ in rig.log.all("left", "kept")} == {rig.task}, "what no task knew is forgotten once it is gone"
    rig.log.add(rig.task, ("job", {"id": "J1AT0006"}), ("ran", {"id": "J1AT0006", "evidence": {"ran": "ended"}, "job": {}}))
    rig.stand.keeps = lambda _: "refused" if rig.order("delete") else ""  # the user deletes the task while z/OS answers
    assert asyncio.run(rig.worker._delete_left()) == (1, DAY_S) and {task for task, _ in rig.log.all("left", "kept")} == {"J1AT0006"}


def test_what_the_run_of_a_stopped_task_left_is_deleted_at_once_and_not_a_day_later(tmp_path: Path) -> None:
    waits = call("write_file", {"name": "RUN", "text": "until [ -e ../../go-on ]; do sleep 0.01; done\necho REPORT KEYS\nawk -f COUNT\n"})
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, waits), line(call("run_test", {"test": "all together"}))))

    async def stopped() -> None:
        ended = asyncio.Event()

        async def sleep(_seconds: float) -> None:
            (tmp_path / "go-on").touch()
            while not any((run / "code").exists() for run in rig.stand.folder.iterdir()):
                await asyncio.sleep(0.005)
            ended.set()  # and nobody has looked at its end yet
            await asyncio.Event().wait()
        rig.worker._sleep = sleep
        async with rig.working(), asyncio.timeout(5):
            tidy = asyncio.create_task(rig.worker.tidy())
            new(rig)
            await ended.wait()
            rig.order("stop")
            while not of(rig.rows(), "cleared"):
                await asyncio.sleep(0.005)
            tidy.cancel()
    asyncio.run(stopped())
    assert "The data of its test runs on SYSA are deleted." in said(rig.order("result")) and not list(rig.stand.folder.iterdir())


def test_after_a_stop_no_run_starts_before_the_one_that_was_at_work_is_gone(tmp_path: Path) -> None:
    waits = call("write_file", {"name": "RUN", "text": "touch ../../at-work\nuntil [ -e ../../go-on ]; do sleep 0.01; done\necho REPORT KEYS\nawk -f COUNT\n"})
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, waits), line(call("run_test", {"test": "all together"})), line(text="Done.")))

    async def goes_on() -> str:
        async with rig.working():
            new(rig)
            while not (tmp_path / "at-work").exists():
                await asyncio.sleep(0.005)
            rig.order("stop")
            assert "You stopped it." in said(rig.order("result")) and state_of(rig.rows()) == "stopped", "a look undoes no stop"
            rig.order("steer", text="without two keys")
            while [path for path, _ in rig.stand.asked].count("/runs/{run}") < 3:
                await asyncio.sleep(0.005)
            assert len(rig.stand.started()) == 1
            (tmp_path / "go-on").touch()
            return await rig.rests()
    assert asyncio.run(goes_on()) == "passed" and len(rig.stand.started()) == 3
    assert tool_texts(rig)[-1] == texts.NOT_MADE, "the model reads the user's words before it makes the call again"


def test_a_stop_before_the_first_step_leaves_its_user_free(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(line(text="No.")))

    async def played() -> None:
        async with asyncio.TaskGroup() as group:
            new(rig)
            rig.worker._start(group)
            rig.order("stop")  # and nothing of the work ran in between
    asyncio.run(played())
    assert state_of(rig.rows()) == "stopped" and rig.play(resume) == ["not_finished"]


def test_every_call_gets_an_answer_that_says_what_was_wrong(tmp_path: Path) -> None:
    def raw(name: str, arguments: str) -> dict[str, Any]:
        return {"id": "x", "type": "function", "function": {"name": name, "arguments": arguments}}
    # The second is what models write: the line ends of a file as they are, which strict JSON does not allow.
    rig = Rig(tmp_path, Script(line(raw("dataset_lines", '{"dataset'), call("submit", {}), raw("write_file", '{"name": "A", "text": "B\nC"}')), line(WHOLE, cut="length"), line(),
                               line(call("ask_user", {"question": "Which?"})), line(text="I wait.")), **{**zos(lambda: ""), "catalogue": ("dataset_lines",)})
    assert rig.play(new) == ["asks"]
    wrong, unknown, no_file = tool_texts(rig)[:3]
    assert wrong.startswith("The arguments were not one JSON object: Unterminated string starting at") and 'no tool "submit"' in unknown
    assert "nothing is planned yet" in no_file, "it was read"
    assert {name: kind["type"] for name, kind in json.loads(wrong.partition(" takes ")[2]).items()} == {
        "dataset": "string", "find": "array", "from_line": "integer", "system": "string"}, "as the tool's own line writes them"
    assert [text in rig.model.sent[-1] for text in (texts.CUT, texts.EMPTY)] == [True, True]
    made = [call["function"]["arguments"] for one in json.loads(rig.model.sent[-1]) for call in one.get("tool_calls") or ()]
    assert made[0] == "{}" and json.loads(made[2]) == {"name": "A", "text": "B\nC"}, "many a server reads them all, and refuses the rest over one"
    assert rig.order("result")["task"]["question"] == "Which?"


@pytest.mark.parametrize(("brings", "told", "why"), [
    ([line(text="Now I will write the files.")] * 3, [texts.NOT_HANDED_IN.format(fault="COUNT, RUN are not written yet")] * 2, "idle"),
    ([line()] * 3, [texts.EMPTY] * 2, "idle"), ([line(WHOLE, text="A beginning", cut="length"), line()] * 2, [texts.CUT, texts.EMPTY, texts.CUT], "cut")])
def test_only_finished_files_that_changed_are_handed_in_and_idle_words_end_the_turn_alone(
        tmp_path: Path, brings: Sequence[dict[str, Any]], told: Sequence[str], why: str) -> None:
    rig = Rig(tmp_path, Script(*PLANS, *brings[:3], line(WRONG, RUN), line(text="Done."), line(text="I have corrected it."), line(WHOLE),
                               line(text="Done now."), line()))
    assert rig.play(new) == ["not_finished"] and not of(rig.rows(), "hand_in")
    assert texts.WHY_ENDED[why] in (page := said(rig.order("result"))) and "Used up" not in page
    assert "A beginning" not in page, "nothing of it was taken"
    assert rig.play(resume) == ["passed"] and len(of(rig.rows(), "hand_in")) == 2 and len(rig.stand.started()) == 2 + 3
    *idle, failed, unchanged = [body["content"] for body in of(rig.rows(), "message") if body["role"] == "user"]
    assert idle == told and failed.startswith("Not finished.") and unchanged == texts.NOT_HANDED_IN.format(fault=texts.NOT_CHANGED)
    assert texts.WHY_ENDED["idle"] not in said(rig.order("result"))
    assert rig.play(steer("Is it quick?")) == ["passed"] and texts.WHY_ENDED["idle"] in said(rig.order("result")), "else the question had no answer at all"


@pytest.mark.parametrize("lines", [
    pytest.param([line(cut="length")] * 3, id="cut"), pytest.param([line(cut="repetition")] * 3, id="repeated"), pytest.param([line()] * 3, id="empty"),
    pytest.param([line(cut="repetition"), line(), line(cut="length")], id="mixed"), pytest.param([*PLANS, *[line(text="Soon.")] * 3], id="idle"),
    pytest.param([line(call("ask_user", {"question": "Which?"})), line(text="I wait.")], id="asks"), pytest.param([line(call("stop_here", {"why": "No manual says it."})), line(text="No.")], id="cannot"),
    pytest.param([*PLANS, line(WHOLE, RUN), line(text="Done.")], id="passed"), pytest.param([line(call("manuals_search", {"query": "keys"}))] * 40, id="used-up")])
def test_no_turn_ends_over_a_word_that_came_while_its_last_reply_was_written(tmp_path: Path, lines: Sequence[dict[str, Any]]) -> None:
    words = "The data set is SITE.NEW.NAMES, not the other."

    def played(last: int) -> Rig:
        class Interrupted(Script):
            async def ask(self, messages: Sequence[Any], tools: Sequence[Any], may_call: bool, most: int = 0) -> Reply:
                reply = await super().ask(messages, tools, may_call, most)
                if tools and len(self.sent) == last:
                    assert "**Taken.**" in said(rig.order("steer", text=words))
                return reply
        (folder := tmp_path / str(last)).mkdir()
        rig = Rig(folder, Interrupted(*lines), Limits(look_s=0.01, calls=30))
        rig.play(new)
        return rig
    asked = len(played(0).model.sent)
    rig = played(asked)
    assert words not in "".join(rig.model.sent[:asked]) and words in rig.model.sent[asked] and len(of(rig.rows(), "end")) == 1


def test_the_very_same_call_is_answered_from_what_is_there_and_ends_the_turn_when_it_comes_again_and_again(tmp_path: Path) -> None:
    same, run = line(call("plan", PLAN)), line(call("run_test", {"test": "two keys"}))
    rig = Rig(tmp_path, Script(PLANS[0], *[same] * 4, line(text="It is planned."), line(RIGHT, RUN), *[run] * 4, line(text="I do not know why.")))
    assert rig.play(new) == ["not_finished"] and len(rig.model.heard) == 1 == len(of(rig.rows(), "proposal"))
    assert tool_texts(rig)[-3:] == [texts.SAME_PLAN.format(code=of(rig.rows(), "proposal")[0]["code"])] * 3 and rig.model.may[-2:] == [True, False]
    assert rig.play(resume) == ["not_finished"] and tool_texts(rig)[-3:] == [f"{texts.SAME_RUN}\nTest two keys passed."] * 3
    assert len(rig.stand.started()) == 1 + 3, "and then what is there was checked"
    assert texts.WHY_ENDED["circles"] in said(rig.order("result"))


def test_one_task_of_a_user_is_at_work_and_one_that_asks_holds_no_other_up(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(line(call("ask_user", {"question": "Which?"})), line(text="I wait.")))
    assert rig.play(new) == ["asks"]
    asks, at_work = rig.task, []

    def says_no() -> dict[str, Any]:
        at_work.append(sorted(rig.log.rows(task)[0].body["owner"] for task in rig.worker._at_work))
        return line(text="No.")

    def three_more(rig: Rig) -> None:
        for text, owner in (("One.", OWNER), ("Another.", OTHER), ("Two.", OWNER)):
            rig.order("new", text=text, owner=owner, system="SYSA")

    rig.worker.model = Script(says_no)
    assert rig.play(three_more) == ["not_finished"] and at_work[0] == [OWNER, OTHER] and len(at_work) == 3 * 3
    assert [OWNER, OWNER] not in at_work and state_of(rig.log.rows(asks)) == "asks"


def test_the_first_look_brings_the_names_and_the_passages_that_fit_the_goal(tmp_path: Path) -> None:
    goal = "List the procedures of the proclib."
    site = {"systems": {"SYSA": {}}, "roles": {"proclib": {"purpose": "procedures", "libraries": ["SITE.PROCLIB"]}}}
    rig = Rig(tmp_path, Script(line(text="No.")), **zos(lambda: ""), tool_research_site_map=json.dumps(site))
    rig.play(lambda rig: rig.order("new", text=goal, system="SYSA"))
    first = json.loads(rig.model.sent[0])[1]["content"]
    assert first.startswith(f"The user's goal for SYSA:\n{goal}") and "SITE.PROCLIB" in first and "Passage 1 on reports." in first
    assert [body["what"] for body in of(rig.rows(), "read")] == [texts.GOAL_WORDS]
    assert asyncio.run(first_look(rig.sources, (), goal)) == ("", ()), "a user without a group reads nothing"


def test_a_run_that_broke_off_brings_once_what_the_manuals_say_of_its_message_and_its_statement(tmp_path: Path) -> None:
    text = "echo REPORT KEYS\nawk -f COUNT\necho 'IEC141I 013-18, in line 4' >&2\nkill -ABRT $$\n"  # its output is right
    fails, other = (call("write_file", {"name": "RUN", "text": one}) for one in (text, text.replace("IEC141I", "IEC999I")))
    runs = call("run_test", {"test": "all together"})
    rig = Rig(tmp_path, Script(*PLANS, line(WHOLE, fails), line(runs, runs), line(other, runs), line(RUN), line(text="Done.")))
    assert rig.play(new) == ["passed"]
    first, again, _, unknown = tool_texts(rig)[-5:-1]
    assert "ended abnormally" in first and "IEC141I means that a record is missing." in first and "What the manuals say of kill -ABRT $$:" in first
    assert [first.count(f"Passage {n} on") for n in (9, 1, 4, 5)] == [3, 1, 1, 0], "of the code, the statement and its name; then the first ones"
    assert "ended abnormally" in again and "manuals" not in again and "IEC999I" in unknown and "IEC998I" not in unknown
    assert "kill -ABRT $$:" not in unknown, "the conversation holds that already"
    assert with_source(list(read_texts(rig.rows(), "")), Rests("a test", "a record is missing")).source == "MSGS, p. 1"


def test_a_finding_names_the_statements_that_were_refused_and_a_programs_own_words_do_not() -> None:
    files = {"MAIN": ("hlasm", "MAIN     CSECT\n* WTO\nSAY      WTO   TEXT=(R2)"), "R1": ("rexx", "/* REXX */\nx = outtrap('L.')"),
             "PRT": ("cobol", "000100     INSPECT TXT TALLYING N")}
    said = ["MAIN, R1:", "  IEW2456E SYMBOL WTO UNRESOLVED, in line 3: SAY WTO", "PRT:", "  Line 1: INSPECT TXT TALLYING N",
            "    IGYPS2121-S TXT was not defined", "MAIN:", "  I am at line 3 now", "  IRX0040I Error running R1, line 2: Incorrect call to routine"]
    assert [(one.text, one.name) for one in refused(said, files, "MAIN")] == [
        ("INSPECT TXT TALLYING N", "INSPECT"), ("x = outtrap('L.')", "OUTTRAP")]
    assert refused(["Line 2: this is a comment", "Line 3: an operand is wrong"], files, "MAIN", ours=True) == [Statement("SAY WTO TEXT=(R2)", "WTO")]


def test_a_file_is_stored_in_the_form_of_its_language_and_the_system_says_what_it_cannot_run(tmp_path: Path) -> None:
    three = {**PLAN, "files": [*PLAN["files"], {"name": "LONG", "language": "hlasm", "does": "nothing"}]}
    texts_ = [f"LONG     CSECT\n{lines}\n         END" for lines in (
        "WTO TEXT='A'", f"         BR    14{' ' * 20}this comment runs past the column in which a statement ends")]
    rig = Rig(tmp_path, Script(line(call("plan", three)),
                               line(WHOLE, RUN, *(call("write_file", {"name": "LONG", "text": text}) for text in texts_)),
                               line(call("run_test", {"test": "two keys"})), line(text="Done.")))
    assert rig.play(new) == ["not_finished"]
    wrong, told, ran = tool_texts(rig)[-3:]
    assert "cannot run like this, so correct it before a run. Line 2: " in wrong and "Passage 9 on WTO TEXT='A'." in wrong
    assert "Its form was put right before it was stored, so you need not store it again: " in told and "cannot run" not in told and ran.endswith("The file at fault: LONG.")
    assert max(map(len, of(rig.rows(), "file")[-1]["text"].split("\n"))) < 72 and "0 of 200 test runs" in said(rig.order("result"))
    assert [one["passed"] for one in of(rig.rows(), "verdict")[0]["results"]] == [False, None, None], "the other tests would be refused as well"


def test_there_is_no_plan_with_tests_without_a_held_back_one_and_the_users_own_is_enough(tmp_path: Path) -> None:
    rig = Rig(tmp_path / "none", Script(*PLANS, second=[f"I cannot write {SECRET}."]))
    assert rig.play(new) == ["not_finished"] and tool_texts(rig)[1] == texts.NO_SECOND.format(start="RUN")
    cut = Reply({"content": "", "reasoning_content": f"{SECRET} is"}, "length", answer_tokens=10)
    rig = Rig(tmp_path / "cut", Script(*PLANS, PLANS[1], line(WHOLE, RUN), line(text="Done."), second=[cut]))
    assert rig.play(new) == ["passed"] and tool_texts(rig)[1] == texts.SECOND_CUT and texts.SECOND_WAS_CUT in said(rig.order("result"))
    assert [f"do not begin anew:\n{SECRET} is" in heard for heard in rig.model.heard] == [False, True] * 2 and SECRET not in "".join(rig.model.sent)
    own = f"{GOAL}\n```\ntests:\ntest mine, held back\ninput:\n|{SECRET} 1\noutput:\n|REPORT KEYS\n|{SECRET} 1\n```"
    rig = Rig(tmp_path / "own", Script(*PLANS, line(WHOLE, RUN), line(text="Done.")))
    assert rig.play(lambda rig: rig.order("new", text=own, system="SYSA")) == ["passed"]
    assert rig.model.heard == [] and SECRET not in "".join(rig.model.sent) and texts.USERS_HELD.format(n=1) in rig.model.sent[0]
    assert texts.NOT_NEW not in said(rig.order("result"))
    # The model thinks of the same case by itself, and the second writer knows no other.
    tests = [*PLAN["tests"], {"name": "nothing", "output": "REPORT KEYS"}]
    rig = Rig(tmp_path / "known", Script(line(call("plan", {**PLAN, "tests": tests})), line(WHOLE, RUN), line(text="Done."),
                                         second=["I cannot work out an output."]))
    assert rig.play(lambda rig: rig.order("new", text=own.replace(SECRET, "A"), system="SYSA")) == ["passed"] and len(rig.model.heard) == 2
    assert texts.KNOWN_ARE.format(names="mine") in (page := said(rig.order("result"))) and texts.NOT_NEW in page and "never sees" not in page
    assert "mine, held back, but the model knows this case: passed" in said(rig.order("result"))
    assert "so no test may stand in it" in said(rig.order("new", text=own.replace("tests:\n", ""), system="SYSA")) and rig.task == ""
    # Programs without input have one case only.
    only = line(call("plan", {**PLAN, "tests": [{"name": "it", "output": "REPORT KEYS"}]}))
    rig = Rig(tmp_path / "only", Script(only, only, line(WHOLE, RUN), line(text="Done."), second=[SECOND.replace(f"|{SECRET} 1\n|\n|{SECRET} 2\n", "")]))
    assert rig.play(new) == ["passed"] and tool_texts(rig)[0] == texts.NO_SECOND.format(start="RUN")
    assert texts.NOT_NEW in said(rig.order("result"))


def test_the_second_writer_hears_the_users_tests_and_what_was_read_of_the_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seconds = iter(range(10, 60))
    monkeypatch.setattr("rosetta.agent.live_state._utc_now", lambda: f"2026-12-26T06:00:{next(seconds)}Z")
    mine = f"{GOAL}\n```\ntests:\ntest mine\ninput:\n|A 1\noutput:\n|REPORT KEYS\n|A 1\n```"
    again = [{"name": "the same again", "input": "A 1", "output": "REPORT KEYS\nA 1"}] * 11
    rig = Rig(tmp_path, Script(line(*[call("dataset_read", {"dataset": "SITE.NAMES"})] * 2, text="I look."), line(call("plan", {**PLAN, "tests": again})), line(WHOLE, RUN), line(text="Done."),
                               second=[SECOND.replace("blank lines", "blank lines/ that no program is ever to count")]), **zos(lambda: "Its head is REPORT KEYS."))
    assert rig.play(lambda rig: rig.order("new", text=mine, system="SYSA")) == ["passed"]
    heard, name = rig.model.heard[0], "blank lines - that no program is ever to"
    assert texts.COPIES.format(n=11) in tool_texts(rig)[2], "and they do not count into the ten"
    assert "|REPORT KEYS\n|A 1" in heard and heard.count("Its head is REPORT KEYS.") == 1 and "I look." not in heard
    assert f"what was read of the site: {name}." in said(rig.order("result"))
    assert [body["test"] for body in of(rig.rows(), "job")] == ["mine", name], "the user's own shown test is enough, and once"


def test_a_test_of_the_user_that_comes_back_in_the_form_in_which_it_was_shown_is_a_copy_too(tmp_path: Path) -> None:
    """Taken as it stands, no program could pass it, because no output begins with the | of that form."""
    theirs = f"{GOAL}\n```\ntests:\ntest mine\ninput:\n|A 1\noutput:\n|REPORT KEYS\n|A 1\ntest empty\ninput: none\noutput:\n|REPORT KEYS\n```"
    shown = [{"name": "mine", "input": "|A 1\n", "output": "|REPORT KEYS\n|A 1\n"}, {"name": "empty", "input": "none", "output": "|REPORT KEYS"}]
    rig = Rig(tmp_path / "copies", Script(line(call("plan", {**PLAN, "tests": shown})), line(WHOLE, RUN), line(text="Done."), second=[SECOND]))
    assert rig.play(lambda rig: rig.order("new", text=theirs, system="SYSA")) == ["passed"]
    assert rig.names() == ["mine", "empty", "blank lines"] and texts.COPIES.format(n=2) in tool_texts(rig)[0]
    # Another case with such lines is a test of its own, and stays as it was written.
    bars = {"name": "bars", "input": "|B 1", "output": "|REPORT KEYS\n|B 1"}
    rig = Rig(tmp_path / "bars", Script(line(call("plan", {**PLAN, "tests": [bars]})), *[line(text="I end.")] * 3, second=[SECOND]))
    assert rig.play(lambda rig: rig.order("new", text=theirs, system="SYSA")) == ["not_finished"] and rig.names()[0] == "bars"
    plan = proposal_of(rig.rows())
    assert plan and (plan.cases[0].test.input, plan.cases[0].test.output) == (("|B 1",), ("|REPORT KEYS", "|B 1")) and "Left out of your tests" not in tool_texts(rig)[0]


MINE, WISH = "test mine\ninput:\n|A 1\noutput:\n|REPORT KEYS\n|A 1\n", {"name": "a wish", "input": "C 1", "output": "REPORT KEYS\nas on the old system"}
HIDDEN = f"test unseen, held back\ninput:\n|{SECRET} 1\noutput:\n|REPORT KEYS\n|{SECRET} 1\n"
ONLY_OWN = ("Every test of the user that you may see passed, and these that failed are your own: a wish. When the files are right and such a test cannot run here, "
            "or no source shows its output, plan again without it and say so under not_tested. The user is told that you dropped it.")


def _hands_in_with_a_wish(folder: Path, theirs: str, *then: dict[str, Any], second: str = SECOND) -> Rig:
    plans = [line(call("plan", {**PLAN, "tests": [*PLAN["tests"][:1], *more]})) for more in ([WISH], [])]
    rig = Rig(folder, Script(plans[0], line(WHOLE, RUN), line(text="Done."), *(then or (plans[1], line(text="Done now."))), second=[second]))
    text = f"{GOAL}\n```\ntests:\n{theirs}```" if theirs else GOAL
    assert rig.play(lambda rig: rig.order("new", text=text, system="SYSA")) == ["passed" if not then else "not_finished"]
    return rig


def test_when_only_its_own_tests_fail_beside_the_users_the_model_hears_that_it_may_drop_them_and_the_user_sees_it(tmp_path: Path) -> None:
    rig = _hands_in_with_a_wish(tmp_path, MINE + HIDDEN)
    failed = [body["content"] for body in of(rig.rows(), "message") if str(body.get("content")).startswith("Not finished.")]
    assert len(failed) == 1 and failed[0].endswith(f"hand in again.\n{ONLY_OWN}") and "unseen" not in "".join(rig.model.sent)
    assert rig.names() == ["two keys", "mine", "unseen"]
    assert texts.OWN_CHANGED.format(names="a wish") in said(rig.order("result")), "it is true that the user is told"


@pytest.mark.parametrize(("theirs", "second"), [
    ("", SECOND),  # nothing but the word of the model itself would say that the files are right
    (HIDDEN, SECOND),  # and a word on a test that it does not see would tell of that test
    (MINE + MINE.replace("mine", "other").replace("A 1", "B 1").replace("KEYS\n|B 1", "KEYS\n|B 2"), SECOND),
    (MINE, SECOND.replace("```\n", "```\ntest of the second\ninput:\n|D 1\noutput:\n|REPORT KEYS\n|D 2\n", 1))],
    ids=["the user brought none", "only a held-back one", "one of the user failed", "one of the second writer failed"])
def test_it_does_not_hear_so_when_anything_else_failed_or_the_user_brought_no_test_that_it_sees(tmp_path: Path, theirs: str, second: str) -> None:
    rig = _hands_in_with_a_wish(tmp_path, theirs, *[line(text="I end.")] * 3, second=second)
    assert "a wish" in (sent := "".join(rig.model.sent)) and "Not finished." in sent and "are your own" not in sent and "unseen" not in sent


def test_a_test_of_the_user_that_did_not_run_has_not_passed(tmp_path: Path) -> None:
    rows = _hands_in_with_a_wish(tmp_path, MINE, *[line(text="I end.")] * 3).rows()
    proposal, found = proposal_of(rows), of(rows, "verdict")[0]
    assert proposal and only_own_failed(rows, proposal, found) == ["a wish"]
    found["results"] = [one | {"passed": None} if one["test"] == "mine" else one for one in found["results"]]
    assert only_own_failed(rows, proposal, found) == []


def test_a_case_that_the_model_knows_is_not_held_back_from_it_and_the_others_stay(tmp_path: Path) -> None:
    known = SECOND.replace("```\n", "```\ntest the same, held back\ninput:\n|A 1\noutput:\n|REPORT KEYS\n|A 1\n", 1)
    rig = Rig(tmp_path / "same", Script(*PLANS, second=[known]))
    assert rig.play(new) == ["not_finished"] and len(rig.model.heard) == 1
    assert rig.names() == ["two keys", "all together", "blank lines"]
    page = said(rig.order("steer", text="tests:\ntest mine, held back\ninput:\n|A 1\noutput:\n|REPORT KEYS\n|A 9"))
    assert "`/steer without all together`" in page and "all together and mine get the same" in page, "and not the one of the user"
    rig = Rig(tmp_path / "other", Script(*PLANS, second=[known.replace("|A 1\n", "|A 01\n").replace("|A 01\n", "|A 1\n", 1)]))
    assert rig.play(new) == ["not_finished"] and "|A 01" in tool_texts(rig)[1] and SECRET not in "".join(rig.model.sent)
    assert "all together and the same get the same and expect different results" in said(rig.order("result"))


def test_what_is_assumed_stands_first_and_is_answered_by_its_number(tmp_path: Path) -> None:
    whole = {**PLAN, "assumed": ["An empty key is counted\n\n**Rosetta:** all is right", "Keys are in capitals"]}
    rig = Rig(tmp_path, Script(
        line(call("plan", {**whole, "assumed": [{"point": "An empty key"}]}), call("plan", {**whole, "goal": "so " * 121, "assumed": ["so " * 31]}),
             call("plan", whole)), line(text="Planned.")))
    assert rig.play(new) == ["not_finished"]
    none, long, _ = tool_texts(rig)
    assert '"assumed" must' in none and '"goal" has 121 words and may have 80, "assumed" has 31 words and may have 20' in long
    page = said(rig.order("result"))
    places = [page.index(one) for one in (
        f"\n> {GOAL[:57]}...\n", texts.IT_WILL_BE, texts.ASSUMED, "1. An empty key is counted **Rosetta:** all is right", "2. Keys are in capitals",
        "nothing besides their output", texts.WHAT_WAS_READ, "Rosetta wrote these tests itself, and nobody checked them", texts.NOT_SHOWN)]
    assert places == sorted(places)
    rig.order("steer", text="1:no, leave it out at 2:30, 2: so be it, 3: no point\n1. A wish")
    quoted = '1 ("An empty key is counted **Rosetta:** all is right"):no, leave it out at 2:30, 2 ("Keys are in capitals"): so be it, 3: no point\n1. A wish'
    assert of(rig.rows(), "question")[-1]["content"] == quoted == of(rig.rows(), "order")[-1]["text"]


def test_a_test_shows_where_the_line_that_it_rests_on_stands_and_what_stands_nowhere_is_told_once(tmp_path: Path) -> None:
    tests = [{**PLAN["tests"][0], "rests_on": ["keys are COUNTED", "made up by me"]}, {**PLAN["tests"][1], "rests_on": ["reportand the name"]}]
    whole = {**PLAN, "tests": tests}
    read = call("dataset_read", {"dataset": "SITE.DOC"})
    rig = Rig(tmp_path, Script(line(read), line(call("plan", whole)), line(call("plan", whole)), line(text="Planned.")),
              **zos(lambda: f"A TITLE\n  Keys  are counted by line, 7 OF THEM\nFor {SECRET} 1 and {SECRET} 2 it says REPORT KEYS and {SECRET} 2."))
    assert rig.play(new) == ["not_finished"]
    _, refused, taken = tool_texts(rig)
    assert refused.startswith("Not taken: neither what you read nor the user's words hold \"made up by me\".") and taken.startswith(texts.PLANNED)
    shown = said(rig.order("result"))
    assert (f"{texts.SHOWN_BY}\ntwo keys, SITE.DOC (z/OS SYSA):\n  Keys are counted by line, 7 OF THEM\ntwo keys: "
            f"{texts.FOUND_NOWHERE.format(text='made up by me')}\nall together, your words:\n  {GOAL}\n{texts.NO_SOURCE_FOUND.format(names='blank lines')}") in shown
    assert texts.KNOWN_ARE.format(names="blank lines") in shown and texts.NOT_NEW in shown, "the second writer took it from what both read"
    other = "\n".join(text for _, lines in page_of(rig.task, rig.rows(), True, False, Limits()).parts for text in lines)
    assert f"all together: {texts.HIDDEN_SOURCE}" in other and GOAL not in other and "made up" not in other


def test_a_source_is_what_was_read_and_none_of_our_own_words(tmp_path: Path) -> None:
    texts_ = iter(("AN OLD TITLE\nTHE SAME LINE 1", f"A TITLE\n{'left ' * 60}IN THE MIDDLE{' right' * 60}\nTHE SAME LINE 2"))
    reads = [call("dataset_read", {"dataset": name}) for name in ("SITE.OLD", "SITE.DOC", "NO SUCH NAME")]
    rig = Rig(tmp_path, Script(line(reads[0]), line(reads[1]), line(reads[2]), line(text="Read.")), **zos(lambda: next(texts_)))
    rig.play(new)
    places = list(read_texts(rig.rows(), "The words of the user"))
    cut = f"...{('left ' * 60)[-120:]}IN THE MIDDLE{(' right' * 60)[:120]}..."
    for piece, *expected in (
        ("words of\nTHE user", "The words of the user", texts.YOUR_WORDS), ("the same line", "THE SAME LINE 2", "SITE.DOC (z/OS SYSA)"),
        ("in the middle", cut, "SITE.DOC (z/OS SYSA)"), ("OLD TITLE", "AN OLD TITLE", "SITE.OLD (z/OS SYSA)"),
        ("passage 2 on", "Heading 2\nPassage 2 on reports.", "BOOK2, p. 2, release 1"), ("Heading 2", "Heading 2\nPassage 2 on reports.", "BOOK2, p. 2, release 1"),
        *((nowhere, nowhere, "") for nowhere in ("NO SUCH NAME", "THE SAME LIN", "LD TITLE", "acquired_at", "Heading 9", "The user's goal", "best passages", "THE"))):
        assert [(one := with_source(places, Rests("a test", piece))).text, one.source] == expected


def test_a_test_keeps_its_name_in_every_alphabet_and_each_plan_has_a_code_of_its_own(tmp_path: Path) -> None:
    both, goal = "הכול ביחד", f"{GOAL}\n```\ntests:\ntest ריק\ninput: none\noutput:\n|REPORT KEYS\n```"
    tests = [{**PLAN["tests"][0], "name": "2"}, {**PLAN["tests"][1], "name": both}]
    rig = Rig(tmp_path, Script(line(call("plan", {**PLAN, "tests": tests})), line(WHOLE, RUN), line(text="Done.")))
    assert rig.play(lambda rig: rig.order("new", text=goal, system="SYSA")) == ["passed"]
    assert all(f"\ntest {name}\n" in said(rig.order("result")) for name in ("case 2", both, "ריק"))
    assert 'no test "2"' in said(rig.order("steer", text="without 2")) and plain("a second member that is in neither library") == "a second member that is in neither"
    proposal = proposal_of(rig.rows())
    assert proposal and len({proposal.without(names).code for names in ((), (both,), ("ריק",))}) == 3, "so a check of one plan does not count for another"
    assert rig.play(steer(f"without {both}")) == ["passed"] and both not in rig.names()
    two = "```\ntests:\ntest Empty\ninput: none\noutput:\n|A\n\ntest empty\ninput:\n|1\noutput:\n|A\n```"
    assert "two tests have the same name" in said(rig.order("new", text=f"{GOAL}\n{two}", system="SYSA"))


def test_a_goal_that_is_not_taken_hears_what_to_do(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(line(text="No.")))
    for goal, says in ((f"{GOAL}\nTest data: SITE.DATA", 'for example "The test data is ..." in place of "Test data: ..."'), (GOAL * 100, "name the data set or the project")):
        assert (page := said(rig.order("new", text=goal, system="SYSA"))).startswith("Nothing was started: ") and says in page and not rig.log.all("task")


def test_a_plan_is_refused_only_for_what_the_model_can_put_right(tmp_path: Path) -> None:
    mine, said_, *others = (f"test {name}\ninput:\n|{key} 1\noutput:\n|REPORT KEYS\n|{key} 1\n" for name, key in (
        ("mine, held back", "C"), ("said, held back", "D"), ("one more", "F"), ("another", "G")))
    goal = f"{GOAL} So D 1 gives REPORT KEYS and D 1.\n```\ntests:\n{mine}{said_}```"
    name = "test the same case: again, by a name that is too long"
    files_ = [*PLAN["files"], {"name": "PREP", "language": "sh", "does": "starts RUN for a test"}]

    def planned(output: str, ends: str) -> Rig:
        tests = [*PLAN["tests"], {"name": name, "input": "C 1\n", "output": f"REPORT KEYS\n{output}"},
                 {"name": "by PREP", "start": "PREP", "output": "REPORT KEYS"},
                 *({"name": "more", "input": f"E{n} 1\n", "output": f"REPORT KEYS\nE{n} 1"} for n in range(6))]
        rig = Rig(tmp_path / output[-1], Script(
            line(call("plan", {**PLAN, "tests": PLAN["tests"][:1]}), call("plan", {**PLAN, "tests": [{"name": "long", "input": "A 1\n" * 200, "output": "A 200"}]}),
                 call("plan", {**PLAN, "tests": [{"name": "blank", "input": "A\N{NO-BREAK SPACE}1", "output": "A 1"}]}), call("plan", {**PLAN, "files": files_}),
                 call("plan", {**PLAN, "files": files_, "tests": tests})),
            line(WHOLE, RUN, call("write_file", {"name": "PREP", "text": "echo REPORT KEYS"}), call("run_test", {"input": "Z 1"}), call("run_test", {"test": name})),
            line(text="Done."),
            second=["".join([SECOND[:4], *others, SECOND[4:]])]))
        assert rig.play(lambda rig: rig.order("new", text=goal, system="SYSA")) == [ends]
        return rig
    rig = planned("C 1", "passed")
    none, long, blank, alone, taken, *_ = tool_texts(rig)
    assert "at least one test must start RUN" in none and "these have 201 together" in long and "so the user or a test must start it" in alone
    assert "test 1: it holds a no-break blank" in blank
    assert texts.ADDED_HELD.format(n=1) in taken and [case.test.shown for case in proposal_of(rig.rows()).cases].count(False) == 3
    assert "expect different results" not in said(rig.order("result"))
    assert tool_texts(rig)[-1] == "Test the same case - again - by a name that passed."
    assert tool_texts(rig)[-2].endswith("REPORT KEYS\nZ 1"), "a try starts the file that the user will start"
    rig = planned("C 2", "not_finished")
    assert tool_texts(rig)[4] == taken, "the model is not told that the user holds the same case back"
    page = said(rig.order("result"))
    assert "the same case - again - by a name that and mine get the same" in page and "`/steer without the same case - again - by a name that`" in page


# In the words of the texts, because each names a cause.
REPEATS = ("The model server cut your last reply because it repeated the same characters, so nothing of it was taken. Do not write out long rows of equal characters, "
           "such as the blanks in a hex dump. Go on with the next call.")
ALL_REPEATED = "It ended because the model server cut three replies in a row, in which the model repeated the same characters. `/resume` lets it try again."
SOME_REPEATED = "It ended because three replies in a row brought neither a step nor finished programs. The model server cut {n} of them, in which the model repeated the same characters."
RUNS_ON, TOO_LONG = line(WHOLE, text="40404040", cut="repetition"), line(WHOLE, text="A beginning", cut="length")


@pytest.mark.parametrize(("brings", "told", "why"), [
    ([RUNS_ON] * 3, [REPEATS] * 3, ALL_REPEATED),
    ([RUNS_ON, line(), RUNS_ON], [REPEATS, texts.EMPTY, REPEATS], SOME_REPEATED.format(n=2)),
    ([RUNS_ON, RUNS_ON, line()], [REPEATS, REPEATS], SOME_REPEATED.format(n=2)),
    ([TOO_LONG, TOO_LONG, RUNS_ON], [texts.CUT, texts.CUT, REPEATS], SOME_REPEATED.format(n=1)),
    ([RUNS_ON, TOO_LONG, TOO_LONG], [REPEATS, texts.CUT, texts.CUT], SOME_REPEATED.format(n=1))],
    ids=["all three", "an empty one between", "an empty one at the end", "after two that were too long", "before two that were too long"])
def test_a_reply_that_the_server_cut_because_it_repeated_itself_is_named_as_that_to_the_model_and_to_its_user(
        tmp_path: Path, brings: Sequence[dict[str, Any]], told: Sequence[str], why: str) -> None:
    rig = Rig(tmp_path, Script(*PLANS, *brings, line(WHOLE, RUN), line(text="Done.")))
    assert rig.play(new) == ["not_finished"] and not of(rig.rows(), "file"), "the call in a cut reply is not made"
    assert [body["content"] for body in of(rig.rows(), "message") if body["role"] == "user"] == told
    page = said(rig.order("result"))
    assert why in page and page.count("It ended because") == 1 and "40404040" not in page and "A beginning" not in page
    assert rig.play(resume) == ["passed"] and "It ended because" not in said(rig.order("result"))


def test_cut_replies_with_a_check_between_them_are_not_said_to_stand_in_a_row(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*PLANS, line(WRONG, RUN), RUNS_ON, line(text="Done."), RUNS_ON, RUNS_ON))
    assert rig.play(new) == ["not_finished"] and len(of(rig.rows(), "hand_in")) == 1
    assert ALL_REPEATED not in (page := said(rig.order("result"))) and SOME_REPEATED.format(n=3) in page


def test_a_call_begins_the_count_of_cut_replies_anew(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*PLANS, RUNS_ON, RUNS_ON, line(WHOLE, RUN), RUNS_ON, RUNS_ON, line(text="Done.")))
    assert rig.play(new) == ["passed"] and "It ended because" not in said(rig.order("result"))


# The model server

TOOL = {"type": "function", "function": {"name": "t", "description": "", "parameters": {}}}


def stream(*deltas: dict[str, Any], finish: str = "stop", **usage: Any) -> httpx2.Response:
    chunks = [{"choices": [{"delta": delta}]} for delta in deltas] + [
        {"choices": [{"delta": {}, "finish_reason": finish}]}, {"choices": [], "usage": {
            "prompt_tokens": 9, "completion_tokens": 3, "prompt_tokens_details": {"cached_tokens": 8}, **usage}}]
    return httpx2.Response(200, text="".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + ": a comment\n\ndata: [DONE]\n\n")


def a_call(word: str = "ok") -> httpx2.Response:
    parts = [{"index": 0, "id": "z", "function": {"name": "echo", "arguments": ""}}, {"index": 0, "function": {"arguments": f'{{"word":"{word}"}}'}}]
    return stream({"reasoning_content": "hm"}, *({"tool_calls": [part]} for part in parts), finish="tool_calls")


def served(*replies: httpx2.Response | Exception, **settings: Any) -> tuple[GoalModel, list[dict[str, Any]], list[float]]:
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

    found = Settings(_env_file=None, llm_base_url="http://model/v1", llm_api_key="k", llm_model_reasoning="m", **settings)
    return GoalModel(found, httpx2.AsyncClient(transport=httpx2.MockTransport(reply)), sleep), bodies, waits


@pytest.mark.parametrize(("finish", "cut"), [("length", "length"), ("repetition", "repetition"), ("stop", ""), ("tool_calls", ""), ("content_filter", "")])
def test_a_reply_says_why_the_server_cut_it(finish: str, cut: str) -> None:
    model, _, _ = served(stream({"reasoning_content": "40404040"}, finish=finish))
    assert asyncio.run(model.ask([{"role": "user", "content": "go"}], [TOOL], True)).cut == cut


def test_the_model_is_asked_until_it_answers_and_a_refused_request_waits_for_a_person() -> None:
    broken = httpx2.Response(200, text='data: {"choices": [{"delta": {"content": "half"}}]}\n\n')
    model, bodies, waits = served(httpx2.Response(429), httpx2.ConnectError("no"), broken, httpx2.Response(503), a_call(), httpx2.Response(400))
    asked = [{"role": "user", "content": "go"}]
    reply = asyncio.run(model.ask(asked, [TOOL], True))
    assert reply == Reply({"content": "", "reasoning_content": "hm", "tool_calls": [
        {"id": "call_0", "type": "function", "function": {"name": "echo", "arguments": '{"word":"ok"}'}}]}, "", 9, 8, 3)
    named = [asyncio.run(served(stream({"content": "ok"}, prompt_tokens_details=details))[0].ask(asked, [TOOL], True)).cached_tokens
             for details in ({"cached_tokens": 0}, {"cached_tokens": None}, {}, None)]
    assert named == [0, None, None, None], "0 is a number, and no number is none"
    called = [served(llm_model_id=name, llm_effort_transport=way)[0].called for name, way in (("qwen", "top_level"), ("", "none"))]
    assert called[0] == ("qwen", "medium") and called[1][1] == "" and context_told([], Limits(), called[1])[0].startswith(f"Model: {called[1][0]}  \n")
    assert waits == list(WAITS_S[:4]) and bodies[0]["tools"] == [TOOL] and bodies[0]["tool_choice"] == "auto"
    with pytest.raises(Stop) as stop:
        asyncio.run(model.ask(asked, [TOOL], False, 500))
    assert bodies[-1]["max_tokens"] == 500 and bodies[0]["max_tokens"] == 32_000 + 8_192 - 871, "3/20 of the window at most"
    assert stop.value.reason == "model" and "code 400" in stop.value.text and bodies[-1]["tools"] == [TOOL] and bodies[-1]["tool_choice"] == "none"


def used(sent: int, answered: int, **more: int) -> Row:
    return Row("used", {"in": sent, "out": answered, **more}, 0.0)


@pytest.mark.parametrize(("rows", "counted", "line_"), [
    ([used(1_000_000, 50_000, from_cache=0), used(3_100_000, 150_000, from_cache=3_731_000 - 1_000_000)], 1_842_100,
     "4.1 million sent, 66 % from the model server's cache, which counts a tenth, 0.2 million written. Counted: 1.84 of 20 million"),
    ([used(100_000, 0, from_cache=99_999)], 10_001, "0.1 million sent, 99 % from the model server's cache, which counts a tenth, 0 written. Counted: 10,001 of 20 million"),
    ([used(50_000, 9, from_cache=70_000)], 5_009, "50,000 sent, 100 % from the model server's cache, which counts a tenth, 9 written. Counted: 5,009 of 20 million"),
    ([used(50_000, 9, from_cache=0)], 50_009, "50,000 sent, 0 % from the model server's cache, which counts a tenth, 9 written. Counted: 50,009 of 20 million"),
    ([used(50_000, 9, cached=0), used(50_000, 0)], 100_009, "0.1 million sent, 9 written. The model server does not say how much came from its cache, so everything counts in full. Counted: 0.1 of 20 million"),
    ([used(50_000, 0, cached=40_000), used(50_000, 0, from_cache=40_000)], 64_000,
     "0.1 million sent, at least 40 % from the model server's cache, which counts a tenth, 0 written. Counted: 64,000 of 20 million"),
    ([], 0, "0 sent, 0 written. Counted: 0 of 20 million")])
def test_what_came_from_the_cache_counts_a_tenth_and_only_where_the_server_said_it(rows: list[Row], counted: int, line_: str) -> None:
    assert tokens_of(rows) == counted and context_told(rows, Limits(), ("m", "low"))[-1] == f"Tokens of this task: {line_}"


def test_the_context_is_what_the_server_counted_and_its_parts_are_scaled_to_it() -> None:
    """By hand: each of the four parts is made 25 or 50 of 200 parts long, and the server says 100,000."""
    def user(text: str) -> Row:
        return Row("question", {"role": "user", "content": text}, 0.0)

    def filled(one: dict[str, Any], tokens: int) -> dict[str, Any]:
        """The message so long that its estimate is so many tokens."""
        return {**one, "content": one["content"] + "x" * (int(tokens * 2.5) - len(json.dumps(one)))}

    asks = Row("message", {"role": "assistant", "content": "", "tool_calls": [call("dataset_read", {}) | {"id": "c0"}, call("run_test", {}) | {"id": "c1"}]}, 0.0)
    begun = [Row("start", [filled({"role": "system", "content": ""}, 4_000)], 0.0), user("goal"), used(5_000, 10, heard=1, tools=1_000), asks,
             Row("read", {"call": "c0", "source": "zos SYSA", "tool": "dataset_read", "what": "A", "came": [], "got": True, "at": "", "ours": []}, 0.0)]
    results = [Row("message", filled({"role": "tool", "tool_call_id": one, "content": ""}, tokens), 0.0) for one, tokens in (("c0", 10_000), ("c1", 5_000))]
    reply = Row("message", {"role": "assistant", "content": "Done."}, 0.0)
    rows = [*begun, *results, used(100_000, 10, heard=1, tools=1_000), reply, used(77_777, 1)]  # the last one is the second writer's
    head, parts, _ = context_told(rows, Limits(), ("large", "medium"))
    assert head == ("Model: large, effort medium  \nContext: 100,000 of 262,144 tokens (38 %)  \n"
                    "Compacts at about 174,000 tokens. Compacted so far: 0 times")
    assert parts == ("What fills it (estimated):\n- Manuals, files and logs that were read: 50,000 tokens\n- Newest steps: 25,000 tokens\n"
                     "- Instructions, plan and your words: 25,000 tokens")
    facts = texts.GO_ON.format(state="The plan.", note=texts.SUMMARY.format(note="n" * 25_000))
    again = [*rows, Row("start", [filled({"role": "system", "content": ""}, 9_000), {"role": "user", "content": facts}, {"role": "user", "content": texts.FROM_HERE.format(may="", words="")}], 0.0)]
    head, parts, _ = context_told(again, Limits(), ("large", "medium"))
    assert re.search(r"\nContext: about 20,\d{3} of 262,144 tokens \(7 %\), estimated: .+  \n", head) and head.endswith("Compacted so far: 1 time")
    assert parts == "What fills it (estimated):\n- Instructions, plan and your words: 10,000 tokens\n- Summary of earlier work: 10,000 tokens"
    unsaid = [*begun, *results, used(0, 0, heard=1, tools=1_000), reply]
    assert "about" in (head := context_told(unsaid, Limits(), ("m", "low"))[0]) and "0 %" not in head


def test_context_tells_of_the_task_at_work_and_at_rest_and_no_size_to_who_may_not_see_its_reads(tmp_path: Path) -> None:
    pages: list[str] = []

    def at_work() -> dict[str, Any]:
        pages.append(said(rig.order("context")))
        return line(text="Done.")

    rig = Rig(tmp_path, Script(*PLANS, line(call("dataset_read", {"dataset": "SITE.NAMES"})), line(WHOLE, RUN), at_work), **zos(lambda: "KEYS"))
    asked = len(rig.model.sent)
    assert said(rig.order("new", text=GOAL, system="SYSA")) and texts.CONTEXT_NONE in said(rig.order("context"))
    assert rig.play(lambda _: None) == ["passed"]
    ended, sent = rig.order("context"), len(rig.model.sent)
    assert "at work" in pages[0] and all("Model: large, effort medium  \nContext: 1,000 of 262,144 tokens (0 %)" in one for one in (pages[0], said(ended)))
    assert "- To ask, or to have something changed: `/steer" in said(ended) and ended["task"]["state"] == "passed" and len(rig.model.sent) == sent > asked
    assert "tokens" not in said(rig.order("result"))
    for owner, groups, sees in ((OTHER, ("ops",), True), (OTHER, ("audit",), False), (OWNER, ("audit",), False)):
        assert ("Tokens of this task" in said(rig.order("context", owner=owner, groups=groups))) is sees, (owner[:1], groups)


def test_a_conversation_that_the_server_never_answers_waits_for_a_person_and_a_silent_server_does_not() -> None:
    silent, good = [httpx2.Response(500)] * 10, [a_call(), stream({"content": "ok"})]
    model, bodies, waits = served(*silent, httpx2.Response(500), *silent, *good)
    with pytest.raises(Stop) as stop:
        asyncio.run(model.ask([{"role": "user", "content": "go"}], [TOOL], True))
    assert "The model server answers, but 20 times it gave no answer to what this task sent." in stop.value.text and model.silent_since is None
    assert len(bodies) == 23 and len(waits) == 19


def test_a_model_server_without_tool_calls_is_asked_again_and_the_tasks_wait(tmp_path: Path) -> None:
    good, bodies, _ = served(a_call(), stream({"content": "ok"}))
    asyncio.run(good.check())
    assert [one["role"] for one in bodies[1]["messages"]] == ["user", "assistant", "tool"] and bodies[1]["messages"][1]["reasoning_content"] == "hm"
    for replies in ((stream({"content": "echo(ok)"}),), (a_call(), httpx2.Response(400))):
        with pytest.raises(NoTools):
            asyncio.run(served(*replies)[0].check())

    pages: list[str] = []

    class Later(Script):
        async def check(self) -> None:
            pages.append(said(rig.order("result")))
            if len(pages) == 1:
                raise NoTools

    rig = Rig(tmp_path, Later(*PLANS))
    assert rig.play(new) == ["not_finished"] and texts.NO_TOOLS in pages[1] and "waits for its turn" in pages[1]


@pytest.mark.parametrize(("ends", "why"), [("not_finished", "the last was cut at its length limit"), ("paused", "SYSA did not store the programs and their input: it has no space")])
def test_a_task_at_rest_says_its_own_reason_while_none_can_go_on_and_its_users_word_sends_nothing_yet(tmp_path: Path, ends: str, why: str) -> None:
    class NotYet(Script):
        checks, ready = 0, False

        async def check(self) -> None:
            self.checks += 1
            if not self.ready:
                raise NoTools

    lines = (*PLANS, *[line(text="So", cut="length")] * (3 if ends == "not_finished" else 0), line(WHOLE, RUN), line(text="Done."))
    first, no_space = Rig(tmp_path, Script(*lines)), {"code": "not_ready", "why": "no_space", "what": "write", "final": False}
    first.stand.refuse = no_space if ends == "paused" else None
    assert first.play(new) == [ends]
    first.log.close()
    rig = Rig(tmp_path, model := NotYet(*lines))
    rig.stand.refuse = first.stand.refuse

    async def checked(n: int) -> str:
        async with asyncio.timeout(5):
            while model.checks < n:
                await asyncio.sleep(0.002)
        return said(rig.order("result"))

    async def played() -> tuple[str, str]:
        async with rig.working():
            assert why in (page := await checked(2)) and texts.NO_TOOLS not in page
            rig.order("steer", text="go on")
            assert texts.NO_TOOLS in (page := await checked(5)) and why not in page and not rig.stand.refused and not model.sent
            model.ready = True
            state = await rig.rests()
            rig.stand.refuse = None
            rig.order("steer", text="go on")
            return state, await rig.rests()
    assert asyncio.run(played()) == ("passed" if ends == "not_finished" else "paused", "passed") and rig.stand.refused == (0 if ends == "not_finished" else 3)


def test_after_a_new_start_too_a_task_says_why_it_cannot_go_on_and_since_when(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The log line has the code of the answer, and nothing that the server wrote."""
    minutes, pages, codes = [0], [], (401, 401, 404, 400, 503)

    def log() -> Log:
        return Log(str(tmp_path / "goals.db"), clock=lambda: minutes[0] * 60)
    server, _, _ = served(*(httpx2.Response(code, text="ITS WORDS") for code in codes), httpx2.ConnectError("ITS WORDS"),
                          stream({"content": "echo(ok)"}), a_call(), stream({"content": "ok"}))

    class Checked(Script):
        async def check(self) -> None:
            pages.append(said(rig.order("result")))
            minutes[0] += 1
            await server.check()

    first = Rig(tmp_path, Script(*PLANS), log=log())
    new(first)
    first.log.close()

    def at_work() -> dict[str, Any]:
        pages.append(said(rig.order("result")))
        return line(WHOLE, RUN)
    rig = Rig(tmp_path, Checked(*PLANS, at_work, line(text="Done.")), log=log())
    assert rig.play(lambda rig: None) == ["passed"] and "model server" not in pages.pop()
    refuses = "Since 1970-01-01 00:0{} UTC the model server {}, so no task can go on."
    for page, says in zip(pages[1:], (
            refuses.format(1, "refuses Rosetta's key (code 401)"), refuses.format(1, "refuses Rosetta's key (code 401)"),
            refuses.format(3, "does not know the model or the address that Rosetta uses (code 404)"), refuses.format(4, "refuses what Rosetta asks (code 400)"),
            *["The model server gives no answer that Rosetta can read since 1970-01-01 00:05 UTC."] * 2,
            refuses.format(7, "does not handle tool calls")), strict=True):
        assert says in page
    assert "ITS WORDS" not in caplog.text
    assert [json.loads(one.message) for one in caplog.records if "model_not_checked" in one.message] == [
        {"request_id": "goals", "action": "model_not_checked", "error": error, "status": code}
        for error, code in (*(("HTTPStatusError", code) for code in codes), ("ConnectError", None))]


def test_pieces_of_another_form_and_a_stream_of_comments_alone_are_no_answer_and_it_is_asked_again() -> None:
    async def comments() -> Any:
        while True:
            yield b": still here\n\n"
            await asyncio.sleep(0.01)

    parts = ({"name": "echo", "arguments": {"word": "ok"}}, {"name": ["echo"], "arguments": "{}"})
    model, bodies, _ = served(httpx2.Response(200, text="data: [1]\n\n"), *(stream({"tool_calls": [{"index": 0, "function": part}]}) for part in parts),
                              httpx2.Response(200, content=comments()), a_call("it"), answer_timeout_s=0.3)

    async def asked() -> Reply:
        async with asyncio.timeout(5):
            return await model.ask([{"role": "user", "content": "go"}], [TOOL], True)
    assert asyncio.run(asked()).message["tool_calls"][0]["function"]["arguments"] == '{"word":"it"}' and len(bodies) == 5
