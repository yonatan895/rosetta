# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Calls out of the program: routines of the COBOL runtime by their place in its vector, files, other programs, callable services, CICS.

What a slot does was learned from programs whose source is known; an unknown slot is shown with its parameters and a mark."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from rosetta.program_reader.enterprise_cobol import values as v
from rosetta.program_reader.enterprise_cobol.lift import NONE, Item
from rosetta.program_reader.enterprise_cobol.module import ebc, u16, u32
from rosetta.program_reader.enterprise_cobol.sql import ENTRY, FILL, STUB
from rosetta.program_reader.enterprise_cobol.values import content, num, printable

if TYPE_CHECKING:
    from rosetta.program_reader.enterprise_cobol.disasm import Ins
    from rosetta.program_reader.enterprise_cobol.lift import Lift, State
    from rosetta.program_reader.enterprise_cobol.program import File
    from rosetta.program_reader.enterprise_cobol.values import Expr

VERB = {0x3C: "READ", 0x40: "WRITE", 0x44: "REWRITE", 0x4C: "START", 0x50: "DELETE"}
DEVICE = {2: "CONSOLE", 4: "SYSIN"}


class Bad(Exception):
    pass


def place(l: Lift, st: State, t: bytes, o: int, prov: set[int] | None = None) -> tuple[Expr, int]:
    """(address, bytes taken) of the place that a locator names"""
    if t[o] in (8, 9) and t[o + 1] == 0:
        kind, cell, off, n = t[o], u16(t, o + 2), u16(t, o + 4), 6
    elif t[o] in (0x2D, 0x3D):
        kind, cell, off, n = t[o], u16(t, o + 1), u32(t, o + 3), 7
        if kind == 0x2D and cell == 0x58:  # the address of an element, computed right before, and an offset
            e, q = l.number(st, ("p", "DSA", off, ()), 4, "B")
            if e is None or e[0] != "p":
                raise Bad("address of an element")
            if prov is not None:
                prov |= q
            return ("p", e[1], e[2] + u16(t, o + 7), e[3]), 9
    else:
        raise Bad(f"locator {t[o]:02X}")
    if kind == 9:
        w = l.old(l.f.cell({"mem": getattr(st, "fm", {})}, "TGT", cell))
    elif kind == 8:
        w = l.old(l.f.cell({"mem": {}}, "M", l.p.pgt + cell))
    else:
        w = ("p", "DSA", 0, ()) if cell == 0x58 else None
    if w is None or w[0] != "p":
        raise Bad("base of a locator")
    return ("p", w[1], w[2] + off, w[3]), n


def value(l: Lift, st: State, p: Expr, n: int, kind: str, prov: set[int]) -> Expr:
    """what stands at an address, as an operand of a statement"""
    f = l.field(p, kind, n)
    if f:
        if n:
            l.kinds.setdefault(f[1:3] + (n,), set()).add(kind)
        return f
    c, q = l.read(st, p, n)
    prov |= q
    if kind != "X" and not any(x is None or None in x for x in c):
        e = v.read_packed(c) if kind == "P" else v.read_zoned(c) if kind == "Z" else v.read_binary(c)
    else:
        e, _k = content(c)
    if e is None:
        raise Bad("operand in work storage")
    found: Expr = e
    return found


def element(l: Lift, st: State, t: bytes, o: int, prov: set[int]) -> tuple[Expr, int]:
    """One operand of a parameter block: (expression, bytes taken)."""
    k, flag = t[o], t[o + 1]
    if k == 8:
        if flag & 0x80:
            lp, a = place(l, st, t, o + 4, prov)
            p, b = place(l, st, t, o + 4 + a, prov)
            f = l.field(p, "X", 0)
            if f is None:
                raise Bad("operand of varying length in work storage")
            try:
                size = value(l, st, lp, 4, "B", prov)
            except Bad:
                size = ("any", "length")
            return f[:5] + (f[5] + ((("len", size), 0),),), 4 + a + b
        n = u32(t, o + 4)
        p, b = place(l, st, t, o + 8, prov)
        return value(l, st, p, n, "X", prov), 8 + b
    if k == 0x50:  # as long as a field in front says
        lp, a = place(l, st, t, o + 1, prov)
        p, b = place(l, st, t, o + 1 + a, prov)
        f = l.field(p, "X", 0)
        if f is None:
            raise Bad("operand of varying length in work storage")
        return f[:5] + (f[5] + ((("len", value(l, st, lp, 4, "B", prov)), 0),),), 1 + a + b
    kind = {0x40: "X", 0x80: "Z", 0x20: "P", 0x02: "B", 0x00: "B" if flag else "Z", 0x10: "E", 0x01: "E"}.get(k)
    if kind is None:
        raise Bad(f"operand of type {k:02X}")
    n = flag if k in (0, 2, 0x20) and flag else u16(t, o + 2)  # numbers: bytes, then digits
    p, b = place(l, st, t, o + 4, prov)
    return value(l, st, p, n, kind, prov), 4 + b


def elements(l: Lift, st: State, t: bytes, o: int, prov: set[int]) -> list[Expr]:
    out = []
    while t[o] != 0xFF:
        e, n = element(l, st, t, o, prov)
        out.append(e)
        o += n
        if len(out) > 200:
            raise Bad("block without end")
    return out


def named(l: Lift, st: State, t: bytes, b: int) -> list[Expr]:
    """The fields and constants that the block of an unknown routine names: whatever reads as an operand, for the eye of the reader."""
    out: list[Expr]
    out, o, end = [], b, min(b + 120, len(t) - 16)
    keep, l.kinds = l.kinds, {}
    while o < end and len(out) < 12 and not (out and t[o] == 0xFF):
        try:
            e, n = element(l, st, t, o, set())
        except Bad, IndexError:
            e, n = None, 1
        if e and (e[0] == "f" and 0 < e[4] <= 0x7FFF or e[0] == "s" and e[1] and printable(e[1])):
            out.append(e)
            o += n
        else:
            o += 1
    l.kinds = keep
    return out


def words(l: Lift, st: State, p: Any, prov: set[int], most: int = 60) -> list[Expr]:
    """the addresses of a parameter list"""
    out: list[Expr] = []
    while len(out) < most:
        c, q = l.read(st, p, 4)
        if any(x is None for x in c):
            raise Bad("parameter list")
        h = c[0][0]
        w = v.read_binary(c)
        prov |= q
        out.append(w)
        if isinstance(h, tuple) and h[0] == "W" or isinstance(h, int) and h >= 8 or p[1] == "M" and l.t[p[2]] & 0x80:
            return out
        p = ("p", p[1], p[2] + 4, p[3])
    raise Bad("parameter list without end")


def argument(l: Lift, st: State, w: Expr, prov: set[int]) -> Expr:
    """a parameter: the field itself, or what a copy of it holds"""
    if w is None:
        raise Bad("parameter")
    if w in (num(0), num(-1 << 31)):
        return ("any", "OMITTED")
    if w[0] != "p":
        raise Bad("parameter")
    if w[1] == "TGT" and w[2] in l.p.linkage:
        return ("adr", ("f", f"L{l.p.linkage[w[2]]}", 0, "X", 0, ()))
    f = l.field(w, "X", 0)
    if f:
        return f
    if w[1] == "M":
        return ("at", w[2])
    n = 0  # a copy in work storage: as long as it was filled in one go
    c = []
    while n < 256 and st.m.get((w[1], w[2] + n)) is not None and (n == 0 or st.mp.get((w[1], w[2] + n)) == st.mp.get((w[1], w[2]))):
        c.append(st.m[(w[1], w[2] + n)])
        n += 1
    if not c or any(None in x for x in c):
        return ("any", "work storage")
    prov |= st.mp[(w[1], w[2])]
    e, _k = content(c)
    if e is None:
        return ("any", "work storage")
    return ("copy", e)


def call(l: Lift, k: Ins, st: State, target: Expr | None) -> None:
    o = k.at
    prov = {o}
    a1 = st.r[1]
    block = a1[2] if a1 and a1[0] == "p" and a1[1] == "M" and not a1[3] else None
    t = l.t

    def item(kind: str, **a: Any) -> Item:
        it = Item(kind, o, prov, block=l.block, **a)
        l.items.append(it)
        l.take(it.prov)
        return it

    def odd(why: str, **a: Any) -> Item:
        it = item(
            "call", to=f"runtime routine {why}", args=[], raw=block, named=named(l, st, t, block) if block is not None and 0 <= block < len(t) else [], **a
        )
        it.q = True
        l.lost(st)
        return it

    if target is None:
        odd("at an address not followed")
        return
    try:
        if target[0] == "cell" and isinstance(target[1], tuple) and target[1][0] == "A" and target[1][1] in l.p.control:
            transfer(l, k, st, l.p.control[target[1][1]], target[2], item)
        elif target[0] == "cell" and target[1] == "CAA0":
            pass  # more stack
        elif target[0] == "slot":
            slot(l, k, st, target[1], t, block, prov, item, odd)
        elif target[0] == "ext" or target[0] == "p" and target[1] == "M":
            outside(l, k, st, target, prov, item, odd)
        else:
            odd("at an address not followed")
    except Bad as e:
        odd("{} ({})".format(f"{target[1]:X}" if target[0] == "slot" else "", e))
    except IndexError:
        odd("parameters outside the module")


def slot(l: Lift, k: Ins, st: State, n: int, t: bytes, b: int | None, prov: set[int], item: Callable[..., Any], odd: Callable[..., Any]) -> None:
    a1 = st.r[1]
    if n == 0xF4 and b is not None:
        item("message", number=u16(t, b + 4))
    elif n == 0x2C and b is not None:
        ops = elements(l, st, t, b + 1, prov)
        it = item("display", args=ops, upon="CONSOLE" if t[b] & 2 else "")
        if t[b] not in (1, 2, 3):
            it.q = True
            it.note = f"device {t[b]:02X}"
    elif n == 0 and b is not None:
        e, size = element(l, st, t, b + 1, prov)
        it = item("accept", args=[e], source=DEVICE.get(t[b], ""))
        l.changed(st, e)
        if t[b] not in DEVICE:
            it.q = True
    elif n in (0x1E4, 0x22C, 0x218) and b is not None:
        them: list[Any] = []
        while u16(t, b + 1 + 2 * len(them)) != 0x8000 and len(them) < 255:  # the numbers of its files, and the end
            them.append(next((f for f in l.p.files if f.number == u16(t, b + 1 + 2 * len(them))), None))
        it = item("open" if t[b] & 0x80 else "close", files=[(f, mode(l, st, f) if t[b] & 0x80 else None) for f in them])
        for f in them:
            l.eat_status(it, f)
        it.q = it.q or None in them or not them or it.kind == "open" and None in [how for _f, how in it.files]
    elif n == 0x100:
        if a1 is None or a1[0] != "p":
            raise Bad("dynamic call")
        flag = l.read(st, ("p", a1[1], a1[2], ()), 1)[0][0]
        if flag is None or not isinstance(flag[0], int):
            raise Bad("dynamic call")
        n = 4 if flag[0] & 1 else 3  # with a cell for the address when the name is a constant
        w = [v.read_binary(l.read(st, ("p", a1[1], a1[2] + 4 * i, ()), 4)[0]) for i in range(n)]
        w = [w[0], w[1], w[-1]]
        for i in range(n):
            prov |= l.read(st, ("p", st.r[1][1], st.r[1][2] + 4 * i, ()), 4)[1]
        if None in w or w[1][0] != "p":
            raise Bad("dynamic call")
        c, q = l.read(st, w[1], 8)
        prov |= q
        name, _kind = content(c)
        if name is None:
            raise Bad("name of the program")
        if name[:2] == ("fn", "UPPER-CASE"):  # the runtime wants it so
            name = name[2][0]
        args = []
        if w[2][0] == "p":
            args = [argument(l, st, x, prov) for x in words(l, st, w[2], prov)]
        item("call", to=name, args=args)
        l.handed(st, args)
        st.r[15] = ("fn", "RETURN-CODE", ())
    elif n == 0x8C:  # WRITE ... ADVANCING
        got = [q[0] for q in st.m if q[1] == 0xF8 and isinstance(q[0], tuple) and q[0][1] in l.p.control]
        if len(got) != 1:
            raise Bad("file not followed")
        c = st.m[got[0], 0xF8]
        lines = v.read_binary(l.read(st, ("p", got[0], 0xDC, ()), 4)[0]) if (got[0], 0xDC) in st.m else None
        transfer(l, k, st, l.p.control[got[0][1]], 0x40, item, "PAGE" if c == (0xA, 8) else lines if c == (0xA, 4) and lines else ("any", "?"))
    elif n == 0x1F0 and b is not None:
        sort(l, st, t, b, prov, item, odd)
    elif n == 0x224:
        if a1 and a1[0] == "p" and a1[1] == "DSA":  # its block, with the return code in it
            prov |= {o for i in range(16) for o in st.mp.get(("DSA", a1[2] + i), ()) if o >= l.block}
        item("stop")
    elif n == 0x88 and b is not None:  # a number out of characters whose length varies
        p, q = place(l, st, t, b + 12)
        e = element(l, st, t, b + 12 + q, prov)[0]
        if t[b + 4] != 8 or p[1] != "DSA" or e[0] != "f":
            raise Bad("88")
        size = u32(t, b + 8)
        for i, c in enumerate(v.zoned(e[:3] + ("Z",) + e[4:], size)):
            st.m["DSA", p[2] + i], st.mp["DSA", p[2] + i] = c, frozenset(prov)
        l.used |= prov
    elif n == 0x3C and b is not None:  # a packed number of 16 bytes becomes a binary one of 8
        a, x = place(l, st, t, b + 4)
        c, x = place(l, st, t, b + 4 + x)
        e, q = l.number(st, c, 16, "P")
        if u32(t, b) or a[1] != "DSA" or e is None:
            raise Bad("3C")
        prov |= q
        for i, h in enumerate(v.binary(e, 8)):
            st.m["DSA", a[2] + i], st.mp["DSA", a[2] + i] = h, frozenset(prov)
        l.used |= prov
    elif n in (0xC0, 0xB4) and b is not None:  # with packed numbers of 16 bytes: a power, or the division of one of 32 bytes
        o, at = b + 4 + (n == 0xC0), []
        for _ in range(3):
            p, x = place(l, st, t, o)
            at.append(p)
            o += x
        first, second, to = at if n == 0xC0 else (at[1], at[2], at[0])
        e, q = l.number(st, first, 16 if n == 0xC0 else 32, "P")
        d, q2 = l.number(st, second, 16, "P")
        if u32(t, b) or e is None or d is None or d == v.num(0) or any(p[1] != "DSA" for p in at):
            raise Bad(f"{n:X}")
        prov |= q | q2
        if n == 0xB4:
            result = v.packed(v.over(e, d), 32)
        else:
            ten = u16(t, o)  # how many decimals the base has, then the same for the result
            if t[b + 4] != 0x40 or ten != u16(t, o + 2) or ten > 30:
                raise Bad("power")
            result = v.packed(v.shift(("**", v.shift(e, -ten), d), ten), 16)
        for i, c in enumerate(result):
            st.m["DSA", to[2] + i], st.mp["DSA", to[2] + i] = c, frozenset(prov)
        l.used |= prov
    elif n == 0x1C and b is not None:
        e, size = element(l, st, t, b, prov)
        st.cc, st.cp = ("test", e, {8: "NUMERIC"}.get(t[b + size])), frozenset(prov)
    elif n == 0x44 and b is not None:
        inspect(l, st, t, b, prov, item)
    elif n == 0x98 and b is not None:
        string_(l, st, t, b, prov, item)
    else:
        odd(f"{n:X}")


class SortFile:
    """a file of a SORT: it has no DD name in the program"""

    def __init__(self, n: int, size: int, text: str) -> None:
        self.dd, self.longest, self.text, self.status, self.area = f"SORT{n}", size, text, None, None
        self.front = 4 if "TYPE=V" in text else 0  # the length in front of a record that varies
        self.length: Any = None  # RECORD VARYING ... DEPENDING ON


def sort(l: Lift, st: State, t: bytes, b: int, prov: set[int], item: Callable[..., Any], odd: Callable[..., Any]) -> None:
    """SORT with its procedures, RELEASE and RETURN; the block of the SORT holds its statement for the sort program as text"""
    code = t[b]
    if code == 0:
        p, q = place(l, st, t, b + 2)[0], place(l, st, t, b + 12)[0]
        name: Any = (l.area(p) or (None,))[0]
        text = ebc(t[q[2] : q[2] + u16(t, b + 18)]) if q[1] == "M" else ""
        if name not in l.sorts:
            l.sorts[name] = SortFile(len(l.sorts) + 1, u32(t, b + 8), text)
        it = item("sort", file=l.sorts[name], text=text, input=None, output=None)
        it.q = "FIELDS=(" not in text or name is None
    elif code in (8, 0x10):
        item("sorted", step=code)
    elif code == 4:
        item("release")
    elif code == 0xC:
        s: Any = l.ops(l.next, (("TM",), ("BC",)))
        end = l.f.targets.get(s[1].at) if s and s[0].i == 4 and s[0].b1 == 9 and s[1].r1 == 1 else None
        if end is None:
            odd("RETURN")
            return
        ok = s[1].at + 4
        l.swallow(l.next, ok)
        it = item("io", file=None, verb="RETURN", how=[], key=None, adv=None, out={"ok": ok, "end": end, "invalid": ok, "other": ok})
        it.prov |= {o for o in l.f.order if l.next <= o < ok}
        l.stop = True
    else:
        odd("1F0")


REPLACING = {0xA0: "ALL"}


def inspect(l: Lift, st: State, t: bytes, b: int, prov: set[int], item: Callable[..., Any]) -> None:
    o = b + 8
    e, n = element(l, st, t, o, prov)
    o += n
    how = t[o]
    x, n = element(l, st, t, o + 1, prov)
    y, m = element(l, st, t, o + 1 + n, prov)
    o += 1 + n + m
    it = item("inspect", args=[e], parts=[(REPLACING.get(how), x, y)])
    if how not in REPLACING or t[o] != 0xFF:
        it.q = True
    l.changed(st, e)


def string_(l: Lift, st: State, t: bytes, b: int, prov: set[int], item: Callable[..., Any]) -> None:
    into, n = element(l, st, t, b + 1, prov)
    o = b + 1 + n
    parts: list[tuple[list[Any], Expr | None]] = []
    while t[o] != 0xFF and len(parts) < 50:
        by, n = (None, 2) if t[o] == t[o + 1] == 0xEE else element(l, st, t, o, prov)  # BY SIZE, or by characters
        o += n
        count = u32(t, o)
        o += 4
        if not 0 < count < 100:
            raise Bad("STRING")
        ops = []
        for _ in range(count):
            e, n = element(l, st, t, o, prov)
            o += n
            ops.append(e)
        parts.append((ops, by))
        if t[o] not in (8, 0xEE):
            break
    it = item("string", parts=parts, into=into)
    if t[b] or t[o] != 0xFF:
        it.q = True
    l.changed(st, into)


def mode(l: Lift, st: State, f: Any) -> str | None:
    """how a file is opened: a byte that the program stores into the file's control block in front of the call"""
    if f is None:
        return None
    c = st.m.get((("A", f.area), 0x34))
    b: Any = c[0] << 4 | c[1] if c and isinstance(c[0], int) and isinstance(c[1], int) else None
    return {0x80: "INPUT", 0x40: "OUTPUT", 0x20: "I-O", 0x10: "EXTEND"}.get(b)


def outside(l: Lift, k: Ins, st: State, target: Expr, prov: set[int], item: Callable[..., Any], odd: Callable[..., Any]) -> None:
    """another program or a service"""
    t = l.t
    name = None
    if target[0] == "ext":
        name = target[1]
    else:
        o = target[2]
        if t[o : o + 4] == b"\x58\xf0\xc2\xb8":  # through the vector of the callable services
            service(l, k, st, u16(t, o + 6) & 0xFFF, prov, item, odd)
            return
        s = l.p.m.section_at(o)
        name = l.p.m.label_at(o) or (s.name if s and s.start == o else None)
        if s and s.name in STUB and name not in ENTRY | FILL:
            name = "DSNHLI"
    if name in ("DFHEI1", "DFHECI", "DFHEXEC") or name is None and is_cics(t, target[2]):
        cics(l, k, st, prov, item, odd)
        return
    if name is None:
        odd(f"at {target[2]:X} of the module")
        return
    given = st.r[1]
    if given is None:
        raise Bad("parameters")
    listed = given[0] == "p" and (given[1] != "M" or given[2] in l.p.m.relocs)
    args: Any = [argument(l, st, x, prov) for x in words(l, st, given, prov)] if listed else []
    item("call", to=("s", name.encode("cp037")), args=args, way="open" if target[0] == "ext" else "here")
    l.handed(st, args)
    st.r[15] = ("fn", "RETURN-CODE", ())


def is_cics(t: bytes, o: int) -> bool:
    return "DFH".encode("cp037") in bytes(t[max(o - 0x40, 0) : o + 0x20])


DATES = {(0xC0, "YYYYMMDD"): "INTEGER-OF-DATE", (0xC0, "YYYYDDD"): "INTEGER-OF-DAY", (0xB8, "YYYYMMDD"): "DATE-OF-INTEGER", (0xB8, "YYYYDDD"): "DAY-OF-INTEGER"}


def service(l: Lift, k: Ins, st: State, n: int, prov: set[int], item: Callable[..., Any], odd: Callable[..., Any]) -> None:
    """A callable service. Dates count from 1582-10-14 there and from 1600-12-31 in COBOL: 6653 days more."""
    args: list[Expr] = words(l, st, st.r[1], prov) if st.r[1] and st.r[1][0] == "p" else []
    if n == 0x1C:  # raises a condition when a service before it has failed
        item("message", number=0)
        return

    if n == 0xCC and current_date(l, st, prov):
        return

    def put(p: Expr, cells: list[tuple[Any, ...]]) -> None:
        if p and p[0] == "p" and p[1] == "DSA":
            for j, c in enumerate(cells):
                st.m["DSA", p[2] + j], st.mp["DSA", p[2] + j] = c, frozenset(prov)

    def result(name: str, i: int, size: Any) -> None:
        h = ("fn", name, (num(i),))
        put(args[i], [(("r", h, 2 * j), ("r", h, 2 * j + 1)) for j in range(size)])

    p: Any = args[1] if len(args) > 2 else None
    name = DATES.get((n, ebc(l.t[p[2] + 2 : p[2] + 2 + u16(l.t, p[2])]))) if p and p[0] == "p" and p[1] == "M" else None
    if name:
        if n == 0xC0:  # characters with their length in front
            c, q = l.read(st, args[0], 2)
            size: Any = v.read_binary(c)
            prov |= q
            c, q = l.read(st, ("p", args[0][1], args[0][2] + 2, ()), size[1]) if size and v.isnum(size) else ([None], NONE)
        else:
            c, q = l.read(st, args[0], 4)
        x = None if None in c else v.read_zoned(c) if n == 0xC0 else v.read_binary(c)
        prov |= q
        if x is not None:
            l.used |= prov
            if n == 0xC0:
                put(args[2], v.binary(v.plus(("fn", name, (x,)), num(6653)), 4))
                if len(args) > 3:
                    result("service", 3, 12)
            else:
                put(args[2], v.zoned(("fn", name, (v.minus(x, num(6653)),)), u16(l.t, p[2])))
            return
    ops = [argument(l, st, x, prov) if x is not None else ("any", "") for x in args]
    item("service", slot=n, args=ops, to=args)
    if n == 0xB5C and len(args) > 2:  # local time: days, seconds, YYYYMMDDHHMISS999
        for i, size in ((0, 4), (1, 8), (2, 17)):
            result("service B5C", i, size)
    else:  # what it writes is a result of it
        for i in range(1, len(args)):
            result(f"service {n:X}", i, 17)


GMT: list[tuple[str, ...]] = [(x,) for x in ("L", "L", "CVD", "NI", "ZAP", "UNPK", "TM", "BC", "TM", "BC", "TM", "BC", "MVI", "BC", "L", "L", "LA")]
GMT += [("BALR", "BASR"), *((x,) for x in ("MVI", "OI", "L", "CVD", "UNPK", "OI"))]


def current_date(l: Lift, st: State, prov: set[int]) -> bool:
    """FUNCTION CURRENT-DATE: the local time as 17 characters, then this service for the difference to GMT and the code that writes it behind them"""
    s, time = l.ops(l.next, tuple(GMT)), next((i for i in reversed(l.items) if i.kind == "service"), None)
    if not s or time is None or time.slot != 0xB5C or [s[i].d1 for i in (5, 12, 18, 19, 22, 23)] != [17, 16, 16, 18, 19, 20]:
        return False
    a, end = l.ea(st, s[5].b1, 0), s[-1].at + 4
    if a is None or a[:2] != ("p", "DSA") or a != time.to[2]:
        return False
    l.items.remove(time)
    prov |= time.prov | {k.at for k in s}
    l.swallow(l.next, end)
    l.used |= prov
    e = ("fn", "CURRENT-DATE", ())
    for i in range(21):
        st.m["DSA", a[2] + i], st.mp["DSA", a[2] + i] = (("r", e, 2 * i), ("r", e, 2 * i + 1)), frozenset(prov)
    l.jumped = end
    return True


def cics(l: Lift, k: Ins, st: State, prov: set[int], item: Callable[..., Any], odd: Callable[..., Any]) -> None:
    args = words(l, st, st.r[1], prov)
    first = args[0]
    code = b""
    own = l.field(first, "X", 0) if first and first[0] == "p" else None
    while first and first[0] == "p" and not own and len(code) < 40:  # what the translator says about the command; the line number is its end
        (c,), q = l.read(st, ("p", first[1], first[2] + len(code), ()), 1)
        if c is None or not isinstance(c[0], int) or not isinstance(c[1], int):
            break
        prov |= q
        code += bytes([c[0] << 4 | c[1]])
    if len(code) < 4 and not own:
        raise Bad("CICS command")
    ops = [argument(l, st, x, prov) for x in args[1:]]
    item("cics", code=bytes(code), args=ops, own=own)
    st.r[15] = ("fn", "RETURN-CODE", ())
    for e in ops:
        if e[0] == "f":
            l.changed(st, e)


def transfer(l: Lift, k: Ins, st: State, f: File, n: int, item: Callable[..., Any], adv: Expr | str | None = None) -> None:
    """READ, WRITE and so on, with what follows until the program's own statements go on"""
    fcb = ("A", f.area)

    def byte(o: int) -> int | None:
        c = st.m.get((fcb, o))
        return c[0] << 4 | c[1] if c and isinstance(c[0], int) and isinstance(c[1], int) else None

    it = item("io", file=f, verb=VERB.get(n), how=[byte(0x74 + i) for i in range(4)], key=byte(0x39), length=byte(0x3A), adv=adv)
    if it.verb is None:
        it.q = True
        it.verb = f"I/O {n:X}"
    l.eat_checks(it, f, st)
    l.eat_status(it, f)
    meet = None
    while True:
        out: dict[str, int | None] = {}
        seen: set[int] = set()
        roads: list[list[int]] = []
        ok, first = True, meet
        for name, c9 in (("ok", 0), ("end", 0x10), ("invalid", 0x20), ("other", 0x30)):
            roads.append([])
            ends = after(l, l.next, f, c9, seen, first, roads[-1])
            if len(ends) != 1:
                ok = False
            elif name == "ok" and meet is None:
                first = min(ends)
            out[name] = min(ends) if ends else None
        common = [o for o in roads[0] if all(o in r for r in roads[1:])]
        if meet is not None or not common:
            break
        meet = common[0]  # every way takes this branch: it belongs to the program, as the one around an ELSE does
    it.out = out
    if not ok:
        it.q = True
        it.note = "paths after it not followed"
    ends = {e for e in out.values() if e is not None}
    it.prov |= seen - ends
    l.take(it.prov)
    for b in list(l.f.states):
        if b in seen and b not in ends:
            l.skip[b] = True
    l.stop = True
    for e in ends:
        l.start_at(e)


LOADS = ("L", "LH", "LA", "LR", "SR", "SLR")


def after(l: Lift, o: int, f: File, c9: int, seen: set[int], ok: int | None, road: list[int]) -> set[int]:
    """Where the program's own statements go on when the call ends with this status; ok: where they go on after a good one; road: the branches taken."""
    fcb = ("A", f.area)
    ends, done, begin = set(), set(), o
    work: list[Any] = [(o, None, None, False)]  # place, condition code, where a branch has led with nothing but loads since, is the result tested?

    def leave(o: int, land: int | None) -> None:
        ends.add(o if land is None else land)
        if land is not None:
            seen.difference_update(x for x in list(seen) if land <= x <= o)

    while work:
        cc: Any
        o, cc, land, tested = work.pop()
        while True:
            if (o, cc) in done:
                break
            done.add((o, cc))
            k = l.f.ins.get(o)
            if k is None or o == ok or l.sources.get(o, begin) < begin or o in l.perform_to or o in l.begins:
                leave(o, None)  # where a branch around the whole statement leads, for example
                break
            st = l.state_at(o)
            to = l.f.targets.get(o)
            if k.op == "BC" and k.r1 == 15 and isinstance(to, int):
                if to == ok:
                    seen.add(o)
                elif land is not None or not tested or to < o or to in l.perform_to or l.range_of(o):
                    leave(o, land)
                    break
                seen.add(o)
                road.append(o)
                o = land = to
                continue
            if k.op == "BC" and isinstance(to, int) and cc is not None:
                seen.add(o)
                if cc == "open":
                    work.append((to, None, to, tested))
                if cc != "open" and k.r1 & (8 >> cc):
                    o = land = to
                else:
                    o, land = o + 4, None
                cc = None
                continue
            if k.op == "BCT" and isinstance(to, int):
                seen.add(o)
                o, land = o + 4, None
                continue
            s = l.ops(o, (("L",), ("LPR",), ("SRDA",), ("D",), ("STH", "ST"))) if k.op == "L" else None
            if s and l.f.ea(st["r"], k.b2, k.d2) == (fcb, 0xD8):  # RECORD IS VARYING DEPENDING ON: the length of the record that was read
                e = l.f.ea(l.state_at(s[4].at)["r"], s[4].b2, s[4].d2)
                w = l.area(("p", *e, ())) if e else None
                f.depending = (*w, 2 if s[4].op == "STH" else 4) if w else None
                while o <= s[4].at:
                    seen.add(o)
                    o += l.f.ins[o].size
                land = None
                continue
            if not quiet(l, k, st, f, fcb):
                leave(o, land)
                break
            seen.add(o)
            if k.op not in LOADS:
                land = None
            if k.op == "CLI":
                tested = True
                cc = 0 if c9 == k.i else 1 if c9 < k.i else 2
            elif k.op in ("C", "CH", "CL", "LTR", "CLC"):
                cc = "open"
            o += k.size
    return ends


def quiet(l: Lift, k: Ins, st: dict[str, Any], f: File, fcb: Expr) -> bool:
    """instructions that the compiler puts behind a call for a file"""
    r = st["r"]
    ea = l.f.ea

    def spot(b: int, d: int, x: int = 0) -> Any:
        return ea(r, b, d, x or 0)

    op = k.op
    if op == "CLI":
        return bool(spot(k.b1, k.d1) == (fcb, 0xC9))
    if op == "CLC":  # the length of the record that was read: status 04
        return bool(spot(k.b1, k.d1) == (fcb, 0xD8))
    if op in ("L", "LH", "C", "CH", "CL", "LA", "AL", "AH", "A", "S", "SH"):
        e = spot(k.b2, k.d2, k.x)
        if op == "LA":
            return e is None or e[0] in ("ABS", "TGT") or e[0] == fcb
        return e is None and op == "LH" or e is not None and (e[0] in ("M", "TGT") or e[0] == fcb)
    if op in ("LR", "SR", "SLR", "LTR"):
        return True
    if op == "ST":
        e = spot(k.b2, k.d2, k.x)
        return bool(e is None or e[0] == "TGT" or e[0] == fcb)
    if op in ("MVI", "OI", "NI"):
        e = spot(k.b1, k.d1)
        return bool(e is not None and e[0] == fcb)
    if op == "MVC":
        e, g = spot(k.b1, k.d1), spot(k.b2, k.d2)
        if e is None:
            return False
        if e[0] == fcb:
            return True
        return f.status is not None and k.l1 == 2 and g is not None and g[0] == "M" and status_place(l, f) == e
    return False


def status_place(l: Lift, f: File) -> Any:
    c, off = f.status
    w = l.f.cell({"mem": {}}, "TGT", c)
    return (w[1], w[2] + off) if w and w[0] == "p" else None
