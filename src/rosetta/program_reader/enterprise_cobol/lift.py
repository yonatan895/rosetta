# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""From instructions to statements: runs every block over the values of the registers and of the work storage and writes down each effect
that the program's own data see, each call and each branch. Every instruction is accounted for: it is part of a statement, or known
housekeeping, or it is reported."""

from __future__ import annotations

import bisect
import itertools
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from typing import TYPE_CHECKING, Any

from rosetta.program_reader.enterprise_cobol import disasm
from rosetta.program_reader.enterprise_cobol import values as v
from rosetta.program_reader.enterprise_cobol.flow import led
from rosetta.program_reader.enterprise_cobol.limit import TimeUp
from rosetta.program_reader.enterprise_cobol.values import (
    binary,
    content,
    digits,
    field_as,
    heavy,
    isnum,
    minus,
    move,
    neg,
    num,
    over,
    packed,
    plus,
    read_packed,
    rest,
    shift,
    string,
    times,
    zoned,
)

if TYPE_CHECKING:
    from rosetta.program_reader.enterprise_cobol.disasm import Ins
    from rosetta.program_reader.enterprise_cobol.flow import Flow
    from rosetta.program_reader.enterprise_cobol.program import File
    from rosetta.program_reader.enterprise_cobol.runtime import SortFile
    from rosetta.program_reader.enterprise_cobol.values import Expr

NONE: Any = frozenset()
STRICT = False  # tests: an error in a rule is not caught
UPPER = None


class Item:
    adv: Any
    block: Any
    cond: Any
    first: Any
    how: Any
    input: Any
    into: Any
    last: Any
    mode: Any
    named: Any
    no: Any
    on: Any
    out: Any
    output: Any
    parts: Any
    places: Any
    raw: Any
    resp: Any
    slot: Any
    sql: Any
    text: Any
    to: Any
    value: Any
    work: Any
    m: Expr
    n: Expr
    file: File
    files: list[tuple[Any, Any]]
    key: None
    length: None
    own: None
    src: None
    code: bytes
    cell: int
    off: int
    pad: int
    pos: int
    step: int
    cells: list[Any]
    args: list[Expr]
    area: str
    source: Any
    upon: str
    verb: str
    idx: tuple[Any, ...]
    __slots__ = (
        "__dict__",
        "area",
        "at",
        "block",
        "cells",
        "cond",
        "end",
        "first",
        "how",
        "idx",
        "kind",
        "last",
        "no",
        "off",
        "pos",
        "prov",
        "q",
        "to",
    )  # a large program has many of them

    def __init__(self, kind: str, at: int, prov: AbstractSet[int], **a: Any) -> None:
        self.kind, self.at, self.prov = kind, at, set(prov)
        self.end = at
        self.q = False  # something in it is a guess or was not understood
        for k, w in a.items():
            setattr(self, k, w)

    def __repr__(self) -> Any:
        return f"{self.at:X} {self.kind} { ({k: getattr(self, k) for k in self.__slots__[4:-1] + tuple(self.__dict__) if hasattr(self, k)}) }"


class State:
    fm: dict[Expr, Any]

    def __init__(self) -> None:
        self.r: list[Any] = [None] * 16
        self.rp = [NONE] * 16
        self.m: dict[Expr, Any]
        self.mp: dict[Expr, frozenset[int]]
        self.m, self.mp = {}, {}
        self.cc: Any = None
        self.cp = NONE
        self.edge: Any = None

    def copy(self) -> State:
        s = State()
        s.r, s.rp, s.m, s.mp, s.cc, s.cp = list(self.r), list(self.rp), dict(self.m), dict(self.mp), self.cc, self.cp
        return s


def refs(e: Expr, out: list[Expr] | None = None) -> list[Expr]:
    """all fields in an expression"""
    if out is None:
        out = []
    if isinstance(e, tuple):
        if e and e[0] == "f":
            out.append(e)
            for x, _ in e[5]:
                refs(x, out)
        elif e and e[0] not in ("s", "n"):
            for x in e[1:]:
                if isinstance(x, tuple):
                    refs(x, out)
    return out


def rr(f: Any) -> Any:
    def x(self: Any, k: Ins, st: State) -> None:
        a, b = st.r[k.r1], st.r[k.r2]
        prov = st.rp[k.r1] | st.rp[k.r2]
        if k.r1 != k.r2 and k.op in ("ALR", "SLR") and self.carry(k, st, a, b, prov):
            return
        if k.r1 != k.r2 and k.op in ("AR", "SR") and half_word(a) and half_word(b) and (a[0] != "n" or b[0] != "n"):
            st.r[k.r1], st.rp[k.r1] = ("h" + "+-"[k.op == "SR"], a, b), prov | {k.at}
            return
        e = f(a, b) if a is not None and b is not None else None
        if k.op[0] == "S" and k.r1 == k.r2:
            e, prov = num(0), NONE
        self.set(st, k.r1, e, prov, k)
        self.sign(st, e, prov | {k.at})

    return x


def rx(f: Any, n: Any) -> Any:
    def x(self: Any, k: Ins, st: State) -> None:
        a = st.r[k.r1]
        b, prov = self.arg(st, k, n)
        prov = prov | st.rp[k.r1]
        e = f(a, b) if a is not None and b is not None else None
        self.set(st, k.r1, e, prov, k)
        self.sign(st, e, prov | {k.at})

    return x


def add(a: Expr, b: Any) -> Any:
    if a[0] == "p" and b[0] not in ("p", "cell", "slot"):
        return move(a, b)
    if b[0] == "p" and a[0] not in ("p", "cell", "slot"):
        return move(b, a)
    return None if a[0] in PARTS or b[0] in PARTS else plus(a, b)


def sub(a: Expr, b: Expr) -> Expr | None:
    if a[0] == "p" and b[0] == "p" and a[1] == b[1]:
        return minus(v.move(("p", a[1], 0, a[3]), num(0)) and num(a[2] - b[2]), num(0)) if a[3] == b[3] else None
    if a[0] == "p" and b[0] not in ("p", "cell"):
        return move(a, neg(b))
    return None if a[0] in PARTS or b[0] in PARTS else minus(a, b)


def mul(a: Expr, b: Expr) -> Expr | None:
    return None if a[0] in PARTS or b[0] in PARTS else times(a, b)


class Lift:
    cuts: Any
    first_values: Any
    changed_places: Any

    def __init__(self, flow: Flow) -> None:
        self.f, self.p, self.t = flow, flow.p, bytes(flow.t)
        self.items: list[Item] = []
        self.used: set[int] = set()  # instructions that belong to a statement or to housekeeping
        self.notes: dict[int, str] = {}  # offset -> why an instruction was not understood
        self.cells = set(flow.exits) | set(flow.returns)
        self.incoming: dict[int, list[State]] = {}
        self.skip: dict[int, bool] = {}  # blocks that a statement has swallowed
        self.kinds: dict[Expr, set[str]] = {}  # (area, offset, length) -> kinds that instructions show
        self.perform_to: set[int] = set()
        self.sources: dict[int, int] = {}  # target of a branch -> the first branch that goes there
        for o, t in flow.targets.items():
            if isinstance(t, int):
                self.sources[t] = min(o, self.sources.get(t, o))
        self.begins = set(flow.first.values())
        self.returned = {o for s in flow.returns.values() for o in s}
        self.begin, self.end, self.way = bounds(self)
        self.ranges = self.performs()
        self.returned -= {r[3] for r in self.ranges if r[4]}
        text = bytes(self.t[flow.p.base : flow.p.end]).decode("cp037").upper()
        table = text.find("DFHEITAB ")  # fields of the CICS translator stand in front of the program's own
        self.own, self.translator = (2312, text[table + 9 : table + 12]) if table >= 0 else (0, "")
        self.eib: Any = None  # the item of the LINKAGE SECTION for the block that CICS keeps for a task
        self.loose: set[Expr]
        self.longer: dict[Any, Any]
        self.loose, self.longer = set(), {}  # packed fields read by UNPK alone; those that are the first bytes of a longer one -> its length
        self.broken: list[Any] = []  # places where a rule of this reader failed
        self.late: int | None = None  # where the time was over: for reading,
        self.flat: int | None = None  # for the structure,
        self.rest: int | None = None  # for writing
        self.untold = 0  # fields without a line for the same reason
        self.block = 0  # the one that is read; 0: none
        self.cell_of: dict[int, int] = {}  # place behind a PERFORM -> its cell
        for c, places in flow.returns.items():
            for o in places:
                self.cell_of.setdefault(o, c)
        self.watched: frozenset[int] = frozenset()  # instructions that somebody asks for
        self.works: dict[int, list[tuple[bool, Expr | None]]] = {}  # for these: what they find in storage and what they write
        self.unseen: dict[Any, Any] = {}  # what the text says from public descriptions only -> places
        self.names: dict[Expr, Expr]
        self.setup: list[Any]
        self.names, self.setup = {}, []  # (area, offset) -> (name, length); code of the precompiler of DB2
        self.sorts: dict[str, SortFile] = {}  # name of an area -> sort file
        self.back = {t for o, t in flow.targets.items() if isinstance(t, int) and t <= o}

    def call_fields(self, area: Any, off: int, table: dict[int, Expr]) -> None:
        """names that IBM gives to the fields of a block: {offset: (name, length, kind)}"""
        for o, row in table.items():
            w, n, k = row if len(row) > 2 else row + ("X",)
            self.names[area, off + o] = w, n, k
            if k != "X":
                self.kinds.setdefault((area, off + o, n), set()).add(k)

    # ---- the extent of every PERFORM
    def performs(self) -> list[tuple[int, int, int, int, bool]]:
        """A PERFORM saves the way out of its range and restores it at the end: (start, end, cell, return address, made by the compiler for itself)"""
        f, began, out = self.f, {}, []
        backs: dict[int, list[int]] = {}
        self.mid: dict[int, dict[str, Any]]
        self.sorted, self.mid = sorted(f.states), {}
        for o in f.order:
            k = f.ins[o]
            if k.op != "MVC" or k.l1 != 4 or k.b1 != k.b2:
                continue
            w = self.state_at(o)["r"][k.b1]
            if w != ("p", "DSA", 0):
                continue
            if k.d2 in self.cells and k.d1 not in self.cells:
                began[k.d2, k.d1] = o
            elif (k.d1, k.d2) in began:
                s = began.pop((k.d1, k.d2))
                if k.d1 not in backs:
                    backs[k.d1] = sorted(f.returns.get(k.d1, ()))
                back = backs[k.d1][bisect.bisect_right(backs[k.d1], s) : bisect.bisect_right(backs[k.d1], o)]
                to = [f.targets[q] for q in f.order[bisect.bisect_left(f.order, s) : bisect.bisect_right(f.order, o)] if isinstance(f.targets.get(q), int)]
                if back:  # the compiler's own routines stand outside of the program's statements
                    out.append((s, o, k.d1, back[0], any(not self.begin <= t < self.end for t in to)))
        return sorted(out)

    def range_of(self, o: int) -> tuple[int, int, int, int, bool] | None:
        i = bisect.bisect_right(self.ranges, (o, 1 << 40)) - 1
        return self.ranges[i] if i >= 0 and self.ranges[i][0] <= o <= self.ranges[i][1] else None

    def loops(self) -> None:
        """PERFORM with VARYING, UNTIL or TIMES: the branches to the paragraph become the PERFORM and the way back to the test"""
        by: dict[int, list[Item]] = {}  # place -> branches there
        more: dict[int, list[Item]] = {}  # number of an item -> what stands for it
        for i in self.items:
            if i.kind in ("jump", "perform"):
                by.setdefault(i.at, []).append(i)
        places = sorted(by)
        for s, e, cell, back, own in self.ranges:
            out = [
                i for o in places[bisect.bisect_left(places, s) : bisect.bisect_right(places, e)] for i in by[o] if isinstance(i.to, int) and not s <= i.to <= e
            ]
            if own or not out:
                continue
            last = max(out, key=lambda i: i.at)
            at = last.at
            if last.kind == "perform" and back == at + self.f.ins[at].size and len(out) == 1:
                continue
            if any(i.to != last.to for i in out):
                for i in out:
                    i.q = True
                continue
            new = [
                Item("perform", at, {at}, to=last.to, cell=cell, block=last.block, pos=at + 1),
                Item("jump", at, {at}, cond=None, to=back, block=last.block, pos=at + 1.5),
            ]
            if last.kind != "perform":
                last.cond, last.to = negate(last.cond), at + self.f.ins[at].size
                new = [last, *new]
            more[id(last)] = new
            n = next(n for n, i in enumerate(by[at]) if i is last)
            by[at][n : n + 1] = new
            for i in out:
                if i is not last:
                    i.to = at + 1

        def spread(i: Item) -> list[Item]:
            return [x for y in more[id(i)] for x in ([y] if y is i else spread(y))] if id(i) in more else [i]

        if more:
            self.items = [x for i in self.items for x in spread(i)]

    def inline(self, st: State, o: Any) -> bool:
        """Runs a routine that the compiler has made for itself, such as the one for the length of a table; False if it is not a simple one."""
        n = 0
        while o in self.f.ins and n < 400:
            n += 1
            k = self.f.ins[o]
            to = self.f.targets.get(o)
            self.used.add(o)
            if k.op == "BCR" and isinstance(to, tuple):
                return True
            r = self.range_of(o) if k.op == "BC" and k.r1 == 15 else None
            if r and isinstance(to, int) and not r[0] <= to <= r[1]:
                if not self.inline(st, to):  # one of these routines uses another one
                    return False
                o = r[3]
                continue
            if k.op == "BC" and k.r1:
                a = self.f.ins.get(o + 4)
                if not isinstance(to, int):
                    return False
                if k.r1 == 15 or a is not None and a.op == "BC" and a.r1 == 15 and k.r1 == 7 and self.leaves(o + 4):
                    o = to  # "nothing has changed" would leave at once
                    continue
                return False
            self.next = o + k.size
            self.jumped: Any = None
            self.exec(k, st)
            o = self.jumped or self.next
        return False

    def leaves(self, o: int) -> bool:
        for _ in range(4):
            k = self.f.ins.get(o)
            to = self.f.targets.get(o)
            if k is None or k.op == "BCR":
                return isinstance(to, tuple)
            o = to if k.op == "BC" and k.r1 == 15 and isinstance(to, int) else o + k.size
        return False

    # ---- places
    def area(self, p: Any) -> Any:
        """(name, offset) of an address in the program's own data, or None"""
        a, o, q = p[1], p[2], self.p
        if isinstance(a, tuple):
            k, n = a
            if k == "A":
                if n == q.ws:
                    return "W", o
                if n == q.special:
                    return "R", o
                if n in q.control:
                    return None
                for c, (f, at) in q.record.items():
                    if q.cells.get(c, (None,))[0] == n:
                        return "F:" + f.dd, o + at - q.cells[c][1] * 0
                return f"A{n}", o
            if k == "L":
                return f"L{n}", o
            if k == "B" and n in q.record:
                f, at = q.record[n]
                return "F:" + f.dd, o + at
            if k == "B":
                return f"T{n:X}", o
        if a == "TGT" and self.is_index(o):
            return "I", o
        return None

    def is_index(self, o: int) -> bool:
        q = self.p
        return o in getattr(q, "indexes", ())

    def field(self, p: Expr, kind: str, n: int) -> Expr | None:
        """The field at an address, or None when it is not the program's own data."""
        w = self.area(p)
        return None if w is None else ("f", w[0], w[1], kind, n, p[3])

    def ea(self, st: State, b: int, d: int, x: int = 0) -> Any:
        """An address or a number."""
        if not b and not x:
            return num(d)
        e = st.r[b] if b else st.r[x]
        if b and x:
            w = st.r[x]
            if e is None or w is None:
                return None
            if w[0] == "p" and e[0] != "p":
                e, w = w, e
            if e[0] == "p" and w[0] == "p":
                return None
            e = move(e, w) if e[0] == "p" else plus(e, w)
        if e is None:
            return None
        if e[0] == "p":
            if e[1] == "M" and self.p.begin and self.p.lead(e[2] + d)[0] != "M":
                return led(*self.p.lead(e[2] + d)) + (e[3],)
            return ("p", e[1], e[2] + d, e[3])
        if e[0] in ("slot", "ext", "cell"):
            return None
        return plus(e, num(d))

    def eap(self, st: State, b: int, x: int = 0) -> frozenset[int]:
        """what the registers of an address come from (matters only when a number is in them)"""
        out = NONE
        for r in (b, x):
            if r and st.r[r] is not None and (st.r[r][0] != "p" or st.r[r][3]):
                out |= st.rp[r]
        found: frozenset[int] = out
        return found

    # ---- memory
    def read(self, st: State, p: Any, n: Any) -> tuple[Any, ...]:
        """(half bytes, origin) of n bytes"""
        if p is None or p[0] != "p":
            return [None] * n, NONE
        a, o = p[1], p[2]
        if a == "M" and not p[3]:
            if o >= 0 and o + n <= len(self.t):
                if n == 4 and o in self.p.m.relocs:
                    w = self.old(self.f.cell({"mem": {}}, "M", o))
                    return [(("w", w, 2 * i, 4), ("w", w, 2 * i + 1, 4)) for i in range(4)], NONE
                return string(("s", self.t[o : o + n]), n), NONE
            return [None] * n, NONE
        f = self.field(p, "X", n)
        if f:
            return string(f, n), NONE
        if p[3]:
            return [None] * n, NONE
        out, prov = [], NONE
        for i in range(n):
            out.append(st.m.get((a, o + i)))
            prov |= st.mp.get((a, o + i), NONE)
        if n == 4 and None in out:
            w = self.old(self.f.cell({"mem": getattr(st, "fm", {})}, a, o))
            if w:
                return [(("w", w, 2 * i, 4), ("w", w, 2 * i + 1, 4)) for i in range(4)], prov
        return out, prov

    def number(self, st: State, p: Any, n: Any, kind: str, loose: bool = False) -> tuple[Any, ...]:
        """The number in n bytes read as packed, zoned or binary, and its origin. loose: perhaps only the first bytes of a longer one"""
        f = self.field(p, kind, n) if p and p[0] == "p" else None
        if f:
            if loose:
                self.loose.add(f[1:3] + (n,))
            else:
                self.kinds.setdefault(f[1:3] + (n,), set()).add(kind)
            return f, NONE
        c, prov = self.read(st, p, n)
        if any(x is None or None in x for x in c):
            return None, prov
        e = v.read_packed(c) if kind == "P" else v.read_zoned(c) if kind == "Z" else v.read_binary(c)
        if e and e[0] == "f" and e[3] == kind:
            self.kinds.setdefault(e[1:3] + (e[4],), set()).add(kind)
        return e, prov

    def write(self, st: State, k: Ins, p: Expr | None, c: list[Any], prov: frozenset[int], how: str = "") -> None:
        """Puts half bytes into memory; for the program's own data that is a statement."""
        o = k.at
        if p is None or p[0] != "p":
            self.unknown(k, "where it stores is not known")
            return
        prov = prov | {o}
        n = len(c)
        if n and c[-1] and isinstance(c[-1][-1], tuple) and heavy(c[-1][-1]):
            c = [None] * n
        w = self.area(p)
        if w is None:
            if p[3] or p[1] == "M":
                self.unknown(k, "stores into work storage by an index" if p[3] else "stores into its own code or constants")
                return
            for i in range(n):
                st.m[(p[1], p[2] + i)] = c[i]
                st.mp[(p[1], p[2] + i)] = prov
            self.house(k, p)
            return
        if w == ("R", 8) and k.op == "STH" and st.r[k.r1] and st.r[k.r1][:2] == ("fn", "RETURN-CODE"):
            self.used.add(o)  # every CALL sets RETURN-CODE
            return
        self.forget(st, w[0], w[1], n, p[3])
        self.items.append(Item("store", o, prov, area=w[0], off=w[1], idx=p[3], cells=list(c), how=how or k.op, block=self.block))
        self.take(prov)

    def house(self, k: Ins, p: Expr) -> None:
        """stores into control blocks, cells of addresses and save areas"""
        a, o = p[1], p[2]
        if (
            a == "DSA"
            and (o in self.cells or o < 0xD0)
            or a in ("TGT", "CAA", "DSA0", "CAA0")
            and not self.is_index(o)
            or isinstance(a, tuple)
            and a[0] == "A"
            and a[1] in self.p.control
        ):
            self.used.add(k.at)

    def forget(self, st: State, area: str, off: int, n: int, idx: tuple[Any, ...]) -> None:
        """values read from a field before it changes are no longer the field"""

        def hit(e: Expr) -> bool:
            return any(f[1] == area and (idx or f[5] or not n or not f[4] or f[2] < off + n and off < f[2] + f[4]) for f in refs(e))

        memo: dict[Expr, bool] = {}
        for i in range(16):
            e = st.r[i]
            if e is not None and e[0] != "p" and hit(e):
                st.r[i] = ("old", e)
        for key, c in list(st.m.items()):
            if c is None:
                continue
            for h in c:
                if isinstance(h, tuple):
                    q = memo.get(h[1])
                    if q is None:
                        q = memo[h[1]] = hit(h[1])
                    if q:
                        st.m[key] = tuple(
                            ("d" if x[0] == "d" else x[0],) + (("old", x[1]),) + x[2:] if isinstance(x, tuple) and memo.get(x[1], False) else x for x in c
                        )
                        break

    def take(self, prov: AbstractSet[int]) -> None:
        self.used |= prov

    def unknown(self, k: Ins, why: str) -> None:
        self.notes[k.at] = why

    def changed(self, st: State, e: Expr) -> None:
        """a call has written into a field"""
        if e and e[0] == "f":
            self.forget(st, e[1], e[2], e[4], e[5])

    def handed(self, st: State, args: list[Expr]) -> None:
        """a program that is called can change all that stands where its arguments are"""
        for area in {f[1] for e in args for f in refs(e)}:
            self.forget(st, area, 0, 0, ())

    def again(self, k: Ins, a: Any, c: list[tuple[int, int]], prov: frozenset[Any]) -> bool:
        """a part of the bytes just stored is stored once more as it is: MOVE 0 to a field with decimals"""
        w, q = self.area(a) if a and a[0] == "p" else None, self.items[-1] if self.items else None
        if (
            w
            and q
            and q.kind == "store"
            and q.block == self.block
            and (q.area, q.idx) == (w[0], a[3])
            and 0 <= w[1] - q.off < len(q.cells) - len(c) + 1
            and len(c) < len(q.cells)
            and list(q.cells[w[1] - q.off :][: len(c)]) == list(c)
        ):
            q.prov |= prov | {k.at}
            self.take(q.prov)
            return True
        return False

    def eat_checks(self, it: Item, f: File, st: State) -> None:
        """branches behind the first store into the file's block and in front of the call: the length of the record is tested against its limits"""
        start: Any = st.mp.get((("A", f.area), 0xC9)) if f else None
        a = self.items[-2] if start and self.items[-2:-1] else None
        if a and a.kind == "store" and a.at > max(start) and (a.area, a.off, len(a.cells)) == ("F:" + f.dd, -4, 4) and None not in a.cells:
            e = v.read_binary(a.cells)  # the length in front of a record that varies
            if e and len(refs(e)) == 1 and e == times(plus(refs(e)[0], num(4)), num(65536)):
                f.depending = (*refs(e)[0][1:3], refs(e)[0][4])
                it.prov |= self.items.pop(-2).prov
        while (
            start
            and self.items[-2:-1]
            and self.items[-2].kind == "jump"
            and self.items[-2].cond is not None
            and self.items[-2].at > max(start)
            and self.items[-2].to <= it.at
        ):
            a = self.items.pop(-2)
            it.prov |= a.prov
            e = (refs(a.cond) + [None])[0]
            f.depending = (*e[1:3], e[4]) if e else None

    def eat_status(self, it: Item, f: Any) -> None:
        """the '00' that goes into FILE STATUS in front of every call for a file belongs to that call"""
        if f is None or f.status is None:
            return
        w = self.area(self.old(("p",) + (runtime_place(self, f) or ("?", 0))))
        for q in reversed(self.items[-6:-1]):
            if q.kind == "store" and w and (q.area, q.off) == w and q.cells == [(15, 0), (15, 0)] and q.block == it.block:
                it.prov |= q.prov
                self.items.remove(q)
                return
            if q.kind not in ("store",):
                return

    def state_at(self, o: int) -> dict[str, Any]:
        """the addresses in the registers in front of an instruction anywhere in a block"""
        got = self.f.states.get(o) or self.mid.get(o)
        if got is None:
            i = bisect.bisect_right(self.sorted, o) - 1
            b = self.sorted[i] if i >= 0 else o
            st: Any = {"r": list(self.f.states[b]["r"]), "mem": self.f.states[b]["mem"]} if b in self.f.states else {"r": [None] * 16, "mem": {}}
            if len(self.mid) > 1000:
                self.mid.clear()
            while b < o and b in self.f.ins:
                self.f.step(self.f.ins[b], st)
                b += self.f.ins[b].size
                st["own"] = False
                self.mid[b] = {"r": list(st["r"]), "mem": st["mem"]}
            got = st
        return got

    def start_at(self, o: int) -> None:
        """statements go on here, perhaps in the middle of a block"""
        if o not in self.f.states and o not in self.more and o in self.f.ins:
            self.more.add(o)
            bisect.insort(self.work, o)

    # ---- blocks
    def old(self, w: Expr | None) -> Expr | None:
        """a value of flow.py in the form used here"""
        if w is None:
            return None
        if w[0] == "p" and len(w) == 3:
            return ("p", w[1], w[2], ())
        return w

    def enter(self, b: int) -> State:
        base = self.state_at(b)
        st = State()
        st.r = [self.old(w) for w in base["r"]]
        st.fm = base["mem"]
        got = self.incoming.get(b, [])
        if b in self.back or b in self.returned or b in self.perform_to or not got:
            return st
        first = got[0]
        for i in range(16):
            e = first.r[i]
            if e is not None and all(s.r[i] == e for s in got):
                st.r[i] = e
                st.rp[i] = frozenset().union(*[s.rp[i] for s in got])
        for key, c in first.m.items():
            if c is not None and all(s.m.get(key) == c for s in got):
                st.m[key] = c
                st.mp[key] = frozenset().union(*[s.mp[key] for s in got])
        if all(s.cc == first.cc for s in got):
            st.cc, st.cp = first.cc, frozenset().union(*[s.cp for s in got])
        else:
            self.join_cc(st, got)
        return st

    def join_cc(self, st: State, got: list[State]) -> None:
        """two comparisons one after the other that meet: the second went on where the first had ended"""
        q = [s for s in got if s.cc and s.cc[0] == "cmp"]
        if len(q) < 2 or len(q) != len(got):
            return
        q.sort(key=lambda s: max(s.cp or {0}))
        a, b = q[0].cc[1], q[0].cc[2]
        prov = q[0].cp
        for s in q[1:]:
            if q[q.index(s) - 1].edge not in (6, 7):
                return
            c, d = s.cc[1], s.cc[2]
            a, b, prov = glue(a, c), glue(b, d), prov | s.cp
            if a is None or b is None:
                return
        st.cc, st.cp = ("cmp", a, b), prov

    def run(self, entry: int) -> Lift:
        try:
            self.blocks()
            self.block = 0
            self.loops()
        except TimeUp:
            if not self.block:
                self.f.cut_short = True  # half of the work on the branches: no statement is sure
            else:
                self.stop_at(self.block)
        return self

    def blocks(self) -> None:
        f = self.f
        for o, t in f.targets.items():
            r = self.range_of(o)
            if isinstance(t, int) and (not r and o + f.ins[o].size in self.returned or r and not r[4] and not r[0] <= t <= r[1]):
                self.perform_to.add(t)
        self.more: set[int]
        self.work, self.more = list(self.sorted), set()
        at = 0
        while at < len(self.work):
            b = self.block = self.work[at]
            self.p.limit.check()
            at += 1
            if b in self.skip:
                continue
            if self.fill(b):
                continue
            st = self.enter(b)
            self.incoming.pop(b, None)
            o = b
            while o in f.ins:
                k = f.ins[o]
                nxt = o + k.size
                self.next = nxt
                self.jumped = None
                self.stop = False
                self.exec(k, st)
                if self.jumped is not None:  # a statement took several instructions
                    nxt = self.jumped
                    for i, w in enumerate(self.state_at(nxt)["r"]):
                        if w is not None and w[0] == "p":  # base registers loaded on the way
                            st.r[i] = self.old(w)
                    if nxt in f.states:
                        self.go(st, nxt)
                        break
                if self.stop:
                    break
                o = nxt
                if o in f.states:
                    self.go(st, o)
                    break

    def stop_at(self, b: int) -> None:
        """The time is over at block b: whatever stands from there on is not read. The blocks were taken in the order of their places; the
        last statements in front of it may go on behind it."""
        self.late = b
        self.items = [i for i in self.items if i.at < b]
        self.used = {o for o in self.used if o < b}
        for i in self.items[-5:]:
            i.q = True

    def swallow(self, a: int, b: int) -> None:
        """instructions from a to b belong to what has been read already"""
        for o in self.f.order[bisect.bisect_left(self.f.order, a) : bisect.bisect_left(self.f.order, b)]:
            self.used.add(o)
            if o in self.f.states:
                self.skip[o] = True

    def ops(self, o: int, names: tuple[Any, ...]) -> list[Ins] | None:
        """the instructions from o on if they are the given ones; a base register may be loaded between them"""
        out = []
        for q in names:
            k = self.f.ins.get(o)
            while k is not None and k.op == "L" and k.b2 in (9, 12) and "L" not in q:
                o += 4
                k = self.f.ins.get(o)
            if k is None or k.op not in q:
                return None
            out.append(k)
            o += k.size
        return out

    def fill(self, b: int) -> bool:
        """MVC 0(n,x),a; LA x,n(x); BCT c,b: the same bytes into every element of a table"""
        s = self.ops(b, (("MVC",), ("LA",), ("BCT",)))
        got = self.incoming.get(b, [])
        if not s or self.f.targets.get(s[2].at) != b or len(got) != 1 or not s[1].r1 == s[0].b1 == s[1].b2 or s[1].x or s[1].d2 != s[0].l1:
            return False
        st = got[0].copy()
        n, a, c = st.r[s[2].r1], self.ea(st, s[0].b1, s[0].d1), self.ea(st, s[0].b2, s[0].d2)
        if n is None or not isnum(n) or not 0 < n[1] * s[0].l1 <= 1 << 20 or a is None or a[0] != "p" or c is None or c[0] != "p" or not self.area(a):
            return False
        x, q = self.read_new(st, c, s[0].l1) if self.area(c) else (None, NONE)
        if x is None:
            x, q = self.read(st, c, s[0].l1)
        e, _kind = content(list(x))
        w, prov = self.area(a), q | st.rp[s[2].r1] | st.rp[s[0].b1] | {k.at for k in s}
        if e is None or e[0] == "s" and len(set(e[1])) == 1:
            self.write(st, s[0], a, list(x) * n[1], prov, "fill")
        else:  # the first element, made before, goes into all others
            size = n[1] * s[0].l1
            self.forget(st, w[0], w[1], size, a[3])
            self.items.append(Item("long", b, prov, area=w[0], off=w[1], idx=a[3], n=num(size), src=e, m=num(0), fill=True, pad=None, block=self.block))
            self.take(prov)
        self.swallow(b, s[2].at + 4)
        st.r[s[0].b1] = move(a, num(n[1] * s[0].l1 - s[0].d1))
        st.r[s[2].r1] = num(0)
        self.incoming.setdefault(s[2].at + 4, []).append(st)
        return True

    def go(self, st: State, to: int, edge: int | None = None) -> None:
        if self.f.alive and to in self.f.alive and self.block not in self.f.alive:
            return
        s = st.copy()
        s.edge = edge
        self.incoming.setdefault(to, []).append(s)

    # ---- instructions
    def exec(self, k: Ins, st: State) -> None:
        op, o = k.op, k.at
        r, _rp = st.r, st.rp
        m = getattr(self, "x_" + op, None)
        if o in self.watched:
            self.works[o] = self.operands(k, st)
        if op in PAIRS and (k.r1 & 1 or op in PAIRS[-2:] and k.r2 & 1):
            m = None
            r[k.r1 & 14] = r[k.r1 | 1] = None
        if m:
            n = len(self.items)
            try:
                m(k, st)
            except Exception as e:  # a case that nobody thought of: the instruction is shown, the rest goes on
                if STRICT:
                    raise
                del self.items[n:]
                self.used.discard(o)
                self.unknown(k, f"the reader failed: {type(e).__name__}")
                self.broken.append(o)
                self.jumped = None
                self.damage(k, st)
                for i in range(16):
                    if i in (k.r1, 0, 1, 14, 15):
                        r[i] = None
            return
        self.unknown(k, "instruction not known here")
        self.damage(k, st)
        if k.fmt in ("RR", "RX", "RS", "RSM") and k.r1 is not None and k.r1 < 16:
            r[k.r1] = None

    def damage(self, k: Ins, st: State) -> None:
        """what an instruction that is not understood changes is not known behind it"""
        st.cc = None
        if "s" not in k.facts:
            return
        second = k.fmt[:2] in ("RX", "RS", "SH")
        a = self.ea(st, k.b2 if second else k.b1, k.d2 if second else k.d1, k.x or 0 if second else 0)
        n = k.raw.length or k.l1 or 0
        if a is None or a[0] != "p" or a[3] or not n:
            self.lost(st)
        elif self.area(a):
            area, off = self.area(a)
            self.forget(st, area, off, n, a[3])
        else:
            for i in range(n):
                st.m[a[1], a[2] + i] = None

    def lost(self, st: State) -> None:
        """something that is not understood may have written into every field and every work field"""
        st.m, st.cc = dict.fromkeys(st.m), None
        for i, e in enumerate(st.r):
            if e is not None and refs(e):
                st.r[i] = None

    def operands(self, k: Ins, st: State) -> list[tuple[bool, Expr | None]]:
        """(is it only written, what it is) for each operand in storage: a field, or what stands in the work storage"""
        out: list[tuple[bool, Expr | None]] = []
        kinds, written = STORED.get(k.op, ("XX", 0 if k.op.startswith("MV") else 1 if k.op.startswith("ST") else None))
        if k.fmt == "RX" and k.op not in STORED:
            kinds = "BB"
        for n, (b, d, size, x) in enumerate(((k.b1, k.d1, k.l1, 0), (k.b2, k.d2, k.l2, k.x or 0))):
            if b is None or d is None or n and k.op == "SRP" or "l" not in k.facts and "s" not in k.facts:
                continue
            size = size or k.raw.length or (k.l1 if n and k.fmt == "SS1" else 1) or 1
            p = self.ea(st, b, d, x)
            f = self.field(p, kinds[n], size) if p and p[0] == "p" else None
            if f is None and p and p[0] == "p" and n != written:
                c, _ = self.read(st, p, size)
                if all(h is not None and None not in h for h in c):
                    f = {"P": v.read_packed, "Z": v.read_zoned, "B": v.read_binary}[kinds[n]](c) if kinds[n] != "X" else content(c)[0]
            out.append((n == written, f))
        return out

    def set(self, st: State, i: int, e: Expr | None, prov: frozenset[int], k: Ins) -> None:
        if e is not None and e[0] in "+-*/" and heavy(e):
            e = None
        st.r[i] = e
        st.rp[i] = prov | {k.at}
        if e is None or e[0] in ("p", "slot", "ext", "cell", "n"):
            if e is None:
                self.unknown(k, "value not followed")
            elif e[0] != "p" or not e[3]:
                self.used.add(k.at)

    def arg(self, st: State, k: Ins, n: int, kind: str = "B") -> tuple[Any, ...]:
        """second operand of an RX instruction, as a number"""
        p = self.ea(st, k.b2, k.d2, k.x or 0)
        e, prov = self.number(st, p, n, kind) if p and p[0] == "p" else (None, NONE)
        return e, prov | self.eap(st, k.b2, k.x or 0)

    def x_LR(self, k: Ins, st: State) -> None:
        st.r[k.r1], st.rp[k.r1] = st.r[k.r2], st.rp[k.r2] | {k.at}
        e = st.r[k.r2]
        if e is None or e[0] in ("p", "n", "cell", "slot") and not (e[0] == "p" and e[3]):
            self.used.add(k.at)

    def x_LTR(self, k: Ins, st: State) -> None:
        e, prov = st.r[k.r2], st.rp[k.r2]
        s = self.ops(self.next, (("BC",), ("C",), ("BC",), ("A",)))
        if (
            s
            and s[0].r1 == 13
            and s[2].r1 == 2
            and self.arg(st, s[1], 4)[0] == num(3067671)
            and self.f.targets.get(s[0].at) == self.f.targets.get(s[2].at)
            and self.drop(self.f.targets[s[0].at])
        ):  # is it a day that a date function can take?
            self.used.add(k.at)
            self.swallow(self.next, s[3].at)
            self.jumped = s[3].at
            return
        self.set(st, k.r1, e, prov, k)
        self.sign(st, e, prov | {k.at})

    def sign(self, st: State, e: Expr | None, prov: Any) -> None:
        st.cc, st.cp = ("cmp", e, num(0)) if e is not None and e[0] not in ("p", "cell") else None, prov

    def x_LA(self, k: Ins, st: State) -> None:
        e = self.ea(st, k.b2, k.d2, k.x)
        self.set(st, k.r1, e, self.eap(st, k.b2, k.x), k)

    def x_L(self, k: Ins, st: State) -> None:
        e, prov = self.arg(st, k, 4)
        self.set(st, k.r1, e, prov, k)

    def x_LH(self, k: Ins, st: State) -> None:
        e, prov = self.arg(st, k, 2)
        self.set(st, k.r1, e, prov, k)

    def x_IC(self, k: Any, st: Any) -> None:
        e, prov = self.arg(st, k, 1)
        if st.r[k.r1] != num(0):
            e = None
        self.set(st, k.r1, e, prov | st.rp[k.r1], k)

    def x_ICM(self, k: Ins, st: State) -> None:
        n = {15: 4, 3: 2, 1: 1, 7: 3}.get(k.r2)
        p = self.ea(st, k.b2, k.d2)
        e, prov = self.number(st, p, n, "B") if n and p and p[0] == "p" else (None, NONE)
        if n != 4 and st.r[k.r1] != num(0):
            e = None
        self.set(st, k.r1, e, prov | self.eap(st, k.b2) | st.rp[k.r1] if n != 4 else prov | self.eap(st, k.b2), k)
        self.sign(st, e, prov | {k.at})

    def x_LM(self, k: Ins, st: State) -> None:
        p = self.ea(st, k.b2, k.d2)
        i, at = k.r1, 0
        if p and p[0] == "p" and (k.r2 - k.r1) & 15 == 1:
            f = self.field(p, "B", 8)
            if f:
                self.kinds.setdefault(f[1:3] + (8,), set()).add("B")
                st.r[k.r1], st.r[k.r2] = ("hi", f), ("lo", f)
                st.rp[k.r1] = st.rp[k.r2] = frozenset({k.at}) | self.eap(st, k.b2)
                return
        self.used.add(k.at)
        while True:
            q = ("p", p[1], p[2] + at, p[3]) if p and p[0] == "p" else None
            e, prov = self.number(st, q, 4, "B") if q else (None, NONE)
            st.r[i], st.rp[i] = e, prov | {k.at}
            if i == k.r2:
                return
            i, at = (i + 1) & 15, at + 4

    def x_STM(self, k: Ins, st: State) -> None:
        p = self.ea(st, k.b2, k.d2)
        i, at = k.r1, 0
        e = wide(st.r[k.r1], st.r[k.r2]) if (k.r2 - k.r1) & 15 == 1 else None
        if e is not None and p and p[0] == "p" and (st.r[k.r1][0] in ("hi", "high") or self.area(p)):
            self.write(st, k, p, binary(e, 8), st.rp[k.r1] | st.rp[k.r2] | self.eap(st, k.b2))
            return
        while True:
            q = ("p", p[1], p[2] + at, p[3]) if p and p[0] == "p" else None
            e = st.r[i]
            if e is not None and e[0] in PARTS[2:]:
                e = None
            self.write(st, k, q, binary(e, 4) if e else [None] * 4, st.rp[i])
            if i == k.r2:
                return
            i, at = (i + 1) & 15, at + 4

    x_AR, x_ALR, x_SR, x_SLR = rr(add), rr(add), rr(sub), rr(sub)
    x_A, x_AL, x_AH, x_S, x_SL, x_SH, x_MH = rx(add, 4), rx(add, 4), rx(add, 2), rx(sub, 4), rx(sub, 4), rx(sub, 2), rx(mul, 2)

    def carry(self, k: Ins, st: State, a: Expr | None, b: Expr | None, prov: frozenset[int]) -> bool:
        """Sums and differences of 64 bits, one half after the other: AR/ALR or SR/SLR, then the carry."""
        g = st.r[k.r1 - 1]
        f = plus if k.op == "ALR" else minus
        if a is None or b is None or g is None:
            return False
        s = self.ops(self.next, (("BC",), ("A", "AH") if f is plus else ("S", "SH")))
        if not s or s[1].r1 != k.r1 - 1 or self.f.targets.get(s[0].at) != s[1].at + 4:
            return False
        end = s[1].at + 4
        if g[0] in ("h+", "h-"):
            x, y = wide(g[1], a), wide(g[2], b)
        else:  # the second number has 32 bits: its sign is taken care of afterwards
            x, y = wide(g, a), b if b[0] not in PARTS else None
            s = self.ops(end, (("LTR",), ("BC",), ("S", "SH")))
            if s and s[0].r1 == k.r2 and self.f.targets.get(s[1].at) == s[2].at + 4:
                end = s[2].at + 4
            elif g != num(0):  # two numbers without a sign
                return False
        if x is None or y is None:
            return False
        self.both(st, k.r1 - 1, f(x, y), prov | st.rp[k.r1 - 1] | {k.at})
        self.swallow(self.next, end)
        self.jumped = end
        return True

    def both(self, st: State, r: int, e: Expr, prov: frozenset[int]) -> None:
        st.r[r], st.r[r + 1] = ("hi", e), ("lo", e)
        st.rp[r] = st.rp[r + 1] = prov
        self.used |= prov

    def pair(self, st: State, r: int, e: Expr | None, prov: frozenset[int], k: Ins) -> None:
        """a number of 64 bits in two registers"""
        st.r[r], st.r[r + 1] = ("high", e) if e is not None else None, e
        st.rp[r] = st.rp[r + 1] = prov | {k.at}

    def multiply(self, k: Ins, st: State, b: Expr | None, prov: frozenset[int]) -> None:
        a = st.r[k.r1 + 1]
        self.pair(st, k.r1, mul(a, b) if a is not None and b is not None else None, prov | st.rp[k.r1 + 1], k)

    def x_MR(self, k: Ins, st: State) -> None:
        self.multiply(k, st, st.r[k.r2], st.rp[k.r2])

    def x_M(self, k: Ins, st: State) -> None:
        b, prov = self.arg(st, k, 4)
        self.multiply(k, st, b, prov)

    def divide(self, k: Ins, st: State, b: Expr | None, prov: frozenset[int]) -> None:
        h, a = st.r[k.r1], st.r[k.r1 + 1]
        prov = prov | st.rp[k.r1 + 1] | (st.rp[k.r1] if h is not None and h[0] in ("high", "hi") else NONE)
        a = wide(h, a)
        if b is None or a is not None and a[0] in ("p", "cell"):
            a = None
        q, m = (over(a, b), rest(a, b)) if a is not None and b != num(0) else (None, None)
        st.r[k.r1], st.r[k.r1 + 1] = m, q
        st.rp[k.r1] = st.rp[k.r1 + 1] = prov | {k.at}

    def x_DR(self, k: Ins, st: State) -> None:
        self.divide(k, st, st.r[k.r2], st.rp[k.r2])

    def x_D(self, k: Ins, st: State) -> None:
        b, prov = self.arg(st, k, 4)
        self.divide(k, st, b, prov)

    def x_SRDA(self, k: Ins, st: State) -> None:
        if k.d2 == 0 and not k.b2:  # asks for the sign of a number of 64 bits
            e = wide(st.r[k.r1], st.r[k.r1 + 1])
            prov = st.rp[k.r1] | st.rp[k.r1 + 1] | {k.at}
            s = self.ops(self.next, (("BC",), ("LCR",), ("LCR",), ("BC",), ("BCTR",)))
            if e is not None and s and s[1].r1 == k.r1 and self.f.targets.get(s[0].at) == self.f.targets.get(s[3].at) == s[4].at + 2:
                self.both(st, k.r1, ("abs", e), prov)
                self.swallow(self.next, s[4].at + 2)
                self.jumped = s[4].at + 2
                return
            self.sign(st, e, prov)
            self.used.add(k.at)
        elif k.d2 == 32 and not k.b2:
            self.pair(st, k.r1, st.r[k.r1], st.rp[k.r1], k)
        else:
            self.unknown(k, "shift not followed")
            st.r[k.r1] = st.r[k.r1 + 1] = None

    x_SRDL = x_SRDA

    def x_SLDA(self, k: Ins, st: State) -> None:
        if k.d2 == 0 and not k.b2:
            self.x_SRDA(k, st)
            return
        self.unknown(k, "shift not followed")
        st.r[k.r1] = st.r[k.r1 + 1] = None

    x_SLDL = x_SLDA

    def x_SLL(self, k: Ins, st: State) -> None:
        e = st.r[k.r1]
        self.set(st, k.r1, times(e, num(1 << k.d2)) if e is not None and not k.b2 and e[0] not in ("p", "cell") else None, st.rp[k.r1], k)

    x_SLA = x_SLL

    def x_SRL(self, k: Ins, st: State) -> None:
        e = st.r[k.r1]
        if k.op == "SRA" and k.d2 == 31 and not k.b2 and e is not None and e[0] not in PARTS:  # the upper half of the number as 64 bits
            self.set(st, k.r1, ("high", e), st.rp[k.r1], k)
            return
        self.set(st, k.r1, over(e, num(1 << k.d2)) if e is not None and not k.b2 and e[0] not in ("p", "cell") else None, st.rp[k.r1], k)

    x_SRA = x_SRL

    def x_LCR(self, k: Any, st: Any) -> None:
        e = st.r[k.r2]
        e = neg(e) if e is not None and e[0] not in ("p", "cell") else None
        self.set(st, k.r1, e, st.rp[k.r2], k)
        self.sign(st, e, st.rp[k.r2] | {k.at})

    def x_LPR(self, k: Ins, st: State) -> None:
        e = st.r[k.r2]
        e = ("abs", e) if e is not None and e[0] not in ("p", "cell") else None
        self.set(st, k.r1, e, st.rp[k.r2], k)
        self.sign(st, e, st.rp[k.r2] | {k.at})

    def x_LNR(self, k: Any, st: Any) -> None:
        e = st.r[k.r2]
        e = neg(("abs", e)) if e is not None and e[0] not in ("p", "cell") else None
        self.set(st, k.r1, e, st.rp[k.r2], k)

    def x_N(self, k: Any, st: Any) -> None:
        b, prov = self.arg(st, k, 4)
        a = st.r[k.r1]
        e = a if b in (num(0xFFFF), num(0x7FFFFFFF)) else None
        self.set(st, k.r1, e, st.rp[k.r1] | prov, k)
        st.cc = None

    def x_O(self, k: Ins, st: State) -> None:
        b, prov = self.arg(st, k, 4)
        a = st.r[k.r1]
        e = ("pad", a, b[1] >> 24 & 255) if a is not None and b and isnum(b) and not b[1] & 0xFFFFFF else None
        self.set(st, k.r1, e, st.rp[k.r1] | prov, k)
        st.cc = None

    def x_X(self, k: Ins, st: State) -> None:
        self.set(st, k.r1, None, st.rp[k.r1], k)
        st.cc = None

    def x_BCTR(self, k: Ins, st: State) -> None:
        e = st.r[k.r1]
        if k.r2:
            self.unknown(k, "loop by register")
        self.set(st, k.r1, move(e, num(-1)) if e and e[0] == "p" else minus(e, num(1)) if e is not None and e[0] != "cell" else None, st.rp[k.r1], k)

    # stores of registers
    def store(self, k: Ins, st: State, n: int) -> None:
        p = self.ea(st, k.b2, k.d2, k.x or 0)
        e = st.r[k.r1]
        a = self.items[-1] if self.items else None
        if (
            e is not None
            and e[0] == "high"
            and n == 4
            and p
            and p[0] == "p"
            and a
            and a.kind == "store"
            and a.how == "ST"
            and (a.area, a.off, a.idx, len(a.cells)) == (self.area(p) or (0, 0))[:1] + ((self.area(p) or (0, 0))[1] + 4, p[3], 4)
            and a.cells == binary(e[1], 4)
        ):
            self.items.pop()  # ST low; SRA 31; ST high: one number of 64 bits
            self.write(st, k, p, binary(e[1], 8), a.prov | st.rp[k.r1])
            return
        if e is not None and e[0] == "lo" and n <= 4:
            e = e[1]
        if e is not None and e[0] in PARTS[2:]:
            e = None
        self.write(
            st,
            k,
            p,
            binary(e, n, 4 if e[0] in ("p", "cell", "slot", "ext") else None) if e is not None else [None] * n,
            st.rp[k.r1] | self.eap(st, k.b2, k.x or 0),
        )
        if p and p[0] == "p" and p[1] == "TGT" and p[2] in self.p.record:  # the register leads to the new record
            st.r[k.r1] = ("p", ("B", p[2]), 0, ()) if p[2] not in self.p.cells else st.r[k.r1]
            self.used.add(k.at)
        elif p and p[0] == "p" and p[1] == "TGT" and p[2] in self.p.linkage:
            w = st.r[k.r1]
            to = ("p", ("L", self.p.linkage[p[2]]), 0, ())
            if self.begin <= k.at < self.end and w != to:
                self.items.append(Item("address", k.at, {k.at} | st.rp[k.r1], to=to, value=w, block=self.block))
                self.take(self.items[-1].prov)
            if w is None or w[0] != "p" or w[1][0] == "ARG":
                st.r[k.r1] = to
                for i in range(4):  # from here on the cell leads to this item
                    st.m.pop(("TGT", p[2] + i), None)

    def x_ST(self, k: Ins, st: State) -> None:
        self.store(k, st, 4)

    def x_STH(self, k: Ins, st: State) -> None:
        self.store(k, st, 2)

    def x_STC(self, k: Any, st: Any) -> None:
        self.store(k, st, 1)

    def x_STCM(self, k: Any, st: Any) -> None:
        n = {15: 4, 7: 3, 3: 2, 1: 1}.get(k.r2)
        if n:
            self.store(k, st, n)
        else:
            self.unknown(k, "stores bytes that are not the last ones")

    # packed numbers
    def x_CVD(self, k: Ins, st: State) -> None:
        e = st.r[k.r1]
        p = self.ea(st, k.b2, k.d2, k.x)
        if e is not None and e[0] in PARTS:
            e = None
        self.write(st, k, p, packed(e, 8) if e is not None else [None] * 8, st.rp[k.r1])

    def x_CVB(self, k: Ins, st: State) -> None:
        e, prov = self.arg(st, k, 8, "P")
        self.set(st, k.r1, e, prov, k)

    def two(self, k: Ins, st: State) -> tuple[Any, ...]:
        a, b = self.ea(st, k.b1, k.d1), self.ea(st, k.b2, k.d2)
        return a, b, self.eap(st, k.b1) | self.eap(st, k.b2)

    def x_PACK(self, k: Ins, st: State) -> None:
        a, b, prov = self.two(k, st)
        e, q = self.number(st, b, k.l2, "Z")
        self.write(st, k, a, packed(e, k.l1) if e is not None else [None] * k.l1, prov | q)

    def x_UNPK(self, k: Ins, st: State) -> None:
        a, b, prov = self.two(k, st)
        e, q = self.number(st, b, k.l2, "P", True)
        if e == num(0) and self.again(k, a, [(15, 0)] * k.l1, prov | q):
            return
        self.write(st, k, a, zoned(e, k.l1) if e is not None else [None] * k.l1, prov | q)
        if a and b and a[0] == b[0] == "p" and self.area(a) and self.items[-1].at == k.at:
            self.items[-1].source = b[1], b[2], b[2] + k.l2
            self.items[-1].work = [o for o in prov | q if o >= self.block and self.f.ins[o].op not in ("L", "LH", "LA", "LR")]

    def x_ZAP(self, k: Ins, st: State) -> None:
        a, b, prov = self.two(k, st)
        e, q = self.number(st, b, k.l2, "P")
        if e == num(0) and self.wide_packed(k, st, a, prov):
            return
        if a == b and self.area(a) if a else False:  # cuts the high half byte of the result just stored
            self.last_store(k, a, k.l1)
            return
        self.write(st, k, a, packed(e, k.l1) if e is not None else [None] * k.l1, prov | q)
        self.sign(st, e, prov | q | {k.at})

    def wide_packed(self, k: Ins, st: State, a: Expr, prov: frozenset[Any]) -> bool:
        """a binary number of 64 bits becomes a packed one: high half times 2 ** 32 plus low half, each without its sign"""
        s = self.ops(
            self.next, (("LTR",), ("BC",), ("BC",), ("AP",), ("X",), ("CVD",), ("AP",), ("MP",), ("LTR",), ("BC",), ("BC",), ("AP",), ("X",), ("CVD",), ("AP",))
        )
        if not s or s[8].r1 != s[0].r1 + 1:
            return False
        r = s[0].r1
        e = wide(st.r[r], st.r[r + 1])
        if e is None:
            return False
        self.write(st, k, a, packed(e, k.l1), prov | st.rp[r] | st.rp[r + 1])
        end = s[-1].at + 6
        self.swallow(self.next, end)
        self.jumped = end
        return True

    def unsigned(self, st: State, a: Expr) -> None:
        """the sign goes back on a number that was made positive before it was converted"""
        for (area, o), c in list(st.m.items()):
            if area == a[1] and a[2] - 16 < o <= a[2] and c is not None:
                st.m[area, o] = tuple((h[0], h[1][1]) + h[2:] if isinstance(h, tuple) and h[0] in "dg" and h[1][0] == "abs" else h for h in c)

    def last_store(self, k: Ins, a: Expr, n: int) -> Item | None:
        w = self.area(a)
        for it in reversed(self.items[-3:]):
            if it.kind == "store" and it.area == w[0] and it.off <= w[1] and w[1] + n <= it.off + len(it.cells) and it.idx == a[3]:
                it.prov.add(k.at)
                self.used.add(k.at)
                return it
        return None

    def arith(f: Any) -> Any:
        def x(self: Any, k: Ins, st: State) -> None:
            a, b, prov = self.two(k, st)
            e, q = self.number(st, a, k.l1, "P")
            g, q2 = self.number(st, b, k.l2, "P")
            res = f(e, g) if e is not None and g is not None else None
            prov = prov | q | q2
            self.write(st, k, a, packed(res, k.l1) if res is not None else [None] * k.l1, prov)
            self.sign(st, res, prov | {k.at})

        return x

    x_AP, x_SP, x_MP = arith(plus), arith(minus), arith(times)

    def x_DP(self, k: Ins, st: State) -> None:
        a, b, prov = self.two(k, st)
        e, q = self.number(st, a, k.l1, "P")
        g, q2 = self.number(st, b, k.l2, "P")
        prov = prov | q | q2
        if e is None or g is None or g == num(0):
            self.write(st, k, a, [None] * k.l1, prov)
            return
        self.write(st, k, a, packed(over(e, g), k.l1 - k.l2) + packed(rest(e, g), k.l2), prov)

    def x_CP(self, k: Ins, st: State) -> None:
        a, b, prov = self.two(k, st)
        e, q = self.number(st, a, k.l1, "P")
        g, q2 = self.number(st, b, k.l2, "P")
        st.cc, st.cp = ("cmp", e, g) if e is not None and g is not None else None, prov | q | q2 | {k.at}

    def x_SRP(self, k: Ins, st: State) -> None:
        a = self.ea(st, k.b1, k.d1)
        e, prov = self.number(st, a, k.l1, "P")
        n = (k.d2 & 63) - (64 if k.d2 & 32 else 0)
        if k.b2 or e is None or n < 0 and k.i not in (0, 5):
            e = None
        elif n < 0 and k.i == 5:
            e = ("rnd", e, n) if not isnum(e) else None
        else:
            e = shift(e, n)
        q: Any = self.items[-1] if self.items else None
        w: Any = self.area(a) if a and a[0] == "p" else None
        if (
            n > 0
            and not k.b2
            and w
            and q
            and q.kind == "store"
            and q.how == "ZAP"
            and q.block == self.block
            and (q.area, q.idx) == (w[0], a[3])
            and q.off < w[1]
            and q.off + len(q.cells) == w[1] + k.l1
        ):
            whole = read_packed(q.cells)  # ZAP to the whole field, then the shift in its last bytes, which hold all digits
            if whole is not None and digits(whole) + n < 2 * k.l1:
                q.cells = packed(shift(whole, n), len(q.cells))
                q.prov |= {k.at}
                self.used.add(k.at)
                self.sign(st, shift(whole, n), q.prov)
                return
        if e != num(0) or not self.again(k, a, packed(e, k.l1), prov | self.eap(st, k.b1)):
            self.write(st, k, a, packed(e, k.l1) if e is not None else [None] * k.l1, prov | self.eap(st, k.b1))
        self.sign(st, e, prov | {k.at})

    def x_MVO(self, k: Ins, st: State) -> None:
        a, b, prov = self.two(k, st)
        s, q = self.read(st, b, k.l2)
        t, q2 = self.read(st, a, k.l1)
        row = [h for c in s for h in c or (None, None)] + [t[-1][1] if t[-1] is not None else None]
        row = ([0] * (2 * k.l1 - len(row)) + row)[-2 * k.l1 :]
        self.write(st, k, a, list(zip(row[::2], row[1::2], strict=False)), prov | q | q2)

    # bytes
    def x_MVC(self, k: Ins, st: State) -> None:
        a, b, prov = self.two(k, st)
        n = k.l1
        if a and b and a[0] == b[0] == "p" and a[1] == b[1] and a[3] == b[3] and b[2] < a[2] < b[2] + n and self.area(a):
            c, q = self.read_new(st, b, a[2] - b[2])  # every byte from the one before it: fills
            if c:
                c = [c[i % len(c)] for i in range(n)]
                self.write(st, k, a, c, prov | q, "fill")
                return
        if a and a[0] == "p" and a[1] == "DSA" and a[2] in self.cells and n == 4 or b and b[0] == "p" and b[1] == "DSA" and b[2] in self.cells and n == 4:
            c, q = self.read(st, b, n)  # save and restore of the way back out of a PERFORM
            self.write(st, k, a, c, NONE)
            self.used.add(k.at)
            return
        c, q = self.read(st, b, n)
        self.write(st, k, a, c, prov | q)

    def read_new(self, st: State, b: Expr, n: int) -> Any:
        """bytes that a statement has just stored"""
        w = self.area(b)
        for it in reversed(self.items[-4:]):
            if it.kind == "store" and it.area == w[0] and it.idx == b[3] and it.off <= w[1] and w[1] + n <= it.off + len(it.cells):
                return it.cells[w[1] - it.off : w[1] - it.off + n], frozenset(it.prov)
        return None, NONE

    def half(self, k: Ins, st: State, which: int) -> None:
        """moves only the numeric or only the zone halves"""
        a, b, prov = self.two(k, st)
        s, q = self.read(st, b, k.l1)
        mine = self.last_store(k, a, k.l1) if a and a[0] == "p" and self.area(a) else None
        if mine:
            i0 = self.area(a)[1] - mine.off
            t, q2 = mine.cells[i0 : i0 + k.l1], NONE
        else:
            t, q2 = self.read(st, a, k.l1)
        c = [None if x is None or y is None else (x[0], y[1]) if which else (y[0], x[1]) for x, y in zip(t, s, strict=False)]
        if mine:
            mine.cells[i0 : i0 + k.l1] = c
            mine.prov |= prov | q
            self.take(prov | q)
        else:
            self.write(st, k, a, c, prov | q | q2)

    def x_MVN(self, k: Ins, st: State) -> None:
        self.half(k, st, 1)

    def x_MVZ(self, k: Ins, st: State) -> None:
        self.half(k, st, 0)

    def x_MVI(self, k: Ins, st: State) -> None:
        self.write(st, k, self.ea(st, k.b1, k.d1), [(k.i >> 4, k.i & 15)], self.eap(st, k.b1))

    def bitwise(self, k: Ins, st: State, f: Callable[..., Any]) -> None:
        a = self.ea(st, k.b1, k.d1)
        prov = self.eap(st, k.b1)
        if a is None or a[0] != "p":
            self.unknown(k, "where it stores is not known")
            return
        mine = self.last_store(k, a, 1) if self.area(a) else None
        if mine:
            i = self.area(a)[1] - mine.off
            c, q = mine.cells[i], NONE
        else:
            (c,), q = self.read(st, a, 1)
        new = None if c is None else (f(c[0], k.i >> 4), f(c[1], k.i & 15))
        if new == (None, None):
            new = None
        if mine:
            mine.cells[i] = new
            mine.prov |= prov
            self.take(prov)
        else:
            self.write(st, k, a, [new], prov | q)
        st.cc = None

    def x_OI(self, k: Ins, st: State) -> None:
        def f(h: Expr | int, i: int) -> Any:
            if i == 0:
                return h
            if i == 15:
                return 15
            if isinstance(h, int):
                return h | i
            if h is None:
                return None
            if i == 8 and h[0] == "w" and h[2] == 0:
                return ("W",) + h[1:]  # last address of a list
            if i == 1 and h[0] == "g":
                return h  # minus, where the high part of the number was negative
            return None

        self.bitwise(k, st, f)

    def x_NI(self, k: Ins, st: State) -> None:
        self.bitwise(
            k, st, lambda h, i: h if i == 15 or i == 12 and isinstance(h, tuple) and h[0] == "g" else 0 if i == 0 else h & i if isinstance(h, int) else None
        )

    def x_XI(self, k: Any, st: Any) -> None:
        self.bitwise(k, st, lambda h, i: h if i == 0 else h ^ i if isinstance(h, int) else None)

    def x_XC(self, k: Ins, st: State) -> None:
        a, b, prov = self.two(k, st)
        self.write(st, k, a, [(0, 0)] * k.l1 if a == b and a else [None] * k.l1, prov)
        st.cc = None

    def x_OC(self, k: Any, st: Any) -> None:
        a, _b, prov = self.two(k, st)
        self.unknown(k, "bit operation")
        self.write(st, k, a, [None] * k.l1, prov)
        st.cc = None

    x_NC = x_OC

    def x_TR(self, k: Ins, st: State) -> None:
        a, b, prov = self.two(k, st)
        table: Any = self.t[b[2] : b[2] + 256] if b and b[0] == "p" and b[1] == "M" else None
        f = self.field(a, "X", k.l1) if a and a[0] == "p" and table is not None else None
        if f:  # changes a field where it stands
            row = [(i, x) for i, x in enumerate(table) if i != x]
            self.items.append(
                Item(
                    "inspect", k.at, prov | {k.at}, args=[f], parts=[("CONVERTING",) + tuple(("s", bytes(r[i] for r in row)) for i in (0, 1))], block=self.block
                )
            )
            self.take(prov | {k.at})
            self.changed(st, f)
            return
        c, q = self.read(st, a, k.l1) if a and a[0] == "p" else ([None], NONE)
        e, _kind = content(c)
        if table is not None and is_upper(table) and e is None:
            return  # folds the name of a program that is called
        if e is None or table is None:
            self.write(st, k, a, [None] * k.l1, prov | q)
            return
        if e[0] == "s":
            e = ("s", bytes(table[x] for x in e[1]))
        elif is_upper(table):
            e = ("fn", "UPPER-CASE", (e,))
        else:
            e = ("tr", e, table)
        self.write(st, k, a, string(e, k.l1), prov | q)

    def x_ED(self, k: Ins, st: State, float_: tuple[bytes, int] | None = None) -> None:
        a, b, prov = self.two(k, st)
        w, last = self.area(a) if a and a[0] == "p" else None, self.items[-1] if self.items else None
        if w and last and last.kind == "store" and (last.area, last.off, last.idx, len(last.cells)) == (*w, a[3], k.l1):
            pat, q = last.cells, last.prov  # the picture was put into the field itself
            self.items.pop()
        else:
            pat, q = self.read(st, a, k.l1) if a and a[0] == "p" else ([None], NONE)
        pat, _kind = content(pat)
        if pat is None or pat[0] != "s" or b is None or b[0] != "p":
            self.write(st, k, a, [None] * k.l1, prov | q)
            return
        n = sum(x in (0x20, 0x21) for x in pat[1])
        size = (n + 2) // 2
        e, q2 = self.number(st, b, size, "P")
        prov = prov | q | q2
        s = self.ops(self.next, (("TM",), ("BC",), ("MVI",)))
        i = pat[1].find(0x21)
        if s and i > 0 and (s[0].i, s[1].r1, s[2].i, self.f.targets.get(s[1].at)) == (0xF0, 1, pat[1][0], s[2].at + 4):
            here = [("p", a[1], a[2] + i + n, a[3]) for n in (0, 1)]
            if [self.ea(st, x.b1, x.d1) for x in (s[0], s[2])] == here:  # no comma where no digit stands in front of it
                self.swallow(self.next, s[2].at + 4)
                prov |= {x.at for x in s}
                self.jumped = s[2].at + 4
        x: Any = ("edit", e, pat[1], k.l1)
        if float_ and e is not None:
            self.swallow(self.next, float_[1])
            prov |= {o for o in self.f.order if k.at < o < float_[1]}
            self.jumped = float_[1]
            x += float_[:1]
        self.write(st, k, a, string(x, k.l1) if e is not None else [None] * k.l1, prov)
        self.sign(st, e, prov | {k.at})

    def x_EDMK(self, k: Ins, st: State) -> None:
        """as ED, then the sign or the currency sign in front of the first digit: BCTR 1,0; MVI 0(1),..., with a branch by the sign of the number"""
        self.x_ED(k, st, self.floating(self.next))
        st.r[1] = None

    def floating(self, at: int) -> tuple[bytes, int] | None:
        """(what stands in front of the first digit of zero, of a number below and of one above zero; where the next statement goes on)"""
        sign, ends = b"", set()
        for cc in range(3):
            o, off, put = at, 0, 0x40
            for _ in range(10):
                k = self.f.ins.get(o)
                to = self.f.targets.get(o)
                if k is not None and k.op == "BCTR" and (k.r1, k.r2) == (1, 0):
                    off -= 1
                elif k is not None and k.op == "MVI" and k.b1 == 1 and off + k.d1 == -1:
                    put = k.i
                elif k is not None and k.op == "BC" and isinstance(to, int) and o < to <= at + 32:
                    o = to if k.r1 >> 3 - cc & 1 else o + 4
                    continue
                elif k is None or k.op != "L" or k.b2 != 12:
                    break
                o += k.size
            sign += bytes([put])
            ends.add(o)
        return (sign, ends.pop()) if len(ends) == 1 and sign != b"\x40" * 3 else None

    # comparisons
    def drop(self, err: Any) -> bool:
        """leaves out the code from err on up to where the statement goes on; the instruction in front of it jumps there"""
        i = bisect.bisect_left(self.f.order, err) - 1 if isinstance(err, int) else 0
        k = self.f.ins[self.f.order[i]]
        join = self.f.targets.get(k.at)
        if k.op != "BC" or k.r1 != 15 or not isinstance(join, int) or not k.at < err < join:
            return False
        self.swallow(err, join)
        return True

    def failed(self, k: Ins, x: list[Any], y: list[Any]) -> bool:
        """the code for the case that a callable service has failed"""
        s = self.ops(self.next, (("BC",),))
        if not s or s[0].r1 != 7 or any(c != (0, 0) for c in y):
            return False
        if any(c is None or not isinstance(c[0], tuple) or c[0][0] != "r" or c[0][1][0] != "fn" or not c[0][1][1].startswith("service") for c in x):
            return False
        if not self.drop(self.f.targets.get(s[0].at)):
            return False
        self.used |= {k.at, s[0].at}
        self.jumped = s[0].at + 4
        return True

    def x_CLC(self, k: Ins, st: State) -> None:
        a, b, prov = self.two(k, st)
        x, q = self.read(st, a, k.l1)
        y, q2 = self.read(st, b, k.l1)
        if k.l1 in (4, 8, 12) and self.failed(k, x, y):
            return
        e, ke = content(x)
        g, kg = content(y)
        for w, c, z in ((e, y, 0), (g, x, 1)):  # a number against digits
            if (ke, kg)[z] in "ZPB" and w is not None and (kg, ke)[z] == "X":
                n = v.read_zoned(c) if (ke, kg)[z] == "Z" else v.read_packed(c) if (ke, kg)[z] == "P" else v.read_binary(c)
                if n is not None and isnum(n):
                    e, g = (e, n) if z == 0 else (n, g)
        st.cc, st.cp = ("cmp", e, g) if e is not None and g is not None else None, prov | q | q2 | {k.at}

    def x_CLI(self, k: Ins, st: State) -> None:
        a = self.ea(st, k.b1, k.d1)
        c, q = self.read(st, a, 1)
        e, _kind = content(c)
        st.cc, st.cp = ("cmp", e, ("s", bytes([k.i]))) if e is not None else None, self.eap(st, k.b1) | q | {k.at}

    def x_TM(self, k: Ins, st: State) -> None:
        a = self.ea(st, k.b1, k.d1)
        c, q = self.read(st, a, 1)
        e, _kind = content(c)
        st.cc, st.cp = ("tm", e, k.i) if e is not None else None, self.eap(st, k.b1) | q | {k.at}

    def compare(self, st: State, a: Expr | None, b: Expr | None, prov: frozenset[int], k: Ins) -> None:
        bad = ("p", "cell", "high", "hi", "lo", "pad", "slot")
        st.cc = ("cmp", a, b) if a is not None and b is not None and a[0] not in bad and b[0] not in bad else None
        st.cp = prov | {k.at}

    def x_CR(self, k: Ins, st: State) -> None:
        self.compare(st, st.r[k.r1], st.r[k.r2], st.rp[k.r1] | st.rp[k.r2], k)

    x_CLR = x_CR

    def x_C(self, k: Ins, st: State) -> None:
        b, prov = self.arg(st, k, 4)
        self.compare(st, st.r[k.r1], b, st.rp[k.r1] | prov, k)

    x_CL = x_C

    def x_CH(self, k: Ins, st: State) -> None:
        b, prov = self.arg(st, k, 2)
        self.compare(st, st.r[k.r1], b, st.rp[k.r1] | prov, k)

    def x_TRT(self, k: Ins, st: State) -> None:
        a, b, prov = self.two(k, st)
        c, q = self.read(st, a, k.l1)
        e, _kind = content(c)
        table: Any = self.t[b[2] : b[2] + 256] if b and b[0] == "p" and b[1] == "M" else None
        st.cc, st.cp = ("class", e, class_of(table)) if e is not None and table else None, prov | q | {k.at}
        st.r[1] = st.r[2] = None
        s = self.ops(self.next, (("LR",), ("BC",), ("N",), ("BC",)))
        if s and st.cc and s[0].r2 == 2 and s[1].r1 == 13 and s[2].r1 == s[0].r1:  # a packed number: digits first, then what the last byte says of the sign
            no, signs, last = self.f.targets.get(s[1].at), self.arg(st, s[2], 4)[0], self.f.targets.get(s[3].at) if s[3].r1 == 7 else s[3].at + 4
            digits = all((table[x] == 0) == (x >> 4 < 10 and x & 15 < 10) and (x & 15 < 10 or x >> 4 > 9 or table[x] == table[x & 15]) for x in range(256))
            if digits and no == last and signs is not None and isnum(signs) and s[3].r1 in (7, 8):
                good = {x for x in range(10, 16) if not table[x] & signs[1]}
                st.cc = "class", field_as(e, "P"), "NUMERIC" if good and good <= {12, 13, 15} else None
                self.swallow(self.next, s[3].at)
                st.cp |= {x.at for x in s[:3]}
                self.jumped = s[3].at

    def x_MVCL(self, k: Ins, st: State) -> None:
        to, n, fr, m = st.r[k.r1], st.r[k.r1 + 1], st.r[k.r2], st.r[k.r2 + 1]
        prov = st.rp[k.r1] | st.rp[k.r1 + 1] | st.rp[k.r2] | st.rp[k.r2 + 1]
        pad = 0
        if m is not None and m[0] == "pad":
            m, pad = m[1], m[2]
        elif m is not None and isnum(m):
            m, pad = num(m[1] & 0xFFFFFF), m[1] >> 24 & 255
        for r in (k.r1, k.r1 + 1, k.r2, k.r2 + 1):
            st.r[r] = None
        if to is None or to[0] != "p" or n is None or m is None:
            self.unknown(k, "long move with unknown operands")
            return
        w = self.area(to)
        if w is None:
            self.unknown(k, "long move into work storage")
            return
        size = n[1] if isnum(n) else 0
        self.forget(st, w[0], w[1], size, to[3])
        src = None
        if m != num(0):
            src = self.field(fr, "X", m[1] if isnum(m) else 0) if fr and fr[0] == "p" else None
            if src is None and fr and fr[0] == "p" and fr[1] == "M" and isnum(m):
                src = ("s", self.t[fr[2] : fr[2] + m[1]])
            if src is None:
                self.unknown(k, "long move from an unknown place")
        self.items.append(Item("long", k.at, prov | {k.at}, area=w[0], off=w[1], idx=to[3], n=n, src=src, m=m, pad=pad, block=self.block))
        self.take(prov | {k.at})
        s = self.ops(self.next, (("BC",),))
        end = self.f.targets.get(s[0].at) if s and s[0].r1 == 14 else None
        if isinstance(end, int) and end > self.next:  # when both overlap the runtime moves
            self.swallow(self.next, end)
            self.jumped = end

    def x_CLCL(self, k: Ins, st: State) -> None:
        a, n, b, m = st.r[k.r1], st.r[k.r1 + 1], st.r[k.r2], st.r[k.r2 + 1]
        prov = st.rp[k.r1] | st.rp[k.r1 + 1] | st.rp[k.r2] | st.rp[k.r2 + 1] | {k.at}
        pad = 0
        if m is not None and m[0] == "pad":
            m, pad = m[1], m[2]
        elif m is not None and isnum(m):
            m, pad = num(m[1] & 0xFFFFFF), m[1] >> 24 & 255
        for r in (k.r1, k.r1 + 1, k.r2, k.r2 + 1):
            st.r[r] = None
        out: list[Any] = []
        for p, q in ((a, n), (b, m)):
            if q == num(0):
                out.append(("s", bytes([pad])))
                continue
            f = self.field(p, "X", q[1] if q is not None and isnum(q) else 0) if p and p[0] == "p" else None
            if f is None and p and p[0] == "p" and p[1] == "M" and q is not None and isnum(q):
                f = ("s", self.t[p[2] : p[2] + q[1]])
            if f is not None and q is not None and not isnum(q):
                f = f[:4] + (0, f[5] + ((("len", q), 0),))
            out.append(f)
        st.cc, st.cp = ("cmp", out[0], out[1]) if None not in out else None, prov

    def x_EX(self, k: Any, st: Any) -> None:
        p = self.ea(st, k.b2, k.d2, k.x)
        n = st.r[k.r1]
        i = disasm.one(self.p.m, p[2]) if p and p[0] == "p" and p[1] == "M" else None
        prov = st.rp[k.r1] | {k.at}
        if i is None or n is None or i.fmt != "SS1" or n[0] in ("p", "cell"):
            self.unknown(k, "executed instruction not followed")
            return
        size = plus(n, num(1))
        a, b = self.ea(st, i.b1, i.d1), self.ea(st, i.b2, i.d2)
        prov |= self.eap(st, i.b1) | self.eap(st, i.b2)
        if i.op == "MVC" and a and b and a[0] == b[0] == "p" and self.area(a):
            w = self.area(a)
            fill = a[1] == b[1] and a[3] == b[3] and a[2] == b[2] + 1
            src = self.field(b, "X", 0)
            self.forget(st, w[0], w[1], 0, a[3])
            if fill:
                c, q = self.read_new(st, b, 1)
                src, prov = content(c)[0] if c else None, prov | q
            elif src is None and b[1] == "M":
                src = ("s", self.t[b[2] : b[2] + 256])
            self.items.append(
                Item("long", k.at, prov, area=w[0], off=w[1], idx=a[3], n=size, src=src, m=size if not fill else num(0), pad=None, block=self.block, fill=fill)
            )
            self.take(prov)
            return
        if i.op in ("CLC", "TRT") and a and b and a[0] == b[0] == "p":
            f, g = self.field(a, "X", 0), self.field(b, "X", 0)
            if f:
                f = f[:5] + (f[5] + ((("len", size), 0),),)
                if i.op == "TRT":
                    st.cc = ("class", f, class_of(self.t[b[2] : b[2] + 256])) if b[1] == "M" else None
                else:
                    g = g or (("s", self.t[b[2] : b[2] + 256]) if b[1] == "M" else None)
                    st.cc = ("cmp", f, g) if g else None
                st.cp = prov
                return
        self.unknown(k, f"executed {i.op} not followed")

    # branches and calls
    def x_BC(self, k: Ins, st: State) -> None:
        o = k.at
        to = self.f.targets.get(o)
        if k.r1 == 0:
            self.used.add(o)
            return
        r = self.range_of(o)
        if k.r1 == 15:
            self.stop = True
            self.used.add(o)
            if r and r[4]:
                n = len(self.items)
                simple = self.inline(st, to)
                if not simple:
                    st.m = {q: c for q, c in st.m.items() if q[0] != "DSA" or 0x90 <= q[1] < 0xD0}
                if self.begin <= o < self.end and (not simple or len(self.items) > n):  # no routine of the compiler's own does more than compute
                    self.items[n:] = [Item("?", o, {o}, q=True, block=self.block)]
                self.next, self.stop, self.jumped = r[3], False, r[3]
                return
            if isinstance(to, int) and r and not r[0] <= to <= r[1] or not r and self.next in self.returned:
                cell = r[2] if r else self.cell_of[self.next]
                self.items.append(Item("perform", o, {o}, to=to, cell=cell, block=self.block))
                return
            self.items.append(Item("jump", o, {o}, cond=None, to=to, block=self.block))
            if isinstance(to, int):
                self.go(st, to)
            else:
                self.computed(k, st)
            return
        i = self.f.ins.get(self.next)
        if (
            k.r1 == 8
            and i is not None
            and i.op == "OI"
            and i.i == 1
            and to == self.next + 4
            and st.r[i.b1] == ("p", "DSA", 0, ())
            and st.m.get(("DSA", i.d1)) is not None
        ):
            self.unsigned(st, ("p", "DSA", i.d1, ()))  # minus, where the first half of the number was negative
            self.used |= st.cp | {o}
            self.swallow(self.next, to)
            self.jumped = to
            return
        c = condition(k.r1, st.cc)
        it = Item("jump", o, st.cp | {o}, cond=c, to=to, block=self.block)
        self.items.append(it)
        self.take(st.cp | {o})
        if isinstance(to, int):
            self.go(st, to, k.r1)
        self.stop = True
        s = st.copy()
        s.edge = 15 - k.r1
        self.incoming.setdefault(self.next, []).append(s)

    def computed(self, k: Ins, st: State) -> None:
        """GO TO ... DEPENDING ON"""
        it, rows = self.items[-1], self.f.tables.get(k.at)
        it.q = True
        w = next((st.r[i] for i in (k.x, k.b2) if i and st.r[i] is not None and st.r[i][0] != "p"), None)
        if not rows or w is None:
            return
        size = rows[1] - rows[0] if len(rows) > 1 else 8
        c, t = v.linear(w)
        end = rows[-1] + size
        to = []
        for a in rows:
            while a in self.f.ins and self.f.ins[a].op == "L":
                a += 4
            to.append(self.f.targets.get(a))
        if len(t) != 1 or None in to or next(iter(t.values())) != size:
            return
        it.kind, it.on, it.places, it.q = "depending", plus(next(iter(t)), num(c // size + 1)), to, False
        it.prov |= st.rp[k.x or 0] | st.rp[k.b2 or 0]
        self.take(it.prov)
        self.swallow(rows[0], end)
        for q in self.items[-2:-4:-1]:  # too small or too large: goes on behind the table
            if q.kind == "jump" and q.to == end:
                it.prov |= q.prov
                self.items.remove(q)

    def x_BCR(self, k: Ins, st: State) -> None:
        o = k.at
        if not k.r1 or not k.r2:
            self.used.add(o)
            return
        to = self.f.targets.get(o)
        self.stop = k.r1 == 15
        self.used.add(o)
        if isinstance(to, tuple):
            self.items.append(Item("exit", o, {o}, cell=to[1], block=self.block))
        elif isinstance(to, int):
            c = None if k.r1 == 15 else condition(k.r1, st.cc)
            self.items.append(Item("jump", o, st.cp | {o} if k.r1 != 15 else {o}, cond=c, to=to, block=self.block))
            self.go(st, to)
            if k.r1 != 15:
                self.go(st, self.next)
                self.stop = True
        else:
            self.items.append(Item("leave", o, {o}, block=self.block))

    def x_BCT(self, k: Ins, st: State) -> None:
        self.unknown(k, "loop by register")
        to = self.f.targets.get(k.at)
        self.items.append(Item("jump", k.at, {k.at}, cond=("any", "count"), to=to, q=True, block=self.block))
        st.r[k.r1] = None
        self.stop = True
        self.incoming.setdefault(self.next, []).append(st.copy())
        if isinstance(to, int):
            self.go(st, to)

    def x_BALR(self, k: Ins, st: State) -> None:
        o = k.at
        if not k.r2:
            self.set(st, k.r1, ("p", "M", self.next, ()), NONE, k)
            return
        from rosetta.program_reader.enterprise_cobol import runtime

        target = st.r[k.r2]
        self.used.add(o)
        st.cc = None
        runtime.call(self, k, st, target)
        for i in (0, 1, 14, 15, k.r1):
            if st.r[i] is not None and not (i == 15 and st.r[15][0] == "fn") and not (i == 1 and st.r[1][0] == "record"):
                st.r[i] = None
            st.rp[i] = frozenset({o})

    x_BASR = x_BALR


def runtime_place(l: Lift, f: File) -> tuple[Expr, int]:
    from rosetta.program_reader.enterprise_cobol.runtime import status_place

    found: tuple[Expr, int] = status_place(l, f)
    return found


PAIRS = ("M", "MR", "D", "DR", "SRDA", "SRDL", "SLDA", "SLDL", "MVCL", "CLCL")  # even and odd register together
STORED: dict[str, tuple[str, int | None]] = {  # kinds of the two operands of decimal instructions, and which one is only written
    **dict.fromkeys(("AP", "SP", "CP", "MP", "DP", "SRP"), ("PP", None)),
    "ZAP": ("PP", 0),
    "PACK": ("PZ", 0),
    "UNPK": ("ZP", 0),
    "ED": ("XP", None),
    "EDMK": ("XP", None),
    "CVB": ("XP", None),
    "CVD": ("XP", 1),
}
PARTS = ("p", "cell", "high", "hi", "lo", "h+", "h-", "pad")  # not a number of its own


def half_word(e: Expr | None) -> bool:
    return e is not None and (e[0] in ("hi", "high") or e == num(0))


def wide(h: Expr | None, l: Expr | None) -> Expr | None:
    """the number of 64 bits in two registers, or None"""
    if h is None or l is None:
        return None
    if h[0] in ("high", "hi") and (l == h[1] or l == ("lo", h[1])):
        found: Expr | None = h[1]
        return found
    if isnum(h) and isnum(l):
        return num((h[1] << 32) + (l[1] & 0xFFFFFFFF))
    return l if h == num(0) and l[0] not in PARTS else None


def bounds(l: Lift) -> tuple[int, int, int]:
    """(first statement, end of the procedure, start of the way out)"""
    p = l.p
    f: Any = getattr(l, "f", l)
    order = [o for o in f.order if o >= p.main]
    flag = next((f.ins[o].d1 for o in order[:60] if f.ins[o].op == "TM" and f.ins[o].b1 == 9 and f.ins[o].i == 0x40), None)
    flags = [o + 4 for o in order[:200] if f.ins[o].op == "OI" and f.ins[o].b1 == 9 and f.ins[o].d1 == flag and f.ins[o].i == 0x40]
    if flag is None:  # nothing to fill in: only the mark that the program runs
        flags = [o + 4 for o in order[:60] if f.ins[o].op == "OI" and f.ins[o].b1 == 9 and f.ins[o].i == 0x40][:1]
    begin = max(flags, default=p.main)
    count = next((f.ins[o].d2 for o in order[:60] if f.ins[o].op == "ICM" and f.ins[o].b2 == 9), None)
    way = p.end
    for a, b in itertools.pairwise(order):
        if f.ins[a].op == "L" and f.ins[a].b2 == 9 and f.ins[a].d2 == count and f.ins[b].op in ("S", "SH") and a > begin:
            way = a
    end = next((o for o in reversed(order) if begin <= o < way and f.ins[o].op == "TM" and f.ins[o].b1 in (10, 13) and f.ins[o].d1 == 0x84), way)
    return begin, end, way


def is_upper(t: bytes) -> bool:
    return len(t) == 256 and all(t[x] == x for x in range(0x40, 0x81)) and t[0x81:0x8A] in (bytes(range(0xC1, 0xCA)), bytes(range(0x81, 0x8A)))


def class_of(t: bytes) -> Any:
    """what a table for TRT asks"""
    if t is None:
        return None
    ok = [x for x in range(256) if t[x] == 0] if len(t) == 256 else []
    digits = list(range(0xF0, 0xFA))
    up = [0x40] + list(range(0xC1, 0xCA)) + list(range(0xD1, 0xDA)) + list(range(0xE2, 0xEA))
    low = [0x40] + list(range(0x81, 0x8A)) + list(range(0x91, 0x9A)) + list(range(0xA2, 0xAA))
    return (
        "NUMERIC"
        if ok == digits
        else "ALPHABETIC-UPPER"
        if ok == up
        else "ALPHABETIC-LOWER"
        if ok == low
        else "ALPHABETIC"
        if ok == sorted(set(up + low))
        else None
    )


def glue(a: Expr, b: Expr) -> Expr | None:
    """two operands of comparisons as one"""
    if a[0] == "s" and b[0] == "s":
        return ("s", a[1] + b[1])
    if a[0] == b[0] == "f" and a[1] == b[1] and a[5] == b[5] and a[2] + a[4] == b[2]:
        return ("f", a[1], a[2], "X", a[4] + b[4], a[5])
    if b[0] == "s" and (not b[1].strip(b"\x40") or not b[1].strip(b"\x00")):
        return a  # the shorter operand is filled up
    return None


REL = {8: "=", 4: "<", 2: ">", 7: "!=", 6: "!=", 12: "<=", 13: "<=", 10: ">=", 11: ">=", 3: ">", 5: "<", 9: "=", 14: "all"}
NOT = {"=": "!=", "!=": "=", "<": ">=", ">": "<=", "<=": ">", ">=": "<"}


def condition(mask: int, cc: Expr | None) -> Expr:
    """The condition under which a branch with this mask is taken."""
    if cc is None:
        return ("any", "condition not followed")
    if cc[0] == "cmp":
        r = REL.get(mask)
        return ("rel", r, cc[1], cc[2]) if r and r != "all" else ("any", f"mask {mask}")
    if cc[0] == "class":
        if cc[2] is None:
            return ("any", "class not known")
        return ("class", cc[1], cc[2], True) if mask == 8 else ("class", cc[1], cc[2], False) if mask in (7, 6) else ("any", f"mask {mask}")
    if cc[0] == "tm":
        return (
            ("bit", cc[1], cc[2], True)
            if mask in (1,) or mask in (7, 5) and cc[2].bit_count() == 1
            else ("bit", cc[1], cc[2], False)
            if mask in (8, 14, 12)
            else ("any", f"mask {mask}")
        )
    if cc[0] == "test":  # a routine that answers with the condition code
        return ("class", cc[1], cc[2], True) if mask == 8 else ("class", cc[1], cc[2], False) if mask in (7, 6) else ("any", f"mask {mask}")
    return ("any", "condition not followed")


def negate(c: Expr) -> Expr:
    if c[0] == "rel":
        return ("rel", NOT[c[1]], c[2], c[3])
    if c[0] in ("class", "bit"):
        return c[:3] + (not c[3],)
    if c[0] == "and":
        return ("or",) + tuple(negate(x) for x in c[1:])
    if c[0] == "or":
        return ("and",) + tuple(negate(x) for x in c[1:])
    if c[0] == "not":
        found: Expr = c[1]
        return found
    return ("not", c)
