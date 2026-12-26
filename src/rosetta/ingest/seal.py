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
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from qdrant_client import models

from rosetta.ingest import stage_timing
from rosetta.ingest.copy_passthrough import Unproven, kept_passthrough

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


class NotProven(RuntimeError):
    """A passage taken from the serving generation is not one that its seal covers. `revisions` are
    those of the documents that differ in the new generation, None when none can be named."""

    def __init__(self, message: str = "", revisions: frozenset[str] | None = None) -> None:
        super().__init__(message)
        self.revisions = revisions


@dataclass(frozen=True)
class Carried:
    """What a build took unchanged from the serving generation `live`: the revisions, and for each
    document (by SHA-256) of which this build then replaced a field, that field as `live` holds it,
    None for no such field; with the seal of `live` and the binding that seal was made with."""

    live: str
    binding: list[str]
    seal: dict
    revisions: frozenset[str]
    replaced: dict[str, dict[str, Any]]

    def as_live_holds(self, payload: dict) -> dict | None:
        """The payload `live` holds for a passage that has `payload` here; None when it was not taken."""
        if payload.get("source_rev") not in self.revisions:
            return None
        before = self.replaced.get(payload.get("sha256", ""))
        if before is None:
            return payload
        return {key: value for key, value in {**payload, **before}.items() if key not in before or value is not None}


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


type _Digest = Callable[[dict, int], tuple[bytes, int]]  # `_leaf` of one point: by payload and schema
# The server's text of one point's vectors: `,"vector":{`, then per vector a name and a dense
# list or a sparse pair of lists.
_VECTORS_OPEN = b',"vector":{'
_VECTOR_TEXT = re.compile(
    rb'"([\w-]+)":(?:\[([^]]*)\]|(\{"indices":\[[^]]*\],"values":\[[^]]*\]\}))(,?)')
_FLOAT_TEXT = re.compile(rb"-?(?:0|[1-9][0-9]{0,15})(?:\.[0-9]+(?:e-?[0-9]{1,2})?|e-?[0-9]{1,2})")


def _floats_as_json(text: bytes) -> bytes:
    """The server's text of a list of floats, `0.25,-1.5`, as `_json` prints the list the client
    reads from it. One digit, a point and up to 14 more digits, the last not a zero unless it is
    the only one, print as they stand from 0.0001 up: no other decimal of 15 digits reads as the
    same double. The few others are read and printed one by one; Unproven for what is no float."""
    import numpy as np

    if not text:
        return text
    raw = np.frombuffer(b",%b,00000" % text, np.uint8)
    cuts = np.flatnonzero(raw == ord(","))
    first, last = cuts[:-1] + 1, cuts[1:] - 1
    minus = raw[first] == ord("-")
    first += minus
    digit = raw - ord("0") < 10  # unsigned bytes: what sorts below "0" wraps to the top
    point = digit[first] & (raw[first + 1] == ord(".")) & digit[last]
    size = last - first  # how many digits a number written that way has
    small = raw[first + 2] == ord("0")
    for place in (3, 4, 5):
        small &= raw[first + place] == ord("0")
    as_is = point & ~small & (size <= 15) & ((raw[last] != ord("0")) | (size == 2))
    if raw.size - np.count_nonzero(digit) != cuts.size + minus.sum() + point.sum():
        as_is &= np.add.reduceat(digit, cuts, dtype=np.intp)[:-1] == size
    parts, at = [], 0
    for i in np.flatnonzero(~as_is).tolist():
        start, end = int(cuts[i]), int(cuts[i + 1]) - 1
        if _FLOAT_TEXT.fullmatch(text, start, end) is None:
            raise Unproven("vector")
        parts += [text[at:start], repr(float(text[start:end])).encode()]
        at = end
    return b"".join([*parts, text[at:]])


def _text_leaf(body: bytes, start: int, end: int) -> tuple[dict, _Digest]:
    """The payload of the point at body[start:end] of a server answer, and `_leaf` of that point in
    schema 1 from its text: the vectors' numbers are not read into objects and printed again.
    Raises Unproven, or the ValueError of the JSON reader, for a text that is not exactly as proven."""
    split = body.find(_VECTORS_OPEN, start, end)
    if split < 0:
        raise Unproven("point")
    point = json.loads(body[start:split] + b"}")
    vectors: dict[bytes, bytes] = {}
    at, more = split + len(_VECTORS_OPEN), b","
    while more:
        vector = _VECTOR_TEXT.match(body, at, end)
        if vector is None:
            raise Unproven("vector")
        name, dense, sparse, more = vector.groups()
        if sparse is None:
            vectors[name] = b"[%b]" % _floats_as_json(dense)
        else:
            pair = json.loads(sparse)
            if set(map(type, pair["indices"])) - {int} or set(map(type, pair["values"])) - {float}:
                raise Unproven("vector")
            vectors[name] = _json(pair)
        at = vector.end()
    if body[at:end] != b"}}" or point.keys() != {"id", "payload"} or type(point["payload"]) is not dict:
        raise Unproven("point")
    text = b",".join(b'"%b":%b' % (name, vectors[name]) for name in sorted(vectors))
    return point["payload"], lambda payload, _schema: (hashlib.sha256(
        b"%b,{%b}]" % (_json([point["id"], payload])[:-1], text)).digest(), 0)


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


def _leaf(point: Any, payload: dict, schema: int) -> tuple[bytes, int]:
    """The leaf of `point` with this `payload`, and how many of its value lists were kept as text."""
    point = SimpleNamespace(id=point.id, payload=payload, vector=point.vector)
    return (_point_digest(point), 0) if schema == SEAL_SCHEMA else _point_digest_bytes(point)


# One page of a pass: (collection, ids, the excluded id, the schema, what was carried).
type _Page = tuple[str, list[str], str | None, int, Carried | None]
# (identity, leaf, the leaf `Carried.live` has for it: None when it was not taken from there).
type _Row = tuple[str, bytes, bytes | None]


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
    carried: Carried | None = None,
) -> dict:
    """The seal of one collection. With `carried` the same read proves what the build took from the
    serving generation, or raises NotProven: those passages as that generation holds them, and every
    other passage of it, read there, are together exactly what its seal covers."""
    leaves, taken = _leaves(client, collection, excluded_id, page_size, readers, schema, carried)
    if carried is not None:
        theirs = carried.seal["schema"]
        try:
            others, _ = _leaves(client, carried.live, None, page_size, readers, theirs, but=carried.revisions)
            stage_timing.count(carried_points=len(taken), live_points=len(others))
            if taken.keys() & others.keys() or (
                    _root(carried.binding, "data", taken | others, theirs) != carried.seal["data"]):
                raise NotProven(revisions=_differing(client, collection, carried, taken, others, page_size, readers))
        except ValueError as exc:  # copies of the serving generation that disagree never end the build
            raise NotProven from exc
    return _root(binding, role, leaves, schema)


def _differing(
    client: QdrantReader, collection: str, carried: Carried, taken: dict[str, bytes], others: dict[str, bytes],
    page_size: int, readers: PageWorkers | None,
) -> frozenset[str] | None:
    """The carried revisions that `collection` does not hold as the serving generation does, by one more
    read of that one. None when it is itself not what its seal covers: then it cannot say who is right."""
    held, _ = _leaves(client, carried.live, None, page_size, readers, carried.seal["schema"])
    if _root(carried.binding, "data", held, carried.seal["schema"]) != carried.seal["data"]:
        return None
    ids = [json.loads(identity) for identity in taken.keys() | held.keys() - others.keys()
           if taken.get(identity) != held.get(identity)]
    found = {(point.payload or {}).get("source_rev")
             for name in (carried.live, collection)  # a lost passage is only in the one, a surplus one in the other
             for start in range(0, len(ids), page_size)
             for point in client.retrieve(name, ids[start:start + page_size], with_payload=["source_rev"])}
    return carried.revisions & found or None


def _leaves(
    client: QdrantReader, collection: str, excluded_id: str | None, page_size: int,
    readers: PageWorkers | None, schema: int, carried: Carried | None = None,
    *, but: frozenset[str] = frozenset(),
) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """The leaf of every point of `collection`, those of the revisions in `but` left out, and the
    leaves `carried.live` has for the points taken from it. With `readers` over 1 each page's
    retrieve and digests are done by a reader process; this process keeps the ids-only scroll and
    the checks across pages."""
    if schema not in SEAL_SCHEMAS:
        raise ValueError("unsupported content seal")
    # Hold only ids and fixed-size hashes, never corpus text/vectors; sorted ids make
    # the root independent of page order.
    leaves: dict[str, bytes] = {}
    taken: dict[str, bytes] = {}
    as_text = 0

    def take(result: tuple[list[_Row], int]) -> None:
        nonlocal as_text
        rows, kept = result
        as_text += kept
        for identity, leaf, theirs in rows:
            if identity in leaves:
                raise ValueError("duplicate content seal point")
            leaves[identity] = leaf
            if theirs is not None:
                taken[identity] = theirs

    pages = ((collection, ids, excluded_id, schema, carried)
             for ids in _id_pages(client, collection, page_size, but))
    if readers is not None and readers.count > 1:
        from rosetta.ingest.page_workers import log_pass, run_pages

        started = time.monotonic()
        run_pages(readers, pages, _seal_page, take)
        log_pass("seal_read", collection, readers, len(leaves), started)
    else:
        for page in pages:
            take(_page_leaves(client, page))
    _count_text(schema, as_text)
    return leaves, taken


def _id_pages(
    client: QdrantReader, collection: str, page_size: int, but: frozenset[str] = frozenset()
) -> Iterator[list[str]]:
    wanted: dict[str, Any] = {} if not but else {"scroll_filter": models.Filter(must_not=[
        models.FieldCondition(key="source_rev", match=models.MatchAny(any=sorted(but)))])}
    offsets: set[str] = set()
    offset = None
    while True:
        records, next_offset = client.scroll(
            collection, limit=page_size, offset=offset, with_payload=False, **wanted,
        )
        ids: list[str] = []
        for record in records:
            if not isinstance(record.id, str):
                raise TypeError("content seal requires application string point IDs")
            ids.append(record.id)
        if ids:
            yield ids
        if next_offset is None:
            return
        token = _json(next_offset).decode("utf-8")
        if not records or token in offsets:
            raise ValueError("stalled content seal scan")
        offsets.add(token)
        offset = next_offset


def _page_leaves(client: QdrantReader, page: _Page) -> tuple[list[_Row], int]:
    """One page of ids to its leaves, each point's own in the page's schema and a carried point's
    also as `carried.live` has it, and the count of value lists kept as text. Vectors via retrieve:
    never depend on scroll's default vector projection. Schema 1 leaves are made from the
    answer's text while it is as proven."""
    collection, ids, excluded_id, schema, carried = page
    theirs = schema if carried is None else carried.seal["schema"]

    def row(point_id: str, payload: Any, digest: _Digest) -> tuple[_Row, int]:
        own, as_text = digest(payload, schema)
        held = None if carried is None else carried.as_live_holds(payload)
        if held is None:
            there = None
        else:
            there = own if held is payload and theirs == schema else digest(held, theirs)[0]
        return (_json(point_id).decode("utf-8"), own, there), as_text

    through = kept_passthrough(client, "seal_text") if schema == theirs == SEAL_SCHEMA else None
    if (through is not None and through.reason is None
            and (raw := through.retrieve(collection, ids)) is not None):
        _require_projection(ids, raw.ids)
        try:
            return [row(point_id, *_text_leaf(raw.body, start, end))[0]
                    for point_id, (start, end) in zip(raw.ids, raw.spans, strict=True)
                    if point_id != excluded_id], 0
        except (Unproven, ValueError) as exc:
            through.fall_back(getattr(exc, "reason", "point"))
    points = client.retrieve(collection, ids, with_payload=True, with_vectors=True)
    _require_projection(ids, [str(p.id) for p in points])
    if not all(isinstance(point.id, str) for point in points):
        raise TypeError("invalid content seal point identity")
    rows = [row(str(point.id), point.payload, partial(_leaf, point)) for point in points if point.id != excluded_id]
    return [made for made, _ in rows], sum(as_text for _, as_text in rows)


def _require_projection(ids: list[str], found: list[str]) -> None:
    if len(set(ids)) != len(ids) or sorted(found) != sorted(ids):
        raise ValueError("incomplete content seal projection")


def _seal_page(page: _Page) -> tuple[list[_Row], int]:
    """`_page_leaves` in a reader process, through its own client."""
    from rosetta.ingest import page_workers

    return _page_leaves(page_workers.worker_client(), page)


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


def data_seal(
    client: QdrantReader, collection: str, *, build_id: str, alias: str, physical: str,
    gen_fp: str, corpus_fp: str, page_size: int = DEFAULT_SEAL_PAGE_SIZE,
    readers: PageWorkers | None = None, schema: int = SEAL_SCHEMA, carried: Carried | None = None,
) -> dict:
    """Data half of a content seal over `collection`, bound to the named build; with
    another build's binding it checks `collection` holds exactly that build's points.
    `readers` with a count over 1 reads the pages in that many processes; same result.
    `schema` is the schema of the seal the result is compared with or stored in. With `carried`
    it is also the proof of what the build took from the serving generation (`_collection_digest`)."""
    binding = [build_id, alias, physical, gen_fp, corpus_fp]
    seal = _collection_digest(client, collection, binding, "data", None, page_size=page_size,
                              readers=readers, schema=schema, carried=carried)
    stage_timing.count(points=seal["count"])
    return seal


def capture_content_seal(
    client: QdrantReader, *, build_id: str, alias: str, physical: str,
    gen_fp: str, corpus_fp: str, receipt_id: str,
    page_size: int = DEFAULT_SEAL_PAGE_SIZE,
    readers: PageWorkers | None = None, schema: int = SEAL_SCHEMA, data: dict | None = None,
) -> dict:
    """Capture verified immutable bytes, bound to the complete build identity, in `schema`:
    the configured one for a new seal, the stored seal's own when checking it. `data` is the
    `data_seal` in that schema of a build whose passages were read before."""
    binding = [build_id, alias, physical, gen_fp, corpus_fp]
    return {
        "schema": schema,
        "data": data if data is not None else data_seal(
            client, physical, build_id=build_id, alias=alias, physical=physical, gen_fp=gen_fp,
            corpus_fp=corpus_fp, page_size=page_size, readers=readers, schema=schema),
        "control": _collection_digest(
            client, physical + "__completions", binding, "control", receipt_id, page_size=page_size,
            readers=readers, schema=schema,
        ),
    }
