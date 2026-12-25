"""Embedder construction and requests: hash mode (deterministic, offline, CI/dev
only), vLLM dispatch, BM25 query/document encoders and request bounds."""

import json
import logging
import math
import threading
from concurrent import futures
from email.utils import parsedate_to_datetime
from types import SimpleNamespace

import httpx2
import numpy as np
import pytest

from rosetta.config import HASH_EMBED_DIM, Settings
from rosetta.ingest import embed as embed_mod
from rosetta.ingest.bounds import EmbedInputTooLarge
from rosetta.ingest.chunk import Chunk
from rosetta.ingest.embed import (
    EmbedReplyMismatch,
    HashEmbedder,
    VllmEmbedder,
    build_embedder,
    hash_dense_embed,
    hash_sparse_embed,
)
from rosetta.ingest.embed_busy import EndpointBusy
from rosetta.ingest.embed_text import bm25_text
from rosetta.ports import Embedder


def test_hash_embedder_is_deterministic_normalized_and_offline():
    text = "torque the widget screws; torque specs WDG001I"
    for vector in hash_dense_embed(["IEA500I BEFORE IOS IOSCMDS COMMAND REJECTED", text]):
        assert len(vector) == HASH_EMBED_DIM and abs(math.sqrt(sum(x * x for x in vector)) - 1.0) < 1e-9
    assert hash_dense_embed([text]) == hash_dense_embed([text]) != hash_dense_embed(["mainframe channel subsystem"])
    assert hash_dense_embed([""]) == [[0.0] * HASH_EMBED_DIM]
    [(indices, values)] = hash_sparse_embed([text])
    assert indices == sorted(indices) and len(indices) == len(values)
    assert all(0 <= i < (1 << 31) for i in indices) and all(v > 0 for v in values)
    # Dispatch needs no EMBED_BASE_URL (no network). A query is encoded like a text, so hash baselines hold.
    embedder = build_embedder(Settings(embed_mode="hash", _env_file=None))
    assert isinstance(embedder, HashEmbedder) and isinstance(embedder, Embedder)
    assert embedder.dense([text]) == hash_dense_embed([text])
    assert embedder.sparse_query([text]) == embedder.sparse([text]) == [(indices, values)]


def test_hash_mode_needs_no_dense_dim_and_rejects_vllm_requirement():
    s = Settings(embed_mode="hash", dense_dim=None, _env_file=None)
    assert s.require_dense_dim() == HASH_EMBED_DIM
    with pytest.raises(RuntimeError, match="vLLM-only"):
        s.require_embed()


def _settings(**overrides) -> Settings:
    return Settings(**{"embed_mode": "vllm", "embed_base_url": "http://mock:8000/v1", "embed_model": "mock-model",
                       "dense_dim": 2, "_env_file": None, **overrides})


def test_vllm_mode_dispatches_to_the_vllm_embedder_without_any_request():
    assert type(build_embedder(_settings(embed_base_url="http://embed.invalid/v1"))) is VllmEmbedder


# --- The words of the BM25 encoders -------------------------------------------------------
class _Bm25:
    """FastEmbed's BM25: the document encoder saturates term frequency, the query encoder weighs each term 1."""

    def __init__(self):
        self.read = []

    def _encode(self, name, texts, weight):
        for text in texts:
            self.read.append((name, text))
            words = sorted({sum(ord(c) << i for i, c in enumerate(word)) for word in text.split()})
            yield SimpleNamespace(indices=np.array(words), values=np.array([weight(len(words))] * len(words)))

    def embed(self, texts):
        return self._encode("embed", texts, lambda n: 1 / n)

    def query_embed(self, queries):
        return self._encode("query_embed", queries, lambda n: 1)


@pytest.fixture
def bm25(monkeypatch):
    model = _Bm25()
    monkeypatch.setattr(embed_mod, "_bm25_model", lambda name, cache_dir: model)
    return model


def test_vllm_embedder_encodes_queries_and_documents_with_their_own_bm25_encoder(bm25, monkeypatch):
    """With the document encoder a term repeated in a question would be weighted like a document's."""
    embedder, text, prepared = VllmEmbedder(_settings()), "IEFBR14 abend IEFBR14 abend IF NOT", "IEFBR14 abend IEFBR14 abend IF_ NOT_"
    [(indices, weights)] = embedder.sparse([text])
    [query] = embedder.sparse_query([text])
    assert weights == [0.25] * 4 and query == (indices, [1.0] * 4) and all(type(v) is float for v in query[1])
    assert bm25.read == [("embed", prepared), ("query_embed", prepared)]  # one word rule on both sides
    monkeypatch.setattr(embed_mod, "_bm25_model", None)  # nothing to encode asks for no encoder
    assert embedder.sparse([]) == embedder.sparse_query([]) == []


def test_a_headings_words_are_prepared_like_the_words_of_the_passage_that_carries_them(bm25, monkeypatch):
    """The entry of a heading without text goes to the BM25 encoder through the same word rule as the
    passage, so the passage's two word vectors hold the same words, prepared ones included."""
    embedder = VllmEmbedder(_settings())
    monkeypatch.setattr(embedder, "dense", lambda texts: [[1.0] for _ in texts])
    chunk = Chunk(chunk_id="c1", doc_id="SITE-1", heading_path="IF a data set is NOT found > Weekly", page_start=1,
                  page_label="", chunk_type="narrative", text="body", message_ids=[], members=[], ordinal=0)
    vectors = embed_mod.embed_batch([chunk], "z/OS", None, "Guide", embedder)
    [lifted] = embed_mod.with_heading_words([chunk], vectors, "z/OS", None, "Guide", embedder)
    heading = "z/OS SITE-1\nGuide\nIF_ a data set dataset  is NOT_ found"
    assert bm25.read == [("embed", f"{heading} > Weekly\nbody"), ("embed", heading)]
    own, stored = vectors[0][1], lifted.heading_words
    assert stored is not None and {*stored[0]} == {*own[0]} and max(stored[1]) > max(own[1])


def test_bm25_text_makes_the_words_the_encoder_would_drop_or_never_match():
    read = {
        "//S2 IF (S1.RC = 0 AND NOT ABEND) THEN": "//S2 IF_ (S1.RC = 0 AND_ NOT_ ABEND) THEN_",
        "If the step ends, do not go on. NOT_FOUND ANDROID": "If the step ends, do not go on. NOT_FOUND ANDROID",
        "a data set, Data-Sets": "a data set dataset , Data-Sets dataset ",
        "one dataset; DATASETS": "one dataset data set ; DATASETS data set ",
        "metadata set, data setting, data_set, data, set": "metadata set, data setting, data_set, data, set",
        "בPARMLIB של IEASYS00ו": "ב PARMLIB של IEASYS00 ו",
    }
    assert {text: bm25_text(text) for text in read} == read


# --- The requests to the dense endpoint -------------------------------------------------------
class _Endpoint:
    """The dense endpoint. answer(inputs) is a status, a status with its Retry-After, or the raw data of a 200; the
    vectors of a plain 200 follow from the texts and come back in reverse, so a caller has to sort them by index.
    Noted: the inputs in the order the requests start, their headers, and the most requests ever in flight."""

    def __init__(self, answer=lambda inputs: 200):
        self.answer, self.posts, self.headers, self.now, self.most = answer, [], [], 0, 0
        self.lock = threading.Lock()

    def post(self, url, json, headers):
        inputs = list(json["input"])
        with self.lock:
            self.posts.append(inputs)
            self.headers.append(headers)
            self.now += 1
            self.most = max(self.most, self.now)
        try:
            answer = self.answer(inputs)
        finally:
            with self.lock:
                self.now -= 1
        status, stated = answer if isinstance(answer, tuple) else (200 if isinstance(answer, list) else answer, None)
        data = answer if isinstance(answer, list) else [{"index": i, "embedding": v} for i, v in enumerate(_vectors(inputs))][::-1]
        return httpx2.Response(status, request=httpx2.Request("POST", url), json={"data": data},
                               headers={} if stated is None else {"Retry-After": stated})


def _vectors(texts) -> list[list[float]]:
    return [[float(len(t)), float(ord(t[0]))] for t in texts]


def _endpoint(answer=lambda inputs: 200, **keys) -> tuple[VllmEmbedder, _Endpoint]:
    endpoint = _Endpoint(answer)
    return VllmEmbedder(_settings(**keys), client=endpoint), endpoint


def _events(caplog, level, *fields) -> list[tuple]:
    """These fields of each line the embedder logged at this level."""
    lines = [json.loads(r.getMessage()) for r in caplog.records if r.name == "embed" and r.levelno == level]
    return [tuple(line.get(name) for name in fields) for line in lines]


@pytest.fixture
def logged(caplog):
    caplog.set_level(logging.INFO, logger="embed")
    return caplog


@pytest.mark.parametrize(("key", "headers"), [("sk-test-embed", {"Authorization": "Bearer sk-test-embed"}), (None, {})])
def test_vllm_embedder_auth_header_present_only_when_key_set(key, headers):
    embedder, endpoint = _endpoint(embed_api_key=key)
    embedder.dense(["hi"])
    assert endpoint.headers == [headers]


def test_embed_bound_refuses_before_the_post_and_never_truncates():
    """Refused with counts only: the endpoint is never called for the batch (not even its in-bound
    members) and nothing is truncated. The bound counts the query prefix."""
    embedder, endpoint = _endpoint(embed_max_input_chars=50, dense_query_prefix="Q: ")
    with pytest.raises(EmbedInputTooLarge) as caught:
        embedder.dense(["short", "x" * 51, "y" * 60])
    with pytest.raises(EmbedInputTooLarge):
        embedder.dense_query(["q" * 48])
    assert endpoint.posts == []
    assert (caught.value.limit, caught.value.largest, caught.value.count) == (50, 60, 2)
    assert "xxxx" not in str(caught.value), "message carries counts only, never input text"
    # At the bound is accepted and sent byte-identically.
    embedder.dense(["z" * 50])
    embedder.dense_query(["q" * 47])
    assert endpoint.posts == [["z" * 50], ["Q: " + "q" * 47]]


@pytest.mark.parametrize(("keys", "sizes", "requests"), [
    ({"embed_request_max_chars": 1000, "embed_request_max_inputs": 3}, [400, 400, 300, 10, 11, 12, 13],
     [[400, 400], [300, 10, 11], [12, 13]]),  # 1100 characters with the third, then the input cap
    ({"embed_request_max_chars": 1000}, [10, 5000, 11], [[10], [5000], [11]]),  # over the bound: sent alone and whole
    # Defaults: no bound on one input, 48,000 characters and 16 inputs per request; site-sized chunks are ~3,100 characters.
    ({}, [43301], [[43301]]), ({}, [3100] * 128, [[3100] * 15] * 8 + [[3100] * 8]), ({}, [100] * 40, [[100] * 16, [100] * 16, [100] * 8]),
], ids=["both bounds", "one input over the bound", "default input bound", "default characters", "default inputs"])
def test_dense_requests_stay_within_the_char_and_input_bounds_in_order(keys, sizes, requests):
    """The vectors come back aligned to the inputs across request boundaries."""
    embedder, endpoint = _endpoint(**keys)
    texts = [chr(ord("a") + n % 26) * size for n, size in enumerate(sizes)]
    assert embedder.dense(texts) == _vectors(texts)
    assert [[len(t) for t in inputs] for inputs in endpoint.posts] == requests
    assert [t for inputs in endpoint.posts for t in inputs] == texts


@pytest.mark.parametrize(("indexes", "streams"), [
    ([0, 0, 1], 1), ([0, 1], 1), ([0, 1, 2, 2], 1), ([1, 2, 3], 1), ([], 1), ([0, 1], 2)])
def test_a_reply_without_one_vector_per_input_is_refused(indexes, streams):
    """A repeated, missing, surplus or shifted index would store a vector under another text."""
    embedder, _ = _endpoint(lambda inputs: [{"index": i, "embedding": [0.5, 0.5]} for i in indexes],
                            embed_request_max_inputs=3, embed_request_streams=streams)
    with pytest.raises(EmbedReplyMismatch) as caught:
        embedder.dense(["secret one", "two", "three"] * 2)
    assert "secret" not in str(caught.value)


def test_embed_request_diagnostics_log_counts_never_text(logged):
    """A split call logs one INFO summary; a single-request call (an agent query) logs none. A slow one, over half the
    client timeout, warns; so does a gateway-cut one (504), and its error propagates unchanged."""
    embedder, _ = _endpoint(embed_request_max_chars=1000, embed_request_max_inputs=2)
    embedder.dense(["q" * 300, "r" * 300, "s" * 300])
    [(*counts, slowest, elapsed)] = _events(logged, logging.INFO, "action", "requests", "inputs", "chars", "max_request_ms", "elapsed_ms")
    assert counts == ["embed_requests", 2, 3, 900] and 0 <= slowest <= elapsed
    embedder.dense(["one query"])
    assert len(_events(logged, logging.INFO)) == 1 and _events(logged, logging.WARNING) == []

    _endpoint(embed_timeout_s=0.0)[0].dense(["e" * 5])
    with pytest.raises(httpx2.HTTPStatusError):
        _endpoint(lambda inputs: 504)[0].dense(["c" * 40, "d" * 60])
    assert _events(logged, logging.WARNING, "action", "result", "error_type", "status", "inputs", "chars") == [
        ("embed_request", "slow", None, None, 1, 5), ("embed_request", "error", "HTTPStatusError", 504, 2, 100)]
    assert not any(text in logged.text for text in ("qqq", "one query", "eee", "ccc"))


# --- Several requests in flight --------------------------------------------------------------
def _streams(answer=lambda inputs: 200, streams=1) -> tuple[VllmEmbedder, _Endpoint]:
    """One input to a request."""
    return _endpoint(answer, embed_request_max_inputs=1, embed_request_streams=streams)


def test_parallel_dense_requests_return_vectors_in_input_order_whatever_order_they_end(logged):
    """The first request ends only after the second has: the vectors still follow the inputs,
    and the summary names the streams."""
    second_done = threading.Event()

    def answer(inputs):
        if inputs == ["bbb"]:
            second_done.set()
        assert inputs != ["aa"] or second_done.wait(5), "the second request never ran beside the first"
        return 200

    embedder, endpoint = _streams(answer, 2)
    texts = ["aa", "bbb", "c", "dddd", "e"]
    assert embedder.dense(texts) == _vectors(texts)
    assert sorted(endpoint.posts) == [[t] for t in sorted(texts)]
    assert _events(logged, logging.INFO, "action", "requests", "inputs", "streams") == [("embed_requests", 5, 5, 2)]


@pytest.mark.parametrize("streams", [3, None], ids=["three", "the default"])
def test_dense_requests_in_flight_never_exceed_the_streams_setting(streams):
    """Each request waits until three are in flight together: three streams reach exactly
    three; the default sends one at a time, in input order."""
    gate = threading.Barrier(3, timeout=5)
    embedder, endpoint = _streams(lambda inputs: gate.wait() * 0 + 200, 3) if streams else _endpoint(embed_request_max_inputs=1)
    texts = [chr(ord("a") + i) * (i + 1) for i in range(9)]
    assert embedder.dense(texts) == _vectors(texts)
    assert endpoint.most == (streams or 1) and (streams or endpoint.posts == [[t] for t in texts])


def test_a_failed_parallel_request_starts_no_further_group_and_raises_the_first_in_input_order(logged):
    """Three groups in flight all fail, each with its own status, finishing second, first and last
    in input order: the first group's error is raised, neither the first nor the last to finish.
    No fourth group starts, and every failure warns with its shape."""
    second_failed, first_failed = threading.Event(), threading.Event()

    class FirstFailureLogged(logging.Handler):
        def emit(self, record):
            if '"chars": 1,' in record.getMessage():
                first_failed.set()

    def answer(inputs):
        if inputs == ["a"]:
            assert second_failed.wait(5)
            return 502
        if inputs == ["bb"]:
            second_failed.set()
            return 504
        assert inputs == ["ccc"] and first_failed.wait(5)
        return 500

    handler = FirstFailureLogged()
    logging.getLogger("embed").addHandler(handler)
    try:
        embedder, endpoint = _streams(answer, 3)
        with pytest.raises(httpx2.HTTPStatusError) as caught:
            embedder.dense(["a", "bb", "ccc", "dddd"])
    finally:
        logging.getLogger("embed").removeHandler(handler)
    assert caught.value.response.status_code == 502
    assert sorted(endpoint.posts) == [["a"], ["bb"], ["ccc"]]
    assert sorted(_events(logged, logging.WARNING, "status", "chars")) == [(500, 3), (502, 1), (504, 2)]
    assert _events(logged, logging.INFO) == []


# --- A busy endpoint (429) and the ingest that waits for it --------------------------------------
class _StoppedClock:
    """A clock that moves only when a waiting request lets it: step waits, without time
    passing, until that many requests wait, then moves to the earliest end among them."""

    def __init__(self, alone: bool = True) -> None:
        self.now, self.alone, self.slept = 1000.0, alone, []
        self._ends: dict[int, float] = {}
        self._moved = threading.Condition()

    def wait(self, changed, seconds: float) -> None:
        if self.alone:
            self.slept.append(round(seconds, 3))
            self.now += seconds
            return
        with self._moved:
            self._ends[threading.get_ident()] = self.now + seconds
            self._moved.notify_all()
        assert changed.wait(10), "nothing woke this request"
        with self._moved:
            self._ends.pop(threading.get_ident(), None)

    def until(self, waiting: int) -> None:
        with self._moved:
            assert self._moved.wait_for(lambda: len(self._ends) == waiting, 10), self._ends

    def step(self, busy, waiting: int) -> None:
        self.until(waiting)
        with self._moved:
            self.now = min(self._ends.values())
            self._ends.clear()
        with busy._changed:
            busy._changed.notify_all()


def _patient(answer, clock, streams=1) -> tuple[VllmEmbedder, _Endpoint]:
    """The embedder of an ingest on this clock."""
    embedder, endpoint = _streams(answer, streams)
    embedder.busy = EndpointBusy(clock=lambda: clock.now, wait=clock.wait, spread=lambda: 0.0,
                                 today=lambda: parsedate_to_datetime("Thu, 24 Dec 2026 12:00:00 GMT"))
    return embedder, endpoint


@pytest.mark.parametrize(("stated", "waits"), [
    (["7", "Thu, 24 Dec 2026 12:00:12 GMT", "3600", "9" * 5000, "2.5"], [7, 12, 60, 60, 2.5]),
    ([None, "soon", "-5", "0", "1.5.1", "Thu, 24 Dec 2026 11:59:00 GMT", ""], [1, 2, 4, 8, 16, 30, 30]),
], ids=["a usable statement", "none"])
def test_a_busy_endpoint_is_asked_again_after_the_wait_it_states(caplog, stated, waits):
    """The number of seconds or the date, 60 at most; without a usable statement from 1 to 30.
    One line per wait, and the vectors are those of an endpoint that answered at once."""
    answers, clock = list(stated), _StoppedClock()
    embedder, endpoint = _patient(lambda inputs: (429, answers.pop(0)) if answers else 200, clock)
    assert embedder.dense(["secret", "bb"]) == _vectors(["secret", "bb"])
    assert clock.slept == waits and endpoint.posts == [["secret"]] * (len(stated) + 1) + [["bb"]]
    assert _events(caplog, logging.WARNING, "action", "seconds", "count") == [
        ("embed_wait", seconds, n) for n, seconds in enumerate(waits, 1)]
    assert "secret" not in caplog.text and "mock" not in caplog.text


def test_a_request_gives_up_after_five_minutes_and_the_next_ones_fail_at_once_until_one_is_answered(caplog):
    """So an endpoint that refuses for good costs one such wait, not one per document."""
    status, clock = [(429, "60")], _StoppedClock()
    embedder, endpoint = _patient(lambda inputs: status[0], clock)

    def refused():
        with pytest.raises(httpx2.HTTPStatusError) as caught:
            embedder.dense(["a"])
        assert caught.value.response.status_code == 429
        return len(endpoint.posts), clock.slept

    assert refused() == (6, [60] * 5) and refused() == (7, [60] * 5)
    assert _events(caplog, logging.WARNING, "action", "status").count(("embed_request", 429)) == 2
    status[0] = 200
    embedder.dense(["a"])
    status[0] = (429, "60")
    assert refused()[1] == [60] * 10
    assert embedder.busy.totals == {"waits": 10, "seconds": 600.0, "gave_up": 3}


@pytest.mark.parametrize(("status", "waits"), [(429, False), (503, True)])
def test_only_an_ingest_waits_and_only_for_429(status, waits):
    """A question's embedder fails at its first 429, and an ingest's at its first other error."""
    def answer(inputs):
        return status, "1"

    embedder, endpoint = _patient(answer, _StoppedClock()) if waits else _streams(answer)
    with pytest.raises(httpx2.HTTPStatusError):
        embedder.dense_query(["a"])
    assert len(endpoint.posts) == 1


def test_one_refusal_pauses_every_stream_and_one_request_asks_first_afterwards():
    """Two of three requests in flight are refused: no stream sends during the pause, one
    request asks after it, and only its answer lets the others go."""
    three, sent, clock = threading.Barrier(3, timeout=10), [], _StoppedClock(alone=False)

    def answer(inputs):
        first = clock.now not in sent
        sent.append(clock.now)
        if clock.now > 1000.0 and first:
            clock.until(2)  # the others wait for this answer
        if clock.now == 1000.0:
            three.wait()
            if inputs[0] in "ab":
                return 429, "20"
            with embedder.busy._changed:  # answered only after a refusal: d meets the pause
                assert embedder.busy._changed.wait_for(lambda: embedder.busy._until is not None, 10)
        return (429, "30") if clock.now == 1020.0 else 200

    embedder, _ = _patient(answer, clock, streams=3)
    with futures.ThreadPoolExecutor(1) as caller:
        result = caller.submit(embedder.dense, ["a", "b", "c", "d"])
        clock.step(embedder.busy, waiting=3)  # a and b were refused, d was never sent
        clock.step(embedder.busy, waiting=3)  # one of the three asked at 1020 and was refused
        assert result.result(10) == _vectors("abcd")
    assert sent == [1000.0] * 3 + [1020.0] + [1050.0] * 3  # the last two after the first's answer
    assert embedder.busy.totals == {"waits": 2, "seconds": 50.0, "gave_up": 0}


def test_the_others_go_at_once_when_the_first_request_after_a_pause_times_out():
    """They are not left waiting for an answer that never comes, up to their own five minutes."""
    two, sent, clock = threading.Barrier(2, timeout=10), [], _StoppedClock(alone=False)

    def answer(inputs):
        sent.append(clock.now)
        if clock.now == 1000.0:
            two.wait()
            return 429, "20"
        if len(sent) == 3:
            clock.until(1)  # the other waits for this answer
            raise httpx2.ReadTimeout("slow")
        return 200

    embedder, _ = _patient(answer, clock, streams=2)
    with futures.ThreadPoolExecutor(1) as caller:
        result = caller.submit(embedder.dense, ["a", "b"])
        clock.step(embedder.busy, waiting=2)
        with pytest.raises(httpx2.ReadTimeout):
            result.result(15)
    assert sent == [1000.0] * 2 + [1020.0] * 2


def test_one_unlucky_request_does_not_stop_the_next_from_waiting_while_others_are_answered():
    """One request is refused for five minutes while another is answered after every pause: only
    that one fails, and the next still waits after its first 429."""
    refusals, clock = {"a": 99, "b": 1}, _StoppedClock()

    def answer(inputs):
        refusals[inputs[0]] -= 1
        return (429, "60") if refusals[inputs[0]] >= 0 else 200

    def wait(changed, seconds):
        clock.wait(changed, seconds)
        assert embedder.busy.send(lambda: httpx2.Response(200)).status_code == 200

    embedder, _ = _patient(answer, clock)
    embedder.busy._wait = wait
    with pytest.raises(httpx2.HTTPStatusError):
        embedder.dense(["a"])
    assert embedder.dense(["b"]) == _vectors("b")
    assert clock.slept == [60] * 6 and embedder.busy.totals["gave_up"] == 1


@pytest.mark.parametrize("streams", [1, 2])
def test_an_interrupt_ends_the_wait_for_a_busy_endpoint_at_once(monkeypatch, caplog, streams):
    """With one stream the interrupt lands in the wait itself, with two in the caller, whose
    threads wait: neither may hold the process for the rest of the pause."""
    clock = _StoppedClock(alone=False)
    embedder, endpoint = _patient(lambda inputs: (429, "60"), clock, streams)

    def interrupted(*args, **kwargs):
        if streams == 2:
            clock.until(2)
        raise KeyboardInterrupt

    assert embed_mod.wait is futures.wait
    monkeypatch.setattr(*((embedder.busy, "_wait") if streams == 1 else (embed_mod, "wait")), interrupted)
    with pytest.raises(KeyboardInterrupt):
        embedder.dense(["a", "b"])
    assert 1 <= len(endpoint.posts) <= streams  # the second may have met the pause unsent
    ended = [error for action, error in _events(caplog, logging.WARNING, "action", "error_type") if action == "embed_request"]
    assert ended == ["EmbedWaitStopped"] * (streams if streams == 2 else 0)
