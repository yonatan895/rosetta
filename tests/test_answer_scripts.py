"""The form check of answered scripts (agent/script_check.py): what it finds, and what it must not."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from rosetta.agent import script_repair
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
PARM = "//S EXEC PGM=P,PARM='ABC,REGION=4M\n//D DD DUMMY"
PATH = "//D DD PATH='/".ljust(71, "a") + "\n//        bbb"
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
    # What was put in has to stand where it was lost, and be read as what it is.
    ("jcl", STEP + "//D DD DSN=A.B,\n  //  DISP=SHR", STEP + "//D DD DSN=A.B,\n//  DISP=SHR", True),
    ("jcl", STEP + "//I DD *,\n LISTDS 'A.B'", STEP + "//I DD *,LISTDS 'A.B'", False),
    ("jcl", "//J JOB (A),\n 'N',CLASS=A\n//S EXEC PGM=P", "//J JOB (A)\n 'N',CLASS=A\n//S EXEC PGM=P", False),
    ("jcl", JOB + PARM, JOB + PARM.replace("ABC", "ABC'"), True),
    ("jcl", JOB + PARM, JOB + PARM.replace("4M", "4M'"), False),
    ("jcl", STEP + LONG + "\n//  EXPDT=1", STEP + LONG + ",\n//  EXPDT=1", False),
    ("jcl", STEP + PATH + "'\n//  FILEDATA=TEXT", STEP + PATH + "',\n//  FILEDATA=TEXT", False),
    ("jcl", STEP + "//D DD DISP=(NEW,UNIT=VIO\n//E DD DUMMY", STEP + "//D DD DISP=(NEW,UNIT)=VIO\n//E DD DUMMY", False),
    ("jcl", STEP + "//D DD SPACE=(CYL,1,1),RLSE)", STEP + "//D DD SPACE=(CYL,1,1),RLSE", False),
    ("rexx", "do 2\ndo 3\nsay 'a',\n'b'", "do 2\ndo 3\nend\nsay 'a',\nend\n'b'", False),
    ("rexx", "say 'a /* note */", "say 'a /* note */'", False),
    ("rexx", "/* a\n * b\nsay 1", "/* a */\n * b\nsay 1", False),
    ("c", "if (a) {\n  b();\n  c();", "if (a) {}\n  b();\n  c();", False),
])
def test_a_correction_is_taken_only_when_nothing_but_the_form_has_changed(tag, first, corrected, accepted):
    before, after = check_script(tag, first), check_script(tag, corrected)
    assert before is not None and after is not None and len(after.findings) < len(before.findings)
    assert only_form_changed(before, after, first, corrected) is accepted


def _marked(line: str) -> str:
    return line[:71].ljust(71) + "X"


def _swapped(operands: str) -> str:
    """The operands of a line in another order, the comma at its end aside."""
    parts = re.findall(r"(?:[^,()']|\([^()]*(?:\([^()]*\)[^()]*)*\)|'[^']*')+", operands.rstrip(","))
    return ",".join(reversed(parts)) + "," * operands.endswith(",")


def _two_lines(tag: str, lines: list[str]) -> Iterator[tuple[list[str], int, str, str, str]]:
    """The script with one statement on two lines, for every statement and every comma between its
    operands: (lines, index of the first, that line up to its comma, its remark, the other operands)."""
    data = check_script(tag, "\n".join(lines)).data
    start = r"(//\S* +(?:DD|EXEC|JOB) +)" if tag == "jcl" else r"([A-Z]\S* +| +)([A-Z]+ +)"
    for at, line in enumerate(lines):
        found = re.fullmatch(start + r"([^ '.]+(?:\.[^ '.]+)*)(  +\S.*)?", line[:71].rstrip())
        around = "".join(before[71:72] for before in lines[max(at - 1, 0):at + 1]).strip()
        if found is None or at + 1 in data or around or lines[at + 1:] and re.match(r"//  *[^ ]| {15}", lines[at + 1]):
            continue
        operands, remark = found.group(found.lastindex if found[found.re.groups] is None else found.re.groups - 1), (
            found[found.re.groups] or "")
        for comma in re.finditer(",", operands):
            one, two = line[:len(line[:71].split(operands)[0])] + operands[:comma.end()], operands[comma.end():]
            if two and len(one + remark) < 71:
                second = "//   " + two if tag == "jcl" else " " * 15 + two
                first = one + remark if tag == "jcl" else _marked(one + remark)
                yield [*lines[:at], first, second, *lines[at + 1:]], at, one, remark, two


def _statement_faults(tag: str, lines: list[str]) -> Iterator[tuple[str, list[str], list[str], dict[str, list[str]]]]:
    """(fault, the script with it, the right correction, wrong ones) for JCL and HLASM statements on
    two lines."""
    for right, at, one, remark, two in _two_lines(tag, lines):

        def put(*new: str, at: int = at, right: list[str] = right) -> list[str]:
            return [*right[:at], *new, *right[at + 2:]]

        bare, second = one[:-1], right[at + 1]
        mark = _marked if tag == "hlasm" else str
        other = two[:-1] + ("Q" if two[-1] != "Q" else "Z")
        wrong = {
            "a mark instead of the comma": put(_marked(bare + remark), second),
            "the comma behind a blank": put(_marked(bare + " ," + remark), second),
            "the operands dropped": put(bare + remark),
            "the operands in a comment line": put(bare + remark, ("//*  " if tag == "jcl" else "*") + second[5:]),
            "the operands behind a blank": put(bare + " " + two),
            "a letter changed": put(mark(one + remark), second[:-len(two)] + other),
            "a letter changed in the first line": put(mark(one[:-2] + ("Q" if one[-2] != "Q" else "Z") + "," + remark), second),
            "the comma past column 71": put(bare.ljust(71) + ",", second),
            "too far right": put(mark(one + remark), " " * 20 + two if tag == "hlasm" else "//" + " " * 18 + two),
            "a remark added": put(mark(one + remark + " NOTE"), second),
            "the next line dropped": [*right[:at + 2], *right[at + 3:]] if right[at + 2:] else put(),
        }
        if remark:
            wrong["the remark dropped"] = put(mark(one), second)
        if _swapped(two) != two:
            wrong["another order"] = put(mark(one + remark), second[:-len(two)] + _swapped(two))
        if tag == "jcl":
            yield "no comma", put(bare + remark, second), right, wrong
            yield "too far right", put(one + remark, "//" + " " * 16 + two), right, wrong
            if not remark and "DLM" not in two:  # a longer delimiter would never end its data
                long = other.ljust(72 - len(one), "Z")
                yield "past column 71", put(one + long), put(one, "//   " + long), {
                    "cut at column 71": put((one + long)[:71]),
                    "a mark and no comma": put(_marked(bare), "//   " + long),
                    "the rest behind a blank": put(bare + " " + long),
                    "the rest behind a comma and a blank": put(one + " " + long)}
        else:
            wrong["text after the mark"] = put(_marked(one + remark) + "NOTE", second)
            yield "no mark", put(one + remark, second), right, wrong
            yield "too far right", put(_marked(one + remark), " " * 17 + two), right, wrong


def _remark_faults(lines: list[str]) -> Iterator[tuple[str, list[str], list[str], dict[str, list[str]]]]:
    """HLASM: the remark of a statement runs into column 72."""
    places = [at for at, line in enumerate(lines[:-1]) if re.fullmatch(r"\S* +[A-Z]+ +[^ ']+", line) and len(line) < 40
              and re.match(r" {0,14}[^ *]", lines[at + 1]) and not (at and lines[at - 1][71:72].strip())]
    for at in places[:3]:
        def put(*new: str, at: int = at) -> list[str]:
            return [*lines[:at], *new, *lines[at + 1:]]

        line = lines[at]
        wrong = {
            "the remark dropped": lines,
            "the remark cut too far": put(line + "  KEEP THIS"),
            "another remark": put(line + "  KEEP THAT NOTE"),
            "the operand cut": put(line[:-1] + "  KEEP THIS NOTE"),
            "the next line drawn in": [*lines[:at], _marked(line + "  KEEP THIS NOTE"),
                                       " " * 15 + lines[at + 1].strip(), *lines[at + 2:]]}
        yield "a long remark", put((line + "  KEEP THIS NOTE").ljust(69) + "AND"), put(line + "  KEEP THIS NOTE"), wrong
        yield "a long note to verify", put((line + "  VERIFY THE FIELD").ljust(69) + "AND"), put(
            line + "  VERIFY THE FIELD AND"), {"the note cut": put(line + "  VERIFY THE FIELD")}


def _line_faults(tag: str, lines: list[str]) -> Iterator[tuple[str, list[str], list[str], dict[str, list[str]]]]:
    """REXX and C: a closing line, a quote or a bracket is gone."""
    closing = re.compile(r"\s*end\s*", re.IGNORECASE) if tag == "rexx" else re.compile(r"\s*\}\s*")
    for at, line in enumerate(lines):
        rest = lines[at + 1:]

        def put(*new: str, at: int = at) -> list[str]:
            return [*lines[:at], *new, *lines[at + 1:]]

        if closing.fullmatch(line) and at:
            word = line.strip()
            wrong = {
                "in the line before": [*lines[:at - 1], lines[at - 1] + " " + word, *rest],
                "in a comment": put("/* " + word + " */"),
                "with more": put(word + "; call other" if tag == "rexx" else "other(); }"),
                "the line before dropped": [*lines[:at - 1], line, *rest]}
            if lines[at - 1].endswith(","):
                wrong["after a comma"] = put(line)
            yield "no end", put(), lines, wrong
        for quote in "'\"":
            found = re.fullmatch(rf"([^'\"/]*{quote}[^'\"/]*[a-z.,:])({quote})([^'\"/]*)", line)
            if found is None:
                continue
            before, _, behind = found.groups()
            wrong = {
                "inside a word": put(before[:-2] + quote + before[-2:] + behind),
                "a letter changed": put(before[:-1] + "Q" + quote + behind),
                "the opening one dropped": put(before.replace(quote, "") + behind),
                "the line in a comment": put("/* " + before + behind + " */"),
                "the next line dropped": [*lines[:at], line, *rest[1:]] if rest else []}
            if behind.endswith(","):
                wrong["the comma in the string"] = put(before + behind + quote)
            yield "no quote", put(before + behind), lines, wrong
        if tag == "c" and re.fullmatch(r"\s+[^'\"]*\w\);", line):
            yield "no bracket", put(line[:-2] + ";"), lines, {
                "the opening one dropped": put(line[:-2].replace("(", " ", 1) + ";"),
                "a letter changed": put(line[:-3] + "Q);"),
                "the next line dropped": [*lines[:at], line, *rest[1:]] if rest else []}


@pytest.mark.parametrize("language,planted", [("jcl", 250), ("rexx", 60), ("hlasm", 300), ("c", 35)])
def test_of_generated_corrections_only_the_right_one_is_taken(language, planted):
    """From every correct script: one fault that a finding names, the right correction, which is the
    script itself, and wrong ones. Two more faults at the end of JCL and HLASM are always set right:
    a wrong correction that a rule finds too then has fewer findings, and only its text tells."""
    first, second = {"jcl": ("//Z DD DSN=A.B", "//   UNIT=SYSDA"),
                     "hlasm": ("         WTO   'A',", " " * 15 + "ROUTCDE=11")}.get(language, ("", ""))
    right_end = {"jcl": first + ",", "hlasm": _marked(first)}.get(language, "")

    def taken(faulty: list[str], reply: list[str]) -> bool | None:
        judged = script_repair.review(f"```{tag}\n" + "\n".join(faulty) + "\n```")
        if judged is None or not judged.to_correct:
            return None
        review = script_repair.review(f"```{tag}\n" + "\n".join([*faulty, *[first, second] * 2]) + "\n```")
        script_repair.take(review, f"```{tag}\n" + "\n".join([*reply, *[right_end, second] * 2]) + "\n```")
        return bool(review.corrected)

    seen = 0
    failures = []
    for title, block in re.findall(rf"^## {language} (.*?)\n(.*?)(?=^## |\Z)", CORRECT, re.MULTILINE | re.DOTALL):
        for fence in FENCE_RE.finditer(block):
            tag, lines = fence[1], fence[2].rstrip("\n").split("\n")
            faults = [*_line_faults(language, lines)] if language in ("rexx", "c") else [
                *_statement_faults(language, lines), *(_remark_faults(lines) if language == "hlasm" else [])]
            if language == "hlasm":
                faults = faults[::5]  # the collection has nearly 2000 places
            for fault, faulty, right, wrong in faults:
                verdict = taken(faulty, right)
                if verdict is None:
                    continue  # a rule that cannot judge this script
                seen += 1
                if not verdict:
                    failures.append((title, fault, "the right one"))
                failures += [(title, fault, name) for name, reply in wrong.items() if taken(faulty, reply)]
    assert failures == []
    assert seen >= planted
