# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The text in the pieces that a conversation asks for: what the program is and how its paragraphs go together, the lines from an offset on, and
the place where it failed with what the statement works on and what sets that. All offsets are those from the start of the program."""

from __future__ import annotations

import bisect
import re
import time
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, Any, NamedTuple

from rosetta.program_reader import bounds, instructions
from rosetta.program_reader.enterprise_cobol import flow, head, lift, render, shape
from rosetta.program_reader.enterprise_cobol.limit import Limit
from rosetta.program_reader.enterprise_cobol.program import HEAD, begins, opened

if TYPE_CHECKING:
    from rosetta.program_reader.enterprise_cobol.disasm import Ins
    from rosetta.program_reader.enterprise_cobol.module import Module
    from rosetta.program_reader.enterprise_cobol.program import Program
    from rosetta.program_reader.enterprise_cobol.render import Row
    from rosetta.program_reader.enterprise_cobol.values import Expr

LINE_MAX = 240
LISTED = 12  # places in one list
SETTERS = 8  # statements shown for one field
FIELDS = 150  # fields listed behind a part
RUN = 8  # so many fields set to a constant one after the other are told together
LEGEND = (
    "This is COBOL told from the instructions; the names of fields and paragraphs are not in the module. W+1B0(P3) is the field at offset 1B0 of WORKING-STORAGE, "
    "3 bytes, packed (Z zoned, B binary, E floating point, X characters, * length not known, [ ] subscript). L1, L2 ... are items of the LINKAGE SECTION, F:DD is the "
    "record of the file with that DD name. P-0A48 is the paragraph at offset 0A48. * 100 and / 100 move the decimal point, whose place is not known. "
    "? marks what is guessed, known only from the book or not understood; a line without it is what the instructions do, also where its logic looks strange."
)
MOVED = re.compile(r"MOVE '([^']*)' TO (.+)")
SIMPLE = re.compile(r"MOVE (0|SPACES|ZEROS|LOW-VALUES|HIGH-VALUES) TO (\S+)$")
WORK = re.compile(
    r"(?:OPEN(?: (?:INPUT|OUTPUT|I-O|EXTEND|F:\S+))+|CLOSE(?: F:\S+)+|(?:READ|WRITE|REWRITE|DELETE|START|RETURN|RELEASE|SORT) \S+|PERFORM P-\w+(?: THRU P-\w+)?|CALL (?:'[^']*'|\S+)"
    r"|EXEC CICS(?: (?!END-)[A-Z][A-Z-]*(?![A-Z(-]))+|EXEC SQL \S+|STOP RUN|GOBACK|ACCEPT \S+ FROM \S+(?: \S+)?|DISPLAY (?:'[^']{0,40}'?|\S+))"
)
WITH = re.compile(r"\b(?:DATASET|FILE|MAP|PROGRAM|TRANSID|QUEUE|QNAME)\(('[^']*'|[^()\s]+\([^()]*\))\)")
OPERANDS = re.compile(r"\b(DATASET|FILE|MAP|MAPSET|PROGRAM|TRANSID|QUEUE|QNAME)\(('[^']*'|[^()\s]+\([^()]*\))\)")
GOES = re.compile(r"(PERFORM |PROCEDURE |THRU )?P-([0-9A-F]{4,})")


HERE, OPEN = "here", "open"


class Link(NamedTuple):
    """One statement that leads out of the program. `to`: the name it gives, "" where that is not known; `by`: the field that
    holds the name, whose first value `to` is then, and of SQL the kind of statement. `way`: `HERE` where the address of a
    place in this module is called, `OPEN` where the binder left the name without an address; "" where the name is looked for
    when the program runs, or is not known."""

    how: str
    to: str = ""
    by: str = ""
    at: int = 0
    sure: bool = True
    way: str = ""


def entry(p: Program) -> list[tuple[int, dict[Any, Any]]]:
    """what the registers hold when the program is called"""
    return [(p.main, {1: ("p", "DSA", 0), 2: ("p", "PARM", 0), 9: ("p", "TGT", 0), 12: ("p", "CAA0", 0), 13: ("p", "DSA0", 0), 15: ("p", "M", p.main)})]


def listed(them: list[str], most: int = LISTED, between: str = " ") -> str:
    most = bounds.most(most)
    return between.join(them[:most]) + (f" and {len(them) - most} more" if len(them) > most else "")


def short(text: str, most: int = LINE_MAX) -> str:
    """The way out for every line: what is cut off does not take a doubt with it."""
    if len(text) <= (most := bounds.most(most)):
        return text
    return text[: most - 6] + (" ... ?" if "?" in text[most - 6 :] else " ...")


def doubtful(r: Row) -> bool:
    return r.text.endswith("?")


def brief(r: Row, what: str) -> str:
    """The way out for what is told of a statement in fewer words: its doubt goes with it."""
    return f"{what} ?" if doubtful(r) and not what.endswith("?") else what


def place_of(r: Row) -> str:
    return brief(r, f"{r.at or 0:04X}")


def share(over: float, programs: int) -> Limit:
    """for the first of so many programs that are left: one that needs very long leaves half of the time to the others"""
    return Limit(max(over - time.monotonic(), 1e-6) / (2 if programs > 1 else 1))


class View:
    """One program, read once. at: a place in it that will be asked for."""

    def __init__(self, p: Program, at: int | None = None) -> None:
        self.p, clock = p, p.limit
        f = flow.Flow(p)
        clock.phase(0.35)
        f.run(entry(p))
        clock.phase(0.55)
        self.f = f
        self.l = lift.Lift(f)
        self.asked: list[Ins] = []  # the instructions that end and that begin there
        if at is not None:
            o = at + p.base
            self.asked = [k for k in (f.ins.get(q) for q in (o - 6, o - 4, o - 2, o)) if k is not None and o in (k.at, k.at + k.size)]
            self.l.watched = frozenset(k.at for k in self.asked)
        self.l.run(p.main)
        clock.phase(0.7)
        self.s = shape.Shape(self.l)
        w = render.Writer(self.l, self.s)
        self.rows = w.write()
        self.t = w.t
        clock.phase(1)
        self.files = head.files(self.l, self.t, self.s.items)
        self.data = head.data(self.l, self.t, self.s.items)
        self.keys: list[int] = []  # for each line the smallest offset from there on
        low = p.end - p.base
        for r in reversed(self.rows):
            low = min(low, r.at) if r.at is not None else low
            self.keys.append(low)
        self.keys.reverse()
        self.performed: dict[int, list[str]] = {}
        self.reached: dict[int, list[str]] = {}
        for r in self.rows:
            for how, to in GOES.findall(r.text) if r.at is not None else ():
                if how != "THRU ":
                    (self.performed if how else self.reached).setdefault(int(to, 16), []).append(place_of(r))

    def remarks(self) -> list[str]:
        """what is missing or not sure in the whole text"""
        body = [str(r) for r in self.rows]
        return [x for x in head.program(self.p)[2:] + head.counts(self.p, body) + head.broken(self.l) + head.unseen(self.l) if x.startswith("?")]

    def unread(self) -> bool:
        """Whether calls or names can be missing: the time was over, or a part stands as instructions."""
        l = self.l
        return l.f.cut_short or l.late is not None or l.rest is not None or l.untold > 0 or bool(l.broken)

    def limits(self, rows: list[Row]) -> list[str]:
        """why statements of the whole program can be wrong or missing, and what in these lines only the book tells"""
        shown = {r.item.first for r in rows if r.item is not None}
        book = [w for w, places in self.l.unseen.items() if not shown.isdisjoint(places)]
        out = [x for x in head.program(self.p) if x.startswith("?")] + head.broken(self.l)
        return out + ([short(f"{head.BOOK}: {'; '.join(book)}")] if book else [])

    def title(self) -> str:
        p, c = self.p, self.p.compiled
        when = f"{c[:4]}-{c[4:6]}-{c[6:8]} {c[8:10]}:{c[10:12]}" if len(c) == 14 and c.isdigit() else c
        return f"COBOL program {p.name}, {p.compiler} {p.release}, compiled {when}."

    # ---- what it is
    def overview(self, most: int = 6000) -> list[str]:
        lines = [r for r in self.rows if r.at is not None]
        out = [self.title(), " Options: " + " ".join(self.p.options)]
        out.append(
            f" The compiler counted {self.p.n_proc} statements; the text has {len(lines)} lines, {sum(r.text.endswith('?') for r in lines)} of them with ?."
        )
        out += [" " + x for x in self.remarks()]
        out += [" " + x for x in self.capped(self.files, 24) + self.capped(head.areas(self.l), 12) + self.capped(head.sql(self.l, self.s.items, self.t), 12)]
        for title, found in self.used():
            out.append(f" {title}: " + listed([f"{what} at {listed([f'{o:04X}' for o in where], 4)}" for what, where in found.items()], 25, "; "))
        out = [short(x, 2 * LINE_MAX) for x in out]
        room = most - sum(len(x) + 1 for x in out) - 400
        rows = self.paragraphs()
        out.append(f" Its {len(rows)} paragraphs, in their order:")
        for n, (_, x) in enumerate(rows):
            room -= len(x) + 1
            if room < 0:
                out.append(f" and {len(rows) - n} more, at " + listed([f"{o:04X}" for o, _ in rows[n:]], 60))
                break
            out.append(x)
        return out

    @staticmethod
    def capped(them: list[Any], most: int) -> list[Any]:
        return them[:most] + ([f"and {len(them) - most} more"] if len(them) > most else [])

    def used(self) -> Iterator[tuple[str, dict[str, list[int]]]]:
        """the programs it calls and its commands to CICS and DB2, each with its places"""
        calls: dict[str, list[int]] = {}
        cics: dict[str, list[int]] = {}
        sql: dict[str, list[int]] = {}
        for r in self.rows:
            m = WORK.match(r.text) if r.at is not None else None
            if m is None or r.at is None:
                continue
            what = m.group()
            if what.startswith("CALL "):
                said = self.data.get(r.fields[0], "") if r.fields and not what.startswith("CALL '") else ""
                value = re.search(r" VALUE ('[^']*')", said)
                to = what[5:] + (f" = {value.group(1)} at first" if value else "")
                calls.setdefault(brief(r, to), []).append(r.at)
            elif what.startswith("EXEC CICS"):
                cics.setdefault(brief(r, what[10:] + self.operand(r) or "?"), []).append(r.at)
            elif what.startswith("EXEC SQL"):
                sql.setdefault(brief(r, what[9:]), []).append(r.at)
        for title, found in (("Calls", calls), ("EXEC CICS", cics), ("EXEC SQL (the texts of the statements are not in the module)", sql)):
            if found:
                yield title, found

    def links(self) -> Iterator[Link]:
        """What this program calls and uses, a statement each."""
        for r in self.rows:
            if r.at is None or r.item is None:
                continue
            kind, sure = r.item.kind, not doubtful(r)
            if kind == "call":
                to = r.item.to
                if isinstance(to, str):
                    yield Link("CALL", by=to, at=r.at, sure=sure, way=HERE if to.endswith(" of the module") else "")
                elif to[0] == "s":
                    yield Link("CALL", str(self.t.expr(("s", to[1].rstrip(b"\x40")))).strip("'"), at=r.at, sure=sure, way=getattr(r.item, "way", ""))
                else:
                    yield from self.by_field("CALL", r.text.split(" ")[1], r, sure)
            elif kind == "sql":
                yield Link("SQL", r.item.sql.name if r.item.sql.ok else "", r.text.split(" ")[2], at=r.at, sure=sure)
            elif kind == "cics" and (command := WORK.match(r.text)):
                given = OPERANDS.findall(r.text)
                for word, shown in given or [("", "")]:
                    if word or command.group() == "EXEC CICS LINK" or command.group() == "EXEC CICS XCTL":
                        yield from self.by_field(command.group()[5:] + (f" {word}" if word not in ("", "PROGRAM") else ""), shown, r, sure)

    def by_field(self, how: str, shown: str, r: Row, sure: bool) -> Iterator[Link]:
        """`shown`: a literal, or the field that holds the name. Of a field each name is told that this program itself puts
        there: its first value, and the literals that a MOVE brings."""
        at = r.at or 0
        if shown.startswith("'"):
            yield Link(how, shown.strip("' "), at=at, sure=sure)
            return
        said = next((x for x in (self.data.get(k, "") for k in r.fields) if x.startswith(shown + " ")), "")
        value = re.search(r" VALUE '([^']*)'", said)
        names = {value.group(1).strip(): "at first"} if value else {}
        for other in self.rows:
            if (moved := MOVED.match(other.text)) and shown in moved.group(2).split(" "):
                names.setdefault(moved.group(1).strip(), f"moved there at {other.at or 0:04X}")
        names.pop("", None)
        for name, whence in names.items():
            yield Link(how, name, f"{shown}, {whence}", at, False)
        if not names:
            yield Link(how, "", shown, at, False)

    def operand(self, r: Row) -> str:
        """the file, map or program of a command, by the name that its field holds at first"""
        m = WITH.search(r.text)
        if m is None:
            return ""
        said = next((x for x in (self.data.get(k, "") for k in r.fields) if x.startswith(m.group(1) + " ")), "")
        value = re.search(r" VALUE ('[^']*')$", said)
        return " " + (value.group(1) + " at first" if value else m.group(1))

    def paragraphs(self) -> list[tuple[int, str]]:
        """(offset, what leads there and what it does), one line for each"""
        blocks: list[tuple[int, list[Row]]] = []
        for r in self.rows:
            if r.at is None and r.text.startswith("P-"):
                blocks.append((int(r.text[2:-1], 16), []))
            elif r.at is not None and blocks:
                blocks[-1][1].append(r)
        out = []
        for start, rows in blocks:
            does = {}
            for r in rows:
                m = WORK.match(self.told(r))
                if m is not None:
                    what = re.sub(r"^DISPLAY '([^']*)$", r"DISPLAY '\1...'", m.group()).replace("EXEC SQL", "SQL")
                    does[brief(r, what.replace("EXEC CICS", "CICS") + self.operand(r) if what.startswith("EXEC CICS") else what)] = True
            said = listed(list(does), 9, "; ") or "sets and tests fields, first " + short(self.told(rows[0]), 60) if rows else "nothing"
            out.append((start, short(f" P-{start:04X}, {len(rows)} line{'s' * (len(rows) != 1)}{self.led(start)}: {said}")))
        return out

    @staticmethod
    def told(r: Row) -> str:
        """a statement behind the condition in the same line"""
        return r.text[r.text.rindex(" GO TO ") + 1 :] if r.text.startswith("IF ") and " GO TO " in r.text else r.text

    def led(self, at: int) -> str:
        """from where a paragraph is performed, and what goes to it"""
        out = ""
        for word, found in ((", performed at ", self.performed), (", gone to from ", self.reached)):
            if at in found:
                out += word + listed(list(dict.fromkeys(found[at])), 6)
        return out

    # ---- lines from an offset on
    def goes_on(self, start: int) -> bool:
        """Does a statement stand there or behind it?"""
        return any(r.at is not None and r.at >= start for r in self.rows)

    def part(self, start: int, title: str, most: int, room: int, length: int, then: int | None = None) -> tuple[str, bool]:
        """At most so many lines and characters, then the fields that these lines name; True if they reach the end.
        length: of the section; then: where the next program in it begins."""
        rows = self.rows
        if not self.goes_on(start):
            title = "\n".join([title, *self.limits([])])
            return f"{title}\nNo statement stands at {start:X} or behind it: there the compiler puts its constants and tables.", True
        first = bisect.bisect_left(self.keys, start)
        first = n = first - (first > 0 and self.keys[first] > start)  # the statement that holds the offset
        while n and rows[n - 1].at is None and rows[n - 1].depth < 0:
            n -= 1
        room -= len("\n".join([title, *self.limits(rows)])) + len(LEGEND) + 200
        left, out, fields = room * 3 // 4, [], {}
        inside = self.inside(first) if n == first else ""
        if inside:
            out.append(inside)
        cut = n
        for end, text, named in self.told_together(n):
            left -= len(text) + 1
            if len(out) >= most or left < 0:
                break
            out.append(text)
            fields.update(dict.fromkeys(named))
            cut = end
        whole = cut >= len(rows)
        while not whole and cut > n + 1 and rows[cut - 1].at is None and rows[cut - 1].depth < 0:
            cut -= 1
            out.pop()
        title = "\n".join([title, *self.limits(rows[n:cut])])
        goes_on = then if whole else max(self.keys[cut], start + 1)
        if goes_on is not None:
            title += f"\nLines from {start:X} to before {goes_on:X} of {length:X}; ask for the part from offset {goes_on:X} for the next ones."
        return "\n".join([title, LEGEND, *out, *self.named(fields, room - sum(len(x) + 1 for x in out), FIELDS * max(1, most // 200))]), goes_on is None

    def named(self, fields: dict[Any, None], room: int, most: int) -> list[str]:
        """the lines of the data for the fields of a part"""
        said = [self.data[k] for k in sorted((k for k in fields if k in self.data), key=lambda k: ("WSLF".find(k[0][0]), k[0], k[1], -k[2]))]
        out = ["", "Fields in these lines, with the value they have at first; it can be another one by then:"]
        room -= len(out[1]) + 40
        for n, line in enumerate(said):
            room -= len(line) + 2
            if n == most or room < 0:
                out.append(f" and {len(said) - n} more")
                break
            out.append(" " + short(line))
        return out if said else []

    def told_together(self, n: int) -> Iterator[tuple[int, str, list[Any]]]:
        """(line behind it, text, fields): the lines from n on; a long run of fields that get constants is one line for each constant"""
        rows = self.rows
        while n < len(rows):
            m = n
            while m < len(rows) and rows[m].at is not None and rows[m].depth == rows[n].depth and SIMPLE.match(rows[m].text):
                m += 1
            if m - n < bounds.most(RUN):
                yield n + 1, self.line(n), list(rows[n].fields)
                n += 1
                continue
            into: dict[str, list[str]] = {}
            for r in rows[n:m]:
                found = SIMPLE.match(r.text)
                if found:
                    into.setdefault(found.group(1), []).append(found.group(2))
            texts = []
            for value, names in into.items():
                while names:
                    fit, size = 0, 40 + 2 * rows[n].depth
                    while fit < len(names) and size + len(names[fit]) + 1 <= LINE_MAX:
                        size += len(names[fit]) + 1
                        fit += 1
                    fit = max(fit, 1)
                    texts.append(f"{rows[n].at:04X} to {rows[m - 1].at:04X} {'  ' * rows[n].depth}MOVE {value} TO {' '.join(names[:fit])}")
                    names = names[fit:]
            for i, text in enumerate(texts):
                yield m if i == len(texts) - 1 else n, text, []
            n = m

    def line(self, n: int) -> str:
        r = self.rows[n]
        if r.at is None and r.text.startswith("P-"):
            return short(r.text + self.led(int(r.text[2:-1], 16)).replace(",", " ", 1))
        return short(str(r))

    def inside(self, n: int) -> str:
        """in which paragraph and under which conditions a line stands that is not the first of its paragraph"""
        depth, held = self.rows[n].depth, list[str]()
        for r in reversed(self.rows[:n]):
            if r.at is None and r.text.startswith("P-"):
                return short(f"(in {r.text[:-1]}" + "".join(f", inside {x}" for x in reversed(held)) + ")")
            if 0 <= r.depth < depth and r.text != "END-IF":
                held.append(str(r).strip())
                depth = r.depth
        return ""

    # ---- the place of an error
    def place(self, at: int, before: int = 14, after: int = 5) -> list[str]:
        """The statements to which the instructions before and at an offset belong. The PSW of a program check points behind the instruction that
        failed; that of a page or segment fault, and every offset that Language Environment gives, to it: both are told."""
        out, marks = [self.title()], dict[int, str]()
        for k in self.asked:
            behind = k.at + k.size - self.p.base == at
            n = self.row_of(k.at)
            sign = ">>" if behind else "->"
            said = f"{sign} {k.at - self.p.base:04X} {k.text()} "
            said += (
                "is the instruction before this offset: it failed if the error is a program check (S0C7, S0CB, S0C4 with reason 4) and the PSW or a symptom dump (IEA995I) gave the offset"
                if behind
                else "is the instruction at this offset: it failed if a CEE message or a CEEDUMP gave the offset of a program check, or if the error is a page or segment fault (S0C4 with reason 10, 11 or 38 to 3B)"
            )
            works = self.works(k)
            if works:
                said += f". It {works}"
            if behind and k.op in ("BALR", "BASR", "BASSM"):
                said += ". It is a call: what failed is in the routine that it called, or the offset is where that routine comes back"
            out.append(said + (f"; statement marked {sign}." if n is not None else "; it belongs to no statement: the compiler put it there itself."))
            out += instructions.at_failure(k.raw, k.at - self.p.base)
            if n is not None:
                marks[n] = marks.get(n, "") + sign
        if not self.asked:
            out.append("No instruction that was followed ends or begins at this offset.")
            n = self.near(at)
            if n is not None:
                marks[n] = "=="
                out.append("The statement nearest in front of it is marked ==.")
        if not marks:
            return [out[0], *self.limits([]), *out[1:]]
        low, high = max(min(marks) - before, 0), min(max(marks) + after + 1, len(self.rows))
        out = [out[0], *self.limits(self.rows[low:high]), *out[1:], LEGEND, ""]
        for n in range(low, high):
            out.append(f"{marks.get(n, ''):4}{self.line(n)}".rstrip())
        for n in marks:
            told = self.sources(n)
            if told[-1].startswith("It stands in") and told[-1] in out:  # both statements stand in one paragraph
                told.pop()
            out += told if any(told) else []
        return out

    def works(self, k: Ins) -> str:
        """what the instruction finds in storage"""
        found = self.l.works.get(k.at, ())
        said: dict[str, list[str]] = {}
        for writes, e in found:
            if e is not None:
                text = self.t.expr(e)
                if "<" in text:  # addresses that the compiler saves for itself
                    continue
                text += " ?" if self.t.doubt and not text.endswith("?") else ""
                said.setdefault("sets" if writes else "reads", []).append(text if e[0] in "fsn" else f"a work field made of {text}")
                self.t.doubt = False
        return " and ".join(f"{word} {', '.join(dict.fromkeys(said[word]))}" for word in ("reads", "sets") if word in said)

    def near(self, at: int) -> int | None:
        best = None
        for n, r in enumerate(self.rows):
            if r.at is not None and r.at <= at and (best is None or r.at >= (self.rows[best].at or 0)):
                best = n
        return best

    def row_of(self, o: int) -> int | None:
        """the line of the statement that an instruction belongs to"""
        own = [n for n, r in enumerate(self.rows) if r.item is not None and o in r.item.prov]
        at = o - self.p.base
        front = [n for n in own if (self.rows[n].at or 0) <= at]
        if front:
            return max(front, key=lambda n: (self.rows[n].at or 0, -n))
        if own:
            return own[0]
        return self.near(at) if self.l.begin <= o < self.l.end else None

    def sources(self, n: int) -> list[str]:
        """for each field of a line its first value and the statements that set it; and how its paragraph is reached"""
        row = self.rows[n]
        out = [""]
        fields = [k for k in dict.fromkeys(row.fields) if k in self.data]
        if fields:
            out.append(f"Fields of {row.at:04X}, the value they have at first, and what can set them:")
        for key in fields:
            out.append(" " + short(self.data[key]))
            setters = self.setters(key, 0x8000) or self.setters(key, head.REACH)
            found = [(m, self.rows[m]) for m in setters if m != n]
            for _, r in found[:SETTERS]:
                out.append(short(f"    {r.at:04X} {r.text}"))
            if len(found) > SETTERS:
                out.append(f"    and {len(found) - SETTERS} more, at " + listed([place_of(r) for _, r in found[SETTERS:]], 30))
            if not found:
                who = f"no {'other ' * (n in setters)}statement that sets it was found"
                if key[0][0] == "L":
                    given = int(key[0][1:]) in getattr(self.p, "using", {}).values()
                    who += "; the program that calls this one gives it" if given else ", nor one that sets its address"
                out.append(f"    {who}")
        names = [r.text[2:-1] for r in self.rows[: n + 1] if r.at is None and r.text.startswith("P-")]
        if names:
            way = self.led(int(names[-1], 16)) or (
                ", with which the program begins" if len(names) == 1 else ", which is reached from the paragraph in front of it"
            )
            out.append(f"It stands in P-{names[-1]}{way}.")
        return out

    def setters(self, key: Expr, reach: int) -> list[int]:
        """the lines whose statements write any byte of a field, the nearest in front of the others"""
        area, off, n = key
        area, off = next(((a, off + s.front) for a, s in self.l.sorts.items() if "F:" + s.dd == area), (area, off))  # the record of a sort is shown under its file
        items = {id(i) for i, a, o, size, idx in head.writes(self.l, self.s.items) if a == area and head.meets(o, size, idx, off, n or 1, reach)}
        return [m for m, r in enumerate(self.rows) if r.item is not None and id(r.item) in items]


class Compiled:
    """The programs of one section: mostly one; behind it those that it contains. Offsets are told from the start of the section."""

    def __init__(self, m: Module, start: int, length: int, at: int | None = None, seconds: float = 0) -> None:
        self.length, self.followed = length, 0  # followed: bytes of the instructions
        self.begin = [o - start for o in range(start, start + length - HEAD + 1, 8) if begins(m.text, o)]
        if not self.begin:
            raise ValueError("no program begins in it")
        self.views: list[View] = []
        over = time.monotonic() + seconds
        for n, o in enumerate(self.begin):
            p = opened(m, start + o, base=start)
            if p.fault or p.end > start + length:
                raise ValueError(p.fault or "a part of it stands in another section")
            p.limit = share(over, len(self.begin) - n) if seconds else Limit()
            self.views.append(View(p, at if at is not None and self.holds(at) == n else None))
            self.followed += sum(k.size for k in self.views[n].f.ins.values())

    def instructed(self, places: Iterable[int]) -> set[int]:
        """those of these places in the module on which an instruction stands"""
        return {at for at in places for view in self.views if any(at - o < view.f.ins[o].size for o in range(at - 5, at + 1) if o in view.f.ins)}

    def holds(self, at: int) -> int:
        """number of the program in which an offset stands"""
        return max(bisect.bisect_right(self.begin, at) - 1, 0)

    def overview(self, most: int) -> list[str]:
        out = []
        for n, view in enumerate(self.views):
            if n:
                out.append(f"In the same section, at {self.begin[n]:04X}:")
            out += view.overview(most // len(self.views))
        return out

    def place(self, at: int) -> list[str]:
        return self.views[self.holds(at)].place(at)

    def every(self, title: str) -> str:
        """All lines of all of them, each program's with the fields that they name."""
        out = [view.part(o, title, bounds.NO_BOUND, bounds.NO_BOUND, self.length)[0] for o, view in zip(self.begin, self.views, strict=True)]
        return "\n\n".join([out[0], *(text.replace(f"{LEGEND}\n", "", 1) for text in out[1:])])

    def part(self, start: int, head: str, most: int, room: int) -> tuple[str, bool]:
        n = self.holds(start)
        while n + 1 < len(self.views) and not self.views[n].goes_on(start):
            n += 1
        return self.views[n].part(start, head, most, room, self.length, self.begin[n + 1] if n + 1 < len(self.begin) else None)
