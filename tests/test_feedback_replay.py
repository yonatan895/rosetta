"""The learning loop of a rated answer (ADR-0005, replay of rated answers): an answer is recorded with
what it was made from, leaves the store by an export, and is asked again on the running build."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import get_args

import httpx
import pytest

from rosetta.agent import answer
from rosetta.agent import app as app_mod
from rosetta.agent.answer_core import AnswerCoreInput
from rosetta.agent.replay_part import chat_origin, replay_part
from rosetta.agent.tokenizer import FallbackTokenizer
from rosetta.feedback import exchange, replay
from rosetta.feedback.screen import screened_record
from rosetta.feedback.store import (
    AnswerRecord,
    FeedbackStore,
    NotKept,
    Rating,
    ReplayMessage,
    ReplayPart,
)
from rosetta.ports import ChatMessage, ChatResult, TokenUsage
from rosetta.retrieve.query import async_search, hit_from_payload
from tests.helpers_agent_local import agent_client
from tests.helpers_openwebui import docs_pipe
from tests.test_answer_script_places import (
    _ASKED,
    _JOB,
    _MANUALS,
    _NAMES_TWO,
    _SITE,
    _approved,
    _index,
)
from tests.test_openwebui_docs_pipe import run_pipe

ORDINARY = {"X-Rosetta-Chat": "ordinary"}
EARLIER = "EARLIER-QUESTION about IOS"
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
        self.answer = "EARLIER-ANSWER see IOS.\n\nCitations:\n- [1]\n"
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

    async def chat_stream(self, messages, *args, **kwargs):
        text = self.chat(messages).content
        for at in range(0, len(text), 7):
            yield {"type": "token", "delta": text[at:at + 7]}
        yield {"type": "done", "finish_reason": "stop", "usage": TokenUsage()}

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


def _agent(monkeypatch, *, key="true", **env):
    return agent_client(monkeypatch, tokenizer=None, env={
        "FEEDBACK_ENABLED": "true", "FEEDBACK_URL": "http://feedback.internal",
        "FEEDBACK_API_KEY": "feedback-test-token", "FEEDBACK_REPLAY_ENABLED": key, **env})


def _records(site):
    """Every stored answer, the oldest first."""
    store = FeedbackStore(site.db)
    ids = store._db.execute("SELECT request_id FROM answers ORDER BY rowid").fetchall()
    found = [store.answer(rid) for (rid,) in ids]
    store.close()
    return found


def _rate_the_last(site):
    rid = _records(site)[-1]["request_id"]
    store = FeedbackStore(site.db)
    store.add_rating(Rating(request_id=rid, rating="bad", reasons=["wrong"], comment=COMMENT))
    store.close()
    return rid


def _ask_and_rate(monkeypatch, site, *, key="true", question=QUESTION):
    chat = [{"role": "user", "content": EARLIER}]
    with _agent(monkeypatch, key=key) as client:
        first = client.post("/v1/chat", headers=ORDINARY, json={"messages": chat}).json()
        chat += [{"role": "assistant", "content": first["choices"][0]["message"]["content"]},
                 {"role": "user", "content": question}]
        site.answer = "OLD-ANSWER reissue it.\n\nCitations:\n- [1]\n"
        done = client.post("/v1/chat", headers=ORDINARY, json={"messages": chat})
    assert done.status_code == 200
    site.prompts.pop(0)
    return _rate_the_last(site)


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
    assert fixed == then and ("user", EARLIER) in then and "EARLIER-ANSWER" in str(then)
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
    assert len(_records(site)) == 2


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


class Kept:
    """An index in memory that outlives the agents that read it."""

    def __init__(self, client):
        self.client = client

    def __getattr__(self, name):
        return getattr(self.client, name)

    async def close(self):
        pass


@pytest.mark.parametrize(("steps", "asked", "languages"), [
    pytest.param(1, _ASKED, None, id="one-passage"), pytest.param(60, _ASKED, None, id="several-passages"),
    pytest.param(1, _NAMES_TWO, ["JCL", "REXX", "JCL"], id="two-languages")])
def test_an_answer_from_an_approved_script_is_asked_again_with_the_whole_script_in_its_place(
        monkeypatch, site, tmp_path, capsys, steps, asked, languages):
    """The record holds a place's kind, and its languages where the request named two: the reader's run gets the very prompt
    of then, guidance, script and example under their labels. A script that differs in the index now is counted as changed."""
    job = "\n".join([_JOB, *(f"//S{n} EXEC PGM=IEBGENER,PARM='ORIGINAL STEP {n} OF A SYNTHETIC JOB'" for n in range(1, steps))])
    chunks, script = _approved(tmp_path / "shelf", job, asked=asked)
    index = Kept(asyncio.run(_index([*_MANUALS, *_SITE, *script])))
    monkeypatch.setattr("qdrant_client.AsyncQdrantClient", lambda *_args, **_kwargs: index)
    monkeypatch.setattr(app_mod, "retrieve_search", async_search)
    with _agent(monkeypatch, QDRANT_COLLECTION="c", ANSWER_SCRIPT_PLACES_ENABLED="true") as client:
        assert client.post("/v1/chat", headers=ORDINARY, json={
            "messages": [{"role": "user", "content": asked}]}).status_code == 200
    _rate_the_last(site)
    excerpts = _records(site)[-1]["replay"]["excerpts"]
    kinds = [excerpt["placed_as"] for excerpt in excerpts]
    assert [excerpt["placed_for"] for excerpt in excerpts if "placed_for" in excerpt] == (languages or [])
    assert sorted(kind for kind in kinds if kind) == ["example"] * (languages is None) + ["guidance", "guidance", "shelf"] and None in kinds
    assert replay.main(["--in", str(site.case())]) == 0
    then, fixed, _searched = site.prompts
    assert fixed == then and job in then[-1][1] and (len(chunks) > 1) is (steps > 1)
    assert "note: same excerpts" not in capsys.readouterr().out

    asyncio.run(index.client.set_payload("c", {"text": "another text"}, points=[script[-1].id]))
    assert replay.main(["--in", str(site.case())]) == 0
    assert f"the index no longer holds 1 of the {len(kinds)} excerpts as they were (0 gone, 1 changed)" in capsys.readouterr().out


def test_a_changed_instruction_is_told_also_where_it_stands_in_the_last_message(monkeypatch, site, capsys):
    """PROMPT_ORDER=chat_first takes the text for a question's class out of the system message."""
    monkeypatch.setenv("PROMPT_ORDER", "chat_first")
    _ask_and_rate(monkeypatch, site, question="Write JCL that copies a data set")
    cases, told = site.case(), []
    for text in (answer.SYSTEM_PROMPT_CODING_EXTENSION, "\nCoding Protocol: another text.\n"):
        monkeypatch.setattr(answer, "SYSTEM_PROMPT_CODING_EXTENSION", text)
        assert replay.main(["--in", str(cases)]) == 0
        told.append(replay.PROMPT_CHANGED in capsys.readouterr().out)
    assert told == [False, True]


def test_a_record_without_a_part_is_asked_alone_and_says_so(monkeypatch, site, capsys):
    """An answer recorded before the part existed, or with the key off."""
    _ask_and_rate(monkeypatch, site, key="false")
    assert not any("replay" in record for record in _records(site))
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


FOREIGN = "FOREIGN-ANSWER with rows of a Splunk search"


def _elsewhere(chat):
    """The second answer came from another model of Open WebUI; nothing in its text says so."""
    chat[3]["content"] = FOREIGN


def _edited(chat):
    chat[1]["content"] = chat[1]["content"].replace("EARLIER-ANSWER", "EARLIER-ANSWER, JOB04711 ended S0C7,")


@pytest.mark.parametrize(("change", "limit", "kept"), [
    pytest.param(None, None, True, id="own-answers-only"),
    pytest.param(_elsewhere, None, False, id="an-answer-of-another-model"),
    pytest.param(_edited, None, False, id="an-edited-answer"),
    pytest.param(None, 1000, False, id="cut-by-the-pipe"),
])
def test_a_chat_is_kept_only_when_all_its_earlier_answers_are_proven_own(monkeypatch, site, change, limit, kept):
    """Through the docs Pipe, as Open WebUI has it: the text of an earlier answer does not say who wrote it,
    or that the Pipe dropped the turn it quotes. What is not proven stays unproven for the rest of the chat."""
    pipe = docs_pipe.Pipe()
    if limit:
        pipe.valves.MAX_BODY_CHARS = limit
    monkeypatch.setenv("RAG_ANSWER_REFERENCE", "true")
    chat = []
    with _agent(monkeypatch) as client:
        def agent(request):
            done = client.post(request.url.path, content=request.content, headers=dict(request.headers))
            return httpx.Response(done.status_code, content=done.content, headers=dict(done.headers))

        for n, question in enumerate((EARLIER, "and  IEA500I?\n", QUESTION, "thanks, and then?")):
            if change is not None and n == 2:
                change(chat)
            chat.append({"role": "user", "content": question + ("x" * 300 if limit else "")})
            site.answer = f"ANSWER-{n} reissue it [1].\n\nCitations:\n- [1]\n\nSee also *IOS*.\n" if n else site.answer
            shown, _events = run_pipe(None, pipe=pipe, messages=chat, transport=httpx.MockTransport(agent))
            assert "Answer reference: " in shown and "Citations:" in shown
            chat.append({"role": "assistant", "content": shown.rstrip()})
    parts = [record["replay"] for record in _records(site)]
    assert len(parts) == 4
    assert [part["not_kept"] for part in parts] == [None, None, *([None] * 2 if kept else ["origin_unknown"] * 2)]
    assert [len(part["history"]) for part in parts] == [0, 2, *((4, 6) if kept else (0, 0))]
    assert kept or not any(part["excerpts"] for part in parts[2:])
    assert "FOREIGN-ANSWER" not in str(parts) and "JOB04711" not in str(parts)


def test_a_case_of_unknown_origin_is_asked_alone_and_says_so(monkeypatch, site, capsys):
    with _agent(monkeypatch) as client:
        client.post("/v1/chat", headers=ORDINARY, json={"messages": [
            {"role": "user", "content": EARLIER}, {"role": "assistant", "content": FOREIGN},
            {"role": "user", "content": QUESTION}]})
    store = FeedbackStore(site.db)
    store.add_rating(Rating(request_id=_records(site)[0]["request_id"], rating="bad"))
    store.close()
    assert replay.main(["--in", str(site.case())]) == 0
    report = capsys.readouterr().out
    assert replay.ORIGIN_UNKNOWN in report and set(_rows(report)) == {"then", "own search"}
    assert [role for role, _ in site.prompts[1]] == ["system", "user"] and "FOREIGN" not in str(site.prompts[1])
    assert set(get_args(NotKept)) == {*replay.NOT_KEPT, "origin_unknown"}


def test_an_answer_that_may_not_be_built_on_leaves_its_chat_unproven(monkeypatch, site):
    """A turn with a caller's telemetry text: the next one can quote it, as it can a live read."""
    chat = [{"role": "user", "content": EARLIER}]
    with _agent(monkeypatch) as client:
        first = client.post("/v1/chat", headers=ORDINARY, json={
            "messages": chat, "splunk_context": "SITE-TELEMETRY rows"}).json()
        client.post("/v1/chat", headers=ORDINARY, json={"messages": [
            *chat, {"role": "assistant", "content": first["choices"][0]["message"]["content"]},
            {"role": "user", "content": QUESTION}]})
    assert [r["replay"]["not_kept"] for r in _records(site)] == ["splunk_context", "origin_unknown"]


@pytest.mark.parametrize(("summary", "reason"), [(None, None), ("SUMMARY", "origin_unknown")])
def test_a_chat_whose_beginning_is_a_summary_is_not_kept(site, summary, reason):
    """Its answers may all be own: the summary's text, which a person can edit, is not proven."""
    first = [ChatMessage(role="user", content="earlier")]
    chat = [*first, ChatMessage(role="assistant", content="a"), ChatMessage(role="user", content="q")]
    part = ReplayPart(history=[ReplayMessage(role="user", content="earlier")])
    for n, origin in enumerate((chat_origin(first, None), chat_origin(chat, summary))):
        Recorder(site).submit(AnswerRecord(
            request_id=f"{n:012x}", endpoint="chat", query="q", answer="a", replay=part, chat_before=origin.before,
            chat_after=origin.answered("a")))
    assert [r["replay"]["not_kept"] for r in _records(site)] == [None, reason]


def _output(**asked):
    messages = [ChatMessage(role="user", content="earlier"), ChatMessage(role="user", content="q")]
    return SimpleNamespace(asked=AnswerCoreInput(query="q", messages=messages, is_chat=True, **asked),
                           prompt=None, hits=[])


@pytest.mark.parametrize(("asked", "live", "reason"), [
    ({}, True, "live_source"),
    ({"images": object()}, False, "image"),
    ({"splunk_context": "SITE-TELEMETRY"}, False, "splunk_context"),
    ({"product": "s" * 64_001}, False, "too_long"),
])
def test_what_may_not_or_cannot_be_kept_leaves_only_its_reason(asked, live, reason):
    assert replay_part(_output(**asked), live=live, at_level=False) == ReplayPart(not_kept=reason)


def test_the_replaying_agent_records_nothing_and_reads_no_live_source():
    """A pod's own switches, in any case, never reach the agent that asks again; its models do."""
    env = replay.replay_env({"feedback_enabled": "true", "FEEDBACK_URL": "http://f", "METRICS_ENABLED": "true",
                             "ZOWE_MCP_AUTH_TOKEN": "t", "TOOL_RESEARCH_TOOLS": "dataset_read",
                             "SITE_TOOLS_URL": "http://t", "SITE_TOOL_GROUPS": "ops", "SITE_TOOL_AUTHOR_GROUPS": "ops",
                             "OTEL_EXPORTER_OTLP_ENDPOINT": "http://o", "CALLER_MODEL_KEYS_ENABLED": "true",
                             "LLM_MODELS": "{}", "QDRANT_URL": "http://q", "MANUAL_ACCESS": "{}"})
    assert env == {"FEEDBACK_ENABLED": "false", "METRICS_ENABLED": "false", "ZOWE_MCP_ENABLED": "false",
                   "TOOL_RESEARCH_ENABLED": "false", "LOG_LEVEL": "WARNING", "LLM_MODELS": "{}",
                   "QDRANT_URL": "http://q"}
