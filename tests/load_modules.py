"""Load modules that the tests make themselves, record by record as IBM publishes the layout (z/OS MVS Program
Management: Advanced Facilities, appendix B). Every program here is invented."""

from __future__ import annotations


def ebcdic(text: str) -> bytes:
    return text.encode("cp037")


# STM, BALR 12,0, L 15,=V(QTSTSUB), BALR 14,15, AP TOTAL,FIELD, LM, BR 14; then V(QTSTSUB), TOTAL and FIELD, which is not packed.
MAIN = bytes.fromhex("90ECD00C 05C0 58F0C012 05EF FA32C016C01A 98ECD00C 07FE 00000000 0000000C") + ebcdic("ABC AMOUNT IS NOT A NUMBER")
TABLE = ebcdic("TABLE OF NAMES  ".ljust(48))


def load_module(sections: dict[str, bytes], calls: dict[int, str] | None = None) -> bytes:
    """The bytes of a member with these sections one after the other; `calls`: where a V-type constant stands and for which name."""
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
    starts = range(0, len(text), 1024)
    for start in starts:
        piece = text[start:start + 1024]
        data += b"\x01" + bytes(8) + start.to_bytes(3, "big") + bytes(2) + len(piece).to_bytes(2, "big") + piece
    return data + b"\x0e\0\0\0\0\0" + len(where).to_bytes(2, "big") + bytes(8) + where


def failing_program(**more: bytes) -> bytes:
    return load_module({"QTSTMAIN": MAIN, "QTSTTAB": TABLE, **more}, {0x18: "QTSTSUB"})
