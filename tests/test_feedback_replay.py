"""The learning loop of a rated answer (ADR-0005, replay of rated answers): an answer is recorded with
what it was made from, leaves the store by an export, and is asked again on the running build."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from rosetta.agent import app as app_mod
from rosetta.agent.answer_core import AnswerCoreInput
from rosetta.agent.replay_part import replay_part
from rosetta.agent.tokenizer import FallbackTokenizer
from rosetta.feedback import exchange, replay
from rosetta.feedback.screen import screened_record
from rosetta.feedback.store import AnswerRecord, FeedbackStore, Rating, ReplayPart
from rosetta.ports import ChatMessage, ChatResult, TokenUsage
from rosetta.retrieve.query import hit_from_payload
from tests.helpers_agent_local import agent_client

ORDINARY = {"X-Rosetta-Chat": "ordinary"}
EARLIER = [{"role": "user", "content": "EARLIER-QUESTION about IOS"},
           {"role": "assistant", "content": "EARLIER-ANSWER about IOS"}]
QUESTION = "FOLLOW-UP what does IEA500I mean?"
COMMENT = "WRONG-COMMENT: SA22-0000-01 is the right one."


def _payload(doc_id, text):
    return {"doc_id": doc_id, "title": "Synthetic Reference", "heading_path": ["Chapter 2", "IEA500I"],
            "page_label": "1-6", "chunk_type": "message", "text": text, "message_ids": ["IEA500I"]}


class Site:
    """One installation: its index, its model and its feedback store; each can change between two runs."""

    def __init__(self, tmp_path):
        self.dir = tmp_path
        self.db = tmp_path / "feedback.sqlite3"
        self.index = {"chunk-a": _payload("SA22-0000-00", "IEA500I FIRST-EXCERPT command rejected"),
                      "chunk-b": _payload("SA22-0000-01", "IEA500I SECOND-EXCERPT reissue the command")}
        self.found = ["chunk-a"]
        self.answer = "OLD-ANSWER reissue it.\n\nCitations:\n- [1]\n"
        self.prompts = []

    def search(self, *_args, **_kwargs):
        return [hit_from_payload(i, self.index[i], 0.5) for i in self.found], "identifier", {"embed_ms": 1}

    def qdrant(self, *_args, **_kwargs):
        return Index(self.index)

    def model(self, *_args, **_kwargs):
        return Model(self)

    def case(self, *flags):
        """The badly rated answers as the operator's export gives them."""
        out = self.dir / f"cases-{len(list(self.dir.iterdir()))}.jsonl"
        assert exchange.main(["export", "--db", str(self.db), "--out", str(out), "--rated", "bad", "--with-replay",
                              *flags]) == 0
        return out


class Index:
    def __init__(self, points):
        self.points = points

    async def retrieve(self, _collection, ids, *, with_payload):
        return [SimpleNamespace(id=i, payload=self.points[i]) for i in reversed(ids) if i in self.points]

    async def scroll(self, _collection, *, scroll_filter, limit, with_payload):
        wanted = set(scroll_filter.must[0].match.any)
        had = {doc for condition in scroll_filter.must_not or () for doc in condition.match.any}
        return [SimpleNamespace(id=i, payload=p) for i, p in self.points.items()
                if p["doc_id"] in wanted - had][:limit], None

    async def close(self):
        pass


class Model:
    def __init__(self, site):
        self.site = site

    def chat(self, messages, reasoning_effort=None, temperature=None):
        self.site.prompts.append([(m.role, m.content) for m in messages])
        return ChatResult(content=self.site.answer, finish_reason="stop",
                          usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15))

    async def aclose(self):
        pass


class Recorder:
    """The feedback client without its queue: screened and stored as the service does it."""

    def __init__(self, site):
        self.site = site

    def start(self):
        pass

    def submit(self, record):
        store = FeedbackStore(self.site.db)
        store.record_answer(AnswerRecord(**screened_record(record).sent()))
        store.close()

    async def aclose(self, drain_timeout_s=2.0):
        pass


@pytest.fixture
def site(monkeypatch, tmp_path, servable_representation_gate):
    site = Site(tmp_path)
    monkeypatch.setattr("qdrant_client.AsyncQdrantClient", site.qdrant)
    monkeypatch.setattr(app_mod, "HttpxLLMClient", site.model)
    monkeypatch.setattr(app_mod, "build_tokenizer", lambda *_args, **_kwargs: FallbackTokenizer())
    monkeypatch.setattr(app_mod, "FeedbackClient", lambda _settings: Recorder(site))
    monkeypatch.setattr(app_mod, "retrieve_search", site.search)
    return site


def _ask_and_rate(monkeypatch, site, *, key="true"):
    env = {"FEEDBACK_ENABLED": "true", "FEEDBACK_URL": "http://feedback.internal",
           "FEEDBACK_API_KEY": "feedback-test-token", "FEEDBACK_REPLAY_ENABLED": key}
    with agent_client(monkeypatch, tokenizer=None, env=env) as client:
        done = client.post("/v1/chat", headers=ORDINARY, json={
            "messages": [*EARLIER, {"role": "user", "content": QUESTION}]})
    assert done.status_code == 200
    store = FeedbackStore(site.db)
    [(rid,)] = store._db.execute("SELECT request_id FROM answers").fetchall()
    store.add_rating(Rating(request_id=rid, rating="bad", reasons=["wrong"], comment=COMMENT))
    store.close()
    return rid


def _rows(report):
    """The table of one case by its first column, cells split at two blanks."""
    table = [line.strip().split("  ") for line in report.splitlines()[2:] if not line.startswith("  note:")]
    return {row[0]: [cell.strip() for cell in row[1:] if cell.strip()] for row in table if row[0]}


def test_a_bad_answer_is_asked_again_from_its_excerpts_and_by_its_own_search(monkeypatch, site, capsys):
    """The loop: asked, rated bad, the search and the model changed, asked again. The reader's run gets the
    very prompt of then; the other finds the document the comment names. The report holds no text."""
    rid = _ask_and_rate(monkeypatch, site)
    [then] = site.prompts
    site.found = ["chunk-b", "chunk-a"]
    site.answer = "NEW-ANSWER see the other one.\n\nCitations:\n- [1]\n"
    cases = site.case()
    capsys.readouterr()
    assert replay.main(["--in", str(cases), "--answers"]) == 0
    shown = capsys.readouterr()
    fixed, searched = site.prompts[1:]
    assert fixed == then and ("user", EARLIER[0]["content"]) in then
    assert "SECOND-EXCERPT" in searched[-1][1] and searched[:-1] == then[:-1]
    rows = _rows(shown.err)
    assert rows["then"][:2] == ["1", "-"] and rows["then"][-1] == "not supplied"
    assert rows["same excerpts"][:3] == ["1", "1", "1"] and rows["same excerpts"][-1] == "not supplied"
    assert rows["own search"][:3] == ["2", "1", "1"] and rows["own search"][-1] == "cited"
    assert f"case {rid}" in shown.err and "rated bad (wrong)" in shown.err and "note:" not in shown.err
    for text in ("EARLIER-", "FOLLOW-UP", "-ANSWER", "-EXCERPT", "WRONG-COMMENT", "SA22"):
        assert text not in shown.err
    for text in (QUESTION, COMMENT, "OLD-ANSWER", "NEW-ANSWER"):
        assert text in shown.out
    # Asking again leaves no record of its own.
    assert [a["request_id"] for a in exchange.read_snapshot(site.db)[0]] == [rid]


@pytest.mark.parametrize(("rebuild", "lost"), [
    pytest.param(lambda index: index.pop("chunk-a"), "(1 gone, 0 changed)", id="chunked-otherwise"),
    pytest.param(lambda index: index["chunk-a"].update(text="IEA500I another text"), "(0 gone, 1 changed)",
                 id="text-changed")])
def test_after_an_index_rebuild_only_the_own_search_is_asked(monkeypatch, site, capsys, rebuild, lost):
    _ask_and_rate(monkeypatch, site)
    rebuild(site.index)
    site.found = ["chunk-b"]
    assert replay.main(["--in", str(site.case())]) == 0
    report = capsys.readouterr().out
    assert f"the index no longer holds 1 of the 1 excerpts as they were {lost}" in report
    assert set(_rows(report)) == {"then", "own search"} and len(site.prompts) == 2


def test_a_record_without_a_part_is_asked_alone_and_says_so(monkeypatch, site, capsys):
    """An answer recorded before the part existed, or with the key off."""
    _ask_and_rate(monkeypatch, site, key="false")
    assert "replay" not in exchange.read_snapshot(site.db)[0][0]
    assert replay.main(["--in", str(site.case())]) == 0
    report = capsys.readouterr().out
    assert replay.NO_PART in report and set(_rows(report)) == {"then", "own search"}
    assert [role for role, _ in site.prompts[1]] == ["system", "user"]


def test_an_index_that_fails_ends_the_case_and_not_the_run_and_shows_no_text(monkeypatch, site, capsys):
    _ask_and_rate(monkeypatch, site)

    async def broken(_self, _collection, **_kwargs):
        raise RuntimeError(COMMENT)

    monkeypatch.setattr(Index, "scroll", broken)
    assert replay.main(["--in", str(site.case())]) == 1
    shown = capsys.readouterr()
    assert "note: this case: failed (RuntimeError)" in shown.out and "WRONG-COMMENT" not in shown.out + shown.err


def _output(**asked):
    messages = [ChatMessage(role="user", content="earlier"), ChatMessage(role="user", content="q")]
    return SimpleNamespace(asked=AnswerCoreInput(query="q", messages=messages, is_chat=True, **asked),
                           prompt=None, hits=[])


@pytest.mark.parametrize(("asked", "live", "reason"), [
    ({}, True, "live_source"),
    ({"images": object()}, False, "image"),
    ({"splunk_context": "SITE-TELEMETRY"}, False, "splunk_context"),
    ({"earlier_chat": "s" * 64_001}, False, "too_long"),
])
def test_what_may_not_or_cannot_be_kept_leaves_only_its_reason(asked, live, reason):
    assert replay_part(_output(**asked), live=live, at_level=False) == ReplayPart(not_kept=reason)


def test_the_replaying_agent_records_nothing_and_reads_no_live_source():
    """A pod's own switches, in any case, never reach the agent that asks again; its models do."""
    env = replay.replay_env({"feedback_enabled": "true", "FEEDBACK_URL": "http://f", "METRICS_ENABLED": "true",
                             "ZOWE_MCP_AUTH_TOKEN": "t", "TOOL_RESEARCH_TOOLS": "dataset_read",
                             "OTEL_EXPORTER_OTLP_ENDPOINT": "http://o", "CALLER_MODEL_KEYS_ENABLED": "true",
                             "LLM_MODELS": "{}", "QDRANT_URL": "http://q"})
    assert env == {"FEEDBACK_ENABLED": "false", "METRICS_ENABLED": "false", "ZOWE_MCP_ENABLED": "false",
                   "TOOL_RESEARCH_ENABLED": "false", "LOG_LEVEL": "WARNING", "LLM_MODELS": "{}",
                   "QDRANT_URL": "http://q"}
