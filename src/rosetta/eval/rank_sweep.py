"""Compare rerank depths, caps and blends at a site by ranking alone (docs/eval.md "Rank sweep").

    python -m rosetta.eval.rank_sweep --root /lab [options]    the stored generated questions
    python -m rosetta.eval.rank_sweep --stdin [options]        an operator's questions

Started by a person through scripts/airgap/rank_sweep.sh; nothing schedules it and no deploy
starts it. No model writes an answer. Every setting is measured by the product's own search
(retrieve/query.py search) under the serving configuration plus that setting's keys; only its three
clients are stand-ins, and each asks the real service once and keeps the answer:

- the embedder, once per text a question embeds;
- the reader, once per (question, depth) request: each leg is read again at each depth, so the
  candidates of a shallow setting are its own and not the head of a deeper one's;
- the reranker, once per (question, passage), one batch at a time.

So this module holds no ranking rule: it fuses, blends, interleaves and diversifies nothing.

State is an append-only list of JSON lines (digests, scores, ranks; no question, passage or document
name): a file of mode 0600 on the evaluation claim with --root, the caller's own file with --stdin,
where earlier lines arrive on stdin before the questions and new ones leave on stdout. The summary
(stderr) holds counts, rates and setting ids only. Exit codes: 0 complete, 1 stopped early (run
again to resume), 2 refused, 3 an unexpected error (its class name only).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from rosetta.eval.site_night import VERDICT_MIN_DIFFERING, _service_errors, resolution
from rosetta.eval.statistics import ci95_paired

if TYPE_CHECKING:
    from rosetta.config import Settings
    from rosetta.ports import Embedder, QdrantReader, Reranker

MARK = "rank_sweep"                 # the key every state line carries; no question row may
WINDOWS = (16, 40)                  # hits returned: the right passage is looked for in all of them
DEPTHS = (50, 100, 200, 300)
PER_PAGE = (1, 2, 3)
PER_DOC = (3, 5, 10)
ALPHAS = (1.0, 0.7, 0.5)
CLASSES = ("identifier", "comparative", "other")
GROUPS = ("all", *CLASSES)
# HTTP requests one rerank batch can cost: two endpoint forms, each once more with cut passages.
BATCH_REQUESTS = 4
MAX_QUESTION_CHARS = 4000
EXIT_OK, EXIT_STOPPED, EXIT_REFUSED, EXIT_ERROR = 0, 1, 2, 3
STOPS = {
    "call_ceiling": "the request ceiling was reached",
    "time_limit": "the time limit was reached",
    "endpoint_failures": "an endpoint failed too many times in a row",
    "questions_failed": "some questions failed and were left for the next run",
}
REFUSALS = {
    "config": "the serving configuration does not load",
    "reranker": "RERANK_BASE_URL and RERANK_MODEL must be set (RERANK_ENABLED may stay off)",
    "not_servable": "the published generation is not servable",
    "no_questions": "no question written from the serving generation is stored",
    "row": "a question row is not a question with chunk_id, or with doc_id and page or page_label",
    "eval_set": "the rows are an evaluation set's (golden, holdout or release set); those are never swept",
    "expected": "expected passages are not in the serving generation",
    "state": "the state belongs to another corpus, release or configuration; name a new state file",
    "locked": "another sweep holds the state file",
    "corpus_changed": "the serving generation changed while the sweep ran; nothing is reported",
    "settings": "the site's configuration accepts none of the reranked settings",
}


class Refused(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code, self.detail = code, detail


class Stop(Exception):
    """A limit ends the run; what is on file stays."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class EndpointFailed(Exception):
    """One request failed: the question is left for a later run."""


def digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8", "surrogatepass")).hexdigest()[:32]


# ---- settings ------------------------------------------------------------------------------

@dataclass(frozen=True)
class Setting:
    per_page: int
    per_doc: int
    depth: int = 0                  # 0: rerank off
    alpha: float = 1.0
    identifiers: bool = False

    @property
    def id(self) -> str:
        caps = f"page{self.per_page}-doc{self.per_doc}"
        if not self.depth:
            return f"off-{caps}"
        return f"d{self.depth}-{caps}-a{self.alpha:g}" + ("-ident" if self.identifiers else "")

    def values(self) -> dict[str, Any]:
        """The Settings fields; upper-cased, the operator keys."""
        caps = {"retrieve_max_chunks_per_page": self.per_page, "retrieve_max_chunks_per_doc": self.per_doc}
        if not self.depth:
            return {"rerank_enabled": False, **caps}
        return {"rerank_enabled": True, "rerank_candidates": self.depth, "rerank_fusion_alpha": self.alpha,
                "rerank_identifiers_enabled": self.identifiers, **caps}

    def env_lines(self) -> list[str]:
        return [f"{name.upper()}={str(value).lower() if isinstance(value, bool) else format(value, 'g')}"
                for name, value in self.values().items()]


def serving_setting(settings: Settings) -> Setting:
    caps = (settings.retrieve_max_chunks_per_page, settings.retrieve_max_chunks_per_doc)
    if not settings.rerank_enabled:
        return Setting(*caps)
    return Setting(*caps, settings.rerank_candidates, settings.rerank_fusion_alpha,
                   settings.rerank_identifiers_enabled)


def grid(settings: Settings, depths: Sequence[int], per_page: Sequence[int], per_doc: Sequence[int],
         alphas: Sequence[float]) -> list[Setting]:
    """Rerank off first (the baseline, at the serving caps), then the serving setting, then rerank off
    and each depth with one other value at a time moved from the serving one."""
    page, doc = settings.retrieve_max_chunks_per_page, settings.retrieve_max_chunks_per_doc
    alpha, identifiers = settings.rerank_fusion_alpha, settings.rerank_identifiers_enabled
    caps = [(page, doc), *((p, doc) for p in per_page), *((page, d) for d in per_doc)]
    found = [Setting(page, doc), serving_setting(settings), *(Setting(*c) for c in caps)]
    for depth in depths:
        found += [Setting(*c, depth, alpha, identifiers) for c in caps]
        found += [Setting(page, doc, depth, a, identifiers) for a in alphas]
        found += [Setting(page, doc, depth, alpha, flag) for flag in (False, True)]
    return list(dict.fromkeys(found))


# ---- questions -----------------------------------------------------------------------------

@dataclass(frozen=True)
class Question:
    text: str
    expected: frozenset[str]        # chunk ids; any of them is the right passage

    @property
    def key(self) -> str:
        return digest(self.text, *sorted(self.expected))


def parse_rows(lines: Iterable[str]) -> list[dict[str, Any]]:
    """An operator's rows, each checked; a refusal names line numbers, never a row's text."""
    rows: list[dict[str, Any]] = []
    bad: list[int] = []
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if isinstance(row, dict) and ("query" in row or "record" in row):
            raise Refused("eval_set")
        if _row_ok(row):
            rows.append(row)
        else:
            bad.append(number)
    if bad:
        raise Refused("row", f"{len(bad)} of them, first at line {bad[0]}")
    if not rows:
        raise Refused("row", "the file holds none")
    return rows


def _row_ok(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    text = row.get("question")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_QUESTION_CHARS:
        return False
    fields = set(row) - {"question"}
    strings = [row[f] for f in fields - {"page"}]
    if not all(isinstance(v, str) and v for v in strings):
        return False
    if fields == {"doc_id", "page"}:
        return type(row["page"]) is int and row["page"] >= 1
    return fields in ({"chunk_id"}, {"doc_id", "page_label"})


def stored_rows(root: Path, physical: str) -> tuple[list[dict[str, Any]], int]:
    """The scheduled evaluation's generated questions written from the serving generation, with the
    passage each was written from, and how many were written from another. A rehearsal's
    (comparison 0) are not read, nor is a part whose manifest does not match it."""
    from rosetta.eval.site_night import part_manifest, read_lines

    rows: dict[str, dict[str, Any]] = {}
    other = 0
    for path in sorted((root / "gold").glob("c*-p*.jsonl")):
        manifest = None if path.name.startswith("c0-") else part_manifest(path)
        if manifest is None:
            continue
        stored = read_lines(path)[0]
        if manifest.get("collection") != physical:
            other += len(stored)
            continue
        for row in stored:
            rows.setdefault(str(row["id"]), {"question": row["query"], "chunk_id": row["gold_chunk_ids"][0]})
    if not rows:
        raise Refused("no_questions", f"{other} are from another generation")
    return list(rows.values()), other


def resolve(rows: Sequence[Mapping[str, Any]], client: QdrantReader, collection: str) -> list[Question]:
    """Each row with the stored chunks that are its right passage. A set with a passage that is not
    stored is refused whole: scoring it would report the set's age as misses."""
    from qdrant_client import models

    ids = sorted({r["chunk_id"] for r in rows if "chunk_id" in r})
    stored: set[str] = set()
    for start in range(0, len(ids), 64):
        batch = [i for i in ids[start:start + 64] if _point_id(i)]
        stored |= {str(r.id) for r in client.retrieve(collection, batch, with_payload=False)} if batch else set()
    pages: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for doc_id in sorted({r["doc_id"] for r in rows if "doc_id" in r}):
        found: list[tuple[str, dict[str, Any]]] = []
        offset: Any = None
        while True:
            page, offset = client.scroll(
                collection, limit=256, offset=offset, with_payload=["page_start", "page_end", "page_label"],
                scroll_filter=models.Filter(must=[
                    models.FieldCondition(key="doc_id", match=models.MatchValue(value=doc_id))]))
            found += [(str(r.id), r.payload or {}) for r in page]
            if offset is None or not page:
                break
        pages[doc_id] = found
    questions: list[Question] = []
    missing: list[int] = []
    for number, row in enumerate(rows, start=1):
        if "chunk_id" in row:
            expected = {row["chunk_id"]} & stored
        else:
            expected = {i for i, payload in pages[row["doc_id"]] if _on_page(row, payload)}
        if expected:
            questions.append(Question(row["question"].strip(), frozenset(expected)))
        else:
            missing.append(number)
    if missing:
        named = ", ".join(map(str, missing[:20])) + (" and more" if len(missing) > 20 else "")
        raise Refused("expected", f"{len(missing)} of {len(rows)} questions: number {named}")
    return list(dict.fromkeys(questions))


def _point_id(value: str) -> bool:
    """A string the store takes as a point id (another is an error there, not an absent point)."""
    import uuid

    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _on_page(row: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    if "page_label" in row:
        return bool(payload.get("page_label") == row["page_label"])
    start, end = payload.get("page_start"), payload.get("page_end")
    if type(start) is not int:
        return False
    return start <= row["page"] - 1 <= (end if type(end) is int and end >= start else start)


def question_class(settings: Settings, text: str) -> str:
    """The product's own classes: what its identifier parser and its comparative split say."""
    from rosetta.retrieve.filters import parse_query
    from rosetta.retrieve.query import embedded_texts

    if parse_query(text).has_identifiers:
        return "identifier"
    return "comparative" if len(embedded_texts(settings, text)) > 1 else "other"


# ---- load ----------------------------------------------------------------------------------

@dataclass
class Pace:
    """Admits one model-endpoint request at a time. The HTTP client's request hook counts what
    is really sent, so a rerank batch that falls back to the other endpoint form is counted whole."""

    max_requests: int
    seconds: float
    pause_s: float
    stop_after: int
    now: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    sent: int = 0
    _failed: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    _began: float | None = None
    _called: bool = False

    def count(self, _request: Any = None) -> None:
        self.sent += 1

    def call[T](self, kind: str, fn: Callable[[], T], cost: int = 0) -> T:
        """One request of kind; cost is the most HTTP requests it can send (0: the store's,
        which only the time limit and the failure count bound)."""
        if self._began is None:
            self._began = self.now()
        if cost and self.sent + cost > self.max_requests:
            raise Stop("call_ceiling")
        if cost and self._called:
            self.sleep(self.pause_s)
        if self.now() - self._began >= self.seconds:
            raise Stop("time_limit")
        self._called = self._called or bool(cost)
        try:
            result = fn()
        except _service_errors():
            # Per endpoint: a healthy embedder must not hide a reranker that fails every time.
            self._failed[kind] += 1
            if self._failed[kind] >= self.stop_after:
                raise Stop("endpoint_failures") from None
            raise EndpointFailed from None
        self._failed[kind] = 0
        return result


class State:
    """What is on file, and where new lines go."""

    def __init__(self, records: Iterable[dict[str, Any]], write: Callable[[str], None], identity: str) -> None:
        self.scores: dict[str, dict[str, tuple[float, float]]] = defaultdict(dict)
        self.outcomes: dict[str, dict[str, Any]] = {}
        self.failed: set[str] = set()       # questions a request failed for since they were last measured
        self._write = write
        found = None
        for record in records:
            kind = record.get(MARK)
            if kind == "header":
                found = record.get("identity")
                if found != identity:
                    raise Refused("state")
            elif kind == "scores":
                self.scores[record["q"]].update(
                    (p, (s, record["s_each"])) for p, s in zip(record["p"], record["scores"], strict=True))
            elif kind == "outcome":
                self._merge(record)
            elif kind == "failed":
                self.failed.add(record["q"])
        if found is None:
            if self.scores or self.outcomes:
                raise Refused("state")
            self._emit({MARK: "header", "identity": identity})

    def _emit(self, record: dict[str, Any]) -> None:
        self._write(json.dumps(record, sort_keys=True, allow_nan=False) + "\n")

    def _merge(self, record: dict[str, Any]) -> None:
        known = self.outcomes.setdefault(record["q"], {"class": record["class"], "at": {}})
        known["at"].update(record["at"])
        self.failed.discard(record["q"])

    def add_scores(self, question: str, passages: Sequence[str], scores: Sequence[float], s_each: float) -> None:
        self._emit({MARK: "scores", "q": question, "p": list(passages), "scores": list(scores), "s_each": s_each})
        self.scores[question].update((p, (s, s_each)) for p, s in zip(passages, scores, strict=True))

    def add_outcome(self, question: str, name: str, at: dict[str, list[float]]) -> None:
        record = {MARK: "outcome", "q": question, "class": name, "at": at}
        self._emit(record)
        self._merge(record)

    def add_failed(self, question: str) -> None:
        self._emit({MARK: "failed", "q": question})
        self.failed.add(question)


# ---- the three stand-ins -------------------------------------------------------------------

class OnceEmbedder:
    def __init__(self, embedder: Embedder, pace: Pace) -> None:
        self._embedder, self._pace = embedder, pace
        self._dense: dict[str, list[float]] = {}
        self._sparse: dict[str, Any] = {}

    def dense_query(self, queries: list[str]) -> list[list[float]]:
        new = [q for q in dict.fromkeys(queries) if q not in self._dense]
        if new:
            vectors = self._pace.call("embed", lambda: self._embedder.dense_query(new), cost=len(new))
            self._dense.update(zip(new, vectors, strict=True))
        return [self._dense[q] for q in queries]

    def sparse_query(self, queries: list[str]) -> list[Any]:
        for query in queries:
            if query not in self._sparse:       # in-process BM25: no request
                self._sparse[query] = self._embedder.sparse_query([query])[0]
        return [self._sparse[q] for q in queries]

    def dense(self, texts: list[str]) -> list[list[float]]:
        raise AssertionError("a search embeds queries only")

    def sparse(self, texts: list[str]) -> list[Any]:
        raise AssertionError("a search embeds queries only")


class OnceReader:
    """The one read a search makes, answered from file the second time. new counts the
    real reads; failed keeps a failure the search's dotted-name rule would swallow."""

    def __init__(self, client: QdrantReader, pace: Pace) -> None:
        self._client, self._pace = client, pace
        self._answers: dict[str, list[Any]] = {}
        self.new = 0
        self.failed: Exception | None = None

    def query_batch_points(self, collection_name: str, *, requests: list[Any]) -> list[Any]:
        key = digest(collection_name, *(r.model_dump_json() for r in requests))
        if key not in self._answers:
            self.new += 1
            try:
                self._answers[key] = self._pace.call(
                    "store", lambda: self._client.query_batch_points(collection_name, requests=requests))
            except (Stop, EndpointFailed) as exc:
                self.failed = exc
                raise
        return self._answers[key]


class OnceReranker:
    """Scores from the state, the missing ones asked first, batch_size at a time. spent is
    what the search would have cost had it asked for all of them: the requests it sends and the
    measured seconds of its passages."""

    def __init__(self, reranker: Reranker, state: State, pace: Pace, batch_size: int) -> None:
        self._reranker, self._state, self._pace, self._batch = reranker, state, pace, batch_size
        self.spent = [0.0, 0.0]

    def _timed(self, query: str, texts: list[str]) -> tuple[list[float], float]:
        began = time.monotonic()
        scores = self._reranker.score(query, texts)
        return scores, time.monotonic() - began

    def score(self, query: str, texts: list[str]) -> list[float]:
        question = digest(query)
        passages = [digest(t) for t in texts]
        known = self._state.scores[question]
        new = list({p: t for p, t in zip(passages, texts, strict=True) if p not in known}.items())
        for start in range(0, len(new), self._batch):
            batch = new[start:start + self._batch]
            scores, took = self._pace.call(
                "rerank", partial(self._timed, query, [t for _, t in batch]), cost=BATCH_REQUESTS)
            self._state.add_scores(question, [p for p, _ in batch], scores, round(took / len(batch), 6))
        self.spent[0] += math.ceil(len(texts) / self._batch)
        self.spent[1] += sum(known[p][1] for p in passages)
        return [known[p][0] for p in passages]


# ---- the sweep -----------------------------------------------------------------------------

@dataclass
class Sweep:
    """settings holds the validated Settings of each setting (the serving configuration plus its
    values); collection is the serving generation's physical name."""

    settings: Mapping[Setting, Settings]
    collection: str
    client: QdrantReader
    embedder: Embedder
    reranker: Reranker
    pace: Pace
    state: State

    def order(self, text: str, setting: Setting, limit: int,
              clients: tuple[OnceEmbedder, OnceReader] | None = None) -> tuple[list[str], list[float]]:
        """The chunk ids the product's search returns under setting, and the rerank it cost."""
        from rosetta.retrieve.query import search

        settings = self.settings[setting]
        embedder, reader = clients or self.clients()
        while True:
            before = reader.new
            reranker = OnceReranker(self.reranker, self.state, self.pace, settings.rerank_batch_size)
            # The reader stands in for the one method a search calls.
            hits, _, _ = search(cast("QdrantReader", reader), embedder, self.collection, text, limit=limit, settings=settings,
                                reranker=reranker if settings.rerank_enabled else None)
            if reader.failed is not None:
                raise reader.failed
            # Searched again until nothing was read: the dotted-name rule gives up on a slow
            # read, and which settings met one would otherwise decide their order.
            if reader.new == before:
                return [h.chunk_id for h in hits], reranker.spent

    def clients(self) -> tuple[OnceEmbedder, OnceReader]:
        return OnceEmbedder(self.embedder, self.pace), OnceReader(self.client, self.pace)

    def measure(self, question: Question, todo: Sequence[Setting]) -> dict[str, list[float]]:
        """Per setting: the right passage's rank (0: absent) in each window, then the rerank
        requests and seconds of one search. Deepest first, so later depths find most pairs scored."""
        clients = self.clients()
        at: dict[str, list[float]] = {}
        for setting in sorted(todo, key=lambda s: -s.depth):
            ranks = []
            spent = [0.0, 0.0]
            for limit in WINDOWS:
                order, spent = self.order(question.text, setting, limit, clients)
                ranks.append(next((n for n, i in enumerate(order, start=1) if i in question.expected), 0))
            at[setting.id] = [*ranks, spent[0], round(spent[1], 4)]
        return at

    def run(self, questions: Sequence[Question]) -> str | None:
        """Every question not on file; None when all are, else the reason some are not. One that
        failed in the run before too is no reason: every later run would end as this one."""
        failed = False
        for question in questions:
            done = self.state.outcomes.get(question.key, {"at": {}})["at"]
            todo = [s for s in self.settings if s.id not in done]
            if not todo:
                continue
            try:
                at = self.measure(question, todo)
            except EndpointFailed:
                if question.key not in self.state.failed:
                    failed = True
                    self.state.add_failed(question.key)
                continue
            except Stop as stop:
                return stop.reason
            name = question_class(next(iter(self.settings.values())), question.text)
            self.state.add_outcome(question.key, name, at)
        return "questions_failed" if failed else None


# ---- the summary ---------------------------------------------------------------------------

def _values(outcomes: Sequence[dict[str, Any]], setting: Setting) -> dict[str, list[float]]:
    rows = [o["at"][setting.id] for o in outcomes]
    return {"hit16": [float(r[0] > 0) for r in rows], "hit40": [float(r[1] > 0) for r in rows],
            "mrr": [1.0 / r[1] if r[1] else 0.0 for r in rows],
            "requests": [r[2] for r in rows], "seconds": [r[3] for r in rows]}


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def _difference(values: Sequence[float], base: Sequence[float]) -> tuple[float, tuple[float, float]]:
    interval = ci95_paired(list(zip(values, base, strict=True)))
    assert interval is not None
    return _mean(values) - _mean(base), interval


def halves(outcomes: Mapping[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Two halves with the classes spread evenly, fixed by the questions' digests."""
    ordered = sorted(outcomes, key=lambda q: (outcomes[q]["class"], q))
    return [outcomes[q] for q in ordered[::2]], [outcomes[q] for q in ordered[1::2]]


def choose(outcomes: Sequence[dict[str, Any]], settings: Sequence[Setting]) -> Setting:
    """Most right passages in the first 16, then the higher reciprocal rank, then the cheaper."""
    def merit(setting: Setting) -> tuple[float, float, float]:
        v = _values(outcomes, setting)
        return round(_mean(v["hit16"]), 9), round(_mean(v["mrr"]), 9), -_mean(v["requests"])

    return max(settings, key=merit)


def summary(outcomes: Mapping[str, dict[str, Any]], settings: Sequence[Setting], serving: Setting) -> list[str]:
    baseline = settings[0]
    lines = ["RANK SWEEP (text-free; ranking evidence only, not proof that answers improve; nothing was applied)",
             f"baseline {baseline.id} (rerank off); serving {serving.id}; {len(settings)} settings",
             ("hit@16, hit@40: share of questions with the right passage among that many returned hits; "
              "MRR over the 40; [a, b]: 95% interval of the paired difference from the baseline, "
              "not corrected for the number of settings")]
    for group in GROUPS:
        members = [o for o in outcomes.values() if group in ("all", o["class"])]
        lines.append(f"== {group}: {len(members)} questions")
        if not members:
            continue
        base = _values(members, baseline)
        for setting in settings:
            v = _values(members, setting)
            line = f"{setting.id}: hit@16 {_mean(v['hit16']):.3f} hit@40 {_mean(v['hit40']):.3f} MRR {_mean(v['mrr']):.3f}"
            if setting != baseline:
                for name, label in (("hit16", "hit@16"), ("mrr", "MRR")):
                    delta, (low, high) = _difference(v[name], base[name])
                    line += f"; {label} {delta:+.3f} [{low:+.3f}, {high:+.3f}]"
            lines.append(line + f"; rerank {_mean(v['requests']):.1f} requests {_mean(v['seconds']):.2f} s per question")
    return lines + _best(outcomes, settings)


def _best(outcomes: Mapping[str, dict[str, Any]], settings: Sequence[Setting]) -> list[str]:
    choosing, reporting = halves(outcomes)
    lines = [f"== best of {len(settings)} settings, chosen on {len(choosing)} questions, reported on the other {len(reporting)}"]
    if not reporting:
        return [*lines, "too few questions to choose and report"]
    best, baseline = choose(choosing, settings), settings[0]
    lines.append(f"best: {best.id}")
    if best == baseline:
        return [*lines, "no setting ranked better than rerank off at the serving caps"]
    v, base = _values(reporting, best), _values(reporting, baseline)
    for name, label in (("hit16", "hit@16"), ("hit40", "hit@40"), ("mrr", "MRR")):
        delta, (low, high) = _difference(v[name], base[name])
        lines.append(f"{label}: {_mean(v[name]):.3f} against {_mean(base[name]):.3f}, {delta:+.3f} [{low:+.3f}, {high:+.3f}]")
    differ = sum(a != b for a, b in zip(v["hit16"], base["hit16"], strict=True))
    separated = _difference(v["hit16"], base["hit16"])[1][0] > 0 and differ >= VERDICT_MIN_DIFFERING
    if not separated:
        least = resolution(len(reporting), 0.0)
        return [*lines, f"NOT SEPARATED from rerank off on hit@16: {differ} questions differ ({VERDICT_MIN_DIFFERING} needed, with "
                "an interval above zero). "
                + ("The set is too small to show any difference." if least is None else
                   f"The smallest gain {len(reporting)} questions can show is about {least:.2f}; use more questions.")]
    return [*lines, f"separated from rerank off on hit@16 ({differ} questions differ)",
            "airgap.env lines of that setting (ranking evidence only, not proof that answers improve):",
            *best.env_lines()]


# ---- the entry point -----------------------------------------------------------------------

# What a stored score or rank depends on besides the corpus: a change of any starts a new state.
_IDENTITY_PREFIXES = ("rerank_", "retrieve_", "rrf_", "dense_", "query_", "embed_", "bm25_")
_NOT_IDENTITY = ("_api_key", "_timeout_s", "_timeout_ms")


def identity(settings: Settings, build: str, release: str) -> str:
    kept = {k: v for k, v in settings.model_dump(mode="json").items()
            if k.startswith(_IDENTITY_PREFIXES) and not k.endswith(_NOT_IDENTITY)}
    return digest(build, release, json.dumps(kept, sort_keys=True))


def split_input(data: str) -> tuple[list[dict[str, Any]], list[str]]:
    """(state lines, question lines) of stdin: the state, a line that marks its end, the questions.
    A state line cut by a lost connection is skipped: its batch is asked again."""
    records: list[dict[str, Any]] = []
    lines = data.split("\n")
    for number, line in enumerate(lines):
        try:
            record = json.loads(line) if line.strip() else None
        except ValueError:
            continue
        if isinstance(record, dict) and record.get(MARK) == "questions":
            return records, lines[number + 1:]
        if isinstance(record, dict):
            records.append(record)
    raise Refused("row", "the input has no questions marker")


def _claim_state(path: Path, held: ExitStack) -> tuple[list[dict[str, Any]], Callable[[str], None]]:
    """The state file on the claim: private, one sweep's at a time until held closes, synced per line."""
    from rosetta.eval.site_night import read_lines

    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    held.callback(os.close, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Refused("locked") from None
    records, _torn = read_lines(path)

    def write(line: str) -> None:
        os.write(fd, line.encode())
        os.fsync(fd)

    if os.fstat(fd).st_size:
        write("\n")                 # a line cut by a killed pod stays a line of its own
    return records, write


def _emit_stdout(line: str) -> None:
    sys.stdout.write(line)
    sys.stdout.flush()


def _numbers(cast: Callable[[str], Any]) -> Callable[[str], list[Any]]:
    def parse(raw: str) -> list[Any]:
        values = [cast(part) for part in raw.split(",")]
        if not all(math.isfinite(v) for v in values):
            raise ValueError
        return values

    parse.__name__ = "comma-separated list"
    return parse


def _bounded(cast: Callable[[str], Any], low: float, high: float) -> Callable[[str], Any]:
    def parse(raw: str) -> Any:
        value = cast(raw)
        if not low <= value <= high:
            raise ValueError
        return value

    parse.__name__ = f"number from {low:g} to {high:g}"
    return parse


def arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Compare rerank settings by ranking alone; no answer is generated.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--root", type=Path, help="the evaluation claim: its stored generated questions")
    source.add_argument("--stdin", action="store_true", help="state lines, a marker line and an operator's questions")
    parser.add_argument("--depths", type=_numbers(int), default=list(DEPTHS))
    parser.add_argument("--per-page", type=_numbers(int), default=list(PER_PAGE))
    parser.add_argument("--per-doc", type=_numbers(int), default=list(PER_DOC))
    parser.add_argument("--alphas", type=_numbers(float), default=list(ALPHAS))
    parser.add_argument("--max-questions", type=_bounded(int, 2, 2000), default=200)
    parser.add_argument("--pause", type=_bounded(float, 0, 60), default=1.0, help="seconds before every request but the first")
    parser.add_argument("--max-requests", type=_bounded(int, 10, 100000), default=5000)
    parser.add_argument("--minutes", type=_bounded(int, 1, 720), default=120)
    parser.add_argument("--stop-after", type=_bounded(int, 1, 10), default=3, help="failures in a row of one endpoint")
    return parser.parse_args(argv)


def say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    from rosetta.eval.site_night import _environ, child_env

    args = arguments(argv)
    try:
        # The evaluation pod holds the integrations' plain values without their Secrets, which
        # Settings refuses: load where the night does, with those integrations off.
        with _environ(child_env(dict(os.environ))), ExitStack() as held:
            return _main(args, held)
    except Refused as refusal:
        detail = f" ({refusal.detail})" if refusal.detail else ""
        say(f"rank sweep refused: {REFUSALS[refusal.code]}{detail}")
        return EXIT_REFUSED
    except Exception as exc:  # noqa: BLE001 - the class only: a message can quote a question
        say(f"rank sweep: stopped by an unexpected error ({type(exc).__name__}); run it again to resume")
        return EXIT_ERROR


def _main(args: argparse.Namespace, held: ExitStack) -> int:
    from pydantic import ValidationError
    from qdrant_client import QdrantClient

    from rosetta.config import Settings, new_http_client, qdrant_pool_limits
    from rosetta.eval.site_night import SiteIdentity
    from rosetta.ingest.embed import build_embedder
    from rosetta.retrieve.rerank import build_reranker

    stdin = split_input(sys.stdin.read()) if args.stdin else None
    # One embed request at a time, and the longest wait the dotted-name rule can be given: a read
    # it gave up on would be read again anyway (Sweep.order).
    fixed: dict[str, Any] = {"embed_request_streams": 1, "retrieve_name_phrase_timeout_ms": 10000}
    try:
        serving = Settings(**fixed)
    except ValidationError:
        raise Refused("config") from None
    if not serving.rerank_base_url or not serving.rerank_model:
        raise Refused("reranker")
    release = os.environ.get("IMAGE_SHA", "")
    corpus = SiteIdentity(serving, (), release)
    generation = corpus._generation()
    if not generation.servable or generation.binding is None:
        raise Refused("not_servable")
    build = str(generation.binding.build_id)
    settings: dict[Setting, Settings] = {}
    refused: list[str] = []
    for setting in grid(serving, args.depths, args.per_page, args.per_doc, args.alphas):
        try:
            settings[setting] = Settings(**fixed, **setting.values())
        except ValidationError:
            refused.append(setting.id)
    if not any(s.depth for s in settings):
        raise Refused("settings")
    client = QdrantClient(url=serving.qdrant_url, api_key=serving.qdrant_api_key, timeout=serving.qdrant_timeout_s,
                          limits=qdrant_pool_limits(serving.qdrant_url), headers={"Accept-Encoding": "identity"})
    name = identity(serving, build, release)
    write: Callable[[str], None]
    if stdin is not None:
        records, write = stdin[0], _emit_stdout
        rows, other = parse_rows(stdin[1]), 0
    else:
        rows, other = stored_rows(args.root, generation.physical)
        records, write = _claim_state(args.root / "rank-sweep" / f"{name}.jsonl", held)
    questions = sorted(resolve(rows, client, generation.physical), key=lambda q: q.key)
    kept = questions[:args.max_questions]
    state = State(records, write, name)
    pace = Pace(args.max_requests, args.minutes * 60, args.pause, args.stop_after)
    http = new_http_client(serving.embed_timeout_s, serving.http_connect_retries)
    http.event_hooks = {"request": [pace.count]}
    reranker = build_reranker(serving.model_copy(update={"rerank_enabled": True}), http)
    assert reranker is not None
    say(f"rank sweep: {len(kept)} questions ({len(questions) - len(kept)} left out by --max-questions, {other} from "
        f"another generation left out), {len(settings)} settings"
        + (f"; not accepted by this site's configuration: {', '.join(refused)}" if refused else ""))
    stopped = Sweep(settings, generation.physical, client, build_embedder(serving, http), reranker, pace, state).run(kept)
    ids = {s.id for s in settings}
    done = {q.key: state.outcomes[q.key] for q in kept if ids <= set(state.outcomes.get(q.key, {"at": {}})["at"])}
    say(f"rank sweep: {pace.sent} model requests sent; {len(done)} of {len(kept)} questions complete")
    if stopped is not None:
        say(f"rank sweep stopped early: {STOPS[stopped]}. No setting is recommended from part of the set; "
            "run the same command again to resume.")
        return EXIT_STOPPED
    if corpus.build() != build:
        raise Refused("corpus_changed")
    if len(done) < len(kept):
        say(f"rank sweep: {len(kept) - len(done)} left out of all that follows: a request for each failed "
            "in this run and in the one before")
    for line in summary(done, list(settings), serving_setting(serving)):
        say(line)
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
