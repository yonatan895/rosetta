# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The engine: one Java process with Ghidra in it for one program (images/decompiler/engine/src/engine/Engine.java).

It is started ahead of a program, because starting takes seconds, and it never sees a second one: two programs share no
process, no storage and no file. Its caller ends it with all that it started and removes its folder. Nothing of a
program reaches a command line, a file name, the environment or a log."""

from __future__ import annotations

import contextlib
import json
import os
import re
import resource
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

LINE_MAX: Final = 64 << 20  # one line of its answer
FILE_MAX: Final = 512 << 20  # one file of its folder
FILES_MAX: Final = 512
PAGE: Final = os.sysconf("SC_PAGE_SIZE")
MADE = re.compile(r"languages/(?:s390x_(?:gen|rest|fields_.)\.sinc|s390x\.(?:functions|ldefs)|.*\.[cp]spec)")  # what the add-on's generators write
NOISE = re.compile(r"\s+at |Loading user preferences|Initializing |Random Number|Trust manager|Unrecoverable error|ghidra\.sleigh\.grammar\.Bailout")  # not what the compiler found
MARK = re.compile(r"/\* ?CHECK: (.{1,2000}?) ?\*/", re.DOTALL)
CODES: Final = {"not_c": 422, "damaged": 422, "too_large": 413, "timeout": 504, "busy": 503, "not_found": 404}
STATES: Final = ("agrees", "partly", "differs", "not_checked")
GAPS: Final = ("time", "broken_off", "overlay", "section", "text", "relocation", "marks")  # what can be missing of a program (docs/decompiler.md)


def _code(said: object) -> str:
    return str(said) if said in CODES else "damaged"


@dataclass(frozen=True)
class Home:
    """Where the engine lies, which add-on data it takes and what it may use."""

    root: Path
    module: Path  # the folder s390x of the add-on: its texts and the compiled instructions
    settings: Path
    heap_mb: int = 1000
    decompiler_mb: int = 1200  # of the decompiler proper, a program of its own beside Java
    threads: int = 2
    mode: str = "service"

    def java(self, *arguments: object, scratch: Path) -> list[str]:
        r = self.root
        return [str(r / "jre/bin/java"), f"-Xmx{self.heap_mb}m", "-Xss4m", "-XX:MaxMetaspaceSize=256m", "-XX:ReservedCodeCacheSize=128m", "-XX:MaxDirectMemorySize=64m",
                "-XX:+UseSerialGC", "-XX:-UsePerfData", "-XX:+ExitOnOutOfMemoryError", "-XX:+DisplayVMOutputToStderr", "-Xlog:disable", "-Djava.awt.headless=true", "-Duser.language=en", "-Duser.country=US", "-Dfile.encoding=UTF-8", "-Dlog4j2.level=OFF",
                f"-Djava.io.tmpdir={scratch}/tmp", f"-Dapplication.tempdir={scratch}/tmp", f"-Dapplication.cachedir={scratch}/cache", f"-Dapplication.settingsdir={scratch}/settings", f"-Duser.home={scratch}",
                f"-Dghidra.external.modules={self.module}", "-cp", (r / "classpath").read_text().replace("\n", ":").strip(":"), *map(str, arguments)]

    def command(self, scratch: Path, warm: bool) -> list[str]:
        r = self.root
        return self.java("engine.Engine", scratch, self.settings, r / "ghidra", self.threads, self.mode, *([r / "own/warm.bin"] if warm else []), scratch=scratch)

    def lay(self, files: dict[str, str]) -> str:
        """Lays the add-on's data with these texts in place of its own into `module`, runs the add-on's generators and
        compiles the instructions. A text that a generator writes stands over what it wrote. What went wrong, else empty."""
        source, data = self.root / "addon/source", self.module / "data"
        self.module.mkdir(parents=True)
        for name in ("data", "tools"):
            shutil.copytree(source / name, self.module / name)
        shutil.copy(source / "Module.manifest", self.module)

        def put(made: bool) -> None:
            for name, text in files.items():
                if bool(MADE.fullmatch(name)) is made:
                    (data / name).parent.mkdir(exist_ok=True)
                    (data / name).write_text(text)
        put(False)
        with tempfile.TemporaryDirectory(dir=self.module.parent) as d:
            scratch, env = Path(d), {"LC_ALL": "C.UTF-8"}
            for name in ("tmp", "cache", "settings"):
                (scratch / name).mkdir()
            for tool, to in (("gen_core", data / "languages/s390x_gen.sinc"), ("gen_rest", data / "languages"), ("gen_specs", data / "languages"), ("", Path())):
                if tool:
                    step = [sys.executable, "-s", "-E", "-B", str(self.module / f"tools/{tool}.py"), str(to)]
                else:
                    put(True)
                    step = self.java("engine.Build", self.root / "ghidra", data / "languages", scratch=scratch)
                run = subprocess.run(step, check=False, capture_output=True, text=True, errors="replace", timeout=600, env=env, cwd=scratch)
                if run.returncode:
                    said = [x for x in (run.stdout + run.stderr).replace(str(self.module), "").splitlines() if x.strip() and not NOISE.match(x)]
                    return "\n".join(said[-40:]) or f"{tool or 'the compiler'} ended with {run.returncode}"
        shutil.rmtree(self.module / "tools")
        return ""


@dataclass
class Result:
    """What is known of one program so far."""

    key: str = ""
    size: int = 0
    phase: str = "waiting"
    began: float = field(default_factory=time.monotonic)
    code: str = ""  # why there is no list of functions
    over: bool = False
    sections: list[tuple[str, int, int]] = field(default_factory=list)
    functions: list[tuple[str, int, list[tuple[int, int]]]] = field(default_factory=list)  # name, place, extent
    texts: dict[int, str | None] = field(default_factory=dict)  # None: the decompiler gave none
    missing: dict[int, str] = field(default_factory=dict)  # the code of a function without a text
    verdicts: dict[int, dict[str, Any]] = field(default_factory=dict)
    compiled: str = ""
    base: int = 0  # the address that the program was laid at: names and marks in a text hold addresses, all else counts from here
    gaps: list[str] = field(default_factory=list)  # of GAPS
    early: bool = False  # the engine ended without a word
    bytes: int = 0
    waiting: int = 0  # requests that wait for it
    left: bool = False  # ended for another program, before it had gone through all functions

    @property
    def lost(self) -> str:
        """The code for a function that the list does not have, though the program may; empty when the list is whole."""
        return "timeout" if "time" in self.gaps else "damaged" if set(self.gaps) - {"marks"} else ""

    def heard(self, e: dict[str, Any]) -> bool:
        """Takes one event of the engine; True ends the run."""
        kind = e.get("event")
        try:
            if kind == "phase":
                self.phase = {"load": "analysis", "analysis": "text", "text": "check"}.get(str(e["name"]), self.phase)
            elif kind == "functions":
                self.compiled, self.gaps, self.base = str(e["compiled"])[:80], sorted(e["gaps"], key=GAPS.index), int(e["base"])
                self.sections = [(str(n)[:200], int(a), int(s)) for n, a, s in e["sections"]]
                self.functions = [(str(n)[:200], int(a), [(int(x), int(y)) for x, y in body]) for n, a, body in e["list"]]
            elif kind == "text" and 0 <= int(e["i"]) < len(self.functions):
                self.texts[int(e["i"])] = text = None if e["text"] is None else str(e["text"])
                self.bytes += len(text or "")
                if text is None:
                    self.missing[int(e["i"])] = _code(e["code"])
            elif kind == "verdict" and self.texts.get(int(e["i"])) and e["state"] in STATES:
                self.verdicts[int(e["i"])] = {"state": e["state"], "why": str(e["why"])[:200], "line": int(e["line"]), "inputs": int(e["inputs"]), "lines": [int(e["lines"]), int(e["of"])]}
            elif kind == "error":
                self.code = _code(e["code"])
                return True
            elif kind == "end":
                return True
        except (KeyError, TypeError, ValueError):
            self.code = self.code or "damaged"
            return True
        return False

    def marks(self, i: int) -> list[str]:
        """What the add-on says about the text of a function: where it is not sure."""
        return [" ".join(m.split()) for m in MARK.findall(self.texts.get(i) or "")]


class Engine:
    def __init__(self, home: Home, folder: Path, warm: bool = False) -> None:
        self.scratch = Path(tempfile.mkdtemp(prefix="run-", dir=folder))
        for name in ("tmp", "cache", "settings"):
            (self.scratch / name).mkdir()
        self._once, self._ended = threading.Lock(), False
        self.process = subprocess.Popen(home.command(self.scratch, warm), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        env={"LC_ALL": "C.UTF-8", "DECOMPILER_PROGRAM_KB": str(home.decompiler_mb * 1024)}, cwd=self.scratch, start_new_session=True)
        for what, most in ((resource.RLIMIT_CORE, 0), (resource.RLIMIT_FSIZE, FILE_MAX), (resource.RLIMIT_NOFILE, FILES_MAX)):
            with contextlib.suppress(OSError):  # it has ended already: its first event tells that
                resource.prlimit(self.process.pid, what, (most, most))

    def send(self, program: bytes) -> None:
        self._write(struct.pack(">i", len(program)) + program)

    def ask(self, number: int) -> None:
        """This function next, its text and its verdict. The first number after the list may be -1: no wish."""
        self._write(struct.pack(">i", number))

    def _write(self, data: bytes) -> None:
        assert self.process.stdin
        with contextlib.suppress(OSError, ValueError):  # it has ended: the events end too
            self.process.stdin.write(data)
            self.process.stdin.flush()

    def events(self) -> Iterator[dict[str, Any]]:
        """What it says, until it ends. A line that is too long or no object ends it."""
        assert self.process.stdout
        with contextlib.suppress(OSError, ValueError):
            while line := self.process.stdout.readline(LINE_MAX):
                event = json.loads(line)
                if not isinstance(event, dict):
                    return
                yield event

    def used(self) -> int:
        """Bytes in its folder."""
        n = 0
        for where, _, names in os.walk(self.scratch):
            for name in names:
                with contextlib.suppress(OSError):
                    n += os.lstat(os.path.join(where, name)).st_blocks * 512
        return n

    def bound(self, most: int) -> None:
        """Ends the largest decompiler when its processes together hold more than this. Ghidra starts another one and
        goes on without that function; at the limit of the container the system would end everything."""
        held, largest = 0, (0, 0)
        for p in Path("/proc").iterdir():
            if p.name.isdigit():
                with contextlib.suppress(OSError):
                    name, _, rest = (p / "stat").read_text().partition("(")[2].rpartition(")")
                    fields = rest.split()  # 2: its group, 21: pages in storage
                    if int(fields[2]) == self.process.pid:
                        n = int(fields[21]) * PAGE
                        held += n
                        if name.startswith("decompile"):
                            largest = max(largest, (n, int(p.name)))
        if held > most and largest[1]:
            with contextlib.suppress(OSError):
                os.kill(largest[1], signal.SIGKILL)

    def dead(self) -> bool:
        """It has ended. What it started and left behind is ended too, so that the events come to their end."""
        if self.process.poll() is None:
            return False
        self._kill()
        return True

    def fate(self) -> str:
        """The code for an engine that ended without a word. Java ends with 3 when its storage is used up, and the system
        kills what takes more than the container has; anything else is no question of storage."""
        with contextlib.suppress(subprocess.TimeoutExpired):
            return "too_large" if self.process.wait(10) in (3, -signal.SIGKILL) else "damaged"
        return "damaged"

    def _kill(self) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.process.pid, signal.SIGKILL)

    def end(self) -> None:
        """Ends it with all that it started and removes its folder; may be called twice and by two threads."""
        with self._once:
            if self._ended:
                return
            self._ended = True
            self._kill()
            self.process.wait()
            for pipe in (self.process.stdin, self.process.stdout):
                if pipe:
                    with contextlib.suppress(OSError):
                        pipe.close()
            shutil.rmtree(self.scratch, ignore_errors=True)
