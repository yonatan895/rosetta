"""Former names of the operations CLI, accepted for one release (docs/adr/0024-one-name-rosetta.md).

The console script ``mainframe-rag-ops`` and the environment keys ``MAINFRAME_RAG_URL`` and
``MAINFRAME_RAG_API_KEY`` became ``rosetta-ops``, ``ROSETTA_URL`` and ``ROSETTA_API_KEY``. In
this release each former name still works and prints one fixed line to stderr; the next release
sets ``ACCEPTED`` to False, and a former name is then refused with the same line. This module is
the only reader of the former names.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from typing import Any

ACCEPTED = True
FORMER_SCRIPT = ("mainframe-rag-ops", "rosetta-ops")
FORMER_ENV = (("MAINFRAME_RAG_URL", "ROSETTA_URL"), ("MAINFRAME_RAG_API_KEY", "ROSETTA_API_KEY"))


def retirement_line(former: str, new: str) -> str:
    return f"{former} is retired; use {new}. It stops working in the next release."


def carry_env(environ: Mapping[str, str], stderr: Any) -> dict[str, str] | None:
    """The environment with a former key's value under its new name when only the former key
    is set (the new name wins when both are); None when a former key is refused."""
    env = dict(environ)
    for former, new in FORMER_ENV:
        if former in env and new not in env:
            print(retirement_line(former, new), file=stderr)
            if not ACCEPTED:
                return None
            env[new] = env[former]
    return env


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: dict[str, str] | None = None,
    stdout: Any = None,
    stderr: Any = None,
) -> int:
    """Entry point of the former console script: the fixed line, then the CLI itself."""
    from rosetta.ops import cli

    print(retirement_line(*FORMER_SCRIPT), file=stderr if stderr is not None else sys.stderr)
    if not ACCEPTED:
        return cli.EXIT_USAGE
    return cli.main(argv, environ=environ, stdout=stdout, stderr=stderr)
