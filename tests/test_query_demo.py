"""Unit tests for scripts/query_demo.py (pure functions, no network/docker)."""

import html
import json
from unittest.mock import patch

import httpx2
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from scripts import query_demo

from rosetta.agent.answer import HttpxLLMClient, ParsedAnswer
from rosetta.agent.tokenizer import VllmTokenizer
from rosetta.config import Settings
from rosetta.ports import ChatResult, TokenUsage
from rosetta.retrieve.query import SearchHit
from tests.fakes import embedding_mock, vllm_models_mock

CITE = "SA22-0000-00 z/OS Messages, Chapter 1 > IEA Messages, p. 1-5"
HIT = SearchHit(chunk_id="abc", score=0.0333, cite=CITE, heading="Chapter 1 > IEA Messages", text="IEA500I IOSCMDS COMMAND REJECTED",
                doc_id="SA22-0000-00", title="z/OS Messages", page_label="1-5", chunk_type="message", product="z/OS", version="3.2",
                message_ids=("IEA500I",))


def _unreachable(*_args, **_kwargs):
    raise OSError("Connection refused")


@pytest.fixture
def run(monkeypatch, tmp_path):
    """Runs the tool with these hits and this reply of the model, and reads the JSON it exports."""
    def run(*argv, hits=(HIT,), reply=""):
        monkeypatch.setattr(httpx2, "get", _unreachable)
        monkeypatch.setattr("qdrant_client.QdrantClient", lambda **_: None)
        monkeypatch.setattr(query_demo, "build_embedder", lambda _settings: None)
        monkeypatch.setattr(query_demo, "retrieve_search", lambda *_a, **_k: ([*hits], "identifier", {"embed_ms": 2, "qdrant_ms": 8}))
        monkeypatch.setattr(HttpxLLMClient, "chat", lambda *_a, **_k: ChatResult(content=reply, finish_reason="stop", usage=TokenUsage()))
        assert query_demo.main(["--query", "IEA500I", "--format", "json", "--out", str(tmp_path / "out.json"), *argv]) == 0
        return json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    return run


@pytest.mark.parametrize("script", [None, "//JOB EXEC PGM=EXAMPLE"])
def test_execute_answer_citation_only_uses_parsed_body_state(script):
    fenced = f"```jcl\n{script}\n```\n" if script else ""
    with (
        patch("scripts.query_demo.execute_query", return_value=([HIT], "identifier", {})),
        patch("scripts.query_demo.build_tokenizer", return_value=None),
        patch("rosetta.agent.answer.HttpxLLMClient") as factory,
    ):
        factory.return_value.chat.return_value = ChatResult(
            content=f"{fenced}Sources:\n{CITE}", finish_reason="stop", usage=TokenUsage())
        parsed = query_demo.execute_answer("IEA500I", settings=Settings(_env_file=None))[0]
    assert (parsed.answer, parsed.citations, parsed.script, parsed.script_review_required) == ("", [CITE], script, script is not None)
    assert parsed.verification_state == ("unverified_draft" if script else "generation_incomplete")
    factory.return_value.chat.assert_called_once()
    factory.return_value.close.assert_called_once()


@pytest.mark.parametrize(("effort", "query", "field"), [
    ("low", "IEA500I", "llm_reasoning_effort_simple"),
    ("medium", "diagnose abend S0C4", "llm_reasoning_effort_complex"),
])
def test_cli_answer_counts_the_same_effort_as_completion_near_window(effort, query, field):
    settings = Settings(
        _env_file=None, llm_base_url="http://synthetic/v1", llm_model_reasoning="reasoning",
        llm_max_model_len=4096, llm_reserved_output_tokens=128,
        llm_thinking_reserve_tokens_simple=0, llm_thinking_reserve_tokens_complex=0,
        llm_token_safety_margin=0, **{field: effort},
    )
    original_settings = settings.model_dump()
    counted, completed = [], []

    def respond(request):
        body = json.loads(request.content)
        if request.url.path == "/tokenize":
            counted.append(body)
            # Independent synthetic near-window oracle: omitted effort adds
            # 12 tokens and falsely exceeds the 4096 - 128 = 3968 budget.
            same = body.get("chat_template_kwargs", {}).get("reasoning_effort") == effort
            return httpx2.Response(200, json={"count": 3963 if same else 3975})
        # A buffered answer is read from the streamed wire.
        assert request.url.path == "/v1/chat/completions" and body["stream"] is True
        completed.append(body)
        frames = [{"choices": [{"delta": {"content": f"Original guidance.\n\nCitations:\n{CITE}"}}]},
                  {"choices": [{"delta": {}, "finish_reason": "stop"}]}]
        sse = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"
        return httpx2.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    with (
        httpx2.Client(transport=httpx2.MockTransport(respond)) as client,
        patch("scripts.query_demo.execute_query", return_value=([HIT], "identifier", {})),
        patch("scripts.query_demo.build_tokenizer", return_value=VllmTokenizer("http://synthetic/v1", "reasoning", client=client)),
        patch("rosetta.agent.answer.HttpxLLMClient", side_effect=lambda values: HttpxLLMClient(values, client=client)),
    ):
        parsed = query_demo.execute_answer(query, settings=settings)[0]
    assert (parsed.answer, parsed.citations) == ("Original guidance.", [CITE])
    [completion] = completed
    assert completion["reasoning_effort"] == effort and counted[-1]["messages"] == completion["messages"]
    assert all(body["chat_template_kwargs"] == {"reasoning_effort": effort, "enable_thinking": True} for body in counted)
    assert settings.model_dump() == original_settings


@pytest.mark.parametrize("script", [None, "//STEP1 EXEC PGM=IEFBR14"])
def test_main_cli_answer_json_carries_verification_contract(run, script):
    """An answer without a citation is exported as a draft, a fenced script as one a person must review."""
    fenced = f"\n\n```jcl\n{script}\n```\n" if script else ""
    exported = run("--answer", reply=f"Reissue the command after initialization completes.{fenced}")
    assert (exported["verification_state"], exported["citations"]) == ("unverified_draft", [])
    assert (exported["script"], exported["script_review_required"]) == (script, script is not None)


def test_main_cli_answer_mode_zero_hits_renders_gracefully(run, capsys):
    assert "No relevant manual excerpts found" in run("--answer", hits=())["answer"]
    capsys.readouterr()
    assert query_demo.main(["--query", "ZZZ9Z9Z9Z", "--answer"]) == 0
    assert "No relevant manual excerpts found" in capsys.readouterr().out


def test_main_cli_search_json_is_the_machine_readable_hit_list(run):
    exported = run()
    assert (exported["query"], exported["kind"], exported["timings"]) == ("IEA500I", "identifier", {"embed_ms": 2, "qdrant_ms": 8})
    assert [(hit["chunk_id"], hit["message_ids"]) for hit in exported["hits"]] == [("abc", ["IEA500I"])]


def test_execute_query_emits_v1_search_span(run, monkeypatch):
    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(query_demo, "tracer", provider.get_tracer("test"))
    run()
    [span] = [s for s in exporter.get_finished_spans() if s.name == "v1.search"]
    assert (span.attributes["rag.query_kind"], span.attributes["rag.hits"]) == ("identifier", 1)
    # Raw query text never enters span attributes.
    assert "rag.query" not in span.attributes and "IEA500I" not in str(dict(span.attributes))


@pytest.mark.parametrize("value", ["0", "-3"])
def test_cli_limit_below_one_is_a_usage_error(value, capsys):
    with pytest.raises(SystemExit) as exc:
        query_demo.main(["--query", "IEA500I", "--limit", value])
    assert exc.value.code == 2 and "Limit must be a positive integer" in capsys.readouterr().err


def test_html_escapes_the_question_the_manual_text_and_the_models_answer():
    text, title, message, question, answer, cite, name = (
        "<script>alert(1)</script>", "<b>t</b>", "<i>M</i>", "<img src=x>", "<script>boom()</script>", "<b>cite</b>", "<EVIL>")
    hostile = HIT.model_copy(update={"text": text, "title": title, "message_ids": (message,)})
    found = query_demo.render_query_html(question, "nl", [hostile], {"embed_ms": 1, "qdrant_ms": 2})
    parsed = ParsedAnswer(answer=answer, citations=[cite], script=f"//X EXEC PGM={name}")
    answered = query_demo.render_answer_html("q", "nl", parsed, [HIT], {})
    for page, written in ((found, (text, title, message, question)), (answered, (answer, cite, name))):
        assert page.startswith("<!DOCTYPE html>")
        assert not [raw for raw in written if raw in page or html.escape(raw) not in page]
    assert "Score: 0.0333" in found and "human review required" in answered
    assert "No matching chunks found." in query_demo.render_query_html("q", "nl", [], {})
    plain = query_demo.render_answer_html("q", "nl", ParsedAnswer(answer="a", citations=[], script=None), [], {})
    assert "No direct citations validated" in plain and "human review required" not in plain


@pytest.mark.parametrize(("indices", "status"), [([], "[explicit Citations: section]"), ([1], "[inferred from excerpt [1]]")])
def test_answer_text_says_whether_citations_were_explicit_or_inferred(indices, status):
    parsed = ParsedAnswer(answer="Rejected.", citations=[CITE], script="//X JOB", verification_state="unverified_draft",
                          citations_inferred=bool(indices), inferred_indices=indices)
    rendered = query_demo.render_answer_text("IEA500I", "identifier", parsed, [HIT], {})
    assert f"VALIDATED CITATIONS (1) {status}:" in rendered and f"  * {CITE}" in rendered
    assert "Verification   : [unverified_draft]" in rendered and "human review required" in rendered


# --- The settings of a run -----------------------------------------------------------------
@pytest.fixture
def resolve(monkeypatch):
    """The settings with this environment and these served models (None: no server answers), and what was asked with which headers."""
    def resolve(served, dimension=None, env=None, **named):
        for name in ("DENSE_DIM", "EMBED_MODE", "EMBED_BASE_URL", "LLM_BASE_URL", "OTEL_EXPORTER_OTLP_ENDPOINT"):
            monkeypatch.delenv(name, raising=False)
        for name, value in (env or {}).items():
            monkeypatch.setenv(name, value)
        asked = {}
        for method, answer in (("get", vllm_models_mock(served) if served else _unreachable),
                               ("post", embedding_mock(dimension) if dimension else _unreachable)):
            def reply(url, *, headers=None, answer=answer, **request):
                asked[url] = headers
                return (_unreachable if url.endswith("/healthz") else answer)(url, **request)
            monkeypatch.setattr(httpx2, method, reply)
        return query_demo.resolve_runtime_settings(**named), asked
    return resolve


_NAMED = {"embed_model": "custom-embed", "embed_mode": "vllm", "vllm_url": "http://llm-host:9001/v1", "model": "custom-reasoner"}
_KEPT = {"embed_model": "custom-embed", "embed_mode": "vllm", "llm_base_url": "http://llm-host:9001/v1", "llm_model_reasoning": "custom-reasoner"}


@pytest.mark.parametrize(("served", "named", "expected"), [
    (None, {}, {"embed_mode": "hash", "allow_hash_mode": True}),
    (None, _NAMED, _KEPT),
    ({"9000": ["served-embed-1", "served-embed-2"], "9001": ["served-reasoner-1", "served-reasoner-2"]},
     {**_NAMED, "collection": "custom_collection", "embed_url": "http://embed-host:9000/v1", "dense_dim": 768},
     {**_KEPT, "qdrant_collection": "custom_collection", "embed_base_url": "http://embed-host:9000/v1", "dense_dim": 768}),
    ({"8001": ["Qwen/Qwen3-Embedding-0.6B", "unrelated/model"], "8000": ["google/gemma-4-E4B-it-qat-mobile-ct", "unrelated/model"]},
     {"embed_model": "Qwen3-Embedding-0.6B", "model": "gemma-4-E4B-it-qat-mobile-ct"},
     {"embed_model": "Qwen/Qwen3-Embedding-0.6B", "llm_model_reasoning": "google/gemma-4-E4B-it-qat-mobile-ct"}),
    ({"8000": ["served/only-model"]}, {"model": "requested-reasoner"}, {"llm_model_reasoning": "requested-reasoner"}),
], ids=["no server", "named, no server", "named, several served", "served under its full name", "named, another one served"])
def test_a_named_value_wins_and_a_served_model_only_completes_its_name(resolve, served, named, expected):
    settings, _ = resolve(served, **named)
    assert {name: getattr(settings, name) for name in expected} == expected


def test_resolve_runtime_settings_probes_send_gateway_keys(resolve):
    """Gateway-guarded probes carry the leg's virtual key, so auto-detect works through LiteLLM. The 4096 default never
    stands in for the discovered server's native dimension; only an operator-set DENSE_DIM skips the probe."""
    settings, asked = resolve({"8001": ["Qwen/Qwen3-Embedding-0.6B"], "8000": ["google/gemma-4-E4B-it-qat-mobile-ct"]}, 1024,
                              {"EMBED_API_KEY": "sk-test-embed", "LLM_API_KEY": "sk-test-llm"})
    assert (settings.embed_mode, settings.dense_dim) == ("vllm", 1024)
    embed, llm = ({"Authorization": f"Bearer sk-test-{leg}"} for leg in ("embed", "llm"))
    assert asked == {"http://localhost:8001/v1/models": embed, "http://localhost:8001/v1/embeddings": embed,
                     "http://localhost:8000/v1/models": llm, "http://127.0.0.1:5080/healthz": None}


def test_a_dimension_the_server_contradicts_ends_the_run_and_one_it_cannot_confirm_is_kept_with_a_warning(resolve, capsys):
    served = {"": ["Qwen/Qwen3-Embedding-0.6B"]}
    with pytest.raises(SystemExit, match="512 .* 1024 "):
        resolve(served, 1024, embed_mode="vllm", dense_dim=512)
    settings, _ = resolve(served, embed_mode="vllm", dense_dim=768)
    assert (settings.dense_dim, settings.embed_mode) == (768, "vllm")
    assert "could not be verified" in capsys.readouterr().err


@pytest.mark.parametrize(("endpoint", "env", "expected"), [
    ("http://custom-jaeger:4318", "http://env-collector:4318", "http://custom-jaeger:4318"),
    ("off", "http://env-collector:4318", None),
    (None, " http://env-collector:4318 ", "http://env-collector:4318"),
])
def test_resolve_runtime_settings_otel_endpoint_precedence(resolve, endpoint, env, expected):
    settings, _ = resolve(None, env={"OTEL_EXPORTER_OTLP_ENDPOINT": env}, otel_endpoint=endpoint)
    assert settings.otel_exporter_otlp_endpoint == expected
