# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""EXEC CICS commands: the translator turns each into a call whose first parameter is a code for the command, bits for the parameters that
are given and bits for the options. The codes of the commands are those of EIBFN, the conditions those of EIBRESP; both are public. Which
parameter is which option was learned from programs with their source; one that is not known is shown by its number."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rosetta.program_reader.enterprise_cobol.lift import Item
    from rosetta.program_reader.enterprise_cobol.render import Text
    from rosetta.program_reader.enterprise_cobol.values import Expr

NAMES = {}
for row in """0202 ADDRESS,0204 HANDLE CONDITION,0206 HANDLE AID,0208 ASSIGN,020A IGNORE CONDITION,020C PUSH HANDLE,020E POP HANDLE,0210 ADDRESS SET
0402 RECEIVE,0404 SEND,0406 CONVERSE,0408 ISSUE EODS,040A ISSUE COPY,040C WAIT TERMINAL,040E ISSUE LOAD,0410 WAIT SIGNAL,0412 ISSUE RESET
0414 ISSUE DISCONNECT,0416 ISSUE ENDOUTPUT,0418 ISSUE ERASEAUP,041A ISSUE ENDFILE,041C ISSUE PRINT,041E ISSUE SIGNAL,0420 ALLOCATE,0422 FREE
0424 POINT,0426 BUILD ATTACH,0428 EXTRACT ATTACH,042A EXTRACT TCT,042C WAIT CONVID,042E EXTRACT PROCESS,0430 ISSUE ABEND,0432 CONNECT PROCESS
0434 ISSUE CONFIRMATION,0436 ISSUE ERROR,0438 ISSUE PREPARE,043A ISSUE PASS,043C EXTRACT LOGONMSG,043E EXTRACT ATTRIBUTES
0602 READ,0604 WRITE,0606 REWRITE,0608 DELETE,060A UNLOCK,060C STARTBR,060E READNEXT,0610 READPREV,0612 ENDBR,0614 RESETBR
0802 WRITEQ TD,0804 READQ TD,0806 DELETEQ TD,0A02 WRITEQ TS,0A04 READQ TS,0A06 DELETEQ TS,0C02 GETMAIN,0C04 FREEMAIN
0E02 LINK,0E04 XCTL,0E06 LOAD,0E08 RETURN,0E0A RELEASE,0E0C ABEND,0E0E HANDLE ABEND,1002 ASKTIME,1004 DELAY,1006 POST,1008 START
100A RETRIEVE,100C CANCEL,1202 WAIT EVENT,1204 ENQ,1206 DEQ,1208 SUSPEND,1402 WRITE JOURNALNUM,1404 WAIT JOURNALNUM,1602 SYNCPOINT
1802 RECEIVE MAP,1804 SEND MAP,1806 SEND TEXT,1808 SEND PAGE,180A PURGE MESSAGE,180C ROUTE,180E RECEIVE PARTN,1810 SEND PARTNSET,1812 SEND CONTROL
1C02 DUMP,2002 BIF DEEDIT,4802 ENTER TRACENUM,4804 MONITOR,4A02 ASKTIME ABSTIME,4A04 FORMATTIME,5602 SPOOLOPEN,5604 SPOOLREAD,5606 SPOOLWRITE
5610 SPOOLCLOSE,5E06 CHANGE TASK,5E22 WAIT EXTERNAL,5E32 WAITCICS,6A02 QUERY SECURITY,6C02 WRITE OPERATOR,7402 SIGNON,7404 SIGNOFF
7406 VERIFY PASSWORD,7408 CHANGE PASSWORD,7E02 DUMP TRANSACTION""".replace("\n", ",").split(","):
    NAMES[row[:4]] = row[5:]

# The parameters by their number and the bits for options. Groups 06, 08, 0A, 0E02, 10, 12 and 4A: facts from the parameter lists of these commands in
# IBM's public manual "CICS Transaction Server for z/OS, User Exit Reference" (5.6); groups 02, 04, 0E, 18: seen in open programs with their source.
# A bit counts from the first byte of the code.
FILE = "DATASET INTO LENGTH RIDFLD KEYLENGTH REQID SYSID - - - TOKEN"
CLOCK = "INTERVAL REQID TRANSID FROM LENGTH TERMID SYSID RTRANSID RTERMID QUEUE HOURS MINUTES SECONDS USERID SYSNET"
ARGS = {
    "0402": "INTO LENGTH",
    "0602": FILE,
    "0604": FILE.replace("INTO", "FROM"),
    "0606": FILE.replace("INTO", "FROM"),
    "0608": FILE.replace("LENGTH", "NUMREC", 1),
    "060A": FILE,
    "060C": FILE.replace("LENGTH", "REQID", 1),
    "060E": FILE,
    "0610": FILE,
    "0612": FILE.replace("LENGTH", "REQID", 1),
    "0614": FILE.replace("LENGTH", "REQID", 1),
    "0802": "QUEUE FROM LENGTH - - - SYSID",
    "0804": "QUEUE INTO LENGTH - - - SYSID",
    "0806": "QUEUE - - - - - SYSID",
    "0A02": "QUEUE FROM LENGTH - NUMITEMS - SYSID",
    "0A04": "QUEUE INTO LENGTH NUMITEMS ITEM - SYSID",
    "0A06": "QUEUE - - - - - SYSID",
    "0E02": "PROGRAM COMMAREA LENGTH INPUTMSG INPUTMSGLEN DATALENGTH SYSID TRANSID - CHANNEL",
    "0E04": "PROGRAM COMMAREA LENGTH INPUTMSG INPUTMSGLEN - - - - CHANNEL",
    "0E06": "PROGRAM",
    "0E08": "TRANSID COMMAREA LENGTH INPUTMSG INPUTMSGLEN - - - - CHANNEL",
    "0E0A": "PROGRAM",
    "0E0C": "ABCODE",
    "0E0E": "PROGRAM",
    "1004": CLOCK,
    "1006": CLOCK.replace("TRANSID", "SET", 1),
    "1008": CLOCK,
    "100A": "INTO LENGTH - - - - - RTRANSID RTERMID QUEUE",
    "100C": "REQID - TRANSID - - - SYSID",
    "1204": "RESOURCE LENGTH MAXLIFETIME",
    "1206": "RESOURCE LENGTH MAXLIFETIME",
    "1802": "MAP INTO LENGTH MAPSET FROM",
    "1804": "MAP FROM LENGTH MAPSET - - - CURSOR",
    "1806": "- FROM LENGTH",
    "4A02": "ABSTIME",
    "4A04": "ABSTIME YYDDD YYMMDD YYDDMM DDMMYY MMDDYY DATE DATEFORM DATESEP DAYCOUNT DAYOFWEEK DAYOFMONTH MONTHOFYEAR YEAR TIME TIMESEP YYYYDDD YYYYMMDD YYYYDDMM DDMMYYYY MMDDYYYY FULLDATE",
}
OPERANDS: dict[str, list[Any]] = {k: [None if w == "-" else w for w in x.split()] for k, x in ARGS.items()}
OTHER = {
    "0602": ("INTO", 5, 0x01, "SET"),
    "060E": ("INTO", 5, 0x01, "SET"),
    "0610": ("INTO", 5, 0x01, "SET"),
    "0804": ("INTO", 5, 0x01, "SET"),
    "0A04": ("INTO", 5, 0x01, "SET"),
    "100A": ("INTO", 5, 0x01, "SET"),
    "0A02": ("NUMITEMS", 8, 0x80, "ITEM"),
    "1004": ("INTERVAL", 7, 0x08, "TIME"),
    "1006": ("INTERVAL", 7, 0x08, "TIME"),
    "1008": ("INTERVAL", 7, 0x08, "TIME"),
}
KEYED = (
    (5, 0x02, "RRN"),
    (6, 0x80, "RBA"),
    (6, 0x40, "GENERIC"),
    (6, 0x10, "UNCOMMITTED"),
    (6, 0x08, "CONSISTENT"),
    (6, 0x04, "REPEATABLE"),
    (6, 0x01, "NOSUSPEND"),
    (8, 0x08, "XRBA"),
)
WHOLE = {
    "0602": KEYED + ((6, 0x20, "GTEQ"), (7, 0x04, "UPDATE"), (8, 0x80, "DEBKEY"), (8, 0x40, "DEBREC")),
    "0604": KEYED + ((5, 0x04, "MASSINSERT"),),
    "0606": KEYED,
    "0608": KEYED,
    "060A": (),
    "060C": KEYED,
    "060E": KEYED,
    "0610": KEYED,
    "0612": (),
    "0614": KEYED,
    "0802": (),
    "0804": (),
    "0806": (),
    "0A02": ((7, 0x80, "MAIN"), (7, 0x10, "NOSUSPEND"), (7, 0x04, "REWRITE")),
    "0A04": (),
    "0A06": (),
    "0E02": ((6, 0x80, "SYNCONRETURN"),),
    "1002": (),
    "1004": ((8, 0x80, "FOR"), (8, 0x40, "UNTIL")),
    "1006": ((8, 0x80, "AFTER"), (8, 0x40, "AT")),
    "1008": ((5, 0x01, "ATTACH"), (6, 0x10, "FMH"), (6, 0x02, "PROTECT"), (6, 0x01, "NOCHECK"), (8, 0x80, "AFTER"), (8, 0x40, "AT")),
    "100A": ((7, 0x08, "WAIT"),),
    "100C": (),
    "1204": ((8, 0x04, "NOSUSPEND"),),
    "1206": (),
    "4A02": (),
    "4A04": ((6, 0x80, "DATESEP"), (6, 0x01, "TIMESEP")),
}
ASSIGN = {0x32: "USERID"}
FORM = {}  # name -> kind and length of its field
for form, words in (
    ("X8", "DATASET PROGRAM USERID REQID SYSNET YYMMDD YYDDMM DDMMYY MMDDYY DATE TIME YYYYDDD"),
    ("X4", "TRANSID ABCODE TERMID SYSID RTRANSID RTERMID"),
    ("X7", "MAP MAPSET"),
    ("X16", "CHANNEL"),
    ("X6", "YYDDD DATEFORM"),
    ("X10", "YYYYMMDD YYYYDDMM DDMMYYYY MMDDYYYY"),
    ("X1", "DATESEP TIMESEP"),
    ("P8", "ABSTIME"),
    ("P4", "INTERVAL"),
    ("B2", "LENGTH KEYLENGTH NUMREC ITEM NUMITEMS INPUTMSGLEN DATALENGTH CURSOR"),
    ("B4", "HOURS MINUTES SECONDS TOKEN MAXLIFETIME DAYCOUNT DAYOFWEEK DAYOFMONTH MONTHOFYEAR YEAR"),
):
    for w in words.split():
        FORM[w] = form[0], int(form[1:])
# For the others: what a command without options has from byte 5 on, then (byte, bit, word); every other bit is shown as it is.
PLAIN = {
    "0402": "00000014000040000000",
    "0418": "00000001004040000000",
    "0E04": "00000200",
    "0E08": "00001000",
    "0E0C": "00006000",
    "1802": "00000000050500000020",
    "1804": "0000000005E004000020",
    "1806": "00000000082004000020",
}
OPTIONS = {"1804": ((4, 0x10, "CURSOR"), (5, 0x02, "ERASE"))}
EIB = {
    0: ("EIBTIME", 4, "P"),
    4: ("EIBDATE", 4, "P"),
    8: ("EIBTRNID", 4),
    12: ("EIBTASKN", 4, "P"),
    16: ("EIBTRMID", 4),
    0x16: ("EIBCPOSN", 2, "B"),
    0x18: ("EIBCALEN", 2, "B"),
    0x1A: ("EIBAID", 1),
    0x1B: ("EIBFN", 2),
    0x1D: ("EIBRCODE", 6),
    0x23: ("EIBDS", 8),
    0x2B: ("EIBREQID", 8),
    0x33: ("EIBRSRCE", 8),
    0x3B: ("EIBSYNC", 1),
    0x3C: ("EIBFREE", 1),
    0x3D: ("EIBRECV", 1),
    0x3F: ("EIBATT", 1),
    0x40: ("EIBEOC", 1),
    0x41: ("EIBFMH", 1),
    0x42: ("EIBCOMPL", 1),
    0x43: ("EIBSIG", 1),
    0x44: ("EIBCONF", 1),
    0x45: ("EIBERR", 1),
    0x46: ("EIBERRCD", 4),
    0x4A: ("EIBSYNRB", 1),
    0x4B: ("EIBNODAT", 1),
    0x4C: ("EIBRESP", 4, "B"),
    0x50: ("EIBRESP2", 4, "B"),
    0x54: ("EIBRLDBK", 1),
}
RESP = [
    "NORMAL",
    "ERROR",
    "RDATT",
    "WRBRK",
    "EOF",
    "EODS",
    "EOC",
    "INBFMH",
    "ENDINPT",
    "NONVAL",
    "NOSTART",
    "TERMIDERR",
    "DSIDERR",
    "NOTFND",
    "DUPREC",
    "DUPKEY",
    "INVREQ",
    "IOERR",
    "NOSPACE",
    "NOTOPEN",
    "ENDFILE",
    "ILLOGIC",
    "LENGERR",
    "QZERO",
    "SIGNAL",
    "QBUSY",
    "ITEMERR",
    "PGMIDERR",
    "TRANSIDERR",
    "ENDDATA",
    "INVTSREQ",
    "EXPIRED",
    "RETPAGE",
    "RTEFAIL",
    "RTESOME",
    "TSIOERR",
    "MAPFAIL",
    "INVERRTERM",
    "INVMPSZ",
    "IGREQID",
    "OVERFLOW",
    "INVLDC",
    "NOSTG",
    "JIDERR",
    "QIDERR",
    "NOJBUFSP",
    "DSSTAT",
    "SELNERR",
    "FUNCERR",
    "UNEXPIN",
    "NOPASSBKRD",
    "NOPASSBKWR",
]
KEYS = {1: "ANYKEY", 4: "PA1", 6: "PA2"}
KEYS.update({7 + n: f"PF{n}" for n in range(1, 13)})


def bits(code: bytes, first: int, last: int) -> list[int]:
    """numbers of the parameters that are given"""
    return [8 * (i - first) + j for i in range(first, last + 1) for j in range(8) if i < len(code) and code[i] & 0x80 >> j]


# what the open programs prove; everything else here is only from the manual, and the text says so
SEEN = {
    "0202": "",
    "0204": "",
    "0206": "",
    "0208": "USERID",
    "0402": "INTO LENGTH",
    "0418": "",
    "0602": "DATASET INTO LENGTH RIDFLD GTEQ UPDATE",
    "0604": "DATASET FROM LENGTH RIDFLD",
    "0606": "DATASET FROM LENGTH",
    "0608": "DATASET RIDFLD",
    "060C": "DATASET RIDFLD",
    "060E": "DATASET INTO LENGTH RIDFLD",
    "0610": "DATASET INTO LENGTH RIDFLD",
    "0612": "DATASET",
    "0E08": "TRANSID COMMAREA LENGTH",
    "0E0C": "ABCODE",
    "1802": "MAP INTO LENGTH MAPSET FROM",
    "1804": "MAP FROM LENGTH MAPSET CURSOR ERASE DATAONLY",
    "1806": "FROM LENGTH NOEDIT FREEKB",
}


def options(key: str, code: bytes) -> tuple[Any, ...]:
    """(words, sure) for the option bits, which end where the line number of the translator begins"""
    if key in WHOLE:
        out = [w for i, bit, w in WHOLE[key] if i < len(code) and code[i] & bit]
        if key == "060C" and len(code) > 6 and not code[6] & 0x20:
            out.append("EQUAL")  # GTEQ is the rule there
        if key == "0804" and len(code) > 7 and code[7] & 0xC0 == 0xC0:
            out.append("NOSUSPEND")
        return out, len(code) > 8
    b = code[5:]
    m = re.search(rb"[\xF0-\xF9]{5}", b)
    b = b[: m.start()] if m else b
    plain = bytes.fromhex(PLAIN[key]) if key in PLAIN else b""
    left = bytearray(x ^ y for x, y in zip(b.ljust(len(plain), b"\0"), plain.ljust(len(b), b"\0"), strict=False))
    out = []
    if key == "1804" and len(b) > 5 and not b[5] & 0xC0:
        out.append("DATAONLY")
        left[5] &= 0x3F
    for i, bit, w in OPTIONS.get(key, ()):
        if i < len(left) and left[i] & bit:
            left[i] ^= bit
            out.append(w)
    if key == "1806" and bytes(left[:2]) == b"\0\xc2" and left[8:9] == b"\1":
        out.append("NOEDIT FREEKB")
        left = bytearray()
    if any(left):
        return out + [f"OPTIONS X'{bytes(b).hex().upper()}'"], False
    return out, True


def parameters(it: Item) -> list[Expr]:
    """[(name, value)] of a command; the name is None when no source says it"""
    code = it.code
    key = code[:2].hex().upper()
    if key in ("0204", "0206", "020A"):
        return []
    given = bits(code, 2, 3)
    names = OPERANDS.get(key, ())
    if key == "4A04" and len(code) > 7:
        given += [16 + j for j in range(6) if code[7] & 0x80 >> j]
    out = []
    for k, n in enumerate(given):
        a = it.args[n] if n < len(it.args) else None
        w = names[n] if n < len(names) else None
        if key in OTHER and w == OTHER[key][0] and len(code) > OTHER[key][1] and code[OTHER[key][1]] & OTHER[key][2]:
            w = OTHER[key][3]
        if key in ("0A02", "0A04") and w == "QUEUE":
            w = "QNAME" if len(code) > 5 and code[5] & 0x80 else w
        if key == "0208":
            w = ASSIGN.get(code[5 + k]) if 5 + k < len(code) else None
        if a is None or a[0] == "any" and a[1] == "OMITTED":
            continue
        plain = a[1] if a[0] == "copy" else a
        if plain[0] == "s" and not plain[1].strip(b"\0") and (w is None or w in ("REQID", "NUMREC")):
            continue  # a dummy
        out.append((w, a, n))
    return out


AID = {
    0x7D: "ENTER",
    0x6D: "CLEAR",
    0x7A: "PF10",
    0x7B: "PF11",
    0x7C: "PF12",
    0x4A: "PF22",
    0x4B: "PF23",
    0x4C: "PF24",
    0x6C: "PA1",
    0x6E: "PA2",
    0x6B: "PA3",
    **{0xF1 + i: f"PF{i + 1}" for i in range(9)},
    **{0xC1 + i: f"PF{i + 13}" for i in range(9)},
}  # the byte in EIBAID for each key of a 3270
GIVEN = {
    "DATASET",
    "PROGRAM",
    "TRANSID",
    "MAP",
    "MAPSET",
    "FROM",
    "QUEUE",
    "QNAME",
    "ABCODE",
    "SYSID",
    "REQID",
    "CURSOR",
    "INPUTMSG",
    "INPUTMSGLEN",
    "DATALENGTH",
    "CHANNEL",
    "INTERVAL",
    "TIME",
    "RTRANSID",
    "RTERMID",
    "TERMID",
    "HOURS",
    "MINUTES",
    "SECONDS",
    "USERID",
    "SYSNET",
    "RESOURCE",
    "MAXLIFETIME",
    "KEYLENGTH",
}
TOLD = ("0402", "0602", "060E", "0610", "0804", "0A04", "100A", "1802")  # these set LENGTH


def written(it: Item) -> list[tuple[Expr, int]]:
    """[(field, most bytes)] that CICS may change"""
    key = it.code[:2].hex().upper()
    out = [(f, 4) for f in it.resp.values()]
    for w, a, _n in parameters(it):
        if key == "0208" or (
            w not in ("ABSTIME", "DATESEP", "TIMESEP")
            if key == "4A04"
            else w not in GIVEN and (w != "LENGTH" or key in TOLD) and (w != "COMMAREA" or key == "0E02")
        ):
            f = formed(a, w)
            if f[0] == "f":
                out.append((f, f[4] or (255 if w == "RIDFLD" else 0)))
            elif f[0] == "adr":  # SET(ADDRESS OF an item): from here on other storage is the item
                out.append((f[1], 0))
    return out


def formed(a: Expr, w: str) -> Expr:
    """a field in the form that the name of its parameter asks for"""
    kind, n = FORM.get(w, ("X", 0))
    return a[:3] + (kind, n) + a[5:] if a[0] == "f" and n and not a[4] else a


def operand(a: Expr, w: str, text: Text) -> str:
    kind, n = FORM.get(w, ("X", 0))
    plain = a[1] if a[0] == "copy" else a
    if plain[0] == "s" and kind in "PB" and len(plain[1]) == n:
        from rosetta.program_reader.enterprise_cobol.render import number_in

        e = number_in(plain[1], kind)
        if e is not None:
            return str(e)
    return text.expr(formed(a, w))


def command(it: Item, text: Text, name: Callable[..., Any]) -> str:
    """the command as it was written; name(n) gives the paragraph for an entry of the branch behind HANDLE"""
    code = it.code
    key = code[:2].hex().upper()
    word = NAMES.get(key)
    if word is None:
        text.guess()
        return "EXEC CICS {} {} END-EXEC".format(f"X'{key}'" if key else "?", " ".join(f"arg{i + 1}({text.expr(a)})" for i, a in enumerate(it.args)))
    out = []
    if key in ("0204", "0206", "020A"):
        labels = len(bits(code, 2, 3))
        for n, b in enumerate(code[5:22]):
            if not b:
                break
            w = (RESP[b] if b < len(RESP) else None) if key != "0206" else KEYS.get(b)
            if w is None:
                w = f"code-{b}"
                text.guess()
            places = getattr(it, "places", None)
            if n < labels and places and n < len(places):
                w += f"({name(places[n])})"
            elif n < labels:
                text.guess()
            out.append(w)
    else:
        words = []
        if key not in ("0202", "0208"):
            words, sure = options(key, code)
            if not sure:
                text.guess()
        for w, a, n in parameters(it):
            if w == "CURSOR" and "CURSOR" in words and (a[0] == "any" or (a[1] if a[0] == "copy" else a) == ("s", b"\xff\xff")):
                continue
            if w is None:
                w = f"arg{n + 1}"
                text.guess()
            out.append(f"{w}({operand(a, w, text)})")
        places = getattr(it, "places", None)
        if key == "0E0E" and places:
            out.append(f"LABEL({name(places[0])})")
        out += [w for w in words if not any(x.startswith(w + "(") for x in out)]
        new = [
            w
            for w in re.findall(r"(?:^| )([A-Z]+)(?![A-Z'])", " ".join(re.sub(r"\(.*?\)+", "", x) for x in out))
            if w not in SEEN.get(key, "").split() and w != "OPTIONS"
        ]
        if key not in SEEN:
            text.guess()
            text.l.unseen.setdefault("EXEC CICS " + word, []).append(it.first)
        elif new:
            text.guess()
            text.l.unseen.setdefault("EXEC CICS {} with {}".format(word, " ".join(new)), []).append(it.first)
    for w, f in it.resp.items():
        out.append(f"{w}({text.expr(f)})")
    if len(code) > 4 and code[4] & 0x20 and not it.resp:
        out.append("NOHANDLE")
    return "EXEC CICS {} END-EXEC".format(" ".join([word] + out))
