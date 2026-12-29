"""Program objects made from the load modules of the tests, in the two formats that the reader knows. IBM does not
publish their layout; this is what was found in objects of other people. So a test with them shows that the reader keeps
to it and refuses everything else, not that the layout is right (ADR-0030, decision 10)."""

from __future__ import annotations

import re
import struct
from collections.abc import Container, Mapping, Sequence
from types import MappingProxyType

from rosetta.program_reader.load_module import AddressConstant, Module, read
from tests.load_modules import ebcdic

ATTRIBUTES = 0x78  # where the attribute record stands: behind the head and its eight parts


def _words(*values: int) -> bytes:
    return struct.pack(f">{len(values)}I", *values)


def _even(data: bytes) -> bytes:
    return data + bytes(-len(data) % 4)


def _table(kind: str, *values: int) -> bytes:
    return ebcdic("IEWBXLF ") + _words(20 + 4 * len(values), 1) + ebcdic(kind) + _words(*values)


def _listed(out: bytearray, kind: str, items: Sequence[bytes]) -> int:
    """A table of the places of these items, and the items behind it."""
    at, places = len(out), [len(out) + 24 + 4 * len(items)]
    for one in items:
        places.append(places[-1] + len(one))
    out += _even(_table(kind, len(items), *places[:-1]) + b"".join(items))
    return at


def _name(kind: int, name: str) -> bytes:
    return bytes([kind]) + len(name).to_bytes(2, "big") + ebcdic(name)


def _made(said: str) -> bytes:
    """A compiler or the binder with the day, and the time where there is one, from the words of the reader."""
    found = re.fullmatch(r"(\S+) version (..)\.(..), (\d{4}) day (\d{3})(?: (..):(..))?", said)
    assert found
    clock = bytes.fromhex(f"0{found[6]}{found[7]}00F") if found[6] else b""
    return ebcdic(found[1].ljust(10)) + bytes.fromhex(f"{found[2]}{found[3]}{found[4]}{found[5]}F") + clock


def _remark(said: str) -> bytes:
    day, text = said[:4] + said[9:12], said[13:]
    return bytes.fromhex(day + "F") + len(text).to_bytes(2, "big") + ebcdic(text.ljust(80))


def program_object(form: int, member: bytes, entry: int = 0, names: Mapping[str, int] = MappingProxyType({"QTSTPGM": 0}), less: Container[int] = ()) -> bytes:
    """The program of a load module as a program object of format 1 or 2, entered at `entry`; its list of names has its own, whose row holds 0, and
    then its aliases with their places. `less`: the constants, in format 2, that another address is taken off."""
    m = read(member)
    text, out = m._as_it_is, bytearray(ATTRIBUTES + 0x70)
    listed = _loader([one for one in m.constants if one.to not in m.externals], text)
    out += listed
    start = len(out)
    out += _even(text)
    tables = _first(out, m, start) if form == 1 else _second(out, m, start, less)
    parts = {3: (ATTRIBUTES, 0x70), 5: (ATTRIBUTES + 0x70, len(listed)), 7: (start, len(text)), 8: (tables, len(out) - tables)}
    behind = parts[8]
    if names:
        at, letters = len(out), len(out) + 4 + 16 * len(names)
        parts |= {1: (at, letters - at), 2: (letters, 8 * len(names))}
        out += _words(len(names)) + b"".join(struct.pack(">IIHHI", place, letters + 8 * n, len(name), 0x800 if n else 0, 0) for n, (name, place) in enumerate(names.items()))
        out += b"".join(ebcdic(name.ljust(8)) for name in names)
    out[:ATTRIBUTES] = ebcdic("IEWPLMH ") + _words(ATTRIBUTES, form << 24, len(out), 8) + b"".join(struct.pack(">HHII", n, 0, *parts.get(n, (ATTRIBUTES, 0))) for n in range(1, 9))
    out[ATTRIBUTES:ATTRIBUTES + 0x1E] = struct.pack(">HBB6BII12x", 0x1E, form, 9, 0x42, 0xC0 if len(listed) > 20 else 0xD0, 4, 18, 0, 0, (len(text) + 7) // 8 * 8, entry)
    out[ATTRIBUTES + 0x1E:ATTRIBUTES + 0x70] = struct.pack(">H8x6I16xHH28x", 0x52, len(text), start, behind[1], behind[0], len(listed), ATTRIBUTES + 0x70, 1, 0)
    return bytes(out)


def _loader(bound: list[AddressConstant], text: bytes) -> bytes:
    """The loader's list: per page the places with 4 bytes, with 3, and those with the first bit on."""
    out = b""
    for page in sorted({one.at // 4096 for one in bound}):
        kinds: dict[int, list[tuple[int, int]]] = {1: [], 2: [], 3: []}
        for one in bound:
            if one.at // 4096 == page:
                value = int.from_bytes(text[one.at:one.at + one.length], "big")
                kinds[2 if one.length == 3 else 3 if value >> 31 else 1].append((one.at % 4096, value))
        body = b"".join(struct.pack(">BBH", kind, 0, len(kinds[kind])) + b"".join(struct.pack(">HI", *one) for one in kinds[kind]) for kind in (1, 2) if kinds[kind])
        body += b"".join(struct.pack(">BBHI", 3, 12, *one) for one in kinds[3])
        out += _even(struct.pack(">IHIH", page, 1, 0, sum(map(len, kinds.values()))) + body)
    return ebcdic("IEWPRDT ") + _words(20, 1 << 24, 20 + len(out)) + out


def _first(out: bytearray, m: Module, start: int) -> int:
    """Format 1: the records stand section by section, and in each class by class; that of the binder in a section of its own, which has no name."""
    names = {n: one.name for n, one in m.sections.items()} | {n: name for n, (name, _) in m.labels.items()} | m.externals
    number = {n: at for at, n in enumerate(names, 1)}
    index = len(out)
    out += bytes(40)
    tables = [_listed(out, "NAME", [*(_name(1, name) for name in names.values()), b"\1\0\4\0\0\0\1"]),
              _listed(out, "CLAS", [*(b"\0\x08" + ebcdic(f"@{what:7}") for what in ("TEXT", "IDRB", "IDRL", "IDRU", "IDRZ", "RLD", "ESD")), b""]), len(out)]
    out += _table("ISRT")
    tables.append(len(out))

    def name(kind: str, n: int, owner: int, inside: int = 0, length: int = 0, at: int = 0) -> bytes:
        return _words(number[n], number[owner], inside, length, 0, at, 0) + ebcdic(kind) + bytes(18)

    held: list[tuple[int, list[list[bytes]]]] = [(len(names) + 1, [[], [_made(m.binder).ljust(0x6A, b"\0")]])] if m.binder else []
    for own, one in m.sections.items():
        mine = [c for c in m.constants if one.holds(c.at)]
        held.append((number[own], [
            [_words(start + one.at, 0, one.length)],
            [],
            [_made(said) for said in one.compilers],
            [_remark(said) for said in one.remarks],
            [bytes(16) for _ in one.patches],
            [struct.pack(">IIBBBBII", number[own], number[c.to], 0x10 if c.call else 0x20, 1 if c.to in m.externals else 2, 0, c.length, 0, c.at) for c in mine],
            [name("SD", own, own, 0, one.length, one.at)] + [name("LD", n, own, at=at) for n, (_, at) in m.labels.items() if one.holds(at)]
            + [name("ER", n, own, number[own] if n in m.labels else 0) for n in dict.fromkeys(c.to for c in mine) if n not in m.sections]]))
    for last, (owner, rows) in reversed(list(enumerate(reversed(held)))):
        filled = [(kind, them) for kind, them in enumerate(rows, 1) if them]
        head = len(out)
        out += _table("SECT", 0, owner, head + 32)
        for kind, them in filled:
            begin, size = len(out) + 32, len(them) * len(them[0])
            out += _even(ebcdic("IEWBXLFSCLAS") + _words(kind, begin, len(them), len(them[0]), 0 if kind == filled[-1][0] else (begin + size + 3) // 4 * 4) + b"".join(them))
        if last:
            out[head + 20:head + 24] = _words(len(out))
    out[index:index + 40] = _table("INDX", *tables, len(out))
    return index


def _second(out: bytearray, m: Module, start: int, less: Container[int]) -> int:
    """Format 2: a map of the classes and their sections; the records of a class stand together. With what the assembler noted, and names of no kind."""
    seen = {n: one.name for n, one in m.sections.items()} | {n: name for n, (name, _) in m.labels.items()} | m.externals
    number = {n: at for at, n in enumerate(seen, 1)}  # as other programs see them
    own = {n: at for at, n in enumerate(m.sections, 1)}  # their names as sections, and behind these the classes
    classes = ("TEXT", "ESD", "RLD", "IDRL", "IDRB", "IDRU", "IDRZ")
    names = [*(_name(1, name) for name in seen.values()), *(_name(0x64, one.name) for one in m.sections.values()), *(_name(0x6A, f"B_{what}") for what in classes), _name(0x6A, "C_ADATA0001")]
    behind, among = 1 << 31, len(seen)
    text = behind + len(own) + 1

    def name(kind: str, first: int, owner: int, **places: int) -> bytes:
        words = {0: first, 4: behind + own[owner], 8: places.get("inside", 0), 12: text, 24: places.get("length", 0), 32: places.get("at", 0)}
        return b"".join(_words(words.get(at, 0)) for at in range(0, 52, 4)) + ebcdic(kind.ljust(4)) + bytes(16)

    rows: dict[str, dict[int, list[bytes]]] = {what: {} for what in classes[1:]}
    for n, one in m.sections.items():
        mine = [c for c in m.constants if one.holds(c.at)]
        rows["ESD"][n] = [name("SDSD", behind + own[n], n), name("ED", text, n, length=one.length, at=one.at), name("LDLD", number[n], n, at=one.at), name("", 0, n)]
        rows["ESD"][n] += [name("LDLD", number[label], n, at=at) for label, (_, at) in m.labels.items() if one.holds(at)]
        rows["ESD"][n] += [name("ERER", number[to], n, inside=behind + own[n] if to in m.labels else 0) for to in dict.fromkeys(c.to for c in mine) if to not in m.sections]
        rows["RLD"][n] = [_words(behind + own[n], text, text if c.to == n else behind + own[c.to] if c.to in own else number[c.to], c.at) + bytes(12)
                          + bytes([0x10 if c.call else 0x20, c.length, 0x20 | off, 1, 1 if c.to in m.externals else 2, 0, 0, 0])
                          for c in mine for off in ((0, 0x80) if c.at in less else (0,))]
        rows["IDRL"][n] = [_made(said) for said in one.compilers]
        rows["IDRU"][n], rows["IDRZ"][n] = [_remark(said) for said in one.remarks], [bytes(16) for _ in one.patches]
    if m.binder:
        rows["IDRB"][next(iter(own))] = [_made(m.binder).ljust(0x6A, b"\0")]

    def entry(kind: str, name: int = 0, at: int = 0, length: int = 0, width: int = 1, flags: int = 0) -> bytes:
        return struct.pack(">I1sBHIIIH10x", 0, ebcdic(kind), flags, 0, name, at, length, width)

    size = sum(one.length for one in m.sections.values())
    chart = [entry("M", length=size), entry("C", among + len(own) + 1, start, size)]
    for n, one in m.sections.items():
        chart += [entry("S", among + own[n], one.at, one.length), entry("L", number[n])]
        chart += [entry("L", number[label], at - one.at) for label, (_, at) in m.labels.items() if one.holds(at)]
    for place, by_section in enumerate(rows.values(), 2):
        them = [row for some in by_section.values() for row in some]
        if them:
            chart.append(entry("C", among + len(own) + place, len(out), len(them), len(them[0]), 0x60))
            done = 0
            for n, some in by_section.items():
                chart += [entry("S", among + own[n], done, len(some))] if some else []
                done += len(some)
            out += _even(b"".join(them))
    chart += [entry("C", len(names), len(out), 1, 4, 0x60), entry("S", among + 1, 0, 1)]
    out += bytes(4)
    index = len(out)
    out += bytes(40)
    tables = [_listed(out, "NAME", names)]
    for kind, some in (("PCLS", b""), ("PSEC", b""), ("PMAP", _words(len(chart) + 1) + b"".join([*chart, entry("E")]))):
        tables.append(len(out))
        out += _table(kind) + some
    out[index:index + 40] = _table("INDX", *tables, len(out))
    return index
