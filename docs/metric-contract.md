# Metric and trace contract map (backend-independent)

The names that dashboards, alerts and queries may rely on: metric series, trace spans, their labels, and the fields of the answer
evaluation. Series are defined in `agent/metrics.py`; what is collected and how long it is kept is in [observability](observability.md).

## Prometheus exposition (`GET /metrics`, opt-in via `metrics_enabled`)

| Series | Labels | Counts or measures |
|---|---|---|
| `rag_requests_total` | `endpoint`, `query_class`, `outcome`, `verification_state` | finished requests |
| `rag_request_duration_seconds` | the same four | time of a request, buckets up to 300 s |
| `rag_retrieval_hits` | `endpoint`, `query_class` | passages found, buckets up to 40 |
| `rag_llm_ttft_milliseconds` | `model` | time to the first word of the answer model, buckets up to 60,000 |
| `rag_admission_inflight`, `rag_admission_wait_seconds` | `endpoint` | requests that hold a slot; the wait of those that queued |
| `rag_admission_rejected_total` | `endpoint`, `reason` (`queue_full`, `queue_timeout`) | requests turned away at the limit |
| `rag_feedback_ratings_total` | `rating`, `reason`, `endpoint`, `verification_state` | submitted ratings, changes of a rating included |
| `rag_feedback_records_total` | `outcome` (`recorded`, `duplicate`, `dropped`, `failed`, `unstated`) | answers sent to the feedback store |
| `rag_zos_calls_total` | `connector`, `outcome` | z/OS calls, only with a [systems file](deploy.md#systems-file) |
| `rag_settings_info` | `settings_digest` | always 1: names the running configuration |

- `endpoint` is `search`, `evidence`, `sources`, `answer` or `chat`; other paths are not counted.
- `outcome` is `ok` or an [error code](agent.md#2-error-contract). Two answered cases have a word of their own, with HTTP 200:
  [`word_search_only`](agent.md#word-search-only) and [`rerank_failed`](agent.md#rerank-failed). A request that is both counts as the
  first.
- `verification_state` is one of the four [answer states](agent.md#answer-contract), or empty where there is none. Match on a value, not on
  the presence of the label.
- Hits and first-word time are recorded only where they were measured: a missing value is not zero. A chat turn with 0 hits is either a
  refusal for lack of evidence or an answer from tool results alone; `verification_state` tells them apart.
- `settings_digest` ([meaning](agent.md#settings-digest)) joins the request series by `instance` (query M7). The bundled OpenObserve calls
  that label `service_instance_id` and answers HTTP 400 to the other name when there are several pods.
- Do not join ratings that way: the pod that takes a rating may run a later configuration than the one that answered. The feedback
  report splits them correctly.
- No series carries question text, headings, document ids, keys or a `request_id`.

<a id="answer-measurement-groups"></a>
## Answer measurement groups

Fields of the answer evaluation's report ([protocol](eval.md#measurement-protocol)): counts, times and ids, no text. A distribution is p50
and p95 by nearest rank with its own `n`; a row without the value is left out, not counted as zero.

**Independent of the hardware** (`metrics.measurement.hardware_independent`). Only these may decide on quality or limits. Token counts come
from the served model's own tokenizer: compare them within one model.

| Value | Meaning |
|---|---|
| `pass_rate_by_class` | share of judged rows that passed, for each `query_class` |
| `truncation` | share of model answers that ended for another reason than `stop`; null when no reason is known |
| `generation_incomplete` | share of judged rows with that [state](agent.md#answer-contract); it also counts finished answers without a usable text |
| `tokens.prompt_tokens`, `.completion_tokens`, `.reasoning_tokens` | as the endpoint reports them; completion includes reasoning. `reasoning_split_rows` 0 means that it reports no split |

**Dependent on the hardware** (`metrics.measurement.hardware_dependent`). They describe one host and gateway and decide nothing.

| Value | Meaning |
|---|---|
| `ttft_ms` | start of the model call to the first visible word, reasoning included; without `--stream` only when `LLM_STREAM` is on |
| `client_first_token_ms` | start of the request to the first word at the client; `--stream` only |
| `llm_ms` | the whole model call as the agent saw it; without `--stream` only |
| `elapsed_ms` | start of the request to the complete answer |
| `decode_tps` | visible tokens per second after the first word; null when a part is unknown, too high when the endpoint reports no reasoning split |

## Trace contract (OpenObserve service `rosetta-agent`)

Tags are counts, ids and fixed words, never text. A stage has its span only when it ran.

| Span | Tags to use |
|---|---|
| `v1.search`, `v1.answer`, `v1.chat` | `http.request_id`, `rag.query_kind`, `rag.hits`, `rag.stream`, `rag.evidence`, `rag.citations`, `rag.has_script`, `rag.verification_state`, `rag.model_id`, `rag.settings_digest`, `rag.turn_*`, `rag.stream_aborted`, `rag.request_aborted` |
| `v1.evidence`, `v1.sources`, `v1.where_used` | `http.request_id`; where-used also `rag.where_used.chunks` and `rag.where_used.cut` |
| `retrieve.search` | `rag.query_kind`, `rag.split_mode`, `rag.hits`, `rag.rerank_active`; its parts are `retrieve.embed`, `.prefetch`, `.rrf`, `.diversify`, `.rerank` |
| `retrieve.identifier_lookup` | `rag.limit`, `rag.hits`; one for each exact lookup |
| `answer.select`, `.expand`, `.near`, `.document_front`, `.read_whole` | the time of the stage; its result stands on the root span (below) |
| `prompt.build` | `rag.query_complexity`, `rag.reasoning_effort`, `rag.max_context_chars` |
| `llm.chat` | `llm.model`, `llm.ttft_ms`, `llm.finish_reason`, `llm.prompt_tokens`, `.completion_tokens`, `.reasoning_tokens`, `.total_tokens` |
| `model.call`, `tool.call` | one for each call of a turn, planning included: [turn record](agent.md#turn-record) |
| `answer.research_round` | `rag.research_round`, `rag.research_hits`, `rag.research_new_hits` |
| `answer.tool_step` | `rag.tool_step` (its number) and `rag.tool_step_*`: `action`, `source`, `outcome`, `hits`, `new_hits`, `reads`, `refused`, `refusals`, and for [members read together](agent.md#members-together) `members`, `follow_stop` |
| `chat.image_read` | `rag.image_count` |

The root span of a turn also carries the results of the features that ran in it, each with its own prefix:

| Prefix | Feature |
|---|---|
| `rag.followup_mode` | how a follow-up was searched: `literal` or `anchored` |
| `rag.identifier_lookup_*`, `rag.not_filed*` | exact lookups; names [proved absent](agent.md#not-filed) |
| `rag.select_*`, `rag.expand_*`, `rag.near_*`, `rag.document_front_*` | [selection](agent.md#candidate-selection), [neighbours](agent.md#neighbour-expansion), near passages, first page: `mode`, `reason` when it did not run, counts |
| `rag.read_whole_*` | [documents read whole](agent.md#read-whole): `mode` (`read`, `fallback`), `reason`; counts `found`, `packed`, `chunks`, `too_long`, `unread`, `missing`, and parts of these: `not_tried`, `unordered`, `incomplete`, `unresolved` |
| `rag.image_*` | pictures of a chat turn: `count`, `read_ms`, `read_failed` |
| `rag.research_*` | research mode: `mode` (`searched`, `planned`, `bypass`), `rounds`, `searches`, `stop_reason` |
| `rag.tool_research_*` | tool research: `steps`, `calls`, `searches`, `refused`, `first_read`, `notes`, `notes_dropped`, `stop_reason` |
| `rag.investigation_round`, `rag.investigation` | number of the round and the verdict's word in an [investigation](agent.md#investigation) |

`stop_reason` is one word of a closed list, for example `model_done`, `step_limit` or `plan_timeout`
(`ResearchStopReason`, `ToolStopReason` in the code).

## Error-attribution split (verified)

Begin with the metric (`outcome!="ok"`); a trace exists only for the second and third row.

| Failure | Trace | Metric |
|---|---|---|
| a body that validation refuses (422) before the handler | none | `rag_requests_total{outcome="invalid_request"}` |
| a refusal in the handler (4xx) | the root span has no error status | the refusal's code as `outcome` |
| a server error (5xx) | the root span has the status ERROR | the error's code as `outcome` |

A streamed chat turn that fails is **HTTP 200** on the wire and in the access log; its error frame, `outcome`, span status and log line say
what an ordinary error would. Never alert on the HTTP status of a stream.

## Join keys

- `request_id` stands in the response, in every log line and as `http.request_id` on the root span; one id leads to one trace.
- Metrics have no `request_id` and no exemplars. From a metric to a trace go by time and `endpoint`.

## Boundary: gateway spans are not ours

A trace also holds spans of the model gateway. The platform owns the production gateway and what its spans contain, so filter every query
on `service_name = 'rosetta-agent'` and depend on none of its fields.

## Shipped queries

[M1 to M7](../observability/queries/request-investigation.promql) in PromQL: rate, error share, latency, hits, first word, answer states
and outcomes by configuration. They match the series but have not run in a Prometheus yet. For OpenObserve's trace search
(`type=traces`, stream `default`):

- J1, trace by request: `SELECT * FROM "default" WHERE http_request_id = '<id>'`, then
  `SELECT _timestamp, operation_name, span_status, duration FROM "default" WHERE trace_id = '<trace id>'` for the tree
- J2, slow answers (`duration` in microseconds):
  `SELECT trace_id, duration FROM "default" WHERE operation_name = 'v1.answer' AND duration > 500000 ORDER BY duration DESC LIMIT 5`
- J3, server errors: `SELECT trace_id FROM "default" WHERE span_status = 'ERROR' LIMIT 5`
