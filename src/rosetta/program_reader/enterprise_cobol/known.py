# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What stands in the program's own data at some place, as far as constants or addresses were put there: the first values (VALUE) and the
stores right in front of the place."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rosetta.program_reader.enterprise_cobol import values as v

if TYPE_CHECKING:
    from rosetta.program_reader.enterprise_cobol.lift import Item, Lift


PAGE = 4096
UNSET = ("unset",)


class Cells:
    """Half bytes by area and offset, a page of places at a time: a large table is mostly full, and one entry for each byte takes too much room."""

    def __init__(self, image: bytes | bytearray | None = None) -> None:
        self.pages: dict[tuple[str, int], list[Any]] = {}
        self.image = image  # of WORKING-STORAGE, where it stands in the module

    def put(self, area: str, off: int, cells: list[Any]) -> None:
        n = 0
        while n < len(cells):
            page = self.pages.setdefault((area, (off + n) // PAGE), [])
            page += [UNSET] * (PAGE - len(page))
            at = (off + n) % PAGE
            some = cells[n : n + PAGE - at]
            page[at : at + len(some)] = some
            n += len(some)

    def get(self, area: str, off: int) -> Any:
        page = self.pages.get((area, off // PAGE))
        c = page[off % PAGE] if page else UNSET
        if c is UNSET and self.image is not None and area == "W" and 0 <= off < len(self.image):
            c = v.BYTES[self.image[off]]
        return c

    def add(self, i: Item) -> None:
        """what a store puts there; None where that is not known"""
        if i.kind == "store" and not i.idx:
            self.put(i.area, i.off, i.cells)
        elif i.kind == "long" and not i.idx and i.n[0] == "n" and i.n[1] < 1 << 20:
            n, m = i.n[1], i.m[1] if i.m[0] == "n" else None
            src = i.src[1] if i.src and i.src[0] == "s" else b""
            if m is None:
                self.put(i.area, i.off, [None] * n)
            else:
                some = [v.BYTES[x] for x in src[: min(m, n)]]
                self.put(i.area, i.off, some + [None] * (min(m, n) - len(some)) + [None if i.pad is None else v.BYTES[i.pad]] * (n - m))


def first(l: Lift) -> Cells:
    """what the start-up code puts into the data"""
    got: Cells | None = getattr(l, "first_values", None)
    if got is None:
        at = l.p.still.get(l.p.ws)
        got = l.first_values = Cells(l.p.t[at[0] : at[1]] if at else None)
        for i in l.items:
            if not l.begin <= i.at < l.end:
                got.add(i)
    return got


class Known:
    def __init__(self, l: Lift, before: Any = ()) -> None:
        self.l, self.first, self.new = l, first(l), Cells()
        for i in before:
            self.new.add(i)

    def cell(self, area: str, off: int) -> Any:
        c = self.new.get(area, off)
        c = self.first.get(area, off) if c is UNSET else c
        return None if c is UNSET else c

    def bytes(self, area: str, off: int, n: int) -> bytes | None:
        out = [self.cell(area, off + j) for j in range(n)]
        if any(c is None or not isinstance(c[0], int) or not isinstance(c[1], int) for c in out) or self.first.image is not None and not any(map(any, out)):
            return None  # without RENT a field without VALUE is zeros
        return bytes(c[0] << 4 | c[1] for c in out)

    def number(self, area: Any, off: Any, n: Any) -> Any:
        b = self.bytes(area, off, n)
        return None if b is None else int.from_bytes(b, "big")

    def address(self, area: Any, off: Any) -> Any:
        """the field whose address was put there"""
        c = [self.cell(area, off + j) for j in range(4)]
        e = None if None in c else v.read_binary(c)
        return self.l.field(e, "X", 0) if e and e[0] == "p" else None
