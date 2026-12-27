"""Several reasoning models served by one agent process (docs/agent.md#served-models).

The real app lifespan and clients against a local HTTP gateway that keeps every request, so what
one model is sent can be compared with what it is sent when it is the only model."""

from __future__ import annotations

import asyncio
import contextlib
import json
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Self

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from scripts.airgap import operator_keys, served_window
from scripts.openwebui.stream_probe import group_statement

from rosetta.agent import answer_research, answer_tools, chat_compact
from rosetta.agent import app as app_mod
from rosetta.agent.answer import SYSTEM_PROMPT_CODING_EXTENSION, build_messages
from rosetta.agent.excerpt_numbers import NUMBERS_HEADING
from rosetta.agent.serve import _TlsMark
from rosetta.agent.served_models import (
    ANSWER_ROOM_LEAST,
    configured_levels,
    configured_menu,
    listed_state,
    other_model_settings,
)
from rosetta.agent.tokenizer import estimate_tokens
from rosetta.answer_settings import answer_settings_digest
from rosetta.config import Settings
from rosetta.ports import ChatMessage, ModelCredential
from tests import helpers_agent_clock as agent_clock
from tests.helpers_agent_local import agent_client, agent_hit, write_certificate
from tests.test_chat_api import _ENTRY_SECRET, _TOOL_HEADERS
from tests.test_chat_images import _parts, _png, _url
from tests.test_openwebui_docs_pipe import FUNCTION_ID, run_pipe

KEYS = operator_keys.model_keys()
SUMMARY = "restart the region after the change, written"


def model(index: int) -> dict[str, str]:
    """Settings for one model, every model key set and none equal to another index's where the
    key has that many values."""
    efforts = [("low", "medium"), ("medium", "high"), ("high", "xhigh"), ("low", "xhigh"), ("medium", "xhigh")][index]
    return {
        "LLM_MODEL_REASONING": f"gateway-{index}", "LLM_MAX_MODEL_LEN": str(70000 + 1000 * index),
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
        # The two depths the other way round, so that neither is the list's end; the site lists one tool.
        "LLM_REASONING_EFFORT_QUICK": efforts[1], "LLM_REASONING_EFFORT_THOROUGH": efforts[0],
        "LLM_TOOLS": "manuals_search" if index < 3 else "none",
        "LLM_MODES": ("research", "research,coding", "research", "coding", "none")[index],
        "LLM_TEMPERATURE": ("0", "0.35", "0.7", "1.5", "2")[index],
        # Fits the window above with both reserves.
        "LLM_GOAL_WINDOW_TOKENS": str(65536 + index), "LLM_GOAL_COMPACT_AT_TOKENS": str(32768 + index),
        "CHAT_COMPACT_AT_TOKENS": str(32000 + index), "ANSWER_DOCUMENT_FRONT_CHUNKS": str(7 + index),
        "ANSWER_NEAR_TOKENS": str(900 + index),
        "LLM_LARGE_PROMPT_BUDGET_ENABLED": ("false", "true")[index % 2],
        "ANSWER_EXCERPT_NUMBERS_ENABLED": ("true", "false")[index % 2],
        "ANSWER_SELECT_BY_NEED_ENABLED": ("false", "true")[index % 2],
    }


def catalogue_env(*indexes: int) -> dict[str, str]:
    """The agent's environment for these models, as the chart renders it."""
    first, *others = indexes
    env = {**model(first), "LLM_MODEL_ID": f"m{first}", "LLM_MODELS": ""}
    if others:
        env["LLM_MODELS"] = json.dumps({"keys": KEYS, "models": [
            {"id": f"m{index}", "label": f"Model {index}", "settings": model(index)} for index in others]})
    return env


def effort_of(body: dict) -> str | None:
    return body.get("reasoning_effort") or body.get("chat_template_kwargs", {}).get("reasoning_effort")


class Gateway:
    """`certificate`: speak TLS with it, as `https://localhost`."""

    def __init__(self, certificate: Path | None = None) -> None:
        self.calls: list[dict] = []
        self.gate = threading.Event()
        self.gate.set()
        self.held: set[str] = set()
        self.cards: list[dict] | None = []
        self.refuse: dict[str, int] = {}  # bearer key -> the status its counts get
        self.cut_at: set[str] = set()  # efforts whose answers end at the length limit with no text
        self.count_gates: dict[str, threading.Event] = {}  # model -> until when its counts wait
        self.summarising = lambda: None  # called while a chat's summary is being written
        self.count = lambda _body: 50  # the prompt size a count request gets
        self.says = ""  # the end of every answer's text
        self.plans: list[str] = []  # the planning replies before the one that ends the planning
        self.refusal: tuple[int, str] | None = None  # status and error type of every other call
        self.cookies: dict[str, str] = {}  # bearer key -> the cookie set on each answer to it
        self.empty_streams = False  # a stream ends without a word; the client asks again without one
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            wbufsize = -1  # head and body in one write: the second of two waits 40 ms for the client's acknowledgement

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
                if self.path.endswith("/tokenize"):  # a gateway without that route
                    self.reply(404, b"{}")
                    return
                gateway.calls.append({"path": self.path, "key": key, "body": body, "cookie": self.headers.get("cookie")})
                if body.get("max_tokens") == 1:
                    if body["model"] in gateway.count_gates:
                        gateway.count_gates[body["model"]].wait(10)
                    status = gateway.refuse.get(key, 200)
                    self.reply(status, json.dumps({"usage": {"prompt_tokens": gateway.count(body)}}).encode())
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
                summary = opening == chat_compact.SYSTEM_PROMPT
                if summary:
                    gateway.summarising()
                text = (gateway.plans.pop(0) if gateway.plans else '{"done": true}') if planning else f"Goal: {SUMMARY} by {body['model']}." if summary else (
                    f"Written by {body['model']}.{gateway.says}\n\nCitations:\n- {agent_hit().cite}\n")
                if gateway.empty_streams:
                    if body.get("stream"):
                        self.reply(200, b"data: [DONE]\n\n", "text/event-stream")
                    else:
                        self.reply(200, json.dumps({"choices": [{
                            "message": {"content": text}, "finish_reason": "stop"}]}).encode())
                    return
                frames = [{"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]},
                          {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]
                if effort_of(body) in gateway.cut_at and not planning:
                    frames = [{"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}]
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
    "selected": ("/v1/answer", {"query": "How does an operator route console output to another system?"}),
    "chat-selected": ("/v1/chat", {"messages": [
        {"role": "user", "content": "How does an operator route console output to another system?"}], "stream": True}),
    "answer-stream": ("/v1/answer", {"query": "What is IEA500I?", "stream": True}),
    "chat": ("/v1/chat", {"messages": [*HISTORY, ASK]}),
    "chat-stream": ("/v1/chat", {"messages": [*HISTORY, ASK], "stream": True}),
    "thorough": ("/v1/chat", {"messages": [ASK], "stream": True, "reasoning_depth": "thorough"}),
    "quick": ("/v1/chat", {"messages": [ASK], "stream": True, "reasoning_depth": "quick"}),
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
    # That question names no identifier: the selection call, then the answer.
    assert len([body for body in shared["selected"][1] if body.get("max_tokens") != 1]) == 2
    images_off = name % 2 == 0
    assert {mode for mode, (status, _) in shared.items() if status != 200} == ({"image"} if images_off else set())


def test_each_depth_is_asked_at_the_models_own_effort_and_every_auxiliary_call_at_the_lowest(
    monkeypatch, gateway, servable_representation_gate
):
    """Model 2 lists high and xhigh, and maps quick to xhigh and thorough to high."""
    with agent(monkeypatch, gateway, 0, 2) as client:
        for depth, answer in (("quick", "xhigh"), ("thorough", "high")):
            gateway.calls.clear()
            assert ask(client, "research", model_id="m2", reasoning_depth=depth).status_code == 200
            sent = [effort_of(body) for body in gateway.bodies("gateway-2") if body.get("max_tokens") != 1]
            assert sent == ["high", answer]  # the planning call, then the answer
    # Model 1 reads images, lists medium and high, and maps quick to high.
    with agent(monkeypatch, gateway, 0, 1, LLM_LENGTH_RETRY_ENABLED="true") as client:
        for mode, before in (("chat-selected", ["medium"]), ("image", ["medium"])):
            gateway.calls.clear()
            gateway.cut_at = {"high"}
            ask(client, mode, model_id="m1", reasoning_depth="quick")
            sent = [effort_of(body) for body in gateway.bodies("gateway-1") if body.get("max_tokens") != 1]
            # The selection or the image reading, the cut answer, its second attempt.
            assert sent == [*before, "high", "medium"], mode


def test_a_model_answers_only_in_the_modes_it_names(monkeypatch, gateway, servable_representation_gate):
    """The site has research mode on and coding mode by default; m0 names research, m3 coding."""
    coding = {"messages": [{"role": "user", "content": "Write a JCL job that copies a data set with IEBGENER"}],
              "stream": True}
    with agent(monkeypatch, gateway, 0, 3) as client:
        refused = ask(client, "research", model_id="m3")
        assert (refused.status_code, refused.json()["code"], gateway.calls) == (422, "research_mode_disabled", [])
        assert ask(client, "research", model_id="m0").status_code == 200
        for name in ("m0", "m3"):
            assert client.post("/v1/chat", json={**coding, "model_id": name}).status_code == 200
    systems = [str(gateway.bodies(f"gateway-{index}")[-1]["messages"][0]["content"]) for index in (0, 3)]
    assert [SYSTEM_PROMPT_CODING_EXTENSION in text for text in systems] == [False, True]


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


def test_five_waiting_count_checks_hold_up_the_start_as_one_does(
    monkeypatch, gateway, servable_representation_gate
):
    """The first model's check ends after a moment, the others' stay open: the agent listens,
    searches and answers with every model, on estimates; each count is asked for once its own
    model's check has ended."""
    gates = gateway.count_gates = {f"gateway-{index}": threading.Event() for index in range(5)}
    document = json.loads(catalogue_env(0, 1, 2, 3, 4)["LLM_MODELS"])
    for entry in document["models"]:
        entry["settings"]["LLM_TOKEN_COUNT_SOURCE"] = "auto"
    moment = threading.Timer(0.05, gates["gateway-0"].set)
    moment.start()
    try:
        with agent(monkeypatch, gateway, 0, 1, 2, 3, 4, LLM_TOKEN_COUNT_SOURCE="auto",
                   LLM_MODELS=json.dumps(document)) as client:
            waiting = [gates[f"gateway-{index}"] for index in range(1, 5)]
            assert client.get("/livez").status_code == 200
            assert client.post("/v1/search", json={"query": "IEA500I"}).status_code == 200
            assert all(ask(client, "answer", model_id=f"m{index}").status_code == 200 for index in range(5))
            counted = {call["body"]["model"] for call in gateway.calls if call["body"].get("max_tokens") == 1}
            assert "gateway-0" in counted and not counted & {"gateway-2", "gateway-3", "gateway-4"}
            assert not any(item.tokenizer._start.done for item in app_mod.other_models.values())
            for gate in waiting:
                gate.set()
            deadline = time.monotonic() + 10
            while (not all(item.tokenizer._start.done for item in app_mod.other_models.values())
                   and time.monotonic() < deadline):
                time.sleep(0.01)
            gateway.calls.clear()
            assert ask(client, "answer", model_id="m4").status_code == 200
            assert [body for body in gateway.bodies("gateway-4") if body.get("max_tokens") == 1]
    finally:
        moment.cancel()
        for gate in gates.values():
            gate.set()


def test_a_count_check_that_raises_is_logged_and_the_later_models_are_checked(monkeypatch):
    checked, logged = [], []

    def check(_tokenizer, model_settings):
        checked.append(model_settings)
        if model_settings == "one":
            raise RuntimeError("upstream-text-never-logged")

    monkeypatch.setattr(app_mod, "check_count_source", check)
    monkeypatch.setattr(app_mod.log, "warning", logged.append)
    asyncio.run(app_mod._check_count_sources(
        [SimpleNamespace(id=f"m{n}", tokenizer=None, settings=name) for n, name in ((1, "one"), (2, "two"))]))
    assert checked == ["one", "two"]
    lines = [json.loads(line) for line in logged]
    assert [(line["action"], line["model_id"], line["error"]) for line in lines] == [
        ("token_count_check", "m1", "RuntimeError")]


def test_the_shutdown_leaves_a_task_that_does_not_stop(monkeypatch):
    """Within five seconds: the waits it asks for are added up, not waited out."""
    real, waits = anyio.move_on_after, []
    monkeypatch.setattr(app_mod, "anyio", SimpleNamespace(
        move_on_after=lambda seconds, **options: (waits.append(seconds), real(0.01, **options))[1]))

    async def scenario() -> None:
        ended = asyncio.Event()

        async def goes_on() -> None:
            while not ended.is_set():
                with contextlib.suppress(asyncio.CancelledError):
                    await ended.wait()

        task = asyncio.create_task(goes_on())
        await asyncio.sleep(0)
        try:
            await asyncio.wait_for(app_mod._stop_task(task), 5)
            assert not task.done() and 0 < sum(waits) < 5
        finally:
            ended.set()
            await task

    agent_clock.run(scenario())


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


def test_levels_the_deployment_does_not_render_stop_the_start():
    base = Settings(_env_file=None, llm_model_id="m0", llm_levels='{"low": {"model": "m9"}}')
    with pytest.raises(RuntimeError, match="^LLM_LEVELS is not the block the deployment renders$"):
        configured_levels(base, ["m1"])
    for menu in ('[{"id": "m9", "levels": {"medium": {}}}]', '[{"id": "m1", "levels": {"low": {}}}]', '{"m1": {}}'):
        with pytest.raises(RuntimeError, match="^LLM_MENU is not the list the deployment renders$"):
            configured_menu(Settings(_env_file=None, llm_model_id="m0", llm_menu=menu), ["m1"])


def test_with_a_menu_a_request_names_a_model_and_one_of_its_levels(monkeypatch, gateway, servable_representation_gate):
    """Model 2 lists high and xhigh, and maps quick to xhigh and thorough to high. Without a menu a level goes with
    no model, as before."""
    menu = json.dumps([{"id": "m2", "levels": {"low": {"effort": "quick", "plan_steps": 6}, "medium": {"effort": "standard"}}},
                       {"id": "m0", "levels": {"medium": {"effort": "thorough"}}}])
    refused = {"model": {"code": "model_not_served", "message": "the model is not served by this deployment"},
               "level": {"code": "unsupported_reasoning_effort", "message": "the reasoning effort is not offered by this deployment"}}
    with agent(monkeypatch, gateway, 0, 1, 2, LLM_MENU=menu) as client:
        for name, level, efforts in (("m2", "low", {"xhigh"}), ("m0", "medium", {"low"})):
            gateway.calls.clear()
            assert ask(client, "chat-stream", model_id=name, level=level).status_code == 200
            assert {call["body"]["model"] for call in gateway.calls} == {f"gateway-{name[1]}"}
            assert {effort_of(body) for body in gateway.bodies(f"gateway-{name[1]}")} == efforts
        gateway.calls.clear()
        assert ask(client, "chat-stream", level="low").status_code == 200  # an old chat: the first model, by `levels`
        assert {call["body"]["model"] for call in gateway.calls} == {"gateway-0"}
        gateway.calls.clear()
        for name, level, why in (("m1", "low", "model"), ("gone", "low", "model"), ("m2", "high", "level")):
            res = ask(client, "chat-stream", model_id=name, level=level)
            assert (res.status_code, res.json()) == (422, refused[why])
        assert ask(client, "chat-stream", model_id="m2", level="low", reasoning_depth="quick").status_code == 422
        assert gateway.calls == []
    with agent(monkeypatch, gateway, 0, 2, LLM_MENU="") as client:
        assert ask(client, "chat-stream", model_id="m2", level="low").json()["code"] == "invalid_request"


def test_a_later_model_whose_window_its_reserves_fill_stops_the_start(monkeypatch, gateway):
    document = json.loads(catalogue_env(0, 1)["LLM_MODELS"])
    document["models"][0]["settings"].update(LLM_MAX_MODEL_LEN="2048", CHAT_COMPACT_AT_TOKENS="0", LLM_GOAL_WINDOW_TOKENS="0", LLM_GOAL_COMPACT_AT_TOKENS="0")
    with (pytest.raises(RuntimeError, match="^model m1: LLM_MAX_MODEL_LEN is 2048, and the reserves leave no room"),
          agent(monkeypatch, gateway, 0, 1, LLM_MODELS=json.dumps(document))):
        pass


def test_the_shortest_prompt_takes_more_than_the_least_room_a_window_must_leave():
    """So no window that answers is refused: a question of one letter with one excerpt of one letter
    (without any the model is not called), at six characters a token, where English text has four to five."""
    sent = build_messages("a", [agent_hit("x", heading="A", cite="A")]).messages
    assert sum(len(message.content) for message in sent) / 6 >= ANSWER_ROOM_LEAST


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
            patch.setattr(app_mod, "model_credential", lambda *_: ModelCredential("one-caller", callers=True))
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
    gateway.cards = [{"id": "gateway-0", "max_model_len": 70000}, {"id": "gateway-1", "max_model_len": 1000}]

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


# --- Auto-compact with several models (docs/agent.md#chat-auto-compact) ---------------------------

LEFT_OUT = "Earlier messages in this chat were not sent"


class Switching:
    """One chat kept as Open WebUI keeps it, each question asked of a model by name: `large` (the
    first) summarises at 100,000 tokens, `small` at 32,000. `through` is the docs Pipe, with the
    thresholds the chart gives it and the models behind levels or in a menu, or a client that sends the whole chat every time."""

    def __init__(self, monkeypatch, gateway: Gateway, through: str, *, numbers: str = "", **env: str) -> None:
        def settings(name: str, window: int, at: int) -> dict[str, str]:
            return {"LLM_MODEL_REASONING": f"gateway-{name}", "LLM_MAX_MODEL_LEN": str(window),
                    "CHAT_COMPACT_AT_TOKENS": str(at), "LLM_TOKEN_COUNT_SOURCE": "completion_usage",
                    "ANSWER_EXCERPT_NUMBERS_ENABLED": "true" if name == numbers else "false"}

        gateway.count = lambda body: sum(estimate_tokens(str(m["content"])) for m in body["messages"])

        self.gateway, self.through, self.messages = gateway, through, []
        self.agent = agent_client(
            monkeypatch, search=lambda *_a, **_k: ([agent_hit()], "nl", {}), tokenizer=None,
            env={**SITE, "ANSWER_SELECT_ENABLED": "false", "LLM_BASE_URL": gateway.url, "LLM_MODEL_ID": "large",
                 **settings("large", 150_000, 100_000), "LLM_MODELS": json.dumps({"keys": KEYS, "models": [
                     {"id": "small", "label": "Small", "settings": settings("small", 48_000, 32_000)
                      | {"LLM_MAX_CONCURRENT": "1"}}]}),
                 "LLM_LEVELS": json.dumps({"low": {"model": "small"}}), **env})
        monkeypatch.setenv("RAG_CHAT_COMPACT_AT_TOKENS", "100000")
        monkeypatch.setenv("RAG_LEVELS", json.dumps({"low": {"compact_at": 32_000}}))
        self.entries = {"large": "standard", "small": "quick"}  # the low level, which names the small model
        if through == "menu":
            menu = json.dumps([{"id": name, "name": name, "images": False, "compact_at": at, "levels": {
                "medium": {"effort": "standard", "sent": ["medium"]}}} for name, at in (("small", 32_000), ("large", 100_000))])
            monkeypatch.setenv("LLM_MENU", menu)
            monkeypatch.setenv("RAG_MENU", menu)
            self.entries = {"large": "model.large", "small": "model.small"}

    def grow(self, topic: str, exchanges: int, words: int = 3_000) -> None:
        """Exchanges of two messages, each a token a word."""
        for n in range(exchanges):
            self.messages += [{"role": role, "content": f"{topic}-{n}-{role} " + "the job ran " * (words // 3)}
                              for role in ("user", "assistant")]

    def ask(self, name: str) -> tuple[str, str, list[str]]:
        """What the model's answer call was sent, what the reader is told, and the summary calls."""
        self.gateway.calls.clear()
        self.messages.append({"role": "user", "content": "And what is IEA500I?"})
        if self.through != "client":
            forward = httpx.MockTransport(lambda request: httpx.Response(200, content=self.client.post(
                request.url.path, content=request.content, headers={"content-type": "application/json"}).content))
            content, events = run_pipe(None, transport=forward, messages=self.messages,
                                       body_extra={"model": f"{FUNCTION_ID}.{self.entries[name]}"})
            told = " ".join(str(e["data"].get("description")) for e in events if e["type"] == "status")
        else:
            res = self.client.post("/v1/chat", json={"messages": self.messages, "model_id": name})
            assert res.status_code == 200, res.text
            content = res.json()["choices"][0]["message"]["content"]
            told = LEFT_OUT if res.json().get("turns_omitted") else ""
        assert content.startswith(f"Written by gateway-{name}."), content
        self.messages.append({"role": "assistant", "content": content})
        assert {call["body"]["model"] for call in self.gateway.calls} == {f"gateway-{name}"}
        texts = ["\n".join(str(m["content"]) for m in body["messages"])
                 for body in self.gateway.bodies(f"gateway-{name}") if body.get("max_tokens") != 1]
        return texts[0], told, texts[1:]

    def __enter__(self) -> Self:
        self.client = self.agent.__enter__()
        return self

    def __exit__(self, *failure) -> None:
        self.agent.__exit__(*failure)


@pytest.mark.parametrize("through", ["pipe", "client", "menu"])
def test_a_chat_changes_between_models_of_different_windows_in_both_directions(
    monkeypatch, gateway, servable_representation_gate, through
):
    """A chat that is far too long for the small model, in tokens and in characters: that model
    answers from the newest messages and says so, and all the others are in its summary calls. The
    large model gets every message back, and no summary; the small one goes on from its own."""
    with Switching(monkeypatch, gateway, through) as chat:
        chat.grow("early", 14)
        assert sum(len(m["content"]) for m in chat.messages) > 8 * 32_000
        sent, told, summaries = chat.ask("large")
        assert "early-0-user" in sent and LEFT_OUT not in told and summaries == []

        sent, told, summaries = chat.ask("small")
        assert "early-0-user" not in sent and "early-13-user" in sent and LEFT_OUT in told
        assert "early-0-user" in summaries[0] and len(summaries) > 1
        assert all(any(f"early-{n}-user" in text for text in (*summaries, sent)) for n in range(14))

        sent, told, summaries = chat.ask("small")
        assert f"{SUMMARY} by gateway-small" in sent and LEFT_OUT not in told and summaries == []

        sent, told, summaries = chat.ask("large")
        assert all(f"early-{n}-{role}" in sent for n in range(14) for role in ("user", "assistant"))
        assert SUMMARY not in sent and "covers=" not in sent and LEFT_OUT not in told and summaries == []

        sent, _, summaries = chat.ask("small")
        assert f"{SUMMARY} by gateway-small" in sent and "early-0-user" not in sent and summaries == []


@pytest.mark.parametrize("through", ["pipe", "client"])
def test_a_larger_model_uses_a_smaller_ones_summary_only_when_the_chat_is_too_long_for_it(
    monkeypatch, gateway, servable_representation_gate, through
):
    """The chat outgrows the large model too. It goes on from the small model's summary, then from
    its own once it has written one, whatever the small model has summarised since."""
    with Switching(monkeypatch, gateway, through) as chat:
        chat.grow("early", 6)
        assert chat.ask("small")[2]
        chat.grow("later", 11)
        sent, told, summaries = chat.ask("large")
        assert f"{SUMMARY} by gateway-small" in sent and "early-0-user" not in sent
        assert "later-0-user" in sent and LEFT_OUT not in told and summaries == []

        chat.grow("last", 6)
        assert chat.ask("large")[2]
        chat.grow("since", 5)
        assert chat.ask("small")[2]
        sent, _, summaries = chat.ask("large")
        assert f"{SUMMARY} by gateway-large" in sent and f"{SUMMARY} by gateway-small" not in sent
        assert "since-0-user" in sent and summaries == []


def test_a_summary_is_written_by_the_model_that_answered_in_its_slot_and_with_its_credential(
    monkeypatch, gateway, servable_representation_gate
):
    seen = []
    monkeypatch.setattr(app_mod, "model_credential", lambda model, _: ModelCredential(
        f"key-of-{app_mod._settings_of(model).llm_model_id}"))
    gateway.summarising = lambda: seen.append(
        (app_mod.other_models["small"].admission.active, app_mod.model_admission.active))
    with Switching(monkeypatch, gateway, "client") as chat:
        chat.grow("early", 8)
        assert chat.ask("small")[2]
        assert set(seen) == {(1, 0)} and {call["key"] for call in gateway.calls} == {"key-of-small"}
        assert app_mod.other_models["small"].admission.active == 0


@pytest.mark.parametrize("through", ["pipe", "client"])
@pytest.mark.parametrize("first", ["large", "small"])
def test_each_model_gets_the_earlier_answers_in_its_own_form_of_the_excerpt_numbers(
    monkeypatch, gateway, servable_representation_gate, through, first
):
    """The option is on for `large` alone. Its answers show [#1], words for a number of no excerpt,
    and a list; those of `small` a plain [#1]. The next prompt of `small` holds what the models wrote,
    and that of `large` no number of an earlier request, whichever model wrote it."""
    gateway.says = " Restart the region [1]. See the log [40]."
    second = {"large": "small", "small": "large"}[first]
    shown = {"large": " Restart the region [#1]. See the log [40: not a supplied excerpt].",
             "small": " Restart the region [#1]. See the log [40]."}
    with Switching(monkeypatch, gateway, through, numbers="large") as chat:
        for name in (first, second, first, second):
            chat.ask(name)
            content = chat.messages[-1]["content"]
            assert content.startswith(f"Written by gateway-{name}.{shown[name]}")
            assert (NUMBERS_HEADING in content) is (name == "large")
            (*_, body) = gateway.bodies(f"gateway-{name}")
            earlier = [m["content"] for m in body["messages"][1:-1] if m["role"] == "assistant"]
            assert len(earlier) == (len(chat.messages) - 2) // 2
            left = gateway.says if name == "small" else " Restart the region. See the log."
            for text in earlier:
                assert text.split("\n")[0].partition(".")[2] == left
                assert "[#" not in text and NUMBERS_HEADING not in text and "not a supplied excerpt" not in text


def with_key(client: TestClient, key: str | None = None) -> TestClient:
    """This running agent asked with a caller's key, or none, as its TLS listener passes a request on."""
    found = TestClient(_TlsMark(app_mod.app), headers={"x-model-key": key} if key else {})
    found.portal = client.portal  # one event loop for the gateway's pooled TLS connections
    return found


def test_with_callers_keys_on_every_model_call_of_every_kind_of_turn_carries_the_callers(
    monkeypatch, tls_gateway, servable_representation_gate
):
    """docs/agent.md#caller-model-keys: the first model and another one, which reads no images, TLS on
    both sides of the agent. The agent's own key makes the start-up counts and nothing else: a call
    that lost its caller's key goes out without one."""
    key, gateway = "sk-one-callers-own-key", tls_gateway
    with agent(monkeypatch, gateway, 1, 2, CALLER_MODEL_KEYS_ENABLED="true") as plain:
        assert {call["key"] for call in gateway.calls} <= {"agent-key"}
        client = with_key(plain, key)
        for mode in REQUESTS:
            for name, served in (("m1", "gateway-1"), ("m2", "gateway-2"))[:1 if mode == "image" else 2]:
                gateway.calls.clear()
                assert ask(client, mode, model_id=name).status_code == 200, mode
                assert {(call["key"], call["body"]["model"]) for call in gateway.calls} == {(key, served)}, mode
        for client in (app_mod.llm, app_mod.other_models["m2"].llm):
            gateway.calls.clear()
            client.chat([ChatMessage(role="user", content="x")])
            assert [call["key"] for call in gateway.calls] == [""]


@pytest.mark.parametrize("own", ["sk-one-callers-own-key", None], ids=["personal", "department"])
def test_a_turn_with_a_permitted_tool_and_a_due_summary_makes_every_call_with_the_callers_key(
    monkeypatch, tls_gateway, servable_representation_gate, tmp_path, caplog, own
):
    """A further model plans, has a data set read, answers and summarises the chat, for a member of
    the group that may read z/OS and has a department key: the user's own key, else that one."""
    monkeypatch.setattr(app_mod.log, "handlers", [caplog.handler])
    (tmp_path / "storage").write_text("sk-the-departments-key\n")
    statement_key, group, reads = "statement-key_" + "x" * 30, "CORP\\Storage Team", []
    with Switching(
        monkeypatch, tls_gateway, "client", CALLER_MODEL_KEYS_ENABLED="true", DEPARTMENT_KEYS_PATH=str(tmp_path),
        DEPARTMENT_KEY_GROUPS=f"{group}=storage", GROUP_STATEMENT_KEY=statement_key, ZOS_TOOL_GROUPS=group,
        ZOWE_MCP_ENABLED="true", ZOWE_MCP_BASE_URL="http://127.0.0.1:9", ZOWE_MCP_AUTH_TOKEN="bridge-token",
        ZOWE_MCP_PIPE_SECRET="read-secret_" + "y" * 32, TOOL_RESEARCH_TOOLS="dataset_read",
    ) as chat:
        monkeypatch.setattr(app_mod, "tool_catalogue", ("dataset_read",))  # what the bridge lists at the start
        monkeypatch.setattr(app_mod.zowe_mcp, "call_tool", lambda name, arguments, **_options: (
            reads.append(name), {"content": [{"type": "text", "text": "MAXUSER=500\n"}], "isError": False})[1])
        chat.grow("early", 8)
        tls_gateway.calls.clear()
        tls_gateway.plans = ['{"tool": "dataset_read", "args": {"dataset": "SYS1.PARMLIB(IEASYS00)"}}']
        body = json.dumps({"messages": [*chat.messages, {
            "role": "user", "content": "What does MAXUSER in SYS1.PARMLIB(IEASYS00) mean?"}],
            "model_id": "small", "stream": True, "tool_research": True}).encode()
        stated = group_statement(statement_key, [group], "/v1/chat", _TOOL_HEADERS["X-Zos-Audit-Tag"], body)
        client = with_key(chat.client, own) if own else with_key(chat.client)
        res = client.post("/v1/chat", content=body, headers={
            **_TOOL_HEADERS, "content-type": "application/json", "x-rosetta-groups": stated})
    assert "Written by gateway-small." in res.text and f"{SUMMARY} by gateway-small" in res.text
    assert reads == ["dataset_read"] and tls_gateway.plans == []
    openings = [str(call["body"]["messages"][0]["content"]) for call in tls_gateway.calls]
    assert any(map(answer_tools.is_planning_prompt, openings)) and chat_compact.SYSTEM_PROMPT in openings
    assert {(call["key"], call["body"]["model"]) for call in tls_gateway.calls} == {
        (own or "sk-the-departments-key", "gateway-small")}
    classes = {json.loads(r.getMessage()).get("model_key") for r in caplog.records if '"model_key"' in r.getMessage()}
    assert classes == {"personal" if own else "department"}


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
