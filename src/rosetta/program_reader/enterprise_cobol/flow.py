# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Follow the registers through a program: which area each operand lies in, where each branch goes.

A value is ('p', area, offset) for an address, ('n', number) for a constant, ('cell', area, offset) for the content of a word that is
not an address known beforehand, or None. Areas: 'M' the module itself, 'TGT', 'DSA', 'LIB' the runtime's vector, 'PARM' the parameter list,
('A', n) an area that the runtime got for the program, ('L', n) an item of the LINKAGE SECTION, ('B', cell) a record reached through a cell."""

from __future__ import annotations

import bisect
import collections
import heapq
from typing import TYPE_CHECKING, Any

from rosetta.program_reader.enterprise_cobol import disasm
from rosetta.program_reader.enterprise_cobol.limit import TimeUp

if TYPE_CHECKING:
    from rosetta.program_reader.enterprise_cobol.disasm import Ins
    from rosetta.program_reader.enterprise_cobol.program import Program
    from rosetta.program_reader.enterprise_cobol.values import Expr


STOP_RUN = 0x224  # place of this routine in the table of the runtime: it never comes back


def stored(k: Ins) -> range:
    """offsets in the work storage that an instruction writes to"""
    b, d, x = (k.b2, k.d2, k.x) if k.fmt[:2] in ("RX", "RS", "SH") else (k.b1, k.d1, 0)
    return range(d, d + (k.raw.length or k.l1 or 1)) if b == 13 and not x and d is not None else range(0)


def led(a: Any, off: int) -> Expr:
    """the address of a place in the module or in an area"""
    return "p", a if a == "M" else ("A", a) if a else "TGT", off


class Flow:
    def __init__(self, p: Program) -> None:
        self.p = p
        self.t = p.t
        self.ins: dict[int, Ins] = {}  # offset -> instruction
        self.order: list[int] = []
        self.states: dict[int, dict[str, Any]] = {}  # offset of a block -> registers at its start
        self.targets: dict[int, Any] = {}  # offset of a branch -> where it goes
        self.returns: dict[int, set[int]] = {}  # save cell -> places to which a PERFORM returns
        self.exits: dict[int, dict[int, dict[Any, Any]]] = {}  # save cell -> offsets of the branches that leave by it
        self.saves: Any = {}  # where a PERFORM comes back to -> the registers that were saved in front of it
        self.first: dict[int, int] = {}  # save cell -> where the paragraph's end leads when nobody performs it
        self.tables: dict[int, list[int]] = {}  # offset of a computed branch -> the branches it can go to
        self.calls: dict[int, dict[str, list[Any]]] = {}  # where a PERFORM returns -> registers when it was made
        self.unknown: list[tuple[int, str]] = []
        p.using = {}  # parameter -> item of the LINKAGE SECTION
        self.decode()
        spots = collections.Counter(d for k in self.ins.values() if "s" in k.facts for d in stored(k))
        self.once = {k.d2 for k in self.ins.values() if k.op == "ST" and k.b2 == 13 and not k.x and all(spots[k.d2 + i] == 1 for i in range(4))}
        self.fixed: dict[int, Expr] = {}  # offset in the work storage -> the address that the start of the program puts there for good

    def decode(self) -> None:
        p = self.p
        o = min(p.code, p.main)
        while o < p.end:
            k = disasm.one(p.m, o)
            if k is not None and self.unknown and p.m.hides(o, k.size):
                k = None  # behind bytes that are no instruction, this can be the value of a key word
            if k is None or o + k.size > p.end:
                if any(self.t[o : p.end]):
                    self.unknown.append((o, "bytes that are no instruction"))
                    o += 2
                    continue
                break
            self.ins[o] = k
            self.order.append(o)
            o += k.size

    # ---- values
    def cell(self, state: dict[str, Any], area: Expr | str, off: int) -> Any:
        """The word at an address."""
        p = self.p
        key = (area, off)
        if key in state["mem"]:
            found: Expr | None = state["mem"][key]
            return found
        if area == "M":
            v = p.word(off) if off >= 0 and off + 4 <= len(self.t) else 0
            if off in p.m.relocs:
                return ("ext", p.m.names[off]) if off in p.m.names else led(*p.lead(v & 0x7FFFFFFF))
            return ("n", v)
        if area == "TGT":
            if off == 0x5C:
                return ("p", "LIB", 0)
            if off == 0x80:
                return ("p", "CAA", 0)
            if off in p.cells:
                return led(*p.cells[off])
            if off in p.linkage:
                return ("p", ("L", p.linkage[off]), 0)
            return ("p", ("B", off), 0) if off >= p.blw - 4 else ("cell", area, off)
        if area == "LIB":
            return ("slot", off)
        if area == "PARM":
            return ("p", ("ARG", off // 4 + 1), 0)
        if isinstance(area, tuple) and area[0] == "A" and off in p.words.get(area[1], {}):
            return led(*p.words[area[1]][off])
        return self.fixed.get(off, ("cell", area, off)) if area == "DSA" else ("cell", area, off)

    def ea(self, regs: list[Any], b: int, d: int, x: int = 0) -> Expr | None:
        """Area and offset of an operand, or None."""
        if not b and not x:
            return ("ABS", d)
        v = regs[b] if b else regs[x]
        w = regs[x] if b and x else None
        if b and x:
            if v and w and v[0] == "p" and w[0] == "n":
                return v[1], v[2] + w[1] + d
            if v and w and v[0] == "n" and w[0] == "p":
                return w[1], v[1] + w[2] + d
            return None
        if v and v[0] == "p":
            return v[1], v[2] + d
        return None

    def step(self, k: Ins, st: dict[str, Any]) -> None:
        """What one instruction does to the registers (addresses only)."""
        r, op = st["r"], k.op

        def mine() -> dict[Expr, Any]:  # states share their memory until one of them writes
            if not st.get("own"):
                st["mem"], st["own"] = dict(st["mem"]), True
            found: dict[Expr, Any] = st["mem"]
            return found

        def kill(area: Expr | str, off: int, n: int) -> None:
            mem = st["mem"]
            keys = (
                [q for q in ((area, o) for o in range(off - 3, off + n)) if q in mem]
                if n < len(mem)
                else [q for q in mem if q[0] == area and q[1] < off + n and q[1] + 4 > off]
            )
            if keys:
                mem = mine()
                for q in keys:
                    del mem[q]

        if op in ("LR", "LTR"):
            r[k.r1] = r[k.r2]
        elif op == "LA":
            e = self.ea(r, k.b2, k.d2, k.x)
            r[k.r1] = None if e is None else ("n", e[1]) if e[0] == "ABS" else ("p",) + e
        elif op == "L" or op == "ICM" and k.r2 == 15:
            e = self.ea(r, k.b2, k.d2, k.x or 0)
            r[k.r1] = self.cell(st, *e) if e and e[0] != "ABS" else None
        elif op == "ST":
            e = self.ea(r, k.b2, k.d2, k.x)
            if e:
                kill(e[0], e[1], 4)
                if e[0] == "TGT" and e[1] in self.p.record:
                    r[k.r1] = self.cell(st, *e)  # a new record: the cell and the register lead to it
                elif e[0] == "TGT" and e[1] in self.p.linkage and (r[k.r1] is None or r[k.r1][0] != "p" or r[k.r1][1][0] == "ARG"):
                    if r[k.r1] and r[k.r1][0] == "p":
                        self.p.using[r[k.r1][1][1]] = self.p.linkage[e[1]]
                    r[k.r1] = ("p", ("L", self.p.linkage[e[1]]), 0)
                elif e[0] in ("DSA", "TGT") and not (e[0] == "DSA" and e[1] in self.first):
                    mine()[e] = w = r[k.r1]
                    if e[0] == "DSA" and e[1] in self.once and self.p.main <= k.at < self.p.main + 0x100 and w and w[0] == "p":
                        self.fixed[e[1]] = w
        elif op in ("STM", "LM"):
            e = self.ea(r, k.b2, k.d2)
            i, o = k.r1, e[1] if e else 0
            while True:
                if op == "LM":
                    r[i] = self.cell(st, e[0], o) if e else None
                elif e and e[0] == "DSA":
                    kill("DSA", o, 4)
                    mine()[("DSA", o)] = r[i]
                if i == k.r2:
                    break
                i, o = (i + 1) & 15, o + 4
        elif op == "MVC":
            e, f = self.ea(r, k.b1, k.d1), self.ea(r, k.b2, k.d2)
            if e and e[0] in ("DSA", "TGT"):
                got = {}
                if f and f[0] in ("DSA", "TGT", "M") and k.l1 % 4 == 0 and not e[1] % 4:
                    for i in range(0, k.l1, 4):
                        w = self.cell(st, f[0], f[1] + i)
                        if e[0] == "DSA" and f[0] == "M" and w[:2] == ("p", "M"):
                            self.first[e[1] + i] = w[2]
                        if e[0] != "DSA" or e[1] + i not in self.first:  # where a paragraph returns to is kept by its cell, not in every state
                            got[(e[0], e[1] + i)] = w
                kill(e[0], e[1], k.l1)
                if got:
                    mine().update(got)
        elif op in ("BALR", "BASR"):
            if k.r2 == 0:
                r[k.r1] = ("p", "M", k.at + k.size)
            else:
                stack = r[15] == ("cell", "CAA0", 0x300)  # the entry code asks for more stack
                for i in (0, 1, 14, 15, k.r1):
                    r[i] = None
                if stack:
                    r[15] = ("p", "DSA", 0)
        elif op in ("SLR", "SR"):
            r[k.r1] = ("n", 0) if k.r1 == k.r2 else None
        elif k.fmt in ("SS1", "SS2", "SRP", "SI"):
            if op not in ("CLC", "CLI", "TM", "CP", "TRT"):
                e = self.ea(r, k.b1, k.d1)
                if e:
                    kill(e[0], e[1], k.l1 or 1)
            if op in ("TRT", "EDMK"):
                r[1] = None
            if op == "TRT":
                r[2] = None
        elif op in ("STH", "STC", "STCM", "STD", "STE", "CVD"):
            e = self.ea(r, k.b2, k.d2, k.x or 0)
            if e:
                kill(e[0], e[1], {"STH": 2, "STC": 1, "STE": 4}.get(op, 8))
        elif op in ("MVCL", "CLCL", "MR", "DR", "M", "D", "SLDA", "SRDA", "SLDL", "SRDL", "MVCLE", "CLCLE"):
            r[k.r1] = r[k.r1 + 1 & 15] = None
            if op in ("MVCL", "CLCL", "MVCLE", "CLCLE"):
                r[k.r2] = r[k.r2 + 1 & 15] = None
        elif op in ("BC", "BCR", "BRC", "CR", "CLR", "C", "CL", "CH", "CLM", "SPM", "CHI") or op[0] in "ACDHLMS" and op in FLOATS:
            pass
        elif op in ("AR", "ALR"):
            r[k.r1] = add(r[k.r1], r[k.r2])
        elif op in ("A", "AL", "S", "SL", "AH", "SH"):
            e = self.ea(r, k.b2, k.d2, k.x)
            c: Any = None
            if e and e[0] == "M" and 0 <= e[1] <= len(self.t) - 4:
                c = self.p.word(e[1]) if op[-1] != "H" else self.p.halfword(e[1])
                c = ("n", c if op[0] == "A" else -c)
            r[k.r1] = add(r[k.r1], c)
        elif op == "EX":
            i = self.executed(k, r)
            if i is not None and i.fmt in ("SS1", "SS2"):
                e = self.ea(r, i.b1, i.d1)
                if e:
                    kill(e[0], e[1], 256)
        elif k.r1 is not None and k.r1 < 16:
            r[k.r1] = None

    def executed(self, k: Any, r: Any) -> Any:
        e = self.ea(r, k.b2, k.d2, k.x)
        return disasm.one(self.p.m, e[1]) if e and e[0] == "M" else None

    def goes(self, k: Ins, st: dict[str, Any]) -> tuple[Any, ...]:
        """(targets, falls through)."""
        op = k.op
        if op in ("BC", "BCT", "BXH", "BXLE"):
            if op == "BC" and k.r1 == 0:
                return [], True
            e = self.ea(st["r"], k.b2, k.d2, k.x or 0)
            return [e[1] if e and e[0] == "M" else None], op != "BC" or k.r1 != 15
        if op in ("BRC", "BRCT"):
            return [k.target], op == "BRCT" or k.r1 != 15
        if op == "BCR" and k.r1 and k.r2:
            return ["reg"], k.r1 != 15
        if op in ("BALR", "BASR") and k.r2 and st["r"][k.r2] == ("slot", STOP_RUN):
            return [], False
        return [], True

    def table(self, o: int, k: Ins, r: list[Any]) -> list[int] | None:
        """the branches of GO TO ... DEPENDING ON: the number is compared with the highest one and multiplied by the size of an entry"""
        base = next((w for w in (r[k.b2] if k.b2 else None, r[k.x] if k.x else None) if w and w[0] == "p" and w[1] == "M"), None)
        i = bisect.bisect_left(self.order, o)
        size = n = None
        for q in reversed(self.order[max(i - 9, 0) : i]):
            a = self.ins[q]
            if a.op == "SLL" and size is None:
                size = 1 << a.d2
            elif a.op in ("CH", "C") and n is None:
                e = self.ea(r, a.b2, a.d2, a.x)
                if e and e[0] == "M" and 0 <= e[1] <= len(self.t) - 4:
                    n = self.p.halfword(e[1]) if a.op == "CH" else self.p.word(e[1])
        if base is None or size not in (4, 8) or not n or not 0 < n < 1000:
            return None
        return [base[2] + k.d2 + size * i for i in range(n)]

    def run(self, entries: list[tuple[int, dict[Any, Any]]]) -> None:
        """entries: [(offset, registers)]"""
        work: list[Any] = []
        self.alive: set[int] | None = None  # places that a path leads to
        self.tally: list[collections.Counter[Any]] | None = None
        self.open: list[tuple[int, int]] = []  # (number of the cell, place behind a PERFORM) not known to be reached
        self.nth: dict[int, int] = {}  # cells in their order
        self.over: dict[int, list[Any]] = {}  # registers at the end of what stands in front of a place and does not go on there
        for o, regs in entries:
            r: list[Any] = [None] * 16
            for i, v in regs.items():
                r[i] = v
            self.join(o, {"r": r, "mem": {}}, work)
        self.visited: set[int]
        self.dead: list[int]
        self.visited, self.dead = set(), []
        self.steps, self.most, self.cut_short = 0, 200 * len(self.ins) + 100000, False
        try:
            self.follow(work)
        except TimeUp:
            self.cut_short = True

    def follow(self, work: list[int]) -> None:
        self.drain(work)
        places = [o for o in reversed(self.order) if o >= self.p.main]  # from the last one to the first
        while True:  # code that nothing leads to is shown as well
            while self.open and self.open[0][1] in self.states:
                heapq.heappop(self.open)
            if self.open:  # behind a PERFORM that never comes back
                behind = self.open[0][1]
                st = self.calls[behind]
                r = [None if i in (0, 1, 14, 15) else w for i, w in enumerate(st["r"])]
                self.join(behind, {"r": r, "mem": {}}, work)
            else:
                self.alive = self.alive or set(self.states)
                while places and (places[-1] in self.visited or self.ins[places[-1]].op in ("BC", "BCR") and not self.ins[places[-1]].r1):
                    places.pop()
                if not places:
                    break
                left = places[-1]
                self.dead.append(left)
                self.join(left, {"r": self.common(left), "mem": {}}, work)
            self.drain(work)

    def common(self, at: int) -> list[Any]:
        """Registers for a paragraph that nothing goes to. The compiler goes through the text once and still counts on what stands in front;
        else those that hold the same everywhere, and for the base of the code the one that reaches this place."""
        if at in self.over:
            return [None if i in (0, 1, 14, 15) else w for i, w in enumerate(self.over[at])]
        out: list[Any] = [None] * 16
        if self.tally is None:  # counted once; join() keeps the numbers right
            seen = [st["r"] for o, st in self.states.items() if o > self.p.main]
            self.tally = [collections.Counter(r[i] for r in seen if r[i] is not None) for i in range(16)]
        for i in range(2, 14):
            got = self.tally[i]
            if len(got) == 1 or got and i in (9, 10, 12, 13) and got.most_common(1)[0][1] * 2 > sum(got.values()):
                out[i] = got.most_common(1)[0][0]  # 12 is another one for the time of a call
            elif got and i in (11, 12):
                near = [v for v in got if v[0] == "p" and v[1] == "M" and v[2] <= at < v[2] + 4096]
                out[i] = near[0] if len(near) == 1 else None
        return out

    def drain(self, work: list[int]) -> None:
        n = 0
        while work:
            o = heapq.heappop(work)
            while work and work[0] == o:
                heapq.heappop(work)
            if self.steps + n > self.most:
                raise TimeUp
            self.p.limit.check()
            st = self.states[o]
            st = {"r": list(st["r"]), "mem": st["mem"]}
            last, kept = {}, False
            while o in self.ins:
                n += 1
                k = self.ins[o]
                self.visited.add(o)
                if k.op == "ST":  # a PERFORM leaves the address to return to
                    v, e = st["r"][k.r1], self.ea(st["r"], k.b2, k.d2, k.x)
                    if v and v[0] == "p" and v[1] == "M" and e and e[0] == "DSA" and self.p.code <= v[2] < self.p.end:
                        got = self.returns.setdefault(e[1], set())
                        self.calls.setdefault(v[2], {"r": list(st["r"])})
                        save = {q: w for q, w in st["mem"].items() if q[0] == "DSA" and 0x90 <= q[1] < 0xC4} if kept else None
                        nth = self.nth.setdefault(e[1], len(self.nth))
                        if v[2] not in got or self.saves.get(v[2]) != save:
                            if v[2] not in got:
                                heapq.heappush(self.open, (nth, v[2]))
                            got.add(v[2])
                            self.saves[v[2]] = save
                            for x in list(self.exits.get(e[1], {}).values()):
                                self.join(v[2], self.back(v[2], x), work)
                if k.op == "STM" and (k.r1, k.r2, k.d2) == (14, 10, 0x90) and st["r"][k.b2] == ("p", "DSA", 0):
                    kept = True
                if k.op == "L" and k.b2 and not k.x and st["r"][k.b2] == ("p", "DSA", 0):
                    last[k.r1] = k.d2
                elif k.r1 is not None and k.fmt in ("RR", "RX", "RS", "RSM", "SH") and k.op not in ("BC", "BCR", "ST", "STM", "C", "CL", "CR", "CH"):
                    last.pop(k.r1, None)
                to, falls = self.goes(k, st)
                self.step(k, st)
                nxt = o + k.size
                for q in to:
                    if q == "reg":
                        v, cell = st["r"][k.r2], last.get(k.r2)
                        if cell is not None:
                            self.exits.setdefault(cell, {})[o] = {"r": list(st["r"]), "mem": st["mem"]}
                            st["own"] = False
                            self.targets[o] = ("cell", cell)
                            for y in list(self.returns.get(cell, ())):
                                self.join(y, self.back(y, st), work)
                            if cell in self.first:
                                self.join(self.first[cell], st, work)
                        elif v and v[0] == "p" and v[1] == "M":
                            self.targets[o] = v[2]
                            self.join(v[2], st, work)
                        else:
                            self.targets[o] = None
                    elif q is None:
                        self.targets[o] = None
                        rows = self.table(o, k, st["r"]) if k.op == "BC" and k.r1 == 15 else None
                        if rows:
                            self.tables[o] = rows
                            for y in rows:
                                self.join(y, st, work)
                    else:
                        self.targets[o] = q
                        self.join(q, st, work)
                if not falls:
                    self.over[nxt] = list(st["r"])
                    break
                o = nxt
                if to or o in self.states:
                    self.join(o, st, work)
                    break
        self.steps += n

    def back(self, at: Any, st: dict[str, Any]) -> dict[str, Any]:
        """The state behind a PERFORM: the registers saved in front of it (STM 14,10) are loaded again behind it, whoever else performs the paragraph."""
        save = self.saves.get(at)
        if save is None:
            return st
        mem = {q: w for q, w in st["mem"].items() if q[0] != "DSA" or not 0x90 <= q[1] < 0xC4}
        mem.update(save)
        return {"r": st["r"], "mem": mem}

    def join(self, o: Any, st: dict[str, Any], work: list[int]) -> None:
        if self.alive and o in self.alive:  # what no path leads to says nothing about the rest
            return
        old = self.states.get(o)
        if old is None:
            self.states[o] = {"r": list(st["r"]), "mem": st["mem"]}
            st["own"] = False
            heapq.heappush(work, o)
            if self.tally and o > self.p.main:
                for got, w in zip(self.tally, st["r"], strict=False):
                    if w is not None:
                        got[w] += 1
            return
        changed = False
        for i in range(16):
            if old["r"][i] is not None and old["r"][i] != st["r"][i]:
                if self.tally and o > self.p.main:
                    self.tally[i][old["r"][i]] -= 1
                    if not self.tally[i][old["r"][i]]:
                        del self.tally[i][old["r"][i]]
                old["r"][i] = None
                changed = True
        if old["mem"] is not st["mem"] and old["mem"] != st["mem"]:
            mem = st["mem"]
            lost = [q for q, w in old["mem"].items() if mem.get(q) != w]
            if lost:
                old["mem"] = dict(old["mem"])
                for q in lost:
                    del old["mem"][q]
                changed = True
        if changed:
            heapq.heappush(work, o)


FLOATS = {
    "LE",
    "LD",
    "LER",
    "LDR",
    "LTDR",
    "LTER",
    "LCDR",
    "LCER",
    "LPDR",
    "LPER",
    "LNDR",
    "LNER",
    "LRDR",
    "LRER",
    "AD",
    "SD",
    "MD",
    "DD",
    "AE",
    "SE",
    "ME",
    "DE",
    "AW",
    "AU",
    "SW",
    "SU",
    "ADR",
    "SDR",
    "MDR",
    "DDR",
    "AER",
    "SER",
    "MER",
    "DER",
    "AWR",
    "AUR",
    "SWR",
    "SUR",
    "HDR",
    "HER",
    "MXR",
    "MXD",
    "MXDR",
    "AXR",
    "SXR",
    "SQDR",
    "SQER",
    "CD",
    "CE",
    "CDR",
    "CER",
}


def add(a: Expr | None, b: Any) -> Expr | None:
    if a and b:
        if a[0] == "n" and b[0] == "n":
            return ("n", a[1] + b[1])
        if a[0] == "p" and b[0] == "n":
            return ("p", a[1], a[2] + b[1])
        if a[0] == "n" and b[0] == "p":
            return ("p", b[1], b[2] + a[1])
    return None
