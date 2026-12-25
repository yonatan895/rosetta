"""The python3 of the shell suites (tests/helpers_airgap_python.py) answers as the start that it replaces."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests.helpers_airgap import system_path
from tests.helpers_airgap_python import python_directory

REAL = shutil.which("python3", path="/usr/bin:/bin") or shutil.which("python3")
# Whether the program itself runs in the process that was started: the interpreter's own word for its pid
# is the kernel's, or it is the served one's.
REAL_START = "import os; print(os.readlink('/proc/self') == str(os.getpid()))"


def served(test):
    """Collected only where the served python3 can be made, and always on GitHub, so that a missing compiler fails there."""
    return test if shutil.which("cc") or os.environ.get("GITHUB_ACTIONS") == "true" else None


def _start(python: str, *args: str, cwd: Path, **more):
    env = {"PATH": system_path(), "HOME": str(cwd), "WORD": "w=1 é"}
    return subprocess.run([python, *args], cwd=cwd, env=env, capture_output=True, check=False, **more)


def _python() -> str:
    directory = python_directory()
    assert directory is not None
    return f"{directory}/python3"


ALL_IT_SEES = """\
import beside, json, os, sys
os.umask(os.umask(0))
print(json.dumps([sys.argv, __file__, __name__, os.getcwd(), sorted(os.environ.items()), beside.WORD, sys.path[0], os.umask(0)]))
print(sys.stdin.buffer.read(), os.read(int(sys.argv[1]), 9), ascii(os.environ["WORD"]))
left_open = open("written", "a")
left_open.write("x")
"""


@served
@pytest.mark.parametrize("args", [
    pytest.param(["program.py", "OPEN", "a b", "", "é"], id="everything-it-sees"),
    pytest.param(["-I", "-c", "import sys; print('out'); sys.exit('no: é')"], id="text-exit"),
    pytest.param(["-I", "-B", "-c", "import os; os._exit(7)"], id="bare-exit"),
    pytest.param(["fails.py"], id="traceback"),
])
def test_a_served_start_answers_as_the_real_one(tmp_path: Path, args: list[str]) -> None:
    (tmp_path / "program.py").write_text(ALL_IT_SEES)
    (tmp_path / "beside.py").write_text("WORD = 'here'\n")
    (tmp_path / "fails.py").write_text("def deep():\n    raise ValueError('é')\n\n\ndeep()\n")
    (tmp_path / "open").write_bytes(b"open file")
    written = tmp_path / "written"

    def answer(python: str):
        written.unlink(missing_ok=True)
        with (tmp_path / "open").open("rb") as also:
            words = [str(also.fileno()) if arg == "OPEN" else arg for arg in args]
            done = _start(python, *words, cwd=tmp_path, input=b"in\xff", pass_fds=(also.fileno(),), umask=0o027)
        return done.returncode, done.stdout, done.stderr, written.exists() and (written.read_text(), oct(written.stat().st_mode))

    answer(_python())  # its first start, which is the real interpreter's
    assert answer(_python()) == answer(REAL)


@served
def test_the_first_start_of_a_program_is_the_real_interpreters_and_the_next_is_served(tmp_path: Path) -> None:
    said = [_start(_python(), "-I", "-c", REAL_START, first, cwd=tmp_path).stdout for first in ("a", "a", "b", "b")]
    assert said == [b"True\n", b"False\n", b"True\n", b"False\n"]


@served
def test_two_trees_with_one_module_changed_answer_each_for_itself(tmp_path: Path) -> None:
    trees = [tmp_path / name for name in ("one", "two")]
    for tree in trees:
        tree.mkdir()
        (tree / "program.py").write_text("import sys\nsys.path.append(sys.argv[1])\nimport rules\nprint(rules.WORD)\n")
        (tree / "rules.py").write_text(f"WORD = {tree.name!r}\n")
    for _ in range(2):
        for tree in trees:
            assert _start(_python(), "-I", "-B", "program.py", str(tree), cwd=tree).stdout.decode() == f"{tree.name}\n"
    # And the module that a test edits between two starts is the one that runs.
    (trees[0] / "rules.py").write_text("WORD = 'new'\n")
    assert _start(_python(), "-I", "-B", "program.py", str(trees[0]), cwd=trees[0]).stdout == b"new\n"


@served
def test_a_planted_module_runs_as_it_would_at_a_site(tmp_path: Path) -> None:
    (tmp_path / "program.py").write_text("import json\nprint(getattr(json, 'PLANTED', 'library'))\n")
    seen = {options: [_start(_python(), *options, "program.py", cwd=tmp_path).stdout for _ in range(2)] for options in ((), ("-I",))}
    assert seen == {(): [b"library\n"] * 2, ("-I",): [b"library\n"] * 2}
    (tmp_path / "json.py").write_text("PLANTED = 'planted'\n")
    seen = {options: [_start(_python(), *options, "program.py", cwd=tmp_path).stdout for _ in range(2)] for options in ((), ("-I",))}
    assert seen == {(): [b"planted\n"] * 2, ("-I",): [b"library\n"] * 2}


@served
def test_a_stop_of_the_started_python3_ends_the_program(tmp_path: Path) -> None:
    code = "import os, time; open('pid', 'w').write(os.readlink('/proc/self')); os.replace('pid', 'running'); time.sleep(60)"
    _start(_python(), "-I", "-c", code.replace("60", "0"), cwd=tmp_path)
    _start(_python(), "-I", "-c", code.replace("60", "0"), cwd=tmp_path)
    (tmp_path / "running").unlink()
    first = subprocess.Popen([_python(), "-I", "-c", code], cwd=tmp_path)  # the real interpreter's, for this code
    second = None
    try:
        while not (tmp_path / "running").exists():
            time.sleep(.005)
        assert (tmp_path / "running").read_text() == str(first.pid)
        (tmp_path / "running").unlink()
        second = subprocess.Popen([_python(), "-I", "-c", code], cwd=tmp_path)
        while not (tmp_path / "running").exists():
            time.sleep(.005)
        program = int((tmp_path / "running").read_text())
        assert program != second.pid
        second.send_signal(signal.SIGTERM)
        assert second.wait(timeout=10) == -signal.SIGTERM
        ends = time.monotonic() + 10
        while Path(f"/proc/{program}").exists():
            assert time.monotonic() < ends, "the program outlived the python3 that was started"
            time.sleep(.005)
    finally:
        for process in (first, second):
            if process is not None:
                process.kill()
                process.wait(timeout=10)
