# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Which bytes of a section are instructions, and what the registers hold there: found by following it from its entries.

A register's value is ("at", offset) for a place in the program, ("is", number), ("ext", name, offset) for a place outside,
("was", number) for a number that stands in a place at first and may be another one when it is loaded, ("from", offset
or (name, offset)) for what stood in a place that changes, ("of", offset) for one of a table of addresses, or None for unknown. Two ways into one
instruction that disagree make a value unknown, so what is said holds on every way that was seen. By convention, not by
proof: register 15 holds the entry's address, and a program that is called keeps registers 2 to 13."""
from __future__ import annotations

import functools
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from rosetta.program_reader import cobol, instructions
from rosetta.program_reader.load_module import Module, Section

type Value = tuple[Any, ...] | None
type Registers = list[Value]
type Routine = tuple[tuple[int, ...], dict[int, Value]]  # how many bytes behind the call it comes back, and the registers it changes
type Start = tuple[int, Registers, bool]  # where to go on, with which registers, and whether an entry leads there

FILE_BLOCK: Final = 88  # bytes of a data control block
COPIES = {"LR", "LGR", "LTR", "LTGR", "LGFR", "LLGTR", "LLGFR"}
WORDS = {"L", "LY", "LG", "LGF", "LLGF", "LLGT", "LT", "LTG", "LRL", "LGRL", "LGFRL", "LLGFRL"}
SUMS = {"A", "S", "AH", "SH", "AL", "SL", "AY", "SY"}
MANY = {"LM": 4, "LMY": 4, "LMH": 4, "LMG": 8, "STM": 4, "STMY": 4, "STMH": 4, "STMG": 8, "LAM": 4, "LAMY": 4, "STAM": 4, "STAMY": 4, "LCTL": 4, "LCTLG": 8, "STCTL": 4, "STCTG": 8, "VLM": 16, "VSTM": 16}  # bytes for each register from the first to the last
MASKED = {"ICM", "ICMY", "ICMH", "STCM", "STCMY", "STCMH", "CLM", "CLMY", "CLMH"}  # a byte for each bit of the mask
SUMMED = {"AR", "ALR", "AGR", "ALGR", "AGFR", "SR", "SLR", "SGR", "SLGR", "AHI", "AGHI", "AFI", "AGFI", "A", "AY", "AH", "AHY", "AL", "ALY", "AG", "AGF", "ALG", "S", "SY", "SH", "SHY", "SL", "SLY", "SG", "SGF", "SLG"}
NUMBERS = ("is", "was")
MOVES = {"BC", "BCR", "BRC", "BRCL"}  # branches with a mask
LINKS = {"BAL", "BALR", "BAS", "BASR", "BRAS", "BRASL", "BASSM"}
ENDS = {"PR", "LPSW", "LPSWE", "BSM"}
NO_RETURN = {3, 7, 13}  # EXIT, XCTL, ABEND
SYSTEM = {16: "CVT", 76: "CVT", 536: "TCB", 540: "TCB", 544: "ASCB", 548: "ASCB"}  # words of low storage that programs read, and the block each leads to
ROUTINE_DEPTH, ROUTINE_STEPS = 6, 4000  # how far a routine inside is followed for each call
ALL_STEPS = 100_000  # for all routines of a section; behind it a call counts as one that cannot be followed
BACK: Final = ("ext", "@back", 0)  # in a routine: the address behind the call
ORDINARY = frozenset("""A AH AHI AL ALR AP AR BAL BALR BAS BASR BASSM BAKR BC BCR BCT BCTR BRAS BRASL BRC BRCL BRCT BRXH BRXLE BSM BXH BXLE C CDS CH CHI CL CLC CLCL CLI CLM
CLR CP CR CS CVB CVD D DP DR ED EDMK EX EXRL IC ICM IPM L LA LARL LCR LH LHI LM LNR LPR LR LTR M MH MHI MP MR MVC MVCK MVCL MVI MVN MVO MVZ N NC NI NR O OC OI OR PACK PC PR
S SH SL SLA SLDA SLDL SLL SLR SP SPM SR SRA SRDA SRDL SRL SRP ST STC STCK STCM STH STM SVC TM TR TRT TS UNPK X XC XI XR ZAP LAY LG LGR STG LY STY SRST CLST MVST MVCLE LAM STAM LAE
SAC EAR SAR CPYA LGHI LGFR LLGT LLGTR LTGR AGHI AGR SGR LMG STMG LD LE STD STE ADR SDR MDR DDR AD SD MD DD LDR LTDR CDR CD AW SW HDR AE SE ME DE CE LER AER SER SQDR CRJ CIJ CGRJ
CGIJ CLRJ CLIJ LRL STRL LLC LLCR LLH LHY ICY TMLL TMLH TMHH TMHL NILL NILH NILF OILL OILH OILF IILF IILH IILL LGFI LLILF AFI AGFI CFI CLFI SLFI ALFI MSR MS MSFI MVHI MVHHI CHHSI CHSI
CLFHSI MVIY CLIY TMY NIY OIY RISBG LTG CG CGR CLG CLGR STHRL LOCR LOC SRLG SLLG SRAG RLL
IPK SPKA SSM STNSM STOSM LRA STAP ISKE SSKE IVSK EPAR ESAR IAC PT LCTL STCTL STFL SSAR""".split())  # noqa: SIM905
SELDOM = frozenset(  # a sign of data where nothing leads
    "MVCK MVN MVZ MVO DD DE AD AE SD SE MD ME CD CE AW SW CFI MSFI CLFI SLFI ALFI AGFI OILH OILF IILF NILF".split())  # noqa: SIM905


@dataclass(slots=True)
class Flow:
    section: Section
    code: dict[int, instructions.Instruction] = field(default_factory=dict)
    regs: dict[int, Registers] = field(default_factory=dict)  # before the instruction
    sure: set[int] = field(default_factory=set)  # reached from an entry; the rest of the code only looks like code
    targets: dict[int, set[int]] = field(default_factory=dict)  # place branched to: from where
    leads: dict[int, set[int]] = field(default_factory=dict)  # the same, from the branch
    uses: dict[int, list[tuple[int, int, bool]]] = field(default_factory=dict)  # place of data: (instruction, length, written)
    calls: dict[int, Value] = field(default_factory=dict)  # instruction that calls: value of the address
    outside: dict[tuple[str, int], list[tuple[int, int, bool]]] = field(default_factory=dict)  # like uses, for places outside
    copied: dict[tuple[str, int], list[tuple[int, int]]] = field(default_factory=dict)  # place outside: (place in the module it is filled from, length)
    kept: dict[tuple[str, int], set[Value]] = field(default_factory=dict)  # word outside: the values that the program puts there
    frames: list[cobol.Frame] = field(default_factory=list)  # COBOL programs in the section
    record: dict[Any, Value] = field(default_factory=dict)  # block of a file: the cell with the address of its record
    back: set[int] = field(default_factory=set)  # branches back to the caller of a routine inside
    comes: dict[int, set[int]] = field(default_factory=dict)  # call of a routine inside: where the program goes on behind it
    routines: dict[int, dict[int, Routine | None]] = field(default_factory=dict)  # routine inside: by the register with the return address, None if not followed to its end
    open: bytes = b""  # for each byte of the section: whether it may change while the program runs (`_Follower.opened`)
    callers: dict[int, frozenset[tuple[int, int]]] = field(default_factory=dict)  # before the instruction: (register, 13 or 14) where a register still holds what the caller gave in that one

    def lasts(self, at: int, length: int) -> bool:
        """Whether nothing can change these bytes of the program, as far as its instructions are known."""
        at -= self.section.at
        return at >= 0 and at + length <= len(self.open) and not any(self.open[at:at + length])


def shifted(value: Value, n: int) -> Value:
    return None if value is None or value[0] in ("from", "of") else (*value[:-1], value[-1] + n)


def added(a: Value, b: Value, sign: int = 1) -> Value:
    """A value and a number. An address that a first value leads to is followed; a number made with one is no more certain than it."""
    if a is None or b is None or b[0] not in NUMBERS:
        return None
    out = shifted(a, sign * b[1])
    return ("was", out[1]) if out and out[0] == "is" and b[0] == "was" else out


def less(a: Value, b: Value) -> Value:
    """The difference of two values: a number from a place, or two places in the program."""
    if a is None or b is None or b[0] in ("from", "of"):
        return None
    if b[0] in NUMBERS:
        return added(a, b, -1)
    return ("is", a[1] - b[1]) if a[0] == b[0] == "at" else None


def file_blocks(text: bytes) -> list[int]:
    """Where the program holds a data control block as the DCB macro leaves it: fixed values around a DD name of eight characters."""
    found, mark = [], text.find(b"\0\0\0\1")
    while mark >= 0:
        at = mark - 28  # DCBIOBAD
        block = text[at:at + FILE_BLOCK] if at >= 0 else b""
        if (len(block) == FILE_BLOCK and block[21:24] == b"\0\0\1" and block[48] == 2
                and block[26] in (0x80, 0x40, 0x20, 0x10, 2, 1, 0x41, 0x21, 3)
                and all(b == 0x40 or 0xC1 <= b <= 0xE9 or 0xF0 <= b <= 0xF9 or b in (0x5B, 0x5C, 0x7B, 0x7C, 0) for b in block[40:48])):
            found.append(at)
        mark = text.find(b"\0\0\0\1", mark + 1)
    return found


def address(regs: Registers, a: instructions.Address) -> tuple[Value, int | None]:
    """The value of a storage operand, and the register that is left open if only an index is unknown."""
    if a.vector is not None:
        return None, None

    def held(register: int | None) -> Value:
        if not register:
            return ("is", 0)
        value = regs[register]
        return None if value is None or value[0] in ("from", "of", "was") else value

    base, index = held(a.base), held(a.indexed)
    loose = None
    if base and index and base[0] != "is" and index[0] != "is":  # one of them only has a name
        base, index = (None if v[0] == "ext" and v[1][0] in "@#" and w[0] == "at" else v for v, w in ((base, index), (index, base)))
    if index is None and base is not None and base[0] != "is":
        index, loose = ("is", 0), a.indexed
    elif base is None and index is not None and index[0] != "is":
        base, loose = ("is", 0), a.base
    if base is None or index is None:
        return None, None
    if base[0] == "is":
        base, index = index, base
    return (shifted(base, index[1] + a.displacement), loose) if index[0] == "is" else (None, None)


def span(i: instructions.Instruction, n: int) -> int:
    """How many bytes the n-th storage operand covers: its own length, else that of the first (MVC, CLC and their like have only one); 0 where the bytes do not say."""
    if i.name in MANY:
        many: int = (i.operands[1][1] - i.operands[0][1]) % (32 if i.operands[0][0] == "v" else 16) + 1
        return many * MANY[i.name]
    if i.name in MASKED:
        return max(int(i.operands[1][1]).bit_count(), 1)
    lengths = [one.length for one in i.addresses]
    if not lengths:
        return i.length
    if n and i.name in ("TR", "TRT", "TRTR"):
        return 256
    return lengths[n] or (lengths[0] if i.name not in ("ED", "EDMK") else 0) or i.length


def jumps_away(i: instructions.Instruction) -> bool:
    """Whether nothing follows this instruction in time."""
    return i.name in MOVES and i.operands[0][1] == 15 and (i.operands[1][0] != "r" or i.operands[1][1] != 0) or i.name in ENDS or i.name == "SVC" and i.operands[0][1] in NO_RETURN


def by_register(i: instructions.Instruction) -> bool:
    """Whether a branch goes where a register says."""
    kind, value = i.operands[-1]
    return kind != "j" and bool(value if kind == "r" else value.base or value.indexed)


class _Follower:
    def __init__(self, m: Module, s: Section) -> None:
        self.m, self.s, self.text = m, s, m.text
        self.flow = Flow(s)
        self.work: list[int] = []
        self.dead: set[int] = set()
        self.names = m.externals
        self.cells = {r.at: r for r in m.constants}
        self.constant = {a for r in self.cells.values() for a in range(r.at, r.at + r.length)}
        self.stored: set[int] = set()  # bytes that the section writes, or the system when it opens a file
        for d in file_blocks(self.text):
            self.stored.update(range(d, d + FILE_BLOCK))
        self.changed: dict[int, set[int]] = {}  # routine inside: registers it leaves changed
        self.decoded: dict[int, instructions.Instruction | None] = {}
        self.frames: dict[int, cobol.Frame] = {}  # programs of a COBOL compiler: by the start of their PROCEDURE DIVISION
        for a in m.entries(s):
            if frame := cobol.frame(m, a, list(self.frames.values())):
                self.frames[frame.start] = frame
        self.known = {k: v for f in self.frames.values() for k, v in f.known.items()}
        self.firm = [range(s.at, f.area) for f in self.frames.values()]  # nothing writes on these
        for f in self.frames.values():
            if not f.fill:  # the TGT, the files' blocks and WORKING-STORAGE stand in the module itself: all of it changes
                self.stored.update(range(f.area, s.at + s.length))
        self.kept: dict[tuple[str, int], set[Value]] = {}  # word outside: all that the program puts there
        self.waiting: dict[tuple[str, int], set[int]] = {}  # word outside: the jumps that go to what stands there
        self.record: dict[Any, Value] = {}  # block of a file: the cell with the address of its record
        self.saves: dict[tuple[str, int, int, int], set[int]] = {}  # (place in the save area, first and last register) -> the STM that write there
        self.restores: dict[int, set[int]] = {}  # STM: the LM behind the same PERFORM that takes its registers back
        self.blocks = cobol.file_blocks(self.text, self.known)
        self.followed: dict[tuple[Any, ...], Routine | None] = {}  # routines inside, by their start, link register and registers
        self.returning: set[int] = set()  # branches back to the caller
        self.put_by: dict[tuple[int, int, int], dict[int, Value]] = {}  # (register, base, displacement): what the register held, by the instruction that stored it there
        self.taken_by: dict[tuple[int, int, int], set[int]] = {}  # the loads from there
        self.steadied: tuple[int, Registers] = (-1, [])
        self.steps = 0  # taken through routines inside
        self.open = bytearray(s.length)
        self.up_to: set[int] = set()  # where an EXECUTE writes with a length that only runs know

    def at(self, n: int) -> instructions.Instruction | None:
        if n not in self.decoded:
            self.decoded[n] = self.m.instruction(n)
        return self.decoded[n]

    def seen(self, i: instructions.Instruction) -> instructions.Instruction:
        """A branch that the program switches on and off may go both ways."""
        if i.name in ("BC", "BRC") and i.operands[0][1] in (0, 15) and i.at + 1 in self.stored and not self.frames:
            return i._replace(operands=(("u", 7), *i.operands[1:]))
        return i

    # --- values
    def word(self, at: int, length: int = 4) -> Value:
        """What a load finds: the address constant or the number that the binder left there, unless the section writes on it. An address is followed as it stands at first."""
        if at < 0 or at + length > len(self.text) or not self.stored.isdisjoint(range(at, at + length)):
            return None
        for r in (self.cells.get(a) for a in range(at, at + length)):
            if r is not None:
                if r.at + r.length != at + length:
                    return None
                n = int.from_bytes(self.text[r.at:r.at + r.length], "big")
                return ("ext", self.names[r.to], n) if r.to in self.names else ("at", n)
        if self.m.hides(at, length):
            return None
        inside = at - self.s.at
        lasts = self.frames or inside >= 0 and inside + length <= self.s.length and not any(self.open[inside:inside + length])
        return ("is" if lasts else "was", int.from_bytes(self.text[at:at + length], "big", signed=True))

    def held(self, name: str, at: int) -> Value:
        """What a load from outside finds: what the frame says, else the one thing that the program itself puts there."""
        if (name, at) in self.known:
            return self.known[name, at]
        if value := cobol.given_word(name, at):
            return value
        here = self.kept.get((name, at), set()) - {("is", 0)}
        if len(here) == 1 and (one := next(iter(here))) and one[0] in ("at", "ext"):  # a number there is only a first value: the run-time routines write into the TGT and the files' blocks
            return one
        return cobol.base_word(name, at) or ("from", (name, at))

    def keep(self, i: instructions.Instruction, regs: Registers) -> None:
        """Remember which addresses an instruction puts into words outside."""
        if "s" not in i.facts or not self.frames or i.name in ("EX", "EXRL"):
            return
        places = i.addresses
        where, loose = address(regs, places[0]) if places else (None, None)
        if not where or where[0] != "ext" or loose:
            return
        name, at, length = where[1], where[2], span(i, 0)
        new: dict[int, set[Value]] = {o: {None} for o in range(at - at % 4, at + max(length, 1), 4)}
        if i.name == "ST":
            value = regs[i.operands[0][1]]
            new[at] = {value}
            if value and value[0] == "from" and isinstance(value[1], tuple) and value[1][1] == "record" and cobol.is_table(name):
                # behind READ and WRITE the program keeps the address of the next record
                self.record[value[1][0]] = ("ext", f"({name}+{at:X})", 0)
        elif i.name == "STM":
            first, last = i.operands[0][1], i.operands[1][1]
            if cobol.is_save_area(name):
                self.saves.setdefault((name, at, first, last), set()).add(i.at)
            new = {at + 4 * n: {regs[(first + n) % 16]} for n in range((last - first) % 16 + 1)}
        elif i.name == "MVC" and not at & 3 and not length & 3:
            source, open_ = address(regs, places[1])
            for o in new:
                if source and source[0] == "at" and not open_:
                    new[o] = {self.word(source[1] + o - at)}
                elif source and source[0] == "ext" and not open_:
                    new[o] = set(self.kept.get((source[1], source[2] + o - at), ()))
        for o, values in new.items():
            here = self.kept.setdefault((name, o), set())
            if not values <= here:
                here |= values
                self.work += [a for a in self.waiting.get((name, o), ()) if a in self.flow.regs]

    def after(self, i: instructions.Instruction, regs: Registers) -> Registers:
        """The registers behind the instruction."""
        out, ops, name = list(regs), i.operands, i.name
        if name in LINKS:
            out[ops[0][1]] = ("at", i.end)
            return out
        if "i" in i.facts:  # it changes registers that it does not name
            for r in {"TRT": (1, 2), "TRTR": (1, 2), "EDMK": (1,)}.get(name, range(4)):
                out[r] = None
        written = [(k, r) for k, r in ops[:2 if "W" in i.facts else 1 if "w" in i.facts else 0] if k in "rp"]
        if name in ("LM", "LMY", "LMG") and len(written) == 2:
            first, last = ops[0][1], ops[1][1]
            where, loose = address(regs, ops[2][1])
            if (stm := self.saved(i, regs)) is not None and stm in self.flow.regs:
                for n in range((last - first) % 16 + 1):
                    out[(first + n) % 16] = self.flow.regs[stm][(first + n) % 16]
                return out
            for n in range((last - first) % 16 + 1):
                value = None
                if name != "LMG" and not loose and where:
                    if where[0] == "at":
                        value = self.word(where[1] + 4 * n)
                    elif where[0] == "ext" and self.frames:
                        value = self.held(where[1], where[2] + 4 * n)
                out[(first + n) % 16] = value
            return out
        for k, r in written:
            out[r] = None
            if k == "p":
                out[r | 1] = None
        if not written:
            return out
        r1 = written[0][1]
        second: Any = ops[1][1] if len(ops) > 1 else 0
        if name in COPIES:
            out[r1] = regs[second] or (cobol.save_area(regs) if r1 == 13 and self.frames else None)
        elif name in ("SR", "SLR", "XR", "SGR", "XGR", "SLGR") and r1 == second:
            out[r1] = ("is", 0)
        elif name in ("AR", "ALR", "AGR"):
            a, b = regs[r1], regs[second]
            out[r1] = added(a, b) or added(b, a)
        elif name in ("SR", "SLR", "SGR", "SLGR"):
            out[r1] = less(regs[r1], regs[second])
        elif name == "OR":
            out[r1] = self.flagged(regs[r1], regs[second])
        elif name in ("O", "N") and (held := regs[r1]) and held[0] in ("at", "ext"):
            mask = self.read(regs, second)
            out[r1] = held if mask and mask[0] in NUMBERS and not (mask[1] if name == "O" else ~mask[1]) & 0xFFFFFF else None
        elif name == "ICM" and second == 8:
            out[r1] = held if (held := regs[r1]) and held[0] in ("at", "ext") else None
        elif name in SUMS:
            a, b = regs[r1], self.read(regs, second, 2 if name in ("AH", "SH") else 4)
            if b:
                out[r1] = less(a, b) if name[0] == "S" else added(a, b) or added(b, a)
        elif name in ("SLL", "SRL") and (held := regs[r1]) and held[0] == "is" and held[1] >= 0 and not second.base:
            by = second.displacement % 64
            n = held[1] << by if name == "SLL" else held[1] >> by
            out[r1] = ("is", (n & 0xFFFFFFFF ^ 1 << 31) - (1 << 31))
        elif name in ("LA", "LAY", "LAE", "LAEY"):
            value, loose = address(regs, second)
            out[r1] = None if loose else value
        elif name == "LARL":
            out[r1] = ("at", second)
        elif name in ("LHI", "LGHI", "LGFI"):
            out[r1] = ("is", second)
        elif name in ("AHI", "AGHI", "AFI", "AGFI"):
            out[r1] = shifted(regs[r1], second)
        elif name in ("BCTR", "BCTGR") and not second:
            out[r1] = shifted(regs[r1], -1)
        elif name in WORDS or name == "ICM" and second == 15 or name == "LH":
            where, loose = self.target(i, regs)
            if where and where[0] == "at" and not loose:
                out[r1] = self.word(where[1], 2 if name == "LH" else 8 if name in ("LG", "LTG", "LGRL") else 4) or ("from", where[1])
            elif where and where[0] == "at" and name == "L" and self.points(where[1]):
                out[r1] = ("of", where[1])
            elif where and where[0] == "ext" and not loose and self.frames and name in ("L", "ICM"):
                out[r1] = self.held(*where[1:])
            elif where and not loose and not self.frames and name != "LH":
                if where[0] == "is" and where[1] in SYSTEM:
                    out[r1] = ("ext", SYSTEM[where[1]], 0)
                elif where[0] == "ext" and where[1] in SYSTEM.values():
                    out[r1] = ("from", where[1:])
        elif name == "ICM" and second == 7:
            where, loose = address(regs, ops[-1][1])
            out[r1] = ("from", where[1]) if where and where[0] == "at" and not loose and regs[r1] == ("is", 0) else None
        return out

    def read(self, regs: Registers, a: instructions.Address, length: int = 4) -> Value:
        """The word that stands at a storage operand in the program, if nothing changes it."""
        where, loose = address(regs, a)
        return self.word(where[1], length) if where and where[0] == "at" and not loose else None

    @staticmethod
    def flagged(a: Value, b: Value) -> Value:
        """OR of two values: numbers, or an address with a flag or the addressing mode put in front of it."""
        if a is None or b is None:
            return None
        if a[0] == b[0] == "is":
            return ("is", a[1] | b[1])
        for place, flag in ((a, b), (b, a)):
            if place[0] in ("at", "ext") and flag[0] in NUMBERS and not flag[1] & 0xFFFFFF:
                return place
        return None

    def saved(self, i: instructions.Instruction, regs: Registers) -> int | None:
        """For an LM from the save area: the STM before the same PERFORM. Around a PERFORM the compiler keeps the
        registers there, and what is performed does not write on them."""
        if i.name not in ("LM", "LMY"):
            return None
        where, loose = address(regs, i.operands[2][1])
        if not where or where[0] != "ext" or not cobol.is_save_area(where[1]) or loose:
            return None
        stm = max((a for a in self.saves.get((*where[1:], i.operands[0][1], i.operands[1][1]), ()) if i.at - 256 < a < i.at), default=None)
        if stm is not None:
            self.restores.setdefault(stm, set()).add(i.at)
        return stm

    def lost(self, regs: Registers, more: Collection[int] = ()) -> Registers:
        return [None if r in (0, 1, 14, 15) or r in more else v for r, v in enumerate(regs)]

    # --- routines inside
    @staticmethod
    def put(i: instructions.Instruction) -> list[tuple[int, instructions.Address, int]]:
        """What ST and STM write, and L and LM read, word by word: (register, operand, further displacement)."""
        if i.name in ("ST", "STY", "L", "LY") and i.operands[1][0] == "@":
            return [(i.operands[0][1], i.operands[1][1], 0)]
        if i.name in ("STM", "STMY", "LM", "LMY"):
            first, last = i.operands[0][1], i.operands[1][1]
            return [((first + n) % 16, i.operands[2][1], 4 * n) for n in range((last - first) % 16 + 1)]
        return []

    def routine(self, start: int, link: int, regs: Registers, depth: int = 0) -> Routine | None:
        """What a routine inside does to its caller: how many bytes behind the call it comes back, and the registers
        it leaves changed with what they hold then, ("ext", "@n", k) being the caller's register n plus k. None if it
        cannot be followed to an end. A register counts as kept if it is loaded again from the place, or by the same
        displacement, where the routine itself stored it."""
        mine: Registers = [v if v and v[0] in ("at", "is") else ("ext", f"@{r}", 0) for r, v in enumerate(regs)]
        mine[link] = BACK
        key = (start, link, *mine[2:14])
        if key in self.followed:
            return self.followed[key]
        self.followed[key] = None  # one that calls itself
        if depth <= ROUTINE_DEPTH and (ends := self.ends(start, mine, depth)) is not None:
            changed = [r for r in range(16) if any(then[r] != mine[r] for then in ends.values())]
            one = next(iter(ends.values()), mine)
            self.followed[key] = tuple(ends), {r: one[r] if all(then[r] == one[r] for then in ends.values()) else None for r in changed}
        return self.followed[key]

    def ends(self, start: int, mine: Registers, depth: int) -> dict[int, Registers] | None:
        """The ways through a routine: by the number of bytes behind the call where it comes back, the registers then."""
        states: dict[int, list[tuple[Registers, dict[Any, Value]]]] = {}  # instruction: the registers and the kept words, for up to four ways to it
        work: list[tuple[int, Registers, dict[Any, Value]]] = [(start, mine, {})]
        ends: dict[int, Registers] = {}
        put_by: dict[tuple[int, int], Value] = {}
        steps = 0
        while work:
            at, now, held = work.pop()
            ways = states.setdefault(at, [])
            merged = [([a if a == b else None for a, b in zip(old, now, strict=True)], {k: v for k, v in had.items() if held.get(k) == v}) for old, had in ways]
            if any(m == w for m, w in zip(merged, ways, strict=True)):
                continue
            apart = len(ways) < 4 and all(any(a and b and a != b and a[:-1] == b[:-1] for a, b in zip(old, now, strict=True)) for old, _ in ways)
            if ways and not apart:  # two ways that differ only in what they hold go on as one
                now, held = ways[-1] = merged[-1]
            else:
                ways.append((now, held))
            steps += 1
            self.steps += 1
            if at & 1 or 0 <= at < len(self.text) and self.text[at] == 0:
                continue  # no instruction can start there; programs place X'00' to end on purpose
            if (i := self.at(at)) is None or steps > ROUTINE_STEPS or self.steps > ALL_STEPS:
                return None
            i = self.seen(i)
            out, held = self.stepped(i, now, held, put_by)
            goes_on: list[tuple[int, Registers]] = [] if jumps_away(i) else [(i.end, out)]
            if i.name in ("SVC", "PC"):
                goes_on = [(at, [("ext", f"#{i.at:X}.{r}", 0) if r in (0, 1, 15) else v for r, v in enumerate(now)]) for at, _ in goes_on]
            elif i.name in LINKS and i.operands[-1] != ("r", 0):
                where, _ = self.target(i, now)
                over = where and where[0] == "at" and i.operands[0][1] in (0, 1, 15) and i.end <= where[1] <= i.end + 4096
                goes_on = [(where[1], out)] if where and over else self.behind(i, where, out, depth + 1)
            elif (i.name in MOVES and i.operands[0][1] or "b" in i.facts) and i.name not in LINKS and i.operands[-1] != ("r", 0):
                where, loose = self.target(i, now)
                if where and where[:2] == BACK[:2] and not loose:
                    then = ends.setdefault(where[2], out)
                    ends[where[2]] = [a if a == b else None for a, b in zip(then, out, strict=True)]
                    self.returning.add(at)
                elif where and where[0] == "at":
                    goes_on += [(to, out) for to in (self.jumps(where[1]) if loose else [where[1]])]
                elif where and where[0] == "of" and i.operands[-1][0] == "r":
                    goes_on += [(to, out) for to in self.points(where[1])]
                elif jumps_away(i) and not self.leaves(i, where):
                    return None
            work += [(to, then, held) for to, then in goes_on]
        return ends

    def stepped(self, i: instructions.Instruction, now: Registers, held: dict[Any, Value], put_by: dict[tuple[int, int], Value]) -> tuple[Registers, dict[Any, Value]]:
        """The registers and the kept words behind one instruction of a routine. A value without a number gets a name, by the instruction that made it."""
        out, j = self.after(i, now), i
        if i.name in ("EX", "EXRL"):
            where, loose = self.target(i, now)
            run = self.at(where[1]) if where and where[0] == "at" and not loose else None
            j, out = (run, self.after(run, now)) if run else (i, now)
            out = list(out)
        if "s" in j.facts and j.addresses:  # what it overwrites is no longer kept
            where, loose = address(now, j.addresses[0])
            if where:
                size = 4 * len(self.put(j)) or span(j, 0) or 256
                held = {k: v for k, v in held.items() if k[:-1] != where[:-1] or not (loose or where[-1] - 4 < k[-1] < where[-1] + size)}
        held = dict(held)
        for r, a, more in self.put(j):
            where, loose = address(now, a)
            place = None if loose else shifted(where, more)
            by = r, a.displacement + more
            if i.name.startswith("ST"):
                if place:
                    held[place] = now[r]
                put_by[by] = now[r] if put_by.get(by, now[r]) == now[r] else None
            elif place in held:
                out[r] = held[place]
            elif (value := out[r]) is None or value[0] == "from":
                out[r] = put_by.get(by)
        if i.name in SUMS and i.name[1:2] != "H":
            where, loose = address(now, i.operands[1][1])
            a, b = now[i.operands[0][1]], None if loose else held.get(where)
            if b:
                out[i.operands[0][1]] = less(a, b) if i.name[0] == "S" else shifted(b, a[1]) if a and a[0] == "is" else shifted(a, b[1]) if b[0] == "is" else None
        for r, value in enumerate(out):
            if value is None or value[0] == "from":
                name = f"#{i.at:X}.{r}"
                out[r] = ("ext", name, 0)
                held = {k: v for k, v in held.items() if k[1] != name and (v is None or v[1] != name)}
        return out, held

    def leaves(self, i: instructions.Instruction, where: Value) -> bool:
        """Whether a branch out of a routine leaves the program, or goes back to the program's own caller."""
        if i.name == "BSM":
            return True
        if not where or where[0] != "ext":
            return False
        if where[1][0] not in "@#":
            return True
        if i.operands[-1] != ("r", 14) or where[1][0] != "#":
            return False
        made = self.at(int(where[1][1:].partition(".")[0], 16))  # L 14,12(13) or LM 14,12,12(13)
        if made is None or made.name not in ("L", "LM") or made.operands[0][1] != 14:
            return False
        a = made.operands[-1][1]
        return {a.base, a.indexed} <= {13, 0, None} and a.displacement == 12

    def behind(self, i: instructions.Instruction, where: Value, out: Registers, depth: int = 0) -> list[tuple[int, Registers]]:
        """Where a call comes back, and the registers then."""
        link = i.operands[0][1]
        if not where or where[0] != "at" or not 0 <= where[1] < len(self.text):
            return [(i.end, self.lost(out))]
        own = self.s.holds(where[1])
        if not own and self.header(where[1]):
            return [(i.end, self.lost(out))]
        did = self.routine(where[1], link, out, depth)
        if did is None:
            changed = self.keeps(where[1]) if own else ()
            return [(i.end, self.lost(out, range(16) if changed is None else changed))]
        back = list(out)
        for r, value in did[1].items():
            if value and value[0] == "ext" and value[1][0] == "#":
                value = ("ext", f"#{i.at:X}.{r}", 0) if depth else None
            elif value and value[0] == "ext" and value[1][0] == "@":
                value = ("at", i.end + value[2]) if value[1] == BACK[1] else shifted(out[int(value[1][1:])], value[2])
            back[r] = value
        return [(i.end + by, back) for by in did[0]]

    def keeps(self, start: int) -> Collection[int] | None:
        """For a routine that cannot be followed to its end: the registers it writes at all; none of 2 to 13 if it saves them first."""
        first = self.at(start)
        return () if first is not None and first.name in ("STM", "STMG") else self.changed.get(start)

    def points(self, at: int) -> list[int]:
        """The places inside that a table of addresses at `at` leads to."""
        out: list[int] = []
        while (r := self.cells.get(at) or self.cells.get(at + 1)) and r.to not in self.names and r.at + r.length == at + 4 and len(out) < 256 and (v := self.word(at)) and v[0] == "at":
            out.append(v[1])
            at += 4
        return out if len(out) > 1 else []

    def jumps(self, at: int) -> list[int]:
        """A run of unconditional branches, which an indexed branch leads into."""
        out: list[int] = []
        for n in range(at, min(at + 1024, len(self.text) - 3), 4):
            j = self.at(n)
            if j is None or j.name not in ("BC", "BRC") or j.operands[0][1] != 15:
                break
            out.append(n)
        return out

    # --- ways
    def steady(self, r: int) -> Value:
        """The address that a register has nearly everywhere in the followed code: a base register."""
        f = self.flow
        if self.steadied[0] != len(f.sure):
            most = [Counter(f.regs[a][n] for a in f.sure).most_common(1)[0] for n in range(16)]
            self.steadied = (len(f.sure), [v if v and v[0] == "at" and 4 * n >= 3 * len(f.sure) else None for v, n in most])
        return self.steadied[1][r]

    def go(self, at: int, regs: Registers, sure: bool, source: int | None = None) -> None:
        f = self.flow
        if source is not None:
            f.targets.setdefault(at, set()).add(source)
            f.leads.setdefault(source, set()).add(at)
        if not self.s.holds(at) or at & 1:
            return
        old = f.regs.get(at)
        weak = not sure and at in f.sure and not self.frames  # what is only taken for code does not take a base register from the ways from an entry
        new = list(regs) if old is None else [a if a == b or weak and b is None and a and a[0] == "at" and self.steady(r) == a else None
                                              for r, (a, b) in enumerate(zip(old, regs, strict=True))]
        if new != old or sure and at not in f.sure:
            f.regs[at] = new
            if sure:
                f.sure.add(at)
            self.work.append(at)
            self.work += [a for a in self.restores.get(at, ()) if a in f.regs]

    def run(self, starts: Sequence[Start]) -> None:
        f, self.work = self.flow, []
        for start in starts:
            self.go(*start)
        while self.work:
            at = self.work.pop()
            i, regs, sure = self.at(at), f.regs[at], at in f.sure
            if (i is None or not self.constant.isdisjoint(range(at, i.end)) and not (i.name in LINKS or "b" in i.facts)
                    or not sure and self.m.hides(at, i.size)):  # what only looks like code can be the hidden value
                f.sure.discard(at)
                f.code.pop(at, None)
                continue
            f.code[at] = i
            i = self.seen(i)
            self.note(i, regs)
            if sure:
                self.keep(i, regs)
            if (stm := self.saved(i, regs)) is not None and stm not in f.regs:
                continue  # it is reached again when the STM is
            out = self.after(i, regs)
            if sure and not self.frames:
                self.remember(i, regs, out)
            if i.name in LINKS:
                self.link(i, regs, out, sure)
            elif i.name in MOVES or "b" in i.facts:
                self.branch(i, regs, out, sure)
            elif i.name in ("EX", "EXRL"):
                self.execute(i, regs, out, sure)
            elif not jumps_away(i):
                if i.name in ("SVC", "PC"):
                    out = self.lost(regs) if self.frames else [None if r in (0, 1, 15) else v for r, v in enumerate(regs)]
                self.go(i.end, out, sure)

    def remember(self, i: instructions.Instruction, regs: Registers, out: Registers) -> None:
        """What ST and STM keep by base and displacement, and what L and LM take back from there into `out`."""
        f = self.flow
        for r, a, more in self.put(i):
            k = r, a.base, a.displacement + more
            if i.name.startswith("ST"):
                here = self.put_by.setdefault(k, {})
                if here.get(i.at, 0) != regs[r]:
                    here[i.at] = regs[r]
                    self.work += [b for b in self.taken_by.get(k, ()) if b in f.regs]
            elif out[r] is None:
                self.taken_by.setdefault(k, set()).add(i.at)
                if there := self.put_by.get(k):
                    near = max((b for b in there if i.at - 256 < b < i.at), default=None)
                    out[r] = there[near] if near else next(iter(there.values())) if len(set(there.values())) == 1 else None

    @staticmethod
    def target(i: instructions.Instruction, regs: Registers) -> tuple[Value, int | None]:
        """Where a branch or an EXECUTE goes, as `address` gives it."""
        kind, value = i.operands[-1]
        if kind == "@":
            return address(regs, value)
        return (("at", value) if kind == "j" else regs[value] if value else None), None

    def link(self, i: instructions.Instruction, regs: Registers, out: Registers, sure: bool) -> None:
        """A branch that keeps the address behind it: a call, a jump over a list of parameters, or only that address."""
        f = self.flow
        if i.operands[-1] == ("r", 0):  # only the address is wanted
            self.go(i.end, out, sure)
            return
        where, _ = self.target(i, regs)
        f.calls[i.at] = where
        register, changed = i.operands[0][1], set[int]()
        if where and where[0] == "at":
            self.go(where[1], out, sure, i.at)
            if register in (0, 1, 15) and i.end <= where[1] <= i.end + 4096:
                return  # it jumps over a list of parameters
            if not self.frames:
                ways = self.behind(i, where, out)
                f.comes[i.at] = {at for at, _ in ways}
                for at, then in ways:
                    self.go(at, then, sure)
                return
            if register not in (0, 1, 15) and not (register == 14 and i.operands[-1] == ("r", 15)):
                changed = self.changed.get(where[1], changed)
        if not self.frames and where and where[0] == "of":
            for at in self.points(where[1]):
                self.go(at, out, sure, i.at)
            changed = set(range(16))
        if cobol.stops_run(where):
            return
        out = self.lost(out, changed)
        if self.frames and where and where[0] == "from":
            block = where[1][0] if isinstance(where[1], tuple) else next((b for b in self.blocks if b <= where[1] < b + 0x100), None)
            out[1] = (self.record.get(block) or ("from", (block, "record"))) if block else None
        self.go(i.end, out, sure)

    def branch(self, i: instructions.Instruction, regs: Registers, out: Registers, sure: bool) -> None:
        f = self.flow
        where, loose = self.target(i, regs)
        may = not (i.name in MOVES and i.operands[0][1] == 0)
        if where and where[0] == "at" and may:
            if i.at in self.returning and not self.frames and by_register(i) and where[1] != i.at:
                pass  # the caller goes on by itself
            elif loose:
                self.table(i, where[1], out, sure)
            else:
                self.go(where[1], out, sure, i.at)
        elif where and where[0] == "of" and i.operands[-1][0] == "r" and may:
            for at in self.points(where[1]):
                self.go(at, out, sure, i.at)
        elif where and where[0] == "from" and isinstance(where[1], tuple):  # the end of a PERFORMed paragraph: back to all that called it
            self.waiting.setdefault(where[1], set()).add(i.at)
            for back in sorted(value[1] for value in self.kept.get(where[1], ()) if value and value[0] == "at"):
                self.go(back, out, sure, i.at)
        leaves = where and (where[0] == "ext" or where[0] == "at" and self.m.section_at(where[1]) is not self.s)
        behind = regs[14]
        if leaves and jumps_away(i) and behind and behind[0] == "at" and i.operands[-1][1] != 14:
            f.calls[i.at] = where  # a call whose return address was loaded
            frame = self.frames.get(behind[1])
            self.go(behind[1], frame.regs if frame else self.lost(regs), sure, i.at)
        if not jumps_away(i):
            self.go(i.end, out, sure)

    def execute(self, i: instructions.Instruction, regs: Registers, out: Registers, sure: bool) -> None:
        f = self.flow
        where, loose = self.target(i, regs)
        if where and where[0] == "at" and not loose and (run := self.at(where[1])):
            at = where[1]
            f.regs[at] = [a if a == b else None for a, b in zip(f.regs.get(at, regs), regs, strict=True)]
            f.code[at] = run
            if sure:
                f.sure.add(at)
            f.targets.setdefault(at, set()).add(i.at)
            self.note(run, regs, bool(i.operands[0][1]))
            out = self.lost(regs) if run.name == "SVC" else self.after(run, regs)
        self.go(i.end, out, sure)

    def table(self, i: instructions.Instruction, at: int, regs: Registers, sure: bool) -> None:
        """An indexed branch into a run of unconditional branches."""
        for n in self.jumps(at):
            self.go(n, regs, sure, i.at)

    def note(self, i: instructions.Instruction, regs: Registers, executed: bool = False) -> None:
        """Remember which places of the program an instruction reads and writes. `executed`: by an EXECUTE whose register gives the length."""
        if not set("ls") & set(i.facts) or i.name in ("EX", "EXRL"):
            return
        operands = [(k, v) for k, v in i.operands if k == "@" or k == "j" and not set("bk") & set(i.facts)]
        for n, (k, v) in enumerate(operands):
            where, loose = (("at", v), None) if k == "j" else address(regs, v)
            if where is None or where[0] not in ("at", "ext") or where[0] == "at" and not 0 <= where[1] < len(self.text):
                continue
            length = span(i, n)
            writes = "s" in i.facts and n == 0
            if executed and writes and where[0] == "at" and k == "@" and v.length is not None:
                self.up_to.add(where[1])
            if where[0] == "ext":
                use, there = (i.at, 0 if loose else length, writes), self.flow.outside.setdefault(where[1:], [])
                if use not in there:
                    there.append(use)
                source = address(regs, operands[1][1])[0] if writes and i.name == "MVC" and not loose else None
                if source and source[0] == "at" and (source[1], length) not in self.flow.copied.setdefault(where[1:], []):
                    self.flow.copied[where[1:]].append((source[1], length))
                continue
            use = (i.at, 0 if loose else length, writes)
            if use not in self.flow.uses.setdefault(where[1], []):
                self.flow.uses[where[1]].append(use)
            if writes and not any(where[1] in r for r in self.firm):
                self.stored.update(range(where[1], where[1] + max(1, 0 if loose else length)))

    # --- what may change
    def opened(self) -> bytearray:
        """Which bytes of the section may change while the program runs. A place lasts only if no instruction known here writes on it and nothing
        else can get at it: no address of a place in the same run of data, from one instruction to the next, is loaded, handed on or stored, and no
        store with a register that is not known goes there. A base register, which has one address nearly everywhere, is no such address as long as
        it is only a base; STM of more than four registers counts as saving them. In a COBOL program the constants last, nothing else does."""
        f, first, size = self.flow, self.s.at, self.s.length
        out = bytearray(b"\1" * size)
        if self.frames:
            for constants in self.firm:
                out[constants.start - first:constants.stop - first] = bytes(len(constants))
            return out
        out = bytearray(size)
        code = bytearray(size)
        for at, i in f.code.items():
            if at in f.sure or not f.sure:
                code[at - first:i.end - first] = b"\1" * i.size

        def lend(at: int, reckoned: bool = False) -> None:
            """`reckoned`: with something unknown added to the address."""
            at -= first
            if not 0 <= at < size or code[at]:
                if reckoned:
                    out[:] = b"\1" * size
                return
            if out[at] != 2:
                begin, end = code.rfind(1, 0, at) + 1, code.find(1, at)
                out[begin:end if end >= 0 else size] = b"\2" * ((end if end >= 0 else size) - begin)

        steady = [self.steady(r) for r in range(16)] if f.sure else [None] * 16
        for at, i in f.code.items():
            regs, ops = f.regs[at], i.operands
            behind = self.after(i, regs)
            for held in (regs, behind):
                for v, base in zip(held, steady, strict=True):
                    if v and v[0] == "at" and v != base:
                        lend(v[1])
            if "s" in i.facts and (i.name not in MANY or (ops[1][1] - ops[0][1]) % 16 < 4):
                numbers = range(ops[0][1], ops[0][1] + (ops[1][1] - ops[0][1]) % 16 + 1) if i.name in MANY and ops[0][0] == "r" else [n for k, n in ops if k == "r"]
                for n in numbers:
                    if (v := regs[n % 16]) and v[0] == "at":
                        lend(v[1])
            if i.name in SUMMED and behind[ops[0][1]] is None:
                for v in (regs[ops[0][1]], regs[ops[1][1]] if ops[1][0] == "r" and i.name[0] == "A" else None):
                    if v and v[0] == "at":
                        lend(v[1], True)
            elif i.name in ("LA", "LAY", "LAE", "LAEY") and (where := address(regs, ops[1][1])[0]) and where[0] == "at" and behind[ops[0][1]] is None:
                lend(where[1], True)
        for at, uses in f.uses.items():
            for _, length, writes in uses:
                if writes and not length:
                    lend(at, True)
        for r in self.cells.values():
            if r.to not in self.names:
                to = int.from_bytes(self.text[r.at:r.at + r.length], "big")
                if ("at", to) not in steady or r.at not in f.uses:
                    lend(to)
        for _, at in self.m.labels.values():
            lend(at)
        ranges = [(at, length) for at, uses in f.uses.items() for _, length, writes in uses if writes]
        ranges += [(at, FILE_BLOCK) for at in file_blocks(self.text)] + [(at, 256) for at in self.up_to]
        for at, length in ranges:
            for n in range(max(at - first, 0), min(at - first + length, size)):
                out[n] = out[n] or 1
        return out

    def callers(self) -> dict[int, frozenset[tuple[int, int]]]:
        """Before each instruction: which registers hold on every way what registers 13 and 14 held at the entry: the caller's save area and the address
        to return to. Fetched again from where the program stored it, or for 14 from its place in the caller's save area, it is the same; so is what
        the program's own save area leads back to, once the program has put the caller's into one."""
        f = self.flow
        kept: dict[Any, int] = {}
        numbers: Registers = [("is", r) for r in range(16)]
        writes: dict[int, set[int]] = {}
        out: dict[int, frozenset[tuple[int, int]]] = {}
        entry = frozenset({(13, 13), (14, 14)})
        begins = [a for a in self.m.entries(self.s) if a in f.code]

        def word(a: instructions.Address, regs: Registers, more: int) -> Any:
            where, loose = address(regs, a)
            return None if loose else shifted(where, more)

        def behind(i: instructions.Instruction, regs: Registers, now: dict[int, int], new: dict[Any, int]) -> dict[int, int]:
            if i.at not in writes:
                writes[i.at] = {r for r, v in enumerate(self.after(i, numbers)) if v != numbers[r]}
            then = {r: v for r, v in now.items() if r not in writes[i.at]}
            if i.name in COPIES and i.operands[1][1] in now:
                then[i.operands[0][1]] = now[i.operands[1][1]]
            wide = 8 if i.name in ("LG", "STG", "LMG", "STMG") else 4
            if i.name in ("LMG", "STMG"):
                first, last = i.operands[0][1], i.operands[1][1]
                words = [((first + n) % 16, i.operands[2][1], 8 * n) for n in range((last - first) % 16 + 1)]
            else:
                words = [(i.operands[0][1], i.operands[1][1], 0)] if i.name in ("LG", "STG") else self.put(i)
            back = 128 if wide == 8 else 4  # in a save area: the word that leads to the one before
            for r, a, more in words:
                base = a.base or a.indexed if not (a.base and a.indexed) else 0
                at, whose = word(a, regs, more), now.get(base) if base else None
                if i.name.startswith("ST"):
                    if at is not None:
                        new[at] = now.get(r, 0) if new.get(at, now.get(r, 0)) == now.get(r, 0) else 0
                    if now.get(r) == 13:
                        new["chain"] = 13
                elif whose == 13:
                    if a.displacement + more == (8 if wide == 8 else 12):
                        then[r] = 14
                elif known := kept.get(at) or (kept.get("chain") if 13 in (r, base) and a.displacement + more == back else 0):
                    then[r] = known
            return then

        def spread(begin: int, start: frozenset[tuple[int, int]], new: dict[Any, int]) -> None:
            before, work = set(out), [(begin, start, -1)]
            ways: dict[int, dict[int, frozenset[tuple[int, int]]]] = {}  # by the instruction before: a way that says something else later replaces what it said
            visits = Counter[int]()
            while work:
                at, state, by = work.pop()
                if at not in f.code or at in before:
                    continue
                visits[at] += 1
                ways.setdefault(at, {})[by] = state
                here = frozenset.intersection(*ways[at].values(), *([out[at]] if visits[at] > 32 else []))
                if here == out.get(at):
                    continue
                out[at] = here
                i = f.code[at]
                then = behind(i, f.regs[at], dict(here), new)
                lost = {r: v for r, v in then.items() if r not in (0, 1, 14, 15)}
                if i.name in LINKS and at in f.calls and (at in f.comes or at not in f.leads):
                    where, link = f.calls[at], i.operands[0][1]
                    did = f.routines.get(where[1], {}).get(link) if where and where[0] == "at" else None
                    if did:
                        lost = {r: v for r, v in then.items() if r not in did[1]}
                    elif where and where[0] == "at":
                        lost = {r: v for r, v in lost.items() if r not in self.changed.get(where[1], ())}
                    work += [(to, frozenset(lost.items()), at) for to in f.comes.get(at, (i.end,))]
                elif not jumps_away(i):
                    work.append((i.end, frozenset((lost if i.name in ("SVC", "PC") else then).items()), at))
                anew = i.name in LINKS and i.operands[0][1] == 14  # a program called inside has a caller of its own
                work += [(to, entry if anew and self.header(to) else frozenset((lost if at in f.calls and i.name not in LINKS else then).items()), at) for to in f.leads.get(at, ())]

        led = {to for ways in (f.leads, f.comes) for places in ways.values() for to in places} | {i.end for i in f.code.values() if not jumps_away(i)}
        rest = sorted((a for a in f.code if a not in begins), key=lambda a: (a in led, a))
        for _ in range(8):
            new = dict[Any, int]()
            out.clear()
            for begin in begins or rest[:1]:
                spread(begin, entry, new)
            for at in rest:
                if at not in out:
                    spread(at, entry if self.header(at) else frozenset(), new)
            if new == kept:
                break
            kept = new
        return out

    # --- what nothing leads to
    def gaps(self) -> list[Start]:
        """Runs of bytes between known instructions that look like code. A register that holds one place all through the section, or on both sides of the gap, is taken for a base."""
        f, s = self.flow, self.s
        out: list[Start] = []
        self.dead = set()
        first, end = s.at, s.at + s.length
        known = bytearray(s.length + 6)  # 1 an instruction, 2 data
        for at, i in f.code.items():
            known[at - first:i.end - first] = b"\1" * i.size
        for a in self.constant:
            if first <= a < end:
                known[a - first] = 2
        for at, uses in f.uses.items():
            for by, length, _ in uses:
                if length == 256 and by in f.code and f.code[by].name in ("TR", "TRT", "TRTR"):
                    continue  # a table of up to 256 bytes: often the program knows that it is shorter
                for a in range(max(at, first), min(at + length, end) if length > 1 else 0):
                    known[a - first] = known[a - first] or 2
        held = [f.regs[at] for at in f.code]
        seen = [Counter(value for regs in held if (value := regs[r]) and value[0] in ("at", "ext")) for r in range(16)]
        one = [next(iter(c)) if len(c) == 1 and 1 < r < 14 else None for r, c in enumerate(seen)]
        order = sorted(f.code)
        pointed = sorted({t for r in self.cells.values() if r.to not in self.names and first <= (t := int.from_bytes(self.text[r.at:r.at + r.length], "big")) < end})
        for t in pointed if f.code else ():
            if not t & 1 and not known[t - first] and (self.header(t) or self.looks(t, known, one[:15] + [("at", t)])):
                out.append((t, one[:15] + [("at", t)], False))
        if out:
            return out

        def called() -> list[Start]:
            """The first place that looks like code among those whose address another section or a table holds."""
            unknown: Registers = [None] * 15
            return [(t, unknown + [("at", t)], False) for t in pointed if not t & 1 and (self.header(t) or self.looks(t, known, unknown + [("at", t)]))][:1]

        if not f.code and first:
            if out := called():
                return out
            self.dead = set()
        at, before = first, 0
        while at < end:
            if known[at - first] or at & 1:
                at += 1
                continue
            if self.header(at, True):
                out.append((at, one[:15] + [("at", at)], False))
                at += 4
                continue
            while before < len(order) and order[before] < at:
                before += 1
            left, right = (f.regs[order[k]] if 0 <= k < len(order) else [None] * 16 for k in (before - 1, before))
            bases = [v or (a if a == b and 1 < r < 14 else None) for r, (v, a, b) in enumerate(zip(one, left, right, strict=True))]
            if not f.code:
                bases = [None] * 16
            # the same bytes read two or four bytes later may make more sense: the better reading is taken
            nothing: Registers = [None] * 16
            for with_ in (bases, nothing):
                tries = [(run, -start) for start in (at, at + 2, at + 4) if start < end and not known[start - first]
                         and (run := self.looks(start, known, with_ if f.code else with_[:15] + [("at", start)]))]
                if tries or not any(bases) or not f.code:
                    break
                self.dead -= set(range(at, at + 5))
            if not f.code:
                self.dead = set()  # another start is another base
            if tries:
                (_, upto), start = max(tries, key=lambda t: (t[0][0], t[1]))
                if not f.code:  # nothing known yet: it is taken for the entry
                    return [(-start, bases[:15] + [("at", -start)], False)]
                out.append((-start, with_, False))
                at = upto
            else:
                same = at
                while same < end and self.text[same] == self.text[at]:
                    same += 1
                at = max(at + 2, same - same % 2 - 6)
        return out or ([] if f.code else called())

    def looks(self, at: int, known: bytearray, bases: Registers) -> tuple[bool, int] | None:
        """Whether something known confirms the run of instructions at `at`, and its end. It must close with a jump or meet known code, and hold nothing odd."""
        text, f, start, first, end = self.text, self.flow, at, self.s.at, self.s.at + self.s.length
        n = odd = good = letters = 0
        regs, been = bases, []
        jump: int | None = None
        while at < end and known[at - first] != 1:
            i = self.at(at)
            been.append(at)
            if i is None and n > 1 and text[at] == 0 and jump and at < jump <= at + 256 and 0 <= jump < end:  # a jump over X'00..', where the program would end on purpose
                at = jump
                continue
            if (i is None or i.name not in ORDINARY or at in self.dead or any(known[at - first:i.end - first])
                    or not n and self.m.hides(at, i.size)):
                self.dead.update(been)  # what runs into this from another start fails as well
                return None
            odd += i.name in SELDOM
            letters += sum(b == 0x40 or 0xC1 <= b <= 0xE9 or b >= 0xF0 for b in text[at:i.end])
            jump = None
            for k, v in i.operands:
                if k == "@":
                    where, _ = address(regs, v)
                    if where is None or where[0] == "ext":
                        continue
                    if where[0] == "is":
                        odd += bool(set("ls") & set(i.facts)) and where[1] not in SYSTEM
                    elif not 0 <= where[1] < len(text):
                        odd += 1
                    else:
                        if set("bk") & set(i.facts) and where[1] not in f.code and any((j := f.code.get(where[1] - back)) and j.size > back for back in (2, 4)):
                            return None  # it would jump into the middle of an instruction: the base is another one
                        good += where[1] in (f.code if set("bk") & set(i.facts) or i.name in LINKS else f.uses)
                        jump = where[1]
                elif k == "j":
                    if v & 1 or not 0 <= v < len(text):
                        return None
                    good, jump = good + (v in f.code or v in f.uses), v
            n += 1
            if n == 1 and (odd or i.name == "SRP") or n > 5 and letters * 10 > 7 * (i.end - start):
                return None
            at = i.end
            if jumps_away(i):
                break
            if i.name in LINKS or i.name == "SVC":
                if i.name in LINKS:
                    where, _ = self.target(i, regs)
                    regs = self.after(i, regs)
                    if where and where[0] == "at" and i.operands[0][1] == 14 and not self.frames and (did := self.routine(where[1], 14, regs)) and did[0]:
                        at += min(did[0])
                regs = self.lost(regs)
                if jump and i.operands[0][1] in (0, 1, 15) and at < jump <= at + 4096:
                    at = jump
            else:
                regs = self.after(i, regs)
        else:
            if at >= end or n < 2:
                return None
        return (good > 0, at) if odd * 8 <= n and (n >= 2 or good) and letters * 10 < 7 * (at - start) else None

    def routines(self, keep: bool) -> None:
        """The registers that a routine inside, called with BAL or BRAS, leaves changed: all that it writes, unless it saves them first. `keep`: only ever add, so that it ends."""
        f = self.flow
        before: Registers = [("is", r) for r in range(16)]

        @functools.cache
        def writes(at: int) -> set[int]:
            return {r for r, v in enumerate(self.after(f.code[at], before)) if v != before[r]}

        for begin in {where[1] for where in f.calls.values() if where and where[0] == "at" and where[1] in f.code}:
            seen, work, changed = set(), [begin], set[int]()
            start = f.code[begin]
            while work and start.name not in ("STM", "STMG") and len(changed) < 16:
                a = work.pop()
                if a in seen or a not in f.code:
                    continue
                seen.add(a)
                i = f.code[a]
                changed |= writes(a)
                work += f.leads.get(a, ())
                if not jumps_away(i):
                    work.append(i.end)
            self.changed[begin] = changed | (self.changed.get(begin, set()) if keep else set())

    def header(self, at: int, strict: bool = False) -> bool:
        """Whether it starts as programs do: it saves the registers, or jumps over its name with register 15. `strict`: and saves them in the caller's area then."""
        i = self.at(at)
        if i is None:
            return False
        if strict:
            if i.name in ("BC", "BRC") and self.header(at):
                to = i.operands[1][1]
                i = self.at(at + to.displacement if i.name == "BC" else to)
            return i is not None and i.name == "STM" and i.operands[0][1] == 14 and (a := i.operands[2][1]).displacement == 12 and a.base == 13
        if i.name in ("BC", "BRC") and i.operands[0][1] == 15:
            to = i.operands[1][1]
            if i.name == "BC":
                return {to.base, to.indexed} == {15, 0} and 4 < to.displacement <= 4096
            return at + 4 < to <= at + 256 and (j := self.at(to)) is not None and j.name in ("STM", "STMG", "BAKR")
        return i.name in ("STM", "STMG", "BAKR")

    def entry(self, at: int) -> bool:
        """Whether a section's start can be code at all: some sections are tables or texts."""
        i = self.at(at)
        if i is None:
            return False
        regs: Registers = [None] * 15 + [("at", at)]
        if self.header(at):
            return True
        self.flow, self.dead = Flow(self.s), set()
        return self.looks(at, bytearray(self.s.length + 6), regs) is not None
    def reckoned(self) -> tuple[Any, ...]:
        return (len(self.stored), sum(map(bool, self.open)), {k: len(v) for k, v in self.changed.items()}, sum(map(len, self.kept.values())), len(self.record))


def follow(m: Module, s: Section) -> Flow:
    one = _Follower(m, s)
    starts: list[Start] = [(at, [None] * 15 + [("at", at)], True) for at in m.entries(s) if not s.common and one.entry(at)]
    starts += [(*x.fill, True) for x in one.frames.values() if x.fill]
    for turn in range(12):  # until the places written and the registers changed are those already reckoned with
        before = one.reckoned()
        one.followed.clear()
        one.flow = Flow(s, kept=one.kept, frames=list(one.frames.values()), record=one.record)
        one.run(starts)
        if one.frames and turn < 8 and before != one.reckoned():
            one.routines(turn > 2)
            continue  # each turn knows more return cells and leads further; what only looks like code waits until they are all known
        for _ in range(8):
            more = [] if s.common else one.gaps()
            if not more:
                break
            one.run(more)
        one.routines(turn > 2)
        one.open = bytearray(map(max, one.open, one.opened(), strict=True))
        if before == one.reckoned():
            break
    found = one.flow  # in the order of the addresses, not in that of the search
    found.back = {a for a in one.returning if a in found.code}
    for (start, link, *_), did in one.followed.items():
        ways = found.routines.setdefault(start, {})
        old = ways.get(link, ((), {}))
        ways[link] = None if did is None or old is None else (tuple(sorted({*old[0], *did[0]})), {**old[1], **did[1]})
    found.code, found.calls = dict(sorted(found.code.items())), dict(sorted(found.calls.items()))
    found.open, found.callers = bytes(one.open), one.callers()
    found.uses, found.outside = {at: sorted(by) for at, by in found.uses.items()}, {at: sorted(by) for at, by in found.outside.items()}
    return found
