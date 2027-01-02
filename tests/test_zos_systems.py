"""Several z/OS systems: which one a turn reads, that every name carries it, and that a call reaches the
one connector that speaks for it. The loop, the clients and the bridges run for real; the planner and the
FTP side are scripted."""

from __future__ import annotations

import asyncio
import json
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import httpx2
import pytest
from scripts.airgap import systems_file

from rosetta import site_map, zos_names, zos_systems
from rosetta.agent import (
    answer_tools,
    chat_compact,
    elsewhere,
    live_reads,
    live_state,
    site_map_check,
    state_of_play,
    tool_guidance,
)
from rosetta.agent import app as app_mod
from rosetta.agent.answer import build_messages
from rosetta.agent.answer_core import AnswerCoreDeps, client_history
from rosetta.agent.earlier_reads import EarlierRead, earlier_reads, zos_targets
from rosetta.agent.investigate import run_investigation, start_of
from rosetta.agent.investigation import (
    Investigation,
    Place,
    Pointer,
    ReadBefore,
    Unread,
)
from rosetta.agent.investigation_log import LOG_CLOSE, open_log
from rosetta.agent.live_state import ZoweMCPError
from rosetta.agent.replay_part import chat_origin
from rosetta.agent.source_result import SourceRead
from rosetta.agent.splunk_tool import SplunkObservation
from rosetta.agent.tools import tools_for
from rosetta.agent.zowe_mcp import SystemsZoweMCP, build_zowe_mcp
from rosetta.feedback import replay
from rosetta.feedback.store import FeedbackStore, Rating
from rosetta.mcp import ftp_backend, server
from rosetta.ports import ChatMessage, ChatResult
from tests.helpers_groups import GROUP, permit_live_sources
from tests.helpers_openwebui import docs_pipe
from tests.test_answer_tools import _hit
from tests.test_chat_api import (  # noqa: F401  (fixtures)
    _LIST_ENTRY,
    _MEMBER,
    _PIPE_SECRET,
    _ZOS_QUESTION,
    CompactLLM,
    _chat_payload,
    _long,
    _permit,
    _post_as,
    _shown,
    chat_client,
    tools,
    zos,
)
from tests.test_feedback_replay import _agent, _records
from tests.test_feedback_replay import site as kept_site  # noqa: F401  (fixture)
from tests.test_mcp_ftp_bridge import (
    _JES_HEAD,
    _ONE_JOB,
    FakeFTP,
    _jes_config,
    _MiniFTPSServer,
    _refused_filter,
)
from tests.test_mcp_ftp_bridge import _config as _bridge_config
from tests.test_openwebui_docs_pipe import run_pipe
from tests.test_site_map import EXAMPLE, _settings

_SYSTEMS = {"default": "", "connectors": [
    {"id": "prod", "url": "http://prod", "systems": ["SYSA", "SYSB"], "groups": ["staff", "admins"],
     "hints": [{"name": "OPS.SHARED.PROCLIB", "says": "shared with SYST, prefer the libraries of SYSA"}]},
    {"id": "test", "url": "http://test", "systems": ["SYST"], "groups": ["testers", "admins"], "hints": []}]}
_CONFIG = zos_systems.load(json.dumps(_SYSTEMS))
# Two teams have SYST, each with a z/OS account of its own.
_TEAMS = {"default": "", "connectors": [
    {"id": "pay", "url": "http://pay", "systems": ["SYSA", "SYST"], "groups": ["payers"], "hints": [{"name": "PAY.JCL", "says": "ours"}]},
    {"id": "billing", "url": "http://billing", "systems": ["SYST"], "groups": ["billers"], "hints": [{"name": "PAY.JCL", "says": "not ours"}]}]}
_SITE = site_map.load(EXAMPLE)
_WHICH = "Which z/OS system do you mean? Name one of: {}. No z/OS system was read for this answer."
_ACCOUNT = _WHICH.replace("system do", "account do")
_TOKENS = {name: f"token-{name}" for name in ("prod", "test", "pay", "billing")}


def _turn(*said, groups=("admins",), site=_SITE, config=_CONFIG):
    return zos_systems.choose(config, site, groups, said)


def _chosen(turn):
    """The systems that the words of the chat chose, less the others that a question which names none leaves open."""
    return turn.systems[:1] if turn.open else turn.systems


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
    # Messages that are gone: what stands for them decides as they did, and with nothing known no default does.
    (("SYST", "and PAY.JCL(B)?"), ("admins",), ("SYST",), "earlier"),
    ((None, "and PAY.JCL(B)?"), ("admins",), (), "unclear"),
    ((None, "Show PAY.JCL(A) on SYST", "and PAY.JCL(B)?"), ("admins",), ("SYST",), "earlier"),
    # A system's name inside a data set name names none; one before a colon does, an unknown one asks.
    (("Show SYST.PARMLIB(X)",), ("admins",), ("SYSA",), "default"),
    (("Show SYST:PAY.JCL(A)",), ("admins",), ("SYST",), "named"),
    (("Show SYST:PAY.JCL(A)",), ("staff",), (), "unclear"),
    (("Show QQ9:PAY.JCL(A)",), ("admins",), (), "unclear"),
    # With a system named beside it or before it the unknown word is a label; with none it asks, also later.
    (("Show VOL1:PAY.JCL(A) on SYST",), ("admins",), ("SYST",), "named"),
    (("on SYST", "and VOL1:PAY.JCL(B)?"), ("admins",), ("SYST",), "earlier"),
    (("on SYST", "and VOL1:PAY.JCL(B)?"), ("staff",), (), "unclear"),
    (("Show VOL1:PAY.JCL(A)", "and PAY.JCL(B)?"), ("admins",), (), "unclear"),
    (("Show PAY.JCL(A)",), ("testers",), ("SYST",), "only"),
    (("Show PAY.JCL(A)",), ("others",), (), "unclear"),
], ids=["named", "two", "not-open", "one-of-two-not-open", "unknown", "library", "library-not-open", "follow-up", "default",
        "gone-named", "gone-unknown", "gone-then-named", "inside-a-name", "typed", "typed-not-open", "typed-unknown", "label-named", "label-earlier", "label-not-open", "label-alone", "only", "no-group"])
def test_code_chooses_the_system_from_the_users_words_and_groups(said, groups, systems, why):
    turn = _turn(*said, groups=groups)
    assert (_chosen(turn), turn.why) == (systems, why)
    # A question that names no system leaves the user's others open behind the one that code chose, and no other user's.
    theirs = {"admins": {"SYSA", "SYSB", "SYST"}, "staff": {"SYSA", "SYSB"}, "testers": {"SYST"}, "others": set()}[groups[0]]
    assert set(turn.systems) == (theirs if why in ("library", "earlier", "default") else set(systems))


def test_a_turn_may_ask_for_the_job_output_that_is_listed_for_its_own_systems():
    """Of two teams on one system each has the names of its own entry, and who is in both those of the account that they name."""
    for file, said, groups, dds in (
            (_SYSTEMS, "SYSA", ("admins",), ["CEEDUMP"]), (_SYSTEMS, "SYSA and SYST", ("admins",), ["CEEDUMP", "SYSOUT"]), (_SYSTEMS, "SYSX", ("admins",), []),
            (_TEAMS, "SYST", ("payers",), ["CEEDUMP"]), (_TEAMS, "SYST as billing", _BOTH, ["SYSOUT"]), (_TEAMS, "SYST", _BOTH, [])):
        config = zos_systems.load(json.dumps(file | {"connectors": [
            one | {"spool_dds": [dd]} for one, dd in zip(file["connectors"], ("CEEDUMP", "SYSOUT"), strict=True)]}))
        check = tools_for(_settings(), _turn(said, groups=groups, site=None, config=config))["jes_spool_read"].check
        assert [dd for dd in ("CEEDUMP", "SYSOUT") if check({"job_id": "JOB04711", "ddname": dd}, (), {})] == dds, (said, groups)


def test_without_a_default_the_question_names_only_the_users_own_systems():
    bare = zos_systems.load(json.dumps(_SYSTEMS))
    assert _turn("Show PAY.JCL(A)", site=None, config=bare).systems == ()
    assert _turn("Show PAY.JCL(A)", site=None, config=bare, groups=("staff",)).question() == _WHICH.format("SYSA, SYSB")
    # The answer to that question is a name alone: what to read stands in the message before it.
    said = ("Show PAY.JCL(A)", "SYSB")
    assert _turn(*said, site=None, config=bare).systems == ("SYSB",)
    assert zos_systems.read_question(bare, None, said) == "Show PAY.JCL(A)"


_BOTH, _OF_PAY, _OF_BILLING = ("payers", "billers"), {"SYST": "SYST as pay"}, {"SYST": "SYST as billing"}
_EITHER = _ACCOUNT.format("SYST as pay, SYST as billing")


@pytest.mark.parametrize(("said", "groups", "places", "says"), [
    # One permitted entry has the system: that one, whatever stands behind the name. Nothing tells of the other.
    (("Show PAY.JCL(A) on SYST",), ("billers",), _OF_BILLING, ""),
    (("Show PAY.JCL(A) on SYST as pay",), ("billers",), _OF_BILLING, ""),
    (("Show PAY.JCL(A)",), ("billers",), _OF_BILLING, "z/OS was read on SYST: the one system open to you here."),
    # Two have it: the user's words decide, else it is asked.
    (("Show PAY.JCL(A) on SYST",), _BOTH, {}, _EITHER),
    (("Show PAY.JCL(A) on syst  As Pay, please",), _BOTH, _OF_PAY, ""),
    (("Show SYST as billing:PAY.JCL(A)",), _BOTH, _OF_BILLING, ""),
    (("Is PAY.JCL(A) on SYST as pay the one on SYST as billing?",), _BOTH, {}, _EITHER),
    (("Show PAY.JCL(A) on SYST as payroll",), _BOTH, {}, _EITHER),
    (("Show PAY.JCL(A)",), _BOTH, {}, _WHICH.format("SYSA, SYST as pay, SYST as billing")),
    # The reply goes on with the question before it, and with the other system which that one names.
    (("Show PAY.JCL(A) on SYST", "SYST as billing"), _BOTH, _OF_BILLING, ""),
    (("Show PAY.JCL(A) on SYST", "pay"), _BOTH, _OF_PAY, ""),
    (("Show PAY.JCL(A)", "SYST", "as billing."), _BOTH, _OF_BILLING, ""),
    (("Compare PAY.JCL(A) on SYSA and SYST", "SYST as billing"), _BOTH, {"SYSA": "SYSA", **_OF_BILLING}, ""),
    (("Show PAY.JCL(A) on SYSA", "pay"), _BOTH, {"SYSA": "SYSA"}, ""),  # an answer to no question
    # A follow-up question keeps the account, and the answer says so. After messages that nobody knows it is asked again.
    (("What is on SYST as pay?", "Show PAY.JCL(A)"), _BOTH, _OF_PAY,
     "z/OS was read on SYST as pay: the last system you named in this chat."),
    (("What is on SYST as pay?", "Show PAY.JCL(A) on SYST"), _BOTH, _OF_PAY,
     "z/OS was read on SYST as pay: the z/OS account you named last for it in this chat."),
    (("on SYST as pay", None, "Show PAY.JCL(A) on SYST"), _BOTH, {}, _EITHER),
], ids=["one-team", "one-team-other-words", "one-team-only", "asked", "named", "typed", "two-named", "no-such", "no-system", "reply", "reply-entry",
        "reply-twice", "reply-two-systems", "no-reply", "follow-up", "follow-up-system", "gone"])
def test_the_account_on_a_system_of_two_teams_is_the_users_own_or_the_one_they_name(said, groups, places, says):
    config = zos_systems.load(json.dumps(_TEAMS))
    turn = _turn(*said, groups=groups, site=None, config=config)
    assert {name: turn.place(name) for name in _chosen(turn)} == places
    # A system that is open beside it is one with a single account: never SYST with the other one.
    assert {name: turn.place(name) for name in turn.systems[len(_chosen(turn)):]} == ({"SYSA": "SYSA"} if turn.open else {})
    if not places and says:
        assert turn.question() == says
        return
    closing = turn.closing(["SYST:OPS.JCL(A)"]) if "SYST" in places else ""
    assert closing == says
    known = [text for text in said if text]
    target = live_state.docs_question_target(zos_systems.read_question(config, None, known, turn.replies))
    assert target == ("PAY.JCL(A)" if "SYST" in places else None)
    if places == _OF_PAY:
        # The planner names the system alone, and never another account. A hint is that of the account's own entry.
        assert turn.take({"dataset": "A.B"}) == turn.take({"dataset": "A.B", "system": "SYST as pay"}) == ({"dataset": "A.B"}, "SYST")
        assert turn.take({"dataset": "A.B", "system": "SYST as billing"}) is None
        assert (turn.lanes(), turn.hints()) == ({"zos/pay"}, [f"- {'SYSA/' if turn.open else ''}SYST:PAY.JCL: ours"])


def test_nothing_tells_a_user_of_one_team_that_another_one_has_the_system_too():
    """In any chat all is as at a site whose file has SYST in the user's own entry alone."""
    rng, spoken = random.Random(0), (*_SPOKEN[:12], "SYST as pay", "SYST as billing", "pay", "as billing", "PAY.JCL(A) on SYST", None)
    pay, billing = _TEAMS["connectors"]
    for group, entries in ("payers", [pay]), ("billers", [{**pay, "systems": ["SYSA"]}, billing]):
        for _ in range(300):
            said, seen = rng.choices(spoken, k=rng.randint(1, 4)), []
            for file in (_TEAMS, {"default": "", "connectors": entries}):
                config = zos_systems.load(json.dumps(file))
                turn = _turn(*said, groups=(group,), site=None, config=config)
                seen.append((turn.systems, turn.names, turn.question(), turn.closing([f"{name}:PAY.JCL(A)" for name in turn.systems]), turn.section(),
                             turn.hints(), zos_systems.named_last(config, None, (group,), said)))
            assert seen[0] == seen[1] and "SYST as" not in str(seen), said


@pytest.mark.parametrize(("args", "taken"), [
    ({"dataset": "A.B", "system": "SYST"}, ({"dataset": "A.B"}, "SYST")),
    ({"dataset": "SYST:A.B"}, ({"dataset": "A.B"}, "SYST")),
    ({"dataset": "SYST:A.B", "system": "SYSA"}, None),
    ({"dataset": "syst:a.b(c)"}, ({"dataset": "A.B(C)"}, "SYST")), ({"dataset": "`SYST:A.B`"}, ({"dataset": "A.B"}, "SYST")),
    ({"dataset": "'SYST:A.B(C)'"}, ({"dataset": "A.B(C)"}, "SYST")), ({"dataset": "SYST:'A.B'"}, ({"dataset": "A.B"}, "SYST")),
    ({"library": "SYST:A.B", "prefix": "P*"}, ({"library": "A.B", "prefix": "P*"}, "SYST")),
    ({"job_id": "SYST:JOB01234"}, ({"job_id": "JOB01234"}, "SYST")), ({"dataset": "foo:a.b"}, None),
    ({"dataset": "A.B"}, None), ({"dataset": "A.B", "system": "SYSB"}, None), ({"dataset": "A.B", "system": ["SYSA"]}, None),
])
def test_a_request_goes_to_one_of_the_turns_systems_or_nowhere(args, taken):
    assert _turn("Compare SYSA and SYST").take(args) == taken
    # With one system the argument may be left out, and another system is still refused.
    assert _turn("on SYST").take({"dataset": "A.B"}) == ({"dataset": "A.B"}, "SYST")
    assert _turn("on SYST").take({"dataset": "A.B", "system": "SYSA"}) is None


@pytest.mark.parametrize("typed", [
    "SYST:PAY.PROD.JCL(NIGHT1)", "syst:pay.prod.jcl(night1)", "`SYST:PAY.PROD.JCL(NIGHT1)`", "'SYST:PAY.PROD.JCL(NIGHT1)'",
    "SYST:'PAY.PROD.JCL(NIGHT1)'", '"syst:pay.prod.jcl(night1)"', "(SYST:PAY.PROD.JCL(NIGHT1)).", "SYST:PAY.PROD.JCL", "syst:pay.jcl,"])
def test_a_name_copied_from_an_answer_is_the_name_it_shows(typed):
    question = f"Explain {typed} please"
    name = "PAY.JCL" if "pay.jcl" in typed else "PAY.PROD.JCL" + "(NIGHT1)" * ("(n" in typed.lower())
    assert _turn(question).systems == ("SYST",)
    assert live_state.docs_question_target(zos_systems.read_question(_CONFIG, _SITE, (question,))) == name


def test_any_other_text_with_a_colon_stays_as_it_is():
    for text in ("see https://a.example.com/x.y", "at 10:30.45 on C:temp.file.txt", "ftp foo:a.b.c", "SYST: PAY.PROD.JCL",
                 "הקובץ: ב-PAY.PROD.JCL"):
        assert zos_systems.read_question(_CONFIG, _SITE, (text,)) == text


@pytest.mark.parametrize("typed", ["QQ9:PAY.PROD.JCL", "qq9:pay.prod.jcl(night2)", "'qq9:pay.prod.jcl'", "my-host:'pay.prod.jcl'", "`QQ9:PAY.JCL(N)`"])
def test_an_unknown_word_in_the_place_of_the_system_asks_which_one(typed):
    question = f"Explain {typed}"
    target = live_state.docs_question_target(zos_systems.read_question(_CONFIG, _SITE, (question,)))
    assert _turn(question).systems == () and target is not None and target.startswith("PAY.")


def test_the_three_owners_of_a_system_name_have_one_form():
    assert site_map._SYSTEM.pattern == systems_file._SYSTEM.pattern == zos_names.ZOS_SYSTEM
    assert zos_systems._ID.pattern == systems_file._ID.pattern
    assert zos_systems.CONNECTORS_MAX == systems_file.CONNECTORS_MAX


# --- the loop --------------------------------------------------------------------------------


def _research(query, *asks, there=(), groups=("admins",), before=(), earlier=(), step0=None, client=None, silent=None, **over):
    """(targets read, the ledger, the planning prompts); each ask is the arguments of one dataset_read, or
    with `tool` of another one, `there` maps SYSTEM:NAME to its text and `silent` a system to the code of its every call.
    With a `client` its bridges are read."""
    sent, prompts, asked, there = [], [], list(asks), dict(there)

    class Planner:
        async def chat(self, messages, **_):
            prompts.append(messages[-1].content)
            args = dict(asked.pop(0)) if asked else None
            step = {"done": True} if args is None else {"tool": args.pop("tool", "dataset_read"), "args": args}
            return ChatResult(content=json.dumps(step), finish_reason="stop")

    settings = _settings(zos_systems=json.dumps(_SYSTEMS), **{"tool_research_replan_enabled": True, **over})

    async def read(asked, step, timeout_s):
        target = asked.key
        sent.append(target)
        kind = live_state.ZosListing if asked.tool == "member_list" else live_state.ZosObservation
        if client is not None:
            return live_state.read_named(settings, client, "r", kind, asked, "c" * 64, step=step)
        if silent and (code := silent.get(target.partition(":")[0])):
            return kind(target=target, outcome="unavailable", code=code)
        return kind(target=target, outcome="complete" if target in there else "not_found",
                    code=None if target in there else "not_found", acquired_at="2026-12-23T10:00:00Z", body=there.get(target, ""))

    async def search(query, step):
        raise AssertionError("no search is offered")

    ledger = asyncio.run(answer_tools.run_tool_research(
        searched=(query,), hits=[_hit()], step0=step0, catalogue=("dataset_read", "member_list"), read=read, search=search,
        deps=AnswerCoreDeps(settings=settings, llm=Planner(), retrieve=search), said=(*before, query),
        systems=_turn(*before, query, groups=groups), earlier=[one.line() for one in earlier], earlier_names=zos_targets(earlier)))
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


_JOB = "PAY.JCL(NIGHT1)"
_BY_DEFAULT = "z/OS was read on SYSA: the site's default, because the question names no system that is open to you here."


@pytest.mark.parametrize(("asks", "there", "sent", "closing"), [
    ([{"dataset": _JOB}], [f"SYST:{_JOB}"], [f"SYSA:{_JOB}", f"SYST:{_JOB}"], f"{_BY_DEFAULT} It was also read on SYST."),
    # Also when the planner writes the first system into its request: the question names none.
    ([{"dataset": _JOB, "system": "SYSA"}], [f"SYST:{_JOB}"], [f"SYSA:{_JOB}", f"SYST:{_JOB}"], f"{_BY_DEFAULT} It was also read on SYST."),
    ([{"dataset": _JOB}], [], [f"SYSA:{_JOB}", f"SYST:{_JOB}"], f"{_BY_DEFAULT} It was also read on SYST."),
    ([{"dataset": _JOB}], [f"SYSA:{_JOB}"], [f"SYSA:{_JOB}"], _BY_DEFAULT),
    # The right one, named by the planner.
    ([{"dataset": _JOB, "system": "SYST"}], [f"SYST:{_JOB}"], [f"SYST:{_JOB}"],
     "The question names no system that is open to you here. z/OS was read on SYST."),
    # A kind of library is the one of each system, looked in once the first system's own are all tried.
    ([{"dataset": "JCLLIB(PAY1)"}], ["SYST:BATCH.TEST.JCLLIB(PAY1)"], ["SYSA:BATCH.PROD.JCLLIB(PAY1)", "SYST:BATCH.TEST.JCLLIB(PAY1)"],
     f"{_BY_DEFAULT} It was also read on SYST."),
    ([{"dataset": "PARMLIB(PROG07)"}], [], ["SYSA:OPS.SYSA.PARMLIB(PROG07)"], f"{_BY_DEFAULT} Not looked for on SYST: PARMLIB(PROG07). Name the system to have it read there."),
    ([{"tool": "member_list", "library": "JCLLIB", "prefix": "PAY"}], [], ["SYSA:BATCH.PROD.JCLLIB(PAY*)", "SYST:BATCH.TEST.JCLLIB(PAY*)"], f"{_BY_DEFAULT} It was also read on SYST."),
    # A list without a member shows no more than one that is not found.
    ([{"tool": "member_list", "library": "JCLLIB", "prefix": "PAY"}], ["SYSA:BATCH.PROD.JCLLIB(PAY*)"],
     ["SYSA:BATCH.PROD.JCLLIB(PAY*)", "SYST:BATCH.TEST.JCLLIB(PAY*)"], f"{_BY_DEFAULT} It was also read on SYST."),
    # What a text read on one system names is that system's, and is looked for there alone.
    ([{"dataset": _JOB}, {"dataset": "PAY.NIGHT.PARM"}], [f"SYST:{_JOB}"], [f"SYSA:{_JOB}", f"SYST:{_JOB}", "SYST:PAY.NIGHT.PARM"],
     f"{_BY_DEFAULT} It was also read on SYST."),
    # Several kinds: those of each system, one system after the other.
    ([{"dataset": "JCLLIB|LINKLIB(PAY1)"}], ["SYST:BATCH.TEST.JCLLIB(PAY1*)", "SYST:BATCH.TEST.JCLLIB(PAY1)"],
     ["SYSA:BATCH.PROD.JCLLIB(PAY1*)", "SYSA:OPS.RESA01.LINKLIB(PAY1*)", "SYST:BATCH.TEST.JCLLIB(PAY1*)", "SYST:BATCH.TEST.JCLLIB(PAY1)",
      "SYST:OPS.REST01.LINKLIB(PAY1*)"], f"{_BY_DEFAULT} It was also read on SYST."),
], ids=["elsewhere", "first-named", "nowhere", "on-the-first", "right-one-named", "kind", "kind-not-yet", "members", "empty-list", "named-by-a-text", "kinds"])
def test_what_a_system_that_nobody_named_does_not_have_is_looked_for_on_the_others(asks, there, sent, closing):
    text = "//NIGHT1 JOB 1\n//PARM DD DSN=PAY.NIGHT.PARM,DISP=SHR"
    made, ledger, prompts = _research(f"What is in {_JOB}, jcllib PAY1 and parmlib PROG07?", *asks, there=dict.fromkeys(there, text),
                                      tool_research_max_zos_calls=len(asks) + 1)
    assert made == sent and ledger.refused == () and ledger.closing == closing
    # In the same step and as no call of the planner's, whose next prompt has what each system said.
    assert len(prompts) == len(asks) + 1 and all(one in prompts[-1] for one in sent)


def test_c_is_asked_for_on_another_system_only_where_z_os_said_that_the_program_is_not_there():
    """A call that ran out of its time can have found it, and C takes long to make."""
    everywhere = {"connectors": [{**one, "program_reader": True} for one in _SYSTEMS["connectors"]], "default": _SYSTEMS["default"]}
    turn = _turn("What does NIGHT1 do?", config=zos_systems.load(json.dumps(everywhere)))
    seen = {}
    for show in ("overview", "c"):
        read = live_state.program_request({"library": "PAY.LOAD", "member": "NIGHT1", "show": show}, c=True).on("SYSA")
        for code in ("not_readable", "not_found", "not_online", "timeout", "tool_error"):
            made = live_state.ZosProgram.failed(read, code)
            seen[show, code] = [one.key.partition(":")[0] for one in elsewhere.looks(turn, None, [read], [read], [made])]
        # What the decompiler has no C for was found: that is an answer, and the end of the look.
        assert not elsewhere.missed(live_state.ZosProgram(target=read.shown, outcome="complete", body="There is no C of this program here"))
    there = ["SYST"]
    assert {code for (show, code), systems in seen.items() if show == "c" and systems == there} == {"not_readable", "not_found", "not_online"}
    assert all(systems == there for (show, _), systems in seen.items() if show == "overview")


def _of_splunk(*rows, window=None):
    return SplunkObservation("failed-steps days=1", 1, "complete", body="\n".join(map(json.dumps, rows)), rows=len(rows), window=window)


def _of_zos(target, body):
    return live_state.ZosJobStatus(target=target, outcome="complete", body=body)


_NIGHT, _READS_PROGRAMS = {"job_name": "NIGHT1"}, json.loads(json.dumps(_SYSTEMS).replace('"hints": []', '"hints": [], "program_reader": true'))


@pytest.mark.parametrize(("said", "tool", "args", "made", "goes"), [
    # In place of the default the system that the rows of Splunk show, by any of its names: the rows of what is asked for, else all.
    ("Why did NIGHT1 fail?", "job_status", _NIGHT, [_of_splunk({"job": "NIGHT1", "system": "SYST"}, {"job": "DAY1", "system": "SYSB"})], ("SYST", True)),
    ("Why did NIGHT1 fail?", "job_status", _NIGHT, [_of_splunk({"job": "DAY1", "system": "prodb"})], ("SYSB", True)),
    # No system of a row that names the job, and none of another job in its place.
    ("Why did NIGHT1 fail?", "job_status", _NIGHT, [_of_splunk({"job": "NIGHT1"}, {"job": "DAY1", "system": "SYST"})], ("SYSA", True)),
    # A step may be called as a system is. In a search of the site's own a system stands in a column that holds nothing else.
    ("Why did NIGHT1 fail?", "job_status", _NIGHT, [_of_splunk({"job": "NIGHT1", "step": "SYST", "system": "SYSB"})], ("SYSB", True)),
    ("Why did NIGHT1 fail?", "job_status", _NIGHT,
     [_of_splunk({"job": "NIGHT1", "step": "SYST", "sid": "prodb"}, {"job": "NIGHT1", "step": "S2", "sid": "prodb"}, window="the last hour")], ("SYSB", True)),
    # So may the job itself that is asked for.
    ("Why did the last one fail?", "job_status", {"job_name": "SYST"}, [_of_splunk({"job": "SYST", "sid": "prodb"}, window="the last hour")], ("SYSB", True)),
    ("Why did NIGHT1 fail?", "job_status", _NIGHT, [_of_splunk({"job": "NIGHT1", "system": "SYST"}, {"job": "NIGHT1", "system": "SYSB"})], ("SYSA", True)),
    ("Why did NIGHT1 fail?", "job_status", _NIGHT, [], ("SYSA", True)),
    # What was read on one system and names it comes first, and then it is looked for there alone. An empty list names nothing.
    ("Why did NIGHT1 fail?", "jes_spool_read", {"job_id": "JOB00131"},
     [_of_splunk({"job": "NIGHT1", "job_number": "JOB00131", "system": "SYSB"}), _of_zos("SYST:NIGHT1", "NIGHT1 JOB00131 OUTPUT")], ("SYST", False)),
    ("Why did NIGHT1 fail?", "job_status", _NIGHT, [_of_zos("SYST:NIGHT1", f"NIGHT1: {live_state.JOBS_NONE_LINE}")], ("SYSA", True)),
    # The system that the user named last in the chat, and the only one that reads programs.
    ("on SYSB|and NIGHT1?", "job_status", _NIGHT, [_of_splunk({"job": "NIGHT1", "system": "SYST"})], ("SYSB", True)),
    ("What does it do?", "zos_program_text", {"dataset": "PAY.LOAD(NIGHT1)"}, [], ("SYST", True)),
    ("Why did NIGHT1 fail on SYSA?", "job_status", _NIGHT, [_of_splunk({"job": "NIGHT1", "system": "SYST"})], ("SYSA", False)),
], ids=["rows", "rows-of-others", "row-without-one", "step-like-a-system", "column-of-the-site", "job-like-a-system", "rows-of-two", "default", "named-by-a-text", "empty-list",
        "earlier", "programs", "named-by-the-user"])
def test_a_request_without_a_system_goes_where_the_data_point(said, tool, args, made, goes):
    turn = _turn(*said.split("|"), config=zos_systems.load(json.dumps(_READS_PROGRAMS)))
    there, look_on = elsewhere.asked_on(turn, tool, args, made)
    assert there is not None and (there[1], look_on) == goes


@pytest.mark.anyio
async def test_rows_that_show_no_system_say_so_at_a_site_with_several(monkeypatch):
    """Else a job is taken for one of the system that the question is about. The site of one is told what it was told before."""
    line, alone = "A row that names no system does not show on which z/OS system the job ran: it may be any of the site's.", dict(_SYSTEMS["connectors"][1])
    for config, site, rows, says in (
            (_SYSTEMS, None, [_NIGHT, _NIGHT], True), (_SYSTEMS, None, [{**_NIGHT, "system": "SYST"}, {**_NIGHT, "system": "unknown"}], True),
            (_SYSTEMS, None, [{**_NIGHT, "system": "SYST"}], False), (_SYSTEMS, None, [], False),
            (None, EXAMPLE, [_NIGHT], True), ({**_SYSTEMS, "connectors": [alone]}, None, [_NIGHT], False), (None, None, [_NIGHT], False)):
        monkeypatch.setattr(live_reads, "splunk_search", AsyncMock(return_value=replace(_of_splunk(*rows), received=len(rows))))
        made = await live_reads.read_live(
            _settings(zos_systems=json.dumps(config) if config else "", tool_research_site_map=json.dumps(site) if site else ""), live_reads.LiveClients(),
            SourceRead("splunk_search", "failed-steps days=1", {"template": "failed-steps", "parameters": {"days": 1}}, "failed-steps days=1"), "tag",
            said=(), request_id="r", step=1, timeout_s=5, max_chars=99)
        assert (line in made.prompt_block(4000)[0]) is says and line not in made.ledger_line(), (config, rows)


def test_a_site_with_one_system_is_told_what_it_was_told_before():
    """Kills: a sentence for a question that names no system where there is nothing to choose from. These are the texts of the release before."""
    config = zos_systems.load(json.dumps({"default": "", "connectors": [{**_SYSTEMS["connectors"][0], "systems": ["SYSA"]}]}))
    turn = _turn("PROG00 on SYSA", "And IEASYS00 of the parmlib?", config=config, site=replace(_SITE, systems=_SITE.systems[:1]))
    alone = {**EXAMPLE, "systems": {"SYSA": EXAMPLE["systems"]["SYSA"]}, "roles": {"parmlib": EXAMPLE["roles"]["parmlib"]}}
    for one in (turn, None):
        guide = tool_guidance.Guidance(_settings(alone), ("dataset_read",), ("And IEASYS00 of the parmlib?",), said=("PROG00 on SYSA", "IEASYS00?"), turn=one)
        guide.refused(1, "dataset_read", {}, "invalid_arguments", key="system")
        assert guide.corrections_section([]).endswith('or one that is not listed above. Give "system", exactly one of those listed.')
        assert "System SYSA (also PRODA), the last one the user named in this chat:" in guide.map_section([])
    assert (text := turn.section()) and text.startswith("Every z/OS read of this turn goes to system SYSA.") and not turn.open


def test_the_planner_is_shown_the_systems_it_must_choose_from():
    prompt = _research(f"What is in {_JOB}?", {"dataset": _JOB, "system": "SYSX"}, {"dataset": _JOB, "system": "SYST"}, there={f"SYST:{_JOB}": "X"})
    assert ('The query names no z/OS system that this turn may read. A z/OS request without "system" goes to SYSA, the site\'s default. To read '
            'on another one give "system", exactly one of: "SYSA", "SYSB", "SYST".') in prompt[2][0]
    assert 'Give "system", exactly one of: "SYSA", "SYSB", "SYST".' in prompt[2][1] and prompt[0] == [f"SYST:{_JOB}"]
    # Two systems of one connector are read through one z/OS user on one host: nothing is looked for a second time.
    sent, _, prompts = _research(f"What is in {_JOB}?", {"dataset": _JOB}, groups=("staff",))
    assert sent == [f"SYSA:{_JOB}"] and "looked for on the others" not in prompts[0] and "SYST" not in prompts[0].replace("shared with SYST", "")


def test_a_read_that_the_question_itself_asked_for_is_looked_for_before_the_planner_is_asked():
    missed = live_state.ZosObservation(target=f"SYSA:{_JOB}", outcome="not_found", code="not_found")
    sent, ledger, prompts = _research(f"What is in {_JOB}?", there={f"SYST:{_JOB}": "//NIGHT1 JOB 1"}, step0=missed)
    assert sent == [f"SYST:{_JOB}"] and "//NIGHT1 JOB 1" in prompts[0] and len(ledger.observations) == 2


def test_no_answer_hides_that_a_system_was_not_asked(sides, monkeypatch):
    """Past the reads of a question, and where the other connector keeps its last refused names for those who ask for it."""
    monkeypatch.setattr(answer_tools, "ZOS_READS_MAX", 1)
    sent, ledger, _ = _research(f"What is in {_JOB}?", {"dataset": _JOB})
    assert sent == [f"SYSA:{_JOB}"] and ledger.closing == f"{_BY_DEFAULT} Not looked for on SYST: {_JOB}. Name the system to have it read there."
    monkeypatch.undo()
    for name, token in _TOKENS.items():
        monkeypatch.setenv(f"ZOWE_MCP_AUTH_TOKEN_{name.upper()}", token)
    client, names = _client(sides), [f"PAY.JCL(NONE{n})" for n in range(3)]

    def looked(*asks):
        _, ledger, _ = _research(f"Which of {', '.join(names)} are there?", *asks, client=client, tool_research_max_zos_calls=len(asks))
        return [(one.target.partition(":")[0], one.code) for one in ledger.observations], ledger.text() or "", ledger.closing

    made, text, closing = looked(*({"dataset": name} for name in names))
    assert made == [*[("SYSA", "not_readable"), ("SYST", "not_readable")] * 2, ("SYSA", "not_readable"), ("SYST", "not_asked")]
    assert closing == f"{_BY_DEFAULT} It was also read on SYST. Not looked for on SYST: {names[2]}. Name the system to have it read there."
    assert "z/OS read of SYST:PAY.JCL(NONE2) not used" in text and "it was not asked for there" in text
    # Half of what one user may miss there is left for the names that are asked for on that system; then the answer says no more that it was not.
    made, text, closing = looked({"dataset": names[2]}, {"dataset": names[2], "system": "SYST"})
    assert made == [("SYSA", "not_readable"), ("SYST", "not_readable")] and "not asked for" not in text and closing == f"{_BY_DEFAULT} It was also read on SYST."
    assert [_read(client, "SYST", f"PAY.JCL(MINE{n})").code for n in range(2)] == ["not_readable", "names_held"]
    # No copy on disk on the first one: it may be on the other.
    sides["prod"] = _Side(("SYSA", "SYSB"))
    client = _client(sides)
    assert looked({"dataset": names[0]})[0] == [("SYSA", "not_online"), ("SYST", "not_readable")]


def test_a_refused_logon_closes_its_own_system_and_no_other():
    asks = [{"dataset": f"PAY.JCL(NIGHT{n})", "system": system} for n, system in enumerate(("SYSA", "SYSA", "SYST"))]
    sent, ledger, _ = _research("Compare PAY.JCL on SYSA and SYST", *asks, silent={"SYSA": "logon_failed"}, tool_research_max_zos_calls=6)
    assert sent == ["SYSA:PAY.JCL(NIGHT0)", "SYST:PAY.JCL(NIGHT2)"] and ledger.refused == ((2, "source_closed"),)


@pytest.mark.parametrize(("question", "plans"), [
    ("Explain PAY.JCL(NIGHT9)", ()), ("Explain PAY.JCL(NIGHT9)", ('{"done": true}',)),
    ("What do PAY.JCL(NIGHT1) and PAY.JCL(NIGHT9) run?", ('{"tool": "dataset_read", "args": {"dataset": "PAY.JCL(NIGHT9)"}}',)),
], ids=["ordinary", "first-read", "planned"])
def test_a_system_whose_account_nobody_said_is_named_as_one_where_it_was_not_looked_for(tools, sides, monkeypatch, question, plans):  # noqa: F811
    """The user has SYST with two accounts. No turn may choose one for them, and no answer is silent about it."""
    third = {"id": "test", "url": "http://test", "systems": ["SYSB"], "groups": ["payers"], "hints": []}
    sides["test"] = _Side(("SYSB",))
    _permit(monkeypatch, zos="payers,billers")
    monkeypatch.setattr(app_mod.settings, "zowe_mcp_security_product_decides", "datasets")
    for more, also in ([], ""), ([third], " It was also read on SYSB."):
        config = {"default": "SYSA", "connectors": [*_TEAMS["connectors"], *more]}
        monkeypatch.setattr(app_mod.settings, "zos_systems", json.dumps(config))
        monkeypatch.setattr(app_mod, "zowe_mcp", _client(sides, config))
        tools.plan(*plans)
        text = _shown(_post_as(tools, [*_BOTH], _chat_payload(question, **({"tool_research": True} if plans else {})))[0], True)[0]
        assert " Not looked for on SYST: PAY.JCL(NIGHT9). Name the system to have it read there." in text and f"{_BY_DEFAULT}{also}" in text
    assert sides["billing"].logons == 0


_DAY = "PAY.JCL(DAY1)"


@pytest.mark.parametrize(("silent", "sent", "closing"), [
    # A system without an answer may have it or not: it is looked for on the other one, and only that one was read.
    ({"SYSA": "timeout"}, [f"SYSA:{_JOB}", f"SYST:{_JOB}", f"SYSA:{_DAY}", f"SYST:{_DAY}"],
     "The question names no system that is open to you here. z/OS was read on SYST."),
    # One that did not answer a look gets no second one.
    ({"SYSA": "jes_unavailable", "SYST": "timeout"}, [f"SYSA:{_JOB}", f"SYST:{_JOB}", f"SYSA:{_DAY}"],
     f"{_BY_DEFAULT} Not looked for on SYST: {_DAY}. Name the system to have it read there."),
    # After a refused logon there is no look at all: the systems may share their users, which are suspended after a few refusals.
    # Of this question, which may read z/OS more often than shipped, the refused system is not asked again either.
    ({"SYSA": "logon_failed"}, [f"SYSA:{_JOB}"], f"{_BY_DEFAULT} Not looked for on SYST: {_JOB}. Name the system to have it read there."),
], ids=["first-silent", "both-silent", "logon-refused"])
def test_a_system_that_does_not_answer_is_neither_the_end_nor_said_to_be_read(silent, sent, closing):
    made, ledger, _ = _research(f"What do {_JOB} and {_DAY} run?", {"dataset": _JOB}, {"dataset": _DAY}, silent=silent,
                                there={f"SYST:{one}": "//A JOB 1" for one in (_JOB, _DAY)})
    assert made == sent and ledger.closing == closing


def test_a_call_map_is_made_on_the_system_that_is_asked_alone_and_the_answer_says_so():
    """It is many reads of the other system."""
    reader = {"program_reader": True, "program_map": True}
    for there, advice in (reader, " Name the system to have it read there."), ({}, ""):
        prod, test = _SYSTEMS["connectors"]
        turn = _turn("Whom does NIGHT1 call?", config=zos_systems.load(json.dumps({**_SYSTEMS, "connectors": [prod | reader, test | there]})))
        read = live_state.map_request({"library": "PAY.LOAD", "member": "NIGHT1"}).on("SYSA")
        made = live_state.ZosProgramMap(target="SYSA:PAY.LOAD(NIGHT1)", outcome="not_found", code="not_readable")
        assert elsewhere.missed(made) and elsewhere.looks(turn, None, [read], [read], [made]) == []
        assert elsewhere.not_looked_for(turn, None, [made], [read]) == f"Not looked for on SYST: PAY.LOAD(NIGHT1).{advice}"
        assert 'ask for a name once. Only for zos_program_map it is not: give its "system".' in turn.section()


def test_a_kind_of_library_is_the_one_of_the_system_the_read_goes_to():
    sent, _, _ = _research("Compare member IEASYS00 of the parmlib of SYSA and SYST",
                           {"dataset": "SYS1.PARMLIB(IEASYS00)", "system": "SYST"}, {"dataset": "SYS1.PARMLIB(IEASYS00)", "system": "SYSA"},
                           there={"SYST:OPS.SYST.PARMLIB(IEASYS00)": "A", "SYSA:OPS.SYSA.PARMLIB(IEASYS00)": "B"})
    assert sent == ["SYST:OPS.SYST.PARMLIB(IEASYS00)", "SYSA:OPS.SYSA.PARMLIB(IEASYS00)"]
    # A member that one system holds is not looked for on the next one when the same is asked again.
    held = ["SYSA:BATCH.PROD.JCLLIB(PAY1)", "SYST:BATCH.TEST.JCLLIB(PAY1)"]
    assert _research("What does PAY1 do?", *[{"dataset": "JCLLIB|LINKLIB(PAY1)"}] * 2, there=dict.fromkeys(
        [*held, *(name.replace(")", "*)") for name in held)], "//PAY1 JOB"))[0] == [held[0].replace(")", "*)"), held[0], "SYSA:OPS.RESA01.LINKLIB(PAY1*)"]


def test_a_member_is_followed_on_its_own_system_and_the_answer_says_why_that_one():
    job = "//NIGHT1 JOB 1\n// JCLLIB ORDER=(OPS.SHARED.PROCLIB)\n//S1 EXEC PAYPROC\n"
    sent, ledger, _ = _research(
        "What does PAY.JCL(NIGHT1) run?", {"dataset": "PAY.JCL(NIGHT1)", "with_members": True},
        there={"SYSA:PAY.JCL(NIGHT1)": job, "SYSA:OPS.SYSA.PROCLIB(PAYPROC)": "//PAYPROC PROC\n"},
        tool_research_follow_enabled=True)
    # The job's own library, then the site's PROCLIB of that system: none of another one.
    assert sent == ["SYSA:PAY.JCL(NIGHT1)", "SYSA:OPS.SHARED.PROCLIB(*)", "SYSA:OPS.SYSA.PROCLIB(PAYPROC)"]
    assert ledger.closing == (
        "z/OS was read on SYSA: the site's default, because the question names no system that is open to you here. "
        "The site says of SYSA:OPS.SHARED.PROCLIB: shared with SYST, prefer the libraries of SYSA.")
    assert (ledger.text() or "").endswith(ledger.closing)


def test_a_member_and_those_it_uses_are_followed_on_the_other_system_that_has_it():
    job = "//NIGHT1 JOB 1\n// JCLLIB ORDER=(OPS.SHARED.PROCLIB)\n//S1 EXEC PAYPROC\n"
    sent, ledger, _ = _research(
        "What does PAY.JCL(NIGHT1) run?", {"dataset": "PAY.JCL(NIGHT1)", "with_members": True},
        there={"SYST:PAY.JCL(NIGHT1)": job, "SYST:OPS.SYST.PROCLIB(PAYPROC)": "//PAYPROC PROC\n"}, tool_research_follow_enabled=True)
    assert sent == ["SYSA:PAY.JCL(NIGHT1)", "SYST:PAY.JCL(NIGHT1)", "SYST:OPS.SHARED.PROCLIB(*)", "SYST:OPS.SYST.PROCLIB(PAYPROC)"]
    assert "//PAYPROC PROC" in [one.body.strip() for one in ledger.observations]


@pytest.mark.parametrize("typed", ["SYST:PAY.JCL(NIGHT1)", "syst:pay.jcl(night1)", "`SYST:PAY.JCL(NIGHT1)`", "'syst:pay.jcl(night1)'"])
def test_research_and_the_follower_take_a_name_as_the_user_pasted_it(typed):
    job = "//NIGHT1 JOB 1\n// JCLLIB ORDER=(OPS.SHARED.PROCLIB)\n//S1 EXEC PAYPROC\n"
    sent, _, _ = _research(
        f"What does {typed} run?", {"dataset": typed, "with_members": True},
        there={"SYST:PAY.JCL(NIGHT1)": job, "SYST:OPS.SYST.PROCLIB(PAYPROC)": "//PAYPROC PROC\n"}, tool_research_follow_enabled=True)
    assert sent[0] == "SYST:PAY.JCL(NIGHT1)" and len(sent) > 1 and all(one.startswith("SYST:") for one in sent)


def test_the_answers_prompt_explains_the_form_only_where_names_carry_a_system():
    def system(*targets):
        reads = [live_state.ZosObservation(target=target, outcome="complete", code=None, acquired_at="2026-12-23T10:00:00Z", body="X")
                 for target in targets]
        settings = _settings(answer_observation_evidence_enabled=False)
        return build_messages("q", [], settings=settings, zos=tuple(reads)).messages[0].content

    one = system("A.B") + live_state.SYSTEM_PROMPT_SYSTEMS_EXTENSION
    assert system("SYSA:A.B") == system("SYSA:A.B", "SYSA:A.C") == one
    assert system("SYSA:A.B", "SYST:A.B") == one + live_state.SYSTEM_PROMPT_SEVERAL_SYSTEMS_EXTENSION


def test_an_earlier_read_is_listed_and_taken_out_with_its_system():
    line = ("Live reads for this answer:\n1. [z/OS observation] SYSA:PAY.JCL(NIGHT1): read from z/OS, acquired_at "
            "2026-12-23T10:00:00Z, outcome: complete.\n2. z/OS read of SYST:PAY.JCL(NIGHT1) not used, acquired_at "
            "2026-12-23T10:00:01Z, outcome: not_found (not_found): the target was not found. This holds for "
            "system SYST only.\n3. z/OS read of SYST:PAY.JCL(NIGHT2) not used, outcome: denied (not_asked): it was not asked for there, because "
            "names were refused there a short time ago; name this system in a question to have it read.\n\nText.")
    chat = [ChatMessage(role="user", content="q"), ChatMessage(role="assistant", content=line)]

    on = _settings(tool_research_earlier_reads_enabled=True)

    def listed(*systems):
        return [read.target for read in earlier_reads(chat, on, ("dataset_read",), systems=systems)]

    # What was not asked for is no earlier read, and none that was refused.
    assert listed("SYSA", "SYST") == ["SYSA:PAY.JCL(NIGHT1)", "SYST:PAY.JCL(NIGHT1)"]
    assert live_state.ZosObservation(target="SYST:PAY.JCL(NIGHT2)", outcome="denied", code="not_asked").ledger_line() in line
    assert listed("SYST") == ["SYST:PAY.JCL(NIGHT1)"] and listed("") == [] and listed() == []
    # The summary of a chat keeps the name and the time of the read, with its system.
    assert state_of_play._stripped(chat[1]) == (
        "A z/OS reading was taken out here: SYSA:PAY.JCL(NIGHT1), read at 2026-12-23T10:00:00Z.", 1)


def test_an_earlier_read_names_its_data_set_on_its_own_system_only():
    sent, _, _ = _research(
        "Compare the night jobs of SYSA and SYST", {"dataset": "PAY.JCL(NIGHT2)", "system": "SYST"}, {"dataset": "SYSA:PAY.JCL(NIGHT2)"},
        earlier=[EarlierRead("zos", "dataset_read", "SYSA:PAY.JCL(NIGHT1)", "complete")], zowe_mcp_security_product_decides="datasets")
    assert sent == ["SYSA:PAY.JCL(NIGHT2)"]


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
        for name in self.files:
            library, _, member = name.rstrip(")").partition("(")
            session.mvs_lists.setdefault(f"'{library}(*)'", ["Name     VV.MM    Created       Changed     Size  Init   Mod   Id"]).append(member)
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
    return {"prod": _Side(("SYSA", "SYSB"), {"PAY.JCL(NIGHT1)": "ON PROD"}), "test": _Side(("SYST",), {"PAY.JCL(NIGHT1)": "ON TEST"}),
            "pay": _Side(("SYSA", "SYST"), {"PAY.JCL(NIGHT1)": "OF PAY"}), "billing": _Side(("SYST",), {"PAY.JCL(NIGHT1)": "OF BILLING"})}


def _client(sides, config=_SYSTEMS) -> SystemsZoweMCP:
    http = httpx2.Client(transport=httpx2.MockTransport(lambda request: sides[request.url.host].answer(request)))
    made = build_zowe_mcp(_settings(zos_systems=json.dumps(config)), http)
    assert isinstance(made, SystemsZoweMCP)
    return made


def _read(client, system, name="PAY.JCL(NIGHT1)"):
    return live_state.read_named(_settings(zos_systems=json.dumps(_SYSTEMS)), client, "r", live_state.ZosObservation,
                                 live_state.dataset_request({"dataset": name}).on(system), "c" * 64, step=1)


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


def test_two_teams_on_one_system_each_read_with_their_own_account(tools, sides, monkeypatch, caplog):  # noqa: F811
    """Through the chat: who has two accounts is asked, and the reply goes on with the question before it."""
    caplog.set_level("INFO")
    monkeypatch.setattr(app_mod.settings, "zos_systems", json.dumps(_TEAMS))
    monkeypatch.setattr(app_mod.settings, "zowe_mcp_security_product_decides", "datasets")
    monkeypatch.setattr(app_mod, "zowe_mcp", client := _client(sides, _TEAMS))
    _permit(monkeypatch, zos="payers,billers")
    first = {"role": "user", "content": "Explain PAY.JCL(NIGHT1) on SYST"}
    asked = {"role": "assistant", "content": _EITHER}

    def answer(groups, question, *history):
        before = [sides[one].logons for one in ("pay", "billing")]
        text = _shown(_post_as(tools, [*groups], _chat_payload(question, history=[*history]))[0], True)[0]
        return text, [sides[one].logons - n for one, n in zip(("pay", "billing"), before, strict=True)]

    text, read = answer(["billers"], first["content"])
    assert read == [0, 1] and text.startswith("[z/OS observation] SYST:PAY.JCL(NIGHT1): read from z/OS")
    assert " as " not in text.partition("\n\n")[0] and "SYST as" not in text and "pay" not in text
    text, read = answer(_BOTH, first["content"])
    assert read == [0, 0] and text.startswith(_EITHER)
    text, read = answer(_BOTH, "pay", first, asked)
    assert read == [1, 0] and text.startswith("[z/OS observation] SYST:PAY.JCL(NIGHT1): read from z/OS")
    text, read = answer(_BOTH, "And what does PAY.JCL(NIGHT1) do?", first, asked, {"role": "user", "content": "SYST as billing"}, asked)
    assert read == [0, 1] and "z/OS was read on SYST as billing: the last system you named in this chat." in text
    audit = [json.loads(r.getMessage()) for r in caplog.records if '"live_fetch"' in r.getMessage()]
    assert [(line["system"], line["connector"]) for line in audit] == [("SYST", "billing"), ("SYST", "pay"), ("SYST", "billing")]
    # A system without its account leads to no connector at all.
    with pytest.raises(ZoweMCPError, match="no z/OS connector speaks for this system"):
        client.call_tool("dataset_read", {"dataset": "A.B"}, system="SYST")
    # Research is told of what the chat read before only while one entry has the system: with two the chat does not say with which account it was read.
    monkeypatch.setattr(app_mod.settings, "tool_research_earlier_reads_enabled", True)
    for entries in _TEAMS["connectors"][1:], _TEAMS["connectors"]:
        monkeypatch.setattr(app_mod.settings, "zos_systems", json.dumps({**_TEAMS, "connectors": entries}))
        tools.plan('{"done": true}')
        _, prompts = _post_as(tools, ["billers"], _chat_payload(
            "What else runs on SYST?", history=[first, {"role": "assistant", "content": text}], tool_research=True))
        assert ("- z/OS dataset_read SYST:PAY.JCL(NIGHT1), outcome: complete" in prompts[0][1][1]) is (len(entries) == 1)
    tools.plan(json.dumps({"tool": "dataset_read", "args": {"dataset": "PAY.JCL(NIGHT1)"}}), '{"done": true}')
    before = sides["pay"].logons
    _post_as(tools, [*_BOTH], _chat_payload("What does PAY.JCL start on SYST as pay?", tool_research=True))
    assert sides["pay"].logons == before + 1


def test_the_check_of_the_site_map_asks_with_each_account_of_a_system(sides, monkeypatch, capsys):
    site = {"systems": {"SYSA": {}, "SYST": {}}, "roles": {"joblib": {"purpose": "jobs", "libraries": ["PAY.JCL"]}}}
    settings = _settings(site, zos_systems=json.dumps(_TEAMS))
    monkeypatch.setattr(site_map_check, "Settings", lambda: settings)
    monkeypatch.setattr("rosetta.agent.zowe_mcp.build_zowe_mcp", lambda _: _client(sides, _TEAMS))
    for one in ("pay", "billing"):
        sides[one].config = replace(sides[one].config, enabled_tools=("dataset_read", "member_list"))
        # The check looks at one row only: a library with more members is given all the same.
        sides[one].files |= {"PAY.JCL(NIGHT2)": "TOO", "PAY.JCL(NIGHT3)": "TOO"}
    assert site_map_check.main(["--read"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"OK          {n} roles.joblib on {system}, library 1: given" for n, system in ((1, "SYSA"), (2, "SYST as billing"))]
    assert [sides[one].logons for one in ("pay", "billing")] == [1, 1], "one name counts once with one account"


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
@pytest.mark.parametrize("pasted", [False, True])
async def test_a_round_goes_on_with_the_other_system_when_one_refuses_the_logon(pasted):
    from tests.test_answer_investigation import _read as _asks
    from tests.test_answer_investigation import _reply

    asked = ([{"dataset": "`sysa:pay.jcl(a)`"}, {"dataset": "'SYST:PAY.JCL(A)'"}] if pasted else
             [{"dataset": "PAY.JCL(A)", "system": "SYSA"}, {"dataset": "PAY.JCL(A)", "system": "SYST"}])
    replies = [_reply(reads=[{**_asks("PAY.JCL(A)"), "args": args} for args in asked]), _reply()]
    sent = []

    class Model:
        async def chat(self, messages, **_):
            return ChatResult(content=json.dumps(replies.pop(0) if len(replies) > 1 else replies[0]), finish_reason="stop")

    async def read(asked, step, timeout_s):
        target = asked.key
        sent.append(target)
        good = target.startswith("SYST")
        return live_state.ZosObservation(target=target, outcome="complete" if good else "unavailable", code=None if good else "logon_failed",
                                         acquired_at="2026-12-23T10:00:00Z", body="//A JOB 1" if good else "")

    question = ("investigate Why does `sysa:pay.jcl(a)` differ from 'SYST:PAY.JCL(A)'?" if pasted else
                "investigate Why does PAY.JCL(A) differ on SYSA and SYST?")
    messages = [ChatMessage(role="user", content=question)]
    start = start_of(client_history(messages), messages)
    ledger, _ = await run_investigation(
        start, emit=lambda text: None, searched=(start.asked,), hits=[], step0=None, catalogue=("dataset_read",), read=read,
        search=None, deps=AnswerCoreDeps(settings=_settings(zos_systems=json.dumps(_SYSTEMS), investigation_reads=5), llm=Model(), retrieve=None),
        systems=_turn(question))
    assert sent == ["SYSA:PAY.JCL(A)", "SYST:PAY.JCL(A)"] and ledger.stop_reason != "source_unavailable"


@pytest.mark.anyio
async def test_a_round_looks_on_the_other_system_too_and_a_name_that_none_has_counts_once():
    from tests.test_answer_investigation import _read as _asks
    from tests.test_answer_investigation import _reply

    names, sent, shown = [f"PAY.JCL({one})" for one in "ABCD"], [], []
    replies = [_reply(reads=[_asks(names[0])]), _reply(reads=[*map(_asks, names[1:])])]

    class Model:
        async def chat(self, messages, **_):
            return ChatResult(content=json.dumps(replies.pop(0) if replies else _reply()), finish_reason="stop")

    async def read(asked, step, timeout_s):
        sent.append(asked.key)
        good = asked.key == "SYST:PAY.JCL(A)"
        return live_state.ZosObservation(target=asked.key, outcome="complete" if good else "not_found", code=None if good else "not_readable",
                                         acquired_at="2026-12-23T10:00:00Z", body="//A JOB 1" if good else "")

    question = f"investigate Why did {', '.join(names)} fail?"
    messages = [ChatMessage(role="user", content=question)]
    start = start_of(client_history(messages), messages)
    ledger, _ = await run_investigation(
        start, emit=shown.append, searched=(start.asked,), hits=[], step0=None, catalogue=("dataset_read",), read=read, search=None,
        deps=AnswerCoreDeps(settings=_settings(zos_systems=json.dumps(_SYSTEMS), investigation_reads=9), llm=Model(), retrieve=None),
        systems=_turn(question))
    # Two names that z/OS refused end a round: B and C, each on both systems.
    assert sent == [f"{system}:{name}" for name in names[:3] for system in ("SYSA", "SYST")]
    assert all("".join(shown).count(one) for one in sent) and ledger.closing == f"{_BY_DEFAULT} It was also read on SYST."
    # What the question itself names, for a user who has the other system with two accounts.
    ledger, _ = await run_investigation(
        start_of(client_history(messages), messages), emit=shown.append, searched=(start.asked,), hits=[], step0=live_state.ZosObservation(target=f"SYSA:{names[0]}", outcome="not_found", code="not_found"),
        catalogue=("dataset_read",), read=read, search=None, deps=AnswerCoreDeps(settings=_settings(investigation_reads=9), llm=Model(), retrieve=None),
        systems=_turn(question, groups=_BOTH, site=None, config=zos_systems.load(json.dumps(_TEAMS | {"default": "SYSA"}))))
    assert ledger.closing.endswith(f" Not looked for on SYST: {names[0]}. Name the system to have it read there.")


@pytest.mark.anyio
@pytest.mark.parametrize(("config", "times"), [(_SYSTEMS, 1), (_TEAMS, 0)], ids=["one entry", "two entries"])
async def test_a_next_round_is_told_what_the_last_one_read_only_while_one_entry_has_the_system(config, times):
    """The log names a read `SYST:NAME`. With two entries it does not say with which account it was read."""
    prompts, shown = [], []
    state = Investigation("Why did the night job fail on SYST?", read_before=(ReadBefore("dataset_read", "SYST:PAY.JCL(A)", "complete"),),
                          noted_before=(Pointer("for", "Z", "SYST:PAY.JCL(B)", Place(2), "ends with 8"),),
                          unread={"SYST:PAY.PROC(C)": Unread("SYST:PAY.PROC(C)", "SYST:PAY.JCL(A)", Place(3))})

    class Model:
        async def chat(self, messages, **_):
            prompts.append(messages[-1].content)
            return ChatResult(content='{"causes": [], "notes": [], "next": "report"}', finish_reason="stop")

    messages = [ChatMessage(role=role, content=text) for role, text in (
        ("user", f"investigate {state.question}"), ("assistant", open_log(state, "") + LOG_CLOSE), ("user", "more"))]
    config = zos_systems.load(json.dumps(config))
    await run_investigation(
        start_of(client_history(messages), messages), emit=shown.append, searched=(state.question,), hits=[], step0=None, catalogue=("dataset_read",),
        read=None, search=None, deps=AnswerCoreDeps(settings=_settings(investigation_reads=5), llm=Model(), retrieve=None),
        systems=_turn(state.question, groups=("testers", "billers"), config=config))
    assert [min(text.count(name), 1) for text in (prompts[0], "".join(shown)) for name in ("PAY.JCL(A)", "PAY.JCL(B)", "PAY.PROC(C)")] == [times] * 6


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


def _answered(zos, sides, monkeypatch, body):  # noqa: F811
    """(what the answer shows, the logons on each side) of one chat turn at a site whose default is SYSA."""
    config = {**_SYSTEMS, "default": "SYSA"}
    for side in sides.values():
        side.files |= {"PAY.PROD.JCL(NIGHT1)": "X", "PAY.PROD.JCL(NIGHT2)": "X"}
    monkeypatch.setattr(app_mod.settings, "zos_systems", json.dumps(config))
    monkeypatch.setattr(app_mod.settings, "zowe_mcp_security_product_decides", "datasets")
    monkeypatch.setattr(app_mod, "zowe_mcp", _client(sides, config))
    _permit(monkeypatch, zos="staff,admins,testers")
    zos.last = _post_as(zos, ["admins"], body)[0]
    text = _shown(zos.last, True)[0] if body["stream"] else ""
    return text, sides["prod"].logons, sides["test"].logons


@pytest.mark.parametrize(("member", "opens", "says", "logons"), [
    ("NIGHT1", "[z/OS observation] SYSA:PAY.PROD.JCL(NIGHT1): read from z/OS", _BY_DEFAULT, (1, 0)),
    ("NIGHT3", "[z/OS observation] SYST:PAY.PROD.JCL(NIGHT3): read from z/OS", "z/OS read of SYSA:PAY.PROD.JCL(NIGHT3) not used", (1, 1)),
    ("NIGHT4", "z/OS read of SYSA:PAY.PROD.JCL(NIGHT4) not used", "z/OS read of SYST:PAY.PROD.JCL(NIGHT4) not used", (1, 1)),
    # One refused logon is not followed by another one.
    ("NIGHT3", "z/OS read of SYSA:PAY.PROD.JCL(NIGHT3) not used", f"{_BY_DEFAULT} Not looked for on SYST: PAY.PROD.JCL(NIGHT3). Name the system", (1, 0)),
], ids=["on-the-first", "elsewhere", "nowhere", "logon-refused"])
def test_an_ordinary_answer_looks_on_the_others_for_what_the_default_does_not_have(zos, sides, monkeypatch, member, opens, says, logons):  # noqa: F811
    sides["test"].files["PAY.PROD.JCL(NIGHT3)"], sides["prod"].refuse = "X", "Not looked for" in says
    text, *read = _answered(zos, sides, monkeypatch, _chat_payload(f"Explain PAY.PROD.JCL({member})"))
    assert text.startswith(opens) and says in text and tuple(read) == logons, text
    assert (_BY_DEFAULT + " It was also read on SYST." in text) is (logons == (1, 1))


@pytest.mark.parametrize(("typed", "opens", "test"), [
    ("SYST:PAY.PROD.JCL(NIGHT2)", "[z/OS observation] SYST:PAY.PROD.JCL(NIGHT2)", 1),
    ("`syst:pay.prod.jcl(night2)`", "[z/OS observation] SYST:PAY.PROD.JCL(NIGHT2)", 1),
    ("QQ9:PAY.PROD.JCL(NIGHT2)", _WHICH.format("SYSA, SYSB, SYST"), 0),
    ("VOL1:PAY.PROD.JCL(NIGHT2) on SYST", "[z/OS observation] SYST:PAY.PROD.JCL(NIGHT2)", 1),
])
def test_an_ordinary_answer_reads_the_name_an_answer_shows(zos, sides, monkeypatch, typed, opens, test):  # noqa: F811
    text, on_prod, on_test = _answered(zos, sides, monkeypatch, _chat_payload(f"Explain {typed}"))
    assert text.startswith(opens) and (on_prod, on_test) == (0, test) and "not permitted" not in text


_FIRST = [{"role": "user", "content": "Explain the job in PAY.PROD.JCL(NIGHT1) on SYST"},
          {"role": "assistant", "content": "The job runs PAYPROC."}]
_SECOND = [{"role": "user", "content": "What does IEA500I mean?"}, {"role": "assistant", "content": "A message."}]


def _summarised(line):
    """The chat with its first exchange in a summary that states `line`, as the agent writes it."""
    check = ""
    for message in _FIRST:
        check = chat_compact.chain(check, ChatMessage(**message))
    text = "Goal: look at the night job on SYST.\n\nFindings\n- The job runs PAYPROC."
    carried = chat_compact.Carried(names=("PAYPROC",), system=line).lines()
    block = chat_compact.render(chat_compact.Block(f"{text}\n\n{carried}", 2, 2, check, 32000))
    return [*_FIRST, _SECOND[0], {"role": "assistant", "content": _SECOND[1]["content"] + block}]


@pytest.mark.parametrize(("history", "left_out", "reads"), [
    ([*_FIRST, *_SECOND], None, "SYST"),
    (_summarised("SYST"), None, "SYST"),
    (_summarised("none"), None, "SYSA"),
    (_summarised("not clear"), None, ""),
    (_summarised(""), None, ""),  # written by an earlier release: the model's words do not decide
    (_SECOND, {"said": ["Explain the job in on SYST"], "complete": True}, "SYST"),
    (_SECOND, {"said": ["Explain the job"], "complete": True}, "SYSA"),
    (_SECOND, {"said": [], "complete": False}, ""),
    (_summarised("SYSA"), {"said": ["now SYST"], "complete": True}, "SYST"),
], ids=["whole", "summary", "summary-none", "summary-not-clear", "summary-of-an-earlier-release", "left-out", "left-out-none",
        "left-out-unknown", "left-out-after-a-summary"])
def test_a_follow_up_in_a_shortened_chat_keeps_the_system_or_asks(zos, sides, monkeypatch, history, left_out, reads):  # noqa: F811
    monkeypatch.setattr(app_mod.settings, "chat_compact_at_tokens", 32000)
    body = _chat_payload("And what does PAY.PROD.JCL(NIGHT2) do?", history=history)
    text, on_prod, on_test = _answered(zos, sides, monkeypatch, body | ({"left_out": left_out} if left_out else {}))
    assert (on_prod, on_test) == (int(reads == "SYSA"), int(reads == "SYST"))
    assert text.startswith(f"[z/OS observation] {reads}:" if reads else _WHICH.format("SYSA, SYSB, SYST"))


# What a user writes where a system may be named, or only seems to be.
_SPOKEN = (
    "on SYSA", "on syst", "and SYST?", "SYSB, please.", "on SYSX", "What is a DD?", "מה עושה זה?", "ב-SYST", "thanks",
    "Explain PAY.SYST.JCL", "explain pay.syst.jcl", "explain pay.syst.jcl(night1)", "'sysa.pay.data'", "`syst.x.y`", "Pay.Syst.Jcl",
    "see https://syst.example.com/a.b", "http://a.example.com/syst/x.y", "/u/syst/run.sh", "C:\\syst\\a.txt", "C:SYSA.TXT",
    "syst:pay.jcl(a)", "'SYSA:PAY.JCL'", "QQ9:PAY.PROD.JCL", "qq9:pay.prod.jcl(night2)", "VOL1:PAY.JCL(A)", "10:30.45", "SYSA.Then",
    "BATCH.TEST.JCLLIB(PAY1)", "SYSA/SYST", "mail syst@example.com", "&SYST.PAY", "SYS1.PARMLIB(IEASYS00)", "x" * 8000)


@pytest.mark.parametrize("seed", range(3))
def test_a_chat_cut_at_any_place_is_about_the_same_systems_as_the_whole_one(zos, seed):  # noqa: F811
    """Through the docs Pipe's own list, JSON and the agent's request model. Where the Pipe could not send
    every message that it left out, the answer may ask instead, and never reads elsewhere."""
    rng, asked, changed = random.Random(seed), 0, set()
    config = zos_systems.load(json.dumps({**_SYSTEMS, "default": "SYSA"}))
    for _ in range(200):
        said = [" ".join(rng.choices(_SPOKEN, k=rng.randint(1, 3))) for _ in range(rng.randint(2, 7))]
        chat = [turn for text in said for turn in ({"role": "user", "content": text}, {"role": "assistant", "content": "On SYSB."})][:-1]
        cuts = {}
        for at in range(2, len(chat), 2):
            left = docs_pipe.left_out(chat, chat[at:])
            assert left == docs_pipe.left_out([chat[1], *chat], [chat[1], *chat[at:]])  # behind a summary's block
            cuts[at] = left["complete"], app_mod.ChatRequest.model_validate(
                json.loads(json.dumps({"messages": chat[at:], "left_out": left}))).said_before()
        for groups in (("admins",), ("staff",), ("testers",)):
            whole = _turn(*said, groups=groups, config=config)
            changed.add(whole.systems)
            for at, (complete, before) in cuts.items():
                cut = _turn(*before, *said[at // 2:], groups=groups, config=config)
                if complete:
                    assert (cut.systems, cut.why) == (whole.systems, whole.why), (said, at)
                    # A summary of the messages that were left out leads there too.
                    stated = zos_systems.from_summary(zos_systems.named_last(config, _SITE, groups, before))
                    assert _turn(stated, *said[at // 2:], groups=groups, config=config).systems == whole.systems, (said, at)
                else:
                    asked += cut.systems != whole.systems
                    assert cut.systems in (whole.systems, ()), (said, at)
    assert asked and len(changed) > 4


def test_the_left_out_messages_choose_the_system_and_go_nowhere_else(zos, sides, monkeypatch, caplog):  # noqa: F811
    caplog.set_level("DEBUG")
    monkeypatch.setattr(app_mod, "zowe_mcp", _client(sides))
    monkeypatch.setattr(app_mod.settings, "zos_systems", json.dumps(_SYSTEMS))
    monkeypatch.setattr(app_mod.settings, "feedback_replay_enabled", True)
    _permit(monkeypatch, zos="admins")
    monkeypatch.setattr(app_mod.settings, "zowe_mcp_security_product_decides", "datasets")
    left = {"said": ["LEFTWORD about IEA999I on SYST"], "complete": True}
    shown, prompts = _post_as(zos, ["admins"], _chat_payload("What does IEA500I mean?", left_out=left))
    asked, more = _post_as(zos, ["admins"], _chat_payload("Explain PAY.JCL(NIGHT1), what does IEA500I mean?", left_out=left))
    searched, records = zos.mock_search.calls, zos.feedback.records
    assert sides["test"].logons == 1 and searched and prompts and records and caplog.text
    for text in (shown.text, asked.text, str(prompts), str(more), str(searched), str(records), caplog.text):
        assert "LEFTWORD" not in text and "IEA999I" not in text


@pytest.mark.parametrize(("said", "groups", "stated"), [
    (("on SYST", "What is a DD?"), ("admins",), "SYST"), (("SYSA and SYST",), ("admins",), "SYSA, SYST"),
    (("What is a DD?",), ("admins",), "none"), (("on SYST",), ("staff",), "not clear"), ((None, "q"), ("admins",), "not clear"),
    (("on SYST",), ("others",), ""),
])
def test_a_summary_states_the_system_named_last_and_it_is_read_back(said, groups, stated):
    assert zos_systems.named_last(_CONFIG, _SITE, groups, said) == stated
    back = zos_systems.from_summary(stated)
    assert back == {"none": "", "not clear": None, "": None}.get(stated, stated)
    if stated.startswith("SYS"):
        assert _chosen(_turn(back, "and PAY.JCL(B)?")) == tuple(stated.split(", "))


def test_a_summary_states_the_account_too_and_only_to_a_user_who_has_two():
    config = zos_systems.load(json.dumps(_TEAMS))
    for said, groups, stated, places in (
            (("on SYST as billing", "What is a DD?"), _BOTH, "SYST as billing", _OF_BILLING), (("on SYST",), _BOTH, "SYST", {}),
            (("SYST as pay or SYST as billing?",), _BOTH, "not clear", {}), (("on SYST as billing",), ("payers",), "SYST", _OF_PAY)):
        assert zos_systems.named_last(config, None, groups, said) == stated
        turn = _turn(zos_systems.from_summary(stated), "and PAY.JCL(B)?", groups=groups, site=None, config=config)
        assert {name: turn.place(name) for name in _chosen(turn)} == places
        assert {name: turn.place(name) for name in turn.systems[len(_chosen(turn)):]} == ({"SYSA": "SYSA"} if turn.open else {})


@pytest.mark.anyio
async def test_the_summary_is_written_with_the_codes_own_line_whatever_the_model_says():
    lie = f"Goal: look at the night job of the payroll.\n\n{chat_compact.SYSTEM_LABEL} SYSB"

    async def chat(messages, **_):
        return ChatResult(content=lie, finish_reason="stop")

    covered = tuple(ChatMessage(**message) for message in _FIRST)
    seen = []
    made = await chat_compact.write_summary(
        chat_compact.Plan(covered, 3, None, 0, ""), chat, _settings(chat_compact_at_tokens=32000), lambda: 30.0,
        lambda messages: seen.append(tuple(messages)) or "SYST")
    block = chat_compact.take_blocks("A." + made.text)[1]
    written, carried = chat_compact.split_text(block.text)
    assert seen == [covered] and carried.system == "SYST" and "SYSB" in written


@pytest.mark.parametrize(("history", "left_out", "stated"), [
    (_FIRST, None, "SYST"), ([], None, "none"), ([], {"said": ["on SYST"], "complete": True}, "SYST"),
    ([], {"said": [], "complete": False}, "not clear"),
    ([], {"said": ["LEFTWORD on SYST", "and pay.sysa.jcl"], "complete": True}, "SYST"),
])
def test_an_answer_that_summarises_the_chat_states_the_system_and_the_next_question_keeps_it(
        zos, sides, monkeypatch, history, left_out, stated):  # noqa: F811
    """Over both requests, as the docs Pipe sends them: the first one's answer ends with the summary."""
    monkeypatch.setattr(app_mod, "llm", CompactLLM("Goal: look at the night job of the payroll.\n\nFindings\n- It runs on SYSB."))
    app_mod.llm.prompt_tokens = 40_000
    monkeypatch.setattr(app_mod.settings, "chat_compact_at_tokens", 32000)
    turns = [*history, *(turn for n in range(6) for turn in (
        {"role": "user", "content": _long(f"question{n}")}, {"role": "assistant", "content": _long(f"reply{n}")}))]
    more = {"left_out": left_out} if left_out else {}
    _answered(zos, sides, monkeypatch, _chat_payload("What is a DD?", history=turns, stream=False) | more)
    content = zos.last.json()["choices"][0]["message"]["content"]
    assert f"\n\n{chat_compact.SYSTEM_LABEL} {stated}\n" in chat_compact.take_blocks(content)[1].text + "\n"
    assert app_mod.llm.summaries and "LEFTWORD" not in content + str(app_mod.llm.summaries) + str(app_mod.llm.answers)
    turns += [{"role": "user", "content": "What is a DD?"}, {"role": "assistant", "content": content}]
    text, on_prod, on_test = _answered(zos, sides, monkeypatch, _chat_payload("What does PAY.PROD.JCL(NIGHT2) do?", history=turns))
    assert (on_prod, on_test) == {"SYST": (0, 1), "none": (1, 0), "not clear": (0, 0)}[stated], text


# --- the chat that a feedback record keeps ---------------------------------------------------


_READ = "What does PAY.PROD.JCL(NIGHT2) do?"


@pytest.mark.parametrize(("questions", "shorten", "default", "kept", "logons"), [
    (("I ask about SYST: IEA500I", "and then IEA500I?", _READ, "and IEA500I?"), None, "SYSA", [None, None, *["live_source"] * 2], (0, 1)),
    (("I ask about SYST: IEA500I", "and then IEA500I?", "and IEA501I?", _READ), 9000, "SYSA",
     [None, None, "origin_unknown", "live_source"], (0, 1)),
    # Nothing but the question is sent: its record says what the model was given, no chat.
    (("I ask about SYST: IEA500I", _READ, "and IEA500I?"), 5000, "SYSA", [None, "live_source", None], (0, 1)),
    (("I ask about SYST: IEA500I", "and then IEA500I?", _READ, "and IEA500I?"), "summary", "SYSA",
     [None, None, "live_source", "live_source"], (0, 1)),
    (("I ask about SYST: IEA500I", "and then IEA500I?", "and IEA501I?", _READ), "summary", "SYSA",
     [None, None, "origin_unknown", "live_source"], (0, 1)),
    # The question back is the agent's own text: no system was read, and the chain goes on behind it.
    ((_READ, "What does IEA500I mean?"), None, "", [None, None], (0, 0)),
], ids=["whole", "trimmed", "trimmed-to-the-question", "summarised", "after-a-summary", "asked-back"])
def test_a_kept_chat_holds_no_reading_and_a_replay_asks_for_no_system(
        kept_site, sides, monkeypatch, capsys, questions, shorten, default, kept, logons):  # noqa: F811
    """Through the docs Pipe, with the feedback record of each answer (docs/agent.md#replay-part)."""
    config = {"default": default, "connectors": [{**one, "groups": [GROUP]} for one in _SYSTEMS["connectors"]]}
    for side in sides.values():
        side.files["PAY.PROD.JCL(NIGHT2)"] = "LIVE-TEXT"
    pipe = docs_pipe.Pipe()
    trims = isinstance(shorten, int)
    if trims:
        pipe.valves.MAX_BODY_CHARS = shorten
    for name, value in {docs_pipe.ZOS_SYSTEMS_ENV: "true", docs_pipe.ZOS_AUDIT_ENV: "true", docs_pipe.ZOS_AUDIT_KEY_ENV: "a" * 40,
                        docs_pipe.ZOS_PIPE_SECRET_ENV: _PIPE_SECRET, "RAG_ANSWER_REFERENCE": "true",
                        **({docs_pipe.COMPACT_ENV: "32000"} if shorten == "summary" else {})}.items():
        monkeypatch.setenv(name, value)
    chat, bodies, texts = [], [], []
    with _agent(monkeypatch) as client:
        for name, value in {"zos_systems": json.dumps(config), "zowe_mcp_security_product_decides": "datasets", "zowe_mcp_enabled": True,
                            "zowe_mcp_pipe_secret": _PIPE_SECRET, "chat_compact_at_tokens": 32000 if shorten == "summary" else 0}.items():
            monkeypatch.setattr(app_mod.settings, name, value)
        monkeypatch.setattr(app_mod, "zowe_mcp", _client(sides, config))
        permit_live_sources(monkeypatch, "zos")
        if shorten == "summary":
            monkeypatch.setattr(app_mod, "llm", CompactLLM("Goal: understand the message IEA500I and what to do about it."))

        def agent(request):
            bodies.append(json.loads(request.content))
            done = client.post(request.url.path, content=request.content, headers=dict(request.headers))
            return httpx.Response(done.status_code, content=done.content, headers=dict(done.headers))

        for n, question in enumerate(questions):
            if shorten == "summary":
                app_mod.llm.prompt_tokens = 40_000 if n == 1 else 10
                app_mod.llm.says = " " + _long("reply", 3000)
            chat.append({"role": "user", "content": question})
            kept_site.answer = f"ANSWER-{n} " + ("the job ran " * 600 if shorten else "") + "\n\nCitations:\n- [1]\n"
            texts.append(run_pipe(None, pipe=pipe, messages=chat, transport=httpx.MockTransport(agent))[0])
            chat.append({"role": "assistant", "content": texts[-1].rstrip()})
    assert (sides["prod"].logons, sides["test"].logons) == logons, texts
    assert any("left_out" in body for body in bodies) == trims
    assert any(chat_compact.SYSTEM_LABEL in text for text in texts) == (shorten == "summary")
    records = _records(kept_site)
    parts = [record["replay"] for record in records if "replay" in record]
    # An answer that read, or follows one that did, has no record at all.
    assert [part["not_kept"] for part in parts] == [one for one in kept if one != "live_source"]
    assert "LIVE-TEXT" not in str(records) and "left_out" not in str(records) and chat_compact.SYSTEM_LABEL not in str(parts)
    asked_back = "Which z/OS system do you mean?"
    assert [asked_back in text for text in texts] == [not default and question == _READ for question in questions]

    store = FeedbackStore(kept_site.db)
    for record in records:
        store.add_rating(Rating(request_id=record["request_id"], rating="bad"))
    store.close()
    monkeypatch.setenv("ZOS_SYSTEMS", json.dumps(config))
    cases = kept_site.case()
    capsys.readouterr()
    assert replay.main(["--in", str(cases), "--answers"]) == 0
    again = capsys.readouterr().out
    assert again.count(asked_back) == sum(asked_back in str(part) for part in [record["answer"] for record in records])
    assert (sides["prod"].logons, sides["test"].logons) == logons


def test_the_codes_line_in_a_summary_leaves_the_digests_of_a_chat_as_they_are():
    question, shown = ChatMessage(role="user", content="q"), "The answer."
    made = chat_compact.render(chat_compact.Block("Goal: x\n\n" + chat_compact.Carried(system="SYST").lines(), 2, 2, "0" * 64, 32000))
    follow = [question, ChatMessage(role="assistant", content=shown + made), ChatMessage(role="user", content="and?")]
    assert chat_compact.SYSTEM_LABEL in made
    assert chat_origin(follow, None).before == chat_origin([question], None).answered(shown)


# --- a job list and refused names ------------------------------------------------------------


def test_refused_names_and_an_incomplete_job_list_are_each_connectors_own(sides):
    """The two rules live in the bridge, one process for each connector: what one was refused or could not
    confirm says nothing of another, and both answers carry their system."""
    client = _client(sides)
    codes = [_read(client, "SYST", f"PAY.JCL(NONE{n})").code for n in range(5)]
    assert codes == ["not_readable"] * 4 + ["names_held"]
    assert _read(client, "SYSA", "PAY.JCL(NONE9)").code == "not_readable" and _read(client, "SYSA").body.strip() == "ON PROD"

    name, reply = _refused_filter("JESSTATUS", "OUTPUT")
    rows = "".join(f"{row}\r\n" for row in (_JES_HEAD, _ONE_JOB.format(owner="READER"))).encode()
    settings = _settings(zos_systems=json.dumps(_SYSTEMS), tool_research_tools="job_status")
    listed = {}
    with _MiniFTPSServer(replies={name: reply}, text=rows) as cut, _MiniFTPSServer(text=rows) as whole:
        for system, side, host in (("SYST", sides["test"], cut), ("SYSA", sides["prod"], whole)):
            side.config = _jes_config(host="127.0.0.1", port=host.port, timeout_s=1.0, call_timeout_s=1.0,
                                      spool_stream_max_s=0.1, systems=side.config.systems)
            side.connect = ftp_backend.connect_backend
            listed[system] = live_state.read_named(
                settings, client, "r", live_state.ZosJobStatus,
                live_state.job_request({"job_name": "PAYROLL", "owner": "READER"}).on(system), "c" * 64, step=1)
    line = "This list may be incomplete, because z/OS did not confirm the filter: JESSTATUS."
    assert {system: (one.target.partition(":")[0], one.outcome, line in one.body) for system, one in listed.items()} == {
        "SYST": ("SYST", "truncated", True), "SYSA": ("SYSA", "complete", False)}
