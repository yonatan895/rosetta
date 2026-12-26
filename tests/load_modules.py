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


def load_module(sections: dict[str, bytes], calls: dict[int, str] | None = None, addresses: tuple[int, ...] = ()) -> bytes:
    """The bytes of a member with these sections one after the other; `calls`: where a V-type constant stands and for
    which name; `addresses`: where an address inside the first section stands."""
    calls = calls or {}
    entries, text = [], b""
    for name, body in sections.items():
        entries.append(ebcdic(name.ljust(8)) + b"\0" + len(text).to_bytes(3, "big") + b"\0" + len(body).to_bytes(3, "big"))
        text += body
    entries += [ebcdic(name.ljust(8)) + b"\x02" + bytes(7) for name in calls.values()]
    names = b"".join(entries)
    data = b"\x20\0\0\0" + (1).to_bytes(2, "big") + len(names).to_bytes(2, "big") + names
    first = len(sections) + 1
    where = b"".join((first + n).to_bytes(2, "big") + b"\0\x01" + b"\x1c" + at.to_bytes(3, "big") for n, at in enumerate(calls))
    where += b"".join(b"\0\x01\0\x01\x0c" + at.to_bytes(3, "big") for at in addresses)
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

