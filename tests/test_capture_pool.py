"""Hermetic tests for scripts/capture_pool.py with the shared Qdrant/embedder fakes;
``record_to_rows`` rows must carry the exact shapes ``replay_pool`` requires.
"""

import hashlib
import json
import time

import pytest
from scripts.capture_pool import (
    CE_DEPTH_MAX,
    MAX_CAPTURE_DEPTH,
    capture_query,
    legs_to_record,
    main,
    record_to_rows,
    replay_pool,
)

from tests.conftest import FakeEmbedder, FakeQdrant, MockReranker
from tests.helpers_eval_local import EvalRepo
from tests.helpers_eval_local import eval_settings as _settings
from tests.helpers_eval_local import point as _spoint


def _cpoint(pid, doc, page, ctype):
    return _spoint(pid, doc, page_label=page, chunk_type=ctype, page_start=5)


def _legs():
    dense = [_cpoint("p1", "D1", "1", "narrative"), _cpoint("p2", "D2", "2", "table")]
    sparse = [_cpoint("p2", "D2", "2", "table"), _cpoint("p3", "D3", "3", "syntax")]
    return [{"effective_text": "sizing lookaside", "filter_fallback": False, "dense": dense, "sparse": sparse}]


def test_legs_to_record_shape():
    record = legs_to_record("sizing lookaside", "nl", _legs(), {"p1": 0.9}, {"collection": "c"})
    assert record["query"] == "sizing lookaside"
    assert record["query_kind"] == "nl"
    assert record["legs"] == [
        {
            "effective_text": "sizing lookaside",
            "filter_fallback": False,
            "dense": ["p1", "p2"],
            "sparse": ["p2", "p3"],
        }
    ]
    assert record["chunks"]["p2"] == {"doc_id": "D2", "page": "2", "chunk_type": "table", "page_start": 5}
    assert record["ce"] == {"p1": 0.9}
    assert record["_meta"] == {"collection": "c"}


@pytest.mark.parametrize(("query", "legs", "ce", "exc"), [
    ("q", "legs", {"p1": float("nan")}, (ValueError, TypeError)),  # CE must be finite
    ("q", "legs", {"p1": "high"}, (ValueError, TypeError)),
    ("q", [], {}, ValueError),
    ("q", [{"dense": "nope", "sparse": []}], {}, TypeError),
    ("", "legs", {}, ValueError),
])
def test_legs_to_record_rejects_invalid_input(query, legs, ce, exc):
    with pytest.raises(exc):
        legs_to_record(query, "nl", _legs() if legs == "legs" else legs, ce, {})


def test_record_to_rows_round_trip():
    record = legs_to_record("sizing lookaside", "nl", _legs(), {"p1": 0.9, "p2": 0.1}, {})
    rows = record_to_rows(record)
    by_id = {row["id"]: row for row in rows}
    assert [row["id"] for row in rows] == ["p1", "p2", "p3"]
    assert by_id["p1"]["dense_rank"] == 0
    assert by_id["p1"]["sparse_rank"] is None
    assert by_id["p2"] == {
        "id": "p2",
        "doc_id": "D2",
        "page": "2",
        "chunk_type": "table",
        "page_start": 5,
        "dense_rank": 1,
        "sparse_rank": 0,
        "ce": 0.1,
    }
    assert by_id["p3"]["sparse_rank"] == 1
    assert by_id["p3"]["ce"] is None
    # Replay-contract shape: unique dense ranks 0..n-1 in leg order.
    dense_ranks = sorted(row["dense_rank"] for row in rows if row["dense_rank"] is not None)
    assert dense_ranks == [0, 1]


def test_record_to_rows_rejects_unknown_chunk():
    record = legs_to_record("q", "nl", _legs(), {}, {})
    record["legs"][0]["dense"].append("ghost")
    with pytest.raises(ValueError):
        record_to_rows(record)


@pytest.mark.parametrize(
    "record",
    [
        "not-a-dict",
        {"legs": []},
        {"legs": [{"dense": [], "sparse": []}]},
    ],
)
def test_record_to_rows_rejects_bad_record(record):
    with pytest.raises((ValueError, TypeError)):
        record_to_rows(record)


@pytest.mark.parametrize("kwargs", [{"leg": 2}, {"max_rank": 0}, {"max_rank": True}])
def test_record_to_rows_refuses_out_of_range_leg_and_max_rank(kwargs):
    record = legs_to_record("q", "nl", _legs(), {}, {})
    with pytest.raises(ValueError):
        record_to_rows(record, **kwargs)
    assert [row["id"] for row in record_to_rows(record, max_rank=1)] == ["p1", "p2"]


def test_capture_query_nl_kind_with_fake_legs():
    dense = [_cpoint("p1", "D1", "1", "narrative")]
    sparse = [_cpoint("p1", "D1", "1", "narrative")]
    fake = FakeQdrant(dense=dense, sparse=sparse)
    record = capture_query(fake, FakeEmbedder(), "mainframe_manuals", "sizing lookaside", _settings())
    assert record["query"] == "sizing lookaside"
    assert record["query_kind"] == "nl"
    assert len(record["legs"]) == 1
    assert record["legs"][0]["dense"] == ["p1"]
    assert record["legs"][0]["sparse"] == ["p1"]
    assert record["legs"][0]["filter_fallback"] is False
    assert record["chunks"]["p1"]["doc_id"] == "D1"
    assert record["ce"] == {}
    assert record["_meta"]["collection"] == "mainframe_manuals"
    assert record["_meta"]["ce_scored"] is False


def test_capture_query_identifier_kind_bypasses_ce():
    dense = [_cpoint("p1", "D1", "1", "message")]
    fake = FakeQdrant(dense=dense, sparse=[])
    reranker = MockReranker()
    record = capture_query(
        fake,
        FakeEmbedder(),
        "mainframe_manuals",
        "what does IEA500I mean",
        _settings(),
        score_ce=True,
        reranker=reranker,
    )
    assert record["query_kind"] == "identifier"
    assert record["ce"] == {}
    assert record["_meta"]["ce_scored"] is False
    assert reranker.call_count == 0


def test_capture_query_explicit_reranker_scores_nl_pool():
    dense = [_cpoint("p1", "D1", "1", "narrative")]
    fake = FakeQdrant(dense=dense, sparse=[])
    reranker = MockReranker()
    record = capture_query(
        fake,
        FakeEmbedder(),
        "mainframe_manuals",
        "sizing lookaside",
        _settings(),
        score_ce=True,
        reranker=reranker,
    )
    assert reranker.call_count == 1
    assert record["ce"] == {"p1": 0.5}
    assert record["_meta"]["ce_scored"] is True


def test_capture_query_depth_records_deeper_never_shallower():
    point = _cpoint("p1", "D1", "1", "narrative")
    deep = FakeQdrant(dense=[point], sparse=[point])
    record = capture_query(deep, FakeEmbedder(), "mainframe_manuals", "sizing lookaside", _settings(),
                           depth=MAX_CAPTURE_DEPTH)
    assert {req.limit for req in deep.batch_requests} == {MAX_CAPTURE_DEPTH}
    assert record["_meta"]["depth"] == MAX_CAPTURE_DEPTH
    shallow = FakeQdrant(dense=[point], sparse=[point])
    record = capture_query(shallow, FakeEmbedder(), "mainframe_manuals", "sizing lookaside", _settings(), depth=1)
    # Production prefetch for the non-rerank path (query.PREFETCH_LIMIT) is the floor.
    assert {req.limit for req in shallow.batch_requests} == {40}
    assert record["_meta"]["depth"] == 40
    assert record["_meta"]["ce_depth"] is None


def test_capture_query_floor_is_the_shells_retrieve_prefetch_limit(monkeypatch):
    # The capture reads the keys from its own shell: a pool captured for a deeper prefetch, or from the
    # word vector with the headings' words, says so.
    monkeypatch.setenv("RETRIEVE_PREFETCH_LIMIT", "64")
    point = _cpoint("p1", "D1", "1", "narrative")
    for enabled, vector in (("false", "bm25"), ("true", "bm25_headings")):
        monkeypatch.setenv("RETRIEVE_HEADING_ENTRIES_ENABLED", enabled)
        fake = FakeQdrant(dense=[point], sparse=[point])
        record = capture_query(fake, FakeEmbedder(), "mainframe_manuals", "sizing lookaside", _settings(), depth=1)
        assert ({req.limit for req in fake.batch_requests}, record["_meta"]["depth"]) == ({64}, 64)
        assert [req.using for req in fake.batch_requests] == ["dense", vector]
        assert record["_meta"]["heading_entries"] is (enabled == "true")


def test_capture_query_ce_scores_stop_at_ce_depth_per_leg():
    dense = [_cpoint(f"d{i}", "D1", str(i), "narrative") for i in range(CE_DEPTH_MAX + 20)]
    sparse = [_cpoint(f"s{i}", "D2", str(i), "narrative") for i in range(CE_DEPTH_MAX + 20)]
    reranker = MockReranker()
    record = capture_query(FakeQdrant(dense=dense, sparse=sparse), FakeEmbedder(), "mainframe_manuals",
                           "sizing lookaside", _settings(), reranker=reranker, depth=MAX_CAPTURE_DEPTH)
    expected = {f"d{i}" for i in range(CE_DEPTH_MAX)} | {f"s{i}" for i in range(CE_DEPTH_MAX)}
    assert set(record["ce"]) == expected
    assert len(record["legs"][0]["dense"]) == CE_DEPTH_MAX + 20  # ranks are still recorded deeper
    assert record["_meta"]["ce_depth"] == CE_DEPTH_MAX
    # The deepest pool replay can rerank is the deepest one a deployment can: the Setting's ceiling.
    assert _settings(rerank_candidates=CE_DEPTH_MAX).rerank_candidates == MAX_CAPTURE_DEPTH == CE_DEPTH_MAX
    with pytest.raises(ValueError, match="rerank_candidates"):
        _settings(rerank_candidates=CE_DEPTH_MAX + 1)


def test_record_to_rows_headings_replace_placeholder_and_refuse_gaps():
    record = legs_to_record("q", "nl", _legs(), {}, {})
    headings = {"p1": "Book > Section A", "p2": "Book > Table B", "p3": ""}
    rows = record_to_rows(record, headings=headings)
    assert [r["heading"] for r in rows] == ["Book > Section A", "Book > Table B", ""]
    dense, _sparse, _ce = replay_pool(rows)
    assert [p.payload["heading_path"] for p in dense] == ["Book > Section A", "Book > Table B"]
    with pytest.raises(ValueError, match="missing from the heading join"):
        record_to_rows(record, headings={"p1": "x"})
    placeholder, _, _ = replay_pool(record_to_rows(record))
    assert placeholder[0].payload["heading_path"] == "Replay > p1"


def test_legs_to_record_keeps_physical_page_for_diversification():
    labelled = _cpoint("p1", "D1", "", "narrative")
    labelled = labelled.model_copy(update={"payload": {**labelled.payload, "page_start": 41}})
    legacy = _cpoint("p2", "D1", "", "narrative")
    legacy = legacy.model_copy(update={"payload": {k: v for k, v in legacy.payload.items() if k != "page_start"}})
    record = legs_to_record("q", "nl", [{"effective_text": "q", "dense": [labelled, legacy], "sparse": []}], {}, {})
    assert record["chunks"]["p1"]["page_start"] == 41
    assert "page_start" not in record["chunks"]["p2"]
    rows = record_to_rows(record)
    assert [r["page_start"] for r in rows] == [41, None]
    dense, _, _ = replay_pool(rows)
    assert dense[0].payload["page_start"] == 41 and "page_start" not in dense[1].payload
    with pytest.raises(ValueError, match="page_start"):
        replay_pool([{**rows[0], "page_start": -1}])


@pytest.mark.parametrize("depth", [str(MAX_CAPTURE_DEPTH + 1)])
def test_capture_cli_refuses_out_of_range_depth(tmp_path, depth):
    with pytest.raises(SystemExit) as exc:
        main(["--golden", "g.jsonl", "--out", str(tmp_path / "o.jsonl"), "--depth", depth])
    assert exc.value.code == 2
    assert not (tmp_path / "o.jsonl").exists()


@pytest.fixture
def stores(monkeypatch):
    """The stores that a run opened. Only the settings, the store and the embedder are fakes."""
    import qdrant_client

    from rosetta import config
    from rosetta.ingest import embed

    opened = []
    point = _spoint("synthetic-id", "original-doc", page_label="7", chunk_type="prose", text="PRIVATE-TEXT-SENTINEL")

    def store(**kwargs):
        opened.append(kwargs)
        return FakeQdrant(dense=[point], sparse=[point])

    monkeypatch.setattr(config, "load_settings", lambda: _settings(rerank_enabled=False))
    monkeypatch.setattr(qdrant_client, "QdrantClient", store)
    monkeypatch.setattr(embed, "build_embedder", lambda settings: FakeEmbedder())
    return opened


@pytest.fixture
def in_process_capture(tmp_path, monkeypatch, stores):
    """Run the real ``main`` with the shared Qdrant/embedder fakes, without Task."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VENUE", "dev")
    golden = tmp_path / "golden.jsonl"
    golden.write_text("\n".join([
        json.dumps({"query": "first question"}), "  ",
        json.dumps({"query": "second question"}), json.dumps({"query": "third question"}),
    ]) + "\n")
    return tmp_path, golden


def test_capture_bundle_dir_defaults_golden_and_output_name_and_honors_max_queries(in_process_capture, monkeypatch, capsys):
    from scripts import capture_pool

    root, golden = in_process_capture
    monkeypatch.setattr(capture_pool.time, "strftime", lambda fmt: "20260102")
    monkeypatch.setattr(capture_pool, "DEV_GOLDEN_PATH", golden)
    assert main(["--bundle-dir", "new-bundle", "--max-queries", "2"]) == 0
    output = root / "new-bundle" / "pools-20260102.jsonl"
    records = [json.loads(line) for line in output.read_text().splitlines()]
    assert [r["query"] for r in records] == ["first question", "second question"]
    summary = json.loads(capsys.readouterr().out)
    assert summary["queries"] == 2 and summary["failures"] == 0


def test_capture_records_failed_query_as_error_row_exits_nonzero_and_next_run_succeeds(
        in_process_capture, monkeypatch, capsys):
    from scripts import capture_pool

    root, golden = in_process_capture
    real = capture_pool.capture_query

    def flaky(client, embedder, collection, query, *args, **kwargs):
        if query == "second question":
            raise RuntimeError("upstream unavailable " + "x" * 400)
        return real(client, embedder, collection, query, *args, **kwargs)

    out = root / "pools.jsonl"
    monkeypatch.setattr(capture_pool, "capture_query", flaky)
    assert main(["--golden", str(golden), "--out", str(out)]) == 1
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [r["query"] for r in rows] == ["first question", "second question", "third question"]
    assert "legs" in rows[0] and "legs" in rows[2]
    assert rows[1].keys() == {"query", "error"} and len(rows[1]["error"]) == 200
    assert json.loads(capsys.readouterr().out)["failures"] == 1
    monkeypatch.setattr(capture_pool, "capture_query", real)
    assert main(["--golden", str(golden), "--out", str(out)]) == 0
    assert all("legs" in json.loads(line) for line in out.read_text().splitlines())


@pytest.fixture
def capture_repo(tmp_path, stores):
    """Actual Task, command line and serializer."""
    (tmp_path / "evals").mkdir()
    (tmp_path / "evals/golden.jsonl").write_text(json.dumps({"query": "Original default question"}) + "\n")
    (tmp_path / "custom אב;$(touch SENTINEL).jsonl").write_text(json.dumps({"query": "Original override question אב;$(touch SENTINEL)"}) + "\n")
    return EvalRepo(tmp_path, "capture_pool.py")


def _assert_capture(path, query):
    content = path.read_text()
    records = [json.loads(line) for line in content.splitlines()]
    assert len(records) == 1
    record = records[0]
    assert record["query"] == query
    assert record["legs"][0]["dense"] == record["legs"][0]["sparse"] == ["synthetic-id"]
    assert record["chunks"] == {"synthetic-id": {"doc_id": "original-doc", "page": "7", "chunk_type": "prose"}}
    assert record["ce"] == {}
    assert "PRIVATE-TEXT-SENTINEL" not in content
    dense, sparse, ce = replay_pool(record_to_rows(record))
    assert [p.id for p in dense] == [p.id for p in sparse] == ["synthetic-id"]
    assert ce == {"synthetic-id": None}


@pytest.mark.parametrize("args,ambient,override", [
    ([], {}, False),
    (["GOLDEN=custom אב;$(touch SENTINEL).jsonl", "OUT=chosen אב;$(touch SENTINEL).jsonl"],
     {"GOLDEN": "missing.jsonl", "OUT": "wrong.jsonl"}, True),
])
def test_task_capture_defaults_and_overrides(capture_repo, args, ambient, override):
    root, before = capture_repo.root, time.strftime("%Y%m%d")
    bundle = "bundle אב;$(touch SENTINEL)"
    proc = capture_repo.task("capture-pool", *args, f"BUNDLE_DIR={bundle}", ambient=ambient)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    if override:
        output = root / "chosen אב;$(touch SENTINEL).jsonl"
    else:
        output, = (root / bundle).glob("pools-*.jsonl")
        assert output.name in {f"pools-{day}.jsonl" for day in (before, time.strftime("%Y%m%d"))}
    _assert_capture(output, "Original override question אב;$(touch SENTINEL)" if override else "Original default question")
    assert not (root / "wrong.jsonl").exists()
    assert not (root / "SENTINEL").exists()


def test_task_capture_holdout_refusal_and_recovery(capture_repo, stores):
    root = capture_repo.root
    holdout = root / "evals/holdout.jsonl"
    original = (json.dumps({"query": "Original protected question"}) + "\n").encode()
    holdout.write_bytes(original)
    holdout.with_suffix(".jsonl.sha256").write_text(hashlib.sha256(original).hexdigest() + "  holdout.jsonl\n")
    output = root / "capture.jsonl"

    def run(venue):
        stores.clear()
        return capture_repo.task("capture-pool", "GOLDEN=evals/holdout.jsonl", "OUT=capture.jsonl", f"VENUE={venue}")

    good = run("rc")
    assert good.returncode == 0, good.stderr
    assert stores
    _assert_capture(output, "Original protected question")
    good_bytes = output.read_bytes()
    for venue, content in (("dev", original), ("rc", original * 2)):  # rows that read well, but not the pinned ones
        holdout.write_bytes(content)
        assert run(venue).returncode != 0
        assert not stores
        assert output.read_bytes() == good_bytes
        holdout.write_bytes(original)
        recovered = run("rc")
        assert recovered.returncode == 0, recovered.stderr
        _assert_capture(output, "Original protected question")


def test_capture_explicit_cli_and_empty_inputs(capture_repo):
    def cli(*args):
        return capture_repo.python("scripts/capture_pool.py", *args)

    proc = cli("--golden", "evals/golden.jsonl", "--out", "explicit.jsonl")
    assert proc.returncode == 0, proc.stderr
    _assert_capture(capture_repo.root / "explicit.jsonl", "Original default question")
    for args in ([], ["--golden", "evals/golden.jsonl"], ["--out", "explicit.jsonl"],
                 ["--golden", "", "--out", "explicit.jsonl"],
                 ["--golden", "evals/golden.jsonl", "--out", ""]):
        assert cli(*args).returncode != 0
    assert capture_repo.task("capture-pool", "BUNDLE_DIR=").returncode != 0


def test_capture_retry_records_the_pool_search_prefetches():
    """An empty exact code lookup retries under a scope-keeping filter; capture records that
    pool, never an unfiltered one."""
    from types import SimpleNamespace

    from qdrant_client.local.payload_filters import check_filter

    from rosetta.retrieve.query import search
    from tests.fakes import batch_via_query_points

    points = []
    for pid, codes in (("missing", None), ("wrong", ["IEC070I"])):
        point = _cpoint(pid, f"DOC-{pid}", "1", "message")
        point.payload.pop("message_ids", None)
        if codes is not None:
            point.payload["message_ids"] = codes
        points.append(point)

    class FilterClient:
        def query_points(self, collection, query, using, limit, query_filter, **_):
            eligible = [p for p in points if query_filter is None
                        or check_filter(query_filter, p.payload, p.id, {})]
            return SimpleNamespace(points=eligible[:limit])

        query_batch_points = batch_via_query_points

    query = "What does IEC072I report?"
    record = capture_query(FilterClient(), FakeEmbedder(), "mainframe_manuals", query, _settings())
    recorded = {pid for leg in record["legs"] for pid in leg["dense"] + leg["sparse"]}
    assert record["legs"][0]["filter_fallback"] is True
    assert recorded == {"missing"}, "the known-wrong sibling never enters the recorded pool"
    hits, _, _ = search(FilterClient(), FakeEmbedder(), "mainframe_manuals", query, limit=8)
    assert {h.chunk_id for h in hits} == recorded


def test_current_behaviour_capture_truncates_previous_pool_on_open(in_process_capture, tmp_path, monkeypatch):
    """Pins current behaviour: --out opens in "w" mode before any query, so a run failing on
    its first query has already destroyed the previous pool."""
    from scripts import capture_pool

    _, golden = in_process_capture
    out = tmp_path / "pool.jsonl"
    previous = [
        {"query": "earlier capture A", "legs": [], "outcome": {}, "notes": None},
        {"query": "earlier capture B", "legs": [], "outcome": {}, "notes": None},
    ]
    out.write_text("".join(json.dumps(row) + "\n" for row in previous), encoding="utf-8")

    pool_during_first_query: list[str] = []
    real = capture_pool.capture_query

    def fail_first_query(client, embedder, collection, query, *args, **kwargs):
        if query != "first question":
            return real(client, embedder, collection, query, *args, **kwargs)
        # Mid-query: a capture opening --out after the loop (or renaming over it) keeps the old pool.
        pool_during_first_query.append(out.read_text(encoding="utf-8"))
        raise RuntimeError("capture leg blew up on the first query")

    monkeypatch.setattr(capture_pool, "capture_query", fail_first_query)

    # main() catches the per-query error, writes an error row, and returns 1.
    assert main(["--golden", str(golden), "--out", str(out)]) == 1

    assert len(pool_during_first_query) == 1
    assert not any("earlier capture" in line for line in pool_during_first_query[0].splitlines()), (
        "the previous pool survived while the first query ran: --out no longer truncates on open; update this pin"
    )

    survivors = out.read_text(encoding="utf-8").splitlines()
    assert not any("earlier capture" in line for line in survivors), (
        "capture now preserves the previous pool across a failed run; update this pin"
    )
    recorded = [json.loads(line) for line in survivors]
    assert {row["query"] for row in recorded} == {
        "first question",
        "second question",
        "third question",
    }, "the aborted run still replaces the pool with its own rows"


def _generated_golden(path):
    """A promoted (reviewed) generated row: readable as gold, question derived from manual text."""
    path.write_text(json.dumps({
        "id": "GEN-1", "query": "first question", "expected_doc_ids": ["D1"],
        "query_class": "diagnostic", "source": "Generated", "status": "adjudicated",
        "reviewers": ["alice"], "reviewed_by": "alice", "reviewed_at": "2026-11-27",
        "gold_chunk_ids": ["p1"],
    }) + "\n", encoding="utf-8")
    return path


def test_capture_of_a_generated_set_refuses_a_pool_path_inside_a_git_work_tree(
        in_process_capture, stores, monkeypatch, capsys):
    """Pools hold every query's text, so a generated set's pool is private:
    refused inside a work tree before any client starts, and never an overwrite."""
    from rosetta.eval.datasets import GENERATED_REPORT_OUTPUT_REFUSAL

    root, _ = in_process_capture
    golden = _generated_golden(root / "promoted.jsonl")
    checkout = root / "checkout"
    (checkout / ".git").mkdir(parents=True)
    in_tree = checkout / "pools.jsonl"
    assert main(["--golden", str(golden), "--out", str(in_tree)]) == 2
    existing = root / "existing.jsonl"
    existing.write_text("earlier\n", encoding="utf-8")
    assert main(["--golden", str(golden), "--out", str(existing)]) == 2
    # A generated row past --max-queries still makes the set generated; an
    # unreadable line there is not parsed for its query.
    mixed = root / "mixed.jsonl"
    mixed.write_text(
        json.dumps({"query": "hand-written question"}) + "\n" + golden.read_text(encoding="utf-8")
        + "not json\n", encoding="utf-8")
    assert main(["--golden", str(mixed), "--out", str(in_tree), "--max-queries", "1"]) == 2
    monkeypatch.chdir(checkout)
    assert main(["--golden", str(golden), "--bundle-dir", "bundle"]) == 2
    captured = capsys.readouterr()
    assert captured.err.splitlines() == [GENERATED_REPORT_OUTPUT_REFUSAL] * 4
    assert "first question" not in captured.out + captured.err
    assert not in_tree.exists() and not (checkout / "bundle").exists()
    assert existing.read_text(encoding="utf-8") == "earlier\n"
    assert stores == []


def test_capture_of_a_generated_set_writes_a_new_private_pool_and_hand_written_sets_are_unchanged(
        in_process_capture, capsys):
    import os
    import stat

    root, hand_written = in_process_capture
    golden = _generated_golden(root / "promoted.jsonl")
    out = root / "pools-generated.jsonl"
    previous = os.umask(0o022)
    try:
        assert main(["--golden", str(golden), "--out", str(out)]) == 0
        plain = root / "pools-plain.jsonl"
        plain.write_text("earlier\n", encoding="utf-8")
        assert main(["--golden", str(hand_written), "--out", str(plain)]) == 0
    finally:
        os.umask(previous)
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    records = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [r["query"] for r in records] == ["first question"] and "legs" in records[0]
    # A hand-written set keeps its path rules: overwrite allowed, default mode.
    assert len(plain.read_text(encoding="utf-8").splitlines()) == 3
    assert stat.S_IMODE(plain.stat().st_mode) == 0o644
    capsys.readouterr()
