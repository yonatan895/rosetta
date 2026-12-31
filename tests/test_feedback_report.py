"""Offline feedback report (ADR-0005): counts and bounded labels from an
export file. Export files are generated here through the real export path;
every text field carries a sentinel that must never reach output."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import get_args

import pytest

from rosetta.agent.answer import VERIFICATION_STATES as AGENT_STATES
from rosetta.agent.source_result import Outcome
from rosetta.agent.tool_groups import LIVE_SOURCES
from rosetta.config import REASONING_EFFORTS
from rosetta.feedback import exchange, report
from rosetta.feedback.store import AnswerRecord, FeedbackStore, Rating
from tests.helpers_eval_local import lines_of as _lines
from tests.helpers_eval_local import rehash as _rehash

SENTINEL = "SYNTHETIC-SENTINEL-TEXT"
SRC = Path(__file__).resolve().parents[1] / "src"
BASE = 1_790_000_000.0  # 2026-09-21 UTC
NOW = BASE + 10 * 86400


def _tele(**kw):
    return kw


# (id, telemetry, rating, reasons); an independent answer key is written below.
ROWS = [
    ("000000000001", _tele(verification_state="accepted", query_kind="nl", reasoning_effort="xhigh",
                           units_omitted=0, budget_verified=True, evidence=3, has_script=False,
                           elapsed_ms=100, llm_model="qwen-27b", release="abcdef123456"),
     "bad", ["wrong", "too_slow"]),
    ("000000000002", _tele(verification_state="accepted", query_kind="nl", reasoning_effort="xhigh",
                           units_omitted=0, budget_verified=True, evidence=2, has_script=False,
                           elapsed_ms=200, llm_model="qwen-27b", release="abcdef123456"),
     "good", []),
    ("000000000003", _tele(verification_state="unverified_draft", query_kind="identifier",
                           reasoning_effort="low", units_omitted=2, budget_verified=False,
                           evidence=0, has_script=True, elapsed_ms=400, llm_model="qwen-27b"),
     "bad", ["wrong"]),
    ("000000000004", _tele(verification_state="insufficient_evidence", query_kind="nl"),
     "neutral", ["other"]),
    ("000000000005", _tele(verification_state="accepted"), None, []),
    ("000000000006", _tele(verification_state=f"{SENTINEL} free text", llm_model=f"{SENTINEL} a b",
                           query_kind=SENTINEL, elapsed_ms="x",
                           reasoning_effort="ultra", units_omitted=SENTINEL,
                           settings_digest=SENTINEL, corpus_build=f"{SENTINEL} b"),
     "bad", []),
    ("000000000007", {}, "good", []),
]


def _make_db(path: Path, rows=ROWS) -> Path:
    t = iter(range(10_000))
    store = FeedbackStore(path, clock=lambda: BASE + next(t))
    for rid, tele, rating, reasons in rows:
        store.record_answer(AnswerRecord(
            request_id=rid, endpoint="console", query=f"{SENTINEL} q", answer=f"{SENTINEL} a",
            script=f"{SENTINEL} s", citations=[f"{SENTINEL} c"], supplied=[f"{SENTINEL} x"],
            telemetry={**tele, "note": f"{SENTINEL} note"}, finalized_at=BASE))
        if rating:
            store.add_rating(Rating(request_id=rid, rating=rating, reasons=reasons,
                                    comment=f"{SENTINEL} comment"))
    store.close()
    return path


def _export(db: Path, out: Path) -> Path:
    assert exchange.main(["export", "--db", str(db), "--out", str(out), "--retention-days", "180"],
                         clock=lambda: BASE + 5 * 86400) == 0
    return out


@pytest.fixture
def export_file(tmp_path):
    return _export(_make_db(tmp_path / "s.sqlite3"), tmp_path / "e.jsonl")


def _run(argv, *, clock=lambda: NOW):
    return report.main(argv, clock=clock)


def _json(export_file, tmp_path, name="r.json"):
    out = tmp_path / name
    assert _run(["--in", str(export_file), "--out", str(out), "--format", "json"]) == 0
    return json.loads(out.read_text())


def test_counts_match_the_independent_answer_key(export_file, tmp_path):
    rep = _json(export_file, tmp_path)
    cov = rep["coverage"]
    assert (cov["answers"], cov["ratings"], cov["rated_answers"]) == (7, 6, 6)
    assert cov["rated_share"] == round(6 / 7, 4) and cov["first_date"] == "2026-09-21"
    by = rep["ratings_by"]
    assert by["rating"] == {"bad": 3, "good": 2, "neutral": 1}
    assert by["reason"] == {"other": 1, "too_slow": 1, "wrong": 2}
    assert by["verification_state"] == {"accepted": 2, "insufficient_evidence": 1,
                                        "other": 1, "unknown": 1, "unverified_draft": 1}
    assert by["query_kind"] == {"identifier": 1, "nl": 3, "other": 1, "unknown": 1}
    assert by["reasoning_effort"] == {"low": 1, "other": 1, "unknown": 2, "xhigh": 2}
    assert by["endpoint"] == {"console": 6}
    assert by["date"] == {"2026-09-21": 6}
    assert "llm_model" not in json.dumps(by) and "qwen" not in json.dumps(rep)
    assert by["identity"]["release"] == {"abcdef123456": 2, "unknown": 4}
    cl = rep["failure_clusters"]
    assert cl["reasoning_effort"]["xhigh"] == {"n": 2, "bad": 1, "bad_share": 0.5, "low_n": True}
    assert cl["units_omitted"]["gt0"]["bad"] == 1 and cl["units_omitted"]["0"]["n"] == 2
    assert cl["units_omitted"]["unknown"]["n"] == 3
    assert cl["has_script"]["true"]["n"] == 1 and cl["evidence"]["zero"]["bad"] == 1
    assert cl["query_kind_x_verification_state"]["nl/accepted"]["n"] == 2
    top = rep["top_failure_codes"]
    assert top["reason"] == [["wrong", 2], ["too_slow", 1]]
    assert top["verification_state"][0][1] == 1
    num = rep["numeric_bad_vs_good"]["elapsed_ms"]
    assert num["bad"]["n"] == 2 and num["bad"]["median"] == 250.0 and num["good"]["median"] == 200.0
    q = rep["review_queue"]
    assert q["total_bad"] == 3
    assert {i["request_id"] for i in q["items"]} == {"000000000001", "000000000003", "000000000006"}
    assert all(i["trace_expected"] for i in q["items"])
    assert rep["export"] == {"exported_date": "2026-09-26", "retention_days": 180, "stale": False}


@pytest.mark.parametrize("fmt", ["md", "json"])
def test_no_free_text_reaches_output(export_file, tmp_path, capsys, fmt):
    out = tmp_path / f"r.{fmt}"
    assert _run(["--in", str(export_file), "--out", str(out), "--format", fmt]) == 0
    assert _run(["--in", str(export_file), "--format", fmt]) == 0
    text = out.read_text() + capsys.readouterr().out
    assert SENTINEL not in text and "free text" not in text
    assert "SYNTHETIC" not in text and "console" in text  # labels still present
    # the file really contained the sentinel (the test would be vacuous otherwise)
    assert SENTINEL.encode() in export_file.read_bytes()


def test_output_is_deterministic_and_private(export_file, tmp_path):
    a, b = tmp_path / "a.md", tmp_path / "b.md"
    for p in (a, b):
        assert _run(["--in", str(export_file), "--out", str(p)]) == 0
    assert a.read_bytes() == b.read_bytes()
    assert (a.stat().st_mode & 0o777) == 0o600
    # hash of a rebuilt export of the same store is also stable
    again = _export(tmp_path / "s.sqlite3", tmp_path / "e2.jsonl")
    assert hashlib.sha256(again.read_bytes()).digest() == hashlib.sha256(
        export_file.read_bytes()).digest()


def test_vocabularies_match_their_owners():
    assert set(report.VERIFICATION_STATES) == set(AGENT_STATES)
    assert set(REASONING_EFFORTS) == {"low", "medium", "high", "xhigh"}
    assert set(report.READ_SOURCES) == {*LIVE_SOURCES, "site"}  # a tool that the site made reads through those
    assert set(report.READ_OUTCOMES) == set(get_args(Outcome.__value__))


def test_live_and_failed_turns_are_a_section_of_their_own(export_file, tmp_path):
    """An export made with them gives the ordinary figures unchanged, and theirs apart: counts, codes
    and times, never a target."""
    def reads(*rows):
        return json.dumps([{"source": s, "target": SENTINEL, "outcome": o, "ms": ms} for s, o, ms in rows])

    rows = [*ROWS,
            ("0000000000a1", _tele(record_class="live", reads=reads(("splunk", "complete", 100),
                                   ("splunk", "complete", 300), ("zos", "denied", 5))), "bad", ["wrong"]),
            ("0000000000a2", _tele(record_class="live", reads=f"{SENTINEL}["), "good", []),
            ("0000000000a3", _tele(record_class="failed", error_code="model_timeout",
                                   reads=reads((SENTINEL, SENTINEL, None))), None, []),
            ("0000000000a4", _tele(record_class="failed", error_code=f"{SENTINEL} x"), None, [])]
    out = tmp_path / "with.jsonl"
    assert exchange.main(["export", "--db", str(_make_db(tmp_path / "w.sqlite3", rows)), "--out", str(out),
                          "--retention-days", "180", "--with-live-and-failed"], clock=lambda: BASE + 5 * 86400) == 0
    rep = _json(out, tmp_path)
    part = rep.pop("live_and_failed")
    assert rep == _json(export_file, tmp_path, "ordinary.json")
    assert part["records"] == {"failed": 2, "live": 2}
    assert (part["rated"]["n"], part["rated"]["bad"]) == (2, 1)
    assert part["failed_by_code"] == {"model_timeout": 1, "other": 1}
    assert {k: (q["n"], q["median"]) for k, q in part["reads"].items()} == {
        "other/other": (1, None), "splunk/complete": (2, 200.0), "zos/denied": (1, 5.0)}
    assert [i["request_id"] for i in part["bad"]] == ["0000000000a1"]
    markdown = tmp_path / "with.md"
    assert _run(["--in", str(out), "--out", str(markdown)]) == 0
    assert "## Live and failed turns" in markdown.read_text() and SENTINEL not in markdown.read_text()


def test_identity_labels_are_hex_only_and_capped(tmp_path):
    rows = [(f"{i:012x}", {"release": f"{i:012x}"}, "good", []) for i in range(1, 13)]
    rows.append(("0000000000ff", {"release": f"{SENTINEL} x"}, "bad", []))
    rep = _json(_export(_make_db(tmp_path / "m.sqlite3", rows), tmp_path / "m.jsonl"), tmp_path)
    rel = rep["ratings_by"]["identity"]["release"]
    assert len(rel) == 9 and rel["other"] == 5 and sum(rel.values()) == 13


def test_figures_split_by_the_configuration_that_answered(tmp_path, monkeypatch):
    """Two configurations and the answers recorded before the field existed: each group's own
    counts, a small group flagged, and the caution beside them in both formats."""
    monkeypatch.setattr(report, "GROUP_LOW_N", 3)
    a, b, build = "aaaaaaaaaaaa", "bbbbbbbbbbbb", "12345678-1234-4234-8234-123456789abc"

    def answer(digest, **kw):
        return _tele(settings_digest=digest, corpus_build=build, release="abcdef123456",
                     **{"verification_state": "accepted", "finish_reason": "stop", "citations": 1,
                        "cites_rejected_shape_bad": 0, "cites_rejected_unmapped": 0,
                        "cites_rejected_fragment": 0, "rerank_ms": None, **kw})

    rows = [
        ("000000000001", answer(a, elapsed_ms=100, completion_tokens=10), "good", []),
        ("000000000002", answer(a, elapsed_ms=300, completion_tokens=30, citations=0,
                                verification_state="insufficient_evidence"), "bad", ["wrong"]),
        ("000000000003", answer(a, elapsed_ms=200, completion_tokens=20,
                                verification_state="generation_incomplete", finish_reason="length",
                                cites_rejected_unmapped=2), None, []),
        ("000000000004", answer(b, elapsed_ms=900, rerank_ms=40, model_id="large",
                                not_filed=2, not_filed_failed=0), "bad", ["too_slow"]),
        ("000000000005", answer(b, elapsed_ms=700, rerank_ms=60, word_search_only=True, rerank_failed=True), None, []),
        ("000000000006", _tele(verification_state="accepted"), "good", []),
    ]
    export = _export(_make_db(tmp_path / "c.sqlite3", rows), tmp_path / "c.jsonl")
    rep = _json(export, tmp_path)
    split = rep["by_settings"]
    first, second, before = split["groups"]
    assert [g["settings_digest"] for g in split["groups"]] == [a, b, "unknown"]
    assert (first["answers"], first["low_n"], second["answers"], second["low_n"]) == (3, False, 2, True)
    assert first["rated"] == {"n": 2, "bad": 1, "bad_share": 0.5, "low_n": True}
    assert first["outcomes"] == {
        "abstained": {"count": 1, "n": 3, "share": 0.3333}, "cut": {"count": 1, "n": 3, "share": 0.3333},
        "cited": {"count": 2, "n": 3, "share": 0.6667},
        "citation_shape_rejected": {"count": 0, "n": 3, "share": 0.0},
        "citation_unmapped_rejected": {"count": 1, "n": 3, "share": 0.3333},
        "citation_fragment_rejected": {"count": 0, "n": 3, "share": 0.0},
        "reranked": {"count": 0, "n": 3, "share": 0.0}}
    assert first["numeric"]["elapsed_ms"] == {"n": 3, "median": 200, "p95": 300, "low_n": False}
    assert first["numeric"]["completion_tokens"]["median"] == 20
    assert first["corpus_build"] == {build: 3} and first["release"] == {"abcdef123456": 3}
    # The model's id in the operator's file; a group recorded without one has no such row.
    assert second["model_id"] == {"unknown": 1, "large": 1} and "model_id" not in first
    # A failed reranker spent time and gave no order: never counted as reranked.
    assert second["outcomes"]["reranked"] == second["outcomes"]["rerank_failed"] == {"count": 1, "n": 2, "share": 0.5}
    assert second["outcomes"]["word_search_only"] == {"count": 1, "n": 2, "share": 0.5}
    # Of the answers whose question named an identifier that was looked up.
    assert second["outcomes"]["not_filed"] == {"count": 1, "n": 1, "share": 1.0}
    assert second["outcomes"]["not_filed_lookup_failed"] == {"count": 0, "n": 1, "share": 0.0}
    assert second["numeric"]["rerank_ms"] == {"n": 2, "median": 50.0, "p95": 60, "low_n": True}
    # An answer recorded before a field existed is not counted as one where nothing happened.
    assert before["corpus_build"] == {"unknown": 1}
    assert before["outcomes"]["cut"] == before["outcomes"]["reranked"] == {"count": 0, "n": 0, "share": 0.0}
    out = tmp_path / "c.md"
    assert _run(["--in", str(export), "--out", str(out)]) == 0
    text = out.read_text()
    assert "different weeks" in split["note"] and "pass rate" in split["note"] and split["note"] in text
    assert f"| {a} | 2026-09-21 | 2026-09-21 | 3 | false | 2 | 1 | 0.5 | true |" in text
    assert f"| {b} | model_id | large | 1 |" in text


def test_empty_and_unrated_exports(tmp_path, capsys):
    empty = _export(_make_db(tmp_path / "z.sqlite3", []), tmp_path / "z.jsonl")
    rep = _json(empty, tmp_path)
    assert rep["coverage"]["answers"] == 0 and rep["coverage"]["first_date"] is None
    assert rep["coverage"]["low_n"] is True and rep["review_queue"]["items"] == []
    assert _run(["--in", str(empty)]) == 0
    unrated = _export(_make_db(tmp_path / "u.sqlite3", [ROWS[4]]), tmp_path / "u.jsonl")
    assert _json(unrated, tmp_path, "u.json")["ratings_by"]["rating"] == {}


def test_stale_and_trace_expiry_follow_the_clock(export_file, tmp_path):
    late = BASE + 5 * 86400 + 181 * 86400
    out = tmp_path / "late.json"
    assert _run(["--in", str(export_file), "--out", str(out), "--format", "json"],
                clock=lambda: late) == 0
    rep = json.loads(out.read_text())
    assert rep["export"]["stale"] is True
    assert not any(i["trace_expected"] for i in rep["review_queue"]["items"])


def test_review_queue_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(report, "QUEUE_LIMIT", 2)
    rows = [(f"{i:012x}", {}, "bad", []) for i in range(1, 6)]
    rep = _json(_export(_make_db(tmp_path / "q.sqlite3", rows), tmp_path / "q.jsonl"), tmp_path)
    q = rep["review_queue"]
    assert (q["total_bad"], q["listed"], q["truncated"]) == (5, 2, 3)


def _mut(lines, idx, **changes):
    row = json.loads(lines[idx])
    row.update(changes)
    out = list(lines)
    out[idx] = json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
    return out


@pytest.mark.parametrize("case,code", [
    ("flipped_byte", "bad_hash"), ("truncated", "no_trailer"), ("version_3", "unsupported_version"),
    ("unknown_field", "invalid_answer_line_2"), ("bad_enum", "invalid_answer_line_2"),
    ("count_mismatch", "count_mismatch"), ("dangling_rating", "dangling_rating"),
    ("future_timestamp", "invalid_answer_line_2")])
def test_hostile_inputs_are_refused_with_import_codes(export_file, tmp_path, capsys, case, code):
    lines = _lines(export_file)
    r = next(i for i, ln in enumerate(lines) if b'"kind":"rating"' in ln)
    data = {
        "flipped_byte": export_file.read_bytes().replace(b"qwen", b"qwez"),
        "truncated": export_file.read_bytes()[:-40],
        "version_3": _rehash(_mut(lines, 0, version=3)),
        "unknown_field": _rehash(_mut(lines, 1, extra=SENTINEL)),
        "bad_enum": _rehash(_mut(lines, 1, endpoint=SENTINEL)),
        "count_mismatch": _rehash(_mut(lines, -1, answers=99)),
        "dangling_rating": _rehash(_mut(lines, r, request_id="0000000000ff")),
        "future_timestamp": _rehash(_mut(lines, 1, created_at=BASE * 3)),
    }[case]
    bad = tmp_path / "bad.jsonl"
    bad.write_bytes(data)
    bad.chmod(0o600)
    out = tmp_path / "o.md"
    assert _run(["--in", str(bad), "--out", str(out)]) == 2
    cap = capsys.readouterr()
    assert cap.err == f"feedback-report: refused: {code}\n" and cap.out == ""
    assert not out.exists() and SENTINEL not in cap.err


def test_group_readable_input_unreadable_and_existing_output_are_refused(export_file, tmp_path,
                                                                         capsys):
    export_file.chmod(0o644)
    assert _run(["--in", str(export_file)]) == 2
    assert "insecure_permissions" in capsys.readouterr().err
    export_file.chmod(0o600)
    assert _run(["--in", str(tmp_path / "missing")]) == 2
    assert "input_unreadable" in capsys.readouterr().err
    out = tmp_path / "exists.md"
    out.write_text("keep")
    assert _run(["--in", str(export_file), "--out", str(out)]) == 2
    assert "output_exists" in capsys.readouterr().err and out.read_text() == "keep"
    link = tmp_path / "link.md"
    link.symlink_to(tmp_path / "target.md")
    assert _run(["--in", str(export_file), "--out", str(link)]) == 2
    assert not (tmp_path / "target.md").exists()


def test_output_inside_a_git_worktree_is_refused(export_file, tmp_path, capsys):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    assert _run(["--in", str(export_file), "--out", str(repo / "r.md")]) == 2
    assert "output_in_git_worktree" in capsys.readouterr().err
    assert not (repo / "r.md").exists()


def test_module_runs_as_a_subprocess_and_stdin_input(export_file, tmp_path):
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    proc = subprocess.run([sys.executable, "-m", "rosetta.feedback.report", "--in", "-",
                           "--format", "json"], input=export_file.read_bytes(), env=env,
                          capture_output=True, check=False)
    assert proc.returncode == 0 and json.loads(proc.stdout)["coverage"]["answers"] == 7
    assert SENTINEL.encode() not in proc.stdout + proc.stderr


@pytest.mark.parametrize("key", ["elapsed_ms", "units_omitted", "evidence", "total_tokens"])
def test_huge_int_telemetry_is_refused_by_import_and_report(export_file, tmp_path, capsys, key):
    lines = _lines(export_file)
    row = json.loads(lines[1])
    row["telemetry"][key] = 10**400
    lines[1] = json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
    bad = tmp_path / "huge.jsonl"
    bad.write_bytes(_rehash(lines))
    bad.chmod(0o600)
    assert report.main(["--in", str(bad)], clock=lambda: NOW) == 2
    assert capsys.readouterr().err == "feedback-report: refused: invalid_answer_line_2\n"
    assert exchange.main(["import", "--in", str(bad), "--db", str(tmp_path / "d.sqlite3"),
                          "--retention-days", "180"], clock=lambda: NOW) == 2
    assert "invalid_answer_line_2" in capsys.readouterr().err
    assert report._number(10**400) is None


def _redirect(export_file, target_fd_path, env_extra=None):
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    with open(target_fd_path, "wb") as sink:
        return subprocess.run([sys.executable, "-m", "rosetta.feedback.report", "--in",
                               str(export_file)], env=env, stdout=sink,
                              stderr=subprocess.PIPE, check=False)


def test_stdout_redirect_checks_match_export(export_file, tmp_path):
    open_target = tmp_path / "open.md"
    open_target.write_bytes(b"")
    open_target.chmod(0o644)
    proc = _redirect(export_file, open_target)
    assert proc.returncode == 2 and b"output_not_private" in proc.stderr
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    in_git = repo / "r.md"
    in_git.write_bytes(b"")
    in_git.chmod(0o600)
    proc = _redirect(export_file, in_git)
    assert proc.returncode == 2 and b"output_in_git_worktree" in proc.stderr
    ok = tmp_path / "ok.md"
    ok.write_bytes(b"")
    ok.chmod(0o600)
    assert _redirect(export_file, ok).returncode == 0 and ok.read_bytes().startswith(b"# Feedback")
