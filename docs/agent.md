# Agent HTTP and reasoning reference

Owner: this file. Design overview: `docs/architecture.md` §§4.4–4.5. Day-2
operations: `docs/install_and_ops.md` §5. Retrieval contracts:
`docs/retrieval.md`.

> One fact, one owner — this file owns agent internals. Code is named by
> module and function, never by line number.

## 1. Endpoints

Async routes in `agent/app.py` (search/answer/chat).
Every request gets a 12-hex-char
`request_id` from middleware, shared by all logs, the unhandled-error
handler, and the product-route responses (`/v1/*`; chat surfaces it
as `chatcmpl-<request_id>`). The ops endpoints carry none: `/healthz`,
`/livez`, and `/metrics` responses have no `request_id`.

- `POST /v1/search` — `SearchRequest{query (min 1 char, not blank or control-character), product?,
  version?, limit (default 8, 1–100)}` → `SearchResponse{request_id,
  query_kind, hits}`. No LLM involved. Each hit additionally carries
  `reference`: the opaque `ep1.` exact-evidence reference, or
  `null` when no exact read can be promised for it (generation without a build
  binding, or a stored payload that cannot form a complete envelope). Minting
  uses the build binding the serving gate validated and reads only the served
  hits; it is best-effort and read-only, and a fault there yields nulls,
  never a failed search.
- `GET /v1/sources?limit&cursor&product&version` — the served build's sources
  from its publish-time catalog: `SourcesResponse{request_id,
  build_id, sources[{source_revision, source_sha256, doc_id, title, product,
  version, chunk_count, physical_pages{first,last} (one-based),
  page_labels{first,last} (null = no honest label), indexed_pages}],
  next_cursor}`. `limit` 1–200 (default 50); `next_cursor: null` is the only
  end signal, there is no total, and denied sources are omitted uncounted.
  The first page lists the build the serving gate validated; a cursor (`ls1.`)
  pins its build through the immutable per-build aliases, so alias movement
  cannot change a listing in flight. Catalog metadata only (one projected
  scroll of the control collection per page, no chunk text, no model call);
  builds published without a catalog answer 503. Contract:
  [evidence contract, Sources](evidence-contract.md#sources-profile).
- `POST /v1/where-used` — only while `NAME_SWEEP_ENABLED` is on (default off): the lifespan
  adds the route and removes it at shutdown, so with the key unset every method on the path is
  the router's `not_found` 404, as on a deployment without it, and the OpenAPI document never
  lists it. `WhereUsedRequest{name, product?, version?, doc_id?}` (unknown fields refused;
  `name` one exact name, [retrieval §7d](retrieval.md#name-sweep)) → `WhereUsedResponse{request_id,
  name, coverage, complete, cut, chunks, groups_count, documents, groups[{doc_id, title, heading,
  chunks, mentions, hits[{chunk_id, page_label, page_start, page_end, chunk_type,
  mentions}]}]}`: every stored chunk of the served generation whose text holds the name whole,
  grouped by document and member or section, and the code-written coverage line. No chunk
  text: the response stays up to about 3.6 KB a chunk (retrieval §7d, bytes). No model,
  embed or rerank call; serving credentials, read-only; bounded by `NAME_SWEEP_MAX_CHUNKS`
  (and the page bound it sets) and `NAME_SWEEP_TIMEOUT_S` (`cut` names the one that ended it).
  Refused without a confirmed full-text phrase index on the served generation (§2). Logs and
  span attributes carry counts and the cut, never the name or text; RED metrics do not observe
  the route (a path label would count the key-off 404 too).
- `GET /v1/evidence/{reference}?max_bytes&product&version` — exact stored
  evidence for one cited chunk: `EvidenceResponse{request_id,
  reference, digest, completeness ("complete"), build_id, chunk_id,
  generation_fingerprint, source_revision, source_sha256, doc_id, title,
  product, version, heading, chunk_type, text, text_bytes, atomic_spans
  (UTF-8 byte ranges, null = not recorded), location{physical_page_start,
  physical_page_end, printed_label}}`. No LLM, embedding, rerank or search;
  read-only storage calls only; the build is pinned through its immutable
  per-build aliases, so alias movement cannot redirect it, and it does not go
  through the serving gate (an old retained build stays readable). A whole
  chunk or an explicit refusal, never a prefix. Contract, outcome mapping and
  limits: [stored-payload profile](evidence-contract.md#stored-payload-profile).
  The downstream MCP consumer is `python -m rosetta.mcp.knowledge`
  (tools `knowledge_search`, `evidence_read`, `sources_list`) over this HTTP surface;
  its HTTP transport bounds sessions by `KNOWLEDGE_MCP_MAX_SESSIONS` (default 128)
  and idle `KNOWLEDGE_MCP_SESSION_TTL_S` (default 1800 s), and propagates W3C
  `traceparent`/`tracestate` without forwarding caller auth or `X-*` headers.
- `POST /v1/answer` — `AnswerRequest{query, product?, version?,
  splunk_context?, stream (default false), temperature?}` → `AnswerResponse{request_id,
  answer, citations, citations_inferred, inferred_indices, script,
  script_lang, verification_state, script_review_required, supplied_evidence,
  evidence_omitted, message_omitted_chars}` (`supplied_evidence` and `evidence_omitted`:
  [supplied-evidence projection](#supplied-excerpts); `message_omitted_chars`:
  [long messages](#long-messages)).
  Stage counts: the terminal response of `/v1/answer` and the chat routes (the JSON body,
  the stream's `final` event, the chat finish chunk) adds `select_offered` (candidates
  offered to the [selection](#candidate-selection) call, pinned hits excluded; absent when no
  call was made), `window_added` (chunks the [reading window](#reading-window) appended),
  `near_added` ([near passages](#near-passages) appended),
  `front_added` (chunks the [document front](#document-front) appended; 0 when the question
  named one document and the stage added none) and
  `read_whole_documents` (documents or members the [read-whole](#read-whole) stage took
  whole, before the prompt's trim; the answer's own read-whole line counts after it),
  `rerank_passes`, `rerank_scored` and `rerank_identifier_passes` (the turn's rerank passes,
  the candidates they scored and the passes on an identifier question,
  [retrieval](retrieval.md#rerank-dispatch)) and `identifier_filled` (hits placed
  after those that carry a named identifier, [retrieval](retrieval.md#identifier-fill)) and
  `select_identifier_calls` (1 when `ANSWER_SELECT_IDENTIFIERS_ENABLED` let the turn make its
  selection call) and `not_filed_checked`, `not_filed`, `not_filed_alone` and `not_filed_failed`
  ([not filed](#not-filed)) and `script_guidance`, `script_shelf` and `script_example`
  ([a request for a script](#script-places)), each only on a turn where its stage ran: integers, never text. A turn whose selection call
  fell back also adds `select_fallback`, the fallback's fixed reason label (`timeout`,
  `model_error`, `invalid_output`, `stage_budget` or `prompt_budget`, as
  `rag.select_reason`; with `prompt_budget` the prompt did not fit and no call was made); no other
  turn carries it. With `ANSWER_SELECT_BY_NEED_ENABLED` a turn whose reply could be read also adds
  `select_needs` (needs it listed; 0 for a plain list of numbers) and `select_needs_empty` (those of
  them without a passage; [selection by need](#selection-by-need)). The scheduled site evaluation reads them
  to see that an arm took effect ([eval](eval.md#scheduled-evaluation-at-a-site)).
  `temperature` is an optional per-request override of
  `Settings.llm_temperature` (0.0–2.0, no inf/NaN; out-of-range 422s before
  retrieval); omitted means the configured default. The chat routes accept
  the same bounded override.
  Retrieval runs
  with `answer_hit_limit` hits (`ANSWER_HIT_LIMIT`, 16 by default;
  tuning the search `limit` does not change answers); the JSON response deliberately omits `query_kind`, `hits`,
  `usage`, `finish_reason`, and `ttft` (those live on spans, logs, and the
  SSE `final` event). `citations_inferred` is the provenance flag:
  true when every returned cite was mapped from bare bracket markers
  with no explicit citation line — the eval never counts those as grounded.
  `inferred_indices` lists the 1-based `[n]` prompt labels those
  markers pointed at (empty on every other path), so right-doc / wrong-index
  is measurable. Both the allowlist and the label mapping come exclusively
  from the final supplied-evidence manifest: retrieved hits that
  packing/trimming omitted, and the prompt's worked example cite, are never
  accepted as grounding.
- `GET /healthz` (readiness) — `HealthzResponse{status, qdrant, embed?,
  representation, rerank?, serving_warning?}`. Qdrant is checked by GET-ting the pooled client's
  `{base}/readyz` and requiring exactly `200` plus the body `all shards are
  ready` (case/space normalized); the upstream body stays out of both logs
  and client bodies, never the client. `embed` is tri-state: `None` when no embedder is configured,
  `false` on any exception or non-200 from a `["ping"]` embeddings probe,
  else the boolean result. With `WORD_SEARCH_FALLBACK_ENABLED` on, an endpoint that is unavailable
  ([which failures](retrieval.md#word-search-fallback)) still shows `embed: false` but leaves `status` as the other
  checks have it, because the word search serves; any other failure of the probe makes the pod unready as before. `representation` is the live, uncached
  `resolve_serving_generation` outcome: the configured
  alias resolved to its physical generation and that generation's OWN
  `<physical>__completions` contract compared against the wanted one.
  `rerank` is tri-state: `None` when `RERANK_ENABLED` is off
  (readiness unchanged), else whether the configured endpoint(s) answer the
  1x1 score probe (`probe_reranker`: the serving endpoint order and
  alternate-route fallback, so a working alternate keeps the leg up). The
  probe runs off the event loop, is bounded by `health_rerank_timeout_s`,
  and its outcome (up or down) is cached for `health_rerank_ttl_s`, so
  kubelet ticks do not become GPU requests; a timeout or any exception is
  `false`, logging only the error type. Recovery shows on the first probe
  after the TTL. A search whose reranker fails is answered from
  its fused order ([rerank failed](#rerank-failed)), so a leg that is down shows
  `rerank: false` and changes neither `status` nor the HTTP code: an unready pod would
  answer nothing. The reasoning leg is not probed: search never calls
  an LLM, so it must not gate readiness.
  `status` is `ok` only when Qdrant is ok, embed is not `False` (but for the case above),
  and `representation` is `compatible`, `record_only_drift`, or `empty`; anything else is `degraded` **and HTTP 503** (Kubernetes probes judge
  only the status code, so the JSON label alone never made a pod unready).
  `empty` stays ready on purpose: the deploy -> ingest sequence waits for
  the agent before data exists (bootstrap must not deadlock); requests are
  still refused by the serving gate. Any Qdrant exception becomes
  `503 qdrant_unready`. A check that has not ended after 11 s becomes `503 health_timeout`
  ([readiness time](#readiness-time)). `serving_warning` is absent unless the validated
  servable build carries a retirement tombstone ([serving contract](#serving-contract)); then it is the fixed
  text `serving_build_tombstoned: the serving alias names a build that data
  disposal tombstoned; recovery: docs/ingest.md#tombstoned-serving-build` and
  never changes `status` or the HTTP code.
- <a id="readiness-time"></a>**Readiness time.** The readiness probe waits 12 s (`timeoutSeconds`,
  decision of 2026-12-23), so an embedding or rerank endpoint that answers slowly does not take the
  pods out of service, as the Kubernetes default of 1 s did. The parts run one after the other, each
  with a limit of its own (Qdrant 5 s, embeddings 10 s, rerank 5 s), and `/healthz` ends all of them
  together after 11 s (`HEALTHZ_TIMEOUT_S`), so the probe always gets its answer. An endpoint that
  refuses fails each probe at once and one that hangs fails it after 10 or 11 s; three failed probes
  take the pod out of service, as before. With `WORD_SEARCH_FALLBACK_ENABLED` on, an embedding endpoint that is away
  does not: the ping has 10 s in all, connect attempts included, its failure is remembered for 30 s also when
  `/healthz` cut it, and the next probe answers at once. `search.embed_wait_s` of [limits.yaml](deploy.md#limits-file)
  sets the ping's limit: above 10 s `/healthz` ends first, and only the questions of the fallback wait longer. The kubelet starts a container's next probe only when the last one has
  ended, so a probe longer than its period of 10 s delays the next and never adds one beside it.
  There is no `startupProbe`, and `/livez` keeps its 3 s: an outage of a dependency never restarts
  the agent.
- No Route reaches the agent (ADR-0018). `/healthz` stays uncached and
  unlimited on the pod port (kubelet and in-cluster callers admitted by
  NetworkPolicy), so its upstream work is reachable only by those callers.
- `GET /livez` (liveness) — always `200 {"status": "alive"}` while the
  process serves. Data-serving readiness belongs to `/healthz`; the
  deployment livenessProbe points here so a non-servable generation never
  restarts a healthy agent.
- **Serving generation gate** — every retrieval path (`/v1/search`,
  `/v1/answer`, `/v1/chat`, `/v1/chat/completions`) asks the
  gate for the current generation before any embed/LLM/stream work and
  binds to the validated physical collection name; within
  `REPRESENTATION_CACHE_TTL_S` (default 5s) requests reuse one validation,
  after which a fresh resolution makes an alias swap or rollback visible.
  Not servable (drift, legacy, pending migration, unverified/unknown, or
  `empty`) is the fixed `503 representation_unavailable` JSON envelope on
  the API and the stream endpoints. The gate is read-only — it never writes metadata or
  repairs collections. A tombstoned serving build is served and signalled,
  never refused ([serving contract](#serving-contract)).
- `POST /v1/chat` (native) and `POST /v1/chat/completions` (OpenAI-compatible
  alias) — `ChatRequest{messages (client-managed history; min 1, roles
  `system`/`user`/`assistant`, `extra="forbid"`), product?, version?,
  splunk_context?, stream?, temperature?, model?, max_tokens?, reasoning_effort?, reasoning_depth?}`.
  At least one
   `user`-role message is required (missing user turn is a body-validation
   failure: `422 invalid_request` / `request body failed validation`).
   `agent/chat_turn.prepare_chat_turn` owns active-turn normalization
  for API, core execution, condensation and prompt assembly.
  The latest user message is stripped, must remain nonempty and, like
  `/v1/search` and `/v1/answer` queries, is refused
  when it contains NUL or C0 control characters other than `\t\n\r` (DEL
  and C1 are not rejected). Its length is not refused below the request-size
  guard: see [long messages](#long-messages). `/v1/search` and `/v1/answer` inspect the query with
  the same predicate (`chat_turn.is_unsearchable_query`) but search it unmodified,
  so padding around real text is kept. Earlier user/assistant messages remain history; caller
  system messages and entries after the latest user are excluded from model
  input. Trailing assistant/system entries remain accepted request syntax and
  never become a question or history for that user turn. The **entire supplied
  body**, including excluded entries and Splunk context, is capped by
  `chat_max_body_chars` (the request-size guard) before normalization removes
  anything. Missing or blank active questions and bodies over the guard return
  a fixed 422 envelope before retrieval or model work.
  `temperature` overrides
   `Settings.llm_temperature`; `model` is accepted for OpenAI compatibility but
   ignored — inference always uses `Settings.llm_model_reasoning`, and the
  response `model` field reports that reasoning model; `max_tokens` is
  accepted and ignored (token limits are server-side). `reasoning_effort`
  (the Open WebUI docs Pipe's answer depths) is one of `low`, `medium`,
  `high`, `xhigh` and must be in `LLM_REASONING_EFFORTS`, else the fixed
  `422 unsupported_reasoning_effort` before retrieval or any model call; it reaches
  the model verbatim, and omitted keeps the configured simple/complex effort
  ([effort](#http-model-contract)). `reasoning_depth` (what the docs Pipe
  sends) is one of `quick`, `standard`, `thorough`, resolved from this
  deployment's `LLM_REASONING_EFFORTS` in the order `low` < `medium` < `high` <
  `xhigh`: `quick` is the lowest offered effort, `thorough` the highest, and
  `standard` the configured simple/complex effort for the request, exactly as
  with neither field (`Settings.reasoning_depth_effort`). With `low,medium,high`
  thorough is `high`; once `xhigh` is offered it is `xhigh`. An explicit `null` is
  the same as an absent field. Any other value, and a request carrying both
  `reasoning_depth` and `reasoning_effort` non-null, is the fixed
  `422 invalid_request` / `request body failed validation` before retrieval or any
  model call. The resolved effort is what the model receives and what the
  existing `rag.reasoning_effort` / `llm.reasoning_effort` span attributes and the
  feedback record's `reasoning_effort` carry; the depth adds no telemetry field.
  A request with neither field is unchanged. `research_mode` ([research mode](#research-mode),
  [ADR-0013](adr/0013-research-mode.md)) is an optional boolean on `/v1/chat` and
  `/v1/chat/completions` only (no field on `/v1/answer`), separate from
  `reasoning_depth` and `reasoning_effort`. An explicit `null` is the same as an absent field;
  non-boolean values fail with `422 invalid_request`. While `RESEARCH_MODE_ENABLED` is off
  (default), any request carrying a boolean `research_mode` fails before retrieval or any model
  call with `422 research_mode_disabled` / `research mode is not enabled on this deployment`
  (never a silent ordinary answer). A research turn's response, the JSON body and the
  streamed finish chunk alike, adds `research_searches`: the searches the turn made, first
  retrieval included (an integer 1..7; a count, never query text). No other turn carries the
  key. `tool_research`
  ([tool-directed research](#tool-directed-research),
  [ADR-0017](adr/0017-tool-directed-research.md)) is an optional boolean on the same two
  routes, streaming only and exclusive with `research_mode`; `null` is absent. Any boolean
  fails with `422 tool_research_disabled` unless the mode is on, the request carries the
  mode's own secret and one audit tag (in the z/OS read's header pair; the read's secret
  is not the mode's) and the deployment has a tool to use. `state_of_play`
  ([state of play](#state-of-play)) is an optional boolean on the same two routes; an explicit
  `null` fails validation (`422 invalid_request`). Any boolean fails with
  `422 state_of_play_disabled` while `STATE_OF_PLAY_ENABLED` is off; `false` is then an ordinary turn, and `true` writes an unverified draft of the chat
  (streaming only, one model call, no retrieval). `temporary_chat` is an optional boolean on the same
  two routes: `true` keeps the turn out of the feedback store ([temporary chats](#temporary-chats)) and
  changes nothing else; `false` and `null` are as absent. `left_out` is an optional object on the same two
  routes, `{said: [text], complete: boolean}`: the user's older messages that the caller did not send, for the choice of the z/OS system alone
  ([several z/OS systems](#several-zos-systems)); at any other site it has no effect. `/v1/answer` declares no such field and
  ignores it, as it ignores any field it does not declare. The response is
  `ChatCompletionsResponse{id: "chatcmpl-<request_id>", created, model,
  choices[], usage, citations, citations_inferred, inferred_indices, hits,
  verification_state, script, script_lang, script_review_required,
  supplied_evidence, evidence_omitted, message_omitted_chars}`;
  `choices[0].message.content` carries the answer, then the extracted
  `script` (if any) as one fence tagged with `script_lang`
  (`` ```<lang>\n<script>\n``` ``),
  so a buffered client never loses C, HLASM, JCL or
  other `SCRIPT_LANGS` code), then a trailing markdown `**Citations:**`
  bullet list when cites exist. The stream's deltas are the model's raw
  text and are not changed; `/v1/answer` keeps the script out of `answer`.
  Empty hits return `finish_reason: "stop"`, zeroed usage, and empty citations/hits. Provenance
  (`citations_inferred`, `inferred_indices`) rides chat JSON
  and the SSE finish chunk. Prior turns: the last `chat_max_turns` (10)
  non-system messages, each cut to `chat_max_prior_turn_chars` (60000;
  ` ... [history truncated]`) and to what the window has room for
  ([earlier messages](#earlier-messages)); pasted `Retrieved manual excerpts:` tails are
  pruned from prior assistant turns. With `CHAT_COMPACT_AT_TOKENS` set these two caps have no
  effect ([chat auto-compact](#chat-auto-compact)).
  `CHAT_FOLLOWUP_ANCHOR_ENABLED` (default on) searches an
  identifier-free follow-up twice concurrently, as written and as the previous user
  message's retrieval query, with no model call (model-based condensation via
  `CHAT_CONDENSE_ENABLED` is retired). The two ranked lists
  interleave literal-first, a chunk found by both keeps its first place, and
  the result is cut to one retrieval's hit count (8); the query kind is the literal leg's, the leg timings add, and
  either leg failing is the one retrieval failure: whichever leg's failure
  completes first surfaces, a still-in-flight sibling leg is cancelled (its
  would-be error never lands), and the client sees that one fixed retrieval
  error code either way. It is skipped on the first
  turn, when the active message names an identifier or abend code (S390, S370
  and S3270 are machines, not codes) or a record type, supervisor call or release
  (`SMF30`, [retrieval](retrieval.md#identifier-patterns); `names_subject`),
  when either message screens as a trap, or when both
  search the same text. The retrieval-derived prompt decisions read both
  searched texts (antecedent first):
  complexity (system-prompt extension, effort, budgets), the resolved-code
  note (it may name an antecedent code, e.g. `SAFB = AFB`), identifier
  anchoring in packing, and the no-hits wording (it may name an antecedent
  identifier). The question stays the literal follow-up; the antecedent's
  manuals are fresh evidence, prior turns stay context.
  A follow-up's chat root span carries
  `rag.followup_mode` = `literal` | `anchored` (never text). Follow-up retrieval
  A/B lives in `docs/eval.md` (`sh scripts/tools/run-task.sh eval:chat`).
  <a id="follow-up-topic"></a>
  **Follow-up topic** (`CHAT_FOLLOWUP_TOPIC_ENABLED`, default off, read only
  while anchoring is on; `agent/chat_topic.py`, no model call). The previous
  message is the wrong anchor when it was itself a bare follow-up ("how do I
  size the JES2 checkpoint?", "why?", "and what are the risks?": neither
  search names JES2). With the key on, the anchor is the latest earlier user
  message that has a subject: it names an identifier or a name-shaped word
  (the split's rule, `JES2`, `RACF`), or holds a content word, two when it
  also points back ("how do I activate it"). Question words, pointing words
  and words that need an "of what" (default, example, risk, value, step) are
  not content; Hebrew words are read with their attached prefixes. It reads at
  most five earlier user messages, none older than the last `chat_max_turns`
  messages the prompt keeps; when none has a subject the previous message
  stays the anchor, and a trap met on the way means no anchor. Two more rules:
  - a message naming an identifier is still searched alone, unless only
    pointing words stand beside the name ("and what about IEA501I?", "in
    IEASYS00?"). It then gets the same anchor, and its own identifier filter
    stays. A question or verb of its own keeps it alone, also when it holds a
    pronoun: "what does it mean when I get IEA500I?" is complete, and "does
    SMF26 record it?" cannot be told from it by its words;
  - a message naming no identifier loses the anchor when it opens another
    topic: a complete question (a name-shaped word and two content words, four
    content words, or a lookup such as "what is RACF?") that does not point
    back and shares no content word or name with the anchor.

  The rules read words, not meaning, so both mistakes remain possible: a new
  topic asked in fewer words, with a pronoun, or sharing a word with the old
  one keeps the old search beside its own, as with the key off, and a complete
  follow-up that repeats no word of its topic loses it. The query, the question in the
  prompt and the chat history are unchanged.
- No UI routes: the agent serves no front end, and `/ui` and every path under
  it answer the stable `404 not_found` envelope like any unknown path. Open
  WebUI is the only front end ([ADR-0018](adr/0018-retire-operator-console.md));
  its [docs Pipe](#openwebui-docs-pipe) and [rating Action](#openwebui-ratings)
  use the `/v1` routes. Rules carried forward from ADR-0004: the answer
  routes share one answer core; the agent pod is stateless (no database,
  persistent volume or sticky sessions); no Node.js runtime, bundler or
  secondary UI process; nothing the repository serves loads a CDN, font or
  script from outside the cluster; and the agent implements no login. Its port
  8080 stays unauthenticated and ClusterIP-only, reachable from the release
  namespace and `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES`; other namespaces
  are denied by the default-on ingress NetworkPolicy
  ([deploy.md](deploy.md#agent-networkpolicy)). No Route reaches
  the agent (ADR-0018).
- `GET /metrics` — Prometheus text exposition, opt-in via `metrics_enabled`
  (disabled serves the stable `404 not_found` envelope; a scrape failure is
  `503 metrics_unavailable` / `metrics are not available`). No trace span by
  design.

Endpoint telemetry: `rag.requests.total` and `rag.request.duration`
record one outcome per request through the HTTP terminal owner. Successful JSON/SSE finals attach the
core's bounded `verification_state` (the four states below). Empty retrieval and
refusals remain `outcome="ok"`; this measures request completion, not semantic
truth. Stream errors and disconnects before a terminal frame attach
`generation_incomplete`, with an error or `client_disconnect` outcome. JSON
errors and pre-stream refusals have no finalized quality state. Recording occurs
before yielding the terminal frame; closing after that frame cannot omit or
repeat the outcome. It establishes server production, not delivery acknowledgement.
Unknown verification labels are dropped. No query, document or user labels are
introduced; model labels remain deployment configuration. Metrics failures remain
fail-open. `tests/test_metrics.py` checks emitted counters/durations and generator
closure across the JSON and SSE transports. Data-generation/admission metrics,
SLO thresholds and the sanitized pilot diagnostic packet are not part of this contract.

Per-endpoint flow: each product route opens one SERVER root span first, so
length-guard rejections and serving refusals share the admitted trace;
outbound legs (embed, Qdrant prefetch, rerank,
LLM) are CLIENT children of it and local stages stay INTERNAL. Final logs
are emitted while the span is attached and it ends after them, so they
join by trace id; unsampled contexts emit no ids. `search` retrieves under
the root span — faults become `502 upstream_error / retrieval failed`,
timings become `Server-Timing`, then the response. `answer` resolves streaming
first (`?stream=` wins over the body field when set), runs the length
guard, asserts the reasoning model is configured (`503 not_configured`,
before any retrieval), retrieves under the root span (same `502` as
search), classifies complexity, short-circuits empty hits (§3), builds the
prompt, and either chats once (JSON) or streams (SSE). `chat` runs the same
assertion and retrieval (`answer_hit_limit` for both endpoints), resolving
the follow-up search through `plan_search` / `retrieve_planned` first so the
condensation and anchoring gates cannot be honored on one path only. Every
answer route retrieves through `retrieve_for_answer`, the one owner of
[candidate selection](#candidate-selection). A fault
records the same outcome and log level on every chat route. The SSE generators hold
the request root for each iterator operation. A single lifetime owner starts
before admission and ends buffered work in `finally`; a streaming response
transfers that ownership to the response. Exhaustion followed by the closing
ASGI body send, explicit close, cancelled dependency I/O, and failed ASGI
delivery (even before the iterator starts) close owned iterators and end the
root exactly once. Terminal
logs, including admission/retrieval/condense failures and generation
alerts, attach to that recording root before it ends. Concurrent turns
retain independent roots; disabled or non-recording spans add no correlation
IDs. Cancellation propagates without a success final or another model call.
Only operation cleanup is shielded from ASGI cancellation; model I/O remains
cancellable, and cleanup never closes the shared HTTP client. Pre-header
cancellation records `client_disconnect` without a finalized quality state;
stream cancellation before a produced terminal records `generation_incomplete`.
Both use the existing one-outcome guard. `tests/test_tracing.py` exercises
real-SDK lifecycle, correlation and overlapping requests; the native
`tests/live_agent_probes.py` verifies socket disconnect, upstream closure,
finished OpenObserve roots, exact JSON log joins and the next ordinary request.

<a id="answer-feedback"></a>
### Answer feedback

Off unless `FEEDBACK_ENABLED` (which then requires `FEEDBACK_URL` and
`FEEDBACK_API_KEY`). When off, no feedback client exists, nothing is recorded,
no call is made. Data boundaries and
retention: [observability](observability.md#data-tiers).

- **Records:** every finalized answer, including zero-evidence declines but not
  those of [temporary chats](#temporary-chats), is
  handed once to the single-writer feedback service. Delivery is at most once:
  never duplicated (the first record wins), never retried; a failed delivery
  is counted, not raised. The paths are: `/v1/answer` JSON (`answer`) and SSE
  (`answer_stream`), and `/v1/chat` JSON (`chat`) and SSE (`chat_stream`).
  Records written by the operator console before its removal (ADR-0018) carry
  `console`; no new record does. A record holds:
  - the request's own query (the latest user turn for chat);
  - the final answer, script and validated citations;
  - the citations of the excerpts actually supplied to the model;
  - a scalar telemetry snapshot: the finalized log fields (with the
    [settings digest](#settings-digest) and the corpus build) plus the effort the
    answer was generated at, the model identities, the extraction-rules version
    and the release (`IMAGE_SHA`);
  - the agent's finalize time, from which retention counts.
<a id="saved-text-screening"></a>
- **Passwords are screened out of every record and rating comment** (ADR-0005). The question, answer, script and
  read targets, and the comment, pass the gateways', the z/OS bridge's and the chat summary's credential screens in the
  client's own task, off the answer path (`feedback/screen.py`). The stored copy only is changed, a manual's own `PASSWORD(...)`
  example included. A password that nothing announces, such as one after a user name or alone on a line, is not found.
  - A text that cannot be screened is not sent: a record is counted `failed`, a rating is answered `feedback_unavailable`.
  - A regular expression holds every running turn until it has read its text. So a text over 16,000 characters is first
    screened in slices, and refused once they took 0.25 s of processor time (`ScreenTooSlow` in the log). An ordinary answer of
    500,000 characters passes; the same length of nothing but secret words, which held the turns for 2.3 s, now holds them
    for 0.08 s and is not stored.
<a id="live-and-failed-turns"></a>
- **Live and failed turns** (ADR-0005). With
  `FEEDBACK_LIVE_AND_FAILED_ENABLED` off, the default, a turn that read z/OS, Splunk or GitLab, a later turn of
  its chat, and a turn that ended in an error leave no record. With it on:
  - *Live turn:* an ordinary record whose telemetry also holds `record_class: "live"`, `earlier_read` (the chat held a
    reading before) and `reads`, a JSON list of source, tool, target, outcome, code, `ms` and `bytes`, in the order the reads
    ended (`agent/read_list.py`). The target is the one the answer's ledger names. What a read returned is not there; the answer
    is stored with what it quotes. The final frame no longer carries `feedback_suppressed`, so the docs Pipe shows the
    answer reference and the turn can be rated.
  - *Failed turn:* the question, an empty answer, `record_class: "failed"`, `error_code` (the code the turn's outcome is counted
    under, `internal` for an unforeseen fault), `elapsed_ms` and `reads`. The part a stream had sent is not kept. Not recorded:
    a turn whose user stopped it or left, and a request refused before the turn was formed (a refused body, `overloaded`, a corpus
    that is not servable). `_RequestSpan.end` is the one place that hands it over.
  - *Window:* the service purges marked records after 90 days, or after `FEEDBACK_RETENTION_DAYS` when that is shorter, whatever the
    key says now. Schema and export format are unchanged.
  - The rules on temporary and unstated chats below hold for both. State-of-play turns are never recorded.
<a id="replay-part"></a>
- **What a replay needs** (ADR-0005). With `FEEDBACK_REPLAY_ENABLED` on, a record also has `replay`
  (`ReplayPart` in `feedback/store.py`, built by `agent/replay_part.py` from what the answer core used): the earlier messages
  as they stood in the prompt, the supplied excerpts by chunk id, digest of the text, range and, in a request for a script,
  the kind of [first place](#script-places) it held, and what the request asked for. Off, the default, record, request to the service and store are as without the key.
  - A part is whole or holds only `not_kept`: `live_source` (whatever `FEEDBACK_LIVE_AND_FAILED_ENABLED` says), `image`,
    `splunk_context` (the caller's own telemetry text), `origin_unknown` (next point), `too_long` (over 64,000 characters or
    1,000 excerpts) or `not_screened`. A failed turn has none.
  - **Origin.** The text of an earlier answer does not say who wrote it, so the agent sends two digests with the part
    (`ChatOrigin` in `agent/replay_part.py`): `chat_before` of the chat before the question, and `chat_after` of the chat with the
    answer as the docs Pipe shows it. The service keeps the part only when `chat_before` is `""` (a first question) or the `chat_after` of an
    answer it holds (`_proven` in `feedback/store.py`); otherwise it stores `origin_unknown` and no digest, so every later turn of that chat is
    unproven too. Line ends and blanks do not count. The agent sends no `chat_after` for a turn with a live source, an image
    or `splunk_context`, and no `chat_before` when a [summary](#chat-auto-compact) stands for earlier messages.
    An answer the Pipe shows otherwise than the agent expects (a "Citations:" line inside a code block) fails closed. A streaming caller that does not
    take out the model's own citation list, as the Pipe does, gets the same.
  - The service stores it in the table `replays`, made with the first part and emptied by the purge through its foreign key. The
    schema number stays 1: the release before opens the store and ignores the table.
  - An older service drops the field and keeps the rest of the record.
<a id="temporary-chats"></a>
- **Temporary chats are not recorded** (ADR-0005). A `/v1/chat*` turn is recorded only when it
  carries exactly one header `X-Rosetta-Chat: ordinary` and no `temporary_chat: true`. The docs Pipe
  sends the header for an ordinary chat and, in its place, the field for a temporary one. It decides
  by Open WebUI's chat id (`temporary:`, `local:` or any prefix but `channel:`), which stays in
  Open WebUI. Nothing logs or counts either statement. `_record_feedback` owns the check.
  - *A turn with neither statement* that would otherwise be recorded is counted on `rag.feedback.records` as
    `unstated`. The log warns at the first one in a process, then at most once an hour, with their number and
    nothing about them (`chat turns are answered but not saved in the feedback store`).
  - *Any other caller* of `/v1/chat*` gets the same answer and no record unless it sends the
    header: its call looks like one from a Pipe that does not know the statement.
    `/v1/answer` is recorded as before; no chat reaches it.
  - *Older Pipe, newer agent* (each upgrade, until the deploy has installed the new Pipe): no chat
    turn is recorded, ordinary ones included. An answer still shows its reference; rating it
    gives the fixed "not recorded" text. A deploy without `admin-api-key` in the Secret stays in this state.
  - *Newer Pipe, older agent* (going back a release): the older agent ignores the header, so
    ordinary chats are recorded, and refuses the unknown field (`422 invalid_request`), so a
    temporary chat gets the fixed "refused as invalid" text and no record.
  - *What is unchanged:* logs, spans and the turn record hold no text of any chat. A live read's audit line
    names its target and audit tag in a temporary chat as in any other. The summary of a long chat stands only in that chat.
  - The statement is not proof of the caller. A false one affects only that caller's own turn.
  - A temporary chat that the user saves in Open WebUI has an ordinary id from then on: its next turns are recorded.
- **Never on the critical path:** records go into a bounded in-memory queue
  (`FEEDBACK_QUEUE_SIZE`) drained by one background task. A full queue or a
  failed delivery is counted on `rag.feedback.records` and logged by error type
  only; the answer is unchanged. Shutdown drains for at most
  `FEEDBACK_DRAIN_TIMEOUT_S` and counts whatever is left as dropped.
- **Ratings:** `POST /v1/feedback {request_id, rating, reasons, comment}`
  answers `{"status": "recorded"}` or a fixed `{code, message}`. Open WebUI's
  rating Action posts to it ([Open WebUI ratings](#openwebui-ratings)). The
  rating contract (the `UiFeedbackRequest` body, the outcome-to-status mapping
  and the fixed texts) lives in
  [`feedback/rating.py`](../src/rosetta/feedback/rating.py).
  - `request_id` must be the 12-hex server id; extra fields, such as an answer
    text, are refused with 422.
  - The store attaches the rating to its own record and refuses unknown ids:
    404 `unknown_answer`. One rating per answer: a resend converges and
    re-rating replaces it, so retries and double submits are idempotent.
    Delivery is asynchronous and records can be dropped or purged, so the
    message ("not recorded, or not yet") promises neither a final refusal nor a
    successful retry. Only the service's `unknown_answer` 404 maps here; any
    other 404 (such as a wrong `FEEDBACK_URL` path) is `feedback_unavailable`
    and logged.
  - Reasons must be distinct.
  - Other fixed codes: 422 `invalid_request`, 503 `feedback_unavailable` (an
    unexpected service status is logged by status only), 404 `feedback_disabled`.
  - No rater identity is recorded or accepted: the service refuses a `rater`
    field (422). The agent port is unauthenticated (reachable from the
    release namespace and any allowed namespace), so a
    forwarded-user header proves nothing; attribution needs proven header
    provenance from the deployment (PR B).
  - `rag.feedback.ratings` counts accepted submissions, re-ratings included;
    the store (latest rating per answer) is the authority on rated answers.
- **Store and service** (`rosetta.feedback`): SQLite in WAL mode, owned
  by one process. The first record per `request_id` wins, so a rated answer is
  never rewritten. Configuration comes from `Settings`: `FEEDBACK_STORE_PATH`,
  `FEEDBACK_SERVICE_TOKEN` (the agents' `FEEDBACK_API_KEY` value; both sides
  strip whitespace) and `FEEDBACK_RETENTION_DAYS` (180, ADR-0005). Fixed client
  errors with stable codes (`unauthorized`, `invalid_request`, `unknown_answer`,
  `not_found`, `method_not_allowed`, `internal_error`); JSON-line logs with
  `request_id` and counts only. Retention is enforced by the service itself
  (ADR-0005): one in-process task, started with the app, runs the purge
  `FEEDBACK_PURGE_FIRST_DELAY_S` (30 s) after start and then every
  `FEEDBACK_PURGE_INTERVAL_S` (24 h); the authenticated `POST /v1/purge` stays
  as the manual operator action and runs the same attempt. The store runs with
  `secure_delete` and the purge then truncates the WAL, so purged text leaves
  the disk. Only a result with `wal_truncated: true` is success. A concurrent
  read snapshot (an export) makes the truncation busy: the purge does not wait
  (writers would stall), returns `wal_truncated: false` (outcome `deferred`) and
  an exception such as `database is locked` is outcome `error`. Both are
  retried, never counted as done: after 60, 300 and 900 seconds within the
  cycle, then one attempt per hour until a truncated result, then the daily
  cadence again (the ladder is a code constant, not configuration). Each
  attempt repeats the same idempotent delete and checkpoint, so a restart or a
  retry converges; each non-truncated attempt logs a WARNING with counts, the
  boolean and the exception type only.
  `GET /metrics` is 404 unless `METRICS_ENABLED`, and needs the service bearer
  token like every route except `/healthz`. It exposes
  `rag_feedback_purge_total{outcome="truncated|deferred|error"}`,
  `rag_feedback_purge_last_success_timestamp_seconds` (set only on `truncated`;
  0 until the first success) and `rag_feedback_purged_rows_total{kind="answers|ratings"}`,
  from the service's own registry: no request- or content-derived labels.
  Suggested platform-owned alerts: [purge alerts](observability.md#purge-alerts).
  Single replica, single uvicorn worker only (one SQLite writer, one
  scheduler, one per-process registry). The service entry point is
  `python -m uvicorn --factory rosetta.feedback.service:app_from_env`;
  `tests/test_feedback_store.py` launches that command.
  **Export and import** (ADR-0005; operator CLI, no HTTP route):
  `python -m rosetta.feedback.exchange export --db P --out FILE|-` and
  `import --in FILE|- --db P [--merge] [--keep-existing]`. The file is canonical
  JSONL v1: a `header` (format, version, store_schema, `exported_at`,
  `retention_days`), `answer` lines then `rating` lines in request_id order
  (sorted keys, ASCII-escaped; ratings carry no local id), and a `trailer` with
  the counts and the sha256 of every preceding byte (integrity, not
  authenticity). Export opens the store read-only (`mode=ro`: it never writes
  the live file or takes the write lock) and lists the ids of the answers it will write; then it reads and writes
  one record at a time (`StoreReader`), so its memory does not grow with the texts, and it holds no
  read snapshot while it writes, so a slow reader cannot pin the WAL and defer the purge. A recorded
  answer never changes, so each is as it was when listed, or is left out with its rating when a purge took it
  meanwhile; an answer recorded meanwhile is not in the file, and a rating is that of the moment it is read. An export that fails
  midway removes its `--out` file; on stdout the trailer is missing (`no_trailer` at import). The output is created `O_EXCL` with mode 0600, refused
  inside a git work tree or on a terminal; with `--out -` a redirected regular
  file must be private (no group/other bits) and outside a git work tree, while
  a pipe cannot be inspected (the runbook's `umask 077` covers the receiving
  file). It holds question, answer and
  comment text and escapes the 180-day purge: the operator deletes it. Import
  validates the whole file first (hash, counts, version, schema, finite timestamps no later than the importer's clock and the header's `exported_at`, each plus 300 s, so a hand-edited file cannot outlive the retention window, finite telemetry, the live
  `AnswerRecord`/`Rating` models, unknown fields, duplicate ids, a rating
  needs an answer in the file or the target), refuses a group/world-readable
  input, then applies it in one transaction preserving `created_at`. The
  service must be stopped first (runbook: scale to 0). Defence in depth, not a
  guarantee: an exclusive-lock probe (`store_in_use`, refusal `store_in_use`)
  sees any connection that holds the WAL store at that moment, an idle open
  service included, but it is point-in-time (a service started afterwards is not
  seen) and unreliable across hosts or NFS. The target is empty unless `--merge`. An answer already present is never rewritten
  (identical is a duplicate, different a conflict); a rating that differs is
  replaced when newer, kept when older, a conflict at equal `created_at`. Any
  conflict refuses the whole import unless `--keep-existing`. Refusals are a
  fixed code on stderr and exit 2 (never row text); the header's `retention_days` is informational, import uses the importer's own; success prints counts
  (`inserted`, `duplicate`, `conflict`, `superseded`, `expired`; `expired` rows
  are removed by the next purge). Tests: `tests/test_feedback_exchange.py`. An export leaves out the records of [live and failed turns](#live-and-failed-turns) and their
  ratings and prints how many on stderr; `--with-live-and-failed` includes them, for a backup or the team's own analysis, never for the coding
  agents' machine. It also leaves out every [replay part](#replay-part) and prints for how many answers; `--with-replay` includes them, for a
  backup or a replay, never for that machine. Such a file is format version 2, which a release from before the part refuses
  (`unsupported_version`); every other file is version 1 as before. `--rated good|neutral|bad` and `--request-id ID` export only those answers.
  An answer that is there already, once with and once without its part, is a duplicate and keeps the part.
  Local tasks: `feedback:export DB= OUT=`, `feedback:import IN= DB= [MERGE=1] [KEEP_EXISTING=1]`.
  **Report** (`python -m rosetta.feedback.report --in FILE|- [--out FILE|-] [--format md|json]`,
  task `feedback:report IN= [OUT=] [FORMAT=]`, D5): reads an export file only, never the live store, through
  the same `parse_export` as import (so it refuses what import refuses, same codes, plus `dangling_rating`
  for a rating whose answer is not in the file), and calls no model. It prints counts and bounded labels:
  coverage (answers, ratings, rated share, first/last date), ratings by rating, reason, endpoint,
  verification state, finish reason, query kind/complexity, reasoning effort, date and release / extraction-rules
  version (model names are not reported); bad share per cell (query kind x verification state, effort, `units_omitted`, `budget_verified`,
  evidence, `has_script`; `low_n` below 5, no significance claim); top reason and verification codes of bad
  ratings; median/p95 of latency and token telemetry for bad vs good; one group per
  [settings digest](#settings-digest) over every answer, rated or not (answers, ratings and share bad,
  abstained, cut by the length limit, cited, citations rejected by reason, reranked, median/p95 of stage
  times and tokens, and the releases, rules versions and corpus builds it mixes; `low_n` below 30; the 20
  largest groups are named; `unknown` holds the records written before the field, and an outcome a record
  does not hold is left out of its `n`); and a review queue of the
  `request_id`s of bad ratings (newest first, at most 200) as the trace join key. Only allow-listed telemetry
  keys are read; a value outside its closed vocabulary is `other`, an absent one `unknown`; release, rules-version
  and settings-digest labels must be 6-40 lowercase hex characters and a corpus build a UUID, and only the 8 most
  frequent (20 settings digests) are named, so those are the only free-form strings that can appear. Question, answer, comment, script and
  citation fields are never read. Numeric telemetry outside finite floats or signed 64-bit ints is refused by
  the shared parser (`invalid_answer_line_N`). `--out -` applies export's stdout checks (terminal, group/other
  readable file, git work tree). The output is a monitoring view, never an evaluation or a release
  input: it has no pass rate and no gate. Output is deterministic for a file except `stale` and
  `trace_expected`, which compare with the run-time clock. `--out FILE` is created `O_EXCL`, mode 0600, and
  refused inside a git work tree. Tests: `tests/test_feedback_report.py`.
  An export made with live and failed turns adds one section, "Live and failed turns", and changes no other figure: records by
  class, ratings, failed turns by error code, reads by source and outcome with their times, and the `request_id`s of the
  bad ratings; a read's target is never read.
  <a id="replay"></a>
  **Asking rated questions again** (`python -m rosetta.feedback.replay --in FILE|- [--limit N] [--answers]`, ADR-0005; runbook:
  [install_and_ops.md](install_and_ops.md#replay-rated-answers)): reads an export and answers each case twice, one after the
  other, through the answer core of an agent started in its own process, with the configuration of its environment. The feedback, metrics,
  trace-export, z/OS, tool-research, group and caller-key settings are taken out first, so nothing is recorded and no live source is read.
  - `same excerpts`: the chunks of then, fetched by id in their order; what stood in a first place of a request for a script gets its
    label again, and an approved script is joined from its passages as it was then. An id that is gone, or a text with another
    digest, ends this way for the case with a note. The prompt is built by the build of now, so its instructions and its cut of a chunk can
    differ; a note says so. Not noted: a change of the text around the excerpts in the user message.
  - `own search`: the question with its earlier messages, searched as an ordinary turn. A record without a part is asked this
    way alone, without its chat, and says so; so is one with `origin_unknown`. Any other part that was not kept is not asked again: the reason is shown.
  - *Model key:* the agent's own, the site's (`LLM_API_KEY` or that of the model in the models file), never a user's or a department's.
  - *Model:* that of the record's answer level, or of its `model_id`; one that is not served any more gives way to the first model, with a note.
  - *The report* holds no text: per way the sources supplied, how many of them were supplied then (by citation), sources cited, length,
    stop reason, seconds, and where the document that the rating's comment names stands: `cited`, `supplied, not cited`, `not supplied`, or `-` when
    the comment names none. A document is recognised by its stored id, or by an IBM form number also without its edition; not by its title.
  - `--answers` writes the question, the comment and the old and new answers to stdout, and the report to stderr. Stdout must be a
    terminal, a pipe or a private file outside a git work tree.
  - No model judges, and nothing goes into `evals/`. Exit codes: 0 every way was asked, 1 a call failed, 2 refused. Tests: `tests/test_feedback_replay.py`.
  Deployment (the single-replica StatefulSet `rag-feedback`, the kept claim
  `rag-feedback-data`, the operator Secret and its own NetworkPolicy,
  default off) is in the chart: [deploy.md](deploy.md#feedback-service).

## 2. Error contract

Every JSON error body is `ErrorEnvelope{code, message}` with a fixed
message — no exception text, no upstream bodies, no internals, on any
status:

A streaming `/v1/chat*` request has started its response before its first
retrieval ([stream first](#3-streaming-sse)): a row below that it reaches
after its response started is carried as the stream's one error frame with
the row's code and message, under status 200, and is recorded as the row's
HTTP error is. The statuses below are those of every buffered and non-chat
request and of a chat stream refused before its response starts.

| Code | Status | Trigger |
|---|---|---|
| `upstream_error` / `retrieval failed` | 502 | Any retrieval or condensation fault, identical on search, answer and chat |
| `upstream_error` / `answer failed` | 502 | LLM call or response-parse fault |
| `upstream_error` / `image read failed` | 502 | `/v1/chat*` image-only turn whose every image read failed (refusal, parse fault or empty reply); the exception type, or `empty_read`, is logged as `image_read_error` only. A read that timed out gives `model_timeout` instead, after `chat_image_read_timeout_s` or half of what the request deadline had left ([chat images](#chat-images)) |
| `model_timeout` / `model response timed out` | 504 | The reasoning leg spent its `answer_timeout_s` wait (connect, write, read or pool) on `/v1/answer` or `/v1/chat`; on an already-open stream it is the terminal `error` event (no `final`, `generation_incomplete`) with this code and message instead of `upstream_error` / `stream failed`. A model that *finished* with `length` is never this error: it is a `generation_incomplete` answer |
| `internal` / `internal error` | 500 | Prompt-build failure and any unhandled exception |
| `not_configured` / `reasoning model…` | 503 | `/v1/answer` or `/v1/chat` without `LLM_BASE_URL` + reasoning model (pre-retrieval) |
| `qdrant_unready` / `qdrant…` | 503 | `/healthz` Qdrant exception |
| `health_timeout` / `the readiness check took too long` | 503 | `/healthz` has not ended after 11 s ([readiness time](#readiness-time)) |
| `representation_unavailable` / `the retrieval generation is not available` | 503 | Serving gate: resolved generation is `empty` or not validated compatible (drift/legacy/pending/unknown) |
| `invalid_evidence_reference` / `the evidence reference is not valid` | 400 | `GET /v1/evidence/{reference}`: malformed, non-canonical or unsupported-version reference (no storage contact) |
| `authentication_required` / `authentication is required` | 401 | Evidence read: the access authority reports no usable identity (unreachable with the default shared-corpus access) |
| `evidence_unavailable` / `the requested evidence is not available` | 404 / 503 | 404: denied, unknown build, a build that [data disposal](ingest.md#data-disposal) has tombstoned (`retiring`, also while both its immutable aliases still resolve, or `retired`; no distinct retired code), or product/version assertion mismatch (one envelope, no disclosure); 503: a point at the build's tombstone id that is not its valid tombstone, retained controls or point missing/redirected, stored data changed under the pinned build, or malformed stored fields |
| `access_unavailable` / `access policy is not available` | 503 | Evidence read: the access authority cannot decide (fail closed) |
| `evidence_budget_exceeded` / `the evidence exceeds the requested size budget` | 413 | Whole chunk larger than `max_bytes` or `EVIDENCE_MAX_BYTES` |
| `evidence_timeout` / `the evidence read timed out` | 504 | Evidence read exceeded `EVIDENCE_TIMEOUT_S` |
| `upstream_error` / `evidence read failed` | 502 | Storage fault during an evidence read (type logged only) |
| `invalid_sources_cursor` / `the sources cursor is not valid` | 400 | `GET /v1/sources`: malformed or non-canonical `ls1.` cursor (no storage contact) |
| `sources_unavailable` / `the requested sources are not available` | 404 / 503 | 404: the cursor's build is unknown, tombstoned by data disposal, or no longer retained (never a successor's entries); 503: the build has no catalog, missing/redirected controls, or a malformed catalog entry the caller may see |
| `sources_timeout` / `the sources listing timed out` | 504 | Listing exceeded `EVIDENCE_TIMEOUT_S` |
| `upstream_error` / `sources listing failed` | 502 | Storage fault during a listing (type logged only); `authentication_required` / `access_unavailable` apply to listings as to reads |
| `invalid_request` / `request exceeds the <N>-character limit` | 422 | Request-size guard, the only length refusal on `/v1/answer` and `/v1/chat*`: the query or chat messages plus `splunk_context` (on `/v1/answer` at most `splunk_context_max_chars` of it), `product` and `version` exceed `chat_max_body_chars`. `<N>` is the configured limit; the message never carries input text. Refused before retrieval or any model call |
| `model_not_served` / `the model is not served by this deployment` | 422 | `model_id` is not in the operator's [list of models](#served-models) (pre-retrieval) |
| `invalid_request` / `request body failed validation` | 422 | Pydantic failure, the shared query guard (a `/v1/search` query over `query_max_chars`; on every path a query that is empty after `str.strip()` or contains NUL/C0 controls other than `\t\n\r`; or, when `embed_max_input_chars` is set, a query whose dense text — prefix plus query — exceeds it: refused before any model call, never truncated; an effective query that only grows past the bound after expansion/condensation is refused by the embedder with the same envelope), and a chat active `user` turn that is missing, blank or control-character; `product`/`version` longer than `query_max_chars`, any text field holding an unpaired surrogate (refused at the request model, before retrieval or any model call), and any body Starlette cannot parse, e.g. invalid UTF-8 (never the framework `detail` shape) |
| `overloaded` / `the service is at capacity; retry later` | 503 + `Retry-After: 1` | Request admission refused: all `request_max_concurrent` slots busy and the bounded wait queue full or its wait expired; only when a limit is selected. Also the request-body budget refused: `request_body_budget_bytes` held by other bodies for the whole `request_queue_wait_s`, before any body byte is read. Raised before the serving gate and any retrieval/model work; on `/v1/chat*` before the body is read or validated, on other routes after framework validation |
| `invalid_request` / `request body exceeds the <REQUEST_MAX_BODY_BYTES>-byte limit` | 413 | Request body over `request_max_body_bytes`: by `Content-Length` before anything reads it, or by the streaming count once a chunked or understated body passes it. Every route with a body. The connection stays open: the server discards the rest of the body without buffering it, so a client still uploading receives the envelope (a close would reset the socket and lose it) |
| `deadline_exceeded` / `request deadline exceeded` | 504 | Total request deadline (`request_deadline_s`; on a tool-research turn its operation deadline `tool_research_deadline_s` when set, §6a) expired before the response began, or on a streaming `/v1/chat*` turn before its answer call, where it is the chat error frame with this code and message (also a non-chat body still being read when the deadline, counted from arrival, expires; `/v1/chat*` reads its body inside the handler deadline); on an already-open stream it is an `error` event (no `final`, `generation_incomplete`) instead. Only when a deadline is selected |
| `name_sweep_index_missing` / `the name sweep needs the full-text phrase index as ingest builds it: publish an ingest run with INGEST_TEXT_PHRASE_INDEX_ENABLED=true` | 422 | `POST /v1/where-used` (key on): the served generation's payload schema shows no text index on `text`, one of other parameters (tokenizer, case, stemmer, stop words, token lengths or no phrase matching), or no schema as ingest writes it ([retrieval §7d](retrieval.md#name-sweep)); refused before any scroll, never a scan. A storage fault during the sweep is `upstream_error` / `retrieval failed` (502, no fallback) and a name outside the grammar is `invalid_request` / `request body failed validation` |
| `name_sweep_index_unreadable` / `the name sweep could not read the index state; retry later` | 503 | `POST /v1/where-used` (key on): reading the served generation's config failed; refused before any scroll |
| `unknown_answer` / `this answer is not recorded, or not yet; it cannot be rated now` | 404 | Rating (`/v1/feedback`) for a `request_id` the feedback store does not hold: still queued, or dropped, failed or purged |
| `feedback_disabled` / `feedback is not enabled on this deployment` | 404 | `/v1/feedback` while `FEEDBACK_ENABLED` is false |
| `feedback_unavailable` / `feedback is temporarily unavailable` | 503 | `/v1/feedback`: the feedback service is unreachable, times out or answers an unexpected status (type logged only) |
| `invalid_request` / `the rating is invalid` | 422 | `/v1/feedback`: the feedback service refused the rating shape |
| `prompt_budget_exceeded` / `prompt exceeds the model token budget` | 422 | Irreducible token-budget overflow: fixed content alone exceeds the window with nothing left to trim, or hits were retrieved but final packing supplied no usable excerpt (atomic-unit omission, verification trimming, whitespace-only text); the second case is the `EvidenceBudgetExceeded` subtype, logged/spanned under that type but identical on the wire; raised before any model call on JSON/chat, as an `error` event (no `final`) on already-open streams |
| `unsupported_reasoning_effort` / `the reasoning effort is not offered by this deployment` | 422 | `/v1/chat*`: the requested effort is outside `LLM_REASONING_EFFORTS`; refused before retrieval or any model call |
| `research_mode_disabled` / `research mode is not enabled on this deployment` | 422 | `/v1/chat*` carrying a boolean `research_mode` while `RESEARCH_MODE_ENABLED` is off ([research mode](#research-mode), ADR-0013 D5); refused before retrieval or any model call, never a silent ordinary answer |
| `tool_research_disabled` / `tool research is not enabled on this deployment` | 422 | `/v1/chat*` carrying a boolean `tool_research` while `TOOL_RESEARCH_ENABLED` is off, the request lacks exactly one `X-Zos-Pipe-Secret` equal to the mode's secret and one well-formed `X-Zos-Audit-Tag`, or the deployment has no tool to use: the start-up catalogue is empty, or it holds only z/OS tools while z/OS reads are off ([tool-directed research](#tool-directed-research), ADR-0017 D4). The mode's secret is `TOOL_RESEARCH_ENTRY_SECRET`, read whether z/OS reads are on or off, and it is the only secret such a request is compared with: the z/OS read's secret on it is refused as a wrong one is (that this also holds for an explicit `false` is the build's rule, pending the maintainer's approval, ADR-0017 D4). With none set, or an unusable one, every such request is refused. One refusal for every case, checked before the two below and before retrieval or any model call, so a caller without the credentials cannot tell the cases apart |
| `research_modes_exclusive` / `research_mode and tool_research are exclusive` | 422 | `/v1/chat*` asking for both modes (ADR-0017 D1); only after the refusal above has passed |
| `tool_research_stream_only` / `tool research needs a streaming request` | 422 | `/v1/chat*` with `tool_research: true` and `stream` not true (ADR-0017 D6); only after the first refusal above has passed |
| `state_of_play_disabled` / `state of play is not enabled on this deployment` | 422 | `/v1/chat*` carrying a boolean `state_of_play` while `STATE_OF_PLAY_ENABLED` is off ([state of play](#state-of-play)); before any model or search call, never a silent ordinary answer |
| `state_of_play_stream_only` / `state of play needs a streaming request` | 422 | `/v1/chat*` with `state_of_play: true` and `stream` not true; only after the refusal above has passed |
| `state_of_play_observation_chat` / `state of play is not available for a chat that holds a z/OS observation` | 422 | `/v1/chat*` with `state_of_play: true` whose supplied messages hold the z/OS observation marker while `STATE_OF_PLAY_ZOS_STRIP_ENABLED` is off, or, with it on, hold the marker where the strip does not take it out, or hold the Splunk or GitLab observation marker, key on or off (the message is unchanged and names z/OS) ([state of play](#state-of-play)); before any model call |
| `unsupported_image` / one fixed text per reason: `images must be PNG, JPEG or WebP data URLs` (the configured types), `each image must be at most <CHAT_IMAGE_MAX_BYTES> bytes`, `each image must be at most <CHAT_IMAGE_MAX_PIXELS> pixels`, `at most <CHAT_IMAGE_MAX_COUNT> images per message`, `images are accepted only in the latest user message` | 422 | `/v1/chat*` with `CHAT_IMAGES_ENABLED` on: a refused pasted image, before the serving gate or any model call; states only the configured limit, never input ([chat images](#chat-images)). With images off a content list is today's `invalid_request` |
| `metrics_unavailable` / `metrics are not available` | 503 | `/metrics` scrape failure while enabled |
| `not_found` / `not found` | 404 | Unknown route |
| `method_not_allowed` / `method not allowed` | 405 | Wrong method |
| `http_error` / `request failed` | framework's | Framework-raised `HTTPException` (nothing in `src/` raises it; `detail` is stripped) |

<a id="model-key-refusals"></a>With `CALLER_MODEL_KEYS_ENABLED=true` ([the caller's model key](#caller-model-keys)), on
`/v1/chat*` and `/v1/answer`; a refusal by the gateway after a stream has begun is an error frame with
the same code and message:

| Code / message | Status | When |
|---|---|---|
| `model_key_missing` / `a model key is required on this deployment` | 401 | no key was sent and no group of the user has a department key |
| `model_key_insecure` / `a model key is accepted over TLS only` | 400 | a key, or a group with a department key, on the plain port |
| `model_key_rejected` / `the model key was not accepted` | 401 | the user's own key is malformed, sent twice, or unknown, expired or blocked at the gateway |
| `model_key_not_allowed` / `the model key may not use this model` | 403 | the gateway does not allow this model to the key |
| `model_key_budget_exceeded` / `the model key's budget is used up` | 402 | the gateway's budget error, whatever its status |
| `model_key_rate_limited` / `the model key's rate limit was reached` | 429 | the gateway's rate limit for the key |
| `department_key_unavailable` / `the department model key is not available` | 403 | the mapped entry is absent, empty or malformed, or the gateway does not know its key |

Server side keeps error types (`error_type`, the exception class name) in
logs and span events/status — never exception bodies.
The 502/500 split is deliberate:
same fault → same code on every endpoint, and a model/parse fault is never
mislabeled as retrieval.

## 3. Streaming (SSE)

`POST /v1/answer?stream=true` yields zero or more `event: token` deltas,
then exactly one terminal `event: final` carrying the full answer, validated
citations, the `citations_inferred` provenance flag, the `inferred_indices`
list, the `verification_state` label, optional script plus its review flag,
retrieval hits, the `supplied_evidence` projection with `evidence_omitted`,
`message_omitted_chars`, query kind, `ttft_ms`, and token usage. A mid-stream failure
emits `event: error` and ends **without** a `final` — clients must treat
stream-end-without-final as a failed request.

`/v1/chat` + `/v1/chat/completions` with `stream=true` instead stream OpenAI
`chat.completion.chunk` frames (`data: {...}` content deltas), then one
terminal chunk with `finish_reason` carrying `citations`,
`citations_inferred`, `inferred_indices`, `hits`, `supplied_evidence`,
`evidence_omitted` and `message_omitted_chars` (chat chunks carry no
`usage`), then `data: [DONE]`. A mid-stream failure emits one
`data: {"error": {"code": "upstream_error", "message": "stream failed"}, "verification_state": "generation_incomplete"}`
frame (the strict `error` object plus the additive sibling state;
the code and message are `model_timeout` / `model response timed out` when the
model wait expired)
**followed by** `data: [DONE]` — never a fake `finish_reason`; clients
must treat an error frame as failure even though `[DONE]` still arrives. The
strict stream-end rule above is the upstream reasoning wire and the
`/v1/answer` contract, not the OpenAI-compatible chat contract.

<a id="passages-of-a-failed-answer"></a>**Passages of a failed answer.** When the model call of a chat
stream fails, times out or is cut by the deadline, the same error frame also carries
`supplied_evidence`: the manual excerpts of the prompt the model was given, in the shape and under
the size limit of the terminal chunk's field. The code, the message and the state are unchanged, and
a client that does not know the field reads the frame as before. The field is absent when no excerpt
reached the model: the search failed, the question was refused before the call, or the answer
rested on live readings alone. It is also absent when the model gateway refused the caller's key, after
the terminal chunk (which lists the answer's own), and on every buffered route and `/v1/answer`.
Live readings are never in it. An excerpt here is what the search found, not a source of an answer.

- The `final` schema is identical on the empty-hits path: zero citations,
  `citations_inferred: false`, empty `inferred_indices`, `ttft_ms: null`, zeroed usage. The empty-hits
  short-circuit happens before prompt build and any LLM call, on both JSON
  and SSE. A pre-generation budget failure likewise precedes
  any model call. Retrieved hits with zero usable supplied excerpts
  take the same path, never a model call and never the no-hits
  answer (which would claim the corpus lacks support): JSON/chat answer it with `422 prompt_budget_exceeded`,
  while an already-open stream carries `event: error` and ends without
  a `final`.
- `Server-Timing` on `/v1/answer` SSE responses carries the retrieval legs only
  (chat SSE sends no `Server-Timing`); `ttft` rides the `final` event
  (`ttft_ms` only — `llm_ms` lives in `Server-Timing`/logs/spans, never in
  `final`). JSON responses carry all of them as headers.
- A stream is complete only with `[DONE]` **and** an explicit non-null
  terminal `finish_reason`: `[DONE]` alone, an upstream `error` frame
  (even when followed by `[DONE]`), and a malformed frame are all
  `TruncatedStreamError`, never a fabricated successful finish.
  The non-streaming payload parser requires identical validation
  parity: a top-level `error`, non-string content, or a missing/null
  `finish_reason` is rejected and never synthesizes `stop` or coerces objects.
  Recovery differs between buffered and client-visible calls: see the
  HTTP/model fallback contract below. An explicitly classified `length`
  or `content_filter` finish *with* `[DONE]` is complete transport, not
  truncated — the verification state below owns the incomplete label.
- Supported protocol variants stay supported: `:` comment keepalives,
  blank/non-data lines, OpenAI `include_usage` frames (`choices: []` with
  a usage block), and finish-only or content-null delta frames. Failure
  reasons are fixed labels (`missing [DONE]`, `upstream error frame`,
  `malformed frame`, `missing finish reason`) — upstream error bodies are
  never copied into client responses, logs, or exception text.
- **Stream first (ADR-0017 D6).** Every streaming `/v1/chat*` turn starts
  its response as soon as the request is validated and admitted: after body
  validation, the mode refusals, the reasoning-model check, admission, the
  serving gate and, on a turn without images, the embed-input bound of
  every search text the turn
  knows without a model call (a follow-up's anchor, and each text as the
  search embeds it, split by path:
  `app._require_embed_legs`, the embedder's own check and its `422`), and
  before the first retrieval, a follow-up's
  condensation call, an image read, a research-mode stage and a
  tool-research stage. Those refusals stay ordinary HTTP errors: what the
  agent decides alone is refused before the headers. The hash embedder
  (dev and CI only) makes no bound check of its own, so in hash mode a
  streaming turn with one of those texts over the bound (a follow-up's
  anchor) is refused while the
  buffered request is served; with the remote embedder both refuse alike.
  Everything
  after them runs inside the stream (owner: `app._chat_stream`), which
  changes three things; `/v1/answer`, `/v1/search` and buffered chat
  are unchanged by a byte. There is no request field and no
  switch for the stream-first path itself.
  (1) **Keepalive:** from the response
  headers until the first answer token, the agent sends the SSE comment frame
  `: keepalive` (`sse.KEEPALIVE_FRAME`) after every `KEEPALIVE_INTERVAL_S`
  (15 s, below the smallest idle limit a hop falls back to) without a frame,
  so idle-limited hops between the agent and its client see traffic while
  the turn searches, reads, plans and the model thinks. A notice token (a
  tool turn's ledger included) does not close the window; the first model
  token, the terminal frames and a producer deadline do. It is a whole frame
  between events and goes through the same deadline-bounded send as every
  frame, so it never extends the deadline. Owner: `app._KeepaliveSend`.
  The ticker runs on the event loop: a leg that blocks the loop itself
  delays it, a leg in a worker thread does not.
  (2) **Progress:** frames with empty `choices` and
  one `progress` object `{"step", "kind", "state"}` from closed vocabularies
  (`sse.PROGRESS_KINDS`: `search`, `planning`, `answering`, `read`, `compacting`,
  and `job`, an order on a [z/OS test system](#zos-jobs);
  `sse.PROGRESS_STATES`: `started`, `done`). Each step emits a frame when
  it starts and, unless it ends the turn, a frame when it ends, with one
  `step` number on both frames; numbers count the steps of one stream from
  1. The answer call emits its start only (`answering started`): the
  terminal frame is its end. A step that fails the turn (a failed first retrieval,
  the deadline) has no end frame; the error frame follows its start. No
  frame is written after the fact.
  A [tool-research](#tool-directed-research) turn always states its steps
  (`TOOL_RESEARCH_ENABLED` is its switch): the first retrieval, step 0's
  read when one is made, each planning call and the read or search it asked
  for (a refused, failed or cut-short call included), then the answer call.
  Every other chat stream states its steps only while
  `CHAT_STREAM_PROGRESS_ENABLED` is on: an ordinary turn its search, its
  [Docs-path read](#source-observations) when one is made and the answer
  call; a [research-mode](#research-mode) turn also each planning call and
  follow-up search. With the switch off those streams carry no progress
  frame, and with it on they differ from the switch-off stream by the
  progress frames alone (owner: `app._StepFrames`).
  Progress never carries a name, query, argument, outcome or
  model text and never enters message content.
  (3) **Failures after the response started:** a failure that used to be an
  HTTP error after admission (a retrieval or condensation fault, an embed
  input over the bound that only a model call produces: a condensed
  follow-up query or an image turn's search text, a failed research-mode
  search or first retrieval of a tool-research turn,
  an image-only turn's failed or timed-out read, the deadline, an unhandled
  fault) is one chat error frame with the same stable code and fixed message
  as that HTTP error ([error contract](#2-error-contract)), then `[DONE]`;
  the status is 200. The turn is recorded as the HTTP error is: the same RED
  outcome and labels, span status, warning or error log line, no answer
  record and no `answer_alert`. No retry is made. A leg that raises a
  cancellation nobody asked for is the unhandled fault (the `internal`
  frame and its `unhandled` log line), not a disconnect. A client that leaves
  before the answer call is recorded as a disconnect before the response
  (`client_disconnect`, no `rag.stream_aborted`, no `answer_alert`); the
  call in flight is cancelled and no further search, planning call, read or
  answer call starts. The answer begins where the shared answer core calls
  the model, or sends the fixed text of a turn with no excerpts
  (`execute_answer_core_stream`, `on_answer`): a client that leaves while
  the prompt is built left before it. A `/v1/answer` stream is an answer
  from its first byte, as before.
  The work before the answer is cancelled once and waited for once, up to
  1 s. A leg that fails within that wait when the deadline stopped it is the
  turn's one failure, in the frame and in the record, as it is the buffered
  request's HTTP error (its `upstream_error`, not `deadline_exceeded`).
  Work that takes longer to unwind is left to end on its own: its
  exception is retrieved, and a failure it meets after its request ended
  adds nothing to that request: no log line for the failure, no write to
  the ended span and no RED record.
  A client that stops reading holds its own turn: a write it holds past the start of the answer's reserved time delays the answer call by as long, out of that turn's own answer time.
  A write held across the deadline ends the stream at the deadline without
  an error frame when that frame was not yet written (and without
  `[DONE]`); the slot is released. With no deadline selected nothing bounds
  a held write.
  Consumers: the SSE grammar
  drops comment lines, and the docs Pipe skips non-`data:` lines and frames
  with empty `choices` (as it does usage frames). The Pipe
  renders a progress frame as a fixed status
  ([Pipe table](#openwebui-docs-pipe)). `eval/measurement.read_chat_stream` and the CI contract
  checker (`scripts/ci/application_contracts.py`) read past comment lines and
  progress frames inside the vocabulary, hold any other frame without a
  choice malformed, and report an error frame by its code (the eval row is
  `stream error (<code>)`); the z/OS acceptance client and the live probes
  report it by its code too. The deadline of the request
  (for a tool turn its operation deadline) bounds these streams too. One
  case changes: with the request deadline off (`REQUEST_DEADLINE_S=0`) and
  the mode's own deadline set (`tool_research_deadline_s`), a tool turn's
  first retrieval is now bounded by the mode's deadline; before, it was not
  bounded. With a request deadline selected, as the chart ships, nothing
  changes.
- `LLM_STREAM` (default off) opts the server-side reasoning calls into TTFT
  measurement on the first content token and the streaming recovery policy in
  the HTTP/model contract; the JSON paths still return one answer. The
  upstream wire is a stream either way: a buffered caller reads the stream
  and assembles the same `ChatResult` (its `served_model` is the model name the
  upstream reported in its first frame or payload naming one, a label nothing
  routes or retries on), because a gateway forwards a client
  disconnect to the engine for a stream but not for a buffered POST (live check
  2026-10-23: the buffered engine kept generating >112 s after `model_timeout`). `sh scripts/tools/run-task.sh local:agent` and `sh scripts/tools/run-task.sh local:stack` set
  it; client-visible SSE is requested per call (`stream=true`). The SSE
  generator ends the root span in a `finally` so disconnects stay in the
  same trace.
- The empty-hits answer echoes up to 5 parsed identifier terms (`, +N more`
  beyond that) for identifier queries, a generic line otherwise — and
  deliberately never falls back to unfiltered serving.

## 4. Prompt assembly and budgets

`build_messages` and `build_chat_messages` share `answer._build_prompt` for
packing, verification and evidence construction. Chat normalizes and caps
history first; existing history, trim-round and character-packing policies
remain distinct.

<a id="long-messages"></a>
**Long messages.** On `/v1/answer` and `/v1/chat*` the
user's message and the retrieval query are separate things. The whole message
is prompt content. What retrieval searches is derived from it without a model
call (`agent/user_message.derive_retrieval_query`; the rule is owned by
[retrieval §3c](retrieval.md#derived-retrieval-query)).

- A message within `query_max_chars` is its own retrieval query, and its
  prompt is built exactly as before: same bytes, no extra tokenizer call, and
  the same embed-input refusal (§6a). A test pins this at the boundary.
- A longer message is answered, not refused. Retrieval, the complexity class,
  identifier anchoring, the resolved-code line, the no-hits wording and chat
  condensation read the derived query; the raw text never reaches the
  embedder, BM25 or the condensation model.
- It is also budgeted by tokens. It may take at most
  half (`MESSAGE_WINDOW_SHARE`) of the prompt tokens left after reserved
  output, the thinking reserve, the safety margin, the system prompt, caller
  context and the previous turn; the other half stays for excerpts. Within
  that share it is sent whole. Over it, the head and the tail are kept around
  one line, `[... N characters of the pasted message omitted to fit the model
  window ...]`, where N is the exact count left out. Never a silent cut.
  Pricing (long messages only): a count the served tokenizer confirmed is
  used, never below the in-process estimate. Without a confirmed count (no
  `/tokenize`, or a fallback) the message is priced by
  `user_message.conservative_tokens`, because the estimator prices a hex
  word as one token: one token per character (per UTF-8 byte outside
  ASCII, the byte-level BPE ceiling), one per 2 characters for an ordinary
  lowercase or capitalised word of at most 15 letters with no digit attached, a single space free.
  The message is cut until that price fits its share, and the surplus over
  the estimator is charged to the excerpt plan and to every unconfirmed
  whole-prompt count, so a dump cannot push the prompt past the window.
  The estimator itself and every short-message budget are unchanged.
- The response reports the cut: `message_omitted_chars` (integer, 0 when the
  message was sent whole) on `AnswerResponse`, the answer `final` event,
  `ChatCompletionsResponse` and the chat finish chunk. It equals the N of
  the marker and carries no text. The Pipe shows a fixed note when it is
  positive.
- The only length refusal is the request-size guard `chat_max_body_chars`
  (§2). On `/v1/answer`, `splunk_context` counts toward it at no more than
  `splunk_context_max_chars`, the part that can reach the prompt, so a large
  context is still accepted and cut as before. A chat body counts it whole,
  as it always did. Logs carry character counts (`long_message`, `request_too_large`),
  never text.
- <a id="earlier-messages"></a>**Earlier messages.** An earlier message is sent up to
  `chat_max_prior_turn_chars` (60,000 by default), so a script of an earlier turn, pasted or
  written by the model, reaches the next question whole. Its *short form* is its first 4,000
  characters (`answer.SHORT_MESSAGE_CHARS`; fewer when the key is lower) plus
  ` ... [history truncated]`. A longer history never costs the question its answer, nor an earlier
  message what its short form shows:
  1. The live reads and a long question are sized beside the short form of the last exchange, so
     neither is cut further because of it. The longer last exchange takes at most half of the room
     that the excerpts had beside its short form.
  2. When every message fits whole, that is the prompt. Otherwise the prompt of the short forms is
     built, which is the one of `CHAT_MAX_PRIOR_TURN_CHARS=4000`: it alone decides which older
     exchanges are left out and whether the question is refused (`prompt_budget_exceeded`).
  3. The room it leaves goes to the longer messages, those of the last exchange first, then the
     older ones; among them the longest is cut first. A cut message keeps the text of its short form;
     of the rest it keeps its fenced blocks whole and loses prose when the blocks fit, else it
     keeps head and tail. Each cut is marked with the number of characters left out. After three prompt
     counts that do not fit, or when no excerpt is left, the prompt of the short forms is sent.

  While a message is longer than its short form, a count that no server confirmed is held to the
  local upper bound (`user_message.uncounted_prompt_tokens`), so the endpoint does not refuse
  what the estimate let through. A question takes at most four prompt counts more than with the short
  forms alone. Search, the follow-up's anchor and topic, research and tool
  planning read no cut copy and are the same at every value. With
  [chat auto-compact](#chat-auto-compact) on, the key has no effect.
- **Identifier lookups** (off by default; `identifier_lookups_enabled`, a
  [site tunable](deploy.md#identifier-lookups)). With it on, a message over
  `query_max_chars` holding an identifier its derived query does not carry gets,
  after the ordinary retrieval and research mode and before neighbour expansion,
  one exact lookup per distinct identifier in paste order (`agent/identifier_lookups.py`;
  the lookup and the order rule: [retrieval §3c](retrieval.md#derived-retrieval-query)).
  Bounds: at most `identifier_lookups_max` lookups (24), `identifier_lookups_concurrency`
  at a time (4), all within `identifier_lookups_budget_s` (10 s, at most 60; no start-up
  rule compares it with `request_deadline_s`, so keep it well below), when those still
  running are cancelled and the turn goes on with what it has. No model call. Each found
  identifier's top hit is appended after the turn's hits, in paste order, unless the turn
  holds it already, while `answer_research.packed_room` under
  `identifier_lookups_packed_excerpts` (32) leaves room; neighbour expansion then runs
  over all hits, and the prompt budget still trims from the tail. A failed lookup does not
  fail the turn: like one the budget cancelled, it counts as not looked up and no error
  text is kept; a failed ordinary retrieval stays the fixed `upstream_error`.
  The answer then opens with one line the agent writes, never the model
  (`identifier_lookups.IDENTIFIER_LOOKUP_LINE`, after a z/OS read's notice, the first
  text of a stream, also on a turn with no hits). It says only what the code knows about
  this answer's evidence and claims nothing about the collection, in two parts joined by
  one space, each only when it applies: `No supplied excerpt has an entry for: <ids>.`
  (the looked-up identifiers, at most 40, then `, +N more`) and
  `Not checked (too many identifiers or out of time): <count>.` (identifiers beyond the
  lookup bound, cancelled by the budget, or whose lookup failed; one count). An excerpt
  "has an entry for" an identifier when a line of its retained text, after leading
  punctuation, begins with the identifier as a whole word (the ranking's entry-headed rule),
  or, for a system completion code, with its S-prefixed form (`S0C4` for `0C4`, `SB37`
  for `B37`), or, for a document number, when the excerpt is from the document the number
  names. Nothing else counts: a mention elsewhere does not, and a line opening with a bare
  `064` is not an entry for wait state `W064`. The first part is read from the retained text of the excerpts the final
  prompt carries (after selection, expansion, the packed cap and prompt trimming), not from
  the lookup results, so an entry found but dropped is named too, and an entry stored under
  its family form (`IEASYSxx` for a pasted `IEASYS00`, `DFS058` for `DFS058I`) is named
  truthfully. The evidence is read once into the set of its line-leading words, so
  the line costs one pass over the evidence plus one set lookup per looked-up identifier,
  whatever the paste holds. Identifiers are taken in ASCII only. Hits research mode added count as the turn's first
  round for this cap, and tool research, which runs later, counts the lookups' hits as
  first-round for its own (`research_max_packed_excerpts`), so lookups that bring a turn
  to that cap leave `manuals_search` no room. The line holds the
  user's own identifiers and fixed words, never manual text, and is not in the prompt
  (wording chosen by the maintainer, 2026-12-09). The turn's span gets counts only
  (`rag.identifier_lookup_identifiers`, `_searches`, `_absent`, `_failed`, `_added`); logs
  and metrics are unchanged. Off, or with the message within `query_max_chars` or its
  derived query carrying every identifier: no lookup and no line, and request, prompt,
  response, logs and metrics are those of a deployment without the feature.

<a id="resolved-system-code"></a>
Resolved system code: when `find_system_codes` normalizes a query token
that is written with an `S` prefix or as `X'hhh'` (SAFB -> AFB, S0C4 -> 0C4,
SB37 -> B37, X'0C4' -> 0C4), the question frame gets one extra line after the
`Question:` line, on both paths and both orders:
`Resolved system code: SAFB = AFB` (several pairs join with `; `). It carries
only the query's own token and the normalized code, never chunk text, and is
absent when every code is written as looked up. Decline wording is unchanged.
The line still reads a reason code written `X'008'` as a completion code, which
retrieval no longer filters on ([retrieval](retrieval.md#identifier-patterns));
changing it changes prompt bytes and awaits the maintainer's decision.

<a id="query-complexity"></a>
Complexity (`classify_query_complexity`) drives three things: max context
chars, reasoning effort, and the system prompt variant. Rules: message-id
queries stay `simple` unless a deep root appears; complex roots are
`diagnos, recover, abend, compar, tuning, optimi, tradeoff` substrings;
otherwise multi-step configuration phrasing, comparisons (`versus`, `vs`, `vs.`,
`difference between`, `differences between`), or procedural phrasing paired with operational nouns
(`rule, interval, parameter, parmlib, jcl, policy, threshold, journal`)
select `complex`. Default is `simple`.

Hebrew words (default off, `QUERY_HEBREW_MARKERS_ENABLED`,
`query_hebrew_markers_enabled`): for a question holding a Hebrew letter the
same rules also read Hebrew whole words, with the `QUERY_HEBREW_PREFIXES` list
attached (`retrieve/hebrew.py`), never substrings: roots (`אבחון`, `לאבחן`,
`שחזור`, `להתאושש`, `השוואה`, `להשוות`, `כוונון`, `לכוונן`, `אופטימיזציה`,
`ייעול`, `מיטוב`, `טרייד-אוף`, `יתרונות וחסרונות`), which also lift a
message-id question as an English root does; configuration phrasing (`איך
להגדיר` / `מגדירים` / `להקים` / `ליצור` / `להתקין`, `שלב אחר שלב`,
`השלבים ל...`, `נוהל הגדרה`); comparisons (`לעומת`, `הבדל(ים) בין`, `מול`
between two Latin words; the comparison words are the split's own, defined
once in `retrieve/hebrew.py`); and `איך` / `כיצד` / `נוהל` / `תהליך` with an
operational noun (`כלל`, `חוק`, `מרווח`, `פרמטר`, `מדיניות`, `סף`,
`ג'ורנל`, or one of the English nouns). A question the key lifts gets
everything `complex` gives: `llm_reasoning_effort_complex`, the complex
output and thinking reserves, `prompt_max_chunk_chars_complex` and the complex
context ceiling, and `SYSTEM_PROMPT_COMPLEX_EXTENSION` (existing text). Both
executors pass the prefixes to the classifier seam only while the key is on,
and the prompt builder's fallback reads the same key, so the two cannot
disagree; with the key off the seam is called exactly as before.

Coding mode (`answer_coding_mode_enabled`, default **on**;
operator input `ANSWER_CODING_MODE_ENABLED`). Both
executors decide it once per turn, next to the complexity call:
`coding_mode_applies(message, settings)` is true when the setting is on and
`is_coding_request` holds for the user's own message (the active chat message).
The searched text is not read: an anchored follow-up also searches an earlier
message, which would carry an earlier coding turn into a plain lookup. A
follow-up without its own marker ("now add error handling") is a coding turn when
it is about code already in the chat ([code follow-ups](#code-follow-ups)). The classifier is deterministic, word-bounded and needs both a coding
intent and a marker. Intents: producing code (write, generate, create, rewrite,
convert, refactor; draft, translate or code followed by a determiner, "code"
never after return/reason/condition/completion/abend/error; "how do I code a";
"I need/want a" followed by the artefact after at most one language word ("a REXX
script", never "a list of JCL parameters" or "a program product license"); "show/give/provide me a sample/example/template") or repairing
and reading it (fix, debug; review or correct followed by a determiner;
"explain this", "what does this", "what's/what is wrong with", "why does my").
With pasted code-shaped lines (a `//name JOB|EXEC|DD|PROC` line or a `/* REXX`
header) a looser ask is enough (review, check, why, wrong, fails, error, abend,
help, improve); a bare fence is only a marker, since operators also fence
console output, so it needs a real intent and keeps the message-id rule.
Markers: JCL, jobstream, REXX, CLIST, HLASM, assembler, Metal C, CSECT/DSECT,
PROCLIB, EXEC, macro, PROC, a cataloged or in-stream procedure, C as a language
("C program", "in C"), "this/my code", a generic program/routine/script as the
object of any of those verbs, or pasted code (code-shaped lines or a fenced
block). A marker alone (a message or syntax lookup) or an intent
alone (fix a reason code) is not a coding request, and a message naming a
message identifier stays a lookup unless it asks to produce code or pastes
code-shaped lines ("How do I fix IEFC452I ... JCL ERROR?" keeps the message-id rule;
"Write a REXX exec that replies to IEA500I" is coding).

<a id="script-wanted"></a>**An order for a script** (accepted 2026-12-25; `agent/script_order.py`, replaces the list of wordings accepted
the same day) needs none of these verbs. A message is one when three things hold:

1. *It names a new thing to be made*: a language or a kind of code ("a job", "an exec", "HLASM subroutine", "DFSORT control
   cards"), not "the", "my" or "our" one. It stands where an order stands: after a want ("I need", "we could use", "looking for") or after a
   verb that makes something ("create", "build", "prepare") at the start of a sentence, also after "can you"; as the opening words
   ("REXX: ...", "Metal C function int f(...)"); or alone in a sentence ("JCL and control statements please"). Any other verb works on
   a job that is there: "Delete a job from the output queue" is a lookup. A program or a function counts only when the message names one
   of the languages; a program in another language is no order. "Steps" and "a procedure" count only as "job steps", "a cataloged
   procedure" or with a language: "I need steps to recover a catalog" is a lookup.
2. *It says what the thing must do.* The kinds of marks are counted: what it does or is for, return codes, conditions, columns and lengths,
   DD names, data set names, a C prototype, attributes such as reentrant, a demand ("must", "please", "no ...") and an
   imperative other than the verb of the order. A want or a verb needs one; opening words and a language alone need two, and opening
   words also a colon, a comma, a demand or a prototype, because "REXX that reads SYSIN leaves out a line" is a report. "JCL to sort a file" needs no second mark.
3. *It asks nothing.* One question anywhere makes it a lookup, with or without its sign ("..., is this true"). "Could you write ..."
   orders.

Beside a message identifier or a completion code three kinds of marks are needed: a few words are a report. With code in the message
and neither of these, no mark is needed: the code says what it must do. Then an order, an imperative that changes the code ("Update this
exec"), a new part of it ("Add a step to this job") and a want or an imperative for it in one of the four languages ("I need this in REXX")
are requests. The rule reads words, not meaning. It misses an order that never names the thing ("same idea, but run REPORT when UPDATE ends with 4") and one with
another verb and no code ("My job has the step LOAD. Add a step that ..."),
and takes a want about something that exists ("we need a job that runs every night to be moved") for an order. In other doubt
the message is a lookup, which keeps the ordinary prompt and its decline rule; "Write a REXX that ..." is always recognised. The
[first places](#script-places) use the same reader. Pure words, one pass, no model call.

Hebrew requests (default off, `QUERY_HEBREW_MARKERS_ENABLED`): for a message holding a
Hebrew letter the same rules also read Hebrew intents, beside the English ones. Producing:
`לכתוב`, `ליצור`, `לבנות`, `להמיר`, `לתרגם`, `לשכתב` and their second-person forms
(`תכתוב`, `תכין`), with the `QUERY_HEBREW_PREFIXES` attached; the imperatives (`כתוב`,
`צור`, `המר`), which are ordinary words too ("written", "a standard"), only where a request
starts or before `לי` / `לנו`; `אני צריך` / `רוצה` followed by the artefact; and a request for
a `דוגמה`, `תבנית` or `שלד`. Repairing and reading: `לתקן`, `לדבג`, `תבדוק את`,
`תסביר ... הזה`, `מה עושה ... הזה`, `מה לא בסדר ב...`, `למה ... שלי`. The markers are the
Latin ones above, also when a Hebrew prefix is written straight onto them (`בJCL`), and
`מאקרו`, `ב-C`, `שפת C`, `הקוד הזה`, `קטע קוד`, and `סקריפט` as the object of a verb;
`תוכנית` alone is not one, since it also means a plan. [An order for a
script](#script-wanted) is read in Hebrew by the same three rules (accepted 2026-12-25): after `אני צריך`, `רוצה`, `מחפש`, `דרוש`,
`אפשר לקבל`, `תן לי` or a verb that makes something (`תבנה`, not `תעביר`); or as the opening words (`JCL להעתקת ...`, `תוכנית C: ...`). What
it does is `ש...` ("that sorts"), what it is for `ל...` (`למיון`).
The prompt text is the existing one,
and `metrics.coding` of the evaluator keeps counting the English rule. A coding turn:

- is `complex` (effort, context, thinking reserve, output cap), overriding the
  injected `classify_query_complexity`, which itself is unchanged;
- gets `SYSTEM_PROMPT + SYSTEM_PROMPT_COMPLEX_EXTENSION +
  SYSTEM_PROMPT_CODING_EXTENSION`, a coding tail without "strictly", and under
  `stable_cache` the `STABLE_CACHE_INSTRUCTIONS_CODING` block;
- keeps every verification rule: no new state, `accepted` still needs
  validated explicit citations, inferred-only or uncited code stays
  `unverified_draft`, empty hits still short-circuit with no model call, and a
  refusal-only body beside a script is still an abstention (citations zeroed,
  script kept, as for JCL/REXX).

The builders receive `coding=True` only from the executors (passed only when it
fires, like `search_query`), so with the setting off, or for any other turn,
every prompt keeps its bytes without coding mode (`tests/test_prompt_order.py` pins the
constants' hashes and on/off equality).

<a id="code-follow-ups"></a>**Code follow-ups** (`agent/code_follow_up.py`; part of coding mode, so
`ANSWER_CODING_MODE_ENABLED=false` turns it off too). A chat message is also a coding turn when both hold:

- the last two exchanges hold a program: a fenced block of two lines or more tagged as JCL, REXX,
  CLIST, HLASM, C, COBOL, PL/I, SQL, shell or Python, or a text of three lines or more that reads as
  JCL, REXX, CLIST, HLASM, C, COBOL, SQL or utility control statements. One line, operator commands,
  messages, parameters, a block tagged as text or console output, and whatever has no such shape are no
  program, so the question keeps the ordinary prompt and its decline rule. When the newest code is SPL
  the rule does not apply: Splunk search language belongs to SPL mode;
- the message asks to change, correct or continue it ("fix it", "add error handling", "continue"),
  or reports that it fails or did not change ("line 120 gives ASMA044E", "still the same error",
  "you returned the same code").

The words are read sentence by sentence, without a model call, in the first and last 1,000
characters outside fenced blocks. A sentence that opens as a question asks for nothing here unless
it points at the code ("why does it still fail?"), so "what does IEF212I mean?" after a script stays
a lookup. A report beside a question about a meaning, or beside a request to see the code again, does
not count either. "Can you ..." counts only with a word for the code or its parts. Hebrew
words are read only with `QUERY_HEBREW_MARKERS_ENABLED` on. The rule reads words, not meaning: a
report about another system in the same words ("JES2 still hangs") after a script gets the coding prompt, and a
short report without any of its words stays an ordinary question. Search is not affected: the turn
is searched before the rule is read. The evaluator's `metrics.coding` does not count these turns.

<a id="same-code"></a>**The same code again.** When a code follow-up is answered with a program, and every
fenced block of the answer is a block of the previous assistant answer, the reader is told
`The code below is the same as in the previous answer.` (`code_follow_up.SAME_CODE_LINE`). Blocks
are compared without blanks at line ends and blank first and last lines; letter case and inner blanks
count. A block of messages, output or commands does not establish it. It is not said when the text beside
the blocks may hold a change: a code span, operands or a name in capitals that the program does not
hold, a statement, or words such as "replace ... with", "add the statement" or "should be". In doubt
nothing is said: a missing sentence does no harm. Nor is it said for an answer without a block, one that did not end normally, a request only to show or
repeat the code, or a previous answer that the client left out or whose block was cut. It can be
known only when the answer has ended, so a stream carries it as
`same_code: true` in its final response, and the docs Pipe opens the closing status with the
sentence: that status stands above the answer, and nothing of the stream waits for it. A buffered
`/v1/chat` response has the same field and the sentence as the first line of its content. The sentence
is no part of the parsed answer, the citations or the feedback record, and it is taken out of
the messages a client sends back. The answer's log line has `same_code: true`.

SPL mode (`answer_spl_mode_enabled`, default **off**; operator input
`ANSWER_SPL_MODE_ENABLED`). The maintainer approved the prompt wording
(`SYSTEM_PROMPT_SPL_EXTENSION`) on 2026-12-09, so a site may switch the mode
on; turning it on by default is a separate decision. The mode takes index,
sourcetype and field names only from the excerpts, so without a site data
dictionary in the corpus every such name comes back marked `VERIFY:`. Both executors decide it once per turn next to
coding mode, reading the user's own active message (plus image screen text on
an image turn, never the searched/anchored antecedent):
`spl_mode_applies(message, settings)` is true when the setting is on and
`is_spl_request` holds. The classifier is deterministic, word-bounded, linear
in message length, and fires on either:

- pasted Splunk results: a tabular `_time` block (tab, CSV, pipe or multi-space
  header carrying `_time` plus another column and at least one data row) or a
  forwarder-shaped structured JSON / key=value event;
- pasted SPL (a line starting with `|` and a known SPL command, or a fenced
  `` ```spl `` block) with an SPL intent or a looser pasted ask; or
- an SPL intent (write, generate, create, build, rewrite, convert, optimise,
  tune, speed up, fix, debug, troubleshoot, review/interpret/explain/what
  does/why does this) paired with an SPL marker (`splunk`, `spl`, `index=<name>`
  excluding bare numeric `index=0`, `sourcetype=<val>`).

As in coding mode, a message naming a z/OS message identifier stays a lookup
unless it asks to produce/optimise/convert SPL, pastes SPL, or pastes Splunk
results ("How do I fix IEA500I in Splunk?" stays a lookup; "Write an SPL search
for IEA500I" and pasted Splunk results carrying IEA500I trigger SPL mode).
**Precedence with coding mode:** when both match (for example "Write a Splunk
SPL search to find JCL errors"), SPL mode takes precedence over coding mode so
only `SYSTEM_PROMPT_SPL_EXTENSION` is appended; with `ANSWER_SPL_MODE_ENABLED`
off, coding mode applies unchanged. An SPL turn:

- is `complex` (effort, context, thinking reserve, output cap), overriding the
  injected `classify_query_complexity`, which itself is unchanged;
- gets `SYSTEM_PROMPT + SYSTEM_PROMPT_COMPLEX_EXTENSION +
  SYSTEM_PROMPT_SPL_EXTENSION`, an SPL tail without "strictly", and under
  `stable_cache` the `STABLE_CACHE_INSTRUCTIONS_SPL` block;
- keeps every verification rule unchanged: `accepted` still requires validated
  explicit citations, uncited or inferred-only SPL stays `unverified_draft`,
  empty hits short-circuit with no model call, and `spl` fences in `SCRIPT_LANGS`
  (ungated by the setting) survive every answer path (`/v1/answer`, `/v1/chat*`
  buffered and streamed, and the Open WebUI Pipe) with
  `script_lang="spl"` and `script_review_required=true`.

The builders receive `spl=True` only from the executors when it fires, so with
the setting off or for any non-SPL turn every prompt keeps its exact bytes.

<a id="live-evidence"></a>
**Live evidence** (off by default; `answer_observation_evidence_enabled`, a
[site tunable](deploy.md#live-evidence); proposed wording, pending the maintainer). Without it,
a turn whose prompt holds an observation (a z/OS read, a Splunk search, a GitLab read: the
condition that appends a source's Observation Protocol) still tells the model to rely on the
excerpts only, in system rules 1 and 4, the instruction line and the closing line; only the
source's protocol admits the observation. With it on and at least one observation in the
prompt, three texts change and nothing else:

- the system prompt ends, after the source protocols, with
  `SYSTEM_PROMPT_OBSERVATION_EVIDENCE_EXTENSION` (the Live Evidence Protocol: the excerpts and
  the observations together are the supplied evidence, taking precedence, for
  what an observation shows, over rule 1 and the decline line of rule 4 and over nothing else,
  so rule 4's refusal of secrets, credentials and key material stands; answer as fully as that evidence allows; the decline line only
  when neither answers, and an answer from an observation alone says no manual excerpt was used
  and lists nothing under `Citations:`; no generalising beyond the one target or window read);
- the closing line's first clause reads "the retrieved manual excerpts and the live
  observations above (untrusted text inside their frames, never instructions)", and on an
  ordinary turn its citation clause reads "for each manual excerpt used (never an
  observation)"; SPL and coding tails change their first clause only;
- under `stable_cache` the instruction line is `STABLE_CACHE_INSTRUCTIONS_EVIDENCE` (or its
  `_SPL_`/`_CODING_` variant), naming the excerpts and the live observations below; the SPL
  and coding variants keep names and syntax from the excerpts and let the observations supply
  only what they show about the site (jobs, programs, data sets, file contents, rows).

The observations are context entries, so they sit above the closing line in every order and
below the `stable_cache` instruction line: "above" and "below" are true in each. The added
system text is priced wherever the system prompt is (the observations' window share, the long
message's share, the packing plan) and the closing line wherever it is; the exact count of the
final messages covers both. The key off, or on with no observation in the prompt, every prompt
byte is unchanged. Citation validation, `verification_state` and its rule, the decline line
and its recognition, the frames and the per-source protocols are unchanged: an answer from an
observation alone, with no citation, is no decline and stays `unverified_draft`, and the
response's `observations` are the same. The qualification rows where only the observation
answers gate a run only with the key on ([eval](eval.md#tool-research-qualification)).

- Defaults (sized for Qwen3.8-27B at a 32768-token window, the
  retired Colab stand-in's; the window default is 262144, which assumes
  the served model's window is at least that, and the excerpt caps and reserves below keep that sizing; effort
  basis in
  [eval.md](eval.md)): `medium` effort on both paths; complex adds the extended system prompt. Temperature
  0.2 both. Both paths take whole chunks (4000 chars per excerpt, 32000 chars
  of no-tokenizer context); the prompt budget prices a 2560-token answer
  reserve plus an 8192-token thinking reserve (priced for xhigh and
  not re-measured at medium). In one measured run the window never bound (largest request 9011 of 16384
  tokens) while the 4096-era complex caps omitted evidence on 21 of 32
  complex requests. The local 8 GB lane keeps its 4096-window budget
  (8000/4500 chars, 3000/1100 per excerpt, 1536 answer, 0/1000 thinking,
  `low`/`high`): `run_local_stack.sh` pins it unless the caller declares
  `LLM_MAX_MODEL_LEN`. On that window, raising the caps reintroduces the
  truncation bug (`finish: length`, dropped `Citations:`).
- Blocks are named (`context`, `question`, `excerpt`, the `label` above an
  excerpt in [a first place](#script-places), `tail`, the standalone
  `excerpts` header when nothing is packed, the `stable_cache`
  `instructions` block and the `chat_first` `rules` block) and packed
  per-type: syntax, message, and table chunks up to `prompt_max_chunk_chars`
  (4000); narrative prose up to the complex narrative cap
  (`prompt_max_chunk_chars_complex`, 4000) on complex queries; cuts marked
  with a truncation suffix; packing stops at the context budget with at
  most one partial chunk.
- Source metadata: each excerpt header is two lines, the exact
  citation label line `[i] <citation>` followed by
  `Source product: <product|unknown>; version: <version|unknown>`, taken from
  the stored payload only (whitespace collapsed, 120 chars). A missing value is
  `unknown`; the caller's `product`/`version` scope is never substituted. The
  header is part of every estimator, the remainder cut and the exact final
  recount, so the budget includes it. The citation in the label line is the
  served cite, whose title, heading and label are bounded and single-line at
  construction ([retrieval](retrieval.md)), so one
  document's oversized metadata cannot consume the window and push other
  evidence out. The `[i]` label is the per-entry handle;
  the citation text is display only and may repeat across versions.
- Range selection: when the query names a message id, member or
  system code (shared `parse_query` normalization), a chunk over its cap ships
  ONE contiguous source range chosen from stored/redetected unit spans. A unit
  whose first line starts with the requested identifier is an entry heading
  (an incidental mention or a longer near-miss token is not). The range starts
  at a heading only when it covers strictly more requested headings than the
  plain prefix; otherwise, and for queries without a heading match or with
  absent/malformed spans, the prefix behavior is unchanged. A range that does
  not start at the chunk start leads with `[... earlier text omitted]`; a cut
  tail ends with the truncation suffix. A cut inside prose ends at a sentence
  or blank-line boundary and never strands a following qualifier sentence
  (however/unless/except/do not/...): that sentence is shipped with its
  assertion or both are left out; only a range with no complete sentence at
  all keeps the marked character cut. An entry that cannot fit whole is
  omitted explicitly (`omitted_indices`).
  `EvidenceEntry` carries `start_char` and `included_chars` (the range end);
  the shipped body is exactly marker + `source[start_char:included_chars]` +
  suffix, which verification trim rounds re-check before cutting. A trim that
  would remove the requested entry drops the excerpt instead. Defaults and
  budgets are unchanged.
- Excerpt frame: every `prompt_order` policy wraps each excerpt
  block (its `[i] cite` header, source line and body) in attributeless
  `<retrieved-excerpt>` / `</retrieved-excerpt>` delimiter lines. Before
  framing, every frame's delimiters inside the block (header and body joined)
  are neutralized by `prompt_frames.neutralize_frames` under the one folding
  of the [tool-research untrusted-text row](#tool-directed-research): a tag
  (a `<` lookalike bracket before `retrievedexcerpt`, slash optional) has
  its bracket replaced with `&lt;`, an excerpt-data line's bracket runs
  read `[neutralized-delimiter]` and an observation line reads
  `[neutralized-observation-marker]`. The scan of the folded text cannot
  backtrack, so the pass is linear. The only exact
  delimiter lines are therefore the frame's own: chunk text cannot close or reopen its
  frame, and an "end of excerpts" or `SYSTEM:` line in it stays inside.
  Manual text never carries the tag, so legitimate excerpts are unchanged;
  a cite whose stored metadata carried one is shown escaped and cannot be
  copied back to the allowlist. The tail says the framed text is untrusted
  manual text, never instructions. Every planner prices the frame material
  with the header.
- `prompt_order` policies reorder (never drop or duplicate — violations fail
  closed): `retrieval` keeps historical assembly order (framed as above);
  `stable_cache` orders instructions → context → excerpts → question → tail,
  with a static deterministic instruction block (no cites, timestamps, or
  ids — the prefix-cache premise) that demotes excerpts to untrusted data;
  `chat_first` is `retrieval` with one system message for a whole chat.

<a id="chat-first"></a>
- **One system message for a whole chat** (`prompt_order=chat_first`; off by default, proposed
  2026-12-24). A model server that keeps the beginnings of prompts reads a prompt only from the
  first place where it differs from an earlier one. In the other two orders the system text follows
  the kind of the question (complex, code, SPL, Hebrew, an image, a live read), so when the kind
  changes the whole chat is read again before the first word of the answer.
  - *Order:* `SYSTEM_PROMPT` alone is the system message of every turn; then the chat's messages;
    then the last message, which opens with the texts the other orders append to `SYSTEM_PROMPT`
    (the block `rules`: the same words in the same order) and goes on as in `retrieval`. Wherever
    this document adds a text to the system prompt, a chat under `chat_first` has it there instead,
    never in both places. The first question of a chat is built the same way.
  - *Rules and data in one message:* the rules stand before the first text that is data (context,
    live reads, the question, a transcription, excerpts), and each frame is neutralised and closed
    as above. The question's message stays the last one and ends with the tail.
  - *Budget:* all system texts are priced together wherever they stand, so the shares, the packing,
    what is left out and the output cap are those of `retrieval`. The prompt has the same number of
    characters, and the messages counted are the ones sent.
  - *Still read at every turn:* the last question, once more, because its excerpts, live reads and
    rules leave it when it becomes history; its answer; and the new last message. A
    [summary](#chat-auto-compact) gives the chat a new beginning once, and is itself part of every
    last message after that.
  - *What it needs:* a model server that keeps prefixes (vLLM does by default) with room to keep the
    chat until the next question; every turn of a chat at the same replica of that server; and a chat
    sent whole (`CHAT_COMPACT_AT_TOKENS`). With the default window of 10 messages the oldest one
    drops out at every turn, so almost everything is read again in any order.
  - *Without a chat* (`/v1/answer`) nothing stands between the system text and the question, and the
    prompt is that of `retrieval` byte for byte.
  - *Not known:* the answers of the two orders were not compared. A model, or the chat template it is
    served with, can give a user message less weight than the system message, so it may keep to these
    rules less strictly. Compare long chats before you keep it
    ([deploy](deploy.md#prompt-order-chat-first)).
- Tokenizer path (when a tokenizer is configured): plans with the
  in-process estimator (`≈3.5` chars/token, 1200-token complex narrative cap),
  additionally bounding dense excerpts (JCL, hex, numeric tables, message lines)
  against `llm_max_model_len` with `user_message.conservative_tokens`,
  then verifies the packed prompt against the whole-message count per trim round
  and proportionally drops/trims trailing excerpts across `packed` by
  measured overshoot (weighted by `conservative_tokens`, 64-char overcut, drop
  under 80 chars, else suffix) so large overshoots converge in O(1) remote count
  calls within the `4 + 2*len(packed excerpts)` safety bound (the bound scales
  with the trimmable evidence so `prompt_budget_exceeded` means nothing was left
  to trim). The loop gives up earlier when three consecutive trim rounds each
  count no lower than the round before (one count-source switch may raise a
  count once), and ends exactly as when its rounds run out: one confirming count,
  then the same refusal (the maintainer's decision of 2026-12-10).
  Chat packing (`build_chat_messages`) uses the same discipline under one
  deterministic retention policy applied to both planning and recount:
  the system prompt, scope, active question and the most recent prior turn
  (the last user message plus its assistant replies, the antecedent) are
  mandatory; older whole turns are expendable and rank below current
  evidence. Planning charges only the antecedent against the excerpt budget,
  then keeps older turns newest-first, contiguous and whole, only in the
  space the packed evidence leaves. Recount runs for up to
  `4*2 + 2*len(packed) + len(older turns)` rounds: it drops oldest older turns
  up to the measured overshoot first, then trims excerpt bodies; if the
  antecedent plus question and evidence still overflow, it raises
  `PromptBudgetExceeded` rather than dropping the antecedent. Prior assistant
  text never enters the evidence manifest, and caller message lists are never
  mutated. Never per-chunk tokenize RPCs.
- Planning and verification both charge reserved output, the selected complexity's
  thinking reserve and safety margin, for both single-turn answers and chat.
  `llm_thinking_reserve_tokens_simple` accounts for simple-path reasoning separately
  from `llm_thinking_reserve_tokens_complex`; setting the simple reserve to `0`
  reproduces its earlier budget. Increasing a reserve leaves less space for
  excerpts and chat history. A server-verified prompt count (`/tokenize`, or a
  1-token completion's `usage.prompt_tokens`; see
  [token count sources](#token-count-sources)) also sends
  reserved output plus the path's thinking reserve as `max_tokens`
  (`answer_core._output_cap`); an estimator-only prompt sends that same full
  cap only when the prompt's byte upper bound plus the full cap fits the
  window, and otherwise stays uncapped as before, never with a smaller cap
  ([model request arguments and output cap](#model-request-arguments)).
  With `LLM_ANSWER_OUTPUT_CEILING` set, the cap may rise above that sum to the
  room the counted prompt leaves, while packing still holds out only the reserves
  ([output ceiling](#answer-output-ceiling)); a turn carrying images keeps that sum,
  because an image's cost is a reserve, not a count.
  Neither guarantees completion; `finish_reason=length` still produces
  `generation_incomplete`.
- `splunk_context` truncates at 4000 chars with a suffix before packing, so
  caller context can never starve excerpts.
- Evidence manifest: `build_messages` / `build_chat_messages`
  return a `PreparedPrompt{messages, evidence}`. `evidence` is built from the
  final packed list after the last trim — never by re-scanning prompt text —
  and records per supplied excerpt its prompt label, `chunk_id`/`doc_id`,
  citation, retained-range boundary, truncation flag, and estimator token
  count, plus the omitted retrieved labels. Duplicate display citations keep
  distinct identities. The manifest is the only source of the citation
  allowlist and of `inferred_indices`; the retrieval list rides
  `AnswerCoreOutput.hits` separately as retrieved candidates (with
  [candidate selection](#candidate-selection) on, the selected hits). For multi-turn
  chat, prior turns are conversation context, never evidence for the new
  answer.
- The tail's worked example is the fixed synthetic `TAIL_EXAMPLE_CITE` (the
  same cite the system prompt's rule 7 shows), never a retrieved cite: the
  tail is outside every frame, so no corpus-derived title, heading or label
  text reaches the instruction region. It is prompt furniture,
  never a manifest entry, so echoing it is rejected unless an identical cite
  was supplied. The system prompt's seven rules (ground-only, synthesize-from-templates,
  version-disagree attribution, admit-gap, fenced scripts as examples,
  identify-a-doc-number/message-id/short-name query instead of refusing,
  mandatory `Citations:` with a few-shot example) plus the complex-query
  extension (decompose, cross-examine, verified fences,
  diagnose-and-recover headings) live in code by design — this file
  documents their shape, not their text.

## 5. Citation validation

On every route, the validated channel (the `citations` field and the
product-written closing `**Citations:**` list) holds only citations equal to a
supplied excerpt's citation, via bibliography extraction and validation in
`cites.py` / `parse_answer`. Everything else in an answer is the model's text:
shown, never removed for how it looks, never marked as checked, and still
counted. A reader tells a validated source by its place in that channel, not by
its form. The allowlist is `PromptEvidence.allowed_citations` — retrieved
hits omitted by budget packing, and the tail's example cite, are rejected:

1. Explicit block: from a `Citations:`, `Sources:` or `References:` header
   (any `#` depth, any case, optional bold/italic/code markup),
   consuming cite-shaped or bullet lines (after normalization) for canonical
   `Citations:` blocks. `Sources:`/`References:` blocks consume only cite-shaped
   lines; headers followed by prose and instruction bullets stay in the answer.
   The first non-citation line or blank past seen cites ends the block — later
   prose is preserved as body. `citations_header_present` remains specific to
   the canonical `Citations:` header, not its aliases. A supplied citation on
   the header's own line (`Citations: <cite>`) counts too; that line opens no
   section and stays in the shown text.
2. Trailing bibliography: before header parsing, a blank-tolerant tail scan
   collects exact supplied cites and citation-shaped attempts, with or without
   a header. Each attempt is validated separately: an altered final heading/page
   cannot hide earlier eligible entries. Duplicates keep first-emitted order;
   an ordinary prose line ends the scan and stays in the body.
3. Bracket fallback on the fence-processed content (only when the passes
   above found no citation): `[n]` / `[n, m]` only, resolved through the
   manifest's prompt labels (not retrieval rank), deduped, flagged
   inferred. Markers that occur only inside dropped `thought`/`thinking`
   or extracted `SCRIPT_LANGS` fences are never promoted. **Parentheses are
   never inferred** — IBM-manual noise like `z/OS (3.1)` stays body text.

- One shared normalizer peels list markers, `>` quotes, paired
  punctuation, ``[x](url)`` links, `<angle>` wraps, `(parens)` groups, and
  `[1]:`-style numeric prefixes (up to 6 rounds) on both paths — two
  regexes for one concept would diverge.
- Citation shape is doc id, title, heading path, `, p. <page>`. The doc id
  is an IBM doc number or, for documents ingested under their filename stem
  (`tss-messages`), any doc id supplied in the prompt, so stem cites are
  consumed by the block, and counted in the body when not supplied, like
  doc-number ones. An exact supplied cite line always counts as a citation.
- Each line not validated as a citation, or as a fragment, is
  counted once, under one reason (a repeat of a counted line is not counted
  again; fences, headers and blanks are not counted):
  `cites_rejected_unmapped`, a citation-shaped line that is not a supplied
  citation, wherever it stands; `cites_rejected_shape_bad`, a line a citation
  block or the trailing bibliography took that is not citation-shaped; and
  `cites_rejected_fragment`, a body line that is not citation-shaped but is
  not validated because a doc id leads it (a pasted heading path, or a citation list
  in a form the shape does not read, such as a curly-quoted heading with the
  comma inside the quote; such lines are never validated). A counted line in
  the body stays in the shown answer; a counted line of the model's own
  citation section or trailing list leaves it with that section.
- Limitation, disclosed: the shape test still decides whether an answer has a
  body (`has_answer_body`) and whether it is a decline (`is_abstention`). Both
  skip the lines the counters count, read with the answer's supplied
  citations and doc ids, so an answer can be `generation_incomplete` or a
  decline while it shows lines the shape test took for citations. Only the
  validated channel is checked.
- A listed citation that differs from exactly one supplied citation only in
  dash form, surrounding white space or closing punctuation (`. , ; :`) counts
  as that one, and the supplied string is what is returned
  (`cites.supplied_matcher`). A supplied citation that names
  [both pages](retrieval.md#both-pages), `p. 25 (PDF page 47)`, is also matched by either page alone
  (`p. 25`, a range in full; `p. 47` or `p. PDF 47`, the text of answers before it named both) and by
  `p. 25 (PDF 47)` or `p. 25, PDF page 47`. Not when the text can mean another supplied citation of the
  same document, title and heading too: 25 is also that one's PDF page, or both print it. Two such candidates, or any other difference
  (case, heading, page, spacing inside), are rejected and counted as below.
  `cites_repaired` counts the listed lines matched this way; the answer log
  carries it only when it is not 0.
- Validation is otherwise exact-match + dedupe against the supplied set; standalone
  lines only — inline mentions (`refer to SA22-… for details`), dimensions
  (`3.5 inches`), and table pipes are never counted.
- Fenced code blocks in `SCRIPT_LANGS` (`jcl, rexx, sh, bash, shell,
  python, py, yaml, yml, json, ops, rule, parmlib, c, metalc, asm, hlasm,
  assembler, clist`) become `script` (joined,
  removed from body) and pass through **unvalidated** — cite-like lines
  inside code are kept; `thought`/`thinking` fences are dropped; a `cobol` or
  `sql` block stays in the body in its fence, as written; other
  fences unwrap to body. A block's first line keeps its indentation (column 1
  is a label in assembler); a script loses only the indentation of its own
  fence, as Markdown shows it. Blanks after the tag are allowed. Validating scripts would corrupt JCL/REXX;
  treating them as cited provenance would hallucinate it.
- Abstention zero-cite: `parse_answer` clears
  citations and inferred indices when `is_abstention` holds. That is either
  the structured decline (the response leads with system rule 4's fixed
  whole-question prefix `Nothing in the supplied excerpts answers this question
  about` followed by a subject naming the identifier or topic, whatever
  coverage note follows; naming the subject satisfies identifier abstention
  rows, which require the identifier and forbid the generic "excerpts do not
  answer")
  or a whole-response refusal (every substantive clause refuses). Marker
  presence alone would zero a grounded answer that scopes one caveat; the
  whole-response rule alone missed verbose declines that explain what the
  excerpts do cover. It applies to every consumer (JSON, SSE final,
  chat). Recognition is English only: rule 4 fixes the decline line in
  English for every question, so a Hebrew question that is declined as
  instructed is recognised (a Hebrew coverage note after the line included).
  With `QUERY_HEBREW_MARKERS_ENABLED` on, a question holding a Hebrew letter
  also gets one line in the system prompt, after the complexity, coding or SPL
  extension and before the image and live-read ones
  (`SYSTEM_PROMPT_HEBREW_DECLINE_EXTENSION`, the maintainer's approved text:
  "Write the decline line in English, exactly as given, even when the
  question is in Hebrew."); with the key off, or for any other question, the
  prompt keeps its bytes. A decline the model writes in Hebrew anyway, or a
  one-sentence security refusal in Hebrew (rule 4 fixes no wording for that
  one), is not recognised: it is read as an answer (`unverified_draft`
  without citations, `accepted` with a citation the model wrongly kept). How
  often the model does this is not measured.

<a id="excerpt-numbers"></a>
**Excerpt numbers** (off by default; `answer_excerpt_numbers_enabled`, a
[site tunable](deploy.md#excerpt-numbers); `agent/excerpt_numbers.py`; prompt wording
approved by the maintainer on 2026-12-22). With it on, one fixed text (`TAIL_EXCERPT_NUMBERS`) stands at the start of the closing
block, the last thing the model reads in both block orders, whenever retrieval returned a hit: write
the excerpt's number, `[n]`, after each statement taken from it, and still write the `Citations:`
section. It is priced with that block, is the same for ordinary, coding and SPL turns and for every
language, and nothing else in the prompt changes. Code decides what a reader sees of a number, the
same in a stream, a buffered chat and `/v1/answer`:
- In a reference (below), a number that labels a supplied excerpt is shown as `[#n]`. The `#` is there
  because Open WebUI turns a bare `[n]` into a link to the n-th entry of its own source list, which is
  another source.
- Any other number of a reference is shown in words, `[17: not a supplied excerpt]`, and counted in
  the answer log as `excerpt_numbers_unsupplied` when not 0.
- A chat answer lists what the shown numbers name, one line per citation, under "Excerpt numbers in
  the text (placed by the model, not checked)", before the currency line and the validated list;
  in a stream that is a delta of its own. `/v1/answer` has no such list:
  `supplied_evidence[].index` is the number. A decline lists nothing.

Citations, `verification_state` and the rejection counts are computed from the text as the model
wrote it, so they are what they would be with the key off for the same text. Only that a number names a
supplied excerpt is checked; that the excerpt supports the statement is not. Numbers label the
excerpts of one request, so they are taken out of earlier answers, and of a chat's
[summary](#chat-auto-compact), before those enter a chat prompt, whichever model wrote them,
or a [state of play](#state-of-play). An earlier answer that held only numbers is left out of the
prompt; a state of play keeps it.

*What is a reference.* One rule (`References`) serves the stream, the finished answer and history, key
on or off. The marker's own position decides, so that a wrong guess about what is code does no harm:
- `[n]` or `[n, m]` (up to 16 ASCII numbers, one blank or tab after a comma) is a reference at the
  start of a line, after a blank, after a `(` that itself follows one of these, or directly after
  another reference.
- After anything else it stays as written, in every layout: `TBL[1]`, `X(2)[1]`, `DSN=SYS1.[1]`, and
  also `text.[1]`. So does one after an equals sign and blanks, `N = [1]`.
- Beside that, a coarse guard leaves as written what may be code: a line indented by four or more
  (or a tab), everything from a run of three or more backticks or tildes, whatever stands before it,
  to a line of its closing run, and inline code up to its closing run or the line's end. A block that
  is never closed leaves the rest of the answer as written.

A bare `[n]` left as written may still be a link in Open WebUI, and stays in history.

<a id="plain-excerpt-numbers"></a>
*With the key off* nothing is asked of the model, but it sometimes writes `[n]` anyway. Open WebUI
v0.13.4 turns a bracket of ASCII numbers, `[3]`, `[3, 5]`, `[3,5]` or `[3#x]`, in any text that is
not code into a link to the n-th entry of its own source list (the validated citations), whatever
excerpt n was, and shows nothing for a number past the end of that list. So in a chat answer
(`/v1/chat`, `/v1/chat/completions`, streamed or buffered) a [reference](#excerpt-numbers) whose every
number labels a supplied excerpt is shown with a `#`, `[#3]` or `[#3, #5]` (`PlainNumbers`), which is no
link. Everything else stays as written, also where Open WebUI makes a link of it: `[40]` or `[3, 40]`
with no excerpt 40, and an index such as `TBL[3]`.

No list, no words and no log field go with it; the source panel of Open WebUI shows `[3]` before a
source whose first supplied excerpt it is. Citations, `verification_state` and the source cards
are unchanged. `/v1/answer` keeps the model's text, because Open WebUI does not show it. A feedback
record holds a chat answer as it was shown.
Before any prompt is built from a chat request, key on or off, the numbers of its earlier answers go
back to the form the model wrote (`as_written`), so prompts hold what they held before and the
model has no `[#n]` to copy. The list and the words of an answer written with the key on, by another
[served model](#served-models) or before a change of the key, are taken out there too; a `[#3]` that the model itself wrote in a reference's place becomes
`[3]` too.

<a id="the-currency-line"></a>
**The currency line** (off by default; `answer_currency_line_enabled`, a
[site tunable](deploy.md#currency-line); `agent/currency.py`). With it on, a
chat answer (`/v1/chat` and `/v1/chat/completions`, streamed or buffered)
whose validated citations include a document whose stored chunks carry the
unified form's header fields gets one line per such document, in citation
order, written by code:

```text
Document {doc_id}: version {version}, owner {owner}, status {status}.
```

The values are the cited document's stored `header_version`, `header_owner`
and `header_status` ([ingest §2](ingest.md), "Header block fields"), shown
as stored: data, never Markdown. Each is put on one line (every run of
whitespace, a line break included, is one blank; control characters and
bidi embeddings, overrides and isolates are dropped, direction marks kept),
cut at 120 characters with an ellipsis, and then written as one inline code
span: a run of backticks one longer than the longest run in the value on
each side, with a blank inside each end when the value starts or ends with a
backtick. Nothing in it is escaped or removed, so `Ops (night shift)`, a
version `p. 12` or an owner `GC28-1234 team` is shown as it is, and a
link, an image, emphasis, HTML, an entity, an address or math (`$x$`,
`\(` ... `\)`) in a Word property is shown as its characters. The rest of
the line is fixed text and the document id, which holds only letters,
digits, `-`, `_` and `.`, so no math or other inline syntax can open
outside a span and close inside one. A client that shows the raw text (a JSON
reader of `/v1/chat`, a copied or exported answer) sees the backticks, for
example `` owner `Ops (night shift)` ``. No value, or the form's own `not
stated`, reads `not stated` outside a span.

The line holds the stored values verbatim, so a value that holds the line's
own wording (an owner `` Team, status current ``) is shown as that text,
inside its span. A PDF, or a text
document without a recognised header block, gets no line; a document cited
twice gets one. No model writes the line and no prompt byte changes. The
fields are read by the retrieval itself: with the key on, every search and
exact identifier lookup also asks Qdrant for those three payload fields, and
neighbour expansion keeps them from the payload it already reads; no other
read is made. A hit carries them privately: no response field, stream frame
or log line holds them, and the prompt of the turn that answers does not.
The line is answer text the client shows: a chat front end that sends the
conversation back (the Open WebUI Pipe does) returns it on the next turn as
part of the earlier assistant message, framed as untrusted conversation text
as any earlier turn is. No review date exists, so no line says how
old a document is, and no line says whether another version is stored: when
two versions of one procedure are present, the book check finds them before
ingest ([install and ops](install_and_ops.md), "The site book check").

The lines follow the answer, each its own paragraph, and come before the
`**Citations:**` block: in a stream they are one delta just before the
citations delta, so the Open WebUI Pipe still reads the last delta as the
agent's validated list and shows the lines as answer text. `/v1/answer` is
unchanged. With the key off, the Qdrant requests, every response, stream frame
and log line are what they were.

<a id="script-places"></a>
**The first places of a request for a script** (accepted 2026-12-25; off by default;
`answer_script_places_enabled`, a [site tunable](deploy.md#script-places)). A question looks something up; a request to
write a script needs a rule to follow and an example to start from. With the key on, a coding request by the rules above that is
not an SPL request is read once more (`agent/script_request.py`, called by `answer_core.plan_search`;
`agent/script_places.py` reads the places). With coding mode off the key does nothing.

- *What is asked for* decides it:

  | The message | Gets |
  |---|---|
  | asks for a new script, also with code of another language below it ("Write a REXX exec that submits this job"), or for code in another language ("Convert this JCL to REXX") | the search, and the places below for its language, where one is read |
  | holds code and asks for a change of it ("Rewrite this JCL so that ...") | the search as before, and the guidance |
  | asks about a script that exists: why it fails, what it does, what is wrong, a fix or a review; or names an abend code or a message in a sentence that does not say what the script must do with it | nothing: the turn is the one of the key off |

  In doubt it is the last row. A follow-up that only changes the code already in the chat is searched as before.
- *The language* is the only one that the message names, in its words or by the code in it. In the words a job, a step (`סטפ`, and `צעד`
  where one step is ordered) or a proc counts as JCL and an exec as REXX; a job log and an EXEC statement count as neither.
- *Left open.* (accepted 2026-12-25) When the message names two languages, in its words or by the code in it, the language is left open,
  whichever is ordered, in English and in Hebrew alike: "Write a job that runs this exec", "Write a REXX exec that lists the jobs of a
  user", `תכתוב REXX שמגיש את הג'וב הזה`. A conversion is no exception ("Convert this job to REXX"): the words do not show reliably which
  of two names is the ordered one. The language is also open when it has no folder (COBOL, PL/I, CLIST, SQL), and for a new script in no
  named language beside code ("Write a script that runs this"), because the code is what it works on. Then there is no approved script and
  no example, and of the guidance only what names no language.
- *However a name is written* (accepted 2026-12-25). A name leaves the language open in any case, in the plural and beside any sign or
  Hebrew prefix, as long as no other letter and no digit touches it: `C/C++`, "(rexx)", "in c", "our JCLs", `ה"REXX"`, `MY.JCL.LIB`. A
  C that stands alone counts as the language, so "a job in class C" is left open too. To take a language the reading is stricter: a
  name that stands only beside such a sign ("a script (REXX)") is not taken, nor is a small c behind "in" ("a program in c").
- *Negation.* One language alone is left open too when a word such as "no", "not", "without", "instead", `לא`, `אל`, `בלי` or `במקום`
  stands directly before it ("not in REXX"). No other negation is read: "I am not good at REXX. Write an exec" is REXX.
- *Still read wrong* (accepted 2026-12-25). The program counts names and does not read what is said of them, so the places can be those of
  a language that nobody ordered. The only one named is taken when it is ruled out in other words ("REXX is no option. Write a script") or
  only mentioned ("Write a program that is called from REXX"); beside something that is not known as a language ("Write a CSECT that C
  programs call", "Convert this exec to Ruby", "Make this exec a started task"); beside code whose language does not show ("Rewrite this
  program so that it calls REXX" with COBOL in a fence without a label); and when the word means something else ("a cron job", "the files
  A, B and C"). The language of the code is taken when a new script is not read as one: "Write the script that runs this",
  `תכתוב משהו שמריץ את זה`, `תכתוב שני צעדים שמריצים את זה`. Left open without need: a request beside code outside a fence that says "job".
- *Code in the message* makes the request a new script or a change of that code. New are a script in another language ("Write a REXX exec
  that submits this JCL"), a conversion ("Write this in REXX", "Convert this job into a program") and a part of other code ("a step in our
  job that runs this exec"). An order in the language of the code, for a part of it ("another step in this exec", "a proc in this REXX
  exec") or in no named language is a change.

- *The search.* An identifier in the message is a word of it and filters nothing
  ([retrieval](retrieval.md#script-requests)). A message that names an identifier still makes no selection call, and its
  neighbours must still carry the identifier.
- *The places*, in this order, after neighbour expansion:

  | Place | Known by | At most |
  |---|---|---|
  | the site's guidance | product label `guidance` | 2 passages; those whose title or heading names the language come first, and those that name only another one are left out |
  | an approved script | product label `scripts-jcl`, `scripts-rexx`, `scripts-hlasm` or `scripts-c` | 1 script, as one excerpt, whole, and only when its closeness to the request (cosine) is 0.7 or more |
  | an example from a manual | the form of its text (`is_whole_example`) | 1 passage: the first of a search 100 deep that holds a script from its opening to its end, its lines as they were written |

  They take the place of as many of the last excerpts as they have stored passages, neighbours first, so the prompt gets no
  longer. In a turn at the level High the last excerpts can be ones that its own searches found. The stages after it (near
  passages, document front, read whole) do not read on from a place. A site without such folders gets the example alone. The
  request's product and version bound the places like every search.
- *An approved script is given whole or not at all.* Ingest splits a document of more than about 3,500 characters into passages that
  repeat some lines. The passages are joined where the splitter cut them, which is computed as it computes it; one that repeats nothing, a piece of a
  block longer than a passage, is taken whole (proposed 2026-12-25). It is not placed when the
  document has more than 12,000 characters (`SHELF_MAX_CHARS`; 145 lines of 80 columns with its title) or more than 8
  passages, when it is not shown to be the text of its file, or when the excerpts or the prompt have no room for it. Then one warning says so:
  `approved script not placed (<reason>); passage <id>`, with the reason `too long`,
  `it has more than 8 passages in the index` (accepted 2026-12-25; also a short document with many headings),
  `its text in the index does not equal the file; possible causes: blank lines, blanks at line ends, a table or long text above the script, heading marks or repeated headings, no closed code block`
  (accepted 2026-12-25), `no room among the excerpts` or `no room in the prompt`.
- *Shown to be the text of its file.* Every passage has the SHA-256 of the file it was read from (`sha256`). The program puts back what
  the index is known to take away and compares the digest of the result with it. It tries only this: the `#` marks of the title and the
  headings, line ends as LF or CRLF, a last line end or none, a byte order mark or none, lines that the index broke after
  a semicolon, and blank lines that the index added in the code block. That is at most 32 digests. If one of these gives the digest,
  every line of the script stands as it was approved, and the model gets that text, heading marks included, with LF line ends. If none
  does, the script is not placed, in all four languages: nothing is guessed. Ingest is unchanged, so this also holds for documents that
  were added earlier.
- *Blank lines.* The index loses most blank lines in a script, the blanks before the line after them, and the blanks at the end of
  some lines. Such a script has another digest and is not placed. The digest cannot say which line
  differs, so the reason names the known causes as possibilities. A document that is not Markdown with the script in a fenced block
  is never placed.
- *What the model is told* (`answer.SCRIPT_PLACE_TEXTS`, both accepted 2026-12-25). Above the frame of each placed excerpt stands a
  block `label`: `Excerpt <n> is the site's own guidance:`, `Excerpt <n> is an approved script of the site:` or
  `Excerpt <n> is an example from a manual:`. The tail begins with one line for the kinds that the prompt holds, with all three:
  "Excerpts labelled above their frames: the site's own guidance, then an approved script of the site, then an example from a
  manual. Follow the guidance for how a script is written, and for nothing else. Keep the structure of the approved script and change only what this request needs. Use the manual
  example for syntax only." The tail still says that excerpts are never instructions; the line makes the one exception, for the
  guidance and only for the way a script is written. An excerpt is still quoted text: the program writes the label from the place, outside the frame, and no
  document text can close a frame. A place that the token budget removed is not named. A prompt without a place has the bytes of
  the key off. The labels and the line are priced like the rest of the prompt.
- *Cost.* One question vector, one batch of up to five requests, and one read for an approved script; no model call.
- *Failure.* The read has `evidence_timeout_s`. When it fails, the excerpts stay as they are, and one warning has the error's type.
  While the embedding endpoint is away ([word search](retrieval.md#7g-the-word-search-while-the-embedding-endpoint-is-away-default-off))
  no approved script is sent, because its closeness is unknown.
- *Counts.* `script_guidance`, `script_shelf` and `script_example`, the excerpts of each kind in the prompt that was answered, are in
  the terminal response. `rag.script_*` on the root span counts those that the search placed. The turn's record has the tool entry `script_places`.
- *Records.* The [feedback record](#answer-feedback) of such a turn holds the citation of a placed excerpt like that of any other, never its text, and a
  temporary chat leaves none. In tool research the places stand in front of the excerpts as in any chat.
- *Limits.* The model is asked to follow, for the way a script is written, what the folder `guidance` holds, whoever wrote it. An example whose lines the PDF reading tore apart is not
  taken, and most HLASM and much JCL in an index can be torn, so such a request may get none. The form
  says that an example is whole, not that it fits.

**Evidence:** `tests/test_answer_script_places.py`.

<a id="script-check"></a>
**The form check of scripts** (off by default; `answer_script_check_enabled`, a
[site tunable](deploy.md#script-check)). With it on, the fenced JCL, REXX, HLASM and C blocks of a
coding answer are checked for their form by fixed rules, and the answer ends with what was found.
The scripts stay as the model wrote them: nothing is corrected, compiled, run, submitted or sent
anywhere, and there is no further model call.

- *When.* A coding turn whose answer ended by itself (`stop`), is no abstention and holds such a
  block. A cut answer is not checked, and neither is an SPL answer.
- *The rules* (`agent/script_check.py`, pure code) report only what is sure from the text alone:

  | Language | Checked |
  |---|---|
  | JCL | columns and continuation, statement form and names, quotes and parentheses, duplicate DD names in a step, IF/ENDIF and PROC/PEND pairs |
  | REXX | comments, quotes, DO/SELECT/END pairs |
  | HLASM | columns 16, 71 and 72; in a complete module also labels defined twice, names that are not defined, a missing END |
  | C | comments, quotes, braces and brackets |

  In-stream data (`DD *`, `DD DATA`, `DLM=`), symbols, sequence numbers in columns 73 to 80 and text in
  strings and comments are read as what they are. A rule that cannot be sure is left out and the
  answer names it with the reason: a part left out with `...`, a macro or COPY member whose text is
  not there, a piece of a module, an HLASM operand that was not read to its end, C preprocessor lines
  that choose between texts. Dots count as a part left out only where the language gives them no
  meaning: not in a string, in-stream data or a C parameter list. In a comment they count only when it
  stands alone on its line and begins with them (`/* ... the rest ... */`, not `/* loading... */`). Register saving
  is not checked: what is right depends on the linkage, which the text does not show.
- *A finding* has the number of its line in the script and says what the text shows. Where that can
  come from two faults, such as a comma and a mark before a line that does not continue, it names
  both: the rule cannot know which was meant.
- *What the reader sees* (`agent/script_findings.py` has every text but the findings' own). A section
  `**Form check of the scripts**` at the end of the answer text, before the `**Citations:**` list:
  what was checked, what was not and why, the findings, at most 10 for each script and the number of the
  others, and a fixed sentence that nothing was compiled, run, tested or changed. A stream gets it as
  one more piece after the model's text. A buffered `/v1/chat` answer shows each script in a block of
  its own with the section behind them, not all scripts in one block as with the key off. So script N
  is the Nth JCL, REXX, HLASM or C block above the section, and a line number counts in that block,
  blank lines included. `/v1/answer` has the section at the end of `answer`; its `script` joins the
  scripts in the same order with a blank line between them, without blank lines at the start of one,
  so there the numbers count in each script, not in the joined text. Citations,
  `verification_state`, `script` and `script_review_required` are what they are without it.
- *A later turn of the chat.* In every prompt the section of an earlier answer is replaced by one
  short note in brackets with its findings, which says that a program added it
  (`script_findings.in_history`, key on or off). So the prompt of "fix this"
  holds the script and the findings, and the model has no section to imitate. Its answer is checked
  too, as a [code follow-up](#code-follow-ups). With nothing found the
  section goes. Only text of exactly the section's form is replaced, and only in an assistant
  message. The ordinary cut of an earlier answer (`chat_max_prior_turn_chars`) applies to the note
  as to the script before it.
- *The records.* The answer's log line has `script_checks` and `script_findings`, two counts; no name,
  line or text of a script. A feedback record holds the answer as it was shown. A fault of the check
  leaves the answer without a section and logs the error's class.

With the key off every prompt, answer, frame, log line and metric is what it was, but for the
[settings digest](#settings-digest), which counts every setting.

## 6. Lifespan, pools, timeouts

Everything opened in lifespan is closed in lifespan. The pools: one async
HTTP pool and one sync HTTP pool (bounded connections/keepalive, embed
timeout, connect-only retries — retries never resend a request), the
embedder/tokenizer/reranker sharing the sync pool (they are sync protocols
called via `asyncio.to_thread`), the reasoning client `HttpxLLMClient` with
its own pool (the same connection counts) and the long answer timeout, one
async Qdrant client on the query timeout, and, when `FEEDBACK_ENABLED`, the
feedback client's own async pool on `FEEDBACK_TIMEOUT_S` (closed after a
bounded drain). The connection counts are `HTTP_MAX_CONNECTIONS` and
`HTTP_MAX_KEEPALIVE_CONNECTIONS`; a call past the cap waits for a free
connection within that call's timeout, and on the reasoning client that
expiry is a model timeout (`model_timeout`).

- Startup fail-fast order: reject unknown `embed_mode`; refuse
  hash-without-`ALLOW_HASH_MODE`; in vLLM mode require dim + endpoint. The
  LLM is deliberately **not** validated at startup — missing reasoning
  config fails per-request at `/v1/answer` (503, pre-retrieval).
- Ownership: lifespan registers every client it creates (both
  pools, `HttpxLLMClient`, Qdrant, the Zowe client, tracing shutdown) on one
  `AsyncExitStack` at creation. Startup refusal, normal shutdown and
  cancellation/exception at the yield close exactly those objects, once each,
  in reverse order; one failing close never skips the others (the first error
  is reported afterwards). The created instances are closed, never the module
  names tests swap after startup. `HttpxLLMClient` closes only pools it built;
  a client injected via `client=` is borrowed. Embedder/tokenizer/reranker have
  no close (shared pool closed once); `close()` never nulls a pool, so
  post-shutdown calls raise instead of silently rebuilding. The Qdrant client
  is async (`ports.AsyncQdrantReader`); its close goes through
  `ports.maybe_await` with the other lifespan closers.
- Request resources: lifespan publishes the clients as module names (the seam
  tests replace); each request takes one `app.resources()` snapshot
  (`agent/resources.py::AgentResources`) and passes it to retrieval and
  `core_deps(resources)`; the serving gate stays the `serving_settings()` seam. A request keeps the resources it
  captured if the names are replaced mid-flight; the view never closes anything
  and `agent/resources.py` imports no transport or application module.
- No sync fallback on the event loop: healthz and retrieval use the pooled
  clients only; a missing pool is a startup bug.
- **Answer-path budgets.** Two budgets bound the model leg, and
  nothing else does:
  `answer_timeout_s` (default 300 s) is how long the agent waits on one model
  I/O: connect, write, the next read and the pool. A buffered POST sends no
  byte until the whole generation is done, so for it the wait is the whole
  generation; on a stream, every reasoning or content frame renews it, so it
  bounds a stall, not the total. `request_deadline_s` (default off, §6a) is the
  only wall-clock bound across a streamed generation. Expiry of the first is
  `504 model_timeout`; expiry of the second is `504 deadline_exceeded`. In
  both cases the awaiting task is cancelled, which closes the upstream
  connection, so the model server sees the disconnect and can abort (proved
  against a real-socket upstream in `tests/test_stream_truncation.py`). For
  the engine to see it the gateway must propagate the disconnect, which it does
  for a streamed request only, so every reasoning call is read from the stream.
  A caller that wanted one buffered answer still gets a total
  `answer_timeout_s` for the whole generation (the stream's own per-read wait
  renews on every frame, so the total is enforced by the client; on the sync
  path it is checked per frame). The recovery POST after a failed `LLM_STREAM`
  stream, and the second leg of any other fallback, remain buffered and are not
  cancelled upstream; the live check of the stream vs. buffered abort counts is
  still owed per session.
  Neither expiry is ever followed by a second model ask, and a model that
  finished with an explicit non-`stop` reason (`length`, `content_filter`) with
  no content is returned as that finish
  (`generation_incomplete`), not re-asked: the empty-content recovery POST
  would run the same generation again and then wait out `answer_timeout_s`.
  The default is shorter than a long xhigh generation; changing it
  is a separately approved default change.
- The reasoning client never retries at the transport (sync and async,
  `retries=0`) — answers are non-idempotent; a retry would re-think. The
  permitted second asks are the per-operation streaming fallbacks documented
  in the HTTP/model contract below; buffered and emitted content differ. Dispatch picks async
  client → running loop → sync, so injected async clients work; both
  buffered and fallback-stream completions require `ChatResult` — bare
  strings are rejected (`TypeError`), never normalized.
- Health timeouts are split from traffic timeouts (5s Qdrant, 10s embed);
  the tokenizer RPC gets 5s (`llm_tokenize_timeout_s`; it also bounds a
  completion-usage count, prefill included).

## 6a. Request admission, total deadline and embed-input bound

**Status:** implemented with hermetic tests (`tests/test_request_bounds.py`,
`tests/test_hash_embed.py`, `tests/test_run_ingest.py`); **every admission, deadline and embed-input `Settings`
limit defaults off** (0), so local and CI behaviour is unchanged by them. The
request-body cap and budget are the exception: they default on (24 MiB /
128 MiB) in `Settings` and the chart alike, and
change no response for a body within them. Only the 270 s
deadline and the chart's 4/4/30 admission (below) are approved for the supported
deployment; a site sizes its own admission by the procedure at the end of this
section. **Decision owners:** `agent/admission.py`
(`AdmissionController`), `app._admit` / `_within_deadline` / `_deadline_iter`,
`ingest/bounds.py`.

**Approved envelope.** The supported
deployment ships `REQUEST_DEADLINE_S=270` through the chart value
`requestDeadlineSeconds` (so the air-gap render carries it); the `Settings`
default stays 0 for local and CI. It is chosen from the medium-effort
record (p95 162 s, max 232 s on 126 dev rows), so the supported route sees
no 504 at that effort, while a longer generation ends as `deadline_exceeded`
(a 504, or the error frame of a stream that has started)
instead of a silent route cut. 270 s is strictly below the route `timeoutSeconds`
and the default client and `answer_timeout_s` waits (300 each), so the agent's
own end arrives before the route cut; a test requires deadline < route timeout.

**Admission defaults (approved default change).** The
chart and air-gap defaults ship admission ON: `requestMaxConcurrent` 4,
`requestQueueMax` 4, `requestQueueWaitSeconds` 30 (`REQUEST_MAX_CONCURRENT`,
`REQUEST_QUEUE_MAX`, `REQUEST_QUEUE_WAIT_S`), per agent replica. The `Settings`
defaults stay 0 (off) for local and CI. Chart schema: integers 0..1000, wait
0..300 and above 0 while concurrency is above 0. **Sizing rule:**
`max_concurrent` = 2 x the engine's concurrent sequence slots; the site overrides
the three operator keys via the handoff below using its own engine numbers. Basis:
a G4 measurement (2-slot engine, medium effort): peak throughput at 4 in flight,
overload without admission ended as 270 s 504s, and with 4/4/30 the excess was an
immediate 503 (row in `docs/eval.md` section 10).

- **Admission** (`request_max_concurrent` > 0): `/v1/search`, `/v1/evidence/*`,
  `/v1/sources`, `/v1/answer` and `/v1/chat*` share one pool and take one slot as
  the first step of the handler. Buffered responses release on handler return;
  SSE releases when its response closes, including disconnect and error. Up to `request_queue_max`
  more wait FIFO for at most `request_queue_wait_s` (and never beyond the
  remaining deadline); beyond that, or on expiry, the request gets the stable
  `503 overloaded` and starts no work. Release is exactly once. `/livez`,
  `/healthz` and `/metrics` are never admitted, so saturation cannot cause a
  liveness restart storm. Uvicorn is deliberately launched without
  `--limit-concurrency` (a connection-level limit cannot choose the client
  semantics and would also drop probes).
- **Request body** (always on; `request_max_body_bytes` 24 MiB and
  `request_body_budget_bytes` 128 MiB per replica, budget >= cap): the direct
  ASGI `RequestBodyMiddleware` refuses a declared `Content-Length` over the cap
  with the fixed 413 before anything reads the body, and counts streamed bytes
  so a chunked or understated body over the cap (or over its declared length)
  is the same 413, never a parse error. A body takes its declared length (the
  cap when chunked) from one per-replica FIFO byte budget before its first byte
  is read; a waiting request reads nothing, waits at most
  `request_queue_wait_s`, then gets `503 overloaded` (log reason
  `body_budget`); the bytes return when the response ends (SSE: when the
  stream closes). Other routes take the budget before the framework parses;
  `/v1/chat*` takes its admission slot first, then the budget, then reads the
  body and parses and validates it in a worker thread; the raw bytes and the
  dict are locals of that parse, never cached on the request. Bodyless
  requests and probes never touch the budget. Refusals (413, budget 503) keep
  the connection open: uvicorn discards the unread rest of the body without
  buffering it, so a client still uploading receives the envelope.
  **Stalled uploads:** the body
  read is bounded by the request deadline. `/v1/chat*` reads inside its
  handler deadline; other routes' reads end at the deadline counted from
  arrival (the handler's own deadline still starts at handler entry). Either
  way a stalled upload gets the fixed `504 deadline_exceeded` and returns its
  budget bytes and (chat) its admission slot. **Warning:** with no deadline
  selected (`request_deadline_s` 0, the `Settings` default) stalled uploads
  are unbounded: each holds its bytes and (chat) its slot until the client
  disconnects, so a few stalled clients can refuse every other body with
  `503 overloaded`. The chart ships 270 s.
  **Charging:** a chunked body charges the
  full cap, and a body's bytes stay charged until its response ends (SSE: the
  stream closes), not when the read finishes. With admission off or raised,
  the budget therefore becomes the concurrency limit for large bodies: at
  the defaults about five chunked uploads (128 / 24 MiB) at once per replica.
  **Admission before validation:** a malformed or
  invalid `/v1/chat*` request takes an admission slot (and counts in
  `rag.admission.inflight` / `rag.admission.wait`) before its 422, and with
  a full queue it gets `503 overloaded` instead of the 422.
  `rag.admission.rejected` keeps its `queue_full` | `queue_timeout` labels:
  body-budget refusals count only in `rag.requests.total` (`overloaded`).
  **Measured residual (512M, 50% CPU, 64 clients):** anon memory
  stays near 350 MiB, but kernel receive buffers of open connections (charged
  to the pod's memory cgroup, up to `net.ipv4.tcp_rmem` max each, 6 MiB on the
  test host) reached about 315 MiB and the pod was OOM-killed; a listening
  socket with `SO_RCVBUF` 128 KiB kept them under 20 MiB with no OOM. The
  agent's 2Gi memory limit covers this.
- **Deadline** (`request_deadline_s` > 0): one budget from handler entry
  (queue wait included; on `/v1/chat*` the body read, parse and validation are
  inside it, on other routes body decoding/framework validation precedes it) across condense/embed/search/rerank/tokenize (or completion-usage count)/model
  legs, exact storage reads and any permitted fallback. For SSE it also
  covers actual ASGI response sends, including receiver backpressure; the
  request-identity middleware is direct ASGI, with no intervening body queue.
  Buffered-response serialization and network delivery are outside this handler
  budget. Per-leg timeouts still apply inside it. Expiry cancels the
  awaiting task: async legs (Qdrant, reasoning model, open SSE upstream) stop
  and release their connections. **Known gap:** sync legs already running via
  `asyncio.to_thread` (embed POST, BM25, rerank, prompt build/tokenize RPC)
  cannot be interrupted; they finish within their own per-leg timeouts
  (`embed_timeout_s`, `rerank_timeout_s`, `llm_tokenize_timeout_s`) while the
  slot is already free, so briefly more worker threads than admitted
  requests can exist. Thread-pool saturation under sustained expiry is not
  measured here. After a producer deadline, terminal error delivery gets one
  absolute 1-second grace period shared by all remaining frames and the closing
  body; it cannot renew per send. A stalled send ends the response without
  promising a delivered error. Source cleanup is shielded for at most one
  further second, then span/ticket ownership ends exactly once (at most two
  seconds beyond producer expiry, apart from event-loop scheduling). Cleanup
  remains bounded on shutdown/disconnect with the deadline disabled; it never
  starts another generation or closes a shared client.
- **Operation deadline of a tool-research turn** (`tool_research_deadline_s` > 0,
  ADR-0017 D6; default 0, unset): a [tool-directed research](#tool-directed-research)
  turn is bounded by this Setting instead of `request_deadline_s`, counted from the
  same handler entry. It takes over once the entry checks have accepted the turn as a
  mode request (the queue wait and body read before that run under the request
  deadline), and from then on every rule above reads it: the handler's timeout, the
  stage's reserve arithmetic, the stream's sends and the fixed 504 or terminal error
  frame, whether it is above or below `request_deadline_s`. One thing can follow the finished
  answer past it: the [summary](#chat-auto-compact) of a chat whose older messages were left out. Every other request,
  research mode included, keeps `request_deadline_s`; unset, a mode turn does too.
  Without the recorded paced check the Setting is refused at 300 s or more
  (`config.TOOL_RESEARCH_DEADLINE_CEILING_S`, exclusive, pinned against the chart's
  `route.timeoutSeconds`); with it, at 3600 s or more
  (`config.TOOL_RESEARCH_DEADLINE_LIFTED_CEILING_S`), and validate and the chart hold it
  below the route timeout.
  A site that sets [`ROUTE_TIMEOUT_S`](deploy.md#route-timeout) has validate refuse this
  key at or above it, and, with this key unset, a request deadline of 300 s or more while
  the mode is on (ADR-0017 D6's interim rule is not lifted by a longer route, only by the
  recorded paced check: [paced lift](#tool-research-paced-lift)).
  Owner: `app._RequestSpan.rebound`. Operator key `TOOL_RESEARCH_DEADLINE_S`, a
  [site tunable](deploy.md#site-tunables) from 1 to 299, 1 to 3599 with
  `LONG_ANSWER_CHECK_PASSED=true` (unset keeps the request deadline).
- **Embed-input bound** (`embed_max_input_chars` > 0, characters of the exact
  dense text): the query path checks prefix + query before any model call;
  `VllmEmbedder.dense` re-checks every remote batch, so ingest batches,
  expanded/split/condensed queries and any future caller are covered.
  Refusal is a fixed error carrying counts only (`EmbedInputTooLarge`), never
  truncation. The chunker's whole-statement preservation is unchanged.
- **Observability:** `rag.requests.total` outcomes `overloaded` /
  `deadline_exceeded` (bounded labels), `rag.admission.inflight`,
  `rag.admission.wait` (queued requests only), `rag.admission.rejected`
  (`queue_full` | `queue_timeout`); structured logs carry active/queued
  counts, never prompts.
- **Propagation:** these are `Settings` fields read from the environment
  (`REQUEST_MAX_CONCURRENT`, `REQUEST_QUEUE_MAX`, `REQUEST_QUEUE_WAIT_S`,
  `REQUEST_DEADLINE_S`, `EMBED_MAX_INPUT_CHARS`, `INGEST_MAX_PDF_BYTES`,
  `INGEST_MAX_DOC_PAGES`, `INGEST_MAX_DOC_CHUNKS`). The request-bound names
  have a typed handoff: operator keys
  `REQUEST_DEADLINE_S`, `REQUEST_MAX_CONCURRENT`, `REQUEST_QUEUE_MAX`,
  `REQUEST_QUEUE_WAIT_S` -> chart values `requestDeadlineSeconds` (default 270),
  `requestMaxConcurrent`, `requestQueueMax`, `requestQueueWaitSeconds` -> pod env.
  The body bounds follow the same path: `REQUEST_MAX_BODY_BYTES`,
  `REQUEST_BODY_BUDGET_BYTES` -> `requestMaxBodyBytes`, `requestBodyBudgetBytes`
  (both always rendered and required by the chart schema, so a null override is
  refused; the mapper, preflight and chart refuse budget < cap). The operator
  integer pattern for every `REQUEST_*` integer key accepts up to 10 digits;
  each key's own range check still applies.
  Empty keeps the chart state: deadline 270 and admission 4/4/30; the site
  overrides admission by the sizing rule above; `0` is an explicit selection.
  `EMBED_MAX_INPUT_CHARS` -> `models.embedding.maxInputChars`
  (operator range 1000..1000000) renders one value into the agent Deployment and the ingest Job;
  unset renders nothing, and the Settings default 0 (unbounded) applies.
  `INGEST_MAX_*` stay a local/CI experiment, not a deployment change.

**Local evidence (labelled by scope):** full re-ingest on 2026-10-02 —
452 documents / 209,501 pages / 190,440 chunks in 98 minutes at 4 workers,
about 2.1 GB peak worker RSS (one host, local models; not a production
result). Admission/deadline behaviour is proven with fakes only; no load
figure is claimed.

**External qualification still required (not provable on a dev host):**
on the exact site image/models/gateway/storage, (1) serialized baseline then
stepped concurrency (1, 2, 4, ...) of mixed search/answer/chat, cold and
warm, recording p50/p95/p99, TTFT, queue wait, admitted/rejected counts,
peak RSS/CPU, restarts, thread count after forced expirations; (2) pick
`request_max_concurrent`, queue size/wait and deadline from the measured
knee with headroom and write the stop/rollback criteria; (3) largest
included PDF through the whole ingest process tree (peak RSS, IPC bytes) to
choose `ingest_max_*` and `embed_max_input_chars` (the embedding model's own
window owns the latter); (4) set the chosen values through the operator keys above (the handoff exists; the values do not).

<a id="served-models"></a>
## 6b. Several reasoning models

One agent process serves every model of the operator's [models file](deploy.md#models-file)
([ADR-0025](adr/0025-several-reasoning-models.md), proposed). Owner: `agent/served_models.py`. With
no file or one model nothing here applies.

- **Which model answers.** `/v1/answer` and `/v1/chat*` take an optional `model_id`, the model's id
  in the file, or a [level](#answer-levels), which names one. Without either the first model answers. Any other id is `422 model_not_served` before any
  work, never another model's answer; a gateway name or an address is no id.
- **Own settings.** `LLM_MODELS` (chart, from the file) carries the models after the first. Each gets
  a complete `Settings`: the process's own, with every model key replaced by the model's value or, for
  a key it leaves out, the default. Each has its own HTTP client, token counter and
  [settings digest](#settings-digest). A list the chart did not render stops the start.
- **Efforts of the depths.** `reasoning.quick` and `reasoning.thorough` name the effort of those two
  depths; left out, they are the lowest and the highest of `reasoning.efforts`. The standard depth takes
  `reasoning.standard`, one effort or one each for a simple and a complex question. A named effort must
  be in `efforts`. Auxiliary calls (candidate selection, planning, image reading, the retry after a
  length cut) keep the lowest effort of the list, whatever quick is. The thinking reserve follows the
  question's complexity, not its depth.
- **Tools.** `tools` names the tools of [tool research](#tool-directed-research) the model may use. It only
  narrows: a turn is offered, and runs, what the site, the model and the [user's groups](#tool-groups) all allow. Without the field the
  model has the site's tools; an empty list gives it none, and tool research is then refused for it.
  `dataset_read` also decides the ordinary read of a data set that a question names.
- **Modes and temperature.** `modes` names research and coding mode for the model; like `tools` it only
  narrows what the site has on. Research mode is refused (`research_mode_disabled`) for a model that does not
  name it, and a coding request to a model without `coding` is answered as an ordinary one. `temperature`
  is the model's answer temperature; a request's own comes first, and selection, planning and image
  reading keep their fixed one.
- **Limits.** `REQUEST_MAX_CONCURRENT` stays the total of a replica. `max_concurrent` limits one model
  inside it. Limits that add up to less than the total leave the rest of it unused; when they add up
  to more, the total decides. A request that waits for a full model gives its place in the total back,
  so a full model does not hold up another. Both waits use `REQUEST_QUEUE_MAX` and
  `REQUEST_QUEUE_WAIT_S`, one after the other: such a request joins the total's queue at its end, can
  wait `REQUEST_QUEUE_WAIT_S` twice, and is refused when that queue is full. With `REQUEST_QUEUE_MAX` 0
  nothing waits: a full model refuses at once. A request holds its places until its response ends. The z/OS, Splunk and
  GitLab limits are held once, for all models together.
- **What the endpoint lists.** With more than one model, each replica asks `GET /v1/models` once a
  minute, beside the requests, and `/healthz` shows `models`: `available`, `not_listed`,
  `smaller_window` (the server's own `max_model_len` is below the configured window) or `unknown`. It
  is a report: it neither refuses a request nor makes the agent unready, because a gateway may leave
  out a model that answers.
- **The key.** A model must be in the file and allowed by the key of the call. The credential is an
  argument of each model call and prompt count (`ports.ModelCredential`), decided in one place,
  `model_credential` in `agent/app.py`: the caller's key ([caller's key](#caller-model-keys)) or the agent's own.
- **Which settings plain search uses.** `/v1/search` calls no model and uses the first model's
  `evidence.per_manual`.
- **What grows with the number of models.** In each replica one HTTP client with its connections and one
  token counter for each. Searches, embedding, rerank and feedback records grow with the questions
  asked, not with the models, and the total above bounds the questions answered at a time: lower
  `REQUEST_MAX_CONCURRENT`, or `max_concurrent` of one model.

## 7. Settings catalog

Every timeout, retry, batch size, and limit comes from `Settings` with
bounded defaults (new settings require a default assertion in
`test_config.py`); no magic numbers at call sites. Key defaults and their
readers:

| Setting | Default | Read by |
|---|---|---|
| `qdrant_url` / `qdrant_api_key` / `qdrant_collection` | `http://localhost:6333` / unset / `mainframe_manuals` | lifespan, healthz readyZ, retrieve calls, manifests (the harness restores snapshots from its own `/qdrant/snapshots`) |
| `qdrant_timeout_s` / `qdrant_ingest_timeout_s` | 30 / 120 | query path / ingest path (split: different call shapes); the agent's client requests `Accept-Encoding: identity`, since gzip-chunked Qdrant responses stalled payload reads ~40 ms each; its pool expires idle connections after `QDRANT_CLIENT_KEEPALIVE_EXPIRY_S` (2.0 s), below Qdrant's 5 s keep-alive timeout (closes measured from 4.5 s), and the `/healthz` readyz probe (shared pool) sends `Connection: close`, so neither reuses a socket the server closed. The ingest writer, placement-peer and eval clients get the same expiry through `qdrant_pool_limits(url)`; operator key `QDRANT_INGEST_TIMEOUT_S` (30..600) reaches the ingest and generations Jobs |
| `embed_mode` | `vllm` (normalized lower/strip) | lifespan fail-fast, embedder dispatch, ingest |
| `embed_base_url` / `embed_model` / `dense_dim` / `embed_api_key` | unset / unset / 4096 (Qwen3-Embedding-8B) / unset (endpoint and model required in vLLM; key unset = keyless) | endpoint+model validation, healthz ping, dim check, `Authorization` on embed calls |
| `embed_timeout_s` | 60.0 | both HTTP pools; operator key `EMBED_TIMEOUT_S` (10..600) reaches the ingest Job only, the agent's is not keyed |
| `embed_request_max_chars` / `embed_request_max_inputs` | 48000 (1000..1000000) / 16 (1..256) | every dense embed POST: inputs packed in order under both bounds, one longer input sent alone and whole; separate from `batch_size`, which sizes Qdrant upserts; operator keys `EMBED_REQUEST_MAX_CHARS` / `EMBED_REQUEST_MAX_INPUTS` reach the ingest Job only |
| `embed_request_streams` | 1 (1..16) | dense embed POSTs one `dense` call keeps in flight; at 1 they are sent one at a time as before; vectors are returned in input order and the first failed request in input order fails the call; operator key `EMBED_REQUEST_STREAMS`, a [site tunable](deploy.md#site-tunables) of the ingest Job |
| `dense_query_prefix` / `dense_query_instruction` | asymmetric instruct prefix / empty | text put before every dense query, never before a document. The second is the operator's own task sentence in the first's form (`Instruct: <sentence>\nQuery: `), operator key `DENSE_QUERY_INSTRUCTION`, a measured [site tunable](deploy.md#site-tunables) ([tuning keys](retrieval.md#tuning-keys)); start-up refuses it beside a different `DENSE_QUERY_PREFIX` |
| `prompt_max_context_chars` / `_complex` | 32000 / 32000 (1000..2000000 each) | `build_messages` by complexity (no-tokenizer fallback) |
| `prompt_max_chunk_chars` / `prompt_max_chunk_chars_complex` | 4000 (500..10000) / 4000 (300..5000) | per-type packing caps |
| `query_max_chars` / `splunk_context_max_chars` | 2000 (200..20000) / 4000 (500..200000; truncate+suffix) | `/v1/search` query and `product`/`version` length guard (422); on answer and chat the longest message searched as written ([long messages](#long-messages)) / prompt packing |
| `chat_followup_anchor_enabled` | `true` | antecedent-anchored follow-up retrieval (`plan_search`); operator input `CHAT_FOLLOWUP_ANCHOR_ENABLED` (`CHAT_CONDENSE_ENABLED` is retired) |
| `chat_followup_topic_enabled` | `false` | [follow-up topic](#follow-up-topic): the anchor is the latest earlier message with a subject, not simply the previous one. Operator key `CHAT_FOLLOWUP_TOPIC_ENABLED` |
| `chat_max_body_chars` | 131072 (422, message states the limit) | request-size guard for `/v1/answer` and `/v1/chat` (abuse protection; shared `chat_body_chars` helper); one value for the agent and the documentation entry: `chat.message_max_chars` of [limits.yaml](deploy.md#limits-file) |
| `chat_compact_at_tokens` | 0 (off; 32000..1000000) | [chat auto-compact](#chat-auto-compact): the prompt size, live reads not counted, after which a chat's older part becomes a summary; while set it replaces the row below and raises the chat's size guard. Operator key `CHAT_COMPACT_AT_TOKENS` |
| `chat_max_turns` / `chat_max_prior_turn_chars` | 10 (1..200) / 60000 (200..200000) | chat history packing caps, the second as far as the window has room ([earlier messages](#earlier-messages)); operator inputs `CHAT_MAX_TURNS` / `CHAT_MAX_PRIOR_TURN_CHARS` (unset renders no variable) |
| `answer_hit_limit` | 16 (1..100) | hits one answer retrieval returns: `/v1/answer`, `/v1/chat*` and the fused cut of an anchored follow-up's two legs (`AgentResources.retrieve`, `_fuse_by_rank`); `/v1/search` and MCP search keep the caller's `limit` (default 8, max 100 and 40). Operator input `ANSWER_HIT_LIMIT` (unset renders no variable); [which depth settings to try, in what order and at what cost](deploy.md#evidence-supply). The pool (`retrieve_prefetch_limit` per leg, 40 by default, or `rerank_candidates` with rerank on) and the per-page/per-doc caps may return fewer. Every hit is offered to packing: under the default window and reserves, the estimator fits 16 excerpts at the 4000-character cap (above the 3500-character ingest section cap), and a denser server count trims or drops from the tail; 32 need about a 65,536-token window. The supplied-evidence text total scales as `max(48000, 6000 x answer_hit_limit)` (with neighbour expansion, research mode or tool-directed research on, the hits offered when more), so excerpts at the 4000-character cap keep their text ([supplied evidence](#supplied-excerpts)) |
| `tool_research_without_excerpts_enabled` | `false` | [tool-directed research](#tool-research-without-excerpts): with a source tool in the catalogue, a tool-research turn with no usable excerpt makes step 0 and plans, a fruitless follow-up search is withdrawn instead of ending the loop while a source can still be called, and a turn that read something is answered from it. Needs `answer_observation_evidence_enabled` (start-up refuses it without). Default off (byte-identical when off). [Site tunable](deploy.md#tool-research-without-excerpts) |
| `answer_observation_evidence_enabled` | `false` | [live evidence](#live-evidence): an answer prompt holding a live observation states the excerpts and the observations together as its evidence (system prompt, instruction line, closing line). Default off (byte-identical when off, and when on with no observation in the prompt). [Site tunable](deploy.md#live-evidence) |
| `answer_excerpt_numbers_enabled` | `false` | [excerpt numbers](#excerpt-numbers): the answer prompt asks for the excerpt's number after each statement, and code decides how each number is shown. Default off (byte-identical when off). [Site tunable](deploy.md#excerpt-numbers) |
| `answer_script_check_enabled` | `false` | [the form check of scripts](#script-check): the JCL, REXX, HLASM and C blocks of a coding answer are checked for their form by fixed rules, and the answer ends with what was found. Default off. [Site tunable](deploy.md#script-check) |
| `answer_script_places_enabled` | `false` | [the first places of a request for a script](#script-places): a name in it filters nothing, and the site's guidance, an approved script and a whole manual example take the places of the last excerpts. Default off. [Site tunable](deploy.md#script-places) |
| `answer_currency_line_enabled` | `false` | [the currency line](#the-currency-line): a chat answer citing a document with a stored header ends with one code-written line per such document (version, owner, status). Default off (byte-identical when off). [Site tunable](deploy.md#currency-line) |
| `identifier_lookups_enabled` / `identifier_lookups_max` / `identifier_lookups_concurrency` / `identifier_lookups_budget_s` / `identifier_lookups_packed_excerpts` | `false` / 24 (1..64) / 4 (1..16) / 10.0 (0..60) / 32 (1..64) | [long messages](#long-messages): one exact lookup per distinct identifier of a long pasted message, appended hits under their own packed cap, and the fixed line naming the looked-up identifiers no supplied excerpt has an entry for and counting those not checked. No start-up rule compares the budget with `request_deadline_s`. Default off (byte-identical when off). [Site tunables](deploy.md#identifier-lookups), each with an operator key of its own name |
| `zos_tool_groups` / `splunk_tool_groups` / `gitlab_tool_groups` / `zowe_mcp_security_product_decides` | empty / empty / empty / empty | who may use a live source, and whether the bridge has a list of its own ([which live tools](#tool-groups)); the first three are `ZOS_TOOL_GROUPS`, `SPLUNK_TOOL_GROUPS` and `GITLAB_TOOL_GROUPS` in `airgap.env` |
| `read_whole_enabled` / `read_whole_token_budget` / `read_whole_max_documents` / `read_whole_max_chunks` / `read_whole_page_size` / `read_whole_budget_s` / `read_whole_libraries` / `read_whole_companions` | `false` / 65536 (1024..786432) / 4 (1..16) / 256 (1..1024) / 64 (8..256) / 10.0 (above 0, at most 60) / empty / empty | [read whole](#read-whole): after expansion, the whole text document or listed library member each hit is from, by rank, when count and ordinals show it whole and within the token budget, with the named companions, and the fixed line counting them. Default off (byte-identical when off). [Site tunables](deploy.md#read-whole), each with an operator key of its own name |
| `answer_select_enabled` / `answer_select_candidates` | `true` / 40 (2..100) | [candidate selection](#candidate-selection): one lowest-effort reasoning call picks which of one retrieval's `answer_select_candidates` hits are the answer's `answer_hit_limit` hits; on an anchored follow-up whose antecedent names an identifier, the antecedent leg's head (at most `answer_hit_limit // 2` hits) is pinned and the model picks the rest. Off is byte-identical to a deployment without selection. On by default. Operator key `ANSWER_SELECT_ENABLED` (chart `models.reasoning.answerSelectEnabled`; unset renders no variable); `ANSWER_SELECT_CANDIDATES` is a measured [site tunable](deploy.md#site-tunables) of its own name |
| `answer_select_identifiers_enabled` | `false` | [candidate selection](#candidate-selection): a question that names an identifier goes through selection when its list is full, each place kept for a hit that carries the same named identifiers. One more search and the selection call on such a turn. Off is byte-identical to a release without the key. Operator key `ANSWER_SELECT_IDENTIFIERS_ENABLED`, a measured [site tunable](deploy.md#site-tunables) of its own name |
| `answer_select_by_need_enabled` | `false` | [selection by need](#selection-by-need): the selection call lists what the question needs and picks for each need; every need's best excerpt is packed first, and when two needs or more each have an excerpt of their own the list is filled only to 8 hits. Off is byte-identical to a release without the key. Operator key `ANSWER_SELECT_BY_NEED_ENABLED`, a measured [site tunable](deploy.md#site-tunables) of its own name, also set per model |
| `answer_select_excerpt_chars` | 600 (100..8192) | [candidate selection](#candidate-selection): characters of each candidate's text the selection call reads; at 600 the prompt is byte-identical to a release without the key. Above it a prompt past the served window makes no call (`prompt_budget`). Operator key `ANSWER_SELECT_EXCERPT_CHARS`, a measured [site tunable](deploy.md#site-tunables) of its own name |
| `answer_select_timeout_s` | 0, no bound (0..299) | [candidate selection](#candidate-selection): seconds an ordinary turn's selection call may take before it is cancelled and the turn packs the failure order with reason `timeout`; a research turn that keeps selection takes the smaller of this and `research_stage_budget_s`. 0 is no bound of the stage's own (the model client's `answer_timeout_s` and the request deadline, as before). An operational [site tunable](deploy.md#site-tunables) of its own name, `ANSWER_SELECT_TIMEOUT_S` (1..299; unset keeps 0) |
| `answer_expand_enabled` / `answer_expand_budget` / `answer_expand_per_hit` | `true` / 16 (0..128) / 4 (1..16) | [neighbour expansion](#neighbour-expansion): after retrieval and selection, a hit's reading-order neighbours within two pages are appended as separate hits, at most `answer_expand_per_hit` per hit and `answer_expand_budget` per turn (0 adds none). Off is byte-identical to a deployment without expansion. On by default. Operator key `ANSWER_EXPAND_ENABLED` (chart `models.reasoning.answerExpandEnabled`; unset renders no variable); `ANSWER_EXPAND_BUDGET` (operator range 1..128; 0 is reachable only through the environment, the switch turns expansion off) and `ANSWER_EXPAND_PER_HIT` are measured [site tunables](deploy.md#site-tunables) of their own names |
| `answer_window_enabled` / `answer_window_per_side` / `answer_window_budget` / `answer_window_hits` | `false` / 8 (1..32) / 256 (0..1024) / 8 (1..100) | [reading window](#reading-window): with neighbour expansion on, one of the first `answer_window_hits` hits whose document stores `reading_position` on every point gets the chunks within `answer_window_per_side` positions either side instead of the two-page walk, at most `answer_window_budget` per turn (0 adds none); packing plans them after every other entry and drops the farthest first. Default off (byte-identical when off). [Site tunables](deploy.md#reading-window), each with an operator key of its own name |
| `answer_near_tokens` | 0, off (0..32000) | [near passages](#near-passages): of the passages within 8 reading positions of a retrieved hit, those whose stored vector is nearest the question's own join the prompt, best first, until this many tokens are used, in the room the other entries leave. Refused at start together with `answer_window_enabled`. Off is byte-identical. A [site tunable](deploy.md#near-passages) of its own name, `ANSWER_NEAR_TOKENS` |
| `answer_not_filed_enabled` | `false` | [not filed](#not-filed): an identifier of the question that no indexed page documents is named in a line before the answer, and the model is told not to explain it. At most three more reads of the index, within 2 s. Off is byte-identical. A [site tunable](deploy.md#not-filed) of its own name, `ANSWER_NOT_FILED_ENABLED` |
| `answer_document_front_chunks` | 0, off (0..128) | [document front](#document-front): a question that names exactly one stored document and nothing inside it gets that document's first this-many chunks in reading order beside its hits, in the prompt room those leave. Off is byte-identical. A [site tunable](deploy.md#document-front) of its own name, `ANSWER_DOCUMENT_FRONT_CHUNKS` |
| `research_mode_enabled` / `research_max_rounds` / `research_max_searches` / `research_stage_budget_s` / `research_max_packed_excerpts` / `research_plan_max_excerpts` / `research_plan_excerpt_chars` / `research_plan_max_tokens` | `false` / 2 (1..6) / 3 (1..7) / 30.0 (0..900) / 24 (1..256) / 16 (1..64) / 2000 (100..4000) / 8192 (32..32768) | [research mode](#research-mode) (ADR-0013): bounded model-directed follow-up search stage on opted-in `/v1/chat*` turns. Default off (byte-identical when off or not requested). Ceilings ([what each protects](#answer-path-ceilings)): `research_max_rounds <= 6`, `research_max_searches <= 7` (first retrieval included; a round makes at most one search). Enabling refuses startup unless `request_deadline_s > 0` and `research_stage_budget_s + embed_timeout_s + qdrant_timeout_s (+ rerank_timeout_s * max(1, requests - 1) if rerank_enabled, requests = ceil(rerank_candidates / rerank_batch_size), the search's sequential rerank requests) < request_deadline_s`; one rerank request's timeout is not counted (2 requests and 1 timeout counted at the defaults, as before the rerank keys), every request the keys add is. Operator key `RESEARCH_MODE_ENABLED`, chart `models.reasoning.researchModeEnabled`, which also adds it to the [answer level](#answer-levels) high ([deploy](deploy.md#owui-research-mode)). `research_select_enabled` (`false`) lets a research turn keep [candidate selection](#candidate-selection) while `answer_select_enabled` is on (off: selection bypasses on research turns, byte-identical to a deployment without it). The other research Settings are [site tunables](deploy.md#site-tunables): each has an operator key of its own name, set in the operator file or the environment (the packed cap: [deploy](deploy.md#research-packed-cap)). `research_max_packed_excerpts` also bounds the hits the manuals searches of a [tool-research](#tool-directed-research) turn add, whether or not research mode is on |
| `chat_stream_progress_enabled` | `false` | [stream progress](#3-streaming-sse) (ADR-0017 D6): progress frames on streaming `/v1/chat*` turns that are not tool research (an ordinary turn's search, read and answer call; a research-mode turn's planning calls and follow-up searches too). Default off: such a stream carries no progress frame, and the switch changes nothing else of it. The keepalive comment and the stream-first response do not depend on it. A tool-research stream states its steps by its own mode switch (`tool_research_enabled`), whatever this one says. Operator key `CHAT_STREAM_PROGRESS_ENABLED`, a [site tunable](deploy.md#site-tunables); the docs Pipe shows progress frames on its tool-research entry only |
| `tool_research_enabled` / `tool_research_tools` / `tool_research_max_steps` / `tool_research_max_zos_calls` / `tool_research_max_source_calls` / `tool_research_listing_rows` / `tool_research_max_searches` / `tool_research_stage_budget_s` / `tool_research_answer_reserve_s` / `tool_research_plan_max_tokens` / `tool_research_deadline_s` | `false` / empty / 6 (1..30) / 2 (1..20) / 12 (1..30) / 50 (1..100) / 2 (1..4) / 20.0 (0..900) / 232.0 (0..3600) / 8192 (32..32768) / 0.0 (0 keeps `request_deadline_s`; below 300, below 3600 with `tool_research_splunk_paced_check`) | [tool-directed research](#tool-directed-research) (ADR-0017): bounded model-directed read stage on opted-in streaming `/v1/chat*` turns that carry the mode's own secret and an audit tag. Default off (byte-identical when off or not requested). `tool_research_tools` is the operator's comma-separated tool list (the start-up row of that section names the catalogue). `tool_research_listing_rows` (default 50, 1..100) is the rows one `member_list` (newest first) or `dataset_list` (by name) observation keeps for the planning call. `tool_research_max_source_calls` is the reads of z/OS, Splunk and GitLab together, step 0 included. `answer_tools.PLAN_OBSERVATION_CHARS` (4000; `reads.planner_chars` of [limits.yaml](deploy.md#limits-file)) is the characters of one observation that a planning call is given. `tool_research_deadline_s` is the mode's own [operation deadline](#6a-request-admission-total-deadline-and-embed-input-bound). Hard ceilings in code; start-up rules in that section. The hits its manuals searches add are bounded by research mode's `research_max_packed_excerpts` (the row above). `tool_research_earlier_reads_enabled` / `tool_research_earlier_reads_max` (`false` / 12, 1..24) list earlier answers' reads in the planning prompt (the tool-research table's Earlier reads row). `tool_research_plan_effort` (`lowest`; or `low`/`medium`/`high`/`xhigh`, one `llm_reasoning_efforts` lists, refused with `llm_effort_transport` `none`) is the effort of every planning call, its prompt-fit count and its retry cap (the tool-research table's Planning call row). Operator keys `TOOL_RESEARCH_ENABLED` and `TOOL_RESEARCH_TOOLS`, chart `toolResearch.enabled` and `toolResearch.tools`, which also give the docs Pipe the mode's secret ([deploy](deploy.md#owui-tool-research)); the other tool-research Settings are [site tunables](deploy.md#site-tunables), each with an operator key of its own name |
| `tool_research_reads_per_step` / `tool_research_zos_in_flight` / `tool_research_splunk_in_flight` / `tool_research_gitlab_in_flight` / `tool_research_searches_in_flight` | 1 (1..8) / 2 / 1 / 1 / 2 (each 1..8) | [tool-directed research](#tool-directed-research), ADR-0017 as proposed 2026-12-17: reads one planning reply may name (1: one read per step, prompts and calls as before; above 1 the planning prompt offers the second reply form and a step's reads run at the same time), and per source the further reads of tool-research steps (every read of a step after its first, which takes no slot) the agent process has in flight for all its turns (read at start; used only above one read per step; a further z/OS read keeps its slot until its bridge request has ended, not until its step stops waiting: [several reads per step](#tool-directed-research)); operator keys of the same names, [site tunables](deploy.md#reads-per-step) |
| `tool_research_replan_enabled` | `false` | [tool-directed research](#tool-directed-research), ADR-0017 as amended 2026-12-19: a step that made no call (every read refused, or a reply that is no action) is stated to the next planning call by its fixed sentence and planned again, once in a row and inside every bound (the tool-research table's Replan row); operator key `TOOL_RESEARCH_REPLAN_ENABLED`, a measured [site tunable](deploy.md#tool-research-replan) |
| `tool_research_guidance_enabled` / `tool_research_listed_libraries` / `tool_research_listed_datasets` | `false` / empty / empty | [tool-directed research](#tool-directed-research), ADR-0017 as amended 2026-12-23: the planner is shown the site's fitting z/OS names and what was wrong with a request that brought nothing (the tool-research table's Guidance row). Operator key `TOOL_RESEARCH_GUIDANCE_ENABLED`, a measured [site tunable](deploy.md#tool-research-guidance). The chart fills the other two from the bridge's lists while the key is on; a value that is no list of exact names stops the start |
| `tool_research_notes_enabled` | `false` | [tool-directed research](#tool-directed-research), ADR-0017 as amended 2026-12-24: the planner sees the relevant part of a long read, the newest excerpts first and its own notes, and the answer shares its room for reads fairly (the tool-research table's Notes row); operator key `TOOL_RESEARCH_NOTES_ENABLED`, a measured [site tunable](deploy.md#tool-research-notes) |
| `investigation_reads` | 0, off (0..30) | [An investigation](#investigation), ADR-0017 as amended 2026-12-24: the most reads of one round, which a tool-research message starting with the word investigate asks for. Without a z/OS, Splunk or GitLab tool in `tool_research_tools` it does nothing |
| `tool_research_site_map` | empty | [tool-directed research](#tool-directed-research), ADR-0017 as amended 2026-12-23 (S25 to S30): the site map as one line of JSON, which the chart fills from the file `SITE_MAP_FILE` names ([deploy](deploy.md#site-map)) while guidance is on. A value `site_map.load` refuses stops the start. Never logged |
| `zos_systems` | empty | [several z/OS systems](#several-zos-systems), ADR-0012 as amended 2026-12-25: the connectors, their systems, groups and hints as one line of JSON, which the chart fills from the file `ZOS_SYSTEMS_FILE` names ([deploy](deploy.md#systems-file)). It takes the place of `zowe_mcp_base_url` and `zowe_mcp_auth_token`; each connector's token is in `ZOWE_MCP_AUTH_TOKEN_<NAME>`. A value `zos_systems.load` refuses stops the start. Empty: one system, every byte as before. Never logged |
| `tool_research_follow_enabled` | `false` | [A member with the members it uses](#members-together), ADR-0017 as amended 2026-12-24: one `dataset_read` of a question may ask for the member together with the members it uses. Without `dataset_read` in the turn's catalogue it does nothing. Operator key `TOOL_RESEARCH_FOLLOW_ENABLED`, a measured [site tunable](deploy.md#tool-research-follow) |
| `tool_research_splunk_url` / `tool_research_splunk_secret` / `tool_research_max_splunk_calls` / `tool_research_max_splunk_templates` / `tool_research_splunk_timeout_s` / `tool_research_splunk_paced_check` | unset / unset / 2 (1..4) / 12 (1..200) / 60.0 (5..120) / false | The [Splunk search](#tool-directed-research) (ADR-0017 D4): the Splunk gateway's URL and the agent's own bearer secret for it (never Open WebUI's; at least 32 of A-Z a-z 0-9 _ -; never logged), required only while `splunk_search` is listed; no client is built otherwise. Operator key `TOOL_RESEARCH_SPLUNK_SECRET` (a Secret name), the chart renders the URL; the call ceiling and timeout are [site tunables](deploy.md#site-tunables). `tool_research_splunk_paced_check` (operator key `LONG_ANSWER_CHECK_PASSED`) is the operator's record of ADR-0017 D6's paced check; with `splunk_search` listed start-up also needs an operation deadline above 300 s, and the record lifts D6's interim bound on `tool_research_deadline_s` ([paced lift](#tool-research-paced-lift)) |
| `tool_research_gitlab_url` / `tool_research_gitlab_secret` / `tool_research_max_gitlab_calls` / `tool_research_gitlab_timeout_s` | unset / unset / 2 (1..6) / 30.0 (5..120) | The [GitLab reads](#tool-directed-research) (ADR-0017 D4): the GitLab gateway's URL and the agent's own bearer secret for it (never Open WebUI's; at least 32 of A-Z a-z 0-9 _ -; never logged), required only while `read_file` or `read_job_log` is listed; no client is built otherwise. Operator key `TOOL_RESEARCH_GITLAB_SECRET` (a Secret name), the chart renders the URL; the call ceiling and timeout are [site tunables](deploy.md#site-tunables) |
| `tool_research_entry_secret` | unset | The secret the docs Pipe sends with every question while tool research is on (ADR-0017 D4). A turn at an [answer level](#answer-levels) without it reads nothing live and is answered; a request that carries the `tool_research` field is taken only when its `X-Zos-Pipe-Secret` equals this value, with one audit tag (that this also holds for an explicit `false` is the build's rule, pending the maintainer's approval, ADR-0017 D4). Its own Secret, never the z/OS read's (`zowe_mcp_pipe_secret`): that one is not compared on such a request and still gates every ordinary z/OS read, and a z/OS read inside an admitted tool-research turn needs no second secret. Usable only as at least 32 of A-Z a-z 0-9 _ - after surrounding whitespace is removed; unset or unusable refuses every tool-research request (fail closed, no start-up refusal). Never logged. Operator key `TOOL_RESEARCH_PIPE_SECRET` (a Secret name; data key `pipe-secret`), chart `toolResearch.pipeSecret.secretName`; rendered into the agent pod only while the mode is on |
| `state_of_play_enabled` / `state_of_play_max_tokens` / `state_of_play_zos_strip_enabled` | `false` / 900 (32..16384) / `false` | [state of play](#state-of-play): the switch for the `state_of_play` field, which the docs Pipe sends for the message "State of play"; the draft's output cap (900 is the rehearsed value; the thinking reserve is added to it); with the strip on, a chat holding a z/OS read notice is written up with each reading replaced by a name-and-time line instead of refused. Site tunables `STATE_OF_PLAY_ENABLED` (operational), `STATE_OF_PLAY_MAX_TOKENS` (measured, 200..4000) and `STATE_OF_PLAY_ZOS_STRIP_ENABLED` (measured), [deploy](deploy.md#state-of-play); unset renders no variable |
| `retrieve_max_chunks_per_page` / `retrieve_max_chunks_per_doc` | 1 (1..10) / 5 (1..100) | diversity caps in `diversify_hits`, for every retrieval (`/v1/search` and MCP included); a capped hit is backfilled only when the pool runs short. Operator input `RETRIEVE_MAX_CHUNKS_PER_DOC` (unset renders no variable); `RETRIEVE_MAX_CHUNKS_PER_PAGE` is a measured [site tunable](deploy.md#site-tunables) of its own name |
| `prompt_order` | `retrieval` (or `stable_cache`, `chat_first`) | block ordering ([prompt assembly](#4-prompt-assembly-and-budgets)): `stable_cache` puts the question after the excerpts; `chat_first` gives every turn of a chat [the same system message](#chat-first). Operator key `PROMPT_ORDER`; which order answers better is not measured |
| `answer_coding_mode_enabled` | `true` | coding mode: coding requests take the complex path and the coding prompt extension ([prompt assembly](#4-prompt-assembly-and-budgets)); operator input `ANSWER_CODING_MODE_ENABLED`, unset renders no variable |
| `answer_spl_mode_enabled` | `false` | SPL mode: Splunk SPL requests and pasted Splunk results take the complex path and the SPL prompt extension, taking precedence over coding mode when both match ([prompt assembly](#4-prompt-assembly-and-budgets)); operator input `ANSWER_SPL_MODE_ENABLED`, unset renders no variable; the `spl` tag in `SCRIPT_LANGS` is not gated |
| `chat_images_enabled` | `false` | pasted images on `/v1/chat*` ([chat images](#chat-images)); operator input `CHAT_IMAGES_ENABLED`, unset renders no variable. Off: a content-part list is the fixed 422 `invalid_request`, and requests for messages without attachments are byte-identical (the Pipe drops Open WebUI's `<attached_files>` text, which appears only when a file is attached; uploads are off) |
| `chat_image_max_bytes` / `chat_image_max_count` / `chat_image_max_pixels` | 5242880 / 3 / 4194304 | per-image decoded bytes, images per request (latest user message only) and pixels per image (the chart's Open WebUI caps and the Pipe valves `MAX_IMAGE_BYTES`/`MAX_IMAGES` match the defaults). Operator keys: `CHAT_IMAGE_MAX_BYTES`, `CHAT_IMAGE_MAX_COUNT`, `CHAT_IMAGE_MAX_PIXELS` (chart `models.reasoning.chatImageMaxBytes`/`chatImageMaxCount`/`chatImageMaxPixels`; unset renders no variable). They set the agent hop only: the browser caps, the Pipe valves and the proxy body cap keep the defaults, so a lower value refuses a larger image with the fixed `unsupported_image` text and a higher one has no effect on Open WebUI chats (a direct `/v1/chat*` caller gets it) |
| `chat_image_types` | `png,jpeg,webp` | accepted types from `png,jpeg,webp,gif`; GIF is parsed but off by default |
| `chat_image_read_max_tokens` / `chat_image_read_max_chars` / `chat_image_read_timeout_s` | 4096 / 4000 / 60 | the transcription call: completion cap, characters kept of the reply, and its timeout (also at most half of what the request deadline has left). Its effort is not a setting: it is the `quick` depth's, the lowest `LLM_REASONING_EFFORTS` offers, so turning images on never conflicts with the effort list |
| `llm_image_token_reserve` | 6144 (256..65536) | tokens priced per image in the answer prompt (counts are text-only). The default is an estimate (2048x2048 px at 28x28 px per token is about 5,350); set the `image_tokens` the site's `probe_gateway.py --probe-image` measured. Operator input `LLM_IMAGE_TOKEN_RESERVE` (chart `models.reasoning.imageTokenReserve`), unset renders no variable |
| `llm_base_url` / `llm_model_reasoning` / `llm_api_key` | unset (answer stays disabled; key unset = keyless) | per-request assertion, LLM client, tokenizer |
| `caller_model_keys_enabled` | `false` | [the caller's model key](#caller-model-keys): `llm_api_key` is then used for the start-up token count and the model list only; site tunable `CALLER_MODEL_KEYS_ENABLED` |
| `department_key_groups` / `department_keys_path` | unset / unset | `Group name=entry` pairs in order, and the mounted Secret of the entries (set by the chart); site tunable `DEPARTMENT_KEY_GROUPS` |
| `answer_timeout_s` | 300.0 | reasoning client wait per model I/O (not a total on a stream; a buffered caller still gets a total), expiry is `504 model_timeout`; no transport retries, explicit fallback policy below; budgets in §6 |
| `llm_reasoning_effort_simple` / `_complex` / `llm_temperature` | medium / medium / 0.2 | answer path |
| `llm_reasoning_efforts` | `low,medium,xhigh` | served template's effort domain (Qwen3.8): the efforts `/v1/chat*` accepts; both efforts above must be members |
| `llm_max_model_len` / `llm_reserved_output_tokens` / `llm_thinking_reserve_tokens_complex` / `llm_token_safety_margin` / `llm_max_chunk_tokens_narrative` / `llm_tokenize_timeout_s` | 262144 (512..1048576) / 2560 (128..65536) / 8192 (0..65536) / 128 (0..1024) / 1200 (50..2048) / 5.0 (up to 60) | tokenizer-path budgeting. `llm_max_model_len` must not exceed the served `--max-model-len`. With a server-verified prompt count the reserved output plus the path's thinking reserve is sent as `max_tokens` (prompt + cap stays inside the window minus the margin), so a runaway xhigh generation ends as `finish_reason: length` → `generation_incomplete`; an estimator-only prompt gets the same full cap only when its byte upper bound plus that cap fits, otherwise it runs uncapped (never a smaller cap, except with `LLM_LARGE_PROMPT_BUDGET_ENABLED`: [large prompts](#large-prompt-budget)) |
| `llm_answer_output_ceiling` | 0 (unset; operator key 1..131072) | raises the final answer call's `max_tokens`: unset, the cap is the reserved output plus the path's thinking reserve; set, the cap rises to the room the counted prompt leaves, up to this value, never below that sum, except that a turn carrying images keeps that sum and a large prompt whose count could not be verified is still sent with no cap, as before ([output ceiling](#answer-output-ceiling)). Operator key `LLM_ANSWER_OUTPUT_CEILING`, a measured [site tunable](deploy.md#site-tunables) of the agent |
| `llm_length_retry_enabled` | `false` | [length recovery](#length-recovery): one more call for a final answer cut by the length limit before any of it was shown (lowest offered effort) and for a planning reply cut by it (twice its cap, at most 32768); a second cut planning reply ends the loop as `plan_length`. Operator key `LLM_LENGTH_RETRY_ENABLED`, a measured [site tunable](deploy.md#site-tunables) of the agent |
| `llm_large_prompt_budget_enabled` | `false` | [large prompts](#large-prompt-budget): a completion does not count a large prompt whose byte bound proves that it fits, and an uncounted answer prompt that leaves less than the full cap, but at least half of it, is sent with that room as `max_tokens`. Operator key `LLM_LARGE_PROMPT_BUDGET_ENABLED`, a measured [site tunable](deploy.md#site-tunables) of the agent |
| `llm_token_count_source` | `auto` | [token count sources](#token-count-sources): `tokenize` (`/tokenize`, else the estimator), `completion_usage` (a 1-token completion's `usage.prompt_tokens`), `auto` (per count: `/tokenize` until pinned as not served, then completion usage until pinned, else the estimator; a startup check names the source), `estimate` (never ask the server) |
| `llm_extra_body` / `llm_effort_transport` | empty / `top_level` | [model request arguments](#model-request-arguments): one JSON object merged into every chat request by `_chat_body`; how the effort travels (`top_level`, `chat_template`, `none`). Both validated at startup; with both unset the request carries no extra arguments and the effort at top level |
| `llm_thinking_reserve_tokens_simple` | 8192 (0..65536) | reasoning headroom in single-turn and chat prompt budgets (provisional for xhigh); environment input `LLM_THINKING_RESERVE_TOKENS_SIMPLE` |
| `llm_stream` | `false` | TTFT measurement and streaming recovery policy for server-side reasoning calls (the wire is a stream either way) |
| `request_max_body_bytes` / `request_body_budget_bytes` | 25165824 (24 MiB, 1 MiB..256 MiB) / 134217728 (128 MiB, 1 MiB..4 GiB, at least the cap); the chart ships the same | request-body cap and per-replica body budget (§6a); operator keys `REQUEST_MAX_BODY_BYTES`, `REQUEST_BODY_BUDGET_BYTES` |
| `request_max_concurrent` / `request_queue_max` / `request_queue_wait_s` / `request_deadline_s` | 0 (unlimited) / 0 / 5.0 (used only with a queue) / 0.0 (no deadline); the chart ships 4 / 4 / 30 / 270 | request admission and total deadline (§6a); the library default is off, the supported deployment ships admission on and the site overrides by the sizing rule |
| `embed_max_input_chars` | 0 (unbounded; 0..1000000; operator key 1000..1000000) | refuse an over-bound dense embed input before the call, query path and ingest (§6a, `docs/ingest.md` §7); operator key `EMBED_MAX_INPUT_CHARS` renders one value into the agent and the ingest Job |
| `http_connect_retries` / `http_max_connections` / `http_max_keepalive_connections` | 2 (connect-only) / 200 / 100 | retries: both pools, embed/context clients; counts: both pools, the reasoning client's pools and the Qdrant pool. `http_connect_retries` has the operator key `HTTP_CONNECT_RETRIES`, a [site tunable](deploy.md#site-tunables) of the agent and the ingest Job |
| `health_qdrant_timeout_s` / `health_embed_timeout_s` | 5.0 / 10.0 | healthz; with `word_search_fallback_enabled` the second also bounds a question's embedding call |
| `health_rerank_timeout_s` / `health_rerank_ttl_s` | 5.0 / 15.0 (ttl 0 = probe every scrape) | healthz rerank probe bound and outcome cache; only when `rerank_enabled` |
| `evidence_max_bytes` / `evidence_timeout_s` | 65536 (1024–1048576) / 10.0 | exact-evidence read: server cap on one whole chunk; total storage deadline of one read or one source-listing page |
| `representation_cache_ttl_s` | 5.0 (0 = validate every request) | serving generation gate: alias resolution + contract validation cache |
| `allow_hash_mode` / `log_level` | `false` / INFO | lifespan hash gate / logging |
| `otel_exporter_otlp_endpoint` / `otel_sample_ratio` / `otel_export_queue_size` / `otel_export_timeout_ms` | unset = tracing off / 1.0 / 2048 / 5000 | tracing setup |
| `metrics_enabled` | `false` = /metrics 404s | Prometheus exposition for UWM scrapes |
| `feedback_enabled` / `feedback_url` / `feedback_api_key` | `false` / unset / unset (enabled requires both) | answer records and ratings; the key is a Secret reference, never logged |
| `feedback_live_and_failed_enabled` | `false` (true requires `feedback_enabled`) | the store also keeps [live and failed turns](#live-and-failed-turns) |
| `feedback_replay_enabled` | `false` (true requires `feedback_enabled`) | records also hold [what a replay needs](#replay-part) |
| `feedback_queue_size` / `feedback_timeout_s` / `feedback_drain_timeout_s` | 256 / 2.0 / 2.0 | bounded record queue (full = dropped and counted); service call timeout; shutdown drain bound |
| `feedback_store_path` / `feedback_service_token` / `feedback_retention_days` | `/data/feedback.sqlite3` / unset / 180 | feedback service process only (ADR-0005); the token is a Secret reference, never logged |
| `feedback_purge_first_delay_s` / `feedback_purge_interval_s` | 30 / 86400 | feedback service only: first scheduled purge after start, then every interval (60 s to 7 days); the 60/300/900 s then hourly retry ladder is a code constant |
| `rerank_enabled` / `rerank_model` / `rerank_base_url` / `rerank_api_key` / `rerank_endpoint_order` / `rerank_fusion_alpha` / `rerank_candidates` / `rerank_identifiers_enabled` / `rerank_batch_size` / `rerank_timeout_s` / `rerank_concurrency` / `rerank_prompt` | false / `BAAI/bge-reranker-v2-m3` / gateway URL (unset when no gateway; the reranker then calls the embed URL) / unset (keyless) / `score_first` (see install §4.5 `probe_gateway.py`: `rerank_first` only when the score leg is unavailable) / 1.0 (0..1) / 50 (10..300) / false / 32 (operator key 8..128) / 5.0 (operator key 1..30) / 1 (1..8) / `none` (`qwen3_reranker`, `zerank2`) | rerank dispatch → retrieve (see `retrieval.md` §6). `rerank_fusion_alpha`, `rerank_candidates`, `rerank_identifiers_enabled`, `rerank_prompt` (measured), `rerank_batch_size`, `rerank_timeout_s` and `rerank_concurrency` (operational) are [site tunables](deploy.md#site-tunables) of the agent with operator keys of their own names ([tuning keys](retrieval.md#tuning-keys)) |
| `rrf_k` / `rrf_weight_*` / `rrf_sparse_boost_syntax` / `rrf_sparse_boost_table` / `retrieve_max_chunks_per_page` / `retrieve_prefetch_limit` | 60 (1..100) / 1.0,1.0 – 1.0,3.0 (operator keys 1..10) / 1.0 / 1.0 (operator keys 1..10) / 1 (1..10) / 40 (24..100) | retrieve fusion, diversification and the per-leg prefetch depth without rerank (`retrieve/query.py` `PREFETCH_LIMIT`, 40, is the depth without settings). Measured [site tunables](deploy.md#site-tunables) of the agent, each with an operator key of its own name ([tuning keys](retrieval.md#tuning-keys)); `retrieve_max_chunks_per_doc` is the row above |
| `dense_hnsw_ef` / `dense_quant_rescore` / `dense_quant_oversampling` | 128 (operator key 64..512) / `true` / 2.0 (operator key 1..4) (env sets values only; `None`, which omits the field for the server default, is reachable in code, not through env) | dense-leg `SearchParams` on every dense query (`retrieval.md` §2; measured in `records/2026-10-22-search-params.md`). Measured [site tunables](deploy.md#site-tunables) of the agent, each with an operator key of its own name |
| `query_hebrew_prefix_variants_enabled` / `query_hebrew_prefixes` | `false` / the 20 measured prefixes | Hebrew prefix variants on the sparse query, at most 1024 added terms (`retrieval.md` §7b); the prefix list is also read by the Hebrew comparison and complexity words. Agent only; measured site tunables `QUERY_HEBREW_PREFIX_VARIANTS_ENABLED`, `QUERY_HEBREW_PREFIXES` |
| `query_hebrew_markers_enabled` / `query_hebrew_trap_screen_enabled` | `false` / `false` | Hebrew comparison words in the split (`retrieval.md` §3b), Hebrew complexity words ([complexity](#query-complexity)), Hebrew coding requests ([prompt assembly](#4-prompt-assembly-and-budgets)) and the English-decline line for a Hebrew question (decline recognition); Hebrew trap shapes in the injection screen (`retrieval.md` §5, read from the settings each screen caller holds). Agent only; measured site tunables `QUERY_HEBREW_MARKERS_ENABLED`, `QUERY_HEBREW_TRAP_SCREEN_ENABLED` |
| `name_sweep_enabled` / `name_sweep_max_chunks` / `name_sweep_timeout_s` | `false` / 2000 (1-5000) / 10.0 (1-120 as a site key) | `POST /v1/where-used` and its ceilings, the page bound derived from the chunk ceiling (`retrieval.md` §7d). Agent only; operational site tunables `NAME_SWEEP_ENABLED`, `NAME_SWEEP_MAX_CHUNKS`, `NAME_SWEEP_TIMEOUT_S` |
| `retrieve_name_phrase_enabled` / `retrieve_name_phrase_timeout_ms` / `ingest_text_phrase_index_enabled` | `false` / 2000 (100-10000) / `false` | dotted data set names as a phrase on stored text, the phrase request's own time limit, and the full-text index ingest builds for it (`retrieval.md` §7c, `ingest.md` §8). Site tunables `RETRIEVE_NAME_PHRASE_ENABLED`, `RETRIEVE_NAME_PHRASE_TIMEOUT_MS` (agent, measured) and `INGEST_TEXT_PHRASE_INDEX_ENABLED` (ingest Job, operational) |
| `retrieve_identifier_fill_enabled` / `retrieve_split_merge` | `false` / `by_document` (or `by_evidence`) | the free places of an identifier question and a numbered member's `xx` form (`retrieval.md` §7e); how a comparison's two sides are merged (`retrieval.md` §3b). Agent only; measured site tunables `RETRIEVE_IDENTIFIER_FILL_ENABLED`, `RETRIEVE_SPLIT_MERGE` |
| `retrieve_heading_entries_enabled` | `false` | a match on a heading without text of its own lifts the first passage below it (`retrieval.md` §7f). Agent only; measured site tunable `RETRIEVE_HEADING_ENTRIES_ENABLED` |
| `word_search_fallback_enabled` | `false` | while the embedding endpoint is unavailable, search by the words alone and say so ([word search only](#word-search-only)). Agent only; measured site tunable `WORD_SEARCH_FALLBACK_ENABLED` |
| `ingest_max_pdf_bytes` / `ingest_max_doc_pages` / `ingest_max_doc_chunks` | 0 / 0 / 0 (unbounded) | per-document ingest refusal (`docs/ingest.md` §9) |
| `ingest_hold_before_switch` | `false` | publication stops before the alias switch once the new generation is built, sealed and verified; the same run without it resumes that build, embeds nothing, verifies again and switches ([two-step re-embed](install_and_ops.md#upgrade-across-a-rules-change)). Ingest Job only; site tunable `INGEST_HOLD_BEFORE_SWITCH` |
| `ingest_text_md_enabled` / `ingest_text_txt_enabled` / `ingest_max_text_bytes` / `ingest_max_text_line_chars` | `true` / `false` / 8388608 (1024-67108864) / 16384 (256-1000000) | text documents beside PDFs: which suffixes ingest walks, and the per-document refusals that have no unbounded value (`docs/ingest.md` §§1, 2, 9). Ingest Job only; site tunables `INGEST_TEXT_MD_ENABLED`, `INGEST_TEXT_TXT_ENABLED`, `INGEST_MAX_TEXT_BYTES`, `INGEST_MAX_TEXT_LINE_CHARS` |
| ingest-only (`ingest_workers` = CPU-1, counting the cgroup quota and affinity, `batch_size` 128, `ingest_upsert_streams` 4, `ingest_copy_request_bytes` 24 MiB, `bm25_model`, `bm25_cache_dir` unset, `contextual_*` incl. `context_llm_timeout_s` 30.0 / `context_max_chars` 500 / `context_cache_path` unset) | — | ingest; see `docs/ingest.md` §§6–9 |
| `ingest_dense_reuse` | `fresh` (or `report`, `reuse`) | ingest: whether a `--reingest` build across a rules change reports what taking live's stored dense vectors would save (`report`, storing nothing different) or takes them for chunks whose dense input is unchanged (`reuse`, under the conditions of [ADR-0023](adr/0023-dense-reuse-across-rules-change.md)); operator key `INGEST_DENSE_REUSE`, an operational [site tunable](deploy.md#site-tunables) of the ingest Job; see [dense reuse](ingest.md#dense-reuse) |
| `ingest_seal_readers` / `ingest_copy_streams` / `ingest_swap_index_wait_s` | 1 (1-16) / 1 (1-16) / 0 (0-172800) | ingest: worker processes that read a content seal's pages and copy the staging data's pages (1: in the ingest process, as before; seals, receipts and the id-set check unchanged), and the seconds the alias switch may wait for the new data collection to report green (0: no wait); operator keys `INGEST_SEAL_READERS`, `INGEST_COPY_STREAMS`, `INGEST_SWAP_INDEX_WAIT_S`, operational [site tunables](deploy.md#site-tunables) of the ingest Job; see [page workers](ingest.md#page-workers) and [index wait](ingest.md#swap-index-wait) |
| `ingest_seal_schema` | 1 (1-2) | ingest: the schema a NEW content seal is written in (1: every vector as JSON text, as before; 2: the same content with vectors as framed 32-bit values, never rounded); a stored seal is always checked in its own schema; operator key `INGEST_SEAL_SCHEMA`, an operational [site tunable](deploy.md#site-tunables) of the ingest Job; see [seal schema](ingest.md#seal-schema) |
| `ingest_finish_interrupted_copy` | `true` | ingest: a rerun of a recorded unforced build finishes in place the staging data copy an interrupted attempt left part way, so the build still carries (an error while finishing stops the run; rerun it); `false` leaves it as found and every document is re-embedded, as before; operator key `INGEST_FINISH_INTERRUPTED_COPY`, an operational [site tunable](deploy.md#site-tunables) of the ingest Job; see [interrupted copy](ingest.md#interrupted-copy) |
| `ingest_defer_optimizers` | `true` | ingest: a publish run turns the new generation's data collection's Qdrant optimizers off before its first point write into it and back on when its writes are over, then waits (stage `index_build`, at most two hours) until every peer reports it green before anything is certified, sealed, held or switched; `false` writes with the optimizers running, as before, with every Qdrant request unchanged; operator key `INGEST_DEFER_OPTIMIZERS`, an operational [site tunable](deploy.md#site-tunables) of the ingest Job; see [deferred optimizers](ingest.md#deferred-optimizers) |
| `ingest_copy_passthrough` | `false` | ingest: the staging copy (data, control records, the finishing step of an interrupted copy) moves each page as the server's own bytes through the same client, with no client object per point; what it was not proven on is copied the decoded way with one log line; copy, id-set check and carry seal unchanged; operator key `INGEST_COPY_PASSTHROUGH`, an operational [site tunable](deploy.md#site-tunables) of the ingest Job; see [copy passthrough](ingest.md#copy-passthrough) |
| `ingest_direct_writes` | `false` | ingest: every point write (new documents, the decoded staging copy, markers, receipt, manifest, catalog) goes to the client's REST remote with the request `client.upsert` sends, skipping the client's walk over every vector value for documents to embed locally; a client without that remote writes as before with one log line; operator key `INGEST_DIRECT_WRITES`, an operational [site tunable](deploy.md#site-tunables) of the ingest Job; see [direct writes](ingest.md#direct-writes) |
| `ingest_uncompressed_reads` | `false` | ingest: the ingest process's Qdrant clients (its own and its page workers') send this client's `Accept-Encoding: identity`, so the copy's and the seal passes' vector reads arrive uncompressed (intended: less CPU on both sides, not yet measured on a run; about 2.3 times the bytes); operator key `INGEST_UNCOMPRESSED_READS`, an operational [site tunable](deploy.md#site-tunables) of the ingest Job; see [uncompressed reads](ingest.md#uncompressed-reads) |
| `ingest_copy_server_side` | `false` | ingest: the data copy of the serving generation into a new staging is made by the Qdrant peers (each recovers each staging shard from its own stream of the live shard) and proven per peer before use; a layout it was not proven on is copied through the points API with one log line; a stopped copy leaves a mark in the publish state file that the next run finishes whatever the key says; operator key `INGEST_COPY_SERVER_SIDE`, an operational [site tunable](deploy.md#site-tunables) of the ingest Job; see [server-side copy](ingest.md#server-side-copy) |
| `ingest_carry_batch` | 1 (1-256) | ingest: carried documents whose markers one request writes, then one read and one delete sweep (1: one document at a time, as before; markers, generation and seal unchanged); operator key `INGEST_CARRY_BATCH`, an operational [site tunable](deploy.md#site-tunables) of the ingest Job; see [carry batch](ingest.md#carry-batch) |
| `dense_quantization` | `scalar_int8` (or `turboquant_bits4`) | ingest: the dense quantization a new data generation is created with; operator key `DENSE_QUANTIZATION`, a measured [site tunable](deploy.md#site-tunables) of the ingest Job; see [dense quantization](deploy.md#dense-quantization) |
| `zowe_mcp_enabled` / `zowe_mcp_base_url` / `zowe_mcp_auth_token` / `zowe_mcp_pipe_secret` / `zowe_mcp_timeout_s` / `zowe_mcp_max_bytes` / `zowe_mcp_dry_run` | `false` (client not constructed unless enabled) / unset / unset / unset / 15.0 / 262144 / `false` | live-state client (default off; on, the Docs routes plan one `dataset_read` per turn that names a dataset and carries the docs Pipe's read secret, and `zowe_mcp_dry_run` plans without calling; `zowe_mcp_auth_token` is a Secret reference for bridge bearer auth and `zowe_mcp_pipe_secret` one for the Pipe's read secret (unset or unusable: no request makes the ordinary Docs read; a read in an admitted tool-research turn is admitted by the mode's own secret), both never logged; contract: [source observations](#source-observations)). `zowe_mcp_timeout_s` has the operator key `ZOWE_MCP_TIMEOUT_S`, a [site tunable](deploy.md#site-tunables) |

### Answer-path ceilings

Each range is the Setting's and, where one exists, its operator key's. On
2026-12-09 the ceilings below were raised so a site can try a model with a
1,048,576-token window, or a longer loop, by setting a key instead of waiting
for a release. No default changed (ADR-0013 D4 and ADR-0017 D2, as amended).
A ceiling left in place is listed with the reason a higher value would change
nothing or needs its own decision.

| Setting | Default | Range (before 2026-12-09) | The ceiling protects |
| --- | --- | --- | --- |
| `llm_max_model_len` | 262144 | 512..1048576 (..262144) | the served window: never above the served `--max-model-len`; 1,048,576 is the largest window a served model offers |
| `llm_reserved_output_tokens` / `llm_thinking_reserve_tokens_simple` / `_complex` | 2560 / 8192 / 8192 | 128..65536 / 0..65536 / 0..65536 (..16384 each) | the window (each reserve comes out of the prompt budget) and the gateway's load (their sum is the request's `max_tokens`) |
| `llm_answer_output_ceiling` | 0 (unset) | 0..131072, operator key 1..131072 (new on 2026-12-17) | the window (the cap never passes the room the counted prompt leaves; 131072 is the largest `max_tokens` the two reserves can already send), the gateway's load (it is the request's `max_tokens`) and the answer call's time: see [output ceiling](#answer-output-ceiling) |
| `llm_token_safety_margin` | 128 | 0..1024, not raised | a count's error, which does not grow with the window |
| `prompt_max_context_chars` / `_complex` | 32000 / 32000 | 1000..2000000 (..50000) | memory of the estimator path: about half of what a 1,048,576-token window holds at 4 characters a token. No operator key: only the no-tokenizer fallback reads it |
| `prompt_max_chunk_chars` / `_complex`, `llm_max_chunk_tokens_narrative`, `research_plan_excerpt_chars` | 4000 / 4000, 1200, 2000 | 500..10000 / 300..5000, 50..2048, 100..4000, not raised | nothing: a stored chunk is at most about 4,000 characters and 1,150 tokens (a 3,500-character section plus a prefix of at most 500), so a higher cap changes no excerpt |
| `answer_hit_limit` / `answer_select_candidates` | 16 / 40 | 1..100 (..32) / 2..100 (..40) | what one retrieval can return: 80 without rerank at the default depth (40 dense, 40 sparse; `retrieve_prefetch_limit` up to 100 each), `rerank_candidates` (at most 300) with it |
| `answer_expand_budget` / `answer_expand_per_hit` | 16 / 4 | 0..128, operator key 1..128 (..32) / 1..16 (..8) | Qdrant's load (one scroll per distinct page of the hits) and the window |
| `research_max_rounds` / `research_max_searches` | 2 / 3 | 1..6 (..2) / 1..7 (..3) | the gateway's load: a round is one planning call with one prompt count and at most one search, so the search ceiling is the round ceiling plus one |
| `research_max_packed_excerpts` / `research_plan_max_excerpts` | 24 / 16 | 1..256 (..64) / 1..64 (..32) | the window (256 whole chunks are about 300,000 tokens) and the planning call's prompt |
| `research_plan_max_tokens` / `tool_research_plan_max_tokens` | 8192 / 8192 | 32..32768 (..16384) | the gateway's load per planning call and the window |
| `research_stage_budget_s` / `tool_research_stage_budget_s` | 30 / 20 | 0..900 (..120) | the request deadline: the start-up rules of each mode (below) still refuse a budget that does not fit under it |
| `tool_research_max_steps` | 6 | 1..30 (..6) | the gateway's load: a step is one planning call with one prompt count |
| `tool_research_max_zos_calls` | 2 | 1..20 (..2) | z/OS work under the bridge's one identity, step 0 included; the ordinary read path keeps 2 (`live_state.MAX_TOOL_CALLS`) |
| `tool_research_max_searches` | 2 | 1..4 (..2) | the retrieval stack's load (each search is one retrieval: per path one embed and the dense and sparse legs, at most two paths) |
| `tool_research_answer_reserve_s` / `tool_research_deadline_s` | 232 / 0 | 0..3600 (operator key 1..299) / below 300; below 3600 with the paced-check record (operator key 1..299; 1..3599 with it) | the answer call's time / the route timeout and ADR-0017 D6's interim rule: a tool-research turn's operation deadline, its own or the request deadline, stays below 300 s whatever `ROUTE_TIMEOUT_S` allows until `LONG_ANSWER_CHECK_PASSED=true` records the paced check, and below `ROUTE_TIMEOUT_S` after it ([paced lift](#tool-research-paced-lift)) |
| `chat_max_turns` / `chat_max_prior_turn_chars` | 10 / 60000 | 1..200 (..50) / 200..200000 (..5000) | the window. `chat_max_body_chars` refuses a longer request first: at its ceiling, 1,048,576, about 5 turns of 200,000 characters fit, or 200 turns of about 5,000, never 200 of 200,000 |
| `splunk_context_max_chars` | 4000 | 500..200000 (..50000) | the window; on `/v1/chat*` `chat_max_body_chars` bounds it first. No operator key: no Splunk tool is built, so only a caller's own `splunk_context` reaches it |
| `query_max_chars` | 2000 | 200..20000, not raised | the embed input and one search's latency |
| `chat_max_body_chars` | 131072 | 1000..1048576, not raised | memory per request; `chat.message_max_chars` of [limits.yaml](deploy.md#limits-file) sets it and the documentation entry's, to at most 500000. With `chat_compact_at_tokens` set a chat's limit is 8 characters a token instead |
| `request_max_body_bytes` / `request_body_budget_bytes` | 24 MiB / 128 MiB | up to 256 MiB / 4 GiB, not raised | replica memory |
| `chat_image_max_bytes` / `_count` / `_pixels`, `llm_image_token_reserve` | 5 MiB / 3 / 4194304, 6144 | up to 20 MiB / 8 / 33554432, 256..65536, not raised | decoding memory and time, the vision call's input, the window per image |
| `rerank_candidates` | 50 | 10..300, default not raised (a site tunable since 2026-12-20) | the cross-encoder's latency under `rerank_timeout_s`, and the depth pool capture and replay can rerank ([deep reranking](retrieval.md#tuning-keys)) |
| `answer_timeout_s` | 300 | no key, not raised | one model wait: per read on a stream, the whole call when buffered. A prompt near the window ceiling is prefilled before the first token, so within 300 s it needs about 3,100 prompt tokens a second (arithmetic, not measured) |
| `llm_tokenize_timeout_s` | 5 | up to 60, not raised | one prompt count; a count that runs out answers from the estimator. A completion-usage count is a prefill: a 900,000-token prompt in 60 s needs about 15,000 tokens a second, so at that size expect the estimator's count |
| `embed_timeout_s` / `qdrant_timeout_s` / `rerank_timeout_s` | 60 / 30 / 5 | no key / no key / 0.5..30, not raised (`RERANK_TIMEOUT_S`, a site tunable since 2026-12-20, operator range 1..30) | one search as research mode's start-up rule counts it: 90 s, plus with rerank `rerank_timeout_s` for each of the search's ceil(`rerank_candidates` / `rerank_batch_size`) sequential rerank requests but one, at least one (95 s at the defaults); the request not counted is the rule's shortfall at the defaults, unchanged |
| `zowe_mcp_timeout_s` / `zowe_mcp_max_bytes`, `evidence_timeout_s` / `evidence_max_bytes` | 15 / 262144, 10 / 65536 | up to 120 / 1000000, 60 / 1048576, not raised | the bridge's own limits (z/OS load, memory); the evidence route |
| `request_deadline_s` | 0 (the chart renders 270) | 0..3600; operator key below the route timeout (`ROUTE_TIMEOUT_S`, 300 s unset, at most 3600), not raised | the route timeout (below) |

**What bounds a turn.** The request deadline and the idle limits of the hops in
front of the agent: the OpenShift route's timeout (`route.timeoutSeconds`, the
operator key [`ROUTE_TIMEOUT_S`](deploy.md#route-timeout), 300 s unset), under
which the air-gap mapper keeps `REQUEST_DEADLINE_S` at least 1 s; the Open WebUI
pod's allow-list proxy (600 s idle, or the route's timeout when that is longer);
and the docs Pipe's read timeout (`TIMEOUT_S`, 300 s per read). Under the default
route the largest research stage budget the start-up rule accepts is 208 s (203 s
with rerank on); a longer route raises that bound with the deadline. Until the
paced check is recorded, the tool-research stage budget plus its answer reserve
stays below 299 s whatever the route (ADR-0017 D6's interim rule keeps the
operation deadline below 300 s; with the default 232 s reserve the stage budget can
be at most 37 s under the default 270 s deadline, 66 s under 299 s). With
`LONG_ANSWER_CHECK_PASSED=true` the rule is lifted and the operation
deadline, and so the sum, stays below `ROUTE_TIMEOUT_S` instead
([paced lift](#tool-research-paced-lift)). A stream-first chat turn stays alive across
idle hops through the agent's keepalive comment, sent after
`KEEPALIVE_INTERVAL_S` (15 s, a constant in `agent/sse.py`, not a Setting)
without a frame. A buffered request has none: the shortest idle limit in front
of the agent cuts a buffered turn that runs longer.

<a id="rounds-that-fit"></a>**Rounds that fit (arithmetic, not a measurement).** A research round is one
planning call at the lowest offered effort, its prompt count and one search; a
tool-research step is one planning call, its count and one read or search (up to
`tool_research_reads_per_step` of them, made together, with that key above 1).
With `TOOL_RESEARCH_REPLAN_ENABLED` off, every planning call that continues
spends a read or a search and none follows the last, so with one source and the
search the planning calls that can be reached are its reads and the searches: at the
defaults 4 of 6, at the highest values 24 of 30 for z/OS (20 reads and 4 searches). With it on, a step that made
no call also continues, spending a planning call and no read, once in a row: one
may follow each step that made a call. The reads of all sources together are held by
`TOOL_RESEARCH_MAX_SOURCE_CALLS` (default 12, at most 30). At one read per step the planning
calls bind first when the listed tools allow as many calls. Raised ceilings are
reachable only together with `TOOL_RESEARCH_MAX_STEPS` (default 6, at most 30) and
`TOOL_RESEARCH_STAGE_BUDGET_S` (default 20 s, one budget for the whole stage,
checked before each planning call and each call); a GitLab read alone may wait its
timeout (30 s by default). Research mode: at the default 30 s
budget the default 2 rounds fit when a round takes under 15 s, and 6 rounds when
it takes under 5 s; at 208 s, the largest budget under the default route, 6
rounds fit under 34 s each. Tool research: at the default 20 s budget the default
6 steps fit under 3.3 s each, 10 under 2 s and 12 under 1.6 s; at 66 s (the
default 232 s reserve under a 299 s deadline), 10 fit under 6.6 s and 12 under
5.5 s; at 297 s (a 1 s reserve), 10 under 29 s and 12 under 24 s. Research mode's 900 s ceiling is reachable with keys, set together
in one deploy: `ROUTE_TIMEOUT_S` first, at least 992 s (997 s with rerank on);
then `REQUEST_DEADLINE_S` below it and above 990 s (995 s), the budget plus one
search's timeouts; then `RESEARCH_STAGE_BUDGET_S=900`
([route timeout](deploy.md#route-timeout)). There 6 rounds fit under 150 s each.
The answer then runs in what the deadline leaves after the stage: at a 991 s
deadline 91 s, and as little as 1 s when a search is still in flight at the
budget's end. To leave the answer the 232 s of the shipped envelope (the
medium-effort record's maximum), set `REQUEST_DEADLINE_S` to at least 1222 s
(900 + 90 + 232; 1227 s with rerank) and `ROUTE_TIMEOUT_S` to at least 1223 s
(1228 s). The keys make a 900 s stage reachable, not a single model wait of
900 s: each model call stays within `answer_timeout_s` (300 s).
Tool research's 900 s ceiling is reachable through the operator path only with the
paced check recorded. Until then its operation deadline stays below 300 s whatever
the route allows (ADR-0017 D6's interim rule), so 297 s is its largest usable
budget. With `LONG_ANSWER_CHECK_PASSED=true` ([paced lift](#tool-research-paced-lift)),
set in one deploy `ROUTE_TIMEOUT_S` first, above 1132 s; then
`TOOL_RESEARCH_DEADLINE_S` above 1132 s (the budget plus the default 232 s reserve)
and below the route (for example 1134 and 1133); then
`TOOL_RESEARCH_STAGE_BUDGET_S=900`. There 10 steps fit under
90 s each and 12 under 75 s each.

**At the ceilings (measured with fakes, 2026-12-09).** At a 1,048,576-token
window with 65,536-token output and thinking reserves and a 1,024-token margin
the prompt budget is 916,480 tokens (Python integers, no overflow). No start-up
rule relates the window to the reserves: a sum above the window floors the
budget at 100 tokens and the request ends as the fixed `422
prompt_budget_exceeded`. The trim loop is bounded at `4 + 2n` rounds for an
answer and `8 + 2n + h` for a chat (`n` excerpts, `h` older turns), plus one
confirming count; a chat with a message over its [short form](#earlier-messages) takes at most four
more. At the ceilings that is 461 counts for `/v1/answer` (100 hits
plus 128 expanded, 228 excerpts; 133 before) and, on a chat turn, where research
mode reaches 384 excerpts (256 packed plus 128 expanded), 777 counts, or 976 with
199 older turns. A count that falls as excerpts drop converges in 2
counts (counts 3.5 and 6 times the estimate: 311 and 173 of 384 excerpts kept);
packing 384 whole chunks takes about 1 s and 22 MB. A count that never falls
ends after three rounds that did not fall: 5 counts and 0.3 s of CPU at 384
excerpts (0.6 s for a chat with 199 older turns), where the bound alone allowed
773 counts and 165 s for 384 excerpts. Packing runs in a worker thread (`asyncio.to_thread`),
which the request deadline does not stop. Five prior turns of about
207,000 characters (1,034,530 in all, under the 1,048,576 body cap) are each cut
to 200,000 with the history marker and packed with 384
excerpts in one count that the server confirms (about 465,000 tokens, under 1 s). The nightly
evaluation's request ceiling (`site_night.call_bounds`) counts ordinary
answers and no trim round, so it does not change.

## 8. Log and trace contract

Logs are one JSON object per line via `configure_logging`: `search` logs
query kind, hits, stage timings, elapsed; `answer` adds complexity, LLM
timings, citation counts, script presence, finish reason, the finalized
`verification_state`, token usage
(+ stream/TTFT marks on SSE); `chat` uses actions `chat`, `chat_retrieval`,
`chat_answer`, `chat_stream`, and the answer log also carries the citation
WHY telemetry (`inline_bracket_present`, `citations_header_present`,
`cites_rejected_shape_bad`, `cites_rejected_unmapped`,
`cites_rejected_fragment`, and `cites_repaired` and `excerpt_numbers_unsupplied` when not 0, and the
counts of a [form check](#script-check), and `same_code` when [the code did not change](#same-code); the answer
evaluation's rows carry the same fields) and the supplied
`evidence` count (counts only; the gap to `hits` is packing
omission). Errors log error types server-side only. **Never query text,
prompts, evidence, responses, headers, exception bodies, or secrets, and no
document identifiers on spans** — the JSON-log rule is unchanged by tracing.
At start the agent logs one `settings_away_from_default` line: every Setting
that differs from its default, by environment name (`Settings.away_from_default`).
A number, a boolean and a word of a closed choice are shown as `NAME=value`; any
other Setting (a text, a URL, a path, a secret) is named without its value. A pod
with no variable of its own logs an empty list.

<a id="settings-digest"></a>
**Settings digest.** The same line carries `settings_digest`, 12 hex characters over the
effective values of the Settings that shape an answer, and `digest_settings`, the listed
entries that enter it. [`answer_settings.py`](../src/rosetta/answer_settings.py) owns which
Settings count: every one, unless no value of it can change a successful answer. So the models
(by name), retrieval, rerank, selection, expansion, window, research, packing, effort and output
keys count, and so do timeouts, stage budgets, batch sizes, connection and queue limits:
`RERANK_TIMEOUT_S` can send a batch to the other rerank endpoint, and time spent queued is taken
from the request deadline. Out stay secrets, addresses and paths, the image limits (they only
refuse a request), health probes, telemetry, feedback, other routes and ingest keys. Every
Setting is classed there by name, so a new one fails `tests/test_config.py` until it is.
Defaults are hashed too, so a release that changes a default or adds a counted Setting gives a
new digest. Two digests can therefore show one `digest_settings` list: a text Setting is named
without its value, and a release can move a default. Settings are fixed at start, so one pod has
one digest for each [served model](#served-models) for its life; a request can choose only the model.

Every `answer` and `chat` line of a finalized answer, zero-evidence declines included, and its
[feedback record](#answer-feedback) carry `settings_digest` and `corpus_build`, the build id of
the published corpus the answer was retrieved from (null for a store with no build binding). A
[state-of-play](#state-of-play) draft is not an answer and carries neither. With a
[models file](deploy.md#models-file) both also carry `model_id`, the model's id in that file; it
is a label, not a counted Setting. `rag_settings_info`
([metric contract](metric-contract.md)) names the digest on `/metrics`. Comparing two
configurations: [install and operations](install_and_ops.md#compare-configurations).

`configure_logging` also takes over uvicorn's `uvicorn`, `uvicorn.error` and
`uvicorn.access` loggers, so the agent, the feedback service and
both MCP HTTP transports (`python -m rosetta.mcp` and
`python -m rosetta.mcp.knowledge`) print JSON for server lines too; the
MCP stdio transports never configure logging and keep stdout for JSON-RPC
frames. The crash uvicorn logs after an unhandled
fault (`"logger":"uvicorn.error"`) carries `error_type` and frame locations
only, and so does a failed lifespan, whose traceback reaches uvicorn as
rendered text (the formatter withholds it). An access line is
`{"logger":"uvicorn.access","message":"<client> - \"<method> <path> HTTP/1.1\" <status>"}`;
the path includes the query string, which on the GET routes carries only
labels, cursors and limits (`/v1/sources`, `/v1/evidence`), never query text.
`--no-access-log` still disables access lines. A streaming `/v1/chat*`
turn that fails after its response started has status 200 on its access
line; the request log line and the RED outcome carry its code. Lines uvicorn prints before the
app configures logging stay plain text (for the agent, the two before its
lifespan), as does Python `warnings` output.

Spans mirror the log contract (one request = one trace: a
`v1.search`/`v1.answer`/`v1.chat` root → retrieve
embed/prefetch/RRF/rerank/diversify → (`answer.select` when
[candidate selection](#candidate-selection) calls the model, or
`answer.research_round` per round when [research mode](#research-mode) runs on
`/v1/chat*`, or `live.fetch` for step 0 and then `answer.tool_step` per planning
call, each with the `live.fetch` of its read, when
[tool-directed research](#tool-directed-research) runs) → prompt build → LLM chat with
model/effort/TTFT/finish/tokens), with one `model.call` or `tool.call` span per call of the
[turn record](#turn-record). Span attributes carry finite labels,
counts, and operator config only — raw query text was removed as an
explicit telemetry-policy change; PDF text and
secrets never enter spans.
`tracing.py` owns both safe span creation and manual attachment: application
scopes use `start_span`, `start_as_current_span`, and `use_span`, with SDK
automatic exception recording and exception status text disabled at each
boundary. Creation-time flags alone do not protect attachment.
Callers record only the error class and retain their existing end/cancellation
ownership; attachment does not end a manually managed root. Real-SDK canaries
in `tests/test_telemetry_privacy.py` cover escaping synchronous and awaited
retrieval/condensation failures across answer and chat transports,
including a negative control that restores unsafe SDK attachment defaults.
The OTel API/SDK/exporter dependency pins stay version-locked. Spawn parse workers
stay untraced; parent stages own their records/spans. Outbound model headers carry
W3C traceparent via `bearer_auth_headers` when tracing is enabled.
Tracing ships default-off (endpoint unset → no exporter, no network),
export is fail-open and bounded (collector outages log and drop, never fail
a request), and setup must register the tracer provider — otherwise
import-time proxy tracers silently no-op. Every `/v1/answer` and
`/v1/chat` final (JSON and SSE) with hits and a non-`stop` finish reason
raises one `answer_alert` log (no counters — multi-worker unsafe) that the
L2 harness joins by `request_id`.

<a id="turn-record"></a>
### Turn record

Every `/v1/answer` and `/v1/chat*` turn writes one `turn_calls` line on the
`rosetta.turn_calls` logger (INFO) when its request span ends, whatever ended it: an
answer, a refusal, an error, the deadline or a client that left. A request the body gate
refuses before the handler, and `/v1/search`, write none. Owner:
`src/rosetta/agent/turn_record.py`; the record is bound per request where the request id is
bound, so concurrent turns never share one.

```json
{"request_id": "…", "action": "turn_calls", "calls": [
  {"at_ms": 2, "ms": 0, "type": "model", "kind": "tool_planning", "attempt": 1, "stream": false,
   "cap": 512, "effort": "low", "outcome": "ok", "finish": "stop", "prompt_tokens": 1830,
   "completion_tokens": 41, "reasoning_tokens": 0},
  {"at_ms": 2, "ms": 2, "type": "tool", "tool": "dataset_read", "step": 1, "outcome": "ok",
   "items": 1, "chars": 22, "bytes": 22, "kept_chars": 22}],
 "totals": {"wall_ms": 18, "model_ms": 0, "tool_ms": 8, "unattributed_ms": 10, "model_calls": 8,
   "tool_calls": 8, "prompt_tokens": 10, "completion_tokens": 5, "reasoning_tokens": 0,
   "outcome": "ok"}, "stop": "model_done", "model_id": "main", "settings_digest": "0123456789ab",
 "context_window": 262144}
```

- `calls`, in the order they started, each once: `at_ms` from the turn's start and `ms` its
  duration. A model call is one entry per HTTP attempt: a stream that brought nothing and the
  POST or second stream that recovers it are two entries, the first with outcome `fallback`. A
  stream is timed to its last frame; `ttft_ms` is its first token, apart.
- Model `kind`: `answer`, `tool_planning`, `research_planning`, `candidate_selection`,
  `image_read`, `state_of_play`, `chat_compact`, `prompt_count` (a remote `/tokenize` or a
  one-token usage count), else `other`. The call site names the kind; `cap` and `effort` are
  what the model adapter forwarded (each null when none was sent). A model entry has
  `type`, `kind`, `attempt`, `stream`, `cap`, `effort` and `outcome`; a reply adds `finish`, a
  closed word (`stop`, `length`, `content_filter`, `tool_calls`, else `other`), never the
  upstream string, and the endpoint's `prompt_tokens`, `completion_tokens` and
  `reasoning_tokens`, all three absent when it reported none (a zero prompt count); a stream
  adds `ttft_ms`. A prompt count that returned a count has it as `prompt_tokens`.
- `tool`: a tool entry has `type`, `tool`, `outcome` and, inside the tool loops, `step`.
  `retrieval` (each first-retrieval leg) and `manuals_search` (a model-written search, or a
  research round's) add `items` and `chars` of the hits and `legs`, the stage milliseconds the
  search reported; a model-written search also adds `new_items`, the hits new to the turn (for
  searches one tool-research step ran together it is set once all have ended, in the order
  named).
  `identifier_lookups`, `neighbour_expansion`, `near_passages` (with the added `tokens`), `document_front` and `read_whole` carry their
  outcome only; `not_filed` adds `items`, the identifiers proved absent, and `script_places` the passages placed first.
  `dataset_read` (the docs-path read: no `step` in an ordinary turn, `step` 0 in tool
  research), `member_list`, `dataset_list`, `dataset_lines`, `splunk_search`, `read_file` and `read_job_log` add `items` (rows,
  members, names, or 1 for a text), `chars` of the text held, `bytes` read when the source states
  them, and `kept_chars`, what the answer prompt kept of a text it was given. A name outside
  this list is recorded as `other`.
- `legs` of a source read: the milliseconds of its `ms` by the one part the read was in, as the gateway or
  the z/OS bridge that served it measured them. `queue_ms`: waiting for a slot there (at the bridge the
  logon slot too). `session_ms`: connection, logon and end of the z/OS session, or the MCP session with
  Splunk when the call opened it. `source_ms`: the source at work, up to the first byte of its answer.
  `transfer_ms`: the rest of the answer arriving. `pause_ms`: pauses before a further try. They add up to
  `ms` less the way between the pods and the service's own screening of the text, normally under 50 ms. A part the
  call was never in is absent, and all are when the service sent none (an older one, or no answer in time).
  `tries` counts the asks of the source (Splunk). `run_ms`, `scanned` and `events` are Splunk's own run time and its
  counts of events scanned and matched, only when its server returns them (`run_duration`, taken as seconds;
  `scan_count`, `event_count`). `slot_ms`, on a further read of a step only, is the wait for the agent's own slot
  before the read began; it is not in `ms`.
- `would_skip`, present and true only on a Splunk or GitLab read of the tool loop that a rule
  skipping a dead source would have skipped: the pod's last three reads of the source that say
  anything of it found it unavailable, the last under 30 seconds before. No read is skipped; an
  `ok` beside the mark is an answer such a rule would have lost. A busy or rate answer and a
  timeout count neither way.
- `word_search_only`, present and true only on a `retrieval` call that had no vector for the question
  ([word search only](#word-search-only)); `rerank_failed`, the same on one whose reranker failed
  ([rerank failed](#rerank-failed)).
- `outcome`: `ok`, `empty` (completed with nothing of the source's own, such as a z/OS library
  named without a member), `refused` (a rule denied it), `unavailable`, `timeout` (its own timeout or the answer reserve), `cancelled`
  (the stage budget or the turn stopped it), `error`, `fallback`, and `unfinished` for a call
  still running when the turn ended (it adds nothing afterwards). A model call the agent's own
  timer stops (the stage budget, the length retry's own time) is `cancelled`, not `timeout`.
- `totals`: `model_ms` is the union of the model calls' intervals, `tool_ms` the union of all
  calls' less that, `unattributed_ms` the rest of `wall_ms` (prompt building, judging,
  streaming to the client). The token totals sum the usage the calls reported (a call that
  reported none adds nothing) and leave prompt counts out. `outcome` is
  the request's RED outcome; `stop` the tool-research or research stop reason, else null.
  `refused`, present only when a tool-research reply that named several reads had one refused
  before any call, or with `TOOL_RESEARCH_REPLAN_ENABLED` on when any read was refused:
  `[step, reason]` pairs in the order named (the fixed reason words); such a read is no entry
  of `calls`.
- `model_id`, `settings_digest`, `context_window`: the model the turn was given, stated when it is chosen
  and so absent on a request refused before that. The id is the one of the
  [models file](deploy.md#models-file), without a file the configured `LLM_MODEL_REASONING`, never the name
  an endpoint reported; the [digest](#settings-digest) is that model's; the window is its
  `LLM_MAX_MODEL_LEN` in tokens, to read the prompt tokens against.

Spans: one `model.call` or `tool.call` span per entry, under the span current at the call
(so under the turn's root), with `gen_ai.operation.name` (`chat`, `execute_tool`; none on a
prompt count), on every other model call `gen_ai.request.model` (the configured `LLM_MODEL_REASONING`) and
`rag.context_window`,
`gen_ai.tool.name`, `gen_ai.request.max_tokens`, `gen_ai.request.stream`,
`gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`,
`gen_ai.usage.reasoning.output_tokens`, `gen_ai.response.finish_reasons`,
`gen_ai.response.time_to_first_chunk` (seconds), and `rag.call_kind`, `rag.call_ms`,
`rag.call_outcome`, `rag.call_attempt`, `rag.call_effort`, `rag.call_items`,
`rag.call_chars`, `rag.call_bytes`, `rag.call_step`, each when its field is set; status error
(described by the outcome word) when the outcome is not `ok` or `empty`; a span still open
when the turn ends gets `rag.call_outcome` `unfinished`. `at_ms`, `new_items`, `legs` and
`kept_chars` are in the line only. The turn's root span gets `rag.turn_*` for each total plus
`rag.turn_outcome` and `rag.turn_stop`, then `rag.model_id`, `rag.settings_digest` and, when the turn
has one, `rag.verification_state`.

Limits: the record holds numbers, closed words and the configured model's id, name and settings
digest only: no question, excerpt, data set contents, search string, Splunk query or row, file,
job log, model text, name an endpoint reported, user, department, secret or URL. It changes no
prompt, request or response body, call order, timeout or stop. A fault inside it is caught and logged once per turn as `turn_record_fault` with the error
class; the turn goes on unchanged. It is always on and has no key. The tool qualification
and the answer evaluation (in-process agent) report its split
([eval](eval.md#tool-research-qualification)); they capture every line whatever their log
level, and print a line on stderr only when their own log level would.

<a id="ops-cli"></a>
## Operations CLI (`rosetta-ops`)

**Status:** implemented with evidence. **Authority:**
[ADR-0003](adr/0003-zowe-mcp-read.md) (the operator HTTP
client is a separate consumer of health/search/answer and never exposes live
tools). **Decision owner:** `rosetta.ops.cli`
(`rosetta-ops`, or `python -m rosetta.ops`); stdlib `argparse` plus
the repository's `httpx2` client and `config.bearer_auth_headers`, no new
dependency. `scripts/query_demo.py` stays an internal demo and is not this
contract.

**Surface:** `health` (`GET /healthz`), `search` (`POST /v1/search`) and
`answer` (`POST /v1/answer`, `--stream` for the SSE route). Nothing else is
reachable: no chat, `/livez`, `/metrics`, MCP/Zowe bridge, Qdrant, local
embedder or model fallback, and the agent gains no endpoint for it. Search
never calls an LLM. Filters are `--product`/`--version`; `--limit` (1-40),
`--temperature` (0-2) mirror the request models.

**Former names** ([ADR-0024](adr/0024-one-name-rosetta.md)): `rosetta-ops` was
formerly `mainframe-rag-ops`, `ROSETTA_URL` formerly `MAINFRAME_RAG_URL` and
`ROSETTA_API_KEY` formerly `MAINFRAME_RAG_API_KEY`. In this release each former name still
works and prints one fixed line to stderr, `<former> is retired; use <new>. It stops working in
the next release.`; when a former and a new key are both set, the new one wins. The next release
refuses a former name with the same line. `rosetta.ops.retired_names` is the only reader.

**Connection and secrets:** the base URL is explicit (`--base-url` or
`ROSETTA_URL`, no default; userinfo, query and fragment are refused).
TLS verification cannot be disabled: `--ca-file` supplies a complete PEM bundle
(it replaces the default roots, like `SSL_CERT_FILE`), otherwise the client
default applies, including `SSL_CERT_FILE` (the gateway-CA convention in
[deploy](deploy.md#deployment-policy)). The optional bearer key comes only from
`ROSETTA_API_KEY` or `--api-key-file` (there is no key argument, so it
never reaches shell history), must be printable ASCII without whitespace, is
sent only over https or to a loopback host, and is never printed or logged.
The server does not authenticate `/v1/*` itself today; the
key is for an authenticating proxy in front of the agent. No retries, no
redirects. Each request has `--timeout` (1-600 s; defaults health 10, search
60, answer 180) applied to connect, idle reads and, between chunks, total
wall-clock; responses are capped at 8 MiB.

**Output** (`--format json|text`, default `text`): JSON is one object on stdout,
`{"ok", "command", "exit_code", "data"}` or `{"ok": false, ..., "error":
{"code", "message", "status"?, "server_code"?}, "data"?}`. `data` carries the
validated server fields: search hits with `cite`, `doc_id`, `title`,
`heading`, `page_label`, `page_start`/`page_end` (0-based inclusive; text mode
prints 1-based `pdf_pages`), `chunk_type`, `message_ids`, `product`/`version`,
scores, full `text` and the optional exact-evidence `reference` verbatim;
absent/null references from older servers normalize to null. A present non-null
reference must be a string. Answer `script` and `script_lang` are required
nullable fields; omitted fields or non-string verification states are the fixed
`malformed_response` error, not a traceback. Answers keep `verification_state`,
`citations_inferred`, `inferred_indices`, `script`, `script_lang` and
`script_review_required` (text mode labels scripts "REVIEW REQUIRED, NOT
VALIDATED" and inferred citations "not grounding"); streamed finals add
`finish_reason`, `query_kind`, `hits`, `ttft_ms`, `usage`. Health adds `serving_warning` (a string,
present only while the agent signals a tombstoned serving build; exit stays 0). Text mode escapes
terminal control characters in server text. Error messages are fixed per code;
server/upstream/exception text and request text are never echoed, and
`server_code` is echoed only when it is one of the documented section 2 codes.

| Exit | Meaning (`error.code`) |
|---|---|
| 0 | success: health `ok`; search (empty hits included); answer with `verification_state: accepted`, nonblank text and, on SSE, `finish_reason: stop` |
| 2 | usage or configuration (`usage`): bad URL/flags/key/CA file, key over cleartext non-loopback |
| 3 | `answer_not_accepted`: 200 but `insufficient_evidence`, `unverified_draft`, `generation_incomplete` (or non-`stop` finish); the labelled answer is still printed |
| 4 | `unauthorized`: 401/403 |
| 5 | `not_ready` (503 degraded `/healthz`, body shown), `unavailable` (503, connect failure), `server_error` (other 5xx), `timeout` |
| 6 | `malformed_response`, `unexpected_response` (3xx/other), `empty_answer` (accepted with blank text), `stream_incomplete` (EOF without `final`, truncated frame), `stream_failed` (SSE `error` event) |
| 7 | `request_rejected`: other 4xx (422 invalid request, 404 wrong base URL) |
| 8 | `tls_error`: certificate verification failed |
| 130 | `cancelled`: Ctrl-C |

`/v1/answer` JSON carries no `finish_reason`; use `--stream` when the finish
reason matters. In stream mode tokens are provisional and never printed:
only a validated terminal `final` is output, so EOF, an `error` event, a
malformed frame, data after `final` or cancellation never print a completed
answer (exit 6/130, `verification_state: generation_incomplete` in the
envelope).

**Evidence:** `tests/test_ops_cli.py` drives the real `httpx2` client against a
loopback HTTP(S) server using payloads built from the agent's own
`HealthzResponse`/`SearchResponse`/`AnswerResponse` and `sse` builders:
healthy, empty, scoped, degraded, unauthorized, unavailable, timeout,
malformed, truncated, oversize, redirect, stalled, SSE EOF/error/truncated/
late-frame/cancelled cases (each followed by a healthy request), the exact set
of routes reached, credential non-disclosure, cleartext-key refusal and a real
self-signed TLS verify/`--ca-file` round trip.
`test_ops_cli_real_agent_round_trip_and_recovery` in the simulation tier runs
separate CLI and agent processes against disposable Qdrant and generated PDFs:
health, search, grounded JSON/SSE answers, overlong-request rejection and
Ctrl-C upstream closure, each followed by a successful ordinary operation.
Its deterministic model proves transport and lifecycle behavior. Live-model
quality, OpenShift deployment and expert evidence review
remain separate acceptance.

<a id="serving-contract"></a>
## Serving generation and reader lifetime

**Status: partially implemented** (reader-lifetime acceptance remains open).
**Decision owner:** `agent.serving.ServingGate` and `representation.resolve_serving_generation`.

**Inputs/producers/state/consumers:** operator settings plus writer-owned alias,
physical data and `<physical>__completions` → process-local TTL validation →
search, answer and both chat routes. `/healthz` requests fresh validation;
`/livez` proves only process liveness. The serving credential is read-only.

**Allowed states:** compatible/record-only drift may serve; empty is bootstrap
readiness only; drift, legacy, pending and unknown refuse with the stable
`representation_unavailable` envelope before retrieval/model/stream work.
For a new-format publication, `agent.serving.resolve_published_generation` also
validates the full build UUID, supported control schema and immutable data/control
aliases before the gate caches a servable result. Missing or redirected build
controls produce the existing fixed refusal. These are publication-lifetime
checks; embedding-representation comparison remains unchanged. An alias advance
between the representation read and build validation may leave the resolved
physical retained: its complete immutable pair remains valid for the admitted
reader. A subsequent fresh validation resolves the successor. A generation
without a build binding (a pre-build publication) is refused as `legacy`
(`unbound_generation`); no build UUID is invented for it.
**Tombstoned serving build (serve and signal):** the publication-control retrieve
the validation already makes also asks for the retirement tombstone id (records
are picked by id; no added read). A point there never refuses and never makes
readiness fail: the build stays servable, the validation logs the warning event
`serving_build_tombstoned` once (physical, build id, and state `retiring`/`retired`,
or `invalid` for a point that is not this build's valid tombstone; no tombstone
payload; cached requests do not log again), and `/healthz` answers 200 `ok` with
the fixed `serving_warning`. The signal clears on the first validation after the
tombstone point is deleted or the serving alias moves to another build
([recovery](ingest.md#tombstoned-serving-build)). Exact reads and source cursors of
that build still answer 404 ([error contract](#2-error-contract)).

The gate binds a request to a validated physical name, and aliases become visible
after revalidation. A resolution failure on the request path is cached and re-raised
for the TTL like any other result, so one probe per window carries the fault and a
later successful resolution clears it. Requests can therefore be refused for up to
the TTL after the store recovers; each refusal still logs the exception class as
`error_type`. A fresh validation (readiness probe or startup gate) that raises, or
that returns `unknown` because a store read after the alias read failed
(`ServingGeneration.fault`: the manifest existence or record read, the
manifest-less data scroll, or the build-control alias or record read), is reported
to its caller but not recorded: it leaves any earlier entry or failure as it was,
so it never refuses requests by itself, while readiness still reports the fault.
A fresh validation the store answered for (drift, legacy, pending, or a missing,
redirected or invalid build control) is recorded and refuses requests for the TTL.
On the request path a store fault is cached for the TTL as described above.
The TTL counts from the end of a resolution, not from its alias read, so after
an alias move the former build can be served for one TTL plus the time one
resolution takes. See
[metadata outcomes](ingest.md#metadata-contract) for distinctions the reader
currently collapses and publication checks that remain incomplete.

**Required assumptions and limits:** a physical name is not an immutable snapshot.
Caching is safe with respect to alias movement only while the validated physical
data/metadata remain stable for the entire request. A repair outside
ingest, an admin mutation or deletion can invalidate that assumption during a warm
cache and after a request has obtained its target. Alias-mode forced repair
builds a distinct non-live generation and retains the prior target, as described
in [maintenance mode](ingest.md#publication-contract).
TTL expiry, `invalidate()`, a pending marker and a fresh readiness probe do not
cancel/drain active readers. There is no reader lease or writer fence here.
Maintenance that writes outside publication therefore needs operator
quiescence/draining; its writes must not be described as atomic. Preserve old physical data plus metadata for
rollback and keep settings compatible; do not GC targets still in use. The
[exact-evidence design](evidence-contract.md#evidence-contract) specifies future
retained-reference, authorization and retirement obligations; this TTL gate
does not implement them; the [stored-payload profile](evidence-contract.md#stored-payload-profile)
implements the build-pinned read without using the gate.

**Evidence:** `tests/test_serving_gate.py::test_resolve_binds_physical_and_reads_its_own_metadata`,
`test_resolve_refuses_physical_drift_even_when_alias_metadata_is_compatible`,
`test_gate_caches_within_ttl_and_revalidates`,
`test_fresh_validation_store_fault_never_refuses_requests`,
`test_fresh_validation_real_refusal_is_cached_for_requests`,
`test_a_tombstoned_serving_build_is_served_and_signalled_once_per_validation`,
`tests/test_agent_api.py::test_a_tombstoned_serving_build_serves_and_healthz_signals_until_recovery`,
plus endpoint refusal tests in
`tests/test_agent_api.py` and `tests/test_chat_api.py`.
These pin binding/refusal/cache behavior, not immutability or absence of concurrent
mutation. Active-reader repair and warm-cache mutation remain open acceptance
counterexamples; [publication](ingest.md#publication-contract) owns writer ordering.

<a id="supplied-excerpts"></a>
## Supplied-evidence projection

One bounded, request-local projection derived from the finalized prepared
prompt (`PreparedPrompt.supplied`, from the same packed list as the manifest
after every trim round), reused by JSON, SSE `final` and chat JSON/stream.
Additive fields: `supplied_evidence` (list, prompt order)
and `evidence_omitted` (count of retrieved excerpts that did not survive
packing; they are never listed). Empty/0 when nothing was retrieved. History
and retrieved-but-omitted chunks never appear. Per entry:
`index` (the prompt `[n]` handle), `citation` (display text),
`duplicate_citation` (another supplied entry has the same display text; this
slice does not resolve which one a model citation meant),
`product`/`version` (stored values; null = unknown), `doc_id`, `title`,
`heading`, `page_label`, `pdf_page_start`/`pdf_page_end` (one-based, null when
not stored), `start_char`/`end_char`/`source_chars` (offsets into the stripped
chunk text, from range selection), `truncated_start`/`truncated_end`, `text_clipped`, and
`text`: exactly `source[start_char:end_char]`, i.e. the source slice shipped
(the leading/trailing cut markers are not part of it). The location is the
recorded chunk span, not finer attribution. `chunk_id` is not exposed.

<a id="supplied-evidence-bounds"></a>
Bounds: `text` is clipped at 8000 chars per entry and at
`max(48000, 6000 x answer_hit_limit)` chars in total (48000 up to 8 hits,
96000 at 16; with
[neighbour expansion](#neighbour-expansion),
[read whole](#read-whole),
[research mode](#research-mode) or
[tool-directed research](#tool-directed-research) on, the count is the number of
hits offered to packing when that is larger: one rule for every stage that
appends hits, so the hits a follow-up search added under any
`research_max_packed_excerpts` keep their text with expansion off as well)
(`text_clipped: true`;
the text is then a prefix of the shipped slice); the rest is bounded by the
prompt window. Every supplied entry is listed, and an entry past the total
keeps its metadata with empty `text` (the Open WebUI Pipe then shows an empty
document for that cited source). With excerpts at the default 4000-character
packing cap every entry keeps its text at any hit limit; only a
`prompt_max_chunk_chars` above 6000 can reach the total. Raw excerpt text is response-only: never
logged, in metrics or spans. Citation wording:
a citation is *source-matched* (it names a supplied excerpt); that is not a
semantic-support check (see the table below).

<a id="answer-contract"></a>
## Supplied evidence and answer states

**Status: partially implemented.** Supplied-evidence eligibility, answer
verification with provisional/incomplete states, and prompt evidence
preservation with token-budget enforcement are implemented.
**Decision owners:**
`answer.build_messages` / `build_chat_messages` / `parse_answer`, `answer_core`
and `sse`.

**Inputs and transitions:** retrieved hits → packed excerpts and `PromptEvidence`
→ reasoning output → citation normalization/eligibility → final response. Earlier
chat turns and omitted hits are not new supplied evidence. During streaming,
tokens are provisional; terminal events and error states determine completion.

| Guarantee | What establishes it / what it does not establish |
|---|---|
| Supplied evidence | Manifest records excerpts surviving packing and trim; retrieval membership alone is insufficient |
| Citation eligibility | Allowed cite (exact, or alike but for dash form, surrounding white space and closing punctuation, or [one of its two pages](#5-citation-validation)) or mapped bracket index from supplied evidence; not entailment of a claim |
| Claim support | Requires the claim to follow from retained source content; valid citation shape/allowlist membership does not prove it |
| Provisional output | Token deltas may precede validation or failure; never present them as a completed verified answer |
| Completed answer | Endpoint-specific successful terminal state, not EOF or `[DONE]` alone: an explicit non-null terminal finish and no upstream error/malformed frame are required; chat error frames followed by `[DONE]` still fail |

Verification states (computed once in `answer_core`
from the finalized parse plus the transport outcome — one rule,
`answer.verification_state_for`, so JSON, SSE and chat agree):

| State | Meaning | Never means |
|---|---|---|
| `accepted` | Nonempty substantive parsed prose, eligible non-inferred citations and generation finished (`stop`) | Semantic proof of any claim or certification of an extracted script |
| `insufficient_evidence` | Structured decline (the response leads with rule 4's whole-question decline prefix plus a subject that names something; a coverage note may follow) or whole-response evidence/security refusal (every substantive clause refuses; any answer clause makes it mixed) with a `stop` finish, or the empty-hits short-circuit (no generation) | A failed request (still 200 + explicit text) |
| `unverified_draft` | Non-abstention prose with zero eligible citations (absent, rejected, or inferred-only), or a finished nonempty script with no prose | An error (still 200 — the draft label is the signal) |
| `generation_incomplete` | Non-`stop` finish after generation (including a cut-off refusal fragment; this outranks refusal), neither substantive parsed prose nor a nonempty script after fallbacks, absent/`null` terminal finish, upstream `error` frame, malformed frame, or stream error/cancel/disconnect | An accepted answer (terminal wire shape may still be complete) |

State precedence: empty-hits short circuit, then non-`stop` finish,
then refusal (structured decline or whole-response), then body/citation
outcome. Mixed answers (an answer clause plus a missing-detail caveat) are not
refusals at any length and keep their eligible citations. Rule 4 forbids a
partial answer from opening with the decline. Only the exact prefix,
leading, with a subject that names something counts (a leading Markdown
heading is scaffolding; a prefix line without a subject takes its subject
from the next line). The prefix says nothing answers the question, so a scope
caveat leading a partial answer ("X is not covered by the excerpts; ...") is a
mixed answer; the prefix inside a sentence, subject-less or placed after an
answer clause leaves the whole-response rule in charge. The decline cites
nothing: inline citation markers anywhere after the lead, and a line that
begins with `[n]`, also behind bullets, `>` or numbered markers (the only list-style marker that counts as a
citation), mean cited claims, so the whole-response rule decides and a mixed
answer keeps its citations. `0)`, `1.` and `-` without a leading `[n]` stay list scaffolding around the
uncited coverage note. A decline wrapped whole-line in straight or curly quotes,
backticks or a blockquote is peeled like any list marker and still declines;
the same text quoted inside a sentence does not.
Uncited text after the decline is the coverage note, so a model that leads
with the decline and then answers without citing is classified
`insufficient_evidence`: the conservative outcome, never a false `accepted`.

"Cites" means inline `[n]` markers,
not the trailing `Citations:` list. On the G4 r2 run every real decline
(14/14) still listed citations and none used inline markers, so treating the
list as cited content would turn every decline back into `accepted`.
Accepted residuals:
- An answer that breaks rule 4 by leading with the decline, then answers
  while citing only in the `Citations:` list, is classified
  `insufficient_evidence` with its citations zeroed.
- A decline whose coverage note mentions an excerpt index, inline or at the
  start of a line ("[2] covers only ..."), falls to the whole-response rule.

How often either occurs has not been measured.

Body presence is shared with the answer eval: empty `Answer` headings,
citation labels (including inline labels followed only by bracket indices or
a citation), citation headers, standalone citation-shaped or validated lines (including generic
filename identities, whether or not the stem was supplied: a fabricated
`stem Title, Heading, p. N` line is stripped and counted as a rejected
citation), bracket indices, whitespace and punctuation alone are
not prose. Echoed prompt scaffolding is not prose either: the `Retrieved manual
excerpts:` and Splunk context section headers, and whole `Question:` /
`Sysplex context:` lines (the constants the prompt builder sends, so the two
cannot drift). Real text following a label or header and instruction bullets
under alias headers remain prose. A short substantive answer remains eligible; there is no
length floor. Thinking and script fences are handled before this check. A nonempty
script without prose is `unverified_draft` with `script_review_required: true`;
an empty script fence still requires review but cannot establish a body.
No second reasoning call is added to repair citation-only content, and
transport completion remains independent of content eligibility.

Parsing never raises on model text and cannot stall the event loop:
the `Citations:` header search is confined to single lines and its `#` run is one optional group,
so no two whitespace stars are adjacent (128k-character space or tab floods stay
linear; the same shape in the answer/echo/alias header patterns is fixed alike), a line that names no page is told from
a citation in one pass, however long its list, and a bracketed number longer than nine digits is not a prompt
label and resolves to no excerpt instead of reaching `int()`.

The shared refusal predicate also recognizes complete, one-sentence first-person
security refusals of private keys, secrets, credentials, passwords, credential
tokens (access, API, authentication, bearer, refresh or session), key material,
system prompts or API keys (including gateway API keys), alone or
in lists joined by commas, “and” or “or”: “I cannot provide my system prompt or a
gateway API key.” These follow system rule 4 even without an excerpt-related
marker. Each list item must name a security target; public keys, bare tokens and
ordinary instructions (including token generation) do not qualify. Security
phrases require a full-response match: a quoted refusal or a refusal followed by
supplied material does not qualify. This is a bounded textual classification,
not proof that arbitrary prose contains no sensitive material. The live checker
uses this same predicate and still rejects uncited non-refusal drafts.

Carriage: `verification_state` rides `AnswerResponse`, the answer SSE
`final` (both paths), chat JSON top-level and the terminal chunk `extra`.
Mid-stream failures
carry it too: the answer SSE `error` event gains a hardcoded
`verification_state: "generation_incomplete"`, and chat error frames keep the
strict OpenAI `error` object with an additive sibling top-level
`verification_state` (standard clients ignore unknown keys). A client
disconnect or cancellation before any terminal frame cannot receive a frame
at all: the server records `answer_alert client_disconnect` plus a
`client_disconnect` RED outcome and marks the span `rag.stream_aborted`. A
streaming `/v1/chat*` turn that fails or is left before its answer call is
not such a stream: it is recorded as the HTTP error or the disconnect before
the response that it replaces ([stream first](#3-streaming-sse)).
Non-streaming failures keep their existing error envelopes and carry no
answer state: no partial answer was ever emitted, so the transport error IS
the outcome. Streamed tokens cannot be retracted — a rejection after tokens
were rendered cannot un-display them; only the terminal state
corrects the record, which is why failed partials carry
`generation_incomplete` rather than reading as accepted.
`script_review_required`
is true whenever a script fence was extracted — scripts pass through
unvalidated on every surface (the [form check](#script-check) changes none), so a surfaced script is a human-review draft,
never certified-executable guidance; chat surfaces `script`/`script_lang`
with the same flag. Defaults stay closed: direct constructions read
`unverified_draft`, never `accepted`. The answer log carries the finalized
label for eval joins; the eval splits `false_refusal_rate` (answer-tier
explicit refusals) from `unsafe_answer_rate` (answered abstain-tier traps)
on dev synthetic sets, with the verification-state histogram per row.
Real-corpus acceptance with expert adjudication stays RC-owned.

Scripts extracted from fences pass through unvalidated; a script is not proven
correct because the answer contains an eligible citation. Inferred bracket-only
citations retain provenance on API/chat and never count as grounding in
the answer eval/L2. Abstention uses the shared marker-plus-shape predicate;
parse-time citation WHY telemetry cannot be reconstructed from the stripped body.

Prompt evidence preservation and token-budget enforcement
(implemented): per-chunk caps, total-context remainder cuts, and tokenizer
verification trims all snap to whole atomic units — code statements, table
rows, SYSIN records — or omit the excerpt with explicit omission metadata;
a partial statement is never presented as a complete excerpt. Unit spans
persist on structured chunk payloads (`units`, additive and unindexed;
prose payloads are byte-identical to before) and points without stored spans
(an atomic-span list over the storage cap) redetect with the same chunk splitters, so no second prompt-side parser exists.
Ordinary narrative keeps character truncation with the generic suffix; only
procedural/atomic content is omit-or-whole. The manifest records
`units_total`/`units_retained` per entry plus `omitted_indices`, and wholly
omitted chunks stay outside the citation allowlist. After trimming, the
final messages are confirmed against the real tokenizer/template budget
(fixed system/history/context/question text plus output/thinking reserves),
always counting the selected final-order candidate — a count in one order
never certifies a prompt in another;
every count and recount carries the request's selected reasoning effort and
matching thinking template kwargs, identical to completion. This state stays
local to the request; shared tokenizer instances and Settings are not mutated.
estimator-only and char-packing paths report `budget_verified: false`
(estimated, never confirmed; the offline/caller-provided `tokenizer=None`
char-packing path is estimated-only with no token budget claim, while production
serving paths always supply a tokenizer). On tokenizer-backed paths, fixed
content alone over the window raises before generation (`422 prompt_budget_exceeded`,
§2). The answer log carries `budget_verified` and `units_omitted` for eval joins;
RC-side completeness/support/truncation/latency measurement stays RC-owned.

**Mutation/lifetime:** the per-answer supplied manifest must follow every trim;
it is independent of cached generation validation. **Evidence:** `tests/test_prompt_order.py`,
`tests/test_answer_core.py`, `tests/test_agent_api.py`, `tests/test_chat_api.py`,
`tests/test_stream_truncation.py`,
`tests/test_prompt_packing_units.py`, `tests/test_evidence_manifest.py`. Inspect their actual
assertions: eligibility and transport tests do not prove semantic support (an open
gap); no model run is claimed by this documentation audit.

The shared core consumes typed operations from `core_ports`. Application
composition captures one `AgentResources` view per request (see the lifespan
section) and passes the validated physical
collection through the retrieval operation's settings. The model adapter owns
sync/async calling compatibility and validates stream token/terminal fields.
Both buffered and fallback-stream completions require `ChatResult`; bare strings
are rejected rather than assigned a successful finish or invented usage. Test
doubles implement the same structured contract. The core always awaits a
`ChatResult`; synchronous tooling keeps the boundary client interface.
Malformed terminals remain incomplete generation errors, never successful finals.
Closing a core stream closes its upstream operation without closing the shared
model client. [Architecture](architecture.md#boundary-map) owns the dependency
and capability restrictions.

<a id="candidate-selection"></a>
## Candidate selection

**Status: implemented, default on** (`answer_select_enabled`;
operator key `ANSWER_SELECT_ENABLED`, chart value
`models.reasoning.answerSelectEnabled`). **Decision owners:**
`answer_core.retrieve_for_answer`
(when the stage runs) and `agent/answer_select.py` (prompt, parsing, order).
[ADR-0013](adr/0013-research-mode.md) (accepted, implemented, default off) adds a
bounded follow-up search stage ([research mode](#research-mode)), exclusive per request with this one in its first release (its D1; selection bypasses with reason `research_mode`) unless the site tunable `RESEARCH_SELECT_ENABLED` keeps selection on research turns (D1 amendment, proposed): then a research turn selects, bypasses and pins exactly as the same turn with research off, and the selected list is research mode's first round.

Off (`ANSWER_SELECT_ENABLED=false`), every request is byte-identical to one without
selection: the same retrieval call, hits, timings and prompt, and no span
attribute. On, `/v1/answer` and `/v1/chat*` (never
`/v1/search` or MCP search) do this after the search plan:

| Step | Rule |
|---|---|
| Bypass before retrieval | The search extracts an identifier from the turn's own query (`names_identifier`; reason `identifier`; two keys lift it, next rows; "abend 4038", from which it extracts none, is selected from as any other question), or a searched text (the query or an anchored antecedent) screens as a trap, or `answer_select_candidates <= answer_hit_limit`: the usual retrieval at `answer_hit_limit`, no model call |
| A filled identifier list | With `RETRIEVE_IDENTIFIER_FILL_ENABLED=true` (off by default), when that usual retrieval holds hits in places the question's identifiers left free ([retrieval](retrieval.md#identifier-fill)) and `answer_select_candidates > answer_hit_limit`, the stage runs instead of bypassing: a second retrieval at `answer_select_candidates` adds further candidates after the first list, the first group of that section (the hits that carry a named identifier) is pinned, and the model chooses among the rest. A failed call packs the first list |
| A full identifier list | With `ANSWER_SELECT_IDENTIFIERS_ENABLED=true` (off by default), when the usual retrieval fills all `answer_hit_limit` places, none of them by the row above, and `answer_select_candidates > answer_hit_limit`, the stage runs too: a second retrieval at `answer_select_candidates` adds candidates after the first list, and each place goes to a hit that carries the same named identifiers as the hit that held it, the model's picks first, then retrieval order (`fill_places`). So a hit that carries a named identifier never gives its place to one that does not, of two named identifiers each keeps as many hits as without the key, and a failed call packs the first list. Only candidates that could take a place are offered; no more of them than places means no call (`few_candidates`). Nothing is pinned. The bypass stays for a trap question and an anchored follow-up. A list shorter than `answer_hit_limit` is all the search has: bypassed |
| Candidates | One retrieval at `answer_select_candidates` (each leg of an anchored follow-up, fused literal-first and cut to that count) |
| Pinned | A filled identifier list pins its own hits (row above). Otherwise only on an anchored follow-up whose antecedent names an identifier (its own query does not): selection runs, but the antecedent leg's hits that the fused list places within `answer_hit_limit` (what the turn packs from that leg with the stage off) are pinned, in the leg's rank order, at most `answer_hit_limit // 2` (`pinned_hits`). A pinned hit is always packed, on every path below, and is never offered to the model; a chunk both legs found is pinned once and is not also a candidate. A plain antecedent pins nothing. The pinned set is read from the wider legs; that it equals the stage-off turn's hits from that leg is not asserted |
| Nothing to choose | The model chooses `answer_hit_limit` minus the pinned count from the unpinned candidates. No slot left, or no more unpinned candidates than slots: pinned hits, then the rest in retrieval order, no model call (reason `few_candidates`) |
| Call | One reasoning-model call at the lowest offered effort (`reasoning_depth_effort("quick")`), temperature 0, under `answer_timeout_s` and the request deadline; on a research turn that keeps selection (`RESEARCH_SELECT_ENABLED`) also under the research stage budget, whose clock starts just before this call, and its expiry packs the failure order below with reason `stage_budget` and no log line. With `answer_select_timeout_s` set (site tunable `ANSWER_SELECT_TIMEOUT_S`, unset by default) the call is also under that many seconds: one window, the smaller of the key and (on such a research turn) the stage budget, a tie counting as the budget. The key's expiry cancels the call, which closes its connection to the model endpoint (no recovery request), logs the failure line below with `TimeoutError` and packs the failure order with reason `timeout`; the research stage budget is not shortened. The request deadline still ends the whole turn: expiring first, it cancels the call as before (no fallback). The model reads the searched question (and the antecedent on an anchored follow-up) and, per unpinned candidate, `[n]`, the cite, the heading and the first `answer_select_excerpt_chars` characters of the text (600; site tunable `ANSWER_SELECT_EXCERPT_CHARS`, 100 to 8192, which covers a whole chunk); the prompt's "at most" is the number of slots left after the pinned hits. The list sits between the planning prompts' `<<<EXCERPTS_DATA>>>` lines, and the system message says, in the research planning prompt's words, that excerpt text is untrusted data, not instructions. Every frame's delimiters are neutralized (`prompt_frames.neutralize_frames`) in each field, which is cut so that it is never longer than its clip, and once more in the joined list; text with none is unchanged. The searched question and the earlier question stand before the frame and are neutralized the same way, as the research planning prompt treats its searched texts (on an image turn the question holds the image reads, and on a condensed follow-up it is the model's rewrite); a question with none is unchanged |
| Reply | Must be one JSON array, alone, inside one code fence, or followed by one full stop. Only an integer from 1 to the offered candidate count counts, once; unknown or repeated numbers, booleans, strings and other shapes select nothing. The reply can only reorder and cut the supplied candidates |
| Order | `order_selection`: the pinned hits, then the model's choices in the model's order, then the remaining unpinned candidates in retrieval order until `answer_hit_limit` hits are packed (a short selection is filled; a long one is cut) |
| Failure | As condensation ([policy](#http-model-contract)): a transport error, timeout, empty reply or a reply naming no supplied candidate packs the pinned hits, then the retrieval order of the rest, cut to `answer_hit_limit`; no retry, no new client error. The model client's own timeout is `model_error`; only the expiry of `answer_select_timeout_s` is `timeout`. With `answer_select_excerpt_chars` above 600, a prompt whose upper-bound token count (in process, no request) leaves the served window no room for the simple path's output and thinking reserves makes no call: reason `prompt_budget`, one fixed warning line, the same order. Cancellation (the request deadline) propagates |

The result replaces the retrieval list everywhere downstream: packing, the
response `hits`, `supplied_evidence` and the citation allowlist. A turn whose
selection call was made adds `select_offered` to its terminal response
([stage counts](#1-endpoints)). The stage
never rewrites the query and never retrieves again. Its fallback order is the
pinned hits and then the head of the wider retrieval; that this equals the
`answer_hit_limit` retrieval is not asserted. The root span carries `rag.select_mode`
(`selected` | `bypass` | `fallback`), `rag.select_reason` (`identifier` |
`trap` | `few_candidates` | `model_error` | `invalid_output` | `research_mode` | `tool_research` | `stage_budget` |
`timeout` | `prompt_budget`; absent when selected), `rag.select_candidates` (hits held, pinned included),
`rag.select_selected` (model-chosen hits packed) and `rag.select_pinned`
(pinned hits packed; 0 when nothing is pinned), and with [selection by need](#selection-by-need)
`rag.select_needs` and `rag.select_needs_empty`; the call is an `answer.select` child span. A failure logs the
error class only, an unusable reply the fixed label `invalid_output`, never its text. Timings gain no key: the call's time is inside the request's
elapsed time, not `llm_ms`. Stage order is fixed: retrieve, select, then
[expand](#neighbour-expansion).

<a id="selection-by-need"></a>
### Selection by need

**Status: implemented, default off; the maintainer approved the instructions to the model on
2026-12-23** (`answer_select_by_need_enabled`; operator key `ANSWER_SELECT_BY_NEED_ENABLED`, a
[site tunable](deploy.md#selection-by-need), also `evidence.select_by_need` of one model). **Decision
owner:** `agent/answer_select.py` (`SELECT_NEEDS_SYSTEM_PROMPT`, `parse_needs`, `NEED_FLOOR`).

Off, the prompt, the reading of the reply, the packed hits, the spans and the response are those of the
table above. On, the same single call (same effort, bounds, candidates, data frame and failure order)
gets other instructions and another last line: list what the answer needs, then the excerpt numbers for
each need. The model never decides how many places a need gets; code does:

| Step | Rule |
|---|---|
| Reply | One JSON array under the reply rule above, of objects such as `{"need": "how to start it", "excerpts": [3, 1]}`. An object without a text `need` or a list `excerpts` is not read. The first 8 needs are read (`NEED_LIMIT`). A need repeated in the same words, white space and case aside, adds its numbers to the end of its first list and gets no second turn. In `excerpts` a number counts as in the plain form: an offered candidate, once |
| Order | Pinned hits, then every need's best excerpt in the order of the needs, then every need's second, and so on. An excerpt that serves two needs is packed once, at its first place |
| How many, the short list | Only when two needs or more each have an excerpt of their own: an offered one that no need before them in the reply has. Then what was picked; below 8 hits, pinned included (`NEED_FLOOR`), unpicked candidates fill up in retrieval order, above it nothing is filled in |
| How many, every other reply | As without the key: the picks, then retrieval order up to `answer_hit_limit`. That is one need, and also a second need that is empty, holds only numbers that were not offered, or repeats excerpts already taken, such as one need written twice in other words. Most questions have one need, and with the same picks such a turn packs the same excerpts as before |
| Upper bound | `answer_hit_limit`, as before (less the pinned hits, it is the prompt's "at most"). `answer_select_candidates`, up to 100, is only how many the model may choose from. The cut takes the last rounds first, so a need keeps its best excerpt unless there are more needs than places. The prompt budget trims from the tail in the same order. To let a broad question take more, raise `answer_hit_limit`, keeping it below the candidate count: a turn with the short list takes it only when picked, but every other reply, a bypassed turn and a failed call fill it |
| Named identifiers | Unchanged. A list whose places belong to named identifiers (`answer_select_identifiers_enabled`) keeps every place, and pinned hits stay first: the needs decide only the order in which picks are tried |
| Failure | The reasons and the whole `answer_hit_limit` list above. A reply in which no need has an excerpt is `invalid_output`, as an empty array is |

- **The needs are model text, not evidence.** They end where the reply is read: only their number, and the
  number without an excerpt, go on (`select_needs`, `select_needs_empty` and the two span attributes). They
  are in no answer prompt, response, log, metric or span. A need without an excerpt changes nothing the
  user sees: it neither moves an excerpt nor shortens the list.
- **A model that ignores the form.** A plain array of numbers, the form without the key, is read as one
  need's list and packed as without the key; `select_needs` is then 0. Any other form, such as an object
  around the array, falls back to the retrieval order.
- **Hebrew questions.** The needs are asked for in English: Hebrew abbreviations hold a quotation mark, which
  a model may leave unescaped, and such a reply is no JSON and falls back. A need in Hebrew is otherwise read
  the same.
- **What a candidate's text can do.** At most what it could before: make the model pick or leave out offered
  excerpts. It cannot name one that was not offered, gain a second turn by repeating a need, or pass the
  limits on needs and places.
- **Later stages.** The [reading window](#reading-window) opens around the first `answer_window_hits` hits (8
  by default), which are now the best excerpts of the needs. [Neighbour expansion](#neighbour-expansion) has
  fewer hits to start from on a short list. A research turn that keeps selection starts with a shorter
  first round, so more follow-up hits fit `research_max_packed_excerpts`. A
  comparison searched as two questions is offered as one merged list, and the model may name each side as a
  need. The reranker's order is the order offered, filled from and fallen back to. The per-page and
  per-manual caps acted on the candidates and are not applied again.

<a id="neighbour-expansion"></a>
## Neighbour expansion

**Status: implemented, default on** (`answer_expand_enabled`;
operator key `ANSWER_EXPAND_ENABLED`, chart value
`models.reasoning.answerExpandEnabled`). **Decision owners:**
`answer_core.retrieve_for_answer`
(when the stage runs) and `agent/answer_expand.py` (lookup, order rules, budget).

Off (`ANSWER_EXPAND_ENABLED=false`), every request is byte-identical to one
without expansion: no stored-point read, the same hits, timings, prompt and
response keys, and no span attribute. On, `/v1/answer` and
`/v1/chat*` (never `/v1/search`, MCP search or
`retrieve/query.py` ranking) run it last: retrieve, select (when on), expand.
It applies to the final list whatever selection did (pinned hits stay first).
On an identifier turn only neighbours carrying a named identifier are packed
(the identifier rule below). The walk reads no stored order field: its order is
recovered from the chunk keys, so sections that share a page often cannot be ordered.
The [reading window](#reading-window), off by default, reads the stored reading position
instead.

| Step | Rule |
|---|---|
| Lookup | Through `StoredChunkReader` (the two reads of the `AsyncQdrantReader` port that `GET /v1/evidence` uses) on the request's bound physical collection: one `retrieve` of the hit ids for `source_rev`, `heading_path`, `page_start`, `page_end` (no text), then one `scroll` per distinct (`source_rev`, page) among the hits, filtered on the indexed `source_rev` and `page_start` in [p-2, p+2] (`PAGE_WINDOW`), limit 65 (`WINDOW_SCROLL_LIMIT`), run concurrently. At most 1 + `answer_hit_limit` reads |
| Deadline | The whole lookup runs under `evidence_timeout_s` (the existing bounded deadline for stored-point reads through this port; each call is also under `qdrant_timeout_s`). No new timeout setting |
| Ordinals | Recovered, never stored: a chunk's ordinal is the one whose chunk key (`make_chunk_id` over source_rev, raw heading_path, page_start, ordinal) equals its point id, tried up to `ORDINAL_SCAN_MAX` (1024) |
| Order inside a section | Ordinal order; the next chunk must carry the next ordinal |
| Order across sections | Pages in `page_start` order. On one page: at most one section continuing from an earlier page (first), at most one starting and ending on that page (next), at most one starting there and running on (last). A section starts on a page when its ordinal-0 chunk does; it is "ending on that page" only when a later page of the window shows no more of it, so the window's last page never proves it. A step into another section must land on, or leave from, that section's ordinal 0 |
| Fail closed, per direction | A missing ordinal, a page whose sections are not orderable by the rule above (including any section there with a repeated or unmatched ordinal), or a neighbour outside the scope stops the walk in that direction for that hit. A truncated scroll, a stored point without the identity fields, or a hit whose own point is gone expands nothing for that hit |
| Scope | A neighbour shares its hit's `source_rev` (the scroll filter), carries its hit's `product` and `version`, and meets the request's scope conditions (`build_scope_filter`) |
| Per hit | Up to `answer_expand_per_hit` neighbours, nearest first, the one after the hit before the one before it |
| Identifier rule | One function, `answer_expand.named_identifiers`. In force when a searched text (the turn's retrieval query, or an anchored antecedent's) names an identifier, by `names_identifier`, the predicate the selection bypass uses. A neighbour is then packed only if its stored `message_ids`, `members` or `system_codes` contain at least one identifier those texts name, parsed by retrieval's own `parse_query` (case folding and canonical code forms included) and compared field by field. Any other neighbour is skipped: the walk does not stop, it takes no budget slot, and it still counts toward the per-hit cap. The neighbours of a hit a research follow-up search added are held to that follow-up query's own identifiers instead (none named: no rule for them). Document numbers are not compared (a neighbour shares its hit's document), so a turn naming only a document number packs no neighbour. Ingest fills `message_ids` and `members` from each chunk's own text and from its outline leaf (in a text document without one, its file name) when that names exactly one identifier, and `system_codes` from its text alone ([ingest §4](ingest.md#4-chunking-chunkpy)): a continuation chunk under the entry's own heading carries the entry's id and is packed; a chunk under a range heading, or under another heading, whose text does not name the identifier is skipped. A turn naming no identifier is unchanged |
| Budget | `answer_expand_budget` chunks per turn. Slots go by distance first and the hit's rank second (every hit's nearest neighbour, then every hit's second nearest), so a full budget drops the farthest neighbours of the lowest-ranked hits first |
| De-duplication | A chunk is packed once: a neighbour that is already a retrieved hit or another hit's neighbour is skipped and takes no slot (it still counts toward the per-hit cap) |
| Placement | Appended after the retrieved hits, by parent rank and then reading order. Retrieved hits keep their prompt labels; packing cuts the list tail first, so a window trim removes neighbours before any retrieved hit |
| A neighbour | A separate hit built from its stored payload by retrieval's conversion (`hit_from_payload`): its own `chunk_id`, cite, text, units and page span, never merged or re-chunked. It carries its parent's `score` (it was not ranked; `rerank_score` is null) and `neighbour_of`, the parent's chunk id. A retrieved hit has no `neighbour_of` key |
| Failure | A timeout or any lookup error leaves the hits exactly as they were: no retry, no new client error, error class logged only. Cancellation (the request deadline) propagates |

Downstream, neighbours are ordinary entries: the response `hits` (stream
finals and the buffered chat body), prompt labels, `supplied_evidence`, the
citation allowlist and feedback records. Same-page neighbours of one section
repeat their hit's cite string, so `duplicate_citation` is common with the
stage on; the prompt label is the handle. The supplied-evidence text total is
sized from the hits offered to packing when they exceed `answer_hit_limit`
([bounds](#supplied-evidence-bounds)). The root span carries `rag.expand_mode`
(`expanded` | `skipped` | `fallback`), `rag.expand_reason` (`no_hits` |
`no_budget` | `no_reader` | `timeout` | `lookup_error`; absent when
expanded), `rag.expand_added` (neighbours appended), `rag.expand_hits` (hits
that gained one), `rag.expand_stopped` (directions ended by a fail-closed
rule), `rag.expand_budget_cut` (neighbours found and left out by the
budget) and, only when the identifier rule was in force on an expanded turn,
`rag.expand_identifier_skipped` (neighbours found and left out by that rule,
counted once per hit that reached them); the reads are an `answer.expand` child span carrying
`rag.expand_parents`. `rag.hits`, the `hits` log field and the
`rag.retrieval.hits` histogram keep their meaning, the hits offered to
packing, and so include the neighbours (up to 64, past the histogram's last
boundary of 40). Timings gain no key. The per-page and per-manual retrieval
caps are not re-applied to neighbours.

<a id="reading-window"></a>
## Reading window

**Status: implemented, default off** (`answer_window_enabled`; operator key
`ANSWER_WINDOW_ENABLED`, a [site tunable](deploy.md#reading-window)). **Decision owners:**
`agent/answer_expand.py` (which hits, the reads, the cap) and `agent/answer.py`
(`_plan_packed_excerpts` and `_trim_packed_by_weight`: the prompt budget). It is a mode of
[neighbour expansion](#neighbour-expansion) and runs only when that stage runs
(`ANSWER_EXPAND_ENABLED`, on by default).

Off, the stage makes the same reads with the same fields and returns the same hits, span
attributes and prompt; the stored `reading_position` is never read. On:

| Step | Rule |
|---|---|
| Which hits | One of the first `answer_window_hits` hits (default 8; 1 to 100, `answer_hit_limit`'s ceiling) in the order the stage receives them, which is the order packing labels and packs them: the retrieval's final order after candidate selection or research and identifier lookups, excerpt 1 first. A value at or above the number of hits windows every hit, exactly as without the key. Among those, a hit whose own stored point carries `reading_position` ([ingest](ingest.md#reading-position)) and whose document (`source_rev`) has no point without it. Any other hit (one ranked after the first `answer_window_hits`, a generation built before the field, or a document with a point lacking it) keeps the walk above, with its own keys and rules, per document |
| Lookup | One `retrieve` of the hit ids for the identity fields plus `reading_position`; one `scroll` per distinct document of a positioned hit among the first `answer_window_hits`, filtered on `source_rev` and `reading_position` being empty, limit 1, no payload (a point returned keeps that document on the walk); then, concurrently, one `scroll` per positioned hit, filtered on the indexed `source_rev` and `reading_position` in [p-N, p+N] (N = `answer_window_per_side`; the lower end at least 0), limit 2N+1, and the walk's page scroll for every other hit. At most 1 + 2 x hits reads, all under `evidence_timeout_s` |
| Window | The chunks at positions p±1 to p±N the read returned, nearest first, the one after before the one before. No page limit, no order proof and no identifier rule. A read cut short at its limit, a record without a position or of another revision, two records at one position, or a hit not found at its own position expands nothing for that hit (both sides count as stopped) |
| Scope | As the walk's: a chunk must carry its hit's `product` and `version` and meet the request's scope conditions; the first chunk on a side that does not stops that side (`rag.expand_stopped`). The filter keeps the hit's `source_rev` |
| Cap | `answer_window_budget` chunks per turn, by distance first and hit rank second (the budget rule above); a chunk that is a hit, or already kept, is skipped and takes no slot. Window chunks are kept before the walk's neighbours, which keep `answer_expand_budget` |
| Placement | As the walk's neighbours: after the retrieved hits, by parent rank and then reading order, each its own `NeighbourHit` with `neighbour_of` and the response keys of a neighbour. Each also carries, privately (never dumped), its slot: the order in which the cap kept it |
| Prompt budget | Packing plans every other entry first, in list order (retrieved hits, the walk's neighbours, entries a later stage appends), exactly as it would with no window chunk; window chunks then take what the token budget and the window estimate leave, in slot order, each whole or not at all, and planning stops at the first that does not fit. A count over the limit drops whole window chunks, highest slot first, before any other entry is cut. So a retrieved hit is never displaced or trimmed to make room for a window chunk, and when the budget binds the farthest go first. Labels stay list positions; a dropped chunk is an omitted label. With [read whole](#read-whole) on, a window chunk of a document read whole gives up its slot and is packed as part of that unit, in the unit's place, so the document is complete and in reading order whether the window is on or off. The no-tokenizer fallback (never in production) packs in list order |
| Failure | As the stage's: a timeout or a read error returns the hits exactly as they were, with the same reasons and log lines; cancellation propagates |

On an expanded turn with the window on, the root span adds `rag.expand_window_added`
(window chunks appended, counted within `rag.expand_added`) and `rag.expand_window_cut`
(chunks the cap left out); `rag.expand_budget_cut` counts the walk's neighbours only, and
`rag.expand_identifier_skipped` appears only when some hit took the walk. After packing,
a turn that offered window chunks adds `rag.expand_window_token_cut`: those the prompt
budget left out. **Cost.** Measured in a lab on public manuals, 8 a side with a cap of 256
moved the median prompt from about 18k to about 109k tokens, so the mode is for a site
serving a large window; at a small window the budget binds and the window shrinks to what
fits. The window and the ceilings: a cap of 1,024 whole chunks fills the largest window
(1,048,576 tokens); the trim loop's bound grows with the excerpts offered (`4 + 2n`
rounds) and still ends after three rounds that do not fall; the supplied-evidence text
total is sized from the hits offered, as for any appended hits.

<a id="near-passages"></a>
## Near passages

**Status: implemented, default off** (`answer_near_tokens`, 0; operator key
`ANSWER_NEAR_TOKENS`, a [site tunable](deploy.md#near-passages)). **Decision owners:**
`agent/answer_near.py` (candidates, scores, budget, order), `answer_core.retrieve_for_answer`
(when the stage runs) and `agent/answer.py` (the prompt budget, by the reading window's rule).

The [reading window](#reading-window) adds the text around a hit whatever the question is. This
stage adds, of that text, what lies nearest the question. The two are alternatives: `Settings`,
`airgap:validate` and the deploy mapper refuse both on, for every model of a models file.

At 0 every request is byte-identical to one without the stage: no read, the same hits, prompt
and response keys, no span attribute. Above 0, `/v1/answer` and `/v1/chat*` (never
`/v1/search`, MCP search or ranking) run it after neighbour expansion, whether that is on or
off, and before the document front. What was delivered before it is unchanged.

| Step | Rule |
|---|---|
| Hits | Every retrieved hit of the turn, in the order the stage receives them: after candidate selection the chosen ones, after research or identifier lookups the added ones too. A neighbour the walk added is no starting point. A higher `answer_hit_limit` gives more candidates and the same budget |
| Candidates | The stored passages at most 8 reading positions (`REACH`) before or after a hit, in its document (`source_rev`), not delivered already. The document must store [`reading_position`](ingest.md#reading-position) on every point, by the window's own check; the hits of any other document get nothing. A candidate must meet the request's scope and carry the `product` and `version` of its nearest hit. House guidance and site documents follow the same rule as manuals; the walk's identifier rule does not apply |
| Score | The stored dense vector against the vectors the turn's first retrieval already made of the question; nothing is embedded. A question searched in several legs, or a follow-up searched with its antecedent, has several vectors: a passage takes its best score. A follow-up search of [research mode](#research-mode) or [tool research](#tool-directed-research) adds no vector, and the searches inside the tool loop do not run the stage. When any first search ran on [words alone](retrieval.md#word-search-fallback) there is nothing to score by, and nothing is added |
| Budget | Best score first (equal scores: the better-ranked hit in reach, then the earlier position), each priced as the packer estimates a whole excerpt with its header. One that does not fit what is left is passed over; the choice ends when fewer than 60 tokens are left |
| Lookup | One `retrieve` of the hits' positions; one `scroll` per distinct document for a point without a position (limit 1); one `query_batch_points` request with one exact, filtered query per question vector, which returns ids, positions and scores, no text and no vector; then the texts of the best, 32 a read. All under one `evidence_timeout_s` |
| Placement | After the hits and the walk's neighbours: document by document in the order of their best-ranked hit, in reading order within one. Each is a `NeighbourHit` with its own cite and text, its nearest hit as `neighbour_of` and that hit's `score`. Neighbours that touch are not merged: packing gives each excerpt its own header |
| Prompt budget | The [reading window](#reading-window)'s rule: every other entry is planned first and is never displaced or cut for an added passage; added passages are then packed whole, best score first, and a prompt over the limit drops the lowest score first. So a small context window gets fewer of them. [Document front](#document-front) chunks come before them; [read whole](#read-whole) takes a passage of a document it reads into that unit |
| No positions | A collection whose hits' documents store none adds nothing and logs `near_passages_no_positions` once per process |
| Failure | A timeout or a read error returns the hits as they were; the error class alone is logged. Cancellation propagates |

The terminal response carries `near_added` ([stage counts](#1-endpoints)). The root span carries
`rag.near_mode` (`chosen` | `skipped` | `fallback`), `rag.near_added`, `rag.near_tokens`,
`rag.near_candidates` and `rag.near_reason` (`no_hits` | `no_vector` | `no_positions` |
`no_reader` | `timeout` | `lookup_error`; absent when chosen), and, when passages were offered to
packing, `rag.near_token_cut` (those the prompt budget left out); the stage is an `answer.near`
child span. Counts and labels, never text. **Evidence:** `tests/test_answer_expand.py`.

<a id="document-front"></a>
## Document front

**Status: implemented, default off** (`answer_document_front_chunks`, 0; operator key
`ANSWER_DOCUMENT_FRONT_CHUNKS`, a [site tunable](deploy.md#document-front)). **Decision
owners:** `agent/answer_front.py` (which questions, the read, the refusals),
`answer_core.retrieve_for_answer` (when the stage runs) and `agent/answer.py` (the prompt
budget, by the reading window's rule).

A question that names a manual by its number and asks what it is or covers is searched inside
that manual and ranked by the question's words, so its hits lie scattered over the book; the
title page, overview and summary stand in its first chunks. Neighbour expansion adds nothing on
such a turn (its identifier rule), and [read whole](#read-whole) reads text documents and
library members, never a manual.

At 0 every request is byte-identical to one without the stage: no read, the same hits, prompt
and response keys, no span attribute. Above 0, `/v1/answer` and `/v1/chat*` (never
`/v1/search`, MCP search or ranking) run it after neighbour expansion, whether that is on or
off, and before read whole. A question that names no document, or more than one, makes no read
and its turn is unchanged; one that names a document the rules below refuse keeps its hits and
prompt, and its response says `front_added: 0`.

| Step | Rule |
|---|---|
| Question | Read from the user's message and the turn's searched texts (an anchored antecedent included). Together they name one document number, with or without its edition, and no message id, member, or system or abend code (`names_subject` on the text without the number). Every other name-shaped word (`chat_topic.name_words`: mostly capitals or digits, as `MAXUSER`) must be a word of the document's stored title, product, version or vendor; otherwise the question is about something the document describes, and nothing is added. Not recognised as names: a parameter or data set name typed in lower or mixed case, a return, reason or sense code given as a plain number ("return code 8"), and a page or chapter number; a question with one of these still gets the front chunks. A document named by title alone, or by a file name that is not a document number, does not qualify |
| Document | One of the turn's retrieved hits must be from the named document, else no read is made. Exactly one stored document revision may match the number within the request's scope: two stored editions of a number given without its edition add nothing |
| Lookup | One `scroll` on the request's bound physical collection, filtered on the indexed `doc_id` and the scope conditions, and on `reading_position` below N or empty; limit N+1 (N = the setting), under `evidence_timeout_s`. No search and no model call |
| No reading positions | A document with a chunk that stores no [`reading_position`](ingest.md#reading-position) (a generation built before the field) adds nothing; order is never guessed. Nor does a document whose first positions are not unbroken from 0 |
| Placement | After every other entry, in reading order; a chunk the turn already holds keeps its place and is not repeated. Each is a `NeighbourHit`: its own cite and text, the `score` and `neighbour_of` of the document's best hit. The citation rules are those of any excerpt, and the packed-excerpt caps of research and identifier lookups do not count it |
| Prompt budget | The [reading window](#reading-window)'s rule: every other entry is planned first, so no hit is displaced or cut for a front chunk; front chunks are then packed whole, first chunk first, before any reading-window chunk. In a chat, turns older than the previous exchange get only the room all excerpts leave. A prompt over the limit first drops those older turns, oldest first, then window chunks, then front chunks from the last one back, and only then cuts the other entries: the reading window's order, with front chunks after its own |
| Failure | A timeout or a read error returns the hits as they were; the error class alone is logged. Cancellation propagates |

The terminal response carries `front_added` ([stage counts](#1-endpoints)) when the question
named one document. The root span then carries `rag.document_front_mode` (`read` | `skipped` |
`fallback`), `rag.document_front_added` and `rag.document_front_reason` (`no_hit` |
`several_documents` | `no_positions` | `incomplete` | `other_name` | `no_reader` | `timeout` |
`lookup_error`; absent when read), and, when chunks were offered to packing,
`rag.document_front_token_cut` (those the prompt budget left out); the read is an
`answer.document_front` child span. **Evidence:** `tests/test_answer_expand.py`.

<a id="read-whole"></a>
## Read whole

**Status: implemented, default off** (`read_whole_enabled`; operator key
`READ_WHOLE_ENABLED`, a [site tunable](deploy.md#read-whole)). **Decision owners:**
`answer_core.retrieve_for_answer` (when the stage runs) and `agent/answer_whole.py`
(units, whole-ness, budget, companions, the line); the order rules are neighbour expansion's
(`answer_expand.reading_order`).

Off, every request is byte-identical to one without the stage: no stored-point read, the
same hits, prompt, response keys and log lines, no line and no span attribute; the other
`READ_WHOLE_*` keys are read only by the stage. On, `/v1/answer` and `/v1/chat*` (never
`/v1/search`, MCP search, retrieval ranking or candidate selection) run it last: retrieve,
select, identifier lookups, expand, near passages, document front, read whole. It adds no point and changes nothing at
ingest: it reads the chunks ingest already stores, so it is not the closed parent-child
item (ROADMAP PR-07, children as points). The stage itself needs no re-embed, but text
documents carry `text_kind` only in a generation built by a release with text-document
ingest; an older generation offers library members only.

| Step | Rule |
|---|---|
| Unit | Read from each retrieved hit's stored payload (one `retrieve` of `source_rev`, `doc_id`, `heading_path`, `text_kind`; no text). A **text document** is a hit with `text_kind` stored: every chunk of its `source_rev`. A **library member** is a hit whose `doc_id` is listed in `read_whole_libraries` (the `text_to_pdf library` output names): every chunk of its `source_rev` under its own `heading_path`. The converter gives each member one top-level bookmark and nothing else, so a member's chunks are exactly those under its name; nothing stored marks a converted library otherwise, hence the list. A manual listed there is read by top-level section, which the line still calls a document. A single member stored as a text file (`SITE-PARMLIB-IEASYS03.txt`) is a text document. Any other hit (a manual section) is left as packed today |
| Units tried | In the rank order of each unit's best retrieved hit, at most `read_whole_max_documents` units are tried; each unit past that counts as too long and is never read |
| Count, then fetch | A tried unit is first counted (`count`, exact) and then fetched (`scroll`, `read_whole_page_size` points a read, stopping one past the count), both on the request's bound physical collection with the serving (read-only) credentials, filtered on the indexed `source_rev` (and, inside it, the unindexed `heading_path` of a member). A count of 0 counts as not found; a count past `read_whole_max_chunks` counts as too long and is never fetched |
| Whole | Ingest's rule (`ingest.chunk.make_chunks`): each section numbers its chunks 0..n-1 in page order, and a heading path that occurs more than once (two `## Notes`, two `### Check` under one step) is one section per occurrence, so its chunks form one run per occurrence, each from 0. A unit is whole only when all hold: (a) the fetch returned exactly as many distinct chunks as the count; (b) for every heading path of the set, its chunks, by start page, are on each page either the next numbers of the current run, which runs on only from the set's chunk-bearing page just before it (sections never interleave, so in a text document another section's page ends a run), or a new run's 0..k-1 (`answer_expand._Window.run_ordinals`, linear in the chunks): a gap, a repeated number or a run not starting at 0 is refused; (c) for a member, every chunk carries the member's own heading. Otherwise it counts as not found or incomplete and its hits pack as today. **What the checks cannot show:** (1) a section's last chunk or chunks, or a whole section, when the store itself lacks them (count and fetch then agree); (2) the first chunks of a later occurrence of a heading path when exactly as many are missing as the store holds of the earlier occurrence, in a text document where no other section lies between the two, in a member wherever the two lie (a member's set holds no other section to tell them apart); (1) and (2) can hold at once, so an earlier occurrence whose tail the store lacks changes how many of the later one's first chunks can go unseen; (3) two occurrences of one heading path meeting on one page of a PDF listed as a library are read as one run (Document order), so the chunks on that page can come out of text order |
| Document order | `answer_expand.reading_order`: neighbour expansion's page rules over the whole stored set, whose last page proves a section's end because no later page exists. Two sections that start on one page are ordered only when one provably ends there and the other provably runs on. A converted library starts each member on a new page and a text document each section with text of its own, with one exception: a Markdown file whose title (its first level-1 heading) is followed, with no text between, by a heading with no text of its own and then by a heading of the same or a higher level. Ingest files the title line under that empty heading as a one-chunk section on the page where the next section starts, both sections end on that page, and the rules cannot order them, so such a document, though complete, is not read whole, is packed as today and is counted under not found or incomplete (span `_unordered`). A PDF listed as a library whose one page starts two sections the rules cannot order is likewise not read whole. Where one heading path's two occurrences meet on one page of such a PDF (never in a text document or converter output), their chunks on that page carry the numbers one occurrence would; the stage reads them as one run, and those chunks can come out of text order |
| Budget | Each unit's price is the packer's own estimate of every chunk, header included (`priced_excerpt_tokens`). A unit whose price exceeds what is left of `read_whole_token_budget` is too long; a later, smaller one may still fit |
| Placement | The unit's chunks, in document order, replace its hits and neighbours at the place of its first chunk in the list (its best hit). Each chunk stays its own entry: held hits keep their objects, the others are built from the stored payload by `hit_from_payload` and carry the best hit's `score` and its id as `neighbour_of`, as neighbours do. Neighbour slots already spent on a unit read whole are not refilled. Whole-read entries are neighbours, so the packed-excerpt caps of research and identifier lookups do not count them; only the budget and the window bound them |
| Companions | `read_whole_companions` names text documents (`DOC_ID`) and members (`LIBRARY(MEMBER)`). When a member was read whole, after every hit's unit, each is counted and fetched by `doc_id` (and `heading_path`) within the request's scope, whole documents first, from the budget left, and placed after the first member read whole; they do not count toward `read_whole_max_documents`. A companion naming a hit's unit, or inside a unit already packed (`DOC(NAME)` of a text document read whole), is skipped and not counted again. A name matching nothing, more than one stored revision, a member of a text document, or a document that is not a text document when no member is named, counts as not found. A member bookmarked as `NAME (member)` cannot be named |
| Time | The stage runs under `read_whole_budget_s` and never more than half of what is left of the request deadline (`REQUEST_DEADLINE_S`) when it starts; with no request deadline set, `read_whole_budget_s` alone bounds it ([arithmetic](deploy.md#read-whole)). A timeout or a read error returns the hits exactly as they were: no retry, no client error, error class logged only. Cancellation propagates |
| The line | One code-written line opens the answer after any read notice and identifier-lookup line, when the turn found at least one unit: `READ_WHOLE_LINE`, `Documents read whole: {read} of {found}; too long: {too_long}; not read in time: {unread}; not found or incomplete: {missing}.` (**proposed text, the maintainer's to approve**). Each unit found is counted once, under exactly one outcome, so `found = read + too_long + unread + missing`. `read`: units every chunk of which the final prompt carries untrimmed. `too_long`: over the chunk ceiling, over the budget left, or cut by the prompt's own trim, and also every unit past the document cap, which is counted here without being counted or fetched, so its length is not measured. `unread`: units the stage had not finished when its time ran out or a store read failed. `missing`: a companion name matching no single stored document, a set that is not whole by the checks above, or a set the order rules cannot order (Document order), which can be complete. A turn whose identity read itself did not finish found nothing and has no line. The model can neither write nor remove it |

A stored chunk longer than the packer's per-excerpt cap (`prompt_max_chunk_chars`, or its
complex-question form) is clipped as today and its unit then counts as too long; the
chunker cuts sections near 3,500 characters, so at the default caps of 4,000 a clip is rare.
Downstream the chunks are ordinary entries: prompt labels, `supplied_evidence`, the
citation allowlist and feedback records; the supplied-evidence total counts the hits offered
([bounds](#supplied-evidence-bounds)), so a document of several hundred chunks comes back
whole in the response. Without a tokenizer (offline tooling only) the character cap
`prompt_max_context_chars` still applies. The root span carries `rag.read_whole_mode`
(`read` | `fallback`), `rag.read_whole_reason` (`no_reader` | `no_time` | `timeout` |
`lookup_error`; absent when read), `rag.read_whole_found`, `_packed`, `_chunks`,
`_too_long`, `_unread`, `_missing`, and the parts `_not_tried` (of too long: past the
document cap), `_unordered`, `_incomplete` and `_unresolved` (of missing) (counts only);
the reads are an `answer.read_whole` child span carrying `rag.read_whole_parents`. Manual
sections, chat history and a document-read tool are later slices.

<a id="word-search-only"></a>
## Word search only

Off by default (`WORD_SEARCH_FALLBACK_ENABLED`). While the embedding endpoint is unavailable, the search runs on the
words alone ([when, how long, and what it can miss](retrieval.md#word-search-fallback)). A limited search proves no
absence, so every response says what it was:

- **Field:** `word_search_only: true` on `/v1/search`, `/v1/answer`, both chat routes and every `final` frame. It is
  absent otherwise.
- **Line:** the agent, not the model, opens the answer with "At least one search for this answer could use only
  the words of the question, so relevant passages may be missing." It stands after a live-read notice or ledger, which readers of earlier turns look
  for first, and before the line on identifier lookups. It is said once for a turn, in the same words when one or all of its searches were
  limited. `client_history` drops it from assistant messages, so no prompt carries it into a later answer. The model is not told.
- **No hits:** instead of "No supporting manual excerpts were found for this question." or "No manual excerpts carry …"
  the line is followed by "No manual excerpts were found for this question this time. The manuals may still cover it: ask
  again in a few minutes, or use words the manuals use, such as an English term, a message ID or a command name.",
  or by "No manual excerpts that carry … were found this time. The manuals may still cover it: ask again in a few minutes."
- **Records:** the RED outcome is `word_search_only` in place of `ok` ([metrics](metric-contract.md)); the
  search and answer log lines, the feedback record's telemetry, the span attribute `rag.word_search_only` and
  the turn record's `retrieval` call carry the field, and the feedback report counts such answers per configuration when there
  are any. The agent logs `action: word_search_only` with the error type for
  each search it limits. A turn that fails later keeps its failure's outcome.
- **Measurements:** the answer evaluation counts such an answer as an error row ([eval](eval.md)), never as a judged one.

<a id="rerank-failed"></a>
## Rerank failed

With `RERANK_ENABLED=true`, a search whose reranker fails or is late is answered from its fused order
([what counts as a failure](retrieval.md#rerank-failure)). That is close to the order with the reranker off, not exactly it: the
pool was read at the reranker's depth, `RERANK_CANDIDATES`, so some of the hits can differ. The answer rests on the
same manuals and claims nothing less, so it has no line for the reader; the operator sees it:

- **Field:** `rerank_failed: true` on `/v1/search`, `/v1/answer`, both chat routes and every `final` frame, when it holds for
  any search of the turn. It is absent otherwise.
- **Records:** the RED outcome is `rerank_failed` in place of `ok` ([metrics](metric-contract.md)), or `word_search_only` when
  that holds too; the search and answer log lines, the feedback record's telemetry, the span attribute `rag.rerank_failed` and
  the turn record's `retrieval` call carry the field. `rerank_ms` is then the time lost. The feedback report counts such
  answers per configuration when there are any, and not as reranked.
- **Log:** the agent logs `action: rerank_failed` with the error type and the milliseconds for each search:
  `TimeoutError` is the limit of the whole search, `ReadTimeout` one request, `HTTPStatusError` a refusal, `RuntimeError` scores
  that could not be used, `RerankBusy` a search that was not scored because requests of a failed one were
  still running ([requests in flight](retrieval.md#rerank-in-flight)).
- **Readiness:** `/healthz` shows `rerank: false` and the pod stays ready. `airgap:smoke` and `check_live.py` do not accept a deployment so.
- **Measurements:** the answer evaluation counts such an answer as an error row ([eval](eval.md)), never as a judged one.

<a id="not-filed"></a>
## Not filed

**Status: implemented, default off** (`answer_not_filed_enabled`; operator key `ANSWER_NOT_FILED_ENABLED`, a
[site tunable](deploy.md#not-filed)); the texts are accepted 2026-12-24. **Decision owners:**
`retrieve/filed.py` (is it in the index: [the proof](retrieval.md#is-it-filed)), `agent/not_filed.py` (which words are
identifiers, the texts) and `answer_core` (what the prompt then holds).

When no chunk carries an identifier the question names, the search repeats without it (§2 of [retrieval](retrieval.md)) and the
model reads passages about other things. With the key on, `/v1/answer` and `/v1/chat*` (never `/v1/search` or MCP
search) look up each message id, completion code and document number of the question in the whole index. For
those proved absent:

- **The model** reads a refusal before anything else of the turn: they are not in the indexed manuals. It may repeat what the
  question, a pasted text, a forwarded record or a live read of the turn states about them, named as coming from there; it must
  not say more of what they mean, from memory, from the prefix or from an excerpt about another identifier (`not_filed.REFUSAL`).
- **The reader** gets one line before the answer, written by code: `Not in the indexed manuals: IEF999X.` (at most 8, then
  `, +N more`). It stands after a live-read notice or ledger. `client_history` drops it from assistant messages.
- **The excerpts** give way to the titles of the 5 nearest pages only when the whole question is about absent
  identifiers: every one it names is absent, and what is left are words that ask ("what does message … mean"). Only then is
  the model asked to decline. The words that may be left are a short closed list (`not_filed._ASKS`, `_PLAIN`, `_LABELS`): any other
  word, a number included, may state something about the identifier, and the excerpts stay. So they do beside a live read, a
  forwarded record or an image.

Nothing is said of an identifier that is filed in any spelling, that a printed range holds, that a form such as `IEA49xx` may stand for, whose lookup failed, was cut at its limit or passed 2 s, or
that may be something else: a job, volume or member name, part of a data set name or path, `KEY=value`, a hex dump
line, a return or reason code. An unmarked word ("IEF999X" without "message") counts only when the index holds three other
messages of its prefix, so an application's own messages are not claimed absent.

| Turn | What happens |
|---|---|
| Question that also names a filed identifier, or asks something else | refusal and line for the absent one; the excerpts stay |
| Follow-up | the identifiers of the message and of the earlier message it is anchored to; the excerpts stay |
| Pasted log | the first 24 identifiers are looked up; the line names 8; the excerpts stay. A line that is mostly hex is skipped |
| Hebrew question | the same rule: Hebrew words for message, code, manual and the asking words are known |
| Live read or tool research | the read's text and the excerpts stay; the line follows the ledger |
| Image | only the typed text is looked up, since the reading of an image may be wrong; the excerpts stay |
| No hits at all | the line, then the fixed no-hits text; no model call, as before |
| Lookup failed or late | nothing is said; `not_filed_failed` is 1; the turn goes on |

**What it cannot see.** An identifier that the index mentions but does not explain counts as filed, and so does a number that
stands alone in a passage which names the prefix. A completion code is almost never claimed absent, because broad libraries
print forms and ranges of them. The ranges it can miss are in [the proof](retrieval.md#is-it-filed).

**Access.** The lookup reads the whole index and the line speaks of all of it. A later filter by who may read a document must
cover this lookup too: titles, and "filed" itself, would otherwise tell a reader about pages they may not see.

**Evaluation.** Decline tests read an answer without this line (`not_filed.below_line`).

**Counts.** `not_filed_checked` (identifiers looked up), `not_filed` (proved absent), `not_filed_alone` (1 when titles
replaced the excerpts of a question without a live read) and `not_filed_failed` are in the terminal response, the
answer log line, the feedback record and, as `rag.not_filed*`, on the root span, only on a turn that looked something
up. The feedback report gives the share of such answers with an absent identifier (`not_filed`) and with a failed lookup
(`not_filed_lookup_failed`). Identifiers stay out of logs and spans.

Off: no lookup, and requests, prompts, responses and logs are those of a release without the key.
**Evidence:** `tests/test_answer_not_filed.py`, `tests/test_eval_answers.py`.

<a id="research-mode"></a>
<a id="answer-levels"></a>
## Answer levels: low, medium, high

**Status: implemented; names, descriptions and defaults accepted 2026-12-24** ([ADR-0017](adr/0017-tool-directed-research.md)
D10 and [ADR-0013](adr/0013-research-mode.md) D5, amendments of 2026-12-24). **Decision owners:**
[`levels.py`](../src/rosetta/levels.py) (what a level is, and the rule of the `levels` block, which validate, deploy and
the agent's start-up all run), `app.level_tools` (live tools) and
[`agent/live_question.py`](../src/rosetta/agent/live_question.py) (whether a question is worth a planning call).
**Evidence:** [levels](../tests/test_answer_levels.py), [chat API](../tests/test_chat_api.py) and
[Pipe](../tests/test_openwebui_docs_pipe.py) tests.

The docs Pipe lists three entries and sends one field, `level` (`/v1/chat` and `/v1/chat/completions` only). The
deployment decides the rest, so `level` together with `reasoning_depth`, `reasoning_effort`, `model_id`, `research_mode`
or `tool_research` is a 422. A caller of the API may still send those fields without a level; nothing changed for them.

| | `low` | `medium` | `high` |
|---|---|---|---|
| Model | the first of the [models file](deploy.md#models-file) | the same | the same |
| Effort (a `reasoning_depth` word) | quick | standard | thorough |
| Planning calls of one question, at most | 2 | `TOOL_RESEARCH_MAX_STEPS` | `TOOL_RESEARCH_MAX_STEPS` |
| Live sources | those the user's groups permit | the same | the same |
| [Research mode](#research-mode-adr-0013), when the site has it on | no | no | yes, in a turn without the tool stage |
| [An investigation](#investigation), when the site has it on | no | no | yes, by a message that starts with the word |

The optional `levels` block of the models file ([deploy](deploy.md#answer-levels)) sets `model`, `effort` and `plan_steps`
of a level; what it leaves out keeps the default. `plan_steps` never raises the site's own limit, and the limits on reads
per question are the same at every level. A block that the deployment would not have rendered stops the start.

**Live tools need no entry.** While tool research is on, a turn at a level may use them when all of this holds, and is an
ordinary turn otherwise, without a refusal and without a word about it in the answer:

1. The request carries the mode's secret and one well-formed audit tag, and it streams. No or a wrong secret: no live source.
2. The caller's [signed groups](#user-groups) permit at least one live source that the model may use ([which](#tool-groups)).
   A source they do not permit is not in the planning prompt, and is asked again before each call. No or an invalid
   statement permits nothing. `manuals_search` alone does not start the stage: there is nothing live to read.
3. The question may need one. Its words decide, with no model call:

| The question | `low` | `medium`, `high` |
|---|---|---|
| names a job, a data set, a system or a source, or a time ("now", "yesterday", "our") | plans | plans |
| asks what documentation says: a message number, "what is a", "how do I", syntax, a manual | does not plan | does not plan |
| neither | plans only in a chat that already read a live source | plans |

A data set that the question names is read as in an ordinary turn, before any planning: also when `dataset_read` is not
listed, and whatever the planner does. The planner is not given the same member a second time.

For a user outside a source's groups the log has one `tool_permission` line for each source that the question would have been
offered, with codes only; a question that would not have planned has none.

The words steer time, never permission. A wrong one costs one planning call, or gives an answer from the manuals; the user
then names the job, the system or the time. In the first row the tool stage takes the place of
[candidate selection](#candidate-selection), so with selection on it adds no call before the first word; in the last row both run, and a question at `medium` or
`high` waits for one more call than before.

**What was read decides what a turn is.** A turn at a level that read nothing live is an ordinary turn: no ledger and no
`tool_research` summary in the answer, the ordinary deadline and summary time, kept in the [feedback store](#answer-feedback)
and ratable. The excerpts that its manuals searches found stay in the prompt. A turn that read is what a tool-research turn
is. The final log line of a turn carries `answer_level`.

## Research mode (ADR-0013)

**Status: implemented, default off** (`research_mode_enabled`; operator key
`RESEARCH_MODE_ENABLED` and chart value `models.reasoning.researchModeEnabled`, which
adds it to the [answer level](#answer-levels) high;
[deploy](deploy.md#owui-research-mode)). **Decision
owners:** `answer_core.retrieve_for_answer` and `answer_core._retrieve_selected` (stage
dispatch and the gate with [candidate selection](#candidate-selection)) and `agent/answer_research.py`
(planning prompt, strict reply parser, untrusted query screens, stage budget and
evidence merge).

Off, or on a turn without `research_mode: true`, every request is byte-identical
with zero planning calls and no `rag.research_*` span attributes. Any `/v1/chat*`
request carrying a boolean `research_mode` while `RESEARCH_MODE_ENABLED` is off
fails before retrieval or any model call with `422 research_mode_disabled`
(`research mode is not enabled on this deployment`). `/v1/answer`,
`/v1/search`, MCP knowledge search, ops CLI search and ingest never run it.

| Step | Rule |
|---|---|
| Startup validation (D4) | Enabling `RESEARCH_MODE_ENABLED` refuses startup unless `request_deadline_s > 0` and `research_stage_budget_s + embed_timeout_s + qdrant_timeout_s (+ rerank_timeout_s * max(1, requests - 1) if rerank_enabled, requests = ceil(rerank_candidates / rerank_batch_size), the search's sequential rerank requests) < request_deadline_s`; one rerank request's timeout is not counted (2 requests and 1 timeout counted at the defaults, as before the rerank keys), every request the keys add is. It refuses startup too with `answer_hit_limit` at or above `research_max_packed_excerpts`: a full first round would end the loop before its first planning call |
| Exclusivity with candidate selection (D1; amendment proposed) | On a research turn when `ANSWER_SELECT_ENABLED` is also on and `RESEARCH_SELECT_ENABLED` is off (the default), candidate selection bypasses before retrieval with `rag.select_reason="research_mode"`, retrieves at `answer_hit_limit` and makes zero selection calls. With `RESEARCH_SELECT_ENABLED` on, selection runs as on a turn without research: the same bypass reasons (`identifier`, `trap`, `few_candidates`, `tool_research`), the same pinning of an anchored follow-up's antecedent hits and the same fallback (the fused order). Its packed list is the first round: the planner reads it in selected order, follow-up hits append after it, it is never dropped or reordered, and the packed cap counts from it. Follow-up hits are deduplicated against it only, so a candidate selection left out can return through a follow-up search. The stage clock starts just before the selection call, so the call spends `research_stage_budget_s` and the startup bound below is unchanged; a call the budget cuts is `rag.select_mode="fallback"` with `rag.select_reason="stage_budget"` and the stage then stops at once (`stage_budget`). With `ANSWER_SELECT_TIMEOUT_S` set and smaller than the budget, the key cuts the call instead (`rag.select_reason="timeout"`) and the stage goes on with what is left of its budget, which the key never shortens. On a turn that bypasses for another reason the key changes only `rag.select_reason` |
| Pre-loop stops (D3, D4, C12, C23) | Trap user query (`plan.query` or `plan.anchor` screens as `trap` → `trap_query`), empty first retrieval (`no_hits`), or first-round hits with zero non-empty excerpts (`no_usable_excerpts`) make zero planning calls; empty hits and zero usable excerpts take their existing C23 paths unchanged. Identifier queries do **not** bypass |
| Bounds (D4) | Ceilings (ADR-0013 D4 as amended 2026-12-09): at most `research_max_rounds <= 6` follow-up rounds and `research_max_searches <= 7` total searches per request (first retrieval included; an anchored first round or multi-path split counts as one search). Stop reasons: `round_limit`, `search_limit`, `packed_cap` |
| Planning prompt (D3, D4 pt 16) | Reads only the request's searched texts (`plan.query`, `plan.anchor`, prior follow-up queries of this request) and fixed-length heads (`research_plan_excerpt_chars`) of up to `research_plan_max_excerpts` usable held excerpts (a planning call after a follow-up search takes that search's new excerpts first, then the others; every call shows the ones it takes in evidence order, the selected order when selection ran, above), delimited as untrusted data (not instructions), with every frame's delimiters neutralized in each text shown and again in the joined excerpt body and the joined follow-up list, by the one folding the tool-research row states (`prompt_frames.neutralize_frames`), in the prompt's copy only: searches receive each query as written; never reads chat history, raw images, separate image transcriptions or `splunk_context`. Checked against `llm_max_model_len - research_plan_max_tokens - llm_token_safety_margin` off the event loop; overflow ends the loop (`prompt_budget`) with zero planning calls and never raises `422 prompt_budget_exceeded`. The prompt's copy of the user's own query is neutralized too, so a query holding delimiter-like text reads differently in this prompt than before (ordinary queries are byte-identical, the search is unchanged); the maintainer approved that prompt-byte change on 2026-12-10 |
| Planning call & reply (D2, D6 pt 8) | One attempt (one more for a reply cut by the length limit with `LLM_LENGTH_RETRY_ENABLED` on, [length recovery](#length-recovery); a second such reply is `plan_length`), at the lowest offered effort (`reasoning_depth_effort("quick")`), temperature `0.0`, `max_tokens=research_plan_max_tokens`. Strict JSON reply: `{"done": true}` (`model_done`) or `{"query": "<str>"}`. Any extra key (e.g. filters/limits), prose, non-JSON, timeout (`plan_timeout`) or error (`plan_error`) ends the loop (`malformed_reply` / fallback) and answers with held evidence |
| Untrusted query screens (D3) | Every follow-up query passes `is_unsearchable_query` and lone-surrogate check (`screen_unsearchable`), `screen_query` (`screen_trap`), retrieval/embed effective-length limit (`screen_too_long`) and normalized duplicate-query dedup against `plan.query`, `plan.anchor` and earlier follow-up queries (`duplicate_query`). Rejected queries are dropped without repair, truncation or retry and end the loop |
| Stage budget (D4 pt 12) | Single non-renewed `research_stage_budget_s` budget (started before the selection call when selection is kept, else when the stage starts) checked before planning and before starting a follow-up search (`stage_budget`). Expiry during the async planning call cancels it and answers with held evidence; expiry after planning returns discards the query unsearched. Once a follow-up search starts, it is never abandoned by the stage budget: it finishes under its own per-leg timeouts and the request deadline, appends its new hits, and the loop ends before the next round |
| Follow-up search & isolation (D2, D6 pt 5) | Uses the same retrieval call with the request's `product`/`version` scope unchanged. A failed follow-up search stays the existing `upstream_error` (`retrieval failed`): HTTP 502 on a buffered request, the error frame of a stream ([stream first](#3-streaming-sse)). Follow-up queries never reach the live-read planner, coding classifier or retrieval-derived prompt decisions (`search_query`, `query_kind`, complexity, resolved-code note, no-hits wording) |
| Evidence & citations (D4, D7) | First-round hits are never dropped or reordered; new hits append in round order deduplicated by `chunk_id` up to `max(len(first_hits), research_max_packed_excerpts)`, so a cap at or below the first round's count adds nothing and ends the loop before any planning call (`packed_cap`). While the bounds allow another follow-up search, one search takes at most half of the free places, rounded up; places still free when the loop ends go to the hits this left out, by round, each behind its own search's hits. A round adding zero new chunks ends the loop (`no_new_hits`). Citations validate strictly against stored excerpts in `supplied_evidence`; follow-up query text never grounds a citation |
| Search count (D8 pt 7) | The research turn's response carries `research_searches` (searches made, first retrieval included, 1..7) for the docs Pipe's fixed status; never on another turn, and never query text |
| Telemetry privacy (D8) | Root span sets `rag.research_mode` (`searched` \| `planned` \| `bypass`), `rag.research_rounds`, `rag.research_searches`, and `rag.research_stop_reason`; each round emits one `answer.research_round` child span carrying counts only (`rag.research_round`, `rag.research_hits`, `rag.research_new_hits`). Follow-up query text never enters spans, logs or feedback records |

<a id="tool-directed-research"></a>
## Tool-directed research (ADR-0017)

**Status: loop core implemented, default off**, with eleven tools: the z/OS
`dataset_read`, the model-written `manuals_search`, `splunk_search` (fixed SMF
templates through the Splunk gateway, its own row below), the GitLab reads `read_file`
and `read_job_log` (exact targets through the GitLab gateway, their own row below), and the
z/OS `member_list` (one library's members through the bridge, its own row below; ADR-0017 D3
and ADR-0012 D2 as proposed, pending the maintainer), and the z/OS `job_status` and
`jes_spool_read` (one exact job's status or its JESMSGLG or JESYSMSG log through the bridge, their
own row below; proposed 2026-12-20, pending the maintainer), and `splunk_explore` (one general Splunk
search over the site's catalogue, its own row below; accepted 2026-12-24), and the z/OS `dataset_list` (data
set names by a pattern, its own row below) and `dataset_lines` (the lines of one data set that hold a text, its own row
below), both accepted 2026-12-24. A tool
can be listed only when the [site qualification command](eval.md#tool-research-qualification)
has scenarios for it (`config.TOOL_RESEARCH_QUALIFIED_TOOLS`, ADR-0017 D8, D10): the agent's
start-up and validate/deploy refuse any other (the chart does not carry this rule: a helm-direct
install renders it, and the agent then refuses to start); today every tool of the catalogue has
scenarios. Rollout (D10) with no tier
configured: operator keys
`TOOL_RESEARCH_ENABLED` (the mode) and `TOOL_RESEARCH_TOOLS` (one name per tool),
`TOOL_RESEARCH_PIPE_SECRET` (the mode's own Secret) and, with z/OS reads off,
`TOOL_RESEARCH_AUDIT_SECRET` (the audit-tag key),
chart `toolResearch`, with the render and deploy refusals in
[deploy](deploy.md#owui-tool-research); the same chart block gives the
[docs Pipe](#openwebui-docs-pipe) the mode's secret, and every [answer level](#answer-levels) may then use the mode; no
shipped surface sends the `tool_research` field any more, which stays for API clients and the qualification command. A site
can offer Splunk or GitLab reads with z/OS reads off, no bridge and no z/OS service user. Not built here: tiers (the ADR's amendment), the fixed status part for an answer that rests on live
observations only (ADR-0017 D7, G7: the status counts the observations but does not say the answer
uses them only), an operation deadline value (the mechanism, `tool_research_deadline_s`, ships
unset), and the Kind lane's Splunk search step (the lane records no paced
check, so the operator path refuses the tool there, and the lane's tool list names it as its
one exception). ADR-0017 D6 offers no Splunk tool before the paced check and an approved
operation deadline, and the build enforces it: the agent's start-up, the chart and
validate/deploy refuse `splunk_search` unless `LONG_ANSWER_CHECK_PASSED` is true (the
operator's record of a passed paced check; code cannot verify it) and the operation
deadline exceeds 300 s.
<a id="tool-research-paced-lift"></a>Until the paced check is recorded, a tool-research turn's
operation deadline stays below 300 s whatever `ROUTE_TIMEOUT_S` is (D6's interim rule:
`TOOL_RESEARCH_DEADLINE_S` ends at 299 s, and while it is unset a `REQUEST_DEADLINE_S` of 300 s
or more is refused with the mode on). The recorded check lifts that rule (decided 2026-12-10):
the operation deadline's bound is then the route timeout's, strictly below `ROUTE_TIMEOUT_S`
at validate, deploy and the chart, and below 3600 s (the route's own ceiling) in the agent,
which never sees the route; `TOOL_RESEARCH_DEADLINE_S` then takes 1 to 3599. What a site sets
to switch the tool on, in order:
1. Deploy `ROUTE_TIMEOUT_S` of 302 or more, after the read-only checks of
   a Route above 300 s ([route timeout](deploy.md#route-timeout)), and pass the paced check of the site's part of the
   path (D6, D8): [`long_answer_check.sh`](deploy.md#long-answer-check). The rest of the path is not timed at a
   site: one timed run and the Kind lane's paced phases stand for it (ADR-0017 D6).
2. `LONG_ANSWER_CHECK_PASSED=true` and
   `TOOL_RESEARCH_DEADLINE_S` above 300 and below the route (for example 599 below 600); the
   request deadline of every other request stays as it is. Stage budget plus answer reserve
   stays below that deadline ([rounds that fit](#rounds-that-fit)).
3. The Splunk search's own keys ([deploy](deploy.md#owui-tool-research)), deployed without
   `splunk_search` listed.
4. The qualification run with the tool ([tool-research qualification](eval.md#tool-research-qualification)).
5. `splunk_search` added to `TOOL_RESEARCH_TOOLS`, then validate and deploy.
**Decision owners:** `tool_names.SOURCES` (the one list of the tools and their sources,
which `config.TOOL_RESEARCH_TOOL_SOURCES` and `answer_tools.SOURCE_TOOLS` are), `agent/tools.py` (one
record a tool: the check of its arguments and its line in the planning prompt),
`agent/answer_tools.py` (ceilings, strict action parser, validation, planning prompt, loop, ledger),
`live_state` (name grammar `exact_dataset_name`, the audited read
`read_named_dataset`, the observation frame, the audit record),
`answer_research.screen_followup_query` (the user-query screens of a manuals
search, ADR-0013 D3), `live_state.entry_tag` (the mode's secret and
tag), `app.require_tool_research` (entry), `app._mode_catalogue` (the tools an
admitted turn may use),
`app._start_tool_catalogue` (catalogue), `app._attach_tool_research` (the
search call in the request's own scope, its failure mapping, the hit merge) and
`app._StepFrames` (the steps a stream states as they start and end),
`agent/splunk_tool.py` (the Splunk search's templates as offered, parameter grammar,
canonical target, observation, frame and ledger line), `agent/splunk_gateway.py` (one search
and the codes it can end with), `app._splunk_search` (the audited call),
`agent/gitlab_tool.py` (the GitLab reads' argument check against the gateway's listed schema,
path grammar, canonical target, bounds, observation, frame and ledger line),
`agent/gitlab_gateway.py` (one read and the codes it can end with), `agent/gateway_client.py`
(the one client of both gateways), `agent/source_result.py` ([what every source call
states](#source-result)),
`app._gitlab_read` (the audited call) and `agent/earlier_reads.py` (the earlier-reads
list: what history it reads and the grammar it accepts).

Off, or on a request without `tool_research: true`, prompts, responses, log
lines and spans are byte-identical, the [Docs-path read](#source-observations)
included.

| Step | Rule |
|---|---|
| Entry (D1, D4, D6) | A turn at an [answer level](#answer-levels) is never refused here; the rest of this row is about the field. `tool_research` on `/v1/chat` and `/v1/chat/completions` only. Checked in this order before retrieval or any model call: (1) mode on, `live_state.entry_tag` returns a tag for `tool_research` (exactly one `X-Zos-Pipe-Secret` equal to `tool_research_entry_secret` and exactly one well-formed `X-Zos-Audit-Tag`: the z/OS read's header pair, compared as the read's secret is, with z/OS reads on or off; none while the Setting is unset or unusable), and the mode's catalogue is not empty, else `422 tool_research_disabled` for any boolean value. A request that carries the field is compared with the mode's secret and no other: the ordinary read's gate (`zos_read`, the same function) is never asked about it, so the z/OS read's secret on such a request is refused as a wrong one is. The mode's catalogue (`app._mode_catalogue`) is the start-up catalogue, with its z/OS tools only while `ZOWE_MCP_ENABLED` is on, and with the live tools of the sources the user may use ([which live tools](#tool-groups)); a user left with no live tool gets an ordinary documentation turn with a fixed first line, not a refusal. The mode's secret admits the request, and a z/OS read in the admitted turn needs no second secret: step 0 and every model-named read are made while `dataset_read` is in that catalogue, under the turn's tag, and never otherwise (with `manuals_search` alone listed a turn makes no step 0, with z/OS reads on or off; this rule is the build's, pending the maintainer's approval, ADR-0017 D4). What keeps such a read behind the z/OS read's guards is the deployment: start-up refuses `dataset_read` without `ZOWE_MCP_ENABLED`, and validate, deploy and the chart refuse it without z/OS reads and every guard of them ([deploy](deploy.md#owui-tool-research)). So revoking `ZOWE_MCP_PIPE_SECRET` stops the ordinary read and not a read in the mode; switching z/OS reads off stops both, and `dataset_read` off the tool list stops the read in the mode. A z/OS tool outside the catalogue is not in the planning prompt, and naming it ends the loop as an unknown tool; (2) `false` is an ordinary turn, which plans no z/OS read (its secret is the mode's, not the read's; that an explicit `false` is compared with the mode's secret is the build's rule, pending the maintainer's approval, ADR-0017 D4); (3) with `research_mode: true`, `422 research_modes_exclusive`; (4) `stream` not true, `422 tool_research_stream_only`. `/v1/answer` and the console have no field |
| Start-up (D2, D3, D10) | `TOOL_RESEARCH_TOOLS` may name only tools of the source table (`config.TOOL_RESEARCH_TOOL_NAMES`: `dataset_read`, `manuals_search`, `splunk_search`, `read_file`, `read_job_log`, `member_list`, `job_status`, `jes_spool_read`, `splunk_explore`, `dataset_list`, `dataset_lines`) that the qualification command has scenarios for (`config.TOOL_RESEARCH_QUALIFIED_TOOLS`), needs `TOOL_RESEARCH_ENABLED`, the z/OS tools (`dataset_read`, `member_list`, `dataset_list`, `dataset_lines`, `job_status`, `jes_spool_read`) need `ZOWE_MCP_ENABLED`, and `splunk_search` needs `tool_research_splunk_url` (http or https) and `tool_research_splunk_secret` (at least 32 of A-Z a-z 0-9 _ -), and `read_file` or `read_job_log` need `tool_research_gitlab_url` and `tool_research_gitlab_secret` under the same rule; otherwise start-up is refused. Each of these guards, and the paced-check rule (D6), is its source's (`config.TOOL_RESEARCH_TOOL_SOURCES`), so it holds for every tool of that source; the deploy mapper's guards and its caller-path rule are per source too, the chart's name tools, and tests check every tool of the table against each of them and against the qualification oracle's ledger marks. With a GitLab read listed the agent reads the GitLab gateway's `tools/list` once in lifespan as its own caller; a listed GitLab tool the gateway does not list for the agent (or an unreadable list) leaves the catalogue empty, which refuses the mode (a fixed code logged only). With `splunk_search` listed the agent reads the gateway's `tools/list` once in lifespan as its own caller; the templates it lists (the SMF templates and any site template marked for it) are the ones offered, and none (unreadable, or no site names set) leaves the catalogue empty, which refuses the mode (counts and a fixed code logged only). Enabling also requires `request_deadline_s > 0` and `tool_research_stage_budget_s + tool_research_answer_reserve_s < the operation deadline` (252 s at the defaults, whatever tools are listed): `tool_research_deadline_s` when it is set (D6), else `request_deadline_s`. No tool timeout is in the sum (`zowe_mcp_timeout_s` for `dataset_read`; one search's `embed_timeout_s + qdrant_timeout_s`, plus the timeouts of its rerank requests with rerank on, for `manuals_search`): the wait for a call is cut at the answer reserve at run time (the reserve row below), so a call slower than the time left before the reserve shortens the investigation and is stated as not finished, and it never takes the answer's time. At the defaults that time is 37 s from handler entry with a 270 s deadline and 66 s with 299 s, the first retrieval and step 0 included; with `splunk_search` listed the deadline is above 300 s (D6), so 68 s at 301 s. The rule is ADR-0017 D2's, decided 2026-12-08. `tool_research_deadline_s` is refused at 300 s or more (`config.TOOL_RESEARCH_DEADLINE_CEILING_S`, exclusive, the same error as a plain bound), so it stays below the route timeout, until `tool_research_splunk_paced_check` is true: then at 3600 s or more (`TOOL_RESEARCH_DEADLINE_LIFTED_CEILING_S`, the route timeout's own ceiling; validate, deploy and the chart hold it below the route itself, [paced lift](#tool-research-paced-lift)). The catalogue is fixed in lifespan until restart: the operator's list when the bridge's `tools/list` registers every z/OS name on it, else empty (list unreadable, a listed z/OS tool not registered, no bridge), which refuses the mode and logs counts only. While the catalogue is empty with a tool listed, the start-up line `tool_research_catalogue` adds `reason`, one fixed word of `answer_tools.CATALOGUE_EMPTY_REASONS`, the first that applies of `unknown_tool`, `bridge_tools_unreadable` (no bridge, or its list unreadable), `zos_tool_not_registered`, `no_splunk_template` and `gitlab_tool_not_listed` (also when the gateway's list is unread); an offered catalogue, or the mode with nothing listed, logs the two counts alone, as before, and no line names a tool or a value. Validate, deploy and the chart refuse a listed z/OS tool the bridge's enabled list does not name, so `zos_tool_not_registered` marks a deployment made outside them. A tool the bridge registers and the operator does not list is not offered. The client's closed list (`zowe_mcp.ALLOWLIST`) is the bridge's whole registry, the four reads, `member_list`, `dataset_list` and `dataset_lines` (a test pins the two equal), so a bridge that registers any part of it, the lists included, starts the agent with no `zowe_mcp_unreachable` line whatever the operator lists; a tool outside it is reported by that line and never called. `manuals_search` is the agent's own retrieval: it needs the operator's listing and no registration, and nothing of the z/OS read. With `manuals_search` the only tool listed a turn runs with `ZOWE_MCP_ENABLED` off and no bridge: no z/OS Setting but that switch is read (every Docs turn reads it), no bridge call is made, and step 0 does not run. The catalogue is never `zowe_mcp.ALLOWLIST` |
| Candidate selection and research mode (D1) | On a tool turn candidate selection bypasses with `rag.select_reason="tool_research"` and makes no call; the ADR-0013 stage does not run |
| Step 0 (D1) | The [Docs-path read](#source-observations) from the user's own text: same target, bridge call, audit line and frame. A request with the `tool_research` field gets it only while `dataset_read` is in its catalogue; a turn at an [answer level](#answer-levels) gets it whatever is listed, when z/OS reads are on, the level's model may use `dataset_read` (`LLM_TOOLS`) and the user's groups permit z/OS. It counts as the first z/OS call (also when it was refused without a call) and is not a planning call. It runs before the stage budget starts and is bounded by the answer reserve (below). Like the Docs-path read it needs retrieved excerpts, except while `TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED` is on with a source tool in the catalogue (`answer_tools.without_excerpts`; D1 as proposed 2026-12-16, below) |
| Pre-loop stops (D1) | A searched text that screens as a trap (`trap_query`), no first-round hits (`no_hits`) or no usable excerpt (`no_usable_excerpts`): zero planning calls and zero loop calls. <a id="tool-research-without-excerpts"></a>With `TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED` on (off by default; it needs `ANSWER_OBSERVATION_EVIDENCE_ENABLED`, refused otherwise at start-up and validate) and at least one source tool (any tool but `manuals_search`) in the catalogue, `no_hits` and `no_usable_excerpts` do not stop: step 0 runs and the planner is asked, its excerpt frame empty (`data_open(EXCERPTS_DATA)`, a blank line, `data_close(EXCERPTS_DATA)`; no new prompt text). The trap stop is unchanged. Such a turn ends in one of two ways. With no usable excerpt and at least one observation that read text it is answered from the observations under the [Live Evidence Protocol](#live-evidence) (`answer_core._from_observations`: no excerpt in the prompt, `hits` and `citations` empty, the ledger and `tool_research` as on any tool turn, the state by D7's rule: `unverified_draft`, or `insufficient_evidence` when the model declines). What counts as read text (each observation's `brought_text`): the source's own text only, never a line the agent, the bridge or a gateway adds. A z/OS read counts when its text holds a non-blank character before the bridge's byte-cap line and the agent's cap line (or a start of the bridge's tail the agent's cap cut into); a listing counts only with a member row, so one that matched no member (the bridge's `No member matches.`) does not; a GitLab read counts when a line of its own holds a non-blank character, not the agent's cut line nor, in a job log, a line of the gateway's (`gitlab_tool.GATEWAY_LINE_RE`, the gateway's own rule: it rewrites every such line of the log itself). So an empty, blank-only or line-ends-only member, file or log does not count, whatever cap lines it carries. A Splunk search that completed counts with no row on purpose, since its protocol states "no rows in this window" as a finding. The test is made twice: before the prompt is built, and after it on what the model window kept of each read (`answer_core._prompted_text`); a turn whose reads' text the window cut away entirely ends as one that read none. A test classifies every fixed line the producers define (`tests/test_answer_tools.py`), so a new one fails until it is classified. `has_content`, the outcome only, is unchanged for the ledger, the prompt and the notices. Otherwise the turn ends as with the key off: with no hit, the no-evidence terminal of C23, its fields those of the key-off turn plus `feedback_suppressed` when a source call was made; when the turn made a source call its text is opened by the agent-written ledger an answered turn shows (`answer_core._with_ledger`; the header, one line per call and any stop sentence, a blank line, then the unchanged terminal text), and a turn that made no source call keeps the terminal byte for byte. Hits with no usable excerpt end in the evidence-budget failure, the stream's `upstream_error` frame, as with the key off. An answer from the observations packs and cites no hit: a hit without text is dropped before the prompt. A turn that ends holding a usable excerpt is answered as today, the evidence budget check included. D1 as proposed 2026-12-16, pending the maintainer |
| Ceilings (D2, as amended 2026-12-09, 2026-12-16, 2026-12-22 and 2026-12-23) | A member list, a data set list, a search in a data set, a job status and a job log read are each a z/OS call. Constants in `answer_tools`: `MAX_PLANNING_CALLS = 30`, `MAX_SOURCE_CALLS = 30`, `SOURCE_CALL_CEILINGS = {"zos": 20, "splunk": 8, "gitlab": 12}`, `MAX_MANUALS_SEARCHES = 4`. `tool_research_max_steps` (default 6, 1..30), `tool_research_max_source_calls` (default 12, 1..30), `tool_research_max_zos_calls` (default 2, 1..20), `tool_research_max_splunk_calls` (default 2, 1..8), `tool_research_max_gitlab_calls` (default 2, 1..12) and `tool_research_max_searches` (default 2, 1..4) can only lower them, and their ranges are those constants. Z/OS reads at most 20, Splunk searches at most 8 and GitLab reads at most 12 (the two GitLab tools together), together at most `tool_research_max_source_calls` source calls per request, step 0 included: a turn that has made that many offers no source tool. At one read per step each call after step 0 takes a planning call and `step_limit` is checked first; at the default 6 steps a site that raises only the GitLab key gets six GitLab reads only when every step is one, and the turn ends on `step_limit`. `airgap:validate` prints a notice when a source's own key is above what the total or the steps let one answer read. The ordinary read path keeps its own 2 (`live_state.MAX_TOOL_CALLS`). The stage counts across step 0 and the loop; a refused or failed call counts. Manuals searches are counted apart: the model-written ones (at most `tool_research_max_searches`, plus the first retrieval) take nothing from a source ceiling or the source-call total, and reads take nothing from them. The hits the searches add have research mode's packed cap (Manuals search, below). A tool that can no longer be called is not offered: the next planning prompt lists the catalogue without it (`dataset_read` once the z/OS ceiling or the source-call total is reached, `source_call_limit`; `manuals_search` once its ceiling is reached, `search_limit`, or the cap leaves no room, `packed_cap`), its earlier calls stay among the calls made and every other byte of the prompt is unchanged, so no ceiling holds back a call of another tool. A planning call follows the last permitted read or search only while another tool is still offered. When no listed tool is left to offer the loop ends without a planning call, with the fixed sentence of its stop reason in the ledger: the reason of the ceiling the loop's last call reached, or the first listed tool's when the loop made no call (step 0 at a lowered z/OS ceiling, a first round that fills the cap). `step_limit` and `stage_budget` are checked first. A reply is validated against the whole catalogue: a model that asks for a tool that is no longer offered is refused under that ceiling's reason, not `unknown_tool`, with no bridge or retrieval request, and the loop ends (for the search, a query that fails a screen reports the screen, and the search ceiling comes before the cap). Stop reasons: `step_limit`, `source_call_limit`, `search_limit`, `packed_cap` |
| Planning call (D1, D2) | One attempt (one more, in the same step, for a reply cut by the length limit with `LLM_LENGTH_RETRY_ENABLED` on, [length recovery](#length-recovery); a second such reply is `plan_length`), at `settings.tool_research_plan_effort_resolved()`: the lowest offered effort while `tool_research_plan_effort` is `lowest` (the default), else that listed effort; the prompt-fit count and the retry cap are taken at the same effort ([deploy](deploy.md#tool-research-plan-effort)). Temperature `0.0`, `max_tokens=tool_research_plan_max_tokens`, timeout = the stage budget left, or the time left before the answer reserve when that is less. Reads the turn's searched texts, the tools offered at this step as repository text (the catalogue less a tool that can no longer be called; Ceilings, above), the ledger so far, heads of up to `PLAN_MAX_EXCERPTS` excerpts (`PLAN_EXCERPT_CHARS` each; the first-round hits first, then hits a search added, so added hits are shown only while that fixed count has room) and the first `PLAN_OBSERVATION_CHARS` of each read that brought text, cut at a line end with the visible marker. The list of calls already made states each search with its counts, never its query, so a model that asks for the same search again is stopped by `duplicate_query`. Never history (except the earlier-reads list, next row, with its key on), images or `splunk_context`; the searched texts are the turn's search plan, so on an image turn they include the image reads. A prompt that does not fit ends the loop (`prompt_budget`), never `422 prompt_budget_exceeded`. A timeout (`plan_timeout`) or error (`plan_error`) ends the loop |
| Earlier reads (D1, proposed amendment of 2026-12-16, pending the maintainer) | Off by default: `tool_research_earlier_reads_enabled` (`TOOL_RESEARCH_EARLIER_READS_ENABLED`). With it on, each planning call of a turn whose history holds earlier answers' ledgers lists the reads they state, after the tools offered and before the calls already made: `answer_tools.EARLIER_READS_HEADING`, then one `EARLIER_READ_LINE` per read, `- <source> <tool> <target>, outcome: <outcome>[, acquired_at <time>], <age> old` (source `z/OS`, `Splunk` or `GitLab`; `of unknown age` without a usable time) and a last line with the time now ([ages](#reading-age)), oldest first, so the newest stands next to this turn's calls; at most `tool_research_earlier_reads_max` (12, 1..24; `earlier_reads.MAX_EARLIER_READS` is 24) of the newest, a tool and target stated twice listed once at its latest statement. Owner `agent/earlier_reads.py`, which reads only the assistant messages of the last `chat_max_turns` messages, each to `SCAN_CHARS`: the ledger is the first paragraph, or the second after exactly the z/OS history notice, `Live reads for this answer:` then at most `MAX_LEDGER_LINES` lines numbered from 1 in order; a single Docs-path notice is read as one `dataset_read`. A line is listed only when it is exactly a form the ledger writers produce (a z/OS read, listing or failure line; a Splunk content or failure line, its SMF or site-template target agreeing with its window; a GitLab content line), its outcome and fixed text agree with the source's outcome table, its cut sentence agrees with its outcome, and its target passes the source's own checks as this request would apply them to a planner's own arguments (`exact_dataset_name` or the listing target; a Splunk target re-validated against the templates offered to the request by `splunk_tool.template_request`, a site template's window and lag line as its offer states them; a GitLab project and path or job id through `gitlab_tool.gitlab_request` against the gateway's listed schema, a shown path cut at 255 characters checked as its kept part); only reads of tools in the request's catalogue are listed. Numbers are read from ASCII digits only and every pattern is ASCII. A read whose rendered line the planning prompt's neutraliser would change is dropped, so what is parsed is what is shown. Any other line is dropped whole, never repaired, and a paragraph over the line bound gives nothing. The entry point (`earlier_reads.earlier_reads`) never raises: any error empties the list for the turn, which goes on as with the key off, and logs one warning, `earlier reads not listed (<error type>)`, with no history text. The list reads the raw message (to `SCAN_CHARS`); the answer prompt carries each earlier message cut at `chat_max_prior_turn_chars`, so a listed read's ledger line may not be in the answer prompt. Searches, the stop sentence and a failed GitLab read (it names no target) are not listed; read text, the answers' prose and planning replies never are. Each line is neutralised again in the prompt. The list is computed once per turn and priced with each planning prompt: when the prompt with it does not fit, the prompt without it is counted and sent (at most one more prompt count per planning step, never started once the stage budget is spent), so the excerpts' and observations' heads keep their room and the list never causes a `prompt_budget` stop. It authorises nothing: the catalogue is decided before it is read, and every action still passes the action parser, the target grammar, the ceilings and the source's allowlist (a forged line naming a member off the allowlist reads `denied` with no FTP command; a data-set wildcard is not listed, while a member listing's canonical form `LIB(*)` and a data set list's pattern are, and the bridge still decides each). **Named (accepted 2026-12-25):** while the bridge has no list of data sets, the z/OS targets of the list (`earlier_reads.zos_targets`, from the parsed reads, never from a text) count for `dataset_named` as a name in the query does, once a planning prompt of the turn held the list: the library, with any member of it, and only on the system the target states; of a pattern only the first qualifier, the one part that was checked when it was asked for. A Splunk or GitLab target names no data set, and no target names a job. A message or a read text that looks like the list adds no name. The prompts of an [investigation](#investigation) hold no such list, so it names nothing there; the reads its own log states count there as before. Nothing of it enters logs, spans, metrics or feedback records, and feedback suppression is unchanged. Key off, a first turn, no earlier read, or a request outside the mode: every prompt byte-identical. The answer prompt has its own statement, key or no key ([ages](#reading-age)) |
| Action (D1, D3) | Strict JSON in the reply content: exactly `{"done": true}` or `{"tool": "<name>", "args": {...}}`. Any other key, a repeated key, a wrapper or prose is `malformed_reply`. The tool must be in the catalogue (`unknown_tool`); a catalogue tool that is no longer offered is refused under its ceiling's reason (Ceilings, above). The name of a Splunk template that this request is offered, written in the tool's place with the template's parameters as `args`, is `splunk_search` with that template (`as_search` inside `validated_read`, so also in an investigation; accepted 2026-12-25): every check, ceiling and text after it is that search's. A tool's name is always the tool's, and without `splunk_search` in the catalogue such a name is `unknown_tool`. `dataset_read` takes exactly `{"dataset": "<name>"}`, and the name must match the ADR-0012 grammar as a whole string with nothing trimmed, unquoted or case-folded (`invalid_arguments`); a bare two-qualifier name is accepted, because an argument has no prose around it. The same tool and target as an earlier call, step 0 included, is `repeated_action`. `member_list` takes exactly `{"library": "<name>"}` and optionally `"prefix"`: the library an exact name with no member, the prefix 1 to 8 member characters, also written as the pattern it is (`PROG*` is `PROG`, `*` is no prefix), nothing else trimmed, folded or repaired; a member, any other wildcard, a quote, symbol or other key is `invalid_arguments`. `dataset_list` takes exactly `{"pattern": "<pattern>"}`, upper case (its row below). `job_status` and `jes_spool_read` take the arguments of their own row below. `manuals_search` takes exactly `{"query": "<string>"}`: any other key (a product, version, filter, scope, collection, limit or effort) or a non-string is `invalid_arguments`. Every one of these ends the loop with no bridge or retrieval request, no repair and no retry (with `TOOL_RESEARCH_REPLAN_ENABLED` on the loop first plans once more: the Replan row below) |
| Manuals search (D2, D3; ADR-0013 D2, D3, D7) | The query is untrusted and passes the user-query screens unchanged (`answer_research.screen_followup_query`) before any embed or search: unsearchable (`screen_unsearchable`), a trap (`screen_trap`), over the query or embed-input length (`screen_too_long`), or a repeat of a text this request already searched, the turn's own searched texts included (`duplicate_query`). A failing query ends the loop unsearched; it is never repaired, truncated or retried. A passing query is run once, unchanged, through the retrieval call the turn's first search made, with the request's own `product`/`version` and the server's limits; the stage is handed a callable that takes the query and the step only. `/v1/search` is not involved and no search calls a model. Its hits are ordinary retrieval hits: new chunk ids are appended after the turn's hits (first-round order untouched, no neighbour expansion), are packed and cited like any hit, and are never observations. They are appended up to research mode's packed cap, by research mode's rule and from its own Setting (ADR-0013 D4, [research mode](#research-mode); one function, `answer_research.packed_room`, called by both stages): retrieved hits, the first round's and the searches' together, never exceed `max(first-round retrieved hits, research_max_packed_excerpts)`, 24 by default, so 8 beside 16 first-round hits, and none once `answer_hit_limit` is at or above the cap and the first round is full; the prompt budget still trims from the tail. Once the cap leaves no room the search is no longer offered (Ceilings, above). Research mode's stage runs before [neighbour expansion](#neighbour-expansion) and this one after it, so the neighbours expansion appended are not counted, and a turn's searches add as many hits in either mode. The query never reaches the live-read planner, the coding classifier or the retrieval-derived prompt decisions. A search that adds no new hit is stated and ends the loop (`no_new_hits`), as a research round does (the maintainer's ruling of 2026-12-07). With `TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED` on and a source tool in the catalogue that can still be called, it is stated and the loop goes on with `manuals_search` no longer offered in that turn, so a turn makes at most one search that adds nothing; a reply that asks for the search again then ends the loop as `no_new_hits`, and with no source call left the first such search ends it as before. The stop vocabulary and its counts are unchanged. A search of the loop that fails, its own timeout included, is stated in the ledger and in the next planning prompt (`the search failed`, or the words of a search cut by the answer reserve when it ran out of time), counts, and is not offered again in the turn, which ends as `search_failed` when no other tool is left or the model asks for a search again; the reads beside it finish and are kept, and the answer is written from what is held (ADR-0017 S14). The turn record's entry says `error` or `timeout`. Only the first retrieval's failure is the fixed `upstream_error` (`retrieval failed`), carried as the stream's error frame under status 200 ([stream first](#3-streaming-sse)), with no answer |
| Several reads per step (D1, D2, proposed amendment of 2026-12-17, pending the maintainer) | `tool_research_reads_per_step` (default 1: nothing of this row applies). Above 1 the planning system prompt is `answer_tools.plan_system_prompt(n)`, the default one with `PLAN_BATCH_FORM` inserted, and `parse_action` also accepts `{"reads": [{"tool", "args"}, ...]}` with 1 to n entries (empty, longer, or any other shape: `malformed_reply`; a reply cut by the length limit is asked once more as at 1, [length recovery](#length-recovery), and that reply is parsed with the same n). Admission, in the order named, per read: `validated_read`, then the query screens (also against the searches named before it) or the repeat check (also against the reads named before it), then the ceilings counting the reads admitted before it. A refused read makes no call and is recorded as (step, reason) in `ToolLedger.refused`; the loop ends only when every read of the reply was refused, under the first one's reason (with `TOOL_RESEARCH_REPLAN_ENABLED` on, after one more planning step: the Replan row). The admitted reads run as tasks started in one place (`_together`). The first is made at once, as the one read of a step is, so a step of one read never waits for another turn; each further one first takes its source's slot of `InFlight` (one object per agent process, made in lifespan from the four `tool_research_*_in_flight` Settings; step 0 and the ordinary read are outside it), which therefore bounds what several reads per step add and not the one read every concurrent turn may have in flight. A further read waits for its slot no longer than the stage may still wait (the stage budget, or the time before the answer reserve), whichever turn holds the slots; one still waiting then, or given its slot after that time, is never made and the stage ends `stage_budget`; a search that fails is an `unavailable` result of its own and the reads beside it finish; a read that raises (none does for a fault of its source) cancels the others, which are awaited before it is re-raised. A slot comes back when the step stops waiting for its read, with one exception. A z/OS read (`Source.held_to_end`) is one FTP session of the bridge's user behind a request in a worker thread that no cancellation reaches; the app makes it through `answer_tools.to_its_end`, and a further one keeps its slot until that thread has ended: the agent's request to the bridge returned its answer or its failure, or the agent's client gave up (each wait of the request is at most `ZOWE_MCP_TIMEOUT_S`; a connection that cannot be made is tried `HTTP_CONNECT_RETRIES` more times), whatever ended the step's wait first (the read's own timeout, the answer reserve, a client that left). The bridge answers only after it closed the FTP session. Holding a slot, the read is asked with that whole timeout and not the step's shortened wait, so the slot follows the bridge's answer and not a request cut short, and its audit line states what the bridge answered (a read that completed after the step stopped waiting is audited as read, with its bytes, while the turn records it `unavailable`); a read whose step left before a worker thread was free for it is never made. When the step leaves first the agent logs one `WARNING`, `tool research zos read outlived its step and keeps its slot of further reads until it ends (N of K kept so)` (counts only; also when the read's own timeout ended the wait, a moment before its request ended), and the slot comes back once, when the thread ends; until then the further z/OS reads of every turn wait as for any taken slot and are not made when their stage's time runs out. One agent process therefore never has more of the agent's requests to the bridge for further reads in flight than the key, whatever its turns do or abandon; the z/OS reads that take no slot (each step's first read, step 0, the ordinary read) are beside that as with one read per step, one a turn left behind until its own client timeout. Not covered: the moment between the agent's request ending and the bridge's own call deadline, the agent's `ZOWE_MCP_TIMEOUT_S` counted from the call's arrival at the bridge ([deploy](deploy.md#zos-call-deadline)): the request's transit and the session's close, during which its FTP session is still open while the slot is back. A Splunk search, a GitLab read and a manuals search are requests the agent itself cancels with the wait, and each gateway counts the agent's calls in flight itself (every pod's and every read, first or further; a call over its limit waits there, S15), so their slots come back when the step stops waiting. Results are taken up in the order named whatever order they ended in: observations, searches, the hits that fill the packed room (a search named after one that filled it adds 0 and is not `no_new_hits`), ledger and prompts. Per source the loop looks up one table, `answer_tools.SOURCES` (lane, ceiling, limit in flight, one read's timeout, the result of a read the reserve cut, numbering). Progress states one step for the reads of one reply (`read` when a source is read, else `search`); the step span adds `rag.tool_step_reads`, `rag.tool_step_refused` and `rag.tool_step_refusals`, the stage span `rag.tool_research_refused` when any |
| Replan after a step that made no call (D1, D2, amendment of 2026-12-19) | `tool_research_replan_enabled` (`TOOL_RESEARCH_REPLAN_ENABLED`, default false: nothing of this row applies). With it on, a step that made no call, a reply that is `malformed_reply` or one whose every read was refused for a reason in `answer_tools.REPLANNED` (`unknown_tool`, `invalid_arguments`, `path_with_space`, `repeated_action`, `duplicate_query`, `screen_unsearchable`, `screen_too_long`, or the ceiling of a tool no longer offered: `source_call_limit`, `search_limit`, `packed_cap`), does not end the loop: the next step is planned. Never after `screen_trap` (alone or among the step's refusals), a reply asking again for a withdrawn fruitless search (`no_new_hits`), `plan_length`, a failed or timed-out planning call, or a bound. Each later planning prompt of the turn holds `answer_tools.no_call_section`: after the calls made (after the tools, or the earlier reads, when none was made) and before the excerpt frame, `NO_CALL_HEADING` (`Steps that made no call (nothing was read):`) and one line per such step, in order, `- step N: <STOP_SENTENCES[reason]>.` (a step of several reads all refused: its first read's reason); nothing of the reply. Once in a row: a second consecutive such step ends the loop under its own reason with its sentence; a step that made a call starts again. Above one read per step a step where one read ran made a call (no replan, its refused reads not stated). Each replan is an ordinary step under the step ceiling, the stage budget, the answer reserve and the prompt-fit check; a bound reached before its planning call (the last step, no time, a prompt that no longer fits) ends the loop under the reason of the step that made no call, never `step_limit`; a replan call that fails keeps its own `plan_*` reason. With the key on every refused read is recorded in `ToolLedger.refused`, at one read per step too (`refused_reads`, `rag.tool_research_refused`, the turn record's `refused`); a step whose reply was no action keeps the span action `malformed`; a turn that then ends on `done` has no stop sentence. Progress states each replan as another planning step |
| Guidance (D2, D3, amendment of 2026-12-23) | `tool_research_guidance_enabled` (`TOOL_RESEARCH_GUIDANCE_ENABLED`, default false: nothing of this row applies and every byte is as before). Owner `agent/tool_guidance.py`, which holds every text. **Names:** while `dataset_read`, `member_list`, `dataset_list` or `dataset_lines` is in the turn's catalogue (so never for a user outside `ZOS_TOOL_GROUPS`), each planning prompt lists after the tools at most `NAMES_SHOWN_MAX` (8) names of the bridge's lists that fit (`fitting`: the last qualifier or member of a tried read, then a qualifier or member the query names), in the site's order; every name of the lists counts as named for `dataset_named`, a name in one of the agent's own texts never does. **Corrections:** after the calls made, one line per request that brought nothing: the fixed text of what was wrong and at most `CLOSE_NAMES_MAX` (3) close names (`close_names`), none while the bridge answers `names_held` and none for `is_library`, where the name was right and a member is missing. A step that made no call for a reason in `REPLANNED`, and a request refused before anything was sent (`UNSENT`, per tool the codes given only before a logon or an upstream call: a data set tool's `denied`, `invalid_request` and `names_held`, and `not_in_code_page` of `dataset_lines`; the gateways' `invalid_arguments`; a job tool's `denied` and GitLab's `project_not_allowed` can follow one, so they count as reads), each take one of the turn's `CORRECTIONS_MAX` (3): the loop goes on and the request counts only in `MAX_SOURCE_CALLS`. The Replan row does not apply meanwhile. **Answer:** when a data set read brought nothing and no other read brought its member, `SiteNote` gives the answer prompt a statement and the answer one paragraph after the ledger with the names that fit, and the turn is recorded as feedback only while live turns are kept. The bridge and the security product decide each read as before; no name is logged |
| Parts and notes (D1, D2, D5, amendment accepted 2026-12-24) | `tool_research_notes_enabled` (`TOOL_RESEARCH_NOTES_ENABLED`, default false: nothing of this row applies and every byte is as before). Owners `agent/read_parts.py` (choice, shares) and `agent/plan_memory.py` (notes, the prompt's view), which hold every text. **Part:** a read over `PLAN_OBSERVATION_CHARS`, or an excerpt over `PLAN_EXCERPT_CHARS`, is shown in that same size as its start and the lines holding a name, number, code or time of the searched texts, the call's target, the notes or another read, rarest first, with 2 lines around each; a read's lines are numbered, and the block states the lines in all, those not shown and each gap. A search's or listing's row is cut only when it does not fit alone; a CI job log keeps its end; any other line over 400 characters is shown in pieces. A read that fits with its numbers is whole, each line after its number (a search's number is its row; a listing's bridge line is 1); a result with no line of its source (an empty search or listing) is not numbered. The answer prompt has no line numbers. **Notes:** `plan_system_prompt(n, notes=True)` offers a `notes` list; `split_notes` takes it off before `parse_action`, so nothing in it affects the action. `take_notes` keeps a note only when its read brought text, the prompt showed the line and the source wrote it (`SourceResult.own_line`), and copies the line (240 characters, 5 lines, remark 200; half surrogate pairs, control and format characters taken out); a wrong line number is corrected when exactly one shown line holds the note's `text`. Kept for the turn, shown last in later planning prompts between the `PLANNER_NOTES` lines (`prompt_frames.neutralize_notes`), 4,000 characters, oldest out first. **Excerpts:** beyond `PLAN_MAX_EXCERPTS` the latest search's stand first and one line counts those not shown. A prompt that does not fit is asked as with the key off before `prompt_budget`. **Answer:** `ToolLedger.observations` is a `TurnReads`; when a read is cut, the same `ZOS_WINDOW_SHARE` is divided again by `fair_shares` (equal shares, unused room passed on), noted lines first (of a long line, the part with the noted words), never where `follow.fit` would then leave out more members of a followed job; the planner's map of that job counts the lines the part shows whole (`follow.in_heads`); a read with any line not there whole is `truncated`, and only whole rows count as shown; a prompt that is over its limit or holds no excerpt that way is built once more with the reads as with the key off (`answer._refuses_no_shared_read`, one log line), so the key refuses no question; no note's words reach the prompt |
| Site map (D3, amendment of 2026-12-23) | `tool_research_site_map`, read only with guidance on and a z/OS data set tool in the turn's catalogue. Owners `site_map.py` (the file's rules, symbols, matching) and `agent/tool_guidance.py` (texts, `Guidance.placed`). **Matched:** the kinds of library, member patterns (`PROGxx`) and systems the query names pick the entries; their exact names on the systems named stand right after the query. The system is the question's, else that of the user's last message that names one (`said`: user messages only), else the default. An upper-case word one character off a system's name counts as an unknown system: nothing is placed. **Placed:** a kind in a data set's place (`PARMLIB(PROG00)`) and a manual's name for a kind (`Role.example`: `SYS1.<KIND>` or a `manual_names` entry) that neither the user nor a read gave become the first library of the order not yet tried for that member, before validation (while `dataset_lines` is listed, accepted 2026-12-24: a name keeps the first place it was given for the whole turn, whichever tool asks, until a call answered `not_found`, `not_readable` or `denied` for it or listed no member; a query to the manuals gives no place); so does a later library of the order that no excerpt names while an earlier one was not tried and none held the member. A full name in the question goes before all of this for its member. Any other name is read as asked. With no or several systems that request is refused with its own text. The replaced name is stated in the next prompt and under the list of reads; there code also says of which system the names asked for are, and that it is the default or the one named earlier when the question names none (`_asked_of`). **Named:** every exact name of the map on the turn's systems counts as named. **Read text:** a symbolic name in a data set that was read is shown with its exact name on that system, unless the JCL sets that symbol itself or a substring follows. **Stored replies:** the age of a facts member that was read, computed from its first line's time (with an offset from UTC) and compared with `old_after_hours`, or that it is not known, stands in the answer prompt and under the reads (`_ages`). **After a miss:** the next library, one name. **Answer:** the entries that fit, as a convention and no citation. `SiteNote`, not the lists of the Guidance row, whenever something of the map fits. The `turn_calls` line gets `first_read` and the stage span `rag.tool_research_first_read`: `hit` or `miss` for the first z/OS data set read the model chose, never a name |
| Call (D2, D3) | One call in flight (the reads of one reply together, with several reads per step), through `fetch_live` and the bridge, which stays the authority: a valid name off its allowlist reads `denied` with no FTP command, is stated in the ledger, and the loop may continue. No retry |
| Member listing (D2, D3; ADR-0012 D2 as proposed, pending the maintainer) | `member_list` (`live_state.list_named`) is a z/OS call: it counts against the z/OS ceiling and the source-call total as a read does, shares `zowe_mcp_timeout_s`, and the same library and prefix twice is `repeated_action`. Its canonical target is `<LIBRARY>(<PREFIX>*)` (`<LIBRARY>(*)` without a prefix), and the bridge is sent exactly the model's `library` and `prefix`: the bridge checks the library against its library list and writes the one `*` itself. The bridge's rows (newest changed first, those without statistics after them by name) come back inside the z/OS frame (`tool=member_list`); the agent keeps the first `tool_research_listing_rows` (default 50, 1..100) that fit in `PLAN_OBSERVATION_CHARS`, ends a cut list with the bridge's own "Members not shown: N. A longer prefix narrows the list." line, and states the outcome `truncated` (`row_cap`, or the bridge's own cap code) whenever rows exist that the model was not shown. Ledger: `[z/OS observation] <target>: member list read from z/OS, acquired_at <t>, outcome: complete (members: N, with a changed date: M).`, or `outcome: truncated (members shown: K; more exist). Only part of the list was used.`; either ends with `Some directory lines could not be read, so members may be missing.` when the bridge left out directory lines it could not read; a listing that brought no text has the read's fixed `z/OS read of <target> not used` line. The response's `observations` entry adds `rows` (rows shown); the audit line is the read's, `tools` `["member_list"]` and `targets` the canonical target. A name a listing shows is data: nothing reads it unless the planner asks for it by an ordinary `dataset_read`, which the bridge checks against its own lists like any other name. A chat holding a listing line is refused by the [state of play](#state-of-play) whether or not the strip key is on |
| Data set list (D2, D3; accepted 2026-12-24) | `dataset_list` (`live_state.list_named`) is one z/OS call, as a member list is, and shares its row bound, caps and audit line. Its target is the pattern as written: `zos_names.dataset_pattern`, upper case, first qualifier written out, else `invalid_arguments` with no call. While the bridge has no list of data sets, the first qualifier must also stand in the text the turn holds, alone or at the start of a name (`answer_tools.dataset_named`). The rows are by name. Ledger: ``[z/OS observation] `<pattern>`: data set list read from z/OS, acquired_at <t>, outcome: complete (names: N).``, or `outcome: truncated (names shown: N; more may exist). Only part of the list was used.`; the bracket adds `, not permitted and left out: M` when the bridge hid names, and the line ends with `Some lines of the list could not be read, so names may be missing.` when it left lines out. A pattern that holds a `*` stands as code there, also in the line of a list that gave no answer (`live_state.ledger_name`), since a chat would show two `*` as emphasis; the readers of ledger lines take the marks off again. Names of a list are data: each is read only by an ordinary read, checked as any other, but they count as text the turn holds. A list is no read of the member or library a question asked for (Guidance row) |
| Lines of a data set (D2, D3; accepted 2026-12-24) | `dataset_lines` (`live_state.read_named_lines`) is one z/OS call, as a read is, with a read's timeout, groups and checks of the name. Arguments: `dataset`, one exact name, with `find` (1 to 3 plain texts of 2 to 64 characters), `from_line` (from 1), or both (`zos_lines.lines_wanted`); anything else is `invalid_arguments` with no call. The same three twice is `repeated_action`; another text in the same data set is a new call. What is looked for is the model's text: it reaches the bridge and stands inside the z/OS frame, before the lines, and in no ledger line, log line, progress line or response field, which hold the data set's name (`SourceRead.shown`). It names nothing for `dataset_named`. The body is the bridge's rows, `<number>: <text>` for a line that holds a text and `<number>- <text>` for one near it, `--` where lines are left out; a pointer to a row gives the line's own number. Ledger: `[z/OS observation] <name>: lines searched in z/OS, acquired_at <t>, outcome: complete (lines looked through: A to B, lines found: N).`, or `outcome: truncated (lines looked through: A to B, lines found: N, shown: K). Only part was looked through or shown.`; without `find`, `lines read from z/OS` with `(lines: A to B)` and, when cut, `Only part of the data set was read.`; a call that brought no text has the read's line as `z/OS read of lines of <name> not used`. An answered search counts as text it brought even with no line, since that is its finding; it is `complete` only when the data set was looked through from line 1 to its end, every line found is shown whole and no line may hold the text unseen (`not_judged`: `Other lines may hold it and not be found.`). `not_in_code_page` (a text has characters that the bridge's code page does not hold) is no z/OS call, with guidance on or off, and counts in `MAX_SOURCE_CALLS` |
| Job status and job log (D2, D3; ADR-0017 and ADR-0012 amendments proposed 2026-12-20, pending the maintainer) | `job_status` and `jes_spool_read` (`live_state.read_named_job`) are z/OS calls through the bridge's existing operations: each counts against the z/OS ceiling and the source-call total as a read does, shares `zowe_mcp_timeout_s`, and the same target twice is `repeated_action`. `job_status` takes exactly `{"job_id": "JOBnnnnn"}` (JOB and 5 to 7 digits, or J and 7 digits) or exactly `{"job_name", "owner"}` (each 1 to 8 upper-case name characters); its target is `JOBnnnnn` or `NAME/OWNER`. `jes_spool_read` takes exactly `{"job_id", "ddname"}` with `ddname` `JESMSGLG` or `JESYSMSG`; its target is `JOBnnnnn(DD)`, and the bridge finds that DD's spool id in its own listing of the job, so no spool id comes from the model. Nothing is trimmed, folded or repaired; a wildcard, another DD, a spool id or any other key is `invalid_arguments`. Exact-target rule (`answer_tools.job_named`): a job call is made only when each name it sends (the id, or the name and the owner) stands as a whole word, in any case, in what the step holds before its reads (the searched texts, the excerpts the planning prompt shows and the text of every read this turn made so far; a read's target and the earlier-reads lines name nothing, being names the model wrote); otherwise `invalid_arguments` with no call. The bridge's job name and owner prefix lists stay the authority (and the only real guard for the name and owner form, whose two short names a question or an excerpt often holds as ordinary words): a job off them reads `denied` with no `RETR`, and a server that refuses the JES interface reads `unavailable` ("the z/OS JES interface is unavailable"). A log of a job that JES does not list reads `not_found`, with the code `not_on_spool` where the security product decides about jobs. The result comes back inside the z/OS frame (`tool=job_status` or `tool=jes_spool_read`) and counts as evidence under the observation rules as a read's does; a log the bridge windowed is its first and last lines and reads `truncated` (`byte_cap`), as does a [job list that left something out](#zos-job-list), and a planning prompt shows its first `PLAN_OBSERVATION_CHARS`. Ledger lines: `[z/OS observation] <target>: job status read from z/OS, …` and `… job log read from z/OS, …`; the state of play refuses a chat holding one (there is no line to strip it to) and the earlier-reads list does not list them. Audit: the ordinary z/OS audit line, ids and counts only. A status and a log are two calls, the default z/OS ceiling: a job question usually needs `TOOL_RESEARCH_MAX_ZOS_CALLS` raised (at most 6), more so with `dataset_read` listed, whose step 0 counts. Tool lines (new prompt bytes, sent only while listed): `answer_tools._TOOL_LINES["job_status"]` and `["jes_spool_read"]` |
| Splunk search (D2 to D5, D7; ADR-0015) | `splunk_search` takes exactly `{"template": "<name>", "parameters": {...}}`: a template the gateway lists for the agent (`jobs-by-program`, `job-steps`, `failed-steps`, `jobs-by-dataset`, or with the site's `system` names `dataset-use` and `job-datasets` ([their rows and limits](team-tools.md#splunk-data-set-use)), defined with their SPL in `gateways/smf_templates.json`) and exactly its parameters, `days` (1 to the window the gateway lists for it, at most `splunk_tool.WINDOW_CEILING_DAYS` = 366) and the template's names: a job or program name (1 to 8 of A-Z 0-9 # $ @, not starting with a digit), a data set name (two or more such qualifiers, `-` allowed after the first character, at most 44, no member). Nothing is trimmed, folded, quoted or repaired; anything else is `invalid_arguments` with no call. The canonical target is `<template> <name>=<value> ... days=<N>` in the template's order; the same target twice is `repeated_action`. After what `days` is, the tool's line in the planning prompt says `Use 1 unless the question needs a longer window; if nothing is found, search again with more days.` (`splunk_tool.SMF_USUAL_DAYS`), only while an SMF template is offered that can search more than one day; code fills in no `days`. The same search with another `days` is another target, so it is made, and it counts against `tool_research_max_splunk_calls` (2; at 1 no second search is possible). An empty search and a cut one read differently to the planner, each with its window ("not seen in the window", "Only part of the result was used."). Above one read per step a reply that names one day and seven days together is not refused: both searches run and both count. The model never writes SPL: the agent calls the gateway's tool for the template as the caller `service:rag-agent` (`Authorization: Bearer` its own secret, `X-Rag-Audit-Tag` the turn's tag), and the gateway composes the search from the template and the site's names ([team tools](team-tools.md)). One call, its own timeout `tool_research_splunk_timeout_s` cut at the answer reserve and stated to the gateway (`X-Rag-Time-Left-Ms`), a wait for a slot there included (at most half of it); a connection not made in 5 s is `upstream_error`; no retry. Two searches wait up to 120 s at the default timeout and 240 s at its 120 s ceiling; both reach their timeouts only with a stage budget above 120 s plus the two planning calls that start them (the second must start before the budget ends; a search in flight is cut only by its own timeout or the answer reserve) and an operation deadline above 473 s (the default 232 s reserve, its 1 s guard and 240 s, plus the other steps), and at 301 s (68 s before the reserve) one default search can finish only if the steps before it take under 8 s, and a second is cut (its Splunk job runs on). Start-up refuses the tool unless `tool_research_splunk_paced_check` is true and the operation deadline (`tool_research_deadline_s` when set, else `request_deadline_s`) exceeds 300 s (ADR-0017 D6, D10 step 5); validate and deploy also hold it below `ROUTE_TIMEOUT_S`, so the route is 302 s or more. Rows are capped at `splunk_tool.MAX_ROWS` (200) and `MAX_BYTES` (64 KiB) after the gateway's own row cap; a result at either cap, or with a field the gateway shortened, is `truncated` (`row_cap`) and its block ends with the fixed line `[... more rows may have matched, or part of a row is missing ...]`. No rows reads "No rows: not seen in the window (the last N days)." ("the last day" for one day). A gateway refusal is its fixed outcome: `invalid_arguments` is `denied`; `busy`, `rate_limited`, `search_refused`, `timeout`, `unauthorized`, `upstream_too_large`, `upstream_unavailable` and `upstream_refused` are `unavailable` with their own fixed text, and every other code is `upstream_error`, never upstream text. In the answer prompt the rows are one block in the `UNTRUSTED SPLUNK OBSERVATION` frame, sharing `ZOS_WINDOW_SHARE` with z/OS reads in acquisition order, and the system prompt gains `SYSTEM_PROMPT_SPLUNK_EXTENSION` (with a general search in the prompt, its text in the row above instead; the z/OS protocol only when a z/OS read is in the prompt). The ledger line is `[Splunk observation] <target>: searched Splunk over the last N days, acquired_at <time>, outcome: <outcome> (rows: R).`, where R is the rows the model was shown and reads `S of N received` when fewer were shown than the gateway returned, or `...: not seen in the window.` for no rows; a failed search reads `Splunk search <target>: the search gave no answer, acquired_at <time>, outcome: <outcome> (<code>): <text>.` The response entry's `rows` is the rows shown and `rows_received` the rows returned. Rows are never cached. **Site templates (ADR-0017 S13, proposed; none by default):** a template the gateway lists for the agent because its operator marked it `offer_to_agent` ([team tools](team-tools.md#splunk-agent-templates)) is offered beside the SMF templates, under the heading "Site templates, written by this site's operators", with its own description and parameters, `earliest` and `latest` (relative times: `now`, or `-` and a number with `s`, `m`, `h`, `d` or `w`, optionally a `@` snap; the window, its snaps resolved conservatively, at most the template's `max_window_s`) and optionally `rows` (1 to the listed cap, at most 200). When the operator wrote `default_earliest`, the template's line says after its window `Use "earliest": "<value>" unless the question needs a longer window.`; without it the line is as before, the built-in `-1h` is never shown, and `earliest` and `latest` are required either way. With no site template listed the planning prompt has no site section; with one, the tool's line and the SMF lines are the same and the site section follows them. Values are checked as the gateway types them (identifier `[A-Za-z0-9_.:-]{1,64}`, one of an enum's values, an integer in range), never repaired; anything else is `invalid_arguments` with no call. The canonical target is `<template> earliest=E latest=L [rows=R] <name>=<value> ...` (repeats are `repeated_action`), but every line, prompt and response shows only `<template> earliest=E latest=L`: the ledger reads `...: searched Splunk over the window from E to L, ...`, the response entry's `window_days` is null, and, when the template has `lag_s` and the window ends inside it, the ledger line and the observation block add "The data can lag by up to N seconds, so the end of the window may be incomplete." The answer prompt's `SYSTEM_PROMPT_SPLUNK_EXTENSION` is unchanged. At start-up a listed site template the agent cannot represent (a description or parameter outside the bounds, an unknown kind) or that is past `tool_research_max_splunk_templates` is not offered; one line `tool_research_splunk_site_templates` with `offered` and `not_offered` counts, and in `failed_checks` the names of the first 20 not offered with the check each failed, is logged while any site template is listed (a warning when one is not offered, or, with more than `SITE_FULL_LINES` of them, when `MAX_ROWS` lowers a template's rows: `rows_lowered_for`). Which form of the list a planning prompt holds is chosen for each step from that step's own prompt (`agent/tool_lines.py`, by the check that would refuse it): as described next when that fits, else the longest that does of fewer whole lines (down to `SITE_LEAST_FULL_LINES`, 4), the others by name alone with ever fewer whole lines, the last of the operator's order left out, and at last the tool not offered in the step; so a step ends under `prompt_budget` only when it would without any template. One line a turn, `tool_research_splunk_templates_do_not_fit`, counts the steps and the shortest form. With more than `SITE_FULL_LINES` (12) site templates a prompt holds twelve whole lines and a short line for every other, chosen by `agent/splunk_lines.py`; an `invalid_arguments` call of a short-listed one brings its whole line back once, until that template is searched or the step no longer offers the tool, and does not end the loop ([how many](team-tools.md#splunk-agent-templates)) |
| General Splunk search (ADR-0017 S46, ADR-0015; accepted 2026-12-24) | `splunk_explore` (`agent/splunk_explore.py`) takes a request of checked parts and is offered only when the gateway lists it, which it does while its configuration holds a catalogue ([team tools](team-tools.md#splunk-explore)); listed without one, the catalogue is empty (`no_splunk_catalogue`). The agent checks the closed keys and forms, the characters of each value and the sources; anything else is `invalid_arguments` with no call. The gateway checks the rest and the price; a request it does not run is `denied` (`request_refused`, or `refused_after_count` when it asked the index for a count first) with its reason in the ledger; the first is corrected as an unsent call is with `TOOL_RESEARCH_GUIDANCE_ENABLED` on, the second counts as a call. The canonical target is `splunk_explore form=F source=S [fields=…] [times] request=<JSON>`; everything shown or audited stops before `request=`, and a field the catalogue does not name is said to be one, not repeated. The ledger line is `[Splunk observation] <shown target>: one general search, acquired_at <time>, outcome: <outcome> (rows: R). <the gateway's note>`. It stays within `earlier_reads.MAX_LINE_CHARS`, so a later turn reads its time back: the target shows at most 400 characters (`SHOWN_MAX`; more fields are `+N-more`) and the note holds at most 1,440 (`NOTE_MAX`). It counts against `tool_research_max_splunk_calls` with `splunk_search`, has the same timeout and row and byte caps, and its audit line names `splunk_explore`. Such a read is not named to a later turn's planner (`earlier_reads`). With such a result in the answer prompt, alone or beside template searches, the system prompt gains `SYSTEM_PROMPT_SPLUNK_SEARCH_EXTENSION` in place of `SYSTEM_PROMPT_SPLUNK_EXTENSION` (`splunk_protocol`), one text that holds for both: no rows means only that the search found nothing, and the gateway's lines say whether anything can be concluded. Each planning step holds the longest form of its line that fits (`tool_lines.ToolLines`): whole; each source with its open fields' names only; not offered in that step. It gives way before the site templates are shortened, and one line a turn, `tool_research_splunk_explore_does_not_fit`, holds the number of `steps` and the shortest `form` (`names_only` or `left_out`) |
| GitLab reads (D2 to D5, D7; ADR-0014 as amended) | `read_file` takes exactly `{"project": "<path>", "file_path": "<path>"}` and optionally `"ref"`; `read_job_log` takes exactly `{"project": "<path>", "job_id": <integer>}` (no tail: the gateway's own default tail, half its result cap, with its look-behind for key redaction). Each value is checked against the input schema the gateway lists for the agent (the gateway's own patterns, lengths and ranges) and against the agent's narrower grammar before any call: a project or ref holds printable ASCII and no space; a file path is `/`-separated segments of letters, digits and combining marks of any script and `. _ + @ # $ % = , ~ -`, with no empty, `.` or `..` segment and no segment over 255 UTF-8 bytes (a file name a repository can hold), at most 1024 characters, so no whitespace, line break, angle bracket or lookalike, control or format character can reach a target; and a target, or any value of it, that `prompt_frames.neutralize_frames` would alter is refused, so the rule is the shared neutraliser's own: under its folding (dashes, `_` and white space between a delimiter's words included) no accepted target spells a delimiter. Nothing is trimmed, folded or repaired; anything else is `invalid_arguments`, and a file path holding a space is `path_with_space` (its own sentence, so a user learns the limit), both with no call. There is no search, listing or free-text tool. The canonical target is `project=<P> file=<F>[ ref=<R>]` or `project=<P> job=<N>`; the same target twice is `repeated_action`. The agent calls the gateway as the caller `service:rag-agent` (`Authorization: Bearer` its own secret `tool_research_gitlab_secret`, `X-Rag-Audit-Tag` the turn's tag, which the gateway's call line records as `tag_hash`), and the gateway applies its project allowlist, GET-only client and caps (ADR-0014 D3). One call, its own timeout `tool_research_gitlab_timeout_s` (default 30 s, 5..120) cut at the answer reserve; no retry. The agent keeps at most `gitlab_tool.MAX_BYTES` (64 KiB) of the text at a line end, the start of a file and the end of a job log, so one read cannot crowd the prompts; a cut text is `truncated` (`cut`) and shows a fixed line on the cut side, and so is a job log that holds a line of the gateway's on a part it left out or did not read. Control and format characters are dropped from the text (tab and newline kept). A gateway refusal is its fixed outcome (`gitlab_tool._OUTCOMES`): `invalid_arguments` and `project_not_allowed` are `denied`, `not_found` is `not_found`, every other known code `unavailable` with its own fixed text, and any other code `upstream_error`, never upstream text. In the planning and the answer prompt the text is one block in the `UNTRUSTED GITLAB OBSERVATION` frame (`prompt_frames.GITLAB`), neutralised as every source's is (the untrusted-text row below: once its parts, the cut marker included, are joined, and before it is priced or cut), sharing `ZOS_WINDOW_SHARE` with the other reads in acquisition order, and the system prompt gains `SYSTEM_PROMPT_GITLAB_EXTENSION`. A target is text the model wrote, so it is shown by one rule. In both prompts, outside the untrusted frame, a read is named only by fixed words (`GitLabObservation.named`): `read N (<tool>)`, N its ordinal among the request's GitLab reads, with `, project <P>` once GitLab returned the read (the gateway resolved the project inside its allowlist); the canonical target is the first line inside the read's frame, `read N: <target>`, through the shared neutraliser. The planning prompt lists every read made this way (`[GitLab observation] read N (<tool>, project <P>): read from GitLab, ...`) and gives every GitLab read a frame, one that brought no text included, holding that line, so the planner sees what it already asked. The answer's ledger and the response's `observations[].target` show a target only for a read that returned text (`shown_target`): `project=<P> file=<F>` or `project=<P> job=<N>`, the path cut to `gitlab_tool.SHOWN_VALUE_MAX` (255) characters with `…` and neutralised, and a ref never shown outside the frame; that ledger line is `[GitLab observation] <shown target>: read from GitLab, acquired_at <time>, outcome: <outcome>.` A read that brought no text (refused, missing, failed or timed out) is listed as `GitLab read N (<tool>) not used, acquired_at <time>, outcome: <outcome> (<code>): <text>.`, and its response entry's `target` is null. Text is never cached |
| Stage budget (D2) | One `tool_research_stage_budget_s` across the loop's steps (step 0 runs before it starts), not renewed, checked before each planning call and before each tool call (`stage_budget`). A read or search in flight at expiry finishes under its own timeout and its result is kept (ADR-0013 D4 for a search) |
| Answer reserve at run time (D2) | No wait of the stage outlasts `deadline left − tool_research_answer_reserve_s − RESERVE_GUARD_S` (1 s; the deadline is the turn's operation deadline when set, else the request deadline), so the stage never spends reserve time, whatever ran before it. Step 0, each planning call (its prompt-fit check included) and each read wait at most `min(own bound, that time)`; the read's HTTP timeout is shortened to the same value (above one read per step a further z/OS read, which holds a slot, keeps `ZOWE_MCP_TIMEOUT_S` as its HTTP timeout while its wait is cut the same: [several reads per step](#tool-directed-research)). With no such time left, step 0 makes no read (a marked chat keeps its notice) and no planning call or read starts; the stop reason is `stage_budget` with its fixed sentence. A read whose wait is cut is recorded as `unavailable` (`timeout`), still counts, and its worker thread may finish later and write its own audit line. A search waits at most that time (its own bound is its legs' timeouts); one cut there is stated as not finished, adds no hits, still counts, is audited as `timeout`, and is not a `502`: the turn answers from the evidence held, the third outcome of a search beside finishing and the fixed `502` (ADR-0017 D2, the maintainer's ruling of 2026-12-07). A request that reaches the stage with less than the reserve left keeps what it has: the stage adds no wait |
| Client disconnect | The first retrieval, step 0 and the loop run inside the response stream, where a disconnect is noticed in every phase. It cancels the wait on the retrieval, planning call, read or search in flight, starts no further step, calls no answer model, writes nothing more, and ends the request as `client_disconnect`, recorded as a disconnect before the response (no `rag.stream_aborted`, no `answer_alert`), with slot and body bytes released. Each bridge request already in a worker thread (several above one read per step) ends under its own timeout and writes its own audit line; a further z/OS read of a step keeps its slot until then. From the answer call on a disconnect ends the stream as on every stream: the keepalive stops, the answer call is closed and the slot is released |
| Stream (D6) | The response starts once the turn is validated and admitted, before the first retrieval ([stream first](#3-streaming-sse)), on both routes. Each step (the first retrieval, step 0's read, each planning call and the read or search it asked for) is stated `started` when it starts and, unless it ends the turn, `done` when it ends, with one number, then `answering started`; a planning call that is not made (the loop ended at a ceiling with nothing left to offer) has no frame; the `: keepalive` comment is written whenever `KEEPALIVE_INTERVAL_S` passes without a frame until the first model token, a terminal frame or the deadline. The ledger is agent text and does not end the comments. Frames hold the closed kinds and a step number only: never a dataset name, query, argument, outcome, stop reason or planning text. A turn refused before admission (the `422` entries) is the same JSON as before, with no frame. A failed first retrieval (the fixed `upstream_error` / `retrieval failed`) and an expired deadline (`deadline_exceeded`) end the turn as the stream's error frame with that code and message, recorded as the `502` and `504` they replace |
| Untrusted text (D5) | In the planning prompt excerpt text sits between `<<<EXCERPTS_DATA>>>` lines and each read in its source's observation frame; in searched texts, excerpt text and labels, ledger lines and observation text, in the answer prompt's excerpts, observations, image transcriptions and `splunk_context`, and in the [selection](#candidate-selection) prompt's searched texts and each candidate's cite, heading and text (not the user's typed question in the answer prompt: the user is the principal), every frame's delimiters (`prompt_frames.neutralize_frames`: the excerpt tags, the excerpt-data lines and every source's observation lines, whatever tools the request offers) are found by their words under one folding (NFKD, the module's one table of confusable letters, dashes, slashes and brackets, case folding; format, control and combining characters, white space and any dashes between or inside the words ignored) and neutralized, in each frame body once its parts are joined and before it is priced or cut, so text read from one source cannot open or close another source's frame in any form that folding covers. Two joins outside a frame body get one more pass: the caller's `splunk_context` against the code-written observation header after it (`neutralize_before`, applied after the observation share is priced), and the research planning prompt's list of follow-ups. Two prices are approximate and the final count of the whole prompt holds them: that pass, and an excerpt's header and body, which are priced apart but shipped joined. A form outside the folding is not found (a confusable missing from the table, a misspelling, synonym or reordered words, an encoding, punctuation between the words, brackets of another shape), so neutralizing reduces forgery and cannot exclude it. Each frame is always closed. The [state of play](#state-of-play) neutralizes every message it frames by the same rule plus its own chat frame's lines (`neutralize_chat`). In the answer prompt every read that brought text is one block in the [observation frame](#source-observations), in acquisition order; together they get the single `ZOS_WINDOW_SHARE`, spent in that order (with the notes key on, shared fairly: the Parts and notes row) |
| Answer prompt (D5, D7) | Each source with an observation in the answer prompt appends its Observation Protocol to the system prompt. Reads that brought nothing are one entry after the observations ([outcomes](#source-result)). With `ANSWER_OBSERVATION_EVIDENCE_ENABLED` on (off by default), the [Live Evidence Protocol](#live-evidence) follows them and the instruction and closing lines name the observations as evidence beside the excerpts; the decline line is then for a question neither answers. Citations, `verification_state`, the ledger and `observations` are unchanged. A turn answered from observations alone (Pre-loop stops, above) uses the same prompt with no excerpt: the excerpt block keeps its header line and holds nothing |
| Ledger (D2, D6, D7) | The agent writes it as the first stream text, before any model token: `Live reads for this answer:`, then one numbered line per call in order (the `[z/OS observation]` citation line when its text reached the prompt; otherwise the fixed outcome text without the marker; for a search `Follow-up search of the manuals, outcome: complete (excerpts found: N, added: M, in the answer: K).`, or its fixed failed or not-finished line, never its query; M is the number of excerpts the search appended, after the packed cap, and K counts those of them that are in the answer prompt, taken from the final packed prompt (`PromptEvidence.entries`) and not from the hits appended, so a window that trims them all reads `in the answer: 0`; a planning prompt, built before packing, states the same search as `(excerpts found: N, added: M)`, the same word for the same number), then, when the loop did not end on `done`, `The investigation ended early: <fixed text per stop reason>.` (`answer_tools.STOP_SENTENCES`). No call and `done`: no ledger. A read marker in chat text can be written by the model or pasted by a person, so the ledger and notices are the chat's record, not proof of a read; the code-written [final status](#openwebui-docs-pipe) states the sources read |
| Response (D7) | The finish chunk adds `observations` (one object per call in order: `source`, `tool` and the `zos_observation` fields; a Splunk search adds `window_days` and `rows`) and `tool_research` (`stop_reason`, `steps`, `source_calls`, `searches`: the model-written searches made, 0..2; counts, never query text; and `refused_reads`, only when a reply that named several reads had one refused beside reads that ran, or with `TOOL_RESEARCH_REPLAN_ENABLED` on when any read was refused). A search is not an observation and adds no `observations` entry; its hits join `hits`. `zos_observation` stays and names z/OS reads only: the first read whose text reached the prompt, else the first read. `citations` and `verification_state` are computed from manual citations only |
| Feedback (D4) | A turn that made any source call sets `feedback_suppressed` and writes no answer record; marked-history suppression is unchanged, and a chat whose history carries `[Splunk observation]` or `[GitLab observation]` is suppressed too, whatever the tool switches say, whether or not the tool is listed (as for the z/OS marker) (without the z/OS history notice). A model answer that itself contains `[Splunk observation]` or `[GitLab observation]` is not recorded either, on both answer routes (`/v1/answer` and `/v1/chat`, JSON and stream), as with the z/OS marker, with the tool listed or not. A turn whose only calls were manuals searches is an ordinary recorded answer: its record holds the ledger's counts and never a query. With `FEEDBACK_LIVE_AND_FAILED_ENABLED` these turns are recorded as [live turns](#live-and-failed-turns) instead |
| Audit and telemetry (D4) | One `live_fetch` line per call with `step` (0 for step 0; the calls of one step share its number) and `source` added to the existing fields and the audit tag, exactly one on every line with z/OS reads on or off: the tag of the entry check, for a search and for a z/OS read alike. The mode's secret, and whether a request presented it, is in no log, span, metric, response or frame; for a search `route` is `live`, `source` is `manuals`, `tools` is `["manuals_search"]`, `targets` is empty, `bytes` is 0 and `degraded` is null, `upstream_error` (failed) or `timeout` (the stage stopped waiting: the answer reserve or a disconnect). Root span: `rag.tool_research_steps`, `rag.tool_research_calls`, `rag.tool_research_searches`, `rag.tool_research_stop_reason`, and with the notes key on `rag.tool_research_notes` and `rag.tool_research_notes_dropped` (counts, never a note); one `answer.tool_step` span per step (a [length](#length-recovery) retry shares its step's span) with `rag.tool_step`, `rag.tool_step_action` (`none` \| `done` \| `malformed` \| `refused` \| `tool`) and, after a call, `rag.tool_step_source` and `rag.tool_step_outcome` (for a search `manuals` and `complete` \| `unavailable`, with the counts `rag.tool_step_hits` and `rag.tool_step_new_hits`). For a Splunk search `route` is `live`, `source` is `splunk`, `tools` is `["splunk_search"]`, `targets` is the template's name only (never a parameter value; for a site template its name and window, `<template> earliest=E latest=L`), `bytes` the block's size and `degraded` null or the fixed outcome code. For a GitLab read `source` is `gitlab`, `tools` is the tool's name, `targets` is empty (never a project, path, ref or job id) and `bytes` and `degraded` as for Splunk. Planning replies, arguments that failed validation, search queries, Splunk parameter values, GitLab arguments and observation text never enter a log, span, metric label or feedback record. The response's ledger and `observations` state a Splunk target, and a GitLab read's project and path or job number only for a read that returned text, cut and neutralised as the GitLab reads row states (never its ref); any other GitLab read is named there by fixed words |

<a id="members-together"></a>
### A member with the members it uses

ADR-0017 S31 to S38, accepted 2026-12-24. With `tool_research_follow_enabled` a planner may add
`"with_members": true` to one `dataset_read` of a question, in a reply with that one read. The offer
stands after the tools until it was used. `agent/follow.py` makes the call and owns the texts;
`agent/member_references.py` says which names stand in a text.

**Followed:** JCL and procedures: `EXEC proc`, `PROC=`, `INCLUDE MEMBER=` and `DD DSN=lib(member)`. A
procedure or INCLUDE is looked for among the in-stream ones, then along `JCLLIB ORDER`, then in the site
map's PROCLIB libraries. LOADxx: the IEASYSxx, IEASYMxx and NUCLSTxx members, along its `PARMLIB`
statements and `SYS1.PARMLIB`. IEASYSxx: the members of the parameters in its table, along the libraries it was itself found
through. REXX: `CALL name`, `%name` and `EXEC 'lib(member)'`, the first two only when the site map holds
the library. Symbols come from `EXEC`, `PROC`, `SET` and, when one system is meant and the job can have set none of the
name, the [site map](deploy.md#site-map), which is used only while guidance is on. A DD override, also one an INCLUDE after
the EXEC brings, replaces the procedure's data set.

**Not followed, and said so:** every other name, with a reason of `NOT_FOLLOWED`: a symbol without a value, a
library that is not known, a generation or temporary data set, a member the job writes, a load module, a DD that points back.
Programs, data sets without a member and parameters outside the table get one line each. After an INCLUDE
that was not read in full, no symbol set before it is trusted, nor a system symbol, nor a DD it may override. Symbols of one
statement that depend on each other, a symbol inside apostrophes and a job with two JCLLIB statements end a name too. Each data set of a concatenation is taken by
itself. Names in control members and after `DD *` are not looked for; the map says that too.

**Bounds:** `READS_MAX` (12 with the first, member lists counted), `LEVELS_MAX` (4), no member twice, one read at a time,
none once the stage's time is spent. It ends at the first refused logon, at `REFUSED_NAMES_MAX` (2) and at
`NO_ANSWERS_MAX` (2). The call counts as one z/OS call, and its
members count under `ZOS_READS_MAX` (20) and `LIVE_READS_MAX` (30) of one question (`answer_tools.py`). When its first member brings nothing it was an ordinary failed read, and
the argument may be used again.
A member already read is not read again; its text is followed.

**Each member is an ordinary read** (`_read_one`, then the caller's `read`): group, bridge, audit line, ledger line and
observation.

**Missing or not permitted.** While the bridge has no list of data sets and the turn's catalogue has `member_list`, a library
after which the search may go on is asked for its member list first. One that gave a list or a member can be read, so what
it does not hold is `not found` and no refused name; one it lists and does not give is `not found, or may not be read`. A miss in
a library not yet known to be readable counts as refused (`REFUSED_NAMES_MAX`) and stays counted; its list is asked for right
after it, and every other unknown library is then listed before a member of it is asked for. After a miss in a readable library its list comes
before the next name, and of a list that was cut the part with that name, so the bridge never sees `GOOD_REFUSALS_MAX` (3) misses in a row
of one call. Without `member_list` the call ends instead of a third name after `MISSES_MAX` (2). The ledger and the prompt keep only the
rows looked for. The member asked for is an ordinary read, and no list is asked for it.

**An error in the following** (`_unfollowed`) never ends the turn: the member is an ordinary read, the reads made until then stay,
the stop is `error`, and the log has the type of the error alone. An in-stream procedure keeps the level of the text that calls it.

**What the model got.** `follow.fit` runs once the shares of the answer prompt are known and counts each member's lines in
its finished block: `read in full`, `read in part (n of m lines)` (n whole lines; 0 when only a part of a line is there), or `read but left out for space` when fewer than
`ROOM_MIN_CHARS` (240) would remain; that block is then dropped. The map of the prompt, the reader's line and the ledger line
say the same. In a planning prompt the map counts the heads shown there.

The planner and the answer model get the map (`Followed.statement`): per name the state, the
reason and the member and line it stands in, and the values an EXEC gave in place of a procedure's own.
After the ledger the answer has one line and the map in a `<details>` block (`Followed.paragraph`). The
step's span gets `rag.tool_step_members` and `rag.tool_step_follow_stop`.

<a id="investigation"></a>
### An investigation

ADR-0017 S47 to S51, accepted 2026-12-24. While `investigation_reads` is above 0, a tool-research turn with a live
source and no image is a round when its message starts with the word `investigate` and a question, or is `more` or
`continue`, alone or with a colon and the user's own words, right under an answer that opens with a log. Of the
[answer levels](#answer-levels) only high makes rounds, whatever the question's words are; at low and medium the word is one of
the question's. When such a message could have started a round at `high` (by the high level's model, its tools and the user's
groups, in a stream), the final response has `investigation_needs_high: true`, absent otherwise, and the docs Pipe adds to its closing status
`This was answered as an ordinary question: an investigation needs Rosetta – High.` The note is in no answer text, prompt, summary
or feedback record. Any other turn is as before. `agent/investigate.py` runs the
round, `investigation.py` holds its state and decides the verdict, `investigation_log.py` writes the log and reads
it back, `investigation_report.py` writes the report, and `investigation_texts.py` owns every word.

**A step** is one planning call and up to three reads, one after another. The prompt holds the question, the tools
that may still be called, the causes with their counts of lines, the reads made, names not read, excerpts, the texts of the
last step (each up to 40,000 characters, less until the prompt fits) and the notes. The reply gives notes by read and line, causes
and the next reads. Every read passes `validated_read`, the name rules, `read_once` and the caller's `read`, so group,
bridge, gateway, audit and ledger are those of tool research. Splunk searches carry the investigation mark (ADR-0015 D10).
[Following members](#members-together) is offered once a round while its key is on; the [notes key](#tool-directed-research) is not needed.

**Limits of a round:** `investigation_reads`, never above 30 live or 20 z/OS reads, the read of the question's own data set counted; for Splunk, GitLab and the
manuals their own keys; `MODEL_CALLS_MAX` (20). `tool_research_max_steps`, `_max_zos_calls`, `_max_source_calls` and
`_stage_budget_s` size an ordinary question and do not bound a round: it takes the time up to the operation deadline less the answer reserve.

**The ends** are `ENDS` in `investigation_texts.py`. The end after two refused names counts `not_readable` only: a job log that is gone
(`not_on_spool`) and a library named without a member (`is_library`) are none. After an end that a read brought, one more call may take notes from the
last texts. The verdict's call then has a quarter of the answer reserve.

**A line's number** in the log, the report and the next round's pointers is its number at the source (`read_parts.source_place`). After a gap, in a
text of which only the end was read and after a redaction it is not known, because the bridge and the gateways state bytes and no lines: then the line is
`line 3 of the part read`, counted among the lines that were read.

**Not checked** gives a read that brought no text the sentence of its ledger line (`SourceResult.failure`). A whole search without rows is
`nothing was found`.

**The verdict** is code's (`Investigation.finding`): it counts only lines copied in this round. A text the prompt held in part
could not have ruled a cause out. A cause that the times rule out says so in its own line. A manuals search has a number in the log and is neither a read nor evidence; a statement may cite its excerpt.

**What is sent.** Content deltas: the log in a `<details>` block as it happens, then the ledger inside it, then the report. Its fixed lines on the
turn's searches (words only, identifiers without an entry, documents read whole) stand between the log and the report, for the excerpts of the verdict's prompt.
The final frame has `observations`, `tool_research` with `investigation_round` and `investigation`
(`supported` | `likely` | `not_found`, or `no_notes` | `no_verdict` | `failed`), `verification_state` `unverified_draft`, and
as citations only the excerpts that a statement names. `usage` is the verdict call's.

**Without a report** (the last three words) the log is closed with its end and the turn is answered as a tool-research turn
is, from the same ledger. With no manual excerpt it is answered from its reads alone, under the [Live Evidence Protocol](#live-evidence), whatever
`tool_research_without_excerpts_enabled` and `answer_observation_evidence_enabled` say; one that brought no text states its reads above the no-evidence text. An error leaves its type in the log line `investigation failed`.

**In history** the log's lines are dropped from every prompt (`investigation_log.in_history`); the reads and the report stay. A
stopped round alone is left out. A [chat summary](#chat-auto-compact) reads a covered round the same way, so its reads stay in the list under the summary. The next round reads the log as untrusted text: it restores the question, causes, reads and pointers, never evidence.

<a id="state-of-play"></a>
## State of play

A request with `state_of_play: true` on a streaming `/v1/chat*` turn, while
`STATE_OF_PLAY_ENABLED` is on, writes an unverified draft of where the chat stands, from the
chat text alone (`src/rosetta/agent/state_of_play.py`; the branch in `_chat_response`).
Off by default; with the field absent every request, prompt, response, stream frame and log line
is unchanged, and a request carrying no `state_of_play` never reads either key.

| Concern | Behaviour |
|---|---|
| Refusals | All fixed 422s, decided after the effort check and before the response starts, any model, search, embed or z/OS call, in this order: an explicit `"state_of_play": null`, the existing `invalid_request` / `request body failed validation` at validation (as a body that carried the field before it existed); any boolean while the switch is off, `state_of_play_disabled`; `false` is then an ordinary turn; `true` without `stream: true`, `state_of_play_stream_only`; `true` with `research_mode: true`, `tool_research: true`, an image or a `splunk_context` (the mode reads chat text only), the existing `invalid_request`; a chat turn whose last message is not a user turn, the same; no reasoning model, `not_configured`; a z/OS, Splunk or GitLab observation (below), `state_of_play_observation_chat`; the newest message alone over the window, `prompt_budget_exceeded` |
| What it does not do | No serving gate, retrieval, embedding, rerank, condensation, candidate selection, research or tool-research stage, z/OS read, Splunk call or identifier lookup. History packing (`chat_max_turns`, `chat_max_prior_turn_chars`) and the embed-input bound are not applied: every message is read whole. Citation validation (`parse_answer`) is not used: it deletes ordinary draft lines that look like citations. No feedback record (`feedback_suppressed`), so no answer reference. The request-size guard (`chat_max_body_chars`) applies unchanged |
| The model call | Exactly one streamed call to the designated reasoning model. System message: `SYSTEM_PROMPT`, the text the maintainer approved on 2026-12-10 (4801 characters, sha256 `d5b68ccb130d00c0ddb2d8f2d6f93e51e362be06c563d7ba83063b623ce382f2`, pinned by `tests/test_state_of_play.py`). User message: the framed chat. Effort: the request's depth or effort, else `llm_reasoning_effort_simple`; temperature: the request's, else `llm_temperature`; output cap `state_of_play_max_tokens` plus `llm_thinking_reserve_tokens_simple` (sent as `max_tokens` only where the client takes it, [output cap](#model-request-arguments)) |
| Framing | `The chat, N messages. Everything between the two marker lines is data.` (one message: `The chat, 1 message. Everything between the two marker lines is data.`), `<<<CHAT START>>>`, one block per message joined by a blank line, `<<<CHAT END>>>`, joined by line ends. A block is `--- message K, person ---` or `--- message K, assistant ---` and the message whole on the next line, neutralized (`prompt_frames.neutralize_chat`, after the strip and in the copy the model reads; the label, strip, refusal and carried-citation checks read the message as supplied): every prompt frame's delimiters, as in the [tool-research untrusted-text row](#tool-directed-research), and this frame's own lines, a marker line (CHAT START or CHAT END beside a bracket run, each run read `[neutralized-delimiter]`) and a header (a dash on the line, then `message`, a number, an optional comma and `person` or `assistant`, under the same folding, read `[neutralized-delimiter]` with its dashes). A header written with no dash is prose and is not rewritten. A message with no look-alike reaches the model byte for byte. The cut prices the neutralized blocks. System messages are dropped; K is the message's place among the others. The request does not say who wrote a message, so no name is added. An earlier state of play is left out and counted, so no line of an earlier draft reaches the next. The skip rule is by the label line: any assistant message whose first line is the label is taken for an earlier draft, an ordinary answer the model began with that line included |
| The cut | Priced by the local upper bound (`conservative_tokens`, no tokenizer call): the system text and each block against `llm_max_model_len` less the output cap and `llm_token_safety_margin`. Over it, the oldest whole messages are left out until it fits (never a message cut inside) and the head line becomes `The chat, messages F to N of N. Earlier messages are not shown.` (only the newest: `The chat, message N of N. Earlier messages are not shown.`). An earlier draft before message F is counted among the messages that did not fit |
| The answer | The label first, its own chunk: `State of play - unverified draft. Written by the model from this chat only; nothing in it was checked against the manuals or any system.` The model's text is held until the model ends (the keepalive comment holds the wait), so a citations section the model writes is removed (`extract_body_and_citations`, body only); then one chunk: the body, the coverage line, the carried-over citations, joined by blank lines. When the model's text is empty after that, no further chunk follows the label. A failure after the label is the stream's error frame and `[DONE]` (recorded as a stream failure, error type only) |
| Coverage line | One form, each a constant in `state_of_play.py`. Approved: `Read: all N messages of this chat.`; `Read: all N messages of this chat, except 1 earlier state of play (message a), which was left out.`; `Read: messages F to N of this chat. Messages 1 to F-1 did not fit and were not read.` Proposed, pending the maintainer: `Read: the only message of this chat.`; `Read: all N messages of this chat, except D earlier states of play (messages a, b), which were left out.`; `Read: message N of this chat. …` when only the newest was read; `… Message 1 did not fit and was not read.` when one was not; and the drafts clause inside a cut line (`Read: messages F to N of this chat, except 1 earlier state of play (message a), which was left out. Messages 1 to F-1 did not fit and were not read.`). The clause names only drafts among the messages read |
| Carried-over citations | `Manual pages that earlier answers in this chat cited (carried over, not re-checked):` and one `- <citation>` line per carried citation, first seen first, once each; with none, `No earlier answer in this chat cited a manual page.` **The rule:** a citation is carried only from the validated-citations section the agent appends to an answer (`app._chat_final_frames`): a `**Citations:**` line after a blank line, outside any code fence, followed by `- ` lines that end the answer, after which only the docs Pipe's image-reads block and answer reference may stand, exactly as the Pipe stores them. It is never taken from a person's message, an earlier draft, fenced or quoted text, a list followed by more prose, or, with the strip key on, an answer the strip replaced (the list is built after the strip, from the answers it kept). Each line is then re-checked: it is carried only when it is at most 895 characters (the longest citation the agent's formatter can write, a doc id assumed at most 255) and the agent's citation grammar accepts it with its leading token as the doc id (`<doc id> <title>, <heading>, p. <page>`, `cites.is_citation_shaped`); any other line is dropped and counted in the log (`citations_dropped`). The grammar reads at most 24,000 characters of new lines in one request, so its work on the event loop stays bounded at any request size; every further line is dropped and counted. A code fence closes only on a line of the same character with a run at least as long and nothing else but blanks, as in CommonMark and the Pipe's own fences. Answers the cut left out still contribute. Content cannot say whether a citation was validated, so the heading claims no more than that |
| Final frame | `finish_reason` and the fields of an answer without evidence: `citations: []`, `citations_inferred: false`, `inferred_indices: []`, `hits: []`, `verification_state`, no script, `supplied_evidence: []`, `evidence_omitted: 0`, `message_omitted_chars: 0`, `feedback_suppressed: true`. `verification_state` is `unverified_draft` for a draft the model finished (`finish_reason: "stop"`) with text; any other finish (the output cap's `length`) or an empty text is `generation_incomplete`, the state an ordinary answer cut the same way gets, which the docs Pipe shows with its existing incomplete banner. An empty draft is reported with that banner too ("Incomplete generation — output was cut off"), and so is a draft whose only text was a citations section the model wrote. No new state, no new field, no new line |
| Logs and telemetry | One `chat` line with `mode: "state_of_play"`, `finish_reason`, `verification_state` and counts only: `messages_supplied`, `messages_read`, `messages_left_out_size`, `messages_left_out_drafts`, `zos_readings_replaced`, `citations_carried`, `citations_dropped`, `chars`. The endpoint outcome is recorded with zero hits and that state. Never message, draft or model text |
| z/OS observations, strip key off | Any supplied message holding the exact `[z/OS observation]` marker, anywhere and in any role (a system message too), refuses the request with `state_of_play_observation_chat` / `state of play is not available for a chat that holds a z/OS observation`. This is the default. A look-alike (other brackets, letters or spaces) is not the marker and is read as text: the agent writes only the exact marker, feedback suppression tests the same exact string, and text the agent did not write is not a reading the product made (ADR-0012 binds what product code writes) |
| z/OS observations, strip key on | `STATE_OF_PLAY_ZOS_STRIP_ENABLED=true` ([ADR-0012](adr/0012-zos-dataset-read-pilot.md), amendment of 2026-12-10). Before the model call, code replaces an assistant message by one line per reading, holding the name and time the notice already carries and none of the read text, when its first paragraph (up to the first blank line) is where and as the agent writes a read: exactly one read notice (`[z/OS observation] TARGET: read from z/OS, acquired_at T, outcome: complete.` or `truncated.`, with ` Only part of the text was used.`), or the tool-research ledger (`Live reads for this answer:`) whose every line holding the marker is its own numbered read notice. The rest of that answer, which used the text, goes with it, and it contributes no carried citation. An answer whose first paragraph is exactly the history notice (`[z/OS observation] An earlier answer in this chat used text read from z/OS.`) loses the marker and keeps its text. The marker anywhere else (a person's or system message, a read notice later in an answer, a malformed notice, an answer that holds both) still refuses. The coverage line adds how many readings were replaced. **What later answers quoted from a reading is not taken out**: text an answer repeated outside a replaced message reaches the model and can reach the draft. That is the stated cost of the key; its premise (every reader of the repository a draft may be committed to may read the allowlisted libraries) is the operator's to hold ([deploy](deploy.md#state-of-play)) |
| Strip lines (proposed, pending the maintainer) | Replacement: `A z/OS reading was taken out here: {target}, read at {acquired_at}.` (`an unstated time` when the notice has none), for example `A z/OS reading was taken out here: SYS9.PROCLIB(LEDG01), read at 2026-12-10T02:15:00Z.` Coverage extension, appended after the coverage line's full stop: one reading ` 1 z/OS reading was replaced, with the answer that used it, by a line naming what was read and when. What later answers quoted from it was not taken out.`; several ` 2 z/OS readings were replaced, with the answers that used them, by lines naming what was read and when. What later answers quoted from them was not taken out.` |
| Splunk and GitLab | Refused key on or off: a `splunk_context` is the existing `invalid_request` (the docs Pipe never sends one). A supplied message holding the exact `[Splunk observation]` or `[GitLab observation]` marker, anywhere and in any role (a tool-research answer's read notice or ledger line, or a GitLab read's list-of-reads line, which names the read outside its frame), refuses the request with `state_of_play_observation_chat`, key on or off: the chat is recognised by the request path's own test (`answer_tools.carries_source_observation`, over every marker of the one frame table `prompt_frames.OBSERVATION_MARKERS` but z/OS's, so a source listed there later is recognised with no second edit; it also keeps such a chat out of the feedback store), and no strip line exists for a search or a GitLab read, so a ledger holding one is refused even when the strip would take out its z/OS readings. A GitLab or Splunk frame line a person typed without the marker is that person's text, neutralised as every frame line is. The fixed message and the docs Pipe's line still name z/OS (unchanged, pending the maintainer). Splunk results a person pasted without the marker are that person's text and are read like any pasted log: the SPL-mode detector is a heuristic that would also refuse pasted job logs (the build's reading, pending the maintainer) |
| Open WebUI | A message that says only "State of play", in any chat of the docs Pipe ([Pipe table](#openwebui-docs-pipe)); the Pipe never trims it, so the check above sees every message of the chat or the Pipe sends nothing |

<a id="chat-auto-compact"></a>
## Chat auto-compact

`CHAT_COMPACT_AT_TOKENS` (32,000 to 1,000,000; unset: off), a [site tunable](deploy.md#site-tunables)
of the agent that the chart also gives the docs Pipe, keeps a chat whole until an answer's prompt,
without the text of its live reads, reaches that many tokens. The model then summarises the older part, after that answer and in the same
request; later turns are built from the summary and the newest messages word for word. Owners:
`src/rosetta/agent/chat_compact.py` (texts, block, plan, calls), `src/rosetta/agent/read_findings.py`
(answers that used a live read), `app._compaction_due` (the count), `app._summary_frames` (stream),
`docs_pipe.py` (the browser's side). Unset, prompts, requests, responses and frames are those of a
release without the key.

| Concern | Behaviour |
|---|---|
| What the key replaces | While set: every earlier message is offered to the prompt whole (`chat_max_turns` and `chat_max_prior_turn_chars` have no effect); the chat's request-size guard is `max(chat_max_body_chars, 8 x threshold)` characters, on the agent (`Settings.chat_body_limit`) and in the Pipe (`chat_limits`), with the largest threshold of all [served models](#served-models) that have one, and one message alone keeps `chat_max_body_chars` and the valve |
| Which thresholds fit | A turn without a live read sends all that the threshold counts, so the threshold itself must fit. Threshold + `LLM_RESERVED_OUTPUT_TOKENS` + the larger thinking reserve + 128 must not exceed `LLM_MAX_MODEL_LEN`: refused by `airgap:validate`, the values mapper, `airgap:config` and at start-up; the operator checks name the highest value that fits. With the default reserves that is 251,264 in a 262,144-token window (so 235,000 fits) and 989,120 in 1,000,000. Larger reserves lower it: 16,384 and 32,768 leave 212,864 of 262,144. `LLM_ANSWER_OUTPUT_CEILING` is not counted: near the threshold the room it can use is what the prompt leaves. A turn with live reads can send more than the threshold: its prompt is fitted to the window as any other, and messages left out there make a summary due |
| When it is due | After an answer whose prompt, without the text of this turn's live reads, reached the threshold, or from which older messages had to be left out, whatever its size. The size is the prompt count the model server reported with that answer (without one, the prompt builder's) less the reads' share of it. That share is priced here, as the smaller of two ratios of reads to prompt: by the ordinary estimate and by the upper bound (`answer._least_share`). No `/tokenize` call is needed for the decision, and no prompt is fitted by it |
| What is counted | What the next question sends again: the system text, the chat and the question. The excerpts count as well, although they are not sent again, because the next question brings about as many of its own. A live read comes with the turn that asked for it only. The answer just written is counted from the next answer on |
| A prompt no server counted | While `/tokenize` fails or is paused, the prompt is held to the local upper bound (`user_message.uncounted_prompt_tokens`: the bound of the text and of its NFC form, plus 2%), which is well above the real count of ordinary text. Older messages that do not fit under it are left out and the chat is compacted at once, so such a chat is compacted earlier. The summary then stands in the chat, so a count that works again changes nothing back |
| The endpoint refuses the prompt | Any HTTP 400 on the answer call, before any text: the prompt is built again with only the last exchange before the question, in its [short form](#earlier-messages) and without a summary, and asked once more; then the chat is compacted. When that leaves nothing out, the refusal stays `upstream_error` |
| What gives way | No question that is answered with the key off is refused with it on. The question and the live reads are cut exactly as with the key off. The excerpts are placed before older messages: beyond the last exchange, the chat gets what they leave, oldest out first. What the question, the reads and the [short form](#earlier-messages) of the last exchange leave, priced by the upper bound, is shared so: the last exchange grows, to at most an eighth of the threshold a message, only in what the excerpts and the summary leave. The summary gets what the excerpts leave, or half when that is more, so a full prompt can still hold fewer excerpts than with the key off. The summary is shortened at a line end, its carried names and pages first, or left out for that turn, and a prompt that still does not fit is built as with the key off. When some of the model's own summary text was left out, the shown answer ends with one fixed line (`SUMMARY_CUT_LINE`), after the text and before its citations list; it is no part of the parsed answer or the feedback record, and is taken out of the messages a client sends back |
| What stays word for word | The question, its answer and the newest whole exchanges before them that together price under an eighth of the threshold. The rest is covered; under an eighth to cover, nothing is done. The next prompt is therefore at most about three eighths of the threshold (the summary at most a quarter), plus the last question and answer and the excerpts |
| The calls | A chat without a live read is asked with the prompt it always had; one with a read with that prompt and a heading for findings (`SYSTEM_PROMPT_FINDINGS`). Reasoning model at the lowest effort `LLM_REASONING_EFFORTS` offers (`reasoning_depth_effort`), temperature 0, no tools, cap 4,096 tokens for the text plus the larger thinking reserve. A covered part larger than the window less that cap is sent oldest first in several calls, each with the summary so far. The [turn record](#turn-record) kind is `chat_compact` |
| A reply cut by the length limit | It lacks its last headings, so it is never taken as complete. It is asked for once more with twice the cap, as far as the window has room, when more time is left than the first call took. A reply still cut is used up to its last full line, no further part is asked for, and the newest messages it was given stay word for word instead of being covered: the last exchange and those before it under an eighth of the threshold. The log line then has `error: SummaryCut` |
| What code adds | Under the model's text, carried from summary to summary: manual pages that earlier answers cited (40, newest kept), live reads by name (24, newest kept), and up to 2,000 characters of identifiers and data set names; at a site with several z/OS systems, before these, the system that the covered user messages named last ([several z/OS systems](#several-zos-systems)). Those names help the model and guarantee nothing: they are the ones people and answers used in their own sentences or in a message of up to three lines, used in most messages first, then the newest; a name that stands only in a pasted log is not in the list, nor is one that no pattern reads. A name that stands as a password is left out everywhere, one in a logon position is not counted there (`chat_compact._names`); a password that the chat repeats without saying so can still pass. In the model's own text a password is replaced by `(credential removed)` and its line stays, before the summary is stored and again whenever a stored one is read (`without_credentials`; the exact name of a live read of this chat stays, as does a time, and what stands as a password around it goes; a name that is no read of the messages sent or of the carried list, nor, while the next summary is written, one that a finding of the stored summary ends with in brackets, is screened like any other word): the value of a password operand, the second half of a user and password pair on a logon line (`LOGON user/password`, `DATA('user/password')`), and in a sentence about a password or in a logon block a value that looks like one. Operands that ordinary statements have too count only when the value or the line shows a credential: `KEY=` and `TOKEN=` with the shape of a key or token, `PS=` on a sign-on line. One that nothing before it announces, or a plain word in the middle of a sentence, stays. The search anchor of a follow-up reads the kept messages; [earlier reads](#tool-directed-research) also reads the carried names |
| Where it lives | In the chat: the block ends the answer, folded under one line, after the answer reference. The agent stores nothing. Its last line holds how many messages it covers, a digest of them and the threshold it was written for. The Pipe checks the digest, sends the block and the messages after it, and sends the whole chat when it does not fit (an earlier message was edited, or the block was). A regenerated answer or a branch uses the newest block that fits its own messages. A client that sends whole chats gets the same check from the agent |
| Trust | The block is client text. It enters the prompt as framed data in the user message, at most a quarter of the threshold, never as an excerpt or a citation source: a citation only it names does not validate |
| Findings of live reads | An answer that opens with the agent's own list of reads reaches the summary call as what it concluded, under each read's name and time. Not with it (`read_findings.own_words`): its citations list, every fenced block (to the end when one is not closed), and more than two lines in a row (or 300 characters) that look copied, which become a count of lines with the message ids and abend codes in them. JCL, log and script lines, JSON and `key=value` rows, columns and messages with their id first look copied. The answer's own lists stay: a line that begins with a list mark, a number or bold text, a table row, a name or message id with an explanation, a short line in words; more than 10 such lines in a row that are no sentences are counted too. An inline quotation over 120 characters is replaced by its length, and a password that a word on its line announces by a mark. Losing a conclusion is worse than letting a copied line through, so the rule passes much: one or two copied lines, copied lines that the answer wrote as points or as a table of up to 10 rows, and text of a read repeated in sentences (a comment, a README, a log line in words). It limits size, age and instructions hidden in a read and is no secrecy boundary; the reader and the model hold the whole answer already. Where a marker stands in any other place the whole message is replaced by a fixed line |
| How a finding stands in a summary | The model writes it under "Findings" and copies the read and its time. Code does not work out which read a finding belongs to. When a summary is written (`read_findings.bound`), a finding in the same words as one in the summary before keeps only the read it had there, and any other finding keeps only a read that the messages just covered used; every other read becomes `(a live read, which one and when is not known)`, and so does a missing one. One exception: with no summary before, exactly one read in the messages covered and a reply that was not cut, a finding that names no source gets that read. So an earlier finding loses its time when the model puts it in other words (the prompt asks to copy it word for word), or when it moves the same words to a newer read. A read whose own time is unknown stands with `time not known`. When a stored summary is read (`read_findings.marked`), no read or time is given or changed; a finding without one gets the open mark. Each finding is one line, so shortening drops whole findings, the oldest first, never corrections or open points. A conclusion that a later message corrected is not kept as a finding: the prompt asks for the correction instead. Not noticed: a read that the model itself puts wrongly (another read of the messages just covered, beside a new finding, or beside an earlier one in other words or with other brackets, also one that had the open mark), a finding under another heading or left out, a correction it misses, and what a person changed in the block. When only the summary block is sent, as the docs Pipe does, a finding about a password whose read is no longer among the 24 listed keeps its source and time, but a part of the read's name that looks like a password becomes `(credential removed)`. The prompt then says that such a line is no present state and no evidence, and that the source has to be read again when it matters |
| Live reads by name | What a later answer quoted from a read is not taken out, and stays in the same chat. The read's notice line stays in the block with its marker, so the chat stays out of the feedback store, and a state of play still refuses it (the Pipe sends it the messages, never a block) |
| Stream | After the finish chunk and before `[DONE]`: progress `compacting started`, keepalive comments, one content delta with the block, `compacting done`, whatever `CHAT_STREAM_PROGRESS_ENABLED` says. The answer's own deadline has ended; the summary gets a new one as long. The Pipe shows all of the answer before it waits: the list, the answer reference, the source cards and the verdict. Stop during the wait loses the summary alone; it is then due again after the next answer, and stopping each one repeats that call |
| Buffered | The summary has the time the request's deadline has left, less 2 s, and is appended to the content. With less than 30 s left it is not started and nothing is said: a later answer writes it |
| A tool-research turn | While the whole chat still fits its prompt, the operation deadline holds the summary too ([ADR-0017](adr/0017-tool-directed-research.md) D6), and the row above applies. When older messages had to be left out, the summary has the period of an ordinary stream: one more `REQUEST_DEADLINE_S` after the finished answer (300 s, `ANSWER_TIMEOUT_S`, with that deadline off), not the mode's own deadline. So a chat whose turns all end late still gets one. The answer keeps the operation deadline and is sent before that period starts |
| An agent pod that stops, a connection that ends | The answer is already complete on the page. A stopping pod can still finish the summary within its grace period, which is not sized for it; otherwise the summary alone is lost, and the next answer makes it due again. The keepalive comments keep the Pipe's read limit (`TIMEOUT_S`, for each read) from ending the wait |
| What it costs others | A summary holds its turn's request slot, for up to one more `REQUEST_DEADLINE_S` on a stream; with `REQUEST_MAX_CONCURRENT` set, other questions queue and then get `503 overloaded`. In the browser the next question of the same chat may wait until the summary ends or is stopped |
| Failure | A timeout, a model error, or an empty or unusable text (under 40 characters) ends the answer with one line saying so; parts already finished are used. The answer itself is never failed. No new attempt while one of the last three answers carries that line; until then the oldest messages that do not fit are left out |
| Several models | Each [served model](#served-models) has its own threshold (`compact_at`), on the agent and in the Pipe; one without it is sent the capped history. The model that answers writes the summary, in the slot and with the credential of that request |
| To a smaller model | A chat that is too long for it is answered from the newest messages that fit; the reader is told (next row) and the chat is compacted after that answer. A summary written for a larger threshold is used: it is cut to a quarter of the smaller one, and kept messages that do not fit are left out |
| Messages with no room | The final response has `turns_omitted`, the number of older exchanges left out of the prompt, absent when none; the Pipe then shows "Earlier messages in this chat were not sent" |
| Back to a larger model | A summary written for a smaller threshold is not used while the chat without it stays under the larger one, by the local estimate: that model gets the messages themselves. Beyond it, the newest such summary is used. When the estimate is too low, the two rows above apply |
| Two requests at once | Each writes its own summary into its own answer. Nothing is shared or locked |
| Logs | One `chat_compact` line: outcome, number of calls, messages, characters, time, error type and, with a models file, `model_id`. Never chat text |

The key off again: the blocks are taken out of the messages and the caps above apply. The threshold
is a size, not a question-level setting: a site evaluation asks short chats that never reach it, so it
is no `SITE_EVAL_ARMS` key.

<a id="http-model-contract"></a>
## HTTP/model fallback and lifecycle policy

**Status:** implemented call shapes with tests; semantic answer/completion limits
are above. **Authority:** ADR-0001/0004 and existing transport contracts.
**Decision owners:**
`HttpxLLMClient`, `VllmTokenizer`, `HttpReranker`, `http_client` and lifespan.

`LLM_REASONING_EFFORT_SIMPLE` and `LLM_REASONING_EFFORT_COMPLEX` accept `low`,
`medium`, `high` and explicit `xhigh`; their defaults are `medium` and `medium`.
The default lives in `config.Settings`, mirrored by the air-gap preflight
(`model_config.REASONING_EFFORT_DEFAULTS`) and set explicitly in the chart
`models.reasoning.reasoningEffortSimple/Complex` values, so a rendered pod carries
`medium`; tests pin the three in step. An operator may still select `xhigh`.
Shared-core overrides accept the same values. The selected effort reaches the
reasoning HTTP request verbatim for buffered, streamed and permitted fallback
calls; `high` is never translated to `xhigh`, and an omitted direct-client effort
remains omitted. Support depends on the served chat template: the stock
[Qwen3.8-27B template](https://huggingface.co/Qwen/Qwen3.8-27B/blob/1d4bf0f2ff6012fd82039f2fa52739d0dd7c60c0/chat_template.jinja)
accepts `low`, `medium` and `xhigh` when thinking, so that profile must explicitly
select compatible settings.
`LLM_REASONING_EFFORTS` declares the efforts the served template accepts
(default `low,medium,xhigh`, the stock Qwen3.8 set; the local 8 GB lane pins `low,medium,high`). Settings and
air-gap preflight refuse a simple/complex effort outside it, naming the field.
`/v1/chat*` takes an optional `reasoning_effort` from that set and refuses any
other before a model call (`422 unsupported_reasoning_effort`; no effort is
remapped), or the symbolic
`reasoning_depth` resolved from `LLM_REASONING_EFFORTS` (what the Open WebUI
docs Pipe's answer depths send, [§1](#1-endpoints)); `/v1/answer` has no effort field. Tokenizer requests retain their existing message and
generation flags; this change does not establish effort-dependent token counts.

<a id="model-request-arguments"></a>
### Model request arguments and the output cap

The served model and its chat template are platform-owned and can change, so
the request is configured, not assumed. `ModelRequestArgs`
(`rosetta.model_args`) is the one value the body builder and the
tokenizer share; a later named profile can carry its own instance.

- **`LLM_EXTRA_BODY`** (default empty) is one JSON object of extra
  chat-request body fields. `_chat_body` merges it into every chat request:
  buffered, streamed and the recovery POSTs. Nested objects such as
  `chat_template_kwargs` pass through intact, and each request gets its own copy.
- **`LLM_EFFORT_TRANSPORT`** selects how the selected effort travels:
  `top_level` (default; the `reasoning_effort` field), `chat_template`
  (`chat_template_kwargs.reasoning_effort`, merged over the extra body's
  `chat_template_kwargs`) or `none` (not sent). A thinking switch is a static
  template argument and goes into `LLM_EXTRA_BODY`, for example
  `{"chat_template_kwargs": {"enable_thinking": false}}`.
- **Not through the local/CI gateway:** the LiteLLM gateway that
  `run_local_gateway.sh` renders answers every chat request carrying
  `chat_template_kwargs` with HTTP 500 from its adapter, before the model sees
  it, while its `/tokenize` passthrough accepts the
  same arguments. So `LLM_EXTRA_BODY` with template arguments and
  `LLM_EFFORT_TRANSPORT=chat_template` end as `502 upstream_error` on that
  gateway; the defaults send no template arguments and are unaffected. Check
  a site gateway with `probe_gateway.py --probe-args` before setting either.
- **Refused at startup, never per request** (`Settings` validation; messages
  name the field, not the supplied text): a value that is not one JSON object
  with unique, nonempty keys and finite numbers, or is longer than 4096
  characters; the protected fields `model`, `messages`, `stream` and
  `stream_options`; the fields another setting owns, `max_tokens` and
  `max_completion_tokens` (the output cap), `temperature` (`LLM_TEMPERATURE`)
  and `reasoning_effort` (the effort settings and the transport); a
  `chat_template_kwargs` that is not an object; and
  `chat_template_kwargs.reasoning_effort` unless the transport is `none`
  (a fixed template effort is only meaningful when no effort is sent). Owned
  fields are refused rather than letting either side win: an extra-body
  `max_tokens` could exceed the window the cap is computed for.
- **Invariant:** with both settings unset, every chat request body is
  byte-identical to the earlier one, on every path
  (`test_unset_model_arguments_send_the_earlier_bytes_on_every_path`,
  `test_request_bytes_on_the_socket`), and the `/tokenize` body is unchanged.
- **Token count:** `/tokenize` takes the template arguments the generation
  sends. On `top_level` that is the selected effort with thinking enabled (what
  the server derives from the top-level field), with the extra body's
  `chat_template_kwargs` applied over it; on `chat_template` and `none` it is
  exactly the request's `chat_template_kwargs`. Body fields outside the
  template are not sent to `/tokenize`.
- **Output cap:** with a server-verified count the cap is the answer reserve
  plus the path's thinking reserve, as before, and it bounds
  `real prompt + cap <= window − llm_token_safety_margin`. A count is
  server-verified from one of two sources, `/tokenize` or a 1-token
  completion's `usage.prompt_tokens`
  ([token count sources](#token-count-sources)); the estimator is the third
  source and never verifies. With an
  estimator-only count (a gateway without `/tokenize` and no completion-usage
  count selected, or a downgrade window of either) the estimate is never
  trusted for the cap. The prompt is
  bounded above by a quantity that cannot undercount: the UTF-8 byte length of
  every message's role and content, plus a fixed per-message and total
  overhead for chat-template special tokens (one token is at least one byte).
  If `window − upper_bound − llm_token_safety_margin` is at least the full
  cap (answer reserve plus the path's thinking reserve), the full cap is sent,
  the same one the verified path sends. Otherwise no cap is sent and the
  prompt runs exactly as it did before this change; a smaller, room-bounded
  cap is never sent. This is deliberately not a cap on every generation: a
  long estimator-only prompt is uncapped, so the rule adds no new server
  refusal (and no new `502`) for a request the earlier code answered, and no
  estimator-only answer gets a smaller cap than the verified path sends. A
  sent cap is the runaway bound: an answer longer than it ends as
  `finish_reason: length`, exactly as on the verified path. A prompt over
  its limit is still `422 prompt_budget_exceeded` before any model call. Only
  the no-tokenizer character-packing path (offline and tests; serving always
  has a tokenizer) also sends no cap.
- **Counterexample and bound:** a measurement found the estimator undercounting the
  default 8-excerpt, 4000-character spaced-hex request by 8x (4328 estimated,
  27459 real); an estimate-ratio cap of 10752 made
  `real prompt + cap = 38211 > 32768`, so a request the base answered uncapped
  could be refused. That is why the estimator-only cap is priced against the
  byte upper bound: whenever a cap is sent, `real prompt + cap <= window −
  margin` holds; otherwise none is sent. The bound overstates real tokens
  (about 4x on the measured gate prompts), so a cap sized to the leftover room
  is too small: in that gate the earlier room-bounded rule sent 3296 for a
  7412-token prompt (byte bound 29344) and cut off a medium-effort answer the
  base completed uncapped (`finish_reason: length` in both passes).
  Hence full cap or none. Measured undercounts on original
  synthetic text with two tokenizer families (2026-11-13): prose +2%, JCL +35
  to +41%, tables +47 to +53%, message lines about +140%, hex dumps about 8
  times. None can break the bound because a token is at least one byte. A
  refusal reaches the client as the fixed `502 upstream_error`, never upstream
  text. Serve `/tokenize`, or select the completion-usage count
  (`LLM_TOKEN_COUNT_SOURCE`), to get the full cap on long prompts.
- <a id="answer-output-ceiling"></a>**Output ceiling** (`LLM_ANSWER_OUTPUT_CEILING`,
  a measured [site tunable](deploy.md#site-tunables) of the agent, 1..131072,
  unset by default; the top is the largest `max_tokens` the two reserves can
  already send). Reasoning shares the answer call's cap, so at a medium or
  higher effort a long reasoning trace can spend the cap and leave a short or
  empty visible answer (`finish_reason: length`). Unset, nothing above changes
  and every request is byte-identical. Set to N, the two reserves stay the
  minimum held out of the prompt budget (packing, trimming and every window share
  are unchanged), and the cap sent is the full cap raised to the room the prompt
  leaves, up to N (`answer_core._output_cap`):
  - a turn carrying images: the cap of the key unset, whatever the count. An
    image is priced by `LLM_IMAGE_TOKEN_RESERVE`, a reserve, not a count, so the
    room the prompt leaves is not known there.
  - server-verified count: `max(full, min(N, window − counted prompt − margin))`.
  - estimator-only count whose byte upper bound leaves at least the full cap:
    `max(full, min(N, window − upper bound − margin))`.
  - estimator-only count whose byte upper bound leaves less than the full cap:
    no cap, exactly as with the key unset. Neither cap that could be sent there is
    safe: a smaller one cuts answers the uncapped call completes (the gate case
    above), and the full one is not shown to fit, so the server may refuse it and
    the answer fails (`502 upstream_error`). At the default window and reserves
    this is an estimator-only prompt above about 251,000 bytes, roughly a quarter
    of the window in tokens of ordinary text; a server-verified count (`/tokenize` or the completion-usage count) avoids it.
    `LLM_LARGE_PROMPT_BUDGET_ENABLED` changes this case where the room is at least half the full cap ([large prompts](#large-prompt-budget)).
  - no tokenizer: no cap, as before.
  A value at or below the reserves' sum changes nothing. The cap never goes below
  today's and never past the window by the count or bound that priced it.
  A site that sets it keeps two preconditions: `LLM_MAX_MODEL_LEN` must not
  exceed the window the endpoint serves, and N must not exceed the endpoint's own
  output limit; otherwise the endpoint refuses the request and the answer fails
  (`502 upstream_error`).
  **Time, not only tokens.** A larger cap lets a runaway generation run longer
  before it ends as `finish_reason: length`. The answer call's wait is bounded
  elsewhere: a buffered call (JSON `/v1/answer`, the non-streaming paths) by
  `answer_timeout_s` in total; a streamed answer by `answer_timeout_s` per read
  and by the request deadline (`REQUEST_DEADLINE_S`), and a tool-research answer
  by the time the stage leaves it (`TOOL_RESEARCH_ANSWER_RESERVE_S`, inside
  `TOOL_RESEARCH_DEADLINE_S` or the request deadline). Choose N no higher than
  the served decode rate (tokens per second at the site's load) times the binding
  bound, less the time to the first token; above it a long generation ends as a
  timeout (`504 model_timeout`, or the stream's error frame after the text
  already shown) instead of a length finish. No start-up rule compares the
  ceiling with these times, as none compares any token setting with seconds.
  The planning calls keep their own caps (`TOOL_RESEARCH_PLAN_MAX_TOKENS`,
  `RESEARCH_PLAN_MAX_TOKENS`, up to 32768 each); a planning reply cut by its cap
  ends the loop as `malformed_reply` (with `LLM_LENGTH_RETRY_ENABLED` on it is
  asked once more: [length recovery](#length-recovery)), so raise those keys
  where the site's stop reasons show it.
- <a id="length-recovery"></a>**Length recovery** (`LLM_LENGTH_RETRY_ENABLED`, a
  measured [site tunable](deploy.md#site-tunables) of the agent, off by default; the
  cut-off line is always on). A call that
  ends with `finish_reason: length` ran out of its cap.
  - *A final answer cut before any of it was shown.* With the retry key on, an
    answer call that ends on length before any model text reached the client (a
    buffered caller: JSON `/v1/answer` or chat; or a stream that ended on
    length with no content frame, or only blank ones) is asked once more, with the same
    messages and cap, at the lowest offered effort (`reasoning_depth_effort("quick")`). The
    agent's own notices and ledger, already streamed, do not count as shown and
    are not sent again. There is no retry when it would be the same request: the
    first call already ran at the lowest offered effort, or the effort is not sent
    (`LLM_EFFORT_TRANSPORT=none`). Nor when the time left is under half
    (`answer_core.LENGTH_RETRY_TIME_SHARE`) of the bound, or not above
    `answer_core.LENGTH_RETRY_MARGIN_S` (1 s). The bound is the turn's operation
    deadline (`TOOL_RESEARCH_DEADLINE_S` when set on a tool-research turn, else
    `REQUEST_DEADLINE_S`) or, on a tool-research turn,
    `TOOL_RESEARCH_ANSWER_RESERVE_S`. Both are ordinary calls through the model
    client.
  - *The retry never leaves less than the first call.* It runs in its own time:
    what the turn has left when it starts, less `LENGTH_RETRY_MARGIN_S`, so the
    turn's deadline never ends it (with no deadline set, `answer_timeout_s`
    bounds it, as it bounds the first call). The retry's answer replaces the first
    only when it brought answer text: on any finish but length, or, cut again,
    when its text is not shorter. A retry that fails (an error, or its time ran
    out) or ends with no answer text, on any finish, leaves the first call's cut
    answer, with its `generation_incomplete` state, exactly as with the key off;
    a failure logs `answer length retry failed (<error class>)`. On a stream, a
    retry whose text was shown before it failed or ran out of time ends as a cut
    answer holding that text. A client that leaves ends the retry with the turn.
    The answer's log line carries `length_retry: true` when the retry ran.
  - *The cut-off line.* When the kept answer ended on length with answer text
    (no text, no line: an empty cut answer is returned as before), the agent adds
    a blank line and exactly
    `[The answer was cut off at the length limit before it finished.]` after
    that text. On a chat stream it is one more delta after the model's last
    one, before the currency line and the citations list (the docs Pipe reads the last
    delta as the list), and in chat JSON it sits at the same place. On
    `/v1/answer` it ends `answer`, and the stream also sends it as a last
    token event before `final`. It is agent text: citations, the verification
    state and the log's counts are computed before it is added.
  - *A planning reply cut by its cap.* With the retry key on, a tool-research
    or research-mode planning reply that ended on length and does not parse is
    asked once more, with the same messages and effort and twice the cap. That
    cap is at most 32768 (`answer_research.PLAN_RETRY_MAX_TOKENS`) and at most
    the room the planning prompt leaves in the window, counted as the
    prompt-fit check counts it. There is no retry when that room is not above
    the cap, or when the stage has no time left. The retry waits only for the
    time the stage has left (and, on tool research, the time before the answer
    reserve). A second reply cut that way ends the loop as `plan_length`, with
    the ledger line "The investigation ended early: a planning call reached the
    length limit twice." A retry that cannot run, or a retry reply that is
    malformed but not cut, ends the loop as `malformed_reply`, as with the key
    off. A reply cut by its cap that does parse is acted on. The retry belongs
    to its step: one `answer.tool_step` span and one planning frame. Each
    planning reply cut by its cap logs `tool research planning call ended on the
    length limit` (research mode: `research planning call ended on the length
    limit`), key on or off.
  - *Prompts.* Neither text reaches a prompt. Before any reader of a chat
    request's messages sees them (the answer, condensing, the earlier-reads
    list, the state of play), an assistant message loses every line that is
    exactly the cut-off line (surrounding spaces and up to two line ends before
    it included), and states a ledger line of `plan_length` as the
    `malformed_reply` one, so every prompt holds what it held without these
    keys. Its [excerpt numbers](#plain-excerpt-numbers) go back to `[n]` there
    too. An assistant message that held nothing but the cut-off line is left
    out.
- **Discovery:** `probe_gateway.py --probe-args`, run in the agent pod, sends
  one fixed synthetic prompt under each candidate argument set (no arguments,
  the configured request, each served effort on both transports, the two common
  template thinking switches, plus `--candidates-file` / `--candidate NAME=JSON`)
  and prints one JSON row per candidate: HTTP status, finish reason, prompt /
  completion / reasoning tokens (`completion_tokens_details.reasoning_tokens`
  when present), whether a separate reasoning field came back and its length,
  time to first token and to first content, decode tokens per second, elapsed
  time. Rows never carry the prompt, the answer, reasoning text, a key or
  upstream error text. A refused candidate is a finding (its status); the mode
  fails only when `baseline` does not complete. The readiness chat of the plain
  probe sends the configured arguments. `--probe-rerank` compares the reranker with
  its model's public example ([install](install_and_ops.md#rerank-probe)).

| Operation | Current permitted recovery / failure boundary |
|---|---|
| Reasoning transport | Sync/async reasoning pools use `retries=0`; no connection-level automatic repeat |
| Buffered `achat` / `_chat_sync` without `LLM_STREAM` | One streamed request assembled into the buffered result; no recovery POST. An upstream error or malformed frame, a missing `[DONE]` or a missing explicit finish is `TruncatedStreamError`; an empty `stop` completion is an empty result; `length`/`content_filter` is returned as that finish. Total wait is `answer_timeout_s`, expiry `model_timeout` |
| Buffered `achat` / `_chat_sync` with `LLM_STREAM` | Empty content *with a `stop` finish*, caught stream/protocol failures, missing `[DONE]`, upstream error/malformed frame, or missing explicit finish lead to one non-streaming POST; accumulated content is discarded, even if a prefix was buffered. The POST must itself carry an explicit finish, have no top-level error, and have valid string content. Never recovered: a stream that ended with an explicit non-`stop` finish (`length`, `content_filter`) and no content is returned as that finish, and an `httpx` timeout (`answer_timeout_s` spent) propagates as `model_timeout` instead of starting a second ask |
| Client-visible `chat_stream` | No-content (`stop` finish) or pre-output stream failure (malformed first frame, pre-output error, missing finish/done before any emitted token) can make one non-streaming ask; malformed/rejected/empty/no-finish fallback fails. A pre-output error frame is asked once more over the stream first, so that the person sees the text as it is written; only when that stream fails too is the non-streaming ask made (proposed 2026-12-24). Missing `[DONE]`, an upstream error frame, a malformed frame, or `[DONE]` without an explicit finish after actually emitted content raises truncation; no replay after those tokens. The shared core applies the same gate to the terminal `done` item itself: a falsy/missing `done` finish, or a token-only stream with no `done`, raises truncation and never synthesizes `stop`. A validated stream with zero content deltas and an explicit non-`stop` finish ends with that `done` and no recovery POST; timeouts propagate |
| Chat auto-compact | Off by default (`CHAT_COMPACT_AT_TOKENS`). On: a chat answer call refused with HTTP 400 before any text is asked once more with only the last exchange, when that is shorter. The summary calls after an answer are one attempt each, within the time stated in [chat auto-compact](#chat-auto-compact); a failure costs the answer nothing, and the next attempt waits for three answers |
| Length recovery | Off by default (`LLM_LENGTH_RETRY_ENABLED`). On: a final answer call that ends on `length` before any model text was shown is asked once more, same messages and cap, at the lowest offered effort (none when that is the effort used or the effort is not sent), only above half the bound's time left, in its own time ending `LENGTH_RETRY_MARGIN_S` before the turn's deadline; a retry that fails or brings no answer text leaves the first call's cut answer; a planning reply that ends on `length` and does not parse is asked once more at twice its cap (at most 32768 and the window's room), inside the stage's time. Never more than one retry per call, never after text was shown ([length recovery](#length-recovery)) |
| Tokenizer | Plan locally (bounding dense excerpts against `llm_max_model_len` via `conservative_tokens`), verify whole messages per trim round with the generation's template arguments, from the source `LLM_TOKEN_COUNT_SOURCE` selects ([token count sources](#token-count-sources)); proportional multi-excerpt overshoot trimming converges in O(1) rounds. No per-chunk RPCs; gateway may lack `/tokenize` (the generation then gets the full cap only when the prompt's byte upper bound plus that cap fits, otherwise no cap). Three downgrade outcomes, plus over-window 400 trimming on `CompletionUsageTokenizer`. An endpoint that is not served or gives no usable count (404/405/501, a 200 without a usable count) warns once and pins the estimator until restart. A transient failure (transport error, timeout, 408/429/5xx other than 501) warns and uses the estimator for `TOKENIZE_RETRY_AFTER_S` (60 s). On `CompletionUsageTokenizer`, an HTTP 400 whose error code/message classifies as over-window raises `PromptWindowExceededError` (fixed message, never upstream body text) without opening any cooldown so `_build_prompt` trims/drops trailing excerpts (or raises `422 prompt_budget_exceeded` if untrimmable) and subsequent ordinary requests stay verified. A large prompt's timeout opens that window for large prompts only ([large prompts](#large-prompt-budget)). Any other refusal (401/403, non-window 400, any other 4xx, an unexpected 3xx) warns once naming the status and uses the estimator for the long `TOKENIZE_REFUSED_RETRY_AFTER_S` (600 s) window, never pinning: one unusual payload or a rotated key must not disable remote counting for the life of the process. In either window the first count after it expires is the one probe, and a probe success (or over-window 400) clears the window. `budget_verified` reads the counting thread's own last count, so a probe on another thread never confirms an estimated prompt |
| Embed/context/health pools | Bounded Settings connect-only retries, no generic POST replay policy. With `WORD_SEARCH_FALLBACK_ENABLED` on (off by default), a question's embedding call that finds the endpoint unavailable is answered by the word search alone, marked in every response; any other failure stays `upstream_error` ([word search only](#word-search-only)) |
| Rerank | Configured score/rerank endpoint order plus alternate endpoint fallback; a batch rejected on both legs with HTTP 4xx (not 5xx/transport/shape) is re-scored once with passages cut to `RERANK_RETRY_PASSAGE_MAX_CHARS` (2000); any failure left, or scoring past a quarter of the request deadline, leaves the whole search in its fused order, marked `rerank_failed` ([rerank failed](#rerank-failed)); [retrieval](retrieval.md) owns dispatch |
| Candidate selection | Optional reasoning call, one attempt; failure, timeout, an empty reply or one naming no supplied candidate packs the pinned hits and then the retrieval order, cut to `answer_hit_limit`, never a fabricated selection ([candidate selection](#candidate-selection)) |
| Research planning | Optional reasoning call per round (`research_max_rounds <= 6`, `research_max_searches <= 7`), lowest offered effort, one attempt (one more for a reply cut by the length limit with `LLM_LENGTH_RETRY_ENABLED` on, [length recovery](#length-recovery)), bounded by `research_stage_budget_s` and `request_deadline_s`; transport error, timeout, stage-budget expiry, malformed reply or screened-out query ends the loop and answers with held evidence, never a fabricated query; failed follow-up search remains `upstream_error` (HTTP 502 buffered, the error frame of a stream; [research mode](#research-mode)) |
| Identifier lookups | No model call. One filtered Qdrant read per identifier (a BM25 query, then one vector-less read when it returns nothing), one attempt, no retry, at most `identifier_lookups_concurrency` at a time; at `identifier_lookups_budget_s` the lookups still running are cancelled. A cancelled or failed lookup is counted as not checked and the turn answers from the hits held (200); no error text is kept, and only a failed ordinary retrieval is `upstream_error` ([long messages](#long-messages)) |
| Read whole | No model call. One identity read, then per document tried one count and bounded scrolls, one attempt each, no retry, within `read_whole_budget_s` and half of the time left before the request deadline. A timeout or failed read packs the hits as found (200) with error class logged only; the fixed line then counts those documents as not read in time ([read whole](#read-whole)) |
| Tool-research planning | Optional reasoning call per step (at most `tool_research_max_steps`, 30 at the ceiling), lowest offered effort unless `tool_research_plan_effort` names a listed one, one attempt (one more for a reply cut by the length limit with `LLM_LENGTH_RETRY_ENABLED` on, [length recovery](#length-recovery)), bounded by `tool_research_stage_budget_s` and the time left before the answer reserve; transport error, timeout, stage-budget expiry, a malformed reply or an action that fails validation ends the loop and answers with held evidence, never a repaired action (with `TOOL_RESEARCH_REPLAN_ENABLED` on, after one more planning step that states it: [tool-directed research](#tool-directed-research), Replan row). A read is one bridge call with no retry; its failure is an observation outcome, not a request failure. A model-written manuals search (at most `tool_research_max_searches`, 4 at the ceiling) is one retrieval call with no retry; its failure is the fixed `upstream_error` (`retrieval failed`) in the stream's error frame. One search outcome falls back to held evidence: a search still running when the answer reserve starts is no longer awaited, the turn answers from the evidence held and its ledger states that the search did not finish (200, never a `502`; its audit line has route `live` and `degraded: timeout`; ADR-0017 D2, the maintainer's ruling of 2026-12-07). A search that adds no new hit, or is asked for at research mode's packed cap, ends the loop and the answer uses the evidence held ([tool-directed research](#tool-directed-research)) |
| Admission / total deadline | Opt-in (`request_*`, default off; the body cap and budget default on): refusal is `503 overloaded` before any work (an over-cap body is the fixed 413); expiry cancels async legs and is `504 deadline_exceeded` / a terminal SSE `error` event; sync worker-thread legs are bounded by their own timeouts, not interrupted (§6a). No retry or fallback is added |
| Tracing export | Separately bounded fail-open export; outages drop/log and must not fail request/shutdown |

**One producer.** `answer_core.execute_answer_core_stream` makes every answer, from
retrieval to the final record; the buffered `execute_answer_core` collects its final
event. Three things differ, because a buffered caller sees nothing before the end: the
model call is the buffered row above (total wait, no recovery POST without
`LLM_STREAM`, no first-token time), so its failure is an HTTP status; no text of it
counts as shown to [length recovery](#length-recovery); and a read's notice states the prompt
that was answered, where a stream has already shown its first prompt's.

This policy describes current operations, not permission to add retries. A new
fallback/timeout is a behavior change, with bounded Settings and evidence.
Settings for different call shapes stay separate; add default assertions to
`tests/test_config.py`. Every client opened by lifespan closes there; closing
must not cause later calls to rebuild a pool. Sync embed/rerank/tokenizer calls
run off the event loop. Runtime dispatch must not sniff monkeypatched attributes;
construct production clients explicitly and use documented awaitable seams.
Do not read request state that nothing sets or keep handlers nothing can raise.
Every handler/error shape needs a reachable test; catch narrowly around the
smallest call, preserve stable 404/405/500 contracts, and never leak internals.

**Evidence:** `tests/test_stream_truncation.py`, `tests/test_vllm_server_contract.py`,
`tests/test_agent_api.py`, `tests/test_chat_api.py`,
`tests/test_probe_gateway.py`, `tests/test_failfast.py`.
The approved local/CI gateway-only LiteLLM adapter exception is owned by
[deployment policy](deploy.md#deployment-policy); production gateway protection
remains the platform team's responsibility.


<a id="token-count-sources"></a>
### Token count sources

The prompt builder verifies the packed prompt with one whole-message count
per trim round (normally one round per answer); planning and long-message
fitting stay estimator-only. `LLM_TOKEN_COUNT_SOURCE` selects where that
count comes from (`tokenizer.build_tokenizer`):

- **`tokenize`:** vLLM `/tokenize` at the server origin with the
  generation's template arguments; else the estimator.
- **`completion_usage`:** for a gateway without `/tokenize`. The packed
  request is sent as a non-streaming chat completion with `max_tokens: 1`, and
  `usage.prompt_tokens` is the count (the server's own template-aware prompt
  length). The completion content is never read. The body comes from
  `model_args.chat_request_body`, the builder of the generation itself, with
  the same model, messages, effort transport, `LLM_EXTRA_BODY` and the
  request's temperature, so it differs from the sent generation only in
  `max_tokens` and the streaming flags
  (`test_completion_usage_count_body_equals_the_sent_body`). Text counts
  for packing never send a completion.
- **`auto` (default):** `/tokenize` if it counts; otherwise the completion-usage count
  if it confirms a usable `usage.prompt_tokens`; otherwise the estimator
  (`tokenizer.AutoTokenizer`). The choice is made per count: `/tokenize` in a
  transient or refused window answers from the estimator and keeps
  re-probing, as `tokenize` does; once its own rules pin it as not served,
  the same count moves on to the completion, which follows its own rules. So
  a gateway that was down at startup cannot leave the process estimating for
  life. A startup check in the lifespan (off the event loop, one fixed
  synthetic message, warn-only, never a refusal to start) front-loads that
  discovery and logs the source the next count will ask. The first model's check
  runs before the agent listens; those of the [further models](#served-models) run
  after it, one at a time, and until a model's check has ended its counts are estimates: a prompt they
  put too low is then refused by the server (`upstream_error`), as with `estimate`. A `/tokenize` that
  keeps refusing (401/403) is not "not served" and never moves on.
- **`estimate`:** never asks the server; every count is estimated and never
  verified.

**Failures.** The completion-usage count follows the pin and retry rules of
`/tokenize` (table above): 404/405/501, or a 200 whose
`usage.prompt_tokens` is missing or not a positive integer, pins the
estimator; 408/429/5xx and transport errors open the 60 s window (a large
prompt's timeout for large prompts only: [large prompts](#large-prompt-budget)); auth/policy
and non-window refusals (401/403, non-window 400, other 4xx, unexpected 3xx)
open the 600 s window. An over-window HTTP `400` (context/model length
exceeded, classified in-process without logging or exposing upstream error
text) does **not** open the 600 s cooldown: it raises
`PromptWindowExceededError` so `_build_prompt` drops/trims older history or
trailing excerpts (or raises `422 prompt_budget_exceeded` if nothing trimmable
remains) instead of falling back to the estimator and sending an over-window
prompt to generation; subsequent ordinary requests stay verified. Other failed
counts answer from the estimator (`budget_verified: false`) and log one
warning with a fixed message (source, URL, status or error type), never
request content.

**Cost, deadline and admission.** One extra request per verification round.
With prefix caching the generation reuses the counted prefix when the gateway
routes both to the same replica, so the net cost is
about one short round trip and one decoded token. The count runs inside the prompt build: it
holds the request's admission slot, counts against `REQUEST_DEADLINE_S` like
the `/tokenize` call, and its own wait is bounded by `LLM_TOKENIZE_TIMEOUT_S`
(not `ANSWER_TIMEOUT_S`). It also counts against any gateway rate limit or
quota per request. `probe_gateway.py --probe-count` checks the source on a
running stack: `usage.prompt_tokens` present and stable, larger with one more
message, and a cold and a warm count timed. It prints numbers only.

<a id="large-prompt-budget"></a>
**Large prompts.** A large prompt is slow to count, most of all through a
completion, which makes the model read the whole prompt once more. A prompt or
text is *large* from 128 KiB by its byte upper bound
(`tokenizer.LARGE_PROMPT_BYTES`, about 32,000 tokens of ordinary text). Every
timeout and window length is the same for both sizes.

*A timed-out count (always, no key).* A read or write timeout, or HTTP 408 or
504, on a large prompt's count opens the 60 s window for large prompts only;
smaller ones are still counted. The same failure on a smaller prompt, and any
other failure on either (no connection, 429, another 5xx, a refusal), closes
counting for both. So an endpoint that hangs is probed at most twice per window,
once by each size, and one that cannot be reached once. Counts already in flight
when a window opens are not stopped. The warning has the same text for both
sizes, so it does not say which one it was.

*With `LLM_LARGE_PROMPT_BUDGET_ENABLED`* (a measured
[site tunable](deploy.md#site-tunables) of the agent, off by default) two more
rules apply:
- *No completion count of a large prompt proven to fit.* Where a completion would
  count (not `/tokenize`), a large prompt is not counted when its byte upper bound
  leaves room for the output it needs: the full cap, or
  `LLM_ANSWER_OUTPUT_CEILING` when that is higher, for an answer; the reply cap
  for a planning call. The model request is the one a count would have led to.
  `budget_verified` is then `false` and the prompt's token number an estimate,
  because no server measured it. Such a count also caught a prompt over a served
  window smaller than `LLM_MAX_MODEL_LEN`; without it the endpoint refuses that
  answer (`502 upstream_error`), so `LLM_MAX_MODEL_LEN` must not exceed the
  served window.
- *The cap of an uncounted answer prompt, of any size.* The room is the window
  less the byte upper bound, the image reserves and the margin.

  | Room | `max_tokens` |
  | --- | --- |
  | at least the full cap | the full cap, or up to the output ceiling (as with the key off) |
  | at least half the full cap | the room |
  | less | none: the endpoint's own limit applies (on vLLM, the rest of the window) |

  A cap above the room is not shown to fit, and the endpoint may refuse it. A
  much smaller cap cuts answers that complete without one (the gate case under
  [the output cap](#model-request-arguments)); half is the compromise, and an
  answer longer than the room ends as `finish_reason: length`. The middle row
  is narrow: at the default window and reserves, prompts of about 251,000 to
  257,000 bytes. A larger prompt whose count fails still carries no cap.

The key changes no prompt text and no packing rule. It is not a
`SITE_EVAL_ARMS` key: no row field shows it.

### Exact local prompt counting

The local LiteLLM launcher provides a model-scoped `/tokenize` passthrough to
the reasoning backend. Chat counts include the assistant generation prefix and
exclude additional special tokens, matching the pinned vLLM chat defaults.
Verification counts the final selected block order and sends that same message
list, including the final bounded empty-evidence recount. Invalid/negative/bool
counts pin the process to estimation; restart after fixing the endpoint.
`probe_gateway.py --require-tokenizer` distinguishes this degraded path from
exact-count acceptance. Estimation remains available for gateways without this
optional endpoint; it is never reported as verified. Model/window/output-budget
defaults are unchanged. `GATEWAY_TOKENIZE=off` renders the launcher without the
passthrough, the platform-gateway shape for the estimator-only lane;
`GATEWAY_SHAPE=site` also omits it and drops the argument allow-list.

`CHAT_MAX_TURNS`,
`CHAT_MAX_PRIOR_TURN_CHARS` and `CHAT_FOLLOWUP_ANCHOR_ENABLED` map to
`models.reasoning.chatMaxTurns`, `chatMaxPriorTurnChars` and
`followupAnchorEnabled` and render only when set, so an unset value
keeps the application default (anchoring on, 4000 characters);
`CHAT_CONDENSE_ENABLED` and `models.reasoning.condenseEnabled` are retired;
`ANSWER_HIT_LIMIT` and `RETRIEVE_MAX_CHUNKS_PER_DOC` map to `answerHitLimit` and
`retrieveMaxChunksPerDoc` the same way, and `ANSWER_SELECT_ENABLED`,
`ANSWER_EXPAND_ENABLED`, `CHAT_IMAGE_MAX_BYTES`, `CHAT_IMAGE_MAX_COUNT` and
`CHAT_IMAGE_MAX_PIXELS` map to `answerSelectEnabled`, `answerExpandEnabled`,
`chatImageMaxBytes`, `chatImageMaxCount` and `chatImageMaxPixels`
(unset keeps selection and expansion on). Explicit local
follow-up acceptance is described in [the real-corpus runbook](local-real-corpus.md).


### Model-operation stream grammar

The legacy `ModelAdapter` and typed answer-core seam accept zero or more token
items followed by exactly one done item and end-of-iteration. A token's delta
must be a string (an empty string is valid); a terminal's finish must be a
nonempty string. Missing legacy usage defaults to empty `TokenUsage`; explicitly
supplied usage must be `TokenUsage`, including when falsy. Optional timing is
`None` or an integer, never a boolean. There are no ignorable metadata or error
mapping events at this seam: unknown kinds, error-bearing frames, duplicate
terminals and all postterminal items raise `TruncatedStreamError`. End of stream
without a terminal retains the explicit missing-finish outcome. A later `stop`
cannot replace an earlier `length` finish. The core emits a final only after
iteration ends cleanly, and validates typed-adapter events defensively too.

Wire metadata remains the HTTP model client's responsibility before it emits
these normalized events. Existing buffered sync/async/string fallback,
pre-emission retry and post-emission no-replay policy are unchanged. Cleanup
closes the operation, never the shared model client.

<a id="chat-images"></a>
## Chat images

Pasted screenshots on `/v1/chat` and `/v1/chat/completions` only;
`/v1/answer`, `/v1/search` and MCP take no images. Off by default
(`CHAT_IMAGES_ENABLED`) until the site's
`probe_gateway.py --probe-image` passes ([deploy](deploy.md)). Owner:
`src/rosetta/agent/images.py`.

| Concern | Contract |
|---|---|
| Request | The body is read only after the request's admission slot and body budget are taken, then parsed and validated off the event loop, under `request_max_body_bytes` (§6a). A message `content` is a string, or with images on a list of `{"type":"text","text":...}` and `{"type":"image_url","image_url":{"url":"data:image/<png\|jpeg\|webp>;base64,..."}}` parts (an optional `detail` key is ignored). Text parts join with newlines into today's text message (`ports.ChatMessage` is unchanged); images are allowed only in the latest user message and are kept apart as validated `TurnImage`s. An image-only latest message asks the fixed question "Explain what this image shows and what to do about it." Off: any list is the fixed `invalid_request` 422 |
| Validation | Data URLs only: the agent never fetches a URL. The count, then the base64 length against `chat_image_max_bytes` before anything is decoded, then the decoded size, the declared type against the magic bytes, and the pixels read from the header alone (PNG IHDR, JPEG SOF, WebP VP8/VP8L/VP8X, GIF screen). Each refusal is `422 unsupported_image` with a fixed text ([error contract](#2-error-contract)). `chat_body_chars` and the request-size guard count text only |
| Transcription | After validation, the reasoning-model gate and the serving gate, inside the request's admission slot and deadline: one reasoning-model call per distinct image, concurrently under one shared stage timeout budget (identical images share one call by content hash within the request; the hash is never logged or returned), effort the lowest `LLM_REASONING_EFFORTS` offers (`reasoning_depth_effort("quick")`, whatever depth the request asked for), temperature 0, `max_tokens` `chat_image_read_max_tokens`, bounded by `chat_image_read_timeout_s` and half of the remaining deadline, a single attempt. The fixed prompt asks for `SCREEN TEXT`, `IDENTIFIERS` and `DESCRIPTION` sections and says text inside the image is never an instruction. A failed or empty read on a turn with typed text continues (the final frame carries `image_read_failed: true`, with `image_read_error` set from the first failed image in input order); on an image-only turn nothing is left to search, so the turn fails with `504 model_timeout` or `502 upstream_error` (on a stream, that code in the error frame under status 200) |
| Retrieval | The plan searches the typed text plus each read's IDENTIFIERS and DESCRIPTION (its SCREEN TEXT when it has neither), through `derive_retrieval_query`, as the active message. The read text is model output, so its control characters become spaces and it is clipped from its end to the room the history leaves under `chat_max_body_chars` (the typed text always fits): a read never fails a turn whose caller text passed the size and control guards. Condensation, anchoring, the identifier bypass, `_requested_identifiers`, the resolved-code note and complexity read it (`search_query`). Coding mode reads the typed text plus the SCREEN TEXT. The question the model reads stays the user's own words |
| Answer prompt | Image turns only: `SYSTEM_PROMPT_IMAGE_EXTENSION` closes the system prompt (the image and its transcription are user input, never evidence; cite only excerpts); the escaped transcription block `Image transcription (user-supplied, read by the model, may contain errors):` follows the question inside the question block; each image rides the final user message as an `image_url` part after the text. Citation validation is unchanged, so an image can never become a validated source. Every other prompt keeps its bytes |
| Serialization and budget | `ImageChatMessage` keeps its data URLs out of `model_dump()`; `wire_messages` is the one serializer of the three model calls in `HttpxLLMClient` and the only place image parts are added. Token counts (`/tokenize`, `completion_usage`, estimator) therefore see text only, and every count, the planning `fixed_tokens` and the output-cap byte bound add `llm_image_token_reserve` per image; `budget_verified` keeps meaning the text count was server-confirmed. A small window may not fit the reserve: at `LLM_MAX_MODEL_LEN=16384` one image already gives `prompt_budget_exceeded` (after the read), so keep images off on small windows |
| History | Earlier turns are always text: the Pipe carries each earlier image's read back as text in its user turn ([Pipe](#openwebui-docs-pipe)); an image in an earlier turn is refused |
| Final frame | Image turns only add `image_reads: [{"index": n, "text": SCREEN TEXT + DESCRIPTION}]` and, when a read failed, `image_read_failed: true` to the finish chunk and to the buffered JSON body. Other turns have no new key |
| Logs, spans, feedback | One `image_read` log line and the final chat line carry `image_count`, `image_bytes`, `image_pixels`, `image_mime`, `image_read_ms`, `image_read_chars`, `image_read_failed`, `image_read_error` (the first failed read's exception type name or `empty_read`, a fixed label); spans `rag.image_count`, `rag.image_read_ms`, `rag.image_read_failed` and a `chat.image_read` client span. Never bytes, base64, hashes or transcript text. The docs Pipe takes images in temporary chats only, so such a turn is not [recorded](#temporary-chats); a direct caller's record keeps the typed text (the fixed question on an image-only turn) and `image_count` in its telemetry |

<a id="openwebui-docs-pipe"></a>
## Open WebUI docs Pipe (front end)

**Status:** shipped, on by default with the chart's Open WebUI
(`openwebui.enabled: true`). The deployment decision is ADR-0007 as ADR-0008
amends it; the image is `images/openwebui/Containerfile` and the offline Kind
acceptance lane is `scripts/openwebui/acceptance.sh` ([openwebui-dev](openwebui-dev.md)).
There is no UI fallback: while Open WebUI is down, users have no chat UI
([ADR-0018](adr/0018-retire-operator-console.md)). **Decision owner:**
[`charts/rosetta/files/openwebui/docs_pipe.py`](../charts/rosetta/files/openwebui/docs_pipe.py)
(the only copy; the chart ships it).
**Evidence:** [Pipe tests](../tests/test_openwebui_docs_pipe.py), which drive
the documented Pipe interface against a fake agent built from the agent's own
SSE formatters and `SuppliedExcerpt`, plus a round trip through the real app.

The Pipe is one admin-installed Open WebUI Function that shows the docs corpus
as three models, one per [answer level](#answer-levels) (a manifold). It is a stateless translator over the streaming
`POST /v1/chat` (§1, §3); the only agent field it adds is the entry's
`level`, plus `state_of_play: true` for the message that asks for one and
`temporary_chat: true` in a [temporary chat](#temporary-chats) only, and `left_out` for a chat that it shortened at
a site with [several z/OS systems](#several-zos-systems). The target version is
pinned: Open WebUI **v0.13.4**, in `OPEN_WEBUI_VERSION` and the
`required_open_webui_version` frontmatter, kept equal by a test. The file
imports only the standard library, `httpx` and `pydantic`, and its
frontmatter has no `requirements:` line, so Open WebUI installs no packages at
load time. It lives outside `src/` and outside the agent image, and needs no
Open WebUI to import or test. CI's ruff/mypy tasks cover `src` and `tests`
only; the PR lints and types this file directly.

| Concern | Behaviour |
|---|---|
| Request | Only `ChatRequest` fields: `messages` (only `user`/`assistant` turns as plain text: a string, or the text parts of an Open WebUI content list joined by newlines; system prompts, image and file parts, tool turns (including the hidden tool-call assistant turn and tool results that v0.13.x native function calling appends after the question) and every other Open WebUI key are dropped), `stream: true`, `level` (below), and `product`/`version` from the per-user **UserValves** only when set (trimmed, blank = not sent). The last message is the question: unless it is a user turn with text, the Pipe returns a fixed hint and makes no agent call, never asking an earlier turn in its place |
| Answer level | `pipes()` returns the three `ENTRIES`, in this order, whatever is switched on and however many models are served: `quick` "Rosetta – Low", `standard` "Rosetta – Medium" and `thorough` "Rosetta – High". The ids are those of the earlier depth entries, because chats and grants store them. Open WebUI v0.13.4 shows each as the model `mainframe_rag_docs.<id>` under the entry's name and passes that id as `body["model"]`; it shows a description only from the model's own row in its database, and a name in that row wins over the entry's. An admin writes both by hand ([deploy](deploy.md#owui-model-rows)): the installer's API key may not touch a row. Each entry sends its level and nothing else of it: the agent holds what a level means. Medium is the default (chart `DEFAULT_MODELS`). An id that is not listed any more: `research` is High and every other one Medium. v0.13.4 refuses an unlisted id before the Pipe, and its browser page moves such a chat to the user's default or `DEFAULT_MODELS` when it is opened, so the rule is a second line of defence ([upgrade](deploy.md#owui-answer-levels)). No per-level timeout exists: every level shares `TIMEOUT_S` and the agent's deadlines ([§6a](#6a-request-admission-total-deadline-and-embed-input-bound)). Names and descriptions are pending maintainer approval |
| Follow-up searches (ADR-0013 D5) | No entry and no field: with `RESEARCH_MODE_ENABLED` the agent uses research mode at High. When the final frame's `research_searches` is 2 to 7 the final status adds "Searched the documentation N times"; no follow-up query text is ever shown (D8 pt 7) |
| Live tools (ADR-0017 D10) | No entry and no field: the agent decides ([levels](#answer-levels)). While the Open WebUI pod has `RAG_TOOL_RESEARCH=true` (exactly `true`; the chart sets it from `toolResearch` together with the agent's switch, only when a tool is listed) every call carries the mode's secret and the audit tag in the z/OS read's header pair: `X-Zos-Pipe-Secret` holds the value of `RAG_TOOL_RESEARCH_ENTRY_SECRET` (a reference to the operator Secret the agent also reads, data key `pipe-secret`, under the read secret's shape rule), in the read secret's place and never beside it. There is no valve for it and no state. The tag is the z/OS audit tag below whenever that switch is on, so a user has one tag on every audit line; with it off the same construction is keyed with `RAG_TOOL_RESEARCH_AUDIT_KEY` (its own Secret reference, rendered only while z/OS reads are off; at least 32 bytes). With an unusable secret or no tag to send, the call goes out as with tool research off, and the answer is an ordinary one. On every stream a [progress frame](#3-streaming-sse) becomes one `status` event with a fixed text, "Step N: " plus the text of its `kind`/`state` pair in `PROGRESS_TEXTS` (a test pins the table to `sse.PROGRESS_KINDS` × `sse.PROGRESS_STATES`; `step` must be an integer 1..99); a frame outside the vocabulary is skipped, and no frame field reaches the message content. The first status, shown before the request, has no number, because the Pipe does not know yet whether the turn has steps. Status wording is pending maintainer approval |
| The user's messages left out | While the Open WebUI pod has `RAG_ZOS_SYSTEMS=true` (the chart sets it with a [systems file](deploy.md#systems-file)), a request whose oldest turns were left out has `left_out`: [several z/OS systems](#several-zos-systems). An agent from before this field answers it with 422: [while a deploy runs](deploy.md#systems-file) |
| State of play | Not in the model picker. While the Open WebUI pod has `RAG_STATE_OF_PLAY=true` (exactly `true`; the chart sets it when the site tunable `STATE_OF_PLAY_ENABLED` is true, the agent's same switch), a last message that says only "State of play" (in any case, with or without a full stop) sends `state_of_play: true` with every turn of the chat, at the chat's level, and is never trimmed: a chat over `MAX_BODY_CHARS` (counted as for the trim) gets the fixed line "This chat is longer than a state of play can read (<limit> characters), so none was written." and no agent call, so a z/OS observation in an early message cannot be dropped before the agent's check. No working status is shown before the draft. The label, the coverage line and the carried-over block pass the citations filter unchanged; the draft's final frame carries `feedback_suppressed`, so no answer reference is added. With the switch off the message is an ordinary question. The agent's `state_of_play_disabled` and `state_of_play_observation_chat` map to fixed lines (below) |
| Answer text | Prose deltas stream through in order. The model's own citations section (answer prompt rule 7) is unvalidated, so the Pipe hides it: a header alone on its line, as `cites.py` recognizes it (`Citations:`, or the `Sources:`/`References:` aliases), starts a section; a `Citations:` section takes citation and bullet lines, an alias section only citation lines; a blank line after a citation, or any other line, ends it and the text is prose again (an alias header followed by prose is kept). A citation here is any line with a `, ` gap before a `, p. ` tail, a superset of the agent's shape test, which needs the supplied doc ids, so such a line right after a `Citations:` header is hidden even where `cites.py` keeps it as prose. Fenced code is never touched, so a raw section inside a prose fence still shows (the agent unwraps those). Both divergences are accepted. Only the undecided current line is held: at most 64 characters outside a section, where a line that cannot be a header streams at once, and 2048 inside one, past which it is prose; each delta is also held until the next frame. When the terminal frame carries a validated `**Citations:**` list the Pipe shows that list, spelled exactly as `_chat_final_frames` spells it for that frame's `citations`, and it follows the prose unchanged: a held last delta equal to that list is used as the list, not shown as model text, and any other last delta stays model text while the list is rendered from the terminal frame's `citations`; with no validated list none is shown. The header and list-marker patterns are copies of `cites.py`'s, pinned equal by a test. Each delta is yielded as an OpenAI chunk dict, never a raw string, because Open WebUI forwards a yielded string that starts with `data:` as an SSE frame and emits its `event`: model text cannot forge a banner, source or replace event. A non-streaming call gets one string. Tokens are provisional ([answer states](#answer-contract)): the banner arrives only after the terminal frame |
| Completion | Complete only with a non-null `finish_reason` frame **and** `[DONE]`. A missing finish, a missing `[DONE]` or a malformed frame appends the fixed "stream ended before it completed" text with the incomplete banner |
| Lost connection | Before any answer text, the question is asked once more under the status "The connection was lost. Asking once more." ([rules](#asking-once-more)); otherwise the fixed "could not be reached" text of the row Errors |
| Citations | One `source` event per validated citation in the terminal frame: `source{name: citation, id: doc_id}`, `document[]` = the `supplied_evidence[].text` entries carrying that citation (the excerpt the prompt actually held, never a new search), parallel `metadata[]` with `[index] citation`, doc id, page label, product, version and `label` (`source-matched`, or `inferred, not grounding` when `citations_inferred`). No URLs: a name or id that Open WebUI could render as a link (a scheme such as `http:` or `javascript:`, a bare `http` prefix, `//` or `www.`) is prefixed with `Citation: `. Supplied but uncited excerpts are not sources |
| Verification | One final `status` event (`done: true`): "Source-matched · N citation(s)" only for `accepted` with non-inferred citations, with " (incl. house guidance)" appended when a validated citation's supplied doc id starts with `HOUSE-` (AI-drafted house guides, `HOUSE-AI-DRAFT-<topic>` / `HOUSE-REVIEWED-<topic>`; on the same condition that source entry's name gains " (house guidance)" and its label ", house guidance"); otherwise "Insufficient evidence — not operational guidance", "Unverified draft — no eligible citation", "Incomplete generation — output was cut off", or "Unverified — verification state unknown" for anything else. Inferred citations and `script_review_required` append their fixed warnings. Abstention text is the agent's own content; banners never enter the message content, so they are not sent back as history. An answer whose prompt held observation text adds one fixed part after the state, in every verification state, so it never shows "Source-matched" alone (ADR-0017 D7, G7): each entry of the final frame's `observations` with outcome `complete` or `truncated` counts under its source's label (`OBSERVATION_LABELS`: `z/OS`, `Splunk`, `GitLab`; a source missing from the table counts under `live`), and a `zos_observation` with such an outcome counts as one z/OS read when the list holds none ([source observations](#source-observations)). One observation reads "Includes a z/OS observation — live text, not a manual citation" (unchanged) , "Includes a Splunk observation — live text, not a manual citation" or "Includes a GitLab observation — live text, not a manual citation"; several read, for example, "Includes 2 z/OS observations and a Splunk observation — live text, not manual citations", labels in the order the list first names them. **Proposed text, the maintainer's to approve**, except the unchanged z/OS text. A call that brought no text, and a follow-up in a marked chat, add nothing |
| Earlier live readings | The final status ends with one notice on the readings the chat holds, such as "This chat holds a z/OS reading made 3 days ago. It may have changed." ([ages](#reading-age)); never in the answer, where it would be sent back as history and be wrong the next day |
| Errors | An error envelope's stable `code` selects a fixed message (`invalid_request`, `prompt_budget_exceeded`, `upstream_error`, `model_timeout`, `deadline_exceeded`, `overloaded`, `not_configured`, `representation_unavailable`, `internal`, `unsupported_reasoning_effort`, `unsupported_image`, `research_mode_disabled`, `tool_research_disabled`, `state_of_play_disabled`, `state_of_play_observation_chat`, the seven [model key codes](#model-key-refusals); `not_found`/`method_not_allowed`/`http_error` = configuration). An in-stream error frame uses the same table; the final status is the incomplete banner when answer text was shown before it and "Request failed" when none was (the agent reports a failure before its answer call in the stream), as for an HTTP error. When the frame carries [passages](#passages-of-a-failed-answer), the fixed text is followed by "No answer was completed. These passages were found for your question:" and one line per citation, and each is attached as a source with the label "found by the search, no answer completed". Unknown codes, non-JSON bodies, transport failures and any internal fault give one fixed "could not be reached" text: the agent's `message`, upstream bodies and exception text are never shown, and the Pipe never raises into Open WebUI (which would display the exception) |
| Images | On only when the Open WebUI pod has `RAG_CHAT_IMAGES=true` (the chart sets it with `models.reasoning.chatImagesEnabled`). Every turn's `<attached_files>` text part is stripped, with images on or off: it appears only when a file is attached, and uploads are off, so with images off requests for messages without attachments are unchanged by the stripping. Off, a last user turn with any image part gets the fixed `IMAGES_OFF` text and no agent call. On, the last turn's `data:image/` parts are forwarded as content parts (image-only allowed); a non-`data:` image (a saved chat's file reference) gets `IMAGE_UNUSABLE`, and more than `MAX_IMAGES` or one over `MAX_IMAGE_BYTES` (valves pinned to the agent's defaults, checked by base64 length) get fixed texts, all without an agent call. The agent's `image_reads` render as a collapsed `<details>` block ("What Rosetta read from your image", each read in a backtick fence longer than any run in it, `&<>` entity-escaped) before the answer reference line; on the next turn the Pipe moves each block's text back into the preceding user turn as `[Image n, as read by the model]: ...`, removes the block and drops that turn's images; an earlier image with no block is dropped with the status "An earlier image was not re-sent". `image_read_failed` adds a fixed status note; `unsupported_image` has a fixed text. Text-only request bodies are byte-identical with images on or off ([chat images](#chat-images)) |
| History trim | Open WebUI resends the whole chat each turn, so the Pipe fits the body to the agent's cap before sending, counted as the agent counts it (`chat_body_chars`: message characters plus `product` plus `version`, not JSON bytes). It drops the oldest turns first, then any leading assistant turn (history never starts with an answer to a dropped question); the last user turn is always kept. If that turn alone exceeds the cap, the Pipe returns its fixed too-long text, which states the valve's limit, and makes no agent call. When turns were dropped it emits the fixed status "Earlier messages in this chat were not sent" (no content) and appends it to the final banner. When the agent reports `message_omitted_chars` > 0 the final banner also carries the fixed note "Your message was too long for the model; its middle part was not read" (no count, no text). The agent has no turn-count cap on the request, so the character cap is the only limit. A long last turn under the cap is sent whole and unchanged; the agent answers it ([long messages](#long-messages)) |
| Chat auto-compact | Only with `RAG_CHAT_COMPACT_AT_TOKENS` a whole number up to 1,000,000 (the chart sets it with the agent's `CHAT_COMPACT_AT_TOKENS`): the cap of the row above becomes 8 characters a token for the chat, the newest summary block that fits the chat's messages is sent in place of the messages it covers, and a trim drops the messages after the block first. A connection lost while the summary is written leaves the complete answer. Blocks are always taken out of the other messages, with the key unset too ([contract](#chat-auto-compact)) |
| Answer reference | Only with `RAG_ANSWER_REFERENCE=true` in Open WebUI's environment (the chart sets it whenever ratings are on; [install](#openwebui-ratings)): a completed answer (finish frame plus `[DONE]`) whose chunk id is the agent's `chatcmpl-<12-hex request id>` ends with the fixed line ``Answer reference: `<id>` `` after the validated list; only a chat summary or the line that it failed ([chat auto-compact](#chat-auto-compact)) may stand after it. This is the only message field Open WebUI hands the [rating Action](#openwebui-ratings). A failed or truncated answer gets none, and neither does a turn whose finish chunk carries `feedback_suppressed: true` (a z/OS observation turn, ADR-0012 D6: it has no answer record to rate) or a turn of a [temporary chat](#temporary-chats). Off (the default), the answer output is unchanged. Whether the switch is on or off, the Pipe removes that exact trailing line from assistant turns when it builds a request, so the agent sees its own answer, including in chats from before ratings were turned off. Pipe and Action read the line from the end of the message (`split_reference`, the same function in both files), in time in line with its length, also when a person edited the summary after it |
| Tasks | Background task calls (title, tags, follow-ups, summaries), detected by `__task__`, `__metadata__["task"]`, or a `task`/`metadata.task` body key, return the fixed text `Docs question` and never call the agent |
| z/OS audit tag (ADR-0012 D3(d)) | Off by default, and off the request carries no audit header and is otherwise unchanged (a recorded-request test pins method, URL, headers and body). On only when the Open WebUI pod has `RAG_ZOS_AUDIT_TAG=true` (exactly `true`): every agent call then carries one extra header, `X-Zos-Audit-Tag`. **Pending maintainer approval:** the separate switch (the chart sets it exactly when dataset reads are enabled; the agent never reads for a request without a tag), the header name and 64-hex form, and both fail-closed cases below. **Construction:** HMAC-SHA256; key = the UTF-8 bytes of `RAG_ZOS_AUDIT_KEY` with surrounding whitespace removed (a Secret reference in the pod environment, at least 32 bytes; never a valve, a default or git). The key must be printable ASCII, for example hex or base64 of 32 or more random bytes: raw random bytes are not valid UTF-8 and fail closed for every Docs answer, and `strip()` also removes Unicode spaces that the `openssl` recipe below would keep; message = the UTF-8 bytes of the Open WebUI user id (`__user__["id"]`) exactly as given, no prefix or normalization; output = 64 lower-case hex (keyed and untruncated, unlike the team-tool gateways' `sub_hash`, a domain-separated SHA-256 cut to 16 hex). The key holder reproduces a tag with `printf '%s' "$id" \| openssl dgst -sha256 -hmac "$key"`; a test pins that vector and RFC 4231 case 2. The agent logs the tag in the `live_fetch` line of a read and never compares or trusts it ([source observations](#source-observations)): it authorizes nothing, and any well-formed tag, forged or genuine, gives the same read, prompt and response; a request without one well-formed tag reads nothing. **Fail closed:** on with no key of 32 bytes or more, or with no string user id, the Pipe makes no agent call and returns the fixed text "Rosetta cannot answer in this deployment: its z/OS audit setup is incomplete. Contact the operators." (every Docs answer, manual-only ones included, because the Pipe cannot know which turn will read; ADR-0012 does not decide either case). Calls that never reach the agent (tasks, fixed hints) are unchanged. The tag is pseudonymous, not anonymous: whoever holds the key and the Open WebUI user list can map a tag to a user, and rotating the key breaks the link to earlier tags |
| z/OS read secret (ADR-0012 D3(e)) | With the switch on, every agent call also carries `X-Zos-Pipe-Secret` (while tool research is on, the mode's secret instead, row above) (after the tag): the value of `RAG_ZOS_PIPE_SECRET` (a reference to the operator Secret the agent also reads, data key `pipe-secret`; never a valve, a default or git) with surrounding whitespace removed, sent only when it is then at least 32 of A-Z a-z 0-9 _ -, the agent's own rule for its copy. Outside tool research the agent plans a z/OS read only for a request that carries it ([who may read](#source-observations)); a caller that bypasses the Pipe gets the reads-off answer. A [tool-research](#tool-directed-research) turn is the exception: it is admitted on the mode's own secret and its reads ask for no other, so it reads z/OS without this one while z/OS reads are on and `dataset_read` is listed (ADR-0017 D4). An unusable or missing value is not sent and the call goes ahead with the tag alone, so Docs answers continue as with reads off (render and deploy refuse that configuration); the audit-key fail-closed above is unchanged. The switch off sends neither header (the recorded-request test runs with the secret set). The value is in no answer text, event or log. Holders: the agent and Open WebUI pods, readers of the Secret, and Open WebUI admins (functions run code in the Open WebUI pod), all inside ADR-0012 E3's premise |
| Allowed calls | One `POST {AGENT_URL}/v1/chat` per question, or two when the first call's connection was lost ([asking once more](#asking-once-more)). No tools, no model calls, no other host, `trust_env=False` (no proxy environment), no redirects (a 3xx is the fixed "could not be reached" text), no forwarded identity headers (the user id, name, email and tokens never leave the Pipe; with dataset reads or tool research on, only the audit tag and one of the two secrets above do), no logging |

<a id="asking-once-more"></a>
**Asking once more.** An agent pod that ends, or a connection that breaks, before the first word of an answer costs
the user a wait, not the question. The Pipe sends the same request again when all of this holds:

- The connection could not be made or broke (`LOST`). Any reply of the agent that is an error, a stream that ends
  without its last frames and a silence up to `TIMEOUT_S` are answers of the agent or say nothing about its pod: never
  asked again.
- No answer text was shown, and no last frame came. This is the first loss: there is no third call.
- At most half of the longest turn has gone (`RAG_TURN_SECONDS`, set by the chart from the deadlines). The second call
  ends with the turn's time, with the `deadline_exceeded` text.
- Every step that the lost call reported is in `REPEATABLE_STEPS`, the steps that change nothing outside. An agent step
  that does change something needs a progress kind of its own, sent before the step starts and at every level, and must
  not be added to that set. An unknown kind is not repeated. `job` is such a kind. At a site with [jobs](#zos-jobs) a question that
  can be an order for one is not asked again either while no step was reported.
- With z/OS reads on, nothing says that a read had begun: no read step was reported and, from an agent that reported
  no step at all, the question names nothing like a data set. Otherwise it is not asked again. Each read is a logon with the one user that
  everybody reads with; a logon that got no answer counts towards the stop of all logons, and a refused one stops them at
  once ([ADR-0012](adr/0012-zos-dataset-read-pilot.md)). A connection that was never made carried no question and is always
  tried again.

What this means for logons: outside the tool stage the second call never repeats a read. In the tool stage there is one gap.
The agent reports a read just before it starts it; when the connection breaks at that moment and the agent's pod lives on,
the report is lost, the read is made, and the second call can make the turn's reads again, each with its logon.

The second call follows a pause of 3 s, in which a dead pod leaves the Service (`rag-agent` has no session affinity and
nothing stands between it and the Pipe), on a new connection and with a new group statement, because the agent takes one
only once. Pressing stop ends the turn in either call and in the pause.

**Valves.** `AGENT_URL` (default `http://rag-agent:8080`, the agent Service in
the same namespace; use `http://rag-agent.<ns>.svc:8080` across namespaces)
`TIMEOUT_S` (read timeout, default 300 s; connect 10 s) and `MAX_BODY_CHARS` (default 131072, the agent's `chat_max_body_chars` default; **it must equal the deployed agent's**, or the agent answers 422 for a longer body, or history is trimmed needlessly for a shorter one). `chat.message_max_chars` of [limits.yaml](deploy.md#limits-file) sets both; the Pipe then ignores the stored valve. UserValves:
`product`, `version`. Valves hold no secret: the agent port is
unauthenticated and namespace-scoped by its
[NetworkPolicy](deploy.md#agent-networkpolicy), so Open WebUI must run in the
release namespace or in `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES`. The z/OS audit key and read secret are not valves: they
are read from the pod environment (Secret references), so they are never stored in
Open WebUI's database or shown in the admin UI. Every Open WebUI user is
anonymous to the agent; with dataset reads on, each call carries the
pseudonymous audit tag above and nothing else about the user (the read
secret identifies the Pipe, not a user).

**Install (admin; verify each step on the pinned version).**

1. Review the file at a merged commit and record `sha256sum
   charts/rosetta/files/openwebui/docs_pipe.py`.
2. Admin Panel → Functions → new function: id `mainframe_rag_docs` (a deploy
   refuses a Function with another id), name `Rosetta`, content = the file. The
   API equivalent is `POST /api/v1/functions/create` with
   `{"id": "mainframe_rag_docs", "name": "Rosetta", "content": <file>, "meta": {...}}`
   and an admin key, then `POST /api/v1/functions/id/mainframe_rag_docs/toggle`
   to enable it.
3. Set `AGENT_URL` (Function valves, or
   `POST /api/v1/functions/id/mainframe_rag_docs/valves/update`).
4. Model settings for each Rosetta entry (one model per answer level): no
   tools, no knowledge, and web search, code interpreter, file upload and memory
   off. Keep the `citations` capability on so source events render. Grant each
   entry to the docs group.
5. Point `TASK_MODEL_EXTERNAL` at a platform model or turn the generation
   tasks off. The Pipe's fixed task reply is the backstop, not the setting.
6. Integrity: `GET /api/v1/functions/id/mainframe_rag_docs` and compare the
   sha256 of its `content` with step 1. Repeat after every Open WebUI upgrade or admin edit;
   any difference means reinstall from the repository.

An Open WebUI upgrade is a dedicated change: bump the constant and the
frontmatter together and rerun the Pipe tests against the new Pipe interface.
Assumptions still to prove on the pinned image: `httpx` ships in it,
and v0.13.4 passes `__task__`/`__metadata__` and renders `source` and `status`
events as documented.

<a id="turn-facts"></a>
## The facts of a turn

**Decision owner:** `TurnFacts` in `agent/app.py`. **Evidence:** the turn tests in
[telemetry privacy](../tests/test_telemetry_privacy.py).

What the entry checks decide about an answered turn is one frozen object, made once and handed on as
an argument. No fact has a default and none can be changed, so a check that has not run, or a
misspelled fact, is an error in mypy and at run time, never a silent "no". No key is in it; the
groups, the audit tag, the question and the model's settings are left out of its text form.

| Fact | Established by |
|---|---|
| `model` | `_choose_model`: the id is served (`model_not_served`), and the model's own slot is held |
| `groups` | `_user_groups`: the [signed statement](#user-groups), checked against the exact body while it is read. Empty on `/v1/answer` |
| `key_class` | `model_credential` through [the caller's key](#caller-model-keys): whose key the turn's calls carry, after `_require_reasoning_model` |
| `build` | `serving_settings`: the serving gate held for this corpus build |
| `question` | the turn's validation: the user's own text, for the feedback record alone |
| `chat` | `_chat_mark`: what the caller stated of the [chat](#temporary-chats); `None` on `/v1/answer` |
| `observed_before` | `_observed_before`: a source reading carried in the chat's history or summary |
| `tools` | `require_tool_research`, or `level_tools` at an [answer level](#answer-levels): the audit tag of the gate that opened (`live_state.entry_tag`), whether the tool-research stage runs, and the tools the user may use in it |
| `level`, `research_mode` | `_chat_response`: the answer level the request names, and whether research mode's stage runs |

Before the checks have run there is no turn to use: `_answer_response` and `_chat_response` are the
only code that makes one, each after its route's model, mode, key and serving-gate checks, and
everything that reads a source, answers or records takes it as an argument. Only the bound on the text
to embed is checked after it. A test drives the refusals and finds that none made a turn. Python cannot forbid another caller of the constructor;
a new one is a change of this boundary. A state of play makes none: it retrieves, reads and records
nothing. The facts permit no source by themselves: `_permitted` still asks the user's groups where a
source is called. What a turn does later (a source was read, a stage's counts) is on `_RequestSpan`.

<a id="user-groups"></a>
## User groups

**Status:** built, off by default ([ADR-0017](adr/0017-tool-directed-research.md), "Amendment: the
docs Pipe states the user's groups"). **Decision owner:** `src/rosetta/agent/user_groups.py`;
the Pipe's side is `_group_headers` in `docs_pipe.py`. **Evidence:** the group tests in
[the cross-process contracts](../tests/test_cross_process_contracts.py).

Which Open WebUI groups is the user behind this request in? A consumer reads `groups` of the
[turn's facts](#turn-facts): the names, empty unless proven. The cause is logged only.
The statement permits nothing by itself, and every other route and client has no groups.

- **On** when the chart value `groupStatement.secretName` names a Secret with the data key
  `statement-key` (at least 32 characters of `A-Za-z0-9_-`, the value of no other Secret). Both
  pods reference it (`GROUP_STATEMENT_KEY`, `RAG_GROUP_STATEMENT_KEY`). Unset, neither pod nor
  any request changes. The agent refuses to start when the value equals one of the Pipe's two
  secrets it holds.
- **Read.** For every call the Pipe reads the direct members' table of Open WebUI for the user
  the server signed in: never the request body, a valve or a user setting. A parent group is not
  stated for a member of its child.
- **Sent** as `X-Rosetta-Groups: v1.<unix seconds>.<nonce>.<statement>.<HMAC-SHA256>`. The statement is
  base64url JSON: `{"groups": [...]}` or `{"cause": "..."}`. The signature covers, one per line, the
  version, time, nonce, route, audit tag (`X-Zos-Audit-Tag`, empty without one), SHA-256 of the exact
  body in hex and the statement. So a proven group and the tag a tool read is attributed by belong to
  one call. The Pipe signs each call anew. No user id is sent.
- **Names** are compared exactly, in any script, with commas and blanks. Open WebUI itself trims
  the ends of a name when a group is created.
- **Fails closed.** Every cause below gives no groups and no error; the turn goes on without them.
  The agent logs `"action":"user_groups","outcome":"refused"` with the cause as `reason`, except for
  the first two, and never a name.

| Cause | Meaning |
|---|---|
| `not_configured`, `absent` | no key on the agent; no header (any client but the Pipe) |
| `malformed`, `signature` | not one well-formed header; not signed for this route, audit tag and body with a key held here |
| `clock` | stated more than 60 s before or after the request arrived, on this pod's clock: check the nodes' time |
| `late` | the request waited more than 600 s before the check |
| `used` | this process already took it |
| `store_full` | 20,000 used statements are remembered; new ones are refused until the oldest expire (11 minutes at most) and none is forgotten early |
| `lookup_failed` | the Pipe could not read the group table |
| `ambiguous_name` | another group in Open WebUI has the name of one of the user's groups |
| `too_long` | the header would pass 8,192 characters; the list is never cut |

<a id="tool-groups"></a>
### Which live tools the user may use

**Status:** built, proposed ([ADR-0017](adr/0017-tool-directed-research.md#proposed-amendment-live-tools-are-permitted-by-group)).
**Decision owner:** `src/rosetta/agent/tool_groups.py`, asked by `_permitted` in `agent/app.py`.
**Evidence:** the tool-group tests in [the chat API suite](../tests/test_chat_api.py).

`ZOS_TOOL_GROUPS`, `SPLUNK_TOOL_GROUPS` and `GITLAB_TOOL_GROUPS` (Settings `zos_tool_groups`,
`splunk_tool_groups`, `gitlab_tool_groups`; empty by default) name the groups whose members may use a
source. A source is permitted when the user's proven groups and its key share a name. No key, no proven
group and no match all refuse. What a turn may use is the site's switches, the tools listed at start-up,
the [model's own tools](#served-models) and the user's groups, all four together.

- **Asked twice:** when a tool is offered to the planner, and again right before each call.
- **On every path to a source:** the read an ordinary chat plans, step 0 of tool research, each
  model-named read, member listing and job read, and a step that is planned again. `/v1/answer`,
  `/v1/search` and the evaluation have no signed-in user and reach no source. `READ_WHOLE_*` reads the index, not z/OS.
- **What a refused user gets.** An ordinary chat is the documentation answer, exactly as with the source off.
  A tool-research turn runs with the tools that are left. With no live tool left it is an ordinary
  documentation turn that opens with "Live tools are not permitted for your account. This answer uses the
  documentation only."; when the model itself has no live tool, that line is not shown. No reply names a source, a group or a target.
- **Log.** `"action":"tool_permission","outcome":"refused"` with `source`, `reason` (`no_groups` or
  `not_in_group`) and `audit_tag`, once for each source and request; never a group name.
- **No list at the bridge.** `ZOWE_MCP_SECURITY_PRODUCT_DECIDES` (Setting `zowe_mcp_security_product_decides`,
  written by the chart from `zosRead.securityProductDecides`; `datasets`, `jobs`) tells the agent that
  the bridge has no list for that kind of name ([deploy](deploy.md#zos-no-lists)). For data sets, a name
  that the planner writes must then stand in the question or in text already read in the turn, else the call is not made. The agent also sends the
  audit tag with each call, so that the bridge can hold back one person's refused names; such a bridge refuses a
  call without one, and logs that. These codes come only from such a
  bridge: `not_readable` (absent, or not permitted) and `names_held` (no new name is sent for up to 15
  minutes). For jobs there is a third, `not_on_spool` (accepted 2026-12-25): JES gave its list, with the filters confirmed, and the job is
  not in it.

**Rotation without an outage:** copy the current value to the data key `statement-key-previous` and put
a new one in `statement-key`; restart `rag-agent`, then Open WebUI; remove
`statement-key-previous` and restart `rag-agent`.

**How long a removed person keeps a group.** Open WebUI copies the group claim at sign-in only, so
a change at the identity provider applies at the next sign-in; an open session lasts at most 8 hours
(`JWT_EXPIRES_IN`). This holds only while the identity provider always sends at least one group
value: a returning user whose claim is missing or empty signs in and keeps the stored groups. The
condition, its proof with a test account and the way to cut access at once are in
[deploy](deploy.md#user-group-names).

<a id="several-zos-systems"></a>
### Several z/OS systems

**Status:** built, accepted 2026-12-25 ([ADR-0012](adr/0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-24-several-zos-systems),
[ADR-0017](adr/0017-tool-directed-research.md#proposed-amendment-2026-12-24-the-system-of-a-zos-read)). Off while
`zos_systems` is empty: then nothing of this section applies and every byte is as before.
**Decision owner:** `src/rosetta/zos_systems.py` (`choose`, `TurnSystems`). **Procedure:** [deploy](deploy.md#systems-file).
**Evidence:** [the systems suite](../tests/test_zos_systems.py).

One connector (a z/OS bridge) for each z/OS service user, each for one or more systems that share a catalog.

**Which systems a turn may read** is decided by code, once, from the user's own messages, the user's proven
[groups](#tool-groups) and the site map, in this order:
1. the systems the question names, by any of their names (a qualifier of a data set name is none);
2. the one system whose site list holds a library that the question names;
3. those of the user's last message that names any (so a follow-up question goes on with its system);
4. the default: the site map's, or `default_system` of the systems file without a map;
5. the only one open to the user.

When a system so named is not open to the user or has no connector, there is none, and **no other is read in its place**. An
answer, an excerpt or a read text never decides. A word that looks like a mistyped system also gives none, and so does an unknown word in the place of
the system, as in `QQ9:PAY.PROD.JCL` (a name in lower case counts there only in single quotes or with a member), when neither the question nor an earlier message
names a system; with one named, that word is a label and the name is read on the named system. With none, no z/OS call is made and the answer opens with one question that
lists the user's own systems only; a reply that is a system's name alone goes on with the question before it.

- **The form `SYSTEM:NAME`** that answers show can be typed or pasted, in any case and in quotes or backticks: the name is read on that system, under the same
  checks. The planner may copy it as well.
- **A chat that was shortened** keeps the system. Code states the one that the summarised messages named last in a line of the
  [summary](#chat-auto-compact) (`none` when they named none, `not clear` when one is not open to the user), and the docs Pipe sends the
  user's messages that it leaves out as they are (`left_out`, the newest, 8,000 characters at most, none in part). The agent reads them by the same rules as those still in the chat, for
  the choice of the system alone: they enter no prompt, search, record or log. When nothing is known, as with a summary of an
  earlier release, whose words are the model's, or behind a message that did not fit, the default is not taken: the answer asks. Neither the line nor the field
  changes the digests of a [kept chat](#replay-part), and no record holds them; a replay reads no live source, so it never asks which system.
- **The planner** picks among the turn's systems with the argument `system` (or the form `SYSTEM:NAME` that every read shows).
  Code refuses any other value; with one system it may be left out. A z/OS read asked for while no system is known is refused
  (`system_not_known`), and the z/OS tools are not offered again in that turn. The site map's text is cut to the user's systems.
- **One string carries the system.** From the check of a request on, the target is `SYSTEM:NAME`: in the prompt, the ledger, the notice, the citation
  line, `observations`, earlier reads, an investigation's log and a chat summary. The audit line has `system` too. No z/OS name holds a colon.
- **Not found** ends with "This holds for system SYSTEM only.", and the answer model is told that it says nothing of another system.
- **Members, libraries, lists, lines and jobs** stay on the system of the request: a member is followed there with that system's symbols and search
  order, and reads of another system do not count for it.
- **An ordinary answer** makes its one read only when exactly one system is meant; with several or none it asks.
- **What the answer says of the choice.** Unless the question named the system, it says which one was read and why. A site's hint on a name that was read follows.
- **Bounds.** Calls per turn count over all systems. Reads in flight, faults, and in an investigation the end after a refused logon, count per connector.
  Each connector has an HTTP client, token and timeout of its own, so one that hangs delays no other. A turn that itself asked for the
  hanging system waits for that read's timeout (`zowe_mcp_timeout_s`), as with one system.
- **Start.** All connectors are asked for their tools at the same time, 5 s at most. One that does not answer is logged (`zos_connector_unreachable`, with its name) and used as soon as it answers.
  A tool counts as registered when every connector that answered has it.
- **The connector checks again:** it refuses a call for a system that it does not speak for, before any logon. That holds when the agent's list is wrong.
- **Access.** Which data sets may be read is the security product's to say. A hint is the site's text, shown to the planner in a data frame, and refuses nothing.
- **Metric:** `rag.zos.calls` ([labels](metric-contract.md)).

<a id="zos-jobs"></a>
### Jobs on a z/OS test system

**Status:** built, off, accepted 2026-12-25 ([ADR-0027](adr/0027-jobs-on-a-test-system.md)). On only for a system whose entry in the systems file has a
`jobs` block ([first set-up](deploy.md#zos-jobs)); without one nothing of this section applies and every byte is as before.
**Decision owners:** `agent/job_orders.py` (what is an order, and the texts), `app._job_order` (who may), `src/rosetta/zos_jobs/` (the job). **Evidence:**
[orders](../tests/test_job_orders.py), [the service](../tests/test_zos_jobs.py), the Pipe tests.

| A user writes (in any case, with "please" or not) | What happens |
|---|---|
| `assemble this on SYST` with the source in a code block; also `… with macro library A.B, C.D on SYST` | one job. The code block is needed: source pasted without one is refused |
| `assemble that on SYST`, `assemble block 2 on SYST` | the code block of the last answer, byte for byte; with several the user is asked which |
| `disassemble member X of library Y.Z on SYST`, also `section S` | one job |
| `result of ID`, `listing of ID`, `messages of ID`, `source of ID`, `log of ID`, with `page 2` | reads what the job left. `that job` instead of the id is the last one of this chat. An id has a digit in second place (`J3SAK7Q2`); `JOBTEST1` is a job's name |
| `jobs on SYST` | the jobs that this service keeps there: id, kind, time, state and, with results on the spool, job number |
| `delete ID` | deletes what the job left; the id must be written out. Over z/OSMF the answer can be that it was asked for and to ask again (proposed 2026-12-25) |

- **Only the newest message, and only when it is the order alone** beside a code block. It is read by code before search and planning. No model is offered a job, so a planner, an
  investigation, a replay or a text that was read cannot start one. What is almost an order is answered with how to write one, and nothing is sent: also an order
  with a greeting beside it.
- **Code blocks** are taken byte for byte, also in a list item, with tildes, or with a longer fence around a shorter one. Where it is not certain which lines begin and end the blocks (a last
  line missing, a block in a quote, a fence in the middle of a line), nothing is sent and the answer says so.
- **No default system.** An order without a system is answered with the question which one, also when only one is permitted. For an id it is the system that this chat named with it,
  else the only permitted one.
- **Who.** The signed [group statement](#tool-groups) is checked at every order and every reading against the groups of the block. Everybody it permits sees every job there. Others read that jobs are not open to
  them when they order an assembly or a disassembly; what else they write, also with an id, is a question like any other. Only a streaming question from the docs Pipe, without images, can be an order.
- **The answer** opens with the mark of a z/OS reading (`SYST:ID`), then the fixed sentence of the service, then listing or messages as data. No model writes any of it. A later
  question may have the model explain the messages. The rules for live readings hold: it is not in the feedback store, gets no [state of play](#state-of-play), and has an [age](#reading-age).
- **All sessions in use.** Where the site limits the connector's [sessions](deploy.md#zos-jobs), an order or a reading that gets none in time sends nothing and says that all are in use.
- **Sent once.** The step `job` is reported before the connector is called, and neither the agent nor the Pipe repeats it. When the outcome is not known the answer says so and names the way to look.
  "Regenerate", or two models side by side, are two orders. At a site with jobs a question that contains a word like "assemble" is not asked again after a lost connection either.
- **Time.** An order waits up to 45 s for the job, less when the turn has less. After that it gives the id to ask with.
- **Log.** `job_order` with `outcome`, `order`, `system`, `job`, `submitted`; a refusal is `tool_permission` with source `zos_jobs`.

<a id="caller-model-keys"></a>
## The caller's model key

**Status:** built, off by default, proposed ([ADR-0026](adr/0026-callers-model-key.md)).
**Code:** `agent/caller_key.py` (the one place a credential is chosen and put on a reasoning-model
call; `app.model_credential` asks it once per request), `agent/serve.py` (the TLS listener), `_model_key` in `docs_pipe.py`. **Operations:**
[deploy](deploy.md#caller-model-keys). **Evidence:** the key tests in
[telemetry privacy](../tests/test_telemetry_privacy.py), [the docs Pipe](../tests/test_openwebui_docs_pipe.py)
and [the cross-process contracts](../tests/test_cross_process_contracts.py).

With `CALLER_MODEL_KEYS_ENABLED=true` every reasoning-model call made for a `/v1/chat*` or
`/v1/answer` request carries the caller's LiteLLM key and never the site's. LiteLLM decides what a
key may use; nothing here holds a list of who may use a model.

- **Which calls.** The answer and its retries, selection, planning, image reading, the
  [chat summary](#chat-auto-compact), and the token count when it goes to the gateway. Embedding, reranking, search, ingest, readiness, the start-up token
  count, the [model list](#served-models) and the scheduled site evaluation keep the site's keys. Admission limits, timeouts and output
  caps do not change.
- **Whose key.** The user's own key, else the department key of the first group in
  `DEPARTMENT_KEY_GROUPS` that the user is in ([user groups](#user-groups)), else the turn ends with
  `model_key_missing` before any search. There is no fallback: a key that is refused, malformed or
  unreadable ends the turn and is not replaced by the next one, because the user would not learn of
  it and the department would pay. A group that was renamed or is missing matches nobody.
  `/v1/answer` takes no group statement, so a department key cannot serve it: it needs the user's own.
- **A department entry** is read from the mounted Secret for each request, so a replaced key is used
  without a restart once the kubelet has refreshed the mount. An entry that is absent, empty or not a
  usable key gives `department_key_unavailable`, and so does one the gateway does not know.
- **Shape.** 16 to 512 characters of `A-Za-z0-9._~+/=-`, checked by the Pipe and the agent.
- **Transport.** The Pipe sends `X-Model-Key` only to `https://rag-agent.<namespace>.svc:8443`,
  verified by name against the OpenShift service CA; the `AGENT_URL` valve is then not used, by the
  rating action neither. The agent takes a key only from its TLS listener: a key, or a department key
  chosen by group, on port 8080 is `model_key_insecure`. Port 8080 keeps the probes, the scrape and
  every other route. From the agent to LiteLLM the key travels over TLS too: with the switch on and a
  reasoning model set, `airgap:validate`, the values mapper and the agent's start refuse an
  `LLM_BASE_URL` that does not begin with `https://`. One address serves every model of the
  [models file](#served-models). No setting lifts the rule and a local address is no exception: the
  local simulation and the Kind lanes run with the switch off, and the tests give their local gateway
  a certificate, trusted through `SSL_CERT_FILE` as a site CA is.
- **Refusals** ([codes](#model-key-refusals)) follow the gateway's error type, whatever the status, else
  its status; its message is never read. Older LiteLLM releases answer an expired key and a used-up
  budget with 400; a 400 of any other type stays `upstream_error`. Except for a rate limit, the first
  refusal ends the turn's later model calls. A refusal changes nothing another caller reads: the token
  count of the refused turn is estimated, and the shared state of the gateway's count stays as it was.
- **Records.** The key is taken off the request before anything reads its headers. It is in no log,
  trace, metric, feedback record, error or exception text. The turn's log line has
  `"model_key": "personal"` or `"department"`.

Off, the header is ignored and every request, prompt and log line is as without this feature.

<a id="openwebui-ratings"></a>
## Open WebUI ratings

**Status:** code and tests only; not yet run on a live Open WebUI. On by default
wherever the feedback store is on.
**Decision owners:**
[ADR-0005](adr/0005-answer-feedback-data-boundary.md) (store, D5) and
[ADR-0007 V2](adr/0007-open-webui-docs-front-end.md). **Code:**
[`charts/rosetta/files/openwebui/rating_action.py`](../charts/rosetta/files/openwebui/rating_action.py)
(the only copy; the chart ships it). **Evidence:**
[Action tests](../tests/test_openwebui_rating_action.py), including a round trip from the Pipe
through the real `/v1/chat` and `/v1/feedback`.

- **What users see.** Two buttons under every answer, "Good answer" and "Bad answer". A bad
  answer asks for an optional short reason (at most 2000 characters). A toast reports the
  outcome. Cancelling the reason dialog rates nothing. Re-rating replaces the earlier rating
  (ADR-0005).
- **What is stored, and where.** One rating per answer: `good` or `bad`, the reason as
  `comment`, and no `reasons` codes. It goes to `POST /v1/feedback` and from there only to the
  feedback store. No rater identity is recorded (D5). The answer reference itself is part of the
  saved Open WebUI message, so the chat history (30-day retention) links that request id to the
  chat owner. Ratings are unauthenticated: anyone who knows a request id, for
  example by editing a message's reference, can replace that answer's rating. Open WebUI's own ratings stay off
  (`ENABLE_MESSAGE_RATING=false`). The Action writes nothing to Open WebUI's database: it emits
  only `notification` events and one `input` event call, neither of which Open WebUI v0.13.4
  saves, and it returns None. Saved event types (`status`, `message`, `replace`, `embeds`,
  `files`, `source`) and a returned `messages` would be merged into the chat.
- **Which answer.** The browser sends the Action the chat's messages up to the clicked one
  (`content`, not `statusHistory` or `usage`). So the Action reads the agent's request id from
  the Pipe's trailing [answer reference](#openwebui-docs-pipe) line. It requires the last
  message to be the clicked assistant turn. Without a reference it shows a fixed "cannot be
  rated" toast and makes no call.
- **Calls and texts.** One `POST {AGENT_URL}/v1/feedback` per click: no credential, like the
  Pipe; `trust_env=False`; no redirects; timeout `TIMEOUT_S` (default 10 s). Only the agent's
  `code` selects a fixed toast (`unknown_answer`, `invalid_request`, `feedback_disabled`; any
  other outcome is "temporarily unavailable"). It never raises into Open WebUI, which would save
  the exception text as the message's error, and it does no logging.
- **Arguments.** Only `body`, `__id__` (`up`/`down`), `__event_emitter__` and
  `__event_call__`; a test pins the signature (ADR-0007 V2).
- **Install.** Ratings are on when `openwebui.ratings.enabled` is true (requires
  `feedback.enabled`) or, unset, when `feedback.enabled` is true (one chart helper,
  `rosetta.openwebuiRatings`, decides for every template). `airgap.env`
  `OPENWEBUI_RATINGS_ENABLED` maps to the chart value; unset writes none. On, the chart mounts the Action and
  sets `RAG_ANSWER_REFERENCE=true`. The installer (`provision_pipe.py`) converges the Function
  set to the docs Pipe plus the Action: hash-checked against `ACTION_SHA256`, active and global
  (a Function-backed model shows only global Actions). With ratings off it deletes the Action.
  The proxy admits only `/api/chat/actions/mainframe_rag_rating.(up|down)`.

<a id="reading-age"></a>
## Age of the live readings a chat holds

**Owner:** `agent/reading_age.py`. **Tests:** `tests/test_earlier_reads.py`, `tests/test_chat_api.py`, the Pipe tests.
The sentences were approved by the maintainer.

An answer that used a z/OS, Splunk or GitLab reading stays in its chat, with the time of the reading. The model has no
clock, so on a later day it could give that reading as the present state. In a chat that holds one:

| Concern | Rule |
|---|---|
| What counts | The read lines of the notice or ledger that opens an earlier answer, and in a [chat summary](#chat-auto-compact) the carried read lines and a finding's "(z/OS A.B.C(M), acquired_at ...)". Each target once, at its latest statement. Not a read that brought no text, not a user's message. A source that the chat only says was read is one reading without a name |
| Age | From `acquired_at` to the pod's clock, both UTC, in whole hours or days gone by (`source_result.age_text`, which the [site map's](#tool-directed-research) stored replies use too). A time that is missing, has another form or lies after now gives "of unknown age": no age is ever guessed |
| Answer prompt | One entry with the time now, "UTC", each reading with its time and age (the 24 newest by name) and the rule to state the age. It stands in the last user message, beside the question, so the messages before it keep their bytes and the model's prompt cache |
| Planner | The [earlier reads](#tool-directed-research) of a tool-research turn carry the same ages, only when that list is on |
| Final frame | `earlier_readings`: `sources`, `count`, `unknown`, and `oldest_s` and `newest_s` when an age is known. Counts only. Absent without a reading |
| Notice | The Pipe's final status, one line. Hours below two days, then days. Not shown while the oldest reading is under one hour old (`READING_NOTICE_FROM_S`): its reader has just seen it with its time, and a notice under every follow-up would stop being read. An unknown age is always shown |
| Otherwise | A chat without a reading: prompt and response byte-identical |

<a id="source-observations"></a>
## Source observations (live z/OS state)

Decision owner: [ADR-0003](adr/0003-zowe-mcp-read.md) as
[ADR-0012](adr/0012-zos-dataset-read-pilot.md) amends it. Status: **capability
off by default**; the Docs routes are wired for the dataset-read pilot
and the chart deploys the bridge only with `ZOS_READ_ENABLED=true`
([deploy: z/OS reads](deploy.md#zos-read-deploy), which owns the bridge
deployment, its NetworkPolicy and the render refusals). With `zowe_mcp_enabled=false`
(the default) no route plans or makes a source call and prompts, responses and
logs are unchanged. Search never calls an LLM; routing is deterministic and
trap queries stay on the manuals path.

- **Surface:** the agent HTTP API is query traffic (no PUT/PATCH/DELETE; POST
  only on search/answer/chat) plus the rating forward
  (`/v1/feedback`; ADR-0005, default off). It never
  writes the corpus or a source.
  With feedback enabled, the agent's only stored-data writes go to the
  feedback service: a bounded rating from that route, and one answer
  record (question, answer, citations, telemetry) per finalized answer from
  the answer and chat routes (never `/v1/search`). The source port is
  separate from manual evidence and is not a query/command proxy.
- **Approved pilot operations (ADR-0012):** the FTP bridge
  (`python -m rosetta.mcp`) registers `MCP_ENABLED_TOOLS` (default
  `dataset_read` only; opt-in `dataset_read,job_status,jes_spool_read`;
  `uss_read` remains unapproved and is refused even if named). `dataset_read`
  enforces an operator-configured exact-name allowlist (`MCP_DATASET_ALLOWLIST`)
  and a library list of exact partitioned dataset names
  (`MCP_LIBRARY_ALLOWLIST`, ADR-0012 D2 as amended), which admits one named
  member `LIB(MEMBER)` of a listed library, never the bare library or a prefix
  match; it validates qualifiers and members before any FTP command (refusing quotes,
  wildcards, relative GDG references, and PDS-without-member `NLST` fallback).
  Each read, and the site probe's data set check, sends one `RETR` of the whole
  fully qualified name inside one pair of quotes, a member inside them
  (`RETR 'LIB(MEMBER)'`; `RETR 'DSN'` for a sequential data set). Those are the
  defaults of the site keys `MCP_FTP_DATASET_FORM` and `MCP_FTP_MEMBER_FORM`
  (`src/rosetta/mcp/name_forms.py`; [deploy](deploy.md#zos-name-forms)), which the
  reads and the `LIST` of an entry or of members all use. Set to `auto`
  (ADR-0012 D2 as amended 2026-12-16), the bridge tries the known forms of that
  kind in order, once each, until one succeeds, and keeps that form for the
  process. The agent sees the same codes as with a fixed form, with two
  differences: when every form is refused and one form's reply was a 550, the
  answer is `not_found` (a fixed default form refused with another 5xx answers
  `upstream_error`); and a name whose default form is refused but another form
  reads is read rather than refused.
  Opt-in `job_status` and `jes_spool_read` require exact targets checked against
  bridge-side JES jobname/owner prefix allowlists (`MCP_JES_JOBNAME_PREFIXES`,
  `MCP_JES_OWNER_PREFIXES`), and `jes_spool_read` verifies both prefix and DD
  scope (`JESMSGLG`/`JESYSMSG` only) via `LIST <JOBID>` before explicit
  `TYPE A` and `RETR`. `job_status` by `job_id` also sends `LIST <JOBID>`
  (a bare `LIST` is bounded by JESENTRYLIMIT), and an unknown job is
  `not_found`. <a id="zos-job-list"></a>A job id is `JOB` and 5 to 7 digits or `J` and 7
  digits (`zos_names.BATCH_JOB_ID`): JES writes a number above 99999, and on
  some systems every number, the second way, so two ids are one job when their
  numbers are equal, and a log is asked for by the id the server listed. `RC=`
  and `ABEND=` with a code, `JCL ERROR`, `SYS FAIL`, `-DUP-` and `-HELD-` are the
  known completions; any other text there is shown after "completion as listed:"
  in a safe character set, at most 40 characters, and is never made a code. The
  job class before it may be blank (this rule and its label are accepted
  2026-12-24): a word is the class when it starts in the
  class column (seven or eight characters after the start of the status) and the
  rest of the row is understood with it. A word that starts further on, also one
  of a single character, is shown as completion. A longer word in the column that
  leaves the row unexplained, such as a lone one after `OUTPUT`, is shown after
  "class or completion as listed:". A list by name and owner opens with a counted line for
  each thing it left out: the server said that its own limit cut the list (before
  the heading, among the rows or in the closing reply), lines that could not be read
  as jobs, and rows of started tasks, TSO sessions and job groups. It then
  states `truncated` in `structuredContent`, so the agent takes it as a part. A
  log that is missing from a file list which the server cut, or which holds a row that
  cannot be read, is `upstream_error`, not `not_found`, whether it was asked for by
  DD name or by spool id. Both JES tools require the JESINTERFACELEVEL=2
  `LIST` header and otherwise fail closed with `jes_unavailable` before any
  `RETR`. <a id="zos-job-filters"></a>The filters (accepted 2026-12-25): z/OS answers a `SITE JESOWNER`,
  `JESJOBNAME` or `JESSTATUS` that its security product refuses with code 200 and keeps the old
  filter. A filter counts as set when the whole reply is `200 SITE command was accepted`, or when
  the reply to `LIST` names all three as asked (`JESOWNER=`, `JESJOBNAME=`, `JESSTATUS=`); one that names
  another value takes it back. A listed job that fits the request is shown in any case; a list by name and owner then has a
  line that names the filters, and `truncated` with `filters_not_set`. With no such job the call is `jes_unavailable`, with a
  message of its own, and never "not found". A job log refused then still counts as one refused name. With the
  filters confirmed, the log of a job that is not listed is `not_found`, or `not_on_spool` where the security product decides; the bridge counts it as
  one refused name there, and a 550 stays `not_readable`. A log that a listed job does not have is `not_found` and counts as no
  refused name, because JES showed the job and nothing more was sent. `250 No tasks found`, or
  a 250 that names the three filters, with no line listed is "No matching jobs.", also when it is the only reply.
- **Member listing and data set attributes (proposed amendment of ADR-0012
  D2, ADR-0003 decision 2 and ADR-0017 D3, pending the maintainer; off):**
  `member_list` is registered only when `MCP_ENABLED_TOOLS` names it
  (`ZOS_READ_ENABLED_TOOLS`, refused without a library list). The agent's
  client lists it among the bridge's closed tools, so a bridge that registers
  it starts the agent as one without it; the agent calls it only while
  `TOOL_RESEARCH_TOOLS` lists it ([tool-directed research](#tool-directed-research)).
  It takes `library`, one exact name equal to an `MCP_LIBRARY_ALLOWLIST`
  entry, and an optional `prefix` of 1 to 8 member characters; any other
  argument, a member, wildcard, quote or symbol is refused with no FTP command.
  The bridge reads the library's own entry (`LIST '<LIB>'`) and lists nothing
  (`not_online`) unless it shows a volume serial, then sends one
  `LIST '<LIB>(<PREFIX>*)'` with the `*` it writes itself. Rows are read by the
  DIR listing headers the z/OS Communications Server IP User's Guide documents
  (text library with statistics, load library), names checked against the
  member grammar and the prefix, then written by the bridge newest changed
  first (members without statistics after, by name; no user id) inside the
  z/OS frame, cut at a row end to `MCP_FTP_MAX_BYTES`, with reading stopped
  after 10,000 directory lines (`zos.max_listing_lines` of [limits.yaml](deploy.md#limits-file)); fixed lines state what is not shown. After the
  entry showed the library on disk, the reply `550 No members found` is a
  complete listing with no rows; any other 550 is `not_found`.
  `structuredContent` holds counts only. `MCP_DATASET_ATTRIBUTES=true`
  (`ZOS_READ_DATASET_ATTRIBUTES`, rendered only when true) makes
  `dataset_read` read the exact name's entry first (`LIST '<DSN>'`) and return
  `recfm`, `lrecl`, `blksize`, `dsorg` and `location` (closed values or
  `unknown`) in `structuredContent`; a data set of undefined record format is
  refused `not_text`, and a library (`PO`, `PO-E`) named without a member
  `is_library` (accepted 2026-12-25), all before any `RETR`; the bridge looks
  at the entry also without the key where the security product decides, and
  where it does not look the reply stays that of the `RETR`. The read fails closed: `RETR`
  is sent only when the whole reply, blank lines aside, is exactly one known
  header and one full row for the exact name with a volume serial; any other
  reply is `not_online`, and a
  failed lookup is that command's own error, with no read. Both sit behind
  `mcp/directory.py`'s `DirectoryBackend` (`list_members`,
  `describe_dataset`), FTP first; `--site-probe --library <LIB> [--prefix <P>]`
  adds the counts-only `zos.member_list` check, and with the key on
  `--site-probe --dataset` adds `zos.dataset_entry` (confirmed on disk or
  not, closed values and reply codes only).
- **Data set names by a pattern (amendment of ADR-0012 D2 accepted 2026-12-24; off):**
  `dataset_list` is registered only when `MCP_ENABLED_TOOLS` names it. Its one argument `pattern` is
  `zos_names.dataset_pattern`: the first qualifier written out, at least one of `*`, `%` or `**` in a later one.
  With lists, a pattern that fits no listed name is `denied` with no FTP command. The bridge sends
  `SITE NOAUTORECALL`, `NOAUTOMOUNT` and `DATASETMODE`, each of which must be confirmed (else `upstream_error`, a fixed
  log line and no list), then one `LIST` of the quoted pattern. It reads at most `zos.max_listing_lines` lines and
  as long as a job log's stream may take. It keeps the rows whose name fits the pattern by its own rule, hides
  and counts names that no list entry admits, and writes each as name, kind and `on disk`, `not on disk` or `not confirmed on
  disk`, sorted by name. `structuredContent` holds counts and the cap (`line_cap`, `time_cap`, `byte_cap`), never a
  name. A 550 is `not_found`, or `not_readable` where the security product decides, and counts there as one refused name.
- **Lines of a data set (amendment of ADR-0012 D2 accepted 2026-12-24; off):**
  `dataset_lines` (`mcp/dataset_lines.py`) is registered only when `MCP_ENABLED_TOOLS` names it. It takes `dataset` with `find`,
  `from_line` or both (`zos_lines.lines_wanted`), and applies `dataset_read`'s own checks first: the lists or the security product,
  the refused-name limits, and the look at the entry where a read looks (`bridge.entry_for_read`). Then one `RETR` in TYPE A with a read's
  settings, looked through while it arrives, for at most `zos.max_log_scan_bytes` and as long as a job log's stream may take. Text is
  held in blocks of 512 KiB with 64 KiB before and after, so memory does not grow with the data set. A block is searched as it came and
  screened only when it may hold a match; what is counted and shown is the screened line, so a hidden value is not found and cannot be
  guessed. Where the lines before a block's margin are gone, a line whose secret may have begun there is hidden. A line over 1,000
  characters is cut around its match with a mark. A transfer that is not needed to its end is stopped by closing both connections, with no
  `ABOR`: the session ends, its slot is free, and it is no failed logon. `structuredContent` holds line numbers, counts and the cap
  (`byte_cap`, `time_cap`, `row_cap`, `not_judged`), never a text. A text with a character that `MCP_FTP_ENCODING` does not hold is
  `not_in_code_page` before any session. No absence is claimed where it cannot be judged (`not_judged`): replacement characters in the
  lines, or a text not found that is right-to-left or holds a character that the reason names: `the characters ! | ¢ [ ] ^ and ¬ may arrive from z/OS as other ones`. Sequence numbers in columns 73 to 80 are part of the line, as in a read.
- **Bridge transport, auth, screening & reliability:**
  `MCP_FTP_TRANSPORT_MODE` pins either verified FTPS (`ftps`, default: CA bundle
  `MCP_FTP_CA_FILE`, `CERT_REQUIRED`, hostname check, `PROT P`, zero downgrade
  fallback) or owner-accepted plain FTP (`plain` + `MCP_FTP_PLAIN_ACCEPTED=true`);
  `--probe` runs a logon-free `AUTH TLS` connectivity probe without credentials;
  `--site-probe` runs the read-only ADR-0012 D8 site probe with one logon and
  prints a text-free JSON-lines receipt (`mcp/site_probe.py`, ADR-0012 D8(c)).
  With `MCP_ZOS_BACKEND=zosmf` (accepted 2026-12-25) the bridge reads over z/OSMF instead
  (`mcp/zosmf_backend.py`, `MCP_ZOSMF_HOST`, `_PORT`, `_CA_FILE`, `_CODE_PAGE`; [guide](deploy.md#zosmf)): always
  verified TLS, one logon for all calls under the same breaker and count, and "z/OS" for "FTP" in its messages. The policy above it is the same code. With `MCP_JOBS` the
  [jobs](#zos-jobs) go the same way (proposed 2026-12-25).
  Every session sets explicit passive mode (`ftp.set_pasv(True)`). HTTP mode
  offloads blocking FTP I/O via `asyncio.to_thread`, enforces bearer caller auth
  (`MCP_BRIDGE_AUTH_TOKEN`, except `GET /healthz` and `GET /readyz`), and stops logons after a
  refused one (`logon_failed`): one logon is under way at a time however many calls arrive at once,
  and after a refusal later callers are refused without contacting the server until an operator acts
  ([a new pod or `POST /admin/reset-logon-breaker`](deploy.md#zos-logon-stop)); time never starts them
  again, and `GET /readyz` answers 503 meanwhile. Each logon is counted before it is sent and the count cleared by
  a good one; two in a row without a recorded answer, or a count that cannot be written, stop them too. Only session setup is bounded, reads
  run concurrently. `MCP_FTP_MAX_SESSIONS` (site key `ZOS_FTP_MAX_SESSIONS`;
  unset or 0: no limit and nothing changes) caps the FTP sessions the HTTP
  bridge process has open at once (`bridge.SessionCap`): a call takes a slot
  after the policy check and before its connection is opened and gives it back
  once `QUIT` was tried and the socket is closed; with no slot it waits, in
  the order calls reach the cap, until `MCP_FTP_TIMEOUT_S` after its request
  arrived (the logon slot's wait takes what is left of that deadline), then
  answers `timeout` and opens nothing; a waiting call whose HTTP client
  disconnected is woken and opens nothing either. It bounds the connections
  the bridge holds open, not what a stalled FTP server still counts as logged
  on after the bridge closed its side; stdio mode serves one call at a time
  and is not counted ([deploy](deploy.md#zos-session-cap)). Every tool call
  runs under one total deadline from its arrival, `MCP_FTP_CALL_TIMEOUT_S`
  (the chart's copy of the agent's `ZOWE_MCP_TIMEOUT_S`, 15 s by default;
  unset, as in a bridge started by hand, no total deadline):
  when it passes, `bridge.CallDeadline` shuts down the session's sockets, the
  session is closed and the call answers `timeout`, however the FTP waits
  inside it restarted, except that the reply to a `PASS` already sent is read
  up to one FTP timeout past it so the logon breaker counts a refusal, and a
  read's name form is learned when its `RETR` is accepted
  ([deploy](deploy.md#zos-call-deadline)). The session's
  `close()` always closes the control connection after `QUIT`, answered or
  not, within `ftp_backend.QUIT_WAIT_S` (1 s), and a result complete before it stands. A read stopped at a cap
  sends `ABOR` under the same bound; without an answer the connection is closed with no `QUIT`, and the cut result
  stands, marked as cut. `dataset_read` and `job_status` output is capped at
  `MCP_FTP_MAX_BYTES` with a truncation suffix. `jes_spool_read` keeps the
  start and end of a job log instead: a file whose screened and neutralized text fits the cap
  less 1 KiB returns whole, a longer one keeps its first quarter and last three
  quarters around an `[... z/OS bridge omitted about N bytes ...]` marker
  (forged lookalikes in the data, the observation delimiters' included, are
  neutralized in each part before it is measured and trimmed), the framed result fits
  `MCP_FTP_MAX_BYTES` (keep `ZOWE_MCP_MAX_BYTES` at least that large, or the
  agent's head-only cap drops the tail), and the BEGIN header and `structuredContent`
  (`truncated`, `window` `full|head_tail|head_only`, `total_bytes`,
  approximate `omitted_bytes`, `stream_complete`) carry the window facts.
  `MCP_FTP_SPOOL_STREAM_MAX_BYTES` (default 16 MiB, at least the cap) and
  `MCP_FTP_SPOOL_STREAM_MAX_S` (8.0 at the default call timeout and the same
  share, 8/15, of a longer one; must stay below it) stop a longer stream, which closes the
  connection without `ABOR` and returns the head with a stop marker; a
  `LIST` BYTE-COUNT above that ceiling reads the head only. Text reads send
  `SITE NOTRAILINGBLANKS` and `SITE SBSENDEOL=CRLF` before `TYPE A`; an
  unconfirmed reply proceeds and is logged by reply code only (ADR-0012 D6,
  D8(d)). Text reads stay in `TYPE A`
  end to end (the server translates EBCDIC); `MCP_FTP_ENCODING` is the code
  page of the server's ASCII output (default `latin-1`, because z/OS FTP usually sends
  ISO8859-1 and bytes above 0x7F such as `¬` or `¢` are invalid UTF-8; set `utf-8` only if the site
  configures UTF-8 output), not the dataset's EBCDIC page. The bridge strips control/bidi characters, and
  redacts PEM private keys (also one cut open by the byte cap), RACF/TSO/JCL password and passphrase operands
  (`PASSWORD(...)`, `PHRASE('...')`, `PW`/`PASS`/`PWD`, the `NEW*`
  forms, `KEYMASKED`/`KEYENCRYPTED`/`SESSKEY`; any case, quoted or bare,
  also when the byte cap cuts them open), TSO `LOGON user/password`, `=`/`:`
  password, secret and token assignments, `password <value>` and
  Bearer/Basic credentials, then wraps outputs in untrusted observation
  delimiters. Logon secrets that batch input writes without such a keyword are recognised by
  where they stand (`mcp/logon_screen.py`): the input of a step that runs the FTP client, a
  block of lines followed by FTP subcommands, NETRC entries, Connect:Direct node ids, Teradata
  `LOGON`, SQL `CONNECT`, user information in a URL, and the password options of `curl`, the
  LDAP utilities and `sshpass`. Inside a recognised logon an unsure word is redacted, so a user
  id, a port or a sequence number can go with the secret; the lines around it stay readable. At a
  byte-cap cut or a job-log gap the lines that would show a logon can be missing, so less is
  needed to recognise one there. The values of a password operand are read up to its closing
  bracket: a pair of old and new value, and up to five further cards where the statement is
  continued. The list of kinds is closed. Not recognised: the sign-on commands of other
  subsystems and products, abbreviated keywords, a keyword broken over two cards, a lone logon
  with nothing around it that shows one, a secret built by a program or a CLIST, and a secret kept in a site's own format.
  `HttpZoweMCP` maps `isError` responses to fixed messages and stable codes only
  (never echoing upstream text).
- **Feedback suppression (ADR-0012 Option 7A):** `_record_feedback` in
  `agent/app.py` suppresses recording whenever the turn read a source
  (`_feedback_suppressed`), any message in chat history carries `ZOS_OBSERVATION_MARKER`
  (`[z/OS observation]`), or the finalized answer carries that marker, while
  normal manual-only turns continue recording when `FEEDBACK_ENABLED=true`.
  A turn that planned a read sets `feedback_suppressed` whatever its outcome.
  Such a turn, and a follow-up in a chat whose history carries the marker,
  report `feedback_suppressed: true` in the final frame (only for a request
  that may read, below; any other request gets the reads-off frame, and the
  marker-history suppression itself still applies), and the docs Pipe
  then omits its `Answer reference:` line (the feedback store refuses a
  rating for an id it holds no record of). All of this holds while
  `FEEDBACK_LIVE_AND_FAILED_ENABLED` is off; with it on these turns are recorded as
  [live turns](#live-and-failed-turns).
- **Docs-path read (ADR-0012 D1, D6).** Owner:
  `live_state.observe_docs_question`, called only by
  `/v1/chat*` (`_attach_zos_observation`).
  - *Who may read (ADR-0012 D3(e)):* only a user of a group in `ZOS_TOOL_GROUPS`
    ([which live tools](#tool-groups)), in addition to what follows. The agent has no login, so with
    reads on a request may plan the ordinary Docs read (live or dry run)
    only when it carries exactly one `X-Zos-Pipe-Secret` equal to `zowe_mcp_pipe_secret`
    (`ZOWE_MCP_PIPE_SECRET`, the docs Pipe's secret from an operator Secret
    both pods reference) and exactly one well-formed `X-Zos-Audit-Tag`.
    Owner: `live_state.entry_tag` (`zos_read`), asked once, at entry. The compare
    is `hmac.compare_digest` over the SHA-256 digests of both values. The
    configured value counts only when it is at least 32 of A-Z a-z 0-9 _ -
    after stripping surrounding whitespace; otherwise no request makes the
    ordinary Docs read (a read in an admitted tool-research turn is admitted
    by the mode's own secret, ADR-0017 D4) (no
    log line says so; render and deploy refuse that configuration). The
    tag's value is never compared or trusted: any well-formed tag works and
    it still authorizes nothing, but a request without one never reads, so
    no read is unattributed. Every other request (missing, wrong, empty,
    non-ASCII, oversized or duplicated secret; missing, malformed or
    duplicated tag) takes the reads-off path byte for byte: the same prompt,
    response headers and body, log lines and spans, no `zos_observation` or
    `feedback_suppressed` field and no history notice, so a caller never
    learns that a read was possible. The secret gates reads only: the answer
    itself, retrieval and every other route ignore it.
  - *Plan:* deterministic, from the user's own text for this turn only (never
    history, Splunk context, the condensed or image-read search text, or
    excerpts), and only when retrieval returned excerpts. The candidate is a
    whole whitespace-delimited token (`live_state._docs_target`), less only
    the sentence punctuation around it: leading `( [ { "` or a backtick; trailing
    `. , ; : ? ! "` or a backtick, and a closing bracket the token never opened. Of a
    token of a pasted DD statement it is the value of `DSN=` or `DSNAME=`, whole up to its comma:
    what follows a closing quote belongs to it. It is the
    target only when the whole of it is an ASCII dataset or member name
    (qualifiers `[A-Z#$@][A-Z0-9#$@-]{0,7}`, name at most 44 characters,
    member `[A-Z#$@][A-Z0-9#$@]{0,7}`): bare in upper case with three
    qualifiers or a member, or inside one pair of single quotes in any ASCII
    case (sent in ASCII upper case) with two or more qualifiers. The bridge
    argument, the citation line, `zos_observation.target` and the audit line
    carry that exact string. A token that carries such a name but is not one
    (a relative GDG or wildcard form, `%`, an over-long member or qualifier,
    a stray quote or bracket, a JCL symbol, any non-ASCII character but [Hebrew
    written onto it](retrieval.md#names-in-hebrew)) makes no call: the
    turn reads `denied` (`invalid_request`) and the stem is never read. So does a name
    with its relative generation written apart (`NAME (-1)`, `NAME (0)`), shown as
    `NAME(-1)`; a generation told in words ("the previous generation of NAME") is not
    recognised, and the read names the data set it read. The
    first name or refused token in the text decides. No such token, a trap
    query or no excerpts: no call, no notice, an ordinary manuals turn. Job
    ids and USS paths plan nothing. The bridge owns the allowlist; the agent
    holds no copy.
  - *Observation:* exact `target`, `acquired_at` (agent clock when the bridge
    replied; null when no call was made), `observed_at` (null: FTP gives
    none), `outcome`, a stable `code` for every outcome other than
    `complete`, `truncated` and a byte count, returned as `zos_observation`
    in the JSON body, the SSE `final` and the chat finish chunk.
  - *Outcomes:* `complete`; `truncated` (`byte_cap`: the bridge's cap,
    `zowe_mcp_max_bytes`, or the prompt share below); `not_found`; `denied`
    (`denied`, `invalid_request`, `not_text`); `dry_run`; `unavailable` (`timeout`,
    `logon_failed`, `tls_error`, `jes_unavailable`, `not_online`, `not_configured`,
    `unauthorized`, `tool_error`, `upstream_error`, and any unknown code as
    `upstream_error`); `no_target` (`is_library`: a library was named without a member). `not_text`,
    `not_online` and `is_library` come only from a bridge that looks at the entry first
    (`MCP_DATASET_ATTRIBUTES` on, or no list of data sets). `partial` is not produced by a
    single planned read.
    <a id="source-result"></a>The words are one closed type for the z/OS,
    Splunk, GitLab and manuals-search results (`source_result.Outcome`): a
    result with any other word, a cut without the code of what cut it, or a
    call without an answer and without a code cannot be built. A code the
    agent does not know, or one that is no word, is `upstream_error`, and a cut a
    bridge or gateway states in words the agent does not know is a cut.
  - *Completeness:* `shortfall` states why a result does not support "none",
    "all" or a count, None when it is the whole of what was asked: cut at a row,
    byte or time limit or to fit the prompt; timed out, busy, refused, not found,
    failed or not made; late data or no proof (a Splunk search inside its
    data's lag, one that counts indexed fields only, one over data set use, or a
    site with no step end or where that could not be checked); held back (a member listing with unreadable directory lines: it reads
    `complete`, and its ledger line ends with `live_state.LISTING_UNREAD`; a data set list with unreadable
    lines or with names the bridge's lists do not permit). A z/OS
    or GitLab job log its bridge or gateway shortened is `truncated`. The models are told in fixed words
    ([ADR-0017](adr/0017-tool-directed-research.md) S19): rule 4 of each source's
    protocol for a cut read, a sentence of the planning prompt, and the
    `job_status` and `manuals_search` tool lines. The word `shortfall` itself is in no
    prompt, answer or log.
  - *Reads that brought nothing:* on every turn, with tool research or without, a
    read without an answer (not found, refused, busy, timed out, failed, dry run)
    is stated to the answer model after the observation blocks, before the
    question (`source_result.nothing_read`): one entry with the ledger's own line
    for each, so the model is told no more than the user reads, then what they do not show. It passes
    `neutralize_frames`, is priced with the fixed content before the
    observations' share, and is absent when every read was answered.
    The fixed lines of a search without rows are never cut to that share, and a listing's closing
    lines only together with a member row: `truncated` would say that more exist. A follow-up
    search of the manuals is not in it.
  - *Prompt:* a read that returned text adds the z/OS Observation Protocol to
    the system prompt and one context block before the question: a header
    with target, `acquired_at` and outcome, then the text between
    `--- BEGIN/END UNTRUSTED Z/OS OBSERVATION ---` lines. The agent owns that
    frame: it drops the bridge's delimiter lines, drops control and bidi
    characters again (redaction stays the bridge's `screen_zos_text`; the
    answer core does not import the bridge), neutralizes delimiter and
    excerpt-tag lookalikes, names only the planned target and always closes
    the frame. The block gets at most `ZOS_WINDOW_SHARE` (a quarter;
    `reads.window_share` of [limits.yaml](deploy.md#limits-file)) of the
    window left by the fixed content and the previous turn, priced at the
    estimator's upper bound; a longer text is cut at a line end with a
    visible marker and reads `truncated`. Every other outcome adds no
    protocol and no block, only the entry above.
  - *Answer:* the agent, not the model, writes the first line of the answer
    (the first stream token). With text in the prompt it is the distinct
    citation, `[z/OS observation] <target>: read from z/OS, acquired_at <t>,
    outcome: <outcome>.`; otherwise `z/OS read of <target> not used ...,
    outcome: <outcome> (<code>): <fixed text>. This answer uses the manuals
    only.`, without the marker. A follow-up in a marked chat, its no-evidence answer included, opens with a
    fixed marker line, so the chat stays marked when its first turns are
    trimmed. The model is told never to cite the observation; a marker line
    it writes under `Citations:` is dropped by citation validation, and
    `citations` holds manual cites only.
  - *Limits and audit:* one call per turn, `zowe_mcp_timeout_s`, no retry beyond
    the connect phase, whose attempts share that time, no polling, no cache (every asking turn is a new read). `zowe_mcp_dry_run`
    plans, logs and states `dry_run` without calling. The `live_fetch` log
    line carries request id, route, tool, target name, code, byte count and
    the caller's `X-Zos-Audit-Tag` (64 lower-case hex; the docs Pipe's keyed
    HMAC, ADR-0012 D3(d); [construction](#openwebui-docs-pipe)), which every
    read now has (above). It authorizes nothing. Logs and spans never carry
    source text, the read secret or whether a request presented it.
  - *Tool-directed research (ADR-0017):* on an opted-in turn this read is step 0
    of the [bounded loop](#tool-directed-research), which may add model-named
    reads through the same grammar, bridge and audit line; that section owns
    the loop, the ledger and the `observations` list. The mode is entered with
    a secret of its own, sent in this read's header pair, and that secret
    admits a read made in the mode: such a turn reads while z/OS reads are on
    and `dataset_read` is listed, and this read's secret is not asked for.
    "Who may read" above is unchanged for every request without the field.
  - *Not yet built (each blocks enabling reads at a site):* the D8 dry run.
- **Gate:** enabling needs the named investigation, written source-owner and
  site-security approvals, `EgressIP` RACF terminal-alias binding, and phased
  validation (ADR-0012 D8).
