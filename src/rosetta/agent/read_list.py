"""The live reads of one turn, as its feedback record lists them (ADR-0005, live and failed turns):
source, tool, what was read, how it ended, how long it took and how much came. The target is the
one the answer's own ledger names, and nothing a source returned is kept."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable, Iterator

from rosetta.agent.answer_tools import SOURCE_TOOLS
from rosetta.agent.tools import Observation


class ReadList:
    def __init__(self) -> None:
        self._rows: list[dict[str, str | int | None]] = []

    @contextlib.contextmanager
    def one(self, tool: str, target: str | None, *, asked: bool = True, named: bool = True) -> Iterator[Callable[[Observation], None]]:
        """List the read made inside, when it has ended: by the observation handed over, else as
        one the turn stopped waiting for or that failed, under `target`. Not `asked`: without
        an observation there was no read. Not `named`: `target` stands for what the observation calls itself."""
        started = time.monotonic()

        def ended(target: str | None, outcome: str, code: str | None, size: int) -> None:
            self._rows.append({
                "source": SOURCE_TOOLS[tool], "tool": tool, "target": target, "outcome": outcome, "code": code,
                "ms": int((time.monotonic() - started) * 1000), "bytes": size})

        def observed(observation: Observation) -> None:
            nonlocal asked
            asked = False
            ended(observation.fields()["target"] if named else target, observation.outcome, observation.code, observation.byte_count)

        try:
            yield observed
        except BaseException as exc:
            if asked:
                waited = isinstance(exc, asyncio.CancelledError | TimeoutError)
                ended(target, "unavailable", "timeout" if waited else "internal", 0)
            raise

    def text(self) -> str:
        """One telemetry value: a JSON list, in the order the reads ended."""
        return json.dumps(self._rows)
