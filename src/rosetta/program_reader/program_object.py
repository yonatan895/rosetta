# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""A program object, the form of a program in a PDSE, as a binary transfer gives it (ADR-0030, decision 10).

IBM's book of data areas shows the attribute record in it (macro IEWPMAR); the layout of the rest is not published. So a
program is read only where the object itself bears out what was read of it:
- it is of format 1 or 2, and its text, tables and addresses begin where the attribute record says so;
- no record is of an unknown kind, and what is said twice agrees: where the sections and the names in them are;
- above all the places that hold an address: the binder lists them with the names they belong to, the loader with their
  values, both lists have the same places, and the values stand in the text;
- a constant for a call holds the place of the entry that it names, and zero for a name that is not in the program.
Everything else is refused with the format and the reason, and nothing of such a program is told."""

from __future__ import annotations

import struct
from collections.abc import Iterator
from typing import Final, NamedTuple

from rosetta.program_reader.load_module import (
    CONSTANTS_MAX,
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
_NAMES, _LETTERS, _ATTRIBUTES, _LOADER, _TEXT, _BINDER = 1, 2, 3, 5, 7, 8  # parts of an object
_ALIAS: Final = 0x0800  # the mark of an alias in its list of names
_CALL, _ADDRESS = 0x10, 0x20  # V-type and A-type constants
_LENGTHS: Final = (0x30, 0x40)  # Q-type constants and CXD, which hold no address
# The classes of the records that are known. Nothing is taken from symbols for a test (SYM).
_KNOWN: Final = frozenset({"TEXT", "ESD", "RLD", "IDRB", "IDRL", "IDRU", "IDRZ", "SYM"})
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


class _Place(NamedTuple):
    """One entry of the binder's list of the places that hold an address."""

    owner: int  # the section it stands in
    at: int
    length: int
    to: int
    kind: int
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


def read(data: bytes) -> Module:
    if len(data) < 24:
        raise Refused("program_not_whole")
    form, length = data[12], _word(data, 16)
    module = Module(b"", {}, {}, {}, [], what=f"a program object (format {form})")
    try:
        if form not in (1, 2):
            raise _Reason("; only formats 1 and 2 are read")
        if length > len(data):
            raise Refused("program_not_whole")
        _take(data[:length], form, module)
    except _Reason as reason:
        why = str(reason)
    except (IndexError, KeyError, ValueError, struct.error):
        why = " whose records do not fit together"
    else:
        return module
    raise Refused("", f"it is a program object of format {form}{why}")


def _parts(data: bytes) -> dict[int, tuple[int, int]]:
    return {_half(row, 0): (_word(row, 4), _word(row, 8)) for row in _rows(data, 24, _word(data, 20), 12)}


def text_place(data: bytes) -> tuple[int, int]:
    """Where the program's text begins in an object that was read, and its length."""
    return _parts(data)[_TEXT]


def _take(data: bytes, form: int, module: Module) -> None:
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
    if form == 2 and _half(data, more + 50) != 1:
        raise _Reason(" with more than one part of text" + _NOT_READ)
    if form == 2 and _half(data, more + 52) or storage != (size + 7) // 8 * 8:
        raise _Reason(" that does not hold all of its text")
    if size > PROGRAM_MAX:
        raise Refused("program_too_large")
    text = data[start : start + size]
    places = _first(data, tables, start, module) if form == 1 else _second(data, tables, start, size, module)
    module.sections = dict(sorted(module.sections.items(), key=lambda one: one[1].at))
    end = 0
    for section in module.sections.values():
        _expect(end <= section.at)
        end = section.at + section.length
    _expect(end <= len(text) and module.section_at(module.entry) is not None)
    _take_places(text, places, _relocated(data, loader + 20, loader + loader_size), module)
    module.names = _listed(data, *parts.get(_NAMES, (0, 0)), *parts.get(_LETTERS, (0, 0)), module)
    module.load(text)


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


def _take_places(text: bytes, places: list[_Place], loader: dict[int, int], module: Module) -> None:
    """The constants that hold an address, once the binder's list and the loader's agree on them."""
    entries = dict.fromkeys(module.externals, 0) | {number: at for number, (_, at) in module.labels.items()}
    entries |= {number: one.at for number, one in module.sections.items()}
    found: set[int] = set()
    differences = {one.at for one in places if one.minus}  # of two addresses, so no address
    _expect(differences <= {one.at for one in places if not one.minus})
    for one in places:
        if one.kind in _LENGTHS:
            continue
        section, end = module.sections[one.owner], one.at + one.length
        _expect(one.kind in (_CALL, _ADDRESS) and section.at <= one.at < end <= section.at + section.length)
        value = int.from_bytes(text[one.at : end], "big")
        if one.to not in module.externals:
            found.add(one.at)
            if loader.get(one.at) != value:
                raise _Reason(_DIFFER)
        _expect(value & 0x7FFFFFFF == entries[one.to] or one.kind == _ADDRESS)
        if one.at not in differences:
            module.constants.append(AddressConstant(one.at, one.length, one.to, one.kind == _CALL))
    if found != loader.keys():
        raise _Reason(_DIFFER)


def _relocated(data: bytes, at: int, end: int) -> dict[int, int]:
    """The loader's list: page by page, each place that holds an address, and the value there."""
    found: dict[int, int] = {}
    while at < end:
        page, left = _word(data, at) * 4096, _half(data, at + 10)
        at += 12
        while left > 0:
            kind, count = data[at], _half(data, at + 2)
            if kind == 3:  # one place, with flags
                found[page + count] = _word(data, at + 4)
                at, left = at + 8, left - 1
                continue
            for row in _rows(data, at + 4, count, 6):
                found[page + _half(row, 0)] = _word(row, 2)
            at, left = at + 4 + 6 * count, left - count
        at = (at + 3) // 4 * 4
    return found


def _tables(data: bytes, at: int) -> dict[str, int]:
    """Where each of the binder's tables begins, by its kind."""
    return {_letters(data[one + 16 : one + 20]): one for one in struct.unpack_from(">4I", data, at + 20)}


def _names(data: bytes, at: int) -> list[tuple[int, bytes]]:
    """The names, with the kind of each, by the numbers that the records use."""
    out = [(0, b"")]
    for row in _rows(data, at + 24, _word(data, at + 20), 4):
        place = _word(row, 0)
        out.append((data[place], data[place + 3 : place + 3 + _half(data, place + 1)]))
    return out


def _said(name: bytes) -> str:
    return "" if name[:1] == b"\0" else _name(name)  # the binder's own names are numbers


def _first(data: bytes, at: int, start: int, module: Module) -> list[_Place]:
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
    places: list[_Place] = []
    for what, owner, row in _known(rows):
        if what == "TEXT":
            texts[owner] = _word(row, 0) - start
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
            _expect(zero == nothing == 0)
            places.append(_Place(owner, place, length, to, sort))
    _expect(all(module.sections[owner].at == place for owner, place in texts.items()))
    for owner in owners:  # each is a section, or it holds the binder's record alone
        _expect(owner in module.sections or [row.what for row in rows if row.owner == owner] == ["IDRB"])
    _take_origin(module, rows)
    return places


def _second(data: bytes, at: int, start: int, size: int, module: Module) -> list[_Place]:
    """Format 2: a map of the classes and of the sections in each; the records of a class stand together."""
    tables = _tables(data, at)
    found = _names(data, tables["NAME"])
    names = [_said(name) for _, name in found]
    outside = sum(kind == 1 for kind, _ in found)  # the names that other programs can see stand in front

    def number(word: int) -> int:
        return outside + (word & 0x7FFFFFFF) if word & 0x80000000 else word

    rows: list[_Row] = []
    mapped: set[tuple[int, ...]] = set()
    what, begin, width, section = "", 0, 0, 0
    for row in _rows(data, tables["PMAP"] + 24, _word(data, tables["PMAP"] + 20), 32):
        kind, flags, (one, place, length, wide) = _letters(row[4:5]), row[5], struct.unpack_from(">3IH", row, 8)
        if kind == "C":
            what, begin, width = names[one], place, wide
            if what == "B_TEXT":
                _expect((place, length, wide, flags & 0x60) == (start, size, 1, 0))
            elif length and (not flags & 0x20 or what[:2] != "B_" and what[:7] != "C_ADATA"):  # what the assembler noted of the source
                raise _Reason(f" with records of class {what[:16]}{_NOT_READ}")
        elif kind == "S" and what == "B_TEXT":
            section = place
            module.sections[one] = Section(one, names[one], place, length)
            mapped.add((one, place, length))
        elif kind == "S" and what[:2] == "B_":
            rows += [_Row(what[2:], one, record) for record in _rows(data, begin + place * width, length, width)]
        elif kind == "L":
            module.labels[one] = names[one], section + place
            mapped.add((one, section + place))
        else:
            _expect(kind in "MSXE")
    places: list[_Place] = []
    listed: set[tuple[int, ...]] = set()
    for what, _, row in _known(rows):
        if what == "ESD":
            one, owner, inside, class_, length, place = (number(_word(row, n)) for n in (0, 4, 8, 12, 24, 32))
            kind = _letters(row[52:54])
            if kind == "ED" and names[class_] == "B_TEXT":
                listed.add((owner, place, length))
            elif kind == "LD":
                listed.add((one, place))
            elif kind == "ER" and not inside:
                module.externals[one] = names[one]
            elif kind not in ("SD", "ED", "ER", "  "):
                raise _Reason(f" with a name of kind {_name(row[52:54])}{_NOT_READ}")
        elif what == "RLD":
            owner, class_, to, place = (number(_word(row, n)) for n in (0, 4, 8, 12))
            # An address may be told from the start of the class in place of a section's: its value says where it leads.
            places.append(_Place(owner, place, row[29], owner if to == class_ else to, row[28], bool(row[30] & 0x80)))
    _expect(mapped == listed)
    _take_origin(module, rows)
    return places


def _day(data: bytes) -> str:
    """Packed YYYYDDD as a year and a day."""
    digits = data.hex()[:7]
    return f"{digits[:4]} day {digits[4:]}" if len(digits) == 7 and digits.isdigit() and int(digits[:4]) and 1 <= int(digits[4:]) <= 366 else "no date"


def _take_origin(module: Module, rows: list[_Row]) -> None:
    """Who made what, and when: compilers, binder, IDENTIFY texts, and which sections were patched."""
    for what, owner, row in rows:
        section = module.sections.get(owner)
        product = f"{_name(row[:10])} version {row[10:11].hex()}.{row[11:12].hex()}, {_day(row[12:16])}"
        if what == "IDRB":
            clock = row[16:20].hex()
            module.binder = product + (f" {clock[1:3]}:{clock[3:5]}" if clock[:7].isdigit() else "")
        elif section is None:
            continue
        elif what == "IDRL":
            section.compilers.append(product)
        elif what == "IDRU":
            said = row[6 : 6 + _half(row, 4)]
            section.remarks.append(f"{_day(row[:4])} {_name(_masked(said, _secrets(said)[1]))}")
        elif what == "IDRZ":  # no object with one was at hand, so only that it is there is told
            section.patches.append("no date")
