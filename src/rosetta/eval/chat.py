"""Multi-turn session A/B for follow-up retrieval anchoring.

Arms `literal` (follow-up as-is) and `anchored` (follow-up interleaved by rank with
the previous user message, as `CHAT_FOLLOWUP_ANCHOR_ENABLED` does) over the dev golden
set, never the holdout, scored by `eval.retrieval.score_entry`.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from itertools import zip_longest
from pathlib import Path

from rosetta.config import load_settings, qdrant_pool_limits
from rosetta.eval.datasets import (
    DatasetError,
    GoldenEntry,
    VenueError,  # noqa: F401 — compatibility export
    load_golden,
    require_rc_for_collection,
    require_rc_for_golden,
)
from rosetta.eval.follow_up import (  # noqa: F401 — one owner; re-exported
    DEFAULT_FOLLOW_UP,
    FOLLOW_UPS,
    follow_up_for,
)
from rosetta.eval.retrieval import SEARCH_LIMIT, score_entry, serving_generation
from rosetta.manifest import write_run_manifest
from rosetta.ports import ChatMessage
from rosetta.retrieve.query import SearchHit
from rosetta.retrieve.query import search as retrieve_search

ASSISTANT_PLACEHOLDER = "The relevant manual section was retrieved for your question."

ARM_LITERAL = "literal"
ARM_ANCHORED = "anchored"


def follow_up_query(entry: GoldenEntry) -> str:
    return follow_up_for(entry.query_class)


def session_messages(entry: GoldenEntry) -> list[ChatMessage]:
    """First turn with the identifiers, a canned assistant turn, then the
    identifier-free follow-up that anchoring applies to."""
    return [
        ChatMessage(role="user", content=entry.query),
        ChatMessage(role="assistant", content=ASSISTANT_PLACEHOLDER),
        ChatMessage(role="user", content=follow_up_query(entry)),
    ]


def arm_entry(entry: GoldenEntry, query: str) -> GoldenEntry:
    """Score the follow-up against its opener's relevant docs, so anchoring
    wins when the antecedent brings back the topic."""
    return GoldenEntry(
        id=f"{entry.id or entry.query}::{query}",
        query=query,
        expected_doc_ids=entry.expected_doc_ids,
        expected_heading=entry.expected_heading,
        expected_page=entry.expected_page,
        must_not_retrieve=entry.must_not_retrieve,
        must_not_message_ids=entry.must_not_message_ids,
    )


def _interleave_hits(literal_hits: list[SearchHit], anchor_hits: list[SearchHit], limit: int) -> list[SearchHit]:
    """Interleave two ranked lists literal-first by rank, deduplicating by chunk_id."""
    seen: set[str] = set()
    hits: list[SearchHit] = []
    for pair in zip_longest(literal_hits, anchor_hits):
        for hit in pair:
            if hit is not None and hit.chunk_id not in seen:
                seen.add(hit.chunk_id)
                hits.append(hit)
    return hits[:limit]


def summarize_arms(rows: list[dict]) -> dict:
    """Pure aggregation: per-arm means plus the anchored-minus-literal deltas."""
    summary: dict = {}
    for arm in (ARM_LITERAL, ARM_ANCHORED):
        arm_rows = [r for r in rows if r["arm"] == arm and "recall@1" in r]
        entry: dict = {"n": len(arm_rows)}
        for key in ("recall@1", "recall@3", "recall@5", "recall@8", "mrr"):
            values = [r[key] for r in arm_rows if key in r]
            entry[key] = round(sum(values) / len(values), 3) if values else None
        retrieval_ms = [r["retrieval_ms"] for r in arm_rows]
        entry["retrieval_p50_ms"] = (
            round(sorted(retrieval_ms)[len(retrieval_ms) // 2], 1) if retrieval_ms else None
        )
        summary[arm] = entry
    for key in ("recall@1", "recall@5", "mrr"):
        lit = summary[ARM_LITERAL].get(key)
        anc = summary[ARM_ANCHORED].get(key)
        summary[f"delta_{key}"] = (
            round(anc - lit, 3) if lit is not None and anc is not None else None
        )
    return summary


def evaluate_sessions(entries: list[GoldenEntry], settings) -> dict:
    from qdrant_client import QdrantClient

    from rosetta.ingest.embed import build_embedder
    from rosetta.retrieve.rerank import build_reranker

    client = QdrantClient(
        url=settings.qdrant_url,
        api_key=settings.qdrant_api_key,
        timeout=settings.qdrant_timeout_s,
        limits=qdrant_pool_limits(settings.qdrant_url),
    )
    embedder = build_embedder(settings)
    reranker = build_reranker(settings)
    # Same verdict as the retrieval eval and the agent's serving gate: a
    # servable generation is measured through its validated physical name.
    generation = serving_generation(client, settings)
    if not generation.servable:
        print(
            f"warn: collection {settings.qdrant_collection!r} is not servable under these settings "
            f"(outcome {generation.outcome!r}); the numbers describe a representation the agent "
            "would refuse",
            file=sys.stderr,
        )
    collection = generation.physical if generation.servable else settings.qdrant_collection

    rows: list[dict] = []
    failures = 0
    for entry in entries:
        messages = session_messages(entry)
        opener = messages[0].content
        follow_up = messages[-1].content
        literal_row, literal_hits = _retrieve_arm(
            client, embedder, reranker, settings, collection, entry, follow_up, ARM_LITERAL
        )
        rows.append(literal_row)
        if "error" in literal_row:
            failures += 1

        anchored_row = _retrieve_anchored_arm(
            client, embedder, reranker, settings, collection, entry, follow_up, opener, literal_hits
        )
        rows.append(anchored_row)
        if "error" in anchored_row:
            failures += 1

    client.close()
    return {
        "rows": rows,
        "failures": failures,
        "summary": summarize_arms(rows),
        "settings": {
            "collection": settings.qdrant_collection,
            "embed_mode": settings.embed_mode,
        },
        "representation": {
            "servable": generation.servable,
            "outcome": generation.outcome,
            "details": list(generation.details),
            "physical": generation.physical,
        },
    }


def _retrieve_arm(
    client, embedder, reranker, settings, collection: str, entry: GoldenEntry, query: str, arm: str
) -> tuple[dict, list[SearchHit] | None]:
    started = time.perf_counter()
    try:
        hits, kind, timings = retrieve_search(
            client,
            embedder,
            collection,
            query,
            limit=SEARCH_LIMIT,
            settings=settings,
            reranker=reranker,
        )
    except Exception as exc:  # noqa: BLE001 — one bad query is a row failure
        return (
            {
                "arm": arm,
                "session": entry.id,
                "follow_up": query,
                "retrieval_ms": int((time.perf_counter() - started) * 1000),
                "error": str(exc)[:200],
            },
            None,
        )
    row = score_entry(hits, arm_entry(entry, query))
    row["arm"] = arm
    row["session"] = entry.id
    row["follow_up"] = query
    row["kind"] = kind
    row["retrieval_ms"] = int((time.perf_counter() - started) * 1000)
    row["timings"] = timings
    return row, hits


def _retrieve_anchored_arm(
    client,
    embedder,
    reranker,
    settings,
    collection: str,
    entry: GoldenEntry,
    follow_up: str,
    opener: str,
    literal_hits: list[SearchHit] | None,
) -> dict:
    started = time.perf_counter()
    try:
        anchor_hits, kind, timings = retrieve_search(
            client,
            embedder,
            collection,
            opener,
            limit=SEARCH_LIMIT,
            settings=settings,
            reranker=reranker,
        )
    except Exception as exc:  # noqa: BLE001 — one bad query is a row failure
        return {
            "arm": ARM_ANCHORED,
            "session": entry.id,
            "follow_up": follow_up,
            "retrieval_ms": int((time.perf_counter() - started) * 1000),
            "error": str(exc)[:200],
        }
    fused = _interleave_hits(literal_hits or [], anchor_hits, SEARCH_LIMIT)
    row = score_entry(fused, arm_entry(entry, f"{opener}\n{follow_up}"))
    row["arm"] = ARM_ANCHORED
    row["session"] = entry.id
    row["follow_up"] = follow_up
    row["anchor"] = opener
    row["kind"] = kind
    row["retrieval_ms"] = int((time.perf_counter() - started) * 1000)
    row["timings"] = timings
    return row


def select_entries(golden: list[GoldenEntry], limit: int) -> list[GoldenEntry]:
    """Answer entries whose opener carries identifiers; deterministic order
    (first N by id) so runs are comparable."""
    eligible = [e for e in golden if e.expected_behavior == "answer" and e.expected_doc_ids]
    eligible.sort(key=lambda e: e.id or e.query)
    return eligible[:limit]


def summary_markdown(report: dict) -> str:
    summary = report["summary"]
    lines = [
        "# Multi-turn follow-up anchoring A/B (CHAT_FOLLOWUP_ANCHOR_ENABLED)",
        "",
        f"- collection: `{report['settings']['collection']}` | embed: `{report['settings']['embed_mode']}`",
        f"- queries/direction: literal n={summary[ARM_LITERAL]['n']}, anchored n={summary[ARM_ANCHORED]['n']}, failures={report['failures']}",
        "",
        "| arm | recall@1 | recall@3 | recall@5 | recall@8 | MRR | retrieval p50 ms |",
        "|---|---|---|---|---|---|---|",
    ]
    for arm in (ARM_LITERAL, ARM_ANCHORED):
        entry = summary[arm]
        lines.append(
            f"| {arm} | {entry['recall@1']} | {entry['recall@3']} | {entry['recall@5']} | "
            f"{entry['recall@8']} | {entry['mrr']} | {entry['retrieval_p50_ms']} |"
        )
    lines += [
        "",
        f"- delta anchored-literal: recall@1 {summary['delta_recall@1']}, recall@5 {summary['delta_recall@5']}, MRR {summary['delta_mrr']}",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--golden", type=Path, default=Path("evals/golden.jsonl"))
    parser.add_argument("--limit", type=int, default=12, help="sessions to run (default 12)")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--summary", type=Path, default=None)
    args = parser.parse_args(argv)

    settings = load_settings()
    try:
        require_rc_for_golden([args.golden])
        require_rc_for_collection(settings.qdrant_collection)
    except DatasetError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    try:
        entries = load_golden(args.golden)
    except DatasetError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2
    entries = select_entries(entries, args.limit)
    if not entries:
        print("no eligible sessions in the golden set", file=sys.stderr)
        return 2

    print(
        f"==> {len(entries)} sessions against {settings.qdrant_collection} ({settings.embed_mode})"
    )
    report = evaluate_sessions(entries, settings)
    write_run_manifest(
        "eval_chat",
        settings,
        {"n": len(entries), "failures": report["failures"], "summary": report["summary"]},
    )

    print(summary_markdown(report))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
    if args.summary:
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        args.summary.write_text(summary_markdown(report), encoding="utf-8")
        print(f"wrote {args.summary}")
    return 1 if report["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
