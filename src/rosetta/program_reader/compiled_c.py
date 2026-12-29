# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What the decompiler gets of a program that a C compiler made (ADR-0034): its member with the values behind key words
masked, and the place asked for. Of any other program, why there is no C of it.

C is compiled into program objects of formats that this package does not read. Of those only two things are taken from
the member as it is: the compilers that its records name, and where the values behind key words stand."""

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
    Section,
    _masked,
    _records,
    _secrets,
    ebcdic,
)
from rosetta.program_reader.text import MAKERS, Text, first, maker

MAKERS_OF_C: Final = frozenset(product for product, name in MAKERS.items() if "C/" in name)
CAN_BE_HAD: Final = "A C compiler made at least a part of it: show c gives its functions as C, one for each request."
NO_C: Final = "There is no C of {name}: {why}."
NOT_SPLIT: Final = "The sections of {name} are not known here. Ask with function, or with an offset from the start of the program and no section."
NOT_SAID: Final = "not named in it, so it may be no C program at all"
_TOLD: Final = 5  # makers of one list
_REMARKS: Final = 8  # the origin records with the texts of IDENTIFY
# A compiler's record in a program object: the product, its version and release packed, the day packed as YYYYDDD.
_MADE: Final = re.compile(b"|".join(re.escape(product.encode("cp037")) for product in MAKERS))


def is_c(said: str) -> bool:
    return said.split(" ")[0].replace("-", "")[:7] in MAKERS_OF_C


def in_c(section: Section) -> bool:
    return any(map(is_c, section.compilers))


def makers_in(data: bytes) -> list[str]:
    """The compilers named in a program object that is not read, each once."""
    found = (data[one.start() : one.start() + 16] for one in _MADE.finditer(data))
    return [*dict.fromkeys(f"{ebcdic(row[:10]).rstrip()} version {row[10:11].hex()}.{row[11:12].hex()}" for row in found if row[15:16].hex()[1:] == "f")]


def order(data: bytes, program: Text, name: str, section: str, offset: int, function: str) -> dict[str, Any]:
    """{"text"}: why there is no C; else with it {"c"}: the masked member and what the connector says of the answer."""
    m, meant = program.m, program.meant(section, offset) if section or offset else None
    if isinstance(meant, str):
        return {"text": meant, "whole": True}
    sections = [meant[0]] if meant else [*m.sections.values()]
    return _sent(name, f"section {sections[0].name or 'at this place'}" if meant else "it", [said for one in sections for said in one.compilers],
                 masked_member(data, m), data, function, at=meant[0].at + meant[1] if meant else None, what=m.what, hidden=[*_runs(sorted(m.hidden))], read=True)


def order_unread(data: bytes, name: str, section: str, offset: int, function: str) -> dict[str, Any]:
    """The same of a program object that this package refuses."""
    if section:
        return {"text": NOT_SPLIT.format(name=name), "whole": True}
    values = _secrets(data)[1] | _secrets(data, IN_ASCII)[1]
    return _sent(name, "it", makers_in(data), _masked(data, values), data, function, at=offset or None, what=f"a program object (format {data[12]})", hidden=[], read=False)


def _sent(name: str, of: str, compilers: Iterable[str], member: bytes, data: bytes, function: str, **more: Any) -> dict[str, Any]:
    """A program whose records name compilers, and none of C, is not sent: the decompiler cannot tell what made it."""
    made = [*dict.fromkeys(compilers)]
    mine = [maker(said) for said in made if is_c(said)]
    if made and not mine:
        return {"text": NO_C.format(name=name, why=f"no C compiler made {of}, but {first([maker(said) for said in made], _TOLD)}"), "whole": True}
    return {"text": "", "whole": True, "c": {"member": base64.b64encode(member).decode("ascii"), "function": function, "masked": member != data,
                                           "makers": first(mine, _TOLD) or NOT_SAID, **more}}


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


def masked_member(data: bytes, m: Module) -> bytes:
    """The member with asterisks where the program's text has them. Of a load module what says nothing of its code is
    left out, records for a test and texts of IDENTIFY; in a program object, whose parts point at each other, they stay
    and are masked by themselves."""
    if data.startswith(_PROGRAM_OBJECT):
        start, size = program_object.text_place(data)
        around = data[:start] + bytes(size) + data[start + size :]
        return _in_ascii_too(_masked(data[:start] + m.text + data[start + size :], _secrets(around)[1]))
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
    return b"".join(out)


def _in_ascii_too(data: bytes) -> bytes:
    return _masked(data, _secrets(data, IN_ASCII)[1])
