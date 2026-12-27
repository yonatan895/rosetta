"""A dump as IPCS shows it to a batch job (ADR-0032): the fixed reports, the commands that make them, and what is told of them.

A caller names a report, an address and an address space, and never a command. Each report stands in the listing behind a line of our
own that holds the job's id. So nothing in a dump can pass for the begin of a report, and one that IPCS did not make is seen as missing.
What the reports look like comes from the books of z/OS 2.2 and 3.2, never yet from a real system.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final

from rosetta.zos_jobs.form import library_name
from rosetta.zos_jobs.reports import Dump, Reason, Refused

# Of one order, in bytes: four lines of a listing for storage, a screen of instructions.
LENGTH_MAX: Final = 256
LENGTH_DEFAULT: Final = 64
_ADDRESS_RE = re.compile(r"[0-9A-F]{1,16}")
_ASID_RE = re.compile(r"[0-9A-F]{1,4}")


@dataclass(frozen=True, slots=True)
class Report:
    """One report. `shows`: how its text is known. `before`: commands whose own output nobody needs."""

    command: str
    says: str
    shows: re.Pattern[str] | None = None
    before: tuple[str, ...] = ()
    storage: bool = True  # it can show what the program had in storage


_MAPPED = ("SUMMARY KEYFIELD TCBERROR NOPRINT NOTERMINAL",)  # it tells IPCS where the modules lie
# What every first look at a dump makes. None is asked for storage, and the lines that hold some all the same are not shown.
FIRST: Final[dict[str, Report]] = {
    "SYSTEM": Report("STATUS SYSTEM", "the system and the time of the dump", re.compile(r"SYSTEM STATUS|PROGRAM (?:PRODUC|REQUEST)ING DUMP")),
    "FAILDATA": Report("STATUS FAILDATA", "the data of the error", re.compile("DIAGNOSTIC DATA REPORT")),
    "KEYFIELD": Report("SUMMARY KEYFIELD REGISTERS TCBERROR", "the task that failed", re.compile("K E Y F I E L D S")),
    "CEEDUMP": Report("VERBEXIT LEDATA 'CEEDUMP'", "the traceback of Language Environment", re.compile("TRACEBACK:")),
}
# The reports on request, by the word of the order.
SECTIONS: Final[dict[str, Report]] = {
    "where": Report("WHERE {address}. ASID(X'{asid}')", "what lies at the address", before=_MAPPED, storage=False),
    "code": Report("LIST {address}. ASID(X'{asid}') LENGTH({length}) INSTRUCTION", "the instructions at the address"),
    "storage": Report("LIST {address}. ASID(X'{asid}') LENGTH({length}) AREA", "the storage at the address"),
    "trace": Report("SYSTRACE TIME(LOCAL)", "the system trace", storage=False),
    "blocks": Report("SUMMARY FORMAT TCBERROR EXCLUDE(GLOBAL)", "the control blocks of the task that failed"),
    "conditions": Report("VERBEXIT LEDATA 'CM'", "the conditions of Language Environment"),
    "stack": Report("VERBEXIT LEDATA 'STACK'", "the stack of Language Environment"),
    "cobol": Report("VERBEXIT LEDATA 'COMP(COBOL)'", "the COBOL control blocks"),
    "pli": Report("VERBEXIT LEDATA 'COMP(PLI)'", "the PL/I control blocks"),
    "c": Report("VERBEXIT LEDATA 'COMP(C)'", "the C control blocks"),
    "errors": Report("VERBEXIT LOGDATA", "the error records of the system", storage=False),
    "console": Report("VERBEXIT MTRACE", "the last messages of the console", storage=False),
}
_AT_AN_ADDRESS: Final = frozenset({"where", "code", "storage"})


@dataclass(frozen=True, slots=True)
class Look:
    """What a job is to make of one dump, checked. `section` is None for the first look."""

    dump: str
    section: str | None = None
    address: str = ""
    asid: str = ""
    length: int = 0

    def record(self) -> str:
        """The one line of the job's first data set: for the person who looks there."""
        return " ".join(filter(None, (self.dump, self.section, self.address, self.asid, str(self.length or ""))))

    def commands(self, job_id: str) -> tuple[str, ...]:
        """The lines between the begin of the IPCS session and its end."""
        reports = FIRST if self.section is None else {self.section.upper(): SECTIONS[self.section]}
        lines = [f"NOTE 'DUMP {self.dump}'"]
        for name, report in reports.items():
            made = report.command.format(address=self.address, asid=self.asid, length=self.length)
            lines += [*report.before, f"NOTE 'ROSETTA {job_id} {name}'", made]
        return (*lines, f"NOTE 'ROSETTA {job_id} END'")


def look(dump: str, section: str | None = None, address: str | None = None, asid: str | None = None, length: int | None = None) -> Look:
    """`Refused` for a name, a report, an address or a length that is none."""
    name = library_name(dump)
    if name is None:
        raise Refused(Reason.BAD_NAME)
    if section is None or section not in _AT_AN_ADDRESS:
        if section not in (None, *SECTIONS) or address or asid or length:
            raise Refused(Reason.BAD_SECTION)
        return Look(name, section)
    at, space = (address or "").upper().replace("_", ""), (asid or "").upper()
    if _ADDRESS_RE.fullmatch(at) and len(at) <= 8:
        at = f"{int(at, 16) & 0x7FFFFFFF:08X}"  # the first bit of a PSW or of a register is the addressing mode
    size = 0 if section == "where" else LENGTH_DEFAULT if length is None else length
    if not _ADDRESS_RE.fullmatch(at) or not _ASID_RE.fullmatch(space) or not (1 <= size <= LENGTH_MAX or section == "where" and not length):
        raise Refused(Reason.BAD_SECTION)
    return Look(name, section, at, space.rjust(4, "0"), size)


_COMMANDS = [re.escape(one) for report in (*FIRST.values(), *SECTIONS.values()) for one in (report.command, *report.before)]
_HOLES = {r"\{address\}": _ADDRESS_RE.pattern, r"\{asid\}": "[0-9A-F]{4}", r"\{length\}": "[1-9][0-9]{0,2}"}
for _hole, _form in _HOLES.items():
    _COMMANDS = [one.replace(_hole, _form) for one in _COMMANDS]
# The only lines that a template takes for its reports.
LINE: Final = re.compile(rf"NOTE '(?:DUMP [A-Z0-9#$@.-]{{3,44}}|ROSETTA J[0-9A-Z]{{7}} [A-Z]{{1,10}})'|{'|'.join(_COMMANDS)}")


# --- What the listing says ---------------------------------------------------------------------------

_MARK_RE = re.compile(r"ROSETTA (J[0-9A-Z]{7}) ([A-Z]{1,10})")
_CODE_RE = re.compile(r"\b(?:BLS|IKJ|IDC|IEC|ICH|CEE|CSV)[0-9]{3,5}[A-Z]\b")
# What comes when the directory of an earlier job is not there, as it should be, and when one is made. IDC3009I has the reason of any
# failure, and is expected only directly behind the message that nothing was there to delete.
_EXPECTED_RE = re.compile(r"IDC(?:0[0-9]{3}|3012)I")
_STOPPED_RE = re.compile(r"IKJ56641I +([A-Z#$@][A-Z0-9#$@]{0,7}) ENDED DUE TO ERROR")
_ABEND_CODE_RE = re.compile(r"\b(SYSTEM|USER) ABEND CODE +([0-9A-F]{3,4})\b")
_NO_IPCS_RE = re.compile(r"IKJ56500I COMMAND IPCS NOT FOUND")
_SAID_MAX = 40
_WORD = r"[0-9A-F]{8}"
_WORDS = rf"{_WORD}(?:_{_WORD})?"
# A row of storage, in the forms that the books show: an offset and data, however short; an address with a period, or the low half of one
# behind an underscore; words alone, of 4 or 8 bytes; and data with its characters beside it.
_ROW = (
    rf"\+[0-9A-F_]+\.?\s+(?:[0-9A-F]{{2,}}\b|.*?{_WORD}\b)|(?:{_WORDS}|_[0-9A-F]{{7}})\.(?:[\s:]|\Z)|_[0-9A-F]{{7}}\s"
    rf"|{_WORDS}\s+{_WORDS}\s+{_WORD}|{_WORD}_{_WORD}\s+{_WORD}|.*{_WORDS}\s+{_WORDS}.*[|*\]].*[|*\]]\s*\Z")
_ROW_RE = re.compile(rf"\s*(?:{_ROW})")
_STORAGE_RE = re.compile(rf"\s*(?:{_ROW}|.*\|.*\|\s*\Z)")  # or the characters alone, between two bars
# A message can go on for two more lines. Only an address with its period is known at once as a report behind one.
_MESSAGE_GOES_ON: Final = 2
_ANSWER_RE = re.compile(r"(?:.*[\s_])?[0-9A-F]{4,8}\.\s")
_TRACEBACK_ROWS_MAX = 50
# What stands behind a traceback, and how many other lines, such as the head of a page, may stand in one.
_AFTER_TRACEBACK_RE = re.compile(r"\s*(?:Condition Information|Parameters|Control Blocks|Storage for|Run-?Time|Enclave|Process|.*(?:Registers|Variables)\b)",
                                 re.IGNORECASE)
_STRANGE_MAX = 4
_FACTS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = tuple((says, re.compile(form, re.IGNORECASE)) for says, form in (
    ("Abend code (system)", r"System abend code: +0?([0-9A-F]{3})\b"),
    ("Abend code (user)", r"User abend code: +([0-9A-F]{3,5})\b"),
    ("Reason code", r"Abend reason code: +([0-9A-F]+)\b"),
    ("Load module", r"Load module name: +(\S+)"),
    ("CSECT", r"(?<!routine )Csect name: +(\S+)"),
    ("Date assembled", r"Date assembled: +(\S+)"),
))
# The order in which they are told, whatever report they come from.
_TOLD: Final = ("Abend code (system)", "Abend code (user)", "Reason code", "Load module", "CSECT", "Date assembled", "Job", "Time of the dump")
_DIFFERENCE_RE = re.compile(r"Register/PSW difference for (R[0-9A-F]{1,2}): +(-?[0-9A-F]+)", re.IGNORECASE)
_PSW_RE = re.compile(rf"\bPSW: +({_WORD}(?:[ _]+{_WORD}){{1,3}})(?:.*?Instruction length: +(\w+))?(?:.*?Interrupt code: +(\w+))?", re.IGNORECASE)
_TEXT_RE = re.compile(r"Failing instruction text: +([0-9A-F]{4,8}(?: +[0-9A-F]{4,8}){0,3})\s*\Z", re.IGNORECASE)
_ASID_IN_RE = re.compile(r"Home ASID: +([0-9A-F]{4})(?:.*?Primary ASID: +([0-9A-F]{4}))?", re.IGNORECASE)
_REGISTERS_RE = re.compile(rf"GR: +((?:{_WORD}(?:_{_WORD})?\s*){{1,8}})\Z", re.IGNORECASE)
_MORE_WORDS_RE = re.compile(rf"\s+((?:{_WORD}(?:_{_WORD})?\s*){{1,8}})\Z", re.IGNORECASE)
_TAKEN_RE = re.compile(r"([0-9]{2}/[0-9]{2}/[0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2})\S* +local", re.IGNORECASE)
_SPACE_RE = re.compile(r"\bASID\.+ +([0-9A-F]{4})\b")
_JOB_RE = re.compile(r"\bJOBNAME +([A-Z#$@*][A-Z0-9#$@*]{0,7})\b")
_BLOCK_PSW_RE = re.compile(rf"\bOPSW\.+ +({_WORD}) +({_WORD})")
_COMPLETION_RE = re.compile(r"\bCMP\.+ +([0-9A-F]{2})([0-9A-F]{3})([0-9A-F]{3})\b")
_ENTRY_RE = re.compile(rf"\bEP\.+ +(\S+).*?\bENTPT\.+ +({_WORD})")
_LEVEL_RE = re.compile(r"Dump of z/OS +([0-9][0-9.]*(?:-[0-9]+)?)\s*-\s*level (differs|same)", re.IGNORECASE)
_IPCS_RE = re.compile(r"BLS21001I IPCS for z/OS +([0-9][0-9.]*(?:-[0-9]+)?)")


def _address(psw: str) -> int:
    """The address in a PSW of two words, or of four."""
    words = re.split(r"[ _]+", psw)
    return int(words[1], 16) & 0x7FFFFFFF if len(words) == 2 else int("".join(words[-2:]), 16)


@dataclass(slots=True)
class DumpScan:
    """Reads the listing line by line, and shows what of it may be shown."""

    job_id: str
    name: str | None = None
    marks: list[str] = field(default_factory=list)
    made: set[str] = field(default_factory=set)
    codes: list[str] = field(default_factory=list)
    said: list[str] = field(default_factory=list)  # the lines with the messages
    traceback: list[str] = field(default_factory=list)
    left_out: int = 0
    stopped: tuple[str, str] | None = None  # the command that ended abnormally, as TSO says it, and its code
    no_ipcs: bool = False
    _nothing_there: bool = False  # the message before said so
    _goes_on: int = 0  # lines that can still belong to the message before
    _facts: dict[str, str] = field(default_factory=dict)
    _differences: list[str] = field(default_factory=list)
    _psw: tuple[str, str, str] | None = None
    _asid: str = ""
    _registers: list[str] = field(default_factory=list)
    _in_registers: bool = False
    _strange: int | None = None  # lines of another form since the last row of the traceback; None outside one
    _entries: list[tuple[str, int]] = field(default_factory=list)
    _block_psw: list[tuple[str, str]] = field(default_factory=list)
    _completions: list[str] = field(default_factory=list)  # of the tasks: system or user, and the code
    _heads: list[str] = field(default_factory=list)  # the lines that can speak of the levels

    def add(self, line: str) -> bool:
        """Take one line; whether it may be shown without having been asked for."""
        if (mark := _MARK_RE.fullmatch(line[line.find("ROSETTA "):].rstrip())) and mark[1] == self.job_id:
            self.marks.append(mark[2])
            self._in_registers, self._strange, self._goes_on = False, None, 0
            return False
        if self.name is None and not self.marks and (named := re.fullmatch(r"\W{0,3}DUMP ([A-Z0-9#$@.-]+)", line.rstrip())):
            self.name = named[1]
        shown = not (_STORAGE_RE.match(line) or _STORAGE_RE.match(line[1:]))
        if shown:  # storage can hold the text of a message
            self.message(line)
        now = self.marks[-1] if self.marks else ""
        report = FIRST.get(now)
        if report is None:
            self._section(now, line)
            # Storage only where a section was asked for. A mark that this release does not know is none.
            shown = shown or now.lower() in SECTIONS
            self.left_out += not shown
            return shown
        if report.shows and report.shows.search(line.upper()):
            self.made.add(now)
        if now == "CEEDUMP":
            shown = self._language(line)
        elif now == "FAILDATA":
            self._error(line)
        elif now == "KEYFIELD":
            self._task(line)
        elif taken := _TAKEN_RE.search(line):
            self._facts.setdefault("Time of the dump", f"{taken[1]} local")
        self.left_out += not shown
        return shown

    def logged(self, line: str) -> bool:
        """The same for a line of the job's log, where a text between two bars is a message in a box."""
        shown = not (_ROW_RE.match(line) or _ROW_RE.match(line[1:]))
        self.left_out += not shown
        return shown

    def _section(self, now: str, line: str) -> None:
        """Whether IPCS made the report: by a line that is neither a message, nor the rest of one, nor a heading."""
        text = (line[1:] if line[:1] in "01-" else line).strip()
        if _CODE_RE.search(line):
            self._goes_on = _MESSAGE_GOES_ON
        elif text and "IPCS PRINT LOG" not in line and not text.startswith("LIST "):
            if not self._goes_on or _ANSWER_RE.match(text):
                self.made.add(now)
            self._goes_on = max(0, self._goes_on - 1)

    def message(self, line: str) -> None:
        """What IPCS and TSO say, here or in the output of TSO."""
        found = _CODE_RE.findall(line)
        codes = [code for code in found if not (_EXPECTED_RE.match(code) or code == "IDC3009I" and self._nothing_there)]
        if found:
            self._nothing_there = found[-1] == "IDC3012I"
        if codes and len(self.said) < _SAID_MAX:
            self.said.append(line.strip())
        if stopped := _STOPPED_RE.search(line):
            self.stopped = (stopped[1], "")
        elif self.stopped and not self.stopped[1] and (abend := _ABEND_CODE_RE.search(line)):
            self.stopped = (self.stopped[0], f"S{abend[2][-3:]}" if abend[1] == "SYSTEM" else f"U{abend[2]:0>4}")
        self.no_ipcs = self.no_ipcs or bool(_NO_IPCS_RE.search(line))
        self.codes += [code for code in dict.fromkeys(codes) if code not in self.codes]
        if re.search(r"Dump of z/OS|level (?:differs|same)|BLS21001I|IPCS level", line, re.IGNORECASE) and len(self._heads) < 20:
            self._heads.append(line.strip())

    def _error(self, line: str) -> None:
        for says, form in _FACTS:
            if says not in self._facts and (found := form.search(line)):
                self._facts[says] = found[1].upper()
        if found := _DIFFERENCE_RE.search(line):
            self._differences.append(f"{found[1].upper()} {found[2].upper()}")
        if self._psw is None and (found := _PSW_RE.search(line)) and "ENTRY" not in line.upper():
            self._psw = " ".join(re.split(r"[ _]+", found[1])), found[2] or "", found[3] or ""
        if found := _TEXT_RE.search(line):
            self._facts.setdefault("Text near the PSW", found[1].upper())
        if not self._asid and (found := _ASID_IN_RE.search(line)):
            self._asid = found[2] or found[1]
        found = _REGISTERS_RE.search(line) or (_MORE_WORDS_RE.fullmatch(line) if self._in_registers else None)
        if found and sum(len(one.split()) for one in self._registers) < 16:
            self._registers.append(" ".join(found[1].upper().split()))
        self._in_registers = bool(found)

    def _task(self, line: str) -> None:
        if found := _JOB_RE.search(line):
            self._facts.setdefault("Job", found[1])
        if not self._asid and (found := _SPACE_RE.search(line)):
            self._asid = found[1]
        if (found := _COMPLETION_RE.search(line)) and (found[2] + found[3]).strip("0"):
            code = f"system {found[2]}" if found[2] != "000" else f"user {int(found[3], 16)}"
            self._completions += [code] if code not in self._completions else []
        if found := _BLOCK_PSW_RE.search(line):
            self._block_psw.append((found[1], found[2]))
        if found := _ENTRY_RE.search(line):
            self._entries.append((found[1], int(found[2], 16) & 0x7FFFFFFF))

    def _language(self, line: str) -> bool:
        """Of the report of Language Environment only the traceback is shown: what follows it are control blocks with storage."""
        text = line[1:].rstrip() if line[:1] in "01-+ " else line.rstrip()
        if re.fullmatch(r"\s*Traceback:", text, re.IGNORECASE):
            self._strange = 0
            return True
        if self._strange is None or not text.strip():
            return not text.strip() or bool(_CODE_RE.search(line)) and not _STORAGE_RE.match(text)
        if re.match(r"\s*(?:DSA\s|[0-9]{1,5}\s+\S)|\s{12,}\S", text) and not _STORAGE_RE.match(text):
            self._strange = 0
            self.traceback.append(text)
            return True
        self._strange += 1
        if _AFTER_TRACEBACK_RE.match(text) or _STORAGE_RE.match(text) or self._strange > _STRANGE_MAX:
            self._strange = None
        return False

    # --- what is told

    @property
    def _abend(self) -> bool:
        return any(says.startswith("Abend code") for says in self._facts)

    def _levels(self) -> tuple[str | None, str, str]:
        text = " ".join(self._heads)
        level, own = _LEVEL_RE.search(text), _IPCS_RE.search(text)
        return (level[2].lower() if level else None), (level[1] if level else ""), (own[1] if own else "")

    def lines(self) -> tuple[str, ...]:
        """What the reports of a first look say, one fact on a line."""
        lines = [f"{says}: {self._facts[says]}" for says in _TOLD if says in self._facts]
        if not self._abend and self._completions:
            lines.insert(0, f"Completion code in the control block of the task: {', '.join(self._completions[:4])}")
        if self._psw:
            psw, length, code = self._psw
            lines.append(f"PSW: {psw}" + (f", instruction length {length}" if length else "") + (f", interrupt code {code}" if code else ""))
        elif self._block_psw:
            lines += [f"PSW of a request block: {' '.join(one)}" for one in self._block_psw[:4]]
        lines += self._offset()
        if self._differences:
            lines.append(f"PSW address minus register: {', '.join(self._differences)}")
        if text := self._facts.get("Text near the PSW"):
            lines.append(f"Text near the PSW, not always the instruction that failed: {text}")
        if self._asid:
            lines.append(f"Address space (ASID): {self._asid}")
        words = " ".join(self._registers).split()
        lines += [f"Registers {first:X}-{first + 3:X}: {' '.join(words[first:first + 4])}" for first in range(0, len(words), 4)]
        if self.traceback:
            most = self.traceback[:_TRACEBACK_ROWS_MAX]
            lines += ["Traceback:", *most, *(["(more in the listing)"] if len(self.traceback) > len(most) else [])]
        return tuple(lines)

    def _offset(self) -> list[str]:
        """The distance of the PSW from the entry point before it. The report does not say how long a program is."""
        if self._psw is None:
            return []
        at = _address(self._psw[0])
        before = [(entry, name) for name, entry in self._entries if entry <= at]
        if not before:
            return []
        entry, name = max(before)
        return [f"PSW address minus entry point of {name}: {at - entry:X}, an offset in {name} only if the address lies in it"]

    def dump(self) -> Dump:
        level, its_level, ipcs_level = self._levels()
        asked = next((name.lower() for name in self.marks if name.lower() in SECTIONS), None)
        wanted = FIRST if asked is None else {asked.upper(): SECTIONS[asked]}
        at = f"{_address(self._psw[0]):08X}" if self._psw else ""
        return Dump(
            name=self.name, section=asked, level=level, its_level=its_level, ipcs_level=ipcs_level, codes=tuple(self.codes),
            missing=tuple(report.says for name, report in wanted.items() if name not in self.made),
            nothing=not self.made.intersection(wanted), whole="END" in self.marks, storage=bool(asked and SECTIONS[asked].storage),
            abend=self._abend or bool(self._completions), at=at, asid=self._asid if at else "", stopped=self.stopped, no_ipcs=self.no_ipcs)
