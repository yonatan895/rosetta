"""Java as a language of the coding loop (ADR-0028): what its record says beyond the contract that tests/test_coding_loop.py puts to every
language. Its steps give texts to a shell, and here they really run in one, with a stand-in for the SDK. The compiler's messages are those of an
OpenJDK 8."""

import re
import stat
import subprocess
import time
import types
from dataclasses import replace
from pathlib import Path

import pytest

from rosetta.coding_loop.languages import java, language
from rosetta.coding_loop.marks import DataSetMarks
from rosetta.coding_loop.runs import Trial
from rosetta.coding_loop.store import End, Why
from rosetta.coding_loop.texts import evidence, told_end, told_try
from rosetta.zos_jobs.form import CODE_PAGES
from rosetta.zos_jobs.templates import TemplateError
from tests.fake_zosmf import ebcdic
from tests.test_coding_loop import (  # noqa: F401  (fixture)
    MAKERS,
    OTHERS,
    PROGRAMS,
    UNIX_PATHS,
    World,
    once,
    parsed,
    zos,
)

RUN = "J1AAAAAA"
# The stand-in for a compiler finds a fault in a program whose second line says so. Of any other it takes the shell command from there.
COMPILER = """\
#!/bin/sh
for source; do :; done
echo "$(ulimit -t) $(ulimit -c) $*" >>"$0.asked"
grep -q '^// fault' "$source" && { printf '%s\\n' "$source:3: error: cannot find symbol" "$(sed -n 3p "$source")" '^' '  symbol:   class [Var]' '1 error'; exit 1; }
sed -n 's,^// run ,,p' "$source" >"${source%.java}.class"
"""
VM = """\
#!/bin/sh
echo "$*" >>"$0.asked"
while :; do case $1 in
  -version) echo 'java version "1.8.0"' >&2; exit $(cat "$0.fails" 2>/dev/null || echo 0);;
  -*) shift;;
  *) break;;
esac; done
program=./$1.class; shift
. "$program"
"""


def _read(path):
    try:
        return path.read_bytes()
    except OSError:  # it has ended
        return b""


def adds(command, first="// run "):
    return ("// Java", f"{first}{command}", "public class Adds {", "}")


class Unix:
    """z/OS UNIX for the steps of one job: what the exec of both does with the text of its DD SH, and nothing of its code pages. The shell counts
    24 pauses until it ends a program."""

    def __init__(self, path):
        self.directory, self.sdk, self.pause = path / "directory", path / "sdk", 0.5
        for name, text in {"java": VM, "javac": COMPILER}.items():
            (self.sdk / "bin" / name).parent.mkdir(parents=True, exist_ok=True)
            (self.sdk / "bin" / name).write_text(text)
            (self.sdk / "bin" / name).chmod(0o755)
        self.directory.mkdir()

    def step(self, jcl, name, lines, argument=""):
        text = "\n".join(next(dds["SH"].lines for step, _, dds, _ in parsed(jcl) if step == name)) + "\n"
        for path, here in ((UNIX_PATHS["java_directory"], self.directory), (UNIX_PATHS["java_sdk"], self.sdk)):
            assert path in text
            text = text.replace(path, str(here))
        assert name != "GO" or "test $N -lt 24; do sleep 5;" in text
        ran = subprocess.run(["sh", "-c", text.replace("sleep 5;", f"sleep {self.pause};")], input="".join(f"{line}\n" for line in lines), text=True,
                             capture_output=True, check=False, env={"PATH": "/bin:/usr/bin", "A": argument}, timeout=40)
        return ran.returncode, ran.stdout.splitlines(), ran.stderr.splitlines()

    def ends(self, words=None):
        """Whether every process that was started with these words, or with this directory, ends soon."""
        until, words = time.monotonic() + 5, words or str(self.directory)
        while any(words.encode() in _read(one) for one in Path("/proc").glob("[0-9]*/cmdline")):
            if time.monotonic() > until:
                return False
            time.sleep(0.05)
        return True

    def left(self):
        return sorted(path.name for path in self.directory.iterdir())


@pytest.fixture
def unix(tmp_path):
    return Unix(tmp_path)


@pytest.fixture
def job(tmp_path, zos):  # noqa: F811
    runs = World(tmp_path / "w", zos, language="java").runs()

    def job(program, argument=""):
        return runs.jcl(RUN, "0" * 16, Trial(language("java"), program, language("java").start(program), argument=argument))
    return job


LONG = "x" * 133
ARGUMENT = 'a  * $x "c"'


@pytest.mark.parametrize("command, code, out, said", [
    ("cat; echo '[]^|!' >&2", 0, ["1", "", " 2 [x]"], ["[]^|!"]),
    ("printf '%s\\n' \"$@\"; exit 200", 200, ["a", "*", "$x", '"c"'], []),
    ("echo $DATA_SETS; umask; ls; echo 1 >file; mkdir sub; exit 4", 4, [f"DEMO.WORK.{RUN}", "0077", "Adds.class", "Adds.java", "err", "out", "said"], []),
    (f"echo {LONG}{LONG}yz; echo; echo {LONG}{LONG}yz >&2", 0, [LONG, LONG, "yz", ""], [LONG, LONG, "yz"]),
    ("yes | head -n 3000; yes | head -n 3000 >&2", 0, ["y"] * 2001, ["y"] * 99),
    ("ulimit -t; ulimit -f; ulimit -c", 0, ["30", "4096", "0"], []),
], ids=["input and output", "argument", "place", "long lines", "too many lines", "limits"])
def test_a_run_gives_what_the_program_wrote_and_its_exit_status_and_leaves_nothing(unix, job, command, code, out, said):
    jcl = job(adds(command), ARGUMENT)
    assert unix.step(jcl, "JAVAC", adds(command)) == (0, [], ['java version "1.8.0"'])
    assert unix.left() == [f"rosetta.{RUN}"] and stat.S_IMODE((unix.directory / f"rosetta.{RUN}").stat().st_mode) == 0o700
    assert unix.step(jcl, "GO", ["1", "", " 2 [x]"], ARGUMENT) == (code, out, said)
    assert unix.left() == [] and unix.ends()


def test_a_program_that_waits_for_ever_is_ended_and_keeps_what_it_wrote(unix, job):
    """The limit of processor time does not end it: a pool of threads that is not shut down is enough."""
    own, unix.pause = f"88.{time.monotonic_ns()}", 0.04
    program = adds(f"echo before; exec sleep {own}")
    unix.step(job(program), "JAVAC", program)
    assert unix.step(job(program), "GO", []) == (137, ["before"], ["Exit status 137, as after the signal KILL."])
    assert unix.left() == [] and unix.ends(own)


@pytest.mark.parametrize("wrong", [{"ID": ""}, {"ID": "J1AAAAA/"}, {"START": "A;id"}, {"JAVA_SDK": "/u/$HOME"}, {"JAVA_SDK": "/" + "x" * 60},
                                   {"JAVA_DIRECTORY": "/u/a b"}, {"JAVA_DIRECTORY": ""}], ids=lambda wrong: "=".join(*wrong.items()))
def test_no_value_can_change_what_the_shell_is_told_to_do_or_to_delete(wrong):
    template = DataSetMarks().frame.around(language("java"))
    good = {"ID": RUN, "NONCE": "0" * 16, "SYSNAME": "SYSA", "WORK": "DEMO.WORK", "VOL": "WORK01", "PGM": "IRXJCL", "PARM": "JAVA", "START": "Adds",
            **{name.upper(): path for name, path in UNIX_PATHS.items()}}
    assert f"cd $D && rm -rf rosetta.{RUN} && mkdir rosetta.{RUN} &&" in template.render(good)
    with pytest.raises(TemplateError, match=f"the value of @{next(iter(wrong))}@ is missing or not in its form"):
        template.render(good | wrong)


def test_the_compiler_and_the_program_get_the_code_page_and_leave_no_dump(unix, job):
    """Of an SDK whose defaults differ too: nothing here counts on them."""
    jcl = job(adds("cat"))
    unix.step(jcl, "JAVAC", adds("cat"))
    unix.step(jcl, "GO", ["1"], "a")
    probed, ran = (unix.sdk / "bin" / "java.asked").read_text().splitlines()
    compiled = (unix.sdk / "bin" / "javac.asked").read_text().split()
    vm = ["-Xmx128m", "-Xdump:none", "-Xshareclasses:none"]
    assert probed.split() == [*vm, "-version"]
    assert compiled == ["60", "0", *(f"-J{option}" for option in vm), "-J-Dfile.encoding=IBM-1047", "-encoding", "IBM-1047", "-proc:none", "Adds.java"]
    assert ran.split() == [*vm, *(f"-D{name}.encoding=IBM-1047" for name in ("file", "stdout", "stderr")), "-Djava.io.tmpdir=.", "Adds", "a"]


@pytest.mark.parametrize("breaks, told", [
    (lambda unix: unix.directory.rmdir(), "ROSETTA DIRECTORY"), (lambda unix: unix.directory.chmod(0o500), "ROSETTA DIRECTORY"),
    (lambda unix: (unix.sdk / "bin" / "java").unlink(), "ROSETTA SDK"), (lambda unix: (unix.sdk / "bin" / "javac").unlink(), "ROSETTA SDK"),
    (lambda unix: (unix.sdk / "bin" / "java.fails").write_text("1"), "ROSETTA SDK"),
], ids=["no directory", "a directory of another user", "no SDK", "no compiler", "no heap"])
def test_what_the_system_lacks_is_told_apart_from_a_fault_of_the_program(unix, job, breaks, told):
    breaks(unix)
    code, out, said = unix.step(job(adds("cat")), "JAVAC", adds("cat"))
    unix.directory.exists() and unix.directory.chmod(0o700)
    assert (code, out) == (8, [told]) and said  # the system's own words are for the job's log
    assert not unix.directory.exists() or unix.left() == []
    lacks = language("java").lacks(types.SimpleNamespace(data_set=lambda kind: out if kind == "LISTING" else ()))
    assert {"ROSETTA DIRECTORY": "`java_directory`", "ROSETTA SDK": "`java_sdk`"}[told] in lacks


def test_only_what_earlier_runs_left_behind_is_removed(unix, job):
    """A job that was cancelled leaves its directory. The next one after a day removes it, and nothing with another name."""
    for name, days in {"rosetta.J2BBBBBB": 3, "rosetta.J2CCCCCC": 0, "rosetta.notes": 9, "J2BBBBBB": 9, RUN: 9, f"rosetta.{RUN}": 0}.items():
        (unix.directory / name / "sub").mkdir(parents=True)
        subprocess.run(["touch", "-d", f"{days} days ago", unix.directory / name], check=True)
    program = adds("ls")
    assert unix.step(job(program), "JAVAC", program)[:2] == (0, [])
    stays = ["J1AAAAAA", "J2BBBBBB", "rosetta.J2CCCCCC", "rosetta.notes"]
    assert unix.left() == sorted([*stays, f"rosetta.{RUN}"])
    assert unix.step(job(program), "GO", []) == (0, ["Adds.class", "Adds.java", "err", "out", "said"], [])
    assert unix.left() == stays


@pytest.mark.parametrize("page", sorted(CODE_PAGES))
def test_the_exec_puts_every_character_where_the_shell_and_java_have_it(page):
    """It cannot run here. Its own text must mean the same in each code page, and its table must lead from there to IBM-1047 and back."""
    lines = java.LANGUAGE.steps.split("\n")
    text = lines[lines.index("//SYSUT1   DD *") + 1:lines.index("/*")]
    here, there = (next(line.partition(" = ")[2] for line in text if line.startswith(name)) for name in ("HERE", "UNIX"))
    table = dict(zip(ebcdic(here.strip("'"), page), bytes.fromhex(re.fullmatch("'(.*)'X", there)[1]), strict=True))
    for character in map(chr, range(32, 127)):
        assert bytes([table.get(*ebcdic(character, page), *ebcdic(character, page))]) == ebcdic(character)
    assert len(set(table.values())) == len(table)
    own = "".join(line for line in text if not line.startswith("HERE"))
    assert ebcdic(own, page) == ebcdic(own)


PROGRAM = ("public class Totals {", "    int first = names[0];", "    var total = 0;", "}")
SYMBOL = ("Totals.java:3: error: cannot find symbol", PROGRAM[2], "    ^", "  symbol:   class var", "  location: class Totals")
TYPES = ("Totals.java:2: error: incompatible types: String cannot be converted to int", PROGRAM[1], "                     ^")


@pytest.mark.parametrize("listing, told", [
    ((*SYMBOL, *TYPES, "2 errors"),
     ["Line 3: cannot find symbol, symbol: class var, location: class Totals", "Line 2: incompatible types: String cannot be converted to int"]),
    ((*TYPES, "Totals.java:2: error: ';' expected", PROGRAM[1], "      ^", "Note: Totals.java uses unchecked or unsafe operations.",
      "Note: Recompile with -Xlint:unchecked for details.", "2 errors"), ["Line 2: incompatible types: String cannot be converted to int"]),
    (("Totals.java:1: warning: [dep-ann] deprecated item", PROGRAM[0], "^", *TYPES, "1 error", "1 warning"),
     ["Line 2: incompatible types: String cannot be converted to int"]),
    ((TYPES[0], *(f"    method {n} is not applicable" for n in range(9)), "1 error"),
     ["Line 2: incompatible types: String cannot be converted to int, " + ", ".join(f"method {n} is not applicable" for n in range(4))]),
    ([f"Totals.java:{n}: error: ';' expected" for n in range(1, 14)],
     [*(f"Line {n}: ';' expected" for n in range(1, 11)), "Not shown: errors in 3 more lines."]),
    (("The system is out of resources.", "java.lang.OutOfMemoryError: Java heap space"), []), (("ROSETTA SDK",), []), ((), []),
], ids=["two errors", "what follows on the same line", "a warning", "many details", "many errors", "no error of the program", "no SDK", "nothing"])
def test_the_compilers_errors_are_told_with_the_programs_own_lines(listing, told):
    left = types.SimpleNamespace(program=PROGRAM, data_set=lambda kind: listing if kind == "LISTING" else ())
    assert language("java").refused(left) == told


@pytest.mark.parametrize("line, start, words", [
    ("public class CountWords {", "CountWords", None), ("public final class A_1<T>", "A_1", None), (f"public class {'x' * 60}", "x" * 60, None),
    (f"public class {'x' * 61} {{", "", "No line begins in column 1"), ("  public class Count {", "", "No line begins"), ("class Count {", "", "No line begins"),
    ("public class Pre$fix {", "", "No line begins"), ("public class \N{LATIN SMALL LETTER E WITH ACUTE}t {", "", "No line begins"),
])
def test_the_class_that_is_started_names_the_file(line, start, words):
    spoken, program = language("java"), ("// public class Another {", line, "}")
    assert spoken.start(program) == start
    assert (spoken.fault(program) is None) if words is None else words in spoken.fault(program)


def test_a_package_is_told_before_a_job_is_spent_on_it():
    fault = language("java").fault
    assert fault(("// package a.b;", " package a.b;", "public class A {")) == "The program was not run. Line 2: leave out the package statement."


def test_the_program_runs_without_a_limit_of_its_steps_region_and_others_with_the_one_they_had(tmp_path, zos, job):  # noqa: F811
    """The shell's processes get the limits of the step that starts them."""
    steps = {name: operands for name, operands, _, _ in parsed(job(adds("cat"), "a b"))}
    assert "PGM=IRXJCL,REGION=0M,TIME=(1,0),PARM='JAVA'," in steps["JAVAC"] and steps["GO"].startswith("PGM=IRXJCL,REGION=0M,TIME=(0,30),")
    assert steps["GO"].endswith("PARM='JAVA a b'")
    other = World(tmp_path / "r", zos, language="hlasm").runs().jcl(RUN, "0" * 16, Trial(language("hlasm"), (), ""))
    assert "//GO       EXEC PGM=PROGRAM,REGION=64M,TIME=(0,30)," in other


@pytest.fixture(params=["data_sets", "spool"])
def world(request, tmp_path, zos, unix, monkeypatch):  # noqa: F811
    """The whole loop, with the shell in the place of what the contract's stand-in says of Java."""
    def compiled(source, name):
        code, out, _ = unix.step(zos.jobs[-1], "JAVAC", source)
        return out, code

    class Shell(dict):
        def __missing__(self, name):
            def ran(step):
                code, out, said = unix.step(step.jcl, "GO", step.data[f"{step.path}.IN"][1], step.argument)
                step.out(*out)
                step.said(*said)
                return code
            return ran
    monkeypatch.setitem(MAKERS, "JAVAC", ("IN", "", compiled))
    monkeypatch.setattr("tests.test_coding_loop.PROGRAMS", Shell(PROGRAMS))
    return World(tmp_path / "w", zos, request.param, language="java")


def answer(*lines):
    return "\n".join(["```java", *lines, "```"])


SUM = "s=0; while read n; do s=$((s + ${n:-0})); done; echo $s"


def test_a_program_is_corrected_from_the_compilers_and_its_own_words_until_it_passes(world, zos, unix):  # noqa: F811
    done, model = world.play(answer(*adds("fault", "// ")), answer(*adds("echo 5; printf '\\tat Adds.main\\n' >&2; exit 1")), answer(*adds(SUM)))
    assert (done.end, done.best, done.jobs) == (End.PASSES, 3, 4) and once(zos) and set(zos.data) == {OTHERS} and unix.left() == []
    got = "none of 0, 4, 8, 12, 16 and 20" if world.route == "data_sets" else "1"
    assert [version.finding for version in done.versions] == [
        "Test A: the system refused the program, so it did not run to its end.\nThe system said:\n  Line 3: cannot find symbol, symbol: class [Var]",
        f"Test A: the return code is {got}, and 0 was agreed.\nIt wrote to System.err:\n  \tat Adds.main", ""]
    assert "```java\n// Java\n" in model.prompts[1].user and language("java").how in model.prompts[0].system


@pytest.mark.parametrize("first, words", [
    ("ROSETTA ACCESS", "The user of these jobs has no access to z/OS UNIX, and Java needs it"),
    ("ROSETTA DIRECTORY", "The user of these jobs cannot make a directory in the one that `java_directory` names"),
    ("ROSETTA SDK", "Java does not start from the path that `java_sdk` names, or no compiler is there")])
def test_what_the_system_lacks_ends_the_task_and_counts_against_no_version(world, zos, monkeypatch, first, words):  # noqa: F811
    monkeypatch.setitem(MAKERS, "JAVAC", ("IN", "", lambda source, name: ([first], 8)))
    done, model = world.play(answer(*adds("cat")))
    run = done.runs[0]
    assert (done.end, done.why, len(done.runs), len(model.prompts), done.versions[0].finding) == (End.STOPPED, Why.NOT_STARTED, 1, 1, None)
    assert told_end(done) == f"Stopped: the job {run.id}, {run.number}, ended before the program started. {words}. No version was tested to a finding."
    assert told_try(run, run.evidence, "SYSA", ()) == f"its job {run.id}, {run.number}, ended before its program started. {words}"
    assert evidence(done, done.versions[0])[0].startswith("A: no result (")
    assert told_end(replace(done, runs=(replace(run, evidence=replace(run.evidence, said=())),))).endswith("may say why. No version was tested to a finding.")
