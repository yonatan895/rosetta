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
from rosetta.program_reader.load_module import read as read_module
from rosetta.program_reader.statements import SAYS, SIZES, TERM, flow, instructions
from rosetta.program_reader.text import Text
from tests.load_modules import (
    ASKING,
    MAIN,
    STATEMENTS,
    TABLE,
    cobol_program,
    ebcdic,
    failing_program,
    load_module,
    overlay,
)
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
    ({"show": "part", "section": "QTSTMAIN", "offset": "A"}, ("Section QTSTMAIN", "\n  000A call QTSTSUB\n  000C packed(D001C, 4) = packed(D001C, 4) + packed(D0020, 3)\n",
                                                                  "\n D0020 3: C'ABC'\n", "AMOUNT IS NOT A NUMBER")),
    ({"show": "part", "section": "QTSTTAB"}, ("\n D0000 C'TABLE OF NAMES",)),
    ({"show": "part", "section": "QTSTTAB", "offset": "30"}, ("Offset 30 is not inside section QTSTTAB, which ends before offset 30.",)),
    ({"show": "part", "section": "NOPE"}, ("has no section NOPE. Its sections: QTSTMAIN, QTSTTAB.",)),
], ids=["overview", "place", "other-bytes", "place-in-section", "place-outside", "part", "part-of-a-table", "part-outside", "no-such-section"])
def test_a_program_is_told_as_text(asked: dict[str, str], said: tuple[str, ...]) -> None:
    text, result, backend = _call(failing_program(), **asked)
    assert not result["isError"] and result["structuredContent"] == {"truncated": False}
    assert [one for one in said if one not in text] == [], text
    assert text.startswith(bridge.OBS_BEGIN_PREFIX) and backend.calls.count(("stream_dataset", LIBRARY, "QTSTPGM", "binary")) == 1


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
    (ebcdic("IEWPLMH ") + bytes(80), "program_object"),
    (b"\x02" + ebcdic("ESD") + bytes(76), "not_a_program"),
    (ebcdic("//JOB CARD".ljust(80)), "not_a_program"),
    (overlay(relocated=True), "not_a_program"),
    (overlay(relocated=False), "not_a_program"),
    (load_module({"QTSTHUGE": MAIN}).replace(len(MAIN).to_bytes(3, "big"), (5 << 20).to_bytes(3, "big"), 1), "program_too_large"),
], ids=["a-byte-short", "last-record-missing", "cut-in-the-names", "program-object", "object-deck", "text", "overlay-with-addresses", "overlay", "too-large"])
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


def test_text_behind_a_call_that_does_not_come_back_is_no_instruction() -> None:
    body = bytes.fromhex("90ECD00C 05C0 18F5 05EF") + ebcdic("PASSWORD=ZQ7KEY9J") + bytes(9)
    text = _call(load_module({"QTSTMAIN": body}), show="place", offset="13")[0]
    assert "No instruction is known there" in text and "    0008 BALR" in text and "E9D8" not in text and "Hidden as possible secrets, for the word in front of them: bytes 0013 to 001A. An asterisk" in text


def test_a_value_that_looks_like_instructions_is_not_taken_for_them() -> None:
    """Nothing leads to the value, which reads as two STs, nor to the instructions behind it, one of which seems to jump there."""
    body = bytes.fromhex("90ECD00C 05C0 98ECD00C 07FE") + b"\0" + ebcdic("PASSWORD=&-&-&-&-") + bytes.fromhex("1B33 4780C010 5030D008 07FE")
    text = _call(load_module({"QTSTMAIN": body}), show="place", offset="16")[0]
    assert "No instruction is known there" in text and "? 001E SR    R3,R3" in text and "? 0016" not in text


def test_an_instruction_behind_a_key_word_is_told_as_it_stands() -> None:
    """The text of the WTO ends in PASSWORD: and the program goes on right behind it."""
    data = load_module({"QTSTMAIN": ASKING})
    part, place = _call(data, show="part")[0], _call(data, show="place", offset="22", bytes_at_psw="4110C02A0A01")[0]
    assert "WTO 'TYPE THE PASSWORD:" in part and "WAIT for the ECB at &D0030" in part
    assert "The bytes given stand at this place." in place and "->  0022 LA    R1,D0030" in place and "Hidden" not in part + place


def test_an_address_behind_a_key_word_is_told_as_it_stands() -> None:
    body = bytes.fromhex("07FE0000") + ebcdic("PASSWORD   :") + (0x4C).to_bytes(4, "big") + bytes(0x38) + bytes.fromhex("90ECD00C 98ECD00C 07FE")
    text, _, _ = _call(load_module({"QTSTMAIN": body}, addresses=(0x10,)), show="place", offset="10")
    assert "D0010 A(D004C)" in text and "Hidden" not in text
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
