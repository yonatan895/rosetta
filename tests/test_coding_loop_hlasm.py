"""HLASM as a language of the coding loop (ADR-0028): what its record says beyond the contract that tests/test_coding_loop.py puts to every
language. The assembler's listing, the binder's messages and the head of a dump are written here in the form that IBM's books show."""

import types

import pytest

from rosetta.coding_loop.languages import hlasm
from rosetta.coding_loop.store import End
from rosetta.mcp.backend import UpstreamError
from rosetta.zos_jobs.joblog import Step
from tests.test_coding_loop import (  # noqa: F401  (fixture)
    OTHERS,
    PROGRAMS,
    World,
    once,
    program,
    zos,
)

PATH = "DEMO.WORK.J7KQHMNA"
# A program, each line with the place and the code that the assembler gives it. GET stands for all that it is expanded to.
ROWS = [
    ("", "", "* Adds the amounts of IN, and calls SUBR"),
    ("00000000", "", "RECORD   DSECT"),
    ("00000000", "", "NAME     DS    CL8"),
    ("00000008", "", "AMOUNT   DS    CL5"),
    ("00000000", "", "TOTAL    CSECT"),
    ("00000000", "90EC D00C", "         SAVE  (14,12)"),
    ("00000004", "18CF", "         LR    12,15               SUBROUTINES HAVE IT TOO"),
    ("", "", "         USING TOTAL,12"),
    ("00000006", "0700", "NEXT     GET   IN,LINE"),
    ("00000018", "FA74 C050 C03C", "         AP    SUM,LINE(5)"),
    ("0000001E", "58F0 C060", "         L     15,=V(SUBR)"),
    ("00000024", "", "SAVED    DS    18F"),
    ("00000000", "", "         END   TOTAL"),
]
SOURCE = tuple(text for _, _, text in ROWS)


def shown(row):
    """A line of the program as the listing shows it: a print control character, its place, its code, its number and itself."""
    place, code, text = ROWS[row - 1]
    return f" {place:<8} {code:<32}{3 * row:>7} {text:<80}"


LISTING = [shown(row) for row in range(1, len(ROWS) + 1)]
# The same with a statement that the assembler made of GET. It is written as a later one of the program.
EXPANDED = [*LISTING[:8], f" {'':<8} {'':<32}{27:>7} {SOURCE[8]:<80}", f" 00000006 {'0700':<32}{28:>7}+{SOURCE[10]:<80}", *LISTING[9:]]
# And with a warning behind the call, which then has no place, and one behind a statement in the middle of the macro.
WARNED = [*LISTING[:8], EXPANDED[8], " ** ASMA057W A WARNING", f" 00000010 {'0700':<32}{29:>7}+{SOURCE[10]:<80}", *LISTING[9:]]
# With an equate of a register, a call that takes two lines, and a warning of the call only.
EQUATE = f" {'00000010':<8} {'':<32}{40:>7} {'R0       EQU   16':<80}"
LONG = (*SOURCE[:8], f"{'NEXT     GET   IN,':<71}X", f"{'':<15}LINE", *SOURCE[9:])
MNOTE = " ** ASMA254I *** MNOTE ***                     31+     12,*** IHB001 AREA NOT SPECIFIED                       02-IHBERMAC"


def left(*steps, program=SOURCE, **sets):
    def data_set(kind):
        if isinstance(found := sets.get(kind, ()), Exception):
            raise found
        return found
    return types.SimpleNamespace(name="PROGRAM", source=f"{PATH}.SRC", program=program, steps=steps, data_set=data_set)


def test_what_the_assembler_said_is_told_with_the_programs_own_lines():
    """A macro's message names the statement that called it. A warning refused nothing, so it is not told."""
    said = [" ** ASMA057E Undefined operation code - LCLX", " ** ASMA435I Record 2 in DEMO.MACLIB(ASMAPROF) on volume: LIB001", *LISTING[:9],
            " ** ASMA088E Unbalanced parentheses in macro call operand - GET", " ** ASMA435I Record 37 in DEMO.MACLIB(GET) on volume: LIB001",
            MNOTE, shown(10), " ** ASMA307E No active USING for operand SUM", f" ** ASMA435I Record 10 in {PATH}.SRC on volume: WORK01",
            shown(11), " ** ASMA431W Continuation statement may be in error", f" ** ASMA435I Record 11 in {PATH}.SRC on volume: WORK01"]
    assert hlasm.LANGUAGE.refused(left(LISTING=said)) == [
        "Before line 1, in DEMO.MACLIB(ASMAPROF): ASMA057E Undefined operation code - LCLX",
        "Line 9, in DEMO.MACLIB(GET): ASMA088E Unbalanced parentheses in macro call operand - GET",
        "Line 9: ASMA254I *** IHB001 AREA NOT SPECIFIED",
        "Line 10: ASMA307E No active USING for operand SUM"]
    many = [line for n in range(1, 14) for line in (f" ** ASMA044E Undefined symbol - X{n}", f" ** ASMA435I Record {n} in {PATH}.SRC on volume: WORK01")]
    told = hlasm.LANGUAGE.refused(left(LISTING=many))
    assert (len(told), told[0], told[-1]) == (11, "Line 1: ASMA044E Undefined symbol - X1", "Not shown: 3 more.")


def test_what_the_binder_said_is_told_with_the_line_that_uses_the_name():
    bound = [" IEW2454W 9203 SYMBOL WEAK UNRESOLVED.  NO AUTOCALL (NCAL) SPECIFIED.",
             " IEW2457E 9208 SYMBOL SUBR UNRESOLVED.  NO CALL LIBRARY SPECIFIED.", " IEW2677S 5130 A VALID ENTRY POINT COULD NOT BE DETERMINED."]
    assert hlasm.LANGUAGE.refused(left(LISTING=[*LISTING, MNOTE], BOUND=bound)) == [
        "Line 11: IEW2457E SYMBOL SUBR UNRESOLVED.  NO CALL LIBRARY SPECIFIED.", "IEW2677S A VALID ENTRY POINT COULD NOT BE DETERMINED."]
    assert not hlasm.LANGUAGE.refused(left(LISTING=LISTING, BOUND=bound[:1]))  # neither found an error, so it is not the program's fault


@pytest.mark.parametrize("change, words", [
    (lambda text: text.lower().replace("         save", "         acontrol flag(nousing0)\n         save"), None),
    (lambda text: text.replace("         END   TOTAL", "* END"), "The source has no END statement, so it may be cut off."),
    (lambda text: f"//ASM EXEC ASMACLG\n//C.SYSIN DD *\n{text}\n/*", "Line 1: this is JCL. Give the source alone."),
    (lambda text: f"*PROCESS OVERRIDE(FLAG(NORECORD))\n{text}", "Line 1: this can hide messages of the assembler."),
    (lambda text: text.replace("SAVED ", "         ACONTROL AFPR,FLAG(ALIGN,16)\nSAVED "), "Line 12: this can hide messages of the assembler."),
    (lambda text: text.replace("LINE(5)", "LINE(5),"), "Line 10: "),
], ids=["good, in small letters", "cut off", "inside its job", "options over ours", "a limit for messages", "columns"])
def test_a_source_that_this_job_cannot_assemble_is_refused_before_a_job(change, words):
    text = change("\n".join(SOURCE if words else hlasm.LANGUAGE.copies))
    fault = hlasm.LANGUAGE.fault(text.split("\n"))
    assert fault is None if words is None else fault.startswith(f"The program was not run. {words}")


def dump(code="SYSTEM = 0C7", cause="ILC 6  INTC 0007", offset="0000001E", module="ADDRESS = 00008000  OFFSET = {}  NAME=PROGRAM"):
    return ["1JOB DEMOHMNA         STEP GO               TIME 102912   DATE 26001    ID = 000    CPUID = 000000000000   PAGE 00000001", " ",
            f"0COMPLETION CODE      {code}      REASON CODE = 00000000", f"0PSW AT ENTRY TO ABEND   078D1000 8000801E  {cause}",
            f"0PSW LOAD MODULE             {module.format(offset)}"]


@pytest.mark.parametrize("job, told", [
    (left(LISTING=LISTING, DUMP=dump()), ["S0C7 (a field held no packed decimal number), in line 10: AP    SUM,LINE(5)"]),
    (left(LISTING=LISTING, DUMP=dump("SYSTEM = 0C4", "ILC 4  INTC 11", "00000000", "= PROGRAM  ADDRESS = 00008000  OFFSET = {}")),
     ["S0C4 (it used storage that is not its own), in line 6: SAVE  (14,12)"]),
    (left(LISTING=EXPANDED, DUMP=dump("USER = 0100", "ILC 2  INTC 000D", "00000014")), ["U0100, in line 9: NEXT     GET   IN,LINE"]),
    (left(LISTING=[line.replace(" 000000", " 000001", 1) for line in LISTING], DUMP=dump("SYSTEM = 322", "ILC 4  INTC 0013", "0000001E")),
     ["S322 (its time was over), in line 11: L     15,=V(SUBR)"]),
    (left(LISTING=WARNED, DUMP=dump("USER = 0100", "ILC 2  INTC 000D", "0000000A")), ["U0100."]),
    (left(LISTING=WARNED, DUMP=dump("USER = 0100", "ILC 2  INTC 000D", "00000014")), ["U0100, in line 9: NEXT     GET   IN,LINE"]),
    (left(LISTING=[*LISTING[:9], EQUATE, *LISTING[9:]], DUMP=dump("USER = 0100", "ILC 2  INTC 000D", "00000014"),
          program=(*SOURCE[:9], "R0       EQU   16", *SOURCE[9:])), ["U0100, in line 9: NEXT     GET   IN,LINE"]),
    (left(LISTING=[*LISTING[:8], f" {'00000006':<8} {'0700':<32}{27:>7} {LONG[8]:<80}", f" {'':<8} {'':<32}{'':>7} {LONG[9]:<80}", *LISTING[9:]],
          DUMP=dump("USER = 0100", "ILC 2  INTC 000D", "00000014"), program=LONG), ["U0100, in line 9: NEXT     GET   IN,"]),
    (left(LISTING=LISTING[:-1], DUMP=dump()), ["S0C7 (a field held no packed decimal number)."]),
    (left(LISTING=LISTING * 2, DUMP=dump(), program=SOURCE * 2), ["S0C7 (a field held no packed decimal number)."]),
    (left(LISTING=LISTING, DUMP=dump(module="ADDRESS = 00C40000  OFFSET = {}  NAME=IGG019AQ")),
     ["S0C7 (a field held no packed decimal number), in the module IGG019AQ."]),
    (left(LISTING=LISTING, DUMP=dump("SYSTEM = 0C1", "ILC 6  INTC 0001")[:-1]),
     ["S0C1 (it came to something that is no instruction). A GET or PUT to a data set that is not open can end so."]),
    (left(Step("GO", abend="S322")), ["S322 (its time was over)."]),
    (left(), [("The system made no dump, so the code is not known. That is usual for S322 (its time was over), S806 (a module that it called was not "
               "found), and SB37, SD37 and SE37 (a data set was full).")]),
    (left(DUMP=["ANOTHER REPORT"]), []),
    (left(DUMP=UpstreamError("550")), []),
], ids=["behind the instruction", "at the instruction", "in a macro", "in a loop, with START 256", "in a macro with a warning", "behind that warning",
        "an equate", "a call of two lines", "a listing that was cut", "two modules, both from 0", "in another module", "nowhere",
        "no dump, a log", "neither", "of another form", "not readable"])
def test_an_abnormal_end_is_told_with_its_code_and_the_statement(job, told):
    assert list(hlasm.LANGUAGE.ended(job, None)) == told


PROGRAMS["SUM      CSECT"] = PROGRAMS["SUM"]


@program("S0C7     CSECT")
def _(step):
    step.dump = dump()
    return "S0C7"


@pytest.mark.parametrize("route", ["data_sets", "spool"])
def test_a_program_that_was_refused_and_one_that_ended_abnormally_are_told_why_until_one_passes(tmp_path, zos, route):  # noqa: F811
    """Each has a line that is too long for a data set. Its remark is moved to the left, and no answer is lost by it."""
    remark = "WITH ALL REGISTERS AS THE CALLER HAD THEM"
    done, model = World(tmp_path / "w", zos, route, language="hlasm").play(
        *(f"```hlasm\n* {name}\n{name:<8} CSECT\n{'         BR    14':<50}{remark}\n         END\n```" for name in ("REFUSED", "S0C7", "SUM")))
    assert (done.end, done.best, done.jobs) == (End.PASSES, 3, 4) and once(zos) and set(zos.data) == {OTHERS}
    assert {version.program.split("\n")[2] for version in done.versions} == {f"{'         BR    14':<30}{remark}"}
    assert all(version.program in prompt.user for version, prompt in zip(done.versions, model.prompts[1:], strict=False))
    code = ", code S0C7" if route == "spool" else ""  # there it stands in the job's log
    assert [version.finding.split("\n") for version in done.versions] == [
        ["Test A: the system refused the program, so it did not run to its end.", "The system said:",
         "  Line 2: ASMA057E Undefined operation code - REFUSED  CSECT"],
        [f"Test A: the program ended abnormally{code}.", "What is known of its end, and what it wrote to SYSPRINT:", "  S0C7 (a field held no packed decimal number)."], [""]]
