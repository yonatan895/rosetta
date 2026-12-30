# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What is said of one class: an overview, the place of a line of a stack trace, or a part of one method. Each statement
rests on what the file holds. What is not there is said, and no other place is shown for it."""

from __future__ import annotations

import re
import time
from collections.abc import Iterable, Iterator, Sequence
from typing import Any, Final

from rosetta.mcp.logon_screen import REDACTED
from rosetta.program_reader import bounds, complete
from rosetta.program_reader.java import words
from rosetta.program_reader.java.class_file import (
    CLASS,
    DOUBLE,
    DYNAMIC,
    FIELD,
    FLOAT,
    INTEGER,
    INTERFACE_METHOD,
    INVOKE_DYNAMIC,
    LONG,
    METHOD,
    METHOD_HANDLE,
    METHOD_TYPE,
    STRING,
    Bytes,
    ClassFile,
    Code,
    Instruction,
    Member,
    damaged,
)
from rosetta.program_reader.java.words import (
    called,
    class_words,
    dotted,
    is_key,
    quoted,
    shown,
    signature,
    type_words,
)

ROW_MAX: Final = 2000  # characters of one row
CASES_MAX: Final = 200  # of one switch
RANGES_MAX: Final = 40
OTHERS_MAX: Final = 30  # names given for one that is not there

KNOWN: Final = "Read from the bytes of its class file; nothing was run, and this is not its source."
_FLAGS: Final = ((0x1, "public"), (0x2, "private"), (0x4, "protected"), (0x8, "static"), (0x10, "final"))
_FIELD_FLAGS: Final = (*_FLAGS, (0x40, "volatile"), (0x80, "transient"))
_METHOD_FLAGS: Final = (*_FLAGS, (0x20, "synchronized"), (0x100, "native"), (0x400, "abstract"))
_SLOT: Final = re.compile(r"[ilfda](load|store)(?:_([0-3])|_w)?")
_REFERENCES: Final = frozenset({"getstatic", "putstatic", "getfield", "putfield", "invokevirtual", "invokespecial", "invokestatic", "invokeinterface"})
_TEXTS: Final = frozenset({"ldc", "ldc_w"})


def flags(value: int, names: Iterable[tuple[int, str]]) -> str:
    return "".join(f"{name} " for bit, name in names if value & bit)


def cut(row: str) -> str:
    most = bounds.most(ROW_MAX)
    return row if len(row) <= most else f"{row[:most]}... (cut)"


def some(names: Sequence[str]) -> str:
    more = len(names) - OTHERS_MAX
    return ", ".join(names[:OTHERS_MAX]) + (f" and {more} more" if more > 0 else "")


def page(rows: Sequence[str], start: int, room: int) -> tuple[str, bool]:
    """The rows from this one on that have room, and whether they are the last."""
    size, end = 0, start
    while end < len(rows) and (size := size + len(rows[end]) + 1) <= room:
        end += 1
    end = max(end, min(start + 1, len(rows)))
    if start >= len(rows):
        return f"Offset {start} is behind the end: there are {len(rows)} rows.", True
    more = f"\nRows {start} to before {end} of {len(rows)}; ask with offset {end} for the next ones." if end < len(rows) else ""
    return "\n".join(rows[start:end]) + more, end == len(rows)


class Text:
    def __init__(self, cls: ClassFile) -> None:
        self.cls = cls
        self.name = cls.name.replace("/", ".")
        self.secret = frozenset(one for one in self._secrets() if any(map(str.isalnum, one)))
        self.head = f"Java class {dotted(cls.name)}. {KNOWN}"
        source = cls.attributes.get("SourceFile")
        self.source = shown(cls.word(Bytes(source[0]).two())) if source else ""

    # ---- which texts are passwords ----

    def _string(self, one: Instruction) -> str | None:
        """The text that this instruction brings, if it brings one."""
        if one.name not in _TEXTS:
            return None
        kind, value = self.cls.constant(one.given[0])
        return self.cls.word(value) if kind == STRING else None

    def _secrets(self) -> Iterator[str]:
        """The texts that a name in the class makes a password: the value of a field, a variable, a call or a key of that
        name. The compiler writes a constant out wherever it is used, so such a text is hidden everywhere."""
        for held in self.cls.fields:
            for value in held.attributes.get("ConstantValue", ()):
                kind, at = self.cls.constant(Bytes(value).two())
                if kind == STRING and is_key(held.name):
                    yield self.cls.word(at)
        for method in self.cls.methods:
            if method.code is None:
                continue
            rows = method.code.instructions
            for place, one in enumerate(rows):
                said = self._string(one)
                if said is not None and (self._behind_a_key(rows, place) or self._goes_to_a_key(method.code, place)):
                    yield said

    def _behind_a_key(self, rows: Sequence[Instruction], place: int) -> bool:
        if place > 1 and rows[place - 1].name == "invokevirtual" and self._reference(rows[place - 1])[1] == "append":
            place -= 1
        before = self._string(rows[place - 1]) if place else None
        return before is not None and len(before) <= 64 and is_key(before)

    def _goes_to_a_key(self, code: Code, place: int) -> bool:
        rows, place = code.instructions, place + 1
        while place < len(rows) and rows[place].name == "invokevirtual" and self._reference(rows[place])[1] in ("toCharArray", "getBytes"):
            place += 1
        if place == len(rows):
            return False
        one = rows[place]
        if one.name in ("putfield", "putstatic"):
            return is_key(self._reference(one)[1])
        if one.name.startswith("invoke") and one.name != "invokedynamic":
            owner, name, kind = self._reference(one)
            return is_key(owner if name == "<init>" else name) or (name == "getConnection" and len(signature(kind)[0]) == 3)
        return is_key(self._local(code, place))

    # ---- names in words ----

    def _reference(self, one: Instruction) -> tuple[str, str, str]:
        """The class, the name and the type of what an instruction reads, writes or calls."""
        return self._member(one.given[0])

    def _member(self, number: int) -> tuple[str, str, str]:
        owner, what = self.cls.constant(number, FIELD, METHOD, INTERFACE_METHOD)[1]
        return self.cls.class_at(owner), *self.cls.name_and_type(what)

    def _member_words(self, number: int) -> str:
        """A blank is never left behind a name: the connector's filter takes the word after PASSWORD and a blank for one."""
        owner, name, kind = self._member(number)
        before = "" if owner == self.cls.name else f"{class_words(owner)}."
        return before + (called(name, kind) if kind.startswith("(") else f"{shown(name)}, {type_words(kind)}")

    def constant(self, number: int, deep: int = 0) -> str:
        kind, value = self.cls.constant(number)
        if kind == STRING:
            return quoted(self.cls.word(value), self.secret)
        if kind in (INTEGER, LONG):
            return f"{value}{'L' if kind == LONG else ''}"
        if kind in (FLOAT, DOUBLE):
            return words.number(value, kind == FLOAT)
        if kind == CLASS:
            return f"class {class_words(self.cls.word(value))}"
        if kind == METHOD_HANDLE:
            return self._member_words(value[1])
        if kind == METHOD_TYPE:
            return called("", self.cls.word(value))
        if kind == DYNAMIC and deep < 4:
            return self._linked(value, deep + 1)
        raise damaged()

    def _linked(self, value: tuple[int, int], deep: int = 0) -> str:
        """What is put together when it is first used: by which method, and from what."""
        name, kind = self.cls.name_and_type(value[1])
        if value[0] >= len(self.cls.linked):
            raise damaged()
        by, given = self.cls.linked[value[0]]
        what = called(name, kind) if kind.startswith("(") else f"{shown(name)}, {type_words(kind)}"
        owner, method, _ = self._member(self.cls.constant(by, METHOD_HANDLE)[1][1])
        return f"{what}; linked by {class_words(owner)}.{shown(method)}" + (f" with {'; '.join(self.constant(one, deep) for one in given)}" if given else "")

    def _local(self, code: Code, place: int) -> str:
        """The name of the variable that this instruction uses, "" when the file gives none."""
        one = code.instructions[place]
        found = _SLOT.fullmatch(one.name)
        if found is None and not one.name.startswith("iinc"):
            return ""
        slot = int(found[2]) if found and found[2] else one.given[0]
        # A name holds from behind the instruction that stores its first value.
        at = one.at if not found or found[1] == "load" else code.instructions[place + 1].at if place + 1 < len(code.instructions) else code.size
        return next((held.name for held in code.names if held.slot == slot and held.first <= at < held.last), "")

    def _instruction(self, code: Code, place: int) -> str:
        one = code.instructions[place]
        said = one.name
        if one.name in _REFERENCES:
            said += f" {self._member_words(one.given[0])}"
        elif one.name == "invokedynamic":
            said += f" {self._linked(self.cls.constant(one.given[0], INVOKE_DYNAMIC)[1])}"
        elif one.name.startswith("ldc"):
            said += f" {self.constant(one.given[0])}"
        elif one.name in ("new", "anewarray", "checkcast", "instanceof", "multianewarray"):
            said += f" {class_words(self.cls.class_at(one.given[0]))}" + (f", {one.given[1]} dimensions" if one.name == "multianewarray" else "")
        elif one.name.endswith("switch"):
            said += f" {_cases(*one.given)}"
        elif one.name.startswith(("if", "goto", "jsr")):
            said += f" to {one.given[0]}"
        elif one.name.startswith("iinc"):
            said += f" {one.given[0]} by {one.given[1]}"
        elif one.given:
            said += f" {one.given[0]}"
        name = self._local(code, place)
        return cut(f"{one.at:6} {said}{f' ({shown(name)})' if name else ''}")

    # ---- methods ----

    def _method(self, one: Member) -> str:
        thrown = [Bytes(table) for table in one.attributes.get("Exceptions", ())]
        names = [dotted(self.cls.class_at(table.two())) for table in thrown for _ in range(table.two())]
        return flags(one.flags, _METHOD_FLAGS) + called(one.name, one.kind) + (f" throws {', '.join(names)}" if names else "")

    def _sized(self, one: Member) -> str:
        """The method with the bytes of its instructions and its source lines."""
        if one.code is None:
            return cut(f"{self._method(one)}, no instructions")
        lines = [line for _, line in one.code.lines]
        where = "" if not lines else f", line {lines[0]}" if min(lines) == max(lines) else f", lines {min(lines)} to {max(lines)}"
        return cut(f"{self._method(one)}, {one.code.size} bytes{where}")

    def _chosen(self, wanted: str) -> list[Member]:
        """The methods of this name; with types in brackets the one that takes them, which may be named without package."""
        name, bracket, types = wanted.rstrip(")").partition("(")
        named = [one for one in self.cls.methods if one.name == name]
        if not bracket:
            return named
        takes = {id(one): ",".join(signature(one.kind)[0]) for one in named}
        exact = [one for one in named if takes[id(one)] == types]
        return exact or [one for one in named if _last_names(takes[id(one)]) == _last_names(types)]

    def _no_method(self, wanted: str) -> str:
        name = wanted.partition("(")[0]
        same = [called(one.name, one.kind) for one in self.cls.methods if one.name == name]
        others = same or list(dict.fromkeys(shown(one.name) for one in self.cls.methods))
        above = f" It can come from a class above it: this one extends {dotted(self.cls.above)}." if self.cls.above not in ("", "java/lang/Object") and not same else ""
        return f"The class has no method {wanted}.{above} It has: {some(others) or 'none'}."

    def _ranges(self, code: Code, first: int, last: int) -> list[str]:
        most = bounds.most(RANGES_MAX)
        held = [one for one in code.ranges if one.first < last and one.last > first]
        rows = [f"  from {one.first} to before {one.last}: {dotted(one.kind) if one.kind else 'every exception'} is handled at {one.handler}"
                for one in held[:most]]
        if len(held) > most:
            rows.append(f"  and {len(held) - most} more")
        return ["Exceptions that are handled for these instructions:", *rows] if rows else ["No exception is handled for these instructions."]

    # ---- what is asked for ----

    def overview(self, start: int, room: int) -> tuple[str, bool]:
        cls = self.cls
        java = cls.version - 44
        kind = "interface" if cls.flags & 0x200 else "class"
        head = [self.head, f"Class format {cls.version}: Java {java if java > 4 else f'1.{max(java, 1)}'} or later runs it. "
                + (f"The compiler's source file name: {self.source}." if self.source else "It does not name its source file."),
                cut(flags(cls.flags, ((0x1, "public"), (0x10, "final"), (0x400, "abstract"))) + kind
                    + (f" extends {dotted(cls.above)}" if cls.above else "")
                    + (f" implements {', '.join(map(dotted, cls.interfaces))}" if cls.interfaces else "")),
                ("It has" if any(one.code and one.code.lines for one in cls.methods) else "It has no") + " numbers of source lines and "
                + ("has" if any(one.code and one.code.names for one in cls.methods) else "no") + " names of variables inside methods."]
        rows = [f"Fields: {len(cls.fields)}"]
        for one in cls.fields:
            value = [f" = {self.constant(Bytes(held).two())}" for held in one.attributes.get("ConstantValue", ())]
            if value and is_key(one.name):
                value = [f" = {REDACTED}"]
            rows.append(cut(f"  {flags(one.flags, _FIELD_FLAGS)}{type_words(one.kind)} {shown(one.name)}{''.join(value)};"))
        rows += [f"Methods: {len(cls.methods)}", *(f"  {self._sized(one)}" for one in cls.methods)]
        used = self._used()
        rows += [f"Methods it names of other classes, by class: {len(used)}", *(cut(f"  {owner}: {', '.join(names)}") for owner, names in used.items())]
        text = "\n".join(head)
        body, whole = page(rows, start, room - len(text) - 200)
        return f"{text}\n{body}", whole

    def _used(self) -> dict[str, list[str]]:
        used: dict[str, dict[str, None]] = {}
        for number, held in enumerate(self.cls.constants):
            if held is not None and held[0] in (METHOD, INTERFACE_METHOD):
                owner, name, _ = self._member(number)
                if owner != self.cls.name:
                    used.setdefault(class_words(owner), {})[shown(name)] = None
        return {owner: list(names) for owner, names in sorted(used.items())}

    def place(self, line: int, wanted: str, room: int) -> tuple[str, bool]:
        """The instructions of a source line: in the method that is named, else wherever they stand."""
        methods = self._chosen(wanted) if wanted else self.cls.methods
        if not methods:
            return f"{self.head}\n{self._no_method(wanted)}", True
        coded = [(one, one.code) for one in methods if one.code is not None]
        here = [(one, code, code.of_line(line)) for one, code in coded if code.of_line(line)]
        if here:
            rows = [self.head, f"Line {line}{f' of {self.source}' if self.source else ''}, by the line numbers in the class:"]
            for one, code, parts in here:
                rows += ["", self._sized(one)]
                for first, last in parts:
                    rows.append(f"Instructions of line {line}, from {first} to before {last}:")
                    rows += [self._instruction(code, place) for place, held in enumerate(code.instructions) if first <= held.at < last]
                    rows += self._ranges(code, first, last)
            return _within(rows, room)
        if not any(code.lines for _, code in coded):
            if wanted and len(coded) == 1:
                text, whole = self.part(wanted, 0, room - 200)
                return text.replace(self.head, f"{self.head}\nThe class has no line numbers here, so line {line} cannot be placed; "
                                    "this is the method from its beginning.", 1), whole
            rows = ["The class has no line numbers here, so the line cannot be placed. The methods it can be in:",
                    *(f"  {self._sized(one)}" for one in methods)]
            return _within([self.head, *rows], room)
        elsewhere = [self._sized(one) for one in self.cls.methods if one.code and one.code.of_line(line)]
        rows = [f"No instruction{f' of {wanted}' if wanted else ''} belongs to line {line}. Another version of the class ran, or the line is of another class."]
        rows += ["The line is in:", *(f"  {one}" for one in elsewhere)] if elsewhere else [
            f"{'It has' if wanted else 'The class has'}:", *(f"  {self._sized(one)}" for one in methods if one.code and one.code.lines)]
        return _within([self.head, *rows], room)

    def whole(self, wanted: str, begin: complete.Place, room: int, until: float, made_from: str) -> dict[str, Any]:
        """The class with the instructions of all its methods, or the methods of this name, as far as they have room from `begin` on. The text of each
        is the same every time, for a later request goes on in it."""
        methods = self.cls.methods
        chosen = self._chosen(wanted) if wanted else []
        kind = begin.kind or (complete.CLASS if not wanted else complete.METHOD if len(chosen) == 1 else complete.NAMED)
        if wanted and not chosen:
            return {"text": "", "said": self._no_method(wanted)}
        if begin.kind in (complete.NAMED, complete.METHOD):
            held = next((one for n, one in enumerate(methods, 1) if n == begin.unit), None)
            chosen = [one for one in methods if held is not None and (one is held or kind == complete.NAMED and one.name == held.name)]
        units = [complete.Unit(n, called(one.name, one.kind), one.code.size + 40 if one.code else 40) for n, one in enumerate(methods, 1)
                 if kind == complete.CLASS or any(one is each for each in chosen)]
        if kind == complete.CLASS:
            units.insert(0, complete.Unit(0, "what the class holds", 40 * len(units) + 40))
        begun = False

        with bounds.all_of_it(until) as making:
            def told(unit: complete.Unit) -> complete.Told:
                nonlocal begun
                if begun and time.monotonic() > until:
                    raise complete.Stop(complete.TIME_OVER)
                begun = True
                if unit.number == 0:
                    text = self.overview(0, bounds.NO_BOUND)[0]
                else:
                    one = methods[unit.number - 1]
                    text = "\n".join(self._told(one, 0, bounds.NO_BOUND)[0] if one.code else [self._sized(one)])
                return complete.Told(text, lacks=making.lacks())

            part = complete.part_of(units, kind, "pieces (what the class holds, then each method)" if kind == complete.CLASS else "methods", begin, room, told, made_from)
        return complete.answered(part, "" if kind == complete.CLASS else units[0].name if kind == complete.METHOD and units else chosen[0].name if chosen else "")

    def part(self, wanted: str, offset: int, room: int) -> tuple[str, bool]:
        """The instructions of one method from this place on."""
        methods = self._chosen(wanted)
        if len(methods) != 1:
            said = [self._no_method(wanted)] if not methods else [
                f"The class has {len(methods)} methods {wanted}. Name one with what it takes in brackets, as here:", *(f"  {self._sized(one)}" for one in methods)]
            return _within([self.head, *said], room)
        code = methods[0].code
        rows = [self.head, self._sized(methods[0])]
        if code is None:
            return _within(rows, room)
        if offset >= code.size:
            return _within([*rows, f"Offset {offset} is not inside this method, which ends before {code.size}."], room)
        told, end = self._told(methods[0], offset, room * 3 // 4 - len(self.head))
        rows = [self.head, *told]
        if end < code.size:
            rows.append(f"Instructions from {offset} to before {end} of {code.size}; ask with offset {end} for the next ones.")
        text, whole = _within(rows, room)
        return text, whole and end == code.size

    def _told(self, method: Member, offset: int, room: int) -> tuple[list[str], int]:
        """The method with its instructions from this place on that have room, and the place before which they end."""
        code = method.code
        assert code is not None
        rows = [self._sized(method), cut(f"What it begins with: {self._on_entry(method, code)}.")]
        lines = dict(code.lines)
        size, end, before = sum(map(len, rows)), code.size, len(rows)
        for place, one in enumerate(code.instructions):
            if one.at < offset:
                continue
            row = self._instruction(code, place)
            if one.at in lines:
                row = f"line {lines[one.at]}:\n{row}"
            size += len(row) + 1
            if size > room and len(rows) > before:
                end = one.at
                break
            rows.append(row)
        return [*rows, *self._ranges(code, offset, end)], end

    def _on_entry(self, one: Member, code: Code) -> str:
        """Which slot holds what when the method begins: the object, then what it takes; a long or a double fills two."""
        slot, said = 0, []
        for kind in [*([] if one.flags & 0x8 else ["this"]), *signature(one.kind)[0]]:
            name = next((held.name for held in code.names if held.slot == slot and held.first == 0), "")
            said.append(f"slot {slot} {kind}" + (f" ({shown(name)})" if name and name != "this" else ""))
            slot += 2 if kind in ("long", "double") else 1
        return ", ".join(said) or "no value"


def _cases(cases: Sequence[tuple[int, int]], other: int) -> str:
    """The numbers of a switch by where they lead."""
    by: dict[int, list[str]] = {}
    most = bounds.most(CASES_MAX)
    for value, to in cases[:most]:
        by.setdefault(to, []).append(str(value))
    more = [f"{len(cases) - most} more numbers not shown"] if len(cases) > most else []
    return "; ".join([*(f"{', '.join(values)} to {to}" for to, values in by.items()), *more, f"every other to {other}"])


def _last_names(types: str) -> list[str]:
    return [one.rpartition(".")[2] for one in types.split(",")]


def _within(rows: Iterable[str], room: int) -> tuple[str, bool]:
    text = "\n".join(rows)
    if len(text) <= room:
        return text, True
    end = "\n... (cut here)"
    return text[: max(0, room - len(end))] + end, False
