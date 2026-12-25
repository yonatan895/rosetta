"""Builders shared by the agent/answer/HTTP suites; tests/fakes.py owns the transport doubles."""

from __future__ import annotations

import contextlib
import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from rosetta.agent import app as app_mod
from rosetta.agent.answer import TruncatedStreamError
from rosetta.agent.tokenizer import FallbackTokenizer
from rosetta.config import Settings
from rosetta.retrieve.query import SearchHit
from tests import helpers_agent_clock as agent_clock

_FALLBACK = FallbackTokenizer()

_AGENT_ENV = {
    "QDRANT_URL": "http://localhost:6333",
    "EMBED_MODE": "hash",
    "ALLOW_HASH_MODE": "true",
    "LLM_BASE_URL": "http://llm.internal/v1",
    "LLM_MODEL_REASONING": "test-reasoning-model",
    # The model host above does not exist. With the default connect retries every app start
    # would sleep through them before its start-up token count fails; tests of the retries
    # set the value themselves.
    "HTTP_CONNECT_RETRIES": "0",
}


def agent_hit(
    text: str = "IEA500I synthetic text",
    doc_id: str = "SA22-0000-00",
    *,
    cite: str | None = None,
    heading: str = "Chapter 2 > IEA500I",
    page_label: str = "1-6",
    chunk_id: str = "abc123",
    chunk_type: str = "message",
    **overrides,
) -> SearchHit:
    """The synthetic manual hit; its cite keeps the manual shape, so citation tests exercise
    the allowlist rather than the shape gate."""
    return SearchHit(
        chunk_id=chunk_id,
        score=0.42,
        cite=cite or f"{doc_id} Synthetic Reference, {heading}, p. {page_label}",
        heading=heading,
        text=text,
        doc_id=doc_id,
        title="Synthetic Reference",
        page_label=page_label,
        chunk_type=chunk_type,
        product="z/OS",
        version="9.9",
        message_ids=("IEA500I",),
        **overrides,
    )


def write_certificate(directory: Path, name: str) -> Path:
    """`tls.key` and `tls.crt`, a self-signed certificate for `name`, in `directory`; its path."""
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-nodes", "-keyout", "tls.key", "-out", "tls.crt", "-days", "2", "-subj", f"/CN={name}",
                    "-addext", f"subjectAltName=DNS:{name}"], cwd=directory, check=True, capture_output=True)
    return directory / "tls.crt"


def set_agent_env(monkeypatch, **overrides) -> None:
    """Register the hermetic agent env (hash mode is explicitly allowed)."""
    for key, value in {**_AGENT_ENV, **overrides}.items():
        monkeypatch.setenv(key, value)


@contextlib.contextmanager
def agent_client(
    monkeypatch,
    *,
    llm=None,
    search=None,
    tokenizer=_FALLBACK,
    env: dict[str, str] | None = None,
    no_waits: bool = False,
):
    """Real app lifespan over TestClient with the hermetic env. `search` is patched before the
    lifespan builds the app, `llm`/`tokenizer` after (the lifespan assigns both). With `no_waits`
    what a request waits for takes no time (tests/helpers_agent_clock.py)."""
    set_agent_env(monkeypatch, **(env or {}))
    if search is not None:
        monkeypatch.setattr(app_mod, "retrieve_search", search)
    # An ordinary chat's turn, as the docs Pipe states it: without it no chat turn is recorded.
    with TestClient(app_mod.app, headers={"X-Rosetta-Chat": "ordinary"},
                    backend_options={"loop_factory": agent_clock.AgentLoop} if no_waits else None) as client:
        if llm is not None:
            monkeypatch.setattr(app_mod, "llm", llm)
        if tokenizer is not None:
            monkeypatch.setattr(app_mod, "tokenizer", tokenizer)
        with agent_clock.no_waits(client) if no_waits else contextlib.nullcontext():
            yield client


def sse_events(text: str) -> list[tuple[str, dict]]:
    """(event-name, payload) pairs of a raw SSE stream; multi-line data is joined and a frame
    without `event:` reads as "message" (unlike `fakes.parse_sse_events`)."""
    events: list[tuple[str, dict]] = []
    name = "message"
    data: list[str] = []
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            if data:
                events.append((name, json.loads("\n".join(data))))
                name, data = "message", []
        elif line.startswith("event:"):
            name = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].strip())
    if data:
        events.append((name, json.loads("\n".join(data))))
    return events


def chat_frames(text: str) -> list[dict]:
    """JSON objects from `data:` lines, excluding the `[DONE]` sentinel."""
    return [
        json.loads(line[len("data: "):])
        for line in text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]


def answer_frames(text: str) -> list[dict]:
    """The chunk frames of a chat stream that answered. Comment lines and progress frames
    (empty `choices`, one `progress` object) carry none of the answer and are left out; a turn
    that failed after its headers fails here, named by its error frame's code."""
    frames = chat_frames(text)
    failed = [frame["error"]["code"] for frame in frames if "error" in frame]
    assert not failed, f"the stream ended in an error frame: {failed}"
    return [frame for frame in frames if not (frame.get("choices") == [] and "progress" in frame)]


class StreamStubLLM:
    """Streams the given items, then either ends or raises `error`; `chat`
    fails loudly because the streaming surfaces must never call it."""

    def __init__(self, items: tuple[dict, ...], error: BaseException | None = None):
        self.items = items
        self.error = error

    async def chat_stream(self, messages, *args, **kwargs):
        for item in self.items:
            yield item
        if self.error is not None:
            raise self.error

    def chat(self, *args, **kwargs):
        raise AssertionError("non-stream chat must not run on the stream path")


def truncation_after_token(reason: int = 1) -> StreamStubLLM:
    """One visible token, then a typed incomplete-upstream failure."""
    return StreamStubLLM(
        ({"type": "token", "delta": "Partial ", "token": "Partial ", "ttft_ms": 12},),
        TruncatedStreamError(reason),
    )


def model_settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        llm_base_url="http://llm.internal/v1",
        llm_model_reasoning="test-reasoning-model",
        embed_mode="hash",
        allow_hash_mode=True,
        **overrides,
    )


def recording_root():
    from opentelemetry.sdk.trace import TracerProvider

    return TracerProvider().get_tracer("test").start_span("root")
