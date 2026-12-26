"""Load modules as text (ADR-0030): the reader itself, its process, and the connector's zos_program_text.
What a finding means for the model stands with the other tools (test_answer_tools.py)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from rosetta import zos_systems
from rosetta.agent import live_state
from rosetta.agent.earlier_reads import EarlierRead, parse_line
from rosetta.agent.tools import TOOLS, tools_for
from rosetta.agent.zowe_mcp import SystemsZoweMCP, ZoweMCPError, _classify_tool_error
from rosetta.mcp import bridge, program_text, server
from rosetta.mcp.backend import DatasetAttributes
from tests.load_modules import MAIN, ebcdic, failing_program, load_module
from tests.mock_zos_backend import MockZosBackend
from tests.test_answer_tools import ScriptedModel, _prompts, _run, _settings

LIBRARY = "QTST.LOAD"
LOAD = DatasetAttributes("online", "U", 0, 32760, "PO")
TOOL = "zos_program_text"


def _call(data: bytes, entry: DatasetAttributes = LOAD, member: str = "QTSTPGM", over: dict[str, Any] | None = None, **asked: Any) -> tuple[str, dict[str, Any], MockZosBackend]:
    backend = MockZosBackend(datasets={f"{LIBRARY}({member})": data}, attributes={LIBRARY: entry})
    cfg = bridge.FTPConfig(host="h", user="u", password="p", library_allowlist=(LIBRARY,), program_reader=True, **(over or {}))
    reply = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": TOOL, "arguments": {"library": LIBRARY, "member": member, **asked}}}, cfg, lambda _cfg: backend)
    assert reply is not None
    return reply["result"]["content"][0]["text"], reply["result"], backend


@pytest.mark.parametrize(("asked", "said"), [
    ({}, ("load module of 106 bytes in 2 sections", "000000     58 QTSTMAIN", "00003A     48 QTSTTAB", "needs from outside: QTSTSUB",
          "QTSTSUB: QTSTMAIN+A", "AMOUNT IS NOT A NUMBER", "TABLE OF NAMES")),
    ({"show": "place", "offset": "12", "bytes_at_psw": "98EC D00C"}, (
        "Offset 12 of the program is QTSTMAIN+12.", "The bytes given stand at this place.", ">>  000C AP    D001C(4),D0020(3)",
        "D001C: at first P'0'; set by 000C.", "D0020: at first C'ABC'; set by nothing seen here.")),
    ({"show": "place", "offset": "12", "bytes_at_psw": "0000"}, ("do NOT stand at this place",)),
    ({"show": "place", "section": "QTSTTAB", "offset": "4"}, ("Offset 3E of the program is QTSTTAB+4.", "TABLE OF NAMES")),
    ({"show": "place", "offset": "6A"}, ("Offset 6A is not inside a section of this program, which ends before offset 6A.",)),
    ({"show": "part", "section": "QTSTMAIN", "offset": "A"}, ("Section QTSTMAIN", "program.\n  000A BALR", "D0018 V(QTSTSUB)")),
    ({"show": "part", "section": "QTSTTAB", "offset": "30"}, ("Offset 30 is not inside section QTSTTAB, which ends before offset 30.",)),
    ({"show": "part", "section": "NOPE"}, ("has no section NOPE. Its sections: QTSTMAIN, QTSTTAB.",)),
], ids=["overview", "place", "other-bytes", "place-in-section", "place-outside", "part", "part-outside", "no-such-section"])
def test_a_program_is_told_as_text(asked: dict[str, str], said: tuple[str, ...]) -> None:
    text, result, backend = _call(failing_program(), **asked)
    assert not result["isError"] and result["structuredContent"] == {"truncated": False}
    assert [one for one in said if one not in text] == [], text
    assert text.startswith(bridge.OBS_BEGIN_PREFIX) and backend.calls.count(("stream_dataset", LIBRARY, "QTSTPGM", "binary")) == 1


def test_a_long_part_says_where_it_goes_on() -> None:
    text, result, _ = _call(load_module({"QTSTLONG": bytes.fromhex("1A12") * 400 + bytes.fromhex("07FE")}), show="part")
    assert result["structuredContent"] == {"truncated": True} and "Lines from 0 to before 18E of 322; ask for the part from offset 18E for" in text


@pytest.mark.parametrize(("data", "code"), [
    (failing_program()[:-1], "program_not_whole"),
    (failing_program()[:-24], "program_not_whole"),  # only the last record is missing, at the edge of one
    (failing_program()[:60], "program_not_whole"),
    (ebcdic("IEWPLMH ") + bytes(80), "program_object"),
    (b"\x02" + ebcdic("ESD") + bytes(76), "not_a_program"),
    (ebcdic("//JOB CARD".ljust(80)), "not_a_program"),
    (load_module({"QTSTHUGE": MAIN}).replace(len(MAIN).to_bytes(3, "big"), (5 << 20).to_bytes(3, "big"), 1), "program_too_large"),
], ids=["a-byte-short", "last-record-missing", "cut-in-the-names", "program-object", "object-deck", "text", "too-large"])
def test_a_member_that_is_no_whole_load_module_is_refused(data: bytes, code: str) -> None:
    text, result, _ = _call(data)
    assert result["isError"] and text == f"{code}: {program_text.MESSAGES[code]}"


@pytest.mark.parametrize(("entry", "code"), [
    (DatasetAttributes("online", "FB", 80, 27920, "PO"), "not_a_program"),
    (DatasetAttributes("online", "U", 0, 32760, "PS"), "not_a_program"),
    (DatasetAttributes("online", "U", 0, 32760, "PO-E"), "program_object"),
    (DatasetAttributes("not_online"), "not_online"),
], ids=["text-library", "no-library", "program-library", "migrated"])
def test_nothing_is_transferred_that_the_library_s_entry_rules_out(entry: DatasetAttributes, code: str) -> None:
    text, result, backend = _call(failing_program(), entry)
    assert result["isError"] and text.startswith(f"{code}: ") and [name for name, *_ in backend.calls] == ["describe_dataset", "close"]


@pytest.mark.parametrize("asked", [
    {"show": "listing"}, {"offset": "12"}, {"show": "place"}, {"show": "place", "offset": "0x12"}, {"show": "part", "bytes_at_psw": "00"},
    {"show": "part", "section": "A B"}, {"member": "A*"},
], ids=lambda asked: "-".join(asked.values()))
def test_a_request_in_another_form_reaches_no_server(asked: dict[str, str]) -> None:
    text, result, backend = _call(failing_program(), **asked)
    assert result["isError"] and text.startswith("invalid_params: ") and backend.calls == []


@pytest.mark.parametrize("before", [0, 50, 55, 61])
def test_a_password_in_a_program_is_not_shown_wherever_a_line_ends(before: int) -> None:
    """A line of data holds 64 bytes, so the value can stand on the line behind its key word."""
    data = failing_program(QTSTJCL=ebcdic("X" * before + " PASSWORD=ZQ7KEY9,CLASS=A".ljust(80)))
    text, _, _ = _call(data, show="part", section="QTSTJCL")
    assert "ZQ7" not in text and "KEY9" not in text and "CLASS=A" in text


@pytest.mark.parametrize(("child", "code"), [
    ("import time; time.sleep(4); print('{\"text\": \"LATE\", \"whole\": true}')", "program_too_large"),
    ("import sys; sys.exit('QTST text of the program')", "program_too_large"),
    ("import json; print(json.dumps({'code': 'made up'}))", "program_too_large"),
], ids=["hangs", "fails", "unknown-code"])
def test_a_reading_process_that_gives_no_answer_ends_as_a_refusal(child: str, code: str, monkeypatch, tmp_path, capfd) -> None:
    script = tmp_path / "child.py"
    script.write_text(child)
    monkeypatch.setattr(program_text, "_CHILD", script)
    monkeypatch.setattr(program_text, "READ_MAX_S", 1.0)
    text, result, _ = _call(failing_program())
    assert result["isError"] and text.startswith(f"{code}: ") and "QTST" not in capfd.readouterr().err


def test_the_reading_process_is_told_nothing_of_the_connector(monkeypatch, tmp_path) -> None:
    script = tmp_path / "child.py"
    script.write_text("import json, os; print(json.dumps({'text': 'ENVIRONMENT ' + ' '.join(os.environ), 'whole': True}))")
    monkeypatch.setattr(program_text, "_CHILD", script)
    monkeypatch.setenv("MCP_FTP_PASSWORD", "ZQ7KEY9")
    text, _, _ = _call(failing_program())
    assert "ENVIRONMENT" in text and "MCP_" not in text and "PATH" not in text


def test_no_more_text_leaves_than_the_connector_may_send() -> None:
    many = load_module({f"QTST{n:04d}": b"\x07\xfe" for n in range(400)})
    text, result, _ = _call(many, over={"max_bytes": 1024})
    assert len(text.encode()) <= 1024 and result["structuredContent"] == {"truncated": True}


def test_a_member_longer_than_the_limit_is_not_taken_in(monkeypatch) -> None:
    monkeypatch.setattr(program_text, "MEMBER_MAX_BYTES", 100)
    text, result, _ = _call(failing_program())
    assert result["isError"] and text.startswith("program_too_large: ")


# --- the agent's side: one z/OS read of tool research -------------------------------------------

_AT = "2026-12-26T10:00:00Z"


class _Connector:
    """The connector's own request handler over one member, as the agent's client."""

    def __init__(self, data: bytes = b"") -> None:
        self.data = data

    def list_tools(self, _timeout_s: float) -> list[str]:
        return ["dataset_read"]

    def call_tool(self, _name: str, arguments: dict[str, Any], *_: Any, **__: Any) -> dict[str, Any]:
        text, result, _ = _call(self.data, **{key: value for key, value in arguments.items() if key != "library"})
        if result["isError"]:
            raise ZoweMCPError(*_classify_tool_error([{"type": "text", "text": text}]))
        return result


@pytest.mark.anyio
async def test_a_planner_goes_from_the_overview_to_the_place_that_failed_and_each_read_is_cited(monkeypatch) -> None:
    monkeypatch.setattr(live_state, "_utc_now", lambda: _AT)
    settings = _settings(zowe_mcp_program_reader=True, tool_research_max_zos_calls=4, tool_research_guidance_enabled=True)
    members = {"QTSTPGM": failing_program(), "OTHER": b"NO PROGRAM"}

    async def read(asked: Any, step: int, _timeout: float) -> live_state.ZosObservation:
        client: Any = _Connector(members[asked.sent["member"]])
        return live_state.read_named(settings, client, "r", TOOLS[TOOL].kind, asked, "tag", step=step)  # type: ignore[type-var]

    model = ScriptedModel(*(json.dumps({"tool": TOOL, "args": {"library": LIBRARY, "member": "QTSTPGM", **args}}) for args in (
        {"show": "place"}, {}, {"show": "place", "section": "QTSTMAIN", "offset": "12"}, {"member": "OTHER"})), '{"done": true}')
    ledger = await _run(model, read, catalogue=settings.tool_research_tool_names(), searched=("Why did QTSTPGM fail?",), settings=settings)
    prompts, record = _prompts(model), TOOLS[TOOL]
    assert record.line in prompts[0] and record.usage in prompts[1] and "needs from outside: QTSTSUB" in prompts[2]
    assert ">>  000C AP" in prompts[3]
    said, at = [obs.ledger_line() for obs in ledger.observations], f"read from z/OS, acquired_at {_AT}, outcome: complete."
    assert said[:2] == [f"[z/OS observation] {LIBRARY}(QTSTPGM): program {words} {at}" for words in ("overview", "place QTSTMAIN 12")]
    assert "denied (not_a_program): this member is not a load module" in said[2]
    assert [parse_line(line) for line in said] == [
        EarlierRead("zos", TOOL, f"{LIBRARY}({member})", outcome, _AT)
        for member, outcome in (("QTSTPGM", "complete"), ("QTSTPGM", "complete"), ("OTHER", "denied"))]


def test_the_tool_is_there_only_with_its_key_and_only_beside_the_other_tools() -> None:
    names = {key: _settings(**given).tool_research_tool_names() for key, given in {
        "off": {}, "on": {"zowe_mcp_program_reader": True}, "no-tools": {"zowe_mcp_program_reader": True, "tool_research_enabled": False, "tool_research_tools": ""}}.items()}
    assert names["on"] == (*names["off"], TOOL) and TOOL not in (*names["off"], *names["no-tools"])


def test_of_several_systems_only_those_with_the_key_have_their_programs_read() -> None:
    config = zos_systems.load(json.dumps({"default": "", "connectors": [
        {"id": "prod", "url": "http://prod", "systems": ["SYSA"], "groups": ["admins"], "hints": []},
        {"id": "test", "url": "http://test", "systems": ["SYST"], "groups": ["admins"], "hints": [], "program_reader": True}]}))
    lines = {said: tools_for(_settings(), zos_systems.choose(config, None, ("admins",), (said,)))[TOOL].line for said in ("SYST", "SYSA and SYST")}
    assert lines == {"SYST": TOOLS[TOOL].line, "SYSA and SYST": TOOLS[TOOL].line + " Programs can be read on SYST only."}
    client = SystemsZoweMCP(config, {name: _Connector(failing_program()) for name in ("prod", "test")})  # type: ignore[dict-item]
    asked = {"library": LIBRARY, "member": "QTSTPGM"}
    assert client.list_tools() == ["dataset_read", TOOL] and not client.call_tool(TOOL, asked, system="SYST")["isError"]
    with pytest.raises(ZoweMCPError) as refused:
        client.call_tool(TOOL, asked, system="SYSA")
    assert refused.value.code == "programs_not_read"
