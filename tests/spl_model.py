"""A reader of the few SPL commands the gateway composes, for tests: an independent oracle of what a
composed search asks and of what it would answer over given events.

It is written from Splunk's Search Reference, not from the composer, and it reads nothing it does not
know: an unknown command, function, word or character is a SplError. What it holds Splunk to:
in a search NOT binds before OR and OR before AND, a value is compared without regard to case and a
quoted phrase is looked for in the raw text; in an expression AND binds before OR, comparisons regard
case and a missing field is null, which makes a comparison, a sum or a joined text null; stats and tstats
drop an event whose BY field is null (tstats unless `fillnull_value` is given); tstats sees only
fields written at index time. It is no Splunk: only a real one shows how a real one behaves."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

Event = Mapping[str, Any]


class SplError(Exception):
    pass


_TOKEN = re.compile(
    r"""\s*(?:(?P<string>"[^"\\]*")|(?P<quoted>'[^'\\]*')|(?P<number>[0-9]+(?:\.[0-9]+)?(?![A-Za-z0-9_.*]))"""
    r"""|(?P<word>[A-Za-z0-9_][A-Za-z0-9_.*]*)|(?P<op>!=|<=|>=|[=<>()|,+*/%.-]))""")


def tokens(text: str) -> list[tuple[str, str]]:
    out, at = [], 0
    text = text.rstrip()
    while at < len(text):
        match = _TOKEN.match(text, at)
        if match is None:
            raise SplError(f"unreadable at {at}: {text[at:at + 20]!r}")
        kind = str(match.lastgroup)
        out.append((kind, match.group(kind)))
        at = match.end()
    return out


class _Reader:
    def __init__(self, items: Sequence[tuple[str, str]]) -> None:
        self.items, self.at = list(items), 0

    def peek(self, ahead: int = 0) -> tuple[str, str]:
        return self.items[self.at + ahead] if self.at + ahead < len(self.items) else ("end", "")

    def next(self) -> tuple[str, str]:
        found = self.peek()
        self.at += 1
        return found

    def take(self, text: str) -> bool:
        if self.peek()[0] in ("op", "word") and self.peek()[1] == text:
            self.at += 1
            return True
        return False

    def expect(self, text: str) -> None:
        if not self.take(text):
            raise SplError(f"expected {text}, found {self.peek()}")

    def done(self) -> None:
        if self.peek()[0] != "end":
            raise SplError(f"left over: {self.items[self.at:]}")


# --- search terms --------------------------------------------------------------------------------


@dataclass
class Scope:
    """What a search is bounded by: its indexes and its (earliest, latest) pairs."""

    indexes: list[str] = field(default_factory=list)
    times: list[tuple[int, int]] = field(default_factory=list)


type Term = tuple[Any, ...]


def _search(reader: _Reader) -> Term:
    """AND of ORs: ("and"|"or", parts), ("not", part), ("is", field, value), ("raw", phrase), ("time", key, n)."""
    parts = [_ors(reader)]
    while reader.peek()[0] != "end" and reader.peek()[1] != ")":
        reader.take("AND")
        parts.append(_ors(reader))
    return ("and", *parts) if len(parts) > 1 else parts[0]


def _ors(reader: _Reader) -> Term:
    parts = [_nots(reader)]
    while reader.take("OR"):
        parts.append(_nots(reader))
    return ("or", *parts) if len(parts) > 1 else parts[0]


def _nots(reader: _Reader) -> Term:
    if reader.take("NOT"):
        return ("not", _nots(reader))
    kind, text = reader.next()
    if (kind, text) == ("op", "("):
        inner = _search(reader)
        reader.expect(")")
        return inner
    if kind == "string":
        return ("raw", text[1:-1])
    if kind != "word" or "*" in text:
        raise SplError(f"no term: {kind} {text}")
    reader.expect("=")
    kind, value = reader.next()
    if text in ("earliest", "latest"):
        if kind != "number":
            raise SplError("a time that is no epoch")
        return ("time", text, int(value))
    if kind == "string":
        return ("is", text, value[1:-1])
    if (kind, value) == ("op", "*"):
        return ("is", text, "*")
    raise SplError(f"a value outside quotes: {value}")


def _same(held: object, value: str) -> bool:
    if held is None:
        return False
    pattern = ".*".join(re.escape(part) for part in value.split("*"))
    return re.fullmatch(pattern, str(held), re.IGNORECASE | re.DOTALL) is not None


def _passes(term: Term, event: Event) -> bool:
    head, *rest = term
    if head == "and":
        times = [r for r in rest if r[0] == "time"]
        if times:
            bounds = {key: n for _, key, n in times}
            if not bounds.get("earliest", -math.inf) <= event["_time"] < bounds.get("latest", math.inf):
                return False
        return all(_passes(r, event) for r in rest if r[0] != "time")
    if head == "or":
        return any(_passes(r, event) for r in rest)
    if head == "not":
        return not _passes(rest[0], event)
    if head == "raw":
        words = re.escape(rest[0].lower())
        return re.search(rf"(?<![a-z0-9]){words}(?![a-z0-9])", str(event["_raw"]).lower()) is not None
    if head == "is":
        return _same(event.get(rest[0]), rest[1])
    raise SplError(f"{head} alone")


def scope_of(term: Term) -> Scope:
    """The indexes and times that every event of the search must have, from its first two terms."""
    if term[0] != "and":
        raise SplError("a search without a scope")
    scope, rest = Scope(), list(term[1:])
    first = rest.pop(0)
    for one in first[1:] if first[0] == "or" else [first]:
        if one[:2] != ("is", "index"):
            raise SplError("a search that does not start with its index")
        scope.indexes.append(one[2])
    pairs = rest[0][1:] if rest and rest[0][0] == "or" else [("and", *rest[:2])]
    for pair in pairs:
        if [p[:2] for p in pair[1:]] != [("time", "earliest"), ("time", "latest")]:
            raise SplError("a search without its time after its index")
        scope.times.append((pair[1][2], pair[2][2]))
    return scope


def leaves(term: Term) -> list[Term]:
    """Every (field, value) and phrase of the terms, wherever it stands."""
    if term[0] in ("and", "or", "not"):
        return [leaf for part in term[1:] for leaf in leaves(part)]
    return [term]


# --- expressions ---------------------------------------------------------------------------------

type Value = Any
type Expr = Callable[[Event], Value]


def _num(value: Value) -> float | int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return float(value) if "." in str(value) else int(value)
    except ValueError:
        return None


def _text(value: Value) -> str:
    return str(int(value)) if isinstance(value, float) and value == int(value) else str(value)


def _or(reader: _Reader) -> Expr:
    left = _and(reader)
    while reader.take("OR"):
        a, b = left, _and(reader)
        left = lambda e, a=a, b=b: a(e) is True or b(e) is True
    return left


def _and(reader: _Reader) -> Expr:
    left = _not(reader)
    while reader.take("AND"):
        a, b = left, _not(reader)
        left = lambda e, a=a, b=b: a(e) is True and b(e) is True
    return left


def _not(reader: _Reader) -> Expr:
    if reader.take("NOT"):
        inner = _not(reader)
        return lambda e: None if inner(e) is None else inner(e) is not True
    return _compare(reader)


_COMPARE: dict[str, Callable[[Any, Any], bool]] = {
    "=": lambda a, b: a == b, "!=": lambda a, b: a != b, "<": lambda a, b: a < b, ">": lambda a, b: a > b,
    "<=": lambda a, b: a <= b, ">=": lambda a, b: a >= b,
}


def _compare(reader: _Reader) -> Expr:
    left = _plus(reader)
    if reader.peek()[0] == "op" and reader.peek()[1] in _COMPARE:
        test, right = _COMPARE[reader.next()[1]], _plus(reader)

        def compared(e: Event) -> bool | None:
            a, b = left(e), right(e)
            if a is None or b is None:
                return None
            x, y = _num(a), _num(b)
            return test(x, y) if x is not None and y is not None else test(str(a), str(b))
        return compared
    return left


def _plus(reader: _Reader) -> Expr:
    left = _times(reader)
    while reader.peek() in (("op", "+"), ("op", "-"), ("op", ".")):
        sign, a, b = reader.next()[1], left, _times(reader)

        def added(e: Event, a: Expr = a, b: Expr = b, sign: str = sign) -> Value:
            x, y = a(e), b(e)
            if x is None or y is None:
                return None
            if sign == ".":
                return _text(x) + _text(y)
            x, y = _num(x), _num(y)
            return None if x is None or y is None else x + y if sign == "+" else x - y
        left = added
    return left


def _times(reader: _Reader) -> Expr:
    left = _unit(reader)
    while reader.peek() in (("op", "*"), ("op", "/"), ("op", "%")):
        sign, a, b = reader.next()[1], left, _unit(reader)

        def scaled(e: Event, a: Expr = a, b: Expr = b, sign: str = sign) -> Value:
            x, y = _num(a(e)), _num(b(e))
            if x is None or y is None:
                return None
            return x * y if sign == "*" else x / y if sign == "/" else math.fmod(x, y)
        left = scaled
    return left


def _like(text: str, pattern: str) -> bool:
    expression = "".join(".*" if c == "%" else "." if c == "_" else re.escape(c) for c in pattern)
    return re.fullmatch(expression, text, re.DOTALL) is not None


def _case(*args: Expr) -> Expr:
    if len(args) % 2:
        raise SplError("case takes pairs")
    return lambda e: next((args[i + 1](e) for i in range(0, len(args), 2) if args[i](e) is True), None)


def _of_values(function: Callable[..., Value]) -> Callable[..., Expr]:
    def built(*args: Expr) -> Expr:
        def run(e: Event) -> Value:
            values = [a(e) for a in args]
            return None if any(v is None for v in values) else function(*values)
        return run
    return built


_FUNCTIONS: dict[str, Callable[..., Expr]] = {
    "case": _case,
    "if": lambda test, yes, no: lambda e: yes(e) if test(e) is True else no(e),
    "true": lambda: lambda e: True,
    "null": lambda: lambda e: None,
    "isnull": lambda a: lambda e: a(e) is None,
    "coalesce": lambda *args: lambda e: next((v for a in args if (v := a(e)) is not None), None),
    "len": _of_values(lambda v: len(_text(v))),
    "lower": _of_values(lambda v: _text(v).lower()),
    "like": _of_values(lambda v, p: _like(_text(v), p)),
    "match": _of_values(lambda v, pattern: re.search(pattern, _text(v)) is not None),
    "in": _of_values(lambda v, *listed: _text(v) in listed),
    "tonumber": _of_values(_num),
    # The user's own time zone, here two hours east of UTC.
    "strftime": _of_values(lambda v, form: datetime.fromtimestamp(v, timezone(timedelta(hours=2))).strftime(form)),
    "floor": _of_values(lambda v: math.floor(_num(v) or 0)),
    "max": _of_values(max),
    "tostring": _of_values(_text),
    "trim": _of_values(lambda v: _text(v).strip()),
    "mvcount": _of_values(len),
    "mvindex": _of_values(lambda v, first, last: v[first:last + 1] if 0 <= first <= last < len(v) else None),
    "mvjoin": _of_values(lambda v, between: between.join(v)),
    "abs": _of_values(lambda v: abs(_num(v) or 0)),
    "substr": _of_values(lambda v, start, length: _text(v)[start - 1:start - 1 + length]),
}


def _unit(reader: _Reader) -> Expr:
    kind, text = reader.next()
    if (kind, text) == ("op", "("):
        inner = _or(reader)
        reader.expect(")")
        return inner
    if (kind, text) == ("op", "-"):
        inner = _unit(reader)
        return lambda e: None if (v := _num(inner(e))) is None else -v
    if kind == "number":
        number = _num(text)
        return lambda e: number
    if kind == "string":
        return lambda e: text[1:-1]
    if kind == "quoted":
        return lambda e: e.get(text[1:-1])
    if kind != "word" or "*" in text or "." in text:
        raise SplError(f"no value: {text}")
    if not reader.take("("):
        if text.upper() in ("AND", "OR", "NOT"):
            raise SplError("a word of the language as a field")
        return lambda e: e.get(text)
    if text not in _FUNCTIONS:
        raise SplError(f"unknown function {text}")
    args = []
    while not reader.take(")"):
        args.append(_or(reader))
        if reader.peek() != ("op", ")"):
            reader.expect(",")
    return _FUNCTIONS[text](*args)


# --- commands ------------------------------------------------------------------------------------


def _where(reader: _Reader, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    test = _or(reader)
    return [row for row in rows if test(row) is True]


def _eval(reader: _Reader, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    steps = []
    while True:
        kind, name = reader.next()
        if kind != "word":
            raise SplError("eval without a name")
        reader.expect("=")
        steps.append((name, _or(reader)))
        if not reader.take(","):
            break
    for row in rows:
        for name, expression in steps:
            value = expression(row)
            row.pop(name, None)
            if value is not None:
                row[name] = value
    return rows


_AGGREGATES: dict[str, Callable[[list[Any]], Any]] = {
    "sum": lambda v: sum(v) if v else None, "avg": lambda v: sum(v) / len(v) if v else None,
    "min": lambda v: min(v, default=None), "max": lambda v: max(v, default=None),
}


def _names(reader: _Reader) -> list[str]:
    names = []
    while reader.peek()[0] in ("word", "quoted"):
        names.append(reader.next()[1])
        reader.take(",")
    return names


def _stats(reader: _Reader, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    asked: list[tuple[str, str | None, str]] = []
    while reader.peek()[0] == "word" and reader.peek()[1] != "BY":
        what, of = reader.next()[1], None
        if reader.take("("):
            of = reader.next()[1]
            reader.expect(")")
        reader.expect("AS")
        asked.append((what, of, reader.next()[1]))
        reader.take(",")
    by = _names(reader) if reader.take("BY") else []
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {} if by else {(): []}
    for row in rows:
        if all(row.get(b) is not None for b in by):
            groups.setdefault(tuple(_text(row[b]) for b in by), []).append(row)
    out = []
    for key, members in groups.items():
        made: dict[str, Any] = dict(zip(by, key, strict=True))
        for what, of, name in asked:
            held = [r[of] for r in members if r.get(of) is not None] if of else members
            if what == "count":
                made[name] = len(held)
            elif what == "dc":
                made[name] = len({_text(h) for h in held})
            elif what in ("first", "last", "values"):
                if held:
                    made[name] = sorted({_text(h) for h in held}) if what == "values" else held[0 if what == "first" else -1]
            elif what in _AGGREGATES:
                value = _AGGREGATES[what]([n for h in held if (n := _num(h)) is not None])
                if value is not None:
                    made[name] = value
            else:
                raise SplError(f"unknown aggregate {what}")
        out.append(made)
    return out


def _eventstats(reader: _Reader, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    (made,) = _stats(reader, rows)
    return [{**row, **made} for row in rows]


def _streamstats(reader: _Reader, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One running sum, the row itself included; a row without a BY field gets none."""
    for word in ("sum", "("):
        reader.expect(word)
    of = reader.next()[1]
    for word in (")", "AS"):
        reader.expect(word)
    name = reader.next()[1]
    reader.expect("BY")
    by, sums = _names(reader), dict[tuple[Any, ...], float]()
    for row in rows:
        key = tuple(row.get(b) for b in by)
        if None not in key:
            sums[key] = sums.get(key, 0) + (_num(row.get(of)) or 0)
            row[name] = sums[key]
    return rows


def _sort(reader: _Reader, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kind, most = reader.next()
    if kind != "number":
        raise SplError("sort without its count keeps 10000 rows")
    keys = []
    while reader.peek()[0] == "op":
        sign = reader.next()[1]
        reader.expect("num")
        reader.expect("(")
        keys.append((sign, reader.next()[1]))
        reader.expect(")")
        reader.take(",")
    for sign, name in reversed(keys):
        rows.sort(key=lambda r, n=name: (_num(r.get(n)) is not None, _num(r.get(n)) or 0), reverse=sign == "-")
    return rows[: int(most) or None]  # 0 keeps all


def _fieldsummary(reader: _Reader, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for word in ("maxvals", "="):
        reader.expect(word)
    reader.next()
    out = []
    for name in sorted({k for row in rows for k in row if not k.startswith("_")}):
        held = [_text(row[name]) for row in rows if name in row]
        out.append({"field": name, "count": len(held), "distinct_count": len(set(held)),
                    "numeric_count": sum(_num(h) is not None for h in held), "values": json.dumps(held[:1])})
    return out


def _table(reader: _Reader, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    names = _names(reader)
    return [{n: row[n] for n in names if n in row} for row in rows]


def _head(reader: _Reader, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return rows[: int(reader.next()[1])]


def _rename(reader: _Reader, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    names = {}
    while reader.peek()[0] != "end":
        old = reader.next()[1]
        reader.expect("AS")
        names[old] = reader.next()[1]
        reader.take(",")
    return [{names.get(k, k): v for k, v in row.items()} for row in rows]


_COMMANDS = {"where": _where, "eval": _eval, "stats": _stats, "eventstats": _eventstats, "streamstats": _streamstats, "sort": _sort, "table": _table,
             "head": _head, "rename": _rename, "fieldsummary": _fieldsummary}


@dataclass
class Read:
    """One search, read: its scope, its terms and its commands."""

    scope: Scope
    term: Term
    commands: list[tuple[str, list[tuple[str, str]]]]
    counts: bool = False
    fill: str | None = None
    by: list[str] = field(default_factory=list)


def read(spl: str) -> Read:
    body = re.sub(r"\x60{3}mfr sub_hash=[0-9a-f]{16} req=[0-9a-f]{32}\x60{3}$", "", spl.rstrip()).rstrip()
    parts: list[list[tuple[str, str]]] = [[]]
    for token in tokens(body):
        if token == ("op", "|"):
            parts.append([])
        else:
            parts[-1].append(token)
    counts = not parts[0]
    if counts:
        parts.pop(0)
    head = _Reader(parts.pop(0))
    fill, by = None, []
    if counts:
        for word in ("tstats", "fillnull_value", "="):
            head.expect(word)
        fill = head.next()[1][1:-1]
        head.expect("count")
        head.expect("where")
        end = next((i for i, t in enumerate(head.items) if t == ("word", "by")), len(head.items))
        after = _Reader(head.items[end + 1:])
        by = _names(after)
        after.done()
        head.items = head.items[:end]
    else:
        head.expect("search")
    term = _search(head)
    head.done()
    commands = []
    for part in parts:
        if not part or part[0][0] != "word" or part[0][1] not in _COMMANDS:
            raise SplError(f"unknown command {part[:1]}")
        commands.append((part[0][1], part[1:]))
    return Read(scope_of(term), term, commands, counts, fill, by)


def answer(spl: str, events: Sequence[Event], indexed: frozenset[str] = frozenset()) -> tuple[list[dict[str, Any]], int]:
    """The rows of a search over `events`, and how many events it read (0 for a count from the index,
    which sees only the fields of `indexed` beside index, sourcetype, source and host)."""
    search = read(spl)
    known = indexed | {"index", "sourcetype", "source", "host", "_time", "_raw"}
    if search.counts:
        events = [{k: v for k, v in e.items() if k in known} for e in events]
    rows = [dict(e) for e in events if _passes(search.term, e)]
    seen = 0 if search.counts else len(rows)
    if search.counts:
        groups: dict[tuple[str, ...], int] = {}
        for row in rows:
            key = tuple(str(search.fill if row.get(b) is None else row[b]) for b in search.by)
            groups[key] = groups.get(key, 0) + 1
        rows = [{**dict(zip(search.by, key, strict=True)), "count": n} for key, n in groups.items()]
        if not search.by and not rows:
            rows = [{"count": 0}]
    for name, rest in search.commands:
        reader = _Reader(rest)
        rows = _COMMANDS[name](reader, rows)
        reader.done()
    return rows, seen
