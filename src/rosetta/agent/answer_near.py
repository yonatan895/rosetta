# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Near passages: more of the text around the hits, chosen by the question
(docs/agent.md#near-passages).

The candidates are the stored passages within REACH reading positions of a retrieved hit, in its
document. One request scores them against the vectors the search already made of the question; the
best are added until a token budget is used. No model call and no embedding, and any failure
leaves the hits unchanged.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal, cast

from rosetta.agent.answer import priced_excerpt_tokens
from rosetta.agent.answer_expand import POSITION_FIELD, ScopeCheck, positioned_revisions
from rosetta.agent.core_ports import StoredChunkReader
from rosetta.config import Settings
from rosetta.logs import error_type, json_log
from rosetta.ports import BatchReader
from rosetta.retrieve.query import NeighbourHit, SearchHit, hit_from_payload

log = logging.getLogger(__name__)

# A candidate stands at most this many reading positions before or after a hit.
REACH = 8
# The search for a further passage ends when fewer tokens than this are left: hardly an excerpt's
# header costs less.
LEAST_TOKENS = 60
# Texts one read fetches. Prices need the text, so the best are read in this many at a time.
TEXTS_PER_READ = 32
# What the scoring request returns of a candidate: no text and no vector.
_SCORED_FIELDS = ["source_rev", POSITION_FIELD, "product", "version"]

NearMode = Literal["chosen", "skipped", "fallback"]
NearReason = Literal["no_hits", "no_vector", "no_positions", "no_reader", "timeout", "lookup_error"]


@dataclass(frozen=True)
class NearOutcome:
    """What the stage did on one turn: fixed labels and counts, no text."""

    mode: NearMode
    added: int = 0
    tokens: int = 0
    candidates: int = 0
    reason: NearReason | None = None

    def span_attributes(self) -> dict[str, str | int]:
        attributes: dict[str, str | int] = {
            "rag.near_mode": self.mode, "rag.near_added": self.added,
            "rag.near_tokens": self.tokens, "rag.near_candidates": self.candidates}
        if self.reason is not None:
            attributes["rag.near_reason"] = self.reason
        return attributes


@dataclass(frozen=True)
class _Place:
    """A retrieved hit at its stored reading position; `rank` is its place in the list."""

    rank: int
    hit: SearchHit
    source_rev: str
    position: int


@dataclass(frozen=True)
class _Candidate:
    chunk_id: str
    score: float
    source_rev: str
    position: int
    parent: _Place   # the nearest hit, the better-ranked of two as near
    first_rank: int  # the best-ranked hit it is within reach of


@lru_cache(maxsize=64)
def _log_no_positions(collection: str) -> None:
    """One line per collection and process: ANSWER_NEAR_TOKENS adds nothing there."""
    log.warning(json_log("answer", "near_passages_no_positions", collection=collection))


async def _places(
    reader: StoredChunkReader, collection: str, hits: Sequence[SearchHit],
) -> list[_Place]:
    """The hits whose document stores the reading position on every point."""
    records = await reader.retrieve(
        collection, [hit.chunk_id for hit in hits], with_payload=["source_rev", POSITION_FIELD])
    stored: dict[str, tuple[str, int]] = {}
    for record in records:
        payload = record.payload or {}
        source_rev, position = payload.get("source_rev"), payload.get(POSITION_FIELD)
        if isinstance(source_rev, str) and source_rev and type(position) is int:
            stored[str(record.id)] = (source_rev, position)
    whole = await positioned_revisions(
        reader, collection, list(dict.fromkeys(source_rev for source_rev, _ in stored.values())))
    return [_Place(rank, hit, *stored[hit.chunk_id]) for rank, hit in enumerate(hits)
            if hit.chunk_id in stored and stored[hit.chunk_id][0] in whole]


def _ranges(places: Sequence[_Place]) -> list[tuple[str, int, int]]:
    """(source_rev, first, last) of the positions within reach, overlapping ones as one."""
    ranges: list[tuple[str, int, int]] = []
    for source_rev, position in sorted({(place.source_rev, place.position) for place in places}):
        first, last = max(position - REACH, 0), position + REACH
        if ranges and ranges[-1][0] == source_rev and first <= ranges[-1][2] + 1:
            first = ranges.pop()[1]
        ranges.append((source_rev, first, last))
    return ranges


async def _scores(
    scorer: BatchReader, collection: str, vectors: Sequence[list[float]], places: Sequence[_Place],
    held: Sequence[str],
) -> dict[str, tuple[float, dict[str, Any]]]:
    """Each candidate's best score over the question's vectors (a split or anchored question has
    several) and its place: one request, one query per vector. `exact`: the filter leaves a few
    hundred points, which the server scores on the stored vectors, never on quantized ones."""
    from qdrant_client import models

    ranges = _ranges(places)
    near = models.Filter(
        should=[models.Filter(must=[
            models.FieldCondition(key="source_rev", match=models.MatchValue(value=source_rev)),
            models.FieldCondition(key=POSITION_FIELD, range=models.Range(gte=first, lte=last)),
        ]) for source_rev, first, last in ranges],
        must_not=[models.HasIdCondition(has_id=list(held))],
    )
    responses = await scorer.query_batch_points(collection, requests=[
        models.QueryRequest(
            query=vector, using="dense", filter=near, params=models.SearchParams(exact=True),
            limit=sum(last - first + 1 for _, first, last in ranges), with_payload=_SCORED_FIELDS)
        for vector in vectors
    ])
    best: dict[str, tuple[float, dict[str, Any]]] = {}
    for response in responses:
        for point in response.points:
            chunk_id = str(point.id)
            if chunk_id not in best or point.score > best[chunk_id][0]:
                best[chunk_id] = (point.score, point.payload or {})
    return best


def _candidates(
    scored: dict[str, tuple[float, dict[str, Any]]], places: Sequence[_Place],
    product: str | None, version: str | None,
) -> list[_Candidate]:
    """The scored passages in the request's scope and their hit's product and version, best first;
    equal scores by the best-ranked hit within reach, then by position."""
    by_document: dict[str, list[_Place]] = {}
    for place in places:
        by_document.setdefault(place.source_rev, []).append(place)
    out: list[_Candidate] = []
    for chunk_id, (score, payload) in scored.items():
        # The request's own filter: both fields are stored, the position as a number.
        source_rev, position = payload["source_rev"], payload[POSITION_FIELD]
        around = [place for place in by_document.get(source_rev, ())
                  if abs(place.position - position) <= REACH]
        if not around:
            continue
        parent = min(around, key=lambda place: (abs(place.position - position), place.rank))
        hit_scope = {"product": parent.hit.product, "version": parent.hit.version}
        if ScopeCheck(product, version, hit_scope)(payload):
            out.append(_Candidate(chunk_id, score, source_rev, position, parent,
                                  min(place.rank for place in around)))
    return sorted(out, key=lambda one: (-one.score, one.first_rank, one.position))


async def _take(
    reader: StoredChunkReader, collection: str, ordered: Sequence[_Candidate], budget: int,
) -> tuple[list[tuple[_Candidate, SearchHit]], int]:
    """The candidates that fit, best first, one that does not is passed over; and their tokens, by
    the packer's own estimate of a whole excerpt."""
    taken: list[tuple[_Candidate, SearchHit]] = []
    left = budget
    for start in range(0, len(ordered), TEXTS_PER_READ):
        if left < LEAST_TOKENS:
            break
        batch = ordered[start:start + TEXTS_PER_READ]
        records = await reader.retrieve(
            collection, [one.chunk_id for one in batch], with_payload=True)
        payloads = {str(record.id): record.payload or {} for record in records}
        for one in batch:
            if left < LEAST_TOKENS:
                break
            if one.chunk_id not in payloads:
                continue
            chunk = hit_from_payload(one.chunk_id, payloads[one.chunk_id], one.parent.hit.score)
            price = priced_excerpt_tokens(chunk)
            if price <= left:
                left -= price
                taken.append((one, chunk))
    return taken, budget - left


async def add_near(
    reader: StoredChunkReader | None, settings: Settings, hits: list[SearchHit],
    vectors: Sequence[list[float]], *, product: str | None, version: str | None,
) -> tuple[list[SearchHit], NearOutcome]:
    """The hits, then the chosen passages in reading order, document by document in the order of
    their best-ranked hit, under 'evidence_timeout_s'. Each keeps its own cite and carries, as a
    reading-window chunk does, the slot packing drops it by: the lowest score goes first, before
    any other entry is cut.

    Any failure returns 'hits' itself; cancellation propagates."""
    retrieved = [hit for hit in hits if not isinstance(hit, NeighbourHit)]
    if not retrieved:
        return hits, NearOutcome("skipped", reason="no_hits")
    if not vectors:
        return hits, NearOutcome("skipped", reason="no_vector")
    if reader is None:
        return hits, NearOutcome("fallback", reason="no_reader")
    collection = settings.qdrant_collection
    try:
        async with asyncio.timeout(settings.evidence_timeout_s):
            places = await _places(reader, collection, retrieved)
            if not places:
                _log_no_positions(collection)
                return hits, NearOutcome("skipped", reason="no_positions")
            scored = await _scores(
                cast(BatchReader, reader), collection, vectors, places, [hit.chunk_id for hit in hits])
            ordered = _candidates(scored, places, product, version)
            taken, tokens = await _take(reader, collection, ordered, settings.answer_near_tokens)
    except TimeoutError:
        log.warning("near passages timed out; packing the hits unchanged")
        return hits, NearOutcome("fallback", reason="timeout")
    except Exception as exc:  # noqa: BLE001 — an optional stage must not fail the answer
        cause = exc.exceptions[0] if isinstance(exc, ExceptionGroup) else exc
        log.warning("near passages failed (%s); packing the hits unchanged", error_type(cause))
        return hits, NearOutcome("fallback", reason="lookup_error")
    best_rank: dict[str, int] = {}
    for place in places:
        best_rank.setdefault(place.source_rev, place.rank)
    near: list[tuple[int, int, SearchHit]] = []
    for slot, (one, chunk) in enumerate(taken):
        neighbour = NeighbourHit(
            **chunk.model_dump(), neighbour_of=one.parent.hit.chunk_id).in_window(slot)
        near.append((best_rank[one.source_rev], one.position,
                     neighbour.with_header_of(chunk) if settings.answer_currency_line_enabled else neighbour))
    near.sort(key=lambda entry: entry[:2])
    return [*hits, *(hit for _, _, hit in near)], NearOutcome(
        "chosen", added=len(near), tokens=tokens, candidates=len(ordered))
