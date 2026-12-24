# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a feedback record keeps so that its answer can be asked for again (ADR-0005, replay of rated
answers; docs/agent.md#replay-part): the chat as it stood in the prompt, and the supplied excerpts by
id, digest and range, never their text. Built only with FEEDBACK_REPLAY_ENABLED. `feedback/screen.py`
screens it with the rest of the record, and `feedback/replay.py` reads it."""

from __future__ import annotations

import hashlib

from rosetta.agent.answer_core import AnswerCoreOutput
from rosetta.feedback.store import (
    REPLAY_MAX_CHARS,
    REPLAY_MAX_EXCERPTS,
    ReplayExcerpt,
    ReplayMessage,
    ReplayPart,
)


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def replay_part(output: AnswerCoreOutput, *, live: bool, at_level: bool) -> ReplayPart | None:
    """The part of a finished answer, or the reason why it has none. `live`: the turn or its chat used a
    live source, whose text the earlier messages may quote. `at_level`: the effort came with the answer
    level, which the record names. None for an answer that says nothing of what it was made from."""
    if live:
        return ReplayPart(not_kept="live_source")
    asked, prompt = output.asked, output.prompt
    if asked is None:
        return None
    if asked.images is not None:
        return ReplayPart(not_kept="image")
    if asked.splunk_context:
        return ReplayPart(not_kept="splunk_context")
    # Between the system prompt and the question; without a prompt, what the turn had.
    earlier = prompt.messages[1:-1] if prompt is not None else (asked.messages or [])[:-1]
    summary = asked.earlier_chat if prompt is None or prompt.summary_sent else None
    entries = () if prompt is None else prompt.evidence.entries
    chars = sum(len(text) for text in (
        *(m.content for m in earlier), summary or "", asked.product or "", asked.version or ""))
    if chars > REPLAY_MAX_CHARS or len(entries) > REPLAY_MAX_EXCERPTS:
        return ReplayPart(not_kept="too_long")
    texts = {hit.chunk_id: hit.text for hit in output.hits}
    return ReplayPart(
        history=[ReplayMessage(role=m.role, content=m.content) for m in earlier if m.role != "system"],
        summary=summary,
        excerpts=[ReplayExcerpt(id=e.chunk_id, sha256=text_digest(texts[e.chunk_id]),
                                start=e.start_char, end=e.included_chars) for e in entries],
        product=asked.product, version=asked.version,
        reasoning_effort=None if at_level else asked.reasoning_effort,
        temperature=asked.temperature, research_mode=asked.research_mode,
        tool_research=asked.tool_research,
        prompt_sha256=None if prompt is None else text_digest(prompt.messages[0].content),
    )
