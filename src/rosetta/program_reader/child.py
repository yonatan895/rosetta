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


def answer(data: bytes, name: str, show: str, section: str, offset: int | None, there: str, seconds: float, room: int, c: bool = False,
           function: str = "", length: int = 0, begin: str = "", made_from: str = "") -> dict[str, Any]:
    """`seconds`: after which an overview looks through no further section; after twice as many a COBOL program is told
    as far as it was read. `room`: characters of the answer. `c`: the site has a decompiler.
    `offset`: None for C of no place. `length`: bytes that a part tells, all up to the section's end when it is 0. `begin`: the
    place from which on a complete text is told, and `made_from` the mark of what it is made from."""
    from rosetta.program_reader import compiled_c, links
    from rosetta.program_reader.complete import START, wanted
    from rosetta.program_reader.load_module import Refused, read
    from rosetta.program_reader.text import Text

    now = time.monotonic()
    try:
        program = Text(read(data), now + 2 * seconds)
        if show == "overview":
            text, whole = program.overview(name, now + seconds)
            if c and any(map(compiled_c.in_c, program.m.sections.values())):
                text = text.replace("\n", f"\n{compiled_c.CAN_BE_HAD}\n", 1)  # behind its first line, where every reader of a long text sees it
        elif show == "c":
            return compiled_c.order(data, program, name, section, offset, function)
        elif show == "links":  # for the call map, never a request's own word
            text, whole = links.told(program, now + seconds, section)
        elif show == "whole":  # beside the answer of a request, which names it otherwise
            return program.whole(section, offset or 0, wanted(begin) or START, room, now + seconds, made_from)
        elif show == "place":
            text, whole = program.place(section, offset or 0, bytes.fromhex(there)), True
        else:
            text, whole = program.part(section, offset or 0, room, length)
    except Refused as refused:
        if refused.why and show == "c":
            return compiled_c.order_unread(data, name, section, offset, function)
        if refused.why:
            return {"why": refused.why, **({"in_c": True} if c and any(map(compiled_c.is_c, compiled_c.makers_in(data))) else {})}
        return {"code": refused.code}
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
