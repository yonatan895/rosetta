"""Embedder construction and requests: hash mode (deterministic, offline, CI/dev
only), vLLM dispatch, BM25 query/document encoders and request bounds."""

import math

import pytest

from rosetta.config import HASH_EMBED_DIM, Settings
from rosetta.ingest.embed import build_embedder, hash_dense_embed, hash_sparse_embed
from rosetta.ports import Embedder


def _hash_settings() -> Settings:
    return Settings(embed_mode="hash", _env_file=None)


def test_hash_embedder_is_deterministic_normalized_and_offline():
    text = "the widget torque buffer reached capacity WDG001I"
    vecs = hash_dense_embed(["IEA500I BEFORE IOS IOSCMDS COMMAND REJECTED", "torque the widget"])
    assert len(vecs) == 2
    for v in vecs:
        assert len(v) == HASH_EMBED_DIM
        assert abs(math.sqrt(sum(x * x for x in v)) - 1.0) < 1e-9
    assert hash_dense_embed([text]) == hash_dense_embed([text])
    assert hash_sparse_embed([text]) == hash_sparse_embed([text])
    assert hash_dense_embed(["torque wrench calibration"]) != hash_dense_embed(["mainframe channel subsystem"])
    assert hash_dense_embed([""]) == [[0.0] * HASH_EMBED_DIM]
    idx, vals = hash_sparse_embed(["torque the widget screws; torque specs"])[0]
    assert idx == sorted(idx) and len(idx) == len(vals)
    assert all(0 <= i < (1 << 31) for i in idx)
    assert all(v > 0 for v in vals)
    # Dispatch needs no EMBED_BASE_URL (no network).
    embedder = build_embedder(_hash_settings())
    assert isinstance(embedder, Embedder)
    assert len(embedder.dense(["IEA500I"])[0]) == HASH_EMBED_DIM


def test_vllm_mode_with_base_url_dispatches_to_vllm_embedder_not_hash():
    """Construction needs no network even with embed_base_url set."""
    from rosetta.ingest.embed import HashEmbedder, VllmEmbedder

    s = Settings(embed_mode="vllm", embed_base_url="http://embed.invalid/v1",
                 embed_model="m", dense_dim=1024, _env_file=None)
    embedder = build_embedder(s)
    assert isinstance(embedder, VllmEmbedder)
    assert not isinstance(embedder, HashEmbedder)
    assert isinstance(build_embedder(_hash_settings()), HashEmbedder)


def test_hash_mode_needs_no_dense_dim_and_rejects_vllm_requirement():
    import pytest

    s = Settings(embed_mode="hash", dense_dim=None, _env_file=None)
    assert s.require_dense_dim() == HASH_EMBED_DIM
    with pytest.raises(RuntimeError, match="vLLM-only"):
        s.require_embed()


def test_vllm_embedder_encodes_queries_and_documents_with_their_own_bm25_encoder(monkeypatch):
    """FastEmbed's BM25 document encoder saturates term frequency; a query must use the query
    encoder (each distinct term at weight 1), or a repeated term is weighted like a document's."""
    from types import SimpleNamespace

    import numpy as np

    from rosetta.ingest import embed as embed_mod

    calls: list[tuple[str, list[str]]] = []

    class FakeBm25:
        def embed(self, texts):
            calls.append(("embed", list(texts)))
            return [SimpleNamespace(indices=np.array([7, 9]), values=np.array([1.899, 1.67])) for _ in texts]

        def query_embed(self, queries):
            calls.append(("query_embed", list(queries)))
            return [SimpleNamespace(indices=np.array([7, 9]), values=np.array([1, 1])) for _ in queries]

    monkeypatch.setattr(embed_mod, "_bm25_model", lambda name, cache_dir: FakeBm25())
    embedder = embed_mod.VllmEmbedder(Settings(embed_mode="vllm", _env_file=None))

    assert embedder.sparse(["IEFBR14 abend IEFBR14 abend IF NOT"]) == [([7, 9], [1.899, 1.67])]
    queries = embedder.sparse_query(["IEFBR14 abend IEFBR14 abend IF NOT"])
    assert queries == [([7, 9], [1.0, 1.0])]
    assert all(type(v) is float for _, values in queries for v in values)
    assert calls == [
        ("embed", ["IEFBR14 abend IEFBR14 abend IF_ NOT_"]),  # one word rule on both sides
        ("query_embed", ["IEFBR14 abend IEFBR14 abend IF_ NOT_"]),
    ]
    assert embedder.sparse_query([]) == [] and len(calls) == 2


def test_a_headings_words_are_prepared_like_the_words_of_the_passage_that_carries_them(monkeypatch):
    """The entry of a heading without text goes to the BM25 encoder through the same word rule as the
    passage, so the passage's two word vectors hold the same words, prepared ones included."""
    from types import SimpleNamespace

    import numpy as np

    from rosetta.ingest import embed as embed_mod
    from rosetta.ingest.chunk import Chunk

    read: list[str] = []

    class FakeBm25:
        def embed(self, texts):
            for text in texts:
                read.append(text)
                words = sorted({sum(ord(c) << i for i, c in enumerate(word)) for word in text.split()})
                yield SimpleNamespace(indices=np.array(words), values=np.array([1 / len(words)] * len(words)))

    monkeypatch.setattr(embed_mod, "_bm25_model", lambda name, cache_dir: FakeBm25())
    embedder = embed_mod.VllmEmbedder(Settings(embed_mode="vllm", _env_file=None))
    monkeypatch.setattr(embedder, "dense", lambda texts: [[1.0] for _ in texts])
    chunk = Chunk(chunk_id="c1", doc_id="SITE-1", heading_path="IF a data set is NOT found > Weekly", page_start=1,
                  page_label="", chunk_type="narrative", text="body", message_ids=[], members=[], ordinal=0)
    vectors = embed_mod.embed_batch([chunk], "z/OS", None, "Guide", embedder)
    [lifted] = embed_mod.with_heading_words([chunk], vectors, "z/OS", None, "Guide", embedder)
    heading = "z/OS SITE-1\nGuide\nIF_ a data set dataset  is NOT_ found"
    assert read == [f"{heading} > Weekly\nbody", heading]
    own, stored = vectors[0][1], lifted.heading_words
    assert stored is not None and set(stored[0]) == set(own[0]) and max(stored[1]) > max(own[1])


def test_bm25_text_makes_the_words_the_encoder_would_drop_or_never_match():
    from rosetta.ingest.embed_text import bm25_text

    read = {
        "//S2 IF (S1.RC = 0 AND NOT ABEND) THEN": "//S2 IF_ (S1.RC = 0 AND_ NOT_ ABEND) THEN_",
        "If the step ends, do not go on. NOT_FOUND ANDROID": "If the step ends, do not go on. NOT_FOUND ANDROID",
        "a data set, Data-Sets": "a data set dataset , Data-Sets dataset ",
        "one dataset; DATASETS": "one dataset data set ; DATASETS data set ",
        "metadata set, data setting, data_set, data, set": "metadata set, data setting, data_set, data, set",
        "בPARMLIB של IEASYS00ו": "ב PARMLIB של IEASYS00 ו",
    }
    assert {text: bm25_text(text) for text in read} == read


def test_hash_sparse_query_matches_sparse_so_hash_baselines_hold():
    embedder = build_embedder(_hash_settings())
    text = "torque the widget screws; torque specs"
    assert embedder.sparse_query([text]) == embedder.sparse([text]) == hash_sparse_embed([text])


def _header_capturing_embedder(api_key):
    from types import SimpleNamespace

    from rosetta.ingest.embed import VllmEmbedder

    seen: dict = {}

    class FakeHttp:
        def post(self, url, json, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(
                status_code=200,
                raise_for_status=lambda: None,
                json=lambda: {
                    "data": [{"index": i, "embedding": [0.1] * 8} for i in range(len(json["input"]))]
                },
            )

    settings = Settings(
        embed_mode="vllm",
        embed_base_url="http://mock:8000/v1",
        embed_model="mock-model",
        dense_dim=8,
        embed_api_key=api_key,
        _env_file=None,
    )
    return VllmEmbedder(settings, client=FakeHttp()), seen


def test_vllm_embedder_auth_header_present_only_when_key_set():
    embedder, seen = _header_capturing_embedder("sk-test-embed")
    embedder.dense(["hi"])
    assert seen["headers"] == {"Authorization": "Bearer sk-test-embed"}
    embedder, seen = _header_capturing_embedder(None)
    embedder.dense(["hi"])
    assert seen["headers"] == {}


def _counting_vllm_embedder(**overrides):
    from types import SimpleNamespace

    from rosetta.ingest.embed import VllmEmbedder

    posts: list[list[str]] = []

    class FakeHttp:
        def post(self, url, json, **kwargs):
            posts.append(list(json["input"]))
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "data": [{"index": i, "embedding": [0.1] * 8} for i in range(len(json["input"]))]
                },
            )

    settings = Settings(
        embed_mode="vllm",
        embed_base_url="http://mock:8000/v1",
        embed_model="mock-model",
        dense_dim=8,
        dense_query_prefix="Q: ",
        _env_file=None,
        **overrides,
    )
    return VllmEmbedder(settings, client=FakeHttp()), posts


def test_embed_bound_refuses_before_the_post_and_never_truncates():
    """Refused with counts only: the endpoint is never called for the batch (not even its in-bound
    members) and nothing is truncated. The bound counts the query prefix."""
    import pytest

    from rosetta.ingest.bounds import EmbedInputTooLarge

    embedder, posts = _counting_vllm_embedder(embed_max_input_chars=50)
    with pytest.raises(EmbedInputTooLarge) as caught:
        embedder.dense(["short", "x" * 51, "y" * 60])
    assert posts == []
    assert (caught.value.limit, caught.value.largest, caught.value.count) == (50, 60, 2)
    assert "xxxx" not in str(caught.value), "message carries counts only, never input text"

    # At the bound is accepted and sent byte-identically.
    embedder.dense(["z" * 50])
    assert posts == [["z" * 50]]

    prefixed, qposts = _counting_vllm_embedder(embed_max_input_chars=10)
    prefixed.dense_query(["1234567"])  # "Q: " + 7 chars == 10
    assert qposts == [["Q: 1234567"]]
    with pytest.raises(EmbedInputTooLarge):
        prefixed.dense_query(["12345678"])
    assert len(qposts) == 1


def test_embed_bound_default_is_unbounded_legacy_behaviour():
    embedder, posts = _counting_vllm_embedder()
    embedder.dense(["J" * 43301])
    assert posts == [["J" * 43301]]


def _recording_vllm_embedder(**overrides):
    """Answers with text-derived vectors in reversed index order, so a test proves the caller
    re-sorts by index and keeps results aligned to inputs."""
    from types import SimpleNamespace

    from rosetta.ingest.embed import VllmEmbedder

    posts: list[list[str]] = []

    class FakeHttp:
        def post(self, url, json, **kwargs):
            posts.append(list(json["input"]))
            data = [
                {"index": i, "embedding": [float(len(text)), float(ord(text[0]))]}
                for i, text in enumerate(json["input"])
            ]
            return SimpleNamespace(
                raise_for_status=lambda: None, json=lambda: {"data": data[::-1]}
            )

    settings = Settings(
        embed_mode="vllm",
        embed_base_url="http://mock:8000/v1",
        embed_model="mock-model",
        dense_dim=2,
        _env_file=None,
        **overrides,
    )
    return VllmEmbedder(settings, client=FakeHttp()), posts


def test_dense_requests_stay_within_the_char_and_input_bounds_in_order():
    """The vectors come back aligned to the inputs across request boundaries."""
    embedder, posts = _recording_vllm_embedder(
        embed_request_max_chars=1000, embed_request_max_inputs=3
    )
    texts = ["a" * 400, "b" * 400, "c" * 300, "d" * 10, "e" * 10, "f" * 10, "g" * 10]
    vectors = embedder.dense(texts)
    assert posts == [
        ["a" * 400, "b" * 400],  # + c would be 1100 chars
        ["c" * 300, "d" * 10, "e" * 10],  # the input cap
        ["f" * 10, "g" * 10],
    ]
    assert vectors == [[float(len(t)), float(ord(t[0]))] for t in texts]


@pytest.mark.parametrize("streams", [1, 2])
@pytest.mark.parametrize("indexes", [[0, 0, 1], [0, 1], [0, 1, 2, 2], [1, 2, 3], []])
def test_a_reply_without_one_vector_per_input_is_refused(indexes, streams):
    """A repeated, missing, surplus or shifted index would store a vector under another text."""
    from types import SimpleNamespace

    from rosetta.ingest.embed import EmbedReplyMismatch, VllmEmbedder

    class FakeHttp:
        def post(self, url, json, **kwargs):
            data = [{"index": i, "embedding": [0.5, 0.5]} for i in indexes]
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": data})

    settings = Settings(
        embed_mode="vllm", embed_base_url="http://mock:8000/v1", embed_model="mock-model",
        dense_dim=2, embed_request_max_inputs=3, embed_request_streams=streams, _env_file=None,
    )
    with pytest.raises(EmbedReplyMismatch) as caught:
        VllmEmbedder(settings, client=FakeHttp()).dense(["secret one", "two", "three"] * 2)
    assert "secret" not in str(caught.value)


def test_an_input_over_the_request_char_bound_is_sent_alone_and_whole():
    embedder, posts = _recording_vllm_embedder(
        embed_request_max_chars=1000, embed_request_max_inputs=16
    )
    texts = ["s" * 10, "L" * 5000, "t" * 10]
    vectors = embedder.dense(texts)
    assert posts == [["s" * 10], ["L" * 5000], ["t" * 10]]
    assert vectors == [[10.0, float(ord("s"))], [5000.0, float(ord("L"))], [10.0, float(ord("t"))]]


def test_default_request_bounds_split_a_full_ingest_batch():
    """Defaults: 48,000 chars and 16 inputs per request; site-sized chunks are ~3,100 chars."""
    embedder, posts = _recording_vllm_embedder()
    embedder.dense(["x" * 3100] * 128)
    assert [len(p) for p in posts] == [15] * 8 + [8]
    assert all(sum(map(len, p)) <= 48_000 for p in posts)
    small, small_posts = _recording_vllm_embedder()
    small.dense(["y" * 100] * 40)
    assert [len(p) for p in small_posts] == [16, 16, 8]


def _log_events(caplog, level):
    import json as _json

    return [_json.loads(r.getMessage()) for r in caplog.records
            if r.name == "embed" and r.levelno == level]


def test_embed_request_diagnostics_log_counts_never_text(caplog):
    """A split call logs one INFO summary; a single-request call (an agent query) logs none."""
    import logging

    caplog.set_level(logging.INFO, logger="embed")
    embedder, _posts = _recording_vllm_embedder(
        embed_request_max_chars=1000, embed_request_max_inputs=2
    )
    embedder.dense(["q" * 300, "r" * 300, "s" * 300])
    [summary] = _log_events(caplog, logging.INFO)
    assert {k: summary[k] for k in ("action", "requests", "inputs", "chars")} == {
        "action": "embed_requests", "requests": 2, "inputs": 3, "chars": 900}
    assert summary["max_request_ms"] >= 0 and summary["elapsed_ms"] >= summary["max_request_ms"]
    caplog.clear()
    embedder.dense(["one query"])
    assert _log_events(caplog, logging.INFO) == []
    assert "qqq" not in caplog.text and "one query" not in caplog.text


def test_failed_and_slow_embed_requests_warn_with_shape_and_status(caplog):
    """A gateway-cut request (504) warns, then its error propagates unchanged (no retry); slow
    means over half the client timeout."""
    import logging

    import httpx2
    import pytest

    from rosetta.ingest.embed import VllmEmbedder

    caplog.set_level(logging.INFO, logger="embed")

    class GatewayCut:
        def post(self, url, json, **kwargs):
            return httpx2.Response(504, request=httpx2.Request("POST", url))

    settings = Settings(embed_mode="vllm", embed_base_url="http://mock:8000/v1",
                        embed_model="mock-model", dense_dim=2, _env_file=None)
    with pytest.raises(httpx2.HTTPStatusError):
        VllmEmbedder(settings, client=GatewayCut()).dense(["c" * 40, "d" * 60])
    [event] = _log_events(caplog, logging.WARNING)
    assert {k: event[k] for k in ("action", "result", "error_type", "status", "inputs", "chars")} == {
        "action": "embed_request", "result": "error", "error_type": "HTTPStatusError",
        "status": 504, "inputs": 2, "chars": 100}
    assert "ccc" not in caplog.text

    caplog.clear()
    slow, _posts = _recording_vllm_embedder(embed_timeout_s=0.0)
    slow.dense(["e" * 5])
    [event] = _log_events(caplog, logging.WARNING)
    assert {k: event[k] for k in ("action", "result", "inputs", "chars")} == {
        "action": "embed_request", "result": "slow", "inputs": 1, "chars": 5}

def _streaming_vllm_embedder(post, **overrides):
    """A vLLM embedder over a fake client whose `post(inputs)` decides each response (a status,
    or a status and its Retry-After); the fake records the order requests start in and the most ever in flight at once."""
    import threading

    import httpx2

    from rosetta.ingest.embed import VllmEmbedder

    lock = threading.Lock()
    seen = {"started": [], "in_flight": 0, "max_in_flight": 0}

    class FakeHttp:
        def post(self, url, json, **kwargs):
            inputs = list(json["input"])
            with lock:
                seen["started"].append(inputs)
                seen["in_flight"] += 1
                seen["max_in_flight"] = max(seen["max_in_flight"], seen["in_flight"])
            try:
                status = post(inputs)
            finally:
                with lock:
                    seen["in_flight"] -= 1
            request = httpx2.Request("POST", url)
            if status != 200:
                status, stated = status if isinstance(status, tuple) else (status, None)
                headers = {} if stated is None else {"Retry-After": stated}
                return httpx2.Response(status, request=request, headers=headers)
            return httpx2.Response(200, request=request, json={"data": [
                {"index": i, "embedding": [float(len(t)), float(ord(t[0]))]}
                for i, t in reversed(list(enumerate(inputs)))]})

    settings = Settings(embed_mode="vllm", embed_base_url="http://mock:8000/v1",
                        embed_model="mock-model", dense_dim=2, embed_request_max_inputs=1,
                        _env_file=None, **overrides)
    return VllmEmbedder(settings, client=FakeHttp()), seen


def test_parallel_dense_requests_return_vectors_in_input_order_whatever_order_they_end(caplog):
    """The first request ends only after the second has: the vectors still follow the inputs,
    and the summary names the streams."""
    import logging
    import threading

    caplog.set_level(logging.INFO, logger="embed")
    second_done = threading.Event()

    def post(inputs):
        if inputs == ["aa"]:
            assert second_done.wait(5), "the second request never ran beside the first"
        if inputs == ["bbb"]:
            second_done.set()
        return 200

    embedder, seen = _streaming_vllm_embedder(post, embed_request_streams=2)
    texts = ["aa", "bbb", "c", "dddd", "e"]
    assert embedder.dense(texts) == [[float(len(t)), float(ord(t[0]))] for t in texts]
    assert sorted(seen["started"]) == [[t] for t in sorted(texts)]
    [summary] = _log_events(caplog, logging.INFO)
    assert {k: summary[k] for k in ("action", "requests", "inputs", "streams")} == {
        "action": "embed_requests", "requests": 5, "inputs": 5, "streams": 2}


def test_dense_requests_in_flight_never_exceed_the_streams_setting():
    """Each request waits until three are in flight together: three streams reach exactly
    three; the default sends one at a time, in input order."""
    import threading

    gate = threading.Barrier(3, timeout=5)

    def post(inputs):
        gate.wait()
        return 200

    embedder, seen = _streaming_vllm_embedder(post, embed_request_streams=3)
    texts = [chr(ord("a") + i) * (i + 1) for i in range(9)]
    assert embedder.dense(texts) == [[float(len(t)), float(ord(t[0]))] for t in texts]
    assert seen["max_in_flight"] == 3

    serial, serial_seen = _streaming_vllm_embedder(lambda inputs: 200)
    assert serial.dense(texts) == [[float(len(t)), float(ord(t[0]))] for t in texts]
    assert serial_seen["started"] == [[t] for t in texts]
    assert serial_seen["max_in_flight"] == 1


def test_a_failed_parallel_request_starts_no_further_group_and_raises_the_first_in_input_order(caplog):
    """Three groups in flight all fail, each with its own status, finishing second, first and last
    in input order: the first group's error is raised, neither the first nor the last to finish.
    No fourth group starts, and every failure warns with its shape."""
    import logging
    import threading

    import httpx2
    import pytest

    caplog.set_level(logging.INFO, logger="embed")
    second_failed, first_failed = threading.Event(), threading.Event()

    class FirstFailureLogged(logging.Handler):
        def emit(self, record):
            if '"chars": 1,' in record.getMessage():
                first_failed.set()

    def post(inputs):
        if inputs == ["a"]:
            assert second_failed.wait(5)
            return 502
        if inputs == ["bb"]:
            second_failed.set()
            return 504
        if inputs == ["ccc"]:
            assert first_failed.wait(5)
            return 500
        return 200

    handler = FirstFailureLogged()
    logging.getLogger("embed").addHandler(handler)
    try:
        embedder, seen = _streaming_vllm_embedder(post, embed_request_streams=3)
        with pytest.raises(httpx2.HTTPStatusError) as caught:
            embedder.dense(["a", "bb", "ccc", "dddd"])
    finally:
        logging.getLogger("embed").removeHandler(handler)
    assert caught.value.response.status_code == 502
    assert sorted(seen["started"]) == [["a"], ["bb"], ["ccc"]]
    warnings = _log_events(caplog, logging.WARNING)
    assert sorted((w["status"], w["chars"]) for w in warnings) == [(500, 3), (502, 1), (504, 2)]
    assert _log_events(caplog, logging.INFO) == []


class _StoppedClock:
    """A clock that moves only when a waiting request lets it: `step` waits, without time
    passing, until `waiting` requests wait, then moves to the earliest end among them."""

    def __init__(self, alone: bool = True) -> None:
        import threading

        self.now, self.alone, self.slept = 1000.0, alone, []
        self._ends: dict[int, float] = {}
        self._moved = threading.Condition()

    def wait(self, changed, seconds: float) -> None:
        import threading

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

    def step(self, busy, waiting: int) -> None:
        with self._moved:
            assert self._moved.wait_for(lambda: len(self._ends) == waiting, 10), self._ends
            self.now = min(self._ends.values())
            self._ends.clear()
        with busy._changed:
            busy._changed.notify_all()


_NOON = "Thu, 24 Dec 2026 12:00:00 GMT"


def _patient(embedder, clock):
    from email.utils import parsedate_to_datetime

    from rosetta.ingest.embed_busy import EndpointBusy

    embedder.busy = EndpointBusy(clock=lambda: clock.now, wait=clock.wait, spread=lambda: 0.0,
                                 today=lambda: parsedate_to_datetime(_NOON))
    return embedder


@pytest.mark.parametrize(("stated", "waits"), [
    (["7", "Thu, 24 Dec 2026 12:00:12 GMT", "3600", "9" * 5000, "2.5"], [7, 12, 60, 60, 2.5]),
    ([None, "soon", "-5", "0", "1.5.1", "Thu, 24 Dec 2026 11:59:00 GMT", ""], [1, 2, 4, 8, 16, 30, 30]),
])
def test_a_busy_endpoint_is_asked_again_after_the_wait_it_states(caplog, stated, waits):
    """The number of seconds or the date, 60 at most; without a usable statement from 1 to 30.
    One line per wait, and the vectors are those of an endpoint that answered at once."""
    answers = list(stated)

    def post(inputs):
        return (429, answers.pop(0)) if answers else 200

    clock = _StoppedClock()
    embedder, seen = _streaming_vllm_embedder(post)
    assert _patient(embedder, clock).dense(["secret", "bb"]) == [[6.0, float(ord("s"))], [2.0, float(ord("b"))]]
    assert clock.slept == waits
    assert seen["started"] == [["secret"]] * (len(stated) + 1) + [["bb"]]
    lines = _log_events(caplog, 30)
    assert [(e["action"], e["seconds"], e["count"]) for e in lines] == [
        ("embed_wait", seconds, n) for n, seconds in enumerate(waits, 1)]
    assert "secret" not in caplog.text and "mock" not in caplog.text


def test_a_request_gives_up_after_five_minutes_and_the_next_ones_fail_at_once_until_one_is_answered(caplog):
    """So an endpoint that refuses for good costs one such wait, not one per document."""
    import httpx2

    status = [(429, "60")]
    clock = _StoppedClock()
    embedder, seen = _streaming_vllm_embedder(lambda inputs: status[0])
    _patient(embedder, clock)
    for posts, slept in ((6, [60] * 5), (7, [60] * 5)):
        with pytest.raises(httpx2.HTTPStatusError) as caught:
            embedder.dense(["a"])
        assert caught.value.response.status_code == 429
        assert (len(seen["started"]), clock.slept) == (posts, slept)
    assert [e["status"] for e in _log_events(caplog, 30) if e["action"] == "embed_request"] == [429, 429]
    status[0] = 200
    embedder.dense(["a"])
    status[0] = (429, "60")
    with pytest.raises(httpx2.HTTPStatusError):
        embedder.dense(["a"])
    assert clock.slept == [60] * 10
    assert embedder.busy.totals == {"waits": 10, "seconds": 600.0, "gave_up": 3}


@pytest.mark.parametrize(("status", "waits"), [(429, False), (503, True)])
def test_only_an_ingest_waits_and_only_for_429(status, waits):
    """A question's embedder fails at its first 429, and an ingest's at its first other error."""
    import httpx2

    embedder, seen = _streaming_vllm_embedder(lambda inputs: (status, "1"))
    if waits:
        _patient(embedder, _StoppedClock())
    with pytest.raises(httpx2.HTTPStatusError):
        embedder.dense_query(["a"])
    assert len(seen["started"]) == 1


def test_one_refusal_pauses_every_stream_and_one_request_asks_first_afterwards():
    """Two of three requests in flight are refused: no stream sends during the pause, one
    request asks after it, and only its answer lets the others go."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    three = threading.Barrier(3, timeout=10)
    sent: list[tuple[float, str]] = []

    def post(inputs):
        first = all(at != clock.now for at, _text in sent)
        sent.append((clock.now, inputs[0]))
        if clock.now > 1000.0 and first:
            with clock._moved:
                assert clock._moved.wait_for(lambda: len(clock._ends) == 2, 5), "the others wait for this answer"
        if clock.now == 1000.0:
            three.wait()
            if inputs[0] in "ab":
                return 429, "20"
            with embedder.busy._changed:  # answered only after a refusal: d meets the pause
                assert embedder.busy._changed.wait_for(lambda: embedder.busy._until is not None, 10)
        if clock.now == 1020.0:
            return 429, "30"
        return 200

    clock = _StoppedClock(alone=False)
    embedder, _seen = _streaming_vllm_embedder(post, embed_request_streams=3)
    _patient(embedder, clock)
    with ThreadPoolExecutor(1) as caller:
        result = caller.submit(embedder.dense, ["a", "b", "c", "d"])
        clock.step(embedder.busy, waiting=3)  # a and b were refused, d was never sent
        clock.step(embedder.busy, waiting=3)  # one of the three asked at 1020 and was refused
        assert result.result(10) == [[1.0, float(ord(t))] for t in "abcd"]
    times = [at for at, _text in sent]
    assert times == [1000.0] * 3 + [1020.0] + [1050.0] * 3  # the last two after the first's answer
    assert embedder.busy.totals == {"waits": 2, "seconds": 50.0, "gave_up": 0}


def test_the_others_go_at_once_when_the_first_request_after_a_pause_times_out():
    """They are not left waiting for an answer that never comes, up to their own five minutes."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import httpx2

    two = threading.Barrier(2, timeout=10)
    sent: list[float] = []

    def post(inputs):
        sent.append(clock.now)
        if clock.now == 1000.0:
            two.wait()
            return 429, "20"
        if len(sent) == 3:
            with clock._moved:
                assert clock._moved.wait_for(lambda: len(clock._ends) == 1, 5), "the other waits for this answer"
            raise httpx2.ReadTimeout("slow")
        return 200

    clock = _StoppedClock(alone=False)
    embedder, _seen = _streaming_vllm_embedder(post, embed_request_streams=2)
    _patient(embedder, clock)
    with ThreadPoolExecutor(1) as caller:
        result = caller.submit(embedder.dense, ["a", "b"])
        clock.step(embedder.busy, waiting=2)
        with pytest.raises(httpx2.ReadTimeout):
            result.result(15)
    assert sent == [1000.0] * 2 + [1020.0] * 2


def test_one_unlucky_request_does_not_stop_the_next_from_waiting_while_others_are_answered():
    """One request is refused for five minutes while another is answered after every pause: only
    that one fails, and the next still waits after its first 429."""
    import httpx2

    refusals = {"a": 99, "b": 1}

    def post(inputs):
        refusals[inputs[0]] -= 1
        return (429, "60") if refusals[inputs[0]] >= 0 else 200

    def wait(changed, seconds):
        clock.wait(changed, seconds)
        assert embedder.busy.send(lambda: httpx2.Response(200)).status_code == 200

    clock = _StoppedClock()
    embedder, _seen = _streaming_vllm_embedder(post)
    _patient(embedder, clock).busy._wait = wait
    with pytest.raises(httpx2.HTTPStatusError):
        embedder.dense(["a"])
    assert embedder.dense(["b"]) == [[1.0, float(ord("b"))]]
    assert clock.slept == [60] * 6
    assert embedder.busy.totals["gave_up"] == 1


@pytest.mark.parametrize("streams", [1, 2])
def test_an_interrupt_ends_the_wait_for_a_busy_endpoint_at_once(monkeypatch, caplog, streams):
    """With one stream the interrupt lands in the wait itself, with two in the caller, whose
    threads wait: neither may hold the process for the rest of the pause."""
    from concurrent import futures

    from rosetta.ingest import embed

    clock = _StoppedClock(alone=False)
    embedder, seen = _streaming_vllm_embedder(lambda inputs: (429, "60"), embed_request_streams=streams)
    _patient(embedder, clock)

    def interrupted(*args, **kwargs):
        if streams == 2:
            with clock._moved:
                assert clock._moved.wait_for(lambda: len(clock._ends) == 2, 10)
        raise KeyboardInterrupt

    if streams == 1:
        monkeypatch.setattr(embedder.busy, "_wait", interrupted)
    else:
        assert embed.wait is futures.wait
        monkeypatch.setattr(embed, "wait", interrupted)
    with pytest.raises(KeyboardInterrupt):
        embedder.dense(["a", "b"])
    assert 1 <= len(seen["started"]) <= streams  # the second may have met the pause unsent
    ended = [e["error_type"] for e in _log_events(caplog, 30) if e["action"] == "embed_request"]
    assert ended == ["EmbedWaitStopped"] * (streams if streams == 2 else 0)

