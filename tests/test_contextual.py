"""Contextual retrieval prefixes: prompt, client, cache, wiring.

All LLM contact is faked with a forced success path (a test passing only because the
network call failed is invalid). Live validation:
`sh scripts/tools/run-task.sh eval:retrieval EMBED_MODE=vllm`."""

import hashlib
import inspect
import json
import pickle
from pathlib import Path
from types import SimpleNamespace

import pytest

from rosetta.config import Settings
from rosetta.ingest import context as ctx_mod
from rosetta.ingest import run_ingest
from rosetta.ingest.chunk import Chunk
from rosetta.ingest.embed import HashEmbedder, VllmEmbedder, hash_sparse_embed
from rosetta.ingest.ibm_pdf import ParsedDoc, sha256_file
from rosetta.ingest.qdrant_io import upsert_chunks
from rosetta.ports import ChatMessage


def _settings(**overrides) -> Settings:
    return Settings(**{"_env_file": None, "contextual_embed_enabled": True, "context_llm_base_url": "http://context.internal/v1",
                       "context_llm_model": "test-gist-model", **overrides})


def _chunk(chunk_id="c1", text="IEA500I BEFORE IOS IOSCMDS COMMAND REJECTED", heading_path="Chapter 2 > IEA500I") -> Chunk:
    return Chunk(chunk_id=chunk_id, doc_id="SA22-0000-00", heading_path=heading_path, page_start=5, page_label="1-6",
                 chunk_type="message", text=text, message_ids=["IEA500I"], members=[], ordinal=0)


_DOC = {"doc_sha256": "sha", "product": "z/OS", "version": "3.1", "title": "Synthetic Reference"}


def _binding(**overrides) -> ctx_mod.ContextBinding:
    return ctx_mod.ContextBinding(**{**_DOC, "model": "test-gist-model", "max_chars": 500, **overrides})


class _Llm:
    """httpx2.Client double: answers with these gists in turn (a number is a failing status), then with
    rest for as long as it is asked. Without rest a further call fails the test."""

    def __init__(self, *gists, rest=None):
        self.gists, self.rest, self.posts = list(gists), rest, []

    def post(self, url, json=None, headers=None):
        self.posts.append({"url": url, "json": json, "headers": headers})
        gist = self.gists.pop(0) if self.gists else self.rest
        assert gist is not None, "unexpected extra LLM call"

        def raise_for_status():
            if gist in (500, 503):
                raise RuntimeError(f"HTTP {gist}")

        return SimpleNamespace(raise_for_status=raise_for_status, json=lambda: {"choices": [{"message": {"content": gist}}]})


def _gen(chunks, llm, cache, *, model="test-gist-model", max_chars=500, **doc):
    client = ctx_mod.ContextLLMClient(_settings(context_llm_model=model), client=llm)
    return ctx_mod.generate_contexts(chunks, client=client, cache=cache, max_chars=max_chars, **{**_DOC, **doc})


# The version rides the context cache key, so any template edit must bump
# CONTEXT_PROMPT_VERSION and pin the new digest, or old-prompt contexts keep serving.
_PROMPT_PINS = {"v2": "d9daab45b97178cd"}


def test_prompt_template_change_requires_a_version_bump():
    template = "\0".join([
        ctx_mod.CONTEXT_SYSTEM_PROMPT, inspect.getsource(ctx_mod.build_context_messages), str(ctx_mod.MAX_COMPLETION_TOKENS)])
    digest = hashlib.sha256(template.encode("utf-8")).hexdigest()[:16]
    assert _PROMPT_PINS.get(ctx_mod.CONTEXT_PROMPT_VERSION) == digest, (
        f"context prompt template changed: bump CONTEXT_PROMPT_VERSION and pin its digest {digest} in _PROMPT_PINS")


def test_prompt_messages_carry_the_embed_header_fields():
    # The digest pin owns the wording; here the messages carry the header-only baseline's fields.
    fields = {"doc_id": "SA22-0000-00", "title": "Synthetic Reference", "heading_path": "Chapter 2 > IEA500I", "body": "IEA500I body"}
    system, user = ctx_mod.build_context_messages(product="z/OS", version="3.1", **fields)
    assert (system.role, user.role) == ("system", "user") and all(value in user.content for value in fields.values())


# --- The cache of generated contexts ------------------------------------------------------
def test_cache_key_binds_every_generation_input():
    base = _binding().key(_chunk())
    assert base.startswith("ctx2:") and _binding().key(_chunk()) == base
    others = [_binding(**{field: value}).key(_chunk()) for field, value in (
        ("doc_sha256", "sha2"), ("model", "other-model"), ("max_chars", 10), ("title", "Other"), ("product", "CICS"), ("version", "9.9"))]
    others += [_binding().key(chunk) for chunk in (_chunk(text="changed body"), _chunk(heading_path="Chapter 9"), _chunk("c2"))]
    assert len({base, *others}) == 10


def test_cache_round_trip_last_wins_and_skips_corrupt_and_torn_lines(tmp_path, caplog):
    """A parent killed mid-append leaves a newline-less tail; the next append must start a
    fresh line or its record is glued onto the fragment and lost."""
    path, binding, chunks = tmp_path / "contexts.jsonl", _binding(), [_chunk("c1"), _chunk("c2")]
    assert ctx_mod.load_context_cache(path) == {}
    ctx_mod.append_context_entries(path, binding, chunks, {"c1": "first", "c2": "second"})
    torn = json.dumps(binding.record(chunks[1], "Torn gist."))
    path.write_text(path.read_text() + "not json\n" + torn[: len(torn) // 2], encoding="utf-8")  # simulated crash mid-write
    ctx_mod.append_context_entries(path, binding, chunks, {"c1": "updated"})
    with caplog.at_level("WARNING", logger="ingest"):
        loaded = ctx_mod.load_context_cache(path)
    assert loaded == {binding.key(chunks[0]): "updated", binding.key(chunks[1]): "second"}
    assert caplog.text.count("context_cache_skip_line") == 2
    with pytest.raises(ValueError, match="unknown chunk ids"):
        ctx_mod.append_context_entries(tmp_path / "c.jsonl", binding, chunks[:1], {"zzz": "gist"})
    assert not (tmp_path / "c.jsonl").exists()


def test_unschematized_and_malformed_records_are_misses_not_errors(tmp_path, caplog):
    good = _binding().record(_chunk(), "Good gist.")
    bad = [{"v": "v2", "doc_sha256": "sha", "chunk_id": "c1", "context": "A" * 130},  # the format before this one
           ["not", "a", "dict"], *({**good, **changed} for changed in (
               {"max_chars": True}, {"max_chars": "500"}, {"model": ""}, {"model": None}, {"input_sha256": 7}, {"schema": 99},
               {"context": "x" * 600}, {"context": ""}, {"context": ["not", "str"]}))]  # 600: longer than its own cap
    path = tmp_path / "contexts.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in bad), encoding="utf-8")
    before = path.read_text()
    with caplog.at_level("WARNING", logger="ingest"):
        assert ctx_mod.load_context_cache(path) == {}
    assert caplog.text.count("context_cache_skip_line") == len(bad)
    # The user's cache is never rewritten; a valid record appended after the garbage still loads.
    ctx_mod.append_context_entries(path, _binding(), [_chunk()], {"c1": "Good gist."})
    assert path.read_text().startswith(before) and ctx_mod.load_context_cache(path) == {_binding().key(_chunk()): "Good gist."}


def test_resolve_cache_path_explicit_wins_and_sibling_default(tmp_path):
    inventory = tmp_path / "inventory.jsonl"
    assert ctx_mod.resolve_cache_path(Settings(_env_file=None, context_cache_path="/tmp/x.jsonl"), inventory) == Path("/tmp/x.jsonl")
    assert ctx_mod.resolve_cache_path(Settings(_env_file=None), inventory).name == "inventory.contexts.jsonl"


# --- One gist, and the gists of a document ---------------------------------------------------
@pytest.mark.parametrize(("key", "headers"), [(None, {}), ("sk-test-context", {"Authorization": "Bearer sk-test-context"})])
def test_complete_request_contract(key, headers):
    """Without a key the header is absent, not empty."""
    llm, message = _Llm("  Gist with\nnewline.  ", 500), [ChatMessage(role="user", content="hi")]
    client = ctx_mod.ContextLLMClient(_settings(context_llm_api_key=key), client=llm)
    assert client.complete(message) == "Gist with newline."
    [post] = llm.posts
    assert post["url"] == "http://context.internal/v1/chat/completions" and post["headers"] == headers
    assert post["json"] == {"model": "test-gist-model", "messages": [{"role": "user", "content": "hi"}],
                            "temperature": 0.0, "max_tokens": ctx_mod.MAX_COMPLETION_TOKENS}
    with pytest.raises(RuntimeError, match="HTTP 500"):
        client.complete(message)


def test_generate_contexts_uses_cache_and_generates_misses():
    """Neither a hit nor a second pass over the same input calls the model."""
    cache, chunks = {_binding().key(_chunk("c1")): "Cached gist."}, [_chunk("c1"), _chunk("c2")]
    llm = _Llm("Fresh gist.")
    assert _gen(chunks, llm, cache) == ({"c1": "Cached gist.", "c2": "Fresh gist."}, {"c2": "Fresh gist."})
    assert _gen(chunks, _Llm(), cache) == ({"c1": "Cached gist.", "c2": "Fresh gist."}, {}) and len(llm.posts) == 1


_LONG = ("word " * 40).strip()  # 199 characters


@pytest.mark.parametrize(("changed", "asked_with"), [
    ({"model": "model-b"}, "model-b"), ({"title": "Other Title"}, "Other Title"), ({"doc_sha256": "other-sha"}, ""),
    ({"text": "IEA500I changed body text"}, "IEA500I changed body text"), ({"max_chars": 30}, ""), ({"max_chars": 300}, ""),
], ids=["model", "header field", "document digest", "body", "smaller cut", "larger cut"])
def test_a_changed_input_under_a_stable_chunk_id_is_asked_anew_and_the_old_entry_stays(changed, asked_with):
    """The new gist is cut at its own bound, not stuck at the old one. A change back calls no model."""
    cache: dict[str, str] = {}
    inputs = {"max_chars": 100, **changed}
    chunk = _chunk(text=inputs.pop("text")) if "text" in changed else _chunk()
    old, _ = _gen([_chunk()], _Llm("Old " + _LONG), cache, max_chars=100)
    llm = _Llm("New " + _LONG)
    new, _ = _gen([chunk], llm, cache, **inputs)
    assert asked_with in json.dumps(llm.posts[0]["json"])
    assert (old, new) == ({"c1": ("Old " + _LONG)[:100].rstrip()}, {"c1": ("New " + _LONG)[: inputs["max_chars"]].rstrip()})
    assert _gen([_chunk()], _Llm(), cache, max_chars=100) == (old, {})


def test_unnormalized_cache_hit_is_regenerated():
    assert ctx_mod.normalize_context("  a   b\nc  ", 100) == "a b c"
    assert ctx_mod.normalize_context("x" * 600, 500) == "x" * 500
    cache = {_binding().key(_chunk()): "has   odd\nwhitespace"}
    assert _gen([_chunk()], _Llm("Clean gist."), cache)[0] == {"c1": "Clean gist."}


def test_generate_contexts_empty_gist_fails_loud():
    with pytest.raises(RuntimeError, match="empty gist"):
        _gen([_chunk()], _Llm("   "), {}, product=None, version=None)


# --- Through the ingest worker ---------------------------------------------------------------
class _Recorder:
    """The store's upsert."""

    def __init__(self):
        self.payloads = []

    def upsert(self, collection_name, *, points, wait=True):
        self.payloads.extend(p.payload for p in points)
        return True


def test_upsert_payload_stores_context_only_when_present():
    parsed = ParsedDoc(path=Path("manual.pdf"), vendor="IBM", page_count=10, sha256="abc123", doc_id="SA22-0000-00",
                       product="z/OS", version="3.1", title="Synthetic Reference")
    store = _Recorder()
    for contexts in ({}, {"c1": "Gist."}):
        upsert_chunks(store, Settings(_env_file=None, dense_dim=4), parsed, [_chunk()], [([0.1] * 4, ([3], [1.0]))], contexts)
    bare, situated = store.payloads
    assert "context" not in bare and (situated["context"], situated["text"]) == ("Gist.", _chunk().text)


def test_run_fails_closed_without_context_llm(monkeypatch, tmp_path):
    monkeypatch.setenv("EMBED_MODE", "vllm")
    monkeypatch.setenv("CONTEXTUAL_EMBED_ENABLED", "true")
    monkeypatch.delenv("CONTEXT_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("CONTEXT_LLM_MODEL", raising=False)
    with pytest.raises(RuntimeError, match="CONTEXT_LLM_BASE_URL"):
        run_ingest.run(src=tmp_path, progress=tmp_path / "inventory.jsonl", workers=1, limit=None, dry_run=False)


class _Recording(HashEmbedder):
    """The hash embedder, noting its dense and its sparse texts."""

    def __init__(self):
        self.dense_texts, self.sparse_texts = [], []

    def dense(self, texts):
        self.dense_texts.extend(texts)
        return super().dense(texts)

    def sparse(self, texts):
        self.sparse_texts.extend(texts)
        return super().sparse(texts)


@pytest.fixture
def worker(synthetic_pdf, tmp_path, monkeypatch):
    """work(llm, **settings) parses the synthetic manual as the ingest worker does, in a new process unless
    told otherwise, and the parent then appends its contexts to the cache file. Without an LLM, asking for one or
    for the cache fails the test."""
    cache_path, sha = tmp_path / "inv.contexts.jsonl", sha256_file(synthetic_pdf)

    def forbidden(*_args):
        raise AssertionError("neither the context cache nor an LLM client may be touched")

    load = run_ingest._get_context_cache

    def work(llm=None, embedder=None, *, embed=True, append=True, new_process=True, **settings_keys):
        settings = _settings(**{"embed_mode": "vllm", **settings_keys})
        monkeypatch.setattr(run_ingest, "_load_worker_settings", lambda: settings)
        monkeypatch.setattr(run_ingest, "_get_embedder", lambda s: embedder or HashEmbedder())
        monkeypatch.setattr(run_ingest, "_get_context_client", (lambda s: ctx_mod.ContextLLMClient(s, client=llm)) if llm is not None else forbidden)
        monkeypatch.setattr(run_ingest, "_get_context_cache", load if llm is not None else forbidden)
        if new_process:
            monkeypatch.setattr(run_ingest, "_worker_context_cache", None)
            monkeypatch.setattr(run_ingest, "_worker_context_cache_path", None)
        result = run_ingest._parse_one((str(synthetic_pdf), None, None, None, str(synthetic_pdf.parent), sha, embed, str(cache_path)))
        pickle.dumps(result)  # results ride spawn IPC
        record, parsed, chunks, vectors, contexts = result
        if append and contexts:
            ctx_mod.append_context_entries(cache_path, ctx_mod.ContextBinding.from_settings(
                settings, doc_sha256=sha, product=parsed.product, version=parsed.version, title=parsed.title), chunks, contexts)
        return SimpleNamespace(record=record, parsed=parsed, chunks=chunks, vectors=vectors, contexts=contexts, settings=settings,
                               gists=[contexts.get(c.chunk_id) for c in chunks])

    return SimpleNamespace(work=work, cache_path=cache_path, sha=sha)


def test_dry_run_makes_no_context_calls(worker):
    done = worker.work(embed=False, embed_mode="hash")
    assert done.record.status != "error" and done.vectors == [] and done.contexts == {}


def test_resume_after_model_swap_regenerates_through_worker(worker):
    """Dense inputs carry the new prefix. Sparse (BM25) inputs and vectors stay byte-identical across the swap and to
    a contextual-off run, which touches neither cache nor model, so a model swap cannot churn BM25."""
    by_model = {}
    for model in ("model-a", "model-b"):
        llm, embedder = _Llm(rest=f"Gist from {model}."), _Recording()
        done = by_model[model] = worker.work(llm, embedder, context_llm_model=model)
        assert done.record.status != "error" and done.gists == [f"Gist from {model}."] * len(llm.posts) != []
        assert {post["json"]["model"] for post in llm.posts} == {model} and len(done.vectors) == len(done.chunks)
        assert all(text.count("Gist from") == 1 and f"Gist from {model}." in text for text in embedder.dense_texts)
        done.sparse_texts = embedder.sparse_texts
    # Each model's entries stay valid under their own identity.
    for model, done in by_model.items():
        assert worker.work(_Llm(), context_llm_model=model, append=False).contexts == done.contexts

    size, embedder = worker.cache_path.stat().st_size, _Recording()
    off = worker.work(None, embedder, embed_mode="hash", contextual_embed_enabled=False)
    assert off.record.status != "error" and off.contexts == {} and len(off.vectors) == len(off.chunks)
    assert worker.cache_path.stat().st_size == size and not any("Gist" in text for text in embedder.dense_texts)
    for done in by_model.values():
        assert done.sparse_texts == embedder.sparse_texts and [v[1] for v in done.vectors] == [v[1] for v in off.vectors]
        assert [v[0] for v in done.vectors] != [v[0] for v in off.vectors]


def test_resume_with_legacy_sidecar_regenerates_without_deleting_it(worker):
    chunks = worker.work(_Llm(rest="probe"), append=False).chunks
    legacy = "".join(json.dumps({"v": "v2", "doc_sha256": worker.sha, "chunk_id": c.chunk_id, "context": "L" * 130}) + "\n"
                     for c in chunks)
    worker.cache_path.write_text(legacy, encoding="utf-8")
    fresh = worker.work(_Llm(rest="Fresh gist."))
    assert fresh.gists == ["Fresh gist."] * len(chunks) and worker.cache_path.read_text().startswith(legacy)
    assert worker.work(_Llm(), append=False).contexts == fresh.contexts


def test_interrupted_worker_persists_nothing_and_restart_regenerates(worker):
    """A mid-document model failure returns no contexts (no half-embedded doc, no empty
    prefix) and persists nothing; a cold restart regenerates every chunk."""
    n = len(worker.work(_Llm(rest="probe"), append=False).chunks)
    assert n >= 3, "synthetic document must have several chunks to interrupt"
    flaky = _Llm(*["Partial."] * (n - 1), 503)
    failed = worker.work(flaky)
    assert (failed.record.status, failed.record.error_type, failed.contexts) == ("error", "RuntimeError", {})
    assert len(flaky.posts) == n and not worker.cache_path.exists()
    assert worker.work(_Llm(rest="Whole gist.")).gists == ["Whole gist."] * n


def test_live_worker_retry_reuses_only_completed_gists(worker):
    """The real pool reuses its processes, so the retry finds what the failed try had made."""
    assert worker.work(_Llm("Early.", "Early.", 503)).record.status == "error"
    late = _Llm(rest="Late.")
    done = worker.work(late, new_process=False)
    assert done.record.status != "error" and done.gists == ["Early."] * 2 + ["Late."] * len(late.posts) and late.posts


@pytest.mark.parametrize("contextual", [False, True])
def test_the_stored_input_digest_is_the_sha256_of_each_posted_dense_input(contextual, worker, monkeypatch):
    """Through the worker and the upsert, with the real vLLM embedder: each stored point's
    dense_input_sha256 is the SHA-256 of the string POSTed for it, prefix included when on."""
    inputs = []

    class Embeddings:
        def post(self, url, json, headers):
            inputs.extend(json["input"])
            data = [{"index": i, "embedding": [0.5] * 4} for i in range(len(json["input"]))]
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": data})

    keys = {"embed_base_url": "http://embed.internal/v1", "embed_model": "embed-model", "dense_dim": 4,
            "contextual_embed_enabled": contextual}
    embedder = VllmEmbedder(_settings(embed_mode="vllm", **keys), client=Embeddings())
    monkeypatch.setattr(embedder, "sparse", hash_sparse_embed)  # no BM25 weights needed here
    done = worker.work(_Llm(rest="Generated gist.") if contextual else None, embedder, **keys)
    assert done.record.status != "error" and len(inputs) == len(done.chunks) > 0
    store = _Recorder()
    upsert_chunks(store, done.settings, done.parsed, done.chunks, done.vectors, done.contexts)
    assert [payload["dense_input_sha256"] for payload in store.payloads] == [
        hashlib.sha256(text.encode("utf-8")).hexdigest() for text in inputs]
    assert all(("Generated gist." in text) is contextual for text in inputs)
