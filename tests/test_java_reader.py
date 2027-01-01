"""Java classes as text (ADR-0031): the reader itself, its process, and the connector's zos_java_text. What a finding
means for the model stands with the other tools (test_answer_tools.py)."""

from __future__ import annotations

import json
import struct
from typing import Any

import hypothesis
import hypothesis.strategies as st
import pytest

from rosetta import zos_systems
from rosetta.agent import live_state
from rosetta.agent.earlier_reads import EarlierRead, parse_line
from rosetta.agent.tools import TOOLS, tools_for
from rosetta.agent.zowe_mcp import SystemsZoweMCP, ZoweMCPError, _classify_tool_error
from rosetta.mcp import bridge, complete_text, java_text, program_text, server
from rosetta.program_reader.java import child as java_child
from rosetta.program_reader.java import jar as jars
from rosetta.program_reader.load_module import Refused
from tests.java_classes import RUN, JavaClass, failing_class, jar, two
from tests.mock_zos_backend import MockZosBackend
from tests.test_answer_tools import ScriptedModel, _prompts, _run, _settings
from tests.test_program_reader import _read_here, _to_the_end, _unfolded

PATH = "/usr/lpp/pay/PayRun.class"
JAR = "/usr/lpp/pay/pay.jar"
TOOL = "zos_java_text"
NAME = "com.example.pay.PayRun"
CLASSES = jar({f"{RUN}.class": failing_class(), "com/example/pay/Util.class": b"", "lib/other.jar": b"", "pay.properties": b"", "lib/": b"",
               f"META-INF/versions/11/{RUN}.class": b""}, "Manifest-Version: 1.0\r\nMain-Class: com.example.pay.\r\n PayRun\r\n\r\n" + "Name: x\r\n" * 9000)


def _config(**over: Any) -> bridge.FTPConfig:
    return bridge.FTPConfig(**{"host": "h", "user": "u", "password": "p", "java_reader": True, **over})


def _call(data: bytes | None = None, config: bridge.FTPConfig | None = None, caller: str | None = "a" * 64, path: str = PATH,
          **asked: Any) -> tuple[str, dict[str, Any], MockZosBackend]:
    backend = MockZosBackend(uss_files={} if data is None else {path: data})
    reply = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": TOOL, "arguments": {"path": path, **asked}, **({"_meta": {server.CALLER_META: caller}} if caller else {})}},
        config or _config(), lambda _cfg: backend)
    assert reply is not None
    result = reply.get("result", {})
    return result["content"][0]["text"] if result else reply["error"]["message"], result, backend


@pytest.mark.parametrize(("asked", "said"), [
    ({}, (f"Java class {NAME}. Read from the bytes of its class file; nothing was run, and this is not its source.", "Class format 52: Java 8 or later",
          "source file name: PayRun.java.", "public class extends java.lang.Object", "It has numbers of source lines and has names of variables",
          "Fields: 2\n  private static final int LIMIT = 1000;\n  private java.util.Map rates;\n", "Methods: 4\n  public post(int), 17 bytes, lines 210 to 213\n",
          "  public static pick(java.lang.String, long) returning int, 2 bytes, line 305\n", "  public native beep(), no instructions\n",
          "Methods it names of other classes, by class: 1\n  java.util.Map: get")),
    ({"line": 212, "class": NAME, "method": "post"}, (
        "Line 212 of PayRun.java, by the line numbers in the class:", "public post(int), 17 bytes", ("Instructions of line 212, from 2 to before 14:\n"
        "     2 aload_0 (this)\n     3 getfield rates, java.util.Map\n     6 ldc \"EUR\"\n"
        "     8 invokeinterface java.util.Map.get(java.lang.Object) returning java.lang.Object\n    13 pop\nExceptions that"),
        "  from 2 to before 14: java.lang.ClassCastException is handled at 15\n  from 0 to before 14: every exception is handled at 15")),
    ({"line": "210"}, ("     0 iload_1 (amount)\n     1 istore_2 (left)\n",)),
    ({"line": 999}, ("No instruction belongs to line 999. Another version of the class ran", "The class has:\n  public post(int), 17 bytes, lines 210 to 213")),
    ({"line": 305, "method": "post"}, ("No instruction of post belongs to line 305.", "The line is in:\n  public static pick(java.lang.String, long)")),
    ({"method": "post"}, ("slot 0 this, slot 1 int (amount).\nline 210:\n     0 iload_1", "line 213:\n    14 return")),
    ({"method": "pick(int)"}, ("     1 tableswitch 1, 2 to 28; 3 to 30; every other to 30\n    28 iconst_1", "No exception is handled")),
    ({"method": "pick(String, long)"}, ("slot 0 java.lang.String, slot 1 long.",)),
    ({"method": "pick"}, ("The class has 2 methods pick. Name one with what it takes in brackets", "  public pick(int) returning int, 32 bytes")),
    ({"method": "pick(long)"}, ("no method pick(long). It has: pick(int) returning int, pick(java.lang.String, long) returning int.",)),
    ({"method": "beep"}, ("public native beep(), no instructions",)),
    ({"method": "post", "offset": 17}, ("Offset 17 is not inside this method, which ends before 17.",)),
    ({"class": "com/example/Other"}, (f"The file holds the class {NAME}.", "Nothing is shown for com.example.Other, which was asked for.")),
], ids=["overview", "place", "place-names", "no-such-line", "line-of-another-method", "part", "switch", "types-in-short", "overloaded", "no-such-method",
        "native", "offset-outside", "another-class"])
def test_a_class_is_told_as_text(asked: dict[str, Any], said: tuple[str, ...]) -> None:
    text, result, backend = _call(failing_class(), **asked)
    assert not result["isError"] and result["structuredContent"] == {"truncated": False}
    assert [one for one in said if one not in text] == [] and text.count("Instructions of line ") <= 1, text
    assert text.startswith(bridge.OBS_BEGIN_PREFIX) and backend.calls == [("stream_file", PATH), ("close",)]


@pytest.mark.parametrize(("asked", "said"), [
    ({"line": 212, "method": "post"}, ("no line numbers here, so line 212 cannot be placed; this is the method from its beginning.", "     3 getfield rates")),
    ({"line": 212}, ("no line numbers here, so the line cannot be placed. The methods it can be in:\n  public post(int), 17 bytes\n",)),
    ({}, ("It does not name its source file.", "It has no numbers of source lines and no names of variables")),
], ids=["method", "no-method", "overview"])
def test_a_class_without_line_numbers_says_so(asked: dict[str, Any], said: tuple[str, ...]) -> None:
    text, _, _ = _call(failing_class(lines=False), **asked)
    assert [one for one in said if one not in text] == [], text


@pytest.mark.parametrize(("data", "asked", "said"), [
    (CLASSES, {}, ("A jar. Classes: 2. Jars inside it, which are not looked into: 1. Other files: 2.", f"manifest says Main-Class: {NAME}\n",
                   f'Name one in "class" to read it:\n{NAME}, {len(failing_class())} bytes\ncom.example.pay.Util, 0 bytes')),
    (CLASSES, {"class": NAME, "line": 213}, ("The jar has this class again for Java 11 and later; this is the one for every other Java.\nJava class", "    14 return")),
    (CLASSES, {"class": "com.example.PayRun"}, (f"It has no class com.example.PayRun. Classes with the same last name: {NAME}.",)),
    (jar({f"BOOT-INF/classes/{RUN}.class": failing_class()}), {"class": NAME, "method": "beep"}, ("no instructions",)),
], ids=["list", "class", "not-there", "packed-to-start-itself"])
def test_a_class_is_found_in_a_jar_by_its_name(data: bytes, asked: dict[str, Any], said: tuple[str, ...]) -> None:
    text, result, _ = _call(data, path=JAR, **asked)
    assert not result["isError"] and [one for one in said if one not in text] == [], text


def _long() -> bytes:
    one = JavaClass("Long")
    one.method("run", "()V", b"\x00" * 200 + b"\xb1")
    for number in range(40):
        one.method(f"part{number:02}", "()V", None, flags=0x401)
    return one.data()


@pytest.mark.parametrize(("data", "asked", "holds"), [
    (_long(), {}, ["Methods: 41", "run", *(f"part{n:02}" for n in range(40))]), (_long(), {"method": "run"}, ["run"]), (jar({"pay/PayRun.class": failing_class()}), {}, [])],
    ids=["class", "method", "jar-without-a-class"])
def test_the_complete_text_of_a_class_has_all_of_each_method(data: bytes, asked: dict[str, str], holds: list[str]) -> None:
    config = _config(max_bytes=2600)
    alone, _, _ = _call(data, config, **asked)
    text, result, _ = _call(data, config, complete="yes", **asked)
    complete = result["structuredContent"].get("complete")
    assert text == alone and (complete is not None) == bool(holds)
    if complete:
        assert complete["text"].count(" nop\n") == 200 and "  200 return" in complete["text"] and "It is not the source" in complete["head"] and "This is all of it: " in complete["head"]
        assert [one for one in holds if one not in complete["text"]] == []


def test_the_parts_of_a_long_class_are_the_whole_of_it(monkeypatch) -> None:
    data = jar({"Long.class": _long()})

    def ask(place: str, _first: bool) -> dict[str, str]:
        return _call(data, path=JAR, **{"class": "Long"}, complete=place)[1]["structuredContent"]["complete"]

    _, one_piece = _to_the_end(ask)
    monkeypatch.setattr(complete_text, "ROOM", 1500)
    parts, whole = _to_the_end(ask)
    assert one_piece and whole == one_piece and len(parts) > 3 and parts[-1]["part"] == f"part {len(parts)} of {len(parts)}"


@hypothesis.settings(max_examples=30, derandomize=True, database=None, deadline=None)
@hypothesis.given(st.integers(1, 700), st.integers(0, 90), st.integers(1, 900), st.integers(1, 12), st.integers(9000, 20_000))
def test_the_complete_text_of_any_class_cuts_no_switch_no_list_and_no_text(cases: int, ranges: int, long: int, methods: int, room: int) -> None:
    """Each number of a switch, each range of an exception, each text and name to its end, in parts as in one piece."""
    one = JavaClass("Any")
    said, name = f"{'word ' * long}END", "n" * long + "END"
    switch = b"\xaa\0\0\0" + b"".join(n.to_bytes(4, "big") for n in (16 + 4 * cases, 0, cases - 1, *(16 + 4 * cases,) * cases))
    for number in range(methods):
        code = switch + b"\x13" + one.text(said).to_bytes(2, "big") + b"\x57\xb1"
        one.method(f"{name}{number}", "()V", code, ranges=[(n, len(code) - 1, len(code) - 1, 0) for n in range(ranges)])
    order: dict[str, Any] = {"answer": java_child.answer, "cls": "Any", "method": "", "line": -1, "offset": -1}
    (whole,), text = _to_the_end(_read_here(one.data(), **order))
    flat = _unfolded(text)
    assert whole["lacks"] == "" and flat.count(f'"{said}"') == methods and all(f"{name}{number}(" in flat for number in range(methods))
    assert flat.count(f", {cases - 1} to " if cases > 1 else " 0 to ") >= methods and flat.count("every exception is handled at") == methods * ranges and " more" not in flat
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(complete_text, "ROOM", room)
        parts, joined = _to_the_end(_read_here(one.data(), **order))
    assert _unfolded(joined) == flat and not any(part["lacks"] for part in parts)


@pytest.mark.parametrize(("asked", "goes_on"), [({"method": "run"}, "Instructions from {} to before {} of 201; ask with offset {} for"), ({}, "Rows {} to before {} of 44; ask with offset {} for")],
                         ids=["part", "overview"])
def test_a_long_text_goes_on_where_it_says(asked: dict[str, str], goes_on: str) -> None:
    """Asked with the offset that each text gives, every row comes once."""
    rows: list[str] = []
    start = 0
    while True:
        text, result, _ = _call(_long(), _config(max_bytes=2600), offset=start, **asked)
        assert len(text.encode()) <= 2600
        rows += [line for line in text.splitlines() if line.endswith(("nop", "return", "no instructions"))]
        if not result["structuredContent"]["truncated"]:
            break
        end = int(text.partition(" to before ")[2].partition(" ")[0])
        assert goes_on.format(start, end, end) in text and end > start
        start = end
    assert len(rows) == len(set(rows)) == (201 if asked else 40)


def _entry_with(field_at: int, value: bytes) -> bytes:
    """The jar with other bytes at this place of the class's entries: the one before its data and the one in the directory."""
    data = bytearray(jar({f"{RUN}.class": failing_class()}))
    directory = data.index(b"PK\x01\x02")
    data[field_at : field_at + len(value)] = value
    data[directory + field_at + 2 : directory + field_at + 2 + len(value)] = value
    return bytes(data)


_GOOD = failing_class()
_AT_CODE = _GOOD.index(b"\x1b\x3d\x2a")


@pytest.mark.parametrize(("data", "code"), [
    (b"IDENTIFICATION DIVISION.", "not_java"),
    (b"", "not_java"),
    (_GOOD[:-1], "java_damaged"),
    (_GOOD + b"\x00", "java_damaged"),
    (_GOOD[:_AT_CODE] + b"\xcb" + _GOOD[_AT_CODE + 1 :], "java_damaged"),
    (_GOOD.replace(struct.pack(">ii", 1, 3), struct.pack(">ii", 1, -5)), "java_damaged"),
    (_GOOD.replace(b"\x01\x00\x05rates", b"\x01\x00\x05\xffates"), "java_damaged"),
    (_GOOD.replace(b"\x01\x00\x0fLineNumberTable", b"\x01\x00\x0fLineNumberTabla"), "java_damaged"),
    (_GOOD + bytes(4 << 20), "java_too_large"),
    (CLASSES[:-30], "java_damaged"),
    (jar({f"{RUN}.class": _GOOD + bytes(5 << 20)}), "java_too_large"),
    (_entry_with(6, b"\x01\x00"), "java_damaged"),
    (_entry_with(8, b"\x0c\x00"), "java_damaged"),
    (_entry_with(14, b"\x00\x00\x00\x00"), "java_damaged"),
], ids=["text", "empty", "a-byte-short", "a-byte-more", "no-such-instruction", "switch-of-less-than-none", "no-characters", "table-twice", "too-large", "jar-cut",
        "unpacks-to-too-much", "encrypted", "packed-another-way", "wrong-sum"])
def test_a_file_that_is_no_whole_class_is_refused(data: bytes, code: str) -> None:
    text, result, _ = _call(data, **({"class": NAME} if data.startswith(b"PK") else {}))
    assert result["isError"] and text == f"{code}: {java_text.MESSAGES[code]}"


def test_a_jar_with_more_entries_than_the_limit_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(jars, "ENTRIES_MAX", 5)
    with pytest.raises(Refused, match="java_too_large"):
        jars.read(CLASSES)


def test_names_and_texts_of_the_file_stay_on_their_line() -> None:
    one = JavaClass("Two\nLines")
    one.field("one\r", "I")
    one.method("say", "()V", b"\x12" + bytes([one.text("a\n\x1b[2J\N{RIGHT-TO-LEFT OVERRIDE}\"" + "x" * 400)]) + b"\x57\xb1")
    overview, part = _call(one.data())[0], _call(one.data(), method="say")[0]
    assert "Java class Two\\nLines. " in overview and "  private int one\\r;\n" in overview
    assert 'ldc "a\\n\\' + 'u001b[2J\\' + 'u202e\\"xxx' in part and 'x"... (408 characters)\n' in part


def _with_password(where: str) -> bytes:
    """A class that uses the text ZQ7KEY9 as a password in this way, and shows it once more without a name."""
    one = JavaClass("Login")
    said = "db;password=ZQ7KEY9;x" if where == "in-a-text" else "ZQ7KEY9"
    load, text = b"\x12" + bytes([one.text(said)]), "Ljava/lang/String;"
    names: list[tuple[int, int, int, str, str]] = []
    after = {
        "field": lambda: b"\xb3" + two(one.member("Login", "dbPassword", text, 9)),
        "call": lambda: b"\xb6" + two(one.member("Source", "setPwd", f"({text})V")),
        "as-characters": lambda: b"\xb6" + two(one.member("java/lang/String", "toCharArray", "()[C")) + b"\xb6" + two(one.member("Source", "setPassword", "([C)V")),
        "connect": lambda: b"\xb8" + two(one.member("java/sql/DriverManager", "getConnection", f"({text * 3})Ljava/sql/Connection;")),
        "variable": lambda: b"\x4c",
    }.get(where, lambda: b"\x57")()
    before = {"key": b"\x12" + bytes([one.text("user.password")]), "appended": b"\x12" + bytes([one.text("PWD=")]) + b"\xb6" + two(
        one.member("java/lang/StringBuilder", "append", f"({text})Ljava/lang/StringBuilder;"))}.get(where, b"")
    if where == "variable":
        names = [(1, 3, 3, "passwd", text)]
    if where == "constant":
        one.field("PASSWORD", text, flags=0x19, value=one.text(said))
    one.method("open", "()V", before + load + after + load + b"\x57\xb1", names=names)
    return one.data()


@pytest.mark.parametrize("where", ["field", "call", "as-characters", "connect", "variable", "key", "appended", "constant", "in-a-text"])
def test_a_password_that_its_use_or_key_word_gives_away_is_not_shown(where: str) -> None:
    for asked in ({"method": "open"}, {}):
        text, result, _ = _call(_with_password(where), **asked)
        assert not result["isError"] and "ZQ7" not in text
        assert asked or where != "constant" or "PASSWORD = [REDACTED];" in text


def test_a_text_that_nothing_marks_is_shown() -> None:
    assert text_of(_with_password("unmarked")).count('ldc "ZQ7KEY9"') == 2


def text_of(data: bytes) -> str:
    return _call(data, method="open")[0]


@pytest.mark.parametrize("asked", [
    {"path": "pay/PayRun.class"}, {"path": "/a/../PayRun.class"}, {"path": "//'PROD.LOAD'"}, {"path": "/a/*.class"}, {"path": "/a b.jar"}, {"path": "/ä.jar"},
    {"path": "/a.jar\r\nDELE x"}, {"path": "/a/"}, {"path": "/" + "a" * 1023}, {"class": "a..B"}, {"class": "A;B"}, {"method": "a b("}, {"line": -1},
    {"line": "12a"}, {"line": True}, {"line": 1, "offset": 1}, {"show": "part"}, {"line": 1, "complete": "yes"}, {"complete": "2-p0.0-0123abcd"},
], ids=lambda asked: "-".join(f"{name}={str(value)[:12]!r}" for name, value in asked.items()))
def test_a_request_in_another_form_reaches_no_server(asked: dict[str, Any]) -> None:
    text, result, backend = _call(failing_class(), **asked)
    assert result["isError"] and text.startswith("invalid_params: ") and backend.calls == []


@pytest.mark.parametrize("child", ["import time; time.sleep(4)", "import sys; sys.exit('ZQ7KEY9')", "import json; print(json.dumps({'code': 'not_a_program'}))"],
                         ids=["hangs", "fails", "a-code-of-another-reader"])
def test_a_reading_process_that_gives_no_answer_ends_as_a_refusal(child: str, monkeypatch, tmp_path, capfd) -> None:
    script = tmp_path / "child.py"
    script.write_text(child)
    monkeypatch.setattr(java_text, "_CHILD", script)
    monkeypatch.setattr(program_text, "READ_MAX_S", 1.0)
    text, result, _ = _call(failing_class())
    assert result["isError"] and text.startswith("java_too_large: ") and "ZQ7" not in capfd.readouterr().err


def test_a_file_longer_than_the_limit_is_not_taken_in(monkeypatch) -> None:
    monkeypatch.setattr(java_text, "FILE_MAX_BYTES", 100)
    assert _call(failing_class())[0].startswith("java_too_large: ")


@pytest.mark.parametrize("over", [{}, {"library_allowlist": ("PROD.LOAD",)}, {"security_product_decides": ("datasets",)}], ids=["none", "lists", "open"])
def test_every_refused_path_counts_and_needs_a_caller_whatever_the_lists_say(over: dict[str, Any]) -> None:
    config = _config(**over)
    assert "no caller named" in _call(None, config, caller=None)[0]
    for calls in (["stream_file", "close"], []):  # the second time it is remembered, and nothing is sent
        text, result, backend = _call(None, config)
        assert result["isError"] and text.startswith("not_readable: ") and [name for name, *_ in backend.calls] == calls


def test_only_its_own_switch_registers_the_tool() -> None:
    assert TOOL not in _config(java_reader=False, program_reader=True, enabled_tools=("dataset_read", TOOL)).enabled_tools
    assert _config().enabled_tools == ("dataset_read", TOOL)


# --- the agent's side -----------------------------------------------------------------------------------------

_AT = "2026-12-26T10:00:00Z"
_FILES = {JAR: CLASSES, PATH: b"no class"}


class _Connector:
    """The connector's own request handler over two files, as the agent's client."""

    def __init__(self) -> None:
        self.callers: list[str | None] = []

    def list_tools(self, _timeout_s: float) -> list[str]:
        return ["dataset_read"]

    def call_tool(self, _name: str, arguments: dict[str, Any], *_: Any, caller: str | None = None, **__: Any) -> dict[str, Any]:
        self.callers.append(caller)
        text, result, _ = _call(_FILES.get(arguments["path"]), caller=caller, **arguments)
        if result["isError"]:
            raise ZoweMCPError(*_classify_tool_error([{"type": "text", "text": text}]))
        return result


@pytest.mark.anyio
async def test_a_planner_goes_from_a_stack_trace_to_the_line_that_failed_and_each_read_is_cited(monkeypatch) -> None:
    monkeypatch.setattr(live_state, "_utc_now", lambda: _AT)
    # The site has lists of data sets, so its other reads name no caller; this one always does.
    settings, client = _settings(zowe_mcp_java_reader=True, tool_research_max_zos_calls=5, tool_research_guidance_enabled=True), _Connector()

    async def read(asked: Any, step: int, _timeout: float) -> live_state.ZosObservation:
        return live_state.read_named(settings, client, "r", TOOLS[TOOL].kind, asked, "b" * 64, step=step)  # type: ignore[arg-type, type-var]

    model = ScriptedModel(*(json.dumps({"tool": TOOL, "args": args}) for args in (
        {"path": "pay.jar"}, {"path": JAR}, {"path": JAR, "class": NAME, "method": "post", "line": 212}, {"path": PATH}, {"path": "/u/none.jar"})),
        '{"done": true}')
    ledger = await _run(model, read, catalogue=settings.tool_research_tool_names(), searched=("Why did PayRun fail?",), settings=settings)
    prompts, record = _prompts(model), TOOLS[TOOL]
    assert record.line in prompts[0] and record.usage in prompts[1] and NAME in prompts[2] and "8 invokeinterface java.util.Map.get" in prompts[3]
    assert f"- {PATH}: it is neither a Java class nor a jar." in prompts[4]
    assert "- /u/none.jar: it does not exist or may not be read" in prompts[5] and client.callers == ["b" * 64] * 4
    said, at = [obs.ledger_line() for obs in ledger.observations], f"read from z/OS, acquired_at {_AT}, outcome: complete."
    assert said[:2] == [f"[z/OS observation] {JAR}: Java {words} {at}" for words in ("overview", f"line {NAME} post line 212")]
    assert f"z/OS read of Java file {PATH} not used, acquired_at {_AT}, outcome: denied (not_java): the file is neither" in said[2]
    assert [parse_line(line) for line in said] == [EarlierRead("zos", TOOL, path, outcome, _AT) for path, outcome in (
        (JAR, "complete"), (JAR, "complete"), (PATH, "denied"), ("/u/none.jar", "not_found"))]


@pytest.mark.parametrize(("given", "offered"), [
    ({}, False), ({"zowe_mcp_java_reader": True}, True), ({"zowe_mcp_program_reader": True}, False),
    ({"zowe_mcp_java_reader": True, "tool_research_enabled": False, "tool_research_tools": ""}, False),
    ({"zowe_mcp_java_reader": True, "tool_research_tools": ""}, False)])
def test_the_tool_is_there_only_with_its_own_key_and_only_beside_the_other_tools(given: dict[str, Any], offered: bool) -> None:
    assert (TOOL in _settings(**given).tool_research_tool_names()) is offered


def test_of_several_systems_only_those_with_the_key_have_their_classes_read() -> None:
    config = zos_systems.load(json.dumps({"default": "", "connectors": [
        {"id": "prod", "url": "http://prod", "systems": ["SYSA"], "groups": ["admins"], "hints": [], "program_reader": True},
        {"id": "test", "url": "http://test", "systems": ["SYST"], "groups": ["admins"], "hints": [], "java_reader": True}]}))
    both = zos_systems.choose(config, None, ("admins",), ("SYSA and SYST",))
    tools = tools_for(_settings(), both)
    assert tools[TOOL].line == TOOLS[TOOL].line + " Java classes can be read on SYST only."
    assert tools["zos_program_text"].line.endswith(" Programs can be read on SYSA only.")
    # A path keeps its upper and lower case, also when it is written as a read shows it.
    assert both.take({"path": f"SYST:{PATH}"}) == ({"path": PATH}, "SYST")
    client = SystemsZoweMCP(config, {name: _Connector() for name in ("prod", "test")})  # type: ignore[dict-item]
    assert client.list_tools() == ["dataset_read", "zos_program_text", TOOL]
    assert not client.call_tool(TOOL, {"path": JAR}, caller="b" * 64, system="SYST")["isError"]
    with pytest.raises(ZoweMCPError) as refused:
        client.call_tool(TOOL, {"path": JAR}, caller="b" * 64, system="SYSA")
    assert refused.value.code == "java_not_read"


def test_of_two_accounts_on_one_system_only_the_one_with_the_key_has_classes_read() -> None:
    config = zos_systems.load(json.dumps({"default": "", "connectors": [
        {"id": name, "url": f"http://{name}", "systems": ["SYSA", "SYST"], "groups": [f"{name}-team"], "hints": [], "java_reader": name == "ops"}
        for name in ("ops", "pay")]}))
    turns = {name: zos_systems.choose(config, None, (f"{name}-team",), ("SYST",)) for name in ("ops", "pay")}
    assert turns["ops"].java == turns["ops"].systems and not turns["pay"].java
    client = SystemsZoweMCP(config, {name: _Connector() for name in turns})  # type: ignore[dict-item]
    assert not client.call_tool(TOOL, {"path": JAR}, caller="b" * 64, system=turns["ops"].place("SYST"))["isError"]
    with pytest.raises(ZoweMCPError) as refused:
        client.call_tool(TOOL, {"path": JAR}, caller="b" * 64, system=turns["pay"].place("SYST"))
    assert refused.value.code == "java_not_read"
