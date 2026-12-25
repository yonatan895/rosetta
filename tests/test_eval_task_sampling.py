"""Task -> actual evaluator sampling/repeat loops; synthetic runtime boundaries.

The dependency-free runner suite proves transport. These prepared-owner tests
prove the measured rows, repeats and verdict after parsing that transport.
"""
import json
from types import SimpleNamespace

import fastapi.testclient
import pytest
import qdrant_client

import rosetta.agent.app  # noqa: F401 (here, not in the environment of a run)
from rosetta import config, manifest
from rosetta.agent import answer
from rosetta.agent.serving import ServingGeneration
from rosetta.eval import answer_tier, answers, chat
from rosetta.eval.judge_evidence import JUDGE_EVIDENCE_RULE
from rosetta.ingest import embed
from rosetta.retrieve import rerank
from tests.helpers_eval_local import EvalRepo, hit


@pytest.fixture
def sampling(tmp_path, monkeypatch):
    """The repository of a run, and what the evaluators ask of the agent, the judge and the search."""
    calls = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def close(self):
            pass

        def post(self, path, json):
            assert path == "/v1/search"
            found = {"hits": [{"cite": "Original p. 1", "doc_id": "A", "text": "Original evidence"}]}
            return SimpleNamespace(status_code=200, json=lambda: found)

        def chat(self, messages, **kwargs):
            label = "entailed" if "entailed" in messages[0].content else "relevant"
            calls.append(("judge", label))
            return SimpleNamespace(content=json.dumps({"label": label}))

    def settings():
        return config.Settings(_env_file=None, qdrant_collection="synthetic", llm_model_reasoning="fixture-model")

    def run_query(client, entry, *args, **kwargs):
        calls.append(("answer", entry["id"]))
        return dict(entry, path="llm", verdict="pass", answer="Original evidence [1]",
                    citations=["[1] Original p. 1"], request_id=entry["id"], failures=[], warns=[])

    def search(client, embedder, collection, query, **kwargs):
        calls.append(("chat-search", query))
        return [hit("row", "A", text="Original evidence")], "nl", {}

    for owner, name, value in (
            (config, "load_settings", settings), (answers, "load_settings", settings), (chat, "load_settings", settings),
            (manifest, "write_run_manifest", lambda *a, **k: {"git_sha": "synthetic"}),
            (chat, "write_run_manifest", lambda *a, **k: None),
            (fastapi.testclient, "TestClient", Client), (answer, "HttpxLLMClient", Client),
            (qdrant_client, "QdrantClient", Client), (embed, "build_embedder", lambda settings: None),
            (rerank, "build_reranker", lambda settings: None), (chat, "retrieve_search", search),
            (chat, "serving_generation", lambda c, s: ServingGeneration(s.qdrant_collection, "compatible")),
            (answers, "run_query", run_query), (answer_tier, "run_query", run_query)):
        monkeypatch.setattr(owner, name, value)
    evals = tmp_path / "evals"
    evals.mkdir()
    # Reverse input order distinguishes sampling from simply taking the file head.
    entries = [{"id": f"{prefix}{i:02d}", "query": f"Original {prefix}{i:02d} אב;$(touch SENTINEL)",
                "query_class": cls, "expected_behavior": "answer", "expected_doc_ids": ["A"],
                "syntax_pattern": "Original"}
               for prefix, cls in (("s", "syntax"), ("t", "table")) for i in range(15)]
    (evals / "golden.jsonl").write_text("".join(json.dumps(e) + "\n" for e in reversed(entries)))
    metrics = {"grounded_rate": 1, "citation_precision": 1, "citation_recall": 1,
               "truncation_rate": 0, "syntax_compliance": 1, "faithfulness.entailed": 1,
               "faithfulness.contradiction": 0, "relevance.relevant": 1, "relevance.irrelevant": 0}
    (evals / "harness-l4-thresholds.json").write_text(json.dumps({"_meta": {
        "venue": "synthetic", "embed_mode": "hash", "llm_model_reasoning": "fixture-model", "tolerance": 0.15,
        # Recorded under the run's evidence rule, so faithfulness is compared.
        "judge_evidence_rule": JUDGE_EVIDENCE_RULE},
        "metrics": metrics}))
    return EvalRepo(tmp_path, "harness_l2.py", "harness_l4.py"), calls


_DEFAULT = ([], {}, None, 3)
_EMPTY_ARGS = (["N=", "REPEATS="], {"N": "5", "REPEATS": "2"}, None, 3)
_ARGS_WIN = (["N=5", "REPEATS=2"], {"N": "1", "REPEATS": "1"}, 5, 2)
_AMBIENT = ([], {"N": "3", "REPEATS": "1"}, 3, 1)


@pytest.mark.parametrize("operation,args,ambient,count,repeats", [
    *[("answers", *c) for c in (_DEFAULT, _EMPTY_ARGS, _ARGS_WIN, _AMBIENT)],
    *[("harness:l4", *c) for c in (_DEFAULT, _EMPTY_ARGS, _ARGS_WIN, _AMBIENT)],
    *[(op, *_ARGS_WIN) for op in ("chat", "harness:l2", "harness:l4-record")],
])
def test_task_sampling_and_repeat_counts(sampling, operation, args, ambient, count, repeats):
    repo, calls = sampling
    reference = repo.root / "evals/harness-l4-thresholds.json"
    before = reference.read_bytes()
    output = "reports אב;$(touch SENTINEL)"
    proc = repo.task(operation, *args, f"BUNDLE_DIR={output}", ambient=ambient)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    count = count if count is not None else (12 if operation == "chat" else 24)
    selected = ([f"s{i:02d}" for i in range(15)] + [f"t{i:02d}" for i in range(15)] if operation == "chat"
                else [f"{prefix}{i:02d}" for i in range(15) for prefix in ("s", "t")])[:count]
    asked = {kind: [value for name, value in calls if name == kind] for kind in ("answer", "judge", "chat-search")}
    name = operation.replace(":", "-").removesuffix("-record")
    report = json.loads((repo.root / output / f"{name if ':' in operation else 'eval-' + name}-report.json").read_text())
    if operation == "chat":
        assert [row["session"] for row in report["rows"]] == [identity for identity in selected for _ in range(2)]
        assert len(asked["chat-search"]) == count * 2
    else:
        iterations = repeats if operation.startswith("harness:l4") else 1
        assert asked["answer"] == selected * iterations
        if operation.startswith("harness:l4"):
            assert [row["id"] for row in report["runs"][0]["rows"]] == selected
            assert report["summary"]["queries_per_run"] == count
            assert report["summary"]["repeats"] == repeats
            assert report["verdict"] == ("baseline" if operation.endswith("record") else "pass")
            assert len(asked["judge"]) == count * repeats * 2
        else:
            assert [row["id"] for row in report["results"]] == selected
            assert report["metrics"]["queries"] == count
            assert len(asked["judge"]) == (count if operation == "harness:l2" else 0)
    if operation.endswith("record"):
        recorded = json.loads(reference.read_text())
        assert recorded["_meta"]["repeats"] == repeats
        assert recorded["_meta"]["queries_per_run"] == count
        recorded_bytes = reference.read_bytes()
        proc = repo.task("harness:l4", *args, ambient=ambient)
        assert proc.returncode == 0, proc.stderr
        assert reference.read_bytes() == recorded_bytes
    else:
        assert reference.read_bytes() == before
    assert not (repo.root / "SENTINEL").exists()


@pytest.mark.parametrize("operation", ["answers", "chat"])
def test_zero_sample_is_not_replaced_with_default(sampling, operation):
    repo, calls = sampling
    reference = repo.root / "evals/harness-l4-thresholds.json"
    before = reference.read_bytes()
    proc = repo.task(operation, "N=0", ambient={"N": "5"})
    # Preserve distinct existing exit contracts, including empty diagnostic
    # answer/L2 results. This is not a claim of semantic acceptance for N=0.
    assert (proc.returncode == 0) == (operation == "answers"), proc.stderr
    assert not calls
    assert reference.read_bytes() == before


@pytest.mark.parametrize("operation,args,said", [
    *[(operation, ["N=bad אב;$(touch SENTINEL)"], "invalid int value") for operation in ("answers", "harness:l4")],
    ("harness:l4", ["N=1", "REPEATS=0"], "--repeats must be >= 1"),
    ("harness:l4-record", ["N=1", "REPEATS=bad אב;$(touch SENTINEL)"], "invalid int value"),
])
def test_an_invalid_sample_or_repeat_refuses_before_measurement(sampling, operation, args, said):
    repo, calls = sampling
    proc = repo.task(operation, *args)
    assert proc.returncode != 0
    assert said in proc.stderr
    assert not calls
    assert not (repo.root / "SENTINEL").exists()
