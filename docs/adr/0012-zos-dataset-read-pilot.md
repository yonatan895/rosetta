# ADR-0012: Read-only z/OS dataset reads (and opt-in JES reads) over FTP for the Docs chat (pilot)

- **Status:** accepted by the maintainer on 2026-12-09 (in session, relayed
  by the coordinating session: "1. Yes", answering "Accept ADR-0012 and build
  whole-library allowlist entries? I recommend yes"), with D2 and G1 amended
  that day for whole-library entries. Baseline
  decisions were accepted by the maintainer 2026-11-18 and all open points
  plus the stable-egress topology locked by the maintainer 2026-11-21 (each
  folded into its decision below and summarised under "Decided open
  points"). Enables nothing. This record **amends** [ADR-0003](0003-zowe-mcp-read.md) (decisions 2, 3, 6
  and 8, the audit-record clause, its "Required of the answer-path wiring" list, the registry pin
  and the reactivation gate's wording), the z/OS row of
  [ADR-0011](0011-gateway-caller-classes.md)'s policy matrix and its
  shared-credentials table,
  [ADR-0005](0005-answer-feedback-data-boundary.md) (chat-history scope and
  observation-turn suppression), and
  [ADR-0007](0007-open-webui-docs-front-end.md) (V2 Pipe parameter and
  answer-reference rules, and R3), as "Amendments and unchanged clauses" lists.
  Accepting it turns nothing on: the bridge (`templates/zos-bridge.yaml`)
  and the agent's read path are built and off by default
  (`zosRead.enabled: false`): `app._attach_zos_observation` calls
  `live_state.observe_docs_question` on the Docs routes, and the
  tool-research stage (`app._attach_tool_research`) calls
  `read_named_dataset`, each through `fetch_live`. The pilot still needs
  the reactivation gate (D8).
  Amended by [ADR-0017](0017-tool-directed-research.md) (accepted
  2026-12-03, enables nothing): in its stage only, the model may name a
  target, which must still pass D2 (D1); the Pipe-held secret gates every
  source read the agent makes (D3(e)); the audit line and the feedback
  suppression generalise to every tool call (D3(d), D6). The deterministic
  read of D1 is unchanged for every other request and runs first in that
  stage. *The build's reading (2026-12-08; confirmed by the maintainer 2026-12-19):*
  only while `dataset_read` is listed (ADR-0017 D4 (2)); with
  `manuals_search` alone no step 0 is made. *Accepted 2026-12-03:* that record's "Amendment:
  role-tiered capabilities" (T10) lets the bridge serve a capability
  tier while the ordinary read is off, under the tier's guards and secret
  instead of D3(b) and D3(e); the ordinary read and the ID's one scope in the
  site's security product are
  unchanged. *The build's wording (2026-12-08; confirmed by the maintainer
  2026-12-19) of ADR-0017 D4's entry rule, which he decided that day:* for
  "the Pipe-held secret gates every source read the agent makes (D3(e))"
  read: that stage is entered with a Pipe-held secret of its own, in the
  same header pair, which also admits a dataset read made in the stage; the
  ordinary read keeps D3(e)'s secret (D3(e)).
  *Amended by the maintainer's decision of 2026-12-10 (the build's wording
  confirmed by the maintainer 2026-12-19):* D6's "Where content may live" binds
  what product code writes; a person may carry a state-of-play
  draft to the site repository (the note under D6 states the strip key and its
  premise).
  **Amendment PROPOSED 2026-12-11, not accepted:** a second source-address
  topology, in which the site permits the read-only ID from the addresses of
  the worker nodes the bridge may run on, for a site that cannot get a
  dedicated egress address; see "Amendment (proposed 2026-12-11)" at the end.
  D4, D5, D8(b), E3, G2 and G5 stand as written until the maintainer accepts
  it. **Amendment PROPOSED 2026-12-12, not accepted:** a member listing of a
  library on the library list, and a data set's attributes on a read; see
  "Amendment (proposed 2026-12-12)" at the end. D1, D2, D7, G1, decided point 3
  and follow-up 3 stand as written until the maintainer accepts it.
  **Amendment accepted 2026-12-24:** a search for data set names by a pattern whose
  first qualifier is written out; see "Amendment (proposed 2026-12-24)" at the end. It amends D1, D2
  and D7; G1 stands.
  **Amendment accepted 2026-12-24:** a search inside one long data set; see "Amendment (proposed
  2026-12-24): the lines of a long data set" at the end. It amends D1, D2 and D7.
  *Wording only, 2026-12-11, no decision changed:* where this record
  describes what the site does, it names the site's security product
  generically (RACF, ACF2 or Top Secret); RACF names (`JESSPOOL`, `JESJOBS`,
  terminal aliases) stay only as examples marked as such. The dated "Decided
  open points" table keeps the 2026-11-21 decisions as they were worded.
- **Context:**
  - The maintainer ranks read-only access to the site's z/OS as the most
    useful next capability (2026-11-18), starting with **dataset reads** of
    shared libraries (for example a PARMLIB, a PROCLIB, team JCL, REXX and
    source libraries), so an answer can explain the site's actual members with
    the manuals.
  - The site has no z/OSMF; it has FTP. The maintainer expects the site to
    offer **plain FTP only** (no FTPS or AT-TLS). SMF and syslog provide job
    completion codes and step summaries, not actual job logs, and IronStream
    job-log forwarding to Splunk is not yet working; the pilot
    therefore also approves opt-in `job_status` and DD-scoped `jes_spool_read`
    behind an operator tool allowlist (default: `dataset_read` only).
  - ADR-0003 approves only `job_status` and leaves `dataset_read`, `uss_read`
    and `jes_spool_read` unapproved until an amendment sets their scope,
    screening and byte cap. ADR-0011 says the bridge's shared credential "does
    not qualify" for users, because mainframe entitlements differ per user.
  - State at d2bdcba8 (audited for the build): the bridge (`src/mainframe_rag/mcp/bridge.py`),
    client (`src/mainframe_rag/agent/zowe_mcp.py`) and planner
    (`src/mainframe_rag/agent/live_state.py`) exist, default-off, never
    connected to a real system. Gaps for the build to close: (1) FTPS builds an
    unverified TLS context; passive mode (`ftp.set_pasv(True)`) is not set
    explicitly; no dataset allowlist; a PDS name without a member falls back to
    `NLST` member listing; `jes_spool_read` lacks `TYPE A`, `LIST` prefix
    verification and `JESMSGLG`/`JESYSMSG` DD scoping; logon failures are
    retried; no content screening; no answer-path wiring or feedback
    suppression; no deployment; all four tools register unconditionally; the
    Docs path carries no pseudonymous audit attribution.

## Current Effective Contract

*Summary as of 2026-12-19 (incorporating the 2026-12-09 whole-library allowlist, 2026-12-10 state-of-play note, 2026-12-16 FTP name-form auto-discovery and ADR-0017/ADR-0018 amendments). Full decisions, guarantees and amendment trail remain below.*

- **Accepted & available (off by default; `ZOS_READ_ENABLED=false`, gated by D8 reactivation):**
  - **Operations & allowlists (D1, D2, D7):** `MCP_ENABLED_TOOLS` (`ZOS_READ_ENABLED_TOOLS`) defaults to `dataset_read` only; opt-in `job_status` and DD-scoped `jes_spool_read` (`JESMSGLG`/`JESYSMSG` only) require verified z/OS spool/submission guardrails; `uss_read` stays unapproved. Targets must match exact names in `ZOS_READ_DATASET_ALLOWLIST` or exact `DSN(MEMBER)` of a library in `ZOS_READ_LIBRARY_ALLOWLIST` (amended 2026-12-09); bare PDS reads are refused. Name-form auto-discovery (`ZOS_FTP_DATASET_FORM` / `ZOS_FTP_MEMBER_FORM=auto`, decided 2026-12-16) tries known quoted forms once per process until first match; unset/fixed stays one command.
  - **Identity, role & caller guards (D3, E3):** one dedicated READ-only z/OS ID under named exception E3 (all Open WebUI sign-in and admin roles must be in `ZOS_READ_APPROVED_ROLES`); render/deploy refuse any agent Route (console Route retired by ADR-0018), disabled agent NetworkPolicy or extra `allowedNamespaces`, and suppress monitoring-namespace ingress while reads are on. Ordinary reads require `ZOS_READ_PIPE_SECRET` + non-authorizing HMAC `X-Zos-Audit-Tag` (`RAG_ZOS_AUDIT_TAG`, confirmed 2026-12-19); tool-research reads use ADR-0017's mode secret (confirmed 2026-12-19).
  - **Bridge topology, transport & breaker (D4, D5, D9):** standalone `ClusterIP` Deployment (`app: rag-mcp-ftp`, `restricted-v2`), bearer auth + `app: rag-agent`-only ingress NetworkPolicy, explicit `ftp.set_pasv(True)`, one cluster-admin `EgressIP` bound in the site security product to the ID, pinned transport (`ftps` verified fail-closed or owner-accepted `plain`, no downgrade), and per-process 530 logon-failure breaker; an optional per-process FTP session cap `ZOS_FTP_MAX_SESSIONS` (unset or 0: no limit; [deploy](../deploy.md#zos-session-cap)); each tool call ends at a total deadline equal to the agent's `ZOWE_MCP_TIMEOUT_S` from its arrival (rendered as `MCP_FTP_CALL_TIMEOUT_S`, no key of its own), and the bridge closes the FTP control connection after every call, `QUIT` answered or not ([deploy](../deploy.md#zos-call-deadline)).
  - **Content & feedback boundary (D6):** `TYPE A` text (`latin-1` default), trailing-blank strip, 256 KiB cap (head/tail windowing for job logs with open-key redaction), screened and delimited as `[z/OS observation]`. Product code never writes read content to logs, traces, Qdrant or feedback (`_record_feedback` suppressed and `Answer reference:` omitted on observation turns/histories; `STATE_OF_PLAY_ZOS_STRIP_ENABLED=false` by default, confirmed 2026-12-19).
- **Still proposed (off by default; not yet accepted by the maintainer):**
  - **Tool groups and no name lists (proposed 2026-12-22, built):** `ZOS_TOOL_GROUPS` replaces `ZOS_READ_APPROVED_ROLES`, and the word `security-product` may stand in place of a list ([amendment](#amendment-proposed-2026-12-22-tool-groups-and-no-name-lists)).
  - **The lists shown to the tool-research planner (accepted 2026-12-23, off by default):** the entries that fit, to permitted callers only; the lists' authority is unchanged ([ADR-0017](0017-tool-directed-research.md#amendment-accepted-2026-12-23-the-sites-names-and-corrections-for-the-planner)).
  - **A member read with the members it uses (accepted 2026-12-24, built, off by default):** one tool-research call may read up to 12 members, each by this record's checks as a read of its own; D1, D2 and G1 stand ([ADR-0017](0017-tool-directed-research.md#proposed-amendment-a-member-is-read-with-the-members-it-uses)).
  - **Logon stop (proposed 2026-12-22, built):** after a refused logon none is sent until an operator acts; the former cool-down let one more through every 15 minutes ([amendment](#amendment-proposed-2026-12-22-a-refused-logon-stops-all-logons)).
  - **Worker-node egress topology (proposed 2026-12-11):** worker-node addresses as a second topology beside `EgressIP` (`ZOS_BRIDGE_NODES` node affinity, empty by default).
  - **Spool read by DD name (proposed 2026-12-20):** `jes_spool_read` takes `ddname` (`JESMSGLG` or `JESYSMSG`) in place of `spool_id`; same scope (ADR-0017's job tools).
  - **Library member listing & dataset attributes (proposed 2026-12-12):** `member_list` fifth operation (off unless named in `ZOS_READ_ENABLED_TOOLS`) and `ZOS_READ_DATASET_ATTRIBUTES` (`MCP_DATASET_ATTRIBUTES`, default `false`).
  - **Data set names by a pattern (accepted 2026-12-24, built):** `dataset_list`, sixth operation, off unless named in `ZOS_READ_ENABLED_TOOLS`; the first qualifier is written out ([amendment](#amendment-proposed-2026-12-24-data-set-names-by-a-pattern)).
  - **Lines of a long data set (accepted 2026-12-24, built):** `dataset_lines`, off unless named in `ZOS_READ_ENABLED_TOOLS` ([amendment](#amendment-proposed-2026-12-24-the-lines-of-a-long-data-set)).
  - **Several z/OS systems (accepted 2026-12-25, built, off by default):** one connector for each z/OS service user, from `ZOS_SYSTEMS_FILE` ([amendment](#amendment-proposed-2026-12-24-several-zos-systems)).
  - **Hebrew written onto a name (proposed 2026-12-25, built):** no part of the name ([amendment](#amendment-proposed-2026-12-25-hebrew-written-onto-a-name)).

## Decision

1. **D1, approved pilot operations, one route.** Three read-only operations are
   approved for this pilot only, all gated behind the bridge's
   `MCP_ENABLED_TOOLS` allowlist (D7; **default: `dataset_read` only**; opt-in
   `dataset_read,job_status,jes_spool_read` once z/OS spool access rules (RACF
   example: `JESSPOOL`) and submission blocks are verified). `uss_read` remains unapproved. All pilot
   reads run on the Docs path (the docs Pipe to the agent's chat and answer
   routes), planned by the existing deterministic planner
   (`src/mainframe_rag/agent/live_state.py`). The model never chooses a read,
   and manual, retrieved or model text never names one: the target comes from
   the user's question and must pass D2. *(Amended by
   [ADR-0017](0017-tool-directed-research.md) D1 and D3: in its stage only,
   the model may name a target, checked by the same D2.)* The Docs model stays tool-free
   (ADR-0010 TD1).
2. **D2, target scope: operator allowlists, exact targets and DD scoping.**
   - **`dataset_read` (default):** the operator maintains an allowlist of exact
     dataset or PDS-member names (`ZOS_READ_DATASET_ALLOWLIST`) and, beside
     it, a library list of exact partitioned dataset names
     (`ZOS_READ_LIBRARY_ALLOWLIST`). A library entry admits a request for any
     one exact member of that library, `DSN(MEMBER)`; it is a whole name with
     no member, never a wildcard, pattern or qualifier prefix, and it admits
     neither the bare library nor any other dataset. Anything on neither list
     is `denied` with no FTP command sent. Each qualifier and the member are
     validated before any FTP command: wildcards, relative GDG references,
     quotes and names outside the lists are refused, including by case, quoting
     or member tricks. Each read stays one `RETR` of one named dataset or
     member. *(Amended 2026-12-09 by the maintainer: the library list; before,
     every member had to be listed by exact name.)*
     *(Decided 2026-12-16 (maintainer), asked whether the agent should discover
     the working name form at run time against this rule's one command and no
     retry: "I want it. It's read only, so why not?" and "With limited
     exploration of course, tunable in the site (relevant to all tool calls
     exploration)". Amended: with `ZOS_FTP_DATASET_FORM` or
     `ZOS_FTP_MEMBER_FORM` set to `auto`, until a form of that kind has
     succeeded in the bridge process, one read, entry `LIST` or member `LIST`
     may send its one named command in each known form of the kind
     (`src/rosetta/mcp/name_forms.py`), in a fixed order, once each, on the same
     session and for the same validated and allowlisted name, moving on only when the server permanently refused the `RETR` or `LIST` that carries the name, before any data of that transfer arrived, with a reply outside the 53x family (logon, account and security states). A
     refusal of any other command (`TYPE`, `PASV`, `EPSV`, `SITE`), a final
     reply after the data, a 53x reply, a timeout, a transient reply, a socket
     or TLS failure or the breaker ends it as before, with today's answer. The first success that names the target fixes the form for the
     process; from then on each command is one command again and a refusal is
     final. When every form is refused nothing is learned and the answer is
     `not_found` if any form was refused as not found, else the default form's.
     Every known form is a fully quoted name of that one data set, so no
     attempt names data the allowlists do not name, and no extra logon is made.
     The bound is the number of known forms (two for a data set, four for a
     member) per command, so at most six named commands for one member read with
     attributes on or one `member_list`; each refused one is a request z/OS may
     log for the service user. The site tunes it by choosing `auto` or a fixed
     form.
     A fixed or unset key keeps this rule as written.)*
   - **PDS member listing excluded (decided 2026-11-21, point 3):** a PDS name
     without an explicit member is refused (no `NLST` fallback); revisit after
     the dry run.
   - **Opt-in `job_status` and `jes_spool_read` (decided 2026-11-21, Option
     4A):** `job_status` uses `SITE FILETYPE=JES` + `LIST` and `jes_spool_read`
     uses `SITE FILETYPE=JES` + `RETR <JOBID>.<spool_id>` (with explicit
     `TYPE A`, windowed to the byte cap as D6 states). Both require an exact target (`JOBnnnnn`, or exact
     `job_name`/`owner` where supported) checked against a bridge-side
     jobname/owner prefix allowlist verified via `LIST` before any `RETR` (no
     arbitrary wildcards such as `PAY*`). `jes_spool_read` is DD-scoped to
     `JESMSGLG` and `JESYSMSG` only — `JESJCL`, `SYSPRINT` and `SYSOUT` are
     excluded to preserve E3 sensitivity and avoid hitting the 256 KiB cap.
     Any off-allowlist job, prefix or DD is `denied` with no `RETR`.
     *Amended 2026-12-23, accepted by the maintainer the same day:* a job id is `JOB` and five
     digits or `J` and seven, as the z/OS 2.2 and 3.2 manuals give it (JES2 and
     JES3 choose by the number, JES2 for all jobs of a complex at once), compared
     by number; six or seven digits after `JOB` are sent in the second form.
     Known completions are `RC=` and `ABEND=` with a code, `JCL ERROR`,
     `SYS FAIL`, `-DUP-` and `-HELD-`; other text is shown as listed, in safe
     characters. What a list leaves out (rows of other kinds, unread lines, the
     server's own `JESENTRYLIMIT`) is counted, said, and makes the result a part.
     *Accepted 2026-12-24:* the class of a row may be
     blank, so a word is the class only in the class column and when the rest of
     the row is understood with it; a word that the row does not settle is shown
     as class or completion.
     *Accepted 2026-12-25:* z/OS refuses a job filter with
     code 200 and keeps the old one. A filter is confirmed by the plain acceptance
     of its `SITE` or by the reply to `LIST`, which names the filters in force and
     decides when the two differ. Without all filters confirmed a job that was
     listed and fits the request is shown, a list by name and owner says that it
     may be incomplete, and no job is called absent: with none to show the call is
     `jes_unavailable`. A refused job log counts as a refused name whatever the
     filters said. The bridge keeps no list of
     who may filter: the security product decides. No command and no logon is added.
     *Proposed 2026-12-20, pending the maintainer:* `jes_spool_read` may
     name `ddname` (`JESMSGLG` or `JESYSMSG`) instead of `spool_id`,
     exactly one of the two. The bridge then reads the lowest spool id its
     `LIST` of the job gives that DD among the ids `spool_id` may name (1
     and up), the same `LIST` and checks first; a job without such a row of
     that DD is `not_found`, and any other DD name is `denied` with no
     command. The scope is unchanged: the same two DDs, no wildcard,
     no listing by prefix.
3. **D3, one dedicated READ-only ID (named exception E3 to ADR-0011), role and
   caller guards, and pseudonymous audit attribution.** The bridge logs on with
   one dedicated z/OS user ID, defined in the site's security product (RACF,
   ACF2 or Top Secret) and mounted from a Secret, never in git, flags or logs.
   *Premise* (maintainer, 2026-11-18; extended to opt-in JES scope 2026-11-21):
   every user who can sign in to Open WebUI is on the mainframe team and can
   already read every allowlisted dataset — and, when JES tools are opted in,
   `JESMSGLG`/`JESYSMSG` for the approved team jobname/owner prefixes — with
   their own ID. So the pilot returns nothing a caller could not read directly,
   which is ADR-0011 D1's rule. Guards:
   - (a) **Premise review:** the premise is re-checked, and recorded at the
     site, whenever the sign-in groups, the dataset allowlist or library list
     (D2), the JES prefix allowlists, or team membership change (a departing person is also demoted or deleted
     in Open WebUI, see G2).
   - (b) **Role guard:** render and deploy refuse enabling reads unless every
     value in `OPENWEBUI_OIDC_ALLOWED_ROLES` and `OPENWEBUI_OIDC_ADMIN_ROLES`
     is in an approved-roles setting for z/OS reads (named by the build), because
     an admin role alone signs a user in.
   - (c) **Readers outside signed-in team members (decided 2026-11-21, point
     6):** render and deploy refuse enabling reads when `AGENT_ROUTE=true`,
     `AGENT_NETWORK_POLICY=false`, or extra `allowedNamespaces` are set. Open
     WebUI admins are bound by E3's premise and a pilot runbook rule against
     sharing observation-bearing chats (bounded by the admin role limit,
     ADR-0007 S3).
     *Amendment ([ADR-0018](0018-retire-operator-console.md) (accepted 2026-12-03)):*
     the console Route is retired. When its removal ships there is no
     `AGENT_ROUTE` to refuse; the Route exposure check, which refuses any
     Route to the agent Service, and the two remaining refusals forbid the
     same reader, and E3, G2 and decided point 6 read accordingly.
     *Amendment (maintainer decision 2026-11-28):* a fourth
     cross-namespace path, `METRICS_ENABLED=true` admitting the monitoring
     namespaces (`network.openshift.io/policy-group: monitoring` and
     `openshift-user-workload-monitoring`) to the agent port that also serves
     `/v1/chat` and `/v1/answer`, is closed while reads are on: the agent
     NetworkPolicy then renders no monitoring rule and the chart renders no
     agent ServiceMonitor (validate and deploy print a fixed notice). Metrics are
     not refused: `/metrics` stays on for in-namespace scrapes, such as the
     bundled collector, through the same-namespace rule. Serving metrics on a
     separate port (so the platform scrape could return) is its own follow-up.
   - (d) **Audit attribution on the Docs path (decided 2026-11-21, point 1):**
     because a shared z/OS ID behind a single `EgressIP` cannot distinguish
     individual users in z/OS SMF logs, the docs Pipe sends a keyed HMAC (with
     a site Secret, as ADR-0010 TD5 does for Splunk) of the Open WebUI user ID
     as a non-authorizing audit field. The agent logs it with the request ID,
     tool/target name, outcome and byte count. It never authorizes anything
     (any caller reaching the agent's port could forge it; NetworkPolicy limits
     that to the namespace) and leaves "the Pipe declares no
     `__oauth_token__`" intact. This amends ADR-0003's audit-record clause,
     ADR-0007 V2's Pipe parameter rule (`__user__`) and ADR-0007 R3.
     *(Built in the build's Pipe slice; the [Pipe contract](../agent.md#openwebui-docs-pipe)
     owns the construction.)* Four choices of that slice (confirmed by the maintainer 2026-12-19): (a) a separate Pipe switch, `RAG_ZOS_AUDIT_TAG`, rather
     than a tag derived from reads being on (the chart sets the switch
     exactly when reads are on; since (e) the agent reads only for a request
     that carries a tag, so no read is logged without one); (b) fail closed
     (no agent call) with the switch on and no usable key; (c) fail closed
     with no user id; (d) the header name `X-Zos-Audit-Tag` and its
     untruncated 64 lower-case hex HMAC-SHA256 form.
   - (e) **Reads only for requests carrying a Pipe-held secret (amendment,
     maintainer decision 2026-11-28).** The agent's `/v1/chat`,
     `/v1/chat/completions` and `/v1/answer` take no credential, so without
     this any pod in the deploy namespace, or anyone who can exec or
     port-forward there, could trigger an unattributed read. With reads on,
     the agent plans a read (live or dry run) only for a request that carries
     a secret the docs Pipe holds and exactly one well-formed audit tag:
     - *The secret:* one operator-created Secret (its own, never the z/OS ID,
       bridge-bearer or audit-key Secret; data key `pipe-secret`, at least
       32 of A-Z a-z 0-9 _ -), referenced by both the agent
       (`ZOWE_MCP_PIPE_SECRET`) and Open WebUI (`RAG_ZOS_PIPE_SECRET`); never
       in git, values, flags, logs or traces. The Pipe sends it as
       `X-Zos-Pipe-Secret` beside the tag. The agent compares it in constant
       time (`hmac.compare_digest` over SHA-256 digests of both sides).
     - *Silent refusal:* a missing, wrong or malformed secret, or a missing or
       malformed tag, gives no read and no error: the response is
       byte-identical to a reads-off response for the same question (no
       "denied" line, no response field, no history notice), and nothing is
       logged or traced about it, since such a caller is not entitled to learn
       that a read was possible.
     - *Fail closed:* reads on with no secret reference are refused at render
       and at deploy preflight (which also checks the key and its shape), and
       an agent without a usable secret plans no read for anyone.
     - *Scope:* the secret gates dataset reads and nothing else; every other
       route and the manuals answer ignore it. Caller authentication for the
       agent as a whole and per-user identity stay out of scope (follow-up 1).
       *(Amended by [ADR-0017](0017-tool-directed-research.md) D4, whose
       entry rule the maintainer decided 2026-12-08; this build wording was
       confirmed by the maintainer 2026-12-19: a dataset read made inside an admitted
       tool-research turn is admitted by that mode's own Pipe-held secret,
       sent in this header pair, and by this section's deployment guards (a)
       to (d); this secret is neither asked for nor accepted on such a
       request. Revoking it stops the ordinary read only.)*
     - *The tag stays non-authorizing:* its value is never compared or
       trusted, and a forged tag reads exactly as a genuine one. Requiring
       its presence makes every read attributable; it grants nothing.
     - *Holders and rotation:* the agent and Open WebUI pods, readers of the
       Secret in the namespace, and Open WebUI admins (functions run code in
       that pod), all inside E3's premise. Rotation changes the Secret and
       restarts both Deployments (each reads it at start); until both run
       the new value, reads do not happen and answers continue as with reads
       off ([deploy](../deploy.md#zos-read-deploy)). Byte-identity has one
       cost there: a follow-up in an observation-bearing chat gets no marker
       line, so once trimming drops the marked turns a later turn can reach
       the feedback store, exactly as with reads off (D6's history check
       still holds while the marker is in the history).
     - *For the site security owner:* the agent has no login; access to
       dataset content is limited by network policy to the deploy namespace,
       and reads additionally require a Pipe-held secret.
4. **D4, z/OS-enforced read-only, standalone bridge topology, stable egress
   identity and bridge caller auth (decided 2026-11-21, Option A, point 2 and
   Option 4A).**
   - **z/OS controls own read-only:** the site owns, and records before the
     pilot, that the dedicated ID has READ access to the allowlisted
     datasets and nothing wider, and cannot submit jobs or write over FTP (site
     FTP and security-product controls). The bridge's pinned verb set (ADR-0003) and
     allowlists are defence in depth.
   - **Mandatory z/OS guardrails before opting in JES tools (Option 4A):**
     (a) hard-block JCL submission on z/OS (`STOR`/`PUT` under `FILETYPE=JES`
     blocked by the security product and the FTP server's command exit (RACF
     example: `JESJOBS` profiles; the `FTCHKCMD` exit), in addition to the
     bridge's pinned verb allowlist); (b) `JESINTERFACELEVEL=2` plus scoped
     spool READ rules in the security product restricted to the approved team
     jobname/owner prefixes (RACF example: `JESSPOOL` profiles, never
     `JESSPOOL *`); (c) DD-scoped `JESMSGLG` and `JESYSMSG` only (D2);
     (d) bridge-side prefix allowlist verified via `LIST` before `RETR`,
     explicit `TYPE A`, and D6 screening.
   - **Standalone in-cluster Deployment (Option A):** the FTP bridge runs as a
     standalone in-cluster Deployment (`ClusterIP`-only, `restricted-v2`, label
     `app: rag-mcp-ftp`).
   - **Stable egress IP & the ID's binding to it (Option A):** as a
     one-time cluster-admin / platform prerequisite, the site allocates **1
     OpenShift `EgressIP`** (`k8s.ovn.org/v1`) scoped via `podSelector`
     strictly to the FTP bridge Deployment (`app: rag-mcp-ftp`) — **not**
     `rag-agent` and **not** namespace-wide. The Helm chart does **not** render
     the cluster-scoped `EgressIP` CR; the namespace admin and chart own the
     bridge Deployment, z/OS ID Secret and `NetworkPolicy` day-to-day. The
     site's security product binds the dedicated READ-only pilot ID
     exclusively to that single `EgressIP` (RACF example: the registered
     Rosetta terminal alias mapped to it), strengthening E3 as defence in
     depth.
   - **Explicit passive mode and egress firewall (Option A):** the bridge sets
     explicit passive mode (`ftp.set_pasv(True)`), mandatory behind `EgressIP`
     SNAT. The bridge egress `NetworkPolicy` and site firewall allow egress
     only to cluster DNS and the single z/OS LPAR IP on TCP 21 and the site's
     known `FTP.DATA` `PASSIVEDATAPORTS`.
   - **Bridge caller authentication (point 2):** callers authenticate to the
     bridge with a bearer secret (matching the feedback service pattern,
     ADR-0005), in addition to an ingress `NetworkPolicy` admitting
     `app: rag-agent` pods only. Render/deploy refuses enabling the bridge
     without both.
5. **D5, transport (decided 2026-11-21, point 5).**
   - **Plain FTP is the expected pilot transport.** It needs the site security
     owner's written acceptance, recorded at the site before the first live
     read. Residual risk, stated plainly: the dedicated ID's password and the
     returned dataset or spool text cross the network unencrypted between the
     cluster and z/OS. Mitigations: the ID is READ-only on the allowlisted
     scope only and bound in the security product to the bridge's single
     `EgressIP` (D3, D4), so a captured password cannot log on from outside
     that `EgressIP` and reaches only data every team member can already read;
     job submission and writes are blocked by site controls (the security
     product and the FTP command exit; RACF example: `JESJOBS`, `FTCHKCMD`);
     egress goes only to one LPAR IP on TCP 21 and `PASSIVEDATAPORTS`; the
     password is rotated by the site and held only in a Secret. Team members already use plain FTP with their own, broader IDs;
     that is context, not justification.
   - **FTPS, when the site enables TLS:** the bridge verifies the server
     against the site CA and checks the host name, fails closed, and never
     presents an unverified session as FTPS (gap (1) under Context). Not a pilot
     blocker.
   - **Mode pinned by configuration (locked):** the operator pins either FTPS
     (verified, fail closed) or plain FTP (owner-accepted). No automatic
     FTPS-to-FTP downgrade fallback: an on-path attacker can make `AUTH TLS`
     fail, so a fallback gives plain-FTP exposure while looking like FTPS. The
     mode is chosen from a one-time, logon-free connectivity probe (whether
     `AUTH TLS` is offered and verifies against the site CA).
6. **D6, content handling and feedback suppression (decided 2026-11-21, Option
   7A).**
   - Text only (explicit `TYPE A` for both `dataset_read` and `jes_spool_read`),
     under the byte cap (`zowe_mcp_max_bytes`, 256 KiB default; hitting it is
     `truncated`), with a configurable code page (default `latin-1`, decided 2026-11-21: text-mode
     FTP output is a single-byte ASCII page, usually ISO8859-1 per the server's
     `SBDATACONN`; bytes above 0x7F such as `¬` are invalid UTF-8 and would decode
     to U+FFFD; a site with UTF-8 output sets `MCP_FTP_ENCODING=utf-8`).
   - Trailing blanks stripped (decided 2026-11-21): every text read sends
     `SITE NOTRAILINGBLANKS` and `SITE SBSENDEOL=CRLF` before `TYPE A`. An
     unconfirmed reply (202, a 200 carrying an unrecognized-parameter line, or
     a 5xx) is a capacity loss, not a security control: the read proceeds and
     the reply code alone is logged and set on the span.
   - Job logs windowed at both ends (decided 2026-11-21): `jes_spool_read`
     returns a spool file whole when its screened text fits the cap less 1 KiB
     for the frame; a longer one keeps its first quarter and last three
     quarters (module constants, no setting) around a gap marker, with the
     window facts repeated in the bridge-authored header and in
     `structuredContent`. The framed result fits `MCP_FTP_MAX_BYTES`, so the
     agent's head-only live cap keeps the tail and the END delimiter as long as
     `ZOWE_MCP_MAX_BYTES` is at least `MCP_FTP_MAX_BYTES` (both 256 KiB by
     default; nothing enforces the pairing across the two processes). A
     contiguous read is screened once as a whole and both parts are cut from
     it. With a gap, each part is screened on its own, and the tail from its
     first line start (after the retained ring's partial first line) that no
     redaction match can span, so its keys and values pair as whole-file
     screening pairs them and no value whose key fell in the gap survives.
     Whole lines are trimmed last.
     `MCP_FTP_SPOOL_STREAM_MAX_BYTES`
     (16 MiB) and `MCP_FTP_SPOOL_STREAM_MAX_S` (8 s at the agent's default
     15 s call timeout, the same share of a longer one) stop a longer stream, which returns the head with a
     stop marker; a `LIST` BYTE-COUNT above the byte ceiling reads the head
     only. `dataset_read` and `job_status` stay head-only.
   - *(2026-11-22 amendment.)* Open private key at a job-log gap:
     a private key still open at the tail start (its `BEGIN` line in the
     head, the gap or the ring's lead; tracked over every received byte) is
     redacted from the tail start to its `END` line, or to the end of the
     tail when it has none, as whole-file screening redacts it.
   - Screened before it reaches the prompt: control and bidi characters
     stripped, password-shaped strings redacted.
   - Framed as an untrusted, delimited observation block, cited distinctly from
     manuals with a fixed z/OS observation citation marker; it never grounds a
     manual citation.
   - ADR-0003's `acquired_at` and outcome vocabulary apply; every outcome other
     than `complete` is stated in the answer. No caching across requests;
     dry-run plans without calling.
   - **Where content may live:** in transit, in the prompt to the designated
     reasoning model; at rest, only the user's Open WebUI chat history, as user
     session state under ADR-0007 S1 to S4 (30-day purge). Never Qdrant, logs,
     telemetry, traces or the feedback store.
     *Amendment (maintainer decision 2026-12-10, that a write-up may be made from a chat
     that used a live z/OS read; the wording of this note and the strip key were confirmed by
     the maintainer 2026-12-19):* this rule binds what product
     code writes. A person may carry a state-of-play draft from a chat to the
     site repository, and a draft may hold text that an earlier answer quoted
     from a reading; product code writes read content to no repository, file or
     store. The draft is the agent's state-of-play mode
     ([agent contract](../agent.md#state-of-play)): with its strip key
     `STATE_OF_PLAY_ZOS_STRIP_ENABLED` off (the default) a chat that holds an
     observation is refused; with it on, code replaces each answer that read
     from z/OS by a line naming what was read and when before the model call,
     and what later answers quoted is not taken out. The key's premise, which the
     operator must hold before turning it on: every reader of the site
     repository may read the allowlisted libraries.
   - **Feedback and export boundary (Option 7A):** `FEEDBACK_ENABLED=true`
     stays enabled and working for all normal manual-only Docs turns; render
     and deploy do **not** refuse `FEEDBACK_ENABLED=true`. Instead,
     `_record_feedback` in `src/mainframe_rag/agent/app.py` is suppressed
     whenever the current turn invoked `fetch_live` **or** any prior message in
     `messages` carries the fixed z/OS observation citation marker, and the
     `Answer reference:` footer is omitted on observation-bearing turns. Such
     turns therefore never enter the 180-day `rag-feedback` SQLite DB, cannot
     collect free-text rating comments quoting z/OS data, and cannot reach
     `src/mainframe_rag/feedback/exchange.py` or the coding-agents VM
     (preserving ADR-0011). The pilot improvement loop relies on content-free
     structured telemetry plus human-distilled synthetic repro fixtures from
     30-day Open WebUI chats.
     *Amendment (accepted 2026-12-23; off by default):* with `FEEDBACK_LIVE_AND_FAILED_ENABLED` the suppression above ends for
     ordinary, research and tool-research turns: the answer written from a reading is an
     [ADR-0005](0005-answer-feedback-data-boundary.md) record with its own window, screening
     and export rule, and the turn shows its answer reference. The observation itself still
     never enters the feedback store; the read's target, outcome, time and size do.
     State-of-play turns stay out. G4 and decided point 7 read accordingly: the default
     export, the only one the coding-agents VM may get, holds no such record. With the key
     off this section stands as written.
7. **D7, the bridge registers only approved tools (decided 2026-11-21, Option
   4A).** The registered tool set is configured by `MCP_ENABLED_TOOLS`, a
   subset of the closed four: **default `dataset_read` only**; opt-in
   `dataset_read,job_status,jes_spool_read` once z/OS spool access rules (RACF
   example: `JESSPOOL`) and the submission hard-block are verified (D4, D8). `uss_read` remains unapproved
   and is refused even if named. The setting can only select within the
   approved pilot subset; a tool outside the closed four is still a new ADR.
   Calls to unregistered tools fail closed.
8. **D8, reactivation gate and phased rollout for this pilot.** ADR-0003's gate
   applies as follows:
   - (a) **Named investigation:** "explain the site's actual PARMLIB, PROCLIB
     and JCL members (and, once opted in, team job `JESMSGLG`/`JESYSMSG`
     diagnostics where Splunk lacks job logs) with the manuals";
   - (b) **Site prerequisites and written approvals:** before any live read,
     the source owner approves the read capability, the allowlist(s) and the
     transport in writing; platform/cluster-admin allocates the single
     `EgressIP` scoped to `app: rag-mcp-ftp`, registers that address in the
     site's security product and binds the dedicated READ-only ID to it (RACF
     example: its Rosetta terminal alias), and opens the firewall to the LPAR
     IP on TCP 21 and `FTP.DATA` `PASSIVEDATAPORTS`;
   - (c) **Phased validation:** first the logon-free transport probe
     (`--probe`), then the read-only site probe (below) in the bridge pod,
     then a `dry_run` plan without FTP calls, then one live `dataset_read` of
     an allowlisted member on a test LPAR through the agent (recorded with ids,
     outcome and bytes only). The site probe records the FTP server's
     `SBDATACONN` code page (`zos.stat_sbdataconn`), to confirm or override
     `MCP_FTP_ENCODING`:

     ```sh
     python -m mainframe_rag.mcp --site-probe --dataset <allowlisted member> \
       [--job-id <JOBnnnnn of an allowlisted team job>] [--receipt <writable path>]
     ```

     It makes one session and at most one logon attempt per run, with no
     retry (maintainer decision 2026-11-22, to protect
     the site account from lockout). A failed logon ends the run and the
     receipt is finished: exit 1 with the remaining checks `inconclusive`
     `not_reached`, or exit 3 with them `inconclusive` `probe_error` when
     the logon hit an unexpected error. A CR or LF in `MCP_FTP_USER` or
     `MCP_FTP_PASSWORD` is refused with exit 2 before any connection. The
     bound is per run: the probe uses its own threshold-1 breaker, not the
     running bridge's (D9), so every rerun is one more logon; rerun only
     after the cause is fixed. It sends no write, delete or job
     command (after logon: SITE, STAT, TYPE, PASV, RETR, LIST, ABOR, QUIT),
     and reads only the named allowlisted dataset and,
     with `--job-id`, that job's `LIST` and `JESMSGLG` after the bridge's
     prefix check. Its receipt is one JSON line per check (`pass`, `fail` or
     `inconclusive` with reply codes, counts and fixed reason codes, never
     text, names or hosts) plus a summary. Exit 0: no check failed; 1: a
     check failed; 2: refused to start (configuration or target); 3: stopped
     on an unexpected error, with the receipt still whole (finished checks
     kept, the rest `inconclusive` `probe_error`, the summary naming only
     the exception class). Record the receipt with the dry run. Opting in
     `job_status,jes_spool_read` in `MCP_ENABLED_TOOLS` waits until
     `zos.jes_interface_level2` and `zos.jes_spool_mapping` pass, and scoped
     spool READ rules and submission blocks are verified and recorded (a site
     check; RACF example: `JESSPOOL` profiles, never `JESSPOOL *`, and
     `JESJOBS`/`FTCHKCMD`).
   - (d) **Dry-run checklist.** The probe's checks answer:
     - `zos.tls` (verified `AUTH TLS` with `MCP_FTP_CA_FILE`, `PROT P`;
       `inconclusive` in owner-accepted plain mode), `zos.logon`,
       `zos.passive_data` (the first data connection, through
       `PASSIVEDATAPORTS`);
     - `zos.site_notrailingblanks` and `zos.site_sbsendeol`: the reply code and
       whether the bridge's rule (200 without "unrecognized") confirms the pin;
       `zos.jes_site_*` the same after `SITE FILETYPE=JES`. The strip covers
       fixed-format records only, and sequence numbers in columns 73 to 80
       defeat it;
     - `zos.stat_sbdataconn`: the network code page `STAT` reports for
       `SBDATACONN` against `MCP_FTP_ENCODING` (`inconclusive` when `STAT`
       does not report it in the assumed `SBDATACONN (file,network)` form);
     - `zos.dataset_read_ascii`: the read's bytes are translated text (no
       U+FFFD under `MCP_FTP_ENCODING`, no control bytes, at least 90%
       printable ASCII);
     - `zos.jes_filters` (accepted 2026-12-25): whether the job filters were
       confirmed; `settings` names the ones that were not;
     - `zos.jes_interface_level2`: the `LIST` header; `zos.jes_spool_mapping`:
       the listed `JESMSGLG` id returns a job log banner, not another DD's
       records (APAR PI98636); it names the form of the listed job id and of the
       completion, in closed words.

     Still a site check, judged from the receipt or by hand: the unit of the
     JES `LIST` BYTE-COUNT column (`zos.jes_spool_mapping` records
     `listed_byte_count` beside `received_bytes`; the bridge reads it as
     bytes for the stream-ceiling hint), and that a long
     `JESMSGLG`/`JESYSMSG` read returns its first and last lines within
     `MCP_FTP_SPOOL_STREAM_MAX_S` (`elapsed_ms`, `stream_complete`), recorded
     with ids, window and byte counts only.
9. **D9, logon-failure breaker.** A logon failure (FTP 530) gets its own code
   (named by the build) and stops further logons until an operator resets it or a
   cool-down passes, so repeated failures cannot revoke the ID. The breaker
   is per process: the D8(c) site probe holds its own and is bounded to one
   logon per run instead.
   **Proposed amendment (2026-12-22, built):** no cool-down; [a refused logon stops all logons until an operator
   acts](#amendment-proposed-2026-12-22-a-refused-logon-stops-all-logons), and the probe shares the bridge's count.
   **Amendment (accepted 2026-12-24, off by default):** An investigation (ADR-0017) ends at the first refused logon, for all
   sources, and after two names that z/OS refused in libraries not read before in the same round.

## Shared credentials (replaces ADR-0011's z/OS row for the pilot)

| Credential | Class | What it reaches, and the premise |
|---|---|---|
| E3. z/OS bridge's dedicated READ-only ID (this ADR, D3, D4) | Named exception, pilot only | The allowlisted datasets via `dataset_read` (default), and — when opted in via `MCP_ENABLED_TOOLS` — `job_status` and `JESMSGLG`/`JESYSMSG` spool reads for the approved team jobname/owner prefixes only; read-only, bound in the site's security product exclusively to the bridge's single `EgressIP` (D4; RACF example: its Rosetta terminal alias). Premise: every user who can reach reads through the product (every Open WebUI sign-in and admin role; `AGENT_ROUTE=true`, `AGENT_NETWORK_POLICY=false` and extra `allowedNamespaces` are refused, and admins are bound by this premise and the pilot no-share runbook rule) is on the mainframe team and can already read every allowlisted dataset and opted-in JES prefix. If a wider group signs in, or a dataset or job prefix some team member cannot read joins the list, this needs a new decision first |

## Guarantees and what establishes them

| Guarantee | State that establishes it | Who can change that state | Valid for | What forbids the counterexample |
|---|---|---|---|---|
| G1. Only allowlisted exact targets (exact names, or exact members of listed libraries, and allowed JES prefixes/DDs) are read | The operator dataset allowlist, the library list (one named member of an exactly named library; amended 2026-12-09) and exact-name validation (no PDS-without-member `NLST`), plus for opt-in JES tools the jobname/owner prefix allowlist verified via `LIST` and `JESMSGLG`/`JESYSMSG` DD filter before `RETR` (D2) | The operator, through a deployed release; for a listed library, also whoever can add, rename or alias members in it on z/OS | Until an allowlist changes, or for a listed library until its member set changes | **Required of the build:** bypass tests (case, quotes, PDS-without-member, GDG, wildcard, `PAY*` prefix, `JESJCL`/`SYSPRINT`/`SYSOUT` DD rejection, and for the library list: a library that is a prefix of another name, a name one qualifier longer or shorter, a member of a dataset listed only by exact name, a library entry naming a member or a wildcard) against a fake FTP proving no forbidden command or `RETR` was sent |
| G2. No sign-in holder or unapproved caller reads data they could not read themselves | The premise (D3), the approved-roles guard (`OPENWEBUI_OIDC_ALLOWED_ROLES` and `OPENWEBUI_OIDC_ADMIN_ROLES`), render refusals (`AGENT_ROUTE=true`, `AGENT_NETWORK_POLICY=false`, extra `allowedNamespaces`), the docs Pipe's read secret on every read (D3(e)) (*The build's wording (2026-12-08; confirmed by the maintainer 2026-12-19):* on every ordinary read (D3(e)) and the mode's own on a read made in tool research (ADR-0017 D4)), bridge bearer auth + `app: rag-agent`-only ingress NetworkPolicy (D4), and the ID's scope in the site's security product + its binding to the `EgressIP` (D4) | The identity team (who holds a role); the operator (role lists, chart values, Secrets); cluster-admin (`EgressIP`); the site (security-product scope, address binding, team membership) | Until a role list, group, allowlist or binding changes. A person removed from the group keeps an open session up to its expiry (8 hours) and their API keys keep the old role until the account is demoted or deleted in Open WebUI ("Revocation window" in [deploy](../deploy.md#docs-front-end)) | **Required of the build:** render refusal tests for roles, `AGENT_ROUTE`, `AGENT_NETWORK_POLICY`, extra `allowedNamespaces`, and missing bridge auth/NetworkPolicy; bridge 401/403 tests without bearer token; the site premise and security-product binding record. Group membership in the IdP is not checked by this repository. **D3(e):** a request without the Pipe's secret and a tag is byte-identical to reads off on every Docs route (`tests/test_chat_api.py`), the gate's unit tests (`tests/test_mcp_agent.py`), the Pipe's header tests (`tests/test_openwebui_docs_pipe.py`), render and preflight refusals, and the Kind lane's bypass turns |
| G3. Nothing is written or submitted | Site controls on the ID (D4: dataset READ-only, plus `STOR`/`PUT` under `FILETYPE=JES` hard-blocked by the security product and the FTP command exit before JES opt-in; RACF example: `JESJOBS`/`FTCHKCMD`); the bridge's pinned verbs and `MCP_ENABLED_TOOLS` default | The site security owner; bridge code and config, through a release | Standing | Pinned verb test (`tests/test_mcp_ftp_bridge.py`); `MCP_ENABLED_TOOLS` refusal tests; the site's security-product/`FTCHKCMD` verification record. The verb pin alone is not the control |
| G4. Content stays out of logs, telemetry, Qdrant, feedback DB and agent-VM exports, as far as product code writes them (amended 2026-12-10, D6: a person may commit a draft that quotes an earlier answer) | D6: the bridge and agent log ids, HMAC audit tag, counts and codes only; `_record_feedback` in `src/mainframe_rag/agent/app.py` is suppressed and `Answer reference:` is omitted when the turn called `fetch_live` or any prior message in `messages` carries the fixed z/OS observation citation marker (Option 7A) | Product code, through a release | Standing | **Required of the build:** tests proving logs/telemetry carry no observation text, `_record_feedback` and `Answer reference:` are suppressed on both live-fetch turns and observation-history follow-ups (never reaching `rag-feedback` SQLite or `src/mainframe_rag/feedback/exchange.py`), while manual-only turns still record feedback normally when `FEEDBACK_ENABLED=true` |
| G5. Bridge egress uses one stable IP and explicit passive mode | Cluster-admin `EgressIP` (`k8s.ovn.org/v1`) scoped via `podSelector` to `app: rag-mcp-ftp` only; `ftp.set_pasv(True)` in bridge `connect()`; bridge egress `NetworkPolicy` and site firewall restricted to DNS + LPAR IP on TCP 21 and `PASSIVEDATAPORTS`; the ID's binding to that address in the security product (D4) | Cluster-admin (`EgressIP`); namespace admin (Deployment label, `NetworkPolicy`); site network/security owners (firewall, address binding) | Standing, until `EgressIP`, label or firewall changes | **Required of the build:** unit test pinning `set_pasv(True)` in `mcp/bridge.py`; chart render test proving no `EgressIP` CR is emitted and egress `NetworkPolicy` targets `app: rag-mcp-ftp` on TCP 21 + `PASSIVEDATAPORTS` only; site test-LPAR verification of the address binding (RACF example: the Rosetta terminal alias) |

## Amendments and unchanged clauses

| Record | Was | Now |
|---|---|---|
| ADR-0003 decision 2 | Only `job_status` approved; `dataset_read` and `jes_spool_read` unapproved without amendments | Approves `dataset_read` (default) plus opt-in `job_status` and DD-scoped `jes_spool_read` (`JESMSGLG`/`JESYSMSG` only) for this pilot under D1 to D9 (`MCP_ENABLED_TOOLS`); `uss_read` stays unapproved |
| ADR-0003 decision 3 | Per-caller target authorization by the agent (the `denied` check), one shared SAF credential | For pilot reads: the allowlists/DD scope (D2) plus E3's premise and guards (D3, D4) replace per-caller authorization; off-list targets are `denied` with no call or `RETR` |
| ADR-0003 decision 6 | `unavailable` covers `timeout`, `jes_unavailable`, `upstream_error`, `not_configured` | Adds a logon-failure code (D9) |
| ADR-0003 decision 8 | Plain FTP a recorded risk; FTPS where AT-TLS exists | D5: plain FTP is the expected pilot transport with written owner acceptance (bounded by `EgressIP` terminal binding); FTPS must verify the server; mode pinned by config, no downgrade fallback |
| ADR-0003 security boundary, audit-record clause | Request id, route, tool names, byte counts and a fixed degradation code only | Adds a non-authorizing keyed HMAC of the Open WebUI user ID on the Docs path (D3(d), point 1) plus target name/outcome |
| ADR-0003 security boundary, "the client allowlist equals the bridge registry" | Client allowlist and bridge registry are the same four | The bridge registers `MCP_ENABLED_TOOLS` (default `dataset_read` only; opt-in adds `job_status,jes_spool_read`; D7); the client allowlist and closed four stay as pinned; calls to unregistered tools fail closed |
| ADR-0003 "Required of the answer-path wiring" list | Includes the per-caller `denied` check | For the pilot, replaced by D2, D3 and D4; screening, delimiting, distinct citation and fixed errors stay required (D6), built in Follow-up 5 |
| ADR-0003 reactivation gate | One implementation (the first live-state observation in the answer flow) wires `job_status` | D8 states the pilot investigation, site prereqs (`EgressIP`, the ID's binding to it, spool rules and submission blocks for JES opt-in; RACF example: `JESSPOOL`/`FTCHKCMD`) and approvals; Follow-up 5 builds it |
| ADR-0011 policy matrix, z/OS, user class | ADR-0003; shared credential does not qualify | `dataset_read` (default) and opt-in `job_status` / DD-scoped `jes_spool_read` through E3, pilot only. Agent class: still none; rated-case export boundary preserved by Option 7A (D6) |
| ADR-0011 shared credentials, z/OS row | Does not qualify | Named exception E3 (table above), pilot only, strengthened by the ID's binding to the `EgressIP` in the security product (D4). Per-user access stays the target (follow-up 1) |
| ADR-0005 decision scope & answer-record rule (as amended by ADR-0007 and ADR-0010) | Chat history may hold question, answer, excerpt and Team-model tool output; every finalized answer sends an answer record when `FEEDBACK_ENABLED` | Chat history may also hold z/OS pilot observations from Docs-model chats under ADR-0007 S1 to S4. Observation-bearing turns (current `fetch_live` or prior observation citation marker in `messages`) are suppressed from `_record_feedback` and omit `Answer reference:`, so the feedback store and `feedback/exchange.py` never hold them while manual-only turns keep recording normally (D6, Option 7A) |
| ADR-0007 V2 (Pipe parameters and answer reference) | Pipe declares no `__user__` without a recorded decision; ends every completed answer with `Answer reference:` when ratings are on | Records `__user__` on the docs Pipe solely to compute the keyed-HMAC audit field (`__oauth_token__` and `__request__` stay forbidden, D3(d), point 1); omits `Answer reference:` on observation-bearing turns (D6, Option 7A). Status pointer in ADR-0007 updates with Follow-up 5 |
| ADR-0007 R3, the agent anonymous to users | Safe because every user may read every manual | Amended to pseudonymous audit attribution (keyed HMAC of Open WebUI user ID, non-authorizing, D3(d), point 1); safe for z/OS reads only while E3's premise holds |
| ADR-0010 TD1, the Docs model stays tool-free | | Unchanged: reads are planned by the agent, not offered as a tool |
| ADR-0003 decisions 1, 4, 5, 7, 9 and the pinned verb set | | Unchanged |

## Decided open points

All 7 open points from the initial draft plus the stable egress IP requirement
were decided by the maintainer on 2026-11-21. Each is folded into its decision
above with no open point remaining. The maintainer accepted this record on
2026-12-09 (see Status).

| Point | Decision (2026-11-21, maintainer) | Alternative considered | Where it lives |
|---|---|---|---|
| Egress / terminal alias | **Option A:** standalone in-cluster bridge (`ClusterIP`-only, `restricted-v2`, `app: rag-mcp-ftp`), 1 cluster-admin `EgressIP` (`k8s.ovn.org/v1`) scoped via `podSelector` strictly to the bridge (chart does not render the CR), RACF ID bound to that `EgressIP`'s Rosetta terminal alias, explicit `ftp.set_pasv(True)`, egress `NetworkPolicy` + firewall limited to DNS + LPAR IP TCP 21 and `FTP.DATA` `PASSIVEDATAPORTS` | Outside-cluster bridge or namespace-wide `EgressIP` | D4, D5, D8, E3, G5 |
| 1. Audit attribution | **As recommended:** docs Pipe sends a keyed HMAC of the Open WebUI user ID as a non-authorizing audit field (amends ADR-0003 audit clause, ADR-0007 V2 and R3) — essential because shared RACF ID + single `EgressIP` cannot distinguish users in SMF | Forward verified user token (amends ADR-0010); or request-id only | D3(d), Amendments |
| 2. Bridge caller auth | **As recommended:** bearer secret (matching ADR-0005 feedback service) + ingress `NetworkPolicy` admitting `app: rag-agent` pods only | NetworkPolicy only | D4, G2 |
| 3. PDS member listing | **As recommended:** excluded from pilot (refuse PDS name without explicit member; no `NLST` fallback); revisit after dry run | Allow `NLST` member listing of allowlisted PDS | D2, G1, Follow-up |
| 4. `job_status` & FTP job logs | **Option 4A:** approve `dataset_read` (default), `job_status` (`SITE FILETYPE=JES` + `LIST`) and DD-scoped `jes_spool_read` (`JESMSGLG`/`JESYSMSG` only) behind `MCP_ENABLED_TOOLS` (default `dataset_read` only; opt-in after z/OS `JESSPOOL` + `JESJOBS`/`FTCHKCMD` verification, `JESINTERFACELEVEL=2`, `LIST` prefix allowlist, explicit `TYPE A` and D6 screening) | Keep `job_status` unregistered and `jes_spool_read` unapproved, relying on Splunk alone | Context, D1, D2, D3, D4, D7, D8, E3, G1, G3, Amendments |
| 5. Transport mode | **As recommended:** mode pinned by config (verified FTPS fail-closed or owner-accepted plain FTP), no automatic downgrade fallback, logon-free connectivity probe | Automatic FTPS-to-FTP fallback | D5 |
| 6. Readers outside team | **As recommended:** render/deploy refuses enabling reads with `AGENT_ROUTE=true`, `AGENT_NETWORK_POLICY=false` or extra `allowedNamespaces`; admins bound by E3 premise + pilot runbook no-share rule | Allow console Route or extra namespaces during pilot | D3(c), E3, G2 |
| 7. Feedback & export | **Option 7A:** keep `FEEDBACK_ENABLED=true` working for manual-only Docs turns; suppress `_record_feedback` in `src/mainframe_rag/agent/app.py` when the turn called `fetch_live` or any prior message in `messages` carries the fixed z/OS observation citation marker, and omit `Answer reference:` on observation-bearing turns (preserving ADR-0011) | Refuse `FEEDBACK_ENABLED=true` during pilot; or 7C (in-cluster only) / 7B (ADR-0011 amendment) | D6, G4, Amendments, Follow-up |

## Follow-up

1. **Per-user access** in a z/OS Team model with PassTickets: needs identity-team
   group claims and per-gateway token audiences, site security-product setup, and an ADR-0003 amendment for model-chosen
   calls. PassTickets would also shorten the useful life of a captured
   credential (**VERIFY** the site's replay and expiry behaviour before relying
   on it).
2. **AT-TLS or FTPS at the site**, after which the pilot moves to verified FTPS
   (D5).
3. **PDS member listing (`NLST`)**, revisited after the test-LPAR dry run
   (point 3).
4. **Observation-turn feedback loop:** the pilot uses content-free structured
   telemetry plus human-distilled synthetic repro fixtures from 30-day Open
   WebUI chats; revisit in-cluster-only feedback retention (7C) or an ADR-0011
   export amendment (7B) only after the rating-driven improvement loop (Open WebUI ratings to
   replayable cases) lands, if needed.
5. **The build** (bridge hardening, `MCP_ENABLED_TOOLS`, `set_pasv(True)`,
   JES prefix/DD guardrails, agent wiring, `_record_feedback` suppression and
   `Answer reference:` omission, Pipe HMAC audit header, chart Deployment /
   NetworkPolicies / render refusals, ADR-0007 status pointer, and site pilot
   record).

## Consequences

- A team member gets answers that cite the site's own allowlisted members (and,
  once opted in, `JESMSGLG`/`JESYSMSG` job logs) next to the manuals, with
  every non-`complete` outcome stated.
- The pilot rests on a premise the repository cannot check (team membership and
  the ID's scope and address binding in the site's security product); the role and render guards catch
  only widened role lists or unapproved caller paths.
- Plain FTP exposes the ID's password and the read text on the network path,
  accepted by the site owner in writing and bounded by D3, D4 (the ID's
  binding to the `EgressIP`, submission blocks and spool scope; RACF example:
  terminal alias, `JESJOBS`/`FTCHKCMD`, `JESSPOOL`) and D5.
- Normal manual-only Docs turns keep `FEEDBACK_ENABLED=true` and ratings
  working unchanged; observation-bearing turns stay completely out of
  `rag-feedback` SQLite and `feedback/exchange.py`.
- New site inputs: the one-time cluster-admin `EgressIP` CR (scoped to
  `app: rag-mcp-ftp`) and the ID's binding to it (RACF example: the Rosetta
  terminal alias), the z/OS ID Secret, the bridge bearer Secret, the Pipe HMAC Secret, the Pipe read-secret
  Secret (D3(e)), the dataset allowlist
  (and optional JES jobname/owner prefix allowlist + `MCP_ENABLED_TOOLS`), the
  approved roles, the z/OS LPAR IP and `FTP.DATA` `PASSIVEDATAPORTS`, the code
  page, the pinned transport mode and its owner acceptance, and the CA bundle
  when FTPS is used.
- Verification: the prose row of
  [live-stack](../live-stack.md#verification-minimums) for this record; Follow-up 5
  carries the HTTP/lifecycle, Open WebUI helper and packaging/deploy rows.

## Amendment (proposed 2026-12-11): worker-node addresses as a second source-address topology

- **Status:** PROPOSED. Not accepted; the maintainer accepts or rejects it.
  D4, D5, D8(b), E3, G2 and G5 stand as written until he does. What is built
  with it is off by default: the node pin key is empty (no node affinity
  renders), and the probes' node-address line goes only to the operator's
  terminal. The one change every deployment with reads on gets is the bridge
  container's `MCP_NODE_IP` variable (a downward-API field reference), which
  rolls the bridge pod once on upgrade.
- **Context:** D4 makes one cluster-scoped `EgressIP`, scoped to
  `app: rag-mcp-ftp`, a prerequisite, and the site binds the read-only ID to
  that address. Some platform teams cannot allocate one. Nothing in the chart,
  the scripts or the bridge checks for it, so a deployment without one works,
  but this record does not allow it and the operator gets no help. Without an
  `EgressIP`, OVN-Kubernetes normally translates a pod's traffic to a host
  outside the cluster to the address of the node the pod runs on. On a node
  with several interfaces the address the LPAR sees may differ from the
  node's address in `status.hostIP`; the site confirms it at the first
  logon.
- **Rule change (would read, on acceptance):** D4 accepts two source-address
  topologies; the platform and security owners pick one and record it at the
  site before the first live read (D8(b)).
  - **A, recommended (unchanged):** the dedicated `EgressIP` of D4, and the
    ID bound to that one address in the site's security product (RACF, ACF2
    or Top Secret).
  - **B, worker-node addresses:** the site permits the read-only ID's logon
    from the addresses of the worker nodes the bridge may run on, and the
    site firewall admits those addresses to the LPAR on TCP 21 and
    `PASSIVEDATAPORTS`. By default the bridge may run on any schedulable
    worker, so every worker's address is permitted. The optional operator key
    `ZOS_BRIDGE_NODES` (`zosRead.nodeNames`, a comma list of node names)
    pins the bridge to the named nodes with a required node affinity on
    `kubernetes.io/hostname`, so the site permits a few addresses instead of
    the whole range.
- **What B gives up:** the source address no longer identifies the bridge.
  Every workload on a permitted node, in any namespace, leaves the cluster
  from the same address. With plain FTP the password and the read text cross
  the network in clear text in both topologies: a dedicated egress address
  does not protect them in transit. B differs from A in three ways: (a) a
  captured password can be used from any workload on the permitted worker
  nodes, not only from the bridge's one address; (b) the site's network
  permit lets every workload on the permitted nodes reach the z/OS FTP ports
  (TCP 21 and `PASSIVEDATAPORTS`) and attempt a logon with any user ID, not
  only the bridge with its ID, because this repository's NetworkPolicy limits
  only this release's pods; (c) when the permit names an address range, a
  node added to that range later is admitted with no record in this
  repository and no new acceptance. The remaining
  controls are the same in both: the password (held only in a Secret, rotated
  by the site), the ID's read-only scope on the allowlisted data, the
  submission blocks (D4), the bridge's verbs and allowlists, and the logon
  breaker (D9). Plain transport stays its own recorded acceptance (D5,
  `ZOS_FTP_PLAIN_ACCEPTED`), independent of the topology; verified FTPS,
  already supported, pinned by configuration and never downgraded (D5), is
  what protects the password and the data in transit.
- **Who accepts B:** the site's security owner, in writing, recorded at the
  site with the permitted addresses (or the pinned nodes and their
  addresses) before the first live read. When the permit is a range, the
  acceptance names the range and who reviews nodes added to it. The
  platform owner confirms the addresses and re-records them when a node is
  added, replaced or re-addressed.
- **Operator help (built, default off):** the logon-free probe and the site
  probe print the pod's node address, from the downward API
  (`status.hostIP`, `MCP_NODE_IP`), to stderr before they connect, as the
  source address the z/OS side normally sees when no dedicated egress
  address exists. On a multi-homed node the site confirms the address the
  z/OS side records at the first logon. A node missing from the permitted
  set shows as one refused logon, which opens the bridge's logon breaker
  (D9) until an operator acts; every read until then reports the logon failure.
  With `ZOS_BRIDGE_NODES` set and every named node drained, tainted or
  removed, the bridge pod stays Pending and reads are unavailable until a
  named node returns or the key changes.
- **Unchanged:** what the bridge may read and its verbs (D1, D2, D7); no
  host-network pod, no Route, no privilege change; the chart renders no
  cluster-scoped object; the agent, Open WebUI and every other object render
  as before. With the key empty the only render change is the bridge
  container's `MCP_NODE_IP` variable (a downward-API field reference).
- **Clauses that would read differently on acceptance:** D4's "Stable egress
  IP" bullet (either topology); D5's mitigation sentence ("cannot log on from
  outside that `EgressIP`": under B, from outside the permitted node
  addresses); D8(b) (the `EgressIP` or the recorded node addresses); E3
  ("bound to the bridge's single `EgressIP`": or to the permitted node
  addresses); G2's state and G5's title, state and owners ("one stable IP":
  or the permitted node addresses, with the pinned nodes as namespace-admin
  state); Consequences (new site inputs); and the rows for ADR-0003 decision
  8 and ADR-0011's shared-credentials z/OS row in "Amendments and unchanged
  clauses".
- **Alternatives considered:** a namespace-wide egress address (rejected in
  D4, and it needs the same platform allocation that a site choosing B cannot
  get); a
  bridge outside the cluster (rejected as Option A's alternative); a
  host-network pod with a fixed node address (a privilege change, refused).
- **Owners:** `templates/zos-bridge.yaml` (affinity, `MCP_NODE_IP`),
  `model_config.zos_bridge_nodes` (the key's refusal),
  `mainframe_rag.mcp.__main__` (the probe line);
  [docs/deploy.md](../deploy.md#zos-read-deploy) (site procedure).


## Amendment (proposed 2026-12-12): member listing of a listed library, and data set attributes on a read

- **Status:** PROPOSED. Not accepted; the maintainer accepts or rejects it at
  the pull request (he confirmed the listing itself as a direction on
  2026-12-11). D1, D2, D7, G1, decided point 3 and follow-up 3 stand as written
  until he does. What is built is off: `member_list` is registered only when
  `MCP_ENABLED_TOOLS` (`ZOS_READ_ENABLED_TOOLS`) names it, which deployment
  configuration does not do in its default, and `MCP_DATASET_ATTRIBUTES`
  (`ZOS_READ_DATASET_ATTRIBUTES`) is off by default. With both unset, the
  four existing operations send the same FTP commands and return the same
  results as before. The agent's client lists all five tools as the bridge's
  closed set, so a bridge that registers the listing starts the agent as one
  without it; the tool-research stage offers the listing only while the
  operator lists `member_list` in `TOOL_RESEARCH_TOOLS` (ADR-0017's proposed
  amendment), and nothing else calls it. The agent does not show the
  attributes; declaring them for tool research is a later change.
- **Context:** tool research cannot find a member whose name it was not
  given ("the latest member of a kind in a library"), and a read tells the
  model nothing about the data set's record format, so a load library comes
  back as unreadable characters.
- **Decision (proposed):**
  1. **`member_list`, a fifth bridge operation.** Arguments: `library`, one
     exact library name with no member, equal to an entry of the library list
     (`ZOS_READ_LIBRARY_ALLOWLIST`); optional `prefix`, 1 to 8 characters of
     the member alphabet. Anything else is refused with no FTP command:
     `invalid_params` for a malformed name or prefix (member, wildcard, quote,
     symbol, generation reference, control or non-ASCII character), `denied`
     for a library off the list (the parent of an exact-name entry, a name one
     qualifier longer or shorter, a name on the exact-name list only). The
     bridge then reads the library's own directory entry (`LIST '<LIB>'`) and
     lists nothing unless the entry shows a volume serial (`not_online`
     otherwise), so a migrated library's directory is never read. Then one
     `LIST '<LIB>(<PREFIX>*)'`, or `'<LIB>(*)'` with no prefix: the `*` is
     written by the bridge, and the bridge filters the rows by the prefix
     itself. No new FTP verb, no `CWD`, no `SITE` change.
  2. **Rows are read, not passed through.** The bridge recognises the
     member-directory header the z/OS Communications Server IP User's Guide
     documents for the DIR subcommand (a text library with statistics, a load
     library) and splits the rows by its columns. A row is kept only when its
     name is in the member grammar and its fields in their forms; any other
     row is left out and counted. A bare valid name is a member without
     statistics; a load library gives names only. The bridge writes the rows
     from these fields (name, changed date and time as the source states them,
     line count; the user id column is dropped), newest changed first and
     members without statistics after them by name, inside the z/OS frame;
     fixed lines say when no member has a date, how many are not shown, and
     how many lines were left out. It stops reading after 10,000 directory
     lines and cuts at a row end so the framed result fits
     `MCP_FTP_MAX_BYTES`. `structuredContent` carries counts only: every name
     stays inside the frame. Outcomes are D2's: `complete`, `truncated`,
     `denied`, `not_found` (a 550, existence not disclosed), `unavailable`.
     After the entry has shown the library on disk, the reply `550 No members
     found` to the member listing is a complete listing with no rows ("No
     member matches."); any other 550 stays `not_found`. The guide shows no
     reply for a pattern with no match, so the site probe confirms it.
  3. **Data set attributes on a read** (`MCP_DATASET_ATTRIBUTES`, off by
     default). `dataset_read` first reads the directory entry of the exact
     data set name (`LIST '<DSN>'`, never a pattern) and returns closed-form
     attributes in `structuredContent`: record format (the letters `SITE
     RECFM` documents), logical record length and block size (integers),
     organisation (`PS`, `PO`, `PO-E`, `HFS`) and location; anything else
     is `unknown`. The read fails closed: `RETR` is sent only when the entry
     confirms the data set on disk: the whole reply, blank lines aside, is
     exactly one known header and then one row that fills its columns, names
     the exact data set and has a volume serial. Any other reply (no serial, a
     row that does not fit, any other line before, between or after, no
     header; the member listing uses the same rule for its library) is
     refused `not_online`, and a known undefined record format `not_text`,
     both before any `RETR`; other attributes may stay `unknown` on a
     confirmed entry. A lookup that fails at the FTP level is that command's
     own error (`not_found` for a 550) and reads nothing. Because a server
     that prints the entry in a shape the parser does not know gets every
     read refused, `--site-probe --dataset` with the key on records
     `zos.dataset_entry`: whether the named data set's entry is confirmed on
     disk. The agent reads `not_text` as `denied`
     and `not_online` as `unavailable`, each with a fixed line.
  4. **One backend interface.** Both reads sit behind
     `mcp/directory.py`'s `DirectoryBackend` (`list_members(library,
     prefix)`, `describe_dataset(name)`), with FTP as its first
     implementation. Policy, validation, the prefix filter, sorting, caps,
     rendering, the frame and the error codes stay above it, so another
     backend to the same system is one new implementation.
  5. **Site probe.** `--site-probe --library <LIB> [--prefix <P>]` adds the
     check `zos.member_list`: the entry's location and closed attributes, the
     listing's form, rows kept, rows with a date, rows left out, rows the
     server returned outside the prefix, and whether the line ceiling was
     reached. Counts, closed values and reply codes only; never a name.
- **Premise (E3, D3(a)):** whoever may read a library may read its
  directory, so a listing adds the names and changed dates of members the
  same people can already read. The source owner's written approval (D8(b))
  covered reads; it is obtained again for listing before a site names
  `member_list`.
- **Sentences this amendment changes** (old, then new):

  | Where | Today | Proposed |
  |---|---|---|
  | D2, `dataset_read` | "it admits neither the bare library nor any other dataset." | "it admits neither a read of the bare library nor any other dataset; while `member_list` is registered it also admits one bounded listing of that library's members." |
  | D2, `dataset_read` | "Each read stays one `RETR` of one named dataset or member." | "Each read stays one `RETR` of one named dataset or member, preceded, while `MCP_DATASET_ATTRIBUTES` is on, by one `LIST` of the exact quoted data set name." |
  | D2, PDS member listing | "a PDS name without an explicit member is refused (no `NLST` fallback); revisit after the dry run." | "a read of a PDS name without an explicit member is refused (no `NLST` fallback). A member listing is its own operation, `member_list`, on a library of the library list only, after its entry shows it on disk." |
  | G1, required evidence | (the library-list bypass tests) | adds: "for the member listing, the same cases plus a member, wildcard, quote, symbol or generation reference in the library or the prefix, and a library not shown on disk, each with no listing command sent; for a read with `MCP_DATASET_ATTRIBUTES` on, arbitrary entry text sends `RETR` only when the entry confirms the data set on disk" |
  | Follow-up 3 | "PDS member listing (`NLST`), revisited after the test-LPAR dry run (point 3)." | "Done by the 2026-12-12 amendment, as a `LIST` of a listed library (no `NLST`)." |
  | ADR-0003 decision 6, codes | "`unavailable` (`timeout` / `jes_unavailable` / `upstream_error` / `not_configured`)" | "`unavailable` (`timeout` / `jes_unavailable` / `upstream_error` / `not_configured` / `not_online`)", and `denied` also covers `not_text` |
  | D1 | "Three read-only operations are approved for this pilot only" | "Three read-only operations, and the member listing `member_list` (D2), are approved for this pilot only" |
  | D7 | "a subset of the closed four" | "a subset of the closed four and `member_list`" |
  | D7 | "The setting can only select within the approved pilot subset; a tool outside the closed four is still a new ADR." | "The setting can only select within the approved pilot subset and `member_list`, which is refused without a library list; any other tool is still a new ADR." |

  Decided point 3 keeps its dated wording; this amendment is its revisit.
- **Site inputs the probe confirms** (the guide shows none of these): whether
  `LIST` of an exact library name returns the data set entry rather than the
  member directory; the data set header the server prints (with a Unit
  column, or the wider columns of `LISTLEVEL` 2, which the parser does not
  read); how a migrated data set's entry is shown, and that
  listing it does not recall it (the server's automatic recall setting); the
  rows of members saved without statistics, and rows with seconds or a blank
  user id; whether the server honours the `<PREFIX>*` member pattern, an
  8-character prefix included, and its reply when nothing matches; the
  organisation shown for other data set kinds.
- **Owners:** `src/mainframe_rag/mcp/directory.py` (interface and FTP
  parser), `bridge.py` (policy, rendering, codes), `server.py` (schema and
  dispatch), `site_probe.py` (`zos.member_list`), `mock.py`;
  [docs/agent.md](../agent.md) (the bridge's operations).

## Amendment (proposed 2026-12-22): tool groups and no name lists

- **Status:** accepted 2026-12-23 by the maintainer: the permissions of the one shared z/OS user alone
  may decide what z/OS returns. The groups are decided in
  [ADR-0017](0017-tool-directed-research.md#proposed-amendment-live-tools-are-permitted-by-group).
- **D3(b), who may read.** `ZOS_READ_APPROVED_ROLES` is replaced by `ZOS_TOOL_GROUPS`. The premise of E3 and
  D3(a) is restated: every member of these groups may read, with their own ID, what the one z/OS user can.
- **D2, which names.** The operator may write the word `security-product` in place of the data set list,
  and in place of the job name prefixes. The bridge then has no list for that kind of name and the
  site's security product decides alone. An empty list stays refused, so losing a line widens
  nothing. A list that is set still narrows, and an existing site does not change.
- **What stays:** the closed operations, no submit, no wildcard, one exact validated name for each read, size,
  rate, session and logon limits, the pinned egress, the audit tag on every line.
- **What a missing list opens, and what bounds it.**

  | Risk | Bound |
  |---|---|
  | A model, or text in a manual, proposes a name | a data set or library that the planner names must stand in the question or in text already read in the turn (`answer_tools.dataset_named`); accepted 2026-12-25: or in the list of earlier reads that the planner was shown, on the same system ([ADR-0017](0017-tool-directed-research.md) D1) |
  | Repeated refusals suspend the shared user | `mcp/refused_names.py`: a refused name is not sent again for 10 minutes; after 4 refused names of one person or 12 of all in 15 minutes no new name is sent. Names read lately keep working |
  | The reply tells whether a data set exists | the server's one reply for "absent" and "not permitted" becomes one code, `not_readable`, with one text |
  | A read of a load library or an archived data set | the bridge reads the directory entry first in this mode, whatever `MCP_DATASET_ATTRIBUTES` says |

- **D1, D6.** The ordinary read is planned for the chat routes only; `/v1/answer` has no signed-in user.
- **Limits.** The counts are in one process and a restart clears them, so a restart loop would allow
  more. The numbers are chosen without knowing the site's threshold, which the
  [procedure](../deploy.md#zos-no-lists) asks for; where it is lower, the site keeps the lists.
- **Rejected:** *an empty list means no list* (a lost line would widen); *one limit for the whole bridge* (one
  person's typing errors would stop everybody); *a separate switch* (one more key that can contradict the
  list).

## Amendment (proposed 2026-12-22): a refused logon stops all logons

- **Status:** proposed, pending the maintainer. It replaces D9's cool-down and D8(c)'s separate count for the probe.
- **Why.** After a refused logon D9 let one more through every 15 minutes. A wrong or expired password with
  people asking so added a refusal each time, until the security product suspended the user that everybody
  reads with. A reply that could not be decoded, or a refusal other than 530, was not counted at all.
- **Decision.**
  1. After one refused logon the bridge sends none until an operator acts. Time never starts them again.
  2. Any reply to the user name or password other than success is a refusal, except `421`. The replies do not
     tell a wrong password from an address that is not permitted, so both stop.
  3. A logon whose answer was not recorded counts half: the second in a row stops. That is a password without
     a reply, and a logon during which the container or the probe was stopped. One alone does not stop, so a
     single lost connection or restart does not switch the reads off.
  4. Each logon is counted, as one without an answer, before it starts; the answer then corrects the count, and a
     good logon clears it. The count is on the pod's own `/tmp` volume, so a container restart keeps it whenever
     it comes. The site probe in that pod uses the same count, and a lock beside it lets one of the two
     log on at a time. While the count cannot be written, no logon is sent.
  5. The stop is visible: the pod is not Ready (`GET /readyz`), and the log has a fixed line that names the cause. The Service
     keeps the address, so the agent still gets the code `logon_failed` and the user the same text as before.
- **Guarantee.** Without a good logon in between, one pod, its site probe included, sends the password twice at most, and once
  when the first answer is recorded as a refusal. The count written before each logon establishes it. Who
  can change that: an operator, with a new pod or `POST /admin/reset-logon-breaker`, which needs the bridge's bearer.
- **Cost.** Two stops of the container in a row, each during a logon, stop the reads although nothing was refused; an
  operator then acts as after a refusal.
- **Limits.** A new pod starts at zero, so each replacement with the same password adds one at the first
  read. Keeping the count beyond the pod needs a volume or a cluster API permission, and the bridge has neither by
  design. The [procedure](../deploy.md#zos-logon-stop) has the operator ask for the user's limit and correct the password before a new pod.
- **Rejected:** *a longer cool-down* (it only spreads the refusals); *one automatic second attempt* (it can only succeed
  if someone acted, and that person can start the logons); *a digest of the password in the file, so that a new
  password starts the logons by itself* (a short password can be found from its digest).

## Amendment (proposed 2026-12-24): data set names by a pattern

- **Status:** accepted by the maintainer 2026-12-24. It amends D1, D2
  and D7; G1 stands. What is built is off: `dataset_list` is registered only when
  `ZOS_READ_ENABLED_TOOLS` names it, and the tool-research stage offers it only while `TOOL_RESEARCH_TOOLS` lists it
  ([ADR-0017](0017-tool-directed-research.md#proposed-amendment-2026-12-24-data-set-names-by-a-pattern-in-the-zos-catalogue)).
  With neither, the other operations send the same FTP commands and every prompt is byte for byte as before.
- **Context.** A site names its libraries by a rule: the first qualifier is fixed, the last says what the library holds,
  and those between differ by system. A user who asks for a member of "our PARMLIB" gives no whole name, and the
  names in the manuals are not the site's. The [site map](../deploy.md#site-map) helps where the names are in a file.
- **Decision.**
  1. **`dataset_list`, a sixth bridge operation.** One argument, `pattern`: the first qualifier written out in full, then
     qualifiers in which `*` stands for any characters of one qualifier and `%` for one, and `**` alone between dots
     for any number of qualifiers (as a last qualifier `*` does too, as on the server). At least one wildcard, at most 44
     characters. A wildcard in the first qualifier, a member, a quote or a symbol is `invalid_params` before any FTP
     command, so a search over every catalog cannot be asked for.
  2. **It recalls and mounts nothing.** Before the list the bridge sends `SITE NOAUTORECALL`, `SITE NOAUTOMOUNT` and
     `SITE DATASETMODE`, one at a time. If the server does not confirm each, no list is sent (`upstream_error`, and
     the bridge's log names the setting). Then one `LIST` of the quoted pattern: no `NLST`, no `CWD`, no `RETR`. No data
     set is opened. The settings end with the session.
  3. **Rows are read, not passed through.** The bridge keeps a row only when its name is in the data set grammar and
     fits the pattern by the bridge's own rule, writes name, kind and whether it is on disk, sorts by name, and counts
     the lines that it could not read. A migrated data set is listed as "not on disk", one that the entry
     does not show on a disk volume as "not confirmed on disk"; a read of either is a decision of its own.
  4. **Bounds.** `zos.max_listing_lines` lines (10,000 by default) of 256 bytes on average, the bridge's reading share of the
     call's time (8 s of 15 by default), and `zos.max_read_bytes` of result, cut at a row end. A list cut by any of them
     says so and is `truncated`. One cut by lines or time closes the connection, which ends our side; whether the
     server also stops searching at once is not documented.
  5. **No second logon.** A list uses the one session that its call opens, as every call of this bridge does.
- **What a list costs z/OS.** A search of the catalog that the first qualifier leads to and, for each name found, the reading of
  its volume's entry for the columns that the list shows. A first qualifier that owns many thousands of data sets is
  therefore a long list; a narrower pattern is the remedy, and the fixed lines say so.
- **Who sees which names.**

  | Mode | Names shown | What else is learned |
  |---|---|---|
  | Lists | only names that a read could be permitted for: a library on the library list, or the data set of an entry of the data set list. A pattern that fits none of them is `denied` before any call | how many other names fit the pattern, as a number without names. A user who tries patterns around a listed name can thus learn that some other name exists |
  | The security product decides | every cataloged name that fits, **also of libraries that the z/OS user may not read** | that such a library exists, its name, its kind and whether it is on disk; never its members or content. Each read is still decided on its own afterwards |

  In the second mode a name can itself say something (a project, a customer, a product). A site that does not want its
  permitted groups to see such names keeps the lists, or leaves `dataset_list` off. Whether the z/OS user may list a
  catalog at all is the security product's rule for that catalog.
- **Which refusals count toward suspending the service user** (second mode, `mcp/refused_names.py`). A list that z/OS answers
  with 550 counts as one refused name, because the one reply can stand for "nothing fits" and for "not permitted": the
  same pattern is not sent again for 10 minutes, and it takes one of the 4 per person and 12 for all. Once a list
  under a first qualifier brought names, further patterns under it are not counted until three in a row are refused. Names
  that a list shows cost nothing and do not count as readable: the first read of each is a new name. A pattern refused before
  the logon counts nowhere.
- **Sentences this amendment changes** (old, then new; "today" includes the amendments of 2026-12-12 and 2026-12-22):

  | Where | Today | Proposed |
  |---|---|---|
  | D1 | "Three read-only operations, and the member listing `member_list` (D2), are approved for this pilot only" | "Three read-only operations, the member listing `member_list` and the data set list `dataset_list` (D2), are approved for this pilot only" |
  | D2, `dataset_read` | wildcards are refused before any FTP command | unchanged for every read and for `member_list`; only `dataset_list` takes a wildcard, never in the first qualifier |
  | D7 | "a subset of the closed four and `member_list`" | "a subset of the closed four, `member_list` and `dataset_list`" |
  | D7 | "within the approved pilot subset and `member_list`, which is refused without a library list" | adds "and `dataset_list`, which needs no list of its own: it shows only what the lists admit" |
  | G1 | "Only allowlisted exact targets … are read" | unchanged: a list reads no target. Added evidence: with lists, a name off them is never shown, and a pattern that fits none sends no command |
  | 2026-12-12, item 1 | "No new FTP verb, no `CWD`, no `SITE` change." | unchanged for `member_list`; `dataset_list` sends the three settings of item 2 |
  | 2026-12-22, "What stays" | "no wildcard" | "no wildcard in a read" |

- **Site inputs that the first use confirms** (the Communications Server guide shows none of these): the reply when nothing fits; the
  rows of migrated, tape and multi-volume data sets (a shape that the parser does not know is counted as a line left
  out, never shown); that the server confirms the three settings; how long a list of the site's own patterns takes. The site
  probe has no check for them.
- **Rejected:** *a wildcard in `dataset_read`* (one read could mean many data sets); *`NLST`* (names only, and one more verb);
  *listing with recall on* (a list must not start tape work); *hiding the number left out* (the model would take a short
  list for all there is); *a key of its own for the bounds* (the limits file has them).
- **Changing this later.** If names themselves turn out to be confidential for a permitted group, the second mode needs a list
  of first qualifiers; nothing here prevents one.
- **Owners:** `src/rosetta/zos_names.py` (pattern), `mcp/ftp_backend.py` (`list_datasets`), `mcp/directory.py` (rows),
  `mcp/bridge.py` (policy, rendering, codes); [deploy](../deploy.md#dataset-list) (procedure).

## Amendment (proposed 2026-12-24): the lines of a long data set

- **Status:** accepted by the maintainer 2026-12-24. It amends D1, D2
  and D7. What is built is off: `dataset_lines` is registered only when `ZOS_READ_ENABLED_TOOLS` names it, and the
  tool-research stage offers it only while `TOOL_RESEARCH_TOOLS` lists it
  ([ADR-0017](0017-tool-directed-research.md#proposed-amendment-2026-12-24-the-lines-of-a-long-data-set-in-the-zos-catalogue)).
  With neither, the other operations send the same FTP commands and every prompt is byte for byte as before.
- **Context.** A read returns the start of a data set, 256 KiB by default. A disassembly listing, a SYSLOG kept in a data
  set or a large member holds what is asked for further down, and no second read could reach it.
- **Decision.**
  1. **`dataset_lines`, one more bridge operation.** One exact data set or member, with 1 to 3 plain texts, a first line, or both.
     The result is each line that holds a text, with its number and 3 lines before and after, or the lines from the first line on.
     Upper and lower case count as the same. No character is a wildcard and there is no regular expression: the time to look
     must not depend on what a model writes. A letter with a mark is found composed or not; a blank also finds a tab or a no-break
     blank, and at the end of a line nothing, since z/OS sends no blanks there.
  2. **No more rights than a read.** The checks are `dataset_read`'s own, in the same order: the lists or the security product, the
     refused-name limits, the entry where a read looks at it. A data set that a read would not recall is not recalled.
  3. **From the start, streamed and discarded.** The FTP guide documents no way to begin a text transfer of a data set at a record: a
     restart in stream mode is an extension for binary transfers. So each search reads from line 1 and keeps only what it shows.
  4. **Bounds.** `zos.max_log_scan_bytes` (16 MiB), the bridge's reading share of the call's time (8 s of 15), 200 lines and
     `zos.max_read_bytes` of result, 512 KiB for one line. These are the bounds of a job log read, which reads as much, and no new key.
  5. **What was not looked at is never "not found".** Every result gives the lines looked through and whether the end was reached. "No line
     of the data set holds what was looked for" is said only after a search from line 1 to the end; any other result is `truncated`.
     Where the search cannot judge whether a line holds the text, no absence is claimed either, and the result is `truncated` with the cap
     `not_judged` and the reason: lines with characters outside the bridge's code page; right-to-left text that was not found, which may be
     stored in reverse order; and a text that was not found with one of the characters that code pages 037, 1047, 500 and 273 hold in each
     other's places: `the characters ! | ¢ [ ] ^ and ¬ may arrive from z/OS as other ones`.
     A text with a character that the bridge's code page does not hold is refused before any session (`not_in_code_page`).
  6. **Stopping closes the session.** The guide does not describe what the server does with `ABOR` during a transfer, so the bridge closes both
     connections. That costs no further logon, because every call opens its own session, and the slot is free at once.
  7. **Screening holds for a line out of its context.** The lines before a match are screened with it, and a private key is followed
     through all that was discarded. Matches are counted on the screened text, so a search does not tell whether a guess at a hidden value is right.
- **What a search costs z/OS.** One logon and one read of the data set from its start, up to the bound: as a job log read. A second
  search of the same data set reads it again; nothing is kept.
- **Sentences this amendment changes** (old, then new):

  | Where | Today | Proposed |
  |---|---|---|
  | D1, as the amendment before this one words it | "the member listing `member_list` and the data set list `dataset_list` (D2)" | "the member listing `member_list`, the data set list `dataset_list` and the search inside a data set `dataset_lines` (D2)" |
  | D2, `dataset_read` | a longer data set is cut at the byte cap | unchanged for a read; `dataset_lines` reaches the lines after it |
  | D7, as the amendment before this one words it | "a subset of the closed four, `member_list` and `dataset_list`" | "a subset of the closed four, `member_list`, `dataset_list` and `dataset_lines`" |

- **Site inputs that the first use confirms:** how many bytes arrive in 8 seconds on the site's line; what the FTP server logs for a
  transfer that the client closed; that line numbers agree with ISPF for a data set with carriage control.
- **Rejected:** *a larger read* (it fills the model's window with lines nobody asked for); *a regular expression* (its time is not
  bounded by its length); *`REST`* (item 3); *a batch job that searches* (this bridge submits nothing); *keeping the
  data set in the bridge between searches* (it would hold screened content beyond the call and could show an old state).
- **Owners:** `src/rosetta/zos_lines.py` (arguments), `mcp/dataset_lines.py` (search, texts), `mcp/ftp_backend.py`
  (`stream_dataset`), `mcp/bridge.py` (policy); [deploy](../deploy.md#dataset-lines) (procedure).

## Amendment (proposed 2026-12-24): several z/OS systems

- **Status:** accepted by the maintainer 2026-12-25. It amends D3, D4, D9 and E3. What is built is off: without `ZOS_SYSTEMS_FILE` the render, every
  FTP command and every prompt are byte for byte as before.
- **Context.** This record has one z/OS ID, one bridge and one address. A site with several systems has a user for each, and a name such as
  `SYS1.PARMLIB` is another data set on each. An answer that does not say where it read is then wrong without looking so.
- **Decision.**
  1. **One connector for each z/OS service user:** the bridge of D4, rendered once for each entry of the systems file from one template, with its own `Deployment`,
     `Service`, `NetworkPolicy`, z/OS Secret and bearer. No password is held by two processes, and one leaked bearer opens one connector.
     The docs Pipe's secret and audit key stay one for the deployment: they prove the front end, not a system.
  2. **Access on z/OS is decided only by the security product's profile of the service user, never by a list or limit of this product, so that the two cannot
     conflict; a hint of the site changes what the model is told and refuses no call.** An entry takes no list of names, and the lists stay for sites with the single keys.
     Ours remain: which user groups may use a connector, one process for each password, the stop after a refused logon, and the form of names, sizes, times and counts.
  3. **One entry may name several systems** when they share a catalog and security database. A system stands in one entry. With a site map, its names are the only list of systems.
  4. **The connector's tools only read.** That is the bridge's code (D1, G3) and no setting. An entry with `jobs` gets a second route beside them, which the
     tools cannot reach; its user then needs more than read ([ADR-0027](0027-jobs-on-a-test-system.md)).
  5. **Every name carries its system** from the check of a request to the audit line, in one string (`SYSA:SYS1.PARMLIB(IEASYS00)`). A result
     holds for that system; "not found" is said of that system only.
  6. **The call names its system, and the connector checks it.** A call for a system that it does not speak for is refused before any logon.
  7. **A refused logon stops its own connector only** (D9 as amended). Replacement stays `Recreate` with one replica, so an old and a new pod never hold one
     password together, but for the moment in which an entry is renamed or a site moves between the single keys and the file. A new pod counts from zero, so validate and deploy
     ask the running pods first, whatever settings made them, and refuse when one has stopped, its Secret was not written since, and a new pod would hold that password. What a deploy removes
     while it is stopped is kept in a ConfigMap (Secret name and time). A connector that does not answer refuses nothing and is named.
- **Guarantees and what establishes them.**

  | Guarantee | Established by | Who can change it |
  |---|---|---|
  | An answer never reads on another system than the one it names | one string from `TurnSystems.take` on; the connector's own check | the operator, with a file in which an entry's host is not the system it names |
  | A system that a user's groups do not permit is shown neither by name nor by content | `zos_systems.choose` cuts the site map and the systems to the user's | the operator, with a hint, which its groups all see |
  | One password is in one process | Secret names differ (loader, chart); validate and deploy compare the values on a pipe | a Secret changed after the deploy |
  | One system that is down or refused stops no other | an HTTP client, slots, count and pod for each connector | |

- **Limits.** The product cannot prove that `ftp.host` is the system that the entry names: the operator does, with the site probe. A pod that the cluster moves, or
  that somebody restarts by hand, may send a refused password once more. The pods share the label `app: rag-mcp-ftp`, so an `EgressIP` on that label is one address for all users.
- **Sentences this amendment changes** (old, then new):

  | Where | Today | Proposed |
  |---|---|---|
  | D3 | one dedicated READ-only ID | one for each connector, each in a Secret of its own |
  | D4 | one standalone bridge, one stable egress address | one for each entry; each rule admits its own host only |
  | D9, as amended 2026-12-22 | "After one refused logon the bridge sends none until an operator acts." | the same for each connector; it says nothing of another one |
  | E3 | the one z/OS ID, read by every member of `ZOS_TOOL_GROUPS` | each ID, read by the members of its entry's groups |

- **Rejected:** *one bridge with several passwords* (a fault or a leak would open all systems); *the model names the system freely* (a wrong guess reads the
  wrong system and looks right); *a name without its system where only one is meant* (the next question of the chat may mean another); *a second list of names in the entry* (item 2);
  *the count of refused logons on a volume* (one more thing to lose, and a corrected password would need a second step).
- **Owners:** `scripts/airgap/systems_file.py` (file), `scripts/airgap/logon_stops.py` (check before a deploy), `src/rosetta/zos_systems.py` (choice),
  `agent/zowe_mcp.py` (`SystemsZoweMCP`), `mcp/server.py` (the connector's check); [deploy](../deploy.md#systems-file) (procedure).

## Amendment (proposed 2026-12-24): reading over z/OSMF

- **Status:** accepted by the maintainer 2026-12-25. It amends D4, D5, D8 and D9. What is built is off: an entry of the systems file without `connection: zosmf` renders, sends and says
  what it did, byte for byte.
- **Context.** FTP gives listings to be parsed, needs a range of passive ports and logs on for every call. z/OSMF, a part of z/OS, answers the same questions over HTTPS on one port with JSON.
- **Decision.**
  1. **A second implementation of the bridge's reading seam** (`ZosBackend`), chosen for each entry of the systems file by `connection`, default `ftp`. Policy, limits, screening, frames and audit stay one
     code above both. It only reads. Jobs over the same connection are [ADR-0027's amendment](0027-jobs-on-a-test-system.md#amendment-proposed-2026-12-25-jobs-over-zosmf) (proposed 2026-12-25).
  2. **Transport (D5): TLS always,** with the site's authority and the name checked. There is no plain mode and no switch. A redirect is never followed.
  3. **Logon (D9): one, at the authentication service, for all calls of the process;** its token serves until z/OSMF ends it. The password goes to that one address and into no other request, log or exception.
     Every answer to it that brings no token stops further logons, but for 503. The breaker, its count and its file are the FTP connection's, so one refused logon stops the user on both. A token refused right
     after its logon is no reason for another one in that call.
  4. **Network rule (D4): one address and one port;** no passive range.
  5. **Nothing is recalled:** each request that could open a data set forbids it, and an entry counts as on disk only when three of its fields say so.
  6. **An answer is taken only when it proves itself; doubt is a failed request, never "not found".** One rule holds for every request: status 200 (or 204 where it is documented for "nothing fits"), the kind of content that was asked
     for, and the documented shape. Any other success, and a list that says that rows are missing, is a part: it is shown as cut, and no absence is concluded from it. Only a whole list without the name, or a report that says by its own
     numbers that a name is not there, or not for this user, is "not found". A text whose end is not proven is shown as cut.
  7. **Unknown fields are dropped and unknown answers named by numbers** in the operator's log, because the bridge was tested only with a stand-in written from the books.
  8. **A read-only site check (D8)** runs with the bridge's own client, one logon at most, and writes a receipt without names or texts.
- **Guarantees and what establishes them.**

  | Guarantee | Established by | Who can change it |
  |---|---|---|
  | Both connections answer alike, or differ as written down | one set of cases over both in `tests/test_mcp_zosmf.py` | a server that answers unlike the stand-in |
  | One refused logon is the last | the breaker's count in the pod's file; the check before a deploy, across pods | a pod that is moved or restarted by hand |
  | No password to another server | the certificate is checked before the first byte of a request | the operator, with the authority in `ca_file` |
  | Every call ends | one timer for each request, the call's deadline, a most size for each answer | |

- **Site inputs that the first use confirms:** times, the start of address spaces and what a cut request leaves behind; the security product's permissions and refusal numbers; certificates; the values of the
  fields; held output.
- **Sentences this amendment changes** (old, then new):

  | Where | Before | Now |
  |---|---|---|
  | D4 | egress to the z/OS host's control port and passive range | with z/OSMF, to one port |
  | D5 | verified FTPS, or accepted plain FTP | with z/OSMF, verified TLS only |
  | D9 | one count for the bridge's FTP logons | one count for the user's logons, whichever connection |

- **Rejected:** *the password in every request* (each is a logon that can count); *a switch for unverified certificates*; *trying FTP when z/OSMF fails* (a second logon, and an answer nobody expects);
  *a list of ours for data sets or jobs* (the security product decides alone); *a second copy of the policy* (two would drift apart).
- **Owners:** `mcp/zosmf_backend.py` (client), `mcp/zosmf_probe.py` (site check), `scripts/airgap/systems_file.py` (choice), `tests/fake_zosmf.py` (stand-in); [deploy](../deploy.md#zosmf) (procedure).

## Amendment (proposed 2026-12-24): a library without a member, and a job that JES does not list

- **Status:** accepted by the maintainer 2026-12-25. Built; no key.
- **Why.** One text, "not found, or may not be read", stood for two things that z/OS had told apart. The model then asked for other names, and an
  investigation ended early.
- **A library read without a member** is `is_library`, outcome `no_target`, when the entry that the read looks at anyway shows `PO` or `PO-E`. Nothing is
  opened, no command and no logon is added, and no refused name is counted. Where the bridge does not look at the entry the reply stays as it was.
- **A job log whose job is not in JES's list** is `not_on_spool`, outcome `not_found`, where the security product decides about jobs and the list was made with the filters confirmed.
  JES may leave out a job that the user may not see, so the text says what JES lists "for the z/OS user" and no more than "most likely" of the rest.
- **What stays.** A missing and an unreadable data set are one code, `not_readable`, and so is a job log answered with 550. The bridge's own limits count a job that is not listed as before.
- **A log that a listed job does not have** is `not_found` and no refused name: JES showed the job with all of its files, and nothing more was sent. Before, it was
  `not_readable`, and four of them in 15 minutes held back the person's next new name.
- **Sentences this amendment changes** (old, then new):

  | Where | Before | Now |
  |---|---|---|
  | Amendment of 2026-12-22, the reply tells whether a data set exists | the one reply for "absent" and "not permitted" becomes one code, `not_readable` | the same for data sets and for a 550; a job that JES's own list does not hold is `not_on_spool` |
  | ADR-0003 decision 6 | "`no_target` (no exact target extracted, no call made)" | "`no_target` (no exact target: none extracted and no call made, or a library named without a member and nothing opened)" |

## Amendment (proposed 2026-12-25): Hebrew written onto a name

- **Status:** proposed, pending the maintainer. Built; no key.
- **Decision.** Hebrew that begins or ends a word is no part of the name beside it, touching it or with a hyphen or a maqaf between
  (`ב-PROD.X.JCL(ABC)`). This holds for the first read, and for the check that a name the model asks for stands in the question or in a
  text already read.
- **What stays.** The name must stand there whole. Hebrew inside a name, or behind a path, a value's sign or a system's colon, is not cut:
  that word is refused. Nothing else is trimmed, and a job order stays one fixed line.
- **Rejected:** dropping every character that is no name character: it would read a name out of a word that means another.
- **Owner:** `zos_names.py` ([the rule](../retrieval.md#names-in-hebrew)).
