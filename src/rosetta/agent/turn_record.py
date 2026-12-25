# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The turn record (docs/agent.md#turn-record): every model call and every tool or retrieval call
of one turn, in the order they started, with its start offset and duration, and for a model call
its kind, the tokens the endpoint reported, the cap and effort sent, the time to the first token
and a finish class; for a tool call its name, an outcome class, the items, characters and bytes
it returned and the characters of it the answer prompt kept. At the end of the turn one
`turn_calls` log line and the turn span's `rag.turn_*` attributes carry the calls and the
totals; each call is one `model.call` or `tool.call` span under the span that was current
when it started.

Counts, durations and closed words, and what the operator configured to answer the turn (the
model's id and name, its window and the settings digest, `note_model`): no text a user, a
manual, a source or a model wrote, no model name an endpoint reported, no endpoint or secret.
The record observes and never steers: nothing here raises into a turn, changes a request or a
reply, or waits; a fault inside it is caught at this module's boundary and logged as one fixed
line (`turn_record_fault`, the error class only).

One record per HTTP request, bound where the request id is bound (`app.RequestIdentityMiddleware`)
in a context variable, so concurrent turns in one process never share one, and tasks and
worker threads a turn starts (`asyncio.create_task`, `asyncio.to_thread` copy the context)
record into their own turn's record. A call that still runs when the turn ends is recorded as
`unfinished`; anything it reports later is dropped."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import statistics
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Final

from opentelemetry import trace

from rosetta import call_parts
from rosetta.config import TOOL_RESEARCH_TOOL_SOURCES
from rosetta.logs import error_type, json_log
from rosetta.ports import RERANK_FAILED, WORD_SEARCH_ONLY
from rosetta.tracing import bind_module_tracer, start_span

LOGGER_NAME: Final = "rosetta.turn_calls"
log = logging.getLogger(LOGGER_NAME)
tracer: trace.Tracer = trace.get_tracer("rosetta.agent")
bind_module_tracer(__name__, "tracer", "rosetta.agent")

# The model calls a turn makes, named by the call site (`model_kind`); a call no site named is
# `other`, so it is still recorded and a test can find the site.
MODEL_KINDS: Final = frozenset({
    "answer", "tool_planning", "research_planning", "candidate_selection",
    "image_read", "state_of_play", "chat_compact", "prompt_count", "other",
})
# The tool and retrieval calls: the first retrieval, a model-written or research search of the
# manuals, the source tools of ADR-0017's table, and the optional retrieval stages.
TOOL_NAMES: Final = frozenset({
    "retrieval", "manuals_search", "dataset_read", "member_list", "splunk_search", "read_file",
    "read_job_log", "job_status", "jes_spool_read", "identifier_lookups", "neighbour_expansion",
    "near_passages", "document_front", "read_whole", "splunk_explore", "dataset_list", "dataset_lines", "not_filed",
})
OUTCOMES: Final = frozenset({
    "ok", "empty", "refused", "unavailable", "timeout", "cancelled", "error", "fallback",
    "unfinished",
})
FINISH_CLASSES: Final = frozenset({"stop", "length", "content_filter", "tool_calls"})
EFFORTS: Final = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
_WORD_MAX: Final = 48

_TURN: contextvars.ContextVar[TurnRecord | None] = contextvars.ContextVar(
    "rosetta_turn_record", default=None)
_KIND: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "rosetta_model_kind", default=None)
_ATTEMPT: contextvars.ContextVar[ModelCall | None] = contextvars.ContextVar(
    "rosetta_model_attempt", default=None)

_TOOL: contextvars.ContextVar[ToolCall | None] = contextvars.ContextVar(
    "rosetta_tool_call", default=None)


def _fault(record: TurnRecord | None, exc: BaseException) -> None:
    """The one line a fault inside the record writes, once per turn; never raises."""
    try:
        if record is not None:
            if record.faulted:
                return
            record.faulted = True
        log.warning(json_log(record.request_id if record is not None else "unknown",
                             "turn_record_fault", error=error_type(exc)))
    except Exception:  # noqa: BLE001, S110 — the record never fails a turn
        pass


def _word(value: object, allowed: frozenset[str], other: str = "other") -> str:
    return value if isinstance(value, str) and value in allowed else other


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def finish_class(finish: object) -> str | None:
    """The finish reason as a closed word: the four the OpenAI shape defines, else `other`;
    None when no finish arrived. An upstream string is never recorded as it is."""
    if finish is None:
        return None
    return _word(finish, FINISH_CLASSES)


def _outcome_of(exc: BaseException | None) -> str:
    if exc is None:
        return "ok"
    if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
        return "cancelled"
    if isinstance(exc, TimeoutError):
        return "timeout"
    # The model client's own timeout classes (httpx) and the agent's model_timeout.
    from rosetta.agent.answer import is_model_timeout

    try:
        return "timeout" if is_model_timeout(exc) else "error"
    except Exception:  # noqa: BLE001
        return "error"


class _Entry:
    """One call: the fields of its line, its clock and its span."""

    __slots__ = ("fields", "span", "t0", "t1")

    def __init__(self, fields: dict[str, Any], t0: float, span: trace.Span | None) -> None:
        self.fields, self.t0, self.t1, self.span = fields, t0, None, span

    def line(self, started: float, now: float) -> dict[str, Any]:
        t1 = self.t1 if self.t1 is not None else now
        out = {"at_ms": max(0, int((self.t0 - started) * 1000)),
               "ms": max(0, int((t1 - self.t0) * 1000)), **self.fields}
        if self.t1 is None:
            out["outcome"] = "unfinished"
        return out


class TurnRecord:
    """The calls of one turn. Thread-safe: worker threads and tasks of the turn add to it."""

    def __init__(self, request_id: str, started: float,
                 clock: Any = time.monotonic) -> None:
        self.request_id = request_id
        self.started = started
        self.clock = clock
        self.lock = threading.Lock()
        self.entries: list[_Entry] = []
        self.by_observation: dict[int, _Entry] = {}
        self.sealed = False
        self.faulted = False
        self.stop: str | None = None
        self.refused: list[list[int | str]] = []
        self.first_read: str | None = None
        # What the operator configured to answer the turn; empty until `note_model`.
        self.identity: dict[str, str | int] = {}
        self.model_attributes: dict[str, str | int] = {}

    def open(self, fields: dict[str, Any], span_name: str,
             attributes: Mapping[str, Any]) -> _Entry | None:
        if self.sealed:
            return None
        span = start_span(tracer, span_name, attributes=dict(attributes))
        entry = _Entry(fields, self.clock(), span)
        with self.lock:
            if self.sealed:
                span.end()
                return None
            self.entries.append(entry)
        return entry

    def close(self, entry: _Entry, **fields: Any) -> None:
        with self.lock:
            if self.sealed or entry.t1 is not None:
                return
            t1 = entry.t1 = self.clock()
            entry.fields.update({k: v for k, v in fields.items() if v is not None})
        span = entry.span
        if span is not None:
            try:
                span.set_attributes(_span_attributes(entry.fields, t1 - entry.t0))
                if entry.fields.get("outcome") not in ("ok", "empty"):
                    span.set_status(trace.Status(trace.StatusCode.ERROR,
                                                 str(entry.fields.get("outcome"))))
            finally:
                span.end()


def current() -> TurnRecord | None:
    return _TURN.get()


@contextmanager
def bound(request_id: str, started: float) -> Iterator[TurnRecord]:
    """The request's record, current for everything the request runs (set and reset in the
    one task the request's ASGI call runs in)."""
    record = TurnRecord(request_id, started)
    token = _TURN.set(record)
    try:
        yield record
    finally:
        _TURN.reset(token)


@contextmanager
def model_kind(kind: str) -> Iterator[None]:
    """Name the model calls made inside as `kind` (one of MODEL_KINDS). Wrap the call only,
    never a `yield`: a stream takes its kind when it is created (`ModelAdapter.stream`)."""
    token = _KIND.set(kind if kind in MODEL_KINDS else "other")
    try:
        yield
    finally:
        _KIND.reset(token)


def _span_attributes(fields: Mapping[str, Any], seconds: float) -> dict[str, Any]:
    """The call's facts as span attributes: GenAI semantic-convention names where one exists,
    `rag.call_*` otherwise."""
    out: dict[str, Any] = {"rag.call_ms": int(seconds * 1000)}
    names = {
        "kind": "rag.call_kind", "tool": "gen_ai.tool.name", "outcome": "rag.call_outcome",
        "attempt": "rag.call_attempt", "effort": "rag.call_effort",
        "cap": "gen_ai.request.max_tokens", "stream": "gen_ai.request.stream",
        "prompt_tokens": "gen_ai.usage.input_tokens",
        "completion_tokens": "gen_ai.usage.output_tokens",
        "reasoning_tokens": "gen_ai.usage.reasoning.output_tokens",
        "items": "rag.call_items", "chars": "rag.call_chars", "bytes": "rag.call_bytes",
        "step": "rag.call_step",
    }
    for key, name in names.items():
        value = fields.get(key)
        if value is not None:
            out[name] = value
    if fields.get("finish") is not None:
        out["gen_ai.response.finish_reasons"] = [fields["finish"]]
    if fields.get("ttft_ms") is not None:
        out["gen_ai.response.time_to_first_chunk"] = fields["ttft_ms"] / 1000
    return out


# ---- model calls ---------------------------------------------------------------------------

class ModelCall:
    """One model call as the adapter makes it, one entry per HTTP attempt: the client marks a
    recovery ask (`note_fallback`), which ends the attempt before it as `fallback` and starts
    the next. Every method is safe to call on a sealed or faulted record."""

    def __init__(self, record: TurnRecord, kind: str, *, stream: bool, cap: int | None,
                 effort: str | None) -> None:
        self.record = record
        self.kind = kind
        self.cap = cap
        self.effort = effort
        self.attempt = 0
        self.attempt_t0 = 0.0
        self.first_t0 = 0.0
        self.entry: _Entry | None = None
        self.done = False
        self._start(stream)

    def _start(self, stream: bool) -> None:
        self.attempt += 1
        fields: dict[str, Any] = {"type": "model", "kind": self.kind, "attempt": self.attempt,
                                  "stream": stream, "cap": self.cap, "effort": self.effort}
        attributes: dict[str, str | int] = {
            "gen_ai.operation.name": "chat", "rag.call_kind": self.kind, **self.record.model_attributes}
        if self.kind == "prompt_count":
            # No model either: a backend that sums tokens by model would add the count to them.
            attributes = {"rag.call_kind": self.kind}
        self.entry = self.record.open(fields, "model.call", attributes)
        self.attempt_t0 = self.entry.t0 if self.entry is not None else self.record.clock()
        if self.attempt == 1:
            self.first_t0 = self.attempt_t0

    def fallback(self, stream: bool = False) -> None:
        try:
            if self.entry is not None:
                self.record.close(self.entry, outcome="fallback")
            self._start(stream)
        except Exception as exc:  # noqa: BLE001
            _fault(self.record, exc)

    def result(self, finish: object, usage: object, ttft_ms: object) -> None:
        """The reply's facts: finish class, the usage the endpoint reported, time to first
        token (the client's offset from the first attempt, made this attempt's own)."""
        try:
            self.done = True
            if self.entry is None:
                return
            ttft = _count(ttft_ms)
            if ttft is not None:
                ttft = max(0, ttft - int((self.attempt_t0 - self.first_t0) * 1000))
            tokens = {key: _count(getattr(usage, key, None))
                      for key in ("prompt_tokens", "completion_tokens", "reasoning_tokens")}
            if not tokens["prompt_tokens"]:
                # A served call always has a prompt: zero is usage the endpoint did not report
                # (the client fills it with zeros), so the call has no token fields.
                tokens = {}
            self.record.close(self.entry, outcome="ok", finish=finish_class(finish),
                              ttft_ms=ttft, **tokens)
        except Exception as exc:  # noqa: BLE001
            _fault(self.record, exc)

    def end(self, exc: BaseException | None, *, default: str = "ok") -> None:
        """The call is over: an entry not yet closed takes the exception's class, or `default`
        when none left the call."""
        try:
            if self.entry is not None and self.entry.t1 is None:
                outcome = "ok" if self.done else _outcome_of(exc) if exc is not None else default
                self.record.close(self.entry, outcome=outcome)
        except Exception as fault:  # noqa: BLE001
            _fault(self.record, fault)


def model_call(*, stream: bool, cap: int | None, effort: str | None,
               kind: str | None = None) -> ModelCall | None:
    """Open a model call in the current turn's record; None outside a turn or on a fault."""
    record = _TURN.get()
    if record is None or record.sealed:
        return None
    try:
        name = kind or _KIND.get() or "other"
        return ModelCall(record, name if name in MODEL_KINDS else "other", stream=stream,
                         cap=_count(cap), effort=_word(effort, EFFORTS) if effort is not None else None)
    except Exception as exc:  # noqa: BLE001
        _fault(record, exc)
        return None


def current_kind() -> str | None:
    return _KIND.get()


def named[**P, R](kind: str, call: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """`call` (a model call's coroutine function) with its calls named `kind`."""
    async def named_call(*args: P.args, **kwargs: P.kwargs) -> R:
        with model_kind(kind):
            return await call(*args, **kwargs)
    return named_call


def named_stream[**P, R](kind: str, call: Callable[P, R]) -> Callable[P, R]:
    """`call` (`ModelAdapter.stream`, which takes its kind when the stream is created) with
    its streams named `kind`."""
    def named_call(*args: P.args, **kwargs: P.kwargs) -> R:
        with model_kind(kind):
            return call(*args, **kwargs)
    return named_call


@contextmanager
def attempt_scope(call: ModelCall | None) -> Iterator[None]:
    """Make `call` the one a model client's `note_fallback` marks, around one await (never
    across a `yield`)."""
    token = _ATTEMPT.set(call)
    try:
        yield
    finally:
        _ATTEMPT.reset(token)


def note_fallback(stream: bool = False) -> None:
    """Called by the model client when it asks again after a failed or empty stream, by a POST or
    over a second `stream`: the attempt ends as `fallback` and the ask is the call's next one."""
    call = _ATTEMPT.get()
    if call is not None:
        call.fallback(stream)


@contextmanager
def prompt_count(*, cap: int | None) -> Iterator[ModelCall | None]:
    """One remote prompt count (`/tokenize`, or a 1-token completion when `cap` is 1): its
    seconds and outcome; the count itself is set with `counted`."""
    call = model_call(stream=False, cap=cap, effort=None, kind="prompt_count")
    error: BaseException | None = None
    try:
        yield call
    except BaseException as exc:
        error = exc
        raise
    finally:
        if call is not None:
            # A count that returned nothing usable (not served, refused, failed): unavailable.
            call.end(error, default="unavailable")


def ended(call: ModelCall | None, outcome: str) -> None:
    """Close a call's entry with `outcome` (one of OUTCOMES) before it ends."""
    if call is None or call.entry is None:
        return
    try:
        call.done = True
        call.record.close(call.entry, outcome=_word(outcome, OUTCOMES, "error"))
    except Exception as exc:  # noqa: BLE001
        _fault(call.record, exc)


def counted(call: ModelCall | None, tokens: object) -> None:
    if call is None or call.entry is None:
        return
    try:
        call.done = True
        call.record.close(call.entry, outcome="ok", prompt_tokens=_count(tokens))
    except Exception as exc:  # noqa: BLE001
        _fault(call.record, exc)


# ---- tool calls ----------------------------------------------------------------------------

class ToolCall:
    """One tool or retrieval call; the call site states what came back."""

    def __init__(self, record: TurnRecord | None, entry: _Entry | None) -> None:
        self.record, self.entry = record, entry
        self.fields: dict[str, Any] = {}

    def set(self, *, outcome: str | None = None, items: object = None, chars: object = None,
            byte_count: object = None, new_items: object = None,
            legs: Mapping[str, object] | None = None, would_skip: bool = False,
            slot_ms: object = None, tokens: object = None) -> None:
        try:
            if outcome is not None:
                self.fields["outcome"] = _word(outcome, OUTCOMES, "error")
            for key, value in (("items", items), ("chars", chars), ("bytes", byte_count),
                               ("new_items", new_items), ("slot_ms", slot_ms), ("tokens", tokens)):
                if _count(value) is not None:
                    self.fields[key] = value
            if would_skip:
                self.fields["would_skip"] = True
            if legs:
                self.fields["legs"] = {
                    key: value for key, value in legs.items()
                    if isinstance(key, str) and key.isascii() and key.replace("_", "").isalnum()
                    and len(key) <= _WORD_MAX and _count(value) is not None
                }
        except Exception as exc:  # noqa: BLE001
            _fault(self.record, exc)

    def observed(self, observation: object) -> None:
        """A source call's observation: its outcome class, items, characters held and bytes
        read; remembered so the answer prompt can state how many of its characters it kept."""
        try:
            items = getattr(observation, "rows", None)
            if not isinstance(items, int):
                items = getattr(observation, "members", None)
            body = getattr(observation, "body", "")
            has_content = bool(getattr(observation, "has_content", False))
            if not isinstance(items, int):
                items = 1 if has_content else 0
            self.set(outcome=observation_outcome(observation), items=items,
                     chars=len(body) if isinstance(body, str) else None,
                     byte_count=getattr(observation, "byte_count", None))
            if self.record is not None and self.entry is not None:
                with self.record.lock:
                    self.record.by_observation[id(observation)] = self.entry
        except Exception as exc:  # noqa: BLE001
            _fault(self.record, exc)

    def amend(self, *, new_items: int) -> None:
        """A fact of a call that has ended, known only once the calls beside it ended too: of
        the searches one step ran at the same time, how many hits each added is decided in the
        order they were named. Dropped once the turn's record is sealed."""
        try:
            if self.record is None or self.entry is None or _count(new_items) is None:
                return
            with self.record.lock:
                if not self.record.sealed:
                    self.entry.fields["new_items"] = new_items
        except Exception as exc:  # noqa: BLE001
            _fault(self.record, exc)

    def found(self, result: object, new_items: int | None = None) -> None:
        """A retrieval's hits: how many, their characters, any new to the turn, and its legs'
        milliseconds (embed, Qdrant, rerank)."""
        try:
            hits = getattr(result, "hits", None) or []
            chars = sum(len(text) for hit in hits
                        if isinstance(text := getattr(hit, "text", None), str))
            timings = getattr(result, "timings", None)
            self.set(outcome="ok" if hits else "empty", items=len(hits), chars=chars,
                     new_items=new_items,
                     legs={name: value for name, value in timings.items() if name.endswith("_ms")}
                     if isinstance(timings, Mapping) else None)
            for limited in (WORD_SEARCH_ONLY, RERANK_FAILED):
                if isinstance(timings, Mapping) and timings.get(limited):
                    self.fields[limited] = True
        except Exception as exc:  # noqa: BLE001
            _fault(self.record, exc)


def observation_outcome(observation: object) -> str:
    """A source call's outcome class: `ok` with text of the source's own, `empty` when it
    completed without any (a member list matching nothing, an empty file or search, a library
    named without a member), `refused` (denied by a rule), `timeout`, else `unavailable`."""
    if bool(getattr(observation, "has_content", False)):
        brought = getattr(observation, "brought_text", None)
        try:
            return "ok" if brought is None or brought() else "empty"
        except Exception:  # noqa: BLE001
            return "ok"
    outcome, code = getattr(observation, "outcome", None), getattr(observation, "code", None)
    if code == "timeout":
        return "timeout"
    if outcome in ("denied", "refused"):
        return "refused"
    if outcome in ("not_found", "no_target", "empty"):
        return "empty"
    return "unavailable"


class tool_call:
    """Record one tool or retrieval call around its await. An exception leaving the block
    sets the outcome (`timeout`, `cancelled` or `error`) unless the site set one, and is
    re-raised unchanged."""

    def __init__(self, name: str, *, step: int | None = None, active: bool = True) -> None:
        self.name = name if name in TOOL_NAMES else "other"
        self.step = step
        self.active = active
        self.call = ToolCall(None, None)
        self.token: contextvars.Token[ToolCall | None] | None = None

    def __enter__(self) -> ToolCall:
        call = self._opened()
        self.token = _TOOL.set(call)
        return call

    def _opened(self) -> ToolCall:
        record = _TURN.get()
        if record is None or record.sealed or not self.active:
            return self.call
        try:
            fields: dict[str, Any] = {"type": "tool", "tool": self.name}
            if self.step is not None:
                fields["step"] = self.step
            entry = record.open(fields, "tool.call", {"gen_ai.operation.name": "execute_tool",
                                                      "gen_ai.tool.name": self.name})
            self.call = ToolCall(record, entry)
        except Exception as exc:  # noqa: BLE001
            _fault(record, exc)
        return self.call

    def __exit__(self, exc_type: object, exc: BaseException | None, tb: object) -> None:
        call = self.call
        if self.token is not None:
            _TOOL.reset(self.token)
        if call.record is None or call.entry is None:
            return
        try:
            fields = dict(call.fields)
            fields.setdefault("outcome", _outcome_of(exc))
            call.record.close(call.entry, **fields)
        except Exception as fault:  # noqa: BLE001
            _fault(call.record, fault)


def note_parts(result: object) -> None:
    """The parts of the current source call's time, as the gateway or bridge that served it states
    them in `result` (`call_parts`): none when it states none. Called by the source clients, in
    the call's own task or a worker thread of it."""
    call = _TOOL.get()
    if call is None:
        return
    try:
        legs, counts = call_parts.figures(result)
        call.set(legs=legs)
        call.fields.update(counts)
    except Exception as exc:  # noqa: BLE001
        _fault(call.record, exc)


def prompt_kept(observations: Sequence[object], omitted_each: Sequence[int]) -> None:
    """The characters of each source call's text the built answer prompt kept: `observations`
    those that returned text, in the ledger's order, `omitted_each` the window's cut of each
    (`PreparedPrompt.zos_omitted_each`)."""
    record = _TURN.get()
    if record is None:
        return
    try:
        with record.lock:
            if record.sealed:
                return
            for observation, cut in zip(observations, omitted_each, strict=False):
                entry = record.by_observation.get(id(observation))
                body = getattr(observation, "body", None)
                if entry is not None and isinstance(body, str) and _count(cut) is not None:
                    entry.fields["kept_chars"] = max(0, len(body) - cut)
    except Exception as exc:  # noqa: BLE001
        _fault(record, exc)


def note_model(*, model_id: str, name: str | None, settings_digest: str | None,
               context_window: int) -> None:
    """The model that answers this turn, stated once when the request's model is fixed and before
    any call: configured values only, never what an endpoint reported. Without a models file the
    model has no id, and its configured name stands for it."""
    record = _TURN.get()
    if record is None:
        return
    shown = model_id or name
    record.identity = {**({"model_id": shown} if shown else {}),
                       **({"settings_digest": settings_digest} if settings_digest else {}),
                       "context_window": context_window}
    record.model_attributes = {**({"gen_ai.request.model": name} if name else {}),
                               "rag.context_window": context_window}


def turn_id() -> str:
    """The request id of the current turn, for a log line another module writes about it."""
    record = _TURN.get()
    return "unknown" if record is None else record.request_id


def note_stop(stop: object) -> None:
    """The loop's stop reason (a closed word of the tool or research loop)."""
    record = _TURN.get()
    if record is not None and isinstance(stop, str) and stop.isascii() and len(stop) <= _WORD_MAX:
        record.stop = stop


def note_first_read(word: str | None) -> None:
    """With a site map: whether the first z/OS read the model chose brought content (`hit` or
    `miss`), a closed word; None states nothing."""
    record = _TURN.get()
    if record is not None and word in ("hit", "miss"):
        record.first_read = word


def note_refused(step: object, reason: object) -> None:
    """A read a planning reply named and the agent refused before any call (a step that names
    several reads, or any step with the tool loop's replan key on): its step and the fixed
    reason, a closed word of the tool loop. No call was made, so it is no entry of the calls."""
    record = _TURN.get()
    if (record is not None and _count(step) is not None and isinstance(reason, str)
            and reason.isascii() and len(reason) <= _WORD_MAX):
        with record.lock:
            if not record.sealed:
                record.refused.append([step, reason])  # type: ignore[list-item]


# ---- the end of the turn -------------------------------------------------------------------

def _union_ms(intervals: list[tuple[float, float]]) -> float:
    total, end = 0.0, None
    start = 0.0
    for t0, t1 in sorted(intervals):
        if end is None or t0 > end:
            if end is not None:
                total += end - start
            start, end = t0, t1
        else:
            end = max(end, t1)
    if end is not None:
        total += end - start
    return total * 1000


def totals(calls: Sequence[Mapping[str, Any]], intervals: Sequence[tuple[str, float, float]],
           wall_s: float) -> dict[str, Any]:
    """The turn's totals: wall, time in model calls, in tool calls outside them, and the rest
    (unattributed), from the calls' own clocks (`intervals`: type, start, end in seconds) as
    unions, so overlapping calls count once and the three add up to the wall; calls per type;
    tokens of the generating calls (a prompt count's tokens are its count, not a generation, and
    are left out)."""
    model_ms = _union_ms([(t0, t1) for kind, t0, t1 in intervals if kind == "model"])
    either_ms = _union_ms([(t0, t1) for _, t0, t1 in intervals])
    wall_ms = max(wall_s * 1000, either_ms)
    generating = [c for c in calls if c.get("type") == "model" and c.get("kind") != "prompt_count"]
    return {
        "wall_ms": round(wall_ms),
        "model_ms": round(model_ms),
        "tool_ms": round(either_ms - model_ms),
        "unattributed_ms": round(wall_ms - either_ms),
        "model_calls": sum(1 for c in calls if c.get("type") == "model"),
        "tool_calls": sum(1 for c in calls if c.get("type") == "tool"),
        "prompt_tokens": sum(c.get("prompt_tokens") or 0 for c in generating),
        "completion_tokens": sum(c.get("completion_tokens") or 0 for c in generating),
        "reasoning_tokens": sum(c.get("reasoning_tokens") or 0 for c in generating),
    }


def finish(record: TurnRecord | None, span: trace.Span | None, *, outcome: str,
           verification_state: str | None = None) -> None:
    """End the turn's record: seal it, set the totals, the turn's model and the citation
    check's state on the turn's span and write the one `turn_calls` line. Called once, before
    the turn's span ends; never raises."""
    if record is None:
        return
    try:
        with record.lock:
            if record.sealed:
                return
            record.sealed = True
            now = record.clock()
            calls = [entry.line(record.started, now) for entry in record.entries]
            refused = list(record.refused)
            intervals = [(str(entry.fields.get("type")), entry.t0,
                          entry.t1 if entry.t1 is not None else now) for entry in record.entries]
            open_spans = [entry.span for entry in record.entries if entry.t1 is None]
        for open_span in open_spans:
            if open_span is not None:
                open_span.set_attribute("rag.call_outcome", "unfinished")
                open_span.end()
        sums = totals(calls, intervals, max(0.0, now - record.started))
        stop = record.stop
        end = outcome if isinstance(outcome, str) and outcome.isascii() and len(outcome) <= _WORD_MAX else "other"
        if span is not None:
            span.set_attributes({
                **{f"rag.turn_{key}": value for key, value in sums.items()},
                "rag.turn_outcome": end,
                **({"rag.turn_stop": stop} if stop is not None else {}),
                **{f"rag.{key}": value for key, value in record.identity.items()
                   if key != "context_window"},
                **({"rag.verification_state": verification_state} if verification_state else {}),
            })
        log.info(json_log(record.request_id, "turn_calls", calls=calls,
                          totals={**sums, "outcome": end}, stop=stop, **record.identity,
                          **({"refused": refused} if refused else {}),
                          **({"first_read": record.first_read} if record.first_read else {})))
    except Exception as exc:  # noqa: BLE001
        _fault(record, exc)


class _AsRoot(logging.Handler):
    """Hands a line on to the root logger only when the root is enabled for its level, so a
    capture's INFO level prints nothing the run's log level would not."""

    def emit(self, record: logging.LogRecord) -> None:
        root = logging.getLogger()
        if root.isEnabledFor(record.levelno):
            root.handle(record)


@contextmanager
def captured(handler: logging.Handler) -> Iterator[None]:
    """For the block, `handler` gets every `turn_calls` line whatever the log level (the tool
    qualification's and the answer evaluation's in-process runs); the root's handlers get a
    line only when the run's own log level would print it."""
    level, propagate = log.level, log.propagate
    forward = _AsRoot()
    log.addHandler(handler)
    log.addHandler(forward)
    log.setLevel(logging.INFO)
    log.propagate = False
    try:
        yield
    finally:
        log.removeHandler(handler)
        log.removeHandler(forward)
        log.setLevel(level)
        log.propagate = propagate


def _call_name(call: Mapping[str, Any]) -> str:
    name = call.get("kind") if call.get("type") == "model" else call.get("tool")
    return name if isinstance(name, str) and (name in MODEL_KINDS or name in TOOL_NAMES) else "other"


def split(lines: Sequence[Mapping[str, Any]]) -> dict[str, int | str]:
    """The reports' split of recorded turns (the tool qualification per row and per run, the
    answer evaluation per row and overall): turns recorded, the turn's median and worst wall
    milliseconds, the shares of the summed wall time in model calls, in tool calls and
    unattributed (per mille), tokens per turn, and per call kind or tool: calls per turn (one
    decimal, as text), median and worst milliseconds. Numbers and closed words only."""
    turns = [line for line in lines if isinstance(line.get("totals"), Mapping)]
    if not turns:
        return {"turns_recorded": 0}
    walls = [int(line["totals"].get("wall_ms") or 0) for line in turns]
    wall = sum(walls) or 1

    def share(key: str) -> int:
        return round(1000 * sum(int(line["totals"].get(key) or 0) for line in turns) / wall)

    out: dict[str, int | str] = {
        "turns_recorded": len(turns),
        "turn_ms_median": round(statistics.median(walls)),
        "turn_ms_worst": max(walls),
        "share_model_permille": share("model_ms"),
        "share_tool_permille": share("tool_ms"),
        "share_unattributed_permille": share("unattributed_ms"),
    }
    for key in ("prompt_tokens", "completion_tokens", "reasoning_tokens"):
        out[f"{key}_per_turn"] = round(
            sum(int(line["totals"].get(key) or 0) for line in turns) / len(turns))
    by_name: dict[str, list[int]] = {}
    for line in turns:
        for call in line.get("calls") or ():
            if isinstance(call, Mapping):
                by_name.setdefault(_call_name(call), []).append(int(call.get("ms") or 0))
    for name, values in sorted(by_name.items()):
        out[f"{name}_per_turn"] = f"{len(values) / len(turns):.1f}"
        out[f"{name}_ms_median"] = round(statistics.median(values))
        out[f"{name}_ms_worst"] = max(values)
    return out


def parse_line(message: str) -> dict[str, Any] | None:
    """A `turn_calls` line read back (the reports); None for any other line."""
    try:
        payload = json.loads(message)
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("action") != "turn_calls":
        return None
    return payload


# ---- where the time of the source calls went -----------------------------------------------

_PART_WORDS: Final = {
    "slot_ms": "waiting for a slot in the agent", "queue_ms": "waiting for a slot at the service",
    "session_ms": "connection and logon", "source_ms": "the source's own work",
    "transfer_ms": "transfer", "pause_ms": "pauses before further tries",
}


def by_source(lines: Iterable[Mapping[str, Any]]) -> list[tuple[str, int, int, int, str]]:
    """Per source of the tool calls in `lines`: its name, the calls, the median and the slowest
    total in milliseconds (the wait for the agent's own slot included), and the part that took
    most of their time with its share. `not stated` is time no part covers: all of it for a call
    whose service sent no parts."""
    totals_ms: dict[str, list[int]] = {}
    parts: dict[str, dict[str, int]] = {}
    for line in lines:
        for call in line.get("calls") or ():
            source = TOOL_RESEARCH_TOOL_SOURCES.get(str(call.get("tool"))) if isinstance(call, Mapping) else None
            if source is None or source == "manuals":
                continue
            legs = call.get("legs")
            spent = {name: _count(value) or 0 for name, value in
                     {**(legs if isinstance(legs, Mapping) else {}), "slot_ms": call.get("slot_ms")}.items()
                     if name in _PART_WORDS}
            total = (_count(call.get("ms")) or 0) + spent.get("slot_ms", 0)
            totals_ms.setdefault(source, []).append(total)
            sums = parts.setdefault(source, {})
            for name, value in spent.items():
                sums[_PART_WORDS[name]] = sums.get(_PART_WORDS[name], 0) + value
            sums["not stated"] = sums.get("not stated", 0) + max(0, total - sum(spent.values()))
    out = []
    for source, values in sorted(totals_ms.items()):
        most = max(parts[source], key=lambda word: parts[source][word])
        share = round(100 * parts[source][most] / (sum(values) or 1))
        out.append((source, len(values), round(statistics.median(values)), max(values), f"{most} {share}%"))
    return out


def main() -> int:
    """`python -m rosetta.agent.turn_record`: the agent's log on standard input, one line per
    source on standard output."""
    lines = (parse_line(line) for line in sys.stdin)
    print(f"{'source':8} {'calls':>6} {'median ms':>10} {'slowest ms':>11}  largest part")
    for source, calls, median, slowest, part in by_source(line for line in lines if line is not None):
        print(f"{source:8} {calls:6} {median:10} {slowest:11}  {part}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
