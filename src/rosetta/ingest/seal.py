"""Stored-content certificate for immutable builds; never an authorization grant.
Publication captures it under the target writer lock (read-only verifiers may not); the
digest covers every payload and vector, excluding only the control collection's own
publication receipt (self-reference)."""

from __future__ import annotations

import hashlib
import json
import re
import struct
import time
from typing import TYPE_CHECKING, Any

from qdrant_client import models

from rosetta.ingest import stage_timing

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rosetta.ingest.page_workers import PageWorkers
    from rosetta.ports import QdrantReader

SEAL_SCHEMA = 1
# The same content with each vector as framed 32-bit values instead of JSON text. A seal
# records its schema, and every comparison computes in the schema of the seal it reads.
VECTOR_BYTES_SEAL_SCHEMA = 2
SEAL_SCHEMAS = frozenset({SEAL_SCHEMA, VECTOR_BYTES_SEAL_SCHEMA})
DEFAULT_SEAL_PAGE_SIZE = 1000


def decode_content_seal(value: object) -> dict:
    """Validate a present content seal; raises ValueError."""
    if not isinstance(value, dict) or set(value) != {"schema", "data", "control"}:
        raise ValueError("invalid content seal")
    if type(value["schema"]) is not int or value["schema"] not in SEAL_SCHEMAS:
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


# Schema 2 leaf: SHA-256 of
#   _LEAF_BYTES
#   frame(H)                 H: schema 1's JSON of [id, payload]
#   Q(number of vectors)
#   per vector, names in sorted order:
#     frame(N)               N: schema 1's JSON of the name
#     b"D" Q(count) count little-endian IEEE 754 binary32 values      a dense vector
#     b"T" frame(J)          J: schema 1's JSON of the list            a dense vector kept as text
#     b"S" Q(count) count little-endian unsigned 32-bit indices, then the values as a
#                            b"D" or b"T" record                       a sparse vector
# Q is an unsigned 64-bit little-endian integer and frame(x) is Q(len(x)) followed by x, so
# the bytes parse one way only. The first bytes cannot begin a schema 1 leaf, which is JSON.
_LEAF_BYTES = b"content-seal-leaf\x00\x02"
_Q = struct.Struct("<Q")
_POW10: Any = None  # numpy tables of the float32 codec, built on first use


def _float32_bytes(values: list[float]) -> bytes | None:
    """The little-endian float32 bytes of `values` when every one is the canonical reading
    of its float32, else None. Nothing is rounded: a stored float32 reaches the client as the
    double its shortest decimal form reads as, which is not the float32's own value, so a
    value counts only when it equals reading(float32(value)), with reading a fixed function
    of the float32 alone: the nearest decimal of the fewest significant digits (9 down to
    the first count that no longer maps back to the float32), read as a double. Two accepted
    lists with the same bytes are therefore the same list. Exact arithmetic only (integers
    below 2**53 over exact powers of ten); magnitudes outside 1e-14..1e7 are not accepted."""
    global _POW10
    import numpy as np

    if _POW10 is None:
        _POW10 = (np.array([float(10 ** k) for k in range(23)]),
                  np.array([float(f"1e{k}") for k in range(-60, 60)]))
    exact, decades = _POW10
    doubles = np.array(values, dtype=np.float64)
    with np.errstate(over="ignore", invalid="ignore"):
        singles = doubles.astype("<f4")
    magnitude32 = np.abs(singles)
    if not np.isfinite(magnitude32).all():
        return None
    magnitude = magnitude32.astype(np.float64)
    nonzero = magnitude32 != 0.0
    # Decimal exponent from the binary one, corrected against the decade above.
    exponent = ((np.frexp(magnitude32)[1].astype(np.int64) - 1) * 1233) >> 12
    exponent += magnitude >= decades[exponent + 61]
    scale = 8 - exponent  # the power of ten that leaves 9 significant digits
    scale[~nonzero] = 2  # a zero reads as zero at any scale
    if scale.size and (scale.min() < 2 or scale.max() > 22):
        return None
    power = exact[scale]
    reading = np.rint(magnitude * power) / power
    # One digit fewer each round, for as long as the shorter decimal still maps back to the
    # float32: two rounds over the whole list (most stored values need eight digits or
    # fewer), then only the values still getting shorter.
    shorter = nonzero
    for _ in range(2):
        scale -= 1
        power = exact[scale]
        candidate = np.rint(magnitude * power) / power
        shorter = shorter & (candidate.astype("<f4") == magnitude32)
        np.copyto(reading, candidate, where=shorter)
    active = np.flatnonzero(shorter)
    scale = scale[active] - 1
    for _ in range(6):
        if scale.size and scale.min() < 0:
            active, scale = active[scale >= 0], scale[scale >= 0]
        if not active.size:
            break
        power = exact[scale]
        candidate = np.rint(magnitude[active] * power) / power
        same = candidate.astype("<f4") == magnitude32[active]
        active, scale = active[same], scale[same] - 1
        reading[active] = candidate[same]
    if not np.array_equal(reading, np.abs(doubles)):
        return None
    return singles.tobytes()


def _number_list(leaf: Any, values: Any) -> int:
    """Add one list of numbers to `leaf` as float32 bytes, or as schema 1's text when it is
    not a list of canonical float32 readings; returns 1 when it was kept as text."""
    if type(values) is not list:
        raise ValueError("unsupported content seal vector")
    kinds = set(map(type, values))
    if kinds <= {float}:
        packed = _float32_bytes(values)
        if packed is not None:
            leaf.update(b"D" + _Q.pack(len(values)))
            leaf.update(packed)
            return 0
    elif not kinds <= {float, int}:
        raise ValueError("unsupported content seal vector")  # multi-vectors, other elements
    text = _json(values)
    leaf.update(b"T" + _Q.pack(len(text)))
    leaf.update(text)
    return 1


def _point_digest_bytes(point: Any) -> tuple[bytes, int]:
    """Schema 2 leaf of one point, and how many of its value lists were kept as text."""
    vectors = point.vector
    if not isinstance(point.payload, dict) or not isinstance(vectors, dict) or not vectors:
        raise ValueError("content seal requires full payload and named vectors")
    if not all(type(name) is str for name in vectors):
        raise ValueError("unsupported content seal vector")
    head = _json([point.id, point.payload])
    leaf = hashlib.sha256(_LEAF_BYTES + _Q.pack(len(head)))
    leaf.update(head)
    leaf.update(_Q.pack(len(vectors)))
    as_text = 0
    for name in sorted(vectors):
        label = _json(name)
        leaf.update(_Q.pack(len(label)) + label)
        vector = vectors[name]
        if isinstance(vector, models.SparseVector):
            indices = vector.indices
            if type(indices) is not list or not set(map(type, indices)) <= {int}:
                raise ValueError("unsupported content seal vector")
            try:
                packed = struct.pack(f"<{len(indices)}I", *indices)
            except struct.error as exc:
                raise ValueError("unsupported content seal vector") from exc
            leaf.update(b"S" + _Q.pack(len(indices)))
            leaf.update(packed)
            as_text += _number_list(leaf, vector.values)
        else:
            as_text += _number_list(leaf, vector)
    return leaf.digest(), as_text


def _leaf(point: Any, schema: int) -> tuple[bytes, int]:
    if schema == SEAL_SCHEMA:
        return _point_digest(point), 0
    return _point_digest_bytes(point)


def _collection_digest(
    client: QdrantReader,
    collection: str,
    binding: list[str],
    role: str,
    excluded_id: str | None,
    *,
    page_size: int = DEFAULT_SEAL_PAGE_SIZE,
    readers: PageWorkers | None = None,
    schema: int = SEAL_SCHEMA,
) -> dict:
    if schema not in SEAL_SCHEMAS:
        raise ValueError("unsupported content seal")
    if readers is not None and readers.count > 1:
        return _root(binding, role,
                     _fanned_leaves(client, collection, excluded_id, page_size, readers, schema),
                     schema)
    # Hold only ids and fixed-size hashes, never corpus text/vectors; sorted ids make
    # the root independent of page order.
    leaves: dict[str, bytes] = {}
    as_text = 0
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
            leaves[identity], kept = _leaf(point, schema)
            as_text += kept
        if next_offset is None:
            break
        token = _json(next_offset).decode("utf-8")
        if not records or token in offsets:
            raise ValueError("stalled content seal scan")
        offsets.add(token)
        offset = next_offset
    _count_text(schema, as_text)
    return _root(binding, role, leaves, schema)


def _count_text(schema: int, as_text: int) -> None:
    """A pass in schema 2 says how many value lists it kept as text (0 when every vector
    went in as float32 bytes); a schema 1 pass adds nothing to its stage line."""
    if schema != SEAL_SCHEMA:
        stage_timing.count(text_vectors=as_text)


def _root(binding: list[str], role: str, leaves: dict[str, bytes], schema: int) -> dict:
    root = hashlib.sha256(_json(["build-content-seal", schema, binding, role, len(leaves)]))
    for identity in sorted(leaves):
        # Fixed-width leaf hashes already commit to the exact typed ID.
        root.update(leaves[identity])
    return {"count": len(leaves), "sha256": root.hexdigest()}


def _seal_page(
    page: tuple[str, list[str], str | None, int],
) -> tuple[list[tuple[str, bytes]], int]:
    """Worker half of a fanned-out seal read: one page of ids to its (identity, leaf) pairs
    in the page's schema and the count of value lists kept as text, with the serial loop's
    per-page checks, exception types and messages."""
    from rosetta.ingest import page_workers

    collection, ids, excluded_id, schema = page
    points = page_workers.worker_client().retrieve(
        collection, ids, with_payload=True, with_vectors=True)
    if len(set(ids)) != len(ids) or sorted(str(p.id) for p in points) != sorted(ids):
        raise ValueError("incomplete content seal projection")
    out: list[tuple[str, bytes]] = []
    as_text = 0
    for point in points:
        if not isinstance(point.id, str):
            raise TypeError("invalid content seal point identity")
        if point.id == excluded_id:
            continue
        leaf, kept = _leaf(point, schema)
        as_text += kept
        out.append((_json(point.id).decode("utf-8"), leaf))
    return out, as_text


def _fanned_leaves(
    client: QdrantReader, collection: str, excluded_id: str | None, page_size: int,
    readers: PageWorkers, schema: int,
) -> dict[str, bytes]:
    """The serial scan's leaves, with each page's retrieve and digests done by a reader
    process; the parent keeps the ids-only scroll and the id, duplicate and stall checks."""
    from rosetta.ingest.page_workers import log_pass, run_pages

    started = time.monotonic()
    leaves: dict[str, bytes] = {}
    as_text = 0

    def pages() -> Iterator[tuple[str, list[str], str | None, int]]:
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
                yield collection, ids, excluded_id, schema
            if next_offset is None:
                return
            token = _json(next_offset).decode("utf-8")
            if not records or token in offsets:
                raise ValueError("stalled content seal scan")
            offsets.add(token)
            offset = next_offset

    def take(result: tuple[list[tuple[str, bytes]], int]) -> None:
        nonlocal as_text
        pairs, kept = result
        as_text += kept
        for identity, leaf in pairs:
            if identity in leaves:
                raise ValueError("duplicate content seal point")
            leaves[identity] = leaf

    run_pages(readers, pages(), _seal_page, take)
    log_pass("seal_read", collection, readers, len(leaves), started)
    _count_text(schema, as_text)
    return leaves


def data_seal(
    client: QdrantReader, collection: str, *, build_id: str, alias: str, physical: str,
    gen_fp: str, corpus_fp: str, page_size: int = DEFAULT_SEAL_PAGE_SIZE,
    readers: PageWorkers | None = None, schema: int = SEAL_SCHEMA,
) -> dict:
    """Data half of a content seal over `collection`, bound to the named build; with
    another build's binding it checks `collection` holds exactly that build's points.
    `readers` with a count over 1 reads the pages in that many processes; same result.
    `schema` is the schema of the seal the result is compared with or stored in."""
    binding = [build_id, alias, physical, gen_fp, corpus_fp]
    seal = _collection_digest(client, collection, binding, "data", None, page_size=page_size,
                              readers=readers, schema=schema)
    stage_timing.count(points=seal["count"])
    return seal


def capture_content_seal(
    client: QdrantReader, *, build_id: str, alias: str, physical: str,
    gen_fp: str, corpus_fp: str, receipt_id: str,
    page_size: int = DEFAULT_SEAL_PAGE_SIZE,
    readers: PageWorkers | None = None, schema: int = SEAL_SCHEMA,
) -> dict:
    """Capture verified immutable bytes, bound to the complete build identity, in `schema`:
    the configured one for a new seal, the stored seal's own when checking it."""
    binding = [build_id, alias, physical, gen_fp, corpus_fp]
    return {
        "schema": schema,
        "data": data_seal(client, physical, build_id=build_id, alias=alias, physical=physical,
                          gen_fp=gen_fp, corpus_fp=corpus_fp, page_size=page_size,
                          readers=readers, schema=schema),
        "control": _collection_digest(
            client, physical + "__completions", binding, "control", receipt_id, page_size=page_size,
            readers=readers, schema=schema,
        ),
    }
