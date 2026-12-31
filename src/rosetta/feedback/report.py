"""Offline feedback analysis report (ADR-0005).

Reads one export via `exchange.parse_export` (never the live store). Only
allow-listed telemetry keys are read; labels are bucketed to closed vocabularies
or short hex, and the only per-record ids printed are those of `bad` ratings. A
monitoring view, not an evaluation: no figure here is a pass rate, gate or
release input.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rosetta.config import REASONING_EFFORTS
from rosetta.feedback import exchange
from rosetta.feedback.exchange import EXIT_REFUSED, Refused
from rosetta.feedback.store import (
    ENDPOINTS,
    RATINGS,
    REASONS,
    RECORD_CLASS_KEY,
    RECORD_CLASSES,
    is_live_or_failed,
)

REPORT_VERSION = 1
LOW_N = 5  # a cell with fewer rated answers is flagged, never trusted
TOP_N = 5
QUEUE_LIMIT = 200
TRACE_WINDOW_DAYS = 14  # observability.md: traces expire after this
MAX_IDENTITY_LABELS = 8
MAX_SETTINGS_GROUPS = 20  # configurations named apart; the rest are one group, `other`
# A configuration's group is compared with another one, so its small-group mark is higher than a
# cell's: below 30 answers a share moves by more than 3 points for one answer.
GROUP_LOW_N = 30
GROUPS_NOTE = (
    "One group per configuration, named by the settings digest the agent logs at start. Groups "
    "from different weeks differ in the questions asked as well as in the settings, and users "
    "choose what they rate. Monitoring, not an evaluation: no figure here is a pass rate."
)
_MIN_DATE = datetime(2000, 1, 1, tzinfo=UTC).timestamp()

# Closed vocabularies for telemetry labels. Pinned to their owners by tests.
VERIFICATION_STATES = ("insufficient_evidence", "unverified_draft", "generation_incomplete",
                       "accepted")
QUERY_KINDS = ("identifier", "nl")
COMPLEXITIES = ("simple", "complex")
FINISH_REASONS = ("stop", "length", "content_filter", "tool_calls", "function_call")
READ_SOURCES = ("zos", "splunk", "gitlab", "site")
READ_OUTCOMES = ("complete", "truncated", "not_found", "denied", "unavailable", "dry_run", "no_target")
# Identity labels: 6-40 lowercase hex, and the id a model has in the operator's models file; served
# model names are deliberately not reported.
_MODEL_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_HEX_RE = re.compile(r"[0-9a-f]{6,40}")
_BUILD_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")  # a corpus build's UUID
_CODE_RE = re.compile(r"[a-z][a-z_]{0,39}")  # a fixed error code of the agent
MAX_ERROR_CODES = 20
_UNKNOWN = "\0unknown"
_NUMERIC_KEYS = ("elapsed_ms", "ttft_ms", "prompt_tokens", "completion_tokens", "total_tokens")
_GROUP_NUMERIC_KEYS = ("elapsed_ms", "ttft_ms", "llm_ms", "qdrant_ms", "rerank_ms",
                       "prompt_tokens", "completion_tokens", "reasoning_tokens", "total_tokens")


def _label(value: Any, vocab: Iterable[str]) -> str:
    if value is None:
        return "unknown"
    return value if isinstance(value, str) and value in vocab else "other"


def _tri(value: Any) -> str:
    return "unknown" if not isinstance(value, bool) else ("true" if value else "false")


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        out = float(value)
    except OverflowError:
        return None
    return out if math.isfinite(out) else None


def _date(ts: float) -> str:
    try:
        if ts < _MIN_DATE:
            return "other"
        return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return "other"


def _share(bad: int, n: int) -> float:
    return round(bad / n, 4) if n else 0.0


def _sorted(counter: Counter[str]) -> dict[str, int]:
    return {k: counter[k] for k in sorted(counter)}


def _identity_buckets(raw: Counter[str], pattern: re.Pattern[str],
                      most: int = MAX_IDENTITY_LABELS) -> dict[str, int]:
    """Counts per identity token: well-formed tokens ranked by count then name,
    beyond `most` or malformed -> `other`; absent -> `unknown`."""
    unknown = raw.get(_UNKNOWN, 0)
    wellformed = {k: c for k, c in raw.items() if k != _UNKNOWN and pattern.fullmatch(k)}
    keep = sorted(wellformed, key=lambda k: (-wellformed[k], k))[:most]
    out = {k: wellformed[k] for k in keep}
    other = sum(raw.values()) - unknown - sum(out.values())
    for label, n in (("other", other), ("unknown", unknown)):
        if n:
            out[label] = n
    return {k: out[k] for k in sorted(out)}


def _identity_raw(value: Any) -> str:
    if value is None:
        return _UNKNOWN
    return value if isinstance(value, str) else ""


def _cell(rows: list[bool]) -> dict[str, Any]:
    n, bad = len(rows), sum(rows)
    return {"n": n, "bad": bad, "bad_share": _share(bad, n), "low_n": n < LOW_N}


def _cells(groups: dict[str, list[bool]]) -> dict[str, Any]:
    return {k: _cell(groups[k]) for k in sorted(groups)}


def _quantiles(values: list[float], low_n: int = LOW_N) -> dict[str, Any]:
    v = sorted(values)
    n = len(v)
    if not n:
        return {"n": 0, "median": None, "p95": None, "low_n": True}
    mid = v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2
    return {"n": n, "median": round(mid, 1), "p95": round(v[max(math.ceil(0.95 * n) - 1, 0)], 1),
            "low_n": n < low_n}


def _outcome(flags: list[bool | None]) -> dict[str, Any]:
    """How many answers show it, of those whose record says (None: it does not)."""
    known = [flag for flag in flags if flag is not None]
    return {"count": sum(known), "n": len(known), "share": _share(sum(known), len(known))}


def _above_zero(t: dict[str, Any], key: str) -> bool | None:
    n = _number(t.get(key))
    return None if n is None else n > 0


def _is(t: dict[str, Any], key: str, value: str) -> bool | None:
    return None if t.get(key) is None else t[key] == value


def _settings_group(label: str, answers: list[dict[str, Any]],
                    ratings: dict[str, str]) -> dict[str, Any]:
    tele = [a["telemetry"] for a in answers]
    stamps = [a["created_at"] for a in answers]
    rated = [ratings[a["request_id"]] == "bad" for a in answers if a["request_id"] in ratings]

    def identity(key: str, pattern: re.Pattern[str]) -> dict[str, int]:
        return _identity_buckets(Counter(_identity_raw(t.get(key)) for t in tele), pattern)

    return {
        "settings_digest": label,
        "first_date": _date(min(stamps)), "last_date": _date(max(stamps)),
        "answers": len(answers), "low_n": len(answers) < GROUP_LOW_N,
        "rated": {**_cell(rated), "low_n": len(rated) < GROUP_LOW_N},
        "outcomes": {
            "abstained": _outcome([_is(t, "verification_state", "insufficient_evidence")
                                   for t in tele]),
            "cut": _outcome([_is(t, "finish_reason", "length") for t in tele]),
            "cited": _outcome([_above_zero(t, "citations") for t in tele]),
            "citation_shape_rejected": _outcome(
                [_above_zero(t, "cites_rejected_shape_bad") for t in tele]),
            "citation_unmapped_rejected": _outcome(
                [_above_zero(t, "cites_rejected_unmapped") for t in tele]),
            "citation_fragment_rejected": _outcome(
                [_above_zero(t, "cites_rejected_fragment") for t in tele]),
            # The record holds a null time when the rerank step did not run, and says when it failed.
            "reranked": _outcome([_number(t["rerank_ms"]) is not None and not t.get("rerank_failed")
                                  if "rerank_ms" in t else None for t in tele]),
            # Only where a search had no question vector or its reranker failed: other reports keep
            # their shape.
            **{key: _outcome([bool(t.get(key)) for t in tele])
               for key in ("word_search_only", "rerank_failed") if any(t.get(key) for t in tele)},
            # Of the answers whose question named an identifier that was looked up.
            **({"not_filed": _outcome([_above_zero(t, "not_filed") for t in tele]),
                "not_filed_lookup_failed": _outcome([_above_zero(t, "not_filed_failed") for t in tele])}
               if any("not_filed" in t for t in tele) else {}),
        },
        "numeric": {key: _quantiles([v for t in tele if (v := _number(t.get(key))) is not None],
                                    GROUP_LOW_N) for key in _GROUP_NUMERIC_KEYS},
        # What else differed: a group that mixes releases or corpora compares more than settings.
        "release": identity("release", _HEX_RE),
        "extraction_rules_version": identity("extraction_rules_version", _HEX_RE),
        "corpus_build": identity("corpus_build", _BUILD_RE),
        # Only where the operator keeps a models file: other reports keep their shape.
        **({"model_id": identity("model_id", _MODEL_ID_RE)}
           if any(t.get("model_id") for t in tele) else {}),
    }


def _by_settings(answers: list[dict[str, Any]], ratings: list[dict[str, Any]]) -> dict[str, Any]:
    """Every answer, rated or not, grouped by its settings digest, in order of first answer."""
    raw = [_identity_raw(a["telemetry"].get("settings_digest")) for a in answers]
    named = _identity_buckets(Counter(raw), _HEX_RE, MAX_SETTINGS_GROUPS)
    groups: dict[str, list[dict[str, Any]]] = {}
    for value, a in zip(raw, answers, strict=True):
        label = "unknown" if value == _UNKNOWN else value if value in named else "other"
        groups.setdefault(label, []).append(a)
    by_id = {r["request_id"]: r["rating"] for r in ratings}
    ordered = sorted(groups, key=lambda k: (min(a["created_at"] for a in groups[k]), k))
    return {"note": GROUPS_NOTE, "low_n_below": GROUP_LOW_N,
            "groups": [_settings_group(label, groups[label], by_id) for label in ordered]}


def _reads(telemetry: dict[str, Any]) -> list[dict[str, Any]]:
    """The record's list of live reads; empty when it holds none or no list."""
    try:
        reads = json.loads(telemetry["reads"])
    except (KeyError, TypeError, ValueError, RecursionError):
        return []
    return [read for read in reads if isinstance(read, dict)] if isinstance(reads, list) else []


def _live_and_failed(answers: list[dict[str, Any]], ratings: list[dict[str, Any]]) -> dict[str, Any]:
    """The records of live and failed turns (ADR-0005), which no other figure holds: a failed
    turn has no answer to compare, and a live one spends its time elsewhere. A read's target is
    never read here."""
    tele = [a["telemetry"] for a in answers]
    reads: dict[str, list[float | None]] = {}
    for t in tele:
        for read in _reads(t):
            label = f"{_label(read.get('source'), READ_SOURCES)}/{_label(read.get('outcome'), READ_OUTCOMES)}"
            reads.setdefault(label, []).append(_number(read.get("ms")))
    bad = sorted((r for r in ratings if r["rating"] == "bad"),
                 key=lambda r: (-r["created_at"], r["request_id"]))
    return {
        "note": "Kept apart from every figure above.",
        "records": _sorted(Counter(_label(t[RECORD_CLASS_KEY], RECORD_CLASSES) for t in tele)),
        "rated": _cell([r["rating"] == "bad" for r in ratings]),
        "failed_by_code": _identity_buckets(
            Counter(_identity_raw(t.get("error_code")) for t in tele if t[RECORD_CLASS_KEY] == "failed"),
            _CODE_RE, MAX_ERROR_CODES),
        "reads": {label: {**_quantiles([ms for ms in times if ms is not None]), "n": len(times)}
                  for label, times in sorted(reads.items())},
        "bad": [{"request_id": r["request_id"], "date": _date(r["created_at"]),
                 "reasons": sorted(_label(x, REASONS) for x in r["reasons"])}
                for r in bad[:QUEUE_LIMIT]],
    }


def build_report(answers: list[dict[str, Any]], ratings: list[dict[str, Any]], *,
                 exported_at: float, retention_days: int, now: float) -> dict[str, Any]:
    apart = {a["request_id"] for a in answers if is_live_or_failed(a["telemetry"])}
    live_and_failed = _live_and_failed([a for a in answers if a["request_id"] in apart],
                                       [r for r in ratings if r["request_id"] in apart])
    answers = [a for a in answers if a["request_id"] not in apart]
    ratings = [r for r in ratings if r["request_id"] not in apart]
    by_id = {a["request_id"]: a for a in answers}
    joined = [(r, by_id[r["request_id"]]) for r in ratings if r["request_id"] in by_id]
    tele = [(r, a["telemetry"]) for r, a in joined]

    def count(fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], str]) -> dict[str, int]:
        return _sorted(Counter(fn(r, a, a["telemetry"]) for r, a in joined))

    reasons: Counter[str] = Counter()
    for r, _ in joined:
        reasons.update(_label(x, REASONS) for x in r["reasons"])
    ratings_by: dict[str, Any] = {
        "rating": count(lambda r, a, t: _label(r["rating"], RATINGS)),
        "reason": _sorted(reasons),
        "endpoint": count(lambda r, a, t: _label(a["endpoint"], ENDPOINTS)),
        "verification_state": count(lambda r, a, t: _label(t.get("verification_state"),
                                                           VERIFICATION_STATES)),
        "finish_reason": count(lambda r, a, t: _label(t.get("finish_reason"), FINISH_REASONS)),
        "query_kind": count(lambda r, a, t: _label(t.get("query_kind"), QUERY_KINDS)),
        "query_complexity": count(lambda r, a, t: _label(t.get("query_complexity"), COMPLEXITIES)),
        "reasoning_effort": count(lambda r, a, t: _label(t.get("reasoning_effort"),
                                                         REASONING_EFFORTS)),
        "identity": {
            "release": _identity_buckets(Counter(_identity_raw(t.get("release")) for _, t in tele),
                                         _HEX_RE),
            "extraction_rules_version": _identity_buckets(
                Counter(_identity_raw(t.get("extraction_rules_version")) for _, t in tele),
                _HEX_RE),
        },
        "date": _sorted(Counter(_date(r["created_at"]) for r, _ in joined)),
    }

    def groups(fn: Callable[[dict[str, Any]], str]) -> dict[str, list[bool]]:
        out: dict[str, list[bool]] = {}
        for r, a in joined:
            out.setdefault(fn(a["telemetry"]), []).append(r["rating"] == "bad")
        return out

    def omitted(t: dict[str, Any]) -> str:
        n = _number(t.get("units_omitted"))
        return "unknown" if n is None else ("gt0" if n > 0 else "0")

    def evidence(t: dict[str, Any]) -> str:
        n = _number(t.get("evidence"))
        return "unknown" if n is None else ("zero" if n <= 0 else "nonzero")

    clusters = {
        "query_kind_x_verification_state": _cells(groups(
            lambda t: f"{_label(t.get('query_kind'), QUERY_KINDS)}/"
                      f"{_label(t.get('verification_state'), VERIFICATION_STATES)}")),
        "reasoning_effort": _cells(groups(lambda t: _label(t.get("reasoning_effort"),
                                                           REASONING_EFFORTS))),
        "units_omitted": _cells(groups(omitted)),
        "budget_verified": _cells(groups(lambda t: _tri(t.get("budget_verified")))),
        "evidence": _cells(groups(evidence)),
        "has_script": _cells(groups(lambda t: _tri(t.get("has_script")))),
    }
    bad = [(r, a) for r, a in joined if r["rating"] == "bad"]
    top_codes: dict[str, Any] = {
        "reason": [[k, v] for k, v in sorted(Counter(_label(x, REASONS) for r, _ in bad
                   for x in r["reasons"]).items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_N]],
        "verification_state": [[k, v] for k, v in sorted(Counter(_label(
            a["telemetry"].get("verification_state"), VERIFICATION_STATES) for _, a in bad
        ).items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_N]],
    }
    numeric: dict[str, Any] = {}
    for key in _NUMERIC_KEYS:
        numeric[key] = {
            side: _quantiles([v for r, a in joined if r["rating"] == side
                              and (v := _number(a["telemetry"].get(key))) is not None])
            for side in ("bad", "good")}
    queue_rows = sorted(bad, key=lambda ra: (-ra[0]["created_at"], ra[0]["request_id"]))
    queue = [{"request_id": r["request_id"], "date": _date(r["created_at"]),
              "reasons": sorted(_label(x, REASONS) for x in r["reasons"]),
              "endpoint": _label(a["endpoint"], ENDPOINTS),
              "verification_state": _label(a["telemetry"].get("verification_state"),
                                           VERIFICATION_STATES),
              "trace_expected": now - r["created_at"] <= TRACE_WINDOW_DAYS * 86400}
             for r, a in queue_rows[:QUEUE_LIMIT]]
    stamps = [a["created_at"] for a in answers]
    rated_ids = {r["request_id"] for r, _ in joined}
    return {
        "report_version": REPORT_VERSION,
        "note": "Counts and bounded labels only. A monitoring view of user feedback, not an "
                "evaluation: no pass rate, no gate, never a release or eval input.",
        "export": {"exported_date": _date(exported_at), "retention_days": retention_days,
                   "stale": now - exported_at > retention_days * 86400},
        "coverage": {
            "answers": len(answers), "ratings": len(ratings),
            "rated_answers": len(rated_ids),
            "rated_share": _share(len(rated_ids), len(answers)),
            "first_date": _date(min(stamps)) if stamps else None,
            "last_date": _date(max(stamps)) if stamps else None,
            "low_n": len(joined) < LOW_N},
        "ratings_by": ratings_by,
        "by_settings": _by_settings(answers, ratings),
        "failure_clusters": clusters,
        "top_failure_codes": top_codes,
        "numeric_bad_vs_good": numeric,
        "review_queue": {"total_bad": len(bad), "listed": len(queue),
                         "truncated": len(bad) - len(queue), "items": queue},
        # Only for an export made with them: other reports keep their shape.
        **({"live_and_failed": live_and_failed} if apart else {}),
    }


def _md_counts(title: str, d: dict[str, Any]) -> list[str]:
    rows = [f"| {k} | {v} |" for k, v in d.items()] or ["| (none) | 0 |"]
    return [f"### {title}", "", "| label | n |", "|---|---|", *rows, ""]


def _md_by_settings(split: dict[str, Any]) -> list[str]:
    def low(cell: dict[str, Any]) -> str:
        return str(cell["low_n"]).lower()

    groups = split["groups"]
    out = ["## By settings digest", "", f"_{split['note']}_", "",
           f"low_n marks a group below {split['low_n_below']}: read no difference into it.", "",
           "| settings_digest | first | last | answers | low_n | rated | bad | bad_share | rated low_n |",
           "|---|---|---|---|---|---|---|---|---|"]
    out += [f"| {g['settings_digest']} | {g['first_date']} | {g['last_date']} | {g['answers']} | "
            f"{low(g)} | {g['rated']['n']} | {g['rated']['bad']} | {g['rated']['bad_share']} | "
            f"{low(g['rated'])} |" for g in groups]
    out += ["", "| settings_digest | outcome | count | of | share |", "|---|---|---|---|---|"]
    out += [f"| {g['settings_digest']} | {name} | {o['count']} | {o['n']} | {o['share']} |"
            for g in groups for name, o in g["outcomes"].items()]
    out += ["", "| settings_digest | key | n | median | p95 | low_n |", "|---|---|---|---|---|---|"]
    out += [f"| {g['settings_digest']} | {key} | {q['n']} | {q['median']} | {q['p95']} | {low(q)} |"
            for g in groups for key, q in g["numeric"].items()]
    out += ["", "| settings_digest | identity | value | answers |", "|---|---|---|---|"]
    out += [f"| {g['settings_digest']} | {key} | {value} | {n} |" for g in groups
            for key in ("release", "extraction_rules_version", "corpus_build", "model_id")
            for value, n in g.get(key, {}).items()]
    return [*out, ""]


def _md_live_and_failed(part: dict[str, Any]) -> list[str]:
    rated = part["rated"]
    out = ["", "## Live and failed turns", "", f"_{part['note']}_", "",
           f"rated: {rated['n']}, bad: {rated['bad']}, low n: {str(rated['low_n']).lower()}", "",
           *_md_counts("records", part["records"]),
           *_md_counts("failed turns by error code", part["failed_by_code"]),
           "### live reads, milliseconds", "", "| source/outcome | n | median | p95 | low_n |",
           "|---|---|---|---|---|"]
    out += [f"| {k} | {q['n']} | {q['median']} | {q['p95']} | {str(q['low_n']).lower()} |"
            for k, q in part["reads"].items()]
    out += ["", "### bad ratings, newest first", "", "| request_id | date | reasons |", "|---|---|---|"]
    return out + [f"| {i['request_id']} | {i['date']} | {','.join(i['reasons'])} |" for i in part["bad"]]


def render_markdown(rep: dict[str, Any]) -> str:
    cov, exp = rep["coverage"], rep["export"]
    out = ["# Feedback report", "", f"_{rep['note']}_", "",
           f"Export: {exp['exported_date']} (retention {exp['retention_days']} d)"
           + (" - STALE: older than its retention window, delete it" if exp["stale"] else ""),
           "", "## Coverage", "",
           f"- answers: {cov['answers']}", f"- ratings: {cov['ratings']}",
           f"- rated answers: {cov['rated_answers']} (share {cov['rated_share']})",
           f"- first / last answer date: {cov['first_date']} / {cov['last_date']}",
           f"- low n: {str(cov['low_n']).lower()}", "", "## Ratings by label", ""]
    for name, d in rep["ratings_by"].items():
        if name == "identity":
            for sub, dd in d.items():
                out += _md_counts(f"identity.{sub}", dd)
        else:
            out += _md_counts(name, d)
    out += _md_by_settings(rep["by_settings"])
    out += [f"## Failure clusters (bad share per cell; low_n marks n < {LOW_N}; no claim)", ""]
    for name, cells in rep["failure_clusters"].items():
        out += [f"### {name}", "", "| cell | n | bad | bad_share | low_n |", "|---|---|---|---|---|",
                *[f"| {k} | {c['n']} | {c['bad']} | {c['bad_share']} | {str(c['low_n']).lower()} |"
                  for k, c in cells.items()], ""]
    out += ["## Top failure codes (bad ratings)", ""]
    for name, pairs in rep["top_failure_codes"].items():
        out += [f"- {name}: " + (", ".join(f"{k} ({v})" for k, v in pairs) or "(none)")]
    out += ["", "## Numeric telemetry, bad vs good", "",
            "| key | side | n | median | p95 | low_n |", "|---|---|---|---|---|---|"]
    for key, sides in rep["numeric_bad_vs_good"].items():
        out += [f"| {key} | {s} | {q['n']} | {q['median']} | {q['p95']} | "
                f"{str(q['low_n']).lower()} |" for s, q in sides.items()]
    q = rep["review_queue"]
    out += ["", "## Review queue (bad ratings, newest first)", "",
            f"bad: {q['total_bad']}, listed: {q['listed']}, not listed: {q['truncated']}", "",
            "| request_id | date | reasons | endpoint | verification_state | trace_expected |",
            "|---|---|---|---|---|---|"]
    out += [f"| {i['request_id']} | {i['date']} | {','.join(i['reasons'])} | {i['endpoint']} | "
            f"{i['verification_state']} | {str(i['trace_expected']).lower()} |"
            for i in q["items"]]
    if "live_and_failed" in rep:
        out += _md_live_and_failed(rep["live_and_failed"])
    return "\n".join(out) + "\n"


def render(rep: dict[str, Any], fmt: str) -> bytes:
    if fmt == "json":
        return (json.dumps(rep, sort_keys=True, indent=2, ensure_ascii=True,
                           allow_nan=False) + "\n").encode("ascii")
    return render_markdown(rep).encode("ascii")


def run_report(src: str, out: str, fmt: str, *, clock: Callable[[], float]) -> None:
    if out == "-":
        exchange._check_stdout()
    elif exchange._inside_git_worktree(Path(out)):
        raise Refused("output_in_git_worktree")
    data = exchange._read_input(src)
    now = clock()
    answers, ratings = exchange.parse_export(data, now=now)
    known = {a["request_id"] for a in answers}
    if any(r["request_id"] not in known for r in ratings):
        # import into an empty store refuses this too; a report has no target to resolve it
        raise Refused("dangling_rating")
    header = json.loads(data.split(b"\n", 1)[0])  # validated by parse_export
    rep = build_report(answers, ratings, exported_at=header["exported_at"],
                       retention_days=header["retention_days"], now=now)
    payload = render(rep, fmt)
    if out == "-":
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()
    else:
        exchange._write_private(Path(out), payload)


def main(argv: list[str] | None = None, *, clock: Callable[[], float] = time.time) -> int:
    parser = argparse.ArgumentParser(prog="python -m rosetta.feedback.report",
                                     description=__doc__.split("\n\n")[0])
    parser.add_argument("--in", dest="src", required=True, help="export file or - for stdin")
    parser.add_argument("--out", default="-", help="new file (mode 0600) or - for stdout")
    parser.add_argument("--format", choices=("md", "json"), default="md")
    args = parser.parse_args(argv)
    try:
        run_report(args.src, args.out, args.format, clock=clock)
    except Refused as e:
        print(f"feedback-report: refused: {e.code}", file=sys.stderr)
        return EXIT_REFUSED
    return 0


if __name__ == "__main__":
    sys.exit(main())
