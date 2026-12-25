"""Builder seam for the ingest suites, which assert on a fixed collection, not an alias.

Keeps `main()`, `_dispatch` and `_run_publish` real and replaces only `_run_publish_locked`, so
`_run_impl` builds the configured collection through a `_StagingBuild`; staging resolution,
verification and cutover belong to test_ingest_publish.py. The fixtures also parse in this process.
"""

from __future__ import annotations

import pickle
from concurrent.futures import Future

import pytest

from rosetta.ingest import run_ingest

# What _parse_one keeps per worker process.
WORKER_STATE = ("_worker_settings", "_worker_embedder", "_worker_context_client",
                "_worker_context_cache", "_worker_context_cache_path")


def parse_inline(monkeypatch) -> None:
    """The parse pool in this process: a spawned worker costs over a second of imports. A task and its
    result still cross as pickles and every pool starts with a fresh worker's module state. A test about
    the worker process itself takes a real one (tests/helpers_ingest_crash_worker.py)."""

    class InlinePool:
        def __init__(self, max_workers, mp_context, initializer, initargs):
            for name in WORKER_STATE:
                monkeypatch.setattr(run_ingest, name, None)

        def submit(self, fn, task):
            future: Future = Future()
            try:
                fn, task = pickle.loads(pickle.dumps((fn, task)))
                future.set_result(pickle.loads(pickle.dumps(fn(task))))
            except Exception as error:  # noqa: BLE001 — a worker's error travels in its future
                future.set_exception(error)
            return future

        def shutdown(self, wait=True):
            pass

    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor", InlinePool)


def use_staging_builder(monkeypatch) -> None:

    def build_configured_collection(
        src, progress, workers, settings, tracer, root, *, vendor, product, version,
        force_reingest, prewalked, retire_docs, rules_v, access, authorize_from_catalog=False,
    ):
        assert not retire_docs, "retirements are a publication contract: use test_ingest_publish"
        assert not authorize_from_catalog, "a retirement authority: use test_ingest_publish"
        return run_ingest._run_impl(
            src, progress, workers, None, False, settings, tracer, root,
            vendor=vendor, product=product, version=version, force_reingest=force_reingest,
            staging=run_ingest._StagingBuild(
                staging=settings.qdrant_collection,
                live=None,
                prewalked=prewalked,
                pending_removals=frozenset(),
                retire_plan={},
                resume_verified=False,
            ),
        )

    monkeypatch.setattr(run_ingest, "_run_publish_locked", build_configured_collection)


@pytest.fixture
def inline_parse(monkeypatch):
    parse_inline(monkeypatch)


@pytest.fixture
def staging_builder(monkeypatch):
    use_staging_builder(monkeypatch)
    parse_inline(monkeypatch)
