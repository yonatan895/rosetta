# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Which bytes of a section are instructions, and what the registers hold there: found by following it from its entries.

A register's value is ("at", offset) for a place in the program, ("is", number), ("ext", name, offset) for a place outside,
("from", offset or (name, offset)) for what stood in a place that changes, or None for unknown. Two ways into one
instruction that disagree make a value unknown, so what is said holds on every way that was seen. By convention, not by
proof: register 15 holds the entry's address, and a program that is called keeps registers 2 to 13."""
from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from rosetta.program_reader import cobol, instructions
from rosetta.program_reader.load_module import Module, Section

type Value = tuple[Any, ...] | None
type Registers = list[Value]
type Start = tuple[int, Registers, bool]  # where to go on, with which registers, and whether an entry leads there

FILE_BLOCK: Final = 88  # bytes of a data control block
COPIES = {"LR", "LGR", "LTR", "LTGR", "LGFR", "LLGTR", "LLGFR"}
WORDS = {"L", "LY", "LG", "LGF", "LLGF", "LLGT", "LT", "LTG", "LRL", "LGRL", "LGFRL", "LLGFRL"}
MOVES = {"BC", "BCR", "BRC", "BRCL"}  # branches with a mask
LINKS = {"BAL", "BALR", "BAS", "BASR", "BRAS", "BRASL", "BASSM"}
ENDS = {"PR", "LPSW", "LPSWE", "BSM"}
NO_RETURN = {3, 7, 13}  # EXIT, XCTL, ABEND
SYSTEM = {16, 76, 536, 540, 544, 548}  # words of low storage that programs read: CVT, TCB, ASCB
ORDINARY = frozenset("""AH AHI AL ALR AP AR BAL BALR BAS BASR BASSM BAKR BC BCR BCT BCTR BRAS BRASL BRC BRCL BRCT BRXH BRXLE BSM BXH BXLE C CDS CH CHI CL CLC CLCL CLI CLM
CLR CP CR CS CVB CVD D DP DR ED EDMK EX EXRL IC ICM IPM L LA LARL LCR LH LHI LM LNR LPR LR LTR M MH MHI MP MR MVC MVCK MVCL MVI MVN MVO MVZ N NC NI NR O OC OI OR PACK PC PR
S SH SL SLA SLDA SLDL SLL SLR SP SPM SR SRA SRDA SRDL SRL SRP ST STC STCK STCM STH STM SVC TM TR TRT TS UNPK X XC XI XR ZAP LAY LG LGR STG LY STY SRST CLST MVST MVCLE LAM STAM LAE
SAC EAR SAR CPYA LGHI LGFR LLGT LLGTR LTGR AGHI AGR SGR LMG STMG LD LE STD STE ADR SDR MDR DDR AD SD MD DD LDR LTDR CDR CD AW SW HDR AE SE ME DE CE LER AER SER SQDR CRJ CIJ CGRJ
CGIJ CLRJ CLIJ LRL STRL LLC LLCR LLH LHY ICY TMLL TMLH TMHH TMHL NILL NILH NILF OILL OILH OILF IILF IILH IILL LGFI LLILF AFI AGFI CFI CLFI SLFI ALFI MSR MS MSFI MVHI MVHHI CHHSI CHSI
CLFHSI MVIY CLIY TMY NIY OIY RISBG LTG CG CGR CLG CLGR STHRL LOCR LOC SRLG SLLG SRAG RLL""".split())  # noqa: SIM905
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


def shifted(value: Value, n: int) -> Value:
    return None if value is None or value[0] == "from" else (*value[:-1], value[-1] + n)


def file_blocks(text: bytes) -> list[int]:
    """Where the program holds a data control block as the DCB macro leaves it: fixed values around a DD name of eight characters."""
    found, mark = [], text.find(b"\0\0\0\1")
    while mark >= 0:
        at = mark - 28  # DCBIOBAD
        block = text[at:at + FILE_BLOCK] if at >= 0 else b""
        if (len(block) == FILE_BLOCK and block[21:24] == b"\0\0\1" and block[48] == 2
                and block[26] in (0x80, 0x40, 0x20, 0x10, 2, 1, 0x41, 0x21, 3)
                and all(b == 0x40 or 0xC1 <= b <= 0xE9 or 0xF0 <= b <= 0xF9 or b in (0x5B, 0x7B, 0x7C, 0) for b in block[40:48])):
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
        return None if value is None or value[0] == "from" else value

    base, index = held(a.base), held(a.indexed)
    loose = None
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
    lengths = [one.length for one in i.addresses]
    if not lengths:
        return i.length
    if n and i.name in ("TR", "TRT", "TRTR"):
        return 256
    return lengths[n] or (lengths[0] if i.name not in ("ED", "EDMK") else 0) or i.length


def jumps_away(i: instructions.Instruction) -> bool:
    """Whether nothing follows this instruction in time."""
    return i.name in MOVES and i.operands[0][1] == 15 and (i.operands[1][0] != "r" or i.operands[1][1] != 0) or i.name in ENDS or i.name == "SVC" and i.operands[0][1] in NO_RETURN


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

    def at(self, n: int) -> instructions.Instruction | None:
        if n not in self.decoded:
            self.decoded[n] = instructions.decode(self.text, n)
        return self.decoded[n]

    # --- values
    def word(self, at: int, length: int = 4) -> Value:
        """What a load finds: the address constant or the number that the binder left there, unless the section writes on it."""
        if at < 0 or at + length > len(self.text) or not self.stored.isdisjoint(range(at, at + length)):
            return None
        for r in (self.cells.get(a) for a in range(at, at + length)):
            if r is not None:
                if r.at + r.length != at + length:
                    return None
                n = int.from_bytes(self.text[r.at:r.at + r.length], "big")
                return ("ext", self.names[r.to], n) if r.to in self.names else ("at", n)
        return ("is", int.from_bytes(self.text[at:at + length], "big", signed=True))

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
            out[r1] = shifted(a, b[1]) if b and b[0] == "is" else shifted(b, a[1]) if a and a[0] == "is" else None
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
            elif where and where[0] == "ext" and not loose and self.frames and name in ("L", "ICM"):
                out[r1] = self.held(*where[1:])
        elif name == "ICM" and second == 7:
            where, loose = address(regs, ops[-1][1])
            out[r1] = ("from", where[1]) if where and where[0] == "at" and not loose and regs[r1] == ("is", 0) else None
        return out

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

    # --- ways
    def go(self, at: int, regs: Registers, sure: bool, source: int | None = None) -> None:
        f = self.flow
        if source is not None:
            f.targets.setdefault(at, set()).add(source)
            f.leads.setdefault(source, set()).add(at)
        if not self.s.holds(at) or at & 1:
            return
        old = f.regs.get(at)
        new = list(regs) if old is None else [a if a == b else None for a, b in zip(old, regs, strict=True)]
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
            if i is None or not self.constant.isdisjoint(range(at, i.end)) and not (i.name in LINKS or "b" in i.facts):
                f.sure.discard(at)
                f.code.pop(at, None)
                continue
            f.code[at] = i
            self.note(i, regs)
            if sure:
                self.keep(i, regs)
            if (stm := self.saved(i, regs)) is not None and stm not in f.regs:
                continue  # it is reached again when the STM is
            if i.name in LINKS:
                self.link(i, regs, sure)
            elif i.name in MOVES or "b" in i.facts:
                self.branch(i, regs, sure)
            elif i.name in ("EX", "EXRL"):
                self.execute(i, regs, sure)
            elif not jumps_away(i):
                self.go(i.end, self.lost(regs) if i.name in ("SVC", "PC") else self.after(i, regs), sure)

    @staticmethod
    def target(i: instructions.Instruction, regs: Registers) -> tuple[Value, int | None]:
        """Where a branch or an EXECUTE goes, as `address` gives it."""
        kind, value = i.operands[-1]
        if kind == "@":
            return address(regs, value)
        return (("at", value) if kind == "j" else regs[value] if value else None), None

    def link(self, i: instructions.Instruction, regs: Registers, sure: bool) -> None:
        """A branch that keeps the address behind it: a call, a jump over a list of parameters, or only that address."""
        f, out = self.flow, self.after(i, regs)
        if i.operands[-1] == ("r", 0):  # only the address is wanted
            self.go(i.end, out, sure)
            return
        where, _ = self.target(i, regs)
        f.calls[i.at] = where
        register, changed = i.operands[0][1], set[int]()
        if where and where[0] == "at":
            self.go(where[1], out, sure, i.at)
            if register in (0, 1, 15) and i.end < where[1] <= i.end + 4096:
                return  # it jumps over a list of parameters
            if register not in (0, 1, 15) and not (register == 14 and i.operands[-1] == ("r", 15)):
                changed = self.changed.get(where[1], changed)
        if cobol.stops_run(where):
            return
        out = self.lost(out, changed)
        if self.frames and where and where[0] == "from":
            block = where[1][0] if isinstance(where[1], tuple) else next((b for b in self.blocks if b <= where[1] < b + 0x100), None)
            out[1] = (self.record.get(block) or ("from", (block, "record"))) if block else None
        self.go(i.end, out, sure)

    def branch(self, i: instructions.Instruction, regs: Registers, sure: bool) -> None:
        f, out = self.flow, self.after(i, regs)
        where, loose = self.target(i, regs)
        if where and where[0] == "at" and not (i.name in MOVES and i.operands[0][1] == 0):
            if loose:
                self.table(i, where[1], out, sure)
            else:
                self.go(where[1], out, sure, i.at)
        elif where and where[0] == "from" and isinstance(where[1], tuple):  # the end of a PERFORMed paragraph: back to all that called it
            self.waiting.setdefault(where[1], set()).add(i.at)
            for back in self.kept.get(where[1], ()):
                if back and back[0] == "at":
                    self.go(back[1], out, sure, i.at)
        leaves = where and (where[0] == "ext" or where[0] == "at" and self.m.section_at(where[1]) is not self.s)
        behind = regs[14]
        if leaves and jumps_away(i) and behind and behind[0] == "at" and i.operands[-1][1] != 14:
            f.calls[i.at] = where  # a call whose return address was loaded
            frame = self.frames.get(behind[1])
            self.go(behind[1], frame.regs if frame else self.lost(regs), sure, i.at)
        if not jumps_away(i):
            self.go(i.end, out, sure)

    def execute(self, i: instructions.Instruction, regs: Registers, sure: bool) -> None:
        f, out = self.flow, self.after(i, regs)
        where, loose = self.target(i, regs)
        if where and where[0] == "at" and not loose and (run := self.at(where[1])):
            at = where[1]
            f.regs[at] = [a if a == b else None for a, b in zip(f.regs.get(at, regs), regs, strict=True)]
            f.code[at] = run
            if sure:
                f.sure.add(at)
            f.targets.setdefault(at, set()).add(i.at)
            self.note(run, regs)
            out = self.lost(regs) if run.name == "SVC" else self.after(run, regs)
        self.go(i.end, out, sure)

    def table(self, i: instructions.Instruction, at: int, regs: Registers, sure: bool) -> None:
        """An indexed branch into a run of unconditional branches."""
        for n in range(at, min(at + 1024, len(self.text) - 3), 4):
            j = self.at(n)
            if j is None or j.name not in ("BC", "BRC") or j.operands[0][1] != 15:
                break
            self.go(n, regs, sure, i.at)

    def note(self, i: instructions.Instruction, regs: Registers) -> None:
        """Remember which places of the program an instruction reads and writes."""
        if not set("ls") & set(i.facts) or i.name in ("EX", "EXRL"):
            return
        operands = [(k, v) for k, v in i.operands if k == "@" or k == "j" and not set("bk") & set(i.facts)]
        for n, (k, v) in enumerate(operands):
            where, loose = (("at", v), None) if k == "j" else address(regs, v)
            if where is None or where[0] not in ("at", "ext") or where[0] == "at" and not 0 <= where[1] < len(self.text):
                continue
            length = span(i, n)
            if i.name in ("STM", "LM", "STMG", "LMG"):
                length = ((i.operands[1][1] - i.operands[0][1]) % 16 + 1) * (8 if i.name.endswith("G") else 4)
            writes = "s" in i.facts and n == 0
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
            for _, length, _ in uses:
                for a in range(max(at, first), min(at + length, end) if length > 1 else 0):
                    known[a - first] = known[a - first] or 2
        held = [f.regs[at] for at in f.code]
        seen = [Counter(value for regs in held if (value := regs[r]) and value[0] in ("at", "ext")) for r in range(16)]
        one = [next(iter(c)) if len(c) == 1 and 1 < r < 14 else None for r, c in enumerate(seen)]
        order = sorted(f.code)
        pointed = sorted({t for r in self.cells.values() if r.to not in self.names and first <= (t := int.from_bytes(self.text[r.at:r.at + r.length], "big")) < end})
        for t in pointed:
            if not t & 1 and not known[t - first] and self.looks(t, known, one[:15] + [("at", t)]):
                out.append((t, one[:15] + [("at", t)], False))
        at, before = first, 0
        while at < end:
            if known[at - first] or at & 1:
                at += 1
                continue
            while before < len(order) and order[before] < at:
                before += 1
            left, right = (f.regs[order[k]] if 0 <= k < len(order) else [None] * 16 for k in (before - 1, before))
            bases = [v or (a if a == b and 1 < r < 14 else None) for r, (v, a, b) in enumerate(zip(one, left, right, strict=True))]
            # the same bytes read two or four bytes later may make more sense: the better reading is taken
            tries = [(run, -start) for start in (at, at + 2, at + 4) if start < end and not known[start - first] and (run := self.looks(start, known, bases))]
            if tries:
                (_, upto), start = max(tries, key=lambda t: (t[0][0], t[1]))
                out.append((-start, bases, False))
                at = upto
            else:
                same = at
                while same < end and self.text[same] == self.text[at]:
                    same += 1
                at = max(at + 2, same - same % 2 - 6)
        return out

    def looks(self, at: int, known: bytearray, bases: Registers) -> tuple[bool, int] | None:
        """Whether something known confirms the run of instructions at `at`, and its end. It must close with a jump or meet known code, and hold nothing odd."""
        text, f, start, first, end = self.text, self.flow, at, self.s.at, self.s.at + self.s.length
        n = odd = good = letters = 0
        regs, been = bases, []
        while at < end and known[at - first] != 1:
            i = self.at(at)
            been.append(at)
            if i is None or i.name not in ORDINARY or at in self.dead or any(known[at - first:i.end - first]):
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
                        good += where[1] in (f.code if set("bk") & set(i.facts) or i.name in LINKS else f.uses)
                        jump = where[1]
                elif k == "j":
                    if v & 1 or not 0 <= v < len(text):
                        return None
                    good, jump = good + (v in f.code or v in f.uses), v
            n += 1
            if n == 1 and odd or n > 5 and letters * 10 > 7 * (i.end - start):
                return None
            at = i.end
            if jumps_away(i):
                break
            if i.name in LINKS or i.name == "SVC":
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
        for where in f.calls.values():
            if where is None or where[0] != "at" or where[1] not in f.code:
                continue
            seen, work, changed = set(), [where[1]], set()
            start = f.code[where[1]]
            while work and start.name not in ("STM", "STMG"):
                a = work.pop()
                if a in seen or a not in f.code:
                    continue
                seen.add(a)
                i = f.code[a]
                before: Registers = [("is", r) for r in range(16)]
                changed |= {r for r, v in enumerate(self.after(i, before)) if v != before[r]}
                work += f.leads.get(a, ())
                if not jumps_away(i):
                    work.append(i.end)
            self.changed[where[1]] = changed | (self.changed.get(where[1], set()) if keep else set())

    def entry(self, at: int) -> bool:
        """Whether a section's start can be code at all: some sections are tables or texts."""
        i = self.at(at)
        if i is None:
            return False
        regs: Registers = [None] * 15 + [("at", at)]
        if i.name in ("STM", "STMG", "BAKR") or i.name == "BC" and i.operands[0][1] == 15 and (w := address(regs, i.operands[1][1])[0]) and w[0] == "at" and at < w[1] <= at + 4096:
            return True
        self.flow, self.dead = Flow(self.s), set()
        return self.looks(at, bytearray(self.s.length + 6), regs) is not None
    def reckoned(self) -> tuple[Any, ...]:
        return (len(self.stored), {k: len(v) for k, v in self.changed.items()}, sum(map(len, self.kept.values())), len(self.record))


def follow(m: Module, s: Section) -> Flow:
    one = _Follower(m, s)
    starts: list[Start] = [(at, [None] * 15 + [("at", at)], True) for at in m.entries(s) if not s.common and one.entry(at)]
    starts += [(*x.fill, True) for x in one.frames.values() if x.fill]
    for turn in range(12):  # until the places written and the registers changed are those already reckoned with
        before = one.reckoned()
        one.flow = Flow(s, kept=one.kept, frames=list(one.frames.values()), record=one.record)
        one.run(starts)
        for _ in range(8):
            more = [] if s.common else one.gaps()
            if not more:
                break
            one.run(more)
        one.routines(turn > 2)
        if before == one.reckoned():
            break
    found = one.flow  # in the order of the addresses, not in that of the search
    found.code, found.calls = dict(sorted(found.code.items())), dict(sorted(found.calls.items()))
    found.uses, found.outside = {at: sorted(by) for at, by in found.uses.items()}, {at: sorted(by) for at, by in found.outside.items()}
    return found
