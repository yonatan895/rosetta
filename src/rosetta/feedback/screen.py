"""What may leave the agent for the feedback store (ADR-0005): text without the passwords the
product can recognise, for every record and every rating comment.

Three screens, each the owner of its forms, one after the other: the gateways' secret patterns, the
z/OS sign-on and command forms, and the passwords a sentence announces. A password that nothing
announces is not found; the notice in Open WebUI asks for none to be pasted.

The screens run beside the event loop, but a regular expression holds the interpreter until it has
read its text, so every running turn waits for it. Their cost grows with the length of the text, and
for a text made of the words they look for it grows some fifteen times as fast. So a long text is first
screened in slices, and one that would take too long is refused, as one that cannot be screened."""

from __future__ import annotations

import json
import time

from rosetta.agent.chat_compact import without_credentials
from rosetta.feedback.store import (
    COMMENT_MAX_CHARS,
    REPLAY_MAX_CHARS,
    AnswerRecord,
    Rating,
    ReplayPart,
)
from rosetta.gateways.common import clean_text
from rosetta.mcp.logon_screen import redact_logons, redact_operands

SLICE_CHARS = 16_000
SCREEN_MAX_CPU_S = 0.25


class ScreenTooSlow(Exception):
    """The text would hold up the running turns; its record is not sent."""


def _without_passwords(text: str) -> str:
    return without_credentials(clean_text(text, (redact_operands, redact_logons)))


def screened(text: str) -> str:
    if len(text) > SLICE_CHARS:
        started = time.thread_time()  # processor time: a busy pod refuses no more than an idle one
        for at in range(0, len(text), SLICE_CHARS):
            _without_passwords(text[at:at + SLICE_CHARS])
            if time.thread_time() - started > SCREEN_MAX_CPU_S:
                raise ScreenTooSlow
    return _without_passwords(text)  # whole: a password may run on over a line end


def screened_replay(part: ReplayPart) -> ReplayPart:
    """The part with the chat's messages and summary screened. They are many texts and share one limit
    of processor time. A part that cannot be screened, or that the marks made too long, says so in place
    of its content; the record itself is kept."""
    started = time.thread_time()

    def own(text: str | None) -> str | None:
        if text is None:
            return None
        text = screened(text)
        if time.thread_time() - started > SCREEN_MAX_CPU_S:
            raise ScreenTooSlow
        return text

    try:
        done = part.model_copy(update={
            "history": [m.model_copy(update={"content": own(m.content)}) for m in part.history],
            "summary": own(part.summary), "product": own(part.product), "version": own(part.version)})
    except Exception:  # noqa: BLE001 — whatever stopped the screen, the text is not sent
        return ReplayPart(not_kept="not_screened")
    return done if done.chars() <= REPLAY_MAX_CHARS else ReplayPart(not_kept="too_long")


def screened_record(record: AnswerRecord) -> AnswerRecord:
    """The record with what a person or the model wrote screened. Citations are the manuals' own;
    of its telemetry only the list of reads holds a name a person may have chosen."""
    telemetry = record.telemetry
    if isinstance(reads := telemetry.get("reads"), str):
        rows = [{**read, "target": read["target"] and screened(read["target"])} for read in json.loads(reads)]
        telemetry = {**telemetry, "reads": json.dumps(rows)}
    return record.model_copy(update={
        "query": screened(record.query), "answer": screened(record.answer),
        "script": None if record.script is None else screened(record.script),
        "telemetry": telemetry,
        "replay": None if record.replay is None else screened_replay(record.replay),
    })


def screened_rating(rating: Rating) -> Rating:
    # A mark can be longer than what it replaced, and the service refuses a comment over its limit.
    return rating.model_copy(update={"comment": screened(rating.comment)[:COMMENT_MAX_CHARS]})
