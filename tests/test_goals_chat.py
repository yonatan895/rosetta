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
from tests.test_chat_api import (  # noqa: F401  (fixtures)
    _chat_payload,
    _permit,
    _post_as,
    _shown,
    chat_client,
    tools,
    zos,
)

CODE = "1a2b3c4d"
OFFER = f"- To agree to exactly this: `agree {CODE}`"
TOKEN = "t" * 32


def order(*what: str) -> goal_orders.Order:
    action, system, code, text = (*what, "", "", "")[:4]
    return goal_orders.Order(action, "me", ("ops",), system, code, text)  # type: ignore[arg-type]


@pytest.mark.parametrize(("message", "found"), [
    ("New task on SYSA\nCount the keys.\n\nLeave out empty lines.", order("new", "SYSA", "", "Count the keys.\n\nLeave out empty lines.")),
    ("new task on sysa: count the `keys`", order("new", "SYSA", "", "count the `keys")),
    *((f"משימה חדשה {on}SYSA\nספור את המפתחות", order("new", "SYSA", "", "ספור את המפתחות")) for on in ("ב-", "ב ", "ב", "ל-", "במערכת ", "על ")),
    ("new task\nCount the keys.", program_orders.WHICH.format(example="new task on SYSA", systems="SYSA")),
    ("new task on SYSA started at 10:00\nIEF403I J - STARTED", goal_orders.NO_GOAL.format(system="SYSA") + "\n\n" + program_orders.FORM),
    ("New task on SYSA fails with S0C7, why?", None),
    ("new task on SYSB: count", program_orders.NOT_THERE.format(system="SYSB", systems="SYSA")),
    (f"new task on SYSA\n{'x' * 100_001}", goal_orders.TOO_LONG.format(n=100_001, most=100_000)),
    ("new task on SYSA", goal_orders.NO_GOAL.format(system="SYSA") + "\n\n" + program_orders.FORM),
    ("new task on the board is mine", None),
    (f"agree {CODE.upper()}", order("agree", "", CODE)),
    (f"Agree {CODE} without Blank lines.", order("agree", "", CODE, "Blank lines")),
    (f"agree {CODE} on SYSA", None),  # a program of the other kind
    ("Yes, go ahead", None),
    (f"answer task {CODE}: yes, it has 'one'.\nAnd two.", order("answer", "", CODE, "yes, it has 'one'.\nAnd two.")),
    (f"what is the status of task {CODE} on SYSA?", None),
    (f"status of task {CODE} on SYSA", order("result", "", CODE)),
    (f"please stop my task {CODE}.", order("stop", "", CODE)),
    (f"kill {CODE} now, it changes my data!", order("stop", "", CODE)),
    (f"עצור משימה {CODE}", order("stop", "", CODE)),
    (f"stop task {CODE}\nit changes my data", order("stop", "", CODE)),
    (f"delete task {CODE}", order("delete", "", CODE)),
    (f"status of task {CODE} on SYSA?", order("result", "", CODE)),
    *((line, goal_orders.NOT_ALONE.format(example=f"stop task {CODE}")) for line in (
        f"stop task {CODE}, or wait for its end?", f"Stop task {CODE}: what happens to its data sets then?", f"stop task {CODE}? It loops",
        f"cancel {CODE.upper()}?", f"עצור משימה {CODE}, או לחכות?", f"עצור {CODE}?")),
    *((f"{line}?", goal_orders.NOT_ALONE.format(example=line)) for line in (f"delete task {CODE}", f"agree {CODE} without Blank lines")),
    (f"answer task {CODE}?", None),
    ("tasks on SYSA", order("list", "SYSA")),
    ("tasks on SYSB", None),
    (f"Why did you\nstop task {CODE}\nyesterday?", goal_orders.NOT_ALONE.format(example=f"stop task {CODE}")),
])
def test_what_a_message_orders(message: str, found: object) -> None:
    before = [ChatMessage(role="assistant", content=OFFER)]
    assert goal_orders.order(message, before, ["SYSA"], "me", {"ops"}) == found


def page(state: str, code: str = CODE, goal: str = "Count the keys.", block: str = "```text\n- `agree 00000000`\n```\n\n") -> str:
    """An answer about a task, as far as the chat reads it again."""
    head = texts.HEAD.format(code=code, system="SYSA", state=texts.STATES[state], at="now", rests="")
    return f"{head}\n\n> {goal}\n\n{block}- To agree to exactly this: `agree {code}`"


def lines(*states: str, more: str = "") -> str:
    return goal_orders.MEANT.format(shown="\n\n".join(filter(None, [*(page(state, block="") for state in states), more])))


MANUALS, OTHER = "The manuals say so.", page("proposes", "5a6b7c8d", "Delete the old members.", "")
MINE = "Yes.\ntests:\ntest mine, held back\ninput:\n|WHAT?\noutput:\n|THIS"
# The pages of the loop for single programs, and what the chat makes of them.
OF_ONE = Agreement("SYSA", "rexx", "Add the numbers in IN.", (AgreedTest("one", ("1",), ("1",)), AgreedTest("two", ("2",), ("2",), shown=False)), 6, 40, 8, 30)
PROPOSED, BEGUN = (program_orders.answer(Call("SYSA", {"action": action}), {"parts": [("say", said)], "at": None}) for action, said in (
    ("program-propose", told_proposal(OF_ONE)), ("program-agree", [told_yes(Yes.STARTED, "SYSA", OF_ONE.code, Limits(), minutes=30)])))
PROGRAM, AT_WORK = (f"{A_PROGRAM[one].format(system='SYSA')}\n\n- `{one} {OF_ONE.code} on SYSA`" for one in ("agree", "stop program"))


@pytest.mark.parametrize(("message", "answers", "found"), [
    *((words, ["proposes"], lines("proposes")) for words in ("yes, go ahead", "כן", "2: no, leave them out", "stop it")),
    ("yes", ["proposes", MANUALS], lines("proposes")), ("2: no, leave them out", ["proposes", MANUALS], None), ("yes", ["proposes", lines("proposes")], lines("proposes")),
    ("What is a held-back test?", ["proposes"], None), ("Now something else.\nHow do I sort", ["proposes"], None),
    *((words, [older, newer], lines(more=both)) for words in ("yes", "yes, the first one") for older, newer, both in (
        (page("proposes"), OTHER, f"{OTHER}\n\n{page('proposes', block='')}"), (OTHER, page("proposes"), f"{page('proposes', block='')}\n\n{OTHER}"))),
    *(("yes", [older, newer], lines(more=both)) for older, newer, both in (
        (page("proposes"), PROPOSED, f"{PROGRAM}\n\n{page('proposes', block='')}"), (PROPOSED, page("proposes"), f"{page('proposes', block='')}\n\n{PROGRAM}"))),
    (f"yes, agree {OF_ONE.code}", ["proposes", PROPOSED], lines(more=PROGRAM)),
    *((words, ["asks"], order("answer", "", CODE, words)) for words in ("80", "yes", "1: The title is KEYS.\n2: Stop with 8.", "stop when a key is empty", "x" * 300)),
    ("stop!", ["asks"], lines("asks")), ("What do you mean by a title?", ["asks"], None), ("80", ["asks", MANUALS], None),
    (MINE, ["asks"], order("answer", "", CODE, MINE)), *((MINE, [state], f"{lines(state)}\n\n{goal_orders.TESTS_LEFT.format(code=CODE)}") for state in ("proposes", "works", "passed")),
    (f"answer task {CODE}:\n{MINE}", ["proposes"], order("answer", "", CODE, MINE)), ("Which tests are there?\ntests:\nIVP", ["passed"], None),
    *((words, [state], order("stop", "", CODE)) for state in ("works", "waits") for words in (
        "stop", "Stop it now, it changes my data!", "please cancel the task", "עצור", "תפסיקי את זה מיד", "stop\nit deletes my members", "Cancel: what does it do")),
    (f"Stop it, or can I still give you another test?\n{MINE.partition(chr(10))[2]}", ["works"], f"{lines('works')}\n\n{goal_orders.TESTS_LEFT.format(code=CODE)}"),
    *((words, ["works"], lines("works")) for words in ("stop?", "Stop it? It loops")), *(("go on?", [state], lines(state)) for state in ("stopped", "asks")),
    *((words, [state], None) for words, state in (("Cancel: what does it do?", "works"), ("Stop: when does JES3 take it?", "asks"), ("Cancel: what does CANCEL do in JES3?", "works"), ("עצור: מה זה עושה?", "works"), ("Go on: what does it do?", "stopped"))),
    *((words, ["works"], lines("works")) for words in ("Stop: it loops, what now?", "Stop now! What does it do?", "Stop - why is it still running? Stop it now!",
        "Stop - what are you doing?", "עצור: למה זה עדיין רץ? תעצור!", "Stop - what does it do?", "Stop: what does it do? It hurts my data", "Stop: what does it do? Stop it!", "Stop: what does it do, can you stop it?",
        "Stop: what is it doing, stop?", "עצור: מה זה עושה, תעצור?", "Stop: why is it still running?", "Stop: what are you doing?", "Stop: what does it do?\nStop it now!")),
    *((words, ["stopped"], lines("stopped")) for words in ("Go on: why did you stop? Go on!", "Go on: what does it do, go on?")),
    ("cancel a job in JES3, how?", ["works"], None), ("What do you mean by a title?\ntests:\ntest a, held back", ["asks"], f"{lines('asks')}\n\n{goal_orders.TESTS_LEFT.format(code=CODE)}"),
    ("stop", ["works", MANUALS], order("stop", "", CODE)), ("cancel a job in JES3", ["works"], lines("works")), ("How do I stop a job?", ["works"], None),
    ("stop", ["works", BEGUN], lines(more=f"{AT_WORK}\n\n{page('works', block='')}")), ("stop", [BEGUN], None), ("stop", ["works", "passed"], None),
    ("stop", ["works", BEGUN, (f"result of program {OF_ONE.code}", MANUALS)], lines("works")),
    ("go on", ["paused"], lines("paused")), ("go on", ["stopped"], lines("stopped")), ("IEC141I", ["stopped"], None), ("thanks", ["passed"], None),
    ("yes", ["works"], None), (f"yes, agree {CODE}", ["works", MANUALS], lines("works")), (f"how is task {CODE}?", ["passed", MANUALS], lines("passed")),
    (f"how is task {CODE[::-1]}?", ["proposes", MANUALS], None)])
def test_what_is_meant_for_a_task_of_the_chat_never_goes_to_the_manuals(message: str, answers: list[str | tuple[str, str]], found: object) -> None:
    assert read(message, *answers) == found


def read(message: str, *answers: str | tuple[str, str]) -> object:
    """What the chat makes of a message behind these answers: the readers in the order in which the agent asks them."""
    turns = [one if isinstance(one, tuple) else ("And this?", page(one) if one in texts.STATES else one) for one in answers]
    before = [ChatMessage(role=role, content=text) for turn in turns for role, text in zip(("user", "assistant"), turn, strict=True)]
    return (goal_orders.order(message, before, ["SYSA"], "me", {"ops"}) or program_orders.order(message, before, {"SYSA": ["rexx"]}, "me")
            or goal_orders.meant(message, before, "me", {"ops"}))


TESTS = MINE.partition("\n")[2]  # they hold question marks
ORDERS = {
    f"agree {CODE}": f"agree {CODE}", f"agree {CODE} without Blank lines": f"agree {CODE}", f"stop task {CODE}": f"stop task {CODE}", f"kill {CODE}": f"stop task {CODE}",
    f"delete task {CODE}": f"delete task {CODE}", f"answer task {CODE}: go on": f"answer task {CODE}: go on",
    **{line: line for line in (f"agree {OF_ONE.code} on SYSA", f"stop program {OF_ONE.code}", f"delete program {OF_ONE.code}", "stop program on SYSA", "stop program")}}


@pytest.mark.parametrize("mark", ["?", "\N{ARABIC QUESTION MARK}", "\N{FULLWIDTH QUESTION MARK}", "\N{INTERROBANG}"])
def test_a_question_mark_in_the_own_words_of_a_message_lets_no_order_through_wherever_it_stands(mark: str) -> None:
    """The answer is the line to write, and says that tests in the message were not taken. All of the agent's readers are asked."""
    more = f"or can I still give you another test{mark}"
    stops = {words: lines("works") for words in ("Stop", "Stop it now", "please cancel the task", "תפסיקי את זה")}
    for order_, line in (ORDERS | stops).items():
        state, shown = "stopped" if "go on" in order_ else "works", line if order_ in stops else f"`{line}"
        pages = [state] if order_ in stops else []  # an order gets its line without a page that could show it too
        for text in (f"{order_}{mark}", f"{order_}, {more}", f"{order_} {more}", f"{order_}{mark} It loops.", f'{order_}. The "log" is empty, {more}',
                     f"{order_}\n{more}\nThanks", f"`{order_}{mark}`"):
            for tests in ("", f"\n{TESTS}", f"\n\n{TESTS}\nThanks", f"\n```\n{TESTS}\n```"):
                found = read(text + tests, *pages)
                assert isinstance(found, str) and shown in found, text + tests
                assert ("**The tests in your message were not taken.**" in found) is bool(tests), text + tests
        assert shown in str(read(f"{order_}\n{TESTS}\n{more}", *pages)), "a question below the tests"
        above = read(f"{more}\n{order_}", state)
        assert line in above or above == lines(state) if isinstance(above, str) else above is None and not re.search("[0-9a-f]{8}", order_), order_


def test_a_question_mark_in_a_test_in_code_or_in_a_quotation_does_not_keep_a_task_from_being_stopped() -> None:
    for order_ in (f"stop task {CODE}", "Stop it"):
        for more in (', it prints "Continue?"', ", it prints `A?`", "\n> Continue?", "\n```\nA?\n```", f"\n{TESTS}"):
            found = read(order_ + more, "works")
            assert found == order("stop", "", CODE) and isinstance(found, goal_orders.Order), more
            text, _ = goal_orders.answer(found, {"parts": [("say", ["It is stopped."])], "orders": [], "task": {"system": "SYSA"}}, "now")
            assert text.startswith("**The tests in your message were not taken.**") is (TESTS in more) and f"`answer task {CODE}:`" in text or TESTS not in more
    assert isinstance(read(f'stop task {CODE}, הדו"ח נכון? או דו"ח אחר', "works"), str), "a sign within a word begins no quotation"
    for asks_ in (f"new task on SYSA\nWhy does it fail? {GOAL}", f"answer task {CODE}: which file?", f'answer task {CODE}: go on, it printed "Continue?"'):
        assert isinstance(read(asks_, "works"), goal_orders.Order), "a goal and an answer may ask"
    assert isinstance(read("new rexx program on SYSA\nWhy does it fail? Add the numbers.", "works"), program_orders.Draft)


def test_of_two_stops_in_one_message_the_one_that_was_left_is_named() -> None:
    for message, left in ((f"stop task {CODE}\nstop task 5a6b7c8d", "stop task 5a6b7c8d"), (f"stop {CODE} and 5a6b7c8d", "stop task 5a6b7c8d"),
                          (f"stop {CODE} and program {OF_ONE.code}", f"stop program {OF_ONE.code}"), (f"stop {CODE}, please", "")):
        ordered = goal_orders.order(message, [], ["SYSA"], "me", {"ops"})
        assert isinstance(ordered, goal_orders.Order)
        text, _ = goal_orders.answer(ordered, {"parts": [("say", ["It is stopped."])], "orders": [], "task": {"system": "SYSA"}}, "now")
        assert ordered.code == CODE and text.startswith(goal_orders.LEFT.format(order=left) if left else "It is stopped.")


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
    assert said("new task on SYSA: count") == program_orders.NOT_OPEN and said("new task: count") is None
    assert said(f"stop task {CODE}") == order("stop", "", CODE), "the worker knows whose task it is"
    assert said(f"stop task {CODE}", owner="") == program_orders.NOT_OPEN, "but not without the user's tag"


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

    for number, (action, more) in enumerate({"mine": {}, "list": {"system": "SYSA"}, "agree": {"code": "0" * 8}}.items()):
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
        assert final["job"] is True and final.get("goal", False) is (message not in ("yes", "go on")) and final["citations"] == []
        history.extend([{"role": "user", "content": message}, {"role": "assistant", "content": text}])
        return text, final.get("orders", [])

    def until(state: str) -> tuple[str, list[str]]:
        for _ in range(400):
            if state in (found := say(f"status of task {code}"))[0]:
                return found
            time.sleep(0.01)
        raise AssertionError(found[0])

    orders = say(f"new task on SYSA\n{GOAL}")[1]
    code = orders[0].split()[-1]
    assert orders == [f"result of task {code}", f"stop task {code}"]
    text, orders = until("waits for your yes")
    assert "[z/OS observation]" not in text and SECRET in text and "> I propose this." in text, "nothing came from there yet"
    assert len(orders) == 1 and orders[0].startswith("agree ") and f"`stop task {code}`" in text and not rig.stand.started()
    asked, offers = say("yes")
    assert asked.startswith("Nothing was done.") and f"`{orders[0]}`" in asked and f"> {GOAL[:20]}" in asked and offers == []
    assert say("status of my tasks")[1] == say("המשימות שלי")[1] == [f"result of task {code}"]
    say(orders[0])
    text, orders = until("passed all agreed tests")
    assert "```awk\nNF {" in text and "```sh\necho REPORT KEYS" in text and orders == [] and "\n\n[z/OS observation] SYSA:tasks: read from z/OS" in text
    assert f"`result of task {code}`" in say("tasks on SYSA")[0] and len(rig.stand.started()) == 8
    assert say("my tasks", groups=("others",))[1] == [f"result of task {code}"]
    other, code = code, say("new task on SYSA\nAnother one.")[1][0].split()[-1]
    text = say(f"stop task {code} and {other}", groups=("others",))[0]
    assert "SYSA: stopped.**" in text and goal_orders.LEFT.format(order=f"stop task {other}") in text, "whatever groups its owner has now"
    assert "SYSA: stopped.**" in say("go on")[0] and "SYSA: stopped.**" not in say(f"answer task {code}: go on")[0]
    assert "SYSA: stopped.**" in say("Stop it, please!")[0]
