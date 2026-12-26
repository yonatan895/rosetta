"""JCL (ADR-0028): a program is one step or more, which stand between the steps of its job. Its end is proven from the job's own log.

The rules below are there because the steps of ours around a program, or the proof of its end, would not hold without them. Nothing here
judges what the steps do: which programs, data sets and libraries they may use is the security product's to say.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path

from rosetta.agent.script_check import check_script
from rosetta.agent.script_repair import repaired
from rosetta.coding_loop.agreement import OUTPUT_CHARS
from rosetta.coding_loop.frame import Frame
from rosetta.coding_loop.language import Language, Left
from rosetta.zos_jobs.connection import RECORD_CHARS
from rosetta.zos_jobs.jclmessages import Listing, Place, before_the_job, meant, messages, not_there
from rosetta.zos_jobs.jcltext import FOR_JES, NULL, STRAY, Statement, statements
from rosetta.zos_jobs.joblog import Step
from rosetta.zos_jobs.jobstatement import JCL_LAST_COLUMN

BEHIND = "//         IF (BEGUN.RC = 0) THEN"  # the line of ours before the program
STEPS_TOLD, LINES_TOLD = 8, 14
# Under these the job has steps of ours, or JES lists its own files.
_OURS = sorted(Frame.read("spool.jcl", ()).steps) + ["JES2", "JES3", "JESE"]
_STEP_RE = re.compile(r"[A-Z@#$][A-Z0-9@#$]{0,7}")

_CAN_STAND = ("EXEC", "DD", "OUTPUT", "SET", "IF", "ELSE", "ENDIF", "PROC", "PEND", "EXPORT")
_OTHER = (f"only {', '.join(_CAN_STAND[:-1])} and {_CAN_STAND[-1]} statements can stand here, in capital letters. The job has its JOB statement "
          "already. Write out what INCLUDE or JCLLIB would bring.")
_IN_DATA = " For data with such lines write DD DATA,DLM='$$' and end it with $$."
_NO_STATEMENT = {
    NULL: "a line with // alone can end the job. Leave it out.",
    FOR_JES: "this is a statement for JES2 or JES3, and none can stand here. A comment begins with //* and a blank." + _IN_DATA,
    STRAY: "in-stream data ended before this line, or this line belongs to none. The data of DD * ends at a line that begins with /* or //."
           + _IN_DATA,
}
_EMPTY = "an empty line is read as data. Leave it out, or write //* there."
_NO_END = "the data of this statement has no end. End it with /*, or with the two characters of its DLM. If a line of it begins with //, write DD DATA."
_NOT_WHOLE = "the last statement is not complete: it ends with a comma, a text in apostrophes is open, or column 72 is not blank."
_NAME = f"a step needs a name of 1 to 8 characters, and none of these: {', '.join(_OURS)}."
_TWICE = "line {line} has a step with this name already."
_NO_STEP = "a step has to begin before this line, with an EXEC statement. In place of JOBLIB write STEPLIB in each step."
_NOTHING = "there is no EXEC statement, so nothing would run."
_JOB = "//PROGRAM  JOB"  # stands before a program where it is judged by rules for a whole job
_VALUE_RE = re.compile(r"'[^']*'|\([^()]*\)")
_KEY_RE = re.compile(r"(?:^|,)([^=,]+)=")
_OF_THE_JOB = {"CLASS", "MSGCLASS", "MSGLEVEL", "NOTIFY"}
_ITS_SYSTEM_RE = re.compile(r"//\*MAIN +SYSTEM=(?:\([^()]*\)|[^(),\s]+) *")


def _repair(lines: Sequence[str]) -> Sequence[str]:
    """Without what the job around the program has already or would trip over, when nothing in it speaks of a step: a JOB statement at the
    beginning, with a //*MAIN that only names a system, a line with // alone at the end, and empty lines between statements."""
    lines = repaired("jcl", [_JOB, *lines]).lines[1:]
    program = statements(lines)
    out = {one.line for one in program if one.operation == STRAY and not one.text}
    program = [one for one in program if one.line not in out]
    if program and program[-1].operation == NULL:
        out.add(program.pop().line)
    if program[1:] and program[0].operation == "JOB" and _OF_THE_JOB.issuperset(_KEY_RE.findall(_VALUE_RE.sub("", program[0].operand))):
        if program[2:] and _ITS_SYSTEM_RE.fullmatch(program[1].text):
            out.add(program.pop(1).line)
        out |= {number for number in range(program[0].line, program[1].line) if not lines[number - 1].startswith("//*")}
    return [line for number, line in enumerate(lines, 1) if number not in out]


def _fault(lines: Sequence[str]) -> str | None:
    wrong: dict[int, str] = {}
    for line, text in _faults(lines):
        wrong.setdefault(line, text)
    return "The program was not run. " + " ".join(f"Line {line}: {wrong[line]}" for line in sorted(wrong)[:5]) if wrong else None


def _faults(lines: Sequence[str]) -> Iterator[tuple[int, str]]:
    program = statements(lines)
    steps: dict[tuple[str, str], int] = {}
    ifs: list[int] = []
    stray = unnamed = False  # what follows from a fault that was told is not told too
    for one in program:
        if one.operation in _NO_STATEMENT:
            if not stray or one.operation != STRAY:
                yield one.line, _NO_STATEMENT[one.operation] if one.text else _EMPTY
        elif one.operation not in _CAN_STAND:
            yield one.line, _OTHER
        elif one.operation == "EXEC":
            unnamed = not one.name
            if not _STEP_RE.fullmatch(one.name) or one.name in _OURS:
                yield one.line, _NAME
            elif (first := steps.setdefault((one.procedure, one.name), one.line)) != one.line:
                yield one.line, _TWICE.format(line=first)
        elif one.operation in ("DD", "OUTPUT") and not one.step:
            if not unnamed:
                yield one.line, _NO_STEP
        elif one.operation == "IF":
            ifs.append(one.line)
        elif one.operation in ("ELSE", "ENDIF"):
            if not ifs:
                yield one.line, f"this {one.operation} has no IF."
            elif one.operation == "ENDIF":
                ifs.pop()
        if one.ends:
            yield one.line, _NO_END
        stray = one.operation == STRAY and (stray or one.text != "")
    yield from ((line, "this IF has no ENDIF.") for line in ifs)
    if program and program[-1].going:
        yield program[-1].line, _NOT_WHOLE
    if not any(one.operation == "EXEC" and not one.procedure for one in program):
        yield 1, _NOTHING
    # Behind a JOB statement a PROC is judged with its end too.
    check = check_script("jcl", "\n".join([_JOB, *lines]))
    yield from ((found.line - 1, found.text) for found in (check.findings if check else ()))


def _refused(left: Left) -> list[str]:
    """What ended the job before its first step, or before a later one."""
    program = statements(left.program)
    if not left.steps:
        return _told(left, _before(left, program))
    return next((_told(left, _of_step(program, step)) for step in left.steps
                 if step.code is None and not step.abend and messages(step.said)), [])


def _before(left: Left, program: Sequence[Statement]) -> Iterator[tuple[Place | None, list[str]]]:
    listing = Listing(left.log("JESJCL"), program, BEHIND)
    for number, text in before_the_job(left.log("JESYSMSG")):
        if number > listing.first:  # else it is one of ours
            yield listing.place(number), [text]
    for name, dd, text in not_there([*left.log("JESMSGLG"), *left.log("JESYSMSG")]):
        if name not in _OURS:
            yield meant(program, Step(name), f"{name} {dd}"), [text]


def _of_step(program: Sequence[Statement], step: Step) -> Iterator[tuple[Place | None, list[str]]]:
    for lines in messages(step.said):
        # Of a step that ended well only that a data set was not catalogued, which a later step then misses.
        if step.code != 0 or lines[0].startswith(("IEF287I", "IEF377I")):
            yield meant(program, step, lines[0]), lines


def _told(left: Left, found: Iterable[tuple[Place | None, list[str]]]) -> list[str]:
    """Each statement of the program with what was said on it, in the words that the program itself has for a run's names."""
    under: dict[str, list[str]] = {}
    for place, lines in found:
        where = f"Line {place.line}{', in the procedure that it calls' if place.called else ''}: {place.text}" if place else ""
        said = under.setdefault(where, [])
        said += [line for line in (_in_symbols(left, text) for text in lines) if line not in said]
    return [line for where, said in under.items() for line in ([where, *(f"  {text}" for text in said)] if where else said)][:LINES_TOLD]


def _in_symbols(left: Left, text: str) -> str:
    """What differs from run to run is the job's name, and the names of its data sets. Then the same finding has the same words."""
    path, job = re.escape(left.path), re.escape(left.job)
    text = re.sub(rf"\bSYS[0-9]{{5}}\.T[0-9]{{6}}\.RA[0-9]{{3}}\.{job}\.", "&&", text)
    text = re.sub(rf"{path}\.(IN|OUT)(?![\w.@#$-])", r"&\1", text)
    text = re.sub(rf"{path}(?![\w@#$-])", "&PATH.", text)
    return re.sub(rf"(?<![\w.@#$-]){job}[ ,]", "", text)


def _ended(left: Left, code: int | None) -> list[str]:
    bad = [step for step in left.steps if step.code != 0]
    lines = [f"{step.label}: "
             + (f"abnormal end, code {step.abend}" if step.abend else "not run" if step.code is None else f"return code {step.code}")
             for step in bad[:STEPS_TOLD]]
    others = len(left.steps) - len(lines)
    if len(bad) > STEPS_TOLD:
        lines.append(f"{len(bad) - STEPS_TOLD} more steps did not end with 0.")
    elif others:
        lines.append("Every other step ended with 0." if lines else "Every step ended with 0.")
    program = statements(left.program)
    return lines + _told(left, (one for step in left.steps for one in _of_step(program, step)))


LANGUAGE = Language(
    name="jcl", title="JCL", tag="jcl",
    steps=Path(__file__).with_suffix(".jcl").read_text(encoding="utf-8"), makes={},
    start=lambda lines: "", call=lambda start, argument: ("", argument), fault=_fault, refused=_refused, ended=_ended, repair=_repair,
    how=f"""\
- The program is one step or more. Its steps run once for each test, between others of a job that has its JOB statement already.
- The names of a run differ each time, so write symbols for them: &IN, &OUT, &PATH and, for the test's argument, PARM='&ARG'. In
  in-stream data they are replaced only behind DD *,SYMBOLS=JCLONLY.
- &IN is a data set with the test's input, in records of {RECORD_CHARS} characters: DSN=&IN,DISP=SHR.
- &OUT is a data set that is there and empty. Write the result to it, and say how long your records are, up to {OUTPUT_CHARS} characters:
  DSN=&OUT,DISP=OLD,RECFM=FB,LRECL=80,BLKSIZE=800.
- The highest return code of your steps is the program's. In COND and IF name the step that is meant, because other steps ran before.
- Each step has a name of its own. {', '.join(_OURS)} are taken.
- Print to SYSOUT=*. That is not compared. You see its first lines when a shown test fails, with the return codes and the system's messages.
- Data sets of your own are temporary, or their names begin with &PATH, as in DSN=&PATH..WORK. They are deleted after the run, but a VSAM
  cluster or the base of a generation data group only by a step of yours. The user of the job may be allowed to write nowhere else.
- A data set that a DD statement reads is there before the job, or a DD statement of an earlier step makes it. If only a utility makes it,
  such as IDCAMS, the job may end before its first step.
- In-stream data ends at a line that begins with /*, as a REXX exec does. Write DD DATA,DLM='$$' for it, and end it with $$.
- A statement stands in columns 1 to {JCL_LAST_COLUMN}. No JOB, JOBLIB, JCLLIB or INCLUDE statement, no statement for JES, no line with // alone, and
  no empty line between statements.""",
    beside="""\
- Its steps start the other files. &STEPLIB is the library of the load modules, &SYSEXEC that of the execs, and &SYSPROC that of the CLISTs.
  A step has only the DD statements that you write, so give it those that its program uses:
    //SUM      EXEC PGM=SUMUP,PARM='&ARG'
    //STEPLIB  DD DISP=SHR,DSN=&STEPLIB
    //SYSPRINT DD SYSOUT=*
    //IN       DD DISP=SHR,DSN=&IN
    //OUT      DD DISP=OLD,DSN=&OUT""",
    use="To run these steps in a job of your own, write before them your JOB statement and then these two lines, with names of your own: "
        "`// EXPORT SYMLIST=(IN,OUT,PATH,ARG)` and `// SET IN='MY.INPUT',OUT='MY.OUTPUT',PATH='MY.WORK',ARG=''`. The data set for OUT must be "
        "there. In the tests all data sets under PATH were deleted after each run. In your job they stay.",
    use_beside=" Where a step names &STEPLIB, &SYSEXEC or &SYSPROC, set it in the same way, to your library of load modules, execs or CLISTs.",
    wrote="How its steps ended, and what they printed",
    copies=("//COPY     EXEC PGM=IEBGENER", "//SYSPRINT DD SYSOUT=*", "//SYSIN    DD DUMMY", "//SYSUT1   DD DSN=&IN,DISP=SHR",
            "//SYSUT2   DD DSN=&OUT,DISP=OLD,RECFM=FB,LRECL=80,BLKSIZE=800"))
