# ADR-0003: authorized, typed, read-only operational observations

- **Status:** accepted on maintainer merge (decision recorded 2026-10-03; replaces the 2026-09 proposed text). Accepting
  the *contract* enables nothing: live fetching stays off and unwired until the [reactivation gate](#reactivation-gate)
  is met. Supersedes ADR-0001 only for agent-fetched source observations; everything else in ADR-0001 stands.
  - Amended by [ADR-0012](0012-zos-dataset-read-pilot.md) (accepted 2026-12-09): a read-only z/OS pilot (`dataset_read`
    default; opt-in `job_status` and DD-scoped `jes_spool_read`; decisions 2, 3, 6, 8, the audit-record clause, the
    "Required of the answer-path wiring" list, the registry pin and the gate, as its table lists).
  - Amended by [ADR-0017](0017-tool-directed-research.md) (accepted 2026-12-03, enables nothing): in its tool-directed
    research stage only, the model may choose among the closed allowlist of read operations (decision 1 and the rejected
    "LLM-chosen tool calls"); the per-request total across sources is 4, with z/OS still at most 2 (decision 7).
    ADR-0017 D2 as amended 2026-12-09 (maintainer) raises both, in that stage only, to 6; the ordinary read path keeps 2.
  - **Amended 2026-12-10 (maintainer):** "1. I approve both", answering "Approve the 900-second time-budget ceilings,
    and the ADR-0003 amendment for six z/OS reads in tool research?": decision 7 allows six reads per request in
    tool-directed research only; the ordinary read path keeps two.
  - **Amended 2026-12-23 (maintainer):** in that stage the maximum becomes 20 z/OS reads per request
    ([ADR-0017](0017-tool-directed-research.md), D2 and C6); the default stays 2 and the ordinary read path keeps two.
    Everywhere else the model still never chooses a read.
  - **Amendment (accepted 2026-12-24):** in ADR-0017's stage, behind a key that is off by default, one of the z/OS calls
    decision 7 bounds may read up to 12 members, one at a time
    ([ADR-0017](0017-tool-directed-research.md#proposed-amendment-a-member-is-read-with-the-members-it-uses), S31 to
    S38).
  - **Amendment (accepted 2026-12-25):** [ADR-0027](0027-jobs-on-a-test-system.md) reverses "No submit, write" for a job
    service on a route of its own, in a connector whose entry has a `jobs` block; for everything else, the read tools
    included, the sentence stands.
  - **Proposed amendment (pending the maintainer):** "Proposed amendment: the member listing as a fifth operation" at
    the end of this record; decisions 2 and 6 stand as written until he accepts it.
- **Context:** ADR-0001 keeps Splunk as system of record (context in, not
  crawl) and `/v1/answer` accepts caller-supplied `splunk_context`. Operators
  also ask live-state questions manuals cannot answer ("why did JOB00123 fail
  last night"). A Zowe-shaped, read-only, stdlib-FTP bridge
  (`src/mainframe_rag/mcp/`), an agent client (`agent/zowe_mcp.py`) and a
  deterministic router/planner (`agent/live_state.py`) exist and are
  default-off (`zowe_mcp_enabled=false`); no endpoint calls `fetch_live`. Code
  existing is not approval to read a real system. The official `zowe-mcp`
  server is not used: its only live backend is SSH and the target z/OS 2.2 has
  no sshd. The interface stays MCP-shaped so a later SSH backend swaps without
  agent changes.
- **Decision:**
  1. **Separate bounded port.** Source observations are a distinct port from
     manual evidence ([evidence contract](../evidence-contract.md)). They are
     never a generic query/command proxy or tool framework, and never chosen
     by the model or by manual text: a deterministic router plans, and only a
     closed allowlist of read operations can run. *(Amended by
     [ADR-0017](0017-tool-directed-research.md) D1 and D3: on a request in
     its stage the model chooses among that allowlist; the allowlist itself
     and every other request are unchanged.)* Caller-supplied
     `splunk_context` is unchanged; observations are a sibling block, never a
     replacement.
  2. **First supported operation: `job_status`.** One exact `JOBnnnnn` or `Jnnnnnnn` id per
     request (`job_name` + `owner` only when both are exact; since ADR-0012's
     amendment of 2026-12-29 also an exact `job_name` alone). A wildcard or
     unfiltered listing is forbidden. It is the only operation approved to
     reach an answer prompt. `dataset_read`, `uss_read` (since ADR-0035 approved) and `jes_spool_read`
     stay in the code allowlist (closed set of four, mirrored by client,
     bridge and tests) but are **not approved for use**: they return
     arbitrary site text that may hold secrets or personal data, so each needs
     its own ADR amendment (target scope, screening/redaction, byte cap)
     before enablement. A fifth tool is a new ADR, never a flag flip.
  3. **Target and caller scope.** An observation names its exact target: the
     source system (the one configured bridge instance, one LPAR) and the job
     id. The caller is the authenticated service caller
     (identity is owned elsewhere). The bridge uses one site read-only SAF credential, so z/OS
     cannot tell callers apart: per-caller target authorization is the agent's
     job, before any source call, and a refusal is `denied` with no call.
     Manual, retrieved or model text never grants or widens scope.
  4. **Authority.** The source owner (site security) owns the read capability
     and the SAF profile; this repository owns the contract and its limits.
     Credentials come from a mounted Secret/env, never git, flags or logs.
     Only z/OS access controls enforce real source boundaries.
  5. **Time.** Every observation carries `acquired_at` (agent clock when the
     bridge replied) and `observed_at` (source-reported time, `null` when the
     source gives none). The JES FTP listing carries no timestamp, so
     `job_status` has `observed_at=null` and is presented "as of
     `acquired_at`". Observations are never cached across requests, so
     staleness is only ever the age shown by `acquired_at`. *Accepted 2026-12-28:* a goal
     may keep a file with its task ([ADR-0029](0029-goals.md), decision 11); each look shows that age.
  6. **Outcomes.** `complete`, `truncated` (byte cap hit), `partial` (part of
     the plan or listing missing), `not_found`, `unavailable`
     (`timeout` / `jes_unavailable` / `upstream_error` / `not_configured`),
     `no_target` (no exact target extracted, no call made), `dry_run`,
     `denied`. z/OS FTP answers 550 for both "absent" and "not permitted";
     both surface as `not_found`, so existence is not disclosed. Every outcome
     other than `complete` is stated in the answer, which falls back to
     manuals-only with an explicit marker: never failed, never silently
     shortened.
  7. **Limits.** At most 2 source calls per request (`MAX_TOOL_CALLS`), a byte
     cap per call (`zowe_mcp_max_bytes`, default 262144), a dedicated per-call
     timeout (`zowe_mcp_timeout_s`, default 15 s, distinct from the answer
     timeout), no retry beyond connect-phase, no polling or background
     acquisition. Dry-run plans and audits without calling.
     **Amendment (accepted 2026-12-24, off by default):** In an investigation (ADR-0017) the
     limit is 30 source reads, 20 of them z/OS reads, for each message of a person. No round starts by itself, and none is
     repeated by itself.
  8. **Transport posture.** Plain FTP inside the isolated network is a
     recorded risk, not site acceptance. It is bounded by the read-only SAF
     profile, secret-mounted credentials and the caps; FTPS (`use_tls`) is
     allowed where AT-TLS exists. The site security owner must accept the
     posture in writing before a real system is contacted. z/OS 2.2 is
     out of service (2020): a flagged environmental risk, reviewed periodically.
  9. **Pilot versus production.** The manual-only POC runs with live fetching
     disabled and makes zero source calls. An opt-in live pilot needs the
     reactivation gate. Nothing here is production-approved.
- **Security boundary:**
  - *Enforced today, with pinning tests:*
    - the bridge sends only `RETR`, `LIST`, `NLST`, `TYPE A` and JES query `SITE` filters
      (`tests/test_mcp_ftp_bridge.py`);
    - the client allowlist equals the bridge registry and no tool name is a mutating verb;
    - the agent HTTP surface has no PUT/PATCH/DELETE, its POST set is exactly the query routes plus
      the two console rating routes and the UI-agnostic rating route `/v1/feedback` (accepted
      2026-11-16; the same bounded rating, posted by Open WebUI's repository rating Action)
      - (amendment, ADR-0005: with answer feedback enabled, the rating routes forward a bounded
        rating and the answer, chat and console routes (never `/v1/search`) send one answer record
        with question and answer text, both only to the feedback service, never the corpus or a
        source)
      - (amendment, [ADR-0018](0018-retire-operator-console.md) (accepted 2026-12-03): the console
        and its two rating routes are retired; when its removal ships the POST set is the query
        routes plus `/v1/feedback`, and the pinning test changes in the same step), and
    - no endpoint module references `fetch_live` (`tests/test_mcp_agent.py`);
    - `job_status` is never planned without an exact job id;
    - defaults are off (`tests/test_config.py`).
    - Audit records carry request id, route, tool names, byte counts and a fixed degradation code
      only (ADR-0012 D3(d) adds the docs Pipe's non-authorizing audit tag, sent while z/OS reads are
      on).
    - The bridge's `tool_error` text stays inside the agent and never reaches a client.
    - Search never calls an LLM; routing is deterministic and trap queries always route `manual`.
  - *Required of the answer-path wiring (not yet built):* observation text is untrusted data,
    screened like retrieved chunks, delimited in the prompt and cited
    distinctly from manuals (it never grounds a manual citation); client
    errors use fixed messages and stable codes; the per-caller `denied` check;
    read credentials only, never ingest/admin writer credentials.
  - No submit, write, console, TSO, SPL, job control or arbitrary command.
    Untrusted content cannot enable the feature or widen the allowlist: both
    are operator configuration.
- <a id="reactivation-gate"></a>**Reactivation gate:** (a) the POC names a specific investigation that
  manuals and caller-supplied Splunk context cannot answer, and (b) the source
  owner approves the read capability and the FTP posture in writing. Only then
  does one bounded implementation wire `job_status` into the answer
  path. A proposed ADR, transport code or an "accepted risk" sentence is not
  that approval.
- **Consequences:**
  - Locks in the closed read-only allowlist, exact-target `job_status` as the
    only approved operation, `acquired_at`/`observed_at`, the outcome
    vocabulary and the caps. Default-off stays the shipped state.
  - Code seam shipped with this ADR: `live_state` no longer plans an
    unscoped `job_status` (a bare "JES" mention used to list every job), and a
    plan with no exact target degrades as `no_target` instead of an empty
    success.
  - Not built (handoff to the answer-path wiring): the typed observation record (`target`,
    `acquired_at`, `observed_at`, `outcome`, `truncated`), the per-caller
    `denied` check, `acquired_at` stamping, answer-path prompt wiring with
    screening and distinct citation, and sidecar Helm wiring (the chart does
    not deploy it today).
  - Per-tool degradation when the site's FTP JES interface is limited
    (`jes_unavailable`); JES spool numbering varies by site and is verified on
    first contact, never hardcoded.
  - The operator HTTP client is a separate consumer of
    health/search/answer; it never exposes live tools.
- **Rejected alternatives:**
  - *Agent-side Splunk REST/SPL connector:* arbitrary SPL is an unbounded read
    surface; Splunk stays caller-supplied context (ADR-0001).
  - *Official `zowe-mcp` server:* SSH-only backend, unavailable on the target.
  - *Generic tool/connector framework or LLM-chosen tool calls:* the model
    would pick sources and untrusted text could steer reads.
  - *Crawling or indexing live state into Qdrant:* stale by construction and
    mixes observations into manual evidence.
  - *Enabling all four read tools now:* content tools can return secrets; one
    operation is approved at a time.
  - *Flag-gated write/submit/console tools:* a flag flip must never widen
    capability; a new ADR must.
  - *Requiring FTPS before any pilot:* the site cannot probe FTPS today; the
    posture is recorded and owner-accepted instead of assumed.


## Proposed amendment: the member listing as a fifth operation

- **Status:** proposed 2026-12-12, pending the maintainer; decided in
  [ADR-0012](0012-zos-dataset-read-pilot.md)'s "Amendment (proposed
  2026-12-12)". Accepting it enables nothing: the bridge registers
  `member_list` only when the operator names it.
- **Sentences of decisions 2 and 6 this amendment changes** (old, then new):

  | Today | Proposed |
  |---|---|
  | "stay in the code allowlist (closed set of four, mirrored by client, bridge and tests)" | "stay in the code allowlist (closed set of five with `member_list`, mirrored by the agent's client, the bridge and tests; the tool-research stage offers the listing only when the operator lists it)" |
  | "A fifth tool is a new ADR, never a flag flip." | "The fifth, `member_list`, lists the members of one library on the library list for the tool-research stage, and is registered only when the operator names it; any other tool is a new decision record, never a flag flip." |
  | "`unavailable` (`timeout` / `jes_unavailable` / `upstream_error` / `not_configured`)" | "`unavailable` (`timeout` / `jes_unavailable` / `upstream_error` / `not_configured` / `not_online`)"; `denied` also covers `not_text` (both only from a bridge with `MCP_DATASET_ATTRIBUTES` on) |

- **A sixth, `dataset_list`** (accepted 2026-12-24): "closed set of five with `member_list`" becomes
  "closed set of six with `member_list` and `dataset_list`". It finds data set names by a pattern whose first qualifier is
  written out, and is registered only when the operator names it
  ([ADR-0012](0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-24-data-set-names-by-a-pattern)). An unfiltered list stays forbidden.
- **One more, `dataset_lines`** (accepted 2026-12-24): the closed set also holds the search inside one data set, which
  reads what `dataset_read` may read and is registered only when the operator names it
  ([ADR-0012](0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-24-the-lines-of-a-long-data-set)).
- **And `zos_program_text`** (2026-12-26): the text of one load module, registered only with its own key ([ADR-0030](0030-program-reader.md)).
- **And `zos_java_text`** (proposed 2026-12-26): the text of one Java class, likewise ([ADR-0031](0031-java-reader.md)).
- **And `zos_program_map`** (proposed 2026-12-27): the call map of a program, likewise ([ADR-0033](0033-call-map.md)).
- **Not amended:** "A wildcard or unfiltered listing is forbidden." still
  binds jobs: there is no job listing, because a JES listing shows other
  people's jobs, whose entitlements differ per job. A library's directory does
  not: whoever may read the library may list it. The member listing's one
  wildcard is written by the bridge after the prefix, never by a caller.
