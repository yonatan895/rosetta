"""Whether tool research reads the right library first: a score per model over a list of questions
(docs/eval.md#site-map-first-read).

    python -m rosetta.eval.site_map_first_read [--model ID] [--without-guidance] < questions.jsonl

Run in the agent pod with the site's own questions, or anywhere with a model endpoint and
`--map FILE`. Each line: {"id", "question", "want": [names], "manual": text}. `want` holds every
exact name that is right as the first read, [] when the right answer is to read nothing; `manual`
is an excerpt the planner is shown, such as one that names a default library. The planner's own loop
runs (`run_tool_research`); no z/OS read is made: the first one it asks for is noted and the question
ends. Printed: counts and the ids that failed, never a question or a name.

A line may also have "kinds", what a good planner would look in, and "there", the names that exist (else those of
`want`). Every other name is then refused as the security product does, and the name that counts is the first whose
text comes, within the calls that the settings allow. With `--by-kind` no model is asked: the planner picks these kinds,
as far as its prompt shows them, so the score says what the code lets a right choice reach."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, cast

from rosetta.agent.answer_core import AnswerCoreDeps
from rosetta.agent.answer_tools import run_tool_research
from rosetta.agent.live_state import ZosListing, ZosObservation
from rosetta.agent.source_result import SourceRead
from rosetta.agent.tools import DATASET_TOOLS, TOOLS, Observation
from rosetta.config import Settings
from rosetta.ports import ChatMessage, ChatResult
from rosetta.retrieve.query import SearchHit
from rosetta.site_map import load, read_yaml


class ByKind:
    """The planner of `--by-kind`: it asks for the member by the line's kinds that the prompt's site names show, for several
    in one request where the prompt offers that, and by the full name of a question that gives one."""

    def __init__(self, question: Mapping[str, Any]) -> None:
        self._question, self._asked = question, 0

    async def chat(self, messages: list[ChatMessage], **_: Any) -> ChatResult:
        shown = messages[-1].content.partition("\n\nTools:")[0].partition("\n\n")[2]
        kinds = [kind for kind in self._question.get("kinds", ()) if re.search(rf"^- {re.escape(kind)}(?: \(|:|$)", shown, re.MULTILINE)]
        member = self._question.get("member", "")
        names = [f"{'|'.join(kinds)}({member})"] if "|" in shown and kinds else [f"{kind}({member})" for kind in kinds]
        names = [name.upper() for name in names] or [name for name in self._question["want"] if name in self._question["question"]]
        self._asked += 1
        ask = {"tool": "dataset_read", "args": {"dataset": names[self._asked - 1]}} if self._asked <= len(names) else {"done": True}
        return ChatResult(content=json.dumps(ask), finish_reason="stop")


class _UntilRead:
    """The model until the first read was asked for; then `done`, without a call."""

    def __init__(self, model: Any) -> None:
        self._model, self.first = model, ""

    async def chat(self, messages: list[ChatMessage], reasoning_effort: str | None = None,
                   temperature: float | None = None, max_tokens: int | None = None) -> ChatResult:
        if self.first:
            return ChatResult(content='{"done": true}', finish_reason="stop")
        result: ChatResult = await self._model.chat(
            messages, reasoning_effort=reasoning_effort, temperature=temperature, max_tokens=max_tokens)
        return result


def _excerpt(text: str) -> SearchHit:
    return SearchHit(chunk_id="manual", doc_id="MANUAL", title="Manual", heading="Example", page_start=1,
                     page_label="1", chunk_type="narrative", text=text, score=1.0, cite="Manual, Example, p. 1",
                     message_ids=())


async def first_read(question: Mapping[str, Any], settings: Settings, model: Any) -> tuple[str, str]:
    """(the first name the loop would read, empty for none; why the loop ended). Without a model the planner is `ByKind`."""
    until = _UntilRead(model or ByKind(question))
    there = question.get("there") or question["want"]
    refused = ""

    async def read(asked: SourceRead, step: int, timeout_s: float) -> Observation:
        nonlocal refused
        kind = cast(type[ZosObservation], TOOLS[asked.tool].kind)
        if "kinds" in question and asked.tool == "member_list":
            library, _, prefix = asked.key.partition("(")
            rows = [name.partition("(")[2][:-1] for name in there if name.startswith(f"{library}({prefix.rstrip('*)')}")]
            return ZosListing(target=asked.key, outcome="complete", code=None, acquired_at="2026-01-01T00:00:00Z",
                              body="\n".join(["MEMBERS", *rows]), members=len(rows), named=frozenset(rows), named_all=True)
        if "kinds" in question and asked.shown not in there:
            refused = refused or asked.shown
            return kind(target=asked.key, outcome="not_found", code="not_readable", acquired_at="2026-01-01T00:00:00Z", body="")
        until.first = until.first or asked.shown
        return kind(target=asked.key, outcome="complete", code=None, acquired_at="2026-01-01T00:00:00Z", body="NOTED\n")

    async def search(*args: Any, **options: Any) -> Any:
        raise AssertionError("no manuals search is offered")

    ledger = await run_tool_research(
        searched=(str(question["question"]),),
        hits=[_excerpt(str(question.get("manual") or "The manuals say nothing of this."))], step0=None,
        catalogue=[name for name in settings.tool_research_tool_names() if name in DATASET_TOOLS] or ["dataset_read"],
        read=read, search=search, deps=AnswerCoreDeps(settings=settings, llm=cast(Any, until), retrieve=search))
    return until.first or refused, ledger.stop_reason


def right(first: str, want: Iterable[str]) -> bool:
    """A listing of a right name's library is right too; with nothing wanted, no read is."""
    wanted = set(want)
    if first.endswith("*)"):
        return first.partition("(")[0] in {name.partition("(")[0] for name in wanted}
    return first in wanted if wanted else not first


async def score(questions: Iterable[Mapping[str, Any]], settings: Settings, model: Any) -> dict[str, Any]:
    counts = {"questions": 0, "right": 0, "wrong_name": 0, "no_read": 0, "read_unwanted": 0, "model_failed": 0}
    failed: list[str] = []
    for question in questions:
        first, stop = await first_read(question, settings, model)
        counts["questions"] += 1
        if stop in ("plan_error", "plan_timeout") and not first:
            verdict = "model_failed"
        elif right(first, question["want"]):
            verdict = "right"
        elif not first:
            verdict = "no_read"
        else:
            verdict = "wrong_name" if question["want"] else "read_unwanted"
        counts[verdict] += 1
        if verdict != "right":
            failed.append(str(question["id"]))
    return {**counts, "failed": failed}


def arm(settings: Settings, *, guidance: bool, site_map: str = "") -> Settings:
    """The pod's settings with guidance on or off; every other key as it is."""
    return settings.model_copy(update={
        "tool_research_guidance_enabled": guidance,
        **({"tool_research_site_map": site_map} if site_map else {}),
    })


async def _main(args: argparse.Namespace) -> int:  # pragma: no cover - needs a model endpoint
    from rosetta.agent.answer import HttpxLLMClient
    from rosetta.agent.model_adapter import ModelAdapter
    from rosetta.agent.served_models import other_model_settings

    settings = Settings()
    if args.model:
        others = other_model_settings(settings)
        if args.model not in others and args.model != settings.llm_model_id:
            print("--model is no model of this deployment", file=sys.stderr)
            return 2
        settings = others[args.model][1] if args.model in others else settings
    site_map = ""
    if args.map:
        data = read_yaml(args.map.read_text(encoding="utf-8"))
        load(data)
        site_map = json.dumps(data)
    questions = [json.loads(line) for line in sys.stdin if line.strip()]
    settings = arm(settings, guidance=not args.without_guidance, site_map=site_map)
    result = await score(questions, settings, None if args.by_kind else ModelAdapter(HttpxLLMClient(settings)))
    print(json.dumps({"guidance": not args.without_guidance, **({"by_kind": True} if args.by_kind else {}), **result}))
    return 0


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs a model endpoint
    parser = argparse.ArgumentParser(description="Score the first z/OS read of tool research.")
    parser.add_argument("--model", default="")
    parser.add_argument("--map", type=Path)
    parser.add_argument("--without-guidance", action="store_true")
    parser.add_argument("--by-kind", action="store_true")
    return asyncio.run(_main(parser.parse_args(argv)))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
