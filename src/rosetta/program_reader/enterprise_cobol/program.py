# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""One compiled COBOL program in a module: its head, its tables, its data areas and files."""

from __future__ import annotations

import bisect
from typing import TYPE_CHECKING, Any

from rosetta.program_reader.enterprise_cobol import disasm
from rosetta.program_reader.enterprise_cobol.limit import Limit
from rosetta.program_reader.enterprise_cobol.module import ebc, u16, u32

if TYPE_CHECKING:
    from rosetta.program_reader.enterprise_cobol.module import Module
    from rosetta.program_reader.enterprise_cobol.values import Expr

HEAD_LE = bytes.fromhex("47F0F02800C3C5C5")  # COBOL/370 to Enterprise COBOL 4
LINKAGE = bytes.fromhex("90ECD00C4110F03898EFF04C")  # saves the registers and calls the start routine

# signature bytes as the Programming Guide of Enterprise COBOL numbers them: byte -> names of bits 0 to 7
OPTIONS = {
    1: ("ADV", "APOST", "DATA(31)", "DECK", "DUMP", "DYNAM", "FASTSRT", ""),
    2: ("LIB", "LIST", "MAP", "NUM", "OBJECT", "OFFSET", "OPTIMIZE", "OUTDD"),
    3: ("NUMPROC(PFD)", "RENT", "", "SEQUENCE", "", "SOURCE", "SSRANGE", "TERM"),
    4: ("TEST", "TRUNC(STD)", "WORD", "VBREF", "XREF", "ZWB", "NAME", ""),
    5: ("", "NUMCLS(ALT)", "DBCS", "AWO", "TRUNC(BIN)", "ADATA", "CURRENCY", ""),
    27: ("PGMNAME(LONGUPPER)", "PGMNAME(LONGMIXED)", "DLL", "EXPORTALL", "", "ARITH(EXTEND)", "THREAD", ""),
}
USES = {
    6: ("QSAM", "VSAM sequential", "VSAM indexed", "VSAM relative", "CODE-SET", "spanned records", "PIC G or N", "OCCURS DEPENDING ON"),
    7: (
        "SYNCHRONIZED",
        "JUSTIFIED",
        "POINTER",
        "complex OCCURS DEPENDING ON",
        "external floating point",
        "internal floating point",
        "line-sequential",
        "PROCEDURE-POINTER",
    ),
    8: ("FILE STATUS", "RERUN", "UPSI", "", "", "", "", ""),
}
VERBS = {
    9: ("ACCEPT", "ADD", "ALTER", "CALL", "CANCEL", "", "CLOSE", ""),
    10: ("COMPUTE", "", "DELETE", "", "DISPLAY", "DIVIDE", "", ""),
    11: ("", "END-PERFORM", "ENTER", "ENTRY", "EXIT", "EXEC", "GO TO", "IF"),
    12: ("INITIALIZE", "INVOKE", "INSPECT", "MERGE", "MOVE", "MULTIPLY", "OPEN", "PERFORM"),
    13: ("READ", "", "RELEASE", "RETURN", "REWRITE", "SEARCH", "", "SET"),
    14: ("SORT", "START", "STOP", "STRING", "SUBTRACT", "", "", "UNSTRING"),
    15: ("USE", "WRITE", "CONTINUE", "END-ADD", "END-CALL", "END-COMPUTE", "END-DELETE", "END-DIVIDE"),
    16: ("END-EVALUATE", "END-IF", "END-MULTIPLY", "END-READ", "END-RETURN", "END-REWRITE", "END-SEARCH", "END-START"),
    17: ("END-STRING", "END-SUBTRACT", "END-UNSTRING", "END-WRITE", "GOBACK", "EVALUATE", "", "SERVICE"),
    18: ("END-INVOKE", "END-EXEC", "XML", "END-XML", "", "", "", ""),
}
ELSE = {
    21: (
        "hex literal",
        "altered GO TO",
        "I-O ERROR declarative",
        "DECIMAL-POINT IS COMMA",
        "DEBUGGING declarative",
        "segmentation",
        "OPEN EXTEND",
        "EXIT PROGRAM",
    ),
    22: ("CALL literal", "CALL identifier", "CALL ON OVERFLOW", "CALL LENGTH OF", "CALL ADDRESS OF", "CLOSE REEL", "exponentiation", "floating point"),
    23: ("COPY", "BASIS", "DBCS name", "shift-out/in", "", "", "", ""),
    24: ("DBCS literal", "REPLACE", "reference modification", "nested program", "INITIAL", "COMMON", "OPTIONAL", "EXTERNAL"),
    25: ("GLOBAL", "RECORD IS VARYING", "", "", "", "intrinsic function", "Z literal", "RECURSIVE"),
}


def bits(table: dict[int, Expr], sig: dict[int, int]) -> list[str]:
    out = []
    for n, names in sorted(table.items()):
        if n in sig:
            out += [names[i] for i in range(8) if sig[n] & 0x80 >> i and names[i]]
    return out


class Area:
    def __init__(self, index: int, flag: int, length: int) -> None:
        self.index, self.flag, self.length = index, flag, length
        self.name = ""


class File:
    front: Any
    access: Any
    area: Any
    at: Any
    cell: Any
    dd: Any
    flags: Any
    keys: Any
    kind: Any
    longest: Any
    more: bool  # it names a field whose use is not known here: a relative key, a second status
    name: Any
    number: Any
    recfm: Any
    record: Any
    status: Any
    depending: Any = None  # RECORD VARYING DEPENDING ON: (area, offset, length)


class Program:
    words: dict[int, Any]
    cells: dict[int, Expr]
    control: dict[int, File]
    linkage: dict[int, int]
    sig: dict[int, int]
    using: dict[int, int]
    record: dict[int, tuple[File, int]]
    blw: int
    bll0: int
    cgt: int
    code: int
    end: int
    init: int
    main: int
    pgt: Any
    special: int
    stack: int
    word_of_length: int
    ws: int
    areas: list[Area]
    files: list[File]
    bodies: list[bytearray]
    tables: list[tuple[int, int]]

    def __init__(self, module: Module, base: int) -> None:
        self.m, self.base = module, base
        self.t = module.text
        self.gaps: list[Any] = []  # what could not be read: said, never left out
        self.kind, self.name, self.compiler, self.release, self.compiled = "?", "?", "COBOL", "?", "?"
        self.options: list[str]
        self.uses: list[str]
        self.verbs: list[str]
        self.other: list[str]
        self.options, self.uses, self.verbs, self.other, self.n_data, self.n_proc = [], [], [], [], 0, 0
        self.still: dict[int, tuple[int, int]] = {}  # without RENT: from where to where an area can stand in the module
        self.begin: list[int] = []  # and where each of them begins
        self.fault: Any = None  # why the program could not be opened
        self.limit = Limit()

    @property
    def optimized(self) -> bool:
        return "OPTIMIZE" in self.options

    def word(self, o: int) -> int:
        return u32(self.t, o)

    def lead(self, w: int) -> tuple[Any, int]:
        """(area, offset) of a place in the module: without RENT the TGT and the areas behind it stand there and change; 'M' is all that stays as it is"""
        if not self.begin or not self.init <= w < self.still[1][1]:
            return "M", w
        i = bisect.bisect_right(self.begin, w)
        return i, w - (self.begin[i - 1] if i else self.init)

    def halfword(self, o: int) -> int:
        return u16(self.t, o)


HEAD = 0xB0  # bytes of the fixed part in front of the program's name


def begins(t: bytes | bytearray, o: int) -> bool:
    """Does a program of the COBOL compilers for the Language Environment begin at o?"""
    return t[o : o + 8] == HEAD_LE and t[o + 0x14 : o + 0x16] == b"\x98\xce" and t[o + 0x28 : o + 0x34] == LINKAGE


def opened(module: Module, o: int, base: int | None = None) -> Program:
    """The program whose head stands at o; base: from where its offsets are told, if not from its head."""
    p = Program(module, o if base is None else base)
    parts = le_program
    try:
        parts(p, o)
    except (IndexError, KeyError, ValueError, TypeError) as e:
        p.fault = f"damaged, or a layout that this reader does not know ({type(e).__name__})"
    return p


def signature(p: Program, first1: int, count: int, first24: int) -> None:
    """Bytes 1 to 23 stand together, then the two numbers of statements, then bytes 24 to 27."""
    t = p.t
    sig = {i: t[first1 + i - 1] for i in range(1, 24)}
    if first24:
        sig.update({24 + i: t[first24 + i] for i in range(4)})
    p.sig = sig
    p.options, p.uses, p.verbs, p.other = bits(OPTIONS, sig), bits(USES, sig), bits(VERBS, sig), bits(ELSE, sig)
    p.n_data, p.n_proc = p.word(count), p.word(count + 4)


def le_program(p: Program, b: int) -> None:
    t = p.t
    h = b + 0x60
    p.kind = "LE"
    p.name = ebc(t[b + 0xAE : b + 0xAE + min(p.halfword(b + 0xAC), 30)]).strip()
    p.compiled = ebc(t[h + 8 : h + 22])
    p.release = ".".join(str(int(ebc(t[h + 22 + i : h + 24 + i]))) for i in (0, 2, 4))
    p.compiler = {"1": "COBOL for MVS & VM", "2": "COBOL for OS/390 & VM"}.get(p.release[0], "Enterprise COBOL for z/OS")
    signature(p, b + 0x84, b + 0x9C, b + 0xA4)
    p.stack = p.word(b + 8)
    p.main = p.word(b + 0x4C)
    p.init = p.word(b + 0x40)
    p.end = p.init
    if ebc(t[p.init + 0x48 : p.init + 0x4C]) == "3TGT":
        still(p)
    else:
        storage(p)
    p.pgt = p.cells[0xE8][1]
    if not b < p.pgt <= p.main < p.end < len(t):
        raise ValueError("order of the parts")
    tables(p)
    cells(p)


def tables(p: Program) -> None:
    """The addresses among the program's constants: first the constants themselves (p.cgt), then the code, 4 K after 4 K (p.code: its start)."""
    p.tables = [(o, p.word(o)) for o in range(p.pgt, p.main, 4) if o in p.m.relocs and p.pgt <= p.word(o) < p.end]
    p.cgt = p.tables[0][1] if p.tables else p.pgt
    p.code = p.tables[1][1] if len(p.tables) > 1 else p.main


def cells(p: Program) -> None:
    """What each address cell of the TGT leads to: WORKING-STORAGE, items of the LINKAGE SECTION, records of files, control blocks of files."""
    p.blw = c = 0x12C if p.cells.get(0x12C, (0, 1))[1] == 0 else 0x128  # one word earlier in COBOL for MVS & VM
    p.ws, p.special = p.cells[c][0], p.cells[c - 4][0]
    while p.cells.get(c, (None,))[0] == p.ws and p.cells[c][1] == c - p.blw << 10:
        c += 4
    p.bll0 = c + 0x12C - p.blw
    p.files, p.record, p.control = [], {}, {}
    for cell, (a, off) in sorted(p.cells.items()):
        if isinstance(a, int) and a and not off and p.words[a].get(0xA4, ("",))[0] == "M" and ebc(p.t[p.words[a][0xA4][1] : p.words[a][0xA4][1] + 3]) == "FIB":
            f = file(p, p.words[a][0xA4][1])
            f.cell, f.area = cell, a
            p.files.append(f)
            p.control[a] = f
    owners = {f.record[0]: f for f in p.files if f.record}
    for cell in sorted(owners):
        f, c = owners[cell], cell
        while c == cell or c in p.cells and p.cells[c][0] == p.cells.get(cell, (None,))[0] and c not in owners:
            p.record[c] = (f, (c - cell) << 10)
            c += 4
    first = min(list(p.record) + [f.cell for f in p.files] + [p.word_of_length])
    if first > 0x40000:
        raise ValueError("table of addresses without an end")
    p.linkage = {c: (c - p.bll0) // 4 for c in range(p.bll0 + 4, first, 4) if c not in p.cells}


def locator(p: Program, o: int) -> tuple[int, int, int]:
    """Six bytes that name a field: kind of base, cell, offset."""
    return p.halfword(o + 2), p.halfword(o + 4), p.halfword(o)


def file(p: Program, o: int) -> File:
    """What the compiler wrote down about a file."""
    t = p.t
    f = File()
    f.at = o
    f.number = p.halfword(o + 3)
    f.dd = ebc(t[o + 6 : o + 14]).strip()
    f.name = ebc(t[o + 0x82 : o + 0xA0]).strip()
    f.flags = bytes(t[o + 14 : o + 24])
    f.longest = p.word(o + 0x1C)  # as LRECL in the DCB; the record of the program is without the length in front of it and the byte for the printer
    f.recfm = "".join(w for bit, w in ((0x80, "F"), (0x40, "V"), (0x10, "B"), (0x04, "A")) if f.flags[8] & bit)
    f.record = f.status = None
    f.keys = []
    if o + 0x50 in p.m.relocs:
        for i in range(min(p.halfword(o + 0x26), 20)):
            k = p.word(o + 0x50) + i * p.halfword(o + 0x28)
            if k + 4 in p.m.relocs:
                f.keys.append((p.halfword(k),) + locator(p, p.word(k + 4))[:2])
    f.kind = {0x84: "sequential", 0x48: "indexed"}.get(f.flags[1])
    f.access = {0x80: "sequential", 0x40: "random", 0x20: "dynamic"}.get(f.flags[2])
    if o + 0x38 in p.m.relocs:
        c, off, _kind = locator(p, p.word(o + 0x38))
        f.record = (c, off)
    if o + 0x3C in p.m.relocs:
        c, off, _kind = locator(p, p.word(o + 0x3C))
        f.status = (c, off)
    f.more = any(o + d in p.m.relocs for d in range(0x40, 0xA0, 4) if d != 0x50)
    return f


def still(p: Program) -> None:
    """Without RENT the storage stands in the module behind the code, its addresses filled in: the TGT first, then what the cells of the TGT lead to."""
    tgt, s = p.init, p.m.section_at(p.init)
    end = s.start + s.length if s else 0
    words = {o: p.word(o) for o in sorted(p.m.relocs) if tgt <= o < end and o not in p.m.names}
    starts, last = set(), end
    for o, w in words.items():
        if tgt + 0x120 <= o < last and o < w < end:
            last = min(last, w)
            if words.get(o - 4, 0) + 4096 != w:  # else the next 4 K of the same area
                starts.add(w)
    p.begin = sorted(starts)
    p.still = {i + 1: (o, end) for i, o in enumerate(p.begin)}
    p.words = {i: {} for i in range(len(p.begin) + 1)}
    for o, w in words.items():
        area, off = p.lead(o)
        p.words[area][off] = p.lead(w)
    p.cells, p.word_of_length = p.words[0], last - tgt


def storage(p: Program) -> None:
    """The block before the first entry: list of areas, first image of the TGT, routine that fills in the addresses.

    p.areas: the areas the runtime gets for the program, p.cells: {offset in the TGT: (area or 'M' for the module, offset)}"""
    t, ib = p.t, p.init
    first, code, image = p.word(ib), p.word(ib + 4), p.word(ib + 8)
    count = p.halfword(first + 4)
    p.word_of_length = p.word(first + 22)
    p.areas = [Area(i, t[first + 21 + 5 * i], u32(t, first + 22 + 5 * i)) for i in range(count)]
    reg = {i: ("?", i) for i in range(16)}
    reg[3] = ("M", image)
    reg[2] = ("LIST", 0)
    mem: dict[int, Any] = {i: {} for i in range(count)}  # words of the areas that hold addresses
    room, body = 0x1000000, []
    for a in p.areas:  # what the areas hold at the start, as far as it is of any size to look at
        body.append(bytearray(a.length if a.length < min(room, 0x100000) else 0))
        room -= len(body[-1])
    p.bodies, p.words = body, mem
    pc, steps = code, 0

    def ea(b: int, d: int, x: int = 0) -> Expr:
        base = reg[b] if b else (reg[x] if x else ("N", 0))
        if b and x:
            base = (base[0], base[1] + reg[x][1])
        return base[0], base[1] + d

    while steps < 200000:
        steps += 1
        k = disasm.one(p.m, pc)
        if k is None:
            p.gaps.append(f"routine that fills in the addresses: stopped at {pc:X}")
            break
        nxt = pc + k.size
        op = k.op
        if op in ("STM", "LM"):
            pass
        elif op == "LR":
            reg[k.r1] = reg[k.r2]
        elif op == "LA":
            reg[k.r1] = ea(k.b2, k.d2, k.x)
        elif op == "L":
            r, o = ea(k.b2, k.d2, k.x)
            if r == "LIST":
                reg[k.r1] = (o // 4, 0)
            elif r == "M":
                reg[k.r1] = ("M", p.word(o)) if o in p.m.relocs else ("N", p.word(o))
            else:
                reg[k.r1] = mem.get(r, {}).get(o, ("?", 0))
        elif op == "ST":
            r, o = ea(k.b2, k.d2, k.x)
            mem.setdefault(r, {})[o] = reg[k.r1]
        elif op in ("A", "AH", "S", "SH"):
            r, o = ea(k.b2, k.d2, k.x)
            v = (p.word(o) if len(op) == 1 else p.halfword(o)) if r == "M" else 0
            reg[k.r1] = (reg[k.r1][0], reg[k.r1][1] + (v if op[0] == "A" else -v))
        elif op == "MVC":
            r, o = ea(k.b1, k.d1)
            r2, o2 = ea(k.b2, k.d2)
            if r2 == "M" and isinstance(r, int) and o >= 0 and o + k.l1 <= len(body[r]):
                body[r][o : o + k.l1] = t[o2 : o2 + k.l1]
                for i in range(k.l1):
                    if o2 + i in p.m.relocs:
                        mem[r][o + i] = ("M", p.word(o2 + i))
        elif op in ("BASR", "BALR") and k.r2 == 0:
            reg[k.r1] = ("M", nxt)
        elif op == "BCTR":
            reg[k.r1] = (reg[k.r1][0], reg[k.r1][1] - 1)
            if k.r2 and reg[k.r1][1]:
                nxt = reg[k.r2][1]
        elif op == "BCR" and k.r1 == 15:
            break
        else:
            p.gaps.append(f"routine that fills in the addresses: {pc:X} {k.text()} not followed")
        pc = nxt
    p.cells = mem[0]
