"""Program objects, the programs of a PDSE, as text (ADR-0030, decision 10): the same as the load module says, or a refusal with the reason."""

from __future__ import annotations

import json
import re
import struct
import time
from collections.abc import Callable

import pytest

from rosetta.program_reader import links
from rosetta.program_reader import program_object as program_object_reader
from rosetta.program_reader.load_module import Module, Refused, read
from rosetta.program_reader.text import Text
from tests.load_modules import TABLE, ebcdic, enterprise_cobol, load_module
from tests.program_objects import ATTRIBUTES, PAGE, Static, program_object

_ALL = (1, 2, 3, 4)  # the formats that are read
# STM, BALR 12,0; L 15 and BALR 14,15 for each of the two V-type constants; LM, BR 14. At 18 QTSTIN: STM, BR 14. At 20 the address of QTSTIN with its
# first bit on, V(QTSTIN), V(QTSTSUB), and at 2D the address in three bytes behind another byte; at 1004 once more, on the second page.
_CODE = bytes.fromhex("90ECD00C 05C0 58F0C01E 05EF 58F0C022 05EF 98ECD00C 07FE 90ECD00C 07FE 0000 80000018 00000018 00000000 FF000018")


def _assembler(code: bytes, *more: int) -> bytes:
    made = load_module({"QTSTMAIN": code, "QTSTTAB": TABLE}, {0x24: "QTSTIN", 0x28: "QTSTSUB"}, (0x20, 0x2D, *more), {"QTSTIN": 0x18})
    return made.replace(b"\x0c\0\0\x2d", b"\x08\0\0\x2d")


_SMALL, _ASSEMBLER = _assembler(_CODE), _assembler(_CODE.ljust(0x1004, b"\0") + b"\0\0\0\x18", 0x1004)
# The assembler and the binder with their days, and the text of an IDENTIFY statement.
_ORIGIN = b"".join(b"\x80" + bytes([len(one) + 1]) + one for one in (
    b"\x04\x80\x01\0" + ebcdic("569623400 ") + bytes.fromhex("0106 23100F"), b"\x02" + ebcdic("5695PMB01 ") + bytes.fromhex("0103 23101F 012300"),
    b"\x08\0\x01" + bytes.fromhex("23102F") + b"\x05" + ebcdic("FIX 7")))


def _told(module: Module) -> list[str]:
    """Everything that the tools say of a program."""
    text, until = Text(module), time.monotonic() + 60
    return [*text.overview("QTSTPGM", until)[0].split("\n"), links.told(text, until)[0],
            *(text.part(one.name, 0, 90_000)[0] for one in module.sections.values()), text.place("", 0x24, b"")]


_WITH_CLASSES = re.compile(r"(?m)^ class .*\n|^  entries in it: .*\n|^Not loaded with the program, .*\n|(?<=^Section QTST....) of class C_CODE|(?<=^Section QTSTTAB) of class B_TEXT|(?<=D0000 )QTSTTAB: |, C behind the entry QTSTIN")


@pytest.mark.parametrize("form", _ALL)
@pytest.mark.parametrize(("member", "entry", "name"), [(_ORIGIN + _ASSEMBLER, 0x18, "QTSTIN (QTSTMAIN+18)"), (enterprise_cobol(), 0, "QTSTCOBL")], ids=["assembler", "cobol"])
def test_a_program_object_says_what_the_load_module_of_the_same_program_says(member: bytes, entry: int, name: str, form: int) -> None:
    """From format 3 on it is told class by class; there every address counts from the start of its class, and is told as one of the program."""
    told, plain = "\n".join(_told(read(program_object(form, member, entry)))), _told(read(member))
    assert (" class C_CODE:\n" in told and "\nNot loaded with the program, so nothing of it is told: C_COPTIONS (4 bytes).\n" in told) == (form > 2)
    first, entered, rest = _WITH_CLASSES.sub("", told).split("\n", 2)
    assert first == plain[0].replace("a load module", f"a program object (format {form})") and entered == f"Entry: {name}."
    assert rest == "\n".join(plain[2:])


# As a compiler of C makes it: the address of the static data stands at R12+1F4, and the text holds where a part of it begins. L 2,X'1F4'(12); L 3,Q(QTST#S); AR 2,3; L 4,0(,2); L 15,4(,2); BALR 14,15.
_REENTRANT_CODE = bytes.fromhex("90ECD00C 05B0 5820C1F4 5830B01A 1A23 58402000 58F02004 05EF 98ECD00C 07FE 00000000")
_REENTRANT = load_module({"QTSTMAIN": _REENTRANT_CODE, "QTSTTAB": TABLE})
_STATIC = Static((ebcdic("ABCD") + bytes(8)).ljust(2 * PAGE, b"\0") + ebcdic("END "), (0x20,), {4: "QTSTMAIN", 8: "QTSTTAB"}, {4: "QTSTDLL"})
# Another whose first page is left out, with its addresses behind it.
_APART = Static(bytes(PAGE) + bytes(16) + ebcdic("DATA"), (0x20,), {PAGE + 4: "QTSTMAIN", PAGE + 8: "QTSTTAB"}, {PAGE + 4: "QTSTDLL"})


@pytest.mark.parametrize("form", [3, 4])
def test_static_data_is_told_by_its_parts_and_a_page_that_the_copy_lacks_where_it_would_stand(form: int) -> None:
    text = Text(read(program_object(form, _REENTRANT, static=_STATIC)))
    overview, main, data, place = text.overview("QTSTPGM", float("inf"))[0], *(text.part(name, 0, 9000)[0] for name in ("QTSTMAIN", "C_WSA")), text.place("C_WSA", 8, b"")
    assert overview.startswith(f"QTSTPGM: a program object (format {form}) of 84 bytes in 2 sections.\nEntry: QTSTMAIN.\n") and "\nCalls:\n  QTSTDLL: QTSTMAIN+18\n" in overview
    assert "\nThis copy leaves out pages that hold nothing, as the program notes: C_WSA+001000 to C_WSA+001FFF.\nNames it needs from outside, called or not: QTSTDLL\n" in overview
    assert ("\n  000A R3 = word(D0020) (at first Q(QTST#S))\n  000E R2 = R2 + R3\n  0010 R4 = word(QTST#S) (at first X'C1C2C3C4')\n"
            "  0014 R15 = word(QTST#S+4) (at first &QTSTDLL)\n  0018 call QTSTDLL\n") in main
    assert data.split("\n")[1:] == [" D0000 QTST#S: C'ABCD'", " D0004 V(QTSTDLL)", " D0008 V(QTSTTAB)", " D000C 4084X'00'",
                                    " D1000 4096 bytes that hold nothing, as the program notes; this copy leaves them out", " D2000 C'END '"]
    assert place.startswith("Offset 8 of the static data is QTST#S+8.\n") and "\n-> D0008 at first V(QTSTTAB)\n" in place
    assert "Offset 54 is not inside a section of this program, which ends before offset 54." in text.place("", 0x54, b""), "it has no place of its own in the program"
    assert json.loads(links.told(text, float("inf"))[0])["sections"][0]["links"] == [["CALL", "QTSTDLL", "", 0x18, True, "open"]]


@pytest.mark.parametrize("form", _ALL)
def test_an_entry_is_told_with_the_name_that_it_belongs_to(form: int) -> None:
    """The attributes hold that of the program's own name. The one of an alias counts where a name of the program stands at its place, and at the
    start, where also a list without a place points, only where that is the alias itself."""
    aliases = {"QTSTPGM": 0, "QTSTTAB": 0x30, "QTSTMAIN": 0, "QTSTOLD": 0, "QTSTODD": 0x10}

    def told(name: str, names: dict[str, int], change: Callable[[bytes], bytes] = bytes) -> str:
        return Text(read(change(program_object(form, _SMALL, 0x18, names)))).overview(name, float("inf"))[0].split("\n")[1]

    main = "QTSTIN (QTSTMAIN+18)"
    by_list = "Entry: {0}, by the object's own list of names. {0} is an alias; the program's own name, QTSTPGM, is entered at " + main + "."
    assert [told(name, aliases) for name in ("QTSTPGM", "QTSTTAB", "QTSTMAIN")] == [f"Entry: {main}.", *(by_list.format(name) for name in ("QTSTTAB", "QTSTMAIN"))]
    for name in ("QTSTOLD", "QTSTODD"):
        assert told(name, aliases) == f"Entry of the program's own name, QTSTPGM: {main}. {name} is an alias of it and can have an entry of its own, which is not known here."
    assert told("QTSTNEW", aliases) == f"Entry of the program's own name, QTSTPGM: {main}. If QTSTNEW is an alias of it, it can have an entry of its own, which is not known here."
    none = f"Entry of the program's own name: {main}. If QTSTTAB is an alias of it, it can have an entry of its own, which is not known here."
    assert told("QTSTTAB", {}) == none
    rows = struct.pack(">II", 5, 0)  # their count, and the place in the first one
    for at, new in ((0, "00000004"), (0x1E, "0000"), (0x18, "00000000"), (0x1C, "0000"), (0x1C, "0100")):  # a row less; then of QTSTTAB: no mark of an alias, its letters elsewhere, none, too many
        assert told("QTSTTAB", aliases, lambda data, at=at, new=new: _at(data.rindex(rows) + at, new)(data)) == none, (at, new)
    assert told("QTSTTAB", aliases, _for(ebcdic("QTSTOLD QTSTODD "), ebcdic("QTSTTAB QTSTODD "))) == none, "one name twice"


@pytest.mark.parametrize("form", _ALL)
def test_a_patched_section_is_told_and_a_difference_of_two_addresses_is_no_address(form: int) -> None:
    zap = b"\x80\x10\x01\x01\0\x01\x24\x10\x0f" + ebcdic("FIX00001")
    module = read(program_object(form, zap + _SMALL, less=(0x20,)))
    assert [one.patches for one in module.sections.values()] == [["no date"], []]
    assert program_object_reader._day(bytes.fromhex("0000001F")) == "no date", "there is no year 0"
    assert (0x20 in {one.at for one in module.constants}) == (form == 1)


def _at(place: int, new: str) -> Callable[[bytes], bytes]:
    return lambda data: data[:place] + bytes.fromhex(new) + data[place + len(bytes.fromhex(new)):]


def _for(old: bytes, new: bytes) -> Callable[[bytes], bytes]:
    def change(data: bytes) -> bytes:
        assert old in data
        return data.replace(old, new, 1)
    return change


def _to_itself(mark: str, before: int, link: int) -> Callable[[bytes], bytes]:
    """The last table with this mark is followed by itself."""
    def change(data: bytes) -> bytes:
        at = data.rindex(ebcdic(mark)) - before
        return data[:at + link] + at.to_bytes(4, "big") + data[at + link + 4:]
    return change


_NOT_FIT, _DIFFER = " whose records do not fit together", " whose two lists of addresses differ"


@pytest.mark.parametrize(("forms", "change", "why"), [
    (_ALL, _at(12, "05"), "; only formats 1 to 4 are read"),
    (_ALL, _at(ATTRIBUTES + 4, "62"), " with an overlay structure, which is not read"),
    (_ALL, _at(ATTRIBUTES + 5, "C8"), " whose names the binder did not keep"),
    ((2, 3, 4), _at(ATTRIBUTES + 0x1E + 50, "0002"), " with more than one part of text, which is not read"),
    ((2, 3, 4), _at(ATTRIBUTES + 0x1E + 52, "0001"), " that does not hold all of its text"),
    (_ALL, _at(ATTRIBUTES + 10, "00002000"), " that does not hold all of its text"),
    ((2,), _for(ebcdic("C") + b"\x60", ebcdic("C") + b"\0"), " with records of class B_ESD, which is not read"),
    ((2,), _for(ebcdic("B_ESD"), ebcdic("C_WSA")), " with records of class C_WSA, which is not read"),
    ((3, 4), _for(bytes.fromhex("78000000") + bytes(12) + b"\x88", bytes.fromhex("20000000") + bytes(12) + b"\x88"), " with more than one part of text, which is not read"),
    (_ALL, _for(ebcdic("RLD"), ebcdic("XLD")), " with records of class XLD, which is not read"),
    ((2, 3, 4), _for(ebcdic("C") + bytes(3), ebcdic("C") + b"\x40\0\0"), _NOT_FIT),  # the class of the text is of another kind
    ((1,), _for(ebcdic("ER") + bytes(18), ebcdic("PR") + bytes(18)), " with a name of kind PR, which is not read"),
    ((2,), _for(ebcdic("ERER"), ebcdic("PRPR")), " with a name of kind PR, which is not read"),
    (_ALL, _for(bytes.fromhex("0024 00000018"), bytes.fromhex("0030 00000018")), _DIFFER),  # the loader's list names another place
    (_ALL, _for(bytes.fromhex("0024 00000018"), bytes.fromhex("0024 0000001A")), _DIFFER),  # ... another value
    ((1,), _for(bytes.fromhex("20020004"), bytes.fromhex("30020004")), _DIFFER),  # the binder's list has a place less
    ((2, 3, 4), _for(bytes.fromhex("20042001"), bytes.fromhex("30042001")), _DIFFER),
    ((1,), _for(bytes.fromhex("20020004"), bytes.fromhex("20020104")), _NOT_FIT),  # something unknown about an address
    ((2, 3, 4), _for(bytes.fromhex("20042001"), bytes.fromhex("2004A001")), _NOT_FIT),  # an address that is taken off, and none it is taken from
    (_ALL, _at(ATTRIBUTES + 14, "00002000"), _NOT_FIT),  # the entry is in no section
    (_ALL, _for(bytes.fromhex("80000018 00000018 00000000"), bytes.fromhex("80000018 0000001A 00000000")), _DIFFER),  # the text holds another one
    ((1,), _for(bytes.fromhex("00000018 00000000") + ebcdic("LD"), bytes.fromhex("0000001A 00000000") + ebcdic("LD")), _NOT_FIT),  # the name is elsewhere than the call leads
    ((2, 3, 4), _for(bytes.fromhex("00000018") + bytes(16) + ebcdic("LDLD"), bytes.fromhex("0000001A") + bytes(16) + ebcdic("LDLD")), _NOT_FIT),  # ... than the map says
    ((1,), _for(bytes.fromhex("00000001 00000010"), bytes.fromhex("0000FFFF 00000010")), _NOT_FIT),  # more records of compilers than it holds
    ((1,), _to_itself("SECT", 16, 20), _NOT_FIT),
    ((1,), _to_itself("IEWBXLFSCLAS", 0, 28), _NOT_FIT),
    (_ALL, _at(ATTRIBUTES + 0x1E + 14, "00000000"), _NOT_FIT),  # the text is elsewhere than the attribute record says
    (_ALL, _for(b"\0\0\0\1" + ebcdic("NAME"), b"\0\0\0\1" + ebcdic("NONE")), _NOT_FIT),
], ids=["format", "overlay", "no-names", "two-parts", "gaps", "storage", "loaded-class", "another-class", "second-text", "unknown-class", "class-of-text", "kind-1", "kind-2", "place", "value", "place-less-1", "place-less-2", "address-1", "address-2", "entry",
        "text", "name-1", "name-2", "rows", "endless-1", "endless-2", "start", "table"])
def test_a_program_object_that_is_not_borne_out_is_refused_with_its_format_and_the_reason(forms: tuple[int, ...], change: Callable[[bytes], bytes], why: str) -> None:
    for form in forms:
        with pytest.raises(Refused) as refused:
            read(change(program_object(form, _ORIGIN + _ASSEMBLER, static=_APART._replace(offsets=()) if form > 2 else None)))
        assert (refused.value.code, refused.value.why) == ("", f"it is a program object of format {5 if why.startswith(';') else form}{why}")


@pytest.mark.parametrize(("limit", "most"), [("PROGRAM_MAX", 0x1000), ("ROWS_MAX", 7)])
@pytest.mark.parametrize("form", _ALL)
def test_a_program_object_above_a_limit_is_refused_as_too_large(form: int, limit: str, most: int, monkeypatch) -> None:
    monkeypatch.setattr(program_object_reader, limit, most)
    with pytest.raises(Refused, match="program_too_large"):
        read(program_object(form, _ASSEMBLER))


def test_static_data_above_a_limit_is_left_out_with_a_word_and_pages_that_are_only_claimed_are_not_made(monkeypatch) -> None:
    data = program_object(4, _REENTRANT, static=_STATIC)
    monkeypatch.setattr(program_object_reader, "PROGRAM_MAX", 0x2000)
    text = Text(read(data))
    assert "\nNot loaded with the program, so nothing of it is told: C_COPTIONS (4 bytes), C_WSA (8196 bytes, too large to be shown).\n" in text.overview("QTSTPGM", float("inf"))[0]
    assert "\n  000A R3 = word(D0020) (at first Q(QTST#S))\n" in text.part("QTSTMAIN", 0, 9000)[0]
    monkeypatch.setattr(program_object_reader, "WHOLE_MAX", 0x2000)
    with pytest.raises(Refused, match="program_too_large"):
        read(data)


@pytest.mark.parametrize("form", _ALL)
def test_the_copy_that_is_sent_on_holds_nothing_that_the_text_hides_and_is_read_as_the_object_itself(form: int, monkeypatch) -> None:
    """Not in the text and the static data, in EBCDIC and ASCII; nor where it stands without its key word, as a name and in a text of IDENTIFY, or where such a text has another one."""
    remarks = b"".join(b"\x80" + bytes([len(said) + 8]) + bytes.fromhex("080001 23102F") + bytes([len(said)]) + said for said in (ebcdic("FOR ZQ7KEY9J"), ebcdic("PASSWORD=ZQ6KEY9J")))
    member = load_module({"QTSTMAIN": _REENTRANT_CODE + ebcdic("PASSWORD=ZQ7KEY9J,"), "ZQ7KEY9J": TABLE})
    data = program_object(form, remarks + member, static=Static(bytes(PAGE) + b" password=ZQ8KEY9J ", (0x20,)) if form > 2 else None).replace(ebcdic("=********"), ebcdic("=ZQ6KEY9J"))
    module, values = read(data), [ebcdic("ZQ7KEY9J"), ebcdic("ZQ6KEY9J"), *([b"ZQ8KEY9J"] if form > 2 else [])]
    out, hides = program_object_reader.masked(data, module)
    assert hides and [value for value in values if value not in data or value in out] == [] and len(out) == len(data) + (PAGE if form > 2 else 0)
    copy = read(out)
    assert (copy.text, copy.hidden, copy.constants, copy.offsets) == (module.text, module.hidden, module.constants, module.offsets)
    assert [one.name for one in copy.sections.values()][:2] == ["QTSTMAIN", "********"]
    assert program_object_reader.masked(program_object(form, _SMALL)) == (program_object(form, _SMALL), False)
    alone, hides = program_object_reader.masked(data)  # as of an object that is refused
    assert hides and [value for value in values if ebcdic("PASSWORD=") + value in alone or b"password=" + value in alone] == []
    monkeypatch.setattr(program_object_reader, "PROGRAM_MAX", 0x800)  # so the static data is not in the text
    assert [value for value in values if value in program_object_reader.masked(data, read(data))[0]] == []
    monkeypatch.setattr(program_object_reader, "VALUES_MAX", 0)
    with pytest.raises(Refused, match="program_too_large"):
        program_object_reader.masked(data, module)


def _places(module: Module) -> list[object]:
    """Where everything stands, which places hold an address, and where each call leads."""
    known = {n: one.at for n, one in module.sections.items()} | {n: at for n, (_, at) in module.labels.items()}
    return [[(one.at, one.length) for one in module.sections.values()], sorted(known.values()), len(module.externals), len(module.text), module.absent, {at: length for at, (length, _) in module.offsets.items()},
            sorted((one.at, one.length, one.to in module.externals, one.call and known.get(one.to)) for one in module.constants)]


@pytest.mark.parametrize(("form", "member", "static"), [(1, _ORIGIN + _SMALL, None), (2, _ORIGIN + _SMALL, None), (4, _REENTRANT, _APART)], ids=["1", "2", "4"])
def test_no_damage_to_a_program_object_moves_a_place_without_a_word(form: int, member: bytes, static: Static | None) -> None:
    """Every byte of it in turn: the object is refused, or all places are as they were. No length is trusted, so no damage costs time."""
    data = program_object(form, member, static=static)
    whole, longest = _places(read(data)), 0.0
    for at, byte in enumerate(data[8:], 8):
        for change in (0xFF, 0x02):
            began = time.process_time()  # of each read by itself, so that a busy host does not count
            try:
                module = read(data[:at] + bytes([byte ^ change]) + data[at + 1:])
            except Refused as refused:
                assert refused.why or refused.code in ("program_not_whole", "program_too_large")
            else:
                assert _places(module) == whole, f"byte {at:X}"
            longest = max(longest, time.process_time() - began)
    assert longest < 0.5
    for length in range(8, len(data)):
        with pytest.raises(Refused, match="program_not_whole"):
            read(data[:length])
