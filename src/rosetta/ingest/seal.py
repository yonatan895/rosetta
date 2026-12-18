"""Stored-content certificate for immutable builds; never an authorization grant.
Publication captures it under the target writer lock (read-only verifiers may not); the
digest covers every payload and vector, excluding only the control collection's own
publication receipt (self-reference)."""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import TYPE_CHECKING, Any

from qdrant_client import models

from rosetta.ingest import stage_timing

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rosetta.ingest.page_workers import PageWorkers
    from rosetta.ports import QdrantReader

SEAL_SCHEMA = 1
DEFAULT_SEAL_PAGE_SIZE = 1000


def decode_content_seal(value: object) -> dict:
    """Validate a present content seal; raises ValueError."""
    if not isinstance(value, dict) or set(value) != {"schema", "data", "control"}:
        raise ValueError("invalid content seal")
    if type(value["schema"]) is not int or value["schema"] != SEAL_SCHEMA:
        raise ValueError("unsupported content seal")
    for role in ("data", "control"):
        part = value[role]
        if not isinstance(part, dict) or set(part) != {"count", "sha256"}:
            raise ValueError("invalid content seal member")
        if type(part["count"]) is not int or part["count"] < 0:
            raise ValueError("invalid content seal count")
        if not isinstance(part["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", part["sha256"]):
            raise ValueError("invalid content seal digest")
    return value


def _json(value: Any) -> bytes:
    # Exact bytes: no normalization, rounding, list sorting or omission (keys are sorted);
    # NaN/Infinity invalid.
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("utf-8")


def _point_digest(point: Any) -> bytes:
    vectors = point.vector
    if not isinstance(point.payload, dict) or not isinstance(vectors, dict) or not vectors:
        raise ValueError("content seal requires full payload and named vectors")
    projected = {
        name: vector.model_dump(mode="json") if isinstance(vector, models.SparseVector) else vector
        for name, vector in vectors.items()
    }
    return hashlib.sha256(_json([point.id, point.payload, projected])).digest()


def _collection_digest(
    client: QdrantReader,
    collection: str,
    binding: list[str],
    role: str,
    excluded_id: str | None,
    *,
    page_size: int = DEFAULT_SEAL_PAGE_SIZE,
    readers: PageWorkers | None = None,
) -> dict:
    if readers is not None and readers.count > 1:
        return _root(binding, role, _fanned_leaves(client, collection, excluded_id, page_size, readers))
    # Hold only ids and fixed-size hashes, never corpus text/vectors; sorted ids make
    # the root independent of page order.
    leaves: dict[str, bytes] = {}
    offsets: set[str] = set()
    offset = None
    while True:
        records, next_offset = client.scroll(
            collection, limit=page_size, offset=offset, with_payload=False,
        )
        # Vectors via retrieve: never depend on scroll's default vector projection.
        ids: list[str] = []
        for record in records:
            if not isinstance(record.id, str):
                raise TypeError("content seal requires application string point IDs")
            ids.append(record.id)
        points = client.retrieve(collection, ids, with_payload=True, with_vectors=True) if ids else []
        if len(set(ids)) != len(ids) or sorted(str(p.id) for p in points) != sorted(ids):
            raise ValueError("incomplete content seal projection")
        for point in points:
            if not isinstance(point.id, str):
                raise TypeError("invalid content seal point identity")
            identity = _json(point.id).decode("utf-8")
            if point.id == excluded_id:
                continue
            if identity in leaves:
                raise ValueError("duplicate content seal point")
            leaves[identity] = _point_digest(point)
        if next_offset is None:
            break
        token = _json(next_offset).decode("utf-8")
        if not records or token in offsets:
            raise ValueError("stalled content seal scan")
        offsets.add(token)
        offset = next_offset
    return _root(binding, role, leaves)


def _root(binding: list[str], role: str, leaves: dict[str, bytes]) -> dict:
    root = hashlib.sha256(_json(["build-content-seal", SEAL_SCHEMA, binding, role, len(leaves)]))
    for identity in sorted(leaves):
        # Fixed-width leaf hashes already commit to the exact typed ID.
        root.update(leaves[identity])
    return {"count": len(leaves), "sha256": root.hexdigest()}


def _seal_page(page: tuple[str, list[str], str | None]) -> list[tuple[str, bytes]]:
    """Worker half of a fanned-out seal read: one page of ids to its (identity, leaf) pairs,
    with the serial loop's per-page checks, exception types and messages."""
    from rosetta.ingest import page_workers

    collection, ids, excluded_id = page
    points = page_workers.worker_client().retrieve(
        collection, ids, with_payload=True, with_vectors=True)
    if len(set(ids)) != len(ids) or sorted(str(p.id) for p in points) != sorted(ids):
        raise ValueError("incomplete content seal projection")
    out: list[tuple[str, bytes]] = []
    for point in points:
        if not isinstance(point.id, str):
            raise TypeError("invalid content seal point identity")
        if point.id == excluded_id:
            continue
        out.append((_json(point.id).decode("utf-8"), _point_digest(point)))
    return out


def _fanned_leaves(
    client: QdrantReader, collection: str, excluded_id: str | None, page_size: int,
    readers: PageWorkers,
) -> dict[str, bytes]:
    """The serial scan's leaves, with each page's retrieve and digests done by a reader
    process; the parent keeps the ids-only scroll and the id, duplicate and stall checks."""
    from rosetta.ingest.page_workers import log_pass, run_pages

    started = time.monotonic()
    leaves: dict[str, bytes] = {}

    def pages() -> Iterator[tuple[str, list[str], str | None]]:
        offsets: set[str] = set()
        offset = None
        while True:
            records, next_offset = client.scroll(
                collection, limit=page_size, offset=offset, with_payload=False,
            )
            ids: list[str] = []
            for record in records:
                if not isinstance(record.id, str):
                    raise TypeError("content seal requires application string point IDs")
                ids.append(record.id)
            if ids:
                yield collection, ids, excluded_id
            if next_offset is None:
                return
            token = _json(next_offset).decode("utf-8")
            if not records or token in offsets:
                raise ValueError("stalled content seal scan")
            offsets.add(token)
            offset = next_offset

    def take(pairs: list[tuple[str, bytes]]) -> None:
        for identity, leaf in pairs:
            if identity in leaves:
                raise ValueError("duplicate content seal point")
            leaves[identity] = leaf

    run_pages(readers, pages(), _seal_page, take)
    log_pass("seal_read", collection, readers, len(leaves), started)
    return leaves


def data_seal(
    client: QdrantReader, collection: str, *, build_id: str, alias: str, physical: str,
    gen_fp: str, corpus_fp: str, page_size: int = DEFAULT_SEAL_PAGE_SIZE,
    readers: PageWorkers | None = None,
) -> dict:
    """Data half of a content seal over `collection`, bound to the named build; with
    another build's binding it checks `collection` holds exactly that build's points.
    `readers` with a count over 1 reads the pages in that many processes; same result."""
    binding = [build_id, alias, physical, gen_fp, corpus_fp]
    seal = _collection_digest(client, collection, binding, "data", None, page_size=page_size,
                              readers=readers)
    stage_timing.count(points=seal["count"])
    return seal


def capture_content_seal(
    client: QdrantReader, *, build_id: str, alias: str, physical: str,
    gen_fp: str, corpus_fp: str, receipt_id: str,
    page_size: int = DEFAULT_SEAL_PAGE_SIZE,
    readers: PageWorkers | None = None,
) -> dict:
    """Capture verified immutable bytes, bound to the complete build identity."""
    binding = [build_id, alias, physical, gen_fp, corpus_fp]
    return {
        "schema": SEAL_SCHEMA,
        "data": data_seal(client, physical, build_id=build_id, alias=alias, physical=physical,
                          gen_fp=gen_fp, corpus_fp=corpus_fp, page_size=page_size,
                          readers=readers),
        "control": _collection_digest(
            client, physical + "__completions", binding, "control", receipt_id, page_size=page_size,
            readers=readers,
        ),
    }
