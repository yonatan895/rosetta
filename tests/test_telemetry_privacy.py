"""Source-privacy canaries.

Query text, header values, exception bodies and document identifiers must be absent from
every telemetry surface while safe context remains, asserted through the real SDK exporters."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import itertools
import json
import logging
import re
import secrets
import subprocess
import time

import httpx2
import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from rosetta import tracing as tracing_mod
from rosetta.agent import answer_core as answer_core_mod
from rosetta.agent import app as app_mod
from rosetta.agent import metrics as metrics_mod
from rosetta.agent import user_groups
from rosetta.agent.serve import _TlsMark
from rosetta.agent.tokenizer import CompletionUsageTokenizer
from rosetta.logs import JsonFormatter, error_type
from rosetta.ports import ChatResult, TokenUsage
from rosetta.retrieve.index_door import IndexDoor
from tests.fakes import ServingGateFake
from tests.helpers_agent_local import agent_client, agent_hit, chat_frames
from tests.helpers_airgap import REPO, system_path, write_stub
from tests.helpers_groups import permit_live_sources
from tests.test_metrics import _points

CANARY_QUERY = "canary-query-ZK7xq Kostenstelle"
CANARY_HEADER = "canary-header-QQ9vv"
CANARY_EXC = "canary-exc-XJ4zz"
CANARY_DOC = "CANARY-DOC-11"
CANARIES = (CANARY_QUERY, CANARY_HEADER, CANARY_EXC, CANARY_DOC)

FINITE_METRIC_LABELS = {
    "endpoint",
    "query_class",
    "outcome",
    "verification_state",
    "model",
    "settings_digest",  # one value per agent process: the running configuration's
}


def _provider():
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def _hit(doc_id="SA22-0000-00"):
    return agent_hit(doc_id=doc_id, cite=f"{doc_id} Synthetic Reference, Chapter 2 > IEA500I, p. 1-6")


class MagicSearch:
    def __init__(self, exc=None, hits=None):
        self.exc = exc
        self.hits = hits if hits is not None else [_hit()]

    def __call__(self, *args, **kwargs):
        if self.exc:
            raise self.exc
        return list(self.hits), "identifier", {"embed_ms": 1, "qdrant_ms": 2}


class FakeLLM:
    def chat(self, messages, reasoning_effort=None, temperature=None):
        return ChatResult(
            content=(
                "Answer text.\n\n"
                "Citations:\n"
                "- SA22-0000-00 Synthetic Reference, Chapter 2 > IEA500I, p. 1-6\n"
            ),
            finish_reason="stop",
            usage=TokenUsage(),
        )


@pytest.fixture(autouse=True)
def _reset_provider(monkeypatch):
    monkeypatch.setattr(tracing_mod, "_provider", None)
    monkeypatch.setattr(trace, "set_tracer_provider", lambda _p: None)


@pytest.fixture
def client(monkeypatch, servable_representation_gate):
    provider, exporter = _provider()
    with agent_client(
        monkeypatch, llm=FakeLLM(), search=MagicSearch(),
        env={"OTEL_EXPORTER_OTLP_ENDPOINT": ""},
    ) as c:
        monkeypatch.setattr(app_mod, "tracer", provider.get_tracer("test"))
        monkeypatch.setattr(answer_core_mod, "tracer", provider.get_tracer("test"))
        yield c, exporter


@pytest.fixture
def metric_reader(monkeypatch):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(
        metrics_mod,
        "_instruments",
        metrics_mod.create_instruments(provider.get_meter("test")),
    )
    return reader


def _span_text(spans):
    """Complete SDK records, including attributes, events and status text."""
    return "\n".join(span.to_json() for span in spans)


def _metric_points(reader):
    return [
        point
        for rm in reader.get_metrics_data().resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
        for point in metric.data.data_points
    ]


def _metric_text(reader):
    return "\n".join(
        item
        for point in _metric_points(reader)
        for pair in dict(point.attributes or {}).items()
        for item in (pair[0], str(pair[1]))
    )


def _metric_label_keys(reader):
    return {key for point in _metric_points(reader) for key in dict(point.attributes or {})}


def _formatted_logs(caplog):
    formatter = JsonFormatter()
    return [formatter.format(record) for record in caplog.records]


def test_error_type_never_exports_bodies():
    assert error_type(ValueError(CANARY_EXC)) == "ValueError"
    assert error_type(None) == "Error"
    assert CANARY_EXC not in error_type(ValueError(CANARY_EXC))


def test_success_hides_canaries_from_logs_and_spans(client, caplog, monkeypatch):
    c, exporter = client
    # The hit itself carries the identifier canary: proves doc ids stay
    # out of spans and logs while counts remain.
    monkeypatch.setattr(
        app_mod, "retrieve_search", MagicSearch(hits=[_hit(doc_id=CANARY_DOC)])
    )
    with caplog.at_level(logging.INFO):
        # Repeated requests must stay canary-free too (no per-request cache).
        for _ in range(2):
            resp = c.post(
                "/v1/search",
                json={"query": CANARY_QUERY},
                headers={"X-Canary-Probe": CANARY_HEADER},
            )
    assert resp.status_code == 200
    logs_blob = "\n".join(_formatted_logs(caplog))
    assert CANARY_QUERY not in logs_blob
    assert CANARY_HEADER not in logs_blob
    spans_blob = _span_text(exporter.get_finished_spans())
    assert exporter.get_finished_spans(), "success must render spans"
    assert CANARY_QUERY not in spans_blob
    assert CANARY_HEADER not in spans_blob
    assert CANARY_DOC not in spans_blob
    # Safe context remains: request identity, kind, counts.
    assert resp.json()["request_id"] in logs_blob
    root = next(s for s in exporter.get_finished_spans() if s.name == "v1.search")
    assert root.attributes["rag.query_kind"] == "identifier"
    assert root.attributes["rag.hits"] == 1


@pytest.mark.parametrize("anchor,active,mode", [
    (False, CANARY_QUERY, "literal"),
    (True, CANARY_QUERY, "anchored"),
    (True, f"{CANARY_QUERY} IEA500I", "literal"),
])
def test_follow_up_mode_is_a_text_free_root_attribute(
    client, caplog, monkeypatch, anchor, active, mode
):
    """From a fixed vocabulary, never the follow-up or antecedent text."""
    c, exporter = client
    monkeypatch.setattr(app_mod.settings, "chat_followup_anchor_enabled", anchor)
    messages = [
        {"role": "user", "content": f"{CANARY_QUERY} opener"},
        {"role": "assistant", "content": "Original synthetic answer"},
        {"role": "user", "content": active},
    ]
    with caplog.at_level(logging.INFO):
        resp = c.post("/v1/chat", json={"messages": messages})
    assert resp.status_code == 200
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "v1.chat")
    assert root.attributes["rag.followup_mode"] == mode
    # A first turn is no follow-up: its root span has no follow-up mode.
    exporter.clear()
    assert c.post("/v1/chat", json={"messages": messages[-1:]}).status_code == 200
    first = next(s for s in exporter.get_finished_spans() if s.name == "v1.chat")
    assert "rag.followup_mode" not in first.attributes
    assert CANARY_QUERY not in _span_text(spans)
    assert CANARY_QUERY not in "\n".join(_formatted_logs(caplog))


class _SelectingLLM(FakeLLM):
    """FakeLLM whose candidate-selection call (told apart by its candidate
    list) returns `reply` or raises it."""

    def __init__(self, reply):
        self.reply = reply
        self.select_calls = 0

    def chat(self, messages, reasoning_effort=None, temperature=None):
        if "Candidate excerpts:" not in messages[-1].content:
            return super().chat(messages, reasoning_effort, temperature)
        self.select_calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return ChatResult(content=self.reply, finish_reason="stop", usage=TokenUsage())


@pytest.mark.parametrize("path,stream,root_name", [
    ("/v1/answer", False, "v1.answer"),
    ("/v1/answer", True, "v1.answer"),
    ("/v1/chat", False, "v1.chat"),
    ("/v1/chat", True, "v1.chat"),
])
@pytest.mark.parametrize("reply,attributes,kept", [
    ("[2]", {"rag.select_mode": "selected", "rag.select_selected": 1}, 1),
    (f"[2] {CANARY_EXC}",
     {"rag.select_mode": "fallback", "rag.select_reason": "invalid_output", "rag.select_selected": 0}, 0),
    (RuntimeError(" / ".join(CANARIES)),
     {"rag.select_mode": "fallback", "rag.select_reason": "model_error", "rag.select_selected": 0}, 0),
    # The need list (the key is set for this reply): its words are model text and go nowhere.
    (json.dumps([{"need": CANARY_QUERY, "excerpts": [3]}, {"need": CANARY_EXC, "excerpts": []}]),
     {"rag.select_mode": "selected", "rag.select_selected": 1, "rag.select_needs": 2, "rag.select_needs_empty": 1}, 2),
])
def test_candidate_selection_records_only_labels_and_counts(
    client, caplog, monkeypatch, path, stream, root_name, reply, attributes, kept
):
    """One `answer.select` child per model call; no span or log carries the question, a
    candidate, the reply or its error text. The hit the client receives is the selection."""
    c, exporter = client
    hits = [_hit(doc_id=f"{CANARY_DOC}-{n}") for n in range(3)]
    llm = _SelectingLLM(reply)
    monkeypatch.setattr(app_mod, "retrieve_search", MagicSearch(hits=hits))
    monkeypatch.setattr(app_mod, "llm", llm)
    monkeypatch.setattr(app_mod.settings, "answer_select_enabled", True)
    monkeypatch.setattr(app_mod.settings, "answer_hit_limit", 1)
    monkeypatch.setattr(app_mod.settings, "answer_select_by_need_enabled", kept == 2)
    with caplog.at_level(logging.INFO):
        if path == "/v1/answer":
            resp = c.post(path, json={"query": CANARY_QUERY, "stream": stream})
        else:
            resp = c.post(path, json={"messages": [{"role": "user", "content": CANARY_QUERY}],
                                      "stream": stream})
    assert resp.status_code == 200
    assert llm.select_calls == 1
    assert f"{CANARY_DOC}-{kept}" in resp.text
    assert [f"{CANARY_DOC}-{n}" in resp.text for n in range(3) if n != kept] == [False, False]
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == root_name)
    assert {k: v for k, v in root.attributes.items() if k.startswith("rag.select")} == {
        "rag.select_candidates": 3, "rag.select_pinned": 0, **attributes,
    }
    children = [s for s in spans if s.name == "answer.select"]
    assert len(children) == 1 and children[0].parent.span_id == root.context.span_id
    assert dict(children[0].attributes) == {"rag.select_candidates": 3}
    spans_blob, logs_blob = _span_text(spans), "\n".join(_formatted_logs(caplog))
    for canary in CANARIES:
        assert canary not in spans_blob, f"{canary} leaked into spans"
        assert canary not in logs_blob, f"{canary} leaked into stdout JSON"


class _ScriptLLM(FakeLLM):
    """A coding answer with a missing comma in its JCL."""

    def chat(self, messages, reasoning_effort=None, temperature=None):
        job = (f"```jcl\n//COPY JOB (A),'N',CLASS=A\n//S1 EXEC PGM=IEBGENER\n//* {CANARY_EXC}\n"
               "//SYSUT1 DD DSN=A.B\n//     DISP=SHR\n```")
        return ChatResult(content=f"{job}\n\n{super().chat(messages).content}", finish_reason="stop", usage=TokenUsage())


def test_a_form_check_is_logged_as_counts_and_stands_before_the_citation_list(client, caplog, monkeypatch):
    c, exporter = client
    monkeypatch.setattr(app_mod, "llm", _ScriptLLM())
    monkeypatch.setattr(app_mod.settings, "answer_script_check_enabled", True)
    with caplog.at_level(logging.INFO):
        resp = c.post("/v1/chat", json={"stream": True, "messages": [
            {"role": "user", "content": f"Write a JCL job that copies a data set. {CANARY_QUERY}"}]})
    assert resp.status_code == 200
    assert 0 < resp.text.index("**Form check of the scripts**") < resp.text.index("**Citations:**")
    logs = [json.loads(line) for line in _formatted_logs(caplog)]
    assert [{k: v for k, v in line.items() if k.startswith("script_")} for line in logs if "script_checks" in line] == [
        {"script_checks": 1, "script_findings": 1}]
    blob = _span_text(exporter.get_finished_spans()) + json.dumps(logs)
    assert [canary for canary in (*CANARIES, "SYSUT1") if canary in blob] == []


class _RecordingLLM(FakeLLM):
    def __init__(self):
        self.prompts: list[str] = []

    def chat(self, messages, reasoning_effort=None, temperature=None):
        self.prompts.append(messages[-1].content)
        return super().chat(messages, reasoning_effort, temperature)


_OFF_FOLLOW_UP = [{"role": "user", "content": "What does IEA500I mean?"},
                  {"role": "assistant", "content": "Earlier."},
                  {"role": "user", "content": "What should the operator do next?"}]
_MODEL_ROOT = ["rag.model_id", "rag.settings_digest", "rag.verification_state"]
_ANSWER_ROOT = sorted(["http.request_id", "rag.citations", "rag.evidence", "rag.has_script", "rag.hits",
                       "rag.query_kind", "rag.stream", *_MODEL_ROOT])


@pytest.mark.parametrize("path,payload,root_name,root_keys,timing", [
    ("/v1/answer", {"query": "plain question"}, "v1.answer", _ANSWER_ROOT, True),
    ("/v1/answer", {"query": "plain question", "stream": True}, "v1.answer", _ANSWER_ROOT, True),
    ("/v1/chat", {"messages": [{"role": "user", "content": "plain question"}]}, "v1.chat",
     sorted(["http.request_id", "rag.stream", *_MODEL_ROOT]), False),
    ("/v1/chat", {"messages": _OFF_FOLLOW_UP}, "v1.chat",
     sorted(["http.request_id", "rag.followup_mode", "rag.stream", *_MODEL_ROOT]), False),
])
@pytest.mark.parametrize("select", [False, True])
def test_neighbour_expansion_off_leaves_the_request_as_it_was(
    client, monkeypatch, path, payload, root_name, root_keys, timing, select
):
    """ANSWER_EXPAND_ENABLED is on by default; off, no stored point is read, one excerpt is
    prompted and no expansion attribute or `answer.expand` span appears."""
    from rosetta.agent import answer_expand

    async def never(*args, **kwargs):
        raise AssertionError("neighbour expansion entered with the stage off")

    c, exporter = client
    llm = _RecordingLLM()
    monkeypatch.setattr(answer_expand, "expand_hits", never)
    monkeypatch.setattr(app_mod, "door", IndexDoor(_FailingStore()))
    monkeypatch.setattr(app_mod, "llm", llm)
    monkeypatch.setattr(app_mod.settings, "answer_select_enabled", select)
    monkeypatch.setattr(app_mod.settings, "answer_expand_enabled", False)
    resp = c.post(path, json=payload)
    assert resp.status_code == 200
    assert len(llm.prompts) == 1 and llm.prompts[0].count("IEA500I synthetic text") == 1
    assert "[1]" in llm.prompts[0] and "[2]" not in llm.prompts[0]
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == root_name)
    # The turn record's totals (rag.turn_*) are on every turn's root, the stage on or off.
    assert sorted(k for k in root.attributes
                  if not k.startswith(("rag.select", "rag.turn_"))) == root_keys
    assert "answer.expand" not in {s.name for s in spans}
    assert resp.headers.get("server-timing", "").split(", ")[:2] == (
        ["embed;dur=1", "qdrant;dur=2"] if timing else [""])


class _FailingStore:
    async def retrieve(self, *args, **kwargs):
        raise RuntimeError(" / ".join(CANARIES))

    scroll = retrieve


@pytest.mark.parametrize("path,stream,root_name", [
    ("/v1/answer", False, "v1.answer"),
    ("/v1/answer", True, "v1.answer"),
    ("/v1/chat", False, "v1.chat"),
    ("/v1/chat", True, "v1.chat"),
])
@pytest.mark.parametrize("fails,attributes,hit_count", [
    (False, {"rag.expand_mode": "expanded", "rag.expand_added": 2, "rag.expand_hits": 1,
             "rag.expand_stopped": 0, "rag.expand_budget_cut": 0}, 3),
    (True, {"rag.expand_mode": "fallback", "rag.expand_reason": "lookup_error",
            "rag.expand_added": 0, "rag.expand_hits": 0, "rag.expand_stopped": 0,
            "rag.expand_budget_cut": 0}, 1),
])
def test_neighbour_expansion_records_only_labels_and_counts(
    client, caplog, monkeypatch, path, stream, root_name, fails, attributes, hit_count
):
    """`rag.hits` counts hits offered to packing (neighbours included), `rag.expand_added` the
    neighbours; no span or log carries the question, a stored field or the store's error."""
    from tests.fakes import StoredChunksFake
    from tests.test_answer_expand import Corpus

    c, exporter = client
    labels = ("A#0", "A#1", "A#2")
    corpus = Corpus().add([("A", [(3, 3)] * 3)],
                          scope={label: {"doc_id": CANARY_DOC, "title": CANARY_HEADER} for label in labels})
    monkeypatch.setattr(app_mod, "retrieve_search", MagicSearch(hits=[corpus.hit("A#1")]))
    monkeypatch.setattr(app_mod, "door", IndexDoor(_FailingStore() if fails else StoredChunksFake(corpus.payloads)))
    monkeypatch.setattr(app_mod.settings, "answer_expand_enabled", True)
    with caplog.at_level(logging.INFO):
        if path == "/v1/answer":
            resp = c.post(path, json={"query": CANARY_QUERY, "stream": stream})
        else:
            resp = c.post(path, json={"messages": [{"role": "user", "content": CANARY_QUERY}],
                                      "stream": stream})
    assert resp.status_code == 200
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == root_name)
    assert {k: v for k, v in root.attributes.items() if k.startswith("rag.expand")} == attributes
    # Only /v1/answer puts rag.hits on its root span.
    assert root.attributes.get("rag.hits") == (hit_count if path == "/v1/answer" else None)
    children = [s for s in spans if s.name == "answer.expand"]
    assert len(children) == 1 and children[0].parent.span_id == root.context.span_id
    assert dict(children[0].attributes) == {"rag.expand_parents": 1}
    spans_blob, logs_blob = _span_text(spans), "\n".join(_formatted_logs(caplog))
    for canary in CANARIES:
        assert canary not in spans_blob, f"{canary} leaked into spans"
        assert canary not in logs_blob, f"{canary} leaked into stdout JSON"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("depth,effort", [("quick", "low"), ("thorough", "high"), ("standard", "medium")])
def test_answer_depth_records_only_the_resolved_effort(client, caplog, monkeypatch, stream, depth, effort):
    """Recorded in the existing prompt.build and llm.chat effort attributes."""
    c, exporter = client
    monkeypatch.setattr(app_mod.settings, "llm_reasoning_efforts", "low,medium,high")
    monkeypatch.setattr(app_mod.settings, "llm_reasoning_effort_simple", "medium")
    monkeypatch.setattr(app_mod.settings, "llm_reasoning_effort_complex", "medium")
    with caplog.at_level(logging.INFO):
        resp = c.post("/v1/chat", json={"messages": [{"role": "user", "content": CANARY_QUERY}],
                                        "stream": stream, "reasoning_depth": depth})
    assert resp.status_code == 200
    spans = exporter.get_finished_spans()
    assert [s.attributes["rag.reasoning_effort"] for s in spans if s.name == "prompt.build"] == [effort]
    assert [s.attributes["llm.reasoning_effort"] for s in spans if s.name == "llm.chat"] == [effort]
    assert CANARY_QUERY not in _span_text(spans)
    assert CANARY_QUERY not in "\n".join(_formatted_logs(caplog))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("plan_reply", "expected_root", "expected_rounds"),
    [
        (
            '{"query": "CANARY-FOLLOWUP-QUERY-9991"}',
            {
                "rag.research_mode": "searched",
                "rag.research_rounds": 2,
                "rag.research_searches": 2,
                "rag.research_stop_reason": "model_done",
            },
            [
                {"rag.research_round": 1, "rag.research_hits": 1, "rag.research_new_hits": 1},
                {"rag.research_round": 2, "rag.research_hits": 0, "rag.research_new_hits": 0},
            ],
        ),
        (
            f"bad reply {CANARY_EXC}",
            {
                "rag.research_mode": "planned",
                "rag.research_rounds": 1,
                "rag.research_searches": 1,
                "rag.research_stop_reason": "malformed_reply",
            },
            [{"rag.research_round": 1, "rag.research_hits": 0, "rag.research_new_hits": 0}],
        ),
        (
            RuntimeError(f"CANARY-FOLLOWUP-QUERY-9991 {CANARY_EXC}"),
            {
                "rag.research_mode": "planned",
                "rag.research_rounds": 1,
                "rag.research_searches": 1,
                "rag.research_stop_reason": "plan_error",
            },
            [{"rag.research_round": 1, "rag.research_hits": 0, "rag.research_new_hits": 0}],
        ),
    ],
)
def test_research_mode_hides_followup_query_from_spans_logs_and_feedback(
    client, caplog, monkeypatch, stream, plan_reply, expected_root, expected_rounds
):
    """ADR-0013 D8: the root span records mode/rounds/searches/stop_reason, round spans counts
    only; follow-up query text never enters spans, logs or the feedback record."""
    c, exporter = client
    followup_canary = "CANARY-FOLLOWUP-QUERY-9991"
    h1 = _hit(doc_id=f"{CANARY_DOC}-1")
    h2 = _hit(doc_id=f"{CANARY_DOC}-2").model_copy(update={"chunk_id": "followup-chunk-2"})
    search_count = 0

    def research_search(*_args, **_kwargs):
        nonlocal search_count
        search_count += 1
        return ([h1] if search_count == 1 else [h2]), "nl", {"embed_ms": 1, "qdrant_ms": 1}

    class _ResearchLLM(FakeLLM):
        def __init__(self):
            super().__init__()
            self._step = 0

        def chat(self, messages, reasoning_effort=None, temperature=None):
            if any("JSON object" in m.content for m in messages):
                self._step += 1
                if self._step == 1:
                    if isinstance(plan_reply, Exception):
                        raise plan_reply
                    return ChatResult(content=plan_reply, finish_reason="stop")
                return ChatResult(content='{"done": true}', finish_reason="stop")
            return super().chat(messages, reasoning_effort, temperature)

    recorded_feedback: list[object] = []

    class _CaptureFeedback:
        def submit(self, record):
            recorded_feedback.append(record)

    monkeypatch.setattr(app_mod.settings, "research_mode_enabled", True)
    monkeypatch.setattr(app_mod.settings, "request_deadline_s", 270.0)
    monkeypatch.setattr(app_mod, "retrieve_search", research_search)
    monkeypatch.setattr(app_mod, "llm", _ResearchLLM())
    monkeypatch.setattr(app_mod, "feedback", _CaptureFeedback())

    with caplog.at_level(logging.INFO):
        resp = c.post(
            "/v1/chat",
            json={
                "messages": [{"role": "user", "content": CANARY_QUERY}],
                "stream": stream,
                "research_mode": True,
            },
        )
    assert resp.status_code == 200
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "v1.chat")
    assert {k: v for k, v in root.attributes.items() if k.startswith("rag.research")} == expected_root
    round_spans = [s for s in spans if s.name == "answer.research_round"]
    assert len(round_spans) == len(expected_rounds)
    for span, expected_attrs in zip(round_spans, expected_rounds, strict=True):
        assert span.parent.span_id == root.context.span_id
        assert dict(span.attributes) == expected_attrs

    spans_blob = _span_text(spans)
    logs_blob = "\n".join(_formatted_logs(caplog))
    for canary in (*CANARIES, followup_canary):
        assert canary not in spans_blob, f"{canary} leaked into spans"
        assert canary not in logs_blob, f"{canary} leaked into stdout JSON"

    assert len(recorded_feedback) == 1
    feedback_blob = repr(recorded_feedback[0])
    assert followup_canary not in feedback_blob


_TOOL_SECRET = "telemetry-pipe-secret_0123456789-abcdefgh"
# The mode's own secret (ADR-0017 D4), which the Pipe's tool-research entry sends in the
# read's header pair; `_TOOL_SECRET` is the z/OS read's, which that entry never sends.
_ENTRY_SECRET = "telemetry-entry-secret_9876543210-zyxwvut"
_TOOL_HEADERS = {"X-Zos-Pipe-Secret": _ENTRY_SECRET, "X-Zos-Audit-Tag": "ab" * 32}
_READ_HEADERS = {"X-Zos-Pipe-Secret": _TOOL_SECRET, "X-Zos-Audit-Tag": "ab" * 32}
_TOOL_QUESTION = "What does LFAREA in SYS1.PARMLIB(IEASYS00) mean?"


class _ToolBridge:
    """A bridge double whose every read returns canary text."""

    def __init__(self):
        self.calls = []

    def call_tool(self, name, arguments, timeout_s=None):
        self.calls.append((name, arguments))
        return {"content": [{"type": "text", "text": f"LFAREA={CANARY_DOC}-MEMBER\n"}], "isError": False}

    def close(self):
        return None


def _tool_setup(monkeypatch, exporter_tracer, replies):
    from rosetta.agent import answer_tools, live_state

    class _PlanningLLM(FakeLLM):
        def chat(self, messages, reasoning_effort=None, temperature=None):
            if messages[0].content == answer_tools.PLAN_SYSTEM_PROMPT:
                return ChatResult(content=replies.pop(0), finish_reason="stop")
            return super().chat(messages, reasoning_effort, temperature)

    bridge = _ToolBridge()
    monkeypatch.setattr(app_mod, "llm", _PlanningLLM())
    monkeypatch.setattr(app_mod, "zowe_mcp", bridge)
    monkeypatch.setattr(app_mod.settings, "zowe_mcp_enabled", True)
    monkeypatch.setattr(app_mod.settings, "zowe_mcp_pipe_secret", _TOOL_SECRET)
    monkeypatch.setattr(app_mod.settings, "tool_research_entry_secret", _ENTRY_SECRET)
    permit_live_sources(monkeypatch)
    monkeypatch.setattr(answer_tools, "tracer", exporter_tracer)
    monkeypatch.setattr(live_state, "tracer", exporter_tracer)
    return bridge


def _span_shape(spans):
    """Names, parents and every attribute but clock readings and the request id."""
    by_id = {s.context.span_id: s.name for s in spans}
    return sorted(
        (s.name, by_id.get(s.parent.span_id) if s.parent else None, tuple(sorted(
            (k, v) for k, v in s.attributes.items()
            if not k.endswith("_ms") and k != "http.request_id")), tuple(e.name for e in s.events),
         s.status.status_code.name)
        for s in spans
    )


def _tool_mode(monkeypatch, on: bool) -> None:
    monkeypatch.setattr(app_mod.settings, "tool_research_enabled", on)
    monkeypatch.setattr(app_mod, "tool_catalogue", ("dataset_read",) if on else ())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("body", [{}, {"tool_research": None}])
def test_tool_research_on_leaves_the_spans_and_headers_of_an_unasking_request_unchanged(
    client, monkeypatch, stream, body,
):
    """ADR-0017: with the mode on, a request without the field has the same spans and
    response headers as with the mode off (the ADR-0012 read included)."""
    c, exporter = client
    _tool_setup(monkeypatch, app_mod.tracer, [])
    payload = {"messages": [{"role": "user", "content": _TOOL_QUESTION}], "stream": stream, **body}

    def run(on: bool):
        _tool_mode(monkeypatch, on)
        exporter.clear()
        resp = c.post("/v1/chat", json=payload, headers=_READ_HEADERS)
        assert resp.status_code == 200
        volatile = {"x-request-id", "server-timing", "content-length", "traceparent"}
        headers = {k: v for k, v in resp.headers.items() if k.lower() not in volatile}
        return _span_shape(exporter.get_finished_spans()), headers, sorted(resp.headers)

    off, on = run(False), run(True)
    assert off == on
    names = {name for name, *_ in on[0]}
    assert "live.fetch" in names and "answer.tool_step" not in names
    assert "tool_research" not in repr(on[0])


@pytest.mark.parametrize("body", [
    {"tool_research": True, "stream": True}, {"tool_research": True},
    {"tool_research": False, "stream": True},
])
@pytest.mark.parametrize("headers", [
    {}, {"X-Zos-Pipe-Secret": _ENTRY_SECRET}, {"X-Zos-Audit-Tag": "ab" * 32},
    # The z/OS read's secret with a tag (what an ordinary entry sends), a wrong secret with a
    # tag, and the mode's secret under another header name: the same refusal, the same spans.
    {"X-Zos-Pipe-Secret": _TOOL_SECRET, "X-Zos-Audit-Tag": "ab" * 32},
    {"X-Zos-Pipe-Secret": _ENTRY_SECRET[:-1] + "x", "X-Zos-Audit-Tag": "ab" * 32},
    {"X-Other-Secret": _ENTRY_SECRET, "X-Zos-Audit-Tag": "ab" * 32},
])
def test_tool_research_refusal_spans_do_not_tell_mode_off_from_missing_credentials(
    client, monkeypatch, body, headers,
):
    """ADR-0017 D4, G2: the same status, body, headers and spans either way."""
    c, exporter = client
    bridge = _tool_setup(monkeypatch, app_mod.tracer, [])
    payload = {"messages": [{"role": "user", "content": _TOOL_QUESTION}], **body}

    def run(on: bool, sent: dict):
        _tool_mode(monkeypatch, on)
        exporter.clear()
        resp = c.post("/v1/chat", json=payload, headers=sent)
        fixed = {k: v for k, v in resp.headers.items() if k.lower() != "x-request-id"}
        return resp.status_code, resp.json(), fixed, _span_shape(exporter.get_finished_spans())

    off = run(False, _TOOL_HEADERS)
    assert off[:2] == (422, {"code": "tool_research_disabled",
                             "message": "tool research is not enabled on this deployment"})
    assert run(True, headers) == off
    assert bridge.calls == []


@pytest.mark.parametrize(("second_reply", "stop"), [
    ('{"done": true}', "model_done"),
    (f'{{"tool": "dataset_read", "args": {{"dataset": "SYS1.{CANARY_EXC}.*"}}}}', "invalid_arguments"),
    (f"read this next: {CANARY_EXC}", "malformed_reply"),
])
def test_tool_research_hides_member_planning_and_argument_text_from_spans_logs_and_feedback(
    client, caplog, monkeypatch, second_reply, stop,
):
    """ADR-0017 D4, G5: closed labels and counts only; observation text, planning replies and
    refused arguments never enter spans, logs or the feedback store."""
    c, exporter = client
    replies = ['{"tool": "dataset_read", "args": {"dataset": "SYS1.PROCLIB(CANARYMB)"}}', second_reply]
    bridge = _tool_setup(monkeypatch, app_mod.tracer, replies)
    _tool_mode(monkeypatch, True)
    # The search is listed too, so the second planning call is made after the last permitted
    # read (with the read alone nothing would be left to offer and the loop would end there).
    monkeypatch.setattr(app_mod, "tool_catalogue", ("dataset_read", "manuals_search"))
    recorded: list[object] = []

    class _Capture:
        def submit(self, record):
            recorded.append(record)

    monkeypatch.setattr(app_mod, "feedback", _Capture())
    with caplog.at_level(logging.DEBUG):
        resp = c.post("/v1/chat", headers=_TOOL_HEADERS, json={
            "messages": [{"role": "user", "content": _TOOL_QUESTION}],
            "stream": True, "tool_research": True})
    assert resp.status_code == 200 and f"{CANARY_DOC}-MEMBER" not in resp.text
    assert [args["dataset"] for _, args in bridge.calls] == [
        "SYS1.PARMLIB(IEASYS00)", "SYS1.PROCLIB(CANARYMB)"]
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "v1.chat")
    assert {k: v for k, v in root.attributes.items() if k.startswith("rag.tool_research")} == {
        "rag.tool_research_steps": 2, "rag.tool_research_calls": 2,
        "rag.tool_research_searches": 0, "rag.tool_research_stop_reason": stop,
        **({"rag.tool_research_refused": 1} if stop == "invalid_arguments" else {}),
    }
    assert root.attributes["rag.select_reason"] == "tool_research"
    steps = [dict(s.attributes) for s in spans if s.name == "answer.tool_step"]
    assert steps[0] == {"rag.tool_step": 1, "rag.tool_step_action": "tool",
                        "rag.tool_step_source": "zos", "rag.tool_step_outcome": "complete"}
    assert steps[1] == {"rag.tool_step": 2, "rag.tool_step_action": {
        "model_done": "done", "invalid_arguments": "refused", "malformed_reply": "malformed"}[stop]}
    assert all(s.parent.span_id == root.context.span_id
               for s in spans if s.name == "answer.tool_step")
    spans_blob, logs_blob = _span_text(spans), "\n".join(_formatted_logs(caplog))
    # Validated target names are audit data (logs only); nothing else of a read is recorded.
    for canary in (CANARY_EXC, f"{CANARY_DOC}-MEMBER", "CANARYMB", "IEASYS00", _TOOL_SECRET, _ENTRY_SECRET):
        assert canary not in spans_blob, f"{canary} leaked into spans"
    for canary in (CANARY_EXC, f"{CANARY_DOC}-MEMBER", _TOOL_SECRET, _ENTRY_SECRET):
        assert canary not in logs_blob, f"{canary} leaked into logs"
    assert _ENTRY_SECRET not in resp.text and _ENTRY_SECRET not in dict(resp.headers).values()
    assert recorded == []


def test_the_chart_of_a_call_map_reaches_the_reader_of_the_answer_and_nothing_else(client, caplog, monkeypatch):
    """Asked for twice, it is shown once. The map itself reaches the model as before, with no word of a chart."""
    from rosetta.program_reader import chart

    c, exporter = client
    ask = json.dumps({"tool": "zos_program_map", "args": {"library": "QTST.LOAD", "member": "QTSTA"}})
    bridge = _tool_setup(monkeypatch, app_mod.tracer, [ask, ask.replace("QTSTA", "QTSTB"), '{"done": true}'])
    for key in ("zowe_mcp_program_reader", "zowe_mcp_program_map", "tool_research_enabled"):
        monkeypatch.setattr(app_mod.settings, key, True)
    monkeypatch.setattr(app_mod, "tool_catalogue", ("zos_program_map",))
    sketch = chart.Sketch((0,), whole=True)
    sketch.box((0,), "QTSTA", kind="start")
    sketch.arrow((0,), sketch.box((1,), CANARY_EXC), "", True)
    made = chart.drawn(sketch, "QTST.LOAD(QTSTA)", str)
    assert made is not None and CANARY_EXC in made.text
    monkeypatch.setattr(bridge, "call_tool", lambda name, arguments, timeout_s=None: {
        "content": [{"type": "text", "text": "THE CALL MAP\n"}], "isError": False, "structuredContent": {"truncated": False, "chart": made.facts()}})
    recorded, prompts = [], []
    monkeypatch.setattr(app_mod, "feedback", type("Capture", (), {"submit": lambda _self, record: recorded.append(record)})())
    model, chat = app_mod.llm, app_mod.llm.chat
    monkeypatch.setattr(model, "chat", lambda messages, *args, **kwargs: (prompts.append(repr(messages)), chat(messages, *args, **kwargs))[1], raising=False)
    with caplog.at_level(logging.DEBUG):
        resp = c.post("/v1/chat", headers=_TOOL_HEADERS, json={
            "messages": [{"role": "user", "content": "What do QTSTA and QTSTB in QTST.LOAD call?"}], "stream": True, "tool_research": True})
    frames = [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith("data: {")]
    final = next(f["choices"][0] for f in frames if f.get("choices") and f["choices"][0].get("finish_reason"))
    assert final.pop("call_charts") == [made.facts()]
    assert [obs["outcome"] for obs in final["observations"]] == ["complete"] * 2 and "THE CALL MAP" in prompts[-1]
    elsewhere = [repr([f for f in frames if f.get("choices") and not f["choices"][0].get("finish_reason")]), repr(final), repr(recorded), *prompts,
                 _span_text(exporter.get_finished_spans()), "\n".join(_formatted_logs(caplog))]
    assert [place for place, text in enumerate(elsewhere) if CANARY_EXC in text or "flowchart" in text] == []


def test_the_complete_text_of_a_program_reaches_the_reader_of_the_answer_and_nothing_else(client, caplog, monkeypatch):
    """No prompt, span, log line, record or check of the answer holds it. Of two programs that are together above the limit of one answer the
    second is not shown, and that is said."""
    from rosetta.agent import live_state
    from rosetta.program_reader.complete import Complete, within

    c, exporter = client
    asks = [json.dumps({"tool": "zos_program_text", "args": {"library": "QTST.LOAD", "member": member, "complete": "yes"}}) for member in ("QTSTA", "QTSTB")]
    bridge = _tool_setup(monkeypatch, app_mod.tracer, [*asks, '{"done": true}'])
    monkeypatch.setattr(app_mod.settings, "zowe_mcp_program_reader", True)
    monkeypatch.setattr(app_mod.settings, "tool_research_enabled", True)
    monkeypatch.setattr(app_mod, "tool_catalogue", ("zos_program_text",))
    texts = {"QTSTA": f"{CANARY_EXC} [SA22-0000-00 p. 9]", "QTSTB": CANARY_EXC + "x" * 399_970}
    monkeypatch.setattr(bridge, "call_tool", lambda name, arguments, timeout_s=None: {
        "content": [{"type": "text", "text": f"OVERVIEW OF {arguments['member']}\n"}], "isError": False, "structuredContent": {
            "truncated": False, "complete": {"title": arguments["member"], "head": f"head {CANARY_DOC}", "text": texts[arguments["member"]], "language": "c",
                                               "part": "part 1 of about 3", "goes_on": "2-c4A0.0-0123abcd", "lacks": ""}}})
    recorded, prompts = [], []
    monkeypatch.setattr(app_mod, "feedback", type("Capture", (), {"submit": lambda _self, record: recorded.append(record)})())
    model = app_mod.llm
    chat = model.chat
    monkeypatch.setattr(model, "chat", lambda messages, *args, **kwargs: (prompts.append(repr(messages)), chat(messages, *args, **kwargs))[1], raising=False)
    with caplog.at_level(logging.DEBUG):
        resp = c.post("/v1/chat", headers=_TOOL_HEADERS, json={
            "messages": [{"role": "user", "content": "Show me the source of QTSTA and QTSTB in QTST.LOAD"}], "stream": True, "tool_research": True})
    frames = [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith("data: {")]
    final = next(f["choices"][0] for f in frames if f.get("choices") and f["choices"][0].get("finish_reason"))
    first, second = final.pop("complete_texts")
    assert first == {"title": "QTSTA", "head": f"head {CANARY_DOC}", "text": texts["QTSTA"], "language": "c", "part": "part 1 of about 3", "goes_on": "2-c4A0.0-0123abcd", "lacks": ""}
    assert (second["title"], second["text"], second["goes_on"]) == ("QTSTB", "", "") and "400,000 characters together" in second["head"]
    assert within([Complete("a", "", "x" * 400_000)], Complete("b", "", "x"), "2-c4A0.0-0123abcd").goes_on == "2-c4A0.0-0123abcd"  # "continue" asks for it again
    assert [obs["outcome"] for obs in final["observations"]] == ["complete"] * 2
    # The model is told of the one that is shown, and only of that.
    answered = prompts[-1]
    assert "OVERVIEW OF QTSTA" in answered and "OVERVIEW OF QTSTB" in answered and answered.count(live_state.COMPLETE_BELOW) == 1
    elsewhere = [repr([f for f in frames if f.get("choices") and not f["choices"][0].get("finish_reason")]), repr(final), repr(recorded), *prompts,
                 _span_text(exporter.get_finished_spans()), "\n".join(_formatted_logs(caplog))]
    assert [place for place, text in enumerate(elsewhere) if CANARY_EXC in text or f"head {CANARY_DOC}" in text] == []
    # The next question finds in the answer how the text goes on. The library was named in it, and the place reaches the connector as it is.
    said = "".join(f["choices"][0]["delta"].get("content") or "" for f in frames if f.get("choices") and f["choices"][0].get("delta"))
    assert 'The complete text below is part 1 of about 3. Write "continue" for the next one (2-c4A0.0-0123abcd).' in said
    asked = json.dumps({"tool": "zos_program_text", "args": {"library": "QTST.LOAD", "member": "QTSTA", "show": "c", "complete": "2-c4A0.0-0123abcd"}})
    bridge = _tool_setup(monkeypatch, app_mod.tracer, [asked, '{"done": true}'])
    monkeypatch.setattr(app_mod.settings, "zowe_mcp_program_c", True)
    calls = []
    monkeypatch.setattr(bridge, "call_tool", lambda name, arguments, timeout_s=None: (calls.append(arguments), {
        "content": [{"type": "text", "text": "LIST"}], "isError": False, "structuredContent": {"truncated": False}})[1])
    prompts.clear()
    model, chat = app_mod.llm, app_mod.llm.chat
    monkeypatch.setattr(model, "chat", lambda messages, *args, **kwargs: (prompts.append(messages[-1].content), chat(messages, *args, **kwargs))[1], raising=False)
    c.post("/v1/chat", headers=_TOOL_HEADERS, json={"messages": [
        {"role": "user", "content": "Show me the source of my program"}, {"role": "assistant", "content": said}, {"role": "user", "content": "continue"}],
        "stream": True, "tool_research": True})
    assert f"make exactly this request, once:\n{asked}\n" in prompts[0] and calls == [json.loads(asked)["args"]]


@pytest.mark.parametrize(("stop", "new", "cap"), [
    ("model_done", 1, 24), ("no_new_hits", 0, 24), ("packed_cap", 0, 1)])
def test_tool_research_search_hides_the_query_from_spans_logs_metrics_and_feedback(
    client, caplog, monkeypatch, metric_reader, stop, new, cap,
):
    """ADR-0017 D3, D4, G5: a model-written query, which may derive from observation text,
    reaches the retrieval call and nothing else: closed labels and counts in spans and the
    audit line, and an answer record that holds no query. The same holds when the search adds
    nothing and ends the loop, and when it is refused at research mode's packed cap."""
    c, exporter = client
    query = f"IEA500I reason codes {CANARY_EXC}"
    _tool_setup(monkeypatch, app_mod.tracer, [
        json.dumps({"tool": "manuals_search", "args": {"query": query}}), '{"done": true}'])
    monkeypatch.setattr(app_mod.settings, "tool_research_enabled", True)
    monkeypatch.setattr(app_mod.settings, "research_max_packed_excerpts", cap)
    monkeypatch.setattr(app_mod.settings, "tool_research_without_excerpts_enabled", False)
    monkeypatch.setattr(app_mod, "tool_catalogue", ("dataset_read", "manuals_search"))
    searched: list[str] = []

    class _Recorded(MagicSearch):
        def __call__(self, *args, **kwargs):
            searched.append(args[3])
            hits, kind, timings = super().__call__(*args, **kwargs)
            if args[3] == query and new:
                hits.append(hits[0].model_copy(update={"chunk_id": "followup-chunk"}))
            return hits, kind, timings

    monkeypatch.setattr(app_mod, "retrieve_search", _Recorded())
    recorded: list[object] = []

    class _Capture:
        def submit(self, record):
            recorded.append(record)

    monkeypatch.setattr(app_mod, "feedback", _Capture())
    with caplog.at_level(logging.DEBUG):
        resp = c.post("/v1/chat", headers=_TOOL_HEADERS, json={
            "messages": [{"role": "user", "content": "What is IEA500I?"}],
            "stream": True, "tool_research": True})
    refused = stop == "packed_cap"
    assert resp.status_code == 200 and searched[1:] == ([] if refused else [query])
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "v1.chat")
    assert {k: v for k, v in root.attributes.items() if k.startswith("rag.tool_research")} == {
        "rag.tool_research_steps": 2 if stop == "model_done" else 1,
        "rag.tool_research_calls": 0,
        "rag.tool_research_searches": 0 if refused else 1,
        "rag.tool_research_stop_reason": stop, **({"rag.tool_research_refused": 1} if refused else {}),
    }
    made = {"rag.tool_step": 1, "rag.tool_step_action": "tool", "rag.tool_step_source": "manuals",
            "rag.tool_step_outcome": "complete", "rag.tool_step_hits": 1 + new,
            "rag.tool_step_new_hits": new}
    assert [dict(s.attributes) for s in spans if s.name == "answer.tool_step"] == {
        "model_done": [made, {"rag.tool_step": 2, "rag.tool_step_action": "done"}],
        "no_new_hits": [made],
        "packed_cap": [{"rag.tool_step": 1, "rag.tool_step_action": "refused"}],
    }[stop]
    logs_blob = "\n".join(_formatted_logs(caplog))
    assert ('"source":"manuals"' in logs_blob) is not refused
    assert ('"tools":["manuals_search"]' in logs_blob) is not refused
    for blob, where in ((_span_text(spans), "spans"), (logs_blob, "logs"),
                        (_metric_text(metric_reader), "metric labels"), (resp.text, "the response"),
                        (repr(recorded), "the feedback record")):
        assert CANARY_EXC not in blob, f"the follow-up query leaked into {where}"
    assert len(recorded) == 1  # a search-only turn is recorded, without the query


def test_failure_hides_canaries_but_keeps_error_type(client, caplog, monkeypatch):
    c, exporter = client
    monkeypatch.setattr(
        app_mod, "retrieve_search", MagicSearch(exc=RuntimeError(CANARY_EXC))
    )
    with caplog.at_level(logging.INFO):
        resp = c.post(
            "/v1/search",
            json={"query": CANARY_QUERY},
            headers={"X-Canary-Probe": CANARY_HEADER},
        )
    assert resp.status_code == 502
    logs_blob = "\n".join(_formatted_logs(caplog))
    for canary in CANARIES:
        assert canary not in logs_blob, f"{canary} leaked into stdout JSON"
    assert "RuntimeError" in logs_blob
    spans = exporter.get_finished_spans()
    assert spans, "failure must still render spans"
    spans_blob = _span_text(spans)
    for canary in CANARIES:
        assert canary not in spans_blob, f"{canary} leaked into spans"
    root = next(s for s in spans if s.name == "v1.search")
    assert root.status.status_code == trace.StatusCode.ERROR
    assert root.status.description == "RuntimeError"
    assert any(
        e.name == "exception"
        and e.attributes.get("exception.type") == "RuntimeError"
        for e in root.events
    )


@pytest.mark.parametrize(
    ("path", "stream", "endpoint", "failure"),
    [
        ("/v1/answer", False, "answer", "sync_retrieval"),
        ("/v1/answer", True, "answer", "awaited_retrieval"),
        ("/v1/chat/completions", True, "chat", "awaited_retrieval"),
        ("/v1/chat", False, "chat", "sync_retrieval"),
        ("/v1/chat", True, "chat", "sync_retrieval"),
    ],
)
def test_attachment_failures_hide_canaries(
    client, metric_reader, caplog, monkeypatch, path, stream, endpoint, failure,
):
    """Escaping failures must be private before SDK export."""
    connection, exporter = client
    calls = []

    def fail_sync(*args, **kwargs):
        calls.append(failure)
        raise RuntimeError(" / ".join(CANARIES))

    async def fail_awaited(*args, **kwargs):
        await asyncio.sleep(0)
        fail_sync(*args, **kwargs)

    fail = fail_awaited if failure.startswith("awaited") else fail_sync
    monkeypatch.setattr(app_mod, "retrieve_search", fail)
    messages = [
        {"role": "user", "content": "Original synthetic question"},
        {"role": "assistant", "content": "Original synthetic answer"},
        {"role": "user", "content": CANARY_QUERY},
    ]
    headers = {
        "X-Canary-Probe": CANARY_HEADER,
        "traceparent": "00-1234567890abcdef1234567890abcdef-abcdef1234567890-01",
    }
    with caplog.at_level(logging.INFO):
        payload = {"stream": stream}
        payload.update({"query": CANARY_QUERY} if endpoint == "answer" else {"messages": messages})
        response = connection.post(path, headers=headers, json=payload)
    # Anchored follow-ups run the literal and anchor legs concurrently, so both call
    # retrieve_search before fail-fast surfaces the single failure.
    expected_calls = [failure, failure] if endpoint == "chat" else [failure]
    assert calls == expected_calls
    # A /v1/chat* stream has started its response before it retrieves: the same code and
    # message are its one error frame, and everything recorded below (root span, RED labels,
    # request count) is what the envelope's request records.
    if endpoint == "chat" and stream:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        frames = [json.loads(line[len("data: "):]) for line in response.text.splitlines()
                  if line.startswith("data: {")]
        assert frames == [{"error": {"code": "upstream_error", "message": "retrieval failed"},
                           "verification_state": "generation_incomplete"}]
        assert response.text.endswith("data: [DONE]\n\n") and ": keepalive" not in response.text
        for canary in CANARIES:
            assert canary not in response.text
    else:
        assert response.status_code == 502
        assert response.headers["content-type"].startswith("application/json")
        assert response.json() == {"code": "upstream_error", "message": "retrieval failed"}

    spans = exporter.get_finished_spans()
    assert spans, "failure must still render spans"
    logs_blob = "\n".join(_formatted_logs(caplog))
    spans_blob = _span_text(spans)
    metrics_blob = _metric_text(metric_reader)
    for canary in CANARIES:
        assert canary not in spans_blob, f"{canary} leaked into spans"
        assert canary not in logs_blob, f"{canary} leaked into stdout JSON"
        assert canary not in metrics_blob, f"{canary} leaked into metric labels"
    assert _metric_label_keys(metric_reader) <= FINITE_METRIC_LABELS
    root_name = f"v1.{endpoint}"
    roots = [span for span in spans if span.name == root_name]
    assert len(roots) == 1
    root = roots[0]
    expected_type = "RuntimeError"
    assert root.status.status_code == trace.StatusCode.ERROR
    assert root.status.description == expected_type
    assert [dict(event.attributes) for event in root.events if event.name == "exception"] == [
        {"exception.type": expected_type},
    ]
    assert root.kind == trace.SpanKind.SERVER
    assert root.context.trace_id == 0x1234567890ABCDEF1234567890ABCDEF
    assert root.parent.span_id == 0xABCDEF1234567890
    assert len(root.attributes["http.request_id"]) == 12
    assert root.attributes["http.request_id"] in logs_blob
    counts = _points(metric_reader, "rag.requests.total")
    assert len(counts) == 1 and counts[0].value == 1
    assert dict(counts[0].attributes) == {
        "endpoint": endpoint, "outcome": "upstream_error", "query_class": "unknown",
    }
    assert sum(point.count for point in _points(metric_reader, "rag.request.duration")) == 1


@pytest.mark.parametrize(
    "enabled,end_on_exit,awaited",
    [(True, False, True), (True, True, False), (False, False, False)],
)
def test_safe_attachment_preserves_parent_and_lifetime(enabled, end_on_exit, awaited):
    provider, exporter = _provider()
    span_tracer = (
        provider.get_tracer("attachment") if enabled else trace.NoOpTracerProvider().get_tracer("off")
    )
    root = tracing_mod.start_span(span_tracer, "root")
    ambient = trace.get_current_span()

    async def escape():
        with tracing_mod.use_span(root, end_on_exit=end_on_exit):
            assert trace.get_current_span() is root
            with tracing_mod.start_as_current_span(span_tracer, "child"):
                pass
            if awaited:
                await asyncio.sleep(0)
            raise RuntimeError(CANARY_EXC)

    try:
        with pytest.raises(RuntimeError, match=CANARY_EXC):
            asyncio.run(escape())
        assert trace.get_current_span() is ambient
        assert root.is_recording() == (enabled and not end_on_exit)
        if not end_on_exit:
            app_mod._span_error(root, RuntimeError(CANARY_EXC))
            root.end()
        with pytest.raises(RuntimeError), tracing_mod.start_span(span_tracer, "child"):  # Never attached.
            raise RuntimeError(CANARY_EXC)
        spans = exporter.get_finished_spans()
        assert CANARY_EXC not in _span_text(spans)
        if enabled:
            assert {span.name for span in spans} == {"root", "child"}
            child = next(span for span in spans if span.name == "child")
            assert child.parent.span_id == root.get_span_context().span_id
            finished_root = next(span for span in spans if span.name == "root")
            assert finished_root.status.status_code == (
                trace.StatusCode.UNSET if end_on_exit else trace.StatusCode.ERROR
            )
            assert [dict(event.attributes) for event in finished_root.events] == (
                [] if end_on_exit else [{"exception.type": "RuntimeError"}]
            )
        else:
            assert not spans
    finally:
        provider.shutdown()


def test_metric_labels_hide_canaries_and_stay_finite(
    client, metric_reader, monkeypatch
):
    c, _exporter = client
    monkeypatch.setattr(
        app_mod, "retrieve_search", MagicSearch(exc=RuntimeError(CANARY_EXC))
    )
    c.post("/v1/search", json={"query": CANARY_QUERY})
    monkeypatch.setattr(app_mod, "retrieve_search", MagicSearch())
    c.post("/v1/search", json={"query": CANARY_QUERY})
    blob = _metric_text(metric_reader)
    for canary in CANARIES:
        assert canary not in blob, f"{canary} leaked into metric labels"
    assert _metric_label_keys(metric_reader) <= FINITE_METRIC_LABELS


def test_exception_frames_carry_no_message_or_source():
    try:
        raise ValueError(CANARY_EXC)
    except ValueError:
        import sys

        line = JsonFormatter().format(
            logging.makeLogRecord(
                {"msg": "failed", "levelname": "ERROR", "name": "t", "exc_info": sys.exc_info()}
            )
        )
    payload = json.loads(line)
    assert payload["error_type"] == "ValueError"
    assert CANARY_EXC not in line
    assert "test_telemetry_privacy.py" in payload["trace"]


def test_attachment_privacy_negative_control(client, metric_reader, caplog, monkeypatch):
    """Restoring SDK attachment defaults must trip the endpoint canary."""
    monkeypatch.setattr(app_mod, "use_span", trace.use_span)
    with pytest.raises(AssertionError, match="leaked into spans"):
        test_attachment_failures_hide_canaries(
            client, metric_reader, caplog, monkeypatch,
            "/v1/answer", False, "answer", "sync_retrieval",
        )


def test_the_cluster_lane_fails_when_the_collectors_log_holds_a_question(tmp_path):
    write_stub(tmp_path / "kubectl", """#!/bin/sh
case "$*" in
  *pod-security*) printf restricted ;;
  *readyReplicas*) printf 1 ;;
  *status.phase}*) printf Running ;;
  *' python3 - '*) printf '%s\\n' "$@" | grep '^canary-' > "$ASKED" ;;
  *'logs deploy/otelcol '*) cat "$ASKED" ;;
esac
""")
    lane = subprocess.run(["sh", str(REPO / "scripts/ci/observability_lane.sh"), "ns"], capture_output=True, text=True,
                          env={"PATH": system_path(tmp_path), "ASKED": str(tmp_path / "asked")}, check=False)
    assert lane.returncode == 1 and "canary_scan_logs: hits=2\n" in lane.stdout, lane.stderr


def _settings_of_a_pod_with_no_variable(monkeypatch):
    from rosetta.config import Settings

    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    return Settings(_env_file=None)


def test_the_start_up_list_names_every_changed_setting_and_shows_no_free_text(monkeypatch):
    """Every Settings field, none listed here: a text in it (a secret, a URL, a path, a
    model name) is named and never shown; a number or a boolean is shown, and so is a word
    of a closed choice. An untouched pod lists nothing."""
    plain = _settings_of_a_pod_with_no_variable(monkeypatch)
    assert plain.away_from_default() == []
    fields = type(plain).model_fields
    assert len(fields) > 150
    for name in fields:
        key = name.upper()
        assert plain.model_copy(update={name: CANARY_HEADER}).away_from_default() == [key], name
        assert plain.model_copy(update={name: 987654321}).away_from_default() == [f"{key}=987654321"], name
        assert plain.model_copy(update={name: 0.125}).away_from_default() == [f"{key}=0.125"], name
        if isinstance(getattr(plain, name), bool):
            flipped = not getattr(plain, name)
            assert plain.model_copy(update={name: flipped}).away_from_default() == [f"{key}={str(flipped).lower()}"]
    # A closed choice shows its word; the same word in a free-text field is only named.
    assert plain.model_copy(update={"prompt_order": "stable_cache", "llm_model_reasoning": "stable_cache"},
                            ).away_from_default() == ["LLM_MODEL_REASONING", "PROMPT_ORDER=stable_cache"]


def test_the_start_up_list_reads_the_pods_own_variables(monkeypatch):
    plain = _settings_of_a_pod_with_no_variable(monkeypatch)
    for key, text in {"QDRANT_API_KEY": CANARY_HEADER, "LLM_BASE_URL": f"http://{CANARY_EXC}.invalid/v1",
                      "ANSWER_HIT_LIMIT": "24", "EMBED_TIMEOUT_S": "45.5", "CHAT_STREAM_PROGRESS_ENABLED": "true",
                      "LLM_TOKEN_COUNT_SOURCE": "estimate"}.items():
        monkeypatch.setenv(key, text)
    assert type(plain)(_env_file=None).away_from_default() == [
        "QDRANT_API_KEY", "EMBED_TIMEOUT_S=45.5", "LLM_BASE_URL", "ANSWER_HIT_LIMIT=24",
        "CHAT_STREAM_PROGRESS_ENABLED=true", "LLM_TOKEN_COUNT_SOURCE=estimate"]


def test_the_agent_logs_its_changed_settings_once_at_start_and_none_of_their_text(
    monkeypatch, servable_representation_gate,
):
    """The start-up line through the real lifespan and the JSON formatter: a secret and a
    model name the pod was given are named, a number is shown, and no log line of the start
    carries their text."""
    lines: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append(JsonFormatter().format(record))

    keep = Keep()
    logging.getLogger("agent").addHandler(keep)  # configure_logging replaces the root's handlers
    try:
        with agent_client(monkeypatch, llm=FakeLLM(), search=MagicSearch(), env={
            "OTEL_EXPORTER_OTLP_ENDPOINT": "", "QDRANT_API_KEY": CANARY_HEADER,
            "LLM_MODEL_REASONING": CANARY_DOC, "ANSWER_HIT_LIMIT": "24",
        }):
            held = app_mod.settings.away_from_default()
    finally:
        logging.getLogger("agent").removeHandler(keep)
    started = [json.loads(line) for line in lines if "settings_away_from_default" in line]
    assert len(started) == 1 and started[0]["settings"] == held
    assert {"QDRANT_API_KEY", "LLM_MODEL_REASONING", "ANSWER_HIT_LIMIT=24"} <= set(held)
    # The digest every answer of this pod carries, beside the listed keys that enter it.
    assert re.fullmatch(r"[0-9a-f]{12}", started[0]["settings_digest"])
    counted = started[0]["digest_settings"]
    assert {"LLM_MODEL_REASONING", "ANSWER_HIT_LIMIT=24"} <= set(counted) < set(held)
    assert "QDRANT_API_KEY" not in counted
    blob = "\n".join(lines)
    assert lines and not any(canary in blob for canary in CANARIES)


def _turns(monkeypatch) -> list:
    """Every turn's facts the agent makes from here on."""
    made, real = [], app_mod.TurnFacts
    monkeypatch.setattr(app_mod, "TurnFacts", lambda **facts: made.append(real(**facts)) or made[-1])
    return made


def test_a_chat_request_holds_the_groups_signed_for_it(monkeypatch, servable_representation_gate):
    """docs/agent.md#user-groups through the served routes: what a consumer finds in the turn's facts,
    also when the request waited longer than a statement's 60 s for its slot."""
    key, proven = "k" * 40, app_mod._user_groups

    def after_a_wait(request, body):
        request.state.started -= 100.0
        return proven(request, body)

    monkeypatch.setattr(app_mod, "_user_groups", after_a_wait)
    turns = _turns(monkeypatch)
    body = json.dumps({"messages": [{"role": "user", "content": "What is IEA500I?"}]}).encode()
    stamp, stated = str(int(time.time()) - 100), base64.urlsafe_b64encode(b'{"groups": ["Storage"]}').decode()
    with agent_client(monkeypatch, llm=FakeLLM(), search=MagicSearch(), env={
        "OTEL_EXPORTER_OTLP_ENDPOINT": "", "GROUP_STATEMENT_KEY": key,
    }) as c:
        for asked_at, signed_for, names in (
            ("/v1/chat", "/v1/chat", {"Storage"}),
            ("/v1/chat/completions", "/v1/chat/completions", {"Storage"}),
            ("/v1/chat/completions", "/v1/chat", set()),
        ):
            nonce = f"n{len(turns)}"
            # The contract's own words (docs/agent.md), not the code's function.
            text = "\n".join(("v1", stamp, nonce, signed_for, "", hashlib.sha256(body).hexdigest(), stated))
            mac = hmac.new(key.encode(), text.encode(), hashlib.sha256).hexdigest()
            resp = c.post(asked_at, content=body, headers={
                "Content-Type": "application/json", "X-Rosetta-Groups": f"v1.{stamp}.{nonce}.{stated}.{mac}"})
            assert resp.status_code == 200
            assert turns[-1].groups == names and "Storage" not in repr(turns[-1])
    assert len(turns) == 3


def test_an_unproven_group_statement_leaves_the_turn_as_it_was_and_logs_only_its_cause(
    monkeypatch, servable_representation_gate, capsys
):
    """docs/agent.md#user-groups: nothing is permitted by it, nothing else depends on it, and the
    names a client claimed are not logged."""
    stated = base64.urlsafe_b64encode(json.dumps({"groups": [CANARY_HEADER]}).encode()).decode()
    asked = {"messages": [{"role": "user", "content": "What is IEA500I?"}]}
    with agent_client(monkeypatch, llm=FakeLLM(), search=MagicSearch(), env={
        "OTEL_EXPORTER_OTLP_ENDPOINT": "", "GROUP_STATEMENT_KEY": "k" * 40,
    }) as c:
        claimed = c.post("/v1/chat", json=asked, headers={
            "X-Rosetta-Groups": f"v1.{int(time.time())}.n.{stated}.{'0' * 64}"})
        plain = c.post("/v1/chat", json=asked)
    logs = capsys.readouterr().err
    assert claimed.status_code == plain.status_code == 200
    assert claimed.json()["choices"] == plain.json()["choices"]
    assert logs.count('"action":"user_groups","outcome":"refused","reason":"signature"') == 1
    assert stated not in logs and CANARY_HEADER not in logs


# --- The caller's model key (docs/agent.md#caller-model-keys) ---

_SITE_KEY = "sk-site-key-0123456789"
_USER_KEY = "sk-canary-user-key-Q7xx81"
_DEPARTMENT_KEY = "sk-canary-department-key-R2"
_STATEMENT_KEY = "canary_statement_key_0123456789abcdef"
_UPSTREAM_TEXT = "canary-upstream LiteLLM_VerificationToken"
_ANSWERED = (
    'data: {"choices": [{"delta": {"content": "Answer text."}}]}\n\n'
    'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n\ndata: [DONE]\n\n')


class _Gateway:
    """The model gateway: records whose key each request carries and answers a chat with `reply`;
    a prompt count (one output token) is answered unless `refuse_counts`."""

    def __init__(self, reply=None, *, refuse_counts=False):
        self.reply = reply or (lambda: httpx2.Response(
            200, text=_ANSWERED, headers={"content-type": "text/event-stream"}))
        self.refuse_counts = refuse_counts
        self.keys: list[str | None] = []

    def handle(self, request):
        self.keys.append(request.headers.get("authorization"))
        if json.loads(request.content).get("max_tokens") == 1 and not self.refuse_counts:
            return httpx2.Response(200, json={"usage": {"prompt_tokens": 7}})
        return self.reply()


def _refused(status, kind):
    return lambda: httpx2.Response(status, json={"error": {
        "message": f"{_UPSTREAM_TEXT} {_USER_KEY}", "type": kind, "param": None, "code": str(status)}})


def _timed_out():
    raise httpx2.ReadTimeout(_UPSTREAM_TEXT)


@contextlib.contextmanager
def _caller_key_agent(monkeypatch, gateway, *, tls=True, search=None, **env):
    """The app with the switch on, its real model client and count on `gateway`, reached as the
    TLS listener passes a request on (`tls=False`: as the plain one does)."""
    with agent_client(monkeypatch, search=search or MagicSearch(), env={
        "OTEL_EXPORTER_OTLP_ENDPOINT": "", "LLM_API_KEY": _SITE_KEY,
        "CALLER_MODEL_KEYS_ENABLED": "true", "LLM_BASE_URL": "https://llm.internal/v1", "LOG_LEVEL": "DEBUG", **env,
    }) as plain:
        # The app's own client, with the Settings the app built it from.
        transport = httpx2.MockTransport(gateway.handle)
        monkeypatch.setattr(app_mod.llm, "_client", httpx2.AsyncClient(transport=transport))
        monkeypatch.setattr(app_mod, "tokenizer", CompletionUsageTokenizer.from_settings(
            app_mod.llm._settings, client=httpx2.Client(transport=transport)))
        yield TestClient(_TlsMark(app_mod.app)) if tls else plain


def _ask(client, *, stream=False, key=None, groups=None):
    """One question with a personal key (a list: one header each), with proven groups, with both or
    with neither."""
    body = json.dumps({"messages": [{"role": "user", "content": "What is IEA500I?"}], "stream": stream}).encode()
    headers = {"content-type": "application/json"}
    if groups is not None:
        stated = base64.urlsafe_b64encode(json.dumps({"groups": groups}).encode()).decode()
        parts = [str(int(time.time())), secrets.token_hex(8)]
        mac = user_groups.signature(_STATEMENT_KEY.encode(), *parts, "/v1/chat", "",
                                    hashlib.sha256(body).hexdigest(), stated)
        headers["x-rosetta-groups"] = ".".join(("v1", *parts, stated, mac))
    keys = [key] if isinstance(key, str) else key or []
    return client.post("/v1/chat", content=body, headers=[*headers.items(), *(("x-model-key", one) for one in keys)])


def _error_code(resp, stream):
    if not stream:
        return resp.json().get("code")
    return next((f["error"]["code"] for f in chat_frames(resp.text) if "error" in f), None)


@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
@pytest.mark.parametrize("reply,status,code", [
    (None, 200, None),
    (_refused(401, "token_not_found_in_db"), 401, "model_key_rejected"),
    (_refused(400, "expired_key"), 401, "model_key_rejected"),
    (_refused(403, "key_model_access_denied"), 403, "model_key_not_allowed"),
    (_refused(429, "budget_exceeded"), 402, "model_key_budget_exceeded"),
    (_refused(400, "budget_exceeded"), 402, "model_key_budget_exceeded"),
    (_refused(400, "bad_request_error"), 502, "upstream_error"),
    (_refused(429, "rate_limit_error"), 429, "model_key_rate_limited"),
    (_timed_out, 504, "model_timeout"),
], ids=["answered", "rejected", "expired-400", "not-allowed", "budget", "budget-400", "bad-request", "rate", "timeout"])
def test_a_callers_model_key_is_sent_alone_and_recorded_nowhere(
    monkeypatch, servable_representation_gate, capsys, metric_reader, reply, status, code, stream
):
    """Every reasoning-model request of the turn carries the caller's key and never the site's;
    neither the key nor the gateway's text reaches the reply, a log line, a span or a metric."""
    provider, exporter = _provider()
    gateway = _Gateway(reply)
    readable, groups = [], app_mod._user_groups
    monkeypatch.setattr(app_mod, "_user_groups", lambda request, body: (
        readable.append("x-model-key" in request.headers), groups(request, body))[1])
    with _caller_key_agent(monkeypatch, gateway) as c:
        monkeypatch.setattr(app_mod, "tracer", provider.get_tracer("test"))
        monkeypatch.setattr(answer_core_mod, "tracer", provider.get_tracer("test"))
        resp = _ask(c, key=_USER_KEY, stream=stream)
    assert resp.status_code == (200 if stream else status)
    assert _error_code(resp, stream) == code
    if stream:  # the excerpts of an answer that failed, never of one that was refused
        assert ('"supplied_evidence"' in resp.text) is (code in (None, "upstream_error", "model_timeout"))
    assert readable and not any(readable)  # taken off before a route reads the headers
    # A count and the answer; a refused answer is not asked again without streaming.
    assert gateway.keys == [f"Bearer {_USER_KEY}"] * 2
    logs = capsys.readouterr().err
    assert '"action":"turn_calls"' in logs
    recorded = "\n".join((logs, _span_text(exporter.get_finished_spans()), _metric_text(metric_reader)))
    for canary in (_USER_KEY, _SITE_KEY, _UPSTREAM_TEXT):
        assert canary not in recorded + resp.text
    if code is None:
        assert '"model_key":"personal"' in logs


_DEPARTMENTS = "Dept A=dept-a,Dept B=dept-b"


@pytest.mark.parametrize("tls,asked,code", [
    (True, {}, "model_key_missing"),
    (True, {"groups": ["dept a", "Dept C"]}, "model_key_missing"),
    (False, {"key": _USER_KEY}, "model_key_insecure"),
    (False, {"groups": ["Dept A"]}, "model_key_insecure"),
    (True, {"key": "sk canary\tkey 0123456789", "groups": ["Dept A"]}, "model_key_rejected"),
    (True, {"key": [_USER_KEY, _USER_KEY + "-second"]}, "model_key_rejected"),
    (True, {"groups": ["Dept B"]}, "department_key_unavailable"),
], ids=["none", "no-mapped-group", "plain-http", "department-plain-http", "malformed-personal", "two-headers", "empty-entry"])
def test_a_turn_without_a_usable_model_key_ends_before_any_work(
    monkeypatch, servable_representation_gate, capsys, tmp_path, tls, asked, code
):
    """No search, no model request and no fall-back to the site's key, nor from an unusable personal
    key to the department's. Group names are compared exactly."""
    for name, value in {"dept-a": _DEPARTMENT_KEY, "dept-b": "\n"}.items():
        (tmp_path / name).write_text(value)
    gateway = _Gateway()
    search = MagicSearch(exc=AssertionError("searched"))
    with _caller_key_agent(
        monkeypatch, gateway, tls=tls, search=search, DEPARTMENT_KEYS_PATH=str(tmp_path),
        DEPARTMENT_KEY_GROUPS=_DEPARTMENTS, GROUP_STATEMENT_KEY=_STATEMENT_KEY,
    ) as c:
        resp = _ask(c, **asked)
    assert resp.json()["code"] == code
    assert gateway.keys == []
    logs = capsys.readouterr().err
    assert code in logs
    for canary in (_USER_KEY, _DEPARTMENT_KEY, _STATEMENT_KEY, "sk canary"):
        assert canary not in logs + resp.text


def test_a_refused_request_makes_no_turn_and_an_accepted_one_makes_one(monkeypatch, servable_representation_gate):
    """docs/agent.md#turn-facts: a turn's facts exist only after its route's entry checks, so
    nothing that takes them runs for a refused request, and it searches and asks a model nothing."""
    gateway, search = _Gateway(), MagicSearch(exc=AssertionError("searched"))
    turns, keyed = _turns(monkeypatch), {"x-model-key": _USER_KEY}
    chat, answer, question = "/v1/chat", "/v1/answer", "What is IEA500I?"
    ask = {chat: {"messages": [{"role": "user", "content": question}]}, answer: {"query": question}}
    off = "is not enabled on this deployment"
    refused = [row for path in ask for row in (
        (path, {}, 401, "model_key_missing"),
        (path, {"stream": True}, 503, "representation_unavailable"),
        (path, {}, 503, "not_configured"),
    )] + [
        # ADR-0013 D5: never a silent ordinary answer, also for an explicit false.
        (chat, {"research_mode": True}, 422, f"research mode {off}"),
        ("/v1/chat/completions", {**ask[chat], "research_mode": False, "stream": True}, 422, "research_mode_disabled"),
        (chat, {"tool_research": True, "stream": True}, 422, f"tool research {off}"),
        (chat, {"state_of_play": True, "stream": True}, 422, "state_of_play_disabled"),
    ]
    with _caller_key_agent(monkeypatch, gateway, search=search) as c:
        for path, body, status, said in refused:
            with monkeypatch.context() as patch:
                if said == "representation_unavailable":
                    patch.setattr(app_mod, "serving_gate", ServingGateFake(outcome="unavailable"))
                if said == "not_configured":
                    patch.setattr(app_mod.settings, "llm_model_reasoning", None)
                resp = c.post(path, json={**ask.get(path, {}), **body}, headers={} if said == "model_key_missing" else keyed)
            assert (resp.status_code, turns) == (status, []) and said in resp.json().values(), (path, said, resp.text)
        assert gateway.keys == []
        search.exc = None
        for path, stream in itertools.product(ask, (False, True)):
            assert c.post(path, json={**ask[path], "stream": stream}, headers=keyed).status_code == 200
            assert [turn.key_class for turn in turns] == ["personal"]
            turns.clear()


def test_a_department_key_follows_the_mappings_order_and_the_mount(
    monkeypatch, servable_representation_gate, capsys, tmp_path
):
    """A user in two mapped groups gets the one listed first, and a replaced entry is used by the
    next turn without a restart. The user's own key goes before it. A department key the gateway
    does not know is not reported as the user's own."""
    gateway = _Gateway()
    (tmp_path / "dept-b").write_text(_DEPARTMENT_KEY + "-other")
    with _caller_key_agent(monkeypatch, gateway, DEPARTMENT_KEYS_PATH=str(tmp_path),
                           DEPARTMENT_KEY_GROUPS=_DEPARTMENTS, GROUP_STATEMENT_KEY=_STATEMENT_KEY) as c:
        for key in (_DEPARTMENT_KEY, _DEPARTMENT_KEY + "-next"):
            (tmp_path / "dept-a").write_text(key + "\n")
            assert _ask(c, groups=["Dept B", "Dept A"]).status_code == 200
            assert gateway.keys == [f"Bearer {key}"] * 2
            gateway.keys.clear()
        assert _ask(c, groups=["Dept A"], key=_USER_KEY).status_code == 200
        unknown = httpx2.MockTransport(_Gateway(_refused(400, "expired_key"), refuse_counts=True).handle)
        app_mod.llm._client = httpx2.AsyncClient(transport=unknown)
        app_mod.tokenizer._client = httpx2.Client(transport=unknown)
        assert _error_code(_ask(c, groups=["Dept A"]), False) == "department_key_unavailable"
    assert gateway.keys == [f"Bearer {_USER_KEY}"] * 2
    logs = capsys.readouterr().err
    assert logs.count('"model_key":"department"') >= 2 and _DEPARTMENT_KEY not in logs


def test_one_callers_refusal_leaves_the_next_callers_turn_alone(monkeypatch, servable_representation_gate):
    """The refused caller's count and answer change no state another caller's turn reads: the next
    turn is counted by the gateway and answered with its own key."""
    refused = _Gateway(_refused(401, "expired_key"), refuse_counts=True)
    with _caller_key_agent(monkeypatch, refused) as c:
        assert _error_code(_ask(c, key=_USER_KEY), False) == "model_key_rejected"
        served = _Gateway()
        app_mod.llm._client = httpx2.AsyncClient(transport=httpx2.MockTransport(served.handle))
        app_mod.tokenizer._client = httpx2.Client(transport=httpx2.MockTransport(served.handle))
        resp = _ask(c, key=_USER_KEY + "-second")
    assert refused.keys == [f"Bearer {_USER_KEY}"] * 2
    assert resp.status_code == 200
    assert served.keys == [f"Bearer {_USER_KEY}-second"] * 2


def test_with_the_switch_off_a_key_header_changes_nothing(monkeypatch, servable_representation_gate):
    gateway = _Gateway()
    with _caller_key_agent(monkeypatch, gateway, CALLER_MODEL_KEYS_ENABLED="false") as c:
        assert _ask(c, key=_USER_KEY).status_code == 200
    assert gateway.keys == [f"Bearer {_SITE_KEY}"] * 2
