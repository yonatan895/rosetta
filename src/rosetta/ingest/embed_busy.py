"""What an ingest does when the embedding endpoint answers 429, "too many requests"
(docs/ingest.md#embedding-endpoint-busy): it waits and asks the same request again.

One EndpointBusy belongs to one embedder, so to one process: a refusal pauses every request
stream of that process, and after the pause one request asks first while the others go on
waiting for its answer. Parse workers are processes and pause each on its own. The agent's
embedder has none: a question fails at once, as before.

Not an extraction rule: it changes when a request is sent, never what it holds."""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx2

log = logging.getLogger("embed")

TOO_MANY_REQUESTS = 429
LONGEST_WAIT_S = 60.0  # at a time, whatever the endpoint asks for
FIRST_UNSTATED_WAIT_S = 1.0  # doubles with each refusal of the same request
LONGEST_UNSTATED_WAIT_S = 30.0
GIVE_UP_AFTER_S = 300.0  # of waiting for one request
_SPREAD = 0.25  # a wait is up to this much longer, so that worker processes do not ask in step
_SAME_PAUSE_S = 1.0  # refusals that end this close to the pause they meet do not lengthen it


class EmbedWaitStopped(RuntimeError):
    """The process was interrupted while a request waited for a busy endpoint."""


def stated_wait(value: str | None, now: datetime) -> float | None:
    """The seconds a Retry-After header asks for, given as a number or as a date; None when it
    asks for nothing that can be waited for (absent, unreadable, zero or past)."""
    text = (value or "").strip()
    if text.isascii() and text.replace(".", "", 1).isdigit():
        seconds = float(text)
    else:
        try:
            until = parsedate_to_datetime(text)
            seconds = (until if until.tzinfo else until.replace(tzinfo=UTC)).timestamp() - now.timestamp()
        except (TypeError, ValueError, OverflowError):
            return None
    return seconds if seconds > 0 else None


class EndpointBusy:
    """The shared pause of one process's embedding requests. The clock is monotonic; a test
    passes its own `clock` and `wait` (a Condition's wait with a timeout)."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        wait: Callable[[threading.Condition, float], object] = threading.Condition.wait,
        spread: Callable[[], float] = random.random,
        today: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._clock, self._wait, self._spread, self._today = clock, wait, spread, today
        self._changed = threading.Condition()
        self._until: float | None = None  # the end of the pause; None: no pause
        self._asking = False  # the one request that asks after the pause is out
        self._answered_at = float("-inf")  # when the newest answered request was sent
        self._gave_up = False  # a request gave up and none was answered since it began to wait
        self._stopped = False
        # For the run's sum (stage_timing): pauses, their seconds, and requests given up.
        self.totals: dict[str, float] = {"waits": 0, "seconds": 0.0, "gave_up": 0}

    def send(self, post: Callable[[], httpx2.Response]) -> httpx2.Response:
        """The endpoint's answer to `post`, sent again after each 429. The last 429 is returned
        once the request has waited GIVE_UP_AFTER_S, so that it fails as any refusal does."""
        since: float | None = None
        refusals = 0
        while True:
            since, first = self._hold(since)
            sent = self._clock()
            try:
                response = post()
            except BaseException:
                self._end_pause(first)
                raise
            if response.status_code != TOO_MANY_REQUESTS:
                self._answered(sent, first)
                return response
            refusals += 1
            since = self._clock() if since is None else since
            if not self._pause(since, refusals, response.headers.get("Retry-After"), first):
                return response

    @contextmanager
    def ended_by_interrupt(self) -> Iterator[None]:
        """An interrupt (not an ordinary error) inside the block ends every wait at once."""
        try:
            yield
        except Exception:
            raise
        except BaseException:
            with self._changed:
                self._stopped = True
                self._changed.notify_all()
            raise

    def _hold(self, since: float | None) -> tuple[float | None, bool]:
        """Return when this request may be sent: when it began to wait, and whether it is the
        one that asks first after a pause."""
        with self._changed:
            while self._until is not None:
                if self._stopped:
                    raise EmbedWaitStopped("interrupted while the embedding endpoint was busy")
                now = self._clock()
                since = now if since is None else since
                last = since + GIVE_UP_AFTER_S
                if now >= last:
                    break  # its last try, whoever else is asking
                if now >= self._until and not self._asking:
                    self._asking = True
                    return since, True
                self._wait(self._changed, (last if now >= self._until else min(self._until, last)) - now)
        return since, False

    def _pause(self, since: float, refusals: int, retry_after: str | None, first: bool) -> bool:
        """Start, or lengthen, the pause after a 429; False when the request gives up instead."""
        stated = stated_wait(retry_after, self._today())
        if stated is None:
            longest = LONGEST_UNSTATED_WAIT_S
            # The exponent is held small: a float of a large power would overflow.
            seconds = FIRST_UNSTATED_WAIT_S * 2 ** min(refusals - 1, 10)
        else:
            longest, seconds = LONGEST_WAIT_S, stated
        seconds = min(longest, seconds * (1 + _SPREAD * self._spread()))
        with self._changed:
            now = self._clock()
            if first:
                self._asking = False
            if self._stopped or self._gave_up or now >= since + GIVE_UP_AFTER_S:
                # With no answer since this request began to wait, the endpoint is not briefly
                # busy: until it answers one, the next requests fail at their first 429, so an
                # endpoint that refuses for good costs one such wait and not one per document.
                self._gave_up = self._gave_up or self._answered_at < since
                self.totals["gave_up"] += 1
                self._until = None
                self._changed.notify_all()
                return False
            end = min(now + seconds, since + GIVE_UP_AFTER_S)
            open_until = self._until if self._until is not None and self._until > now else now
            if open_until == now or end > open_until + _SAME_PAUSE_S:
                self._until = end
                self.totals["waits"] += 1
                self.totals["seconds"] += end - open_until
                log.warning(json.dumps({
                    "action": "embed_wait", "status": TOO_MANY_REQUESTS, "seconds": round(end - open_until, 1),
                    "stated": stated is not None, "count": self.totals["waits"],
                }))
            self._changed.notify_all()
            return True

    def _answered(self, sent: float, first: bool) -> None:
        with self._changed:
            self._answered_at = max(self._answered_at, sent)
            self._gave_up = False
        self._end_pause(first)

    def _end_pause(self, first: bool) -> None:
        """The request that asked first ended with anything but a 429: the others may go."""
        if first:
            with self._changed:
                self._asking = False
                self._until = None
                self._changed.notify_all()
