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

One rule of the security product covers a library with its members. In z/OS UNIX each file and each directory has
its own permission, so there only the path that was read keeps working, and a refusal of any other one counts.

A name that is still on its way counts as refused, so that calls at the same time cannot pass a
limit together. Where only such names reach a limit, the next one waits for their answers.

A look that nobody asked for (`further`: the agent looks on another system for what the first one does not
have, or its model or a tool of the site asks for a name that neither the user nor a read gave) is sent only while
less than half of a limit is used. The other half stays for the names that people and their questions ask for on this system.

A limit of 0 is none (docs/deploy.md#zos-no-lists says when).

The server gives one reply for a name that does not exist and a name the user may not read, so both
count, and so does a name that the catalog does not show: it may be hidden from the user. The caller
is the agent's keyed audit tag; it is compared and never logged."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from rosetta import limits

WINDOW_S: Final = 900.0
REPEAT_S: Final = 600.0
CALLER_MAX: Final = limits.held("zos.max_refused_names_per_person", 4)
BRIDGE_MAX: Final = limits.held("zos.max_refused_names", 12)
GOOD_MAX: Final = 1000
GOOD_REFUSALS_MAX: Final = 3
ANSWER_S: Final = 10.0  # the longest that a new name waits for the answers to others

Verdict = Literal["sent", "repeated", "not_cataloged", "held", "kept"]


@dataclass(frozen=True, slots=True)
class AskedName:
    """One name a call would send: `exact` is what is remembered when refused (None: never
    remembered, a job may appear a moment later), `source` what a good read proves: the data set or library it
    lies in, of a z/OS UNIX path that path alone."""

    exact: str | None
    source: str


@dataclass(slots=True, eq=False)
class Charge:
    """A new name of one caller. It is given back when it was answered and not refused."""

    at: float
    caller: str
    refused: bool = False


class RefusedNames:
    """Thread-safe."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._answered = threading.Condition()
        self._until: dict[str, tuple[float, Verdict]] = {}  # until when, and what a repeat is told
        self._charged: deque[Charge] = deque()
        self._good: OrderedDict[str, int] = OrderedDict()  # source -> refusals in a row since read

    def ask(self, name: AskedName, caller: str, *, further: bool = False) -> tuple[Verdict, Charge | None]:
        """The verdict, and the charge `settle` takes (None for a name in a source known to read). A
        `further` look that is not sent while the caller's own names still are is told so by a word of its own."""
        with self._answered:
            self._answered.wait_for(lambda: self._verdict(name, caller, further) != "wait", ANSWER_S)
            verdict = self._verdict(name, caller, further)
            if verdict == "wait" or verdict == "held":
                return "kept" if further and self._verdict(name, caller, False) == "new" else "held", None
            if verdict != "new":
                return verdict, None
            charge = Charge(self._clock(), caller)
            self._charged.append(charge)
            return "sent", charge

    def _verdict(self, name: AskedName, caller: str, further: bool) -> Verdict | Literal["new", "wait"]:
        now = self._clock()
        self._until = {exact: kept for exact, kept in self._until.items() if kept[0] > now}
        while self._charged and self._charged[0].at <= now - WINDOW_S:
            self._charged.popleft()
        if name.exact is not None and name.exact in self._until:
            return self._until[name.exact][1]
        if name.source in self._good:
            return "sent"

        def full(most: int, used: int) -> bool:
            return most > 0 and used >= (most // 2 if further else most)

        def reached(charged: Sequence[Charge]) -> bool:
            return full(CALLER_MAX, sum(one.caller == caller for one in charged)) or full(BRIDGE_MAX, len(charged))
        if not reached(list(self._charged)):
            return "new"
        return "held" if reached([one for one in self._charged if one.refused]) else "wait"

    def settle(self, name: AskedName, charge: Charge | None, *, refused: bool, read: bool,
               not_cataloged: bool = False) -> None:
        with self._answered:
            self._answered.notify_all()
            if refused:
                if charge is not None:
                    charge.refused = True
                if name.exact is not None:
                    self._until[name.exact] = (
                        self._clock() + REPEAT_S, "not_cataloged" if not_cataloged else "repeated")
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
