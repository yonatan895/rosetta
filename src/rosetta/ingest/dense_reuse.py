"""Dense reuse across an extraction-rules change (docs/ingest.md#dense-reuse, ADR-0023).

A forced rebuild over a live generation of other rules may take a chunk's dense vector from live
instead of the embedding endpoint when its point id and stored `dense_input_sha256` equal this
build's and the declared embedder is the same. This module answers whether a live generation is
eligible, runs the drift guard (does the endpoint reproduce a sample of live's stored vectors?),
looks stored vectors up by id and digest, checks that a written vector reads back as live holds
it, and keeps the build's counts. `report` observes only; `reuse` takes the vectors. Nothing
here writes to any collection; the run's own writers store what this module hands them.

Not a rule module (`rules_version._RULE_MODULES`): nothing here changes what a point stores."""

from __future__ import annotations

import json
import logging
import math
import random
import statistics
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from rosetta.config import Settings
from rosetta.ingest.completion import completion_collection_for
from rosetta.ingest.embed_text import (
    build_embed_text,
    dense_embed_input,
    dense_input_sha256,
    embedded_version,
)
from rosetta.ingest.representation import (
    STATE_COMMITTED,
    build_manifest,
    compare_manifests,
    read_manifest_record,
)
from rosetta.logs import error_type
from rosetta.ports import Embedder, QdrantReader, SparseVector

if TYPE_CHECKING:
    from rosetta.ingest.chunk import Chunk
    from rosetta.ingest.ibm_pdf import ParsedDoc

log = logging.getLogger("ingest")

# The drift guard: the 100 live points with the longest stored text and 100 drawn uniformly
# (seeded by the build), each admitted only when its payload rebuilds its stored digest.
GUARD_LONGEST = 100
GUARD_UNIFORM = 100
GUARD_MIN_ADMITTED = 150
GUARD_MIN_MEDIAN = 0.9995
GUARD_MIN_COSINE = 0.99
_LOOKUP_BATCH = 256
_DIGEST = "dense_input_sha256"
# The written check: up to this many reused ids per document, read back from the staging and
# from live and compared bit for bit before the document's completion marker.
WRITTEN_CHECK_IDS = 8

# The publish state's `dense_reuse` field (absent reads as off). `on`: this build passed the
# guard at its first attempt and takes vectors; `revoking`: a later attempt found a reason to
# stop, and the next attempt's start drops the build's markers; `off`: never takes a vector.
STATE_ON = "on"
STATE_REVOKING = "revoking"
STATE_OFF = "off"
STATES = (STATE_ON, STATE_REVOKING, STATE_OFF)


def cosine(a: list[float], b: list[float]) -> float:
    """Cosine of two dense vectors; 0.0 when either is zero or their lengths differ."""
    if len(a) != len(b):
        return 0.0
    norms = math.sumprod(a, a) * math.sumprod(b, b)
    return math.sumprod(a, b) / math.sqrt(norms) if norms > 0 else 0.0


def _dense_of(record) -> list[float] | None:
    vector = getattr(record, "vector", None)
    dense = vector.get("dense") if isinstance(vector, dict) else None
    return list(dense) if isinstance(dense, list) else None


def _dense_params(client: QdrantReader, collection: str) -> tuple[object, object]:
    vectors = client.get_collection(collection).config.params.vectors
    dense = vectors.get("dense") if isinstance(vectors, dict) else None
    return getattr(dense, "size", None), getattr(dense, "distance", None)


def ineligible_reason(
    client: QdrantReader, settings: Settings, *, live: str | None, staging: str | None, rules_v: str
) -> str | None:
    """Why the live generation cannot be a source of stored vectors for this build, or None.
    The declared embedder must equal live's committed manifest on every re-embed field but
    the extraction rules, which must differ (a repair on unchanged rules never looks up), and
    live's dense vectors must have this build's size and distance as the server reports them
    (`staging` None: the size and distance this build creates, before the staging exists).
    The digest is checked by the guard's scan."""
    if live is None:
        return "no_live"
    stored = read_manifest_record(client, completion_collection_for(live))
    if stored is None or stored.state != STATE_COMMITTED:
        return "no_live"
    _, fields = compare_manifests(stored.manifest, build_manifest(settings, rules_v))
    if [f for f in fields if f != "extraction_rules"]:
        return "manifest_differs"
    if "extraction_rules" not in fields:
        return "rules_equal"
    wanted = _dense_params(client, staging) if staging is not None else _created_params(settings)
    if _dense_params(client, live) != wanted:
        return "vector_config_differs"
    return None


def _created_params(settings: Settings) -> tuple[object, object]:
    """The dense size and distance `qdrant_io.ensure_collection` creates a generation with."""
    from qdrant_client import models

    try:
        size: object = settings.require_dense_dim()
    except RuntimeError:
        size = None
    return size, models.Distance.COSINE


@dataclass(frozen=True)
class Guard:
    """The drift guard's figures: points sampled, samples admitted, and the median and
    minimum cosine of each admitted sample's fresh vector with its stored one."""

    sampled: int
    admitted: int
    median: float | None
    minimum: float | None

    @property
    def result(self) -> str:
        if self.sampled == 0:
            return "no_digest"
        if self.admitted < GUARD_MIN_ADMITTED:
            return "guard_unusable"
        assert self.median is not None and self.minimum is not None
        if self.median >= GUARD_MIN_MEDIAN and self.minimum >= GUARD_MIN_COSINE:
            return "pass"
        return "guard_failed"

    def fields(self) -> dict[str, object]:
        return {"sampled": self.sampled, "admitted": self.admitted,
                "median": _rounded(self.median), "minimum": _rounded(self.minimum)}


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 6)


def _rebuilt_input(payload: Mapping[str, object]) -> str | None:
    """The dense string a stored point's payload rebuilds (embed_text's recipe), or None."""
    try:
        return build_embed_text(
            payload.get("product") or None, embedded_version(payload),  # type: ignore[arg-type]
            str(payload["doc_id"]), str(payload.get("title") or ""),
            str(payload.get("heading_path") or ""), str(payload["text"]),
            context=payload.get("context") or None,  # type: ignore[arg-type]
        )
    except (KeyError, TypeError):
        return None


def run_guard(
    client: QdrantReader, embedder: Embedder, live: str, *, seed: str, page_size: int
) -> Guard:
    """Sample live once and compare: one payload scan for the text lengths of the points that
    carry a digest, then the sampled points read whole. A sample is admitted only when its
    payload rebuilds its stored digest, so a recipe change cannot fake one. Writes nothing."""
    lengths: list[tuple[int, str]] = []
    offset = None
    while True:
        page, offset = client.scroll(live, limit=page_size, with_payload=["text", _DIGEST], offset=offset)
        for record in page:
            payload = record.payload or {}
            if isinstance(payload.get(_DIGEST), str):
                lengths.append((len(str(payload.get("text") or "")), str(record.id)))
        if offset is None:
            break
    if not lengths:
        return Guard(0, 0, None, None)
    by_length = sorted(lengths, key=lambda item: (-item[0], item[1]))
    longest = [pid for _, pid in by_length[:GUARD_LONGEST]]
    rest = sorted(pid for _, pid in by_length[GUARD_LONGEST:])
    uniform = random.Random(seed).sample(rest, min(GUARD_UNIFORM, len(rest)))
    sampled = longest + uniform
    texts: list[str] = []
    stored: list[list[float]] = []
    for record in client.retrieve(live, sampled, with_payload=True, with_vectors=True):
        payload = record.payload or {}
        text, dense = _rebuilt_input(payload), _dense_of(record)
        if text is not None and dense is not None and dense_input_sha256(text) == payload.get(_DIGEST):
            texts.append(text)
            stored.append(dense)
    if not texts:
        return Guard(len(sampled), 0, None, None)
    scores = [cosine(fresh, old) for fresh, old in zip(embedder.dense(texts), stored, strict=True)]
    return Guard(len(sampled), len(texts), statistics.median(scores), min(scores))


def lookup(client: QdrantReader, live: str, wanted: Mapping[str, str]) -> dict[str, list[float]]:
    """Live's dense vector for each wanted point id whose stored digest equals the wanted one,
    paired by the id the server returns (never by position). Any other point is a miss."""
    found: dict[str, list[float]] = {}
    for batch in _lookup_batches(client, live, wanted):
        found.update(batch)
    return found


def _lookup_batches(
    client: QdrantReader, live: str, wanted: Mapping[str, str]
) -> Iterator[dict[str, list[float]]]:
    """`lookup` one read of up to 256 ids at a time, so a caller that only scores the hits never
    holds a whole document's stored vectors."""
    ids = list(wanted)
    for start in range(0, len(ids), _LOOKUP_BATCH):
        found: dict[str, list[float]] = {}
        for record in client.retrieve(live, ids[start : start + _LOOKUP_BATCH], with_payload=[_DIGEST],
                                      with_vectors=True):
            pid = str(record.id)
            dense = _dense_of(record)
            if pid in wanted and dense is not None and (record.payload or {}).get(_DIGEST) == wanted[pid]:
                found[pid] = dense
        yield found


def wanted_digests(
    chunks: list[Chunk], product: str | None, version: str | None, title: str,
    contexts: Mapping[str, str] | None,
) -> dict[str, str]:
    """Each chunk's point id and the digest of the dense string this build embeds for it."""
    return {
        str(c.chunk_id): dense_input_sha256(dense_embed_input(
            c, product, version, title, contexts.get(c.chunk_id) if contexts else None))
        for c in chunks
    }


class Report:
    """One build attempt's report: per document, what reuse would take, and the cosine of each
    hit's fresh vector with its stored one. Thread-safe (upsert streams share it); never raises
    into the build."""

    def __init__(self, live: str) -> None:
        self.live = live
        self._lock = threading.Lock()
        self._documents = 0
        self._chunks = 0
        self._hits = 0
        self._errors = 0
        self._scores: list[float] = []

    def observe(
        self,
        client: QdrantReader,
        parsed: ParsedDoc,
        chunks: list[Chunk],
        vectors: list[tuple[list[float], SparseVector]],
        contexts: dict[str, str] | None,
    ) -> None:
        """Look this document's chunks up in live and compare; called after its completion."""
        try:
            wanted = wanted_digests(chunks, parsed.product, parsed.version, parsed.title, contexts)
            fresh = {str(c.chunk_id): vec for c, (vec, _sparse) in zip(chunks, vectors, strict=True)}
            scores: list[float] = []
            for found in _lookup_batches(client, self.live, wanted):
                scores.extend(cosine(fresh[pid], stored) for pid, stored in found.items())
        except Exception as exc:  # noqa: BLE001 - report mode observes; it never fails a document
            with self._lock:
                self._errors += 1
            log.warning(json.dumps({"action": "dense_reuse_doc", "doc_id": parsed.doc_id,
                                    "result": "error", "error_type": error_type(exc)}))
            return
        with self._lock:
            self._documents += 1
            self._chunks += len(chunks)
            self._hits += len(scores)
            self._scores.extend(scores)
        log.info(json.dumps({"action": "dense_reuse_doc", "doc_id": parsed.doc_id,
                             "chunks": len(chunks), "hits": len(scores)}))

    def log_done(self) -> None:
        """The attempt's totals: documents and chunks looked up, hits, the hit rate and the
        distribution of the hits' fresh-against-stored cosine."""
        with self._lock:
            scores = sorted(self._scores)
            done = {"action": "dense_reuse_done", "mode": "report", "documents": self._documents,
                    "chunks": self._chunks, "hits": self._hits,
                    "hit_rate": round(self._hits / self._chunks, 4) if self._chunks else None,
                    "cosine": _distribution(scores), "errors": self._errors}
        log.info(json.dumps(done))


def _distribution(scores: list[float]) -> dict[str, float | None] | None:
    if not scores:
        return None

    def at(q: float) -> float | None:
        return _rounded(scores[min(len(scores) - 1, int(q * len(scores)))])

    return {"min": _rounded(scores[0]), "p1": at(0.01), "p10": at(0.10),
            "median": _rounded(statistics.median(scores)), "max": _rounded(scores[-1])}


def start_report(
    client: QdrantReader,
    settings: Settings,
    embedder: Embedder,
    *,
    live: str | None,
    staging: str,
    rules_v: str,
) -> Report | None:
    """At the start of a forced build attempt with INGEST_DENSE_REUSE=report, before any
    document: the eligibility check and, for an eligible live, the guard; one
    `action: dense_reuse` line. Returns the attempt's report when lookups are to run: for an
    eligible live whose points carry the digest, whatever the guard found (report mode takes
    nothing, so the hit rate is measured either way). A failure here logs and returns None."""
    line: dict[str, object] = {"action": "dense_reuse", "mode": "report", "live": live}
    try:
        reason = ineligible_reason(client, settings, live=live, staging=staging, rules_v=rules_v)
        guard = None
        if reason is None:
            assert live is not None
            guard = run_guard(client, embedder, live, seed=staging, page_size=settings.ingest_scan_page_size)
            if guard.result != "pass":
                reason = guard.result
    except Exception as exc:  # noqa: BLE001 - report mode observes; it never fails a build
        log.warning(json.dumps({**line, "result": "fresh", "reason": "error", "error_type": error_type(exc)}))
        return None
    looks_up = guard is not None and guard.result != "no_digest"
    line |= {"result": "report" if looks_up else "fresh", "reason": reason,
             "guard": guard.fields() if guard is not None and guard.sampled else None}
    log.info(json.dumps(line))
    return Report(live) if looks_up and live is not None else None


# --- reuse ---------------------------------------------------------------------------------


class Revoked(RuntimeError):
    """A reused vector did not read back from the staging as live holds it: the document's
    completion is withheld and the build's reuse is revoked."""


@dataclass(frozen=True)
class Decision:
    """A reuse attempt's start: no reason means this attempt takes stored vectors."""

    reason: str | None
    guard: Guard | None = None
    error_type: str | None = None

    @property
    def reuses(self) -> bool:
        return self.reason is None


def decide(
    client: QdrantReader, settings: Settings, embedder: Embedder, *, live: str | None, staging: str,
    rules_v: str,
) -> Decision:
    """The eligibility check, then the drift guard (seeded by the staging name, so every attempt
    of one build samples the same points). A guard that cannot run is a reason, never a pass."""
    try:
        reason = ineligible_reason(client, settings, live=live, staging=None, rules_v=rules_v)
        if reason is not None:
            return Decision(reason)
        assert live is not None
        guard = run_guard(client, embedder, live, seed=staging, page_size=settings.ingest_scan_page_size)
    except Exception as exc:  # noqa: BLE001 - a guard that cannot run refuses reuse, never the build
        return Decision("error", None, error_type(exc))
    return Decision(None if guard.result == "pass" else guard.result, guard)


def log_start(decision: Decision, *, live: str | None) -> None:
    """The attempt's one `action: dense_reuse` line: INFO when it takes vectors, one WARNING
    with the reason when it embeds everything."""
    line: dict[str, object] = {
        "action": "dense_reuse", "mode": "reuse", "live": live,
        "result": "reuse" if decision.reuses else "fresh", "reason": decision.reason,
        "guard": decision.guard.fields() if decision.guard is not None and decision.guard.sampled else None,
    }
    if decision.error_type is not None:
        line["error_type"] = decision.error_type
    (log.info if decision.reuses else log.warning)(json.dumps(line))


class DocReuse(NamedTuple):
    """What a parse worker took for one document: the reused point ids, and the error type when
    the lookup failed (the document then embedded every chunk)."""

    reused: frozenset[str]
    error: str | None = None


def take(
    client: QdrantReader, live: str, chunks: list[Chunk], product: str | None, version: str | None,
    title: str, contexts: Mapping[str, str] | None,
) -> dict[str, list[float]]:
    """Live's stored dense vector for each chunk whose point id and stored digest equal this
    build's (`lookup`); every other chunk is a miss and is embedded."""
    return lookup(client, live, wanted_digests(chunks, product, version, title, contexts))


def written_matches(
    client: QdrantReader, staging: str, live: str, reused: frozenset[str], *, seed: str
) -> bool:
    """Up to WRITTEN_CHECK_IDS reused ids (seeded by the document's revision), read from the
    staging and from live: True only when each dense vector is equal in every component."""
    ids = sorted(reused)
    sample = random.Random(seed).sample(ids, min(WRITTEN_CHECK_IDS, len(ids)))
    if not sample:
        return True
    staged = {str(r.id): _dense_of(r)
              for r in client.retrieve(staging, sample, with_payload=False, with_vectors=True)}
    stored = {str(r.id): _dense_of(r) for r in client.retrieve(live, sample, with_payload=False, with_vectors=True)}
    return all(staged.get(pid) is not None and staged.get(pid) == stored.get(pid) for pid in sample)


def record_document(path: Path, *, build_id: str, doc_id: str, source_rev: str, reused: int,
                    embedded: int) -> None:
    """Append one document's counts to the build's counts file beside the publish state. Written
    before the document's upsert; a later line for the same revision replaces it (a retried or
    revoked document), so a kill between a completion marker and this line cannot lose a count."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"build_id": build_id, "doc_id": doc_id, "source_rev": source_rev,
                       "reused": reused, "embedded": embedded}, sort_keys=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def build_totals(path: Path, build_id: str) -> tuple[int, int, int]:
    """(documents, reused, embedded) over the build's last line per revision; a torn line (a
    kill mid-append, before the document's upsert started) is skipped."""
    latest: dict[tuple[str, str], tuple[int, int]] = {}
    if path.exists():
        for raw in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(raw)
                if row["build_id"] == build_id:
                    latest[(str(row["doc_id"]), str(row["source_rev"]))] = (int(row["reused"]), int(row["embedded"]))
            except (ValueError, KeyError, TypeError):
                continue
    return len(latest), sum(r for r, _ in latest.values()), sum(e for _, e in latest.values())


def receipt_object(
    *, live: str, live_receipt: Mapping[str, object] | None, totals: tuple[int, int, int], guard: Guard | None,
) -> dict[str, object] | None:
    """The publication receipt's `dense_reuse` object for a build that took stored vectors, None
    when it took none (a full embed records nothing). `chain` counts consecutive reuse builds
    since a full embed."""
    documents, reused, embedded = totals
    if reused == 0:
        return None
    prior = (live_receipt or {}).get("dense_reuse")
    previous_chain = prior.get("chain") if isinstance(prior, dict) else None
    return {
        "source": live,
        "source_build": (live_receipt or {}).get("build_id"),
        "documents": documents, "reused": reused, "embedded": embedded,
        "guard": guard.fields() if guard is not None else None,
        "chain": previous_chain + 1 if type(previous_chain) is int and previous_chain > 0 else 1,
    }


def log_revoked(staging: str, reason: str) -> None:
    """The build's reuse is revoked: one WARNING with the reason."""
    log.warning(json.dumps({"action": "dense_reuse_revoked", "staging": staging, "reason": reason}))


class Reuse:
    """One reuse attempt, parent side: the live generation its workers read, the per-document
    lines and counts, and the attempt's summary. Only the parent's result loop calls it.
    With `takes` False (a reuse attempt that fell back to embedding everything) it takes
    nothing, logs no document line and writes no counts: it only totals the summary line."""

    def __init__(
        self, live: str | None, *, counts_path: Path, build_id: str, staging: str,
        on_revoke: Callable[[], None], takes: bool = True,
    ) -> None:
        self.live = live
        self.takes = takes and live is not None
        self.staging = staging
        self._counts_path = counts_path
        self._build_id = build_id
        self._on_revoke = on_revoke
        self._documents = 0
        self._chunks = 0
        self._reused = 0
        self._errors = 0

    def observe(self, parsed: ParsedDoc, source_rev: str, chunks: list[Chunk], outcome: DocReuse) -> None:
        """One parsed document: its line, its counts (before its upsert starts) and the totals."""
        reused = len(outcome.reused)
        if not self.takes:
            self._documents += 1
            self._chunks += len(chunks)
            return
        if outcome.error is not None:
            self._errors += 1
            log.warning(json.dumps({"action": "dense_reuse_doc", "doc_id": parsed.doc_id, "result": "fresh",
                                    "reason": "lookup_error", "error_type": outcome.error}))
        else:
            log.info(json.dumps({"action": "dense_reuse_doc", "doc_id": parsed.doc_id, "chunks": len(chunks),
                                 "reused": reused, "embedded": len(chunks) - reused}))
        record_document(self._counts_path, build_id=self._build_id, doc_id=parsed.doc_id,
                        source_rev=source_rev, reused=reused, embedded=len(chunks) - reused)
        self._documents += 1
        self._chunks += len(chunks)
        self._reused += reused

    def revoke(self, reason: str) -> None:
        """A trigger during the attempt: the build's state becomes `revoking` (the caller's
        writer), so the next attempt drops every marker and embeds every document."""
        self._on_revoke()
        log_revoked(self.staging, reason)

    def log_done(self) -> None:
        """The attempt's summary line: documents and chunks it parsed, reused, embedded, and the
        documents whose lookup failed. A resumed attempt does not count earlier attempts."""
        log.info(json.dumps({"action": "dense_reuse_done", "mode": "reuse", "documents": self._documents,
                             "chunks": self._chunks, "reused": self._reused,
                             "embedded": self._chunks - self._reused, "errors": self._errors}))
