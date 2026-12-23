"""The form check of answered scripts (agent/script_check.py): what it finds, and what it must not."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from rosetta.agent.answer import FENCE_RE
from rosetta.agent.script_change import only_form_changed
from rosetta.agent.script_check import check_script

CORRECT = (Path(__file__).parent / "data" / "correct_scripts.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("language,count", [("jcl", 53), ("rexx", 44), ("hlasm", 68), ("c", 45)])
def test_no_correct_script_of_the_collection_has_a_finding(language, count):
    scripts = [(title, fence[1], fence[2]) for title, block in
               re.findall(rf"^## {language} (.*?)\n(.*?)(?=^## |\Z)", CORRECT, re.MULTILINE | re.DOTALL)
               for fence in FENCE_RE.finditer(block)]
    assert len(scripts) == count
    checks = {title: check_script(tag, code) for title, tag, code in scripts}
    assert {title: check.findings for title, check in checks.items() if check is None or check.findings} == {}


JOB = "//J JOB (A),'N',CLASS=A\n"
STEP = JOB + "//S EXEC PGM=P\n"
MODULE = "M        CSECT\n         USING M,15\n"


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
    ("asm", "*" * 72 + "\n         BR    14", [(1, "comment")]),
    ("hlasm", "D        DCB   DDNAME=A,\n               DSORG=PS", [(2, "no mark in column 72")]),
    ("hlasm", "D        DCB   DDNAME=A,".ljust(71) + "X\n                 DSORG=PS", [(2, "column 16")]),
    ("hlasm", MODULE + "A        DS    F\nA        DS    H\n         END", [(4, "defined twice")]),
    ("hlasm", MODULE + "         B     NOWHERE\n         BR    14\n         END", [(3, "NOWHERE")]),
    ("hlasm", MODULE + "         LA    1,=A(GONE)\n         END", [(3, "GONE")]),
    ("hlasm", MODULE + "T        DC    A(GONE,T),C'NOT(HERE)'\n         END", [(3, "GONE")]),
    ("hlasm", MODULE + "         LR    R1,15\n         END", [(3, "R1")]),
    ("hlasm", MODULE + "A        DS    CL3\n         MVC   A(L'A),=C'B C'\n         B     GONE\n         END", [(5, "GONE")]),
    ("hlasm", MODULE + "         BR    14\nA        DS    F", [(4, "no END")]),
    # C
    ("c", 'char *s = "open;\nint i;', [(1, "string")]),
    ("c", "char c = 'a;\n", [(1, "character")]),
    ("c", "int a; /* open\nint b;", [(1, "comment")]),
    ("c", "int f(void) {\n  if (1) {\n    g();\n}", [(1, "not closed")]),
    ("c", "int f(void) {\n  g(1];\n}", [(2, "does not close")]),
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
    ("hlasm", MODULE + "         SITEMAC\n         B     THERE\n         END", "undefined labels", "macros"),
    ("hlasm", MODULE + "A        DC    QX'1'\n         B     THERE\n         END", "undefined labels", "cannot read"),
    ("hlasm", "A        DS    F\nA        DS    F", "duplicate labels", "a part of a module"),
    ("hlasm", MODULE + "         ...\n         B     THERE\n         END", "undefined labels", "left out"),
    ("hlasm", MODULE + "         BR    14", "a missing END", "may be a part"),
    ("c", "int f(void) {\n  ...\n", "braces and parentheses", "left out"),
    ("c", "int f(void) {\n  // ... unchanged\n", "braces and parentheses", "left out"),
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


COPY = JOB + "//S EXEC PGM=IEBGENER\n//SYSUT1 DD DSN=PAY.MASTER,DISP=SHR\n//SYSUT2 DD DSN=PAY.COPY\n//   DISP=(NEW,CATLG)"
COPIED = COPY.replace("PAY.COPY\n", "PAY.COPY,\n")
LONG = "//D DD DSN=PAY.COPY,DISP=(NEW,CATLG,DELETE),SPACE=(CYL,(5,5)),UNIT=SYSDA,VOL=SER=PAY001"
DCB = "D        DCB   DDNAME=A,              INPUT\n               DSORG=PS\n         BR    14"
WIDE = "         L     1,A              " + "REMARK " * 6 + "\n         BR    14"


@pytest.mark.parametrize("tag,first,corrected,accepted", [
    # Only the form of what a finding names is set right.
    ("jcl", COPY, COPIED, True),
    ("jcl", STEP + LONG, STEP + LONG.replace("SPACE", "\n//  SPACE"), True),
    ("jcl", STEP + "//D DD DISP=(NEW, CATLG)\n//E DD DUMMY", STEP + "//D DD DISP=(NEW,CATLG)\n//E DD DUMMY", True),
    ("jcl", STEP + "//D DD DISP=(NEW,CATLG,DSN=A.B", STEP + "//D DD DISP=(NEW,CATLG),DSN=A.B", True),
    ("jcl", JOB + "// IF RC=0 THEN\n//S EXEC PGM=P", JOB + "// IF RC=0 THEN\n//S EXEC PGM=P\n// ENDIF", True),
    ("hlasm", DCB, DCB.replace("INPUT", "INPUT".ljust(33) + "X"), True),
    ("hlasm", WIDE, WIDE.replace("REMARK \n", "\n"), True),
    ("hlasm", MODULE + "         BR    14\nA        DS    F", MODULE + "         BR    14\nA        DS    F\n         END   M", True),
    ("rexx", "do i = 1 to 3\nsay i\nsay 'x'", "do i = 1 to 3\nsay i\nend i\nsay 'x'", True),
    ("rexx", "/* a\n * b\nsay 1", "/* a\n * b\n */\nsay 1", True),
    ("c", 'f("a);\ng();', 'f("a");\ng();', True),
    ("c", "void f(void) {\n  if (g(1)\n    h();\n}", "void f(void) {\n  if (g(1))\n    h();\n}", True),
    # The rules find nothing in these either, but they say something else.
    ("jcl", COPY, COPY.replace("\n//   DISP=(NEW,CATLG)", ""), False),
    ("jcl", COPY, COPIED + "\n//S2 EXEC PGM=IEFBR14\n//D DD DSN=PAY.MASTER,DISP=(OLD,DELETE)", False),
    ("jcl", COPY, COPIED.replace("MASTER", "#").replace("COPY,", "MASTER,").replace("#", "COPY"), False),
    ("jcl", COPY, COPIED.replace("(NEW,CATLG)", "(NEW,PASS)"), False),
    ("jcl", COPY, COPY.replace("\n//   DISP", " DISP"), False),
    ("jcl", JOB + "// IF RC=0 THEN\n//S EXEC PGM=P\n//I DD *\nA\nB", JOB + "// IF RC=0 THEN\n//S EXEC PGM=P\n//I DD *\nA\n// ENDIF\nB", False),
    ("jcl", COPY + "  VERIFY", COPIED, False),
    ("jcl", COPY + "\n//SYSIN DD DUMMY", COPIED, False),
    ("hlasm", DCB, DCB.replace("INPUT", "INPUT".ljust(33) + "X").replace("=PS", "=PO"), False),
    ("hlasm", MODULE + "         BR    14\nA        DS    F", MODULE + "         BR    14\n         END\nA        DS    F", False),
    ("rexx", "do i = 1 to 3\nsay i", "do i = 1 to 3\nend\nsay 2", False),
    ("rexx", "do i = 1 to 3\nsay i", "do i = 1 to 3\nsay i\nend j", False),
    ("rexx", "/* a\nsay 1\nsay 2", "/* a\nsay 1\n*/\nsay 2", False),
    ("c", 'f("a);\ng();', 'f("b");\ng();', False),
])
def test_a_correction_is_taken_only_when_nothing_but_the_form_has_changed(tag, first, corrected, accepted):
    before, after = check_script(tag, first), check_script(tag, corrected)
    assert before is not None and after is not None and len(after.findings) < len(before.findings)
    assert only_form_changed(before, after, first, corrected) is accepted
