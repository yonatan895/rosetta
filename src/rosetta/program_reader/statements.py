# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""A section of an assembler program as structured text: statements, conditions in words, if and loop where the branches allow nothing else, services with their parameters.

What an instruction does comes from statement_table.py, where it goes and what the registers hold from flow.py. An instruction that the table does not know, or that this module cannot say for certain, stands as an instruction."""
from __future__ import annotations

import functools
import itertools
import re
from typing import TYPE_CHECKING, Any

from rosetta.program_reader import bounds, flow, instructions
from rosetta.program_reader.load_module import PROLOG, Section, ebcdic
from rosetta.program_reader.statement_table import TABLE

if TYPE_CHECKING:
    from rosetta.program_reader.text import Text

LEGEND = """One line: offset in the section, statement. ? in front: found by its look, not by following the program. L in front of an offset: something jumps there; D and L with an offset name places in the section, & is an address.
Offsets are hexadecimal, other numbers decimal. word, half and byte are storage of 4, 2 and 1 bytes; bytes(place, n) is n bytes; R5+1C is 1C behind the address in R5. What a place in the program holds stands behind its name: byte(D0040) (at first C'Y'). It is the value before the program runs. Mostly it is a constant, but nothing here proves that; the program can have changed it by then.
Where an instruction here writes on the place, its name stands alone. (at first) behind a service means its parameters.
A file is named by the DD name that its control block holds at first. Addresses in the program's own constants, addresses made with a number of them, and lists of parameters are followed as they are at first. A length R5+1 takes the low byte of R5, a shift by a register its last 6 bits.
Tests with < and > behind an addition or subtraction leave out the case that it overflowed. After a call or service, registers 0, 1, 14 and 15 may be new. ! marks an instruction that the program changes."""
XPLINK = """Its functions are called by XPLINK of Language Environment. At the entry R1 to R3 hold the first words of the parameters, R5 the function's place in the static data, R7 where it returns, and the frame of its caller begins 2048 bytes behind R4. The result is in R3. After such a call R0 to R3 and R5 to R7 may be new."""
LONG_LIST = f"the rest of a list with more than {bounds.LIST} entries, or without an end"
LONG_TABLE = f"the rest of a table with more than {bounds.FAR:,} addresses"
LONG_TEXT = f"the rest of a text of more than {bounds.FAR} characters"
GOES_ON_ROOM, REST_ROOM = 120, 40  # characters of the line that says where a part goes on, and characters of the line that says how many are left out
SIZES = {"word": 4, "half": 2, "uhalf": 2, "byte": 1, "sbyte": 1, "dword": 8, "double": 8, "float": 4}
TERM = re.compile(f"\\b({"|".join(SIZES)}|bytes|packed|digits|zones)\\((S[12])(?:, (N[12]?|\\d+))?\\)|\\b(?:[RGHPQFEAIU][1-5]|O1|GO|K|N[12]?|S[12])\\b")  # storage, or one name of the table
ORDER = {8: "= 0", 7: "!= 0", 4: "< 0", 11: ">= 0", 2: "> 0", 13: "<= 0", 1: "overflowed", 14: "did not overflow", 12: "<= 0 without overflow", 10: ">= 0 without overflow", 6: "!= 0 without overflow", 3: "> 0 or overflowed", 5: "< 0 or overflowed", 9: "= 0 or overflowed"}
SIGNS = {8: "= 0", 6: "!= 0", 4: "< 0", 10: ">= 0", 2: "> 0", 12: "<= 0"}
CODES = {"TRT": ("nothing was found", "it was found before the last byte", "it was found at the last byte"), "CLCL": ("the strings are equal", "the first string is lower", "the first string is higher"),
         "MVCL": ("both lengths were equal", "the target was shorter", "the target was longer", "nothing was moved, the areas overlap"), "CS": ("it was swapped", "it was not swapped"), "TS": ("it was off", "it was on before"),
         "ED": ("the last number is 0", "the last number is < 0", "the last number is > 0"), "TP": ("it is a valid packed number", "its sign is wrong", "a digit is wrong", "a digit and the sign are wrong"), "STCK": ("the clock is set",),
         "SRST": ("", "it was found", "it was not found", "the search is not finished")}
CODES |= {"TRTR": CODES["TRT"], "CLCLE": CODES["CLCL"][:3], "CLST": CODES["CLCL"], "CDS": CODES["CS"], "CSY": CODES["CS"], "CDSY": CODES["CS"], "CSG": CODES["CS"], "CDSG": CODES["CS"], "EDMK": CODES["ED"], "MVCLE": CODES["MVCL"][:3], "STCKE": CODES["STCK"], "STCKF": CODES["STCK"]}
SERVICES = {0: "EXCP", 1: "WAIT", 2: "POST", 3: "EXIT", 4: "GETMAIN", 5: "FREEMAIN", 6: "LINK", 7: "XCTL", 8: "LOAD", 9: "DELETE", 10: "GETMAIN or FREEMAIN", 11: "TIME", 12: "SYNCH", 13: "ABEND",
            14: "SPIE", 18: "BLDL or FIND", 19: "OPEN", 20: "CLOSE", 21: "STOW", 22: "OPEN TYPE=J", 23: "CLOSE TYPE=T", 24: "DEVTYPE", 25: "TRKBAL", 26: "LOCATE or CATALOG", 27: "OBTAIN", 29: "SCRATCH",
            30: "RENAME", 31: "FEOV", 34: "MGCR or QEDIT", 35: "WTO or WTOR", 36: "WTL", 40: "EXTRACT", 41: "IDENTIFY", 42: "ATTACH", 44: "CHAP", 46: "TTIMER or STIMERM", 47: "STIMER", 48: "DEQ",
            51: "SNAP or SDUMP", 56: "ENQ or RESERVE", 57: "FREEDBUF", 60: "ESTAE", 62: "DETACH", 63: "CHKPT", 64: "RDJFCB", 68: "SYNADAF", 69: "BSP", 78: "LSPACE", 79: "STATUS", 83: "SMFWTM", 87: "DOM",
            93: "TGET or TPUT", 94: "terminal control", 95: "SYSEVENT", 96: "STAX", 99: "DYNALLOC", 107: "MODESET", 109: "ESPIE or another extended service", 110: "CICS", 112: "PGRLSE", 113: "PGFIX", 119: "TESTAUTH",
            120: "GETMAIN or FREEMAIN", 121: "VSAM", 122: "extended LINK, LOAD or another", 130: "RACROUTE AUTH", 131: "RACROUTE VERIFY", 132: "RACROUTE LIST", 133: "RACROUTE DEFINE", 139: "CVAF"}
OPENED = {0: "INPUT", 1: "RDBACK", 3: "INOUT", 4: "UPDAT", 6: "OUTINX", 7: "OUTIN", 14: "EXTEND", 15: "OUTPUT"}
UNITS = ("TU", "BIN", "DEC", "MIC", "STCK")


def _table() -> dict[str, tuple[list[str], str, str]]:
    out: dict[str, tuple[list[str], str, str]] = {}
    for line in TABLE.strip().splitlines():
        names, ops, say, cc = line.split(";")
        out.update(dict.fromkeys(names.upper().split(), (ops.split(), say, cc)))
    return out


SAYS = _table()


def mask_of(i: instructions.Instruction) -> int:
    return int(i.operands[0][1])


def character(n: int) -> str:
    c = ebcdic(bytes([n]))
    return f"C'{c}'" if c.isalnum() or n == 0x40 else f"X'{n:02X}'" + (f" (C'{c}')" if c != "." or n == 0x4B else "")


def literal(b: bytes) -> str:
    """Bytes as characters where they are characters, else hexadecimal; nothing is left out without a word."""
    if len(b) == 1:
        return character(b[0])
    if len(set(b)) == 1 and len(b) > 4:
        return f"{len(b)} times {character(b[0])}"
    n, end = len(b), ""
    if n > 8 and b[-3:] == b"\x40\x40\x40":
        b, end = b.rstrip(b"\x40"), f" and blanks up to {n} bytes"
    if len(b) > (most := bounds.most(100)):
        b, end = b[:most], f"... ({n} bytes)"
    t = ebcdic(b)
    mark = "".join("c" if c != "." or v == 0x4B else "x" for c, v in zip(t, b, strict=True))
    runs = [(x[0][0], x.start(), x.end()) for x in re.finditer(r"c+|x+", mark)]
    if mark.count("c") >= len(b) * 0.6 and len(runs) <= 9 and re.search("c" * min(3, len(b)), mark) and t.strip():
        return " ".join(f"C'{t[x:y]}'" if k == "c" else f"X'{b[x:y].hex().upper()}'" for k, x, y in runs) + end
    if len(b) > (most := bounds.most(48)):
        b, end = b[:most], f"... ({n} bytes)"
    return f"X'{b.hex().upper()}'" + end


type Said = tuple[Any, ...] | str | None  # a value of a register, or what is said of it
type Loops = tuple[tuple[int, int], ...]  # the loops around an item: its first item, and the one behind it


class Item:
    __slots__ = ("act", "against", "at", "cond", "end", "falls", "sure", "text", "to")

    def __init__(self, at: int, end: int, sure: bool) -> None:
        self.at, self.end, self.sure = at, end, sure
        self.text: list[str] = []
        self.cond: str | None = None  # None: no branch, "": always
        self.against = ""  # the opposite of the condition
        self.to: int | None = None  # place inside that it branches to
        self.act = ""  # what else the branch does
        self.falls = True


VERBS = {1: "allocate", 2: "free", 3: "concatenate", 4: "take a concatenation apart", 5: "take out of use", 6: "allocate by DD name", 7: "ask about an allocation"}
ALLOCATED = {1: "DDNAME", 2: "DSNAME", 3: "MEMBER", 4: "STATUS", 5: "NORMAL DISPOSITION", 6: "CONDITIONAL DISPOSITION", 7: "TRACKS", 8: "CYLINDERS", 9: "BLOCK LENGTH", 10: "PRIMARY", 11: "SECONDARY", 12: "DIRECTORY", 13: "RELEASE", 16: "VOLUME", 21: "UNIT", 24: "SYSOUT", 28: "FREE=CLOSE", 29: "COPIES", 36: "DUMMY", 40: "TERMINAL", 48: "BLKSIZE", 60: "DSORG", 64: "KEYLEN", 66: "LRECL", 73: "RECFM", 80: "PASSWORD", 85: "DDNAME GIVEN BACK", 86: "DSNAME GIVEN BACK"}
UNLOCATED = {1: "DDNAME", 2: "DSNAME", 3: "MEMBER", 5: "DISPOSITION", 7: "UNALLOCATE", 8: "REMOVE"}


class Statements:
    def __init__(self, t: Text, s: Section) -> None:
        self.t, self.s, self.f, self.m = t, s, t.flow(s.number), t.m
        f = self.f
        self.written = bytearray(len(self.m.text) + 1)
        self.writers: dict[int, list[int]] = {}
        for a, uses in f.uses.items():
            for by, n, writes in uses:
                if writes and 0 <= a < len(self.m.text):
                    n = n or 256
                    self.written[a:a + n] = b"\1" * len(self.written[a:a + n])
                    self.writers.setdefault(a, []).append(by)
        for d in t.dcbs:
            self.written[d:d + flow.FILE_BLOCK] = b"\1" * flow.FILE_BLOCK
        self.named: dict[int, int] = {}
        self.order = sorted(f.code)
        self.executed = {to for at, i in f.code.items() if i.name in ("EX", "EXRL") for to in [self.target(i, f.regs[at])] if to is not None}
        self.setters = self.conditions()
        self.marks = {w[0][1] for at, i in f.code.items() if i.name in ("LA", "LAY") and (w := flow.address(f.regs[at], i.operands[1][1]))[0] and w[0][0] == "at"} | set(f.uses) | set(t.cells)
        self.at_first = False  # whether what is just said of a service has a value that may change
        self.told: set[int] = set()  # places whose text stands where their address is loaded

    # --- places and values
    def target(self, i: instructions.Instruction, regs: flow.Registers) -> int | None:
        k, v = i.operands[-1]
        where, loose = (("at", v), None) if k == "j" else flow.address(regs, v) if k == "@" else (regs[v] if v else None, None)
        return where[1] if where and where[0] == "at" and not loose else None

    def fixed(self, a: int, n: int) -> bool:
        """Whether no instruction here writes on these bytes: they are at least what stands there at first."""
        if a < 0 or a + n > len(self.m.text) or 1 in self.written[a:a + n]:
            return False
        self.at_first = self.at_first or not self.f.lasts(a, n)
        return True

    def place(self, regs: flow.Registers, v: instructions.Address | int, size: int) -> tuple[str, int | None]:
        """A storage operand in words, and where it is, if that is known and nothing hangs on a register."""
        where, loose = (("at", v), None) if isinstance(v, int) else flow.address(regs, v)
        more = f"+R{loose}" if loose else ""
        if where and where[0] == "at" and 0 <= where[1] <= len(self.m.text):
            a = where[1]
            for d in self.t.dcbs:
                if d < a < d + flow.FILE_BLOCK:
                    return f"+{a - d:X} of the DCB for {self.file(("at", d))}" + more, None
            name = self.t.label(a, self.s, self.f)
            if a not in self.f.code:
                self.named[a] = max(self.named.get(a, 0), size)
            return name + more, None if loose else a
        if isinstance(v, int):
            return "outside", None
        if where and where[0] == "is" and not v.indexed and 0 <= where[1] < 0x240:
            return f"PSA+{where[1]:X}" + (f" ({flow.SYSTEM[where[1]]})" if where[1] in flow.SYSTEM else "") + more, None
        if where and where[0] == "ext":
            return str(where[1]) + (f"+{where[2]:X}" if where[2] else "") + more, None
        parts = [f"R{r}" for r in (v.base, v.indexed) if r]
        return "+".join(parts + ([f"{v.displacement:X}"] if v.displacement > 0 else [])) + (f"-{-v.displacement:X}" if v.displacement < 0 else "") if parts else f"address {v.displacement:X}", None

    def value(self, a: int, n: int, kind: str) -> str | None:
        """The constant at a place, as an operand of this kind."""
        if kind in ("word", "bytes") and (r := self.t.cells.get(a) or self.t.cells.get(a + 1)) and r.at + r.length == a + 4 and n in (3, 4):
            front = self.m.text[a] if r.length == 3 and n == 4 else 0
            return "&" + re.sub(r"^[AV]\((.*)\)$", r"\1", self.t.constant(a, 4, "", self.s)) + (f" with X'{front:02X}' in front" if front else "")
        if (offset := self.m.offsets.get(a)) and offset[0] == n:
            return offset[1]
        if any(c in self.t.cells for c in range(a - 3, a + n)) and any(r.at < a + n and r.at + r.length > a for c in range(a - 3, a + n) if (r := self.t.cells.get(c))):
            return None
        b = self.m.text[a:a + n]
        if self.m.hides(a, n):
            return literal(b)  # no number is made of asterisks
        if kind in ("word", "half", "dword"):
            x = int.from_bytes(b, "big", signed=True)
            return str(x) if abs(x) < 1 << 20 else f"X'{b.hex().upper()}'"
        if kind == "uhalf":
            return str(int.from_bytes(b, "big"))
        if kind == "byte":
            return character(b[0])
        if kind == "packed":
            h = b.hex()
            return ("-" if h[-1] in "bd" else "") + (h[:-1].lstrip("0") or "0") if h[:-1].isdigit() and h[-1] in "abcdef" else None
        if kind == "bytes" and n:
            return literal(b)
        return None

    def storage(self, regs: flow.Registers, v: instructions.Address | int, kind: str, n: int, shown: str, read: bool) -> str:
        place, a = self.place(regs, v, n)
        name = f"{kind}({place}{(", " + shown if kind not in SIZES else "")})"
        if read and a is not None and n and a not in self.f.code and self.fixed(a, n) and (value := self.value(a, n, kind)) is not None:
            return value if self.f.lasts(a, n) else f"{name} (at first {value})"
        return name

    def points(self, at: int) -> list[int]:
        """The addresses in a table of them."""
        out: list[int] = []
        while len(out) < bounds.most(flow.TABLE_MAX, bounds.FAR) and (a := self.t.word(at + 4 * len(out))) is not None:
            out.append(a)
        if len(out) == bounds.FAR and self.t.word(at + 4 * bounds.FAR) is not None:
            bounds.lack(LONG_TABLE)
        return out

    def pointer(self, value: flow.Value, r: int | None = None) -> str:
        """A value of a register in words."""
        if value is None or value[0] in ("from", "of"):
            return f"R{r}" if r is not None else "?"
        if value[0] == "was":
            return f"R{r}" if r is not None else self.pointer(("is", value[1])) + " (at first)"
        if value[0] == "is":
            return str(value[1]) if abs(value[1]) < 1 << 20 else f"X'{value[1] & 0xFFFFFFFF:08X}'"
        if value[0] == "at" and not 0 <= value[1] <= len(self.m.text):
            return f"R{r}" if r is not None else "an address outside of the program"
        if value[0] == "at":
            return "&" + self.name(value[1])
        return f"&{value[1]}" + (f"+{value[2]:X}" if value[2] else "")

    def name(self, a: int) -> str:
        if a in self.t.dcbs:
            return f"(DCB for {self.file(("at", a))})"
        if 0 <= a < len(self.m.text) and a not in self.f.code:
            self.named.setdefault(a, 0)
        return self.t.label(a, self.s, self.f)

    # --- one instruction as a statement
    def terms(self, i: instructions.Instruction, regs: flow.Registers, by: int | None) -> dict[str, str] | None:
        """What the names in the table stand for in this instruction. by: the register of the EXECUTE that runs it."""
        if i.name not in SAYS or len(SAYS[i.name][0]) != len(i.operands):
            return None
        out: dict[str, Any] = {}
        for name, (_, v) in zip(SAYS[i.name][0], i.operands, strict=True):
            if name[0] == "R":
                n = name[1]
                out |= {"R" + n: f"R{v}", "G" + n: f"G{v}", "H" + n: f"high32(G{v})", "P" + n: f"R{v}:R{v | 1}", "Q" + n: f"G{v}:G{v | 1}", "F" + n: f"F{v}", "E" + n: f"F{v}"}
                if n == "1":
                    out |= {"O1": f"R{v | 1}", "GO": f"G{v | 1}"}
            elif name[0] == "A":
                out[name] = f"A{v}"
            elif name == "K":
                out["K"] = str(v.displacement & 63) if not v.base else f"R{v.base}" + (f"+{v.displacement & 63}" if v.displacement & 63 else "")
            elif name[0] == "I":
                out[name] = str(v)
                raw = v & 0xFF if i.name in ("CLI", "MVI", "TM", "NI", "OI", "XI", "CLIY", "MVIY", "TMY", "NIY", "OIY", "XIY") else v & 0xFFFF if i.size == 4 or -1 << 15 <= v < 1 << 16 else v & 0xFFFFFFFF
                byte = i.name in ("CLI", "MVI", "CLIY", "MVIY")
                out["U" + name[1]] = character(raw) if byte else f"X'{raw:02X}'" if i.name[-1] != "Y" and i.name[0] in "TNOX" or i.name[0] in "NOXT" else str(v if v >= 0 else v & (0xFFFFFFFF if i.size == 6 else 0xFFFF))
                if by is not None and i.name in ("CLI", "MVI", "TM", "NI", "OI", "XI"):
                    out["U" + name[1]] = f"low8(R{by})" + (f" | X'{raw:02X}'" if raw else "")
            elif name[0] in "MS":
                out[name] = v
        lengths = [v.length for k, v in i.operands if k == "@"]
        if lengths and lengths[0] is not None:
            if by is None:
                out["N"], out["N1"] = str(lengths[0]), str(lengths[0])
            else:
                second = len(lengths) > 1 and lengths[1] is not None
                one = f"R{by}" if not second else f"(R{by} >> 4 & 15)"
                out["N"] = out["N1"] = one + "+1" if lengths[0] == 1 else f"({one} | {lengths[0] - 1})+1"
        if len(lengths) > 1 and lengths[1] is not None:
            out["N2"] = str(lengths[1]) if by is None else f"(R{by} & 15)+1" if lengths[1] == 1 else f"(R{by} & 15 | {lengths[1] - 1})+1"
        return out

    def fill(self, text: str, i: instructions.Instruction, regs: flow.Registers, terms: dict[str, Any], by: int | None, read: bool = True) -> str:
        """A piece of a statement with the operands put in."""
        def term(x: re.Match[str]) -> str:
            kind, s, n = x[1], x[2], x[3]
            if not kind:
                return self.place(regs, terms[x[0]], 0)[0] if x[0][0] == "S" and x[0] in terms else str(terms.get(x[0], x[0]))
            shown = "" if kind in SIZES else str(terms.get(n, n))
            size = SIZES.get(kind) or (int(shown) if shown.isdigit() else 0)
            if kind == "bytes" and size == 1:
                kind = "byte"
            return self.storage(regs, terms[s], kind, size, shown, read)

        text = TERM.sub(term, text)
        text = re.sub(r"\bu\((-?\d+)\)", lambda x: str(int(x[1]) & 0xFFFFFFFF), text)
        return re.sub(r"\bu\((C'.*?'|X'.*?'|&\w+)\)", r"\1", text)

    def statement(self, i: instructions.Instruction, regs: flow.Registers, by: int | None = None) -> str | None:
        """What it does; "" if it only sets the condition code; None if it must stand as an instruction."""
        terms = self.terms(i, regs, by)
        if terms is None:
            return None
        say = SAYS[i.name][1]
        if by is not None and i.name not in ("CLI", "MVI", "TM", "NI", "OI", "XI") and not (i.size == 6 and i.operands[0][0] == "@" and i.operands[0][1].length is not None):
            return None  # the EXECUTE picks other registers
        if say.startswith("!"):
            return self.special(i, regs, terms, by)
        if not say:
            return ""
        same = len(i.operands) > 1 and i.operands[0] == i.operands[1] and i.operands[0][0] == "r"
        if same and i.name in ("SR", "SLR", "XR", "SGR", "XGR", "SLGR"):
            return f"{terms["G1" if "G" in i.name else "R1"]} = 0"
        if same and i.name in ("LTR", "LTGR", "LR", "NR", "OR"):
            return ""
        if i.name in ("NI", "OI", "NIY", "OIY") and by is None:
            n = i.operands[1][1] & 0xFF
            place = self.storage(regs, i.operands[0][1], "byte", 1, "", False)
            if i.name[0] == "N" and n == 0:
                return place + " = 0"
            return f"bits X'{(n if i.name[0] == "O" else ~n & 0xFF):02X}' {("on" if i.name[0] == "O" else "off")} in {place}"
        left, _, right = say.partition(" = ")
        text = f"{self.fill(left, i, regs, terms, by, False)} = {self.fill(right, i, regs, terms, by)}"
        return text + self.overlaps(i) + self.begins(i, regs, by)

    @staticmethod
    def overlaps(i: instructions.Instruction) -> str:
        """The machine goes from left to right, byte by byte: that matters where the target begins inside the source."""
        (k, a), (m, b) = i.operands[0], i.operands[-1]
        if i.name in ("MVC", "MVN", "MVZ", "NC", "OC", "XC") and k == m == "@" and (a.base, a.indexed) == (b.base, b.indexed) and b.displacement < a.displacement < b.displacement + max(a.length, 2):
            return " (byte by byte from the left: the areas overlap)"
        return ""

    def begins(self, i: instructions.Instruction, regs: flow.Registers, by: int | None) -> str:
        """For a length that only the register of an EXECUTE knows: what the constant begins with."""
        if by is None:
            return ""
        for k, v in i.operands[1:]:
            if k == "@" and (where := flow.address(regs, v))[0] and where[0][0] == "at" and not where[1] and self.fixed(where[0][1], 8) and where[0][1] not in self.f.code:
                a, most = where[0][1], bounds.most(24, 256)
                return f"   (there at first: {literal(self.m.text[a:min([a + most] + [x for x in self.marks if a < x < a + most])])}...)"
        return ""

    def special(self, i: instructions.Instruction, regs: flow.Registers, terms: dict[str, Any], by: int | None) -> str | None:
        name, ops = i.name, i.operands
        word = SAYS[name][1][1:].split(" ")
        kind = word[0]

        def r(n: int) -> str:
            return f"R{n & 15}"

        def store(v: instructions.Address, how: str, n: int, read: bool = True) -> str:
            return self.storage(regs, v, how, n, str(n), read)

        if kind == "la":
            v = ops[1][1]
            if isinstance(v, int):
                return f"{terms["R1"]} = {self.shown(("at", v))}"
            where, loose = flow.address(regs, v)
            if where and not (where[0] == "at" and not 0 <= where[1] <= len(self.m.text)):
                return f"{terms["R1"]} = {self.shown(where, loose)}"
            parts = sorted((f"R{x}" for x in (v.base, v.indexed) if x), key=lambda x: x != terms["R1"])
            return f"{terms["R1"]} = {" + ".join(parts) + (f" + {v.displacement}" if v.displacement > 0 else f" - {-v.displacement}" if v.displacement < 0 else "")}"
        if kind in ("icm", "stcm", "clm"):
            part, n = self.part_of(ops[0][1], ops[1][1])
            if not n:
                return None
            if kind == "clm":
                return ""
            if kind == "icm":
                return f"{part} = {store(ops[2][1], {4: "word", 1: "byte"}.get(n, "bytes"), n)}"
            return f"{store(ops[2][1], {4: "word", 1: "byte"}.get(n, "bytes"), n, read=False)} = {part}"
        if kind in ("lm", "stm") and word[1] == "r":
            first, last, v = ops[0][1], ops[1][1], ops[2][1]
            n = (last - first) % 16 + 1
            many = f"{r(first)} to {r(last)}" if n > 1 else r(first)
            if v.base == 13 and not v.indexed and v.displacement == 12 + 4 * ((first - 14) % 16) and (13, 13) in self.f.callers.get(i.at, ()):
                return f"restore the caller's {many}" if kind == "lm" else f"save the caller's {many}"
            place = f"bytes({self.place(regs, v, 4 * n)[0]}, {4 * n})"
            return f"{many} = {place}" if kind == "lm" else f"{place} = {many}"
        if kind == "mvc":
            (_, a), (_, b) = ops
            x, y = flow.address(regs, a)[0], flow.address(regs, b)[0]
            if (x and y and x[:-1] == y[:-1] and x[-1] == y[-1] + 1 or x is None and y is None and a.base == b.base and a.displacement == b.displacement + 1) and terms["N"] != "1":
                return f"fill bytes({self.place(regs, a, a.length)[0]}, {terms["N"]}) with {store(b, "byte", 1)}"
            return self.fill("bytes(S1, N)", i, regs, terms, by, False) + " = " + self.fill("bytes(S2, N)", i, regs, terms, by) + self.overlaps(i) + self.begins(i, regs, by)
        if kind == "xc":
            if ops[0][1][:1] + ops[0][1][3:] == ops[1][1][:1] + ops[1][1][3:]:
                return self.fill("bytes(S1, N)", i, regs, terms, by, False) + " = 0"
            return self.fill("bytes(S1, N)", i, regs, terms, by, False) + " = " + self.fill("bytes(S1, N) ^ bytes(S2, N)", i, regs, terms, by) + self.overlaps(i)
        if kind == "trt":
            where, loose = flow.address(regs, ops[1][1])
            stops = self.stops(where[1]) if where and where[0] == "at" and not loose else ""
            return f"scan {self.fill("bytes(S1, N)", i, regs, terms, by)} with table {self.place(regs, ops[1][1], 256)[0]}{stops}; if found: R1 = its address, low8(R2) = its table entry"
        if kind == "ed":
            place = self.fill("bytes(S1, N)", i, regs, terms, by, False)
            return f"{place} = the packed numbers at {self.place(regs, ops[1][1], 8)[0]} edited by the pattern there{("; R1 = address of the first digit" if name == "EDMK" else "")}"
        if kind == "mvo":
            return self.fill("bytes(S1, N1) = bytes(S2, N2) one digit to the left, before the last digit of bytes(S1, N1)", i, regs, terms, by, False)
        if kind == "dp":
            if by is not None:
                return None
            (_, a), (_, b) = ops
            q = a.length - b.length
            place = self.place(regs, a, a.length)[0]
            return f"packed({place}, {q}) = quotient, packed({place}+{q:X}, {b.length}) = remainder of packed({place}, {a.length}) / {store(b, "packed", b.length)}"
        if kind == "srp":
            (_, a), (_, k), (_, digit) = ops
            if k.base:
                return None
            n = (k.displacement & 63) - (64 if k.displacement & 32 else 0)
            place = self.storage(regs, a, "packed", a.length, str(a.length), False)
            return f"{place} = it * {10 ** n}" if n >= 0 else f"{place} = it / {10 ** -n}{(", rounded" if digit == 5 else ", cut off" if digit == 0 else f", rounded with {digit}")}"
        if kind == "tp":
            return ""
        if kind == "ts":
            return f"test and set {store(ops[0][1], "byte", 1, read=False)}"
        if kind == "cs" and word[2] == "word":
            place = store(ops[2][1], "word", 4, read=False)
            return f"if {terms["R1"]} = {place}: {place} = {terms["R3"]}, else {terms["R1"]} = {place} (in one step)"
        if kind == "cs" and word[1] == "P1" and name != "CDSG":
            place = store(ops[2][1], "dword", 8, read=False)
            return f"if {terms["P1"]} = {place}: {place} = {terms["P3"]}, else {terms["P1"]} = {place} (in one step)"
        if kind == "mvcl":
            a, b = ops[0][1], ops[1][1]
            if regs[b | 1] and regs[b | 1][0] == "is" and regs[b | 1][1] & 0xFFFFFF == 0:
                return f"fill low24({r(a | 1)}) bytes at {r(a)} with {character(regs[b | 1][1] >> 24 & 255)}"
            return f"copy to {r(a)}, low24({r(a | 1)}) bytes, from {r(b)}, low24({r(b | 1)}) bytes; a rest is filled with high8({r(b | 1)})"
        if kind == "srst":
            a, b = ops[0][1], ops[1][1]
            return f"search from address {r(b)} to before address {r(a)} for the byte low8(R0); if found: {r(a)} = its address"
        if kind == "clcl":
            a, b = ops[0][1], ops[1][1]
            return f"compare low24({r(a | 1)}) bytes at {r(a)} with low24({r(b | 1)}) bytes at {r(b)}, the shorter one filled with high8({r(b | 1)})"
        return None

    def part_of(self, r: int, mask: int) -> tuple[str, int]:
        """The bytes of a register that a mask picks."""
        known = {15: "R%d", 7: "low24(R%d)", 3: "low16(R%d)", 1: "low8(R%d)", 8: "high8(R%d)", 12: "high16(R%d)", 14: "high24(R%d)"}
        return (known[mask] % r if mask in known else f"byte{("s" if mask.bit_count() > 1 else "")} {",".join(str(k) for k in range(4) if mask >> 3 - k & 1)} of R{r}"), mask.bit_count()

    def shown(self, where: tuple[Any, ...], loose: int | None = None) -> str:
        """An address that is loaded, with the text or the file that stands there."""
        text = self.pointer(where) + (f" + R{loose}" if loose else "")
        if where[0] == "at" and where[1] not in self.t.dcbs and where[1] not in self.f.code and 0 <= where[1] < len(self.m.text):
            most = bounds.most(72, bounds.FAR)
            t = ebcdic(self.m.text[where[1]:where[1] + most])
            n = len(t) if (dot := re.search(r"\.(?! |$)", t)) is None else dot.start()
            n = min([self.t.text_end(self.f, where[1], n)] + [k for k in range(1, n) if where[1] + k in self.marks])
            if n >= 3 and t[:n].strip() and self.fixed(where[1], n):
                text += f" (there at first: C'{t[:n].rstrip()}'{("..." if n == most else "")})"
                if n == most:
                    bounds.lack(LONG_TEXT)
                self.told.add(where[1])
        return text

    def stops(self, a: int) -> str:
        """The characters that a table of TRT stops at."""
        if not self.fixed(a, 256):
            return ""
        table = self.m.text[a:a + 256]
        on = [n for n in range(256) if table[n]]
        at_first = "" if self.f.lasts(a, 256) else "at first "
        if len(on) > 128:
            return f" ({at_first}stops at all but {self.characters([n for n in range(256) if not table[n]])})" if len(on) < 256 else f" ({at_first}stops at every byte)"
        return f" ({at_first}stops at {self.characters(on)})" if on else f" ({at_first}stops nowhere)"

    @staticmethod
    def characters(them: list[int]) -> str:
        runs: list[list[int]] = []
        for n in them:
            if runs and runs[-1][1] == n - 1 and (n & 15) and ebcdic(bytes([n])).isalnum() == ebcdic(bytes([runs[-1][0]])).isalnum():
                runs[-1][1] = n
            else:
                runs.append([n, n])

        def one(n: int) -> str:
            return f"C'{ebcdic(bytes([n]))}'" if ebcdic(bytes([n])) != "." or n == 0x4B else f"X'{n:02X}'"

        return ", ".join(one(a) if a == b else f"{one(a)} to {one(b)}" for a, b in runs[:bounds.most(14)]) + (" and more" if len(runs) > bounds.most(14) else "")

    # --- conditions
    def conditions(self) -> dict[int, frozenset[int]]:
        """For every instruction: which instructions may have set the condition code that it finds; -1 for one that is not known."""
        f, out = self.f, dict[int, frozenset[int]]()
        entries = {a for a in self.t.entries if a in f.code} | {t for at, i in f.code.items() if i.name in flow.LINKS for t in f.leads.get(at, ()) if not self.skips(at, i)}
        back: dict[int, set[int]] = {}
        for at, places in f.comes.items():
            for t in places:
                back.setdefault(t, set()).add(at)
        for _ in range(12):
            before = {a: len(v) for a, v in out.items()}
            last, end, falls = frozenset[int](), -1, False
            for at in self.order:
                if at in self.executed and end != at:
                    continue
                here = set(out.get(at, ()))
                if end == at and falls:
                    here |= last
                elif at not in f.targets and at not in back and at not in entries:
                    here.add(-1)
                if at in entries:
                    here.add(-1)
                here |= back.get(at, set())
                for source in f.targets.get(at, ()):
                    if source in f.code and (f.code[source].name not in flow.LINKS or self.skips(source, f.code[source])):
                        here.update(out.get(source, ()))
                out[at] = frozenset(here)
                i = f.code[at]
                if i.name in ("EX", "EXRL"):
                    j = self.ran(i, f.regs[at])
                    last = frozenset((at,)) if j is None or "c" in j.facts else out[at]
                elif i.name in flow.LINKS and i.operands[-1] != ("r", 0) and not self.skips(at, i) or i.name in ("SVC", "PC") or "c" in i.facts:
                    last = frozenset((at,))
                else:
                    last = out[at]
                end, falls = i.end, not flow.jumps_away(i) and not (i.name in flow.LINKS and self.skips(at, i))
            if before == {a: len(v) for a, v in out.items()}:
                break
        return out

    def ran(self, i: instructions.Instruction, regs: flow.Registers) -> instructions.Instruction | None:
        """The instruction that an EXECUTE runs."""
        to = self.target(i, regs)
        return None if to is None else self.f.code.get(to)

    def skips(self, at: int, i: instructions.Instruction) -> bool:
        """A BAL that jumps over the data whose address it loads."""
        value = self.f.calls.get(at)
        return bool(value and value[0] == "at" and i.operands[0][1] in (0, 1, 15) and i.end <= value[1] <= i.end + 4096)

    def still(self, start: int, at: int, said: str) -> bool:
        """Whether what is said of the registers and storage behind the instruction at start holds until at."""
        a = self.f.code[start].end
        while a < at:
            j = self.f.code.get(a)
            if j is None or flow.jumps_away(j) or j.name in flow.LINKS or j.name in ("SVC", "PC", "EX", "EXRL", "LM", "CVB"):
                return False
            if "s" in j.facts and "(" in said:
                return False
            new = {v | n for k, v in j.operands[:2 if "W" in j.facts else 1 if "w" in j.facts else 0] if k in "rp" for n in ((0, 1) if k == "p" or "W" in j.facts else (0,))}
            if "i" in j.facts or any(re.search(f"\\bR{r}\\b", said) for r in new):
                return False
            a = j.end
        return a == at

    def test(self, at: int, mask: int) -> str:
        """The condition of a branch in words."""
        by = self.setters.get(at, frozenset())
        plain = " or ".join(str(n) for n in range(4) if mask >> 3 - n & 1)
        if len(by) != 1 or -1 in by:
            known = sorted(b for b in by if b >= 0)
            said = {self.said(b, mask) for b in known} if known and -1 not in by and len(known) < 4 else set()
            one = said.pop() if len(said) == 1 else None
            if one and all(re.search(r"\b[RG]\d", one) is None or self.still(b, at, one) for b in known):
                return one
            return f"condition code is {plain}{(f" (set at {" or ".join(f"{b - self.s.at:04X}" for b in known[:bounds.most(4)])})" if known else "")}"
        start, = by
        what = self.said(start, mask)
        i = self.f.code[start]
        if what is None:
            return f"condition code is {plain} ({("from the call" if i.name in flow.LINKS or i.name in ("SVC", "PC") else i.name)} at {start - self.s.at:04X})"
        return what if self.still(start, at, what) else what + f" (as it was at {start - self.s.at:04X})"

    def said(self, start: int, mask: int) -> str | None:
        """What the condition code of the instruction at start means for a mask; in a comparison with a sign, large numbers below zero stand as numbers."""
        said = self.meant(start, mask)
        if said and self.f.code[start].name in ("C", "CY", "CFI", "CG", "CGFI", "CGF"):
            said = re.sub(r"X'([89A-F](?:[0-9A-F]{7}|[0-9A-F]{15}))'", lambda x: str(int(x[1], 16) - (1 << 4 * len(x[1]))), said)
        return said

    def meant(self, start: int, mask: int) -> str | None:
        i, regs, by = self.f.code[start], self.f.regs[start], None
        if i.name in ("EX", "EXRL"):
            by = i.operands[0][1]
            if (run := self.ran(i, regs)) is None:
                return None
            i = run
        if (terms := self.terms(i, regs, by)) is None:
            return None
        cc = SAYS[i.name][2]
        kind, _, rest = cc.partition(" ")
        if i.name in ("ICM", "ICMY", "CLM", "CLMY"):
            part, n = self.part_of(i.operands[0][1], i.operands[1][1])
            if not n:
                return None
            place = self.storage(regs, i.operands[2][1], {4: "word", 1: "byte"}.get(n, "bytes"), n, str(n), i.name[0] == "C")
            if i.name[0] == "C":
                return self.compared(part if n < 4 else f"u({part})", place, mask)
            if n == 4:
                return self.joined(part, SIGNS, mask & 14)
            return {8: part + " = 0", 6: part + " != 0", 4: f"the first bit of {part} is on", 10: f"the first bit of {part} is off"}.get(mask & 14)
        if kind == "code" or kind == "clock":
            words = CODES.get(i.name)
            if not words:
                return None
            if i.name in ("TRT", "TRTR") and mask & 14 == 6:
                return "it was found"
            if i.name == "TP" and mask & 15 == 7:
                return "it is not a valid packed number"
            if i.name[:4] in ("CLCL", "CLST"):
                return self.compared("the first string", "the second", mask) if mask & 14 else None
            some = [words[n] for n in range(len(words)) if mask >> 3 - n & 1 and words[n]]
            return " or ".join(some) if some else None
        if kind == "sum":
            return self.joined(self.fill(rest, i, regs, terms, by, False), ORDER, mask)
        if kind == "sign":
            return self.joined(self.fill(rest, i, regs, terms, by, False), SIGNS, mask & 14)
        if kind == "zero":
            word = {8: " = 0", 4: " != 0"}.get(mask & 12)
            return word and (self.fill(rest, i, regs, terms, by, i.name in ("OC", "NC") and i.operands[0] == i.operands[1]) + word)
        if kind == "cmp":
            a, b = rest.split(" ? ")
            return self.compared(self.fill(a, i, regs, terms, by), self.fill(b, i, regs, terms, by), mask)
        if kind in ("tm", "tmr"):
            place, _, bits = rest.partition(" & ")
            place, bits, n = self.fill(place, i, regs, terms, by, False), terms["U2"], i.operands[1][1] & 0xFFFF
            if by is None and n == 0:
                return None
            if by is None and n.bit_count() == 1:
                state = "off" if mask in (8, 14, 12, 10) else "on" if mask in (1, 7, 5, 3) else ""
                return f"bit {bits} of {place} is {state}" if state else None
            mask = mask if kind == "tmr" else mask & 13
            states = {8: "all off", 1: "all on", 5: "not all off", 7: "not all off", 12: "not all on", 14: "not all on", 4: "some on, some off", 9: "all on or all off"}
            return f"bits {bits} of {place} are {states[mask]}" if mask in states else None
        if kind in ("carry", "borrow"):
            what = self.fill(rest, i, regs, terms, by, False)
            if kind == "carry":
                return {10: what + " = 0", 5: what + " != 0", 3: "there was a carry", 12: "there was no carry"}.get(mask)
            return {2: what + " = 0", 10: what + " = 0", 5: what + " != 0", 13: what + " != 0", 4: "the subtraction borrowed (the first was lower, unsigned)", 12: "the subtraction borrowed (the first was lower, unsigned)",
                    3: "the subtraction did not borrow (the first was not lower, unsigned)", 11: "the subtraction did not borrow (the first was not lower, unsigned)", 1: "the first was higher, unsigned"}.get(mask)
        return None

    @staticmethod
    def joined(what: str, words: dict[int, str], mask: int) -> str | None:
        return f"{what} {words[mask]}" if mask in words else None

    @staticmethod
    def compared(a: str, b: str, mask: int) -> str | None:
        sign = {8: "=", 6: "!=", 4: "<", 10: ">=", 2: ">", 12: "<="}.get(mask & 14)
        if sign in ("=", "!="):
            a, b = (re.sub(r"^u\((.*)\)$", r"\1", x) for x in (a, b))
        return sign and f"{a} {sign} {b}"

    # --- what services and calls are given
    def constant(self, a: int, n: int) -> int | None:
        return int.from_bytes(self.m.text[a:a + n], "big") if self.fixed(a, n) and not self.m.hides(a, n) else None

    def cell(self, a: int, at: int, length: int = 4) -> Said:
        """The word at a place as it is when the instruction at runs: what stands there from the beginning, or what the program put there shortly before. A str is what is said of it."""
        if self.fixed(a, 4):
            if (r := self.t.cells.get(a) or self.t.cells.get(a + 1)) and r.at + r.length == a + 4:
                n = int.from_bytes(self.m.text[r.at:r.at + r.length], "big")
                return ("ext", self.m.externals[r.to], n) if r.to in self.m.externals else ("at", n)
            return None if self.m.hides(a, 4) else ("is", int.from_bytes(self.m.text[a + 4 - length:a + 4], "big"))
        by = [w for x in range(a, a + 4) for w in self.writers.get(x, ()) if at - 80 < w < at]
        if len(by) == 1 and (i := self.f.code.get(by[0])) and i.name in ("ST", "STY", "STCM") and all(j.name != "BC" for j in (self.f.code.get(x) for x in range(by[0], at, 2)) if j):
            r = i.operands[0][1]
            return self.f.regs[by[0]][r] or f"what R{r} held at {by[0] - self.s.at:04X}"
        return None

    def allocation(self, a: int, at: int) -> str | None:
        """What a request block of dynamic allocation asks for, where all of it stands in the program."""
        def plainly(v: Said) -> Said:
            return ("at", v[1] & 0x7FFFFFFF) if isinstance(v, tuple) and v[0] == "at" else v

        rb = plainly(self.cell(a, at))
        if not isinstance(rb, tuple) or rb[0] != "at" or not 0 <= rb[1] <= len(self.m.text) - 20 or not self.fixed(rb[1], 2) or self.m.text[rb[1]] != 20 or not 1 <= (verb := self.m.text[rb[1] + 1]) <= 7:
            return None
        units: list[str] = []
        table = plainly(self.cell(rb[1] + 8, at))
        while isinstance(table, tuple) and table[0] == "at" and 0 <= (entry := table[1] + 4 * len(units)) <= len(self.m.text) - 4 and len(units) < bounds.most(32, bounds.LIST):
            unit, last = self.t.word(entry), self.m.text[entry] & 0x80
            unit = unit and unit & 0x7FFFFFFF
            if unit is None or not 0 <= unit <= len(self.m.text) - 6 or not self.fixed(unit, 4):
                units.append("one that is made at run time")
            else:
                key, count, k, values = int.from_bytes(self.m.text[unit:unit + 2], "big"), int.from_bytes(self.m.text[unit + 2:unit + 4], "big"), unit + 4, []
                if count > bounds.LIST:
                    bounds.lack(LONG_LIST)
                for _ in range(min(count, bounds.most(8, bounds.LIST))):
                    n = int.from_bytes(self.m.text[k:k + 2], "big")
                    b = self.m.text[k + 2:k + 2 + n]
                    values.append((f"set at run time at {self.t.label(k + 2, self.s, self.f)}") if not self.fixed(k, n + 2) else literal(b) if ebcdic(b).strip() and "." not in ebcdic(b).rstrip() else f"X'{b.hex().upper()}'")
                    k += 2 + n
                units.append(" ".join([(UNLOCATED if verb == 2 else ALLOCATED if verb == 1 else {}).get(key, f"key {key:04X}"), *values]))
            if not self.fixed(entry, 4):
                units[-1] += " (left out if the program clears its address)"
            if last:
                break
        if len(units) == bounds.LIST:
            bounds.lack(LONG_LIST)
        return VERBS[verb] + (" with " + ", ".join(units) if units else "")

    def says(self, value: Said, r: int | None = None) -> str:
        return value if isinstance(value, str) else self.pointer(value, r)

    def text(self, a: int, n: int) -> str:
        """Characters; what the program puts in stands in braces."""
        out, k = "", 0
        while k < n:
            if self.fixed(a + k, 1):
                out, k = out + ebcdic(self.m.text[a + k:a + k + 1]), k + 1
                continue
            start = k
            while k < n and not self.fixed(a + k, 1):
                k += 1
            out += f"{{{self.name(a + start)}, {k - start}}}"
        return f"'{out.rstrip()}'"

    def program(self, value: Said) -> str:
        """The name of eight characters at an address."""
        if value and value[0] == "at" and not isinstance(value, str):
            return self.text(value[1], 8) if self.fixed(value[1], 8) else "the program named at " + self.name(value[1])
        return "the program named at " + self.says(value) if value else "a program named at run time"

    def file(self, value: Said, r: int | None = None) -> str:
        if value and value[0] == "at" and not isinstance(value, str) and value[1] in self.t.dcbs:
            name, self.at_first = self.t.dcb(value[1]).split(" (")[0], True
            return name if [self.t.dcb(d).split(" (")[0] for d in self.t.dcbs].count(name) < 2 else f"{name} at {value[1] - self.s.at:04X}"
        return "the DCB at " + self.says(value, r) if value or r is not None else "a DCB set at run time"

    def service(self, i: instructions.Instruction, regs: flow.Registers) -> str:
        """A supervisor call with its parameters, as far as they can be seen."""
        said = self.asked(i, regs)
        return said + (" (at first)" if self.at_first else "")

    def asked(self, i: instructions.Instruction, regs: flow.Registers) -> str:
        n, at = i.operands[0][1], i.at
        self.at_first = any(v and v[0] == "was" for v in (regs[0], regs[1], regs[15]))
        r0, r1, r15 = (("is", v[1]) if v and v[0] == "was" else v for v in (regs[0], regs[1], regs[15]))
        name = SERVICES.get(n, f"SVC {n}")
        a = r1[1] if r1 and r1[0] == "at" else None
        number = r1[1] if r1 and r1[0] == "is" else None

        def length(v: flow.Value, r: int) -> str:
            return str(v[1] & 0xFFFFFF) if v and v[0] == "is" else self.pointer(v, r)

        def named(v: Said, n: int) -> str:
            return self.text(v[1], n) if isinstance(v, tuple) and v[0] == "at" and n and self.fixed(v[1], n) else "at " + self.says(v)

        if n == 1:
            return f"WAIT for the ECB at {self.pointer(r1, 1)}" if r1 and r1[0] == "at" else "WAIT: R1 = the ECB, or the complement of a list of them"
        if n == 2:
            return f"POST the ECB at {self.pointer(r1, 1)}, code {self.pointer(r0, 0)}"
        if n in (4, 5) and a is not None:
            want, to = self.cell(a, at), self.cell(a + 4, at)
            number = self.constant(a + 9, 1)
            return f"{name} length {self.says(want)}, its address in {self.says(to)}, subpool {"set at run time" if number is None else number}; R15 = return code"
        if n in (6, 7, 42):
            if r15 and r15[0] == "at":
                return f"{name} {self.program(self.cell(r15[1], at))}, parameters {self.arguments(regs, at) or "at " + self.pointer(r1, 1)}"
            return f"{name} of a program named at run time, parameters at {self.pointer(r1, 1)}"
        if n in (8, 9):
            return f"{name} {(self.program(r0) if r0 and r0[0] == "at" else "the program named at R0")}" + ("; R0 = its entry" if n == 8 else "")
        if n == 10:
            last = next((j for j in (self.f.code.get(at - k) for k in range(2, 14, 2)) if j and j.operands and j.operands[0] == ("r", 1) and ("w" in j.facts or j.name in flow.LINKS)), None)
            get = number is not None and number < 0 or a is not None and any(j.name == "BAL" and j.end == a and j.operands[0][1] == 1 for j in (self.f.code.get(a - 4),) if j)  # BAL leaves a one in the first bit
            free = number is not None and number >= 0 or not get and (r1 is not None or last is not None and last.name in ("LA", "LR") and at - last.end <= 8)
            pool = f" subpool {r0[1] >> 24 & 255}," if r0 and r0[0] == "is" and r0[1] >> 24 & 255 else ""
            long = "length " + length(r0, 0)
            return f"GETMAIN{pool} {long}; R1 = its address" if get else f"FREEMAIN{pool} {long}, address {self.pointer(r1, 1)}{(" (GETMAIN if R1 is negative)" if r1 is None and last and last.name == "LR" else "")}" if free else "GETMAIN or FREEMAIN (R1 decides), length and subpool in R0" + (" = " + length(r0, 0) if r0 else "")
        if n == 120 and r15 and r15[0] == "is":
            pool = f" subpool {r15[1] >> 8 & 255}," if r15[1] >> 8 & 255 else ""
            return (f"FREEMAIN{pool} length {length(r0, 0)}, address {self.pointer(r1, 1)}" if r15[1] & 1 else f"GETMAIN{pool} length {length(r0, 0)}; R1 = its address") + ("" if r15[1] & 2 else ", conditional; R15 = return code")
        if n == 11:
            if number is None:
                return "TIME; the unit is in R1"
            k = number & 7
            return f"TIME {(UNITS[k] if k < 5 else f"unit {k}")}{(", GMT" if number & 128 else "")}; R0 = the time, R1 = the date" if k < 3 else f"TIME {(UNITS[k] if k < 5 else f"unit {k}")} into {self.pointer(r0, 0)}"
        if n == 13:
            self.at_first = number is not None and regs[1] != r1
            if number is None:
                return "ABEND, code in R1"
            system, user = number >> 12 & 0xFFF, number & 0xFFF
            return "ABEND " + (f"S{system:03X}" if system else f"U{user:04d}") + (" with a dump" if number >> 31 & 1 else "") + (" of the whole step" if number >> 30 & 1 else "")
        if n == 14:
            if number == 0:
                return "SPIE: cancel the exit"
            e = self.cell(a, at, 3) if a is not None else None
            kinds = self.constant(a + 4, 2) if a is not None else None
            return f"SPIE: program checks{(" " + ", ".join(str(k) for k in range(1, 16) if kinds >> 15 - k & 1) if kinds else "")} go to {self.says(e)}"
        if n == 18:
            negative = self.complement(at, 1)
            return f"FIND the member named at {self.member(r0, 0)} in {(self.file(negative, None) if negative else "the DCB in R1")}; R15 = return code" if negative is not None else f"BLDL with the list at {self.member(r0, 0, 4)}, {("the program libraries" if number == 0 else self.file(r1, 1))}; R15 = return code"
        if n in (19, 20, 22, 23, 64):
            step, first = (4, a) if a is not None else (8, r0[1]) if number == 0 and r0 and r0[0] == "at" else (4, None)
            if first is None:
                return f"{name} with the list at R1"
            files: list[str] = []
            while len(files) < bounds.most(16, bounds.LIST) and 0 <= first <= len(self.m.text) - step:
                option = self.m.text[first]
                files.append(self.file(self.cell(first + step - 4, at, 3)) + (" for " + OPENED.get(option & 15, f"option {option & 15}") if n in (19, 22) else "") + ("" if self.fixed(first, 1) else " (as the list is at first)"))
                if option & 0x80:
                    break
                first += step
            if len(files) == bounds.LIST:
                bounds.lack(LONG_LIST)
            return f"{("RDJFCB" if n == 64 else name)} {", ".join(files)}"
        if n == 21:
            return f"STOW the entry at {(self.pointer(r0, 0) if r0 else "R0 (or its complement: delete)")} in {(self.file(r1, None) if r1 else "the DCB at R1 (or its complement: replace)")}; R15 = return code"
        if n == 24:
            return f"DEVTYPE of the DD named at {self.member(r1, 1)} into {self.pointer(r0, 0)}; R15 = return code"
        if n in (26, 27, 29, 30) and a is not None:
            asked_for = self.constant(a, 1)
            verb = {(26, 0x44): "LOCATE", (27, 0xC1): "OBTAIN by name", (27, 0xC0): "OBTAIN by track"}.get((n, asked_for or 0), name)
            words = [self.cell(a + k, at) for k in (4, 8, 12)]
            return f"{verb}: data set {named(words[0], 44)}{(", volume " + named(words[1], 6) if n == 27 else ", new name " + named(words[1], 44) if n == 30 else "")}, into {self.says(words[2])}; R15 = return code"
        if n in (34, 35, 36) and a is not None:
            text = a + 8 if n == 35 and self.m.text[a] else a
            size = self.constant(text, 2)
            said = self.text(text + 4, size - 4) if size and 4 < size < 260 else f"a text made at run time at {self.name(text)}"
            if text != a:
                return f"WTOR {said}, reply of {self.m.text[a]} bytes into {self.says(self.cell(a, at, 3))}, ECB {self.says(self.cell(a + 4, at))}"
            return f"{("operator command" if n == 34 and r0 == ("is", 0) else "WTO" if n == 35 and self.fixed(a, 1) else name)} {said}"
        if n == 40 and a is not None:
            return f"EXTRACT into {self.says(self.cell(a, at))}, fields X'{(f"{x:02X}" if (x := self.constant(a + 8, 1)) is not None else "?")}'"
        if n == 47:
            if r0 and r0[0] == "is":
                k = r0[1] >> 24 & 255
                what = ("TUINTVL", "BINTVL", "MICVL", "DINTVL", "?", "?", "GMT", "TOD")[k >> 4 & 7]
                v = self.cell(a, at) if a is not None else None
                return f"STIMER {("TASK", "WAIT", "TASK", "REAL")[k & 3]}, {what} {(f"{v[1]} (hundredths of a second)" if what == "BINTVL" and isinstance(v, tuple) and v[0] == "is" else "at " + self.pointer(r1, 1))}"
            return f"STIMER: exit and kind in R0, interval at {self.pointer(r1, 1)}"
        if n in (48, 56) and a is not None:
            out: list[str] = []
            while len(out) < bounds.most(8, bounds.LIST) and a + 12 <= len(self.m.text):
                end, long, flags = self.m.text[a], self.m.text[a + 1], self.m.text[a + 2]
                major, minor = self.cell(a + 4, at), self.cell(a + 8, at)
                how = (" shared" if flags & 0x80 and n == 56 else "") + (" SYSTEMS" if flags & 0x48 == 0x48 else " SYSTEM" if flags & 0x40 else " STEP") if self.fixed(a, 3) else ", scope set at run time"
                out.append(f"{named(major, 8)} {named(minor, long)}{how}")
                if end:
                    break
                a += 12
            if len(out) == bounds.LIST:
                bounds.lack(LONG_LIST)
            return f"{name} {", ".join(out)}"
        if n == 60:
            if number == 0:
                return "ESTAE: cancel the exit"
            return f"ESTAE: abends go to {self.says(self.cell(a, at, 3) if a is not None else None)}; R15 = return code"
        if n == 83 and a is not None:
            record = self.constant(a + 5, 1)
            return f"SMFWTM: write the SMF record at {self.pointer(r1, 1)}{(f", type {record}" if record else "")}"
        if n == 93:
            flags, there = self.front(at, 1)
            if flags is not None:
                size = r0[1] & 0xFFFF if r0 and r0[0] == "is" else None
                front = "TGET" if flags & 0x80 else "TPUT"
                kind = ("EDIT", "ASIS", "CONTROL", "FULLSCR")[flags & 3] + (", NOWAIT" if flags & 0x10 else "") + (", HOLD" if flags & 8 and front == "TPUT" else "")
                if front == "TPUT" and size and size < 400 and there and there[0] == "at" and self.fixed(there[1], size):
                    return f"TPUT {literal(self.m.text[there[1]:there[1] + size])}, {kind}"
                return f"{front} {("from" if front == "TPUT" else "into")} {(self.pointer(there, 1) if there else "the address in R1")}, length {(size if size is not None else "in R0")}, {kind}"
            size = r0[1] & 0xFFFF if r0 and r0[0] == "is" else None
            shown = "in R0" if size is None else str(size)
            if r1 and r1[0] == "is" or r1 is None:
                return f"TGET or TPUT (first bit of R1: TGET), length {shown}, buffer and options in R1"
            text_known = r1[0] == "at" and size and size < 200 and self.fixed(r1[1], size)
            return f"TPUT {self.text(r1[1], size) if text_known and size else "from " + self.pointer(r1, 1)}, length {shown}"
        if n == 107 and number is not None and 0 <= number < 256:
            return "MODESET" + ("" if not number & 0x30 else " KEY=ZERO" if number & 0x30 == 0x30 else " KEY=NZERO") + ("" if not number & 12 else " MODE=SUP" if number & 12 == 12 else " MODE=PROB")
        if n == 99 and a is not None and (asked := self.allocation(a, at)):
            return f"{name}: {asked}; R15 = return code"
        given = [f"R{r} = {self.pointer(v)}" for r, v in ((0, r0), (1, r1)) if v and v[0] in ("at", "is", "ext")] if n not in (3, 95) else []
        return name + (": " + ", ".join(given) if given else "")

    def front(self, at: int, r: int) -> tuple[int | None, flow.Value]:
        """The byte that was put in front of an address before a supervisor call, and the address."""
        back = sorted((a for a in self.f.code if at - 20 <= a < at), reverse=True)
        for a in back:
            i = self.f.code[a]
            if i.name == "ICM" and i.operands[0][1] == r and i.operands[1][1] == 8 and (where := flow.address(self.f.regs[a], i.operands[2][1]))[0] and where[0][0] == "at" and not where[1]:
                return self.constant(where[0][1], 1), self.f.regs[a][r]
            if flow.jumps_away(i) or i.operands and i.operands[0] == ("r", r) and "w" in i.facts.lower() or i.name in flow.LINKS or i.name in ("SVC", "LM") or a in self.f.targets:
                break
        return None, None

    def member(self, value: flow.Value, r: int, more: int = 0) -> str:
        return self.pointer(value, r) + (f" (there at first: {self.text(value[1] + more, 8)})" if value and value[0] == "at" and self.fixed(value[1] + more, 8) and self.m.text[value[1] + more] > 0x40 else "")

    def complement(self, at: int, r: int) -> Said:
        """The register whose complement was put into r in front of the supervisor call: its value, or None if there is none."""
        for back in (2, 4, 6):
            i = self.f.code.get(at - back)
            if i and i.name in ("LCR", "LNR") and i.operands[0][1] == r:
                return self.f.regs[i.at][i.operands[1][1]] or f"what R{i.operands[1][1]} held"
        return None

    def arguments(self, regs: flow.Registers, at: int) -> str:
        """The list of addresses that register 1 points to."""
        r1, out = regs[1], []
        if not r1 or r1[0] != "at":
            return ""
        for k in range(bounds.most(12, bounds.LIST)):
            a = r1[1] + 4 * k
            v = self.cell(a, at, 3) if 0 <= a <= len(self.m.text) - 4 else None
            if v is None or v[0] == "is" and not isinstance(v, str) or a in self.f.code:
                break
            out.append(self.says(v))
            if self.m.text[a] & 0x80:
                break
        if len(out) == bounds.LIST:
            bounds.lack(LONG_LIST)
        return f"({", ".join(out)})" if out else ""

    def call(self, i: instructions.Instruction, regs: flow.Registers) -> str:
        value, f = self.f.calls.get(i.at), self.f
        if value and value[0] == "from" and not isinstance(value[1], tuple) and (d := next((d for d in self.t.dcbs if value[1] in (d + 48, d + 49, d + 52, d + 53, d + 84, d + 85)), None)) is not None:
            what, rest = self.file(("at", d)), self.t.dcb(d).partition(" (")[2]
            verb = "CHECK" if value[1] - d in (52, 53) else "NOTE or POINT" if value[1] - d > 80 else " or ".join(x for x in re.split(", ", rest.split(" RECFM")[0].split(" LRECL")[0].split(" BLKSIZE")[0].rstrip(")")))
            end = self.t.word(d + 32)
            area = ", R0 = " + self.pointer(regs[0], 0) if verb in ("GET", "PUT", "GET or PUT") else ", DECB " + self.pointer(regs[1], 1)
            return f"{verb} {what} (at first){area}{(", at the end of the file: goto " + self.t.label(end, self.s, f) if end and end > 1 and verb not in ("PUT", "WRITE", "NOTE or POINT") else "")}"
        if value is None or value[0] in ("from", "is", "was"):
            k, v = i.operands[-1]
            r = v if k == "r" else v.base
            before = next((j for j in (f.code.get(i.at - n) for n in (4, 6, 8)) if j and j.name in ("L", "LA", "ICM") and j.operands[0][1] == r), None)
            where = f" (it stands at {self.place(f.regs[before.at], before.operands[-1][1], 4)[0]})" if before and before.name == "L" else ""
            if before and before.name == "L" and (a := before.operands[-1][1]).base and not a.indexed and a.displacement in (48, 52) and i.operands[0][1] == 14:
                where = where[:-1] + (": GET, PUT, READ or WRITE if R%d leads to a DCB)" if a.displacement == 48 else ": CHECK if R%d leads to a DCB)") % a.base
            return f"call the address in {(f"R{r}" if k == "r" else self.place(regs, v, 0)[0])}{where}{self.arguments(regs, i.at) and " with " + self.arguments(regs, i.at) or (", R1 = " + self.pointer(regs[1]) if regs[1] and regs[1][0] in ("at", "is", "was") else "")}"
        if value[0] == "of":
            return f"call one of the routines in the table at {self.name(value[1])}"
        name = self.t.label(value[1], self.s, f) if value[0] == "at" else value[1] + (f"+{value[2]:X}" if value[0] == "ext" and value[2] else "") if value[0] == "ext" else f"address {value[1]:X}"
        inside = value[0] == "at" and self.m.section_at(value[1]) is self.s
        more = sorted(x for x in f.comes.get(i.at, ()) if x != i.end)
        out = "call " + name + ("" if inside and i.operands[0][1] not in (14,) else self.arguments(regs, i.at))
        if more:
            out += f"; it comes back {("here or " if i.end in f.comes[i.at] else "")}at {" or ".join(self.t.label(x, self.s, f) for x in more)}"
        return out

    # --- the section
    def items(self) -> list[Item]:
        out: list[Item] = []
        f, passed = self.f, -1
        for at in self.order:
            if at < passed or at in self.executed and (passed != at or out and not out[-1].falls) and not (f.targets.get(at, set()) - {a for a in f.targets.get(at, ()) if f.code[a].name in ("EX", "EXRL")}):
                continue
            i, regs = f.code[at], f.regs[at]
            x = Item(at, i.end, at in f.sure)
            passed = i.end
            self.one(x, i, regs)
            changed = sorted({w for a in range(at, i.end) for w in self.writers.get(a, ())})
            if changed and not (x.cond is not None and "switch" in x.cond + x.against):
                x.text = [(f"! changed at {", ".join(f"{w - self.s.at:04X}" for w in changed[:bounds.most(4)])}: ") + (x.text[0] if x.text else self.t.line(f, at, ""))] + x.text[1:]
            out.append(x)
        return out

    def one(self, x: Item, i: instructions.Instruction, regs: flow.Registers) -> None:
        f, name = self.f, i.name
        k, v = i.operands[-1] if i.operands else ("", 0)
        if name == "BSM" and i.operands[0][1] == 0 and v:
            x.cond, x.falls = "", False
            self.goes(x, i, regs, k, v)
            return
        if name in flow.MOVES or "b" in i.facts and name != "BSM" and name in SAYS:
            mask = mask_of(i) if name in flow.MOVES else 0
            if name in flow.MOVES:
                if self.writers.get(i.at + 1) and mask in (0, 15) and name in ("BC", "BRC"):
                    x.cond, x.against = (f"the switch at {i.at + 1 - self.s.at:04X} is {w} (it is {("on" if mask else "off")} at first, set at {", ".join(f"{a - self.s.at:04X}" for a in self.writers[i.at + 1][:bounds.most(4)])})" for w in ("on", "off"))
                elif mask == 0 or k == "r" and v == 0:
                    return
                elif mask == 15:
                    x.cond, x.falls = "", False
                else:
                    x.cond, x.against = self.test(i.at, mask), self.test(i.at, 15 - mask)
            else:
                kind = SAYS[name][1][1:].split(" ")
                terms = self.terms(i, regs, None) or {}
                if kind[0] == "count" and kind[1] in "RG":
                    r = kind[1] + "1"
                    x.text = [f"{terms[r]} = {terms[r]} - 1"]
                    if k == "r" and v == 0:
                        return
                    x.cond, x.against = terms[r] + " != 0", terms[r] + " = 0"
                elif kind[0] == "index" and kind[1] == "R":
                    a, b = i.operands[0][1], i.operands[1][1]
                    x.text = [f"R{a} = R{a} + R{b}"]
                    limit = f"R{b | 1}" + (" before the addition" if b | 1 == a else "")
                    x.cond, x.against = f"R{a} {kind[2]} {limit}", f"R{a} {("<=" if kind[2] == ">" else ">")} {limit}"
                elif kind[0] == "cj":
                    a, b = SAYS[name][2][4:].split(" ? ")
                    a, b, mask = self.fill(a, i, regs, terms, None), self.fill(b, i, regs, terms, None), i.operands[2][1]
                    x.cond, x.against = self.compared(a, b, mask) or "", self.compared(a, b, 14 - (mask & 14)) or ""
                    x.falls = bool(x.cond)
                else:
                    x.text = [self.t.line(f, i.at, "")]
                    x.cond, x.against = "it branches", "it does not"
            self.goes(x, i, regs, k, v)
            return
        if name in flow.LINKS:
            link = f"R{i.operands[0][1]}"
            if k == "r" and v == 0:
                x.text = [f"{link} = &{self.t.label(i.end, self.s, f)}"]
            elif self.skips(i.at, i) and (to := self.target(i, regs)) is not None:
                x.text = [f"{link} = {self.shown(("at", i.end))}"]
                x.cond, x.to, x.falls = "", to, False
            else:
                x.text = [self.call(i, regs)]
                x.falls = i.at not in f.comes or i.end in f.comes[i.at]
            return
        if name == "SVC":
            x.text, x.falls = [self.service(i, regs)], not flow.jumps_away(i)
            return
        if name == "PC":
            x.text = [self.t.linked(f, i)]
            return
        if name in ("EX", "EXRL"):
            j = self.ran(i, regs)
            said = self.statement(j, regs, i.operands[0][1]) if j and i.operands[0][1] else self.statement(j, regs) if j else None
            if j and j.name in ("CLC", "CLI", "TM", "TRT", "ED") and said is not None:
                x.text = [said] if said else []
                if not said and i.at not in self.tested:
                    x.text = [self.t.line(f, i.at, "")]
            else:
                x.text = [said] if said else [f"execute with second byte or R{i.operands[0][1]}: {self.t.line(f, j.at, "")}" if j else self.t.line(f, i.at, "")]
            return
        if name in SAYS and SAYS[name][1].startswith("!if") and (operands := self.terms(i, regs, None)):
            cond = self.test(i.at, i.operands[2][1])
            left, right = SAYS[name][1][4:].split(" = ")
            x.text = [f"if {cond}: {self.fill(left, i, regs, operands, None, False)} = {self.fill(right, i, regs, operands, None)}"]
            return
        said = self.statement(i, regs)
        if said is None:
            x.text = [self.t.line(f, i.at, "")]
        elif said:
            x.text = [said]
        elif i.name not in ("LR", "NR", "OR") and i.at not in self.tested:
            x.text = [self.t.line(f, i.at, "") + "   (sets only the condition code)"]
        x.falls = not flow.jumps_away(i)

    @functools.cached_property
    def tested(self) -> set[int]:
        """The instructions whose condition code some branch asks for, and says so in words."""
        return {b for at, i in self.f.code.items() if (i.name in flow.MOVES and mask_of(i) not in (0, 15) or SAYS.get(i.name, ("", "", ""))[1].startswith("!if")) for b in self.setters.get(at, ()) if len(self.setters[at]) == 1 and b >= 0}

    def goes(self, x: Item, i: instructions.Instruction, regs: flow.Registers, k: str, v: Any) -> None:
        """Where a branch goes."""
        f, to = self.f, self.target(i, regs)
        leads = f.leads.get(i.at, ())
        if f.returns(i):
            x.act = "return"
        elif i.at in f.back and k != "j" and (k == "r" or v.base or v.indexed):
            x.act = f"return by R{v}" if k == "r" else "return by " + self.place([None] * 16, v, 0)[0]
        elif to is not None:
            if to in f.code:
                x.to = to
            else:
                x.act = "goto " + self.t.label(to, self.s, f)
            if i.at in f.calls:
                x.act, x.to = f"call {self.t.label(to, self.s, f)}{self.arguments(regs, i.at)}" + f"; it comes back at {self.pointer(regs[14])[1:]}", None
        elif k == "r":
            where = regs[v]
            if (v, 14) in f.callers.get(i.at, ()):
                x.act = "return" + ("" if v == 14 else f" by R{v}") + (f", R15 = {regs[15][1]}" if regs[15] and regs[15][0] == "is" else "")
            elif where and where[0] == "of":
                x.act = f"goto by the table at {self.name(where[1])}: {", ".join(f"+{4 * n:X} {self.t.label(a, self.s, f)}" for n, a in enumerate(self.points(where[1])[:bounds.most(40)]))}"
            elif where and where[0] == "ext":
                x.act = f"goto {self.pointer(where)[1:]}"
            elif where and where[0] == "from":
                x.act = "goto the address kept in " + (self.t.label(where[1], self.s, f) if isinstance(where[1], int) else f"{where[1][0]}+{where[1][1]:X}")
            else:
                x.act = f"goto the address in R{v}"
        elif leads:
            where = flow.address(regs, v)
            x.act = f"goto into the branches at {self.t.label(min(leads), self.s, f)}, by R{where[1]}"
        else:
            x.act = "goto " + self.place(regs, v, 0)[0]

    def lines(self) -> list[tuple[int, str]]:
        """(offset, line) for the whole section."""
        items, f = self.items(), self.f
        index = {x.at: n for n, x in enumerate(items)}
        sources: dict[int, set[int]] = {}  # number of an item: the items that jump there; -1 for a way from outside
        for n, x in enumerate(items):
            if x.to is not None:
                if x.to in index:
                    sources.setdefault(index[x.to], set()).add(n)
                else:
                    x.act, x.to = "goto " + self.t.label(x.to, self.s, f), None
        for a in set(self.t.entries) & set(index):
            sources.setdefault(index[a], set()).add(-1)
        for a, ways in f.targets.items():
            if a in index and any(b not in index or items[index[b]].to != a and f.code[b].name not in ("EX", "EXRL") for b in ways):
                sources.setdefault(index[a], set()).add(-1)
        for at, places in f.comes.items():
            for a in places:
                if a in index and a != f.code[at].end:
                    sources.setdefault(index[a], set()).add(-1)
        for n, x in enumerate(items):  # reached without a jump that is seen here
            if n and not (items[n - 1].falls and items[n - 1].end == x.at) and n not in sources and not (items[n - 1].to is not None and items[n - 1].cond == ""):
                sources.setdefault(n, set()).add(-1)
        out: list[tuple[Item, int, str]] = []
        labels: set[int] = set()

        def closed(a: int, b: int, head: bool = False) -> bool:
            """Whether nothing outside of the items a to b-1 jumps between them; head: the first may be jumped to."""
            return all(a <= source < b for n in range(a + head, b) if n in sources for source in sources[n])

        def jump(x: Item, cond: str, loops: Loops) -> str:
            pre = f"if {cond}: " if cond else ""
            if x.to is None:
                return pre + x.act
            n = index[x.to]
            if loops and n == loops[-1][0]:
                return pre + "again"
            if loops and n == loops[-1][1]:
                return pre + "leave the loop"
            labels.add(x.to)
            return pre + f"goto L{x.to - self.s.at:04X}"

        def emit(a: int, b: int, depth: int, loops: Loops, inside: bool = False) -> None:
            n = a
            while n < b:
                x = items[n]
                ends = [k for k in sources.get(n, ()) if n <= k < b] if not (inside and n == a) else []
                if ends and depth < 24 and closed(n, max(ends) + 1, True):
                    e = max(ends) + 1
                    out.append((x, depth, "loop:"))
                    emit(n, e, depth + 1, (*loops, (n, e)), True)
                    n = e
                    continue
                for t in x.text:
                    out.append((x, depth, t))
                if x.cond is None:
                    n += 1
                    continue
                to = index[x.to] if x.to is not None else -1
                if x.cond == "" and to == n + 1:
                    n += 1
                    continue
                if x.cond and n + 1 < to <= b and depth < 24 and closed(n + 1, to) and not (to == n + 2 and items[n + 1].cond == "" and items[n + 1].to is None and not items[n + 1].text):
                    last, stop = items[to - 1], to
                    other = index[last.to] if last.cond == "" and last.to is not None else -1
                    out.append((x, depth, f"if {x.against}:"))
                    if other > to and other <= b and all(n <= source < to for source in sources.get(to, ())) and closed(to + 1, other) and to - 1 > n + 1 and not last.text:
                        emit(n + 1, to - 1, depth + 1, loops)
                        out.append((last, depth, "else:"))
                        emit(to, other, depth + 1, loops)
                        stop = other
                    else:
                        emit(n + 1, to, depth + 1, loops)
                    n = stop
                    continue
                if x.cond and to == n + 1:
                    n += 1
                    continue
                if x.cond and x.to is not None and to == n + 2 and to <= b and closed(n + 1, to) and depth < 24 and items[n + 1].cond == "" and not items[n + 1].text:
                    out.append((x, depth, jump(items[n + 1], x.against, loops)))
                    n = to
                    continue
                out.append((x, depth, jump(x, x.cond, loops)))
                n += 1

        emit(0, len(items), 0, ())
        lines: list[tuple[int, str | tuple[Item, int, str]]] = []
        seen: set[int] = set()
        before: Item | None = None
        for x, depth, text in out:
            at = x.at
            if at not in seen:
                if name := self.t.entries.get(at):
                    lines.append((at - self.s.at, f"{name}: (an entry)"))
                if at in f.routines:
                    lines.append((at - self.s.at, self.heading(at)))
                    labels.add(at)
                if before is not None and before.falls and before.end != at and before.end not in f.code and before.cond is None and x is not before:
                    lines.append((before.end - self.s.at, f"    the way goes on into data at {before.end - self.s.at:04X}"))
            seen.add(at)
            lines.append((at - self.s.at, (x, depth, text)))
            before = x
        places = {y for x in items for y in f.comes.get(x.at, ()) if y != x.end}
        done: set[int] = set()
        result: list[tuple[int, str]] = []
        for at, line in lines:
            if isinstance(line, tuple):
                x, depth, text = line
                mark = "L" if (x.at in labels or x.at in places) and x.at not in done else " "
                done.add(x.at)
                line = (f"{(" " if x.sure else "?")}{mark}{x.at - self.s.at:04X} {"  " * depth}{text}")[:bounds.most(240)]
            result.append((at, line))
        for at in sorted((labels | places) - done):  # a label whose instruction has no line of its own
            n = next((n for n, (a, _) in enumerate(result) if a >= at - self.s.at), len(result))
            result.insert(n, (at - self.s.at, f" L{at - self.s.at:04X}"))
        return result

    def heading(self, at: int) -> str:
        ways = self.f.routines[at]
        links = "R" + ", R".join(str(r) for r in sorted(ways))
        callers = sorted(a - self.s.at for a, v in self.f.calls.items() if v == ("at", at))
        most = bounds.most(6)
        ends = [w for w in ways.values() if w]
        text = f"routine L{at - self.s.at:04X}, return address in {links}, called at {", ".join(f"{a:04X}" for a in callers[:most])}{(f" and {len(callers) - most} more" if len(callers) > most else "")}"
        if len(ends) == len(ways):
            back = sorted({o for w in ends for o in w[0]})
            changed = sorted({r for w in ends for r in w[1] if r != 14 or r not in ways})
            text += "; it comes back " + (("at +" + " or +".join(f"{b:X}" if b >= 0 else "?" for b in back)) if back not in ([], [0]) else "behind the call" if back else "nowhere") + ("; new in " + ", ".join(f"R{r}" for r in changed) if changed else "; it keeps all registers")
        else:
            text += "; where it ends is not known"
        return text + ":"

    def fields(self, shown: str) -> list[str]:
        """The places that the text names and that the program writes, or that are too long for a line: what they hold at first."""
        out = []
        for a in sorted(self.named):
            label = self.t.label(a, self.s, self.f)
            if a in self.t.dcbs or a in self.f.code or a in self.told and not self.writers.get(a) or not re.search(f"\\b{re.escape(label)}\\b", shown) or not self.s.at <= a < self.s.at + self.s.length:
                continue
            n = self.named[a] or max([n for _, n, _ in self.f.uses.get(a, ())] or [0]) or 16
            if not self.writers.get(a) and re.search(rf"\({re.escape(label)}(, [^()]*)?\) \(at first ", shown):
                continue  # it stands there with its value
            follows = next((b for b in range(a + 1, a + n) if b in self.f.code), a + n)
            value = self.value(a, 4, "word") if n == 4 else literal(self.m.text[a:min(a + n, follows)])
            by = [f"{w - self.s.at:04X}" for w in sorted(set(self.writers.get(a, ())))[:bounds.most(5)]]
            out.append(f" {label} {n}: {value or literal(self.m.text[a:a + n])}{("; set at " + ", ".join(by) if by else "")}")
        return out


    def texts(self, shown: str) -> list[str]:
        """Readable constants that stand nowhere above, for example those that only a table leads to."""
        code = bytearray(self.s.length + 1)
        for a, i in self.f.code.items():
            code[a - self.s.at:i.end - self.s.at] = b"\1" * (i.end - a)
        for at, length in [(r.at, r.length) for r in self.t.cells.values()] + [(at, PROLOG) for at in self.m.prologs] + [(at - PROLOG, PROLOG) for at in self.m.functions]:
            if self.s.holds(at):
                code[at - self.s.at:at - self.s.at + length] = b"\1" * length
        t = "".join("\0" if c else x for x, c in zip(ebcdic(self.m.text[self.s.at:self.s.at + self.s.length]), code, strict=False))
        words = (self.t.word(r.at + r.length - 4) for r in self.m.constants if r.length >= 3)
        cuts = sorted({a for a in self.marks - set(self.f.uses) - set(self.t.cells) | {a for a in words if a is not None} if a not in self.f.code and a not in self.t.dcbs})
        out = []
        for x in re.finditer(r"[A-Za-z0-9$#@&*()'/+=:;,<>%?!\"-][^\0]{3,}", t):
            run = [x.start()] + [a - self.s.at for a in cuts if x.start() < a - self.s.at < x.end()] + [x.end()]
            for a, b in itertools.pairwise(run):
                for piece in re.finditer(r"[^ .](?:[^ .]|[ .](?![ .]{3}))*", t[a:b]):
                    said = piece[0].rstrip(" .")
                    same, most = bounds.most(12), bounds.most(100)  # characters by which one that stands above is known, and that are shown
                    if len(re.findall("[A-Za-z0-9]", said)) >= max(3, len(said) // 2) and len(set(said)) > 2 and said[:same].replace("'", "''") not in shown and said[:same] not in shown:
                        out.append(f" {a + piece.start():04X} C'{said[:most].replace("'", "''") + ("..." if len(said) > most else "")}'")
        return out


def part(t: Text, s: Section, start: int, stop: int, head: str, most: int, room: int) -> tuple[str, bool]:
    """At most so many lines of a section from an offset to before another and so many characters, with what the places
    named in them hold; and whether the lines reach that end."""
    p = Statements(t, s)
    lines = [(at, line) for at, line in p.lines() if start <= at < stop]
    room -= len(head) + len(LEGEND)
    left, n = room * 2 // 3, 0  # the rest is for the fields and the other texts
    while n < min(len(lines), most) and (left := left - len(lines[n][1]) - 1) >= 0:
        n += 1
    out = [line for _, line in lines[:n]]
    whole = n == len(lines)
    if not whole:
        head += f"\nLines from {start:X} to before {lines[n][0]:X} of {s.length:X}; ask for the part from offset {lines[n][0]:X} for the next ones."
    elif stop < s.length:
        head += f"\nLines from {start:X} to before {stop:X} of {s.length:X}, all that were asked for."
    room -= sum(len(line) + 1 for line in out) + (0 if whole else GOES_ON_ROOM)
    said = "\n".join(out)
    for title, more in (("Fields: name, length, what stands there at first:", p.fields(said)),
                        ("Other texts in the section, by offset:", p.texts(said) if whole and stop == s.length else [])):
        room -= len(title) + REST_ROOM
        fits = next((k for k, used in enumerate(itertools.accumulate(len(one) + 1 for one in more)) if used > room), len(more))
        if fits:
            out += [title, *more[:fits]] + ([f" ... and {len(more) - fits} more"] if fits < len(more) else [])
            room -= sum(len(one) + 1 for one in more[:fits])
    return "\n".join([head, LEGEND, *out]), whole
