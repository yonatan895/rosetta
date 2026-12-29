# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""A program object, the form of a program in a PDSE, as a binary transfer gives it (ADR-0030, decision 10).

IBM's book of data areas shows the attribute record in it (macro IEWPMAR); the layout of the rest is not published. So a
program is read only where the object itself bears out what was read of it:
- it is of format 1 to 4, and its text, tables and addresses begin where the attribute record says so;
- no record is of an unknown kind, and what is said twice agrees: where the sections and the names in them are;
- above all the places that hold an address: the binder lists them with the names they belong to, the loader with their
  values, both lists have the same places, and the values stand in the text;
- a constant for a call holds the place of the entry that it names, and zero for a name that is not in the program.
From format 3 on the text has several classes, and an address in it counts from the start of the class that it leads
into. There the loader's value is that of the text and the place where the binder says that this class begins. It takes
the place of what stands in the text, so that every address counts from the start of the program.
Everything else is refused with the format and the reason, and nothing of such a program is told."""

from __future__ import annotations

import itertools
import struct
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Final, NamedTuple

from rosetta.program_reader.load_module import (
    CONSTANTS_MAX,
    IN_ASCII,
    PROGRAM_MAX,
    AddressConstant,
    Module,
    Refused,
    Section,
    _masked,
    _name,
    _secrets,
)

ROWS_MAX: Final = CONSTANTS_MAX  # of one table
WHOLE_MAX: Final = 32 * 1024 * 1024  # bytes of an object with the pages that its copy leaves out
VALUES_MAX: Final = 500  # different values behind key words that are looked for in all of an object
_FORMATS: Final = (1, 2, 3, 4)  # that are read
_PAGE: Final = 4096
_NAMES, _LETTERS, _ATTRIBUTES, _LOADER, _SEGMENTS, _TEXT, _BINDER = 1, 2, 3, 5, 6, 7, 8  # parts of an object
_STRETCHES, _EMPTY = 2, 3  # of its part about segments: the segments, and the pages that hold nothing
_APART, _NOT_LOADED = 1 << 30, 1 << 31  # flags of a segment
_ALIAS: Final = 0x0800  # the mark of an alias in its list of names
_VISIBLE, _PART, _OWN = 1, 3, 0x64  # kinds of names: what other programs can see, a part of the static data, a section
_CALL, _ADDRESS, _START = 0x10, 0x20, 0x21  # V-type and A-type constants, and where a class starts
_OFFSET, _LENGTH, _TOKEN, _IMPORT = 0x30, 0x40, 0x50, 0x70  # no addresses: Q-type constants, CXD, a number that the loader sets, and the name of an import
_INSIDE: Final = -1  # the number of no name: an address in the program
_LONGEST: Final = 128  # characters of a name that are shown; those of C++ can have thousands
# The classes of the records that are known. Nothing is taken from symbols for a test (SYM), nor from the first values of static data (PARTINIT), which stand in the text as well.
_KNOWN: Final = frozenset({"TEXT", "ESD", "RLD", "IDRB", "IDRL", "IDRU", "IDRZ", "SYM", "PARTINIT"})
_NOT_READ: Final = ", which is not read"
_DIFFER: Final = " whose two lists of addresses differ"


class _Reason(Exception):
    """Why an object is not read, in words that follow its format."""


class _Row(NamedTuple):
    what: str  # the class of the record, without the sign in front of it
    owner: int  # the section it belongs to
    data: bytes


def _known(rows: list[_Row]) -> list[_Row]:
    if other := {row.what for row in rows} - _KNOWN:
        raise _Reason(f" with records of class {min(other)[:16]}{_NOT_READ}")
    return rows


class _Segment(NamedTuple):
    """A stretch of the object that is loaded in one piece."""

    number: int
    page: int  # its first one, as the loader's list counts them over all segments
    place: int  # in the object
    length: int
    at: int = 0  # in the text of the module


class _Class(NamedTuple):
    segment: _Segment
    start: int  # in its segment
    length: int

    @property
    def at(self) -> int:
        return self.segment.at + self.start


class _Place(NamedTuple):
    """One entry of the binder's list of the places that hold an address."""

    section: Section  # it stands in
    at: int
    length: int
    kind: int
    to: int  # the number of a name that is not in the program
    into: _Class | None = None  # the class that the text counts from, for an address in the program
    stands: int = 0  # where the name stands: what a call holds
    minus: bool = False  # taken off another address


class _Loaded(NamedTuple):
    """One entry of the loader's list."""

    value: int | None  # None: the loader makes it
    segment: int  # that it leads into
    length: int
    minus: bool = False


def _word(data: bytes, at: int) -> int:
    return int(struct.unpack_from(">I", data, at)[0])


def _half(data: bytes, at: int) -> int:
    return int(struct.unpack_from(">H", data, at)[0])


def _letters(data: bytes) -> str:
    return data.decode("cp037")


def _expect(true: bool) -> None:
    if not true:
        raise ValueError


def _rows(data: bytes, at: int, count: int, width: int) -> Iterator[bytes]:
    if count > ROWS_MAX:
        raise Refused("program_too_large")
    _expect(not count or width > 0 and at + count * width <= len(data))
    return (data[one : one + width] for one in range(at, at + count * width, width or 1))


def _upto(length: int, whole: int) -> int:
    return (length + whole - 1) // whole * whole


def read(data: bytes) -> Module:
    if len(data) < 24:
        raise Refused("program_not_whole")
    form = data[12]
    module = Module(b"", {}, {}, {}, [], what=f"a program object (format {form})")
    try:
        if form not in _FORMATS:
            raise _Reason("; only formats 1 to 4 are read")
        _take(*_whole(data), form, module)
    except _Reason as reason:
        why = str(reason)
    except (IndexError, KeyError, StopIteration, ValueError, struct.error):
        why = " whose records do not fit together"
    else:
        return module
    raise Refused("", f"it is a program object of format {form}{why}")


def masked(data: bytes, module: Module | None = None) -> tuple[bytes, bool]:
    """An object as it may be sent on, and whether something in it was masked. Asterisks stand for the values behind key words: in the text where
    `module`, which was read of this object, has them; around it, in names, records and texts of IDENTIFY, for those that stand there, and for each
    value of the text from four bytes on, also without its key word. Without a module all of it is taken for what stands around the text. The
    pages that a copy leaves out stand in it, since nobody who reads it otherwise knows of them."""
    whole = _whole(data)[0] if data[12] in _FORMATS else data
    around, hidden = bytearray(whole), set[int]()
    if module is not None:
        start, size = _parts(whole)[_TEXT]
        for one in _segments(whole, start, size) if whole[12] > 2 else [_Segment(1, 0, start, size)]:
            if one.at + one.length <= len(module.text):  # else it is static data that was too large to be read
                around[one.place : one.place + one.length] = bytes(one.length)
                hidden.update(one.place + at - one.at for at in module.hidden if one.at <= at < one.at + one.length)
    rest = bytes(around)
    found = _secrets(rest)[1] | _secrets(rest, IN_ASCII)[1]
    runs = ([at for _, at in run] for _, run in itertools.groupby(enumerate(sorted(hidden)), lambda one: one[1] - one[0]))
    values = {whole[run[0] : run[-1] + 1] for run in runs if len(run) >= 4}
    if len(values) > VALUES_MAX:
        raise Refused("program_too_large")
    for value in values:
        at = rest.find(value)
        while at >= 0:
            found.update(range(at, at + len(value)))
            at = rest.find(value, at + 1)
    return _masked(whole, found | hidden), bool(found or hidden)


def _parts(data: bytes) -> dict[int, tuple[int, int]]:
    return {_half(row, 0): (_word(row, 4), _word(row, 8)) for row in _rows(data, 24, _word(data, 20), 12)}


def _of_segments(data: bytes, table: int) -> tuple[int, int]:
    """Where the rows of one of the tables about segments begin, and how many it has."""
    at, length = _parts(data)[_SEGMENTS]
    _expect(length > 0)
    begins = next(_word(row, 4) for row in _rows(data, at + 20, _word(data, at + 16), 12) if row[0] == table)
    return begins + 20, _word(data, begins + 16)


def _whole(data: bytes) -> tuple[bytes, list[range]]:
    """The object with all of its pages, and the runs of them that this copy leaves out. A copy can do so with pages that hold nothing, and the
    object says which ones these are."""
    length = _word(data, 16)
    if length <= len(data):
        return data[:length], []
    out, taken = bytearray(), 0
    try:
        empty = [range(_word(row, 0), _word(row, 4) + 1) for row in _rows(data, *_of_segments(data, _EMPTY), 12)]
        _expect(sum(map(len, empty)) == length - len(data) and all(a.stop <= b.start for a, b in itertools.pairwise(empty)))
        if length > WHOLE_MAX:
            raise Refused("program_too_large")
        for run in empty:
            there = run.start - len(out)
            out += data[taken : taken + there] + bytes(len(run))
            taken += there
        out += data[taken:]
        _expect(len(out) == length)
    except (IndexError, KeyError, StopIteration, ValueError, struct.error):
        raise Refused("program_not_whole") from None
    return bytes(out), empty


def _segments(data: bytes, start: int, size: int) -> list[_Segment]:
    """The program's text, and from a new page behind it on what is loaded apart from it."""
    found, page = [_Segment(1, 0, start, size)], 0
    for number, row in enumerate(_rows(data, *_of_segments(data, _STRETCHES), 16), 1):
        length, place, _, flags = struct.unpack(">4I", row)
        if number == 1:
            _expect(place == start and length in (size, _upto(size, 8)) and flags < _APART)
        elif flags < _APART:
            raise _Reason(" with more than one part of text" + _NOT_READ)
        elif flags < _NOT_LOADED and length:
            found.append(_Segment(number, page, place, length, _upto(found[-1].at + found[-1].length, _PAGE)))
        page += _upto(length, _PAGE) // _PAGE
    return found


def _take(data: bytes, empty: list[range], form: int, module: Module) -> None:
    parts = _parts(data)
    (start, size), (tables, _), (loader, loader_size) = parts[_TEXT], parts[_BINDER], parts[_LOADER]
    said = parts[_ATTRIBUTES][0]
    more = said + _half(data, said)
    storage, module.entry = _word(data, said + 10), _word(data, said + 14)
    if data[said + 4] & 0x20:
        raise _Reason(" with an overlay structure" + _NOT_READ)
    if data[said + 5] & 0x08:
        raise _Reason(" whose names the binder did not keep")
    _expect((data[said + 2], _word(data, more + 14), _word(data, more + 22), _word(data, more + 30), _word(data, more + 26)) == (form, start, tables, loader, loader_size))
    if form > 1 and _half(data, more + 50) != 1:
        raise _Reason(" with more than one part of text" + _NOT_READ)
    if form > 1 and _half(data, more + 52) or storage != _upto(size, 8) + (_word(data, more + 86) if form > 2 else 0):
        raise _Reason(" that does not hold all of its text")
    if size > PROGRAM_MAX:
        raise Refused("program_too_large")
    segments = _segments(data, start, size) if form > 2 else [_Segment(1, 0, start, size)]
    _expect(all(one.place + one.length <= len(data) for one in segments))
    text = bytearray(segments[-1].at + segments[-1].length)
    for one in segments:
        text[one.at : one.at + one.length] = data[one.place : one.place + one.length]
    places = _first(data, tables, segments[0], module) if form == 1 else _second(data, tables, form, segments, text, module)
    module.sections = dict(sorted(module.sections.items(), key=lambda one: one[1].at))
    end = 0
    for section in module.sections.values():
        _expect(end <= section.at)
        end = section.at + section.length
    _expect(end <= len(text) and module.entry < size and module.section_at(module.entry) is not None)
    _take_places(text, places, _relocated(data, loader + 20, loader + loader_size, segments), module)
    module.names = _listed(data, *parts.get(_NAMES, (0, 0)), *parts.get(_LETTERS, (0, 0)), module)
    module.absent = [range(first, last) for run in empty for one in segments
                     if (first := one.at + max(run.start - one.place, 0)) < (last := one.at + min(run.stop - one.place, one.length))]
    if len(text) > PROGRAM_MAX:
        _leave_static(module, size)
        del text[size:]
    module.load(bytes(text), size)


def _leave_static(module: Module, size: int) -> None:
    """Leaves out the static data of a program where both together are more than is read."""
    module.aside += [f"{one.within} ({one.length} bytes, too large to be shown)" for one in module.sections.values() if one.apart]
    module.sections = {number: one for number, one in module.sections.items() if not one.apart}
    module.labels = {number: (name, at) for number, (name, at) in module.labels.items() if at < size}
    module.constants = [one for one in module.constants if one.at < size]
    module.offsets = {at: said for at, said in module.offsets.items() if at < size}
    module.absent = [pages for pages in module.absent if pages.start < size]


def _listed(data: bytes, at: int, size: int, letters: int, room: int, module: Module) -> dict[str, int | None]:
    """The names of the program, by the object's own list. An alias has its place there, but the row of the program's own name holds 0 whatever its
    entry is. So a place counts only where a name of the program stands, and at the start only where that is the alias itself. Nothing depends on
    this list but the words about the entry: of one that is not understood nothing is told."""
    stands = {one.at: one.name for one in module.sections.values()} | {place: name for name, place in module.labels.values()}
    found: dict[str, int | None] = {}
    if size != 4 + 16 * (count := _word(data, at) if size >= 4 else 0) or at + size > len(data):
        return {}
    for number, (place, begin, length, flags, _) in enumerate(struct.iter_unpack(">IIHHI", data[at + 4 : at + size])):
        name = _name(data[begin : begin + length])
        if flags & _ALIAS != (_ALIAS if number else 0) or not letters <= begin <= begin + length <= letters + room <= len(data) or not name:
            return {}
        found[name] = module.entry if not number else place if place in stands and (place or stands[place] == name) else None
    return found if len(found) == count else {}  # no name twice


def _take_places(text: bytearray, places: Iterable[_Place], loader: dict[int, list[_Loaded]], module: Module) -> None:
    """The constants that hold an address, once the binder's list and the loader's agree on them. The loader's value is the text and the start of the
    class that it leads into. The difference of two addresses has two entries there: one has a start, the other the rest; it is no address."""
    together: dict[int, list[_Place]] = {}
    for one in places:
        together.setdefault(one.at, []).append(one)
    end = 0
    for at, them in sorted(together.items()):
        section, length, listed = them[0].section, them[0].length, loader.pop(at, [])
        _expect(max(end, section.at) <= at and all(one.length == length for one in them))
        end = at + length
        _expect(end <= section.at + section.length)
        value, over = int.from_bytes(text[at:end], "big"), 1 << 8 * length
        if them[0].kind == _TOKEN:
            _expect(len(them) == 1 and listed == [_Loaded(None, 0, length)])
            continue
        inside = [(one.into, -1 if one.minus else 1) for one in them if one.into is not None]
        imported = next((one for one in them if one.into is None), None) if [one.kind for one in them] == [_CALL, _CALL] and len(inside) == 1 else None
        _expect(len({into.segment for into, _ in inside}) < 2 and sum(-1 if one.minus else 1 for one in them) in ((2,) if imported else (0, 1)))
        if sorted((into.segment.number, length, sign < 0) for into, sign in inside) != sorted((one.segment, one.length, one.minus) for one in listed):
            raise _Reason(_DIFFER)
        if inside:
            if (value + sum(into.start * sign for into, sign in inside) - sum(one.value or 0 for one in listed)) % over or any(one.value is None or one.value >= over for one in listed):
                raise _Reason(_DIFFER)
            value = (value + sum(into.at * sign for into, sign in inside)) % over
            text[at:end] = value.to_bytes(length, "big")
        one = next((one for one in them if one.into is not None), them[0])
        if len(inside) < 2 and not any(other.minus for other in them):
            _expect(one.kind != _CALL or value & ~(1 << 31) == one.stands)
            if imported:
                one, inside, text[at:end] = imported, [], bytes(length)  # what stands there finds the DLL at the first call, and then the address is put there
            module.constants.append(AddressConstant(at, length, _INSIDE if inside else one.to, one.kind == _CALL))
    if loader:
        raise _Reason(_DIFFER)


def _relocated(data: bytes, at: int, end: int, segments: Sequence[_Segment]) -> dict[int, list[_Loaded]]:
    """The loader's list: page by page, each place that holds an address, and the value there."""
    found: dict[int, list[_Loaded]] = {}
    by_number = {one.number: one for one in segments}
    while at < end:
        page, number, left = _word(data, at), _half(data, at + 4), _half(data, at + 10)
        here = by_number[number]
        base, at = here.at + (page - here.page) * _PAGE, at + 12
        while left > 0:
            sort, width, flags, count = data[at] & 0x7F, 8 if data[at] & 0x80 else 4, data[at + 1], _half(data, at + 2)
            if sort in (1, 2):  # places with their values
                _expect(count > 0)
                for row in _rows(data, at + 4, count, 2 + width):
                    found.setdefault(base + _half(row, 0), []).append(_Loaded(int.from_bytes(row[2:], "big"), number, 3 if sort == 2 else width))
                at, left = at + 4 + count * (2 + width), left - count
                continue
            into, at = (count, at + 2) if sort == 4 else (number, at)  # another segment
            place = base + int(struct.unpack_from(">h", data, at + 2)[0])
            _expect(sort in (3, 4, 5) and at + 4 + width <= len(data))
            one = _Loaded(None, 0, 8) if sort == 5 else _Loaded(int.from_bytes(data[at + 4 : at + 4 + width], "big"), into, width, bool(flags & 0x80))
            if flags & 0x10 and sort != 5:  # it began on the page before, whose entries have it as well
                _expect(one in found[place])
            else:
                found.setdefault(place, []).append(one)
            at, left = at + (4 if sort == 5 else 4 + width), left - 1
        at = _upto(at, 4)
    return found


def _tables(data: bytes, at: int) -> dict[str, int]:
    """Where each of the binder's tables begins, by its kind."""
    return {_letters(data[one + 16 : one + 20]): one for one in struct.unpack_from(">4I", data, at + 20)}


def _names(data: bytes, at: int) -> list[tuple[int, bytes]]:
    """The names, with the kind of each, by the numbers that the records use. They stand one behind the other, in format 1 the letters of each on a
    halfword."""
    out, count = [(0, b"")], _word(data, at + 20)
    end = at + 24 + 4 * count
    for row in _rows(data, at + 24, count, 4):
        place = _word(row, 0)
        _expect(place in (end, end | 1))
        end = place + 3 + _half(data, place + 1)
        _expect(end <= len(data))
        out.append((data[place], data[place + 3 : end]))
    return out


def _said(name: bytes) -> str:
    said = "" if name[:1] == b"\0" else _name(name)  # the binder's own names are numbers
    return said if len(said) <= _LONGEST else f"{said[: _LONGEST - 28]}...{said[-25:]}"


def _first(data: bytes, at: int, segment: _Segment, module: Module) -> list[_Place]:
    """Format 1: section by section, and in each class by class, the records of a section."""
    tables = _tables(data, at)
    names = [_said(name) for _, name in _names(data, tables["NAME"])]
    classes = [""]
    for row in _rows(data, tables["CLAS"] + 24, _word(data, tables["CLAS"] + 20) - 1, 4):  # the last one is their end
        place = _word(row, 0)
        classes.append(_name(data[place + 3 : place + 2 + _half(data, place)]))  # behind its sign, an @
    rows: list[_Row] = []
    owners: list[int] = []
    at = tables["SECT"]
    while at:
        following, owner, block = struct.unpack_from(">3I", data, at + 20)
        owners.append(owner)
        while block:
            number, begin, count, width, behind = struct.unpack_from(">5I", data, block + 12)
            rows += [_Row(classes[number], owner, row) for row in _rows(data, begin, count, width)]
            _expect(not behind or behind > block)
            block = behind
        _expect(not following or following > at)
        at = following
    texts: dict[int, int] = {}
    listed: list[tuple[int, ...]] = []
    for what, owner, row in _known(rows):
        if what == "TEXT":
            texts[owner] = _word(row, 0) - segment.place
        elif what == "ESD":
            number, _, inside, length, _, place = struct.unpack_from(">6I", row)
            kind = _letters(row[28:30])
            if kind == "SD":
                module.sections[number] = Section(number, names[number], place, length)
            elif kind == "LD":
                module.labels[number] = names[number], place
            elif kind != "ER":
                raise _Reason(f" with a name of kind {_name(row[28:30])}{_NOT_READ}")
            elif not inside:
                module.externals[number] = names[number]
        elif what == "RLD":
            owner, to, sort, _, zero, length, nothing, place = struct.unpack(">IIBBBBII", row)
            _expect(zero == nothing == 0 and sort in (_CALL, _ADDRESS, _OFFSET, _LENGTH))
            if sort in (_CALL, _ADDRESS):
                listed.append((owner, place, length, sort, to))
    _expect(all(module.sections[owner].at == place for owner, place in texts.items()))
    for owner in owners:  # each is a section, or it holds the binder's record alone
        _expect(owner in module.sections or [row.what for row in rows if row.owner == owner] == ["IDRB"])
    _take_origin(module, rows, {number: [one] for number, one in module.sections.items()})
    stands = {number: at for number, (_, at) in module.labels.items()} | {number: one.at for number, one in module.sections.items()}
    whole = _Class(segment, 0, segment.length)
    return [_Place(module.sections[owner], place, length, sort, to) if to in module.externals else _Place(module.sections[owner], place, length, sort, to, whole, stands[to])
            for owner, place, length, sort, to in listed]


def _second(data: bytes, at: int, form: int, segments: Sequence[_Segment], text: bytearray, module: Module) -> list[_Place]:
    """Formats 2 to 4: a map of the classes and of the sections in each; the records of a class stand together."""
    tables = _tables(data, at)
    found = _names(data, tables["NAME"])
    names = [_said(name) for _, name in found]
    seen = sum(kind in (_VISIBLE, _PART) for kind, _ in found)  # these stand in front

    def number(word: int) -> int:
        return seen + (word & 0x7FFFFFFF) if word & 0x80000000 else word

    fresh = itertools.count(len(names))  # numbers for what has a place: a section can have a piece in several classes, a name can stand at several places
    classes: dict[int, _Class] = {}  # those that are loaded
    aside: dict[int, int] = {}  # the lengths of all others
    records: dict[int, tuple[str, int, int]] = {}
    pieces: dict[tuple[int, int], Section] = {}  # by section and class
    stands: dict[int, set[tuple[int, int]]] = {}  # by name: class, and place in it
    mapped: set[tuple[str | int, ...]] = set()
    rows: list[_Row] = []
    class_, section = 0, Section(0, "", 0, 0)
    for row in _rows(data, tables["PMAP"] + 24, _word(data, tables["PMAP"] + 20), 32):
        kind, flags, (one, place, length, wide) = _letters(row[4:5]), row[5] & 0x60, struct.unpack_from(">3IH", row, 8)
        if kind == "C":
            class_, what = one, names[one]
            _expect(what != "B_TEXT" or not flags)
            if not length or flags == 0x60 and what[:7] == "C_ADATA":  # what the assembler noted of the source
                aside[one] = length * wide
            elif flags == 0x60 and what[:2] == "B_":
                records[one] = what[2:], place, wide
            elif form > 2 and flags == 0x40:
                aside[one] = length
                module.aside.append(f"{what} ({length} bytes)")
            elif not flags and (form > 2 or what == "B_TEXT"):
                home = next(there for there in segments if there.place <= place and place + length <= there.place + there.length)
                _expect(wide == 1 and bool(row[5] & 0x10) == (home.number > 1) and (form > 2 and home.number == 1 or (place, length) == (home.place, home.length)))
                classes[one] = _Class(home, place - home.place, length)
            else:
                raise _Reason(f" with records of class {what[:16]}{_NOT_READ}")
        elif kind == "S" and class_ in classes:
            here = classes[class_]
            _expect(place + length <= here.length and (one, class_) not in pieces)
            section = Section(next(fresh), names[one], here.at + place, length, within=names[class_] if form > 2 else "", apart=here.segment.number > 1)
            module.sections[section.number] = pieces[one, class_] = section
            mapped.add(("SD", one, class_, place, length))
        elif kind == "S" and class_ in records:
            what, begin, width = records[class_]
            if what != "PARTINIT":
                rows += [_Row(what, one, record) for record in _rows(data, begin + place * width, length, width)]
                if len(rows) > 4 * ROWS_MAX:
                    raise Refused("program_too_large")
        elif kind in "LP" and class_ in classes:
            spot = section.at - classes[class_].at + place if kind == "L" else place
            stands.setdefault(one, set()).add((class_, spot))
            mapped.add(("LD", one, class_, spot, 0) if kind == "L" else ("PD", one, class_, spot, length))
        else:
            _expect(kind in "MXE" or class_ in aside)
    listed: set[tuple[str | int, ...]] = set()
    leads: dict[tuple[int, int], tuple[int, int]] = {}  # by section and name: the class and the place in it that the name means there
    outside: set[tuple[int, int]] = set()  # section and name, where it means nothing in the program; 0 for the section: a part, whose record can be that of another one
    for what, _, row in _known(rows):
        if what != "ESD":
            continue
        one, owner, inside, class_, length, place = (number(_word(row, n)) for n in (0, 4, 8, 12, 24, 32))
        kind = _letters(row[52:54])
        if kind == "ED" and class_ in classes:
            if length or form == 2 or (owner, class_) in pieces:  # else it only has parts there, which are merged with those of others
                listed.add(("SD", owner, class_, place, length))
                pieces[owner, class_].data = form > 2 and (row[62] & 3 == 1 or names[class_] == "B_IMPEXP")  # the second is the binder's table of what a DLL gives and needs
        elif kind in ("LD", "PD") and class_ in classes:
            listed.add((kind, one, class_, place, length if kind == "PD" else 0))
        elif kind == "ER" and inside:
            _expect(leads.setdefault((owner, one), (class_, place)) == (class_, place))
        elif kind == "ER" or kind == "PR" and form > 2:
            outside.add((owner if kind == "ER" else 0, one))
            module.externals |= {one: names[one]} if kind == "ER" else {}
        elif kind not in ("SD", "ED", "  ") and class_ not in aside:
            raise _Reason(f" with a name of kind {_name(row[52:54])}{_NOT_READ}")
    _expect(mapped == listed)
    module.labels = {next(fresh): (names[one], classes[of].at + spot) for one, spots in stands.items() if names[one] for of, spot in sorted(spots)}
    alone = {of: there for (_, of), there in pieces.items()}
    several = {of for of, count in Counter(of for _, of in pieces).items() if count > 1}

    def meant(by: int, to: int, class_: int, value: int) -> tuple[int, int]:
        """The class, and the place in it, that a constant of a section leads to. A C++ function that several sources define stands several times:
        the section's own record says which one it means, and that of the binder, which has none, holds one of these places."""
        if to in classes:
            return to, 0
        if found[to][0] == _OWN:
            return class_, pieces[to, class_].at - classes[class_].at
        spots = stands[to]
        if len(spots) > 1 and (by, to) not in leads:
            own = {(of, spot) for of, spot in spots if (by, of) in pieces and pieces[by, of].holds(classes[of].at + spot)}
            spots = own or {(of, spot) for of, spot in spots if spot == value}
        (spot,) = {leads[by, to]} if (by, to) in leads else spots
        _expect(spot in stands[to])
        return spot

    places: list[_Place] = []
    for what, _, row in rows:
        if what != "RLD":
            continue
        by, class_, to, spot = (number(_word(row, n)) for n in (0, 4, 8, 12))
        sort, length, flags, _, state = row[28:33]
        if class_ in aside or sort in (_LENGTH, _IMPORT) or form == 2 and sort == _OFFSET or sort == _START and to not in classes:
            _expect(spot + length <= aside.get(class_, len(text)))
            continue
        holder, at = pieces.get((by, class_)) or alone[class_], classes[class_].at + spot
        _expect(((by, class_) in pieces or class_ not in several) and sort in (_CALL, _ADDRESS, *((_START, _TOKEN, _OFFSET) if form > 2 else ())) and state in (1, 2))
        if sort == _TOKEN or sort != _OFFSET and state == 1:
            _expect(sort == _TOKEN or not outside.isdisjoint({(by, to), (0, to)}))
            places.append(_Place(holder, at, length, sort, to, minus=bool(flags & 0x80)))
            module.externals |= {to: names[to]} if sort != _TOKEN else {}
        elif state == 2:
            value = int.from_bytes(text[at : at + length], "big")
            of, stand = meant(by, to, class_, value)
            if sort == _OFFSET:
                _expect(holder.at <= at and at + length <= holder.at + holder.length)
                more = value - (stand if names[to] else 0)
                module.offsets[at] = length, f"Q({names[to] or names[of]}{f'{more:+X}' if more else ''})"
            else:
                places.append(_Place(holder, at, length, sort, _INSIDE, classes[of], classes[of].at + stand, bool(flags & 0x80)))
    made: dict[int, list[Section]] = {}
    for (one, _), section in pieces.items():
        made.setdefault(one, []).append(section)
    _take_origin(module, rows, made)
    return places


def _day(data: bytes) -> str:
    """Packed YYYYDDD as a year and a day."""
    digits = data.hex()[:7]
    return f"{digits[:4]} day {digits[4:]}" if len(digits) == 7 and digits.isdigit() and int(digits[:4]) and 1 <= int(digits[4:]) <= 366 else "no date"


def _take_origin(module: Module, rows: list[_Row], made: Mapping[int, Sequence[Section]]) -> None:
    """Who made what, and when: compilers, binder, IDENTIFY texts, and which sections were patched. `made`: the pieces of each section."""
    for what, owner, row in rows:
        product = f"{_name(row[:10])} version {row[10:11].hex()}.{row[11:12].hex()}, {_day(row[12:16])}"
        if what == "IDRB":
            clock = row[16:20].hex()
            module.binder = product + (f" {clock[1:3]}:{clock[3:5]}" if clock[:7].isdigit() else "")
        for section in made.get(owner, ()):
            if what == "IDRL":
                section.compilers.append(product)
            elif what == "IDRU":
                said = row[6 : 6 + _half(row, 4)]
                section.remarks.append(f"{_day(row[:4])} {_name(_masked(said, _secrets(said)[1]))}")
            elif what == "IDRZ":  # no object with one was at hand, so only that it is there is told
                section.patches.append("no date")
