"""Java (ADR-0028): a program that is compiled and started in a z/OS UNIX directory of its run.

Both steps run one REXX exec of ours. It gives a text to the shell with BPXWUNIX, and carries input and output between data sets and the
shell. BPXBATCH would do that too, but it returns an exit status times 256, and does not tell whether the user of the job has access to z/OS
UNIX. The exec also puts five characters where the shell and Java have them, in IBM-1047: other code pages have them in other places. The
job brings these five itself, so they came in the same way as the program did.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from rosetta.coding_loop.agreement import OUTPUT_CHARS
from rosetta.coding_loop.language import ONCE, Language, Left
from rosetta.zos_jobs.connection import RECORD_CHARS

TOLD_MAX = 10  # lines with an error
_MORE_MAX = 4  # lines of one message behind its first
_CLASS_RE = re.compile(r"public (?:final )?class ([A-Za-z][A-Za-z0-9_]{0,59})(?![\w$])")
_PACKAGE_RE = re.compile(r"\s*package\s+[\w.]+\s*;")
_MESSAGE_RE = re.compile(r"\w+\.java:(\d+): (error: )?(.*)")
_COUNT_RE = re.compile(r"\d+ (?:error|warning)s?|Note: .*")

# What the job writes in place of messages when the system lacks something.
_LACKS = {
    "ROSETTA ACCESS": "The user of these jobs has no access to z/OS UNIX, and Java needs it",
    "ROSETTA DIRECTORY": "The user of these jobs cannot make a directory in the one that `java_directory` names",
    "ROSETTA SDK": "Java does not start from the path that `java_sdk` names, or no compiler is there",
}


def _start(lines: Sequence[str]) -> str:
    """The class that is started, which its file is named after. Empty when no line declares one."""
    return next((found[1] for line in lines if (found := _CLASS_RE.match(line))), "")


def _fault(lines: Sequence[str]) -> str | None:
    if not _start(lines):
        return ("The program was not run. No line begins in column 1 with \"public class\" and a name of at most 60 letters, digits and "
                "underscores.")
    package = next((number for number, line in enumerate(lines, 1) if _PACKAGE_RE.match(line)), None)
    return f"The program was not run. Line {package}: leave out the package statement." if package else None


def _refused(left: Left) -> list[str]:
    """The first error of the compiler on each line, because others there mostly follow from it. The source and the mark under it, which the
    compiler shows too, are left out."""
    errors: dict[int, list[str]] = {}
    at, said = 0, list[str]()
    for line in left.data_set("LISTING"):
        if found := _MESSAGE_RE.match(line):
            at, said = int(found[1]), [found[3].strip()]
            if found[2]:  # else it is a warning
                errors.setdefault(at, said)
        elif _COUNT_RE.fullmatch(line.strip()):
            said = []
        elif line.strip() not in ("", "^") and line not in left.program[at - 1 : at]:
            said.append(" ".join(line.split()))
    told = [f"Line {at}: {', '.join(said[: 1 + _MORE_MAX])}" for at, said in errors.items()]
    return told if len(told) <= TOLD_MAX else [*told[:TOLD_MAX], f"Not shown: errors in {len(told) - TOLD_MAX} more lines."]


LANGUAGE = Language(
    name="java", title="Java", tag="java",
    steps=Path(__file__).with_suffix(".jcl").read_text(encoding="utf-8"), makes={"LIB": 0, "JAVAC": 0}, region="0M",
    start=_start, call=lambda start, argument: ("IRXJCL", f"JAVA {argument}".rstrip()), fault=_fault, refused=_refused,
    lacks=lambda left: _LACKS.get("".join(left.data_set("LISTING")[:1]), ""),
    how=f"""\
{ONCE}
- It reads the test's input from System.in, in lines without blanks at their end. It writes the result to System.out, in lines of up to
  {OUTPUT_CHARS} characters. A longer line is cut into several. What was found calls these two IN and OUT.
- args holds the test's argument, cut at its blanks. It is empty when there is none.
- The return code is the number of System.exit, from 0 to 255. Without it, it is 0, or 1 after an exception that nothing caught.
- What it writes to System.err is not compared. You see its first lines when a shown test fails.
- A signal ends it after 30 seconds of processor time, and after 2 minutes in any case. So end every thread. No one answers a question
  that it asks. Its heap has 128 MB.
- It is compiled and run with Java 8. There is no var, no text block, no record, no switch with ->, and no List.of, Map.of, String.repeat,
  String.strip, String.isBlank or Files.readString.
- The default character set is IBM-1047, an EBCDIC one. System.in, System.out, FileReader and String.getBytes() use it. Compare
  characters, and never count on ASCII in bytes.
- The SDK is IBM's for z/OS, so com.ibm.jzos is there. ZFile opens a data set by its name, as in "//'MY.DATA'", and not by a DD name.
- The environment variable DATA_SETS holds the beginning of a data set name. The program may make data sets of its own under it, and files
  in its working directory. They are deleted after the run. Do not change what is there already. The user of the job may be allowed to
  write nowhere else.
- It is one source file without a package statement. One class is public, and the line that declares it begins in column 1, as in
  "public class CountWords {{". Its name has at most 60 letters, digits and underscores. Only the classes of the SDK can be imported.
- A line has at most {RECORD_CHARS} characters, without tabs.""",
    beside="- It runs in z/OS UNIX, where it does not find the other files. So let it start none of them.",
    use="Store the source in a file with the name of its public class and the ending .java.",
    wrote="It wrote to System.err",
    copies=(
        "// Java",
        "import java.util.Scanner;",
        "",
        "public class CopyInput {",
        "    public static void main(String[] args) {",
        "        // Code pages have these characters in different places.",
        '        if (!"[]^|!".equals("\\u005B\\u005D\\u005E\\u007C\\u0021")) {',
        "            System.exit(8);",
        "        }",
        "        Scanner in = new Scanner(System.in);",
        "        while (in.hasNextLine()) {",
        "            System.out.println(in.nextLine());",
        "        }",
        "    }",
        "}",
    ))
