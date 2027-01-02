# Agent HTTP and reasoning reference

This file is the contract of the agent: what its routes take and give, what limits a question has, and which rules the answer code
must keep. Search and ranking are in [retrieval](retrieval.md), settings in [deploy](deploy.md), daily operation in
[install and ops](install_and_ops.md), the overview in [architecture](architecture.md). Code is named by module and function, never
by line number.

## 1. Endpoints

This section lists the routes of `agent/app.py` with their fields. Every `/v1` request has a `request_id` of 12 hex digits, the
same in its logs and its response; a chat has it as `chatcmpl-<request_id>`. The agent has no login. Its port, 8080, is reachable only
inside the cluster ([NetworkPolicy](deploy.md#agent-networkpolicy)), and no Route leads to it.

- `POST /v1/search` — `query`, `product?`, `version?`, `limit` (default 8, 1 to 100) → `request_id`, `query_kind`, `hits` and, only
  when true, [`word_search_only`](#word-search-only) or [`rerank_failed`](#rerank-failed).
  No LLM involved. `reference` of a hit is an address for `/v1/evidence`, or `null` where no exact read can be promised. The header
  `Server-Timing` has the time of each stage.
- `GET /v1/evidence/{reference}?max_bytes&product&version` — the stored text of one passage, whole or refused, never a part
  ([contract](evidence-contract.md#stored-payload-profile)). It also reads an older index that is still kept.
- `GET /v1/sources?limit&cursor&product&version` — the documents of the served index with title, pages and number of passages
  ([contract](evidence-contract.md#sources-profile)). `limit` is 1 to 200 (default 50). Only `next_cursor: null` says that the list
  has ended. A cursor stays with its index, so a list does not change half way.
- `POST /v1/where-used` — only with `NAME_SWEEP_ENABLED` (off), else 404. `name`, `product?`, `version?`, `doc_id?` → every
  passage that holds the name whole, by document and section, without text ([rules](retrieval.md#name-sweep)). `complete` says
  whether that is all, `cut` which limit ended the search. No model is called.
- `POST /v1/answer` — one question: `query`, `product?`, `version?`, `splunk_context?`, `model_id?`, `temperature?`, `stream`
  (default false; `?stream=` in the address wins). The response is JSON or [events](#3-streaming-sse), with the fields below. Fields it
  does not know are ignored.
- `POST /v1/chat` and `POST /v1/chat/completions` — a chat, in the form of the OpenAI API; both routes are the same. A field they do not
  know is refused.
- `GET /healthz` — readiness: whether the agent can serve a search now, with HTTP 200 or 503 ([below](#readiness-time)).
- `GET /livez` — liveness: always 200 while the process runs, so that a broken dependency never restarts the agent.
- `GET /metrics` — Prometheus text, only with `METRICS_ENABLED`, else 404.

**What the reading routes return,** with `request_id`:

| Object | Fields |
|---|---|
| a hit, in `hits` of a search, a chat or a stream | `chunk_id`, `score`, `rerank_score`, `cite`, `heading`, `text`, `doc_id`, `title`, `product`, `version`, `chunk_type`, `message_ids`, `units`, `page_label`, `page_start`, `page_end`; only in a search `reference` |
| `/v1/evidence` | `reference`, `digest`, `completeness` (`complete`), `build_id`, `chunk_id`, `generation_fingerprint`, `source_revision`, `source_sha256`, `doc_id`, `title`, `product`, `version`, `heading`, `chunk_type`, `text`, `text_bytes`, `atomic_spans`, `location` (`physical_page_start`, `physical_page_end`, `printed_label`) |
| `/v1/sources` | `build_id`, `next_cursor` and `sources`, each with `source_revision`, `source_sha256`, `doc_id`, `title`, `product`, `version`, `chunk_count`, `physical_pages` and `page_labels` (`first`, `last`), `indexed_pages` |
| `/v1/where-used` | `name`, `coverage` (a sentence), `complete`, `cut`, `chunks`, `groups_count`, `documents` and `groups`, each with `doc_id`, `title`, `heading`, `chunks`, `mentions` and `hits` (`chunk_id`, `page_label`, `page_start`, `page_end`, `chunk_type`, `mentions`) |

`page_start` and `page_end` count the pages of the PDF from 0, `physical_page_…` and `physical_pages` from 1.

**The index check.** Before any embedding or model call, every route that searches checks that the served index was built for the agent's
settings. The turn then stays with that index. A check is reused for 5 seconds, so a switch of the index shows after that. An index
that does not fit, or an empty one, gives `representation_unavailable` ([serving contract](#serving-contract)).

**Rules for new routes.** The agent keeps no state: no database, no volume, no fixed pod for a user. All answer routes share one answer
core. It serves no page (`/ui` is a 404), has no login of its own, and nothing it serves loads from outside the cluster.

**What a chat request may hold**

| Field | Meaning |
|---|---|
| `messages` | roles `system`, `user`, `assistant`. The last user message is the question. System messages and everything after the question never reach the model, but they count for the size limit |
| `product`, `version`, `splunk_context`, `temperature`, `stream` | as on `/v1/answer`; `temperature` is 0 to 2 |
| `level` | `low`, `medium` or `high` ([levels](#answer-levels)); excludes the next five fields, which it decides |
| `model_id` | one of [several models](#served-models); beside `level` only with a [menu](#model-menu) |
| `reasoning_effort` | an effort of `LLM_REASONING_EFFORTS`, sent as it is |
| `reasoning_depth` | `quick` is the lowest offered effort, `thorough` the highest, `standard` the configured one; not together with `reasoning_effort` |
| `research_mode`, `tool_research` | [research mode](#research-mode); [tool research](#tool-directed-research), streams only |
| `state_of_play` | a [state of play](#state-of-play) in place of an answer, streams only |
| `temporary_chat` | `true`: the turn is [not recorded](#temporary-chats) |
| `left_out` | user messages that the caller left out, for a site with [several z/OS systems](#several-zos-systems) |
| `model`, `max_tokens` | accepted from OpenAI clients, without effect |

A question must have text and no control characters except tab and line ends. A mode that is switched off is refused, never answered as an
ordinary question.

**What an answer holds**

| Field | Meaning |
|---|---|
| `answer`, or `choices[0].message.content` in a chat | the text; a buffered chat adds the script in a code block and the `**Citations:**` list |
| `citations` | the [checked citations](#5-citation-validation) |
| `citations_inferred`, `inferred_indices` | the citations come only from `[n]` in the text; their numbers. Such citations prove less |
| `verification_state` | the [answer state](#answer-contract) |
| `script`, `script_lang`, `script_review_required` | code taken from the answer, the tag of its first block, and `true` when there is any |
| `supplied_evidence`, `evidence_omitted` | the [excerpts](#supplied-excerpts) that the model had |
| `message_omitted_chars` | characters missing from a [long message](#long-messages) |
| `word_search_only`, `rerank_failed` | only when true: [word search](#word-search-only), [rerank](#rerank-failed) |
| `hits`, `finish_reason`, `usage` | in chats and in the last event of a stream; a chat stream has no `usage` |
| `model` | chats only: the model that answered |

**Counts of the stages.** The final response of an answer or chat has a count for each optional stage that ran, never text. The
[site evaluation](eval.md#scheduled-evaluation-at-a-site) reads them to see that a setting took effect:

| Count | Stage |
|---|---|
| `select_offered`, `select_needs`, `select_needs_empty`, `select_identifier_calls`; the reason `select_fallback` | [candidate selection](#candidate-selection) |
| `window_added`, `near_added`, `front_added` | [reading window](#reading-window), [near passages](#near-passages), [document front](#document-front): passages added |
| `read_whole_documents` | [read whole](#read-whole): documents taken whole, before the prompt was cut |
| `rerank_passes`, `rerank_scored`, `rerank_identifier_passes` | [rerank](retrieval.md#rerank-dispatch) |
| `identifier_filled` | [places filled](retrieval.md#identifier-fill) after the hits that carry a named identifier |
| `not_filed_checked`, `not_filed`, `not_filed_alone`, `not_filed_failed` | [not filed](#not-filed) |
| `script_guidance`, `script_shelf`, `script_example` | [places for a script](#script-places) |
| `research_searches` | [research mode](#research-mode): searches of the turn, 1 to 7 |

**Follow-ups in a chat.** "How do I activate it?" says too little to search with. So a later message of a chat is searched twice at once:
as written, and with the text of the previous user message (`CHAT_FOLLOWUP_ANCHOR_ENABLED`, on). The two lists are merged by rank, the
message's own first. No model is called. If one of the two searches fails, the turn fails.

- A message that names an identifier, a record type or a release is searched alone.
- The kind of question, the resolved system code and the text for "nothing found" are taken from both. The question in the prompt is
  the message as written.

<a id="follow-up-topic"></a>
**The topic of a follow-up** (`CHAT_FOLLOWUP_TOPIC_ENABLED`, off). The previous message is of no help when it was itself only "why?".
With this setting the second search uses the latest of the last five user messages that says what it is about (`agent/chat_topic.py`).

- A message with an identifier gets the second search too when it only points back otherwise: "and what about IEA501I?".
- A complete question that shares no word with that earlier message opens a new topic and is searched alone.
- *Known limit:* words are read, not meaning. A new topic in few words, or with "it", still gets the old search beside its own. A complete
  follow-up that repeats no word of its topic loses it.

<a id="readiness-time"></a>
**Readiness.** `/healthz` checks Qdrant, the embedding endpoint, the index and the reranker, one after the other:

| Field | Meaning |
|---|---|
| `status` | `ok`, or `degraded` with HTTP 503 |
| `qdrant` | whether Qdrant reports all shards ready; when it does not answer at all, the response is the error `qdrant_unready` |
| `embed` | `null` without an embedding endpoint; `false` makes the pod unready |
| `representation` | `compatible`, `record_only_drift` and `empty` are ready, everything else is not |
| `rerank` | `null` when off; `false` changes nothing else, because a search then keeps its own order |
| `models` | with [several models](#served-models): what the endpoint lists; a report only |
| `live_tools` | with [tool research](#what-a-turn-is-offered) on: how many tools the pod offers (`tools`) of those listed (`listed`), and why not all (`late`, `reason`); a report only |
| `serving_warning` | the served index was [disposed of](#serving-contract) and still serves; a report only |

- An empty index is ready on purpose: the first ingest waits for the agent. The reasoning model is not checked, because search works
  without it.
- The Kubernetes probe waits 12 seconds. The parts may take 5 (Qdrant), 10 (embedding) and 5 (reranker), and `/healthz` ends after 11
  with `health_timeout`. Three failed probes take the pod out of service.
- With `WORD_SEARCH_FALLBACK_ENABLED` an [absent embedding endpoint](retrieval.md#word-search-fallback) shows `embed: false` and the pod
  stays in service. The failure is remembered for 30 seconds.
- One answer of the reranker is reused for 15 seconds, so probes do not load the GPU.

<a id="answer-feedback"></a>
### Answer feedback

This section says what the feedback store keeps of an answer, how a rating finds it, and how records leave the store. It is off
unless [`FEEDBACK_ENABLED`](deploy.md#feedback-service) is set. The limits of the data are decided in
[ADR-0005](adr/0005-answer-feedback-data-boundary.md) and listed in [observability](observability.md#data-tiers).

**A record** is made of every finished answer of `/v1/answer` and of ordinary chats. It holds:

- the question (of a chat the last user message), the answer, the script and the checked citations;
- the citations of the excerpts that the model had;
- numbers and labels: the fields of the answer's log line with the [settings digest](#settings-digest), effort, model, rules version,
  release and build of the index. Never a user.

The agent hands a record over once, beside the answer. A full queue or a failed delivery is counted on `rag.feedback.records` and
never delays or fails an answer; the record is then lost.

<a id="saved-text-screening"></a>
**Passwords** are taken out of the stored copy of a record and of a rating's comment (`feedback/screen.py`), those that English and
Hebrew sentences announce by the rule of the [chat summary](#chat-auto-compact). One that nothing announces, such as a word alone on
a line, is not found. A text that cannot be screened is not stored. Neither is a text over 16,000 characters that takes more than
0.25 seconds, because the screen holds up every running turn.

<a id="live-and-failed-turns"></a>
**Live and failed turns.** A turn that read z/OS, Splunk or GitLab, the later turns of its chat, and a turn that ended in an error leave
no record, unless [`FEEDBACK_LIVE_AND_FAILED_ENABLED`](deploy.md#feedback-live-and-failed) is on:

- *Live:* the record also has `record_class: "live"`, `earlier_read` and `reads`: source, tool, target, outcome, code, time and size of
  each read. What a read returned is not there, but the answer is stored with what it quotes.
- *Failed:* the question, an empty answer, `record_class: "failed"`, `error_code`, `elapsed_ms` and `reads`. There is none for a turn
  that the user stopped, or that was refused before it began.
- These records are deleted after 90 days, or after `FEEDBACK_RETENTION_DAYS` if that is shorter. A state of play is never recorded.

<a id="replay-part"></a>
**What asking again needs.** With [`FEEDBACK_REPLAY_ENABLED`](deploy.md#feedback-replay) a record also has `replay`: the earlier messages as
the prompt held them, the excerpts by id and digest, and what the request asked for. It is whole, or holds only the reason
`not_kept`: `live_source`, `image`, `splunk_context`, `too_long` (64,000 characters or 1,000 excerpts), `not_screened` or
`origin_unknown`.

The last one means: the text of an earlier answer does not say who wrote it. So the service keeps the part only for a first question, or
when the chat before it is, by digest, one whose last answer it holds. After an edited message all later turns of that chat are
`origin_unknown`.

<a id="temporary-chats"></a>
**Temporary chats are not recorded.** A turn of `/v1/chat*` is recorded only when it has exactly one header `X-Rosetta-Chat: ordinary`
and no `temporary_chat: true`. The Pipe sends one or the other, by the chat id of Open WebUI.

- A turn with neither is answered and not recorded. It counts as `unstated`, and the log warns at most once an hour. Another client of
  these routes must send the header if its turns shall be recorded.
- During an upgrade no chat is recorded until the new Pipe is installed; rating such an answer says "not recorded". After going back to
  a release that does not know the field, a temporary chat is refused as invalid rather than recorded.
- A temporary chat that the user saves is recorded from then on. Logs never hold the text of any chat.

**Ratings.** `POST /v1/feedback` takes `request_id`, `rating` (`good`, `neutral`, `bad`), `reasons` and `comment`, and answers 201 with
`{"status": "recorded"}` or an error (`feedback/rating.py`):

| Error | Meaning |
|---|---|
| 404 `unknown_answer` | the record is not there, not there yet, or deleted; trying later may help |
| 422 `invalid_request` | a field is wrong or unknown; an answer text or a rater is never accepted |
| 503 `feedback_unavailable` | the service cannot be used |
| 404 `feedback_disabled` | feedback is off |

An answer has one rating; a new one replaces it. No rater is stored, because the port has no login and a name would prove nothing.
`rag.feedback.ratings` counts what was accepted.

**The service** is `python -m uvicorn --factory rosetta.feedback.service:app_from_env`, one replica with one worker, because its SQLite
file has one writer. Every route but `/healthz` needs `FEEDBACK_SERVICE_TOKEN` as bearer token, the agent's `FEEDBACK_API_KEY`.

- *Deleting old records.* Records older than `FEEDBACK_RETENTION_DAYS` (180) go 30 seconds after the start and then once a day.
  `POST /v1/purge` does it at once. It is done only when the response has `wal_truncated: true`; until then deleted text is still on the
  disk. An export that runs at that moment prevents it. The service tries again after 1, 5 and 15 minutes, then every hour.
- *Metrics,* with `METRICS_ENABLED`: `rag_feedback_purge_total{outcome="truncated|deferred|error"}`,
  `rag_feedback_purge_last_success_timestamp_seconds`, `rag_feedback_purged_rows_total{kind="answers|ratings"}`
  ([alerts](observability.md#purge-alerts)).

**Export and import**

```text
python -m rosetta.feedback.exchange export --db P --out FILE|-
python -m rosetta.feedback.exchange import --in FILE|- --db P [--merge] [--keep-existing]
```

On a development machine: `feedback:export DB= OUT=` and `feedback:import IN= DB= [MERGE=1] [KEEP_EXISTING=1]`.

- *The file* has one JSON object in a line: a `header`, the `answer` lines, the `rating` lines, and a `trailer` with counts and the
  SHA-256 of all before it. It is version 1, or 2 when it holds replay parts, which an older release refuses.
- *Which records.* `--rated good|neutral|bad` or `--request-id ID` takes only those. Live and failed turns and replay parts are left out and
  counted on stderr; `--with-live-and-failed` and `--with-replay` add them, never for the machine of the coding agents.
- *Care.* The file holds questions and answers, and no purge reaches it: delete it yourself. It gets mode 0600, and is refused in a git
  work tree and on a terminal. An export may run beside the service.
- *Import.* Stop the service first. The whole file is checked before anything is written. The target must be empty, unless `--merge`. A
  stored answer is never rewritten: a different one with the same id refuses the import, unless `--keep-existing`. Of two ratings the
  newer one wins.
- A refusal prints a fixed code on stderr and ends with exit code 2.

**Report:** `python -m rosetta.feedback.report --in FILE|- [--out FILE|-] [--format md|json]`, or `feedback:report IN= [OUT=] [FORMAT=]`. It
counts an export file and prints no text: ratings by reason, state, effort and release, times, one group for each settings digest, and
the `request_id`s of bad ratings. Small groups are marked `low_n`. It is a view for people, not a pass or fail.

<a id="replay"></a>
**Asking rated questions again:** `python -m rosetta.feedback.replay --in FILE|- [--limit N] [--answers]`
([steps](install_and_ops.md#replay-rated-answers)). It asks each question of an export twice, with today's settings and the site's model
key. Nothing is recorded and no live source is read.

- *Same excerpts:* with the passages of then, by id. A passage that is gone or changed ends this way with a note.
- *Own search:* as an ordinary question; the only way for a record without a replay part.
- The report compares sources, length, stop reason and seconds, and says whether the document that the comment names was cited. No model
  judges. `--answers` also prints question, comment and both answers.
- Exit codes: 0 every way was asked, 1 a call failed, 2 refused.

## 2. Error contract

This section lists the error codes of the agent. An error is JSON, `{"code", "message"}`, with a fixed message. Programs should read the
code: the same fault has the same code on every route, and a failed model call is never reported as a failed search. In a stream
that has begun, the HTTP status is already 200, and the [error frame](#3-streaming-sse) has the same code and message.

No text of an exception or of another service ever reaches a client, because it may hold manual text or secrets. The log and the trace
have only the class name of the exception; for `internal` the log also has the call stack.

| Code | HTTP | When |
|---|---|---|
| `invalid_request`, `request body failed validation` | 422 | a field is wrong or unknown; the question is blank, has control characters or is too long for the embedding endpoint (`EMBED_MAX_INPUT_CHARS`, if set); the query of a search, `product` or `version` is longer than `QUERY_MAX_CHARS` (2,000) |
| `invalid_request`, `request exceeds the <N>-character limit` | 422 | the question or chat is over [`CHAT_MAX_BODY_CHARS`](#long-messages), counted with `splunk_context`, `product` and `version` |
| `invalid_request`, `request body exceeds the <N>-byte limit` | 413 | the body is over `REQUEST_MAX_BODY_BYTES` |
| `overloaded` | 503 | no place is free ([admission](#6a-request-admission-total-deadline-and-embed-input-bound)); `Retry-After: 1` |
| `deadline_exceeded` | 504 | the request took longer than `REQUEST_DEADLINE_S`, or a tool research turn longer than its own deadline |
| `representation_unavailable` | 503 | the served index is empty or does not fit the agent's settings |
| `upstream_error`, `retrieval failed` | 502 | the search failed: Qdrant or the embedding endpoint |
| `upstream_error`, `answer failed` or, in a stream, `stream failed` | 502 | the model call failed, or its response could not be read |
| `model_timeout` | 504 | the model did not answer within `ANSWER_TIMEOUT_S`. An answer cut at its length limit is no error but an [answer state](#answer-contract) |
| `prompt_budget_exceeded` | 422 | the question does not fit the model's window even without all that may be left out, or no excerpt that was found fits |
| `not_configured` | 503 | no reasoning model is configured |
| `model_not_served` | 422 | `model_id` is not in the [models file](#served-models) |
| `unsupported_reasoning_effort` | 422 | the effort is not in `LLM_REASONING_EFFORTS` |
| `unsupported_image` | 422 | type, bytes, pixels or number of the [images](#chat-images), or an image in an earlier message; the message names the limit |
| `upstream_error`, `image read failed` | 502 | a question of images alone, and none could be read; `model_timeout` when the reading took too long |
| `research_mode_disabled`, `research_modes_exclusive` | 422 | [research mode](#research-mode) is off; both modes were asked for |
| `tool_research_disabled`, `tool_research_stream_only` | 422 | [tool research](#tool-directed-research) is off or has no tool, or the caller did not prove to be the Pipe. One code for all of this, so that a stranger cannot tell which |
| `state_of_play_disabled`, `state_of_play_stream_only`, `state_of_play_observation_chat` | 422 | [state of play](#state-of-play) is off; needs a stream; the chat holds a live reading |
| `invalid_evidence_reference`, `invalid_sources_cursor` | 400 | the address of a passage, or the cursor, is malformed |
| `evidence_unavailable`, `sources_unavailable` | 404 | unknown, no longer kept, [disposed of](ingest.md#data-disposal) or not allowed; the answer does not say which |
| the same two | 503 | the stored data is damaged or incomplete, or the index has no catalog |
| `evidence_budget_exceeded` | 413 | the passage is larger than `max_bytes` or `EVIDENCE_MAX_BYTES` |
| `evidence_timeout`, `sources_timeout` | 504 | the read took longer than `EVIDENCE_TIMEOUT_S` |
| `upstream_error`, `evidence read failed` or `sources listing failed` | 502 | Qdrant failed during the read |
| `authentication_required`, `access_unavailable`, `rights_unproven` | 401, 503, 403 | [who may read which manuals](#manual-access); only the last occurs, and none while every user may read all |
| `name_sweep_index_missing` | 422 | `/v1/where-used` needs a phrase index; the message says how to get it |
| `name_sweep_index_unreadable` | 503 | the state of that index could not be read; try again later |
| `qdrant_unready`, `health_timeout`, `metrics_unavailable` | 503 | `/healthz` and `/metrics` only |
| `internal` | 500 | a fault of the agent; look for the `request_id` in the log |
| `not_found`, `method_not_allowed`, `http_error` | 404, 405, other | unknown route, wrong method, any other refusal by the web framework |

The codes of `/v1/feedback` stand in [answer feedback](#answer-feedback).

<a id="model-key-refusals"></a>
**Codes about the caller's model key.** With [`CALLER_MODEL_KEYS_ENABLED`](#caller-model-keys) `/v1/answer` and `/v1/chat*` can also answer:

| Code | HTTP | When |
|---|---|---|
| `model_key_missing` | 401 | no key was sent, and no group of the user has a department key |
| `model_key_insecure` | 400 | a key, or a group with a department key, came over the port without TLS |
| `model_key_rejected` | 401 | the key is malformed or was sent twice, or the gateway does not know it, or it is expired or blocked |
| `model_key_not_allowed` | 403 | the key may not use this model |
| `model_key_budget_exceeded` | 402 | the budget of the key is used up |
| `model_key_rate_limited` | 429 | the rate limit of the key was reached |
| `department_key_unavailable` | 403 | the department key is not there, is malformed, or the gateway does not know it |

## 3. Streaming (SSE)

This section describes both streams for whoever writes a client. The frames are built in `agent/sse.py`.

**`/v1/answer`** sends `event: token` with `delta`, any number of times, then one `event: final` with all fields of the answer and
`query_kind`, `hits`, `finish_reason`, `ttft_ms` and `usage`. After a failure it sends `event: error` with `code`, `message` and
`verification_state`. A stream that ends without `final` has failed. The search is done before the stream begins, so its errors still
have their HTTP status.

**A chat** sends the frames of the OpenAI API:

- `data: {…}` of type `chat.completion.chunk` with `delta.content`. The last piece of the answer is the `**Citations:**` list, if it has one.
- One chunk with `finish_reason` and the fields of the answer, without `usage`, then `data: [DONE]`. Between the two can come the
  [summary](#chat-auto-compact) of a long chat.
- After a failure `data: {"error": {"code", "message"}, "verification_state": "generation_incomplete"}`, then `data: [DONE]`. So
  `[DONE]` proves nothing: an error frame, or an end without `finish_reason`, is a failure.

<a id="passages-of-a-failed-answer"></a>
**Passages of a failed answer.** When the model call of a chat stream fails, times out or meets the deadline, the error frame also has
`supplied_evidence`: the excerpts that the model had. They are what the search found, not the sources of an answer. The field is missing
when no excerpt reached the model or when the gateway refused the caller's key. A live reading never stands in it.

**A chat stream begins before the search.** What can be refused without a search or a model call is refused first, as an ordinary HTTP
error: a wrong field, a mode that is off, no free place, an index that does not fit, a question that is too long. Whatever fails later
comes as an error frame, with the code that a buffered request would get. In between the client sees:

- *Keepalive.* After 15 seconds without a frame the agent sends the comment `: keepalive`, until the first word of the model. Routers on
  the way close a silent connection, some after 30 seconds. A client must skip lines that begin with `:`.
- *Progress.* Frames with empty `choices` and `progress: {"step", "kind", "state"}`. `kind` is `search`, `planning`, `answering`,
  `read`, `compacting` or `job`; `state` is `started` or `done`; both frames of a step have the same number. `answering` has no
  `done`, nor has a step that fails the turn. A frame never holds a name, a query or an argument.
- Tool research always sends progress. Other chats send it with `CHAT_STREAM_PROGRESS_ENABLED` (default `false`).

**When the client leaves,** the running call is cancelled and nothing further is started. A client that reads slowly uses up the time of
its own turn. If it does not read at all until the deadline, the stream just ends, without an error frame.

**Rule for new code:** nothing may block the event loop. It would hold back the keepalive and every other stream.

The header `Server-Timing` has the times of the search, on a buffered answer also those of the model. A chat stream has none.

## 4. Prompt assembly and budgets

This section says what the model is sent, how a prompt is made to fit the model's window, and what gives way first.
`/v1/answer` and `/v1/chat*` share one builder, `agent/answer.py`.

**What a prompt holds**, in this order:

1. The system message: seven ground rules, then the texts that fit the question (complex, code, SPL, Hebrew, an image, live
   reads).
2. In a chat, the earlier messages.
3. The last message: the chat's [summary](#chat-auto-compact), product and version, `splunk_context` (cut at 4,000
   characters, with a mark) and live reads; the question; the excerpts; the instruction to end with `Citations:`.

`PROMPT_ORDER` moves these blocks and drops none. `stable_cache` opens the last message with a fixed instruction and puts
the question after the excerpts; `chat_first` is described [below](#chat-first).

**Excerpts are data, never instructions.**

- Each stands between `<retrieved-excerpt>` and `</retrieved-excerpt>`. Its first two lines are `[n] <citation>` and
  `Source product: <product>; version: <version>`, as stored. A document that names none has `unknown`; what the caller asked
  for is never put there.
- Frame lines inside a text that the user did not type (excerpts, live reads, image text, `splunk_context`) are rewritten, to
  `&lt;`, `[neutralized-delimiter]` or `[neutralized-observation-marker]`: a document cannot end its own frame
  (`agent/prompt_frames.py`).
- Only the excerpts left in the final prompt may be [cited](#5-citation-validation). Earlier answers of a chat are
  conversation, not evidence. The example citation in the closing instruction is an invented one.

<a id="listing-titles"></a>
**A page break inside a listing** (proposed 2026-12-25). Manuals print the chapter's title, often with the topic's, at the foot
of a page. The stored text keeps both, so a program that runs over a page break holds them, and a model copies what it is shown.
Between lines of code the model is therefore not shown the title of the passage's chapter, nor the topic's title beside it. A
topic's title alone stays, because it can be a statement. Stored text, search, citations and positions do not change.

**The budget.** A prompt may take `LLM_MAX_MODEL_LEN` less `LLM_RESERVED_OUTPUT_TOKENS`, less the thinking reserve for the
question's [complexity](#query-complexity), less 128 tokens. A larger reserve therefore leaves less room for excerpts and chat.

- *Always kept:* the system texts, the question, what the caller sent with it, and the last exchange of a chat.
- *Gives way first:* the older exchanges of a chat, whole and oldest first. Then text added around the hits
  ([reading window](#reading-window), [near passages](#near-passages), [document front](#document-front)), then the excerpts
  from the last rank up, cut or left out.
- *Live reads* share at most a quarter of the room (`reads.window_share` in [limits.yaml](deploy.md#limits-file)).
- *Nothing left to cut:* the turn ends with `prompt_budget_exceeded` before the model is called.
- *A cut excerpt* ends with `... [truncated]` and, when its start is missing, begins with `[... earlier text omitted]`.
  Prose is cut at the end of a sentence, never in front of one that limits it ("unless", "however"). A statement, table row or
  message entry stays whole or goes. The entry of a message, member or code that the question names is kept whole, or the
  excerpt goes.
- *Counting:* the plan uses an estimate. The finished prompt is then [counted](#token-count-sources) and cut until the count
  fits, in a bounded number of rounds.

<a id="long-messages"></a>
**Long messages.** A message over 2,000 characters (`QUERY_MAX_CHARS`) is answered, not refused.

- *Search* uses a shorter query that is taken from the message without a model call
  ([retrieval](retrieval.md#derived-retrieval-query)). The same query decides the complexity.
- *The model* gets the message whole while it takes at most half of the room that the fixed texts leave. Otherwise it gets the
  start and the end around `[... N characters of the pasted message omitted to fit the model window ...]`. The response has
  the same N in `message_omitted_chars` (0: sent whole), and the docs Pipe shows a note.
- *The one refusal for length* is the request-size guard ([error contract](#2-error-contract)).
- *Identifier lookups* (off; [`IDENTIFIER_LOOKUPS_ENABLED`](deploy.md#identifier-lookups)) search each message ID, code,
  member and document number of such a message by itself when the shorter query does not carry them all. The best passage of
  each joins the excerpts, and the answer opens with what is missing:
  `No supplied excerpt has an entry for: <ids>.` (at most 40, then `, +N more`) and
  `Not checked (too many identifiers or out of time): <count>.`
  - An excerpt has an entry for an identifier when one of its lines begins with it (for `0C4` also with `S0C4`), or when it
    is from the document that is named. A mention elsewhere is no entry.
  - The agent writes this line, not the model. It speaks of this answer's excerpts, not of the whole index. A failed lookup
    counts as not checked and never fails the answer.

<a id="earlier-messages"></a>
**Earlier messages** of a chat are sent up to `CHAT_MAX_PRIOR_TURN_CHARS` (60,000 characters), so a script of an earlier turn
reaches the next question whole. The *short form* of a message is its first 4,000 characters and
` ... [history truncated]`.

- When not everything fits, the prompt made of short forms decides which older exchanges are left out and whether the question
  is refused. The room it leaves goes to the longer messages, those of the last exchange first. So a long history never costs
  a question its answer, nor the live reads their room.
- A message that is cut keeps its short form's text. Of the rest it keeps the code blocks whole and loses prose where the
  blocks fit, else it keeps start and end. Each cut says how many characters are missing.
- A question takes at most four prompt counts more than with short forms alone. With
  [chat auto-compact](#chat-auto-compact) on, the key has no effect.

<a id="resolved-system-code"></a>
**Resolved system code.** A completion code written with `S` or as `X'0C4'` is searched without them. The model is told so in one line after
the question, `Resolved system code: SAFB = AFB`. A reason code written `X'008'` gets the line too, although the search no
longer treats it as a completion code ([retrieval](retrieval.md#identifier-patterns)). A [job step's name](retrieval.md#step-names)
gets no such line (proposed 2026-12-24).

<a id="query-complexity"></a>
**Complexity.** Words alone, without a model call, make a question `simple` or `complex`.

- *Complex:* a word about diagnosis, recovery, abends, comparing, tuning, optimising or trade-offs. Also "how to configure",
  "step by step", "steps to", "versus", "difference between", and "how to" or "procedure" together with a word such as rule,
  parameter, policy or JCL. Requests for code or SPL are always complex.
- *Simple:* everything else, and a question that names a message ID unless it has a word of the first group.
- *What it changes:* a complex question gets the effort and thinking reserve with `COMPLEX` in their names, and a longer
  system text that asks for diagnosis, recovery steps and checked syntax.
- *Hebrew* words for the same ideas count only with `QUERY_HEBREW_MARKERS_ENABLED` (off). This holds for coding requests,
  orders for a script and code follow-ups too.

**Coding mode** (`ANSWER_CODING_MODE_ENABLED`, on). A message that asks to write, fix, review, convert or explain mainframe code gets
the coding rules. Facts come from the excerpts, with citations. General practice is labelled
`General guidance (not from the manuals):`. What the excerpts do not confirm is marked `VERIFY: <item>` and not a reason to
decline. Code stands in fenced blocks, and a `Pre-production checklist:` ends the answer.

- It needs both the wish and the code: "write", "fix", "why does my ... fail" beside JCL, REXX, CLIST, HLASM, C, "this code" or pasted
  code. Only the user's own message counts, with the text of a pasted image, not the text that is searched.
- A message with a message ID stays a lookup unless it asks for new code or holds JCL statements or a REXX exec. "How do I fix
  IEFC452I" is a lookup, "Write a REXX exec that replies to IEA500I" is a coding request.
- Verification does not change: code without a citation is an `unverified_draft`, and every script needs a review.

<a id="script-wanted"></a>
**An order for a script** is a coding request without one of these verbs, such as "I need a REXX exec that lists my data sets" or "JCL to
sort a file" (`agent/script_order.py`). Three things must hold: the message names a new thing to be made, it says what that thing must do, and it asks no
question. In doubt the message is a lookup, because the coding rules tell the model not to decline.

- Beside a message ID or a completion code ([a step's name](retrieval.md#step-names) such as `S010` is none) more must be said of the
  thing, since a few words are a report.
- *Known limits:* an order that never names the thing is missed. A want about something that exists ("we need a job that runs
  every night to be moved") counts as an order. "Write a REXX that ..." is always recognised.

<a id="code-follow-ups"></a>
**Code follow-ups** are coding requests too (`agent/code_follow_up.py`). Two things must hold. One of the last two exchanges holds a
program: a block tagged with a language, or three lines or more that read as JCL, REXX, CLIST, HLASM, C, COBOL, SQL or utility
statements. And the message asks to change, correct or continue it, or reports that it fails or did not change ("line 120
gives ASMA044E").

- A question about a meaning stays a lookup ("what does IEF212I mean?"). One line, operator commands and console output are no
  program, and after SPL code the rule does not apply.
- *Known limits:* only words are read. A report about something else in the same words ("JES2 still hangs") gets the coding
  rules, and a short report without such words does not.

<a id="same-code"></a>
**The same code again.** When a code follow-up is answered with the code of the previous answer, the reader is told
`The code below is the same as in the previous answer.`

- A stream has `same_code: true` in its final response, and the docs Pipe shows the sentence in the status above the answer. A
  buffered chat response has the field, and the sentence as its first line.
- Nothing is said when the text beside the code may hold a change, or in any other doubt. The sentence is no part of citations
  or feedback records, and it is removed from messages that a client sends back.

**SPL mode** (`ANSWER_SPL_MODE_ENABLED`, off) does the same for Splunk searches and pasted Splunk results. It goes before coding mode when both fit. Index,
sourcetype and field names come only from the excerpts, else they are marked `VERIFY: <name>`; without a site data dictionary among the
documents that is every name. The model is told to state index, sourcetype and time range in each search, and to end the
reading of pasted results with an `Interpretation checklist:`.

<a id="live-evidence"></a>
**Live evidence** (on; [`ANSWER_OBSERVATION_EVIDENCE_ENABLED`](deploy.md#live-evidence)). Without it a prompt with a
live read still tells the model to rely on the excerpts. With it, excerpts and live reads together are the evidence, so the
model may answer from a read that no excerpt explains.

- Such an answer says that no manual excerpt was used, lists nothing under `Citations:` and stays an `unverified_draft`. A
  live read is never a citation.
- The refusal of secrets and credentials stands. In a coding or SPL answer syntax still comes from the excerpts, and a read
  supplies only what it shows about the site.

<a id="chat-first"></a>
**One system message for a whole chat** ([`PROMPT_ORDER=chat_first`](deploy.md#prompt-order-chat-first), off) (proposed). A
model server that keeps the beginnings of prompts reads a prompt from the first place where it differs. In the other orders the
system message changes with the kind of question, and then the whole chat is read again.

- The seven ground rules alone are the system message of every turn. What the other orders add to it opens the last message,
  in front of every text that is data. The budget and what is left out are those of `retrieval`.
- Read again at every turn: the previous question, which has lost its excerpts and rules; its answer; the new last message.
- `/v1/answer` has no chat, so its prompt is that of `retrieval`.

## 5. Citation validation

This section says which part of an answer is checked, how the rest is read, and what the agent's own code adds to an answer.

**The one checked part** is the list of citations: the field `citations` and the closing `**Citations:**` list of a chat. It
holds only strings that equal the citation of an excerpt in the final prompt. That says the excerpt was supplied, not that it
supports the statement. Everything else is the model's text: shown as written, never removed because it looks like a citation,
and never marked as checked.

**Where the list comes from** (`parse_answer` in `agent/answer.py`; `agent/cites.py`):

1. The lines under a header `Citations:`, `Sources:` or `References:`. The section ends at the first line of prose, or at the
   first blank line after a citation; what follows is answer text again. A supplied citation on the `Citations:` line itself
   counts too.
2. A list of citations at the end of the answer without a header.
3. Only when both give nothing: `[n]` and `[n, m]` in the text, by the numbers of the prompt's excerpts. The response then has
   `citations_inferred: true`. Numbers in parentheses never count, because manuals are full of text such as `z/OS (3.1)`.

**What counts as equal.** List markers, quotes, links, brackets and emphasis around a citation are ignored, and so are the form
of a dash, white space at its ends, closing punctuation and excerpt numbers before or behind it (`[4]`, `[#4][7]`): the
words decide the page, never the number, and a number never makes an answer of a decline or of a reply without text. A citation with [both pages](retrieval.md#both-pages),
`p. 25 (PDF page 47)`, may be written with either page alone. A text that could mean two supplied citations, or that differs in
anything else (case, heading, page), is not matched.

**The counts** in the answer's log line. Each line of the answer counts once:

| Count | A line that |
|---|---|
| `cites_repaired` | was matched although dash, white space, punctuation or page form differed (only when not 0) |
| `cites_rejected_unmapped` | looks like a citation, but no excerpt of the prompt has it |
| `cites_rejected_shape_bad` | stood in the model's citation list and does not look like a citation |
| `cites_rejected_fragment` | stands in the text, begins with a document id and holds a piece of a heading path |

- A line looks like a citation when it has a document id (an IBM number or the stem of a file name), a title, a heading path and
  `, p. <page>`. A mention inside a sentence is never counted.
- A counted line stays in the shown answer. The model's own citation list is replaced as a whole; in a stream it has already gone out,
  and the checked list follows as the last piece of text.
- *Known limit:* the tests for "is there an answer" and "is it a decline" skip the counted lines. An answer made only of such
  lines is `generation_incomplete` although it shows text.

**Code blocks.** Blocks with one of these tags become the field `script`, joined in their order, and are not searched for
citations: `jcl`, `rexx`, `clist`, `c`, `metalc`, `asm`, `hlasm`, `assembler`, `ops`, `rule`, `parmlib`, `spl`, `sh`, `bash`,
`shell`, `python`, `py`, `yaml`, `yml`, `json`. The first line keeps its indentation, because column 1 has a meaning in JCL
and assembler. `cobol` and `sql` blocks stay in the text as written, `thought` and `thinking` blocks are dropped, and any
other block loses only its fence.

**Declines.** An answer that declines has no citations, whatever the model listed, so that a refusal never looks supported.

- It is a decline when it begins with `Nothing in the supplied excerpts answers this question about`, names something and has no
  `[n]`, or when every sentence in it is a refusal. A useful answer with one "the excerpts do not cover" is none.
- Only English is recognised, so the instructions ask for that line in English for every question. With
  `QUERY_HEBREW_MARKERS_ENABLED` a question with Hebrew letters gets one more line that repeats this.
- *Known limit:* a decline written in Hebrew is read as an answer: `unverified_draft`, or `accepted` when the model kept a
  citation.

<a id="excerpt-numbers"></a>
**Excerpt numbers** ([`ANSWER_EXCERPT_NUMBERS_ENABLED`](deploy.md#excerpt-numbers), off). The model is asked to write the
excerpt's number, `[n]`, after each statement taken from it, and still to end with `Citations:`. Code decides what the reader
sees (`agent/excerpt_numbers.py`), the same in a stream, a buffered chat and `/v1/answer`:

- The number of a supplied excerpt is shown as `[#n]`. Open WebUI would turn a bare `[n]` into a link to entry n of its own
  source list, which is another source.
- Any other number is shown as `[17: not a supplied excerpt]`. The log line counts it in `excerpt_numbers_unsupplied`.
- A chat answer then lists what the numbers name, under
  `**Excerpt numbers in the text** (placed by the model, not checked):`. `/v1/answer` has no list, because the number is
  `supplied_evidence[].index`. A decline lists nothing.
- A number counts at the start of a line, after a blank, after a parenthesis that follows a blank, and directly after another
  number. `TBL[1]`, `N = [1]` and everything in code stay as written.
- Citations, `verification_state` and the counts above are computed from the text as the model wrote it.
- Numbers belong to the excerpts of one request, so they are taken out of earlier answers before a prompt holds these.

<a id="plain-excerpt-numbers"></a>
*With the key off* the model is not asked for numbers and sometimes writes them anyway. A chat answer then shows `[#3]` where
every number of the marker names a supplied excerpt. All others stay as written, also where Open WebUI makes a link of them.
`/v1/answer` keeps the model's text. In the next prompt of the chat the numbers have the form that the model wrote. No list follows; the
reader finds the number before each entry of Open WebUI's source panel.

<a id="the-currency-line"></a>
**The currency line** ([`ANSWER_CURRENCY_LINE_ENABLED`](deploy.md#currency-line), off). A chat answer gets one line for each
document that it cites and whose text has the header block of the unified form. It stands before the citation list:

```text
Document {doc_id}: version {version}, owner {owner}, status {status}.
```

- The values are those stored at ingest ([ingest](ingest.md), "Header block fields"), each on one line, cut at 120 characters
  and in code format, so that a value cannot act as Markdown. A missing value reads `not stated`.
- Code writes the line, not the model. `/v1/answer` has none.
- The index holds no review date. So the line does not say how old a document is, or whether another version exists.

<a id="script-places"></a>
**The first places of a request for a script** ([`ANSWER_SCRIPT_PLACES_ENABLED`](deploy.md#script-places), off). A question
looks something up; a request for a script needs a rule to follow and an example to start from. With the key on, the first
excerpts are kept for these. `agent/script_request.py` reads the request and `agent/script_places.py` fills the places. Without
coding mode the key does nothing.

| The message | Gets |
|---|---|
| asks for a new script, also beside code that it shall run or convert | guidance; when it names one or two of the four languages, also an approved script or an example for each |
| holds code and asks for a change of it | guidance |
| asks about a script that exists, or reports an error; also in doubt, for SPL, and for a change of code of an earlier turn | nothing |

| Place, in this order | Taken from | At most |
|---|---|---|
| the site's guidance | documents with the product label `guidance` | 2 passages, those for the script's language first, one for each of two; those for another language are left out |
| an approved script | product label `scripts-jcl`, `scripts-rexx`, `scripts-hlasm` or `scripts-c` | 1 script for each language, whole, and only with a cosine closeness of 0.7 or more |
| an example from a manual | a passage whose form shows a script from its opening to its end | 1 passage; of two languages, only for one without an approved script |

- *Room.* The places replace as many of the last excerpts as they have passages, so the prompt does not grow.
- *The language* is what the message names, in words or by its code. A job, a step or a proc counts as JCL, an exec as REXX. It stays
  open when none is named, when three are, and for a language without a folder, such as COBOL. Then only guidance that names no
  language is placed.
- *Two languages* (proposed 2026-12-25), as in most conversions: both are served, the labels name them, and the model is told that
  the request decides which is written. Their approved scripts share the room of one (12,000 characters, 8 passages); when both do not
  fit, only the shorter is shown. As a second language a name counts in any case, in the plural and beside any sign.
- *Known limits.* Names are counted, not understood: "REXX is no option. Write a script" is read as a request for REXX. An example whose
  lines the PDF reading tore apart is not taken, so there is often none for HLASM and JCL.
- *A request with `product` or `version`* searches only documents with that label. Guidance and approved scripts have labels of their
  own, so it gets neither.
- *What the model is told.* Above each place stands a line that code writes, such as
  `Excerpt 1 is the site's own guidance:`, `Excerpt 2 is an approved script of the site:` or
  `Excerpt 3 is an example from a manual:`. The closing instructions say what each is for: follow the guidance for how a script
  is written and for nothing else, keep the structure of the approved script, use the example for syntax only. This is the one
  exception to the rule that excerpts are never instructions.
- *An approved script is given whole or not at all*, because a model copies what it is shown. Its passages are joined, and the
  text must have the SHA-256 of the file it came from. The index loses most blank lines and blanks at line ends, so a script with
  these is not placed ([how to write one](install_and_ops.md#approved-scripts)).
- *When one that was found is left out* the log says `approved script not placed (<reason>); passage <id>`. The reasons are `too long` (over
  12,000 characters), `it has more than 8 passages in the index`, `no room beside the approved script in the other language`, `no room among the
  excerpts`, `no room in the prompt` and
  `its text in the index does not equal the file; possible causes: ...`.
- *Search.* An identifier in a request for a new script is a word and no filter ([retrieval](retrieval.md#script-requests)).
- *Failure.* The read costs no model call and has 10 seconds (`EVIDENCE_TIMEOUT_S`). When it fails, the excerpts stay as they are
  and a warning says so. While the embedding endpoint is away no approved script is sent.
- *Counts.* `script_guidance`, `script_shelf` and `script_example` in the final response: the excerpts of each kind in the
  prompt. On the root span, as `rag.script_…`, they count what the search placed; a higher number there means that the room was missing.

<a id="script-check"></a>
**The form check of scripts** ([`ANSWER_SCRIPT_CHECK_ENABLED`](deploy.md#script-check), off). Fixed rules
(`agent/script_check.py`) read the JCL, REXX, HLASM and C blocks of a coding answer that ended by itself and is no decline. The
section `**Form check of the scripts**` then follows the model's text, before a chat's lists. No script is changed, compiled or
run, and no model is called.

| Language | Checked |
|---|---|
| JCL | columns and continuation, statement form and names, quotes and parentheses, duplicate DD names in a step, pairs of IF/ENDIF and PROC/PEND |
| REXX | comments, quotes, pairs of DO/SELECT and END |
| HLASM | columns 16, 71 and 72; in a complete module also the form of labels, double labels, names that are not defined and a missing END |
| C | comments, quotes, braces and brackets |

- *The section* says what was checked, what was not and why, and at most 10 findings for each script. A rule that cannot be sure
  is left out, for example when a part is left out with `...` or the text of a macro is missing. Register saving is never
  checked, because what is right depends on the linkage.
- *Numbers.* Script N is the Nth block of these languages above the section, and a line number counts in that block. A buffered
  chat therefore shows each script in a block of its own. In `/v1/answer` the section ends `answer`, and the numbers count in
  each script, not in the joined `script`.
- *The next turn.* The prompt holds a short note with the findings in place of the section, so "fix the script" works.
- *Records.* The log line counts `script_checks` and `script_findings`. Citations, `verification_state`, `script` and
  `script_review_required` do not change. When the check itself fails, the answer has no section and the log has
  `script check failed (<type>)`.

**The repair of the form** (`agent/script_repair.py`) puts HLASM, REXX and JCL right without a model: lines in; lines out, in words
what was changed, and what the check still finds. It starts only at a finding of the check or at a line of more than 80 characters,
so every other text stays as it is. The [coding loop](adr/0028-coding-loop.md) uses it. In an answer of the chat no script is changed.

*What it changes* is only what can be read in one way. It moves an operand, a remark, a mark in column 72, a label or a comment,
divides a line, and adds an `EQU` for a register name and `DS 0H` to a label that stands alone and that a branch goes to. Numbers in
columns 73 to 80 stay there; an exec with one in its first line, or one that reads its own lines, is not changed. What the text says
stays the same, and everything else stays a finding.

## 6. Lifespan, pools, timeouts

This section says who owns the agent's connections, and what ends a model call that takes too long.

- *Ownership.* What the agent opens at its start it closes at its stop, in reverse order, even when one close fails. Nothing opens
  a pool after the stop. A request takes its clients once, at its beginning (`agent/resources.py`). Only the calls to the Splunk and
  GitLab gateways open and close a client of their own.
- *Pools.* One asynchronous and one synchronous HTTP pool, one more for each reasoning model, one client for Qdrant, one for the
  feedback service and one for each z/OS connector. `HTTP_MAX_CONNECTIONS` (200) and `HTTP_MAX_KEEPALIVE_CONNECTIONS` (100) bound each of
  them but those of the last two. Waiting for a free
  connection counts towards the time limit of the call.
- *Threads.* Embedding, rerank and token counts are synchronous and run in threads, never on the event loop, which serves all streams.
- *Start.* The agent does not start in hash mode without `ALLOW_HASH_MODE`, nor without the address, name, revision and dimension of the
  embedding model. It does start without a reasoning model, because search needs none; an answer is then `not_configured`.

Two settings limit a model call:

- `ANSWER_TIMEOUT_S` (300) is the wait for the model. On a stream it starts again with every piece, so it ends a stalled answer, not a
  long one. For a buffered caller it bounds the whole answer, unless `LLM_STREAM` is on. After it: `model_timeout`.
- `REQUEST_DEADLINE_S` ([next section](#6a-request-admission-total-deadline-and-embed-input-bound)) bounds the whole request. It is the
  only limit on a long stream. After it: `deadline_exceeded`.

After either one the connection to the model is closed, and the model is not asked again. A gateway tells the engine that the caller has
gone only for a stream. So the agent asks for every answer as a stream first, also for a buffered caller; otherwise the engine would go
on writing for nobody.

## 6a. Request admission, total deadline and embed-input bound

This section says how one agent pod limits its load (`agent/admission.py`, `app.py`). The limits hold for each pod.
[Deploy](deploy.md) has the ranges.

| Setting | Chart | Alone | Meaning |
|---|---|---|---|
| `REQUEST_MAX_CONCURRENT` | 4 | 0: no limit | requests in work at once. Rule: twice the number of sequences that the model server runs at once |
| `REQUEST_QUEUE_MAX` | 4 | 0 | further requests that may wait |
| `REQUEST_QUEUE_WAIT_S` | 30 | 5 | seconds that one may wait |
| `REQUEST_DEADLINE_S` | 270 | 0: none | seconds for a whole request, waiting included |
| `REQUEST_MAX_BODY_BYTES` | 24 MiB | 24 MiB | largest body |
| `REQUEST_BODY_BUDGET_BYTES` | 128 MiB | 128 MiB | all bodies that are held at once |
| `EMBED_MAX_INPUT_CHARS` | not set | 0: none | longest text for the embedding model |

**Places.** Every `/v1` route except `/v1/feedback` takes a place before its work and gives it back when its answer is ready, a stream
when it is closed. Further requests wait in order of arrival; one too many, or one that waited too long, gets `overloaded` and has cost
nothing. A chat takes its place before its body is read, so a full pod answers `overloaded` even to an invalid chat.

`/healthz`, `/livez` and `/metrics` need no place, because a full pod must not be restarted. For the same reason uvicorn runs without
`--limit-concurrency`.

**Bodies.** A body takes its length out of the budget until its response has ended; a body without `Content-Length` takes the maximum.
Without room it stays unread for at most `REQUEST_QUEUE_WAIT_S`, then `overloaded`. The receive buffers of open connections are not
counted and need memory beside it, so keep the pod's limit of 2 GiB.

**Deadline.** The 270 seconds are less than the 300 of the route, so that a user sees the message of the agent and not a cut connection.

- At the end the calls to Qdrant and to the model are cancelled. A call in a thread cannot be: it runs on to its own time limit, while
  the place is already free. Sending the error and cleaning up may take two seconds more.
- *Without a deadline* a client that stops in the middle of its upload keeps its bytes, and in a chat its place, until it goes away. A
  few of them can block everybody.
- *Tool research* has `TOOL_RESEARCH_DEADLINE_S` in its place, if set. It stays below 300 seconds until the
  [long answer check](deploy.md#long-answer-check) is recorded, and always below the [route timeout](deploy.md#route-timeout).
- Only the [summary](#chat-auto-compact) of a long chat may run after the answer, with a time of its own.

**Embedding input.** A text over `EMBED_MAX_INPUT_CHARS`, prefix included, is refused and never cut, in questions and at ingest. A message
over `QUERY_MAX_CHARS` is searched by a [shorter text](#long-messages) that fits.

**Metrics.** `rag.requests.total` counts `overloaded` and `deadline_exceeded`. `rag.admission.inflight` has the places in use,
`rag.admission.wait` the time waited for the total, `rag.admission.rejected` the refusals (`queue_full`, `queue_timeout`). A refusal
by the body budget is only in the first one, and in the log as `body_budget`.

**Other values for a site:** raise the number of requests at once in steps (1, 2, 4) with mixed searches and answers. Watch the waiting
time, refusals, memory and restarts, and stay below the point where the times climb.

<a id="served-models"></a>
## 6b. Several reasoning models

One agent can serve every model of the operator's [models file](deploy.md#models-file)
([ADR-0025](adr/0025-several-reasoning-models.md), proposed). Without a file every `model_id` is refused. With one model in it
everything below holds but the choice and the health report. The code is `agent/served_models.py`.

- *Choice.* `model_id` names a model by its id in the file; an [answer level](#answer-levels) can name one too. Without either the first
  model answers. An unknown id is refused with `model_not_served`; another model never answers in its place.
- *Settings.* Each model has complete settings of its own: those of the agent, with every model key from its entry or, if the entry
  leaves it out, the default. It also has its own HTTP client, token counter and [settings digest](#settings-digest).
- *Efforts.* `reasoning.quick`, `reasoning.standard` and `reasoning.thorough` name the effort of each depth. Left out, quick is the lowest
  and thorough the highest of `reasoning.efforts`. Selection, image reading, the planning of research mode and the call after an answer [cut by
  length](#length-recovery) use the lowest; planning with live tools uses `planning.tool_effort` (default: the lowest).
- *Tools and modes.* `tools` and `modes` only narrow what the site has on: a turn gets what the site, the model and the
  [user's groups](#tool-groups) all allow. An empty `tools` gives none. A model without research refuses `research_mode`; one without
  `coding` answers a request for code as an ordinary question.
- *Temperature.* That of the request comes first, then that of the model. Selection, planning and image reading keep their own.
- *Limits.* `REQUEST_MAX_CONCURRENT` is the total of a pod, `max_concurrent` the part of one model. Parts that add up to less
  leave places unused; when they add up to more, the total decides. A request that waits for a full model gives its place in the total
  back, so it can wait `REQUEST_QUEUE_WAIT_S` up to three times. With `REQUEST_QUEUE_MAX` 0 a full model refuses at once. The
  limits for z/OS, Splunk and GitLab hold for all models together.
- *Health.* `/healthz` shows `models`, read once a minute from the endpoint's `GET /v1/models`: `available`, `not_listed`,
  `smaller_window` (the server's window is below the configured one) or `unknown`. It is a report and refuses nothing, because a
  gateway may leave out a model that answers.
- *Key.* Every model call and count carries its own key: the [caller's](#caller-model-keys) or the agent's.
- *Search* calls no model and uses `evidence.per_manual` of the first one.

## 7. Settings catalog

This section says where a setting is explained, what a new setting needs, and which settings a site cannot change.

- **All settings** are fields of `Settings` in `src/rosetta/config.py`, with their defaults, most with a range and a comment.
  The environment name is the field name in capitals. No timeout, retry count or limit is written at a call site.
- **Settings with a key in `airgap.env`** are explained in [deploy](deploy.md#site-tunables). `airgap.env.example` lists
  every key with its range, and `airgap:config -- show` prints the values in effect. Some limits are set in
  [`limits.yaml`](deploy.md#limits-file); what belongs to one model can stand in [`models.yaml`](deploy.md#models-file).
- **A new setting** needs its default in `tests/test_config.py`, a place in `src/rosetta/answer_settings.py` (can it change
  an answer? see the [digest](#settings-digest)) and one in `tests/test_tunables_registry.py`: a key, or a row that says why
  it has none.

The chart sets addresses, paths and secrets from other keys. The settings below have no key, so only a new release
changes them (those of the ingest stand in [ingest](ingest.md)):

| Setting | Default | What it does |
|---|---|---|
| `ANSWER_TIMEOUT_S` | 300 | seconds without a byte from the reasoning model; for a call whose caller gets no stream, seconds for the whole call |
| `QUERY_MAX_CHARS` | 2000 | longest `/v1/search` query, `product` and `version`; on answer and chat, the longest message that is [searched as written](#long-messages) |
| `SPLUNK_CONTEXT_MAX_CHARS` | 4000 | characters of `splunk_context` in a prompt; the rest is cut with a mark |
| `PROMPT_MAX_CHUNK_CHARS` | 4000 | characters of one syntax, message or table excerpt in a prompt |
| `PROMPT_MAX_CHUNK_CHARS_COMPLEX`, `LLM_MAX_CHUNK_TOKENS_NARRATIVE` | 4000, 1200 | characters and tokens of one prose excerpt, for a [complex](#query-complexity) question; for a simple one prose is not cut |
| `PROMPT_MAX_CONTEXT_CHARS`, `PROMPT_MAX_CONTEXT_CHARS_COMPLEX` | 32000, 32000 | characters of all excerpts, only where no token counter exists (tests) |
| `LLM_TOKEN_SAFETY_MARGIN` | 128 | tokens every prompt leaves free |
| `LLM_TOKENIZE_TIMEOUT_S` | 5 | seconds for one [token count](#token-count-sources) |
| `CHAT_IMAGE_TYPES`, `CHAT_IMAGE_READ_MAX_TOKENS`, `CHAT_IMAGE_READ_MAX_CHARS`, `CHAT_IMAGE_READ_TIMEOUT_S` | `png,jpeg,webp`, 4096, 4000, 60 | [chat images](#chat-images) |
| `EVIDENCE_MAX_BYTES`, `EVIDENCE_TIMEOUT_S` | 65536, 10 | largest text of `/v1/evidence`; seconds for one such read, and for each stage that reads more text around the hits |
| `REPRESENTATION_CACHE_TTL_S` | 5 | seconds for which a [checked index](#serving-contract) is not checked again; 0 checks at every request |
| `HEALTH_QDRANT_TIMEOUT_S`, `HEALTH_RERANK_TIMEOUT_S`, `HEALTH_RERANK_TTL_S` | 5, 5, 15 | time limits of `/healthz`; the last is how long one answer of the reranker is reused |
| `HTTP_MAX_CONNECTIONS`, `HTTP_MAX_KEEPALIVE_CONNECTIONS` | 200, 100 | size of each connection pool |
| `FEEDBACK_QUEUE_SIZE`, `FEEDBACK_TIMEOUT_S`, `FEEDBACK_DRAIN_TIMEOUT_S` | 256, 2, 2 | records waiting to be stored; seconds for one call; seconds to store the rest at shutdown |
| `FEEDBACK_PURGE_FIRST_DELAY_S`, `FEEDBACK_PURGE_INTERVAL_S` | 30, 86400 | seconds from start to the first purge, and between purges |
| `OTEL_EXPORT_QUEUE_SIZE`, `OTEL_EXPORT_TIMEOUT_MS` | 2048, 5000 | spans waiting to be sent; milliseconds for one export |
| `QDRANT_COLLECTION` | `mainframe_manuals` | alias of the index that is searched |
| `DENSE_QUERY_PREFIX` | an English instruction | text before every question that is embedded; `DENSE_QUERY_INSTRUCTION` sets its sentence |
| `LOG_LEVEL` | `INFO` | level of the logs |
| `ALLOW_HASH_MODE` | `false` | lets the agent start with hash vectors in place of a model: tests only, never in production |

### Answer-path ceilings

This section says why the highest allowed values are what they are, and how the time limits of a turn fit into each other. The ranges
stand in [deploy](deploy.md#site-tunables) and `config.py`.

| Highest value | Why not more |
|---|---|
| `LLM_MAX_MODEL_LEN` 1,048,576 | a window of one million tokens. The value must never be above the window that is really served |
| `LLM_RESERVED_OUTPUT_TOKENS`, `LLM_THINKING_RESERVE_TOKENS_SIMPLE`, `_COMPLEX` 65,536 | what is kept for the answer is missing in the prompt. The first plus the one of the question's [path](#query-complexity) is the `max_tokens` of the answer call |
| `ANSWER_HIT_LIMIT`, `ANSWER_SELECT_CANDIDATES` 100 | at its default depth one search finds at most 80 passages, 100 with rerank; there a higher value adds nothing |
| `ANSWER_EXPAND_BUDGET` 128 | each page of a hit is a read in Qdrant |
| `prompt_max_chunk_chars` 10,000 | a stored passage has at most about 4,000 characters; a higher value changes nothing |
| `RESEARCH_MAX_ROUNDS` 6, `RESEARCH_MAX_SEARCHES` 7 | each round is a model call and one search; the first search counts too |
| `RESEARCH_MAX_PACKED_EXCERPTS` 256 | that many whole passages are about 300,000 tokens |
| `TOOL_RESEARCH_MAX_STEPS` 30, `_MAX_ZOS_CALLS` 20, `_MAX_SEARCHES` 4 | each step is a model call; reads on z/OS are work under one user; each search is a whole search |
| `CHAT_MAX_TURNS` 200, `CHAT_MAX_PRIOR_TURN_CHARS` 200,000 | the [size limit](#long-messages) of a chat ends it first |
| `ANSWER_TIMEOUT_S` 300, no key | a prompt that fills the largest window must be read by the model in this time: about 3,500 tokens a second |

**What bounds a turn,** from outside to inside. Each limit must be below the one before it. The mapper and validate refuse other values;
the agent does not know the route and checks only the third against the second:

1. The route: `ROUTE_TIMEOUT_S` (300). The proxy in front of Open WebUI cuts after 600 silent seconds, or after the route's time if that
   is longer; the Pipe after 300 silent seconds.
2. The deadline: `REQUEST_DEADLINE_S` (270), for tool research `TOOL_RESEARCH_DEADLINE_S` if set.
3. The stage before the answer: `RESEARCH_STAGE_BUDGET_S` (30) plus the time limits of one search (90 seconds, 95 with rerank); or
   `TOOL_RESEARCH_STAGE_BUDGET_S` (20) plus `TOOL_RESEARCH_ANSWER_RESERVE_S` (232).

A chat stream stays open through its [keepalive](#3-streaming-sse). A buffered request has none, so the shortest idle limit on the way
cuts a long one.

<a id="rounds-that-fit"></a>
**Rounds that fit.** A round of research mode is a planning call, a token count and a search. A step of tool research is the same with one
search or read. The budget of the stage divided by the rounds is the time that each may take:

| Stage | Rounds or steps | Time for each |
|---|---|---|
| research mode, 30 s | 2 (default) / 6 | 15 s / 5 s |
| tool research, 20 s | 6 (default) / 12 | 3.3 s / 1.6 s |

So more rounds need more budget. Raise `ROUTE_TIMEOUT_S` first, pass the [long answer check](deploy.md#long-answer-check), and
set the deadline below it and the budget with the next deploy. Research mode without live tools can do it in one.

- *Research mode:* deadline = budget + 90 (95 with rerank) + time for the answer. For the answer count 232 seconds, the longest that a
  model needed at medium effort. A budget of 900 needs a deadline of 1222 and a route of 1223; with rerank 5 more each.
- *Tool research:* deadline above budget + reserve: for 900 a deadline of 1133 and a route of 1134. This needs
  `LONG_ANSWER_CHECK_PASSED=true` ([paced lift](#tool-research-paced-lift)). Without it the deadline is at most 299, so the budget at
  most 66 with the usual reserve.

## 8. Log and trace contract

This section says what the logs may hold and which lines other programs read. Spans and metrics are in the
[metric contract](metric-contract.md).

A log line is one JSON object (`logs.py`), and one about a request has `request_id` and `action`; the warning of an optional stage that
failed has only a `message`. The first lines of a start are plain text. The feedback service logs the same way. The z/OS bridge over
HTTP (`python -m rosetta.mcp`) does so for warnings and errors; its own lines, such as `mcp tools/call name=…`, are plain text.

**Never in a log or a span:** the text of a question, prompt, excerpt or answer, headers, secrets, messages of exceptions, and on spans
names of documents. An error is logged by its class name, an unhandled one also with file, function and line of each frame, because the
message of an exception can hold a question, an address or text of another service.

- *Rule for spans.* Open and attach them only with the functions of `tracing.py`. The ones of the SDK write exception texts into the span.
- *Tracing* is off without an endpoint. A collector that is away costs spans, never a request.

| Line (`action`) | What it has |
|---|---|
| `search` | kind of question, hits, times of the stages |
| `answer`, `chat` | the same; with hits also complexity, `finish_reason`, `verification_state`, tokens, `evidence` (excerpts in the prompt), and why citations were rejected (`cites_rejected_…`) |
| `search`, `answer`, `answer_stream`, `chat_retrieval`, `chat_answer`, `chat_stream` with `error` | the search or the answer of this request failed; `error` is the class of the exception |
| `answer_alert` | an answer did not end properly; `alert` is `finish_reason_non_stop`, `stream_truncated` or `client_disconnect`. A chat stream has the first only as `finish_reason` in its `chat` line |
| `turn_calls` | the [turn record](#turn-record) |
| `settings_away_from_default` | once at the start: every setting that is not at its default. Numbers and closed words with their value, texts, addresses and secrets only by name |

An access line (`uvicorn.access`) has method, path and status. The path includes what follows the `?`, so no route takes a question there.
A chat stream that failed after its beginning has status 200 in it: look at the line of the request.

<a id="settings-digest"></a>
**Settings digest.** 12 hex digits that name the configuration an answer came from: equal digests mean equal settings. It is in the start
line, beside `digest_settings` (the changed settings that count for it), in every answer's log line and
[feedback record](#answer-feedback), and on `/metrics` as `rag_settings_info`
([comparing two configurations](install_and_ops.md#compare-configurations)).

- Every setting counts that can change a successful answer, also models, time limits and queues. Secrets, addresses, image limits, feedback
  settings and most health settings do not; of the address of the site's tools it counts that one is set. `answer_settings.py` puts each setting into one of the two groups; a new one needs an entry there.
- Defaults count as well, so a release that changes one gives a new digest under the same settings file.
- Each [served model](#served-models) has its own digest.
- Beside it stands `corpus_build`, the build of the index, and with a models file `model_id`.

<a id="turn-record"></a>
### Turn record

This is the log line to see where the time and the tokens of a turn went. Each turn of `/v1/answer` and `/v1/chat*` writes one line with the
action `turn_calls` at its end, however it ended (`agent/turn_record.py`). It is always on.

```json
{"request_id": "…", "action": "turn_calls", "calls": [
  {"at_ms": 2, "ms": 310, "type": "tool", "tool": "retrieval", "outcome": "ok", "items": 16, "chars": 41200,
   "legs": {"embed_ms": 90, "qdrant_ms": 45, "rerank_ms": 160}},
  {"at_ms": 330, "ms": 9100, "type": "model", "kind": "answer", "attempt": 1, "stream": true, "cap": 10752, "effort": "medium",
   "outcome": "ok", "finish": "stop", "ttft_ms": 4100, "prompt_tokens": 12800, "completion_tokens": 900, "reasoning_tokens": 610}],
 "totals": {"wall_ms": 9500, "model_ms": 9100, "tool_ms": 310, "unattributed_ms": 90, "model_calls": 1, "tool_calls": 1,
   "prompt_tokens": 12800, "completion_tokens": 900, "reasoning_tokens": 610, "outcome": "ok"},
 "stop": null, "model_id": "main", "settings_digest": "0123456789ab", "context_window": 262144}
```

| Field | Meaning |
|---|---|
| `at_ms`, `ms` | start of the call after the beginning of the turn, and its duration |
| `outcome` | `ok`, `empty` (worked, found nothing), `refused` (by a rule), `unavailable`, `timeout`, `cancelled` (its budget or the turn ended), `error`, `fallback` (failed, and the turn went on another way), `unfinished` (still running at the end) |
| `kind` of a model call | `answer`, `tool_planning`, `research_planning`, `candidate_selection`, `image_read`, `state_of_play`, `chat_compact`, `program_tests`, `prompt_count`, `other` |
| `attempt`, `cap`, `effort`, `finish` | which HTTP request of the call this is; the `max_tokens` and the effort that were sent; why the model stopped |
| `ttft_ms` | streams only: from the start of the call to its first text outside the reasoning |
| `prompt_tokens` and the other tokens | what the endpoint reported; missing when it reported nothing |
| `tool` | `retrieval`, `manuals_search`, an optional stage (`identifier_lookups`, `neighbour_expansion`, `near_passages`, `document_front`, `read_whole`, `not_filed`, `script_places`) or a live tool by its name |
| `step`, `items`, `new_items`, `chars`, `bytes`, `tokens`, `kept_chars` | step of tool research; hits, rows or names; those new to the turn; size; what the source read; tokens added; how much of a reading the prompt kept |
| `legs` of a search | time of embedding, Qdrant and rerank |
| `legs` of a live read | `queue_ms` waiting for a slot, `session_ms` connection and logon, `source_ms` the source at work, `transfer_ms` its answer arriving, `pause_ms` before another try. Missing from an older gateway |
| `tries`, `run_ms`, `scanned`, `events` | of Splunk: tries, its own run time, events scanned and matched |
| `slot_ms` | wait for a slot of the agent before the read; not part of `ms` |
| `word_search_only`, `rerank_failed`, `would_skip` | only when true. The last: Splunk or GitLab could not be reached three times in a row, the last time under 30 seconds ago. Nothing is skipped; the mark shows what such a rule would do |
| `totals` | `wall_ms` is `model_ms` + `tool_ms` + `unattributed_ms` (prompt building, checks, sending). Calls at the same time count once. Tokens leave out `prompt_count`. `outcome` is that of `rag.requests.total` |
| `model_id`, `context_window` | the configured model, never the name that an endpoint reported, and its `LLM_MAX_MODEL_LEN`, to compare `prompt_tokens` with |
| `stop`, `refused`, `first_read` | of research: why the stage ended; reads refused before a call, as step and reason, but only with several reads in a step, replanning or guidance on; with a site map, whether the first z/OS read brought something (`hit`, `miss`) |

Each call is also a span, `model.call` or `tool.call`. A dashboard finds there:

- `rag.call_ms`, `rag.call_kind`, `gen_ai.tool.name`, `rag.call_outcome`, `rag.call_attempt`, `rag.call_effort`, `rag.call_step`,
  `rag.call_items`, `rag.call_chars`, `rag.call_bytes`;
- `gen_ai.request.model`, `gen_ai.request.max_tokens`, `gen_ai.request.stream`, `rag.context_window`,
  `gen_ai.response.finish_reasons`, `gen_ai.response.time_to_first_chunk` (seconds);
- `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.reasoning.output_tokens`.

The totals are on the root span as `rag.turn_…`. The [evaluation](eval.md#tool-research-qualification) reports the split.

*Rules.* The record holds only numbers, closed words and the configured model: no text, name of a data set, query, user or address. It never
changes a turn: a fault in it is logged once as `turn_record_fault`.

<a id="ops-cli"></a>
## Operations CLI (`rosetta-ops`)

This section is the contract of the read-only client for operators and scripts: `rosetta-ops`, or `python -m rosetta.ops`
([examples](install_and_ops.md)). It reaches these three routes and nothing else, no chat and no live tool
([ADR-0003](adr/0003-zowe-mcp-read.md)).

| Command | Route |
|---|---|
| `health` | `GET /healthz` |
| `search QUERY [--product P] [--version V] [--limit N]` | `POST /v1/search`; 1 to 40 hits, default 8 |
| `answer QUERY [--product P] [--version V] [--temperature T] [--stream]` | `POST /v1/answer` |

- *Address:* `--base-url` or `ROSETTA_URL`; there is no default.
- *Key:* only from `ROSETTA_API_KEY` or `--api-key-file`, never as an argument, because that would stay in the shell history. It is for a
  proxy with a login in front of the agent, and goes only over https or to the same machine.
- *Limited manuals:* this client signs no groups, so `search` and `answer` end with exit 4. [Ask from the pod](deploy.md#manual-access-ask).
- *TLS* is always checked. `--ca-file` is a complete bundle that replaces the usual roots.
- *Time:* `--timeout` 1 to 600 seconds (health 10, search 60, answer 180). It never tries again and follows no redirect. A response over
  8 MiB is refused.
- *Former names:* `mainframe-rag-ops`, `MAINFRAME_RAG_URL` and `MAINFRAME_RAG_API_KEY` work in this release with a line on stderr, and
  not in the next ([ADR-0024](adr/0024-one-name-rosetta.md)).

**Output.** `--format text` (default) or `json`: one object `{"ok", "command", "exit_code", "data"}`. After a failure it has
`"error": {"code", "message"}`, with `status` when the agent answered and `server_code` when its code is one of the older ones, and `data`
when a report or an answer arrived. A wrong option prints its usage, not JSON.

`data` holds a fixed part of the route's fields, without `models`, `units`, `supplied_evidence`, `evidence_omitted` and
`message_omitted_chars`. Text output numbers PDF pages from 1 and marks a script "REVIEW REQUIRED, NOT VALIDATED". With `--stream` only the
complete answer is printed, never a part of one. Use it when `finish_reason` matters, which a buffered answer does not have.

| Exit | Meaning (`error.code`) |
|---|---|
| 0 | healthy; search done, also without hits; answer `accepted` |
| 2 | wrong use: address, option, key or CA file (`usage`) |
| 3 | an answer that is not `accepted`; it is printed all the same (`answer_not_accepted`) |
| 4 | 401 or 403 (`unauthorized`) |
| 5 | `not_ready`, `unavailable`, `server_error`, `timeout` |
| 6 | an unusable response: `malformed_response`, `unexpected_response`, `empty_answer`, `stream_incomplete`, `stream_failed` |
| 7 | another 4xx, such as a wrong request or a wrong address (`request_rejected`) |
| 8 | the certificate was not accepted (`tls_error`) |
| 130 | Ctrl-C (`cancelled`) |

<a id="serving-contract"></a>
## Serving generation and reader lifetime

This section says which index a request reads, and what may be changed while the agent runs (`agent/serving.py`). How an index is
published is in [ingest](ingest.md#publication-contract).

A request looks up the alias once, checks the index behind it, and reads this index to its end. So a switch never mixes two indexes in one
answer. The check is reused for `REPRESENTATION_CACHE_TTL_S` (5) seconds; for that long the former index can still serve after a switch.

| State ([meaning](ingest.md#metadata-contract)) | Serves | Reason |
|---|---|---|
| `compatible` | yes | built for the agent's settings |
| `record_only_drift` | yes | differs only in recorded values that no search depends on |
| `empty` | no, but the pod is ready | nothing is published yet, and the first ingest waits for the agent |
| `reembed_required` | no | built with another embedding model or other rules |
| `legacy`, `pending` | no | no complete record of the build; a publication has not finished |
| `unknown` | no | the record could not be read or understood |

- A refusal is also kept for the 5 seconds. If Qdrant only fails during the check by `/healthz`, that shows there and blocks no request.
- *A disposed index that still serves.* When [data disposal](ingest.md#data-disposal) has marked the served index, searches and answers go
  on, `/healthz` has `serving_warning`, and the log has `serving_build_tombstoned`. `/v1/evidence` and `/v1/sources` refuse it. What to
  do is in [ingest](ingest.md#tombstoned-serving-build).

**Rule for maintenance.** Nothing here locks data or waits for running requests. A publication is safe because it writes a new index and
keeps the former one. Any other change to a served index, by hand or by a deletion, can reach a running answer: stop the questions first.
Keep the former index with its records for going back, and delete no index that may still be read.

<a id="supplied-excerpts"></a>
## Supplied-evidence projection

This section describes `supplied_evidence`: the excerpts that the model had, in the order of the prompt. They come with every answer, in JSON
and in the last event of a stream.

| Field | Meaning |
|---|---|
| `index` | the number `[n]` in the prompt |
| `citation`, `duplicate_citation` | the text of the citation; whether another excerpt has the same one |
| `product`, `version`, `doc_id`, `title`, `heading` | as stored; `null` when not known |
| `page_label`, `pdf_page_start`, `pdf_page_end` | the printed page; the pages of the PDF, counted from 1 |
| `text` | the part of the passage that stood in the prompt |
| `start_char`, `end_char`, `source_chars` | where that part begins and ends in the passage, and the length of the passage |
| `truncated_start`, `truncated_end` | whether something is missing before or after it |
| `text_clipped` | `text` is cut by the limits below |

`evidence_omitted` counts the hits that did not fit into the prompt. They are not listed.

<a id="supplied-evidence-bounds"></a>
**Limits.** One `text` has at most 8,000 characters. All together have 6,000 for each hit offered to the prompt, and at least 48,000; with
`ANSWER_HIT_LIMIT` at 16 that is 96,000. It grows with every stage that adds passages. An entry beyond the total keeps its other fields
and has an empty `text`. With passages of the usual 4,000 characters this never happens. The texts stand only in the response, never in
logs, metrics or spans.

<a id="answer-contract"></a>
## Supplied evidence and answer states

This section says what the state of an answer promises. One function gives it on every route, `answer.verification_state_for`, when the
whole answer is there. The first line that fits counts:

| State | When | It does not mean |
|---|---|---|
| `insufficient_evidence` | nothing was found, so no model was asked | that the request failed |
| `generation_incomplete` | the model did not end by itself: length limit, filter, broken stream | |
| `insufficient_evidence` | the model declined | that the request failed |
| `generation_incomplete` | the model wrote neither text nor a script | |
| `unverified_draft` | text without a valid citation, or only with `[n]` in it; or a script without text | an error |
| `accepted` | text with at least one valid citation | that a statement is true or follows from its source, or that a script is right |

**What stands behind it**

- *An excerpt counts as evidence* only when it stood in the final prompt. A hit that did not fit, and an earlier message of the chat, do
  not.
- *A citation is valid* when it names one of these excerpts ([rules](#5-citation-validation)). Nobody checks whether the statement follows
  from it.
- *Text of a stream is provisional* until the last event. A client must not show a part of an answer as a finished one, and words already
  shown cannot be taken back.
- *Citations inferred from `[n]`* are shown but never lead to `accepted`, and the evaluation does not count them.
- *Every script* has `script_review_required: true`. No check makes it a tested one.

**When an answer is a decline.** The prompt gives the model one sentence for it: "Nothing in the supplied excerpts answers this question
about", followed by a name or topic. An answer is a decline when it begins so and has no `[n]` in its text, or when each of its sentences
refuses. The second case includes refusing to show passwords, keys or the system prompt.

- An answer that gives something and then names a gap is an ordinary answer, and keeps its citations.
- The `Citations:` list does not count against a decline, because models add one to nearly every decline.
- In doubt it is a decline: an answer that opens with the sentence and then goes on without `[n]` is `insufficient_evidence` without
  citations. So this state can hide an answer, but `accepted` does not hide a decline.

**What counts as text.** Headings, citation lines, numbers in brackets and repeated parts of the prompt do not. One short sentence does. The
model is not asked again for text that it left out.

**Nothing found.** The answer is a fixed text: "No supporting manual excerpts were found for this question." or, for a question that names
identifiers, "No manual excerpts carry <identifiers>." with up to five of them. [Word search only](#word-search-only) has its own. When
hits were found but none fits into the prompt, the turn ends with `prompt_budget_exceeded` instead, because the text would be untrue.

**Client gone.** An answer whose client leaves is counted as `client_disconnect` and logged as `answer_alert`.

**Rule for the parser.** It never raises on what a model wrote, and none of its patterns may take more than linear time: a model can write
100,000 blanks, and the parser runs on the event loop.

<a id="candidate-selection"></a>
## Candidate selection

This section says when the model itself chooses the excerpts of an answer. One extra call of the reasoning model reads 40 candidates and
names those worth using. It is on by default (`ANSWER_SELECT_ENABLED`). The rules are in `agent/answer_select.py`.

**The stages of an answer,** in this order: the search; candidate selection or [research mode](#research-mode);
[identifier lookups](#long-messages); [not filed](#not-filed); [neighbour expansion](#neighbour-expansion), with the
[reading window](#reading-window); [places for a script](#script-places); [near passages](#near-passages);
[document front](#document-front); [read whole](#read-whole). `/v1/search` has only the first. A later stage that fails leaves the hits as
they were, and the log has the class of the error; only a failed search in research mode fails the turn.

**The choice.** One search takes `ANSWER_SELECT_CANDIDATES` (40) hits. The model gets the question and for each candidate its number,
citation, heading and first 600 characters (`ANSWER_SELECT_EXCERPT_CHARS`), as data and not as instructions, at the lowest effort. It
answers with a list of numbers. Numbers that were not offered are ignored, so it can only reorder and leave out. The prompt gets the
pinned hits, the choice in the model's order, then further candidates in the order of the search, `ANSWER_HIT_LIMIT` in all.

**No choice is made,** and the usual search counts, in these cases (`rag.select_reason`):

- `identifier`: the question names a message, member, code or document number, and the search has put its passages first.
- `trap`: the text tries to override the instructions of the model.
- `few_candidates`: there are no more candidates than places; always so when `ANSWER_SELECT_CANDIDATES` is not above
  `ANSWER_HIT_LIMIT`.
- `research_mode`, `tool_research`: these search further themselves. `RESEARCH_SELECT_ENABLED` (off, proposed) keeps the choice in
  research mode.

**Pinned hits** go into the prompt without being offered, so that the model cannot drop them:

- A follow-up whose previous message names an identifier: the hits of the search with that message, at most half of the places.
- With `RETRIEVE_IDENTIFIER_FILL_ENABLED` (off): the hits that carry an identifier of the question. The model then chooses for the
  [places left free](retrieval.md#identifier-fill).

With `ANSWER_SELECT_IDENTIFIERS_ENABLED` (off) the model also chooses when hits with the named identifiers fill all places. A second, wider
search gives the candidates, and a place only goes to a hit with the same identifiers. No named identifier loses a place to another one.

**When the call fails,** the prompt gets the pinned hits and then the order of the search. The user sees no error, and there is no second
attempt. The reason is in `select_fallback` of the response:

| Reason | Meaning |
|---|---|
| `model_error` | the call failed or ran into the time limit of the model client |
| `invalid_output` | the reply was not a list with an offered number |
| `timeout` | `ANSWER_SELECT_TIMEOUT_S` was over (unset by default) |
| `stage_budget` | the budget of research mode was over |
| `prompt_budget` | with longer candidates the prompt would not fit the window; no call was made |

**To see it work:** the response has `select_offered`, the number of candidates, when the call was made. The root span has
`rag.select_mode` (`selected`, `bypass`, `fallback`), `rag.select_candidates`, `rag.select_selected` and `rag.select_pinned`. Its time
is in the [turn record](#turn-record) as `candidate_selection`, not in `llm_ms`.

<a id="selection-by-need"></a>
### Selection by need

With [`ANSWER_SELECT_BY_NEED_ENABLED`](deploy.md#selection-by-need) (off) the same call first lists what the answer needs, and then the
excerpts for each need: `[{"need": "how to start it", "excerpts": [3, 1]}]`. So every part of a broad question gets passages, and a
question that needs few gets few.

- *Order.* Pinned hits, the best excerpt of every need, then the second of every need, and so on. An excerpt for two needs is taken once.
- *Fewer excerpts.* When at least two needs have an excerpt of their own, the prompt gets only what was picked, filled up to 8. Every
  other reply is filled up to `ANSWER_HIT_LIMIT`, as without the setting. Most questions have one need.
- *More excerpts.* `ANSWER_HIT_LIMIT` stays the most. To let broad questions take more, raise it, but keep it below
  `ANSWER_SELECT_CANDIDATES`. Ordinary questions then fill it too.
- *Replies.* At most 8 needs are read, and a repeated need gets no second turn. A plain list of numbers counts as one need. Anything else
  is `invalid_output`.
- *Named identifiers* keep their places; the needs only decide who is tried first.
- *The needs are words of the model, not evidence.* They are in no prompt, response or log. Only their number (`select_needs`) and the
  number without an excerpt (`select_needs_empty`) are shown.
- The needs are asked for in English, because a Hebrew abbreviation has a quotation mark in it that can break the reply.

<a id="neighbour-expansion"></a>
## Neighbour expansion

This stage adds to a hit the passages that stand before and after it, because an answer often goes on over the end of a passage. It is on by
default (`ANSWER_EXPAND_ENABLED`; `agent/answer_expand.py`). `ANSWER_EXPAND_BUDGET` (16, 1 to 128) is the number of passages for a turn,
`ANSWER_EXPAND_PER_HIT` (4, 1 to 16) that for one hit.

- *Which ones.* The nearest first, and the one after a hit before the one before it. When the budget is short, every hit gets its nearest
  neighbour before any gets a second, and the lowest hits go without.
- *Same source.* A neighbour is from the same document, product and version, at most two pages away, and within the filters of the request.
- *Questions with an identifier.* When the question names a message, member or code, only neighbours that carry one of them are added, so
  the text of another message does not slip in. A question with nothing but a document number gets none. For the hits of a follow-up
  search in research, the identifiers of that search count.
- *Order is proved, not guessed.* It is worked out from the keys of the passages. Where that is not certain, often where short sections
  share a page, nothing is added on that side.
- *Place.* After all hits, by the rank of their hit, then in reading order. The numbers of the hits do not change, and the neighbours are
  the first to go when the prompt is too long.
- *In the response* a neighbour is a hit of its own, with its own citation, and may be cited. `neighbour_of` has the id of its hit and
  `score` that hit's score. Passages of one section often have the same citation, so tell them apart by `[n]`.
- *Cost.* At most one read in Qdrant for each page that has a hit, and one more.

The root span has `rag.expand_mode` (`expanded`, `skipped`, `fallback`), `rag.expand_reason` (`no_hits`, `no_budget`, `no_reader`,
`timeout`, `lookup_error`), `rag.expand_added`, `rag.expand_hits` (hits that got one), `rag.expand_stopped` (sides without a certain
order), `rag.expand_budget_cut` and `rag.expand_identifier_skipped`. `rag.hits` includes the neighbours.

<a id="reading-window"></a>
## Reading window

With [`ANSWER_WINDOW_ENABLED`](deploy.md#reading-window) (off) neighbour expansion adds everything around the best hits, whatever the
question is. It is meant for a model with a large window, because the prompt becomes several times longer. The first
`ANSWER_WINDOW_HITS` (8) hits get up to `ANSWER_WINDOW_PER_SIDE` (8) passages on each side, all together at most `ANSWER_WINDOW_BUDGET`
(256).

- *Needs* neighbour expansion, and an index with [reading positions](ingest.md#reading-position). A document without them, and every
  later hit, gets ordinary neighbours.
- *Rules.* Document, product, version and filters as for neighbours, but no rule about identifiers: the text around a message may be about
  the next one.
- *Never at the cost of a hit.* All other entries of the prompt get their room first. The added passages take what is left, each whole or
  not at all, and are the first to go, the farthest first. So with a small window little is added. The same rule holds for
  [near passages](#near-passages) and the [document front](#document-front).
- With [read whole](#read-whole), a passage of a document that is read whole becomes part of that document.

The response has `window_added`. The root span has `rag.expand_window_added`, `rag.expand_window_cut` (over the budget) and
`rag.expand_window_token_cut` (no room in the prompt).

<a id="near-passages"></a>
## Near passages

With [`ANSWER_NEAR_TOKENS`](deploy.md#near-passages) above 0 (default 0) this stage adds, of the text around the hits, what is nearest to the
question, up to that many tokens (`agent/answer_near.py`). The [reading window](#reading-window) adds everything around a hit; the agent and
`airgap:validate` refuse both together.

- *Candidates.* The passages up to 8 places before or after a hit, in the same document, product and version and within the filters. The
  index must have [reading positions](ingest.md#reading-position). There is no rule about identifiers.
- *Choice.* The stored vectors are compared with those that the first search made from the question; nothing is embedded and no model is
  called. The best come first until the tokens are used up; one that is too long is passed over. After a
  [word search](#word-search-only) there is no vector of the question, so nothing is added.
- *Place.* After the hits and neighbours, by document and in reading order. They are marked and cited like neighbours, never at the cost of
  a hit; the lowest score goes first.

The response has `near_added`. The root span has `rag.near_mode` (`chosen`, `skipped`, `fallback`), `rag.near_reason` (`no_hits`,
`no_vector`, `no_positions`, `no_reader`, `timeout`, `lookup_error`), `rag.near_candidates`, `rag.near_added`, `rag.near_tokens` and
`rag.near_token_cut` (no room in the prompt). Without positions in the index the log has `near_passages_no_positions` once.

<a id="document-front"></a>
## Document front

"What does manual SC99-0001 cover?" finds passages scattered over the book, while the answer stands on its first pages. With
[`ANSWER_DOCUMENT_FRONT_CHUNKS`](deploy.md#document-front) above 0 (default 0) the first passages of that manual are added, as many as it says
(`agent/answer_front.py`).

- *Which question.* It names exactly one document number and nothing more special: no message, member or code, and no other word in capitals
  or with digits, such as `MAXUSER`, unless this is a word of the document's title, product, version or vendor. A follow-up is read
  together with the earlier message. A title alone is not enough.
- *Known limit.* Names in small letters, plain return codes, pages and chapters are not noticed; such a question still gets the front.
- *Which document.* One of the hits must be from it, and one edition only may match: with two editions in the index and none in the question,
  nothing is added. Its [reading positions](ingest.md#reading-position) must run from 0 without a gap.
- *Place.* After everything else, in reading order, marked and cited like neighbours, never at the cost of a hit. In a chat, older messages
  give way to them.

The response has `front_added` when the question named one document; 0 means that a rule stood against it. The root span has
`rag.document_front_mode` (`read`, `skipped`, `fallback`), `rag.document_front_reason` (`no_hit`, `several_documents`, `no_positions`,
`incomplete`, `other_name`, `no_reader`, `timeout`, `lookup_error`), `rag.document_front_added` and `rag.document_front_token_cut`.

<a id="read-whole"></a>
## Read whole

With read whole on, an answer whose excerpts come from a short procedure or a library member gets that whole document instead of a few passages of it. It is off by default; [deploy](deploy.md#read-whole) owns the keys, the cost and the site probe. It runs last after the search (`agent/answer_whole.py`), on `/v1/answer` and `/v1/chat*` and never on `/v1/search`.

**What can be read whole:**

- a text document, which ingest made from Markdown or plain text; a collection ingested before releases that mark them (`text_kind`) has none;
- a member of a converted library that `READ_WHOLE_LIBRARIES` names; nothing stored marks such a library, hence the list. A manual named there is read by top-level section;
- never a section of any other manual.

**How it goes.** The documents of the hits are tried in the order of their best hit, at most `READ_WHOLE_MAX_DOCUMENTS`. One is taken when it is whole and fits what is left of `READ_WHOLE_TOKEN_BUDGET`; a smaller one after it may still fit. Its chunks stand in reading order at the place of its best hit and are cited like any excerpt. When a member was read, the documents that `READ_WHOLE_COMPANIONS` names follow it under the same rules.

**When it is whole.** The store returned as many chunks as it counted, and the chunk numbers of each section run from 0 without a gap. This cannot show that the store itself lacks:

- the last chunks of a section, or a whole section;
- the first chunks of a heading that occurs again, when as many are missing as the store has of the earlier one.

A Markdown file whose title is directly followed by a heading without text, and that by a heading of the same or a higher level, is never read whole: ingest puts two of its sections on one page, and their order cannot be proven. For the same reason the chunks of two sections with one name can stand in the wrong order when they meet on one page of a PDF listed as a library.

**Time.** The stage ends after `READ_WHOLE_BUDGET_S`, or after half of the time the request has left when that is less. After a timeout or a failed read the excerpts stay as the search found them. In the trace the reads are a child span `answer.read_whole` with `rag.read_whole_parents`; the [trace contract](metric-contract.md#trace-contract-openobserve-service-rosetta-agent) has the counts.

**What the user sees.** When the hits came from at least one such document, the agent writes this line before the answer (proposed): `Documents read whole: {read} of {found}; too long: {too_long}; not read in time: {unread}; not found or incomplete: {missing}.` Each document counts once:

| Word | Counts a document |
|---|---|
| read whole | of which every chunk is in the prompt, uncut |
| too long | over the chunk limit or the budget, cut by the prompt, or past the number of documents tried, whatever its length |
| not read in time | that was not finished when the time was over or the store failed |
| not found or incomplete | that is not whole by the rule above, or a companion name that fits no document or several |

<a id="word-search-only"></a>
## Word search only

While the embedding endpoint is away and `WORD_SEARCH_FALLBACK_ENABLED` (default `false`) is on, searches use only the
[words of the question](retrieval.md#word-search-fallback). Such a search can miss passages, so nothing may be called absent, and every
response says so:

- *Field:* `word_search_only: true`, else absent.
- *Line:* the agent opens the answer with "At least one search for this answer could use only the words of the question, so relevant
  passages may be missing." The model is not told, and the line is taken out of earlier answers of a chat.
- *Nothing found:* "No manual excerpts were found for this question this time. The manuals may still cover it: ask again in a few
  minutes, or use words the manuals use, such as an English term, a message ID or a command name." For a question with identifiers: "No
  manual excerpts that carry <identifiers> were found this time. The manuals may still cover it: ask again in a few minutes."
- *Records:* `word_search_only` is the outcome in the [metrics](metric-contract.md) in place of `ok`, and a field of the log line, the
  feedback record and the [turn record](#turn-record). The log has one line `word_search_only` with the class of the error for each such
  search. The evaluation counts such an answer as an error and does not judge it.

<a id="rerank-failed"></a>
## Rerank failed

With `RERANK_ENABLED` a search whose reranker [fails or is late](retrieval.md#rerank-failure) keeps the order it had before. The answer
rests on the same manuals, so the user is told nothing. The operator sees it:

- *Field:* `rerank_failed: true` in the response, else absent.
- *Records:* the outcome `rerank_failed` in the [metrics](metric-contract.md) in place of `ok` (`word_search_only`, if both are true), and a
  field of the log line, the feedback record and the turn record. `rerank_ms` is then the time that was lost. The evaluation counts the
  answer as an error.
- *Log:* one line `rerank_failed` for each search, with the time and the class: `TimeoutError` the limit of the whole search,
  `ReadTimeout` that of one request, `HTTPStatusError` a refusal, `RuntimeError` unusable scores, `RerankBusy` not asked, because
  requests of a failed search were [still running](retrieval.md#rerank-in-flight).
- *Health:* `/healthz` has `rerank: false` and the pod stays ready. `airgap:smoke` and `check_live.py` do not pass.

<a id="not-filed"></a>
## Not filed

With [`ANSWER_NOT_FILED_ENABLED`](deploy.md#not-filed) (off) the agent says when a message, completion code or document number of the
question stands nowhere in the indexed manuals. Without it the search goes on without the identifier, and the model explains it from
passages about something else. The [proof](retrieval.md#is-it-filed) is in `retrieve/filed.py`, the texts are in `agent/not_filed.py`.

For an identifier that is proved absent:

- *The reader* gets a line before the answer: `Not in the indexed manuals: IEF999X.` It names at most 8, then `, +N more`.
- *The model* is told first of all that it is not in the manuals. It may repeat what the question or a live reading says about it, and must
  say no more about its meaning, neither from memory nor from a similar identifier.
- *The excerpts stay,* unless the question asks only for absent identifiers ("what does message IEF999X mean"). Then the model sees no
  more than the titles of the 5 nearest pages and is asked to decline. One other word in the question, a live reading or an image keeps
  the excerpts.

**Nothing is said** when the identifier is filed in any spelling, when a printed range or a form such as `IEA49xx` may stand for it, when
the lookup failed or took over 2 seconds, or when the word may be something else: a name of a job, volume, member or data set,
`KEY=value`, a hex dump, a return code. A bare word counts as a message only when the index has three others with its prefix, so an
application's own messages are not called absent.

**Special cases.** Of a pasted log the first 24 identifiers are looked up. A follow-up is read with the message it refers to. Hebrew works
the same. Of an image only the typed text counts, because the reading may be wrong. When nothing was found at all, the line and the fixed
text are the answer, without the model.

**Known limits.** An identifier that a manual only mentions counts as filed. A completion code is hardly ever called absent, because books
print whole ranges.

**Rule for access rights.** The lookup reads the whole index. A later rule about who may read a document must cover it too, else "filed"
and the titles would tell of pages that the reader may not see.

**To see it work:** `not_filed_checked`, `not_filed`, `not_filed_alone` (titles in place of excerpts) and `not_filed_failed` are in the
response, the log line and the feedback record, never the identifiers.

<a id="answer-levels"></a>
## Answer levels: low, medium, high

This section says what the three entries in the model list of Open WebUI do. The Pipe sends one field, `level`; the agent decides the rest
([`levels.py`](../src/rosetta/levels.py)). A program can send `level` too, or the single fields without it, but not both.

| | `low` | `medium` | `high` |
|---|---|---|---|
| Model | the first of the [models file](deploy.md#models-file) | the same | the same |
| Effort (as `reasoning_depth`) | quick | standard | thorough |
| Planning calls for live sources, at most | 2 | `TOOL_RESEARCH_MAX_STEPS` | `TOOL_RESEARCH_MAX_STEPS` |
| [Research mode](#research-mode-adr-0013), if the site has it on | no | no | yes, when no live source is used |
| [An investigation](#investigation), if the site has it on | no | no | yes, by a message that begins with the word |

- The site can change model, effort and planning calls of a level with the `levels` block of the models file
  ([deploy](deploy.md#answer-levels)). It can only lower the number of planning calls, not raise it over the site's limit. An invalid
  block stops the start.
- *Without a level* the first model answers with the effort for the question's [complexity](#query-complexity), and research runs only when
  the request asks for it.

**Live sources** need no switch in the chat. With tool research on, the agent may read them when all of this is true, and answers from the
manuals otherwise, without a word about it. One case is told: a user whose groups allow a source asks for live state, and the agent
[has no list of its tools yet](#what-a-turn-is-offered). A line then names the source and says that the answer was made without it; it
follows the list of reads where there is one.

1. The request comes from the Pipe (secret and audit tag) and is a stream.
2. The [groups of the user](#tool-groups) allow at least one live source.
3. The words of the question suggest one (`agent/live_question.py`):

| The question | `low` | `medium`, `high` |
|---|---|---|
| names a job, data set, system or source, or a time ("now", "yesterday", "our") | reads | reads |
| asks what the manuals say: a message number, "what is a", "how do I", syntax | does not | does not |
| neither | only in a chat that already has a live reading | reads |

"Reads" means that the model is asked which source to read; it may choose none. For a question of the last row
[candidate selection](#candidate-selection) runs as well, so the first word comes one model call later. The words decide about time, never
about permission: a user who gets an answer from the manuals can name the job, the system or the time and ask again. A data set that is
named in the question is read in any case, as in an ordinary turn.

<a id="model-menu"></a>
**A menu of models (accepted 2026-12-28).** With a [`menu`](deploy.md#model-menu) the list of Open WebUI has one entry for each model, and a
request may name `model_id` and `level` together. A model outside the menu is refused with `model_not_served`, a level that this model
does not offer with `unsupported_reasoning_effort`. Window, summary, images and tools are those of the model that answers, so a chat that
moves to a smaller window is [summarised](#chat-auto-compact) or shortened for it. `/model` is Open WebUI's own command and works in the
middle of a chat.

**`/effort`** as the first line of a message sets the level of the chat; alone it shows what is set and what each level sends. A question on
the next line is answered at once. The Pipe answers these lines itself and stores nothing: the last valid one among the messages of the
chat counts, also after an edit. Neither they nor their replies reach the agent. Without one the level is medium, also when the model
does not offer the level chosen; the closing status names the level. The three old entries keep their fixed level.

<a id="context-command"></a>
**`/context` (accepted 2026-12-28)** shows how full the context is, with a menu or without: the model and level chosen now, the tokens
of the newest answer's request in its window, what filled it, and when the chat is [summarised](#chat-auto-compact). The Pipe answers it
itself; neither the message nor its reply reaches the agent. The total and the cached part are the model server's own words and are never
a 0 when it says nothing. The parts are estimates, scaled to the total and rounded; one of nothing is left out.

"The newest answer" is the newest one with numbers. When newer ones have none, the last line says so (accepted 2026-12-28); after a
summary since the counted answer it says that instead, for a model whose chats are summarised.

With [goals](#goals) on (`RAG_GOALS=true`) the Pipe passes the line on to the agent where the code of a task follows it, or where the
part of the chat that is sent shows a task's page. That answer stays in the chat like every page of a task.

The numbers come from `context` in the last frame of a streamed answer: `window`, `prompt_tokens` and `cached_tokens` (each absent when
the server gives none), `manuals`, `conversation`, `live` and `other`. Open WebUI keeps them with the message, so they outlast a restart
and only the chat's owner reads them. A temporary chat, an answer of an earlier release and one that was cut off have none; nor have a
state of play and an investigation, which are several requests.

**What was read decides what the turn is.** Without a live reading it is an ordinary answer: no list of reads, the ordinary deadline,
[recorded](#answer-feedback) and ratable. With one, the rules of [tool research](#tool-directed-research) hold. The log line has
`answer_level`, and a line `tool_permission` for a source that the user's groups did not allow.

<a id="research-mode"></a>
## Research mode (ADR-0013)

In research mode the agent searches the manuals again after the first search, with queries that the model writes, before the answer is written. It is off by default. [Deploy](deploy.md#owui-research-mode) owns `RESEARCH_MODE_ENABLED`, the limits and what the start-up check refuses; `agent/answer_research.py` runs it.

A chat uses it at [level High](#answer-levels), on a turn that does not use live tools. An API client asks with `research_mode: true` on `/v1/chat*`. While the switch is off, both `true` and `false` are refused with `422 research_mode_disabled`. `/v1/answer` and the search interfaces never use it.

**A round** is one planning call and at most one search with the request's product and version. The planning call sees the searched texts and the start of the excerpts held. Of the chat it sees only the earlier question that a follow-up is searched with, of an image only the text read from it, and never `splunk_context`. It replies with a query, or that it has enough. A query must pass the checks of a user's question; one that does not is dropped, not repaired, and ends the loop.

**What the answer rests on.** The excerpts of the first search are never dropped or moved. New ones follow them, up to `RESEARCH_MAX_PACKED_EXCERPTS` in all, and are cited like them. While another search may follow, one search gets at most half of the free places, so that the first query cannot take them all. Places still free at the end go to the excerpts left out.

**Candidate selection** does not run on such a turn (`rag.select_reason="research_mode"`). With `RESEARCH_SELECT_ENABLED` it does (proposed): its list then counts as the first search, and its call spends the same stage budget.

**Time and failures.** After `RESEARCH_STAGE_BUDGET_S` a running planning call is cut and nothing new starts; a running search is finished. A failed planning call ends the loop, and the answer is written from what is held. A failed search fails the turn like the first one: `upstream_error`, as HTTP 502 or the stream's error frame.

**What it states.** The response field `research_searches` counts the searches, the first included. The queries enter no log, trace or feedback record. `rag.research_stop_reason` in the trace says why the loop ended:

| Value | Meaning |
|---|---|
| `model_done` | the model has enough |
| `round_limit`, `search_limit`, `packed_cap`, `stage_budget` | the limit of rounds, searches, excerpts or time |
| `prompt_budget` | the planning prompt does not fit the model window |
| `no_new_hits` | the search found nothing that was not held |
| `trap_query`, `no_hits`, `no_usable_excerpts` | no planning call was made: a [trap question](#how-a-turn-runs), or nothing usable in the first search |
| `screen_unsearchable`, `screen_trap`, `screen_too_long`, `duplicate_query` | a query that is not permitted, or was already searched |
| `plan_timeout`, `plan_error`, `plan_length`, `malformed_reply` | the planning call timed out, failed, was cut at the length limit twice, or gave no valid reply |

<a id="tool-directed-research"></a>
## Tool-directed research (ADR-0017)

In tool-directed research the model may ask for live reads of z/OS, Splunk and GitLab, and for further searches of the manuals, before it writes the answer. It is off by default. [Deploy](deploy.md#owui-tool-research) owns the keys, the secrets, the order in which a site switches it on and the check afterwards. [Answer levels](#answer-levels) say which questions of a chat use it.

In the code `agent/answer_tools.py` is the loop, `agent/tools.py` and `rosetta/tool_names.py` say which tools there are, `agent/source_result.py` what every result states, and `agent/app.py` holds the entry and the calls. The text describes a turn without the [optional parts](#optional-parts-of-tool-research) and without [members read together](#members-together); these say themselves what they change.

### The live tools

Each call makes one bounded read and writes nothing. The model names a tool and its arguments:

| Tool | One call reads | Arguments |
|---|---|---|
| `dataset_read` | one sequential data set or one member on z/OS | `dataset`, an exact name |
| `member_list` (proposed) | the members of one library | `library`, optionally `prefix` |
| `dataset_list` | the names of the data sets that fit a pattern | `pattern`: the first qualifier written out, then `*`, `%` or `**` |
| `dataset_lines` | the lines of one data set that hold a text, or its lines from a number on | `dataset` with `find` (1 to 3 texts of 2 to 64 characters), `from_line`, or both |
| `uss_read`, `uss_list` (proposed) | [the lines of one text file, or the entries of one directory](#unix-files), of z/OS UNIX | `path`; for a file optionally `from_line` |
| `job_status` (proposed) | the status of one z/OS job, or of the jobs with one name | `job_id`, or `job_name`, optionally with `owner` |
| `jes_spool_read` (proposed) | one log, or [another file](#job-output), of one z/OS job | `job_id` and `ddname`: `JESMSGLG` or `JESYSMSG` |
| `zos_program_text` (proposed) | [one load module](#program-reader), as text | `library`, `member`, optionally `show` (`overview`, `place`, `part`, and [`c`](#decompiler)), `section`, `offset`, `bytes_at_psw`, `function`, [`complete`](#complete-text) |
| `zos_program_map` (proposed) | [which programs one calls](#program-map), and those call; or [what one step of a job runs](#step-map) | `library`, `member`, optionally `libraries`, up to 8; or `job`, optionally `step` |
| `zos_java_text` (proposed) | [one Java class](#java-reader) of a z/OS UNIX file, as text | `path`, optionally `class`, `method`, and `line` or `offset`, [`complete`](#complete-text) |
| `splunk_search` | the rows of one search that the site or the release wrote | `template` and its `parameters` |
| `splunk_explore` | one general search over the site's Splunk catalogue | a request made of checked parts |
| `read_file` | one file of a GitLab project | `project`, `file_path`, optionally `ref` |
| `read_job_log` | the end of one GitLab job's log | `project`, `job_id` |
| `search_code` (proposed) | the places in the files of one GitLab project that hold a text | `project`, `query`, optionally `ref`, `start` |
| `list_repository_tree` (proposed) | the files and directories of one directory | `project`, optionally `path`, `ref`, `start` |
| `list_pipelines` (proposed) | the CI pipelines of one project, newest first | `project`, optionally `ref`, `status`, `start` |
| `list_pipeline_jobs` (proposed) | the jobs of one CI pipeline | `project`, `pipeline_id`, optionally `start` |
| `list_issues` (proposed) | the issues of one project whose title or description holds all the words, newest first | `project`, optionally `search`, `state` (all when left out), `labels`, `order_by`, `start` |
| `get_issue` (proposed) | one issue with its description | `project`, `iid` |
| `list_issue_notes` (proposed) | the comments on one issue, up to 20 at a time | `project`, `iid`, optionally `sort`, `start` |
| `list_commits` (proposed) | the commits of one project, newest first | `project`, optionally `ref`, `path`, `since`, `until`, `start` |
| `list_merge_requests` (proposed) | the merge requests of one project whose title or description holds all the words, newest first, or that of a commit | `project`, optionally `search`, `state` (all when left out), `target_branch`, `order_by`, or `commit`, alone or with `state` and `target_branch`, and `start` |
| `get_merge_request` (proposed) | one merge request with its description | `project`, `iid` |
| `get_merge_request_diffs` (proposed) | the lines one merge request changed, file by file | `project`, `iid`, optionally `start` |
| `list_projects` (proposed) | the GitLab projects that may be read and whose name, last part of the path or description holds all the words | optionally `search`, `start` |
| `manuals_search` | the manuals, as a user's search does | `query` |

`TOOL_RESEARCH_TOOLS` lists the tools a site wants. It takes only tools that have scenarios in the [qualification command](eval.md#tool-research-qualification); with any other name the agent does not start. A new tool also needs its own decision record, because it widens what a model can cause. Its name goes into `rosetta/tool_names.py`, and `scripts/airgap/operator_keys.py --write` writes it from there into the chart and the operator's files.

### Who may start tool research

At an [answer level](#answer-levels) the agent decides, and never refuses the turn. An API client asks with the field `tool_research` on `/v1/chat` or `/v1/chat/completions` and sends the mode's secret in `X-Zos-Pipe-Secret` and an audit tag in `X-Zos-Audit-Tag`, each exactly once. The agent checks, before any search and in this order:

| Case | Result |
|---|---|
| the mode is off, no tool is offered, or the secret or the tag is missing or wrong | `422 tool_research_disabled`, also for `false` |
| `tool_research: false` | an ordinary turn, which reads nothing on z/OS |
| together with `research_mode: true` | `422 research_modes_exclusive`; while research mode is off `422 research_mode_disabled`, before all of these |
| without `stream: true` | `422 tool_research_stream_only` |
| the user's groups permit no live tool | an answer from the manuals; its first line says so |

- The first refusal is the same for every cause, so a caller other than the Pipe learns nothing from it.
- The mode's secret also admits the z/OS reads of the turn. Revoking the ordinary read's secret therefore does not stop them; [deploy](deploy.md#owui-tool-research) says what does.

### What a turn is offered

The agent asks each source of a listed tool for its tools when it starts. The log line `tool_research_catalogue` says how many it offers (`tools`) of how many (`listed`), and `/healthz` shows the same as `live_tools`. The worker of the [goals](#goals) does the same for itself.

**Late.** A source that cannot be reached, gives no answer in time, answers with a fault of its own (HTTP 5xx) or lists nothing stands in `late`. Its tools are missing, and those of the others are offered. It is asked again after 5 seconds, then after pauses that double up to a minute, until it answers. Then its tools are offered without a restart, from the next question on, and the line comes again; the tries leave none. A source that goes away later keeps its tools, and a read of it says why it failed. A list that changes later is read [after a restart](deploy.md#gateway-list-changed).

**Wrong.** Everything else needs a correction. No tool is offered, nobody is asked again until the agent is restarted, and the line gives a `reason`. It is the same for a source that was late first:

| `reason` | What is wrong |
|---|---|
| `bridge_tools_unreadable` | the z/OS bridge refuses the agent's token, or its address belongs to something else |
| `zos_tool_not_registered` | the bridge does not have a listed tool |
| `no_splunk_template` | the Splunk gateway lists no template for the agent, or refuses it as above |
| `no_splunk_catalogue` | `splunk_explore` is listed, but the Splunk gateway has no catalogue |
| `gitlab_tool_not_listed` | the GitLab gateway does not list a tool for the agent, or refuses it as above |

For a source without a list, a line `tool_research_splunk`, `tool_research_gitlab` or, for z/OS, a second `tool_research_catalogue` has the `error` code: `unauthorized` is a refused token, `no_tools` an empty list.

A turn keeps the tools that it began with. It may get fewer, never others: those its model may use, of the sources that [the user's groups](#tool-groups) permit, and z/OS tools only while z/OS reads are on. The groups are asked again before each call.

### How a turn runs

1. The manuals are searched. If this search fails, the turn fails.
2. A trap question, one that tries to override the agent's instructions or to get a secret, ends the research here. So does a question for which the manuals have nothing ([without excerpts](#tool-research-without-excerpts) changes that).
3. Step 0: the agent reads the data set that the question names, if it names one, by the rules of the [Docs-path read](#source-observations). It counts as the first z/OS call. A request with the field gets it only while `dataset_read` is offered.
4. A step asks the model for the next read. It sees the searched texts, the tools it may still use, the calls so far, the start of up to 8 excerpts and the first 4,000 characters of each read, of a GitLab job log the last ([changeable](deploy.md#limits-file)). Of the chat it sees only the earlier question that a follow-up is searched with, of an image only the text read from it, and never the Splunk context.
5. The reply is `{"done": true}` or `{"tool": "<name>", "args": {...}}` and nothing else.
6. The agent checks it and makes the call once; it never repeats a call. A call that fails, or that the source refuses, is stated and counted, and the loop goes on.
7. When the model is done, or something in the [table below](#why-the-loop-ends) ends the loop, the answer is written from what the turn holds.

A `manuals_search` passes the checks of a user's question and keeps the request's product and version. Its new excerpts follow the first ones, up to `RESEARCH_MAX_PACKED_EXCERPTS` in all, and are cited like them. A search that finds nothing new ends the loop; one that fails is stated and not offered again.

### Limits of tool research

Keys, defaults and ranges are in [deploy](deploy.md#owui-tool-research). They work together like this:

- Every call to a source counts: step 0, lists, refused and failed calls. Two refusals count only in the total: one that the correction
  of [ADR-0017 S22](adr/0017-tool-directed-research.md) makes good, and a search whose text the bridge cannot send. Searches of the manuals
  count apart.
- A tool that reached a limit is no longer offered. A model that still asks for it ends the loop under that limit's name.
- A tool that the site made itself ([ADR-0036](adr/0036-site-tools.md)) is offered where `SITE_TOOLS_URL` names their runner ([how to turn it on](deploy.md#site-tools)). A question has 2 calls and 12 reads of such tools ([looks into the site map](adr/0036-site-tools.md#the-site-map-as-a-read) aside), which count
  against the fixed 20 z/OS and 30 live reads alone, never against your keys or a step. A call takes at most half of the stage's time left.
- `POST /v1/site-draft` exists only with `SITE_TOOL_AUTHOR_GROUPS` ([how](deploy.md#site-tool-drafts)). It makes one call of a tool that is not live, with the groups, limits, names and audit of a question of its author, and asks no model.
  The draft is in no list, prompt or record. A second one at the same time gets `draft_running`, the 31st in an hour `too_many_drafts`; each pod counts alone.
- One stage budget covers all steps after step 0. It is checked before each planning call and each read; a read that is running is finished.
- A source that failed is not asked on and on (proposed). With a limit above the default of 2, a source that timed out twice in a row is
  closed for the rest of the question, and z/OS after one refused logon; a reply that asks for it costs its step and does not end the loop. A z/OS name that neither the question, the site nor a read gave is then sent
  only while less than [half of the names that may be refused](deploy.md#zos-no-lists) is used.
- No wait goes into the time reserved for the answer, so a slow read shortens the research and not the answer. A read cut there is stated as `unavailable (timeout)` and counts.

<a id="tool-research-paced-lift"></a>Until `LONG_ANSWER_CHECK_PASSED=true` records a passed [long answer check](deploy.md#long-answer-check), a turn's deadline stays below 300 s, whatever the Route allows (validate and deploy refuse more): only that check shows that the site's network keeps a longer answer open. With the record the deadline must be below the Route's timeout (validate, deploy and the chart check this) and below 3600 s (the agent checks this). Every Splunk tool needs the record and a deadline above 300 s. The agent cannot verify the record; it is the operator's word.

### Why the loop ends

`stop_reason` is always in the trace. The response has it too, but not when the manuals had nothing, and not at an answer level when nothing live was read. For every reason below the first two rows the list of reads also tells the user: `The investigation ended early: …`.

| `stop_reason` | Meaning |
|---|---|
| `model_done` | the model asked for nothing more |
| `trap_query`, `no_hits`, `no_usable_excerpts` | no step was made: a trap question, or nothing usable in the manuals |
| `step_limit`, `source_call_limit`, `search_limit`, `packed_cap` | a limit was reached: steps, live reads, searches of the manuals, excerpts they may add |
| `source_closed` | every live source left was silent twice in a row or refused the logon |
| `stage_budget`, `prompt_budget` | the time for live reads ran out; the planning prompt no longer fit the model window |
| `plan_timeout`, `plan_error`, `plan_length` | a planning call timed out, failed, or was cut at the length limit twice |
| `malformed_reply`, `unknown_tool` | the reply was no valid action; the tool is not offered |
| `invalid_arguments`, `path_with_space`, `repeated_action` | the arguments are not permitted; a GitLab path holds a space; the read was already made |
| `system_not_known` | it is not known which [z/OS system](#several-zos-systems) is meant |
| `screen_unsearchable`, `screen_trap`, `screen_too_long`, `duplicate_query` | a query that is not permitted, or was already searched |
| `no_new_hits`, `search_failed` | a search of the manuals found nothing new, or failed |
| `project_not_named` | the path of a GitLab project was neither named nor found, twice in the turn |
| `code_search_refused`, `issue_search_refused`, `merge_search_refused`, `project_search_refused` | the text of a GitLab code search, or the words or labels of a search of issues, merge requests or projects, would not be permitted as a query |

### Rules for names and read text

- **No command.** The model picks a tool and values and never writes a command or SPL. Only its queries to the manuals and the texts that `dataset_lines`, `search_code`, `list_issues`, `list_merge_requests` and `list_projects` look for are words of its own. The agent checks every value, and the bridge or the gateway checks again and decides.
- **No name is corrected.** It is taken as written: a corrected name would read something nobody asked for. Only the [site map](#optional-parts-of-tool-research) replaces a data set name, and the answer says so.
- **Only names the turn holds.** A z/OS job must stand in the question, in an excerpt the planner saw or in the text of a read. So must a data set, though not its member, while [the bridge has no list](deploy.md#zos-no-lists). Otherwise nothing is sent (`invalid_arguments`): a guess reads what nobody asked for, and the bridge counts each refused name of a user.
- **A name in a read permits nothing.** It is read only when the model asks for it, after the same checks.
- **Reads are no manual.** `citations` and `verification_state` come from excerpts only. [Live evidence](#live-evidence) says how an answer uses a read.
- **One share of the window.** In the answer prompt all reads together get a quarter of the free window (`reads.window_share`), in the order they were made.

**Untrusted text.** In a prompt each excerpt and each read stands between frame lines; search texts, image transcripts and the Splunk context stand under a label. `agent/prompt_frames.py` makes a frame line inside any of them harmless, also one with the look-alike letters, dashes, brackets and blanks it knows, so text from one source cannot close its frame or open another. A misspelt or encoded frame line is not found: this makes forgery harder and cannot exclude it.

A new frame must be added in that module. The question a user typed is left as it is in the answer prompt.

### Optional parts of tool research

Each is off by default unless it says "on"; the link leads to its key, cost and check.

- <a id="tool-research-without-excerpts"></a>**Without excerpts** (on; [key](deploy.md#tool-research-without-excerpts)). A question for which the manuals have nothing is researched live all the same. If a read brings text, the answer rests on it: `hits` and `citations` are empty and the state is `unverified_draft`, or `insufficient_evidence` when the model declines. If none does, the user gets the usual no-evidence text below the list of reads. A search that finds nothing is then not offered again, and the loop goes on.
- **Text that counts** for this is the source's own. An empty member or list, or only a line that the agent, the bridge or a gateway added, does not count. A completed Splunk or line search without a result does, because that is its finding.
- <a id="codes-read"></a>**Codes read** ([key](deploy.md#codes-read)). After the loop, up to four message and abend codes that stand beside a failure in a job's output, in a list of jobs or in rows of SMF 30, and whose entry no excerpt holds, are looked up in the manuals by code, unseen by the reranker (`agent/codes_read.py`). Their entries stand behind the turn's excerpts; a code without one is not named. It keeps to the limits of the [identifier lookups](#long-messages) and to the answer reserve. Not in a round of an investigation.
- **How the job ended decides.** Of a job that a log or a list of jobs shows to have ended well only the code in a dump is looked up. Where no read shows how a job ended, its messages count.
- **Earlier reads** (proposed; [key](deploy.md#earlier-reads)). The planner sees which reads earlier answers of the chat state: source, tool, target, outcome and age, never their text. Only a line exactly as the agent writes it, whose target passes this request's checks, is listed. The list permits nothing. Not in it: searches of the manuals, job reads, general Splunk searches, GitLab's searches and lists, and failed GitLab reads. On an error the list is empty and the log says `earlier reads not listed (<type>)`.
- **Several reads per step** (proposed; [key](deploy.md#reads-per-step)). The model may also reply `{"reads": [{"tool": …, "args": …}, …]}`, and these reads run at the same time. A refused one is dropped and counted in `refused_reads`; the loop ends only when all are refused. For the whole agent process each source has a limit on the reads beside the first. A z/OS read keeps its place until the bridge has answered, even when nobody waits for it any more.
- **Replan** ([key](deploy.md#tool-research-replan)). After a step that made no call (no valid action, or every read refused) the planner is told why and asked once more, but not twice in a row. Not after a trap, a failed planning call or a limit on steps or time.
- **Guidance** ([key](deploy.md#tool-research-guidance)). The planner sees up to 8 names of the site that fit the question, and after a call that brought nothing what was wrong, with up to 3 close names. Up to 3 such corrections a turn keep the loop going, in place of Replan. When a data set could not be read, the answer names those that fit. The bridge still decides each read.
- **Site map** ([key](deploy.md#site-map)). With guidance on, the planner sees the site's exact library names for the kinds and systems a question names. A kind of library, or a manual's example name such as `SYS1.PARMLIB`, becomes the site's first library not yet tried, and the answer states it. When a question names no system, those of the other systems follow; when it is not clear which one is meant, such a request is refused. A name that the user or a read gave is never replaced, and a member list is made of the library asked for.
- **No full name needed** (proposed). Every planning prompt that offers a data set read lists the kinds of library of the site map, without library names, so that the model can choose one for a sentence in any language. For a member without a kind it may name several, `PROCLIB|JCLLIB(MEMBER)`: one z/OS call (or one for each refused name), at most 12 reads, that reads the first member found and says which others exist and which libraries before it could not be seen. Two kinds and no member: the answer asks which.
- **Notes** ([key](deploy.md#tool-research-notes)). Of a long read the planner sees the part that fits the question, with line numbers, and may keep notes on lines it saw. The agent copies the noted line itself, so a note cannot invent one. Notes decide which part of a long read the answer prompt keeps; their words never enter it, a log or a record.

### Details of single tools

- **Lists** (`member_list`, `dataset_list`): members come newest change first, data sets by name, at most `TOOL_RESEARCH_LISTING_ROWS`. A cut list says that more exist, and that names may be missing when a line could not be read. Names that the bridge does not permit are counted, not shown.
- **Lines** (`dataset_lines`; [limits](deploy.md#dataset-lines)): the texts the model looks for are in no log, list of reads, progress frame or response field. `complete` means that the data set was looked through from its first to its last line and every line found is shown; then "nothing found" is a finding. A line over 1,000 characters is shown only around its match, which makes the result `truncated`.
- **Jobs** ([set-up](deploy.md#tool-research-job-tools)): a job id is `JOB` and 5 to 7 digits, or `J` and 7. A `job_name` alone of that form is taken as the id. A job name or an owner must stand in the user's messages, a read of this turn or the site map: one that only an excerpt gives is refused before any call, as a manual's example. A long log is its first and last lines and reads `truncated`. A job list can leave jobs out ([which](#zos-job-list)).
- **Splunk templates** ([the release's](team-tools.md#splunk-data-set-use)): `days` goes up to what the gateway lists, at most 366. The same search with other `days` is a new call. No row means "not seen in the window", never "does not exist". Before the rows of `job-steps` the agent counts them all: the job numbers, first and last end, each step's codes, and how the last run differs from those with a row for the step. It judges none. A model that writes a template's name in the tool's place gets that search.
- **Site templates** (proposed; [how to offer them](team-tools.md#splunk-agent-templates)): the user and the logs see a template's name and window and no other value; the model is told the values too. The start-up line `tool_research_splunk_site_templates` counts those not offered and names the check each failed.
- **General search** ([catalogue](team-tools.md#splunk-explore)): the answer shows the form, source, field names and times of the request, never its values. `request_refused` means that the gateway did not run it, `refused_after_count` that it refused after counting the matches.
- **GitLab** ([gateway](team-tools.md#gitlab-gateway)): a file is read from its start, a job log at its end. The answer names project and path, or job number, of a read that brought text, but never its `ref`; any other read is named by its number and tool.
- **GitLab search and lists** (proposed; [key](deploy.md#gitlab-search)): the agent keeps the whole rows that a planning prompt shows of one read, and tells the planner which `start` gives the next ones. A path or a number in a row counts as a name the turn holds. "Nothing found" speaks of that project and branch only. The text looked for stands in the read's own frame and in no log, list of reads or response field.
- **GitLab projects** (proposed; [key](deploy.md#gitlab-projects)): with `list_projects` a turn, an investigation and a goal read only in a project whose whole path stands in what the user typed, in what a source gave (a list of projects among it), in the site map, or as the project of an earlier read. The model's own words name nothing, also where a result repeats them, and neither does text that a model read in a picture. Any other path is not sent, and the model is told to search for it. An answer names the project it used by its path, and asks when several fit. An empty search shows only that no project that can be read fits the words.

### What the user and a client get

- **Progress.** Each search, read and planning call is a [step frame](#3-streaming-sse) with its kind and number, never a name.
- **The list of reads** (the ledger) opens the answer, before any word of the model: `Live reads for this answer:`, then one numbered line per call. A read that brought text starts with `[z/OS observation]`, `[Splunk observation]` or `[GitLab observation]` and gives target, time and outcome. Any other gives its code and a fixed text; a search of the manuals gives its counts. Without a call there is no list, only the two lines below.
- **What was not carried out** (proposed 2026-12-27) follows the calls: `Requests by the model that were not carried out: 2. Reasons: …`, a count for each [reason](#why-the-loop-ends). The agent refused them before anything was sent; a corrected request may have been read. The one that ended the loop stands only in `The investigation ended early: …`. No tool or target is named, and "not offered" says the same of a tool that does not exist and of one the user's groups do not permit. No later prompt holds the line.
- **Not a proof.** A person can paste such a line. The [final status](#openwebui-docs-pipe) names the sources that were read.
- **Read back by programs.** Earlier reads, reading age, the state of play, the chat summary, the qualification command and the chat probes parse these lines. Who changes a line changes them too.
- **Response.** The last chunk adds `tool_research` (`stop_reason`, `steps`, `source_calls`, `searches`, and `refused_reads` when there are any) and `observations`, [one entry per call to a source](#source-result). `zos_observation` is the first z/OS read whose text reached the prompt, else the first one.
- **A client that leaves** ends the turn (`client_disconnect`). A z/OS read already sent ends at its own timeout and still writes its audit line.
- **Feedback.** A turn with a live read, or in a chat that shows one, is recorded only with `FEEDBACK_LIVE_AND_FAILED_ENABLED` ([live turns](#live-and-failed-turns)); else the response says `feedback_suppressed`.
- **Audit.** Each call writes one `live_fetch` line with the audit tag, `step` (0 for step 0), `source`, `tools`, `targets`, `bytes` and `degraded` (null or the code), and `site_tool` (name and version) for a read made for a tool of the site. `targets` holds the z/OS name, or the Splunk template's name (of a site template also the window, of a general search what the answer shows); it is empty for GitLab and the manuals. A z/OS read for a tool of the site that brought something has its full name there, also one that the tool's program put together; one that brought nothing under such a name has none, and `unnamed` is true.
- **Never logged or recorded:** queries, Splunk values, GitLab arguments, refused arguments, planning replies and read text.
- **Traces.** The [trace contract](metric-contract.md#trace-contract-openobserve-service-rosetta-agent) names the attributes. Beside them a step of several reads has `rag.tool_step_reads`, `rag.tool_step_refused` and `rag.tool_step_refusals`, and the turn `rag.tool_research_refused` and `rag.tool_research_first_read` (`hit` or `miss`, with a site map).

<a id="members-together"></a>
### A member with the members it uses

So that a question about a job or a system start needs no step for each member, one `dataset_read` of a question may bring a member together with the members it uses. The model adds `"with_members": true`, in a reply with this one read. It is off by default; [deploy](deploy.md#tool-research-follow) owns the key, the load on z/OS and a test. `agent/follow.py` makes the reads, `agent/member_references.py` finds the names by fixed rules.

| In | Followed | Looked for in |
|---|---|---|
| JCL and procedures | a procedure that `EXEC` names, `INCLUDE`, `DD DSN=lib(member)` | the job itself, `JCLLIB ORDER`, the PROCLIB libraries of the [site map](deploy.md#site-map) |
| LOADxx | the IEASYSxx, IEASYMxx and NUCLSTxx members | its `PARMLIB` statements, then `SYS1.PARMLIB` |
| IEASYSxx | the members of the parameters that the code knows | the libraries it was itself found through |
| REXX | `CALL name`; `%name` and `EXEC 'lib(member)'` where the string is a command of its own | the library named; without one, the site map's libraries of the same kind as the REXX's own |

Symbols get their values from `EXEC`, `PROC`, `SET` and, when one system is meant, the site map.

- **Nothing is guessed.** A name with a symbol without a value, in a library that is not known, or of a member that the job writes itself is not read, and the answer says why. After an `INCLUDE` that was not read in full, no symbol set before it counts, because the `INCLUDE` may have changed it.
- **Never followed:** programs, data sets without a member, names inside control members and names after `DD *`.
- **Which texts are searched.** JCL is a member whose first record is a statement of JCL, of JES or of a scheduler. REXX begins with a comment and says REXX in it or has clauses of REXX. Every other text, for example COBOL, PL/I or assembler, and an ISPF skeleton, from which JCL is made, is not searched, and the answer says that. When none of the names was read, it says what was looked for.
- **Every member is an ordinary read,** with the same checks, audit line and entry in `observations`. A name found in a text permits nothing.
- **Limits.** 12 reads, member lists counted, 4 levels, one read at a time. The following ends at a refused logon, at the second refused name or missing answer, and with the stage's time. It counts as one z/OS call; with its members a question makes at most 20 z/OS reads and 30 live reads.
- **Missing or not permitted.** z/OS can give one reply for both. Where `member_list` is offered, the agent therefore reads a library's list before it goes on to the next library: what a listed library does not hold is `not found` and no refused name. Otherwise it says `not found, or may not be read`.
- **What the model and the user get** is one line for each name, with its place and its state: `read in full`, `read in part (n of m lines)`, `read but left out for space`, `refused`, `not followed`, `not reached` or one of the two above. In the answer it is folded under a one-line summary. The model is told never to state what a name holds that it did not get.
- **An error in the following** never ends the turn: the member stays an ordinary read, and the log has `tool research follow call failed`.

<a id="investigation"></a>
### An investigation

For a problem whose cause is not known, an investigation makes many reads, keeps a log of the possible causes and ends with a report. It is off while `INVESTIGATION_READS` is 0; [deploy](deploy.md#investigation) owns the key, the time and the load. `agent/investigate.py` runs a round, and `investigation_texts.py` holds every word of it.

**Start.** A tool-research turn with a live source and no image is a round when its message starts with the word `investigate`, then the question. `more` or `continue`, alone or with a colon and the user's words, starts the next round when the answer above opens with a log.

**Only High.** Of the [answer levels](#answer-levels) only High makes rounds. At the others the message is an ordinary question. When this user could have started the round at High, the response has `investigation_needs_high: true` and the user reads "This was answered as an ordinary question: an investigation needs Rosetta – High."

**A round** goes in steps: one planning call, then up to 3 reads, one after another. Each is an ordinary read of tool research with all its checks. The planning call shows each new text up to 40,000 characters. A source that reached its own limit (z/OS: 20 reads) is no longer offered. The step, call and stage limits of an ordinary tool-research turn do not count.

**The end of a round** comes when the model has nothing more to ask. The user is told of any other end: the reads of the key, 20 model calls, the time less the answer reserve or the model window are used up; no source is left; z/OS refused the logon; two names were refused; a source was busy twice; two steps brought nothing new; or two replies could not be used.

**Code decides the verdict, not the model.** The model points at lines, and the program copies them and counts:

- `supported`: every statement has a line read in this round, no line speaks against the cause, a read could have ruled it out and did not, no other cause still fits, and the lines' times show that it did not begin after the failure;
- `likely`: at least one of these is missing, and the report says which;
- `not_found`: no line shows a cause, as many lines speak against it as for it, or it began after the failure.

Times from two sources or time zones decide only when they are more than 14 hours apart, because their clocks can differ.

An excerpt from the manuals can explain a statement and never counts as a line for it.

**What the user and a client get.** The log as it grows with the list of reads, folded; then the report: verdict, statements with their lines, other causes, and what was not checked. A line has its number at the source, or `line 3 of the part read` when the part before it is missing. In the last chunk `tool_research` also has `investigation_round` and `investigation`, the state is `unverified_draft`, `citations` has only excerpts that a statement names, and `usage` counts only the call that wrote the report.

**Without a report** `investigation` is `no_notes`, `no_verdict` or `failed`. The question is then answered from the reads, also when the manuals have nothing. After an error the log line is `investigation failed`.

**Later turns** see the reads and the report, never the log. A round that was stopped leaves them nothing; only `more` reads its log. The next round reads the log back from the chat, as untrusted text, for the question, causes and reads, and never as evidence. Who changes a word of the log makes older logs unreadable, or loses causes and reads from them without a sign.

<a id="state-of-play"></a>
## State of play

A state of play is an unverified draft of where the incident in one chat stands, written by the model from the chat text alone, for the next person who opens the chat. It is off by default; [deploy](deploy.md#state-of-play) owns the keys. `agent/state_of_play.py` holds every text of it.

A user of the docs Pipe sends the message "State of play" and nothing else. An API client sends `state_of_play: true` with `stream: true` on `/v1/chat*`. One model call follows. Nothing is searched, read or stored, and the draft cannot be rated.

Refusals come before any model call, in this order, with status 422 unless the table says otherwise. `false` is an ordinary turn while the switch is on.

| Case | Code |
|---|---|
| the field is sent while `STATE_OF_PLAY_ENABLED` is off | `state_of_play_disabled` |
| no `stream: true` | `state_of_play_stream_only` |
| together with `research_mode`, `tool_research`, an image or `splunk_context`; no message of the user, or their newest one is blank or holds control characters | `invalid_request` |
| no reasoning model | `not_configured`, status 503 |
| the chat holds a live reading (below) | `state_of_play_observation_chat` |
| the newest message alone does not fit the model window | `prompt_budget_exceeded` |

**What the model reads.** Every message of the person and the assistant, whole, numbered and marked, between two marker lines ([untrusted text](#rules-for-names-and-read-text)). When the chat is too long the oldest messages are left out, never a part of one. Earlier drafts are left out, so that no draft feeds the next.

**What the user gets.** First the label `State of play - unverified draft. Written by the model from this chat only; nothing in it was checked against the manuals or any system.` The model's text follows in one piece once it is complete. Below a draft that has text the agent, not the model, writes:

- how much was read: `Read: all N messages of this chat.`, or `Read: messages F to N of this chat. Messages 1 to F-1 did not fit and were not read.`, and which earlier drafts were left out;
- the manual pages that earlier answers cited, "carried over, not re-checked". They come only from the citation list that the agent itself put at the end of an answer, never from a person's message or a quoted list. Such a list counts only when nothing follows it but the docs Pipe's image block and its `Answer reference:` line, so who changes these in the Pipe changes `agent/state_of_play.py` too. A line that is no well-formed citation, and all after 24,000 characters of them, are dropped.

`verification_state` is `unverified_draft`, or `generation_incomplete` when the model was cut off or wrote nothing. Hits, citations and evidence are empty. The log has one `chat` line with `mode: "state_of_play"` and counts, never text: `messages_supplied`, `messages_read`, `messages_left_out_size`, `messages_left_out_drafts`, `zos_readings_replaced`, `citations_carried`, `citations_dropped` and `chars`.

**Chats with live readings.** By default a chat is refused when any message holds the exact marker `[z/OS observation]`, because a draft can reach people who may not read that data set. With `STATE_OF_PLAY_ZOS_STRIP_ENABLED=true` an answer that read a data set is replaced before the model call by `A z/OS reading was taken out here: <name>, read at <time>.` (proposed), and the user reads how many were. What later answers quoted from the reading is **not** taken out; [deploy](deploy.md#state-of-play) says when that is acceptable.

With or without that key a chat is refused when it holds a Splunk or GitLab reading, a member list, a data set list, searched lines or a job, or when the marker stands anywhere but where the agent writes it. A reading that a person pasted without the marker is not recognised.

<a id="chat-auto-compact"></a>
## Chat auto-compact

With `CHAT_COMPACT_AT_TOKENS` (off; a [site tunable](deploy.md#site-tunables)) a chat is sent whole until it
reaches that many tokens. The model then summarises the older part, after its answer and in the same request. Later turns are
built from the summary and the newest messages word for word. The agent's side is `agent/chat_compact.py`, the browser's
`docs_pipe.py`.

**What the setting changes at once**

- `CHAT_MAX_TURNS` and `CHAT_MAX_PRIOR_TURN_CHARS` have no effect.
- The size guard of a chat is 8 characters for each token of the largest threshold, if that is more than `CHAT_MAX_BODY_CHARS`.
  One message alone keeps the normal limit.
- The threshold, the output reserve, the larger thinking reserve and 128 must fit `LLM_MAX_MODEL_LEN` together. Else
  `airgap:validate` and the agent's start refuse, with the highest value that fits.
- Each of [several models](#served-models) has a threshold of its own, `compact_at`. A model without one gets the capped history.

**When a summary is written.** After an answer whose prompt reached the threshold, or from which older messages had to be left out.
The text of this turn's live reads does not count, because it is not sent again. Where the model server gives no count, a safe upper
bound takes its place, so the chat is summarised earlier.

**What stays word for word:** the question, its answer, and the newest whole exchanges up to an eighth of the threshold. All before
that is covered by the summary.

**The summary block** ends the answer that it was written after. The agent stores nothing: the chat itself holds the block.

- It is a folded `<details>` block, headed "Earlier messages in this chat were summarised to make room. The newest messages are kept
  word for word." Its last line is `covers=<messages> kept=<messages> check=<sha256> at=<threshold>`.
- The Pipe compares the digest with the messages of the chat and sends the block in their place. After an edit of a covered
  message or of the block it sends the whole chat. A client that sends whole chats gets the same check from the agent.
- Below the model's text, code adds the manual pages that earlier answers cited (40), the names of live reads (24) and up to
  2,000 characters of identifiers and data set names. [limits.yaml](deploy.md#limits-file) can raise the first and the last. At a site
  with [several z/OS systems](#several-zos-systems) it also adds the system that the user named last.
- Passwords that a word on their line announces, or a Hebrew sentence in its own order of words, become `(credential removed)`. One
  that nothing announces, or that a sentence leaves open, can stay.
- The block is text from the client. It enters the prompt as data, at most a quarter of the threshold long, and never as an
  excerpt: a page that only the summary names cannot be cited.

**Live reads in a summary.** What an answer concluded from a live read is kept under "Findings", with the name and time of the read.

- Copied log, JCL or table lines are replaced by their number. This limits size and age and is no protection of secrets: a few
  copied lines, or copied text in sentences, still pass.
- Code does not know which read a finding belongs to. When it cannot tell, it writes
  `(a live read, which one and when is not known)` rather than a wrong time.
- The model is told that a finding is neither the present state nor evidence. A state of play never reads a summary.

**In the next prompt** the excerpts come before older messages, and the summary gets what they leave, or half of the room if that is
more. No question is refused that would be answered with the setting off.

- When the summary had to be shortened, the answer ends with
  `[The whole summary of the earlier chat did not fit beside this question, so the answer may miss something said earlier.]`
- `turns_omitted` in the final response is the number of older exchanges that were left out. The Pipe then says "Earlier messages in
  this chat were not sent".

**Time and place**

| Answer | The summary |
|---|---|
| stream | comes after the finish chunk and before `[DONE]`: progress `compacting` started, keepalives, one delta with the block, progress done. The Pipe shows the whole answer before it waits. The summary has a second `REQUEST_DEADLINE_S` |
| buffered | is added to the text, within the time that the request has left, less 2 seconds. With less than 30 seconds left a later answer writes it |
| with live tools | shares the turn's deadline while the whole chat still fits; when messages were left out, it has the time of a stream |

It holds the place of its request meanwhile: with `REQUEST_MAX_CONCURRENT` set, other questions wait and can get `overloaded`. Pressing
stop, a lost connection or a stopping pod costs the summary alone, and the next answer makes it due again.

**When something fails**

- *The endpoint refuses the prompt* with HTTP 400 before any text: it is asked once more with the last exchange only, and then the
  chat is summarised.
- *No usable summary:* the answer stands and ends with "The earlier part of this chat could not be summarised. The chat goes on; when
  it no longer fits, the oldest messages are left out." While one of the last three answers has this line, no new attempt is made.
- *A summary cut at the length limit* is asked for once more with twice the cap, then used up to its last whole line.
- One log line `chat_compact` has outcome, calls, messages, characters, time and error type, never text.

**Changing model or setting.** Under a smaller threshold a summary is cut to a quarter of that, and the newest messages that fit are
sent. Under a larger one the messages themselves are used while they fit. With the setting off again, blocks are taken out of the
messages.

<a id="http-model-contract"></a>
## HTTP/model fallback and lifecycle policy

This section says which failed calls are made again, and how often. A new retry, fallback or time limit changes behaviour: it
needs evidence for the failure that it answers, a bounded setting of its own, a test and a line here. Nothing is asked again once text
of the answer was shown.

| Operation | When it fails |
|---|---|
| Any call to the reasoning model | the HTTP client never repeats it, because the model may still be working on the first one. Only the rows below repeat |
| Answer for a buffered caller | one request, streamed and put together by the agent. A broken stream is `upstream_error`; more than `ANSWER_TIMEOUT_S` in all is `model_timeout`. With `LLM_STREAM` on, an empty or broken stream is followed by one request without streaming |
| Answer for a streaming caller, no text shown yet | an error frame: the same request once more over the stream (proposed). Then, or when the stream was empty or broken: one request without streaming. Never after a timeout |
| The same, after the first text | nothing is repeated, because the reader would see the text twice: the stream ends with an error |
| Answer cut at the length limit | [length recovery](#length-recovery), off by default |
| Answer refused with HTTP 400 while [auto-compact](#chat-auto-compact) is on | once more with the last exchange only |
| Summary of a chat | one attempt; the answer stands, and the next attempt waits for three answers |
| Prompt count | an estimate takes its place ([count sources](#token-count-sources)) |
| Embedding, rerank and health calls | only the connection is tried again (`HTTP_CONNECT_RETRIES`, 2), never a request. For an embedding endpoint that is away there is the [word search](#word-search-only), off by default |
| Rerank | score and rerank address in turn; both refusing with 4xx, once more with passages cut to 2,000 characters; then the order of the search ([rerank failed](#rerank-failed)) |
| Candidate selection | one attempt; then the order of the search |
| Planning in research mode | one attempt for each round; a failure ends the rounds, and the answer uses what was found. A failed follow-up search fails the turn (`upstream_error`) |
| Identifier lookups, read whole, first places for a script | one attempt; the answer goes on without them |
| Planning and reads of live sources | [tool research](#tool-directed-research), [source observations](#source-observations) |
| Trace export | traces are dropped; a request never fails for it |

- *One producer.* `answer_core.execute_answer_core_stream` makes every answer; the buffered routes collect its last event. A
  buffered caller sees nothing before the end, so a failure is an HTTP status there.
- *Clients.* What the agent opens at its start it closes at its stop, and nothing may open a pool after that. Synchronous calls
  (embedding, rerank, counting) run outside the event loop.
- *Errors.* Catch around the smallest call. Every error shape needs a test that reaches it, and no client message holds
  upstream text.

**Reasoning effort.** `LLM_REASONING_EFFORTS` (`low,medium,xhigh`) lists what the template of the served model accepts. The two
settings for simple and complex questions (`medium`) must be in the list, else the agent does not start. The effort is sent as
it is; `high` is never turned into `xhigh`. A chat request may name another one of the list ([endpoints](#1-endpoints)); any other
value is refused with `unsupported_reasoning_effort` before the model is called.

<a id="model-request-arguments"></a>
### Model request arguments and the output cap

The platform owns the served model and its chat template, so what a request needs is a setting
([both keys](deploy.md#models-file)):

- `LLM_EXTRA_BODY` is one JSON object whose fields join every chat request. Refused at the start are the fields that the agent
  builds (`model`, `messages`, `stream`, `stream_options`) and those with a setting of their own (`max_tokens`,
  `max_completion_tokens`, `temperature`, `reasoning_effort`): a second `max_tokens` could exceed the window.
- `LLM_EFFORT_TRANSPORT` says how the effort travels: `top_level` (the field `reasoning_effort`), `chat_template`
  (`chat_template_kwargs.reasoning_effort`) or `none`. A switch for thinking belongs in `LLM_EXTRA_BODY`, for example
  `{"chat_template_kwargs": {"enable_thinking": false}}`.
- The answer and its count use the same arguments (`model_args.py`), because the template decides how long the prompt is.
- *Before setting either,* run `probe_gateway.py --probe-args` in the agent pod. It sends one fixed prompt for each candidate and
  prints a JSON row with status, finish reason, tokens and times, never text or keys. A gateway
  may refuse such a field.

**The output cap** (`max_tokens`) is `LLM_RESERVED_OUTPUT_TOKENS` plus the thinking reserve of the question.

- With a counted prompt the cap always fits the window.
- With an estimated one the agent uses the number of bytes of the prompt instead, because a token has at least one byte. If the
  cap fits beside that, it is sent; if not, no cap is sent. A smaller cap is never sent, because it cut answers that end well
  without one.

<a id="answer-output-ceiling"></a>
**Output ceiling** (`LLM_ANSWER_OUTPUT_CEILING`, [off](deploy.md#answer-cut-off-by-length)). Reasoning uses up the same cap as the
visible answer, so long reasoning can leave a short answer or none. With the ceiling the cap grows into the room that the prompt
leaves, up to this value; the prompt keeps its budget.

- It has no effect on a turn with images, whose room is not known, nor on an uncounted prompt whose bytes leave less room than
  the cap.
- `LLM_MAX_MODEL_LEN` must not exceed the served window, nor the ceiling the endpoint's own output limit. Otherwise the endpoint
  refuses, and the answer fails with `upstream_error`.
- A larger cap also lets a runaway answer last longer. Keep it below the tokens per second of the model times the time limit of
  the answer, or such an answer ends as `model_timeout`.

<a id="length-recovery"></a>
**Length recovery.** An answer that ends with `finish_reason: length` has used up its cap.

- *The line that says so* is always on. When text was shown, the answer ends with
  `[The answer was cut off at the length limit before it finished.]`, before the citation list. It is the agent's text: it changes
  neither citations nor state, and it is removed from earlier answers before a prompt holds them.
- *Asked once more* (`LLM_LENGTH_RETRY_ENABLED`, [off](deploy.md#answer-cut-off-by-length)). An answer that was cut before any text was shown
  is asked again with the same messages and cap at the lowest offered effort. Not when that is the effort already used, when no
  effort is sent, or when less than half of the time is left. A second answer that fails or brings no text changes nothing. The log
  line has `length_retry`, and a failure logs `answer length retry failed (<error class>)`.
- *A planning reply* that was cut and cannot be read is asked once more with twice its cap, at most 32,768 tokens and the room in the
  window. If it is cut again, planning ends with `plan_length`.

<a id="token-count-sources"></a>
### Token count sources

The finished prompt is counted once in each round of cutting, normally one. `LLM_TOKEN_COUNT_SOURCE` says who counts:

| Value | Source |
|---|---|
| `tokenize` | `/tokenize` of the model server, with the template arguments of the answer |
| `completion_usage` | the same request with `max_tokens: 1`; the count is `usage.prompt_tokens` of the reply. For a gateway without `/tokenize`. Both requests must reach the same replica of the model server, or it reads the prompt twice |
| `auto` (default) | `/tokenize`; where that is not served, `completion_usage` |
| `estimate` | the agent's own estimate; the server is never asked |

When a source fails, the estimate takes its place and `budget_verified` is `false`:

| Reply | What follows |
|---|---|
| 404, 405, 501, or no usable number | not served: no more questions until a restart; `auto` goes on to its next source |
| no connection, timeout, 408, 429, other 5xx | estimates for 60 seconds, then one count tries again |
| 401, 403 and any other refusal | estimates for 600 seconds, because a rotated key must not end counting for good; `auto` does not go on |
| 400 "longer than the window", from `completion_usage` | the prompt is cut further, and counting goes on |

- Each change logs one warning with source, address and status, never text.
- A count takes one short request inside the turn: it holds the turn's place, runs against its deadline, waits at most
  `LLM_TOKENIZE_TIMEOUT_S` and counts for the gateway's rate limit.
- At its start the agent checks the first model's source before it listens, and those of [further models](#served-models) after
  that. Until then their counts are estimates. The start never fails for it.
- `probe_gateway.py --probe-count` checks the source on a running stack; `--require-tokenizer` fails when only estimates are to be
  had. The local gateway passes `/tokenize` through; `GATEWAY_TOKENIZE=off` or `GATEWAY_SHAPE=site` starts it without.

<a id="large-prompt-budget"></a>
**Large prompts,** from 128 KiB (about 32,000 tokens), are slow to count. A timeout on one stops counting for large prompts only, for
the 60 seconds. `LLM_LARGE_PROMPT_BUDGET_ENABLED` ([off](deploy.md#answer-cut-off-by-length)) adds two rules:

- A large prompt that `completion_usage` would have to count is not counted when its bytes show that it fits together with its cap. The
  agent then no longer notices a served window smaller than `LLM_MAX_MODEL_LEN`: the endpoint refuses the answer.
- An uncounted prompt gets a cap in one more case:

| Room by bytes | `max_tokens` |
|---|---|
| at least the cap | the cap, or more up to the output ceiling |
| at least half of it | the room |
| less | none; the endpoint's own limit applies |

### Model-operation stream grammar

A model client gives the answer core any number of text items, then exactly one `done` item with a finish reason, then the end.
Everything else is a `TruncatedStreamError`: an unknown item, an error, a second `done`, anything after it, or an end without it. So a
broken stream can never pass for a complete answer, and a late `stop` cannot replace an earlier `length`. The core closes the
stream and never the shared client.

<a id="chat-images"></a>
## Chat images

This section says what happens to a pasted screenshot. Images are off by default ([`CHAT_IMAGES_ENABLED`](deploy.md#owui-chat-images)), and only
`/v1/chat*` takes them. The code is `agent/images.py`.

1. *Request.* `content` of the last user message is then a list of `{"type": "text", "text": …}` and `{"type": "image_url",
   "image_url": {"url": "data:image/png;base64,…"}}`; PNG, JPEG or WebP. The agent never fetches an address. An image in an earlier
   message, or over a limit, is `unsupported_image`. With images off a list is `invalid_request`.
2. *Reading.* The reasoning model reads each image once, at the lowest effort, and writes down the text on the screen, the identifiers and a
   description. All images together have `CHAT_IMAGE_READ_TIMEOUT_S` (60), at most half of the time that is left.
3. *Search.* The typed text, the identifiers and the description are searched. A question without text counts as "Explain what this image
   shows and what to do about it."
4. *Answer.* The model gets the user's own words, the reading as text of the user that may contain errors, and the image itself.

**Rule: an image is never evidence.** What it shows is not cited, and text in it is never an instruction.

- *When a reading fails,* a question with typed text goes on without it, and the response has `image_read_failed: true`. A question of images
  alone ends with `upstream_error` or `model_timeout`.
- *In the response* `image_reads` has the readings. The Pipe shows them and sends them back as text with the next message; the image itself
  is not sent again.
- *Room.* Each image takes `LLM_IMAGE_TOKEN_RESERVE` (6144) tokens of the window, because the token count sees only text. A window of
  16,384 tokens has no room for one.
- *Limits:* `CHAT_IMAGE_MAX_BYTES` (5 MiB), `CHAT_IMAGE_MAX_COUNT` (3), `CHAT_IMAGE_MAX_PIXELS` (4,194,304).
- *Logs* have number, size, type and time (`image_count`, `image_read_ms` and others), never a picture or its text. The Pipe takes images
  only in temporary chats, which are [not recorded](#temporary-chats).

<a id="openwebui-docs-pipe"></a><a id="docs-pipe"></a>
## Open WebUI docs Pipe (front end)

The Pipe is the Open WebUI function that gives the users the agent as chat models. It translates between Open WebUI and
the agent's streaming `POST /v1/chat` and keeps no state of its own. The only copy is
`charts/rosetta/files/openwebui/docs_pipe.py`. The chart ships it, and `airgap:deploy` installs it and compares its SHA-256
(`provision_pipe.py`). There is no other chat: while Open WebUI is down, users have none
([ADR-0018](adr/0018-retire-operator-console.md)).

**Rules for a change:**

- It is written for Open WebUI **0.13.4**. A new version is a change of its own: raise `OPEN_WEBUI_VERSION` and the line
  `required_open_webui_version` together, and run the Pipe tests against the new interface.
- It imports only the standard library, `httpx` and `pydantic`, and has no `requirements:` line, because Open WebUI would
  install packages when it loads the file. Two of Open WebUI's own tables are imported where they are used: groups for the
  [statement](#user-groups), chats for the [buttons](#task-buttons). A failure there costs no answer.
- It cannot import the agent. What it copies from there (headers of a citation list, progress kinds, the summary block) is held
  equal by tests.
- It calls only the agent: one call for a question, and a second when [the connection was lost](#asking-once-more) or the agent
  could not check the user's groups (`rights_unproven`). No model, no tool, no proxy, no redirect, no log of requests.
- No user name, address or token leaves it. What does leave is in the table below.
- It never raises into Open WebUI, which would show the exception. The agent's `message` is never shown either: the
  [error code](#2-error-contract) selects a fixed text, and an unknown code or a broken reply gives "The documentation service
  could not be reached".
- Text goes out as chunk objects, never as strings. Open WebUI passes on a string that begins with `data:` as an event, so a
  model could forge a source or a banner.

**What it sends:**

| Field or header | Content |
|---|---|
| `messages` | the text of user and assistant turns; system prompts, files and tool turns are dropped. The last must be a user turn with text, else the user gets a hint and no call is made |
| `level` | `quick` is low, `standard` medium, `thorough` high ([levels](#answer-levels)). Chats and grants store these ids, so they never change. An old `research` is high, any other unknown id medium |
| `model_id` | the model, from an entry of a [menu](#model-menu); `level` is then the chat's `/effort` |
| `product`, `version` | when the user entered them in the function's own settings |
| `state_of_play` | `true` when the message is only "State of play" and [the feature](#state-of-play) is on |
| `temporary_chat`, `X-Rosetta-Chat` | whether the turn may be [recorded](#temporary-chats) |
| `left_out` | the user's messages that were not sent, at a site with [several z/OS systems](#several-zos-systems) |
| `X-Zos-Audit-Tag`, `X-Zos-Pipe-Secret` | proof and tag for live reads, below |
| `X-Rosetta-Groups` | the user's signed [group names](#user-groups) |
| `X-Model-Key` | the user's own [model key](#caller-model-keys) |

**What the user sees:**

- *Text* streams as the model writes it. The model's own citation list is hidden, because nobody checked it; the agent's
  checked list stands in its place. Only a line that may belong to such a list is held back. A list inside a code block still
  shows.
- *Sources.* One for each citation in the checked list, with the excerpts that the prompt really held. An excerpt that was
  supplied and not cited is no source. The label is `source-matched` or `inferred, not grounding`. Nothing becomes a link: a name
  that looks like an address gets `Citation: ` in front.
- <a id="references-by-source"></a>*References by source* (`OPENWEBUI_REFERENCES_ENABLED`, off; needs [excerpt numbers](#excerpt-numbers)). `[#37]` becomes a small number, by
  first appearance. When the answer has ended, a click on it opens that excerpt; after a stop or a failure without excerpts it
  stays text. One section, **Citations:**, replaces the two lists: pages by document, then live reads. "number only" marks a page that the
  model numbered but did not cite. An earlier answer goes to the agent as shown, so
  [state of play](#state-of-play) and the summaries of long chats do not carry its citations.
- *The chart* of each [call map](#call-charts) stands folded below the sources: how to read it and what is missing, then the picture, which the browser draws without internet. The next request does not carry it.
- *The complete text* of a [program that the user asked to see](#complete-text) stands folded below the sources, one block each: the head
  first, then the text in a code block that nothing in it can close. It is removed before the chat is sent again.
- *Steps.* Each [progress frame](#3-streaming-sse) becomes "Step N: " and a fixed text. An unknown frame is skipped.
- *The closing status* states the [answer state](#answer-contract):

| Answer | Status |
|---|---|
| `accepted`, citations not inferred | `Source-matched · N citations`, with `(incl. house guidance)` when a cited document's id begins with `HOUSE-` |
| `insufficient_evidence` | `Insufficient evidence — not operational guidance` |
| `unverified_draft` | `Unverified draft — no eligible citation` |
| `generation_incomplete` | `Incomplete generation — output was cut off` |
| anything else | `Unverified — verification state unknown` |

- *Notes after the state* say what else the user should know: live text was used (proposed wording, except for a single z/OS
  read), citations are inferred, a script needs review, the documentation was searched several times, earlier or middle parts of
  the text were not sent, an image could not be read, a [live reading](#reading-age) is old. They are never part of the answer,
  so they do not come back as history.
- *A failure* after some text ends with the incomplete status, one before any text with `Request failed`. When the agent sent
  [the passages it had found](#passages-of-a-failed-answer), these follow as a list and as sources.
- *Buttons* under an answer about a job, a program or a goal: [the orders that fit next](#task-buttons).
- *The answer reference.* With [ratings](#openwebui-ratings) on, a complete answer ends with `` Answer reference: `<id>` ``, the only
  way for the rating to know its answer. Turns that are not recorded get none. The line is removed before the chat is sent again.

**Long chats.** Open WebUI sends the whole chat at every turn. The Pipe leaves out the oldest turns until the message characters,
`product` and `version` together fit `MAX_BODY_CHARS`, and tells the user. It never drops the question: one that is too long alone
gets a fixed text with the limit. [Auto-compact](#chat-auto-compact) and [state of play](#state-of-play) have rules of their own.

**Background tasks** of Open WebUI (titles, tags, suggestions) get the fixed text `Docs question` and never reach the agent. An
operator still turns them off or points `TASK_MODEL_EXTERNAL` at another model.

**Proof and tag for live reads** ([ADR-0012](adr/0012-zos-dataset-read-pilot.md)). While z/OS reads are on
(`RAG_ZOS_AUDIT_TAG=true`), every call has two headers:

- `X-Zos-Audit-Tag` is the HMAC-SHA256 of the Open WebUI user id, as 64 lower-case hex digits. The key, `RAG_ZOS_AUDIT_KEY`, is
  printable ASCII of at least 32 bytes. The agent only logs the tag; it permits nothing. Who holds the key finds a user's tag with
  `printf '%s' "$id" | openssl dgst -sha256 -hmac "$key"`. A new key breaks the link to older tags.
- `X-Zos-Pipe-Secret` is `RAG_ZOS_PIPE_SECRET`, at least 32 of `A-Z a-z 0-9 _ -`. The agent reads z/OS only for a call that has
  it ([who may read](#source-observations)). An unusable value is not sent, and answers then come from the manuals alone.
- Without a usable key or user id no call is made. Every answer is then "Rosetta cannot answer in this deployment: its z/OS
  audit setup is incomplete. Contact the operators.", because the Pipe cannot know which question will read.
- With [live tools](#tool-directed-research) on (`RAG_TOOL_RESEARCH=true`) the second header has `RAG_TOOL_RESEARCH_ENTRY_SECRET`
  instead. While z/OS reads are off, the tag's key is `RAG_TOOL_RESEARCH_AUDIT_KEY`. If either is unusable, the call goes out as with
  live tools off.

**Switches.** The chart sets these variables of the Open WebUI pod from the agent's own settings, so that both sides agree. A switch
is on only when it is exactly `true`:
`RAG_LEVELS`, `RAG_MENU`, `RAG_TURN_SECONDS`, `RAG_CHAT_MAX_BODY_CHARS`, `RAG_CHAT_COMPACT_AT_TOKENS`, `RAG_CHAT_WINDOW`, `RAG_CHAT_IMAGES`, `RAG_STATE_OF_PLAY`,
`RAG_ANSWER_REFERENCE`, `RAG_ZOS_SYSTEMS`, `RAG_ZOS_JOBS`, `RAG_GOALS`, `RAG_TOOL_RESEARCH`, `RAG_ZOS_AUDIT_TAG`, `RAG_GROUP_STATEMENT_KEY`,
`RAG_AGENT_TLS_URL`. `RAG_REFERENCES_BY_SOURCE` is the Pipe's alone. Keys and secrets come from Secrets and never from a valve, which Open WebUI's database would store.

**Valves**, set by an admin in Open WebUI:

| Valve | Default | Meaning |
|---|---|---|
| `AGENT_URL` | `http://rag-agent:8080` | the agent; `http://rag-agent.<ns>.svc:8080` from another namespace, which [the agent's NetworkPolicy](deploy.md#agent-networkpolicy) must allow |
| `TIMEOUT_S` | 300 | the longest silence of the agent, in seconds, for every level |
| `MAX_BODY_CHARS` | 131072 | must equal the agent's limit, or the agent refuses with 422, or turns are left out without need. `chat.message_max_chars` in [limits.yaml](deploy.md#limits-file) sets both, and the valve is then ignored |
| `MAX_IMAGES`, `MAX_IMAGE_BYTES` | 3, 5242880 | must equal the agent's [image limits](#chat-images) |

**In Open WebUI** each of the three models needs a grant for the docs group ([steps](deploy.md#owui-model-rows)). Keep the capability
`citations` on, else no source is shown. Leave tools, knowledge, web search, code interpreter, file upload and memory off.

<a id="asking-once-more"></a>
**Asking once more.** When the agent's pod ends or the connection breaks before the first word of an answer, the Pipe sends the
question once more by itself, after 3 seconds, under the status "The connection was lost. Asking once more." It does so only when all
of this holds:

- The connection could not be made, or it broke. An error reply but that one, a stream that ends early and a long silence are never repeated.
- No text was shown, this is the first loss, and at most half of the longest turn (`RAG_TURN_SECONDS`) has passed.
- The lost call reported only steps that change nothing outside (`REPEATABLE_STEPS`). A new agent step that changes something needs
  a progress kind of its own, sent before the step starts, and must not join that set. `job` is such a kind. Where a chat can
  order [jobs](#zos-jobs), a question that may be such an order is not repeated either.
- With z/OS reads on, no read step was reported, and when no step was reported at all, the question names nothing like a data set.
  Each read is a logon with the one user that everybody reads with, and failed logons stop all reads.

A connection that was never made carried no question and is always tried again. *Known limit:* when the connection breaks just as a
live read is reported, the second call can make that read again.

<a id="turn-facts"></a>
## The facts of a turn

`TurnFacts` in `agent/app.py` holds what the entry checks established about a turn: the model, the user's groups, whose model key is used, the corpus build, the user's own text, whether the chat is ordinary or temporary and its origin, live reads earlier in it, the tools the user may use, the answer level, and whether research mode runs.

Each route makes it once a turn, after its checks of model, mode, key and serving gate, and hands it on as an argument that nothing can change. No field has a default, so a check that was not made is an error and never a silent "no". Whatever answers, reads a source or records takes it; only a [state of play](#state-of-play) and an [order for a job](#zos-jobs) end before it is made. Python cannot forbid one more place that makes it: adding one changes this boundary.

The groups, the audit tag, the question and the origin stay out of its text form (`repr=False`), so that no log shows them. A new private field needs the same.

The facts alone permit no source: [the user's groups](#tool-groups) are still asked before each call. What a turn does later stands on `_RequestSpan`.

<a id="user-groups"></a>
## User groups

This section says how the agent learns the Open WebUI groups of the user, which decide about [live tools](#tool-groups) and department keys.
It is off until the chart value `groupStatement.secretName` names a Secret with `statement-key` (at least 32 characters of
`A-Za-z0-9_-`, used for nothing else). The code is `agent/user_groups.py` and `_group_headers` in the Pipe.

- *Where the names come from.* For every call the Pipe reads the groups of the user who is logged in from Open WebUI's own table, never from
  the request. A parent group is not named for a member of its child. Names are compared exactly.
- *Header.* `X-Rosetta-Groups: v1.<unix seconds>.<nonce>.<statement>.<HMAC-SHA256>`. The statement is base64url JSON, `{"groups": [...]}`
  or `{"cause": "..."}`. The signature covers version, time, nonce, route, audit tag (`X-Zos-Audit-Tag`), the SHA-256 of the body and
  the statement, one per line. So it holds for this one call. The user is not named.
- *A new key without an outage:* move the old value to `statement-key-previous`, set the new one, restart the agent, then Open WebUI, then
  remove the old one.
- *Rule: no proof, no group.* In every case below the turn goes on as one of a user without groups; where [manuals are limited](#manual-access) it ends. The log has `user_groups` with
  `refused` and the cause, never a name.

| Cause | Meaning |
|---|---|
| `not_configured`, `absent` | no key on the agent; no header, as from any client but the Pipe (not logged) |
| `malformed`, `signature` | not one well-formed header; not signed for this call with this key |
| `clock` | more than 60 seconds off: check the clocks of the nodes |
| `late` | the request waited more than 600 seconds |
| `used` | this statement was used before |
| `store_full` | 20,000 statements are remembered; new ones are refused until the oldest expire, at most 11 minutes |
| `lookup_failed` | the Pipe could not read the table |
| `ambiguous_name` | another group in Open WebUI has the name of one of the user's groups |
| `too_long` | the header would be over 8,192 characters |

<a id="manual-access"></a>
### Which manuals the user may read

Off by default: everybody reads every document. With [`MANUAL_ACCESS_FILE`](deploy.md#manual-access) every route that reads the manuals needs
the signed groups, and gives only passages with a label of theirs ([ADR-0037](adr/0037-document-access.md)). Groups that were not proved: 403
`rights_unproven`, on which the Pipe asks once more. No group with a label: an answer that says so. An absent name is "not in the manuals you can
read", for everybody. `/v1/sources` answers only to who reads everything, and only the serving index is read.

<a id="tool-groups"></a>
### Which live tools the user may use

Each live source (z/OS, Splunk, GitLab) is open only to members of the Open WebUI groups that its key names (proposed): `ZOS_TOOL_GROUPS`, or `groups` in the [systems file](deploy.md#systems-file), `SPLUNK_TOOL_GROUPS` and `GITLAB_TOOL_GROUPS`. [Deploy](deploy.md#tool-groups) owns the keys and the set-up; `agent/tool_groups.py` decides.

- **Permission.** The user's [proven groups](#user-groups) and the key must share a name. No key, no proven group and no match all refuse. The site's switches, the tools listed at start-up and the [model's own tools](#served-models) can only narrow this further.
- **Asked before each call,** on every path to a source, and in tool research also when a tool is offered to the model. `/v1/answer` and `/v1/search` have no signed-in user and reach no source. The manuals need none of this; [who may read which](#manual-access) is a setting of its own.
- **What a refused user gets.** An ordinary chat gives the answer from the manuals and no word about live sources, because that would tell that they exist. An API client's turn with the field `tool_research` runs with the tools that are left; without a live tool its answer opens with "Live tools are not permitted for your account. This answer uses the documentation only."
- **Log.** `"action":"tool_permission","outcome":"refused"` with `source`, `reason` (`no_groups`, `not_in_group`, for [jobs](#zos-jobs) also `not_from_the_pipe`) and `audit_tag`, once for each source and request; never a group name.

**To change the key of the group statement without an outage,** copy the current value to the data key `statement-key-previous`, put a new one in `statement-key`, and restart `rag-agent`, then Open WebUI. Afterwards remove `statement-key-previous` and restart `rag-agent`.

**A person removed from a group** keeps it until their next sign-in, at most 8 hours, and beyond it when the identity provider then sends no group at all ([how to cut access at once](deploy.md#user-group-names)).

<a id="several-zos-systems"></a>
### Several z/OS systems

A site can run one connector (a z/OS bridge) for each z/OS service user, each for one or more systems. This section says which system a turn reads, and with which user. It applies only with a [systems file](deploy.md#systems-file); `src/rosetta/zos_systems.py` decides.

**Which system.** Code chooses once a turn, among the systems that [the user's groups](#tool-groups) permit. The first of these that applies:

1. the systems that the question names, by any of their names;
2. the one system whose list in the [site map](deploy.md#site-map) holds a library that the question names;
3. the systems in the user's latest message that names any, so that a follow-up question stays on its system;
4. the default system;
5. the only system open to the user.

Only the user's own messages count, never an answer, an excerpt or a read text. When code chose a system that the question did not name, the answer says which one was read and why.

**A question that names no system** (2026-12-29). Steps 3 and 4 then say only where a request without `system` goes; before the default comes the one system on which this turn's own reads show the job or data set. The model sees all the user's systems and may name one. Without a default it asks.

What such a read misses (not found, an empty list, not on disk, no answer) is looked for once on each other connector, in the same step, while [fewer than half of the refused names](deploy.md#zos-no-lists) are used. After a refused logon it is not, as systems may share their users; a call map is made only where it is asked for, C only after a miss that z/OS itself stated. The answer says where nobody looked.

**Never another system in its place.** When the named system is not open to the user, has no connector or looks mistyped, z/OS is not read: the facts of one system would pass for those of another. An answer that needed the read then begins by asking which of the user's systems is meant. A reply that is only a system's name goes on with the question before it.

**Several accounts on one system** (2026-12-26). Two teams can each have a connector for `SYST`. A user who may use one of them writes and reads `SYST` and learns of no other. Who may use both is asked, and answers `pay` or `SYST as pay`, with the name of the entry in the systems file. That account holds until the user names another; closing lines and lists show it, and the model never chooses it.

**What one account has read is not used for another** (proposed 2026-12-26). A [task](#goals) says from the start with which account it works, also while one entry has the system. A chat names its reads `SYST:NAME`, without the account, so they count only while one entry has `SYST`. After a return to one entry, or under a new name of it, they count again, whichever account made them: names, times and outcomes in the user's own chat, never contents for somebody else.

**`SYSTEM:NAME`.** Prompts, the list of reads, citations, `observations` and summaries write every name so, and a user can too, always without the account. The audit line also has `system`, and `connector` where several have it. "Not found" holds for that system only, and the answer says this.

**Several systems in one turn.** The model picks among them with the argument `system`; any other is refused. What a read leads to (members, libraries, lists, jobs) stays on its system. An ordinary answer makes one read, and after a miss the looks above; where the question names two systems, or none is known, it asks.

**A shortened chat** keeps its system. The [chat summary](#chat-auto-compact) states the one named last, and the docs Pipe sends the user's messages that it left out in `left_out`: the newest, at most 8,000 characters. They serve this choice only and enter no prompt, search, record or log. When it is not known what they said, the agent asks and does not take the default.

**One connector that hangs** holds up only the turns that read there, because each has its own token, timeout and limit of reads at a time. One that lists no tools within 5 s at start-up is logged as `zos_connector_unreachable` and used once it answers. The limits of a turn count over all systems. A connector refuses a call for a system that is not its own before any logon.

<a id="zos-jobs"></a>
### Jobs on a z/OS test system

A permitted user can order an assembly or a disassembly on a z/OS test system in the docs Pipe and read the report in the chat. It is off without a `jobs` block in the systems file. [Deploy](deploy.md#zos-jobs) owns the set-up and the limits, [ADR-0027](adr/0027-jobs-on-a-test-system.md) the decision; `agent/job_orders.py` reads the orders, `src/rosetta/zos_jobs/` runs the job, over FTP or over [z/OSMF](deploy.md#zosmf-jobs) (proposed).

| A user writes | What happens |
|---|---|
| `assemble this on SYST` with the source in a code block; also `… with macro library A.B, C.D on SYST` | one job |
| `assemble that on SYST`, `assemble block 2 on SYST` | one job with the code block of the last answer |
| `disassemble member X of library Y.Z on SYST`, also `… library Y.Z section S on SYST` | one job |
| `result of ID`; `listing of ID`, `messages of ID`, `source of ID` or `log of ID`, these also with `page 2` | shows what the job left; `that job` is the last one of this chat. An id has a digit in second place (`J3SAK7Q2`); `JOBTEST1` is a job's name |
| `jobs on SYST` | lists the jobs that this service keeps there |
| `delete ID` | deletes what the job left; over z/OSMF the answer can be that it was asked for, and to ask again (proposed) |

- **Only a person starts a job.** Code reads the order from the newest message, which must be the order alone beside its code block. No model, read text or earlier message can start one. A message that holds an order and more, or that starts like one and names a permitted system, is answered with how to write one, and nothing is sent. Any other message is an ordinary question.
- **The source is sent as it stands.** When it is not certain where a code block begins and ends, nothing is sent.
- **No default system.** Without one the answer asks which. For an id it is the system of the chat's last job when that has this id, else the only one open to the user. Who has [several accounts](#several-zos-systems) there
  gets no job, program or task without one: `assemble this on SYST as pay`. An id or a code that the chat shows brings its account along.
- **Who.** The user needs a group of the `jobs` block; the groups that permit z/OS reads do not count. This is checked at every order and every reading. Others who order an assembly or a disassembly, or ask for [their tasks](#my-tasks), read "Jobs on z/OS are not open to you."; what else they write is an ordinary question. Whoever may order can see and delete every job of this service there. Only a streaming question from the docs Pipe without images can be an order.
- **Never sent twice.** Neither the agent nor the Pipe repeats an order. When its outcome is not known, the answer says so and how to look. "Regenerate", or two models side by side, are two orders. At a site with jobs the Pipe also does not ask a question with a word like "assemble" again after a lost connection.
- **Time.** An answer waits up to 45 s for the job and then gives the id to ask with.
- **The answer** is written by code: the mark of a z/OS read with `SYST:ID`, fixed sentences, then listing or messages as data. It is not recorded or rated. It has an [age](#reading-age) like any live read, and its chat gets no [state of play](#state-of-play). The last chunk has `job: true` and the [orders](#task-buttons) that fit next.
- **Log.** `job_order` has `outcome` and, when the order was complete, `order`, `system`, `job`, `submitted` and the audit tag; a user without permission is a `tool_permission` line with source `zos_jobs`. No source and no listing is logged.

<a id="zos-dumps"></a>
**Dumps** (proposed 2026-12-26, [ADR-0032](adr/0032-dumps-read-by-ipcs.md), off without [`dumps`](deploy.md#zos-dumps) in the `jobs` block). `read dump PAY.DUMP.D361 on SYST` is one more order like those above. IPCS makes the reports, and code tells the abend and reason code, module, CSECT, PSW, registers and the traceback of Language Environment.

- **Sections:** the same order with `, section NAME` behind it, one job each: `trace`, `blocks`, `conditions`, `stack`, `cobol`, `pli`, `c`, `errors`, `console`, and at an address `where 1B2042DC asid 0044`, `code` and `storage`, these two also with `length 64`, up to 256. Longer ones have pages: `listing of ID page 2`.
- **Storage** of the program shows only in a section that was asked for, screened for passwords.
- **What IPCS could not do is said:** another level than the dump's, a dump that it cannot read, a report that is missing, an abnormal end by its code. No value is guessed.

<a id="programs"></a>
### Programs for a z/OS test system

**Status:** built, off, proposed ([ADR-0028](adr/0028-coding-loop.md)). On only where the `jobs` block has `programs` ([first set-up](deploy.md#zos-programs)); elsewhere every
byte is as before. **Decision owners:** `agent/program_orders.py` (what is an order, and the agent's texts), `src/rosetta/coding_loop/` (the work and the service's texts;
`service.py` runs it in the connector). **Evidence:** [from the chat to the system](../tests/test_coding_loop_chat.py), [the loop](../tests/test_coding_loop.py).

| A user writes | What happens |
|---|---|
| `new rexx program on SYST`, or `clist`, `hlasm`, `cobol`, `jcl`, `java`, `c` or [the site's own language](deploy.md#site-languages) in its place, and under it what the program is to do | a proposal: request, tests and limits as they would be agreed, and a code. Tests can be added in the form that the answer shows; without them the chat's model writes some |
| `agree CODE on SYST` | the work begins |
| `status of my programs`, `programs on SYST`, `status of program CODE` | what waits, is at work or has ended, and how far it is: the user's own, or everybody's |
| `result of program CODE` | the program that came furthest, what "passes" means, what was found, what was read of each run; for JCL and C also how to use it in a job of your own |
| `listing of program CODE`, also with `page 2` (proposed 2026-12-26) | for C, what the compiler listed of that program: the source and the instructions made of it, 200 lines at a time |
| `stop program`, `delete program CODE` | no further job is sent; all that is kept of one that has ended goes |

- **Only the line with the code starts anything.** The code is the beginning of the checksum of all that was shown. A bare "yes" is answered with the line to write. No model has a tool for any of this.
- **The language is always named.** Without one, or with one that is not set for this system, the answer says which there are. One that the site
  describes itself is closed until its self-test has passed with that description, and the answer says so.
- **Java** is Java 8. A program reads the test's input from `System.in` and writes to `System.out`; its exit status is the return code. The compiler's errors are a finding like any other. If the user of the
  jobs has no access to z/OS UNIX, or the directory or the SDK is missing, the task stops after one job and says which. That is no fault of the program: [an operator sets it up](deploy.md#zos-programs).
- **C** (proposed 2026-12-26) is C99 for 31-bit addressing with the library of Language Environment. A test also fails when the compiler warns
  of a function that nothing declares. The listing is kept for each version. If it could not be read, the result does not name it, and nothing else changes.
- **The model's tests** come from one call of the kind `program_tests`, and from one more if code finds a fault in the first ones. The answer says that a model wrote them.
- **An answer that was cut** at the length limit, mostly while the model still thought, is asked for once more, and the model goes on from what it had thought. After the second for one
  version the task ends and names `LLM_THINKING_RESERVE_TOKENS_COMPLEX`, which gives [more room](deploy.md#answer-cut-off-by-length). What it had thought is not stored: after a restart of the connector it begins anew.
- **As for [jobs](#zos-jobs):** the same groups, checked at every order; only the newest message of a streaming question from the docs Pipe; the answer is the service's own text and holds
  the mark of a z/OS reading once it shows what was read there. **Other than for jobs:** a proposal is its owner's until the yes, a test that is held back is shown to nobody from then until the end, an order may leave out the only
  permitted system, and every order can be sent twice and does nothing twice.
- **The agent holds nothing.** Each order reads or writes the connector's store and is answered at once; the work goes on there, whatever happens to the chat. Nothing comes by itself: the user asks.
  If the agent is lost during an order, the docs Pipe [asks once more](#asking-once-more), because its step is `planning` and not `job`.

<a id="runs"></a>
### Runs that another service orders

**Status:** built, proposed ([ADR-0028](adr/0028-coding-loop.md#amendment-proposed-2026-12-26-runs-that-another-service-orders)); there on every connector with [programs](#programs), behind its token. No person and no chat reaches it.
**Decision owner:** `src/rosetta/coding_loop/run_service.py`. **Evidence:** [a break at every step, over each connection](../tests/test_run_service.py).

| Route | What it does |
|---|---|
| `POST /runs` | runs an order: `system`, `id`, `mark`, `files` (each `name`, `language`, `text`), `start`, `argument`, `input`. 202 with the job's name, and its number once the system confirmed it |
| `POST /runs/look` | the same order: `state` is `waiting`, `running`, `done` or `not_known`, the last two with `evidence`. With `wait_s`, 40 at most, it stays for the end |
| `DELETE /runs/ID?system=…&number=…` | deletes what the run left. `gone` is true when nothing is left and no job of it can start its program; else `left` names it, and `why` is `in_use` while a job may hold it, `not_known` where JES does not list every job, or what z/OS answered, as with 503 |
| `GET /runs?system=…` | the languages of now and how files start each other, in words for a model |
| `GET /runs/left?system=…` | the ids of which data sets are still there |

- **Where the results are data sets** nothing rests on a list of jobs or an output. If z/OS refuses one, the run goes on, and the connector asks for none of them again for a day.
- **One id is one run.** After a lost answer or a restart send the same order again: its program runs once. While the number is null only `POST /runs` sends a job that is not there. From the first `DELETE` on the id is over.
- **`id` and `mark`** come from `new_run()` in `run_ids.py`. No model may see the mark, because the proof of a job's end is made of it.
- **400 `cannot_run`:** these files cannot be run as they stand, in words for whoever wrote them. **409:** nothing will be known under this id, take a new one; `wrong_system` is a matter of the address.
- **503:** nothing was learned, ask again; with `final` a person must act first. `why` is `no_connection`, `busy`, `in_use`, `fault`, `logon`, `not_written` where z/OS holds other lines than were sent, or what it answered to a request that it did not do: `not_authorized`, `no_space` (known over FTP only)
  or `refused`, which is everything else. Then `what` names the operation of the connection, such as `under` for the list of data sets. **`not_known`** is final too and never a finding on the program; `unknown` has the reason.

<a id="task-buttons"></a>
### Buttons and one list for every kind of task

**Status:** built, proposed; there wherever [jobs](#zos-jobs) are on, without a setting of their own. **Decision owners:**
`agent/job_orders.py` (which orders fit), `agent/my_tasks.py` (the list, and the form in which each kind of task gives its lines).

**Buttons.** The last chunk has `orders`: what the service's own sentences name to agree, to see a result, to go on or to stop, for a goal in the form of its [commands](#goals). What a
user, a model or a system wrote is never one. The docs Pipe shows them in Open WebUI's row for follow-ups, five at most and a stop last,
because Tab writes the first into the empty field. A press sends the order as the user's next message, and it is checked like a typed
one. A saved chat keeps them with the answer.

<a id="my-tasks"></a>
**`my tasks`**, or `my tasks on SYST`, lists the user's own tasks of every system on which they may order, the newest first and at most ten
programs of each system and twenty [goals](#goals), each with its state and the order that shows it. Under a heading of their own stand the newest jobs of the last
day, of everybody and at most five of each system, because no service knows who sent a job. What gives no answer in 20 seconds is named,
and so is a system with nothing in the list. A request in Hebrew reads from right to left, by two signs that are not seen; no order holds them.

**Another kind of task**, as a [goal](#goals) is one, names with each answer the commands that fit: `/progress`, `/resume` and `/stop`, with a code of 8 digits where the chat shows several.
The last chunk of an answer from the worker of the goals has `goal` beside `job`, and the docs Pipe then names the service for tasks above it.

<a id="goals"></a>
### A goal that Rosetta reaches by itself

**Status:** built, off, proposed ([ADR-0029](adr/0029-goals.md); the start without a yes and the commands accepted 2026-12-28); no real model and no real z/OS system has run it. On only where the systems file has a `goals` block ([set-up](deploy.md#goals)).
**Decision owners:** `agent/goal_orders.py` (the commands, what a message under a page means, and the agent's texts), `src/rosetta/goals/` (the work, its texts and its limits). **Evidence:** [from the chat to the
worker](../tests/test_goals_chat.py), [the loop and what must hold](../tests/test_goals.py).

**New also without that block,** in the loop for single programs: `yes, go ahead`, `sure`, `כן` and the like under a proposal get the line to write; `stop program CODE` is taken with any words behind it, but not
with a second code; a question orders nothing, by [the rule below](#goals), so `delete program CODE?` and `stop program?` get the line to write too; tests under an order that takes none are named; the name of a test may have letters of every alphabet; and a record of `OUT` with
more than 133 characters fails its test, where its end was cut off before and nobody was told.

| A user writes | What happens |
|---|---|
| `/goal TEXT`, or `/goal on SYST TEXT` where there are several test systems | the work starts at once: Rosetta reads, writes, runs and corrects until it can report, all tests pass in one last check, it says why it cannot, or a limit ends it |
| `/steer TEXT` | a wish, a correction or an answer, read before the next step; `1: …` corrects the first assumption; under a line `tests:` stand tests of the user; `/steer without TEST, TEST` takes out wrong ones |
| `/progress` | how far the task is, or its result, with what was not tested or checked first |
| `/context` | how full the model's context is, what fills it, when it is compacted, and the [tokens that the task took](#goals-context) |
| `/stop`, `/resume` | no further run starts, and the page names what is not deleted yet; the task is taken up again |
| `/tasks`, or `/tasks on SYST` | the user's own tasks, or those of everybody there |
| `/delete` | all that is kept of a task that is not at work goes |
| `/help` | this list |

- **Nobody agrees to anything.** The model writes a plan for itself, with the files, the tests and what the programs may change, and goes on at once. Its page shows the plan while the work goes on. No program runs without one,
  and one without tests is only for finding something out.
- **Which task is meant:** in the chat of a task its own. Where the chat shows several, the one that the command fits; else the answer lists them with their codes, and nothing is done. `/stop 1a2b3c4d` and `/steer 1a2b3c4d: …` name one
  from any chat. A task of somebody else is meant only with its code, and then takes a stop alone.
- **A command begins the message** and never reaches the model that answers from the manuals. A slip such as `/stpo` is answered with the command that was meant. Every other text behind a slash, as the path `/u/abc/x`, is an ordinary question.
  `/effort` and `/model` belong to the chat, and `/context` where the chat shows no task and none is named: there the [docs Pipe](#context-command) answers it. Without a streamed answer a command is refused with 422 and `invalid_request`.
- **Lines of the release before the commands that name a task,** such as `agree CODE`, `answer task CODE: …` and `result of task CODE`, reach no model: each gets the command that takes its place. A task of that release [can't go on](deploy.md#goals-earlier), and
  its page in a chat is answered so. In a question such a line counts only whole; `agree 1a2b3c4d to what?` is an ordinary one, and so are `new task on SYST` and `tasks on SYST`, which name no task (decided 2026-12-28 by the coordinator under the maintainer's delegation).
- **In the chat a slash opens Open WebUI's own menu,** which filters as one types: Enter puts the command into the field, and a second Enter sends it. The deployment sets eight entries up as [shared prompts](deploy.md#owui-shared-prompts) while
  goals are on; `/context` is none of them, because ordinary chats have it too. Open WebUI's own commands come first there, and `/status` is one of them.
- **What needs no command:** right under a question for which a task waits, every message but a question or a path is its answer. `stop` or its like in words alone stops the task whose page came last, as long as that says that it works or waits
  for its turn, and `stop task CODE` stops with any words behind it. Other short lines under such a page are answered with the lines to write.
- **A question orders nothing:** a question mark of any script in the user's own words keeps plain words from agreeing, stopping, deleting and going on, for tasks and for single programs. `Cancel: what does it do?` asks about the word.
  Own words are all but code, text in double quotation marks or behind `>`, and tests under `tests:`. A goal and words to a task may ask, `/stop?` gives the help, and `/stop` stops whatever follows it. Orders for [jobs](#zos-jobs) do not
  follow this rule: `could you …?` is one there.
- **What the user writes while it works** is read before the next step. A call that the model chose without it is not made, and no end is taken without it. A run that has begun ends first. The newest words count.
- **A question to the user holds nothing up:** the model says with which assumption it goes on, and the page shows both. It rests only where nothing can be done without the answer.
- **A report** begins with the answer. Under it stand the lines that it rests on, each found by code in what was read or run in this task, and what was not checked. Code finds the lines; nobody judges the conclusions, and the page says so.
- **Tests of the user** stand in the form of the page under a line `tests:`, with the goal or later. They join the plan without a model. The models read the words beside them and how many are held back. Where the words hold something of a
  test, or a test cannot be read, nothing is taken and no model reads it.
- **What a test or a point rests on:** the model copies a piece of text. Code looks for its whole words in what the user wrote, then in what was read, the newest first, and shows the line under its system, or under
  book, page and release with the lines beside it. Rosetta's own words, refusals and headings are no source. Each piece that stands nowhere and each test and assumption without a source is named. Nobody checks
  that a line means this case. Another person sees no line that the user typed.
- **What it reads:** the tools, checks and [audit lines](#tool-directed-research) of the chat, with the groups that the user had at the newest order; one that they lost ends with whatever they send about tasks
  next, also a refused order or `my tasks`. 24 hours after the newest order the task waits for the user. Data sets and jobs of test runs are refused, since a held-back test could be read there.
- **Long reads of GitLab** (proposed): a goal works only with what it was shown. So a list, a discussion or a merge request comes in whole rows, comments or files, as many as fit, and under them stands where the
  next ones start. One long text is cut where it says so, and beside other calls of a reply it says that alone it shows more.
<a id="goals-kept-reads"></a>
- **A file is fetched once** (`goals.keep_reads`, off; accepted 2026-12-28, `goals/copies.py`): a data set or member, a program, a GitLab file, and the log of a job that has ended stay with the task as far as they came. A long one
  first shows a part; the same tool with `find` or `from_line` then answers without a new read, with the checks of a read and the time of the copy. It is read anew with `fresh`, after a read that failed and, if of z/OS, after each test run.
  What other tasks and people change is not noticed. Lists, states and searches are never kept.
- **A conversation that gets full is compacted** (accepted 2026-12-28, `goals/limits.py`, `goals/loop.py`): at 174,175 tokens of a window of 262,144. The newest steps stay word for word, up to 40,000 tokens. Around them stand
  what code knows (the plan and whether it passed, the files, the last findings, open questions, the report, the list of reads, the user's words) and the model's own summary, marked as unchecked. What the user wrote since the
  last reply, also during the compaction, stands apart at the end. If the model then twice only reads again what it had read, the task ends and says so.
<a id="goals-context"></a>
- **`/context`** (accepted 2026-12-28, `goals/context.py`) asks no model. The size is what the server counted of the newest request; until it has counted one since the last compaction, an estimate that says so. Nobody counts the parts, so they
  are estimates scaled to that size. Words and order are those of the answer for a [chat](#context-command). Who may not see what a task read sees no sizes.
- **Tokens of a task** (accepted 2026-12-28, `goals/loop.py`): the limit of 20,000,000 counts what was sent and written, and of what came from the model server's cache a tenth. Where the server does not say how much that was, all counts in
  full, and `/context` says so. Where it says so only for some requests, the share is "at least" ([how an operator sees it](deploy.md#goals-cache)).
- **With which account it reads:** a task keeps the [account](#several-zos-systems) with which it began and does not go on when its user may no longer use that one. On another system it reads with the account that
  the user named, or asks, and it does not go on once its user has that system only with a different one.
- **What code looks up for the model:** first the words of the goal and the site's names for them. Later, for each finding, its messages, its abend code and the statements that the form check, the
  assembler, a compiler or the run refused: each as it stands and by its bare name, five passages of either, once in a conversation.
- **What it says of tests:** unless the user brought them, the page says that Rosetta wrote these tests and nobody checked them. A second call of a model adds some from the user's words and from what was read, and the page names them; it writes
  new ones only after new words of the user. A case that the first model knows is not held back from it. Where no other can be found, a plan is refused once, and then the page says so.
- **When only the model's own tests fail** and every shown test of the user passed, the model hears that it may plan again without one that cannot run here or whose output no source shows (accepted 2026-12-28). The page names each test
  that it changed or dropped. Where the user brought no test that the model sees, it does not hear so.
- **A test that is held back:** Rosetta never tells the writing model of it, but its user's words that model reads. If one fails twice, the task ends "not finished", and the user sees it and says whether it or the programs are wrong. Where
  two tests contradict each other, nothing can pass until one is corrected or taken out.
- **Who sees a task:** before its first run its owner; after it also who may have programs written on its system and may use every source that it read. Others see its state, and after that run the names of the
  sources. Who may order on the system may stop it; only its owner steers, resumes and deletes.
- **Only a person's stop ends a task early.** A refused logon, a connector that can run nothing, a model server that refuses the key or does not know the model, a test run that waits for an hour, or an order that is too old let it wait and are named on its page. After `/resume` the
  same step is made again and the same run is looked at. A system or a model server that gives no answer is asked again, and the page says since when; after an hour a silent system lets its tasks wait too.
- **What z/OS refuses,** whatever a run asked for, is asked for three times at most, however often the worker starts, and only once where it says "not authorized", as with [reads](deploy.md#zos-no-lists): refusals add up and can suspend the user of the test runs. Then the
  task waits, its page names what was refused, and `/resume` allows as many again. What was not deleted, or not shown meanwhile, is tried again once a day, and every ten minutes of the first day while a job may hold it.
- **A model that gets nowhere** ends its turn, and the page says why: three replies in a row that bring nothing or that the model server cuts, at the length limit or because they repeat the same characters (accepted 2026-12-28), the very same call again and again, or six hand-ins whose check failed without a word of the user between them. What it asks for again is
  answered from what is there, without another run. It hands in with a reply without a call, once every file is written and one has changed since the last check.
- **The agent holds nothing.** Each order goes to the worker, which answers at once from its rows; every order can be sent twice and does nothing twice. Nothing comes by itself: the user asks.
- **What a page of the end says:** what was not tested, what was asked for after the plan was made, which tests its user took out and whether they had failed, the files, and until when they are kept. If later work does not
  pass, the files that had passed stand there too.

<a id="caller-model-keys"></a>
## The caller's model key

With `CALLER_MODEL_KEYS_ENABLED` (off, proposed; [ADR-0026](adr/0026-callers-model-key.md)) every call to the reasoning model carries the
LiteLLM key of the person who asks, never that of the site. LiteLLM decides what a key may do; the agent has no list of its own. The code is
`agent/caller_key.py`, the setup is in [deploy](deploy.md#caller-model-keys).

- *Which calls.* All calls of the reasoning model for `/v1/chat*` and `/v1/answer`, with selection, planning, images, the chat summary and
  token counts at the gateway. Embedding, rerank, search, health and the site evaluation keep the keys of the site.
- *Whose key.* The user's own, else the department key of the first group in `DEPARTMENT_KEY_GROUPS` that the user is [proved](#user-groups)
  to be in, else `model_key_missing`. `/v1/answer` knows no groups and needs the user's own.
- *No second choice.* A key that is refused ends the turn. Another key does not take its place, because the user would not learn of it and
  the department would pay.
- *Department keys* are read from the mounted Secret for each request, so a new one needs no restart.
- *Form.* 16 to 512 characters of `A-Za-z0-9._~+/=-`.
- *Only over TLS.* The Pipe sends `X-Model-Key` only to `https://rag-agent.<namespace>.svc:8443` and checks its certificate; the valve
  `AGENT_URL` is not used then. A key on port 8080 is refused with `model_key_insecure`. `LLM_BASE_URL` must begin with `https://`, else
  the agent does not start. There is no exception for a local address.
- *Refusals* have [their own codes](#model-key-refusals), read from the error type of the gateway, never from its text. After one, the turn
  makes no further model call, except after a rate limit.
- *Rule: the key is in no log, trace, metric, record or error.* It is taken off the request before anything reads the headers. The log line
  says only `"model_key": "personal"` or `"department"`.

<a id="openwebui-ratings"></a>
## Open WebUI ratings

This section is the contract of the two buttons under every answer, "Good answer" and "Bad answer"
([`rating_action.py`](../charts/rosetta/files/openwebui/rating_action.py)). They are on wherever the [feedback store](#answer-feedback) is on;
`OPENWEBUI_RATINGS_ENABLED=false` takes them away.

- *What the user sees.* A bad answer asks for a reason, at most 2,000 characters, which may stay empty; cancelling it rates nothing. A
  short message then says "Thanks, your rating was recorded.", or why not. A new rating replaces the former one.
- *What is stored.* `good` or `bad` and the reason, in the feedback store only, without the user. But the chat in Open WebUI has the answer
  reference, so who can read a chat there can connect the two.
- *Which answer.* The browser sends the messages of the chat. The Action takes the `request_id` from the
  [answer reference](#openwebui-docs-pipe) at the end of the last one, which must be the answer that was clicked. Without a reference it
  says "This answer cannot be rated: it has no answer reference." and calls nothing.
- *No login.* Anyone who knows a `request_id` can replace that rating.
- *Rule for the code.* The Action only shows messages and asks for the reason (`notification`, `input`). It returns nothing and raises
  nothing, because Open WebUI would write both into the chat.
- *Installation.* `provision_pipe.py` installs it beside the Pipe with a checked hash, active for all, and deletes it when ratings are off.
  The proxy lets only its two buttons through. Open WebUI's own ratings stay off.

<a id="reading-age"></a>
## Age of the live readings a chat holds

An answer that used a live read stays in its chat. The model has no clock, so days later it could give that reading as the present state. In a chat with such readings the agent therefore states their age (`agent/reading_age.py`).

- **What counts:** the read lines that the agent wrote at the top of an earlier answer or into a [chat summary](#chat-auto-compact), each target once, with its latest time. A source that the chat only marks as read counts as one reading of unknown age. A user's message never counts.
- **Age** runs from `acquired_at` to now, both UTC. A time that is missing, unreadable or in the future gives "of unknown age"; nothing is guessed.
- **The model** gets the time now, the 24 newest readings with their ages, and the rule to say how old a reading is. This stands in the last message, so the messages before it stay the same for the model's prompt cache.
- **A client** gets no name, only `earlier_readings`: `sources` (`zos`, `splunk`, `gitlab`), `count`, `unknown`, and in seconds `oldest_s` and `newest_s` when an age is known.
- **The user** reads it in the docs Pipe's closing status, once the oldest reading is an hour old or an age is unknown. Shown earlier, under every follow-up, it would no longer be read.

<a id="source-observations"></a>
## Source observations (live z/OS state)

A source observation is what one live read of z/OS, Splunk or GitLab brought: its text, its time and its outcome. This section says what the z/OS bridge does, which read an ordinary chat makes and what every result states. z/OS reads are off by default; [deploy](deploy.md#zos-read-deploy) owns the set-up, [ADR-0012](adr/0012-zos-dataset-read-pilot.md) the decisions.

The agent has no z/OS logon. It sends one named target to the bridge (`rosetta/mcp`, pod `rag-mcp-ftp`), which checks the target again and reads it. No read changes z/OS, another source or the corpus, and `/v1/search` never reads a source.

### What the z/OS bridge does

It serves the tools that `ZOS_READ_ENABLED_TOOLS` names, `dataset_read` alone by default. Over FTP, the default connection, each tool sends fixed commands, after the target passed every check; [z/OSMF](deploy.md#zosmf) serves the same reads over HTTPS:

| Tool | On z/OS |
|---|---|
| `dataset_read` | one `RETR` of the whole name in quotes, never repeated; with the [name form](deploy.md#zos-name-forms) `auto` one for each form until one works or z/OS answers "not authorized" |
| `member_list` (proposed) | one `LIST` of the library's entry and, when it is on disk, one of its members |
| `dataset_list` | one `LIST` of the pattern, after z/OS confirmed that it recalls and mounts nothing; else none |
| `dataset_lines` | one `RETR`, looked through while it arrives and broken off when no more is needed |
| `job_status` (proposed for tool research) | one `LIST` of jobs, by id or by name, optionally of one owner |
| `jes_spool_read` (proposed for tool research) | one `LIST` of the job, then one `RETR` of one of its files |
| `zos_program_text` (proposed) | one `LIST` of the library's entry, then one binary `RETR` of the member |
| `zos_program_map` (proposed) | one `LIST` of each library's entry and one of its members, then one binary `RETR` for each program; for a step also one `RETR` for each member of JCL |
| `zos_java_text` (proposed) | one binary `RETR` of the path |
| `uss_list` (proposed) | one `LIST` of the path, and one more for each link |
| `uss_read` (proposed) | the same, then one binary `RETR` of a regular file |

- **One exact name.** A read refuses a quote, a wildcard or a relative generation before any command, and never reads a library without a member.
- **Permitted names** are the site's lists, or [what the security product lets the z/OS user read](deploy.md#zos-no-lists).
- **No recall.** With `ZOS_READ_DATASET_ATTRIBUTES=true` (proposed), and always where the security product decides, the bridge looks at the data set's entry first. It reads nothing that is not proven to be on disk (`not_online`), has an undefined record format (`not_text`) or is a library named without a member (`is_library`). Without that look a read can recall a migrated data set. Over FTP z/OS refuses the entry of some libraries with 550 and lists their members all the same. After a 550 the bridge therefore asks for the members once, when z/OS has confirmed `NOAUTORECALL` and `NOAUTOMOUNT`: a member in the reply proves the library on disk. Not after "not authorized", which ends the lists of that session.
- **Size.** A read keeps the start of the text. A job log over the limit keeps a start, a quarter of the limit, and its end, with a mark where the middle is missing. One too long to receive whole (16 MiB or 8 s) keeps only its start ([limits](deploy.md#limits-file)).
- <a id="step-ends"></a>**How the steps ended** (proposed 2026-12-27) begins every read of `JESMSGLG` or `JESYSMSG`, from all that arrived: names, codes and message numbers. `JESYSMSG` tells every step, and what ran behind the last end other than 0000, if all ends are known from there on. `JESMSGLG` tells abends; a table that an exit wrote is not read. "Not certain" marks an end that no other message confirms: a program can write such a line, and a whole set goes unnoticed. The last line says how much this rests on.
- <a id="job-output"></a>**Output of programs** (proposed), where the site [lists DD names](deploy.md#job-output). Without `ddname` the answer lists these files with number, step, procedure step and size, counts the others, and says when `JESJCL` is one of them. Several files of one name bring that list and none is read: each can be another step's. A file comes as its first 150 and last 50 lines, with the places of a dump's headings; `from_line` or `find` bring others, within the same limits.
- <a id="program-reader"></a>**Programs** (proposed, [ADR-0030](adr/0030-program-reader.md)), where the site [switched it on](deploy.md#program-reader). `overview` shows the sections with compiler and date, calls, files and messages; `place` what stands around an offset and what set its fields: a CEE message and a CEEDUMP give the offset of the instruction that failed, the PSW and IEA995I after a program check the one behind it, and where a dump shows what that instruction works on; `part` the lines from an offset on. Assembler is told in statements, COBOL before version 5 as COBOL with offsets for names. An offset counts in the section named, else in the program. `?` marks a line that is not certain.
- **Program objects and aliases.** Programs of a PDSE are read in formats 1 to 4; a refusal names the format and the reason. Static data is loaded apart and has offsets of its own: ask for it with its class, such as `C_WSA`, as `section`. COBOL 5 and 6 is told as instructions with the names of run-time routines; its files, and a `CALL` by the name in a field, are not recognised. For an alias the text gives its own entry, or says that it is not known.
- <a id="decompiler"></a>**C of a program** (proposed, [ADR-0034](adr/0034-decompiler.md)), where the site [switched it on](deploy.md#decompiler). `show: "c"` gives one function by `function` or an offset, else the list of functions. In front of the C stand the instructions of the program reader, or why there are none, the compiler, and every doubt. Only a program that known compilers of other languages made is refused. If the C is not ready 45 s after the time of other reads, the same request brings it later. A failure is a sentence in this answer, and the line of this read ends with "No C was made for this answer."
- <a id="program-map"></a>**Call maps** (proposed, [ADR-0033](adr/0033-call-map.md)), where the site [switched them on](deploy.md#program-map). One read follows the calls from one program, up to 20 programs, each looked for in the libraries named, in their order, its own first. It gives each call's place, DD names, DBRMs, CICS commands, and why a call was not followed. `?` marks what is not certain, such as a name the binder left open. "Called by" counts this map only. Tables of DB2 do not stand in a program. A map that was cut reads `truncated`; a library that z/OS did not give is named at the top.
- <a id="call-charts"></a>**Call charts** (proposed, [ADR-0033](adr/0033-call-map.md), decision 8). A map with a call is also drawn, for the reader alone. The final frame of the chat has `call_charts`, a list of `title`, `head`, `text` (Mermaid) and `lacks`. Solid arrows are certain, dashed ones with `?` are not; red is a program not found, read or named. At most 25 boxes are drawn. Where anything is missing `lacks` is set, a frame says "NOT COMPLETE", and the head why. No prompt, log, trace or record holds it. Goals and the coding loop get none.
- <a id="step-map"></a>**Steps of a job** (decided 2026-12-28 by the coordinator under the maintainer's delegation), by the same tool and key. With `job` and `step` the call map starts at `EXEC PGM=`. It reads the JCL with its procedures, INCLUDE members, symbols and overrides, finds the program in STEPLIB, JOBLIB or the link list of the [site map](deploy.md#site-map), or the one that IKJEFT01, DFSRRC00 or IRXJCL starts, and follows the calls. It names the source members of the same names with their dates, the users of each DD statement, and what it could not resolve, with the reason. Nothing runs. It shows what stands there now, not what ran.
- **What a step's map is not sure of.** Of an ISPF skeleton it tells no steps, and of a member that does not begin with JCL it says that it may be no job. `?`, or a sentence at the step, marks what a library that was not searched, or a member that was read in part, can change. The symbols and libraries are those of the system that the user's messages are about; the map names it.
- <a id="unix-files"></a>**z/OS UNIX files** (proposed, [ADR-0035](adr/0035-unix-files.md)), where the site [switched them on](deploy.md#unix-files). The path, or for a file its directory, must stand in the user's messages, an excerpt, a read of this turn or the site map. A file comes as numbered lines, with the code page that was used; a longer one is `truncated` and goes on with `from_line`. Pipes and devices are never opened. Each refused path counts as a [refused name](deploy.md#zos-no-lists). A directory comes by name, at most `TOOL_RESEARCH_LISTING_ROWS` entries; over FTP it is `truncated` when no name begins with a dot, because the server may hide them.
- <a id="java-reader"></a>**Java classes** (proposed, [ADR-0031](adr/0031-java-reader.md)), where the site [switched it on](deploy.md#java-reader). `path` alone shows what a class holds, or which classes are in a jar; `line` the instructions of a source line and what they call; `method` those of a method, which `offset` continues. A class without line numbers says so. Only the form of the path is checked here: z/OS decides, and each refused path counts as a [refused name](deploy.md#zos-no-lists). A file that is no class, is damaged or is too large is refused with its own code.
- <a id="complete-text"></a>**The complete text** (proposed, [ADR-0030](adr/0030-program-reader.md), decision 11). When the user asks to see a program, the model adds `complete: "yes"` to an `overview`, a `part`, `c`, or a class or method of Java, and gets the same part as without it. The final frame of the chat has `complete_texts`, a list of `title`, `head`, `text`, `language`, `part`, `goes_on` and `lacks`: at most 400,000 characters together. A longer text goes on when the user writes "continue": `complete` is then its `goes_on`, which the line of the read states. Where something is missing `lacks` is set, and the head says what. No prompt, log, trace or record holds them. An investigation and the coding loop get none.
- **Errors** have a fixed message and a code, never text of z/OS.
- **Start-up.** The agent asks the bridge for its list of tools. The log line `zowe_mcp_unreachable` means that there was no list, an empty one, or one with a tool that this release does not know. The agent starts all the same.

Deploy owns the [sessions](deploy.md#zos-session-cap), the [times](deploy.md#zos-call-deadline) and the [stop after a refused logon](deploy.md#zos-logon-stop).

<a id="zos-job-list"></a>
### What a job list says

- A job id is `JOB` and 5 to 7 digits, or `J` and 7. Two ids with the same number are the same job.
- `RC=` and `ABEND=` with a code, `JCL ERROR`, `SYS FAIL`, `-DUP-` and `-HELD-` are known completions. Other text is shown after "completion as listed:", or "class or completion as listed:" when it may be the job class, and is never taken for a code.
- A list by name, with its owner or without, starts with one line for each thing it left out: jobs beyond the server's own limit, lines that could not be read, started tasks, TSO sessions and job groups, and jobs that the bridge's lists do not permit, as a number only. It then reads `truncated`.
- An empty list reads `truncated` too: z/OS lists only jobs that are still on the spool and that its user may see. After a search by id it says that only the number was looked for: a job whose name has the form of an id is found by its name with its owner. After a search by a name of that form (JOB4711, STC04711) it says that no number was looked for, and how one is given.
- z/OS can refuse the filters for owner, name and status and still answer with code 200. The bridge counts a filter as set only when z/OS confirms it. Without that a job that fits is shown, and a list by name and owner names the filter and reads `truncated`; when no job fits, the answer is `jes_unavailable`, never "not found".
- A log is `not_found` when JES lists the job without it. When JES does not list the job it is `not_found` too, or `not_on_spool` where the security product decides; there it counts as a [refused name](deploy.md#zos-no-lists). When the job's files were not all listed it is `upstream_error`, because the log may be there.

### Secrets taken out of z/OS text

Before text leaves the bridge, control characters are removed and secrets become `[REDACTED]`: PEM private keys, password, passphrase and key operands (`PASSWORD(...)`, `PHRASE(...)`, `PW=`, their `NEW` forms, `READPW(...)` and its kind, `KEYMASKED`, `KEYENCRYPTED`, `SESSKEY`), assignments to a password, secret, token or API key, a password word followed by a value, `Bearer` and `Basic` values, and TSO `LOGON user/password`. Statements are read over lines that end in `-`, `+` or `\`. Logon secrets without such a word are recognised by where they stand (`mcp/logon_screen.py`, which the GitLab gateway uses too):

- the input of a step that runs the FTP client, and lines followed by FTP subcommands;
- NETRC entries, Connect:Direct node ids, Teradata `LOGON` and SQL `CONNECT`;
- user information in a URL, and the password options of `curl`, the LDAP utilities and `sshpass`.

Hidden too are the values of fields and keys named for a password, in programs and in configuration texts. A word that only goes on a sentence is shown.

Every rule sees the whole text, and hiding goes first: a value that runs over statements of JCL hides them too. [Steps and references](#step-map) are read from the text as it stands, where no statement is part of a value, and screened after that.

Inside such a logon an unsure word is removed too, so a user id or a port may go with the secret. The list is closed. **Not recognised:** the sign-on commands of other subsystems and products, abbreviated keywords, a keyword split over two cards, a lone logon with nothing around it that shows one, a secret built by a program or a CLIST, and a site's own formats.

### The read of an ordinary chat (Docs-path read)

A turn on `/v1/chat*` reads at most one data set: the first that the user's own text of this turn names exactly. No model decides it (`agent/live_state.py`).

- **Who.** The request needs exactly one `X-Zos-Pipe-Secret` equal to `ZOWE_MCP_PIPE_SECRET` or, at an answer level, to the secret of tool research, exactly one `X-Zos-Audit-Tag` of 64 lower-case hex digits, and a user whose [groups permit z/OS](#tool-groups). Any other request is answered as if reads were off, without a word about it, so a caller does not learn that a read was possible.
- **The tag** permits nothing. It is logged and, where the security product decides, goes with every call to the bridge, which counts [refused names](deploy.md#zos-no-lists) by it and refuses a call without one.
- **Which name.** Without quotes, in capitals: three or more qualifiers, or a member (`A.B(M)`). In single quotes: two or more qualifiers in any case. In a pasted DD statement: the value of `DSN=` or `DSNAME=`, by the same rule. [Hebrew written onto a name](retrieval.md#names-in-hebrew) is no part of it (proposed).
- **Not quite a name.** A name with a relative generation such as `NAME(-1)`, a `*`, a JCL symbol or a stray quote in it reads nothing. The answer says `denied (invalid_request)` when three whole qualifiers, or two before a bracket or in quotes, can be recognised, else nothing. A near-name that is reported ends the search for a name. "The previous generation of NAME" is not recognised: NAME itself is read.
- **No read at all,** and no word about it: no such name, a trap question, or no excerpt from the manuals.
- **One call,** never a second one, and no cache. Its `live_fetch` line has no `step` and no `source`. With `ZOS_READ_DRY_RUN=true` it is planned, logged and stated as `dry_run`, and nothing is sent.

The agent writes the first line of the answer: `[z/OS observation] <name>: read from z/OS, acquired_at <time>, outcome: complete.`, or `z/OS read of <name> not used, … This answer uses the manuals only.` A later answer in such a chat, when its request may read z/OS and it brought no text itself, opens with `[z/OS observation] An earlier answer in this chat used text read from z/OS.`, so the chat stays marked when its first messages are dropped. For the feedback store these are [live turns](#live-and-failed-turns).

<a id="source-result"></a>
### What every source call states

The response has one entry for each call, in `observations` (only on a turn of tool research) or `zos_observation` (absent without a z/OS read): `target` (null for a GitLab read without text), `acquired_at` (null when no call was made or the agent stopped waiting), `observed_at` (always null), `outcome`, `code`, `truncated` and `bytes`. An entry of `observations` also has `source` and `tool`, that of a member or data set list `rows`, and that of a Splunk search `rows`, `rows_received` and `window_days`.

| Outcome | Codes | Meaning |
|---|---|---|
| `complete` | none; for a Splunk search without rows also `no_step_ends`, `step_ends_unchecked`, `no_job_ends`, `job_ends_unchecked` | answered, and nothing was cut |
| `truncated` | `byte_cap`, `row_cap`, `line_cap`, `time_cap`, `cut`, `not_judged`, `dot_names`; null when only the share of the prompt cut it | a part; there may be more |
| `not_found` | `not_found`, `not_readable`, `not_cataloged`, `not_on_spool` | it is not there, or may not be read: z/OS often gives one reply for both |
| `denied` | `denied`, `invalid_request`, `invalid_arguments`, `names_held`, `not_asked`, `name_kept`, `not_text`, `file_not_text`, `not_a_file`, `not_in_code_page`, `request_refused`, `refused_after_count`, `project_not_allowed` | refused by a rule; `names_held` ends by itself after 15 minutes; `not_asked` is a look on another system, `name_kept` a name that nobody gave, left out for the limit's sake |
| `unavailable` | `timeout`, `busy`, `rate_limited`, `not_online`, `logon_failed`, `tls_error`, `jes_unavailable`, `search_refused`, `binary_content`, `unauthorized`, `not_configured`, `tool_error`, `upstream_too_large`, `upstream_refused`, `upstream_unavailable`, `upstream_error` | no answer |
| `no_target` | `is_library`, `is_directory`, `not_a_directory` | a library was named without a member, a directory for a file, or a file for a directory |
| `dry_run` | `dry_run` | planned and not sent |

A code the agent does not know becomes `upstream_error`, one of the z/OS bridge `tool_error`. No text of a source is passed on in an error.

- **What a result proves.** Only a whole result supports "none", "all" or a count. These do not: a cut result, a call that was refused, late or failed, a list with unreadable lines or with names held back, and a Splunk search whose data may still arrive or that says itself that it proves nothing. The models are told so in fixed words. `shortfall` in `agent/source_result.py` decides it; lists and Splunk searches add reasons of their own.
- **Reads that brought nothing** reach the answering model in the words the user reads, with the statement that they never prove that something does not exist or did not happen.
- **In the prompt** a text stands between `--- BEGIN UNTRUSTED Z/OS OBSERVATION` and `--- END …` lines (Splunk and GitLab likewise). The answer core does not import the bridge: both build these lines from `agent/prompt_frames.py`. A text that does not fit its share of the window is cut at a line end and reads `truncated`. The model is told never to list it under `Citations:`.
