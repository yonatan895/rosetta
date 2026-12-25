# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a feedback record keeps so that its answer can be asked for again (ADR-0005, replay of rated
answers; docs/agent.md#replay-part): the chat as it stood in the prompt, and the supplied excerpts by
id, digest, range and kind of place, never their text. Built only with FEEDBACK_REPLAY_ENABLED. `feedback/screen.py`
screens it with the rest of the record, and `feedback/replay.py` reads it.

A client sends the earlier answers back as text, and nothing in that text says who wrote it. So the
record also carries two digests: of the chat before the question, and of the chat with the answer. The
store keeps a chat only when the first is the second of an answer it holds (`feedback/store.py`)."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import NamedTuple

from rosetta.agent import chat_compact
from rosetta.agent.answer_core import AnswerCoreOutput
from rosetta.agent.cites import extract_body_and_citations
from rosetta.feedback.store import (
    REPLAY_MAX_CHARS,
    REPLAY_MAX_EXCERPTS,
    ReplayExcerpt,
    ReplayMessage,
    ReplayPart,
)
from rosetta.ports import ChatMessage


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _with(chat: str, role: str, text: str) -> str:
    """The digest of a chat after one more message. Its line ends and blanks do not count: Open WebUI
    trims them. Nor does what the agent adds after an answer about a summary."""
    if role == "assistant":
        text = chat_compact.take_blocks(text)[0].replace(chat_compact.FAILED_LINE, "")
    return text_digest(f"{chat}\n{role}\n{' '.join(text.split())}")


class ChatOrigin(NamedTuple):
    """The digests of a chat as the client sent it: `before` the question ("" when that is the first
    message, None when a summary stands for the messages before), and with it (`asked`)."""

    before: str | None
    asked: str

    def answered(self, shown: str) -> str:
        """The digest that the next turn's `before` must be."""
        return _with(self.asked, "assistant", shown)


def chat_origin(messages: Sequence[ChatMessage], summary: str | None) -> ChatOrigin:
    before = ""
    for message in messages[:-1]:
        before = _with(before, message.role, message.content)
    return ChatOrigin(before if summary is None else None, _with(before, messages[-1].role, messages[-1].content))


def shown_answer(streamed: str, citations: str) -> str:
    """A streamed answer as the docs Pipe shows it and sends it back: the text without the model's own
    citation lists, then the agent's."""
    return extract_body_and_citations(streamed)[0] + citations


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
    entries = () if prompt is None else prompt.evidence.entries
    chars = sum(len(text) for text in (
        *(m.content for m in earlier), asked.product or "", asked.version or ""))
    if chars > REPLAY_MAX_CHARS or len(entries) > REPLAY_MAX_EXCERPTS:
        return ReplayPart(not_kept="too_long")
    hits = {hit.chunk_id: hit for hit in output.hits}
    return ReplayPart(
        history=[ReplayMessage(role=m.role, content=m.content) for m in earlier if m.role != "system"],
        excerpts=[ReplayExcerpt(id=e.chunk_id, sha256=text_digest(hits[e.chunk_id].text),
                                start=e.start_char, end=e.included_chars,
                                placed_as=hits[e.chunk_id].placed_as() or None,
                                placed_for=hits[e.chunk_id].placed_for() or None) for e in entries],
        product=asked.product, version=asked.version,
        reasoning_effort=None if at_level else asked.reasoning_effort,
        temperature=asked.temperature, research_mode=asked.research_mode,
        tool_research=asked.tool_research,
        prompt_sha256=None if prompt is None else text_digest(prompt.messages[0].content),
    )
