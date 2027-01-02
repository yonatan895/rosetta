"""
title: Rosetta
author: rosetta
version: 0.1.0
required_open_webui_version: 0.13.4
license: Apache-2.0
description: The documentation corpus through the agent's /v1/chat, with its validated citations, abstention and verification state.
"""

# Open WebUI Pipe: a stateless translator to the agent's streaming POST /v1/chat; no
# tools, model calls, logging (but one line at load that names the changed limits) or other network. No identity leaves it: with z/OS reads on,
# only a keyed hash of the user id does (ZOS_AUDIT_ENV), plus the read secret. The frontmatter has no `requirements:` line:
# Open WebUI would pip-install at load time. Contract: docs/agent.md#openwebui-docs-pipe.
# With tool research on every call sends the same keyed hash, with z/OS reads on or off, plus the
# mode's secret in the read secret's place. With the group statement key set, each call also
# carries the names of the user's Open WebUI groups, signed, and no user. With AGENT_TLS_URL_ENV set
# (docs/agent.md#caller-model-keys) every call goes to that address over TLS, with the user's own
# model key when one is entered; the key is in no text, status, event or repr.

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import ssl
import textwrap
import time
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from typing import Annotated, Any, NamedTuple

import httpx
from pydantic import BaseModel, BeforeValidator, Field

OPEN_WEBUI_VERSION = "0.13.4"
CHAT_PATH = "/v1/chat"
ERROR_BODY_MAX_BYTES = 65536

Emitter = Callable[[dict[str, Any]], Awaitable[Any]]
# Anything Open WebUI could render as a link (scheme, bare `http`, `//`, `www.`).
_URL_LIKE = re.compile(r"\s*(?:http|www\.|//|[a-z][a-z0-9+.\-]*:)", re.IGNORECASE)

# Fixed user-visible texts: only the agent's stable `code` selects one, never its message.
_REJECTED = ("The documentation service rejected the request. Ask an administrator to check "
             "the Rosetta Pipe configuration.")
ERROR_MESSAGES: dict[str, str] = {
    "invalid_request": "The request was refused as invalid. Shorten or rephrase the question "
                       "and retry.",
    "prompt_budget_exceeded": "The question and conversation are too long for the model. "
                              "Start a new chat or shorten the question.",
    "upstream_error": "The documentation service could not complete this request. "
                      "Retry in a moment.",
    "model_timeout": "The reasoning model did not respond in time. Retry in a moment.",
    "rights_unproven": "Your rights to the manuals could not be checked, so this question was not answered. "
                       "Ask again. If it stays, tell the operators of Rosetta.",
    "deadline_exceeded": "The request took longer than the service allows. "
                         "Retry, or ask a narrower question.",
    "overloaded": "The documentation service is at capacity. Retry in a moment.",
    "not_configured": "The documentation service has no reasoning model configured. "
                      "Contact the operators.",
    "representation_unavailable": "The documentation index is not available right now. "
                                  "Retry later.",
    "internal": "The documentation service hit an internal error. Retry; if it persists, "
                "contact the operators.",
    "not_found": _REJECTED,
    "method_not_allowed": _REJECTED,
    "http_error": _REJECTED,
    "unsupported_reasoning_effort": "This deployment does not offer this answer depth. "
                                    "Choose another Rosetta model and retry.",
    # One text for every image refusal reason.
    "unsupported_image": "Rosetta could not use this image. Paste a screenshot of an accepted "
                         "type (PNG, JPEG or WebP by default), within the size and count "
                         "limits, in your latest message and retry.",
    # Refusals of the research_mode and tool_research fields, which this Pipe does not send: an agent's
    # own code is still never shown.
    "research_mode_disabled": "Research mode is not available in this deployment. "
                              "Choose another Rosetta model and retry.",
    # The same for the tool-research entry: the mode off, no tool in its catalogue, or the
    # secret and the tag not accepted (the agent gives one refusal for all three).
    "tool_research_disabled": "Tool research is not available in this deployment. "
                              "Choose another Rosetta model and retry.",
    # A chat whose model the operator took away.
    "model_not_served": "This model is not offered any more. Choose another Rosetta model to go on "
                        "with this chat.",
    # The state-of-play entry (its two refusals that can reach it; it always streams).
    "state_of_play_disabled": "State of play is not available in this deployment.",
    "state_of_play_observation_chat": "State of play is not available in this chat, because an "
                                      "answer in it read from z/OS. A summary would repeat that "
                                      "reading as if it were still true. Look at the system "
                                      "again instead.",
}
_ENTER_KEY = ("Open Controls in this chat, then Valves, choose Functions and Rosetta, enter your key under "
              "Model Key and save.")
# The caller's model key: the agent's refusals and the Pipe's own.
ERROR_MESSAGES |= {
    "model_key_missing": f"Rosetta needs a model key to answer. {_ENTER_KEY} If your department has a shared "
                         "key, ask an administrator to add you to its group.",
    "model_key_rejected": "Your model key was not accepted. It may be mistyped, expired or revoked. "
                          f"{_ENTER_KEY} To use your department's key instead, clear the field.",
    "model_key_not_allowed": "Your key does not allow this model. Choose another Rosetta model, or ask for "
                             "access to this one.",
    "model_key_budget_exceeded": "The budget of the model key is used up. Ask its owner to raise it, or use "
                                 "another key.",
    "model_key_rate_limited": "The model key has reached its rate limit. Retry in a moment.",
    "department_key_unavailable": "Your department's model key cannot be used right now. Contact the "
                                  f"operators, or use your own key. {_ENTER_KEY}",
    "model_key_insecure": _REJECTED,
}
KEY_UNREADABLE = f"Your saved Rosetta settings can no longer be read, so your model key is lost. {_ENTER_KEY}"
KEY_NOT_ENCRYPTED = ("Model keys cannot be used, because this service does not store them encrypted. "
                     "Contact the operators.")
UNREACHABLE = ("The documentation service could not be reached. Retry; if it persists, "
               "contact the operators.")
TRUNCATED = ("The answer stream ended before it completed. "
             "Treat any text above as incomplete and retry.")

# Asking once more (docs/agent.md#asking-once-more): when the connection to the agent broke, or could
# not be made, before any answer text was shown, the question is sent once more, by itself.
ASKING_AGAIN = "The connection was lost. Asking once more."
LOST = (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout)
# A dead pod leaves the agent's Service in about two seconds; until then a call can still be sent to it.
ASK_AGAIN_AFTER_S = 3.0
# The deployment's longest turn, set by the chart. Both calls end within it.
TURN_ENV = "RAG_TURN_SECONDS"
DEFAULT_TURN_S = 270.0
# The agent's steps (its progress kinds) that may run twice, because they change nothing outside. A
# step that changes something needs a kind of its own, which the agent states before the step on every
# entry and which never joins this set: a turn that reached any other kind is not asked again.
REPEATABLE_STEPS = frozenset({"search", "planning", "read", "answering", "compacting"})
# At a site where a chat may order jobs (the chart sets this with the systems file) a message that may be such an order is
# never sent twice, also when the agent was lost before it stated a step (docs/agent.md#zos-jobs). It takes more messages for
# an order than the agent does, and must: the worst is a question that its reader sends again.
ZOS_JOBS_ENV = "RAG_ZOS_JOBS"
JOB_STEP = "job"
_JOB_LIKE = re.compile(r"assembl|\bjobs? on\b|\b(?:of|for|delete|remove)\s+(?:(?:the|that|this)\s+)?(?:last\s+|same\s+)?(?:it\b|job\b|\W{0,3}J[0-9][0-9A-Z]{6}\b)", re.IGNORECASE)
# accepted 2026-12-25
JOB_LOST = ("The connection was lost while an order for a job on z/OS was being handled. It is not known whether a job was sent, and "
            "nothing was sent again. Before you order it once more, look: write \"jobs on\" and the name of the system.")
JOB_ANSWERED = "Answered by the job service of z/OS, without the manuals"
# proposed 2026-12-26
TASK_ANSWERED = "Answered by the service for tasks"
# The buttons under an answer about a task (docs/agent.md#task-buttons): the orders that the agent says fit next, in the row that Open
# WebUI has for follow-ups. A press sends the text as its user's next message, so only a whole order of these forms is one.
ORDERS_MAX = 5
_ORDER = re.compile(r"/(?:progress|resume|stop)(?: [0-9a-f]{8})?|(?:(?:agree|(?:result of|stop) program) [0-9a-f]{12}"
                    r"|result of J[0-9][0-9A-Z][ADT][0-9A-Z]{4})(?: on [A-Z0-9#$@]{1,8})?")
# Whatever the agent could read as an exact data set name in a question holds this.
_NAME_LIKE = re.compile(r"[A-Za-z0-9#$@-]\.[A-Za-z#$@]")
NO_TEXT_TURN = "Ask a question in plain text; attachments and images are not supported."
TRIMMED = "Earlier messages in this chat were not sent"
# The agent omitted the middle of an over-long question (`message_omitted_chars` > 0).
SHORTENED = "Your message was too long for the model; its middle part was not read"
# The agent's SAME_CODE_LINE (`same_code` in the final response). It is known when the answer has
# ended, so it opens the closing status, which stands above the answer.
SAME_CODE = "The code below is the same as in the previous answer."
# `investigation_needs_high`: the message asks for an investigation, which only High makes.
NEEDS_HIGH = "This was answered as an ordinary question: an investigation needs Rosetta – High."
DEFAULT_MAX_BODY_CHARS = 131072  # the agent's Settings.chat_max_body_chars default
# chat.message_max_chars of limits.yaml: the chart gives the agent the same value. While it is set,
# it is used and not the valve, which an admin may have stored before.
MAX_BODY_CHARS_ENV = "RAG_CHAT_MAX_BODY_CHARS"


def _deployed_limit(name: str, text: str, least: int, most: int) -> int | None:
    """A limit the deployment changed, None without one; anything else stops the load."""
    if not text:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,8}", text, re.ASCII) or not least <= int(text) <= most:
        raise ValueError(f"{name} (limits.yaml) must be a whole number from {least} to {most}")
    return int(text)


# The range is the deploy's (rosetta.limits, which this file cannot import; a test pins the two).
DEPLOYED_MAX_BODY_CHARS = _deployed_limit(
    "chat.message_max_chars", os.environ.get(MAX_BODY_CHARS_ENV, ""), 1000, 500000)
if DEPLOYED_MAX_BODY_CHARS not in (None, DEFAULT_MAX_BODY_CHARS):
    print(json.dumps({"action": "limits_changed", "limits": ["chat.message_max_chars"]}), flush=True)
# The last message alone exceeds the request-size guard; states the limit, never text.
TOO_LONG = ("This message is longer than the documentation service accepts "
            "({limit} characters). Shorten it and retry.")
NO_EXCERPT = "Excerpt text is not available in this response."
# Under the fixed text of a failed answer, before the passages the model had been given.
FOUND = "No answer was completed. These passages were found for your question:"
FOUND_LABEL = "found by the search, no answer completed"
# House guides: a corpus doc-id naming convention, not vendor parsing.
HOUSE_DOC_PREFIX = "HOUSE-"
HOUSE_NOTE = "house guidance"
TASK_REPLY = "Docs question"

# The answer levels as Open WebUI manifold entries (`<Function id>.<id>`), the whole picker
# (docs/agent.md#answer-levels). An entry's id is stored in chats and model grants, so it never changes;
# `level` is what the agent is told, and the deployment decides what a level means. A model row in Open
# WebUI, which an admin's grant makes, holds a name of its own and shows it in place of this one.
class Entry(NamedTuple):
    id: str
    level: str
    name: str


ENTRIES: tuple[Entry, ...] = (
    Entry("quick", "low", "Rosetta \N{EN DASH} Low"),
    Entry("standard", "medium", "Rosetta \N{EN DASH} Medium"),
    Entry("thorough", "high", "Rosetta \N{EN DASH} High"),
)
# An entry of an earlier release: `research` was the thorough one, any other answers at medium.
_LEVELS = {**{entry.id: entry.level for entry in ENTRIES}, "research": "high"}
OTHER_LEVEL = "medium"
# The levels whose model is not the first one, with what the Pipe needs of that model (set by the
# chart): {"high": {"images": true, "compact_at": 400000}}.
LEVELS_ENV = "RAG_LEVELS"

# The models a user chooses with Open WebUI's own /model (docs/agent.md#model-menu), each an entry
# `model.<its id>`, in the list's order; set by the chart from the models file's `menu`. The levels above
# then still answer the chats that have them. An entry's id never changes with the model's name or place.
MENU_ENV = "RAG_MENU"
MENU_ENTRY = "model."
LEVEL_NAMES = ("low", "medium", "high")
# The level of such a chat is the word after /effort in the first line of its last message that has a valid one.
# The Pipe answers a message of that line alone itself, and takes every such line and such an answer out of the
# chat before it counts, summarises or sends it. All texts: accepted 2026-12-28
EFFORT_COMMAND = "/effort"
EFFORT_SET = "Effort for this chat: "  # opens each of these answers, which are known by it
EFFORT_HOW = "To change it, write {commands}. A question on the next line is answered at once."
EFFORT_WRONG = "This model has no such effort, so nothing was changed."
EFFORT_FIXED = (f"{EFFORT_SET}fixed by its entry in the model list. Choose a model with /model first; "
                "/effort then holds for the rest of the chat.")
EFFORT_NOTE = "Effort: {level}"
EFFORT_NOT_OFFERED = "Effort: medium, because this model does not offer {level}"
NEEDS_EFFORT_HIGH = "This was answered as an ordinary question: an investigation needs /effort high."

# A message that begins with /context (docs/agent.md#context-command) is answered here, with or without a menu,
# and leaves the chat with its reply before that is counted, summarised or sent. Its numbers are those the agent
# put into the last frame of the newest answer: they stand in the data of that answer's closing status, which
# Open WebUI keeps with the message. RAG_CHAT_WINDOW is the agent's LLM_MAX_MODEL_LEN for the first model, set by
# the chart; RAG_LEVELS and RAG_MENU hold the `window` of the others. All texts: accepted 2026-12-28
_CONTEXT = re.compile(r"`*/context[!.,:;?\N{ARABIC QUESTION MARK}\N{FULLWIDTH QUESTION MARK}\N{INTERROBANG}]*(?=\s|`|\Z)(?P<rest>.*)",
                      re.IGNORECASE | re.DOTALL)
# While goals are reached (ADR-0029; the chart sets this with the agent's GOALS_URL) the line belongs to a task where its
# code follows or the chat shows one, and the agent answers it. Both are read as the agent reads them (goal_orders.py).
GOALS_ENV = "RAG_GOALS"
_TASK_CODE = re.compile(r"\s*(?:task\s+)?[0-9a-f]{8}(?![\w#$@])", re.IGNORECASE)
_TASK_HEAD = re.compile(r"\*\*Task [0-9a-f]{8} on \S+(?: as \S+)?: [a-z ]+\.\*\*.*")
WINDOW_ENV = "RAG_CHAT_WINDOW"
WINDOW_MAX_TOKENS = 1_048_576
CONTEXT_PARTS = {"manuals": "Manuals", "conversation": "This conversation", "live": "Live sources",
                 "other": "Instructions and your question"}
CONTEXT_ABOUT = ", estimated: the model server has not counted it"
CONTEXT_FILLS = "What fills it (estimated):"
CONTEXT_COMPACTS = "Compacts at about {at:,} tokens, live sources not counted. Compacted so far: {times}"
CONTEXT_NEVER = "This model's chats are not compacted: when there is no room, the oldest messages are left out"
CONTEXT_COUNTED = "Counted by the model server for the newest answer. Your next question adds to it."
CONTEXT_OLDER = ("These numbers are from an earlier answer, because the newer ones have no count. What was said since, and your next "
                 "question, add to it.")
CONTEXT_COMPACTED = "The chat was compacted after that answer, so your next question starts smaller."
CONTEXT_NO_ANSWER = "No answer in this chat has a count yet. The next answer brings one."
CONTEXT_TEMPORARY = "A temporary chat keeps no counts, so what fills it cannot be shown."
CONTEXT_NEWEST_OF = "The newest answer came from {writer}: {tokens}"
CONTEXT_OLDER_OF = "The newest answer with a count came from {writer}: {tokens}"
CONTEXT_GONE = "a model that is not offered any more"
CONTEXT_ALONE = "Only /context was read. Send your question as a message of its own."

# Follow-up searches of the manuals (ADR-0013) at the high level: the agent reports their count.
RESEARCH_MAX_SEARCHES = 7  # the agent's ceiling, first search included
RESEARCH_NOTE = "Searched the documentation {count} times"

# Live tools (ADR-0017 D4, D10): while RAG_TOOL_RESEARCH=true (the chart sets it with the agent's switch)
# every call proves that it comes from this Pipe, with the mode's own secret and one audit tag. The
# agent then offers the sources the user's signed groups permit, and none to a call without the proof.
TOOL_RESEARCH_ENV = "RAG_TOOL_RESEARCH"
# The mode's secret (the read secret's shape, never its value) travels in the read secret's
# header, in the read secret's place.
TOOL_RESEARCH_SECRET_ENV = "RAG_TOOL_RESEARCH_ENTRY_SECRET"
# With z/OS reads off the audit tag is keyed by this key; with them on, by the read's.
TOOL_RESEARCH_AUDIT_KEY_ENV = "RAG_TOOL_RESEARCH_AUDIT_KEY"

# State of play (docs/agent.md#state-of-play): a message of these words alone asks for the draft, while
# the Open WebUI pod has RAG_STATE_OF_PLAY=true (the chart sets it with the agent's switch). The
# whole chat is sent with `state_of_play: true` and never trimmed: a chat over the body cap gets
# one fixed line and no call, so the agent's z/OS check sees every message.
STATE_OF_PLAY_ENV = "RAG_STATE_OF_PLAY"
_STATE_OF_PLAY = re.compile(r"\s*state of play\s*[.!?]?\s*", re.IGNORECASE)
STATE_OF_PLAY_TOO_LONG = ("This chat is longer than a state of play can read ({limit} characters), "
                          "so none was written.")

# Chat auto-compact (docs/agent.md#chat-auto-compact): RAG_CHAT_COMPACT_AT_TOKENS is the agent's
# CHAT_COMPACT_AT_TOKENS for the first model, set by the chart; RAG_LEVELS holds that of a level
# with another model (`compact_at`). A long chat is then sent whole up to the characters a chat of the
# largest of these can have. When the agent has summarised the older part, the summary is a folded block in
# that answer: the Pipe checks it against the messages it covers and sends the block in their place.
# A block written for a smaller threshold than the asked model's stays in its answer, beside the
# messages: the agent then decides whether the chat needs it. Copies of agent/chat_compact.py's block (the Pipe cannot import the agent).
COMPACT_ENV = "RAG_CHAT_COMPACT_AT_TOKENS"
COMPACT_CHARS_PER_TOKEN = 8  # the agent's config.CHAT_COMPACT_CHARS_PER_TOKEN
COMPACT_MAX_TOKENS = 1_000_000
COMPACT_BLOCKS_TRIED = 4
_COMPACT_OPEN = ("<details>\n<summary>Earlier messages in this chat were summarised to make room. "
                 "The newest messages are kept word for word.</summary>\n\n")
_COMPACT_CLOSE = "\n</details>"
# The agent's chat_compact.FAILED_LINE, as it ends an answer (a test pins the two).
_COMPACT_FAILED = ("\n\nThe earlier part of this chat could not be summarised. The chat goes on; when it no "
                   "longer fits, the oldest messages are left out.")
_COMPACT_COVERS = re.compile(
    r"\ncovers=([1-9][0-9]{0,6}) kept=([1-9][0-9]{0,6}) check=([0-9a-f]{64}) at=([1-9][0-9]{0,6})\n"
    r"(`{3,})\n\Z", re.ASCII)

WORKING = "Searching the documentation…"
# Progress frames (ADR-0017 D6): empty `choices` and one `progress` object from the agent's
# closed vocabularies (agent/sse.py; a test pins this copy). Each is shown
# as one fixed status; a frame selects a text and gives a step number, nothing more.
PROGRESS_TEXTS: dict[tuple[str, str], str] = {
    ("search", "started"): WORKING,
    ("search", "done"): "Searched the documentation",
    ("planning", "started"): "Planning the next step…",
    ("planning", "done"): "Planned the next step",
    ("read", "started"): "Reading a live source…",
    ("read", "done"): "Live read finished",
    ("answering", "started"): "Writing the answer…",
    ("answering", "done"): "Answer written",
    ("compacting", "started"): "Summarising the earlier part of this chat…",
    ("compacting", "done"): "Summarised the earlier part of this chat",
    (JOB_STEP, "started"): "Handling an order for a job on z/OS…",  # accepted 2026-12-25
    (JOB_STEP, "done"): "Order for a job on z/OS handled",  # accepted 2026-12-25
}
PROGRESS = "Step {step}: {text}"
PROGRESS_MAX_STEP = 99
FAILED = "Request failed"
STATE_LABELS: dict[str, str] = {
    "insufficient_evidence": "Insufficient evidence — not operational guidance",
    "unverified_draft": "Unverified draft — no eligible citation",
    "generation_incomplete": "Incomplete generation — output was cut off",
}
UNKNOWN_STATE = "Unverified — verification state unknown"

# Hide the model's own unvalidated citations section; the agent appends its validated list.
# Copies of agent/cites.py patterns (the Pipe cannot import the agent); a test pins them equal.
_CITATIONS_HEADER = re.compile(
    r"^[^\S\r\n]*(?:#{1,6}[^\S\r\n]*)?[*_`]*Citations?[*_`]*:[*_`]*[^\S\r\n]*$",
    re.IGNORECASE | re.MULTILINE,
)
_ALIAS_HEADER = re.compile(
    r"^\s*(?:#{1,6}\s*)?[*_`]*(?:Sources?|References?)[*_`]*:[*_`]*\s*$",
    re.IGNORECASE,
)
# The agent's list marker, also as it shows an excerpt number (agent/excerpt_numbers.py).
_LIST_MARKER = re.compile(
    r"^(?:[-*•]\s+|\d+[.)]\s+|\[(?:#?\d+|\d+: not a supplied excerpt)\]:?\s*)+")
# A section line with a `, ` gap before a `, p. ` tail is a citation (a superset of cites.py).
_PAGE_TAIL = re.compile(r",\s+p\.\s")
_COMMA_GAP = re.compile(r",\s+.")
# Matches any prefix of a header line, so only such a line start is held.
_HEADER_START = re.compile(
    r"[^\S\n]*(?:#+[^\S\n]*)?[*_`]*([A-Za-z]*)([*_`]*:?[*_`]*[^\S\n]*)"
)
_HEADER_WORDS = ("citation", "citations", "source", "sources", "reference", "references")
HEADER_MAX_CHARS = 64  # a longer line is never treated as a header
HOLD_MAX_CHARS = 2048  # a longer undecided line inside a section is prose
_FENCES = ("```", "~~~")
INFERRED = "Inferred citations — bracket provenance, not grounding"
SCRIPT_REVIEW = "Human review required — draft script, not certified executable"

# Open WebUI gives a rating Action only the message content, so with RAG_ANSWER_REFERENCE=true
# an answer ends with this request-id line; rating_action.py reads it back.
REFERENCE_ENV = "RAG_ANSWER_REFERENCE"
REFERENCE_LINE = "\n\nAnswer reference: `{request_id}`"
_CHUNK_ID = re.compile(r"chatcmpl-([0-9a-f]{12})\Z")
_REQUEST_ID_KEY = "__request_id"  # set on `final` by _deltas, never by the agent

# References by source (docs/agent.md#references-by-source), while RAG_REFERENCES_BY_SOURCE=true: the numbers of an answer count
# from 1 by first appearance, each is the place of its excerpt among the sources sent (what Open WebUI opens for [n]), and one
# section grouped by document takes the place of the lists. Behind it stands a Markdown link definition, which a browser
# does not draw: with it the Pipe gives the agent the earlier answer as the agent wrote it.
BY_SOURCE_ENV = "RAG_REFERENCES_BY_SOURCE"
REFERENCES_HEADING = "### References"
NUMBER_ONLY = " · number only"
NUMBER_ONLY_MEANS = "“number only”: the text has the number, but the model did not list this page as a source."
NUMBER_ONLY_LABEL = "number only, not listed by the model"
NO_PAGE = "no page named"
NO_SUCH_EXCERPT = "**No excerpt**"
NO_SUCH_NUMBER = "the model wrote {index}, a number that no excerpt had"
NO_SUCH_TEXT = "The model was given no excerpt with this number."
READ_LIVE = "**{label}, read live**"
READ_IN_PART = ", in part"
# The agent's list with ANSWER_EXCERPT_NUMBERS_ENABLED (agent/excerpt_numbers.py NUMBERS_HEADING), which the section replaces.
_NUMBERS_LIST = re.compile(r"\n\n\*\*Excerpt numbers in the text\*\* \(placed by the model, not checked\):(?:\n- \[#[^\n]*)+")
# What Open WebUI makes a link of outside code (utils/marked/citation-extension.ts), the two forms the agent and its model
# write, and the start of any of them, which a stream holds back.
_LINKED = re.compile(r"\[[0-9]+(?:#[^,\]\s]+)?(?:,\s*[0-9]+(?:#[^,\]\s]+)?)*\]")
_SHOWN_NUMBERS = re.compile(r"\[#[0-9]{1,9}(?:,[ \t]?#[0-9]{1,9}){0,15}\]")
_TOLD_NUMBER = re.compile(r"\[[0-9]{1,9}: not a supplied excerpt\]")
_BARE_NUMBERS = re.compile(r"\[[0-9]{1,9}(?:,[ \t]?[0-9]{1,9}){0,15}\]")
_MARKER_BEGUN = re.compile(r"\[(?:[0-9]{1,9}: ?[a-z ]{0,24}|#?[0-9][^\s,\[\]`~]*(?:,[ \t]*#?[0-9][^\s,\[\]`~]*)*(?:,[ \t]*#?)?|#)?")
MARKER_MAX_CHARS = 208
_PIECE = re.compile(r"\n|`+|~+|\[|[^\n`~\[]+")
_LEAD = re.compile(r"[ \t>]*")
_LIST_LINE = re.compile(r"(?:[-*+]|[0-9]{1,9}[.)])[ \t]")
# The definition: the section's length, the place in it of each citation, then for each changed marker the characters since the
# one before, ' where a blank was put before it, and what stood there.
_KEPT_OPEN = '\n\n[rosetta-references]: # "'
_KEPT = re.compile(r'\n\n\[rosetta-references\]: # "([0-9]{1,7}) ([0-9,]*) ([^"\n]*)"')
_KEPT_MARKER = re.compile(r"([0-9]{1,8})('?)(?:([#=!])([0-9#, \t]+)|([eL])((?:[0-9]+:[0-9]+,?)*))")
_TAKEN_OUT = chr(0xE000)  # a private-use character, only within _without_small

# Whether the agent may record a turn (docs/agent.md#temporary-chats): it keeps none that this Pipe
# does not state as an ordinary chat's. An ordinary chat's call carries the header, which an older
# agent ignores. A temporary chat's carries `temporary_chat: true` instead, a field an older agent
# refuses: it would record the turn. Open WebUI's chat id decides and is never sent.
CHAT_HEADER = "X-Rosetta-Chat"
ORDINARY_CHAT = "ordinary"
_CHANNEL_CHAT = "channel:"  # Open WebUI keeps a channel's messages; `temporary:` and `local:` chats it does not

# Pasted images (RAG_CHAT_IMAGES=true, temporary chats only): only the last user turn's
# `data:image/` URLs are sent; earlier images are replaced by the agent's transcripts, carried
# in the answer, so nothing is re-sent and the Pipe stays stateless.
IMAGES_ENV = "RAG_CHAT_IMAGES"
DEFAULT_MAX_IMAGE_BYTES = 5242880  # the agent's Settings.chat_image_max_bytes default
DEFAULT_MAX_IMAGES = 3  # the agent's Settings.chat_image_max_count default
# The agent's IMAGE_ONLY_QUESTION length (agent images.py); a test pins the two.
IMAGE_ONLY_QUESTION_CHARS = 54
IMAGES_OFF = ("Rosetta does not read images in this deployment. Type the question, or the "
              "text from the screen, and retry.")
IMAGE_UNUSABLE = ("Rosetta reads pasted images only in a temporary chat. Paste the image into "
                  "a temporary chat, or type the text from the screen, and retry.")
TOO_MANY_IMAGES = "Attach at most {limit} images to one message and retry."
IMAGE_TOO_LARGE = "Each image must be at most {limit} MB. Paste a smaller screenshot and retry."
IMAGE_READ_FAILED = "An image could not be read, so the search did not use it"
EARLIER_IMAGE = "An earlier image was not re-sent"
# The chat holds live readings of earlier answers (`earlier_readings` of the final frame, counts
# only; docs/agent.md#reading-age). Not said while the oldest is under an hour old:
# its reader has just seen it, and a notice under every follow-up would stop being read.
READING_NOTICE_FROM_S = 3600
READING_SOURCES = {"zos": "z/OS", "splunk": "Splunk", "gitlab": "GitLab"}
READING_ONE = "This chat holds a {source} reading {age}. It may have changed."
READING_SEVERAL = "This chat holds {count} {source} readings{ages}. They may have changed."
IMAGE_READS_SUMMARY = "What Rosetta read from your image"
IMAGE_CARRIED = "[Image {index}, as read by the model]: {text}"
# Open WebUI v0.13.4's details tokenizer counts raw `<details` anywhere and html-decodes the
# block, so each transcript is escaped in a fence longer than any backtick run in it.
_READS_OPEN = f"\n\n<details>\n<summary>{IMAGE_READS_SUMMARY}</summary>\n"
_READS_CLOSE = "</details>"
_READ_HEAD = re.compile(r"\n\*\*Image ([1-9][0-9]?)\*\*\n\n(`{3,})\n")
_ESCAPES = (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"))
# The complete text of a compiled program below the answer (docs/agent.md#complete-text): folded, for the reader alone, and never
# sent back with the chat. What it says is escaped, so nothing in a program ends the block before this line.
_COMPLETE_OPEN = "\n\n<details>\n<summary>Complete text of "
_COMPLETE_CLOSE = "\n</details>"
# The chart of a call map (docs/agent.md#call-charts), folded and kept to the reader in the same way. Open WebUI draws a mermaid block.
_CHART_OPEN = "\n\n<details>\n<summary>Call chart of "
# Open WebUI's add_file_context block (utils/middleware.py); only that exact shape is removed.
_ATTACHED_FILES = re.compile(r"<attached_files>\n.*?\n</attached_files>\n\n", re.DOTALL)


# z/OS audit tag (ADR-0012 D3(d)), on only with RAG_ZOS_AUDIT_TAG=true: X-Zos-Audit-Tag is
# HMAC-SHA256(RAG_ZOS_AUDIT_KEY, user id). On without a long enough key or a user id: no call.
ZOS_AUDIT_ENV = "RAG_ZOS_AUDIT_TAG"
ZOS_AUDIT_KEY_ENV = "RAG_ZOS_AUDIT_KEY"
ZOS_AUDIT_HEADER = "X-Zos-Audit-Tag"
ZOS_AUDIT_KEY_MIN_BYTES = 32
# The read secret (ADR-0012 D3(e)): the agent plans a z/OS read only for a request carrying it,
# and only when it is at least 32 of A-Z a-z 0-9 _ - after stripping (the agent's rule too).
ZOS_PIPE_SECRET_ENV = "RAG_ZOS_PIPE_SECRET"
ZOS_PIPE_SECRET_HEADER = "X-Zos-Pipe-Secret"
_PIPE_SECRET = re.compile(r"[A-Za-z0-9_-]{32,}")
AUDIT_UNAVAILABLE = ("Rosetta cannot answer in this deployment: its z/OS audit setup is "
                     "incomplete. Contact the operators.")
# Status part for an answer whose prompt held live observation text (ADR-0017 D7): one part
# counting the observations of each source, in the order the agent's `observations` first
# names them; its single `zos_observation` counts as one z/OS read when the list holds none.
# The one z/OS read text is unchanged from before; the rest is proposed wording. A source missing from the label table shows under the generic label.
OBSERVATION_LABELS: dict[str, str] = {"zos": "z/OS", "splunk": "Splunk", "gitlab": "GitLab", "site": "site tool"}
OBSERVATION_GENERIC_LABEL = "live"
OBSERVATION_ONE = "a {label} observation"
OBSERVATION_MANY = "{count} {label} observations"
OBSERVATION_NOTE_ONE = "Includes {observations} — live text, not a manual citation"
OBSERVATION_NOTE_MANY = "Includes {observations} — live text, not manual citations"
_TEXT_OUTCOMES = ("complete", "truncated")


def audit_tag(key: bytes, user_id: str) -> str:
    """HMAC-SHA256 of the user id's UTF-8 bytes, as 64 lower-case hex."""
    return hmac.new(key, user_id.encode("utf-8"), hashlib.sha256).hexdigest()


def _audit_headers(user: object) -> dict[str, str] | None:
    """Extra headers: {} with the switch off, the tag (and usable secret) with it on,
    or None when on and no tag can be computed (no agent call)."""
    if os.environ.get(ZOS_AUDIT_ENV) != "true":
        return {}
    user_id = user.get("id") if isinstance(user, dict) else None
    try:
        key = os.environ.get(ZOS_AUDIT_KEY_ENV, "").strip().encode("utf-8")
        if len(key) < ZOS_AUDIT_KEY_MIN_BYTES or not isinstance(user_id, str) or not user_id:
            return None
        headers = {ZOS_AUDIT_HEADER: audit_tag(key, user_id)}
    except ValueError:  # an id or key that is not encodable text
        return None
    secret = os.environ.get(ZOS_PIPE_SECRET_ENV, "").strip()
    if _PIPE_SECRET.fullmatch(secret):
        headers[ZOS_PIPE_SECRET_HEADER] = secret
    return headers


def _tool_research_headers(user: object, audit: dict[str, str]) -> dict[str, str] | None:
    """The header pair of a call while tool research is on (ADR-0017 D4): one audit tag and the
    mode's own secret, in the pair the z/OS read uses. The mode's secret takes the secret
    header's place, so this call never carries the z/OS read's. The tag is `audit`'s (the
    z/OS read's) when that is on, so a user has one tag on every audit line; else the same
    keyed hash under the mode's key. None when the tag or the secret cannot be given: the
    call then goes without the proof, and the agent offers no live tool."""
    headers = {name: value for name, value in audit.items() if name == ZOS_AUDIT_HEADER}
    if not headers:
        user_id = user.get("id") if isinstance(user, dict) else None
        try:
            key = os.environ.get(TOOL_RESEARCH_AUDIT_KEY_ENV, "").strip().encode("utf-8")
            if len(key) < ZOS_AUDIT_KEY_MIN_BYTES or not isinstance(user_id, str) or not user_id:
                return None
            headers[ZOS_AUDIT_HEADER] = audit_tag(key, user_id)
        except ValueError:  # an id or key that is not encodable text
            return None
    secret = os.environ.get(TOOL_RESEARCH_SECRET_ENV, "").strip()
    if not _PIPE_SECRET.fullmatch(secret):
        return None
    headers[ZOS_PIPE_SECRET_HEADER] = secret
    return headers


# A user's groups (docs/agent.md#user-groups): stated to the agent in one signed header while the
# Open WebUI pod holds the statement key, for whatever the agent permits per group. Read from Open
# WebUI's group table for the signed-in user, never from the body, a valve or a setting. All of
# them are stated and none is judged here; a list that cannot be stated whole is a stated cause.
GROUP_KEY_ENV = "RAG_GROUP_STATEMENT_KEY"
GROUPS_HEADER = "X-Rosetta-Groups"
GROUPS_HEADER_MAX = 8192  # the agent's own bound (HEADER_MAX)
_GROUPS_VERSION = "v1"


async def _stated_groups(user: object) -> dict[str, Any]:
    """The user's direct groups by name. Open WebUI allows two groups of one name: a user in
    either would pass for a member of both, so the statement is then a cause. So is any failure
    to read the table."""
    try:
        from open_webui.models.groups import Groups  # type: ignore[import-not-found]

        mine = [group.name for group in await Groups.get_groups_by_member_id(user["id"])]  # type: ignore[index]
        every = [group.name for group in await Groups.get_all_groups()]
    except Exception:  # noqa: BLE001 - Open WebUI's database or a changed interface: no groups
        return {"cause": "lookup_failed"}
    if any(every.count(name) != 1 for name in mine):
        return {"cause": "ambiguous_name"}
    return {"groups": sorted(mine)}


def group_statement(key: bytes, stated: dict[str, Any], path: str, audit: str, body: bytes, *,
                    now: float, nonce: str) -> str:
    """The signed header value for one request: version, time, nonce, statement, HMAC-SHA256 over
    these with the route, the audit tag ("" without one) and the body's SHA-256 (the agent's
    `user_groups.signature`)."""
    text = base64.urlsafe_b64encode(json.dumps(stated, ensure_ascii=False).encode("utf-8")).decode("ascii")
    stamp = str(int(now))
    signed = "\n".join((_GROUPS_VERSION, stamp, nonce, path, audit, hashlib.sha256(body).hexdigest(), text))
    mac = hmac.new(key, signed.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{_GROUPS_VERSION}.{stamp}.{nonce}.{text}.{mac}"


async def _group_headers(user: object, path: str, audit: str, body: bytes) -> dict[str, str]:
    """The groups header of one call; {} while the pod holds no usable key."""
    key = os.environ.get(GROUP_KEY_ENV, "").strip()
    if not _PIPE_SECRET.fullmatch(key):
        return {}

    def signed(stated: dict[str, Any]) -> str:
        return group_statement(key.encode("ascii"), stated, path, audit, body, now=time.time(),
                               nonce=secrets.token_hex(16))

    stated = await _stated_groups(user)
    try:
        value = signed(stated)
    except ValueError:  # a name that is no encodable text
        value = signed({"cause": "lookup_failed"})
    return {GROUPS_HEADER: value if len(value) <= GROUPS_HEADER_MAX else signed({"cause": "too_long"})}


# The caller's model key (docs/agent.md#caller-model-keys). The chart sets the address, with the
# service CA, only while CALLER_MODEL_KEYS_ENABLED is on; the AGENT_URL valve is then not used, so an
# edit of it cannot send a key elsewhere.
AGENT_TLS_URL_ENV = "RAG_AGENT_TLS_URL"
SERVICE_CA = "/etc/rosetta/service-ca/service-ca.crt"
VALVE_ENCRYPTION_ENV = "ENABLE_VALVE_ENCRYPTION"
MODEL_KEY_HEADER = "X-Model-Key"
_MODEL_KEY = re.compile(r"[A-Za-z0-9._~+/=-]{16,512}")  # the agent's own check
_KEYS_ON = bool(os.environ.get(AGENT_TLS_URL_ENV))
# Open WebUI's ciphertext of settings that hold nothing is exactly this long.
_EMPTY_VALVES_LEN = 100


def _as_text(value: object) -> str:
    """Never raises: Open WebUI logs a validation error with the value it refused."""
    return value if isinstance(value, str) else ""


def _stored_valves(user: object, function_id: str) -> object:
    """The user's settings for this Function as Open WebUI's database holds them."""
    node: object = user
    for name in ("settings", "functions", "valves", function_id):
        node = node.get(name) if isinstance(node, dict) else getattr(node, name, None)
    return node


def _model_key(user: object, model: object) -> tuple[dict[str, str], str | None]:
    """The key header for this user's call, or the fixed text that ends the turn. A key that is
    entered but unusable never falls to the department's: the user would not learn of it."""
    valves = user.get("valves") if isinstance(user, dict) else None
    stored = _stored_valves(user, str(model).partition(".")[0])
    if isinstance(stored, str) and len(stored) > _EMPTY_VALVES_LEN and not getattr(
            valves, "model_fields_set", None):
        return {}, KEY_UNREADABLE  # webui-secret-key changed since the user saved them
    key = _valve(valves, "MODEL_KEY")
    if not key:
        return {}, None
    if os.environ.get(VALVE_ENCRYPTION_ENV, "").lower() != "true" or not isinstance(stored, str):
        return {}, KEY_NOT_ENCRYPTED
    if not _MODEL_KEY.fullmatch(key):
        return {}, ERROR_MESSAGES["model_key_rejected"]
    return {MODEL_KEY_HEADER: key}, None


def _agent_client(valve_url: str, timeout: httpx.Timeout,
                  transport: httpx.AsyncBaseTransport | None) -> httpx.AsyncClient:
    """The one client of the agent. Its certificate is checked against the service CA alone, read
    for each call, so a rotated CA is used without a restart."""
    if url := os.environ.get(AGENT_TLS_URL_ENV, ""):
        if not url.startswith("https://"):
            raise _Failure(_REJECTED, incomplete=False)
        return httpx.AsyncClient(
            base_url=url, timeout=timeout, transport=transport, trust_env=False,
            follow_redirects=False, verify=ssl.create_default_context(cafile=SERVICE_CA))
    return httpx.AsyncClient(base_url=valve_url.rstrip("/"), timeout=timeout, transport=transport,
                             trust_env=False, follow_redirects=False)


class _Failure(Exception):
    """A fixed user-visible failure; carries the fixed text, never upstream text."""

    def __init__(self, text: str, *, incomplete: bool, supplied: object = None) -> None:
        super().__init__(text)
        self.text = text
        self.incomplete = incomplete
        # The excerpts the model held when its answer failed (docs/agent.md#passages-of-a-failed-answer).
        self.found = [e for e in supplied if isinstance(e, dict)] if isinstance(supplied, list) else []


def _error_text(code: object) -> str:
    return ERROR_MESSAGES.get(code, UNREACHABLE) if isinstance(code, str) else UNREACHABLE


def _envelope_text(raw: bytes) -> str:
    try:
        body = json.loads(raw)
    except ValueError:
        return UNREACHABLE
    return _error_text(body.get("code")) if isinstance(body, dict) else UNREACHABLE


def _valve(valves: object, name: str) -> str:
    value = valves.get(name) if isinstance(valves, dict) else getattr(valves, name, None)
    return value.strip() if isinstance(value, str) else ""


def _temporary_chat(metadata: object) -> bool | None:
    """Whether the call belongs to a temporary chat; None when Open WebUI gave no chat id at all. A
    saved chat's id is a UUID and an API call without a chat has "", so any other prefix counts as
    a chat that is not kept."""
    chat_id = metadata.get("chat_id") if isinstance(metadata, dict) else None
    if not isinstance(chat_id, str):
        return None
    return ":" in chat_id and not chat_id.startswith(_CHANNEL_CHAT)


def _is_task(task: object, metadata: object, body: dict[str, Any]) -> bool:
    """A background task call; metadata and body are checked too, in case Open WebUI
    leaves the reserved `__task__` argument empty."""
    body_metadata = body.get("metadata")
    return any((
        task,
        isinstance(metadata, dict) and metadata.get("task"),
        body.get("task"),
        isinstance(body_metadata, dict) and body_metadata.get("task"),
    ))


def _text(content: object) -> str:
    """Text parts joined by newlines, minus Open WebUI's `<attached_files>` block."""
    if isinstance(content, str):
        if match := _ATTACHED_FILES.match(content):
            content = content[match.end():]
        return content if content.strip() else ""
    if not isinstance(content, list):
        return ""
    parts = [p.get("text") for p in content if isinstance(p, dict) and p.get("type") == "text"]
    joined = "\n".join(t for t in parts if isinstance(t, str) and t.strip()
                       and not _ATTACHED_FILES.fullmatch(t))
    return joined if joined.strip() else ""


def _image_urls(content: object) -> list[object]:
    if not isinstance(content, list):
        return []
    urls: list[object] = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "image_url":
            image = part.get("image_url")
            urls.append(image.get("url") if isinstance(image, dict) else image)
    return urls


def _decoded_bytes(url: str) -> int:
    """Decoded size of a base64 data URL by length arithmetic; 0 for any other shape."""
    header, comma, payload = url.partition(",")
    if not comma or not header.endswith(";base64"):
        return 0
    padding = min(len(payload) - len(payload.rstrip("=")), 2)
    return len(payload) * 3 // 4 - padding


def _escape(text: str) -> str:
    for raw, escaped in _ESCAPES:
        text = text.replace(raw, escaped)
    return text


def _unescape(text: str) -> str:
    for raw, escaped in reversed(_ESCAPES):
        text = text.replace(escaped, raw)
    return text


def _image_reads_block(final: dict[str, Any]) -> str:
    reads = final.get("image_reads")
    items = [(r["index"], r["text"]) for r in reads if isinstance(r, dict)
             and type(r.get("index")) is int and 1 <= r["index"] <= 99
             and isinstance(r.get("text"), str) and r["text"].strip()
             ] if isinstance(reads, list) else []
    if not items:
        return ""
    parts = [_READS_OPEN]
    for index, text in items:
        runs = [len(run) for run in re.findall("`+", text)]
        fence = "`" * max(3, max(runs, default=0) + 1)
        parts.append(f"\n**Image {index}**\n\n{fence}\n{_escape(text)}\n{fence}\n")
    parts.append(_READS_CLOSE)
    return "".join(parts)


def _split_reads(text: str) -> tuple[str, list[tuple[int, str]]]:
    """Text without its trailing image-reads block, and that block's transcripts
    ([] when absent or unparsable). Open WebUI trims history, so trailing whitespace is tolerated."""
    stripped = text.rstrip()
    start = stripped.rfind(_READS_OPEN)
    if start < 0 or not stripped.endswith(_READS_CLOSE):
        return text, []
    body = stripped[start + len(_READS_OPEN):-len(_READS_CLOSE)]
    reads: list[tuple[int, str]] = []
    pos = 0
    while pos < len(body):
        head = _READ_HEAD.match(body, pos)
        close = body.find(f"\n{head.group(2)}\n", head.end()) if head else -1
        if head is None or close < 0:
            reads = []
            break
        if transcript := _unescape(body[head.end():close]):
            reads.append((int(head.group(1)), transcript))
        pos = close + len(head.group(2)) + 2
    return stripped[:start], reads


def _fenced(text: str, language: str) -> str:
    fence = "`" * max(3, max(map(len, re.findall("`+", text)), default=0) + 1)
    return f"\n{fence}{language}\n{_escape(text)}\n{fence}\n"


def _complete_blocks(final: dict[str, Any]) -> str:
    """The complete texts of the programs that the user asked to see, each in a folded block: what it is and what is missing, then its text."""
    parts = []
    for one in given if isinstance(given := final.get("complete_texts"), list) else []:
        if not isinstance(one, dict) or not all(isinstance(one.get(name), str) for name in ("title", "head", "text", "language")):
            continue
        title = re.sub(r"[<>&\s]+", " ", one["title"])
        part = re.sub(r"[^A-Za-z0-9 ]", "", one["part"]) if isinstance(one.get("part"), str) else ""
        missing = one["text"] and one.get("lacks") != ""  # an agent that does not say it does not know
        stated = (f", {part}" if part else "") + (", with something missing" if missing else "" if one["text"] else ": not shown") + ('. Write "continue" for the next part' if one["text"] and one.get("goes_on") else "")
        # Its head too stands in a fence: a name in a program must not become a link, a picture or a heading.
        head = "\n".join(part for line in one["head"].split("\n") for part in textwrap.wrap(line, 90))
        language = one["language"] if one["language"].isalnum() else ""
        parts += [f"{_COMPLETE_OPEN}{title}{stated}</summary>\n", _fenced(head, "text"),
                  *([_fenced(one["text"], language)] if one["text"] else []), _COMPLETE_CLOSE]
    return "".join(parts)


def _chart_blocks(final: dict[str, Any]) -> str:
    """The charts of the call maps that the answer rests on, each in a folded block: how to read it and what is missing, then the chart."""
    parts = []
    for one in given if isinstance(given := final.get("call_charts"), list) else []:
        if not isinstance(one, dict) or not all(isinstance(one.get(name), str) for name in ("title", "head", "text")):
            continue
        title = re.sub(r"[<>&\s]+", " ", one["title"])
        stated = "" if one.get("lacks") == "" else ", NOT COMPLETE"  # an agent that does not say it does not know
        head = "\n".join(part for line in one["head"].split("\n") for part in textwrap.wrap(line, 90))
        parts += [f"{_CHART_OPEN}{title}{stated}</summary>\n", _fenced(head, "text"), _fenced(one["text"], "mermaid"), _COMPLETE_CLOSE]
    return "".join(parts)


def _without_folded(text: str) -> str:
    """An answer without those blocks. One that has no end, since the answer was cut there, goes with all that is behind it."""
    for opening in (_CHART_OPEN, _COMPLETE_OPEN):
        kept = []
        while (start := text.find(opening)) >= 0:
            kept.append(text[:start])
            end = text.find(_COMPLETE_CLOSE, start)
            text = "" if end < 0 else text[end + len(_COMPLETE_CLOSE):]
        text = "".join([*kept, text])
    return text


# An answer's end (docs/agent.md#docs-pipe): the reference line, after which only what chat auto-compact
# adds stands. Read from the end with plain searches, so the time grows with the text's length and
# no more. docs_pipe.py and rating_action.py hold the same lines; a test compares them.
_REFERENCE = re.compile(r"\n\nAnswer reference: `([0-9a-f]{12})`")
_REFERENCE_CHARS = 34
_ADDED = ("<details>\n<summary>Earlier messages in this chat were summarised ",
          "The earlier part of this chat could not be summarised.")


def split_reference(text: str) -> tuple[str, str | None, str]:
    """The answer without its reference line, the id in that line (None: it has none, and the text
    is returned whole), and what was added after it, whatever a person made of that since."""
    for at in (len(text), *(text.rfind(mark) for mark in _ADDED)):
        if at >= 0:
            body = text[:at].rstrip(" \t\r\n")
            if found := _REFERENCE.fullmatch(body[-_REFERENCE_CHARS:]):
                return body[:-_REFERENCE_CHARS], found.group(1), text[len(body):] if at < len(text) else ""
    return text, None, ""


class ChatLimits(NamedTuple):
    """What the entry's model takes: characters of a whole chat, characters of its last message,
    and the prompt size at which its chat is summarised (0: never)."""

    chat: int
    last: int
    at: int


def _threshold(value: object, most: int = COMPACT_MAX_TOKENS) -> int:
    """An auto-compact threshold, or a window, as the chart writes it; 0 for none and for anything else."""
    text = str(value)
    tokens = int(text) if re.fullmatch(r"[1-9][0-9]{0,6}", text, re.ASCII) else 0
    return tokens if tokens <= most else 0


def chat_limits(model: object, max_body_chars: int) -> ChatLimits:
    """The limits for the entry `model`, within the agent's own (`Settings.chat_body_limit`): its model's
    threshold, and with one the chat size of the largest threshold of a level or a model of the menu."""
    first = _threshold(os.environ.get(COMPACT_ENV, ""))
    others = {level: found["compact_at"] for level, found in other_levels().items()}
    menu = menu_models()
    chosen = menu.get(menu_id(model) or "")
    at = others.get(selected_level(model), first) if chosen is None else chosen["compact_at"]
    if not at:
        return ChatLimits(max_body_chars, max_body_chars, 0)
    largest = max([first, *others.values(), *(found["compact_at"] for found in menu.values())])
    return ChatLimits(max(max_body_chars, COMPACT_CHARS_PER_TOKEN * largest), max_body_chars, at)


def _take_compact(text: str) -> tuple[str, str]:
    """An answer without its summary blocks, and the last block ("" without one)."""
    block = ""
    kept: list[str] = []
    stop = len(text)
    while (start := text.rfind(_COMPACT_OPEN, 0, stop)) >= 0:
        end = text.find(_COMPACT_CLOSE, start, stop)
        if end < 0:
            break
        end += len(_COMPACT_CLOSE)
        block = block or text[start:end]
        kept.append(text[end:stop])
        stop = start
        while stop and text[stop - 1] == "\n":
            stop -= 1
    return text[:stop] + "".join(reversed(kept)), block


def _stored_answer(text: str) -> tuple[str, str, str]:
    """A stored answer without its reference line, its summary blocks, its charts and the complete texts of programs; the last
    summary block; and the line that a summary failed, which stands last and stays in the chat the agent reads."""
    body, _, added = split_reference(text)
    text, block = _take_compact(body + added)
    text = _as_the_agent_wrote(_without_folded(text))
    body = text.rstrip()
    if body.endswith(_COMPACT_FAILED):
        return body.removesuffix(_COMPACT_FAILED), block, _COMPACT_FAILED
    return text, block, ""


def _compact_covers(block: str) -> re.Match[str] | None:
    return _COMPACT_COVERS.search(block.removesuffix(_COMPACT_CLOSE))


def _chain(check: str, turns: list[dict[str, Any]]) -> str:
    """The digest of a summary block after `turns` more covered messages; "" before the first."""
    for turn in turns:
        text = turn["content"]
        head = f"{check}\n{turn['role']}\n{len(text)}\n"
        check = hashlib.sha256((head + text).encode("utf-8", "surrogatepass")).hexdigest()
    return check


def _newest_fitting(turns: list[dict[str, Any]], found: dict[int, re.Match[str]]) -> tuple[int, int] | None:
    """The newest of these blocks that fits the turns before it: its answer's place, and where the
    part it covers ends. None when none does (an earlier message was edited)."""
    for index in sorted(found, reverse=True)[:COMPACT_BLOCKS_TRIED]:
        end = index + 1 - int(found[index][2])
        start = end - int(found[index][1])
        if start >= 0 and _chain("", turns[start:end]) == found[index][3]:
            return index, end
    return None


def _compacted(turns: list[dict[str, Any]], blocks: dict[int, str], at: int, room: int) -> list[dict[str, Any]]:
    """The turns for a model with the threshold `at`: the covered part replaced by the newest block
    that fits it, as one leading assistant turn. A newer block written for a smaller threshold stays
    in its answer for the agent to weigh, while all of it is within `room` characters; over that
    it replaces the part it covers too."""
    found = {index: covers for index, block in blocks.items() if (covers := _compact_covers(block))}
    own = _newest_fitting(turns, {index: covers for index, covers in found.items() if int(covers[4]) >= at})
    place, start = own or (-1, 0)
    head = [] if own is None else [{"role": "assistant", "content": blocks[place]}]
    smaller = {index: found[index] for index in sorted(found) if index > place and int(found[index][4]) < at}
    beside = set(list(smaller)[-COMPACT_BLOCKS_TRIED:])
    whole = [*head, *({**turn, "content": f"{turn['content']}\n\n{blocks[index]}"} if index in beside else turn
                      for index, turn in enumerate(turns) if index >= start)]
    if not smaller or sum(_chars(turn["content"]) for turn in whole) <= room:
        return whole
    if (fits := _newest_fitting(turns, smaller)) is None:
        return [*head, *turns[start:]]
    return [{"role": "assistant", "content": blocks[fits[0]]}, *turns[fits[1]:]]


def _hidden_tool_turn(message: dict[str, Any]) -> bool:
    """Open WebUI (v0.13.1+, native function calling) replays tool pairs after the user's
    message, so a tool turn can be last; they are never sent."""
    role = message.get("role")
    return role == "tool" or (role == "assistant" and bool(message.get("tool_calls"))
                              and not _text(message.get("content")))


def _build(messages: object, user_valves: object, *, images_on: bool, max_images: int,
           max_image_bytes: int, limits: ChatLimits | None = None) -> tuple[dict[str, Any] | str, bool]:
    """(request body or fixed text instead of a call, whether an earlier image was dropped
    without its transcript)."""
    items = [m for m in messages if isinstance(m, dict) and not _hidden_tool_turn(m)] \
        if isinstance(messages, list) else []
    if not items or items[-1].get("role") != "user":
        return NO_TEXT_TURN, False
    last = items[-1].get("content")
    question, urls = _text(last), _image_urls(last)
    content: str | list[dict[str, Any]] = question
    if urls:
        if not images_on:
            return IMAGES_OFF, False
        if not all(isinstance(u, str) and u.startswith("data:image/") for u in urls):
            return IMAGE_UNUSABLE, False
        data_urls = [u for u in urls if isinstance(u, str)]
        if len(data_urls) > max_images:
            return TOO_MANY_IMAGES.format(limit=max_images), False
        if any(_decoded_bytes(u) > max_image_bytes for u in data_urls):
            return IMAGE_TOO_LARGE.format(limit=f"{max_image_bytes / 1048576:.3g}"), False
        content = ([{"type": "text", "text": question}] if question else []) + [
            {"type": "image_url", "image_url": {"url": u}} for u in data_urls]
    elif not question:
        return NO_TEXT_TURN, False
    turns: list[dict[str, Any]] = []
    blocks: dict[int, str] = {}
    dropped = False
    for i, message in enumerate(items[:-1]):
        role, text, block = message.get("role"), _text(message.get("content")), ""
        if role == "assistant":
            text, block, failed = _stored_answer(text)
            if i and items[i - 1].get("role") == "user" and _image_urls(
                    items[i - 1].get("content")):
                text = _split_reads(text)[0]
            text += failed
        elif role == "user" and (count := len(_image_urls(message.get("content")))):
            # Never re-send an earlier image: its carried transcript takes its place.
            following = items[i + 1]
            reads = (_split_reads(_stored_answer(_text(following.get("content")))[0])[1]
                     if following.get("role") == "assistant" else [])
            dropped = dropped or not set(range(1, count + 1)) <= {n for n, _ in reads}
            carried = [IMAGE_CARRIED.format(index=n, text=t) for n, t in reads]
            text = "\n\n".join([text, *carried] if text else carried)
        if role in ("user", "assistant") and text:
            if block:
                blocks[len(turns)] = block
            turns.append({"role": role, "content": text})
    chosen = {name: value for name in ("product", "version") if (value := _valve(user_valves, name))}
    if limits is not None and limits.at:
        room = limits.chat - _chars(content) - sum(len(value) for value in chosen.values())
        turns = _compacted(turns, blocks, limits.at, room)
    turns.append({"role": "user", "content": content})
    return {"messages": turns, "stream": True, **chosen}, dropped


def build_request(messages: object, user_valves: object) -> dict[str, Any] | None:
    """The agent ChatRequest body from Open WebUI messages, or None (no call) unless the
    last message is a user turn with text or, with images on, usable images."""
    built, _dropped = _build(messages, user_valves,
                             images_on=os.environ.get(IMAGES_ENV) == "true",
                             max_images=DEFAULT_MAX_IMAGES, max_image_bytes=DEFAULT_MAX_IMAGE_BYTES)
    return built if isinstance(built, dict) else None


def selected_level(model: object) -> str:
    """The level of model id `<Function id>.<entry id>`; medium for an entry not listed any more."""
    entry = model.split(".", 1)[1] if isinstance(model, str) and "." in model else ""
    return _LEVELS.get(entry, OTHER_LEVEL)


def asks_state_of_play(messages: object) -> bool:
    """Whether the newest message asks for a state of play, while the switch is on."""
    last = messages[-1] if isinstance(messages, list) and messages else None
    return (os.environ.get(STATE_OF_PLAY_ENV) == "true" and isinstance(last, dict) and last.get("role") == "user"
            and not _image_urls(last.get("content")) and _STATE_OF_PLAY.fullmatch(_text(last.get("content"))) is not None)


def other_levels() -> dict[str, dict[str, Any]]:
    """The levels whose model is not the first one, by name."""
    try:
        return {str(level): {"images": found.get("images") is True, "compact_at": _threshold(found.get("compact_at")),
                             "window": _threshold(found.get("window"), WINDOW_MAX_TOKENS)}
                for level, found in json.loads(os.environ.get(LEVELS_ENV) or "{}").items()}
    except (ValueError, AttributeError):
        return {}


def menu_models() -> dict[str, dict[str, Any]]:
    """The models of the menu by id, in the list's order; empty without a menu."""
    try:
        return {str(one["id"]): {"name": str(one["name"]), "images": one["images"] is True,
                                 "compact_at": _threshold(one["compact_at"]),
                                 "window": _threshold(one.get("window"), WINDOW_MAX_TOKENS),
                                 "levels": {name: one["levels"][name] for name in LEVEL_NAMES if name in one["levels"]}}
                for one in json.loads(os.environ.get(MENU_ENV) or "[]")}
    except (ValueError, KeyError, TypeError):
        return {}


def menu_id(model: object) -> str | None:
    """The model that the entry `<Function id>.model.<id>` names; None for any other entry."""
    entry = model.partition(".")[2] if isinstance(model, str) else ""
    return entry.removeprefix(MENU_ENTRY) if entry.startswith(MENU_ENTRY) else None


def _effort_line(message: object) -> tuple[str, str] | None:
    """The words after /effort in a user message's first line ("" for none), and the text below that line;
    None for a message that does not begin with it."""
    if not isinstance(message, dict) or message.get("role") != "user":
        return None
    first, _, rest = _text(message.get("content")).strip().partition("\n")
    command, *words = first.split() or [""]
    return (" ".join(words).lower(), rest.strip()) if command.lower() == EFFORT_COMMAND else None


def _effort_told(message: object) -> str:
    """This Pipe's own answer to an /effort line; "" for any other message."""
    text = _text(message.get("content")) if isinstance(message, dict) and message.get("role") == "assistant" else ""
    return text if text.startswith(EFFORT_SET) else ""


def _without_effort(messages: list[Any], offered: Collection[str]) -> tuple[list[Any], str | None]:
    """The chat as the agent may see it: no /effort line, and nothing this Pipe answered to one. With it the last
    word of those lines that names a level and was not refused, as the newest is unless it is `offered`. The
    newest message stays, less its line."""
    kept: list[Any] = []
    word: str | None = None
    for message, following in zip(messages, [*messages[1:], None], strict=True):
        if _effort_told(message):
            continue
        if (said := _effort_line(message)) is None:
            kept.append(message)
            continue
        told = _effort_told(following)
        if EFFORT_WRONG not in told and said[0] in (LEVEL_NAMES if following is not None else offered):
            word = said[0]
        others = [part for part in message["content"] if isinstance(part, dict) and part.get("type") != "text"] \
            if isinstance(message["content"], list) else []
        if not told and (said[1] or others) or following is None:
            text = [{"type": "text", "text": said[1]}] if said[1] else []
            kept.append({**message, "content": [*text, *others] if others else said[1]})
    return kept, word


def _effort_answer(chosen: dict[str, Any], level: str, *, wrong: bool) -> str:
    """What /effort says: the level of this chat, what each level of its model comes to, and how to change it."""
    lines = []
    for name, own in chosen["levels"].items():
        sent = " or ".join(own["sent"])
        steps = own.get("plan_steps")
        lines.append(f"- {'**' + name + '**' if name == level else name}: "
                     + (f"reasoning effort {sent}" + (", by the question" if len(own["sent"]) > 1 else "")
                        if sent else "this model is sent no reasoning effort")
                     + (f", at most {steps} planning step{'' if steps == 1 else 's'} for live sources" if steps else ""))
    names = [f"`{EFFORT_COMMAND} {name}`" for name in chosen["levels"]]
    commands = f"{', '.join(names[:-1])} or {names[-1]}" if len(names) > 1 else names[0]
    return (f"{EFFORT_SET}**{level}** ({chosen['name']})." + (f" {EFFORT_WRONG}" if wrong else "")
            + "\n\n" + "\n".join(lines) + "\n\n" + EFFORT_HOW.format(commands=commands))


def _visible(text: str) -> str:
    """The text without the signs that cannot be seen, such as marks of the writing direction."""
    return "".join(char for char in text if unicodedata.category(char) != "Cf").strip()


def _context_rest(message: object) -> str | None:
    """What follows /context in a user's message that begins with it; None for any other message."""
    if not isinstance(message, dict) or message.get("role") != "user":
        return None
    found = _CONTEXT.match(_visible(_text(message.get("content"))))
    return None if found is None else found["rest"].strip(" \t\r\n`")


def _shows_task(message: object) -> bool:
    """Whether an answer has the head of a task's page, outside code blocks."""
    fence = ""
    for line in map(_visible, _text(message.get("content")).split("\n")) if (
            isinstance(message, dict) and message.get("role") == "assistant") else ():
        if fence:
            fence = "" if line.startswith(fence) and not line.strip(fence[0]) else fence
        elif line.startswith(_FENCES):
            fence = line[:len(line) - len(line.lstrip(line[0]))]
        elif _TASK_HEAD.fullmatch(line):
            return True
    return False


def _context_of_task(messages: list[Any], rest: str, user_valves: object, limits: ChatLimits) -> bool:
    """Whether the newest message, /context, is for a task. A page counts only where it is still sent: of any other the
    agent knows no more."""
    if os.environ.get(GOALS_ENV) != "true":
        return False
    if _TASK_CODE.match(rest):
        return True
    built, _ = _build(messages, user_valves, images_on=False, max_images=0, max_image_bytes=0, limits=limits)
    sent = fit_chat(built, limits)[0] if isinstance(built, dict) else None
    return sent is not None and any(map(_shows_task, sent["messages"]))


def _without_context(messages: list[Any]) -> list[Any]:
    """The chat without the /context messages that were answered here, and the reply to each. A task's page stays, as after
    any other command."""
    asked = [_context_rest(message) is not None for message in messages]
    goals = os.environ.get(GOALS_ENV) == "true"
    kept: list[Any] = []
    for index, message in enumerate(messages):
        if index and asked[index - 1] and isinstance(message, dict) and message.get("role") == "assistant":
            if goals and _shows_task(message):
                kept += [messages[index - 1], message]
        elif not asked[index]:
            kept.append(message)
    return kept


def _held(value: object) -> dict[str, Any] | None:
    """What the agent said of a request's size, or None for anything that is not that: a person can write into
    the stored chat."""
    if not isinstance(value, dict):
        return None
    held = {name: value.get(name) for name in ("window", "prompt_tokens", "cached_tokens", *CONTEXT_PARTS) if name in value}
    if not {"window", *CONTEXT_PARTS} <= held.keys() or any(
            type(count) is not int or not (name in ("window", "prompt_tokens")) <= count <= 2 * WINDOW_MAX_TOKENS
            for name, count in held.items()):
        return None
    return held


async def _newest_held(metadata: object, user_id: object) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """The numbers of the newest answer above this message that has any, and the chat from that answer on, from the
    asker's own saved chat."""
    since: list[dict[str, Any]] = []
    if not isinstance(metadata, dict) or _temporary_chat(metadata) is not False or not isinstance(user_id, str):
        return None, since
    try:
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]

        history = (await Chats.get_chat_by_id_and_user_id(metadata["chat_id"], user_id)).chat["history"]
        messages, mine = history["messages"], metadata.get("message_id")
        at = messages[mine]["parentId"] if mine in messages else history.get("currentId")
        for _ in range(len(messages)):
            since.insert(0, messages[at])
            for status in reversed(messages[at].get("statusHistory") or []):
                if held := _held(status.get("context")):
                    model_id, level = (status["context"].get(name) for name in ("model_id", "level"))
                    return {**held, "model_id": model_id if model_id is None else str(model_id), "level": level} \
                        if level in LEVEL_NAMES else None, since
            at = messages[at]["parentId"]
    except Exception:  # noqa: BLE001 - no such chat, the first message, Open WebUI's database or a changed interface
        return None, since
    return None, since


def _covers(message: object) -> bool:
    """Whether a message of the chat is an answer with a summary of what stands before it."""
    return (isinstance(message, dict) and message.get("role") == "assistant"
            and _compact_covers(_take_compact(_text(message.get("content")))[1]) is not None)


async def _context_answer(messages: list[Any], model_id: str | None, level: str, at: int, metadata: object,
                          user_id: object) -> str:
    """What /context says of the model chosen now and of the newest answer that has numbers."""
    menu = menu_models()
    first = {"window": _threshold(os.environ.get(WINDOW_ENV, ""), WINDOW_MAX_TOKENS)}
    window = (menu.get(model_id or "") or other_levels().get(level, first))["window"]
    held, since = await _newest_held(metadata, user_id)
    # The counted answer and what came after it, less the commands: answers of whatever kind without numbers.
    since = _without_context(_without_effort(since, ())[0] if menu else since) if held else []
    older = sum(message.get("role") == "assistant" for message in since) > 1
    lines = [f"Model: {menu[model_id]['name']}, effort {level}" if model_id else f"Answer level: {level}"]
    size = f"Context window: {window:,} tokens" if window else ""
    if held:
        said, total = "prompt_tokens" in held, held.get("prompt_tokens", round(sum(held[name] for name in CONTEXT_PARTS), -2))
        tokens = f"{total:,} tokens" if said else f"about {total:,} tokens"
        if held["model_id"] == model_id and (model_id or held["level"] == level):
            window = window or held["window"]
            size = (f"Context: {tokens.removesuffix(' tokens')} of {window:,} tokens ({100 * total // window} %)"
                    + ("" if said else CONTEXT_ABOUT))
        else:
            writer = (f"the answer level {held['level']}" if held["model_id"] is None else
                      menu[held["model_id"]]["name"] if held["model_id"] in menu else CONTEXT_GONE)
            size += ((". " if size else "") + (CONTEXT_OLDER_OF if older else CONTEXT_NEWEST_OF).format(writer=writer, tokens=tokens)
                     + ("" if said else ", estimated"))
    times = sum(map(_covers, messages))
    lines += [*([size] if size else []), CONTEXT_COMPACTS.format(at=at, times=f"{times} time" + "s" * (times != 1)) if at else CONTEXT_NEVER]
    told = ["  \n".join(lines)]
    if held:
        # Rounded, because they are estimates; what then is nothing is left out.
        parts = {name: round(held[part], -3 if held[part] >= 10_000 else -2) for part, name in CONTEXT_PARTS.items()}
        if any(parts.values()):
            told.append("\n".join([CONTEXT_FILLS, *(f"- {name}: {tokens:,} tokens" for name, tokens in parts.items() if tokens)]))
        if "cached_tokens" in held:
            told.append(f"Taken from the model server's cache: {held['cached_tokens']:,} tokens")
        if at and any(map(_covers, since)):
            told.append(CONTEXT_COMPACTED)
        elif older:
            told.append(CONTEXT_OLDER)
        elif said:
            told.append(CONTEXT_COUNTED)
    else:
        told.append(CONTEXT_TEMPORARY if _temporary_chat(metadata) else CONTEXT_NO_ANSWER)
    return "\n\n".join(told)


def _progress_text(progress: object) -> str | None:
    """The fixed status of one progress object; None for anything outside the vocabulary."""
    if not isinstance(progress, dict):
        return None
    step, kind, state = progress.get("step"), progress.get("kind"), progress.get("state")
    if type(step) is not int or not 1 <= step <= PROGRESS_MAX_STEP:
        return None
    if not isinstance(kind, str) or not isinstance(state, str):
        return None
    text = PROGRESS_TEXTS.get((kind, state))
    return None if text is None else PROGRESS.format(step=step, text=text)


def _ago(seconds: int) -> str:
    """Hours below two days, else days; whole ones gone by."""
    hours = seconds // 3600
    if hours < 1:
        return "less than one hour ago"
    count, unit = (hours, "hour") if hours < 48 else (hours // 24, "day")
    return f"{count} {unit}{'' if count == 1 else 's'} ago"


def _readings_note(final: dict[str, Any]) -> str:
    """The notice on the live readings the chat holds; empty when there is none to give."""
    held = final.get("earlier_readings")
    if not isinstance(held, dict):
        return ""
    count, unknown, oldest, newest = (held.get(k) for k in ("count", "unknown", "oldest_s", "newest_s"))
    names = [READING_SOURCES[s] for s in held.get("sources") or () if s in READING_SOURCES]
    if type(count) is not int or type(unknown) is not int or not names or not 0 <= unknown <= count > 0:
        return ""
    source = " and ".join([", ".join(names[:-1]), names[-1]] if names[1:] else names)
    if unknown == count:
        ages = "of unknown age"
    elif type(oldest) is not int or type(newest) is not int:
        return ""
    elif unknown:
        ages = f"the oldest made {_ago(oldest)} and {unknown} of unknown age"
    elif oldest < READING_NOTICE_FROM_S:
        return ""
    elif _ago(oldest) == _ago(newest):
        ages = f"made {_ago(oldest)}"
    else:
        ages = f"the oldest made {_ago(oldest)} and the newest {_ago(newest)}"
    if count == 1:
        return READING_ONE.format(source=source, age=ages)
    return READING_SEVERAL.format(count=count, source=source, ages=(", " if ages.startswith("the") else " ") + ages)


def _research_note(final: dict[str, Any]) -> str:
    """The banner part of an answer with follow-up searches: the agent's count, never query text."""
    count = final.get("research_searches")
    return RESEARCH_NOTE.format(count=count) if type(count) is int and 1 < count <= RESEARCH_MAX_SEARCHES else ""


def _chars(content: str | list[dict[str, Any]]) -> int:
    """Characters of one turn as the agent counts them (image-only: its fixed question)."""
    if isinstance(content, str):
        return len(content)
    texts = [p["text"] for p in content if p.get("type") == "text"]
    if not texts:
        return IMAGE_ONLY_QUESTION_CHARS
    return sum(len(t) for t in texts) + len(texts) - 1


def fit_request(request: dict[str, Any], max_chars: int) -> tuple[dict[str, Any] | None, bool]:
    """Fit a request to the agent's body cap, counted as the agent counts it, dropping oldest
    turns and any leading assistant turn. Returns (request, trimmed); (None, False) when
    the last turn alone does not fit."""
    turns: list[dict[str, Any]] = request["messages"]
    budget = max_chars - sum(len(request.get(name, "")) for name in ("product", "version"))
    if _chars(turns[-1]["content"]) > budget:
        return None, False
    total = sum(_chars(t["content"]) for t in turns)
    start = 0
    while start < len(turns) - 1 and (total > budget or turns[start]["role"] != "user"):
        total -= _chars(turns[start]["content"])
        start += 1
    if start == 0:
        return request, False
    return {**request, "messages": turns[start:]}, True


def fit_chat(request: dict[str, Any], limits: ChatLimits) -> tuple[dict[str, Any] | None, bool]:
    """`fit_request` for the entry's limits. A leading summary block is never dropped: the oldest
    turns after it go first, and the block then says that it covers them too, so the next one
    fits the whole chat."""
    turns: list[dict[str, Any]] = request["messages"]
    if _chars(turns[-1]["content"]) > limits.last:
        return None, False
    first = turns[0]["content"]
    covers = (_compact_covers(first) if limits.at and len(turns) > 1 and isinstance(first, str)
              and first.startswith(_COMPACT_OPEN) else None)
    if covers is None:
        return fit_request(request, limits.chat)
    total = sum(_chars(t["content"]) for t in turns) + sum(
        len(request.get(name, "")) for name in ("product", "version"))
    start = 1
    while start < len(turns) - 1 and total > limits.chat:
        total -= _chars(turns[start]["content"])
        start += 1
    if start == 1:
        return request, False
    line = f"\ncovers={int(covers[1]) + start - 1} kept={covers[2]} check={_chain(covers[3], turns[1:start])}"
    head = f"{first[:covers.start()]}{line} at={covers[4]}\n{covers[5]}\n{_COMPACT_CLOSE}"
    return {**request, "messages": [{"role": "assistant", "content": head}, *turns[start:]]}, True


# At a site with several z/OS systems (the chart sets this with the systems file) a turn that leaves older
# messages out sends the user's own beside the chat (docs/agent.md#several-zos-systems): the agent finds the
# system named last in them. This Pipe judges no word of them.
ZOS_SYSTEMS_ENV = "RAG_ZOS_SYSTEMS"
LEFT_OUT_MAX_CHARS = 8000


def left_out(before: list[dict[str, Any]], sent: list[dict[str, Any]]) -> dict[str, Any]:
    """The user's messages in `before` that `fit_chat` did not send, as they are and oldest first. Over the
    bound the oldest go, each as a whole, and `complete` says so."""
    first = 1 if sent[0]["role"] == "assistant" else 0  # a leading summary block stays
    said: list[str] = []
    room = LEFT_OUT_MAX_CHARS
    for turn in reversed(before[first:first + len(before) - len(sent)]):
        if turn["role"] != "user":
            continue
        room -= len(turn["content"])
        if room < 0:
            return {"said": said[::-1], "complete": False}
        said.append(turn["content"])
    return {"said": said[::-1], "complete": True}


def _plain(value: object) -> object:
    if isinstance(value, str) and _URL_LIKE.match(value):
        return "Citation: " + value
    return value


def _source_events(final: dict[str, Any], label: str | None = None) -> list[dict[str, Any]]:
    citations = final.get("citations")
    if not isinstance(citations, list):
        return []
    supplied = [e for e in final.get("supplied_evidence") or [] if isinstance(e, dict)]
    base = label or ("inferred, not grounding" if final.get("citations_inferred") is True else "source-matched")
    mark_house = _source_matched(final)
    events: list[dict[str, Any]] = []
    for citation in citations:
        if not isinstance(citation, str):
            continue
        matches = [e for e in supplied if e.get("citation") == citation]
        house = mark_house and any(_is_house(e) for e in matches)
        label = f"{base}, {HOUSE_NOTE}" if house else base
        documents = [str(e.get("text", "")) for e in matches] or [NO_EXCERPT]
        metadata: list[dict[str, Any]] = [
            {"source": _plain(citation), "name": f"[{e.get('index')}] {_plain(citation)}",
             "doc_id": _plain(e.get("doc_id")), "page_label": e.get("page_label"),
             "product": e.get("product"), "version": e.get("version"), "label": label}
            for e in matches
        ] or [{"source": _plain(citation), "name": _plain(citation), "label": label}]
        doc_id = matches[0].get("doc_id") if matches else None
        name = _plain(citation)
        events.append({"type": "source", "data": {
            "source": {"name": f"{name} ({HOUSE_NOTE})" if house else name,
                       "id": _plain(doc_id if isinstance(doc_id, str) else citation)},
            "document": documents,
            "metadata": metadata,
        }})
    return events


def _is_house(excerpt: dict[str, Any]) -> bool:
    doc_id = excerpt.get("doc_id")
    return isinstance(doc_id, str) and doc_id.startswith(HOUSE_DOC_PREFIX)


def _cites_house(final: dict[str, Any], citations: list[Any]) -> bool:
    supplied = [e for e in final.get("supplied_evidence") or [] if isinstance(e, dict)]
    return any(_is_house(e) and e.get("citation") in citations for e in supplied)


def _source_matched(final: dict[str, Any]) -> bool:
    citations = final.get("citations")
    return (final.get("verification_state") == "accepted" and isinstance(citations, list)
            and bool(citations) and final.get("citations_inferred") is not True)


def _status_text(final: dict[str, Any]) -> str:
    if final.get("job") is True:
        return TASK_ANSWERED if final.get("goal") is True else JOB_ANSWERED
    state = final.get("verification_state")
    citations = final.get("citations")
    count = len(citations) if isinstance(citations, list) else 0
    if _source_matched(final) and isinstance(citations, list):
        parts = [f"Source-matched · {count} citation" + ("" if count == 1 else "s")
                 + (f" (incl. {HOUSE_NOTE})" if _cites_house(final, citations) else "")]
    else:
        parts = [STATE_LABELS.get(state, UNKNOWN_STATE) if isinstance(state, str)
                 else UNKNOWN_STATE]
    if note := _observation_note(final):
        parts.append(note)
    if final.get("citations_inferred") is True:
        parts.append(INFERRED)
    if final.get("script_review_required") is True:
        parts.append(SCRIPT_REVIEW)
    return " · ".join(parts)


def _observation_note(final: dict[str, Any]) -> str | None:
    """The live-observation part: every entry of `observations` whose text reached the prompt,
    counted per source label; the single `zos_observation` counts as one z/OS read when the list
    holds none. None when no observation text was in the prompt."""
    counts: dict[str, int] = {}
    entries = final.get("observations")
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and entry.get("outcome") in _TEXT_OUTCOMES:
            source = entry.get("source")
            label = (OBSERVATION_LABELS.get(source, OBSERVATION_GENERIC_LABEL)
                     if isinstance(source, str) else OBSERVATION_GENERIC_LABEL)
            counts[label] = counts.get(label, 0) + 1
    single = final.get("zos_observation")
    zos = OBSERVATION_LABELS["zos"]
    if isinstance(single, dict) and single.get("outcome") in _TEXT_OUTCOMES and zos not in counts:
        counts = {zos: 1, **counts}
    if not counts:
        return None
    named = [OBSERVATION_ONE.format(label=label) if count == 1
             else OBSERVATION_MANY.format(count=count, label=label)
             for label, count in counts.items()]
    listed = named[0] if len(named) == 1 else f"{', '.join(named[:-1])} and {named[-1]}"
    note = OBSERVATION_NOTE_ONE if sum(counts.values()) == 1 else OBSERVATION_NOTE_MANY
    return note.format(observations=listed)


def _offered(final: dict[str, Any]) -> list[str]:
    """The orders for the buttons, a stop last: Open WebUI writes the first one into the empty field when somebody presses Tab."""
    orders = final.get("orders")
    found = [one for one in orders if isinstance(one, str) and _ORDER.fullmatch(one)] if isinstance(orders, list) else []
    return sorted(found[:ORDERS_MAX], key=lambda one: one.startswith(("stop", "/stop")))


async def _store_offered(orders: list[str], metadata: object) -> None:
    """Store the orders in the saved answer, as Open WebUI stores follow-ups of its own. The event reaches open pages only, and a task can
    outlast them all."""
    chat, message = (metadata.get("chat_id"), metadata.get("message_id")) if isinstance(metadata, dict) else (None, None)
    if not (isinstance(chat, str) and chat and ":" not in chat and message):
        return
    try:
        from open_webui.models.chats import Chats  # type: ignore[import-not-found]

        await Chats.upsert_message_to_chat_by_id_and_message_id(chat, message, {"followUps": orders}, touch=False)
    except Exception:  # noqa: BLE001 - Open WebUI's database or a changed interface: no buttons after a reload
        return


def _validated_list(final: dict[str, Any]) -> str | None:
    """The validated-list delta as agent/app.py _chat_final_frames spells it; None without citations."""
    citations = final.get("citations")
    if not isinstance(citations, list) or not citations:
        return None
    if not all(isinstance(c, str) for c in citations):
        return None
    return "\n\n**Citations:**\n" + "\n".join(f"- {c}" for c in citations)


# Yielded by _deltas between an answer's end and the summary the agent then writes (compared by
# identity: never text of an answer).
SUMMARISING = "\x00summarising"


async def _whole_after_finish(
    lines: AsyncIterator[str], final: dict[str, Any],
) -> AsyncIterator[str]:
    """The lines; once the answer has finished (`final` is filled), a broken connection reads as
    the stream's end."""
    try:
        async for line in lines:
            yield line
    except httpx.HTTPError:
        if not final:
            raise
    if final:
        yield "data: [DONE]"


async def _within(lines: AsyncIterator[str], end: float) -> AsyncIterator[str]:
    """The lines of a second call until the turn's time is over (`end`, monotonic)."""
    while True:
        try:
            async with asyncio.timeout(end - time.monotonic()):
                line = await anext(lines)
        except StopAsyncIteration:
            return
        except TimeoutError:
            raise _Failure(ERROR_MESSAGES["deadline_exceeded"], incomplete=True) from None
        yield line


def _turn_seconds() -> float:
    try:
        seconds = float(os.environ.get(TURN_ENV, ""))
    except ValueError:
        return DEFAULT_TURN_S
    return seconds if 0 < seconds < float("inf") else DEFAULT_TURN_S


def _may_be_job(steps: set[str], request: dict[str, Any]) -> bool:
    """Whether a turn that was lost with `steps` begun ordered a job, or may have."""
    return JOB_STEP in steps or (not steps and os.environ.get(ZOS_JOBS_ENV) == "true"
                                 and _JOB_LIKE.search(_text(request["messages"][-1]["content"])) is not None)


def _may_run_twice(lost: Exception, steps: set[str], request: dict[str, Any]) -> bool:
    """Whether a turn whose connection was lost with `steps` begun may be asked again. A turn that
    is known to have begun a z/OS read, or may have, is not: each read is a logon with the one user
    everybody reads with, and a logon without an answer counts towards the stop of all logons
    (ADR-0012). An agent that states its steps states each read before it starts (a statement lost
    with the connection is not known here); one that stated none reads only a data set that the
    question names."""
    if isinstance(lost, NOT_SENT):
        return True  # the agent never had the question
    if not steps <= REPEATABLE_STEPS or _may_be_job(steps, request):
        return False
    if os.environ.get(ZOS_AUDIT_ENV) != "true":
        return True
    named = not steps and _NAME_LIKE.search(_text(request["messages"][-1]["content"]))
    return "read" not in steps and not named


async def _deltas(lines: AsyncIterator[str], final: dict[str, Any], agent_list: list[str],
                  progress: Callable[[str], Awaitable[None]] | None = None,
                  added: list[str] | None = None, steps: set[str] | None = None) -> AsyncIterator[str]:
    """Content deltas of a chat stream; `final` gets the terminal choice. Error, malformed,
    unfinished or [DONE]-less streams raise _Failure. At the terminal frame a held delta equal
    to the agent's validated list goes to `agent_list`, not model text; otherwise the list's
    rendering, if any, is added there. `progress`, when given, gets the fixed status of each
    progress frame; such a frame is never content. `added`, when given (chat auto-compact),
    gets what the agent adds after the terminal frame; SUMMARISING is yielded when it starts on
    that, and a stream that breaks from then on has lost only the addition. `steps`, when given,
    gets the kind of every progress frame, known or not."""
    finished = False
    held: str | None = None
    async for line in (lines if added is None else _whole_after_finish(lines, final)):
        if not line.startswith("data:"):
            continue  # blank lines, `:` keepalives, other SSE fields
        data = line[5:].strip()
        if data == "[DONE]":
            if not finished:
                break
            return
        try:
            frame = json.loads(data)
        except ValueError:
            frame = None
        if not isinstance(frame, dict):
            if held is not None:
                yield held
            raise _Failure(TRUNCATED, incomplete=True)
        if "error" in frame:
            if held is not None:
                yield held
            error = frame["error"]
            raise _Failure(_error_text(error.get("code") if isinstance(error, dict) else None),
                           incomplete=True, supplied=frame.get("supplied_evidence"))
        choices = frame.get("choices")
        if not isinstance(choices, list) or not choices:
            # An include_usage-style frame, or a progress frame.
            step = frame.get("progress")
            if isinstance(step, dict) and steps is not None:
                steps.add(str(step.get("kind")))
            if isinstance(step, dict) and step.get("kind") == "compacting":
                if added is not None and finished and step.get("state") == "started":
                    yield SUMMARISING
                continue
            if progress is not None and (shown := _progress_text(frame.get("progress"))):
                await progress(shown)
            continue
        choice = choices[0] if isinstance(choices[0], dict) else {}
        delta = choice.get("delta")
        content = delta.get("content") if isinstance(delta, dict) else None
        if finished and added is not None:
            if isinstance(content, str):
                added.append(content)
            continue
        if isinstance(content, str) and content:
            if held is not None:
                yield held
            held = content
        if choice.get("finish_reason") is not None:
            final.clear()
            final.update(choice)
            final.pop(_REQUEST_ID_KEY, None)  # only the chunk id may set it
            chunk_id = frame.get("id")
            if isinstance(chunk_id, str) and (match := _CHUNK_ID.match(chunk_id)):
                final[_REQUEST_ID_KEY] = match.group(1)
            finished = True
            rendering = _validated_list(final)
            if held is not None and held == rendering:
                agent_list.append(held)
            else:
                if held is not None:
                    yield held
                if rendering is not None and not agent_list:
                    agent_list.append(rendering)
            held = None
    if held is not None:
        yield held
    raise _Failure(TRUNCATED, incomplete=True)


def _citation_like(line: str) -> bool:
    """Linear: the last `, p. ` tail, and a `, ` gap before it."""
    tails = [m.start() for m in _PAGE_TAIL.finditer(line)]
    return bool(tails) and _COMMA_GAP.search(line, 0, tails[-1]) is not None


class _CitationsFilter:
    """Model text minus its own citations sections, delimited as agent/cites.py
    extract_body_and_citations does. Bounded: only the undecided current line is held
    (HEADER_MAX_CHARS outside a section, HOLD_MAX_CHARS inside)."""

    def __init__(self) -> None:
        self._line = ""  # the held, undecided start of the current line
        self._open = False  # the current line is prose and streams through
        self._head = ""  # the current line's first characters (fence check)
        self._fence = False
        self._section: str | None = None  # None, "canonical" or "alias"
        self._has_cites = False
        self._alias_header: str | None = None  # kept if prose follows it
        self._newlines = 0  # line ends not yet emitted
        self.emitted = False

    def feed(self, text: str) -> str:
        out: list[str] = []
        for i, part in enumerate(text.split("\n")):
            if i:
                self._end_line(out)
            if part:
                self._add(part, out)
        return "".join(out)

    def close(self) -> str:
        out: list[str] = []
        if not self._open and self._line:
            self._decide(self._line, out, terminated=False)
        self._line, self._open = "", False
        return "".join(out)

    def newlines(self) -> str:
        text, self._newlines = "\n" * self._newlines, 0
        return text

    def _emit(self, text: str, out: list[str]) -> None:
        if text:
            out.append("\n" * self._newlines + text)
            self._newlines = 0
            self.emitted = True

    def _add(self, part: str, out: list[str]) -> None:
        if len(self._head) < 8:
            self._head += part[: 8 - len(self._head)]
        if self._open:
            self._emit(part, out)
            return
        self._line += part
        if self._fence or not self._holdable(self._line):
            self._end_section(out)
            self._emit(self._line, out)
            self._line, self._open = "", True

    def _holdable(self, line: str) -> bool:
        if self._section is not None:
            return len(self._alias_header or "") + len(line) <= HOLD_MAX_CHARS
        match = _HEADER_START.fullmatch(line) if len(line) <= HEADER_MAX_CHARS else None
        if match is None:
            return False
        word = match.group(1).lower()
        return any(w == word if match.group(2) else w.startswith(word) for w in _HEADER_WORDS)

    def _end_line(self, out: list[str]) -> None:
        if self._open:
            self._newlines += 1
            self._open = False
        else:
            self._decide(self._line, out, terminated=True)
        if self._head.lstrip().startswith(_FENCES):
            self._fence = not self._fence
        self._line, self._head = "", ""

    def _end_section(self, out: list[str]) -> None:
        if self._section is not None and self._alias_header is not None:
            self._emit(self._alias_header, out)
            self._newlines += 1
        self._section, self._alias_header = None, None

    def _decide(self, raw: str, out: list[str], *, terminated: bool) -> None:
        line = raw.removesuffix("\r")
        if not self._fence and len(line) <= HEADER_MAX_CHARS:
            canonical = bool(_CITATIONS_HEADER.match(line))
            if canonical or _ALIAS_HEADER.match(line):
                self._section = "canonical" if canonical else "alias"
                self._alias_header = None if canonical else raw
                self._has_cites = False
                return
        if self._section is not None:
            stripped = line.strip()
            if not stripped:
                if self._has_cites:  # a blank after a citation ends the section
                    self._section, self._alias_header = None, None
                    self._newlines += 1
                return
            bullet = self._section == "canonical" and bool(_LIST_MARKER.match(stripped))
            if bullet or _citation_like(stripped):
                self._has_cites, self._alias_header = True, None
                return
            self._end_section(out)
        self._emit(raw, out)
        if terminated:
            self._newlines += 1

    # What references by source (`_BySource`) does otherwise.
    def rest(self, text: str) -> str:
        """Text of this Pipe behind the model's."""
        return text

    def listed(self, final: dict[str, Any], agent_list: list[str], pending: str) -> str:
        """The lists under the text, or its pending line ends."""
        return agent_list[0] if agent_list else pending

    def kept(self) -> str:
        return ""

    def sources(self, final: dict[str, Any], label: str | None = None) -> list[dict[str, Any]]:
        return _source_events(final, label)


class _Markers:
    """Every bracketed number of an answer that is not in code, in one pass over any split of the text. `put` gets each marker,
    its kind and whether another reference stands directly before it, and returns what is shown: "#" a reference that the agent
    checked, "=" one where it does not look, on a deep list line or behind a [#3] of the model's own, "!" one that it left because a number names no excerpt, "e" no
    reference, as in TBL[1]. Which place makes a reference, and what is code, is agent/excerpt_numbers.py's `References` (a test
    compares them); an indented line is code here only where Markdown draws it so."""

    def __init__(self, put: Callable[[str, str, bool], str]) -> None:
        self._put = put
        self._held = ""
        self._run = ("", 0)
        self._fence = ("", 0)
        self._begun = False  # the text has begun: Open WebUI takes the blanks before it away
        self.gap = 0  # characters shown since the last marker that was changed
        self._listed = False  # a list goes on
        self._after_blank = True  # before this line stood a blank one or indented code
        self._new_line()

    def _new_line(self) -> None:
        self._opened_here = self._closing = self._equals = self._after_reference = self._unsure = False
        self._span = self._indent = 0
        self._lead = True
        self._last = ("\n", "\n")
        self._ink = ""  # the line's first characters behind its blanks

    def feed(self, text: str, *, end: bool = False) -> str:
        source, self._held = self._held + text, ""
        out: list[str] = []
        at = 0
        while (token := _PIECE.match(source, at)) is not None:
            piece, start, at = token[0], token.start(), token.end()
            if piece[0] in "`~":
                if self._run[0] != piece[0]:
                    self._end_run()
                self._run = (piece[0], self._run[1] + len(piece))
                self._last = (piece[0], piece[0])
                self._ink = self._ink or piece
                self._after_reference = self._equals = False
            elif piece == "\n":
                self._end_line()
            elif piece == "[":
                self._end_run()
                begun = _MARKER_BEGUN.match(source, start)
                if not end and begun is not None and begun.end() == len(source) and len(source) - start < MARKER_MAX_CHARS:
                    self._held = source[start:]
                    break
                marker = _SHOWN_NUMBERS.match(source, start) or _TOLD_NUMBER.match(source, start) or _LINKED.match(source, start)
                if marker is None:
                    self._passed(piece)
                else:
                    (piece, kind), at = self._marker(marker[0]), marker.end()
                    if kind:
                        out.append(piece)
                        # Of an escaped marker only its first two characters count as changed.
                        self.gap = len(piece) - 2 if kind == "e" else 0
                        continue
            else:
                self._end_run()
                self._passed(piece)
            out.append(piece)
            counted = piece if self._begun else piece.lstrip()
            self._begun = self._begun or bool(counted)
            self.gap += len(counted)
        return "".join(out)

    def _marker(self, marker: str) -> tuple[str, str]:
        """What is shown for a marker, and its kind; "" where it stays as it is."""
        before, last = self._last
        adjacent = self._after_reference
        placed = not self._equals and (adjacent or last.isspace() or (last == "(" and before.isspace()))
        code = self._fence[1] or self._span or self._is_code()
        checked, told = marker[1] == "#", ":" in marker and _TOLD_NUMBER.fullmatch(marker) is not None
        kind = ""
        if not code and placed and (checked or _BARE_NUMBERS.fullmatch(marker)):
            kind = "#" if checked else "=" if self._indent >= 4 or self._unsure else "!"
        elif not code and not checked and not told and (last != "\\" or before == "\\"):
            kind = "e"
        shown = self._put(marker, kind, adjacent) if kind else marker
        self._passed("]")
        self._unsure = kind in ("#", "=")
        self._after_reference = kind in ("#", "=", "!") or (told and bool(placed))
        return shown, kind

    def _is_code(self) -> bool:
        return self._indent >= 4 and self._after_blank and not self._listed

    def _passed(self, text: str) -> None:
        if self._lead:
            lead = _LEAD.match(text)
            assert lead is not None
            blanks = lead[0].rpartition(">")
            self._indent = (0 if blanks[1] else self._indent) + len(blanks[2]) + 3 * blanks[2].count("\t")
            self._lead = lead.end() == len(text)
            self._ink = text[lead.end():][:12]
        elif len(self._ink) < 12:
            self._ink += text[:12]
        if ink := text.rstrip():
            self._closing = False
            self._equals = ink[-1] == "="
        self._last = (text[-2] if len(text) > 1 else self._last[1], text[-1])
        self._after_reference = self._unsure = False

    def _end_line(self) -> None:
        self._end_run()
        if self._closing:
            self._fence = ("", 0)
        code = self._is_code()
        if self._ink:
            self._listed = not code and (_LIST_LINE.match(self._ink) is not None or (self._listed and self._indent > 0))
        self._after_blank = not self._ink or code
        self._new_line()

    def _end_run(self) -> None:
        (mark, length), self._run = self._run, ("", 0)
        if not length:
            return
        lead, self._lead = self._lead, False
        self._closing = False
        if self._fence[1]:
            if not self._opened_here:
                self._closing = lead and mark == self._fence[0] and length >= self._fence[1]
            elif mark == "`" and (mark, length) == self._fence:
                self._fence = ("", 0)  # a span on one line
        elif length >= 3:
            self._fence, self._opened_here = (mark, length), True
        elif mark == "`":
            self._span = 0 if self._span == length else self._span or length


def _small_numbers(marker: str, numbers: dict[int, int]) -> str:
    """A reference with its excerpts' small numbers, which it gives in the order of their first appearance. Each stands alone:
    Open WebUI opens one source with one click only where no other number touches it."""
    indexes = dict.fromkeys(int(digits) for digits in re.findall("[0-9]+", marker))
    return " ".join(f"[{numbers.setdefault(index, len(numbers) + 1)}]" for index in indexes)


def _shown_marker(marker: str, kind: str, spaced: bool, numbers: dict[int, int]) -> str:
    if kind == "e":
        return "\\" + marker
    if kind == "!":
        return f"{marker[:-1]}: not {'all supplied excerpts' if ',' in marker else 'a supplied excerpt'}]"
    return " " * spaced + _small_numbers(marker, numbers)


def _unlinked(text: str) -> str:
    return _LINKED.sub(lambda m: "\\" + m[0], text)


def _linked(text: str) -> str:
    return re.sub(r"\\(?=\[[0-9])", "", text)


def _numbers_list(counted: str, numbers: dict[int, int], entries: list[_Entry]) -> str:
    """The agent's list of excerpt numbers (agent/excerpt_numbers.py `lines`), from the section's pages. `counted`: the
    excerpts in it with the place of the page in the section, where these are not the numbers of the text."""
    of_number = {number: place for place, entry in enumerate(entries) for number in entry.numbers}
    places = {int(index): int(place) for index, place in (one.split(":") for one in counted.split(","))} if counted else {
        index: of_number[number] for index, number in numbers.items() if number in of_number}
    by_cite: dict[str, list[int]] = {}
    for index in sorted(places):
        if places[index] < len(entries):
            by_cite.setdefault(entries[places[index]].cite, []).append(index)
    lines = "".join(f"\n- [{', '.join(f'#{index}' for index in numbered)}] {cite}" for cite, numbered in by_cite.items())
    return f"\n\n**Excerpt numbers in the text** (placed by the model, not checked):{lines}" if lines else ""


class _Entry(NamedTuple):
    numbers: list[int]
    cite: str
    listed: bool


def _section_entries(section: str) -> list[_Entry]:
    """The pages of the documents in a section, which stand first; what follows them has no number and is no citation."""
    found: list[_Entry] = []
    group = ""
    for line in section.split("\n"):
        if line == NO_SUCH_EXCERPT:
            break
        if line.startswith("**"):
            group = _linked(line[2:-2])
        elif line.startswith("- "):
            numbers = re.match(r"(?:\[[0-9]+\] )*", line[2:])
            assert numbers is not None
            listed = not line.endswith(NUMBER_ONLY)
            page = _linked(line[2 + numbers.end():].removesuffix("" if listed else NUMBER_ONLY))
            found.append(_Entry([int(n) for n in re.findall("[0-9]+", numbers[0])],
                                group if page == NO_PAGE else f"{group}, {page}", listed))
    return found


def _document(cite: str, excerpt: dict[str, Any] | None) -> str:
    """The part of a citation that names its document; the heading and the page follow it behind a comma."""
    named = f"{excerpt.get('doc_id')} {excerpt.get('title')}".strip() if excerpt else ""
    return named if named and (cite == named or cite.startswith(f"{named}, ")) else cite.split(", ", 1)[0]


def _live_groups(final: dict[str, Any]) -> list[str]:
    """What the answer read live, each read once, in a group for each source."""
    observations = final.get("observations")
    entries = [e for e in observations if isinstance(e, dict)] if isinstance(observations, list) else []
    single = final.get("zos_observation")
    if isinstance(single, dict) and not any(e.get("source") == "zos" for e in entries):
        entries.insert(0, {**single, "source": "zos"})
    groups: dict[str, dict[str, tuple[str, bool]]] = {}
    for entry in entries:
        if entry.get("outcome") not in _TEXT_OUTCOMES:
            continue
        label = OBSERVATION_LABELS.get(str(entry.get("source")), OBSERVATION_GENERIC_LABEL)
        name = " ".join(str(entry.get("target") or entry.get("tool") or label).split())
        reads = groups.setdefault(READ_LIVE.format(label=label.capitalize() if label.islower() else label), {})
        if name not in reads or reads[name][1]:
            when = entry.get("acquired_at")
            reads[name] = (f", {when}" if isinstance(when, str) else "", entry["outcome"] == "truncated")
    return [f"{head}\n" + "\n".join("- " + (_unlinked(name) if "`" in name else f"`{name}`") + when + READ_IN_PART * part
                                    for name, (when, part) in reads.items()) for head, reads in groups.items()]


def _as_the_agent_wrote(text: str) -> str:
    """An earlier answer with the agent's own markers and lists in place of the small numbers and the section."""
    kept = None
    start = text.rfind(_KEPT_OPEN)
    if start >= 0:
        kept = _KEPT.match(text, start)
    if kept is None:
        return _without_small(text) if os.environ.get(BY_SOURCE_ENV) == "true" else text
    cut = start - int(kept[1])
    body, section, rest = text[:max(cut, 0)], text[max(cut, 0):start], text[kept.end():]
    if section and not section.startswith(f"\n\n{REFERENCES_HEADING}\n"):  # somebody edited the answer
        body, _, section = text[:start].rpartition(f"\n\n{REFERENCES_HEADING}\n")
    entries = _section_entries(section)
    listed = [int(place) for place in kept[2].split(",") if place]
    cites = [entries[place].cite for place in listed if place < len(entries)]
    written = _written_body(body, kept[3], entries)
    return ((_without_small(body) if written is None else written)
            + ("\n\n**Citations:**\n" + "\n".join(f"- {cite}" for cite in cites) if cites else "") + rest)


def _written_body(body: str, markers: str, entries: list[_Entry]) -> str | None:
    """The body with each marker as it was; None where the body is not the one that was shown."""
    out = []
    numbers: dict[int, int] = {}
    at = len(body) - len(body.lstrip())
    out.append(body[:at])
    for one in markers.split(";") if markers else []:
        found = _KEPT_MARKER.fullmatch(one)
        if found is None:
            return None
        gap, spaced, kind, inner, other, counted = found.groups()
        out.append(body[at:at + int(gap)])
        at += int(gap)
        if other == "L":
            out.append(_numbers_list(counted, numbers, entries))
            continue
        if other == "e":
            shown, was = "\\[", "["
        else:
            was = f"[{inner}]"
            shown = _shown_marker(was, kind, bool(spaced), numbers)
        if body[at:at + len(shown)] != shown:
            return None
        out.append(was)
        at += len(shown)
    return "".join([*out, body[at:]])


def _without_small(text: str) -> str:
    """An answer that was stopped or edited, without the numbers that count from 1: they name no excerpt of the agent's."""
    seen = 0

    def put(marker: str, kind: str, _adjacent: bool) -> str:
        nonlocal seen
        if kind in "!=" and marker[1:-1].isdigit() and 1 <= int(marker[1:-1]) <= seen + 1:
            seen = max(seen, int(marker[1:-1]))
            return _TAKEN_OUT
        return marker

    left = re.sub(f"[ \t]?{_TAKEN_OUT}", "", _Markers(put).feed(text, end=True))
    return _linked(left) if seen else text


class _BySource(_CitationsFilter):
    """The same text with references by source (docs/agent.md#references-by-source)."""

    def __init__(self) -> None:
        super().__init__()
        self._markers = _Markers(self._put)
        self._numbers: dict[int, int] = {}  # an excerpt's index in the agent's list: its small number
        self._changed: list[str] = []
        self._list = ""  # the agent's list of excerpt numbers, which the section replaces
        self._references = ""
        self._places: list[int] = []

    def _put(self, marker: str, kind: str, adjacent: bool) -> str:
        spaced = adjacent and kind in "#="
        self._changed.append(f"{self._markers.gap}{chr(39) * spaced}{kind}{'' if kind == 'e' else marker[1:-1]}")
        return _shown_marker(marker, kind, spaced, self._numbers)

    def feed(self, text: str) -> str:
        shown = super().feed(text)
        if self._list or not _NUMBERS_LIST.fullmatch(text) or not shown.endswith(text):
            return self._markers.feed(shown)
        before = self.rest(shown.removesuffix(text))
        self._list = text
        self._changed.append(f"{self._markers.gap}L")
        self._markers.gap = 0
        return before

    def close(self) -> str:
        return self.rest(super().close())

    def newlines(self) -> str:
        return self.rest(super().newlines())

    def rest(self, text: str) -> str:
        return self._markers.feed(text, end=True)

    def listed(self, final: dict[str, Any], agent_list: list[str], pending: str) -> str:
        cites = list(dict.fromkeys(final["citations"])) if agent_list else []
        supplied = _by_index(final)
        pages: dict[str, dict[str, _Entry]] = {}
        unknown = []
        for index, number in self._numbers.items():
            excerpt = supplied.get(index)
            if excerpt is None:
                unknown.append(f"- [{number}] {NO_SUCH_NUMBER.format(index=index)}")
                continue
            cite = str(excerpt.get("citation"))
            group = pages.setdefault(_document(cite, excerpt), {})
            group.setdefault(cite, _Entry([], cite, cite in cites)).numbers.append(number)
        of_cite = {e.get("citation"): e for e in reversed(supplied.values())}
        for cite in cites:
            pages.setdefault(_document(cite, of_cite.get(cite)), {}).setdefault(cite, _Entry([], cite, True))
        groups = [f"**{_unlinked(document)}**\n" + "\n".join(
            "- " + "".join(f"[{number}] " for number in entry.numbers) + _unlinked(cite[len(document) + 2:] or NO_PAGE)
            + NUMBER_ONLY * (not entry.listed) for cite, entry in entries.items()) for document, entries in pages.items()]
        entries = [entry for group in pages.values() for entry in group.values()]
        groups += ["\n".join([NO_SUCH_EXCERPT, *unknown])] * bool(unknown) + _live_groups(final)
        groups += [NUMBER_ONLY_MEANS] * any(not entry.listed for entry in entries)
        places = {entry.cite: place for place, entry in enumerate(entries)}
        if groups:
            self._references = "\n\n".join(["", REFERENCES_HEADING, *groups])
            self._places = [places[cite] for cite in final["citations"]] if agent_list else []
        if self._list and _numbers_list("", self._numbers, entries) != self._list:
            # The agent counted numbers in the model's own hidden list, and none that the model wrote as [#3] itself.
            counted = [f"{index}:{places[cite]}" for shown, cite in re.findall(r"\n- \[([#0-9, ]+)\] ([^\n]*)", self._list)
                       if cite in places for index in re.findall("[0-9]+", shown)]
            self._changed = [one.replace("L", "L" + ",".join(counted)) for one in self._changed]
        return ("" if agent_list else pending) + self._references + self.kept()

    def kept(self) -> str:
        """What gives the agent its own text back (`_as_the_agent_wrote`), once; "" where nothing was changed."""
        changed, self._changed = self._changed, []
        section, self._references = self._references, ""
        if not changed and not section:
            return ""
        return f'{_KEPT_OPEN}{len(section)} {",".join(map(str, self._places))} {";".join(changed)}"'

    def sources(self, final: dict[str, Any], label: str | None = None) -> list[dict[str, Any]]:
        """One source for each number, in their order, so that Open WebUI opens the excerpt that the number stands for; then
        the cited passages that have none."""
        citations = final.get("citations")
        cites = citations if isinstance(citations, list) else []
        supplied = _by_index(final)
        events = []
        for index, number in self._numbers.items():
            excerpt = supplied.pop(index, None)
            own = f"excerpt-{index}"
            if excerpt is None:
                events.append({"type": "source", "data": {
                    "source": {"name": str(number), "id": own}, "document": [NO_SUCH_TEXT],
                    "metadata": [{"source": own, "name": str(number)}]}})
                continue
            cite = excerpt.get("citation")
            (event,) = _source_events({**final, "citations": [str(cite)], "supplied_evidence": [excerpt]},
                                      label if cite in cites else NUMBER_ONLY_LABEL)
            event["data"]["source"]["id"] = event["data"]["metadata"][0]["source"] = own
            # Open WebUI writes this name on the link, so it is the number alone; the page is named above the excerpt.
            event["data"]["source"]["name"] = event["data"]["metadata"][0]["name"] = str(number)
            event["data"]["document"] = [f"**{cite}**\n\n{excerpt.get('text', '')}"]
            events.append(event)
        numbered = {excerpt.get("citation") for index, excerpt in _by_index(final).items() if index in self._numbers}
        left = [cite for cite in cites if cite not in numbered or any(e.get("citation") == cite for e in supplied.values())]
        rest = _source_events({**final, "citations": left, "supplied_evidence": list(supplied.values())}, label)
        for metadata in (one for event in rest for one in event["data"]["metadata"]):
            metadata["name"] = metadata["source"]  # the agent's own number would be read as one of these
        return events + rest


def _by_index(final: dict[str, Any]) -> dict[Any, dict[str, Any]]:
    supplied = final.get("supplied_evidence")
    return {e.get("index"): e for e in reversed(supplied) if isinstance(e, dict)} if isinstance(supplied, list) else {}


def _answer_filter(draft: bool) -> _CitationsFilter:
    return _BySource() if os.environ.get(BY_SOURCE_ENV) == "true" and not draft else _CitationsFilter()


@asynccontextmanager
async def _sent(client: httpx.AsyncClient, call: httpx.Request, user: object) -> AsyncIterator[httpx.Response]:
    """`call` as `client.stream` sends it, with the user's groups signed over its audit tag and
    exact bytes."""
    call.headers.update(await _group_headers(user, CHAT_PATH, call.headers.get(ZOS_AUDIT_HEADER, ""), call.content))
    response = await client.send(call, stream=True)
    try:
        yield response
    finally:
        await response.aclose()


async def _chunks(texts: AsyncIterator[str]) -> AsyncIterator[dict[str, Any]]:
    """Each text as an OpenAI chunk dict: Open WebUI forwards a yielded `data:` string as a
    raw SSE frame, so a model delta as a string could forge an event."""
    async for text in texts:
        yield {"object": "chat.completion.chunk",
               "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}


class Pipe:
    class Valves(BaseModel):
        AGENT_URL: str = Field(
            default="http://rag-agent:8080",
            description="Agent base URL (in-cluster Service). The only host this Pipe calls.",
        )
        TIMEOUT_S: float = Field(
            default=300.0, gt=0,
            description="Read timeout for one answer, seconds (connect is bounded at 10 s).",
        )
        MAX_BODY_CHARS: int = Field(
            default=DEFAULT_MAX_BODY_CHARS, ge=1000, le=1048576,
            description="Request body cap in characters. Must equal the deployed agent's "
                        "chat_max_body_chars; older turns are dropped to fit it. Not used while the "
                        "deployment sets chat.message_max_chars.",
        )
        MAX_IMAGE_BYTES: int = Field(
            default=DEFAULT_MAX_IMAGE_BYTES, ge=1024, le=20971520,
            description="Per-image cap in decoded bytes (pasted images, RAG_CHAT_IMAGES). "
                        "Must equal the deployed agent's chat_image_max_bytes.",
        )
        MAX_IMAGES: int = Field(
            default=DEFAULT_MAX_IMAGES, ge=1, le=8,
            description="Images per message (pasted images, RAG_CHAT_IMAGES). Must equal "
                        "the deployed agent's chat_image_max_count.",
        )

    class UserValves(BaseModel):
        product: str = Field(default="", description="Restrict answers to this product.")
        version: str = Field(default="", description="Restrict answers to this version.")
        if _KEYS_ON:
            MODEL_KEY: Annotated[str, BeforeValidator(_as_text)] = Field(
                default="", repr=False, json_schema_extra={"input": {"type": "password"}},
                description="Your own LiteLLM key. Rosetta's reasoning model is then called with it. "
                            "Clear it to use your department's key.")

    def __init__(self) -> None:
        self.valves = self.Valves()
        # Tests inject a fake agent here; Open WebUI never sets it.
        self._transport: httpx.AsyncBaseTransport | None = None

    def pipes(self) -> list[dict[str, str]]:
        return [*({"id": f"{MENU_ENTRY}{name}", "name": found["name"]} for name, found in menu_models().items()),
                *({"id": entry.id, "name": entry.name} for entry in ENTRIES)]

    async def pipe(
        self,
        body: dict[str, Any],
        __user__: dict[str, Any] | None = None,
        __event_emitter__: Emitter | None = None,
        __task__: str | None = None,
        __metadata__: dict[str, Any] | None = None,
    ) -> str | AsyncIterator[dict[str, Any]]:
        if _is_task(__task__, __metadata__, body):
            # Never an agent call: it would retrieve, record a turn and carry user content.
            return TASK_REPLY
        user_valves = (__user__ or {}).get("valves")
        level, effort = selected_level(body.get("model")), ""
        messages, menu, model_id = body.get("messages"), menu_models(), menu_id(body.get("model"))
        chosen = menu.get(model_id or "")
        if model_id is not None and chosen is None:
            return ERROR_MESSAGES["model_not_served"]
        if menu and isinstance(messages, list) and messages:
            said = _effort_line(messages[-1])
            if chosen is None and said is not None:
                return EFFORT_FIXED
            messages, word = _without_effort(messages, () if chosen is None else chosen["levels"])
            if chosen is not None:
                wrong = said is not None and said[0] not in ("", *chosen["levels"])
                level = word if word in chosen["levels"] else OTHER_LEVEL
                effort = (EFFORT_NOTE if word in (None, level) else EFFORT_NOT_OFFERED).format(level=word or level)
                if said is not None and (wrong or not said[1] and not _image_urls(messages[-1]["content"])):
                    return _effort_answer(chosen, level, wrong=wrong)
        if isinstance(messages, list) and messages:
            last, rest = messages[-1], _context_rest(messages[-1])
            messages = _without_context(messages)
            if rest is not None:
                limits = chat_limits(body.get("model"), DEPLOYED_MAX_BODY_CHARS or self.valves.MAX_BODY_CHARS)
                if not _context_of_task([*messages, last], rest, user_valves, limits):
                    told = await _context_answer(messages, model_id, level, limits.at, __metadata__, (__user__ or {}).get("id"))
                    return f"{told}\n\n{CONTEXT_ALONE}" if rest or _image_urls(last["content"]) else told
                messages.append(last)
        images_on = chosen["images"] if chosen is not None else other_levels().get(
            level, {"images": os.environ.get(IMAGES_ENV) == "true"})["images"]
        limits = chat_limits(body.get("model"), DEPLOYED_MAX_BODY_CHARS or self.valves.MAX_BODY_CHARS)
        draft = asks_state_of_play(messages)  # it reads the whole chat, never a summary
        built, earlier_dropped = _build(
            messages, user_valves, images_on=images_on,
            max_images=self.valves.MAX_IMAGES, max_image_bytes=self.valves.MAX_IMAGE_BYTES,
            limits=None if draft else limits)
        request = built if isinstance(built, dict) else None
        if request is None:  # a fixed text instead of a call
            return built if isinstance(built, str) else NO_TEXT_TURN
        request["level"] = level
        if chosen is not None:
            request["model_id"] = model_id
        if draft:
            request["state_of_play"] = True
            size = sum(_chars(t["content"]) for t in request["messages"]) + sum(
                len(request.get(name, "")) for name in ("product", "version"))
            if size > limits.chat:
                return STATE_OF_PLAY_TOO_LONG.format(limit=limits.chat)
            trimmed = False
        else:
            whole = request["messages"]
            request, trimmed = fit_chat(request, limits)
            if request is None:
                return TOO_LONG.format(limit=limits.last)
            if trimmed and os.environ.get(ZOS_SYSTEMS_ENV) == "true":
                left = left_out(whole, request["messages"])
                if left["said"] or not left["complete"]:
                    request["left_out"] = left
        audit = _audit_headers(__user__)
        if audit is None:
            return AUDIT_UNAVAILABLE
        if os.environ.get(TOOL_RESEARCH_ENV) == "true":
            audit = _tool_research_headers(__user__, audit) or audit
        if _KEYS_ON:
            key, refused = _model_key(__user__, body.get("model"))
            if refused is not None:
                return refused
            audit = {**audit, **key}
        temporary = _temporary_chat(__metadata__)
        if temporary:
            request["temporary_chat"] = True
        elif temporary is False:
            audit = {CHAT_HEADER: ORDINARY_CHAT, **audit}
        answer = self._answer(request, __event_emitter__, trimmed,
                              earlier_dropped=earlier_dropped, images_on=images_on, audit=audit,
                              draft=draft, user=__user__, metadata=__metadata__,
                              compact=limits.at > 0 and not draft, rateable=temporary is False, effort=effort)
        if body.get("stream") is True:
            return _chunks(answer)
        return "".join([text async for text in answer])

    @staticmethod
    def _ending(final: dict[str, Any], agent_list: list[str], images_on: bool,
                shown: _CitationsFilter, rateable: bool) -> str:
        """What follows the model's text: the validated list, the charts of call maps, the complete texts of programs, the image reads, and
        the reference line last (the rating Action reads it there). They replace pending line ends."""
        request_id = final.get(_REQUEST_ID_KEY)
        # No reference on a turn kept out of the feedback store (ADR-0012 D6, a temporary chat): it
        # cannot be rated.
        reference = (REFERENCE_LINE.format(request_id=request_id)
                     if rateable and os.environ.get(REFERENCE_ENV) == "true" and isinstance(request_id, str)
                     and final.get("feedback_suppressed") is not True
                     else "")
        reads = _image_reads_block(final) if images_on else ""
        complete = _chart_blocks(final) + _complete_blocks(final)
        pending = "" if reference or reads or complete else shown.newlines()
        return shown.listed(final, agent_list, pending) + complete + reads + reference

    @staticmethod
    def _verdict(final: dict[str, Any], images_on: bool, earlier_dropped: bool, trimmed: bool, effort: str) -> str:
        omitted = final.get("message_omitted_chars")
        shortened = type(omitted) is int and omitted > 0
        read_failed = images_on and final.get("image_read_failed") is True
        # The agent had no room for older messages (docs/agent.md#chat-auto-compact).
        left_out = final.get("turns_omitted")
        trimmed = trimmed or (type(left_out) is int and left_out > 0)
        readings, searches = _readings_note(final), _research_note(final)
        return ((f"{SAME_CODE} · " if final.get("same_code") is True else "") + _status_text(final)
                + (f" · {searches}" if searches else "")
                + (f" · {effort}" if effort and final.get("job") is not True else "")  # a task has a model and an effort of its own
                + (f" · {NEEDS_EFFORT_HIGH if effort else NEEDS_HIGH}" if final.get("investigation_needs_high") is True else "")
                + (f" · {SHORTENED}" if shortened else "")
                + (f" · {IMAGE_READ_FAILED}" if read_failed else "")
                + (f" · {EARLIER_IMAGE}" if earlier_dropped else "")
                + (f" · {TRIMMED}" if trimmed else "")
                + (f" · {readings}" if readings else ""))

    async def _answer(self, request: dict[str, Any], emit: Emitter | None,
                      trimmed: bool = False, *, earlier_dropped: bool = False,
                      images_on: bool = False,
                      audit: dict[str, str] | None = None,
                      draft: bool = False, user: object = None, metadata: object = None,
                      compact: bool = False, rateable: bool = False, effort: str = "") -> AsyncIterator[str]:
        async def event(payload: dict[str, Any]) -> None:
            if emit is None:
                return
            try:
                await emit(payload)
            except Exception:  # noqa: BLE001 - Open WebUI's emitter, not our state
                return  # a lost banner must not fail or leak into the answer

        last_status: str | None = None

        async def status(text: str, done: bool) -> None:
            nonlocal last_status
            last_status = text
            held = {"context": {**found, "model_id": request.get("model_id"), "level": request["level"]}} \
                if done and (found := _held(final.get("context"))) else {}
            await event({"type": "status", "data": {"description": text, "done": done, **held}})

        async def step(text: str) -> None:
            # The Pipe's own first status already states the first step: neither it nor the status
            # on show is shown twice.
            if text not in (last_status, PROGRESS.format(step=1, text=WORKING)):
                await status(text, False)

        shown = _answer_filter(draft)
        verdict: str | None = None  # stated already, before the wait for a summary
        stated_again = False
        started, turn_s = time.monotonic(), _turn_seconds()
        steps: set[str] = set()
        final: dict[str, Any] = {}
        try:
            if trimmed:
                await status(TRIMMED, False)
            if earlier_dropped:
                await status(EARLIER_IMAGE, False)
            # A state of play searches nothing: no first status.
            if not draft:
                await status(WORKING, False)
            end: float | None = None  # when the turn's time is over; set for the second call
            while True:
                agent_list: list[str] = []
                added: list[str] = []
                steps = set()
                wait_s = self.valves.TIMEOUT_S if end is None else min(
                    self.valves.TIMEOUT_S, end - time.monotonic())
                timeout = httpx.Timeout(wait_s, connect=min(10.0, wait_s))
                try:
                    # Each call is a new connection, signed anew: the agent takes a group statement once.
                    async with (
                        _agent_client(self.valves.AGENT_URL, timeout, self._transport) as client,
                        _sent(client, client.build_request(
                            "POST", CHAT_PATH, json=request,
                            headers={"accept": "text/event-stream", **(audit or {})}), user) as response,
                    ):
                        if response.status_code != 200:
                            raw = b""
                            async for chunk in response.aiter_bytes():
                                raw += chunk
                                if len(raw) > ERROR_BODY_MAX_BYTES:
                                    break
                            refused = _envelope_text(raw[:ERROR_BODY_MAX_BYTES])
                            if refused == ERROR_MESSAGES["rights_unproven"] and not stated_again:
                                # Refused before any work. Once more, with the groups read and signed anew.
                                stated_again = True
                                continue
                            raise _Failure(refused, incomplete=False)
                        lines = response.aiter_lines()
                        async for delta in _deltas(lines if end is None else _within(lines, end), final,
                                                   agent_list, step,
                                                   added if compact else None, steps):
                            if delta is SUMMARISING:
                                # The answer is complete: all of it, its sources and its verdict are shown
                                # before the wait, so stopping that loses the summary alone.
                                verdict = self._verdict(final, images_on, earlier_dropped, trimmed, effort)
                                yield shown.close() + self._ending(final, agent_list, images_on, shown, rateable)
                                for source in shown.sources(final):
                                    await event(source)
                                await status(f"{verdict} · {PROGRESS_TEXTS[('compacting', 'started')]}", True)
                            elif text := shown.feed(delta):
                                yield text
                    break
                except LOST as lost:
                    # Once, with nothing shown, and while the second call has as long as the first took.
                    if (end is not None or shown.emitted or final
                            or time.monotonic() - started > turn_s / 2
                            or not _may_run_twice(lost, steps, request)):
                        raise
                end = started + turn_s
                shown = _answer_filter(draft)  # an undecided line of the lost call is not text of this one
                await status(ASKING_AGAIN, False)
                await asyncio.sleep(ASK_AGAIN_AFTER_S)
            if verdict is not None:
                if text := "".join(added):
                    yield text
                summarised = any(_COMPACT_OPEN in text for text in added)
                await status(verdict + (f" · {PROGRESS_TEXTS[('compacting', 'done')]}" if summarised else ""),
                             True)
                return
            if text := shown.close():
                yield text
            if text := self._ending(final, agent_list, images_on, shown, rateable):
                yield text
            for source in shown.sources(final):
                await event(source)
            if orders := _offered(final):
                await event({"type": "chat:message:follow_ups", "data": {"follow_ups": orders}})
                await _store_offered(orders, metadata)
            await status(self._verdict(final, images_on, earlier_dropped, trimmed, effort), True)
        except _Failure as failure:
            if verdict is not None:
                # Only the summary was lost: the answer is on show with its verdict.
                await status(verdict, True)
                return
            text = shown.close() + shown.newlines()
            cites = list(dict.fromkeys(c for e in failure.found if isinstance(c := e.get("citation"), str)))
            found = f"\n\n{FOUND}\n\n" + "\n".join(f"- {_plain(c)}" for c in cites) if cites else ""
            told = JOB_LOST if JOB_STEP in steps or (failure.text == TRUNCATED and _may_be_job(steps, request)) else failure.text
            yield text + shown.rest(("\n\n" if shown.emitted else "") + told + found) + shown.kept()
            for source in shown.sources({"citations": cites, "supplied_evidence": failure.found}, FOUND_LABEL):
                await event(source)
            # "Cut off" only when some answer text was shown before the failure; a stream
            # that failed before any (the agent reports failures of its work before the
            # answer in the stream) is a failed request.
            await status(STATE_LABELS["generation_incomplete"]
                         if failure.incomplete and shown.emitted else FAILED, True)
        except Exception as exc:  # noqa: BLE001 - the fixed-text boundary
            # Never raise into Open WebUI: it would show the exception text.
            told = JOB_LOST if not isinstance(exc, NOT_SENT) and _may_be_job(steps, request) else UNREACHABLE
            try:
                text = shown.close() + shown.newlines() + shown.rest(("\n\n" if shown.emitted else "") + told) + shown.kept()
            except Exception:  # noqa: BLE001 - the boundary must not raise
                text = ("\n\n" if shown.emitted else "") + told
            yield text
            await status(FAILED, True)
