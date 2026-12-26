# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What stands in the program's own data at some place, as far as constants or addresses were put there: the first values (VALUE) and the
stores right in front of the place."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rosetta.program_reader.enterprise_cobol import values as v

if TYPE_CHECKING:
    from rosetta.program_reader.enterprise_cobol.lift import Item, Lift


def first(l: Lift) -> dict[Any, Any]:
    """{(area, offset): half bytes} that the start-up code puts into the data"""
    got = getattr(l, "first_values", None)
    if got is None:
        got = l.first_values = {}
        for i in l.items:
            if not l.begin <= i.at < l.end:
                put(got, i)
    return got


def put(cells: dict[Any, Any], i: Item) -> None:
    if i.kind == "store" and not i.idx:
        for j, c in enumerate(i.cells):
            cells[i.area, i.off + j] = c
    elif i.kind == "long" and not i.idx and i.n[0] == "n" and i.n[1] < 1 << 20:
        n, m = i.n[1], i.m[1] if i.m[0] == "n" else None
        src = i.src[1] if i.src and i.src[0] == "s" else b"" if m == 0 else None
        for j in range(n):
            b = None if m is None else (src[j] if src is not None and j < len(src) else None) if j < m else i.pad
            cells[i.area, i.off + j] = None if b is None else (b >> 4, b & 15)


class Known:
    def __init__(self, l: Lift, before: Any = ()) -> None:
        self.new: dict[Any, Any]
        self.l, self.cells, self.new = l, first(l), {}
        for i in before:
            put(self.new, i)

    def cell(self, area: str, off: int) -> Any:
        return self.new.get((area, off), self.cells.get((area, off)))

    def bytes(self, area: str, off: int, n: int) -> bytes | None:
        out = [self.cell(area, off + j) for j in range(n)]
        if any(c is None or not isinstance(c[0], int) or not isinstance(c[1], int) for c in out):
            return None
        return bytes(c[0] << 4 | c[1] for c in out)

    def number(self, area: Any, off: Any, n: Any) -> Any:
        b = self.bytes(area, off, n)
        return None if b is None else int.from_bytes(b, "big")

    def address(self, area: Any, off: Any) -> Any:
        """the field whose address was put there"""
        c = [self.cell(area, off + j) for j in range(4)]
        e = None if None in c else v.read_binary(c)
        return self.l.field(e, "X", 0) if e and e[0] == "p" else None
