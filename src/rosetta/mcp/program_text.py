# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""One program of a load library as text (ADR-0030): one binary read of its member, a process of its own that reads
the bytes, and the text that this process gives back. The bytes stay in memory and no part of the program runs."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Collection, Hashable, Mapping
from functools import partial
from pathlib import Path
from typing import Any, Final, get_args

from rosetta.mcp import bridge, complete_text, program_c
from rosetta.mcp.backend import ZosBackend
from rosetta.program_reader import asked as request
from rosetta.program_reader.compiled_c import CAN_BE_HAD
from rosetta.program_reader.complete import Complete, Place, carried
from rosetta.tool_names import PROGRAM_TOOL as TOOL

# A member holds more than the program: its records, its symbols and where its addresses stand.
MEMBER_MAX_BYTES: Final = 8 * 1024 * 1024
READ_MAX_S: Final = 20.0  # for the reading process, where the call itself has no deadline
MARGIN_S: Final = 1.0  # of the call's deadline, for what follows the reading
# The part of its time after which an overview begins with no further section of the program.
BEGIN_SHARE: Final = 0.4
_CHILD: Final = Path(request.__file__).with_name("child.py")
# Programs read beside each other: as many as the pod's memory holds, each its process (child.py MEMORY_MAX) and its bytes.
AT_ONCE_MAX: Final = 4
_EACH: Final = 320 << 20
_CONNECTOR: Final = 192 << 20
_POD_MEMORY: Final = Path("/sys/fs/cgroup/memory.max")


def at_once(pod_memory: Path = _POD_MEMORY) -> int:
    """512Mi: 1, 1Gi: 2, 2Gi and more: 4. One where the pod's limit is not known."""
    try:
        room = int(pod_memory.read_text(encoding="ascii")) - _CONNECTOR
    except (OSError, ValueError):
        return 1
    return min(AT_ONCE_MAX, max(1, room // _EACH))


READERS = threading.BoundedSemaphore(at_once())
KEPT_S: Final = 600.0
_KEPT_ROOM: Final = 8 << 20  # characters, for each program that is read beside the others


class Kept:
    """What the reading process said a short time ago, in memory alone: the finished texts, never a program's bytes.
    The key holds the digest of the bytes, so nothing is found here for anybody to whom z/OS did not send the same
    program just before. The directory entry would prove neither that a program is unchanged (AMASPZAP leaves it as it
    is) nor that this user may read it."""

    def __init__(self, room: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._room, self.clock, self._turn = room, clock, threading.Lock()
        self._held: OrderedDict[Hashable, tuple[float, dict[str, Any]]] = OrderedDict()  # until when; the oldest first

    def _drop_old(self, more: int = 0) -> None:
        now, size = self.clock(), sum(len(answer["text"]) for _, answer in self._held.values()) + more
        while self._held:
            until, answer = next(iter(self._held.values()))
            if until > now and size <= self._room:
                return
            size -= len(answer["text"])
            self._held.popitem(last=False)

    def get(self, key: Hashable) -> dict[str, Any] | None:
        with self._turn:
            self._drop_old()
            return self._held[key][1] if key in self._held else None

    def put(self, key: Hashable, answer: dict[str, Any]) -> None:
        with self._turn:
            self._held.pop(key, None)
            self._drop_old(len(answer["text"]))
            self._held[key] = self.clock() + KEPT_S, answer

    def clear(self) -> None:
        with self._turn:
            self._held.clear()


KEPT = Kept(at_once() * _KEPT_ROOM)

# What the bridge answers of a member that is not read (PROPOSED 2026-12-26). The agent has its own words for each code.
MESSAGES: Final[Mapping[bridge.ProgramErrorCode, str]] = {
    "not_a_program": "the member is not a load module; it was not read",
    "program_not_whole": "the program did not arrive whole; nothing of it is shown",
    "program_too_large": "the program is too large or takes too long to be read",
}
NOT_READ: Final = "{target} was not read: {why}. Look for its source or its compile listing; AMBLIST lists it, which a person has to run."


def refused(code: bridge.ProgramErrorCode) -> dict[str, Any]:
    return bridge._tool_error(code, MESSAGES[code])


def not_read(tool: str, target: str, why: str, but: str = "") -> dict[str, Any]:
    """What is said of a program object that the reader refuses: a text, since the reason stands in no table of the agent."""
    return {**bridge._tool_result(NOT_READ.format(target=target, why=why) + but, frame_tool=tool, frame_target=target),
            "structuredContent": {"truncated": True, "truncation": "program_object"}}


def read_apart(data: bytes, order: Mapping[str, Any], within_s: float, *, child: Path | None = None,
               codes: Collection[str] = get_args(bridge.ProgramErrorCode), too_large: str = "program_too_large") -> dict[str, Any]:
    """What the reading process says of these bytes: {"text", "whole"}, or {"code"} or {"why"}. It has no environment, and
    it is ended when its time is over."""
    line = json.dumps({**order, "seconds": within_s * BEGIN_SHARE}).encode() + b"\n"
    try:
        done = subprocess.run([sys.executable, "-I", str(child or _CHILD)], input=line + data, capture_output=True, env={},
                              timeout=within_s, check=False)
    except subprocess.TimeoutExpired:
        return {"code": too_large}
    try:
        answer = json.loads(done.stdout)
    except ValueError:
        answer = None
    if done.returncode == 0 and isinstance(answer, dict) and (
            isinstance(answer.get("text"), str) or isinstance(answer.get("why"), str) or answer.get("code") in codes):
        return answer
    # Its limits ended it, or a fault of its own: only the number, since what it wrote can hold text of the program.
    print(f"mcp bridge: the program reader ended with code {done.returncode} and no answer", file=sys.stderr, flush=True)
    return {"code": too_large}


def told(config: bridge.FTPConfig, target: str, data: bytes, order: Mapping[str, Any], within_s: float, **how: Any) -> dict[str, Any]:
    """`read_apart` of a program that z/OS sent for this request, or what it said of the same bytes, question and
    account a short time ago. An answer that is cut, or that its time may have cut, is not kept."""
    key = (config.host, config.port, config.user, config.systems, target, str(how.get("child") or _CHILD),
           json.dumps(order, sort_keys=True), hashlib.sha256(data).digest())
    if (kept := KEPT.get(key)) is not None:
        return kept
    began = KEPT.clock()
    answer = read_apart(data, order, within_s, **how)
    if answer.get("whole") is True and KEPT.clock() - began < within_s * BEGIN_SHARE:
        KEPT.put(key, answer)
    return answer


def no_load_library(backend: ZosBackend, dsn: str) -> dict[str, Any] | None:
    """Why no member of a library is transferred, by the library's own entry; None for a load library on disk."""
    entry = bridge._attributes_for_read(backend, dsn)
    if entry["location"] != "online":
        return bridge._tool_error(bridge.NOT_ONLINE, bridge.NOT_ONLINE_MESSAGE)
    if entry["recfm"] not in bridge.UNDEFINED_RECFM or entry["dsorg"] not in bridge.LIBRARY_DSORGS:
        return refused("not_a_program")
    return None


def instructions(config: bridge.FTPConfig, target: str, data: bytes, member: str, begin: int, length: int, room: int, within_s: float) -> dict[str, Any] | None:
    """The reader's text of so many bytes of a program from an offset on, to stand beside their C; None without the time
    for it. `data`: what z/OS sent for this request."""
    until = KEPT.clock() + within_s
    if within_s < MARGIN_S or not READERS.acquire(timeout=within_s - MARGIN_S):
        return None
    try:
        answer = told(config, target, data, {"name": member, "show": "part", "section": "", "offset": begin, "there": "", "room": room, "length": length},
                      until - KEPT.clock())
    finally:
        READERS.release()
    return answer if isinstance(answer.get("text"), str) else None


def complete_of(title: str, begin: Place, data: bytes, order: Mapping[str, Any], within_s: float, **how: Any) -> Complete:
    """The complete text of what z/OS sent for this request, from `begin` on, by a second reading process; the caller holds one of `READERS`. It is never kept:
    what stands in `KEPT` answers the same question again, and this is asked once."""
    until = time.monotonic() + within_s

    def read(room: int, made_from: str) -> dict[str, Any]:
        left = until - time.monotonic()
        return read_apart(data, {**order, "room": room, "begin": str(begin), "made_from": made_from}, left, **how) if left >= MARGIN_S else {}

    return complete_text.of_reader(title, begin, data, read if within_s >= MARGIN_S else None)


def program_text(
    backend: ZosBackend, config: bridge.FTPConfig, args: Mapping[str, Any], *, clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """The text that `args` ask for of one permitted member. The library's own entry is looked at first, so that no
    text and nothing that would be recalled is transferred. The member is transferred for every request: only that
    proves what it holds now and that z/OS lets this user read it. At most `at_once` programs at a time, Java files included."""
    try:
        dsn, member = bridge._check_dataset_policy(config, args["library"], args["member"])
        has_c = bool(config.decompiler_url)
        wanted = request.asked(args, has_c)
        if wanted is None or member is None:
            raise bridge._InvalidParamsError("no text of a program is asked for")
        if (refusal := no_load_library(backend, dsn)) is not None:
            return refusal
        target = bridge.canonical_dataset_name(dsn, member)
        call = bridge.current_call_deadline()

        def left() -> float:
            return READ_MAX_S if call is None else call.remaining() - MARGIN_S

        if not READERS.acquire(timeout=max(0.0, left())):
            raise TimeoutError("other programs are being read")
        try:
            data = bytearray()

            def take(chunk: bytes) -> bool:
                data.extend(chunk)
                return len(data) <= MEMBER_MAX_BYTES

            ended = backend.stream_dataset(dsn, member, take, deadline=clock() + min(config.spool_stream_max_s, left()),
                                           timeout_s=config.timeout_s, clock=clock, binary=True)
            if ended == "stopped":
                return refused("program_too_large")
            if ended != "complete":
                raise TimeoutError("the program did not arrive in time")
            if (within_s := left()) < MARGIN_S:
                raise TimeoutError("no time is left to read the program")
            body_room, _, _ = bridge._spool_budget(config.max_bytes)
            order = {"name": member, "show": wanted.show, "section": wanted.section, "offset": wanted.offset if wanted.placed or wanted.show != request.C else None, "there": wanted.there,
                     "room": body_room // 2, **({"c": True, "function": wanted.function} if has_c else {})}
            # What goes to the decompiler is a program and no finished text, so it is not kept.
            answer = (read_apart if wanted.show == request.C else partial(told, config, target))(bytes(data), order, within_s)
            complete = None
            if wanted.complete and wanted.show != request.C and "text" in answer:
                complete = complete_of(target, wanted.complete, bytes(data), {"name": member, "show": "whole", "section": wanted.section, "offset": wanted.offset, "there": ""},
                                       left() - MARGIN_S)
        finally:
            READERS.release()
        if "code" in answer:
            return refused(answer["code"])
        if "why" in answer:
            return not_read(TOOL, target, answer["why"], f" {CAN_BE_HAD}" if answer.get("in_c") is True else "")
        if "c" in answer:
            return program_c.Masked(target, answer["c"], partial(instructions, config, target, bytes(data), member) if answer["c"]["read"] else None, wanted.complete)
        return carried({**bridge._tool_result(answer["text"], frame_tool=TOOL, frame_target=target),
                "structuredContent": dict(program_c.NO_C) if wanted.show == request.C else {"truncated": answer["whole"] is not True}}, complete)
    except Exception as exc:  # noqa: BLE001 — mapped to stable codes
        return bridge._failure(exc)
