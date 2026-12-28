"""Load modules that the tests make themselves, record by record as IBM publishes the layout (z/OS MVS Program
Management: Advanced Facilities, appendix B). Every program here is invented."""

from __future__ import annotations


def ebcdic(text: str) -> bytes:
    return text.encode("cp037")


# STM, BALR 12,0, L 15,=V(QTSTSUB), BALR 14,15, AP TOTAL,FIELD, LM, BR 14; then V(QTSTSUB), TOTAL and FIELD, which is not packed.
MAIN = bytes.fromhex("90ECD00C 05C0 58F0C012 05EF FA32C016C01A 98ECD00C 07FE 00000000 0000000C") + ebcdic("ABC AMOUNT IS NOT A NUMBER")
TABLE = ebcdic("TABLE OF NAMES  ".ljust(48))
# STM, BALR 12,0; R3 = 0; LA 4,3; loop: A 3,=F'5', BCT 4,loop; CLI 0(5),C'Y', BNE over; LA 1,message, SVC 35; over: BAL 14,routine; LM, BR 14.
# The routine: ST 3,TOTAL, BR 14. Then F'5', TOTAL and the message.
STATEMENTS = bytes.fromhex("90ECD00C 05C0 1B33 41400003 5A30C02E 4640C006 95E85000 4770C01C 4110C03A 0A23 45E0C026 98ECD00C 07FE"
                           "5030C032 07FE 0000 00000005 00000000 00000000 000F0000") + ebcdic("REPORT DONE")


# STM, BALR 12,0; BAL 1,over the parameters of a WTO whose text ends in a key word; over: SVC 35, LA 1,ECB, SVC 1; LM, BR 14; the ECB.
ASKING = bytes.fromhex("90ECD00C 05C0 4510C01A 00160000") + ebcdic("TYPE THE PASSWORD:") + bytes.fromhex("0A23 4110C02A 0A01 98ECD00C 07FE 0000 00000000")


def load_module(sections: dict[str, bytes], calls: dict[int, str] | None = None, addresses: tuple[int, ...] = (), inside: dict[str, int] | None = None) -> bytes:
    """The bytes of a member with these sections one after the other; `calls`: where a V-type constant stands and for
    which name; `addresses`: where an address inside the first section stands; `inside`: more names of the first section, with their places."""
    calls, inside = calls or {}, inside or {}
    entries, text = [], b""
    for name, body in sections.items():
        entries.append(ebcdic(name.ljust(8)) + b"\0" + len(text).to_bytes(3, "big") + b"\0" + len(body).to_bytes(3, "big"))
        text += body
    entries += [ebcdic(name.ljust(8)) + b"\x03" + at.to_bytes(3, "big") + bytes(4) for name, at in inside.items()]
    where = b""
    for at, name in calls.items():
        if name not in inside:
            entries.append(ebcdic(name.ljust(8)) + b"\x02" + bytes(7))
        number = len(sections) + [*inside].index(name) + 1 if name in inside else len(entries)
        where += number.to_bytes(2, "big") + b"\0\x01" + b"\x1c" + at.to_bytes(3, "big")
    where += b"".join(b"\0\x01\0\x01\x0c" + at.to_bytes(3, "big") for at in addresses)
    names = b"".join(entries)
    data = b"\x20\0\0\0" + (1).to_bytes(2, "big") + len(names).to_bytes(2, "big") + names
    starts = range(0, len(text), 1024)
    for start in starts:
        piece = text[start:start + 1024]
        data += b"\x01" + bytes(8) + start.to_bytes(3, "big") + bytes(2) + len(piece).to_bytes(2, "big") + piece
    return data + b"\x0e\0\0\0\0\0" + len(where).to_bytes(2, "big") + bytes(8) + where


def overlay(relocated: bool) -> bytes:
    """A root and two parts, QTSTA and QTSTB, that lie at the same address, each the end of a segment. `relocated`: a
    segment ends with the record of its address constants, as it does where it holds one."""
    parts = {"QTSTROOT": (1, 0, bytes.fromhex("90ECD00C 07FE 0000")), "QTSTA": (2, 8, bytes.fromhex("41300001 07FE 0000")), "QTSTB": (3, 8, bytes.fromhex("41300002 07FE 0000"))}
    names = b"".join(ebcdic(name.ljust(8)) + b"\0" + at.to_bytes(3, "big") + bytes([segment]) + len(body).to_bytes(3, "big")
                     for name, (segment, at, body) in parts.items())
    data = b"\x20\0\0\0" + (1).to_bytes(2, "big") + len(names).to_bytes(2, "big") + names
    for number, (_, at, body) in enumerate(parts.values(), 1):
        end = 8 if number == len(parts) else 0
        data += bytes([(1 if relocated else 5 | end)]) + bytes(8) + at.to_bytes(3, "big") + bytes(2) + len(body).to_bytes(2, "big") + body
        if relocated:
            data += bytes([6 | end]) + bytes(5) + (8).to_bytes(2, "big") + bytes(8) + 2 * number.to_bytes(2, "big") + b"\x0c" + (at + 4).to_bytes(3, "big")
    return data


def failing_program(**more: bytes) -> bytes:
    return load_module({"QTSTMAIN": MAIN, "QTSTTAB": TABLE, **more}, {0x18: "QTSTSUB"})


def cobol_program(cells_end: int = 0x140, storage: int = 0x100) -> bytes:
    """A program with the frame of a COBOL compiler: a paragraph that is performed three times moves a field and adds
    it. `cells_end` and `storage` are the lengths that its own table states."""
    start, table = 0x120, 0x200
    paragraph = bytes.fromhex("D20280208030 FA3280108020 5820D100 07F2")  # MVC, AP, back by the address in the save area
    code = bytes.fromhex("18D1 5880912C")
    to = 6 + 3 * 14 + 2
    for _ in range(3):  # LARL 2,behind; ST 2,100(,13); BRC 15,paragraph
        code += bytes.fromhex("C020 00000007 5020D100")
        code += b"\xa7\xf4" + ((to - len(code)) // 2).to_bytes(2, "big")
    code += bytes.fromhex("07FE") + paragraph
    body = bytearray(0x400)
    for at, piece in {
        0: b"\x47\xf0\xf0\x70\0" + ebcdic("CEE"), 0x40: table.to_bytes(4, "big"), 0x4C: start.to_bytes(4, "big"),
        0x70: bytes.fromhex("58E0F04C 58F0F0F0 07FF"), start: code, table + 0x48: ebcdic("3TGT"),
        table + 0x68: storage.to_bytes(4, "big"), table + 0x84: cells_end.to_bytes(4, "big"),
    }.items():
        body[at:at + len(piece)] = piece
    return load_module({"QTSTCOB": bytes(body)}, {0xF0: "QTSTINIT"}, (0x40, 0x4C))


# Addresses inside a program of Enterprise COBOL 4 as this file makes it: where they stand in it, and to which offset of it they lead.
_COBOL_4 = {0x40: 0x290, 0x4C: 0x200, 0x100: 0x120, 0x104: 0x200, 0x290: 0x2A0, 0x294: 0x2C8, 0x298: 0x300, 0x3E8: 0x100}
_COBOL_4_NORENT = {0x40: 0x300, 0x4C: 0x200, 0x100: 0x120, 0x104: 0x200, 0x190: 0x1F8, 0x3E8: 0x100, 0x428: 0x470}


def cobol_call(*arguments: str) -> str:
    """The code of a CALL as COBOL makes it; each argument is the instruction that loads its address into register 2."""
    stored = "".join(f"{load}5020D{0x1C0 + 4 * n:03X}" for n, load in enumerate(arguments))
    return stored + f"9680D{0x1BC + 4 * len(arguments):03X} 4110D1C0 58F0C008 05EF"


def enterprise_cobol(programs: int = 1, statements: int = 0x200, optimize: bool = False, code: str = "", constants: str = "", still: int = 0,
                     called: str = "QTSTSUB", beside: dict[str, bytes] | None = None) -> bytes:
    """A program with the frame of Enterprise COBOL 4: MOVE 'REPORT01'; IF 'Y' ADD an amount of the caller; PERFORM a
    paragraph; CALL QTSTSUB; GOBACK. `programs`: so many of them in one section. `statements`: where the head says that
    they begin; elsewhere than at 200 the program contradicts itself. `optimize`: whether the head says OPTIMIZE.
    `code`, `constants`: other statements from 222 on instead of these, and their constants behind the two words. `called`: the program of the CALL. `beside`: sections behind it.
    `still`: NORENT with so many bytes of WORKING-STORAGE at 480, 'NOT RUN ' 70 before its end and the address of that at 130 and 134; and a
    file QTSTIN, whose control block and record the two cells behind the last one for WORKING-STORAGE lead to: 134 and 138 where 4 K are enough."""
    body = bytearray(0x400)
    for at, piece in {
        0x00: bytes.fromhex("47F0F02800C3C5C5 00000200"), 0x14: b"\x98\xce", 0x28: bytes.fromhex("90ECD00C 4110F038 98EFF04C 07FF"),
        0x68: ebcdic("20201231235959040100"), 0x84: bytes([0x20, 2 * optimize, 0x40, 0x40]), 0x94: b"\x08", 0x9C: bytes.fromhex("00000005 00000007"), 0xAC: b"\0\x08" + ebcdic("QTSTCOBL"),
        0x10C: b"\0\0\0\x01", 0x120: ebcdic("REPORT01DONE  "),
        # LR; L 12, 10, 11, 8, 7: tables, constants, code, WORKING-STORAGE, the caller's item; ICM, TM, OI: called before?
        0x200: bytes.fromhex("18D1 58C090E8 58A0C000 58B0C004 5880912C 58709134 BF2F90F0 914090F4 964090F4"
                             # MVC; CLI, BNE, AP; MVC, LA, ST, B, MVC: PERFORM; LA, ST, OI, LA, L, BALR: CALL.
                             "D2078020A000 95E87000 4770B036 FA3280107001 D203D11CD108 4120B048 5020D108 47F0B068 D203D108D11C"
                             "41208010 5020D1C0 9680D1C0 4110D1C0 58F0C008 05EF 47F0B076"
                             # The paragraph: MVC, and back by the address in the save area. The way out: L, S, L, LM, BR 14.
                             "D2058028A008 5820D108 07F2 0000 582090F0 5B20C00C 58D0D004 98ECD00C 07FE"),
        # Three areas and their lengths; the routine that fills in their addresses.
        0x2A4: b"\0\x03", 0x2B5: bytes.fromhex("0000000138 0000000028 0000000030"),
        0x2C8: bytes.fromhex("58102000 D2FF10003000 58402004 50401128 58402008 5040112C 07FE"),
    }.items():
        body[at:at + len(piece)] = piece
    if code:
        new = bytes.fromhex(code) + body[0x28E:0x2A0]
        body[0x222:0x2A0] = new.ljust(0x7E, b"\0")
        body[0x12E:0x12E + len(bytes.fromhex(constants))] = bytes.fromhex(constants)
    places = _COBOL_4
    if still:
        item, block, cell = 0x410 + still, 0x480 + still, 0x434 + (still - 1) // 4096 * 4
        body[0x86], body[0x290:], body[0x348:0x34C] = 0, bytes(0x340 + still), ebcdic("3TGT")
        body[item:item + 8] = ebcdic("NOT RUN ")
        body[0x158:0x178] = ebcdic("FIB") + b"\0\x01\0" + ebcdic("QTSTIN  ") + b"\0\x84\x80" + bytes(14) + b"\x50"
        body[0x1DA:0x1E0], body[block:block + 3] = ebcdic("INPUT1"), ebcdic("FCB")
        body[0x384:0x388] = (cell + 8 - 0x300).to_bytes(4, "big")
        body[0x1F8:0x1FC] = b"\0\x09" + (cell + 4 - 0x300).to_bytes(2, "big")
        places = {**_COBOL_4_NORENT, 0x130: item, 0x134: 0x80000000 + item, **{0x42C + at // 1024: 0x480 + at for at in range(0, still, 4096)},
                  cell: block, cell + 4: block + 0x100, block + 0xA4: 0x158}
    whole = b""
    for n in range(programs):
        for at, to in places.items():
            body[at:at + 4] = ((statements if at == 0x4C else to) + n * len(body)).to_bytes(4, "big")
        whole += body
    return load_module({"QTSTCOBL": whole, **(beside or {})}, {n * len(body) + at: name for n in range(programs) for at, name in ((0x50, "QTSTINIT"), (0x108, called))},
                       tuple(n * len(body) + at for n in range(programs) for at in places))