# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The process that reads one program: its bytes come in, text goes out (ADR-0030).

    python -I child.py        first line: the request as JSON; then the bytes of the member

It answers with one JSON object: {"text", "whole"}, or {"code"} or {"why"} for a program that is not read. It gets no
environment, opens no file and no connection and starts no process; its limits hold before it looks at the program."""

from __future__ import annotations

import json
import resource
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

MEMORY_MAX: Final = 256 << 20
SECONDS_MAX: Final = 60  # of the processor; the connector ends the process earlier


def answer(data: bytes, name: str, show: str, section: str, offset: int, there: str, seconds: float, room: int) -> dict[str, Any]:
    """`seconds`: after which an overview looks through no further section; after twice as many a COBOL program is told
    as far as it was read. `room`: characters of the answer."""
    from rosetta.program_reader import links
    from rosetta.program_reader.load_module import Refused, read
    from rosetta.program_reader.text import Text

    now = time.monotonic()
    try:
        program = Text(read(data), now + 2 * seconds)
        if show == "overview":
            text, whole = program.overview(name, now + seconds)
        elif show == "links":  # for the call map, never a request's own word
            text, whole = links.told(program, now + seconds, section)
        elif show == "place":
            text, whole = program.place(section, offset, bytes.fromhex(there)), True
        else:
            text, whole = program.part(section, offset, room)
    except Refused as refused:
        return {"why": refused.why} if refused.why else {"code": refused.code}
    except (MemoryError, RecursionError):
        return {"code": "program_too_large"}
    return {"text": text[:room], "whole": whole and len(text) <= room}


def main(answer: Callable[..., dict[str, Any]] = answer) -> None:
    for what, most in ((resource.RLIMIT_AS, MEMORY_MAX), (resource.RLIMIT_CPU, SECONDS_MAX), (resource.RLIMIT_FSIZE, 0),
                       (resource.RLIMIT_CORE, 0), (resource.RLIMIT_NPROC, 0)):
        resource.setrlimit(what, (most, most))
    asked = json.loads(sys.stdin.buffer.readline())
    sys.stdout.write(json.dumps(answer(sys.stdin.buffer.read(), **asked)))


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    main()
