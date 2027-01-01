# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""A member of a load library as a binary transfer gives it: records one after the other, each saying its own length.

The layout is IBM's, published so that applications can process it: z/OS MVS Program Management: Advanced Facilities,
appendix B. Every length is checked against the bytes that are there, and the last record says that it is the last:
that is how a cut transfer is noticed. A program object is another layout, read by program_object."""

from __future__ import annotations

import re
import struct
from collections.abc import Container, Iterable, Iterator
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from typing import Final

from rosetta.ebcdic import IN_1047
from rosetta.mcp.logon_screen import KEY_QUOTE, KEYED_VALUE, LEADS_ON_RE, NO_LITERAL, VALUE_WORDS
from rosetta.program_reader import instructions

PROGRAM_MAX: Final = 4 * 1024 * 1024  # bytes of a program in storage; the format itself ends at 16 MiB
SYMBOLS_MAX: Final = 20_000
CONSTANTS_MAX: Final = 200_000
_CHARACTERS: Final = [
    c if 32 <= ord(c) < 127 or c in "¬¢£" else "."
    for c in (IN_1047.get(code, bytes([code]).decode("cp037")) for code in range(256))
]
# What a key word is looked for in: each byte as its character, a line end where it is none. The second is for programs with ASCII texts.
IN_EBCDIC: Final = "".join(c if c != "." or code == 0x4B else "\n" for code, c in enumerate(_CHARACTERS)).encode("latin-1")
IN_ASCII: Final = bytes(code if 32 <= code < 127 else 10 for code in range(256))
_PROGRAM_OBJECT: Final = "IEWPLMH".encode("cp037")
_FIRST_BYTES: Final = (0x20, 0x40, 0x80)  # of the record that opens a load module
XPLINK: Final = bytes.fromhex("00C300C500C500F1")  # Language Environment's mark, 16 bytes in front of the entry of a function that is called by its extra performance linkage
# How a function begins that runs under Language Environment: a branch over its mark, the length of its frame and the place of its prolog area.
# One of C++ is entered behind these 16 bytes, and what stands there as a branch leads to an odd address.
_PROLOG: Final = re.compile(rb"\x47\xF0\xF0.\x01\xC3\xC5\xC5", re.DOTALL)
PROLOG: Final = 16
# A value behind a key word, in the characters of the program, where a line end stands for what is no character. In ASCII the word and its sign
# stand together: instructions give a word of two letters by chance.
_SECRET, _SECRET_IN_ASCII = (
    re.compile(rf"(?i)\b((?:{VALUE_WORDS})[{between}]{{0,8}}(?:[=:]|\())(?:(?<!\()[ \n]{{0,8}})?['\"(]?([^\s,;)'\"]{{1,64}})") for between in (r" \n", " ")
)
# The same by the bridge's last rule. A value with a word that another rule of the bridge needs is left to the bridge.
_QUOTED, _QUOTED_IN_ASCII = (
    re.compile(rf"(?i)\b((?:{VALUE_WORDS}){KEY_QUOTE}[{between}]{{0,8}}[=:(][ \n]{{0,8}}){NO_LITERAL}({KEYED_VALUE})") for between in (r" \n", " ")
)


def _secrets(text: bytes, characters: bytes = IN_EBCDIC) -> tuple[set[int], set[int]]:
    """Where key words such as PASSWORD= stand with their sign, and where the values behind them stand. The bridge's
    filter reads the finished lines, and a line can end between the two."""
    said = text.translate(characters).decode("latin-1")
    words: set[int] = set()
    values: set[int] = set()
    for found in (_SECRET if characters is IN_EBCDIC else _SECRET_IN_ASCII).finditer(said):
        words.update(range(*found.span(1)))
        values.update(range(*found.span(2)))
    for found in (_QUOTED if characters is IN_EBCDIC else _QUOTED_IN_ASCII).finditer(said):
        if not LEADS_ON_RE.match(found[2]):
            words.update(range(*found.span(1)))
            values.update(range(*found.span(2)))
    return words, values


def _masked(text: bytes, values: Iterable[int]) -> bytes:
    out = bytearray(text)
    for at in values:
        out[at] = 0x5C
    return bytes(out)


class Refused(Exception):
    """A program that is not read. `code` is one of the bridge's error codes; nothing of the program stands in it. A
    program object that is not read has no code: `why` says it in words."""

    def __init__(self, code: str, why: str = "") -> None:
        super().__init__(code or why)
        self.code, self.why = code, why


@dataclass(slots=True)
class Section:
    number: int
    name: str  # "" for private code
    at: int
    length: int
    common: bool = False
    compilers: list[str] = field(default_factory=list)
    patches: list[str] = field(default_factory=list)
    remarks: list[str] = field(default_factory=list)
    within: str = ""  # the class that it is a piece of, in a program object that can have several
    data: bool = False  # the binder says that no instruction stands in it
    apart: bool = False  # static data, of which every run of the program gets a copy at a place of its own

    def holds(self, at: int) -> bool:
        return self.at <= at < self.at + self.length

    @property
    def code(self) -> bool:
        """Whether instructions can stand in it."""
        return not self.common and not self.data


@dataclass(slots=True, frozen=True)
class AddressConstant:
    at: int
    length: int
    to: int  # number of the name whose address stands here
    call: bool  # a V-type constant


@dataclass(slots=True)
class Module:
    """`text` is the program as it may be shown: asterisks stand for the values behind key words. Everything that is
    told of the program comes from it, but for the two methods that look at the bytes as they are."""

    text: bytes
    sections: dict[int, Section]  # by number, in the order of their places
    labels: dict[int, tuple[str, int]]  # an entry name inside a section, and its place
    externals: dict[int, str]  # names that are not in the module
    constants: list[AddressConstant]
    binder: str = ""
    hidden: AbstractSet[int] = frozenset()  # the places of those asterisks; an address constant is none
    _words: AbstractSet[int] = frozenset()  # the places of the key words
    _as_it_is: bytes = b""
    what: str = "a load module"
    entry: int | None = None  # where it is entered by its own name; None where only the directory of its library says so
    names: dict[str, int | None] = field(default_factory=dict)  # by which a library can hold it, its own first; None: where it is entered by it is not certain
    length: int = 0  # of the program; behind it `text` can hold static data that is loaded apart
    offsets: dict[int, tuple[int, str]] = field(default_factory=dict)  # by place, the constants that hold an offset in the static data: their length and what they lead to
    absent: list[range] = field(default_factory=list)  # places that the copy leaves out, since the program notes that they hold nothing
    aside: list[str] = field(default_factory=list)  # what is not loaded with the program, or not shown
    functions: AbstractSet[int] = frozenset()  # entries that have the mark of XPLINK in front
    prologs: dict[int, int] = field(default_factory=dict)  # entries that begin with the mark of Language Environment, and where the first instruction of each stands

    def load(self, storage: bytes, length: int | None = None) -> None:
        """Takes the program's storage; the address constants are known by now."""
        self._as_it_is, self.length = storage, len(storage) if length is None else length
        (words, values), (more, others) = _secrets(storage), _secrets(storage, IN_ASCII)
        self._words, values = words | more, values | others
        for one in self.constants if values else ():
            place = range(one.at, one.at + one.length)
            if int.from_bytes(storage[place.start : place.stop], "big") <= len(storage):  # an address, and no characters
                values.difference_update(place)
        self.hidden = values
        self.text = _masked(storage, self.hidden)
        self.functions = frozenset(found.end() + 8 for found in re.finditer(re.escape(XPLINK), storage) if not found.start() & 7)
        self.prologs = {at: at + PROLOG if storage[at + 3] == 1 else at for at in (found.start() for found in _PROLOG.finditer(storage)) if not at & 1}

    def hides(self, at: int, length: int) -> bool:
        return bool(self.hidden) and not self.hidden.isdisjoint(range(at, at + length))

    def leaves_out(self, at: int, length: int) -> bool:
        """Whether a place is on a page that the copy leaves out."""
        return any(at < pages.stop and pages.start < at + length for pages in self.absent)

    def instruction(self, at: int) -> instructions.Instruction | None:
        """The instruction at a place, from the bytes as they are. A key word is text, so nothing runs through it into
        the value behind it."""
        i = instructions.decode(self._as_it_is, at)
        return None if i and self._words and not self._words.isdisjoint(range(at, i.end)) else i

    def stands(self, at: int, there: bytes, code: Container[int]) -> bool | None:
        """Whether these bytes stand at a place; None where one of them is hidden and belongs to no instruction in
        `code`, since the answer would tell it."""
        if any(place in self.hidden and place not in code for place in range(at, at + len(there))):
            return None
        return self._as_it_is[at : at + len(there)] == there

    def differs(self, at: int, record: bytes) -> bool:
        """Whether other bytes stand at a place than this record of the member has for it."""
        return self._as_it_is[at : at + len(record)] != record

    def section_at(self, at: int) -> Section | None:
        return next((section for section in self.sections.values() if section.holds(at)), None)

    def entries(self, section: Section) -> list[int]:
        """The places where a section is known to be entered. One with functions of XPLINK does not begin with an instruction."""
        functions = {at for at in self.functions if section.holds(at)}
        known = {at for _, at in self.labels.values()} | ({self.entry} if self.entry is not None else set()) | self.prologs.keys()
        return sorted(functions | (set() if functions else {section.at}) | {at for at in known if section.holds(at)})


def ebcdic(data: bytes) -> str:
    """Text of the program. What is no printable character becomes a dot, so that no control character gets out."""
    return "".join(_CHARACTERS[code] for code in data)


def _name(data: bytes) -> str:
    return ebcdic(data).rstrip(" ") if any(data) else ""


def _day(data: bytes) -> str:
    """Packed YYDDD as a year and a day; the century is not stored."""
    digits = data.hex()[:5]
    if not digits.isdigit() or not 1 <= int(digits[2:]) <= 366:
        return "no date"
    year = int(digits[:2])
    return f"{year + (1900 if year >= 65 else 2000)} day {digits[2:]}"


def _half(data: bytes, at: int) -> int:
    return int(struct.unpack_from(">H", data, at)[0])


def _records(data: bytes) -> Iterator[tuple[str, bytes]]:
    """Each record with its kind. ValueError where one is of no known kind or runs over the end, and where the
    last text or the mark of the end is missing: then the module is not whole."""
    at, text, ended = 0, 0, False
    while at < len(data):
        first = data[at]
        if text:
            kind, length, text = "text", text, 0
        elif first in (0x40, 0x10):  # symbols for a test, and the scatter table: neither says anything here
            kind, length = "other", 4 + _half(data, at + 2)
        elif first in (0x20, 0x28):
            kind, length = "names", 8 + _half(data, at + 6)
        elif first == 0x80:
            kind, length = "origin", 1 + data[at + 1]
        elif first & 0xF0 == 0 and first & 3:
            kind, length = "control", 16 + _half(data, at + 4) + _half(data, at + 6)
            ended = ended or bool(first & 8)
            text = _half(data, at + 14) if first & 1 else 0
        else:
            raise ValueError
        if length <= 0 or at + length > len(data):
            raise ValueError
        yield kind, data[at : at + length]
        at += length
    if text or not ended:
        raise ValueError


def read(data: bytes) -> Module:
    if data.startswith(_PROGRAM_OBJECT):
        from rosetta.program_reader import program_object

        return program_object.read(data)
    if not data or data[0] not in _FIRST_BYTES:
        raise Refused("not_a_program")
    try:
        records = list(_records(data))
    except (ValueError, IndexError, struct.error):
        raise Refused("program_not_whole") from None
    module = Module(b"", {}, {}, {}, [])
    texts: list[tuple[int, bytes]] = []
    origin: dict[int, bytes] = {}
    names = at = 0
    pointers = (0, 0)
    for kind, record in records:
        if kind == "names":
            names += (len(record) - 8) // 16
            if names > SYMBOLS_MAX:
                raise Refused("program_too_large")
            _take_names(module, record)
        elif kind == "origin" and len(record) > 2:
            what, body = record[2] & 0x0F, record[3:]
            origin[what] = origin.get(what, b"") + (body.ljust(248, b"\0")[:248] if what == 1 else body)
        elif kind == "control":
            if record[0] & 0x0C == 4:  # the end of a segment that is not the last: an overlay, whose parts share addresses
                raise Refused("not_a_program")
            if record[0] & 2:
                pointers = _take_constants(record[16 : 16 + _half(record, 6)], pointers, module.constants)
            if record[0] & 1:
                at = int.from_bytes(record[9:12], "big")
        elif kind == "text":
            texts.append((at, record))
    if not module.sections or not texts:
        raise Refused("not_a_program")
    size = max(at + length for at, length in [
        *((at, len(text)) for at, text in texts), *((one.at, one.length) for one in module.sections.values())])
    if size > PROGRAM_MAX:
        raise Refused("program_too_large")
    storage = bytearray(size)
    for at, text in sorted(texts):
        storage[at : at + len(text)] = text
    module.load(bytes(storage))
    module.sections = dict(sorted(module.sections.items(), key=lambda one: one[1].at))
    _take_origin(module, origin)
    return module


def _take_names(module: Module, record: bytes) -> None:
    number = _half(record, 4)
    for start in range(8, len(record) - 15, 16):
        entry = record[start : start + 16]
        kind, at, length = entry[8] & 0x0F, int.from_bytes(entry[9:12], "big"), int.from_bytes(entry[13:16], "big")
        if kind in (0, 4, 5, 13, 14, 15):
            module.sections[number] = Section(number, _name(entry[:8]), at, length, common=kind in (5, 15))
        elif kind == 3:
            module.labels[number] = (_name(entry[:8]), at)
        elif kind in (2, 10):
            module.externals[number] = _name(entry[:8])
        number += 1


def _take_constants(data: bytes, pointers: tuple[int, int], out: list[AddressConstant]) -> tuple[int, int]:
    at, again = 0, False
    while at + 4 <= len(data):
        if not again:
            pointers = _half(data, at), _half(data, at + 2)
            at += 4
            if at + 4 > len(data):
                break
        flags, place = data[at], int.from_bytes(data[at + 1 : at + 4], "big")
        if len(out) >= CONSTANTS_MAX:
            raise Refused("program_too_large")
        # Left out: offsets inside a relative instruction, and displacements in the pseudo register vector.
        if flags & 0x7C not in (0x70, 0x78) and not flags & 0x20:
            length = (flags >> 2 & 3) + 1 + (4 if flags & 0x40 else 0)
            out.append(AddressConstant(place, length, pointers[0], bool(flags & 0x10)))
        at, again = at + 4, bool(flags & 1)
    return pointers


def _product(data: bytes) -> str:
    return f"{_name(data[:10])} version {data[10:11].hex()}.{data[11:12].hex()}, {_day(data[12:15])}"


def _take_origin(module: Module, origin: dict[int, bytes]) -> None:
    """Who made what, and when: compilers, binder, patches and IDENTIFY texts. A field that does not fit ends its kind."""
    sections = module.sections
    data, at = origin.get(4, b""), 0
    while at + 2 < len(data):
        numbers = []
        while at + 2 <= len(data):
            number = _half(data, at)
            numbers.append(number & 0x7FFF)
            at += 2
            if number & 0x8000:
                break
        if at >= len(data):
            break
        products, at = 2 if data[at] == 1 else 1, at + 1
        for _ in range(products):
            said, at = data[at : at + 15], at + 15
            if len(said) == 15:
                for number in numbers:
                    if number in sections:
                        sections[number].compilers.append(_product(said))
    data = origin.get(2, b"")
    if len(data) >= 15:
        clock = data[15:18].hex() if len(data) >= 18 else ""
        module.binder = _product(data) + (f" {clock[1:3]}:{clock[3:5]}" if clock.isdigit() else "")
    data = origin.get(1, b"")
    for start in range(0, len(data), 248):
        page = data[start : start + 248]
        for at in range(1, 1 + 13 * (page[0] & 0x3F), 13):
            said = page[at : at + 13]
            if len(said) == 13 and _half(said, 0) in sections:
                sections[_half(said, 0)].patches.append(f"{_day(said[2:5])} {_name(said[5:])}")
    data, at = origin.get(8, b""), 0
    while at + 6 <= len(data):
        number, length = _half(data, at) & 0x7FFF, data[at + 5]
        if number in sections and 0 < length <= 40:
            said = data[at + 6 : at + 6 + length]
            sections[number].remarks.append(f"{_day(data[at + 2 : at + 5])} {_name(_masked(said, _secrets(said)[1]))}")
        at += 6 + length
