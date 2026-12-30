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


def changed(l: Lift) -> Cells:
    """None where a statement of the program puts something"""
    got: Cells | None = getattr(l, "changed_places", None)
    if got is None:
        got = l.changed_places = Cells()
        for i in l.items:
            if l.begin <= i.at < l.end and i.kind in ("store", "long") and not i.idx:
                got.put(i.area, i.off, [None] * (len(i.cells) if i.kind == "store" else min(i.n[1], 1 << 20) if i.n[0] == "n" else 0))
    return got


class Known:
    """before: the stores right in front of a statement. For a statement a first value counts only where no other statement puts something."""

    def __init__(self, l: Lift, before: list[Item] | None = None) -> None:
        self.l, self.places = l, [first(l)] if before is None else [Cells(), changed(l), first(l)]
        for i in before or ():
            self.places[0].add(i)

    def cell(self, area: str, off: int) -> Any:
        c = next((c for p in self.places if (c := p.get(area, off)) is not UNSET), None)
        return c

    def any(self, area: str, off: int, n: int) -> bool:
        """Whether something is known to stand in these bytes at first."""
        first = self.places[-1]
        return area == "W" and first.image is not None and any(first.image[off : off + n]) or any((area, page) in first.pages for page in range(off // PAGE, (off + n - 1) // PAGE + 1))

    def bytes(self, area: str, off: int, n: int) -> bytes | None:
        out = [self.cell(area, off + j) for j in range(n)]
        if (
            any(c is None or not isinstance(c[0], int) or not isinstance(c[1], int) for c in out)
            or self.places[-1].image is not None
            and not any(map(any, out))
        ):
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
