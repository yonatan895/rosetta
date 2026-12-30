# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""How long the reader may work on a program. When the time is over, what has been read is shown and what is missing is said. Of a complete text
no part is made then: another request, with more time, would make another text."""

from __future__ import annotations

import time

from rosetta.program_reader import bounds, complete


class TimeUp(BaseException):
    """not an Exception: what catches the errors of single rules lets it pass"""


class Limit:
    """Every phase has the time up to a share of the whole and looks at the clock where it can stop in good order."""

    def __init__(self, seconds: float = 0) -> None:
        self.start, self.seconds = time.monotonic(), seconds  # 0: no limit
        self.until: float | None = None

    def phase(self, share: float) -> None:
        if self.seconds:
            self.until = self.start + share * self.seconds

    def over(self) -> bool:
        if (making := bounds.complete()) is not None:
            return making.over(complete.TIME_OVER)
        return self.until is not None and time.monotonic() > self.until

    def check(self) -> None:
        if self.over():
            raise TimeUp
