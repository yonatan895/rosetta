# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""From the list of effects, branches and calls to COBOL's own structure: IF ELSE, PERFORM UNTIL, READ AT END, GO TO, paragraphs."""

from __future__ import annotations

import bisect
import collections
import heapq
import itertools
from typing import TYPE_CHECKING, Any

from rosetta.program_reader.enterprise_cobol import cics, sql
from rosetta.program_reader.enterprise_cobol import values as v
from rosetta.program_reader.enterprise_cobol.known import Known
from rosetta.program_reader.enterprise_cobol.lift import Item, negate, refs
from rosetta.program_reader.enterprise_cobol.limit import TimeUp
from rosetta.program_reader.enterprise_cobol.values import content

if TYPE_CHECKING:
    from rosetta.program_reader.enterprise_cobol.lift import Lift
    from rosetta.program_reader.enterprise_cobol.values import Expr

BLANK = (4, 0)
NOWHERE: Any = frozenset()


class Node:
    choice: Any
    inner: Any
    long: Any
    vary: Any
    cond: Expr
    until: Expr
    to: Any
    clauses: list[Any]
    body: list[Node]
    els: list[Node]
    then: list[Node]

    def __init__(self, kind: str, at: Any, **a: Any) -> None:
        self.kind, self.at = kind, at
        self.__dict__.update(a)


def merge(items: list[Item]) -> list[Item]:
    """stores that one MOVE has made"""
    out: list[Item] = []
    own: Item | None = None  # the item whose list of cells was made here
    have: set[Any] | None = None  # the different cells of the last item
    for it in items:
        a = out[-1] if out else None
        if a and a.kind == it.kind == "store" and a.how == it.how == "UNPK" and (a.area, a.idx) == (it.area, it.idx) and it.off == a.off + len(a.cells) - 1:
            x, y = getattr(a, "source", None), getattr(it, "source", None)
            if x and y and x[0] == y[0] and x[1] < y[1] == x[2] - 1:  # more than 15 digits
                a.cells, own, have = a.cells[:-1] + it.cells, a, None
                a.source, a.at, a.work = (x[0], x[1], y[2]), it.at, getattr(it, "work", ())
                a.prov |= it.prov
                continue
        if a and a.kind == it.kind == "store" and a.block == it.block and a.area == it.area and a.idx == it.idx and it.off == a.off + len(a.cells):
            one, have = set(it.cells), set(a.cells) if have is None else have
            x, y = getattr(a, "source", None), getattr(it, "source", None)
            if (
                x
                and y
                and x[0] == y[0] == "DSA"
                and x[1] < y[1] <= x[2]
                or it.how == "fill"
                or y
                and have == {(15, 0)}
                and any(o < a.at for o in getattr(it, "work", ()))
                or one == {BLANK}
                and have != {BLANK}
                and a.how != "fill"
                and not any(c and isinstance(c[0], int) and c[0] < 4 for c in have)
                or len(a.cells) % 256 == 0
                and joined(a.cells, it.cells)
            ):
                if y:
                    a.source, a.how, a.at, a.work = y, it.how, it.at, getattr(it, "work", ())
                if own is not a:
                    a.cells, own = list(a.cells), a
                a.cells += it.cells
                have |= one
                a.prov |= it.prov
                a.q |= it.q
                if it.how == "fill" and len(have) == 1:
                    a.how = "fill"
                continue
        out.append(it)
        have = None
    return out


def joined(a: list[tuple[Expr, Expr] | None], b: list[tuple[Expr, Expr] | None]) -> bool:
    x, y = a[-1], b[0]
    if x is None or y is None:
        return False
    if isinstance(x[1], tuple) and isinstance(y[0], tuple):
        return x[1][:2] == y[0][:2] and x[1][2] + 1 == y[0][2] or x[1][0] == y[0][0] == "r" and beside(x[1], y[0])
    return isinstance(x[1], int) and isinstance(y[0], int)


def beside(x: Expr, y: Expr) -> bool:
    a, b = x[1], y[1]
    return bool(a[0] == b[0] == "f" and a[1] == b[1] and a[5] == b[5] and 2 * a[2] + x[2] + 1 == 2 * b[2] + y[2])


class Shape:
    exit_of: dict[int, int]

    def __init__(self, l: Lift) -> None:
        self.l, self.f = l, l.f
        if 1 in l.p.using and any(i.kind == "cics" for i in l.items):
            l.eib = f"L{l.p.using[1]}"
            l.call_fields(l.eib, 0, cics.EIB)
        self.begin, self.end, self.way = l.begin, l.end, l.way
        items = [i for i in l.items if self.begin <= i.at < self.end]
        items.sort(key=self.spot)
        items = self.lengths(self.sorting(self.without_messages(self.clock(items))))
        used = collections.Counter(o for i in items for o in i.prov)
        items = [i for i in items if i.kind != "service" or used[i.at] <= (i.at in i.prov)]
        items = merge(items)
        for o in l.f.order:  # what belongs to nothing stands at its place
            if self.begin <= o < self.end and o not in l.used and o not in used and (l.late is not None and o >= l.late or not self.scratch(o)):
                items.append(Item("?", o, {o}, q=True, block=None))
        items.sort(key=self.spot)
        out: list[Item] = []
        for i in items:
            if i.kind == "?" and out and out[-1].kind == "?" and out[-1].block is None and (l.late is None or i.at < l.late or i.at not in l.f.states):
                out[-1].prov |= i.prov
            else:
                out.append(i)
        self.items = sql.fold(l, self.handles(out))
        self.packed()
        self.kinds()
        l.cuts = {}  # digits to which every result for a binary field is cut: those of its picture
        for i in self.items:
            if i.kind == "store" and not i.idx and len(i.cells) in (2, 4, 8):
                e, k = content(i.cells)
                if e is not None and e[0] != "s":
                    x = e[1] if e[0] in ("x10", "rnd") else e
                    l.cuts.setdefault((i.area, i.off, len(i.cells)), set()).add(x[2] + (e[2] if x is not e else 0) if k == "B" and x[0] == "r10" else None)
        out = self.items
        at = self.begin
        for n, i in enumerate(out):
            i.no = n
            i.last = int(self.spot(i)) & ~1
            i.first = at if at <= i.last else i.at
            at = i.last + (self.f.ins[i.last].size if i.last in self.f.ins else 2)
        self.lasts = [self.spot(i) for i in out]
        self.labels: set[int] = set()  # addresses that need a label
        self.starts()

    def packed(self) -> None:
        """the first bytes of a packed field, read as if they were a field of their own: the places behind the point are left out"""
        long: dict[Expr, list[int]]
        l, long = self.l, {}
        for (area, off, n), kinds in l.kinds.items():
            if "P" in kinds:
                long.setdefault((area, off), []).append(n)
        for area, off, n in sorted(l.loose):
            more = [m for m in long.get((area, off), ()) if m > n]
            if more and n not in long[area, off]:
                l.longer[area, off, n] = min(more)
            else:
                l.kinds.setdefault((area, off, n), set()).add("P")

    def kinds(self) -> None:
        """A field that is copied byte by byte to a number is that kind of number, too; and what CICS and DB2 are told of a field."""
        kinds, pairs = self.l.kinds, list[Any]()
        for i in self.items:
            if i.kind == "store":
                e, k = content(i.cells)
                if e is not None and e[0] == "f" and k == "X" and e[4] == len(i.cells):
                    pairs.append(((e[1], e[2], e[4]), (i.area, i.off, e[4])))
            if i.kind == "jump" and i.cond is not None:
                left = [i.cond]
                while left:
                    c = left.pop()
                    if c[0] == "rel" and c[1] in ("=", "!=") and c[2][0] == c[3][0] == "f" and c[2][4] == c[3][4] and c[2][4]:
                        pairs.append(tuple((f[1], f[2], f[4]) for f in c[2:4]))
                    elif c[0] in ("and", "or", "not"):
                        left += [x for x in c[1:] if isinstance(x, tuple)]
            told = (
                [cics.formed(a, w) for w, a, n in cics.parameters(i)]
                if i.kind == "cics"
                else [f for v in i.sql.used + i.sql.given for f in v if f]
                if i.kind == "sql" and i.sql.ok
                else []
            )
            for f in told:
                if f[0] == "f" and f[3] in "BP" and f[4]:
                    kinds.setdefault(f[1:3] + (f[4],), set()).add(f[3])
        beside: dict[Any, list[int]] = {}  # field -> the pairs in which it stands
        for n, q in enumerate(pairs):
            for x in q:
                beside.setdefault(x, []).append(n)
        work = [(0, n) for n in range(len(pairs))]  # (round, pair): the order of going through all pairs again and again
        while work:
            turn, n = heapq.heappop(work)
            a, b = pairs[n]
            for x, y in ((a, b), (b, a)):
                if len(kinds.get(x, ())) == 1 and not kinds.get(y):
                    kinds[y] = set(kinds[x])
                    for m in beside[y]:
                        if m != n:
                            heapq.heappush(work, (turn + (m < n), m))

    def scratch(self, o: int) -> bool:
        """puts something into work storage that no statement reads"""
        k = self.f.ins[o]
        if k.op not in ("MVI", "MVC", "XC", "OI", "STH", "ST", "STC"):
            return False
        r = self.l.state_at(o)["r"]
        e = self.f.ea(r, k.b1, k.d1) if k.op in ("MVI", "MVC", "XC", "OI") else self.f.ea(r, k.b2, k.d2, k.x)
        return e is not None and e[0] == "DSA" and e[1] >= 0xD0 and e[1] not in self.l.cells

    def handles(self, items: list[Item]) -> list[Item]:
        """HANDLE CONDITION and HANDLE AID: the branch behind the call holds their paragraphs. What the translator has put into fields of
        its own in front of a command belongs to the command."""
        out: list[Item] = []
        for i in items:
            a = out[-1] if out else None
            if i.kind == "depending" and a and a.kind == "cics" and (a.code[:1] == b"\x02" or a.code[:2] == b"\x0e\x0e"):
                a.places = i.places
                a.prov |= i.prov
                continue
            if i.kind == "store" and a and a.kind == "cics" and a.code[4:5] and a.code[4] & 0x20 and self.l.eib:
                e = content(i.cells)[0]  # RESP and RESP2: moved out of the block of the command right behind it
                k = {0x4C: "RESP", 0x50: "RESP2"}.get(e[2]) if e and e[0] == "f" and e[1] == self.l.eib else None
                if k and k not in a.resp:
                    a.resp[k] = ("f", i.area, i.off, "B", len(i.cells), i.idx)
                    a.prov |= i.prov
                    continue
            if i.kind == "cics":
                i.resp = {}
                if i.own:  # the command's code stands in the program's own data
                    n = len(out)
                    while n and out[n - 1].kind == "store" and not out[n - 1].idx:
                        n -= 1
                    known = Known(self.l, out[n:])
                    size = max([k for k in range(4, 41) if known.bytes(i.own[1], i.own[2], k) is not None], default=0)
                    i.code = known.bytes(i.own[1], i.own[2], size) if size else b""
                    rest = []
                    for s in out[n:]:
                        if s.area == i.own[1] and i.own[2] <= s.off and s.off + len(s.cells) <= i.own[2] + size:
                            i.prov |= s.prov
                        else:
                            rest.append(s)
                    out[n:] = rest
            if i.kind == "cics" and self.l.own:
                while out and out[-1].kind == "store" and out[-1].area == "W" and out[-1].off < self.l.own and not out[-1].idx:
                    s = out[-1]
                    e = content(s.cells)[0]
                    arg = next((n for n, x in enumerate(i.args) if x[0] == "f" and x[1:3] == ("W", s.off) and x[5] == ()), None)
                    if e is None or arg is None:
                        break
                    i.args[arg] = e if e[0] != "s" else ("s", e[1].rstrip(b"\x40"))
                    i.prov |= out.pop().prov
            out.append(i)
        return out

    def spot(self, i: Item) -> float | int:
        """The place of a statement among the others: its last instruction; for a file with the check of the result behind the call."""
        if hasattr(i, "pos"):
            return i.pos
        if i.kind != "io":
            return max(i.prov)
        o = i.at
        while o + self.f.ins[o].size in i.prov:
            o += self.f.ins[o].size
        return o

    def sorting(self, items: list[Item]) -> list[Item]:
        """SORT, the PERFORM of its input procedure, the sorting, the PERFORM of its output procedure, the end: one statement"""
        out: list[Item]
        out, n = [], 0
        while n < len(items):
            a = items[n : n + 5]
            if [i.kind for i in a] == ["sort", "perform", "sorted", "perform", "sorted"] and a[2].step == 8:
                it = a[0]
                it.input, it.output, it.pos = a[1], a[3], a[4].at
                for i in a:
                    it.prov |= i.prov
                if out and out[-1].kind == "store" and (out[-1].area, out[-1].off) == ("R", 0x10) and set(out[-1].cells) == {(0, 0)}:
                    it.prov |= out.pop().prov  # SORT-RETURN starts as zero
                n += 4
                items[n] = it
            out.append(items[n])
            n += 1
        return out

    def clock(self, items: list[Item]) -> list[Item]:
        """FUNCTION CURRENT-DATE: two services, tests of the sign of the difference to GMT, and the store of all together"""
        out: list[Item] = []
        for i in items:
            c = content(i.cells[:16])[0] if i.kind == "store" and len(i.cells) == 21 else None
            if c and c[0] == "cut" and c[1][:2] == ("fn", "service B5C"):
                n = next((n for n in range(len(out) - 1, -1, -1) if out[n].kind == "service" and out[n].slot == 0xB5C), len(out))
                if all(x.kind in ("service", "message") or x.kind == "jump" and isinstance(x.to, int) and out[n].at < x.to <= self.spot(i) for x in out[n:]):
                    for x in out[n:]:
                        if x.kind != "service":
                            i.prov |= x.prov
                    out[n:] = [x for x in out[n:] if x.kind == "service"]
            a = out[-1] if out else None
            if (
                i.kind == "store"
                and a
                and a.kind == "store"
                and a.how == i.how == "ST"
                and a.block == i.block
                and not a.idx
                and not i.idx
                and (a.area, a.off) == (i.area, i.off + 4)
                and len(a.cells) == 4
                and i.cells == [(0, 0)] * 4
                and "B" in self.l.kinds.get((i.area, i.off, 8), ())
            ):
                e = v.read_binary(a.cells) if None not in a.cells else None
                if e is not None and e[0] != "p":  # the upper half of a number that is not negative
                    a.off, a.cells = i.off, v.binary(e, 8)
                    a.prov |= i.prov
                    continue
            out.append(i)
        return out

    def lengths(self, items: list[Item]) -> list[Item]:
        """the length word in front of a record that varies is set for RELEASE and read behind RETURN: part of these statements"""
        out: list[Item] = []
        for i in items:
            a = out[-1] if out else None
            if (
                i.kind == "release"
                and a
                and a.kind == "store"
                and a.area in self.l.sorts
                and self.l.sorts[a.area].front == 4
                and a.off == 0
                and len(a.cells) == 4
            ):
                self.l.sorts[a.area].length = next(iter(refs(content(a.cells)[0])), None)
                i.prov |= out.pop().prov
            elif i.kind == "store" and a and a.kind == "io" and a.verb == "RETURN" and not i.idx:
                f = refs(content(i.cells)[0])
                if len(f) == 1 and f[0][1] in self.l.sorts and self.l.sorts[f[0][1]].front == 4 and f[0][2:5] == (0, "B", 2):
                    self.l.sorts[f[0][1]].length = ("f", i.area, i.off, "B", len(i.cells), ())
                    a.prov |= i.prov
                    continue
            out.append(i)
        return out

    def without_messages(self, items: list[Item]) -> list[Item]:
        """a branch around a message of the runtime is no statement"""

        def before(n: int) -> int:
            """the branch in front of place n for which what is gone was in the way; n if there is none"""
            k = n - 1
            while k >= 0 and (items[k].kind in ("message", "service") or items[k].kind == "jump" and items[k].cond is None):
                k -= 1
            return k if k >= 0 and items[k].kind == "jump" else n

        n = 0
        while n < len(items):
            i = items[n]
            if i.kind == "jump" and i.cond is not None and isinstance(i.to, int) and i.to > i.at:
                m = self.checked(items, n)
                if m:  # an argument of a function that is not valid: a message
                    self.l.used |= set().union(*[x.prov for x in items[n:m]])
                    if m < len(items):
                        items[m].prov |= {o for x in items[n:m] for o in x.prov if o < max(items[m].prov)}
                    del items[n:m]
                    n = before(n)
                    continue
                m = n + 1
                while m < len(items) and self.spot(items[m]) < i.to and items[m].kind in ("message", "service"):
                    m += 1
                if m > n + 1 and any(x.kind == "message" for x in items[n + 1 : m]) and (m == len(items) or self.spot(items[m]) >= i.to):
                    near = items[m] if m < len(items) else None
                    gone = set().union(*[x.prov for x in items[n:m]])
                    if near is not None:
                        near.prov |= {o for o in gone if o < max(near.prov)}
                    self.l.used |= gone
                    del items[n:m]
                    n = before(n)
                    continue
            n += 1
        return [i for i in items if i.kind != "message"]

    def checked(self, items: list[Item], n: int) -> int | None:
        """branch if not valid; the call of a service; branch to the end; a message: the number of the item behind it"""
        m, end, said = n + 1, None, False
        while m < len(items):
            x = items[m]
            if end is not None and self.spot(x) >= end:
                break
            if x.kind == "jump" and x.cond is None and isinstance(x.to, int) and end is None and x.to >= items[n].to > x.at:
                end = x.to
            elif x.kind == "message" and (end is None) == (self.spot(x) < items[n].to):
                said = said or end is not None
            elif x.kind != "service" or end is not None:
                return None
            m += 1
        if end is None:
            return None
        return (
            m
            if said or all(o in self.l.used for o in self.f.order[bisect.bisect_left(self.f.order, items[n].to) : bisect.bisect_left(self.f.order, end)])
            else None
        )

    def index(self, o: int) -> int:
        """number of the statement in which an address lies"""
        return bisect.bisect_left(self.lasts, o) if o is not None else len(self.lasts)

    def starts(self) -> None:
        """where paragraphs begin: performed, behind the end of another, or where a paragraph's end leads"""
        l, n = self.l, len(self.items)
        s = {self.index(o) for o in l.perform_to if self.begin <= o < self.end}
        for i, it in enumerate(self.items):
            if it.kind == "exit":
                s.add(i + 1)
                if it.cell in self.f.first and self.begin <= self.f.first[it.cell] < self.end:
                    s.add(self.index(self.f.first[it.cell]))
        self.para = sorted(x for x in s | {0} if x < n)

    # ----
    def run(self) -> list[tuple[int, list[Any]]]:
        out = []
        cuts = self.para + [len(self.items)]
        for a, b in itertools.pairwise(cuts):
            try:
                self.l.p.limit.check()
                body = self.block(a, b, frozenset({b}))
            except RecursionError:  # nested too deeply for a tree
                body = self.flat(a, b)
            except TimeUp:
                self.l.flat = min(self.items[a].first, self.l.flat or self.end)
                body = self.flat(a, b)
            out.append((a, body))
        return out

    def flat(self, i: Any, j: Any) -> Any:
        """statements i to j with every branch as GO TO"""
        out = []
        for it in self.items[i:j]:
            if it.kind == "jump":
                t = self.target(it)
                to = self.goto(it, t) if t is not None else Node("odd", it)
                if it.cond is not None:
                    out.append(Node("if", it, cond=it.cond, then=[to], els=[]))
                elif t != it.no + 1:
                    out.append(to)
            elif it.kind == "depending":
                out.append(Node("depending", it, to=[self.label(self.index(p)) for p in it.places]))
            elif it.kind == "io":
                n = Node("io", it, clauses=[])
                for name, what in (("end", "AT END"), ("invalid", "INVALID KEY"), ("ok", "NOT AT END")):
                    w = it.out[name]
                    if w is not None and (w != it.out["other"] or name == "ok") and self.index(w) != it.no + 1:
                        n.clauses.append((what, [Node("goto", it, to=self.label(self.index(w))) if self.index(w) < len(self.items) else Node("goback", it)]))
                out.append(n)
            else:
                out.append(Node("s", it))
        return out

    def label(self, i: int) -> int:
        self.labels.add(i)
        return i

    def goto(self, it: Item, t: int) -> Node:
        """a branch that no structure explains"""
        if isinstance(it.to, int) and it.to >= self.end or t >= len(self.items) and isinstance(it.to, int):
            return Node("goback", it)
        return Node("goto", it, to=self.label(t))

    def target(self, it: Item) -> Any:
        return self.index(it.to) if isinstance(it.to, int) and self.begin <= it.to < self.end else len(self.items) if isinstance(it.to, int) else None

    def chain(self, i: int, j: int) -> tuple[Any, ...]:
        """Branches one after the other as one: (condition for leaving to t, t, next item)."""
        its = self.items
        js = []
        k = need = i
        while k < j and k in self.rows and k <= need:  # up to the last branch that can have to do with the first one
            t = self.target(its[k])
            end, last = self.rows[k]
            need = max(need, last[t], t - 1 if k < t <= end + 1 else 0)
            js.append([its[k].cond, t, k, k])  # condition, target, first and last branch
            k += 1
        if not js:
            return its[i].cond, None, i + 1
        # only the first of a chain may be entered from elsewhere
        for n in range(1, len(js)):
            if js[n][2] in self.para_set or any(not i <= m < js[n][2] for m in self.entered.get(js[n][2], ())):
                js = js[:n]
                break
        into = collections.Counter(x[1] for x in js)
        while True:
            n = len(js)
            for a in range(len(js) - 2, -1, -1):
                x, y = js[a], js[a + 1]
                if into[y[2]]:
                    continue
                if x[1] in (y[1], y[3] + 1):
                    into[x[1]] -= 1
                    js[a : a + 2] = [[either(x[0], y[0]) if x[1] == y[1] else both(negate(x[0]), y[0]), y[1], x[2], y[3]]]
                    break
            if len(js) == n:
                break
        first = js[0]
        return first[0], first[1], first[3] + 1

    def block(self, i: int, j: Any, ends: frozenset[int]) -> list[Node]:
        """Statements i to j; leaving to one of the places in ends is the same as reaching the end."""
        out: list[Node]
        its, out = self.items, []
        while i < j:
            self.l.p.limit.check()
            it = its[i]
            loop = self.loop(i, j, ends)
            i0 = i
            if loop:
                node, i = loop
                if its[i0].kind == "jump" and its[i0].cond is None:  # a loop that is entered at its test
                    self.vary(node, out)
                out.append(node)
                continue
            if it.kind == "jump" and it.cond is not None:
                c, t, k = self.chain(i, j)
                if t is not None and k <= t <= j or t in ends and t >= k:
                    stop = min(t, j)
                    if self.reached(k, stop, i0):  # a structure would hide that something else goes into it
                        out.append(Node("if", it, cond=c, then=[self.goto(self.items[k - 1], t)], els=[]))
                        i = k
                        continue
                    a = self.items[stop - 1] if stop - 1 >= k else None
                    e = self.target(a) if a is not None and a.kind == "jump" and a.cond is None else None
                    far = ends if min(t, j) >= j else NOWHERE
                    if (
                        e is not None
                        and t <= j
                        and e > t - 1
                        and (e <= j or e in ends)
                        and e != t
                        and not (stop - 1 == k and self.is_paragraph(e))
                        and (e in ends or not self.is_paragraph(e))
                        and not self.reached(stop, min(e, j), i0)
                    ):
                        two = min(e, j)
                        far = ends if two >= j else NOWHERE
                        n = Node("if", it, cond=negate(c), then=self.block(k, stop - 1, far | {e, stop - 1}), els=self.block(stop, two, far | {e}))
                        out.append(n)
                        i = two
                        continue
                    n = Node("if", it, cond=negate(c), then=self.block(k, stop, far | {t}), els=[])
                    if not n.then and k == stop - 1 and e is not None and e < len(self.items):
                        n.then = [Node("goto", a, to=self.label(e))]  # to the next statement
                    out.append(n)
                    i = stop
                    continue
                out.append(Node("if", it, cond=c, then=[self.goto(self.items[k - 1], t)] if t is not None else [Node("odd", it)], els=[]))
                i = k
                continue
            if it.kind == "jump":
                t = self.target(it)
                if t is None:
                    out.append(Node("odd", it))
                elif t in ends and i == j - 1:
                    pass  # to the end of the structure
                elif t == i + 1:
                    pass
                else:
                    out.append(self.goto(it, t))
                i += 1
                continue
            if it.kind == "depending":
                out.append(Node("depending", it, to=[self.label(self.index(p)) for p in it.places]))
                i += 1
                continue
            if it.kind == "io":
                n, i = self.transfer(i, j, ends)
                out.append(n)
                continue
            out.append(Node("s", it))
            i += 1
        return out

    def reached(self, a: int, b: Any, begin: int) -> bool:
        """does something from outside of begin to b go to a place from a on in front of b?"""
        for p in self.doors[bisect.bisect_left(self.doors, a) : bisect.bisect_left(self.doors, b)]:
            if p in self.far or p in self.entered and (self.entered[p][0] < begin or self.entered[p][-1] >= b):
                return True
        return False

    def is_paragraph(self, i: int) -> bool:
        return i in self.para_set or i in self.labels or i in self.far

    def transfer(self, i: int, j: int, ends: frozenset[int]) -> tuple[Node, int]:
        """a statement for a file with its AT END and INVALID KEY"""
        it = self.items[i]

        def far(e: Any, *more: Any) -> frozenset[int]:
            return (ends if e >= j else NOWHERE) | {e, *more}

        to = {k: self.index(w) if w is not None and w < self.end else len(self.items) if w is not None else None for k, w in it.out.items()}
        node = Node("io", it, clauses=[])
        ok: Any
        ok, other = to["ok"], to["other"]
        i += 1
        t: Any
        for name, what in (("end", "AT END"), ("invalid", "INVALID KEY")):
            t = to[name]
            if t in (other, ok) or t is None:
                continue
            if t == i and ok is not None and ok > i and ok <= j and not self.reached(i, ok, i - 1):  # its statements stand right here
                last = self.items[ok - 1]
                e: Any = self.target(last) if last.kind == "jump" and last.cond is None else None
                if e is not None and e != ok and e > ok and (e <= j or e in ends) and other == e and not self.reached(ok, min(e, j), i - 1):
                    node.clauses.append((what, self.block(i, ok - 1, far(e, ok - 1))))
                    node.clauses.append(("NOT " + what, self.block(ok, min(e, j), far(e))))
                    i = ok = min(e, j)
                else:
                    node.clauses.append((what, self.block(i, ok, far(ok))))
                    if not node.clauses[-1][1] and e is not None and ok - 1 == i:
                        node.clauses[-1] = what, [Node("goto", last, to=self.label(e)) if e < len(self.items) else Node("goback", last)]
                    i = ok
            elif (
                ok == i
                and i < t <= j
                and self.items[t - 1].kind == "jump"
                and self.items[t - 1].cond is None
                and (self.target(self.items[t - 1]) in ends or t <= (self.target(self.items[t - 1]) or 0) <= j)
                and not self.reached(i, min(self.target(self.items[t - 1]), j), i - 1)
            ):
                e = self.target(self.items[t - 1])
                node.clauses.append((what, self.block(t, min(e, j), far(e))))
                node.clauses.append(("NOT " + what, self.block(i, t - 1, far(e, t - 1))))
                i = ok = min(e, j)
            elif t is not None:
                node.clauses.append((what, [Node("goto", it, to=self.label(t)) if t < len(self.items) else Node("goback", it)]))
        if ok is not None and ok != i and not (ok in ends and i == j):
            node.clauses.append(("NOT AT END", [Node("goto", it, to=self.label(ok)) if ok < len(self.items) else Node("goback", it)]))
        return node, i

    def loop(self, i: int, j: int, ends: frozenset[int]) -> tuple[Node, int] | None:
        its = self.items
        it = its[i]
        if it.kind == "jump" and it.cond is None:  # test at the bottom: B test; body; test: leave or back to the body
            t = self.target(it)
            if t is not None and i < t < j and its[t].kind == "jump" and its[t].cond is not None:
                c, back, k = self.chain(t, j)
                if back == i + 1:
                    return Node("loop", it, until=negate(c), body=self.block(i + 1, t, frozenset({t})), test=its[t]), k
                if its[k : k + 1] and its[k].kind == "jump" and its[k].cond is None and self.target(its[k]) == i + 1 and back == k + 1:
                    return Node("loop", it, until=c, body=self.block(i + 1, t, frozenset({t})), test=its[t]), k + 1
                m = max((m for m in self.backs.get(i + 1, ()) if k <= m < j and its[m].cond is None), default=None)
                if m is not None and back == m + 1:  # the test stands between the step and the body
                    return Node("loop", it, until=c, body=self.block(k, m, frozenset({m, i + 1})) + self.block(i + 1, t, frozenset({t})), test=its[t]), m + 1
            return None
        if i not in self.backs:
            return None
        k = max(m for m in self.backs[i] if m < j) if any(m < j for m in self.backs[i]) else None
        if k is None or k <= i:
            return None
        if its[k].cond is not None:  # the test comes last
            a = k
            while a - 1 > i and its[a - 1].kind == "jump" and its[a - 1].cond is not None:
                a -= 1
            for s in range(a, k + 1):
                c, back, m = self.chain(s, j)
                if back == i and m > k:
                    return Node("loop", it, until=negate(c), body=self.block(i, s, frozenset({s})), test=its[s], after=True), m
            return None
        if it.kind == "jump" and it.cond is not None:  # test at the top
            c, out, m = self.chain(i, k)
            if out == k + 1:
                return Node("loop", it, until=c, body=self.block(m, k, frozenset({k, i})), test=it), k + 1
            if its[m].kind == "jump" and its[m].cond is None and self.target(its[m]) == k + 1 and out == m + 1:
                return Node("loop", it, until=negate(c), body=self.block(m + 1, k, frozenset({k, i})), test=it), k + 1
        return None

    def vary(self, node: Node, out: list[Node]) -> None:
        """FROM and BY: the statement in front of the loop and the last one in it set the same field"""
        if not out or not node.body or out[-1].kind != "s" or node.body[-1].kind != "s":
            return
        a, b = out[-1].at, node.body[-1].at
        if not a.kind == b.kind == "store" or (a.area, a.off, a.idx, len(a.cells)) != (b.area, b.off, b.idx, len(b.cells)) or a.q or b.q:
            return
        x, y = content(b.cells)[0], content(a.cells)[0]
        while x is not None and x[0] in ("r10", "abs"):
            x = x[1]
        if x is None or y is None or x[0] not in ("+", "-") or x[1][0] != "f" or x[1][1:3] != (b.area, b.off) or x[1][4:] != (len(b.cells), b.idx):
            return
        node.vary = x[1], y, x[2] if x[0] == "+" else v.neg(x[2])
        a.last = b.last
        node.at = a
        out.pop()
        node.body.pop()

    def prepare(self) -> Shape:
        self.para_set = set(self.para)
        self.backs: dict[int, list[int]]
        self.entered: dict[int, list[int]]
        self.backs, self.entered = {}, {}
        cuts = self.para + [len(self.items)]
        self.far = {self.index(o) for it in self.items if it.kind == "cics" for o in getattr(it, "places", ())}
        for n, it in enumerate(self.items):
            if it.kind in ("io", "depending"):
                for w in it.places if it.kind == "depending" else it.out.values():
                    if w is not None:
                        self.entered.setdefault(self.index(w), []).append(n)
                        if it.kind == "depending":
                            self.far.add(self.index(w))
            if it.kind == "jump":
                t = self.target(it)
                if t is None:
                    continue
                self.entered.setdefault(t, []).append(n)
                if t <= n:
                    self.backs.setdefault(t, []).append(n)
                if bisect.bisect_right(cuts, t) != bisect.bisect_right(cuts, n):
                    self.far.add(t)  # reached from another paragraph
        self.doors = sorted(self.far | set(self.entered))
        self.rows: dict[
            int, tuple[int, dict[int, int]]
        ] = {}  # branch with a condition -> (the last one of those that stand together, {target: the last of them that goes there})
        for n in range(len(self.items) - 1, -1, -1):
            it = self.items[n]
            t = self.target(it) if it.kind == "jump" and it.cond is not None else None
            if t is not None:
                self.rows[n] = self.rows.get(n + 1) or (n, {})
                self.rows[n][1].setdefault(t, n)
        return self


def either(a: Expr, b: Expr) -> Expr:
    return ("or",) + (a[1:] if a[0] == "or" else (a,)) + (b[1:] if b[0] == "or" else (b,))


def both(a: Expr, b: Expr) -> Expr:
    return ("and",) + (a[1:] if a[0] == "and" else (a,)) + (b[1:] if b[0] == "and" else (b,))
