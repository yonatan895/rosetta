# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What one question of tool research may still ask of a source that failed it (ADR-0017, S57 to S59).

A deeper loop asks more often, so it could wait again and again for a source that is silent, and use up the names that z/OS may refuse
a person. The three rules act only on a source that a question may read more often than shipped: with the shipped limits a question asks
and shows what it did without them.

This module decides when a source is closed for the rest of a question. Whether a name that nobody gave is still sent, the bridge decides
alone (mcp/refused_names.py, `further`): the loop only marks it."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping
from typing import Final

SHIPPED_READS: Final = 2  # of one source in one question, the default of each of the three keys
SILENT_MAX: Final = 2


class ClosedSources:
    """By lane: a source, or at a site with several z/OS connectors one of these."""

    def __init__(self, ceilings: Mapping[str, int]) -> None:
        self.acts_on: Collection[str] = frozenset(source for source, most in ceilings.items() if most > SHIPPED_READS)
        self._silent: Counter[str] = Counter()  # timeouts since the last answer
        self._answered: dict[str, int] = {}  # the last step in which the lane answered
        self._refused: set[str] = set()

    def note(self, source: str, lane: str, code: str | None, step: int) -> None:
        """What a read came to. Whatever is no timeout is an answer, also that a gateway is busy or paces the calls. The reads of one
        step end in any order, so a timeout beside an answer does not count."""
        if source not in self.acts_on:
            return
        if code == "logon_failed":
            self._refused.add(lane)
        if code != "timeout":
            self._answered[lane], self._silent[lane] = step, 0
        elif self._answered.get(lane) != step:
            self._silent[lane] += 1

    def __contains__(self, lane: str) -> bool:
        return lane in self._refused or self._silent[lane] >= SILENT_MAX
