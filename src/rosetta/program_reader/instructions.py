# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""One machine instruction of z/Architecture from its bytes. Nothing here knows an instruction by name: the table does."""

from __future__ import annotations

from typing import Any, Final, NamedTuple

from rosetta.program_reader.instruction_facts import KEEP, LENGTHS, SET, STORAGE
from rosetta.program_reader.instruction_table import TABLE

type Places = tuple[tuple[int, int], ...]  # (first bit from the left, bits), from the highest on


class Address(NamedTuple):
    """A storage operand; None for a part that the format does not have."""

    displacement: int
    indexed: int | None  # number of the index register
    length: int | None
    length_register: int | None
    vector: int | None
    base: int


class Instruction(NamedTuple):
    at: int
    size: int
    name: str
    operands: tuple[tuple[str, Any], ...]  # (kind, value): a register or a number, j the place of the target, @ an Address
    facts: str
    length: int  # bytes of the storage operand, 0 where the table does not say

    @property
    def end(self) -> int:
        return self.at + self.size

    @property
    def addresses(self) -> list[Address]:
        return [value for kind, value in self.operands if kind == "@"]


class _Format(NamedTuple):
    name: str
    size: int
    operands: tuple[tuple[str, Any], ...]
    facts: str
    length: int


def _places(text: str) -> Places:
    return tuple((int(first), int(bits)) for first, bits in (part.split(".") for part in text.split("+")))


def _read_table() -> tuple[dict[int, _Format], dict[int, int]]:
    codes: dict[int, _Format] = {}
    kinds: dict[int, int] = {}  # by first byte: where the rest of the operation code stands (`decode`)
    keep, sets = set(KEEP.split()), set(SET.split())
    storage = dict(item.split(":") for item in STORAGE.split())
    lengths = {name: int(length) for length, _, names in (line.partition(" | ") for line in LENGTHS.splitlines()) for name in names.split()}
    for line in TABLE.strip().splitlines():
        head, items = line.split(" | ")
        size_text, _, spec = head.partition(" ")
        size = int(size_text)
        operands: list[tuple[str, Any]] = []
        for part in filter(None, spec.strip().split(",")):
            if part[0] == "@":
                inner = dict(piece.split("=") for piece in part[1:].split(";"))
                operands.append(("@", tuple(_places(inner[key]) if key in inner else None for key in "DXLRVB")))
            else:
                operands.append((part[0], _places(part[1:])))
        for item in items.split():
            name, digits, said = item.split(":")
            code, first = int(digits, 16), int(digits[:2], 16)
            facts = said.rstrip("0123456789")
            kinds[first] = where = {2: 0, 3: 1}.get(len(digits), 2 if size in (2, 4) or first == 0xE5 else 3)
            length = lengths.get(name, int(said[len(facts) :] or 0))
            if name in keep:
                facts = facts.replace("c", "")
            elif name in sets:
                facts += "c"
            if name in storage:
                facts = facts.translate({ord("l"): None, ord("s"): None}) + storage[name]
            codes[code if where else first] = _Format(name.upper(), size, tuple(operands), facts, length)
    return codes, kinds


_CODES, _KINDS = _read_table()


def decode(data: bytes, at: int) -> Instruction | None:
    """The instruction at `at`, or None where no instruction of the table stands."""
    if not 0 <= at <= len(data) - 2:
        return None
    first = data[at]
    raw = data[at : at + (2, 4, 4, 6)[first >> 6]]
    if first not in _KINDS:
        return None
    code = (first, first << 4 | raw[1] & 15, first << 8 | raw[1], first << 8 | raw[-1])[_KINDS[first]]
    found = _CODES.get(code)
    if found is None or found.size != len(raw):
        return None
    bits, width = int.from_bytes(raw, "big"), 8 * len(raw)

    def field(places: Places) -> tuple[int, int]:
        value = total = 0
        for offset, n in places:
            value = value << n | bits >> width - offset - n & (1 << n) - 1
            total += n
        return value, total

    operands: list[tuple[str, Any]] = []
    for kind, places in found.operands:
        if kind == "@":
            displacement, n = field(places[0])
            if n == 20 and displacement >> 19:
                displacement -= 1 << 20
            index, length, length_register, vector, base = (None if one is None else field(one)[0] for one in places[1:])
            # The machine holds the length less one.
            operands.append(("@", Address(displacement, index, None if length is None else length + 1, length_register, vector, base or 0)))
            continue
        value, n = field(places)
        if kind in "sj" and value >> n - 1:
            value -= 1 << n
        operands.append((kind, at + 2 * value if kind == "j" else value))
    return Instruction(at, len(raw), found.name, tuple(operands), found.facts, found.length)


REGISTERS: Final = {"r": "R", "p": "R", "f": "F", "v": "V", "a": "A", "c": "C"}


def address_text(address: Address) -> str:
    """A storage operand as an assembler programmer writes it, with registers by number."""
    inner = [str(address.length)] if address.length is not None else []
    inner += [f"{letter}{number}" for letter, number in (("R", address.length_register), ("V", address.vector)) if number is not None]
    if address.indexed is not None and not (address.indexed == 0 and not inner):
        inner.append(f"R{address.indexed}")
    elif address.indexed == 0 and address.base:
        inner.append("")
    if address.base:
        inner.append(f"R{address.base}")
    return f"{address.displacement}({','.join(inner)})" if inner else str(address.displacement)
