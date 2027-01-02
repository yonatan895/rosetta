# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Starts a process for each look at a site's tool and each run of its code (child.py), and judges a tool by its cases.

The files are bytes here: nothing in this process parses, imports or runs them. What a process of a tool says is not trusted
either. It has one of these forms, or it is Stopped:

    {"text": the tool's text}       {"ended": why the contract ended it}
    {"reads": [[name, arguments]]}  it needs these; run it again with them
    {"error": {"line", "text"}}     its code failed there

Standard library, Python 3.9: `site_tools.py check` on the bastion runs the same as the pod."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import platform
import re
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from rosetta.site_tools import contract
from rosetta.site_tools.contract import Problem

CHILD: Final = Path(__file__).with_name("child.py")
NO_WALLS: Final = 77  # child.NO_WALLS; importing that file would load and limit this process
SECONDS: Final[Mapping[str, float]] = {"run": 10.0, "read": 30.0, "probe": 10.0}  # by the clock; contract.CPU_S has those of the processor
JUDGE_S = 120.0  # by the clock, for all cases of a tool together
HALVES_MAX: Final = 3  # different texts with half of a read of one kind on the page
NO_TEXT: Final = "It gives no text: its run had to be stopped."  # on the page, however it came to that
ROOM: Final[Mapping[str, int]] = {"run": 1 << 19, "read": 1 << 25, "probe": 1 << 10}
NO_WALLS_TOLD: Final = "the filter of system calls cannot be set on this machine, so no code of a site's tool runs here"
NOT_TRIED: Final = "the trial of the filter of system calls did not come to an end: the machine is too busy or lacks memory. It is tried again at each question"
OUTSIDE_TRIES: Final = 3  # of a run while judging that something else than the tool ended
STOPPED: Final[Mapping[str, str]] = {
    "time": "it did not end in time",
    "died": "its process ended without an answer: it used more memory or time than a run has, or gave itself up",
    "too_long": "it wrote more than an answer holds",
    "form": "its process answered in a form that the contract does not have",
    "outside": "its process could not begin, or something else ended it, such as a machine without memory. It is no fault of the tool: call it again",
    "paused": "it is not run for 15 minutes: three of its runs had to be stopped within ten minutes. A corrected version runs at once",
}


class NoWalls(Exception):
    """The code cannot be shut in here. Nothing of it was looked at."""


class Stopped(Exception):
    """The process of a tool brought no answer; `code` is a key of STOPPED."""

    def __init__(self, code: str) -> None:
        super().__init__(STOPPED[code])
        self.code = code


def _process(mode: str, header: Mapping[str, Any], files: Sequence[bytes], seconds: float = 0.0) -> Any:
    """The answer of one process, as JSON. The process gets two pipes and one setting that makes two runs alike, and is gone afterwards."""
    until = time.monotonic() + (seconds or SECONDS[mode])
    try:
        child = subprocess.Popen([sys.executable, "-s", "-S", "-B", "-X", "utf8", str(CHILD)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env={"PYTHONHASHSEED": "0"}, cwd="/", close_fds=True, start_new_session=True)
    except OSError:  # no memory or no process left
        raise Stopped("outside") from None
    assert child.stdin and child.stdout
    out, code = bytearray(), ""
    try:
        with contextlib.suppress(BrokenPipeError):  # it ended early: what it left says why
            child.stdin.write(json.dumps({"mode": mode, **header}, ensure_ascii=False).encode("utf-8", "surrogatepass") + b"\n")
            for data in files:
                child.stdin.write(data)
            child.stdin.close()
        while not code:
            if not select.select([child.stdout], [], [], max(0.0, until - time.monotonic()))[0]:
                code = "time"
                break
            more = os.read(child.stdout.fileno(), 1 << 16)
            if not more:
                break
            out += more
            code = "too_long" if len(out) > ROOM[mode] else ""
    finally:
        ended, cpu, ours = _end(child, 0.0 if code or sys.exc_info()[0] else max(until, time.monotonic() + 0.1))
        with contextlib.suppress(BrokenPipeError):
            child.stdin.close()
        child.stdout.close()
    if ended == NO_WALLS and not out:
        raise NoWalls(NO_WALLS_TOLD)
    # The first byte says that the walls stand and the tool's code comes next: what ends before it is not the tool's doing. Nor is a
    # SIGKILL that is not from here: the tool cannot send one, and the kernel sends it for the processor's time or for want of memory.
    if not out or ended == -signal.SIGKILL and not code and not ours and cpu < contract.CPU_S[mode] - 0.5:
        raise Stopped("outside")
    if code or not out.strip():
        raise Stopped(code or "died")
    try:
        return json.loads(out)
    except (ValueError, RecursionError):
        raise Stopped("form") from None


def _end(child: subprocess.Popen[bytes], until: float) -> tuple[int, float, bool]:
    """Waits for its end, kills it at `until` (0: now) with all that it started: {its code, its seconds of the processor, was it killed here}."""
    ours = False
    while True:
        pid, status, used = os.wait4(child.pid, os.WNOHANG)
        if pid:
            child.returncode = os.waitstatus_to_exitcode(status)
            return child.returncode, used.ru_utime + used.ru_stime, ours
        if not ours and time.monotonic() >= until:
            ours = True
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
        time.sleep(0.001)


def walls() -> str:
    """Why code cannot be shut in here, "" where it can, tried in a process that then tries to get out."""
    if platform.machine() != "x86_64":
        return f"{NO_WALLS_TOLD}: it is for x86-64 alone, and this is {platform.machine()[:20] or 'unknown'}"
    try:
        return "" if _process("probe", {}, ()) == {"text": "the walls hold"} else NO_WALLS_TOLD
    except NoWalls:
        return NO_WALLS_TOLD
    except (Stopped, OSError):
        return NOT_TRIED

def look(files: Sequence[bytes], folder: str = "", seconds: float = 0.0) -> dict[str, Any]:
    """contract.read_files in a process of its own. Raises Stopped or NoWalls."""
    found = importlib.util.find_spec("yaml")
    if found is None or not found.origin:
        raise ModuleNotFoundError("PyYAML")
    if any(len(data) > contract.CASES_BYTES for data in files):  # not even sent; the contract has the words for it
        files = [data[: contract.CASES_BYTES + 1] for data in files]
    told = _process("read", {"sizes": [len(data) for data in files], "folder": folder, "yaml": str(Path(found.origin).parents[1])}, files, seconds)
    assert isinstance(told, dict)
    return told


def _again(act: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """act(), once more after an end that was not the tool's doing: a verdict on a tool must not hang on what else the machine did."""
    for left in reversed(range(OUTSIDE_TRIES)):
        try:
            return act()
        except Stopped as stopped:
            if stopped.code != "outside" or not left:
                raise
            time.sleep(0.5)
    raise AssertionError("unreachable")


def read(files: Sequence[bytes], folder: str = "") -> dict[str, Any]:
    """The same, with an end without an answer as a problem of the files. Raises Stopped where it was not theirs."""
    try:
        return _again(lambda: look(files, folder))
    except Stopped as stopped:
        if stopped.code == "outside":
            raise
        return {"tool": {}, "cases": [], "problems": [["the files", 0, f"they cannot be read: {stopped}. Write them simpler"]]}


def checked(out: Any, declared: Sequence[str], made: Mapping[str, Any]) -> dict[str, Any]:
    """The answer when it has a form of the contract. The code could have written it itself, so its own checks do not count here."""
    try:
        json.dumps(out, ensure_ascii=False).encode()  # half a character would break whoever writes the text on
    except ValueError:
        raise Stopped("form") from None
    if isinstance(out, dict) and len(out) == 1:
        (kind, value), = out.items()
        if kind == "text" and isinstance(value, str) and value.strip() and len(value) <= contract.TEXT_MAX:
            return out
        if kind == "ended" and value and value in [contract.not_read(name, given, its) for key, its in made.items() for name, given in [json.loads(key)]]:
            return out
        if (kind == "error" and isinstance(value, dict) and value.keys() == {"line", "text"} and type(value["line"]) is int and 0 <= value["line"] <= 10**5
                and isinstance(value["text"], str) and len(value["text"]) <= 1000):
            return out
        if kind == "reads" and isinstance(value, list) and value and all(
                isinstance(one, list) and len(one) == 2 and one[0] in declared and not contract.request_problem(*one)
                and contract.key_of(*one) not in made for one in value) and len({contract.key_of(*one) for one in value}) == len(value) and not contract.too_many(
                [json.loads(key)[0] for key in made] + [one[0] for one in value]):
            return out
    raise Stopped("form")


def run(tool_py: bytes, tool: Mapping[str, Any], arguments: Mapping[str, Any], made: Mapping[str, Any], now: str, seconds: float = 0.0) -> dict[str, Any]:
    """One run of a tool with the reads made so far (by contract.key_of). Raises Stopped or NoWalls."""
    out = _process("run", {"arguments": arguments, "made": made, "now": now, "reads": tool["reads"]}, (tool_py,), seconds)
    return checked(out, tool["reads"], made)


def told(outcome: Mapping[str, Any]) -> str:
    """An outcome other than reads, as its author is told it."""
    if "error" in outcome:
        return str(Problem(contract.FILES[1], outcome["error"]["line"], outcome["error"]["text"]))
    return str(outcome.get("text") or f"ended by the contract: {outcome.get('ended')}")


def _case(tool_py: bytes, tool: Mapping[str, Any], case: Mapping[str, Any], until: float) -> dict[str, Any]:
    made: dict[str, Any] = {}
    outcome: dict[str, Any] = {}
    over = f"the {JUDGE_S:g} s for all cases of a tool were over"
    failed = f"not reached: {over} before it" if time.monotonic() >= until else ""
    try:
        while not failed:
            left = until - time.monotonic()
            if left <= 0:
                failed = f"{over} in this case. Shorten what it does"
                break
            outcome = _again(lambda: run(tool_py, tool, case["arguments"], made, case["now"], min(max(0.1, until - time.monotonic()), SECONDS["run"])))
            if "reads" not in outcome:
                break
            for name, given in outcome["reads"]:
                key = contract.key_of(name, given)
                if key not in case["reads"]:
                    failed = f"the tool asks for {name} with {json.dumps(given, ensure_ascii=False)[:300]}, which this case does not hold. Record it, or correct tool.py"
                    break
                made[key] = case["reads"][key]
    except Stopped as stopped:
        if stopped.code == "outside":
            raise
        failed = f"{contract.FILES[1]}: {stopped}. Shorten what it does, or ask for less"
    text = "" if failed else told(outcome)
    if not failed and "error" in outcome:
        failed = text
    for key, is_wrong, word in (("must_hold", False, "does not hold"), ("must_not_hold", True, "holds")):
        for one in () if failed else case[key]:
            if (one in text) is is_wrong:
                failed = f"the text {word} {one[:100]!r}. It is: {contract.visible(text[:500])}"
                break
    return {"line": case["line"], "arguments": case["arguments"], "question": case["question"], "passed": not failed, "failed": failed, "text": text, "reads": len(made)}


def judge(files: Sequence[bytes], folder: str = "", found: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """A tool by its three files: {digest, tool, problems, cases, passed}. It passes when nothing is wrong and every case holds.
    After JUDGE_S no case begins; those not reached fail and say so. Raises Stopped where the machine, and not the tool, was at fault.
    `found`: what read() said of them, where that is known."""
    until = time.monotonic() + JUDGE_S
    found = read(files, folder) if found is None else found
    cases = [] if found["problems"] else [_case(files[1], found["tool"], case, until) for case in found["cases"]]
    return {"digest": contract.digest(files[0], files[1]), "tool": found["tool"], "problems": found["problems"], "cases": cases,
            "passed": bool(cases) and all(case["passed"] for case in cases)}


def when_nothing_is_read(tool_py: bytes, found: Mapping[str, Any]) -> str:
    """What the tool says when each read of its first case fails: "" when the contract ended it."""
    case = found["cases"][0]
    made: dict[str, Any] = {}
    try:
        while True:
            outcome = run(tool_py, found["tool"], case["arguments"], made, case["now"])
            if "reads" not in outcome:
                return "" if "ended" in outcome else _on_the_page(outcome)
            made.update({contract.key_of(*one): {"ok": False, "why": "unavailable", "whole": False} for one in outcome["reads"]})
    except Stopped as stopped:
        return str(stopped) if stopped.code == "outside" else NO_TEXT


def _on_the_page(outcome: Mapping[str, Any]) -> str:
    """`told` for the page, which is compared and so has to be the same on every machine and every Python: of an error only its class."""
    if "error" not in outcome:
        return told(outcome)
    kind = re.match(r"(\w+): ", outcome["error"]["text"])
    return f"Its program fails{f' ({kind[1]})' if kind else ''}, and the user is told no more than that."


@dataclass
class Halves:
    """What a tool says when half of one read is held back. `texts`: each text once, with the reads that brought it, each cut alone."""

    texts: dict[str, list[str]] = field(default_factory=dict)
    left_out: list[str] = field(default_factory=list)  # with a text beyond HALVES_MAX, or not tried since a run had to be stopped
    too_short: list[str] = field(default_factory=list)  # of the same cases, with fewer than two lines or rows
    never: list[str] = field(default_factory=list)  # the kinds of read of which no case can show it


def when_half_is_held_back(tool_py: bytes, found: Mapping[str, Any]) -> Halves:
    """For each kind of read one case, and in it each read of that kind in turn: of that one only the first half comes, cut; the others
    are as they were. What the tool then asks for besides, such as the next part, is held back too. So a person sees whether it speaks
    of what it did not get. A tool that compares says so of one side only, so the case is one that has most targets to cut."""
    out, until, stopped_ = Halves(), time.monotonic() + JUDGE_S, False
    for name in found["tool"]["reads"]:
        its, best = contract.READS[name], None
        if its.local:
            continue
        for number, case in enumerate(found["cases"], 1):
            of_it = [(json.loads(key)[1], key) for key in case["reads"] if json.loads(key)[0] == name]
            sizes = {key: len(case["reads"][key].get(its.content) or []) for _, key in of_it}
            long = [(given, key) for given, key in of_it if sizes[key] > 1]
            if its.never_whole or not long or not all(one["ok"] for one in case["reads"].values()):
                continue
            rank = (all(one["whole"] for one in case["reads"].values()), len({contract.target_of(name, given) for given, _ in long}), sum(sizes.values()), -number)
            if best is None or rank > best[0]:
                best = (rank, case, of_it, sizes)
        if best is None:
            out.never.append(name)
            continue
        (*_, number), case, of_it, sizes = best
        named = [contract.target_of(name, given) for given, _ in of_it]
        ends = (0, len(of_it) - 1, len(of_it) // 2)  # tried first, so that the bound leaves no side of a comparison out, in whatever order it reads
        texts: set[str] = set()
        for at in dict.fromkeys((*ends, *range(len(of_it)))):
            given, key = of_it[at]
            alike = named.count(named[at])
            said = f"Case {-number}, {named[at]}" + (f" ({named[:at + 1].count(named[at])} of {alike} such reads)" if alike > 1 else "")
            size, half = sizes[key], sizes[key] // 2
            if not half:
                out.too_short.append(said)
                continue
            said += f": {half} of {size} {its.content} came"
            text = "" if stopped_ else _with_half(tool_py, found["tool"], case, key, half, given.get("start", 0) + half, until)
            stopped_ = stopped_ or text == NO_TEXT
            if not text or text not in out.texts and len(texts) >= HALVES_MAX:
                out.left_out.append(said)
                continue
            texts.add(text)
            out.texts.setdefault(text, []).append(said)
    return out


def _with_half(tool_py: bytes, tool: Mapping[str, Any], case: Mapping[str, Any], key: str, half: int, following: int, until: float) -> str:
    """The text of a case when of one read only the first `half` comes. Played from the first run on: a call counts only the reads that are then asked for."""
    its = contract.READS[json.loads(key)[0]]
    answer = {**case["reads"][key], "whole": False}
    answer[its.content] = answer[its.content][:half]
    if "last" in its.others:
        answer["last"] = answer[its.content][-1]["number"]
    if "next" in its.others:
        answer["next"] = following
    if "gap" in its.others:
        answer["gap"] = half
    comes, none = {**case["reads"], key: answer}, {"ok": False, "why": "limit", "whole": False}
    made: dict[str, Any] = {}
    try:
        while "reads" in (outcome := _again(lambda: run(tool_py, tool, case["arguments"], made, case["now"], min(max(0.1, until - time.monotonic()), SECONDS["run"])))):
            made.update({asked: comes.get(asked, none) for asked in [contract.key_of(*one) for one in outcome["reads"]]})
    except Stopped as stopped:
        if stopped.code == "outside":
            raise
        return NO_TEXT
    return _on_the_page(outcome)
