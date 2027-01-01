"""Load modules as text (ADR-0030): the reader itself, its process, and the connector's zos_program_text.
What a finding means for the model stands with the other tools (test_answer_tools.py)."""

from __future__ import annotations

import dataclasses
import json
import re
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx2
import hypothesis
import hypothesis.strategies as st
import pytest

from rosetta import zos_systems
from rosetta.agent import live_reads, live_state
from rosetta.agent.answer_tools import datasets_named
from rosetta.agent.earlier_reads import EarlierRead, parse_line
from rosetta.agent.tools import TOOLS, tools_for
from rosetta.agent.zowe_mcp import HttpZoweMCP, SystemsZoweMCP, ZoweMCPError, _classify_tool_error
from rosetta.goals import copies
from rosetta.mcp import bridge, complete_text, program_c, program_map, program_text, server
from rosetta.mcp.backend import (
    DatasetAttributes,
    LogonFailed,
    MemberListing,
    MemberRow,
    SourceNotFound,
    StreamEnd,
    UpstreamError,
)
from rosetta.mcp.refused_names import CALLER_MAX
from rosetta.program_reader import bounds, chart, child, complete, links
from rosetta.program_reader import enterprise_cobol as enterprise_cobol_reader
from rosetta.program_reader.enterprise_cobol import limit, views
from rosetta.program_reader.enterprise_cobol.views import HERE, Link
from rosetta.program_reader.load_module import read as read_module
from rosetta.program_reader.statements import SAYS, SIZES, TERM, flow, instructions
from rosetta.program_reader.text import Text
from tests import helpers_redaction_props as redaction
from tests.load_modules import (
    ASKING,
    MAIN,
    STATEMENTS,
    TABLE,
    cobol_call,
    cobol_program,
    ebcdic,
    enterprise_cobol,
    failing_program,
    load_module,
    overlay,
)
from tests.mock_zos_backend import MockZosBackend
from tests.program_objects import program_object
from tests.test_answer_tools import ScriptedModel, _prompts, _run, _settings

LIBRARY = "QTST.LOAD"
LOAD = DatasetAttributes("online", "U", 0, 32760, "PO")
TOOL = "zos_program_text"
_FORMAT_5 = ebcdic("IEWPLMH ") + bytes.fromhex("00000078 05000000") + bytes(80)
_NOT_TOLD = {"truncated": True, "truncation": "program_object"}
_NO_C = {"truncated": True, "truncation": "no_c"}


@pytest.fixture(autouse=True)
def _nothing_kept(monkeypatch) -> None:
    """Each test reads its programs itself."""
    monkeypatch.setattr(program_text, "KEPT", program_text.Kept(1 << 20))


def _call(data: bytes, entry: DatasetAttributes = LOAD, member: str = "QTSTPGM", over: dict[str, Any] | None = None, errors: dict[str, Exception] | None = None,
          meta: dict[str, str] | None = None, **asked: Any) -> tuple[str, dict[str, Any], MockZosBackend]:
    backend = MockZosBackend(datasets={f"{LIBRARY}({member})": data}, attributes={LIBRARY: entry}, errors=errors)
    cfg = bridge.FTPConfig(**{"host": "h", "user": "u", "password": "p", "library_allowlist": (LIBRARY,), "program_reader": True, **(over or {})})

    def connect(_: Any) -> MockZosBackend:
        backend._maybe_raise("connect")
        return backend

    reply = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": TOOL, "arguments": {"library": LIBRARY, "member": member, **asked}, **({"_meta": meta} if meta else {})}}, cfg, connect)
    assert reply is not None
    return reply["result"]["content"][0]["text"], reply["result"], backend


@pytest.mark.parametrize(("asked", "said"), [
    ({}, ("load module of 106 bytes in 2 sections", "000000     58 QTSTMAIN", "00003A     48 QTSTTAB", "needs from outside, called or not: QTSTSUB",
          "QTSTSUB: QTSTMAIN+A", "AMOUNT IS NOT A NUMBER", "TABLE OF NAMES")),
    ({"show": "place", "offset": "12", "bytes_at_psw": "98EC D00C"}, (
        "Offset 12 of the program is QTSTMAIN+12.", "The bytes given stand at this place.", ">>  000C AP    D001C(4),D0020(3)",
        "D001C: at first P'0'; set by 000C.", "D0020: at first C'ABC'; set by nothing seen here.")),
    # As the line DATA AT PSW of a symptom dump has them: from 6 bytes in front of the PSW on.
    ({"show": "place", "offset": "12", "bytes_at_psw": "FA32C016 C01A98EC D00C07FE"}, (
        "The bytes given stand 6 bytes in front of this place, where the line DATA AT PSW of a symptom dump begins.", ">>  000C AP ")),
    # The offset of a message of Language Environment or of a CEEDUMP is that of the instruction that failed, the PSW points behind it.
    ({"show": "place", "offset": "C"}, ("->  000C AP    D001C(4),D0020(3)", "-> is the one at the offset: the one that failed when a CEE message or a CEEDUMP gave the offset",
                                        "D001C: at first P'0'; set by 000C.")),
    ({"show": "place", "offset": "12", "bytes_at_psw": "0000"}, ("do NOT stand at this place", "Either they are not the program's: a PSW holds an address, ", "Or the offset counts from another place. ")),
    ({"show": "place", "section": "QTSTTAB", "offset": "4"}, ("Offset 3E of the program is QTSTTAB+4.", "TABLE OF NAMES")),
    ({"show": "place", "offset": "6A"}, ("Offset 6A is not inside a section of this program, which ends before offset 6A.",)),
    ({"show": "part", "section": "QTSTMAIN", "offset": "A"}, ("Section QTSTMAIN", "\n  000A call QTSTSUB\n  000C packed(D001C, 4) = packed(D001C, 4) + packed(D0020, 3)\n",
                                                                  "\n D0020 3: C'ABC'\n", "AMOUNT IS NOT A NUMBER")),
    ({"show": "part", "section": "QTSTTAB"}, ("\n D0000 C'TABLE OF NAMES",)),
    ({"show": "part", "section": "QTSTTAB", "offset": "30"}, ("Offset 30 is not inside section QTSTTAB, which ends before offset 30.",)),
    ({"show": "part", "section": "NOPE"}, ("has no section NOPE. Its sections: QTSTMAIN, QTSTTAB.",)),
], ids=["overview", "place", "data-at-psw", "place-of-a-dump", "other-bytes", "place-in-section", "place-outside", "part", "part-of-a-table", "part-outside", "no-such-section"])
def test_a_program_is_told_as_text(asked: dict[str, str], said: tuple[str, ...]) -> None:
    text, result, backend = _call(failing_program(), **asked)
    assert not result["isError"] and result["structuredContent"] == {"truncated": False}
    assert [one for one in said if one not in text] == [], text
    assert text.startswith(bridge.OBS_BEGIN_PREFIX) and backend.calls.count(("stream_dataset", LIBRARY, "QTSTPGM", "binary")) == 1


def test_a_place_says_what_an_instruction_worked_on_only_if_it_is_the_one_that_failed() -> None:
    """Kills: the storage of the AP that never ran told as the cause, where the ZAP in front of it failed."""
    # 6 ZAP WORK(4),INPUT(3); C AP TOTAL(4),WORK(4); INPUT is C'ABC', and WORK is not filled yet.
    code = bytes.fromhex("90ECD00C 05C0 F832C016C01A FA33C012C016 98ECD00C 07FE 0000000C 00000000") + ebcdic("ABC")
    lines = _call(load_module({"QTSTMAIN": code}), show="place", offset="C")[0].split("\n")
    for name, there in (("0006 ZAP", "26(3,R12) is 3 bytes at GPR12+1A"), ("000C AP", "22(4,R12) is 4 bytes at GPR12+16")):
        [said] = [line for line in lines if there in line]
        assert said.startswith(f"If {name} is the one that failed, it worked on this storage, ") and "one that is not ends it with S0C7" in said


def test_a_long_part_says_where_it_goes_on() -> None:
    text, result, _ = _call(load_module({"QTSTLONG": bytes.fromhex("1A12") * 400 + bytes.fromhex("07FE")}), show="part")
    assert result["structuredContent"] == {"truncated": True} and "Lines from 0 to before 18E of 322; ask for the part from offset 18E for" in text


def test_a_part_of_an_assembler_program_is_told_in_statements() -> None:
    text, _, _ = _call(load_module({"QTSTMAIN": STATEMENTS}), show="part", section="QTSTMAIN")
    assert text[text.index("QTSTMAIN: (an entry)"):text.index("\n--- END")] == """\
QTSTMAIN: (an entry)
  0000 save the caller's R14 to R12
  0004 R12 = &L0006
  0006 R3 = 0
  0008 R4 = 3
  000C loop:
  000C   R3 = R3 + word(D0034) (at first 5)
  0010   R4 = R4 - 1
  0010   if R4 != 0: again
  0018 if byte(R5) = C'Y':
  001C   R1 = &D0040
  0020   WTO 'REPORT DONE' (at first)
  0022 call L002C
  0026 restore the caller's R14 to R12
  002A return
routine L002C, return address in R14, called at 0022; it comes back behind the call; it keeps all registers:
 L002C word(D0038) = R3
  0030 return by R14
Fields: name, length, what stands there at first:
 D0038 4: 0; set at 002C
 D0040 16: X'000F0000' C'REPORT DONE'"""


# L of the control block, two MVI, L and BASR: READ; CLI, BNE, ST, B: read; CLI, BE, CLI, BE, B, MVI: AT END; L, MVC from the record.
READS = """58409134 920040C9 920040B3 58F0403C 0D5F 950040C9 4770B044 50109138 47F0B05C 951040C9 4780B058 950040C9 4780B05C 47F0B05C
           92E88010 58209138 D20780182000"""


def test_a_part_of_a_cobol_program_is_told_as_cobol_with_the_fields_it_names() -> None:
    text, result, _ = _call(enterprise_cobol(), show="part", section="QTSTCOBL")
    assert result["structuredContent"] == {"truncated": False}
    assert text[text.index("P-0222:"):text.index("\n--- END")] == """\
P-0222:
0222 MOVE 'REPORT01' TO W+020(X8)
0228 IF L1+000(X1) = 'Y'
0230   ADD L1+001(P3) TO W+010(P4)
     END-IF
0236 PERFORM P-0268
0248 CALL 'QTSTSUB' USING W+010(X*)
0264 GOBACK

P-0268:  performed at 0236
0268 MOVE 'DONE  ' TO W+028(X6)
END P-0268

Fields in these lines, with the value they have at first; it can be another one by then:
 W+010(P4)
 W+010(X*)
 W+020(X8)
 W+028(X6)
 L1+000(X1)
 L1+001(P3)"""


@pytest.mark.parametrize(("programs", "asked", "said"), [
    (1, {}, ("COBOL program QTSTCOBL, Enterprise COBOL for z/OS 4.1.0, compiled 2020-12-31 23:59.", "counted 7 statements; the text has 7 lines, 0 of them with ?",
             "Calls: 'QTSTSUB' at 0248", "P-0222, 6 lines: PERFORM P-0268; CALL 'QTSTSUB'; GOBACK", "P-0268, 1 line, performed at 0236:")),
    (1, {"show": "place", "offset": "236"}, (
        ">> 0230 AP ", "It reads W+010(P4), L1+001(P3); statement marked >>.", "-> 0236 MVC ", "\n>>  0230   ADD L1+001(P3) TO W+010(P4)\n", "\n->  0236 PERFORM P-0268\n",
        " W+010(P4)\n    0248 CALL 'QTSTSUB' USING W+010(X*)\n", " L1+001(P3)\n    no statement that sets it was found, nor one that sets its address\n",
        "\nIt stands in P-0222, with which the program begins.\n")),
    (1, {"show": "place", "offset": "230"}, (  # as the CEEDUMP of its S0C7 gives it
        "-> 0230 AP      16(4,R8),1(3,R7) is the instruction at this offset: it failed if a CEE message or a CEEDUMP gave the offset of a program check",
        "\n022C BC cannot end with S0C7: it checks no packed number.\n", "16(4,R8) is 4 bytes at GPR8+10, in a CEEDUMP under \"Storage around GPR8\"; ",
        "If 0230 AP is the one that failed, it worked on this storage, ", "1(3,R7) is 3 bytes at GPR7+1, in a CEEDUMP under \"Storage around GPR7\". An offset in a message is a place in the program's code, not the address of one of these. Each must then be a packed number: ",
        "\nFields of 0230, the value they have at first, and what can set them:\n", " L1+001(P3)\n    no statement that sets it was found")),
    (1, {"show": "part", "offset": "233"}, ("(in P-0222, inside 0228 IF L1+000(X1) = 'Y')\n0230   ADD ",)),
    (2, {}, ("In the same section, at 0400:", "Calls: 'QTSTSUB' at 0648")),
    (2, {"show": "place", "offset": "636"}, ("\n>>  0630   ADD L1+001(P3) TO W+010(P4)\n",)),
    (2, {"show": "part"}, ("Lines from 0 to before 400 of 800; ask for the part from offset 400 for the next ones.", "\n0268 MOVE 'DONE  '")),
    (2, {"show": "part", "offset": "400"}, ("\n0622 MOVE 'REPORT01' TO W+020(X8)\n",)),
], ids=["overview", "place", "place-of-a-dump", "part-inside-an-if", "two-in-a-section", "place-in-the-second", "part-ends-with-the-first", "part-of-the-second"])
def test_a_cobol_program_is_told_by_its_paragraphs_and_fields(programs: int, asked: dict[str, str], said: tuple[str, ...]) -> None:
    text, _, _ = _call(enterprise_cobol(programs), **asked)
    assert [one for one in said if one not in text] == [], text


@pytest.mark.parametrize("asked", [{}, {"show": "part", "offset": "230"}, {"show": "place", "offset": "236"}], ids=["overview", "part", "place"])
def test_a_cobol_program_that_contradicts_itself_is_told_as_instructions(asked: dict[str, str]) -> None:
    text, result, _ = _call(enterprise_cobol(statements=0x300), **asked)
    assert not result["isError"] and "the reader for COBOL does not understand this program: it is told as instructions." in text
    assert "P-0" not in text and ("QTSTSUB" if not asked else "0230") in text


@pytest.mark.parametrize(("show", "error", "line"), [("overview", KeyError, "QTSTSUB"), ("part", RuntimeError, "0230 packed("), ("place", limit.TimeUp, "0230 AP")])
def test_a_question_on_which_the_cobol_reader_fails_is_answered_from_the_instructions(show: str, error: type[BaseException], line: str, monkeypatch) -> None:
    def failing(*_: object) -> None:
        raise error

    monkeypatch.setattr(views.Compiled, show, failing)
    text = child.answer(enterprise_cobol(), "QTSTCOBL", show, "QTSTCOBL", 0x230, "", 8.0, 9000)["text"]
    assert "the reader for COBOL does not understand this program: it is told as instructions." in text and line in text


def test_a_damaged_cobol_program_gets_an_answer_whichever_byte_is_wrong() -> None:
    data = enterprise_cobol(still=0x80, code=READS)
    for at in range(data.index(bytes.fromhex("47F0F028")), len(data), 37):
        wrong = data[:at] + bytes([data[at] ^ 0xFF]) + data[at + 1:]
        for show in ("overview", "part", "place"):
            told = child.answer(wrong, "QTSTCOBL", show, "", 0x230, "", 8.0, 9000)
            assert told.get("text") or told.get("code"), (at, told)


def test_a_damaged_cobol_program_may_call_and_go_to_the_address_of_a_record(monkeypatch) -> None:
    """A routine of a file leaves that address in register 1. No compiler does more with it than to keep it."""
    monkeypatch.setattr(enterprise_cobol_reader, "is_yours", lambda *_: False)
    data = enterprise_cobol(still=0x80, code="58409134 58F0403C 0D5F 0DE1 58F0403C 0D5F 07F1")  # READ, BASR 14,1; READ, BR 1
    overview, part, place = (child.answer(data, "QTSTCOBL", show, "QTSTCOBL", at, "", 8.0, 9000)["text"]
                             for show, at in (("overview", 0), ("part", 0x222), ("place", 0x234)))
    assert "READ INPUT1 ×2 at 022A, 0232" in overview and " an address not known here: QTSTCOBL+22C" in overview, overview
    for text in (part, place):
        assert "BASR  R14,R1  ; calls an address not known here" in text and "BR    R1  ; to an address not known here" in text, text


def test_an_empty_section_in_front_of_a_cobol_program_is_not_taken_for_it() -> None:
    module = read_module(enterprise_cobol())
    (cobol,) = module.sections.values()
    module.sections = {2: dataclasses.replace(cobol, number=2, name="QTSTNONE", length=0), 1: cobol}
    text, _ = Text(module).overview("QTSTPGM", float("inf"))
    assert "P-0222, 6 lines" in text and "does not understand" not in text, text


@pytest.mark.parametrize("show", ["part", "place"])
def test_what_optimize_can_change_is_said_in_every_part_of_a_cobol_program(show: str) -> None:
    text, _, _ = _call(enterprise_cobol(optimize=True), show=show, offset="230")
    assert "\n? OPTIMIZE lets the compiler put performed paragraphs in line" in text and "learned it from one program by compiler 2.2 only" in text
    assert "ADD L1+001(P3) TO W+010(P4)\n" in text, text


@pytest.mark.parametrize(("code", "constants", "said"), [
    # A pattern; EDMK; if negative, a minus sign in front of the first digit; MVC.
    ("D208D180A00E 4110D188 DF08D1808010 47B0B03C 0610 92601000 D2088018D180", "402020206B20202120", "MOVE W+010(P4) TO W+018(X9) edited ----,---9\n"),
    # Two numbers to work fields; routine C0 of the runtime with their places and that of the result; the result.
    ("F8F3D1808010 F8F3D1908014 5830905C 58F030C0 4110A00E 05EF F8778018D188", "0000000040 3D005800000180 3D005800000190 3D005800000180 00000000",
     "COMPUTE W+018(P8) = W+010(P4) ** W+014(P4)\n"),
    # The same with a routine that this reader does not know.
    ("F8F3D1808010 F8F3D1908014 5830905C 58F031A4 4110A00E 05EF F8778018D188", "0000000040", "MOVE ? TO W+018(X8) ?\n"),
    # SORT, whose statement for the sort program has a key of a format that this reader does not know, and one of a format that it knows.
    ("5830905C 58F031F0 4110A00E 05EF", "0000 0900012C0010 00000050 080000000022 0025" + ebcdic(" SORT FIELDS=(0001,0008,AQ,A) RECORD ").hex(), "SORT F:SORT1 ON ASCENDING KEY F:SORT1+000(X8) ?\n"),
    ("5830905C 58F031F0 4110A00E 05EF", "0000 0900012C0010 00000050 080000000022 0025" + ebcdic(" SORT FIELDS=(0001,0008,CH,D) RECORD ").hex(), "SORT F:SORT1 ON DESCENDING KEY F:SORT1+000(X8)\n"),
    # An item is loaded, given to a CALL that can change it, and then stored.
    ("58208010 41308010 5030D1C0 9680D1C0 4110D1C0 58F0C008 05EF 50208020", "", "MOVE W+010(B4) TO W+020(B4) ?\n"),
], ids=["floating-sign", "power", "unknown-routine", "sort-by-an-unknown-format", "sort", "read-before-a-call"])
def test_a_statement_of_a_cobol_program_is_told_by_the_pattern_of_its_instructions(code: str, constants: str, said: str) -> None:
    text, _, _ = _call(enterprise_cobol(code=code, constants=constants), show="part")
    assert said in text, text


def test_an_item_that_stands_in_the_module_is_named_and_not_told_by_its_first_value() -> None:
    # MOVE; DISPLAY, IF and CALL, which find the address of the item among the constants; MOVE of the item.
    code = "D2078010A000 5830905C 58F0302C 4110A018 05EF 5860A010 D5036000A008 4770B054 4110A014 58F0C008 05EF D20780186000"
    text, _, _ = _call(enterprise_cobol(still=0x80, code=code, constants="0000 0000000000000000 01 080000000000000808000030 0000 FF"), show="part")
    assert """
0222 MOVE 'REPORT01' TO W+010(X8)
0228 DISPLAY W+010(X8)
0236 IF W+010(X4) = 'DONE'
0244   CALL 'QTSTSUB' USING W+010(X*)
024E   MOVE W+010(X8) TO W+018(X8)
     END-IF
""" in text and "\n W+010(X8) VALUE 'NOT RUN '\n" in text and text.count("NOT RUN") == 1, text


@pytest.mark.parametrize(("called", "code"), [
    ("", ""),
    # CALL 'QTSTSUB' USING BY CONTENT ADDRESS OF the item: the program that is called can change it.
    ("QTSTSUB", "41208010 5020D1D0" + cobol_call("4120D1D0")),
], ids=["nothing-writes-it", "its-address-is-passed-on"])
def test_a_first_value_is_never_called_constant(called: str, code: str) -> None:
    text, _, _ = _call(enterprise_cobol(still=0x80, code=code + "D20780188010", constants="0008", called=called), show="part")
    assert " W+010(X8) VALUE 'NOT RUN '\n" in text and "with the value they have at first; it can be another one by then:" in text and "constant" not in text, text


CICS_LINE = "F0F0F3F0F6F04040"  # the number of the line, behind the code of a command


@pytest.mark.parametrize(("called", "code", "constants", "said"), [
    # AP
    ("", "FA3280107001", "", " W+010(P4)\n    no other statement that sets it was found\n"),
    # SET ADDRESS OF, by L and ST; MOVE from the item.
    ("", "58208010 50209134 58709134 D20780207000", "", " L1+000(X8)\n    0222 SET ADDRESS OF L1 TO W+010(B4)\n"),
    ("DFHEI1", "D2108000A00E" + cobol_call("41208000", "41208018", "41209134") + "58709134 D20780207000", "0602F0000701000000" + CICS_LINE,
     " L1+000(X8)\n    0222 EXEC CICS READ DATASET(W+018(X8)) SET(ADDRESS OF L1) END-EXEC ?\n"),
    ("DSNHLI", cobol_call("41208018") + "D20780208010", "", " W+010(X8)\n    no statement that sets it was found\n"),
], ids=["the-statement-itself", "set-address-of", "cics-set-address-of", "beside-unread-sql"])
def test_what_can_set_an_item_of_a_cobol_program_is_told_or_left_open(called: str, code: str, constants: str, said: str) -> None:
    text, _, _ = _call(enterprise_cobol(code=code, constants=constants, called=called), show="place", offset=f"{0x222 + len(bytes.fromhex(code)):X}")
    assert said in text, text


@pytest.mark.parametrize(("called", "constants", "line", "listed", "book"), [
    ("DFHEI1", "0402C0000700000014000040000000" + CICS_LINE, "0222 EXEC CICS RECEIVE INTO(W+018(X*)) LENGTH(W+028(B2)) END-EXEC", "EXEC CICS: RECEIVE at 0222", ""),
    ("DFHEI1", "0E02C0000700000000" + CICS_LINE, "0222 EXEC CICS LINK PROGRAM(W+018(X8)) COMMAREA(W+028(X*)) END-EXEC ?", "EXEC CICS: LINK W+018(X8) ? at 0222", "EXEC CICS LINK"),
    ("DSNHLI", "00280000001E" + ebcdic("QTSTDB2 ").hex() + 8 * "01" + "0001" + 24 * "0" + "0059 0003", "0222 EXEC SQL OPEN SECTION 1 STATEMENT 89 OF QTSTDB2 END-EXEC ?",
     "): OPEN ? at 0222", "EXEC SQL"),
], ids=["seen", "from-the-book", "sql"])
def test_what_only_the_book_tells_of_a_cobol_program_is_marked_in_every_view(called: str, constants: str, line: str, listed: str, book: str) -> None:
    data = enterprise_cobol(code="D2278000A00E" + cobol_call("41208000", "41208018", "41208028"), constants=constants, called=called)
    overview, part, place = (_call(data, **asked)[0] for asked in ({}, {"show": "part"}, {"show": "place", "offset": "222"}))
    assert listed in overview and line + "\n" in part and line + "\n" in place, overview + part + place
    remarks = [f"\n{indent}? FROM THE BOOK, NOT SEEN in a program with its source: {book}" for indent in (" ", "", "")]
    assert [remark in text for remark, text in zip(remarks, (overview, part, place), strict=True)] == [bool(book)] * 3


def test_a_doubt_stays_where_a_long_line_of_a_cobol_program_is_cut() -> None:
    # Routine 98 of the runtime, STRING, with nine items by size; the first byte of the list is one that this reader does not know.
    items = "05 0800 0000 00000050 0900 012C 0050" + "".join(f"EEEE 00000001 0800 0000 00000008 0900 012C {8 * n:04X}" for n in range(9)) + "FF"
    data = enterprise_cobol(code="5830905C 58F03098 4110A00E 05EF", constants=items)
    for show in ("part", "place"):
        line = next(line for line in _call(data, show=show, offset="222")[0].splitlines() if "0222 STRING" in line)
        assert line.endswith(" ... ?"), line


def test_the_end_of_a_file_is_told_where_a_cobol_program_reads_it() -> None:
    text, _, _ = _call(enterprise_cobol(still=0x80, code=READS), show="part")
    assert """
0222 READ F:QTSTIN
       AT END
0258     MOVE 'Y' TO W+010(X1)
     END-READ
025C MOVE F:QTSTIN+000(X8) TO W+018(X8)
0300 GOBACK

""" in text, text


def test_a_doubtful_call_of_a_cobol_program_is_doubtful_in_the_lists_too() -> None:
    text, _, _ = _call(enterprise_cobol(code="5830905C 58F031A4 4110A00E 05EF", constants="0000000040"))
    assert "\n Calls: runtime ? at 0222\n" in text, text


def test_the_time_of_a_cobol_program_may_end_at_any_look_at_the_clock(monkeypatch) -> None:
    """Behind the last statement stands no GOBACK: the reader adds it from what the compiler wrote down."""
    data, left = enterprise_cobol(code="FA3280107001"), [0]

    def over(self: limit.Limit) -> bool:
        left[0] -= 1
        return self.until is not None and left[0] < 0

    monkeypatch.setattr(limit.Limit, "over", over)
    for looks in range(40):
        left[0] = looks
        text = child.answer(data, "QTSTCOBL", "part", "QTSTCOBL", 0x222, "", 1000.0, 9000)["text"]
        assert "0222 " in text and "does not understand" not in text, (looks, text)


@pytest.mark.parametrize(("show", "line"), [("part", "\n0222 instructions 0222 MVC "), ("place", "\n>>->0222 instructions 0222 MVC ")], ids=["part", "place"])
def test_a_cobol_program_whose_time_is_over_is_told_as_far_as_it_was_read(show: str, line: str) -> None:
    told = child.answer(enterprise_cobol(), "QTSTCOBL", show, "QTSTCOBL", 0x230, "", 0.0, 9000)["text"]
    assert "\n? THE TIME of 0 seconds was over: from 0222 on the code stands as instructions\n" in told, told
    assert line in told and " constant\n" not in told, told


@pytest.mark.parametrize(("asked", "mask", "said"), [
    ("91805000", "1", "bit X'80' of byte(R5) is off"),  # TM, branch if ones: what stands behind it runs if not
    ("91035000", "7", "bits X'03' of byte(R5) are all off"),
    ("1233", "4", "R3 >= 0"),
    ("95F15000", "2", "byte(R5) <= C'1'"),
    ("D50350006000", "8", "bytes(R5, 4) != bytes(R6, 4)"),
], ids=["one-bit", "two-bits", "sign", "low-or-equal", "strings"])
def test_a_condition_is_told_for_what_stands_behind_the_branch(asked: str, mask: str, said: str) -> None:
    test = bytes.fromhex(asked)
    body = bytes.fromhex("90ECD00C") + test + bytes.fromhex(f"47{mask}0F0{4 + len(test) + 6:02X} 1A34 98ECD00C 07FE")
    program = Text(read_module(load_module({"QTSTMAIN": body})))
    assert f"if {said}:\n" in program.part("QTSTMAIN", 0, 9000)[0]


def _laid(size: int, pieces: dict[int, bytes], calls: dict[int, str] | None = None, addresses: tuple[int, ...] = ()) -> Text:
    """A program with one section of so many bytes and these pieces in it."""
    body = bytearray(size)
    for at, piece in pieces.items():
        body[at:at + len(piece)] = piece
    return Text(read_module(load_module({"QTSTMAIN": bytes(body)}, calls, addresses)))


def _code(text: str) -> bytes:
    """Instructions from offset 6 on, behind STM 14,12,12(13) and LR 12,15: a displacement from register 12 is the offset in the section."""
    return bytes.fromhex("90ECD00C 18CF" + text)


@pytest.mark.parametrize(("code", "data", "told"), [
    # LA 3,60, LA 4,8; loop: MVC 0(1,3),0(1), LA 3,1(3), LA 1,1(1), BCT 4,loop; CLC 60(3),70, BNE; CLI 63,C':', BNE
    ("4130C060 41400008 D20030001000 41303001 41101001 4640C00E D502C060C070 4770C02C 1BFF 957AC063 4770C036 1BFF 07FE",
     {0x60: "        ", 0x70: "ABC"}, ("if bytes(D0060, 3) = bytes(D0070, 3) (at first C'ABC'):", "if byte(D0063) (at first C' ') = X'7A' (C':'):")),
    # LA 0,60, LR 1,2, L 15,48(,1), BALR 14,15; CLI 60,C'*', BNE; MVC 0(8,3),68
    ("4100C060 1812 58F01030 05EF 955CC060 4770C01C 1BFF D2073000C068 07FE",
     {0x60: " " * 16}, ("if byte(D0060) (at first C' ') = X'5C' (C'*'):", "bytes(R3, 8) = bytes(D0068, 8) (at first 8 times C' ')")),
    # LA 1,60, ICM 1,8,5C, LA 0,8, SVC 93; CLI 60,C'Y', BNE
    ("4110C060 BF18C05C 41000008 0A5D 95E8C060 4770C01E 1BFF 07FE", {0x5C: "\x9f", 0x60: "        "}, ("TGET into &D0060, length 8, FULLSCR, NOWAIT (at first)", "if byte(D0060) (at first C' ') = C'Y':")),
    # LA 2,60, LA 3,8, LR 4,1, LA 5,8, MVCL 2,4; CLC 60(8),70, BNE
    ("4120C060 41300008 1841 41500008 0E24 D507C060C070 4770C022 1BFF 07FE",
     {0x60: "DEFAULT ", 0x70: "REPORT  "}, ("if bytes(D0060, 8) (at first C'DEFAULT ') = bytes(D0070, 8) (at first C'REPORT  '):",)),
    ("4110C060 0A23 07FE", {0x60: "\0\x8d\0\0READY"}, ("WTO 'READY' (at first)",)),
], ids=["a-loop", "get", "tget", "mvcl", "a-service"])
def test_a_value_that_may_have_changed_stands_with_its_place_and_as_the_first(code: str, data: dict[int, str], told: tuple[str, ...]) -> None:
    """An address in the run of data is loaded: how far what gets it writes is nowhere to be seen."""
    program = _laid(0x90, {0: _code(code)} | {at: ebcdic(text) for at, text in data.items()})
    part = program.part("QTSTMAIN", 0, 9000)[0]
    assert [one for one in told if one + "\n" not in part] == [], part
    if "D502" in code:
        assert "CLC   D0060(3),D0070  ; at first X'404040'; at first C'ABC'" in program.place("QTSTMAIN", 0x26, b"")


def test_a_field_whose_address_is_handed_on_has_only_a_first_value() -> None:
    # LA 1,64, L 15,6C, BALR 14,15; L 3,60, LTR 3,3, BNZ; and the list at 64 leads to 60
    code = _code("4110C064 58F0C06C 05EF 5830C060 1233 4770C01C 1BFF 07FE")
    part = _laid(0x70, {0: code, 0x64: (0x60).to_bytes(4, "big")}, {0x6C: "QTSTSUB"}, (0x64,)).part("QTSTMAIN", 0, 9000)[0]
    assert "call QTSTSUB(&D0060)\n" in part and "R3 = word(D0060) (at first 0)\n" in part


@pytest.mark.parametrize("code", [
    "D502C0603000 4770C012 1BFF 07FE",  # CLC 60(3),0(3), BNE
    "41100D01 D70710001000 D502C0603000 4770C01C 1BFF 07FE",  # before it XC 0(8,1),0(1) for storage that is not the program's
], ids=["only-compared", "beside-a-store-elsewhere"])
def test_a_literal_too_is_told_as_what_stands_there_at_first(code: str) -> None:
    """No way to a store can be ruled out: an address reckoned from an instruction in front of the place, or left in a register by a service, reaches it too."""
    program = _laid(0x68, {0: _code(code), 0x60: ebcdic("ABC")})
    assert "if bytes(D0060, 3) (at first C'ABC') = bytes(R3, 3):" in program.part("QTSTMAIN", 0, 9000)[0] and "D0060(3),0(R3)  ; at first C'ABC'" in program.place("QTSTMAIN", 0xC, b"")


def _file_block(dd: str) -> bytes:
    """A data control block as the DCB macro leaves it: GET, RECFM=FB, LRECL=80, BLKSIZE=800."""
    block = bytearray(88)
    for at, piece in {21: b"\0\0\1", 26: b"\x40", 28: b"\0\0\0\1", 36: b"\x90", 40: ebcdic(dd.ljust(8)), 48: b"\2", 50: b"\x48", 62: b"\x03\x20", 82: b"\0\x50"}.items():
        block[at:at + len(piece)] = piece
    return bytes(block)


def test_a_file_is_named_as_its_control_block_stands_at_first() -> None:
    # LA 2,80, MVC 28(8,2),E0; LA 1,80, L 15,48(,1), BALR 14,15: the DD name is another one when the GET runs
    code = _code("4120C080 D2072028C0E0 4110C080 58F01030 05EF 1BFF 07FE")
    program = _laid(0xE8, {0: code, 0x80: _file_block("SYSUT1"), 0xE0: ebcdic("OTHER   ")})
    part, place, overview = program.part("QTSTMAIN", 0, 9000)[0], program.place("QTSTMAIN", 0x18, b""), program.overview("QTSTPGM", float("inf"))[0]
    assert "GET SYSUT1 (at first), R0 = " in part and "A file is named by the DD name that its control block holds at first." in part
    assert "calls GET, file SYSUT1 (at first)" in place and "at first file SYSUT1 (GET RECFM=FB LRECL=80 BLKSIZE=800)" in place
    assert "Files, as their control blocks stand at first: SYSUT1 (GET " in overview and "GET, file SYSUT1 (at first)" in overview


@pytest.mark.parametrize(("store", "told"), [("4700 0000", " shared SYSTEMS (at first)"), ("92C0C062", ", scope set at run time (at first)")], ids=["untouched", "scope-stored"])
def test_the_scope_of_an_enq_is_told_only_where_no_instruction_writes_on_it(store: str, told: str) -> None:
    # LA 1,60, SVC 56, behind a NOP or MVI 62,X'C0'
    body = {0: _code(f"{store} 4110C060 0A38 1BFF 07FE"), 0x60: bytes.fromhex("FF08C800 00000070 00000070"), 0x70: ebcdic("QTSTNAME")}
    text = _laid(0x78, body, None, (0x64, 0x68)).part("QTSTMAIN", 0, 9000)[0]
    assert f"ENQ or RESERVE 'QTSTNAME' 'QTSTNAME'{told}" in text


STORES = {"MVHI": "E54CC0600007", "ASI": "EB01C060006A", "LAA": "EB34C06000F8", "CSY": "EB34C0600014", "STAM": "9B34C05C", "STMH": "EB34C05C0026", "STMY": "EB34C05C0090", "MVGHI": "E548C05C0007",
          "AGSI": "EB01C05C007A", "CDS": "BB24C05C", "CSG": "EB34C05C0030", "STGRL": "C43B0000002B", "CVDY": "E330C05C0026", "CVDG": "E330C054002E"}


@pytest.mark.parametrize("name", STORES)
def test_a_store_reaches_to_the_end_of_what_it_writes(name: str) -> None:
    """The load takes the last two of the bytes that the instruction writes, 62 and 63; LA adds one."""
    said = _laid(0x68, {0: _code(STORES[name] + "4850C062 41550001 07FE"), 0x54: b"\0\x07" * 8}).part("QTSTMAIN", 0, 9000)[0]
    assert "R5 = half(D0062)\n" in said and "R5 = R5 + 1\n" in said, said


def test_the_instruction_table_agrees_with_what_the_statements_say_of_storage_and_condition_code() -> None:
    """The statements were written from the definitions in the book, the table comes from a compiler: neither knows of the other."""
    table = {one.name: one for one in instructions._CODES.values()}
    wrong = []
    for name, (operands, says, code) in SAYS.items():
        one = table[name]
        storage = {operand: value for operand, (kind, value) in zip(operands, one.operands, strict=True) if kind == "@"}
        lengths = {SIZES[kind] for kind, operand, _ in TERM.findall(says) if kind in SIZES and (operand not in storage or storage[operand][2] is None)}
        if len(lengths) == 1 and one.length not in lengths:
            wrong.append(f"{name}: {one.length} bytes, said {lengths}")
        if "b" not in one.facts and code and "c" not in one.facts or "b" in one.facts and "c" in one.facts:
            wrong.append(f"{name}: condition code")
    assert wrong == []
    # a store whose length neither the table nor the instruction's own mask, register numbers or length field give: a register or the system says it, so all behind the place counts as open
    unknown = {one.name for one in table.values() if "s" in one.facts and any(k == "@" for k, _ in one.operands) and not one.length and one.name not in flow.MANY | dict.fromkeys(flow.MASKED)
               and not any(k == "@" and value[2] for k, value in one.operands)}
    assert unknown == {"CSST", "MVCDK", "MVCK", "MVCLE", "MVCLU", "MVCOS", "MVCP", "MVCRL", "MVCS", "MVCSK", "PFCR", "PLO", "QCTRI", "QPACI", "QSI", "STCPS", "STFLE"}


@pytest.mark.parametrize(("code", "told"), [
    ("1956 EC7800068076 4770C014 1BFF 07FE", "if R5 = R6:"),  # CR 5,6, CRJ 7,8,8, BNE
    ("1956 84780005 4770C012 1BFF 07FE", "if R5 = R6:"),  # CR 5,6, BRXH 7,8, BNE
], ids=["compare-and-jump", "index-jump"])
def test_a_jump_that_keeps_the_condition_code_is_not_taken_for_what_set_it(code: str, told: str) -> None:
    part = _laid(0x40, {0: _code(code)}).part("QTSTMAIN", 0, 9000)[0]
    assert told in part, part


@pytest.mark.parametrize(("code", "told", "not_told"), [
    ("41D0C060 98ECD00C 07FE", ("R14 to R12 = bytes(D006C, 60)", "goto the address in R14"), ("restore the caller's", "return")),  # LA 13,60, LM 14,12,12(13), BR 14
    ("58F0C0A8 05EF 07FE", ("call QTSTSUB", "goto the address in R14"), ("return",)),  # L 15,=V(QTSTSUB), BALR 14,15, BR 14
    ("50D0C064 41D0C060 58F0C0A8 05EF 58DD0004 98ECD00C 07FE", ("restore the caller's R14 to R12", "return"), ()),  # ST 13,64, LA 13,60, call, L 13,4(13), LM, BR 14
    ("50E0C060 58F0C0A8 05EF 58E0C060 07FE", ("call QTSTSUB", "return"), ()),  # ST 14,60, call, L 14,60, BR 14
], ids=["own-save-area", "after-a-call", "chained", "stored-and-fetched"])
def test_only_the_caller_s_registers_are_told_as_the_caller_s(code: str, told: tuple[str, ...], not_told: tuple[str, ...]) -> None:
    program = _laid(0xB0, {0: _code(code)}, {0xA8: "QTSTSUB"})
    part = program.part("QTSTMAIN", 0, 9000)[0].partition("(an entry)")[2]
    assert [one for one in told if one not in part] + [one for one in not_told if one in part] == [], part
    assert ("; returns" in program.place("QTSTMAIN", 0, b"", 0, 40)) == ("return" in told)


@pytest.mark.parametrize(("code", "statement", "service"), [
    # L 1,60, L 15,64, SLL 1,8, SRL 1,8, LA 0,132, SLL 0,24, OR 1,0, SVC 13; the same with the code from the caller's list
    ("5810C060 58F0C064 89100008 88100008 41000084 89000018 1610 0A0D", "ABEND U4093 with a dump (at first)", "ABEND U4093 (at first)"),
    ("58101000 58F0C064 89100008 88100008 41000084 89000018 1610 0A0D", "ABEND, code in R1", "ABEND"),
], ids=["from-the-program", "from-the-caller"])
def test_an_abend_is_told_with_its_code_where_the_program_holds_it(code: str, statement: str, service: str) -> None:
    program = _laid(0x68, {0: _code(code), 0x60: (4093).to_bytes(4, "big") + (112).to_bytes(4, "big")})
    assert f"  0020 {statement}" in program.part("QTSTMAIN", 0, 9000)[0].splitlines() and f" {service}: QTSTMAIN+20\n" in program.overview("QTSTPGM", float("inf"))[0]
    assert f"SVC   13  ; {service}\n" in (place := program.place("QTSTMAIN", 0x20, b""))
    assert ("\n   D0060 at first F'4093'  ; read by 0006\n" in place) == ("U4093" in service), place


def test_a_text_that_ends_where_the_program_goes_on_is_told_without_the_instructions() -> None:
    """The bytes of the MVC behind the key word are characters too: K, blanks and a dollar sign."""
    code = bytes.fromhex("90ECD00C 18CF 4120C014 4110C014 47F0C022") + bytes(2) + ebcdic("TYPE PASSWORD:") + bytes.fromhex("D24040405BC1 07FE")
    program = _laid(0x30, {0: code})
    texts = program.overview("QTSTPGM", float("inf"))[0], program.part("QTSTMAIN", 0, 9000)[0], program.place("QTSTMAIN", 0x22, b"")
    assert "'TYPE PASSWORD:'\n" in texts[0] and "R2 = &D0014 (there at first: C'TYPE PASSWORD:')\n" in texts[1] and not any("*" in text for text in texts), texts


def test_a_displayed_item_in_the_program_has_only_a_first_value() -> None:
    """The first item stands in WORKING-STORAGE inside the module, behind the table; the second is a literal in front of it."""
    start, table = 0x120, 0x200
    # L 8,12C(,9), MVC 0(8,8),16(8), L 3,5C(,9), L 15,2C(,3), LARL 1,list, BALR 14,15, BR 14
    code = bytes.fromhex("5880912C D20780008010 5830905C 58F0302C C01000000037 05EF 07FE")
    items = b"\x01" + bytes.fromhex("4008 0000 0900 012C 0000") + bytes.fromhex("4004 0000 0800 0000 0000") + b"\xff"
    program = _laid(0x400, {
        0: b"\x47\xf0\xf0\x70\0" + ebcdic("CEE"), 0x40: table.to_bytes(4, "big"), 0x4C: start.to_bytes(4, "big"), 0x70: bytes.fromhex("58E0F04C 58F0F0F0 07FF"), 0xFC: (0x1E0).to_bytes(4, "big"),
        start: code, start + 18 + 2 * 0x37: items, 0x1E0: ebcdic("DONE"), table + 0x48: ebcdic("3TGT"), table + 0x68: (0x100).to_bytes(4, "big"), table + 0x84: (0x140).to_bytes(4, "big"),
        table + 0x12C: (0x380).to_bytes(4, "big"), 0x380: ebcdic("NOT RUN ")}, {0xF0: "QTSTINIT"}, (0x40, 0x4C, 0xFC, table + 0x12C))
    assert "DISPLAY D0380(8) at first C'NOT RUN ', C'DONE'" in program.part("QTSTMAIN", 0, 9000)[0]


@pytest.mark.parametrize("lengths", [(), (0xFFFFFFF0, 0xFFFFFFF0)], ids=["whole", "damaged-lengths"])
def test_the_fields_of_a_cobol_program_are_told_with_what_sets_them(lengths: tuple[int, ...], monkeypatch) -> None:
    """A length that the program states of itself costs no time beyond what the program holds."""
    monkeypatch.setattr(program_text, "READ_MAX_S", 10.0)
    text, _, _ = _call(cobol_program(*lengths), show="place", offset="15E")
    assert ">>  0158 AP    WS+10(4),WS+20(3)" in text and "\nWS+10: set by 0158.\nWS+20: set by 0152.\nNot among those that set" in text


def test_every_process_tells_a_program_in_the_same_words() -> None:
    """Python orders its sets by a number that each process draws; the paragraph has three ways back."""
    first, second = (_call(cobol_program(), show="part", section="QTSTCOB")[0] for _ in range(2))
    assert first == second and "goes on at L0134, L0142, L0150" in first


@pytest.mark.parametrize(("data", "code"), [
    (failing_program()[:-1], "program_not_whole"),
    (failing_program()[:-24], "program_not_whole"),  # only the last record is missing, at the edge of one
    (failing_program()[:60], "program_not_whole"),
    (b"\x02" + ebcdic("ESD") + bytes(76), "not_a_program"),
    (ebcdic("//JOB CARD".ljust(80)), "not_a_program"),
    (overlay(relocated=True), "not_a_program"),
    (overlay(relocated=False), "not_a_program"),
    (load_module({"QTSTHUGE": MAIN}).replace(len(MAIN).to_bytes(3, "big"), (5 << 20).to_bytes(3, "big"), 1), "program_too_large"),
], ids=["a-byte-short", "last-record-missing", "cut-in-the-names", "object-deck", "text", "overlay-with-addresses", "overlay", "too-large"])
def test_a_member_that_is_no_whole_load_module_is_refused(data: bytes, code: str) -> None:
    text, result, _ = _call(data)
    assert result["isError"] and text == f"{code}: {program_text.MESSAGES[code]}"


@pytest.mark.parametrize(("entry", "code"), [
    (DatasetAttributes("online", "FB", 80, 27920, "PO"), "not_a_program"),
    (DatasetAttributes("online", "U", 0, 32760, "PS"), "not_a_program"),
    (DatasetAttributes("not_online"), "not_online"),
], ids=["text-library", "no-library", "migrated"])
def test_nothing_is_transferred_that_the_library_s_entry_rules_out(entry: DatasetAttributes, code: str) -> None:
    text, result, backend = _call(failing_program(), entry)
    assert result["isError"] and text.startswith(f"{code}: ") and [name for name, *_ in backend.calls] == ["describe_dataset", "close"]


@pytest.mark.parametrize(("data", "member", "whole", "said"), [
    (program_object(4, failing_program()), "QTSTPGM", True, "QTSTPGM: a program object (format 4) of 106 bytes in 2 sections.\nEntry: QTSTMAIN.\n"),
    (program_object(2, failing_program(), names={"QTSTPGM": 0, "QTSTTAB": 0x3A}), "QTSTTAB", True, (
        "\nEntry: QTSTTAB, by the object's own list of names. QTSTTAB is an alias; the program's own name, QTSTPGM, is entered at QTSTMAIN.\n")),
    (_FORMAT_5, "QTSTPGM", False, ("QTST.LOAD(QTSTPGM) was not read: it is a program object of format 5; only formats 1 to 4 are read. Look for its source or its "
                        "compile listing; AMBLIST lists it, which a person has to run.\n")),
], ids=["read", "alias", "refused"])
def test_a_program_of_a_program_library_is_told_or_why_it_is_not(data: bytes, member: str, whole: bool, said: str) -> None:
    text, result, _ = _call(data, dataclasses.replace(LOAD, dsorg="PO-E"), member)
    assert said in text and not result["isError"] and result["structuredContent"] == ({"truncated": False} if whole else _NOT_TOLD)


@pytest.mark.parametrize("asked", [
    {"show": "listing"}, {"offset": "12"}, {"show": "place"}, {"show": "place", "offset": "0x12"}, {"show": "part", "bytes_at_psw": "00"},
    {"show": "part", "section": "A B"}, {"show": "part", "section": "A" * 129}, {"member": "A*"}, {"show": "place", "offset": "12", "complete": "yes"}, {"complete": "all"}, {"complete": "2-p0.0-12"}, {"complete": "2-c0.0-0123abcd"},
], ids=lambda asked: "-".join(asked.values())[:20])
def test_a_request_in_another_form_reaches_no_server(asked: dict[str, str]) -> None:
    text, result, backend = _call(failing_program(), **asked)
    assert result["isError"] and text.startswith("invalid_params: ") and backend.calls == []


@pytest.mark.parametrize("before", [0, 50, 55, 61])
def test_a_password_in_a_program_is_not_shown_wherever_a_line_ends(before: int) -> None:
    """A line of data holds 64 bytes, so the value can stand on the line behind its key word."""
    data = failing_program(QTSTJCL=ebcdic("X" * before + " PASSWORD=ZQ7KEY9,CLASS=A".ljust(110) + '{"password": "one token ZQ7KEY9"}'.ljust(64)))
    text, _, _ = _call(data, show="part", section="QTSTJCL")
    assert "ZQ7" not in text and "KEY9" not in text and "CLASS=A" in text


IN_FRONT = ('"name": ', '"token": ', "'password' = ", '"pass": "x" ')
# The value of the key holds the word that the rule behind it starts with, or is the option in between.
LED_ON = ('"secret": "curl" -u BOB:QXJZ1 h', '"pw": "PASSWORD("QXJZ1)', '"pw": "PASSWORD( a" QXJZ1)', 'sshpass "pw": -p QXJZ1')


@pytest.mark.parametrize("behind", [*redaction.OF_OTHER_RULES, ""])
def test_no_rule_for_a_program_shows_what_another_hides(behind: str) -> None:
    for text in (key + behind for key in IN_FRONT) if behind else LED_ON:
        data = failing_program(QTSTJCL=ebcdic(text.ljust(64)))
        assert "QXJZ" not in _call(data, show="part", section="QTSTJCL")[0], text


def test_a_program_that_tells_of_its_second_pass_hides_no_word_of_it() -> None:
    """The same words as a phrase, whose operand stands on the line before, stay hidden."""
    data = failing_program(QTSTDATA=ebcdic('SECOND PASS: READ THE FILE {"pass": true}'.ljust(64) + "ALU QTST PHRASE('NOW ".rjust(64) + "FIRST PASS: SORT THE FILE')".ljust(64)))
    text = _call(data, show="part", section="QTSTDATA")[0]
    assert 'SECOND PASS: READ THE FILE {"pass": true}' in text and "FIRST PASS: " in text and "SORT" not in text


# CLC 0(8,5),VALUE; L 3,VALUE; LH 4,VALUE; MVC 0(8,4),VALUE; LA 1,VALUE; LA 1,the message, SVC 35; L 1,VALUE, SVC 13; the message with the value in it.
VALUE_USED = bytes.fromhex("90ECD00C 05C0 D5075000C033 5830C033 4840C033 D2074000C033 4110C033 4110C026 0A23 5810C033 0A0D 0000 00160000") + ebcdic(
    "PASSWORD=ZQ7KEY9J" + "     ")


def test_a_value_behind_a_key_word_is_shown_in_no_way() -> None:
    remark = ebcdic("PASSWORD=ZQ7KEY9J")
    origin = b"\x08\0\x01\x26\x36\x0c" + bytes([len(remark)]) + remark
    program = Text(read_module(b"\x80" + bytes([len(origin) + 1]) + origin + load_module({"QTSTMAIN": VALUE_USED, "QTSTTAB": TABLE})))
    texts = [program.overview("QTSTPGM", float("inf"))[0], program.part("QTSTMAIN", 0, 9000)[0],
             *(program.place("QTSTMAIN", at, b"") for at in range(6, 0x46, 2))]
    there = ebcdic("ZQ7KEY9J")
    shown = {there[at:at + 2].hex().upper() for at in range(7)} | {"ZQ", "Q7", "7K", "KE", "EY", "Y9", "9J"} | {
        str(int.from_bytes(there[:n], "big", signed=signed)) for n in (2, 4) for signed in (True, False)}
    assert [(piece, text) for text in texts for piece in shown if piece in text] == []
    assert all("Hidden as possible secrets, for the word in front of them: bytes 0039 to 0040." in text for text in texts)
    assert "WTO 'PASSWORD=********'" in texts[0] and " ABEND: QTSTMAIN+28" in texts[0]  # no code made of asterisks
    assert "R3 = word(D0039) (at first C'****')\n  0010 R4 = half(D0039) (at first C'**')" in texts[1]
    assert "bytes(R4, 8) = bytes(D0039, 8) (at first 8 times X'5C'" in texts[1] and "L     R3,D0039  ; at first C'****'" in texts[2]
    for guess in (there, bytes(8)):  # an answer would tell a value that somebody tries
        assert "The bytes given were not compared: some of those" in program.place("QTSTMAIN", 0x39, guess)


# As compilers of C begin and end a function. QTSTMAIN: by the mark CEE, and with room for its frame from the routine at R12+31C, which comes back behind a word.
# QTSTSUB: C++, entered behind the mark. The third by the mark of XPLINK, where it is entered behind 16 bytes.
_OF_C = load_module({
    "QTSTMAIN": bytes.fromhex("47F0F024 01C3C5C5 000000A0 00000A48 47F0F001 58F0C31C 184E 05EF 00000000 47F0F034 90E5D00C 58E0D04C 5500C314 4720F014"
                              "50D0E004 18DE 0530 58F0301C 4DE0F010 47000000 58D0D004 58E0D00C 9825D01C 051E 0707 00000060 00000000"),
    "QTSTSUB": bytes.fromhex("47F0F001 01C3C5C5 00000080 00000A48 90E5D00C 1BFF 98E5D00C 47F0E004"),
    "QTSTXPL": bytes(2) + bytes.fromhex("00C300C500C500F1 00000000 00000080 1838 0D76 0700 1812 47F07004"),
}, addresses=(0x58,))


def test_functions_of_c_are_followed_from_their_marks_to_their_return() -> None:
    program = Text(read_module(_OF_C))
    main, sub, by_xplink = (program.part(name, 0, 9000)[0].split("(at first) behind a service")[1] for name in ("QTSTMAIN", "QTSTSUB", "QTSTXPL"))
    assert "\n  001A call the address in R15 (it stands at R12+31C)\n L0020 goto L0034\n" in main and "\n  0040 call QTSTSUB+10\n  0048 R13 = " in main and "\n  0054 return" in main
    assert "\n  0010 save the caller's R14 to R5\n  0014 R15 = 0\n" in sub and "\n  001A goto R14+4" in sub
    assert "\n  0012 R3 = R8\n  0014 call the address in R6\n  0018 R1 = R2\n  001A return" in by_xplink
    assert not re.search("(?m)^[?]|SVC|CEE'", main + sub + by_xplink), "the marks and lengths are no instructions, and all others are reached"
    assert "Its functions are called by XPLINK of Language Environment. At the entry R1 to R3 hold" in program.part("QTSTXPL", 0, 9000)[0]
    place = program.place("QTSTMAIN", 0x54, b"")
    assert "\n->  0054 BALR  R1,R14  ; returns\n" in place and "0054 BALR cannot end with S0C7" in place
    assert json.loads(links.told(program, float("inf"))[0])["sections"][0]["links"] == [["CALL", "QTSTSUB+10", "", 0x40, True, "here"]]


def test_text_behind_a_call_that_does_not_come_back_is_no_instruction() -> None:
    body = bytes.fromhex("90ECD00C 05C0 18F5 05EF") + ebcdic("PASSWORD=ZQ7KEY9J") + bytes(9)
    text = _call(load_module({"QTSTMAIN": body}), show="place", offset="13")[0]
    assert "No instruction is known there" in text and "    0008 BALR" in text and "E9D8" not in text and "Hidden as possible secrets, for the word in front of them: bytes 0013 to 001A. An asterisk" in text


def test_a_value_that_looks_like_instructions_is_not_taken_for_them() -> None:
    """Nothing leads to the value, which reads as two STs, nor to the instructions behind it, one of which seems to jump there."""
    body = bytes.fromhex("90ECD00C 05C0 98ECD00C 07FE") + b"\0" + ebcdic("PASSWORD=&-&-&-&-") + bytes.fromhex("1B33 4780C010 5030D008 07FE")
    text = _call(load_module({"QTSTMAIN": body}), show="place", offset="16")[0]
    assert "No instruction is known there" in text and "? 001E SR    R3,R3" in text and "? 0016" not in text


def test_a_password_in_ascii_is_not_shown_and_instructions_that_give_the_letters_are_told() -> None:
    """TM 119(7),16 holds the letters pw, and the byte behind the next one the sign =. A text does not have what is no character between them."""
    text = _call(failing_program(QTSTDATA=b" password=ZQ7KEY9;".ljust(40)), show="part", section="QTSTDATA")[0]
    assert "X'2070617373776F72643D5C5C5C5C5C5C5C3B" in text and "bytes 000A to 0010." in text
    text = _call(load_module({"QTSTMAIN": bytes.fromhex("90ECD00C 05C0 91107077 1B3D 47F0C00E 00000000 98ECD00C 07FE")}), show="part")[0]
    assert "  000A R3 = R3 - R13\n  0014 restore" in text and "Hidden" not in text


def test_an_instruction_behind_a_key_word_is_told_as_it_stands() -> None:
    """The text of the WTO ends in PASSWORD: and the program goes on right behind it."""
    data = load_module({"QTSTMAIN": ASKING})
    part, place = _call(data, show="part")[0], _call(data, show="place", offset="22", bytes_at_psw="4110C02A0A01")[0]
    assert "WTO 'TYPE THE PASSWORD:" in part and "WAIT for the ECB at &D0030" in part
    assert "The bytes given stand at this place." in place and "->  0022 LA    R1,D0030" in place and "Hidden" not in part + place


def test_a_cobol_program_hides_the_value_behind_a_key_word_and_not_the_statements() -> None:
    """One key word stands in front of the constant of the first MOVE, one right in front of the first instruction."""
    data = enterprise_cobol()
    for behind in (ebcdic("REPORT01DONE"), bytes.fromhex("18D158C0")):
        at = data.index(behind)
        data = data[:at - 9] + ebcdic("PASSWORD=") + data[at:]
    asked: tuple[dict[str, str], ...] = ({}, {"show": "part", "section": "QTSTCOBL"}, {"show": "place", "offset": "200", "bytes_at_psw": "18D158C090E8"}, {"show": "place", "offset": "228"})
    overview, part, at_start, move = (_call(data, **one)[0] for one in asked)
    clean = _call(enterprise_cobol(), show="part", section="QTSTCOBL")[0]
    assert "REPORT01" in clean and [line for line in clean.splitlines() if line not in part and "REPORT01" not in line and "DONE" not in line] == []
    assert [text for text in (overview, part, at_start, move) if "REPORT" in text or "D9C5D7" in text or "bytes 0120 to 012B." not in text] == []
    assert "The bytes given stand at this place." in at_start and "0222 MOVE ALL '*' TO W+020(X8)" in part


def test_an_address_behind_a_key_word_is_told_as_it_stands() -> None:
    body = bytes.fromhex("07FE0000") + ebcdic("PASSWORD   :") + (0x4C).to_bytes(4, "big") + bytes(0x38) + bytes.fromhex("90ECD00C 98ECD00C 07FE")
    text, _, _ = _call(load_module({"QTSTMAIN": body}, addresses=(0x10,)), show="place", offset="10")
    assert "D0010 at first A(D004C)" in text and "Hidden" not in text
    body = body.replace((0x4C).to_bytes(4, "big"), ebcdic("ZQ7K"), 1)  # no address: a value, whatever the record says
    assert "E9D8" not in _call(load_module({"QTSTMAIN": body}, addresses=(0x10,)), show="place", offset="10")[0]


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


@pytest.mark.parametrize(("limit", "programs"), [
    (str(512 << 20), 1), (str(1 << 30), 2), (str(2 << 30), 4), (str(64 << 30), 4), (str(64 << 20), 1), ("max", 1), (None, 1),
], ids=["512Mi", "1Gi", "2Gi", "64Gi", "64Mi", "no-limit", "no-file"])
def test_the_pods_memory_says_how_many_programs_are_read_at_once(limit: str | None, programs: int, tmp_path) -> None:
    if limit is not None:
        (tmp_path / "memory.max").write_text(limit + "\n")
    assert program_text.at_once(tmp_path / "memory.max") == programs


def test_a_slow_transfer_ends_with_the_time_of_its_call(monkeypatch) -> None:
    ends: list[float] = []
    stream = MockZosBackend.stream_dataset

    def seen(self: MockZosBackend, *args: Any, deadline: float, **more: Any) -> Any:
        ends.append(deadline - time.monotonic())
        return stream(self, *args, deadline=deadline, **more)

    monkeypatch.setattr(MockZosBackend, "stream_dataset", seen)
    monkeypatch.setattr(program_text, "READ_MAX_S", 3.0)
    _call(failing_program())
    assert len(ends) == 1 and ends[0] <= 3.0


@pytest.mark.parametrize("programs", [1, 2])
def test_programs_are_read_beside_each_other_up_to_that_number_and_never_mixed(programs: int, monkeypatch) -> None:
    here, most, turn, met = 0, 0, threading.Lock(), threading.Event()

    def read_apart(data: bytes, *_: Any, **__: Any) -> dict[str, Any]:
        nonlocal here, most
        with turn:
            here += 1
            most = max(most, here)
            if here == 2:
                met.set()
        met.wait(0.3)
        with turn:
            here -= 1
        return {"text": f"program {data.decode()}", "whole": True}

    monkeypatch.setattr(program_text, "READERS", threading.BoundedSemaphore(programs))
    monkeypatch.setattr(program_text, "read_apart", read_apart)
    with ThreadPoolExecutor(3) as pool:
        said = [text for text, _, _ in pool.map(_call, [b"ONE", b"TWO", b"THREE"])]
    assert most == programs and ["program ONE" in said[0], "program TWO" in said[1], "program THREE" in said[2]] == [True] * 3


@pytest.mark.parametrize(("then", "readings", "said"), [
    ({}, 1, "read"),
    ({"zapped": True}, 2, "read"),  # the directory entry stays the same
    ({"refused": True}, 1, "not_found: "),
    ({"asked": {"show": "part"}}, 2, "read"),
    ({"member": "OTHER"}, 2, "read"),
    ({"over": {"user": "u2"}}, 2, "read"),
    ({"over": {"host": "h2"}}, 2, "read"),
    ({"over": {"systems": ("SYSA",)}, "meta": {"rosetta/system": "SYSA"}}, 2, "read"),
    ({"later": program_text.KEPT_S}, 2, "read"),
    ({"logon": LogonFailed("no")}, 2, "read"),
    ({"first": {"text": "read", "whole": False}}, 2, "read"),
    ({"first": {"code": "program_too_large"}}, 2, "read"),
    ({"slow": True}, 2, "read"),
    ({"room": 3}, 2, "read"),
    ({"room": 7, "between": b"TWO"}, 3, "read"),
], ids=["same", "zapped", "refused-now", "other-question", "other-member", "other-user", "other-host", "other-system", "later", "logon-refused", "cut", "failed", "out-of-time", "no-room", "room-taken"])
def test_a_text_is_used_again_only_after_z_os_sent_the_same_program_to_the_same_user(then: dict[str, Any], readings: int, said: str, monkeypatch) -> None:
    now, answers = [0.0], [then.get("first", {"text": "read", "whole": True}), {"text": "read", "whole": True}]
    began: list[bytes] = []

    def read_apart(data: bytes, *_: Any, **__: Any) -> dict[str, Any]:
        began.append(data)
        now[0] += program_text.READ_MAX_S * program_text.BEGIN_SHARE if then.get("slow") else 0
        return answers[min(len(began) - 1, 1)]

    monkeypatch.setattr(program_text, "KEPT", program_text.Kept(then.get("room", 1000), clock=lambda: now[0]))
    monkeypatch.setattr(program_text, "read_apart", read_apart)
    _call(b"ONE")
    if "between" in then:
        _call(then["between"])
    now[0] += then.get("later", 0)
    if "logon" in then:
        assert _call(b"ONE", errors={"connect": then["logon"]})[0].startswith("logon_failed: ")
    text, _, backend = _call(b"0NE" if then.get("zapped") else b"ONE", member=then.get("member", "QTSTPGM"), over=then.get("over"), meta=then.get("meta"),
                             errors={"stream_dataset": SourceNotFound("no")} if then.get("refused") else None, **then.get("asked", {}))
    assert said in text and len(began) == readings and [call[0] for call in backend.calls].count("stream_dataset") == 1


# --- the call map (ADR-0033) ------------------------------------------------------------------------------------

MAP = "zos_program_map"
OTHER = "QTST.OTHER"


def _caller(*names: str, dd: str = "", inside: bool = False) -> bytes:
    """An assembler program that calls each of these by a V-type constant, and, with `inside`, its own second section by an address."""
    count = len(names) + inside
    at = (6 + 6 * count + 6 + 3) // 4 * 4
    code = "90ECD00C 05C0" + "".join(f"58F0C{at - 6 + 4 * n:03X} 05EF" for n in range(count)) + "98ECD00C 07FE"
    body = bytes.fromhex(code).ljust(at, b"\0") + bytes(4 * len(names)) + ((at + 4 * count).to_bytes(4, "big") if inside else b"")
    sections = {"MAIN": body, **({"INNER": bytes.fromhex("90ECD00C 07FE 0000")} if inside else {}), **({"FILES": _file_block(dd)} if dd else {})}
    return load_module(sections, {at + 4 * n: name for n, name in enumerate(names)}, (at + 4 * len(names),) if inside else ())


def _linker(name: str) -> bytes:
    """LA 15,parameters; SVC 6; LM, BR 14; the parameters begin with the address of the name."""
    body = bytes.fromhex("90ECD00C 05C0 41F0C00E 0A06 98ECD00C 07FE 0000 0000001C 00000000") + ebcdic(name.ljust(8))
    return load_module({"MAIN": body}, addresses=(0x14,))


_LOST = enterprise_cobol(code="5830905C 58F031A4 4110A00E 05EF", constants="0000000040")  # a run-time routine that the reader does not know

# STM, BALR 12,0; L 15,A(INNER), BALR 14,15; LA 15,parameters, SVC 6: LINK by the name INNER; LM, BR 14; A(INNER), the parameters, the name; INNER.
_TWO_WAYS = load_module({"MAIN": bytes.fromhex("90ECD00C 05C0 58F0C012 05EF 41F0C016 0A06 98ECD00C 07FE 0000002C 00000024 00000000") + ebcdic("INNER   "),
                         "INNER": bytes.fromhex("90ECD00C 07FE 0000")}, addresses=(0x18, 0x1C))
# A CALL by the run-time routine that looks for a name, QTSTB, when the program runs; a section of that name stands in the module.
_DYNAMIC = enterprise_cobol(code="D203D1C0A00E D203D1C8A00E 4120A012 5020D1C4 4110D1C0 5830905C 58F03100 05EF", constants="00000000" + ebcdic("QTSTB   ").hex(),
                            beside={"QTSTB": bytes.fromhex("90ECD00C 07FE 0000")})


class _Directories(MockZosBackend):
    """A list of the names that begin with a prefix is whole, also where that of the library is cut, unless `LIBRARY(PREFIX` has one of its own."""

    chart: Any = None  # of the map that was read over it

    def list_members(self, library: str, prefix: str | None, *, until: float | None = None) -> MemberListing:
        listing: Any = super().list_members(library, prefix)
        if own := self._listings.get(f"{library}({prefix}"):
            listing = own
            if isinstance(own, Exception):
                raise own
            return listing
        rows = tuple(MemberRow(name[len(library) + 1:-1]) for name in self._datasets if prefix and name.startswith(f"{library}({prefix}"))
        return MemberListing("load", rows, len(rows), 0, False) if prefix else listing

    def stream_dataset(self, dataset: str, member: str | None, *how: Any, **more: Any) -> StreamEnd:
        if isinstance(fault := self._datasets.get(f"{dataset}({member})"), Exception):
            if isinstance(fault, OSError):  # the session broke
                self._errors["describe_dataset"] = fault
            raise fault
        return super().stream_dataset(dataset, member, *how, **more)


def _map(programs: dict[str, bytes | Exception], caller: str = "", listings: dict[str, MemberListing] | None = None, attributes: dict[str, DatasetAttributes] | None = None,
         config: bridge.FTPConfig | None = None, over: dict[str, Any] | None = None, member: str = "QTSTA", **asked: Any) -> tuple[str, dict[str, Any], _Directories]:
    """The connector's answer over these members, `LIBRARY(MEMBER)` or a name in LIBRARY, each library with its directory."""
    whole = {name if "(" in name else f"{LIBRARY}({name})": data for name, data in programs.items()}
    held: dict[str, list[MemberRow]] = {LIBRARY: [], OTHER: []}
    for name in whole:
        held[name.partition("(")[0]].append(MemberRow(name.partition("(")[2][:-1]))
    backend = _Directories(datasets=whole, attributes={LIBRARY: LOAD, OTHER: LOAD, **(attributes or {})},
                             listings={**{name: MemberListing("load", tuple(rows), len(rows), 0, False) for name, rows in held.items()}, **(listings or {})})
    cfg = config or bridge.FTPConfig(**{"host": "h", "user": "u", "password": "p", "library_allowlist": (LIBRARY, OTHER), "program_reader": True, "program_map": True, **(over or {})})
    reply = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": MAP, "arguments": {"library": LIBRARY, "member": member, **asked}, **({"_meta": {"rosetta/audit-tag": caller}} if caller else {})}}, cfg, lambda _: backend)
    assert reply is not None
    text = reply["result"]["content"][0]["text"]
    backend.chart = _set_aside(reply["result"], whole="not followed" not in text and "Not searched" not in text)
    return text, reply["result"], backend


def _set_aside(result: dict[str, Any], whole: bool) -> chart.Chart | None:
    """The chart of a map, taken out of its answer, as the agent takes it. It is complete only where the text of the map leaves nothing open."""
    if (given := result.get("structuredContent", {}).pop("chart", None)) is None:
        return None
    made = chart.Chart.of(given)
    assert made is not None, given
    assert made.lacks or whole and not result["structuredContent"]["truncated"], made.text
    return made


def _drawing(made: chart.Chart | None) -> tuple[dict[str, str], list[str]]:
    """What a reader sees: each box by its kind of border, and the arrows between the words of the boxes."""
    assert made is not None
    kinds = {'[["': "start", '["': "program", '(["': "red"}
    boxes = {number: (words.replace("<br/>", ", "), kinds[form]) for number, form, words in re.findall(r'^n(\d+)(\(\["|\[\["|\[")(.*?)"', made.text, re.MULTILINE)}
    arrows = re.findall(r'^n(\d+) (-->|-\.->)(?:\|"(.*)"\|)? n(\d+)$', made.text, re.MULTILINE)
    return dict(boxes.values()), [f"{boxes[start][0]} {line}{f' {says}' if says else ''} {boxes[end][0]}" for start, line, says, end in arrows]


def _read_of(backend: MockZosBackend) -> list[str]:
    return [f"{call[1]}({call[2]})" for call in backend.calls if call[0] == "stream_dataset"]


def test_a_map_says_who_calls_whom_and_what_it_could_not_follow() -> None:
    cics = enterprise_cobol(code="D20D8000A00ED2078018A000" + cobol_call("41208000", "41208018"), constants="0E0280000700000000F0F0F3F0F6F04040", called="DFHEI1")
    sql = enterprise_cobol(code="D2278000A00E" + cobol_call("41208000", "4120A000", "41208028"), called="DSNHLI",
                           constants="00280000001E" + ebcdic("QTSTDB2 ").hex() + 8 * "01" + "0001" + 24 * "0" + "0059 0003")
    text, result, backend = _map({"QTSTA": enterprise_cobol(still=200), f"{OTHER}(QTSTSUB)": _caller("QTSTEND", "NOWHERE", dd="PAYIN", inside=True),
                                  f"{OTHER}(QTSTEND)": _caller("QTSTA", "QTSTCICS", "QTSTSQL"), "QTSTCICS": cics, "QTSTSQL": sql}, libraries=[OTHER])
    assert text[text.index("Call map"):text.index("\n--- END")] == """\
Call map of QTST.LOAD(QTSTA). Programs read: 5. Libraries for the programs that are called, in this order: QTST.LOAD, QTST.OTHER.
It shows what stands in the load modules, not what ran. A number behind -> is the program below with that number. ? marks what is not certain: of a call by a field, only the names are told that the program itself puts there; of a name left open, the binder put no address there, and the program is looked for by its name. 'Called by' counts the programs of this map only, with ? where only such calls lead there; no other program was searched for callers.
1. QTSTA in QTST.LOAD, called by 3 ?. Sections: QTSTCOBL
   CALL QTSTSUB, left open, at QTSTCOBL+0248 ? -> 2
   Files of QTSTCOBL by DD name: QTSTIN (INPUT1, sequential, record 80, not used)
   Names it needs from outside, with no call seen: QTSTINIT
2. QTSTSUB in QTST.OTHER, called by 1 ?. Sections: MAIN, INNER, FILES
   CALL QTSTEND, left open, at MAIN+000A ? -> 3
   CALL NOWHERE, left open, at MAIN+0010 ? -> not followed: not in the libraries searched
   CALL INNER at MAIN+0016 -> in this program
   Files of FILES by DD name: PAYIN (GET RECFM=FB LRECL=80 BLKSIZE=800)
3. QTSTEND in QTST.OTHER, called by 2 ?. Sections: MAIN
   CALL QTSTA, left open, at MAIN+000A ? -> 1
   CALL QTSTCICS, left open, at MAIN+0010 ? -> 4
   CALL QTSTSQL, left open, at MAIN+0016 ? -> 5
4. QTSTCICS in QTST.LOAD, called by 3 ?. Sections: QTSTCOBL
   CICS LINK REPORT01 by W+018(X8), moved there at 0222 at QTSTCOBL+022E ? -> not followed: not in the libraries searched
   Names it needs from outside, with no call seen: QTSTINIT
   Run-time library, CICS or DB2, not followed: DFHEI1
5. QTSTSQL in QTST.LOAD, called by 3 ?. Sections: QTSTCOBL
   DB2: DBRM QTSTDB2, OPEN at QTSTCOBL+0222 ?; the tables stand in the DBRM and in DB2, not in the program
   Names it needs from outside, with no call seen: QTSTINIT
   Run-time library, CICS or DB2, not followed: DSNHLI"""
    assert not result["isError"] and result["structuredContent"] == {"truncated": False}
    assert _read_of(backend) == [f"{LIBRARY}(QTSTA)", f"{OTHER}(QTSTSUB)", f"{OTHER}(QTSTEND)", f"{LIBRARY}(QTSTCICS)", f"{LIBRARY}(QTSTSQL)"]
    assert [call for call in backend.calls if call[0] == "list_members"] == [("list_members", LIBRARY, None), ("list_members", OTHER, None)]
    made: Any = backend.chart
    boxes, arrows = _drawing(made)
    assert boxes == {"QTSTA": "start", "QTSTSUB": "program", "QTSTEND": "program", "QTSTCICS": "program", "QTSTSQL": "program", "NOWHERE, not found": "red", "REPORT01, not found": "red"}
    assert arrows == ["QTSTA -.-> ? QTSTSUB", "QTSTSUB -.-> ? QTSTEND", "QTSTSUB -.-> ? NOWHERE, not found", "QTSTEND -.-> ? QTSTA", "QTSTEND -.-> ? QTSTCICS", "QTSTEND -.-> ? QTSTSQL",
                      "QTSTCICS -.-> CICS LINK ? REPORT01, not found"]
    assert made.title == f"{LIBRARY}(QTSTA)" and "- 2 called programs not found, not read or not known, so" in made.head and "needed from outside a program, with no call seen: QTSTINIT (QTSTA)" in made.head


@pytest.fixture
def _in_this_process(monkeypatch) -> list[str]:
    """Programs are read without a process of their own; the names in the order in which they are."""
    read: list[str] = []

    def read_apart(data: bytes, order: dict[str, Any], within_s: float, **_: Any) -> dict[str, Any]:
        read.append(order["name"])
        return child.answer(data, **order, seconds=within_s)

    monkeypatch.setattr(program_text, "read_apart", read_apart)
    return read


_CUT, _PARTLY = MemberListing("load", (MemberRow("AAA"),), 1, 0, True), MemberListing("load", (MemberRow("AAA"),), 2, 1, False)
_ENDED = "not asked for: a read before it failed or took too long"
_BOTH = {name: MemberListing("load", (MemberRow("QTSTB"), MemberRow("QTSTC")), 2, 0, False) for name in (LIBRARY, OTHER)}
_NOT_GIVEN = "z/OS did not give it: for example it does not exist, or the z/OS user may not read it"


@pytest.mark.parametrize(("programs", "how", "said", "read"), [
    # Two that call each other, and one that calls itself: each is read once.
    ({"QTSTA": _caller("QTSTB", "QTSTB"), "QTSTB": _caller("QTSTA", "QTSTB")}, {},
     ("1. QTSTA in QTST.LOAD, called by 2 ?.", "2. QTSTB in QTST.LOAD, called by 1 ?, 2 ?.", "CALL QTSTB, left open, at MAIN+000A, MAIN+0010 ? -> 2"), ["QTSTA", "QTSTB"]),
    # The first library in the order given has it.
    ({"QTSTA": _caller("QTSTB"), "QTSTB": _caller(), f"{OTHER}(QTSTB)": _caller()}, {"libraries": [OTHER, LIBRARY]}, ("2. QTSTB in QTST.OTHER",), ["QTSTA", "QTSTB"]),
    ({"QTSTA": _caller("QTSTB", "CEEDAYS", "bad name")}, {}, ("CALL QTSTB, left open, at MAIN+000A ? -> not followed: not in the libraries searched",
                                                             "CICS or DB2, not followed: CEEDAYS", "CALL bad name, left open, at MAIN+0016 ? -> not followed: this is no name of a member"), ["QTSTA"]),
    # A directory that was cut proves no absence: the name is looked for by itself.
    ({"QTSTA": _caller("QTSTB"), "QTSTB": _caller()}, {"listings": {LIBRARY: _CUT}}, ("CALL QTSTB, left open, at MAIN+000A ? -> 2",), ["QTSTA", "QTSTB"]),
    ({"QTSTA": _caller("QTSTB"), "QTSTB": _caller()}, {"listings": {LIBRARY: _PARTLY}}, ("CALL QTSTB, left open, at MAIN+000A ? -> 2",), ["QTSTA", "QTSTB"]),
    # The question for that name may find no answer either, and then nobody knows: neither here nor of a program behind this library.
    ({"QTSTA": _caller("QTSTB", "QTSTC"), f"{OTHER}(QTSTC)": _caller()}, {"libraries": [LIBRARY, OTHER], "listings": {LIBRARY: _CUT, f"{LIBRARY}(QTSTB": _CUT, f"{LIBRARY}(QTSTC": _PARTLY}, "cut": True},
     ("CALL QTSTB, left open, at MAIN+000A ? -> not followed: not in the libraries searched; not searched for it: QTST.LOAD",
      "CALL QTSTC, left open, at MAIN+0010 ? -> 2, if it is not in QTST.LOAD, not searched for it",
      "Not searched for every name: QTST.LOAD, its list is not whole, and the question for one name was not answered."), ["QTSTA", "QTSTC"]),
    ({"QTSTA": _caller("QTSTB")}, {"listings": {LIBRARY: _CUT, f"{LIBRARY}(QTSTB": SourceNotFound("no")}, "cut": True}, ("not followed: not in the libraries searched; not searched for it: QTST.LOAD",), ["QTSTA"]),
    # Listed, and refused when it is read: no other name of that library is asked for then, and only the first was refused.
    ({"QTSTA": _caller("QTSTB", "QTSTC")}, {"listings": _BOTH, "cut": True, "unasked": "QTSTC"},
     (f"CALL QTSTB, left open, at MAIN+000A ? -> not followed: {_NOT_GIVEN}",
      "CALL QTSTC, left open, at MAIN+0010 ? -> not followed: not asked for: z/OS did not give another program of this library"), ["QTSTA"]),
    ({"QTSTA": _caller("QTSTB"), f"{OTHER}(QTSTB)": _caller()}, {"libraries": [OTHER], "over": {"library_allowlist": (LIBRARY,)}},
     ("Not searched: QTST.OTHER, the lists of this connector do not permit it.", "not in the libraries searched; not searched for it: QTST.OTHER"), ["QTSTA"]),
    # Program objects of a PDSE: one is read as a load module is, one is of a format that is not.
    ({"QTSTA": _caller("QTSTB", "QTSTC"), f"{OTHER}(QTSTB)": program_object(1, _caller("QTSTA")), f"{OTHER}(QTSTC)": _FORMAT_5},
     {"libraries": [LIBRARY, OTHER], "attributes": {OTHER: dataclasses.replace(LOAD, dsorg="PO-E")}},
     ("2. QTSTB in QTST.OTHER, called by 1 ?.", "CALL QTSTA, left open, at MAIN+000A ? -> 1",
      "CALL QTSTC, left open, at MAIN+0010 ? -> not followed: it is a program object of format 5; only formats 1 to 4 are read"), ["QTSTA", "QTSTB", "QTSTC"]),
    # By another name of it: where that one enters it only a program object says, and only for a name that stands at its place.
    ({"QTSTA": _caller("INNER", "QTSTOLD"), f"{OTHER}(QTSTB)": program_object(1, _TWO_WAYS, names={"QTSTB": 0, "INNER": 0x2C, "QTSTOLD": 0})},
     {"libraries": [OTHER], "listings": {OTHER: MemberListing("load", (MemberRow("QTSTB"), MemberRow("INNER", alias_of="QTSTB"), MemberRow("QTSTOLD", alias_of="QTSTB")), 3, 0, False)}},
     ("CALL INNER, left open, at MAIN+000A ? -> 2, an alias of QTSTB, entered at INNER\n",
      "CALL QTSTOLD, left open, at MAIN+0010 ? -> 2, an alias of QTSTB, which can have an entry of its own\n", "2. QTSTB in QTST.OTHER, called by 1 ?, 2 ?. Sections: MAIN, INNER\n"), ["QTSTA", "QTSTB"]),
    ({"INNER": program_object(1, _TWO_WAYS, names={"QTSTB": 0, "INNER": 0x2C})}, {"member": "INNER"},
     ("1. INNER in QTST.LOAD, an alias of QTSTB, entered at INNER, called by 1 ?. Sections: MAIN, INNER\n",), ["INNER"]),
    ({"QTSTA": _caller("QTSTB"), f"{OTHER}(QTSTB)": _caller()}, {"libraries": [OTHER], "attributes": {OTHER: DatasetAttributes("migrated")}},
     ("Not searched: QTST.OTHER, it is not on disk, or its entry does not say so.",), ["QTSTA"]),
    ({"QTSTA": _caller("QTSTB"), f"{OTHER}(QTSTB)": _caller()}, {"libraries": [OTHER], "attributes": {OTHER: dataclasses.replace(LOAD, recfm="FB")}},
     ("Not searched: QTST.OTHER, its entry does not show a load library.",), ["QTSTA"]),
    ({"QTSTA": _caller("QTSTB", "QTSTC"), "QTSTB": b"NO PROGRAM", "QTSTC": _caller()}, {},
     ("CALL QTSTB, left open, at MAIN+000A ? -> not followed: it is no load module", "CALL QTSTC, left open, at MAIN+0010 ? -> 2"), ["QTSTA", "QTSTB", "QTSTC"]),
    # A program longer than the limit is taken to its end: the one behind it is still read.
    ({"QTSTA": _caller("QTSTB", "QTSTC"), "QTSTB": bytes(3000), "QTSTC": _caller()}, {}, ("not followed: it is too large", "CALL QTSTC, left open, at MAIN+0010 ? -> 2"), ["QTSTA", "QTSTC"]),
    ({"QTSTA": _caller("QTSTB", "QTSTC"), "QTSTB": _caller("QTSTA"), "QTSTC": _caller()}, {"most": 2, "cut": True},
     ("CALL QTSTC, left open, at MAIN+0010 ? -> not followed: the limit of 2 programs was reached", "CALL QTSTA, left open, at MAIN+000A ? -> 1"), ["QTSTA", "QTSTB"]),
    ({"QTSTA": _linker("QTSTB"), "QTSTB": _caller()}, {}, ("LINK QTSTB by a name in the program at MAIN+000A ? -> 2",), ["QTSTA", "QTSTB"]),
    # z/OS sends one program not, and still answers: only the programs of its library are left out.
    ({"QTSTA": _caller("QTSTB", "QTSTC", "QTSTD"), "QTSTB": UpstreamError("refused"), "QTSTC": _caller(), f"{OTHER}(QTSTD)": _caller()}, {"libraries": [LIBRARY, OTHER], "cut": True, "unasked": "QTSTC"},
     ("CALL QTSTB, left open, at MAIN+000A ? -> not followed: the read failed", "CALL QTSTC, left open, at MAIN+0010 ? -> not followed: not asked for: z/OS did not give another program of this library",
      "CALL QTSTD, left open, at MAIN+0016 ? -> 2"), ["QTSTA", "QTSTD"]),
    # A session that broke is not asked again, neither for a program nor for a name in a list.
    ({"QTSTA": _caller("QTSTB", "QTSTC", "QTSTD"), "QTSTB": OSError("gone"), "QTSTC": _caller(), f"{OTHER}(QTSTD)": _caller()}, {"libraries": [OTHER], "listings": {LIBRARY: _CUT}, "cut": True, "unasked": "QTSTC"},
     ("CALL QTSTB, left open, at MAIN+000A ? -> not followed: the read failed", f"CALL QTSTC, left open, at MAIN+0010 ? -> not followed: {_ENDED}", f"CALL QTSTD, left open, at MAIN+0016 ? -> not followed: {_ENDED}"), ["QTSTA"]),
    ({"QTSTA": _caller("QTSTB"), "QTSTB": _caller()}, {"seconds": 0.5, "cut": True}, ("CALL QTSTB, left open, at MAIN+000A ? -> not followed: no time was left",), ["QTSTA"]),
    # A certain and an uncertain way to a program: the caller is certain. By an address the call stays in the program, by the same name it does not.
    ({"QTSTA": _TWO_WAYS, "INNER": _caller()}, {}, ("CALL INNER at MAIN+000A -> in this program", "LINK INNER by a name in the program at MAIN+0010 ? -> 2", "called by 1 ?."), ["QTSTA", "INNER"]),
    ({"QTSTA": _TWO_WAYS}, {}, ("CALL INNER at MAIN+000A -> in this program", "LINK INNER by a name in the program at MAIN+0010 ? -> not followed: not in the libraries searched"), ["QTSTA"]),
    ({"QTSTA": _DYNAMIC, "QTSTB": _caller()}, {}, ("CALL QTSTB at QTSTCOBL+0222 -> 2", "2. QTSTB in QTST.LOAD, called by 1. "), ["QTSTA", "QTSTB"]),
    ({"QTSTA": _LOST}, {}, ("CALL by runtime routine 1A4 at QTSTCOBL+0222 ? -> not followed: the name is not known",), ["QTSTA"]),
    ({"QTSTA": enterprise_cobol(code="58F0C004 05EF")}, {}, ("CALL by runtime routine at 200 of the module at QTSTCOBL+0222 ? -> in this program",), ["QTSTA"]),
    # What is known already is used when nothing more is read.
    ({"QTSTA": _caller("QTSTB", "QTSTC", "GONE"), f"{OTHER}(QTSTB)": _caller("QTSTC", "GONE"), f"{OTHER}(QTSTC)": _caller("QTSTB", "NOWHERE"), "GONE": OSError("gone")}, {"libraries": [LIBRARY, OTHER], "cut": True},
     ("2. QTSTB in QTST.OTHER, called by 1 ?, 3 ?.", "3. QTSTC in QTST.OTHER, called by 1 ?, 2 ?.", "CALL QTSTC, left open, at MAIN+000A ? -> 3", "CALL GONE, left open, at MAIN+0010 ? -> not followed: the read failed",
      "CALL NOWHERE, left open, at MAIN+0010 ? -> not followed: not in the libraries searched\n"), ["QTSTA", "QTSTB", "QTSTC"]),
], ids=["loop", "order", "not-there", "cut-directory", "unread-rows", "no-answer", "question-refused", "refused-now", "not-permitted", "program-object", "alias", "asked-by-alias", "not-on-disk", "no-library", "no-program", "too-large", "limit", "link", "failed-transfer", "broken-session", "no-time", "address-and-name", "name-alone", "run-time-name", "run-time-routine", "place-without-a-name", "known-already"])
def test_a_map_reads_each_program_once_and_says_why_it_stops(programs: dict[str, bytes | Exception], how: dict[str, Any], said: tuple[str, ...], read: list[str], monkeypatch, _in_this_process) -> None:
    monkeypatch.setattr(program_text, "MEMBER_MAX_BYTES", 2000)
    monkeypatch.setattr(program_map, "PROGRAMS_MAX", how.get("most", 20))
    monkeypatch.setattr(program_text, "READ_MAX_S", how.get("seconds", 60.0))
    text, result, backend = _map(programs, **{key: value for key, value in how.items() if key not in ("most", "seconds", "unasked", "cut")})
    assert "unasked" not in how or not [call for call in backend.calls if how["unasked"] in call]
    assert result["structuredContent"] == {"truncated": "cut" in how} and [one for one in said if one not in text] == [] and _in_this_process == read, text


def test_what_a_map_leaves_out_of_a_program_makes_it_truncated(monkeypatch, _in_this_process) -> None:
    """Calls and lines above the limits, and a COBOL program whose time was over: it is read once, and its start routine is no call."""
    three = {"QTSTA": _caller("CEEA", "CEEB", "CEEC")}
    assert _map(three)[1]["structuredContent"] == {"truncated": False}
    for programs, limits, name, said in ((three, links, "FACTS_MAX", "MAIN: 1 more calls and files are not shown"), (three, program_map, "LINES_MAX", "CEEA, CEEB and 1 more"),
                                         ({"QTSTA": _caller("QTSTX", "QTSTY", "QTSTZ")}, program_map, "LINES_MAX", "and 1 more lines; zos_program_text shows them")):
        with monkeypatch.context() as only:
            only.setattr(limits, name, 2)
            program_text.KEPT.clear()
            text, result, _ = _map(programs)
            assert said in text and result["structuredContent"] == {"truncated": True}, text
    program_text.KEPT.clear()
    compiler = b"\x04\x80\x01\0" + ebcdic("5655EC6   ") + bytes.fromhex("0604 23100F")
    text, result, _ = _map({"QTSTA": b"\x80" + bytes([len(compiler) + 1]) + compiler + _caller("QTSTX")})
    assert "Not looked through to the end, so calls and files can be missing: MAIN\n" in text and result["structuredContent"] == {"truncated": True}, "Enterprise COBOL 6"
    began: list[int] = []

    def begin(self: views.Compiled, *how: Any) -> None:
        began.append(1)
        compiled(self, *how)

    compiled = views.Compiled.__init__
    monkeypatch.setattr(views.Compiled, "__init__", begin)
    assert _map({"QTSTA": enterprise_cobol()})[1]["structuredContent"] == {"truncated": False} and began == [1]
    monkeypatch.setattr(limit.Limit, "over", lambda self: self.until is not None)
    program_text.KEPT.clear()
    text, result, _ = _map({"QTSTA": enterprise_cobol()})
    assert "Not looked through to the end, so calls and files can be missing: QTSTCOBL\n" in text and "CALL" not in text and "with no call seen: QTSTINIT, QTSTSUB" in text, text
    assert result["structuredContent"] == {"truncated": True} and began == [1, 1]


def test_a_cobol_program_whose_time_was_over_somewhere_is_told_as_unread(monkeypatch) -> None:
    """Wherever that was: calls, names or files can be missing then. Where nothing of it was read, no other reading stands for it."""
    left, late = [0], [False]

    def over(self: limit.Limit) -> bool:
        left[0] -= 1
        late[0] |= self.until is not None and left[0] < 0
        return self.until is not None and left[0] < 0

    monkeypatch.setattr(limit.Limit, "over", over)
    module, seen = read_module(enterprise_cobol(still=200)), set[bool]()
    for looks in range(60):
        left[0], late[0] = looks, False
        text, whole = links.told(Text(module, time.monotonic() + 1000), time.monotonic() + 1000)
        assert whole is not late[0] and json.loads(text)["left"] == ["QTSTCOBL"] * late[0], (looks, text)
        seen.add(whole)
    assert seen == {True, False}

    def begin(*_: Any) -> None:
        raise limit.TimeUp

    monkeypatch.setattr(views.Compiled, "__init__", begin)
    text, whole = links.told(Text(module, time.monotonic() - 1), time.monotonic() + 1000)
    assert not whole and json.loads(text)["left"] == ["QTSTCOBL"] and json.loads(text)["sections"][0]["links"] == []


def test_a_doubt_of_a_call_is_told_with_it() -> None:
    """A certain and a doubtful call are two lines, a command of CICS keeps its mark, and what a field holds at first is no certain name."""
    found = [Link("CALL", "QTSTB", at=8), Link("CALL", "QTSTB", at=16, sure=False), Link("CICS SEND MAP", "QTSTM", at=24, sure=False)]
    facts: dict[str, Any] = {"sections": [{"name": "MAIN", "made": "", "links": found, "files": [], "more": 0}], "needs": [], "left": []}
    second = program_map._Program(2, "QTSTB", LIBRARY, facts)
    lines, whole = program_map._lines(program_map._Program(1, "QTSTA", LIBRARY, facts, {"QTSTB": program_map._Way(second)}))
    here = [Link("CALL", "QTSTB", at=8, way=HERE)]
    inner, _ = program_map._lines(program_map._Program(1, "QTSTA", LIBRARY, {**facts, "sections": [{**facts["sections"][0], "links": here}]}, {"QTSTB": program_map._Way(second, unless=(OTHER,))}))
    assert inner[1:] == ["   CALL QTSTB at MAIN+0008 -> in this program"]
    assert whole and lines[1:] == ["   CALL QTSTB at MAIN+0008 -> 2", "   CALL QTSTB at MAIN+0010 ? -> 2", "   CICS SEND MAP QTSTM at MAIN+0018 ?"]
    view: Any = SimpleNamespace(data={"field": "W+018(X8) VALUE 'QTSTB   '"}, rows=[])
    row: Any = SimpleNamespace(at=8, fields=["field"])
    assert list(views.View.by_field(view, "CALL", "W+018(X8)", row, True)) == [Link("CALL", "QTSTB", "W+018(X8), at first", 8, False)]


def test_a_map_keeps_to_the_time_of_its_call(monkeypatch, _in_this_process) -> None:
    """Every part of it: the wait for a free reader, each list, each transfer, each reading. What it has by then is told."""
    ends, given, slow = list[float](), list[float](), dict[str, float]()
    transfer, look, apart = _Directories.stream_dataset, _Directories.list_members, program_text.read_apart
    monkeypatch.setattr(_Directories, "stream_dataset", lambda self, *how, **more: ends.append(more["deadline"] - time.monotonic()) or transfer(self, *how, **more))
    monkeypatch.setattr(_Directories, "list_members", lambda self, name, *how, **more: time.sleep(slow.get(name, 0)) or look(self, name, *how, **more))
    monkeypatch.setattr(program_text, "read_apart", lambda data, order, within_s, **how: given.append(within_s) or apart(data, order, within_s, **how))
    text, *_ = _map({"QTSTA": _caller("QTSTB"), "QTSTB": _caller()}, over={"call_timeout_s": 5.0, "spool_stream_max_s": 4.9})
    assert "2. QTSTB" in text and all(3 < end <= 4 for end in ends) and all(1 < within <= 2 for within in given) and len(ends) == len(given) == 2
    monkeypatch.setattr(program_text, "read_apart", lambda data, order, within_s, **how: {"code": "program_too_large"} if order["name"] == "QTSTC" else apart(data, order, within_s, **how))
    text, result, _ = _map({"QTSTA": _caller("QTSTC"), "QTSTC": _caller()})
    assert "not followed: it is too large, or the time was too short to read it" in text and result["structuredContent"] == {"truncated": True}
    slow.update({f"QTST.L{n}": 0.45 for n in range(7)})
    many = {name: LOAD for name in slow}
    text, result, _ = _map({"QTSTA": _caller("QTSTB")}, attributes=many, listings={name: MemberListing("load", (), 0, 0, False) for name in slow}, libraries=list(slow),
                           over={"call_timeout_s": 2.5, "spool_stream_max_s": 2.0, "library_allowlist": (LIBRARY, *slow)})
    assert "CALL QTSTB, left open, at MAIN+000A ? -> not followed: no time was left" in text and result["structuredContent"] == {"truncated": True}, text
    monkeypatch.setattr(program_text, "READERS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(program_text, "READ_MAX_S", 0.1)
    with program_text.READERS:
        began = time.monotonic()
        assert _map({"QTSTA": _caller()})[0].startswith("timeout: ") and time.monotonic() - began < 1


def test_a_program_behind_a_list_that_is_no_longer_asked_is_doubtful(monkeypatch, _in_this_process) -> None:
    """The lists ended behind the first question for one name: the second name may stand in the library in front."""
    monkeypatch.setattr(_Directories, "stopped", lambda self, what: what == "LIST" and ("list_members", OTHER, None) in self.calls)
    text, result, _ = _map({"QTSTA": _caller("QTSTB", "QTSTC"), f"{OTHER}(QTSTB)": _caller(), f"{OTHER}(QTSTC)": _caller()}, listings={LIBRARY: _CUT}, libraries=[LIBRARY, OTHER])
    assert "MAIN+000A ? -> 2\n" in text and "MAIN+0010 ? -> 3, if it is not in QTST.LOAD, not searched for it\n" in text and result["structuredContent"] == {"truncated": True}, text


def test_a_map_of_which_all_is_known_has_a_chart_without_the_frame_and_without_a_call_there_is_none(monkeypatch, _in_this_process) -> None:
    """The text of the map is the same with and without a chart, also when no chart can be made."""
    programs = {"QTSTA": _caller("QTSTB", inside=True), "QTSTB": _caller()}
    text, _, backend = _map(programs)
    made: Any = backend.chart
    assert made.lacks == "" and "COMPLETE" not in made.text + made.head and _drawing(made)[1] == ["QTSTA -.-> ? QTSTB"]
    assert _map({"QTSTA": _caller()})[2].chart is None
    monkeypatch.setattr(chart, "written", lambda *_: 1 / 0)
    again, result, backend = _map(programs)
    assert again == text and result["structuredContent"] == {"truncated": False} and backend.chart is None


@pytest.mark.parametrize(("programs", "how", "arrow", "said"), [
    ({"QTSTA": _DYNAMIC, "QTSTB": _caller()}, {}, "QTSTA --> QTSTB", "QTSTINIT"),  # what the program needs from outside, with no call seen
    # Found behind a library that could not be searched: another one can be meant.
    ({"QTSTA": _DYNAMIC, f"{OTHER}(QTSTB)": _caller()}, {"libraries": [LIBRARY, OTHER], "listings": {LIBRARY: _CUT, f"{LIBRARY}(QTSTB": _CUT}}, "QTSTA -.-> ? QTSTB", "- not searched for every name: "),
    ({"QTSTA": _caller("QTSTB", "CEEDAYS"), "QTSTB": _caller()}, {}, "QTSTA -.-> ? QTSTB", "CICS or DB2: CEEDAYS (CALL in QTSTA)"),
    ({"QTSTA": _caller("QTSTB"), "QTSTB": _caller()}, {"over": {"max_bytes": 2048}}, "QTSTA -.-> ? QTSTB", f"- {chart.CUT}"),
], ids=["certain", "in-doubt", "run-time", "cut-text"])
def test_a_chart_says_what_the_map_leaves_open(programs: dict[str, bytes | Exception], how: dict[str, Any], arrow: str, said: str, _in_this_process) -> None:
    made = _map(programs, **how)[2].chart
    assert _drawing(made)[1] == [arrow] and made.lacks and said in made.head, made


def _sketch(*levels: int, whole: bool | None = True, **more: Any) -> chart.Sketch:
    """So many boxes on each level, each called by the first one of the level before it."""
    sketch = chart.Sketch((0, 0), whole=whole, **more)
    sketch.box((0, 0), "P0.0", kind="start", library=LIBRARY)
    for level, count in enumerate(levels, 1):
        for number in range(count):
            sketch.arrow((level - 1, 0), sketch.box((level, number), f"P{level}.{number}", library=LIBRARY), "", True)
    return sketch


@pytest.mark.parametrize(("sketch", "boxes", "said"), [
    (_sketch(4, 20), 25, None),
    (_sketch(4, 20, whole=None), 25, chart.NOT_SAID),
    (_sketch(4, 20, whole=False), 25, chart.CUT),
    (_sketch(4, 20, open={"a list was cut": {"QTST.X": None}}), 25, "- a list was cut: QTST.X"),
    (_sketch(4, 20, 1), 25, "- 1 of 26 boxes not drawn, for lack of room: QTST.LOAD(P3.0)\n- Ask for the call map of a program that calls more, such as QTST.LOAD(P2.0),"),
    (_sketch(4, 21), 5, "- 21 of 26 boxes not drawn, for lack of room: QTST.LOAD(P2.0), "),  # no part of a level
    (_sketch(30), 25, "- 6 of 31 boxes not drawn, for lack of room: QTST.LOAD(P1.24), "),  # but of the first one
], ids=["all", "map-says-nothing", "map-is-cut", "open", "below", "no-part-of-a-level", "wide"])
def test_a_chart_that_does_not_show_all_says_so_with_the_reason(sketch: chart.Sketch, boxes: int, said: str | None) -> None:
    made: Any = chart.drawn(sketch, "QTSTA", str)
    assert len(_drawing(made)[0]) == boxes and chart.Chart.of(made.facts()) == made
    assert (made.lacks == "") is ("NOT COMPLETE" not in made.text) is ("NOT COMPLETE" not in made.head) is (said is None) and (said or "") in made.head
    assert made.text.startswith("flowchart LR\n")
    # The word and the frame go together; one without the other is not taken.
    assert chart.Chart.of({**made.facts(), "lacks": "" if made.lacks else chart.LACKS}) is None


def test_a_chart_with_more_levels_than_boxes_beside_each_other_goes_down_the_page() -> None:
    """Else the letters are too small to read, for a browser fits it to the width of the answer."""
    made: Any = chart.drawn(_sketch(2, 2, 2), "QTSTA", str)
    assert made.text.startswith("flowchart TD\n") and "direction LR" not in made.text and chart.Chart.of(made.facts()) == made


def test_what_a_map_does_not_know_is_noted_without_a_search_through_all_of_it() -> None:
    """A program can hold thousands of calls without a name, and the time of the map is nearly over when it is drawn. Counted is work, not time."""
    compared = [0]

    class Name(str):
        __slots__ = ()
        __hash__ = str.__hash__

        def __eq__(self, other: object) -> bool:
            compared[0] += 1
            return str.__eq__(self, other)

    sketch, names = _sketch(1), [Name(f"CALL at MAIN+{number:04X}") for number in range(1000)]
    sketch.left("no name", *names[:500])
    for name in (*names[500:], *map(Name, names)):  # one by one, and each of them once more
        sketch.left("no name", name)
    made: Any = chart.drawn(sketch, "QTSTA", str)
    assert "1000 points not known" in made.text and f"- no name: {', '.join(names[:12])} and 988 more" in made.head
    assert compared[0] <= 5 * len(names)


def test_no_name_from_z_os_is_read_as_a_part_of_the_chart() -> None:
    """Whatever stands in a program, in JCL or in the name of a library: the chart keeps its lines, and its labels their letters."""
    names = ['"]; click n0 "http://evil.invalid"', "A\nclick n0 href", "%%{init: {}}%%", "<img src=x onerror=alert(1)>", 'A" --> B', "&LT;B&GT;", "`x`", "a|b", "[x](y)", "n0:::gone;", "end", chr(0x202E) + "X", "SECRET"]
    sketch = chart.Sketch((0,), whole=True)
    sketch.box((0,), names[0], kind="start", library=names[1])
    for number, name in enumerate(names, 1):
        sketch.arrow((0,), sketch.box((number,), name, library=name, kind="gone"), name, number % 2 == 0)
        sketch.left(name, name)
    made: Any = chart.drawn(sketch, "\n".join(names), lambda name: name.replace("SECRET", "[REDACTED]"))
    assert chart.Chart.of(made.facts()) == made and "SECRET" not in repr(made)
    labels, bare = re.findall('"([^"]*)"', made.text), re.sub('"[^"]*"', "", made.text)
    assert not re.search("[<>|;{}`\\[\\]\\\\]|&(?! )", "".join(labels).replace("<br/>", "")) and not re.search("click|href|%%|http|init", bare)
    assert not re.search("[<>\n]", made.title)
    kept = ["PAY#LOG", "@PAY$PRT", "A.B(C-1)", "".join(map(chr, (0x5E9, 0x5DB, 0x5E8)))]
    assert [chart.written(name) for name in kept] == kept and chart.written("A&B") == "A& B" and chart.written("X" * 99) == "X" * 43 + chr(0x2026)


@pytest.mark.parametrize("line", ['click n0 "http://evil.invalid"', "%%{init: {}}%%", 'n1["a" onclick="b"]', 'n1["<b>x</b>"]', "n0 --> n1 --> n2", "classDef x fill:url(http://evil.invalid)", ""])
def test_the_agent_takes_no_chart_with_a_line_of_another_form(line: str) -> None:
    made: Any = chart.drawn(_sketch(2), "QTSTA", str)
    assert chart.Chart.of(made.facts()) == made and chart.Chart.of({**made.facts(), "text": f"{made.text}\n{line}"}) is None
    assert [chart.Chart.of(given) for given in (None, {}, {**made.facts(), "more": ""}, {**made.facts(), "head": 1}, {**made.facts(), "head": "x" * 50_000})] == [None] * 5


@pytest.mark.anyio
@pytest.mark.parametrize("reader", [{"complete": True}, {"investigation": True}, {}], ids=["chat", "investigation", "goal"])
async def test_the_chart_goes_to_who_has_a_reader_and_the_read_says_nothing_of_it(reader: dict[str, bool]) -> None:
    made: Any = chart.drawn(_sketch(2), "QTSTA", str)

    class Client(_Connector):
        def call_tool(self, *_: Any, **__: Any) -> dict[str, Any]:
            return {"content": [{"type": "text", "text": "THE MAP"}], "isError": False, "structuredContent": {"truncated": False, "chart": made.facts()}}

    client, asked = Client(failing_program()), TOOLS[MAP].check({"library": LIBRARY, "member": "QTSTPGM"}, (), {})
    assert asked is not None
    read: Any = await live_reads.read_live(_settings(zowe_mcp_program_reader=True, zowe_mcp_program_map=True), live_reads.LiveClients(zowe=client), asked, "tag", said=(), request_id="r", step=1,  # type: ignore[arg-type]
                                           timeout_s=20.0, max_chars=9000, **reader)
    assert read.chart == (made if reader else None) and "THE MAP" in repr(read) and "flowchart" not in repr(read)


@pytest.mark.parametrize("entry", [LIBRARY, OTHER])
def test_a_library_that_is_no_load_library_was_not_read(entry: str) -> None:
    """z/OS gave nothing but its entry, which proves no right to read it: its names go on counting."""
    config = bridge.FTPConfig(host="h", user="u", password="p", program_reader=True, program_map=True, security_product_decides=("datasets",))
    _map({"QTSTA": _caller("QTSTB")}, config=config, caller="a" * 64, libraries=[OTHER], attributes={entry: dataclasses.replace(LOAD, recfm="FB")})
    assert not [name for name in config.refused_names._good if name.startswith(entry)] and not config.refused_names._charged


@pytest.mark.parametrize(("further", "most", "said"), [(False, CALLER_MAX, "too many names were refused a short time ago"),
                                                      (True, CALLER_MAX // 2, "not asked for: names were refused a short time ago, and nobody gave this one")])
def test_every_program_of_a_map_counts_for_the_one_who_asks(further: bool, most: int, said: str, _in_this_process, monkeypatch) -> None:
    """Of a map that a tool of the site made up, each name has half of the limit; its rows say in a word why a program was not read."""
    config = bridge.FTPConfig(host="h", user="u", password="p", program_reader=True, program_map=True, security_product_decides=("datasets",))
    monkeypatch.setattr(server, "_meta", lambda _params: {server.CALLER_META: "a" * 64, server.FURTHER_META: further, server.ROWS_META: True})
    for number in range(6):  # the directory names a program that z/OS then refuses
        name, held = f"QTSTB{number}", number >= most
        text, result, backend = _map({"QTSTA": _caller(name)}, config=config, libraries=[OTHER], listings={OTHER: MemberListing("load", (MemberRow(name),), 1, 0, False)})
        assert (f"not followed: {said}" in text) is held and (f"{OTHER}({name})" in _read_of(backend)) is not held, text
        assert [(row["to"], row["why"]) for row in result["structuredContent"]["data"]["rows"]] == [(name, "not_asked" if held else "not_readable")]


@pytest.mark.parametrize("asked", [
    {"libraries": ["QTST.LOAD(X)"]}, {"libraries": ["QTST.*"]}, {"libraries": "QTST.OTHER"}, {"libraries": [OTHER, OTHER]}, {"libraries": [f"QTST.L{n}" for n in range(9)]},
    {"show": "links"}, {"member": "QTST*"}], ids=["a-member", "a-pattern", "no-list", "twice", "too-many", "another-argument", "member-pattern"])
def test_a_map_asked_for_in_another_form_reaches_no_server(asked: dict[str, Any]) -> None:
    text, result, backend = _map({"QTSTA": _caller()}, **asked)
    assert result["isError"] and text.startswith(("invalid_params: ", "denied: ")) and backend.calls == []


def test_a_first_program_that_is_not_read_is_an_error_and_a_second_map_starts_no_process(_in_this_process) -> None:
    assert _map({}, member="QTSTX")[0].startswith("not_found: ")
    text, result, _ = _map({"QTSTA": _FORMAT_5})
    assert "QTST.LOAD(QTSTA) was not read: it is a program object of format 5;" in text and result["structuredContent"] == _NOT_TOLD
    assert _map({"QTSTA": b"NO PROGRAM"})[0].startswith("not_a_program: ")
    _in_this_process.clear()
    programs = {"QTSTA": _caller("QTSTB"), "QTSTB": _caller()}
    first, second = _map(programs), _map(programs)
    assert first[0] == second[0] and _in_this_process == ["QTSTA", "QTSTB"] and _read_of(second[2]) == [f"{LIBRARY}(QTSTA)", f"{LIBRARY}(QTSTB)"]


# --- C of a program, made by the decompiler (ADR-0034) -----------------------------------------

_SENTENCE = "made by a decompiler from the machine code of "


@pytest.fixture
def decompiler() -> Iterator[SimpleNamespace]:
    """A stand-in that keeps to the service's contract: `reply` is what it answers, `seen` what it was sent."""
    stand_in = SimpleNamespace(reply=(200, {}), seen=[])

    class Service(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            where = urlsplit(self.path)
            body = self.rfile.read(int(self.headers["Content-Length"]))
            right = where.path == "/v1/c" and self.headers["Authorization"] == "Bearer decompiler-token-1"
            stand_in.seen.append((dict(parse_qsl(where.query)), body))
            status, said = (401, {"error": "unauthorized"}) if not right else stand_in.reply(stand_in.seen[-1][0]) if callable(stand_in.reply) else stand_in.reply
            out = said if isinstance(said, bytes) else json.dumps({**said, "engine": "e1", "profile": "p1"}).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *_: object) -> None:
            return

    http = ThreadingHTTPServer(("127.0.0.1", 0), Service)
    threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    stand_in.over = {"decompiler_url": f"http://127.0.0.1:{http.server_port}", "decompiler_token": "decompiler-token-1"}
    yield stand_in
    http.shutdown()
    http.server_close()


def _made_by(product: str, section: int) -> bytes:
    """The origin record that names the compiler of a section."""
    said = (0x8000 + section).to_bytes(2, "big") + b"\0" + ebcdic(product.ljust(10)) + bytes.fromhex("0204 24001F")
    return b"\x80" + bytes([len(said) + 2]) + b"\x04" + said


def _function(**more: Any) -> dict[str, Any]:
    return {"name": "report", "section": "TEXT", "offset": "4A", "length": 60, "verdict": "agrees", "why": "", "line": -1, "marks": 0, "inputs": 7, "lines": [9, 10], **more}


def _c_answer(functions: int = 1, **shown: Any) -> tuple[int, dict[str, Any]]:
    one = _function(**{"same_name": 1, **shown}) if shown else None
    listed = [_function(name=f"f{n}", offset=f"{n:X}", verdict="not_checked", why="running") for n in range(functions)]
    return 200, {"language": "C", "compiler": "s390", "mode_assumed": True, "functions_total": functions, "functions": listed, "function": one, "truncated": False, "gaps": [],
                 "checked": 0, "state": "running", "base": "b00000"}


_C_PROGRAM = _made_by("5650ZOS", 2) + _made_by("569623400", 1) + load_module({"QTSTTAB": TABLE + bytes(26), "QTSTMAIN": VALUE_USED})


def test_c_comes_with_its_doubts_in_front_and_the_decompiler_gets_no_secret(decompiler: SimpleNamespace) -> None:
    remark = ebcdic("PASSWORD=ZQ7KEY9J")
    origin = b"\x08\0\x02\x26\x36\x0c" + bytes([len(remark)]) + remark
    # A record for a test, and one of text that a later one covers, with a value in each code: nobody sees them in the program.
    secret = ebcdic("PASSWORD=ZQ7KEY9J ")
    covered = secret + b" password=ZQ7KEY9J "
    where = _C_PROGRAM.index(b"\1" + bytes(12))
    data = b"\x80" + bytes([len(origin) + 1]) + origin + _C_PROGRAM[:where] + b"\x40\0\0" + bytes([len(secret)]) + secret \
        + b"\1" + bytes(14) + bytes([len(covered)]) + covered + _C_PROGRAM[where:]
    decompiler.reply = _c_answer(verdict="differs", why="another value is stored", line=3, text="int report(void)\n{\n  p = \"PASSWORD=ZQ7\x1b\"\n}\n",
                                 marks=[f"mark {n}" for n in range(5)])
    text, result, _ = _call(data, over={**decompiler.over, "call_timeout_s": 15.0}, meta={"rosetta/within-s": 40}, show="c", section="QTSTMAIN", offset="a")
    assert "tool=zos_program_text target=QTST.LOAD(QTSTPGM)" in text
    (query, body), = decompiler.seen
    assert query["offset"] == "54" and 30 <= int(query["wait"]) <= 33 and "section" not in query
    assert ebcdic("ZQ7") not in body and b"ZQ7" not in body and b" password=" + 8 * b"\\" in body and ebcdic("PASSWORD=********") in body and read_module(body).text == read_module(data).text
    assert result["structuredContent"] == {"truncated": False} and "ZQ7" not in text and "\x1b" not in text
    for line in (_SENTENCE + "a load module. It is not the source", "Compiler: XL C/C++ of z/OS 2 (5650ZOS version 02.04",
                 "report, 60 bytes from offset 4A on, which is section QTSTMAIN, offset 0 in the section.", "Section QTSTMAIN, offsets in the section; add 4A for",
                 "Lines from 0 to before 3C of 46, all", "\n  0006 CLC ", "THIS C DIFFERS FROM THE MACHINE CODE: another value is stored.", "seen at line 3: p = ", "5 in all: mark 0; mark 1; mark 2.",
                 "3 bytes of this function are hidden", "so 31 bits were assumed", "7 inputs were tried to the end and reached 9 of 10 lines", "FUN_00b00000, count from B00000:", "found in the program: 1; ", "1 not checked so far, and not all have"):
        assert 0 < text.index(line) < text.index("int report(void)"), line
    for within, offset, why in ((3, "4A", "no time or room for the instructions; show part with offset 4A gives them"), (40, "FFFF", "reader knows no section there")):
        decompiler.reply = _c_answer(offset=offset, text="int x;")
        text, result, _ = _call(data, over={**decompiler.over, "call_timeout_s": 15.0}, meta={"rosetta/within-s": within}, show="c", function="report")
        assert "Only the C stands here, because " in text and why in text and "\nint x;" in text and "  0006 " not in text
        assert result["structuredContent"] == {"truncated": within == 3}
    for length, room, more in ((14, 262144, False), (60, 8000, True)):  # the instructions end with the function, or where the room does
        decompiler.reply = _c_answer(length=length, text="int x;")
        text, result, _ = _call(data, over={**decompiler.over, "max_bytes": room}, show="c", function="report")
        assert "  000C R3" in text and "  0028 ABEND" not in text and ("ask for the part from offset" in text) is more and "\nint x;" in text
        assert result["structuredContent"] == {"truncated": more}


def test_a_masked_program_object_is_whole_and_one_of_a_newer_format_is_sent_with_the_compilers_that_it_names(decompiler: SimpleNamespace) -> None:
    decompiler.reply = 200, {**_c_answer(functions=70)[1], "truncated": True, "gaps": ["overlay", "time"]}
    old = program_object(2, load_module({"QTSTMAIN": VALUE_USED, "QTSTTAB": TABLE}))
    new = _FORMAT_5 + ebcdic("5650ZOS   ") + bytes.fromhex("0204 2026001F") + ebcdic(" PASSWORD=ZQ7KEY9J ") + b"password=ZQ7KEY9J\0"
    said = [_call(data, dataclasses.replace(LOAD, dsorg="PO-E"), over=decompiler.over, show="c")[0] for data in (old, new)]
    bodies = [body for _, body in decompiler.seen]
    assert read_module(bodies[0]).text == read_module(old).text and [len(body) for body in bodies] == [len(old), len(new)]
    assert all(secret not in body for body in bodies for secret in (ebcdic("ZQ7"), b"ZQ7")) and "offset" not in decompiler.seen[1][0]
    assert "a program object (format 5)" in said[1] and "Compiler: XL C/C++ of z/OS 2 (5650ZOS version 02.04)." in said[1]
    assert all("has overlays, which it does not read; its analysis reached the limit of time. So functions" in text for text in said) and "    3B     60 not checked, f59\nand 10 more\n" in said[1] and "Compiler: not named in it, so it may be no C program at all." in said[0]
    decompiler.reply = 200, {**_c_answer()[1], "functions": [_function(verdict="not_checked", why="no text: the decompiler failed on it")]}
    read = program_object(4, load_module({"QTSTMAIN": VALUE_USED, "QTSTTAB": TABLE}))  # of the newest format that is read: as the old one, with its instructions
    text, _, _ = _call(read, dataclasses.replace(LOAD, dsorg="PO-E"), over=decompiler.over, show="c")
    assert read_module(decompiler.seen[-1][1]).text == read_module(read).text and ebcdic("ZQ7") not in decompiler.seen[-1][1] and "(format 4)" in text
    for data in old, new:  # offset 0 is a place, and no request for the list
        text, result, _ = _call(data, dataclasses.replace(LOAD, dsorg="PO-E"), over=decompiler.over, show="c", offset="0")
        assert decompiler.seen[-1][0]["offset"] == "0" and "    4A     60 no C, the decompiler failed on it, report" in text and result["structuredContent"] == _NO_C
    decompiler.reply = _c_answer(text="x = 1;\n" * 40_000)
    long, result, _ = _call(new, dataclasses.replace(LOAD, dsorg="PO-E"), over=decompiler.over, show="c", offset="4A")
    assert program_c.CUT in long and len(long) < 140_000 and result["structuredContent"] == {"truncated": True}
    overview, _, _ = _call(new, dataclasses.replace(LOAD, dsorg="PO-E"), over=decompiler.over)
    assert "was not read: it is a program object of format 5" in overview and "show c gives its functions as C" in overview


@pytest.mark.parametrize(("gaps", "more", "says", "of_c"), [
    ([], {}, None, None), (["marks"], {}, None, program_c.UNMARKED), (["section"], {"truncated": True}, "a section of the program", None),
    (["relocation", "marks"], {"truncated": True}, "an address inside the program was not set", f"{program_c.WRONG_ADDRESS}\n{program_c.UNMARKED}"),
    # A word that this connector does not know, and an answer that says that something is missing and not what.
    (["overlay", "news", "more"], {"truncated": True}, "the program has overlays, which it does not read; its analysis broke off in part", None), ([], {"truncated": True}, "its analysis broke off in part", None),
    ([], {"truncated": True, "functions_total": 2001}, None, None),
], ids=["nothing", "marks", "section", "relocation", "unknown", "unsaid", "list-cut"])
def test_what_the_decompiler_left_out_is_said_with_the_list_and_with_the_c(
    gaps: list[str], more: dict[str, Any], says: str | None, of_c: str | None, decompiler: SimpleNamespace) -> None:
    for shown in {}, {"text": "return 1;"}:
        decompiler.reply = 200, {**_c_answer(**shown)[1], "gaps": gaps, "state": "done", **more}
        text, result, _ = _call(_C_PROGRAM, over=decompiler.over, show="c", **({"offset": "4A"} if shown else {}))
        assert (program_c.MISSING.format(why=says) in text) if says else "left something out" not in text, text
        assert (of_c in text) if of_c and shown else program_c.WRONG_ADDRESS not in text and program_c.UNMARKED not in text, text
        assert program_c.CUT not in text and "so far" not in text and (result["structuredContent"]["truncated"] or not more)


def _named(*products: str) -> bytes:
    """A program object of a format that is not read, with the record of each compiler, and the binder's own."""
    return _FORMAT_5 + b"".join(ebcdic(one.ljust(10)) + bytes.fromhex("0204 2026001F") for one in ("5695PMB01", *products))


@pytest.mark.parametrize(("data", "asked", "why"), [
    (_made_by("569623400", 1) + failing_program(), {}, "name no C compiler, but High Level Assembler (569623400 version 02.04, 2024 day 001). What made QTSTTAB at 3A is not recorded: show c"),
    (_made_by("569623400", 1) + failing_program(), {"section": "QTSTMAIN"}, "the records of section QTSTMAIN name no C compiler, but High"),
    (_made_by("5655EC6", 2) + _made_by("PL/X-390", 1) + failing_program(), {}, "name no C compiler, but PL/X-390 version 02.04"),  # as each program of COBOL 5 and 6
    (failing_program(), {"section": "NONE"}, "This program has no section NONE."),
    (_named("569623400", "5655EC6"), {}, "the records of the program name no C compiler, but High Level Assembler (569623400 version 02.04), Enterprise COBOL 6"),
], ids=["program", "section", "cobol", "no-section", "cobol-not-read"])
def test_what_no_c_compiler_made_is_not_sent(data: bytes, asked: dict[str, str], why: str, decompiler: SimpleNamespace) -> None:
    text, result, _ = _call(data, dataclasses.replace(LOAD, dsorg="PO-E"), over=decompiler.over, show="c", **asked)
    assert why in text and not result["isError"] and decompiler.seen == [] and result["structuredContent"] == _NO_C


@pytest.mark.parametrize(("data", "said"), [
    (_made_by("569623400", 1) + failing_program(), "Compiler: not named in it, so it may be"),
    (_made_by("569623400", 2) + _made_by("5655ZZZ", 1) + failing_program(), "Compiler: 5655ZZZ version 02.04, 2024 day 001, of which none is a C compiler that is known here"),
    (_named("569623400"), "Compiler: High Level Assembler (569623400 version 02.04), of which none"),  # every C program has such a part
    (_named("569623400", "5655ZZZ"), "5655ZZZ version 02.04, of which none"),
    (_named("569623400", "5650ZOS"), "(5650ZOS version 02.04); its records also name High Level"),
], ids=["no-record", "product-not-known", "assembler-alone-not-read", "product-not-known-not-read", "both-not-read"])
def test_a_compiler_that_is_not_known_is_no_proof_against_c(data: bytes, said: str, decompiler: SimpleNamespace) -> None:
    status, answer = _c_answer()
    decompiler.reply = status, {**answer, "functions": answer["functions"] * 2, "functions_total": 3000, "function": _function(name="f0", marks=[], text="x", same_name=2 if data.startswith(_FORMAT_5) else 1, inputs=0)}
    text, _, _ = _call(data, dataclasses.replace(LOAD, dsorg="PO-E"), over=decompiler.over, show="c",
                       **({"function": "f0"} if data.startswith(_FORMAT_5) else {"offset": "3C"} if "not named" in said else {"offset": "1"}))
    assert said in text and "program: 3000; of the first 2, 0 no difference" in text and len(decompiler.seen) == 1
    assert ("Only the C stands here, because the program reader does not read this program. C alone led to more wrong" in text) is ("First its instructions as" not in text) is data.startswith(_FORMAT_5)
    assert "inputs were tried" not in text and ("2 functions of the program have this name" in text) is data.startswith(_FORMAT_5)


@pytest.mark.parametrize(("reply", "said"), [
    ((202, {"state": "running", "phase": "analysis", "seconds": 3}), "is not ready after 1 seconds. The decompiler goes on, or takes it up behind another"),
    *(((422, {"error": code}), why) for code, why in program_c.WHY.items()),
    ((401, {"error": "SECRET WORDS"}), program_c.NO_ANSWER), ((200, b"[]"), program_c.NO_ANSWER), ((200, {"functions": 7}), program_c.NO_ANSWER),
    ((200, json.dumps(_c_answer()[1]).encode() + b" " * program_c.ANSWER_MAX), program_c.NO_ANSWER), (None, program_c.NO_ANSWER),
], ids=lambda one: str(one[0]) if isinstance(one, tuple) else "" if one else "down")
def test_a_decompiler_that_gives_no_c_costs_this_answer_alone(reply: Any, said: str, decompiler: SimpleNamespace, capfd) -> None:
    decompiler.reply = reply
    over = decompiler.over if reply else {**decompiler.over, "decompiler_url": "http://127.0.0.1:1"}
    text, result, _ = _call(_C_PROGRAM, over=over, show="c")
    assert said in text and not result["isError"] and "SECRET" not in text + capfd.readouterr().err and result["structuredContent"] == _NO_C
    # Of one function the same, with the way to its instructions: the others may have their C.
    for one, what, way in (({"function": "report"}, f"report in {LIBRARY}(QTSTPGM)", program_c.INSTEAD_OF),
                           ({"offset": "4a"}, f"the function at offset 4A in {LIBRARY}(QTSTPGM)", " show place and part with offset 4A give the instructions there.")):
        text, result, _ = _call(_C_PROGRAM, over=over, show="c", **one)
        assert "is not ready" in text or f"There is no C of {what}: " in text and f"{said}.{way}\n" in text, text
        assert result["structuredContent"] == _NO_C
    overview, _, _ = _call(_C_PROGRAM, over=over)
    assert "in 2 sections" in overview and overview.index("show c gives its functions as C") < overview.index("Names it needs")


@pytest.mark.parametrize(("data", "asked", "sections"), [
    (failing_program(), {}, ["QTSTMAIN", "QTSTTAB"]),
    (failing_program(), {"show": "part", "section": "QTSTTAB", "offset": "10"}, ["QTSTTAB"]),
    (failing_program(), {"show": "part", "offset": "4A"}, ["QTSTTAB"]),
    (enterprise_cobol(2), {}, ["QTSTCOBL"]),
], ids=["program", "section", "section-by-offset", "cobol"])
def test_the_complete_text_of_a_program_stands_beside_an_answer_that_stays_as_it_is(data: bytes, asked: dict[str, str], sections: list[str]) -> None:
    alone, result, _ = _call(data, **asked)
    assert "complete" not in result["structuredContent"]
    text, result, backend = _call(data, **asked, complete="yes")
    complete = result["structuredContent"]["complete"]
    complete["text"] = _unfolded(complete["text"])
    assert text == alone and complete["lacks"] == "" and complete["language"] == "text" and "It is not the source" in complete["head"] and complete["head"].startswith("This is all of it: ") and complete["goes_on"] == ""
    whole = Text(read_module(data))
    lines = [line for name in sections for line in whole.part(name, 0, 90_000)[0].splitlines() if "ask for the part" not in line]
    assert [line for line in lines if line not in complete["text"]] == [] and [name for name in re.findall(r"^Section (\w+), offsets", complete["text"], re.MULTILINE) if name not in sections] == []
    assert complete["text"].count("' TO W+020(X8)\n") == (2 if "QTSTCOBL" in sections else 0) and "ask for the part" not in complete["text"]  # both programs of the section
    assert len([call for call in backend.calls if "stream" in str(call)]) == 1


def _unfolded(text: str) -> str:
    return text.replace(f"\n{complete_text.MORE}", "")


def _all_parts(data: bytes, over: dict[str, Any] | None = None, **asked: str) -> tuple[list[dict[str, str]], str]:
    """The parts that a user gets who writes "continue" to the end, and all of them one below the other."""
    return _to_the_end(lambda place, first: _call(data, over=over or {}, **(asked if first else {}), complete=place)[1]["structuredContent"]["complete"])  # the place alone says what goes on


def _to_the_end(ask: Callable[[str, bool], dict[str, str]]) -> tuple[list[dict[str, str]], str]:
    parts: list[dict[str, str]] = []
    whole, place = "", "yes"
    while place:
        one = ask(place, not parts)
        assert len(one["text"]) <= complete.CHARS_MAX and len(parts) < 400
        if one["text"]:
            whole += (("\n" if ".0-" not in place else "\n\n") if whole else "") + one["text"]
        parts.append(one)
        place = one["goes_on"]
    return parts, whole


@pytest.mark.parametrize("asked", [{}, {"show": "part", "section": "QTST1"}], ids=["program", "section"])
def test_the_parts_of_a_long_text_are_the_whole_of_it_and_none_is_kept(asked: dict[str, str], monkeypatch) -> None:
    many = load_module({**{f"QTST{n}": ebcdic("".join(f"ROW {k:05} OF TABLE {n} " for k in range(600))) for n in range(3)}, "QTSTMAIN": MAIN})
    (_, one_piece), rooms = _all_parts(many, **asked), []
    for room in (3001, 9000):
        monkeypatch.setattr(complete_text, "ROOM", room)
        parts, whole = _all_parts(many, **asked)
        assert whole == one_piece and max(len(part["text"]) for part in parts) <= room
        assert [int(part["part"].split()[1]) for part in parts] == [*range(1, len(parts) + 1)] and parts[-1]["part"].endswith(f" of {len(parts)}")
        rooms.append(parts)
    if not asked:
        head = rooms[0][0]["head"]
        assert head.startswith('This is part 1 of about ') and ': 1 of 4 sections, from QTST0 to QTST0, which goes on in the next part. Write "continue" for the next part.' in head
        assert "which began in the part before" in rooms[0][1]["head"] and rooms[0][-1]["head"].partition("\n")[0].endswith("It is the last part. One below the other, the parts are the whole text.")
        assert "One below" not in "".join(part["head"] for part in rooms[0][:-1])
        assert [answer for _, answer in program_text.KEPT._held.values() if "D1A40" in answer["text"]] == []


def test_a_program_that_changed_between_two_parts_is_said_and_not_mixed(monkeypatch) -> None:
    monkeypatch.setattr(complete_text, "ROOM", 400)
    place = _call(failing_program(), complete="yes")[1]["structuredContent"]["complete"]["goes_on"]
    same = failing_program()
    for data, at in ((load_module({"QTSTMAIN": MAIN}), place), (same, re.sub(r"p\w+\.", "pFF.", place)), (same, re.sub(r"\.\w+-", ".12-", place))):  # the last: what stands before the place is another text
        complete = _call(data, complete=at)[1]["structuredContent"]["complete"]
        assert complete["text"] == complete["goes_on"] == "" and "it is not what the part before was made from" in complete["head"]


def _every_function(decompiler: SimpleNamespace, functions: list[dict[str, Any]], state: str = "done", older: bool = False, piece: int = 400_000, **more: Any) -> None:
    """A service that lists these functions and gives the one that is asked for, `piece` characters at a time; an `older` one only the first of them."""
    def reply(query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        if older and "from" in query:
            return 400, {"error": "bad_request"}
        _, said = _c_answer()
        said.update({"functions_total": len(functions), "functions": [{key: value for key, value in f.items() if key != "text"} for f in functions], "state": state, **more})
        if "offset" in query or "function" in query:
            one = next(f for f in functions if query.get("offset", f["offset"]) == f["offset"] and query.get("function", f["name"]) == f["name"])
            if "status" in one:
                return one["status"], {"error": "busy"}
            begin, whole = int(query.get("from", "0"), 16), one["text"] or ""
            said["function"] = {"same_name": 1, **one, "marks": [], "text": whole[begin:begin + piece], **({} if older else {"from": begin, "chars": len(whole), "marks_total": 0})}
            said["truncated"] = len(whole) > begin + piece
        return 200, said

    decompiler.reply = reply


def test_the_complete_c_has_every_function_in_order_with_its_check(decompiler: SimpleNamespace) -> None:
    text_of = {"4A": "int second(void)\n{\n  return \"PASSWORD=ZQ7KEY9J\";\n}\n", "0": "int first(void)\n{\n  /* a */ return 1;\n}\n"}
    _every_function(decompiler, [
        _function(name="second", offset="4A", text=text_of["4A"], verdict="differs", why="another value is stored", line=3), _function(name="first*/", offset="0", text=text_of["0"]),
        _function(name="third", offset="60", verdict="not_checked", why="no text: it failed", text=None)], state="running")
    alone, _, _ = _call(_C_PROGRAM, over=decompiler.over, show="c")
    decompiler.seen.clear()
    text, result, _backend = _call(_C_PROGRAM, over=decompiler.over, show="c", complete="yes")
    complete = result["structuredContent"]["complete"]
    assert text == alone and complete["language"] == "c" and complete["title"] == f"{LIBRARY}(QTSTPGM), C made by a decompiler"
    first, second, third = complete["text"].split("\n\n")
    assert first.startswith("/* first* /, 60 bytes from offset 0 on, section QTSTTAB, offset 0 in the section. Checked against the machine code: no difference")
    assert first.endswith(text_of["0"].rstrip("\n")) and "\n  return \"PASSWORD=" in second and "ZQ7" not in complete["text"]
    assert "THIS C DIFFERS FROM THE MACHINE CODE: another value is stored." in second.partition("*/")[0]
    assert third.startswith("/* third, 60 bytes from offset 60 on: the decompiler failed on it, so there is no C.") and complete["goes_on"] == ""
    for said in ("This is not all of it. It has 3 functions, and missing is: the C of functions on which the decompiler failed (third (60)).", "It is not the source", "The decompiler is still checking this program"):
        assert said in complete["head"]
    # z/OS sent the program once, and the service was asked for the list and for each function that has C.
    assert [query.get("offset") for query, _ in decompiler.seen] == [None, "0", "4A"] and [query["wait"] for query, _ in decompiler.seen][1:] == ["0", "0"]


@pytest.mark.parametrize(("fault", "within", "why", "asked"), [
    ({"status": 503}, 40, "the decompiler gave no answer for the next function", 3), ({}, 2, "the time of one read was over", 1)], ids=["no-answer", "no-time"])
def test_a_complete_c_that_ends_early_says_why_and_goes_on_there(fault: dict[str, Any], within: int, why: str, asked: int, decompiler: SimpleNamespace) -> None:
    """After the first function that does not come no other is asked for."""
    second = _function(name="second", offset="4A", text="int second;")
    functions = [_function(name="first", offset="0", text="int first;"), {**second, **fault}, _function(name="third", offset="60", text="int third;")]
    _every_function(decompiler, functions)
    complete = _call(_C_PROGRAM, over=decompiler.over, meta={"rosetta/within-s": within}, show="c", complete="yes")[1]["structuredContent"]["complete"]  # type: ignore[dict-item]
    assert f"because {why}. Write \"continue\"" in complete["head"] and len(decompiler.seen) == asked
    assert complete["text"].endswith("int first;" if asked > 1 else "") and complete["goes_on"].startswith("2-c4A.0-" if asked > 1 else "1-c0.0-")
    functions[1] = second
    other = _call(load_module({"QTSTMAIN": MAIN}), over=decompiler.over, complete=complete["goes_on"])[1]["structuredContent"]["complete"]
    assert other["text"] == other["goes_on"] == "" and "it is not what the part before was made from" in other["head"]
    rest = _call(_C_PROGRAM, over=decompiler.over, complete=complete["goes_on"])[1]["structuredContent"]["complete"]
    assert re.findall(r"^int \w+;", complete["text"] + "\n" + rest["text"], re.MULTILINE) == ["int first;", "int second;", "int third;"] and rest["goes_on"] == ""


def test_the_parts_of_a_long_c_have_every_function_once(decompiler: SimpleNamespace) -> None:
    """A function that is longer than a part ends at the end of a line and goes on in the next; its heading stands once."""
    long = "".join(f"  step({n});\n" for n in range(35_000)).rstrip("\n")
    functions = [_function(name=f"f{n}", offset=f"{n * 16:X}", text=text) for n, text in enumerate(("int a;", long, "int b;", "x" * 90_000, long))]
    _every_function(decompiler, functions)
    parts, whole = _all_parts(_C_PROGRAM, decompiler.over, show="c")
    assert [part["part"] for part in parts][-1] == f"part {len(parts)} of {len(parts)}" and len(parts) == 3
    assert re.sub(r"^/\* f\d, .*\*/\n", "", whole, flags=re.MULTILINE) == "\n\n".join(str(f["text"]) for f in functions) and whole.count("/* f") == 5


def test_the_complete_c_of_one_function_is_all_of_it(decompiler: SimpleNamespace) -> None:
    body = "".join(f"  step({n});\n" for n in range(12_000))
    decompiler.reply = _c_answer(text=body)
    text, result, _ = _call(_C_PROGRAM, over=decompiler.over, show="c", function="report", complete="yes")
    complete = result["structuredContent"]["complete"]
    assert program_c.CUT in text and complete["text"].endswith(body.rstrip("\n")) and complete["head"].startswith("This is all of it: 1 functions.")
    assert "Only functions stand here: data of the program is not listed" in complete["head"]
    assert complete["title"] == f"{LIBRARY}(QTSTPGM) function report, C made by a decompiler" and len(decompiler.seen) == 1


@pytest.mark.parametrize("older", [False, True], ids=["service", "older-service"])
@pytest.mark.parametrize("asked", [{}, {"function": "f1"}], ids=["program", "function"])
def test_a_function_longer_than_an_answer_of_the_service_is_there_to_its_end_or_that_is_said(asked: dict[str, str], older: bool, decompiler: SimpleNamespace) -> None:
    long = "\n".join(f"  step({n:07});" for n in range(32_000))
    _every_function(decompiler, [_function(name=f"f{n}", offset=f"{0x50 + n * 16:X}", text=text) for n, text in enumerate(("int a;", long, "int b;"))], older=older)
    parts, whole = _all_parts(_C_PROGRAM, decompiler.over, show="c", **asked)
    assert long[:399_000] in whole and (long in whole) != older and parts[-1]["head"].startswith(f"This is part {len(parts)} of {len(parts)}")
    for part in parts:
        assert bool(part["lacks"]) == older == ("Missing in it is: the C behind the first 400,000 characters, which the decompiler's older release does not give (f1 (60))" in part["head"])
        assert ("the parts are the whole text" in part["head"]) == (not older and part is parts[-1])


def _switch(routines: int, name: str = "x", entries: int = 0) -> bytes:
    """STM; BALR 12,0; SLL 1,2; L 15,table(1); BR 15; so many routines, LA 2,n and BR 14; the table, which leads to each of them or has so many entries; a text."""
    entries = entries or routines
    table = 16 + 6 * routines
    table += -table % 4
    code = bytes.fromhex(f"90ECD00C 05C0 89100002 58F1C{table - 6:03X} 07FF") + b"".join(bytes.fromhex(f"4120{n:04X} 07FE") for n in range(routines))
    body = code.ljust(table, b"\0") + b"".join((16 + 6 * (n % routines)).to_bytes(4, "big") for n in range(entries))
    return load_module({"QTSTMAIN": body + ebcdic(name)}, addresses=tuple(range(table, table + 4 * entries, 4)))


def test_a_reader_that_does_not_say_whether_its_text_is_whole_makes_no_whole_text() -> None:
    units = [complete.Unit(n, name, 1) for n, name in enumerate(("A", "B"))]

    def heads(room: int, *said: complete.Told) -> list[str]:
        begin, out = complete.START, []
        while begin is not None:
            part = complete.part_of(units, "p", "sections", begin, room, lambda unit: said[unit.number], "m")
            assert part
            out.append(part.said)
            begin = part.next
        return out

    silent, whole = complete.Told("x" * 90), complete.Told("y" * 90, lacks=())
    assert heads(900, whole, whole)[0].startswith("This is all of it") and "are the whole text" in heads(100, whole, whole)[-1]
    assert heads(900, silent, whole)[0].startswith(f"This is not all of it. It has 2 sections, and missing is: {complete.NOT_SAID} (A).")
    for said in ((silent, whole), (whole, silent)):
        assert "whole text" not in heads(100, *said)[-1] and complete.NOT_SAID in " ".join(heads(100, *said))


@pytest.mark.parametrize(("entries", "lacks"), [(4000, ""), (4001, "the rest of a table with more than 4,000 addresses (QTSTMAIN)")])
def test_a_table_is_called_cut_only_where_it_is_and_by_its_own_limit(entries: int, lacks: str) -> None:
    (one,), text = _to_the_end(_read_here(_switch(2, entries=entries), **_WHOLE))
    assert _unfolded(text).count(" L0010, +") == 2000 and one["head"].startswith("This is not all of it. It has 1 sections, and missing is: " + lacks if lacks else "This is all of it: 1 sections.")


@pytest.mark.parametrize("routines", [60, 300])
def test_a_branch_table_stands_in_the_complete_text_with_all_its_targets(routines: int) -> None:
    complete = _call(_switch(routines), complete="yes")[1]["structuredContent"]["complete"]
    table = next(line for line in _unfolded(complete["text"]).split("\n") if "goto by the table" in line)
    assert re.findall(r"\+([0-9A-F]+) (L[0-9A-F]+)", table) == [(f"{4 * n:X}", f"L{16 + 6 * n:04X}") for n in range(routines)]
    assert max(map(len, complete["text"].split("\n"))) <= complete_text.WIDTH and complete["head"].startswith("This is all of it: 1 sections.")


_CONTAINED = enterprise_cobol(3, code="D2CC8020A00E", constants=ebcdic("".join(f"ROW {n:03} " for n in range(26))[:205]).hex())


def _read_here(data: bytes, looks: dict[int, int] | None = None, answer: Callable[..., dict[str, Any]] = child.answer, **order: Any) -> Callable[[str, bool], dict[str, str]]:
    """`_to_the_end` without another process. `looks`: for a request, how often it can look at the clock before its time is over."""
    asked = 0

    def ask(place: str, _first: bool) -> dict[str, str]:
        nonlocal asked
        left, asked = (looks or {}).get(asked, 1 << 30), asked + 1

        def over(self: bounds.Complete, why: str) -> bool:
            nonlocal left
            left -= 1
            self.stopped = self.stopped or (why if left < 0 else "")
            return bool(self.stopped)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(bounds.Complete, "over", over)
            begin = complete.wanted(place)
            assert begin
            return complete_text.of_reader("QTST", begin, data, lambda room, made_from: answer(
                data, **order, seconds=100.0, room=room, begin=str(begin), made_from=made_from)).facts()

    return ask


_WHOLE = {"name": "QTSTPGM", "show": "whole", "section": "", "offset": None, "there": ""}


def test_a_complete_text_of_cobol_says_that_a_constant_without_a_statement_is_not_in_it() -> None:
    (one,), text = _to_the_end(_read_here(enterprise_cobol(code="D2078020A000", constants=ebcdic("REPORT01NOBODY NAMES THIS").hex()), **_WHOLE))
    assert "MOVE 'REPORT01'" in text and "NOBODY NAMES THIS" not in text
    assert "Left out of this text is data that no statement names" in one["head"] and "a constant that a COBOL program or a Java class holds and does not use is not here" in one["head"]


def test_a_text_that_never_comes_is_told_with_a_way_that_works() -> None:
    """The time of every read is over, or the process that reads is ended; a part by its offset comes all the same, up to the end of the one section."""
    data = _switch(250)
    over = _read_here(_CONTAINED, {0: 0}, **_WHOLE)("yes", True)["head"]
    ended = complete_text.of_reader("QTST", complete.START, data, lambda room, made_from: {}).head
    advice = "What works for any size is a part of a section or method by its offset: ask for the part from offset 0 on, and each answer names the next offset."
    assert advice in over and advice in ended and "a section of a program" not in ended
    offset, lines = "0", list[str]()
    while offset:
        text = _call(data, show="part", offset=offset)[0]
        lines += re.findall(r"^ +([0-9A-F]{4}) R2 = ", text, re.MULTILINE)
        goes_on = re.search(r"ask for the part from offset ([0-9A-F]+) for the next ones", text)
        offset = goes_on[1] if goes_on else ""
    assert lines == [f"{16 + 6 * n:04X}" for n in range(250)]


def test_a_program_of_cobol_is_told_from_a_finished_reading_or_not_at_all() -> None:
    (one,), whole = _to_the_end(_read_here(_CONTAINED, **_WHOLE))
    assert _unfolded(whole).count("MOVE 'ROW 000 ROW 001 ") == 3 == _unfolded(whole).count("ROW 024 ROW 0' TO W+020(X205)") and one["lacks"] == ""
    seen = set()
    for looks in (0, 1, 5, 20, 60, 200, 1000, 5000):
        parts, text = _to_the_end(_read_here(_CONTAINED, {0: looks}, **_WHOLE))
        assert text == whole and (len(parts) == 1 or parts[0]["text"] == "" and "because the time of one read was over. Write \"continue\" to ask for it again." in parts[0]["head"])
        seen.add(len(parts))
    assert seen == {1, 2}


@hypothesis.settings(max_examples=60, derandomize=True, database=None, deadline=None)
@hypothesis.given(st.data())
def test_the_parts_of_any_program_are_its_text_in_one_piece(data: st.DataObject) -> None:
    """Assembler with long tables and texts, COBOL with contained programs and long lines, with little room and requests whose time is over."""
    names = [f"{word}{n:03}" for n, word in enumerate(data.draw(st.lists(st.sampled_from(("ALPHA", "BRANCH", "LONG NAME OF A ROW", "PASSWORT")), min_size=1, max_size=60)))]
    if data.draw(st.booleans()):
        program = _switch(routines := data.draw(st.integers(2, 300)), " ".join(names))
        facts = [f"+{4 * n:X} L{16 + 6 * n:04X}" for n in range(routines)] + names
    else:
        text = " ".join(names)[:205].ljust(3, "X")
        program = enterprise_cobol(data.draw(st.integers(1, 3)), code=f"D2{len(text) - 1:02X}8020A00E", constants=ebcdic(text).hex())
        facts = [text.rstrip()]
    (one,), whole = _to_the_end(_read_here(program, **_WHOLE))
    assert [fact for fact in facts if fact not in _unfolded(whole)] == [] and one["lacks"] == "" and " ..." not in whole.replace("L1, L2 ...", "")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(complete_text, "ROOM", data.draw(st.integers(4000, 9000)))
        looks = data.draw(st.dictionaries(st.integers(0, 6), st.integers(0, 400), max_size=4))
        parts, joined = _to_the_end(_read_here(program, looks, **_WHOLE))
    assert _unfolded(joined) == _unfolded(whole) and not any(part["lacks"] for part in parts) and "part before, as it says" not in parts[-1]["head"]


@hypothesis.settings(max_examples=30, derandomize=True, database=None, deadline=None)
@hypothesis.given(st.lists(st.integers(0, 200), min_size=1, max_size=5), st.booleans(), st.integers(700, 4000), st.integers(300, 3000), st.sets(st.integers(1, 12)))
def test_the_parts_of_any_c_are_every_function_or_say_which_is_not(lines: list[int], older: bool, room: int, piece: int, silent: set[int]) -> None:
    texts = ["\n".join([f"void f{n}() {{", *(f"  f{n}_{line}();" for line in range(count)), "}"]) for n, count in enumerate(lines)]
    service, asked = SimpleNamespace(), 0
    _every_function(service, [_function(name=f"f{n}", offset=f"{n * 16:X}", text=text) for n, text in enumerate(texts)], older=older, piece=piece)

    def ask(_config: Any, order: dict[str, Any], *_: Any, begin: int = 0, **__: Any) -> tuple[int, dict[str, Any]]:
        nonlocal asked
        asked += 1
        return (503, {}) if asked in silent else service.reply({"offset": f"{order['at']:X}", **({"from": f"{begin:X}"} if begin else {})})

    order = program_c.Masked("QTST", {"member": "", "what": "", "makers": "", "sections": [], "hidden": [], "masked": False})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(program_c, "_ask", ask)
        patch.setattr(program_c, "CHARS_MAX", room)
        patch.setattr(program_c, "ONE_ANSWER", piece)
        said = {**service.reply({})[1], "engine": "e", "profile": "p"}
        parts, whole = _to_the_end(lambda place, _: program_c._complete(SimpleNamespace(), order, complete.wanted(place), said, 1e9, lambda: 0.0).facts())  # type: ignore[arg-type]
    cut = [n for n, text in enumerate(texts) if older and len(text) > piece]
    assert re.sub(r"^/\* f\d, .*\*/\n", "", whole, flags=re.MULTILINE) == "\n\n".join(text[:piece].rstrip("\n") if n in cut else text for n, text in enumerate(texts))
    heads = " ".join(part["head"] for part in parts if part["text"])
    assert [n for n in range(len(texts)) if re.search(rf"does not give \([^)]*(?:\([0-9A-F]+\), )*[^;]*f{n} ", heads)] == cut and bool(parts[-1]["lacks"]) == bool(cut)


def test_c_is_offered_only_where_the_site_has_a_decompiler(decompiler: SimpleNamespace) -> None:
    text, result, backend = _call(failing_program(), show="c")
    assert result["isError"] and text.startswith("invalid_params: ") and backend.calls == []
    offered = [server._schema(TOOL, bridge.FTPConfig(host="h", user="u", password="p", program_reader=True, **over)) for over in ({}, decompiler.over)]
    assert offered[0] is server.TOOL_SCHEMAS[TOOL] and offered[1]["inputSchema"]["properties"]["show"]["enum"] == ["overview", "place", "part", "c"]
    off, on = (tools_for(_settings(zowe_mcp_program_reader=True, zowe_mcp_program_c=c), None) for c in (False, True))
    asked = {"library": LIBRARY, "member": "QTSTPGM", "show": "c", "function": "report"}
    assert off is TOOLS and off[TOOL].check(asked, (), {}) is None and "decompiler" not in off[TOOL].line + off[TOOL].usage
    assert on[TOOL].line.count(" c") > off[TOOL].line.count(" c") and "place, part or c," in on[TOOL].usage
    read = on[TOOL].check(asked, (), {})
    assert read is not None and live_state.longer_wait(read) == 45.0 and dict(read.sent) == asked
    assert not copies.keeps(TOOL, asked) and copies.keeps(TOOL, {**asked, "show": "part"})  # its check may go on
    words = [live_state.ZosProgram.of(on[TOOL].check({**asked, **more}, (), {}), live_state.LiveResult("live", texts=("x",), acquired_at=_AT)).ledger_line()  # type: ignore[arg-type]
             for more in ({}, {"function": "", "section": "QTSTMAIN", "offset": "1a"}, {"function": "", "offset": "0"}, {"function": "Options::operator new(unsigned long)"})]
    assert [line.partition("): ")[2].partition(" read")[0] for line in words] == [
        "program as C of report", "program as C at QTSTMAIN 1A", "program as C at 0", "program as C of Options::operator new(unsigned long)"]
    none = live_state.LiveResult("live", texts=("x",), acquired_at=_AT, truncated=True, facts=_NO_C)
    words.append(live_state.ZosProgram.of(on[TOOL].check(asked, (), {}), none).ledger_line())  # type: ignore[arg-type]
    assert words[-1].endswith(f": program as C of report read from z/OS, acquired_at {_AT}, outcome: truncated. No C was made for this answer.")
    assert on[TOOL].check({**asked, "function": "f read from z/OS"}, (), {}) is None
    assert [parse_line(line) for line in words] == [EarlierRead("zos", TOOL, f"{LIBRARY}(QTSTPGM)", outcome, _AT) for outcome in (*["complete"] * 4, "truncated")]


def test_the_connector_is_told_how_long_the_agent_waits_for_c() -> None:
    sent: list[tuple[float, dict[str, Any]]] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append((request.extensions["timeout"]["read"], json.loads(request.content)["params"].get("_meta", {})))
        return httpx2.Response(200, json={"result": {"content": [], "isError": False}})

    client = HttpZoweMCP(_settings(zowe_mcp_base_url="http://bridge", zowe_mcp_timeout_s=15.0), httpx2.Client(transport=httpx2.MockTransport(answer)))
    for show, within, further in (("c", None, False), ("c", 21.5, True), ("part", 60.0, False)):
        client.call_tool(TOOL, {"library": LIBRARY, "member": "QTSTPGM", "show": show}, within, further=further)
    assert sent == [(60.0, {"rosetta/within-s": 60}), (21.5, {"rosetta/further": True, "rosetta/within-s": 21}), (15.0, {})]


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
    assert record.line in prompts[0] and record.usage in prompts[1] and "needs from outside, called or not: QTSTSUB" in prompts[2]
    assert ">>  000C AP" in prompts[3]
    said, at = [obs.ledger_line() for obs in ledger.observations], f"read from z/OS, acquired_at {_AT}, outcome: complete."
    assert said[:2] == [f"[z/OS observation] {LIBRARY}(QTSTPGM): program {words} {at}" for words in ("overview", "place QTSTMAIN 12")]
    assert "denied (not_a_program): this member is not a load module" in said[2]
    assert [parse_line(line) for line in said] == [
        EarlierRead("zos", TOOL, f"{LIBRARY}({member})", outcome, _AT)
        for member, outcome in (("QTSTPGM", "complete"), ("QTSTPGM", "complete"), ("OTHER", "denied"))]


@pytest.mark.anyio
@pytest.mark.parametrize("shown", [False, True])
async def test_only_who_shows_an_answer_to_a_reader_asks_for_the_complete_text(shown: bool) -> None:
    """An investigation and the coding loop read programs too, and their records are kept."""
    seen: list[dict[str, Any]] = []

    class Client(_Connector):
        def call_tool(self, name: str, arguments: dict[str, Any], *rest: Any, **more: Any) -> dict[str, Any]:
            seen.append(arguments)
            return super().call_tool(name, arguments, *rest, **more)

    client: Any = Client(failing_program())
    asked = TOOLS[TOOL].check({"library": LIBRARY, "member": "QTSTPGM", "complete": True}, (), {})
    assert asked is not None
    read: Any = await live_reads.read_live(_settings(zowe_mcp_program_reader=True), live_reads.LiveClients(zowe=client), asked, "tag", said=(), request_id="r", step=1,
                                           timeout_s=20.0, max_chars=9000, **({"complete": True} if shown else {}))
    assert [one.get("complete") for one in seen] == ["yes" if shown else None] and (read.complete is not None) is shown
    assert read.ledger_line().endswith("outcome: complete.") and "QTSTTAB, offsets" not in repr(read)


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


def test_of_two_accounts_on_one_system_only_the_one_with_the_key_has_programs_read() -> None:
    config = zos_systems.load(json.dumps({"default": "", "connectors": [
        {"id": name, "url": f"http://{name}", "systems": ["SYSA", "SYST"], "groups": [f"{name}-team"], "hints": [], "program_reader": name == "ops"}
        for name in ("ops", "pay")]}))
    turns = {name: zos_systems.choose(config, None, (f"{name}-team",), ("SYST",)) for name in ("ops", "pay")}
    assert [turn.programs == turn.systems for turn in turns.values()] == [True, False] and not turns["pay"].programs
    assert tools_for(_settings(), turns["ops"])[TOOL].line == TOOLS[TOOL].line
    client = SystemsZoweMCP(config, {name: _Connector(failing_program()) for name in turns})  # type: ignore[dict-item]
    asked = {"library": LIBRARY, "member": "QTSTPGM"}
    assert not client.call_tool(TOOL, asked, system=turns["ops"].place("SYST"))["isError"]
    with pytest.raises(ZoweMCPError) as refused:
        client.call_tool(TOOL, asked, system=turns["pay"].place("SYST"))
    assert refused.value.code == "programs_not_read"


@pytest.mark.parametrize(("given", "offered"), [
    ({}, False), ({"zowe_mcp_program_map": True}, False), ({"zowe_mcp_program_reader": True}, False),
    ({"zowe_mcp_program_reader": True, "zowe_mcp_program_map": True}, True)], ids=["off", "map-alone", "reader-alone", "both"])
def test_the_call_map_is_there_only_while_programs_are_read(given: dict[str, bool], offered: bool) -> None:
    assert (MAP in _settings(**given).tool_research_tool_names()) is offered
    switched = {name.removeprefix("zowe_mcp_"): value for name, value in given.items()}
    assert (MAP in bridge.FTPConfig(host="h", user="u", password="p", enabled_tools=("dataset_read", MAP), **switched).enabled_tools) is offered
    config = zos_systems.load(json.dumps({"default": "", "connectors": [
        {"id": "prod", "url": "http://prod", "systems": ["SYSA"], "groups": ["admins"], "hints": [], "program_reader": True, "program_map": True},
        {"id": "test", "url": "http://test", "systems": ["SYST"], "groups": ["admins"], "hints": [], **switched}]}))
    both = zos_systems.choose(config, None, ("admins",), ("SYSA and SYST",))
    assert tools_for(_settings(), both)[MAP].line == TOOLS[MAP].line + ("" if offered else " Call maps can be read on SYSA only.")
    assert both.take({"library": f"SYST:{LIBRARY}", "member": "X", "libraries": [f"SYST:{OTHER}"]}) == ({"library": LIBRARY, "member": "X", "libraries": [OTHER]}, "SYST")
    assert both.take({"library": f"SYST:{LIBRARY}", "member": "X", "libraries": [f"SYSA:{OTHER}"]}) is None  # of two systems
    client = SystemsZoweMCP(config, {name: _Connector(failing_program()) for name in ("prod", "test")})  # type: ignore[dict-item]
    assert MAP in client.list_tools()
    if not offered:
        with pytest.raises(ZoweMCPError) as refused:
            client.call_tool(MAP, {}, system="SYST")
        assert refused.value.code == "no_program_map"


@pytest.mark.parametrize(("member", "line", "outcome"), [
    ("QTSTA", f"[z/OS observation] {LIBRARY}(QTSTA): program map read from z/OS, acquired_at {_AT}, outcome: complete.", "complete"),
    ("QTSTF", f"[z/OS observation] {LIBRARY}(QTSTF): program map read from z/OS, acquired_at {_AT}, outcome: truncated. Nothing of the program is told.", "truncated"),
    ("QTSTX", f"z/OS read of program map of {LIBRARY}(QTSTX) not used, acquired_at {_AT}, outcome: not_found", "not_found")])
def test_a_map_is_one_read_that_the_answer_cites(member: str, line: str, outcome: str, monkeypatch, _in_this_process) -> None:
    monkeypatch.setattr(live_state, "_utc_now", lambda: _AT)

    class Connector(_Connector):
        def call_tool(self, _name: str, arguments: dict[str, Any], *_: Any, **__: Any) -> dict[str, Any]:
            text, result, _ = _map({"QTSTA": _caller(), "QTSTF": _FORMAT_5}, **{key: value for key, value in arguments.items() if key != "library"})
            if result["isError"]:
                raise ZoweMCPError(*_classify_tool_error([{"type": "text", "text": text}]))
            return result

    asked = TOOLS[MAP].check({"library": LIBRARY, "member": member, "libraries": [OTHER]}, (), {})
    assert asked is not None and datasets_named(asked, [f"{LIBRARY} and {OTHER}"]) and not datasets_named(asked, [LIBRARY])
    seen = live_state.read_named(_settings(zowe_mcp_program_reader=True, zowe_mcp_program_map=True), Connector(), "r", TOOLS[MAP].kind, asked, "tag", step=1)  # type: ignore[arg-type, type-var]
    said = seen.ledger_line()
    assert said.startswith(line) and parse_line(said) == EarlierRead("zos", MAP, f"{LIBRARY}({member})", outcome, _AT)
