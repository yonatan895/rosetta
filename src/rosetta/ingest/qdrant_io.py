"""Qdrant I/O: collection setup, chunk upsert, revision delete, clone and alias swap.

Layout and load policy: docs/ingest.md section 8. Payload indexes exist before load.
"""

from __future__ import annotations

import inspect
import json
import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID
from weakref import WeakKeyDictionary

from qdrant_client import models

from rosetta.config import DenseQuantization, Settings, StagingSettings
from rosetta.ingest import stage_timing
from rosetta.ingest.chunk import Chunk
from rosetta.ingest.copy_passthrough import Passthrough, RawBatch, rest_remote
from rosetta.ingest.page_workers import PageWorkers, log_pass
from rosetta.ingest.rules_version import extraction_rules_version
from rosetta.ports import BM25_HEADINGS, QdrantPoints, QdrantReader, SparseVector

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    # Annotation-only: ibm_pdf loads PyMuPDF, which the serving agent must not import.
    from rosetta.ingest.ibm_pdf import ParsedDoc

log = logging.getLogger("ingest")

HNSW_M = 16
HNSW_EF_CONSTRUCT = 128

_KEYWORD_INDEXES = ("vendor", "product", "version", "doc_id", "chunk_type", "message_ids", "members", "system_codes", "sha256", "source_rev", "access_label")
# The full-text index the dotted-name phrase match reads (INGEST_TEXT_PHRASE_INDEX_ENABLED,
# docs/ingest.md section 8): word tokens, lower case, positions for phrases, held on disk.
# Built from the stored text alone: no re-embed, no point changes.
TEXT_PHRASE_FIELD = "text"
TEXT_PHRASE_INDEX = models.TextIndexParams(
    type=models.TextIndexType.TEXT,
    tokenizer=models.TokenizerType.WORD,
    lowercase=True,
    phrase_matching=True,
    memory=models.Memory.COLD,
)


def scroll_all_points(
    client: QdrantReader,
    collection: str,
    *,
    scroll_filter: models.Filter | None,
    with_payload: bool | list[str],
    page_size: int,
) -> list[models.Record]:
    """Page through scroll to exhaustion; never cap at a fixed count (a truncated scan
    would miss revisions or markers and mis-target deletes)."""
    gathered: list[models.Record] = []
    offset: int | str | UUID | None = None
    while True:
        page, offset = client.scroll(
            collection,
            scroll_filter=scroll_filter,
            limit=page_size,
            with_payload=with_payload,
            offset=offset,
        )
        gathered.extend(page)
        if offset is None or not page:
            break
    return gathered


# The REST remote each client writes through with direct writes on, or None (decided once per
# client; docs/ingest.md#direct-writes).
_direct_remotes: WeakKeyDictionary[object, Any] = WeakKeyDictionary()
_DIRECT_UPSERT_PARAMS = frozenset({"collection_name", "points", "wait"})


def _direct_remote_of(client: object) -> Any | None:
    """`client`'s REST remote when its upsert takes the arguments QdrantClient.upsert passes it;
    else None, with one log line naming the reason: `client` (local mode, gRPC, a test double)
    or `pin` (the pinned client's internals are not where they were). Never raises."""
    try:
        remote = rest_remote(client)
        reason = "client" if remote is None else None
        if remote is not None and not inspect.signature(remote.upsert).parameters.keys() >= _DIRECT_UPSERT_PARAMS:
            remote, reason = None, "pin"
    except Exception:  # noqa: BLE001 - a moved internal falls back, never fails a publish
        remote, reason = None, "pin"
    if reason is not None:
        log.info(json.dumps({"action": "direct_writes", "result": "client_upsert", "reason": reason}))
    return remote


def _direct_remote(client: object) -> Any | None:
    try:
        return _direct_remotes[client]
    except KeyError:
        remote = _direct_remotes[client] = _direct_remote_of(client)
        return remote
    except TypeError:  # not weak-referenceable (a test double): decided per call
        return _direct_remote_of(client)


def upsert_points(
    client: QdrantPoints, collection: str, points: list[models.PointStruct], *, wait: bool,
    direct: bool = False,
) -> None:
    """`client.upsert(collection, points=points, wait=wait)`. With `direct` (site key
    INGEST_DIRECT_WRITES, docs/ingest.md#direct-writes) the same call goes to the client's REST
    remote, which QdrantClient.upsert calls after its local-inference inspection (a walk over every
    vector value looking for documents to embed, which ingest never sends): the same request,
    acknowledgement and errors, without the walk. A client without that remote writes with
    client.upsert, after one log line."""
    remote = _direct_remote(client) if direct else None
    if remote is None:
        client.upsert(collection, points=points, wait=wait)
    else:
        remote.upsert(collection_name=collection, points=points, wait=wait)


class DimMismatchError(RuntimeError):
    """Existing collection vector size does not match DENSE_DIM."""


class CollectionPolicyMismatchError(RuntimeError):
    """Existing collection distribution does not match the selected policy."""


_POLICY_ATTRS = (
    ("shard_number", "shard_number"),
    ("replication_factor", "replication_factor"),
    ("write_consistency_factor", "write_consistency_factor"),
)


def check_collection_distribution(
    client: QdrantReader, collection: str, settings: Settings
) -> None:
    """Fail closed when an explicitly selected distribution policy differs from the live
    collection; never recreates. Unset policy and unreadable (None) live values pass."""
    policy = settings.collection_distribution_kwargs()
    if not policy:
        return
    params = client.get_collection(collection).config.params
    for kwarg, attr in _POLICY_ATTRS:
        if kwarg not in policy:
            continue
        live = getattr(params, attr, None)
        if live is None or live == policy[kwarg]:
            continue
        raise CollectionPolicyMismatchError(
            f"Collection '{collection}' {attr} is {live}, selected policy wants "
            f"{policy[kwarg]}. Refusing to run against a mismatched generation: "
            "migrate with a snapshot-gated replica operation (issue #360) or "
            "align the policy — never auto-recreate a populated collection."
        )


DEFAULT_DENSE_QUANTIZATION: DenseQuantization = "scalar_int8"


def _quantization_config(form: DenseQuantization) -> models.QuantizationConfig:
    if form == "turboquant_bits4":
        # Half the quantized copy of INT8; the float32 originals stay on disk for rescore.
        return models.TurboQuantization(
            turbo=models.TurboQuantQuantizationConfig(
                bits=models.TurboQuantBitSize.BITS4, always_ram=True
            )
        )
    if form != "scalar_int8":
        raise ValueError(f"unknown dense quantization {form!r}")
    return models.ScalarQuantization(
        scalar=models.ScalarQuantizationConfig(
            type=models.ScalarType.INT8, quantile=0.99, always_ram=True
        )
    )


def _dense_params(
    dim: int, quantization: DenseQuantization = DEFAULT_DENSE_QUANTIZATION
) -> models.VectorParams:
    return models.VectorParams(
        size=dim,
        distance=models.Distance.COSINE,
        on_disk=True,
        hnsw_config=models.HnswConfigDiff(m=HNSW_M, ef_construct=HNSW_EF_CONSTRUCT),
        quantization_config=_quantization_config(quantization),
    )


def dense_quantization_form(client: QdrantReader, collection: str) -> DenseQuantization | None:
    """The dense quantization the server reports for `collection`: scalar_int8, turboquant_bits4,
    or None for any other form or an unreadable config (display and drift only, never raises)."""
    try:
        info = client.get_collection(collection)
    except Exception:  # noqa: BLE001 - an unknown form never triggers a build
        return None
    return dense_quantization_form_of(info)


def dense_quantization_form_of(info: object) -> DenseQuantization | None:
    """`dense_quantization_form` of a collection description already read (None reads as None)."""
    try:
        params = info.config.params  # type: ignore[attr-defined]
        vectors = params.vectors
        dense = vectors.get("dense") if isinstance(vectors, dict) else vectors
        config = getattr(dense, "quantization_config", None)
    except Exception:  # noqa: BLE001 - an unknown form never triggers a build
        return None
    if isinstance(config, models.ScalarQuantization) and config.scalar.type == models.ScalarType.INT8:
        return "scalar_int8"
    if isinstance(config, models.TurboQuantization) and config.turbo.bits == models.TurboQuantBitSize.BITS4:
        return "turboquant_bits4"
    return None


def optimizers_off_in(info: object) -> bool:
    """Whether a collection description already read says its optimizers are off; False for
    None or a description without the number (it decides nothing then, never raises)."""
    config = getattr(getattr(info, "config", None), "optimizer_config", None)
    return getattr(config, "max_optimization_threads", None) == 0


def optimization_threads(client: QdrantReader, collection: str) -> int | None:
    """`collection`'s own `max_optimization_threads` as the server reports it: 0 when its
    optimizers are off, None when the collection sets no number."""
    return client.get_collection(collection).config.optimizer_config.max_optimization_threads


def set_optimization_threads(client: QdrantPoints, collection: str, threads: int | None) -> None:
    """Set `collection`'s `max_optimization_threads`: 0 turns its optimizers off; None sends
    "auto", which the server stores, and reports, as no number. Raises unless the server accepts."""
    value = models.MaxOptimizationThreadsSetting.AUTO if threads is None else threads
    if not client.update_collection(
        collection, optimizers_config=models.OptimizersConfigDiff(max_optimization_threads=value)
    ):
        raise RuntimeError(f"optimizer configuration of {collection!r} was not accepted.")


def collection_vector_configs(
    dim: int, quantization: DenseQuantization = DEFAULT_DENSE_QUANTIZATION
) -> tuple[dict[str, models.VectorParams], dict[str, models.SparseVectorParams]]:
    """Dense + BM25 configs shared by corpus and completion collections so they cannot drift;
    only a data collection passes the selected dense quantization (controls keep INT8). The server
    counts documents and document frequencies per vector name, so the second word vector leaves
    every `bm25` score as it is (docs/ingest.md#heading-entries)."""
    return {"dense": _dense_params(dim, quantization)}, {
        name: models.SparseVectorParams(
            modifier=models.Modifier.IDF, index=models.SparseIndexParams(on_disk=True)
        )
        for name in ("bm25", BM25_HEADINGS)
    }


def ensure_payload_indexes(client: QdrantPoints, collection: str, *, text_phrase: bool = False) -> None:
    for field in _KEYWORD_INDEXES:
        client.create_payload_index(
            collection, field_name=field, field_schema=models.PayloadSchemaType.KEYWORD
        )
    client.create_payload_index(
        collection, field_name="page_start", field_schema=models.PayloadSchemaType.INTEGER
    )
    # The answer path's reading window filters on it (docs/agent.md#reading-window).
    client.create_payload_index(
        collection, field_name="reading_position", field_schema=models.PayloadSchemaType.INTEGER
    )
    if text_phrase:
        client.create_payload_index(
            collection, field_name=TEXT_PHRASE_FIELD, field_schema=TEXT_PHRASE_INDEX
        )


TextPhraseIndexState = Literal["present", "absent", "unknown"]


def text_phrase_index_state(client: QdrantReader, collection: str) -> TextPhraseIndexState:
    """The phrase index as the collection's server config reports it: `present` (a
    phrase-enabled full-text index on the stored text), `absent` (a readable schema that
    holds this release's keyword indexes and nothing on the text), else `unknown` (an
    unreadable config, a schema without the keyword indexes, as local mode reports, or a
    text index of other parameters). Only `absent` ever starts a build."""
    try:
        schema = client.get_collection(collection).payload_schema
    except Exception:  # noqa: BLE001 - an unreadable config never triggers a build
        return "unknown"
    return text_phrase_index_state_of(schema)


def text_phrase_index_state_of(schema: object) -> TextPhraseIndexState:
    """`text_phrase_index_state` of a payload schema already read (the agent reads it with
    its own async client for the name sweep)."""
    if not isinstance(schema, dict) or not set(_KEYWORD_INDEXES) <= set(schema):
        return "unknown"
    index = schema.get(TEXT_PHRASE_FIELD)
    if index is None:
        return "absent"
    params = getattr(index, "params", None)
    if (
        getattr(index, "data_type", None) == models.PayloadSchemaType.TEXT
        and isinstance(params, models.TextIndexParams)
        and bool(params.phrase_matching)
    ):
        return "present"
    return "unknown"


def ensure_collection(client: QdrantPoints, settings: Settings) -> None:
    """Create collection + payload indexes if missing; verify dim if present."""
    dim = settings.require_dense_dim()
    collection = settings.qdrant_collection

    if client.collection_exists(collection):
        info = client.get_collection(collection)
        dense_cfg = info.config.params.vectors
        if isinstance(dense_cfg, dict):
            actual = dense_cfg.get("dense")
            actual_size = actual.size if actual is not None else None
        else:
            actual_size = dense_cfg.size if dense_cfg is not None else None
        if actual_size != dim:
            raise DimMismatchError(
                f"Collection '{collection}' dense dim is {actual_size}, DENSE_DIM={dim}. "
                "Recreate the collection or fix DENSE_DIM."
            )
        check_collection_distribution(client, collection, settings)
        # Pre-existing collections need the indexes too: unindexed filters become scans.
        ensure_payload_indexes(client, collection, text_phrase=settings.ingest_text_phrase_index_enabled)
        return

    vectors_config, sparse_vectors_config = collection_vector_configs(dim, settings.dense_quantization)
    client.create_collection(
        collection,
        vectors_config=vectors_config,
        sparse_vectors_config=sparse_vectors_config,
        on_disk_payload=True,
        **settings.collection_distribution_kwargs(),
    )
    ensure_payload_indexes(client, collection, text_phrase=settings.ingest_text_phrase_index_enabled)


def stored_doc_revisions(
    client: QdrantReader, settings: Settings, doc_id: str
) -> set[str | None]:
    """Distinct `source_rev` values stored under doc_id (None for unstamped legacy points);
    the empty set means absent."""
    revisions: set[str | None] = set()
    for p in scroll_all_points(
        client,
        settings.qdrant_collection,
        scroll_filter=models.Filter(
            must=[models.FieldCondition(key="doc_id", match=models.MatchValue(value=doc_id))]
        ),
        with_payload=["source_rev"],
        page_size=settings.ingest_scan_page_size,
    ):
        revisions.add((p.payload or {}).get("source_rev"))
    return revisions


def stored_rules_version(client: QdrantReader, settings: Settings) -> str | None:
    """Stored `rules_v`: None for an EMPTY collection, "" for points that predate
    versioning (a mismatch, never a pass)."""
    points, _ = client.scroll(
        settings.qdrant_collection,
        limit=1,
        with_payload=["rules_v"],
    )
    if not points:
        return None
    return str((points[0].payload or {}).get("rules_v") or "")


def delete_by_revision(client: QdrantPoints, settings: StagingSettings, source_rev: str) -> None:
    """Delete exactly one source revision's points; other revisions stay untouched."""
    client.delete(
        settings.qdrant_collection,
        points_selector=models.FilterSelector(
            filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="source_rev", match=models.MatchValue(value=source_rev)
                    )
                ]
            )
        ),
        wait=True,
    )


def live_collection_from(
    alias: str, alias_target: str | None, target_exists: bool
) -> tuple[str | None, bool]:
    """Shared alias decision (sync ingest + async serving): (physical, legacy). A dangling
    alias resolves as absent so a fresh staging can be published over it."""
    if alias_target is not None:
        return (alias_target, False) if target_exists else (None, False)
    return (alias, True) if target_exists else (None, False)


def resolve_live_collection(client: QdrantReader, settings: Settings) -> tuple[str | None, bool]:
    """(physical, legacy) behind the alias: (None, False) on first publish; legacy=True
    for a physical collection squatting on the alias name, which callers refuse."""
    alias = settings.qdrant_collection
    target = next(
        (
            desc.collection_name
            for desc in client.get_aliases().aliases
            if desc.alias_name == alias
        ),
        None,
    )
    candidate = target if target is not None else alias
    return live_collection_from(alias, target, client.collection_exists(candidate))


def snapshot_collection(client: QdrantPoints, collection: str) -> str:
    """Server-side snapshot; returns its name. Ingest runs never delete one; only the operator
    disposal commands do."""
    snap = client.create_snapshot(collection, wait=True)
    if snap is None or not snap.name:
        raise RuntimeError(f"snapshot of {collection!r} returned no name — refusing to proceed.")
    return snap.name


def _point_ids(client: QdrantReader, settings: Settings, collection: str) -> set[str]:
    return {str(p.id) for p in scroll_all_points(
        client, collection, scroll_filter=None, with_payload=False,
        page_size=settings.ingest_scan_page_size)}


def _records_to_points(
    page: list[models.Record], want: set[str]
) -> list[models.PointStruct]:
    points: list[models.PointStruct] = []
    for record in page:
        want.add(str(record.id))
        vector = getattr(record, "vector", None)
        named: dict[str, Any] = dict(vector) if isinstance(vector, dict) else {}
        points.append(models.PointStruct(id=record.id, vector=named, payload=record.payload))
    return points


# Worst-case REST JSON bytes: a float64 shortest repr is at most 24 chars
# ("-2.2250738585072014e-308") + separator; a sparse u32 index at most 10 + separator.
_FLOAT_JSON_BOUND = 25
_INDEX_JSON_BOUND = 11
_POINT_JSON_OVERHEAD = 256
_REQUEST_JSON_OVERHEAD = 1024


class PointTooLargeError(RuntimeError):
    """One point's estimated request size exceeds the copy request budget."""


def _vector_json_bound(vector: Any) -> int:
    if isinstance(vector, models.SparseVector):
        return 32 + len(vector.indices) * _INDEX_JSON_BOUND + len(vector.values) * _FLOAT_JSON_BOUND
    if isinstance(vector, dict):
        return 2 + sum(
            len(json.dumps(str(name))) + 2 + _vector_json_bound(value)
            for name, value in vector.items()
        )
    if isinstance(vector, list):
        if vector and isinstance(vector[0], (list, dict)):
            return 2 + sum(_vector_json_bound(value) + 1 for value in vector)
        return 2 + len(vector) * _FLOAT_JSON_BOUND
    return _FLOAT_JSON_BOUND


def estimate_point_bytes(point: models.PointStruct) -> int:
    """Upper bound on one point's upsert JSON bytes: worst-case vector formatting plus the
    payload serialized as the REST transport does (json.dumps formats some floats shorter)."""
    payload = (
        len(point.model_dump_json(include={"payload"}, by_alias=True, exclude_none=True).encode("utf-8"))
        if point.payload
        else 4
    )
    return _POINT_JSON_OVERHEAD + _vector_json_bound(point.vector) + payload


def byte_bounded_batches(
    points: list[models.PointStruct], budget: int
) -> list[list[models.PointStruct]]:
    """Split points, in order, into batches within budget bytes; raises PointTooLargeError
    before returning when a single point cannot fit."""
    batches: list[list[models.PointStruct]] = []
    batch: list[models.PointStruct] = []
    size = _REQUEST_JSON_OVERHEAD
    for point in points:
        need = estimate_point_bytes(point)
        if _REQUEST_JSON_OVERHEAD + need > budget:
            raise PointTooLargeError(
                f"point {point.id} needs an estimated {need} request bytes, over the "
                f"{budget}-byte copy request budget (ingest_copy_request_bytes) — "
                "refusing to copy without it."
            )
        if batch and size + need > budget:
            batches.append(batch)
            batch, size = [], _REQUEST_JSON_OVERHEAD
        batch.append(point)
        size += need
    if batch:
        batches.append(batch)
    return batches


# A write batch of the copy: decoded points, or the server's own bytes of them (passthrough).
type _CopyBatch = list[models.PointStruct] | RawBatch


@dataclass(frozen=True)
class _RawRead:
    """A page the copy passthrough read: its point ids, its write batches and the next offset."""

    ids: list[str]
    batches: list[RawBatch]
    next_offset: int | str | None

    def __len__(self) -> int:
        return len(self.ids)


def _passthrough_read(
    passthrough: Passthrough | None,
    read: Callable[[Passthrough], Any],
    budget: int,
    calls: stage_timing.StepClock,
) -> _RawRead | None:
    """A page read by the copy passthrough, as write batches under budget; None when the
    passthrough is off or has fallen back, or falls back on this page (the caller then reads
    the page with its decoded call, which refuses a point too large for one request). Counts
    the passthrough's fallback in calls' passthrough_fallbacks once."""
    if passthrough is None:
        return None
    raw = None
    if passthrough.reason is None:
        with calls.call("read"):
            page = read(passthrough)
        batches = None if page is None else page.batches(budget)
        if page is not None and batches is None:
            passthrough.fall_back("size")
        elif page is not None and batches is not None:
            raw = _RawRead(page.ids, batches, page.next_offset)
    calls.tally("passthrough_fallbacks", passthrough.take_fallback())
    return raw


def _page_batches(page: list[models.Record] | _RawRead, want: set[str], budget: int) -> list[_CopyBatch]:
    """The write batches of a page read by scroll; its ids join want."""
    if isinstance(page, _RawRead):
        want.update(page.ids)
        return list(page.batches)
    return list(byte_bounded_batches(_records_to_points(page, want), budget))


def _scroll_page(
    client: QdrantPoints,
    passthrough: Passthrough | None,
    settings: Settings,
    src: str,
    offset: int | str | UUID | None,
    calls: stage_timing.StepClock,
) -> tuple[list[models.Record] | _RawRead, int | str | UUID | None]:
    """One page of src with payload and vectors from offset, and the next offset: through the
    copy passthrough while it holds, else by the client's scroll."""
    limit = settings.ingest_scan_page_size
    raw = _passthrough_read(
        passthrough,
        lambda through: through.scroll(
            src, limit=limit, offset=str(offset) if isinstance(offset, UUID) else offset),
        settings.ingest_copy_request_bytes,
        calls,
    )
    if raw is not None:
        return raw, raw.next_offset
    with calls.call("read"):
        page, next_offset = client.scroll(
            src,
            limit=limit,
            with_payload=True,
            with_vectors=True,
            offset=offset,
        )
    return page, next_offset


def _write(
    client: QdrantPoints, passthrough: Passthrough | None, dst: str, batch: _CopyBatch, *, wait: bool,
    direct: bool = False,
) -> None:
    if isinstance(batch, RawBatch):
        if passthrough is None:
            raise RuntimeError("a passthrough batch without its passthrough")
        passthrough.upsert(dst, batch, wait=wait)
    else:
        upsert_points(client, dst, batch, wait=wait, direct=direct)


def _upsert_each(
    client: QdrantPoints, dst: str, batches: list[_CopyBatch], passthrough: Passthrough | None = None,
    direct: bool = False,
) -> stage_timing.StepClock:
    """Upsert each batch with wait=True; returns the seconds and count of those writes."""
    calls = stage_timing.StepClock()
    for batch in batches:
        with calls.call("write"):
            _write(client, passthrough, dst, batch, wait=True, direct=direct)
    return calls


# A copy worker's passthrough, kept for the worker's client (its fallback holds for the pass).
_worker_passthrough: tuple[object, Passthrough] | None = None


def _copy_page(
    page: tuple[str, str, list[Any], int, bool, bool],
) -> tuple[list[str], stage_timing.StepClock]:
    """Worker half of a fanned-out copy: retrieve one page of src ids with payload and vectors,
    upsert them to dst in byte-bounded batches with wait=True; returns the ids written and the
    seconds and count of its reads and writes. With the copy passthrough on (the page's last
    item but one) the page moves as the server's bytes while the passthrough holds; the last item
    is the direct-writes key."""
    from rosetta.ingest import page_workers

    global _worker_passthrough
    src, dst, ids, budget, passthrough_on, direct = page
    client = page_workers.worker_client()
    calls = stage_timing.StepClock()
    passthrough = None
    if passthrough_on:
        if _worker_passthrough is None or _worker_passthrough[0] is not client:
            _worker_passthrough = (client, Passthrough.of(client))
        passthrough = _worker_passthrough[1]
    raw = _passthrough_read(passthrough, lambda through: through.retrieve(src, ids), budget, calls)
    if raw is not None:
        calls.merge(_upsert_each(client, dst, list(raw.batches), passthrough, direct))
        return sorted(raw.ids), calls
    with calls.call("read"):
        records = client.retrieve(src, ids, with_payload=True, with_vectors=True)
    written: set[str] = set()
    calls.merge(
        _upsert_each(client, dst, list(byte_bounded_batches(_records_to_points(records, written), budget)),
                     direct=direct)
    )
    return sorted(written), calls


def _fanned_copy(
    client: QdrantPoints,
    settings: Settings,
    src: str,
    dst: str,
    workers: PageWorkers,
    calls: stage_timing.StepClock,
) -> tuple[set[str], int]:
    """The copy's pages done by worker processes: (expected id set, points written). The
    parent's ids-only scroll of src is the expected set, never what the workers report, so a
    short retrieve fails verification. The parent's scrolls and each worker's reads and
    writes add to `calls`."""
    from rosetta.ingest.page_workers import run_pages

    want: set[str] = set()
    written = 0

    def pages() -> Iterator[tuple[str, str, list[Any], int, bool, bool]]:
        offset: int | str | UUID | None = None
        while True:
            with calls.call("read"):
                page, offset = client.scroll(
                    src,
                    limit=settings.ingest_scan_page_size,
                    with_payload=False,
                    with_vectors=False,
                    offset=offset,
                )
            ids = [record.id for record in page]
            want.update(str(point_id) for point_id in ids)
            if ids:
                yield (src, dst, ids, settings.ingest_copy_request_bytes, settings.ingest_copy_passthrough,
                       settings.ingest_direct_writes)
            if offset is None or not page:
                return

    def take(result: tuple[list[str], stage_timing.StepClock]) -> None:
        nonlocal written
        ids, page_calls = result
        written += len(ids)
        calls.merge(page_calls)

    run_pages(workers, pages(), _copy_page, take)
    return want, written


# The step a publication runs before the first point of a bulk copy is written into its
# staging data collection (docs/ingest.md#deferred-optimizers). The copy is reached through
# several callers (the staging copy, its points-API fallbacks, the finishing of an interrupted
# copy), so the publisher registers the step here for its one collection; a copy into any other
# collection, the control copy included, runs nothing.
_BEFORE_FILL: ContextVar[tuple[str, Callable[[], None]] | None] = ContextVar("before_fill", default=None)


@contextmanager
def before_fill_scope() -> Iterator[None]:
    """A publication's lifetime for `before_fill`: whatever it registered is gone at exit,
    however the publication ends."""
    token = _BEFORE_FILL.set(None)
    try:
        yield
    finally:
        _BEFORE_FILL.reset(token)


def before_fill(collection: str, step: Callable[[], None] | None) -> None:
    """Inside `before_fill_scope`: run `step` before every bulk copy into `collection` writes
    its first point (None registers nothing)."""
    _BEFORE_FILL.set((collection, step) if step is not None else None)


def _run_before_fill(dst: str) -> None:
    registered = _BEFORE_FILL.get()
    if registered is not None and registered[0] == dst:
        registered[1]()


def _create_payload_indexes(client: QdrantPoints, info: Any, dst: str) -> None:
    for field, index in sorted((getattr(info, "payload_schema", None) or {}).items()):
        # A full-text index keeps its tokenizer and phrase setting; any other index is
        # recreated from its type, as before.
        schema = (
            index.params
            if index.data_type == models.PayloadSchemaType.TEXT and index.params is not None
            else index.data_type
        )
        client.create_payload_index(dst, field_name=field, field_schema=schema)


def _copy_points(
    client: QdrantPoints, settings: Settings, src: str, dst: str, streams: int
) -> tuple[set[str], int, PageWorkers, float]:
    """Upsert every src point into dst; returns (src ids, points written by workers, the
    workers, start time). Ids are kept, so a repeated copy rewrites the same points. Adds the
    summed seconds and count of its reads of src and its writes to dst to the open stage
    (docs/ingest.md#stage-timing); with streams over 1 they overlap, so their sum can exceed
    the stage's wall time. Runs the publisher's `before_fill` step for dst first."""
    _run_before_fill(dst)
    offset: int | str | UUID | None = None
    want: set[str] = set()
    # wait=False pipelining only on an explicit 1/1/1 policy: errors of wait=False batches go
    # unseen and a final wait=True syncs only its own shard, so other targets wait per batch.
    single_shard_unreplicated = (
        settings.qdrant_shard_number,
        settings.qdrant_replication_factor,
        settings.qdrant_write_consistency_factor,
    ) == (1, 1, 1)
    budget = settings.ingest_copy_request_bytes
    started = time.monotonic()
    workers = PageWorkers(settings, streams)
    written = 0
    calls = stage_timing.StepClock()
    # The parent's passthrough (docs/ingest.md#copy-passthrough); copy streams build their own.
    passthrough = Passthrough.of(client) if settings.ingest_copy_passthrough and streams <= 1 else None
    direct = settings.ingest_direct_writes
    if streams > 1:
        want, written = _fanned_copy(client, settings, src, dst, workers, calls)
    elif single_shard_unreplicated:
        pending_async = False
        last_batch: _CopyBatch | None = None
        while True:
            page, offset = _scroll_page(client, passthrough, settings, src, offset, calls)
            if page:
                batches = _page_batches(page, want, budget)
                for index, batch in enumerate(batches):
                    is_last = offset is None and index == len(batches) - 1
                    with calls.call("write"):
                        _write(client, passthrough, dst, batch, wait=is_last, direct=direct)
                    pending_async = not is_last
                    last_batch = batch
            if offset is None or not page:
                break
        if pending_async and last_batch is not None:
            tail: _CopyBatch = last_batch.tail() if isinstance(last_batch, RawBatch) else [last_batch[-1]]
            with calls.call("write"):
                _write(client, passthrough, dst, tail, wait=True, direct=direct)
    else:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending: Future[Any] | None = None
            while True:
                page, offset = _scroll_page(client, passthrough, settings, src, offset, calls)
                if pending is not None:
                    calls.merge(pending.result())
                    pending = None
                if page:
                    batches = _page_batches(page, want, budget)
                    pending = pool.submit(_upsert_each, client, dst, batches, passthrough, direct)
                if offset is None or not page:
                    break
            if pending is not None:
                calls.merge(pending.result())
    stage_timing.count(
        read_seconds=calls.seconds.get("read", 0.0),
        write_seconds=calls.seconds.get("write", 0.0),
        read_requests=calls.counts.get("read_requests", 0),
        write_requests=calls.counts.get("write_requests", 0),
    )
    if settings.ingest_copy_passthrough:
        stage_timing.count(passthrough_fallbacks=calls.counts.get("passthrough_fallbacks", 0))
    return want, written, workers, started


def _read_back(client: QdrantPoints, settings: Settings, dst: str, want: set[str]) -> set[str]:
    """dst's point ids after a copy, timed as the open stage's readback_seconds; counts the
    points copied (the staging copy and its control copy count apart: points, control_points)."""
    with stage_timing.timed("readback_seconds"):
        got = _point_ids(client, settings, dst)
    stage_timing.count(**{"control_points" if dst.endswith("__completions") else "points": len(want)})
    return got


def clone_collection(
    client: QdrantPoints,
    settings: Settings,
    src: str,
    dst: str,
    *,
    quantization: DenseQuantization = DEFAULT_DENSE_QUANTIZATION,
    streams: int = 1,
) -> None:
    """Copy src -> dst (dst must not exist) via scroll/upsert, covering every shard, in
    byte-bounded requests (a page of 4096-dim points can exceed the server request limit);
    raises unless dst then holds exactly src's point ids. dst is created with
    `quantization`, whatever src's form; the stored float32 vectors copy unchanged.
    `streams` over 1 copies the pages in that many processes (docs/ingest.md#page-workers)."""
    create_copy_target(client, settings, src, dst, quantization=quantization)
    fill_copy_target(client, settings, src, dst, streams=streams)


def create_copy_target(
    client: QdrantPoints, settings: Settings, src: str, dst: str, *, quantization: DenseQuantization
) -> None:
    """The first half of `clone_collection`: dst (must not exist) created in `quantization`
    with the selected policy and src's payload indexes. Copies no point."""
    if client.collection_exists(dst):
        raise RuntimeError(f"copy target {dst!r} already exists — refusing to copy into it.")
    info = client.get_collection(src)
    vectors = info.config.params.vectors
    dense = vectors.get("dense") if isinstance(vectors, dict) else None
    if dense is None:
        raise RuntimeError(f"copy source {src!r} has no named dense vector — refusing to copy it.")
    vectors_config, sparse_vectors_config = collection_vector_configs(dense.size, quantization)
    client.create_collection(
        dst,
        vectors_config=vectors_config,
        sparse_vectors_config=sparse_vectors_config,
        on_disk_payload=True,
        **settings.collection_distribution_kwargs(),
    )
    _create_payload_indexes(client, info, dst)


def fill_copy_target(
    client: QdrantPoints, settings: Settings, src: str, dst: str, *, streams: int = 1
) -> None:
    """The second half of `clone_collection`: every src point upserted into the dst
    `create_copy_target` made; raises unless dst then holds exactly src's point ids."""
    want, written, workers, started = _copy_points(client, settings, src, dst, streams)
    got = _read_back(client, settings, dst, want)
    if got != want:
        raise RuntimeError(
            f"copy {src!r} -> {dst!r} unverified: {len(got)} of {len(want)} point ids match "
            "the source — refusing to publish from it."
        )
    if streams > 1:
        log_pass("copy", dst, workers, written, started)


def finish_copy(
    client: QdrantPoints, settings: Settings, src: str, dst: str, *, streams: int = 1
) -> bool:
    """Complete, in place, a `clone_collection` of src into dst that stopped part way: add
    src's payload indexes (one dst already has stays as it is), then upsert every src point
    again (same ids, so a point the stopped copy wrote is rewritten with the same content).
    True when dst then holds exactly src's point ids. Never creates or deletes a collection
    and never raises for a mismatch: the caller's carry guard decides what dst is worth."""
    _create_payload_indexes(client, client.get_collection(src), dst)
    want, written, workers, started = _copy_points(client, settings, src, dst, streams)
    if streams > 1:
        log_pass("copy", dst, workers, written, started)
    return _read_back(client, settings, dst, want) == want

def swap_alias_to(
    client: QdrantPoints, settings: Settings, new_physical: str, old_physical: str | None,
    *, build_id: str | None = None,
) -> dict[str, str | None]:
    """Point the alias at new_physical in one atomic call; the old one is kept plus a safety
    snapshot. Alias updates are not compare-and-swap, so the alias is re-read just before
    the call and the swap refuses unless it still resolves to `old_physical`. The re-read only
    narrows the race; the publish target lock is the primary control."""
    alias = settings.qdrant_collection
    from rosetta.ingest.build import build_aliases

    observed = {item.alias_name: item.collection_name for item in client.get_aliases().aliases}
    immutable = build_aliases(alias, build_id) if build_id is not None else ()
    if any(name in observed for name in immutable):
        raise RuntimeError("immutable build alias already exists; refusing to rebind it")
    safety_snapshot: str | None = None
    if old_physical is not None:
        with stage_timing.stage("snapshot", collection=old_physical):
            safety_snapshot = snapshot_collection(client, old_physical)
    # Re-read: a dangling alias still occupies the name and needs the delete half.
    current = next(
        (d.collection_name for d in client.get_aliases().aliases if d.alias_name == alias), None
    )
    alias_exists = current is not None
    resolved, _ = live_collection_from(
        alias, current, client.collection_exists(current if current is not None else alias)
    )
    if current is None and resolved is not None:
        resolved = None  # a squatting physical is refused upstream; not a predecessor
    if resolved != old_physical:
        raise RuntimeError(
            f"live target moved during publication ({old_physical!r} -> {resolved!r}): "
            "another publisher cut over first — alias untouched, retry against the "
            "current live generation."
        )
    ops: list[models.CreateAliasOperation | models.DeleteAliasOperation] = []
    if alias_exists:
        ops.append(models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=alias)))
    ops.append(
        models.CreateAliasOperation(
            create_alias=models.CreateAlias(collection_name=new_physical, alias_name=alias)
        )
    )
    if immutable:
        for name, target in zip(immutable, (new_physical, new_physical + "__completions"), strict=True):
            ops.append(models.CreateAliasOperation(
                create_alias=models.CreateAlias(collection_name=target, alias_name=name)
            ))
    with stage_timing.stage("swap", collection=new_physical):
        if not client.update_collection_aliases(ops):
            raise RuntimeError(
                f"alias swap {alias!r} -> {new_physical!r} rejected — previous generation still live."
            )
    return {
        "alias": alias,
        "physical": new_physical,
        "previous": old_physical,
        "safety_snapshot": safety_snapshot,
    }


def upsert_chunks(
    client: QdrantPoints,
    settings: Settings,
    parsed: ParsedDoc,
    chunks: list[Chunk],
    vectors: list[tuple[list[float], SparseVector]],
    contexts: dict[str, str] | None = None,
) -> int:
    """Upsert chunk points in settings.batch_size batches; returns the count. Ids are UUID5
    chunk keys, so a replayed batch is idempotent. Raises ValueError on a length mismatch."""
    # Deferred: payload imports ibm_pdf (PyMuPDF); only the ingest writer reaches here.
    from rosetta.ingest.payload import point_payload

    collection = settings.qdrant_collection
    rules_v = extraction_rules_version()
    if len(chunks) != len(vectors):
        raise ValueError(
            f"chunks/vectors length mismatch: {len(chunks)} chunks vs "
            f"{len(vectors)} vectors — refusing to truncate."
        )
    points: list[models.PointStruct] = []
    for chunk, (dense, (sparse_idx, sparse_val)) in zip(chunks, vectors, strict=True):
        context = contexts.get(chunk.chunk_id) if contexts else None
        payload = point_payload(parsed, chunk, rules_v, context)
        words = models.SparseVector(indices=sparse_idx, values=sparse_val)
        heading_words = words
        if chunk.heading_words is not None:
            heading_words = models.SparseVector(indices=chunk.heading_words[0], values=chunk.heading_words[1])
        points.append(
            models.PointStruct(
                id=chunk.chunk_id,
                vector={
                    "dense": dense,
                    "bm25": words,
                    BM25_HEADINGS: heading_words,
                },
                payload=payload,
            )
        )

    batch = settings.batch_size
    for i in range(0, len(points), batch):
        upsert_points(client, collection, points[i : i + batch], wait=True, direct=settings.ingest_direct_writes)
    return len(points)
