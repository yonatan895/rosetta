"""The form check of answered scripts (agent/script_check.py): what it finds, and what it must not."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from rosetta.agent.answer import FENCE_RE
from rosetta.agent.script_check import (
    Check,
    _HlasmReader,
    _read_jcl,
    _rexx_parts,
    check_script,
)
from rosetta.agent.script_repair import Repaired, repaired
from rosetta.zos_jobs.jcltext import statements

CORRECT = (Path(__file__).parent / "data" / "correct_scripts.md").read_text(encoding="utf-8")


def collection(language):
    return [(title, fence[1], fence[2]) for title, block in
            re.findall(rf"^## {language} (.*?)\n(.*?)(?=^## |\Z)", CORRECT, re.MULTILINE | re.DOTALL)
            for fence in FENCE_RE.finditer(block)]


@pytest.mark.parametrize("language,count", [("jcl", 54), ("rexx", 45), ("hlasm", 68), ("c", 46)])
def test_no_correct_script_of_the_collection_has_a_finding(language, count):
    scripts = collection(language)
    assert len(scripts) == count
    checks = {title: check_script(tag, code) for title, tag, code in scripts}
    assert {title: check.findings for title, check in checks.items() if check is None or check.findings} == {}
    # And the repair of the form leaves every one of them as it is.
    assert [title for title, _, code in scripts if repaired(language, code.split("\n")).changed] == []


JOB = "//J JOB (A),'N',CLASS=A\n"
STEP = JOB + "//S EXEC PGM=P\n"
MODULE = "M        CSECT\n         USING M,15\n"
LONG = f"T        DC    C'{'A' * 58}'"


@pytest.mark.parametrize("tag,code,found", [
    # JCL
    ("jcl", STEP + "//D1 DD DSN=A.B,\n//D2 DD DUMMY", [(4, "does not continue")]),
    ("jcl", STEP + "//D1 DD DSN=A.B,\n   DISP=SHR", [(4, "does not continue")]),
    ("jcl", STEP + "//D1 DD DSN=A.B\n//     DISP=SHR", [(4, "does not end with a comma")]),
    ("jcl", STEP + "//D1 DD DSN=A.B,\n//                 DISP=SHR", [(4, "columns 4 to 16")]),
    ("jcl", STEP + "//D1 DD DSN=" + "A" * 56 + ",DISP=SHR", [(3, "past column 71")]),
    ("jcl", STEP + "//D1 DD DSN=A.B  " + "R" * 60, []),
    ("jcl", JOB + "//S EXEC PGM=P,PARM='" + "A" * 50 + "\n//        BB'", [(3, "column 16")]),
    ("jcl", JOB + "//S EXEC PGM=P,PARM='ABC,\n//  X=1'\n//D DD DUMMY", [(2, "apostrophe")]),
    ("jcl", STEP + "//D1 DD DSN=A.B,DISP=(NEW,CATLG", [(3, "parentheses")]),
    ("jcl", STEP + "//D1 DD DCB=(RECFM=FB, LRECL=80)\n//D2 DD DUMMY", [(4, "does not continue")]),
    ("jcl", STEP + "//LONGNAME1 DD DUMMY", [(3, "LONGNAME1")]),
    ("jcl", JOB + "//1STEP EXEC PGM=P", [(2, "1STEP")]),
    ("jcl", JOB + "//S EXCE PGM=P", [(2, "EXCE")]),
    ("jcl", STEP + " //D1 DD DUMMY", [(3, "column 1")]),
    ("jcl", STEP + "//D1 DD DUMMY\n//D1 DD SYSOUT=*", [(4, "line 3")]),
    ("jcl", STEP + "//D1 DD *,DLM=$$\n//D1 DD *\n$$\n//D1 DD *\nX", [(6, "line 3")]),
    ("jcl", STEP + "//D1 DD DATA\n//D1 DD *\n/*\n//D1 DD *\nX", [(6, "line 3")]),
    ("jcl", JOB + "// IF (S.RC=0) THEN\n//S EXEC PGM=P", [(2, "no ENDIF")]),
    ("jcl", JOB + "//S EXEC PGM=P\n// ENDIF", [(3, "no IF")]),
    ("jcl", JOB + "//P PROC\n//S EXEC PGM=P", [(2, "no PEND")]),
    ("hlasm", STEP + "//D1 DD DUMMY\n//D1 DD DUMMY", [(4, "line 3")]),
    # REXX
    ("rexx", "say 'open\nsay 'done'", [(1, "string")]),
    ("rexx", "say 1 /* a /* b */\nsay 2", [(1, "comment")]),
    ("rexx", "say 1 */", [(1, "closes no comment")]),
    ("rexx", "do i = 1 to 3\nif i = 2 then do\nsay i\nend", [(1, "DO has no END")]),
    ("rexx", "select\nwhen a then nop\notherwise do\nnop\nend", [(1, "SELECT has no END")]),
    ("rexx", "if a then,\n  do\n  say 1", [(2, "DO has no END")]),
    ("rexx", "if a then\nsay 1\nend", [(3, "closes no DO")]),
    ("rexx", "do 2; nop; end; end", [(1, "closes no DO")]),
    # Dots that the language gives a meaning, or that stand in text, leave no part out.
    ("jcl", STEP + "//D DD DUMMY\n//D DD DUMMY\n//SYSIN DD *\nWAIT...\n/*\n//* LOADING...", [(4, "line 3")]),
    ("rexx", "say 'Working...' /* ... */\ndo 3\n/* loading... */\nsay 1", [(2, "DO has no END")]),
    ("hlasm", MODULE + "         B     GONE       ... AND SO ON\nT        DC    C'...'\n* SEE 1...5\n         END", [(3, "GONE")]),
    ("c", "int f(const char *s, ...)\n{\n  if (1) {\n  g(\"...\");\n  /* loading... */\n  // 1...5\n}", [(2, "not closed")]),
    # HLASM
    ("hlasm", "         GET   IN,".ljust(71) + "X\n             REC", [(1, "column 16")]),
    ("hlasm", "         MVC   A,B " + "R" * 60 + "\n         BR    14", [(1, "column 72")]),
    # Behind it an empty line, or nothing. Of a string an empty line can be a part, and of a remark nothing is lost.
    ("hlasm", f"{LONG}\n\n{LONG}", [(1, "column 72"), (3, "column 72")]),
    ("hlasm", "T        DC    C'".ljust(71, "A") + "X\n" + "X".rjust(72) + "\n               B'\n         BR    14 " + "R" * 60, []),
    ("asm", "*" * 72 + "\n         BR    14", [(1, "comment")]),
    ("hlasm", "D        DCB   DDNAME=A,\n               DSORG=PS", [(2, "no mark in column 72")]),
    ("hlasm", "D        DCB   DDNAME=A,".ljust(71) + "X\n                 DSORG=PS", [(2, "column 16")]),
    ("hlasm", "D        DCB   DDNAME=A,-\n               DSORG=PS", [(2, "`DSORG=` stands where the operation belongs")]),
    ("hlasm", "               DSORG=PS\n         BR    14", []),  # a part of a text, from the middle of a statement on
    # The next line is an instruction, not the next operand: both causes are named, and BR is no name.
    ("hlasm", MODULE + "         L     1,".ljust(71) + "X\n         BR    14\n         END", [(3, "are too many, or")]),
    ("hlasm", MODULE + "A        DS    F\nA        DS    H\n         END", [(4, "defined twice")]),
    ("hlasm", MODULE + "         B     NOWHERE\n         BR    14\n         END", [(3, "NOWHERE")]),
    ("hlasm", MODULE + "         LA    1,=A(GONE)\n         END", [(3, "GONE")]),
    ("hlasm", MODULE + "T        DC    A(GONE,T),C'NOT(HERE)'\n         END", [(3, "GONE")]),
    # The string goes on over column 71, and the operand after it.
    ("hlasm", MODULE + "T        DC    C'".ljust(71, "A") + "X\n               B, C',A(GONE)\n         END", [(3, "GONE")]),
    ("hlasm", MODULE + "         LR    R1,15\n         END", [(3, "R1")]),
    ("hlasm", MODULE + "         LR    R1,15\n         DCBD  DSORG=PS\n         LA    2,DCBLRECL\n         END", [(3, "R1")]),  # it defines names, and none of a register
    ("hlasm", MODULE + "A        DS    CL3\n         MVC   A(L'A),=C'B C'\n         B     GONE\n         END", [(5, "GONE")]),
    ("hlasm", MODULE + "         BR    14\nA        DS    F", [(4, "no END")]),
    # A label with a colon, alone in its line, or in another column: it is one, and nobody misses it.
    ("hlasm", MODULE + "ON:      LTR   1,1\nOUT\n         BZ    ON\n         B     OUT\n         B     THERE\n         END",
     [(3, "label `ON`"), (4, "label `OUT`"), (7, "THERE")]),
    ("hlasm", MODULE + "  R1     EQU   1\n         LR    R1,15\n         END", [(3, "label `R1`")]),
    # A register is found beside an operand that cannot be read, in the call of a macro and behind SAC.
    ("hlasm", MODULE + "T        DC    CL8'A', AL1(3)\n         LR    R1,15\n         B     THERE\n         END", [(4, "R1")]),
    ("hlasm", MODULE + "         WTO   TEXT=(R3),X='(R4)',Y=R5\n         SAC   512\n         END", [(3, "R3")]),
    ("hlasm", MODULE + "NOTE\nTIME\n         B     NOTE\n         B     TIME\n         END", []),  # both can be macros in column 1
    # C
    ("c", 'char *s = "open;\nint i;', [(1, "string")]),
    ("c", "char c = 'a;\n", [(1, "character")]),
    ("c", "int a; /* open\nint b;", [(1, "comment")]),
    ("c", "int f(void) {\n  if (1) {\n    g();\n}", [(1, "not closed")]),
    ("c", "int f(void) {\n  g(1];\n}", [(2, "does not close")]),
    ("c", "// DD IN holds the numbers.\nint f(void) {\n  g(1];\n}", [(3, "does not close")]),  # a comment, and no JCL
    ("metalc", "int a;\n}", [(2, "closes nothing")]),
])
def test_a_certain_fault_is_found_in_its_line(tag, code, found):
    check = check_script(tag, code)
    assert check is not None
    assert [finding.line for finding in check.findings] == [line for line, _ in found]
    assert all(words in finding.text for finding, (_, words) in zip(check.findings, found, strict=True))


@pytest.mark.parametrize("tag,code,rule,reason", [
    ("jcl", STEP + "...\n//D DD DUMMY\n//D DD DUMMY", "duplicate DD names", "left out"),
    ("rexx", "do i = 1 to 3\n...", "DO, SELECT and END", "left out"),
    ("rexx", "do i = 1 to 3\nsay 'x", "DO, SELECT and END", "is open"),
    ("hlasm", MODULE + "         SITEMAC EQU\n         B     THERE\n         END", "undefined labels", "macros"),
    ("hlasm", MODULE + "         R1    THERE\n         B     THERE\n         END", "undefined labels", "macros"),
    ("hlasm", MODULE + "SITEMAC\n         B     THERE\n         END", "undefined labels", "macros"),
    ("hlasm", MODULE + "A        DC    QX'1'\n         B     THERE\n         END", "undefined labels", "cannot read"),
    ("hlasm", "A        DS    F\nA        DS    F", "duplicate labels", "a part of a module"),
    ("hlasm", MODULE + "         ...\n         B     THERE\n         END", "undefined labels", "left out"),
    ("hlasm", MODULE + "         BR    14", "a missing END", "may be a part"),
    ("c", "int f(void) {\n  ...\n", "braces and parentheses", "left out"),
    ("c", "int f(void) {\n  // ... unchanged\n", "braces and parentheses", "left out"),
    ("c", "int f(void) {\n#ifdef A\n  if (1) {\n#endif\n}", "braces and parentheses", "the preprocessor"),
    ("c", "#define OPEN {\nvoid f(void) OPEN }", "braces and parentheses", "a macro"),
])
def test_a_rule_that_cannot_judge_is_named_with_its_reason(tag, code, rule, reason):
    check = check_script(tag, code)
    assert check is not None and rule not in check.applied()
    assert reason in check.skipped[rule]
    assert all("string" in finding.text for finding in check.findings)


@pytest.mark.parametrize("tag,code", [
    ("cobol", "       MOVE A TO B."), ("jcl", "just words"), ("asm", "mov eax, ebx\nret")])
def test_what_is_none_of_the_four_languages_is_not_checked(tag, code):
    assert check_script(tag, code) is None


# The repair of the form (agent/script_repair.py)


def at(column, text, *behind):
    """A line with something that begins in this column, and the lines after it."""
    return "\n".join([f"{text[0]:<{column - 1}}{text[1]}", *behind])


WORDS = "THE ADDRESS OF THE AREA THAT HOLDS ALL THE WORDS OF IT"  # 54 characters
LINE = f"{WORDS} {WORDS}"
TABLE = "TABLE    DC    A(ROUTINE1,ROUTINE2,ROUTINE3,ROUTINE4,ROUTINE5,RTN6,RT)"  # up to column 70


STATEMENTS = ["M        CSECT", "M        AMODE 31", "         USING M,15", "         COPY  MAC1", "ON       DS    F", "         LTORG", "         B     ON", "         END"]


@pytest.mark.parametrize("form,text,right", [
    ("hlasm", at(30, ("         LA    2,AREA", WORDS)), at(18, ("*", WORDS), "         LA    2,AREA")),
    ("hlasm", at(49, ("         LA    12,0(15)", "R12=" + WORDS[:26]), "         BR    14"),
     at(42, ("         LA    12,0(15)", "R12=" + WORDS[:26]), "         BR    14")),
    ("hlasm", at(50, ("         LA    2,AREA", WORDS[:30]), at(50, (" " * 20 + "LA    3,AREA", WORDS[:30]), "         BR    14")),
     at(42, ("         LA    2,AREA", WORDS[:30]), at(42, (" " * 20 + "LA    3,AREA", WORDS[:30]), "         BR    14"))),
    ("hlasm", at(60, ("D        DCB   DDNAME=A,", "X"), "               DSORG=PS"),
     at(72, ("D        DCB   DDNAME=A,", "X"), "               DSORG=PS")),
    ("hlasm", at(30, ("D        DCB   DDNAME=A,", "FOR IT  +"), "               DSORG=PS,  *", "               MACRF=GM"),
     at(30, ("D        DCB   DDNAME=A,", f"{'FOR IT':<42}X"), at(72, ("               DSORG=PS,", "X"), "               MACRF=GM"))),
    ("hlasm", "D        DCB   DDNAME=A,\n               DSORG=PS,     ALL\n               MACRF=GM",
     at(72, ("D        DCB   DDNAME=A,", "X"), at(72, ("               DSORG=PS,     ALL", "X"), "               MACRF=GM"))),
    ("hlasm", "D        DCB   DDNAME=A,MACRF=GM,-\n               DSORG=PS", at(72, ("D        DCB   DDNAME=A,MACRF=GM,", "X"), "               DSORG=PS")),
    ("hlasm", at(73, ("D        DCB   DDNAME=A,", "X"), "              DSORG=PS"), at(72, ("D        DCB   DDNAME=A,", "X"), "               DSORG=PS")),
    ("hlasm", at(72, ("D        DCB   DDNAME=A,", "X"), "                 DSORG=PS   FOR IT"),
     at(72, ("D        DCB   DDNAME=A,", "X"), "               DSORG=PS     FOR IT")),
    ("hlasm", at(72, ("ON       GET   IN,", "X"), "                 REC", "         BR    14"), at(72, ("ON       GET   IN,", "X"), "               REC", "         BR    14")),
    # Behind a sign in column 72: each of these is a statement for certain.
    ("hlasm", "\n".join([*(f"{line:<71}X" for line in STATEMENTS[:-1]), STATEMENTS[-1]]), "\n".join(STATEMENTS)),
    ("hlasm", at(72, ("         GET   IN,", "X"), at(50, ("               REC", WORDS[:30]), "         BR    14")),
     at(72, ("         GET   IN,", "X"), at(42, ("               REC", WORDS[:30]), "         BR    14"))),
    ("hlasm", f"{TABLE},X\n              A(NEXT)", f"{TABLE},X\n               A(NEXT)"),
    ("hlasm", f"T        DC    C'{'A' * 54}'\n         BR    14", f"T        DC    C'{'A' * 54}X\n               '\n         BR    14"),
    ("hlasm", "D        DCB   DDNAME=INPUT,DSORG=PS,MACRF=(GM,PM),EODAD=ENDOFIN,RECFM=FB,LRECL=80",
     at(72, ("D        DCB   DDNAME=INPUT,DSORG=PS,MACRF=(GM,PM),EODAD=ENDOFIN,", "X"), "               RECFM=FB,LRECL=80")),
    ("hlasm", f"{LONG}\n\n         BR    14", f"T        DC    C'{'A' * 54}X\n               AAAA'\n\n         BR    14"),
    ("hlasm", "T        DC    C'" + "A" * 60 + "',C'B'", "T        DC    C'" + "A" * 54 + "X\n               " + "A" * 6 + "',C'B'"),
    ("hlasm", "T        DC    A(X),\n               A(Y)", "T        DC    A(X),A(Y)"),
    ("hlasm", "T        DC    " + ",".join(["A(THELABEL)"] * 6), "T        DC    " + ",".join(["A(THELABEL)"] * 4) + ",A(THELABX\n               EL),A(THELABEL)"),
    ("hlasm", "T        DC    C'" + "A" * 54 + "X\n" + at(60, ("               A',C'B'", WORDS[:30])),
     "T        DC    C'" + "A" * 54 + "X\n" + at(42, ("               A',C'B'", WORDS[:30]))),
    ("hlasm", "*" * 72 + "\n         SITEMAC\n         BR    14", "*" * 71 + "\n         SITEMAC\n         BR    14"),
    ("hlasm", f"* {LINE}\n         SITEMAC\n         BR    14", f"* {WORDS} THE ADDRESS OF\n* {WORDS[15:]}\n         SITEMAC\n         BR    14"),
    ("hlasm", "*" + "-" * 78 + "*\n         BR    14", "*" + "-" * 69 + "*\n         BR    14"),
    ("hlasm", at(72, ("*        WTO   'A',", "X"), "*              ROUTCDE=11", "         BR    14"),
     at(71, ("*        WTO   'A',", "X"), "*              ROUTCDE=11", "         BR    14")),
    ("hlasm", f"*{WORDS:>69} X\n* A\n         BR    14", f"*{WORDS:>69}\n*{'X':>16}\n* A\n         BR    14"),
    ("hlasm", f"*   {WORDS} {WORDS}\n         BR    14", f"*   {WORDS} THE ADDRESS\n*   {WORDS[12:]}\n         BR    14"),
    ("hlasm", MODULE + "         LR    R1,R15\n         WTO   TEXT=(R3)\nR3       EQU   3\n         END",
     MODULE + "         LR    R1,R15\n         WTO   TEXT=(R3)\nR3       EQU   3\nR1       EQU   1\nR15      EQU   15\n         END"),
    ("hlasm", MODULE + "ON:\n* WHY\n         LTR   R1,R2\nOUT:     BZ    A_LONG_LABEL\nA_LONG_LABEL\n         BM    OUT\n         B     ON\n  R1     EQU   1\n         END",
     MODULE + "ON       DS    0H\n* WHY\n         LTR   R1,R2\nOUT      BZ    A_LONG_LABEL\nA_LONG_LABEL DS    0H\n         BM    OUT\n         B     ON\n"
     "R1       EQU   1\nR2       EQU   2\n         END"),
    *[("hlasm", f"{MODULE}{use}\n         END", f"{MODULE}{use}\nR3       EQU   3\n         END")
      for use in ("         USING 0,R3", "         L     2,0(2,R3)", "         MVCL  R3,R3")],
    # A number in columns 73 to 80 stays there, and a new line has none.
    ("hlasm", at(40, ("         LA    2,AREA", WORDS), at(73, ("         BR    14", "00000200"))),
     at(18, ("*", WORDS), "         LA    2,AREA", at(73, ("         BR    14", "00000200")))),
    ("hlasm", at(60, ("D        DCB   DDNAME=A,", f"{'X':<13}00000100"), at(73, ("               DSORG=PS", "00000200"))),
     at(72, ("D        DCB   DDNAME=A,", "X00000100"), at(73, ("               DSORG=PS", "00000200")))),
    ("hlasm", at(72, ("D        DCB   DDNAME=A,", "X00000100"), "                 DSORG=PS"), at(72, ("D        DCB   DDNAME=A,", "X00000100"), "               DSORG=PS")),
    ("hlasm", at(73, ("T        DC    A(X),", "00000100"), at(73, ("               A(Y)", "00000200"))), at(73, ("T        DC    A(X),A(Y)", "00000100"))),
    ("hlasm", at(73, (f"* {WORDS}", "00000100 AND 1"), "         BR    14"), f"* {WORDS}\n* 00000100 AND 1\n         BR    14"),
    ("jcl", STEP + at(73, ("//D1 DD DSN=A.B,", "00000300"), at(73, ("//                 DISP=SHR", "00000400"), "//D2 DD *", at(73, ("DATA", "00000500")))),
     STEP + at(73, ("//D1 DD DSN=A.B,", "00000300"), at(73, ("//             DISP=SHR", "00000400"), "//D2 DD *", at(73, ("DATA", "00000500"))))),
    # REXX
    ("rexx", "/* all but //* and '/*'  */\nsay 1", "/* all but // * and '/ *'  */\nsay 1"),
    ("rexx", "say 1 /* all but //*   */\nsay 2 /* not //* 3 */", "say 1 /* all but // *  */\nsay 2 /* not // * 3 */"),
    ("rexx", "/* all\n   but //*, '/*', \"/*\" and (/*) */\nsay 1", "/* all\n   but // *, '/ *', \"/ *\" and (/ *) */\nsay 1"),
    ("rexx", at(40, ("say 1", f"/* {WORDS} */")), at(21, ("say 1", f"/* {WORDS} */"))),
    ("rexx", f"/* REXX */ say 1 /* {LINE} */", f"/* REXX */ say 1 /* {WORDS} THE\n{'':<20}{WORDS[4:]} */"),  # nothing goes before line 1
    ("rexx", f"\nsay 1, /* A */\n    substr(text, 3, 4) /* {WORDS} */", f"\n    /* {WORDS} */\nsay 1, /* A */\n    substr(text, 3, 4)"),
    ("rexx", f"/* {WORDS} {WORDS} */\n" + at(73, ("say 1", "00000002")), f"/* {WORDS} THE ADDRESS OF THE\n   {WORDS[19:]} */\n" + at(73, ("say 1", "00000002"))),
    ("rexx", "if verify(value, '0123456789ABCDEF') > 0 then call fail 'it is no hexadecimal value'",
     "if verify(value, '0123456789ABCDEF') > 0 then call fail ,\n  'it is no hexadecimal value'"),
    ("rexx", "say right(a,4,'0')||'-'||right(b,2,'0')||'-'||right(c,2,'0')||'-'||right(d,2,'0')||e",
     "say right(a,4,'0')||'-'||right(b,2,'0')||'-'||right(c,2,'0')||'-'|| ,\n  right(d,2,'0')||e"),
    ("rexx", "  x = right(a,4,'0')'-'right(b,2,'0')'-'right(c,2,'0')'-'right(d,2,'0')'-'right(e,2,'0')",
     "  x = right(a,4,'0')'-'right(b,2,'0')'-'right(c,2,'0')'-'right(d,2, ,\n    '0')'-'right(e,2,'0')"),
    ("rexx", "say 'the address' address left(name_of_the_area, 20) right(length_of_it, 8, '0') 'bytes'",
     "say 'the address' address left(name_of_the_area, 20) ,\n  right(length_of_it, 8, '0') 'bytes'"),
    ("rexx", "if (year // 4 = 0) & (year // 100 <> 0) | (year // 400 = 0) then the_leap_year = 1",
     "if (year // 4 = 0) & (year // 100 <> 0) | (year // 400 = 0) then ,\n  the_leap_year = 1"),
    ("rexx", f"say 'it''s {WORDS} AND {WORDS}'", f"say 'it''s {WORDS} AND THE ' || ,\n  '{WORDS[4:]}'"),
    # JCL
    ("jcl", STEP + "//D1 DD DSN=" + "A" * 40 + ",DISP=SHR,UNIT=SYSDA,SPACE=(TRK,1)",
     STEP + "//D1 DD DSN=" + "A" * 40 + ",DISP=SHR,\n//             UNIT=SYSDA,SPACE=(TRK,1)"),
    ("jcl", STEP + at(60, ("//D1 DD DSN=A.B,", WORDS[:30]), "//             DISP=SHR"),
     STEP + at(42, ("//D1 DD DSN=A.B,", WORDS[:30]), "//             DISP=SHR")),
    ("jcl", f"//J JOB (A),'N',MSGCLASS=X   {WORDS}\n//S EXEC PGM=P", f"//J JOB (A),'N',MSGCLASS=X\n//* {WORDS}\n//S EXEC PGM=P"),
    ("jcl", STEP + f"//D1 DD DSN={'A' * 20},DISP=SHR   {WORDS}", STEP + f"//* {WORDS}\n//D1 DD DSN={'A' * 20},DISP=SHR"),
    ("jcl", STEP + "//D1 DD DSN=A.B,\n//* WHY\n//                 DISP=SHR,\n//                 UNIT=SYSDA",
     STEP + "//* WHY\n//D1 DD DSN=A.B,\n//             DISP=SHR,\n//             UNIT=SYSDA"),
    ("jcl", f"//P PROC A=B   {LINE}", f"//P PROC A=B\n//* {WORDS} THE ADDRESS\n//* {WORDS[12:]}"),
    ("jcl", "//J JOB (A),\n//* WHY\n//                 'N',MSGCLASS=X\n//S EXEC PGM=P", "//J JOB (A),\n//             'N',MSGCLASS=X\n//* WHY\n//S EXEC PGM=P"),
    ("jcl", STEP + "//D1 DD SPACE=(TRK,\n//                 1)", STEP + "//D1 DD SPACE=(TRK,\n//             1)"),
    ("jcl", STEP + f"//D1 DD DSN={'A' * 49},DISP=(SHR)", STEP + f"//D1 DD DSN={'A' * 49},\n//             DISP=(SHR)"),
    ("jcl", STEP + f"//*  {WORDS} {WORDS}", STEP + f"//*  {WORDS} THE ADDRESS\n//*  {WORDS[12:]}"),
])
def test_a_form_that_can_be_read_in_one_way_is_put_right(form, text, right):
    told = repaired(form, text.split("\n"))
    assert "\n".join(told.lines) == right and told.changed and not told.findings
    assert repaired(form, told.lines) == Repaired(told.lines, (), ())


@pytest.mark.parametrize("form,text", [
    # The next operand, or a remark?
    ("hlasm", "D        DCB   DDNAME=A, DSORG=PS,\n               MACRF=GM"),
    ("hlasm", at(72, ("D        DCB   DDNAME=A   DSORG=PS,MACRF=GM", "X"), "         BR    14")),
    ("jcl", STEP + at(60, ("//D1 DD DSN=A.B,", f"DISP=SHR {WORDS}"), "//             UNIT=SYSDA")),
    ("jcl", STEP + at(60, ("//D1 DD DSN=A.B", f"DISP=SHR {WORDS}"))),
    ("jcl", STEP + f"//D1 DD DSN=A.B ,DISP=SHR   {WORDS}"),
    ("jcl", STEP + f"//D1 DD SPACE=(TRK,(1, 1)),UNIT=SYSDA   {WORDS}"),
    ("jcl", STEP + f"//D1 DD SPACE=(TRK 1),UNIT=SYSDA   {WORDS}"),
    ("jcl", STEP + "//D1 DD DSN=A.B,\n//                 THE INPUT\n//D2 DD DUMMY"),
    ("jcl", STEP + "//D1 DD DSN=A.B,\n//                 (SEE) THE INPUT\n//D2 DD DUMMY"),
    *[("hlasm", f"T        DC    A(X), {more}\n               A(Z)") for more in ("A(Y)", "Y,A", "'Y'", "2CL8'Y'", "Y=1")],
    ("hlasm", at(40, ("         MVC   A", f",B {WORDS}"), "         BR    14")),
    ("hlasm", at(40, ("         LA    2,AREA", f"+4 {WORDS}"), "         BR    14")),
    ("hlasm", at(40, ("&A       SETB  (&B", f"EQ 1) {WORDS}"), "         BR    14")),
    # More of the operand, or a mark, with a name of the text behind it?
    ("hlasm", f"         ENTRY {'A' * 56}X\n         BR    14"),
    ("hlasm", f"{TABLE},,X\n              A(NEXT)"),
    ("hlasm", f"{TABLE},XPROG0010\n         BR    14"),
    ("jcl", STEP + "//D1 DD DSN=A.B,\n" + at(18, ("//", f"DISP=SHR,DSN={'A' * 40},X"), "//D2 DD DUMMY")),
    # The next line can go on with the remark, or with the comment.
    *[("hlasm", at(72, ("REC      DS    F", "X"), f"         {more}")) for more in (
        "THE   4 BYTES", "END   THE LOOP", "TIME", "COPY R1 TO R2", "GET REC FROM IT", "DS NAMES", "OR R1,R2 IS 0", "CHECK R1, THEN R2",
        "CHECK (SEE THERE) R1", "CHECK IT'S OPEN", "AMODE 31 OR 24")],
    ("hlasm", at(72, ("* THE ADDRESS", "X"), "      AND THE LENGTH", "         BR    14")),
    ("hlasm", at(50, ("         MVC   A,B", WORDS[:30]), "               A REMARK")),
    # In a line of its own the remark would say that a part is left out, and the check would no longer look for the other fault.
    ("hlasm", MODULE + at(40, ("         LA    2,0(1)", f"... {WORDS}"), "         B     NOWHERE", "         END")),
    ("jcl", STEP + f"//D1 DD DUMMY   ... {LINE}\n//D1 DD DUMMY"),
    ("rexx", f"\ndo 3 /* ... {LINE} */\nsay 1"),
    # What stands where the next operand belongs is none, or can be a statement.
    *[("hlasm", at(72, ("         WTO   'A',", "X"), f"                 {more}")) for more in ("BR    14", "RETURN")],
    *[("hlasm", at(72, ("T        DC    A(X),", "X"), " " * blanks + more)) for blanks in (14, 17)
      for more in ("/* THE INPUT */", "1. OPEN IT", "NOTE: IT IS THE INPUT", "* THE INPUT", "*------ THE INPUT")],
    # The operand is whole, or the comma is one too many.
    ("hlasm", "D        DCB   DDNAME=A\n               DSORG=PS," + WORDS),
    ("hlasm", at(72, ("D        DCB   DDNAME=A,", "X"), "         BR    14")),
    ("hlasm", "         SAVE  (14,12),,*\n               T=1"),
    ("hlasm", "T        DC    C'" + "A" * 80),
    # The lines are read in another way.
    ("hlasm", at(40, ("         EXEC  CICS RETURN", "TRANSID(ABCD) COMMAREA(AREA) LENGTH(100)"), "         BR    14")),
    *[("hlasm", at(40, ("         LA    2,AREA", WORDS), "         BR    14", f"         {word}")) for word in ("ICTL", "AGO", "AIF", "AREAD", "AINSERT", "REPRO")],
    ("hlasm", "*PROCESS " + "FLAG(NOCONT) " * 6 + "RENT\nM        CSECT"),
    ("hlasm", f"T        DC    C'{'A' * 700}'"),
    ("hlasm", at(50, ("         LA    2,AREA", f"{WORDS[:23]}00000200"), "         BR    14")),
    ("rexx", at(73, ("/* all */", "00000100"), f"say 1 /* {LINE} */")),
    ("hlasm", f"* {LINE}\n               {WORDS}\n         BR    14"),
    ("jcl", JOB + "// IF (S1.RC = 0 & S2.RC = 0 & S3.RC = 0 & S4.RC = 0 & S5.RC = 0 & S6.RC = 0) THEN\n//S EXEC PGM=P\n// ENDIF"),
    ("jcl", STEP + f"//D1 DD DATA\n//* {LINE}\n{LINE}\n/*"),
    ("jcl", STEP + "//D1 DD DSN=" + "A" * 44 + ",DISP=SHR,UNIT=A00000300"),
    ("jcl", STEP + at(73, ("//D1 DD DSN=A.B,", "00000300"), f"//* {WORDS} {WORDS[:18]}", "//                 DISP=SHR")),
    ("jcl", STEP + "//D1 DD DSN=A.B,\n" + at(40, ("   //        A.B", WORDS))),
    ("jcl", STEP + f"//*MAIN {LINE}\n//*%OPC {LINE}\n//* %%SET %%A = {LINE}"),
    ("jcl", STEP + "//D1 DD DSN=A.B,\n//*FORMAT PR,DDNAME=A\n//                 DISP=SHR"),
    # Something may define the register, and one does so in its own way.
    ("hlasm", MODULE + "         LR    R1,R15\n         SITEREGS\n         END"),
    ("hlasm", MODULE + "         LR    R1,R15\nR1       EQU   2\n         END"),
    ("hlasm", (MODULE + "         LR    R1,15\n         END\n") * 2),
    ("hlasm", MODULE + "         MVC   R1,0(2)\n         TR    R1,0(2)\n         END"),  # a field that is not there
    *[("hlasm", MODULE + f"         LR    R2,R3\n         {wrong}\n         END") for wrong in ("B     R1", "TR    0(2),R1")],
    # A label before data, one of data, one that is there twice, one whose line goes on, one without room for an operation, and one in a part.
    ("hlasm", "ON\n         LTR   1,1\n         BZ    ON"),
    ("hlasm", MODULE + "AREA\n         DC    F'0'\n         B     AREA\n         END"),
    ("hlasm", MODULE + "AREA\n         ST    1,AREA\n         END"),
    ("hlasm", MODULE + "ON\n         LTR   1,1\nON       BZ    ON\n         END"),
    ("hlasm", MODULE + "         LR    R1,R2\n R1      EQU   1\n R1      EQU   1\n         END"),
    ("hlasm", MODULE + at(72, ("ON", "X"), "               WHY", "         B     ON", "         END")),
    ("hlasm", MODULE + "O" * 63 + "\n  B " + "O" * 63 + "\n         END"),
    # An operation, a macro or a member for COPY in column 1, and a word that is an operation and a name.
    ("hlasm", MODULE + "".join(f"{word}\n         LTR   1,1\n" for word in ("PR", "LTORG", "END", "SITEMAC", "COPYMEM")) + "         END"),
    ("hlasm", MODULE + "TIME\n         LTR   1,1\n         B     TIME\n         END"),
    ("hlasm", MODULE + "NOTE:    CHECK THE RETURN CODE\n         BR    14\n         END"),
    # A comment without its end, or with one that was meant to stand in it.
    ("rexx", "/* what follows\nsay 1\n/* and more */\nsay 2"),
    ("rexx", "/* what follows\nsay 1 /*... more */\nsay 2"),
    ("rexx", "/* what follows\nsay 1\n//* and more */\nsay 2"),
    ("rexx", "/* Step 2: /* the list */ listcat"),
    ("rexx", "/* Step 2: /* the list */\nlistcat"),
    ("rexx", "/* not the //* */ listcat"),
    ("rexx", "/* what ends it is */ here, //* and //* too */\nsay 1"),
    ("rexx", "/* from //* to //* or to the */\n  sign */\nsay 1"),
    ("rexx", f"say left(name_of_the_area, 20) 'it is {WORDS}"),
    # Its own lines are what it reads, and a remark in line 1 that nothing can go before.
    ("rexx", f"do i = 1 to sourceline()\n  say sourceline(i) /* {LINE} */\nend"),
    ("rexx", f"/* REXX */ say 1, /* {LINE} */\n  2"),
    ("rexx", f"/* {LINE} REXX */"),
    # A pattern, a hexadecimal and a binary string, the name of a program or a function, and a word that is too long.
    ("rexx", f"parse var line a '{LINE}' b"),
    ("rexx", "x = '" + "C1C2 " * 20 + "C3'x"),
    ("rexx", "x = '" + "0101 " * 20 + "1'b"),
    ("rexx", f"say '{LINE}'(1)"),
    ("rexx", f"address '{LINE}'"),
    ("rexx", "say " + "a" * 90),
    # Another language, and one without a repair.
    ("hlasm", STEP + at(60, ("//D1 DD DSN=A.B", WORDS[:30]))),
    ("c", f"int a; /* {LINE} */"),
    ("hlasm", "         BR    14   \n         END"),
    ("cobol", f"      * {LINE}"),
])
def test_what_can_be_read_in_two_ways_stays_as_it_is(form, text):
    told = repaired(form, text.split("\n"))
    assert (told.lines, told.changed) == (tuple(text.split("\n")), ())


@pytest.mark.parametrize("times,where", [
    (1, "lines 1 to 2"), (3, "lines 1 to 2, 4 to 5 and 7 to 8"),
    (10, "lines 1 to 2, 4 to 5, 7 to 8, 10 to 11, 13 to 14, 16 to 17, 19 to 20, 22 to 23 and 2 more")])
def test_what_was_changed_is_told_with_its_lines_in_the_new_text(times, where):
    assert repaired("hlasm", [f"* {LINE}", "         BR    14"] * times).changed == (
        f"text was moved into its columns: 1 to 71, a mark in 72, a continued operand from 16 on ({where})",)
    module = [*MODULE.split("\n")[:-1], *["         LR    R1,15", "*" * 72] * times, "         END"]
    line = 2 * times + 3
    assert repaired("hlasm", module).changed[1] == f"an EQU was added for each register name that had none (line {line})"
    # What is certain is put right, and the finding stands at the comment that is not.
    told = repaired("rexx", ["/* all but //* */", "say 1", "/* it says", "   /* or not */"])
    assert (told.lines[0], [finding.line for finding in told.findings]) == ("/* all but // * */", [3])


def hlasm_said(code):
    reader = _HlasmReader(Check("HLASM"))
    reader.read(code.split("\n"))
    return [(read.name, read.operation, read.operand) for read in reader.out]


def hlasm_broken(code):
    """A remark behind each statement that runs over its end, and the marks of macro calls in another column."""
    begins = {number for number, (_, _, operand) in zip(hlasm_begins(code), hlasm_said(code), strict=True) if operand}
    return "\n".join(
        f"{line[:71].rstrip():<61} X" if line[71:].strip() and line[:71].rstrip().endswith(",")
        else f"{line:<40} {WORDS}" if number in begins and not line[71:].strip() else line
        for number, line in enumerate(code.split("\n"), 1))


def hlasm_begins(code):
    reader = _HlasmReader(Check("HLASM"))
    reader.read(code.split("\n"))
    return [read.number for read in reader.out]


def jcl_said(code):
    return [(one.name, one.operation, one.operand, one.step) for one in statements(code.split("\n"))]


def jcl_broken(code):
    """A remark behind each statement that runs over its end, and the lines that continue one too far to the right."""
    lines = code.split("\n")
    for first, numbers in _read_jcl(lines, Check("JCL")).parts.items():
        words = lines[first - 1].split()
        if words[2:] and words[1] in ("EXEC", "DD") and not any(len(lines[number - 1]) > 70 for number in numbers):
            for number in numbers[1:]:
                lines[number - 1] = "//" + " " * 20 + lines[number - 1][2:].lstrip()
            lines[numbers[-1] - 1] = f"{lines[numbers[-1] - 1]:<40} {WORDS}"
    return "\n".join(lines)


def rexx_said(code):
    """An exec without comments, blanks that say nothing and ends of lines that a comma takes away; a string in two parts is one."""
    text = "".join(" " if kind == "blank" else code[start:end].replace(" ", "~") for kind, start, end in _rexx_parts(code) if kind != "comment")
    text = re.sub(r"\n+", "\n", re.sub(r" *\n *", "\n", text)).replace(",\n", " ")
    text = re.sub(r"(?<=\() +| +(?=\))| *([-+*/%|&=<>\\,;:]) *", r"\1", re.sub(" +", " ", text))
    return re.sub(r"(['\"])\|\|\1", "", text).strip()


def rexx_broken(code):
    """Each clause in one line, and a remark behind it that runs over its end."""
    parts, out = list(_rexx_parts(code)), ""
    for at, (kind, start, end) in enumerate(parts):
        ends = kind == "newline" and at > 0 and parts[at - 1][0] != "comment" and out.rpartition("\n")[2].strip() != ""
        if ends and out.rstrip().endswith(","):
            out = out.rstrip()[:-1] + " "
        else:
            out += f"  /* {WORDS} */\n" if ends else code[start:end]
    return out


@pytest.mark.parametrize("language,changed,said,broken", [
    ("hlasm", 64, hlasm_said, hlasm_broken), ("jcl", 47, jcl_said, jcl_broken), ("rexx", 40, rexx_said, rexx_broken)])
def test_a_correct_script_whose_form_was_broken_says_the_same_when_it_is_put_right(language, changed, said, broken):
    told = 0
    for title, _, code in collection(language):
        text = code.rstrip("\n")
        right = repaired(language, broken(text).split("\n"))
        if right.changed:
            told += 1
            assert (title, said("\n".join(right.lines)), right.findings) == (title, said(text), ())
            assert max(map(len, right.lines)) <= 80, title
    assert told == changed
