# Observability and data boundaries

What Rosetta records while it runs, where each record is kept and for how long, and which of them may hold text. Decisions:
[ADR-0006](adr/0006-openobserve-traces-metrics-backend.md) (OpenObserve) and
[ADR-0005](adr/0005-answer-feedback-data-boundary.md) (text only in the feedback store).

## Data tiers

| Tier | Where | Text of questions, answers, documents | Kept |
|---|---|---|---|
| 1. Operation | `/metrics`, traces in OpenObserve, JSON log lines on stdout | **never** | [14 days](#openobserve-retention); logs as long as the platform's Splunk keeps them |
| 2. Quality | [feedback store](agent.md#answer-feedback): rated and recorded answers, on a protected volume | yes, the only place while Rosetta runs | 180 days, cleaned up by the service; [live and failed turns](agent.md#live-and-failed-turns) only by key, at most 90 |
| 3. Evaluation | private question sets and reports, outside git | from the manuals | until somebody deletes them |

- **`request_id`** is the only link between the tiers. A rated answer leads to its trace and log lines while those are kept.
- **Never put text into tier 1**, also not "for analysis": more people can read the telemetry than the protected volume.

## Display and analysis

Names and labels of all series are in the [metric contract](metric-contract.md).

- **Ratings** are counted on the agent's `/metrics` (`rag_feedback_ratings_total`). The store, not the counter, says how many answers were
  rated. Records that never reached the store count in `rag_feedback_records_total` as `dropped` or `failed`.
- **The report** `feedback:report` works on an export of the store and holds counts, one group for each
  [settings digest](agent.md#settings-digest) and the `request_id`s of bad ratings. No model judges, and no text is in it. The export itself
  holds text: delete it afterwards.
- **Clean-up of the feedback store:** its service exports `rag_feedback_purge_total{outcome}` (only `truncated` is success; `deferred` and
  `error` are not), `rag_feedback_purge_last_success_timestamp_seconds` (0 until the first success after a start) and
  `rag_feedback_purged_rows_total{kind}`. They need `METRICS_ENABLED` and the service's bearer token, which the ServiceMonitor and the
  collector send.

<a id="purge-alerts"></a>
### Alerts for the clean-up

Rules for the platform's monitoring, not shipped. OpenObserve cannot send alerts: it has no way out of the cluster.

- **Not readable**, for 15 minutes: `absent(up{job="rag-feedback"} == 1)`. Add `namespace` when the rule sees more than one.
- **Never worked since the start:**
  `rag_feedback_purge_last_success_timestamp_seconds == 0 and time() - process_start_time_seconds > 2 * 3600`. After a failure the service
  tries again within 21 minutes and then every hour.
- **No longer works:**
  `rag_feedback_purge_last_success_timestamp_seconds > 0 and time() - rag_feedback_purge_last_success_timestamp_seconds > 26 * 3600`.

A pod that restarts more often than every two hours never triggers the second rule: look at the dashboard. When you switch the service
or its metrics off on purpose, remove the rules. Do not copy the dashboard's query into a rule: its labels exist only in OpenObserve.

<a id="model-performance-dashboard"></a>
## Dashboard "Model performance"

`airgap:deploy` loads it into the bundled OpenObserve. It shows for each model speed, failures, tokens, how full the window is and the
citation check, then the time of each tool and the ids of failed and slow turns. To open it: port-forward to OpenObserve, sign in,
Dashboards, folder `default`, period 14 days.

- **Clean-up panel**, with `FEEDBACK_ENABLED` and `METRICS_ENABLED`: hours since old questions and answers were last deleted. Up to about 25
  is normal. Above 48 look into `oc -n "$NAMESPACE" logs statefulset/rag-feedback`, lines with `feedback_purge`.
- **Your changes do not last:** each deploy replaces the dashboard with exactly this title. Duplicate it under another title and change
  the copy. You may move it to another folder.
- **By hand:** `sh scripts/airgap/dashboard.sh` from the release's checkout; it can be repeated. With two dashboards of that title it
  changes nothing and says so.
- **A failed load** is one `WARNING` line and never fails the deploy.
- **Empty panels:** OpenObserve answers `Search stream not found` or `Search field not found` until a turn has written the value. After an
  installation or an upgrade ask one question first.
- The time to the first word counts streamed answers only. With fewer than about 30 turns a difference between two models says nothing.

<a id="openobserve-retention"></a>
## Retention in OpenObserve

`OPENOBSERVE_RETENTION_DAYS` (default 14, 3 to 3650) deletes every whole day of traces and metrics that is older, for good.

- **To keep more**, set it **before** the deploy: data that is already too old goes within the first hour, and its space is free about two
  hours later. Then watch the volume ([headroom](deploy.md#trace-backend)): a full one loses new records without a message.
- Each deploy prints the days in force. A stream whose own period was set in the console keeps it.
- OpenObserve does not start with 1 or 2 days, and 0 would switch deletion off, so both are refused.

## Inbound trace context

The agent and the MCP services continue a caller's trace from the W3C headers `traceparent` and `tracestate`. A `tracestate` over 512
characters is dropped before it is parsed, because the parser gets very slow on long ones; the trace still joins. A `traceparent` over 512
characters starts a new trace. Header contents are never logged.

The metric library keeps at most 2000 label combinations for one metric and folds further ones into one series marked
`otel.metric.overflow`. The agent's labels are closed lists and stay far below that.

## Backend status

- **Traces:** OpenObserve only, in development, CI and production.
- **Metrics:** Prometheus format; `metrics.enabled` also renders a ServiceMonitor for the platform's monitoring.
- **Logs:** the platform forwards stdout.
- **SigNoz** was put aside: ClickHouse and its keeper are too much to run here. Reconsider it only if the platform runs it.

`smoke.sh` and `check_live.py` prove with `scripts/trace_arrival.py` that a trace arrived. For the bundled backend `smoke.sh` knows the
address and the sign-in; otherwise give `TRACE_QUERY_URL` (`--trace-url` for `check_live.py`), `TRACE_QUERY_USER` and
`TRACE_QUERY_PASSWORD`. A refused sign-in fails at once; anything else is tried again until the time is up.

## Feedback store backend

SQLite in a service with one replica and its own RWO block volume, never NFS. Its SQL is portable, so it could move to the platform's
PostgreSQL. Reasons to do that: feedback must not pause while the pod moves (records are lost then), several writers, analysis on the live
store, or a rule of the platform.
