# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Shared answer pipeline for single-turn answer and OpenAI-compatible chat:
one budget, prompt, retrieval and inference logic.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import zip_longest
from typing import Any, Final, Literal, Protocol, TypedDict

import httpx2
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import SpanKind, Status, StatusCode

from rosetta.agent import (
    answer_expand,
    answer_front,
    answer_near,
    answer_research,
    answer_select,
    answer_whole,
    chat_topic,
    identifier_lookups,
    not_filed,
    script_findings,
    script_places,
    turn_record,
)
from rosetta.agent.answer import (
    REASON_MALFORMED_FRAME,
    REASON_MISSING_FINISH,
    EvidenceEntry,
    ParsedAnswer,
    PreparedPrompt,
    PromptBudgetExceeded,
    PromptEvidence,
    PromptParts,
    SuppliedExcerpt,
    TruncatedStreamError,
    VerificationState,
    assert_reasoning_model,
    build_chat_messages,
    build_messages,
    classify_query_complexity,
    coding_mode_applies,
    names_subject,
    parse_answer,
    spl_mode_applies,
    verification_state_for,
)
from rosetta.agent.answer_tools import NOT_MADE_START, STOP_SENTENCES, ToolLedger
from rosetta.agent.chat_turn import (
    chat_body_chars as chat_body_chars,  # noqa: PLC0414 — preserve the existing helper import
)
from rosetta.agent.chat_turn import is_unsearchable_query, prepare_chat_turn
from rosetta.agent.code_follow_up import SAME_CODE_LINE, is_code_follow_up, repeats_previous_code
from rosetta.agent.core_ports import (
    AnswerModel,
    FiledReader,
    IdentifierLookup,
    ModelDone,
    ModelToken,
    PromptBuilder,
    RetrievalResult,
    Retriever,
    ScriptPlaces,
)
from rosetta.agent.excerpt_numbers import ExcerptNumbers, PlainNumbers, as_written
from rosetta.agent.images import TurnImages, image_count
from rosetta.agent.investigate import Report
from rosetta.agent.investigation_log import in_history as without_log
from rosetta.agent.live_state import ZosObservation
from rosetta.agent.manual_access import NO_MANUALS_LINE, READABLE
from rosetta.agent.script_request import ScriptRequest, script_request
from rosetta.agent.tokenizer import prompt_token_upper_bound as _prompt_token_upper_bound
from rosetta.agent.tool_groups import NOT_AVAILABLE_PATTERN, NOT_AVAILABLE_START, not_available_line
from rosetta.agent.user_message import derive_retrieval_query
from rosetta.config import REASONING_EFFORTS, ReasoningEffort, Settings
from rosetta.logs import error_type
from rosetta.ports import WORD_SEARCH_ONLY, ChatMessage, Tokenizer, TokenUsage
from rosetta.retrieve.filters import parse_query
from rosetta.retrieve.hebrew import marker_prefixes
from rosetta.retrieve.index_door import PassageReader, Scope
from rosetta.retrieve.query import SearchHit, window_slot
from rosetta.retrieve.screen import screen_query
from rosetta.tracing import bind_module_tracer, start_as_current_span

VALID_REASONING_EFFORTS: frozenset[ReasoningEffort] = frozenset(REASONING_EFFORTS)

tracer: trace.Tracer = trace.get_tracer("rosetta.agent")
bind_module_tracer(__name__, "tracer", "rosetta.agent")
log = logging.getLogger(__name__)

_EMPTY_ANSWER_MAX_TERMS = 5


# Approved wording (2026-12-24), true when one or all of the turn's searches had no question vector
# (docs/retrieval.md section 7g). Opens the answer, after the lines on what the turn read.
WORD_SEARCH_ONLY_LINE: Final = (
    "At least one search for this answer could use only the words of the question, "
    "so relevant passages may be missing.")


def empty_hits_answer(query: str, *, word_search_only: bool = False, limited: bool = False) -> str:
    """Message for the no-hits path; identifier queries name the missing codes (capped).
    A turn with a search by words alone is no proof of absence, and its message says so (wording approved 2026-12-24).
    While readers are `limited` it claims only what the user may read (agent/manual_access.py).

    Not an unfiltered-serve fallback: that would serve the must_not sibling.
    """
    ids = parse_query(query)
    terms = ids.message_ids + ids.doc_ids + ids.members
    manuals, where = (READABLE.capitalize(), f" in {READABLE}") if limited else ("The manuals", "")
    if not terms and word_search_only:
        return (f"No manual excerpts were found for this question this time. {manuals} may still cover it: "
                "ask again in a few minutes, or use words the manuals use, such as an English term, "
                "a message ID or a command name.")
    if not terms:
        return f"No supporting manual excerpts were found for this question{where}."
    shown = ", ".join(terms[:_EMPTY_ANSWER_MAX_TERMS])
    if len(terms) > _EMPTY_ANSWER_MAX_TERMS:
        shown += f", +{len(terms) - _EMPTY_ANSWER_MAX_TERMS} more"
    if word_search_only:
        return (f"No manual excerpts that carry {shown} were found this time. "
                f"{manuals} may still cover it: ask again in a few minutes.")
    return f"No manual excerpts carry {shown}{where}."


@dataclass
class AnswerCoreInput:
    query: str
    messages: list[ChatMessage] | None = None
    product: str | None = None
    version: str | None = None
    splunk_context: str | None = None
    temperature: float | None = None
    is_chat: bool = False
    hits: list[SearchHit] | None = None
    query_kind: str | None = None
    timings: dict[str, int] | None = None
    reasoning_effort: ReasoningEffort | None = None
    # Effective retrieval text (e.g. anchored follow-up or image reads); None: message's own query.
    search_query: str | None = None
    # The latest user message's images and their reads (/v1/chat only).
    images: TurnImages | None = None
    # Per-request research mode opt-in (ADR-0013, /v1/chat* only).
    research_mode: bool = False
    # This turn's z/OS dataset read (ADR-0012, Docs routes only).
    zos: ZosObservation | None = None
    # Fixed line opening a follow-up's answer in an observation-bearing chat.
    answer_notice: str | None = None
    # The live sources without which the answer was made (tool_groups.not_available_line).
    live_missing: tuple[str, ...] = ()
    # What follows the notice of this turn's one z/OS read at a site with several systems: which system
    # and why, and the site's hints on the name (rosetta/zos_systems.py).
    system_note: str = ""
    # Per-request tool-research opt-in (ADR-0017, streaming /v1/chat* only), the texts the
    # turn searched, and the stage's ledger once it ran (it then replaces `zos`).
    tool_research: bool = False
    searched_texts: tuple[str, ...] = ()
    tool_ledger: ToolLedger | None = None
    # The turn's identifier lookups (IDENTIFIER_LOOKUPS_ENABLED); None when none ran.
    identifier_lookups: identifier_lookups.LookupOutcome | None = None
    # Codes that only a live read showed and that were looked up: a long excerpt is cut around their entries.
    entries_asked: tuple[str, ...] = ()
    # Which identifiers of the question no indexed text holds (ANSWER_NOT_FILED_ENABLED), and the
    # text the model reads first about them; None and empty when nothing is proved absent.
    not_filed: not_filed.NotFiled | None = None
    refusal: str = ""
    # The turn's read-whole stage (READ_WHOLE_ENABLED); None when it did not run.
    read_whole: answer_whole.WholeOutcome | None = None
    # The summary of the chat's earlier part (agent/chat_compact.py).
    earlier_chat: str | None = None
    # The age of each live reading the chat already holds (agent/reading_age.py); empty: it holds none.
    earlier_readings: str = ""
    # Build the chat prompt as with auto-compact off: the endpoint refused a longer one.
    plain_chat: bool = False
    # What answers a round of an investigation in place of a model's answer (agent/investigate.py).
    report: Report | None = None
    # The user is proven and may read no manual; set from the reader of the turn.
    no_manuals: bool = False


class ComplexityClassifier(Protocol):
    """The complexity seam: `classify_query_complexity`'s shape."""

    def __call__(self, query: str, hebrew_prefixes: tuple[str, ...] = (), /) -> str: ...


@dataclass
class AnswerCoreDeps:
    settings: Settings
    llm: AnswerModel
    retrieve: Retriever
    tokenizer: Tokenizer | None = None
    build_messages_fn: PromptBuilder[str] | None = None
    build_chat_messages_fn: PromptBuilder[list[ChatMessage]] | None = None
    classify_query_complexity_fn: ComplexityClassifier | None = None
    # Neighbour expansion reads (ANSWER_EXPAND_ENABLED); None: the stage falls back.
    neighbours: PassageReader | None = None
    # Exact identifier lookups of a long message (IDENTIFIER_LOOKUPS_ENABLED); None: none run.
    lookup: IdentifierLookup | None = None
    # Whether the index holds an identifier (ANSWER_NOT_FILED_ENABLED); None: nothing is claimed.
    filed: FiledReader | None = None
    # The first places of a request for a script (ANSWER_SCRIPT_PLACES_ENABLED); None: none are kept.
    script_places: ScriptPlaces | None = None
    # What the user may read, for the words of an absence alone: the readers above keep to it themselves. None: nothing limits.
    scope: Scope | None = None


def _limited(deps: AnswerCoreDeps) -> bool:
    return deps.scope is not None and deps.scope.limited


def _query_complexity(deps: AnswerCoreDeps, search_text: str) -> str:
    """The complexity class. The Hebrew words' prefixes are passed only while
    QUERY_HEBREW_MARKERS_ENABLED is on, so with the key off the seam is called as before."""
    classify_fn = deps.classify_query_complexity_fn or classify_query_complexity
    prefixes = marker_prefixes(deps.settings)
    return classify_fn(search_text, prefixes) if prefixes else classify_fn(search_text)


def _prepare_chat_input(input_data: AnswerCoreInput, settings: Settings) -> AnswerCoreInput:
    if not input_data.is_chat:
        return input_data
    turn = prepare_chat_turn(input_data.messages or [], settings, input_data.splunk_context)
    return replace(input_data, query=turn.query, messages=turn.messages)


class LLMChatError(Exception):
    """Raised when the LLM chat invocation fails."""

    def __init__(self, original: Exception) -> None:
        super().__init__(str(original))
        self.original = original


class RetrievalError(Exception):
    """Raised when the retrieval leg fails; mapped to /v1/search's 502 shape."""

    def __init__(self, original: Exception) -> None:
        super().__init__(str(original))
        self.original = original


async def resolve_search_query(
    input_data: AnswerCoreInput,
    deps: AnswerCoreDeps,
    parent_span: trace.Span | None = None,
) -> str:
    """Resolve the active message's derived retrieval query without calling a model."""
    input_data = _prepare_chat_input(input_data, deps.settings)
    return derive_retrieval_query(input_data.query, deps.settings)


def local_search_queries(input_data: AnswerCoreInput, settings: Settings) -> list[str]:
    """What `plan_search` will search that needs no model call to know, in leg order: the
    derived retrieval query, then the anchor when follow-up anchoring applies."""
    input_data = _prepare_chat_input(input_data, settings)
    literal = derive_retrieval_query(input_data.query, settings)
    anchor = _anchor_query(input_data, settings, literal)
    return [literal] if anchor is None else [literal, anchor]


type FollowUpMode = Literal["literal", "anchored"]


@dataclass(frozen=True)
class SearchPlan:
    """What one turn searches: `query` always, `anchor` (an earlier user message) in
    `anchored` mode; `mode` is the text-free span label. `script`: the script the message asks for
    (ANSWER_SCRIPT_PLACES_ENABLED); for a new one both are searched as text."""

    mode: FollowUpMode
    query: str
    anchor: str | None = None
    script: ScriptRequest | None = None

    @property
    def search_text(self) -> str:
        return f"{self.anchor}\n{self.query}" if self.anchor is not None else self.query


def _anchor_query(input_data: AnswerCoreInput, settings: Settings, literal: str) -> str | None:
    """An earlier user message's retrieval query to anchor a follow-up, else None: the previous
    message's, or with CHAT_FOLLOWUP_TOPIC_ENABLED the topic's (`_topic_anchor`). `literal` is the
    message's own.

    Never for identifier or trap messages, an unsearchable antecedent, or the same text."""
    messages = input_data.messages or []
    if not (input_data.is_chat and settings.chat_followup_anchor_enabled and len(messages) > 1):
        return None
    if settings.chat_followup_topic_enabled:
        return _topic_anchor(literal, messages[:-1], settings)
    if names_subject(literal) or screen_query(literal, settings=settings) == "trap":
        return None
    earlier = next((m.content for m in reversed(messages[:-1]) if m.role == "user"), "")
    if is_unsearchable_query(earlier):
        return None
    earlier = earlier.strip()
    anchor = derive_retrieval_query(earlier, settings)
    if anchor == literal or screen_query(anchor, settings=settings) == "trap":
        return None
    return anchor


def _topic_anchor(literal: str, history: list[ChatMessage], settings: Settings) -> str | None:
    """The latest earlier user message that says what it is about (docs/agent.md#follow-up-topic).

    Looks back over at most chat_topic.LOOKBACK_MESSAGES user messages, none older than the
    history the prompt keeps; when none has a subject, the previous message, as without the key.
    A trap met on the way ends the search, as a trap antecedent does without the key."""
    if screen_query(literal, settings=settings) == "trap":
        return None
    identifier = names_subject(literal)
    if identifier and not chat_topic.asks_about_an_earlier_topic(literal):
        return None
    earlier = [m.content for m in reversed(history[-settings.chat_history_messages():]) if m.role == "user"]
    previous: str | None = None
    topic: str | None = None
    for text in earlier[:chat_topic.LOOKBACK_MESSAGES]:
        if is_unsearchable_query(text):
            continue
        candidate = derive_retrieval_query(text.strip(), settings)
        if screen_query(candidate, settings=settings) == "trap":
            return None
        previous = previous or candidate
        if chat_topic.carries_subject(candidate):
            topic = candidate
            break
    if topic is None and not identifier:
        topic = previous
    if topic is None or topic == literal:
        return None
    if not identifier and chat_topic.opens_another_topic(literal, topic):
        return None
    return topic


async def plan_search(
    input_data: AnswerCoreInput,
    deps: AnswerCoreDeps,
    parent_span: trace.Span | None = None,
) -> SearchPlan:
    """The one owner of what a turn searches, for the core branch and every chat route.

    The mode is set on `parent_span` for chat follow-ups as a fixed label, never text."""
    input_data = _prepare_chat_input(input_data, deps.settings)
    query = await resolve_search_query(input_data, deps, parent_span)
    anchor = _anchor_query(input_data, deps.settings, query)
    mode: FollowUpMode = "anchored" if anchor is not None else "literal"
    if parent_span is not None and input_data.is_chat and len(input_data.messages or []) > 1:
        parent_span.set_attribute("rag.followup_mode", mode)
    message = _coding_text(input_data)
    if (deps.settings.answer_script_places_enabled and coding_mode_applies(message, deps.settings)
            and not spl_mode_applies(message, deps.settings)):
        return SearchPlan(mode, query, anchor, script_request(message, marker_prefixes(deps.settings)))
    return SearchPlan(mode, query, anchor)


def _fuse_by_rank(
    literal: RetrievalResult, anchored: RetrievalResult, hit_limit: int,
) -> RetrievalResult:
    """Interleave two ranked lists literal-first, by rank: scores of different queries
    are not comparable."""
    limit = max(hit_limit, len(literal.hits), len(anchored.hits))
    seen: set[str] = set()
    hits: list[SearchHit] = []
    for pair in zip_longest(literal.hits, anchored.hits):
        for hit in pair:
            if hit is not None and hit.chunk_id not in seen:
                seen.add(hit.chunk_id)
                hits.append(hit)
    timings = dict(literal.timings)
    for key, value in anchored.timings.items():
        timings[key] = timings.get(key, 0) + value
    # One search on words alone leaves half a question to score by: none is kept.
    vectors = ((*literal.question_vectors, *anchored.question_vectors)
               if literal.question_vectors and anchored.question_vectors else ())
    return RetrievalResult(hits[:limit], literal.kind, timings, question_vectors=vectors)


async def _retrieve_legs(
    plan: SearchPlan, source: AnswerCoreInput, deps: AnswerCoreDeps, limit: int | None,
) -> tuple[RetrievalResult, RetrievalResult | None]:
    """A plan's searches, unfused, run concurrently; either leg failing fails the turn."""
    # Optional keywords are passed only when they apply, so other calls keep their exact set.
    extra: dict[str, Any] = {} if limit is None else {"limit": limit}
    if plan.script is not None and plan.script.kind == "new":
        extra["names_in_text"] = True

    async def _run_leg(query: str) -> RetrievalResult:
        with turn_record.tool_call("retrieval") as call:
            found = await deps.retrieve(
                query, product=source.product,
                version=source.version, settings=deps.settings, **extra,
            )
            call.found(found)
            return found

    if plan.anchor is None:
        return await _run_leg(plan.query), None
    literal_task = asyncio.create_task(_run_leg(plan.query))
    anchor_task = asyncio.create_task(_run_leg(plan.anchor))
    try:
        found, anchored = await asyncio.gather(literal_task, anchor_task)
    except BaseException:
        for task in (literal_task, anchor_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(literal_task, anchor_task, return_exceptions=True)
        raise
    return found, anchored


def _fuse_legs(
    found: RetrievalResult, anchored: RetrievalResult | None, settings: Settings,
    limit: int | None,
) -> RetrievalResult:
    if anchored is None:
        return found
    return _fuse_by_rank(found, anchored, settings.answer_hit_limit if limit is None else limit)


async def retrieve_planned(
    plan: SearchPlan, source: AnswerCoreInput, deps: AnswerCoreDeps,
    limit: int | None = None,
) -> RetrievalResult:
    """Run a plan's retrieval, fused literal-first; `limit`, when given, replaces
    `answer_hit_limit` for each leg and the fused cut."""
    found, anchored = await _retrieve_legs(plan, source, deps, limit)
    return _fuse_legs(found, anchored, deps.settings, limit)


async def retrieve_for_answer(
    plan: SearchPlan,
    source: AnswerCoreInput,
    deps: AnswerCoreDeps,
    parent_span: trace.Span | None = None,
    *,
    on_step: Callable[[str, str], None] | None = None,
    deadline_left: Callable[[], float | None] | None = None,
) -> RetrievalResult:
    """The hits one answer turn is packed from: retrieval, candidate selection or research,
    identifier lookups, the not-filed lookup, neighbour expansion, the near passages, the document
    front, then read whole, each behind its flag; the first places of a request for a script stand
    in front of what they leave. No failure of selection or of a stage after it fails the turn (a research follow-up search
    failure does); `parent_span` gets fixed labels and counts, never text. `on_step` (a chat
    stream) is handed to research mode's stage; `deadline_left` (the request's remaining
    seconds) bounds read whole."""
    found, stage_deadline = await _retrieve_selected(plan, source, deps, parent_span)
    if deps.settings.research_mode_enabled and source.research_mode:
        selected = found
        found, research = await answer_research.run_research(
            plan, found, source, deps, parent_span, span_tracer=tracer, on_step=on_step,
            stage_deadline=stage_deadline,
        )
        found = replace(found, research_searches=research.searches, select_offered=selected.select_offered,
                        select_fallback=selected.select_fallback, select_needs=selected.select_needs,
                        select_needs_empty=selected.select_needs_empty)
    if deps.settings.identifier_lookups_enabled and deps.lookup is not None:
        with turn_record.tool_call("identifier_lookups"):
            found = await identifier_lookups.run_identifier_lookups(
                source.query, found, lookup=deps.lookup, product=source.product,
                version=source.version, settings=deps.settings, parent_span=parent_span,
            )
    if deps.settings.answer_not_filed_enabled and deps.filed is not None:
        found = await _look_up_filed(
            plan, source, deps.filed, deps.settings, found, parent_span, limited=_limited(deps))
    ctx = trace.set_span_in_context(parent_span) if parent_span is not None else None
    if deps.settings.answer_expand_enabled:
        with start_as_current_span(
            tracer, "answer.expand", kind=SpanKind.CLIENT, context=ctx,
            attributes={"rag.expand_parents": len(found.hits)},
        ), turn_record.tool_call("neighbour_expansion"):
            hits, expanded = await answer_expand.expand_hits(
                deps.neighbours, deps.settings, found.hits,
                product=source.product, version=source.version,
                query=plan.query, anchor=plan.anchor, followup_queries=found.followup_queries,
            )
        if parent_span is not None:
            parent_span.set_attributes(expanded.span_attributes())
        found = replace(found, hits=hits, window_added=expanded.window_added)
    placed: list[SearchHit] = []
    if plan.script is not None and deps.script_places is not None:
        found, placed = await _keep_script_places(
            plan, plan.script, source, deps.script_places, deps.settings, found, parent_span)
    if deps.settings.answer_near_tokens:
        with start_as_current_span(
            tracer, "answer.near", kind=SpanKind.CLIENT, context=ctx,
        ), turn_record.tool_call("near_passages") as call:
            hits, near = await answer_near.add_near(
                deps.neighbours, deps.settings, found.hits, found.question_vectors,
                product=source.product, version=source.version,
            )
            call.set(outcome="fallback" if near.mode == "fallback" else "ok" if near.added else "empty",
                     items=near.added, tokens=near.tokens)
        if parent_span is not None:
            parent_span.set_attributes(near.span_attributes())
        found = replace(found, hits=hits, near_added=near.added)
    named = (answer_front.named_document((source.query, plan.query, plan.anchor))
             if deps.settings.answer_document_front_chunks else None)
    if named is not None:
        with start_as_current_span(
            tracer, "answer.document_front", kind=SpanKind.CLIENT, context=ctx,
        ), turn_record.tool_call("document_front"):
            hits, front = await answer_front.read_front(
                deps.neighbours, deps.settings, found.hits, named,
                product=source.product, version=source.version,
            )
        if parent_span is not None:
            parent_span.set_attributes(front.span_attributes())
        found = replace(found, hits=hits, front_added=front.added)
    if deps.settings.read_whole_enabled:
        with start_as_current_span(
            tracer, "answer.read_whole", kind=SpanKind.CLIENT, context=ctx,
            attributes={"rag.read_whole_parents": len(found.hits)},
        ), turn_record.tool_call("read_whole"):
            hits, whole = await answer_whole.read_whole(
                deps.neighbours, deps.settings, found.hits,
                product=source.product, version=source.version, deadline_left=deadline_left,
            )
        if parent_span is not None and whole is not None:
            parent_span.set_attributes(whole.span_attributes())
        found = replace(found, hits=hits, read_whole=whole)
    return replace(found, hits=script_places.in_front(placed, found.hits)) if placed else found


async def _keep_script_places(
    plan: SearchPlan, request: ScriptRequest, source: AnswerCoreInput, read: ScriptPlaces,
    settings: Settings, found: RetrievalResult, parent_span: trace.Span | None,
) -> tuple[RetrievalResult, list[SearchHit]]:
    """`found` without as many of its last excerpts as the first places of a request for a script take,
    and those places: no later stage reads on from them. A failed read leaves the excerpts as they are."""
    with turn_record.tool_call("script_places") as call:
        try:
            async with asyncio.timeout(settings.evidence_timeout_s):
                read_places = await read(
                    plan.search_text, request=request, product=source.product,
                    version=source.version, settings=settings)
        except Exception as exc:  # noqa: BLE001 — an optional stage must not fail the answer
            log.warning("script places failed (%s); packing the excerpts unchanged", error_type(exc))
            call.set(outcome="fallback", items=0)
            return found, []
        places, kept = script_places.in_first_places(read_places, found.hits)
        call.set(outcome="ok" if places else "empty", items=len(places))
    counts = script_places.place_counts(places)
    if parent_span is not None:
        parent_span.set_attributes({f"rag.{name}": count for name, count in counts.items()})
    return replace(found, hits=kept, timings={**found.timings, **counts}), places


async def _look_up_filed(
    plan: SearchPlan, source: AnswerCoreInput, read: FiledReader, settings: Settings,
    found: RetrievalResult, parent_span: trace.Span | None, *, limited: bool,
) -> RetrievalResult:
    """`found` with which identifiers of the question the index does not hold. Only the user's own
    words name one: an image's reading may be wrong. A turn with an image or telemetry asks about
    more than the identifier."""
    images = source.images
    with turn_record.tool_call("not_filed") as call:
        outcome = await not_filed.look_up(
            source.query if images is None else images.typed, plan.anchor, read=read, settings=settings)
        if outcome is None:
            call.set(outcome="empty", items=0)
            return found
        call.set(outcome="error" if outcome.failed else "ok", items=len(outcome.names))
    if images is not None or source.splunk_context:
        outcome = replace(outcome, alone=False)
    counts = outcome.counts()
    if parent_span is not None:
        parent_span.set_attributes({f"rag.{name}": count for name, count in counts.items()})
    return replace(found, not_filed=replace(outcome, limited=limited), timings={**found.timings, **counts})


async def _widen(
    plan: SearchPlan, source: AnswerCoreInput, deps: AnswerCoreDeps, found: RetrievalResult, wide: int,
) -> RetrievalResult:
    """The candidates of an identifier question: its ordinary result `found`, then further hits of a
    search for `wide` of them, so a selection call that fails packs exactly `found`."""
    more = await retrieve_planned(plan, source, deps, wide)
    held = {hit.chunk_id for hit in found.hits}
    hits = (found.hits + [hit for hit in more.hits if hit.chunk_id not in held])[:wide]
    timings = {
        key: found.timings.get(key, 0) + more.timings.get(key, 0)
        for key in found.timings.keys() | more.timings.keys()
    }
    if "identifier_filled" in timings:
        timings["identifier_filled"] = found.timings.get("identifier_filled", 0)
    return replace(found, hits=hits, timings=timings)


async def _retrieve_selected(
    plan: SearchPlan, source: AnswerCoreInput, deps: AnswerCoreDeps,
    parent_span: trace.Span | None,
) -> tuple[RetrievalResult, float | None]:
    """Retrieval, then candidate selection; bypassed when research mode runs (ADR-0013 D1),
    unless `research_select_enabled` keeps it. A research turn that keeps it starts its stage
    clock before the selection call (`time.monotonic`, run_research's clock), so the call
    spends the stage budget; the deadline is returned for run_research, else None."""
    settings = deps.settings
    if not settings.answer_select_enabled:
        return await retrieve_planned(plan, source, deps), None
    research = settings.research_mode_enabled and source.research_mode
    reason: answer_select.SelectReason | None = (
        "research_mode"
        if research and not settings.research_select_enabled
        else "tool_research"
        if settings.tool_research_enabled and source.tool_research
        else answer_select.bypass_reason(plan.query, plan.anchor, settings=settings)
    )
    if reason is None and settings.answer_select_candidates <= settings.answer_hit_limit:
        reason = "few_candidates"
    stage_deadline: float | None = None
    wide = settings.answer_select_candidates
    found: RetrievalResult | None = None
    pinned: list[SearchHit] = []
    places: list[SearchHit] = []
    if reason is not None:
        found = await retrieve_planned(plan, source, deps)
        if reason == "identifier" and wide > settings.answer_hit_limit:
            if any(hit.fills_free_place() for hit in found.hits):
                # The identifiers left places free and other hits fill them: those are chosen, the
                # hits that carry a named identifier are kept (docs/agent.md, candidate selection).
                pinned = [hit for hit in found.hits if not hit.fills_free_place()]
                found = await _widen(plan, source, deps, found, wide)
                reason = None
            elif len(found.hits) == settings.answer_hit_limit and answer_select.selects_identifier_question(
                plan.query, plan.anchor, settings
            ):
                # A full list: the call chooses within it, place by place. A shorter one is all there is.
                places = found.hits
                found = await _widen(plan, source, deps, found, wide)
                found = replace(found, hits=answer_select.place_candidates(found.hits, places))
                reason = None
    if found is not None and reason is not None:
        outcome = answer_select.SelectOutcome("bypass", len(found.hits), reason=reason)
    else:
        if found is None:
            literal, anchored = await _retrieve_legs(plan, source, deps, wide)
            found = _fuse_legs(literal, anchored, settings, wide)
            if anchored is not None and answer_select.pins_anchor(plan.anchor):
                pinned = answer_select.pinned_hits(found.hits, anchored.hits, settings.answer_hit_limit)
        ctx = trace.set_span_in_context(parent_span) if parent_span is not None else None
        budget_s: float | None = None
        if research:
            budget_s = settings.research_stage_budget_s
            stage_deadline = time.monotonic() + budget_s
        with start_as_current_span(
            tracer, "answer.select", kind=SpanKind.CLIENT, context=ctx,
            attributes={"rag.select_candidates": len(found.hits)},
        ), turn_record.model_kind("candidate_selection"):
            hits, outcome = await answer_select.select_candidates(
                deps.llm, settings, plan.query, plan.anchor, found.hits, pinned, budget_s=budget_s,
                places=places,
            )
        # Offered: only when the call was made; a prompt too large for the window makes none.
        called = outcome.mode != "bypass" and outcome.reason != "prompt_budget"
        found = RetrievalResult(
            hits, found.kind,
            {**found.timings, "select_identifier_calls": 1} if places and called else found.timings,
            select_offered=outcome.candidates - outcome.pinned if called else None,
            select_fallback=outcome.reason if outcome.mode == "fallback" else None,
            select_needs=outcome.needs, select_needs_empty=outcome.needs_empty,
            question_vectors=found.question_vectors)
    if parent_span is not None:
        parent_span.set_attributes(outcome.span_attributes())
    return found, stage_deadline


@dataclass
class AnswerCoreOutput:
    answer: str
    citations: list[str]
    citations_inferred: bool
    inferred_indices: list[int]
    script: str | None
    script_lang: str | None
    # Eligibility, not semantic proof; computed once so every transport agrees.
    verification_state: VerificationState
    # Scripts pass through unvalidated, so any extracted script needs human review.
    script_review_required: bool
    query_kind: str
    hits: list[SearchHit]
    finish_reason: str
    usage: TokenUsage
    timings: dict[str, int]
    llm_ms: int
    ttft_ms: int | None
    complexity: str
    parsed: ParsedAnswer
    # What the citation allowlist was derived from (`hits` stays the retrieval list).
    evidence: PromptEvidence
    # True only for a remote tokenizer measurement of the final prompt.
    budget_verified: bool = False
    supplied: tuple[SuppliedExcerpt, ...] = ()
    reasoning_effort: str | None = None
    # Characters of the user's message left out of the prompt to fit the window.
    message_omitted_chars: int = 0
    # The turn's z/OS observation facts (ADR-0012), never text.
    zos_observation: dict[str, Any] | None = None
    # A tool-research turn's calls in order and its loop summary (ADR-0017), never text.
    observations: list[dict[str, Any]] | None = None
    tool_research: dict[str, str | int] | None = None
    # A model answer written from a tool-research turn's observations with no usable excerpt
    # (TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED; ADR-0017 D1 as proposed 2026-12-16): the
    # transports finalize it as an answer, not as the no-evidence terminal. False otherwise.
    observations_only: bool = False
    # The answer call was asked once more after a length finish with nothing shown
    # (LLM_LENGTH_RETRY_ENABLED); the output is the call kept (docs/agent.md#length-recovery).
    length_retry: bool = False
    # The answer ended on the length limit after model text reached the client: the transports
    # end what they show with CUT_OFF_LINE (always; docs/agent.md#length-recovery). Never parsed or stored.
    cut_off: bool = False
    # The final prompt's count (None on the no-tokenizer path) and the older turns left out of it:
    # what chat auto-compact decides on.
    prompt_tokens: int | None = None
    turns_omitted: int = 0
    # The part of that prompt that is this turn's live reads, which no later question sends again.
    live_share: float = 0.0
    parts: PromptParts | None = None
    # Some of the chat's summary did not reach the prompt: the transports say so (SUMMARY_CUT_LINE).
    summary_cut: bool = False
    # With ANSWER_EXCERPT_NUMBERS_ENABLED: what each number shown in `answer` names, one line per
    # citation, and how many numbers named no supplied excerpt (docs/agent.md#excerpt-numbers).
    excerpt_numbers: tuple[str, ...] = ()
    excerpt_numbers_unsupplied: int = 0
    # With ANSWER_SCRIPT_CHECK_ENABLED: the check of the scripts, whose section ends `answer`.
    script_check: script_findings.ScriptFindings | None = None
    # A change request answered with the previous answer's code (docs/agent.md#same-code): the
    # transports say so above the answer (SAME_CODE_LINE). Never parsed or stored as text.
    same_code: bool = False
    # What the turn was answered from, for its replay part alone (agent/replay_part.py): its input, and
    # the prompt the kept answer was asked with, None when no model was asked. Never in a response or a log.
    asked: AnswerCoreInput | None = None
    prompt: PreparedPrompt | None = None


class CoreToken(TypedDict):
    type: Literal["token"]
    delta: str
    ttft_ms: int | None


class CoreFinal(TypedDict):
    type: Literal["final"]
    output: AnswerCoreOutput


type CoreEvent = CoreToken | CoreFinal


def _resolve_reasoning_effort(
    input_data: AnswerCoreInput, settings: Settings, complexity: str
) -> ReasoningEffort:
    """Explicit override wins when valid; else the complexity default."""
    if input_data.reasoning_effort in VALID_REASONING_EFFORTS:
        return input_data.reasoning_effort
    return (
        settings.llm_reasoning_effort_complex
        if complexity == "complex"
        else settings.llm_reasoning_effort_simple
    )


def _image_tokens(settings: Settings, messages: list[ChatMessage]) -> int:
    """Images priced at LLM_IMAGE_TOKEN_RESERVE each; text counts never see them."""
    return image_count(messages) * settings.llm_image_token_reserve


def _output_cap(settings: Settings, complexity: str, prepared: PreparedPrompt) -> int | None:
    """Completion cap bounding `real prompt + cap <= window - safety margin`, or None.

    Estimator-only counts send the full cap only if it fits beside the byte upper
    bound, else none: a smaller cap would cut answers (the bound overstates ~4x).
    LLM_ANSWER_OUTPUT_CEILING set raises the full cap to the room the prompt leaves (the
    verified count, else the byte upper bound), up to the ceiling; never below the full cap,
    never where the byte bound leaves less than it, and never on a prompt carrying images.
    With LLM_LARGE_PROMPT_BUDGET_ENABLED, room for at least half the full cap is sent as the cap."""
    thinking = (
        settings.llm_thinking_reserve_tokens_complex
        if complexity == "complex"
        else settings.llm_thinking_reserve_tokens_simple
    )
    full = settings.llm_reserved_output_tokens + thinking
    # An image is priced by its reserve, not counted, so the room it leaves is unknown.
    ceiling = 0 if image_count(prepared.messages) else settings.llm_answer_output_ceiling
    if prepared.budget_verified:
        if not ceiling or prepared.prompt_tokens is None:
            return full
        room = settings.llm_max_model_len - prepared.prompt_tokens - settings.llm_token_safety_margin
        return max(full, min(ceiling, room))
    if prepared.prompt_tokens is None:
        return None
    room = (
        settings.llm_max_model_len
        - _prompt_token_upper_bound(prepared.messages)
        - _image_tokens(settings, prepared.messages)
        - settings.llm_token_safety_margin
    )
    if room < full:
        return room if settings.llm_large_prompt_budget_enabled and 2 * room >= full else None
    return max(full, min(ceiling, room)) if ceiling else full


async def _build_prepared_prompt(
    input_data: AnswerCoreInput,
    deps: AnswerCoreDeps,
    hits: list[SearchHit],
    complexity: str,
    effort: str,
    root_ctx: Context | None,
    temperature: float | None = None,
    coding: bool = False,
    spl: bool = False,
) -> PreparedPrompt:
    """One prompt-build owner for the JSON and streaming executors."""
    prepared = await _prepare_prompt(
        input_data, deps, hits, complexity, effort, root_ctx, temperature, coding, spl)
    # Reading-window, near-passage and document-front chunks the prompt budget left out
    # (docs/agent.md#reading-window, #near-passages, #document-front: the front's slots are the
    # negative ones, and the window and the near passages are never both on); each attribute
    # exists only on a turn that offered such chunks to packing.
    slots = {i: slot for i, hit in enumerate(hits, 1) if (slot := window_slot(hit)) is not None}
    if slots and root_ctx is not None:
        supplied = {entry.prompt_index for entry in prepared.evidence.entries}
        for name, offered in (
            ("rag.near_token_cut" if deps.settings.answer_near_tokens else "rag.expand_window_token_cut",
             [i for i, slot in slots.items() if slot >= 0]),
            ("rag.document_front_token_cut", [i for i, slot in slots.items() if slot < 0]),
        ):
            if offered:
                trace.get_current_span(root_ctx).set_attribute(
                    name, sum(1 for i in offered if i not in supplied))
    return prepared


async def _prepare_prompt(
    input_data: AnswerCoreInput,
    deps: AnswerCoreDeps,
    hits: list[SearchHit],
    complexity: str,
    effort: str,
    root_ctx: Context | None,
    temperature: float | None = None,
    coding: bool = False,
    spl: bool = False,
) -> PreparedPrompt:
    settings = deps.settings
    # Optional keywords are passed only when they apply, so other calls keep
    # their exact keyword set. SPL takes precedence over coding.
    mode_kw: dict[str, Any] = {"spl": True} if spl else ({"coding": True} if coding else {})
    if input_data.tool_ledger is not None:
        if input_data.tool_ledger.observations:
            mode_kw = {**mode_kw, "zos": input_data.tool_ledger.observations}
        if input_data.tool_ledger.followed is not None:
            mode_kw = {**mode_kw, "followed": input_data.tool_ledger.followed}
        if input_data.tool_ledger.site is not None:
            mode_kw = {**mode_kw, "site_note": input_data.tool_ledger.site.statement()}
    elif input_data.zos is not None:
        mode_kw = {**mode_kw, "zos": input_data.zos}
    if input_data.refusal:
        mode_kw = {**mode_kw, "refusal": input_data.refusal}
    max_context = (
        settings.prompt_max_context_chars_complex
        if complexity == "complex"
        else settings.prompt_max_context_chars
    )
    with start_as_current_span(
        tracer,
        "prompt.build",
        context=root_ctx,
        attributes={
            "rag.query_complexity": complexity,
            "rag.reasoning_effort": effort,
            "rag.max_context_chars": max_context,
        },
    ):
        if input_data.is_chat and input_data.messages:
            build_chat_fn = deps.build_chat_messages_fn or build_chat_messages
            extra: dict[str, Any] = {"search_query": _search_text(input_data, settings)}
            image_kw: dict[str, Any] = (
                {"images": input_data.images} if input_data.images is not None else {}
            )
            if input_data.earlier_chat is not None:
                extra["earlier_chat"] = input_data.earlier_chat
            if input_data.earlier_readings:
                extra["earlier_readings"] = input_data.earlier_readings
            if input_data.plain_chat:
                extra["plain"] = True
            if input_data.entries_asked:
                extra["entries_asked"] = input_data.entries_asked
            return await asyncio.to_thread(
                build_chat_fn,
                input_data.messages,
                hits,
                product=input_data.product,
                version=input_data.version,
                splunk_context=input_data.splunk_context,
                max_context_chars=max_context,
                max_chunk_chars=settings.prompt_max_chunk_chars,
                max_chunk_chars_narrative=(
                    settings.prompt_max_chunk_chars_complex if complexity == "complex" else None
                ),
                splunk_context_max_chars=settings.splunk_context_max_chars,
                complexity=complexity,
                tokenizer=deps.tokenizer,
                settings=settings,
                order=settings.prompt_order,
                reasoning_effort=effort,
                temperature=temperature,
                **extra,
                **mode_kw,
                **image_kw,
            )
        build_msg_fn = deps.build_messages_fn or build_messages
        return await asyncio.to_thread(
            build_msg_fn,
            input_data.query,
            hits,
            product=input_data.product,
            version=input_data.version,
            splunk_context=input_data.splunk_context,
            max_context_chars=max_context,
            max_chunk_chars=settings.prompt_max_chunk_chars,
            max_chunk_chars_narrative=(
                settings.prompt_max_chunk_chars_complex if complexity == "complex" else None
            ),
            splunk_context_max_chars=settings.splunk_context_max_chars,
            complexity=complexity,
            tokenizer=deps.tokenizer,
            settings=settings,
            order=settings.prompt_order,
            reasoning_effort=effort,
            temperature=temperature,
            **mode_kw,
        )


class EvidenceBudgetExceeded(PromptBudgetExceeded):
    """Hits were retrieved but packing supplied no usable excerpt.

    A subtype so transports keep the one budget mapping; carries no prompt or manual text."""

    def __init__(self, retrieved: int) -> None:
        Exception.__init__(
            self, f"no retrieved excerpt fit the prompt budget ({retrieved} retrieved)"
        )
        self.used = 0
        self.limit = 0
        self.retrieved = retrieved


def _require_supplied_evidence(prepared: PreparedPrompt, retrieved: int) -> None:
    """Never ask the model to answer from zero supplied (non-empty) excerpts."""
    if not any(entry.included_chars > 0 for entry in prepared.evidence.entries):
        raise EvidenceBudgetExceeded(retrieved)


def _finalize_answer(
    content: str,
    prepared: PreparedPrompt,
    *,
    hits: list[SearchHit],
    kind: str,
    timings: dict[str, int],
    complexity: str,
    finish_reason: str,
    usage: TokenUsage,
    llm_ms: int,
    ttft_ms: int | None,
    reasoning_effort: str | None = None,
    observations_only: bool = False,
    numbers: ExcerptNumbers | None = None,
) -> AnswerCoreOutput:
    """One finalize owner for both executors: citation parsing and the verification state, both
    from the text as the model wrote it; `numbers` then decides how the shown answer spells its
    excerpt numbers."""
    parsed = parse_answer(content, prepared.evidence)
    shown = parsed.answer if numbers is None else numbers.finished(
        content, parsed.answer, lambda text: parse_answer(text, prepared.evidence).answer)
    return AnswerCoreOutput(
        answer=shown,
        citations=parsed.citations,
        citations_inferred=parsed.citations_inferred,
        inferred_indices=parsed.inferred_indices,
        script=parsed.script,
        script_lang=parsed.script_lang,
        verification_state=verification_state_for(
            answer=parsed.answer,
            citations=parsed.citations,
            citations_inferred=parsed.citations_inferred,
            finish_reason=finish_reason,
            abstained=parsed.abstained,
            empty_hits=False,
            script_present=bool(parsed.script),
            supplied=prepared.evidence.allowed_citations,
            doc_ids=prepared.evidence.doc_ids,
        ),
        script_review_required=parsed.script is not None,
        query_kind=kind,
        hits=hits,
        finish_reason=finish_reason,
        usage=usage,
        timings=timings,
        llm_ms=llm_ms,
        ttft_ms=ttft_ms,
        complexity=complexity,
        parsed=parsed,
        evidence=prepared.evidence,
        budget_verified=prepared.budget_verified,
        supplied=prepared.supplied,
        reasoning_effort=reasoning_effort,
        message_omitted_chars=prepared.message_omitted_chars,
        observations_only=observations_only,
        prompt_tokens=prepared.prompt_tokens,
        turns_omitted=prepared.turns_omitted,
        live_share=prepared.live_share,
        parts=prepared.parts,
        summary_cut=prepared.summary_cut,
        # A decline cites nothing, so it lists nothing either.
        excerpt_numbers=() if numbers is None or parsed.abstained else numbers.lines(),
        excerpt_numbers_unsupplied=0 if numbers is None else numbers.unsupplied,
    )


def _excerpt_numbers(
    settings: Settings, prepared: PreparedPrompt, is_chat: bool
) -> ExcerptNumbers | None:
    """A fresh reader of the markers in one text. With the key off only a chat answer has one, and
    only with an excerpt supplied: without any, Open WebUI gets no source to link a number to."""
    cites = {entry.prompt_index: entry.cite for entry in prepared.evidence.entries}
    if settings.answer_excerpt_numbers_enabled:
        return ExcerptNumbers(cites)
    return PlainNumbers(cites) if is_chat and cites else None


def _shown_event(event: CoreEvent, numbers: ExcerptNumbers | None) -> CoreEvent:
    """A token event with its excerpt numbers as the reader sees them; an undecided end is held
    for the next one, so an event may carry no text and still report the first token's time."""
    if numbers is None or event["type"] != "token":
        return event
    return {"type": "token", "delta": numbers.feed(event["delta"]), "ttft_ms": event["ttft_ms"]}


def _join_notice(first: str | None, second: str | None) -> str | None:
    if second is None:
        return first
    return second if first is None else f"{first}\n\n{second}"


def _lookup_line(
    input_data: AnswerCoreInput, hits: list[SearchHit], entries: Sequence[EvidenceEntry]
) -> str | None:
    """The identifier-lookup line for the text of the excerpts the model was given (each
    entry's retained range, after selection, expansion and packing); None when no lookups ran."""
    outcome = input_data.identifier_lookups
    if outcome is None:
        return None
    by_chunk = {hit.chunk_id: hit for hit in hits}
    return outcome.line([
        (by_chunk[e.chunk_id].text.strip()[e.start_char:e.included_chars], e.doc_id)
        for e in entries
        if e.included_chars > 0 and e.chunk_id in by_chunk
    ])


def _missing_lines(input_data: AnswerCoreInput) -> str | None:
    """What the answer had to do without: all manuals, the tools of a source, then identifiers that no page documents."""
    return _join_notice(_join_notice(
        NO_MANUALS_LINE if input_data.no_manuals else None, not_available_line(input_data.live_missing)),
        None if input_data.not_filed is None else input_data.not_filed.line())


def _refused(
    input_data: AnswerCoreInput, hits: list[SearchHit]
) -> tuple[AnswerCoreInput, list[SearchHit]]:
    """The turn's prompt input and excerpts once the text on absent identifiers is in it. A question
    wholly about them is given titles for its excerpts, unless a live source was read for it."""
    outcome = input_data.not_filed
    if outcome is None or not outcome.names:
        return input_data, hits
    ledger = input_data.tool_ledger
    live = input_data.zos is not None or (ledger is not None and bool(ledger.observations))
    alone = outcome.alone and not live
    titles = not_filed.titles_of(hits) if alone else []
    return replace(input_data, refusal=outcome.refusal(titles, alone=alone)), [] if alone else hits


def _search_lines(
    input_data: AnswerCoreInput, hits: list[SearchHit], entries: Sequence[EvidenceEntry]
) -> str | None:
    """The agent-written lines on what the turn lacked and on its searches of the manuals: the line on live tools that
    are away, the line on identifiers that no page documents, the line on a search by words alone, the identifier-lookup line, then the
    read-whole line."""
    limited = WORD_SEARCH_ONLY_LINE if (input_data.timings or {}).get(WORD_SEARCH_ONLY) else None
    whole = input_data.read_whole
    limited = _join_notice(_missing_lines(input_data), limited)
    return _join_notice(_join_notice(limited, _lookup_line(input_data, hits, entries)),
                        None if whole is None else whole.line(entries))


def _answer_notice(
    input_data: AnswerCoreInput, prepared: PreparedPrompt, hits: list[SearchHit]
) -> tuple[str | None, dict[str, Any] | None]:
    """The agent-written lines opening this turn's answer: the read's notice, then those on its
    searches; and the observation facts (ADR-0012)."""
    notice, facts = _read_notice(input_data, prepared)
    # After the ledger, which readers of earlier turns take from an answer's first paragraph.
    return _join_notice(notice, _search_lines(input_data, hits, prepared.evidence.entries)), facts


def _read_notice(
    input_data: AnswerCoreInput, prepared: PreparedPrompt
) -> tuple[str | None, dict[str, Any] | None]:
    """The agent-written line opening this turn's answer and the observation facts (ADR-0012)."""
    ledger = input_data.tool_ledger
    if ledger is not None:
        # The ledger opens the answer; the single-read field keeps naming the first read
        # whose text reached the prompt, so a reader of that field never sees none.
        # A search's line counts its excerpts in the final packed prompt, not the hits appended.
        supplied = {e.chunk_id for e in prepared.evidence.entries if e.included_chars > 0}
        if prepared.followed is not None:
            ledger = replace(ledger, followed=prepared.followed)
        text = ledger.text(prepared.zos_omitted_each, supplied)
        facts = ledger.facts(prepared.zos_omitted_each)
        if input_data.answer_notice is not None and not any(
            o.has_content for o in ledger.observations
        ):
            text = (
                input_data.answer_notice if text is None
                else f"{input_data.answer_notice}\n\n{text}"
            )
        # The single-read field names z/OS reads only: a Splunk search and a member listing are
        # in `observations` only.
        reads = [f for f in facts if f["source"] == "zos" and f["tool"] == ZosObservation.tool]
        first = next((f for f in reads if f["outcome"] in ("complete", "truncated")), None)
        single = first or (reads[0] if reads else None)
        if single is not None:
            single = {k: v for k, v in single.items() if k not in ("source", "tool")}
        return text, single
    zos = input_data.zos
    if zos is None:
        return input_data.answer_notice, None
    omitted = prepared.zos_omitted_chars
    if zos.has_content:
        turn_record.prompt_kept([zos], [omitted])
    notice = zos.notice(omitted)
    if input_data.answer_notice is not None and not zos.has_content:
        # A marked chat stays marked when this turn's own read brought no text.
        notice = f"{input_data.answer_notice}\n\n{notice}"
    return "\n\n".join(filter(None, (notice, input_data.system_note))), zos.fields(omitted)


def _with_notice(
    output: AnswerCoreOutput, notice: str | None, facts: dict[str, Any] | None
) -> AnswerCoreOutput:
    """Added after parsing, so the model's text can neither supply nor remove the notice."""
    if notice is None:
        return output
    return replace(output, answer=f"{notice}\n\n{output.answer}", zos_observation=facts)


def _with_tools(
    output: AnswerCoreOutput, input_data: AnswerCoreInput, prepared: PreparedPrompt
) -> AnswerCoreOutput:
    """The tool-research facts of the turn (ADR-0017); every other turn is returned as is."""
    ledger = input_data.tool_ledger
    if ledger is None:
        return output
    turn_record.prompt_kept([o for o in ledger.observations if o.has_content],
                            prepared.zos_omitted_each)
    return replace(
        output,
        observations=ledger.facts(prepared.zos_omitted_each),
        tool_research=ledger.summary(),
    )


async def _retrieve_inputs(
    source: AnswerCoreInput, deps: AnswerCoreDeps, parent_span: trace.Span | None,
) -> tuple[AnswerCoreInput, RetrievalResult]:
    if source.hits is not None:
        return source, RetrievalResult(
            source.hits, source.query_kind or "unknown", source.timings or {}
        )
    plan = await plan_search(source, deps, parent_span)
    try:
        found = await retrieve_for_answer(plan, source, deps, parent_span)
    except Exception as exc:
        raise RetrievalError(exc) from exc
    return replace(
        source, search_query=plan.search_text, identifier_lookups=found.identifier_lookups,
        not_filed=found.not_filed, read_whole=found.read_whole, timings=found.timings,
    ), found


def _coding_text(input_data: AnswerCoreInput) -> str:
    """The user's message plus any image screen text (a JCL screenshot is pasted code)."""
    if input_data.images is None:
        return input_data.query
    return input_data.images.coding_text(input_data.query)


def _search_text(input_data: AnswerCoreInput, settings: Settings) -> str:
    if input_data.search_query is not None:
        return input_data.search_query
    return derive_retrieval_query(input_data.query, settings)


def _without_excerpts(ledger: ToolLedger, settings: Settings) -> bool:
    """Whether a turn may rest on its reads alone: with the site key on, and always for a round of an
    investigation, whose reads are what the user asked for (ADR-0017 S51)."""
    return settings.tool_research_without_excerpts_enabled or ledger.investigation is not None


def _from_observations(
    input_data: AnswerCoreInput, settings: Settings, hits: list[SearchHit]
) -> bool:
    """Whether this turn is answered from its observations alone (ADR-0017 D1 as proposed
    2026-12-16): `_without_excerpts`, no usable excerpt held, and at least one observation of the
    turn's tool research that brought text of its own (`brought_text`: a z/OS read or GitLab read
    whose own text holds a non-blank character, a listing with a member row, a Splunk search that
    answered, rows or none; what the agent, the bridge or a gateway adds is not the source's
    text). Otherwise a turn with no usable excerpt
    keeps today's outcome: the no-evidence terminal, or the evidence-budget refusal."""
    ledger = input_data.tool_ledger
    return (
        ledger is not None
        and _without_excerpts(ledger, settings)
        and not any(hit.text.strip() for hit in hits)
        and any(observation.brought_text() for observation in ledger.observations)
    )


def _prompted_text(input_data: AnswerCoreInput, prepared: PreparedPrompt) -> bool:
    """Whether the text of a read that brought some still reaches the built prompt: the window
    may cut every read's own text away (`prepared.zos_omitted_each`, one cut for each
    observation that returned text, in the ledger's order, `_build_prepared_prompt`)."""
    ledger = input_data.tool_ledger
    if ledger is None:
        return False
    with_text = [observation for observation in ledger.observations if observation.has_content]
    return any(observation.brought_text(cut)
               for observation, cut in zip(with_text, prepared.zos_omitted_each, strict=False))


def _with_ledger(output: AnswerCoreOutput, input_data: AnswerCoreInput, settings: Settings) -> AnswerCoreOutput:
    """The no-evidence terminal of a turn whose tool research made a source call, where it may rest on
    its reads (`_without_excerpts`): the agent-written ledger an answered turn opens with, in front of the unchanged
    terminal text, so the reads the turn made (not found, denied, empty) are stated. A turn that
    made no source call, and every other turn with the key off, is returned as is."""
    ledger = input_data.tool_ledger
    if ledger is None or not _without_excerpts(ledger, settings) or not ledger.observations:
        return output
    text = ledger.text()
    return output if text is None else replace(output, answer=f"{text}\n\n{output.answer}")


def _empty_output(
    query: str, kind: str, timings: dict[str, int], complexity: str, *, limited: bool = False,
) -> AnswerCoreOutput:
    words_only = bool(timings.get(WORD_SEARCH_ONLY))
    empty_text = empty_hits_answer(query, word_search_only=words_only, limited=limited)
    return AnswerCoreOutput(
        answer=f"{WORD_SEARCH_ONLY_LINE}\n\n{empty_text}" if words_only else empty_text,
        citations=[],
        citations_inferred=False,
        inferred_indices=[],
        script=None,
        script_lang=None,
        verification_state="insufficient_evidence",
        script_review_required=False,
        query_kind=kind,
        hits=[],
        finish_reason="stop",
        usage=TokenUsage(),
        timings=timings,
        llm_ms=0,
        ttft_ms=None,
        complexity=complexity,
        parsed=ParsedAnswer(answer=empty_text),
        evidence=PromptEvidence(),
    )


def _reported_text(input_data: AnswerCoreInput, report: Report, hits: list[SearchHit]) -> str:
    """The report under the lines an ordinary answer opens with, but for the ledger, which stands in
    the log. They follow the log, which the next round finds only where it opens the message."""
    ledger = input_data.tool_ledger
    read = ledger is not None and any(o.has_content for o in ledger.observations)
    notice = _join_notice(None if read else input_data.answer_notice,
                          _search_lines(input_data, hits, report.given))
    return report.text if notice is None else f"{notice}\n\n{report.text}"


def _reported_output(
    input_data: AnswerCoreInput, report: Report, text: str, query: str, kind: str, timings: dict[str, int],
    complexity: str
) -> AnswerCoreOutput:
    """The terminal of a round that ended with a report, shown as `text`: a live answer, unverified as
    every one is, with the manual excerpts its statements name as its only citations."""
    ledger, cites = input_data.tool_ledger, list(dict.fromkeys(hit.cite for hit in report.cited))
    return replace(
        _empty_output(query, kind, timings, complexity), answer=text, citations=cites,
        verification_state="unverified_draft", hits=list(report.cited), usage=report.usage,
        parsed=ParsedAnswer(answer=report.text, citations=cites, verification_state="unverified_draft"),
        observations=ledger.facts() if ledger else None, tool_research=ledger.summary() if ledger else None,
        observations_only=True)


# The fixed line a transport appends after shown answer text when the answer ended on the length
# limit; a blank line before it. A client's copy of it in history is dropped before any prompt.
CUT_OFF_LINE: Final = "[The answer was cut off at the length limit before it finished.]"
CUT_OFF_SUFFIX: Final = f"\n\n{CUT_OFF_LINE}"
# Shown the same way after an answer whose prompt had no room for all of the chat's summary
# (docs/agent.md#chat-auto-compact). Approved wording.
SUMMARY_CUT_LINE: Final = (
    "[The whole summary of the earlier chat did not fit beside this question, so the answer may miss "
    "something said earlier.]"
)
# The line as a client holding the shown text sends it back: its own paragraph, followed by the
# citations list or nothing.
# Each of the two as a whole line of an assistant message a client sends back, with up to the
# two line ends before it: wherever a client placed it, and whatever it trimmed around it.
_CUT_OFF_IN_HISTORY: Final = re.compile(
    rf"(?:\r?\n){{0,2}}^[ \t]*(?:{re.escape(CUT_OFF_LINE)}|{re.escape(SUMMARY_CUT_LINE)})[ \t]*(?=\r?$)",
    re.MULTILINE)
# The lines on a search by words alone, on code that did not change, on identifiers that are not
# in the manuals and on live tools that were away, with the line ends after them: they stand before the answer.
_BEFORE_ANSWER_IN_HISTORY: Final = re.compile(
    rf"^[ \t]*(?:{re.escape(WORD_SEARCH_ONLY_LINE)}|{re.escape(SAME_CODE_LINE)}|{re.escape(NO_MANUALS_LINE)}|{not_filed.LINE_PATTERN}|{NOT_AVAILABLE_PATTERN})"
    r"[ \t]*(?:(?:\r?\n){1,2}|\Z)",
    re.MULTILINE)


# The ledger's line on requests that were not carried out, whatever its reasons: with the line end before it
# below another line, else, where it opens a paragraph, with those after it.
_NOT_MADE: Final = rf"{re.escape(NOT_MADE_START)}[0-9]+\. Reasons: [^\r\n]*"
_NOT_MADE_IN_HISTORY: Final = re.compile(
    rf"(?<=[^\r\n])\r?\n{_NOT_MADE}(?=\r?\n|\Z)|^{_NOT_MADE}(?:(?:\r?\n){{1,2}}|\Z)", re.MULTILINE)

# The ledger's stop line of a loop a cut planning call ended (LLM_LENGTH_RETRY_ENABLED), and the
# line a loop that ends on a planning reply it cannot parse states, which a prompt holds in its place.
_PLAN_LENGTH_STOP: Final = f"The investigation ended early: {STOP_SENTENCES['plan_length']}."
_MALFORMED_STOP: Final = f"The investigation ended early: {STOP_SENTENCES['malformed_reply']}."
_PLAN_LENGTH_IN_HISTORY: Final = re.compile(
    rf"^([ \t]*){re.escape(_PLAN_LENGTH_STOP)}(?=[ \t]*\r?$)", re.MULTILINE)


def client_history(messages: list[ChatMessage]) -> list[ChatMessage]:
    """The messages a chat request sends, as every prompt is built from them. An assistant
    message loses each line that is exactly the agent's cut-off line (CUT_OFF_LINE) or its line on
    a shortened summary (SUMMARY_CUT_LINE), with the line ends before it, and its line on a search by
    words alone (WORD_SEARCH_ONLY_LINE), on code that did not change (SAME_CODE_LINE), on
    identifiers that are not in the manuals (`not_filed.LINE_PATTERN`), on live tools that were away
    (`NOT_AVAILABLE_PATTERN`) or on requests of the model that were
    not carried out (NOT_MADE_START), which say nothing of a later turn, and states the ledger's plan_length stop line as the malformed_reply
    one, so neither text of length recovery reaches a prompt: a prompt holds what it held before
    them. Its excerpt numbers go back to the form the model wrote, without the words and the list
    that code added (`as_written`): the next model may have the option off. An assistant
    message left blank, one that held nothing but the cut-off line, is left out. The section of a
    script check becomes a short note of its findings (`script_findings.in_history`), and an
    investigation's answer keeps its reads and its report without the log. Any other
    message is returned as it is."""
    kept: list[ChatMessage] = []
    for message in messages:
        content = message.content
        if message.role == "assistant":
            if (outside := without_log(content)) != content:
                content = outside
                if not content.strip():
                    continue
            if script_findings.SECTION in content:
                content = script_findings.in_history(content)
            if CUT_OFF_LINE in content or SUMMARY_CUT_LINE in content:
                content = _CUT_OFF_IN_HISTORY.sub("", content)
                if not content.strip():
                    continue
            if any(line in content for line in (
                    WORD_SEARCH_ONLY_LINE, SAME_CODE_LINE, NO_MANUALS_LINE, not_filed.LINE_START, not_filed.LIMITED_START, NOT_AVAILABLE_START)):
                content = _BEFORE_ANSWER_IN_HISTORY.sub("", content)
                if not content.strip():
                    continue
            if NOT_MADE_START in content:
                content = _NOT_MADE_IN_HISTORY.sub("", content)
                if not content.strip():
                    continue
            if _PLAN_LENGTH_STOP in content:
                content = _PLAN_LENGTH_IN_HISTORY.sub(lambda m: m.group(1) + _MALFORMED_STOP, content)
            content = as_written(content)
        if content != message.content:
            message = message.model_copy(update={"content": content})
        kept.append(message)
    return kept


# A length retry starts only while at least this share of the bound the answer runs in is left:
# the tool-research answer reserve on a tool-research turn, else the request's deadline.
LENGTH_RETRY_TIME_SHARE: Final = 0.5
# A length retry ends this long before the turn's deadline, so the turn still has the time to
# answer with the first call's result: the deadline never ends the turn because of the retry.
LENGTH_RETRY_MARGIN_S: Final = 1.0


def _length_retry_effort(
    settings: Settings,
    input_data: AnswerCoreInput,
    effort: ReasoningEffort,
    finish_reason: str | None,
    deadline_left: Callable[[], float | None] | None,
    deadline_s: float | None,
) -> ReasoningEffort | None:
    """The effort a final answer call that ended on `finish_reason` with nothing shown is asked
    once more at, None when it is not: the lowest offered, never the effort already used or an
    effort that is not sent (LLM_EFFORT_TRANSPORT=none: the retry would be the same request),
    and only while the time left is at least LENGTH_RETRY_TIME_SHARE of the answer's bound and
    more than LENGTH_RETRY_MARGIN_S."""
    lowest = settings.lowest_effort()
    if (not settings.llm_length_retry_enabled or finish_reason != "length"
            or lowest == effort or settings.llm_effort_transport == "none"):
        return None
    left = deadline_left() if deadline_left is not None else None
    if left is not None:
        bound = (settings.tool_research_answer_reserve_s if input_data.tool_ledger is not None
                 else deadline_s)
        if left <= LENGTH_RETRY_MARGIN_S or (bound and left < LENGTH_RETRY_TIME_SHARE * bound):
            return None
    return lowest


def _retry_seconds(deadline_left: Callable[[], float | None] | None) -> float | None:
    """The retry's own time: what the turn has left less LENGTH_RETRY_MARGIN_S (None: no
    deadline, the model client's answer_timeout_s bounds it as it bounds the first call)."""
    left = deadline_left() if deadline_left is not None else None
    return None if left is None else max(0.0, left - LENGTH_RETRY_MARGIN_S)


def _cut_off(output: AnswerCoreOutput) -> bool:
    """Whether the transports end the answer with CUT_OFF_LINE: a length finish with answer
    text only (no text, no line)."""
    return output.finish_reason == "length" and bool(output.answer.strip())


def _model_error(exc: BaseException) -> BaseException:
    """What the model call raised, without the wrapper a buffered call puts around it."""
    return exc.original if isinstance(exc, LLMChatError) else exc


def _brings_more(first: _ModelCall, again: _ModelCall, prepared: PreparedPrompt) -> bool:
    """Whether a buffered retry's result is kept: only with answer text, then on any finish but
    length, else when it is not shorter (a tie keeps the retry), so the retry never leaves less
    than the first call did."""
    text = parse_answer(again.text, prepared.evidence).answer.strip()
    if not text:
        return False
    first_text = parse_answer(first.text, prepared.evidence).answer.strip()
    return again.finish_reason != "length" or len(text) >= len(first_text)


async def _shorter_prompt(
    input_data: AnswerCoreInput, deps: AnswerCoreDeps, prepared: PreparedPrompt, exc: BaseException,
    build: Callable[[AnswerCoreInput], Awaitable[PreparedPrompt]],
) -> PreparedPrompt | None:
    """With auto-compact on, the prompt of a turn the endpoint refused (HTTP 400: a count, or the
    bound that stood in for one, was too low for its window), built again from the question and the
    chat's last exchange as the key off sends it; None when that leaves nothing out. The turn is
    then asked once more, and its chat summarised."""
    if not (deps.settings.chat_compact_at_tokens and input_data.is_chat
            and isinstance(exc, httpx2.HTTPStatusError) and exc.response.status_code == 400):
        return None
    messages = input_data.messages or []
    last = next((i for i in range(len(messages) - 2, -1, -1) if messages[i].role == "user"), 0)
    shorter = await build(replace(
        input_data, messages=messages[last:], earlier_chat=None, plain_chat=True))
    if sum(len(m.content) for m in shorter.messages) >= sum(len(m.content) for m in prepared.messages):
        return None
    log.warning("answer prompt refused by the endpoint; asked again without the older chat")
    return replace(shorter, summary_cut=input_data.earlier_chat is not None,
                   turns_omitted=prepared.turns_omitted + (1 if last else 0))


async def execute_answer_core(
    input_data: AnswerCoreInput,
    deps: AnswerCoreDeps,
    parent_span: trace.Span | None = None,
    *,
    deadline_left: Callable[[], float | None] | None = None,
    deadline_s: float | None = None,
) -> AnswerCoreOutput:
    """The buffered answer: the final event of the one producer, its model call made whole. A
    failed model call is LLMChatError."""
    async with aclosing(execute_answer_core_stream(
        input_data, deps, parent_span, deadline_left=deadline_left, deadline_s=deadline_s,
        buffered=True,
    )) as events:
        [output] = [event["output"] async for event in events if event["type"] == "final"]
    return output


async def execute_answer_core_stream(
    input_data: AnswerCoreInput,
    deps: AnswerCoreDeps,
    parent_span: trace.Span | None = None,
    *,
    on_answer: Callable[[], None] | None = None,
    on_supplied: Callable[[tuple[SuppliedExcerpt, ...]], None] | None = None,
    deadline_left: Callable[[], float | None] | None = None,
    deadline_s: float | None = None,
    buffered: bool = False,
) -> AsyncGenerator[CoreEvent]:
    """The one producer of an answer: yields token deltas, then the terminal citation/metadata
    record. `buffered` (`execute_answer_core`) differs only in what follows from its caller seeing
    nothing before the end: the model call is the buffered one, and no text of it counts as shown.

    `on_answer` is called once, where the answer begins: just before the model's stream call,
    after the prompt is built and a read's notice is yielded, or before the fixed text of a
    turn with no excerpts. `on_supplied` gets the manual excerpts of each prompt the model is sent."""
    settings = deps.settings
    input_data = _prepare_chat_input(input_data, settings)
    _base_url, llm_model = assert_reasoning_model(settings)
    root_ctx = trace.set_span_in_context(parent_span) if parent_span is not None else None

    input_data, retrieved = await _retrieve_inputs(input_data, deps, parent_span)
    hits, kind, timings = retrieved.hits, retrieved.kind, retrieved.timings
    if deps.scope == Scope.nothing():
        input_data = replace(input_data, no_manuals=True)

    search_text = _search_text(input_data, settings)
    mode_text = _coding_text(input_data)
    spl = spl_mode_applies(mode_text, settings)
    earlier = (input_data.messages or [])[:-1] if input_data.is_chat else []
    changes_code = not spl and is_code_follow_up(input_data.query, earlier, settings)
    coding = not spl and (changes_code or coding_mode_applies(mode_text, settings))
    complexity = "complex" if (spl or coding) else _query_complexity(deps, search_text)

    if input_data.report is not None:
        if on_answer is not None:
            on_answer()
        text = _reported_text(input_data, input_data.report, hits)
        yield {"type": "token", "delta": text, "ttft_ms": None}
        yield {"type": "final", "output": _reported_output(
            input_data, input_data.report, text, search_text, kind, timings, complexity)}
        return

    observed = _from_observations(input_data, settings, hits)
    if observed:
        # No hit holds text: none is packed or citable, so the answer rests on what was read.
        hits = []
        assert input_data.tool_ledger is not None
        if input_data.tool_ledger.investigation is not None:
            # The prompt has to say so too (the Live Evidence Protocol), also with that site key off.
            settings = settings.model_copy(update={"answer_observation_evidence_enabled": True})
            deps = replace(deps, settings=settings)
    # Empty hits yield only the terminal record (/v1/answer's stream contract).
    if not hits and not observed:
        if on_answer is not None:
            on_answer()
        yield {"type": "final", "output": _with_notice(
            _with_ledger(replace(_empty_output(search_text, kind, timings, complexity, limited=_limited(deps)), asked=input_data),
                         input_data, settings),
            _join_notice(input_data.answer_notice, _join_notice(
                _missing_lines(input_data), _lookup_line(input_data, hits, ()))), None,
        )}
        return

    # Resolved before the prompt build: a completion-usage count sends the generation's body.
    effort = _resolve_reasoning_effort(input_data, settings, complexity)
    temperature = (
        input_data.temperature if input_data.temperature is not None else settings.llm_temperature
    )
    input_data, prompted = _refused(input_data, hits)
    rebuilt = partial(
        _build_prepared_prompt, deps=deps, hits=prompted, complexity=complexity, effort=effort,
        root_ctx=root_ctx, temperature=temperature, coding=coding, spl=spl)
    prepared = await rebuilt(input_data)
    if not observed:
        if prompted:  # else titles stand for the excerpts
            _require_supplied_evidence(prepared, len(hits))
    elif not _prompted_text(input_data, prepared):
        # The window left the model none of the text the reads brought: no answer is asked for.
        if on_answer is not None:
            on_answer()
        yield {"type": "final", "output": _with_notice(
            _with_ledger(replace(_empty_output(search_text, kind, timings, complexity, limited=_limited(deps)), asked=input_data),
                         input_data, settings),
            _join_notice(input_data.answer_notice, _join_notice(
                _missing_lines(input_data), _lookup_line(input_data, [], ()))), None,
        )}
        return

    if not buffered:
        # First text of the stream, so a read's outcome is stated even if generation fails.
        notice, zos_facts = _answer_notice(input_data, prepared, hits)
        if notice is not None:
            yield {"type": "token", "delta": f"{notice}\n\n", "ttft_ms": None}

    t0 = time.monotonic()
    cap = _output_cap(settings, complexity, prepared)
    call = _ModelCall()
    streamed = _excerpt_numbers(settings, prepared, input_data.is_chat)

    if on_supplied is not None:
        on_supplied(prepared.supplied)
    if on_answer is not None:
        on_answer()
    # Closed with the turn: a client that leaves closes the model's stream at once.
    try:
        async with aclosing(_model_call(deps, prepared, effort, temperature, cap, llm_model,
                                        root_ctx, t0, call, buffered=buffered)) as first_events:
            async for event in first_events:
                yield _shown_event(event, streamed)
    except (httpx2.HTTPStatusError, LLMChatError) as exc:
        shorter = None if call.content_parts else await _shorter_prompt(
            input_data, deps, prepared, _model_error(exc), rebuilt)
        if shorter is None:
            raise
        prepared = shorter
        if on_supplied is not None:
            on_supplied(prepared.supplied)
        cap = _output_cap(settings, complexity, prepared)
        call = _ModelCall()
        streamed = _excerpt_numbers(settings, prepared, input_data.is_chat)  # the numbers of this prompt
        async with aclosing(_model_call(deps, prepared, effort, temperature, cap, llm_model,
                                        root_ctx, t0, call, buffered=buffered)) as shorter_events:
            async for event in shorter_events:
                yield _shown_event(event, streamed)
    finish_reason = call.finish_reason
    # Only a call that ended on length before any of its text reached the client is asked again:
    # nothing of a buffered answer has, and blank deltas are no text.
    lower = None if not buffered and call.text.strip() else _length_retry_effort(
        settings, input_data, effort, finish_reason, deadline_left, deadline_s
    )
    retry = lower is not None
    used: ReasoningEffort = effort
    if lower is not None:
        again = _ModelCall()
        seconds = _retry_seconds(deadline_left)
        loop = asyncio.get_running_loop()
        end = None if seconds is None else loop.time() + seconds
        try:
            async with aclosing(_model_call(deps, prepared, lower, temperature, cap, llm_model, root_ctx,
                                            t0, again, buffered=buffered, retry=True)) as retry_events:
                # Its own time, ended before the turn's deadline; the wait is bounded, never
                # the client's handling of an event.
                events = retry_events.__aiter__()
                while True:
                    try:
                        async with asyncio.timeout_at(end):
                            event = await anext(events)
                    except StopAsyncIteration:
                        break
                    yield _shown_event(event, streamed)
        except Exception as exc:  # noqa: BLE001 — any retry failure leaves the first answer
            # A failed or cut-short retry never leaves less than the first call: what it showed
            # ends as a cut answer; with nothing shown the first call's answer stands.
            log.warning("answer length retry failed (%s)", error_type(_model_error(exc)))
            if again.content_parts:
                again.finish_reason = finish_reason
                call, used = again, lower
        else:
            # Text a client was shown is the answer; a buffered retry has to bring more than the first.
            if _brings_more(call, again, prepared) if buffered else again.text.strip():
                call, used = again, lower
    if call.finish_reason is None:
        raise TruncatedStreamError(len(call.content_parts), REASON_MISSING_FINISH)

    if streamed is not None and (rest := streamed.close()):
        yield {"type": "token", "delta": rest, "ttft_ms": None}
    llm_ms = int((time.monotonic() - t0) * 1000)
    timings = script_places.counts_in_prompt(
        hits, {entry.chunk_id for entry in prepared.evidence.entries}, timings)
    output = _finalize_answer(
        call.text,
        prepared,
        hits=hits,
        kind=kind,
        timings=timings,
        complexity=complexity,
        reasoning_effort=used,
        finish_reason=call.finish_reason,
        usage=call.usage,
        llm_ms=llm_ms,
        ttft_ms=call.ttft_ms,
        observations_only=observed,
        numbers=_excerpt_numbers(settings, prepared, input_data.is_chat),
    )
    if retry or _cut_off(output):
        output = replace(output, length_retry=retry, cut_off=_cut_off(output))
    if changes_code and output.finish_reason == "stop" and repeats_previous_code(call.text, earlier):
        output = replace(output, same_code=True)
    if (settings.answer_script_check_enabled and coding and output.script
            and output.finish_reason == "stop" and not output.parsed.abstained
            and (found := await _check_scripts(call.text)) is not None):
        # The scripts stand as the model wrote them; the section comes after the whole text.
        yield {"type": "token", "delta": f"\n\n{found.section}", "ttft_ms": None}
        output = replace(output, answer=f"{output.answer}\n\n{found.section}".lstrip("\n"), script_check=found)
    output = replace(output, asked=input_data, prompt=prepared)
    if buffered:
        # Of the prompt that was answered; a stream has already shown its own.
        notice, zos_facts = _answer_notice(input_data, prepared, hits)
    yield {"type": "final", "output": _with_tools(
        _with_notice(output, notice, zos_facts), input_data, prepared
    )}


async def _check_scripts(content: str) -> script_findings.ScriptFindings | None:
    """The form check of an answer's scripts (docs/agent.md#script-check); None without a script. A
    fault of the check leaves the answer as it is."""
    try:
        return await asyncio.to_thread(script_findings.check_answer, content)
    except Exception as exc:  # noqa: BLE001 — only its type is logged: the text may hold a script
        log.warning("script check failed (%s)", error_type(exc))
        return None


@dataclass
class _ModelCall:
    """What one answer call delivered."""

    content_parts: list[str] = field(default_factory=list)
    # Complete only with an explicit non-empty done finish; None means incomplete.
    finish_reason: str | None = None
    usage: TokenUsage = field(default_factory=TokenUsage)
    ttft_ms: int | None = None

    @property
    def text(self) -> str:
        return "".join(self.content_parts)


async def _model_call(
    deps: AnswerCoreDeps,
    prepared: PreparedPrompt,
    effort: ReasoningEffort,
    temperature: float,
    cap: int | None,
    llm_model: str,
    root_ctx: Context | None,
    t0: float,
    call: _ModelCall,
    *,
    buffered: bool,
    retry: bool = False,
) -> AsyncGenerator[CoreEvent]:
    """One answer call inside its `llm.chat` span: records its text, finish and usage in `call`.
    A streamed one yields its token events, and its retry's first-token time counts from `t0`, the
    first call's start. A buffered one yields nothing, keeps the first-token time its client
    reported, if any, and fails as LLMChatError."""
    stream_gen = None if buffered else turn_record.named_stream("answer", deps.llm.stream)(
        prepared.messages, effort, temperature, cap
    )
    attributes: dict[str, Any] = {"llm.model": llm_model, "llm.reasoning_effort": effort}
    if retry:
        attributes["llm.length_retry"] = True
    content_parts = call.content_parts
    with start_as_current_span(
        tracer,
        "llm.chat",
        kind=SpanKind.CLIENT,
        context=root_ctx,
        attributes=attributes,
    ) as llm_span:
        try:
            if stream_gen is None:
                result = await turn_record.named("answer", deps.llm.chat)(
                    prepared.messages, reasoning_effort=effort, temperature=temperature, max_tokens=cap)
                content_parts.append(result.content)
                call.finish_reason, call.usage, call.ttft_ms = result.finish_reason, result.usage, result.ttft_ms
            else:
                async for item in stream_gen:
                    # Runtime boundary: a second terminal must not erase a finish or add late text.
                    if (call.finish_reason is not None or not isinstance(item, (ModelToken, ModelDone))
                            or (item.ttft_ms is not None and type(item.ttft_ms) is not int)):
                        raise TruncatedStreamError(len(content_parts), REASON_MALFORMED_FRAME)
                    if isinstance(item, ModelToken):
                        if not isinstance(item.delta, str):
                            raise TruncatedStreamError(len(content_parts), REASON_MALFORMED_FRAME)
                        if item.delta:
                            if call.ttft_ms is None:
                                call.ttft_ms = ((None if retry else item.ttft_ms)
                                                or int((time.monotonic() - t0) * 1000))
                            content_parts.append(item.delta)
                            yield {"type": "token", "delta": item.delta, "ttft_ms": call.ttft_ms}
                    else:
                        if (not isinstance(item.finish_reason, str) or not item.finish_reason
                                or not isinstance(item.usage, TokenUsage)):
                            raise TruncatedStreamError(len(content_parts), REASON_MALFORMED_FRAME)
                        call.finish_reason = item.finish_reason
                        call.usage = item.usage
                        if call.ttft_ms is None and item.ttft_ms is not None and not retry:
                            call.ttft_ms = item.ttft_ms

            if call.finish_reason is None:
                # No valid done item arrived: never finalize tokens as "stop".
                raise TruncatedStreamError(len(content_parts), REASON_MISSING_FINISH)

            llm_span.set_attributes(
                {
                    "llm.ttft_ms": call.ttft_ms if call.ttft_ms is not None else 0,
                    "llm.finish_reason": call.finish_reason,
                    "llm.prompt_tokens": call.usage.prompt_tokens,
                    "llm.completion_tokens": call.usage.completion_tokens,
                    "llm.reasoning_tokens": call.usage.reasoning_tokens,
                    "llm.total_tokens": call.usage.total_tokens,
                }
            )
        except Exception as exc:
            llm_span.add_event("exception", {"exception.type": error_type(exc)})
            llm_span.set_status(Status(StatusCode.ERROR, error_type(exc)))
            if buffered:
                raise LLMChatError(exc) from exc
            raise
        finally:
            if stream_gen is not None:
                await stream_gen.aclose()
