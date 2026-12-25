# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Document front on the answer path: the first chunks of the one document a question names.

With ANSWER_DOCUMENT_FRONT_CHUNKS above 0, a question that names one document number and
nothing else that a manual documents gets that document's first chunks in reading order beside
its ranked hits (docs/agent.md#document-front): what a manual is and covers stands there, where
the question's own words rarely rank. The document must be the only stored one the number
matches and must store reading_position; otherwise, and on any read failure, the hits are
unchanged. No model call, no search.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from rosetta.agent import chat_topic
from rosetta.agent.answer import names_subject
from rosetta.agent.answer_expand import POSITION_FIELD
from rosetta.agent.core_ports import StoredChunkReader
from rosetta.config import Settings
from rosetta.logs import error_type
from rosetta.regexes import DOCNO_RE
from rosetta.retrieve.filters import build_scope_filter, parse_query
from rosetta.retrieve.query import NeighbourHit, SearchHit, hit_from_payload
from rosetta.zos_names import names_apart

if TYPE_CHECKING:
    from qdrant_client import models

log = logging.getLogger(__name__)

# A document number as typed, with whatever edition tail follows it.
_NUMBER_RE = re.compile(DOCNO_RE.pattern + r"[\w-]*", re.IGNORECASE)
# The stored fields whose words say which document it is, not what is inside it.
_TITLE_FIELDS = ("title", "product", "version", "vendor")

FrontMode = Literal["read", "skipped", "fallback"]
FrontReason = Literal[
    "no_hit", "several_documents", "no_positions", "incomplete", "other_name",
    "no_reader", "timeout", "lookup_error"]


@dataclass(frozen=True)
class FrontOutcome:
    """What the stage did for a question naming one document: fixed labels and a count, no text."""

    mode: FrontMode
    added: int = 0
    reason: FrontReason | None = None

    def span_attributes(self) -> dict[str, str | int]:
        attributes: dict[str, str | int] = {
            "rag.document_front_mode": self.mode, "rag.document_front_added": self.added}
        if self.reason is not None:
            attributes["rag.document_front_reason"] = self.reason
        return attributes


@dataclass(frozen=True)
class NamedDocument:
    """The doc ids one document number stands for (every edition when it gives none), and the
    other name-shaped words of the question, case-folded."""

    doc_ids: tuple[str, ...]
    names: frozenset[str]


def named_document(texts: Iterable[str | None]) -> NamedDocument | None:
    """The one document the texts name, or None: no document number, two of them, or beside it
    a message id, a member, or a system or abend code."""
    doc_ids: set[str] = set()
    numbers: set[str] = set()
    names: set[str] = set()
    for text in map(names_apart, filter(None, texts)):
        rest = _NUMBER_RE.sub(" ", text)
        if names_subject(rest):
            return None
        doc_ids.update(parse_query(text).doc_ids)
        numbers.update("-".join(m.group(1).upper().split("-")[:2]) for m in _NUMBER_RE.finditer(text))
        names |= chat_topic.name_words(rest)
    if not doc_ids or len(numbers) != 1:
        return None
    return NamedDocument(tuple(sorted(doc_ids)), frozenset(names))


async def _first_chunks(
    reader: StoredChunkReader, settings: Settings, named: NamedDocument,
    product: str | None, version: str | None,
) -> list[models.Record]:
    """One read of every point of the named documents in the request's scope that is among the
    first chunks or stores no position, stopping one past the count: a second document, a
    second revision or a document without positions therefore always shows."""
    from qdrant_client import models

    count = settings.answer_document_front_chunks
    scope = build_scope_filter(product=product, version=version)
    found, _ = await reader.scroll(
        settings.qdrant_collection,
        scroll_filter=models.Filter(must=[
            models.FieldCondition(key="doc_id", match=models.MatchAny(any=list(named.doc_ids))),
            *(scope.must if scope is not None and isinstance(scope.must, list) else []),
            models.Filter(should=[
                models.FieldCondition(key=POSITION_FIELD, range=models.Range(lt=count)),
                models.IsEmptyCondition(is_empty=models.PayloadField(key=POSITION_FIELD)),
            ]),
        ]),
        limit=count + 1, with_payload=True,
    )
    return found


def _refusal(records: Sequence[models.Record], named: NamedDocument, count: int) -> FrontReason | None:
    """Why the records are not the front of exactly one stored document, else None."""
    payloads = [record.payload or {} for record in records]
    if len({payload.get("source_rev") for payload in payloads}) > 1:
        return "several_documents"
    positions = [payload.get(POSITION_FIELD) for payload in payloads]
    if any(type(position) is not int for position in positions):
        return "no_positions"
    if not positions or len(positions) > count or set(positions) != set(range(len(positions))):
        return "incomplete"
    title = " ".join(str(payloads[0].get(field) or "") for field in _TITLE_FIELDS)
    if not named.names <= chat_topic.all_words(title):
        return "other_name"   # it asks about something the document may describe further in
    return None


async def read_front(
    reader: StoredChunkReader | None, settings: Settings, hits: list[SearchHit],
    named: NamedDocument, *, product: str | None, version: str | None,
) -> tuple[list[SearchHit], FrontOutcome]:
    """The hits, then the named document's first chunks that are not among them, in reading
    order, under 'evidence_timeout_s'. Each is a neighbour of the document's best hit, in the
    slots before every reading-window chunk's: packing gives them only the room the other
    entries leave and drops the last of them first.

    Any failure returns 'hits' itself; cancellation propagates."""
    parent = next((hit for hit in hits
                   if hit.doc_id in named.doc_ids and not isinstance(hit, NeighbourHit)), None)
    if parent is None:
        return hits, FrontOutcome("skipped", reason="no_hit")
    if reader is None:
        return hits, FrontOutcome("fallback", reason="no_reader")
    try:
        async with asyncio.timeout(settings.evidence_timeout_s):
            records = await _first_chunks(reader, settings, named, product, version)
        reason = _refusal(records, named, settings.answer_document_front_chunks)
        if reason is not None:
            return hits, FrontOutcome("skipped", reason=reason)
        held = {hit.chunk_id for hit in hits}
        stored = [hit_from_payload(str(record.id), record.payload or {}, parent.score)
                  for record in sorted(records, key=lambda r: (r.payload or {})[POSITION_FIELD])
                  if str(record.id) not in held]
        front: list[SearchHit] = []
        for slot, chunk in enumerate(stored, start=-len(stored)):
            neighbour = NeighbourHit(**chunk.model_dump(), neighbour_of=parent.chunk_id).in_window(slot)
            front.append(neighbour.with_header_of(chunk)
                         if settings.answer_currency_line_enabled else neighbour)
    except TimeoutError:
        log.warning("document front timed out; packing the hits unchanged")
        return hits, FrontOutcome("fallback", reason="timeout")
    except Exception as exc:  # noqa: BLE001 — an optional stage must not fail the answer
        log.warning("document front failed (%s); packing the hits unchanged", error_type(exc))
        return hits, FrontOutcome("fallback", reason="lookup_error")
    return [*hits, *front], FrontOutcome("read", added=len(front))
