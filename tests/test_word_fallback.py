"""The word search while the embedding endpoint is away (docs/retrieval.md section 7g). The sparse
search itself is in test_query_filters.py, the history rule in test_chat_api.py."""

from __future__ import annotations

import socket
import ssl
from types import SimpleNamespace

import httpx2
import pytest

from rosetta.agent import app as app_mod
from rosetta.agent.word_fallback import RETRY_AFTER_S, WordSearchFallback
from rosetta.config import Settings
from rosetta.ingest.bounds import EmbedInputTooLarge
from rosetta.ports import DenseUnavailable
from tests.fakes import EmbedderFake, make_hit
from tests.helpers_agent_local import agent_client, sse_events

NOTE = "Only the word search was available for this answer, so relevant passages may be missing."
NOTHING_FOUND = (
    "The word search found no manual excerpts for this question. The manuals may still cover it: ask again in a "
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
    """The agent with the key on and nothing listening at its embedding endpoint; `hits` is what
    the words find, `outcomes` what each request was recorded as."""
    state = SimpleNamespace(hits=[], outcomes=[])

    def search(_qdrant, embedder, _collection, query, **_):
        try:
            embedder.dense_query([query])
        except DenseUnavailable:
            return state.hits, "nl", {"embed_ms": 1, "qdrant_ms": 1, "word_search_only": 1}
        raise AssertionError("the endpoint is away")

    monkeypatch.setattr(app_mod, "record_request", lambda _e, outcome, **_: state.outcomes.append(outcome))
    with agent_client(monkeypatch, search=search, llm=SimpleNamespace(), env={
        "WORD_SEARCH_FALLBACK_ENABLED": "true", "EMBED_MODE": "vllm", "EMBED_BASE_URL": "http://127.0.0.1:1/v1",
        "EMBED_MODEL": "m", "EMBED_MODEL_REVISION": "r", "HTTP_CONNECT_RETRIES": "0",
    }) as state.client:
        yield state


def test_every_response_of_a_word_search_says_so_and_none_claims_absence(away):
    away.hits = [make_hit()]
    assert away.client.post("/v1/search", json={"query": "q"}).json()["word_search_only"] is True
    away.hits = []
    body = away.client.post("/v1/answer", json={"query": "q"}).json()
    assert (body["answer"], body["word_search_only"]) == (f"{NOTE}\n\n{NOTHING_FOUND}", True)
    [(_, final)] = sse_events(away.client.post("/v1/answer?stream=true", json={"query": "IEA999I"}).text)
    assert final["word_search_only"] is True and final["answer"] == (
        f"{NOTE}\n\nThe word search found no manual excerpts that carry IEA999I. "
        "The manuals may still cover it: ask again in a few minutes.")
    chat = away.client.post("/v1/chat", json={"messages": [{"role": "user", "content": "q"}]}).json()
    assert chat["word_search_only"] is True and chat["choices"][0]["message"]["content"].startswith(NOTE)
    assert away.outcomes == ["word_search_only"] * 4


@pytest.mark.parametrize(("status", "ready"), [(503, 200), (401, 503)])
def test_the_pod_stays_ready_only_while_the_endpoint_is_away(away, monkeypatch, status, ready):
    class Pool:
        async def get(self, *_, **__):
            return SimpleNamespace(status_code=200, text="all shards are ready")

        async def post(self, *_, **__):
            return SimpleNamespace(status_code=status)

    monkeypatch.setattr(app_mod, "http", Pool())
    health = away.client.get("/healthz")
    assert (health.status_code, health.json()["embed"]) == (ready, False)
