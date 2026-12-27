# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Values that the code computes, as expressions over fields and constants, and the content of work storage, half byte by half byte.

Expressions are tuples:
  ('p', area, offset, index)            address of a place; index: ((expression, factor), ...)
  ('f', area, offset, kind, length, index)   content of a field; kind X Z P B E; length 0: varies
  ('n', number)   ('s', bytes)          constants
  ('+' '-' '*' '/' 'rem' '**', a, b)   ('neg' 'abs', a)
  ('x10', a, n)                         shifted by n decimal digits; n below zero: digits cut off   ('rnd', a, n) the same, rounded
  ('r10', a, n)                         the last n digits only
  ('fn', name, (arguments))  ('edit', a, picture)  ('cat', (parts))  ('len', a)  ('any', why)
Half bytes are: a number 0 to 15; ('r', string, i) half byte i of a string; ('d', a, k) decimal digit k of a number, counted from the last;
('g', a) its sign; ('w', a, i, size) half byte i of a binary number or address of that size."""

from __future__ import annotations

import functools
from collections.abc import Iterable
from typing import Any

from rosetta.program_reader.enterprise_cobol.module import ebc

Expr = tuple[Any, ...]  # an expression: its kind first, then its parts


# ---- constructors that keep expressions simple
def num(v: int) -> Expr:
    return ("n", v)


BYTES = [(b >> 4, b & 15) for b in range(256)]  # the two halves of every byte, each kept once


def heavy(e: Expr, most: int = 4000) -> bool:
    """a value that has grown beyond what a statement can hold"""
    left, n = [e], 0
    while left:
        n += 1
        if n > most:
            return True
        left += [y for y in left.pop() if isinstance(y, tuple)]
    return False


def isnum(e: Expr) -> bool:
    return bool(e is not None and e[0] == "n")


def power(v: int) -> Any:
    """n if v is 10 ** n."""
    n = 0
    while v >= 10 and v % 10 == 0:
        v //= 10
        n += 1
    return n if v == 1 else None


def tens(e: Expr) -> tuple[Expr, int, int]:
    """(x, up, down): e = x / 10 ** down * 10 ** up"""
    up = down = 0
    while e[0] == "x10" and e[2] > 0 or e[0] == "*" and isnum(e[2]) and power(e[2][1]):
        up += e[2] if e[0] == "x10" else power(e[2][1])
        e = e[1]
    if e[0] == "x10" and e[2] < 0:
        down = -e[2]
        e = e[1]
    return e, up, down


def rejoin(a: Expr, b: Expr) -> Expr | None:
    """a number that was cut in two at one of its digits"""
    x, up, down = tens(a)
    y, up2, none = tens(b)
    if down and not none and y == ("r10", x, down) and up2 == up - down:
        return shift(x, up2)
    return None


def plus(a: Expr, b: Expr) -> Expr:
    whole = rejoin(a, b) or rejoin(b, a)
    if whole:
        return whole
    if isnum(a) and isnum(b):
        return num(a[1] + b[1])
    if isnum(a) and a[1] == 0:
        return b
    if isnum(b) and b[1] == 0:
        return a
    if isnum(b) and b[1] < 0:
        return minus(a, num(-b[1]))
    if isnum(a):
        a, b = b, a
        if b[1] < 0:
            return minus(a, num(-b[1]))
    if b[0] == "neg":
        return minus(a, b[1])
    for x, y in ((a, b), (b, a)):  # high digits times ten to the n, and the last n digits: the number itself
        if y[0] == "r10" and x[0] == "x10" and x[2] == y[2]:
            f = x[1][1] if x[1][0] == "x10" else None
            if (
                f
                and f[0] == y[1][0] == "f"
                and f[3] == y[1][3] == "Z"
                and f[1] == y[1][1]
                and f[5] == y[1][5]
                and f[2] + f[4] == y[1][2] + y[1][4]
                and y[1][4] >= y[2]
            ):
                y = ("r10", f, y[2])  # the same last digits, read from a shorter part of the field
            if x[1] == shift(y[1], -y[2]):
                found: Expr = y[1]
                return found
            if x[1][0] == "r10" and x[1][1] == shift(y[1], -y[2]):
                return last(y[1], y[2] + x[1][2])
    if isnum(b) and a[0] in "+-" and isnum(a[2]):
        c = (a[2][1] if a[0] == "+" else -a[2][1]) + b[1]
        return plus(a[1], num(c)) if c >= 0 else minus(a[1], num(-c))
    return ("+", a, b)


def minus(a: Expr, b: Expr) -> Expr:
    if isnum(a) and isnum(b):
        return num(a[1] - b[1])
    if isnum(b) and b[1] == 0:
        return a
    if isnum(b) and b[1] < 0:
        return plus(a, num(-b[1]))
    if isnum(a) and a[1] == 0:
        return neg(b)
    if isnum(b) and a[0] in "+-" and isnum(a[2]):
        return plus(a[1], num((a[2][1] if a[0] == "+" else -a[2][1]) - b[1]))
    m, d, q = 1, 1, b  # a - a / d * d is what a division leaves
    while q[0] == "*" and isnum(q[2]) or q[0] == "x10" and q[2] > 0:
        m, q = m * (q[2][1] if q[0] == "*" else 10 ** q[2]), q[1]
    while q[0] == "/" and isnum(q[2]) or q[0] == "x10" and q[2] < 0:
        d, q = d * (q[2][1] if q[0] == "/" else 10 ** -q[2]), q[1]
    if d == m > 1 and q == a:
        return rest(a, num(d))
    return ("-", a, b)


def neg(a: Expr) -> Expr:
    if isnum(a):
        return num(-a[1])
    if a[0] == "neg":
        found: Expr = a[1]
        return found
    if a[0] == "-":
        return ("-", a[2], a[1])
    return ("neg", a)


def times(a: Expr, b: Expr) -> Expr:
    if isnum(a) and isnum(b):
        return num(a[1] * b[1])
    if isnum(a):
        a, b = b, a
    if isnum(b):
        if b[1] == 1:
            return a
        if b[1] == 0:
            return b
        n = power(b[1])
        if n:
            return shift(a, n)
        if a[0] == "*" and isnum(a[2]):
            return times(a[1], num(a[2][1] * b[1]))
    return ("*", a, b)


def over(a: Expr, b: Any) -> Expr:
    if isnum(b):
        if b[1] == 1:
            return a
        n = power(b[1]) if b[1] > 0 else None
        if n:
            return shift(a, -n)
        if isnum(a) and b[1]:
            return num(abs(a[1]) // abs(b[1]) * (1 if (a[1] < 0) == (b[1] < 0) else -1))
    return ("/", a, b)


def rest(a: Expr, b: Any) -> Expr:
    if isnum(b) and b[1] > 0:
        n = power(b[1])
        if n is not None:
            return last(a, n)
    return ("rem", a, b)


def shift(a: Expr, n: int) -> Expr:
    """a moved by n decimal digits"""
    if n == 0 or isnum(a) and a[1] == 0:
        return a
    if isnum(a):
        return num(a[1] * 10**n) if n > 0 else num(int(a[1] / 10**-n) if abs(a[1]) < 2**50 else abs(a[1]) // 10**-n * (1 if a[1] > 0 else -1))
    if a[0] == "x10" and (a[2] > 0 or n < 0):
        return shift(a[1], a[2] + n)
    if a[0] == "rnd" and n < 0:
        return ("x10", a, n)
    if n < 0 and a[0] in "+-" and isnum(a[2]) and a[2][1] == 5 * 10 ** (-n - 1):
        return ("rnd", a[1], n)
    if n < 0 and a[0] == "r10" and a[2] <= -n:
        return num(0)
    return ("x10", a, n)


def last(a: Expr, n: int) -> Expr:
    """the last n digits"""
    if isnum(a):
        return num(abs(a[1]) % 10**n * (1 if a[1] >= 0 else -1))
    if a[0] == "r10":
        return ("r10", a[1], min(n, a[2]))
    return a if digits(a) <= n else ("r10", a, n)


MOST = 10**70  # no number of a program comes near it


def digits(e: Expr) -> int:
    """how many decimal digits a value can have"""
    n = most(e)
    return len(str(n)) if n else 0


def most(e: Expr) -> int:
    """the largest value that an expression can have, without its sign"""
    k = e[0]
    n: int = 10**31 - 1
    if k == "n":
        n = abs(e[1])
    elif k == "f" and e[4]:
        if e[3] in "ZP":
            n = 10 ** min(e[4] if e[3] == "Z" else 2 * e[4] - 1, 70) - 1
        elif e[3] == "B":
            n = 256 ** min(e[4], 16) // (1 + (e[4] == 8)) - 1  # eight bytes always have a sign
    elif k in "+-":
        n = most(e[1]) + most(e[2])
    elif k == "*":
        n = most(e[1]) * most(e[2])
    elif k in ("/", "neg", "abs", "old", "copy"):
        n = most(e[1])
    elif k == "rem":
        n = min(most(e[1]), max(most(e[2]) - 1, 0))
    elif k in ("x10", "rnd"):
        n = most(e[1]) * 10 ** min(e[2], 70) if e[2] > 0 else most(e[1]) // 10 ** -e[2] + (k == "rnd")
    elif k == "r10":
        n = min(most(e[1]), 10 ** e[2] - 1)
    elif k == "len":
        n = 10**10 - 1
    elif k == "fn" and "-OF-" in e[1]:
        n = 10 ** (8 if e[1] == "DATE-OF-INTEGER" else 7) - 1
    return min(n, MOST)


def linear(e: Expr) -> tuple[Any, ...]:
    """constant part and {term: factor}"""
    k = e[0]
    if k == "n":
        return e[1], {}
    if k in "+-":
        c, t = linear(e[1])
        d, u = linear(e[2])
        s = 1 if k == "+" else -1
        t = dict(t)
        for x, f in u.items():
            t[x] = t.get(x, 0) + s * f
        return c + s * d, {x: f for x, f in t.items() if f}
    if k == "neg":
        c, t = linear(e[1])
        return -c, {x: -f for x, f in t.items()}
    if k == "*" and isnum(e[2]):
        c, t = linear(e[1])
        return c * e[2][1], {x: f * e[2][1] for x, f in t.items()}
    if k == "x10" and e[2] > 0:
        c, t = linear(e[1])
        return c * 10 ** e[2], {x: f * 10 ** e[2] for x, f in t.items()}
    if k == "r10":
        return linear(e[1])  # a subscript cut to its picture
    return 0, {e: 1}


def move(p: Expr, e: Expr) -> Expr:
    """address p plus the number e"""
    c, t = linear(e)
    idx = dict(p[3])
    for x, f in t.items():
        idx[x] = idx.get(x, 0) + f
    return ("p", p[1], p[2] + c, tuple((x, f) for x, f in idx.items() if f))


# ---- half bytes
def digit(e: Expr, k: int) -> Expr | int:
    """decimal digit k of e"""
    while True:
        if e[0] == "n":
            found: Expr | int = abs(e[1]) // 10**k % 10
            return found
        if e[0] == "x10":
            k -= e[2]
            if k < 0:
                return 0
            e = e[1]
        elif e[0] == "r10":
            if k >= e[2]:
                return 0
            e = e[1]
        else:
            return ("d", e, k) if k < digits(e) else 0


def sign(e: Expr) -> Expr | int:
    while e[0] in ("x10", "r10"):
        e = e[1]
    if e[0] == "n":
        return 0xC if e[1] >= 0 else 0xD
    return ("g", e)


def packed(e: Expr, n: Any) -> list[Any]:
    """n bytes that hold the number e in packed form"""
    h = [digit(e, k) for k in range(2 * n - 2, -1, -1)] + [sign(e)]
    return list(zip(h[::2], h[1::2], strict=False))


def zoned(e: Expr, n: int) -> list[tuple[Any, ...]]:
    out = [[15, digit(e, k)] for k in range(n - 1, -1, -1)]
    out[-1][0] = sign(e)
    return [tuple(q) for q in out]


@functools.lru_cache(maxsize=512)
def halves(e: Expr, n: int, i: int) -> tuple[Any, ...]:
    return tuple((("r", e, 2 * k), ("r", e, 2 * k + 1)) for k in range(i, i + n))


def string(e: Expr, n: int, i: int = 0) -> list[tuple[Any, ...]]:
    """n bytes of a string, from its byte i on"""
    if e[0] == "s":
        return [BYTES[b] for b in e[1][i : i + n]]
    return list(halves(e, n, i)) if n <= 256 else [(("r", e, 2 * k), ("r", e, 2 * k + 1)) for k in range(i, i + n)]


def binary(e: Expr, n: int, size: int | None = None) -> list[tuple[Any, ...]]:
    """the last n bytes of a number or address that has the given size"""
    if e[0] == "n":
        return [BYTES[b] for b in (e[1] & (1 << 8 * n) - 1).to_bytes(n, "big")]
    size = size or n
    return [(("w", e, 2 * k, size), ("w", e, 2 * k + 1, size)) for k in range(size - n, size)]


def cut(s: Expr, i: int, n: int) -> Expr:
    """bytes i to i+n of a string expression"""
    if s[0] == "s":
        return ("s", s[1][i : i + n])
    if s[0] == "f":
        if i == 0 and n == s[4]:
            return s
        return ("f", s[1], s[2] + i, "X" if s[3] == "X" or n != s[4] else s[3], n, s[5])
    if s[0] == "fn" and s[1].startswith("service"):  # its length is not known
        return ("cut", s, i, n)
    return s if i == 0 and s[0] in ("edit", "fn", "any", "cat", "tr") and length(s) in (n, 0) else ("cut", s, i, n)


def length(s: Expr) -> int:
    if s[0] == "s":
        return len(s[1])
    if s[0] == "f":
        return int(s[4])
    if s[0] == "edit":
        return int(s[3])
    if s[0] == "cut":
        return int(s[3])
    if s[:2] == ("fn", "CURRENT-DATE"):
        return 21
    if s[0] == "tr":
        return length(s[1])
    return 0


def runs(row: Iterable[Any], out: list[list[Any]] | None = None) -> list[list[Any]]:
    """[(first half byte, how many)] of half bytes that follow each other in one string; out: those of the half bytes in front of them"""
    out = [] if out is None else out
    for t in row:
        if (
            out
            and isinstance(t, tuple)
            and t[0] in ("r", "w")
            and isinstance(out[-1][0], tuple)
            and out[-1][0][:2] == t[:2]
            and out[-1][0][2] + out[-1][1] == t[2]
            or out
            and isinstance(t, int)
            and isinstance(out[-1][0], int)
        ):
            out[-1][1] += 1
        else:
            out.append([t, 1])
    return out


def field_as(s: Expr, kind: str) -> Expr:
    """a field read as another kind"""
    return ("f", s[1], s[2], kind, s[4], s[5]) if s[0] == "f" else ("as", kind, s) if s[0] != "s" else s


def number(row: list[Any], sgn: Expr | int) -> Any:
    """The number whose digits (from the highest) are given, or None."""
    row = list(row)
    row = row[next((i for i, t in enumerate(row) if t != 0), len(row)) :]
    if not row:
        return num(0)
    if len(row) > 64:  # no number of COBOL has more than 31 digits, no result in between as many as this
        return None
    if any(t is None or isinstance(t, tuple) and t[0] != "d" for t in row):
        return None
    groups: list[list[Any]] = []  # from the lowest: [expression, first digit, count] or [None, value, count]
    for t in reversed(row):
        if isinstance(t, int):
            if t > 9:
                return None
            if groups and groups[-1][0] is None:
                groups[-1][1] += t * 10 ** groups[-1][2]
                groups[-1][2] += 1
            else:
                groups.append([None, t, 1])
        elif groups and groups[-1][0] == t[1] and groups[-1][1] + groups[-1][2] == t[2]:
            groups[-1][2] += 1
        else:
            groups.append([t[1], t[2], 1])
    i = 1
    while i < len(groups):  # digits of a long zoned field that was read in two parts
        (e, a, n), (g, b, m) = groups[i - 1], groups[i]
        if e and g and e[0] == g[0] == "f" and e[3] == g[3] == "Z" and e[1] == g[1] and e[5] == g[5] and g[2] + g[4] - 1 - b == e[2] + e[4] - 1 - a - n:
            top = g[2] + g[4] - b - m
            groups[i - 1 : i + 1] = [[("f", e[1], top, "Z", e[2] + e[4] - top, e[5]), a, n + m]]
        else:
            i += 1
    out, at = num(0), 0
    for e, a, n in groups:
        part = num(a) if e is None else last(shift(e, -a), n)
        out = plus(shift(part, at), out)
        at += n
    if isnum(out) and sgn in (0xB, 0xD):
        out = num(-out[1])
    return out


def raw_digits(row: list[Any], zone: bool) -> list[Any]:
    """Half bytes of strings read as digits: every string that takes part becomes a number of its own.
    zone: the row holds whole bytes of zoned digits, otherwise the half bytes of a packed number with its sign."""
    out: list[Any] = list(row)
    i = 0
    n = len(out)
    while i < n:
        t = out[i]
        if isinstance(t, tuple) and t[0] == "r":
            j = i
            step = 2 if zone else 1
            while j + 1 < n and isinstance(out[j + 1], tuple) and out[j + 1][0] == "r" and out[j + 1][1] == t[1] and out[j + 1][2] == out[j][2] + step:
                j += 1
            s = t[1]
            if zone:
                e = field_as(cut(s, t[2] // 2, j - i + 1), "Z")
                for q in range(i, j + 1):
                    out[q] = digit(e, j - q)
            else:
                yield_from = t[2]
                end = out[j][2]
                if end % 2 == 0 or yield_from % 2:  # begins or ends inside a byte: known only as digits of the whole
                    b0, b1 = yield_from // 2, end // 2
                    e = field_as(cut(s, b0, length(s) - b0 if length(s) else b1 - b0 + 1), "P")
                    top = 2 * (length(s) or b1 + 1) - 2
                    for q in range(i, j + 1):
                        out[q] = digit(e, top - out[q][2]) if out[q][2] <= top else ("g", e)
                else:
                    b0 = yield_from // 2
                    e = field_as(cut(s, b0, (end + 1) // 2 - b0), "P")
                    for q in range(i, j + 1):
                        out[q] = digit(e, j - 1 - q) if q < j else ("g", e)
            i = j + 1
        else:
            i += 1
    return out


def read_packed(cells: list[Any]) -> Any:
    """The number in packed bytes, or None."""
    if any(c is None for c in cells):
        return None
    row = [h for c in cells for h in c]
    a, z = row[0], row[-1]
    if (
        len(row) > 2
        and isinstance(a, tuple)
        and isinstance(z, tuple)
        and a[0] == z[0] == "r"
        and a[1][0] == z[1][0] == "f"
        and a[1][1] == z[1][1]
        and a[1][5] == z[1][5]
        and a[2] % 2 == 0
        and z[2] % 2
        and all(row[i] == ("r", a[1], a[2] + i) for i in range(len(row) - 1))
    ):
        first, last = a[1][2] + a[2] // 2, z[1][2] + z[2] // 2
        if first + len(cells) - 1 < last < first + 16:  # the first digits with the sign that stands behind the others: the places behind the point are left out
            return ("x10", a[1][:2] + (first, "P", last - first + 1, a[1][5]), len(row) - 2 * (last - first + 1))
    row = raw_digits(row, False)
    return number(row[:-1], row[-1]) if row else None


def read_zoned(cells: list[tuple[Any, ...]]) -> Any:
    if any(c is None for c in cells):
        return None
    row = raw_digits([c[1] for c in cells], True)
    return number(row, cells[-1][0]) if row else None


def read_binary(cells: Any) -> Any:
    """A binary number or an address."""
    if any(c is None for c in cells):
        return None
    row = [h for c in cells for h in c]
    if all(isinstance(h, int) for h in row):
        v = 0
        for h in row:
            v = v * 16 + h
        return num(v - (1 << 4 * len(row)) if row[0] >= 8 else v)
    first = row[0]
    if isinstance(first, tuple):
        if first[0] == "W":  # with the end-of-list bit
            first = ("w",) + first[1:]
        if first[0] == "w" and first[2] + len(row) == 2 * first[3] and all(h[:2] == ("w", first[1]) and h[2] == first[2] + i for i, h in enumerate(row) if i):
            found: Expr = first[1]
            return found
        if first[0] == "r" and first[2] % 2 == 0 and all(isinstance(h, tuple) and h[:2] == first[:2] and h[2] == first[2] + i for i, h in enumerate(row)):
            return field_as(cut(first[1], first[2] // 2, len(cells)), "B")
    # zeros in front of a shorter number
    k = 0
    while k < len(cells) and cells[k] == (0, 0):
        k += 1
    if k and k < len(cells):
        e = read_binary(cells[k:])
        if e is not None and not isnum(e):
            return e
    return None


def is_digit(h: Any) -> bool:
    return isinstance(h, int) and h <= 9 or isinstance(h, tuple) and h[0] == "d"


def is_zoned(cells: list[tuple[Any, ...]]) -> bool:
    """digits of a computed number, each with a zone"""
    return (
        all(is_digit(c[1]) for c in cells)
        and all(c[0] == 15 for c in cells[:-1])
        and (cells[-1][0] in (15, 12, 13) or isinstance(cells[-1][0], tuple) and cells[-1][0][0] == "g")
    )


def signed_new(cells: list[tuple[Any, ...]]) -> bool:
    """a zoned field whose sign was taken off (F) or set to plus (C)"""
    return (
        cells[-1][0] in (15, 12)
        and len(runs([h for c in cells for h in c])) <= 4
        and all(isinstance(c[1], tuple) and c[1][0] == "r" and c[1][2] % 2 for c in cells)
    )


def piece(cells: list[Any], i: int, end: int) -> int:
    """The end of the longest piece from i on that is one thing: constant bytes, a part of one string or number, digits with zones, a zoned
    field with another sign. i if there is none. Looks at every place only as often as pieces start in front of it in the same few runs."""
    a, j = cells[i][0], i
    if isinstance(a, int):
        while j < end and isinstance(cells[j][0], int) and isinstance(cells[j][1], int):
            j += 1
    elif a[0] in "rw" and a[2] % 2 == 0:
        k = a[2]
        while j < end and all(isinstance(h, tuple) and h[0] == a[0] and h[2] == k + m and h[1] == a[1] for m, h in enumerate(cells[j])):
            j, k = j + 1, k + 2
    k = i
    while k < end and cells[k][0] == 15 and is_digit(cells[k][1]):
        k += 1
    if k < end and is_digit(cells[k][1]) and (cells[k][0] in (12, 13) or isinstance(cells[k][0], tuple) and cells[k][0][0] == "g"):
        k += 1
    j, k = max(j, k), i
    row: list[list[Any]] = []
    while k < end and isinstance(cells[k][1], tuple) and cells[k][1][0] == "r" and cells[k][1][2] % 2:
        row = runs(cells[k], row)
        if len(row) > 4:
            break
        k += 1
        if cells[k - 1][0] in (15, 12):
            j = max(j, k)
    return j


def content(cells: list[Any]) -> tuple[Any, ...]:
    """What the bytes hold: (expression, kind)."""
    n = len(cells)
    if any(c is None or None in c for c in cells):
        return None, "X"
    row = [h for c in cells for h in c]
    if all(isinstance(h, int) for h in row):
        return ("s", bytes(c[0] << 4 | c[1] for c in cells)), "X"
    r = runs(row)
    if n in (2, 4, 8) and len(r) == 2 and r[0][0] == 0 and r[1][0][0] == "w" and read_binary(cells):
        return read_binary(cells), "B"
    if len(r) == 1 and r[0][0][0] == "r" and r[0][0][2] % 2 == 0:
        s = cut(r[0][0][1], r[0][0][2] // 2, n)
        return s, "X"
    if len(r) == 1 and r[0][0][0] == "w":
        return read_binary(cells), "B"
    if is_zoned(cells):
        return read_zoned(cells), "Z"
    if signed_new(cells):
        e = read_zoned(cells)  # a zoned field with another sign
        if e is not None:
            return e, "Z"
    if (
        isinstance(row[-1], tuple)
        and row[-1][0] == "g"
        or row[-1] in (12, 13, 15)
        and all(isinstance(h, int) and h <= 9 or isinstance(h, tuple) and h[0] in "dr" for h in row[:-1])
    ):
        e = read_packed(cells)
        if e is not None:
            return e, "P"
    parts: list[tuple[Expr, str, int]]
    parts, i = [], 0  # pieces one after the other
    while i < n:
        j = piece(cells, i, n if i else n - 1)
        if j == i:
            return None, "X"
        e, k = content(cells[i:j])
        if e is None:
            return None, "X"
        a = parts[-1][0] if parts else None
        if (
            a
            and a[0] == e[0] == "f"
            and k == parts[-1][1] == "X"
            and (a[1], a[5]) == (e[1], e[5])
            and a[4] == parts[-1][2]
            and a[2] + a[4] == e[2]
            and e[4] == j - i
        ):
            parts[-1] = (a[:4] + (a[4] + e[4],) + a[5:], "X", a[4] + e[4])
        else:
            parts.append((e, k, j - i))
        i = j
    return (parts[0][0] if len(parts) == 1 else ("cat", tuple(parts))), "X"


def text(b: Any) -> Any:
    return ebc(b)


def printable(b: bytes) -> bool:
    s = ebc(b)
    return all(32 <= ord(c) < 127 or c in "¬¢£" for c in s) and all(x >= 0x40 for x in b)
