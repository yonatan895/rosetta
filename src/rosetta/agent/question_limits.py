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
        self._silent: Counter[str] = Counter()
        self._closed: set[str] = set()

    def note(self, source: str, lane: str, code: str | None) -> None:
        """What a read came to. A gateway that is busy or paces the calls has answered."""
        self._silent[lane] += code == "timeout"
        if source in self.acts_on and (code == "logon_failed" or self._silent[lane] >= SILENT_MAX):
            self._closed.add(lane)

    def __contains__(self, lane: str) -> bool:
        return lane in self._closed
