# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Instructions in the form the rest of this package uses; decoding and table are those of the general reader (instructions.py)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rosetta.program_reader import instructions

if TYPE_CHECKING:
    from rosetta.program_reader.enterprise_cobol.module import Module

MASK_FIRST = ("BC", "BCR", "BRC", "BRCL")


class Ins:
    b1: Any
    b2: Any
    d1: Any
    d2: Any
    i: Any
    l1: Any
    r1: Any
    r2: Any
    target: Any
    x: Any
    l2: Any
    at: int
    size: int
    m: Module
    facts: str
    fmt: str
    op: str
    __slots__ = ("at", "b1", "b2", "d1", "d2", "facts", "fmt", "i", "l1", "l2", "m", "op", "r1", "r2", "size", "target", "x")

    @property
    def raw(self) -> Any:
        """what the table says of it; made again when it is asked for, because it is long"""
        return self.m.instruction(self.at)

    def text(self) -> str:
        """as an assembler programmer writes it, with registers by number and the target of a branch as an offset"""
        out = []
        for kind, value in self.raw.operands:
            if kind == "@":
                out.append(instructions.address_text(value))
            elif kind == "j":
                out.append(f"X'{value:X}'" if value >= 0 else f"-X'{-value:X}'")
            else:
                out.append({"r": "R", "p": "R", "f": "F", "v": "V", "a": "A", "c": "C"}.get(kind, "") + str(value))
        return f"{self.raw.name:7} {','.join(out)}".rstrip()


def one(m: Module, o: int) -> Any:
    """The instruction at offset o, or None. Lengths are real lengths; a mask stands where the machine has it, in r1 or r2."""
    k = m.instruction(o)
    if k is None:
        return None
    q = Ins()
    q.m, q.at, q.size, q.op, q.facts = m, o, k.size, k.name, k.facts
    q.r1 = q.r2 = q.x = q.b1 = q.d1 = q.l1 = q.b2 = q.d2 = q.l2 = q.i = q.target = None
    regs = [v for a, v in k.operands if a in "rpfvac"]
    nums = [v for a, v in k.operands if a in "us"]
    mem = [v for a, v in k.operands if a == "@"]
    jump = [v for a, v in k.operands if a == "j"]
    if jump:
        q.target = jump[0]
    if k.name in MASK_FIRST:
        regs = nums[:1] + regs
        nums = nums[1:]
    if k.size == 2:
        q.fmt = "RR"
        q.r1, q.r2 = (regs + [0, 0])[:2] if regs else (nums[0] >> 4, nums[0] & 15) if nums else (0, 0)
    elif k.size == 6 and len(mem) == 2:
        (q.d1, _, q.l1, _, _, q.b1), (q.d2, _, q.l2, _, _, q.b2) = mem
        q.fmt = "SRP" if nums else "SS2" if q.l2 is not None else "SS1"
        q.i = nums[0] if nums else None
    elif len(mem) == 1:
        d, x, _, _, _, b = mem[0]
        if not regs and nums:
            q.fmt, q.b1, q.d1, q.i = "SI", b, d, nums[0]
        else:
            q.b2, q.d2, q.x = b, d, x
            q.r1 = regs[0] if regs else None
            if x is not None:
                q.fmt = "RX"
            elif len(regs) > 1:
                q.fmt, q.r2 = "RS", regs[1]
            elif nums:
                q.fmt, q.r2 = "RSM", nums[0]
            else:
                q.fmt = "SH" if regs else "S"
    else:
        q.fmt = "RI" if nums or jump else "RRE"
        q.r1, q.r2 = (regs + [None, None])[:2]
        q.i = nums[0] if nums else None
    return q
