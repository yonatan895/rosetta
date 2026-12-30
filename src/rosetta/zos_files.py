# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a request for a text file or a directory of z/OS UNIX may ask for (ADR-0035): the one grammar of the agent, which
checks what the model wrote, and of the bridge, which checks again. A path is held to `exact_path`, as that of a Java class."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from rosetta.program_reader.java.asked import exact_path
from rosetta.zos_lines import LinesWanted, lines_wanted


def file_wanted(args: Mapping[str, Any]) -> tuple[str, LinesWanted] | None:
    """One file and the line from which it is shown, the first where none is given."""
    path = args.get("path")
    wanted = lines_wanted(from_line=args.get("from_line", 1))
    if not set(args) <= {"path", "from_line"} or not exact_path(path) or wanted is None:
        return None
    return str(path), wanted


def directory_wanted(args: Mapping[str, Any]) -> str | None:
    """One directory, written without the slash that may end it."""
    path = args.get("path")
    if set(args) != {"path"} or not isinstance(path, str):
        return None
    bare = path if path == "/" else path.removesuffix("/")
    return bare if bare == "/" or exact_path(bare) else None
