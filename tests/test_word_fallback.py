"""The word search while the embedding endpoint is away (docs/retrieval.md section 7g). The sparse
search itself is in test_query_filters.py, the history rule in test_chat_api.py."""

from __future__ import annotations

import asyncio
import socket
import ssl
import time
from types import SimpleNamespace

import httpx2
import pytest

from rosetta.agent import app as app_mod
from rosetta.agent import word_fallback
from rosetta.agent.word_fallback import RETRY_AFTER_S, WordSearchFallback
from rosetta.config import Settings
from rosetta.ingest.bounds import EmbedInputTooLarge
from rosetta.ports import DenseUnavailable
from tests.fakes import EmbedderFake, make_hit
from tests.helpers_agent_local import agent_client, sse_events

NOTE = ("At least one search for this answer could use only the words of the question, "
        "so relevant passages may be missing.")
NOTHING_FOUND = (
    "No manual excerpts were found for this question this time. The manuals may still cover it: ask again in a "
    "few minutes, or use words the manuals use, such as an English term, a message ID or a command name.")


class _Endpoint(EmbedderFake):
    """Fails each question with `fault` after `takes` seconds of `now`; None answers."""

    def __init__(self, fault=None, takes=0.0):
        self.fault, self.takes, self.now, self.asked = fault, takes, 0.0, 0

    def dense_query(self, queries):
        self.asked += 1
        self.now += self.takes
        if self.fault is not None:
            raise self.fault
        return super().dense_query(queries)


def _status(code):
    request = httpx2.Request("POST", "http://embed.test/v1/embeddings")
    return httpx2.HTTPStatusError("x", request=request, response=httpx2.Response(code, request=request))


def _connect(cause):
    error = httpx2.ConnectError("x")
    error.__cause__ = cause
    return error


def _fallback(endpoint):
    return WordSearchFallback(endpoint, Settings(_env_file=None, embed_max_input_chars=200), lambda: endpoint.now)


@pytest.mark.parametrize(("fault", "away"), [
    (_connect(ConnectionRefusedError()), True), (httpx2.ReadTimeout("x"), True),
    (httpx2.RemoteProtocolError("x"), True), (_status(429), True), (_status(503), True),
    (_connect(socket.gaierror()), False), (_connect(ssl.SSLCertVerificationError()), False),
    (_status(401), False), (_status(500), False), (KeyError("data"), False),
], ids=["refused", "timeout", "dropped", "429", "503", "unknown-host", "tls", "401", "500", "malformed"])
def test_only_an_endpoint_that_is_away_is_answered_by_the_words(fault, away):
    with pytest.raises(DenseUnavailable if away else type(fault)):
        _fallback(_Endpoint(fault)).dense_query(["q"])


def test_a_slow_failure_is_paid_once_until_the_endpoint_answers_again():
    endpoint = _Endpoint(httpx2.ReadTimeout("x"), takes=10.0)
    fallback = _fallback(endpoint)
    for _ in range(3):
        with pytest.raises(DenseUnavailable):
            fallback.dense_query(["q"])
    assert endpoint.asked == 1
    with pytest.raises(EmbedInputTooLarge):  # refused as ever, not searched by its words
        fallback.dense_query(["q" * 201])
    endpoint.now += RETRY_AFTER_S
    endpoint.fault = None
    assert fallback.may_ask() and not fallback.may_ask()  # one caller asks for all
    fallback.ended(endpoint.now, unavailable=False)
    assert fallback.dense_query(["q"]) and endpoint.asked == 2
    # A fast failure is not remembered: the next question asks again.
    endpoint.fault, endpoint.takes = _status(503), 0.1
    for _ in range(2):
        with pytest.raises(DenseUnavailable):
            fallback.dense_query(["q"])
    assert endpoint.asked == 4


@pytest.fixture
def away(monkeypatch, servable_representation_gate):
    """The agent with the key on and an embedding endpoint that never answers; `hits` is what the
    words find, `outcomes` what each request was recorded as."""
    state = SimpleNamespace(hits=[], outcomes=[])

    def search(_qdrant, embedder, _collection, query, **_):
        try:
            embedder.dense_query([query])
        except DenseUnavailable:
            return state.hits, "nl", {"embed_ms": 1, "qdrant_ms": 1, "word_search_only": 1}
        raise AssertionError("the endpoint is away")

    monkeypatch.setattr(app_mod, "record_request", lambda _e, outcome, **_: state.outcomes.append(outcome))
    with socket.create_server(("127.0.0.1", 0)) as silent, agent_client(
        monkeypatch, search=search, llm=SimpleNamespace(), env={
            "WORD_SEARCH_FALLBACK_ENABLED": "true", "EMBED_MODE": "vllm", "EMBED_MODEL": "m",
            "EMBED_BASE_URL": f"http://127.0.0.1:{silent.getsockname()[1]}/v1", "EMBED_MODEL_REVISION": "r",
            "HEALTH_EMBED_TIMEOUT_S": "0.1", "EMBED_TIMEOUT_S": "8",
        },
    ) as state.client:
        yield state


def test_every_response_of_a_word_search_says_so_and_none_claims_absence(away):
    away.hits = [make_hit()]
    started = time.monotonic()
    assert away.client.post("/v1/search", json={"query": "q"}).json()["word_search_only"] is True
    assert time.monotonic() - started < 4  # waits as long as the readiness ping, not EMBED_TIMEOUT_S
    away.hits = []
    body = away.client.post("/v1/answer", json={"query": "q"}).json()
    assert (body["answer"], body["word_search_only"]) == (f"{NOTE}\n\n{NOTHING_FOUND}", True)
    [(_, final)] = sse_events(away.client.post("/v1/answer?stream=true", json={"query": "IEA999I"}).text)
    assert final["word_search_only"] is True and final["answer"] == (
        f"{NOTE}\n\nNo manual excerpts that carry IEA999I were found this time. "
        "The manuals may still cover it: ask again in a few minutes.")
    chat = away.client.post("/v1/chat", json={"messages": [{"role": "user", "content": "q"}]}).json()
    assert chat["word_search_only"] is True and chat["choices"][0]["message"]["content"].startswith(NOTE)
    assert away.outcomes == ["word_search_only"] * 4


@pytest.mark.parametrize(("status", "ready"), [(503, 200), (401, 503)])
def test_the_pod_stays_ready_only_while_the_endpoint_is_away(away, monkeypatch, status, ready):
    asked = []

    class Pool:
        async def get(self, *_, **__):
            return SimpleNamespace(status_code=200, text="all shards are ready")

        async def post(self, *_, **__):
            asked.append(1)
            return SimpleNamespace(status_code=status)

    endpoint = _Endpoint()
    fallback = _fallback(endpoint)
    fallback.ended(-10.0, unavailable=True)
    monkeypatch.setattr(app_mod, "word_fallback", fallback)
    monkeypatch.setattr(app_mod, "http", Pool())
    # While a slow failure is remembered the probe answers without asking the endpoint.
    assert away.client.get("/healthz").status_code == 200 and not asked
    endpoint.now += RETRY_AFTER_S
    health = away.client.get("/healthz")
    assert (health.status_code, health.json()["embed"], len(asked)) == (ready, False, 1)
    assert fallback.may_ask() and fallback.may_ask()  # a reply to the probe ends the wait for questions too


@pytest.mark.parametrize(("healthz_limit", "first"), [(1.0, 200), (0.05, 503)], ids=["ping-ends", "healthz-ends-it"])
def test_an_endpoint_that_hangs_keeps_the_pod_ready_within_the_readiness_probe(away, monkeypatch, healthz_limit, first):
    """Connecting can take longer than the 12 s of the probe (17.5 s at HTTP_CONNECT_RETRIES=5). Whichever limit ends
    the ping, the failure is remembered, so the next probe answers at once."""
    asked = []

    class Pool:
        async def get(self, *_, **__):
            return SimpleNamespace(status_code=200, text="all shards are ready")

        async def post(self, *_, **__):
            asked.append(1)
            await asyncio.sleep(3)
            return SimpleNamespace(status_code=503)

    # The fixture's ping limit is 0.1 s, so a slow failure is one of 0.04 s here.
    monkeypatch.setattr(word_fallback, "SLOW_FAILURE_S", 0.04)
    monkeypatch.setattr(app_mod, "word_fallback", WordSearchFallback(_Endpoint(), Settings(_env_file=None)))
    monkeypatch.setattr(app_mod, "http", Pool())
    monkeypatch.setattr(app_mod, "HEALTHZ_TIMEOUT_S", healthz_limit)
    assert [away.client.get("/healthz").status_code for _ in range(2)] == [first, 200]
    assert len(asked) == 1
