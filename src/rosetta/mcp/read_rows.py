# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a read found, as data beside its text, for the tools that a site makes itself (ADR-0036).

A call asks for it in its `_meta` (`mcp/server.py`); of every other call nothing is made and no byte differs. Each tool hands
over the fields that the contract names (`site_tools/contract.py`), with `whole`, or `why` where its text says that it read nothing.
The tools of both connections, FTP and z/OSMF, are the same functions, so both give the same."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final

FIELD: Final = "data"  # of `structuredContent`
# Beside the fields of the contract, for the agent alone: "room" or "time" where nothing else ended a part, so that the next one brings all
# that this one lacks. Without it, or with another word, something of the part itself is missing.
CUT_FOR: Final = "cut_for"
_ASKED: ContextVar[dict[str, Any] | None] = ContextVar("read_rows", default=None)


@contextmanager
def asked(wanted: bool) -> Iterator[dict[str, Any]]:
    """Around one call: what its tool hands over."""
    found: dict[str, Any] = {}
    before = _ASKED.set(found if wanted else None)
    try:
        yield found
    finally:
        _ASKED.reset(before)


def give(make: Callable[[], Mapping[str, Any]]) -> None:
    """Hand over what `make` returns, which runs only where it was asked for."""
    if (found := _ASKED.get()) is not None:
        found.update(make())


def lines_of(text: str) -> list[str]:
    return text.removesuffix("\n").split("\n") if text else []


def beside(result: dict[str, Any], found: Mapping[str, Any]) -> dict[str, Any]:
    """The answer with what was handed over; an error stays as it is."""
    if not found or result.get("isError"):
        return result
    return {**result, "structuredContent": {**result.get("structuredContent", {}), FIELD: dict(found)}}
