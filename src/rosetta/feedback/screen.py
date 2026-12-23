"""What may leave the agent for the feedback store while it also keeps live and failed turns
(ADR-0005): text without the passwords the product can recognise.

Three screens, each the owner of its forms, one after the other: the gateways' secret patterns, the
z/OS sign-on and command forms, and the passwords a sentence announces. A password that nothing
announces is not found; the notice in Open WebUI asks for none to be pasted."""

from __future__ import annotations

import json

from rosetta.agent.chat_compact import without_credentials
from rosetta.feedback.store import COMMENT_MAX_CHARS, AnswerRecord, Rating
from rosetta.gateways.common import clean_text
from rosetta.mcp.logon_screen import redact_logons, redact_operands


def screened(text: str) -> str:
    return without_credentials(clean_text(text, (redact_operands, redact_logons)))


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
    })


def screened_rating(rating: Rating) -> Rating:
    # A mark can be longer than what it replaced, and the service refuses a comment over its limit.
    return rating.model_copy(update={"comment": screened(rating.comment)[:COMMENT_MAX_CHARS]})
