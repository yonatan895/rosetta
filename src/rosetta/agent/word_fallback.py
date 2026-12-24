# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The word search while the embedding endpoint is away (WORD_SEARCH_FALLBACK_ENABLED,
docs/retrieval.md section 7g).

`WordSearchFallback` stands in front of the agent's embedder for questions. It decides which
failure is an endpoint that is away (`DenseUnavailable`, which `async_search` answers from the
words alone) and which stays an error, and it keeps a dead endpoint from costing every search the
full wait. The agent's lifespan alone builds it: ingest and the evaluation tools never fall back.
"""
from __future__ import annotations

import logging
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from typing import Final

import httpx2

from rosetta.config import Settings
from rosetta.ingest.bounds import require_embed_inputs_within
from rosetta.logs import error_type, json_log
from rosetta.ports import DenseUnavailable, Embedder, SparseVector

log = logging.getLogger("agent")

# What a gateway or server answers while the model behind it is overloaded or away.
UNAVAILABLE_STATUS: Final = frozenset({429, 502, 503, 504})
# A failure that took this long is not paid again until RETRY_AFTER_S later. A faster one is not
# remembered: the next search asks again, so the full search is back with the endpoint.
SLOW_FAILURE_S: Final = 1.0
RETRY_AFTER_S: Final = 30.0


def _causes(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        yield cause
        cause = cause.__cause__ or cause.__context__


def is_unavailable(exc: BaseException) -> bool:
    """Whether a failed embed call means an endpoint that is away. A TLS failure and a host name
    that does not resolve are how a wrong setting looks: they stay errors, as every other status,
    a malformed reply and an input over the bound do."""
    if isinstance(exc, httpx2.HTTPStatusError):
        return exc.response.status_code in UNAVAILABLE_STATUS
    if not isinstance(exc, httpx2.TimeoutException | httpx2.NetworkError | httpx2.RemoteProtocolError):
        return False
    return not any(isinstance(cause, ssl.SSLError | socket.gaierror) for cause in _causes(exc))


def question_timeout(settings: Settings) -> httpx2.Timeout:
    """The wait of a question's embed call and of the readiness ping: HEALTH_EMBED_TIMEOUT_S, the
    time after which the agent calls the endpoint down, shared by all its connect attempts."""
    bound = settings.health_embed_timeout_s
    return httpx2.Timeout(bound, connect=bound / (settings.http_connect_retries + 1))


class WordSearchFallback:
    """An `Embedder` whose `dense_query` raises DenseUnavailable while the endpoint is away."""

    def __init__(
        self, embedder: Embedder, settings: Settings, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._embedder = embedder
        self._settings = settings
        self._clock = clock
        self._lock = threading.Lock()
        self._retry_at: float | None = None

    def may_ask(self) -> bool:
        """Whether the endpoint may be asked now. After a slow failure the first caller past the
        wait asks for all: the others do not until its call has ended or the wait is over again."""
        with self._lock:
            if self._retry_at is None:
                return True
            if self._clock() < self._retry_at:
                return False
            self._retry_at = self._clock() + RETRY_AFTER_S
            return True

    def ended(self, started: float, *, unavailable: bool) -> None:
        """A call that began at `started` has ended: the endpoint is away, or it answered
        (an error of its own is an answer)."""
        now = self._clock()
        with self._lock:
            slow = unavailable and now - started >= SLOW_FAILURE_S
            self._retry_at = now + RETRY_AFTER_S if slow else None

    def dense_query(self, queries: list[str]) -> list[list[float]]:
        if not queries:
            return []
        # Refused while the endpoint is away too, as the embedder refuses it.
        prefix = self._settings.dense_query_prefix
        require_embed_inputs_within([f"{prefix}{q}" for q in queries], self._settings.embed_max_input_chars)
        if not self.may_ask():
            log.warning(json_log("retrieve", "word_search_only", reason="waiting"))
            raise DenseUnavailable
        started = self._clock()
        try:
            vectors = self._embedder.dense_query(queries)
        except Exception as exc:
            unavailable = is_unavailable(exc)
            self.ended(started, unavailable=unavailable)
            if not unavailable:
                raise
            log.warning(json_log("retrieve", "word_search_only", reason=error_type(exc)))
            raise DenseUnavailable from exc
        self.ended(started, unavailable=False)
        return vectors

    def dense(self, texts: list[str]) -> list[list[float]]:
        return self._embedder.dense(texts)

    def sparse(self, texts: list[str]) -> list[SparseVector]:
        return self._embedder.sparse(texts)

    def sparse_query(self, queries: list[str]) -> list[SparseVector]:
        return self._embedder.sparse_query(queries)
