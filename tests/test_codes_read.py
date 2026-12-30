"""Which codes of a turn's live reads are looked up in the manuals, and what becomes of them (agent/codes_read.py; docs/agent.md#codes-read).

The codes come from texts that the real bridge wrote (`mcp/server.py` over the tests' in-memory z/OS)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from rosetta.agent import app as app_mod
from rosetta.agent import live_state, resources, splunk_tool
from rosetta.agent.answer import build_chat_messages
from rosetta.agent.codes_read import codes_read
from rosetta.agent.identifier_lookups import begun_by
from rosetta.agent.source_result import SourceRead
from rosetta.config import Settings
from rosetta.ports import ChatMessage
from tests.helpers_agent_local import agent_hit
from tests.test_chat_api import (  # noqa: F401 - the fixtures of the chat route
    _TOOL_HEADERS,
    _ask,
    _final_prompt,
    _shown,
    chat_client,
    splunking,
    tools,
    zos,
)
from tests.test_dataset_lines import _SYSTEM, _output

_CLOCK = "02.14.12 JOB04711  "


def _none(_code: object) -> bool:
    return False


def _spool(ddname: str, text: str, **asked: object) -> live_state.ZosObservation:
    """What a read of a job's file brings: the real bridge's text as the agent takes it up."""
    result, _ = _output({3: (ddname, text)}, ddname=ddname, over={"spool_dds": ("SYSOUT",)}, **asked)
    kind = live_state.ZosJobLog if ddname.startswith("JES") and not asked else live_state.ZosJobLines
    name = f"JOB04711({ddname})"
    read = SourceRead("jes_spool_read", name, {"job_id": "JOB04711", "ddname": ddname, **asked}, name)
    settings = Settings(zowe_mcp_enabled=True, zowe_mcp_base_url="http://bridge", zowe_mcp_auth_token="t", _env_file=None)
    return live_state.read_named(settings, SimpleNamespace(call_tool=lambda *a, **k: result), "r", kind, read, "c" * 64, step=1)


def _step(*said: str, code: str = "0012", then: str = "") -> str:
    return "\n".join((" IEF236I ALLOC. FOR QTSTJOB GO", *said, f" IEF142I QTSTJOB GO - STEP WAS EXECUTED - COND CODE {code}",
                      " IEF373I STEP/GO      /START 2026361.0214", " IEF032I STEP/GO      /STOP  2026361.0215",
                      f"{then} IEF033I  JOB/QTSTJOB /STOP  2026361.0216", ""))


# A job that ended well, with what such a job says all the same.
_WELL = _step(" IEC161I 056-084,QTSTJOB,GO,IN,,,A.B", code="0000")
_COPIED = "IEB1135I IEBCOPY\nIEB167I FOLLOWING MEMBER(S) COPIED\nIEB147I END OF JOB - 0 WAS HIGHEST SEVERITY CODE\n"
_REFUSED = (" IEF212I QTSTJOB TWO IN - DATA SET NOT FOUND\n IEF272I QTSTJOB TWO - STEP WAS NOT EXECUTED.\n"
            " IEF373I STEP/TWO     /START 2026361.0215\n IEF032I STEP/TWO     /STOP  2026361.0215\n")


@pytest.mark.parametrize(("reads", "codes"), [
    ([("JESYSMSG", _SYSTEM)], ["0C7", "IEF212I"]),
    ([("JESMSGLG", f"{_CLOCK}IEF450I QTSTJOB GO - ABEND=S222 U0000 REASON=00000000\n")], ["222"]),
    ([("JESMSGLG", f"{_CLOCK}IEF450I QTSTJOB GO - ABEND=S000 U4038 REASON=00000001\n")], ["U4038"]),
    # A user code of the program's own is in no manual, or in that of another product.
    ([("JESMSGLG", f"{_CLOCK}IEF450I QTSTJOB GO - ABEND=S000 U0100 REASON=00000000\n")], []),
    # One that calls for an action comes before one that notes something.
    ([("JESYSMSG", _step(" XYZ100I NOTED", " IGD103I SMS ALLOCATED TO DDNAME OUT", " ICE113A 0 RECORD LENGTH"))], ["ICE113A", "XYZ100I"]),
    ([("JESYSMSG", _step(" ICE113A 0 RECORD LENGTH", then=_REFUSED))], ["IEF212I", "ICE113A"]),
    ([("JESYSMSG", _step(" XYZ100I NOTED", code="0000", then=_REFUSED))], ["IEF212I"]),
    ([("JESYSMSG", _WELL), ("SYSOUT", _COPIED)], []),
    # A step refused by a message that does not name it, or not the job: the bridge knows no reason. One skipped by a condition is no failure.
    ([("JESYSMSG", _step(code="0000", then=_REFUSED.replace("QTSTJOB TWO", "QTSTJOB").replace("STEP/TWO     ", "STEP/        ")))], ["IEF212I"]),
    ([("JESYSMSG", _step(code="0000", then=_REFUSED.replace("IEF212I QTSTJOB TWO IN - DATA SET NOT FOUND", "IGD306I UNEXPECTED ERROR DURING IGGPRE00 PROCESSING")))],
     ["IGD306I"]),
    ([("JESYSMSG", _step(" IEC161I 056-084,QTSTJOB,GO,IN,,,A.B", code="0000", then=_REFUSED.replace(
        "IEF212I QTSTJOB TWO IN - DATA SET NOT FOUND", "IEF202I QTSTJOB TWO - STEP WAS NOT RUN BECAUSE OF CONDITION CODES")))], []),
    # Its log does not show the end, so nobody knows; and one log that tells a failure outweighs the other.
    ([("JESYSMSG", _WELL[: _WELL.index(" IEF033I")])], ["IEC161I"]),
    ([("JESYSMSG", _WELL), ("JESMSGLG", f"{_CLOCK}IEF453I QTSTJOB - JOB FAILED - JCL ERROR\n")], ["IEC161I", "IEF453I"]),
    # A dump is an abnormal end, also where the program went on after it.
    ([("JESYSMSG", _WELL), ("SYSOUT", "CEE3207S A DATA EXCEPTION (SYSTEM COMPLETION CODE=0C7).\n")], ["0C7"]),
    ([("JESYSMSG", _step(" IGD103I SMS ALLOCATED TO DDNAME OUT", code="0012"))], []),
    ([("JESYSMSG", "        3 IEFC605I UNIDENTIFIED OPERATION FIELD\n")], ["IEFC605I"]),
    ([("JESYSMSG", " IAT4401 LOCATE FOR STEP=GO, DD=IN DSN=A.B\n IAT4404 DATA SET NOT FOUND ON MAIN PROCESSOR SYS1\n"),
      ("JESMSGLG", " 02:14:12  IAT6140 JOB ORIGIN FROM GROUP=LOCAL\n 02:14:13  IAT4801 JOB QTSTJOB (JOB04711) EXPRESS CANCELED\n")], ["IAT4404", "IAT4801"]),
    ([("SYSOUT", "STARTED\nCEE3207S The system detected a data exception (System Completion Code=0C7).\nNO IEC141I HERE\n"),
      ("JESYSMSG", _step(" ICE113A 0 RECORD LENGTH"))], ["0C7", "ICE113A", "CEE3207S"]),
    ([("SYSOUT", "SYSTEM COMPLETION CODE=000  REASON CODE=00000001\n")], []),
], ids=["steps", "cancelled", "language-environment", "own-code", "of-the-failed-step", "refused-step", "refused-alone", "ended-well", "step-without-a-name-refused", "refused-without-the-job", "skipped-by-a-condition", "end-not-shown", "logs-differ",
        "dump-in-a-job-that-ended-well", "course-of-a-job", "jcl", "jes3", "program-output", "dump-of-a-user-code"])
def test_what_stands_beside_a_failure_is_looked_up_and_what_every_job_says_is_not(reads, codes):
    made = [_spool(ddname, text) for ddname, text in reads]
    assert all(one.has_content for one in made) and [one.value for one in codes_read(made, _none)] == codes


def test_steps_that_are_only_counted_as_not_executed_prove_no_good_end():
    log = _spool("JESYSMSG", _WELL)
    counted = "Steps not listed here for lack of room: 3 not executed, 4 with return code 0000.\n"
    cut = replace(log, stated=log.stated.replace("This rests on", f"{counted}This rests on"))
    assert counted in cut.stated and [[one.value for one in codes_read([one], _none)] for one in (log, cut)] == [[], ["IEC161I"]]


@pytest.mark.parametrize(("listed", "codes"), [
    ("QTSTJOB JOB04711 OUTPUT RC=0000", []), ("QTSTJOB J0004711 OUTPUT RC=0000", []), ("QTSTJOB JOB04711 OUTPUT RC=0012", ["ICE113A"]),
    ("QTSTJOB JOB04712 OUTPUT RC=0000", ["ICE113A"]), ("QTSTJOB JOB04711 ACTIVE", ["ICE113A"])])
def test_a_list_of_jobs_that_shows_a_good_end_leaves_the_output_of_that_job_alone(listed, codes):
    status = live_state.ZosJobStatus(target="QTSTJOB", outcome="complete", code=None, body=listed)
    made = [status, _spool("SYSOUT", "ICE113A 0 RECORD LENGTH\n")]
    assert [one.value for one in codes_read(made, _none)] == codes


def test_a_program_or_a_data_set_gives_none_and_a_code_whose_entry_is_there_takes_no_place():
    jcl = live_state.ZosObservation(target="A.B(C)", outcome="complete", code=None, body="//* IEC141I ABEND S0C4\n")
    rows = splunk_tool.SplunkObservation("job-steps job=QTSTJOB", 1, "complete", body='{"job":"QTSTJOB","abend_code":"S0C4"}\n{"job":"QTSTJOB","abend_code":""}', rows=2)
    listed = live_state.ZosJobStatus(target="QTSTJOB", outcome="complete", code=None, body="QTSTJOB JOB04711 OUTPUT ABEND=S322")
    log = _spool("JESYSMSG", _SYSTEM)
    assert codes_read([jcl], _none) == []
    assert [one.value for one in codes_read([jcl, rows, listed, log], _none)] == ["0C7", "IEF212I", "0C4", "322"]
    held = begun_by([("S0C7\nExplanation: synthetic.", "D")])
    assert [one.value for one in codes_read([rows, listed, log], held)] == ["IEF212I", "0C4", "322"]


# --- a turn ----------------------------------------------------------------------------------------

_ROWS = [{"job": "PAYJOB1", "step": "GO", "abend_code": code} for code in ("S0C7", "S322", "U4038", "SB37")]
_SEARCH = json.dumps({"tool": "splunk_search", "args": {"template": "job-steps", "parameters": {"job": "PAYJOB1", "days": 3}}})


@pytest.fixture
def looking(splunking, monkeypatch):  # noqa: F811
    """The chat route with the Splunk search and the key on; `looked_up` holds each lookup by code. S0C7 and SB37 have an entry."""
    monkeypatch.setattr(app_mod.settings, "tool_research_code_lookups_enabled", True)
    splunking.splunk.result = lambda _query: {"structuredContent": {"results": _ROWS}, "content": [], "isError": False}
    splunking.looked_up = []

    async def lookup(_client, _embedder, _collection, identifiers, text, *, product, version):
        splunking.looked_up.append((text, identifiers.system_codes, product, version))
        if text == "322":
            raise RuntimeError("down")
        # The entry of B37 stands last in a passage that is longer than an excerpt may be.
        entry, others = f"{text}\nExplanation: synthetic {text}.", f"A37\nExplanation: {'other text ' * 500}"
        cut = {"text": f"{others}\n\n{entry}", "units": ((0, len(others), "atomic"), (len(others) + 2, len(others) + 2 + len(entry), "atomic"))}
        return [] if text == "U4038" else [agent_hit(**(cut if text == "B37" else {"text": entry}), chunk_id=f"c-{text}", heading=text)]

    monkeypatch.setattr(resources, "identifier_lookup", lookup)
    return splunking


def _why(client, *plan: str, **body: object):
    client.plan(*(plan or (_SEARCH, '{"done": true}')))
    res = client.post("/v1/chat", json={"messages": [{"role": "user", "content": "Why did our job PAYJOB1 fail?"}], "stream": True,
                                        "tool_research": True, **body}, headers=_TOOL_HEADERS)
    assert res.status_code == 200, res.text
    return _shown(res, True)


def test_the_codes_that_only_a_read_shows_are_looked_up_and_their_entries_stand_behind_the_excerpts(looking):
    text, final = _why(looking, product="z/OS", version="3.1")
    assert sorted(looking.looked_up) == [(code, [code], "z/OS", "3.1") for code in ("0C7", "322", "B37", "U4038")]
    assert [hit["chunk_id"] for hit in final["hits"]] == ["abc123", "c-0C7", "c-B37"]
    prompt = _final_prompt(looking, True)[-1].content
    assert prompt.index("IEA500I") < prompt.index("synthetic 0C7.") < prompt.index("synthetic B37.")
    # The user named none of these codes, so the answer says nothing of the one without an entry and of the one whose lookup failed.
    assert "No supplied excerpt" not in text and "Not checked" not in text
    assert len(looking.mock_search.calls) == 1 and final["observations"][0]["outcome"] == "complete"


def test_a_round_of_an_investigation_looks_up_none(looking, monkeypatch):
    monkeypatch.setattr(app_mod.settings, "investigation_reads", 5)
    looking.plan(json.dumps({"notes": [], "causes": [], "next": [json.loads(_SEARCH)]}), '{"notes": [], "causes": [], "next": "report"}')
    text, _ = _ask(looking, "investigate Why did our job PAYJOB1 fail?", True, tool_research=True)
    assert "1. splunk_search" in text and looking.looked_up == []


def test_without_time_before_the_answer_reserve_the_answer_is_written_without_the_entries(looking, monkeypatch):
    async def slow(*_, **__):
        await asyncio.sleep(1)
        return [agent_hit(chunk_id="late")]

    monkeypatch.setattr(resources, "identifier_lookup", slow)
    monkeypatch.setattr(app_mod, "time_before_reserve", lambda *_: 0.05)
    _, final = _why(looking)
    assert [hit["chunk_id"] for hit in final["hits"]] == ["abc123"] and final["observations"]


@pytest.mark.parametrize(("on", "plan"), [(False, ()), (True, ('{"done": true}',))], ids=["key-off", "nothing-read"])
def test_a_turn_with_the_key_off_or_without_a_read_is_as_before(looking, monkeypatch, on, plan):
    monkeypatch.setattr(splunk_tool, "utc_now", lambda: "2026-12-28T02:20:00Z")  # the prompt and the answer state it
    shown = []
    for lookup_on in (on, False):
        monkeypatch.setattr(app_mod.settings, "tool_research_code_lookups_enabled", lookup_on)
        text, final = _why(looking, *plan)
        shown.append((text, [m.model_dump() for m in _final_prompt(looking, True)], [hit["chunk_id"] for hit in final["hits"]]))
    assert looking.looked_up == [] and shown[0] == shown[1] and shown[0][2] == ["abc123"]


def test_a_long_excerpt_is_cut_around_the_entry_of_a_code_that_was_looked_up():
    entries = [f"{code}\nExplanation: {code} {'synthetic text ' * 60}" for code in ("0C1", "0C4", "0C7")]
    hit = agent_hit(text="\n\n".join(entries), units=tuple((start := sum(len(one) + 2 for one in entries[:n]), start + len(entries[n].strip()), "atomic") for n in range(3)))
    asked = [ChatMessage(role="user", content="Why did our job PAYJOB1 fail?")]
    settings = Settings(_env_file=None)
    plain, cut = (build_chat_messages(asked, [hit], max_chunk_chars=1200, settings=settings, entries_asked=codes).messages[-1].content
                  for codes in ((), ("0C7",)))
    assert "Explanation: 0C1" in plain and "Explanation: 0C7" not in plain and "Explanation: 0C7" in cut
