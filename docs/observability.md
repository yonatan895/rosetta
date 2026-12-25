# Observability and data boundaries

Contract owner for what the system collects, where each signal lives, how
long it is kept and how it is analyzed. Decisions:
[ADR-0002](adr/0002-otel-backend-posture.md) (sampling and exemplar rules still
apply),
[ADR-0006](adr/0006-openobserve-traces-metrics-backend.md) (OpenObserve OSS, the
only trace backend) and
[ADR-0005](adr/0005-answer-feedback-data-boundary.md) (content only in the
feedback store). Maintainer decisions of 2026-10-17 unless noted.

## Data tiers

| Tier | Signals and store | Content | Retention | Used for |
|---|---|---|---|---|
| 1. Operational telemetry | `/metrics` (Prometheus exposition); OTLP traces; sanitized JSON logs on stdout | **Never** question, answer or excerpt text | Traces and metrics in OpenObserve 14 days (`OPENOBSERVE_RETENTION_DAYS`, [retention](#openobserve-retention)); logs per the platform's Splunk policy | Latency, failures, root-cause analysis |
| 2. Quality records | Answer-feedback store (SQLite, protected PVC) | **The only runtime home** of question and answer text, plus ratings and comments. Each record carries its own telemetry snapshot, so quality analysis outlives trace expiry | 180 days, explicit purge; [live and failed turns](agent.md#live-and-failed-turns), kept only by key, 90 days at most | Rated-answer analysis |
| 3. Evaluation | Private golden sets and eval reports (outside git) | Manual-derived text | Manual | [Eval](eval.md) metrics; adjudicated `bad` ratings feed it |

**Join key.** `request_id`, the agent's server-minted 12-hex id, is the only
link between tiers. Within trace and log retention, a rated answer leads to its
trace and logs.

**Never.** Question, answer, excerpt or comment text in tier 1. That rules out
putting it into a ClickHouse-backed telemetry store "for analysis", because it
would widen access to manual text beyond the protected feedback volume.

## Display and analysis

- **Rating metrics:** `rag.feedback.ratings` (accepted submissions, re-ratings
  included, by rating, reason, endpoint and verification state; the store is the
  authority on rated answers) and `rag.feedback.records` (recorded, duplicate, dropped,
  failed, [unstated](agent.md#temporary-chats)) on the existing `/metrics`. Bounded labels only, never ids or text.
  Shown beside the request, latency and admission panels.
- **Purge metrics (feedback service `/metrics`):** the service schedules
  its own retention purge and exports `rag_feedback_purge_total{outcome}`
  (`truncated`, `deferred`, `error`), `rag_feedback_purge_last_success_timestamp_seconds`
  and `rag_feedback_purged_rows_total{kind}` (bearer-protected, 404 unless
  `METRICS_ENABLED`). Only `truncated` is success. The gauge is 0 until the first
  success after a start. No text, ids or request labels.
  The chart ServiceMonitor `rag-feedback` (with `metrics.enabled`, same decision
  as the agent's) scrapes with the service bearer token from the operator Secret.
- <a id="purge-alerts"></a>**Purge alerts on the platform's monitoring** (platform-owned, not shipped; they need that ServiceMonitor). Three
  rules on current values only, so a short history is enough:
  - The service cannot be read, with `for: 15m`: `absent(up{job="rag-feedback"} == 1)`. Add `namespace` to the
    selector if the rule sees more than one.
  - No purge has worked since the pod started:
    `rag_feedback_purge_last_success_timestamp_seconds == 0 and time() - process_start_time_seconds > 2 * 3600`.
    A failed first purge is tried again within 22 minutes and then every hour; the two hours leave room for one hourly try.
  - The daily purge no longer works:
    `rag_feedback_purge_last_success_timestamp_seconds > 0 and time() - rag_feedback_purge_last_success_timestamp_seconds > 26 * 3600`.

  When a failing pod restarts every day, the second rule is quiet for two hours after each restart and then fires again. These rules
  do not find a purge that keeps failing in a pod that restarts more often than every two hours: only the panel below shows that. The
  first rule also fires when the service or its metrics are switched off on purpose: remove the rules then.
- **Purge metrics in the bundled OpenObserve:** with the bundled collector on, it reads the same
  `/metrics` every 60 s, with that token from a mounted file, and the
  [dashboard](#model-performance-dashboard) shows the hours since the last purge that worked, also through restarts of the pod and
  while a service that was read before is down. A service that was never read leaves the panel empty. OpenObserve cannot
  send an alert to anyone, because its NetworkPolicy denies all egress: look at the panel, or use the rules above.
  Do not use the panel's query as a rule on the platform's monitoring: it selects by `service_name`, a label that only OpenObserve
  has, and looks back 14 days, which the platform need not keep. Its `max` and `min` are needed: OpenObserve
  stores the collector's version as a label, so after an upgrade of the collector the older series would count on alone.
- **Periodic analysis report**, from an export file of the
  feedback store (`feedback:report`; [agent.md](agent.md#answer-feedback)): counts, bounded
  labels, one group per [settings digest](agent.md#settings-digest), failure clusters and the
  `request_id`s of bad ratings as trace links. No
  text and no LLM; it never produces golden or release cases. The report
  is counts only, but the export it reads is protected content: delete it afterwards.
- **Deferred:** an admin UI over the feedback store, until the report proves
  insufficient.

<a id="model-performance-dashboard"></a>
## Dashboard "Model performance"

With the bundled OpenObserve on, `airgap:deploy` loads one dashboard into it after the rollout:
`scripts/dashboards/model_performance.json`, nine panels over the agent's spans. They show, per model,
speed, failures, tokens and how full the window is; per model and
[settings digest](agent.md#settings-digest), the citation check of the answers; the time and result of
each tool; and the request ids of the failed and the slowest turns. With `FEEDBACK_ENABLED` and `METRICS_ENABLED` both `true`, one more
panel at the end shows the hours since the clean-up of saved questions and answers last worked: up to about 25 is normal, above 48 old
ones may still be stored. The reason is in `oc -n "$NAMESPACE" logs statefulset/rag-feedback`, lines with `feedback_purge`. The dashboard
holds numbers, ids and closed words, as tier 1 does. Reading: port-forward to OpenObserve, sign in, Dashboards, folder `default`, period 14 days.

- **Your edits to this dashboard do not last.** The next deploy replaces it with the release's file.
  Duplicate it under another title and change the copy: a deploy touches only the dashboard whose title
  is exactly `Model performance`. You may move that one to another folder; it stays there.
- **By hand:** `sh scripts/airgap/dashboard.sh` from the release's checkout does what the deploy does. It
  can be repeated: the dashboard is replaced in place and keeps its links. With two dashboards of that title it
  changes nothing and says so; delete or rename one.
- **A failed load never fails the deploy.** It prints one `WARNING` line with the reason and that command. A call
  that hangs is stopped on the deploy host (each read of the Secret after 30 seconds, the load after 90) and counts as failed.
- **How:** `scripts/load_dashboard.py` runs in an agent pod (`oc exec`), which already reaches
  OpenObserve, so there is no Route, port-forward or policy change. The credentials go from Secret
  `openobserve-credentials` to its stdin, never on a command line or in a message.
- **Empty or failing panels:** OpenObserve refuses a query on a column that no span has had yet and shows
  `Search stream not found` or `Search field not found`; the page's first panel says so. On a new
  installation the panels work after the first answered turn. After an upgrade, the panels by
  settings, of tokens, of the window and of the turns to open start with the first turn of the new release: older spans do not
  have those values.
- The first word's time counts streamed answers only. State-of-play drafts count as drafts in the
  citation panel. Below about 30 turns a difference between two models says nothing.

<a id="openobserve-retention"></a>
## Retention in OpenObserve

`OPENOBSERVE_RETENTION_DAYS` (default 14, 3 to 3650; chart value `openobserve.retentionDays`) sets
`ZO_COMPACT_DATA_RETENTION_DAYS`. OpenObserve then deletes, for good, every whole day of traces and
metrics older than that. It looks once an hour, so data that is already too old when the setting first
applies goes within about the first hour; the space is free about two hours later. Each deploy prints the
days in force. A stream
whose own retention was set in the console keeps that one. Without the setting OpenObserve keeps data for 3650 days. It does
not start with 1 or 2, and 0 would switch deletion off, so neither is accepted. To keep more, set the key
**before** the deploy, and watch the volume ([headroom](deploy.md#trace-backend)): a full one drops records silently.

## Inbound trace context

`tracing.parent_context` extracts the caller's W3C `traceparent` and
`tracestate` on every agent and MCP HTTP request, whether or not tracing is
enabled. A `tracestate` longer than 512 characters (repeated headers combined,
names matched case-insensitively) is discarded before the SDK parses it, whose
parser is quadratic on whitespace runs (GHSA-xcq7-p3pf-p88h). `traceparent` is
kept, so the trace still joins the caller's; shorter values propagate
unchanged. Since OpenTelemetry 1.45.2 (GHSA-mf5v-w3w3-f6cg) the SDK
itself ignores a `traceparent` longer than 512 characters, so such a request
starts a new root trace and the SDK logs one fixed warning line. Header
contents are never logged.

The 1.45.2 SDK also applies a default limit of 2000 label combinations per
metric; further combinations are folded into one overflow series. The agent's
labels are fixed vocabularies (`agent/metrics.py`), so a process is expected to
stay far below it.

## Backend status

| Component | Status |
|---|---|
| Traces | OpenObserve OSS, the only trace backend (development, CI and production). |
| Metrics, dashboards, alerts | Prometheus exposition; the chart renders a `ServiceMonitor` for OpenShift user-workload monitoring when `metrics.enabled`. |
| Logs | Sanitized JSON on stdout, through the platform's log forwarding to Splunk. |
| Single-pane backend | **Accepted ([ADR-0006](adr/0006-openobserve-traces-metrics-backend.md); [2026-10-23 record](records/2026-10-23-openobserve-oss-qualification.md)).** OpenObserve local mode (single binary, local volume; AGPL-3.0 OSS edition; no modification of Enterprise behaviour or limits). |
| SigNoz | Deprioritized: ClickHouse plus Keeper operations, version migrations, `restricted-v2` admission risk, SSO in paid editions, too heavy for CI. Reconsider only if the platform operates it. |

Trace arrival is checked against OpenObserve by `scripts/trace_arrival.py`, used by
`scripts/airgap/smoke.sh` and `check_live.py`'s `fresh_search_trace`. It posts to
`/api/default/_search?type=traces` with basic auth from `TRACE_QUERY_USER` and
`TRACE_QUERY_PASSWORD`, by trace id or by service since a lookback. Identifiers are
validated before any query. `smoke.sh` requires `TRACE_QUERY_URL` and both credentials
whenever tracing is enabled and sends the credentials to the agent pod on stdin,
never on a command line; `check_live.py` takes `--trace-url`. A refusal (401/403)
fails at once with a fixed message; any other failed poll prints
`trace backend poll error` once and retries until the timeout. Credentials and
upstream text are never printed.

## Feedback store backend

SQLite in a single-replica service with its own RWO block PVC (never NFS).
The store keeps a narrow interface (`record_answer`, `add_rating`, `answer`,
`rating`, `answer_labels`, `purge`) and portable SQL (`ON CONFLICT DO NOTHING`, JSON as text),
so a later move to the platform's Crunchy Postgres is a backend swap plus a
tested export and import. Triggers for that move: an availability requirement
for feedback (the single replica drops records best-effort during a
reschedule), multiple writers, live concurrent analytics, or a platform mandate.
