"""Timeout + retry plumbing for every outbound call.

No live Qdrant/vLLM: clients dial only in-process loopback recorders.
"""

import asyncio
import contextlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx2
import pytest
from fastapi.testclient import TestClient

from rosetta.agent import app as app_mod
from rosetta.agent.answer import HttpxLLMClient
from rosetta.config import (
    QDRANT_CLIENT_KEEPALIVE_EXPIRY_S,
    QDRANT_SERVER_KEEPALIVE_S,
    Settings,
    qdrant_pool_limits,
)
from rosetta.ports import ChatMessage
from tests.helpers_agent_local import set_agent_env


def _settings(**kw) -> Settings:
    return Settings(
        qdrant_url="http://localhost:6333",
        llm_base_url="http://llm.internal/v1",
        llm_model_reasoning="test-reasoning-model",
        _env_file=None,
        **kw,
    )


def _spy_transport(monkeypatch) -> dict:
    """Capture HTTPTransport / AsyncHTTPTransport kwargs without reaching into httpx2 internals
    (`_pool._retries` is private and may break on version bumps)."""
    captured: dict = {}
    real = httpx2.HTTPTransport
    real_async = httpx2.AsyncHTTPTransport

    def spy(**kw):
        captured.update(kw)
        return real(**kw)

    def spy_async(**kw):
        captured.update(kw)
        return real_async(**kw)

    monkeypatch.setattr(httpx2, "HTTPTransport", spy)
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", spy_async)
    return captured


def test_answer_client_uses_setting_and_never_retries(monkeypatch):
    captured = _spy_transport(monkeypatch)
    s = _settings(answer_timeout_s=12.5)
    llm = HttpxLLMClient(s)
    client = llm._sync_http()
    assert client.timeout.read == 12.5
    # /v1/answer is single shot: connection retries are off.
    assert captured["retries"] == 0


def test_chat_after_close_fails_loudly(monkeypatch):
    """close() must not null the client: a post-shutdown chat() raises, never rebuilds."""
    captured = _spy_transport(monkeypatch)
    llm = HttpxLLMClient(_settings())
    client = llm._sync_http()
    client.close()
    llm.close()
    assert captured["retries"] == 0
    with pytest.raises(RuntimeError, match="closed"):
        llm.chat([ChatMessage(role="user", content="q")])


@pytest.mark.anyio
async def test_llm_client_closes_its_own_pools_but_never_a_borrowed_one():
    class Borrowed:
        closes = 0

        def close(self):
            Borrowed.closes += 1

        async def aclose(self):
            Borrowed.closes += 1

    borrowed = HttpxLLMClient(_settings(), client=Borrowed())  # type: ignore[arg-type]
    borrowed.close()
    await borrowed.aclose()
    assert Borrowed.closes == 0

    owned = HttpxLLMClient(_settings())
    sync_pool, async_pool = owned._sync_http(), owned._async_http()
    owned.close()
    await owned.aclose()
    assert sync_pool.is_closed and async_pool.is_closed


def test_answer_chat_retries_nothing_on_connect_error():
    s = _settings()

    class RaisingClient:
        def __init__(self):
            self.posts = 0

        def post(self, *a, **k):
            self.posts += 1
            raise httpx2.ConnectError("boom")

        def close(self):
            pass

    rc = RaisingClient()
    llm = HttpxLLMClient(s, rc)  # type: ignore[arg-type]
    with pytest.raises(httpx2.ConnectError):
        llm.chat([ChatMessage(role="user", content="q")])
    assert rc.posts == 1


class _ModelServer:
    """Loopback HTTP/1.1 keep-alive chat endpoint answering SSE. While armed it holds requests
    until `hold_for` are in flight or none has come for a moment; `held` counts the requests that
    arrived while holding, so a pool cap of N shows as at most N."""

    QUIET_S = 0.15
    FRAMES = (
        b'data: {"choices": [{"delta": {"content": "pooled"}}]}\n\n'
        b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n\n'
        b"data: [DONE]\n\n"
    )

    def __init__(self):
        self.lock = threading.Lock()
        self.open = self.held = self.in_flight = self.posts = 0
        self.hold_for = 0
        self.last_came = 0.0
        self.released = threading.Event()
        self.hang = False  # answer one frame, then keep the stream open until the client leaves
        self.stop = threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                with owner.lock:
                    owner.open += 1

            def finish(self):
                try:
                    super().finish()
                finally:
                    with owner.lock:
                        owner.open -= 1

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                with owner.lock:
                    owner.posts += 1
                    owner.in_flight += 1
                    owner.last_came = time.monotonic()
                    if not owner.released.is_set():
                        owner.held += 1
                    if owner.in_flight >= owner.hold_for:
                        owner.released.set()
                while not owner.released.wait(owner.QUIET_S):
                    if time.monotonic() - owner.last_came >= owner.QUIET_S:
                        owner.released.set()
                try:
                    if owner.hang:
                        self._hang()
                    else:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", str(len(owner.FRAMES)))
                        self.end_headers()
                        self.wfile.write(owner.FRAMES)
                finally:
                    with owner.lock:
                        owner.in_flight -= 1

            def _hang(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                first = owner.FRAMES.split(b"\n\n")[0] + b"\n\n"
                ping = b": ping\n\n"
                try:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(first), first))
                    self.wfile.flush()
                    while not owner.stop.wait(0.05):
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(ping), ping))
                        self.wfile.flush()
                except OSError:
                    pass  # the client closed its end
                self.close_connection = True

            def log_message(self, *args):
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 64  # the default backlog of 5 drops SYNs from a burst of 11

        self.server = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def arm(self, hold_for: int) -> None:
        with self.lock:
            self.held, self.hold_for = 0, hold_for
            self.released.clear()

    def settings(self, **kw) -> Settings:
        return Settings(
            qdrant_url="http://localhost:6333",
            llm_base_url=f"http://127.0.0.1:{self.server.server_address[1]}/v1",
            llm_model_reasoning="test-reasoning-model",
            _env_file=None,
            **kw,
        )

    def server_address_port(self) -> int:
        return self.server.server_address[1]

    def close(self) -> None:
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()


# The setting's floor: one call more than the pool admits must wait for a free connection.
_POOL = {"http_max_connections": 10, "http_max_keepalive_connections": 5, "answer_timeout_s": 3.0}


@pytest.mark.anyio
@pytest.mark.parametrize("sync", [False, True], ids=["achat", "chat"])
async def test_model_client_queues_calls_beyond_the_configured_connection_limit(sync):
    """The reasoning client's own pools follow HTTP_MAX_CONNECTIONS: N+1 concurrent calls hold
    at most N connections and every call completes (the extra one waits, never fails)."""
    server = _ModelServer()
    llm = HttpxLLMClient(server.settings(**_POOL))
    question = [ChatMessage(role="user", content="q")]
    try:
        if sync:
            # The sync pool is built lazily and unlocked: one call first, as its sequential callers do.
            await asyncio.to_thread(llm.chat, question)
            server.posts = 0
            server.arm(hold_for=11)
            loop = asyncio.get_running_loop()
            with ThreadPoolExecutor(max_workers=11) as threads:  # the default pool can be smaller
                results = await asyncio.gather(
                    *(loop.run_in_executor(threads, llm.chat, question) for _ in range(11))
                )
        else:
            server.arm(hold_for=11)
            results = await asyncio.gather(*(llm.achat(question) for _ in range(11)))
    finally:
        llm.close()
        await llm.aclose()
        server.close()
    assert [r.content for r in results] == ["pooled"] * 11
    assert server.posts == 11
    assert server.held <= 10


@pytest.mark.anyio
async def test_abandoned_model_streams_release_their_connections():
    """A token stream the caller closes early or cancels gives its connection back: after N such
    streams, N+1 concurrent calls still complete inside the same N-connection pool."""
    server = _ModelServer()
    llm = HttpxLLMClient(server.settings(**_POOL))
    question = [ChatMessage(role="user", content="q")]

    async def close_after_first_token():
        stream = llm.chat_stream(question)
        assert (await stream.__anext__())["delta"] == "pooled"
        await stream.aclose()

    async def cancel_after_first_token():
        got_token = asyncio.Event()

        async def consume():
            async for _ in llm.chat_stream(question):
                got_token.set()

        task = asyncio.create_task(consume())
        await asyncio.wait_for(got_token.wait(), 3.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        server.hang = True
        await asyncio.gather(*(close_after_first_token() for _ in range(5)),
                             *(cancel_after_first_token() for _ in range(5)))
        for _ in range(60):  # the server sees every abandoned connection closed by the client
            if server.open == 0:
                break
            await asyncio.sleep(0.05)
        assert server.open == 0
        server.hang = False
        server.arm(hold_for=11)
        results = await asyncio.gather(*(llm.achat(question) for _ in range(11)))
    finally:
        await llm.aclose()
        server.close()
    assert [r.content for r in results] == ["pooled"] * 11
    assert server.held <= 10



@pytest.mark.anyio
async def test_agent_lifespan_pools_queue_calls_beyond_the_configured_connection_limit(monkeypatch):
    """HTTP_MAX_CONNECTIONS bounds every HTTP pool the lifespan builds (shared async, shared sync,
    reasoning client): N+1 concurrent calls on each hold at most N connections and complete."""
    server = _ModelServer()
    url = f"http://127.0.0.1:{server.server_address_port()}/v1"
    for key, value in {
        "QDRANT_URL": "http://localhost:6333", "EMBED_MODE": "hash", "ALLOW_HASH_MODE": "true",
        "LLM_BASE_URL": url, "LLM_MODEL_REASONING": "test-reasoning-model",
        "LLM_TOKEN_COUNT_SOURCE": "estimate", "ANSWER_TIMEOUT_S": "3", "EMBED_TIMEOUT_S": "3",
        "HTTP_MAX_CONNECTIONS": "10", "HTTP_MAX_KEEPALIVE_CONNECTIONS": "5",
    }.items():
        monkeypatch.setenv(key, value)

    class FakeAsyncQdrantClient:
        def __init__(self, **kw):
            pass

        def close(self):
            pass

    monkeypatch.setattr("qdrant_client.AsyncQdrantClient", FakeAsyncQdrantClient)
    question = [ChatMessage(role="user", content="q")]
    body = {"model": "test-reasoning-model", "messages": [{"role": "user", "content": "q"}]}
    held: dict[str, tuple[int, int]] = {}

    threads = ThreadPoolExecutor(max_workers=11)  # the default pool can be smaller than 11

    async def burst(name, call):
        server.posts = 0
        server.arm(hold_for=11)
        await asyncio.gather(*(call() for _ in range(11)))
        held[name] = (server.posts, server.held)

    try:
        async with app_mod.lifespan(app_mod.app):
            await burst("async", lambda: app_mod.http.post(f"{url}/chat/completions", json=body))
            await burst("sync", lambda: asyncio.get_running_loop().run_in_executor(
                threads, partial(app_mod.http_sync.post, f"{url}/chat/completions", json=body)))
            await burst("model", lambda: app_mod.llm.achat(question))
    finally:
        threads.shutdown()
        server.close()
    assert {name: posts for name, (posts, _) in held.items()} == {"async": 11, "sync": 11, "model": 11}
    assert {name: count <= 10 for name, (_, count) in held.items()} == {"async": True, "sync": True, "model": True}


def test_agent_lifespan_timeouts_and_retries(monkeypatch):
    monkeypatch.setenv("QDRANT_URL", "http://localhost:6333")
    # CI/dev embed profile: hash mode, explicitly allowed
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    monkeypatch.setenv("LLM_MODEL_REASONING", "test-reasoning-model")
    monkeypatch.setenv("QDRANT_TIMEOUT_S", "11")
    monkeypatch.setenv("EMBED_TIMEOUT_S", "7")
    monkeypatch.setenv("HTTP_CONNECT_RETRIES", "3")

    captured: dict = {}
    transport_kw = _spy_transport(monkeypatch)

    class FakeAsyncQdrantClient:
        def __init__(self, **kw):
            captured.update(kw)

        def close(self):
            pass

    # Only the async class is swapped: lifespan must construct AsyncQdrantClient
    # unconditionally — the sync QdrantClient class is never consulted.
    monkeypatch.setattr("qdrant_client.AsyncQdrantClient", FakeAsyncQdrantClient)

    # Spy httpx2.Client: lifespan builds the sync retrieval-leg pool and closes it on shutdown.
    sync_closed = []
    real_client_cls = httpx2.Client

    class SpySyncClient(real_client_cls):
        def close(self):
            sync_closed.append(True)
            super().close()

    monkeypatch.setattr(app_mod.httpx2, "Client", SpySyncClient)
    with TestClient(app_mod.app) as _c:
        assert captured["timeout"] == 11.0
        assert app_mod.http.timeout.read == 7.0
        # The sync retrieval-leg pool carries the embed timeout (embedder uses
        # the client default; tokenizer/reranker pass their own per call).
        assert app_mod.http_sync.timeout.read == 7.0
        assert transport_kw["retries"] == 3
    assert sync_closed == [True]


@contextlib.contextmanager
def _qdrant_on(host="127.0.0.1"):
    """A keep-alive HTTP/1.1 server that answers as Qdrant does; yields its URL and what it was
    asked, each request as (path, client port, headers)."""
    asked: list[tuple[str, int, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            asked.append((self.path, self.client_address[1], dict(self.headers)))
            body = b'{"result":{"collections":[]},"status":"ok","time":0,"version":"1.19.2"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer((host, 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://{host}:{server.server_address[1]}", asked
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def agent_qdrant(monkeypatch):
    """`agent_qdrant(url)`: the real Qdrant client with the arguments the agent's start gives it."""
    from qdrant_client.async_qdrant_client import AsyncQdrantClient

    captured: dict = {}

    class Spy:
        def __init__(self, **kw):
            captured.update(kw)

        def close(self):
            pass

    monkeypatch.setattr("qdrant_client.AsyncQdrantClient", Spy)
    set_agent_env(monkeypatch)
    with TestClient(app_mod.app):
        pass
    return lambda url: AsyncQdrantClient(**{**captured, "url": url})


def test_agent_qdrant_client_requests_uncompressed_responses(agent_qdrant):
    """Qdrant gzips with a chunked body after the headers (~40 ms delayed-ACK stalls on reads), so
    the lifespan client must request identity encoding."""
    async def call(url):
        client = agent_qdrant(url)
        await client.get_collections()
        await client.close()

    with _qdrant_on() as (url, asked):
        asyncio.run(call(url))
    # Every request on the wire (the client may also probe the server version).
    assert asked and {headers["Accept-Encoding"] for _, _, headers in asked} == {"identity"}


@pytest.fixture
def idle(monkeypatch):
    """`idle(seconds)`: a connection pool has been idle for that long, by the clock it reads."""
    real, passed = time.monotonic, []
    monkeypatch.setattr(time, "monotonic", lambda: real() + sum(passed))
    return passed.append


# A pause a pool reuses its connection after, and one it must not.
_IDLE_S = (0.0, 0.2, QDRANT_CLIENT_KEEPALIVE_EXPIRY_S + 0.5)


def test_agent_qdrant_pool_drops_idle_connections_before_the_server_does(agent_qdrant, idle):
    """Qdrant closes idle keep-alive connections after ~4.5-5 s, so the pool expires them first:
    reused within the expiry, never after it."""
    assert QDRANT_CLIENT_KEEPALIVE_EXPIRY_S + 1.0 < QDRANT_SERVER_KEEPALIVE_S

    async def phases(url):
        client = agent_qdrant(url)
        for seconds in _IDLE_S:
            idle(seconds)
            await client.get_collections()
        await client.close()

    with _qdrant_on() as (url, asked):
        asyncio.run(phases(url))
    # The client's version probe (GET /) runs on its own thread and connection at any time.
    first, within, after = (port for path, port, _ in asked if path == "/collections")
    assert within == first != after


def test_healthz_qdrant_probe_never_reuses_a_pooled_connection(monkeypatch):
    """/readyz rides the shared pool (5 s expiry) and must close each connection after a scrape,
    so no scrape reuses one Qdrant may have closed."""
    with _qdrant_on() as (url, asked):
        set_agent_env(monkeypatch, QDRANT_URL=url)
        with TestClient(app_mod.app) as client:
            for _ in range(3):
                client.get("/healthz")
    probes = [(port, headers.get("Connection")) for path, port, headers in asked if path == "/readyz"]
    assert len(probes) == len({port for port, _ in probes}) == 3  # a fresh connection per scrape
    assert {header for _, header in probes} == {"close"}


@pytest.mark.parametrize("host", ["127.0.0.2", "127.0.0.1"])
def test_ingest_and_eval_qdrant_pool_never_reuses_past_the_expiry(host, idle):
    """127.0.0.2 takes the remote branch; on 127.0.0.1 or localhost, qdrant-client's own
    no-keep-alive choice is preserved."""
    from qdrant_client import QdrantClient

    with _qdrant_on(host) as (url, asked):
        client = QdrantClient(url=url, timeout=5, limits=qdrant_pool_limits(url), check_compatibility=False)
        for seconds in _IDLE_S:
            idle(seconds)
            client.get_collections()
        client.close()
    first, within, after = (port for _, port, _ in asked)
    assert after not in (first, within)  # never reused past the expiry
    assert (within == first) is (host != "127.0.0.1")  # loopback: no keep-alive at all


def _qdrant_construction_paths():
    """(name, url, call) for each Qdrant client construction in src/ outside the agent; the spy
    stops each call at construction."""
    from rosetta.eval import chat as eval_chat
    from rosetta.eval import retrieval as eval_retrieval
    from rosetta.ingest import run_ingest

    remote = "http://qdrant.example:6333"
    peer = "http://qdrant-1.example:6333"

    def placement():
        settings = _settings(
            qdrant_shard_number=6,
            qdrant_replication_factor=3,
            qdrant_write_consistency_factor=2,
            qdrant_peer_urls=peer,
        )
        with run_ingest._placement_clients(settings, object()):
            pass

    return [
        ("ingest-writer", remote, lambda: run_ingest._get_qdrant(_settings().model_copy(update={"qdrant_url": remote}))),
        ("ingest-placement-peer", peer, placement),
        ("eval-chat", remote, lambda: eval_chat.evaluate_sessions([], _settings().model_copy(update={"qdrant_url": remote}))),
        ("eval-retrieval", remote, lambda: eval_retrieval.evaluate([], _settings().model_copy(update={"qdrant_url": remote}))),
    ]


@pytest.mark.parametrize("index", range(4), ids=["ingest-writer", "ingest-placement-peer", "eval-chat", "eval-retrieval"])
def test_every_ingest_and_eval_qdrant_client_gets_the_shared_expiry(monkeypatch, index):
    """None may keep httpx's 5 s default keep-alive expiry."""
    import qdrant_client

    from rosetta.ingest import run_ingest

    class Built(Exception):
        pass

    captured: dict = {}

    class SpyQdrantClient:
        def __init__(self, **kw):
            captured.update(kw)
            raise Built

    monkeypatch.setattr(qdrant_client, "QdrantClient", SpyQdrantClient)
    monkeypatch.setattr(run_ingest, "_worker_qdrant", None)
    name, url, call = _qdrant_construction_paths()[index]
    with pytest.raises(Built):
        call()
    assert captured["url"] == url, name
    assert captured["limits"] == qdrant_pool_limits(url), name
    assert captured["limits"].keepalive_expiry == QDRANT_CLIENT_KEEPALIVE_EXPIRY_S


def test_no_qdrant_client_in_src_bypasses_the_keepalive_expiry():
    """Accepted: limits= via qdrant_pool_limits(...) or httpx2.Limits(keepalive_expiry=...)."""
    import ast
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src"

    def callee(node: ast.Call) -> str:
        f = node.func
        return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")

    def carries_expiry(value: ast.expr) -> bool:
        if not isinstance(value, ast.Call):
            return False
        if callee(value) == "qdrant_pool_limits":
            return True
        return callee(value) == "Limits" and any(
            kw.arg == "keepalive_expiry"
            and isinstance(kw.value, ast.Name)
            and kw.value.id == "QDRANT_CLIENT_KEEPALIVE_EXPIRY_S"
            for kw in value.keywords
        )

    sites, bypasses = [], []
    for path in sorted(src.rglob("*.py")):
        if "QdrantClient(" not in (text := path.read_text(encoding="utf-8")):
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and callee(node) in ("QdrantClient", "AsyncQdrantClient"):
                where = f"{path.relative_to(src)}:{node.lineno}"
                sites.append(where)
                limits = next((kw.value for kw in node.keywords if kw.arg == "limits"), None)
                if limits is None or not carries_expiry(limits):
                    bypasses.append(where)
    assert len(sites) >= 5  # agent, ingest writer, placement peers, eval chat, eval retrieval
    assert bypasses == []


def test_manifest_version_probe_opens_a_fresh_connection_per_call():
    from rosetta.manifest import get_qdrant_version

    with _qdrant_on("127.0.0.2") as (url, asked):
        assert [get_qdrant_version(url) for _ in range(2)] == ["1.19.2", "1.19.2"]
    assert len(asked) == len({port for _, port, _ in asked}) == 2


def test_connect_retries_setting_is_bounded():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _settings(http_connect_retries=50)
