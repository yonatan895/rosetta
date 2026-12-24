"""Several z/OS systems: which one a turn reads, that every name carries it, and that a call reaches the
one connector that speaks for it. The loop, the clients and the bridges run for real; the planner and the
FTP side are scripted."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx2
import pytest
from scripts.airgap import systems_file

from rosetta import site_map, zos_names, zos_systems
from rosetta.agent import answer_tools, live_state, state_of_play
from rosetta.agent import app as app_mod
from rosetta.agent.answer import build_messages
from rosetta.agent.answer_core import AnswerCoreDeps, client_history
from rosetta.agent.earlier_reads import earlier_reads
from rosetta.agent.investigate import run_investigation, start_of
from rosetta.agent.live_state import ZoweMCPError
from rosetta.agent.zowe_mcp import SystemsZoweMCP, build_zowe_mcp
from rosetta.mcp import server
from rosetta.ports import ChatMessage, ChatResult
from tests.test_answer_tools import _hit
from tests.test_chat_api import (  # noqa: F401  (fixtures)
    _LIST_ENTRY,
    _MEMBER,
    _ZOS_QUESTION,
    _chat_payload,
    _permit,
    _post_as,
    _shown,
    chat_client,
    zos,
)
from tests.test_mcp_ftp_bridge import FakeFTP
from tests.test_mcp_ftp_bridge import _config as _bridge_config
from tests.test_site_map import EXAMPLE, _settings

_SYSTEMS = {"default": "", "connectors": [
    {"id": "prod", "url": "http://prod", "systems": ["SYSA", "SYSB"], "groups": ["staff", "admins"],
     "hints": [{"name": "OPS.SHARED.PROCLIB", "says": "shared with SYST, prefer the libraries of SYSA"}]},
    {"id": "test", "url": "http://test", "systems": ["SYST"], "groups": ["testers", "admins"], "hints": []}]}
_CONFIG = zos_systems.load(json.dumps(_SYSTEMS))
_SITE = site_map.load(EXAMPLE)
_WHICH = "Which z/OS system do you mean? Name one of: {}. No z/OS system was read for this answer."
_TOKENS = {"prod": "token-prod", "test": "token-test"}


def _turn(*said, groups=("admins",), site=_SITE, config=_CONFIG):
    return zos_systems.choose(config, site, groups, said)


@pytest.mark.parametrize(("said", "groups", "systems", "why"), [
    (("Show PAY.JCL(A) on SYST",), ("admins",), ("SYST",), "named"),
    (("Compare the parmlib of SYSA and SYST",), ("admins",), ("SYSA", "SYST"), "named"),
    # A named system that is not open to the user: no other one takes its place, and nothing confirms it.
    (("Show PAY.JCL(A) on SYST",), ("staff",), (), "unclear"),
    (("Compare the parmlib of SYSA and SYST",), ("staff",), (), "unclear"),
    # One that only looks like a system.
    (("Show PAY.JCL(A) on SYSX",), ("admins",), (), "unclear"),
    # The one system whose site list holds the library, also when the default is another.
    (("Show BATCH.TEST.JCLLIB(PAY1)",), ("admins",), ("SYST",), "library"),
    (("Show BATCH.TEST.JCLLIB(PAY1)",), ("staff",), (), "unclear"),
    # A follow-up question goes on with the last system the user named.
    (("Show PAY.JCL(A) on SYST", "and PAY.JCL(B)?"), ("admins",), ("SYST",), "earlier"),
    (("Show PAY.JCL(A)",), ("staff",), ("SYSA",), "default"),
    (("Show PAY.JCL(A)",), ("testers",), ("SYST",), "only"),
    (("Show PAY.JCL(A)",), ("others",), (), "unclear"),
], ids=["named", "two", "not-open", "one-of-two-not-open", "unknown", "library", "library-not-open", "follow-up", "default",
        "only", "no-group"])
def test_code_chooses_the_system_from_the_users_words_and_groups(said, groups, systems, why):
    turn = _turn(*said, groups=groups)
    assert (turn.systems, turn.why) == (systems, why)


def test_without_a_default_the_question_names_only_the_users_own_systems():
    bare = zos_systems.load(json.dumps(_SYSTEMS))
    assert _turn("Show PAY.JCL(A)", site=None, config=bare).systems == ()
    assert _turn("Show PAY.JCL(A)", site=None, config=bare, groups=("staff",)).question() == _WHICH.format("SYSA, SYSB")
    # The answer to that question is a name alone: what to read stands in the message before it.
    said = ("Show PAY.JCL(A)", "SYSB")
    assert _turn(*said, site=None, config=bare).systems == ("SYSB",)
    assert zos_systems.read_question(bare, None, said) == "Show PAY.JCL(A)"


@pytest.mark.parametrize(("args", "taken"), [
    ({"dataset": "A.B", "system": "SYST"}, ({"dataset": "A.B"}, "SYST")),
    ({"dataset": "SYST:A.B"}, ({"dataset": "A.B"}, "SYST")),
    ({"dataset": "SYST:A.B", "system": "SYSA"}, None),
    ({"dataset": "A.B"}, None), ({"dataset": "A.B", "system": "SYSB"}, None), ({"dataset": "A.B", "system": ["SYSA"]}, None),
])
def test_a_request_goes_to_one_of_the_turns_systems_or_nowhere(args, taken):
    assert _turn("Compare SYSA and SYST").take(args) == taken
    # With one system the argument may be left out, and another system is still refused.
    assert _turn("on SYST").take({"dataset": "A.B"}) == ({"dataset": "A.B"}, "SYST")
    assert _turn("on SYST").take({"dataset": "A.B", "system": "SYSA"}) is None


def test_the_three_owners_of_a_system_name_have_one_form():
    assert site_map._SYSTEM.pattern == systems_file._SYSTEM.pattern == zos_names.ZOS_SYSTEM
    assert zos_systems._ID.pattern == systems_file._ID.pattern
    assert zos_systems.CONNECTORS_MAX == systems_file.CONNECTORS_MAX


# --- the loop --------------------------------------------------------------------------------


def _research(query, *asks, there=(), groups=("admins",), before=(), **over):
    """(targets read, the ledger, the planning prompts); each ask is the arguments of one dataset_read, or
    with `tool` of another one, and `there` maps SYSTEM:NAME to its text."""
    sent, prompts, asked, there = [], [], list(asks), dict(there)

    class Planner:
        async def chat(self, messages, **_):
            prompts.append(messages[-1].content)
            args = dict(asked.pop(0)) if asked else None
            step = {"done": True} if args is None else {"tool": args.pop("tool", "dataset_read"), "args": args}
            return ChatResult(content=json.dumps(step), finish_reason="stop")

    settings = _settings(zos_systems=json.dumps(_SYSTEMS), **{"tool_research_replan_enabled": True, **over})

    async def read(tool, target, step, timeout_s):
        sent.append(target)
        kind = live_state.ZosListing if tool == "member_list" else live_state.ZosObservation
        return kind(target=target, outcome="complete" if target in there else "not_found",
                    code=None if target in there else "not_found", acquired_at="2026-12-23T10:00:00Z", body=there.get(target, ""))

    async def search(query, step):
        raise AssertionError("no search is offered")

    ledger = asyncio.run(answer_tools.run_tool_research(
        searched=(query,), hits=[_hit()], step0=None, catalogue=("dataset_read", "member_list"), read=read, search=search,
        deps=AnswerCoreDeps(settings=settings, llm=Planner(), retrieve=search), said=(*before, query),
        systems=_turn(*before, query, groups=groups)))
    return sent, ledger, prompts


def test_every_name_of_an_answer_carries_its_system_and_a_miss_holds_for_that_system_only():
    sent, ledger, prompts = _research(
        "Compare PAY.JCL(NIGHT1) on SYSA and SYST", {"dataset": "PAY.JCL(NIGHT1)", "system": "SYSA"},
        {"dataset": "PAY.JCL(NIGHT1)", "system": "SYST"}, there={"SYSA:PAY.JCL(NIGHT1)": "//NIGHT1 JOB 1"})
    assert sent == ["SYSA:PAY.JCL(NIGHT1)", "SYST:PAY.JCL(NIGHT1)"]
    text = ledger.text() or ""
    assert not re.search(r"(?<!SYSA:)(?<!SYST:)PAY\.JCL", text), text
    assert "This holds for system SYST only." in text and "does not exist" not in text
    assert "SYSA:PAY.JCL(NIGHT1)" in prompts[1] and "[z/OS observation] SYSA:PAY.JCL(NIGHT1): read from z/OS" in text


def test_the_planner_is_told_the_users_systems_only_and_a_hint_stands_in_a_data_frame():
    one = _research("Show PAY.JCL(NIGHT1) on SYSA", groups=("staff",))[2][0]
    assert "Every z/OS read of this turn goes to system SYSA." in one
    frame = one[one.index("SITE_HINTS_DATA"):]
    assert "- SYSA:OPS.SHARED.PROCLIB: shared with SYST" in frame[:frame.rindex("SITE_HINTS_DATA")]
    # A question that no system of the map fits names none that the user may not ask about.
    asked = _research("Show PAY.JCL(NIGHT1) on SYST", {"dataset": "PAY.JCL(NIGHT1)", "system": "SYST"}, groups=("staff",))
    assert asked[0] == []
    assert (asked[1].text() or "").startswith(_WHICH.format("SYSA, SYSB"))
    assert not any("OPS.SYST.PARMLIB" in prompt or '"SYST"' in prompt for prompt in asked[2])


def test_a_read_of_another_system_than_the_turns_is_refused_and_the_next_request_works():
    sent, ledger, _ = _research("Show PAY.JCL(NIGHT1) on SYST", {"dataset": "SYSA:PAY.JCL(NIGHT1)"}, {"dataset": "PAY.JCL(NIGHT1)"},
                                there={"SYST:PAY.JCL(NIGHT1)": "//NIGHT1 JOB 1"})
    assert sent == ["SYST:PAY.JCL(NIGHT1)"] and ledger.opening == ""


def test_a_kind_of_library_is_the_one_of_the_system_the_read_goes_to():
    sent, _, _ = _research("Compare member IEASYS00 of the parmlib of SYSA and SYST",
                           {"dataset": "SYS1.PARMLIB(IEASYS00)", "system": "SYST"}, {"dataset": "SYS1.PARMLIB(IEASYS00)", "system": "SYSA"},
                           there={"SYST:OPS.SYST.PARMLIB(IEASYS00)": "A", "SYSA:OPS.SYSA.PARMLIB(IEASYS00)": "B"})
    assert sent == ["SYST:OPS.SYST.PARMLIB(IEASYS00)", "SYSA:OPS.SYSA.PARMLIB(IEASYS00)"]


def test_a_member_is_followed_on_its_own_system_and_the_answer_says_why_that_one():
    job = "//NIGHT1 JOB 1\n// JCLLIB ORDER=(OPS.SHARED.PROCLIB)\n//S1 EXEC PAYPROC\n"
    sent, ledger, _ = _research(
        "What does PAY.JCL(NIGHT1) run?", {"dataset": "PAY.JCL(NIGHT1)", "with_members": True},
        there={"SYSA:PAY.JCL(NIGHT1)": job, "SYSA:OPS.SYSA.PROCLIB(PAYPROC)": "//PAYPROC PROC\n"},
        tool_research_follow_enabled=True)
    # The job's own library, then the site's PROCLIB of that system: none of another one.
    assert sent == ["SYSA:PAY.JCL(NIGHT1)", "SYSA:OPS.SHARED.PROCLIB(*)", "SYSA:OPS.SYSA.PROCLIB(PAYPROC)"]
    assert ledger.closing == (
        "z/OS was read on SYSA: the site's default, because the question names no system. "
        "The site says of SYSA:OPS.SHARED.PROCLIB: shared with SYST, prefer the libraries of SYSA.")
    assert (ledger.text() or "").endswith(ledger.closing)


def test_the_answers_prompt_explains_the_form_only_where_names_carry_a_system():
    def system(target):
        read = live_state.ZosObservation(target=target, outcome="complete", code=None, acquired_at="2026-12-23T10:00:00Z", body="X")
        return build_messages("q", [], settings=_settings(), zos=read).messages[0].content

    assert system("SYSA:A.B") == system("A.B") + live_state.SYSTEM_PROMPT_SYSTEMS_EXTENSION


def test_an_earlier_read_is_listed_and_taken_out_with_its_system():
    line = ("Live reads for this answer:\n1. [z/OS observation] SYSA:PAY.JCL(NIGHT1): read from z/OS, acquired_at "
            "2026-12-23T10:00:00Z, outcome: complete.\n2. z/OS read of SYST:PAY.JCL(NIGHT1) not used, acquired_at "
            "2026-12-23T10:00:01Z, outcome: not_found (not_found): the target was not found. This holds for "
            "system SYST only.\n\nText.")
    chat = [ChatMessage(role="user", content="q"), ChatMessage(role="assistant", content=line)]

    on = _settings(tool_research_earlier_reads_enabled=True)

    def listed(*systems):
        return [read.target for read in earlier_reads(chat, on, ("dataset_read",), systems=systems)]

    assert listed("SYSA", "SYST") == ["SYSA:PAY.JCL(NIGHT1)", "SYST:PAY.JCL(NIGHT1)"]
    assert listed("SYST") == ["SYST:PAY.JCL(NIGHT1)"] and listed("") == [] and listed() == []
    # The summary of a chat keeps the name and the time of the read, with its system.
    assert state_of_play._stripped(chat[1]) == (
        "A z/OS reading was taken out here: SYSA:PAY.JCL(NIGHT1), read at 2026-12-23T10:00:00Z.", 1)


# --- the connectors --------------------------------------------------------------------------


class _Side:
    """One connector: the real bridge over a scripted FTP server. `hold` makes it hang."""

    def __init__(self, systems, files=(), *, refuse=False):
        self.files, self.refuse, self.logons, self.hold, self.seen = dict(files), refuse, 0, None, []
        self.config = _bridge_config(dataset_allowlist=(), security_product_decides=("datasets",), systems=systems)
        self.breaker = server.bridge.LogonBreaker()

    def connect(self, _config):
        import ftplib

        self.logons += 1
        if self.refuse:
            raise ftplib.error_perm("530 refused")
        session = FakeFTP()
        session.files.update({f"'{name}'": text.encode() for name, text in self.files.items()})
        session.mvs_lists.update({f"'{library}'": [_LIST_ENTRY[0], _LIST_ENTRY[1].replace("USER.JCL", library)]
                                  for library in (name.partition("(")[0] for name in self.files)})
        return session

    def answer(self, request):
        self.seen.append(request.headers["authorization"])
        if self.hold is not None:
            self.hold.wait(30)
        return httpx2.Response(200, json=server.handle_request(json.loads(request.content), self.config, self.connect, breaker=self.breaker))


@pytest.fixture
def sides(monkeypatch):
    for name, token in _TOKENS.items():
        monkeypatch.setenv(f"ZOWE_MCP_AUTH_TOKEN_{name.upper()}", token)
    return {"prod": _Side(("SYSA", "SYSB"), {"PAY.JCL(NIGHT1)": "ON PROD"}), "test": _Side(("SYST",), {"PAY.JCL(NIGHT1)": "ON TEST"})}


def _client(sides, config=_SYSTEMS) -> SystemsZoweMCP:
    http = httpx2.Client(transport=httpx2.MockTransport(lambda request: sides[request.url.host].answer(request)))
    made = build_zowe_mcp(_settings(zos_systems=json.dumps(config)), http)
    assert isinstance(made, SystemsZoweMCP)
    return made


def _read(client, system, name="PAY.JCL(NIGHT1)"):
    return live_state.read_named_dataset(_settings(zos_systems=json.dumps(_SYSTEMS)), client, "r", f"{system}:{name}", "c" * 64, step=1)


def test_a_read_reaches_the_connector_of_its_system_with_that_connectors_token(sides, caplog):
    client = _client(sides)
    with caplog.at_level("INFO"):
        read = {system: _read(client, system) for system in ("SYSA", "SYST")}
    assert {system: (one.target, one.body.strip()) for system, one in read.items()} == {
        "SYSA": ("SYSA:PAY.JCL(NIGHT1)", "ON PROD"), "SYST": ("SYST:PAY.JCL(NIGHT1)", "ON TEST")}
    assert (sides["prod"].seen, sides["test"].seen) == (["Bearer token-prod"], ["Bearer token-test"])
    audit = [json.loads(r.getMessage()) for r in caplog.records if '"live_fetch"' in r.getMessage()]
    assert [(line["system"], line["targets"]) for line in audit] == [
        ("SYSA", ["SYSA:PAY.JCL(NIGHT1)"]), ("SYST", ["SYST:PAY.JCL(NIGHT1)"])]
    with pytest.raises(ZoweMCPError, match="no z/OS connector speaks for this system"):
        client.call_tool("dataset_read", {"dataset": "A.B"}, system="SYSX")


def test_a_call_sent_to_the_wrong_connector_reads_nothing(sides):
    """The agent's list and the bridge's do not agree: the bridge refuses before any logon."""
    swapped = json.loads(json.dumps(_SYSTEMS))
    swapped["connectors"][0]["url"], swapped["connectors"][1]["url"] = "http://test", "http://prod"
    got = _read(_client(sides, swapped), "SYST")
    assert got.outcome == "unavailable" and got.body == "" and sides["prod"].logons == sides["test"].logons == 0
    # A bridge of a site with one system takes no name of one, and one with names no call without.
    ask = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "dataset_read", "arguments": {"dataset": "A.B"}, "_meta": {server.CALLER_META: "c" * 64}}}
    assert server.handle_request(ask, sides["test"].config, sides["test"].connect)["error"]["code"] == server.INVALID_PARAMS
    ask["params"]["_meta"][server.SYSTEM_META] = "SYST"
    assert server.handle_request(ask, _bridge_config(), sides["test"].connect)["error"]["code"] == server.INVALID_PARAMS
    assert sides["test"].logons == 0


def test_one_connector_that_hangs_and_one_that_is_refused_hold_up_no_other(sides, monkeypatch):
    client = _client(sides)
    sides["test"].hold = threading.Event()
    try:
        with ThreadPoolExecutor(1) as pool:
            stuck = pool.submit(_read, client, "SYST")
            until = time.monotonic() + 10
            while not sides["test"].seen and time.monotonic() < until:
                time.sleep(0.01)
            assert _read(client, "SYSA").body.strip() == "ON PROD" and not stuck.done()
            sides["test"].hold.set()
            assert stuck.result(30).body.strip() == "ON TEST"
    finally:
        sides["test"].hold.set()
    # z/OS refuses one password: it is sent once however often it is asked, and the other goes on.
    sides["test"].refuse, sides["test"].hold = True, None
    assert [_read(client, "SYST").code for _ in range(3)] == ["logon_failed"] * 3
    assert sides["test"].logons == 2  # the good one above and one refused
    assert _read(client, "SYSB").body.strip() == "ON PROD"


def test_the_start_goes_on_without_a_connector_that_does_not_answer(sides, caplog):
    del sides["test"].config
    client = _client(sides)

    def gone(request):
        if request.url.host == "test":
            raise httpx2.ConnectError("no route")
        return sides["prod"].answer(request)

    client = build_zowe_mcp(_settings(zos_systems=json.dumps(_SYSTEMS)), httpx2.Client(transport=httpx2.MockTransport(gone)))
    assert "dataset_read" in client.list_tools()
    assert [json.loads(r.getMessage())["connector"] for r in caplog.records if "zos_connector_unreachable" in r.getMessage()] == ["test"]


def test_a_fault_of_one_connector_takes_no_slot_and_no_turn_of_another():
    limits = answer_tools.InFlight(_settings(zos_systems=json.dumps(_SYSTEMS), tool_research_zos_in_flight=1))
    assert limits.slot("zos/prod") is not limits.slot("zos/test")
    for _ in range(answer_tools.SKIP_AFTER_FAULTS):
        limits.ended("zos/test", answer_tools.SOURCE_UNAVAILABLE)
    assert limits.would_skip("zos/test") and not limits.would_skip("zos/prod")


@pytest.mark.anyio
async def test_a_round_goes_on_with_the_other_system_when_one_refuses_the_logon():
    from tests.test_answer_investigation import _read as _asks
    from tests.test_answer_investigation import _reply

    replies = [_reply(reads=[{**_asks("PAY.JCL(A)"), "args": {"dataset": "PAY.JCL(A)", "system": "SYSA"}},
                             {**_asks("PAY.JCL(A)"), "args": {"dataset": "PAY.JCL(A)", "system": "SYST"}}]), _reply()]
    sent = []

    class Model:
        async def chat(self, messages, **_):
            return ChatResult(content=json.dumps(replies.pop(0) if len(replies) > 1 else replies[0]), finish_reason="stop")

    async def read(tool, target, step, timeout_s):
        sent.append(target)
        good = target.startswith("SYST")
        return live_state.ZosObservation(target=target, outcome="complete" if good else "unavailable", code=None if good else "logon_failed",
                                         acquired_at="2026-12-23T10:00:00Z", body="//A JOB 1" if good else "")

    question = "investigate Why does PAY.JCL(A) differ on SYSA and SYST?"
    messages = [ChatMessage(role="user", content=question)]
    start = start_of(client_history(messages), messages)
    ledger, _ = await run_investigation(
        start, emit=lambda text: None, searched=(start.asked,), hits=[], step0=None, catalogue=("dataset_read",), read=read,
        search=None, deps=AnswerCoreDeps(settings=_settings(zos_systems=json.dumps(_SYSTEMS), investigation_reads=5), llm=Model(), retrieve=None),
        systems=_turn(question))
    assert sent == ["SYSA:PAY.JCL(A)", "SYST:PAY.JCL(A)"] and ledger.stop_reason != "source_unavailable"


# --- the ordinary answer ---------------------------------------------------------------------


@pytest.mark.parametrize(("groups", "question", "opens", "prod", "test"), [
    (["testers"], _ZOS_QUESTION, "[z/OS observation] SYST:", 0, 1),
    (["staff"], _ZOS_QUESTION.replace("mean", "mean on SYSB"), "[z/OS observation] SYSB:", 1, 0),
    (["staff"], _ZOS_QUESTION, _WHICH.format("SYSA, SYSB"), 0, 0),
    (["staff"], _ZOS_QUESTION.replace("mean", "mean on SYST"), _WHICH.format("SYSA, SYSB"), 0, 0),
    (["others"], _ZOS_QUESTION, "", 0, 0),
], ids=["only", "named", "none", "not-open", "no-group"])
def test_an_ordinary_answer_reads_on_one_system_or_asks_which(zos, sides, monkeypatch, groups, question, opens, prod, test):  # noqa: F811
    for side in sides.values():
        side.files[_MEMBER] = "LFAREA=1M"
    monkeypatch.setattr(app_mod.settings, "zos_systems", json.dumps(_SYSTEMS))
    monkeypatch.setattr(app_mod.settings, "zowe_mcp_security_product_decides", "datasets")
    monkeypatch.setattr(app_mod, "zowe_mcp", _client(sides))
    _permit(monkeypatch, zos="staff,admins,testers")
    text, _ = _shown(_post_as(zos, groups, _chat_payload(question))[0], True)
    assert text.startswith(opens)
    assert (sides["prod"].logons, sides["test"].logons) == (prod, test)
    if groups == ["testers"]:
        assert "z/OS was read on SYST: the one system open to you here." in text
    if groups == ["others"]:
        assert "SYS" not in text.replace(_MEMBER, "")
