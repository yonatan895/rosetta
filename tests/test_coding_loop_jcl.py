"""JCL as a language of the coding loop (ADR-0028): what its record says beyond the contract that tests/test_coding_loop.py puts to every
language. The listing of a job and the system's messages are written here in the form that IBM's books show."""

import re
import types

import pytest

from rosetta.coding_loop.languages import jcl
from rosetta.coding_loop.service import Programs
from rosetta.coding_loop.store import End
from rosetta.zos_jobs.joblog import read_ends
from tests.test_coding_loop import (  # noqa: F401  (fixture)
    OTHERS,
    World,
    once,
    zos,
)

JOB, PATH = "DEMOHMNA", "DEMO.WORK.J7KQHMNA"
# Two steps and a procedure of the text itself, with each kind of statement that can stand there. Some have a comment that goes on, by a mark
# in column 72.
PROGRAM = f"""\
//COPIES   PROC WHAT=
//COPY     EXEC PGM=IEBGENER,                A COMMENT
//             REGION=0M
//SYSPRINT DD SYSOUT=*
//SYSIN    DD DUMMY
//SYSUT1   DD DSN=&WHAT,DISP=SHR
//SYSUT2   DD DSN=&&PART,DISP=(MOD,PASS),UNIT=SYSDA,SPACE=(TRK,1)
//         PEND
//** The input, and a table that a job before this one made
//FIRST    EXEC COPIES,WHAT='&IN'
//SECOND   EXEC COPIES,WHAT=DEMO.TABLE
{"//COPY.SYSUT2 DD UNIT=3390 A COMMENT THAT GOES ON":<71}X
//             BEHIND COLUMN 72
//         IF (FIRST.COPY.RC = 0 &
//             SECOND.COPY.RC = 0) THEN
//ADD      EXEC PGM=SORT,PARM='A TEXT THAT GOES ON FROM COLUMN 71 IN CO
//             LUMN 16'
//OUTS     OUTPUT CLASS=A
//SORTIN   DD DSN=&&PART,DISP=(OLD,DELETE)
//         DD DSN=DEMO.MORE,DISP=SHR
//SORTOUT  DD DSN=&OUT,DISP=OLD,RECFM=FB,LRECL=80,BLKSIZE=800
{"//SYSIN    DD * A COMMENT THAT GOES ON":<71}X
//             BEHIND COLUMN 72
  SORT FIELDS=(1,8,CH,A)
{"//REST     DD DATA,DLM='&&''' A COMMENT THAT GOES ON":<71}X
//             BEHIND COLUMN 72
/* a comment of REXX */
//NOT A STATEMENT
$$
&'
//         ELSE
//SAY      EXEC PGM=IEFBR14
//         ENDIF"""


def left(program=PROGRAM, **files):
    """What a job with this program left. Its log is `files`, each a text."""
    files = {ddname: text.strip("\n").split("\n") for ddname, text in files.items()}
    return types.SimpleNamespace(path=PATH, job=JOB, program=program.split("\n"), steps=read_ends(files["JESYSMSG"], JOB).steps,
                                 log=lambda ddname: files.get(ddname, ()))


def test_steps_that_the_system_refused_are_corrected_until_they_pass(tmp_path, zos):  # noqa: F811
    """Their user is told what stood before them in the tests."""
    steps = """```jcl
//SUM      EXEC PGM=PROGRAM,PARM='SUM'
//IN       DD {}=&IN,DISP=SHR
//OUT      DD DSN=&OUT,DISP=OLD{}
```"""
    world = World(tmp_path / "w", zos, "spool", language="jcl")
    done, model = world.play(
        steps.format("DSNN", ""), steps.format("DSN", "\n//TABLE    DD DSN=DEMO.TABLE,DISP=SHR"), steps.format("DSN", ""))
    assert (done.end, done.best, done.jobs) == (End.PASSES, 3, 4) and once(zos) and set(zos.data) == {OTHERS}
    refused = "Test A: the system refused the program, so it did not run to its end.\nThe system said:\n"
    assert [version.finding for version in done.versions] == [
        f"{refused}  Line 2: //IN       DD DSNN=&IN,DISP=SHR\n    IEFC630I UNIDENTIFIED KEYWORD ON THE DD STATEMENT",
        f"{refused}  Line 4: //TABLE    DD DSN=DEMO.TABLE,DISP=SHR\n    IEF212I SUM TABLE - DATA SET NOT FOUND", ""]
    assert "You write one JCL program" in model.prompts[0].system
    told = Programs(world.runs(), model, tmp_path, world.limits)._result(world.store, "ana", None)["parts"]
    assert told[told.index(("jcl", done.versions[2].program.split("\n"))) + 1] == ("say", [jcl.LANGUAGE.use])
    export, *sets = (line.split() for line in jcl.LANGUAGE.steps.split("\n") if re.search(" (EXPORT|SET) ", line))
    assert " ".join(export) in jcl.LANGUAGE.use and re.findall("([A-Z]+)='", jcl.LANGUAGE.use) == [one[2].partition("=")[0] for one in sets]


def test_every_kind_of_statement_that_can_stand_there_is_taken():
    assert jcl.LANGUAGE.fault(PROGRAM.split("\n")) is None and jcl.LANGUAGE.fault(jcl.LANGUAGE.copies) is None


ONE = "//ONLY     EXEC PGM=IEFBR14"
TWO = "//TWO      EXEC PGM=IEFBR14"
MINE = "//MINE     JOB (1),'ME, REGION=0M',CLASS=A,\n//             MSGCLASS=X,NOTIFY=&SYSUID"


@pytest.mark.parametrize("text, right", [
    (f"{MINE}\n//* WHAT IT DOES\n{ONE}\n//", f"//* WHAT IT DOES\n{ONE}"),
    (f"{MINE}\n//*MAIN SYSTEM=SYSA\n//* WHAT IT DOES\n{ONE}", f"//* WHAT IT DOES\n{ONE}"),
    (f"{MINE}\n//*MAIN SYSTEM=SYSA,PROC=01\n{ONE}", f"//*MAIN SYSTEM=SYSA,PROC=01\n{ONE}"),
    (f"{MINE},REGION=0M\n{ONE}", None),
    (f"{ONE}\n{MINE}\n{TWO}", None),
    (MINE, None),
    (f"\n{ONE}\n\n{TWO}\n", f"{ONE}\n{TWO}"),
    (f"{ONE}\n//IN       DD *\n1\n\n2\n/*", None),
    (f"{ONE}\n//\n{TWO}", None),
    (f"{ONE:<50}A REMARK THAT RUNS PAST ITS LINE", f"{ONE:<39}A REMARK THAT RUNS PAST ITS LINE"),
    (PROGRAM, None),
], ids=["a JOB statement and a null one", "the name of its system", "more than its system", "a JOB statement that says something", "a second job", "nothing but a JOB statement", "empty lines", "an empty line of data",
        "a null statement in the middle", "a long remark", "a good one"])
def test_only_what_the_job_around_a_program_has_already_is_left_out_of_it(text, right):
    assert "\n".join(jcl.LANGUAGE.repair(text.split("\n"))) == (right or text)


@pytest.mark.parametrize("text, words", [
    (f"//MINE     JOB (1),'ME'\n{ONE}", "Line 1: only EXEC, DD, "),
    (f"// INCLUDE MEMBER=STEPS\n{ONE}", "Line 1: only EXEC, DD, "),
    (f"{ONE}\n// START TASK", "Line 2: only EXEC, DD, "),
    (f"{ONE}\n//", "Line 2: a line with // alone"),
    (f"{ONE}\n/*JOBPARM TIME=1", "Line 2: this is a statement for JES2 or JES3"),
    (f"{ONE}\n//*MAIN CLASS=B", "Line 2: this is a statement for JES2 or JES3"),
    (f"{ONE}\n//IN DD DATA\n1\n/*JOBPARM TIME=1", "Line 4: this is a statement for JES2 or JES3"),
    (f"{ONE}\n//IN DD DATA,DLM='$$'\n/*EOF\n$$", "Line 3: this is a statement for JES2 or JES3"),
    (f"//JOBLIB   DD DSN=DEMO.LIB,DISP=SHR\n{ONE}", "Line 1: a step has to begin before this line"),
    (f"{ONE}\n//IN DD DATA\n1\n//* 2", "Line 2: the data of this statement has no end."),
    (f"{ONE}\n//IN DD *,DLM='$$'\n1\n/*\n// DD DUMMY", "Line 2: the data of this statement has no end."),
    (f"{ONE}\n//IN DD DATA,DLM='$'\n1\n$", "Line 2: the data of this statement has no end."),
    (f"{ONE}\n//IN DD *\n1\n/* REXX */\nSAY 1\n\nSAY 2\n/*", "Line 5: in-stream data ended before this line"),
    (f"{ONE}\n\nTWO", "Line 2: an empty line is read as data. Leave it out, or write //* there. Line 3: in-stream data ended before this line"),
    ("//SAIDC    EXEC PGM=IEFBR14", "Line 1: a step needs a name of 1 to 8 characters, and none of these: BEGUN, "),
    ("//         EXEC PGM=IEFBR14\n//IN DD DUMMY", "Line 1: a step needs a name of 1 to 8 characters, and none of these: BEGUN, "),
    (f"{ONE}\n{ONE}", "Line 2: line 1 has a step with this name already."),
    (f"{'// IF (ONLY.RC = 0) THEN':<71}X\n// ENDIF\n{ONE}", "Line 1: this IF has no ENDIF."),
    (f"{ONE}\n// ENDIF\n// IF (RC = 0) THEN\n//TWO EXEC PGM=IEFBR14", "Line 2: this ENDIF has no IF. Line 3: this IF has no ENDIF."),
    (f"{ONE}\n// ELSE\n//TWO EXEC PGM=IEFBR14", "Line 2: this ELSE has no IF."),
    (f"{ONE}\n//STEPS PROC\n//TWO EXEC PGM=IEFBR14", "Line 2: this in-stream procedure has no PEND."),
    (f"{ONE},", "Line 1: the last statement is not complete"),
    (f"{ONE:<71}X", "Line 1: the last statement is not complete"),
    (f"//P PROC\n{ONE}\n// PEND", "Line 1: there is no EXEC statement"),
], ids=["JOB", "INCLUDE", "a command", "a null statement", "JES2", "JES3", "JES2 in data", "JES2 behind a DLM", "JOBLIB", "data without an end", "a DLM that never comes",
        "a DLM of one character", "data that ends early", "an empty line", "a step of ours", "no name", "a name twice", "an ENDIF in a comment", "ENDIF without IF",
        "ELSE without IF", "PROC without PEND", "a comma at the end", "a mark at the end", "no step"])
def test_a_text_that_would_break_the_job_around_it_is_refused_before_a_job(text, words):
    told = jcl.LANGUAGE.fault(text.split("\n"))
    assert told.startswith(f"The program was not run. {words}") and told.count("Line ") == words.count("Line ")  # and nothing else


CALLS = """\
//COPIES   PROC
//COPY     EXEC PGM=IEBGENER
//SYSUT1   DD DSNN=&IN
//         PEND
//FIRST    EXEC COPIES
//SECOND   EXEC LIBPROC
//LINK.SYSIN DD *
 ENTRY MAIN
//THIRD    EXEC PGM=SORT,
//             PARM=(A,B
//SYSPRINT DD SYSOUT=&CLASS
//FOURTH   EXEC PGM=SORT
//SYSPRINT DD SYSOUT=&CLASS"""
# The converter gives a number to the first line of each statement, and none to the text of a procedure that is not called yet. After a call
# stand the statements of the procedure, with a sign for those of the job's own text and another one for those of a library.
LISTED = f"""
   25 //         SET IN='DEMO.WORK.J7KQHMNA.IN'
   26 //         IF (BEGUN.RC = 0) THEN
      //COPIES   PROC
      //COPY     EXEC PGM=IEBGENER
      //SYSUT1   DD DSNN=&IN
      //         PEND
   27 //FIRST    EXEC COPIES
   28 ++COPIES   PROC
   29 ++COPY     EXEC PGM=IEBGENER
   30 ++SYSUT1   DD DSNN=&IN
      IEFC653I SUBSTITUTION JCL - DSNN=DEMO.WORK.J7KQHMNA.IN
   31 //SECOND   EXEC LIBPROC
   32 {"XXLIBPROC  PROC":<72}00010000
   33 {"XXLINK     EXEC PGM=HEWL":<72}00020000
   34 //LINK.SYSIN DD *
      {"X/SYSIN    DD DUMMY":<72}00030000
   35 {"XXSYSLIB   DD DSNN=SYS1.MACLIB":<72}00040000
   36 //THIRD    EXEC PGM=SORT,
      //             PARM=(A,B
   37 //SYSPRINT DD SYSOUT=&CLASS
   38 //FOURTH   EXEC PGM=SORT
   39 //SYSPRINT DD SYSOUT=&CLASS
"""


def test_an_error_before_the_first_step_is_told_with_the_line_of_the_program():
    """The first one is in a statement of ours, so it is not the program's. Where the log lists no statements, the message is told alone."""
    assert jcl.LANGUAGE.refused(left(CALLS, JESJCL=LISTED, JESYSMSG="""
 STMT NO. MESSAGE
       26 IEFC624I INCORRECT USE OF PERIOD IN THE RC FIELD
       30 IEFC630I UNIDENTIFIED KEYWORD ON THE DD STATEMENT
       31 IEFC001I PROCEDURE LIBPROC WAS EXPANDED USING SYSTEM LIBRARY SYS1.PROCLIB
       35 IEFC630I UNIDENTIFIED KEYWORD ON THE DD STATEMENT
       36 IEFC622I UNBALANCED PARENTHESIS IN THE PARM FIELD
       39 IEFC642I EXCESSIVE PARAMETER LENGTH IN THE SYSOUT FIELD
""")) == ["Line 3: //SYSUT1   DD DSNN=&IN", "  IEFC630I UNIDENTIFIED KEYWORD ON THE DD STATEMENT",
          "Line 6, in the procedure that it calls: //SYSLIB   DD DSNN=SYS1.MACLIB", "  IEFC630I UNIDENTIFIED KEYWORD ON THE DD STATEMENT",
          "Line 9: //THIRD    EXEC PGM=SORT,", "  IEFC622I UNBALANCED PARENTHESIS IN THE PARM FIELD",
          "Line 13: //SYSPRINT DD SYSOUT=&CLASS", "  IEFC642I EXCESSIVE PARAMETER LENGTH IN THE SYSOUT FIELD"]
    assert jcl.LANGUAGE.refused(left(CALLS, JESYSMSG="       30 IEFC630I UNIDENTIFIED KEYWORD ON THE DD STATEMENT")) == ["IEFC630I UNIDENTIFIED KEYWORD ON THE DD STATEMENT"]


def test_a_data_set_that_jes3_does_not_find_before_the_job_is_told_with_its_dd_statement():
    assert jcl.LANGUAGE.refused(left(JESYSMSG="", JESMSGLG="""
13:05:117 IAT4401 LOCATE FOR STEP=ADD DD=SORTIN DSN=DEMO.MORE
13:05:118 IAT4404 DATA SET NOT FOUND ON MAIN PROCESSOR SYSA
13:05:118 IAT4403 SPECIFIED VOLUME SEQUENCE INVALID FOR COPY,SECOND, SYSUT2
""")) == ["Line 19: //SORTIN   DD DSN=&&PART,DISP=(OLD,DELETE)", "  IAT4404 DATA SET NOT FOUND ON MAIN PROCESSOR SYSA, DSN=DEMO.MORE",
          "Line 12: //COPY.SYSUT2 DD UNIT=3390 A COMMENT THAT GOES ON", "  IAT4403 SPECIFIED VOLUME SEQUENCE INVALID FOR COPY,SECOND, SYSUT2"]


@pytest.mark.parametrize("message, line", [
    ("IEF212I DEMOHMNA ADD SORTIN + 001 - DATA SET NOT FOUND", "Line 20: //         DD DSN=DEMO.MORE,DISP=SHR"),
    ("IEF212I DEMOHMNA COPY SECOND SYSUT1 - DATA SET NOT FOUND", "Line 6: //SYSUT1   DD DSN=&WHAT,DISP=SHR"),
    ("IEF344I DEMOHMNA COPY SECOND SYSUT2 - ALLOCATION FAILED DUE TO DATA FACILITY SYSTEM ERROR",
     "Line 12: //COPY.SYSUT2 DD UNIT=3390 A COMMENT THAT GOES ON"),
    ("IGD17101I DATA SET NOT DEFINED BECAUSE DUPLICATE NAME EXISTS IN CATALOG", "Line 16: //ADD      EXEC PGM=SORT,PARM='A TEXT THAT GOES ON FROM COLUMN 71 IN CO"),
], ids=["a concatenated one", "in a procedure", "over a procedure's own", "without a name"])
def test_an_error_at_a_later_step_is_told_with_the_statement_that_it_means(message, line):
    """Also where the log does not say when a step is over."""
    step = "COPY SECOND" if "SECOND" in message else "ADD"
    log = f"""
IEF142I DEMOHMNA COPY FIRST - STEP WAS EXECUTED - COND CODE 0000
IEF373I STEP/COPY    /START 2026359.1305
{message}
IEF272I DEMOHMNA {step} - STEP WAS NOT EXECUTED.
IEF373I STEP/{step[:8]:<8}/START 2026359.1305
"""
    without = "\n".join(one for one in log.split("\n") if "IEF373I" not in one)
    assert [jcl.LANGUAGE.refused(left(JESYSMSG=one)) for one in (log, without)] == [[line, f"  {message.replace('DEMOHMNA ', '')}"]] * 2


def test_the_end_of_the_steps_is_told_with_what_the_system_said_of_those_that_failed():
    """Of a step that ended well only that a data set was not catalogued. Names that differ from run to run are those of the program. What a
    program wrote into the log is not told, and of many steps the first."""
    job = left(JESYSMSG=f"""
IEF236I ALLOC. FOR DEMOHMNA COPY FIRST
IEC130I SYSOUT   DD STATEMENT MISSING
IEF142I DEMOHMNA COPY FIRST - STEP WAS EXECUTED - COND CODE 0000
IEF287I   {PATH}.PART                      NOT CATLGD 2
IEF285I   SYS26359.T130511.RA000.DEMOHMNA.PART.H01     PASSED
IEF373I STEP/COPY    /START 2026359.1305
IEF142I DEMOHMNA COPY SECOND - STEP WAS EXECUTED - COND CODE 0004
IEF373I STEP/COPY    /START 2026359.1305
IEC141I 013-18,IGG0191B,DEMOHMNA,ADD,SORTIN,0A80,WORK01,
SYS26359.T130511.RA000.DEMOHMNA.PART.H01({PATH}.OUT)
+THIS IS A LINE OF THE PROGRAM
IEA995I SYMPTOM DUMP OUTPUT
  SYSTEM COMPLETION CODE=013  REASON CODE=00000018
IEF472I DEMOHMNA ADD - COMPLETION CODE - SYSTEM=013 USER=0000 REASON=00000018
IEF373I STEP/ADD     /START 2026359.1305
IEF272I DEMOHMNA SAY - STEP WAS NOT EXECUTED.
IEF373I STEP/SAY     /START 2026359.1305
""")
    assert jcl.LANGUAGE.ended(job, None) == [
        "SECOND.COPY: return code 4", "ADD: abnormal end, code S013", "SAY: not run", "Every other step ended with 0.",
        "Line 2: //COPY     EXEC PGM=IEBGENER,                A COMMENT", "  IEF287I &PATH..PART NOT CATLGD 2",
        "Line 19: //SORTIN   DD DSN=&&PART,DISP=(OLD,DELETE)", "  IEC141I 013-18,IGG0191B,ADD,SORTIN,0A80,WORK01,", "  &&PART.H01(&OUT)"]
    many = [f"IEC130I SYSOUT   DD STATEMENT MISSING\nIEF142I DEMOHMNA S{n} - STEP WAS EXECUTED - COND CODE 0004\nIEF373I STEP/S{n}/START" for n in range(12)]
    told = jcl.LANGUAGE.ended(left("\n".join(f"//S{n} EXEC PGM=SORT" for n in range(12)), JESYSMSG="\n".join(many)), 4)
    assert (told[7:11], len(told)) == (["S7: return code 4", "4 more steps did not end with 0.", "Line 1: //S0 EXEC PGM=SORT",
                                        "  IEC130I SYSOUT DD STATEMENT MISSING"], 23)
