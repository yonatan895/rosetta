"""Program objects made from the load modules of the tests, in the four formats that the reader knows. IBM does not
publish their layout; this is what was found in objects of other people. So a test with them shows that the reader keeps
to it and refuses everything else, not that the layout is right (ADR-0030, decision 10)."""

from __future__ import annotations

import re
import struct
from collections.abc import Container, Iterable, Mapping, Sequence
from types import MappingProxyType
from typing import NamedTuple

from rosetta.program_reader.load_module import AddressConstant, Module, read
from tests.load_modules import ebcdic

ATTRIBUTES = 0x78  # where the attribute record stands: behind the head and its eight parts
PAGE = 4096
_BINDER = b"\0\0\0\3"  # the name of its own section: a number


class Static(NamedTuple):
    """The static data of a program of format 3 or 4: one part, QTST#S, that is loaded apart. The object leaves out its pages that hold nothing."""

    data: bytes
    offsets: tuple[int, ...] = ()  # words of the text that hold the place of the part in this data
    calls: Mapping[int, str] = MappingProxyType({})  # words of the data that hold where this name of the program stands
    imports: Mapping[int, str] = MappingProxyType({})  # those of them that stand for a name of a DLL


def _words(*values: int) -> bytes:
    return struct.pack(f">{len(values)}I", *values)


def _even(data: bytes, whole: int = 4) -> bytes:
    return data + bytes(-len(data) % whole)


def _table(kind: str, *values: int) -> bytes:
    return ebcdic("IEWBXLF ") + _words(20 + 4 * len(values), 1) + ebcdic(kind) + _words(*values)


def _listed(out: bytearray, kind: str, items: Sequence[bytes]) -> int:
    """A table of the places of these items, and the items behind it."""
    at, places = len(out), [len(out) + 24 + 4 * len(items)]
    for one in items:
        places.append(places[-1] + len(one))
    out += _even(_table(kind, len(items), *places[:-1]) + b"".join(items))
    return at


def _name(kind: int, name: str | bytes) -> bytes:
    return bytes([kind]) + len(name).to_bytes(2, "big") + (name if isinstance(name, bytes) else ebcdic(name))


def _made(said: str) -> bytes:
    """A compiler or the binder with the day, and the time where there is one, from the words of the reader."""
    found = re.fullmatch(r"(\S+) version (..)\.(..), (\d{4}) day (\d{3})(?: (..):(..))?", said)
    assert found
    clock = bytes.fromhex(f"0{found[6]}{found[7]}00F") if found[6] else b""
    return ebcdic(found[1].ljust(10)) + bytes.fromhex(f"{found[2]}{found[3]}{found[4]}{found[5]}F") + clock


def _remark(said: str) -> bytes:
    day, text = said[:4] + said[9:12], said[13:]
    return bytes.fromhex(day + "F") + len(text).to_bytes(2, "big") + ebcdic(text.ljust(80))


def program_object(form: int, member: bytes, entry: int = 0, names: Mapping[str, int] = MappingProxyType({"QTSTPGM": 0}), less: Container[int] = (),
                   static: Static | None = None) -> bytes:
    """The program of a load module as a program object of format 1 to 4, entered at `entry`; its list of names has its own, whose row holds 0, and
    then its aliases with their places. `less`: the constants, from format 2 on, that another address is taken off. From format 3 on the first section
    stands in the class C_CODE and the others in B_TEXT, and there is a class that is not loaded."""
    m = read(member)
    length = 0x70 if form < 3 else 0x80  # of the attribute record
    text, out = m._as_it_is, bytearray(ATTRIBUTES + length)
    known = {name: at for name, at in m.labels.values()} | {one.name: one.at for one in m.sections.values()}
    data, leads = static.data if static else b"", {at: known[name] for at, name in static.calls.items()} if static else {}
    listed = _loader([one for one in m.constants if one.to not in m.externals], text, less if form > 1 else (), leads)
    out += listed
    segments, empty = len(out), [range(at, at + PAGE) for at in range(0, len(data) - PAGE + 1, PAGE) if not any(data[at:at + PAGE])]
    out += bytes(_SEGMENTS + 12 * len(empty) if form > 2 else 0)
    start = len(out)
    out += _even(text, 4 if form < 3 else 8)
    apart = len(out)
    out += _even(data)
    if form > 2:
        out[segments:start] = _of_segments(segments, (start, len(text)), (apart, len(data)), empty)
    tables = _first(out, m, start) if form == 1 else _second(out, m, start, less, form, static, apart)
    parts = {3: (ATTRIBUTES, length), 5: (ATTRIBUTES + length, len(listed)), 6: (segments, start - segments), 7: (start, len(text)), 8: (tables, len(out) - tables)}
    behind = parts[8]
    if names:
        at, letters = len(out), len(out) + 4 + 16 * len(names)
        parts |= {1: (at, letters - at), 2: (letters, 8 * len(names))}
        out += _words(len(names)) + b"".join(struct.pack(">IIHHI", place, letters + 8 * n, len(name), 0x800 if n else 0, 0) for n, (name, place) in enumerate(names.items()))
        out += b"".join(ebcdic(name.ljust(8)) for name in names)
    out[:ATTRIBUTES] = ebcdic("IEWPLMH ") + _words(ATTRIBUTES, form << 24, len(out), 8) + b"".join(struct.pack(">HHII", n, 0, *parts.get(n, (ATTRIBUTES, 0))) for n in range(1, 9))
    there = len(data) - PAGE * len(empty)
    out[ATTRIBUTES:ATTRIBUTES + 0x1E] = struct.pack(">HBB6BII12x", 0x1E, form, 9, 0x42, 0xC0 if len(listed) > 20 else 0xD0, 4, 18, 0, 0, (len(text) + 7) // 8 * 8 + there, entry)
    out[ATTRIBUTES + 0x1E:ATTRIBUTES + 0x70] = struct.pack(">H8x6I16xHH28x", 0x52, len(text), start, behind[1], behind[0], len(listed), ATTRIBUTES + length, 1, 0)
    if form > 2:
        out[ATTRIBUTES + 0x1E + 86:ATTRIBUTES + 0x1E + 94] = _words(there, apart)
    for pages in reversed(empty):
        del out[apart + pages.start:apart + pages.stop]
    return bytes(out)


_SEGMENTS = 16 + 4 + 24 + 20 + 3 * 16 + 20  # bytes of the part about segments, without the rows of empty pages


def _of_segments(at: int, text: tuple[int, int], apart: tuple[int, int], empty: Iterable[range]) -> bytes:
    """Which stretches of the object are loaded: the text, apart from it the static data, and not at all the binder's tables; and which pages hold nothing."""
    rows = [_words(length + -length % 8 if flags < 1 << 30 else length, place, 0, flags) for (place, length), flags in ((text, 0x20000000), (apart, 0x78000000), ((0, 0), 0x88000000)) if length or flags >> 31]
    stretches = ebcdic("IEWPSEGM") + _words(20 + 16 * len(rows), 0x03000000, len(rows)) + b"".join(rows)
    gone, holes = 0, []
    for pages in empty:
        holes.append(_words(apart[0] + pages.start, apart[0] + pages.stop - 1, gone))
        gone += len(pages)
    none = ebcdic("IEWPGSTB") + _words(20 + 12 * len(holes), 0x01000000, len(holes)) + b"".join(holes)
    index = ebcdic("IELSIDX ") + _words(20, 0x01000000, 2) + _words(0x02000000, at + 44, len(stretches), 0x03000000, at + 44 + len(stretches), len(none))
    return (index + stretches + none).ljust(_SEGMENTS + 12 * len(holes), b"\0")


def _loader(bound: list[AddressConstant], text: bytes, less: Container[int], leads: Mapping[int, int]) -> bytes:
    """The loader's list: per page the places with 4 bytes, with 3, and those with the first bit on or with two entries, of which one is taken off;
    then those of the static data that lead into the text."""
    out = b""
    for page in sorted({one.at // PAGE for one in bound}):
        kinds: dict[int, list[tuple[int, int]]] = {1: [], 2: [], 3: []}
        for one in bound:
            if one.at // PAGE == page:
                value = int.from_bytes(text[one.at:one.at + one.length], "big")
                kinds[2 if one.length == 3 else 3 if value >> 31 or one.at in less else 1].append((one.at % PAGE, value))
        body = b"".join(struct.pack(">BBH", kind, 0, len(kinds[kind])) + b"".join(struct.pack(">HI", *one) for one in kinds[kind]) for kind in (1, 2) if kinds[kind])
        two = {at for at, _ in kinds[3] if page * PAGE + at in less}
        body += b"".join(struct.pack(">BBHI", 3, 0x4C, at, 0) + struct.pack(">BBHI", 3, 0x8C, at, value) if at in two else struct.pack(">BBHI", 3, 12, at, value) for at, value in kinds[3])
        out += _even(struct.pack(">IHIH", page, 1, 0, sum(map(len, kinds.values())) + len(two)) + body)
    behind = (len(text) + PAGE - 1) // PAGE
    for page in sorted({at // PAGE for at in leads}):
        body = b"".join(struct.pack(">BBHHI", 4, 12, 1, at % PAGE, to) for at, to in leads.items() if at // PAGE == page)
        out += _even(struct.pack(">IHIH", behind + page, 2, 0, len(body) // 10) + body)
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


def _second(out: bytearray, m: Module, start: int, less: Container[int], form: int, static: Static | None, apart: int) -> int:
    """Formats 2 to 4: a map of the classes and their sections; the records of a class stand together. With what the assembler noted, and names of no kind."""
    seen = {n: one.name for n, one in m.sections.items()} | {n: name for n, (name, _) in m.labels.items()} | m.externals
    known = {name: n for n, name in seen.items()}
    imports = {name: max(seen) + 1 + n for n, name in enumerate(dict.fromkeys(static.imports.values()))} if static else {}
    number = {n: at for at, n in enumerate([*seen, *imports.values()], 1)}  # as other programs see them
    own = {n: at for at, n in enumerate(m.sections, 1)}  # their names as sections, and behind these that of the binder and the classes
    first, *others = m.sections
    loaded = {"B_TEXT": [first, *others]} if form == 2 else {"C_CODE": [first]} | ({"B_TEXT": others} if others else {})
    within = {n: what for what, them in loaded.items() for n in them}
    begins = {what: m.sections[them[0]].at for what, them in loaded.items()}
    records = ("ESD", "RLD", "IDRL", "IDRB", "IDRU", "IDRZ")
    classes = ["B_TEXT", *(f"B_{what}" for what in records), "C_ADATA0001", *(["C_CODE", "C_WSA", "C_COPTIONS"] if form > 2 else [])]
    names = [*(_name(1, name) for name in [*seen.values(), *imports]), *([_name(3, "QTST#S")] if static else []), *(_name(0x64, one.name) for one in m.sections.values()),
             *([_name(0x64, _BINDER)] if form > 2 else []), *(_name(0x6A, name) for name in classes)]
    behind, among = 1 << 31, len(number) + bool(static)
    own_of_binder = len(own) + 1
    class_ = {what: len(own) + (form > 2) + at for at, what in enumerate(classes, 1)}

    def name(kind: str, first: int, owner: int, what: str = "", **places: int) -> bytes:
        words = {0: first, 4: behind + owner, 8: places.get("inside", 0), 12: behind + class_[what] if what else 0, 24: places.get("length", 0), 32: places.get("at", 0)}
        return b"".join(_words(words.get(at, 0)) for at in range(0, 52, 4)) + ebcdic(kind.ljust(4)) + bytes(6) + bytes([places.get("holds", 0)]) + bytes(9)

    def lead(owner: int, what: str, to: int, at: int, kind: int, length: int = 4, off: int = 0, outside: bool = False) -> bytes:
        return _words(behind + owner, behind + class_[what], to, at) + bytes(12) + bytes([kind, length, 0x20 | off, 1, 1 if outside else 2, 0, 0, 0])

    rows: dict[str, dict[int, list[bytes]]] = {what: {} for what in records}
    for n, one in m.sections.items():
        mine, what = [c for c in m.constants if one.holds(c.at)], within[n]
        begin, places = begins[what], {label: at for label, (_, at) in m.labels.items() if one.holds(at)}
        rows["ESD"][own[n]] = [name("SDSD", behind + own[n], own[n]), name("ED", behind + class_[what], own[n], what, length=one.length, at=one.at - begin, holds=2),
                               name("LDLD", number[n], own[n], what, at=one.at - begin), name("", 0, own[n])]
        rows["ESD"][own[n]] += [name("LDLD", number[label], own[n], what, at=at - begin) for label, at in places.items()]
        rows["ESD"][own[n]] += [name("ERER", number[to], own[n], inside=behind + own[n], what=what, at=m.labels[to][1] - begin) if to in m.labels else name("ERER", number[to], own[n])
                                for to in dict.fromkeys(c.to for c in mine) if to not in m.sections]
        rows["RLD"][own[n]] = [lead(own[n], what, behind + class_[what] if c.to == n else behind + own[c.to] if c.to in own else number[c.to], c.at - begin, 0x10 if c.call else 0x20, c.length, off, c.to in m.externals)
                               for c in mine for off in ((0, 0x80) if c.at in less else (0,))]
        rows["RLD"][own[n]] += [lead(own[n], what, among, at - begin, 0x30) for at in (static.offsets if static else ()) if one.holds(at)]
        rows["IDRL"][own[n]] = [_made(said) for said in one.compilers]
        rows["IDRU"][own[n]], rows["IDRZ"][own[n]] = [_remark(said) for said in one.remarks], [bytes(16) for _ in one.patches]
        for c in mine:  # an address counts from the start of the class that it leads into
            if c.to not in m.externals and c.at not in less:
                there = begins[within.get(c.to, what)]
                out[start + c.at:start + c.at + c.length] = (int.from_bytes(out[start + c.at:start + c.at + c.length], "big") - there).to_bytes(c.length, "big")
    if m.binder:
        rows["IDRB"][own_of_binder if form > 2 else 1] = [_made(m.binder).ljust(0x6A, b"\0")]
    if static:
        rows["ESD"][own_of_binder] = [name("ED", behind + class_["C_WSA"], own_of_binder, "C_WSA", length=len(static.data), holds=1), name("PDPD", among, own_of_binder, "C_WSA", length=len(static.data)),
                                      *(name("ERER", number[n], own_of_binder) for n in imports.values())]
        rows["RLD"][own_of_binder] = [lead(own_of_binder, "C_WSA", number[imports[name]], at, 0x10, outside=True) for at, name in static.imports.items()]
        rows["RLD"][own_of_binder] += [lead(own_of_binder, "C_WSA", number[known[name]], at, 0x10) for at, name in static.calls.items()]
        for at, name_ in static.calls.items():
            to = known[name_]
            place = m.sections[to].at if to in m.sections else m.labels[to][1]
            holder = next(n for n, one in m.sections.items() if one.holds(place))
            out[apart + at:apart + at + 4] = (place - begins[within[holder]]).to_bytes(4, "big")

    def entry(kind: str, name: int = 0, at: int = 0, length: int = 0, width: int = 1, flags: int = 0) -> bytes:
        return struct.pack(">I1sBHIIIH10x", 0, ebcdic(kind), flags, 0, name, at, length, width)

    size = sum(one.length for one in m.sections.values())
    chart = [entry("M", length=size)]
    for what, them in loaded.items():
        chart.append(entry("C", among + class_[what], start + begins[what], m.sections[them[-1]].at + m.sections[them[-1]].length - begins[what]))
        for n in them:
            one = m.sections[n]
            chart += [entry("S", among + own[n], one.at - begins[what], one.length), entry("L", number[n])]
            chart += [entry("L", number[label], at - one.at) for label, (_, at) in m.labels.items() if one.holds(at)]
    if static:
        whole = {"at": 0, "length": len(static.data)}
        chart += [entry("C", among + class_["C_WSA"], apart, len(static.data), flags=0x10), entry("S", among + own_of_binder, **whole), entry("P", among, **whole)]
    for what, by_section in rows.items():
        them = [row for some in by_section.values() for row in some]
        if them:
            chart.append(entry("C", among + class_[f"B_{what}"], len(out), len(them), len(them[0]), 0x60))
            done = 0
            for n, some in by_section.items():
                chart += [entry("S", among + n, done, len(some))] if some else []
                done += len(some)
            out += _even(b"".join(them))
    chart += [entry("C", among + class_["C_ADATA0001"], len(out), 1, 4, 0x60), entry("S", among + 1, 0, 1)]
    chart += [entry("C", among + class_["C_COPTIONS"], len(out), 4, 1, 0x40), entry("S", among + 1, 0, 4)] if form > 2 else []
    out += bytes(4)
    index = len(out)
    out += bytes(40)
    tables = [_listed(out, "NAME", names)]
    for kind, some in (("PCLS", b""), ("PSEC", b""), ("PMAP", _words(len(chart) + 1) + b"".join([*chart, entry("E")]))):
        tables.append(len(out))
        out += _table(kind) + some
    out[index:index + 40] = _table("INDX", *tables, len(out))
    return index
