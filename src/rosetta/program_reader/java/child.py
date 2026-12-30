# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The process that reads one file with Java classes, under the limits of the program reader's process (ADR-0030, ADR-0031).

    python -I child.py        first line: the request as JSON; then the bytes of the file"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any


def answer(data: bytes, cls: str, method: str, line: int, offset: int, seconds: float, room: int, begin: list[Any] | None = None) -> dict[str, Any]:
    """The text, and whether it is all of it; or the code of a file that is not read. `begin`: the fields of the
    place from which on the complete text of the class, or of the method that is given, is told; what is not begun within twice so many seconds is left out."""
    from rosetta.program_reader.complete import Place
    from rosetta.program_reader.java import class_file, jar
    from rosetta.program_reader.java.text import Text
    from rosetta.program_reader.load_module import Refused

    until = time.monotonic() + 2 * seconds
    try:
        note = ""
        if data.startswith(b"PK"):
            held = jar.read(data)
            if cls not in held.classes:
                text, whole = jar.listed(held, cls, max(offset, 0) if not cls else 0, room)
                return {"text": text, "whole": whole}
            data, note = held.class_bytes(cls), jar.note(held, cls)
        program = Text(class_file.read(data))
        within = room - len(note)
        if cls and program.name != cls:
            text, whole = f"The file holds the class {program.head.removeprefix('Java class ')}\nNothing is shown for {cls}, which was asked for.", True
            if begin is not None:
                return {"text": "", "said": text}
        elif begin is not None:
            told = program.whole(method, Place(*begin), room, until)
            return {**told, "said": note + told["said"]}
        elif line >= 0:
            text, whole = program.place(line, method, within)
        elif method:
            text, whole = program.part(method, max(offset, 0), within)
        else:
            text, whole = program.overview(max(offset, 0), within)
    except Refused as refused:
        return {"code": refused.code}
    except (MemoryError, RecursionError):
        return {"code": "java_too_large"}
    return {"text": (note + text)[:room], "whole": whole and len(note + text) <= room}


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from rosetta.program_reader.child import main

    main(answer)
