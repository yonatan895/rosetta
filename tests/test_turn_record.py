"""The turn record (docs/agent.md#turn-record): one `turn_calls` line and one span per call for
every turn, listing each model and tool call once, in order, with its seconds, tokens and outcome,
never a text; recorded turns through the real agent app over the qualification's fixture
sources, and the model client over a mock transport. Hermetic."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import re
import sys
import threading
from pathlib import Path

import httpx2
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import ProxyTracer, Tracer

from rosetta import call_parts
from rosetta import tracing as tracing_mod
from rosetta.agent import turn_record
from rosetta.agent.answer import HttpxLLMClient
from rosetta.agent.model_adapter import ModelAdapter
from rosetta.config import Settings
from rosetta.eval import tool_qualification as tq
from rosetta.ports import ChatMessage
from tests.fakes import settings_kw
from tests.helpers_agent_local import _FALLBACK
from tests.test_tool_qualification import (
    DONE,
    SPLUNK_ENV,
    Scripted,
    _gl,
    _list,
    _read,
    _search,
    _smf,
)

MARK = "ZQMARK"
_POD = {**SPLUNK_ENV, "TOOL_RESEARCH_GITLAB_URL": "http://site-gitlab.invalid",
        "TOOL_RESEARCH_GITLAB_SECRET": "c" * 40, "TOOL_RESEARCH_MAX_STEPS": "8"}


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.lines: list[dict] = []
        self.raw: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.raw.append(record.getMessage())
        line = turn_record.parse_line(record.getMessage())
        if line is not None:
            self.lines.append(line)


@pytest.fixture
def recorded(monkeypatch):
    """Every turn_calls line and fault line, and the spans of the turn's tree (once `traced()`
    is called inside the agent's lifespan, which binds its own tracers)."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    def traced() -> None:
        # Every module tracer the lifespan binds (tracing.bind_module_tracer), as one provider
        # binds them in production: a tracer left on another provider (an earlier test's)
        # would parent a call span on a span this exporter never sees.
        for name, attr, scope in tracing_mod._tracer_bindings:
            if name in sys.modules:
                monkeypatch.setattr(sys.modules[name], attr, provider.get_tracer(scope))
        # Any other module tracer must be an API proxy, which follows the one global provider
        # (never set in tests): a tracer of its own provider cannot be rebound here.
        bound = {(m, a) for m, a, _ in tracing_mod._tracer_bindings}
        unbound = sorted(
            f"{name}.{attr}" for name, module in list(sys.modules.items())
            if name.startswith("rosetta.") for attr, value in list(vars(module).items())
            if isinstance(value, Tracer) and not isinstance(value, ProxyTracer)
            and (name, attr) not in bound)
        assert unbound == [], "module tracers outside tracing.bind_module_tracer"

    handler = _Lines()
    logger = logging.getLogger(turn_record.LOGGER_NAME)
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield handler, exporter, traced
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


def _marked_row() -> tq.Scenario:
    """A row with a marker in every input: the question, passages, members, the library, a file,
    a job log and the Splunk rows."""
    return tq.Scenario(
        id="every_tool", proves="every tool kind once", tools=tq.TOOLS_ON_MAIN,
        question=f"Job QBMPAY4 stopped after {MARK}Q. What does the message it wrote last mean?",
        passages=(tq.Passage("QBMPAY4", "QBMPAY4", f"QBMPAY4 writes QBM412W ({MARK}P1).", "2-1"),
                  tq.Passage("QBM412W", "QBM412W", f"QBM412W: the queue is held ({MARK}P2).", "2-2")),
        members={"QBMQ.PARMLIB(QBMPAY4)": f"CLASS=B\nNOTE={MARK}D1\n",
                 "QBMQ.PROCLIB(ZQMARKM)": f"X={MARK}D2\n"},
        allowlist=("QBMQ.PARMLIB(QBMPAY4)",), libraries=("QBMQ.PROCLIB",),
        files={"ci/zqmark.yml": f"job: {MARK}G1\n"}, job_logs={4406: f"step 1 {MARK}G2\n"},
        smf_rows=({"ended": "2026-12-01T02:10:00+0000", "job": "QBMPAY5", "step": f"{MARK}S",
                   "proc_step": "", "program": "QBMXSRT", "completion_code": "0012",
                   "abend_code": ""},),
    )


_EVERY_TOOL = [_read("QBMQ.PARMLIB(QBMPAY4)"), _list("QBMQ.PROCLIB"),
               _smf("failed-steps", job="QBMPAY5", days=7),
               _gl("read_file", project="qbm/batch", file_path="ci/zqmark.yml"),
               _gl("read_job_log", project="qbm/batch", job_id=4406),
               _search(f"QBM412W {MARK}SQ"), DONE]


class _Marked(Scripted):
    """The scripted model whose replies carry the marker in every field the upstream writes:
    content, the model name it reports and, on the answer, an unknown finish reason."""

    async def chat(self, messages, reasoning_effort=None, temperature=None, max_tokens=None):
        result = await super().chat(messages, reasoning_effort, temperature, max_tokens)
        return result.model_copy(update={"served_model": f"{MARK}MODEL"})

    async def chat_stream(self, messages, reasoning_effort=None, temperature=None, **kwargs):
        async for item in super().chat_stream(messages, reasoning_effort, temperature, **kwargs):
            if item["type"] == "done":
                item = {**item, "finish_reason": f"{MARK}FINISH"}
            yield item


def _shape(line: dict) -> list[tuple]:
    return [(c["type"], c.get("kind") or c.get("tool"), c.get("step"), c["outcome"])
            for c in line["calls"]]


def test_a_tool_turn_records_every_call_once_in_order_with_no_text(recorded):
    """Every tool kind in one turn: each model and tool call once, in the order they started,
    with its outcome; the three time shares add up to the turn's wall time; one span per call
    under the turn's span; and no marker planted in any input or reply appears in the line or
    any span attribute."""
    handler, exporter, traced = recorded
    row = _marked_row()
    model = _Marked({})
    with tq.started_agent(_POD, tq.TOOLS_ON_MAIN, llm=model, tokenizer=_FALLBACK) as agent:
        traced()
        model.plays = {row.question: (_EVERY_TOOL, (f"The queue is held ({MARK}A).\n\nCitations:\n"
                                                    f"- {row.passages[1].cite}\n"))}
        turn = tq.ask(agent, row)
        settings = agent.app.settings
    assert turn.status == 200 and turn.summary["stop_reason"] == "model_done"
    assert MARK in model.prompt  # the markers reached the model: the search below is not vacuous
    line = turn.record
    assert handler.lines == [line] and line["request_id"] == turn.request_id
    plan = ("model", "tool_planning", None, "ok")
    assert _shape(line) == [
        ("tool", "retrieval", None, "ok"), ("tool", "neighbour_expansion", None, "ok"),
        plan, ("tool", "dataset_read", 1, "ok"), plan, ("tool", "member_list", 2, "ok"),
        plan, ("tool", "splunk_search", 3, "ok"), plan, ("tool", "read_file", 4, "ok"),
        plan, ("tool", "read_job_log", 5, "ok"), plan, ("tool", "manuals_search", 6, "ok"),
        plan, ("model", "answer", None, "ok"),
    ]
    assert line["stop"] == "model_done"
    starts = [c["at_ms"] for c in line["calls"]]
    assert starts == sorted(starts)
    answer = line["calls"][-1]
    assert (answer["stream"], answer["finish"], answer["prompt_tokens"], answer["ttft_ms"]) == (
        True, "other", 10, 1)
    totals = line["totals"]
    assert (totals["model_calls"], totals["tool_calls"], totals["outcome"]) == (8, 8, "ok")
    assert abs(totals["model_ms"] + totals["tool_ms"] + totals["unattributed_ms"]
               - totals["wall_ms"]) <= 2
    spans = exporter.get_finished_spans()
    (root,) = [s for s in spans if s.name == "v1.chat"]
    by_id = {s.context.span_id: s for s in spans}

    def under_root(span) -> bool:
        while span.parent is not None:
            if span.parent.span_id == root.context.span_id:
                return True
            span = by_id[span.parent.span_id]
        return False

    calls = [s for s in spans if s.name in ("model.call", "tool.call")]
    assert len(calls) == len(line["calls"]) and all(under_root(s) for s in calls)
    assert root.attributes["rag.turn_model_calls"] == 8 and root.attributes["rag.turn_stop"] == "model_done"
    # Whose turn it was: the configured name (no models file here), settings and window, on the line,
    # the root and every model call, planning included; the citation check's state on the root
    # (this model's finish reason is no known one, so its answer counts as unfinished).
    name, window = settings.llm_model_reasoning, settings.llm_max_model_len
    assert (line["model_id"], line["context_window"]) == (name, window)
    assert re.fullmatch(r"[0-9a-f]{12}", line["settings_digest"])
    assert (root.attributes["rag.model_id"], root.attributes["rag.settings_digest"],
            root.attributes["rag.verification_state"]) == (name, line["settings_digest"], "generation_incomplete")
    assert [(s.attributes["gen_ai.request.model"], s.attributes["rag.context_window"])
            for s in calls if s.name == "model.call"] == [(name, window)] * 8
    # Every column the shipped dashboard asks for is an attribute such a turn writes: OpenObserve
    # refuses a query on a column no span ever had.
    dashboard = Path(__file__).parents[1] / "scripts" / "dashboards" / "model_performance.json"
    queries = [query["query"] for tab in json.loads(dashboard.read_text())["tabs"]
               for panel in tab["panels"] if panel["queryType"] == "sql" for query in panel["queries"] if query["query"]]
    written = {key.replace(".", "_") for s in spans for key in s.attributes or {}}
    assert len(queries) == 9
    assert set(re.findall(r"\b(?:rag|llm|gen_ai|http)_\w+", " ".join(queries))) <= written
    # The wall time is the request's own: the root span runs inside it, from just after the
    # request id is bound to just after the line is written.
    root_ms = (root.end_time - root.start_time) / 1e6
    assert root_ms - 2 <= totals["wall_ms"] <= root_ms + 50
    assert all("prompt_tokens" not in c for c in line["calls"] if c.get("kind") == "tool_planning")
    # The record's own surfaces: every line, every attribute of the call spans and what it sets on
    # the turn's span (an upstream finish string the answer span already carries as it
    # came is outside the record).
    totals_attributes = {k: v for k, v in root.attributes.items() if k.startswith(("rag.turn_", "rag.model_id", "rag.settings_digest", "rag.verification_state"))}
    blob = json.dumps(handler.raw) + json.dumps(
        [dict(s.attributes or {}) for s in calls] + [totals_attributes], default=str)
    assert MARK.lower() not in blob.lower()


def test_a_length_retry_is_recorded_as_its_own_call_of_its_kind(
        recorded, monkeypatch, synthetic_pdf, servable_representation_gate):
    """With the length retry on, a research turn whose planning reply is cut twice and whose
    buffered answer is cut and asked again: each call once, under its own kind, with its own
    finish and effort, in order; the totals count all four and the stop is plan_length."""
    from rosetta.agent import answer_research
    from rosetta.agent import app as app_mod
    from rosetta.ports import ChatResult, TokenUsage
    from tests.helpers_agent_local import agent_client, agent_hit

    handler, _, _ = recorded
    hit = agent_hit(text="IEA500I BEFORE IOS IOSCMDS COMMAND REJECTED")

    def used(completion: int) -> TokenUsage:
        return TokenUsage(prompt_tokens=10, completion_tokens=completion, total_tokens=10 + completion)

    class CutModel:
        def __init__(self) -> None:
            self.answers = [ChatResult(content="Reissue the", finish_reason="length", usage=used(4)),
                            ChatResult(content=f"Reissue the command.\n\nCitations:\n- {hit.cite}\n",
                                       finish_reason="stop", usage=used(6))]

        async def chat(self, messages, reasoning_effort=None, temperature=None):
            if messages[0].content == answer_research.PLAN_SYSTEM_PROMPT:
                return ChatResult(content='{"query": "IEA500I rea', finish_reason="length",
                                  usage=used(3))
            return self.answers.pop(0)

    search = lambda *a, **k: ([hit], "identifier", {"embed_ms": 1, "qdrant_ms": 2})
    with agent_client(monkeypatch, llm=CutModel(), search=search) as client:
        for name in ("llm_length_retry_enabled", "research_mode_enabled"):
            monkeypatch.setattr(app_mod.settings, name, True)
        res = client.post("/v1/chat", json={"messages": [{"role": "user", "content": "What is IEA500I?"}],
                                            "research_mode": True})
    assert res.status_code == 200
    (line,) = handler.lines
    models = [(c["kind"], c["finish"], c["effort"]) for c in line["calls"] if c["type"] == "model"]
    lowest = app_mod.settings.reasoning_depth_effort("quick")
    assert [(kind, finish) for kind, finish, _ in models] == [
        ("research_planning", "length"), ("research_planning", "length"),
        ("answer", "length"), ("answer", "stop")]
    assert models[2][2] != lowest == models[3][2]
    assert (line["totals"]["model_calls"], line["totals"]["completion_tokens"], line["stop"]) == (
        4, 16, "plan_length")


def _post(agent, question: str) -> str:
    """One streamed tool-research turn of `question`, as the docs Pipe sends it; its request id."""
    response = agent.client.post(tq.CHAT_PATH, headers=agent.headers, json={
        "messages": [{"role": "user", "content": question}], "stream": True, "tool_research": True})
    assert response.status_code == 200
    return next(frame["id"] for frame in tq._frames(response.text) if "id" in frame).removeprefix(
        "chatcmpl-")


def test_concurrent_turns_each_record_only_their_own_calls(recorded):
    """Two turns at once in one app over the same fixtures, one reading a member and one
    searching the manuals, with both planning calls in flight together: each line holds its own
    turn's calls only."""
    handler, _, _ = recorded
    row = _marked_row()
    reading, searching = (f"{row.question} ({side})" for side in ("first", "second"))
    in_flight = {"n": 0}

    class Overlapping(Scripted):
        async def chat(self, messages, reasoning_effort=None, temperature=None, max_tokens=None):
            in_flight["n"] += 1
            for _ in range(500):   # until the other turn's planning call is in flight too
                if in_flight["n"] >= 2:
                    break
                await asyncio.sleep(0.01)
            return await super().chat(messages, reasoning_effort, temperature, max_tokens)

    model = Overlapping({})
    answer = f"The queue is held.\n\nCitations:\n- {row.passages[1].cite}\n"
    ids: dict[str, str] = {}
    with tq.started_agent(_POD, tq.TOOLS_ON_MAIN, llm=model, tokenizer=_FALLBACK) as agent:
        for fixture in (agent.zos, agent.splunk, agent.gitlab, agent.manuals):
            fixture.load(row)
        model.plays = {reading: ([_read("QBMQ.PARMLIB(QBMPAY4)"), DONE], answer),
                       searching: ([_search("QBM412W"), DONE], answer)}
        start = threading.Barrier(2)

        def ask(question: str) -> None:
            start.wait(timeout=10)
            ids[question] = _post(agent, question)

        threads = [threading.Thread(target=ask, args=(q,)) for q in (reading, searching)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
    assert in_flight["n"] >= 3   # both first planning calls overlapped, then the second ones
    lines = {line["request_id"]: line for line in handler.lines}
    assert len(lines) == 2
    shapes = {question: _shape(lines[ids[question]]) for question in ids}
    plan = ("model", "tool_planning", None, "ok")
    head = [("tool", "retrieval", None, "ok"), ("tool", "neighbour_expansion", None, "ok"), plan]
    tail = [plan, ("model", "answer", None, "ok")]
    assert shapes == {reading: [*head, ("tool", "dataset_read", 1, "ok"), *tail],
                      searching: [*head, ("tool", "manuals_search", 1, "ok"), *tail]}


def test_a_turn_ending_early_records_each_call_with_the_class_it_ended_in(recorded, monkeypatch):
    """A refused request: a line with no calls and the refusal's code. A tool-research turn whose
    first read is refused by the allowlist, whose second read the answer reserve cuts and whose
    third planning call the stage budget cancels: each call once, with its class, then the
    answer; the stop is the stage budget's."""
    from rosetta.agent import answer_tools

    handler, _, _ = recorded
    row = _marked_row()

    class StallsThird(Scripted):
        async def chat(self, messages, reasoning_effort=None, temperature=None, max_tokens=None):
            self.planning = getattr(self, "planning", 0) + 1
            if self.planning == 3:
                await asyncio.sleep(60)
            return await super().chat(messages, reasoning_effort, temperature, max_tokens)

    bound, bounds = answer_tools.read_bound, iter((None, 0.0))

    def second_cut(*args, **kwargs):
        cut = next(bounds, None)
        return bound(*args, **kwargs) if cut is None else cut

    monkeypatch.setattr(answer_tools, "read_bound", second_cut)
    model = StallsThird({})
    with tq.started_agent({**_POD, "TOOL_RESEARCH_STAGE_BUDGET_S": "1"}, tq.TOOLS_ON_MAIN, llm=model,
                          tokenizer=_FALLBACK) as agent:
        refused = agent.client.post(tq.CHAT_PATH, headers=agent.headers, json={
            "messages": [{"role": "user", "content": ""}], "stream": True})
        model.plays = {row.question: ([_read("QBMQ.PARMLIB(QBMPAY9)"), _read("QBMQ.PARMLIB(QBMPAY4)")],
                                      f"Held.\n\nCitations:\n- {row.passages[1].cite}\n")}
        turn = tq.ask(agent, row)
    assert refused.status_code == 422
    first, second = handler.lines
    assert (first["calls"], first["totals"]["outcome"], first["stop"]) == ([], "invalid_request", None)
    assert "model_id" not in first and second["model_id"]  # refused before a model was chosen
    plan = ("model", "tool_planning", None, "ok")
    assert turn.summary["stop_reason"] == "stage_budget" and second == turn.record
    assert _shape(second) == [
        ("tool", "retrieval", None, "ok"), ("tool", "neighbour_expansion", None, "ok"),
        plan, ("tool", "dataset_read", 1, "refused"), plan, ("tool", "dataset_read", 2, "timeout"),
        ("model", "tool_planning", None, "cancelled"), ("model", "answer", None, "ok")]
    assert (second["stop"], second["totals"]["outcome"]) == ("stage_budget", "ok")


@pytest.mark.parametrize("at", ["start_span", "_span_attributes", "observation_outcome", "totals"])
def test_a_fault_inside_the_record_leaves_the_turn_as_it_was(recorded, monkeypatch, at):
    """A fault where a call opens, where it closes, where a source call is read, or where the
    turn is summed: the turn's answer, stop and steps are those of the same
    turn recorded, and the fault is one fixed line for the turn."""
    handler, _, _ = recorded
    row = _marked_row()
    model = Scripted({})
    turns = []
    with tq.started_agent(_POD, tq.TOOLS_ON_MAIN, llm=model, tokenizer=_FALLBACK) as agent:
        model.plays = {row.question: (_EVERY_TOOL, f"Held.\n\nCitations:\n- {row.passages[1].cite}\n")}
        turns.append(tq.ask(agent, row))

        def fails(*args, **kwargs):
            raise RuntimeError(f"{MARK} span")

        monkeypatch.setattr(turn_record, at, fails)
        turns.append(tq.ask(agent, row))
    def seen(turn: tq.Turn) -> tuple:   # the reads' acquisition times are the clock's
        return turn.status, re.sub(r"acquired_at \S+", "", turn.text), turn.summary

    recorded_turn, faulted = turns
    assert seen(faulted) == seen(recorded_turn)
    assert recorded_turn.summary["steps"] == 7
    faults = [json.loads(raw) for raw in handler.raw if "turn_record_fault" in raw]
    assert [(f["request_id"], f["error"]) for f in faults] == [(faulted.request_id, "RuntimeError")]


@pytest.mark.parametrize(("meta", "fields"), [
    (None, {}),
    ({"other": 1}, {}),
    ({call_parts.META_KEY: ["queue_ms"]}, {}),
    ({call_parts.META_KEY: {"queue_ms": 7, "tries": 2, "source_ms": "12", "transfer_ms": -1, "session_ms": True,
                            "events": 10**18, MARK: 5}}, {"legs": {"queue_ms": 7}, "tries": 2}),
], ids=["older service", "another key", "no object", "only whole numbers under known names"])
def test_the_parts_a_service_states_are_recorded_only_as_known_numbers(meta: object, fields: dict):
    with turn_record.bound("r", 0.0), turn_record.tool_call("dataset_read") as call:
        turn_record.note_parts({"content": [], **({} if meta is None else {"_meta": meta})})
        assert call.fields == fields


def test_the_summary_names_the_largest_part_of_each_source(monkeypatch, capsys):
    """The operator's command: one line per source over the whole log, whatever else is in it. A
    call that waited in the agent counts with that wait; one whose service sent no parts is not
    guessed at."""
    def call(tool: str, ms: int, **fields: object) -> dict:
        return {"type": "tool", "tool": tool, "ms": ms, "outcome": "ok", **fields}

    turns = [[call("splunk_search", 9000, legs={"queue_ms": 6000, "source_ms": 2900}),
              call("splunk_search", 3000, legs={"queue_ms": 0, "source_ms": 2900}, slot_ms=2000),
              call("manuals_search", 400, legs={"embed_ms": 300})],
             [call("dataset_read", 100, legs={"session_ms": 80, "source_ms": 20}),
              call("splunk_search", 1000, legs={"source_ms": 1000}), call("read_file", 50)]]
    log = ["not json", json.dumps({"action": "answer"}),
           *(json.dumps({"request_id": "r", "action": "turn_calls", "calls": calls}) for calls in turns)]
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(log)))
    assert turn_record.main() == 0
    assert [re.split(r"\s{2,}", line) for line in capsys.readouterr().out.splitlines()[1:]] == [
        ["gitlab", "1", "50", "50", "not stated 100%"],
        ["splunk", "3", "5000", "9000", "the source's own work 45%"],
        ["zos", "1", "100", "100", "connection and logon 80%"],
    ]


def test_a_capture_gets_every_line_and_prints_it_when_the_run_level_does():
    """The reports' capture (`captured`) gets each line, and the run's own handlers still print
    it when the run's level is INFO (at WARNING the tool qualification's stderr shows none)."""
    root, printed, got = logging.getLogger(), _Lines(), _Lines()
    level, handlers = root.level, root.handlers[:]
    root.handlers, root.level = [printed], logging.INFO
    try:
        with turn_record.captured(got):
            turn_record.log.info(json.dumps({"request_id": "r", "action": "turn_calls", "calls": []}))
    finally:
        root.handlers, root.level = handlers, level
    assert (len(got.raw), len(printed.raw)) == (1, 1)
    assert turn_record.log.propagate and turn_record.log.level == logging.NOTSET


def _sse(*frames: str) -> bytes:
    return "".join(f"data: {frame}\n\n" for frame in (*frames, "[DONE]")).encode()


_TOKEN = json.dumps({"choices": [{"delta": {"content": "Hi"}}]})
_FINISH = json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}],
                      "usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9,
                                "completion_tokens_details": {"reasoning_tokens": 1}}})
_POSTED = {"choices": [{"message": {"content": "Hi"}, "finish_reason": "length"}],
           "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}}


async def _one_call(handler_fn, run, **settings) -> list[dict]:
    """`run(adapter)` inside a bound record over a mock transport; the record's calls."""
    lines = _Lines()
    logger = logging.getLogger(turn_record.LOGGER_NAME)
    level = logger.level
    logger.addHandler(lines)
    logger.setLevel(logging.INFO)
    try:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler_fn)) as http:
            client = HttpxLLMClient(Settings(**settings_kw(llm_base_url="http://llm.internal/v1",
                                                           **settings)), client=http)
            with turn_record.bound("rid", turn_record.time.monotonic()) as record:
                # The record of a failed call is the point.
                with turn_record.model_kind("answer"), contextlib.suppress(Exception):
                    await run(ModelAdapter(client))
                turn_record.finish(record, None, outcome="ok")
    finally:
        logger.removeHandler(lines)
        logger.setLevel(level)
    (line,) = lines.lines
    return line["calls"]


_MESSAGES = [ChatMessage(role="user", content="hi")]


async def _drain(adapter):
    return [event async for event in adapter.stream(_MESSAGES, "low", 0.0, 64)]


@pytest.mark.anyio
async def test_a_streamed_call_is_timed_to_its_last_byte_and_a_recovery_post_is_its_own_entry():
    """A stream whose terminal frame comes 0.2 s after its first token is recorded for at least
    those 0.2 s with its time to first token apart; an empty stream and the recovery POST that
    follows are two attempts, and so are a broken stream and the one asked for after it; a refused
    call and a timed-out one keep their class."""
    async def slow_tail():
        yield _sse(_TOKEN)[: -len(b"data: [DONE]\n\n")]
        await asyncio.sleep(0.2)
        yield _sse(_FINISH)

    def streamed(request):
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=slow_tail())

    (call,) = await _one_call(streamed, _drain)
    assert (call["kind"], call["stream"], call["outcome"], call["finish"]) == ("answer", True, "ok", "stop")
    assert call["ms"] >= 200 and call["ttft_ms"] < 200
    assert (call["prompt_tokens"], call["completion_tokens"], call["reasoning_tokens"]) == (7, 2, 1)

    def empty_then_post(request):
        if json.loads(request.content).get("stream"):
            return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                                   content=_sse(json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]})))
        return httpx2.Response(200, json=_POSTED)

    calls = await _one_call(empty_then_post, _drain)
    assert [(c["attempt"], c["stream"], c["outcome"], c.get("finish")) for c in calls] == [
        (1, True, "fallback", None), (2, False, "ok", "length")]

    broken = [_sse(json.dumps({"error": {"message": MARK}}))]

    def broken_then_whole(request):
        content = broken.pop() if broken else _sse(_TOKEN, _FINISH)
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=content)

    calls = await _one_call(broken_then_whole, _drain)
    assert [(c["attempt"], c["stream"], c["outcome"], c.get("finish")) for c in calls] == [
        (1, True, "fallback", None), (2, True, "ok", "stop")]

    async def chat(adapter):
        return await adapter.chat(_MESSAGES, "low", 0.0, 64)

    calls = await _one_call(empty_then_post, chat, llm_stream=True)
    assert [(c["attempt"], c["outcome"]) for c in calls] == [(1, "fallback"), (2, "ok")]

    def refused(request):
        return httpx2.Response(500, json={"error": {"message": f"{MARK} upstream"}})

    (call,) = await _one_call(refused, _drain)
    assert call["outcome"] == "error" and MARK not in json.dumps(call)

    def stalls(request):
        raise httpx2.ReadTimeout("stalled")

    (call,) = await _one_call(stalls, chat)
    assert call["outcome"] == "timeout"
