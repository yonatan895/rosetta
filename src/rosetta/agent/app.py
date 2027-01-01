"""Agent API (v1): /healthz, /v1/search, /v1/answer. In-cluster only.

/v1/search never calls an LLM. Errors are a stable {"code", "message"}; logs never carry query text.
SSE (?stream=true): `token` deltas, then exactly one terminal `final`; a mid-stream failure sends
`error` and no `final`, so a stream ending without `final` is a failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import email.message
import json
import logging
import math
import os
import time
import uuid
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Annotated, Any, Literal, cast

import anyio
import httpx2
from fastapi import FastAPI, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializeAsAny,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from starlette.routing import BaseRoute

from rosetta import levels, limits
from rosetta.agent import (
    caller_key,
    chat_compact,
    goal_orders,
    job_orders,
    live_reads,
    my_tasks,
    program_orders,
    site_drafts,
    state_of_play,
    turn_record,
    where_used,
)
from rosetta.agent.admission import (
    AdmissionController,
    AdmissionRejected,
    AdmissionTicket,
    BodyBudget,
    BodyLease,
)
from rosetta.agent.answer import (
    REASON_MISSING_FINISH,
    HttpxLLMClient,
    PromptBudgetExceeded,
    SuppliedExcerpt,
    TruncatedStreamError,
    assert_reasoning_model,
    build_chat_messages,
    build_messages,
    classify_query_complexity,
    is_model_timeout,
    truncation_alert_detail,
)
from rosetta.agent.answer_core import (
    CUT_OFF_SUFFIX,
    SUMMARY_CUT_LINE,
    AnswerCoreDeps,
    AnswerCoreInput,
    AnswerCoreOutput,
    LLMChatError,
    client_history,
    execute_answer_core,
    execute_answer_core_stream,
    local_search_queries,
    plan_search,
    retrieve_for_answer,
)
from rosetta.agent.answer_tools import (
    PLAN_OBSERVATION_CHARS,
    SOURCE_TOOLS,
    InFlight,
    carries_source_observation,
    read_bound,
    run_tool_research,
    systems_said,
    time_before_reserve,
    without_excerpts,
)
from rosetta.agent.chat_turn import (
    InvalidChatTurn,
    PreparedChatTurn,
    RequestTooLarge,
    chat_body_chars,
    is_unsearchable_query,
    prepare_chat_turn,
    too_large_message,
)
from rosetta.agent.code_follow_up import SAME_CODE_LINE
from rosetta.agent.codes_read import codes_read
from rosetta.agent.core_ports import IdentifierLookup, ModelDone, RetrievalResult
from rosetta.agent.currency import currency_lines, currency_text
from rosetta.agent.earlier_reads import dated_lines, earlier_reads, goes_on, zos_targets
from rosetta.agent.elsewhere import logon_refused, missed
from rosetta.agent.evidence import (
    PUBLIC_FAILURES,
    SOURCES_LIMIT_MAX,
    SOURCES_PUBLIC_FAILURES,
    EvidenceAccess,
    EvidenceFailure,
    EvidenceService,
    SharedCorpusAccess,
    TrustedCaller,
)
from rosetta.agent.excerpt_numbers import numbers_text
from rosetta.agent.gitlab_gateway import GitLabGateway
from rosetta.agent.identifier_lookups import begun_by, look_up_codes
from rosetta.agent.images import (
    IMAGE_ONLY_QUESTION,
    IMAGE_READ_FAILED_MESSAGE,
    UNSUPPORTED_IMAGE_CODE,
    TurnImage,
    TurnImages,
    UnsupportedImage,
    read_images,
    span_attributes,
    split_chat_images,
)
from rosetta.agent.investigate import Start, run_investigation, start_of
from rosetta.agent.live_question import asks
from rosetta.agent.live_state import (
    ZOS_HISTORY_NOTICE,
    ZOS_OBSERVATION_MARKER,
    ZosCompiled,
    ZosObservation,
    ZosProgramMap,
    audit_call,
    cut_short_read,
    docs_question_target,
    entry_tag,
    observe_docs_question,
)
from rosetta.agent.manual_access import UNPROVEN, Access, RightsUnproven
from rosetta.agent.metrics import (
    endpoint_for_path,
    record_admission,
    record_admission_rejected,
    record_feedback_record,
    record_request,
    set_settings_digests,
    setup_metrics,
)
from rosetta.agent.not_filed import NOT_FILED_COUNTS
from rosetta.agent.prompt_frames import observation_markers
from rosetta.agent.read_list import ReadList
from rosetta.agent.reading_age import Readings, chat_readings
from rosetta.agent.replay_part import ChatOrigin, chat_origin, replay_part, shown_answer
from rosetta.agent.request_text import BoundedRequestText
from rosetta.agent.resources import AgentResources
from rosetta.agent.script_places import SCRIPT_COUNTS
from rosetta.agent.served_models import (
    ModelDiscovery,
    ServedModel,
    configured_levels,
    configured_menu,
    other_model_settings,
    require_answer_window,
)
from rosetta.agent.serving import ServingGate, ServingGeneration
from rosetta.agent.site_calls import SiteTools
from rosetta.agent.site_runner import RunnerError, SiteRunner
from rosetta.agent.site_tool import SiteToolObservation
from rosetta.agent.source_result import MadeFor, SourceRead, utc_now
from rosetta.agent.splunk_gateway import SplunkGateway
from rosetta.agent.splunk_tool import (
    SplunkOffer,
)
from rosetta.agent.sse import (
    KEEPALIVE_FRAME,
    KEEPALIVE_INTERVAL_S,
    MODEL_TIMEOUT_CODE,
    MODEL_TIMEOUT_MESSAGE,
    SSE_ERROR_CODE,
    SSE_ERROR_MESSAGE,
    empty_final_payload,
    error_payload,
    format_openai_chunk,
    format_openai_done,
    format_openai_error,
    format_openai_progress,
    format_sse_event,
    output_final_payload,
)
from rosetta.agent.tokenizer import build_tokenizer, check_count_source
from rosetta.agent.tool_groups import (
    LIVE_SOURCES,
    NOT_PERMITTED_NOTICE,
    may_use_site_tools,
    refusal,
)
from rosetta.agent.tools import Observation
from rosetta.agent.user_groups import GroupStatements, UserGroups
from rosetta.agent.user_message import derive_retrieval_query
from rosetta.agent.where_used import WhereUsedRequest, WhereUsedResponse
from rosetta.agent.word_fallback import (
    UNAVAILABLE_STATUS,
    WordSearchFallback,
    is_unavailable,
    question_timeout,
)
from rosetta.agent.zowe_mcp import (
    JOB_REPLY_S,
    SystemsZoweMCP,
    ZoweMCPError,
    build_zowe_mcp,
    probe_zowe_mcp,
)
from rosetta.answer_settings import answer_settings_away_from_default, answer_settings_digest
from rosetta.config import (
    QDRANT_CLIENT_KEEPALIVE_EXPIRY_S,
    ReasoningDepth,
    ReasoningEffort,
    Settings,
    bearer_auth_headers,
    load_settings,
)
from rosetta.feedback.client import FeedbackClient
from rosetta.feedback.rating import UiFeedbackRequest, rating_response
from rosetta.feedback.store import RECORD_CLASS_KEY, AnswerRecord
from rosetta.feedback.store import Endpoint as FeedbackEndpoint
from rosetta.ingest.bounds import EmbedInputTooLarge, require_embed_inputs_within
from rosetta.ingest.embed import build_embedder
from rosetta.ingest.representation import require_attested_revision
from rosetta.ingest.rules_version import extraction_rules_version
from rosetta.levels import Level
from rosetta.logs import configure_logging, error_type, json_log
from rosetta.ports import (
    RERANK_FAILED,
    WORD_SEARCH_ONLY,
    ChatMessage,
    Embedder,
    LLMClient,
    ModelCredential,
    Reranker,
    Tokenizer,
    TokenUsage,
    ZoweMCP,
    maybe_await,
)
from rosetta.program_reader.chart import Chart
from rosetta.program_reader.complete import ARGUMENT as COMPLETE
from rosetta.program_reader.complete import Complete, within
from rosetta.qdrant_clients import new_async_qdrant_client
from rosetta.retrieve.index_door import ACCESS_LABEL, IndexDoor, Scope
from rosetta.retrieve.name_sweep import scope_filter as sweep_scope
from rosetta.retrieve.name_sweep import sweep as name_sweep
from rosetta.retrieve.query import SearchHit, embedded_texts
from rosetta.retrieve.query import async_search as retrieve_search
from rosetta.retrieve.rerank import build_reranker, probe_reranker
from rosetta.tool_names import JAVA_TOOL, MAP_TOOL, PROGRAM_TOOL
from rosetta.tracing import (
    bind_module_tracer,
    parent_context,
    setup_tracing,
    shutdown_tracing,
    start_as_current_span,
    start_span,
    use_span,
)
from rosetta.zos_names import bare, logged_system, on_system, split_system
from rosetta.zos_systems import TurnSystems, from_summary, named_last, read_question
from rosetta.zos_systems import choose as choose_systems

log = logging.getLogger("agent")

settings: Settings
http: httpx2.AsyncClient
http_sync: httpx2.Client
door: IndexDoor
embedder: Embedder
# The embedder above with WORD_SEARCH_FALLBACK_ENABLED, for the readiness ping; else None.
word_fallback: WordSearchFallback | None = None
llm: LLMClient
tokenizer: Tokenizer
reranker: Reranker | None = None
# Last rerank readiness (monotonic ts, up); reset per lifespan so verdicts never leak.
rerank_health: tuple[float, bool] | None = None
zowe_mcp: ZoweMCP | None = None
# The tool-research catalogue (ADR-0017 D3); empty refuses the mode. It, the offers and the schemas change together
# (`_offer_tools`) when a source that was late gives its list; a turn takes them once, in its `_ToolEntry`.
tool_catalogue: tuple[str, ...] = ()
# The Splunk tool (ADR-0017 D3, D4): the agent's client of the Splunk gateway and the
# templates the gateway lists for it; None and empty while the tool is not listed.
splunk_gateway: SplunkGateway | None = None
splunk_offers: tuple[SplunkOffer, ...] = ()
# The GitLab tools (ADR-0017 D3, D4): the agent's client of the GitLab gateway and the input
# schemas the gateway lists for it; None while no GitLab tool is listed.
gitlab_gateway: GitLabGateway | None = None
gitlab_schemas: Mapping[str, Mapping[str, Any]] | None = None
# What `/healthz` says of the live tools; None while the mode is off.
live_facts: dict[str, Any] | None = None
# The further reads of the loop's steps in flight (every read of a step after its first), per
# source, shared by every tool-research turn of this process
# (ADR-0017, the proposed amendment of 2026-12-17): made in lifespan, used only above one read
# per step.
tool_reads_in_flight: InFlight | None = None
# The tools that the site made itself (ADR-0036); None without the key.
site_runner: SiteRunner | None = None
draft_quota = site_drafts.Quota()
# Checks the docs Pipe's statement of a user's groups (agent/user_groups.py); made in lifespan with
# its key. Without one no request has groups.
group_statements: GroupStatements = GroupStatements(None)
# The same for the worker of goals, which states the groups of a goal's user with the token that both hold, for its search alone.
goal_statements: GroupStatements = GroupStatements(None)
# Which passages a user may read (agent/manual_access.py); None: every user may read every document.
manual_access: Access | None = None
# Digest of the answer-shaping Settings, fixed in lifespan with them (rosetta.answer_settings).
settings_digest: str | None = None
# The served models after the first, by id, fixed in lifespan (agent/served_models.py). The first
# is the process's own: `settings`, `llm`, `tokenizer` and the values beside them, and is what a
# request that names no model gets. Request code asks `_settings_of` with the model `_choose_model` gave.
other_models: Mapping[str, ServedModel] = {}
# What low, medium and high mean here, fixed in lifespan from LLM_LEVELS.
answer_levels: Mapping[str, Level] = levels.DEFAULTS
# The models a user chooses in the chat, each with its levels, fixed in lifespan from LLM_MENU; empty without a menu.
answer_menu: levels.Menu = {}
# What the endpoint's model list says of each model; None while one model is served.
model_discovery: ModelDiscovery | None = None
# Built in lifespan only when FEEDBACK_ENABLED; None means no record on any path.
feedback: FeedbackClient | None = None
# Built in lifespan from Settings unless a test injected one first.
serving_gate: ServingGate | None = None
# Rebuilt in lifespan; the import-time instance is unlimited.
admission: AdmissionController = AdmissionController()
# The first model's own share of those slots; every other model holds its own.
model_admission: AdmissionController = AdmissionController()
body_budget: BodyBudget = BodyBudget()
# Exact-evidence entitlement: shared-corpus mode; per-source entitlement would replace it.
evidence_access: EvidenceAccess = SharedCorpusAccess()
# No-op proxy tracer until lifespan installs a provider.
tracer: trace.Tracer = trace.get_tracer("rosetta.agent")
bind_module_tracer(__name__, "tracer", "rosetta.agent")


def _span_error(span: trace.Span, exc: BaseException) -> None:
    """Record the failure type on the active span; never record_exception, whose
    message/stack text can carry query text, URLs or paths."""
    span.add_event("exception", {"exception.type": error_type(exc)})
    span.set_status(Status(StatusCode.ERROR, error_type(exc)))


@dataclass(slots=True)
class _Recorded:
    """What has been written down of one request, for the handlers that see the request alone:
    its one RED outcome, and whether its failure is logged."""

    red: bool = False
    outcome: str | None = None
    verification_state: str | None = None
    failure_logged: bool = False


def _recorded(request: Request) -> _Recorded:
    try:
        held: _Recorded = request.state.recorded
    except AttributeError:
        held = request.state.recorded = _Recorded()
    return held


# What a /v1/chat* turn states of its chat (docs/agent.md#temporary-chats): only an ordinary one's
# turn may be recorded.
ChatMark = Literal["ordinary", "temporary", "unstated"]


@dataclass(frozen=True, slots=True, kw_only=True)
class _ToolEntry:
    """What the live-tool gates let a chat turn do (`require_tool_research`)."""

    # The caller's audit tag, held only when the gate of this turn admitted the caller: the
    # ordinary z/OS read's, or the mode's for a turn that runs its stage.
    tag: str | None = field(repr=False)
    # The turn runs the tool-research stage, with these tools: the model's, less those of a source
    # the user may not use.
    research: bool
    catalogue: tuple[str, ...]
    # The mode was asked for, the model has live tools in it and the user may use none of them.
    live_refused: bool
    # The stage runs beside candidate selection, not in its place: nobody asked for a live read.
    keeps_selection: bool = False
    # The message asks for a round of an investigation, which its user could start at `high` alone.
    investigation_needs_high: bool = False
    # The message may ask for live state, and these sources, which its user may use, have given no list of tools yet.
    live_missing: tuple[str, ...] = ()
    # What the tools are called with, of the same moment as the catalogue: a list that comes later is for later turns.
    clients: live_reads.LiveClients = field(default_factory=live_reads.LiveClients, repr=False)


_NO_TOOLS = _ToolEntry(tag=None, research=False, catalogue=(), live_refused=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class TurnFacts:
    """What is decided about a turn before it is answered (docs/agent.md#turn-facts): made once,
    after its route's model, mode, key and serving-gate checks, and handed on as an argument. A field has no default,
    so a turn whose check has not run cannot be made. What a turn does afterwards is not here
    (`_RequestSpan`)."""

    # The model when it is not the first one (_choose_model).
    model: ServedModel | None = field(repr=False)
    # The proven groups of the user (_user_groups); none on a route that proves nobody's.
    groups: frozenset[str] = field(repr=False)
    # Whose model key the turn's calls carry, never the key; None: the agent's own.
    key_class: caller_key.Source | None
    # The build id of the corpus the turn is answered from (serving_settings).
    build: str | None
    # The user's own text, for the feedback record alone.
    question: str = field(repr=False)
    # What the caller stated of the chat (_chat_mark); None on /v1/answer, which has no chat.
    chat: ChatMark | None
    # The digests of the chat as sent (agent/replay_part.py), for the feedback record alone; None without
    # a chat and with FEEDBACK_REPLAY_ENABLED off.
    origin: ChatOrigin | None = field(repr=False)
    # The source whose observation the chat carries from an earlier turn (_observed_before).
    observed_before: Literal["zos", "other"] | None
    tools: _ToolEntry
    # The answer level the turn was asked at (docs/agent.md#answer-levels), None for a request that
    # names its effort and modes itself; and whether research mode's stage runs.
    level: Level | None
    research_mode: bool


class _RequestSpan:
    """Own a request root until completion or transfer to its response body."""

    def __init__(self, request, span, endpoint, started):
        self.request = request
        self.span = span
        self.endpoint = endpoint
        self.started = started
        self.streaming = False
        self.ended = False
        self.query_class = "unknown"
        self.hits = None
        # Admission slot and total deadline, set by _admit.
        self.ticket: AdmissionTicket | None = None
        # The slot of the model's own limit, held beside it (_choose_model).
        self.model_ticket: AdmissionTicket | None = None
        self.deadline_s: float | None = None
        self.deadline_scope: asyncio.Timeout | None = None
        self.deadline_terminal = False
        self.terminal_delivery_until: float | None = None
        # Keepalive window of a stream-first chat turn: it closes at the first answer token, the
        # final or error frames, or a producer deadline.
        self.answer_started = False
        self.stream_terminal = False
        # A stream-first chat turn whose response has started and whose answer has not begun
        # (`answer_begins`): until it has, a client that leaves is recorded as one that left
        # before the headers.
        self.before_answer = False
        # How the request ended, for the turn record when no RED outcome names it (an error
        # handler records after the span has ended).
        self.outcome: str | None = None
        # What the turn did, for its response fields and record: a live source was read, the
        # sources its user was refused (logged once each), the optional stages' counts.
        self.live_read = False
        # For the feedback store alone (ADR-0005): the turn once it is formed and the endpoint its
        # record names, whether it came to an answer, and its live reads.
        self.facts: TurnFacts | None = None
        self.record_endpoint: FeedbackEndpoint = "answer"
        self.answered = False
        # The manual excerpts the model holds while its answer is not finished: a failed chat
        # stream's error frame carries them (docs/agent.md#passages-of-a-failed-answer).
        self.supplied: tuple[SuppliedExcerpt, ...] = ()
        self.reads = ReadList()
        self.sources_refused: tuple[str, ...] = ()
        self.research_searches: int | None = None
        self.earlier_readings: Readings | None = None
        # The z/OS systems the turn may read, at a site with several (_turn_systems).
        self.zos_systems: TurnSystems | None = None
        # Those on which its user may run jobs, as they name them, each with its name in the systems file.
        self.job_systems: Mapping[str, str] = {}
        # The user's messages of the chat, and what stands for those no longer in it (ChatRequest.said_before).
        self.said_before: tuple[str | None, ...] = ()
        self.said: tuple[str, ...] = ()
        self.stage_counts: dict[str, object] = {}
        # What stands under the answer for its reader alone (docs/agent.md#complete-text): no prompt, log, trace or record takes it.
        self.complete_texts: list[Complete] = []
        self.call_charts: list[Chart] = []  # likewise (docs/agent.md#call-charts)

    def took_complete(self, read: Observation, asked: str = "") -> Observation:
        """The read without its chart, and without its complete text, which is kept for the response fields, each part of a title once. `asked`: the place it was asked for from."""
        system = split_system(read.target)[0] if isinstance(read, ZosObservation) else ""
        if isinstance(read, ZosProgramMap) and read.chart is not None:
            chart = replace(read.chart, title=f"{system}: {read.chart.title}") if system else read.chart
            self.call_charts += [chart] if chart not in self.call_charts else []
            return replace(read, chart=None)
        if not isinstance(read, ZosCompiled) or read.complete is None:
            return read
        complete = replace(read.complete, title=f"{system}: {read.complete.title}") if system else read.complete
        there = next((one for one in self.complete_texts if (one.title, one.part) == (complete.title, complete.part)), None)
        if there is None or not there.text:  # what came to nothing gives way to what the same request brings later
            self.complete_texts = [one for one in self.complete_texts if one is not there]
            self.complete_texts.append(there := within(self.complete_texts, complete, asked))
        return read.shown_below(there)

    def remaining(self) -> float | None:
        """Seconds left of the total request deadline (None = no deadline;
        may be <= 0 when it has already passed)."""
        if self.deadline_s is None:
            return None
        return self.deadline_s - (time.monotonic() - self.started)

    def rebound(self, deadline_s: float) -> None:
        """Replace the total deadline with an operation's own, still counted from handler
        entry: the handler's pending timeout moves with it, and every later wait reads it."""
        self.deadline_s = deadline_s
        if self.deadline_scope is not None:
            left = deadline_s - (time.monotonic() - self.started)
            self.deadline_scope.reschedule(asyncio.get_running_loop().time() + left)

    def deadline_failed(self):
        self.deadline_terminal = True
        if self.terminal_delivery_until is None:
            self.terminal_delivery_until = time.monotonic() + 1.0

    def end(self):
        if not self.ended:
            self.ended = True
            # Exactly-once slot release on every terminal path.
            model_ticket, self.model_ticket = self.model_ticket, None
            try:
                if model_ticket is not None:
                    model_ticket.release()
                self.release_slot()
            finally:
                if self.endpoint in ("answer", "chat"):
                    recorded = _recorded(self.request)
                    turn_record.finish(
                        getattr(self.request.state, "turn_record", None), self.span,
                        outcome=recorded.outcome or self.outcome or "unknown",
                        verification_state=recorded.verification_state,
                    )
                    _record_failed_turn(self, recorded.outcome or self.outcome)
                self.span.end()

    def release_slot(self) -> None:
        ticket, self.ticket = self.ticket, None
        if ticket is not None:
            held = ticket.held
            ticket.release()
            if held:
                record_admission(self.endpoint, delta=-1)

    def supplies(self, supplied: tuple[SuppliedExcerpt, ...]) -> None:
        self.supplied = supplied

    def answer_begins(self) -> None:
        """The answer core is about to call the model (or to send the fixed text of a turn
        with no excerpts): a client that leaves from here on leaves an answer."""
        self.before_answer = False

    def abort(self):
        if _recorded(self.request).red:
            return
        request_id = getattr(self.request.state, "request_id", "unknown")
        if self.streaming and not self.before_answer:
            _record_stream_abort(
                self.request,
                request_id,
                self.endpoint,
                self.started,
                self.query_class,
                self.hits,
                self.span,
            )
        else:
            self.span.set_attribute("rag.request_aborted", True)
            log.warning(json_log(request_id, self.endpoint, outcome="client_disconnect"))
            _record_endpoint(self.request, self.endpoint, "client_disconnect", self.started)

    def stream(self, source, *, query_class="unknown", hits=None, keepalive=False, **kwargs):
        """The SSE response. `keepalive` (a stream-first chat turn) adds the keepalive; without it
        (the /v1/answer stream) the response carries only its source's frames."""
        response = _RequestStreamingResponse(_SpanStream(source, self), **kwargs)
        self.query_class = query_class
        self.hits = hits
        self.streaming = True
        response.keepalive = keepalive
        return response


class _SpanStream:
    """Own the source until response completion, cancellation or close."""

    def __init__(self, source, owner):
        self.source = source
        self.owner = owner
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.closed:
            raise StopAsyncIteration
        with use_span(self.owner.span, end_on_exit=False):
            try:
                return await self.source.__anext__()
            except StopAsyncIteration:
                # The response owns its closing body send; its finally closes source/span/ticket
                # after delivery, timeout or cancellation.
                raise
            except BaseException:
                await self.aclose()
                raise

    async def aclose(self):
        if self.closed:
            return
        self.closed = True
        with use_span(self.owner.span, end_on_exit=False):
            with anyio.move_on_after(1.0, shield=True):
                try:
                    await self.source.aclose()
                finally:
                    try:
                        self.owner.abort()
                    finally:
                        self.owner.end()


class _KeepaliveSend:
    """A stream-first chat turn's ASGI send, serialized with an idle ticker: after
    KEEPALIVE_INTERVAL_S without a body send it sends one KEEPALIVE_FRAME, from the headers until
    the first answer token, the terminal frames, a producer deadline or the closing body. Comments go through the
    same bounded send, so they never extend the deadline, and never add an event or content."""

    _BODY = KEEPALIVE_FRAME.encode()

    def __init__(self, send, owner: _RequestSpan) -> None:
        self._send = send
        self._owner = owner
        self._lock = asyncio.Lock()
        self._last: float | None = None  # loop time of the last completed send
        self._closed = False

    def _done(self) -> bool:
        owner = self._owner
        return (self._closed or owner.answer_started or owner.stream_terminal
                or owner.deadline_terminal)

    async def send(self, message) -> None:
        async with self._lock:
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                self._closed = True
            await self._send(message)
            self._last = asyncio.get_running_loop().time()

    async def tick(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._done():
            last = self._last
            due = KEEPALIVE_INTERVAL_S if last is None else last + KEEPALIVE_INTERVAL_S - loop.time()
            if due > 0:
                await asyncio.sleep(due)
                continue
            async with self._lock:
                last = self._last
                if self._done() or last is None or loop.time() - last < KEEPALIVE_INTERVAL_S:
                    continue
                try:
                    await self._send(
                        {"type": "http.response.body", "body": self._BODY, "more_body": True}
                    )
                except Exception as exc:  # noqa: BLE001 — a comment carries no data
                    # The main path meets the same transport fault or deadline on its next send.
                    log.info(json_log(
                        getattr(self._owner.request.state, "request_id", "unknown"),
                        "stream_keepalive_stopped", error=error_type(exc),
                    ))
                    return
                self._last = loop.time()


def _being_cancelled() -> bool:
    """True when the running task has a cancellation requested that it has not yet met."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


async def _stop_ticker(ticker: asyncio.Task) -> None:
    """Cancel the keepalive ticker and wait (bounded, shielded) until it has ended."""
    ticker.cancel()
    with anyio.move_on_after(1.0, shield=True):
        await asyncio.wait({ticker})


def _retrieve_exception(work: asyncio.Task) -> None:
    if not work.cancelled():
        work.exception()


async def _stop_work(work: asyncio.Task) -> None:
    """Cancel a turn's work before the answer, once, and wait (bounded, shielded) for it to
    end: a cancelled leg starts no further step. Work that takes longer than the wait to unwind
    is left to end on its own, after the request: its exception is retrieved whenever it ends,
    so asyncio never logs it, and a retrieval failure it meets by then is not recorded
    (`_retrieval_failed`)."""
    if work.done():
        return _retrieve_exception(work)
    if work.cancelling():
        return None  # stopped before, and waited for once
    work.cancel()
    work.add_done_callback(_retrieve_exception)
    with anyio.move_on_after(1.0, shield=True):
        await asyncio.wait({work})
    return None


class _RequestStreamingResponse(StreamingResponse):
    # Set by _RequestSpan.stream for a stream-first chat turn only.
    keepalive = False

    async def stream_response(self, send):
        owner = self.body_iterator.owner

        async def bounded_send(message):
            budget = owner.remaining()
            if budget is None:
                return await send(message)
            # A producer deadline may already have made a terminal error: give it a bounded
            # delivery chance, so a stalled receiver cannot hold admission beyond it.
            if owner.deadline_terminal:
                assert owner.terminal_delivery_until is not None
                budget = owner.terminal_delivery_until - time.monotonic()
            try:
                async with asyncio.timeout(budget) as timeout:
                    await send(message)
            except TimeoutError as exc:
                if timeout.expired():
                    raise RequestDeadlineExceeded from exc
                raise

        sender, ticker = bounded_send, None
        if self.keepalive:
            channel = _KeepaliveSend(bounded_send, owner)
            sender, ticker = channel.send, asyncio.create_task(channel.tick())
        try:
            try:
                await super().stream_response(sender)
            finally:
                if ticker is not None:
                    await _stop_ticker(ticker)
        except RequestDeadlineExceeded as exc:
            if not _recorded(owner.request).red:
                with use_span(owner.span, end_on_exit=False):
                    _record_stream_failure(
                        owner, owner.endpoint, "stream_delivery", owner.query_class,
                        owner.hits or 0, exc,
                    )
        finally:
            await self.body_iterator.aclose()

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.body_iterator.aclose()


@contextlib.contextmanager
def _request_span(request, span, endpoint, started):
    owner = _RequestSpan(request, span, endpoint, started)
    with use_span(span, end_on_exit=False):
        try:
            yield owner
        except asyncio.CancelledError, GeneratorExit:
            owner.outcome = "client_disconnect"
            owner.abort()
            raise
        except AppError as exc:
            owner.outcome = exc.code
            if not _recorded(request).red:
                if exc.status >= 500:
                    _span_error(span, exc)
                log.warning(
                    json_log(
                        request.state.request_id, endpoint, error=error_type(exc), code=exc.code
                    )
                )
            raise
        except Exception as exc:
            owner.outcome = "unhandled"
            if not _recorded(request).red:
                _span_error(span, exc)
                event = json_log(request.state.request_id, "unhandled", error=error_type(exc))
                log.exception(event)
                _recorded(request).failure_logged = True
            raise
        finally:
            if not owner.streaming:
                owner.end()

class AppError(Exception):
    """Operator-facing API error: stable code + message, no internals."""

    def __init__(
        self, status: int, code: str, message: str, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers


def _require_query_length(request_id: str, query: str) -> None:
    """Refuse overlong, blank or control-character /v1/search queries before embed or
    retrieval, with the body-validation code; the query is never normalised or logged."""
    if is_unsearchable_query(query):
        log.warning(json_log(request_id, "query_unsearchable", chars=len(query)))
        raise AppError(422, "invalid_request", "request body failed validation")
    if len(query) > settings.query_max_chars:
        log.warning(json_log(request_id, "query_too_long", chars=len(query)))
        raise AppError(422, "invalid_request", "request body failed validation")
    _require_embed_input(request_id, query)


def _require_message(
    request_id: str, message: str, splunk_context: str | None, *extra: str | None
) -> None:
    """Admit an answer-path message: blank/control text is refused as on search; length only by
    the request-size guard (splunk_context counted up to its prompt cap). Logs counts, not text."""
    if is_unsearchable_query(message):
        log.warning(json_log(request_id, "query_unsearchable", chars=len(message)))
        raise AppError(422, "invalid_request", "request body failed validation")
    limit = settings.chat_max_body_chars
    context = min(len(splunk_context or ""), settings.splunk_context_max_chars)
    size = len(message) + context + sum(len(v) for v in extra if v)
    if size > limit:
        log.warning(json_log(request_id, "request_too_large", chars=size, limit=limit))
        raise AppError(422, "invalid_request", too_large_message(limit))
    _retrieval_query(request_id, message)


def _retrieval_query(request_id: str, message: str) -> None:
    """Embed-bound check on the retrieval query this message derives."""
    query = derive_retrieval_query(message, settings)
    if query != message:
        log.info(
            json_log(request_id, "long_message", chars=len(message), retrieval_chars=len(query))
        )
    _require_embed_input(request_id, query)


def _require_embed_input(request_id: str, query: str) -> None:
    """Refuse a query over the embed-input bound (prefix + query; 0 = unbounded) with the fixed 422
    before any model call; the embedder re-checks each effective text it sends."""
    limit = settings.embed_max_input_chars
    if limit <= 0:
        return
    size = len(settings.dense_query_prefix) + len(query)
    if size > limit:
        log.warning(
            json_log(request_id, "embed_input_too_large", chars=size, limit=limit)
        )
        raise AppError(422, "invalid_request", "request body failed validation")


def prepare_chat_request(
    request_id: str, messages: list[ChatMessage], splunk_context: str | None,
    model_settings: Settings,
) -> PreparedChatTurn:
    """Map the common chat-input validation to the API error contract."""
    try:
        turn = prepare_chat_turn(messages, model_settings, splunk_context)
    except RequestTooLarge as exc:
        log.warning(json_log(request_id, "request_too_large", limit=exc.limit))
        raise AppError(422, "invalid_request", too_large_message(exc.limit)) from exc
    except InvalidChatTurn as exc:
        log.warning(json_log(request_id, "invalid_chat_turn", reason=error_type(exc)))
        raise AppError(422, "invalid_request", "request body failed validation") from exc
    _retrieval_query(request_id, turn.query)
    return turn


# Fixed client text for the two lifecycle refusals.
_OVERLOADED = "the service is at capacity; retry later"
_DEADLINE_EXCEEDED = "request deadline exceeded"


class RequestDeadlineExceeded(Exception):
    """The total request deadline expired mid-stream (headers already sent):
    the SSE route turns it into its terminal error frame."""


async def _admit(owner: _RequestSpan) -> None:
    """Take an admission slot and start the deadline: the first await of every product handler.

    Refuses with the stable 503 `overloaded` + Retry-After; `owner.end()` releases the slot once."""
    owner.deadline_s = settings.request_deadline_s or None
    await _take_total_slot(owner)


async def _take_total_slot(owner: _RequestSpan) -> None:
    ticket = await _slot(owner, admission)
    owner.ticket = ticket
    if ticket.held:
        record_admission(
            owner.endpoint, delta=1, wait_s=ticket.waited_s if ticket.waited_s > 0 else None
        )


async def _slot(owner: _RequestSpan, slots: AdmissionController) -> AdmissionTicket:
    try:
        return await slots.acquire(owner.remaining())
    except AdmissionRejected as exc:
        record_admission_rejected(owner.endpoint, exc.reason)
        log.warning(
            json_log(
                owner.request.state.request_id,
                owner.endpoint,
                outcome="overloaded",
                reason=exc.reason,
                active=slots.active,
                queued=slots.queued,
            )
        )
        raise AppError(
            503, "overloaded", _OVERLOADED, headers={"Retry-After": "1"}
        ) from exc


# Fixed client text; the id is never echoed or logged.
MODEL_NOT_SERVED = ("model_not_served", "the model is not served by this deployment")
EFFORT_NOT_OFFERED = ("unsupported_reasoning_effort", "the reasoning effort is not offered by this deployment")


async def _choose_model(owner: _RequestSpan, model_id: str | None) -> ServedModel | None:
    """The model this request is answered by: the catalogue's entry of that id, None for the first
    model, else a fixed 422. Then take the model's own slot, when it has a limit.

    A request that must wait for its model gives its place in the total back meanwhile, so a
    full model never holds a slot that another model could use."""
    chosen: ServedModel | None = None
    if model_id is not None and (not model_id or model_id != settings.llm_model_id):
        chosen = other_models.get(model_id)
        if chosen is None:
            log.warning(json_log(owner.request.state.request_id, owner.endpoint, outcome="model_not_served"))
            raise AppError(422, *MODEL_NOT_SERVED)
    own = _settings_of(chosen)
    turn_record.note_model(
        model_id=own.llm_model_id, name=own.llm_model_reasoning, context_window=own.llm_max_model_len,
        settings_digest=settings_digest if chosen is None else chosen.settings_digest,
    )
    slots = model_admission if chosen is None else chosen.admission
    if slots.max_active == 0:
        return chosen
    if slots.free:
        owner.model_ticket = await _slot(owner, slots)
        return chosen
    owner.release_slot()
    owner.model_ticket = await _slot(owner, slots)
    await _take_total_slot(owner)
    return chosen


def _deadline_error(owner: _RequestSpan) -> AppError:
    """The stable 504 for a request whose total deadline expired before its
    response began; the error handler records the single RED observation."""
    log.warning(
        json_log(
            owner.request.state.request_id,
            owner.endpoint,
            outcome="deadline_exceeded",
            deadline_s=owner.deadline_s,
        )
    )
    return AppError(504, "deadline_exceeded", _DEADLINE_EXCEEDED)


async def _within_deadline(owner: _RequestSpan, work: Awaitable):
    """Await `work` within the remaining request deadline; on expiry cancel it and raise the 504.

    Sync legs already in a worker thread run on unwaited; other TimeoutErrors propagate as-is."""
    budget = owner.remaining()
    if budget is None:
        return await work
    try:
        async with asyncio.timeout(budget) as scope:
            owner.deadline_scope = scope
            try:
                return await work
            finally:
                owner.deadline_scope = None
    except TimeoutError as exc:
        if scope.expired():
            raise _deadline_error(owner) from exc
        raise


async def _deadline_iter(owner: _RequestSpan, events: AsyncIterator) -> AsyncGenerator:
    """Yield `events` items, each within the remaining deadline, else RequestDeadlineExceeded.
    The timeout scope never spans a yield."""
    iterator = events.__aiter__()
    while True:
        budget = owner.remaining()
        try:
            if budget is None:
                item = await anext(iterator)
            else:
                async with asyncio.timeout(budget) as scope:
                    item = await anext(iterator)
        except StopAsyncIteration:
            return
        except TimeoutError as exc:
            if budget is not None and scope.expired():
                raise RequestDeadlineExceeded from exc
            raise
        yield item


def _settings_of(model: ServedModel | None) -> Settings:
    """The Settings of the request's model (_choose_model): what every step of an answer reads."""
    return settings if model is None else model.settings


def named_settings(model_id: object, level: object = None) -> Settings:
    """The Settings of the model a request body names, itself or by its answer level, for what is
    checked while it is parsed; `_choose_model` refuses an id nobody serves."""
    if model_id is None and isinstance(level, str) and level in answer_levels:
        model_id = answer_levels[level].model
    other = other_models.get(model_id) if isinstance(model_id, str) else None
    return settings if other is None else other.settings


def model_credential(model: ServedModel | None, groups: frozenset[str]) -> ModelCredential:
    """What this request's reasoning-model calls and prompt counts authenticate with: the one
    place it is decided. The agent's own key, or with CALLER_MODEL_KEYS_ENABLED the caller's
    (agent/caller_key.py); raises ModelKeyRefused for a request without a usable one."""
    return caller_key.credential(_settings_of(model), groups)


def resources(
    model: ServedModel | None = None, credential: ModelCredential | None = None, *, scope: Scope,
) -> AgentResources:
    """Snapshot the lifespan-published clients per request; closes nothing (lifespan owns them).
    `credential` is what `_require_reasoning_model` found; search, which calls no model, has none."""
    return AgentResources(
        settings=_settings_of(model),
        passages=door.passages(scope), embedder=embedder, reranker=reranker,
        llm=llm if model is None else model.llm,
        tokenizer=tokenizer if model is None else model.tokenizer, search=retrieve_search,
        credential=credential,
    )


def core_deps(res: AgentResources) -> AnswerCoreDeps:
    """Answer-core deps over a resource view; prompt builders are read from this module at call
    time, so a monkeypatched app_mod drives the production seam."""
    return replace(
        res.core_deps(),
        build_messages_fn=build_messages,
        build_chat_messages_fn=build_chat_messages,
        classify_query_complexity_fn=classify_query_complexity,
    )


# One fixed refusal for every non-servable state; outcome and physical go to the log only.
_REPRESENTATION_UNAVAILABLE = "the retrieval generation is not available"


async def serving_generation() -> ServingGeneration:
    """Resolve the configured alias through the TTL-cached gate to a servable generation,
    else raise the stable 503 before any retrieval or stream opens."""
    assert serving_gate is not None, "lifespan must initialize the serving gate"
    try:
        generation = await serving_gate.generation(door.control(), settings, extraction_rules_version())
    except Exception as exc:
        log.error(
            json_log("serving", "representation_unavailable", error_type=type(exc).__name__)
        )
        raise AppError(503, "representation_unavailable", _REPRESENTATION_UNAVAILABLE) from exc
    if not generation.servable:
        log.warning(
            json_log(
                "serving",
                "representation_unavailable",
                outcome=generation.outcome,
                physical=generation.physical or "",
            )
        )
        raise AppError(503, "representation_unavailable", _REPRESENTATION_UNAVAILABLE)
    return generation


def bound_settings(generation: ServingGeneration, model_settings: Settings) -> Settings:
    """The model's Settings bound to the generation's validated physical collection, so
    an alias swap cannot redirect the request that holds them."""
    assert generation.physical is not None
    return model_settings.model_copy(update={"qdrant_collection": generation.physical})


async def serving_settings(model: ServedModel | None) -> tuple[Settings, str | None]:
    """Settings bound to the validated physical generation (serving_generation), the one gate for
    /v1/answer and /v1/chat*, with its build id for the log line and record (_identity_fields)."""
    generation = await serving_generation()
    build = None if generation.binding is None else generation.binding.build_id
    return bound_settings(generation, _settings_of(model)), build


def _identity_fields(facts: TurnFacts) -> dict:
    """What produced this answer (docs/agent.md#settings-digest): the digest of the
    answer-shaping Settings, the build id of the corpus it was answered from and, when the
    operator keeps a models file, the model's id there."""
    model = facts.model
    fields = {"settings_digest": settings_digest if model is None else model.settings_digest,
              "corpus_build": facts.build}
    if model_id := _settings_of(model).llm_model_id:
        fields["model_id"] = model_id
    return fields


def _timing_parts(
    timings: dict, llm_ms: int | None = None, ttft_ms: int | None = None
) -> list[str]:
    """Server-Timing parts: retrieval legs always, LLM legs only on the non-streaming answer."""
    parts = []
    if timings.get("embed_ms") is not None:
        parts.append(f"embed;dur={timings['embed_ms']}")
    if timings.get("qdrant_ms") is not None:
        parts.append(f"qdrant;dur={timings['qdrant_ms']}")
    if timings.get("rerank_ms") is not None:
        parts.append(f"rerank;dur={timings['rerank_ms']}")
    if llm_ms is not None:
        parts.append(f"llm;dur={llm_ms}")
    if ttft_ms is not None:
        parts.append(f"ttft;dur={ttft_ms}")
    return parts


def _limited_fields(timings: Mapping[str, int]) -> dict[str, bool]:
    """`word_search_only: true` when any search of the turn ran without the question's vector
    (docs/retrieval.md section 7g), `rerank_failed: true` when any kept its fused order because the
    reranker failed (section 6); nothing otherwise, so every other body and line is unchanged."""
    return {name: True for name in (WORD_SEARCH_ONLY, RERANK_FAILED) if timings.get(name)}


def _answered_outcome(timings: Mapping[str, int]) -> str:
    """The recorded outcome of a finished request: `ok`, or what limited its search (the words
    alone before the failed reranker, when both did)."""
    return next(iter(_limited_fields(timings)), "ok")


def _answer_span_attrs(
    kind: str,
    hits: list[SearchHit],
    citations: int,
    has_script: bool,
    evidence: int = 0,
) -> dict:
    return {
        "rag.query_kind": kind,
        "rag.hits": len(hits),
        # Counts only, never cite text (rag.hits - rag.evidence = packing omission);
        # no per-document ids in span attributes.
        "rag.evidence": evidence,
        "rag.citations": citations,
        "rag.has_script": has_script,
    }


def _output_log_fields(
    facts: TurnFacts, output: AnswerCoreOutput, kind: str, timings: dict, started: float, *,
    stream: bool,
) -> dict:
    """Finalized answer log fields, one key set for the JSON and SSE finals (stream=True marks SSE).
    Counts and labels only, never text."""
    fields: dict = {
        "query_kind": kind,
        "query_complexity": output.complexity,
        "hits": len(output.hits),
        "evidence": output.evidence.supplied_count,
        "embed_ms": timings.get("embed_ms"),
        "qdrant_ms": timings.get("qdrant_ms"),
        "rerank_ms": timings.get("rerank_ms"),
        "llm_ms": output.llm_ms,
        "citations": len(output.citations),
        "has_script": output.script is not None,
        "finish_reason": output.finish_reason,
        "verification_state": output.verification_state,
        "budget_verified": output.budget_verified,
        "units_omitted": output.evidence.units_omitted,
        "prompt_tokens": output.usage.prompt_tokens,
        "completion_tokens": output.usage.completion_tokens,
        "reasoning_tokens": output.usage.reasoning_tokens,
        "total_tokens": output.usage.total_tokens,
        "inline_bracket_present": output.parsed.inline_bracket_present,
        "citations_header_present": output.parsed.citations_header_present,
        "cites_rejected_shape_bad": output.parsed.cites_rejected_shape_bad,
        "cites_rejected_unmapped": output.parsed.cites_rejected_unmapped,
        "cites_rejected_fragment": output.parsed.cites_rejected_fragment,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
    if stream:
        fields["stream"] = True
    if output.ttft_ms is not None:
        fields["ttft_ms"] = output.ttft_ms
    if output.length_retry:
        fields["length_retry"] = True
    fields |= _limited_fields(timings)
    fields |= {key: timings[key] for key in NOT_FILED_COUNTS if key in timings}
    if output.parsed.cites_repaired:
        fields["cites_repaired"] = output.parsed.cites_repaired
    if output.excerpt_numbers_unsupplied:
        fields["excerpt_numbers_unsupplied"] = output.excerpt_numbers_unsupplied
    if output.script_check is not None:
        fields |= output.script_check.facts
    if output.same_code:
        fields["same_code"] = True
    if facts.key_class is not None:
        fields["model_key"] = facts.key_class
    if facts.level is not None:
        fields["answer_level"] = facts.level.name  # `level` is the log line's severity
    return fields | _identity_fields(facts)


def _cut_off_text(output: AnswerCoreOutput) -> str:
    """The fixed lines that end an answer's shown text: that it ended on the length limit
    (docs/agent.md#length-recovery), that the chat's summary was shortened for it
    (docs/agent.md#chat-auto-compact); else nothing. Added where the response is written, never
    to the parsed answer, its citations or the feedback record."""
    return (CUT_OFF_SUFFIX if output.cut_off else "") + (
        f"\n\n{SUMMARY_CUT_LINE}" if output.summary_cut else "")


def _offer_tools(tools: live_reads.LiveTools) -> None:
    """What the next turn is offered. There is no wait in here, nor where a turn takes it, so no turn sees half of it."""
    global tool_catalogue, splunk_offers, gitlab_schemas, live_facts
    tool_catalogue, splunk_offers, gitlab_schemas = tools.catalogue, tools.clients.offers, tools.clients.schemas
    live_facts = tools.facts(settings)


def _live_clients() -> live_reads.LiveClients:
    return live_reads.LiveClients(zowe_mcp, splunk_gateway, splunk_offers, gitlab_gateway, gitlab_schemas)


def _unpublish_feedback() -> None:
    global feedback
    feedback = None


# Live turns (flagged, marker in history or in the answer) are records of their own class, which
# _record_feedback hands over only while FEEDBACK_LIVE_AND_FAILED_ENABLED is on (ADR-0005).


def _messages_carry_zos_observation(messages: Sequence[ChatMessage]) -> bool:
    return any(ZOS_OBSERVATION_MARKER in (msg.content or "") for msg in messages)


def _observed_before(
    messages: Sequence[ChatMessage], summary: str | None
) -> Literal["zos", "other"] | None:
    """A chat that carries an observation citation is a live one to the feedback store; one that
    carries a z/OS citation also opens a z/OS read's answer with the history notice. The
    Splunk citation is looked for whatever the tool switch says, as the z/OS one is. A summary
    names the live reads of the messages it stands for, so it is looked at with them."""
    if summary is not None:
        messages = [ChatMessage(role="assistant", content=summary), *messages]
    if _messages_carry_zos_observation(messages):
        return "zos"
    return "other" if carries_source_observation(messages) else None


def _feedback_suppressed(owner: _RequestSpan, facts: TurnFacts) -> bool:
    """Whether the chat carries a live read of an earlier turn, or this turn made one: such a turn
    is recorded only while live turns are kept."""
    return facts.observed_before is not None or owner.live_read


def build_gitlab_gateway(url: str, secret: str) -> GitLabGateway:
    """The agent's GitLab gateway client (a seam: the qualification command binds its fixture)."""
    return GitLabGateway(url, secret)


def _permitted(owner: _RequestSpan, groups: frozenset[str], source: str, tag: str | None) -> bool:
    """Whether the user behind the request may use a live source (agent/tool_groups.py), asked where
    a source is offered and again where it is called. A request without the docs Pipe's proven
    statement has no groups, so no route but `/v1/chat*` reaches a source. Each refused source is
    logged once a request: a fixed reason beside the keyed tag, never a group name."""
    reason = refusal(settings, source, groups)
    if reason is None:
        return True
    if source not in owner.sources_refused:
        owner.sources_refused = (*owner.sources_refused, source)
        log.info(json_log(owner.request.state.request_id, "tool_permission", outcome="refused",
                          source=source, reason=reason, audit_tag=tag))
    return False


def _model_catalogue(model: ServedModel | None) -> tuple[str, ...]:
    """The tools this deployment offers the request's model in the mode (ADR-0017 D3, D4): the
    catalogue of now, with a z/OS tool only while z/OS reads are on. The model may have fewer of
    them (LLM_TOOLS), never another."""
    model_settings = _settings_of(model)
    return tuple(name for name in tool_catalogue if model_settings.offers_tool(name)
                 and (settings.zowe_mcp_enabled or SOURCE_TOOLS[name] != "zos"))


def _mode_catalogue(
    owner: _RequestSpan, offered: Sequence[str], groups: frozenset[str], tag: str
) -> tuple[str, ...]:
    """The tools a tool-research turn may use: its model's (`offered`), less those of a source its
    user may not use. A tool needs both."""
    return tuple(name for name in offered if _permitted(owner, groups, SOURCE_TOOLS[name], tag))


def _has_live_tool(names: Sequence[str]) -> bool:
    return any(SOURCE_TOOLS[name] in LIVE_SOURCES for name in names)


def _live_missing(model: ServedModel | None, groups: frozenset[str]) -> tuple[str, ...]:
    """The sources that this user may use and of which the catalogue lacks a tool that the operator lists for this model."""
    if live_facts is None or live_facts["tools"] == live_facts["listed"]:
        return ()
    own = _settings_of(model)
    lacks = {SOURCE_TOOLS.get(name) for name in settings.tool_research_tool_names() if name not in tool_catalogue and own.offers_tool(name)}
    return tuple(source for source in LIVE_SOURCES if source in lacks and (settings.zowe_mcp_enabled or source != "zos")
                 and refusal(settings, source, groups) is None)


def _turn_systems(
    owner: _RequestSpan, core_input: AnswerCoreInput, facts: TurnFacts, question: str,
) -> tuple[TurnSystems | None, str]:
    """The z/OS systems this turn may read, None at a site with one, and the user's text that names what to
    read (rosetta/zos_systems.py). They are chosen once a turn from the user's own messages, the user's proven
    groups and the site map."""
    config = settings.several_systems()
    if config is None:
        return None, question
    said = tuple(m.content for m in core_input.messages or [] if m.role == "user") or (question,)
    site = settings.site_map()
    if owner.zos_systems is None:
        owner.zos_systems = choose_systems(config, site, facts.groups, (*owner.said_before, *(owner.said or said)))
    return owner.zos_systems, read_question(config, site, said, owner.zos_systems.replies)


async def _attach_zos_observation(
    owner: _RequestSpan, core_input: AnswerCoreInput, facts: TurnFacts, question: str, *,
    step: int | None = None, timeout_s: float | None = None,
    on_step: Callable[[str, str], None] | None = None, unseeded: bool = False,
) -> None:
    """The Docs routes' z/OS dataset read (ADR-0012): one read when enabled and
    allowed, excerpts were retrieved and `question` (the user's own text) names an exact dataset.
    `unseeded` (a tool-research turn that may go on without excerpts, ADR-0017 D1 as proposed
    2026-12-16) makes the read with no excerpt retrieved as well.
    Such a turn, and its follow-ups via the carried marker, are live ones to the feedback store.
    `timeout_s` (tool-research turns only) ends the wait for the read, which is then recorded
    as `unavailable`; at zero or less no read is made. `on_step` (a stream) is told when a
    read of a named dataset starts and when it ends, and nothing when no read is made. The turn's
    gate decided whether the caller may ask (`_ToolEntry.tag`); the user's groups are asked here. At a site
    with several z/OS systems the read goes to the one system the turn is about; with several or none it is
    not made: an ordinary answer then opens with the question which system is meant, and a tool-research
    turn leaves the choice among several to its planner. Where the question names no system, an ordinary answer
    looks for what it does not find on the user's others too, one after the other until one has it; a
    tool-research turn does so itself (`run_tool_research`)."""
    settings, tag = _settings_of(facts.model), facts.tools.tag
    if tag is None or not _permitted(owner, facts.groups, "zos", tag):
        return
    if facts.observed_before == "zos":
        core_input.answer_notice = ZOS_HISTORY_NOTICE
    # Not at the gate above: what it does for a chat with an earlier read holds without the tool.
    if not settings.offers_tool("dataset_read"):
        return
    if (core_input.hits or unseeded) and (timeout_s is None or timeout_s > 0):
        # The target runs the trap screen over the whole message (seconds at the body limit with
        # the Hebrew shapes on): once per read, in a worker thread like the read itself.
        systems, question = await asyncio.to_thread(_turn_systems, owner, core_input, facts, question)
        target = await asyncio.to_thread(docs_question_target, question, settings=settings)
        if systems is not None and not systems.first:
            if target is not None:
                systems.wanted = True
                if step is None:
                    core_input.answer_notice = "\n\n".join(filter(None, (core_input.answer_notice, systems.question())))
            return
        say = on_step if target is not None else None

        async def read_on(system: str, timeout_s: float | None, further: bool = False) -> ZosObservation | None:
            there = target and on_system(system, target)
            place = systems.place(system) if systems is not None else ""
            with (use_span(owner.span, end_on_exit=False),
                  owner.reads.one("dataset_read", there, asked=there is not None) as listed,
                  turn_record.tool_call("dataset_read", step=step, active=there is not None)
                  as recorded):
                # An ordinary turn makes the call exactly as before tool research existed.
                observe = observe_docs_question if step is None and timeout_s is None else partial(
                    observe_docs_question, step=step, timeout_s=timeout_s)
                observe = partial(observe, system=place) if place else observe
                observe = partial(observe, further=True) if further else observe
                reading = asyncio.to_thread(
                    observe, settings, zowe_mcp, owner.request.state.request_id, question, tag,
                )
                if timeout_s is None:
                    observation = await reading
                else:
                    try:
                        async with asyncio.timeout(timeout_s):
                            observation = await reading
                    except TimeoutError:
                        observation = None if there is None else cut_short_read(there)
                if observation is not None:
                    recorded.observed(observation)
                    listed(observation)
                return observation

        if say is not None:
            say("read", "started")
        first = systems.first if systems is not None else ""
        observation = await read_on(first, timeout_s)
        made = [] if observation is None else [observation]
        if step is None and systems is not None and systems.open and any(map(missed, made)):
            for system in systems.others(first):
                if logon_refused(made) or (left := read_bound(settings, owner.remaining)) <= 0:
                    break
                if (look := await read_on(system, left, further=True)) is not None:
                    made.append(look)
                    if look.has_content:
                        observation = look
                        break
        if say is not None:
            say("read", "done")
        if observation is not None:
            owner.live_read = True
            core_input.zos = observation
            if systems is not None:
                # The answer itself states one read; the others stand here, as a ledger states them.
                looked_for = [SourceRead(one.tool, one.target, shown=one.target) for one in made if systems.may_lie_elsewhere]
                core_input.system_note = "\n\n".join(filter(None, (
                    *(one.ledger_line() for one in made if one is not observation),
                    systems_said(systems, made, looked_for=looked_for)[1])))


async def _attach_tool_research(
    owner: _RequestSpan, core_input: AnswerCoreInput, facts: TurnFacts, deps: AnswerCoreDeps,
    on_step: Callable[[str, str], None] | None = None, summary: str | None = None,
    start: Start | None = None, emit: Callable[[str], None] = lambda text: None, draft: site_drafts.Draft | None = None,
) -> None:
    """The tool-research stage of an opted-in turn (ADR-0017), after retrieval and step 0,
    inside the response stream: the loop's reads join the turn's ledger, the hits of its
    manuals searches join the turn's evidence after the first-round hits, and a turn that made
    any source call is a live one to the feedback store. Every count and check is the stage's own;
    `on_step` is told each planning call, read and search as it starts and as it ends. No wait
    in the stage outlasts the answer reserve. Cancelling it (the client left, or the turn
    failed) cancels the call in flight and starts no further step.

    With `start` the stage is a round of an investigation (agent/investigate.py) over the same reads,
    whose log `emit` sends and whose report, when it comes to one, answers the turn. With `draft` it is that one call of a
    site's tool, and the live ones are not there."""
    request = owner.request
    settings = _settings_of(facts.model)
    tag, catalogue, clients = facts.tools.tag, facts.tools.catalogue, facts.tools.clients
    if tag is None:  # unreachable past require_tool_research; a call is never untagged
        return
    systems, _ = await asyncio.to_thread(_turn_systems, owner, core_input, facts, core_input.query) \
        if any(SOURCE_TOOLS[name] == "zos" for name in catalogue) else (None, "")
    if systems is not None:
        nowhere = {name for name, there in ((PROGRAM_TOOL, systems.programs), (JAVA_TOOL, systems.java), (MAP_TOOL, systems.maps)) if not there}
        catalogue = tuple(name for name in catalogue if name not in nowhere)
    if facts.level is not None and facts.level.plan_steps is not None:
        deps = replace(deps, settings=deps.settings.model_copy(update={
            "tool_research_max_steps": min(facts.level.plan_steps, deps.settings.tool_research_max_steps)}))

    said = tuple(message.content for message in core_input.messages or [] if message.role == "user")

    async def read(asked: SourceRead, step: int, timeout_s: float) -> Observation:
        if (asked.tool not in catalogue or SOURCE_TOOLS.get(asked.tool) not in LIVE_SOURCES
                or not _permitted(owner, facts.groups, SOURCE_TOOLS[asked.tool], tag)):
            raise RuntimeError("tool is not offered")
        # A read the loop stops waiting for is listed as the ledger states it.
        with owner.reads.one(asked.tool, asked.shown or None, named=asked.made_for is None) as listed:
            observation = await _call(asked, step, timeout_s)
            listed(observation)
            return observation

    async def _call(asked: SourceRead, step: int, timeout_s: float) -> Observation:
        if systems is not None and asked.system:
            asked = replace(asked, system=systems.place(asked.system))
        # A z/OS read belongs to the turn's span in its worker thread too.
        with use_span(owner.span, end_on_exit=False) if SOURCE_TOOLS[asked.tool] == "zos" else contextlib.nullcontext():
            return owner.took_complete(await live_reads.read_live(
                settings, clients, asked, tag,
                said=said or ("\n".join(core_input.searched_texts),), request_id=request.state.request_id, step=step, timeout_s=timeout_s,
                max_chars=PLAN_OBSERVATION_CHARS, investigation=start is not None,
                complete=start is None and asked.made_for is None), str(asked.sent.get(COMPLETE, "")))

    async def search(query: str, step: int, made_for: MadeFor | None = None) -> RetrievalResult:
        """One screened model-written query through the turn's own retrieval call: the
        request's product and version, the server's limits, nothing from the model but the
        text. A failure is the loop's to state: the turn goes on (ADR-0017 F6), so it leaves the
        log line and the audit line of a failed search and no failure on the turn's record."""
        degraded: str | None = "timeout"  # the stage stopped waiting before the search ended
        try:
            with use_span(owner.span, end_on_exit=False):
                found = await deps.retrieve(
                    query, product=core_input.product, version=core_input.version,
                    settings=deps.settings,
                )
            degraded = None
            return found
        except Exception as exc:
            degraded = "upstream_error"
            if not owner.ended:
                log.warning(json_log(request.state.request_id, f"{owner.endpoint}_retrieval",
                                     error=error_type(exc)))
            raise
        finally:
            audit_call(request.state.request_id, tag, "manuals", "manuals_search", step=step, degraded=degraded, made_for=made_for)

    if start is not None:
        ledger, core_input.report = await run_investigation(
            start, emit=emit, searched=core_input.searched_texts, hits=core_input.hits or [],
            step0=core_input.zos, catalogue=catalogue, read=read, search=search, deps=deps,
            parent_span=owner.span, deadline_left=owner.remaining, on_step=on_step,
            splunk_offers=clients.offers, gitlab_schemas=clients.schemas, in_flight=tool_reads_in_flight, said=said,
            systems=systems,
        )
    else:
        # The history's own reads, names only, once per turn; nothing with the key off. Only
        # reads this request could name itself: its tools, offered templates and schemas
        # (agent/earlier_reads.py; ADR-0017 D1, proposed amendment of 2026-12-16).
        history = [*chat_compact.ledger_messages(summary), *(core_input.messages or [])[:-1]]
        rest, rest_names = goes_on(history, settings, catalogue)
        listed_reads = earlier_reads(
            history, settings, catalogue,
            splunk_offers=clients.offers if "splunk_search" in catalogue else (),
            gitlab_schemas=clients.schemas,
            # What was read with one account says nothing of another, and a chat does not say which it was.
            systems=("",) if systems is None else [one for one in systems.systems if not systems.several_accounts(one)],
        )
        ledger = await run_tool_research(
            searched=core_input.searched_texts,
            hits=core_input.hits or [],
            step0=core_input.zos,
            catalogue=catalogue,
            read=read,
            search=search,
            deps=deps,
            parent_span=owner.span,
            deadline_left=owner.remaining,
            on_step=on_step,
            splunk_offers=clients.offers,
            gitlab_schemas=clients.schemas,
            in_flight=tool_reads_in_flight,
            earlier=dated_lines(listed_reads, utc_now()),
            earlier_names=zos_targets(listed_reads),
            goes_on=rest,
            goes_on_names=rest_names,
            said=said,
            systems=systems,
            site=draft.site if draft is not None else (
                SiteTools(site_runner.tools, site_runner.run)
                if site_runner is not None and may_use_site_tools(settings, facts.groups) else None),
            only=None if draft is None else {"tool": draft.asked.name, "arguments": draft.asked.arguments},
        )
    # At an answer level nobody asked for the stage: one that read nothing leaves an ordinary turn,
    # which keeps the excerpts its searches found and says nothing of them. A round was asked for.
    if (facts.level is None or ledger.observations or ledger.site is not None or ledger.opening
            or ledger.investigation is not None):
        core_input.tool_ledger = ledger
    core_input.zos = None
    if ledger.searches:
        # Ordinary retrieval hits (ADR-0013 D7): appended, first-round order untouched.
        core_input.hits = [*(core_input.hits or []), *ledger.added]
        timings = dict(core_input.timings or {})
        for key, value in ledger.search_timings.items():
            timings[key] = timings.get(key, 0) + value
        core_input.timings = timings
    if deps.settings.tool_research_code_lookups_enabled and deps.lookup is not None and start is None:
        await _look_up_codes_read(owner, core_input, ledger.observations, deps, deps.lookup)
    if ledger.observations or ledger.site is not None:
        owner.live_read = True


async def _look_up_codes_read(
    owner: _RequestSpan, core_input: AnswerCoreInput, observations: Sequence[Observation], deps: AnswerCoreDeps, lookup: IdentifierLookup,
) -> None:
    """The entries of the codes that stand beside a failure in this turn's live reads, behind the excerpts it holds
    (docs/agent.md#codes-read). It keeps to the time before the answer reserve, and no failure of it fails the turn."""
    hits = core_input.hits or []
    codes = await asyncio.to_thread(codes_read, observations, begun_by([(hit.text, hit.doc_id) for hit in hits]))
    if not codes:
        return
    with use_span(owner.span, end_on_exit=False), turn_record.tool_call("identifier_lookups"):
        core_input.hits = await look_up_codes(
            codes, hits, lookup=lookup, product=core_input.product, version=core_input.version,
            settings=deps.settings, seconds=time_before_reserve(deps.settings, owner.remaining), parent_span=owner.span)
    core_input.entries_asked = tuple(code.value for code in codes)


def _zos_fields(owner: _RequestSpan, facts: TurnFacts, output: AnswerCoreOutput) -> dict:
    """Response fields of a z/OS observation turn (ADR-0012) and of a tool-research turn
    (ADR-0017), including `feedback_suppressed` while live turns are not kept; empty on every other turn, so those keep the
    reads-off bytes."""
    tools = facts.tools
    if facts.level is None and not tools.research and (
            tools.tag is None or not _permitted(owner, facts.groups, "zos", tools.tag)):
        return {}
    fields: dict = {}
    if output.zos_observation is not None:
        fields["zos_observation"] = output.zos_observation
    if output.observations is not None:
        fields["observations"] = output.observations
    if output.tool_research is not None:
        fields["tool_research"] = output.tool_research
    if owner.complete_texts:
        fields["complete_texts"] = [one.facts() for one in owner.complete_texts]
    if owner.call_charts:
        fields["call_charts"] = [one.facts() for one in owner.call_charts]
    if _feedback_suppressed(owner, facts) and not settings.feedback_live_and_failed_enabled:
        fields["feedback_suppressed"] = True
    return fields


def _research_fields(owner: _RequestSpan) -> dict:
    """`research_searches` on a research turn (ADR-0013 D8: a count, never query text);
    empty on every other turn, so those keep their response keys."""
    searches = owner.research_searches
    return {} if searches is None else {"research_searches": searches}


def _keep_stage_counts(owner: _RequestSpan, found: RetrievalResult) -> None:
    """The retrieval stages' counts for the terminal frame (_stage_fields)."""
    owner.stage_counts = {
        "select_offered": found.select_offered,
        "select_fallback": found.select_fallback,
        "select_needs": found.select_needs,
        "select_needs_empty": found.select_needs_empty,
        "window_added": found.window_added,
        "front_added": found.front_added,
        "near_added": found.near_added,
        "read_whole_documents": None if found.read_whole is None else len(found.read_whole.units),
        **{key: found.timings.get(key)
           for key in ("rerank_passes", "rerank_scored", "rerank_identifier_passes", "identifier_filled",
                       "select_identifier_calls", *NOT_FILED_COUNTS)},
    }


def _reading_fields(owner: _RequestSpan) -> dict:
    """How many live readings the chat already held and how old they are, for the docs Pipe's
    notice (agent/reading_age.py); absent for a chat without one."""
    return {} if owner.earlier_readings is None else owner.earlier_readings.fields()


def _omitted_fields(output: AnswerCoreOutput, model_settings: Settings) -> dict:
    """With auto-compact on, how many older exchanges had no room in this answer's prompt: the
    reader is told, as when the docs Pipe leaves messages out. Absent when none."""
    if not (model_settings.chat_compact_at_tokens and output.turns_omitted):
        return {}
    return {"turns_omitted": output.turns_omitted}


def _context_fields(output: AnswerCoreOutput, model_settings: Settings) -> dict:
    """What filled the window at this answer, for a chat's /context (docs/agent.md#context-command): the model
    server's own count of the answer call and of what it took from its cache, each absent when the server gave none,
    and the estimated parts scaled to that count, or without one to the prompt builder's."""
    if output.parts is None:
        return {}
    said, (manuals, conversation, live, whole) = output.usage.prompt_tokens, output.parts
    total = said or output.prompt_tokens or whole
    scale = total / max(1, whole, manuals + conversation + live)
    parts = {"manuals": int(manuals * scale), "conversation": int(conversation * scale), "live": int(live * scale)}
    return {"context": {
        "window": model_settings.llm_max_model_len, **({"prompt_tokens": said} if said else {}),
        **({} if output.usage.cached_tokens is None else {"cached_tokens": output.usage.cached_tokens}),
        **parts, "other": total - sum(parts.values())}}


def _needs_high_fields(facts: TurnFacts) -> dict:
    """That the message asked for an investigation at a level that makes none, for the docs Pipe's
    note (docs/agent.md#investigation); absent otherwise. The answer and its record do not hold it."""
    return {"investigation_needs_high": True} if facts.tools.investigation_needs_high else {}


def _same_code_fields(output: AnswerCoreOutput) -> dict:
    """That the answer's code is the previous answer's code again (docs/agent.md#same-code), known
    only when the answer has ended: the docs Pipe states it above the answer. Absent otherwise."""
    return {"same_code": True} if output.same_code else {}


def _stage_fields(owner: _RequestSpan, output: AnswerCoreOutput) -> dict:
    """Counts of what the answer path's optional stages did on this turn (docs/agent.md
    "Stage counts"; the scheduled site evaluation reads them): the candidates offered to the
    selection call, the chunks the reading window, the near passages and the document front added, the documents
    read whole, the rerank passes with the candidates they scored and the passes on an
    identifier question, the hits placed after those that carry an identifier the question
    names, the selection call its key let an identifier question make; and the fixed reason
    label of a selection call that fell back. Each key only when its stage ran (or fell back),
    so a turn where none did keeps its response keys. The first places of a request for a script are
    those of the prompt that was answered."""
    return {key: value for key, value in owner.stage_counts.items() if isinstance(value, int | str)} | {
        key: output.timings[key] for key in SCRIPT_COUNTS if key in output.timings}


def _json_with(response: Response | None, body: BaseModel, extra: dict):
    """`body` unchanged, or with `extra` merged into its JSON when there is
    any (the injected response's Server-Timing header is kept)."""
    if not extra:
        return body
    timing = response.headers.get("server-timing") if response is not None else None
    return JSONResponse(
        content={**jsonable_encoder(body), **extra},
        headers={"Server-Timing": timing} if timing else None,
    )


def _chat_mark(request: Request, req: ChatRequest) -> ChatMark:
    """The docs Pipe's statement whether a turn may be recorded (docs/agent.md#temporary-chats). A Pipe
    from before it cannot tell a temporary chat, and its calls look like any other caller's, so a
    `/v1/chat*` turn without exactly this header is not recorded."""
    if req.temporary_chat:
        return "temporary"
    return "ordinary" if request.headers.getlist("x-rosetta-chat") == ["ordinary"] else "unstated"


UNSTATED_CHAT_WARNING = (
    "chat turns are answered but not saved in the feedback store: they do not say whether the chat is "
    "temporary. Install this release's docs Pipe in Open WebUI (docs/deploy.md); a direct caller of "
    "/v1/chat sends X-Rosetta-Chat. Turns since the last warning: %d"
)
UNSTATED_CHAT_WARN_EVERY_S = 3600.0


class _UnstatedChats:
    """Shows that turns go unrecorded because nothing states their chat: every one is counted, and
    the first and then at most one an hour is logged, with their number and nothing about them."""

    def __init__(self) -> None:
        self.turns = 0
        self.warned: float | None = None

    def note(self) -> None:
        record_feedback_record("unstated")
        self.turns += 1
        now = time.monotonic()
        if self.warned is None or now - self.warned >= UNSTATED_CHAT_WARN_EVERY_S:
            log.warning(UNSTATED_CHAT_WARNING, self.turns)
            self.turns, self.warned = 0, now


_unstated_chats = _UnstatedChats()


def _recordable(facts: TurnFacts) -> bool:
    """Whether the turn's chat may be recorded at all: never a temporary one, nor one that nothing
    states, which is counted."""
    if facts.chat == "unstated":
        _unstated_chats.note()
    return facts.chat in (None, "ordinary")


def _record_identity(facts: TurnFacts) -> dict[str, str | None]:
    """The models, rules version and release a feedback record names."""
    return {
        "llm_model": _settings_of(facts.model).llm_model_reasoning,
        "embed_model": settings.embed_model,
        "embed_model_revision": settings.embed_model_revision or None,
        "extraction_rules_version": extraction_rules_version(),
        "release": os.environ.get("IMAGE_SHA", "").strip() or None,
    }


def _record_failed_turn(owner: _RequestSpan, outcome: str | None) -> None:
    """Hand a turn that ended in an error to the feedback client, by the key (ADR-0005): the
    question, its fixed code and the reads it made, never a part of an unfinished answer. Not one
    whose user stopped it or left, and not a request refused before the turn was formed."""
    client, facts = feedback, owner.facts
    if (client is None or facts is None or owner.answered or not settings.feedback_live_and_failed_enabled
            or outcome in (None, "ok", "client_disconnect") or not _recordable(facts)):
        return
    request_id = owner.request.state.request_id
    try:
        client.submit(AnswerRecord(
            request_id=request_id, endpoint=owner.record_endpoint, query=facts.question, answer="",
            telemetry={
                **_identity_fields(facts), **_record_identity(facts),
                RECORD_CLASS_KEY: "failed", "error_code": "internal" if outcome == "unhandled" else outcome,
                "elapsed_ms": int((time.monotonic() - owner.started) * 1000), "reads": owner.reads.text(),
            },
            finalized_at=time.time(),
        ))
    except Exception as exc:  # noqa: BLE001 — best-effort by contract
        log.warning(json_log(request_id, "feedback_record", error=error_type(exc)))


def _record_feedback(
    owner: _RequestSpan, facts: TurnFacts, endpoint: FeedbackEndpoint, output: AnswerCoreOutput, fields: dict,
    shown: Callable[[], str] | None = None,
) -> None:
    """Hand one finalized answer to the feedback client; best-effort, never slows or fails it. An
    answer that used a live source is kept only by the key, as a record of its own class. `shown`: a
    chat's answer as its client will send it back."""
    client = feedback
    owner.answered = True
    if client is None:
        return
    # Every source's marker, from the one frame table (z/OS's included), read when called.
    live = _feedback_suppressed(owner, facts) or any(
        marker in output.answer for marker in observation_markers())
    if (live and not settings.feedback_live_and_failed_enabled) or not _recordable(facts):
        return
    request_id = owner.request.state.request_id
    try:
        # An image turn's record keeps `image_count` only.
        telemetry = {k: v for k, v in fields.items()
                     if (v is None or isinstance(v, (bool, int, float, str)))
                     and (k == "image_count" or not k.startswith("image_"))}
        telemetry.update(reasoning_effort=output.reasoning_effort, **_record_identity(facts))
        if live:
            telemetry |= {RECORD_CLASS_KEY: "live", "earlier_read": facts.observed_before is not None,
                          "reads": owner.reads.text()}
        part = (replay_part(output, live=live, at_level=facts.level is not None)
                if settings.feedback_replay_enabled else None)
        origin = facts.origin
        # A later turn may build on this answer unless it used what is never kept.
        clean = part is not None and part.not_kept in (None, "too_long")
        client.submit(AnswerRecord(
            request_id=request_id, endpoint=endpoint, query=facts.question, answer=output.answer,
            script=output.script, citations=list(output.citations),
            supplied=[excerpt.citation for excerpt in output.supplied],
            telemetry=telemetry, finalized_at=time.time(),
            replay=part, chat_before="" if origin is None else origin.before,
            chat_after=origin.answered(shown()) if clean and origin is not None and shown is not None else None,
        ))
    except Exception as exc:  # noqa: BLE001 — best-effort by contract
        log.warning(json_log(request_id, "feedback_record", error=error_type(exc)))


def _alert_finish_reason_non_stop(request_id: str, finish_reason: str) -> None:
    """Warn per request when the reasoning model stops abnormally; used by the answer finals and
    the chat JSON final (the chat SSE final does not call it)."""
    if finish_reason != "stop":
        log.warning(
            json_log(
                request_id,
                "answer_alert",
                alert="finish_reason_non_stop",
                finish_reason=finish_reason,
            )
        )


def _record_stream_abort(
    request: Request,
    request_id: str,
    endpoint: str,
    started: float,
    kind: str,
    hits: int | None,
    span: trace.Span,
) -> None:
    """Record a disconnect or cancellation before a terminal frame as `generation_incomplete`;
    counts only, never response text."""
    span.set_attribute("rag.stream_aborted", True)
    log.warning(
        json_log(
            request_id,
            "answer_alert",
            alert="client_disconnect",
            endpoint=endpoint,
            verification_state="generation_incomplete",
        )
    )
    _record_endpoint(
        request,
        endpoint,
        "client_disconnect",
        started,
        query_class=kind,
        hits=hits,
        verification_state="generation_incomplete",
    )


async def _close_client(client: object) -> None:
    """Close one lifespan-created client: `aclose`, else `close`, awaited when awaitable.
    `close()` never nulls a pool, so a post-shutdown call raises instead of rebuilding."""
    closer = getattr(client, "aclose", None) or getattr(client, "close", None)
    if closer is None:
        return
    await maybe_await(closer())


def _model_slots(model_settings: Settings) -> AdmissionController:
    """One model's own limit inside the total; its waiting requests are bounded as the total's."""
    return AdmissionController(model_settings.llm_max_concurrent, model_settings.request_queue_max,
                               model_settings.request_queue_wait_s)


async def _stop_task(task: asyncio.Task) -> None:
    """Stop a lifespan task and wait (bounded) for it: a cancel that meets an opening connection
    can be lost, so a task that goes on is cancelled once more and then left."""
    task.add_done_callback(_retrieve_exception)
    for _ in range(2):
        await _stop_ticker(task)
        if task.done():
            return


async def _check_count_sources(models: Sequence[ServedModel]) -> None:
    """The start-up count check of each model after the first, beside the requests: one at a time,
    so that a silent endpoint holds one worker thread and never the start of the process. A check
    that fails is logged and keeps no later model waiting."""
    for model in models:
        try:
            await asyncio.to_thread(check_count_source, model.tokenizer, model.settings)
        except Exception as exc:  # noqa: BLE001 — a warn-only check; the model counts per request
            log.warning(json_log("lifespan", "token_count_check", model_id=model.id, error=error_type(exc)))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global settings, http, http_sync, door, embedder, llm, tokenizer, reranker, zowe_mcp
    global splunk_gateway, gitlab_gateway
    global tool_reads_in_flight, site_runner
    global rerank_health, group_statements, goal_statements, manual_access, word_fallback
    global serving_gate, admission, body_budget, feedback, settings_digest
    global other_models, model_discovery, model_admission, answer_levels, answer_menu
    settings = load_settings()
    configure_logging(settings.log_level)
    settings_digest = answer_settings_digest(settings)
    log.info(json_log("lifespan", "settings_away_from_default", settings=settings.away_from_default(),
                      settings_digest=settings_digest,
                      digest_settings=answer_settings_away_from_default(settings)))
    if changed := limits.startup_line("agent", os.environ):
        log.info(changed)
    # Refuses to start on a model whose settings do not fit together.
    extra = other_model_settings(settings)
    served = [settings, *(model_settings for _, model_settings in extra.values())]
    require_answer_window(served)
    answer_levels, answer_menu = configured_levels(settings, extra), configured_menu(settings, extra)
    for model_settings in served:
        model_settings.take_chats_of(max(item.chat_compact_at_tokens for item in served))
    for name, (_, model_settings) in extra.items():
        log.info(json_log("lifespan", "served_model", model_id=name,
                          settings_digest=answer_settings_digest(model_settings),
                          digest_settings=answer_settings_away_from_default(model_settings)))
    # Startup fail-fast on a misconfigured embed path; hash mode is CI/dev only and opt-in.
    if settings.embed_mode not in ("hash", "vllm"):
        raise RuntimeError(f"EMBED_MODE={settings.embed_mode!r} is not one of hash|vllm")
    if settings.embed_mode == "hash" and not settings.allow_hash_mode:
        raise RuntimeError(
            "EMBED_MODE=hash is CI/dev only; set ALLOW_HASH_MODE=true (CI overlay) to allow it"
        )
    if settings.embed_mode == "vllm":
        settings.require_dense_dim()
        settings.require_embed()
        # A mutable gateway alias is not a model identity: fail fast before any client is built.
        require_attested_revision(settings)
    async with AsyncExitStack() as owned:
        # On the transports: a client's own limits= is ignored once a transport is given.
        http_limits = httpx2.Limits(
            max_keepalive_connections=settings.http_max_keepalive_connections,
            max_connections=settings.http_max_connections,
        )
        http_client = httpx2.AsyncClient(
            timeout=settings.embed_timeout_s,
            transport=httpx2.AsyncHTTPTransport(
                retries=settings.http_connect_retries, limits=http_limits
            ),
        )
        owned.push_async_callback(_close_client, http_client)
        http = http_client
        # Sync pool: Embedder/Reranker/Tokenizer calls run in asyncio.to_thread off the loop.
        http_sync_client = httpx2.Client(
            timeout=settings.embed_timeout_s,
            transport=httpx2.HTTPTransport(retries=settings.http_connect_retries, limits=http_limits),
            cookies=caller_key.cookie_jar(settings),  # the token counts carry a caller's key
        )
        owned.push_async_callback(_close_client, http_sync_client)
        http_sync = http_sync_client
        # One dispatch point for embed_mode; the reasoning-model client has its own pool and
        # timeout. LLM env stays request-time fail-fast (assert_reasoning_model).
        embedder, word_fallback = build_embedder(settings, http_sync), None
        if settings.word_search_fallback_enabled:
            # A pool of its own for the questions' shorter wait.
            question_client = httpx2.Client(
                timeout=question_timeout(settings),
                transport=httpx2.HTTPTransport(retries=settings.http_connect_retries, limits=http_limits),
            )
            owned.push_async_callback(_close_client, question_client)
            embedder = word_fallback = WordSearchFallback(
                build_embedder(settings, question_client), settings)
        # Off-loop: LLM_TOKEN_COUNT_SOURCE=auto runs its warn-only startup count check here.
        tokenizer = await asyncio.to_thread(build_tokenizer, settings, http_sync)
        reranker = build_reranker(settings, http_sync)
        rerank_health = None
        if reranker is not None:
            # Warn-only rerank ping: a mispointed RERANK_BASE_URL logs once at startup; rerank is
            # opt-in and must never keep the agent from listening.
            probe_error = await asyncio.to_thread(probe_reranker, reranker)
            if probe_error is not None:
                log.warning(json_log("lifespan", "reranker_unreachable", error=probe_error[:200]))
        # Live z/OS state (ADR-0003), default-off; warn-only probe so a dead bridge never blocks.
        zowe_mcp = build_zowe_mcp(settings)
        if zowe_mcp is not None:
            owned.push_async_callback(_close_client, zowe_mcp)
            probe_error = await asyncio.to_thread(probe_zowe_mcp, zowe_mcp)
            if probe_error is not None:
                log.warning(json_log("lifespan", "zowe_mcp_unreachable", error=probe_error[:200]))
        # The tools of the sources (ADR-0017 D3, D4), with a client of a gateway only when the operator lists a tool of it.
        clients = live_reads.live_clients(settings, zowe_mcp, SplunkGateway, build_gitlab_gateway)
        splunk_gateway, gitlab_gateway = clients.splunk, clients.gitlab
        await owned.enter_async_context(live_reads.live_tools(settings, clients, _offer_tools))
        tool_reads_in_flight = InFlight(settings) if settings.tool_research_enabled else None
        site_runner = SiteRunner(settings.site_tools_url) if settings.site_tools_url else None
        if site_runner is not None:  # nothing waits for its list
            owned.push_async_callback(_stop_task, asyncio.create_task(site_runner.keep()))
        group_statements = GroupStatements(settings.group_statement_key, settings.previous_group_statement_key)
        goal_statements = GroupStatements(settings.goals_token)
        manual_access = Access.of(settings.manual_access)
        if manual_access is not None and not settings.group_statement_key:
            raise RuntimeError("MANUAL_ACCESS needs GROUP_STATEMENT_KEY: without the signed groups nobody could read a manual")
        # `owned` closes exactly what THIS lifespan created, once each, never a test double that
        # later replaced a published name.
        llm_client = HttpxLLMClient(caller_key.client_settings(settings))
        owned.push_async_callback(_close_client, llm_client)
        llm = llm_client
        others: dict[str, ServedModel] = {}
        for name, (label, model_settings) in extra.items():
            client = HttpxLLMClient(caller_key.client_settings(model_settings))
            owned.push_async_callback(_close_client, client)
            others[name] = ServedModel(
                id=name, label=label, settings=model_settings, llm=client,
                tokenizer=build_tokenizer(model_settings, http_sync, check=False),
                settings_digest=answer_settings_digest(model_settings),
                admission=_model_slots(model_settings),
            )
        other_models, model_admission = others, _model_slots(settings)
        model_discovery = None
        if others:
            model_discovery = ModelDiscovery(http_client, [settings, *(item.settings for item in others.values())])
            owned.push_async_callback(_stop_task, asyncio.create_task(model_discovery.run()))
            owned.push_async_callback(_stop_task, asyncio.create_task(_check_count_sources([*others.values()])))

        # No runtime class sniffing: a swapped test double is used as-is (sync via maybe_await).
        # Uncompressed: Qdrant sends a gzip response as a chunked body after headers (~40 ms
        # delayed-ACK stall). Own limits: idle connections expire before Qdrant closes them.
        qdrant_client_inst = new_async_qdrant_client(
            settings,
            limits=httpx2.Limits(
                max_keepalive_connections=settings.http_max_keepalive_connections,
                max_connections=settings.http_max_connections,
                keepalive_expiry=QDRANT_CLIENT_KEEPALIVE_EXPIRY_S,
            ),
            uncompressed=True,
        )
        owned.push_async_callback(_close_client, qdrant_client_inst)
        door = IndexDoor(qdrant_client_inst)
        # Fresh per lifespan so no slot or waiter leaks across lifespans; 0 = unlimited.
        admission = AdmissionController(
            settings.request_max_concurrent,
            settings.request_queue_max,
            settings.request_queue_wait_s,
        )
        body_budget = BodyBudget(settings.request_body_budget_bytes)
        # One gate per process (a test-injected one is kept), invalidated at every startup.
        if serving_gate is None:
            serving_gate = ServingGate(settings.representation_cache_ttl_s)
        else:
            serving_gate.invalidate()
        # Refuse to listen on a known-incompatible RESOLVED generation; an unreachable store starts
        # as unknown and every request still passes the gate (503).
        try:
            generation = await serving_gate.generation(
                door.control(), settings, extraction_rules_version(), fresh=True
            )
        except Exception as exc:  # noqa: BLE001 — exotic transports report unknown
            generation = ServingGeneration(None, "unknown", (type(exc).__name__,))
        if generation.outcome in ("reembed_required", "legacy", "pending"):
            remedy = (
                "this stored data is no longer supported — build the corpus into a new "
                "collection"
                if generation.outcome == "legacy"
                else "re-run ingest with --reingest under these settings to re-embed"
            )
            raise RuntimeError(
                f"agent refuses a {generation.outcome} collection "
                f"{settings.qdrant_collection!r} "
                f"({', '.join(generation.details) or 'no contract'}): "
                f"{remedy}, then restart (never serve queries against incompatible vectors)."
            )
        if generation.outcome in ("record_only_drift", "unknown"):
            log.warning(
                json_log(
                    "lifespan",
                    "representation_not_proven",
                    outcome=generation.outcome,
                    details=",".join(generation.details),
                )
            )
        # OTel tracing only when OTEL_EXPORTER_OTLP_ENDPOINT is set; flushed at lifespan exit.
        global tracer
        tracer = setup_tracing(
            settings.otel_exporter_otlp_endpoint,
            sample_ratio=settings.otel_sample_ratio,
            export_queue_size=settings.otel_export_queue_size,
            export_timeout_ms=settings.otel_export_timeout_ms,
        )
        owned.callback(shutdown_tracing)
        # Process-global Prometheus provider for GET /metrics: pull model, idempotent on re-entry.
        setup_metrics(settings.metrics_enabled)
        set_settings_digests([settings_digest, *(item.settings_digest for item in others.values())])
        owned.callback(set_settings_digests, [])
        # Feedback last in, first out: its bounded drain runs before shared clients close.
        feedback = None
        if settings.feedback_enabled:
            feedback_client = FeedbackClient(settings)
            feedback_client.start()
            owned.push_async_callback(feedback_client.aclose)
            # LIFO: unpublish first, so no late submit lands in a closing queue.
            owned.callback(_unpublish_feedback)
            feedback = feedback_client
        # POST /v1/where-used exists only while NAME_SWEEP_ENABLED is on (agent/where_used.py):
        # unset, every route and response is that of a deployment without it.
        if settings.name_sweep_enabled:
            owned.callback(_remove_route, _add_where_used_route())
        if settings.site_tool_authors():  # POST /v1/site-draft likewise (agent/site_drafts.py)
            owned.callback(_remove_route, _add_site_draft_route())
        yield


app = FastAPI(title="rosetta agent", version="0.1.0", lifespan=lifespan)


class SearchRequest(BoundedRequestText):
    query: str = Field(min_length=1)
    product: str | None = None
    version: str | None = None
    # answer_hit_limit's ceiling, so the evaluation's sibling pool can be as deep as an answer's.
    limit: int = Field(default=8, ge=1, le=100)


class EvidenceSearchHit(SearchHit):
    """A search hit plus the opaque exact-evidence reference.
    `reference` is null when no exact read can be promised for that hit (the
    serving generation has no build binding, or the stored payload cannot form
    a complete envelope); it is never a placeholder."""

    reference: str | None = None


class SearchResponse(BaseModel):
    request_id: str
    query_kind: str
    hits: list[EvidenceSearchHit]
    # Present, and true, only when the question had no vector and its words alone were searched.
    word_search_only: bool = Field(default=False, exclude_if=lambda value: not value)
    # Present, and true, only when the reranker failed and the hits stand in their fused order.
    rerank_failed: bool = Field(default=False, exclude_if=lambda value: not value)

    @field_validator("hits", mode="before")
    @classmethod
    def accept_search_hits(cls, hits):
        """Existing callers can supply the retrieval owner's SearchHit.
        Preserve additive evidence fields when already present."""
        if isinstance(hits, (list, tuple)):
            return [hit.model_dump() if isinstance(hit, SearchHit) else hit for hit in hits]
        return hits


class EvidenceLocation(BaseModel):
    """Stored chunk page span: one-based physical pages, inclusive. Not a
    byte-to-page map (the ingest path does not retain one)."""

    physical_page_start: int
    physical_page_end: int | None
    printed_label: str | None


class AtomicSpan(BaseModel):
    start: int
    end: int


class EvidenceResponse(BaseModel):
    request_id: str
    reference: str
    digest: str
    completeness: str
    build_id: str
    chunk_id: str
    generation_fingerprint: str
    source_revision: str
    source_sha256: str
    doc_id: str
    title: str
    product: str | None
    version: str | None
    heading: str
    chunk_type: str
    text: str
    text_bytes: int
    atomic_spans: list[AtomicSpan] | None
    location: EvidenceLocation


class SourcePages(BaseModel):
    """One-based physical pages, inclusive (the exact-read convention)."""

    first: int
    last: int


class SourceLabels(BaseModel):
    """Printed labels at the span edges; null where no honest label exists."""

    first: str | None
    last: str | None


class SourceItem(BaseModel):
    source_revision: str
    source_sha256: str
    doc_id: str
    title: str
    product: str | None
    version: str | None
    chunk_count: int
    physical_pages: SourcePages
    page_labels: SourceLabels
    indexed_pages: int


class SourcesResponse(BaseModel):
    """One page of the served build's sources. `next_cursor: null` is
    the only end signal; there is no total and no count of omitted sources."""

    request_id: str
    build_id: str
    sources: list[SourceItem]
    next_cursor: str | None


class AnswerRequest(BoundedRequestText):
    query: str = Field(min_length=1)
    product: str | None = None
    version: str | None = None
    splunk_context: str | None = None
    stream: bool = False
    # One served model by its id in the operator's models file; absent, the first of them. An id
    # this deployment does not serve is a fixed 422 (docs/agent.md#served-models).
    model_id: str | None = None
    # None keeps llm_temperature; bounded so bad input is a 422, not an upstream 502.
    temperature: float | None = Field(default=None, ge=0.0, le=2.0, allow_inf_nan=False)


class AnswerResponse(BaseModel):
    request_id: str
    answer: str
    citations: list[str]
    # True when every citation came from bare bracket markers.
    citations_inferred: bool = False
    # 1-based evidence-manifest [n] labels of inferred citations; empty otherwise.
    inferred_indices: list[int] = Field(default_factory=list)
    script: str | None
    script_lang: str | None = None
    # insufficient_evidence | unverified_draft | generation_incomplete | accepted; closed default.
    verification_state: str = "unverified_draft"
    # True whenever a script was extracted: scripts are unvalidated human-review drafts.
    script_review_required: bool = False
    # Excerpts shipped in the final prompt, bounded; see docs/agent.md.
    supplied_evidence: list[SuppliedExcerpt] = Field(default_factory=list)
    evidence_omitted: int = 0
    # Characters of the user's message left out to fit the model window (count only).
    message_omitted_chars: int = 0
    # As on SearchResponse, for any search of the turn.
    word_search_only: bool = Field(default=False, exclude_if=lambda value: not value)
    rerank_failed: bool = Field(default=False, exclude_if=lambda value: not value)


class LeftOut(BaseModel):
    """The user's messages that the docs Pipe left out of a chat that is too long, at a site with several z/OS
    systems (docs/agent.md#several-zos-systems): as they are, oldest first, and whether that is all of them.
    Read for the choice of the system alone: never in a prompt, a search, a record or a log."""

    model_config = ConfigDict(extra="forbid")

    said: list[Annotated[str, Field(max_length=8000)]] = Field(max_length=8000, repr=False)
    complete: StrictBool


class ChatRequest(BoundedRequestText):
    model_config = ConfigDict(extra="forbid")

    messages: list[ChatMessage] = Field(min_length=1)
    model: str | None = None
    # As on AnswerRequest; `model` above selects nothing.
    model_id: str | None = None
    stream: bool = False
    temperature: float | None = Field(default=None, ge=0.0, le=2.0, allow_inf_nan=False)
    max_tokens: int | None = Field(
        default=None,
        description="OpenAI-compat parameter; token limits are managed server-side by the reasoning profile.",
    )
    splunk_context: str | None = None
    product: str | None = None
    version: str | None = None
    # One of LLM_REASONING_EFFORTS, sent verbatim; omitted keeps the configured effort.
    reasoning_effort: ReasoningEffort | None = None
    # Symbolic depth (Settings.reasoning_depth_effort); with reasoning_effort it is a 422.
    reasoning_depth: ReasoningDepth | None = None
    # An answer level (docs/agent.md#answer-levels, /v1/chat* only): the deployment decides the
    # model, the effort and the modes behind it, so a request that names one names none of those. With
    # a menu (docs/agent.md#model-menu) it may name the model, whose own level it then is.
    level: Literal["low", "medium", "high"] | None = None
    # Research mode opt-in (ADR-0013, /v1/chat* only); null is absent; any boolean while
    # RESEARCH_MODE_ENABLED is off is a 422 before retrieval.
    research_mode: StrictBool | None = None
    # Tool-directed research opt-in (ADR-0017, streaming /v1/chat* only); null is absent. Any
    # boolean is the same fixed 422 while the mode is off or the request lacks the docs
    # Pipe's secret and audit tag.
    tool_research: StrictBool | None = None
    # State of play opt-in (docs/agent.md#state-of-play, streaming /v1/chat* only); absent is
    # an ordinary turn, an explicit null the fixed 422 a body without the field had for it, and
    # any boolean while STATE_OF_PLAY_ENABLED is off a 422 before any model call.
    state_of_play: StrictBool | None = None
    # A temporary chat's turn, stated by the docs Pipe (docs/agent.md#temporary-chats): never
    # recorded. Null and false are absent.
    temporary_chat: StrictBool | None = None
    left_out: LeftOut | None = None
    # Validated images of the latest user message; a content list is a 422 with images off.
    _images: tuple[TurnImage, ...] = PrivateAttr(default=())
    # The chat with its summary applied (docs/agent.md#chat-auto-compact).
    _history: chat_compact.History = PrivateAttr(default=chat_compact.History([]))
    _origin: ChatOrigin | None = PrivateAttr(default=None)

    @field_validator("state_of_play", mode="before")
    @classmethod
    def _state_of_play_not_null(cls, value: object) -> object:
        if value is None:
            raise ValueError("state_of_play must be a boolean")
        return value

    @model_validator(mode="wrap")
    @classmethod
    def _split_images(cls, data: object, handler):
        named = named_settings(data.get("model_id"), data.get("level")) if isinstance(data, dict) else settings
        normalised, images = split_chat_images(data, named)
        model = handler(normalised)
        model._images = images
        return model

    @property
    def images(self) -> tuple[TurnImage, ...]:
        return self._images

    @property
    def history(self) -> chat_compact.History:
        return self._history

    def said_before(self) -> tuple[str | None, ...]:
        """What is known of the user's messages that are no longer in `messages`, oldest first, for the choice
        of a z/OS system (`zos_systems.choose`): the summary's own line, then those the docs
        Pipe left out. None stands for messages of which nothing is known."""
        summary = self._history.summary
        return (*(() if summary is None else (from_summary(chat_compact.split_text(summary)[1].system),)),
                *(() if self.left_out is None else (*(() if self.left_out.complete else (None,)), *self.left_out.said)))

    @property
    def origin(self) -> ChatOrigin | None:
        return self._origin

    @model_validator(mode="after")
    def _one_effort_selector(self) -> ChatRequest:
        if self.reasoning_depth is not None and self.reasoning_effort is not None:
            raise ValueError("reasoning_depth and reasoning_effort are exclusive")
        if self.level is not None and any(
                own is not None for own in (self.reasoning_depth, self.reasoning_effort,
                                            None if answer_menu else self.model_id,
                                            self.research_mode, self.tool_research)):
            raise ValueError("level is exclusive with the fields it decides")
        return self

    @model_validator(mode="after")
    def _agent_lines_left_out(self) -> ChatRequest:
        # Before any reader of the history: no prompt is built from the agent's own fixed
        # lines a client sends back (docs/agent.md#length-recovery), a summary block included;
        # a state of play reads the whole chat, so it keeps the messages a summary covers.
        at = 0 if self.state_of_play else named_settings(self.model_id, self.level).chat_compact_at_tokens
        self._history = chat_compact.read_history(self.messages, at=at)
        if settings.feedback_replay_enabled:
            self._origin = chat_origin(self.messages, self._history.summary)
        self.messages = client_history(self._history.messages)
        return self


class ChatMessageResponse(BaseModel):
    role: str = "assistant"
    content: str


class ChatCompletionChoice(BaseModel):
    index: int = 0
    message: ChatMessageResponse
    finish_reason: str = "stop"


class ChatCompletionsResponse(BaseModel):
    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: list[ChatCompletionChoice]
    usage: TokenUsage = Field(default_factory=TokenUsage)
    citations: list[str] = Field(default_factory=list)
    citations_inferred: bool = False
    inferred_indices: list[int] = Field(default_factory=list)
    # Serialized by each hit's own type, so a neighbour hit keeps its
    # `neighbour_of`, as the stream's `final` does.
    hits: list[SerializeAsAny[SearchHit]] = Field(default_factory=list)
    verification_state: str = "unverified_draft"
    script: str | None = None
    script_lang: str | None = None
    script_review_required: bool = False
    # Same meaning as on AnswerResponse.
    supplied_evidence: list[SuppliedExcerpt] = Field(default_factory=list)
    evidence_omitted: int = 0
    message_omitted_chars: int = 0
    word_search_only: bool = Field(default=False, exclude_if=lambda value: not value)
    rerank_failed: bool = Field(default=False, exclude_if=lambda value: not value)


class HealthzResponse(BaseModel):
    status: str = "ok"
    qdrant: bool
    embed: bool | None = None
    # compatible | record_only_drift | empty read ok (empty is bootstrap: ready, not servable);
    # any other state is degraded (smoke.sh fails closed). Live per-scrape signal.
    representation: str | None = None
    # None when rerank is disabled, else whether the 1x1 score probe answered; false never degrades.
    rerank: bool | None = None
    # Several models only: each one's state in the endpoint's model list (served_models.py).
    # A report; it never degrades.
    models: dict[str, str] | None = Field(default=None, exclude_if=lambda value: value is None)
    # Live tools only: how many the pod offers of those listed, and why not all (`LiveTools.facts`). A report too.
    live_tools: dict[str, Any] | None = Field(default=None, exclude_if=lambda value: value is None)
    # Fixed text while the served build carries a retirement tombstone; never degrades.
    # Absent otherwise, so the ordinary body keeps its shape.
    serving_warning: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ErrorEnvelope(BaseModel):
    code: str
    message: str


class RequestBodyDeadline(Exception):
    """The request deadline expired while a non-chat body was still being
    read. Raised from the counting receive; no text."""


class RequestBodyTooLarge(Exception):
    """A body without a declared length streamed past REQUEST_MAX_BODY_BYTES.
    Raised from the counting receive; never carries text."""


def _too_large_body_message(limit: int) -> str:
    return f"request body exceeds the {limit}-byte limit"


# Routes taking the body budget in the handler after admission; others take it in middleware.
_ADMIT_FIRST_BODY_PATHS = frozenset({"/v1/chat", "/v1/chat/completions"})
_BODYLESS_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class _BodyGate:
    """One request's body accounting: declared length (None reserves the cap), lease, bytes read."""

    __slots__ = ("charge", "lease", "received", "refusal")

    def __init__(self, declared: int | None, cap: int) -> None:
        self.charge = cap if declared is None else declared
        self.lease: BodyLease | None = None
        self.received = 0
        # (status, code, message, log reason) set when the middleware refuses mid-read.
        self.refusal: tuple[int, str, str, str] | None = None

    async def take(self) -> None:
        """Reserve this body's bytes within REQUEST_QUEUE_WAIT_S, else raise AdmissionRejected.
        Reads the module globals per request (lifespan and tests replace them)."""
        if self.lease is None:
            self.lease = await body_budget.acquire(self.charge, settings.request_queue_wait_s)

    def release(self) -> None:
        lease, self.lease = self.lease, None
        if lease is not None:
            lease.release()


def _declared_body(headers) -> tuple[bool, int | None]:
    """(has a body, declared length): a body needs Content-Length > 0 or Transfer-Encoding;
    an unparsable length counts as undeclared."""
    length: int | None = None
    chunked = False
    for name, value in headers:
        if name == b"content-length":
            try:
                length = int(value)
            except ValueError:
                chunked = True
        elif name == b"transfer-encoding":
            chunked = True
    if chunked:
        return True, None
    return bool(length), length


async def _refuse_body(scope, send, status: int, code: str, message: str, reason: str,
                       headers: dict[str, str] | None = None) -> None:
    """Send a fixed envelope from the middleware with the one RED record. The connection stays open
    (uvicorn discards the rest of the body): closing with unread data would reset the client."""
    request = Request(scope)
    request_id = getattr(request.state, "request_id", "unknown")
    log.warning(json_log(request_id, "request_body", outcome=code, reason=reason,
                         budget_in_use=body_budget.in_use, budget_waiting=body_budget.waiting))
    _record_handler_error(request, code, body_refusal=True)
    response = JSONResponse(
        status_code=status,
        content=ErrorEnvelope(code=code, message=message).model_dump(),
        headers=headers,
    )
    await response(scope, _no_receive, send)


async def _no_receive():  # pragma: no cover - buffered responses never receive
    return {"type": "http.disconnect"}


def _body_read_until(scope) -> float | None:
    """End of a non-chat body read: the request deadline from arrival, so a stalled upload cannot
    hold budget bytes past it (/v1/chat* reads inside its handler). None without a deadline."""
    if scope["path"] in _ADMIT_FIRST_BODY_PATHS or settings.request_deadline_s <= 0:
        return None
    arrived = scope.get("state", {}).get("started", time.monotonic())
    return arrived + settings.request_deadline_s


class RequestBodyMiddleware:
    """Bound request-body memory before any parse: an over-cap body gets the fixed 413; every body
    holds per-replica budget bytes (waiting unread up to REQUEST_QUEUE_WAIT_S, then 503) until its
    response ends. `/v1/chat*` takes the budget in its handler; stalled reads end at the deadline."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in _BODYLESS_METHODS:
            await self.app(scope, receive, send)
            return
        has_body, declared = _declared_body(scope["headers"])
        if not has_body:
            await self.app(scope, receive, send)
            return
        cap = settings.request_max_body_bytes
        too_large = (413, "invalid_request", _too_large_body_message(cap), "too_large")
        if declared is not None and declared > cap:
            await _refuse_body(scope, send, *too_large)
            return
        gate = _BodyGate(declared, cap)
        scope.setdefault("state", {})["body_gate"] = gate
        try:
            if scope["path"] not in _ADMIT_FIRST_BODY_PATHS:
                try:
                    await gate.take()
                except AdmissionRejected:
                    await _refuse_body(scope, send, 503, "overloaded", _OVERLOADED,
                                       "body_budget", {"Retry-After": "1"})
                    return
            started = False
            read_until = _body_read_until(scope)

            body_done = False

            async def counted_receive():
                nonlocal body_done
                await gate.take()
                if read_until is None or body_done:
                    # After the last body message a receive only awaits disconnect: never bounded.
                    message = await receive()
                else:
                    try:
                        message = await asyncio.wait_for(receive(), max(read_until - time.monotonic(), 0.0))
                    except TimeoutError:
                        gate.refusal = (504, "deadline_exceeded", _DEADLINE_EXCEEDED, "body_deadline")
                        raise RequestBodyDeadline from None
                if message["type"] == "http.request":
                    gate.received += len(message.get("body", b""))
                    if gate.received > gate.charge:
                        gate.refusal = too_large
                        raise RequestBodyTooLarge
                    body_done = not message.get("more_body", False)
                return message

            async def guarded_send(message):
                nonlocal started
                if gate.refusal is not None and not started:
                    return  # the framework's reaction to the refusal is replaced below
                if message["type"] == "http.response.start":
                    started = True
                await send(message)

            await self.app(scope, counted_receive, guarded_send)
            if gate.refusal is not None and not started:
                await _refuse_body(scope, send, *gate.refusal)
        finally:
            gate.release()


class RequestIdentityMiddleware:
    """Attach correlation state without a response-body queue, so stream deadlines and cleanup
    include receiver backpressure."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            state = scope.setdefault("state", {})
            state["request_id"] = uuid.uuid4().hex[:12]
            state["started"] = time.monotonic()
            # The turn record (agent/turn_record.py), current for everything this request runs;
            # a turn's owner writes it once, at its end (_RequestSpan.end).
            with turn_record.bound(state["request_id"], state["started"]) as record:
                state["turn_record"] = record
                if settings.caller_model_keys_enabled:
                    with caller_key.bound(scope):
                        await self.app(scope, receive, send)
                else:
                    await self.app(scope, receive, send)
            return
        await self.app(scope, receive, send)


# Identity is outermost (added last), so body-middleware refusals carry the request id.
app.add_middleware(RequestBodyMiddleware)
app.add_middleware(RequestIdentityMiddleware)


_framework_openapi = app.openapi


def _openapi_with_chat_body() -> dict:
    """The framework schema plus the /v1/chat* body, which those handlers validate themselves;
    generated by FastAPI from a probe app, so it matches a real body parameter."""
    if app.openapi_schema is not None:
        return app.openapi_schema
    spec = _framework_openapi()
    probe = FastAPI()

    @probe.post("/chat")
    async def _probe_chat(req: ChatRequest) -> None:  # pragma: no cover - schema only
        return None

    probe_spec = probe.openapi()
    probe_operation = probe_spec["paths"]["/chat"]["post"]
    spec.setdefault("components", {}).setdefault("schemas", {}).update(probe_spec["components"]["schemas"])
    for path in _ADMIT_FIRST_BODY_PATHS:
        operation = spec["paths"][path]["post"]
        operation["requestBody"] = copy.deepcopy(probe_operation["requestBody"])
        operation["responses"].setdefault("422", copy.deepcopy(probe_operation["responses"]["422"]))
    return spec


app.openapi = _openapi_with_chat_body  # type: ignore[method-assign]


def _record_handler_error(request: Request, code: str, *, body_refusal: bool = False) -> None:
    """RED outcome for every error-handler response, once per request: non-product paths and
    endpoints that already recorded are skipped."""
    recorded = _recorded(request)
    if recorded.red:
        return
    # A body refused mid-read: the middleware's envelope replaces the framework's.
    gate = getattr(request.state, "body_gate", None)
    if gate is not None and gate.refusal is not None and not body_refusal:
        return
    # getattr: synthetic requests (tests) carry no URL; telemetry then skips.
    url = getattr(request, "url", None)
    path = getattr(url, "path", "") if url is not None else ""
    endpoint = endpoint_for_path(path)
    if endpoint is None:
        return
    started = getattr(request.state, "started", None)
    elapsed = time.monotonic() - started if started is not None else 0.0
    recorded.red, recorded.outcome = True, code
    record_request(endpoint, code, elapsed_s=elapsed)


def _record_endpoint(
    request: Request,
    endpoint: str,
    outcome: str,
    started: float,
    *,
    query_class: str = "unknown",
    hits: int | None = None,
    ttft_ms: int | None = None,
    llm_model: str | None = None,
    verification_state: str | None = None,
) -> None:
    """RED record for endpoint-leg outcomes; marks the request so the error handler does not
    double-count the AppError that follows."""
    recorded = _recorded(request)
    if recorded.red:
        return
    recorded.red, recorded.outcome = True, outcome
    recorded.verification_state = verification_state
    record_request(
        endpoint,
        outcome,
        query_class=query_class,
        elapsed_s=time.monotonic() - started,
        hits=hits,
        ttft_ms=ttft_ms,
        llm_model=llm_model,
        verification_state=verification_state,
    )


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    _record_handler_error(request, exc.code)
    return JSONResponse(
        status_code=exc.status,
        content=ErrorEnvelope(code=exc.code, message=exc.message).model_dump(),
        headers=exc.headers,
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    # Fixed message: exc.detail comes from framework internals and must never reach a client.
    if exc.status_code == 400:
        # Starlette's body-parse failure (invalid UTF-8): same fixed envelope, never `detail`.
        _record_handler_error(request, "invalid_request")
        return JSONResponse(
            status_code=422,
            content=ErrorEnvelope(
                code="invalid_request", message="request body failed validation"
            ).model_dump(),
        )
    _record_handler_error(request, "http_error")
    return JSONResponse(
        status_code=exc.status_code,
        content=ErrorEnvelope(code="http_error", message="request failed").model_dump(),
    )


def _validation_refusal(errors) -> tuple[str, str]:
    """(code, message) of a body-validation failure, shared by the framework handler and /v1/chat*;
    messages state configured limits only, never input text."""
    for error in errors:
        cause = (error.get("ctx") or {}).get("error")
        if isinstance(cause, RequestTooLarge):
            return "invalid_request", too_large_message(cause.limit)
        if isinstance(cause, UnsupportedImage):
            return UNSUPPORTED_IMAGE_CODE, cause.message
    return "invalid_request", "request body failed validation"


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    code, message = _validation_refusal(exc.errors())
    _record_handler_error(request, code)
    return JSONResponse(
        status_code=422,
        content=ErrorEnvelope(code=code, message=message).model_dump(),
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    # Full trace stays in server logs; the client never sees internals.
    _record_handler_error(request, "internal")
    span = trace.get_current_span()
    if span is not None and span.is_recording():
        _span_error(span, exc)
    request_id = getattr(request.state, "request_id", "unknown")
    if not _recorded(request).failure_logged:
        log.exception(json_log(request_id, "unhandled", error=error_type(exc)))
    return JSONResponse(
        status_code=500,
        content=ErrorEnvelope(code="internal", message="internal error").model_dump(),
    )


# Router 404/405 raise Starlette's HTTPException, missed by the FastAPI handler: key by status.
@app.exception_handler(404)
async def not_found_handler(request: Request, _exc: Exception) -> JSONResponse:
    _record_handler_error(request, "not_found")
    return JSONResponse(
        status_code=404, content=ErrorEnvelope(code="not_found", message="not found").model_dump()
    )


@app.exception_handler(405)
async def method_not_allowed_handler(request: Request, _exc: Exception) -> JSONResponse:
    _record_handler_error(request, "method_not_allowed")
    return JSONResponse(
        status_code=405,
        content=ErrorEnvelope(code="method_not_allowed", message="method not allowed").model_dump(),
    )


@app.get("/metrics")
async def metrics() -> Response:
    """Prometheus text exposition for UWM scrapes. Opt-in via
    Settings.metrics_enabled — disabled serves the stable 404 envelope, so
    scanners learn nothing about the process. Scrape failures are a fixed
    503; upstream text never reaches the client body. No trace span: scrapes
    must not pollute request traces."""
    if not settings.metrics_enabled:
        raise AppError(404, "not_found", "not found")
    try:
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

        body = generate_latest()
    except Exception as exc:
        log.warning(json_log("metrics", "scrape_failed", error=error_type(exc)))
        raise AppError(503, "metrics_unavailable", "metrics are not available") from exc
    return Response(content=body, media_type=CONTENT_TYPE_LATEST)


async def probe_rerank_health() -> bool:
    """Rerank-leg readiness via the startup 1x1 score probe, off-loop, bounded by its timeout.
    Both outcomes are cached for health_rerank_ttl_s so a kubelet tick is not a GPU request."""
    global rerank_health
    now = time.monotonic()
    cached = rerank_health
    if cached is not None and now - cached[0] < settings.health_rerank_ttl_s:
        return cached[1]
    assert reranker is not None
    try:
        error = await asyncio.wait_for(
            asyncio.to_thread(probe_reranker, reranker), settings.health_rerank_timeout_s
        )
    except Exception as exc:  # noqa: BLE001 — TimeoutError included
        error = type(exc).__name__
    if error is not None:
        log.warning(json_log("healthz", "health", rerank_error=error))
    rerank_health = (time.monotonic(), error is None)
    return error is None


# Served on purpose (serve and signal); the recovery is the disposal runbook's.
_SERVING_BUILD_TOMBSTONED = (
    "serving_build_tombstoned: the serving alias names a build that data disposal "
    "tombstoned; recovery: docs/ingest.md#tombstoned-serving-build"
)


async def _ping_embed() -> tuple[bool, bool]:
    """(the embedding endpoint answered the ping, the agent can serve without it). The second is
    true only with WORD_SEARCH_FALLBACK_ENABLED and an endpoint that is away: a question is then
    searched by its words, and taking the pod out of service would leave nobody to do it. While a
    slow failure is remembered the endpoint is not asked, so the probe answers at once. The ping then
    has one limit for all its connect attempts and the reply, inside the one of /healthz; a ping
    that /healthz itself cuts is remembered too, so the next probe finds the pod ready."""
    if word_fallback is not None and not word_fallback.may_ask():
        return False, True
    started = time.monotonic()
    unavailable = False
    try:
        async with asyncio.timeout(None if word_fallback is None else settings.health_embed_timeout_s):
            resp = await http.post(
                f"{(settings.embed_base_url or '').rstrip('/')}/embeddings",
                json={"model": settings.embed_model, "input": ["ping"]},
                timeout=(settings.health_embed_timeout_s if word_fallback is None
                         else question_timeout(settings)),
                headers=bearer_auth_headers(settings.embed_api_key),
            )
        answered = resp.status_code == 200
        unavailable = resp.status_code in UNAVAILABLE_STATUS
    except asyncio.CancelledError:
        if word_fallback is not None:
            word_fallback.ended(started, unavailable=True)
        raise
    except Exception as exc:  # noqa: BLE001
        answered, unavailable = False, isinstance(exc, TimeoutError) or is_unavailable(exc)
        log.warning(json_log("healthz", "health", embed_error=error_type(exc)))
    if word_fallback is None:
        return answered, False
    word_fallback.ended(started, unavailable=unavailable)
    return answered, unavailable


async def evaluate_healthz() -> tuple[HealthzResponse, int]:
    """Readiness for GET /healthz: (body, status). Degraded is non-2xx since
    Kubernetes probes treat 200-399 as success; `empty` stays ready so deploy can precede ingest."""
    qdrant_ok = False
    embed_ok: bool | None = None
    words_serve = False
    try:
        base = settings.qdrant_url.rstrip("/")
        # Pooled async client only (a sync GET would stall the loop); each scrape opens and closes
        # its own connection, so none idles in the shared pool.
        resp = await http.get(
            f"{base}/readyz",
            timeout=settings.health_qdrant_timeout_s,
            headers={"Connection": "close"},
        )
        qdrant_ok = resp.status_code == 200 and resp.text.strip().lower() == "all shards are ready"
        if not qdrant_ok:
            # Upstream bodies stay out of logs and client bodies; the status code is the diagnosis.
            log.warning(json_log("healthz", "health", qdrant_status=resp.status_code))
    except Exception as exc:
        log.warning(json_log("healthz", "health", error=error_type(exc)))
        raise AppError(503, "qdrant_unready", "qdrant is not ready") from exc

    if settings.embed_base_url and settings.embed_model:
        embed_ok, words_serve = await _ping_embed()

    # Uncached: probes must see an alias rollback or a degraded contract immediately.
    representation = "unknown"
    serving_warning: str | None = None
    try:
        assert serving_gate is not None, "lifespan must initialize the serving gate"
        generation = await serving_gate.generation(
            door.control(), settings, extraction_rules_version(), fresh=True
        )
        representation = generation.outcome
        if generation.servable and generation.retirement is not None:
            serving_warning = _SERVING_BUILD_TOMBSTONED
    except Exception as exc:  # noqa: BLE001 — exotic doubles report unknown
        log.warning(json_log("healthz", "health", representation_error=type(exc).__name__))

    # A search whose reranker fails is answered from its fused order, so a down leg is shown here
    # and never takes the pod out of service (docs/retrieval.md section 6).
    rerank_ok: bool | None = None
    if settings.rerank_enabled and reranker is not None:
        rerank_ok = await probe_rerank_health()

    representation_ok = representation in ("compatible", "record_only_drift", "empty")
    status = (
        "ok"
        if qdrant_ok and (embed_ok is not False or words_serve) and representation_ok
        else "degraded"
    )
    return (
        HealthzResponse(
            status=status,
            qdrant=qdrant_ok,
            embed=embed_ok,
            representation=representation,
            rerank=rerank_ok,
            serving_warning=serving_warning,
            models=None if model_discovery is None else dict(model_discovery.states),
            live_tools=live_facts,
        ),
        200 if status == "ok" else 503,
    )


# All legs of one /healthz together; below the readiness probe's timeoutSeconds (12, the chart's).
HEALTHZ_TIMEOUT_S = 11.0


@app.get("/healthz", response_model=HealthzResponse)
async def healthz(response: Response) -> HealthzResponse:
    try:
        async with asyncio.timeout(HEALTHZ_TIMEOUT_S):
            body, code = await evaluate_healthz()
    except TimeoutError as exc:
        log.warning(json_log("healthz", "health", error=error_type(exc)))
        raise AppError(503, "health_timeout", "the readiness check took too long") from exc
    response.status_code = code
    return body


@app.get("/livez")
async def livez() -> dict[str, str]:
    """Process liveness: always 200 while the event loop is
    serving. Data-serving readiness lives in /healthz — a non-servable
    generation must never restart an otherwise healthy process, so the
    livenessProbe points here and the readinessProbe at /healthz."""
    return {"status": "alive"}


@app.post("/v1/search", response_model=SearchResponse)
async def v1_search(request: Request, req: SearchRequest, response: Response) -> SearchResponse:
    request_id = request.state.request_id
    started = time.monotonic()
    root_span = start_span(
        tracer,
        "v1.search",
        context=parent_context(request.headers),
        kind=SpanKind.SERVER,
        attributes={"http.request_id": request_id, "rag.limit": req.limit},
    )
    with _request_span(request, root_span, "search", started) as owner:
        await _admit(owner)
        return await _within_deadline(owner, _search_response(req, response, owner))


async def _search_response(req, response, owner):
    request = owner.request
    root_span = owner.span
    request_id = request.state.request_id
    started = owner.started
    _require_query_length(request_id, req.query)
    goal = UserGroups(cause="absent") if manual_access is None else goal_statements.of(
        request.headers.raw, request.url.path, await request.body(), waited_s=time.monotonic() - started)
    scope = await _caller_scope(request) if goal.cause else _scope_of(request, goal)
    rsc = resources(scope=scope)
    generation = await serving_generation()
    bound = bound_settings(generation, settings)
    with use_span(root_span, end_on_exit=False):
        try:
            found = await rsc.retrieve(
                req.query, product=req.product, version=req.version,
                settings=bound, limit=req.limit,
            )
            hits, kind, timings = found.hits, found.kind, found.timings
            # The worker keeps what a goal has read, and with it the labels: who may read that is asked again whenever somebody looks.
            labels = None if goal.cause else {(point.payload or {})[ACCESS_LABEL] for point in await rsc.passages.retrieve(
                bound.qdrant_collection, [hit.chunk_id for hit in hits], with_payload=[ACCESS_LABEL])}
        except Exception as exc:
            refused = _embed_input_refusal(owner, "search", exc)
            if refused is not None:
                raise refused from exc
            _span_error(root_span, exc)
            _record_endpoint(request, "search", "upstream_error", started)
            log.error(json_log(request_id, "search", error=error_type(exc)))
            raise AppError(502, "upstream_error", "retrieval failed") from exc
        root_span.set_attributes({"rag.query_kind": kind, "rag.hits": len(hits)})
        limited = _limited_fields(timings)
        log.info(
            json_log(
                request_id,
                "search",
                query_kind=kind,
                hits=len(hits),
                embed_ms=timings.get("embed_ms"),
                qdrant_ms=timings.get("qdrant_ms"),
                rerank_ms=timings.get("rerank_ms"),
                elapsed_ms=int((time.monotonic() - started) * 1000),
                **limited,
            )
        )
    timing_parts = _timing_parts(timings)
    if timing_parts:
        response.headers["Server-Timing"] = ", ".join(timing_parts)
    references = await _mint_references(request_id, generation, hits, scope)
    _record_endpoint(request, "search", _answered_outcome(timings), started, query_class=kind, hits=len(hits))
    answer = SearchResponse(
        request_id=request_id,
        query_kind=kind,
        hits=[
            EvidenceSearchHit(**hit.model_dump(), reference=references.get(hit.chunk_id))
            for hit in hits
        ],
        **limited,
    )
    return answer if labels is None else JSONResponse({**answer.model_dump(mode="json"), "labels": sorted(labels)})


async def v1_where_used(request: Request, req: WhereUsedRequest) -> WhereUsedResponse:
    """Every stored chunk that holds one exact name, grouped, with the coverage line
    (agent/where_used.py): no model, embed or rerank call. Added by the lifespan only while
    NAME_SWEEP_ENABLED is on; logs and spans carry counts, never the name or text."""
    request_id = request.state.request_id
    started = time.monotonic()
    root_span = start_span(
        tracer,
        "v1.where_used",
        context=parent_context(request.headers),
        kind=SpanKind.SERVER,
        attributes={"http.request_id": request_id},
    )
    with _request_span(request, root_span, "where_used", started) as owner:
        await _admit(owner)
        return await _within_deadline(owner, _where_used_response(owner, req))


async def _where_used_response(owner, req):
    request_id, started = owner.request.state.request_id, owner.started
    passages = door.passages(await _caller_scope(owner.request))
    physical = bound_settings(await serving_generation(), settings).qdrant_collection
    index = await where_used.phrase_index_state(door.control(), physical)
    if index == "unreadable":
        log.warning(json_log(request_id, "where_used", outcome="index_unreadable"))
        raise AppError(503, where_used.UNREADABLE_INDEX_CODE, where_used.UNREADABLE_INDEX_MESSAGE)
    if index != "present":
        log.warning(json_log(request_id, "where_used", outcome="no_phrase_index", index=index))
        raise AppError(422, where_used.NO_INDEX_CODE, where_used.NO_INDEX_MESSAGE)
    try:
        result = await name_sweep(
            passages, physical, req.name, where_used.sweep_limits(settings),
            scope=sweep_scope(req.product, req.version, req.doc_id),
            prefixes=where_used.sweep_prefixes(settings),
        )
    except Exception as exc:
        _span_error(owner.span, exc)
        log.error(json_log(request_id, "where_used", error=error_type(exc)))
        raise AppError(502, "upstream_error", "retrieval failed") from exc
    owner.span.set_attributes({"rag.where_used.chunks": result.chunks, "rag.where_used.cut": result.cut})
    log.info(
        json_log(
            request_id,
            "where_used",
            outcome="ok",
            chunks=result.chunks,
            groups=len(result.groups),
            documents=result.documents,
            candidates=result.candidates,
            pages=result.pages,
            cut=result.cut,
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
    )
    return where_used.response(request_id, result, limited=passages.scope.limited)


def _add_where_used_route() -> BaseRoute:
    app.router.add_api_route(
        where_used.PATH, v1_where_used, methods=["POST"], response_model=WhereUsedResponse,
        include_in_schema=False,
    )
    return app.router.routes[-1]


async def v1_site_draft(request: Request) -> JSONResponse:
    """One call of a site's tool that is not live, for its author (agent/site_drafts.py): the loop of a question makes it, and no
    model is asked. Added by the lifespan only while the operator names authors; no log has a text, an argument or a read of it."""
    started = time.monotonic()
    root_span = start_span(tracer, "v1.site_draft", context=parent_context(request.headers), kind=SpanKind.SERVER,
                           attributes={"http.request_id": request.state.request_id})
    with _request_span(request, root_span, "site_draft", started) as owner:
        await _admit(owner)
        return await _within_deadline(owner, _site_draft_response(owner))


async def _site_draft_response(owner: _RequestSpan) -> JSONResponse:
    request, request_id = owner.request, owner.request.state.request_id
    body = bytearray(await request.body())
    found = _user_groups(request, body)
    groups, scope = found.names, _scope_of(request, found)
    if manual_access is not None:
        scope = manual_access.shared(scope)  # the answer becomes a case file, which others read
    # The tag that the reads of a question are audited with, and the proof that the docs Pipe sent this.
    tag = entry_tag("tool_research", settings, request.headers.raw)
    if tag is None or site_runner is None or settings.site_tool_authors().isdisjoint(groups):
        log.info(json_log(request_id, "tool_permission", outcome="refused", source="site_draft",
                          reason="not_from_the_pipe" if tag is None else "not_in_group" if groups else "no_groups", audit_tag=tag))
        raise AppError(403, *site_drafts.NO_AUTHOR)
    asked = await asyncio.to_thread(site_drafts.asked_of, bytes(body))
    if asked is None:
        raise AppError(422, "invalid_request", "request body failed validation")
    with draft_quota.one(tag) as refused:
        if refused is not None:
            raise AppError(429, *refused)
        if settings.tool_research_deadline_s > 0:
            owner.rebound(settings.tool_research_deadline_s)
        draft = site_drafts.Draft(site_runner, asked)
        try:
            problems = await draft.look()
        except RunnerError as fault:
            log.warning(json_log(request_id, "site_draft", outcome="not_tried", reason=fault.code, audit_tag=tag))
            raise AppError(503, *site_drafts.NOT_TRIED) from None
        if problems:
            log.info(json_log(request_id, "site_draft", tool=asked.name, outcome="problems", problems=len(problems), audit_tag=tag))
            return JSONResponse({"tool": asked.name, "problems": problems})
        seen, why = await _try_draft(owner, draft, groups, tag, scope)
        told = await asyncio.to_thread(draft.answer, seen, why)
        log.info(json_log(request_id, "site_draft", tool=asked.name, version=told["version"], outcome="refused" if seen is None else seen.outcome,
                          code=None if seen is None else seen.code, reads=0 if seen is None else len(seen.rests), audit_tag=tag))
        return JSONResponse(told)


async def _try_draft(
    owner: _RequestSpan, draft: site_drafts.Draft, groups: frozenset[str], tag: str, scope: Scope,
) -> tuple[SiteToolObservation | None, str]:
    """What the one call came to, or why there was none: as a question of its author to the first model that has this one call."""
    assert draft.tool is not None
    catalogue, clients = _mode_catalogue(owner, _model_catalogue(None), groups, tag), _live_clients()
    if why := draft.why_not(catalogue, clients.offers):
        return None, why
    own, build = settings, None
    if "manuals_search" in draft.tool.form["reads"]:
        own, build = await serving_settings(None)
    owner.said = (draft.asked.said,)
    facts = TurnFacts(
        model=None, groups=groups, key_class=None, build=build, question=draft.asked.said, chat=None, origin=None, observed_before=None,
        tools=_ToolEntry(tag=tag, research=True, catalogue=catalogue, live_refused=False, clients=clients), level=None, research_mode=False)
    core_input = AnswerCoreInput(query=draft.asked.said, searched_texts=(draft.asked.said,), hits=[], tool_research=True)
    await _attach_tool_research(owner, core_input, facts, replace(core_deps(resources(scope=scope)), settings=own, lookup=None), draft=draft)
    seen = next((one for one in core_input.tool_ledger.observations if isinstance(one, SiteToolObservation)), None) if core_input.tool_ledger else None
    return seen, "" if seen is not None else "its arguments hold a text that Rosetta takes no question with"


def _add_site_draft_route() -> BaseRoute:
    app.router.add_api_route(site_drafts.PATH, v1_site_draft, methods=["POST"], response_model=None, include_in_schema=False)
    return app.router.routes[-1]


def _remove_route(route: BaseRoute) -> None:
    with contextlib.suppress(ValueError):
        app.router.routes.remove(route)


def evidence_service(scope: Scope) -> EvidenceService:
    """The exact-evidence service, built at call time so seams swap as for core_deps()."""
    return EvidenceService(door, scope, settings, evidence_access)


async def _mint_references(
    request_id: str, generation: ServingGeneration, hits: list[SearchHit], scope: Scope,
) -> dict[str, str]:
    """Best-effort exact-read references for served hits; a fault yields `reference: null`."""
    try:
        return await evidence_service(scope).mint_references(generation, [h.chunk_id for h in hits])
    except Exception as exc:  # noqa: BLE001
        log.warning(json_log(request_id, "evidence_mint", error=error_type(exc)))
        return {}


@app.get("/v1/evidence/{reference}", response_model=EvidenceResponse)
async def v1_evidence(
    request: Request,
    reference: str,
    max_bytes: int | None = Query(default=None, ge=1, le=1048576),
    product: str | None = None,
    version: str | None = None,
) -> EvidenceResponse:
    """Exact stored evidence for one cited chunk: no model, embed, rerank or
    search call; read-only storage access (docs/evidence-contract.md)."""
    request_id = request.state.request_id
    started = time.monotonic()
    root_span = start_span(
        tracer,
        "v1.evidence",
        context=parent_context(request.headers),
        kind=SpanKind.SERVER,
        attributes={"http.request_id": request_id},
    )
    with _request_span(request, root_span, "evidence", started) as owner:
        await _admit(owner)
        return await _within_deadline(
            owner, _evidence_response(owner, reference, max_bytes, product, version)
        )


async def _evidence_response(owner, reference, max_bytes, product, version):
    request = owner.request
    request_id, started = owner.request.state.request_id, owner.started
    service = evidence_service(await _caller_scope(request))
    try:
        evidence = await service.read_evidence(
            TrustedCaller(), reference, max_bytes=max_bytes, product=product, version=version,
        )
    except EvidenceFailure as exc:
        status, code, message = PUBLIC_FAILURES[exc.kind]
        log.warning(json_log(request_id, "evidence", outcome=code, reason=exc.reason))
        _record_endpoint(request, "evidence", code, started)
        raise AppError(status, code, message) from exc
    log.info(json_log(request_id, "evidence", outcome="ok", text_bytes=evidence.text_bytes))
    _record_endpoint(request, "evidence", "ok", started)
    return EvidenceResponse(
        request_id=request_id,
        reference=evidence.reference,
        digest=evidence.digest,
        completeness="complete",
        build_id=evidence.build_id,
        chunk_id=evidence.chunk_id,
        generation_fingerprint=evidence.generation_fingerprint,
        source_revision=evidence.source_revision,
        source_sha256=evidence.source_sha256,
        doc_id=evidence.doc_id,
        title=evidence.title,
        product=evidence.product,
        version=evidence.version,
        heading=evidence.heading_path,
        chunk_type=evidence.chunk_type,
        text=evidence.text,
        text_bytes=evidence.text_bytes,
        atomic_spans=None
        if evidence.atomic_spans is None
        else [AtomicSpan(start=a, end=b) for a, b in evidence.atomic_spans],
        location=EvidenceLocation(
            physical_page_start=evidence.physical_page_start,
            physical_page_end=evidence.physical_page_end,
            printed_label=evidence.printed_label,
        ),
    )

@app.get("/v1/sources", response_model=SourcesResponse)
async def v1_sources(
    request: Request,
    limit: int = Query(default=50, ge=1, le=SOURCES_LIMIT_MAX),
    cursor: str | None = Query(default=None, max_length=64),
    product: str | None = None,
    version: str | None = None,
) -> SourcesResponse:
    """Sources of the served build from its publish-time catalog: metadata
    only, no model, embed, rerank or search call; read-only storage access
    (docs/evidence-contract.md, Sources)."""
    request_id = request.state.request_id
    started = time.monotonic()
    root_span = start_span(
        tracer,
        "v1.sources",
        context=parent_context(request.headers),
        kind=SpanKind.SERVER,
        attributes={"http.request_id": request_id},
    )
    with _request_span(request, root_span, "sources", started) as owner:
        await _admit(owner)
        return await _within_deadline(
            owner, _sources_response(owner, limit, cursor, product, version)
        )


async def _sources_response(owner, limit, cursor, product, version):
    request = owner.request
    request_id, started = request.state.request_id, owner.started
    service = evidence_service(await _caller_scope(request))
    # The first page lists the gate-validated build; a cursor page is pinned to its own build.
    served = None
    if cursor is None:
        generation = await serving_generation()
        if generation.binding is None:  # servable generations are bound; never guess
            raise AppError(503, "representation_unavailable", _REPRESENTATION_UNAVAILABLE)
        served = generation.binding.build_id
    try:
        page = await service.list_sources(
            TrustedCaller(), limit=limit, cursor=cursor, served_build=served,
            product=product, version=version,
        )
    except EvidenceFailure as exc:
        status, code, message = SOURCES_PUBLIC_FAILURES[exc.kind]
        log.warning(json_log(request_id, "sources", outcome=code, reason=exc.reason))
        _record_endpoint(request, "sources", code, started)
        raise AppError(status, code, message) from exc
    log.info(json_log(request_id, "sources", outcome="ok", sources=len(page.sources),
                      more=page.next_cursor is not None))
    _record_endpoint(request, "sources", "ok", started)
    return SourcesResponse(
        request_id=request_id,
        build_id=page.build_id,
        sources=[SourceItem.model_validate(entry.wire()) for entry in page.sources],
        next_cursor=page.next_cursor,
    )

# Orchestration shared by /v1/answer and /v1/chat, so a gate cannot be fixed on one route
# only; each route supplies its endpoint label, log action names and wire frames.


def _require_reasoning_model(
    request_id: str, model: ServedModel | None, groups: frozenset[str], action: str
) -> ModelCredential:
    """The credential of the turn's model calls. Fail fast before retrieval unless the reasoning
    model is configured and, where each caller brings a model key, this one did; fixed client
    message, exception text to the log only."""
    try:
        assert_reasoning_model(_settings_of(model))
    except RuntimeError as exc:
        log.warning(json_log(request_id, action, error=error_type(exc)))
        raise AppError(503, "not_configured", "reasoning model is not configured") from exc
    try:
        return model_credential(model, groups)
    except caller_key.ModelKeyRefused as refused:
        log.warning(json_log(request_id, action, outcome=refused.code, reason=refused.reason or None))
        raise _model_key_error(refused) from None


def _model_key_error(refused: caller_key.ModelKeyRefused) -> AppError:
    return AppError(refused.status, refused.code, refused.message)


def require_offered_effort(effort: ReasoningEffort | None, model_settings: Settings) -> None:
    """Refuse an effort the served template does not accept before any retrieval or model call,
    so it is never reported as a model outage."""
    if effort is not None and effort not in model_settings.reasoning_efforts():
        raise AppError(422, *EFFORT_NOT_OFFERED)


def require_research_mode(requested: bool | None, model_settings: Settings) -> None:
    """Refuse `research_mode` while RESEARCH_MODE_ENABLED is off (ADR-0013) or the request's
    model does not answer in it, before any retrieval or model call."""
    if requested is not None and not (
            model_settings.research_mode_enabled and model_settings.offers_mode("research")):
        raise AppError(
            422, "research_mode_disabled", "research mode is not enabled on this deployment"
        )


def require_tool_research(
    owner: _RequestSpan, req: ChatRequest, model: ServedModel | None, groups: frozenset[str]
) -> _ToolEntry:
    """Which live tools this turn may use, and whether it runs the tool-research stage (ADR-0017 D1,
    D4, D6), decided before any retrieval or model call. The first refusal is the same for a deployment with the mode
    off, a request without the mode's own secret and one audit tag (the z/OS read's secret is
    not the mode's) and a deployment with no tool to use, so a caller that bypasses the Pipe
    learns nothing from the later ones."""
    headers = owner.request.scope.get("headers") or ()
    if req.tool_research is None:
        return replace(_NO_TOOLS, tag=entry_tag("zos_read", settings, headers))
    tag, offered = entry_tag("tool_research", settings, headers), _model_catalogue(model)
    if tag is None or not offered:
        raise AppError(
            422, "tool_research_disabled", "tool research is not enabled on this deployment"
        )
    # A request that names the field is compared with the mode's secret and no other: the
    # ordinary read's gate is closed for it, so an explicit false is an ordinary turn that
    # plans no read.
    if not req.tool_research:
        return _NO_TOOLS
    if req.research_mode:
        raise AppError(
            422, "research_modes_exclusive", "research_mode and tool_research are exclusive"
        )
    if not req.stream:
        raise AppError(
            422, "tool_research_stream_only", "tool research needs a streaming request"
        )
    catalogue = _mode_catalogue(owner, offered, groups, tag)
    missing = _live_missing(model, groups)
    refused = _has_live_tool(offered) and not _has_live_tool(catalogue) and not missing
    if asks(req.messages[-1].content if req.messages else "") == "manuals":
        missing = ()
    if not catalogue:
        return replace(_NO_TOOLS, live_refused=refused, live_missing=missing)  # a documentation answer, which says so
    return _ToolEntry(tag=tag, research=True, catalogue=catalogue, live_refused=refused, live_missing=missing, clients=_live_clients())


def _level_of(req: ChatRequest, name: str) -> Level | None:
    """What the answer level `name` means for this request: of the model it names, by the menu, else of the
    deployment. None for a level that this model is not offered at; a model not in the menu is refused."""
    if req.model_id is None:
        return answer_levels[name]
    if (offered := answer_menu.get(req.model_id)) is None:
        raise AppError(422, *MODEL_NOT_SERVED)
    return offered.get(name)


def _investigation_needs_high(req: ChatRequest, level: Level, groups: frozenset[str]) -> bool:
    """Whether a turn below `high` asks for a round that its user could start at `high`, by that
    level's model and the user's groups. It decides a note to the reader and nothing of the turn."""
    if level.name == "high" or (high := _level_of(req, "high")) is None:
        return False
    model = other_models.get(high.model or "")
    permitted = tuple(name for name in _model_catalogue(model)
                      if refusal(settings, SOURCE_TOOLS[name], groups) is None)
    return _investigation_start(req, permitted, high, _settings_of(model)) is not None


def level_tools(
    owner: _RequestSpan, req: ChatRequest, level: Level, model: ServedModel | None,
    groups: frozenset[str], observed_before: str | None,
) -> _ToolEntry:
    """The same decision for a turn at an answer level (docs/agent.md#answer-levels), which did not
    ask for live tools and is never refused for them. The proofs are those of the mode's entry: its
    secret with one audit tag, and a proven group for each source. Without them, without a stream
    or with no live tool left the turn is an ordinary one, and the answer does not say so; but it says
    when a question for live state lacks the tools of a source that has given no list yet. The
    question's words decide first whether the stage is worth its planning call: always for one that
    asks about the site or starts a round of an investigation, never for one that asks for
    documentation, and for any other above `low` or in a chat that already read a live source. Of a
    question that would have planned, the log names each source its user may not use."""
    headers = owner.request.scope.get("headers") or ()
    tag = entry_tag("tool_research", settings, headers)
    # The docs Pipe holds both secrets and a request carries one, so either opens the ordinary read.
    ordinary = replace(_NO_TOOLS, tag=entry_tag("zos_read", settings, headers)
                       or (tag if settings.zowe_mcp_enabled else None))
    if tag is None or not req.stream:
        return ordinary
    needs_high = _investigation_needs_high(req, level, groups)
    ordinary = replace(ordinary, investigation_needs_high=needs_high)
    offered = _model_catalogue(model)
    asked = asks(req.messages[-1].content if req.messages else "")
    if _investigation_start(req, offered, level, _settings_of(model)) is not None:
        asked = "live"
    if asked == "manuals" or asked == "open" and level.name == "low" and observed_before is None:
        return ordinary
    catalogue = _mode_catalogue(owner, offered, groups, tag)
    missing = _live_missing(model, groups) if asked == "live" else ()
    if not _has_live_tool(catalogue):
        return replace(ordinary, live_missing=missing)
    return _ToolEntry(tag=tag, research=True, catalogue=catalogue, live_refused=False, live_missing=missing, clients=_live_clients(),
                      keeps_selection=asked == "open", investigation_needs_high=needs_high)


def _embed_input_refusal(owner: _RequestSpan, endpoint: str, exc: Exception) -> AppError | None:
    """The fixed 422 when the embedder refused an over-bound input pre-model, else None."""
    if not isinstance(exc, EmbedInputTooLarge):
        return None
    _record_endpoint(owner.request, endpoint, "invalid_request", owner.started)
    log.warning(
        json_log(
            owner.request.state.request_id,
            endpoint,
            error=error_type(exc),
            limit=exc.limit,
            largest=exc.largest,
        )
    )
    return AppError(422, "invalid_request", "request body failed validation")


def _retrieval_failed(owner: _RequestSpan, endpoint: str, action: str, exc: Exception) -> AppError:
    """Terminal observation for a failed retrieval leg; returns the same "retrieval failed" error
    on every endpoint, for the caller to raise from `exc`. A leg that fails after its request
    has ended (stream work that outlasted `_stop_work`) records nothing: the request has its
    record, and its span is closed."""
    if owner.ended:
        return AppError(502, "upstream_error", "retrieval failed")
    refused = _embed_input_refusal(owner, endpoint, exc)
    if refused is not None:
        return refused
    _span_error(owner.span, exc)
    _record_endpoint(owner.request, endpoint, "upstream_error", owner.started)
    log.error(json_log(owner.request.state.request_id, action, error=error_type(exc)))
    return AppError(502, "upstream_error", "retrieval failed")


def _set_server_timing(headers, timings: dict, **llm_legs: int | None) -> None:
    """Server-Timing on a response or SSE header mapping, when any leg ran."""
    parts = _timing_parts(timings, **llm_legs)
    if parts:
        headers["Server-Timing"] = ", ".join(parts)


async def _execute_core_or_raise(
    core_input: AnswerCoreInput,
    deps: AnswerCoreDeps,
    owner: _RequestSpan,
    endpoint: str,
    action: str,
    kind: str,
    hit_count: int,
):
    """Run the shared core for a JSON response: a model failure is "answer failed" (a model
    timeout the 504 model_timeout), a prompt-budget overflow the 422 budget contract, a
    prompt-build failure an internal 500."""
    root_span = owner.span
    request_id = owner.request.state.request_id
    try:
        return await execute_answer_core(
            core_input, deps, parent_span=root_span, deadline_left=owner.remaining,
            deadline_s=owner.deadline_s,
        )
    except PromptBudgetExceeded as exc:
        _span_error(root_span, exc)
        with use_span(root_span, end_on_exit=False):
            log.warning(json_log(request_id, action, error=error_type(exc)))
        _record_endpoint(
            owner.request,
            endpoint,
            "prompt_budget_exceeded",
            owner.started,
            query_class=kind,
            hits=hit_count,
        )
        raise AppError(
            422, "prompt_budget_exceeded", "prompt exceeds the model token budget"
        ) from exc
    except LLMChatError as exc:
        timed_out = is_model_timeout(exc.original)
        refused = exc.original if isinstance(exc.original, caller_key.ModelKeyRefused) else None
        if refused is None:
            _span_error(root_span, exc.original)
        with use_span(root_span, end_on_exit=False):
            (log.warning if timed_out or refused else log.error)(
                json_log(request_id, action, error=error_type(exc))
            )
        _record_endpoint(
            owner.request,
            endpoint,
            refused.code if refused else "model_timeout" if timed_out else "upstream_error",
            owner.started,
            query_class=kind,
            hits=hit_count,
        )
        if refused is not None:
            raise _model_key_error(refused) from exc
        if timed_out:
            raise AppError(504, MODEL_TIMEOUT_CODE, MODEL_TIMEOUT_MESSAGE) from exc
        raise AppError(502, "upstream_error", "answer failed") from exc


def _answer_metadata(output: AnswerCoreOutput, *, hits: list | None = None) -> dict:
    """Shared JSON/chat-final fields, preserving the no-evidence defaults. An answer written from
    observations alone (`observations_only`) keeps its own fields, as an answer with hits does."""
    has_hits = bool(output.hits) or output.observations_only
    return {
        "citations": output.citations if has_hits else [],
        "citations_inferred": output.citations_inferred if has_hits else False,
        "inferred_indices": output.inferred_indices if has_hits else [],
        **({"hits": hits} if hits is not None else {}),
        "verification_state": output.verification_state,
        "script": output.script if has_hits else None,
        "script_lang": output.script_lang if has_hits else None,
        "script_review_required": output.script_review_required,
        "supplied_evidence": [e.model_dump() for e in output.supplied] if has_hits else [],
        "evidence_omitted": len(output.evidence.omitted_indices) if has_hits else 0,
        "message_omitted_chars": output.message_omitted_chars if has_hits else 0,
        **_limited_fields(output.timings),
    }


def _record_no_hits(
    owner: _RequestSpan, endpoint: str, kind: str, output: AnswerCoreOutput
) -> None:
    """RED record of the no-evidence terminal (nothing was retrieved)."""
    _record_endpoint(
        owner.request,
        endpoint,
        _answered_outcome(output.timings),
        owner.started,
        query_class=kind,
        hits=0,
        verification_state=output.verification_state,
    )


def _record_answered(
    owner: _RequestSpan, endpoint: str, kind: str, output: AnswerCoreOutput, llm_model: str
) -> None:
    """RED record of a successfully finalized answer."""
    _record_endpoint(
        owner.request,
        endpoint,
        _answered_outcome(output.timings),
        owner.started,
        query_class=kind,
        hits=len(output.hits),
        ttft_ms=output.ttft_ms,
        llm_model=llm_model,
        verification_state=output.verification_state,
    )


def _record_stream_failure(
    owner: _RequestSpan, endpoint: str, action: str, kind: str, hit_count: int, exc: Exception
) -> None:
    """Terminal observation of a stream that failed after headers (budget, deadline or model
    timeout, else upstream); the alert carries a fixed reason label, never response text."""
    request_id = owner.request.state.request_id
    refused = exc if isinstance(exc, caller_key.ModelKeyRefused) else None
    if refused is None:
        _span_error(owner.span, exc)
    budget = isinstance(exc, PromptBudgetExceeded)
    expired = isinstance(exc, RequestDeadlineExceeded)
    timed_out = is_model_timeout(exc)
    if expired:
        owner.deadline_failed()
    if isinstance(exc, TruncatedStreamError):
        log.warning(
            json_log(
                request_id,
                "answer_alert",
                alert="stream_truncated",
                detail=truncation_alert_detail(exc),
            )
        )
    _record_endpoint(
        owner.request,
        endpoint,
        refused.code
        if refused
        else "prompt_budget_exceeded"
        if budget
        else "deadline_exceeded"
        if expired
        else "model_timeout"
        if timed_out
        else "upstream_error",
        owner.started,
        query_class=kind,
        hits=hit_count,
        verification_state="generation_incomplete",
    )
    (log.warning if refused or budget or expired or timed_out else log.error)(
        json_log(request_id, action, error=error_type(exc))
    )


def stream_error_fields(exc: BaseException) -> tuple[str, str]:
    """Fixed (code, message) of a stream's terminal error frame: `model_timeout` for an expired
    model wait, the gateway's refusal of the caller's key by its own code, else the generic
    failure; never exception text."""
    if isinstance(exc, caller_key.ModelKeyRefused):
        return exc.code, exc.message
    if is_model_timeout(exc):
        return MODEL_TIMEOUT_CODE, MODEL_TIMEOUT_MESSAGE
    return SSE_ERROR_CODE, SSE_ERROR_MESSAGE


async def _stream_answer_core(
    core_input: AnswerCoreInput,
    deps: AnswerCoreDeps,
    owner: _RequestSpan,
    *,
    endpoint: str,
    action: str,
    kind: str,
    hit_count: int,
    token_frame: Callable[[str], str],
    final_frames: Callable[[AnswerCoreOutput], Iterator[str]],
    error_frames: Callable[[str, str], Iterable[str]],
) -> AsyncGenerator[str]:
    """The one SSE generator behind /v1/answer and /v1/chat; the route supplies the wire frames.
    Closed before a final or error frame, the turn is recorded as generation_incomplete."""
    core_events = execute_answer_core_stream(
        core_input, deps, parent_span=owner.span, on_answer=owner.answer_begins,
        on_supplied=owner.supplies, deadline_left=owner.remaining, deadline_s=owner.deadline_s,
    )
    bounded = _deadline_iter(owner, core_events)
    try:
        async for item in bounded:
            if item["type"] == "token":
                delta = item["delta"]
                if item.get("ttft_ms") is not None:
                    # A model token (the read notice carries none): the keepalive window closes.
                    owner.answer_started = True
                if delta:
                    yield token_frame(delta)
            elif item["type"] == "final":
                owner.stream_terminal = True
                owner.supplied = ()  # the final frame lists the answer's own
                for frame in final_frames(item["output"]):
                    yield frame
    except Exception as exc:  # noqa: BLE001 — streaming SSE generator traps upstream error
        owner.stream_terminal = True
        if isinstance(exc, caller_key.ModelKeyRefused):
            owner.supplied = ()  # a refusal, not a failed answer
        _record_stream_failure(owner, endpoint, action, kind, hit_count, exc)
        for frame in error_frames(*stream_error_fields(exc)):
            yield frame
    finally:
        await bounded.aclose()
        await core_events.aclose()


def _finish_answer(
    owner: _RequestSpan, facts: TurnFacts, kind: str, timings: dict, llm_model: str, output: AnswerCoreOutput, *, stream: bool
) -> None:
    """What every finished /v1/answer leaves behind, buffered or streamed, in one fixed order: the
    finish alert, the log line, the feedback record, the root span's attributes, the RED record."""
    root_span = owner.span
    request_id = owner.request.state.request_id
    endpoint: FeedbackEndpoint = "answer_stream" if stream else "answer"
    fields = _output_log_fields(facts, output, kind, timings, owner.started, stream=stream)
    if not output.hits:
        _record_no_hits(owner, "answer", kind, output)
        with use_span(root_span, end_on_exit=False):
            root_span.set_attributes({"rag.query_kind": kind, "rag.hits": 0})
            log.info(
                json_log(
                    request_id, "answer", query_kind=kind, hits=0, rerank_ms=timings.get("rerank_ms"),
                    **_limited_fields(timings), **_identity_fields(facts),
                )
            )
        _record_feedback(owner, facts, endpoint, output, fields)
        return
    _alert_finish_reason_non_stop(request_id, output.finish_reason)
    with use_span(root_span, end_on_exit=False):
        log.info(json_log(request_id, "answer", **fields))
        _record_feedback(owner, facts, endpoint, output, fields)
        root_span.set_attributes(
            _answer_span_attrs(
                kind,
                output.hits,
                len(output.citations),
                output.script is not None,
                evidence=output.evidence.supplied_count,
            )
        )
    _record_answered(owner, "answer", kind, output, llm_model)


def _answer_final_frames(
    owner: _RequestSpan, facts: TurnFacts, kind: str, timings: dict, llm_model: str, output: AnswerCoreOutput
) -> Iterator[str]:
    """The `final` frame of an answer stream, after its terminal side effects."""
    request_id = owner.request.state.request_id
    if not output.hits:
        _finish_answer(owner, facts, kind, timings, llm_model, output, stream=True)
        yield format_sse_event(
            "final",
            empty_final_payload(
                request_id,
                output.answer,
                kind,
                verification_state=output.verification_state,
                script_review_required=output.script_review_required,
            ) | _limited_fields(timings),
        )
        return

    final = {**output_final_payload(request_id, output, kind), **_stage_fields(owner, output),
             **_limited_fields(timings)}
    if cut_off := _cut_off_text(output):
        final["answer"] += cut_off
    _finish_answer(owner, facts, kind, timings, llm_model, output, stream=True)
    if cut_off:
        # The last text frame, before the terminal one.
        yield format_sse_event("token", {"type": "token", "delta": cut_off, "token": cut_off})
    yield format_sse_event("final", final)


@app.post("/v1/answer", response_model=None)
async def v1_answer(
    request: Request,
    req: AnswerRequest,
    response: Response,
    stream: bool | None = Query(default=None),
) -> Response | AnswerResponse:
    request_id = request.state.request_id
    started = time.monotonic()
    is_stream = stream if stream is not None else req.stream
    # One SERVER span per request, started before the fail-fast gates so rejections share the
    # trace; for SSE it ends inside the generator so the LLM stage stays its child.
    root_span = start_span(
        tracer,
        "v1.answer",
        context=parent_context(request.headers),
        kind=SpanKind.SERVER,
        attributes={"http.request_id": request_id, "rag.stream": is_stream},
    )
    with _request_span(request, root_span, "answer", started) as owner:
        await _admit(owner)
        return await _within_deadline(owner, _answer_response(req, response, is_stream, owner))


async def _answer_response(
    req: AnswerRequest, response: Response, is_stream: bool, owner: _RequestSpan
) -> Response | AnswerResponse:
    root_span = owner.span
    request_id = owner.request.state.request_id
    model = await _choose_model(owner, req.model_id)
    _require_message(request_id, req.query, req.splunk_context, req.product, req.version)
    scope = await _caller_scope(owner.request)
    groups: frozenset[str] = frozenset()  # the route permits nothing else per group
    rsc = resources(model, _require_reasoning_model(request_id, model, groups, "answer"), scope=scope)
    bound, build = await serving_settings(model)
    facts = TurnFacts(
        model=model, groups=groups, key_class=caller_key.used(), build=build, question=req.query,
        chat=None, origin=None, observed_before=None, tools=_NO_TOOLS, level=None, research_mode=False,
    )
    owner.facts, owner.record_endpoint = facts, "answer_stream" if is_stream else "answer"
    llm_model = bound.require_reasoning_model()

    # Retrieval and LLM legs guarded separately: one fault maps to one code on every endpoint.
    deps = replace(core_deps(rsc), settings=bound)
    try:
        # Make the root current for the retrieval leg so retrieve.* spans join this trace (it is
        # not created as current: the SSE generator outlives this block).
        with use_span(root_span, end_on_exit=False):
            # One literal search of the derived query, then the answer-path stage owner.
            search_input = AnswerCoreInput(query=req.query, product=req.product, version=req.version)
            found = await retrieve_for_answer(
                await plan_search(search_input, deps), search_input, deps, root_span, deadline_left=owner.remaining,
            )
            hits, kind, timings = found.hits, found.kind, found.timings
    except Exception as exc:
        raise _retrieval_failed(owner, "answer", "answer", exc) from exc

    _keep_stage_counts(owner, found)
    core_input = AnswerCoreInput(
        query=req.query,
        product=req.product,
        version=req.version,
        splunk_context=req.splunk_context,
        temperature=req.temperature,
        is_chat=False,
        hits=hits,
        query_kind=kind,
        timings=timings,
        identifier_lookups=found.identifier_lookups,
        not_filed=found.not_filed,
        read_whole=found.read_whole,
    )

    if not is_stream:
        output = await _execute_core_or_raise(
            core_input, deps, owner, "answer", "answer", kind, len(hits)
        )

        _finish_answer(owner, facts, kind, timings, llm_model, output, stream=False)

        if not output.hits:
            _set_server_timing(response.headers, timings)
            return AnswerResponse(
                request_id=request_id,
                answer=output.answer,
                **_answer_metadata(output),
            )

        _set_server_timing(response.headers, timings, llm_ms=output.llm_ms, ttft_ms=output.ttft_ms)
        return _json_with(response, AnswerResponse(
            request_id=request_id,
            answer=output.answer + _cut_off_text(output),
            **_answer_metadata(output),
        ), _stage_fields(owner, output))

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    }
    _set_server_timing(headers, timings)
    return owner.stream(
        _stream_answer_core(
            core_input,
            deps,
            owner,
            endpoint="answer",
            action="answer_stream",
            kind=kind,
            hit_count=len(hits),
            token_frame=lambda delta: format_sse_event(
                "token", {"type": "token", "delta": delta, "token": delta}
            ),
            final_frames=lambda output: _answer_final_frames(
                owner, facts, kind, timings, llm_model, output
            ),
            error_frames=lambda code, message: (
                format_sse_event("error", error_payload(code, message)),
            ),
        ),
        query_class=kind,
        hits=len(hits),
        media_type="text/event-stream",
        headers=headers,
    )


@app.post("/v1/feedback", response_model=None)
async def rate_answer(req: UiFeedbackRequest) -> JSONResponse:
    """UI-agnostic rating of one recorded answer (ADR-0005 amendment of
    ADR-0003): Open WebUI's repository rating Action posts here, with no
    credential, like the docs Pipe's /v1/chat. The body, its validation, the
    fixed codes and the store call are the rating contract's
    (rosetta.feedback.rating). No rater identity: a caller-asserted user
    proves nothing on this port (ADR-0005 D5)."""
    return await rating_response(feedback, req)


@app.post("/v1/chat", response_model=None)
@app.post("/v1/chat/completions", response_model=None)
async def chat_completions(request: Request, response: Response):
    """Multi-turn chat completions: native POST /v1/chat and its
    OpenAI-compatible alias POST /v1/chat/completions.

    Supports non-streaming JSON and streaming SSE (OpenAI `data: {...}` chunks
    terminated by `data: [DONE]`). Identifier-free follow-up turns anchor to
    the previous user message when CHAT_FOLLOWUP_ANCHOR_ENABLED is on;
    retrieval, prompt assembly, reasoning generation, and turn-local citation
    validation all run through the shared answer core.

    """
    # Body read after admission and the body budget, parsed off-loop; raw bytes dropped once
    # validated. A comment because the docstring is the published OpenAPI description.
    request_id = getattr(request.state, "request_id", uuid.uuid4().hex[:12])
    started = getattr(request.state, "started", time.monotonic())

    root_span = start_span(
        tracer,
        "v1.chat",
        context=parent_context(request.headers),
        kind=SpanKind.SERVER,
        attributes={"http.request_id": request_id},
    )
    with _request_span(request, root_span, "chat", started) as owner:
        await _admit(owner)
        return await _within_deadline(owner, _chat_from_body(request, response, owner))


async def _chat_from_body(request: Request, response: Response, owner: _RequestSpan):
    req, groups, scope = await _read_chat_request(request, owner)
    owner.span.set_attribute("rag.stream", req.stream)
    return await _chat_response(req, response, owner, groups, scope)


async def _read_chat_request(request: Request, owner: _RequestSpan) -> tuple[ChatRequest, frozenset[str], Scope]:
    """Body budget, read and validation of one admitted chat in its slot and deadline, with its
    user's proven groups and what they may read; bytes stay local (never cached on the long-lived Request) and parse in a
    worker thread."""
    gate = getattr(request.state, "body_gate", None)
    if gate is not None:
        try:
            await gate.take()
        except AdmissionRejected as exc:
            log.warning(
                json_log(
                    getattr(request.state, "request_id", "unknown"),
                    owner.endpoint,
                    outcome="overloaded",
                    reason=exc.reason,
                    budget_in_use=body_budget.in_use,
                    budget_waiting=body_budget.waiting,
                )
            )
            raise AppError(
                503, "overloaded", _OVERLOADED, headers={"Retry-After": "1"}
            ) from exc
    body = bytearray()
    try:
        async for chunk in request.stream():
            body += chunk
    except RequestBodyTooLarge as exc:
        raise AppError(
            413, "invalid_request", _too_large_body_message(settings.request_max_body_bytes)
        ) from exc
    except ClientDisconnect:
        owner.abort()
        raise AppError(422, "invalid_request", "request body failed validation") from None
    found = _user_groups(request, body)
    scope = _scope_of(request, found)
    return await asyncio.to_thread(_parse_chat_body, body, request.headers.get("content-type")), found.names, scope


def _scope_of(request: Request, found: UserGroups) -> Scope:
    """What the user of these groups may read. With a limit, groups that were not proven end the request."""
    if manual_access is None:
        return Scope.no_limit()
    try:
        return manual_access.scope(found)
    except RightsUnproven as unproven:
        log.warning(json_log(request.state.request_id, "manual_access", outcome="refused", reason=unproven.cause))
        raise AppError(403, *UNPROVEN) from None


async def _caller_scope(request: Request) -> Scope:
    """`_scope_of` for a route that permits nothing else per group: without a limit it checks no statement."""
    if manual_access is None:
        return Scope.no_limit()
    return _scope_of(request, _user_groups(request, bytearray(await request.body())))


def _user_groups(request: Request, body: bytearray) -> UserGroups:
    """The proven groups of a request's user, for whatever is permitted per group: checked
    while the body is read, because the statement covers the exact bytes, which are dropped then."""
    started = getattr(request.state, "started", None)
    waited_s = time.monotonic() - started if started is not None else 0.0
    # A GET has its arguments in the address and no body: the statement covers them there.
    target = f"{request.url.path}?{request.url.query}" if request.method == "GET" else request.url.path
    found = group_statements.of(request.headers.raw, target, body, waited_s=waited_s)
    if found.cause not in (None, "not_configured", "absent"):
        log.warning(json_log(getattr(request.state, "request_id", "unknown"), "user_groups",
                             outcome="refused", reason=found.cause))
    return found


def _is_json_content_type(value: str | None) -> bool:
    """FastAPI's strict JSON body rule: application/json or application/*+json."""
    if not value:
        return False
    message = email.message.Message()
    message["content-type"] = value
    if message.get_content_maintype() != "application":
        return False
    subtype = message.get_content_subtype()
    return subtype == "json" or subtype.endswith("+json")


def _parse_chat_body(body: bytearray, content_type: str | None) -> ChatRequest:
    """The framework's JSON-body handling for `ChatRequest`, with the same fixed 422 refusals."""
    if not body or not _is_json_content_type(content_type):
        raise AppError(422, "invalid_request", "request body failed validation")
    try:
        data = json.loads(body)
    except ValueError:  # JSONDecodeError, UnicodeDecodeError
        raise AppError(422, "invalid_request", "request body failed validation") from None
    try:
        return ChatRequest.model_validate(data)
    except ValidationError as exc:
        code, message = _validation_refusal(exc.errors())
        raise AppError(422, code, message) from None


def _with_image_fields(fields: dict, images: TurnImages | None) -> dict:
    """Add image counts to an image turn's log fields; never bytes, hashes or transcripts."""
    if images is not None:
        fields.update(images.log_fields())
    return fields


def _chat_json(
    images: TurnImages | None, body: ChatCompletionsResponse, extra: dict | None = None
):
    """A buffered chat response, plus `image_reads` or z/OS fields (ADR-0012) on those turns."""
    if images is None:
        return _json_with(None, body, extra or {})
    return JSONResponse(
        content={**jsonable_encoder(body), **images.final_fields(), **(extra or {})})


def _chat_final_frames(
    owner: _RequestSpan,
    facts: TurnFacts,
    chat_id: str,
    kind: str,
    timings: dict,
    llm_model: str,
    output: AnswerCoreOutput,
    images: TurnImages | None = None,
    streamed: str = "",
) -> Iterator[str]:
    """The terminal OpenAI chunks of a chat stream (citations, finish with metadata, [DONE]),
    with their side effects in fixed order. `streamed`: the answer's text sent before them."""
    root_span = owner.span
    request_id = owner.request.state.request_id
    # An answer written from observations alone streamed its text already: it ends as an answer.
    if not output.hits and not output.observations_only:
        yield format_openai_chunk(chat_id, llm_model, delta_content=output.answer)
        extra_meta = {**_answer_metadata(output, hits=[]), **_zos_fields(owner, facts, output),
                      **_research_fields(owner), **_stage_fields(owner, output), **_reading_fields(owner),
                      **_needs_high_fields(facts)}
        if images is not None:
            extra_meta.update(images.final_fields())
        root_span.set_attributes({"rag.query_kind": kind, "rag.hits": 0})
        _record_no_hits(owner, "chat", kind, output)
        log.info(json_log(request_id, "chat", query_kind=kind, hits=0, stream=True,
                          **_limited_fields(timings), **_identity_fields(facts)))
        _record_feedback(owner, facts, "chat_stream", output, _with_image_fields(
            _output_log_fields(facts, output, kind, timings, owner.started, stream=True), images),
            lambda: shown_answer(streamed + output.answer, ""))
        yield format_openai_chunk(chat_id, llm_model, finish_reason="stop", extra=extra_meta)
        yield format_openai_done()
        return

    if cut_off := _cut_off_text(output):
        # After the model's text and before the citations, so the last delta stays the list.
        streamed += cut_off
        yield format_openai_chunk(chat_id, llm_model, delta_content=cut_off)
    if output.excerpt_numbers:
        streamed += numbers_text(output.excerpt_numbers)
        yield format_openai_chunk(chat_id, llm_model, delta_content=numbers_text(output.excerpt_numbers))
    cites_delta = ""
    if output.citations:
        if settings.answer_currency_line_enabled and (
                lines := currency_lines(output.citations, output.hits)):
            # its own delta before the list, so a client still reads the last delta as that list
            streamed += currency_text(lines)
            yield format_openai_chunk(chat_id, llm_model, delta_content=currency_text(lines))
        cites_delta = "\n\n**Citations:**\n" + "\n".join(f"- {c}" for c in output.citations)
        yield format_openai_chunk(chat_id, llm_model, delta_content=cites_delta)

    _alert_finish_reason_non_stop(request_id, output.finish_reason)
    extra_meta = {**_answer_metadata(output, hits=[h.model_dump() for h in output.hits]),
                  **_zos_fields(owner, facts, output), **_research_fields(owner),
                  **_stage_fields(owner, output), **_reading_fields(owner),
                  **_omitted_fields(output, _settings_of(facts.model)), **_context_fields(output, _settings_of(facts.model)),
                  **_same_code_fields(output), **_needs_high_fields(facts)}
    if images is not None:
        extra_meta.update(images.final_fields())
    _record_answered(owner, "chat", kind, output, llm_model)
    fields = _with_image_fields(
        _output_log_fields(facts, output, kind, timings, owner.started, stream=True), images)
    log.info(json_log(request_id, "chat", **fields))
    _record_feedback(owner, facts, "chat_stream", output, fields, lambda: shown_answer(streamed, cites_delta))
    yield format_openai_chunk(
        chat_id, llm_model, finish_reason=output.finish_reason, extra=extra_meta
    )
    yield format_openai_done()


@dataclass(frozen=True)
class _ChatLocal:
    """What a chat turn's local checks decided: the validated turn, the deps bound to the
    serving generation with its build id, and the model the response reports."""

    turn: PreparedChatTurn
    deps: AnswerCoreDeps
    build: str | None
    llm_model: str
    # The round of an investigation the turn is (agent/investigate.py); None on every other turn.
    start: Start | None = None


def _investigation_start(
    req: ChatRequest, catalogue: tuple[str, ...], level: Level | None, settings: Settings,
) -> Start | None:
    """The round a turn asks for: with the key on, a live source it may read and no image; of the
    answer levels at `high` alone."""
    if (not settings.investigation_reads or req.images or not _has_live_tool(catalogue)
            or level is not None and level.name != "high"):
        return None
    return start_of(req.messages, req.history.messages)


async def _prepare_chat_local(
    owner: _RequestSpan, model: ServedModel | None, groups: frozenset[str],
    messages: list[ChatMessage], splunk_context: str | None, scope: Scope,
) -> _ChatLocal:
    """What the agent decides alone about a chat turn, each an ordinary HTTP error: the turn's
    validation, the configured reasoning model, the serving gate. Nothing here waits on the
    model, the embedder or the z/OS bridge."""
    request_id = owner.request.state.request_id
    settings = _settings_of(model)
    turn = prepare_chat_request(request_id, messages, splunk_context, settings)
    credential = _require_reasoning_model(request_id, model, groups, owner.endpoint)
    # `model` reports what ran (always the served reasoning model); the caller field is ignored.
    llm_model = settings.require_reasoning_model()

    deps = core_deps(resources(model, credential, scope=scope))
    bound, build = await serving_settings(model)
    return _ChatLocal(turn, replace(deps, settings=bound), build, llm_model)


def _require_embed_legs(
    owner: _RequestSpan, local: _ChatLocal, splunk_context: str | None
) -> None:
    """A streaming chat turn's embed-bound refusal that needs no model call, before the
    headers: each text the first retrieval will embed that is already known (the follow-up's
    anchor and split paths; not an image turn's reads), checked
    as the embedder checks its leg, with the 422, record and log line of the buffered route."""
    settings = local.deps.settings
    if settings.embed_max_input_chars <= 0:
        return
    prefix = settings.dense_query_prefix
    source = AnswerCoreInput(
        query=local.turn.query, messages=local.turn.messages, splunk_context=splunk_context,
        is_chat=True,
    )
    for query in local_search_queries(source, local.deps.settings):
        texts = [f"{prefix}{text}" for text in embedded_texts(local.deps.settings, query)]
        try:
            require_embed_inputs_within(texts, settings.embed_max_input_chars)
        except EmbedInputTooLarge as exc:
            raise _retrieval_failed(
                owner, owner.endpoint, f"{owner.endpoint}_retrieval", exc
            ) from exc


async def _prepare_chat_remote(
    owner: _RequestSpan,
    local: _ChatLocal,
    *,
    splunk_context: str | None,
    product: str | None,
    version: str | None,
    temperature: float | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    images: tuple[TurnImage, ...] = (),
    research_mode: bool = False,
    tools: _ToolEntry = _NO_TOOLS,
    on_step: Callable[[str, str], None] | None = None,
    summary: str | None = None,
) -> AnswerCoreInput:
    """The rest of a chat turn up to the answer core: every wait on the model, the embedder or
    Qdrant before the answer.

    `images` (/v1/chat*) are each read once and join what retrieval searches. A retrieval-leg
    failure is recorded here (`owner.endpoint`) and raised as AppError. `on_step` (a stream) is
    told when the search starts, and each planning call and follow-up search of research
    mode's stage as it starts and ends; the caller states the end of the last open step."""
    turn, deps = local.turn, local.deps
    settings = deps.settings

    turn_images = (
        await _read_turn_images(owner, deps, images, turn.query) if images else None
    )

    held = owner.earlier_readings = chat_readings(turn.messages[:-1], summary)
    core_input = AnswerCoreInput(
        query=turn.query,
        messages=turn.messages,
        product=product,
        version=version,
        splunk_context=splunk_context,
        temperature=temperature,
        is_chat=True,
        reasoning_effort=reasoning_effort,
        research_mode=research_mode,
        tool_research=tools.research and not tools.keeps_selection,
        earlier_chat=summary,
        earlier_readings="" if held is None else held.statement(),
    )
    # An image turn searches typed text plus image reads, as the active message, so
    # condensation, anchoring and the identifier bypass see it.
    search_input = core_input
    if turn_images is not None:
        core_input.images = turn_images
        # The body cap counts caller text only; the search turn gets the room history leaves.
        room = min(
            settings.chat_max_body_chars,
            settings.chat_body_limit() - chat_body_chars(list(turn.history), splunk_context))
        searched = turn_images.search_text(room)
        if searched and searched != turn.query:
            search_input = replace(
                core_input,
                query=searched,
                messages=[*turn.history, ChatMessage(role="user", content=searched)],
            )

    if on_step is not None:
        on_step("search", "started")
    try:
        with use_span(owner.span, end_on_exit=False):
            plan = await plan_search(search_input, deps, parent_span=owner.span)
            found = await retrieve_for_answer(
                plan, search_input, deps, owner.span, on_step=on_step,
                deadline_left=owner.remaining,
            )
    except Exception as exc:
        raise _retrieval_failed(owner, owner.endpoint, f"{owner.endpoint}_retrieval", exc) from exc

    core_input.hits = found.hits
    core_input.query_kind = found.kind
    core_input.timings = found.timings
    core_input.search_query = plan.search_text
    core_input.identifier_lookups = found.identifier_lookups
    core_input.not_filed = found.not_filed
    core_input.read_whole = found.read_whole
    _keep_stage_counts(owner, found)
    owner.research_searches = found.research_searches
    if tools.research:
        core_input.searched_texts = tuple(
            text for text in (plan.anchor, plan.query) if text is not None
        )
    return core_input


async def _read_turn_images(
    owner: _RequestSpan, deps: AnswerCoreDeps, images: tuple[TurnImage, ...], question: str,
) -> TurnImages:
    """Read each distinct image once with the reasoning model, in the slot and deadline. A failed
    read is tolerated when the turn has typed text; an image-only turn with nothing read fails."""
    request_id = owner.request.state.request_id
    turn = TurnImages(images=images, typed="" if question == IMAGE_ONLY_QUESTION else question)

    def left() -> float:
        remaining = owner.remaining()
        return math.inf if remaining is None else remaining

    with start_as_current_span(
        tracer,
        "chat.image_read",
        kind=SpanKind.CLIENT,
        context=trace.set_span_in_context(owner.span),
        attributes={"rag.image_count": len(images)},
    ):
        await read_images(turn_record.named("image_read", deps.llm.chat), turn, deps.settings,
                          deadline_left_s=left)
    owner.span.set_attributes(dict(span_attributes(turn)))
    log.info(json_log(request_id, "image_read", **turn.log_fields()))
    if turn.typed or turn.usable_reads:
        return turn
    refused = caller_key.turn_refusal()
    failure = (
        _model_key_error(refused)
        if refused is not None
        else AppError(504, MODEL_TIMEOUT_CODE, MODEL_TIMEOUT_MESSAGE)
        if turn.timed_out
        else AppError(502, "upstream_error", IMAGE_READ_FAILED_MESSAGE)
    )
    _record_endpoint(owner.request, owner.endpoint, failure.code, owner.started)
    raise failure


def _record_in_stream_error(owner: _RequestSpan, exc: AppError) -> None:
    """What `_request_span` and `app_error_handler` do for an AppError raised before the
    headers, for one raised inside a stream: the span status (5xx only), the one log line and
    the RED outcome by code, each only when the failing leg has not recorded itself."""
    request = owner.request
    if _recorded(request).red:
        return
    if exc.status >= 500:
        _span_error(owner.span, exc)
    log.warning(
        json_log(request.state.request_id, owner.endpoint, error=error_type(exc), code=exc.code)
    )
    _record_handler_error(request, exc.code)


class _StepFrames:
    """The live progress of one streaming chat turn (ADR-0017 D6): a frame when a step starts
    and, unless it ends the turn, a frame when it ends, with one number per step. The answer
    call has its start only, and a step that fails the turn has no end frame: the error frame
    follows its start. No frame is written after the fact. At most one step is open; a step
    that starts ends the one before it. `emit` None (frames off) only counts."""

    def __init__(self, emit: Callable[[str], None] | None, chat_id: str, model: str) -> None:
        self._emit = emit
        self._chat_id = chat_id
        self._model = model
        self._number = 0
        self._open: str | None = None

    def __call__(self, kind: str, state: str) -> None:
        self.close()
        if state == "started":
            self._number += 1
            self._open = kind
            self._frame(kind, state)

    def next(self) -> int:
        """The number of a step whose frames its caller writes."""
        self._number += 1
        return self._number

    def close(self) -> None:
        """State the open step, if any, as ended."""
        if self._open is not None:
            kind, self._open = self._open, None
            self._frame(kind, "done")

    def _frame(self, kind: str, state: str) -> None:
        if self._emit is not None:
            self._emit(format_openai_progress(self._chat_id, self._model, self._number, kind, state))


# Queued after a turn's last progress frame: its work before the answer has ended.
_WORK_ENDED = object()


def _chat_stream_first(
    req: ChatRequest, owner: _RequestSpan, effort: ReasoningEffort | None, local: _ChatLocal, facts: TurnFacts
) -> StreamingResponse:
    """The response of a streaming chat turn, started once the request is validated and
    admitted: everything that waits on the model, the embedder, Qdrant or the z/OS bridge runs
    inside it (`_chat_stream`), under the keepalive."""
    frames: asyncio.Queue = asyncio.Queue()
    # Progress frames: a tool-research turn by its mode alone; any other turn while the
    # stream-progress switch is on. The keepalive is every streaming chat turn's.
    stated = facts.tools.research or settings.chat_stream_progress_enabled
    steps = _StepFrames(
        frames.put_nowait if stated else None,
        f"chatcmpl-{owner.request.state.request_id}", local.llm_model,
    )
    owner.before_answer = True
    return owner.stream(
        _chat_stream(req, owner, effort, local, facts, steps, frames),
        keepalive=True,
        media_type="text/event-stream",
    )


async def _chat_stream(
    req: ChatRequest, owner: _RequestSpan, effort: ReasoningEffort | None, local: _ChatLocal,
    facts: TurnFacts, steps: _StepFrames, frames: asyncio.Queue,
) -> AsyncIterator[str]:
    """One streaming chat turn after its headers. The work before the answer (image reads,
    condensation, the first retrieval, a stage, a z/OS read) runs as one task while this
    generator forwards its progress frames, within the request deadline. A failure of that
    work ends the stream with the one error frame carrying the code and message its HTTP
    error has, then [DONE], and the turn is recorded as the HTTP error is; a leg that raises a
    cancellation nobody asked for is the fixed `internal` failure. The work is cancelled
    before that frame and has ended by then, unless it takes longer to unwind than
    `_stop_work` waits: it is then left behind and records nothing. Closing the stream (the
    client left) cancels the work the same way. Then the answer core streams as on every
    route; the turn is an answer from where the core calls the model
    (`_RequestSpan.answer_begins`), and until then a client that leaves left before one."""
    request = owner.request
    request_id = request.state.request_id
    chat_id = f"chatcmpl-{request_id}"
    llm_model, deps = local.llm_model, local.deps
    settings, tool_research = deps.settings, facts.tools.research

    async def before_answer() -> AnswerCoreInput:
        try:
            core_input = await _prepare_chat_remote(
                owner, local, splunk_context=req.splunk_context,
                product=req.product, version=req.version, temperature=req.temperature,
                reasoning_effort=effort, images=req.images,
                research_mode=facts.research_mode, tools=facts.tools,
                on_step=steps, summary=req.history.summary,
            )
            steps.close()
            owner.query_class = core_input.query_kind or "unknown"
            owner.hits = len(core_input.hits or [])
            if tool_research:
                # Step 0 is the ordinary read of the user's own question, logged with the turn's
                # tag. A request that names the mode gets it only while the mode may read data
                # sets (dataset_read offered); a turn at a level always, since nobody chose the
                # stage and an ordinary turn would have made it. It is skipped when no time is
                # left before the answer reserve, and bounded by it otherwise.
                if facts.level is not None or "dataset_read" in facts.tools.catalogue:
                    await _attach_zos_observation(
                        owner, core_input, facts, core_input.query,
                        step=0, timeout_s=read_bound(settings, owner.remaining), on_step=steps,
                        unseeded=without_excerpts(settings, facts.tools.catalogue),
                    )
                ordinary_s, began = settings.request_deadline_s, time.monotonic()
                await _attach_tool_research(
                    owner, core_input, facts, deps, on_step=steps, summary=req.history.summary, start=local.start,
                    emit=lambda text: frames.put_nowait(format_openai_chunk(chat_id, llm_model, delta_content=text)),
                )
                if facts.level is not None and not owner.live_read and owner.deadline_s is not None:
                    # An ordinary turn after all: the ordinary deadline, and the time the stage took.
                    owner.rebound(min(owner.deadline_s, ordinary_s + time.monotonic() - began))
                # A manuals search of the stage may have added hits and retrieval time.
                owner.hits = len(core_input.hits or [])
            else:
                await _attach_zos_observation(
                    owner, core_input, facts, core_input.query, on_step=steps
                )
            if facts.tools.live_refused:
                core_input.answer_notice = NOT_PERMITTED_NOTICE
            core_input.live_missing = facts.tools.live_missing
            return core_input
        finally:
            frames.put_nowait(_WORK_ENDED)

    work = asyncio.ensure_future(before_answer())
    failure: AppError | None = None
    core_input: AnswerCoreInput
    try:
        while True:
            budget = owner.remaining()
            try:
                if budget is None:
                    item = await frames.get()
                else:
                    async with asyncio.timeout(budget) as scope:
                        item = await frames.get()
            except TimeoutError:
                if budget is None or not scope.expired():
                    raise
                # The work ends first: no step may start after the terminal frame, and the
                # frame's delivery window opens only once it is ready to be sent.
                await _stop_work(work)
                # A leg that failed while it was being stopped is the turn's failure, as it
                # was the HTTP error's: one failure in the frame and in the record.
                failed = work.exception() if work.done() and not work.cancelled() else None
                failure = failed if isinstance(failed, AppError) else _deadline_error(owner)
                owner.deadline_failed()
                break
            if item is _WORK_ENDED:
                break
            yield item
        if failure is None:
            try:
                core_input = work.result()
            except AppError as exc:
                failure = exc
            except (Exception, asyncio.CancelledError) as exc:
                # A cancellation here is a leg's own: only `_stop_work` cancels the work, and a
                # client that left cancels this generator at a wait, not at a finished task.
                if isinstance(exc, asyncio.CancelledError) and _being_cancelled():
                    raise
                # The fixed-text boundary of the stream. As before the headers: the trace stays in the server log, the span is marked,
                # the outcome is `internal`, and the client gets the fixed envelope's text.
                _span_error(owner.span, exc)
                log.error(json_log(request_id, "unhandled", error=error_type(exc)), exc_info=exc)
                _record_handler_error(request, "internal")
                failure = AppError(500, "internal", "internal error")
    finally:
        await _stop_work(work)
    if failure is not None:
        owner.stream_terminal = True
        _record_in_stream_error(owner, failure)
        yield format_openai_error(failure.code, failure.message)
        yield format_openai_done()
        return

    steps("answering", "started")
    while not frames.empty():
        item = frames.get_nowait()
        if item is not _WORK_ENDED:
            yield item
    kind, timings = core_input.query_kind or "unknown", core_input.timings or {}
    images = core_input.images
    answered: list[AnswerCoreOutput] = []
    streamed: list[str] = []

    def token_frame(delta: str) -> str:
        streamed.append(delta)
        return format_openai_chunk(chat_id, llm_model, delta_content=delta)

    def final_frames(output: AnswerCoreOutput) -> Iterator[str]:
        answered.append(output)
        return _chat_final_frames(
            owner, facts, chat_id, kind, timings, llm_model, output, images, "".join(streamed))

    done = format_openai_done()
    answer = _stream_answer_core(
        core_input,
        deps,
        owner,
        endpoint="chat",
        action="chat_stream",
        kind=kind,
        hit_count=len(core_input.hits or []),
        token_frame=token_frame,
        final_frames=final_frames,
        error_frames=lambda code, message: (
            format_openai_error(code, message, owner.supplied), format_openai_done()
        ),
    )
    try:
        async for frame in answer:
            if (frame == done and answered and (due := _compaction_due(req, answered[0], deps.settings)) is not None
                    and (seconds := _summary_seconds(
                        owner, own_period=not tool_research or answered[0].turns_omitted > 0
                        or (facts.level is not None and not owner.live_read))) is not None):
                # The answer's own finish frame is out: what follows can only add to it.
                added = _summary_frames(
                    owner, due, deps, chat_id, llm_model, steps.next(), seconds)
                try:
                    async for extra in added:
                        yield extra
                finally:
                    await added.aclose()
            yield frame
    finally:
        await answer.aclose()


# What an answer keeps of its deadline, after a summary, to be sent.
COMPACT_SEND_MARGIN_S = 2.0
# With less than this left of a turn's own deadline no summary is started: a later turn writes it.
COMPACT_MIN_S = 30.0


def _summary_seconds(owner: _RequestSpan, *, own_period: bool) -> float | None:
    """How long a summary may take; None: not on this turn. An ordinary stream gives it a period
    of its own, as long as the request deadline. A buffered answer is not sent before it, and a
    tool-research turn's operation deadline holds the whole turn (ADR-0017 D6): both have what is
    left. A streamed tool-research turn that had to leave older messages out has the period of an
    ordinary stream: turns that all end late would otherwise never bring the chat a summary."""
    left = owner.remaining()
    if left is None:
        return settings.answer_timeout_s
    if own_period:
        # The delivery of its frames is bounded by the same new period, plus the time to send them.
        budget = settings.request_deadline_s or settings.answer_timeout_s
        owner.rebound(time.monotonic() - owner.started + budget + COMPACT_SEND_MARGIN_S)
        return budget
    left -= COMPACT_SEND_MARGIN_S
    return left if left >= COMPACT_MIN_S else None


def _compaction_due(
    req: ChatRequest, output: AnswerCoreOutput, model_settings: Settings,
) -> chat_compact.Plan | None:
    """The compaction this answer makes due by the threshold of the model that wrote it
    (docs/agent.md#chat-auto-compact). The count is the model server's own of the answer's prompt,
    without one the prompt builder's, less the share of this turn's live reads: the next question
    does not send them again. The excerpts stay in it: the next question brings as many of its own.
    It decides when a summary is written and nothing else: each prompt is fitted to the window by
    its own count, and messages left out there are a reason for a summary whatever this says."""
    if not model_settings.chat_compact_at_tokens:
        return None
    counted = output.usage.prompt_tokens or output.prompt_tokens or 0
    return chat_compact.plan(
        req.history, model_settings.chat_compact_at_tokens,
        prompt_tokens=counted - int(counted * output.live_share),
        omitted=output.turns_omitted,
    )


def _named_last(owner: _RequestSpan, covered: Sequence[ChatMessage]) -> str:
    """What the summary of these messages states of the z/OS system named last, "" at a site with one."""
    config = settings.several_systems()
    if config is None or owner.facts is None:
        return ""
    return named_last(config, settings.site_map(), owner.facts.groups,
                      (*owner.said_before, *(m.content for m in covered if m.role == "user")))


async def _write_summary(
    owner: _RequestSpan, due: chat_compact.Plan, deps: AnswerCoreDeps, until: float,
) -> chat_compact.Outcome:
    """The chat's summary, written until `until` (monotonic) at the latest; one line of counts.
    `deps` is the answer's own (`resources`): the model that answered writes it, in the slot and
    with the credential of its request."""
    started = time.monotonic()
    with use_span(owner.span, end_on_exit=False):
        outcome = await chat_compact.write_summary(
            due, turn_record.named("chat_compact", deps.llm.chat), deps.settings,
            lambda: until - time.monotonic(), partial(_named_last, owner))
    log.info(json_log(owner.request.state.request_id, "chat_compact",
                      elapsed_ms=int((time.monotonic() - started) * 1000), **outcome.log_fields(),
                      **({"model_id": deps.settings.llm_model_id} if deps.settings.llm_model_id else {})))
    return outcome


async def _summary_frames(
    owner: _RequestSpan, due: chat_compact.Plan, deps: AnswerCoreDeps, chat_id: str,
    llm_model: str, step: int, seconds: float,
) -> AsyncGenerator[str]:
    """The frames between a finished answer and [DONE] while its chat is summarised: one step, the
    keepalive, and the block (or the failure line) as one content delta. A client that leaves
    cancels it."""
    yield format_openai_progress(chat_id, llm_model, step, "compacting", "started")
    work = asyncio.ensure_future(_write_summary(owner, due, deps, time.monotonic() + seconds))
    try:
        while not (await asyncio.wait({work}, timeout=KEEPALIVE_INTERVAL_S))[0]:
            yield KEEPALIVE_FRAME
        try:
            text = work.result().text
        except Exception as exc:  # noqa: BLE001 - the answer is complete: nothing may fail it now
            log.error(json_log(owner.request.state.request_id, "chat_compact", error=error_type(exc)))
            text = f"\n\n{chat_compact.FAILED_LINE}"
    finally:
        await _stop_work(work)
    yield format_openai_chunk(chat_id, llm_model, delta_content=text)
    yield format_openai_progress(chat_id, llm_model, step, "compacting", "done")


async def _chat_response(
    req: ChatRequest, response: Response, owner: _RequestSpan, groups: frozenset[str], scope: Scope,
) -> Response | ChatCompletionsResponse:
    root_span = owner.span
    request_id = owner.request.state.request_id
    started = owner.started
    level = None if req.level is None else _level_of(req, req.level)
    if req.level is not None and level is None:
        raise AppError(422, *EFFORT_NOT_OFFERED)
    model = await _choose_model(owner, req.model_id if level is None else level.model)
    settings = _settings_of(model)
    depth = req.reasoning_depth if level is None else cast(ReasoningDepth, level.effort)
    effort = req.reasoning_effort if depth is None else settings.reasoning_depth_effort(depth)
    require_offered_effort(effort, settings)
    if require_state_of_play(req):
        return _state_of_play_response(req, owner, model, groups, effort)
    if (ordered := _job_order(req, owner, groups, settings)) is not None:
        drafts = isinstance(ordered, program_orders.Draft)
        own = None if not drafts else resources(
            model, _require_reasoning_model(request_id, model, groups, owner.endpoint), scope=Scope.nothing())
        return owner.stream(_job_stream(owner, ordered, settings.require_reasoning_model(), own), keepalive=True, media_type="text/event-stream")
    require_research_mode(req.research_mode, settings)
    observed = _observed_before(req.messages, req.history.summary)
    owner.said_before = req.said_before()
    owner.said = tuple(m.content for m in req.messages if m.role == "user")
    tools = (require_tool_research(owner, req, model, groups) if level is None
             else level_tools(owner, req, level, model, groups, observed))
    if tools.research and settings.tool_research_deadline_s > 0:
        # The mode's own operation deadline (ADR-0017 D6) bounds the turn from here on.
        owner.rebound(settings.tool_research_deadline_s)
    start = _investigation_start(req, tools.catalogue, level, settings) if tools.research else None
    local = replace(await _prepare_chat_local(
        owner, model, groups, req.messages if start is None else start.messages, req.splunk_context, scope), start=start)
    # A log holds what earlier rounds read, also where the round was stopped before its list of reads.
    earlier_round: Literal["other"] | None = "other" if start is not None and start.state.round > 1 else None
    facts = TurnFacts(
        model=model, groups=groups, key_class=caller_key.used(), build=local.build,
        question=local.turn.query, chat=_chat_mark(owner.request, req), origin=req.origin,
        observed_before=observed or earlier_round, tools=tools, level=level,
        # High without the tool stage has research mode's: a turn never runs both.
        research_mode=bool(req.research_mode) if level is None else (
            level.name == "high" and not tools.research
            and settings.research_mode_enabled and settings.offers_mode("research")),
    )
    owner.facts, owner.record_endpoint = facts, "chat_stream" if req.stream else "chat"
    if req.stream:
        if not req.images:
            _require_embed_legs(owner, local, req.splunk_context)
        # The response starts here, before anything that waits on the model, the embedder,
        # Qdrant or the z/OS bridge (ADR-0017 D6): that work runs inside the stream.
        return _chat_stream_first(req, owner, effort, local, facts)
    # A buffered answer is one JSON document with a real status (never a tool-research turn:
    # `tool_research_stream_only`).
    deps, llm_model = local.deps, local.llm_model
    core_input = await _prepare_chat_remote(
        owner,
        local,
        splunk_context=req.splunk_context,
        product=req.product,
        version=req.version,
        temperature=req.temperature,
        reasoning_effort=effort,
        images=req.images,
        research_mode=facts.research_mode,
        summary=req.history.summary,
    )
    hits, kind, timings = core_input.hits, core_input.query_kind, core_input.timings
    assert hits is not None and kind is not None and timings is not None, "retrieval sets all three"
    images = core_input.images
    await _attach_zos_observation(owner, core_input, facts, core_input.query)

    if any(not math.isfinite(h.score) for h in hits):
        # Strict JSON: a NaN/Infinity score would 500 in the encoder.
        raise AppError(502, "upstream_error", "retrieval failed")
    output = await _execute_core_or_raise(
        core_input, deps, owner, "chat", "chat_answer", kind, len(hits)
    )

    _alert_finish_reason_non_stop(request_id, output.finish_reason)

    if not output.hits:
        _record_no_hits(owner, "chat", kind, output)
        with use_span(root_span, end_on_exit=False):
            root_span.set_attributes({"rag.query_kind": kind, "rag.hits": 0})
            log.info(json_log(request_id, "chat", query_kind=kind, hits=0,
                              **_limited_fields(timings), **_identity_fields(facts)))
        _record_feedback(owner, facts, "chat", output, _with_image_fields(
            _output_log_fields(facts, output, kind, timings, started, stream=False), images), lambda: output.answer)
        return _chat_json(images, ChatCompletionsResponse(
            id=f"chatcmpl-{request_id}",
            created=int(time.time()),
            model=llm_model,
            choices=[
                ChatCompletionChoice(
                    index=0,
                    message=ChatMessageResponse(role="assistant", content=output.answer),
                    finish_reason="stop",
                )
            ],
            usage=TokenUsage(),
            hits=[],
            **_answer_metadata(output),
        ), {**_zos_fields(owner, facts, output), **_research_fields(owner), **_stage_fields(owner, output)})

    content = output.answer
    # parse_answer moves script fences into `script`; buffered chat clients read only content,
    # so the script returns as one language-tagged fence. Streams keep raw deltas.
    if output.script_check is not None:
        content = output.script_check.with_scripts(content)
    elif output.script is not None:
        content += f"\n\n```{output.script_lang or ''}\n{output.script}\n```"
    content += _cut_off_text(output) + numbers_text(output.excerpt_numbers)
    if output.citations:
        if settings.answer_currency_line_enabled:
            content += currency_text(currency_lines(output.citations, output.hits))
        content += "\n\n**Citations:**\n" + "\n".join(f"- {c}" for c in output.citations)
    if output.same_code:
        content = f"{SAME_CODE_LINE}\n\n{content}"

    with use_span(root_span, end_on_exit=False):
        fields = _with_image_fields(
            _output_log_fields(facts, output, kind, timings, started, stream=False), images)
        log.info(json_log(request_id, "chat", **fields))
        _record_feedback(owner, facts, "chat", output, fields, lambda: content)
    _record_answered(owner, "chat", kind, output, llm_model)
    if ((due := _compaction_due(req, output, deps.settings)) is not None
            and (seconds := _summary_seconds(owner, own_period=False)) is not None):
        content += (await _write_summary(owner, due, deps, time.monotonic() + seconds)).text

    return _chat_json(images, ChatCompletionsResponse(
        id=f"chatcmpl-{request_id}",
        created=int(time.time()),
        model=llm_model,
        choices=[
            ChatCompletionChoice(
                index=0,
                message=ChatMessageResponse(role="assistant", content=content),
                finish_reason=output.finish_reason,
            )
        ],
        usage=output.usage,
        hits=output.hits,
        **_answer_metadata(output),
    ), {**_zos_fields(owner, facts, output), **_research_fields(owner), **_stage_fields(owner, output),
        **_reading_fields(owner), **_omitted_fields(output, deps.settings),
        **_same_code_fields(output)})


# An order for a job (docs/agent.md#zos-jobs): how long the connector may work on it, and what a turn must have left for one.
JOB_WITHIN_S = 45.0
JOB_WITHIN_MIN_S = 10.0
# Of each system in the list of a user's tasks, which waits for the slowest one.
LIST_WITHIN_S = 12.0


# What an order for a z/OS test system leads to: one call of a connector or of the worker of the goals, several at once, a model that
# writes tests first, or a text.
type _Ordered = job_orders.Call | goal_orders.Order | tuple[job_orders.Call | goal_orders.Order, ...] | program_orders.Draft | str


def _job_order(req: ChatRequest, owner: _RequestSpan, groups: frozenset[str], settings: Settings) -> _Ordered | None:
    """The order for a job, or about a program where a system has them, that the newest message is, or the text that answers it; None for
    every other turn, which goes on as before. This is the only way to a job: no tool, plan, investigation, replay or earlier message
    leads here. The user's groups are asked at each order and each reading of a result, by the jobs permission alone."""
    systems = settings.several_systems()
    # A command about a task never reaches the model that answers from the manuals, whatever keeps it from being one.
    command = bool(settings.goals_url) and req.messages[-1].role == "user" and goal_orders.is_command(req.messages[-1].content)
    if command and not req.stream:
        raise AppError(422, *goal_orders.STREAM_ONLY)
    if systems is None or not any(one.jobs for one in systems.connectors):
        return program_orders.NOT_OPEN if command else None
    if not req.stream or req.images:
        return goal_orders.NO_PICTURE if command else None
    tag = entry_tag("zos_read", settings, headers := owner.request.scope.get("headers") or ()) or entry_tag(
        "tool_research", settings, headers)
    owner.job_systems = systems.job_systems(groups) if tag is not None else {}
    permitted = tuple(owner.job_systems)
    *before, newest = req.messages
    if newest.role != "user":
        return None
    written, allowed, refusal = systems.programs, permitted, job_orders.NOT_OPEN
    programs = {name: written[place] for name, place in owner.job_systems.items() if place in written}
    order: _Ordered | None = my_tasks.order(newest.content, permitted, programs, tag or "", goals=bool(settings.goals_url))
    if isinstance(order, tuple) and settings.goals_url and tag:  # who may order nowhere now still has the goals that they gave
        return (*order, goal_orders.Order("mine", tag, tuple(sorted(groups))))
    if order is None and (written or command):
        allowed, refusal = tuple(programs), program_orders.NOT_OPEN
        if settings.goals_url:
            order = goal_orders.order(newest.content, before, allowed, tag or "", groups)
        if order is None:
            order = program_orders.order(newest.content, before, programs, tag or "")
    if order is None:
        allowed, refusal = permitted, job_orders.NOT_OPEN
        read_there = systems.dumps
        dumps = tuple(name for name, place in owner.job_systems.items() if place in read_there)
        found = job_orders.read(newest.content, permitted, dumps if read_there else None)
        order = job_orders.prepare(found, before, permitted, dumps) if isinstance(found, job_orders.Order) else found
    if order is None and settings.goals_url and tag:
        return goal_orders.meant(newest.content, before, tag, groups)
    if order is None or allowed or isinstance(order, goal_orders.Order):
        return order
    log.info(json_log(owner.request.state.request_id, "tool_permission", outcome="refused", source="zos_jobs",
                      reason="not_from_the_pipe" if tag is None else "not_in_group" if groups else "no_groups", audit_tag=tag))
    return refusal


async def _job_stream(
    owner: _RequestSpan, order: _Ordered, llm_model: str, own: AgentResources | None,
) -> AsyncIterator[str]:
    """The answer to an order for a job or about a program: fixed text and what the system holds, with no search. A model is asked only
    for the tests of a proposal that has none (`own`). The connector is called once whatever comes back. The step of a job is stated
    before that call, so the docs Pipe never asks this turn again (docs/agent.md#asking-once-more). An order about a program does nothing
    twice, so its step is one that the Pipe repeats. Nothing of the turn is recorded."""
    request_id = owner.request.state.request_id
    chat_id = f"chatcmpl-{request_id}"
    owner.before_answer = True
    step = 1
    if isinstance(order, program_orders.Draft):
        assert own is not None
        yield format_openai_progress(chat_id, llm_model, step, "planning", "started")
        try:
            order = await _draft_tests(owner, own, order)
        except Exception as exc:  # noqa: BLE001 - the stream's fixed-text boundary
            owner.stream_terminal = True
            _record_stream_failure(owner, "chat", "program_tests", "unknown", 0, exc)
            yield format_openai_error(*stream_error_fields(exc))
            yield format_openai_done()
            return
        yield format_openai_progress(chat_id, llm_model, step, "planning", "done")
        step += 1
    orders: list[str] = []  # only the connectors' own sentences offer any
    if isinstance(order, str):
        text = order
        log.info(json_log(request_id, "job_order", outcome="answered"))
    else:
        kind = "read" if isinstance(order, tuple) else "planning" if isinstance(order, goal_orders.Order) or order.about_program else "job"
        yield format_openai_progress(chat_id, llm_model, step, kind, "started")
        text, orders = await (_my_tasks(owner, order) if isinstance(order, tuple) else _order_goal(owner, order)
                              if isinstance(order, goal_orders.Order) else _order_job(owner, order))
        yield format_openai_progress(chat_id, llm_model, step, kind, "done")
    owner.answer_begins()
    owner.stream_terminal = True
    yield format_openai_chunk(chat_id, llm_model, delta_content=text)
    _record_endpoint(owner.request, "chat", "ok", owner.started, hits=0)
    goal = isinstance(order[-1] if isinstance(order, tuple) else order, goal_orders.Order)
    yield format_openai_chunk(chat_id, llm_model, finish_reason="stop", extra=job_orders.final_fields(orders, goal))
    yield format_openai_done()


async def _draft_tests(
    owner: _RequestSpan, own: AgentResources, draft: program_orders.Draft,
) -> job_orders.Call | str:
    """The proposal with tests that the model of the chat wrote from the request alone, or the answer where none can be used. Code reads
    and checks them; the user sees them all and agrees to them, or not."""
    settings, last = own.settings, ""
    fault: Exception | None = None
    for _ in range(program_orders.DRAFTS_MAX):
        prompt = draft.prompt(last, fault)
        last, ended = await _whole_text(
            owner, own, "program_tests", [ChatMessage(role="system", content=prompt.system), ChatMessage(role="user", content=prompt.user)],
            settings.llm_reasoning_effort_complex, settings.llm_temperature,
            program_orders.DRAFT_TOKENS + settings.llm_thinking_reserve_tokens_complex)
        try:
            return draft.with_tests(last, ended.finish_reason)
        except program_orders.NOT_USABLE as exc:
            fault = exc
    return program_orders.no_tests(fault)


async def _my_tasks(owner: _RequestSpan, asked: tuple[job_orders.Call | goal_orders.Order, ...]) -> tuple[str, list[str]]:
    calls = [one for one in asked if isinstance(one, job_orders.Call)]
    replies, goals = await asyncio.gather(
        asyncio.gather(*(_ask_connector(owner, call, LIST_WITHIN_S) for call in calls)),
        asyncio.gather(*(goal_orders.mine(_settings_of(None), one) for one in asked if isinstance(one, goal_orders.Order))))
    return my_tasks.answer(list(zip(calls, replies, strict=True)), goals[0] if goals else (), utc_now())


async def _order_goal(owner: _RequestSpan, order: goal_orders.Order) -> tuple[str, list[str]]:
    reply = await goal_orders.ask(_settings_of(None), order)
    log.info(json_log(owner.request.state.request_id, "goal_order", outcome="answered" if reply is not None else "no_answer",
                      order=order.action, task=((reply or {}).get("task") or {}).get("code") or order.code, audit_tag=order.owner))
    return goal_orders.answer(order, reply, utc_now())


async def _order_job(owner: _RequestSpan, call: job_orders.Call) -> tuple[str, list[str]]:
    """The answer to an order, and the orders that it offers."""
    reply = await _ask_connector(owner, call)
    if isinstance(reply, str):
        return reply, []
    # A button of the docs Pipe takes a system alone, and `job_orders.place` finds the account in this answer.
    if call.about_program:
        return program_orders.answer(call, reply), job_orders.offered(program_orders.sentences(reply), bare(call.system))
    return job_orders.answer(call, reply, utc_now()), job_orders.offered(reply["text"], bare(call.system))


async def _ask_connector(owner: _RequestSpan, call: job_orders.Call, most_s: float = JOB_WITHIN_S) -> Mapping[str, Any] | str:
    """The connector's reply to an order, or what to say where there is none."""
    settings, client = _settings_of(None), zowe_mcp
    left = owner.remaining()
    within_s = most_s if left is None else min(most_s, left - JOB_REPLY_S - 2.0)
    action, place = call.request["action"], owner.job_systems.get(call.system, call.system)
    sends = action in ("assemble", "disassemble", "dump")
    outcome, reply, text = "not_sent", {}, ""
    if settings.zowe_mcp_dry_run:
        text = job_orders.DRY_RUN
    elif not isinstance(client, SystemsZoweMCP) or within_s < JOB_WITHIN_MIN_S:
        text = job_orders.NO_TIME if isinstance(client, SystemsZoweMCP) else job_orders.NOT_REACHED.format(system=call.system)
    else:
        try:
            reply = await asyncio.to_thread(client.order_job, place, call.request, within_s)
            outcome = "answered"
        except ZoweMCPError as exc:
            outcome = exc.code
            if call.about_program:
                text = program_orders.NOT_REACHED if outcome == "not_sent" else program_orders.NO_ANSWER
            else:
                text = job_orders.NOT_REACHED if outcome == "not_sent" else job_orders.NO_ANSWER if sends else job_orders.NO_ANSWER_READ
            text = text.format(system=call.system)
    headers = owner.request.scope.get("headers") or ()
    log.info(json_log(
        owner.request.state.request_id, "job_order", outcome=outcome, order=action, **logged_system(place),
        job=reply.get("id") or call.request.get("id"), submitted=reply.get("submitted"),
        audit_tag=entry_tag("zos_read", settings, headers) or entry_tag("tool_research", settings, headers)))
    return text or reply


def require_state_of_play(req: ChatRequest) -> bool:
    """Whether this turn writes a state of play (docs/agent.md#state-of-play), decided before any
    model, search or z/OS call. Each refusal is a fixed 422; the mode reads chat text only, so
    research, tool research, images and a Splunk context are refused with it."""
    if req.state_of_play is None:
        return False
    if not settings.state_of_play_enabled:
        raise AppError(422, *state_of_play.DISABLED)
    if not req.state_of_play:
        return False
    if not req.stream:
        raise AppError(422, *state_of_play.STREAM_ONLY)
    if req.research_mode or req.tool_research or req.images or req.splunk_context is not None:
        raise AppError(422, "invalid_request", "request body failed validation")
    return True


def _state_of_play_response(
    req: ChatRequest, owner: _RequestSpan, model: ServedModel | None, groups: frozenset[str],
    effort: ReasoningEffort | None,
) -> StreamingResponse:
    """A state of play: the chat is checked, framed and cut to the window before the headers,
    then one streamed model call. No serving gate, retrieval, embedding, history packing, z/OS
    read or feedback record; the request-size guard applied at validation."""
    settings = _settings_of(model)
    request_id = owner.request.state.request_id
    try:
        prepare_chat_turn(req.messages)
    except InvalidChatTurn as exc:
        log.warning(json_log(request_id, "invalid_chat_turn", reason=error_type(exc)))
        raise AppError(422, "invalid_request", "request body failed validation") from exc
    credential = _require_reasoning_model(request_id, model, groups, owner.endpoint)
    llm_model = settings.require_reasoning_model()
    cap = settings.state_of_play_max_tokens + settings.llm_thinking_reserve_tokens_simple
    try:
        draft = state_of_play.plan(
            req.messages, strip_zos=settings.state_of_play_zos_strip_enabled,
            room_tokens=settings.llm_max_model_len - cap - settings.llm_token_safety_margin,
            drop_excerpt_numbers=settings.answer_excerpt_numbers_enabled,
        )
    except state_of_play.ObservationChat:
        raise AppError(422, *state_of_play.OBSERVATION_CHAT) from None
    except state_of_play.TooLargeForWindow:
        log.warning(json_log(request_id, "state_of_play", error="PromptBudgetExceeded"))
        raise AppError(
            422, "prompt_budget_exceeded", "prompt exceeds the model token budget"
        ) from None
    temperature = req.temperature if req.temperature is not None else settings.llm_temperature
    owner.before_answer = True
    return owner.stream(
        _state_of_play_stream(
            owner, resources(model, credential, scope=Scope.nothing()), draft,
            effort or settings.llm_reasoning_effort_simple, temperature, cap, llm_model,
        ),
        keepalive=True,
        media_type="text/event-stream",
    )


async def _whole_text(
    owner: _RequestSpan, own: AgentResources, kind: str, messages: list[ChatMessage], effort: str, temperature: float, cap: int,
) -> tuple[str, ModelDone]:
    """One streamed model call read to its end within the request's deadline: its text, and how it ended. Raises for one without an end."""
    parts: list[str] = []
    done: ModelDone | None = None
    events = turn_record.named_stream(kind, core_deps(own).llm.stream)(messages, effort, temperature, cap)
    bounded = _deadline_iter(owner, events)
    try:
        async for item in bounded:
            if isinstance(item, ModelDone):
                done = item
            else:
                parts.append(item.delta)
    finally:
        await bounded.aclose()
        await events.aclose()
    if done is None:
        raise TruncatedStreamError(len(parts), REASON_MISSING_FINISH)
    return "".join(parts), done


async def _state_of_play_stream(
    owner: _RequestSpan, own: AgentResources, draft: state_of_play.Draft, effort: str,
    temperature: float, cap: int, llm_model: str,
) -> AsyncIterator[str]:
    """The label first; the model's text whole once it has ended (a citations section of its own
    is removed, which needs all of it), then the coverage line and the carried-over citations;
    the final frame of an unverified draft. The keepalive holds the wait. A failure after the
    label is the stream's error frame (stream first)."""
    request_id = owner.request.state.request_id
    chat_id = f"chatcmpl-{request_id}"
    yield format_openai_chunk(chat_id, llm_model, delta_content=f"{state_of_play.LABEL}\n\n")
    owner.answer_begins()
    try:
        text, done = await _whole_text(owner, own, "state_of_play", draft.messages, effort, temperature, cap)
    except Exception as exc:  # noqa: BLE001 - the stream's fixed-text boundary
        owner.stream_terminal = True
        _record_stream_failure(owner, "chat", "state_of_play", "unknown", 0, exc)
        yield format_openai_error(*stream_error_fields(exc))
        yield format_openai_done()
        return
    finish, ttft_ms = done.finish_reason, done.ttft_ms
    owner.stream_terminal = True
    body = state_of_play.draft_body(text)
    # A draft the model did not finish, or left empty, is marked as an ordinary answer cut the
    # same way is; an empty one gets no coverage or citations, so it never reads as a draft.
    state = ("unverified_draft" if finish == "stop" and body.strip()
             else "generation_incomplete")
    if body.strip():
        yield format_openai_chunk(chat_id, llm_model, delta_content=draft.closing(body))
    _record_endpoint(owner.request, "chat", "ok", owner.started, hits=0, ttft_ms=ttft_ms,
                     llm_model=llm_model, verification_state=state)
    log.info(json_log(request_id, "chat", mode="state_of_play", stream=True,
                      finish_reason=finish, verification_state=state, **draft.log_fields()))
    yield format_openai_chunk(
        chat_id, llm_model, finish_reason=finish, extra=state_of_play.final_fields(state)
    )
    yield format_openai_done()
