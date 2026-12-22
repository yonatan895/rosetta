"""Several reasoning models served by one agent process (docs/agent.md#served-models).

The real app lifespan and clients against a local HTTP gateway that keeps every request, so what
one model is sent can be compared with what it is sent when it is the only model."""

from __future__ import annotations

import json
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from scripts.airgap import operator_keys, served_window

from rosetta.agent import answer_research, answer_tools
from rosetta.agent import app as app_mod
from rosetta.agent.serve import _TlsMark
from rosetta.agent.served_models import listed_state, other_model_settings
from rosetta.answer_settings import answer_settings_digest
from rosetta.config import Settings
from rosetta.ports import ChatMessage, ModelCredential
from tests.helpers_agent_local import agent_client, agent_hit, write_certificate
from tests.test_chat_api import _ENTRY_SECRET, _TOOL_HEADERS
from tests.test_chat_images import _parts, _png, _url

KEYS = operator_keys.model_keys()


def model(index: int) -> dict[str, str]:
    """Settings for one model, every model key set and none equal to another index's where the
    key has that many values."""
    efforts = [("low", "medium"), ("medium", "high"), ("high", "xhigh"), ("low", "xhigh"), ("medium", "xhigh")][index]
    return {
        "LLM_MODEL_REASONING": f"gateway-{index}", "LLM_MAX_MODEL_LEN": str(40000 + 1000 * index),
        "LLM_RESERVED_OUTPUT_TOKENS": str(1000 + index), "LLM_ANSWER_OUTPUT_CEILING": str(9000 + index),
        "STATE_OF_PLAY_MAX_TOKENS": str(500 + index),
        "LLM_THINKING_RESERVE_TOKENS_SIMPLE": str(2000 + index),
        "LLM_THINKING_RESERVE_TOKENS_COMPLEX": str(3000 + index),
        "LLM_REASONING_EFFORT_SIMPLE": efforts[0], "LLM_REASONING_EFFORT_COMPLEX": efforts[1],
        "LLM_REASONING_EFFORTS": ",".join(efforts), "LLM_EXTRA_BODY": json.dumps({"top_k": 10 + index}),
        "LLM_EFFORT_TRANSPORT": ("top_level", "chat_template")[index % 2],
        "LLM_TOKEN_COUNT_SOURCE": ("estimate", "completion_usage")[index % 2],
        "CHAT_MAX_TURNS": str(2 + index), "CHAT_MAX_PRIOR_TURN_CHARS": str(300 + 50 * index),
        "ANSWER_HIT_LIMIT": str(5 + index), "RETRIEVE_MAX_CHUNKS_PER_DOC": str(3 + index),
        "ANSWER_SELECT_CANDIDATES": str(20 + index), "ANSWER_SELECT_EXCERPT_CHARS": str(400 + index),
        "ANSWER_EXPAND_BUDGET": str(6 + index), "ANSWER_WINDOW_BUDGET": str(10 + index),
        "RESEARCH_MAX_PACKED_EXCERPTS": str(12 + index), "IDENTIFIER_LOOKUPS_PACKED_EXCERPTS": str(4 + index),
        "READ_WHOLE_TOKEN_BUDGET": str(8000 + index), "CHAT_IMAGES_ENABLED": ("false", "true")[index % 2],
        "LLM_IMAGE_TOKEN_RESERVE": str(700 + index), "RESEARCH_PLAN_MAX_TOKENS": str(600 + index),
        "RESEARCH_PLAN_MAX_EXCERPTS": str(9 + index), "RESEARCH_PLAN_EXCERPT_CHARS": str(1500 + index),
        "TOOL_RESEARCH_PLAN_MAX_TOKENS": str(800 + index), "TOOL_RESEARCH_PLAN_EFFORT": efforts[index % 2],
        "LLM_MAX_CONCURRENT": str(8 + index),
    }


def catalogue_env(*indexes: int) -> dict[str, str]:
    """The agent's environment for these models, as the chart renders it."""
    first, *others = indexes
    env = {**model(first), "LLM_MODEL_ID": f"m{first}", "LLM_MODELS": ""}
    if others:
        env["LLM_MODELS"] = json.dumps({"keys": KEYS, "models": [
            {"id": f"m{index}", "label": f"Model {index}", "settings": model(index)} for index in others]})
    return env


class Gateway:
    """`certificate`: speak TLS with it, as `https://localhost`."""

    def __init__(self, certificate: Path | None = None) -> None:
        self.calls: list[dict] = []
        self.gate = threading.Event()
        self.gate.set()
        self.held: set[str] = set()
        self.cards: list[dict] | None = []
        self.refuse: dict[str, int] = {}  # bearer key -> the status its counts get
        self.refusal: tuple[int, str] | None = None  # status and error type of every other call
        self.cookies: dict[str, str] = {}  # bearer key -> the cookie set on each answer to it
        self.empty_streams = False  # a stream ends without a word; the client asks again without one
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args) -> None:
                return None

            def reply(self, status: int, body: bytes, kind: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(body)))
                key = (self.headers.get("authorization") or "").removeprefix("Bearer ")
                if key in gateway.cookies:
                    self.send_header("set-cookie", f"{gateway.cookies[key]}; Path=/")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path == "/readyz":  # Qdrant's, for the health check
                    self.reply(200, b"all shards are ready", "text/plain")
                    return
                status = 200 if gateway.cards is not None else 500
                self.reply(status, json.dumps({"data": gateway.cards}).encode())

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                key = (self.headers.get("authorization") or "").removeprefix("Bearer ")
                gateway.calls.append({"path": self.path, "key": key, "body": body, "cookie": self.headers.get("cookie")})
                if body.get("max_tokens") == 1:
                    status = gateway.refuse.get(key, 200)
                    self.reply(status, json.dumps({"usage": {"prompt_tokens": 50}}).encode())
                    return
                if gateway.refusal is not None:
                    status, kind = gateway.refusal
                    self.reply(status, json.dumps({"error": {"message": "refused", "type": kind}}).encode())
                    return
                if body["model"] in gateway.held:
                    gateway.gate.wait(10)
                opening = str(body["messages"][0]["content"])
                planning = (answer_tools.is_planning_prompt(opening)
                            or opening == answer_research.PLAN_SYSTEM_PROMPT)
                text = '{"done": true}' if planning else (
                    f"Written by {body['model']}.\n\nCitations:\n- {agent_hit().cite}\n")
                if gateway.empty_streams:
                    if body.get("stream"):
                        self.reply(200, b"data: [DONE]\n\n", "text/event-stream")
                    else:
                        self.reply(200, json.dumps({"choices": [{
                            "message": {"content": text}, "finish_reason": "stop"}]}).encode())
                    return
                frames = [{"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]},
                          {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]
                self.reply(200, ("".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
                                 + "data: [DONE]\n\n").encode(), "text/event-stream")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        if certificate is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certificate, certificate.with_suffix(".key"))
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
            self.url = f"https://localhost:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def bodies(self, name: str) -> list[dict]:
        return [call["body"] for call in self.calls if call["body"]["model"] == name]


@pytest.fixture
def gateway():
    found = Gateway()
    yield found
    found.server.shutdown()
    found.server.server_close()


@pytest.fixture
def tls_gateway(tmp_path, monkeypatch):
    """The gateway as callers' keys need it, its certificate trusted as the chart sets a site CA."""
    certificate = write_certificate(tmp_path, "localhost")
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    found = Gateway(certificate)
    yield found
    found.server.shutdown()
    found.server.server_close()


SITE = {
    "RESEARCH_MODE_ENABLED": "true", "STATE_OF_PLAY_ENABLED": "true", "LLM_API_KEY": "agent-key",
    "TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "manuals_search",
    "TOOL_RESEARCH_ENTRY_SECRET": _ENTRY_SECRET, "REQUEST_DEADLINE_S": "300", "ANSWER_SELECT_ENABLED": "true",
}


def agent(monkeypatch, gateway: Gateway, *indexes: int, **env: str):
    searches: list = []

    def search(_qdrant, _embedder, _collection, query, *_args, limit=8, **_kwargs):
        searches.append((query, limit))
        return [agent_hit(chunk_id=f"c{n}", text=f"IEA500I part {n}") for n in range(limit)], "nl", {}

    return agent_client(monkeypatch, search=search, tokenizer=None,
                        env={**SITE, "LLM_BASE_URL": gateway.url, **catalogue_env(*indexes), **env})


HISTORY = [turn for n in range(8) for turn in (
    {"role": "user", "content": f"Question {n} about IEA500I"}, {"role": "assistant", "content": f"answer {n} " * 90})]
ASK = {"role": "user", "content": "Compare IEA500I with its earlier form and explain why"}
REQUESTS = {
    "answer": ("/v1/answer", {"query": "What is IEA500I?"}),
    "answer-stream": ("/v1/answer", {"query": "What is IEA500I?", "stream": True}),
    "chat": ("/v1/chat", {"messages": [*HISTORY, ASK]}),
    "chat-stream": ("/v1/chat", {"messages": [*HISTORY, ASK], "stream": True}),
    "thorough": ("/v1/chat", {"messages": [ASK], "stream": True, "reasoning_depth": "thorough"}),
    "research": ("/v1/chat", {"messages": [ASK], "stream": True, "research_mode": True}),
    "tools": ("/v1/chat", {"messages": [ASK], "stream": True, "tool_research": True}),
    "image": ("/v1/chat", {"messages": [{"role": "user", "content": _parts("What is this?", _url(_png()))}],
                           "stream": True}),
    "state-of-play": ("/v1/chat", {"messages": [*HISTORY, ASK], "stream": True, "state_of_play": True}),
}


def ask(client, mode: str, **extra):
    path, body = REQUESTS[mode]
    return client.post(path, json={**body, **extra}, headers=_TOOL_HEADERS if mode == "tools" else {})


class Refusing:
    """The first model's Settings with every model setting taken away: reading one fails the test."""

    def __init__(self, real: Settings) -> None:
        self.real, self.read = real, []

    def __getattr__(self, name: str):
        if name.upper() in KEYS:
            self.read.append(name)
            raise AssertionError(name)
        return getattr(self.real, name)


def test_the_table_of_this_suite_sets_every_model_key():
    assert set(model(0)) == set(KEYS)


@pytest.mark.parametrize("served, name", [((0, 1), 1), ((1, 0, 2), 0), ((4, 3, 2, 1, 0), 2)])
def test_a_model_is_sent_exactly_what_it_is_sent_when_it_is_the_only_one(
    monkeypatch, gateway, caplog, servable_representation_gate, served, name
):
    """Two, three and the most models, one from the middle, in any order: every request form, with
    the first model's settings, client and token counter out of reach."""
    monkeypatch.setattr(app_mod.log, "handlers", [caplog.handler])
    alone, shared = {}, {}
    with agent(monkeypatch, gateway, name) as client:
        for mode in REQUESTS:
            gateway.calls.clear()
            res = ask(client, mode)
            alone[mode] = (res.status_code, gateway.bodies(f"gateway-{name}"))
        digest = app_mod.settings_digest
    with agent(monkeypatch, gateway, *served) as client:
        refusing = Refusing(app_mod.settings)
        monkeypatch.setattr(app_mod, "settings", refusing)
        monkeypatch.setattr(app_mod, "llm", None)
        monkeypatch.setattr(app_mod, "tokenizer", None)
        for mode in REQUESTS:
            gateway.calls.clear()
            caplog.clear()
            res = ask(client, mode, model_id=f"m{name}")
            shared[mode] = (res.status_code, gateway.bodies(f"gateway-{name}"))
            assert len(gateway.calls) == len(shared[mode][1])  # nothing asked of another model
            if res.status_code == 200 and mode != "state-of-play":
                lines = [json.loads(r.getMessage()) for r in caplog.records if '"settings_digest"' in r.getMessage()]
                assert {(line["model_id"], line["settings_digest"]) for line in lines} == {(f"m{name}", digest)}
        monkeypatch.setattr(app_mod, "settings", refusing.real)
    assert refusing.read == []
    assert shared == alone
    images_off = name % 2 == 0
    assert {mode for mode, (status, _) in shared.items() if status != 200} == ({"image"} if images_off else set())


def test_requests_at_the_same_time_keep_their_models_apart(monkeypatch, gateway, servable_representation_gate):
    with agent(monkeypatch, gateway, 0, 1, 2, 3, 4) as client, ThreadPoolExecutor(20) as pool:
        def one(n: int):
            index = n % 5
            # The first model is also asked for without its id.
            named = {} if n == 0 else {"model_id": f"m{index}"}
            return index, ask(client, ("chat", "answer")[n % 2], **named)

        for index, res in pool.map(one, range(40)):
            assert res.status_code == 200
            body = res.json()
            text = body["answer"] if "answer" in body else body["choices"][0]["message"]["content"]
            assert text.startswith(f"Written by gateway-{index}.")
    for index in range(5):
        for body in gateway.bodies(f"gateway-{index}"):
            assert body["top_k"] == 10 + index


def test_an_id_that_is_not_served_is_one_fixed_refusal_before_any_work(
    monkeypatch, gateway, caplog, servable_representation_gate
):
    """Also with one model or no models file: a client is never answered by another model."""
    for served in ((0, 1), (0,)):
        with agent(monkeypatch, gateway, *served) as client:
            gateway.calls.clear()
            for mode in ("answer", "chat"):
                for name in ("removed-model", "gateway-0", ""):
                    res = ask(client, mode, model_id=name)
                    assert (res.status_code, res.json()) == (
                        422, {"code": "model_not_served", "message": "the model is not served by this deployment"})
            assert gateway.calls == [] and "removed-model" not in caplog.text


def test_a_key_a_model_leaves_out_has_its_default_and_not_the_first_models_value():
    document = {"keys": KEYS, "models": [{"id": "plain", "label": "Plain", "settings": {
        "LLM_MODEL_REASONING": "p", "LLM_MAX_MODEL_LEN": "262144"}}]}
    base = Settings(_env_file=None, llm_model_id="m1", llm_models=json.dumps(document), request_deadline_s=77,
                    **{key.lower(): value for key, value in model(1).items()})
    label, found = other_model_settings(base)["plain"]
    alone = Settings(_env_file=None, llm_model_id="plain", request_deadline_s=77, llm_model_reasoning="p",
                     llm_max_model_len=262144)
    assert (label, found) == ("Plain", alone)
    assert answer_settings_digest(found) != answer_settings_digest(base)


@pytest.mark.parametrize("change", [
    lambda d: d["models"][0].update(id="m0"),                                   # the first model's id again
    lambda d: d["models"].append(d["models"][0]),                               # one id twice
    lambda d: d["models"][0]["settings"].update(QDRANT_URL="http://elsewhere"),  # a key no model may set
    lambda d: d["models"][0].update(id="../m1"),
    lambda d: d["models"][0].pop("settings"),
])
def test_a_list_the_deployment_does_not_render_stops_the_start(change):
    env = catalogue_env(0, 1)
    document = json.loads(env["LLM_MODELS"])
    change(document)
    with pytest.raises(RuntimeError, match="^LLM_MODELS is not the list the deployment renders$"):
        other_model_settings(Settings(_env_file=None, llm_model_id="m0", llm_models=json.dumps(document)))


def test_a_full_model_queues_its_own_requests_and_holds_no_slot_of_another(
    monkeypatch, gateway, servable_representation_gate
):
    """max_concurrent inside the total: with model 1 at its limit of one, its second request waits
    without a place in the total of two, so model 0 is answered; then both are."""
    env = catalogue_env(0, 1)
    document = json.loads(env["LLM_MODELS"])
    document["models"][0]["settings"]["LLM_MAX_CONCURRENT"] = "1"
    limits = {"REQUEST_MAX_CONCURRENT": "2", "REQUEST_QUEUE_MAX": "4", "REQUEST_QUEUE_WAIT_S": "20"}
    gateway.held = {"gateway-1"}
    gateway.gate.clear()
    with (agent(monkeypatch, gateway, 0, 1, LLM_MODELS=json.dumps(document), **limits) as client,
          ThreadPoolExecutor(4) as pool):
        slots = app_mod.other_models["m1"].admission
        waiting = [pool.submit(ask, client, "answer", model_id="m1") for _ in range(2)]
        deadline = time.monotonic() + 10
        while (slots.active, slots.queued) != (1, 1) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (slots.active, slots.queued, app_mod.admission.active) == (1, 1, 1)
        assert ask(client, "answer").json()["answer"].startswith("Written by gateway-0.")
        gateway.gate.set()
        assert [job.result(20).status_code for job in waiting] == [200, 200]
        assert (slots.active, app_mod.admission.active) == (0, 0)


def test_the_credential_belongs_to_the_call_and_one_callers_refusal_stays_theirs(
    monkeypatch, gateway, servable_representation_gate
):
    """The seam for callers' own keys: `model_credential` decides, every call and count of the
    request carries it, and a refused key does not stop the next caller's prompt counts."""
    from rosetta.ports import ModelCredential

    with agent(monkeypatch, gateway, 1, 3) as client:
        gateway.calls.clear()
        assert ask(client, "chat").status_code == 200
        assert {call["key"] for call in gateway.calls} == {"agent-key"}
        with monkeypatch.context() as patch:
            patch.setattr(app_mod, "model_credential", lambda _request: ModelCredential("one-caller", callers=True))
            gateway.refuse = {"one-caller": 403}
            gateway.calls.clear()
            assert ask(client, "chat").status_code == 200
            assert {call["key"] for call in gateway.calls} == {"one-caller"}
        gateway.calls.clear()
        assert ask(client, "chat").status_code == 200
        counts = [call["key"] for call in gateway.calls if call["body"].get("max_tokens") == 1]
        assert counts and set(counts) == {"agent-key"}
    assert "one-caller" not in repr(ModelCredential("one-caller"))


def test_the_endpoints_list_marks_each_model_and_changes_no_answer(monkeypatch, gateway, servable_representation_gate):
    gateway.cards = [{"id": "gateway-0", "max_model_len": 40000}, {"id": "gateway-1", "max_model_len": 1000}]

    def states(client) -> dict:
        deadline = time.monotonic() + 10
        while "unknown" in (found := client.get("/healthz").json()["models"]).values() and time.monotonic() < deadline:
            time.sleep(0.01)
        return found

    qdrant = {"QDRANT_URL": gateway.url.removesuffix("/v1")}
    with agent(monkeypatch, gateway, 0, 1, 2, **qdrant) as client:
        assert states(client) == {"m0": "available", "m1": "smaller_window", "m2": "not_listed"}
        assert all(ask(client, "answer", model_id=name).status_code == 200 for name in ("m1", "m2"))
    with agent(monkeypatch, gateway, 0, **qdrant) as client:  # one model: nothing is asked, the body is as before
        assert client.get("/healthz").json()["qdrant"] is True and "models" not in client.get("/healthz").json()
        assert app_mod.model_discovery is None


@pytest.mark.parametrize("cards", [
    [{"max_model_len": 262144}], [{"max_model_len": 262143}], [{"max_model_len": 262144}, {"max_model_len": 2048}],
    [{"max_input_tokens": 131072, "max_output_tokens": 8192}], [{"max_model_len": True}], [{}], [],
])
def test_the_agent_reads_a_model_list_as_the_check_before_a_deployment_does(cards):
    document = {"data": [{"id": "x", **card} for card in cards]}
    before = served_window.judge(document, "x", 262144).split()[0]
    now = listed_state(document, "x", 262144)
    assert (now == "smaller_window") == (before == "smaller")
    assert (now == "not_listed") == (not cards)


def with_key(client: TestClient, key: str) -> TestClient:
    """This running agent asked with a caller's key, as its TLS listener passes a request on."""
    found = TestClient(_TlsMark(app_mod.app), headers={"x-model-key": key})
    found.portal = client.portal  # one event loop for the gateway's pooled TLS connections
    return found


def test_with_callers_keys_on_every_model_call_of_every_kind_of_turn_carries_the_callers(
    monkeypatch, tls_gateway, servable_representation_gate
):
    """docs/agent.md#caller-model-keys: the first model and another one, TLS on both sides of the
    agent. The agent's own key makes the start-up counts and nothing else: a call that lost its
    caller's key goes out without one."""
    key, gateway = "sk-one-callers-own-key", tls_gateway
    with agent(monkeypatch, gateway, 1, 3, CALLER_MODEL_KEYS_ENABLED="true") as plain:
        assert {call["key"] for call in gateway.calls} <= {"agent-key"}
        client = with_key(plain, key)
        for mode in REQUESTS:
            for name, served in (("m1", "gateway-1"), ("m3", "gateway-3")):
                gateway.calls.clear()
                assert ask(client, mode, model_id=name).status_code == 200, mode
                assert {(call["key"], call["body"]["model"]) for call in gateway.calls} == {(key, served)}, mode
        for client in (app_mod.llm, app_mod.other_models["m3"].llm):
            gateway.calls.clear()
            client.chat([ChatMessage(role="user", content="x")])
            assert [call["key"] for call in gateway.calls] == [""]


@pytest.mark.parametrize("status, kind, ends", [
    (400, "expired_key", True), (400, "budget_exceeded", True), (429, "rate_limit_error", False)])
def test_a_refused_key_ends_its_turn_at_the_first_refusal_and_a_rate_limit_does_not(
    monkeypatch, tls_gateway, servable_representation_gate, status, kind, ends
):
    """Every kind of turn, with the 400 older LiteLLM releases give an expired key and a used-up
    budget: no count and no answer is asked for after it."""
    with agent(monkeypatch, tls_gateway, 1, CALLER_MODEL_KEYS_ENABLED="true") as plain:
        client = with_key(plain, "sk-one-callers-own-key")
        tls_gateway.refusal = (status, kind)
        for mode in REQUESTS if ends else ("research", "tools"):
            tls_gateway.calls.clear()
            ask(client, mode)
            refused = [n for n, call in enumerate(tls_gateway.calls, 1) if call["body"].get("max_tokens") != 1]
            assert (refused == [len(tls_gateway.calls)]) is ends, mode


@pytest.mark.parametrize("on", [True, False], ids=["callers-keys", "switch-off"])
def test_a_cookie_set_on_one_callers_call_is_sent_on_no_later_call(
    monkeypatch, tls_gateway, servable_representation_gate, on
):
    """Counts, streams, the second request after an empty stream and whole answers of two models, on
    both of a model's clients. Off, the site's one caller keeps a load balancer's cookie as before."""
    keys = ("sk-first-callers-own-key", "sk-second-callers-own-key")
    with agent(monkeypatch, tls_gateway, 1, 3, CALLER_MODEL_KEYS_ENABLED=str(on).lower()) as plain:
        tls_gateway.cookies = dict.fromkeys((keys[0], "agent-key"), "seat=one")
        for name, llm in (("m1", app_mod.llm), ("m3", app_mod.other_models["m3"].llm)):
            tls_gateway.calls.clear()
            for key in keys:
                client = with_key(plain, key)
                for mode, tls_gateway.empty_streams in (("chat-stream", True), ("answer", False)):
                    assert ask(client, mode, model_id=name).status_code == 200
            for key in keys:
                llm.chat([ChatMessage(role="user", content="x")], credential=ModelCredential(key if on else "agent-key"))
            assert {call["key"] for call in tls_gateway.calls} == ({*keys} if on else {"agent-key"})
            assert not on or {call["cookie"] for call in tls_gateway.calls} == {None}
            last = {(call["body"].get("max_tokens") == 1, bool(call["body"].get("stream"))): call["cookie"]
                    for call in tls_gateway.calls}
            assert last == dict.fromkeys([(True, False), (False, True), (False, False)], None if on else "seat=one")
