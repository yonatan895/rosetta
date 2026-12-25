# ADR-0006: OpenObserve OSS as the traces and metrics backend

- **Status:** accepted (maintainer, 2026-10-23). Supersedes the backend
  and retention rules of [ADR-0002](0002-otel-backend-posture.md) for traces and
  metrics. Amended 2026-10-23: OpenObserve is the only trace backend,
  in dev, CI and the local stack too, pinned at v1.1.2; the v1.2.0 pin is the
  2026-12-22 amendment.
- **Context:** ADR-0002 keeps single-replica, debug-grade Jaeger and requires a new ADR to replace it. A trial qualified
  single-node OpenObserve OSS v1.0.4 (local mode) against Jaeger + user-workload monitoring (UWM) + Splunk. Basis: the
  [2026-10-23 record](../records/2026-10-23-openobserve-oss-qualification.md), with criteria approved 2026-10-18.
  - All 7 gates passed (data boundary with 0 canary hits in the scanned `default` streams and container logs; `_meta`
    not scanned, security, air-gap packaging, kill -9 durability, 13/13 trace-operation parity, 1 GiB cap with no OOM,
    fail-open);
  - scored S1, S4, S6 and S8 passed (peak 519 MiB sampled, about 90 bytes per span, about 42 MiB for 480,975 spans,
    exporter overhead within noise);
  - S7 disk-full failed on visibility;
  - S3 (logs) not run by design;
  - Phase B (Kind admission) not run.

  The maintainer accepted the G2 and G3 readings below and the AGPL-3.0 licence.
- **Decision:** the supported deployment uses single-node OpenObserve OSS as its
  traces and metrics backend, replacing Jaeger and the UWM metrics path.
  Logs stay in the platform's Splunk. The OpenTelemetry
  trace exporter and the `/metrics` exposition are unchanged. ADR-0005 holds:
  no question, answer, excerpt or comment text in any telemetry backend.
- **Amendment, 2026-10-23 (maintainer):** OpenObserve replaces Jaeger
  everywhere, including development, CI, the Kind lanes and the local stack; there
  is no `tracing.backend` selector. The pin is v1.1.2
  (`sha256:4a154849432f75c4fb024de32fe34163c02406c905dab22bf8d213d2e3386392`,
  index), subject to local re-qualification before merge (G2, G3, G4, G5, G6, S6,
  S7 and a 1.0.4 to 1.1.2 upgrade of a copy of the trial volume). Any regression
  falls the pin back to v1.0.4. Reason: v1.1.1 made the metrics index and WAL
  packing always on and removed `ZO_METRICS_INDEX_ENABLED` and
  `ZO_FEATURE_WAL_PACK_ENABLED`, which changes the write path the S7 and
  durability evidence covered. The trial figures below are v1.0.4.
- **Amendment, 2026-10-23: v1.1.2 re-qualified, adopted.** The local
  re-run passed G2 (identical auth behaviour), G3 (0 egress attempts with the three
  `ZO_*` settings; the new `ZO_USAGE_REPORTING_URL` and `ZO_TELEMETRY_URL` made
  none), G4, G5 (13/13 operations, 100/100 lookups, J2 70=70), G6 (peak 163 MiB)
  and a 1.0.4 to 1.1.2 upgrade of a copy of the trial volume (identical query
  battery, schema migrated 77 to 97, old traces 100/100, new traces 30/30). S6
  was inconclusive at that scale. The pin stays v1.1.2; no fall-back to v1.0.4.
  - **Upgrade gap closed:** the volume upgrade is no longer untested; it is the
    1.0.4 to 1.1.2 run above. A later release still needs its own pin-bump run.
  - **kill -9 trade-off:** G4 tracked 119 requests before the kill. The 107
    sent before the final window were all visible after restart (0 missing). Of
    the other 12, sent in the last window before the kill (about 6 s), 4 were
    not visible. Traces accept losing about the last 6 s on a hard kill.
  - **S7 is unchanged:** 400 acknowledged, 159 stored on v1.1.2 (161 on v1.0.4),
    still silent loss with HTTP 200. Mitigation: headroom plus a required
    site-side alert (finding below).
  - **Disk-full signal finding (2026-10-23):** OpenObserve OSS has alerting (`/api/{org}/{stream}/alerts`, SQL or
    PromQL over ingested streams) and its `/metrics` exposes `zo_node_disk_total` and `zo_node_disk_usage`.
    - Run against the v1.1.2 binary with the data directory on a 128 MiB tmpfs and 60 MiB written there, both
      series stayed at the host root filesystem figures and did not move: they do not measure the data volume.
    - The built-in `ZO_DISK_CIRCUIT_BREAKER_ENABLED=true` was also tested (same method; threshold 50 with the
      tmpfs at 68%, and thresholds 30 and 0.3 with the root filesystem near 41%): JSON ingest kept returning HTTP
      200 and no request was refused, so it gives no visible refusal on that path. OTLP refusal was not tested:
      the OTLP probe returned a 206 partial-success on a stale timestamp, not a refusal.
    - Decision (maintainer, 2026-10-23): the disk-full criterion moves to a documented site check; no
      PrometheusRule and no in-app signal. S7 stays silent loss at the product level, mitigated by a retention
      budget at or below 30% of the volume and a required site-side alert on the platform's kubelet volume metrics
      for `openobserve-data` ([deploy](../deploy.md#trace-backend)).
- **Amendment, 2026-12-22: the pin moves to v1.2.0** (released 2026-11-24; manifest list
  `sha256:896361d533cac56ef346d940b1ddd6664e04d5f9606bd80b4a2e28069a33020e`, in `images.txt`). Reason: a batch
  of published upstream security fixes. v1.2.0 is the latest stable release (later tags are pre-releases). The
  upstream LICENSE at the tag is GNU AGPL-3.0, byte-identical to v1.1.2's.
- **Amendment, 2026-12-22 (maintainer):** the 14-day target is now set: the chart gives
  `ZO_COMPACT_DATA_RETENTION_DAYS=14` (`OPENOBSERVE_RETENTION_DAYS`). Until then nothing set it and the
  product's default of 3650 days applied. The deploy also loads one dashboard of numbers, ids and
  closed words ([observability](../observability.md#model-performance-dashboard)), through an agent pod:
  no Route, no wider policy, and no question or answer text.
- **Amendment, 2026-12-23: v1.2.0 re-qualified on a development host** with invented data, the released images, a
  random user id, a read-only root and no network; the chart's settings, one container at a time:
  - **Upgrade:** v1.2.0 opened a volume written by v1.1.2 (schema 97 to 136). The query battery (span count and
    digest, J1 to J3, metric rows, PromQL, the nine dashboard queries) gave identical results before and after, and
    again after a restart.
  - **No way back on the same volume:** v1.1.2 exits at start on a volume that v1.2.0 has opened (it does not know the
    newer migrations). On a copy taken before the upgrade it starts and answers identically
    ([going back](../deploy.md#openobserve-going-back)).
  - Trace export through `rosetta.tracing`, metrics through the pinned collector and `scripts/trace_arrival.py` work.
    The dashboard is replaced in place and its nine queries return rows.
  - **Retention:** of days 3, 10, 13, 16 and 20 stored by v1.1.2, v1.2.0 with 14 days removed 16 and 20, traces and
    metrics, from queries and from disk, and kept the rest. The hourly pass was set to 20 seconds for the test.
  - No name lookup and no socket to another address with the three `ZO_*` settings below; with their defaults, lookups of
    `e1.zinclabs.dev`, `geoip.zinclabs.dev` and `raw.githubusercontent.com`. Without a login, search, streams,
    dashboards and both ingest paths answer 401. A weak root password still stops the start.
  - After a kill of v1.1.2, v1.2.0 had all 625 spans sent more than 12 s before it and 80 of the 125 sent right before.
  - **G6 at the former limit (1 GiB without swap, 1 CPU): no kill, but v1.2.0 came within 91 MiB of it.** It needs 1.6 to 2.7
    times the memory of v1.1.2. Peak working set (steady anonymous memory) in MiB, under the same load. The heaviest load ran twice for
    each version; the figure after the comma is the repeat, which idled for 1 minute:

    | Answers a day | Version | Idle, 10 minutes | Nine panels at once, three times | 14-day view while spans arrive | Restart after a kill |
    |---|---|---|---|---|---|
    | 500 | v1.1.2 | 139 (128) | 292 (263) | 307 (246) | at most 248 (183) |
    | 500 | v1.2.0 | 223 (196) | 658 (475) | 676 (324) | 544 (238) |
    | 2,000 | v1.1.2 | 140 (128), 115 | 332 (290), 316 | 372 (294), 345 | at most 301 (212), 295 |
    | 2,000 | v1.2.0 | 237 (206), 217 | 764 (554), 811 | 807 (432), 933 | 659 (240), 669 |

    - Load: 14 days of spans in storage (209,940 and 839,880), one day of metrics before the run, then 1,259 series
      every 15 s through the pinned collector.
    - **Assumption:** 30 spans per answer and a fifth of the day's answers in the busiest hour. Recorded turns, with 6
      spans added for each search, give 14 spans for a plain answer (15 when candidate selection asks the model), about
      28 for a tool-research turn of two reads and 41 for one of six.
    - The kill came right after one such hour of answers was written, and every span was there after the restart. All
      panel queries answered, the slowest in 1.9 s.
    - "At most": these samples include the last seconds of the container before the kill. In the repeat the two were
      kept apart: the new container alone reached 295 MiB on v1.1.2 and 669 MiB on v1.2.0.
  - **Amendment, 2026-12-23 (maintainer): the memory limit is 2 GiB** (was 1 GiB; the request stays 256 MiB).
    - Reason: the 807 and 933 MiB above, and a separate run far above this load (hundreds of thousands of spans not yet
      merged, metrics about every second) in which v1.2.0 was killed for memory at 1 GiB.
    - At 2 GiB, 2,000 answers a day, v1.2.0 does not grow into the new limit: peaks of 839, 974 and 927 MiB in three
      runs (the host stalled during the second). The last kept the 14-day view open for 10 minutes, refreshed every 20
      s, while spans arrived: 927 MiB in the first minute, then 685 to 777 in each later one. Its own caches do scale
      with the limit (memory cache 256 to 512 MiB, query pool 384 to 768 MiB), so a much heavier use may take more.
  - v1.2.0 also writes a `usage` stream of its own (organisation `_meta`, on the same volume): query texts and the login's
    e-mail address, 550 to 870 rows in a run of about 15 minutes. It is left on, the product's default.
  - **Not run:** S7 disk-full (a site check since 2026-10-23), a cluster, a soak (no G6 run was longer than 20 minutes), and the
    load that ended in the kill, at 2 GiB.
- **Required configuration (the supported deployment must set all of these):**
  - `ZO_TELEMETRY=false`, `ZO_MODEL_PRICING_ENABLED=false` and
    `ZO_MMDB_DISABLE_DOWNLOAD=true`. With `ZO_TELEMETRY=false` alone, the default
    configuration still attempted outbound fetches (`geoip.zinclabs.dev`,
    `raw.githubusercontent.com`) within 45 s. This is the accepted G3 reading.
  - Image pinned by digest (trial: v1.0.4,
    `sha256:d4a878fac1f6c56003764f7f2a1625668917388f167e222c8c810de3f54c56ba`,
    amd64); no tag references, no runtime downloads.
  - No external egress: the three `ZO_*` settings above, plus an egress-deny
    NetworkPolicy (maintainer decision, 2026-10-23: deny all egress, DNS
    included; needs a NetworkPolicy-enforcing CNI) so the pod cannot reach a public destination even if a setting
    is missed. The names of the two egress settings were found in the binary, not
    vendor documentation; verify them when the pin is made.
  - Credentials from a Secret; the console, query and ingest paths all require
    them. Four endpoints answer without credentials (`/healthz`, `/config`, the
    UI static files, `/metrics`; accepted G2 reading). `ZO_PROMETHEUS_ENABLED=false`
    empties `/metrics` and is optional.
  - Single writer on an RWO block volume (replicas 1, Recreate), as for Jaeger.
    Local mode only; HA mode (object storage, PostgreSQL, NATS) is out of scope.
- **Consequences / rules:**
  - ADR-0002's Jaeger, no-HA and retention-math rules are replaced for traces
    and metrics. Still in force: head sampling at 1.0 until its revisit trigger,
    no Prometheus exemplars (`request_id` is the pivot), the 14-day trace
    retention target, fail-open export, and ADR-0002's UI-access rule, applied
    to the OpenObserve console: ClusterIP only, reached by port-forward with
    cluster RBAC; no Route and no extra auth layer.
  - Volume sizing: about 90 bytes per span puts 14 days at the ADR-0002 volume
    bound near 0.6 GB (6% of 10Gi; 30% with a 5x margin for less repetitive
    real spans). Re-measure on the site.
  - Metrics need a scraper or remote write into OpenObserve (the trial used
    otelcol-contrib 0.160.0, stateless); the agent has no OTLP metrics exporter.
    The scraping or forwarding path is a site decision.
  - **Known failure, S7 disk full:** writes return HTTP 200 while records are
    silently dropped (161 of 400 stored); no corruption, health stays 200, and
    ingest and queries recover after space is freed and a restart. The deployment
    needs a mitigation: volume-usage alerting and headroom well below the
    retention-sized budget.
  - **Not run:** Phase B (`kind load` failed with "failed to detect containerd
    snapshotter"), the upgrade of a volume by a release later than v1.2.0, and
    logs (S3). The 1.0.4 to 1.1.2 and 1.1.2 to 1.2.0 upgrades ran (amendments
    above).
    Not tested: SSO, RBAC and audit gaps in OSS.
  - AGPL-3.0 is accepted for the unmodified upstream binary as a separate
    service ([licensing](../licensing.md)). No modification of Enterprise
    behaviour or limits.
  - **Open site checks before production use:** `restricted-v2` SCC and Pod
    Security admission; real namespace quota; platform forwarding of metrics and
    traces; the kubelet-volume-stats alert on `openobserve-data` above 70% used; a 14-day soak; Enterprise offline licence answers (issue, renewal,
    50 GB/day enforcement, expiry behaviour); disk-full behaviour on the site volume.
  - Dashboards and alerts are later observability work, using the M1-M6 PromQL
    (ran unmodified except M2, not numerically verified) and the J1-J3 queries
    in [metric-contract](../metric-contract.md). The disk-full alert follows the
    re-qualification, because S7 behaviour may differ on v1.1.2.
  - Revisit trigger: any open site check failing, or Enterprise licensing
    constraints that block the supported deployment.
