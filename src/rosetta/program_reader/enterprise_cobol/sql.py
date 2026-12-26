# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""EXEC SQL. Precompiler and coprocessor both make a call of DSNHLI with one block: name of the DBRM, consistency token, section, kind and
number of the statement, addresses of the SQLCA and of two lists of host variables. The precompiler keeps a block for every statement, with
its values as VALUE and its addresses filled in once by calls of DSNHADDR and DSNHADD2; the coprocessor has one block and fills it in front
of every call. The layout is that which the compiler listings of open programs show (github.com/bec-denmark/becut, MIT licence; facts only); no
compiled one was seen, and the text says so. The words of a statement stand only in the DBRM."""

from __future__ import annotations

import bisect
import itertools
from typing import TYPE_CHECKING, Any

from rosetta.program_reader.enterprise_cobol.known import Known
from rosetta.program_reader.enterprise_cobol.lift import Item

if TYPE_CHECKING:
    from rosetta.program_reader.enterprise_cobol.lift import Lift

ENTRY = {"DSNHLI", "DSNHLI2", "DSNHLIR"}
STUB = {"DSNELI", "DSNALI", "DSNRLI", "DSNCLI", "DSNULI"}
FILL = {"DSNHADDR", "DSNHADD2"}
KIND = {
    3: "OPEN",
    4: "FETCH",
    5: "CLOSE",
    14: "PREPARE",
    15: "EXECUTE",
    16: "EXECUTE IMMEDIATE",
    17: "DESCRIBE",
    18: "EXPLAIN",
    231: "SELECT",
    232: "INSERT",
    233: "DELETE",
    234: "UPDATE",
    239: "SELECT",
    259: "SET CURRENT SQLID",
    268: "GRANT",
    271: "REVOKE",
    277: "ROLLBACK",
    278: "LOCK TABLE",
    310: "COMMIT",
    745: "SET CURRENT PACKAGESET",
    746: "SET",
    747: "CONNECT",
    748: "CONNECT RESET",
    768: "SET CURRENT DEGREE",
    769: "CONNECT",
    772: "SET CONNECTION",
    773: "RELEASE",
    774: "RELEASE CURRENT",
    775: "RELEASE ALL",
}
SQLCA = {
    0: ("SQLCAID", 8),
    8: ("SQLCABC", 4, "B"),
    12: ("SQLCODE", 4, "B"),
    16: ("SQLERRML", 2, "B"),
    18: ("SQLERRMC", 70),
    88: ("SQLERRP", 8),
    96: ("SQLERRD(1)", 4, "B"),
    100: ("SQLERRD(2)", 4, "B"),
    104: ("SQLERRD(3)", 4, "B"),
    108: ("SQLERRD(4)", 4, "B"),
    112: ("SQLERRD(5)", 4, "B"),
    116: ("SQLERRD(6)", 4, "B"),
    120: ("SQLWARN0", 1),
    121: ("SQLWARN1", 1),
    122: ("SQLWARN2", 1),
    123: ("SQLWARN3", 1),
    124: ("SQLWARN4", 1),
    125: ("SQLWARN5", 1),
    126: ("SQLWARN6", 1),
    127: ("SQLWARN7", 1),
    131: ("SQLSTATE", 5),
}


def callee(i: Item) -> Any:
    return i.to[1].decode("cp037").strip() if i.kind == "call" and isinstance(i.to, tuple) and i.to[0] == "s" else None


def text(b: Any) -> Any:
    """a name in EBCDIC or, from newer releases, in ASCII"""
    if b is None:
        return None
    a = b.decode("latin-1").rstrip()
    e = b.decode("cp037").rstrip()

    def good(s: str) -> bool:
        return bool(s) and all(c.isalnum() and c.isascii() or c in "@#$_-" for c in s)

    return e if good(e) else a if good(a) else None


def host(kind: Any, n: Any) -> Any:
    """(kind of field, bytes) from the type and length that DB2 uses"""
    k = kind & ~1
    if k in (384, 388, 392, 452, 912):
        return "X", n
    if k in (448, 456, 908):
        return "X", n + 2
    if k in (464, 472):
        return "X", 2 * n + 2
    if k == 468:
        return "X", 2 * n
    if k == 484:
        return "P", (n >> 8) // 2 + 1
    if k in (492, 496, 500):
        return "B", {492: 8, 496: 4, 500: 2}[k]
    if k == 480:
        return "E", n
    return None, 0


class Block:
    """the parameter block of one call"""

    def __init__(self, k: Any, area: Any, off: Any, addr: Any) -> None:
        self.k, self.area, self.addr, self.doubt = k, area, addr, False

        def n(o: int, size: int) -> Any:
            return k.number(area, off + o, size)

        self.length = n(0, 2)
        self.ok = self.length is not None and 0x28 <= self.length <= 0x100
        if not self.ok:
            return
        new = self.length > 0x28
        self.flags = n(2, 2)
        self.call = n(4, 2)
        self.name = text(k.bytes(area, off + 6, 8))
        self.token = k.bytes(area, off + 14, 8)
        self.section = n(0x16, 2)
        self.type = n(0x26, 2)
        self.number = n(0x28, 4) if new else n(0x24, 2)
        self.ok = self.name is not None and self.token is not None and self.section is not None and self.number is not None
        self.sqlca = self.address(off + 0x18)
        self.spans = [(off, off + self.length)]
        self.used = self.variables(off + 0x1C, (self.flags or 0) >> 12 & 15)
        self.given = self.variables(off + 0x20, (self.flags or 0) >> 8 & 15)
        self.lists = [self.address(off + 0x1C), self.address(off + 0x20)]
        if self.lists[1] and self.type not in (4, 231, 239, 746):
            self.given, self.doubt = [(self.lists[1], None)], True  # DESCRIBE and PREPARE fill the list itself

    def address(self, off: Any) -> Any:
        return self.addr.get((self.area, off)) or self.k.address(self.area, off)

    def variables(self, off: Any, form: Any) -> Any:
        """the host variables of one list: ((field, indicator or None), ...)"""
        at = self.address(off)
        if at is None:
            if form and self.k.number(self.area, off, 4) != 0 or form:
                self.doubt = True
            return []
        area, o = at[1], at[2]

        def n(p: int, size: int) -> Any:
            return self.k.number(area, p, size)

        rows = []
        if form == 4 or (self.k.bytes(area, o, 5) or b"").decode("cp037") == "SQLDA":
            count = n(o + 14, 2)
            if count is None or count > 750:
                self.doubt = True
                return []
            rows = [(o + 16 + 44 * i, o + 20 + 44 * i) for i in range(count)]
            end = o + 16 + 44 * count
        elif form == 8:  # length; types and lengths; addresses
            size = n(o, 4)
            count = (size - 4) // 12 if size and size % 12 == 4 else None
            if count is None or count > 750:
                self.doubt = True
                return []
            rows = [(o + 4 + 4 * i, o + 4 + 4 * count + 8 * i) for i in range(count)]
            end = o + size
        else:
            self.doubt = True
            return []
        self.spans.append((o, end))
        out = []
        for t, a in rows:
            save, self.area = self.area, area
            f, ind = self.address(a), self.address(a + 4)
            self.area = save
            kind, size = n(t, 2), n(t + 2, 2)
            if kind is None or size is None or f is None:
                self.doubt = True
                out.append((("any", "?"), None))
                continue
            k, length = host(kind, size)
            if k is None:
                self.doubt = True
            out.append((f[:3] + (k or "X", length, f[5]) if f[0] == "f" else f, ind[:3] + ("B", 2, ind[5]) if kind & 1 and ind else None))
            if kind & 1 and not ind:
                self.doubt = True
        return out


def fold(l: Lift, items: list[Item]) -> list[Item]:
    """every call of DSNHLI with what was put into its block, as one statement"""
    if not any(callee(i) in ENTRY for i in items):
        return items
    addr = {}
    for i in items:
        name = callee(i)
        if name in FILL and i.args and i.args[0][0] == "f":
            t = i.args[0]
            for j, a in enumerate(i.args[1:]):
                addr[t[1], t[2] + (4 * j if name == "DSNHADDR" else 44 * (j // 2) + j % 2 * 4)] = a
    items = without_setup(l, items)
    out = []
    for i in items:
        if callee(i) not in ENTRY or not i.args or i.args[0][0] != "f":
            out.append(i)
            continue
        n = len(out)
        while n and out[n - 1].kind == "store" and not out[n - 1].idx:
            n -= 1
        b = Block(Known(l, out[n:]), i.args[0][1], i.args[0][2], addr)
        it = Item("sql", i.at, set(i.prov), sql=b, block=i.block, q=not b.ok or b.doubt, args=i.args)
        if b.ok:
            area = i.args[0][1]
            rest = []
            for s in out[n:]:
                if s.area == area and any(a <= s.off and s.off + len(s.cells) <= e for a, e in b.spans):
                    it.prov |= s.prov
                else:
                    rest.append(s)
            out[n:] = rest
            if b.sqlca:
                l.call_fields(b.sqlca[1], b.sqlca[2], SQLCA)
        out.append(it)
    blocks = [i for i in out if i.kind == "sql" and i.sql.ok]
    filled = [i.sql.lists[1] for i in blocks if i.sql.type not in (4, 231, 239, 746) and i.sql.lists[1]]
    for i in blocks:
        if any(x in filled for x in i.sql.lists):
            i.q = i.sql.doubt = True
    return out


def without_setup(l: Any, items: Any) -> Any:
    """The precompiler's own paragraph that fills in the addresses, the PERFORM of it in front of every call, the GO TO around it"""
    starts = sorted({i.to for i in items if i.kind == "perform" and isinstance(i.to, int)})
    gone = []
    highest = list(itertools.accumulate((i.at for i in items), max))
    for t in starts:
        part = []
        for i in itertools.islice(items, bisect.bisect_left(highest, t), None):
            if i.at >= t:
                part.append(i)
                if i.kind == "exit":
                    break
        if part and part[-1].kind == "exit" and any(callee(i) in FILL for i in part) and all(callee(i) in FILL or i.kind in ("store", "exit") for i in part):
            gone.append((t, part))
    if not gone:
        return items
    out = list(items)
    for t, part in gone:
        l.setup.append((min(i.at for i in part), max(max(i.prov) for i in part)))
        n = out.index(part[0])
        around = out[n - 1] if n else None
        for i in part:
            out.remove(i)
        if (
            around is not None
            and around.kind == "jump"
            and around.cond is None
            and isinstance(around.to, int)
            and around.to > part[-1].at
            and not any(around.at < i.at < around.to for i in out)
        ):
            out.remove(around)
        l.perform_to.discard(t)
        n = 0
        while n < len(out):
            i = out[n]
            if i.kind == "perform" and i.to == t:
                prov = set(i.prov)
                if n + 1 < len(out) and out[n + 1].kind == "jump" and out[n + 1].at == i.at:
                    prov |= out.pop(n + 1).prov
                out.pop(n)
                if n and out[n - 1].kind == "jump" and out[n - 1].cond is not None:
                    n -= 1
                    prov |= out.pop(n).prov
                if n < len(out):
                    out[n].prov |= prov
                continue
            n += 1
    return out


def statement(it: Any, t: Any) -> Any:
    """EXEC SQL ... END-EXEC; t: the writer of operands"""
    b = it.sql
    t.l.unseen.setdefault("EXEC SQL", []).append(it.first)
    if not b.ok:
        t.guess()
        return "EXEC SQL ? USING {} END-EXEC".format(" ".join(t.expr(a) for a in it.args))
    if b.doubt:
        t.guess()

    def one(v: Any, before: Any = "") -> Any:
        f, ind = v
        return before + t.expr(f) + (" INDICATOR " + before + t.expr(ind) if ind else "")

    kind = KIND.get(b.type)
    if kind is None:
        t.guess()
        kind = f"statement of type {b.type}"
    s = f"EXEC SQL {kind} SECTION {b.section} STATEMENT {b.number} OF {b.name}"
    if b.given:
        s += " INTO " + " ".join(one(v) for v in b.given)
    if b.used:
        s += " USING " + " ".join(one(v) for v in b.used)
    return s + " END-EXEC"
