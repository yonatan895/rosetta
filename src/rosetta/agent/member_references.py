# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The members one z/OS text names, by fixed rules (docs/agent.md#members-together).

Pure: text in, references out; nothing is read, run or guessed. JCL and procedures (EXEC, INCLUDE,
JCLLIB, SET, PROC and EXEC values, DD overrides), LOADxx, IEASYSxx and REXX calls. A name that
stands in a form not known here comes out as a reference with a reason of NOT_FOLLOWED, so that no
name is dropped in silence. The one thing a text cannot say by itself is what an INCLUDE brings:
"read" is a generator that hands the INCLUDE out and takes its text back before it goes on,
because the values that text sets apply to the statements after it."""

from __future__ import annotations

import re
from collections.abc import Collection, Generator, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Final, Literal, NamedTuple

from rosetta.agent.script_check import _JCL_OPERATIONS, _balanced, _operand_end, _words
from rosetta.zos_names import MVS_MEMBER, exact_dataset_name

What = Literal["jcl", "procedure", "load", "ieasys", "rexx", "skeleton", "other"]
# The closed reasons a name is not followed for. {detail} is a name in z/OS form. Approved 2026-12-24.
NOT_FOLLOWED: Final[Mapping[str, str]] = MappingProxyType({
    "symbol": "the symbol {detail} has no value in what was read",
    "include": "a symbol in it may be set in {detail}, which was not read in full",
    "include_dd": "{detail}, which was not read in full, may replace it",
    "same": "the symbol {detail} gets its own value on the same statement",
    "quoted": "a symbol inside apostrophes is not filled in",
    "second": "a job can have only one JCLLIB statement",
    "two_values": "the symbol {detail} is given two values here",
    "substring": "it takes a part of a symbol's value",
    "temporary": "the job makes this data set for itself",
    "back": "it points back to another DD statement or step",
    "generation": "it is a generation data set, which holds data",
    "written": "the job writes this member",
    "load": "it is a load module, not text",
    "library": "the library that holds it is not known",
    "order": "a library that is searched before it is not known",
    "jes": "the job chooses its procedure library in a JES statement",
    "systems": "its libraries differ between the systems this member names",
    "replaced": "replaced by {detail}",
    "form": "it is not a complete z/OS name",
    "suffix": "it is no member suffix of two characters",
    "statement": "the statement is not complete or not known",
    "ended": "it stands behind the null statement (//) of line {detail}, so z/OS ignores it",
    "dynamic": "the name is made when the REXX runs",
    "program": "the source of a program is not followed",
    "data_set": "it is a data set without a member",
    "parameter": "no member is known for this parameter",
})
OPEN_END: Final = "the system's own libraries, which are not known here, were not searched"
# Why a step can be another one than it is told here.
UNREAD: Final = "{what} was not read in full and may change it"
REST: Final = "only the first part of {member} was read, and the rest can change it"
# Reasons that are the rule and no gap: stated in one line each, not one by one.
BY_RULE: Final = frozenset({"program", "data_set", "parameter"})
# Statements one follow call reads, in-stream procedures counted at each call: a bound on work.
STATEMENTS_MAX: Final = 20000
SYMBOL_CHARS_MAX: Final = 255  # as z/OS
NESTED_MAX: Final = 15  # in-stream procedures that call each other, as z/OS
_NULL: Final = "//"  # the operation of a null statement
_JES: Final = "JES"  # of one for JES or a scheduler that can change a step
_TAILORED: Final = "SKELETON"  # of a control statement of ISPF file tailoring, which makes JCL out of a skeleton
_DECIDE: Final = ("COND", "RESTART", "TYPRUN")  # operands of JOB that decide whether a step runs

# The forms of JCL that are carried out (ADR-0033, decision 7): what a step is put together from, and what changes nothing of its program, its
# libraries, its PARM, its data sets or whether it runs. Each other one, also one that nobody thought of, is told at the step that it can change.
ODD: Final = "not worked out: "
_CLOSED: Final[Mapping[str, frozenset[str]]] = MappingProxyType({operation: _words(keys) for operation, keys in {
    "JOB": "COND RESTART TYPRUN ACCT ADDRSPC BYTES CARDS CCSID CLASS DSENQSHR EMAIL GDGBIAS GROUP JESLOG JOBRC LINES MEMLIMIT MSGCLASS "
           "MSGLEVEL NOTIFY PAGES PASSWORD PERFORM PRTY RD REGION REGIONX SECLABEL TIME UJOBCORR USER",
    "JCLLIB": "ORDER",
    "INCLUDE": "MEMBER",
    "DD": "DSN DSNAME DISP SYSOUT PATH SUBSYS QNAME ACCODE AMP AVGREC BFALN BFTEK BLKSIZE BLKSZLIM BUFL BUFNO BUFOFF BURST CCSID CHARS CHKPT CNTL "
          "COPIES DATACLAS DCB DEN DEST DIAGNS DLM DSID DSKEYLBL DSNTYPE DSORG EATTR EROPT EXPDT FCB FILEDATA FLASH FREE FREEVOL FUNC GDGORDER HOLD "
          "KEYENCD1 KEYENCD2 KEYLABL1 KEYLABL2 KEYLEN KEYOFF LABEL LIKE LIMCT LRECL MAXGENS MGMTCLAS MODE MODIFY NCP OPTCD OUTLIM OUTPUT PATHDISP "
          "PATHMODE PATHOPTS PRTSP PROTECT RECFM RECORG REFDD RETPD RKP RLS ROACCESS SECMODEL SEGMENT SPACE SPIN STACK STORCLAS TERM TRTCH UCS UNIT "
          "VOL VOLUME",
}.items()})
_ANY_KEY: Final = _words("SET PROC OUTPUT CNTL COMMAND XMIT NOTIFY EXPORT")  # a symbol of any name, or nothing that a step is made of
_NO_OPERANDS: Final = _words("IF ELSE ENDIF PEND ENDCNTL") | {_NULL}
_DD_FORMS: Final = _words("* DATA DUMMY DYNAM NULLOVRD")
_CATALOGS: Final = _words("JOBCAT STEPCAT")  # DD names that decide which data sets are found
# Statements for JES2 and operands of its JOBPARM, and operands of MAIN for JES3, that change nothing of these; a //* is else a comment.
_JES2: Final = _words("MESSAGE NETACCT NOTIFY OUTPUT PASSWORD PRIORITY SETUP SIGNOFF SIGNON")
_JOBPARM: Final = _words("BURST B BYTES M CARDS C COPIES N FORMS F LINECT K LINES L NOLOG J PAGES G RESTART E ROOM R TIME T PROCLIB P")
_MAIN: Final = _words("BYTES CARDS CLASS DEADLINE EXPDTCHK FAILURE FETCH HOLD IORATE JOURNAL LINES LREGION MSS ORG PAGES PROC RINGCHK SETUP SPART TRKGRPS UPDATE USER")
_SCHEDULER: Final = re.compile(r"(?://\*\s*)?%%(?!(?:SET|GLOBAL|LIBSYM|RESOLVE)\b)[A-Z]")  # its lines that decide which statements there are
_JES3: Final = re.compile(r"//\*(?:(?:DATASET|NET)\s+\S*=|ROUTE\s+XEQ|PROCESS\s+\w+\s*$)")
WRITTEN_MAX: Final = 100  # characters of a form that is told as it stands


def not_carried(text: str, where: str) -> str:
    return f"{ODD}{text if len(text) <= WRITTEN_MAX else text[:WRITTEN_MAX] + '...'} {where}"


_SYMBOL: Final = re.compile(r"&([A-Z0-9#$@_]*)(\([-+]?[0-9]*:[-+]?[0-9]*\))?(\.?)")
_PASSED_ON: Final = re.compile(f"&&|{_SYMBOL.pattern}")
_MEMBER: Final = re.compile(MVS_MEMBER)
_KEYED: Final = re.compile(r"([A-Z@#$][A-Z0-9@#$]*(?:\.[A-Z0-9@#$]+)?)=(.*)", re.DOTALL)
GENERATION: Final = re.compile(r"[A-Z0-9#$@.-]+\([+-]?[0-9]+\)")
_DLM: Final = re.compile(r"'((?:[^']|'')+)'|(.+)")
_JES_PROCLIB: Final = re.compile(r"/\*JOBPARM\s(?:.*[\s,])?P(?:ROCLIB)?=|//\*MAIN\s(?:.*[\s,])?PROC=")
# Faults a symbol hands on to the names that use it; another says only that it has no value.
_KEPT: Final = frozenset({"include", "same", "two_values", "quoted"})
_EXEC_KEYS: Final = _words(
    "PGM PROC PARM PARMDD COND REGION REGIONX TIME ACCT ADDRSPC CCSID DYNAMNBR DPRTY MEMLIMIT PERFORM RD "
    "RLSTMOUT TVSMSG TVSAMCOM ROLL")
_LOAD_DDS: Final = frozenset({"SYSLMOD", "STEPLIB", "JOBLIB", "SYSLIN", "STEPCAT", "JOBCAT"})

# IEASYSxx: the parameter, and what its two characters are added to.
_IEASYS: Final[Mapping[str, str]] = MappingProxyType(dict(pair.split(":") for pair in _words(
    "ALLOC:ALLOC APF:IEAAPF AUTOR:AUTOR AXR:AXR CATALOG:IGGCAT CEE:CEEPRM CLOCK:CLOCK CMD:COMMND CON:CONSOL "
    "COUPLE:COUPLE DEVSUP:DEVSUP DIAG:DIAG EXIT:EXIT FIX:IEAFIX GRSCNF:GRSCNF GRSRNL:GRSRNL GTZ:GTZPRM "
    "HZS:HZSPRM IKJTSO:IKJTSO IOS:IECIOS IXGCNF:IXGCNF IZU:IZUPRM LNK:LNKLST LPA:LPALST MLPA:IEALPA "
    "MSTRJCL:MSTJCL OMVS:BPXPRM OPT:IEAOPT PAK:IEAPAK PROD:IFAPRD PROG:PROG RTLS:CSVRTL SCH:SCHED SMF:SMFPRM "
    "SMS:IGDSMS SSN:IEFSSN SVC:IEASVC UNI:CUNUNI VAL:VATLST")))
_NO_SUFFIX: Final = frozenset({"L", "NONE", "NOJES3", "EXCLUDE", "DEFAULT", ""})
_LOADXX: Final[Mapping[str, str]] = MappingProxyType({"SYSPARM": "IEASYS", "IEASYM": "IEASYM", "NUCLST": "NUCLST"})
_LOAD_FILTERS: Final = ("HWNAME", "LPARNAME", "VMUSERID")

# Its control statements stand in column 1. ")N" is a tab stop or a comment of a panel and tells nothing.
_CONTROL: Final = re.compile(
    r"^\)(?:BLANK|CM|DEFAULT|DO|DOT|ELSE|END(?:DO|DOT|REXX|SEL)|IF|IM|ITERATE|LEAVE|NOP|REXX|SEL|SETF?|TBA?)(?!\S)", re.MULTILINE)
_REXX_TOKEN: Final = re.compile(r"/\*|'(?:[^'\n]|'')*'?|\"(?:[^\"\n]|\"\")*\"?|,[ \t]*\n")
_REXX_COMMENT: Final = re.compile(r"/\*|\*/")
_REXX_LABEL: Final = re.compile(r"^[ \t]*+([A-Za-z@#$!?_][\w@#$!?]*)\s*:", re.MULTILINE)
# Where a clause begins; each string stands there as quotes around a filler, so that no word of a text is one of the exec.
_REXX_CLAUSE: Final = r"(?:^|[;:]|(?<![\w@#$.!?])(?:THEN|ELSE|OTHERWISE)(?![\w@#$.!?]))[ \t]*+"
_REXX_STRING: Final = r"(?:'\0*'|\"\0*\")"
_REXX_USE: Final = re.compile(
    rf"{_REXX_CLAUSE}(?:CALL\s+(?:(?P<text>{_REXX_STRING})|(?P<call>[A-Z@#$][\w@#$]*)|(?P<made>\())|(?P<interpret>INTERPRET)\s"
    rf"|(?:ADDRESS\s+(?:[\w@#$!?.]+|{_REXX_STRING})\s+)?(?P<command>{_REXX_STRING}))", re.IGNORECASE | re.MULTILINE)
_REXX_COMMAND: Final = re.compile(r"\s*(?:(?:EX|EXEC)\s+'(?P<exec>[^'\"\n]+)'|%(?P<cmd>[A-Z@#$][A-Z0-9@#$]{0,7})(?![A-Z0-9@#$]))", re.IGNORECASE)
_REXX_BEGINS: Final = re.compile(r"\s*(?:[\w@#$!?]+[ \t]*:[ \t]*)?/\*(?P<rexx>[^\n]*REXX)?", re.IGNORECASE)
# An exec without the word REXX: clauses that no other language has, or a call in a text that is neither PL/I, C nor CLIST.
_REXX_OWN_CLAUSE: Final = re.compile(
    rf"{_REXX_CLAUSE}(?:(?:SAY|PULL|ARG)[ \t]+[\w@#$!?'\"(.]|PARSE\s+(?:UPPER\s+)?(?:ARG|EXTERNAL|NUMERIC|PULL|SOURCE|VALUE|VAR|VERSION)\b|SIGNAL\s+ON\s"
    r"|ADDRESS\s+['\"]?(?:TSO|ISPEXEC|ISREDIT|MVS|LINK|LINKMVS|LINKPGM|ATTACH|SYSCALL|SDSF|CONSOLE)\b)", re.IGNORECASE | re.MULTILINE)
_REXX_CALL: Final = re.compile(r"^[ \t]*+CALL[ \t]+[A-Z@#$][\w@#$]*+(?![ \t]*[(])", re.IGNORECASE | re.MULTILINE)
_NOT_REXX: Final = re.compile(r";[ \t]*+(?:[0-9]{8}[ \t]*+)?$|&[A-Z]|^[ \t]*+PROC[ \t]+[0-9]", re.IGNORECASE | re.MULTILINE)
# The first record of JCL: a statement, or one for JES or for a scheduler; of a skeleton also a control statement.
_BEGINS: Final = re.compile(r"//|%%|/\*(?!REXX)[A-Z$]+(?:\s|\Z)")
_REXX_OWN: Final = _words(
    "ON OFF VALUE TIME DATE RANDOM TRACE LINEIN LINEOUT CHARIN CHAROUT STREAM SYSCALLS OUTTRAP MSG PROMPT SYSDSN "
    "LISTDSI SYSVAR MVSVAR STORAGE SYSCPUS SETLANG GETMSG BPXWDYN BPXWUNIX SYNTAX ALTLIB LENGTH SUBSTR")


@dataclass(frozen=True)
class Site:
    """What the site map gives for the one system meant; empty without a map or with no one system:
    its symbols, its procedure libraries, and each kind's libraries in search order."""

    symbols: Mapping[str, str] = field(default_factory=dict)
    procedures: tuple[str, ...] = ()
    orders: tuple[tuple[str, ...], ...] = ()

    def order_with(self, library: str) -> tuple[str, ...]:
        return next((order for order in self.orders if library in order), ())


@dataclass(frozen=True)
class Operand:
    key: str  # empty for a positional one
    value: str
    line: int


@dataclass(frozen=True)
class Statement:
    """One JCL statement with its continuation lines joined; "complete" is false when a comma says
    that it goes on and it does not, or when its operation is not a JCL one."""

    name: str
    operation: str
    operands: tuple[Operand, ...]
    line: int
    complete: bool = True
    data: list[str] = field(default_factory=list, compare=False, repr=False)  # the records behind DD * and DD DATA
    written: str = field(default="", compare=False)  # its first record

    def value(self, *keys: str) -> Operand | None:
        return next((one for one in self.operands if one.key in keys), None)

    @property
    def first(self) -> str:
        return self.operands[0].value if self.operands and not self.operands[0].key else ""


@dataclass(frozen=True)
class Reference:
    """One name that stands in a text: how it is used, the name as written, the member and line where
    it stands, and either the member with its libraries in search order (None: one that is not
    known) or the reason it cannot be followed."""

    how: str
    written: str
    found_in: str
    line: int
    member: str = ""
    libraries: tuple[str | None, ...] = ()
    reason: str = ""
    detail: str = ""
    what: What = "other"
    # The search may go on in libraries that nothing here names (the system's, or JES's choice).
    open_end: bool = False
    # The values the named procedure starts with.
    scope: Scope | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Changed:
    """A value given in place of a procedure's own default."""

    symbol: str
    value: str
    default: str
    found_in: str
    line: int


@dataclass(frozen=True)
class Given:
    """A value an EXEC gives a symbol, or why it has none that can be used, and where it stands."""

    value: str
    fault: tuple[str, str] | None
    found_in: str
    line: int


@dataclass(frozen=True)
class Told:
    """What stands at one place as z/OS takes it; with `why` it is not known here, and `text` is what is written there. `odd`: what the step is
    told that takes it, for its form is not carried out here."""

    text: str = ""
    why: str = ""
    odd: str = ""


@dataclass(frozen=True)
class Dd:
    """One DD statement as it stands: its `place` in a concatenation; its operands by their key, DSN for DSNAME too, a positional one as a
    key without a value; and behind the EXEC of a procedure the `step` that it is for ("": the first)."""

    name: str
    place: int
    operands: Mapping[str, Told]
    data: tuple[str, ...]  # the records behind DD *
    found_in: str
    line: int
    step: str = ""
    symbols: Mapping[str, str | None] = field(default_factory=dict)  # that it uses behind the EXEC of a procedure, with their values there; None: not known


@dataclass(frozen=True)
class Unread:
    """A place at which any statement can stand: `what` was not read, an INCLUDE or the rest of a member."""

    what: str


@dataclass
class Step:
    """One EXEC as it stands: of a program, or of a procedure, whose own steps are `inside`. `operands` are its PARM, PARMDD and COND, each
    with the step that it names, and `dds` the statements behind it. `mcp/job_steps.py` puts together what these change in a procedure."""

    name: str
    found_in: str
    line: int
    doubts: list[str]  # why z/OS may take another one, or this one otherwise
    under: tuple[str, ...] = ()  # what decides whether it runs: the IF statements around it, and operands of JOB
    program: Told = Told()
    procedure: Told = Told()
    operands: list[tuple[str, str, Told]] = field(default_factory=list)
    dds: list[Dd | Unread] = field(default_factory=list)
    inside: list[Step] = field(default_factory=list)
    owned: dict[str, str | None] = field(default_factory=dict)  # symbols to which its EXEC or the PROC statement gives a value; None: not one that is known


@dataclass
class Job:
    """What one JOB statement holds: the DD statements before its first step, and its steps."""

    name: str = ""
    dds: list[Dd | Unread] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    late: list[tuple[int, str]] = field(default_factory=list)  # a doubt on every step from this number on


@dataclass
class Call:
    """What the DD statements after one EXEC of a procedure put in place of the procedure's own data
    sets, by step (empty: its first), DD name and place in a concatenation. It is complete only once
    the next EXEC or the end of the job is reached, so the procedure is gone through after that."""

    replaced: dict[tuple[str, str, int], str] = field(default_factory=dict)
    unread: str = ""  # an INCLUDE among them that was not read in full
    step: str = ""
    name: str = ""
    place: int = 0

    def add(self, one: Statement, found_in: str) -> None:
        if one.name:
            before, dot, after = one.name.partition(".")
            self.step, self.name, self.place = (before, after, 0) if dot else (self.step, before, 0)
        else:
            self.place += 1
        data_set = one.value("DSN", "DSNAME")
        # With one of these the procedure's data set is not read either; without a value it still is.
        other = next((f"{key}={found.value}" for key in ("SYSOUT", "PATH", "DDNAME")
                      if (found := one.value(key)) and found.value), "")
        if data_set is not None or other or one.first in ("*", "DATA", "DUMMY"):
            written = data_set.value if data_set else other or f"DD {one.first}"
            self.replaced[self.step, self.name, self.place] = f"{written} in {found_in} line {one.line}"


@dataclass
class Scope:
    """What holds at one place of a job: symbol values, the search order and in-stream procedures."""

    symbols: dict[str, str] = field(default_factory=dict)
    # Symbols that have no usable value, each with the reason and its detail.
    unusable: dict[str, tuple[str, str]] = field(default_factory=dict)
    order: tuple[str | None, ...] = ()
    jes: bool = False
    in_stream: dict[str, tuple[str, tuple[Statement, ...]]] = field(default_factory=dict)  # name -> member, body
    active: tuple[str, ...] = ()
    unread: str = ""  # an INCLUDE that was not read in full: it may have set any symbol
    doubts: list[str] = field(default_factory=list)  # for each step from here on
    under: list[str] = field(default_factory=list)  # what decides whether a step at this place runs
    given: dict[str, Given] = field(default_factory=dict)  # by the EXEC of this procedure
    of: Call | None = None  # the call of this procedure
    open: Call | None = None  # the last call made here, whose DD statements may still follow
    # The in-stream procedure of that call: its member, scope and body.
    waiting: tuple[str, Scope, tuple[Statement, ...]] | None = None
    changed: list[Changed] = field(default_factory=list)
    jobs: list[Job] = field(default_factory=lambda: [Job()])
    ran: list[Step] | None = None  # where the steps go that are read here; None: those of the job
    work: list[int] = field(default_factory=lambda: [STATEMENTS_MAX])
    depth: int = 0  # procedures around this place
    caller: Step | None = None  # of this procedure
    behind: tuple[Job, int] | None = None  # in a procedure: the job, and the number of its first step behind the call

    def called(self, given: dict[str, Given], of: Call, step: Step, name: str = "") -> Scope:
        return replace(self, symbols=dict(self.symbols), unusable=dict(self.unusable), given=given, of=of, open=None, ran=step.inside,
                       caller=step, behind=self.behind or (self.jobs[-1], len(self.jobs[-1].steps)),
                       doubts=[*self.doubts], under=[*self.under], depth=self.depth + 1, waiting=None, in_stream=dict(self.in_stream), active=(*self.active, name) if name else self.active)

    def lose(self, include: str) -> None:
        self.unread = include
        if self.open is not None:
            self.open.unread = include
        self.unusable.update((name, ("include", include)) for name in self.symbols)
        self.symbols.clear()


class TooMuch(Exception):
    """More statements than one follow call reads."""


class _NoValue(Exception):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason, self.detail = reason, detail

    @property
    def text(self) -> str:
        return NOT_FOLLOWED[self.reason].format(detail=self.detail)


class Brought(NamedTuple):
    """What is sent back for an INCLUDE that was read."""

    member: str
    text: str
    whole: bool
    doubt: str = ""  # why z/OS may take another member


type Reading = Generator[Reference, Brought | None]


# ---- JCL statements ---------------------------------------------------------------------------

def _operands(pieces: Sequence[tuple[int, str]], every: bool = False) -> tuple[Operand, ...]:
    """The operands of a statement's joined records, split at the commas outside brackets and
    apostrophes, each with the line it starts on; `every`: also those that are left out between two commas."""
    found: list[Operand] = []
    depth, quoted, text, line = 0, False, "", 0
    for number, piece in (*pieces, (0, ",")):  # so the comma ends the last one
        for char in piece:
            if char == "," and not depth and not quoted:
                keyed = _KEYED.fullmatch(text)
                found.append(Operand(keyed[1], keyed[2], line) if keyed else Operand("", text, line))
                text = ""
                continue
            line = line if text else number
            quoted ^= char == "'"
            depth += 0 if quoted else (char == "(") - (char == ")")
            text += char
    if text := text[:-1]:  # a bracket or an apostrophe is still open
        keyed = _KEYED.fullmatch(text)
        found.append(Operand(keyed[1], keyed[2], line) if keyed else Operand("", text, line))
    return tuple(one for one in found if every or one.key or one.value)


def _of_jes(card: str) -> bool:
    """Whether a statement for JES can change a step in a way that is not carried out here."""
    word, _, rest = card.partition(" ")
    keys = [one.key or one.value for one in _operands([(1, rest.split()[0])]) if one.key or word == "/*JOBPARM"] if rest.strip() else []
    if word in ("/*JOBPARM", "//*MAIN"):
        return any(key not in (_JOBPARM if word == "/*JOBPARM" else _MAIN) for key in keys)
    if word.startswith("//*"):
        return _JES3.match(card) is not None
    return re.match("[A-Z$]", word[2:]) is not None and word[2:] not in _JES2 and not (word == "/*ROUTE" and not rest.lstrip().startswith("XEQ"))


def statements(text: str) -> tuple[tuple[Statement, ...], bool]:
    """The JCL statements of a text, and whether a JES statement chooses the procedure library.
    Comments and in-stream data, also data that looks like JCL, give none."""
    found: list[Statement] = []
    end: str | None = None  # what ends the in-stream data being passed over; "": any // or /*
    head: tuple[str, str, int, str] | None = None
    pieces: list[tuple[int, str]] = []
    more = quoted = jes = step = late = False
    main = goes_on = ""  # a MAIN of JES3 that ends with a comma; and with a mark in column 72: "remark" or, without one, "open"

    def close(complete: bool = True) -> None:
        nonlocal head, end, more, quoted, step, late
        if head is None:
            return
        name, operation, line, written = head
        if quoted and pieces:  # the apostrophe that is missing would have ended the text here
            pieces[-1] = pieces[-1][0], pieces[-1][1].rstrip()
        whole = complete and not late and _balanced("".join(piece for _, piece in pieces))
        one = Statement(name, operation, _operands(pieces), line, whole, written=written)
        found.append(one)
        head, more, quoted, late = None, False, False, False
        step = step or operation == "EXEC"
        if operation == "XMIT" or (operation == "DD" and one.first in ("*", "DATA")):
            named = one.value("DLM")
            match = _DLM.fullmatch(named.value) if named else None
            end = (match[1] or match[2]).replace("''", "'") if match else "" if one.first == "*" else "/*"

    for number, record in enumerate(text.removesuffix("\n").split("\n"), start=1):
        if end is not None:
            if end and record.startswith(end) or not end and record.startswith("/*"):
                end = None
                continue
            if end or not record.startswith("//"):
                found[-1].data.append(record)
                continue
            end = None
        if _SCHEDULER.match(record):
            found.append(Statement("", _JES, (), number, written=record[:71].rstrip()))
            continue
        if record.startswith(("//*", "/*")):
            card = main + record[3:71].strip() if main and record.startswith("//*") else record[:71].rstrip()
            main = card if card.startswith("//*MAIN ") and card.endswith(",") else ""
            jes = jes or _JES_PROCLIB.match(card) is not None
            if not main and _of_jes(card):
                found.append(Statement("", _JES, (), number, written=card))
            continue
        if not record.startswith("//"):
            if _CONTROL.match(record):
                close(complete=not more)
                found.append(Statement("", _TAILORED, (), number, written=record[:71].rstrip()))
            elif step:  # data without its DD statement, which the system adds
                close(complete=not more)
                found.append(Statement("SYSIN", "DD", (Operand("", "*", number),), number, data=[record]))
                end = ""
            continue
        card = record[:71]
        body, marked = card[2:].lstrip(), record[71:72].strip() != ""
        if goes_on and card.startswith("// ") and body:
            if goes_on == "remark":
                goes_on = "remark" if marked else ""
                continue
            found.append(Statement("", _JES, (), number, written=card.rstrip()))  # z/OS may take it for more of the statement before
        goes_on, behind = "", ""
        if head is not None and more and card.startswith("// ") and body:
            start = 15 if quoted else len(card) - len(body)
            late = late or start > 15  # behind column 16, where z/OS takes no operand
        else:
            ended = head is not None and more
            close(complete=not more or not body and not quoted)
            if not body:
                if not ended:  # else it only ends that statement
                    found.append(Statement("", _NULL, (), number))
                    step = False
                continue
            name, _, rest = card[2:].partition(" ")
            operation, _, _ = rest.lstrip().partition(" ")
            head, pieces = (name, operation if operation in _JCL_OPERATIONS else "", number, card.rstrip()), []
            behind = rest.lstrip()[len(operation):].lstrip()
            start = len(card) - len(behind)
        if head[1] == "IF":
            more, behind = "THEN" not in card.split(), card.partition(" THEN")[2]
        elif head[1] and head[1] not in ("ELSE", "ENDIF", "PEND"):
            stop, quoted = _operand_end(card, start, quoted)
            # A text in apostrophes goes on up to column 71, also over the blanks that a transfer cuts off.
            pieces.append((number, card.ljust(71)[start:] if quoted else card[start:stop]))
            more, behind = quoted or card[start:stop].endswith(","), card[stop:]
        if not more:
            past = marked and not behind and len(card) == 71  # its operands run into column 72, where z/OS does not read them
            goes_on = ("remark" if behind.strip() else "open") if marked and not past else ""
            close(complete=bool(head[1]) and not past)
    close(complete=not more)
    return tuple(found), jes


def _plain(value: str) -> str:
    return value[1:-1].replace("''", "'") if len(value) > 1 and value[0] == value[-1] == "'" else value


def _first(operands: Iterable[Operand]) -> dict[str, Operand]:
    """By symbol: of one given twice on an EXEC or a PROC statement the first text holds."""
    found: dict[str, Operand] = {}
    for one in operands:
        found.setdefault(one.key, one)
    return found


def _listed(value: str) -> list[str]:
    inner = value[1:-1] if value.startswith("(") and value.endswith(")") else value
    return [_plain(one.value or f"{one.key}=") for one in _operands([(1, inner)])] if inner else []


def _filled(text: str, scope: Scope, site: Site, same: Collection[str] = ()) -> str:
    """The text with each symbol replaced by the value that holds here, once; _NoValue without one.
    "same" are the other symbols of the statement: all of its symbols get their values at the same time,
    so none can depend on another. A system symbol counts only where the job can have set none of its name."""
    def value(match: re.Match[str]) -> str:
        if match[2] is None and match[1] in same:
            raise _NoValue("same", f"&{match[1]}")
        return _value(match, scope, site)
    if "&&" in text:
        raise _NoValue("temporary")
    plain = _plain(text)
    if plain != text and "&" in plain:
        raise _NoValue("quoted")
    return _SYMBOL.sub(value, plain)


def _value(match: re.Match[str], scope: Scope, site: Site) -> str:
    """The value that a symbol has here."""
    name = match[1]
    if match[2] is not None:
        raise _NoValue("substring")
    if name in scope.symbols:
        return scope.symbols[name]
    if name in scope.unusable:
        raise _NoValue(*scope.unusable[name])
    if scope.unread:
        raise _NoValue("include", scope.unread)
    if name in site.symbols:
        return site.symbols[name]
    raise _NoValue("symbol", f"&{name}")


def _data_set(written: str, scope: Scope, site: Site) -> tuple[str, str]:
    """(library, member) of a DSN= value that names one member, else _NoValue with the reason."""
    name = _name_of(written, scope, site)
    if GENERATION.fullmatch(name):
        raise _NoValue("generation")
    if not exact_dataset_name(name):
        raise _NoValue("form")
    library, _, member = name.partition("(")
    if not member:
        raise _NoValue("data_set")
    return library, member[:-1]


def _name_of(written: str, scope: Scope, site: Site) -> str:
    if written.startswith("*."):
        raise _NoValue("back")
    return _filled(written, scope, site)


class _Jcl:
    """One member's statements under a scope that its INCLUDEs share."""

    def __init__(self, found_in: str, site: Site, scope: Scope) -> None:
        self.found_in, self.site, self.scope = found_in, site, scope
        self.step, self.steps, self.dd, self.place = "", 0, "", 0
        self.now: Step | None = None  # the step whose DD statements come

    def reference(self, how: str, written: str, line: int, fault: _NoValue | None = None, *, member: str = "",
                  libraries: tuple[str | None, ...] = (), what: What = "other", open_end: bool = False,
                  scope: Scope | None = None) -> Reference:
        return Reference(how, written, self.found_in, line, member, libraries, fault.reason if fault else "",
                         fault.detail if fault else "", what, open_end, scope)

    def values(self, operands: Mapping[str, Operand]) -> dict[str, Given]:
        """The symbols one statement gives a value, all at the same time: each value may hold the
        symbol's own value so far, and none of another symbol of the statement."""
        found: dict[str, Given] = {}
        for name, one in operands.items():
            fault: tuple[str, str] | None = None
            filled = ""
            try:
                filled = _filled(one.value, self.scope, self.site, operands.keys() - {name})
                if len(filled) > SYMBOL_CHARS_MAX:
                    fault = "symbol", f"&{name}"
            except _NoValue as no:
                fault = (no.reason, no.detail) if no.reason in _KEPT else ("symbol", f"&{name}")
            found[name] = Given(filled, fault, self.found_in, one.line)
        return found

    def assign(self, name: str, one: Given) -> None:
        self.scope.symbols.pop(name, None)
        self.scope.unusable.pop(name, None)
        if one.fault is not None:
            self.scope.unusable[name] = one.fault
        else:
            self.scope.symbols[name] = one.value

    def header(self, statement: Statement) -> None:
        """A PROC statement: its defaults (of one given twice the first), each unless the EXEC gave a value."""
        defaults = _first(one for one in statement.operands if one.key)
        for name, one in self.values(defaults).items():
            self.assign(name, one)
        self.take_given({name: _plain(one.value) for name, one in defaults.items()})
        if self.scope.caller is not None:
            self.scope.caller.owned |= {name: self.scope.symbols.get(name) for name in defaults}

    def take_given(self, defaults: Mapping[str, str]) -> None:
        for name, one in self.scope.given.items():
            self.assign(name, one)
            if one.fault is None and defaults.get(name, one.value) != one.value:
                self.scope.changed.append(Changed(name, one.value, defaults[name], one.found_in, one.line))

    def whole(self, body: Sequence[Statement], *, procedure: bool = False, cut: bool = False) -> Reading:
        """A member or an in-stream procedure from its start to its end; `cut`: only the first part of it is here."""
        yield from self.read(body, procedure=procedure, job=not procedure)
        if cut:
            self.behind(Unread(f"the rest of {self.found_in}"))
            if self.now is not None:
                self.now.doubts.append(REST.format(member=self.found_in))
        yield from self.finish()

    def finish(self) -> Reading:
        """No further DD statement belongs to the last call: go through its in-stream procedure."""
        waiting, self.scope.waiting, self.scope.open = self.scope.waiting, None, None
        if waiting is not None:
            found_in, scope, body = waiting
            yield from _Jcl(found_in, self.site, scope).whole(body, procedure=True)

    def read(self, body: Sequence[Statement], *, procedure: bool = False, job: bool = False) -> Reading:
        """`job`: this is the member with the job, which a null statement ends."""
        at = 0
        if procedure and not (body and body[0].operation == "PROC"):
            self.take_given({})
        while at < len(body):
            one, at = body[at], at + 1
            self.scope.work[0] -= 1
            if self.scope.work[0] < 0:
                raise TooMuch
            if not one.complete:
                yield self.reference(one.operation or "a statement", one.name or "(no name)", one.line,
                                     _NoValue("statement"))
            stop = next((i for i in range(at, len(body)) if body[i].operation == "PEND"), len(body)) if one.operation == "PROC" else 0
            if one.operation == "PROC" and at == 1 and (procedure or all(behind.operation == _NULL for behind in body[stop + 1:])):
                self.header(one)
            elif one.operation == "PROC":
                if stop == len(body):  # so nothing of the member stands behind it
                    yield self.reference("PROC", one.name or "(no name)", one.line, _NoValue("statement"))
                if one.name in self.scope.in_stream:
                    self.doubt(f"{ODD}a second procedure {one.name} in {self.found_in} line {one.line}")
                self.scope.in_stream[one.name] = self.found_in, tuple(body[at - 1:stop])
                at = stop + 1
            elif one.operation == "JOB":
                if at > 1:  # A second job of the member starts with nothing of the first.
                    yield from self.finish()
                    self.scope.symbols, self.scope.unusable, self.scope.in_stream = {}, {}, {}
                    self.scope.order, self.scope.unread, self.scope.doubts, self.now = (), "", [], None
                    self.scope.jobs.append(Job())
                self.scope.jobs[-1].name = one.name
                self.scope.under = [f"{key} of JOB in {self.found_in} line {one.line}" for key in _DECIDE if one.value(key)]
                self.scope.doubts = [*self.odd(one).values()]
                continue
            elif one.operation == _NULL and job:
                behind, at = at, next((i for i in range(at, len(body)) if body[i].operation == "JOB"), len(body))
                for lost in body[behind:at]:
                    if lost.operation == "EXEC":
                        yield self.reference("EXEC", lost.name or "(no name)", lost.line, _NoValue("ended", str(one.line)))
            elif one.operation == "SET":
                # Of one given twice the last holds, unlike on PROC and EXEC.
                for name, value in self.values({operand.key: operand for operand in one.operands if operand.key}).items():
                    if self.scope.behind is not None and self.scope.caller is not None and name not in self.scope.caller.owned:
                        held, number = self.scope.behind
                        held.late.append((number - (self.scope.depth > 1), f"{ODD}what SET {name} in {self.found_in} line {one.line} changes behind its procedure"))
                    elif self.scope.caller is not None and name in self.scope.caller.owned:
                        self.scope.caller.owned[name] = None
                    # One the EXEC gave too: which of the two holds is not decided here.
                    self.assign(name, replace(value, fault=("two_values", f"&{name}")) if name in self.scope.given else value)
            elif one.operation == "IF":
                self.scope.under.append(f"IF of {self.found_in} line {one.line}")
            elif one.operation == "ENDIF":
                if self.scope.under and self.scope.under[-1].startswith("IF "):
                    self.scope.under.pop()
            elif one.operation == "JCLLIB":
                yield from self.order(one)
            elif one.operation == "INCLUDE":
                yield from self.include(one)
            elif one.operation == "EXEC":
                yield from self.execute(one)
            elif one.operation == "DD":
                if self.scope.open is not None:
                    self.scope.open.add(one, self.found_in)
                yield from self.allocate(one)
            if one.operation not in ("EXEC", "DD") and (one.operation != "PROC" or at == 1):  # these tell it at their own place
                for line in self.odd(one).values():
                    self.doubt(line)

    def odd(self, one: Statement) -> dict[str, str]:
        """What of a statement is of a form that is not carried out here, by its operand; "" stands for the whole statement."""
        at, closed, found = f"in {self.found_in} line {one.line}", _CLOSED.get(one.operation), dict[str, str]()
        if not one.complete or "&" in one.name or closed is None and one.operation != "EXEC" and one.operation not in _ANY_KEY | _NO_OPERANDS:
            return {"": not_carried(one.written, at)}
        program, called = one.value("PGM") is not None, one.value("PROC") is not None
        for number, operand in enumerate(one.operands):
            key, dot, _ = operand.key.partition(".")
            if not key:
                fits = one.operation == "JOB" or one.operation in _ANY_KEY - {"SET", "PROC"} or not number and (
                    one.operation == "EXEC" and not (program or called) or one.operation == "DD" and operand.value in _DD_FORMS)
            elif one.operation == "EXEC":  # behind the name of a procedure each other key is a symbol
                fits = key in _EXEC_KEYS and not dot and key != "PROC" and (key != "PGM" or not number) if program else not dot or key in _EXEC_KEYS
                fits = fits and not (key == "PARM" and operand.value.startswith("(") and any(inner.key for inner in _operands([(1, operand.value[1:-1])])))
            else:
                fits = closed is None or key in closed and key not in {before.key for before in one.operands[:number]}
            if fits and (closed is not None or one.operation == "EXEC") and "&" in operand.value and operand.value[0] not in "'(":
                fits = len(_operands([(1, self.told(operand).text)])) < 2  # else the value of a symbol holds more operands
            if not fits:
                text = f"{operand.key}={operand.value}" if key else operand.value
                found[operand.key or operand.value] = not_carried(text, f"of {' '.join(filter(None, (one.operation, one.name)))} {at}")
        return found

    def order(self, one: Statement) -> Iterator[Reference]:
        order: list[str | None] = []
        named = one.value("ORDER")
        if self.scope.order:
            yield self.reference("JCLLIB", named.value if named else one.name or "(no name)", one.line, _NoValue("second"))
            self.scope.order = (None,)
            return
        for written in _listed(named.value) if named else ():
            try:
                library = _filled(written, self.scope, self.site)
                if not exact_dataset_name(library) or "(" in library:
                    raise _NoValue("form")
                order.append(library)
            except _NoValue as fault:
                order.append(None)
                yield self.reference("JCLLIB", written, one.line, fault)
        self.scope.order = tuple(order)

    def searched(self, how: str, operand: Operand, what: What, scope: Scope | None = None) -> Reference:
        """A procedure or an INCLUDE member: the JCLLIB order, then the system's own libraries."""
        try:
            member = _filled(operand.value, self.scope, self.site)
            if not _MEMBER.fullmatch(member):
                raise _NoValue("form")
            own = () if self.scope.jes else self.site.procedures
            libraries = (*self.scope.order, *(one for one in own if one not in self.scope.order))
            if not libraries:
                raise _NoValue("jes" if self.scope.jes else "library")
        except _NoValue as fault:
            return self.reference(how, operand.value, operand.line, fault)
        return self.reference(how, operand.value, operand.line, member=member, libraries=libraries, what=what,
                              open_end=not own, scope=scope)

    def include(self, one: Statement) -> Reading:
        named = one.value("MEMBER")
        if named is None:
            yield self.reference("INCLUDE", one.name or "(no name)", one.line, _NoValue("statement"))
            return
        asked = self.searched("INCLUDE", named, "jcl")
        brought = yield asked
        if brought is None:
            self.lose(asked.member or asked.written)
            return
        if brought.doubt:
            self.doubt(brought.doubt)
        inner = _Jcl(brought.member, self.site, self.scope)
        inner.step, inner.steps, inner.dd, inner.place, inner.now = self.step, self.steps, self.dd, self.place, self.now
        yield from inner.read(statements(brought.text)[0])
        self.step, self.steps, self.dd, self.place, self.now = inner.step, inner.steps, inner.dd, inner.place, inner.now
        if not brought.whole:
            self.lose(brought.member)

    def lose(self, include: str) -> None:
        self.scope.lose(include)
        self.behind(Unread(f"INCLUDE {include}"))
        self.doubt(UNREAD.format(what=f"INCLUDE {include}"))

    def doubt(self, why: str) -> None:
        """Of the step whose DD statements come, and of every later one."""
        self.scope.doubts.append(why)
        if self.now is not None:
            self.now.doubts.append(why)

    def behind(self, one: Dd | Unread) -> None:
        """Keep it with the step that it stands behind, or with the job in front of its first step."""
        if self.now is not None:
            self.now.dds.append(one)
        elif self.scope.ran is None:
            self.scope.jobs[-1].dds.append(one)

    def execute(self, one: Statement) -> Reading:
        yield from self.finish()
        self.step, self.steps, self.dd, self.place = one.name, self.steps + 1, "", 0
        program = one.value("PGM")
        odd = self.odd(one)
        step = self.now = Step(one.name, self.found_in, one.line, [*self.scope.doubts], tuple(self.scope.under))
        step.operands = [(key, of, replace(self.told(operand), odd=odd.pop(operand.key, ""))) for operand in one.operands for key, _, of in [operand.key.partition(".")]
                         if key in ("PARM", "PARMDD", "COND")]
        step.doubts += odd.values()
        (self.scope.jobs[-1].steps if self.scope.ran is None else self.scope.ran).append(step)
        if program is not None:
            back = program.value.startswith("*.")
            step.program = self.known(program.value)
            yield self.reference("EXEC PGM", step.program.text, program.line, _NoValue("back" if back else "program"))
            return
        named = one.value("PROC") or (Operand("", one.first, one.line) if one.first else None)
        if named is None:
            yield self.reference("EXEC", one.name or "(no name)", one.line, _NoValue("statement"))
            return
        given = self.values(_first(operand for operand in one.operands
                                   if operand.key and "." not in operand.key and operand.key not in _EXEC_KEYS))
        step.owned |= {name: one.value if one.fault is None else None for name, one in given.items()}
        call = Call()
        step.procedure = self.known(named.value)
        name = step.procedure.text if not step.procedure.why else ""  # else said by "searched"
        # The job's own procedures come before every library.
        found_in, body = self.scope.in_stream.get(name, ("", None))
        if body is None:
            yield self.searched("EXEC", named, "procedure", self.scope.called(given, call, step))
        elif name in self.scope.active or len(self.scope.active) >= NESTED_MAX:
            yield self.reference("EXEC", named.value, named.line, _NoValue("statement"))
        else:
            self.scope.waiting = found_in, self.scope.called(given, call, step, name), body
        self.scope.open = call

    def known(self, written: str) -> Told:
        """A name with its symbols filled in."""
        try:
            return Told(_name_of(written, self.scope, self.site))
        except _NoValue as fault:
            return Told(written, fault.text)

    def told(self, operand: Operand) -> Told:
        """An operand that z/OS passes on, its symbols filled in, also inside apostrophes; one without a value here stays as it is written. A
        PARM is what the program gets: of a list the values with commas between them, and & for &&."""
        parm, whys = operand.key.partition(".")[0] == "PARM", list[str]()

        def value(match: re.Match[str]) -> str:
            if match[1] is None:
                return "&" if parm else "&&"
            try:
                return _value(match, self.scope, self.site)
            except _NoValue as fault:
                whys.append(fault.text)
                return match[0]
        text = _plain(operand.value)
        if parm and text == operand.value and text[:1] + text[-1:] == "()":  # a place that is left out keeps its comma
            text = ",".join(f"{one.key}={one.value}" if one.key else _plain(one.value) for one in _operands([(1, text[1:-1])], every=True))
        return Told(_PASSED_ON.sub(value, text), "; ".join(dict.fromkeys(whys)))

    def keep(self, one: Statement) -> None:
        """This DD statement as it stands."""
        operands = {one.first: Told()} if one.first in _DD_FORMS else {}
        for operand in one.operands:
            if operand.key in ("DSN", "DSNAME"):
                operands.setdefault("DSN", self.known(operand.value))
            elif operand.key:
                operands.setdefault(operand.key, self.told(operand))
        odd = self.odd(one)
        if self.dd.rpartition(".")[2] in _CATALOGS:
            odd[""] = not_carried(one.written, f"in {self.found_in} line {one.line}")
        for key, line in odd.items():
            operands[key] = replace(operands.get(key, Told(key or one.written)), odd=line)
        of = self.scope.open
        used = {match[1]: self.scope.symbols.get(match[1]) for operand in one.operands for match in _SYMBOL.finditer(f"{operand.key}={operand.value}")} if of is not None else {}
        self.behind(Dd(self.dd.partition(".")[2] or self.dd, self.place, operands, tuple(one.data), self.found_in, one.line, of.step if of is not None else "", used))

    def allocate(self, one: Statement) -> Iterator[Reference]:
        if one.name:
            self.dd, self.place = one.name, 0
        else:
            self.place += 1
        self.keep(one)
        data_set = one.value("DSN", "DSNAME")
        if data_set is None or _plain(data_set.value) == "NULLFILE":
            return
        written = self.known(data_set.value).text
        dd = self.dd.rpartition(".")[2]
        how = "DD " + (self.dd if "." in self.dd or not self.step else f"{self.step}.{self.dd}")
        of = self.scope.of or Call()
        by = of.replaced.get((self.step, dd, self.place)) or (
            of.replaced.get(("", dd, self.place)) if self.steps == 1 else None)
        disposition = one.value("DISP")
        status = (_listed(disposition.value) or [""])[0] if disposition else "SHR"
        try:
            if by is not None:
                raise _NoValue("replaced", by)
            if of.unread:
                raise _NoValue("include_dd", of.unread)
            library, member = _data_set(data_set.value, self.scope, self.site)
            if status not in ("SHR", "OLD"):
                raise _NoValue("written")
            if dd in _LOAD_DDS:
                raise _NoValue("load")
        except _NoValue as fault:
            yield self.reference(how, written, data_set.line, fault)
            return
        yield self.reference(how, written, data_set.line, member=member, libraries=(library,))


# ---- LOADxx, IEASYSxx and REXX ----------------------------------------------------------------

def _suffixes(how: str, prefix: str, value: str, line: int, found_in: str, libraries: tuple[str, ...], site: Site,
              what: What = "other", fault: str = "") -> Iterator[Reference]:
    for written in _listed(value):
        try:
            suffix = _filled(written, Scope(), site)
            if suffix in _NO_SUFFIX:
                continue
            if fault:
                raise _NoValue(fault)
            if not re.fullmatch(r"[A-Z0-9#$@]{2}", suffix):
                raise _NoValue("suffix")
        except _NoValue as no:
            yield Reference(how, written, found_in, line, reason=no.reason, detail=no.detail)
            continue
        yield Reference(how, written, found_in, line, prefix + suffix, libraries, what=what)


def _load(text: str, found_in: str, site: Site) -> Iterator[Reference]:
    """LOADxx. The statements after HWNAME, LPARNAME or VMUSERID are for that system only: the
    libraries of such a block are those before the first of these and its own."""
    blocks: list[tuple[str, list[str], list[tuple[str, str, int]]]] = [("", [], [])]
    before = ""
    for number, record in enumerate(text.split("\n"), start=1):
        word, value = (record[:71].split(maxsplit=1) + ["", ""])[:2]
        if word.startswith("*") or not word:
            continue
        value = value.strip()
        if word in _LOAD_FILTERS:
            shown = f" for {word} {value.split(' ')[0]}" if value else ""
            if before in _LOAD_FILTERS:
                blocks[-1] = (blocks[-1][0] + shown, *blocks[-1][1:])
            else:
                blocks.append((shown, [], []))
        elif word == "PARMLIB" and value:
            blocks[-1][1].append(value.split()[0])
        elif word in _LOADXX and value:
            blocks[-1][2].append((word, value.split()[0], number))
        elif word not in ("IODF", "SYSCAT", "NUCLEUS", "SYSPLEX", "ARCHLVL", "INITSQA", "MACHMIG", "DYNCPADD", "PARMLIB"):
            yield Reference(word, value or word, found_in, number, reason="parameter")
        before = word
    for at, (shown, own, uses) in enumerate(blocks):
        libraries = tuple(dict.fromkeys([*blocks[0][1], *own, "SYS1.PARMLIB"]))
        usable = all(exact_dataset_name(one) and "(" not in one for one in libraries)
        for word, value, number in uses:
            # A PARMLIB of another system's statements may be this one's too: that is not decided here.
            differ = any(block[1] for index, block in enumerate(blocks) if index not in (0, at))
            fault = "order" if not usable else "systems" if differ else ""
            yield from _suffixes(word + shown, _LOADXX[word], value, number, found_in, libraries, site,
                                 "ieasys" if word == "SYSPARM" else "other", fault)


def _ieasys(text: str, found_in: str, site: Site, libraries: tuple[str, ...]) -> Iterator[Reference]:
    """IEASYSxx: a parameter field per record up to its first blank; the system stops reading at the
    first one that does not end with a comma."""
    pieces: list[tuple[int, str]] = []
    records = text.split("\n")
    for number, record in enumerate(records, start=1):
        card = record[:71].strip()
        if not card or card.startswith("*"):
            continue
        pieces.append((number, card[:_operand_end(card, 0, False)[0]]))
        if not pieces[-1][1].endswith(","):
            rest = next((n for n, one in enumerate(records[number:], start=number + 1) if _KEYED.match(one.strip())), 0)
            if rest:
                yield Reference("a parameter", records[rest - 1].split()[0][:44], found_in, rest, reason="statement")
            break
    for one in _operands(pieces):
        if one.key in _IEASYS:
            yield from _suffixes(one.key, _IEASYS[one.key], one.value, one.line, found_in, libraries, site)
        else:
            yield Reference("a parameter", one.key or one.value, found_in, one.line, reason="parameter")


def _rexx_texts(text: str) -> tuple[str, str]:
    """The text with its comments blanked, and the same with every string filled, each character in its place. A comment can hold
    another one, a comment sign in a string is none, and a comma at the end of a line joins the next one to it."""
    plain, filled, at = list[str](), list[str](), 0
    while token := _REXX_TOKEN.search(text, at):
        one, end = token[0], token.end()
        if one == "/*":
            depth = 1
            while depth and (sign := _REXX_COMMENT.search(text, end)):
                depth, end = depth + (1 if sign[0] == "/*" else -1), sign.end()
            end = len(text) if depth else end
            blank = re.sub(r"[^\n]", " ", text[token.start():end])
            parts = blank, blank
        elif one[0] == ",":
            parts = one, " " * len(one)
        else:
            closed = len(one) > 1 and one[-1] == one[0]
            parts = one, one[0] + "\0" * (len(one) - 1 - closed) + one[0] * closed
        plain += text[at:token.start()], parts[0]
        filled += text[at:token.start()], parts[1]
        at = end
    return "".join([*plain, text[at:]]), "".join([*filled, text[at:]])


def _rexx(text: str, found_in: str, site: Site) -> Iterator[Reference]:
    """CALL name, and "%name" and "EXEC 'library(member)'" where the string is a command. A function written name(...) is not told
    apart from an array or a built-in one and is not looked for."""
    plain, filled = _rexx_texts(text)
    labels = {name.upper() for name in _REXX_LABEL.findall(filled)}
    libraries = site.order_with(found_in.partition("(")[0])
    for match in _REXX_USE.finditer(filled):
        line = plain.count("\n", 0, match.end()) + 1
        if match["interpret"] or match["made"]:
            yield Reference("REXX", "INTERPRET" if match["interpret"] else "CALL (", found_in, line, reason="dynamic")
            continue
        string = match["text"] or match["command"]
        said = "" if string is None else plain[match.end() - len(string):match.end()]
        said = said[1:-1].replace(said[:1] * 2, said[:1])
        written = said if match["text"] else match["call"] or ""
        if match["command"]:
            if (command := _REXX_COMMAND.match(said)) is None:
                continue
            if command["exec"]:
                try:
                    library, member = _data_set(command["exec"].upper(), Scope(), site)
                    yield Reference("REXX EXEC", command["exec"], found_in, line, member, (library,), what="rexx")
                except _NoValue as fault:
                    yield Reference("REXX EXEC", command["exec"], found_in, line, reason=fault.reason, detail=fault.detail)
                continue
            written = command["cmd"]
        name = written.upper()
        if name in _REXX_OWN or match["call"] and name in labels:
            continue
        reason = "form" if not _MEMBER.fullmatch(name) else "" if libraries else "library"
        yield Reference("REXX call", written or "''", found_in, line, "" if reason else name,
                        () if reason else libraries, reason, what="rexx")


# ---- one text ---------------------------------------------------------------------------------

def begins_with_jcl(text: str) -> bool:
    first = next((record for record in text.split("\n") if record.strip()), "")
    return _BEGINS.match(first) is not None or _CONTROL.match(first) is not None


def _is_rexx(text: str) -> bool:
    """An exec begins with a comment, also behind a label. Where that does not say REXX, its clauses do."""
    begins = _REXX_BEGINS.match(text)
    if begins is None or begins["rexx"]:
        return begins is not None
    filled = _rexx_texts(text)[1]
    return _REXX_OWN_CLAUSE.search(filled) is not None or _REXX_CALL.search(filled) is not None and _NOT_REXX.search(filled) is None


def what_is(target: str, text: str) -> What:
    """What a text is, by its member name and its first lines."""
    member = target.partition("(")[2].removesuffix(")")
    if begins_with_jcl(text):
        if _CONTROL.search(text) and any(one.operation == _TAILORED for one in statements(text)[0]):
            return "skeleton"
        if any(one.operation not in ("", _NULL, _JES) for one in statements("\n".join(text.split("\n")[:200]))[0]):
            return "jcl"
    if re.fullmatch(r"LOAD[A-Z0-9#$@]{2}", member):
        return "load"
    if re.fullmatch(r"IEASYS[A-Z0-9#$@]{2}", member):
        return "ieasys"
    return "rexx" if _is_rexx(text) else "other"


def read(text: str, what: What, found_in: str, site: Site, scope: Scope | None = None,
         libraries: tuple[str, ...] = (), cut: bool = False) -> Reading:
    """Every reference of one text in its order. Send what an INCLUDE "Brought" after one that was
    read, None after any other. "scope" is the one a procedure's reference carries; "libraries" is the
    order the member itself was found in, for the members that an IEASYSxx names; "cut": only the first
    part of JCL is here."""
    if what in ("jcl", "procedure"):
        body, jes = statements(text)
        scope = scope or Scope()
        scope.jes = scope.jes or jes
        yield from _Jcl(found_in, site, scope).whole(body, procedure=what == "procedure", cut=cut)
        return
    own = found_in.partition("(")[0]
    if what == "load":
        yield from _load(text, found_in, site)
    elif what == "ieasys":
        yield from _ieasys(text, found_in, site, libraries or site.order_with(own) or (own,))
    elif what == "rexx":
        yield from _rexx(text, found_in, site)
