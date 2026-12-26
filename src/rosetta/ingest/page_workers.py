"""Page workers: a bounded process pool for the full passes of publication, a content seal
read and the staging data copy (site keys INGEST_SEAL_READERS and INGEST_COPY_STREAMS,
docs/ingest.md#page-workers).

The parent keeps its ids-only scroll and every check of the pass; each worker process builds
its own Qdrant client from the Settings handed to the pool (never a client object, never one
client shared by threads) and turns one page of ids into a picklable result. Results are taken
in page order with at most 2 x workers pages in flight; the first failure (a worker's in page
order) fails the whole pass with its own exception, and pages not yet started are cancelled."""

from __future__ import annotations

import json
import logging
import multiprocessing as mp
import os
import pickle
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from concurrent.futures import Executor, Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rosetta.config import Settings
    from rosetta.ports import QdrantPoints

# The ingest run's own logger: one stream, one logger name for every publication line.
log = logging.getLogger("ingest")

# A worker whose parent is gone (killed, OOM) exits within this many seconds instead of
# finishing its page as an orphan.
_PARENT_POLL_S = 1.0
# One INFO line per HTTP request: contextual ingest sends one per chunk, and the store's client
# (httpx) several per document, so these stay out of the output of an ingest; the embed
# diagnostics report requests by count and failure.
_CLIENT_LOGGERS = ("httpx", "httpx2")

_settings: Settings | None = None
_client: QdrantPoints | None = None


@dataclass(frozen=True)
class PageWorkers:
    """How many worker processes a pass uses (1: the pass runs in this process, unchanged)
    and the Settings each one builds its Qdrant client from."""

    settings: Settings
    count: int


def seal_readers(settings: Settings) -> PageWorkers:
    """The seal readers a publication pass under `settings` uses (INGEST_SEAL_READERS)."""
    return PageWorkers(settings, settings.ingest_seal_readers)


class PageWorkerLost(Exception):
    """A page worker ended, or its error could not cross the process boundary, without a
    result. Not a RuntimeError, ValueError or TypeError: a lost worker fails the run, never
    reads as a seal mismatch."""


def worker_client() -> QdrantPoints:
    """This worker process's own Qdrant client, built on first use from the pool's Settings."""
    global _client
    if _client is None:
        from rosetta.qdrant_clients import new_qdrant_client

        if _settings is None:
            raise PageWorkerLost("page worker started without its settings")
        _client = new_qdrant_client(
            _settings, timeout=_settings.qdrant_ingest_timeout_s, uncompressed=_settings.ingest_uncompressed_reads
        )
    return _client


def _exit_with_parent(parent: int) -> None:
    while os.getppid() == parent:
        time.sleep(_PARENT_POLL_S)
    os._exit(1)


def quiet_request_lines(level: int) -> None:
    """Called in every process of an ingest: the run itself, its parse workers and its page workers."""
    for name in _CLIENT_LOGGERS:
        logging.getLogger(name).setLevel(max(level, logging.WARNING))


def _init_worker(settings: Settings, level: int) -> None:
    global _settings
    from rosetta.logs import configure_logging

    configure_logging()
    logging.getLogger().setLevel(level)
    quiet_request_lines(level)
    _settings = settings
    threading.Thread(target=_exit_with_parent, args=(os.getppid(),), daemon=True).start()


def _new_pool(workers: PageWorkers) -> Executor:
    return ProcessPoolExecutor(
        max_workers=workers.count,
        mp_context=mp.get_context("spawn"),
        initializer=_init_worker,
        initargs=(workers.settings, logging.getLogger().level),
    )


def _call[PageT, ResultT](work: Callable[[PageT], ResultT], page: PageT) -> ResultT:
    try:
        return work(page)
    except Exception as exc:
        try:
            pickle.loads(pickle.dumps(exc))
        except Exception:  # noqa: BLE001 - any failed round trip: the parent could not receive it
            raise PageWorkerLost(
                f"a page worker failed with an error that cannot reach the parent: {type(exc).__name__}"
            ) from None
        raise


def run_pages[PageT, ResultT](
    workers: PageWorkers,
    pages: Iterable[PageT],
    work: Callable[[PageT], ResultT],
    take: Callable[[ResultT], None],
) -> None:
    """Hand each page from `pages` (produced here, in the parent) to `work` in a worker
    process and give each result to `take`, in page order. The first error fails the pass
    with its own exception: a worker's errors surface in page order, an error of `pages`
    when it is raised; nothing is taken after it. A worker that dies or cannot start raises
    PageWorkerLost."""
    window = 2 * workers.count
    pending: deque[Future[Any]] = deque()
    with _new_pool(workers) as pool:
        try:
            for page in pages:
                if len(pending) >= window:
                    take(pending.popleft().result())
                try:
                    future = pool.submit(_call, work, page)
                except BrokenProcessPool:
                    raise
                except Exception as exc:  # a pool that cannot start a worker
                    raise PageWorkerLost("a page worker could not be started") from exc
                pending.append(future)
            while pending:
                take(pending.popleft().result())
        except BrokenProcessPool as exc:
            raise PageWorkerLost("a page worker process ended without a result") from exc
        finally:
            for future in pending:
                future.cancel()


def log_pass(action: str, collection: str, workers: PageWorkers, points: int, started: float) -> None:
    """The one line a fanned-out pass logs when it completes."""
    log.info(json.dumps({
        "action": action,
        "collection": collection,
        "workers": workers.count,
        "points": points,
        "seconds": round(time.monotonic() - started, 3),
    }))
