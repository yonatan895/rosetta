"""Several reasoning models served by one agent process (docs/agent.md#served-models).

The real app lifespan and clients against a local HTTP gateway that keeps every request, so what
one model is sent can be compared with what it is sent when it is the only model."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from scripts.airgap import operator_keys, served_window

from rosetta.agent import answer_research, answer_tools
from rosetta.agent import app as app_mod
from rosetta.agent.answer import SYSTEM_PROMPT_CODING_EXTENSION
from rosetta.agent.served_models import listed_state, other_model_settings
from rosetta.answer_settings import answer_settings_digest
from rosetta.config import Settings
from tests.helpers_agent_local import agent_client, agent_hit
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
        # The two depths the other way round, so that neither is the list's end; the site lists one tool.
        "LLM_REASONING_EFFORT_QUICK": efforts[1], "LLM_REASONING_EFFORT_THOROUGH": efforts[0],
        "LLM_TOOLS": "manuals_search" if index < 3 else "none",
        "LLM_MODES": ("research", "research,coding", "research", "coding", "none")[index],
        "LLM_TEMPERATURE": ("0", "0.35", "0.7", "1.5", "2")[index],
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
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.gate = threading.Event()
        self.gate.set()
        self.held: set[str] = set()
        self.cards: list[dict] | None = []
        self.refuse: dict[str, int] = {}  # bearer key -> the status its counts get
        self.cut_at: set[str] = set()  # efforts whose answers end at the length limit with no text
        self.count_gates: dict[str, threading.Event] = {}  # model -> until when its counts wait
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args) -> None:
                return None

            def reply(self, status: int, body: bytes, kind: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("content-type", kind)
                self.send_header("content-length", str(len(body)))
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
                gateway.calls.append({"path": self.path, "key": key, "body": body})
                if body.get("max_tokens") == 1:
                    if body["model"] in gateway.count_gates:
                        gateway.count_gates[body["model"]].wait(10)
                    status = gateway.refuse.get(key, 200)
                    self.reply(status, json.dumps({"usage": {"prompt_tokens": 50}}).encode())
                    return
                if body["model"] in gateway.held:
                    gateway.gate.wait(10)
                opening = str(body["messages"][0]["content"])
                planning = (answer_tools.is_planning_prompt(opening)
                            or opening == answer_research.PLAN_SYSTEM_PROMPT)
                text = '{"done": true}' if planning else (
                    f"Written by {body['model']}.\n\nCitations:\n- {agent_hit().cite}\n")
                frames = [{"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]},
                          {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]
                if effort_of(body) in gateway.cut_at and not planning:
                    frames = [{"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}]
                self.reply(200, ("".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
                                 + "data: [DONE]\n\n").encode(), "text/event-stream")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def bodies(self, name: str) -> list[dict]:
        return [call["body"] for call in self.calls if call["body"]["model"] == name]


@pytest.fixture
def gateway():
    found = Gateway()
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
    moment = threading.Timer(0.3, gates["gateway-0"].set)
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
    from types import SimpleNamespace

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


def test_the_shutdown_leaves_a_task_that_does_not_stop():
    async def scenario() -> None:
        ended = asyncio.Event()

        async def goes_on() -> None:
            while not ended.is_set():
                with contextlib.suppress(asyncio.CancelledError):
                    await ended.wait()

        task = asyncio.create_task(goes_on())
        await asyncio.sleep(0)
        await asyncio.wait_for(app_mod._stop_task(task), 5)
        assert not task.done()
        ended.set()
        await task

    asyncio.run(scenario())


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
