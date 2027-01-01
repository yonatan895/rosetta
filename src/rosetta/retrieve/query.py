"""Hybrid retrieval: dense + BM25 prefetch with filters, fused with local RRF.

Why local RRF instead of Qdrant's FusionQuery.RRF: per-prefetch weights are
required ([1,3] when identifiers are present, else [1,1]) and k=2. Qdrant's
server-side RRF does not expose weights. Two filtered prefetch queries, fused
here, preserve the "filters in prefetch" contract. architecture.md 4.5.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Coroutine, Sequence
from functools import lru_cache
from itertools import zip_longest
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from opentelemetry import trace
from opentelemetry.trace import SpanKind
from pydantic import BaseModel, ConfigDict, PrivateAttr
from qdrant_client import models
from qdrant_client.http.exceptions import UnexpectedResponse

if TYPE_CHECKING:
    from rosetta.config import Settings

from rosetta.logs import error_type, json_log
from rosetta.ports import (
    BM25_HEADINGS,
    RERANK_FAILED,
    WORD_SEARCH_ONLY,
    AsyncReaderAdapter,
    BatchReader,
    DenseUnavailable,
    Embedder,
    QdrantReader,
    Reranker,
)
from rosetta.retrieve.filters import (
    MessageNumber,
    QueryIdentifiers,
    build_alternative_filters,
    build_fallback_filter,
    build_filter,
    build_scope_filter,
    carried_identifiers,
    documented_form_filter,
    message_numbers,
    parse_query,
    query_kind,
)
from rosetta.retrieve.hebrew import (
    VARIANT_MAX_TERMS,
    marker_prefixes,
    parse_prefixes,
    sparse_variant_text,
)
from rosetta.retrieve.index_door import IndexDoor, PassageReader, Scope
from rosetta.retrieve.name_phrase import (
    dataset_names,
    phrase_filter,
    phrase_slots,
)
from rosetta.retrieve.screen import screen_query
from rosetta.retrieve.split import split_query
from rosetta.tracing import bind_module_tracer, start_as_current_span

# Proxy tracer: no-op until a real provider is installed (issue #83 — the
# agent's lifespan installs one when OTEL_EXPORTER_OTLP_ENDPOINT is set).
tracer = trace.get_tracer("rosetta.retrieve")
log = logging.getLogger("retrieve")
bind_module_tracer(__name__, "tracer", "rosetta.retrieve")

PREFETCH_LIMIT = 40  # equals Settings.retrieve_prefetch_limit's default: the depth without settings
RRF_K = 60  # equals Settings.rrf_k (#860); also the default k of the split merges
RRF_WEIGHTS_IDENTIFIER = (1.0, 3.0)  # (dense, bm25): identifiers favor exact terms
RRF_WEIGHTS_NL = (1.0, 1.0)
# Ranked candidates one exact identifier lookup reads; the one headed by the identifier leads.
IDENTIFIER_LOOKUP_WINDOW = 8


RETRIEVE_PAYLOAD_FIELDS: tuple[str, ...] = (
    "doc_id",
    "title",
    "heading_path",
    "page_label",
    "chunk_type",
    "product",
    "version",
    "message_ids",
    "text",
    # Atomic-unit spans (issue #368): additive fetch, never filtered or
    # ranked on — ranking/filter behavior is byte-identical with or without.
    "units",
    # Physical PDF page span, 0-based inclusive (issue #271): the citation
    # fallback when printed labels cannot locate the chunk, and the
    # diversification page key.
    "page_start",
    "page_end",
    # The number the pages print (docs/ingest.md#printed-page): read only for the citation.
    "printed_page",
)
# The stored header fields the currency line reads (docs/agent.md, "The currency line"). They
# are asked for only with ANSWER_CURRENCY_LINE_ENABLED, so without it every Qdrant request is
# unchanged; a hit carries them privately (never in a response, a frame or the prompt).
CURRENCY_PAYLOAD_FIELDS: tuple[str, ...] = ("header_version", "header_owner", "header_status")


def retrieve_payload_fields(settings: Settings | None) -> tuple[str, ...]:
    """The payload a retrieval asks for: the fixed fields, and the currency fields when on."""
    if settings is not None and settings.answer_currency_line_enabled:
        return (*RETRIEVE_PAYLOAD_FIELDS, *CURRENCY_PAYLOAD_FIELDS)
    return RETRIEVE_PAYLOAD_FIELDS


# Stored title / heading_path / page_label are untrusted PDF metadata (/Title,
# outline, /PageLabels; issue #998). Serving bounds and sanitizes them, so a
# stored corpus is protected without re-ingest, and a 60 KB title can never
# grow a header that starves the prompt (issue #1008). Real values sit far
# below these bounds.
CITE_TITLE_MAX_CHARS = 200
CITE_HEADING_MAX_CHARS = 400
CITE_LABEL_MAX_CHARS = 32
_CITE_ELLIPSIS = "\u2026"
# Control (incl. newline/tab) and line/paragraph separators read as a space;
# format characters (bidi overrides, zero-width) and lone surrogates vanish.
_CITE_SPACE_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})
_CITE_DROP_CATEGORIES = frozenset({"Cf", "Cs"})
# The cite's own field markers: an IBM doc number (CITATION_LINE_RE's form)
# and a `p.`/`pp.` page designation with its leading separator and page token.
_CITE_DOCNO_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2,4}\d{2}-\d{4}(?:-\d{2})?(?![0-9])")
_CITE_PAGE_MARK_RE = re.compile(r"[\s,\uff0c]*\b[Pp]{1,2}\.(?:\s*[^\s,\uff0c]+)?")


def clean_cite_field(value: str, limit: int) -> str:
    """One stored citation field as single-line display text: control and
    separator characters become spaces, format/bidi/zero-width characters
    are dropped, whitespace collapses, and the result is bounded to `limit`
    characters (an ellipsis marks the cut). Idempotent."""
    out: list[str] = []
    # Bound the work as well as the output: a pathological field is cut
    # before the per-character pass.
    for ch in value[: limit * 8]:
        category = unicodedata.category(ch)
        if category in _CITE_DROP_CATEGORIES:
            continue
        out.append(" " if category in _CITE_SPACE_CATEGORIES else ch)
    text = " ".join("".join(out).split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + _CITE_ELLIPSIS
    return text


def plain_page_label(value: str) -> str:
    """The stored printed label when it is one plain location, else "" (the
    cite then names the physical PDF page). A label that is over the bound
    or carries a comma, a page designation, the words "PDF page" or a doc number
    could fabricate a second location in the cite, so it is never cited (issue #998)."""
    label = clean_cite_field(value, CITE_LABEL_MAX_CHARS + 1)
    if (
        len(label) > CITE_LABEL_MAX_CHARS
        or "," in label
        or "\uff0c" in label
        or _CITE_PAGE_MARK_RE.search(label)
        or "pdf page" in label.casefold()
        or _CITE_DOCNO_RE.search(label)
    ):
        return ""
    return label


def _cite_part(text: str, doc_id: str) -> str:
    """A title or heading as cite text: page designations and doc numbers
    other than this hit's own are removed, so stored metadata can never make
    the cite name a second page or a document that was not ingested."""
    own = {doc_id}
    if base := re.match(r"[A-Z]{2,4}\d{2}-\d{4}", doc_id):
        own.add(base.group(0))
    text = _CITE_PAGE_MARK_RE.sub("", text)
    text = _CITE_DOCNO_RE.sub(lambda m: m.group(0) if m.group(0) in own else "", text)
    text = re.sub(r"\s+(?=[,\uff0c])", "", text)
    text = re.sub(r"([,\uff0c])(?:\s*[,\uff0c])+", r"\1", text)
    return " ".join(text.split()).strip(" ,\uff0c")


# What ingest stores as printed_page; any other text is not read as a page number.
_PRINTED_PAGE_RE = re.compile(r"[0-9]{1,4}(?:\N{EN DASH}[0-9]{1,4})?")


def format_citation(
    doc_id: str,
    title: str,
    heading_path: str,
    page_label: str,
    page_start: int | None = None,
    page_end: int | None = None,
    printed_page: str = "",
) -> str:
    """SA22-7592-05 z/OS MVS Init..., IEASYSxx > LFAREA, p. 1-17

    The citation shape contract; cites.is_citation_shaped validates this shape
    on LLM output. A printed label range wins when ingest stored one (every
    page in the span labeled). Otherwise the physical PDF span is cited as
    `p. PDF n` / `p. PDF n–m` (1-based, issue #271): a location an engineer
    can open in the retained PDF, never a guessed printed folio. Where that
    PDF page would be all the cite says (also as a label that only repeats it)
    and the pages print another number, it names both: `p. 25 (PDF page 47)`.
    Legacy points without a physical page keep the page-less form.

    Title, heading and label are sanitized and bounded here (issue #998), so
    every cite is one line with exactly one doc number and at most one page
    designation, whatever the stored metadata says."""
    title = _cite_part(clean_cite_field(title, CITE_TITLE_MAX_CHARS), doc_id)
    heading_path = _cite_part(clean_cite_field(heading_path, CITE_HEADING_MAX_CHARS), doc_id)
    page_label = plain_page_label(page_label)
    parts = [f"{doc_id} {title}".strip(), heading_path]
    cite = ", ".join(p for p in parts if p)
    pdf_page = ""
    if page_start is not None:
        first = page_start + 1
        last = (page_end if page_end is not None and page_end >= page_start else page_start) + 1
        pdf_page = f"{first}" if first == last else f"{first}\N{EN DASH}{last}"
    if (
        pdf_page
        and page_label in ("", pdf_page)
        and printed_page != pdf_page
        and _PRINTED_PAGE_RE.fullmatch(printed_page)
        # A number for each end of the span, or one for its one page.
        and ("\N{EN DASH}" in printed_page) == ("\N{EN DASH}" in pdf_page)
    ):
        return f"{cite}, p. {printed_page} (PDF page {pdf_page})"
    if page_label:
        cite += f", p. {page_label}"
    elif pdf_page:
        cite += f", p. PDF {pdf_page}"
    return cite


type ScriptPlace = Literal["guidance", "shelf", "example"]


class SearchHit(BaseModel):
    model_config = ConfigDict(frozen=True)

    chunk_id: str
    score: float
    cite: str
    heading: str
    text: str
    doc_id: str
    title: str
    page_label: str
    chunk_type: str
    message_ids: tuple[str, ...]
    product: str | None = None
    version: str | None = None
    rerank_score: float | None = None
    # Persisted unit spans, [start, end, kind] triples over the stripped
    # chunk text (issue #368). None = legacy point or uncapped block: the
    # pack stage redetects with the shared chunk detectors. () = known
    # prose: legacy character truncation applies.
    units: tuple[tuple[int, int, str], ...] | None = None
    # Physical PDF page span, 0-based inclusive (issue #271). None = not
    # projected (legacy point or a hit built outside _to_hit).
    page_start: int | None = None
    page_end: int | None = None
    # The chunk's stored currency header fields (CURRENCY_PAYLOAD_FIELDS), when its payload held
    # them. Private: never dumped, so no response, frame or schema changes.
    _header: tuple[tuple[str, str], ...] = PrivateAttr(default=())
    # True for a hit in a place the question's identifiers left free
    # (RETRIEVE_IDENTIFIER_FILL_ENABLED). Private: never dumped; candidate selection runs on a
    # list that holds one, and pins the hits without it.
    _fills_free_place: bool = PrivateAttr(default=False)
    # The question's identifiers this hit's stored chunk carries; read only with
    # ANSWER_SELECT_IDENTIFIERS_ENABLED on. Private: never dumped.
    _carried: frozenset[str] = PrivateAttr(default=frozenset())

    # Why a request for a script holds this hit among its first places
    # (ANSWER_SCRIPT_PLACES_ENABLED), "" for every other hit. Private: never dumped.
    _placed_as: ScriptPlace | Literal[""] = PrivateAttr(default="")

    def placed_as(self) -> ScriptPlace | Literal[""]:
        return self._placed_as

    # The stored passages a placed hit was joined from; () for one stored passage. Private: never dumped.
    _parts: tuple[str, ...] = PrivateAttr(default=())

    def parts(self) -> tuple[str, ...]:
        return self._parts or (self.chunk_id,)

    # The languages that its label names, in a request for a script that names two; "" otherwise. Private: never dumped.
    _placed_for: str = PrivateAttr(default="")

    def placed_for(self) -> str:
        return self._placed_for

    def as_placed(self, kind: ScriptPlace, parts: tuple[str, ...] = (), languages: str = "") -> SearchHit:
        """A copy of this hit marked with the kind of first place it takes."""
        copy = self.model_copy()
        copy._placed_as, copy._parts, copy._placed_for = kind, parts, languages
        return copy

    def carried(self) -> frozenset[str]:
        return self._carried

    def carrying(self, identifiers: frozenset[str]) -> SearchHit:
        """A copy of this hit marked with the question's identifiers its chunk carries."""
        copy = self.model_copy()
        copy._carried = identifiers
        return copy

    def fills_free_place(self) -> bool:
        return self._fills_free_place

    def as_fill(self) -> SearchHit:
        """A copy of this hit marked as filling a place the identifiers left free."""
        copy = self.model_copy()
        copy._fills_free_place = True
        return copy

    def stored_header(self) -> dict[str, str]:
        return dict(self._header)

    def with_header_of(self, other: SearchHit) -> SearchHit:
        """This hit carrying the other hit's stored header fields (one rebuilt from a dump)."""
        self._header = other._header
        return self


def _payload_page(raw: object) -> int | None:
    """Fail-closed page parse: only a non-negative int (never bool) counts."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return None
    return raw


def _parse_unit_spans(raw: object) -> tuple[tuple[int, int, str], ...] | None:
    """Fail-closed span parse: any malformation yields None (pack falls back
    to shared redetection) rather than an invented boundary."""
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        return None
    spans: list[tuple[int, int, str]] = []
    for entry in raw:
        if not isinstance(entry, (list, tuple)) or len(entry) != 3:
            return None
        start, end, kind = entry
        if (
            not isinstance(start, int)
            or not isinstance(end, int)
            or isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(kind, str)
            or kind not in ("atomic", "prose")
            or not (0 <= start <= end)
        ):
            return None
        spans.append((start, end, kind))
    return tuple(spans)


class NeighbourHit(SearchHit):
    """A stored chunk next to a retrieved hit in reading order (issue #1314,
    answer path only): its own chunk id, cite, text and units, the parent
    hit's `score` (it was never ranked) and the parent's chunk id. A
    retrieved hit is a plain `SearchHit` and carries no such key."""

    neighbour_of: str
    # The reading window's slot (docs/agent.md#reading-window): the order in which window
    # chunks were kept, nearest first then by hit rank, so packing drops the highest slot
    # first; the document front's chunks take the slots below 0, before every window chunk.
    # None for a neighbour of the page-limited walk. Private: never dumped.
    _window_slot: int | None = PrivateAttr(default=None)

    def window_slot(self) -> int | None:
        return self._window_slot

    def in_window(self, slot: int) -> NeighbourHit:
        """This neighbour, marked as the reading window's chunk kept in 'slot'."""
        self._window_slot = slot
        return self

    def out_of_window(self) -> NeighbourHit:
        """A copy of this neighbour without a window slot: an ordinary entry again."""
        copy = self.model_copy()
        copy._window_slot = None
        return copy


def window_slot(hit: SearchHit) -> int | None:
    """The reading-window slot of a packed entry; None for every other hit."""
    return hit.window_slot() if isinstance(hit, NeighbourHit) else None


def _to_hit(point: models.ScoredPoint, score: float) -> SearchHit:
    return hit_from_payload(str(point.id), point.payload or {}, score)


def hit_from_payload(chunk_id: str, payload: dict[str, Any], score: float) -> SearchHit:
    """The one stored-payload-to-hit conversion: retrieval's ranked points
    and the answer path's neighbour chunks (issue #1314) both come through
    here, so a chunk reads the same however it was found."""
    doc_id = str(payload.get("doc_id") or "")
    # Served fields are bounded, single-line display text (issue #998); the
    # cite additionally drops foreign doc numbers and page designations.
    title = clean_cite_field(str(payload.get("title") or ""), CITE_TITLE_MAX_CHARS)
    heading = clean_cite_field(str(payload.get("heading_path") or ""), CITE_HEADING_MAX_CHARS)
    page_label = plain_page_label(str(payload.get("page_label") or ""))
    page_start = _payload_page(payload.get("page_start"))
    page_end = _payload_page(payload.get("page_end"))
    if page_start is None or page_end is None or page_end < page_start:
        # Legacy point (no page_end) or malformed span: single page.
        page_end = page_start
    hit = SearchHit(
        chunk_id=chunk_id,
        score=score,
        cite=format_citation(doc_id, title, heading, page_label, page_start, page_end,
                             str(payload.get("printed_page") or "")),
        heading=heading,
        text=str(payload.get("text") or ""),
        doc_id=doc_id,
        title=title,
        page_label=page_label,
        chunk_type=str(payload.get("chunk_type") or "narrative"),
        product=payload.get("product"),
        version=payload.get("version"),
        message_ids=tuple(payload.get("message_ids") or []),
        units=_parse_unit_spans(payload.get("units")),
        page_start=page_start,
        page_end=page_end,
    )
    hit._header = tuple(
        (key, value) for key in CURRENCY_PAYLOAD_FIELDS if isinstance(value := payload.get(key), str))
    return hit


def entry_headed(text: str, ids: Sequence[str]) -> bool:
    """True when some line of `text` BEGINS with one of the requested message
    ids (issue #922): the chunk holds that id's entry heading. A running
    header or chapter title that only names the id inside a range or a title
    ("Chapter 6. IEE messages (IEE400I - IEE699I)") starts with other text, so
    it never counts. Same start-of-line rule as the prompt packer's
    `_requested_identifiers`; no payload field and no vendor format is read."""
    if not ids or not text:
        return False
    alts = "|".join(re.escape(i) for i in sorted(ids, key=len, reverse=True))
    return re.search(rf"^[^\w\n]*(?:{alts})(?!\w)", text, re.IGNORECASE | re.MULTILINE) is not None


def leading_title_section(payload: dict) -> bool:
    """True when the chunk is the leading section under the document title.

    The outline rules put every page before a document's first kept bookmark
    under the document title (#1001), and that section starts at the
    document's first page unless the pages before it are skipped by name. A
    document with no outline gives the same heading path to its body windows
    (`fallback_sections`), so the heading alone also matches body text: 2452
    of the 2891 stored title-headed chunks start past page 0. Requiring
    `page_start == 0` keeps those out (a leading section that begins after
    skipped front matter is conservatively not demoted). A missing or
    malformed page never counts, so legacy points keep their order."""
    page = payload.get("page_start")
    if type(page) is not int or page != 0:
        return False
    title = str(payload.get("title") or "").strip()
    return bool(title) and str(payload.get("heading_path") or "").strip() == title


def _prefer_section_on_ties(
    ranked: list[tuple[str, float]], by_id: dict[str, models.ScoredPoint]
) -> list[tuple[str, float]]:
    """Resolve an exact fusion tie between a document's leading title section
    and a section chunk of another document in favour of the section chunk
    (issue #1100).

    The legs can each rank a different chunk first; their RRF sums then tie
    exactly (one `weight/(k+1)` each) and insertion order — dense leg first —
    decided the order. That let the leading title section take rank 1 from the
    body chunk that answers the question. Only *leading* title sections move
    (`leading_title_section`: page 0 and heading path == title), so a
    no-outline document's body windows keep their rank. Only *cross-document*
    ties move: a tie inside one document keeps RRF order, and a strictly
    higher-scoring title chunk is never demoted. Every other score and the
    order inside each group are untouched."""
    out = list(ranked)
    start = 0
    while start < len(out):
        end = start + 1
        while end < len(out) and out[end][1] == out[start][1]:
            end += 1
        if end - start > 1:
            group = out[start:end]
            leading = {key: leading_title_section(by_id[key].payload or {}) for key, _ in group}
            doc = {key: str((by_id[key].payload or {}).get("doc_id") or "") for key, _ in group}
            demoted = {
                key
                for key, _ in group
                if leading[key]
                and any(
                    not leading[other] and doc[other] != doc[key]
                    for other, _ in group
                )
            }
            if demoted:
                out[start:end] = [kv for kv in group if kv[0] not in demoted] + [
                    kv for kv in group if kv[0] in demoted
                ]
        start = end
    return out


def rrf_fuse(
    dense: list[models.ScoredPoint],
    sparse: list[models.ScoredPoint],
    weights: tuple[float, float],
    k: int = RRF_K,
    limit: int = 8,
    type_boosts: dict[str, float] | None = None,
    entry_ids: Sequence[str] = (),
) -> list[SearchHit]:
    """Weighted RRF over the two legs. `entry_ids` (the query's message ids,
    issue #922): candidates whose text has an entry heading for one of them
    rank above candidates that only mention it, RRF order kept inside each
    group. A range endpoint repeated in every page's running header makes
    dozens of chunks match the exact-id filter; only the entry is the answer.
    Empty `entry_ids` leaves the entry-headed pass byte-identical. Exact
    cross-document ties keep a section chunk above a document's leading title
    section (`_prefer_section_on_ties`, issue #1100)."""
    by_id: dict[str, models.ScoredPoint] = {}
    scores: dict[str, float] = defaultdict(float)
    for weight, points, leg in zip(weights, (dense, sparse), ("dense", "bm25"), strict=True):
        for rank, point in enumerate(points):
            key = str(point.id)
            by_id[key] = point
            contrib = weight / (k + rank + 1)
            if leg == "bm25" and type_boosts:
                # Per-type sparse boost (issue #216): syntax/table chunks
                # earn their factor; unknown/missing types score 1.0, and a
                # None/empty mapping keeps legacy fusion byte-identical.
                payload = point.payload or {}
                ctype = payload.get("chunk_type")
                if isinstance(ctype, str):
                    contrib *= type_boosts.get(ctype, 1.0)
            scores[key] += contrib
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    ranked = _prefer_section_on_ties(ranked, by_id)
    if entry_ids:
        headed = {
            key: entry_headed(str((by_id[key].payload or {}).get("text") or ""), entry_ids)
            for key, _ in ranked
        }
        ranked = [kv for kv in ranked if headed[kv[0]]] + [kv for kv in ranked if not headed[kv[0]]]
    return [_to_hit(by_id[key], score) for key, score in ranked[:limit]]


def max_split_hits(
    lists: list[list[SearchHit]],
    k: int = RRF_K,
    limit: int = 8,
) -> list[SearchHit]:
    """Best-evidence fusion over comparative peer rankings (issue #214).

    Takes each doc's MAXIMUM 1/(k+rank+1) across paths instead of the sum:
    RRF-sum lets shared-context noise ranking mid in both legs outscore an
    entity-focused rank-1 (measured: IGW-messages 0.2+0.2=0.4 past a focused
    0.33 on holdout CMP-14). Peers are equals, so no weights — first-seen
    hit wins ties by stability (leg-1 order). Score becomes the max so
    downstream legs see one scale.
    """
    by_id: dict[str, SearchHit] = {}
    scores: dict[str, float] = {}
    for hits in lists:
        for rank, hit in enumerate(hits):
            key = hit.chunk_id
            if key not in by_id:
                by_id[key] = hit
            score = 1.0 / (k + rank + 1)
            if score > scores.get(key, 0.0):
                scores[key] = score
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return [by_id[key].model_copy(update={"score": score}) for key, score in ranked]


def interleave_split_hits(
    lists: list[list[SearchHit]],
    k: int = RRF_K,
    limit: int = 8,
    docs_per_side: int | None = None,
) -> list[SearchHit]:
    """Comparative merge by distinct document per side (issue #825).

    Each side's chunks collapse to its documents in rank order (a document's
    best chunk); the sides then take turns, each placing its next document
    not yet shown. The remaining chunks follow in best-evidence order
    (`max_split_hits`). Chunk-level max merging put a side's second-best
    document near rank 2r, behind extra chunks of documents already shown
    (dev CMP-06: rank 22, outside the top 8). Top-1 is unchanged: both orders
    start with the first side's rank-1 chunk. Scores become 1/(k+position+1)
    so downstream legs (diversify backfill, rerank fusion) see one scale.

    `docs_per_side` (split_head_docs: RETRIEVE_SPLIT_MERGE) ends the turns after that many
    documents of each side, so a side's later documents rank by evidence beside further chunks
    of the documents already shown; None takes turns until no side has a new document.
    """
    per_side: list[list[SearchHit]] = []
    for hits in lists:
        docs: set[str] = set()
        best: list[SearchHit] = []
        for hit in hits:
            if hit.doc_id not in docs:
                docs.add(hit.doc_id)
                best.append(hit)
        per_side.append(best)
    head: list[SearchHit] = []
    shown: set[str] = set()
    cursors = [0] * len(per_side)
    placed = True
    turns = 0
    while placed and (docs_per_side is None or turns < docs_per_side):
        placed = False
        turns += 1
        for side, best in enumerate(per_side):
            while cursors[side] < len(best) and best[cursors[side]].doc_id in shown:
                cursors[side] += 1
            if cursors[side] < len(best):
                hit = best[cursors[side]]
                cursors[side] += 1
                shown.add(hit.doc_id)
                head.append(hit)
                placed = True
    head_ids = {hit.chunk_id for hit in head}
    tail = [
        hit for hit in max_split_hits(lists, k, sum(len(hits) for hits in lists))
        if hit.chunk_id not in head_ids
    ]
    return [
        hit.model_copy(update={"score": 1.0 / (k + position + 1)})
        for position, hit in enumerate((head + tail)[:limit])
    ]


# Documents each side of a comparison places in turn under RETRIEVE_SPLIT_MERGE=by_evidence.
SPLIT_HEAD_DOCS = 2


def split_head_docs(settings: Settings | None) -> int | None:
    """interleave_split_hits's `docs_per_side` under these settings (live search and replay)."""
    if settings is None or settings.retrieve_split_merge == "by_document":
        return None
    return SPLIT_HEAD_DOCS


def _page_key(h: SearchHit) -> tuple[str, str]:
    """Diversification page bucket (issue #271): the physical first page.

    Printed labels collapse distinct pages (every unlabeled page is '',
    repeated folios share one label), so the per-page cap degraded to
    per-document there. Hits without a projected physical page (legacy
    points, hand-built hits) keep the printed-label bucket."""
    if h.page_start is not None:
        return (h.doc_id, f"pdf:{h.page_start}")
    return (h.doc_id, h.page_label)


def diversify_hits(
    hits: list[SearchHit],
    limit: int = 8,
    max_per_page: int = 1,
    max_per_doc: int = 3,
    kept: Sequence[SearchHit] = (),
) -> list[SearchHit]:
    """Ensures search results provide diverse coverage across documents and pages
    so near-duplicate consecutive chunks do not crowd out relevant companion
    manuals or distinct sections. `kept` hits lead the result as they are, and their
    pages and documents count toward the caps of the hits placed after them."""
    selected: list[SearchHit] = list(kept)
    if kept and len(selected) >= limit:
        return selected[:limit]
    seen_pages: dict[tuple[str, str], int] = {}
    seen_docs: dict[str, int] = {}
    for h in kept:
        seen_pages[_page_key(h)] = seen_pages.get(_page_key(h), 0) + 1
        seen_docs[h.doc_id] = seen_docs.get(h.doc_id, 0) + 1
    remaining: list[SearchHit] = []

    # Phase 1: select candidates respecting both per-page and per-doc caps
    for h in hits:
        p_key = _page_key(h)
        d_key = h.doc_id
        if seen_pages.get(p_key, 0) < max_per_page and seen_docs.get(d_key, 0) < max_per_doc:
            seen_pages[p_key] = seen_pages.get(p_key, 0) + 1
            seen_docs[d_key] = seen_docs.get(d_key, 0) + 1
            selected.append(h)
        else:
            remaining.append(h)
        if len(selected) >= limit:
            return selected

    # Phase 2: backfill without violating max_per_page (relax per-doc cap first)
    still_remaining: list[SearchHit] = []
    for h in remaining:
        p_key = _page_key(h)
        if seen_pages.get(p_key, 0) < max_per_page:
            seen_pages[p_key] = seen_pages.get(p_key, 0) + 1
            selected.append(h)
            if len(selected) >= limit:
                return selected
        else:
            still_remaining.append(h)

    still_remaining.sort(
        key=lambda h: (
            seen_pages.get(_page_key(h), 0),
            # An unscored hit of a reranked list has only its fused score, on another scale.
            h.rerank_score is None,
            -(h.rerank_score if h.rerank_score is not None else h.score),
        )
    )
    for h in still_remaining:
        p_key = _page_key(h)
        seen_pages[p_key] = seen_pages.get(p_key, 0) + 1
        selected.append(h)
        if len(selected) >= limit:
            break

    return selected


def _phrase_candidates(
    named: list[SearchHit],
    ordinary: list[SearchHit],
    limit: int,
    max_per_page: int,
    max_per_doc: int,
) -> list[SearchHit]:
    """The dotted-name rule's candidate order (docs/retrieval.md section 7c): the phrase
    pool's hits first, in their own order, at most phrase_slots(limit) of them and within
    both diversification caps on their own (no backfill), then the ordinary hits without
    those. diversify_hits then runs over the whole list as it does over the ordinary one,
    so the ordinary fill counts the phrase hits' pages and documents."""
    head: list[SearchHit] = []
    pages: dict[tuple[str, str], int] = {}
    docs: dict[str, int] = {}
    for hit in named:
        if len(head) >= phrase_slots(limit):
            break
        page, doc = _page_key(hit), hit.doc_id
        if pages.get(page, 0) < max_per_page and docs.get(doc, 0) < max_per_doc:
            pages[page] = pages.get(page, 0) + 1
            docs[doc] = docs.get(doc, 0) + 1
            head.append(hit)
    taken = {hit.chunk_id for hit in head}
    return head + [hit for hit in ordinary if hit.chunk_id not in taken]


_memoized_reranker: tuple[tuple[object, ...], Reranker | None] | None = None


def _reranker_config_key(settings: Settings) -> tuple[object, ...]:
    """The values of every Settings field that retrieve/rerank.py reads. Not id(settings): an id can come
    back after its object is gone, and would then bring a reranker of an earlier configuration."""
    return (
        settings.embed_mode,
        settings.rerank_base_url,
        settings.embed_base_url,
        settings.rerank_model,
        settings.rerank_batch_size,
        settings.rerank_timeout_s,
        settings.allow_hash_mode,
        settings.http_connect_retries,
        settings.rerank_concurrency,
        settings.rerank_prompt,
        settings.rerank_endpoint_order,
        settings.rerank_api_key,
    )


def _rerank_bypass_reason(
    query: str, has_identifiers: bool, settings: Settings | None = None
) -> str | None:
    """Shared bypass classification for both twins (one rule, one helper —
    the reason string lands on the trace and must never diverge between
    search() and async_search())."""
    if screen_query(query, settings=settings) == "trap":
        return "trap"
    if has_identifiers and not (settings is not None and settings.rerank_identifiers_enabled):
        return "identifier"
    return None


def _resolve_active_reranker(
    settings: Settings | None,
    reranker: Reranker | None,
    query: str,
    has_identifiers: bool,
) -> tuple[Reranker | None, bool, str | None]:
    """Reranker dispatch shared by both twins: explicit client wins, else the
    flag-built memoized one; trap/identifier queries bypass (RRF order
    stands). Returns (active_reranker_or_None, rerank_active, bypass_reason).

    Issue #113: trap-class (injection) queries bypass rerank — however
    the reranker arrived (flag-built, memoized, or explicitly passed
    by the lifespan client). RRF order stands, so the must_not
    hard-zero holds with RERANK_ENABLED=true. Prefetch also drops to
    the non-rerank limit: no rerank_candidates fetch for a leg that
    will not run.
    Issue #117: identifier-kind queries bypass rerank by default
    (rerank_identifiers_enabled lets them through) on the same
    structural principle — rerank authority scales with anchor trust.
    The cross-encoder scores shape-compatibility, so on exact-code
    queries it prefers confident definitions of the WRONG message and
    buries the right context (DSN9022I live: CE rank 13+ over RRF
    rank 1 — no rank-fusion k can bridge that gap, k cancels out).
    RRF's lexical anchor is the trustworthy signal here; the CE
    keeps serving NL queries, where it earns its keep (PAR-10/19)."""
    active_reranker = reranker
    if active_reranker is None and settings and settings.rerank_enabled:
        global _memoized_reranker
        key = _reranker_config_key(settings)
        if _memoized_reranker is None or _memoized_reranker[0] != key:
            from rosetta.retrieve.rerank import build_reranker

            _memoized_reranker = (key, build_reranker(settings))
        active_reranker = _memoized_reranker[1]
    bypass_reason = _rerank_bypass_reason(query, has_identifiers, settings=settings)
    if active_reranker is not None and bypass_reason is not None:
        active_reranker = None
    return active_reranker, active_reranker is not None, bypass_reason


def sparse_query_text(settings: Settings | None, text: str) -> str:
    """The text one retrieval leg hands the BM25 query encoder: the leg's text, plus its
    Hebrew prefix variants when that key is on (retrieve/hebrew.py). The dense leg, the
    filters and the rerank text keep the leg's own text. No model call."""
    if settings is None or not settings.query_hebrew_prefix_variants_enabled:
        return text
    return sparse_variant_text(
        text, parse_prefixes(settings.query_hebrew_prefixes), VARIANT_MAX_TERMS
    )


def name_phrase_filter(settings: Settings | None, query: str) -> models.Filter | None:
    """The dotted-name phrase filter of the operator's question when that key is on and the
    question names a data set (retrieve/name_phrase.py), each name also with every prefix of
    QUERY_HEBREW_PREFIXES glued on (whether or not the Hebrew variants are on); else None."""
    if settings is None or not settings.retrieve_name_phrase_enabled:
        return None
    return phrase_filter(dataset_names(query), parse_prefixes(settings.query_hebrew_prefixes))


def _split_paths_for(settings: Settings | None, query: str) -> tuple[list[str], str]:
    """Split gate shared by both twins (one rule per concept): no settings → single path.
    Otherwise split_query owns trap and identifier bypass, so the twins cannot diverge on
    gating. The comparative split is always on (holdout 2026-09-12: comparative r@1
    0.286->0.429); every leg shares the original query's filter."""
    if settings is None:
        return ([query], "single")
    return split_query(
        query,
        comparative_enabled=True,
        hebrew_prefixes=marker_prefixes(settings),
        settings=settings,
    )


def embedded_texts(settings: Settings | None, query: str) -> list[str]:
    """The texts one search of `query` hands its embedder, in order (`async_search`'s
    `eff_legs`, pinned equal by test): each split path, or the query itself.
    No model call."""
    sub_queries, split_mode = _split_paths_for(settings, query)
    return [query] if split_mode == "single" else list(sub_queries)


def rerank_depths(candidates: int, prefetch_limit: int, limit: int) -> tuple[int, int]:
    """(points each leg reads, fused candidates kept) of a reranked search that scores
    `candidates` and was asked for `limit` hits. Both are `candidates` while that covers the hits
    asked for; below it the pool is at least the one the search without the reranker ranks, so
    scoring fewer never returns fewer (rerank_pool keeps the rest in fused order)."""
    if candidates >= limit:
        return candidates, candidates
    return max(candidates, prefetch_limit), max(limit * 3, 24)


def _prefetch_limit_for(settings: Settings | None, rerank_active: bool, limit: int = 0) -> int:
    if settings is None:
        return PREFETCH_LIMIT
    if not rerank_active:
        return settings.retrieve_prefetch_limit
    return rerank_depths(settings.rerank_candidates, settings.retrieve_prefetch_limit, limit)[0]


def rerank_pool(
    query: str,
    pool: list[SearchHit],
    sides: list[list[SearchHit]] | None,
    reranker: Reranker,
    scored: int,
    alpha: float,
    k: int,
    docs_per_side: int | None = None,
) -> list[SearchHit]:
    """The fused pool after reranking (live search and pool replay share it): the first `scored`
    hits in the reranker's order, then the rest in fused order, unscored.

    `sides` are a comparative question's per-path lists (None on a single path). The reranker
    scores every hit against the whole question, so its order alone can put one side's documents
    behind all of the other's; it therefore orders each side, and the sides take turns as in
    interleave_split_hits. A chunk several sides' searches returned goes to one side only, the one
    whose list ranks it highest (the first on a tie): counted on each, sides that found the same
    chunks would be one list and the turns the reranker's plain order. This does not guarantee
    every side a place: a side with few chunks of its own can hold chunks the reranker prefers
    from another side, and those take its turns (docs/retrieval.md section 6). At alpha 0 the
    pool's own order already is that interleave."""
    from rosetta.retrieve.rerank import rerank_candidates

    ranked = rerank_candidates(query, pool[:scored], reranker, alpha=alpha)
    if sides is not None and alpha > 0.0:
        best: dict[str, tuple[int, int]] = {}     # chunk -> (its highest rank, the side that gave it)
        for side, hits in enumerate(sides):
            for rank, hit in enumerate(hits):
                best[hit.chunk_id] = min(best.get(hit.chunk_id, (rank, side)), (rank, side))
        by_id = {hit.chunk_id: hit for hit in ranked}
        turns = interleave_split_hits(
            [[hit for hit in ranked if best[hit.chunk_id][1] == side] for side in range(len(sides))],
            k, len(ranked), docs_per_side,
        )
        ranked = [by_id[hit.chunk_id] for hit in turns]     # each keeps its own score
    return ranked + pool[scored:]


def _needs_filter_fallback(
    dense_points: list[models.ScoredPoint],
    sparse_points: list[models.ScoredPoint],
    flt: models.Filter | None,
    fallback_flt: models.Filter | None = None,
) -> bool:
    """One rule for the empty-filtered retry (both twins share it): only when
    a filter was applied, both legs came back empty, and the filter can be relaxed.
    Non-empty filtered results take the byte-identical legacy path — no second call."""
    if flt is not None and not dense_points and not sparse_points:
        return not (fallback_flt is not None and flt == fallback_flt)
    return False


def _retrieve_span_attrs(
    limit: int,
    rerank_active: bool,
    prefetch_limit: int,
    flt: models.Filter | None,
    bypass_reason: str | None,
    split_paths: int,
    split_mode: str,
) -> dict[str, str | bool | int | float]:
    # No raw query text (issue #529 OBS-1A): kind/counts/config only.
    attrs: dict[str, str | bool | int | float] = {
        "rag.limit": limit,
        "rag.rerank_active": rerank_active,
        "rag.prefetch_limit": prefetch_limit,
        "rag.filter_present": flt is not None,
        "rag.split_paths": split_paths,
        "rag.split_mode": split_mode,
    }
    if bypass_reason is not None:
        attrs["rag.rerank_bypass_reason"] = bypass_reason
    return attrs


def _tuning_span_attrs(settings: Settings | None) -> dict[str, bool | int | float]:
    """The search-time tuning values one search ran with, for the retrieve.search span: bounded
    numbers and booleans only. The fusion's own values are on retrieve.rrf, the prefetch depth is
    rag.prefetch_limit; an unset (None) dense parameter is omitted, as it is from the request."""
    if settings is None:
        return {}
    attrs: dict[str, bool | int | float] = {
        "rag.max_chunks_per_page": settings.retrieve_max_chunks_per_page,
        "rag.max_chunks_per_doc": settings.retrieve_max_chunks_per_doc,
    }
    if settings.dense_hnsw_ef is not None:
        attrs["rag.dense_hnsw_ef"] = settings.dense_hnsw_ef
    if settings.dense_quant_rescore is not None:
        attrs["rag.dense_quant_rescore"] = settings.dense_quant_rescore
    if settings.dense_quant_oversampling is not None:
        attrs["rag.dense_quant_oversampling"] = float(settings.dense_quant_oversampling)
    return attrs


def _dense_search_params(settings: Settings | None) -> models.SearchParams | None:
    """The pinned search-time params of the dense leg (issue #842): HNSW
    `ef` and the INT8 quantization rescore/oversampling. One owner for every
    dense query (first attempt, filter-fallback retry, every split leg, pool
    capture); an unset field is omitted so the server default stays in force
    for it, and no pinned field at all sends no params object."""
    if settings is None:
        return None
    quantization = None
    if settings.dense_quant_rescore is not None or settings.dense_quant_oversampling is not None:
        quantization = models.QuantizationSearchParams(
            rescore=settings.dense_quant_rescore,
            oversampling=settings.dense_quant_oversampling,
        )
    if settings.dense_hnsw_ef is None and quantization is None:
        return None
    return models.SearchParams(hnsw_ef=settings.dense_hnsw_ef, quantization=quantization)


def _build_prefetch_requests(
    dense_vec,
    sparse_idx,
    sparse_val,
    flt: models.Filter | None,
    prefetch_limit: int,
    dense_params: models.SearchParams | None = None,
    payload_fields: Sequence[str] = RETRIEVE_PAYLOAD_FIELDS,
) -> tuple[models.QueryRequest, models.QueryRequest]:
    dense_req = models.QueryRequest(
        query=dense_vec,
        using="dense",
        limit=prefetch_limit,
        filter=flt,
        params=dense_params,
        with_payload=list(payload_fields),
    )
    sparse_req = models.QueryRequest(
        query=models.SparseVector(indices=sparse_idx, values=sparse_val),
        using="bm25",
        limit=prefetch_limit,
        filter=flt,
        with_payload=list(payload_fields),
    )
    return dense_req, sparse_req


def _type_boosts(settings: Settings | None) -> dict[str, float] | None:
    """Sparse-leg per-type boosts for rrf_fuse (issue #216, one rule per
    concept — both twins share it): None when settings are absent or both
    factors are 1.0, so legacy fusion stays byte-identical."""
    if settings is None:
        return None
    boosts: dict[str, float] = {}
    if settings.rrf_sparse_boost_syntax != 1.0:
        boosts["syntax"] = settings.rrf_sparse_boost_syntax
    if settings.rrf_sparse_boost_table != 1.0:
        boosts["table"] = settings.rrf_sparse_boost_table
    return boosts or None


def _ranking_params(
    settings: Settings | None, has_identifiers: bool
) -> tuple[tuple[float, float], int, int, int]:
    """(weights, k, max_per_page, max_per_doc): Settings when present, else
    the module-constant fallback both twins shared before."""
    if settings:
        weights = (
            (settings.rrf_weight_dense_identifier, settings.rrf_weight_sparse_identifier)
            if has_identifiers
            else (settings.rrf_weight_dense_nl, settings.rrf_weight_sparse_nl)
        )
        k = settings.rrf_k
        max_per_page = settings.retrieve_max_chunks_per_page
        max_per_doc = settings.retrieve_max_chunks_per_doc
    else:
        weights = RRF_WEIGHTS_IDENTIFIER if has_identifiers else RRF_WEIGHTS_NL
        k = RRF_K
        max_per_page = 1
        max_per_doc = 3
    return weights, k, max_per_page, max_per_doc


def _rrf_span_attrs(
    weights: tuple[float, float],
    k: int,
    candidates_in: int,
    type_boosts: dict[str, float] | None = None,
) -> dict:
    attrs: dict = {
        "rag.rrf_k": k,
        "rag.rrf_weights": f"{weights[0]:g},{weights[1]:g}",
        "rag.candidates_in": candidates_in,
    }
    if type_boosts:
        attrs["rag.rrf_type_boosts"] = ",".join(f"{t}={v:g}" for t, v in sorted(type_boosts.items()))
    return attrs


def _fuse_with_span(
    dense_points: list[models.ScoredPoint],
    sparse_points: list[models.ScoredPoint],
    weights: tuple[float, float],
    k: int,
    limit: int,
    type_boosts: dict[str, float] | None = None,
    entry_ids: Sequence[str] = (),
) -> list[SearchHit]:
    with start_as_current_span(
        tracer,
        "retrieve.rrf",
        attributes=_rrf_span_attrs(weights, k, len(dense_points) + len(sparse_points), type_boosts),
    ):
        return rrf_fuse(
            dense_points, sparse_points, weights, k=k, limit=limit, type_boosts=type_boosts,
            entry_ids=entry_ids,
        )


def _diversify_with_span(
    fused: list[SearchHit], limit: int, max_per_page: int, max_per_doc: int
) -> list[SearchHit]:
    with start_as_current_span(tracer, "retrieve.diversify") as dv_span:
        hits = diversify_hits(fused, limit=limit, max_per_page=max_per_page, max_per_doc=max_per_doc)
        dv_span.set_attributes(
            {
                "rag.candidates_in": len(fused),
                "rag.candidates_out": len(hits),
            }
        )
    return hits


def search(
    client: QdrantReader,
    embedder: Embedder,
    collection: str,
    query: str,
    product: str | None = None,
    version: str | None = None,
    limit: int = 8,
    settings: Settings | None = None,
    reranker: Reranker | None = None,
) -> tuple[list[SearchHit], str, dict[str, int]]:
    """Sync entry point: runs the async core to completion.

    Returns (hits, query_kind, timing_ms). Filters applied inside prefetch.

    `async_search()` is the single implementation; this wrapper exists for
    sync callers only (evals, tooling, scripts — audited: no async-context
    caller). Fail-closed inside a running loop: nesting `asyncio.run`
    deadlocks, so async callers must await `async_search()` instead.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError(
            "search() cannot run inside a running event loop "
            "(asyncio.run would deadlock); await async_search() instead."
        )
    return asyncio.run(
        async_search(
            IndexDoor(AsyncReaderAdapter(client)).passages(Scope.for_job()),
            embedder,
            collection,
            query,
            product=product,
            version=version,
            limit=limit,
            settings=settings,
            reranker=reranker,
        )
    )


def _query_filters(
    identifiers: QueryIdentifiers, product: str | None, version: str | None
) -> tuple[models.Filter | None, tuple[tuple[models.Filter | None, ...], ...]]:
    """The constraint filter for a query and the retries to make in turn while it finds nothing,
    each the filters it asks at once: for a message id beside a completion code, one for either by
    itself; then the relaxed one, which keeps the scope and excludes known-wrong codes (Invariant D1)."""
    flt = build_filter(identifiers, product=product, version=version)
    fallback_flt = build_scope_filter(product=product, version=version)
    fallback_flt = build_fallback_filter(identifiers, scope=fallback_flt)
    alternatives = build_alternative_filters(identifiers, product=product, version=version)
    return flt, ((alternatives, (fallback_flt,)) if alternatives else ((fallback_flt,),))


def _no_identifiers(query: str) -> QueryIdentifiers:
    return QueryIdentifiers()


def _fills_identifier_places(
    settings: Settings | None, query: str, identifiers: QueryIdentifiers
) -> bool:
    """Whether this search fills the places the question's identifiers leave free (section 7e):
    the key is on, the question names one, and it is not a trap question."""
    return (
        settings is not None
        and settings.retrieve_identifier_fill_enabled
        and identifiers.has_identifiers
        and screen_query(query, settings=settings) != "trap"
    )


@lru_cache(maxsize=64)
def _log_no_heading_entries(collection: str) -> None:
    """One line per collection and process: RETRIEVE_HEADING_ENTRIES_ENABLED changes nothing there."""
    log.warning(json_log("retrieve", "heading_entries_absent", collection=collection))


class _HeadingWordsReader:
    """A search's reader with RETRIEVE_HEADING_ENTRIES_ENABLED on (docs/retrieval.md section 7f): each
    `bm25` request reads `bm25_headings` instead, everything else in it unchanged. An index without
    that vector refuses the batch; it is then sent as it was."""

    def __init__(self, reader: BatchReader) -> None:
        self._reader = reader

    async def query_batch_points(
        self, collection_name: str, *, requests: list[models.QueryRequest]
    ) -> list[models.QueryResponse]:
        try:
            return await self._reader.query_batch_points(collection_name, requests=[
                request.model_copy(update={"using": BM25_HEADINGS}) if request.using == "bm25" else request
                for request in requests
            ])
        except UnexpectedResponse as exc:
            if exc.status_code != 400 or f"Not existing vector name error: {BM25_HEADINGS}".encode() not in exc.content:
                raise
        _log_no_heading_entries(collection_name)
        return await self._reader.query_batch_points(collection_name, requests=requests)


def word_reader(client: PassageReader, settings: Settings | None) -> BatchReader:
    """The reader a search's prefetches go through; `client` itself with the key off."""
    if settings is None or not settings.retrieve_heading_entries_enabled:
        return client
    return _HeadingWordsReader(client)


async def _gather_fail_fast[T](*coros: Coroutine[Any, Any, T]) -> list[T]:
    """Run coroutines concurrently, preserving input order and cancelling
    still-running siblings if any coroutine fails or is cancelled."""
    tasks: list[asyncio.Task[T]] = [asyncio.create_task(coro) for coro in coros]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


class _LegPool(NamedTuple):
    """What one leg's prefetch found, and after how many retries. When a retry of several filters
    answered, `kinds` holds each one's (dense, sparse) and the two lists take from them in turn."""

    dense: list[models.ScoredPoint]
    sparse: list[models.ScoredPoint]
    retries: int = 0
    kinds: tuple[tuple[list[models.ScoredPoint], list[models.ScoredPoint]], ...] = ()


def _in_turns[T](lists: Sequence[Sequence[T]], key: Callable[[T], str]) -> list[T]:
    """One list from several: the first of each, then the second of each, one with the same key once."""
    turns = {key(one): one for row in zip_longest(*lists) for one in row if one is not None}
    return list(turns.values())


# One leg's (dense, sparse) points.
type _Points = tuple[list[models.ScoredPoint], list[models.ScoredPoint]]
# One leg's vectors; without a dense one the leg is searched by its words alone (section 7g).
type _LegVectors = tuple[list[float] | None, list[int], list[float]]


async def _query_leg(
    client: BatchReader,
    collection: str,
    dense_vec: list[float] | None,
    sparse_idx: list[int],
    sparse_val: list[float],
    flts: Sequence[models.Filter | None],
    prefetch_limit: int,
    dense_params: models.SearchParams | None,
    payload_fields: Sequence[str],
) -> list[_Points]:
    """One batch: what each filter found for the leg. Without a dense vector no dense request is sent."""
    pairs = [
        _build_prefetch_requests(
            dense_vec, sparse_idx, sparse_val, one, prefetch_limit, dense_params, payload_fields
        )
        for one in flts
    ]
    requests = [request for pair in pairs for request in (pair if dense_vec is not None else pair[1:])]
    found = [r.points for r in await client.query_batch_points(collection, requests=requests)]
    if dense_vec is None:
        return [([], points) for points in found]
    return list(zip(found[0::2], found[1::2], strict=True))


async def _prefetch_one_leg(
    client: BatchReader,
    collection: str,
    dense_vec: list[float] | None,
    sparse_idx: list[int],
    sparse_val: list[float],
    flt: models.Filter | None,
    retry_flts: Sequence[Sequence[models.Filter | None]],
    prefetch_limit: int,
    dense_params: models.SearchParams | None = None,
    payload_fields: Sequence[str] = RETRIEVE_PAYLOAD_FIELDS,
) -> _LegPool:
    async def _pool(flts: Sequence[models.Filter | None], retries: int) -> _LegPool:
        found = await _query_leg(
            client, collection, dense_vec, sparse_idx, sparse_val, flts, prefetch_limit, dense_params, payload_fields
        )
        # Words alone miss a chunk that stores the identifier and does not spell it as the question
        # does (a manual's own number): the filter itself is read before it is relaxed.
        if (dense_vec is None and retries < len(retry_flts) and not any(points for _, points in found)
                and flts[0] is not None and flts[0] != retry_flts[-1][0]):
            found = [([], r.points) for r in await client.query_batch_points(collection, requests=[
                models.QueryRequest(filter=one, limit=prefetch_limit, with_payload=list(payload_fields))
                for one in flts
            ])]
        if len(flts) == 1:
            return _LegPool(*found[0], retries)
        dense, sparse = (
            _in_turns(legs, lambda p: str(p.id))[:prefetch_limit] for legs in zip(*found, strict=True)
        )
        return _LegPool(dense, sparse, retries, tuple(found))

    pool = await _pool((flt,), 0)
    for retries, retry in enumerate(retry_flts, 1):
        if not _needs_filter_fallback(pool.dense, pool.sparse, flt, retry[0]):
            break
        pool = await _pool(retry, retries)
    return pool


async def _prefetch_leg_points(
    client: BatchReader,
    collection: str,
    leg_vecs: Sequence[_LegVectors],
    flt: models.Filter | None,
    retry_flts: Sequence[Sequence[models.Filter | None]],
    prefetch_limit: int,
    dense_params: models.SearchParams | None = None,
    payload_fields: Sequence[str] = RETRIEVE_PAYLOAD_FIELDS,
) -> list[_LegPool]:
    """The production prefetch, one owner for search and pool capture: per
    leg, one batched dense + BM25 query under the ORIGINAL filter (splitting
    changes ranking text only, never the constraint allowlist, so a stripped
    cause leg cannot surface must_not docs the symptom filter excluded), and
    the empty-filtered retries under `retry_flts`, in turn. Multi-leg prefetches
    run concurrently while returning their pools in exact
    `leg_vecs` order. `dense_params` rides every dense request, the retry
    included."""
    if not leg_vecs:
        return []
    if len(leg_vecs) == 1:
        dense_vec, sparse_idx, sparse_val = leg_vecs[0]
        return [
            await _prefetch_one_leg(
                client,
                collection,
                dense_vec,
                sparse_idx,
                sparse_val,
                flt,
                retry_flts,
                prefetch_limit,
                dense_params,
                payload_fields,
            )
        ]
    return await _gather_fail_fast(
        *(
            _prefetch_one_leg(
                client,
                collection,
                dense_vec,
                sparse_idx,
                sparse_val,
                flt,
                retry_flts,
                prefetch_limit,
                dense_params,
                payload_fields,
            )
            for dense_vec, sparse_idx, sparse_val in leg_vecs
        )
    )


async def _phrase_prefetch(
    client: BatchReader,
    collection: str,
    leg_vecs: Sequence[_LegVectors],
    flt: models.Filter | None,
    phrase_flt: models.Filter,
    prefetch_limit: int,
    dense_params: models.SearchParams | None = None,
    timeout_s: float | None = None,
    payload_fields: Sequence[str] = RETRIEVE_PAYLOAD_FIELDS,
) -> list[_Points] | None:
    """The dotted-name key's own prefetch: per leg, one batched dense + BM25 query under the
    query's filter AND the name phrase (docs/retrieval.md section 7c). None when the server
    errors, refuses it (a generation without the phrase index, say) or takes longer than
    `timeout_s` (RETRIEVE_NAME_PHRASE_TIMEOUT_MS): the search then runs as with the key off,
    and a text-free warning names only the error type. Tried once per search, never
    retried. It asks for the same payload as the ordinary request: a phrase hit replaces the
    ordinary copy of its chunk, so it must carry what that copy would (the currency fields)."""
    named = phrase_flt if flt is None else models.Filter(must=[flt, phrase_flt])

    async def one_leg(
        dense_vec: list[float] | None, sparse_idx: list[int], sparse_val: list[float]
    ) -> _Points:
        [found] = await _query_leg(
            client, collection, dense_vec, sparse_idx, sparse_val, (named,), prefetch_limit, dense_params, payload_fields
        )
        return found

    try:
        return await asyncio.wait_for(
            _gather_fail_fast(*(one_leg(*leg) for leg in leg_vecs)), timeout_s
        )
    except Exception as exc:  # noqa: BLE001 - any failure falls back to the ordinary search
        log.warning(json_log("retrieve", "name_phrase_fallback", error=error_type(exc)))
        return None


class _RerankFailed(Exception):
    """A scoring pass of a search that goes on without its reranker brought no usable scores."""


def _opens_entry(payload: dict[str, Any] | None, forms: Sequence[str]) -> bool:
    """Whether a stored chunk's own outline title or a line of its text begins with one of the forms."""
    stored = payload or {}
    leaf = str(stored.get("heading_path") or "").rpartition(" > ")[2]
    return entry_headed(f"{leaf}\n{stored.get('text') or ''}", forms)


def _printed_form_filters(
    identifiers: QueryIdentifiers, product: str | None, version: str | None, prefetched: Sequence[_LegPool],
) -> tuple[models.Filter | None, ...]:
    """Where section 7h may look for a number's other forms, in this order: in the caller's scope and
    the manual the question names, then without the manual if the question's own search let go of it.
    A completion code or member says what else is asked, not where to look."""
    scope = build_scope_filter(product=product, version=version)
    if not identifiers.doc_ids:
        return (scope,)
    manual = build_filter(QueryIdentifiers(doc_ids=identifiers.doc_ids), product, version)
    return (manual, scope) if all(pool.retries for pool in prefetched) else (manual,)


def _prefetched_entries(
    numbers: Sequence[MessageNumber], identifiers: QueryIdentifiers, prefetched: Sequence[_LegPool],
) -> dict[str, list[SearchHit]]:
    """The prefetched chunks that open with a number exactly as asked, type letter included, by the
    number (section 7h). A message id needs none of it: fusion puts its entry first. Of a question that
    names a manual, that manual's chunks only."""
    entries: dict[str, list[SearchHit]] = {}
    for number in numbers:
        if number.asked in identifiers.message_ids or not number.asked[-1].isalpha():
            continue
        dense, sparse = (
            [p for p in _in_turns(legs, lambda p: str(p.id)) if _opens_entry(p.payload, (number.asked,))
             and (not identifiers.doc_ids or (p.payload or {}).get("doc_id") in identifiers.doc_ids)]
            for legs in ([pool.dense for pool in prefetched], [pool.sparse for pool in prefetched])
        )
        if dense or sparse:
            entries[number.asked] = rrf_fuse(dense, sparse, RRF_WEIGHTS_IDENTIFIER, limit=IDENTIFIER_LOOKUP_WINDOW)
    return entries


async def _code_entries(
    client: BatchReader,
    collection: str,
    leg_vecs: Sequence[_LegVectors],
    identifiers: QueryIdentifiers,
    product: str | None,
    version: str | None,
    prefetch_limit: int,
    dense_params: models.SearchParams | None,
    payload_fields: Sequence[str],
) -> dict[str, list[SearchHit]]:
    """What the question finds without the names of a member's shape beside its completion codes, by the
    code (docs/retrieval.md section 2): such a name is as often a job or step, and keeps the search from
    the code's entry. Any failure is one text-free warning and no entry."""
    flt = build_filter(identifiers.model_copy(update={"members": []}), product, version)
    try:
        pools = await _prefetch_leg_points(client, collection, leg_vecs, flt, (), prefetch_limit, dense_params,
                                           tuple(dict.fromkeys((*payload_fields, "system_codes"))))
    except Exception as exc:  # noqa: BLE001 - any failure leaves the ordinary search
        log.warning(json_log("retrieve", "code_entry_fallback", error=error_type(exc)))
        return {}
    entries: dict[str, list[SearchHit]] = {}
    for code in identifiers.system_codes:
        dense, sparse = (
            [p for p in _in_turns(legs, lambda p: str(p.id)) if code in ((p.payload or {}).get("system_codes") or ())]
            for legs in ([pool.dense for pool in pools], [pool.sparse for pool in pools])
        )
        if dense or sparse:
            entries[code] = rrf_fuse(dense, sparse, RRF_WEIGHTS_IDENTIFIER, limit=prefetch_limit)
    return entries


async def _printed_form_entries(
    client: BatchReader,
    embedder: Embedder,
    collection: str,
    numbers: Sequence[MessageNumber],
    filters: Sequence[models.Filter | None],
    dense_vec: list[float] | None,
    dense_params: models.SearchParams | None,
    payload_fields: Sequence[str],
) -> dict[str, list[SearchHit]]:
    """The entries of message numbers under any form a manual may print, by the number as asked
    (docs/retrieval.md section 7h). One batch, two requests a number and filter: its forms as words,
    and the chunks that store one of them. A number is in the result only when a chunk opens with one
    of its forms, under the first filter that finds one; those chunks come first, then the others that
    hold one. Any failure is one text-free warning and no entry."""
    try:
        words = await asyncio.to_thread(embedder.sparse_query, [" ".join(n.forms) for n in numbers])
        requests: list[models.QueryRequest] = []
        lookups = [(number, one, words_of) for number, words_of in zip(numbers, words, strict=True) for one in filters]
        for number, flt, (indices, values) in lookups:
            stored = models.FieldCondition(key="message_ids", match=models.MatchAny(any=list(number.forms)))
            by_vector, by_words = _build_prefetch_requests(
                dense_vec, indices, values, flt, IDENTIFIER_LOOKUP_WINDOW, dense_params, payload_fields)
            by_vector.filter = models.Filter(must=[*([flt] if flt else []), stored])
            if dense_vec is None:
                by_vector.using = by_vector.params = None
            requests += (by_vector, by_words)
        found = [r.points for r in await client.query_batch_points(collection, requests=requests)]
    except Exception as exc:  # noqa: BLE001 - any failure leaves the ordinary search
        log.warning(json_log("retrieve", "printed_form_fallback", error=error_type(exc)))
        return {}
    entries: dict[str, list[SearchHit]] = {}
    for (number, _, _), by_id, by_word in zip(lookups, found[0::2], found[1::2], strict=True):
        if number.asked in entries:
            continue
        opening = {str(p.id) for p in (*by_id, *by_word) if _opens_entry(p.payload, number.forms)}
        if opening:
            hits = rrf_fuse(by_id, by_word, RRF_WEIGHTS_IDENTIFIER, limit=IDENTIFIER_LOOKUP_WINDOW * 2)
            entries[number.asked] = sorted(hits, key=lambda hit: hit.chunk_id not in opening)
    return entries


async def async_search(
    client: PassageReader,
    embedder: Embedder,
    collection: str,
    query: str,
    product: str | None = None,
    version: str | None = None,
    limit: int = 8,
    settings: Settings | None = None,
    reranker: Reranker | None = None,
    question_vectors: list[list[float]] | None = None,
    fused_when_rerank_fails: bool = False,
    names_in_text: bool = False,
) -> tuple[list[SearchHit], str, dict[str, int]]:
    """Async: returns (hits, query_kind, timing_ms). Filters applied inside prefetch.

    With `names_in_text` (a request for a script, section 7i) the identifiers the query names are
    words of it: no filter, weight or order comes from them. A message number's own entry is still
    looked up (section 7h).

    A caller that scores further passages against the same question passes a list as
    `question_vectors` and finds in it each leg's dense vector, or nothing when the search ran
    on words alone (section 7g): the question is never embedded twice.

    A reranker that fails is an error to every caller, so a measurement never holds an order it did
    not ask for. Only the serving agent passes `fused_when_rerank_fails`: a failure, or scoring past
    `Settings.rerank_limit_s`, then leaves the whole search in its fused order, no hit with a rerank
    score, and marks it RERANK_FAILED in the timings (section 6).

    Dense and sparse prefetch queries execute concurrently in a single HTTP
    batch call via query_batch_points.
    When reranking is enabled, fused candidates (`rerank_candidates` of them) are scored by the cross-encoder."""
    parse = _no_identifiers if names_in_text else parse_query
    identifiers = parse(query)
    fill_identifiers = _fills_identifier_places(settings, query, identifiers)
    flt, retry_flts = _query_filters(identifiers, product, version)
    payload_fields = retrieve_payload_fields(settings)
    # Candidate selection keeps the places of what carries an identifier (docs/agent.md).
    mark_carried = (
        settings is not None and settings.answer_select_identifiers_enabled and identifiers.has_identifiers
    )
    if fill_identifiers or mark_carried:
        payload_fields = (*payload_fields, "members", "system_codes")  # read by carried_identifiers
    phrase_flt = name_phrase_filter(settings, query)
    reader = word_reader(client, settings)
    numbers = message_numbers(query)
    if numbers and screen_query(query, settings=settings) == "trap":
        numbers = []

    active_reranker, rerank_active, bypass_reason = _resolve_active_reranker(
        settings, reranker, query, identifiers.has_identifiers
    )
    sub_queries, split_mode = _split_paths_for(settings, query)
    eff_legs = list(sub_queries) if split_mode != "single" else [query]

    prefetch_limit = _prefetch_limit_for(settings, rerank_active, limit)

    timings: dict[str, int] = {}
    span_attrs = _retrieve_span_attrs(
        limit, rerank_active, prefetch_limit, flt, bypass_reason, len(eff_legs), split_mode
    )
    span_attrs.update(_tuning_span_attrs(settings))

    with start_as_current_span(tracer, "retrieve.search", attributes=span_attrs) as span:
        # dense_query is a sync HTTP POST to the embed server and sparse_query
        # is CPU-bound FastEmbed/BM25 (the query encoder, never the document
        # one: issue #836); both are sync by protocol. Offload to a worker
        # thread — running them on the event loop would block every in-flight
        # request for the duration of the embed call (review S1).
        with start_as_current_span(
            tracer,
            "retrieve.embed",
            kind=SpanKind.CLIENT,
            attributes={"rag.embedder": type(embedder).__name__},
        ):
            t0 = time.monotonic()
            # Run dense (HTTP POST) and sparse (CPU BM25) concurrently across
            # all retrieval legs in one batch per encoder, preserving exact
            # eff_legs order and upfront embed_max_input_chars refusal.
            async def _dense() -> list[list[float]] | None:
                try:
                    return await asyncio.to_thread(embedder.dense_query, list(eff_legs))
                except DenseUnavailable:
                    return None

            dense_task = asyncio.create_task(_dense())
            sparse_task = asyncio.create_task(
                asyncio.to_thread(
                    embedder.sparse_query, [sparse_query_text(settings, leg) for leg in eff_legs]
                )
            )
            try:
                dense_vecs, sparse_vecs = await asyncio.gather(dense_task, sparse_task)
            except BaseException:
                # to_thread legs are not preemptible: cancelling the surviving
                # task abandons the await, but the sibling thread (HTTP POST
                # or BM25) runs to completion first, so this failure path is
                # bounded by that one embed call. The client-visible refusal
                # is unchanged (#1297 review N4).
                for task in (dense_task, sparse_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(dense_task, sparse_task, return_exceptions=True)
                raise
            if dense_vecs is None:
                # Section 7g: every leg by its words alone. A completion code is stored and written
                # in another form than it is typed (S0C4, 0C4), which the dense leg bridged.
                timings[WORD_SEARCH_ONLY] = 1
                if codes := " ".join(identifiers.system_codes):
                    sparse_vecs = await asyncio.to_thread(
                        embedder.sparse_query, [f"{sparse_query_text(settings, leg)} {codes}" for leg in eff_legs]
                    )
            elif question_vectors is not None:
                question_vectors.extend(dense_vecs)
            leg_dense: Sequence[list[float] | None] = (
                [None] * len(eff_legs) if dense_vecs is None else dense_vecs
            )
            leg_vecs: list[_LegVectors] = [
                (dense_vec, sparse_idx, sparse_val)
                for _, dense_vec, (sparse_idx, sparse_val) in zip(
                    eff_legs, leg_dense, sparse_vecs, strict=True
                )
            ]
            timings["embed_ms"] = int((time.monotonic() - t0) * 1000)

        with start_as_current_span(
            tracer,
            "retrieve.prefetch",
            kind=SpanKind.CLIENT,
            attributes={
                # Always one batch per leg (the reader protocol requires it);
                # kept for the trace attribute contract.
                "rag.batch": True,
                "rag.prefetch_limit": prefetch_limit,
            },
        ):
            t0 = time.monotonic()
            ordinary = _prefetch_leg_points(
                reader,
                collection,
                leg_vecs,
                flt,
                retry_flts,
                prefetch_limit,
                _dense_search_params(settings),
                payload_fields,
            )
            phrase_prefetched = None
            if phrase_flt is None:
                prefetched = await ordinary
            else:
                phrase_task = asyncio.create_task(
                    _phrase_prefetch(
                        reader, collection, leg_vecs, flt, phrase_flt, prefetch_limit,
                        _dense_search_params(settings),
                        settings.retrieve_name_phrase_timeout_ms / 1000 if settings else None,
                        payload_fields,
                    )
                )
                try:
                    prefetched = await ordinary
                except BaseException:
                    phrase_task.cancel()
                    await asyncio.gather(phrase_task, return_exceptions=True)
                    raise
                phrase_prefetched = await phrase_task
            leg_dense_points = [pool.dense for pool in prefetched]
            leg_sparse_points = [pool.sparse for pool in prefetched]
            filter_fallback = any(pool.retries for pool in prefetched)
            # Section 7h: the manual may print a message number in another form than the question.
            payloads = [p.payload for pool in prefetched for p in (*pool.dense, *pool.sparse)] if numbers else []
            sought = [left for n in numbers if (left := n.still_sought(
                any(_opens_entry(payload, (n.asked,)) for payload in payloads), not filter_fallback)) is not None]
            entries = await _printed_form_entries(
                reader, embedder, collection, sought,
                _printed_form_filters(identifiers, product, version, prefetched),
                leg_vecs[0][0], _dense_search_params(settings), payload_fields,
            ) if sought else {}
            entries = _prefetched_entries(numbers, identifiers, prefetched) | entries
            if identifiers.system_codes and identifiers.members and not identifiers.message_ids:
                entries |= await _code_entries(
                    reader, collection, leg_vecs, identifiers, product, version, prefetch_limit,
                    _dense_search_params(settings), payload_fields,
                )
            timings["qdrant_ms"] = int((time.monotonic() - t0) * 1000)

        weights, k, max_per_page, max_per_doc = _ranking_params(settings, identifiers.has_identifiers)
        boosts = _type_boosts(settings)
        if split_mode == "single":
            leg_weights = [weights]
        else:
            # Per-leg ranking text, shared constraint filter.
            leg_weights = [
                _ranking_params(settings, parse(sub).has_identifiers)[0]
                for sub in sub_queries
            ]
        # Entry-headed ranking follows each leg's own ranking text, like the weights.
        leg_entry_ids = (
            [identifiers.message_ids]
            if split_mode == "single"
            else [parse(sub).message_ids for sub in sub_queries]
        )

        scorer = active_reranker if rerank_active else None
        limit_s = settings.rerank_limit_s() if settings and fused_when_rerank_fails else None
        scoring_s = 0.0
        from rosetta.retrieve.rerank import RERANK_SEARCH, SearchScoring

        scoring = SearchScoring()  # one for all passes

        async def _ranked(
            leg_dense_points: list[list[models.ScoredPoint]],
            leg_sparse_points: list[list[models.ScoredPoint]],
        ) -> list[SearchHit]:
            """One prefetched pool fused and reranked when active (not yet diversified)."""
            nonlocal scoring_s
            if scorer is not None:
                scored = settings.rerank_candidates if settings else 50
                rrf_limit = rerank_depths(scored, prefetch_limit, limit)[1]
                fused_lists = [
                    _fuse_with_span(dp, sp, w, k, rrf_limit, type_boosts=boosts, entry_ids=eids)
                    for (dp, sp), w, eids in zip(
                        zip(leg_dense_points, leg_sparse_points, strict=True),
                        leg_weights,
                        leg_entry_ids,
                        strict=True,
                    )
                ]
                if split_mode == "single":
                    fused = fused_lists[0]
                else:
                    fused = interleave_split_hits(fused_lists, k, rrf_limit, split_head_docs(settings))
                t_rr = time.monotonic()
                # Cross-encoder scoring is sync HTTP (batches of settings.rerank_batch_size);
                # offload like the embed leg above (review S1).
                with start_as_current_span(
                    tracer,
                    "retrieve.rerank",
                    kind=SpanKind.CLIENT,
                    attributes={"rag.candidates": min(scored, len(fused))},
                ) as rr_span:
                    fusion_alpha = settings.rerank_fusion_alpha if settings else 1.0
                    scoring_token = RERANK_SEARCH.set(scoring)
                    try:
                        # One limit for all passes of the search; None waits as long as they take.
                        reranked = await asyncio.wait_for(asyncio.to_thread(
                            rerank_pool, query, fused, None if split_mode == "single" else fused_lists,
                            scorer, scored, fusion_alpha, k, split_head_docs(settings),
                        ), None if limit_s is None else limit_s - scoring_s)
                    except BaseException as exc:
                        scoring.failed = scoring.failed or isinstance(exc, Exception)  # not when cancelled
                        scoring.stopped.set()  # the thread sends no further batch
                        if not fused_when_rerank_fails or not isinstance(exc, Exception):
                            raise
                        raise _RerankFailed from exc
                    finally:
                        RERANK_SEARCH.reset(scoring_token)
                        scoring_s += time.monotonic() - t_rr
                        timings["rerank_ms"] = int(scoring_s * 1000)
                    rr_span.set_attributes(
                        {
                            "rag.rerank_scores": ",".join(f"{h.score:.3f}" for h in reranked[:5]),
                            "rag.rerank_alpha": fusion_alpha,
                        }
                    )
                    if settings:
                        rr_span.set_attributes(
                            {
                                "rag.rerank_batch_size": settings.rerank_batch_size,
                                "rag.rerank_timeout_s": float(settings.rerank_timeout_s),
                            }
                        )
                # Counts beside the times: passes, candidates scored, passes on an identifier
                # question (the agent's stage counts; the scheduled evaluation's rerank kinds).
                counts = {"rerank_passes": 1, "rerank_scored": min(scored, len(reranked))}
                if identifiers.has_identifiers:
                    counts["rerank_identifier_passes"] = 1
                for name, count in counts.items():
                    timings[name] = timings.get(name, 0) + count
                fused = reranked
            else:
                fuse_limit = max(limit * 3, 24)
                fused_lists = [
                    _fuse_with_span(dp, sp, w, k, fuse_limit, type_boosts=boosts, entry_ids=eids)
                    for (dp, sp), w, eids in zip(
                        zip(leg_dense_points, leg_sparse_points, strict=True),
                        leg_weights,
                        leg_entry_ids,
                        strict=True,
                    )
                ]
                if split_mode == "single":
                    fused = fused_lists[0]
                else:
                    fused = interleave_split_hits(fused_lists, k, fuse_limit, split_head_docs(settings))
            return fused

        carried: dict[str, frozenset[str]] = {}
        if fill_identifiers or mark_carried:
            pools = [*zip(leg_dense_points, leg_sparse_points, strict=True), *(phrase_prefetched or ())]
            carried = {
                str(p.id): carried_identifiers(p.payload or {}, identifiers)
                for dense, sparse in pools for p in (*dense, *sparse)
            }
            # What the lookup of section 7h or of a completion code found carries what the question asks for.
            for asked, found in entries.items():
                for hit in found:
                    carried[hit.chunk_id] = carried.get(hit.chunk_id, frozenset()) | {asked}

        further_pools: dict[str, list[_LegPool]] = {}  # read once, also when the hits are ranked twice

        async def _further(name: str, further_flt: models.Filter | None) -> list[SearchHit]:
            """The question's own pool under another filter, ranked by itself."""
            if name not in further_pools:
                t0 = time.monotonic()
                further_pools[name] = await _prefetch_leg_points(
                    reader, collection, leg_vecs, further_flt, (), prefetch_limit,
                    _dense_search_params(settings), payload_fields,
                )
                timings["qdrant_ms"] += int((time.monotonic() - t0) * 1000)
            pools = further_pools[name]
            if not any(pool.dense or pool.sparse for pool in pools):
                return []
            return await _ranked([pool.dense for pool in pools], [pool.sparse for pool in pools])

        async def _assembled() -> tuple[list[SearchHit], bool]:
            """The hits of every pool in their order, and whether the name phrase found any."""
            # The dotted-name rule (section 7c): phrase hits first, at most half of the result,
            # then the ordinary hits, all under the same diversification caps; the ordinary pool
            # alone when the key is off, the question names no data set, no chunk holds the
            # name, or the phrase request failed.
            named_hits: list[SearchHit] = []
            if phrase_prefetched and any(dense or sparse for dense, sparse in phrase_prefetched):
                named_hits = await _ranked(
                    [dense for dense, _ in phrase_prefetched],
                    [sparse for _, sparse in phrase_prefetched],
                )
            if prefetched and all(pool.kinds for pool in prefetched):
                # The message's chunks and the completion code's ranked by themselves, then in turn:
                # however many name the message, the code beside it keeps its place.
                by_kind = [
                    await _ranked([dense for dense, _ in legs], [sparse for _, sparse in legs])
                    for legs in zip(*(pool.kinds for pool in prefetched), strict=True)
                    if any(dense or sparse for dense, sparse in legs)
                ]
                fused = _in_turns(by_kind, lambda hit: hit.chunk_id)
            else:
                fused = await _ranked(leg_dense_points, leg_sparse_points)
            if entries:
                # The dotted-name rule's order: what opens with a number as asked, and the entries of numbers
                # and completion codes, first, in turn, at most half the places.
                as_asked = [n.asked for n in numbers]
                opening = [hit for hit in fused if entry_headed(hit.text, as_asked)]
                fused = _phrase_candidates(
                    _in_turns([opening, *entries.values()], lambda hit: hit.chunk_id),
                    fused, limit, max_per_page, max_per_doc,
                )
                span.set_attribute("rag.printed_forms", len(entries))
            if named_hits:
                fused = _phrase_candidates(named_hits, fused, limit, max_per_page, max_per_doc)
            hits = _diversify_with_span(fused, limit, max_per_page, max_per_doc)
            if fill_identifiers:
                # Section 7e. One rule whichever filter answered: the hits so far that carry a named
                # identifier stay, in their order; the documented form, then the relaxed filter's hits
                # (its rest when it answered), take only the places they leave free.
                exact = [hit for hit in hits if carried.get(hit.chunk_id)]

                def _after(kept: list[SearchHit], more: list[SearchHit]) -> list[SearchHit]:
                    held = {hit.chunk_id for hit in kept}
                    return diversify_hits(
                        [hit for hit in more if hit.chunk_id not in held], limit, max_per_page, max_per_doc, kept=kept
                    )

                hits = exact
                form_flt = documented_form_filter(identifiers, product, version)
                if form_flt is not None and len(hits) < limit:
                    hits = _after(hits, await _further("form", form_flt))
                if len(hits) < limit:
                    relaxed = any(pool.retries == len(retry_flts) for pool in prefetched)
                    hits = _after(hits, fused if relaxed else await _further("relaxed", retry_flts[-1][0]))
                hits = exact + [hit.as_fill() for hit in hits[len(exact):]]
                if count := len(hits) - len(exact):
                    timings["identifier_filled"] = count
                span.set_attribute("rag.identifier_filled", count)
            return hits, bool(named_hits)

        try:
            hits, name_phrase_hit = await _assembled()
        except _RerankFailed as exc:
            # Never a part: passes scored before the failure lose their order and their counts too.
            scorer = None
            for name in ("rerank_passes", "rerank_scored", "rerank_identifier_passes"):
                timings.pop(name, None)
            timings[RERANK_FAILED] = 1
            span.set_attribute(f"rag.{RERANK_FAILED}", True)
            log.warning(json_log("retrieve", RERANK_FAILED, error=error_type(exc.__cause__),
                                 rerank_ms=timings["rerank_ms"]))
            hits, name_phrase_hit = await _assembled()
        if mark_carried:
            hits = [hit.carrying(carried.get(hit.chunk_id, frozenset())) for hit in hits]
        if WORD_SEARCH_ONLY in timings:
            span.set_attribute(f"rag.{WORD_SEARCH_ONLY}", True)
        if phrase_flt is not None:
            span.set_attribute(
                "rag.name_phrase",
                "error" if phrase_prefetched is None else ("hits" if name_phrase_hit else "none"),
            )
        span.set_attributes(
            {
                "rag.query_kind": query_kind(identifiers),
                "rag.hits": len(hits),
                "rag.filter_fallback": filter_fallback,
            }
        )

    return hits, query_kind(identifiers), timings


async def identifier_lookup(
    client: PassageReader,
    embedder: Embedder,
    collection: str,
    identifiers: QueryIdentifiers,
    text: str,
    *,
    product: str | None = None,
    version: str | None = None,
    limit: int = IDENTIFIER_LOOKUP_WINDOW,
    payload_fields: Sequence[str] = RETRIEVE_PAYLOAD_FIELDS,
) -> list[SearchHit]:
    """One exact lookup of one identifier (docs/retrieval.md section 3c); no model call.

    The filter is `build_filter` of `identifiers` (one family, one identifier) and the
    caller's scope, with no relaxed retry: an empty result means the collection holds no chunk
    carrying the identifier in that scope, and every hit carries it. Ranked by the BM25 leg of
    `text` (the identifier as written); a chunk whose text spells the identifier another way
    (`S0C4` for `0C4`) is out of that leg's reach, so an empty ranked read is followed by one
    filtered read with no vector. Chunks with a line headed by `text` come first."""
    flt = build_filter(identifiers, product=product, version=version)
    if flt is None or not identifiers.has_identifiers:
        return []
    with start_as_current_span(
        tracer, "retrieve.identifier_lookup", kind=SpanKind.CLIENT, attributes={"rag.limit": limit},
    ) as span:
        (sparse_idx, sparse_val), = await asyncio.to_thread(embedder.sparse_query, [text])
        hits: list[SearchHit] = []
        if sparse_idx:
            response = await client.query_points(
                collection,
                query=models.SparseVector(indices=list(sparse_idx), values=list(sparse_val)),
                using="bm25",
                limit=limit,
                query_filter=flt,
                with_payload=list(payload_fields),
            )
            # The raw score by words says how many passages hold the identifier, closed ones too (ADR-0037).
            hits = [_to_hit(point, 0.0 if client.scope.limited else point.score) for point in response.points]
        if not hits:
            records, _ = await client.scroll(
                collection, scroll_filter=flt, limit=limit,
                with_payload=list(payload_fields),
            )
            hits = [hit_from_payload(str(r.id), r.payload or {}, 0.0) for r in records]
        span.set_attribute("rag.hits", len(hits))
    return sorted(hits, key=lambda hit: not entry_headed(hit.text, [text]))
