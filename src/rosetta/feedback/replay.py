"""Ask rated questions again and show what changed (ADR-0005; docs/agent.md#replay).

    python -m rosetta.feedback.replay --in - [--limit N] [--answers]

Reads the cases from an export (`exchange export --rated bad`) and answers each twice in this process,
with the configuration of its environment: from the excerpts of then, fetched by id (the reader alone),
and as an ordinary question (search too). Run in an agent pod, that is the running build. The report holds
no text: counts, times, closed words, model names. `--answers` also writes the question, the comment and
the old and new answers for a person to judge. Nothing is judged here and nothing is stored: no record,
metric or span, no live source, no evaluation set.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from rosetta.feedback import exchange
from rosetta.feedback.exchange import EXIT_REFUSED, Refused
from rosetta.feedback.store import ReplayPart
from rosetta.logs import error_type

EXIT_FAILED = 1
DEFAULT_LIMIT = 20
_FETCH_BATCH = 100
_NAMED_MAX = 20

# What this process never inherits from its pod: the store itself, metrics, spans, the live sources, and the
# keys of users, their groups and what those may read, since a replay has no user. The served models stay.
_DROPPED = ("FEEDBACK_", "METRICS_", "OTEL_EXPORTER_OTLP_", "ZOWE_MCP_", "TOOL_RESEARCH_", "SITE_TOOL", "GROUP_STATEMENT_",
            "PREVIOUS_GROUP_STATEMENT_", "CALLER_MODEL_KEYS_", "DEPARTMENT_KEY", "MANUAL_ACCESS")
_SET = {"FEEDBACK_ENABLED": "false", "METRICS_ENABLED": "false", "ZOWE_MCP_ENABLED": "false",
        "TOOL_RESEARCH_ENABLED": "false", "LOG_LEVEL": "WARNING"}

FIXED, SEARCHED = "same excerpts", "own search"

# The operator's texts (accepted 2026-12-25).
NOT_KEPT = {
    "live_source": "not asked again: the answer or its chat used z/OS, Splunk or GitLab, so its input is not stored",
    "image": "not asked again: the question had an image, and images are not stored",
    "splunk_context": "not asked again: the caller sent telemetry text with the question, and that is not stored",
    "too_long": "not asked again: the chat was too long to store",
    "not_screened": "not asked again: the chat could not be checked for passwords, so it is not stored",
}
NO_PART = ("recorded without FEEDBACK_REPLAY_ENABLED: earlier messages and excerpts are unknown, so the question "
           "is asked alone and only with its own search")
ORIGIN_UNKNOWN = ("the chat is not stored, because nothing shows that all its earlier answers are Rosetta's own and without "
                  "z/OS, Splunk or GitLab: the question is asked alone and only with its own search")
NO_EXCERPTS = "same excerpts: not asked, the answer had no excerpts"
INDEX_CHANGED = ("same excerpts: not asked, the index no longer holds {lost} of the {total} excerpts as they were "
                 "({gone} gone, {changed} changed)")
CUT_OTHERWISE = "same excerpts: the prompt of now holds {held} of the {total} excerpts exactly as then"
TOOLS_THEN = "the answer of then came from tool research; the question is asked again without tools"
MODEL_GONE = "the model of then is not served any more: the first model answers"
EFFORT_GONE = "the effort of then is not offered any more: the usual one is used"
MODEL_CHANGED = "another model answers than then"
PROMPT_CHANGED = "the instructions to the model are not those of then"
NOT_IN_INDEX = "the document that the comment names is not in the index"
FAILED = "{way}: failed ({error})"
MORE = "{n} more cases in the export were not asked again (--limit)"


@dataclass
class Row:
    """One answer in the report: then, or one way of now."""

    way: str
    sources: int
    cited: int
    chars: int
    ended: str
    seconds: float | None
    same: int | None = None
    document: str = "-"


@dataclass
class Replayed:
    rows: list[Row] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    answers: list[tuple[str, str]] = field(default_factory=list)
    failed: bool = False


def replay_env(pod_env: Mapping[str, str]) -> dict[str, str]:
    # Settings reads names in any case, so the families are dropped in any case.
    return {**{k: v for k, v in pod_env.items() if not k.upper().startswith(_DROPPED)}, **_SET}


@contextlib.contextmanager
def _environ(env: Mapping[str, str]) -> Iterator[None]:
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _word(value: object) -> str:
    """A label of the record as a closed word, never free text."""
    return value if isinstance(value, str) and re.fullmatch(r"[a-z_]{1,24}", value) else "-"


async def _excerpts(app: Any, collection: str, part: ReplayPart) -> tuple[list[Any], int, int]:
    """The recorded excerpts as hits in their order, those of a request for a script in their first places
    again, and how many the index lost or changed."""
    from rosetta.agent.replay_part import text_digest
    from rosetta.agent.script_places import whole_script
    from rosetta.retrieve.index_door import Scope
    from rosetta.retrieve.query import hit_from_payload, retrieve_payload_fields

    passages = app.door.passages(Scope.for_job())
    ids = [e.id for e in part.excerpts]
    places = {e.id: (e.placed_as, e.placed_for or "") for e in part.excerpts}
    found: dict[str, Any] = {}
    for at in range(0, len(ids), _FETCH_BATCH):
        for record in await passages.retrieve(collection, ids[at:at + _FETCH_BATCH], with_payload=True):
            hit = hit_from_payload(str(record.id), record.payload or {}, 0.0)
            kind, languages = places[hit.chunk_id]
            if kind == "shelf":
                # Its text is that of its file, joined from the passages as it was then.
                script = await whole_script(passages, collection, record, retrieve_payload_fields(app.settings), 0.0)
                hit = hit if script is None else script.as_placed(kind, script.parts(), languages)
            elif kind is not None:
                hit = hit.as_placed(kind, languages=languages)
            found[hit.chunk_id] = hit
    hits = [found[e.id] for e in part.excerpts if e.id in found]
    changed = sum(e.id in found and text_digest(found[e.id].text) != e.sha256 for e in part.excerpts)
    return hits, len(ids) - len(hits), changed


async def _named_documents(app: Any, collection: str, comment: str) -> tuple[frozenset[str], bool]:
    """The stored documents whose id the comment holds, a document number also without its edition, and
    whether it holds a document number that is not stored."""
    from qdrant_client import models

    from rosetta.retrieve.filters import parse_query
    from rosetta.retrieve.index_door import Scope

    numbers = parse_query(comment).doc_ids
    words = {w.strip(".-_") for w in re.findall(r"[\w.-]{3,128}", comment)}
    wanted = sorted({*numbers, *words, *(w.upper() for w in words), *(w.lower() for w in words)} - {""})
    passages = app.door.passages(Scope.for_job())
    named: set[str] = set()
    while wanted and len(named) < _NAMED_MAX:
        records, _ = await passages.scroll(collection, scroll_filter=models.Filter(
            must=[models.FieldCondition(key="doc_id", match=models.MatchAny(any=wanted))],
            must_not=[models.FieldCondition(key="doc_id", match=models.MatchAny(any=sorted(named)))] if named else None,
        ), limit=1, with_payload=["doc_id"])
        if not records:
            break
        named.add(str((records[0].payload or {})["doc_id"]))
    return frozenset(named), bool(numbers) and not named


def _document(named: Collection[str], supplied: Collection[str], cited: Collection[str]) -> str:
    """Where the document the comment names stands among citation lines, which begin with the id."""
    if not named:
        return "-"

    def among(lines: Collection[str]) -> bool:
        return any(line == doc or line.startswith((f"{doc} ", f"{doc},")) for line in lines for doc in named)

    return "cited" if among(cited) else "supplied, not cited" if among(supplied) else "not supplied"


def _shown_answer(answer: str, script: str | None, citations: Sequence[str]) -> str:
    text = answer if not script or script in answer else f"{answer}\n\n{script}"
    return "\n".join([text, "", *(f"cited: {line}" for line in citations)]) if citations else text


async def replay_case(app: Any, case: Mapping[str, Any], rating: Mapping[str, Any] | None) -> Replayed:
    """One case, both ways. `app` is the agent's module inside its lifespan."""
    from rosetta.agent.answer_core import AnswerCoreInput, execute_answer_core, plan_search
    from rosetta.agent.replay_part import text_digest
    from rosetta.ports import ChatMessage
    from rosetta.retrieve.index_door import Scope

    telemetry = case["telemetry"]
    done = Replayed()
    part = ReplayPart(**case["replay"]) if "replay" in case else None

    # A model of the menu has levels of its own, and answers again itself.
    meaning = app.answer_menu.get(telemetry.get("model_id"), app.answer_levels)
    level = meaning.get(telemetry.get("answer_level"))
    model_id = telemetry.get("model_id") if level is None else level.model
    served = app.other_models.get(model_id)
    if served is None and model_id and model_id != app.settings.llm_model_id:
        done.notes.append(MODEL_GONE)
    settings, _build = await app.serving_settings(served)
    deps = replace(app.core_deps(app.resources(
        served, app.model_credential(served, frozenset()), scope=Scope.for_job())), settings=settings)

    named, unknown = await _named_documents(app, settings.qdrant_collection, rating["comment"] if rating else "")
    if unknown:
        done.notes.append(NOT_IN_INDEX)
    elapsed = telemetry.get("elapsed_ms")
    done.rows.append(Row(
        "then", len(case["supplied"]), len(case["citations"]), len(case["answer"]), _word(telemetry.get("finish_reason")),
        elapsed / 1000 if isinstance(elapsed, int | float) else None,
        document=_document(named, case["supplied"], case["citations"])))
    done.answers.append(("then", _shown_answer(case["answer"], case["script"], case["citations"])))
    if part is not None and part.not_kept in NOT_KEPT:
        done.notes.append(NOT_KEPT[part.not_kept])
        return done
    if alone := part is None or part.not_kept is not None:
        done.notes.append(NO_PART if part is None else ORIGIN_UNKNOWN)
        part = ReplayPart()
    if part.tool_research:
        done.notes.append(TOOLS_THEN)
    if telemetry.get("llm_model") not in (None, settings.llm_model_reasoning):
        done.notes.append(MODEL_CHANGED)

    effort: Any = part.reasoning_effort if level is None else settings.reasoning_depth_effort(level.effort)
    if (level is None and telemetry.get("answer_level")) or (
            effort is not None and effort not in settings.reasoning_efforts()):
        done.notes.append(EFFORT_GONE)
        effort = None
    question = AnswerCoreInput(
        query=case["query"],
        messages=[*(ChatMessage(role=m.role, content=m.content) for m in part.history),
                  ChatMessage(role="user", content=case["query"])],
        product=part.product, version=part.version, temperature=part.temperature, is_chat=True,
        reasoning_effort=effort,
        research_mode=part.research_mode and settings.offers_mode("research"))

    async def ask(way: str, asked: AnswerCoreInput) -> Any:
        started = time.monotonic()
        try:
            async with asyncio.timeout(settings.request_deadline_s or None):
                output = await execute_answer_core(asked, deps)
        except Exception as exc:  # noqa: BLE001 — the report names the class; the next way or case goes on
            done.failed = True
            done.notes.append(FAILED.format(way=way, error=error_type(getattr(exc, "original", exc))))
            return None
        supplied = [e.citation for e in output.supplied]
        done.rows.append(Row(
            way, len(supplied), len(output.citations), len(output.answer), _word(output.finish_reason),
            time.monotonic() - started, same=(Counter(supplied) & Counter(case["supplied"])).total(),
            document=_document(named, supplied, output.citations)))
        done.answers.append((way, _shown_answer(output.answer, output.script, output.citations)))
        return output

    outputs = []
    if part.excerpts:
        hits, gone, changed = await _excerpts(app, settings.qdrant_collection, part)
        if gone or changed:
            done.notes.append(INDEX_CHANGED.format(
                lost=gone + changed, total=len(part.excerpts), gone=gone, changed=changed))
        else:
            plan = await plan_search(question, deps)  # what the search was for decides the packing
            output = await ask(FIXED, replace(question, hits=hits, query_kind=_word(telemetry.get("query_kind")),
                                              timings={}, search_query=plan.search_text))
            outputs.append(output)
            if output is not None:
                now = {(e.chunk_id, e.start_char, e.included_chars) for e in output.evidence.entries}
                held = sum((e.id, e.start, e.end) in now for e in part.excerpts)
                if held < len(part.excerpts):
                    done.notes.append(CUT_OTHERWISE.format(held=held, total=len(part.excerpts)))
    elif not alone:
        done.notes.append(NO_EXCERPTS)
    outputs.append(await ask(SEARCHED, question))
    if part.prompt_sha256 is not None and any(
            o is not None and o.prompt is not None and text_digest(o.prompt.system_text) != part.prompt_sha256
            for o in outputs):
        done.notes.append(PROMPT_CHANGED)
    return done


# --- What the operator reads ----------------------------------------------------------------------

_HEAD = ("", "sources", "as then", "cited", "characters", "ended", "seconds", "right document")


def render_report(case: Mapping[str, Any], rating: Mapping[str, Any] | None, done: Replayed) -> str:
    """One case without any text of it."""
    rated = "not rated" if rating is None else f"rated {rating['rating']}"
    if rating is not None and rating["reasons"]:
        rated += f" ({', '.join(rating['reasons'])})"
    day = datetime.fromtimestamp(case["created_at"], UTC).date().isoformat()
    cells = [_HEAD, *((r.way, str(r.sources), "-" if r.same is None else str(r.same), str(r.cited), str(r.chars),
                       r.ended, "-" if r.seconds is None else f"{r.seconds:.1f}", r.document) for r in done.rows)]
    widths = [max(len(row[i]) for row in cells) for i in range(len(_HEAD))]
    lines = [f"case {case['request_id']}, {day}, {rated}"]
    lines += ["  " + "  ".join(
        cell.ljust(width) if i in (0, 5, 7) else cell.rjust(width)
        for i, (cell, width) in enumerate(zip(row, widths, strict=True))).rstrip() for row in cells]
    return "\n".join([*lines, *(f"  note: {note}" for note in done.notes), ""]) + "\n"


def _plain(text: str) -> str:
    """Stored text for a terminal: no control character but the line end and the tab."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "\N{REPLACEMENT CHARACTER}", text.replace("\r\n", "\n"))


def render_answers(case: Mapping[str, Any], rating: Mapping[str, Any] | None, done: Replayed) -> str:
    """The same case with its text, for one person's eyes."""
    parts = [("question", case["query"]), *((("comment", rating["comment"]),) if rating and rating["comment"] else ()),
             *((f"answer, {way}", text) for way, text in done.answers)]
    bar = "=" * 78
    return f"{bar}\ncase {case['request_id']}\n" + "".join(
        f"\n--- {title} ---\n{_plain(text)}\n" for title, text in parts) + "\n"


async def run(cases: Sequence[Mapping[str, Any]], ratings: Mapping[str, Mapping[str, Any]],
              report: Callable[[str], object], answers: Callable[[str], object] | None,
              *, replay: Callable[..., Awaitable[Replayed]] = replay_case) -> bool:
    """Every case, one after the other, on the agent started in this process. True when none failed."""
    import rosetta.agent.app as app_module

    app: Any = app_module
    fine = True
    async with app.lifespan(app.app):
        for case in cases:
            rating = ratings.get(case["request_id"])
            try:
                done = await replay(app, case, rating)
            except Exception as exc:  # noqa: BLE001 — an index error can quote the comment: its class is enough
                done = Replayed(notes=[FAILED.format(way="this case", error=error_type(exc))], failed=True)
            fine = fine and not done.failed
            report(render_report(case, rating, done))
            if answers is not None:
                answers(render_answers(case, rating, done))
    return fine


def _write(stream: Any) -> Callable[[str], None]:
    def write(text: str) -> None:
        stream.write(text)
        stream.flush()
    return write


def main(argv: list[str] | None = None, *, clock: Callable[[], float] = time.time,
         environ: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m rosetta.feedback.replay",
                                     description=__doc__.split("\n\n")[0])
    parser.add_argument("--in", dest="src", required=True, help="export file or - for stdin")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                        help=f"cases to ask again, the newest first (default {DEFAULT_LIMIT})")
    parser.add_argument("--answers", action="store_true",
                        help="write the question, the comment and the old and new answers to stdout, and the "
                             "report to stderr; for your own screen or a private file only")
    args = parser.parse_args(argv)
    try:
        if args.limit < 1:
            raise Refused("bad_limit")
        if args.answers:
            exchange._check_stdout(terminal=True)
        rows, rated = exchange.parse_export(exchange._read_input(args.src), now=clock())
        cases = sorted((a for a in rows if a["answer"]), key=lambda a: -a["created_at"])
        if not cases:
            raise Refused("no_case")
    except Refused as e:
        print(f"feedback-replay: refused: {e.code}", file=sys.stderr)
        return EXIT_REFUSED
    report = _write(sys.stderr if args.answers else sys.stdout)
    with _environ(replay_env(os.environ if environ is None else environ)):
        fine = asyncio.run(run(cases[:args.limit], {r["request_id"]: r for r in rated}, report,
                               _write(sys.stdout) if args.answers else None))
    if len(cases) > args.limit:
        report(MORE.format(n=len(cases) - args.limit) + "\n")
    return 0 if fine else EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
