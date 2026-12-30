# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a program of IBM's COBOL compilers before version 5 says of itself: when it was compiled, with which options, which verbs its source used;
and where it keeps its things while it runs.

The layout is IBM's: Enterprise COBOL for z/OS V4.2 Programming Guide, "Reading LIST output" (program initialization code, the tables of
signature information bytes, the maps of the TGT and the DSA). What the book leaves open (where the constants lie, where the image of the TGT) was
seen the same in 35 programs of six releases from 1.2 to 4.2; `frame` believes it only where the module confirms it."""
from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rosetta.program_reader import bounds
from rosetta.program_reader.load_module import Module, ebcdic

if TYPE_CHECKING:
    from rosetta.program_reader.flow import Flow, Registers, Value

START, DATA_AREA, CONSTANTS = 0x4C, 0x40, 0xFC  # from the entry: address of the PROCEDURE DIVISION's code; of the TGT or of the DAB; the PGT itself
WORKING_MAX, FILES_MAX = 128 << 20, 1000  # a length that stands in the program is not believed beyond this
LONG = f"the rest of a DISPLAY, OPEN or CLOSE with more than {bounds.LIST} items"
VECTOR, BASES, BLW, WORKING, TGT_EYE = 0x5C, 0x124, 0x12C, 0x114, "3TGT".encode("cp037")  # in the TGT: the address of COBVEC, the first cell that is a base, the cells for WORKING-STORAGE; its address; the mark at +48

# byte of the information: the names of its bits from the left; "on/off" where the absence says something too, "" where the bit is not used
OPTIONS = {
    1: "ADV/NOADV,APOST/QUOTE,DATA(31)/DATA(24),DECK,DUMP,DYNAM/NODYNAM,FASTSRT,",
    2: "LIB,LIST,MAP,NUM,OBJ,OFFSET,OPTIMIZE/NOOPTIMIZE,OUTDD other than SYSOUT",
    3: "NUMPROC(PFD),RENT/NORENT,,SEQUENCE,,SOURCE,SSRANGE/NOSSRANGE,TERM",
    4: "TEST,TRUNC(STD),WORD,VBREF,XREF,ZWB,NAME,",
    5: "NUMPROC(MIG),NUMCLS(ALT),DBCS,AWO,TRUNC(BIN),,CURRENCY,class",
    26: "RMODE(ANY)/RMODE(24),,,,OPT(FULL),INTDATE(LILIAN),TEST(SEPARATE),",
    27: "PGMNAME(LONGUPPER),PGMNAME(LONGMIXED),DLL,EXPORTALL,DATEPROC,ARITH(EXTEND)/ARITH(COMPAT),THREAD,",
    28: "SQL,CICS,MDECK,SQLCCSID,,XMLPARSE(XMLSS),BLOCK0,",
}
DATA = {
    6: "QSAM file,VSAM sequential file,VSAM indexed file,VSAM relative file,CODE-SET,spanned records,DBCS items,OCCURS DEPENDING ON",
    7: "SYNCHRONIZED,JUSTIFIED,POINTER items,complex OCCURS DEPENDING ON,external floating point,internal floating point,line-sequential file,procedure or function pointer",
    8: "FILE STATUS,RERUN,UPSI,,,,,",
}
VERBS = {
    9: "ACCEPT,ADD,ALTER,CALL,CANCEL,,CLOSE,",
    10: "COMPUTE,,DELETE,,DISPLAY,DIVIDE,,",
    11: ",,ENTER,ENTRY,EXIT,EXEC,GO TO,IF",
    12: "INITIALIZE,INVOKE,INSPECT,MERGE,MOVE,MULTIPLY,OPEN,PERFORM",
    13: "READ,,RELEASE,RETURN,REWRITE,SEARCH,,SET",
    14: "SORT,START,STOP,STRING,SUBTRACT,,,UNSTRING",
    15: "USE,WRITE,CONTINUE,,,,,",
    17: ",,,,GOBACK,EVALUATE,,SERVICE",
    18: ",,XML,,,,,",
    21: "hexadecimal literal,altered GO TO,I-O ERROR declarative,LABEL declarative,DEBUGGING declarative,segmentation,OPEN EXTEND,EXIT PROGRAM",
    22: "CALL literal,CALL identifier,CALL ON OVERFLOW,CALL with LENGTH OF,CALL with ADDRESS OF,CLOSE REEL,exponentiation,floating point",
    23: "COPY,BASIS,,,,,,",
    24: "DBCS literal,REPLACE,reference modification,nested program,INITIAL,COMMON,SELECT OPTIONAL,EXTERNAL",
    25: "GLOBAL,RECORD VARYING,,,,intrinsic function,,",
    29: "object-oriented syntax,FUNCTION RANDOM,NATIONAL data,,,,,",
}


def described(text: bytes, at: int) -> list[str]:
    """What the program whose entry is at `at` says of itself, a line each; nothing when what stands there is not of this compiler."""
    b = text[at:at + 0xB6]
    if len(b) < 0xB6 or b[:2] != b"\x47\xf0" or b[5:8] != b"\xc3\xc5\xc5" or b[0x15] != 0xCE:
        return []
    said = ebcdic(b[0x68:0x7C])
    if not said.isdigit() or said[14:16] not in ("03", "04"):
        return []
    info = {0: 0} | {n: b[0x84 + n - 1] for n in range(1, 24)} | {n: b[0xA4 + n - 24] for n in range(24, 28)} | {28: b[0x80], 29: b[0x81]}

    def names(table: dict[int, str]) -> list[str]:
        out = []
        for n, bits in table.items():
            for k, name in enumerate(bits.split(",")):
                on, _, off = name.partition("/")
                out.append(on if info[n] >> 7 - k & 1 else off)
        return [x for x in out if x]

    options = names(OPTIONS)
    if not {"TRUNC(STD)", "TRUNC(BIN)"} & set(options):
        options.append("TRUNC(OPT)")
    if not {"NUMPROC(PFD)", "NUMPROC(MIG)"} & set(options):
        options.append("NUMPROC(NOPFD)")
    length = min(int.from_bytes(b[0xAC:0xAE], "big"), 160)
    program = ebcdic(text[at + 0xAE:at + 0xAE + length])
    compiled = f"{said[:4]}-{said[4:6]}-{said[6:8]} {said[8:10]}:{said[10:12]}:{said[12:14]}"
    release = ".".join(str(int(said[k:k + 2])) for k in (14, 16, 18))
    data, procedure = int.from_bytes(b[0x9C:0xA0], "big"), int.from_bytes(b[0xA0:0xA4], "big")
    return [
        f"COBOL program {program} at {at:06X}: compiled {compiled} by Enterprise COBOL {release}; {data} data and {procedure} procedure statements.",
        f" options: {' '.join(options)}",
        f" data: {', '.join(names(DATA)) or 'nothing special'}",
        f" verbs in the source: {', '.join(names(VERBS))}",
    ]


# The run-time routines have no names in a module, only places in the table COBVEC. The book names one of them, IGZCDSP; the others were told from
# programs whose source is known: as often as the source says the verb, the module calls the place.
VERB = {0x2C: "DISPLAY", 0x98: "STRING", 0x1E4: "OPEN or CLOSE", 0xB4: "long division", 0xC0: "exponentiation", 0x1F0: "SORT", 0x218: "CLOSE", 0x224: "STOP RUN", 0x22C: "OPEN"}
FILE_VERB = {0x3C: "READ", 0x40: "WRITE", 0x44: "REWRITE", 0x4C: "START", 0x50: "DELETE"}  # places in a file's block (FCB)
FIB = "FIB".encode("cp037") + b"\0"  # the block that describes a file: DD name at 6, kind 0F, access 10, record form 11, record length 1E, how it is opened 30, name in the source 82
FCB, FIB_AT = "FCB".encode("cp037") + b"\0", 0xA4  # the block that the file's routines work with; in it, the address of the FIB


def file(text: bytes, at: int) -> str:
    """All about the file of the FIB at `at`, after its name in the source and a colon."""
    b = text[at:at + 0xA0]
    name, dd, size = ebcdic(b[0x82:0xA0]).strip(" ."), ebcdic(b[6:14]).strip(" ."), int.from_bytes(b[0x1E:0x20], "big")
    kind = {0x84: "sequential", 0x48: "VSAM"}.get(b[0x0F], f"kind {b[0x0F]:02X}") + (" indexed" if b[0x12] & 0x20 else "") + {0x80: "", 0x40: ", access random", 0x20: ", access dynamic"}.get(b[0x10], "")
    how = " and ".join(n for bit, n in ((0x80, "INPUT"), (0x40, "OUTPUT"), (0x20, "I-O"), (0x10, "EXTEND")) if b[0x30] & bit)
    return f"{name}: DD {dd}, {kind}, opened {how or 'never'}, records {'of up to' if b[0x11] & 0x40 else 'of'} {size} bytes"


def files(text: bytes, start: int, end: int) -> list[int]:
    out: list[int] = []
    at = text.find(FIB, start, end)
    while at >= 0:
        out.append(at)
        at = text.find(FIB, at + 4, end)
    return out


def shown(text: bytes, at: int, base: Callable[[str, int], Value]) -> list[tuple[int, int, Value]] | None:
    """What a DISPLAY is given: (kind of data, bytes, where it stands). `base(name, cell)`: what that cell of the PGT or the TGT holds."""
    if text[at:at + 1] not in (b"\1", b"\2"):  # on SYSOUT, on the console
        return None
    out: list[tuple[int, int, Value]] = []
    at += 1
    while text[at:at + 1] not in (b"\xff", b"") and len(out) < bounds.most(40, bounds.LIST):
        b = text[at:at + 10]
        start = base({8: "PGT", 9: "TGT"}.get(b[4], ""), int.from_bytes(b[6:8], "big"))
        length = int.from_bytes(b[2:4], "big")
        out.append((b[0], b[1] or length, start and (*start[:-1], start[-1] + int.from_bytes(b[8:10], "big"))))
        at += 10
    if len(out) == bounds.LIST:
        bounds.lack(LONG)
    return out


@dataclass(slots=True)
class Frame:
    """What stands outside of the module while a program runs, as far as the module says it. A place outside is (name, offset)."""
    area: int  # the TGT or the DAB: before it stand constants and code, which nothing changes
    start: int  # the code of the PROCEDURE DIVISION
    regs: Registers  # the registers there
    known: dict[tuple[str, int], Value]  # what a place outside holds
    fill: tuple[int, Registers] | None = None  # the routine that fills the TGT and the files' blocks, and its registers
    of: str = ""  # what stands behind the names when one section holds several programs


def frame(m: Module, at: int, others: Sequence[Frame]) -> Frame | None:
    """The frame of the program (or of its ENTRY) whose entry is at `at`: register 9 has the TGT, 12 the PGT (constants), 13 the DSA (save area, PERFORM's return cells), 8 WORKING-STORAGE.
    `others`: the frames before it in the section; the things of a second program in one section get a number behind their names."""
    t, cells = m.text, {r.at for r in m.constants if r.length == 4}

    def word(a: int) -> int:
        return int.from_bytes(t[a:a + 4], "big")

    if t[at:at + 2] != b"\x47\xf0" or t[at + 4:at + 8] != b"\0\xc3\xc5\xc5" or at + START not in cells or at + DATA_AREA not in cells:
        return None
    start, area, fill = word(at + START), word(at + DATA_AREA), None
    tgt = area if t[area + 0x48:area + 0x4C] == TGT_EYE else word(area + 8) + 6 if area + 8 in cells else -1
    if tgt < 0 or t[tgt + 0x48:tgt + 0x4C] != TGT_EYE or not at < start < len(t):
        return None
    same = next((f for f in others if f.area == area), None)
    of = same.of if same else str(len({f.area for f in others}) + 1) if others else ""

    def outside(name: str, n: int = 0) -> tuple[Any, ...]:
        return ("ext", name + of, n)

    regs: Registers = [None] * 16
    regs[2], regs[9], regs[12], regs[15] = outside("PARMLIST"), outside("TGT"), outside("CAA"), ("at", at)
    if same:
        return Frame(area, start, regs, same.known, None, of)
    TGT = "TGT" + of
    known: dict[tuple[str, int], Value] = {(TGT, k): ("at", word(tgt + k)) for k in range(BASES, min(word(tgt + 0x84), len(t) - tgt), 4) if tgt + k in cells}
    known |= {("DSA" + of, 4): ("ext", "CALLER", 0), ("DSA" + of, 0x5C): outside("TGT"), ("DSA" + of, 0x60): outside("CAA"), (TGT, VECTOR): ("ext", "COBVEC", 0), (TGT, 0x80): outside("CAA"),
             (TGT, 0xE8): ("at", word(tgt + 0xE8) if tgt + 0xE8 in cells else at + CONSTANTS), (TGT, WORKING): outside("WS")}
    for k in range(max(1, -(-min(word(tgt + 0x68), WORKING_MAX) // 4096))):
        known.setdefault((TGT, BLW + 4 * k), outside("WS", 4096 * k))
    if tgt != area and area + 4 in cells:
        inside: Registers = [None] * 16
        inside[2], inside[3], inside[13] = outside("AREAS"), ("at", tgt - 6), ("ext", "CALLER", 0)
        known["AREAS" + of, 0] = outside("TGT")
        fill = (word(area + 4), inside)
    return Frame(area, start, regs, known, fill, of)


# The names under which `Frame` keeps what stands outside: TGT, DSA and COBVEC are the compiler's own words.

def is_table(name: str) -> bool:
    return name.startswith("TGT")


def is_save_area(name: str) -> bool:
    return name.startswith("DSA")


def save_area(regs: Registers) -> Value:
    """The save area of the program whose TGT register 9 has."""
    return ("ext", regs[9][1].replace("TGT", "DSA"), 0) if regs[9] and regs[9][0] == "ext" else None


def given_word(name: str, at: int) -> Value:
    """What the caller or the run-time library puts into a word outside: a parameter, an area, a routine."""
    if name.startswith("PARMLIST"):
        return ("ext", f"PARM{at // 4 + 1}", 0)
    if name.startswith("AREAS"):
        return ("ext", f"{name.replace('AREAS', 'AREA')}.{at // 4}", 0)
    return ("ext", f"COBVEC+{at:X}", 0) if name == "COBVEC" else None


def base_word(name: str, at: int) -> Value:
    """What a cell of the TGT points to that nothing in the module fills: a record, a parameter."""
    return ("ext", f"({name}+{at:X})", 0) if is_table(name) and at >= BASES else None


def is_record(value: Value) -> bool:
    """Whether it is what a routine of a file leaves in register 1: the address of a record, and no place that a word was loaded from."""
    return bool(value and value[0] == "from" and isinstance(value[1], tuple) and value[1][1] == "record")


def stops_run(value: Value) -> bool:
    return value == ("ext", "COBVEC+224", 0)


def file_blocks(text: bytes, known: Mapping[tuple[str, int], Value]) -> list[int]:
    """The blocks of the program's files that stand in the module itself."""
    return [value[1] for value in known.values() if value and value[0] == "at" and text[value[1]:value[1] + 4] == FCB]


def _only(values: Collection[Value]) -> Value:
    return next(iter(values)) if len(values) == 1 else None


class Names:
    """What the places outside are in the words of the source, as far as the module says it: files, their records, statements."""

    def __init__(self, m: Module, f: Flow) -> None:
        self.text = m.text
        self.cells = {r.at for r in m.constants if r.length == 4}
        self.known = {k: v for x in f.frames for k, v in x.known.items()}
        fibs = files(m.text, f.section.at, max(x.area for x in f.frames))[:bounds.most(FILES_MAX)]
        self.files = [file(m.text, a) for a in fibs]
        self.blocks: dict[Any, str] = {
            place: name for (place, at), values in f.kept.items()
            if at == FIB_AT and (one := _only(values)) and one[0] == "at" and (name := self._file_name(one[1]))}
        self.blocks |= {at: name for at in file_blocks(self.text, self.known) if (name := self._file_name(self._word(at + FIB_AT)))}
        held = f.kept | {k: {x} for k, x in self.known.items()}
        self.fcbs = {at for (name, at), values in held.items() if is_table(name) and (one := _only(values)) and one[1] in self.blocks}
        order = [one.partition(":")[0] for one in self.files]
        self.records = {cell[1]: self.blocks[b] for b, cell in f.record.items() if b in self.blocks and cell}
        # the cells of all files stand in the order of the files, one for each 4096 bytes of a record: one of them that is known gives the others
        cells: list[str] = []
        before: dict[str, int] = {}
        for a, n in zip(fibs, order, strict=True):
            before.setdefault(n, len(cells))
            cells += [n + (f"+{4096 * j:X}" if j else "") for j in range(min(int.from_bytes(m.text[a + 0x20:a + 0x22], "big"), 64))]
        firsts = {int(c[5:-1], 16) - 4 * before[n] for c, n in self.records.items() if c[:5] == "(TGT+" and n in before}
        if len(firsts) == 1:
            first = firsts.pop()
            self.records |= {f"(TGT+{first + 4 * k:X})": n for k, n in enumerate(cells)}

    def _word(self, at: int) -> int:
        return int.from_bytes(self.text[at:at + 4], "big")

    def _file_name(self, fib: int) -> str:
        return file(self.text, fib).partition(":")[0] if self.text[fib:fib + 4] == FIB else ""

    def record(self, name: str) -> tuple[str, int] | None:
        """The file, in the words of its line in `files`, whose record stands at a place outside, and where that place is in the record."""
        file, _, at = self.records.get(name, "").partition("+")
        about = next((one for one in self.files if one.partition(":")[0] == file), "") if file else ""
        return (about, int(at or "0", 16)) if about else None

    def prepares(self, name: str, at: int) -> bool:
        """Whether a load from that place outside only fetches a routine or a file's block for the call behind it."""
        return is_table(name) and (at == VECTOR or at in self.fcbs)

    def block(self, value: Value) -> tuple[str, int] | None:
        """The file whose block holds that address, and where in the block."""
        if value and value[0] == "from" and not is_record(value):
            name, at = value[1] if isinstance(value[1], tuple) else next(((b, value[1] - b) for b in self.blocks if isinstance(b, int) and b <= value[1] < b + 0x100), (None, 0))
            if name in self.blocks:
                return self.blocks[name], at
        return None

    def place(self, name: str, at: int) -> str:
        if name in self.blocks:
            return f"FCB({self.blocks[name]})+{at:X}"
        return f"{self.records.get(name, name)}+{at:X}"

    def base(self, name: str, cell: int) -> Value:
        if name == "PGT":
            pgt = next((v[1] for (n, at), v in self.known.items() if is_table(n) and at == 0xE8 and v), None)
            return ("at", self._word(pgt + cell)) if pgt is not None and pgt + cell in self.cells else None
        return self.known.get(("TGT", cell)) or ("ext", f"(TGT+{cell:X})", 0)

    def statement(self, value: Value, regs: Registers, show: Callable[[int, int], str]) -> str | None:
        """What a call of the run-time library or of a file's routine stands for. `show(place, length)`: name and contents of a place in the module."""
        if block := self.block(value):
            return "{} {}".format(FILE_VERB.get(block[1], f"file routine +{block[1]:X} of"), block[0])
        if not value or value[0] != "ext" or not value[1].startswith("COBVEC+"):
            return None
        verb, r1 = VERB.get(int(value[1][7:], 16), f"run-time routine {value[1]}"), regs[1]
        if r1 and not (r1[0] == "at" and 0 <= r1[1] < len(self.text)):
            r1 = None
        if verb == "DISPLAY" and r1 and r1[0] == "at" and (what := shown(self.text, r1[1], self.base)):
            return "DISPLAY " + ", ".join("?" if not v else show(v[1], n) if v[0] == "at" else f"{self.place(*v[1:])}({n}){'' if k == 0x40 else ' packed' if k == 0x20 else ' as a number'}" for k, n, v in what)
        if verb[:5] in ("OPEN", "OPEN ", "CLOSE") and r1 and r1[0] == "at" and self.text[r1[1]] in (0x80, 0x40):
            p = r1[1] + 1
            names: list[str] = []  # one call for all files of a statement: the numbers of the files, then a byte 80
            while len(names) < bounds.most(40, bounds.LIST) and self.text[p:p + 1] not in (b"\x80", b""):
                n = int.from_bytes(self.text[p:p + 2], "big")
                names.append(self.files[n - 1].partition(":")[0] if 0 < n <= len(self.files) else f"file {n}")
                p += 2
            if len(names) == bounds.LIST:
                bounds.lack(LONG)
            return "{} {}".format("OPEN" if self.text[r1[1]] == 0x80 else "CLOSE", ", ".join(names))
        return verb
