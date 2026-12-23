"""How often a name the z/OS security product refused may be asked for again (ADR-0012 D2 as
proposed 2026-12-22): used only while the bridge has no list of its own for the kind of name.

Without a list any exact name reaches the server, so a person or a planning model that guesses
names makes security violations under the one service user, which the product can suspend. Three
rules, all in this process (the bridge runs one replica; a restart clears them):

- a refused data set or member is not sent again for `REPEAT_S`;
- after `CALLER_MAX` refused names of one caller, or `BRIDGE_MAX` of all callers, within `WINDOW_S`,
  no further new name is sent for that caller, or for anyone;
- a library or data set that was read since the start keeps working through both limits, until
  `GOOD_REFUSALS_MAX` refusals in a row say that this has changed.

The server gives one reply for a name that does not exist and a name the user may not read, so both
count. The caller is the agent's keyed audit tag; it is compared and never logged."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal

from rosetta import limits

WINDOW_S: Final = 900.0
REPEAT_S: Final = 600.0
CALLER_MAX: Final = limits.held("zos.max_refused_names_per_person", 4)
BRIDGE_MAX: Final = limits.held("zos.max_refused_names", 12)
GOOD_MAX: Final = 1000
GOOD_REFUSALS_MAX: Final = 3

Verdict = Literal["sent", "repeated", "held"]


@dataclass(frozen=True, slots=True)
class AskedName:
    """One name a call would send: `exact` is what is remembered when refused (None: never
    remembered, a job may appear a moment later), `source` the data set or library it lies in."""

    exact: str | None
    source: str


class RefusedNames:
    """Thread-safe. A new name is charged before it is sent and given back unless it was refused,
    so calls at the same time cannot pass a limit together."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._until: dict[str, float] = {}
        self._charged: deque[tuple[float, str]] = deque()
        self._good: OrderedDict[str, int] = OrderedDict()  # source -> refusals in a row since read

    def ask(self, name: AskedName, caller: str) -> tuple[Verdict, tuple[float, str] | None]:
        """The verdict, and the charge `settle` takes (None for a name in a source known to read)."""
        with self._lock:
            now = self._clock()
            self._until = {exact: until for exact, until in self._until.items() if until > now}
            while self._charged and self._charged[0][0] <= now - WINDOW_S:
                self._charged.popleft()
            if name.exact is not None and name.exact in self._until:
                return "repeated", None
            if name.source in self._good:
                return "sent", None
            mine = sum(1 for _, who in self._charged if who == caller)
            if mine >= CALLER_MAX or len(self._charged) >= BRIDGE_MAX:
                return "held", None
            charge = (now, caller)
            self._charged.append(charge)
            return "sent", charge

    def settle(self, name: AskedName, charge: tuple[float, str] | None, *, refused: bool, read: bool) -> None:
        with self._lock:
            if refused:
                if name.exact is not None:
                    self._until[name.exact] = self._clock() + REPEAT_S
                if name.source in self._good:
                    self._good[name.source] += 1
                    if self._good[name.source] >= GOOD_REFUSALS_MAX:
                        del self._good[name.source]
                return
            if charge is not None and charge in self._charged:
                self._charged.remove(charge)
            if read:
                self._good[name.source] = 0
                self._good.move_to_end(name.source)
                while len(self._good) > GOOD_MAX:
                    self._good.popitem(last=False)
