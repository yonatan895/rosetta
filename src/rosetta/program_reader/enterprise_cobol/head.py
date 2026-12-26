# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What stands in front of the statements: program, options, files, names, data with first values, and what is missing by the compiler's own account."""

from __future__ import annotations

import bisect
import itertools
import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from rosetta.program_reader.enterprise_cobol import cics
from rosetta.program_reader.enterprise_cobol.known import Known
from rosetta.program_reader.enterprise_cobol.render import number_in, reads_next
from rosetta.program_reader.enterprise_cobol.shape import merge
from rosetta.program_reader.enterprise_cobol.values import printable

if TYPE_CHECKING:
    from rosetta.program_reader.enterprise_cobol.lift import Item, Lift
    from rosetta.program_reader.enterprise_cobol.program import Program
    from rosetta.program_reader.enterprise_cobol.render import Text
    from rosetta.program_reader.enterprise_cobol.values import Expr


# options and features of the open programs from which the patterns were learned; code made with any other one is read by the same rules, untried
TRIED = {
    "ADV",
    "APOST",
    "AWO",
    "DATA(31)",
    "DBCS",
    "DECK",
    "DUMP",
    "DYNAM",
    "LIB",
    "LIST",
    "MAP",
    "NUM",
    "OBJECT",
    "OFFSET",
    "OUTDD",
    "RENT",
    "SEQUENCE",
    "SOURCE",
    "TERM",
    "TRUNC(STD)",
    "TRUNC(BIN)",
    "VBREF",
    "WORD",
    "XREF",
    "ZWB",
    "ADATA",
    "NAME",
}
UNTRIED = {
    "altered GO TO",
    "I-O ERROR declarative",
    "DECIMAL-POINT IS COMMA",
    "DEBUGGING declarative",
    "segmentation",
    "CALL ON OVERFLOW",
    "CALL ADDRESS OF",
    "CLOSE REEL",
    "DBCS literal",
    "nested program",
    "INITIAL",
    "COMMON",
    "EXTERNAL",
    "RECURSIVE",
}
OWN = [
    "ACCEPT",
    "CALL",
    "CANCEL",
    "CLOSE",
    "DELETE",
    "DISPLAY",
    "IF",
    "INSPECT",
    "MERGE",
    "MOVE",
    "OPEN",
    "PERFORM",
    "READ",
    "RELEASE",
    "RETURN",
    "REWRITE",
    "SORT",
    "START",
    "STOP",
    "STRING",
    "UNSTRING",
    "WRITE",
    "INVOKE",
    "XML",
    "ALTER",
    "ENTRY",
    "SEARCH",
]
STANDS = {"MOVE": ("MOVE", "ACCEPT"), "STOP": ("STOP",), "SEARCH": ()}


def untried(p: Program) -> list[str]:
    have = set(p.options)
    out = [o for o in p.options if o not in TRIED]
    if "DATA(31)" not in have:
        out.append("DATA(24)")
    if not have & {"TRUNC(STD)", "TRUNC(BIN)"}:
        out.append("TRUNC(OPT)")
    return out + [o for o in p.other if o in UNTRIED]


def program(p: Program) -> list[str]:
    out = [f"PROGRAM {p.name}   {p.compiler} {p.release}   compiled {p.compiled}", "OPTIONS {}".format(" ".join(p.options))]
    if p.base:
        out.append(
            f"PLACE at {p.base:04X} of the load module: offsets here are from the start of the program, those from the start of the module are {p.base:04X} higher"
        )
    new = [o for o in untried(p) if o != "OPTIMIZE"]
    if p.optimized:
        out.append(
            "? OPTIMIZE lets the compiler put performed paragraphs in line and move, merge or leave out statements: their order and paragraphs can differ "
            "from the source. This reader has learned it from one program by compiler 2.2 only: check the statements that matter"
        )
    if new:
        out.append("? TRIED on one program at most with {}: check the statements that matter".format(", ".join(new)))
    for g in p.gaps:
        out.append(f"? {g}")
    return out


def counts(p: Program, body: list[str]) -> list[str]:
    """the compiler's own numbers against the text"""
    lines = [x for x in body if re.match(r"[0-9A-F]{4,} ", x)]
    out = [f"STATEMENTS  the compiler counted {p.n_proc}; {len(lines)} lines shown, {sum(x.endswith('?') for x in lines)} of them with ?"]
    shown = set(re.findall(r"[A-Z][A-Z-]+", re.sub(r"'(?:[^']|'')*'", "", "\n".join(body))))
    lost = [w for w in p.verbs if w in OWN and not any(x in shown for x in STANDS.get(w, (w,)))]
    out.append("VERBS IN IT  " + " ".join(w for w in p.verbs if not w.startswith("END-")))
    if any("EXEC CICS" in x or "EXEC SQL" in x for x in body):
        lost = [w for w in lost if w != "CALL"]  # what the translator makes of EXEC
    if lost:
        strange = sorted(set(re.findall(r"CALL runtime routine ([0-9A-F]+)\b", "\n".join(body))))
        out.append(
            "? NOT FOUND in the text although the program has them: {}{}".format(
                " ".join(lost), "; perhaps the calls of runtime routine {}".format(" ".join(strange)) if strange else ""
            )
        )
    return out


def files(l: Lift, t: Text, items: list[Item]) -> list[str]:
    used: dict[str, list[str]]
    p, out, used = l.p, [], {}
    for i in items:
        there = i.files if i.kind in ("open", "close") else [(i.file, i.verb + (" NEXT" if reads_next(i) else ""))] if i.kind == "io" else []
        for f, w in there:
            w = "CLOSE" if i.kind == "close" else "OPEN " + (w or "?") if i.kind == "open" else w
            if f is not None and w not in used.setdefault(f.dd, []):
                used[f.dd].append(w)
    vsam = [u.split()[1] for u in p.uses if u.startswith("VSAM")]

    def place(cell: int, off: int, n: int) -> str:
        if cell in p.record:
            f: Any
            f, base = p.record[cell]
            return t.field(("f", "F:" + f.dd, base + off - f.record[1], "X", n, ()))
        w = l.f.cell({"mem": {}}, "TGT", cell)
        f = l.field(("p", w[1], w[2] + off, ()), "X", n) if w and w[0] == "p" else None
        return t.field(f) if f else "?"

    for f in p.files:
        kind = f.kind or (vsam[0] + " ?" if len(vsam) == 1 else "organisation ?")
        s: Any = f"FILE F:{f.dd}  {f.name}  {kind}"
        if f.access and f.kind != "sequential":
            s += f" ACCESS {f.access.upper()}"
        dcb = f.kind == "sequential" and f.recfm
        s += f"  record {f.longest - (4 if dcb and 'V' in dcb else 0) - (1 if dcb and 'A' in dcb else 0)}"
        if dcb:
            s += f" (RECFM {dcb} LRECL {f.longest})"
        if f.depending:
            s += "  VARYING DEPENDING ON " + t.field(("f", *f.depending[:2], "B", f.depending[2], ()))
        for n, c, off in f.keys:
            s += f"  KEY {place(c, off, n)}"
        if f.status:
            s += f"  STATUS {place(f.status[0], f.status[1], 2)}"
        out.append(s + ("  USED: {}".format(", ".join(used[f.dd])) if f.dd in used else "  not used"))
    for s in l.sorts.values():
        out.append(
            f"FILE F:{s.dd}  sort file  record {s.longest - s.front}{('  VARYING DEPENDING ON ' + t.field(s.length) if s.length and s.length[0] == 'f' else '')}"
        )
    t.doubt = False
    return out


def areas(l: Lift) -> list[str]:
    out = []
    using = {n: i for i, n in l.p.using.items()} if getattr(l.p, "using", None) else {}
    if l.own:
        out.append(
            "AREA W+000 to W+{:03X}  fields of the CICS translator{}".format(
                l.own - 1, "" if l.translator == "680" else f" ? (so with release 680, this is {l.translator})"
            )
        )
    for n, i in sorted(using.items()):
        what = f"parameter {i} of USING"
        if l.eib:
            what = {1: "DFHEIBLK, the block that CICS keeps for the task", 2: "DFHCOMMAREA"}.get(i, what)
        out.append(f"AREA L{n}  {what}")
    return out


def sql(l: Lift, items: list[Item], t: Text) -> list[Any]:
    """the DBRMs that the statements want, and the one that was given"""
    out = []
    blocks = [i.sql for i in items if i.kind == "sql" and i.sql.ok]
    for name, token in sorted({(b.name, b.token) for b in blocks}):
        out.append(f"SQL  DBRM {name}  consistency token {token.hex().upper()}  {sum((b.name, b.token) == (name, token) for b in blocks)} calls")
    for a, e in l.setup:
        out.append(f"ADDRESSES FOR SQL are filled in at {a - l.p.base:04X} to {e - l.p.base:04X} (code of the precompiler, not shown)")
    return out


def broken(l: Lift) -> list[Any]:
    out = ["? THE FLOW was not followed to its end, the program is too large: addresses can be wrong, no statement is sure"] if l.f.cut_short else []
    over = f"? THE TIME of {round(l.p.limit.seconds, 2):g} seconds was over: "
    if l.late is not None:
        out.append(f"{over}from {l.late - l.p.base:04X} on nothing was read, the code stands as instructions; first values of the data may be missing")
    if l.flat is not None:
        out.append(f"{over}from {l.flat - l.p.base:04X} on every branch stands as GO TO")
    if l.rest is not None:
        out.append(f"{over}from {l.rest - l.p.base:04X} on the code stands as instructions")
    if l.untold:
        out.append(f"{over}{l.untold} fields are missing in the table of the data")
    return out + (
        ["? THE READER FAILED in a rule of its own at {}: shown as instructions".format(" ".join(f"{o - l.p.base:04X}" for o in sorted(set(l.broken))))]
        if l.broken
        else []
    )


def unseen(l: Lift) -> list[Any]:
    out = []
    for w, at in l.unseen.items():
        where = [f"{o - l.p.base:04X}" for o in sorted(set(at))]
        out.append(
            "? FROM THE BOOK, NOT SEEN in a program with its source: {}, at {}".format(
                w, " ".join(where[:12]) + (f" and {len(where) - 12} more" if len(where) > 12 else "")
            )
        )
    return out


def value(t: Text, b: bytes, kind: str) -> str:
    if kind in "PZB":
        w = number_in(b, kind)
        if w is not None:
            return str(w)
    if len(b) > 160 and len(set(b)) > 1:
        return t.literal(bytes(b[:120])) + " ..."
    return t.literal(bytes(b))


def fields(x: Any) -> list[Expr]:
    """every field in a value of whatever form"""
    out: list[Expr]
    out, left = [], [x]
    while left:
        x = left.pop()
        if isinstance(x, tuple) and len(x) == 6 and x[0] == "f":
            out.append(x)
        elif isinstance(x, dict):
            left += x.values()
        elif isinstance(x, (list, tuple)):
            left += x
    return out


REACH = 1 << 31  # of a write whose length is not known: all that stands behind its beginning


def writes(l: Lift, items: list[Item]) -> Iterator[tuple[Item | None, str, int, int, tuple[Any, ...]]]:
    """(statement, area, offset, length, subscripts) for all that a statement writes or gives away; no statement: what the runtime sets"""
    for i in items:
        if i.kind == "store":
            yield i, i.area, i.off, len(i.cells), i.idx
            for p in {c[0][1] for c in i.cells if c and isinstance(c[0], tuple) and c[0][0] in ("w", "W") and c[0][1] and c[0][1][0] == "p"}:
                w = l.area(p)  # whose address stands somewhere can change under another name
                if w:
                    yield i, w[0], w[1], 0, ()
        elif i.kind == "long":
            yield i, i.area, i.off, i.n[1] if i.n[0] == "n" else 0, i.idx
        elif i.kind == "cics":
            for f, n in cics.written(i):
                yield i, f[1], f[2], n, f[5]
        elif i.kind not in ("display", "jump", "perform", "stop", "exit", "leave", "depending"):
            q = [getattr(i, "to", None)] if i.kind == "address" else []
            w = l.area(i.value) if i.kind == "address" and i.value and i.value[0] == "p" else None
            if w:
                yield i, w[0], w[1], 0, ()
            for f in fields([q, vars(i), i.sql.given + i.sql.used if i.kind == "sql" and i.sql.ok else ()]):
                yield i, f[1], f[2], f[4], f[5]
            if i.kind == "io" and i.verb in ("READ", "RETURN") and i.file is not None:
                yield i, "F:" + i.file.dd, 0, 0, ()
            for file in [f for f, _ in i.files] if i.kind in ("open", "close") else [i.file] if i.kind == "io" else []:
                w = file is not None and file.status and spot(l, *file.status)
                if w:
                    yield i, w[0], w[1], 2, ()
            if i.kind == "sql" and i.sql.ok and i.sql.sqlca:
                yield i, i.sql.sqlca[1], i.sql.sqlca[2], 136, ()
    for file in l.p.files:
        w = file.status and spot(l, *file.status)
        if w:
            yield None, w[0], w[1], 2, ()
        if file.depending:
            yield None, file.depending[0], file.depending[1], 4, ()
    for s in l.sorts.values():
        for f in fields(s.length):
            yield None, f[1], f[2], f[4], f[5]


def meets(o: int, size: int, idx: tuple[Any, ...], off: int, n: int, reach: int) -> bool:
    """can a write of size bytes at o, with subscripts, touch the n bytes at off? reach: how far a write of unknown length is taken to go"""
    steps = [x[1] for x in idx if x[0][0] != "len"]
    size = size if size and len(steps) == len(idx) else reach
    step = min((abs(s) for s in steps if s), default=0)
    if not step:
        return off + n > o and off < o + size
    return off + n > o and off < o + reach and ((off - o) % step < size or (o - off) % step < n)


def understood(l: Lift, items: list[Item]) -> bool:
    """False if something may write anywhere: what is not understood, a program inside this one, a field that a file names for a use not known here"""
    p = l.p
    return not (
        any(i.kind == "?" or i.kind in ("call", "cics", "sql") and i.q for i in items)
        or "nested program" in p.other
        or "VSAM relative" in p.uses
        or any(f.more for f in p.files)
    )


class Written:
    """What the program's statements write or give away. A field that nothing here touches keeps its first value."""

    def __init__(self, l: Lift, items: list[Item]) -> None:
        self.whole: dict[str, list[Any]]
        self.rows: dict[str, set[tuple[Any, ...]]]
        self.whole, self.rows = {}, {}  # area -> [(start, end)]; area -> {(offset, length, distance between entries)}
        self.sure = understood(l, items)
        for _, area, off, n, idx in writes(l, items):
            self.add(area, off, n, idx)
        for area, q in self.whole.items():
            out: list[list[int]] = []
            for a, b in sorted(q):
                if out and a <= out[-1][1]:
                    out[-1][1] = max(b, out[-1][1])
                else:
                    out.append([a, b])
            self.whole[area] = out

    def add(self, area: str, off: Any, n: int, idx: tuple[Any, ...]) -> None:
        steps = [x[1] for x in idx if x[0][0] != "len"]
        n = n if n and len(steps) == len(idx) else REACH
        step = min((abs(s) for s in steps if s), default=0)
        if step:
            self.rows.setdefault(area, set()).add((off, n, step))
        else:
            self.whole.setdefault(area, []).append((off, off + n))

    def constant(self, area: str, off: int, n: int) -> bool:
        q = self.whole.get(area, ())
        i = bisect.bisect_left(q, [off + n])
        if not self.sure or i and q[i - 1][1] > off:
            return False
        return not any(off + n > o and ((off - o) % step < size or (o - off) % step < n) for o, size, step in self.rows.get(area, ()))


def pressed(l: Lift, items: list[Item], known: Known) -> dict[Expr, str]:
    """{(area, offset): key of the screen} for the fields that are compared with EIBAID"""
    out, left = {}, [i.cond for i in items if i.kind == "jump" and i.cond is not None and l.eib]
    while left:
        c = left.pop()
        if c[0] != "rel":
            left += [x for x in c[1:] if isinstance(x, tuple) and c[0] in ("and", "or", "not")]
            continue
        for a, b in ((c[2], c[3]), (c[3], c[2])):
            if a[0] == b[0] == "f" and a[1:3] == (l.eib, 0x1A) and b[4] == 1 and not b[5]:
                w = known.bytes(b[1], b[2], 1)
                if w and w[0] in cics.AID:
                    out[b[1:3]] = cics.AID[w[0]]
    return out


def spot(l: Lift, cell: int, off: int) -> Any:
    """(area, offset) of a place that is named by a cell and an offset"""
    if cell in l.p.record:
        f, base = l.p.record[cell]
        return "F:" + f.dd, base + off - f.record[1]
    w = l.f.cell({"mem": {}}, "TGT", cell)
    return l.area(("p", w[1], w[2] + off, ())) if w and w[0] == "p" else None


def data(l: Lift, t: Text, items: list[Item]) -> dict[Expr, str]:
    """every field that a statement names, and every field that has a first value"""
    writes = Written(l, items)
    known, rows, every = Known(l), {}, {}
    keys = pressed(l, items, known)
    for (area, off, n), kinds in t.seen.items():
        rows[area, off, n] = next((k for k in "PZBE" if k in kinds), "X")
    for (area, off, n), step in t.tables.items():
        every[area, off, n] = step
    at = sorted((i for i in l.items if not l.begin <= i.at < l.end and not getattr(i, "idx", ())), key=lambda i: i.at)
    for i in merge([i for i in at if i.kind == "store"]) + [i for i in at if i.kind == "long" and i.n[0] == "n"]:
        n = len(i.cells) if i.kind == "store" else i.n[1]
        if i.area[0] == "R" or i.area == "W" and i.off < l.own or (i.area, i.off, n) in rows:
            continue
        b = known.bytes(i.area, i.off, n)
        if b is None:
            continue
        kind = "X" if printable(b) else "P" if 1 < n <= 10 and number_in(b, "P") is not None else "B" if n in (2, 4, 8) else "X"
        rows[i.area, i.off, n] = kind
    out = {}

    def order(r: Expr) -> tuple[int, str, int, int]:
        area, off, n = r
        return "WSLF".find(area[0]), area, off, -n

    holder = None
    rank = sorted(rows, key=order)

    def parts(place: int) -> bool:
        """do at least two of the fields stand in this one?"""
        area, off, n = rank[place]
        inside = itertools.takewhile(lambda q: q[0] == area and q[1] < off + n, itertools.islice(rank, place + 1, None))
        return len(list(itertools.islice((q for q in inside if q[2] and q[1] + q[2] <= off + n), 2))) == 2

    for place, r in enumerate(rank):
        if l.p.limit.over():
            l.untold = len(rank) - place
            break
        area, off, n = r
        s = "{}+{:03X}({}{})".format(area, off, rows[r], n or "*")
        if holder and holder[0] == area and n and off + n <= holder[1] + holder[2]:
            s += f" part of {area}+{holder[1]:03X}({rows[holder]}{holder[2]})"
        elif rows[r] in "PZB" and n:
            holder = r
        b = known.bytes(area, off, n) if 0 < n <= 1 << 16 and area[0] in "WS" else None
        if b is not None:
            group = n > 24 and rows[r] == "X" and len(set(b)) > 1 and not printable(b) and parts(place)
            s += " VALUE " + ("in its parts below" if group else value(t, b, rows[r]))
            if n and writes.constant(area, off, n):
                s += " constant"
            if n == 1 and (area, off) in keys:
                s += f" (key {keys[area, off]})"
        if r in every:
            s += f" OCCURS, next one {every[r]} bytes further"
        out[r] = s
    t.doubt = False
    return out
