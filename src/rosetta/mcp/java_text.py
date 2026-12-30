# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""One Java class of a z/OS UNIX file as text (ADR-0031): one binary read of the file, the process of its own that reads
the bytes under the program reader's limits, and the text that it gives back. Nothing of the file runs or is stored."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from rosetta.mcp import bridge, program_text
from rosetta.mcp.backend import ZosBackend
from rosetta.program_reader.complete import carried
from rosetta.program_reader.java import asked as request
from rosetta.tool_names import JAVA_TOOL as TOOL

FILE_MAX_BYTES: Final = 16 * 1024 * 1024
_CHILD: Final = Path(request.__file__).with_name("child.py")

# What the bridge answers of a file that is not read (PROPOSED 2026-12-26). The agent has its own words for each code.
MESSAGES: Final[Mapping[bridge.JavaErrorCode, str]] = {
    "not_java": "the file is neither a Java class nor a jar; it was not read",
    "java_damaged": "the file is damaged or did not arrive whole; nothing of it is shown",
    "java_too_large": "the file is too large or takes too long to be read",
}


def java_text(
    backend: ZosBackend, config: bridge.FTPConfig, args: Mapping[str, Any], *, clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """The text that these arguments ask for of one file. It counts with the programs that are read (`program_text.at_once`)."""
    try:
        wanted = request.asked(args)
        if wanted is None:
            raise bridge._InvalidParamsError("no text of a Java class is asked for")
        call = bridge.current_call_deadline()

        def left() -> float:
            return program_text.READ_MAX_S if call is None else call.remaining() - program_text.MARGIN_S

        if not program_text.READERS.acquire(timeout=max(0.0, left())):
            raise TimeoutError("other programs are being read")
        try:
            data = bytearray()

            def take(chunk: bytes) -> bool:
                data.extend(chunk)
                return len(data) <= FILE_MAX_BYTES

            ended = backend.stream_file(wanted.path, take, deadline=clock() + min(config.spool_stream_max_s, left()), timeout_s=config.timeout_s, clock=clock)
            if ended == "stopped":
                return bridge._tool_error("java_too_large", MESSAGES["java_too_large"])
            if ended != "complete":
                raise TimeoutError("the file did not arrive in time")
            if (within_s := left()) < program_text.MARGIN_S:
                raise TimeoutError("no time is left to read the file")
            order = {"cls": wanted.cls, "method": wanted.method, "line": wanted.line, "offset": wanted.offset,
                     "room": bridge._spool_budget(config.max_bytes)[0] // 2}
            how: dict[str, Any] = {"child": _CHILD, "codes": MESSAGES, "too_large": "java_too_large"}
            answer = program_text.told(config, wanted.path, bytes(data), order, within_s, **how)
            complete = None
            if wanted.complete and "text" in answer and (wanted.cls or not data.startswith(b"PK")):  # of a jar without a class there is the list alone
                complete = program_text.complete_of(" ".join(filter(None, (wanted.path, wanted.cls, wanted.method))), bytes(data), {**order, "complete": True},
                                                    left() - program_text.MARGIN_S, **how)
        finally:
            program_text.READERS.release()
        if "code" in answer:
            code: bridge.JavaErrorCode = answer["code"]
            return bridge._tool_error(code, MESSAGES[code])
        return carried({**bridge._tool_result(answer["text"], frame_tool=TOOL, frame_target=wanted.path),
                       "structuredContent": {"truncated": answer["whole"] is not True}}, complete)
    except Exception as exc:  # noqa: BLE001 — mapped to stable codes
        return bridge._failure(exc)
