# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The text: one statement a line behind the offset of its first instruction."""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

from rosetta.program_reader.enterprise_cobol import sql
from rosetta.program_reader.enterprise_cobol import values as v
from rosetta.program_reader.enterprise_cobol.lift import Item
from rosetta.program_reader.enterprise_cobol.limit import TimeUp
from rosetta.program_reader.enterprise_cobol.module import ebc
from rosetta.program_reader.enterprise_cobol.values import content, printable

if TYPE_CHECKING:
    from rosetta.program_reader.enterprise_cobol.flow import Flow
    from rosetta.program_reader.enterprise_cobol.lift import Lift
    from rosetta.program_reader.enterprise_cobol.shape import Node, Shape
    from rosetta.program_reader.enterprise_cobol.values import Expr

SPECIAL = {
    8: "RETURN-CODE",
    0x10: "SORT-RETURN",
    0x18: "SORT-CONTROL",
    0x20: "SORT-CORE-SIZE",
    0x28: "SORT-FILE-SIZE",
    0x30: "SORT-MODE-SIZE",
    0x38: "SORT-MESSAGE",
    0x40: "TALLY",
    0x48: "SHIFT-OUT",
    0x50: "SHIFT-IN",
    0x60: "WHEN-COMPILED",
}
SURE = {8, 0x10}  # the others are known by their first values only
SIGNS = {"+": 1, "-": 1, "*": 2, "/": 2, "**": 3}


PROVEN = {"INTEGER-OF-DATE", "INTEGER-OF-DAY", "DATE-OF-INTEGER", "CURRENT-DATE", "UPPER-CASE"}  # open programs show them with their source


class Text:
    name: Callable[..., Any]

    def __init__(self, l: Lift) -> None:
        self.l = l
        self.doubt = False
        self.named: dict[Expr, Expr] = {}  # fields that IBM has given their names
        self.seen: dict[Expr, set[str]]
        self.tables: dict[Expr, int]
        self.seen, self.tables = {}, {}  # (area, offset, length) -> kinds; distance to the next one in a table
        self.now: list[tuple[str, int, int]] = []  # the fields of this line

    def guess(self) -> None:
        self.doubt = True

    # ---- operands
    def literal(self, b: bytes, n: None = None) -> str:
        """a constant as COBOL writes it"""
        if not b:
            return "''"
        one = set(b)
        for p in range(2, min(len(b) // 2, 64) + 1):  # the same bytes again and again
            if len(b) % p == 0 and len(one) > 1 and b == b[:p] * (len(b) // p):
                return "ALL " + self.literal(b[:p])
        if one == {0x40}:
            return "SPACES"
        if one == {0}:
            return "LOW-VALUES"
        if one == {0xFF}:
            return "HIGH-VALUES"
        if len(b) > 1 and one == {0xF0}:
            return "ZEROS"
        if printable(b):
            s = ebc(b)
            if len(b) > 2 and len(one) == 1:
                return "ALL '{}'".format(s[0].replace("'", "''"))
            return "'{}'".format(s.replace("'", "''"))
        return f"X'{bytes(b).hex().upper()}'"

    def field(self, f: Any) -> str:
        area, off, kind, n, idx = f[1:]
        if (area, off) in self.l.names and not idx and self.l.names[area, off][1] == n:
            self.named[area, off] = self.l.names[area, off]
            return str(self.l.names[area, off][0])
        if area in self.l.sorts:
            s = self.l.sorts[area]
            area, off = "F:" + s.dd, off - s.front
        if area == "R":
            if off in SPECIAL:
                if off not in SURE:
                    self.guess()
                return SPECIAL[off]
            self.guess()
            return f"SPECIAL+{off:X}"
        shown = self.l.kinds.get(f[1:3] + (n,), ())
        if kind == "X" and len(shown) == 1:
            kind = next(iter(shown))  # compared or moved as characters, but a number elsewhere
        size = str(n)
        place = area, off + sum(x[1] for x in idx if x[0][0] != "len" and x[0][:2] != ("f", "I")), n
        self.seen.setdefault(place, set()).add(kind)
        self.now.append(place)
        sub = []
        length = None
        for e, factor in idx:
            if e[0] == "len":
                length = e[1]
                continue
            if e[0] == "f" and e[1] == "I":  # an index-name holds the distance itself
                sub.append(self.expr(e) + ("" if factor == 1 else f"*{factor}"))
                if factor != 1:
                    self.guess()
                continue
            off += factor
            if len(idx) == 1 or factor > 1:
                self.tables[area, f[2] + sum(x[1] for x in idx if x[0][0] != "len" and x[0][:2] != ("f", "I")), n] = factor
            sub.append(self.expr(e) + ("" if factor in (n, 1) else f"*{factor}"))
        if length is not None:
            _c, _t = v.linear(length)
            sub.append("1:" + self.expr(length) if not sub else ":" + self.expr(length))
            size = "*"
        elif not n:
            size = "*"
        if off < 0:
            self.guess()
        inner = ""
        if sub:
            inner = "[" + ",".join(sub).replace(",:", ":").replace("[", "<").replace("]", ">") + "]"
        return f"{area}+{max(off, 0):03X}{inner}({kind}{size})"

    def expr(self, e: Expr, level: int = 0) -> str:
        k = e[0]
        if k == "f" and e[3] == "P" and e[1:3] + (e[4],) in self.l.longer:
            n = self.l.longer[e[1:3] + (e[4],)]
            return self.expr(("x10", e[:4] + (n, e[5]), 2 * (e[4] - n)), level)
        if k == "f":
            return self.field(e)
        if k == "n":
            return str(e[1])
        if k == "s":
            return self.literal(e[1])
        if k == "r10" and (e[2] >= 18 or e[1][0] == "f" and e[1][3] == "B" and e[2] == {2: 4, 4: 9}.get(e[1][4])):
            return self.expr(e[1], level)
        if k == "r10":  # only the last digits take part
            return f"FUNCTION REM({self.expr(e[1])}, {10 ** e[2]})"
        if k in SIGNS:
            p = SIGNS[k]
            s = "{} {} {}".format(self.expr(e[1], p), k, self.expr(e[2], p + (k in "-/")))
            return f"({s})" if p < level else s
        if k == "x10":
            s = f"{self.expr(e[1], 2)} {('*' if e[2] > 0 else '/')} {10 ** abs(e[2])}"
            return f"({s})" if level > 2 else s
        if k == "rnd":
            return self.expr(("x10", e[1], e[2]), level)
        if k == "neg":
            return "- " + self.expr(e[1], 3)
        if k == "abs":
            return f"FUNCTION ABS({self.expr(e[1])})"
        if k == "rem":
            return f"FUNCTION REM({self.expr(e[1])}, {self.expr(e[2])})"
        if k == "fn":
            return self.function(e)
        if k == "edit":
            return self.expr(e[1], level)
        if k == "copy":
            return self.expr(e[1], level)
        if k in ("adr", "p"):
            f = e[1] if k == "adr" else self.l.field(e, "X", 0)
            if f:
                return "ADDRESS OF " + (self.field(f) if f[2] or f[5] or f[1][0] != "L" else f[1])
        if k == "at":
            self.guess()
            return f"constant-{e[1] - self.l.p.base:X}"
        if k == "cut":
            if e[1][0] == "edit":
                return self.expr(e[1][1], level)
            if e[1][:2] == ("fn", "CURRENT-DATE"):
                return f"FUNCTION CURRENT-DATE({e[2] + 1}:{e[3]})"
            t = self.piece(e)
            if t:
                return t
        self.guess()
        if k == "old":
            return self.expr(e[1], level)
        if k == "any":
            return str(e[1])
        if k == "tr":
            return self.expr(e[1], level)
        if k == "cat":
            return " & ".join(self.expr(x[0]) for x in e[1])
        if k == "as":
            return self.expr(e[2], level)
        return f"<{k}>"

    def function(self, e: Expr) -> str:
        name, args = e[1], e[2]
        if name == "RETURN-CODE":
            return str(name)
        if name not in PROVEN:
            self.guess()
        return f"FUNCTION {name}" + (f"({', '.join(self.expr(a) for a in args)})" if args else "")

    def piece(self, e: Expr) -> str | None:
        s, i, n = e[1:]
        if s[0] == "fn" and s[1] == "service B5C":  # local date and time as YYYYMMDDHHMISS999
            return {(0, 8): "DATE YYYYMMDD", (8, 8): "TIME", (2, 6): "DATE"}.get((i, n))
        return None

    # ---- conditions
    def cond(self, c: Expr, inner: bool = False) -> str:
        k = c[0]
        if k == "rel":
            a, b = c[2], c[3]
            op: Any = {"!=": "NOT ="}.get(c[1], c[1])
            if a[0] in ("n", "s") and b[0] not in ("n", "s"):
                a, b = b, a
                op = {"<": ">", ">": "<", "<=": ">=", ">=": "<="}.get(op, op)
            return f"{self.expr(a)} {op} {self.number_like(b, a)}"
        if k == "class":
            if c[2] is None:
                self.guess()
            return "{} IS {}{}".format(self.expr(c[1]), "" if c[3] else "NOT ", c[2] or "of a class")
        if k in ("and", "or"):
            s = (f" {k.upper()} ").join(self.cond(x, True) for x in c[1:])
            return f"({s})" if inner else s
        if k == "not":
            return f"NOT ({self.cond(c[1])})"
        self.guess()
        if k == "bit":
            return "{} bits X'{:02X}' {}".format(self.expr(c[1]), c[2], "ON" if c[3] else "OFF")
        return str(c[1])

    def number_like(self, b: Expr, a: Expr) -> str:
        """a constant compared with a field that is a number elsewhere"""
        if b[0] == "s" and a[0] == "f" and a[3] == "X" and not printable(b[1]):
            for k in "B" if a[1] == "R" else sorted(self.l.kinds.get(a[1:3] + (a[4],), ())):
                w = number_in(b[1], k) if k in "PBZ" and len(b[1]) == a[4] else None
                if w is not None:
                    return str(w)
        return self.expr(b)

    # ---- statements
    def store(self, it: Item) -> str:
        n = len(it.cells)
        e, kind = content(it.cells)
        dst = ("f", it.area, it.off, kind, n, it.idx)
        shown = self.l.kinds.get((it.area, it.off, n), set())
        if e is None:
            self.guess()
            return f"MOVE ? TO {self.field(dst)}"
        if e[0] == "cat" and e[1][0][0][0] == "f" and all(x[0][0] == "s" and set(x[0][1]) == {0x40} for x in e[1][1:]):
            e = e[1][0][0]  # filled up with blanks
        if e[0] == "s":
            for k in "PBZ":  # a constant is a number where the field is used as one
                if k in shown:
                    w = number_in(e[1], k)
                    if w is not None:
                        return f"MOVE {w} TO {self.field(dst[:3] + (k, n, it.idx))}"
            w = number_in(e[1], "Z")
            if n > 1 and w is not None and e[1][-1] < 0xF0:
                if e[1][-1] & 15:
                    self.guess()
                return f"MOVE {w} TO {self.field(dst[:3] + ('Z', n, it.idx))}"
            if n in (2, 4) and set(e[1]) == {0xFF} and "X" not in shown:
                if not self.l.eib or n != 2:
                    self.guess()  # or HIGH-VALUES; with CICS it puts the cursor on a field of a map
                return "MOVE -1 TO {}".format(self.field(dst[:3] + ("B", n, it.idx)))
            if n in (2, 4, 8) and not printable(e[1]) and len(set(e[1])) > 1 and "X" not in shown:
                w = number_in(e[1], "P") if e[1][-1] & 15 in (12, 15) and n > 1 else None
                k = "P" if w is not None else "B"
                w = w if w is not None else number_in(e[1], "B")
                return f"MOVE {w} TO {self.field(dst[:3] + (k, n, it.idx))}"
            if len(e[1]) < 17 and not printable(e[1]) and number_in(e[1], "P") is not None:
                return f"MOVE {number_in(e[1], 'P')} TO {self.field(dst[:3] + ('P', n, it.idx))}"
            return f"MOVE {self.literal(e[1])} TO {self.field(dst)}"
        return self.assign(e, dst)

    def uncut(self, e: Expr, dst: Expr) -> Expr:
        """without the cut to the digits of the receiving field and without the loss of the sign in one that has none"""
        size = dst[4]
        full = {"Z": size, "P": 2 * size - 2, "B": {2: 4, 4: 9}.get(size, 18)}.get(dst[3], 99)
        while True:
            x, moved = e, 0
            if e[0] in ("x10", "rnd") and e[1][0] == "r10":
                x, moved = e[1], e[2]
            if x[0] == "r10" and (x[2] + moved >= full or dst[3] == "B" and self.l.cuts.get(dst[1:3] + (size,)) == {x[2] + moved}):
                e = (e[0], x[1], moved) if moved else x[1]
            elif e[0] == "abs":
                e = e[1]
            else:
                return e

    def assign(self, e: Expr, dst: Expr) -> str:
        e = self.uncut(e, dst)
        rounded = ""
        if e[0] == "rnd":
            rounded = " ROUNDED"
            e = ("x10", e[1], e[2])
        d = self.field(dst)
        if e[0] == "cut" and e[1][0] == "edit":
            return f"MOVE {self.expr(self.edited(e[1]))} TO {d} edited {self.picture(e[1], e[2], dst)}"
        if e[0] == "edit":
            return f"MOVE {self.expr(self.edited(e))} TO {d} edited {self.picture(e, 0, dst)}"
        if e[0] == "cut" and self.piece(e):
            return f"ACCEPT {d} FROM {self.piece(e)}"
        if e[0] in "+-" and dst[3] != "X":
            for a, b in ((e[1], e[2]), (e[2], e[1])):
                if a[0] == "f" and a[1:3] == dst[1:3] and a[4:] == dst[4:] and not rounded and dst[1:3] not in [f[1:3] for f in refs(b)]:
                    if e[0] == "+":
                        return f"ADD {self.expr(b)} TO {d}"
                    if a is e[1]:
                        return f"SUBTRACT {self.expr(b)} FROM {d}"
        if e[0] in SIGNS or e[0] in ("neg", "abs", "rem") or rounded or e[0] == "x10" and e[1][0] not in ("f", "n"):
            return f"COMPUTE {d}{rounded} = {self.expr(e)}"
        return f"MOVE {self.expr(e)} TO {d}"

    def picture(self, e: Expr, at: int, dst: Expr) -> str:
        whole = picture(e[2])
        if len(e) > 4:
            whole = floating(e[2], e[4], at, whole) or whole + "?"
        s = whole[at:]
        if dst[4] and len(s) != dst[4]:
            self.guess()
        return s

    def edited(self, e: Expr) -> Expr:
        """the number that is edited: a cut to the digits of the picture shows in the picture"""
        x, moved = e[1], 0
        if x[0] in ("x10", "rnd") and x[1][0] == "r10":
            x, moved = x[1], x[2]
        if x[0] == "r10" and x[2] + moved >= sum(b in (0x20, 0x21) for b in e[2]) - 1:
            return ("x10", x[1], moved) if moved else x[1]
        found: Expr = e[1]
        return found

    def long(self, it: Item) -> str:
        n = it.n
        size = n[1] if n[0] == "n" else 0
        dst = ("f", it.area, it.off, "X", size, it.idx + (() if size else ((("len", n), 0),)))
        if it.m == v.num(0) or getattr(it, "fill", False):
            src = self.literal(bytes([it.pad]) * 3) if it.pad is not None else "ALL " + self.expr(it.src) if it.src else "?"
            return f"MOVE {src} TO {self.field(dst)}"
        if it.src is None:
            self.guess()
            return f"MOVE ? TO {self.field(dst)}"
        src = it.src
        if src[0] == "f" and not src[4]:
            src = src[:5] + (src[5] + ((("len", it.m), 0),),)
        if src[0] == "s" and it.m[0] == "n":
            src = ("s", src[1][: it.m[1]])
        if it.pad not in (None, 0x40, 0):
            self.guess()
        return f"MOVE {self.expr(src)} TO {self.field(dst)}"

    def args(self, a: list[Expr]) -> str:
        out = []
        for e in a:
            s = self.expr(e)
            out.append(s)
        return " ".join(out)

    def statement(self, it: Item) -> str:
        k = it.kind
        if k == "store":
            return self.store(it)
        if k == "long":
            return self.long(it)
        if k == "display":
            return "DISPLAY {}{}".format(self.args(it.args), " UPON " + it.upon if it.upon else "")
        if k == "accept":
            return "ACCEPT {}{}".format(self.args(it.args), " FROM " + it.source if it.source else "")
        if k in ("open", "close"):
            words, last = [k.upper()], None if k == "close" else ""
            for f, how in it.files:
                if how != last:
                    words.append(how or "?")
                words.append(self.file(f))
                last = how
            return " ".join(words)
        if k == "stop":
            return "STOP RUN"
        if k == "call":
            to = it.to if isinstance(it.to, str) else self.expr(("s", it.to[1].rstrip(b"\x40"))) if it.to[0] == "s" else self.expr(it.to)
            raw = ""
            if getattr(it, "raw", None) is not None:
                raw = (" WITH " + self.args(it.named) if it.named else "") + f" parameters {self.l.t[it.raw : it.raw + 24].hex().upper()}"
            return "CALL {}{}{}".format(to, " USING " + self.args(it.args) if it.args else "", raw)
        if k == "inspect":
            how, x, y = it.parts[0]
            if how == "CONVERTING":
                return f"INSPECT {self.expr(it.args[0])} CONVERTING {self.expr(x)} TO {self.expr(y)}"
            return "INSPECT {} REPLACING {} {} BY {}".format(self.expr(it.args[0]), how or "?", self.expr(x), self.expr(y))
        if k == "string":
            return "STRING {} INTO {}".format(" ".join(f"{self.args(o)} DELIMITED BY {self.expr(b) if b else 'SIZE'}" for o, b in it.parts), self.expr(it.into))
        if k == "cics":
            return self.cics(it)
        if k == "sql":
            return str(sql.statement(it, self))
        if k == "address":
            return f"SET ADDRESS OF L{it.to[1][1]} TO {('?' if it.value is None else 'NULL' if it.value == v.num(0) else self.expr(it.value))}"
        if k == "service":
            self.guess()
            return f"CALL service-{it.slot:X} USING {self.args(it.args)}"
        if k == "release":
            return f"RELEASE {self.file(self.sorted())}"
        if k == "sort":
            keys = re.search("FIELDS=\\(([^)]*)", it.text)
            row = keys.group(1).split(",") if keys else []
            out = []
            for i in range(0, len(row) - 3, 4):
                if row[i].isdigit() and row[i + 1].isdigit():
                    if row[i + 2] not in ("CH", "ZD", "PD", "BI", "FI"):
                        self.guess()
                    out.append(
                        f"{('DESCENDING' if row[i + 3] == 'D' else 'ASCENDING')} KEY F:{it.file.dd}+{int(row[i]) - 1 - it.file.front:03X}({ ({'CH': 'X', 'ZD': 'Z', 'PD': 'P', 'BI': 'B', 'FI': 'B'}.get(row[i + 2], 'X')) }{int(row[i + 1])})"
                    )
            return "SORT F:{} ON {}".format(it.file.dd, " ".join(out) or "?")
        if k == "?":
            return listed(self.l.f, sorted(it.prov)[:12])
        self.guess()
        return k

    def cics(self, it: Item) -> str:
        from rosetta.program_reader.enterprise_cobol.cics import command

        return command(it, self, lambda o: self.name(o))

    def file(self, f: Any) -> str:
        return "F:" + f.dd if f else "?"

    def sorted(self) -> Any:
        s = list(self.l.sorts.values())
        return s[0] if len(s) == 1 else None

    def io(self, it: Item) -> str:
        s = "{} {}".format(it.verb, self.file(self.sorted() if it.verb == "RETURN" else it.file))
        if reads_next(it):
            s += " NEXT"
        if it.verb == "START":
            s += self.relation(it)
        if it.adv is not None:
            s += f" AFTER ADVANCING {(it.adv if isinstance(it.adv, str) else self.expr(it.adv))}"
        return s

    def relation(self, it: Item) -> str:
        """the key of START: only KEY GREATER was seen in a program with its source"""
        f = it.file
        if not f or not f.keys:
            self.guess()
            return " KEY ?"
        n, cell, off = f.keys[0]
        if it.length:
            n = min(n, it.length)
        if it.key != 1 or len(f.keys) > 1:
            self.guess()
        r = {(0x10, 0x81, 0x80, 0): ">"}.get(tuple(it.how))
        if r is None:
            self.guess()
        where = self.l.p.record.get(cell)
        return " KEY {} {}".format(r or "?", self.field(("f", "F:" + f.dd, where[1] + off - f.record[1], "X", n, ())) if where else "?")


def refs(e: Expr) -> list[Expr]:
    from rosetta.program_reader.enterprise_cobol.lift import refs as r

    return r(e)


def reads_next(it: Item) -> bool:
    return (
        it.verb == "READ"
        and it.file is not None
        and it.file.kind == "indexed"
        and it.file.access == "dynamic"
        and bool(it.how)
        and it.how[1] is not None
        and it.how[1] & 2 != 0
    )


def number_in(b: bytes, kind: str) -> Any:
    if kind == "Z":
        if any(not 0xF0 <= x <= 0xF9 for x in b[:-1]) or b[-1] & 15 > 9 or b[-1] >> 4 not in (0xC, 0xD, 0xF):
            return None
        return int(ebc(bytes(b[:-1]) + bytes([b[-1] | 0xF0]))) * (-1 if b[-1] >> 4 == 0xD else 1)
    if kind == "P":
        h = bytes(b).hex()
        return int(h[:-1]) * (-1 if h[-1] in "bd" else 1) if h[:-1].isdigit() and h[-1] in "abcdef" else None
    w = int.from_bytes(b, "big")
    return w - (1 << 8 * len(b)) if b[0] & 0x80 else w


def picture(pat: bytes) -> str:
    """picture of an edited field from the pattern of ED, a character for each byte; the first byte is only the one that fills"""
    fill = pat[0]
    out = ""
    started = False
    for i, b in enumerate(pat):
        if b == 0x20:
            out += "Z" if fill == 0x40 and not started else "*" if fill == 0x5C and not started else "9"
        elif b == 0x21:
            out += "Z" if fill == 0x40 and not started else "*" if fill == 0x5C and not started else "9"
            started = True
        elif i == 0 and b in (0x40, 0x5C):
            out += "B" if b == 0x40 else "*"
        elif b == 0x22:
            out += " "
        else:
            out += ebc(bytes([b])) if b >= 0x40 else "?"
    return out


def floating(pat: bytes, sign: bytes, at: int, whole: str) -> str | None:
    """the picture of a field in which the sign or the currency sign moves up to the first digit"""
    zero, minus, plus = sign
    kind = "+" if (zero, minus, plus) == (0x4E, 0x60, 0x4E) else "-" if (zero, minus, plus) == (0x40, 0x60, 0x40) else None
    if zero == minus == plus:
        kind = ebc(bytes([zero]))
    first = next((i for i, b in enumerate(pat) if b in (0x20, 0x21)), 0)
    if kind is None or pat[0] != 0x40 or first <= at:
        return None
    return whole[: first - 1] + kind + whole[first:].replace("Z", kind)


def listed(f: Flow, at: list[int]) -> str:
    return "instructions " + "; ".join(f"{o - f.p.base:04X} {f.ins[o].text()}" for o in at)


def plain(f: Flow, at: list[int]) -> list[tuple[int, str]]:
    """[(offset, instructions as a line)]"""
    return [(at[n], listed(f, at[n : n + 12])) for n in range(0, len(at), 12)]


class Row(NamedTuple):
    """One line of the text: a statement, a word of a structure, the name of a paragraph, or nothing."""

    at: int | None  # offset of its first instruction in the program
    depth: int
    text: str
    item: Item | None = None
    fields: tuple[tuple[str, int, int], ...] = ()  # what it names: (area, offset, length)

    def __str__(self) -> str:
        if self.at is not None:
            return f"{self.at:04X} {'  ' * self.depth}{self.text}"
        return f"{'     ' if self.depth >= 0 else ''}{'  ' * self.depth}{self.text}"


class Writer:
    def __init__(self, l: Lift, shape: Shape) -> None:
        self.l, self.shape, self.t = l, shape, Text(l)
        self.base = l.p.base
        self.t.name = lambda o: self.name(shape.index(o))
        self.out: list[Row] = []
        self.shown: set[int] = set()  # numbers of the statements that have a line

    def line(self, at: Item | int | None, depth: int, text: str) -> None:
        self.l.p.limit.check()
        item = at if isinstance(at, Item) else None
        first: Any = item.first if item is not None else at
        if first is not None:
            self.shown.add(self.shape.index(first))
        mark = " ?" if (self.t.doubt or self.l.f.cut_short) and not text.rstrip().endswith("?") else ""
        self.t.doubt = False
        self.out.append(Row(None if first is None else first - self.base, depth, text + mark, item, tuple(dict.fromkeys(self.t.now))))
        self.t.now = []

    def word(self, text: str) -> None:
        """a line that stands in front of the statements"""
        self.out.append(Row(None, -1, text))

    def name(self, i: int) -> str:
        its = self.shape.items
        return f"P-{(its[i].first if i < len(its) else self.shape.end) - self.base:04X}"

    def body(self, nodes: list[Node], depth: int) -> None:
        for n in nodes:
            it = n.at
            if n.kind == "s":
                if it.kind == "perform":
                    self.line(it, depth, self.perform(it))
                elif it.kind == "exit":
                    self.ends.append(it)
                    continue
                else:
                    s = self.t.statement(it)
                    if it.kind == "sort" and it.input:
                        s += " INPUT PROCEDURE {} OUTPUT PROCEDURE {}".format(*tuple(self.perform(q)[8:] for q in (it.input, it.output)))
                    if it.q:
                        self.t.guess()
                    self.line(it, depth, s)
                    if it.kind == "?":  # a long stretch
                        for o, text in plain(self.l.f, sorted(it.prov)[12:]):
                            self.t.guess()
                            self.line(o, depth, text)
            elif n.kind == "if":
                s = "IF " + self.t.cond(n.cond)
                if len(n.then) == 1 and n.then[0].kind in ("goto", "goback") and not n.els:
                    self.line(it, depth, f"{s} {self.jump(n.then[0])}")
                    continue
                self.line(it, depth, s)
                self.body(n.then, depth + 1)
                if not n.then:
                    self.line(None, depth + 1, "CONTINUE")
                if n.els:
                    self.line(None, depth, "ELSE")
                    self.body(n.els, depth + (not n.choice))
                self.line(None, depth, "END-IF")
            elif n.kind == "loop":
                if self.loop(n, depth):
                    continue
                self.body(n.body, depth + 1)
                self.line(None, depth, "END-PERFORM")
            elif n.kind in ("goto", "goback"):
                self.line(it, depth, self.jump(n))
            elif n.kind == "depending":
                self.line(it, depth, "GO TO {} DEPENDING ON {}".format(" ".join(self.name(i) for i in n.to), self.t.expr(it.on)))
            elif n.kind == "io":
                s = self.t.io(it)
                if it.q:
                    self.t.guess()
                rest = [c for c in n.clauses if not (len(c[1]) == 1 and c[1][0].kind in ("goto", "goback"))]
                s += "".join(f" {c[0]} {self.jump(c[1][0])}" for c in n.clauses if c not in rest)
                self.line(it, depth, s)
                for what, nodes_ in rest:
                    self.line(None, depth, "  " + what)
                    self.body(nodes_, depth + 2)
                if rest:
                    self.line(None, depth, "END-" + it.verb)
            else:
                self.t.guess()
                self.line(it, depth, "GO TO ? (computed branch)")

    def jump(self, n: Node) -> str:
        return "GOBACK" if n.kind == "goback" else "GO TO " + self.name(n.to)

    def loop(self, n: Node, depth: int) -> bool:
        """the head of a loop; True if a performed paragraph is all there is in it"""
        s = " WITH TEST AFTER" if getattr(n, "after", False) else ""
        if getattr(n, "vary", None):
            x, a, b = n.vary
            w = number_in(a[1], x[3]) if a[0] == "s" and x[3] in "PBZ" else None
            s += f" VARYING {self.t.expr(x)} FROM {self.t.expr(a) if w is None else w} BY {self.t.expr(b)}"
        s += " UNTIL " + self.t.cond(n.until)
        whole = len(n.body) == 1 and n.body[0].kind == "s" and n.body[0].at.kind == "perform"
        self.line(n.at, depth, (self.perform(n.body[0].at) if whole else "PERFORM") + s)
        return whole

    def perform(self, it: Item) -> str:
        sh = self.shape
        i = sh.index(it.to)
        last = sh.exit_of.get(it.cell)
        s = "PERFORM " + self.name(i)
        if last is not None and last > i:
            k = sh.para[bisect.bisect_right(sh.para, last) - 1]
            if k > i:
                s += " THRU " + self.name(k)
        elif last is None or last < i:
            self.t.guess()
        return s

    def write(self) -> list[Row]:
        sh = self.shape
        sh.exit_of = {it.cell: i for i, it in enumerate(sh.items) if it.kind == "exit"}
        sh.prepare()
        parts = sh.run()
        for _ in range(3):  # labels found on the way may take part in the structure
            n = len(sh.labels)
            parts = sh.run()
            if len(sh.labels) == n:
                break
        used = (
            set(sh.labels)
            | {sh.index(o) for it in sh.items if it.kind == "cics" for o in getattr(it, "places", ())}
            | {
                sh.index(q.to)
                for it in sh.items
                if it.kind in ("perform", "sort")
                for q in ([it] if it.kind == "perform" else [it.input, it.output] if it.kind == "sort" and it.input else [])
            }
        )
        self.ends: list[Item] = []
        self.l.p.limit.phase(0.85)
        try:
            for a, nodes in parts:
                self.word("")
                self.word(f"{self.name(a)}:")
                self.done = {a}
                self.labelled(nodes, 0, used)
            last = sh.items[-1] if sh.items else None
            if (
                last is not None
                and self.l.late is None
                and last.kind not in ("stop", "exit", "depending")
                and not (last.kind == "jump" and last.cond is None and isinstance(last.to, int) and sh.begin <= last.to < sh.end)
                and "GOBACK" in self.l.p.verbs
            ):
                self.line(self.l.end, 0, "GOBACK")
        except TimeUp:
            self.instructions()
        return self.out

    def instructions(self) -> None:
        """the time is over: what has no line yet stands as instructions"""
        order, its, top = self.l.f.order, self.shape.items, max(self.shown, default=-1)
        left = [i for i in its if i.no not in self.shown and (i.no > top or i.kind not in ("jump", "exit"))]
        for i in left:
            for o, text in plain(self.l.f, order[bisect.bisect_left(order, i.first) : bisect.bisect_right(order, i.last)]):
                self.out.append(Row(o - self.base, 0, f"{text} ?", i))
        self.l.rest = left[0].first if left else self.shape.end

    def labelled(self, nodes: list[Node], depth: int, used: set[int]) -> None:
        body = self.body

        def place(ns: list[Node], d: int) -> None:
            for n in ns:
                i = self.where(n)
                if i in used and i not in self.done:
                    self.done.add(i)
                    self.word(f"{self.name(i)}:")
                body([n], d) if not getattr(n, "inner", False) else self.nested(n, d, place)
                if self.ends:
                    for it in self.ends:
                        k = self.shape.para[max(bisect.bisect_right(self.shape.para, it.no) - 1, 0)]
                        self.word(f"END {self.name(k)}")
                    self.ends = []

        self.mark(nodes, used)
        place(nodes, depth)

    def where(self, n: Node) -> int:
        return getattr(n.at, "no", -1)

    def mark(self, nodes: list[Node], used: set[int], chain: int = 0) -> bool:
        """inner: a label lies within the structure; choice: one IF of a long chain ELSE IF, as EVALUATE makes it. True if there is a label in the nodes"""
        found = False
        for n in nodes:
            n.inner = n.choice = False
            subs = [getattr(n, "then", []), getattr(n, "els", []), getattr(n, "body", [])] + [c[1] for c in getattr(n, "clauses", [])]
            one = n.kind == "if" and len(n.els) == 1 and n.els[0].kind == "if"
            mine = self.where(n) in used
            used.discard(self.where(n))
            for sub in subs:
                if sub and self.mark(sub, used, chain + 1 if one and sub is n.els else 0):
                    n.inner = True
            if mine:
                used.add(self.where(n))
            if one:
                n.long = getattr(n.els[0], "long", 1) + 1
                n.choice = n.long + chain > 3
            found = found or n.inner or self.where(n) in used
        return found

    def nested(self, n: Node, d: int, place: Callable[..., Any]) -> None:
        it = n.at
        if n.kind == "if":
            self.line(it, d, "IF " + self.t.cond(n.cond))
            place(n.then, d + 1)
            if n.els:
                self.line(None, d, "ELSE")
                place(n.els, d + (not n.choice))
            self.line(None, d, "END-IF")
        elif n.kind == "loop":
            if not self.loop(n, d):
                place(n.body, d + 1)
                self.line(None, d, "END-PERFORM")
        else:
            s = self.t.io(it)
            if it.q:
                self.t.guess()
            self.line(it, d, s)
            for what, sub in n.clauses:
                self.line(None, d, "  " + what)
                place(sub, d + 2)
            self.line(None, d, "END-" + it.verb)
