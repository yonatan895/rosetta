"""Orders for jobs from a chat (docs/agent.md#zos-jobs, ADR-0027): which message is one, who may give one, and that a job is sent once.
The agent, the connector and its FTP session run for real against the stand-in system of test_zos_jobs.py."""

from __future__ import annotations

import contextlib
import json
import socket
import threading

import httpx2
import pytest

from rosetta.agent import app as app_mod
from rosetta.agent import job_orders, reading_age
from rosetta.agent.zowe_mcp import ALLOWLIST, ZoweMCPError, build_zowe_mcp
from rosetta.config import new_http_client
from rosetta.ports import ChatMessage
from tests.helpers_eval_local import silent_port
from tests.helpers_openwebui import docs_pipe
from tests.test_chat_api import (  # noqa: F401  (fixtures)
    _chat_payload,
    _permit,
    _post_as,
    _shown,
    _tool_ask,
    chat_client,
    tools,
    zos,
)
from tests.test_site_map import _settings
from tests.test_zos_jobs import BLOCK, SOURCE, Zos, connector, quick  # noqa: F401  (fixture)

TICKS = "```"
CODE = "A        CSECT\n         DC    C'[1] é'   \n\n         END"
PROGRAM = f"Here is the program:\n\n{TICKS}hlasm\n{CODE}\n{TICKS}\n\nIt does nothing."
LEFT = "[z/OS observation] SYST:J1AA0001: read from z/OS, acquired_at 2026-12-24T10:00:00Z, outcome: complete."
DASM = {"action": "disassemble", "library": "PAY.LOAD", "module": "PAY01"}
PART = {"action": "part", "id": "J1AA0001", "part": "listing", "page": 1}


def asked(message, *before, systems=("SYST",)):
    order = job_orders.read(message, systems)
    if isinstance(order, job_orders.Order):
        order = job_orders.prepare(order, [ChatMessage(role=role, content=text) for role, text in before], systems)
    return (order.system, dict(order.request)) if isinstance(order, job_orders.Call) else order


@pytest.mark.parametrize("message, before, request_", [
    (f"Please assemble this on syst:\n{TICKS}\n{CODE}\n{TICKS}", (), {"action": "assemble", "source": CODE}),
    (f"{chr(0x200F)}assemble it on SYST\n~~~~hlasm\n{TICKS}\n~~~\n~~~~", (), {"action": "assemble", "source": f"{TICKS}\n~~~"}),
    ("assemble that on SYST", [("assistant", f"So:\n\n2. {TICKS}hlasm\n   B  CSECT\n\n         END\n   {TICKS}\n\nDone.")],
     {"action": "assemble", "source": "B  CSECT\n\n      END"}),
    ("assemble that with macro libraries PAY.MAC and SYS1.MACLIB on SYST", [("assistant", PROGRAM)],
     {"action": "assemble", "source": CODE, "macro_libraries": ["PAY.MAC", "SYS1.MACLIB"]}),
    ("assemble block 2 on SYST.", [("assistant", f"{PROGRAM}\n- or\n  {TICKS}\n  B  CSECT\n     END\n  {TICKS}")],
     {"action": "assemble", "source": "B  CSECT\n   END"}),
    ("disassemble member PAY01 of library 'pay.load' on SYST", (), DASM),
    ("Disassemble PAY.LOAD(PAY01), section PAYSUB on SYST", (), DASM | {"section": "PAYSUB"}),
    ("show me the listing of j1aa0001 on SYST", (), PART),
    ("log of J1AA0001 page 3", (), PART | {"part": "log", "page": 3}),
    ("the listing of that job", [("assistant", LEFT)], PART),
    ("result of it", [("assistant", LEFT), ("user", "thanks"), ("assistant", "Welcome.")], {"action": "result", "id": "J1AA0001"}),
    ("jobs on SYST", (), {"action": "jobs"}),
    ("delete J1AA0001 on SYST", (), {"action": "delete", "id": "J1AA0001"}),
])
def test_an_order_is_read_with_its_source_byte_for_byte(message, before, request_):
    assert asked(message, *before) == ("SYST", request_)


@pytest.mark.parametrize("message, before, systems, says", [
    (f"assemble this\n{TICKS}\n{CODE}\n{TICKS}", (), ["SYST"], "On which system? Nothing was sent. There is no default"),
    ("disassemble PAY01 of PAY.LOAD", (), ["SYST", "SYSU"], "one of: SYST, SYSU."),
    ("disassemble PAY01 of PAY.LOAD on SYSA", (), ["SYST"], "SYSA is not a system on which you may run jobs"),
    ("listing of J1AA0001", (), ["SYST", "SYSU"], "On which system is J1AA0001?"),
    ("assemble that on SYST", (), ["SYST"], "holds no code block"),
    ("assemble that on SYST", [("assistant", PROGRAM + PROGRAM)], ["SYST"], "The last answer holds 2 code blocks"),
    ("assemble that on SYST", [("assistant", PROGRAM), ("user", "x"), ("assistant", "No code.")], ["SYST"], "holds no code block"),
    # A block in a list item is one, and what stands between two is none.
    ("assemble that on SYST", [("assistant", (f"1. {TICKS}hlasm\n   ONE      CSECT\n            END\n   {TICKS}\n\nThen the second:\n\n"
                                              f"{TICKS}hlasm\nTWO      CSECT\n         END\n{TICKS}"))], ["SYST"], "The last answer holds 2 code blocks"),
    *[("assemble that on SYST", [("assistant", text)], ["SYST"], "not certain where the code blocks in the last answer") for text in (
        PROGRAM.rpartition(TICKS)[0],
        f"> {TICKS}\n> A  CSECT\n> {TICKS}",
        f"1. {TICKS}\nA  CSECT\n   {TICKS}",
        f"{TICKS}\nA  CSECT{TICKS}\nText\n{TICKS}",
        f"Under\n2. {TICKS}\n   A  CSECT\n   {TICKS}",
        f"Text\n\n     {TICKS}\n     A  CSECT\n     {TICKS}")],
    (f"assemble this on SYST\n> {TICKS}\n> A  CSECT\n> {TICKS}", (), ["SYST"], "not certain where the code blocks in your message"),
    # No source without a code block, and nothing beside the order, a greeting neither.
    (f"assemble this on SYST\n{CODE}", (), ["SYST"], "looks like an order"),
    (f"assemble this on SYST\n{TICKS}\n{CODE}\n{TICKS}\nThanks, Dana", (), ["SYST"], "looks like an order"),
    ("delete J1AA0001 on SYST\n\nThanks", (), ["SYST"], "looks like an order"),
    *[(text, [("assistant", PROGRAM)], ["SYST"], "looks like an order") for text in (
        "Hi, assemble that now on system SYST",
        "assemble that on SYST\n\n - with the payroll macros\n - and show the listing",
        "What does Dana want here?\n\n    Hi, when the change is approved, please send:\n\nassemble this on SYST",
        "Do not send this before the review is done:\n\n    it is only an example\n\nassemble that on SYST")],
    # What a job left is text of the system: a user pastes it, or it is not assembled.
    ("assemble that on SYST", [("assistant", f"{LEFT}\n\n{TICKS}text\n{CODE}\n{TICKS}")], ["SYST"], "shows what a job left on z/OS"),
    (f"assemble this on SYST and tell me the errors\n{TICKS}\n{CODE}\n{TICKS}", (), ["SYST"], "looks like an order"),
    ("assemble that on SYST\nand tell me the errors", [("assistant", PROGRAM)], ["SYST"], "looks like an order"),
])
def test_what_an_order_lacks_is_asked_for_and_nothing_is_sent(message, before, systems, says):
    assert says in asked(message, *before, systems=systems)


def test_an_order_of_who_has_a_system_with_two_accounts_says_which_or_does_nothing():
    """The buttons and older answers name the system alone: then the account stands behind the same id or code in the chat."""
    from rosetta.agent import goal_orders, my_tasks, program_orders

    mine, code = ("SYST as pay", "SYSU", "SYST as billing"), "0123456789ab"
    chat = [("assistant", f"Its id is J1AA0001. Ask: result of J1AA0001 on SYST as billing. Or `stop program {code} on SYST as pay`."), ("assistant", LEFT)]
    before = [ChatMessage(role=role, content=text) for role, text in chat]

    def program(message, before=before):
        found = program_orders.order(message, before, dict.fromkeys(mine, ("rexx",)), "a" * 64)
        return (found.system, found.request["action"]) if isinstance(found, job_orders.Call) else found

    def goal(message):
        found = goal_orders.order(message, before, mine, "me", {"ops"})
        return (found.system, found.text) if isinstance(found, goal_orders.Order) else found

    which = job_orders.ACCOUNT.format(system="SYST", systems="SYST as pay, SYST as billing")
    code_block = f"\n{TICKS}\nSYST AS PAY\n{TICKS}"
    assert asked(f"Assemble this on syst  as Pay.{code_block}", systems=mine) == ("SYST as pay", {"action": "assemble", "source": "SYST AS PAY"})
    assert asked("jobs on SYST as billing", systems=mine) == ("SYST as billing", {"action": "jobs"})
    assert asked("jobs on SYSU", systems=mine) == ("SYSU", {"action": "jobs"})
    for message in (f"assemble this on SYST{code_block}", "jobs on SYST", "disassemble M of A.LOAD on SYST", "result of J1AA0009 on SYST"):
        assert asked(message, *chat, systems=mine) == which, message
    for message in ("result of J1AA0001 on SYST", "listing of that job", "delete J1AA0001 on SYST"):
        assert asked(message, *chat, systems=mine)[0] == "SYST as billing", message
    assert asked("result of J1AA0001", *chat, ("user", "result of J1AA0001 on SYST as pay"), systems=mine)[0] == "SYST as pay", "the last word counts"
    assert program("new rexx program on SYST as pay: add") == program_orders.Draft("SYST as pay", "a" * 64, "rexx", "add")
    assert program(f"stop program {code} on SYST") == program(f"stop program {code} on SYST as pay") == ("SYST as pay", "program-stop")
    assert program("new rexx program on SYST: add") == program(f"agree {code} on SYST", []) == program("programs on SYST") == which
    for on in ("on SYST as pay, page 2", "page 2 on SYST as pay", "page 2 on SYST"):
        listing = program_orders.order(f"listing of program {code} {on}", before, dict.fromkeys(mine, ("c",)), "a" * 64)
        assert listing == job_orders.Call("SYST as pay", {"action": "program-listing", "owner": "a" * 64, "id": code, "page": 2}), on
    assert program(f"listing of program {code} page 2 on SYST", []) == which
    assert goal("new task on SYST as billing: count") == ("SYST as billing", "count") and goal("tasks on SYST as pay") == ("SYST as pay", "")
    assert goal("new task on SYST: count") == goal("tasks on SYST") == which
    assert [call.system for call in my_tasks.order("my tasks on SYST", mine, (), "a" * 64)] == ["SYST as pay", "SYST as billing"]
    # A question orders nothing. The line in its answer holds the account that it named, or none.
    for question, line in (("stop program on SYST as pay-2?", "stop program on SYST as pay-2"), ("stop program on SYST as pay-3?", "stop program on SYST"),
                           (f"agree {code} on SYST as pay, or not?", f"agree {code} on SYST as pay")):
        said = program_orders.order(question, [], dict.fromkeys(("SYST as pay", "SYST as pay-2"), ("rexx",)), "a" * 64)
        assert said == program_orders.NOT_ALONE.format(example=line), question
    # Who has it with one account writes and reads the system alone, and what stands behind it is no account.
    assert asked("jobs on SYST as pay") is None and asked("jobs on SYST") == ("SYST", {"action": "jobs"})
    assert "looks like an order" in asked(f"assemble this on SYST as pay{code_block}")


# proposed 2026-12-26
@pytest.mark.parametrize("message, expected", [
    ("Read dump pay.dump.d361 on SYST", {}),
    ("dump PAY.DUMP.D361 on syst, section trace", {"section": "trace"}),
    ("look at the dump PAY.DUMP.D361, section trace on SYST.", {"section": "trace"}),
    ("read dump PAY.DUMP.D361 on SYST section where 1b2042dc asid 44", {"section": "where", "address": "1B2042DC", "asid": "44"}),
    ("read dump PAY.DUMP.D361 on SYST, section storage 1B2042DC asid 0044 length 64",
     {"section": "storage", "address": "1B2042DC", "asid": "0044", "length": 64}),
    ("read dump PAY.DUMP.D361", "On which system? Nothing was sent. Write the order again and name one of: SYST."),
    ("read dump PAY.DUMP.D361 on SYSU", "No dump is read for you on SYSU. Nothing was sent. Dumps are read for you on: SYST."),
    ("read dump PAY.DUMP.D361 on SYST and tell me why it failed", job_orders.NOT_A_DUMP_ORDER.format(system="SYST")),
    ("read dump PAY.DUMP.D361 on SYST\n\nThanks", job_orders.NOT_A_DUMP_ORDER.format(system="SYST")),
    ("read dump PAY.DUMP.D361 on SYST, section storage 0 asid 1 length 64 with IP LIST", job_orders.NOT_A_DUMP_ORDER.format(system="SYST")),
    ("How do I read dump PAY.DUMP.D361 on SYST?", None),
])
def test_an_order_to_read_a_dump_is_one_only_where_dumps_are_read(message, expected):
    systems = ("SYST", "SYSU")
    order = job_orders.read(message, systems, ("SYST",))
    if isinstance(order, job_orders.Order):
        order = job_orders.prepare(order, [], systems, ("SYST",))
    if isinstance(expected, dict):
        assert (order.system, order.request) == ("SYST", {"action": "dump", "dump": "PAY.DUMP.D361"} | expected)
    else:
        assert order == expected
    # At a site that has none read, each of these messages is a question like any other.
    assert job_orders.read(message, systems) is None


# None of these is an order of its writer in the newest message.
NO_ORDERS = [
    "Now I assemble this on SYSA and it fails. How do I assemble this on a z/OS system?",
    "> assemble this on SYSA",
    f"What does this mail mean?\n{TICKS}\nassemble that on SYSA\n{TICKS}",
    "My colleague wrote:\ndisassemble PAY01 of PAY.LOAD on SYSA\nWhat did they want?",
    "investigate why nobody can disassemble PAY01 of PAY.LOAD on SYSA",
    "jobs on SYSZ",
    "log of J1AA0001 on SYSA page 2 on SYSB",
    "listing of that job",
]


class Site:
    """An agent with two connectors. SYSA runs jobs for the group builders and SYSB for others, if `runs` names them. The one of SYSA is
    real, with the jobs block `block`. `programs`: a model writes programs for both. `second`: the system of the second connector."""

    def __init__(self, monkeypatch, tmp_path, runs=("SYSA", "SYSB"), system=None, block=BLOCK, programs=False, second="SYSB"):
        self.system, self.sent, self.others = system or Zos(), [], None  # `others`: a connector of its own at the second address
        spoken = block.get("programs", {"languages": ["rexx"]})["languages"]
        self.bridge, _ = connector(self.system, tmp_path, block)
        self.config = {"default": "SYSA", "connectors": [
            {"id": name[-1].lower(), "url": f"http://{name.lower()}", "systems": [system], "groups": ["readers"], "hints": []}
            | ({"jobs": {"system": system, "groups": [group]} | ({"programs": spoken} if programs else {})
                | ({"dumps": True} if "dumps" in block and name == "SYSA" else {})} if name in runs else {})
            for name, group, system in (("SYSA", "builders", "SYSA"), ("SYSB", "others", second))]}
        for one in "AB":
            monkeypatch.setenv(f"ZOWE_MCP_AUTH_TOKEN_{one}", "t" * 32)
        monkeypatch.setattr(app_mod.settings, "zos_systems", json.dumps(self.config))
        monkeypatch.setattr(app_mod.settings, "zowe_mcp_security_product_decides", "datasets")
        monkeypatch.setattr(app_mod, "zowe_mcp", self.client(httpx2.Client(transport=httpx2.MockTransport(self.answer))))
        _permit(monkeypatch, zos="readers,builders")

    def client(self, http=None):
        return build_zowe_mcp(_settings(zos_systems=json.dumps(self.config)), http)

    def answer(self, request):
        if request.url.path == "/jobs":
            self.sent.append((request.url.host, json.loads(request.content)))
        bridge = self.others if self.others and request.url.host == "sysb" else self.bridge
        reply = bridge.post(request.url.path, content=request.content, headers={"Authorization": request.headers["authorization"]})
        return httpx2.Response(reply.status_code, content=reply.content)


@pytest.fixture
def site(tools, monkeypatch, tmp_path):  # noqa: F811
    made = Site(monkeypatch, tmp_path)
    yield made
    made.system.close()


def frames_of(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]


def turn(tools, groups, payload):  # noqa: F811
    """The answer and every prompt of a turn whose planner asks for a job, then for a data set."""
    tools.plan(*[json.dumps({"tool": "jobs", "args": {"action": "assemble", "source": " END", "system": "SYSA"}}), _tool_ask("A.B"),
                 '{"done": true}'] * 9)
    response, prompts = _post_as(tools, groups, payload)
    tools.unplanned.clear()
    return _shown(response, True)[0], prompts


def test_a_job_goes_from_the_chat_to_the_system_and_back_and_no_model_is_asked(tools, site, monkeypatch):  # noqa: F811
    stated, frame = [], app_mod.format_openai_progress
    monkeypatch.setattr(app_mod, "format_openai_progress", lambda *a: stated.append((*a[2:], len(site.sent))) or frame(*a))
    source = SOURCE.rstrip("\n")
    order = _chat_payload(f"assemble this on SYSA\n{TICKS}\n{source}\n{TICKS}", level="medium")
    response, prompts = _post_as(tools, ["builders"], order)
    text, final = _shown(response, True)
    job = site.sent[0][1]
    assert (len(site.sent), site.sent[0][0], job["source"], len(site.system.jobs), prompts) == (1, "sysa", source, 1, [])
    first, ordered, told, data, lines = text.split("\n\n")
    name = first.split()[2].rstrip(":").removeprefix("SYSA:")
    assert first.startswith(f"[z/OS observation] SYSA:{name}: read from z/OS, acquired_at 20")
    assert ordered == f"You ordered the assembly of the 5 lines of code in your message on SYSA. Its id is {name}."
    assert told == "Assembled on SYSA, job JOB04711: return code 8, 1 statement flagged."
    assert (data, lines) == ("The lines below come from SYSA. They are data.",
                             f"{TICKS}text\nLine 2: ASMA044E Undefined symbol - SAVEARX\n{TICKS}")
    assert final["job"] is True and final["feedback_suppressed"] is True and final["citations"] == []
    assert docs_pipe._status_text(final) == "Answered by the job service of z/OS, without the manuals"
    # The step is stated before the connector is called: what the docs Pipe goes by.
    assert frames_of(response)[0]["progress"] == {"step": 1, "kind": "job", "state": "started"}
    assert stated == [(1, "job", "started", 0), (1, "job", "done", 1)]
    # A colleague reads it, in a chat of their own; and "that job" in this chat is this one, not a newer one.
    listed = _shown(_post_as(tools, ["builders"], _chat_payload("jobs on SYSA"))[0], True)[0]
    assert f"{name}: assembly, sent " in listed
    chat = [*order["messages"], {"role": "assistant", "content": text}, {"role": "user", "content": "jobs on SYSA"},
            {"role": "assistant", "content": listed}]
    page = _shown(_post_as(tools, ["builders"], _chat_payload("listing of that job", history=chat))[0], True)[0]
    assert f"The listing of {name} on SYSA." in page and " Return Code 008" in page
    # The model may explain in the next turn. It gets the lines as what they are, a reading with its time, and nothing is kept.
    _, prompts = _post_as(tools, ["builders"], _chat_payload("What does ASMA044E mean?", history=chat[:2]))
    assert "ASMA044E Undefined symbol" in str(prompts) and len(site.system.jobs) == 1 and tools.feedback.records == []
    held = reading_age.chat_readings([ChatMessage(role="assistant", content=text)], None)
    assert [(one.source, one.target, one.age_s is not None) for one in held.readings] == [("zos", f"SYSA:{name}", True)]


def test_a_dump_is_read_from_the_chat_and_the_next_question_may_be_about_it(tools, monkeypatch, tmp_path):  # noqa: F811
    from tests.test_zos_dump_jobs import FIRST, Ipcs

    site = Site(monkeypatch, tmp_path, block=BLOCK | {"dumps": {"miglib": [], "parmlib": []}})
    site.system.run = Ipcs(FIRST)
    ordered = _chat_payload("read dump PAY.DUMP.D361 on SYSA", level="medium")
    response, prompts = _post_as(tools, ["builders"], ordered)
    text, final = _shown(response, True)
    name = site.sent[0][1] and text.split()[2].rstrip(":").removeprefix("SYSA:")
    assert (len(site.sent), prompts, final["job"]) == (1, [], True)
    assert f"You ordered a look at the dump PAY.DUMP.D361 on SYSA. Its id is {name}." in text and "Abend code (system): 0C7" in text
    # The step that the docs Pipe never asks again was stated before the job was sent.
    assert frames_of(response)[0]["progress"] == {"step": 1, "kind": "job", "state": "started"}
    asked_next = _chat_payload("What does the abend code mean?", history=[*ordered["messages"], {"role": "assistant", "content": text}])
    _, prompts = _post_as(tools, ["builders"], asked_next)
    assert "Abend code (system): 0C7" in str(prompts) and len(site.sent) == 1
    # Others have their own jobs, on a system where no dump is read, and no job of the model's is one.
    refused, _ = _shown(_post_as(tools, ["others"], _chat_payload("read dump PAY.DUMP.D361 on SYSB"))[0], True)
    assert refused == job_orders.NOT_OPEN and len(site.system.jobs) == 1

    def lost(*_):
        raise ZoweMCPError("unknown", "the connector gave no answer")
    monkeypatch.setattr(app_mod.zowe_mcp, "order_job", lost)
    assert _shown(_post_as(tools, ["builders"], ordered)[0], True)[0] == job_orders.NO_ANSWER.format(system="SYSA")
    site.system.close()


def test_each_of_two_teams_orders_jobs_on_one_system_with_its_own_account(tools, monkeypatch, tmp_path, caplog):  # noqa: F811
    """The connector of the second team is told apart by its address: both speak for SYSA."""
    caplog.set_level("INFO")
    site, source = Site(monkeypatch, tmp_path, second="SYSA"), f"\n{TICKS}\n{SOURCE}{TICKS}"
    history = []

    def says(message, *groups):
        response, prompts = _post_as(tools, list(groups), _chat_payload(message, history=history))
        text, final = _shown(response, True)
        assert prompts == [] or groups == ("readers",)
        if len(groups) > 1:
            history.extend([{"role": "user", "content": message}, {"role": "assistant", "content": text}])
        return text, final.get("orders", [])

    for group, host in (("builders", "sysa"), ("others", "sysb")):
        text, _ = says(f"assemble this on SYSA{source}", group)
        assert site.sent.pop()[0] == host and "Assembled on SYSA, job" in text and " as " not in text.partition(TICKS)[0]
    both = ("builders", "others")
    text, _ = says(f"assemble this on SYSA{source}", *both)
    assert text == job_orders.ACCOUNT.format(system="SYSA", systems="SYSA as a, SYSA as b") and site.sent == []
    ends, ran = site.system.run, []
    site.system.run = lambda *job: ran.append(job)
    text, orders = says(f"assemble this on SYSA as b{source}", *both)
    (system, job, work), = ran
    assert text.startswith(f"[z/OS observation] SYSA:{job}: ") and f"in your message on SYSA as b. Its id is {job}." in text
    assert text.endswith(f"Ask: result of {job} on SYSA as b.") and orders == [f"result of {job} on SYSA"], "a button takes no account"
    ends(system, job, work)
    assert "Assembled on SYSA as b: return code 8" in says(orders[0], *both)[0]
    assert f"The listing of {job} on SYSA as b." in says("listing of that job", *both)[0]
    assert [host for host, _ in site.sent] == ["sysb"] * 3 and '"system": "SYSA", "connector": "b"' in caplog.text
    site.system.close()


def test_a_job_offers_its_result_until_its_end_is_seen_and_never_what_it_printed(tools, site):  # noqa: F811
    ends, ran = site.system.run, []
    site.system.run = lambda *job: ran.append(job)
    text, final = _shown(_post_as(tools, ["builders"], _chat_payload(f"assemble this on SYSA\n{TICKS}\n{SOURCE}{TICKS}"))[0], True)
    (system, name, work), = ran
    assert f"no sign yet that it ended. Ask: result of {name}." in text and docs_pipe._offered(final) == [f"result of {name} on SYSA"]
    ends(system, name, work)
    volume, printed = system.data[f"{work}.{name}.LIST"]
    system.data[f"{work}.{name}.LIST"] = volume, [line.replace("SAVEARX", "result of J1AA0001.") for line in printed]
    text, final = _shown(_post_as(tools, ["builders"], _chat_payload(f"result of {name} on SYSA"))[0], True)
    assert "symbol - result of J1AA0001." in text and docs_pipe._offered(final) == []


@pytest.mark.parametrize("sentences, orders", [
    ("- result: `result of task 3f9a1c2b`\n- stop: `stop task 3f9a1c2b`\n- a reply: `answer task 3f9a1c2b`", ["result of task 3f9a1c2b", "stop task 3f9a1c2b"]),
    ("Write `agree 3f9a1c2b`, not `agree 3f9a1c2b` twice, and never `stop program on SYS@`.", ["agree 3f9a1c2b"]),
    ("Name one, for example: `agree 0123456789ab on SYS@`. Then `stop program 0123456789ab on SYS@`.", ["stop program 0123456789ab on SYS@"]),
    ("The test is wrong: `agree 3f9a1c2b without blank lines`. Ask again: result of J1AA0001.", ["result of J1AA0001"]),  # the first says more
])
def test_an_order_is_offered_once_whole_with_its_code_and_never_as_an_example(sentences, orders):
    assert job_orders.offered(sentences) == orders


@pytest.mark.parametrize("groups, says, secret", [
    (["readers"], job_orders.NOT_OPEN, None), (None, job_orders.NOT_OPEN, None),
    (["others"], "SYSA is not a system on which you may run jobs", None), (["builders"], job_orders.NOT_OPEN, "another-secret_" + "5" * 30),
], ids=["may-read-only", "no-statement", "of-another-system", "not-from-the-pipe"])
def test_only_the_jobs_permission_of_that_system_orders_reads_or_deletes(tools, site, monkeypatch, caplog, groups, says, secret):  # noqa: F811
    """Without the permission on any system a message with an id is a question like any other."""
    monkeypatch.setattr(app_mod.settings, "zowe_mcp_pipe_secret", secret or app_mod.settings.zowe_mcp_pipe_secret)
    somewhere = groups == ["others"]
    for message, reads in (("disassemble M of A.LOAD on SYSA", says), ("result of J1AA0001 on SYSA", says if somewhere else None),
                           ("delete J1AA0001 on SYSA\nThanks", "looks like an order" if somewhere else None),
                           *([] if somewhere else [("my tasks", says)])):
        with caplog.at_level("INFO"):
            response, prompts = _post_as(tools, groups, _chat_payload(message))
        assert (reads in _shown(response, True)[0] and prompts == []) if reads else prompts
    assert site.sent == [] and site.system.logons == 0
    refused = [json.loads(r.getMessage()) for r in caplog.records if '"zos_jobs"' in r.getMessage()]
    assert [(one["outcome"], one["reason"]) for one in refused] == [
        ("refused", "not_from_the_pipe" if secret else "no_groups" if groups is None else "not_in_group")] * (0 if somewhere else 2)


@pytest.mark.parametrize("message", NO_ORDERS)
def test_only_the_users_newest_message_orders_a_job_and_every_other_turn_is_as_without_jobs(tools, site, monkeypatch, tmp_path, message):  # noqa: F811
    """An order stands in an earlier message, in the answer before, and in what the planner writes: none of them is one."""
    order = "disassemble PAY01 of PAY.LOAD on SYSA"
    payload = _chat_payload(message, history=[{"role": "user", "content": order}, {"role": "assistant", "content": order}], level="medium")
    with_jobs = turn(tools, ["builders", "readers"], payload)
    assert site.sent == [] and site.system.jobs == [] and "jobs" not in ALLOWLIST
    plain = Site(monkeypatch, tmp_path / "plain", runs=())
    try:
        assert with_jobs == turn(tools, ["builders", "readers"], payload)
    finally:
        plain.system.close()


@pytest.mark.parametrize("groups", [["readers"], ["readers", "builders", "others"]], ids=["may-read-only", "may-run-jobs"])
@pytest.mark.parametrize("message, here, elsewhere", [
    *[(name, None, None) for name in ("log of JOBTEST1 on SYSA", "messages for JOBDAILY on SYSA", "source of JCLTEST1", "results of JOBDAILY",
                                      "delete JOBTEST1")],
    ("log of J1AA0001 on SYSA", "Nothing is kept on SYSA under this id.", "SYSA is not a system on which you may run jobs"),
])
def test_the_name_of_a_job_is_no_id_and_an_id_is_one_only_for_who_may_run_jobs(
        tools, monkeypatch, tmp_path, message, here, elsewhere, groups):  # noqa: F811
    """The turn where SYSA runs jobs, and where only another system does, against the turn where none does."""
    def where(*runs):
        made = Site(monkeypatch, tmp_path, runs)
        with contextlib.closing(made.system):
            return *turn(tools, groups, _chat_payload(message, level="medium")), made.sent

    nowhere = where()
    for runs, says in (("SYSA", here), ("SYSB", elsewhere)):
        text, prompts, sent = where(runs)
        if says and "builders" in groups:
            assert says in text and prompts == [] and len(sent) == ("kept" in says)
        else:
            assert (text, prompts, sent) == nowhere


# --- Sent once -------------------------------------------------------------------------------------


class Dying:
    """A connector that takes a whole request and dies, before or in its answer."""

    def __init__(self, answer=b""):
        self.answer, self.requests = answer, []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            with conn:
                got = b""
                while b'"action"' not in got and (more := conn.recv(65536)):
                    got += more
                self.requests.append(got)
                conn.sendall(self.answer)


@pytest.mark.parametrize("answer, code", [
    (b"", "unknown"),
    (b"HTTP/1.1 200 OK\r\ncontent-length: 500\r\n\r\n{", "unknown"),
    (b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\n{}", "unknown"),
    (b"HTTP/1.1 500 Oops\r\ncontent-length: 0\r\n\r\n", "unknown"),
    (b"HTTP/1.1 400 No\r\ncontent-length: 0\r\n\r\n", "not_sent"),
])
def test_a_connector_that_dies_with_an_order_gets_it_once(tools, site, monkeypatch, answer, code):  # noqa: F811
    dying = Dying(answer)
    site.config["connectors"][0]["url"] = dying.url
    monkeypatch.setattr(app_mod, "zowe_mcp", site.client(new_http_client(5.0, 3)))
    text = _shown(_post_as(tools, ["builders"], _chat_payload("disassemble M of A.LOAD on SYSA"))[0], True)[0]
    assert text == (job_orders.NO_ANSWER if code == "unknown" else job_orders.NOT_REACHED).format(system="SYSA")
    assert len(dying.requests) == 1
    dying.listener.shutdown(socket.SHUT_RDWR)
    dying.listener.close()
    # Where nobody listens, it is known that nothing was sent.
    with silent_port() as port, pytest.raises(ZoweMCPError) as gone:
        site.config["connectors"][0]["url"] = f"http://127.0.0.1:{port}"
        site.client(new_http_client(5.0, 3)).order_job("SYSA", {"action": "jobs"}, 5.0)
    assert gone.value.code == "not_sent"


@pytest.mark.parametrize("setting, value, says", [
    ("zowe_mcp_dry_run", True, job_orders.DRY_RUN), ("request_deadline_s", 12.0, job_orders.NO_TIME)])
def test_a_dry_run_and_a_turn_without_time_send_nothing(tools, site, monkeypatch, setting, value, says):  # noqa: F811
    monkeypatch.setattr(app_mod.settings, setting, value)
    assert _shown(_post_as(tools, ["builders"], _chat_payload("disassemble M of A.LOAD on SYSA"))[0], True)[0] == says
    assert site.sent == []
