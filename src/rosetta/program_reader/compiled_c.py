# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What the decompiler gets of a program that a C compiler made (ADR-0034): its member with the values behind key words
masked, and the place asked for. Of any other program, why there is no C of it.

Of a program object that this package refuses, only two things are taken from the member as it is: the compilers that its
records name, and where the values behind key words stand."""

from __future__ import annotations

import base64
import re
from collections.abc import Iterable, Iterator
from typing import Any, Final

from rosetta.program_reader import program_object
from rosetta.program_reader.load_module import (
    _PROGRAM_OBJECT,
    IN_ASCII,
    Module,
    Refused,
    Section,
    _masked,
    _records,
    _secrets,
    ebcdic,
)
from rosetta.program_reader.text import MAKERS, Text, first, maker

MAKERS_OF_C: Final = frozenset(product for product, name in MAKERS.items() if "C/" in name)
CAN_BE_HAD: Final = "A C compiler made at least a part of it: show c gives its functions as C, one for each request."
NO_C: Final = "There is no C of {name}: the records of {of} name no C compiler, but {makers}."
NOT_RECORDED: Final = " What made {sections} is not recorded: show c with an offset in it tries it."
NOT_SPLIT: Final = "The sections of {name} are not known here. Ask with function, or with an offset from the start of the program and no section."
# What stands behind "Compiler:". A record that is missing, or names a product that is not known here, is no proof against C.
NOT_SAID: Final = "not named in it, so it may be no C program at all"
NOT_KNOWN: Final = "{makers}, of which none is a C compiler that is known here, so it may be no C program at all"
OTHERS: Final = "; its records also name {makers}"
_TOLD: Final = 5  # makers of one list
_REMARKS: Final = 8  # the origin records with the texts of IDENTIFY
# A compiler's record in a program object: the product with blanks up to 10, its version and release packed, the day packed as YYYYDDDF.
_MADE: Final = re.compile(rb"(?=([\xf0-\xf9]{3}[\xf0-\xf9\xc1-\xe9\x60\x40]{7}[\x00-\x99]{2}[\x19\x20][\x00-\x99][\x00-\x36][\x0f-\x9f]))")
_BINDER: Final = "5695PMB"  # writes a record too
_ASSEMBLERS: Final = frozenset(product for product, name in MAKERS.items() if "ssembler" in name)


def _product(said: str) -> str:
    return said.split(" ")[0].replace("-", "")[:7]


def is_c(said: str) -> bool:
    return _product(said) in MAKERS_OF_C


def _is_known(said: str) -> bool:
    """Whether it is known what this product compiles. PL/X made routines that the binder puts into each program of Language Environment, COBOL too."""
    return _product(said) in MAKERS or said.startswith("PL/X")


def in_c(section: Section) -> bool:
    return any(map(is_c, section.compilers))


def makers_in(data: bytes) -> list[str]:
    """The compilers named in a program object that is not read, each once, also those that are not known here."""
    found = [one[1] for one in _MADE.finditer(data) if one[1][10:15].hex().isdecimal() and one[1][15] & 0x0F == 0x0F]
    said = dict.fromkeys(f"{ebcdic(row[:10]).rstrip()} version {row[10:11].hex()}.{row[11:12].hex()}" for row in found)
    return [one for one in said if _product(one) != _BINDER]


def order(data: bytes, program: Text, name: str, section: str, offset: int | None, function: str) -> dict[str, Any]:
    """{"text"}: why there is no C; else with it {"c"}: the masked member and what the connector says of the answer."""
    m, meant = program.m, program.meant(section, offset or 0) if section or offset is not None else None
    if isinstance(meant, str):
        return {"text": meant, "whole": True}
    sections = [meant[0]] if meant else [one for one in m.sections.values() if one.length]
    compilers = [said for one in sections for said in one.compilers]
    if (others := _others(compilers)) and all(map(_is_known, compilers)):
        text = NO_C.format(name=name, of=f"section {sections[0].name or 'at this place'}" if meant else "the program", makers=first(others, _TOLD))
        silent = [f"{one.name or 'the section'} at {one.at:X}" for one in sections if not one.compilers]
        return {"text": text + (NOT_RECORDED.format(sections=first(silent, _TOLD)) if silent else ""), "whole": True}
    return _sent(compilers, *masked_member(data, m), function, at=meant[0].at + meant[1] if meant else None, what=m.what, hidden=[*_runs(sorted(m.hidden))], read=True,
                 sections=[[one.name, one.at, one.length] for one in m.sections.values() if one.length])


def order_unread(data: bytes, name: str, section: str, offset: int | None, function: str) -> dict[str, Any]:
    """The same of a program object that this package refuses."""
    if section:
        return {"text": NOT_SPLIT.format(name=name), "whole": True}
    compilers = makers_in(data)
    # Its sections are not known, so an assembler's record can be that of a part that every C program has.
    if (others := _others(compilers)) and all(map(_is_known, compilers)) and any(_product(said) not in _ASSEMBLERS for said in compilers):
        return {"text": NO_C.format(name=name, of="the program", makers=first(others, _TOLD)), "whole": True}
    try:
        member, masked = program_object.masked(data)
    except Refused as refused:
        return {"code": refused.code}
    return _sent(compilers, member, masked, function, at=offset, what=f"a program object (format {data[12]})", hidden=[], read=False, sections=[])


def _others(compilers: Iterable[str]) -> list[str]:
    """The compilers of a program that names none of C: the decompiler cannot tell what made a program."""
    made = [*dict.fromkeys(compilers)]
    return [] if any(map(is_c, made)) else [*map(maker, made)]


def _sent(compilers: Iterable[str], member: bytes, masked: bool, function: str, **more: Any) -> dict[str, Any]:
    made = [*dict.fromkeys(compilers)]
    mine, others = ([maker(said) for said in made if is_c(said) is c] for c in (True, False))
    makers = first(mine, _TOLD) + (OTHERS.format(makers=first(others, _TOLD)) if others else "") if mine else \
        NOT_KNOWN.format(makers=first(others, _TOLD)) if others else NOT_SAID
    return {"text": "", "whole": True, "c": {"member": base64.b64encode(member).decode("ascii"), "function": function, "masked": masked, "makers": makers, **more}}


def _runs(places: list[int]) -> Iterator[tuple[int, int]]:
    """Places that follow one another as one: its first and the one behind its last."""
    start = end = -1
    for at in places:
        if at != end:
            if end >= 0:
                yield start, end
            start = at
        end = at + 1
    if end >= 0:
        yield start, end


def masked_member(data: bytes, m: Module) -> tuple[bytes, bool]:
    """The member with asterisks where the program's text has them, and whether it can have any. Of a load module what says nothing of its code is
    left out, records for a test and texts of IDENTIFY; in a program object, whose parts point at each other, they stay
    and are masked by themselves."""
    if data.startswith(_PROGRAM_OBJECT):
        return program_object.masked(data, m)
    out, at = [], 0
    for kind, record in _records(data):
        if kind == "other" or kind == "origin" and len(record) > 2 and record[2] & 0x0F == _REMARKS:
            continue
        if kind == "control" and record[0] & 1:
            at = int.from_bytes(record[9:12], "big")
        if kind == "text":
            hidden = {n for n in range(len(record)) if at + n in m.hidden} if m.hidden else set()
            # Where two records fill one place the program shows the later one; the other is looked at by itself.
            record = _in_ascii_too(_masked(record, hidden | (_secrets(record)[1] if m.differs(at, record) else set())))
        out.append(record)
    member = b"".join(out)
    return member, member != data


def _in_ascii_too(data: bytes) -> bytes:
    return _masked(data, _secrets(data, IN_ASCII)[1])
