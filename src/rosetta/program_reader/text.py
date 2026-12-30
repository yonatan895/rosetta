# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""A compiled program as text for a model: what it is, any part of it, and the place where it failed.

The text keeps apart what the module's own records say, instructions reached by following the program from its entries,
and instructions that only look like code: these have a question mark in front."""
from __future__ import annotations

import bisect
import functools
import itertools
import math
import re
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

from rosetta.program_reader import (
    bounds,
    cobol,
    complete,
    enterprise_cobol,
    flow,
    instructions,
    statements,
)
from rosetta.program_reader.load_module import AddressConstant, Module, Section, ebcdic
from rosetta.program_reader.statements import OPENED, SERVICES

ROUTINES = {160: "STORAGE OBTAIN", 204: "STORAGE RELEASE", 188: "ALESERV ADD", 192: "ALESERV DELETE", 200: "ALESERV SEARCH", 208: "DSPSERV", 304: "TIME", 312: "UCBSCAN"}  # proven by programs with their source
MAKERS = {"5696234": "High Level Assembler", "5668962": "Assembler H 2", "5741SC1": "Assembler XF", "5734AS1": "Assembler H", "360SAS0": "Assembler F", "5655S71": "Enterprise COBOL 4", "5655G53": "Enterprise COBOL 3",
          "5655W32": "Enterprise COBOL 5", "5655EC6": "Enterprise COBOL 6", "5648A25": "COBOL for OS/390 and VM", "5688197": "COBOL for MVS and VM", "5668958": "VS COBOL II", "5740CB1": "OS/VS COBOL",
          "5655H31": "Enterprise PL/I 3", "5655W67": "Enterprise PL/I 4 or 5", "5688235": "PL/I for MVS and VM", "5668910": "OS PL/I 2", "5734PL1": "PL/I Optimizing Compiler", "5688187": "C/370",
          "5655121": "C/C++ for MVS/ESA", "5647A01": "C/C++ of OS/390", "5694A01": "XL C/C++ of z/OS 1", "5650ZOS": "XL C/C++ of z/OS 2"}
COMPARED = {15: "", 8: "E", 7: "NE", 4: "L", 2: "H", 11: "NL", 13: "NH", 1: "O", 14: "NO", 6: "LH", 9: "NLH"}
COUNTED = COMPARED | {8: "Z", 7: "NZ", 4: "M", 2: "P", 11: "NM", 13: "NP"}
TESTED = COMPARED | {8: "Z", 7: "NZ", 4: "M", 1: "O", 11: "NM", 14: "NO"}
PACKED = {"AP", "SP", "ZAP", "CP", "MP", "DP", "SRP", "CVB", "UNPK", "ED", "EDMK", "MVO"}
FULL = {"L", "A", "C", "S", "M", "D", "AL", "SL", "CL", "LT", "LY", "AY", "SY", "CY", "MS", "ST"}
HALF = {"LH", "AH", "SH", "CH", "MH", "LHY", "STH"}
LINE_MAX = 160
LINES_MAX = 200  # of one part
NOT_LOADED = "what is not loaded with the program: {}"
NOT_SET = "set by nothing seen here"
ELSEWHERE = "Asterisks from another section can stand for hidden bytes too."
LEFT_OUT = "{} bytes that hold nothing, as the program notes; this copy leaves them out"
STATIC = "static data, of which each run of the program gets a copy at a place of its own"
OFFSETS = "Q(name) is no address: it is the offset of name in the static data, which is class {}."
RUN_TIME = ("CEE", "IGZ", "EDC", "DFH", "CELQ")  # how the names of sections begin that the binder adds from the run-time libraries of compilers and of CICS
ASTERISKS = re.compile(r"\*\*|5C5C|'\*'|'5C'")
GOES_ON_ROOM = 120  # characters kept for the line that says where a part goes on
COBOL_ROOM = 6000  # characters of the overview of one COBOL program
COBOLS_ROOM = 30_000  # of all of them together
# The PSW and the symptom dump IEA995I point behind the instruction of a program check, Language Environment to it (z/OS
# Language Environment Debugging Guide: DIVZERO2 fails at offset 39A, address 271FC39A, with the PSW at 271FC3A0, length 6).
PLACE_MARKS = (">> is the instruction before the offset: the one that failed in a program check when the PSW or a symptom dump (IEA995I) gave the offset. -> is the one at the offset: "
               "the one that failed when a CEE message or a CEEDUMP gave the offset of a program check, and in a page or segment fault (reason 10, 11, 38 to 3B).")
DATA_AT_PSW = 6  # the line of this name in the symptom dump IEA995I begins so many bytes in front of the PSW
NOT_UNDERSTOOD = "A COBOL compiler made it, but the reader for COBOL does not understand this program: it is told as instructions."
NOT_RECOGNISED = "{} is of Enterprise COBOL 5 or 6 and is told as instructions: its files, and a CALL by the name in a field, are not recognised."
FOLLOW_MAX = 320_000  # bytes of sections that one overview looks through
SHOWN_MAX = 60  # sections and names of one list
LIST_MAX, TEXTS_MAX = 40, 25  # kinds of calls and statements; texts


def maker(said: str) -> str:
    known = MAKERS.get(said.split(" ")[0].replace("-", "")[:7])
    return f"{known} ({said})" if known else said


def _named(section: Section) -> str:
    return section.name or (section.within if section.apart else f"(section at {section.at:X})")


def shares(counts: Sequence[int], most: int) -> list[int]:
    """How many of each kind are shown, together at most so many: the small ones whole, of the others the same number."""
    out, left = [0] * len(counts), most
    for done, n in enumerate(sorted(range(len(counts)), key=lambda n: counts[n])):
        out[n] = min(counts[n], left // (len(counts) - done))
        left -= out[n]
    return out


def first(found: Sequence[str], most: int, between: str = ", ") -> str:
    """A list of at most so many, which says how many it leaves out."""
    most = bounds.most(most)
    return between.join(found[:most]) + (f" and {len(found) - most} more" if len(found) > most else "")


def _places(found: Mapping[str, Sequence[str]]) -> list[str]:
    """What was found, the most frequent first, each with the first places."""
    out = [f"  {what}: {first(at, 3)}" for what, at in sorted(found.items(), key=lambda one: (-len(one[1]), one[0]))]
    return out[:LIST_MAX] + ([f"  and {len(out) - LIST_MAX} more"] if len(out) > LIST_MAX else [])


class Text:
    """The sections of one module, each followed when it is first asked for."""

    def __init__(self, m: Module, until: float | None = None) -> None:
        """`until`: the time after which a COBOL program is told as far as it was read."""
        self.m, self.until = m, until
        self.cells = {r.at: r for r in m.constants}
        self.entries = {at: name for name, at in m.labels.values()} | {s.at: s.name for s in m.sections.values() if s.name and s.length}
        self.apart = sorted(at for at in self.entries if at >= m.length)  # the static data that has a name
        self.dcbs = set(flow.file_blocks(m.text))
        self.flow = functools.cache(self._flow)
        self.returns = functools.cache(self._returns)
        self.cobol = functools.cache(self._cobol)
        self.as_cobol = functools.cache(self._as_cobol)
        self.behind_words: dict[int, set[int]] = {}  # section told as COBOL: the places behind a key word where its instructions stand

    def _as_cobol(self, number: int) -> tuple[list[str], int]:
        """The overview of a section that is told as COBOL, and the bytes of its instructions; nothing for all others."""
        mine = [s.number for s in self.m.sections.values() if enterprise_cobol.is_yours(self.m, s)]
        return self.told(self.m.sections[number], lambda one: (one.overview(min(COBOL_ROOM, COBOLS_ROOM // len(mine))), one.followed)) or ([], 0)

    def told[T](self, s: Section, ask: Callable[[enterprise_cobol.views.Compiled], T], at: int | None = None) -> T | None:
        """What the programs of a section answer as COBOL; None for all others, and where the reader for COBOL fails."""
        def answer(one: enterprise_cobol.views.Compiled) -> T:
            self.behind_words[s.number] = one.instructed(self.m.hidden)
            return ask(one)

        told = enterprise_cobol.told(self.m, s, answer, at, self.until) if enterprise_cobol.is_yours(self.m, s) else None
        if told is None:
            self.behind_words.pop(s.number, None)
        return told

    def _flow(self, number: int) -> flow.Flow:
        return flow.follow(self.m, self.m.sections[number])

    def _cobol(self, number: int) -> cobol.Names | None:
        """The names of a COBOL program's things; None for a section that is none."""
        f = self.flow(number)
        return cobol.Names(self.m, f) if f.frames else None


    # --- names and values
    def unread(self, s: Section) -> list[str]:
        """What is missing of a program of COBOL that is told as instructions."""
        if enterprise_cobol.is_yours(self.m, s):
            return [NOT_UNDERSTOOD]
        return [NOT_RECOGNISED.format(_named(s))] if s.code and s.compilers and maker(s.compilers[0]).startswith(("Enterprise COBOL 5", "Enterprise COBOL 6")) else []

    def label(self, at: int, home: Section, f: flow.Flow | None = None) -> str:
        if at in self.entries:
            return self.entries[at]
        s = self.m.section_at(at)
        if s is None:
            return f"outside+{at:X}" if at >= 0 else "outside"
        if s.apart and (n := bisect.bisect(self.apart, at)):
            return f"{self.entries[self.apart[n - 1]]}+{at - self.apart[n - 1]:X}"
        if s.number != home.number:
            return f"{_named(s)}+{at - s.at:X}"
        if f:
            for back in (0, 2, 4, 1, 3, 5):  # a place inside an instruction: the program changes itself, or tests what it changed
                if (i := f.code.get(at - back)) and back < i.size:
                    return f"L{at - back - s.at:04X}{f'+{back}' if back else ''}"
        return f"D{at - s.at:04X}"

    def constant(self, at: int, length: int, name: str, home: Section) -> str:
        """The value the binder left at a place, as the instruction `name` sees it."""
        m = self.m
        if (r := self.address(at, length)) is not None:
            n = int.from_bytes(m.text[r.at:r.at + r.length], "big")
            to = (m.externals[r.to] or "?") + (f"+{n:X}" if n else "") if r.to in m.externals else self.label(n, home)
            return f"{'V' if r.call else 'A'}({to})"
        if (offset := m.offsets.get(at)) and length in (0, offset[0]):
            return offset[1]
        b = m.text[at:at + (length or 4)]
        if not b:
            return ""
        if m.leaves_out(at, len(b)):
            return LEFT_OUT.format(len(b))
        if m.hides(at, len(b)):
            name = ""  # no number is made of asterisks
        if name in PACKED and re.fullmatch("[0-9]+[a-f]", b.hex()):
            return "P'{}{}'".format("-" if b.hex()[-1] in "bd" else "", b.hex()[:-1].lstrip("0") or "0")
        if name in FULL and len(b) == 4:
            n = int.from_bytes(b, "big", signed=True)
            return f"F'{n}'" if abs(n) < 1 << 20 else f"X'{b.hex().upper()}'"
        if name in HALF and len(b) == 2:
            return f"H'{int.from_bytes(b, 'big', signed=True)}'"
        t = ebcdic(b)
        if "." not in t.replace(". ", " ") and t.strip() or len(b) > 3 and sum(c != "." for c in t) >= len(b) * 0.9 and t.strip():
            return f"C'{t[:most].rstrip()}' ({len(b)} bytes)" if len(b) > (most := bounds.most(60)) else f"C'{t}'"
        if len(set(b)) == 1 and len(b) > 4:
            return f"{len(b)}X'{b[0]:02X}'"
        return f"X'{b[:(most := bounds.most(32))].hex().upper()}'{f' ({len(b)} bytes)' if len(b) > most else ''}"

    def address(self, at: int, length: int) -> AddressConstant | None:
        """The address constant that a word at a place holds, with or without a byte in front of it, or both words of a long one, or its second word;
        `length` 0: whatever begins there."""
        if r := self.cells.get(at) or self.cells.get(at + 1):
            return r if length in ((0, 8) if r.length == 8 and r.at == at else (0, 3, 4) if r.at + r.length <= at + 4 else ()) else None
        return r if length == 4 and (r := self.cells.get(at - 4)) and r.length == 8 else None

    def text_at(self, at: int, length: int) -> str:
        return ebcdic(self.m.text[at:at + length]).strip() if 0 <= at < len(self.m.text) else "?"

    def text_end(self, f: flow.Flow, at: int, length: int) -> int:
        """How many of these characters are text: it ends where the program goes on. What only looks like an instruction
        ends it where hidden bytes are taken for one, since no line tells of those."""
        ends = (k for k in range(1, length) if (i := f.code.get(at + k)) and (at + k in f.sure or self.m.hides(at + k, i.size)))
        return next(ends, length)

    def word(self, at: int) -> int | None:
        """An address constant that leads into the module."""
        r = self.cells.get(at) or self.cells.get(at + 1)
        return int.from_bytes(self.m.text[r.at:r.at + r.length], "big") if r and r.to not in self.m.externals and r.at + r.length == at + 4 else None

    def hidden(self, sections: Sequence[Section], followed: Sequence[Section], base: int = 0) -> list[str]:
        """A line that says which bytes of these sections are hidden; an instruction that the program is followed to is none of them."""
        runs: list[tuple[int, int]] = []
        for s in sections if self.m.hidden else ():
            code = self.instructed(s) if s in followed else ()
            for at in sorted(a for a in self.m.hidden if s.holds(a) and a not in code):
                start = runs.pop()[0] if runs and runs[-1][1] == at - 1 else at
                runs.append((start, at))
        places = first([f"{self.spot(a, 4) if not base else f'{a - base:04X}'} to {self.spot(b, 4) if not base else f'{b - base:04X}'}" for a, b in runs], 8)
        return [f"Hidden as possible secrets, for the word in front of them: bytes {places}. An asterisk, X'5C', stands for each; a number made of them is not the real one."] if runs else []

    def spot(self, at: int, digits: int = 6) -> str:
        """A place as an offset in the program, or in its static data."""
        s = self.m.section_at(at) if at >= self.m.length else None
        return f"{s.within}+{at - s.at:0{digits}X}" if s else f"{at:0{digits}X}"

    def elsewhere(self, s: Section, text: str) -> str:
        """The text about a section, with a line at its end where it may show hidden bytes of another one."""
        return text + ("\n" + ELSEWHERE if ASTERISKS.search(text) and any(not s.holds(at) for at in self.m.hidden) else "")

    def instructed(self, s: Section) -> set[int]:
        """The bytes of the instructions found in a section."""
        if s.number in self.behind_words:
            return self.behind_words[s.number]
        return {b for at, i in self.flow(s.number).code.items() for b in range(at, i.end)}

    # --- what a call or a service is given
    def dcb(self, d: int) -> str:
        b = self.m.text[d:d + 88]
        kind = ("U" if b[36] & 0xC0 == 0xC0 else "F" if b[36] & 0x80 else "V" if b[36] & 0x40 else "") + ("B" if b[36] & 0x10 else "") + ("A" if b[36] & 4 else "M" if b[36] & 2 else "")
        how = [n for byte, bit, n in ((50, 0x40, "GET"), (51, 0x40, "PUT"), (50, 0x20, "READ"), (51, 0x20, "WRITE"), (50, 0x80, "EXCP")) if b[byte] & bit]
        size = [w + str(int.from_bytes(b[o:o + 2], "big")) for w, o in (("LRECL=", 82), ("BLKSIZE=", 62)) if any(b[o:o + 2])]
        return "{} ({})".format(ebcdic(b[40:48]).strip(" .") or "a DD name set at run time", " ".join([", ".join(how) or "no access said"] + (["RECFM=" + kind] if kind else []) + size))

    def service(self, i: instructions.Instruction, regs: flow.Registers, f: flow.Flow) -> str:
        read: list[tuple[int, int]] = []
        said = self.asked(i, regs, read)
        changes = i.operands[0][1] == 13 and " " in said and regs[1] and regs[1][0] == "was"
        return said + ("" if not changes and all(f.lasts(*one) for one in read) else " (at first)")

    def asked(self, i: instructions.Instruction, regs: flow.Registers, read: list[tuple[int, int]]) -> str:
        """A service with what the program holds for it; `read` takes the places that the words come from."""
        n, (r0, r1, r15) = i.operands[0][1], (regs[0], regs[1], regs[15])
        name = SERVICES.get(n, f"SVC {n}")
        at = r1[1] if r1 and r1[0] == "at" else None
        if n in (19, 20, 22, 23):
            step, first = (4, at) if at is not None else (8, r0[1]) if r1 == ("is", 0) and r0 and r0[0] == "at" else (4, None)
            files: list[str] = []
            while first is not None and len(files) < bounds.most(16, bounds.LIST) and 0 <= first <= len(self.m.text) - step:
                d, option = self.word(first + step - 4), self.m.text[first]
                read.append((first, step))
                files.append((self.dcb(d).split(" (")[0] if d in self.dcbs else "a file") + (" " + OPENED.get(option & 15, "?") if n in (19, 22) else ""))
                if option & 0x80:
                    break
                first += step
            if len(files) == bounds.LIST:
                bounds.lack(statements.LONG_LIST)
            return " ".join([name, ", ".join(files)]).strip()
        if n == 13 and r1 and r1[0] in flow.NUMBERS:
            system, user = r1[1] >> 12 & 0xFFF, r1[1] & 0xFFF
            return f"ABEND S{system:03X}" if system else f"ABEND U{user:04}"
        if n == 35 and at is not None and (length := int.from_bytes(self.m.text[at:at + 2], "big")) in range(5, 130):
            said = self.text_at(at + 4, length - 4)
            read.append((at, length))
            return f"WTO '{said}'" if said.strip(".") else "WTO of a text made at run time"
        if n in (6, 7, 42) and r15 and r15[0] == "at" and (a := self.word(r15[1])) is not None or n in (8, 9) and r0 and r0[0] == "at" and (a := r0[1]) is not None:
            read += [(a, 8)] + ([(r15[1], 4)] if n in (6, 7, 42) and r15 else [])
            return f"{name} '{self.text_at(a, 8)}'"
        if n in (48, 56) and at is not None and (q := self.word(at + 4)) is not None:
            read += [(at + 4, 4), (q, 8)]
            return f"{name} '{self.text_at(q, 8)}'"
        return name

    def linked(self, f: flow.Flow, i: instructions.Instruction) -> str:
        """The routine of a program call, by its number as the STORAGE macro fetches it: from the system's table (CVT+772)."""
        chain: list[int] = []
        at = i.at
        for _ in range(3):
            j = next((f.code[b] for b in (at - 4, at - 6, at - 2) if b in f.code and f.code[b].end == at), None)
            if j is None or j.name != "L" or j.operands[0][1] != i.operands[0][1].base:
                break
            chain.append(j.operands[1][1].displacement)
            at = j.at
        return ROUTINES.get(chain[0], f"system routine {chain[0]}") if chain[1:] == [772, 16] else "a program call"

    def called(self, value: flow.Value, home: Section, f: flow.Flow | None = None) -> str:
        if value is None or value[0] == "was" or cobol.is_record(value):
            return "an address not known here"
        if value[0] == "ext":
            return str(value[1])
        if value[0] == "from" and isinstance(value[1], tuple):
            return "the address kept in {}+{:X}".format(*value[1])
        if value[0] == "from":
            for d in self.dcbs:
                if value[1] in (d + 48, d + 49, d + 52, d + 53):
                    what = self.dcb(d)
                    return "{}, file {} (at first)".format("CHECK" if value[1] >= d + 52 else what.partition("(")[2].split(" RECFM")[0].rstrip(")"), what.split(" (")[0])
            return "the address kept in " + self.label(value[1], home, f)
        return self.label(value[1], home, f) if value[0] == "at" else f"the address {value[1]:X}"

    def given(self, regs: flow.Registers, home: Section, f: flow.Flow) -> str:
        """The list of addresses that register 1 points to, where the binder or the assembler filled it."""
        r1 = regs[1]
        out: list[str] = []
        while r1 and r1[0] == "at" and len(out) < bounds.most(12, bounds.LIST) and (a := self.word(r1[1] + 4 * len(out))) is not None:
            out.append(self.label(a, home, f))
            if self.m.text[r1[1] + 4 * len(out) - 4] & 0x80:
                break
        if len(out) == bounds.LIST:
            bounds.lack(statements.LONG_LIST)
        return " with ({})".format(", ".join(out)) if out else ""

    # --- one instruction
    def line(self, f: flow.Flow, at: int, cc: str) -> str:
        i, regs, s, name = f.code[at], f.regs[at], f.section, f.code[at].name
        if name == "BCR" and (made := self.m.instruction(at)) and made.name != name:
            return f"{made.name:<5} R1,R14  ; returns"
        out: list[str] = []
        notes: list[str] = []
        if name in flow.MOVES:
            mask, (kind, value) = i.operands[0][1], i.operands[1]
            table = TESTED if cc.startswith("TM") else COMPARED if cc.startswith("C") or not cc else COUNTED
            jump = {"BC": "B", "BCR": "B", "BRC": "J", "BRCL": "J"}[name]
            end = "R" if name == "BCR" else ""
            if mask == 0 or kind == "r" and value == 0:
                return "NOPR" if name == "BCR" else "NOP"
            name, operands = (jump + table[mask] + end, [(kind, value)]) if mask in table else (name, list(i.operands))
        else:
            operands = list(i.operands)
        stores = "s" in i.facts
        places = [n for n, (k, v) in enumerate(operands) if k == "@" or k == "j"]
        for n, (k, v) in enumerate(operands):
            if k not in "@j":
                shown = instructions.REGISTERS.get(k, "") + str(v)
                if k == "u" and i.name in ("CLI", "MVI", "CLIY", "MVIY", "TM", "NI", "OI", "XI", "TMY", "NIY", "OIY"):
                    c = ebcdic(bytes([v]))
                    shown = f"C'{c}'" if i.name[0] in "CM" and (c.isalnum() or v == 0x40) else f"X'{v:02X}'"
                out.append(shown)
                continue
            where, loose = (("at", v), None) if k == "j" else flow.address(regs, v)
            if where is None or where[0] != "at" or not 0 <= where[1] < len(self.m.text):
                shown = instructions.address_text(v) if k == "@" else "outside"
                if where and where[0] == "is" and k == "@" and v.base == 0 and not v.indexed and set("ls") & set(i.facts):
                    shown = {16: "16 (CVT)", 76: "76 (CVT)", 540: "540 (TCB)", 548: "548 (ASCB)"}.get(where[1], shown)
                elif where and where[0] == "ext":
                    words = self.cobol(s.number)
                    inner = self.lengths(v, loose)
                    shown = (words.place(*where[1:]) if words else "{}+{:X}".format(*where[1:])) + ("({})".format(",".join(inner)) if inner else "")
                out.append(shown)
                continue
            label = self.label(where[1], s, f)
            inner = self.lengths(v if k == "@" else None, loose)
            out.append(label + ("({})".format(",".join(inner)) if inner else ""))
            written = stores and n == places[0]
            if set("ls") & set(i.facts) and not written and not loose and name not in ("EX", "EXRL") and not label.startswith("L"):
                length = 0 if i.name in flow.MANY else min(bounds.most(32), flow.span(i, len([p for p in places if p < n])))
                value = self.constant(where[1], length, i.name, s)
                notes.append(("" if f.lasts(where[1], length or 4) else "at first ") + value)
            elif i.name in ("LA", "LARL", "LAY", "LAE") and label.startswith("D") and not loose:
                if where[1] in self.dcbs:
                    notes.append("at first file " + self.dcb(where[1]))
                elif re.fullmatch(r"[^.]{4,}", t := ebcdic(self.m.text[where[1]:where[1] + self.text_end(f, where[1], 24)])) and t.strip():
                    notes.append(f"{"" if f.lasts(where[1], 24) else "at first "}C'{t}'...")
        if i.name in flow.LINKS and not (operands[-1][0] == "r" and operands[-1][1] == 0):
            value = f.calls.get(at)
            jumped = value and value[0] == "at" and operands[0][1] in (0, 1, 15) and at < value[1] <= i.end + 4096
            words = self.cobol(s.number)
            if jumped:
                notes.append(f"R{operands[0][1]} = {self.label(i.end, s)}")
            elif words and (statement := words.statement(value, regs, self.reader(s))):
                notes.append(statement)
            else:
                notes.append("calls " + self.called(value, s, f) + self.given(regs, s, f))
        elif i.name == "SVC":
            notes.append(self.service(i, regs, f))
        elif i.name == "PC":
            notes.append(self.linked(f, i))
        elif (back := self.performed(f, at)) is not None:
            notes.append("PERFORM, comes back to " + self.label(back, s, f))
        elif f.returns(i):
            notes.append("returns")
        elif name in ("BR", "BCTR") or i.name == "BCR":
            r = operands[-1][1]
            if f.frames and r and (to := f.leads.get(at)) and regs[r] and regs[r][0] in ("at", "from") and r != 14:
                notes.append("end of a performed part, goes on at " + first([self.label(a, s, f) for a in sorted(to)], 12))
            elif name == "BR" and (r, 14) in f.callers.get(at, ()):
                notes.append("returns")
            elif r and regs[r] and regs[r][0] in ("at", "ext", "from"):
                notes.append("to " + self.called(regs[r], s, f))
            elif name == "BR" and at in f.back:
                notes.append("returns")
        elif i.name in ("EX", "EXRL"):
            notes.append("runs that instruction" + (f" with its second byte changed by R{operands[0][1]}" if operands[0][1] else ""))
        text = f"{name:<5} {','.join(out)}"
        return (text.rstrip() + ("  ; " + "; ".join(notes) if notes else ""))[:bounds.most(LINE_MAX)]

    @staticmethod
    def lengths(address: instructions.Address | None, loose: int | None) -> list[str]:
        """What stands in the brackets behind a place: its length, by number or register, and the register that is not known."""
        length = [str(address.length)] if address and address.length else []
        by = [address.length_register] if address and address.length_register is not None else []
        return length + [f"R{register}" for register in (*by, loose or None) if register is not None]

    def reader(self, home: Section) -> Callable[[int, int], str]:
        """What a place in the program holds: alone if that lasts, else with the name of the place."""
        def shown(at: int, length: int) -> str:
            value = self.constant(at, length, "", home)
            return value if self.flow(home.number).lasts(at, length) else f"{self.label(at, home)}({length}) at first {value}"

        return shown

    def group(self, f: flow.Flow, at: int) -> tuple[int, str] | None:
        """In a COBOL program: instructions from `at` on that only prepare one thing, and what it is: (end, text).
        Text "": nothing worth a line, a base loaded or a return cell restored."""
        words, back, tidy, only = self.cobol(f.section.number), False, False, at
        assert words is not None
        for n in range(16):
            i = f.code.get(at)
            if i is None or n and at in f.targets:
                break
            regs, ops = f.regs[at], i.operands
            place = next((flow.address(regs, v)[0] for k, v in ops if k == "@"), None)
            name = place[1] if place and place[0] == "ext" else ""
            if i.name in ("BASR", "BALR") and (said := words.statement(f.calls.get(at), regs, self.reader(f.section))):
                return i.end, said
            if i.name == "BC" and ops[0][1] == 15 and back and place and place[0] == "at":
                return i.end, "PERFORM " + self.label(place[1], f.section, f)
            if i.name == "ST" and cobol.is_save_area(name) and (v := regs[ops[0][1]]) and v[0] == "at" and v[1] in f.code:
                back = True
            elif i.name == "L" and ops[0][1] == 11 and place and place[0] == "at" and at not in f.uses or self.restores(f, i, regs):
                tidy = tidy or n == 0
            elif not (i.name == "L" and ops[0][1] != 11 and (place and name and words.prepares(name, place[2]) or ops[0][1] == 15)
                      or i.name == "LA" and (ops[0][1] == 1 or place and place[0] == "at" and place[1] in f.code)
                      or name in words.blocks and i.name in ("MVI", "MVC", "NI", "OI")):
                break
            at = i.end
            if tidy and n == 0:
                only = at
        return (only, "") if tidy else None

    def restores(self, f: flow.Flow, i: instructions.Instruction, regs: flow.Registers) -> bool:
        """Whether an instruction puts back into the save area where a performed part goes on."""
        if i.name != "MVC" or i.operands[0][1].length != 4:
            return False
        to, source = (flow.address(regs, address)[0] for address in i.addresses)
        return bool(to and source and to[0] == source[0] == "ext" and to[1] == source[1] and cobol.is_save_area(to[1])
                    and {to[2], source[2]} & self.returns(f.section.number))

    def performed(self, f: flow.Flow, at: int) -> int | None:
        """Where the program goes on behind a performed part, if the branch at `at` performs one: the instruction
        before it keeps that address in the save area."""
        i, j = f.code[at], f.code.get(at - 4)
        if not f.frames or i.name != "BC" or i.operands[0][1] != 15 or not j or j.name != "ST":
            return None
        back, cell = f.regs[at - 4][j.operands[0][1]], flow.address(f.regs[at - 4], j.operands[1][1])[0]
        return back[1] if back and back[0] == "at" and back[1] in f.code and cell and cell[0] == "ext" and cobol.is_save_area(cell[1]) else None

    def _returns(self, number: int) -> set[int]:
        """The words of the save area that hold where a performed part goes on."""
        return {at for (name, at), values in self.flow(number).kept.items() if cobol.is_save_area(name) and any(v and v[0] == "at" and v[1] in self.flow(number).code for v in values)}

    # --- the texts
    def lines(self, s: Section, start: int = 0, brief: bool = False) -> Iterator[tuple[int, str]]:
        """(offset in the section, line) for code and data in their order. `brief`: in a COBOL program, one line for
        what the compiler makes of one statement of the run-time library. Else data says that it is the first value."""
        f, m = self.flow(s.number), self.m
        some, brief = brief, brief and bool(f.frames)
        end = s.at + s.length
        found = f.uses.keys() | self.cells.keys() | f.code.keys() | self.entries.keys() | {d + flow.FILE_BLOCK for d in self.dcbs} | self.dcbs | m.offsets.keys()
        found |= {edge for pages in m.absent for edge in (pages.start, pages.stop)}
        marks = [*sorted(a for a in found if s.at <= a < end), end]
        at, cc, k = s.at, "", 0
        while at < end:
            if at in f.code:
                i = f.code[at]
                if at in f.targets:
                    cc = "" if len(f.targets[at]) > 1 else cc
                mark = " " if at in f.sure else "?"
                name = self.entries.get(at)
                if brief and not name and (group := self.group(f, at)):
                    named = any(x in f.code and f.code[x].name != "BCR" for x in f.targets.get(at, ()))  # coming back from a PERFORM needs no line
                    if at - s.at >= start and (group[1] or named):
                        yield at - s.at, ("{}{}{:04X} {}".format(mark, "L" if at in f.targets else " ", at - s.at, group[1])).rstrip()
                    at, cc = group[0], ""
                    continue
                if at - s.at >= start:
                    if name:
                        yield at - s.at, f"{name}: (an entry)"
                    yield at - s.at, "{}{}{:04X} {}".format(mark, "L" if at in f.targets else " ", at - s.at, self.line(f, at, cc))
                cc = i.name if "c" in i.facts else cc
                if flow.jumps_away(i):
                    cc = ""
                at = i.end
                continue
            while marks[k] <= at:
                k += 1
            upto = marks[k]
            if at in self.dcbs and at + flow.FILE_BLOCK <= end:
                upto, value = at + flow.FILE_BLOCK, "file control block, at first " + self.dcb(at)
            elif at in self.cells and at + self.cells[at].length <= upto:
                upto, value = at + self.cells[at].length, self.constant(at, 0, "", s)
            elif at in m.offsets and at + m.offsets[at][0] <= upto:
                upto, value = at + m.offsets[at][0], self.constant(at, 0, "", s)
            else:
                used = f.uses.get(at, ())
                length = max([n for _, n, _ in used if at + n <= upto] or [0]) or upto - at
                run = at
                while run < upto and m.text[run] == m.text[at]:
                    run += 1
                upto = run if run - at >= 8 and run - at > length // 2 else at + min(length, 64)
                by = next((f.code[a].name for a, _, _ in used if a in f.code), "")
                value = self.constant(at, upto - at, by, s)
            if not some and at not in self.dcbs and not f.lasts(at, upto - at):
                value = "at first " + value
            if at - s.at >= start:
                name = f"{self.entries[at]}: " if s.within and at in self.entries else ""
                yield at - s.at, f" D{at - s.at:04X} {name}{value}{self.users(f.uses.get(at, ()), s)}"
            at = upto

    @staticmethod
    def users(uses: Sequence[tuple[int, int, bool]], s: Section) -> str:
        """The instructions that use a place of data, those that set it first."""
        said = sorted({(not written, by - s.at) for by, _, written in uses})
        return "  ; " + first(["{} {:04X}".format("read by" if reads else "set by", by) for reads, by in said], 4) if said else ""

    def place_of(self, at: int) -> str:
        """A place where a program is entered: its name there, and where that is in a section."""
        s, name = self.m.section_at(at), self.entries.get(at, "")
        assert s is not None
        if at == s.at:
            return name or _named(s)
        return f"{name} ({_named(s)}+{at - s.at:X})" if name else f"{_named(s)}+{at - s.at:X}"

    def entered(self, name: str, own_at: int) -> str:
        """Where a program object is entered by the name that it is asked for by. Its attributes give the entry of its own name, its list of names that
        of an alias."""
        m, own, main = self.m, next(iter(self.m.names), ""), self.place_of(own_at)
        if name == own:
            return f"Entry: {main}."
        if (at := m.names.get(name)) is not None:
            return f"Entry: {self.place_of(at)}, by the object's own list of names. {name} is an alias; the program's own name, {own}, is entered at {main}."
        so = f"{name} is an alias of it and" if name in m.names else f"If {name} is an alias of it, it"
        return f"Entry of the program's own name{f', {own}' if own else ''}: {main}. {so} can have an entry of its own, which is not known here."

    def overview(self, name: str, until: float) -> tuple[str, bool]:
        """The text, and whether every section was looked through: after `until` it begins with no further one."""
        m, sections = self.m, list(self.m.sections.values())
        out = [f"{name}: {m.what} of {m.length} bytes in {sum(not s.apart for s in sections)} sections{', bound ' + maker(m.binder) if m.binder else ''}."]
        if m.entry is None:
            out.append("Entry: it stands only in the library's directory, which a transfer leaves out; "
                       f"taken for it: the start of {sections[0].name or 'the first section'}.")
        else:
            out.append(self.entered(name, m.entry))
        out += self.section_lines(sections)
        looked, left = self.look(sections, until)
        told = [s for s in looked if self.as_cobol(s.number)[0]]
        for section in sections:
            if section in told:
                out += self.as_cobol(section.number)[0]
                continue
            for at in m.entries(section):
                out += cobol.described(m.text, at)
            if section in looked:
                out += self.unread(section)
        out += self.hidden(sections, looked)
        looked = [s for s in looked if s not in told]
        cobols = [s for s in looked if self.flow(s.number).frames]
        # Of the sections of the run-time library that the binder adds to a COBOL program nothing more is said.
        made = [s.at for s in told + cobols]
        quiet = [s for s in looked if (s.within or made and s.at > min(made)) and s.name.startswith(RUN_TIME) and s not in cobols]
        for section in cobols:
            out += self.statements(section)
        names = sorted(set(m.externals.values()) - {""})
        out.append("Names it needs from outside, called or not: " + (first(names, SHOWN_MAX) or "none"))
        if files := [d for d in sorted(self.dcbs) if not any(s.holds(d) for s in told + cobols)]:
            out.append("Files, as their control blocks stand at first: " + "; ".join(self.dcb(d) for d in files))
        calls, services = self.found([s for s in looked if s not in quiet])
        out += (["Calls:", *_places(calls)] if calls else []) + (["System services:", *_places(services)] if services else [])
        if quiet:
            out.append("Calls and services of these sections of the run-time library are left out: " + ", ".join(sorted(s.name for s in quiet)))
        if left:
            out.append("Not looked through, because together they are too long for one overview; ask for them one by one: "
                       + first([f"{s.name or f'{s.at:06X}'} ({s.length} bytes)" for s in left], LIST_MAX))
        texts = sorted(self.texts({s.number for s in left + told}), key=lambda one: -len(one[1]))
        out.append(f"Texts in it ({len(texts)}, the longest first): " + first([f"{self.spot(at)} '{text[:70]}'" for at, text in texts], TEXTS_MAX, "; "))
        code = [(at in f.sure, i.size) for s in looked for f in [self.flow(s.number)] for at, i in f.code.items()]
        code += [(True, self.as_cobol(s.number)[1]) for s in told]
        if code or left:
            out.append(f"Read as instructions: {sum(size for _, size in code)} of {m.length} bytes; {sum(size for sure, size in code if sure)} of them "
                       "by following the program from its entries, the rest because it looks like code.")
        else:
            out.append("No instruction was found in it: this member holds data only, such as a table or messages. show part lists the data.")
        return "\n".join(out), not left

    def section_lines(self, sections: Sequence[Section]) -> list[str]:
        """The sections, in a program with several classes class by class."""
        m = self.m
        made = [maker(s.compilers[0]) if s.compilers else "nothing said" for s in sections if s.code]
        common = Counter(made).most_common(1)[0][0] if made else ""
        out = [f"Sections (offset in the program, length, name), made by {common} where nothing else stands:"]
        groups = [list(them) for _, them in itertools.groupby(sections, key=lambda s: s.within)]
        alone = {s.at for s in sections if s.name and s.length}  # these places have the section's name
        inside: dict[str, list[tuple[int, str]]] = {}
        for at, name in sorted(self.entries.items()):
            if at not in alone and (s := m.section_at(at)) and s.within:
                inside.setdefault(s.within, []).append((at, name))
        for them, shown in zip(groups, shares([len(them) for them in groups], SHOWN_MAX), strict=True):
            if within := them[0].within:
                out.append(f" class {within}{f', {STATIC}; offsets in it' if them[0].apart else ', data' if them[0].data else ''}:")
            for s in them[:shown]:
                by = "common storage" if s.common else maker(s.compilers[0]) if s.compilers else "nothing said" if s.code else common
                about = [s.name or "(none)", *([by] if by != common and not s.data else []), *("PATCHED " + one for one in s.patches), *s.remarks]
                out.append(f" {0 if s.apart else s.at:06X} {s.length:6} {'; '.join(about)}")
            out += [f" ... {len(them) - shown} more"] if len(them) > shown else []
            if within and (found := [f"{at - (them[0].at if them[0].apart else 0):X} {name}" for at, name in inside.get(within, ()) if at not in alone]):
                out.append(f"  {'names' if them[0].data else 'entries'} in it: {first(found, LIST_MAX)}")
        out += [f"Not loaded with the program, so nothing of it is told: {', '.join(m.aside)}."] if m.aside else []
        if m.absent:
            where = first([f"{self.spot(pages.start)} to {self.spot(pages.stop - 1)}" for pages in m.absent], 8)
            out.append(f"This copy leaves out pages that hold nothing, as the program notes: {where}.")
        return out

    def _follow(self, section: Section) -> None:
        if not self.as_cobol(section.number)[0]:
            self.flow(section.number)

    def look(self, sections: Sequence[Section], until: float, follow: Callable[[Section], object] | None = None) -> tuple[list[Section], list[Section]]:
        """The sections that one overview follows, and those that it has no room or no time for. `follow`: what reads one."""
        looked: list[Section] = []
        left: list[Section] = []
        room = FOLLOW_MAX
        for section in sections:
            if not section.code:
                continue
            if section.length > room or time.monotonic() > until:
                left.append(section)
                continue
            room -= section.length
            (follow or self._follow)(section)
            looked.append(section)
        return looked, left

    def found(self, sections: Sequence[Section]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        """Which programs the sections call and which services of the system they use, each with its places."""
        calls: dict[str, list[str]] = {}
        services: dict[str, list[str]] = {}
        for s in sections:
            f, words = self.flow(s.number), self.cobol(s.number)
            for at, value in f.calls.items():
                if words and at in f.code and words.statement(value, f.regs[at], lambda at, length: ""):
                    continue
                if at in f.code and value and value[0] in ("ext", "from") or value and value[0] == "at" and value[1] in self.entries:
                    calls.setdefault(self.called(value, s), []).append(self.stands(s, at))
            for at, i in f.code.items():
                if i.name in ("SVC", "PC"):
                    what = self.service(i, f.regs[at], f) if i.name == "SVC" else self.linked(f, i)
                    services.setdefault(what, []).append(self.stands(s, at))
        return calls, services

    @staticmethod
    def stands(s: Section, at: int) -> str:
        """A place in a section, as a request can name it."""
        return f"{s.name}+{at - s.at:X}" if s.name or not s.within else f"{at:X}"

    def statements(self, s: Section) -> list[str]:
        """What a COBOL program does, told by the calls that its compiler made: files, displays, performed parts."""
        f, words = self.flow(s.number), self.cobol(s.number)
        assert words is not None
        found: dict[str, list[int]] = {}
        parts: dict[str, list[int]] = {}
        shows: list[str] = []
        for at in sorted(f.code):
            regs = f.regs[at]
            if at in f.calls and (said := words.statement(f.calls[at], regs, self.reader(s))):
                verb = said.split(" ")[0] if said.startswith(("DISPLAY", "run-time")) else said
                found.setdefault(verb if verb != "run-time" else said, []).append(at - s.at)
                if verb == "DISPLAY" and "'" in said:
                    shows.append(f"{at - s.at:04X} {said[8:120]}")
            elif self.performed(f, at) is not None and (to := f.leads.get(at)):
                parts.setdefault(self.label(min(to), s, f), []).append(at - s.at)
        out = [f"COBOL section {s.name}. Files (from the compiler's own records):"] if words.files else [f"COBOL section {s.name}."]
        out += [" " + one for one in words.files]

        def some(d: Mapping[str, Sequence[int]]) -> str:
            return first([f"{k} ×{len(v)} at {first([f'{a:04X}' for a in v], 4)}" for k, v in sorted(d.items(), key=lambda x: x[1][0])], LIST_MAX, "; ")

        out.append("Statements (offset in the section): " + (some(found) or "none found"))
        if parts:
            out.append("Performed parts (PERFORM of a paragraph): " + some(parts))
        if shows:
            out.append("DISPLAY texts: " + first(shows, TEXTS_MAX, "; "))
        return out

    def texts(self, left: set[int]) -> list[tuple[int, str]]:
        """Runs of printable characters outside of the instructions."""
        out = []
        for s in self.m.sections.values():
            f = self.flow(s.number) if s.code and s.number not in left else None
            t = ebcdic(self.m.text[s.at:s.at + s.length])
            for x in re.finditer(r"[^.](?:[^.]|\.(?= |$)){5,}", t):
                a = s.at + x.start()
                said = x[0][:self.text_end(f, a, len(x[0]))] if f else x[0]
                if sum(ord(b) - ord(a) == 1 for a, b in itertools.pairwise(said)) > len(said) // 2:
                    continue  # an alphabet: part of a translate table
                if len(re.findall("[A-Za-z]", said)) >= len(said.replace(" ", "")) * 0.6 and len(said.strip()) > 5 and not (f and any(b in f.code for b in range(a, a + 6))):
                    out.append((a, re.sub("  +", " ", said.strip())))
        return out

    def meant(self, name: str, offset: int) -> tuple[Section, int] | str:
        """The section and the offset in it that a request means: an offset is one of the section it names, and
        without a name one of the program. Else what is wrong with it. The name of a class with one piece means that piece, and where no section has
        the name, that of an entry means its place."""
        if name:
            pieces = [one for one in self.m.sections.values() if one.name == name] or [one for one in self.m.sections.values() if one.within == name]
            s = min(pieces, key=lambda one: one.data) if pieces else None
            if s is None and (places := sorted(at for at, one in self.entries.items() if one == name)):
                places = [at for at in places if at < self.m.length] or places  # a function's descriptor in the static data has its name too
                if len(places) > 1:
                    return f"{name} stands at {len(places)} places of this program: {first([self.spot(at) for at in places], SHOWN_MAX)}. Ask for one by its offset, without a section."
                if s := self.m.section_at(places[0]):
                    offset += places[0] - s.at
                    name = _named(s)
            if s is None:
                named = [one.name for one in self.m.sections.values() if one.name]
                return f"This program has no section {name}. Its sections: {first(named, SHOWN_MAX) or 'none with a name'}."
            if offset >= s.length:
                return f"Offset {offset:X} is not inside section {name}, which ends before offset {s.length:X}."
            return s, offset
        s = self.m.section_at(offset) if offset < self.m.length else None
        if s is None:
            return f"Offset {offset:X} is not inside a section of this program, which ends before offset {self.m.length:X}."
        return s, offset - s.at

    def head(self, s: Section) -> str:
        """The line in front of a part of a section."""
        class_ = f" of class {s.within}{', data' if s.data else ''}" if s.within else ""
        head = (f"Class {s.within}, {STATIC}; offsets in it." if s.apart else
                f"Section {s.name or 'without a name'}{class_}, offsets in the section; add {s.at:X} for the offset in the program.")
        static = next((one.within for one in self.m.sections.values() if one.apart), "")
        return " ".join([head, *([OFFSETS.format(static)] if static and any(s.holds(at) for at in self.m.offsets) else []), *([statements.XPLINK] if self.flow(s.number).xplink else [])])

    def part(self, name: str, offset: int, room: int, length: int = 0) -> tuple[str, bool]:
        """The lines of a section from an offset on, and whether they reach its end, or that of `length` bytes."""
        meant = self.meant(name, offset)
        if isinstance(meant, str):
            return meant, True
        s, start = meant
        return self._part(s, start, min(s.length, start + length) if length else s.length, LINES_MAX, LINES_MAX * (4 if length else 1), room)

    def whole(self, name: str, offset: int, begin: complete.Place, room: int, until: float, made_from: str) -> dict[str, Any]:
        """Every line of the section that is named or holds this offset, without either of all sections in the order of their places, as far as
        they have room from `begin` on. After `until` no further section is begun. A later request goes on in the same text, so each section's is
        made whole and the same every time: from a program of COBOL that was not read to its end in time there is none."""
        sections = sorted((s for s in self.m.sections.values() if s.length), key=lambda s: s.at)
        kind = begin.kind or (complete.SECTION if name or offset else complete.PROGRAM)
        meant = self.meant(name, offset) if kind == complete.SECTION and not begin.kind else None
        if isinstance(meant, str):
            return {"text": "", "said": meant}
        units = [complete.Unit(number, _named(s), s.length) for number, s in enumerate(sections)]
        if kind == complete.SECTION:
            units = [unit for unit in units if (sections[unit.number] is meant[0] if meant else unit.number == begin.unit)]
        begun = False
        with bounds.all_of_it(self.until or math.inf) as making:
            def told(unit: complete.Unit) -> complete.Told:
                nonlocal begun
                if begun and time.monotonic() > until:
                    raise complete.Stop(complete.TIME_OVER)
                text = self._all(sections[unit.number])
                if making.stopped or begun and making.short:  # a process that begins with this section has more storage for it
                    raise complete.Stop(making.stopped or complete.STORAGE_OVER)
                begun, making.short = True, False
                return complete.Told(text, lacks=making.lacks())

            part = complete.part_of(units, kind, "sections", begin, room, told, made_from,
                                    [NOT_LOADED.format(", ".join(self.m.aside))] if self.m.aside and kind == complete.PROGRAM else [])
        return complete.answered(part, units[0].name if kind == complete.SECTION and units else "")

    def _all(self, s: Section) -> str:
        """All lines of a section, with those of each program of COBOL in it."""
        told = self.told(s, lambda one: one.every("\n".join([self.head(s), *self.hidden([s], [s], s.at)])))
        return self.elsewhere(s, told) if told else self._general(s, 0, s.length, bounds.NO_BOUND, bounds.NO_BOUND, bounds.NO_BOUND)[0]

    def _part(self, s: Section, start: int, stop: int, most: int, statements_most: int, room: int) -> tuple[str, bool]:
        """The lines of a section between two offsets, at most so many."""
        told = self.told(s, lambda one: one.part(start, "\n".join([self.head(s), *self.hidden([s], [s], s.at)]), most, room - len(ELSEWHERE) - 1))
        return (self.elsewhere(s, told[0]), told[1]) if told else self._general(s, start, stop, most, statements_most, room)

    def _general(self, s: Section, start: int, stop: int, most: int, statements_most: int, room: int) -> tuple[str, bool]:
        """These lines as instructions or their statements, whatever made the section."""
        head = " ".join(["\n".join([self.head(s), *self.hidden([s], [s], s.at)]), *self.unread(s)])
        f = self.flow(s.number)
        if f.code and not f.frames:
            text, whole = statements.part(self, s, start, stop, head, statements_most, room - len(ELSEWHERE) - 1)
            return self.elsewhere(s, text), whole
        out: list[str] = []
        room -= len(head) + GOES_ON_ROOM + len(ELSEWHERE)
        for at, line in self.lines(s, start, brief=True):
            if at >= stop:
                break
            room -= len(line) + 1
            if len(out) == most or room < 0:
                head += f"\nLines from {start:X} to before {at:X} of {s.length:X}; ask for the part from offset {at:X} for the next ones."
                return self.elsewhere(s, "\n".join([head, *out])), False
            out.append(line)
        return self.elsewhere(s, "\n".join([head, *out])), True

    def place(self, name: str, offset: int, there: bytes, before: int = 14, after: int = 5) -> str:
        """Around an offset that a message or a dump gives. `there`: the storage that the dump shows at this place, or from DATA_AT_PSW bytes in front of it on."""
        meant = self.meant(name, offset)
        if isinstance(meant, str):
            return meant
        s, at = meant[0], meant[0].at + meant[1]
        told = self.told(s, lambda one: one.place(at - s.at), at - s.at)
        near = max((place for place in self.entries if s.at <= place <= at), default=None) if s.within else None
        behind = f", {at - near:X} behind the entry {self.entries[near]}" if near is not None and self.entries[near] != s.name else ""
        out = [f"Offset {at:X} of the program is {_named(s)}+{at - s.at:X}{behind}." if not s.apart else f"Offset {at - s.at:X} of the static data is {self.label(at, s)}."]
        out += self.hidden([s], [s], s.at)
        same = [self.m.stands(start, there, self.instructed(s)) for start in (at, at - DATA_AT_PSW) if start >= 0]
        if there and same[0]:
            out.append("The bytes given stand at this place.")
        elif there and any(same):
            out.append(f"The bytes given stand {DATA_AT_PSW} bytes in front of this place, where the line DATA AT PSW of a symptom dump begins.")
        elif there and None in same:
            out.append("The bytes given were not compared: some of those that stand at this place are hidden.")
        elif there:
            out.append("The bytes given do NOT stand at this place. Either they are not the program's: a PSW holds an address, and a dump shows the bytes that stand there. "
                       "Or the offset counts from another place. Or another version of the program ran, or its storage was changed; then what follows may be wrong.")
        if told:
            return self.elsewhere(s, "\n".join([*out, *told]))
        out += self.unread(s)
        f = self.flow(s.number)
        failed = next((i for back in (2, 4, 6) if (i := f.code.get(at - back)) and i.end == at), None)
        if at not in f.code and failed is None:
            out.append("No instruction is known there: the program may have branched into data, or this place was not recognised as code.")
        lines = list(self.lines(s))
        near = next((n for n, (here, _) in enumerate(lines) if here >= at - s.at), len(lines))
        for here, line in lines[max(0, near - before):near + after]:
            sign = ">>" if failed and here == failed.at - s.at else "->" if here == at - s.at else "  "
            out.append(sign + line)
        out.append(PLACE_MARKS)
        if failed and failed.name in ("EX", "EXRL"):
            out.append("The instruction before is an EXECUTE: the one that failed may be its target.")
        for i in (failed, f.code.get(at)):
            out += instructions.at_failure(self.m.instruction(i.at) or i, i.at - s.at) if i else []
            if i and set("ls") & set(i.facts):
                out += [line for line in self.operands(f, i) if line not in out]
        return self.elsewhere(s, "\n".join(out))

    def operands(self, f: flow.Flow, i: instructions.Instruction) -> Iterator[str]:
        """What is known of the storage an instruction works on."""
        home, words = f.section, self.cobol(f.section.number)
        told = False
        for address in i.addresses:
            where, loose = flow.address(f.regs[i.at], address)
            size = address.length or i.length
            if where and where[0] == "at" and 0 <= where[1] < len(self.m.text):
                said = self.setters(f, f.uses, where[1], size)
                told = told or said != NOT_SET
                yield f"{self.label(where[1], home, f)}: at first {self.constant(where[1], min(32, size), i.name, home)}; {said}."
            elif where and where[0] == "ext" and not loose:
                _, name, at = where
                same = {place: uses for (other, place), uses in f.outside.items() if other == name}
                record = words.record(name) if words else None
                said = self.setters(f, same, at, size, "" if record else NOT_SET)
                told = told or said not in ("", NOT_SET)
                yield (f"{words.place(name, at) if words else f'{name}+{at:X}'}: "
                       + "; ".join(filter(None, (record and f"offset {at + record[1]} in the record of {record[0]}", said))) + ".")
            elif where is None and address.base:
                yield f"{instructions.address_text(address)}: R{address.base} is not known from the program alone; the dump has it."
        if told:
            yield "Not among those that set a field: a called program that gets its address, and a move whose length or place is known only when it runs."

    @staticmethod
    def setters(f: flow.Flow, used: Mapping[int, Sequence[tuple[int, int, bool]]], at: int, size: int, none: str = NOT_SET) -> str:
        """The instructions that write into `size` bytes at a place."""
        sets = sorted({by - f.section.at for place, uses in used.items() for by, length, written in uses
                       if written and place < at + size and at < place + max(length, 1)})
        return "set by " + first([f"{one:04X}" for one in sets], 8) if sets else none
