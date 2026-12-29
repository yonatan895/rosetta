"""Orders about tasks in the chat (docs/agent.md#goals): which message is one, and a goal from the chat through the worker and back."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import httpx2
import pytest
from starlette.testclient import TestClient

from rosetta.agent import app as app_mod
from rosetta.agent import goal_orders, program_orders
from rosetta.agent.goal_orders import A_PROGRAM
from rosetta.agent.job_orders import Call
from rosetta.coding_loop.agreement import AgreedTest, Agreement
from rosetta.coding_loop.limits import Limits
from rosetta.coding_loop.texts import Yes, told_proposal, told_yes
from rosetta.goals import texts
from rosetta.goals.service import create_app
from rosetta.ports import ChatMessage
from tests.helpers_goals import GOAL, OWNER, SECRET, SYSTEMS, WAY, Rig, Script
from tests.helpers_openwebui import docs_pipe
from tests.test_chat_api import (  # noqa: F401  (fixtures)
    _chat_payload,
    _permit,
    _post_as,
    _shown,
    chat_client,
    tools,
    zos,
)
from tests.test_openwebui_docs_pipe import run_pipe

CODE = "1a2b3c4d"
OFFER = "- To stop it: `/stop`"
TOKEN = "t" * 32


def order(action: str, code: str = "", text: str = "", *, system: str = "", among: tuple[str, ...] = ()) -> goal_orders.Order:
    return goal_orders.Order(action, "me", ("ops",), system, code, text, among)  # type: ignore[arg-type]


FORM = f"{goal_orders.NO_GOAL}\n\n{program_orders.FORM}"
HELP = goal_orders.HELP.format(systems="SYSA", system="SYSA", several="")
TASKS_HOW = goal_orders.TASKS_HOW.format(system="SYSA", systems="SYSA")


@pytest.mark.parametrize(("message", "found"), [
    ("/goal Count the keys.\n\nWhy are there empty lines?", order("new", text="Count the keys.\n\nWhy are there empty lines?", system="SYSA")),
    (" \N{RIGHT-TO-LEFT MARK}/GOAL on sysa: count the `keys`", order("new", text="count the `keys`", system="SYSA")),
    ("/goal ספור את המפתחות", order("new", text="ספור את המפתחות", system="SYSA")),
    ("/goal on SYSB: count", goal_orders.GOAL_NOT_THERE.format(named="SYSB", systems="SYSA")),
    ("/goal", FORM), ("/goal on SYSA", FORM), (f"/goal {'x' * 100_001}", goal_orders.TOO_LONG.format(n=100_001, most=100_000)),
    ("/steer yes, it has 'one'.\nAnd two?", order("steer", text="yes, it has 'one'.\nAnd two?")), (f"/steer {CODE.upper()}: which file?", order("steer", CODE, "which file?")),
    ("/steer", texts.NOTHING_SAID), ("/progress", order("result")), (f"/progress {CODE} on SYSA", order("result", CODE)), ("/resume", order("resume")),
    # Where the chat shows no task and none is named the docs Pipe answers it; one that comes here all the same still reaches no model.
    (f"/context {CODE}", order("context", CODE)), ("/context", order("context")), ("/Context?", HELP),
    ("/resume and sort them", goal_orders.NO_WORDS.format(name="resume", instead=goal_orders.INSTEAD["resume"])),
    (f"/delete task {CODE}.", order("delete", CODE)), ("/delete the old members", goal_orders.NO_WORDS.format(name="delete", instead=goal_orders.INSTEAD["delete"])),
    *((line, order("stop")) for line in ("/stop", "/Stop!", "`/stop`", "/stop\nit changes my data", "/stop it now, what does it do?")),
    (f"/stop {CODE}, or wait for its end?", order("stop", CODE)),
    *((line, HELP) for line in ("/help", "/help me", "/stop?", "/goal ?", "/delete?")),
    ("/tasks on SYSA", order("list", system="SYSA")), ("/tasks on SYSB", TASKS_HOW), ("/tasks of today", TASKS_HOW),
    *((f"/{wrong} it", goal_orders.NO_COMMAND.format(word=wrong, name=right)) for wrong, right in (
        ("gaol", "goal"), ("stpo", "stop"), ("steeer", "steer"), ("delte", "delete"), ("task", "tasks"), ("status", "progress"))),
    # What begins with a slash and is no command is a question like any other, and so is a command that does not stand at the start.
    *((line, None) for line in ("/u/abc/x", "/u/abc/x what is this file?", "/goal.txt is empty", "/stop/x", "/etc is full, what now?", "/S JES3", "please /stop it", "What does /stop do?",
                                "/effort high", "/model", "// EXEC PGM=X", "/* REXX */", "/")),
    (f"please stop my task {CODE}.", order("stop", CODE)), (f"kill {CODE} now, it changes my data!", order("stop", CODE)),
    (f"עצור משימה {CODE}", order("stop", CODE)), (f"stop task {CODE}\nit changes my data", order("stop", CODE)),
    *((line, goal_orders.NOT_ALONE.format(example=f"/stop {CODE}")) for line in (
        f"stop task {CODE}, or wait for its end?", f"stop task {CODE}? It loops", f"cancel {CODE.upper()}?", f"עצור משימה {CODE}, או לחכות?",
        f"Why did you\nstop task {CODE}\nyesterday?")),
    *((line, None) for line in ("Yes, go ahead", f"what is the status of task {CODE}?")),
])
def test_what_a_message_orders(message: str, found: object) -> None:
    before = [ChatMessage(role="assistant", content=OFFER)]
    assert goal_orders.order(message, before, ["SYSA"], "me", {"ops"}) == found


# The lines with a code that the pages and the contract of the release before the commands told a user to write, and what each names now.
FIRST = {
    f"`/steer {CODE}: <your words>`": (f"answer task {CODE}: go on", f"Answer to task {CODE.upper()}: is it the second?", f"answer task {CODE}:\ntests:\ntest a", f"- To go on: `answer task {CODE}: go on`"),
    "it starts at once": (f"agree {CODE}", f"`Agree {CODE}`?", f"I agree to {CODE}.", f"agree {CODE} on SYSA", f"agree {CODE}, but take the newest list", f"- To agree to exactly this: `agree {CODE}`"),
    "`/steer without <names of tests>`": (f"agree {CODE} without two keys, all together", f"If a test is wrong: `agree {CODE} without two keys`", f"agree {CODE} without two keys?"),
    f"`/progress {CODE}`": (f"result of task {CODE}", f"status of my task {CODE} on SYSA?", f"Thanks.\nresult of task {CODE}"), f"`/delete {CODE}`": (f"delete task {CODE}", f"please remove the task {CODE}"),
    f"`/stop {CODE}`": (f"- To stop it: `stop task {CODE}`",)}


@pytest.mark.parametrize(("line", "now"), [(line, now) for now, lines_ in FIRST.items() for line in lines_])
def test_a_line_of_the_release_before_the_commands_is_answered_with_what_takes_its_place(line: str, now: str) -> None:
    found = goal_orders.order(line, [], ["SYSA"], "me", {"ops"})
    assert isinstance(found, str) and now in found and "is a line of an earlier release" in found and "give its goal again with `/goal`" in found
    assert goal_orders.is_command(line) is (CODE in line.lower()), "so without a stream, or with a picture, it reaches no model either"


ON_SYSA = "Show me the tasks on SYSA.\nWhich of them use the most CPU?"  # its started tasks


@pytest.mark.parametrize("message", [
    f"agree {CODE} to what?", "agree 1a2b3c to it", "Agree to the terms of the SMP/E licence", "answer task", "Answer to the operator: go on", f"result of task {CODE} is what kind of code?",
    f"How do I delete task {CODE}?", "delete task TCB1", "new task on CICS: how is one attached?", "New task on SYSA does not start", "new task: how do I attach one?",
    "tasks on SYSA wait for an ENQ, why?", "tasks on SYSA", "List all tasks on sysa?", "tasks on SYSA\nWhat is held?", "What is held?\ntasks on SYSA", ON_SYSA,
    "new task on SYSA", "new task on SYSA: count\nthe keys?", "Start a new task on sysa\nCount?", "משימה חדשה על SYSA: ספור"])
def test_a_question_that_only_begins_like_such_a_line_or_names_no_task_goes_to_the_manuals(message: str) -> None:
    assert goal_orders.order(message, [], ["SYSA"], "me", {"ops"}) is None and not goal_orders.is_command(message)


def test_with_several_systems_a_goal_names_its_own_and_none_is_guessed() -> None:
    def said(message: str) -> object:
        return goal_orders.order(message, [], ["SYSA", "SYSB as pay", "SYSB as audit"], "me", {"ops"})
    systems = "SYSA, SYSB as pay, SYSB as audit"
    assert said("/goal count") == goal_orders.GOAL_WHERE.format(system="SYSA", systems=systems)
    assert said("/goal on sysb as pay count") == order("new", text="count", system="SYSB as pay") and "SYSB as pay" in str(said("/goal on SYSB count"))
    assert said("/goal on SYSC count") == goal_orders.GOAL_NOT_THERE.format(named="SYSC", systems=systems) and "`/goal on SYSA" in str(said("/help"))


def page(state: str, code: str = CODE, goal: str = "Count the keys.", block: str = "```text\n- `/stop 00000000`\n```\n\n", named: bool = False) -> str:
    """An answer about a task, as far as the chat reads it again."""
    head = texts.HEAD.format(code=code, system="SYSA", state=texts.STATES[state], at="now", rests="")
    return f"{head}\n\n> {goal}\n\n{block}" + (goal_orders.with_code(OFFER, code) if named else OFFER)


def lines(*states: str, more: str = "") -> str:
    return goal_orders.MEANT.format(shown="\n\n".join(filter(None, [*(page(state, block="") for state in states), more])))


def steered(text: str) -> goal_orders.Order:
    return order("steer", CODE, text, among=(CODE,))


STOPPED = order("stop", CODE, among=(CODE,))
OLD = "Delete the old members."
MANUALS, OTHER = "The manuals say so.", page("not_finished", "5a6b7c8d", OLD, "")
MINE = "Yes.\ntests:\ntest mine, held back\ninput:\n|WHAT?\noutput:\n|THIS"
LEFT = goal_orders.TESTS_LEFT.format(steer="/steer")
# The pages of the loop for single programs, and what the chat makes of them.
OF_ONE = Agreement("SYSA", "rexx", "Add the numbers in IN.", (AgreedTest("one", ("1",), ("1",)), AgreedTest("two", ("2",), ("2",), shown=False)), 6, 40, 8, 30)
PROPOSED, BEGUN = (program_orders.answer(Call("SYSA", {"action": action}), {"parts": [("say", said)], "at": None}) for action, said in (
    ("program-propose", told_proposal(OF_ONE)), ("program-agree", [told_yes(Yes.STARTED, "SYSA", OF_ONE.code, Limits(), minutes=30)])))
PROGRAM, AT_WORK = (f"{A_PROGRAM[one].format(system='SYSA')}\n\n- `{one} {OF_ONE.code} on SYSA`" for one in ("agree", "stop program"))


@pytest.mark.parametrize(("message", "answers", "found"), [
    *((words, [state], lines(state)) for state in ("works", "not_finished") for words in ("yes, go ahead", "כן", "2: no, leave them out")),
    ("stop it", ["paused"], lines("paused")), ("yes", ["paused", MANUALS], None), ("yes", ["paused", lines("paused")], lines("paused")),
    ("What is a held-back test?", ["works"], None), ("Now something else.\nHow do I sort", ["paused"], None), ("/u/abc/x", ["works"], None),
    *(("yes", [older, newer], lines(more=both)) for older, newer, both in (
        (page("paused"), OTHER, page("not_finished", "5a6b7c8d", OLD, "", named=True)), (OTHER, page("paused"), page("paused", block="", named=True)),
        (PROPOSED, page("paused"), page("paused", block="")))),
    (f"yes, agree {OF_ONE.code}", ["paused", PROPOSED], lines(more=PROGRAM)),
    *((words, ["asks"], steered(words)) for words in ("80", "yes", "1: The title is KEYS.\n2: Stop with 8.", "stop when a key is empty", "x" * 300)),
    ("stop!", ["asks"], lines("asks")), ("What do you mean by a title?", ["asks"], None), ("80", ["asks", MANUALS], None), ("/u/abc/x", ["asks"], None), ("//SYSIN DD *", ["asks"], steered("//SYSIN DD *")),
    *((words, [state], None) for words in ("/effort high", "/model", f"/effort {CODE}") for state in ("asks", "works", "paused")),
    (MINE, ["asks"], steered(MINE)), *((MINE, [state], f"{lines(state)}\n\n{LEFT}") for state in ("not_finished", "works", "passed")),
    (f"/steer {MINE}", ["paused"], order("steer", "", MINE, among=(CODE,))), ("Which tests are there?\ntests:\nIVP", ["passed"], None),
    *((words, [state], STOPPED) for state in ("works", "waits") for words in (
        "stop", "Stop it now, it changes my data!", "please cancel the task", "עצור", "תפסיקי את זה מיד", "stop\nit deletes my members", "Cancel: what does it do", "please /stop it")),
    (f"Stop it, or can I still give you another test?\n{MINE.partition(chr(10))[2]}", ["works"], f"{lines('works')}\n\n{LEFT}"),
    *((words, ["works"], lines("works")) for words in ("stop?", "Stop it? It loops")), *(("go on?", [state], lines(state)) for state in ("stopped", "asks")),
    *((words, [state], None) for words, state in (("Cancel: what does it do?", "works"), ("Stop: when does JES3 take it?", "asks"), ("Cancel: what does CANCEL do in JES3?", "works"), ("עצור: מה זה עושה?", "works"), ("Go on: what does it do?", "stopped"))),
    *((words, ["works"], lines("works")) for words in ("Stop: it loops, what now?", "Stop now! What does it do?", "Stop - why is it still running? Stop it now!",
        "Stop - what are you doing?", "עצור: למה זה עדיין רץ? תעצור!", "Stop - what does it do?", "Stop: what does it do? It hurts my data", "Stop: what does it do? Stop it!", "Stop: what does it do, can you stop it?",
        "Stop: what is it doing, stop?", "עצור: מה זה עושה, תעצור?", "Stop: why is it still running?", "Stop: what are you doing?", "Stop: what does it do?\nStop it now!")),
    *((words, ["stopped"], lines("stopped")) for words in ("Go on: why did you stop? Go on!", "Go on: what does it do, go on?")),
    ("cancel a job in JES3, how?", ["works"], None), ("What do you mean by a title?\ntests:\ntest a, held back", ["asks"], f"{lines('asks')}\n\n{LEFT}"),
    ("stop", ["works", MANUALS], STOPPED), ("cancel a job in JES3", ["works"], lines("works")), ("How do I stop a job?", ["works"], None),
    ("stop", ["works", BEGUN], lines(more=f"{AT_WORK}\n\n{page('works', block='')}")), ("stop", [BEGUN], None), ("stop", ["works", "passed"], None),
    ("stop", ["works", BEGUN, (f"result of program {OF_ONE.code}", MANUALS)], lines("works")),
    ("/stop", [BEGUN], lines(more=AT_WORK)), ("/stop", ["passed", BEGUN], lines(more=AT_WORK)), ("/stop", ["works", BEGUN], order("stop", among=(CODE,))),
    ("/stop", [page("works"), OTHER], order("stop", among=("5a6b7c8d", CODE))), (f"/stop {OF_ONE.code}", [], goal_orders.MEANT.format(shown=f"- `stop program {OF_ONE.code}`")),
    *(("/context", [state], order("context", among=(CODE,))) for state in ("works", "asks", "passed")), ("/context?", ["works"], HELP), ("/context", ["works", MANUALS], order("context", among=(CODE,))),
    ("/context", [BEGUN], order("context")), ("/context", [MANUALS], order("context")),
    ("go on", ["paused"], lines("paused")), ("go on", ["stopped"], lines("stopped")), ("IEC141I", ["stopped"], None), ("thanks", ["passed"], None),
    (f"how about {CODE}", ["works", MANUALS], lines("works")), (f"how is task {CODE}?", ["passed", MANUALS], lines("passed")),
    (f"how is task {CODE[::-1]}?", ["paused", MANUALS], None)])
def test_what_is_meant_for_a_task_of_the_chat_never_goes_to_the_manuals(message: str, answers: list[str | tuple[str, str]], found: object) -> None:
    assert read(message, *answers) == found


def read(message: str, *answers: str | tuple[str, str]) -> object:
    """What the chat makes of a message behind these answers: the readers in the order in which the agent asks them."""
    turns = [one if isinstance(one, tuple) else ("And this?", page(one) if one in texts.STATES else one) for one in answers]
    before = [ChatMessage(role=role, content=text) for turn in turns for role, text in zip(("user", "assistant"), turn, strict=True)]
    return (goal_orders.order(message, before, ["SYSA"], "me", {"ops"}) or program_orders.order(message, before, {"SYSA": ["rexx"]}, "me")
            or goal_orders.meant(message, before, "me", {"ops"}))


def first_page(state: str, *offers: str) -> str:
    return f"**Task {CODE} on SYSA: {state}.** Given 2026-12-20 10:00 UTC.\n\n> Count the keys.\n\n" + "\n".join(f"- {one}" for one in offers)


TO_AGREE, TO_ANSWER, TO_STOP = "To agree to exactly this: `agree 0a0b0c0d`", f"To go on after all: `answer task {CODE}: go on`", f"To stop it: `stop task {CODE}`"


@pytest.mark.parametrize(("message", "answers", "found"), [
    *((words, [first_page("waits for your yes", TO_AGREE, TO_STOP)], goal_orders.FIRST_TASK.format(code=CODE)) for words in ("yes", "go on", "1: no, a key", f"what about {CODE}?", MINE)),
    ("go on", [first_page("stopped", TO_ANSWER)], goal_orders.FIRST_TASK.format(code=CODE)), ("yes", [first_page("passed all agreed tests", TO_ANSWER), MANUALS], None),
    ("80", [first_page("asks you something", TO_ANSWER, TO_STOP)], steered("80")), ("stop", [first_page("at work", TO_STOP)], STOPPED),
    ("/resume", [first_page("waits for your yes", TO_AGREE)], order("resume", among=(CODE,))), ("What is a key?", [first_page("waits for your yes", TO_AGREE)], None),
    *((words, [first_page("at work", TO_STOP), page("paused", "5a6b7c8d", OLD, "")], goal_orders.MEANT.format(shown=page("paused", "5a6b7c8d", OLD, "", named=True)))
      for words in ("go on", f"how are {CODE} and 5a6b7c8d?"))])
def test_under_a_page_of_the_release_before_the_commands_its_task_is_meant_and_no_line_of_it_offered(message: str, answers: list[str], found: object) -> None:
    assert read(message, *answers) == found


TESTS = MINE.partition("\n")[2]  # they hold question marks
ORDERS = {f"stop task {CODE}": f"/stop {CODE}", f"kill {CODE}": f"/stop {CODE}",
          **{line: line for line in (f"agree {OF_ONE.code} on SYSA", f"stop program {OF_ONE.code}", f"delete program {OF_ONE.code}", "stop program on SYSA", "stop program")}}


@pytest.mark.parametrize("mark", ["?", "\N{ARABIC QUESTION MARK}", "\N{FULLWIDTH QUESTION MARK}", "\N{INTERROBANG}"])
def test_a_question_mark_in_the_own_words_of_a_message_lets_no_order_through_wherever_it_stands(mark: str) -> None:
    """The answer is the line to write, and says that tests in the message were not taken. All of the agent's readers are asked. Only "/stop" stops all the same."""
    more = f"or can I still give you another test{mark}"
    stops = {words: lines("works") for words in ("Stop", "Stop it now", "please cancel the task", "תפסיקי את זה")}
    for order_, line in (ORDERS | stops).items():
        shown = line if order_ in stops else f"`{line}"
        pages = ["works"] if order_ in stops else []  # an order gets its line without a page that could show it too
        for text in (f"{order_}{mark}", f"{order_}, {more}", f"{order_} {more}", f"{order_}{mark} It loops.", f'{order_}. The "log" is empty, {more}',
                     f"{order_}\n{more}\nThanks", f"`{order_}{mark}`"):
            for tests in ("", f"\n{TESTS}", f"\n\n{TESTS}\nThanks", f"\n```\n{TESTS}\n```"):
                found = read(text + tests, *pages)
                assert isinstance(found, str) and shown in found, text + tests
                assert ("**The tests in your message were not taken.**" in found) is bool(tests), text + tests
        assert shown in str(read(f"{order_}\n{TESTS}\n{more}", *pages)), "a question below the tests"
        above = read(f"{more}\n{order_}", "works")
        assert line in above or above == lines("works") if isinstance(above, str) else above is None and not re.search("[0-9a-f]{8}", order_), order_
    assert read(f"/stop, {more}", "works") == order("stop", among=(CODE,)) and read(f"/delete{mark}", "stopped") == HELP


def test_a_question_mark_in_a_test_in_code_or_in_a_quotation_does_not_keep_a_task_from_being_stopped() -> None:
    for order_ in (f"stop task {CODE}", "Stop it", f"/stop {CODE}"):
        for more in (', it prints "Continue?"', ", it prints `A?`", "\n> Continue?", "\n```\nA?\n```", f"\n{TESTS}"):
            found = read(order_ + more, "works")
            assert isinstance(found, goal_orders.Order) and (found.action, found.code) == ("stop", CODE), more
            text, _ = goal_orders.answer(found, {"parts": [("say", ["It is stopped."])], "orders": [], "task": {"system": "SYSA"}}, "now")
            assert text.startswith("**The tests in your message were not taken.**") is (TESTS in more) and f"`/steer {CODE}:`" in text or TESTS not in more
    assert isinstance(read(f'stop task {CODE}, הדו"ח נכון? או דו"ח אחר', "works"), str), "a sign within a word begins no quotation"
    assert isinstance(read("new rexx program on SYSA\nWhy does it fail? Add the numbers.", "works"), program_orders.Draft)


def test_of_two_stops_in_one_message_the_one_that_was_left_is_named() -> None:
    for message, left in ((f"stop task {CODE}\nstop task 5a6b7c8d", "/stop 5a6b7c8d"), (f"/stop {CODE} and 5a6b7c8d", "/stop 5a6b7c8d"),
                          (f"/stop {CODE} and program {OF_ONE.code}", f"stop program {OF_ONE.code}"), (f"stop {CODE}, please", "")):
        ordered = goal_orders.order(message, [], ["SYSA"], "me", {"ops"})
        assert isinstance(ordered, goal_orders.Order)
        text, _ = goal_orders.answer(ordered, {"parts": [("say", ["It is stopped."])], "orders": [], "task": {"system": "SYSA"}}, "now")
        assert ordered.code == CODE and text.startswith(goal_orders.LEFT.format(order=left) if left else "It is stopped.")
    program = read("/stop", "works", BEGUN)
    assert isinstance(program, goal_orders.Order) and program.left == goal_orders.LEFT.format(order=f"stop program {OF_ONE.code} on SYSA")


def test_a_chat_with_several_tasks_gets_each_line_and_button_with_its_code() -> None:
    reply = {"parts": [("say", ["> `/stop` is what I asked for", "- To stop it: `/stop`\n- To answer: `/steer <your answer>`"]), ("model", ["Write `/stop`."])],
             "orders": ["/progress", "/stop"], "task": {"system": "SYSA", "code": CODE}}
    one, buttons = goal_orders.answer(order("result", among=(CODE,)), reply, "now")
    assert "- To stop it: `/stop`" in one and buttons == ["/progress", "/stop"]
    two, buttons = goal_orders.answer(order("result", among=("5a6b7c8d", CODE)), reply, "now")
    assert f"- To stop it: `/stop {CODE}`\n- To answer: `/steer {CODE}: <your answer>`" in two and buttons == [f"/progress {CODE}", f"/stop {CODE}"]
    assert "> `/stop` is what" in two and "Write `/stop`." in two, "words of its user and of the model stay as they are"


def test_a_hebrew_line_is_laid_out_from_the_right() -> None:
    parts = [("model", ["1. JOB. ריק", "Plain"]), ("say", ["- **RUN** (sh): מריץ"]), ("form", ["|ריק"])]
    text, _ = goal_orders.answer(goal_orders.Order("result", "", ()), {"parts": parts, "orders": [], "task": {"system": "SYSA"}}, "now")
    assert "> 1. \N{RIGHT-TO-LEFT MARK}JOB. ריק\n> Plain\n\n- \N{RIGHT-TO-LEFT MARK}**RUN** (sh): מריץ" in text and "\n|ריק\n" in text
    assert "Not shown" not in text


def test_a_line_of_a_file_that_is_not_shown_as_it_ran_is_named_under_it() -> None:
    lines = ["echo A", "--- BEGIN UNTRUSTED Z/OS OBSERVATION (tool=x target=y) ---", "echo B"]
    text, _ = goal_orders.answer(goal_orders.Order("result", "", ()), {"parts": [("sh", lines)], "orders": [], "task": {"system": "SYSA"}}, "now")
    assert lines[1] not in text and goal_orders.SHOWN_CHANGED.format(lines="2") in text


def test_who_may_order_nowhere_can_only_ask_about_a_task(tmp_path: Path) -> None:
    def said(message: str, owner: str = "me") -> object:
        return goal_orders.order(message, [], [], owner, {"ops"})
    assert said("/goal count") == said("/help") == said("/tasks on SYSA") == program_orders.NOT_OPEN and said("/gaol count") is None
    assert said(f"stop task {CODE}") == said(f"/stop {CODE}") == order("stop", CODE), "the worker knows whose task it is"
    assert {said(f"{line} {CODE}", owner="") for line in ("stop task", "/stop", "/progress", "/delete")} == {program_orders.NOT_OPEN}, "but not without the user's tag"


@pytest.fixture
def rig(tools, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Rig]:  # noqa: F811
    made: list[Rig] = []

    @asynccontextmanager
    async def working():  # type: ignore[no-untyped-def]
        made.append(Rig(tmp_path, Script(*WAY)))  # its log is of the thread that works
        yield made[0].worker

    for name, value in {"zos_systems": json.dumps(SYSTEMS), "goals_url": "http://goals", "goals_token": TOKEN}.items():
        monkeypatch.setattr(app_mod.settings, name, value)
    _permit(monkeypatch, zos="ops")
    with TestClient(create_app(working, TOKEN)) as service:
        def forward(request: httpx2.Request) -> httpx2.Response:
            reply = service.post(request.url.path, content=request.content, headers=dict(request.headers))
            return httpx2.Response(reply.status_code, content=reply.content)
        monkeypatch.setattr(goal_orders, "client", lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(forward)))
        yield made[0]


def test_strangers_and_faults_get_fixed_words(caplog: pytest.LogCaptureFixture) -> None:
    class Broken:
        async def run(self) -> None:
            await asyncio.Event().wait()

        async def tidy(self) -> None:
            fault = sqlite3.OperationalError(SECRET)
            fault.sqlite_errorname = "SQLITE_FULL"
            raise fault

        async def end(self, tasks: list[asyncio.Task[None]]) -> None:
            tasks[0].cancel()

        def order(self, _order: object) -> None:
            raise RuntimeError(SECRET)

    @asynccontextmanager
    async def working():  # type: ignore[no-untyped-def]
        yield Broken()

    with TestClient(create_app(working, TOKEN), raise_server_exceptions=False) as service:
        def ask(token: str = TOKEN, **more: str) -> httpx2.Response:
            return service.post("/orders", json={"action": "result", "owner": "a" * 64, **more}, headers={"Authorization": f"Bearer {token}"})
        replies = [ask("x"), ask(owner=SECRET), ask(), service.get("/healthz")]
    assert [(one.status_code, one.json()["code"]) for one in replies] == [
        (401, "unauthorized"), (422, "invalid_request"), (500, "internal_error"), (503, "not_working")]
    assert SECRET not in caplog.text + "".join(one.text for one in replies) and '"sqlite": "SQLITE_FULL"' in caplog.text


def test_a_group_that_a_user_lost_ends_for_their_task_at_work_with_whatever_they_send_next(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script())
    app = create_app(rig.working, TOKEN)  # type: ignore[arg-type]
    app.state.worker = rig.worker

    async def send(action: str, *groups: str, **more: str) -> None:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://goals") as client:
            sent = {"action": action, "owner": OWNER, "groups": groups, **more}
            assert (await client.post("/orders", json=sent, headers={"Authorization": f"Bearer {TOKEN}"})).status_code == 200

    for number, (action, more) in enumerate({"mine": {}, "list": {"system": "SYSA"}, "steer": {"code": "0" * 8, "text": "More."}}.items()):
        rig.order("new", text=f"{GOAL}{number}", system="SYSA", groups=("ops", "audit"))
        asyncio.run(send(action, "audit", "more", "ops", **more))
        assert len(rig.log.rows(rig.task, "order")) == 1, "nothing was lost, and a look at a list is no word to a task"
        asyncio.run(send(action, "ops", **more))
        assert rig.log.rows(rig.task, "order")[-1].body["groups"] == ["ops"]


def test_a_goal_goes_from_the_chat_to_programs_and_the_chat_asks_no_model(tools, rig: Rig) -> None:  # noqa: F811
    history: list[dict[str, str]] = []

    def say(message: str, groups: tuple[str, ...] = ("ops",)) -> tuple[str, list[str]]:
        response, prompts = _post_as(tools, list(groups), _chat_payload(message, history=history))
        assert prompts == []
        text, final = _shown(response, True)
        assert final["job"] is True and final.get("goal", False) is (message not in ("yes", "go on", "/help")) and final["citations"] == []
        history.extend([{"role": "user", "content": message}, {"role": "assistant", "content": text}])
        return text, final.get("orders", [])

    def until(state: str) -> tuple[str, list[str]]:
        for _ in range(400):
            if state in (found := say("/progress"))[0]:
                return found
            time.sleep(0.01)
        raise AssertionError(found[0])

    assert "`/goal <what you want to have>`" in say("/help")[0]
    assert say(f"/goal {GOAL}")[1] == ["/progress", "/stop"], "no code is needed where the chat shows one task"
    text, orders = until("passed all tests")
    code = say("/tasks")[1][0].split()[-1]
    assert "```awk\nNF {" in text and "```sh\necho REPORT KEYS" in text and orders == [] and "\n\n[z/OS observation] SYSA:tasks: read from z/OS" in text
    assert SECRET in text and "Rosetta wrote these tests itself, and nobody checked them" in text and f"> {GOAL[:20]}" in text
    assert say("/tasks")[1] == say("my tasks")[1] == say("המשימות שלי")[1] == [f"/progress {code}"]
    assert f"`/progress {code}`" in say("/tasks on SYSA")[0] and len(rig.stand.started()) == 8
    assert say("my tasks", groups=("others",))[1] == [f"/progress {code}"]
    # A second task in the same chat: the page of each names it, and what could mean both does nothing.
    text, orders = say("/goal Another one.")
    other = orders[0].split()[-1]
    assert orders == [f"/progress {other}", f"/stop {other}"] and f"`/steer {other}: <your words>`" in text
    assert "Which task?" in say("/delete")[0] and len(say("/tasks")[1]) == 2
    text = say(f"/stop {other} and {code}", groups=("others",))[0]
    assert "SYSA: stopped.**" in text and goal_orders.LEFT.format(order=f"/stop {code}") in text, "whatever groups its owner has now"
    assert f"`/delete {other}`" in text and "/resume" not in text and say(f"/progress {other}")[1] == [f"/resume {other}"]
    asked, offers = say("go on")
    assert asked.startswith("Nothing was done.") and offers == [] and f"`/resume {other}`" in asked and "SYSA: stopped.**" in asked
    assert "SYSA: stopped.**" not in say("/resume")[0], "the only one that can go on"
    assert "SYSA: stopped.**" in say("Stop it, please!")[0]


def test_context_is_the_tasks_or_the_chats_own_through_the_docs_pipe_and_reaches_no_model(tools, rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    asked: list[bool] = []  # of each message that came to the agent, whether a model had it

    def forward(request: httpx.Request) -> httpx.Response:
        response, prompts = _post_as(tools, ["ops"], json.loads(request.content))
        asked.append(bool(prompts))
        return httpx.Response(200, content=response.content, headers={"content-type": "text/event-stream"})

    def say(chat: list[dict[str, str]], line: str) -> str:
        chat.append({"role": "user", "content": line})
        text, _ = run_pipe(None, transport=httpx.MockTransport(forward), messages=chat)
        chat.append({"role": "assistant", "content": text})
        return text

    monkeypatch.setenv("RAG_GOALS", "true")
    with_task: list[dict[str, str]] = []
    code = re.findall(r"\*\*Task (\w{8}) on SYSA", say(with_task, f"/goal {GOAL}"))[0]
    own, without = "Answer level: medium", [{"role": "user", "content": "What is IEA500I?"}, {"role": "assistant", "content": "A message."}]
    for chat, line in ((with_task, "/context"), (with_task, f"/context {code}"), (without, f"/context {code}"), (without, "/context")):
        shown = say(chat, line)
        assert shown.startswith(f"**Task {code} on SYSA: ") and "\nCompacts at about 174,000 tokens. Compacted so far: 0 times" in shown, line
    assert say([], "/context").startswith(own) and asked == [False] * 5
    monkeypatch.setenv("RAG_GOALS", "")
    assert say(with_task, f"/context {code}").startswith(own) and len(asked) == 5
    # What both say they say alike.
    assert docs_pipe.CONTEXT_FILLS == texts.CONTEXT_PARTS and texts.CONTEXT_ABOUT.endswith(f"({{share}} %){docs_pipe.CONTEXT_ABOUT}")
    assert docs_pipe.CONTEXT_COMPACTS.format(at=1, times="0 times").replace(", live sources not counted", "") == texts.CONTEXT_COMPACTS.format(at=1, n=0, times="times")


@pytest.mark.parametrize("goals", [True, False])
def test_a_command_never_reaches_the_model_of_the_manuals_and_without_goals_it_is_a_question(tools, rig: Rig, monkeypatch: pytest.MonkeyPatch, goals: bool) -> None:  # noqa: F811
    monkeypatch.setattr(app_mod.settings, "goals_url", "http://goals" if goals else "")
    for groups, message in ((["ops"], "/steer"), (["others"], "/goal count"), (None, "/stop"), (["ops"], "/stpo"), (["ops"], f"agree {CODE}"), (["others"], f"answer task {CODE}: Yes.")):
        response, prompts = _post_as(tools, groups, _chat_payload(message))
        assert bool(prompts) is not goals, message
        assert not goals or _shown(response, True)[1]["job"] is True
    assert all(_post_as(tools, ["ops"], _chat_payload(line))[1] for line in ("/u/abc/x what is this file?", "/effort high", ON_SYSA, "tasks on SYSA")), "what is no command of a task passes"
    if goals:
        for line in ("/stop", "/context", f"agree {CODE}", f"result of task {CODE}"):
            response = tools.post("/v1/chat", json=_chat_payload(line, stream=False))
            assert (response.status_code, response.json()["code"]) == (422, "invalid_request")
        monkeypatch.setattr(app_mod.ChatRequest, "images", property(lambda _: ("a picture",)))
        for line in ("/stop", f"answer task {CODE}: go on"):
            assert goal_orders.NO_PICTURE in _post_as(tools, ["ops"], _chat_payload(line))[0].text
