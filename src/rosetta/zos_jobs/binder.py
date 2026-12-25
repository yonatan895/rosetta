"""What the binder said against a program (ADR-0028), out of its print.

A message is its number, whose last letter says how bad it is, a number of the binder's own, and its text (MVS System Messages, Volume 8,
the messages IEW2000 to IEW3000). With LIST=OFF little else stands there.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

# E, S and T are the letters of the return codes 8, 12 and 16. After a print control character, a message begins its line.
_ERROR_RE = re.compile(r"^.?\s*(IEW2[0-9]{3}[EST])\s+(?:[0-9A-F]{4}\s+)?(\S.*?)\s*$")
_UNRESOLVED_RE = re.compile(r"SYMBOL (\S+) UNRESOLVED")


@dataclass(frozen=True, slots=True)
class BinderError:
    """The first line of a message. `unresolved` is the name in it that the program uses and nothing defines."""

    code: str
    text: str
    unresolved: str | None = None


def binder_errors(lines: Iterable[str]) -> Iterator[BinderError]:
    for line in lines:
        if found := _ERROR_RE.match(line):
            name = _UNRESOLVED_RE.search(found[2])
            yield BinderError(found[1], found[2], name[1] if name else None)
