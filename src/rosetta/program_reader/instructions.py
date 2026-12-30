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


# Decimal instructions that check their packed operands, and ordinary ones that no data exception can come from (z/Architecture Principles of
# Operation, data exception). What is in neither, as EX, ED or a floating point instruction, gets no word.
CHECKED: Final = frozenset({"AP", "SP", "CP", "MP", "DP", "ZAP", "SRP", "CVB", "CVBY", "CVBG"})
UNCHECKED: Final = frozenset("""A AH AHI AR BAL BALR BAS BASR BC BCR BCT BCTR BRAS BRASL BRC BRCL BRCT C CH CHI CL CLC CLI CLR CR IC L LA LARL LAY
LH LHI LM LR LTR MVC MVI N NC NI NR O OC OI OR PACK S SH SR ST STC STH STM TM UNPK X XC XI XR""".split())  # noqa: SIM905
_AROUND: Final = 0x40  # bytes from a register's address on that a CEEDUMP prints under its heading


def at_failure(i: Instruction, place: int) -> list[str]:
    """Where a dump of the failure shows the storage that this instruction worked on, if it is the one that failed, and whether S0C7 can come
    from it. Only one of the two at a place failed: the registers and the storage of the dump are those of that one's time."""
    name = f"{place:04X} {i.name}"
    if i.name in UNCHECKED:
        said = [f"{name} cannot end with S0C7: it checks no packed number."]
    else:
        said = []
    # The first operand of ZAP is only written; the second one of SRP is a number.
    addresses = i.addresses[1:] if i.name == "ZAP" else i.addresses[:1] if i.name == "SRP" else i.addresses
    shown = []
    for one in addresses if set("ls") & set(i.facts) else ():
        if not one.base or one.vector is not None:
            continue
        length = one.length or i.length
        where = f"GPR{one.base}" + (f"+GPR{one.indexed}" if one.indexed else "") + f"{one.displacement:+X}"
        inside = not one.indexed and 0 <= one.displacement <= _AROUND - max(length, 1)
        shown.append(f"{address_text(one)} is {f'{length} bytes' if length else 'storage'} at {where}"
                     + (f', in a CEEDUMP under "Storage around GPR{one.base}"' if inside else ""))
    if shown:
        said.append(f"If {name} is the one that failed, it worked on this storage, in a dump of the failure (GPR: the register's address there; + in hexadecimal): {'; '.join(shown)}."
                    " An offset in a message is a place in the program's code, not the address of one of these."
                    + (" Each must then be a packed number: digits 0 to 9, and a sign A to F in the last half byte; one that is not ends it with S0C7."
                       if i.name in CHECKED else ""))
    return said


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
