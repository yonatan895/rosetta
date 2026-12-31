# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""One run in a process of its own (ADR-0036): reads the three files of a tool, or runs its code. runs.py starts it.

In come a line of JSON and then the files; out goes one JSON object. Everything that is needed is loaded first. Then the process
limits itself and gives up its system calls (syscalls.py), and only then looks at the first byte of a file. It ends with NO_WALLS,
with no byte written and nothing looked at, where the filter cannot be set. The other forms of the answer are those of runs.Outcome.

Standard library and PyYAML, Python 3.9."""

from __future__ import annotations

import os
import sys
from typing import Any, Final, NoReturn

# The folder of this file is the first place that Python looks in; the package's root takes its place until all is loaded.
sys.path[0] = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import importlib
import json
import resource
import traceback
import types

from rosetta.site_tools import contract, syscalls

NO_WALLS: Final = 77
MEMORY_MAX: Final = 192 << 20  # four at one time, and the runner beside them, fit into the 1 GiB of the pod


def load() -> None:
    """All that a tool may use: afterwards no file can be opened."""
    for name in (*contract.MODULES, "_strptime"):
        importlib.import_module(name)
    for codec in contract.CODECS:
        "".encode(codec)


def wall(mode: str) -> None:
    for what, most in ((resource.RLIMIT_AS, MEMORY_MAX), (resource.RLIMIT_CPU, contract.CPU_S[mode]), (resource.RLIMIT_FSIZE, 0),
                       (resource.RLIMIT_CORE, 0), (resource.RLIMIT_NPROC, 0)):
        resource.setrlimit(what, (most, most))
    syscalls.give_up()


class Ended(BaseException):
    """Leaves the tool's code: it asked for reads, or touched one that brought nothing."""


class WrongUse(Exception):
    """The tool asks for something that the contract does not have."""


class Nowhere:
    """What a tool prints goes nowhere: the way out holds the answer."""

    def write(self, text: str) -> int:
        return len(text)

    def flush(self) -> None:
        return


class Answer:
    """One read as the tool sees it (the contract's ok, why, whole and the read's fields)."""

    def __init__(self, reads: Reads, name: str, given: dict[str, Any], its: dict[str, Any]) -> None:
        self._reads, self._name, self._its, self._told = reads, name, its, contract.not_read(name, given, its)
        self._asked_ok = self._asked_whole = False

    @property
    def ok(self) -> bool:
        self._asked_ok = True
        return bool(self._its["ok"])

    @property
    def why(self) -> str:
        return str(self._its["why"])

    @property
    def told(self) -> str:
        return str(self._its.get("told", ""))

    @property
    def whole(self) -> bool:
        self._must_be_ok()
        self._asked_whole = True
        return bool(self._its["whole"])

    def _must_be_ok(self) -> None:
        if not self._its["ok"] and not self._asked_ok:
            self._reads.end(self._told)

    def __getattr__(self, field: str) -> Any:
        read = contract.READS[self._name]
        if field not in read.fields:
            raise WrongUse(f"{self._name} has no field {field[:40]}: it has ok, why, told, whole, {contract.listed(read.fields)}")
        self._must_be_ok()
        if self._its["ok"] and field not in self._its:
            raise WrongUse(f"this {self._name} was recorded before the contract had {field}. Record it again")
        value = self._its.get(field, [] if field == read.content else None)
        if field == read.content and not value and self._its["ok"] and not self._its["whole"] and not self._asked_whole:
            self._reads.end(self._told)
        return value


class Reads:
    """`reads` of the contract. A read that was not made yet ends the run; the next one begins with it."""

    def __init__(self, declared: list[str], made: dict[str, dict[str, Any]], now: str) -> None:
        self._declared, self._made = declared, made
        self._wanted: list[list[Any]] = []
        self._end = ""
        self.now = contract.time_of(now)

    def end(self, why: str) -> NoReturn:
        self._end = self._end or why
        raise Ended

    def several(self, asked: list[tuple[str, dict[str, Any]]]) -> list[Answer]:
        clean: list[tuple[str, dict[str, Any]]] = []
        for one in asked:
            if not isinstance(one, (tuple, list)) or len(one) != 2:
                raise WrongUse("reads.several takes a list of (name, arguments)")
            name, given = one
            if isinstance(given, dict):
                given = {key: list(value) if isinstance(value, tuple) else value for key, value in given.items() if value is not None}
            told = contract.request_problem(name, given)
            if told or name not in self._declared:
                raise WrongUse(told or f"{name} does not stand under reads in tool.yaml. Add it there")
            clean.append((name, given))
        keys = [contract.key_of(name, given) for name, given in clean]
        wanted = {key: [name, given] for key, (name, given) in zip(keys, clean) if key not in self._made}  # noqa: B905  (Python 3.9 hosts)
        if told := contract.too_many([json.loads(key)[0] for key in (*self._made, *wanted)]):
            raise WrongUse(told)
        if wanted:
            self._wanted = list(wanted.values())
            raise Ended
        return [Answer(self, name, given, self._made[key]) for key, (name, given) in zip(keys, clean)]  # noqa: B905  (Python 3.9 hosts)

    def __getattr__(self, name: str) -> Any:
        def read(*unnamed: Any, **given: Any) -> Answer:
            if unnamed:
                first = next(iter((*contract.READS[name].must, *contract.READS[name].one_of)), "") if name in contract.READS else "argument"
                raise WrongUse(f"{name} takes its arguments by name: reads.{name}({first}=...)")
            return self.several([(name, given)])[0]
        return read


def run(code: str, asked: dict[str, Any]) -> dict[str, Any]:
    reads = Reads(asked["reads"], asked["made"], asked["now"])
    problem: dict[str, Any] | None = None
    said: Any = None
    try:
        module = sys.modules["site_tool"] = types.ModuleType("site_tool")  # dataclasses looks it up by its name
        place = module.__dict__
        exec(compile(code, contract.FILES[1], "exec", dont_inherit=True), place)  # noqa: S102 - what this process is for
        said = place["run"](reads, **asked["arguments"])
    except Ended:
        pass
    except BaseException as error:  # noqa: BLE001 - whatever the code does is told to its author, SystemExit too
        lines = [frame.lineno for frame in traceback.extract_tb(error.__traceback__, limit=100) if frame.filename == contract.FILES[1]]
        told = str(error)[:300] if isinstance(error, WrongUse) else f"{type(error).__name__}: {str(error)[:200]}"
        if isinstance(error, LookupError) and "unknown encoding" in told:
            told += f". The contract has {', '.join(contract.CODECS)}"
        problem = {"error": {"line": (lines or [getattr(error, "lineno", 0) or 0])[-1], "text": told}}
    # What the reads say comes first: a tool that catches everything does not get past it.
    if reads._end:
        return {"ended": reads._end}
    if reads._wanted:
        return {"reads": reads._wanted}
    if problem:
        return problem
    if not isinstance(said, str) or not 1 <= len(said) <= contract.TEXT_MAX or not said.strip():
        has = f"a text of {len(said):,} characters" if isinstance(said, str) else f"a {type(said).__name__}"
        return {"error": {"line": 0, "text": f"run returned {has}. It returns a text of 1 to {contract.TEXT_MAX:,} characters"}}
    return {"text": said}


def give(out: dict[str, Any]) -> NoReturn:
    data = memoryview(json.dumps(out, ensure_ascii=False).encode("utf-8", "replace"))
    while data:
        data = data[os.write(1, data):]
    os._exit(0)


def main() -> None:
    asked = json.loads(sys.stdin.buffer.readline())
    data = sys.stdin.buffer.read()
    os.close(0)
    sys.stdout = sys.stderr = Nowhere()
    mode = asked["mode"]
    load()
    if mode == "read":
        sys.path.append(asked["yaml"])
        import yaml  # noqa: F401
    sys.path[:] = []  # nothing more is loaded
    try:
        wall(mode)
    except (syscalls.NoFilter, OSError, ValueError):
        os._exit(NO_WALLS)
    os.write(1, b" ")  # from here on whatever happens is the tool's own doing
    if mode == "probe":
        give({"text": "the walls hold"})
    if mode == "read":
        files, at = [], 0
        for size in asked["sizes"]:
            files.append(data[at:at + size])
            at += size
        give(contract.read_files(files, asked["folder"]))
    give(run(contract.text_of(data), asked))


if __name__ == "__main__":
    main()
