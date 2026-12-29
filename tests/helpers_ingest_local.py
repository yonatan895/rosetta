"""Shared builders and point-store doubles for the ingest unit suites.

Behavior pins stay in call arguments, never subclasses (docs/testing.md#shared-doubles-share-builders-pin-behavior).
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from qdrant_client import models

from rosetta.config import Settings
from rosetta.ingest.chunk import Chunk, make_chunk_id
from rosetta.ingest.ibm_pdf import ParsedDoc
from rosetta.ingest.publish import BuildAttempt


def settings(**overrides) -> Settings:
    kw = {"embed_mode": "hash", "_env_file": None}
    kw.update(overrides)
    return Settings(**kw)


def parsed_doc(doc_id="DOC1", sha="a" * 64, vendor="v", product="p", version="1") -> ParsedDoc:
    return ParsedDoc(
        path=Path("d.pdf"), sha256=sha, doc_id=doc_id, title="t",
        product=product, version=version, vendor=vendor, page_count=1,
    )


def chunks(doc_id="DOC1", n=3, tag="body", rev=None) -> list[Chunk]:
    """Chunks with ids from `rev` when given, else the legacy id shape; one chunk per page."""
    return [
        Chunk(
            chunk_id=make_chunk_id(rev, "H", i, 0) if rev is not None else f"{doc_id}-c{i:04d}",
            doc_id=doc_id, heading_path="H", page_start=i, page_label=str(i + 1),
            chunk_type="narrative", text=f"{tag} chunk {i}", message_ids=[],
            members=[], ordinal=i,
        )
        for i in range(n)
    ]


def build_attempt(alias: str, staging: str, gen_fp: str, corpus_fp: str, **fields) -> BuildAttempt:
    """A recorded build with only its required fields set, then `fields`."""
    return replace(BuildAttempt(
        alias=alias, staging=staging, gen_fp=gen_fp, corpus_fp=corpus_fp, build_id=str(uuid.uuid4()),
        previous=None, forced=True, retire_docs=None, retire_plan=None, dense_reuse=None,
        server_copy=False, uncopied=False, deferred_optimizers=None, unproven_carry=False,
    ), **fields)


def vectors(n):
    return [([0.1] * 4, ([1], [1.0])) for _ in range(n)]


def filter_match_value(filter_obj, key: str) -> str | None:
    """The MatchValue for `key` in a Filter/FilterSelector shape, or None."""
    filt = getattr(filter_obj, "filter", filter_obj)
    must = getattr(filt, "must", None) or []
    for cond in must:
        if getattr(cond, "key", None) == key:
            match = getattr(cond, "match", None)
            value = getattr(match, "value", None)
            if value is not None:
                return str(value)
    return None


def filter_doc_id(filter_obj) -> str | None:
    return filter_match_value(filter_obj, "doc_id")


def filter_match_any(filter_obj, key: str) -> set[str] | None:
    """The MatchAny values for `key` in a Filter/FilterSelector shape, or None."""
    filt = getattr(filter_obj, "filter", filter_obj)
    for cond in getattr(filt, "must", None) or []:
        if getattr(cond, "key", None) == key:
            values = getattr(getattr(cond, "match", None), "any", None)
            if values is not None:
                return {str(v) for v in values}
    return None


def _holds(payload: dict, cond) -> bool:
    """One keyword condition as the server decides it: a missing key matches nothing, a list
    matches by any element. Other conditions stay unmodelled and hold."""
    match = getattr(cond, "match", None)
    wanted = getattr(match, "any", None) or [getattr(match, "value", None)]
    if getattr(cond, "key", None) is None or wanted == [None]:
        return True
    stored = payload.get(cond.key)
    return any(v in wanted for v in (stored if isinstance(stored, list) else [stored]) if v is not None)


_WRITES = threading.RLock()  # documents are stored in parallel: one write at a time, as in the server


class PointStore:
    """Collection-keyed QdrantPoints double: aliases resolve first, pagination as the server.
    `exists=False` mirrors a server that answers every collection lookup."""

    def __init__(self, dim: int = 256, *, exists: bool = True) -> None:
        self.dim = dim
        self.exists = exists
        self.collections: dict[str, list] = {}
        self.aliases: dict[str, str] = {}
        self.upserts = 0
        self.upsert_calls: list[tuple[str, int]] = []
        self.deletes = 0
        self.created_collections: list[str] = []
        # Per-collection dense vector parameters (size, distance) where one differs from the
        # store's dim under cosine distance, as the server reports a collection's own.
        self.dense_params: dict[str, tuple[int, str]] = {}
        # Per-collection max_optimization_threads where an update set one (0 = optimizers off),
        # every update of it in order, and the status reported while indexes are owed.
        self.optimization_threads: dict[str, int] = {}
        self.optimizer_updates: list[tuple[str, object]] = []
        self.unbuilt: set[str] = set()

    @property
    def _points(self) -> dict[str, list]:
        return self.collections

    def _physical(self, name: str) -> str:
        return self.aliases.get(name, name)

    def _filtered(self, name: str, scroll_filter) -> list:
        must = getattr(scroll_filter, "must", None) or []
        must_not = getattr(scroll_filter, "must_not", None) or []
        return [p for p in self.points_for(name)
                if all(_holds(p.payload or {}, c) for c in must)
                and not any(_holds(p.payload or {}, c) for c in must_not)]

    def set_payload(self, collection, *, payload, points, wait=True):
        """As the server: the given keys only, on the points the filter names. The stored points
        are replaced, since a copied generation shares its point objects with its source."""
        chosen = {id(p) for p in self._filtered(collection, points)}
        stored = self.collections[self._physical(collection)]
        with _WRITES:
            stored[:] = [p.model_copy(update={"payload": {**(p.payload or {}), **payload}}) if id(p) in chosen else p
                         for p in stored]
        return SimpleNamespace()

    def points_for(self, name: str, *, doc_id=None, source_rev=None) -> list:
        return [
            p
            for p in self.collections.get(self._physical(name), [])
            if (doc_id is None or (p.payload or {}).get("doc_id") == doc_id)
            and (source_rev is None or (p.payload or {}).get("source_rev") == source_rev)
        ]

    def get_aliases(self):
        return SimpleNamespace(
            aliases=[
                SimpleNamespace(alias_name=a, collection_name=c)
                for a, c in sorted(self.aliases.items())
            ]
        )

    def collection_exists(self, name):
        return self.exists or name in self.collections

    def get_collection(self, name):
        size, distance = self.dense_params.get(self._physical(name), (self.dim, "Cosine"))
        return SimpleNamespace(
            config=SimpleNamespace(
                params=SimpleNamespace(
                    vectors={"dense": SimpleNamespace(size=size, distance=distance)},
                    shard_number=1,
                    replication_factor=1,
                ),
                optimizer_config=SimpleNamespace(
                    max_optimization_threads=self.optimization_threads.get(self._physical(name))),
            ),
            status=(models.CollectionStatus.YELLOW if self._physical(name) in self.unbuilt
                    else models.CollectionStatus.GREEN),
            points_count=len(self.collections.get(self._physical(name), [])),
        )

    def count(self, name, *, exact=True):
        assert exact, "the reported number of points is an estimate while a server optimizes"
        return SimpleNamespace(count=len(self.collections[self._physical(name)]))

    def create_collection(self, name, **kwargs):
        self.collections.setdefault(name, [])
        self.created_collections.append(name)
        return True

    def delete_collection(self, name):
        del self.collections[name]  # snapshots survive (server restore source)
        return True

    def create_payload_index(self, *a, **k):
        return SimpleNamespace()

    def update_collection(self, name, *, optimizers_config):
        """As the server: 0 turns the optimizers off, "auto" clears the number."""
        threads = optimizers_config.max_optimization_threads
        self.optimizer_updates.append((name, threads))
        if threads == models.MaxOptimizationThreadsSetting.AUTO:
            self.optimization_threads.pop(name, None)
        else:
            self.optimization_threads[name] = threads
        return True

    def scroll(self, collection, *, scroll_filter=None, limit=10, with_payload=None,
               with_vectors=False, offset=None):
        stored = self._filtered(collection, scroll_filter)
        start = int(offset) if offset is not None else 0
        page = stored[start : start + limit]
        nxt = str(start + limit) if start + limit < len(stored) else None
        return page, nxt

    def retrieve(self, collection, ids, *, with_payload=True, with_vectors=False):
        wanted = {str(i) for i in ids}
        return [
            SimpleNamespace(
                id=p.id,
                payload=p.payload,
                # Real client: no vector unless requested; always returning one hides a bug.
                vector=getattr(p, "vector", None) if with_vectors else None,
            )
            for p in self.collections.get(self._physical(collection), [])
            if str(p.id) in wanted
        ]

    def upsert(self, collection, *, points, wait=True):
        ids = {str(p.id) for p in points}
        with _WRITES:
            self.upserts += 1
            self.upsert_calls.append((collection, len(points)))
            # Upsert overwrites same-id points (manifest recommit, marker rewrite), as in Qdrant.
            stored = self.collections.setdefault(self._physical(collection), [])
            stored[:] = [*(p for p in stored if str(p.id) not in ids), *points]
        return SimpleNamespace()

    def delete(self, collection, *, points_selector, wait=True):
        physical = self._physical(collection)
        ids = getattr(points_selector, "points", None)
        if ids is not None:
            wanted = {str(i) for i in ids}
            with _WRITES:
                self.deletes += 1
                self.collections[physical] = [
                    p
                    for p in self.collections.get(physical, [])
                    if str(getattr(p, "id", None)) not in wanted
                ]
            return SimpleNamespace()
        doc_id = filter_doc_id(points_selector)
        rev = filter_match_value(points_selector, "source_rev")
        with _WRITES:
            self.deletes += 1
            self.collections[physical] = [
                p
                for p in self.collections.get(physical, [])
                if not (
                    (doc_id is None or (p.payload or {}).get("doc_id") == doc_id)
                    and (rev is None or (p.payload or {}).get("source_rev") == rev)
                )
            ]
        return SimpleNamespace()


def hash_settings(**overrides):
    base = {
        "_env_file": None,
        "embed_mode": "hash",
        "embed_model": None,
        "embed_model_revision": "",
        "dense_dim": None,
        "contextual_embed_enabled": False,
        "context_llm_model": None,
        "context_max_chars": 500,
        "bm25_model": "Qdrant/bm25",
        "bm25_weights_revision": "22b8d2af71a76161e18dd432d2cee0eefa66e412",
        "dense_query_prefix": "Q:",
    }
    base.update(overrides)
    return Settings(**base)
