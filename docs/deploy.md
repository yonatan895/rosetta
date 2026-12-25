# Air-gap deployment internals reference

Owner: this file. Operator runbook: `docs/install_and_ops.md` §4. CI job
reference: this file §7. Design overview: `docs/architecture.md` §3.

> One fact, one owner — this file owns deploy internals. Code is named by
> module and script, never by line number.

## 1. Pipeline stages

`pipeline.sh` orchestrates five stages in order — validate → load → deploy
→ ingest → smoke — with `set -eu`, so a stage failure stops the run with
no rollback. When the live generation was built under other extraction rules,
deploy's `E_RULES_CHANGED` refusal is not a stop: with `INGEST_REINGEST=true`,
`CORPUS_PVC` and `INGEST_TIMEOUT` unset or at least 86400 deploy says "Not deployed yet, as planned" and the order is validate → load →
ingest → deploy → smoke ([upgrade across a rules change](install_and_ops.md#upgrade-across-a-rules-change)):

- `--skip-load` / `--skip-ingest` skip their stage; `--dry-run` exports
  `AIRGAP_DRYRUN=1` (every script prints instead of executing).
  `common.sh` normalizes the flag once: `1`/`true`/`yes` (any case) preview,
  `0`/`false`/`no`/unset run live, and any other value (`on`, ` 1`, `1<newline>`)
  is refused before any stage;
  `--help` usage; unknown arguments fail before any pipeline stage runs.
- Ingest runs only when `CORPUS_PVC` is non-empty and `--skip-ingest` is
  absent; otherwise the stage reports skipped.
- After deployment, the pipeline runs `scripts/probe_gateway.py` inside the
  agent pod before ingestion. Embeddings are required; reasoning and rerank
  are checked when configured. A failed leg stops the pipeline. This uses
  the pod's actual endpoints and Secret-backed keys, not bastion connectivity.
- `GATEWAY_PROBE_MAX_TOKENS` sets only the readiness completion budget:
  decimal 1–4096, default 16. The pipeline
  passes it as `--max-tokens` into the pod and rejects invalid values before
  any stage. Task CLI values override ambient/file values as usual. A larger
  budget still requires non-empty final content, `finish_reason=stop`, and
  (with `--stream`) a successful terminal SSE event; reasoning-only and
  length-finished output fail.
- The final banner differs: `PIPELINE STAGES COMPLETE: deployment, ingest and smoke passed`
  when ingestion ran, `PIPELINE STAGES COMPLETE: deployment passed; ingest NOT RUN; the smoke's report is above`
  (proposed 2026-12-24) when it did not. Before the first publish `/v1/search` answers
  `503 representation_unavailable`, so the smoke stage does not search: its report says
  `SKIPPED` and names the ingest command, and nothing is accepted yet.

Standalone `sh scripts/tools/run-task.sh airgap:deploy` only waits for workload readiness. The agent
`/healthz` check covers Qdrant and embedding connectivity and the served
generation's representation contract (HTTP 503 for any non-servable state). With `RERANK_ENABLED=true` it also shows the
rerank leg: `rerank: false` keeps HTTP 200, and the smoke stage fails on it ([agent](agent.md#rerank-failed)). With `WORD_SEARCH_FALLBACK_ENABLED=true` an
unavailable embedding endpoint is `embed: false` with HTTP 200 ([agent](agent.md#word-search-only)).
`/livez` is the process-only liveness probe. Kubelet probes reach the pod port
directly. No Route reaches the agent (ADR-0018), so no anonymous external caller
can trigger the `/healthz` Qdrant, embedding or serving-gate evaluation.
No agent, ingest, OpenObserve or otelcol pod automounts a
ServiceAccount token (`automountServiceAccountToken: false`).
It does not prove that reasoning
works. Run the gateway probe before ingesting when using the
modular commands. `sh scripts/tools/run-task.sh airgap:smoke` checks retrieval and tracing; use the
answer checks in the operator runbook to verify the user experience.

<a id="prove"></a>
**After a deploy: `sh scripts/airgap/prove.sh`.** One read-only command answers whether the
release that was applied is the release that is serving. It runs from the verified checkout
(the [executing-checkout guard](#4-signing-and-provenance) first) and takes its settings from
`airgap.env`, where an explicit environment value wins as for every stage. It writes nothing to the cluster, the registry or the checkout: no
bytecode beside the programs it runs, and nothing left in the temporary directory.

Credential: the namespace login that ran the deploy. prove reads Deployments, StatefulSets,
ReplicaSets and Pods; it starts processes in the agent pods (`pods/exec`, which a view-only
role does not have); and it reads Secrets, for one reason: Helm keeps its record of the release
in Secrets of the namespace. `helm get metadata` lists the release's Secrets (labels
`owner=helm,name=mainframe-rag`) and `helm get manifest --revision` gets the deployed revision's
by name, so the login needs `list` and `get` on Secrets. Kubernetes cannot limit a `list` grant
to named Secrets, so this login can read every Secret of the namespace, as the login that
deploys already can. prove takes the agent Deployment out of that record and prints none of it. With bundled tracing and no `TRACE_QUERY_*` set, the
unchanged smoke also reads Secret `openobserve-credentials`, as `airgap:smoke` does. The
registry is read with the credential in `SKOPEO_ARGS` (inspect only). `helm` and Python's
`yaml` module are needed on the bastion, as for deploy.

Five checks run in this order and the first failure stops the run:

| Check | What must hold | Owner |
|---|---|---|
| a. registry images | every role the release renders, and the ingest image, has the signed config digest at its registry tag | `image_identity.sh`, as deploy |
| b. running images | every current replica of every enabled workload reports those digests; the agent's rollout is complete, and its pods are named | `check_pod_images.py`, as deploy; `check_agent_rollout.py` |
| c. served code | in each named agent pod, `/app` holds exactly the signed commit's code and a process starts in the image's working directory with its `PYTHONPATH`; the agent pod template is the one Helm recorded | `code_tree.py`; `check_agent_rollout.py` |
| d. gateway probe | `probe_gateway.py` from the first named agent pod, with `GATEWAY_PROBE_MAX_TOKENS` | as the pipeline |
| e. smoke | `smoke.sh` unchanged, and it must have searched; the agent pods are then still the pods named at b | `smoke.sh`; `check_agent_rollout.py` |

- **Which pods answer (b, e).** Deploy's check reads the pods of each current ReplicaSet that
  are Running. prove asks more of the agent before it names a pod: the Deployment's generation
  is observed, its desired, updated, ready and total replica counts are equal and not 0, and
  every pod its selector matches belongs to the current ReplicaSet, is not being deleted and is
  Ready. A rollout in progress, an agent scaled to 0 (deploy's check refuses it), a pod of an
  earlier revision (terminating or not) and a current pod that is not Ready each stop the run
  at check b. Checks c and d then run in those pods by name,
  never in a pod the client picks. The smoke asks `deploy/rag-agent`, so after it the pods are
  read again: they must be the same pods (name and uid), still the only agent pods and Ready,
  or the run stops at check e. PROVED therefore speaks for the time between those two reads.
  The other workloads are held to deploy's rule: image digest and Running.
- **Served code (c).** `code_tree.py` is sent on stdin into the agent container of each named
  pod. It reports the working directory and `PYTHONPATH` its process starts with, then lists
  `/app` and every entry under it as path, kind (`dir`, `file`, `link`, `other`),
  owner-execute bit and the sha256 of its bytes: no times, no owners, nothing followed. The
  agent starts as `python3 -m` in `/app` with `PYTHONPATH=/app/src`, so those two directories
  come first on its import path; the bastion requires them, and compares the listing with
  `/app` holding exactly the commit's git objects after the code layers' own file selection
  (`scripts/gap/image_layers.py`, by the commit's `.dockerignore`), read with replace refs
  ignored. One changed byte, one extra entry anywhere under `/app` (a package beside `src`,
  bytecode), one missing entry or a changed execute bit fails with the counts and the first
  three paths of each kind, escaped and cut; no file content is printed. Every replica must
  pass. The ingest role runs as a Job, so no ingest pod exists at this point: its image is
  covered by check a only, and the output says `ingest: image id only`. The reference is the
  layer tool's model of the image, so a commit that tool refuses to model (an image path over
  100 bytes or not plain ASCII, a link or submodule under `src/` or `scripts/`, a
  `.dockerignore` form it does not read) fails this check as unreadable, never as equal.
- **Pod template (c).** Helm's latest revision of release `mainframe-rag` must be `deployed`.
  The live `rag-agent` Deployment's pod template is compared with that revision's recorded
  manifest in these fields: for each container and init container (the same set of names) the
  `image`, `command`, `args`, `workingDir`, `env` (names, values, and the references of
  values taken from a Secret or ConfigMap, never such a value), `envFrom` and `volumeMounts`;
  and the pod's `volumes`. A difference stops the run with the field's path, such as
  `containers[agent].env[PYTHONPATH]` or `spec.volumes[extra]`; no value is printed. Only
  what the API server adds is ignored, each only at the value it adds: `defaultMode: 420` on a
  ConfigMap, Secret, projected or downward-API volume (the file mode when none is given),
  `apiVersion: v1` in a `fieldRef` (the version when none is given) and `expirationSeconds:
  3600` on a projected service-account token (the lifetime when none is given); and an empty
  value (`""`, `false`, `[]`) equals an absent one, since the API server does not store it.
  The list is `CLUSTER_ADDED` in `check_agent_rollout.py`.
  With [`ARGOCD_PROJECT`](#argo-cd) there is no Helm record. The Application `rosetta` must then be
  in sync at the signed charts digest, and the same comparison runs for every Deployment and
  StatefulSet against the manifest Argo CD recorded on it.
- **A check that cannot run fails.** No packed MANIFEST, no agent pod, a listing that is cut
  short, a Helm record that cannot be read and a smoke that skipped its search (nothing
  ingested yet) each end the run non-zero.
- **Output.** The last line is the verdict. On success it is `PROVED <commit> <release
  identity> code=<tree hash>`, and the receipt lines to copy out stand above it: commit,
  release identity and origin, the registry manifest digest of each role, the count of roles
  bound, the agent pods, the code tree hash and file count, the Helm revision the pod template
  equals, the seconds of each check, then `receipt: not checked: ...` and `receipt: left to a
  person: ...`. They hold hashes, counts and durations only. The tree hash is the sha256 of
  the lines `path<TAB>kind<TAB>exec<TAB>sha256<LF>` sorted by path, `app` included. On any
  failure the last line is `NOT PROVED: stopped at <check>` on stderr, after that check's own
  message, and an interrupted run ends the same way. `AIRGAP_DRYRUN=1` prints what would run,
  reads nothing and proves nothing.
- **Not checked**, and named in the receipt so that PROVED is not read for more than it says:
  that Helm's record is this checkout's render of `airgap.env` (a release applied by hand with
  another chart or setting is proved as applied); pod template fields other than those above
  (security context, probes, resources, service account, labels); the content of the Secrets
  and ConfigMaps the template names; changes an admission controller makes to a pod after the
  template; the interpreter and the installed packages, which the image id of checks a and b
  covers; and the pods of every other workload beyond image id and Running.
- **Left to a person**, each with its command:

  - Unexpected workloads: `oc -n "$NAMESPACE" get deployments,statefulsets,daemonsets,jobs,cronjobs -o name`, against the workloads this release renders.
  - The Open WebUI pod identity: before the deploy and again after it, `oc -n "$NAMESPACE" get pods -l app=rag-openwebui -o jsonpath='{range .items[*]}{.metadata.name} {.metadata.uid}{"\n"}{end}'`.
  - Sign-in: in a browser, at the Open WebUI Route (no command).
  - A saved chat: in the same browser session (no command).
  - A rating: in the same browser session (no command).
  - The eval session: the commands of [the site eval](eval.md#at-a-site).

Evidence: `tests/test_airgap_prove_sh.py` runs the real listing program over a stand-in
tree behind a stand-in client, registry and Helm, and the rollout and pod-template rules over
workload listings and a recorded manifest written by hand. In a running pod and against a
real API server, the checks are evidence only where a cluster lane or a site has run
`prove.sh`.

<a id="one-command"></a>
**One command for a change: `sh scripts/airgap/apply.sh`.** It brings a namespace that is already installed to its settings: check
the settings, validate, show what will change, ask, deploy, prove, record. It has no deploy of its own: `validate.sh`,
`deploy.sh` and `prove.sh` do the work, and each still works alone. It loads no image (for a new release run `airgap:load` once
before it) and starts no ingest. The first installation, and a release that needs the index built again, stay with
`airgap:pipeline`; with `ARGOCD_PROJECT` set, use `airgap:deploy`.

| Call | What it does |
|---|---|
| `apply.sh --show` | validates and shows; changes nothing, takes no lock |
| `apply.sh` | the same, then asks: type the name of the namespace |
| `apply.sh --confirm <revision>` | no question, for exactly the settings revision that `--show` named |

- **Settings revision.** For settings in git it is the commit that last changed the folder; a change that is not committed, a file that
  git ignores or a missing `release` stops the command. A workspace's own `airgap.env` works too: its revision is `file-` and a hash.
- **Files that a key names** (models, limits and site map files, gateway configurations, CA files) add `+` and a hash of their content, so a
  `--confirm` from before such a change is refused. `git revert` brings back only those that are in the project: keep them there.
- **Settings come from the file only.** A key that the shell exports stops `apply.sh`, `drift.sh` and `auto_deploy.sh`
  (`E_SETTINGS_SHELL`, with the names). `KC`, `SKOPEO_ARGS` and the trust keys still come from the shell.
- **What it shows.** (1) Helm's record of the last deploy against this render: `+` added, `-` removed, `~` changed. (2) What the cluster
  answers to the new objects in a dry run; this is a hint, because Helm merges in another way. (3) What was changed by hand since:
  each field that the last deploy declared, against the live object. Values of Secrets and values that may be credentials are never shown;
  of a longer text only the number of changed lines.
- **What it records.** ConfigMap `rosetta-change-record`: `last-try` and `last-proof`, each one line with time, state, release and settings
  revision. The states are `deploying`, `deploy-failed`, `proving`, `not-proved` and `proved`. When a run was cut off or failed, the next one
  says so; running again is safe. `oc get configmap rosetta-change-record -o yaml` shows it.
- **To go back,** take the last good settings (`git revert` in the settings project) and run it again. For an earlier release, run it from
  that release's workspace with that release's settings.

<a id="change-lock"></a>
**One change at a time.** deploy, ingest, `retire_legacy.sh --rollback`, the pipeline, `apply.sh` and `generations.sh` with `--execute` take one
lock, ConfigMap `rosetta-change-lock`, and give it back when they end. A second command stops with `E_CHANGE_RUNNING`, who holds it, since when, and whether
that process still exists on this host. The scripts never remove another's lock: when a command was killed outright, the message has the one line that
does. An ingest gives the lock back as soon as its Job exists; until that Job has ended, the others stop with `E_INGEST_RUNNING`. The login
needs get, create, patch and delete on ConfigMaps (`patch` for `apply.sh` only). Not covered: `qdrant_keys.sh`, changes made with `oc`, and the
Job of a disposal that runs on after its launcher has stopped.

A deploy that was killed can leave Helm's record "pending", and Helm then refuses every later one. validate and deploy now name that record and
the command that removes it (`E_HELM_PENDING`). They also compare `EMBED_MODEL`, `EMBED_MODEL_REVISION` and `DENSE_DIM` with the live
index; deploy stops before any change when one differs (`E_EMBEDDING_CHANGED`).

<a id="drift-check"></a>
**Has something changed since: `sh scripts/airgap/drift.sh`.** Read-only, and it repairs nothing. It prints the age of the last proof, then
compares the live objects with the last deploy, the last deploy with the settings, and the live index with this release.

| Exit | Last line | Meaning |
|---|---|---|
| 0 | `NO DRIFT ...` | everything was read, nothing differs |
| 1 | `DRIFT ...` | each difference has its own line above |
| 2 | `NOT COMPARED: stopped at ...` | something could not be read, or a change is running; never "no drift" |

- Only fields that the deploy declared are compared, so what the platform fills in is not reported; amounts are compared as amounts
  (`1024Mi` is `1Gi`). It therefore does not see what was only added, such as a variable: `prove.sh` finds that for the agent.
- It asks no model and logs on to no live source. Like deploy it reads the image digests back from the registry, so it needs `skopeo`
  and a login that may pull; when an image is missing there or is another one, the end is exit 2. It does not look at running image digests or at the served code: that is `prove.sh`.
- It reads Helm's records, which are Secrets, so its login can read every Secret of the namespace.
- **Every night:** let cron on the bastion run it, with a login that lasts, and keep the output:
  `15 5 * * * cd <workspace> && AIRGAP_ENV=<settings>/airgap.env KUBECONFIG=<file> sh scripts/airgap/drift.sh > <log> 2>&1`. Nothing sends a
  message, so a person looks at the last line and at the date of the file.

<a id="automatic-deploy"></a>
**Automatic deploy to a development namespace: `auto_deploy.sh`, off.** Nothing starts it unless the site sets it up. A scheduler on the
bastion runs it every few minutes; each run looks once and ends. It fetches branch `main` of the settings project and calls
`apply.sh --confirm <revision> --unattended` when the settings of the folder are new. It needs **both** marks:

1. on the bastion: `AUTO_DEPLOY_NAMESPACE=<namespace>`;
2. in git, beside `airgap.env`: a file `auto-deploy` with `namespace=<the same>` and `merging=<how merging into main is restricted, who checked it, when>`.
   Whoever can merge there changes the namespace: check it as described in [settings in git](#settings-folder).

Never name the namespace that your users work in: no script can know which one that is, so nothing refuses it.

- **It never** deploys another release than the one a person's `apply.sh` proved here last, or goes on when Qdrant would change, the live
  Qdrant is not as the last deploy left it, Helm's last deploy did not complete, or the index would have to be built again: those need a person. While an ingest or another change runs it waits.
- **Every file that a key names must be a committed, unchanged file of the settings folder** (no link), or it stops with `E_AUTO_FILES` and the key's name, because a file elsewhere can change without a merge.
- **After one failure or refusal of `apply.sh` it stops** (`E_AUTO_STOPPED`), whatever is merged next, until a person's `apply.sh` ends with a proof. The first
  run must be a person's too.
- **Is it alive?** `last-auto` in ConfigMap `rosetta-change-record` has the time and result of its last look; `drift.sh` prints it, and the line `merging=`. A run that
  stops before it reaches the namespace (no fetch, a missing mark, a wrong `release`) leaves that time old: its reason is in the scheduler's log.
- **To switch it off,** stop the timer, or remove either mark.

A systemd example; `KUBECONFIG` is a login limited to that namespace, and a cron line does the same.

```ini
# /etc/systemd/system/rosetta-auto-deploy.service
[Service]
Type=oneshot
User=<bastion user>
WorkingDirectory=<release workspace>
Environment=AUTO_DEPLOY_NAMESPACE=<namespace> AIRGAP_ENV=<settings checkout>/gap/config/<namespace>/airgap.env
Environment=KUBECONFIG=<file> SNEAKERNET_TRUSTED_PUB=<file>
ExecStart=/bin/sh scripts/airgap/auto_deploy.sh

# /etc/systemd/system/rosetta-auto-deploy.timer
[Timer]
OnBootSec=5min
OnUnitInactiveSec=5min
[Install]
WantedBy=timers.target
```

Evidence: `tests/test_airgap_apply_sh.py` runs the three scripts, the real render and a real settings repository over a stand-in cluster. No run
on a real cluster is recorded here.

Production transfer additionally requires [the manual release gate](release-verification.md)
and its [completed evidence record](release-record.md). The existing scripts
do not enforce that record; their success banner is pipeline acceptance only.
Missing or failed gate checks block transfer of the candidate bundle. OpenShift
SCC, Route, Service CA and isolation checks have no pre-transfer lane; they
block go-live under [site OpenShift acceptance](install_and_ops.md#site-openshift-acceptance).

## 2. Environment precedence

`common.sh` is sourced by every air-gap script and implements one rule:
**explicit non-empty environment wins over the env file.** It snapshots all
documented operator keys (`OPERATOR_ENV_KEYS`) before it reads the file, then
restores the snapshot over whatever the file set; empty stays unset
(matching the `${VAR:-default}` idiom everywhere). `SETTINGS_PRESET` comes last: it fills
only what both leave unset ([settings preset](#settings-preset)).

<a id="settings-file"></a>**The settings file is data.** `airgap.env` (or the file `AIRGAP_ENV` names) holds one `KEY=value` on a
line, comments and blank lines. Nothing in it is run. One reader (`scripts/airgap/env_file.py`) serves every stage. A line
that is something else stops every stage before anything runs: the message names each such line and its key, says what
to change, and never shows a value.

| Write | For |
|---|---|
| `KEY=value`, also `export KEY=value` | a value without blanks, quotes, `$`, `\`, `~` at the start of a path, or any of `; & \| < > ( )` |
| `KEY='value'` | everything else. Between single quotes each character is itself, line ends too (`QDRANT_PEER_URLS`) |
| `KEY="value"` | the same, but `\$`, `\"`, `\\` and an escaped backquote stand for the character, and a backslash at a line's end joins the next line |

A `#` after a blank starts a comment; inside a value (`http://host/#x`) it is part of it. Windows line ends and a byte order mark
are accepted and dropped. Apart from those, an accepted value is exactly what `sh` would have given.

What worked while `sh` ran the file and is now refused, with the change to make:

| Was | Write |
|---|---|
| `A=$B/x`, `$(command)`, `$((60 * 60))` | the result itself, or `export` it in the shell before the command |
| `A=DOMAIN\group` (`sh` dropped the backslash) | `A='DOMAIN\group'` |
| `A=~/key.pub` | the full path |
| `A=x; B=y`, `A=x;` | one setting on a line, no `;` |
| `readonly A=x`, `set -a`, `. other.env`, a function or a command | `A=x`; copy the other file's lines; take the rest out |

<a id="settings-folder"></a>**Settings in git.** A namespace's settings can live in the site's own GitLab project, one folder each:
`gap/config/<namespace>/` with `airgap.env`, the `models*.yaml`, `limits*.yaml`, `site-map*.yaml` and `systems*.yaml` files it names (they are read beside it), and
`release`, a file with one line: the release commit (the `sha:` line of `MANIFEST.txt`; `#` comments are allowed). Run the
commands from the release's workspace, with `AIRGAP_ENV` naming the file in a separate checkout of that project. Nobody has to
use this: an `airgap.env` in the workspace works as before.

- **The release line is compared** with the verified `MANIFEST.txt` by validate, load, deploy and ingest. Another
  commit stops them before any change (`E_SETTINGS_RELEASE`). Without a file `release` nothing is compared.
- **A file that git tracks names no program and no trust key.** `KC`, `SKOPEO_ARGS`, `SNEAKERNET_TRUSTED_PUB`,
  `SNEAKERNET_GAP_TRUSTED_PUB`, `AIRGAP_BUNDLE_DIR` and `AIRGAP_ENV` are refused there: `export` them in the shell, so that who can
  change the settings cannot choose what runs on the bastion or whose signature counts. A name that is no key of the
  release (`PATH`, a proxy) is refused there too, a [misspelt key](#unknown-keys) as such. In an untracked file they still work, and `airgap:config -- check` and
  `airgap:validate` give a notice for the keys above.
- Other files that a key names (`QDRANT_EXTRA_VALUES`, `*_CONFIG_FILE`, `*_CA_FILE`) are read from the workspace when the path is
  relative. For one in the settings project give the full path.
- git ignores `*.env` here. Add `gap/config/.gitignore` with the line `!*.env`, or `git add` leaves the file out.
- Secrets stay out: the folder names Secrets, it never holds one.
- **Who can merge decides what is deployed**, so restrict it on the branch the bastion reads: **Settings > Repository > Protected
  branches**, "Allowed to merge" Maintainers, "Allowed to push and merge" No one. `.gitlab/CODEOWNERS` adds an approval only where
  the licence has it: look on the same page for a "Code owner approval" switch. Without the switch the file is plain text and
  nobody has to approve. "Enterprise Edition" on the Help page does not prove a licence.

- File selection: exported `AIRGAP_ENV` path wins, else local
  `./airgap.env` when present, else no file. An explicitly selected
  `AIRGAP_ENV` must be a readable regular file or the launcher fails
  closed before any mutation — a missing selection never
  silently becomes an environment/default-only run. Relative selections
  resolve from the repository root; paths with spaces load as data.
- Defaults: `NAMESPACE` defaults to `mainframe-rag`, `QDRANT_RELEASE` to
  `qdrant`, and an empty `IMAGE_SHA` resolves from `git rev-parse HEAD`.
  Explicit model-operation URLs win over `GATEWAY_BASE_URL`, a shared API
  base including `/v1`. The removed `REGISTRY_INTERNAL`, `OPENSHIFT_NAMESPACE`,
  `VLLM_BASE_URL`, `JAEGER_ENABLED` and `JAEGER_QUERY_URL` are refused when
  non-empty (from the file, environment or Task CLI), before any cluster change, with a fixed migration message
  (`model_config.RETIRED_KEYS`; values are never printed): set
  `INTERNAL_REGISTRY`, `NAMESPACE` and `EMBED_BASE_URL` (or `GATEWAY_BASE_URL`),
  and remove the Jaeger keys (`OTEL_EXPORTER_OTLP_ENDPOINT`/`TRACE_QUERY_URL`
  replace them). `UI_ENABLED`, `INGEST_ALIAS_PUBLISH` and
  `CHAT_CONDENSE_ENABLED` are refused the same way: remove them (the operator
  console is removed, alias publication is always used, and
  `CHAT_FOLLOWUP_ANCHOR_ENABLED` replaced query condensation;
  [release notes](release-notes.md)).
- `require_env` collects **all** missing keys before failing, so one run
  tells the operator everything to fill in. `EMBED_MODEL_REVISION` is a
  required key on every air-gap launch path (vllm mode refuses a blank
  attestation); `validate.sh` additionally rejects whitespace-only values.
- Product rules: `EMBED_MODE=hash` dies (case-sensitive match on that exact
  string); storage classes containing `nfs` (any case) die — both
  `STORAGE_CLASS` and `SNAPSHOT_STORAGE_CLASS` are checked (the latter
  defaults to the former); the corpus PVC is not.
- Operator booleans `CONTEXTUAL_EMBED_ENABLED`,
  `INGEST_REINGEST`, `INGEST_AUTHORIZE_FROM_CATALOG`,
  `CHAT_FOLLOWUP_ANCHOR_ENABLED`, `LLM_STREAM`,
  `QDRANT_OPERATOR_SECRET_ENABLED`, `FEEDBACK_ENABLED`, `OPENWEBUI_ENABLED`, `ANSWER_CODING_MODE_ENABLED` (unset keeps the pod's **true** default), `ANSWER_SELECT_ENABLED` and `ANSWER_EXPAND_ENABLED` (unset keeps the pod's **true** default), `ANSWER_SPL_MODE_ENABLED` (unset keeps the pod's **false** default), `CHAT_IMAGES_ENABLED` and `AGENT_NETWORK_POLICY` (default **true**, as are `OPENWEBUI_ENABLED` and `CHAT_FOLLOWUP_ANCHOR_ENABLED`)
  accept only `true/1/yes` or `false/0/no` (any case; unset keeps the
  default).
  `validate.sh` rejects any other value before the pipeline pushes
  images; the diagnostic names the key, never the value. One parser
  (`tunables.parse_strict_bool`, re-exported by `model_config`) serves preflight,
  `map_values.py` and the deadline range that `LONG_ANSWER_CHECK_PASSED` lifts.
- `validate.sh` and `deploy.sh` need only a namespace-admin identity.
  The validate reachability probe is
  API discovery (`get --raw /api`): an anonymous or invalid identity fails, and
  a namespace-scoped one passes. It does not use `cluster-info` (kube-system
  Services) or `/version` (anonymous).
- `validate.sh` probes each distinct data/snapshot StorageClass; unset/empty
  snapshots share the data class. `Forbidden` means existence unverified;
  `NotFound` means absent and fails; other client errors fail. A denied
  Namespace read still checks its Secret; denied Secret reads fail.
  SCC read success means OpenShift, a missing resource type means standard
  Kubernetes; denied/failed reads leave cluster type undetermined.
  Successful class reads prove existence only; NFS-name rejection cannot
  prove backend semantics. The platform owner qualifies RWO block data
  and snapshot suitability at the site.
- `scripts/airgap/model_config.py` owns pure validation of the resolved model
  inputs for both preflight and the values mapper. A reasoning alias requires
  a resolved reasoning/shared URL; enabled contextual embedding requires its
  URL and model. Invalid endpoint schemes or required model/URL pairs fail
  before the pipeline reaches image loading. Diagnostics name the field, not
  its value. Python 3 is required on the bastion for this check as well as
  mapping. URL resolution and caller/file precedence remain `common.sh`-owned;
  rerank's existing embedding-URL/model fallback is unchanged.
- Total request deadline: the chart value
  `requestDeadlineSeconds` defaults to 270 and renders `REQUEST_DEADLINE_S=270`
  on the agent pod, so every air-gap render carries it (the mapper emits no
  override). `Settings` keeps 0 for local/CI. 270 s is strictly below the route
  `timeoutSeconds`, client and `answer_timeout_s` (300 each); a test pins this. Probes are never admitted or limited.
  Operator keys `REQUEST_DEADLINE_S` (0..3600; nonzero must be below the route
  timeout, 300 s unless `ROUTE_TIMEOUT_S` sets it), `REQUEST_MAX_CONCURRENT`, `REQUEST_QUEUE_MAX` (0..1000) and
  `REQUEST_QUEUE_WAIT_S` (0..300) override or select the chart values
  `requestDeadlineSeconds`, `requestMaxConcurrent`, `requestQueueMax` and
  `requestQueueWaitSeconds` via `model_config.request_overrides` (preflight and
  mapper share it; diagnostics name the key, not the value). Empty means no
  override: the deadline stays 270 and admission ships ON at 4/4/30;
  `0` is an explicit selection (queue wait must stay above 0 while concurrency
  is above 0; the chart schema refuses it). Limits are per agent replica, so the
  default 3 replicas admit up to 12 concurrent upstream requests (plus 12 queued).
  Sizing rule: `REQUEST_MAX_CONCURRENT` = 2 x the engine's concurrent sequence
  slots; the site sets it from its own engine numbers.
  Request-body bounds, per agent replica:
  `REQUEST_MAX_BODY_BYTES` (chart `requestMaxBodyBytes`, default 25165824 =
  24 MiB, 1048576..268435456) is the largest body the agent accepts (larger is a
  fixed 413 before parsing); `REQUEST_BODY_BUDGET_BYTES` (chart
  `requestBodyBudgetBytes`, default 134217728 = 128 MiB, 1048576..4294967296) is
  the sum of bodies in flight (a request waits unread for at most
  `REQUEST_QUEUE_WAIT_S`, then gets 503 overloaded). Same empty-keeps-default
  path through `model_config.request_overrides`; the budget must be at least the
  cap (an empty side counts as its chart default): preflight, the mapper, the
  chart render and `Settings` each refuse a smaller budget. Both chart keys
  are required by the schema (a null override is refused, never a silent
  `Settings` fallback), and every `REQUEST_*` integer key now accepts up to
  10 digits (was 5) under its unchanged range check. A chunked body charges
  the full cap and bytes stay charged until the response ends, so with
  admission off the budget limits concurrent large uploads (about five at
  the defaults). A stalled upload is bounded by `REQUEST_DEADLINE_S` (chart
  270 s), after which it gets the fixed 504 and frees its bytes. **Warning:**
  `REQUEST_DEADLINE_S=0` leaves stalled uploads unbounded: each holds its body
  bytes (and on `/v1/chat*` its admission slot) until the client disconnects,
  so a few stalled clients can refuse every other body with 503.
- <a id="route-timeout"></a>Route timeout: `ROUTE_TIMEOUT_S` (1..3600, unset 300, the
  chart's `route.timeoutSeconds`) is the HAProxy timeout annotation of the Open WebUI
  Route, the outermost wait on an answer that this repository sets. Unset, every render is
  byte-identical to a deployment without the key. Validate and the mapper keep every wait
  inside it below it, each refusal a fixed message naming keys: a nonzero
  `REQUEST_DEADLINE_S` at least 1 s below it; with `REQUEST_DEADLINE_S` unset, the
  chart's 270 s below it (so the key is refused at 270 or less); `TOOL_RESEARCH_DEADLINE_S`
  below it; `REQUEST_QUEUE_WAIT_S` (30 s unset) not above it, since a body waiting for
  budget bytes outside `/v1/chat*` waits the whole queue wait, uncapped by the deadline,
  before its 503; and each mode's start-up rule against the deadline it then allows. Above
  600 s the allow-list proxy's read and send idle limits (600 s,
  `files/openwebui/proxy.nginx.conf`) render at the same value, so the proxy never cuts a
  wait the Route allows; at 600 s or less the proxy config is unchanged. The ceiling is the
  request deadline's own (3600 s): a longer Route only holds a silent connection that no
  agent deadline ends. Until the [long answer check](#long-answer-check) is recorded, a tool-research turn keeps its
  operation deadline below 300 s whatever the Route allows (ADR-0017 D6's interim rule): with
  `TOOL_RESEARCH_DEADLINE_S` unset, `TOOL_RESEARCH_ENABLED=true` is refused with a
  `REQUEST_DEADLINE_S` of 300 or more; set `TOOL_RESEARCH_DEADLINE_S` (at most 299) to run it
  beside a longer request deadline. With `LONG_ANSWER_CHECK_PASSED=true` the interim
  rule is lifted and the Route is the bound: `TOOL_RESEARCH_DEADLINE_S` takes 1 to 3599, below
  `ROUTE_TIMEOUT_S` (300 s unset), and with it unset a `REQUEST_DEADLINE_S` below the Route
  is accepted with the mode on ([paced lift](agent.md#tool-research-paced-lift)). To raise the chain, set the keys together in one `airgap.env` change and one
  deploy: `ROUTE_TIMEOUT_S` first, then `REQUEST_DEADLINE_S` below it, then the stage
  budget below the deadline ([rounds that fit](agent.md#rounds-that-fit)). Before raising
  it above 300 s, check what this repository cannot see, read-only: the ingress
  controller's own timeouts, which a namespace admin may not be able to read
  (`oc get ingresscontroller default -n openshift-ingress-operator -o jsonpath='{.spec.tuningOptions}'`;
  otherwise ask the platform team), whether a load balancer in front of the router has an
  idle timeout of its own (the platform team), and the annotations the Route carries
  after the deploy (`oc -n <ns> get route rag-openwebui -o jsonpath='{.metadata.annotations}'`).
  The long answer check, next, is what shows a long wait survives them.
- <a id="long-answer-check"></a>**Long answer check: `sh scripts/airgap/long_answer_check.sh`.** An answer of tool research, an
  investigation included, may take 300 s or more only with `LONG_ANSWER_CHECK_PASSED=true`: the operator's record that this
  command passed. It opens the connection on which a browser gets its answers (`/ws/socket.io` on `https://OPENWEBUI_HOST`),
  answers the signs of life that Open WebUI sends at least every 25 s, and passes when one still arrives 30 s after
  `ROUTE_TIMEOUT_S` (after 330 s when that is unset or below 300).
  - **When.** After the deploy that set `ROUTE_TIMEOUT_S`, on a machine that reaches Open WebUI the way the users do. A web proxy
    set in `https_proxy` is not used. Where the machine does not trust the site's CA, export `SSL_CERT_FILE=<CA file>`.
  - **What it touches.** No sign-in, no question, no model, no cluster login. The path is open before sign-in, as the
    sign-in page itself needs it; the command sends nothing to it but the replies to the signs of life.
  - **Verdict.** One line: `PASSED` (exit 0; set the key), `FAILED` with the second at which the connection ended (exit 1;
    leave the key unset), or `NOT DONE` with the reason (exit 2; nothing is known).
  - **Not checked:** the way inside the namespace, from the agent to Open WebUI. No site device stands there, and the agent
    writes a keepalive every 15 s.
  - The key's first name, `TOOL_RESEARCH_SPLUNK_PACED_CHECK`, still counts while the new one is unset.
- <a id="agent-shutdown"></a>**Stopping an agent pod.** A pod that is stopped, by a deploy, a
  rollback or a node drain, finishes the answers it is writing. Its `terminationGracePeriodSeconds`
  is the longest turn plus 30 s, so 300 s as shipped. The longest turn is the larger of
  `REQUEST_DEADLINE_S` and `TOOL_RESEARCH_DEADLINE_S`, or `ROUTE_TIMEOUT_S` with the request
  deadline off. An idle pod ends after about 5 s. That is the `preStop` pause: the server refuses
  new connections from its SIGTERM on, while the Service can send some for a moment longer. A
  chat summary that follows a finished answer is not waited for; a later turn writes it.
  - `airgap:deploy` ends when the old agent pods are gone, and says that it waits. Without that the
    smoke test and `airgap:prove`, which let the client pick a pod or refuse a pod being deleted,
    could meet the old release. The rollout itself does not wait for old pods, unless a namespace
    quota holds no further pod: then each new pod starts after an old one, and deploy asks for the
    rollout again (300 s each time, at most once per replica) while that goes on.
    `progressDeadlineSeconds` is the grace period plus 300 s for the same reason. A new pod that
    does not become ready is still reported after 300 s. With Argo CD the sync ends before
    these waits, which are the same.
  - A pod keeps the grace period it was created with. The first deploy of this rule therefore still
    stops the old pods after 30 s. A rollback to a release from before the rule runs that release's scripts, which do
    not wait: when its rollout, smoke test or prove meets a pod that still finishes answers, run it again.
- Model request arguments: `LLM_EXTRA_BODY` (one JSON object; single-quote
  it in the operator file) and `LLM_EFFORT_TRANSPORT` (`top_level`,
  `chat_template`, `none`) follow the same precedence/export path into
  `models.reasoning.extraBody` and `effortTransport` and the rendered agent pod.
  `model_config.model_argument_overrides` mirrors the application's refusals
  ([rules](agent.md#model-request-arguments)) so a refused selection stops at
  preflight, and the chart schema refuses the same keys for direct Helm callers.
  The mapper writes the object as one JSON flow mapping, never as block keys
  built from operator text, and refuses integers beyond 2^53 because Helm reads
  numbers as 64-bit floats. Unset renders neither variable.
- `LLM_TOKEN_COUNT_SOURCE` (`tokenize`, `completion_usage`, `auto`,
  `estimate`; [semantics](agent.md#token-count-sources)) follows the same path
  into `models.reasoning.tokenCountSource`; `model_config.reasoning_overrides`
  and the chart schema refuse other values. Unset renders no variable and keeps
  the application default `auto` (`tokenize` before the
  [default changes](#default-changes-1274)).
- Optional application budgets (`LLM_MAX_MODEL_LEN`, `LLM_RESERVED_OUTPUT_TOKENS`,
  `LLM_THINKING_RESERVE_TOKENS_SIMPLE` / `COMPLEX`), reasoning efforts
  (`LLM_REASONING_EFFORT_SIMPLE` / `COMPLEX`), `LLM_STREAM` and the chat history
  caps (`CHAT_MAX_TURNS` 1..200, `CHAT_MAX_PRIOR_TURN_CHARS` 200..200000)
  and the retrieval depth (`ANSWER_HIT_LIMIT` 1..100, `RETRIEVE_MAX_CHUNKS_PER_DOC`
  1..100), and the agent's pasted-image limits (`CHAT_IMAGE_MAX_BYTES`
  1024..20971520, `CHAT_IMAGE_MAX_COUNT` 1..8, `CHAT_IMAGE_MAX_PIXELS`
  4096..33554432) follow that same precedence/export path into
  `models.reasoning` and the rendered agent pod.
  <a id="window-reserves"></a>**A window its reserves fill.** A question's prompt gets `LLM_MAX_MODEL_LEN` less
  `LLM_RESERVED_OUTPUT_TOKENS`, its own thinking reserve and 128 tokens. When that leaves fewer than 400 tokens
  for a simple question and for a complex one, the model refuses every question: the instructions of the
  shortest prompt take more. Validate, the
  values step of a deploy, `airgap:config check` and the agent's start then stop with the numbers, for every
  model of the [models file](#models-file). A window that may still answer is never refused: how many tokens
  a prompt takes depends on the model, so one with little more than 400 answers few questions or none. Validate
  gives a notice when one of the two kinds has no room, or fewer than 7,000 tokens are left. A
  disabled model without room is a warning of validate and deploy, and stops nothing.
  <a id="answer-cut-off-by-length"></a>**Answers cut off by length.** The answer
  call's `max_tokens` is `LLM_RESERVED_OUTPUT_TOKENS` plus the path's thinking
  reserve, and reasoning spends it before the visible answer: an answer that
  ends `generation_incomplete` with `finish_reason: length` (the agent's
  `finish_reason_non_stop` alert) ran out of it. Two ways to give it room, both
  without a release: raise `LLM_RESERVED_OUTPUT_TOKENS` (every extra token also
  comes out of the prompt budget, which at the default 262,144-token window is
  felt only by prompts that nearly fill it), or set the measured site tunable
  `LLM_ANSWER_OUTPUT_CEILING`, which raises the cap to the room the counted
  prompt leaves, up to its value, and takes nothing from the prompt budget
  ([output ceiling](agent.md#answer-output-ceiling)). Either way a longer cap is
  a longer possible wait: keep it within what the served decode rate delivers
  in the answer call's time bounds (same section). The site's value is to be
  measured; the release recommends none. `LLM_LENGTH_RETRY_ENABLED` (off by
  default) asks a cut answer once more at the lowest offered effort when none of
  it was shown, and a cut planning reply once more at twice its cap; an answer
  cut after its text was shown always ends with a fixed line saying so
  ([length recovery](agent.md#length-recovery)).
  A site whose large prompts are slow to count (the agent's warnings
  `completion usage count failed` or `vLLM /tokenize failed` with `ReadTimeout`,
  `budget_verified: false`) can set the measured tunable
  `LLM_LARGE_PROMPT_BUDGET_ENABLED=true`: where a completion counts prompts, a large
  prompt that provably fits is then not counted, and an uncounted answer prompt gets an output cap in
  more cases ([large prompts](agent.md#large-prompt-budget)).
  The embed-input bound `EMBED_MAX_INPUT_CHARS` (1000..1000000; unset keeps
  the Settings 0 = unbounded) takes the same path through `model_config.embedding_overrides` into
  `models.embedding.maxInputChars`. That one value renders into the agent
  Deployment and the ingest Job alike, because it decides which inputs are
  refused, and it is never scoped to one pod. After changing it, run
  `airgap:deploy` and then `airgap:ingest`: an ingest run alone leaves the
  deployed agent on its previous value.
  The agent checks the dense query text, which is the default 92-character
  `dense_query_prefix` plus the query (18 characters plus the sentence's own with
  `DENSE_QUERY_INSTRUCTION` set). At 1000 and the default prefix, a query of 909 to 2000
  characters (`query_max_chars`) therefore gets the explicit embed-bound
  refusal instead of being embedded.
  `model_config.reasoning_overrides` enforces the existing Settings integer bounds,
  the `low/medium/high/xhigh` effort domain, `LLM_REASONING_EFFORTS` membership
  of both efforts (explicit or default) and strict streaming booleans; chart
  schema also enforces these types and ranges for direct Helm callers, whose pod
  then refuses non-member efforts at Settings startup. The shipped effort is
  `medium` on both routes: it is the
  `Settings` default, the `model_config` mirror and the explicit chart values
  `reasoningEffortSimple/Complex`, so a rendered pod always carries it unless the
  operator selects another. `xhigh`
  needs an application build that supports it. Unset/empty operator values omit
  the new pod env entries, preserving application defaults; explicit zero
  thinking reserves and streaming false remain present. These are application
  settings, not an inference-server reconfiguration: the operator must align
  them with the served model window. Existing UI, condensation and rerank
  selections keep their previous defaults and interpretation. Render/precedence
  evidence lives in `test_map_values.py`, `test_helm_chart_contracts.py` and
  `test_airgap_deploy_sh.py`; live model/deployment acceptance stays separate.
- **Maintenance rule:** `scripts/airgap/operator_keys.py` (stdlib-only,
  `python3 -I`-safe) is the single key registry for all operator keys. Every
  key entry declares its name, section, type, default, bounds/allowed values,
  one-line description, what it acts with ([no effect](#no-effect)), and surfaces. `OPERATOR_ENV_KEYS` in
  `scripts/airgap/common.sh`, the `TASK_OP_KEYS`/`TASK_*` bridge in
  `taskfiles/airgap.yml`, `airgap.env.example` key lines/sections, and
  `tests/fixtures/extension-surface.json` are sync-tested against the registry
  (`python3 -I scripts/airgap/operator_keys.py --check` and
  `tests/test_airgap_operator_config.py`). The extension-surface check builds its chart values
  from the mapper's output, so a value removed from `values.yaml` alone is caught by the chart
  contract test that pins the defaults (`tests/test_helm_chart_contracts.py`), not by that check. `common.sh`'s `export_operator_env`
  exports every non-empty `OPERATOR_ENV_KEYS` entry before invoking
  `model_config.py` or `map_values.py`, so file-only `airgap.env` assignments
  cannot be dropped by a hand-maintained export list.
- **Inspecting and checking operator config (`airgap:config`):**
  - `sh scripts/tools/run-task.sh airgap:config -- show` prints the effective
    configuration (same CLI/env > file > preset > default precedence as every
    stage), grouped by registry section and marking each key as `[default]`,
    `[set (file)]`, or `[set (env)]`. Secret-reference keys print the Secret
    name only (`(secret-ref)`); sensitive credentials (such as
    `TRACE_QUERY_PASSWORD`) print `<redacted>`, so the output is safe to paste
    into a receipt.
  - `sh scripts/tools/run-task.sh airgap:config -- check` checks for unknown
    keys in `airgap.env` (with "did you mean" suggestions), type and bound
    violations, cross-key rules, deprecated/retired keys, forbidden
    plaintext gateway keys, and process-env-only overrides set in the file. It
    emits fixed messages only (receipt-safe) and exits nonzero on errors.
    `airgap:validate` runs `config check` as a non-fatal warning first; run
    `airgap:config -- check` explicitly before `airgap:validate` when editing
    `airgap.env`.
  - <a id="unknown-keys"></a>**A misspelt key stops every command that changes or proves something** (`E_UNKNOWN_KEY`: ingest,
    generations, load, prove, smoke and the rest, as validate and deploy), before any
    change: the line would leave its key at the default without a word. The message has the name and the
    nearest known keys, never the value. It stops only where both hold: the name is close to a known key,
    and nothing can use it. So all other
    unknown names are one notice of validate and deploy, and the command goes on: a name like no key, one without a value or not in capitals,
    one that has a key's whole name in it (`NAMESPACE_OLD`, a value put aside), one that the file exports, and one that these
    scripts use (`ROUTE_DESTINATION_CA_FILE`). Variables that skopeo, helm, kubectl, Python, proxies and TLS libraries read
    (`CONTAINERS_REGISTRIES_CONF`, `KUBECONFIG`, `HTTPS_PROXY`) get no notice either.
  - <a id="no-effect"></a>**A key that is set and changes nothing** gets one line of validate, deploy and `airgap:config -- check` with the
    reason: another key switches its feature off, its number is not above the one it has to exceed, or a list does not name
    the tool it belongs to. For example: `RERANK_CANDIDATES has no effect on the service: RERANK_ENABLED is off`.
    Nothing is refused for it and no exit code changes.
    - The line speaks of the service that users reach. A check that a person starts for a feature that is still off
      (`airgap:qualify-tools`, `airgap:read-whole-probe`, the rank sweep) and an arm of the site evaluation switch the feature on for
      themselves and use its keys.
    - A key of one model is judged for that model; a key of the site is named only when no model uses it.
    - What an ingest run left in the index is not known here, so no line says that a key waits for it
      (`NAME_SWEEP_ENABLED`, `RETRIEVE_NAME_PHRASE_ENABLED`): the log of the ingest run says it.
  - **Another release's file.** A retired key left empty passes. With a value it is refused with its
    migration by every stage, as before. Every key that a former release had is known, retired or a
    notice, so an older `airgap.env` is never stopped as unknown. A key of a newer release is unknown here, and
    stops only when it is close to a key of this one: [go back](install_and_ops.md#going-back) with the older release's own workspace and file, or take the line out.
- The plaintext gateway-key guard (`LLM_API_KEY`, `EMBED_API_KEY`,
  `RERANK_API_KEY`, `CONTEXT_LLM_API_KEY`) refuses a file that sets one of them, also
  on a line that is refused for its form. Process-environment keys for
  `local:ask` stay allowed.
- Task discovery never loads private env files. Air-gap tasks bridge only
  caller-set operator values to `common.sh`; CLI assignments win over the
  caller environment before that script applies its precedence rule.
  `sh scripts/tools/run-task.sh airgap:dryrun` executes the pipeline with
  fixed stand-ins for its declared dry-run inputs, including the fake Open WebUI
  site inputs (`charts/rosetta/ci/`), so Open WebUI renders on. Other operator keys still
  follow `common.sh`; inspect that owner before supplying private config.
  Task `--dry` only previews commands and is not rendering evidence. Render
  custom values through
  `ROUTE_DESTINATION_CA_FILE=charts/rosetta/ci/openwebui-route-ca.pem sh scripts/tools/run-task.sh airgap:pipeline AIRGAP_DRYRUN=1`
  (with Open WebUI on the CA path is needed, and only as a shell variable for that command:
  it is not an operator key, so as a task argument it does not reach the scripts and in
  `airgap.env` it is [reported](#unknown-keys) as no key of the release) or the scripts with
  explicit environment.

## 3. Render pipeline

Qdrant deploys separately from `charts/qdrant-1.19.2.tgz`; the first-party
application chart uses the verified checkout. Both render offline with
checksum-pinned Helm 4.3.0. The packaging-selected PR job in
[the workflow](../.github/workflows/e2e.yml) executes `artifacts:helm-lint` and
`artifacts:helm-render` with `charts/qdrant-openshift.values.yaml`, the same
production-values owner deploy uses. Generated Secret data stays in
runner-temporary render output, outside logs/artifacts. First-party render
checks remain separate; Qdrant dry-run only prints upgrade argv.
Deploy reads every deployed registry image before mutation, including
`--skip-load` and standalone paths (see [image identity](#image-identity-across-archive-and-registry-formats)).
Deploy and pack require exactly one `charts/qdrant-*.tgz`. For live deploy
with a reachable packed `MANIFEST.txt`, its archive sha256 must match
`chart_sha256`; mismatch/missing fields fail closed before release commands.
Dry-run, and a no-MANIFEST run under the connected opt-out (see the
executing-checkout guard below), report "not release-verified".
`airgap.env` remains the only operator configuration owner. After `common.sh`
resolves precedence and validates inputs, `map_app_values` exports the declared
non-secret inputs to the deterministic serializer in `map_values.py`.

`airgap:deploy` writes `dist/rosetta-release-values.yaml`, runs Helm
schema/lint/template checks, checks the rendered read-only serving credential,
and verifies selected Secret keys and resource ownership before either release
is mutated. It then upgrades Qdrant and the application separately. The app
release never owns an ingest Job, corpus PVC or Qdrant resource. Generated
values/manifests are ignored evidence, not a manually editable configuration
surface. All Kubernetes env scalar values are strings, including all-digit
SHAs and revisions containing YAML-significant characters. The schema preserves
positive operator dimensions and worker counts without introducing the shadow
chart's former 4096-dimension or 32-worker ceilings.

`airgap:ingest` writes `dist/rosetta-ingest-values.yaml` and explicitly
renders the Job and external ingest-work PVC using `--show-only`. The scratch
claim is created only if absent; failed reads stop the operation. The existing
Job is deliberately deleted/replaced, waited for, and diagnosed by shell.
Ingest has no Helm hook and no automatic upgrade execution. Existing worker,
publication, retirement validation and `/work/inventory.jsonl` lock semantics
remain unchanged. Route configuration is not needed to render an ingest Job.

Compatibility and lifecycle decisions:

- Retired console Route (ADR-0018). No Route reaches the agent: the chart
  renders no `rag-agent` Route or ServiceAccount, no oauth-proxy sidecar and
  no Service port 8443 or serving-cert annotation. `AGENT_ROUTE` is a retired
  `airgap.env` key: any non-empty value makes validate and deploy refuse before
  any cluster call. The chart schema refuses `route.enabled` and
  `images.oauthProxy`, and `map_values.py` refuses release values that set
  them. `validate.sh` and `deploy.sh` share one preflight (`common.sh`,
  `check_route_exposure.py`). Every Route in the namespace is listed before
  mutation (a deployer that cannot list Routes fails closed): any Route other
  than the owned `rag-openwebui` Route whose backend or `alternateBackends` is
  the agent (`rag-agent`, `rag-agent-pods`), a Qdrant or the feedback Service is refused, and so is a
  `rag-agent` Route the release does not own. A chart-owned `rag-agent` Route
  is deleted before the first release mutation, so a failed rollout keeps no
  known path to the agent. After a successful rollout deploy deletes the
  service-CA serving Secret `rag-agent-tls` only when its
  `service.beta.openshift.io/originating-service-name` annotation is
  `rag-agent` and the Service no longer requests it; another Secret of that
  name stays with a notice, and a Service still requesting it fails the deploy
  with the command to run. Deploy never deletes the operator's cookie Secret
  `rag-agent-oauth-cookie`: while the live `rag-agent` Deployment or a pod mounts it
  (the first upgrade, or a retry after it failed) validate and deploy pass and deploy prints the delete
  command after the rollout, since a rollback to the previous bundle needs it.
  Once no release mounts it, validate and deploy refuse until it is deleted;
  an unreadable check refuses too. Procedure:
  [upgrading from a release with the agent Route](install_and_ops.md#442-upgrading-from-a-release-with-the-agent-route).
  Not covered here (site evidence): whether the agent ingress NetworkPolicy
  below is enforced for the unauthenticated 8080 port and not widened by site
  policies.

<a id="agent-networkpolicy"></a>
- Agent ingress NetworkPolicy (**default on**, a maintainer-approved
  default change). The chart renders `NetworkPolicy/rag-agent-ingress` unless
  `AGENT_NETWORK_POLICY=false` (strict boolean; `networkPolicy.enabled`). It
  selects only `app: rag-agent` pods and only `Ingress` (OpenObserve, the
  ingest Job and all egress are untouched; the OpenObserve egress-deny policy
  is a separate object that this toggle does not disable, and Qdrant has
  [its own policy](#qdrant-networkpolicy) under the same toggle). Rules: pods of the release
  namespace reach 8080; no router rule exists (no Route reaches the agent);
  with `METRICS_ENABLED=true` the monitoring namespaces
  (`policy-group: monitoring` or namespace
  `openshift-user-workload-monitoring`) reach 8080, whether or not the chart
  ServiceMonitor is deployed, except while z/OS dataset reads are on
  ([D3(c) amendment](#zos-read-deploy)); each namespace in
  `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES` (comma-separated DNS-1123 labels,
  no spaces or repeats, empty by default, matched by
  `kubernetes.io/metadata.name`) reaches 8080 only. Anything else, including
  another namespace calling `rag-agent:8080` such as an out-of-namespace MCP
  server, is denied until listed or the policy is disabled. A malformed
  selection, or a list with the policy disabled, fails before any mutation.
  Kubelet probes are expected to be unaffected
  (pod readiness after the policy is site acceptance). Missing platform labels
  show as failed scrapes while pods stay Ready;
  `AGENT_NETWORK_POLICY=false` is the opt-out. The policy is
  a member of the fixed ownership inventory (`check_app_ownership.py`), so the
  next ordinary deploy adopts its own policy; disabling it makes Helm remove the
  owned object with the release upgrade (no extra cleanup entry). Not proven by
  this repository, and site-gated: CNI enforcement, the platform
  label on the monitoring namespaces, denial from another namespace
  (service and pod IP), and coexistence with site policies. NetworkPolicies
  are additive, so a site allow-all or broad allow policy that also selects the
  agent pods voids the restriction.

<a id="qdrant-networkpolicy"></a>
- Qdrant ingress NetworkPolicy (**default on**, with the agent's:
  `AGENT_NETWORK_POLICY`, no key of its own). The application release renders
  `NetworkPolicy/rag-qdrant-ingress`, which selects the pods of the Qdrant release
  `QDRANT_RELEASE` in this namespace by the vendored chart's own labels. Ingress only; Qdrant's
  egress, DNS included, is untouched.

  | Port | Open to | Why |
  |---|---|---|
  | 6333 REST, 6334 gRPC | pods of this namespace labelled `app: rag-agent`, `ingest` or `generations`, and `rag-site-eval` while `SITE_EVAL_ENABLED` is on | the workloads that carry a Qdrant key |
  | 6333 REST | the Qdrant peers | a shard transfer by snapshot downloads from the sending peer over REST; without it the transfer does not complete |
  | 6335 peer | the Qdrant peers | consensus and shard traffic; the pinned server asks for no API key on this port |

  Every other pod is refused, in this namespace too: Open WebUI, the gateways, the collector, a
  debug pod, the bastion pod and any other namespace. Not affected: `oc port-forward` (it
  enters the pod from its node, so the snapshot and alias recipes work as before), `oc exec` into
  an agent pod, and the kubelet's probes.
  - **A maintenance pod you create by hand** (snapshot administration, `verify_placement.py`)
    needs `app: ingest` on its pod template. Without it the connection times out; Qdrant logs
    nothing, because the packet never arrives.
  - **Another client**, such as a platform scrape of Qdrant's `/metrics` or a tool in another
    namespace, needs a policy of the site's own. Policies are additive, so this one opens one port
    to one namespace and leaves the rest closed:

    ```yaml
    apiVersion: networking.k8s.io/v1
    kind: NetworkPolicy
    metadata: {name: site-qdrant-client}
    spec:
      podSelector: {matchLabels: {app.kubernetes.io/name: qdrant}}
      policyTypes: [Ingress]
      ingress:
        - from: [{namespaceSelector: {matchLabels: {kubernetes.io/metadata.name: <namespace>}}}]
          ports: [{protocol: TCP, port: 6333}]
    ```
  - **Rollout.** Deploy applies the Qdrant release first and this policy with the application
    release after it. The peers are admitted by the labels their pods already carry, so the policy
    may arrive before, while or after they form a cluster, and it restarts no pod. Deploying the
    previous bundle removes it, like any object that release does not render. Uninstalling the
    application release while Qdrant keeps running removes it too and opens every port, 6335 included.
  - **Limits.** A label is not a credential: whoever may create pods in this namespace can take one
    of these labels, so the API keys stay the control on 6333 and 6334. On 6335 the label is the
    only control, and the traffic stays plain text. Site-gated, as for the agent policy: enforcement by the site's CNI, and that no site
    policy allows more. A site that turns the toggle off restricts the Qdrant ports itself.

- Open WebUI docs front end (ADR-0007, ADR-0008, **default on**): `OPENWEBUI_*`
  keys, validated by `model_config.openwebui_config` before any mutation, render the
  objects, Route checks and Pipe install described in
  [Docs front end](#docs-front-end). Unset means on and, while a required site input is
  missing, the deploy and the chart render refuse; `OPENWEBUI_ENABLED=false` opts out and
  renders nothing.

- Splunk team-tool gateway (ADR-0015, **default off**): `SPLUNK_GATEWAY_*`,
  `SPLUNK_TOOL_GROUPS` and `TEAM_MODEL_EGRESS_*` keys render the gateway objects and the
  Open WebUI registration described in [Team tools: Splunk gateway](#splunk-gateway-deploy).
- GitLab team-tool gateway (ADR-0014, **default off**): `GITLAB_GATEWAY_*` keys, with the
  same `TEAM_MODEL_*` keys and `GITLAB_TOOL_GROUPS`, render the gateway objects and a second Open
  WebUI tool server described in [Team tools: GitLab gateway](#gitlab-gateway-deploy).

<a id="feedback-service"></a>
- Answer-feedback service (ADR-0005, **default off**). With
  `FEEDBACK_ENABLED=true` the application release renders `StatefulSet/rag-feedback`
  (one replica, the agent image started as
  `python3 -m uvicorn --factory rosetta.feedback.service:app_from_env`, one
  worker; no Qdrant, model, gateway or OTLP settings and no ServiceAccount token),
  the standalone claim `PersistentVolumeClaim/rag-feedback-data`
  (`FEEDBACK_STORAGE_SIZE`, default 10Gi, RWO on `STORAGE_CLASS`, never NFS,
  `helm.sh/resource-policy: keep`), a ClusterIP `Service/rag-feedback` (never a
  Route: the Route exposure preflight treats it as protected whether or not the
  feature is on) and `NetworkPolicy/rag-feedback-ingress`. The agent Deployment
  then gains `FEEDBACK_ENABLED=true`, `FEEDBACK_URL=http://rag-feedback:8080` and
  `FEEDBACK_API_KEY`. When off, nothing is rendered and the default render is
  unchanged byte for byte.
  - **Secret.** `FEEDBACK_SECRET` names an operator-created Secret with data key
    `service-token`, the bearer token the service reads as
    `FEEDBACK_SERVICE_TOKEN` and each agent pod as `FEEDBACK_API_KEY` (never a
    chart value; the chart renders no Secret). `validate.sh` and `deploy.sh` check
    that the key exists, without reading it, before any mutation. Rotation:
    replace the Secret value, then restart the StatefulSet and the agent
    Deployment (the bundled collector reads the new value by itself within a few minutes); a
    mismatch shows as agent `feedback_record status=401` warnings
    and `rag.feedback.records{outcome="failed"}`, never as an answer failure.
  - **Network.** Policies are additive and a pod selected by none is open to the
    namespace network, so the content store has its own policy. Data peer: pods
    labelled `app: rag-agent` of this namespace on 8080 only (not the ingest Job,
    debug pods or `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES`). With
    `METRICS_ENABLED=true` the monitoring namespaces (same two selectors as the
    agent policy) may also reach 8080; `/metrics` and every data route still
    require the bearer token, and the chart ServiceMonitor `rag-feedback`
    (same decision as the agent's) scrapes with that token. With the bundled
    [metrics collector](#trace-backend) on, its pod (`app: otelcol`) may reach 8080 too and
    holds the token as a mounted file. Because the bearer
    token would otherwise be the only control, `FEEDBACK_ENABLED=true` with
    `AGENT_NETWORK_POLICY=false` is refused before any mutation (and by the chart
    at render). Egress is untouched: a site that default-denies egress must allow
    agent to `rag-feedback:8080`.
  - **Purge.** The service purges its own retention window
    (`FEEDBACK_RETENTION_DAYS`, default 180, 1..3650): 30 s after start, then
    every 24 h, with `wal_truncated: false` and errors retried at 60/300/900 s
    then hourly ([agent.md](agent.md#answer-feedback)). Outcomes are on the
    bearer-protected `/metrics`; the [suggested alerts](observability.md#purge-alerts)
    are platform-owned and not shipped. With the bundled OpenObserve and `METRICS_ENABLED=true`,
    a panel of the [dashboard](observability.md#model-performance-dashboard) shows the hours since the last purge that worked.
    <a id="feedback-notice"></a>
  - **Users are told.** While the store is on, Open WebUI shows a notice that questions, answers and ratings are saved and
    read by the project team, for how long, and not to paste passwords (`rosetta.conversationNotice`, one more entry of
    `WEBUI_BANNERS`). It says whether [live and failed turns](#feedback-live-and-failed) are kept, and the
    [earlier messages of a chat](#feedback-replay) while they are. A user can dismiss it; it returns
    when a number of days or one of those keys changes. Switching the store off and deploying restarts Open WebUI without it; an open page
    shows it until it is reloaded. Every record and comment is also
    [screened for passwords](agent.md#saved-text-screening) before it is stored; there is no key for either.
    <a id="feedback-live-and-failed"></a>
  - **Live and failed turns (default off).** `FEEDBACK_LIVE_AND_FAILED_ENABLED=true` in `airgap.env`, a
    [site tunable](#site-tunables) of the agent, also keeps answers that used z/OS, Splunk or GitLab, with
    the list of reads, and questions that ended in an error
    ([what is stored](agent.md#live-and-failed-turns)). Without `FEEDBACK_ENABLED=true` it is refused by validate, the mapper
    and the agent's start-up (`FEEDBACK_LIVE_AND_FAILED_ENABLED=true needs FEEDBACK_ENABLED=true`).
    - *Before turning it on:* these answers can quote live system data. Whoever may `exec` into the store's pod or read its
      volume, snapshots and backups can read them, so check who that is
      (`oc adm policy who-can create pods/exec -n "$NAMESPACE"`).
    - *Users are told:* with the key on, the [notice](#feedback-notice) says that these are kept too, and for how long.
    - *Window:* 90 days, or `FEEDBACK_RETENTION_DAYS` when that is shorter; also after the key is turned off.
    - *Going back to a release without the key:* it opens the store and treats these records as ordinary ones, kept for the general
      window, exported and counted. Set `FEEDBACK_RETENTION_DAYS=90` or less while on it, and give
      nobody outside the team an export made there.
    <a id="feedback-replay"></a>
  - **Asking rated questions again (default off).** `FEEDBACK_REPLAY_ENABLED=true` in `airgap.env`, a
    [site tunable](#site-tunables) of the agent, also keeps with each answer the earlier messages of its chat and which excerpts the
    model was given ([what is stored](agent.md#replay-part)). Without `FEEDBACK_ENABLED=true` it is refused by validate, the mapper and the
    agent's start-up (`FEEDBACK_REPLAY_ENABLED=true needs FEEDBACK_ENABLED=true`).
    - *What it is for:* after a change, `scripts/airgap/replay_rated.sh` asks the badly rated questions again and shows
      what differs ([runbook](install_and_ops.md#replay-rated-answers)). Answers recorded before the key was on can be asked again too, without their chat.
    - *Space:* up to 64,000 characters of chat for each answer, usually far less. A long chat is stored again with every answer in it.
    - *Kept only when proven harmless:* a chat whose earlier answers are all Rosetta's own and used no z/OS, Splunk or GitLab. After an answer
      of another Open WebUI model, an edited answer, an image, an error or a summary, or once the chat is so long that its oldest messages are
      not sent, the record says `origin_unknown` and holds no chat. So do chats that began before the key was on.
    - *Users are told:* with the key on, the [notice](#feedback-notice) has one more sentence.
    - *Cost:* the command uses the agent's own model key, never a user's or a department's.
    - *Memory:* the command starts a second agent process in an agent pod while it runs. Run it at a quiet time.
    - *Going back to a release without the key:* take the key out of `airgap.env`. That release opens the store, does not show the kept
      chats, and removes them with their answers. Its exports do not hold them and do not say so.
  - **Lifecycle.** The pod runs the same image as the agent, so every release
    restarts it; records sent meanwhile are dropped and counted and ratings
    return `feedback_unavailable` (ADR-0005). The deploy waits for
    `statefulset/rag-feedback` and, on the release path, binds that StatefulSet
    to the verified agent digest after rollout. All five objects
    (`StatefulSet`, `Service`, `PersistentVolumeClaim`, `NetworkPolicy`,
    `ServiceMonitor`) are in `check_app_ownership.ALLOWED`, so the next ordinary
    deploy adopts its own objects. **Disabling** removes the workload, Service,
    policy and monitor with the release upgrade (no cleanup entry) but keeps the
    claim: **nothing purges while the service is off, so question and answer
    text stays on the volume past the retention window until the operator
    deletes the claim** (`oc delete pvc rag-feedback-data`, an explicit action;
    no deploy path ever deletes it, and retiring the feature for good means
    deleting it). **Re-enabling** adopts the retained claim and the first
    scheduled purge, 30 s after start, removes whatever aged out meanwhile.
  - **Backups.** A CSI snapshot of the claim, or SQLite's online backup API run
    inside the pod and copied out, contains question and answer text: store it
    with the claim's protection and expire it no later than the retention
    window, otherwise purged text survives in the backup. A restore can bring
    back records and ratings made after the backup; the startup purge re-expires
    anything past the window. Portable export/import:
    [install and operations](install_and_ops.md#exporting-and-importing-feedback-records-adr-0005).
  - Sizing is unmeasured: 10Gi, 50m/64Mi requests and 250m/256Mi limits are the
    maintainer's accepted starting defaults; measure real bytes per
    record before relying on them. Not proven by this repository, and site-gated:
    CNI enforcement of the feedback policy and denial from another
    pod, RWO claim binding and restricted-v2 group write on the site storage
    class, expansion and reclaim policy, snapshots, the bearer-authenticated
    scrape and monitoring-namespace labels, and the site egress policy.
  - Rater attribution is deferred (D5): ratings are stored anonymously.

- `check_app_ownership.py` accepts only the fixed first-party resource inventory
  in the selected namespace. Existing unmanaged Kustomize resources can be
  adopted with Helm's `--take-ownership`; another release, namespace, deployment
  manager or controller owner fails preflight. The refusal names the object it
  judged (apiVersion, kind, name; never values), for example
  `refused (application resource belongs to another Helm release: v1 ConfigMap/rag-openwebui-proxy)`.
  Every object the chart renders must be in that inventory, or the deploy after
  the one that created it is refused; a test feeds the full render back as the
  live inventory. This read-before-write check is not a lock: [one change at a
  time](#change-lock) is what keeps two deployments apart. Adoption changes management metadata, not authorization.
  Application installs/upgrades explicitly use `--server-side=false` to preserve
  client-side apply during migration. Helm 4's default server-side apply can
  adopt unchanged legacy objects but then conflict with `kubectl-client-side-apply`
  on the next image update. Use the same flag for application rollbacks; do not
  force conflicts or replace resources to bypass ownership checks.
- The first adoption also inventories disabled legacy optional objects using
  cluster API discovery. Discovery/read/ownership failures stop before either
  release changes. Once selected workloads are ready, deployment deletes only
  the checked legacy Jaeger leftovers (Jaeger is retired), the retired console Route/ServiceAccount
  (always inventoried, ADR-0018) and ServiceMonitor. This covers objects absent from the first Helm release's
  history. The cleanup inventory never permits a PVC.
- The one exception is a disabled ServiceMonitor read that returns
  `Forbidden`. OpenShift's namespace admin role has no `monitoring.coreos.com`
  rights, so this read is a notice: a leftover ServiceMonitor is not checked or
  removed, and deploy continues. A ServiceMonitor is metrics-only and never an
  exposure path, and that identity could not remove one anyway. Any other read
  failure, and every Route, Jaeger and ServiceAccount read failure, still stops
  before mutation.
- Disabled optional workloads, Routes and monitors are removed on upgrades of
  the Helm release. The OpenObserve PVC has `helm.sh/resource-policy: keep`: disabling
  tracing or removing the app release retains its data. Re-enabling tracing
  reuses that claim; moving to an external collector sets the destination in
  the same release that removes the backend, and the backend objects are
  deleted only after the rollout; neither application rollback nor uninstall rolls back data.
- `PULL_SECRET` and `GATEWAY_API_KEY_SECRET` remain DNS-subdomain names and
  Secret references. An absent pull Secret renders `imagePullSecrets: []` for
  first-party pods and `imagePullSecrets=null` for Qdrant. An absent gateway
  Secret omits key env entries. Selected refs require nonempty keys before
  mutation: by default agent `llm/embed/rerank-api-key`, ingest
  `embed/context-llm-api-key`, pull `.dockerconfigjson`.
  With `GATEWAY_API_KEY_SECRET_KEY` set, every model leg references that one
  data-key name instead, and deploy/ingest check that selected key. It requires
  `GATEWAY_API_KEY_SECRET`; neither setting contains credential material.
  No key values enter generated files or logs. Plaintext gateway key settings
  remain rejected by `enforce_product_rules`.
- `GATEWAY_CA_CONFIGMAP` remains a reference to `ca-bundle.crt`, mounted only
  in application containers. With Open WebUI on, deploy reads the public namespace
  Service CA into generated values and Helm reconciles the `rag-openwebui`
  reencrypt Route, including an existing Route's CA/timeout
  (`route.destinationCA`, `route.timeoutSeconds`); its namespace and
  operator Secrets must exist first. Dry-run uses an explicit `ROUTE_DESTINATION_CA_FILE`.
- Qdrant's tag is always derived from `QDRANT_IMAGE` and still strips `-unprivileged`
  before the upstream chart appends it.
  Snapshot class falls back to `STORAGE_CLASS`. Rehearsal-only sizing inputs
  (`QDRANT_EXTRA_VALUES`, `INGEST_WORK_SIZE`,
  `INGEST_EXTRA_PATCH`) retain their existing precedence and never change the
  production defaults. The last remains a client-side CI-only Job patch.
  `QDRANT_EXTRA_VALUES` and `INGEST_EXTRA_PATCH` are CI-rehearsal overrides:
  the scripts refuse them unless `CI_REHEARSAL=1` is in the caller's process
  environment (an `airgap.env` assignment never counts; never set it in the
  air gap). Even then the patched ingest Job may differ from the render only in
  container `resources` (no image, env/hash mode, security context, volume,
  sidecar or identity change), and the Qdrant release is rendered with
  `helm template` and refused unless it is private and hardened (no
  Ingress/Route, ClusterIP Services only, API-key Secret present, no host
  namespaces or hostPath, non-privileged read-only-root containers, the verified
  registry image) before any `helm upgrade`. The container check is an
  allowlist: no added capabilities and `drop: [ALL]`, `runAsNonRoot` with no UID 0,
  no `hostPort`, host namespaces or RBAC objects, and only the chart's own
  ServiceAccount. `CI_REHEARSAL` is captured read-only before the operator file
  is read, so the file cannot forge it.
- **Site sizing keys.** A quota-bound site fits the release with these
  `airgap.env` keys, not with the CI-only overlays. Unset keeps the shipped
  default, so the default render is unchanged. Qdrant:
  `QDRANT_DATA_SIZE` (`persistence.size`), `QDRANT_SNAPSHOT_SIZE`
  (`snapshotPersistence.size`), `QDRANT_CPU_REQUEST`, `QDRANT_MEMORY_REQUEST`,
  `QDRANT_CPU_LIMIT`, `QDRANT_MEMORY_LIMIT` (`resources.{requests,limits}`).
  Ingest Job (`ingest.resources`): `INGEST_CPU_REQUEST`, `INGEST_MEMORY_REQUEST`,
  `INGEST_CPU_LIMIT`, `INGEST_MEMORY_LIMIT`. Agent container
  (`resources.agent`):
  `AGENT_CPU_REQUEST`, `AGENT_MEMORY_REQUEST`, `AGENT_CPU_LIMIT`,
  `AGENT_MEMORY_LIMIT`. The agent defaults (requests 250m/512Mi, limits
  2 CPU/2Gi) come from a load measurement: concurrent image chats
  hold about 45 MiB each, and 512Mi was OOM-killed at 16 of them. A site
  whose quota cannot take the larger limits sets these keys. Agent memory is
  sized per replica (one pod: 512Mi request, 2Gi limit). The namespace needs
  `replicaCount` x that, plus one surge pod during a rolling update: the agent
  Deployment sets no `strategy`, so the Kubernetes default applies
  (RollingUpdate, 25% max surge rounded up, 25% max unavailable rounded down),
  which at 3 replicas adds one pod and removes none. At the defaults that is
  3 x 2Gi = 6Gi of memory limits (8Gi during a rollout) and 3 x 512Mi = 1.5Gi
  of requests (2Gi during a rollout). Splunk gateway
  (`teamTools.splunk.resources`, [Splunk gateway](#splunk-gateway-deploy)):
  `SPLUNK_GATEWAY_CPU_REQUEST`, `SPLUNK_GATEWAY_MEMORY_REQUEST`,
  `SPLUNK_GATEWAY_CPU_LIMIT`, `SPLUNK_GATEWAY_MEMORY_LIMIT`, validated like the
  agent keys. The defaults (requests 50m/128Mi, limits 500m/512Mi) are not
  measured yet. Enabling the gateway adds one such pod to the namespace quota,
  with no surge pod: its Deployment uses `Recreate`. GitLab gateway
  (`teamTools.gitlab.resources`, [GitLab gateway](#gitlab-gateway-deploy)):
  `GITLAB_GATEWAY_CPU_REQUEST` (default 50m), `GITLAB_GATEWAY_MEMORY_REQUEST` (128Mi),
  `GITLAB_GATEWAY_CPU_LIMIT` (500m) and `GITLAB_GATEWAY_MEMORY_LIMIT` (512Mi), each limit at
  least its request, validated like the agent keys, with the same unmeasured defaults and the
  same one pod without a surge. z/OS FTP bridge
  (`zosRead.resources`, [z/OS reads](#zos-read-deploy)): `ZOS_BRIDGE_CPU_REQUEST`,
  `ZOS_BRIDGE_MEMORY_REQUEST`, `ZOS_BRIDGE_CPU_LIMIT`,
  `ZOS_BRIDGE_MEMORY_LIMIT`, validated like the agent keys; the defaults
  (requests 50m/128Mi, limits 500m/512Mi) are not measured yet.
  `ZOS_READ_ENABLED=true` adds one such pod (`rag-mcp-ftp`, 1 replica) to
  the namespace quota, with no surge pod: its Deployment uses `Recreate`.
  The bundled OpenObserve is one pod (requests 100m/256Mi, limits 1 CPU/2Gi; only the memory limit can be
  set, as `openobserve.memory_limit` in [limits.yaml](#limits-file); [ADR-0006](adr/0006-openobserve-traces-metrics-backend.md), G6), also with no surge pod (`Recreate`).
  The ingest Job adds one pod (`INGEST_*` keys above; defaults requests
  4 CPU/8Gi, limits 16 CPU/32Gi) while `airgap:ingest` runs: corpus
  additions and maintenance runs (re-ingest, retirement), never during the
  upgrade's rollout: `airgap:deploy` renders the release without the Job,
  and the pipeline's optional ingest stage (`CORPUS_PVC` set) starts only
  after `airgap:deploy` has waited for the rollout. A quota fit
  sized only for the release and its rollout surge therefore refuses the
  Job: the quota must also take the running release plus the ingest pod
  (run an ingest outside a rollout, or size the quota for both). Where the
  quota cannot take the defaults, lower the four resource keys; a lower CPU
  limit slows the ingest, and `INGEST_WORKERS` is used as given. A refused
  Job stops `airgap:ingest` early with a fixed message
  (see [ingest wait](#ingest-quota-refusal)).
  Worker count and scratch size are
  `INGEST_WORKERS` and `INGEST_WORK_SIZE`. `EMBED_REQUEST_MAX_CHARS` (48000)
  and `EMBED_REQUEST_MAX_INPUTS` (16) bound each dense embed request the Job
  sends: lower them when the gateway's backend timeout cuts embed
  requests (a 504), since more workers share the same embedder.
  `EMBED_REQUEST_STREAMS` (1, 1..16, a [site tunable](#site-tunables) of the
  Job) is how many dense embed requests each worker keeps in flight; the
  endpoint then sees up to `INGEST_WORKERS` times that many. At 1 (the
  default, and unset) each worker sends one at a time, as before. It changes
  no vector, chunk identity or rules version, so it needs no re-embed; raise
  it only as far as the embedding endpoint and the gateway take the load. When the
  endpoint answers 429 the Job waits and asks again
  ([busy endpoint](ingest.md#embedding-endpoint-busy)); if its log shows many
  `embed_wait` lines, lower `EMBED_REQUEST_STREAMS` or `INGEST_WORKERS`.
  `EMBED_TIMEOUT_S` (60, 10..600 s, up to three decimals) and
  `QDRANT_INGEST_TIMEOUT_S` (120, 30..600 s) set the Job's embed read timeout
  and Qdrant client timeout; the agent's embed timeout is not keyed.
  The generations Job also takes
  `QDRANT_INGEST_TIMEOUT_S`. It never embeds, so the `EMBED_*` ingest keys
  do not render there.
  These are operator bounds inside the unbounded Settings fields, enforced by
  preflight, the mapper and the chart schema; unset renders nothing. CPU is whole/decimal cores or
  millicores (`500m`); memory and sizes need a Ki/Mi/Gi/Ti unit. Each value is
  validated before any change; a limit below its request (or below the default
  request when only the limit is set) is refused, and diagnostics never echo the
  value. A StatefulSet's
  volume claim templates are immutable: before any change `deploy.sh` reads the
  existing Qdrant StatefulSet (read-only) and refuses when the rendered
  data/snapshot sizes differ from it (the check renders the release's own chart overrides,
  less the image, storage classes and pull secret: `with_qdrant_overrides` in
  `preflight.sh` lists each override once), so keep the creation-time sizes in the
  file and grow a volume with `oc patch pvc` (`check_qdrant_volumes.py`).
  `QDRANT_EXTRA_VALUES` and `INGEST_EXTRA_PATCH` set outside `CI_REHEARSAL=1`
  refuse with a message naming these keys. These keys follow the
  [precedence rule](#2-environment-precedence) and the Task bridge like every operator key.
- **Agent runtime defaults.** The
  chart runs 3 agent replicas (`replicaCount`; no operator key) and sets
  three glibc allocator variables on the agent container (measured: peaks
  about 25% lower, idle memory back near startup after bursts):
  - `MALLOC_ARENA_MAX=2` caps the per-thread malloc arenas at two, so idle
    arenas do not each hold freed memory.
  - `MALLOC_TRIM_THRESHOLD_=131072` returns free heap top memory to the OS
    once more than 128 KiB is free, instead of keeping it.
  - `MALLOC_MMAP_THRESHOLD_=131072` serves allocations of 128 KiB and more
    (base64 image payloads) with `mmap`, released to the OS on free.

  The agent livenessProbe (`/livez`, period 20 s, 3 failures) has a 3 s
  timeout: a CPU-throttled agent answered in up to about 1 s, the Kubernetes
  1 s default.
- `deploy.sh` validates every operator string that becomes a Helm value before
  rendering (`STORAGE_CLASS`/`SNAPSHOT_STORAGE_CLASS`: DNS-1123 name,
  `QDRANT_RELEASE`: DNS-1123 label, the tag of `QDRANT_IMAGE`: image tag (refused as
  `QDRANT_IMAGE must be an image whose tag is ...`), `INTERNAL_REGISTRY`:
  `host[:port][/path]`) and passes them with `--set-string`, so a comma or `=`
  can never become a second chart value.
- Rollout waits remain Qdrant 600s, agent 300s and, with the bundled backend, OpenObserve and otelcol 120s each, Open WebUI (default on) 660s, the feedback StatefulSet 120s, the z/OS bridge 180s and the GitLab gateway 330s
  (the Splunk gateway, when enabled, 330s: its startup probe allows 300s for the start-up backend check), with bounded
  diagnostics on failure. Explicit ingest keeps its existing wait/diagnostics.

- The Qdrant service URL is derived as plaintext
  `http://<QDRANT_RELEASE>:6333` (in-cluster DNS). The `<release>-apikey`
  secret name follows `QDRANT_RELEASE` — renaming the release without a
  reinstall orphans the agent/ingest key references (and reinstalls
  rotate the key: roll the agent afterward).
- Qdrant credential separation: the chart stores two keys in
  `<release>-apikey` — full-access `api-key` and read-only
  `read-only-api-key`. The serving agent wires `QDRANT_API_KEY` to the
  read-only data key; ingest keeps the full-access one. Serving reads
  (query/search, collection info/exists, snapshot listing, `/readyz`)
  all succeed under the read-only key; mutations 403 and unknown keys
  401 (pinned by `tests/test_qdrant_auth.py` against the vendored image).
  Deploy and ingest preflight fail closed when the rendered manifests
  reference the wrong key (`check_agent_qdrant_key` /
  `check_ingest_qdrant_key` in `common.sh`); `sh scripts/tools/run-task.sh airgap:validate`
  pins the same contract on the chart template sources. Key values never appear
  in manifests, logs, or test output — only Secret names and data keys.
- Qdrant key rotation (chart-native): the chart generates both keys with
  `randAlphaNum 32` and reuses the existing Secret across `helm upgrade`
  while it exists. To rotate: `kubectl -n $NAMESPACE delete secret
  <release>-apikey`, re-run the Helm release step (`sh scripts/tools/run-task.sh airgap:deploy`
  regenerates both keys on upgrade), then `rollout restart` the agent
  Deployment and re-run ingest consumers so every pod picks up the new
  Secret revision. Verify with a real search (smoke) plus a revoked-key
  probe: the old key must 401 while the corpus (PVC-backed points) is
  untouched. Do not render with `helm template --dry-run` and apply the
  result: without cluster access the chart's Secret lookup misses and
  every render mints fresh random keys. With
  [the operator's own key Secret](#qdrant-operator-secret) none of this
  paragraph applies. Never put a `<release>-apikey` in place by hand
  without its third data key, `local.yaml`: a pod in the chart's form reads
  only that one, and starts without authentication when it is missing.

<a id="qdrant-operator-secret"></a>
**Qdrant keys the operator owns (`QDRANT_OPERATOR_SECRET_ENABLED`, default false).**
With `true` the Qdrant chart renders no Secret and generates no key: every render of one release and
configuration is the same bytes, which a deploy tool that only renders the chart needs
([ADR-0016](adr/0016-argo-cd-pinned-to-signed-release.md) D4). Qdrant reads both keys from the same Secret and
data keys as before (`charts/qdrant-operator-secret.values.yaml`), so the agent, ingest and the operator scripts
do not change. Set it in `airgap.env` and leave it there: it is a fact of the namespace, and the task command
line refuses it. `scripts/airgap/qdrant_keys.sh` owns the Secret; it shows no key, and runs only from a verified
release like `airgap:deploy`.

The Secret always holds three data keys: `api-key`, `read-only-api-key` and `local.yaml`, the chart's own copy of
both. A Qdrant pod in the operator's form reads the first two; a pod in the chart's form reads only `local.yaml`, and
runs without authentication when that is missing. So the same Secret serves both forms, and a pod that restarts at any
moment, also in a switch that stalled half way, asks for a key.

- **New namespace, or a Secret that was lost:** `sh scripts/airgap/qdrant_keys.sh create`, set the key, deploy.
  `create` never overwrites a Secret. Where Qdrant already runs, follow the restart order it prints.
- **Namespace that already runs, same keys:** `sh scripts/airgap/qdrant_keys.sh adopt`, set the key,
  `airgap:validate`, `airgap:deploy`. Helm deletes an object that leaves its release unless the live object says
  `helm.sh/resource-policy: keep`; `adopt` writes that and nothing else. `airgap:validate` and `airgap:deploy`
  refuse, before any change, a Secret that is absent, lacks one of the three data keys or does not say keep.
  Qdrant restarts once, pod by pod.
- **Rotation:** in a maintenance window, `sh scripts/airgap/qdrant_keys.sh rotate --confirm <release>-apikey`, then
  the order it prints: no ingest or evaluation Job runs; restart Qdrant and wait; restart the agent and wait; smoke.
  Nothing restarts by itself, and searches can fail between the two restarts. Then probe an old key: it must 401.
  It works in either form, and also repairs a Secret that lacks a data key.
- **The proof:** `airgap:smoke` asks every Qdrant pod for its collections without a key, and fails with
  `E_QDRANT_OPEN` when one answers anything but 401, or none answers. It does so with the key set or not.
- **Another writer of the Secret** (a vault, for example) keeps the name, all three data keys and the annotation.
- **Going back,** also to a release that does not know the key: remove the key and deploy. The keys stay. A Secret
  that `create` made is not Helm's, and Helm refuses it before it changes anything; hand it over first:
  `oc -n $NAMESPACE label secret <release>-apikey app.kubernetes.io/managed-by=Helm` and
  `oc -n $NAMESPACE annotate secret <release>-apikey meta.helm.sh/release-name=<release> meta.helm.sh/release-namespace=$NAMESPACE`.
  Do not use `helm rollback` after a rotation: a revision in the chart's form stores the keys of its time.
  `helm uninstall` in the chart's form deletes the Secret, also after `adopt`.

<a id="argo-cd"></a>
**Before you set `ARGOCD_PROJECT`,** have the platform team confirm that its Argo CD tracks objects by label
(`resourceTrackingMethod: label`; OpenShift GitOps 1.19 uses `annotation` unless they changed it). With `annotation`
the deploy works, but `prove.sh` fails, and the way back below deletes Qdrant's StatefulSet without giving the
objects back to Helm.

**Apply through the platform's Argo CD (`ARGOCD_PROJECT`, unset by default).** A first version, for a new development
namespace only ([ADR-0016](adr/0016-argo-cd-pinned-to-signed-release.md), amendment of 2026-12-22). With the
project's name set, `airgap:deploy` stays the one command. It makes every check and both renders as before; in
place of the two `helm upgrade` commands it applies the Application `rosetta` in `NAMESPACE`, asks Argo CD for
one sync with prune, and waits at most 600 s for the answer. Rollout waits, image checks, provisioning and smoke
follow unchanged. You get one view of every deployed object and of any difference from the release; no step of
the deploy goes away. Unset, nothing differs: the same Helm commands and no new registry repository.

- **What is applied.** Both charts come from `<INTERNAL_REGISTRY>/rosetta-charts` at the digest the signed MANIFEST
  records. The artifact (`charts-image.tar`, about 0.5 MB) is built from the committed charts when a release is
  packed, and `airgap:load` pushes it only while the key is set. The values file goes into the Application as text
  and each Helm flag as the field of the same meaning.
- **Way in, a new namespace:** `sh scripts/airgap/qdrant_keys.sh create`; set `QDRANT_OPERATOR_SECRET_ENABLED=true` and
  `ARGOCD_PROJECT` in `airgap.env` and leave them there; then `airgap:load`, `airgap:validate`, `airgap:deploy`.
- **It refuses,** before any change: a render in which the chart makes the Qdrant keys (`E_ARGOCD_KEYS`), a namespace
  name over 55 characters (`E_ARGOCD_NAMESPACE`), Applications it cannot read (`E_ARGOCD_UNREADABLE`), a checkout
  that is no packed release (`E_ARGOCD_RELEASE`), an Application `rosetta` that deploys something else, and one whose
  sync still runs. A deploy without the key refuses a namespace whose objects Argo CD deploys.
- **When the sync fails** (`E_ARGOCD_SYNC`) or does not end (`E_ARGOCD_TIMEOUT`), the message names the failing objects
  in Argo CD's words. "Argo CD has not started this sync" means that it does not watch the namespace, or that the
  project does not allow it.
- **Between deploys** nothing syncs by itself. Argo CD shows a changed or deleted object as out of sync; the next
  deploy repairs it. It does not show an environment variable that was only added: `prove.sh` finds that, on every
  workload. Whoever may edit Applications in the namespace can point this one at other charts until the next
  deploy; Argo CD checks no signature here. Limit that right to the operators.
- **Switching a feature off** removes its objects; a kept data claim stays.
- **Rollback:** the previous release's own `airgap:deploy`, with the same two keys. A release that does not know
  `ARGOCD_PROJECT` needs the way back first.
- **Way back to Helm**, from the workspace. The pods keep running, and volumes and keys stay. If the first command
  prints a finalizer, stop: with one, a deletion can take the objects with it. The block may be run again.
  Leave `,servicemonitor` out of `kinds` only if no deploy of this namespace ever had `METRICS_ENABLED=true`.

  ```sh
  : "${NAMESPACE:?set it as in airgap.env}" "${QDRANT_RELEASE:?set it as in airgap.env}"
  K="oc -n $NAMESPACE"; mine="app.kubernetes.io/instance=${NAMESPACE}_rosetta"
  kinds=networkpolicy,service,configmap,serviceaccount,persistentvolumeclaim,deployment,statefulset,cronjob,poddisruptionbudget,route,servicemonitor
  $K get applications.argoproj.io/rosetta -o 'jsonpath={.metadata.finalizers}'
  $K delete applications.argoproj.io/rosetta --cascade=orphan
  $K annotate $kinds -l "$mine,helm.sh/chart" --overwrite \
    "meta.helm.sh/release-name=$QDRANT_RELEASE" "meta.helm.sh/release-namespace=$NAMESPACE"
  $K label $kinds -l "$mine" app.kubernetes.io/instance-
  # Makes Helm the owner of the fields Argo CD wrote; without it a later deploy that changes one stops on a conflict:
  $K get $kinds -o json --show-managed-fields | python3 -I scripts/airgap/argocd_application.py handover |
    while read -r object patch; do $K patch "$object" --type=merge -p "$patch"; done
  # Only when `helm -n $NAMESPACE list` does not show the Qdrant release (Helm never installed it here):
  $K delete "statefulset/$QDRANT_RELEASE" --cascade=orphan
  ```

  Then remove `ARGOCD_PROJECT`, keep `QDRANT_OPERATOR_SECRET_ENABLED=true`, and run `airgap:deploy`. The last command
  deletes only the StatefulSet object: Helm cannot take it over from Argo CD, creates it again, and it adopts the
  running pods. If that deploy refuses with "deployed by Argo CD", it changed nothing: the message names an object whose
  kind was left out. Run the block again with that kind ("not found" for the Application and the StatefulSet is
  expected), then `airgap:deploy`. If the last command ran, nothing recreates a deleted Qdrant pod until that deploy succeeds.

Questions for the platform team before the first use: does the instance watch Applications in this namespace,
and under which project; does the project allow `oci://` sources from the site registry, and with which credential
and CA; does it add automated sync, self-heal or a finalizer; may its ServiceAccount in the namespace update and
delete every kind the charts render; who else may edit Applications there; does it track objects by label.

The published-bundle Kind lifecycle lane uses the same chart and values
mapper for A/A/B/failed rollout/recovery A/B/redeploy A. It checks admitted
fault injection, serving smoke and PVC identities. Independent rendered behavior
is checked by `tests/test_helm_chart_contracts.py`; producer round trips and
preflight/lifecycle behavior remain in the mapper and air-gap suites. The
retired parity oracle's coverage mapping is in [testing](testing.md#helm-coverage).
Helm rendering and Kind do not prove OpenShift or actual internal-site
qualification. Record unexecuted checks as not run in the candidate review;
they do not authorize production promotion.

## 4. Signing and provenance

The connected host packs one tarball: git bundle, Qdrant + OpenObserve
+ otelcol-contrib + ingest + agent image archives (plus the Open WebUI and proxy archives when their pins are recorded) ([image format](#bundle-image-format)), vendored chart, bootstrap script,
`MANIFEST.txt`, `PACKING_RECORD.txt`, digest enumeration, `THIRD-PARTY-NOTICES.txt`
([licensing](licensing.md); pack fails closed on an unrecorded dependency, image
digest or notice change, and bootstrap requires the member), the
[reference docs](#reference-docs) member `reference-docs.tar.gz`, offline signature,
and member checksums. Verify the tarball digest **before** unpacking, member
checksums **after**.

- Pack pulls (never builds) the app images from the registry tags of the
  checked-out SHA and fails closed on missing tags — pack only works on a
  green `main` SHA whose CI images exist. The owner is inferred lowercase
  from the git remote (GHCR 404s on uppercase). The git bundle pins HEAD
  explicitly so the air-gap clone lands on the packed SHA, and holds the history
  of that commit alone (HEAD and its branch), no other branch and no tag.
- `MANIFEST *_digest` lines are the archives' platform manifest digests (the
  manifest *list* pin resolves to one arch manifest when written, by
  construction) — the ref line carries the requested pin, the digest line
  carries the bundled bytes that load re-verifies. Confusing the two is the
  classic digest-mismatch false alarm.
- **One reader.** `scripts/airgap/release_facts.py` reads the two formats for every stage.
  `MANIFEST.txt` holds `key: value` lines: a line ends at a newline, and a fact is a key that
  occurs once. `SHA256SUMS` holds `<64 lowercase hex><two spaces><member name>` lines, each
  member once. A control character (U+0000 to U+001F, U+007F to U+009F), U+2028 or U+2029 in a
  MANIFEST line that is not blank, or anywhere in `SHA256SUMS`, refuses the file: another
  reader of the same bytes would end a line or a field there, or drop the character.
  Validate, load, deploy, ingest, the checkout guard and the release import ask the reader
  through `release_fact` in `common.sh` (it needs `python3`; the import says so when the host
  has none), and `scripts/gap/release.py` imports it; each prints its own fixed line, and a
  reader failure is a refusal, never a second parser. Readers left: `bootstrap.sh`, which runs
  before a checkout exists (`tests/test_airgap_release_facts.py` gives it and the reader the
  same files and requires the same verdict); `task_check_manifest` in
  `scripts/tools/task-artifact.sh`, which bootstrap and load source to compare the six
  `task_*` lines with the approved pin and whose bytes are a dev kit key input;
  `scripts/release_archive.py`, which runs on the connected side only, checks a whole signed
  bundle before it stores or after it fetches one and hands no fact to a stage; and the
  packed-bundle checks of `.github/workflows/e2e.yml`. `pack.sh` writes both files.
- <a id="bundle-image-format"></a>**Image format.** Image members are
  `oci-archive` tars under the unchanged member names (`qdrant-image.tar`,
  `app-<role>-<SHA>.tar`, ...), and the signed MANIFEST declares
  `image_format: oci-archive`. Pack copies with `skopeo copy --preserve-digests`,
  so each archive holds the registry's platform manifest, config and compressed
  layer blobs byte-for-byte: no conversion, no recompression (third-party layers
  keep their upstream gzip; app layers keep the gzip the factory pushed). Each
  `*_digest` therefore equals the upstream platform manifest digest (for a
  manifest-list pin, the amd64 entry of that list), and `*_config_digest` the
  upstream config. Pack, load and the SBOM inventory read each archive through
  `image_manifest.py` (`oci-layout` version, an `index.json` naming exactly one
  single-image manifest, and every manifest, config and layer blob present once
  with its descriptor's size and sha256); a missing, shadowed or altered blob,
  a second image, or another format fails closed with a fixed message before
  signing (pack) or before any push (load). Load refuses any `image_format`
  other than `oci-archive` before its `IMAGE_SHA` check, so a bundle never
  mixes formats.
- Rollback across the format change: a bundle packed before the `oci-archive` format (for
  example release `d53595e`) has docker-archive members and no
  `image_format` line. This release's `load.sh` refuses it with the fixed
  message "bundle image format is not oci-archive ..."; load it as before with
  that release's own `bootstrap.sh` and `load.sh` in a separate workspace
  ([rollback](install_and_ops.md#42-transfer--automated-bootstrap)). Its
  checkout-identity guard would refuse mixing it with this checkout anyway.
- Bastion prerequisites for `oci-archive`: skopeo ignores `TMPDIR` when it
  unpacks an `oci-archive` and uses `/var/tmp` unless the global `--tmpdir`
  flag is given. Where only a work directory is writable, put
  `--tmpdir /work/tmp` in `SKOPEO_ARGS` (for example
  `SKOPEO_ARGS="--authfile /work/auth.json --tmpdir /work/tmp"`); `load.sh`
  refuses before the first push unless that directory exists, is writable and
  has room for the largest member (at least 0.3 GB).
- Bastion load, as run at the site on 2026-11-03 (release 2cd8f67d):
  - Create every registry repository a release adds (the paths `load.sh` pushes under `INTERNAL_REGISTRY`, listed in
    [Quay image roles](#quay-image-roles): seven with the Open WebUI pair) and give the push robot Write on it
    before `airgap:load`; the push of a missing repository fails.
  - Set `SKOPEO_ARGS` uncommented in `airgap.env`, for example
    `SKOPEO_ARGS="--dest-cert-dir /work/registry-ca --dest-authfile /run/mfr-session/private/auth.json --tmpdir /work/tmp"`
    (registry CA, session credential, work tmpdir).
  - In every new bastion shell, run `. /run/mfr-session/private/env` first.
  - The bastion and dev kit images have no text editor: prepare
    `airgap.env` and notes outside and copy them in.
- A site
  `containers-policy.json` passed with `--policy` that admits only the
  `docker-archive` transport must also admit `oci-archive` (same
  `insecureAcceptAnything` scope: bundle trust is the signed checksum list,
  not registry signatures). The internal registry must accept OCI image
  manifests (Qdrant's platform manifest is OCI; Docker registry 2.x and
  current Quay do). A registry that rejects OCI manifests makes skopeo convert
  the push to Docker v2s2: the manifest digest changes but the config blob
  does not (observed with skopeo 1.22.2 on the Qdrant member), so load's
  config read-back passes and prints the registry digest, which deploy pins;
  it differs from the MANIFEST digest. Load refuses the tag only if the
  config itself changed.
- Release-signing custody: CI holds the key only as an **environment**
  secret `SNEAKERNET_SIGNING_KEY` of the GitHub environment `release-signing`
  (maintainer setup: Settings > Environments > New; Deployment branches =
  selected branches `main`; Required reviewers = the maintainer; move the secret
  there and delete any repository-level copy, since a same-repo PR workflow can
  read repository secrets). `airgap-package` selects that environment only for a
  manual `workflow_dispatch` on `refs/heads/main` (the required reviewer
  approves it); only that run produces a signed, promotable bundle. Every
  other run, including the nightly `schedule` (so it needs no daily
  approval), uses the secret-free `branch-unsigned` environment, packs with an
  ephemeral key and records `signed: ephemeral`; such bundles are not
  promotable. `SNEAKERNET_KEY_TRUSTED=true` is exported only for that
  dispatch on `refs/heads/main`. `tests/test_airgap_pack_sh.py` pins this.
- `signed: true` appears only with a custodied key (`SNEAKERNET_KEY_TRUSTED`);
  rehearsal keys record `ephemeral`. The label is honesty, never a trust
  root. Trust roots, strongest first: a `SNEAKERNET_TRUSTED_PUB` obtained
  out of band (load/bootstrap refuse mismatches byte-for-byte), the
  published key fingerprint in `PACKING_RECORD.txt`, HTTPS download of the
  tarball. Without a pinned pubkey, verification is TOFU: it binds members
  together but proves nothing about *which* key signed. The executing-checkout
  guard below therefore requires `SNEAKERNET_TRUSTED_PUB` outside dry-run,
  so load, deploy, ingest, validate and retire-legacy never run
  on TOFU alone outside the connected opt-out described there.
- Load re-verifies the signature, then checksums, then the `IMAGE_SHA`
  against the manifest, then every packed image digest (five, seven with the Open WebUI pair) — and pushes under fixed
  names: `qdrant/qdrant:v1.19.2-unprivileged`,
  `openobserve/openobserve:v1.2.0`,
  `otel/opentelemetry-collector-contrib:0.160.0`,
  `rosetta-ingest:<SHA>`, `rosetta-agent:<SHA>`, and, when the bundle carries them,
  `rosetta-openwebui:v0.13.4-slim` and `nginxinc/nginx-unprivileged:1.30.6-alpine`; an older bundle's
  `oauth-proxy-image.tar` is never pushed. Full SHA only, never
  `latest` or short SHAs. `INSECURE_REGISTRY=true` disables TLS
  verify on the pack-pull side *or* the load-push side depending on which
  script reads it.
- Load then reads every pushed tag back from the registry (`skopeo inspect
  --raw`, reusing the registry-access options of `SKOPEO_ARGS`/`INSECURE_REGISTRY`)
  and refuses unless the stored manifest is a single image whose config digest
  and layer count equal the packed archive's, whose own manifest hashes to the
  MANIFEST `*_digest`. A tag that resolves to anything else (swapped, mirrored,
  not overwritten, unreadable) fails closed with a fixed message and no
  `Loaded N images` line. Each verified image prints
  `==> verified <ref>@<registry manifest digest>`; that digest is the immutable
  pin. With the registry's manifest bytes kept in the archive it normally equals
  the MANIFEST archive digest, but a registry may re-serialize, so identity is
  the config digest, never digest equality (see
  [image identity](#image-identity-across-archive-and-registry-formats)).
  Dry-run reads no registry and says so ("not release-verified").
  Load also requires each `<image>_config_digest` in the MANIFEST to equal its
  archive's image config before any push. Deploy and ingest repeat the registry
  read-back and render by digest (see the image identity section below).
- Executing-checkout guard (`common.sh::check_checkout_sha`, run by load,
  deploy, ingest, validate, `prove.sh`, `retire_legacy.sh` and `qdrant_keys.sh`, before any cluster or
  Qdrant contact). Outside dry-run the checkout must be a
  verified signed release (ADR-0009 §1): a packed MANIFEST must be
  reachable, and:
  1. *MANIFEST authenticity.* The guard never reads a bare file. `SHA256SUMS`,
     `SHA256SUMS.sig` and `sneakernet-signing.pub` must sit next to it, and
     `SHA256SUMS` must list `MANIFEST.txt` exactly once with the file's real
     sha256 (checked first, so an edited `origin:` line is reported as an
     edit). The MANIFEST must declare exactly one release origin, byte for
     byte `origin: upstream` (written by `pack.sh`) or `origin: gap` (the gap
     pack, ADR-0009 §5); a missing, repeated or unknown origin is refused.
     The bundled key must then equal **the anchor for that origin**
     byte-for-byte, and the signature over `SHA256SUMS` must verify with it,
     which authenticates the origin line itself. The anchors are
     origin-tagged in `RELEASE_TRUST_ANCHOR_VARS`: `SNEAKERNET_TRUSTED_PUB`
     for `upstream` (required for an upstream bundle) and
     `SNEAKERNET_GAP_TRUSTED_PUB` for `gap`. So a gap-signed bundle that says
     `upstream`, an upstream-signed one that says `gap`, and a third key are
     each refused, and the origin printed in records is never a false label
     (like `signed:`, it is not a trust root on its own). Every configured
     anchor must be a readable plain file (not a link) outside the executing
     checkout and outside the bundle directory it verifies (an anchor is never
     supplied by the artifact it vouches for, so never a tracked
     `gap/records/*.pub`), and the two anchors must hold different keys
     (compared as keys, not bytes). Operators keep them in `/work/anchors/`
     on the bastion ([install and ops](install_and_ops.md#42-transfer--automated-bootstrap)).
     Nothing is cached: each live-stage run re-checks the files. Image
     archives stay load.sh's `sha256sum -c`; only this MANIFEST link is
     rechecked.
  2. *Identity.* HEAD must equal the packed SHA and no tracked file may differ
     from it, staged or unstaged (scripts, charts, Taskfile — the whole
     tracked tree).
  3. *No hidden edits.* `git diff` trusts the index, so any tracked file
     flagged assume-unchanged or skip-worktree (`git ls-files -v` tag other
     than `H`; sparse checkout sets skip-worktree) is refused, with or
     without an edit. An unreadable index is refused. Clear the flags with
     `git update-index --no-assume-unchanged/--no-skip-worktree`. The guard's
     git reads are pinned to the executing checkout and ignore replace refs
     and the caller's `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, object
     store, namespace and config variables; the rest of the stage
     keeps its environment.
  Refusals are fixed messages naming neither files nor contents; `git diff
  HEAD` lists edits. Untracked files (`airgap.env`, `dist/`, generated
  output) stay allowed, so site values belong in the untracked `airgap.env`.
  Nothing is reset or overwritten; after the cause is fixed the next run
  passes. A claimed release also fails closed when its identity cannot be
  established: an unverifiable MANIFEST or one without a `sha:`, a checkout
  git cannot resolve (a copied tree without `.git`), or bundle evidence with
  no readable `MANIFEST.txt` — so launching load/deploy/ingest/validate
  directly, setting `IMAGE_SHA` to the packed SHA, or deleting/forging
  `MANIFEST.txt` never bypasses checkout identity; rerun `bootstrap.sh` to
  restore it. *Bundle evidence* is `dist/SHA256SUMS`, or a `../SHA256SUMS`
  that names `MANIFEST.txt` (the documented unpack-next-to-the-clone layout
  that `find_manifest` and load.sh search; every packed bundle's list names
  it). An unrelated `../SHA256SUMS` that does not name `MANIFEST.txt` is not
  evidence, so connected development (under the opt-out below) in a directory
  beside such a file is not refused. Counting evidence can only make the guard refuse, never pass.
  A missing MANIFEST and a missing anchor are refused too, each with a
  fixed message naming the fix. Only dry-run still runs,
  printing "not release-verified" on stderr — never a release-verified
  result.
  *Connected opt-out.* `AIRGAP_UNVERIFIED_CHECKOUT=1` restores the pre-F1
  rules for connected developers and the connected CI and Kind lanes: no
  MANIFEST runs with the "not release-verified" notice, and without an anchor
  the signature check is TOFU (a configured anchor still pins the key for the
  declared origin); a reachable MANIFEST is still checked against HEAD and the
  tree, and one without an `origin:` line (packed before origin tagging) is read as
  `upstream` with a notice. It is read
  from the process environment only (an `airgap.env` assignment is ignored)
  and is refused with a fixed message unless `CI_REHEARSAL=1` is in the
  process environment too; any value other than `1` or unset is refused.
  Never use it in the air gap: gap rehearsals use signed gap releases.
  `bootstrap.sh` applies the same tracked-change and
  index-flag refusals to an existing workspace before copying artifacts into
  `dist/`. Not covered: edits to files the checkout does not track
  (`airgap.env` is operator config by design), and an anchor file that is
  itself replaced on the bastion. The guard runs from the bundle's own
  checkout, so a malicious bundle could carry its own lying guard. Upstream
  bundles are checked before anything runs by the Windows anchor bootstrap.
  A gap bundle is verified by the installed release's code before promotion
  (`scripts/gap/release.sh verify`, ADR-0009 §5, F6), and no candidate code
  runs while it is packed, signed or verified: there is no build step, so
  nothing from the candidate can write the anchor files, `airgap.env` or an
  operator workspace on `/work`
  ([gap release runbook](runbooks/gap-release.md)).
- *Gap release stage.* After the guard above, load, deploy, ingest
  and retire_legacy run a bundle whose authenticated origin is `gap` (in
  dry-run: whose MANIFEST says so, read with the same origin rules) only in a
  stage the process environment declares (`check_gap_release_stage`;
  `airgap.env` values, exported too, are ignored on every entry point,
  `pipeline.sh` included; a `readonly` one is refused):
  a rehearsal (`GAP_REHEARSAL_INSTALLED_WORKSPACE` and
  `GAP_REHEARSAL_KUBE_CONTEXT`), whose target `release.py rehearse-guard`
  resolves and judges with `rehearse-check`'s refusals before any registry
  or cluster write, or a promoted release (`GAP_PROMOTE_IDENTITY`, the sha256
  of the bundle's signed `SHA256SUMS`). `deploy.sh` records a declared
  promotion in the workspace's untracked `dist/gap-promotion.txt`
  only after its rollout completes; a failed or dry-run deploy and every
  other stage never write or refresh it. With nothing declared, a later stage
  from that workspace runs as that promotion only while the file is byte for
  byte what the promotion would write there now: the identity of the bundle
  whose signature the guard above has just verified, the workspace's
  physical path and directory inode, and the stage's `NAMESPACE` and
  `INTERNAL_REGISTRY`. A workspace copied or moved to another path, an
  edited file, another bundle or another target is refused with the first
  field that differs, and a declaration always wins over the file. The
  inode is only a best-effort check (a filesystem may reuse it when a
  workspace is removed and restored at the same path): what holds is that
  only the bundle and target recorded at that path can pass.
  *Explicit exception, approved by the maintainer.*
  The file stands in for the export, and nothing in it is secret: a file
  written by hand with the right bytes declares a promotion too, so it is not
  an attestation. Basis: write access to the bastion `/work` volume is held
  by exactly the people with live-namespace rights, who can export
  `GAP_PROMOTE_IDENTITY` anyway. Residual: persistence. The file covers every
  later undeclared run by anyone in that workspace, not only the run of the
  person who typed an export, until it is removed (runbook step 10 removes it
  from an abandoned or superseded workspace). Voiding condition: if `/work`
  ever becomes writable by anyone without live-namespace rights (for example
  backups or restores by another team, or another pod mounting the volume),
  the exception lapses and this design must be revisited. A workspace copied
  to another path, a rehearsal workspace, another bundle or another target
  still cannot declare a promotion. `airgap:config check` reports
  any of the three variables set in `airgap.env` as honoured from the
  process environment only. Upstream and unpacked runs are unchanged
  ([gap release runbook](runbooks/gap-release.md) steps 7 to 10).
- `bootstrap.sh` cannot source `common.sh` (no clone exists yet), so it
  carries an inline twin of the trust check (bundle signature, then the
  anchors, then `SHA256SUMS`, then the `gap_*` MANIFEST fields: all four
  exactly once on `origin: gap`, none on `origin: upstream`, as the
  shared chain check requires too). There the anchors stay optional for an
  upstream bundle, since bootstrap only creates the workspace; an
  `origin: gap` bundle is refused without `SNEAKERNET_GAP_TRUSTED_PUB`; every later live stage requires the
  one for the bundle's origin (guard above). When either anchor is set, it
  checks `MANIFEST.txt` against its signed `SHA256SUMS` entry, then reads
  its `origin:` and requires the bundled key to equal that origin's anchor;
  an anchor inside the bundle directory, a link, or two anchors holding the
  same key are refused. With no anchor its output is unchanged. It clones into
  `AIRGAP_WORKSPACE` (default `qdrant-pdf-rag`), skips the clone when a
  repo already exists, copies (not links) the archives into `dist/`, and
  seeds `airgap.env` from the example only when absent — never overwriting
  operator edits. Artifact discovery searches `dist/` then the parent dir.
  Artifacts are staged in `dist/.bootstrap-staging`, verified there (signature
  and every member checksum), and only then moved into `dist/`, with
  `SHA256SUMS.sig`, `SHA256SUMS` and `MANIFEST.txt` last, so a failed copy or
  a failed verification leaves `dist/` and `airgap.env` byte-identical and
  an interruption never yields a mixed bundle that verifies. `dist/` is never
  swapped wholesale: operator files and earlier releases' archives stay. If
  the process was killed uncleanly the staging directory remains. A failure
  before promotion preserves existing `dist/` bytes; interrupted promotion
  may have replaced members before the acceptance metadata moved. The next run
  refuses the stage and warns that `dist/` may be partial. Do not use it: remove
  only `dist/.bootstrap-staging`, rerun the complete verified bundle and require
  signature/member verification before load. Bootstrap never deletes a leftover
  stage on its own initiative; operator files remain through recovery.
  A bundle packed before ADR-0018 still lists the retired
  `oauth-proxy-image.tar`; it is not this release's: bootstrap and the gap
  release tool refuse its member set (one list, `release_facts.py`), and
  `airgap:load` never pushes the member.
- <a id="reference-docs"></a>**Reference docs.** `reference-docs.tar.gz`
  is a required signed member: the project's own docs from the packed commit
  (`README.md`, `AGENTS.md`, `LICENSE`, `docs/` with the ADRs and
  `docs/architecture.md`, the vendored Qdrant skills) plus every upstream doc set
  pinned in `scripts/airgap/reference-docs.json` (version-matched docs of the
  shipped and called components and the main Python libraries; the OpenShift
  subset is the path list `scripts/airgap/reference-docs-openshift.paths`). Each
  row pins an archive URL, its sha256, kept-path globs and the licence files.
  Pack reads each archive from `AIRGAP_REFDOCS_CACHE` (a directory of archives
  named by their sha256; when set, pack never downloads, like
  `AIRGAP_TASK_ARCHIVE`) or `.tools/cache/reference-docs`, else downloads it from
  the pinned URL (about 1.4 GB in all, eight archives at a time, each deleted
  after use), and fails closed on a sha256 mismatch. Archives are untrusted: an
  absolute member name, an empty, `.` or `..` component, a second top-level
  directory or a duplicate refuses the archive, kept or not; a kept path
  (licence files included) outside the bundle name
  rule (printable ASCII without backslash, what bootstrap step 5 accepts), a
  link or special file inside the kept subset, a missing licence file or an
  include that matches nothing refuses the set. A member that is not kept is
  never written, so its characters do not matter. Only regular files of
  the kept subset and their licence files are copied; nothing upstream is built,
  rendered or executed (raw Markdown, MDX, AsciiDoc, reST, Hugo/Docusaurus
  sources; the CPython set is python.org's own rendered HTML and text). The
  member holds `reference-docs/INDEX.md` (set, component, version, source@sha,
  licence, path), `reference-docs/FILES.sha256` (every file) and is
  deterministic for a given commit. MANIFEST binds it (`reference_docs_sha256`,
  `reference_docs_sets`), the SBOM lists every set, and every set has a
  license record ([licensing](licensing.md#reference-docs)); a set without an
  upstream licence cannot be expressed in the manifest. Bootstrap step 5 lists
  the member (regular files under `reference-docs/` only, no `..`), unpacks it
  into `dist/.reference-docs-staging`, requires every file to match
  `FILES.sha256` and no unlisted file, then replaces `dist/reference-docs/`;
  a refusal leaves the previous release's docs in place. The vLLM
  `--help=all` capture (generated engine-args and metrics pages) is a follow-up.

<a id="release-archive"></a>
### Release archive

The 3 newest site releases are kept as **private** GHCR OCI artifacts at
`ghcr.io/yonatan895/qdrant-pdf-rag-release-archive:<release-sha>`, as input
for the previous-release to new-release upgrade lane. Each artifact holds the
loose signed bundle members that the site received, one layer per member.
[`release-archive.txt`](../release-archive.txt) is the only record. It holds
one row per release: SHA, manifest digest, SHA-256 of the signing public key
file, and the packed MANIFEST `date:`. Consumers pull by that digest, never by
tag. `scripts/release_archive.py` writes the record. It uses ORAS
([pin](../scripts/tools/oras-pin.txt), installed offline by
`scripts/tools/install-oras.sh --archive`, binary checksum verified before
every run) and `gh` for the Packages API:

- `verify`/`push --bundle DIR --release-sha SHA --trusted-pub PUB` fails
  closed before any registry call in these cases: the bundled key differs from
  the out-of-band key, the `SHA256SUMS.sig` signature does not verify, a file
  is unsigned or missing, a member checksum does not match, or MANIFEST does
  not name `SHA`. Push refuses when the package is not private, both before and
  after the push; that state is fixed in the package settings and never by the
  tool. Push never overwrites an existing tag. A tag that already exists with
  identical layers is adopted, which recovers a push that was never recorded.
- Privacy boundary: push only with the maintainer's own `gh` credentials. Never
  push this package from a workflow with `GITHUB_TOKEN`, and never add an
  `org.opencontainers.image.source` annotation. Either one links the package to
  the public repository, so it needs a visibility decision first.
- `pull --digest D --out DIR --trusted-pub PUB` accepts only a recorded
  digest and the recorded key. It refuses a manifest that does not hash to `D`.
  It downloads each layer blob over the registry API with HTTP Range, using the
  registry bearer token, which is kept in memory and never printed. The registry
  is pinned to `https://ghcr.io` (loopback only for tests), and the `gh` token is
  sent only to a token realm on exactly that origin; a challenge naming any other
  realm is refused before credentials are sent. A dropped connection resumes from
  the partial file `.DIR.partial/<layer digest>.partial` beside `DIR`, also
  across reruns; partials of other artifacts are left in place and reported. A server that ignores Range restarts the blob from byte 0.
  The registry's redirect to blob storage is followed without the
  `Authorization` header. `--attempts` bounds consecutive tries without
  progress, with exponential backoff (`--backoff`). The whole file is then
  re-hashed against its layer digest; on a mismatch the partial is deleted and
  pull refuses. `DIR` may hold only this artifact's members, and a member that
  already matches is kept. Finally pull re-runs the full bundle verification.
- `list [--remote]` prints the rows newest first and marks which ones prune
  removes. `prune` keeps the 3 newest by packed date, and refuses `--keep`
  below 3. It deletes a dropped digest's package version, then its row. A rerun
  converges. `prune` needs the `delete:packages` gh scope.
- SIGTERM exits through cleanup, so the temporary registry config holding the
  `gh` token is removed. SIGKILL cannot be handled and may leave it in `TMPDIR`.

## 5. Sizing and security

Model servers (reasoning, dense embed, reranker) live in a
platform-team-owned pool with its own resources — this repo neither
deploys nor sizes them, so model VRAM/RAM/CPU is out of scope here.
Everything below sizes this repo's workloads only (Qdrant, agent,
ingest, OpenObserve, otelcol). Where this guide says prod has ≥10× local, that means
CPU/RAM/disk for those workloads, not model GPU/VRAM.

Prod values assume a real OpenShift cluster; the single-node Kind path
shrinks them via overrides that must never reach prod (a 3×16Gi Qdrant
cannot schedule on one node — proven).

- Prod Qdrant: 3 replicas, 500Gi data + 500Gi snapshots on RWO block,
  4 CPU/16Gi requests, 8 CPU/32Gi limits, project-assigned UID/GID and
  volume group from `restricted-v2`. Project-range
  admission and volume writes must pass site OpenShift acceptance; fix demonstrated
  incompatibilities in this production configuration, never by granting
  `anyuid` or hiding security changes in a local sizing override.
  `readOnlyApiKey`, PDB maxUnavailable 1,
  hostname spread. Inter-node gossip is plaintext on the CNI
  (`enable_tls: false`) — mounting no cert avoids startup crashloops.
  No public Route, ever.
- Qdrant RAM estimate. The per-component formulas are kept here because the vendored
  `qdrant-sizing` skill dropped them at pin `e80a4d52`. Let `n` be points × replication
  factor on a node.
  - Resident in RAM:
    - the quantized dense copy, `n × DENSE_DIM × 1 B` for INT8 and `n × DENSE_DIM × 0.5 B`
      for TurboQuant 4-bit ([dense quantization](#dense-quantization));
    - HNSW links, about `n × m × 2 × 4 B × 1.2` (`m` = 16);
    - the ID tracker, about `n × 52 B`;
    - payload indexes, roughly twice the bytes of the indexed fields.
  - On disk, read through the page cache:
    - the float32 originals, `n × DENSE_DIM × 4 B`, which rescoring reads;
    - sparse vectors plus their inverted index, about 1.5× the stored non-zeros, for each of the
      two word vectors a passage stores ([ingest](ingest.md#heading-entries));
    - payload, about 1.5× its raw size.
  - Add about 50% for point metadata and the optimizer's temporary segments, and leave page cache
    for the rescore reads. These are estimates; the real figures come from
    `GET /collections/{name}/memory`.
  - <a id="publish-memory"></a>During a publish a peer holds the serving generation and
    the new one. While a collection's optimizers run, the peer's heap also grows with every
    point written into one shard and is given back only after the writes stop; that
    growth, not the two generations, is what a memory limit met first in a lab (a publish
    over 102,000 points in one shard was killed at 2.81 GiB under a 3000 MiB limit). With
    [`INGEST_DEFER_OPTIMIZERS`](#deferred-optimizers) on (the default) the same publish
    peaked at 1.67 and 1.75 GiB in two runs, and the peak of the index build that follows
    the writes stayed within about 0.4 GiB of the built generation's own resident size
    (1.37 GiB against 0.99 GiB at 200,000 points in one shard, and as close with six
    shards built side by side on one peer). Size a peer's memory limit for
    both generations by the formulas above. That margin is a lab figure and was not measured
    at a production size, so it is not a sizing rule; the lab figures and what was not
    measured are in [ingest](ingest.md#deferred-optimizers-measured).
    They were taken with one word index. The second one ([ingest](ingest.md#heading-entries)) is held in
    memory too while segments are written, with deferred optimizers for the whole new generation until its
    index build. By estimate, not measured: 12 bytes for each different word of a passage, up to twice
    that as the lists grow, so 1.2 to 2.4 GB for a million passages of 100 words on each replica.

<a id="dense-quantization"></a>
- Dense quantization (site tunable `DENSE_QUANTIZATION`, ingest Job, class measured).
  `scalar_int8` is the default and creates exactly today's INT8 scalar quantization
  (`quantile=0.99`, `always_ram`). `turboquant_bits4` creates Qdrant's TurboQuant
  quantization at 4 bits (`always_ram`) and halves the quantized copy. Cosine distance,
  the embedding model, chunk identity, the stored float32 originals and the search
  parameters (`hnsw_ef` 128, rescore, oversampling 2.0) are the same for both. The key is
  not part of the representation manifest: changing it costs no model time.
  - Measured locally on a retired 234,723-point, 4096-dimension corpus with 1,000 synthetic
    queries made from corpus vectors (not real questions), against exact float32 search,
    re-quantizing one collection in place on the pinned server: blend recall@8 0.9925
    (INT8) and 0.9930 (4-bit) at the serving search parameters, 0.965 and 0.971 without
    rescore; quantized copy 962 MB and 483 MB. Fresh builds on a newer server differed by
    less than INT8's own spread between builds. Not measured: real questions, fused or
    reranked results, rescore reads from a cold disk.
  - Before any serving namespace sets the key, a generation built with it in a test
    namespace is compared with a `scalar_int8` one on real questions (never the holdout).
  - What a change costs. Every change of the key, setting it back included, builds one more
    full-size data generation, a copy of live; a change made while a candidate is held costs
    two (the held candidate switches in its own form, then the next run builds the key's).
    Each stays in Qdrant until it is disposed of (`generations.sh dispose`), so check the
    data claim has room for one more full copy before changing the key. With the key unset
    a publish run reads the collection configuration up to three more times than before the
    key existed (once on a recheck, twice on a fresh publish, three times on a publish that
    clones): reads only, plus one or two `dense_quantization` log lines.
  - What a run does. The key is read only when a data generation is created: a first
    build, and the clone that starts every distinct staging generation. A live generation
    is never re-quantized in place. Every publish run logs
    `action: dense_quantization` with the live generation's form as the server reports
    it (`scalar_int8`, `turboquant_bits4` or `unknown`) and the selected one, and again
    after a cutover with the form of the generation it published. When the corpus is
    unchanged but the live form is known and differs from the key, the run builds a
    distinct generation in the selected form: a clone of live that carries every
    unchanged document, then the ordinary verification and cutover. That costs no model
    calls only when carry applies (a sealed live whose clone matches its seal, the same
    contract, no `--reingest` attempt; see
    [ingest](ingest.md#9-orchestration-run_ingestpy-inventorypy)); when it does not, the
    build the key starts re-embeds every document, so check the `carry` line of a
    test-namespace run first. An `unknown` live form never starts a build. A build
    already recorded when the key changes finishes in the form it was created with; the
    next run then builds the selected form. Going back is the same: set the key back and
    run once more. A hand re-point of the alias to a retained generation of the other
    form does not change the key: set `DENSE_QUANTIZATION` to that generation's form
    before the next ingest run of the same release, or that run builds and publishes the
    key's form again (`generations.sh list` shows each generation's form). With
    `INGEST_REINGEST` still set after its re-embed published, a key change builds by clone
    and carry and embeds nothing; a held candidate of the other form switches in its own
    form and the next run builds the key's ([what a publish run builds](ingest.md#what-a-publish-run-builds)). Control collections (`__completions`) stay INT8 whatever the key.
    `generations.sh list` prints each generation's form (`DENSE_QUANTIZATION` line,
    `dense_quantization` in JSON).
  - Server support: TurboQuant quantization arrived in Qdrant 1.18.0; the pinned
    1.19.2 server's API schema lists it with `bits4` as a collection's quantization, and
    the pinned client has the matching models. An older server would refuse the create
    request, which is the first write of a staging build, before any point is copied or
    embedded. TurboQuant at 8 bits and the `turbo8`/`turbo16` datatypes need Qdrant 1.20
    on both server and client (absent from the pinned 1.19.2 schema and client 1.19.0
    models), so an 8-bit value arrives with a later Qdrant pin.
- <a id="dense-reuse"></a>Dense reuse (site tunable `INGEST_DENSE_REUSE`, ingest Job,
  class operational). `fresh` (the default) is today's behaviour: a `--reingest` build
  across an extraction-rules change embeds every chunk and reads nothing more. `report`
  embeds and stores every chunk exactly as `fresh` does and, in a `--reingest` attempt,
  also measures what taking live's stored dense vectors would save: it checks that live is
  eligible, samples live to check that the embedding endpoint still reproduces its stored
  vectors, looks each written chunk up in live by point id and input digest, and logs the
  hit rate and figures (`action: dense_reuse`, `dense_reuse_doc` and `dense_reuse_done`;
  [ingest](ingest.md#dense-reuse) holds the rules and fields). It costs one scan of live and
  up to 200 inputs embedded per attempt, and one read of live per document;
  a failed read is logged and changes nothing else. `reuse` takes live's stored dense vector
  for each chunk whose point id and input digest match, embeds only the rest and recomputes
  every sparse vector, under three conditions checked at each attempt's start (live's
  declared embedder and settings equal this build's, and the endpoint reproduces a sample of
  200 stored inputs); when one fails the whole run embeds, with one logged reason. The
  publication receipt of a generation built with it carries a `dense_reuse` object with the
  counts ([ADR-0023](adr/0023-dense-reuse-across-rules-change.md), proposed). Use it in a
  test namespace or the lab first. The key is not part of the manifest, the rules version or
  the generation's name, so setting or unsetting it never starts a build. Set back to `fresh`,
  it reaches a build not yet sealed, whose next attempt embeds every document; a build already
  sealed and held keeps the vectors it was built with and switches as built when the hold key
  is removed, whatever the key says. To drop such a build,
  [remove it](install_and_ops.md#remove-an-unpublished-build), then run the `--reingest` build
  again with `fresh`, which embeds every document.
- <a id="page-workers"></a>Page workers (site tunables `INGEST_SEAL_READERS` and
  `INGEST_COPY_STREAMS`, ingest Job, class operational, integers 1–16, default 1). At 1
  a publish run reads each content seal and copies the staging data in the ingest process,
  as before. Above 1 that many worker processes read the seal's pages and copy the staging
  data's pages; the seal, its checks, the receipts and the copy's exact id-set check are
  unchanged ([ingest](ingest.md#page-workers)). A `--reingest` across an extraction-rules
  change copies no point of the serving generation ([ingest](ingest.md#rebuild-copy)), so
  on that run `INGEST_COPY_STREAMS` starts no copy worker. The Qdrant server sees up to that many
  reads or writes at once, and each worker holds up to a page of points: size the ingest
  pod's CPU and memory for it and try a value in a test namespace first. Setting or
  unsetting them never starts a build.
- <a id="seal-schema"></a>Seal schema (site tunable `INGEST_SEAL_SCHEMA`, ingest Job, class
  operational, 1 or 2, default 1). The schema a publish run writes a NEW content seal in.
  At 1 a seal hashes every stored vector as JSON text, as before. At 2 it hashes the same
  content with each vector as its 32-bit values, which costs the ingest process less CPU
  in the seal passes; nothing is rounded, and a vector whose values are not exactly what
  Qdrant serves for stored 32-bit values is hashed as text and counted in the stage line's
  `text_vectors`. Every check of a stored seal computes in that seal's own schema, so
  generations sealed at either value keep verifying, carrying and being carried from at
  either value; setting or unsetting the key never starts a build. The first publish after
  a change still reads the serving generation in its own schema, so the saving on both
  seal passes starts with the second publish. Going back: a release from before this key
  refuses a generation sealed at 2 (the agent answers 503
  `the retrieval generation is not available`, every ingest run stops with
  `invalid or unsupported build control record`). Before going back to one, set the key
  to 1 and publish once with a run that builds a generation (a changed document or
  `--reingest`) ([ingest](ingest.md#seal-schema-going-back)).
- <a id="copy-passthrough"></a>Copy passthrough (site tunable `INGEST_COPY_PASSTHROUGH`,
  ingest Job, class operational, `true`/`false`, default `false`). On, the copy of the serving
  generation at the start of a publish run (its data, its control records and the finishing step
  of an interrupted copy) moves each page of points as the bytes Qdrant sent, through the same
  client and credentials, instead of building a client object per point; what it was not proven
  on is copied the decoded way, with one `action: copy_passthrough` line naming the reason.
  The copy, its id-set check and the carry seal are unchanged ([ingest](ingest.md#copy-passthrough)).
  A `--reingest` across an extraction-rules change copies no point of the serving generation
  ([ingest](ingest.md#rebuild-copy)): on that run the key applies to the control records only.
  Try it in a test namespace first; to go back, remove the line and re-run `airgap:deploy`;
  setting or unsetting it never starts a build.
- <a id="direct-writes"></a>Direct writes (site tunable `INGEST_DIRECT_WRITES`, ingest Job, class
  operational, `true`/`false`, default `false`). On, every point write of an ingest run (new
  documents, the decoded staging copy, completion markers, receipt, manifest, catalog) sends the
  request the Qdrant client's upsert sends, through the same client and credentials, without the
  client's walk over every vector value looking for documents to embed locally; a client it
  cannot do this through writes as before, with one `action: direct_writes` line. Stored
  points are the same ([ingest](ingest.md#direct-writes)). Its intended effect is less client CPU
  in the Job, which has not been measured on a run yet: time a publish with the key off and with
  it on, in a test namespace first, before keeping it on; to go back, remove the line and re-run `airgap:deploy`; setting or unsetting it never starts a
  build.
- <a id="uncompressed-reads"></a>Uncompressed reads (site tunable `INGEST_UNCOMPRESSED_READS`,
  ingest Job, class operational, `true`/`false`, default `false`). On, the ingest Job's
  Qdrant clients (its own and its copy and seal workers') ask Qdrant for uncompressed answers,
  as the agent's client always does, so neither the Job nor Qdrant compresses them; the intended
  effect, less CPU on both sides, has not been measured on a run yet.
  **Network cost:** reads with vectors move about 2.3 times the bytes (about 55 kB per point
  against 24 kB for 4096-dimension vectors, lab measurement), mostly in the staging copy and the
  seal passes. Time a publish with the key off and with it on before keeping it on: on a slow or
  metered path between the ingest Job and Qdrant the extra bytes can make a publish slower, so
  leave it off there ([ingest](ingest.md#uncompressed-reads)). Content read is the same; setting or unsetting it
  never starts a build.
- <a id="server-side-copy"></a>Server-side copy (site tunable `INGEST_COPY_SERVER_SIDE`,
  ingest Job, class operational, `true`/`false`, default `false`). On, the copy of the serving
  generation's data at the start of a publish run is made by the Qdrant peers: each peer
  recovers each shard of the new generation from its own stream of the serving shard, so no
  point passes through the ingest Job. The writer key travels in the body of each of those
  requests, to the same peer that already receives it as a header; it is never logged. The run
  proves the copy on every peer (every replica Active, every local shard count and the id set
  equal to the serving generation's) before it uses it; the control records, the carry seal
  and the gates are unchanged. It runs only on the layout it was proven on (two or more
  endpoints in `QDRANT_PEER_URLS`, plain HTTP, every peer holding every shard, the new
  generation configured as the serving one); otherwise the copy goes through the points API
  as before, with one `action: server_copy` line naming the reason and
  `server_copy_fallbacks: 1` in the copy stage line. Each peer must be able to fetch its own
  URL as `QDRANT_PEER_URLS` writes it: try the key in a test namespace first.
  **A run that was stopped** during the copy needs nothing by hand: the publish state file
  carries a mark, and the next run, with the key on or removed, repeats the copy and proves
  it before anything else. **A copy that cannot be completed** (a peer down, a peer that
  cannot fetch its own URL) is tried three times; then the run stops with
  `the server-side staging copy could not be completed; nothing was deleted: run the ingest again`
  and deletes nothing. Until the copy is completed or given up, every later publish of that
  alias ends the same way, with the key on or removed: the mark is still on record, the
  unfinished generation exists with empty shards, and the serving generation is untouched.
  Once the cause is gone, run the ingest again. To give the build up instead, first wait
  until every peer's log shows its last `snapshots/recover` request answered (a call outlives
  the run that sent it), then delete the unfinished generation, its `__completions` control
  collection when it exists, and the publish state file on `ingest-work` together, and run
  again. That run follows the key: with it still on, it takes the server-side copy again. So
  for a cause that does not go away (the one the run cannot read in advance: peers that
  cannot fetch their own URL as `QDRANT_PEER_URLS` writes it) remove
  `INGEST_COPY_SERVER_SIDE` and re-run `airgap:deploy` FIRST, then follow the procedure;
  only then does that run's copy go through the points API. Do not go back to a release from before
  this key while a stopped copy is on record: that release does not know the mark
  ([ingest](ingest.md#server-side-copy)). A `--reingest` across an extraction-rules change
  copies no point of the serving generation ([ingest](ingest.md#rebuild-copy)): with the key
  on, that run sends no recover call and leaves no mark. To go back on the key, remove the line and re-run
  `airgap:deploy`; setting or unsetting it never starts a build.
- <a id="carry-batch"></a>Carry batch (site tunable `INGEST_CARRY_BATCH`, ingest Job,
  class operational, integers 1–256, default 1). An incremental publish gives every
  document it carries from live its own marker in the new generation's control
  collection; at 1 that costs four Qdrant calls per carried document, two of them waited
  writes, so the step grows with the corpus, not with what changed. Above 1 the run
  writes the markers of up to that many carried documents in one waited upsert, then
  reads and sweeps that chunk in one read and one waited delete: about three calls per
  chunk. A chunk is also cut when its estimated request size reaches
  `ingest_copy_request_bytes` (24 MiB by default; about 240 markers at 4096 dimensions).
  The markers, the published generation and its seal are the same at every value. Cost:
  larger request bodies (each marker carries a dense-size dummy vector) and, after a crash
  inside a chunk, up to one inert ancestor marker per document of that chunk until the
  next carry removes it ([ingest](ingest.md#carry-batch)). To go back, remove the line and
  re-run `airgap:deploy`; setting or unsetting it never starts a build.
- <a id="swap-index-wait"></a>Index wait before the switch (site tunable
  `INGEST_SWAP_INDEX_WAIT_S`, ingest Job, class operational, seconds 0–172800, default 0, below `ingest.job_deadline_s`).
  The publish path otherwise does not wait for Qdrant to finish building the new
  generation's indexes. Above 0 a run waits, just before the alias switch, until the new
  data collection reports green on every peer it reads, at most that long, then switches
  either way and logs `action: swap_index_wait` with `ready` true or false
  ([ingest](ingest.md#swap-index-wait)).
- <a id="deferred-optimizers"></a>Optimizers off while a run writes a new generation (site
  tunable `INGEST_DEFER_OPTIMIZERS`, ingest Job, class operational, `true`/`false`,
  default `true`; a rollout key, reviewed from 2027-02-01). A publish run turns the Qdrant
  optimizers of the new generation's data collection off before it writes its first point
  into it (the copy of the serving generation, a full build, new documents), turns them
  back on when its writes are over and waits in its `index_build` stage, at most two hours,
  until every peer it reads reports the collection green; only then does it certify, seal,
  hold or switch. The serving generation and the control collections are never changed.
  What it is for, measured in a lab: [the peer's memory during a publish](#publish-memory).
  A run stopped in between needs nothing by hand: run the ingest again with the publish
  state file in place, and the rerun restores the optimizers whatever the key says by then.
  A run that reports `the new generation's indexes were not built in time` changed nothing
  that serves: run it again, it waits again and embeds nothing again. Do not go back to an
  earlier release over a stopped build of this one: that release refuses its publish state
  file (`unrecognized publish state`); finish the build first. To take the key back, set
  `INGEST_DEFER_OPTIMIZERS=false` and re-run `airgap:deploy`: every Qdrant request of a
  publish is then the same as before this key existed. Setting or unsetting it never starts a
  build ([ingest](ingest.md#deferred-optimizers)).
- <a id="interrupted-copy"></a>A rerun after an interrupted copy (site tunable
  `INGEST_FINISH_INTERRUPTED_COPY`, ingest Job, class operational, `true`/`false`, default
  `true`). A publish run that died while it copied the serving generation into the new one
  (the Job, or a copy stream) needs nothing by hand: run the ingest again, with the publish
  state file left in place. The rerun finishes the copy, logs `action: interrupted_copy` with
  `result: finished`, carries every unchanged document and embeds only new or changed ones.
  When it cannot show the leftover is that unfinished copy (a forced build, a build write in
  it, a point the serving generation does not hold) it logs `result: kept` with a `reason`
  and re-embeds every document, as before. An error while it proves or finishes the copy
  (Qdrant, a timeout, a lost copy stream) stops the run with `result: failed` and the fixed
  message `the interrupted staging copy could not be finished; nothing was deleted: run the ingest again`; nothing is deleted, and running the ingest again finishes the copy. Hands are still needed after a hand
  re-point of the serving alias between the crash and the rerun (the run refuses with
  `live target no longer matches the recorded build predecessor`): delete the unfinished
  generation, its `__completions` control collection and the publish state file on
  `ingest-work` together, then run again ([ingest](ingest.md#interrupted-copy)). `false`
  restores the earlier behaviour; setting or unsetting it never starts a build.
- The agent runs 3 replicas (production patch changes only replica
  count, env, and pull secrets — FastAPI needs no GPU). The ingest Job is
  one-shot with a 24h deadline: caller corpus PVC read-only plus an
  auto-created `ingest-work` RWO scratch PVC (sized by `INGEST_WORK_SIZE`,
  default 100Gi, never deleted). Parse workers also put their private
  per-document PDF copies under `/work/parse-tmp` (`INGEST_PARSE_TMP_DIR`; what a killed
  ingest leaves there, the next one removes):
  size `INGEST_WORK_SIZE` for the existing scratch plus about
  `ingest.workers` x the largest PDF at peak (`ingest_max_pdf_bytes` defaults
  to 0, unbounded). A full volume fails only the affected document with
  `ParseScratchError`. <a id="ingest-job-replacement"></a>Jobs are immutable, so a
  finished earlier `job/ingest` (`Complete` or `Failed`) is deleted first, by a delete
  conditional on the uid of the Job that was judged finished. A Job that has not
  finished, or cannot be read, refuses the run before any change, naming its start, its
  last log line and the one way to replace it:
  `sh scripts/airgap/ingest.sh --replace-running --confirm <uid>`. The other launchers
  never delete a running Job: `generations.sh` refuses (below), `site_eval.sh` and
  `rank_sweep.sh` create Jobs under new names. Completion waits up to
  `INGEST_TIMEOUT` while a background tailer streams pod logs; unset, it is the Job's own
  deadline (`INGEST_JOB_DEADLINE_S` in `common.sh`, the one value the launchers read), and
  a lower value is obeyed with one line that says the Job may run on. When the wait ends first, the launcher
  prints logs and events, says that it stopped waiting and that the Job may still run
  until its own deadline, and exits 124 (a failed Job: 1); `pipeline.sh` ends with the
  same code. The task runner reports every failure as 201; `run-task.sh --exit-code` passes
  the script's own code on. A Job that has failed for good (its retry spent or its
  deadline passed: the `Failed` condition) ends the wait at once with exit 1,
  so `airgap:ingest && airgap:deploy` skips the deploy.
  <a id="ingest-quota-refusal"></a>While it waits, `airgap:ingest` also
  reads the new Job's `FailedCreate` events, selected by the Job's
  UID because the Job name is reused and older events outlive a deleted Job.
  When the namespace ResourceQuota refused the pod (`exceeded quota`, or
  `failed quota` for a resource the Job does not set) and the Job has never
  had a pod (none listed for its UID and none counted in its status), it stops the wait and exits 1 with a fixed
  message naming the refused resources (CPU or memory, requests or limits)
  and the `INGEST_*` keys to lower, or a quota resource those keys do not
  set. The event text, with its quota name and figures, is never echoed;
  `oc get events --field-selector involvedObject.kind=Job,involvedObject.name=ingest`
  shows it to the operator (the events outlive the Job). It then deletes the
  refused Job (foreground cascade, by a delete conditional on that UID, so
  another Job of the same name is never removed), because a Job
  left behind could start by itself when quota frees and ingest and publish
  with nobody watching; a pod created after the check goes with it, and the
  run still exits 1. Each delete request is bounded (`--request-timeout`)
  and Ctrl-C or TERM still ends the run; if the delete fails or is
  interrupted, a fixed line names the `delete job ingest` command to run. When the UID or the events cannot be
  read, the check stays off and the wait alone decides, as before. A quota
  refusal of a retry pod, after a first pod failed, is not caught: that run
  waits for the Job's own failure or `INGEST_TIMEOUT`.
- <a id="generations-job"></a>**Retained generations at the site:**
  `sh scripts/airgap/generations.sh list [--keep N] [--format text|json]`
  prints every publication generation with each peer's snapshots and sizes;
  `sh scripts/airgap/generations.sh dispose-snapshots --build-id <uuid>...
  [--keep N] [--allow-below-keep] [--execute] [--recovery-ref <ticket>]`
  deletes the data-collection snapshots of named retained builds (a
  dry-run plan unless `--execute`; control-collection snapshots are
  listed as retained and never deleted; rules in
  [retained generations](ingest.md#retained-generations));
  `sh scripts/airgap/generations.sh dispose-unpublished --collection <name>
  [--execute --plan-digest <digest> [--recovery-ref <ticket>]]` removes one build that was never
  published, with its publish state (proposed 2026-12-24;
  [rules](ingest.md#unpublished-build), [steps](install_and_ops.md#remove-an-unpublished-build));
  `sh scripts/airgap/generations.sh dispose --build-id <uuid> [--keep N]
  [--allow-below-keep] [--execute --plan-digest <digest> --recovery-ref <ticket>]`
  disposes of one superseded build's data ([data disposal](ingest.md#data-disposal);
  without `--execute` the module's dry run, which prints the plan and its
  `PLAN DIGEST`; with `--execute` a short serving outage,
  [below](#data-disposal-launcher)).
  It runs the ingest Job's template as Job `generations` (chart value
  `ingest.generations.args`, rendered by `map_values.py --generations-arg`):
  the same packed image by digest, Qdrant writer key by Secret reference,
  `QDRANT_PEER_URLS` and collection policy, pod hardening, and the
  `ingest-work` volume with `--progress /work/inventory.jsonl` fixed; no
  corpus volume and `backoffLimit: 0`. The read-only `list` runs with the
  writer key too: every command is one Job shape, the ingest Job's, and
  there is no read-only variant of it. Each value is checked whole against
  a fixed character set before anything renders and reaches the Job as one
  argument; a value with a newline or any other character outside its set
  refuses the run. Before applying, it refuses while
  `job/ingest` has not finished (no `Complete` or `Failed` condition) or an
  ingest pod is still running or terminating, while an earlier
  `job/generations` has not finished, when `ingest-work` does not exist (it
  never creates it), and on any read failure; a finished earlier
  `job/generations` is deleted with bounded requests first, by a delete
  conditional on the uid of the Job that read judged finished (a Job
  another run created since keeps running and this run refuses). The Job is
  created with a create-only call (`kubectl create`), which is refused while
  any `job/generations` exists: a launcher never adopts, replaces or deletes
  another run's Job, and deletes only the Job whose uid its own create
  returned. It waits with the
  ingest launcher's watcher (`scripts/airgap/one_shot_job.sh`: the quota
  fail-fast and the bounded, interruptible removal of a refused Job above,
  with `sh scripts/airgap/generations.sh` as the rerun command in the
  messages), ends the wait as soon as the
  Job fails (a refusal is a normal outcome), and prints the Job's log, which
  is the listing or plan, once at the end. With `--execute` it passes the
  bastion login name as `--operator` for the audit record; a login name
  with a control character refuses the run, any other unusable name is left
  out with a warning and the record names the pod's uid. Only `dispose` needs a
  reader stop: snapshots and a build that was never published are never served.
  `AIRGAP_DRYRUN=1` only renders and prints the cluster calls; without it,
  the module's own dry run still runs as a Job. The Job requests the ingest
  Job's `INGEST_*` resources. There is no task entry for it; run the
  script. The chart template and `map_values.py` accept only these four
  commands as the first argument.
  - <a id="data-disposal-launcher"></a>**Data disposal (`dispose --execute`)
    is the reader-stop path.** `dispose` takes exactly one `--build-id`;
    `--execute` needs `--plan-digest` (the dry run's `PLAN DIGEST`) and
    `--recovery-ref`, each once, also when it resumes an interrupted
    disposal; `--readers-stopped` and `--progress` are never the
    operator's. It refuses while the scheduled site evaluation's CronJob
    exists or one of its pods has not ended
    ([scheduled site evaluation](#site-eval-disposal)). Before anything changes it needs this release's packed
    MANIFEST (without one it refuses: nothing would be proven), verifies the
    ingest and agent images in the registry, and refuses unless the agent
    container of `deployment/rag-agent` is exactly
    `<registry>/rosetta-agent@<the verified digest>`, the Deployment is
    not paused and, when it has replicas, every current replica runs that
    digest (`check_pod_images.py`). That digest is the agent of the same
    signed release as the Job's image, whose module refuses `--execute`
    unless its readers refuse a tombstoned build, so the agent that comes
    back refuses a `retiring` build if the disposal stops half-way. The
    launcher must therefore come from the release the agent runs: an agent of
    any other release, older or newer, refuses (run the disposal with the
    deployed release's launcher; never downgrade the agent for it). Then,
    in one patch conditional on the version that read returned, it records the replica
    count and the proven image as the annotations
    `mainframe-rag/disposal-prior-replicas` and
    `mainframe-rag/disposal-agent-image` on `deployment/rag-agent` and
    scales it to 0, waits up to 600 s (longer where the pods' [own time to end](#agent-shutdown)
    needs it) until no `app=rag-agent` pod is left
    (terminating ones included, evicted ones not: no container of them runs), renders the Job again with
    `--readers-stopped <UTC time of that observation>`, checks the agent is
    still held at 0 on the proven image, and creates the Job suspended
    (`spec.suspend: true`, so it has no pod). It then checks the Deployment
    once more: an agent scaled or changed since the recheck ends the run, and
    the Job it created is deleted before it ever started. Only after that
    final check does it start the Job, with a merge patch `spec.suspend: false`
    that carries the Job's uid (the server refuses it for any other Job of
    that name). When the start patch is refused or not confirmed, the Job
    may run: nothing is deleted, the agent stays held with its record and
    the script exits 1 naming the check to make; a Job left suspended makes
    the next run refuse and name it until it is deleted. A suspended Job of
    this run whose delete fails never started, so the restore still runs,
    with a warning. Afterwards it
    always deletes the Job this run created if it has not finished (by a
    delete conditional on its uid; bounded; the next run resumes from the
    tombstone) and then puts the recorded count back and removes the record
    in one patch, waits for the rollout and checks the running digest. Every
    stop and restore patch carries the `resourceVersion` of the read it was
    decided on, so a hand scale or a template edit made after that read is
    never overwritten: a refused patch reads again and repeats every check
    (the proof before the stop; the record, held at 0 and the recorded image
    before the restore), at most 3 attempts in all, because a status write
    also changes the version. A restore that finds a live count beside the
    record leaves it (the record is stale); one that finds another image
    keeps the hold and the record. While a `job/generations` this run did
    not create (or could not confirm as its own) has not finished, the exit
    leaves the agent held with its record and exits 1, as a rerun does. The
    [change lock](#change-lock) is held from before the first change until after the restore, so a
    second launcher, a deploy or an ingest started beside a running one stops and changes nothing. This
    runs on success, on a refusal, on the 3600 s wait timing out, on any
    failure after the trap is armed and on INT, TERM, HUP or PIPE (a stdout
    reader that went away) of the script; a second Ctrl-C does not cut the
    restore short. When that delete is accepted (the Job is gone or marked
    for deletion) but its pod is not seen to stop within the bound, the agent
    is restored with a warning: it is the proven reader-aware image. When the
    delete request itself fails (the Job is still present and unmarked, or
    unreadable), the agent stays at 0 with its record and the script exits 1
    with the delete command, as a rerun does while that Job is unfinished. A failed restore exits
    non-zero with the exact patch to run and keeps the record. A killed
    script (`kill -9`, a lost bastion) leaves the agent at 0, and the record and the change lock
    in the cluster: a rerun of the same command first stops with `E_CHANGE_RUNNING` until that lock is
    removed as its message says, then refuses while that
    `job/generations` is unfinished and leaves the agent down (the Job may
    still delete), and after it has ended finishes the disposal and restores
    the recorded count; a recorded count is never overwritten by the 0 it
    finds. A rerun that refuses for another reason (an ingest running, a
    registry read failing) restores the agent when its template is still
    the recorded image; a changed template is not restored by the script
    (rerun the disposal with the launcher of the release now deployed, which
    proves it again). The record is honoured only while the agent is held at
    0: next to a live replica count it is stale and never applied (a run
    that refuses leaves the live count; the next stop records the live count
    over it). The dry run warns when the agent is held by an interrupted
    disposal. **Expected outage:** the agent serves nothing from the scale
    to 0 until the restored replicas are ready again, so schedule
    `dispose --execute` as a short serving outage. In the Kind
    release-verification lane (three agent replicas, a kept build of a few
    points) a run was about 18 s from the scale to 0 to every replica ready,
    mostly the restored agent's readiness; the Job itself took a few
    seconds, and a run the Job refused held the agent down as long. That is a lane observation, not a site figure: at the site the
    outage also covers draining the agent pods, the Job pod start, the seal
    check of each kept build (one full scan with vectors, which grows with
    its points), the deletes and the rollout at the site's replica count.
    Known limits: something else that scales the agent during the
    Job (a deploy, a GitOps controller with self-heal) is not prevented,
    only detected before the Job starts. A scale after the final check, which
    the start patch follows at once, is the same case: a scale during the
    Job (no Kubernetes write binds the Job to the Deployment's version). Two overlapping launchers are not
    excluded, even after the first run's Job has ended: a run still in its exit
    restore, deciding on a read taken after the second run's stop, can put the
    agent back between the second run's final held-at-0 check and its start
    patch, so the second run's Job runs beside readers. Run one disposal at a
    time: start the next only after the previous run has exited. Only the launcher's own restore is
    bound to the proven image: `deploy.sh` does not check the record or an
    unfinished `job/generations`, so a deploy of another release during the
    Job brings back whatever agent it deploys, at its own replica count. An older agent (before the
    reader-aware release) keeps serving a build that is being retired and
    reports a retired one as 503, which is why the launcher refuses it.
- First-party pods (agent, the ingest Job, OpenObserve, otelcol)
  declare their own hardening so it does not depend on `restricted-v2`
  alone: pod `runAsNonRoot: true` and
  `seccompProfile: RuntimeDefault`; every container
  `allowPrivilegeEscalation: false` and `capabilities.drop: [ALL]`. The chart
  never sets `runAsUser`, `runAsGroup` or `fsGroup`; OpenShift assigns them.
  The agent and ingest images declare numeric `USER 1000`.
  Agent and ingest containers additionally set `readOnlyRootFilesystem: true`.
  Each mounts a disk-backed `emptyDir` at `/tmp`; ingest reuses its existing
  `/work` PVC for inventory, writer locks, publication state and the default
  contextual cache. Image `PYTHONDONTWRITEBYTECODE=1` prevents import cache
  writes. Baked `/opt/bm25` and `HF_HOME=/opt/bm25/hf` remain read-only: the
  pinned `Qdrant/bm25` implementation reads its existing snapshot and uses
  text stopwords/stemming, without an ONNX model/session. No writable source,
  weight or home overlay is provided. The snapshot-maintenance Job inherits
  ingest's security settings and has its own `/tmp` emptyDir, without corpus
  or work PVC attachments. Render tests check these declarations;
  current-candidate image/pipeline/lifecycle execution must establish write-path
  coverage.
- OpenObserve is the bundled trace backend (see [Trace and metrics backend](#trace-backend)):
  1 replica, project-assigned UID and volume group from `restricted-v2`, 10Gi RWO volume, OTLP/HTTP
  on 5080 only, UI on port-forward only. Tracing off disables it.
- Validate is read-only pre-flight: required keys, non-blank
  `EMBED_MODEL_REVISION` (the vllm attestation ingest/serving refuse when
  blank), `DENSE_DIM` positive
  integer, `http(s)` vLLM URL, `http(s)` scheme on any set optional model
  URL (`EMBED/LLM/RERANK/CONTEXT_LLM_BASE_URL`), `RERANK_ENDPOINT_ORDER`
  limited to `score_first`/`rerank_first`, `GATEWAY_API_KEY_SECRET`
  charset gate, plaintext `*_API_KEY` refusal in the env file (pack, load,
  deploy, ingest, and validate — not smoke), `IMAGE_SHA` not empty/`HEAD`, tool presence
  (even for dry-run), manifest cross-check (missing manifest is a notice,
  not a failure), storage-class existence, gateway key Secret existence,
  and OpenShift-detected SCC advice. It then runs `airgap:deploy`'s read-only
  preflight through deploy's own `preflight.sh` functions, so it refuses
  what deploy would refuse before its first change, with the same message:
  exactly one vendored chart (and its packed `chart_sha256`), Helm input
  syntax, the release values (`map_values.py`: full 40-hex `IMAGE_SHA`,
  `OPENWEBUI_IDP_CA_FILE` PEM, every selection rule), `helm lint` and the
  render checks, every referenced Secret key (gateway legs, `PULL_SECRET`,
  `OPENWEBUI_SECRET`, feedback, Splunk, z/OS), the retired console cookie Secret, the
  `openobserve-credentials` keys and root-password rule, the namespace service
  CA when Open WebUI is on, object ownership (rendered and
  disabled inventories), Route exposure, the stored Qdrant layout and the
  Qdrant volume sizes. A missing namespace is refused wherever validate reads a
  Secret there, since deploy reads those Secrets before it creates anything. The preflight writes only to a
  temporary directory removed on exit, never `dist/`. Dry-run runs the static
  part and renders a selected Route with `ROUTE_DESTINATION_CA_FILE` or the
  dry-run stand-in `charts/rosetta/ci/openwebui-route-ca.pem`.
  Deploy-only checks, which validate does not run: the registry image read-back
  (`airgap:load` runs after validate), the gap release stage guard (writing
  stages only), and deploy's `IMAGE_SHA`/MANIFEST check (validate runs its own,
  stricter comparison, in dry-run too). It probes no inference
  endpoint — a bad vLLM URL passes validation and fails later.
  The validator's OpenShift advice is to keep `restricted-v2` admission and
  never grant `anyuid`: the owning production values remove fixed IDs and
  actual `restricted-v2` admission is required.
- Smoke needs only a namespace: it execs into the agent pod (no Route or
  port-forward required), fails closed on degraded `/healthz` and on `embed: false`, treats empty
  search results as SKIP (infrastructure ready, corpus not ingested) rather
  than failure, and never touches `/v1/answer` (needs a reasoning model).
  With tracing on (the default) it also fails closed unless a `v1.search`
  span lands in OpenObserve (`TRACE_QUERY_URL`, default the in-cluster service; credentials from the
  `openobserve-credentials` Secret or `TRACE_QUERY_USER`/`TRACE_QUERY_PASSWORD`) within `TRACE_TIMEOUT` (default 60s); the `off`
  sentinel skips that assertion. With an external `OTEL_EXPORTER_OTLP_ENDPOINT` there is no bundled
  OpenObserve: `TRACE_QUERY_URL` (and user/password) must be given explicitly, otherwise smoke
  refuses with a fixed message.

<a id="collection-policy"></a>
### Capacity arithmetic

Provisioned claims by default (`charts/qdrant-openshift.values.yaml`, chart
values; the three Qdrant peers each get their own claims):

| Claim | Per unit | Units | Total |
|---|---|---|---|
| Qdrant data (RWO block) | 500Gi | 3 peers | 1500Gi |
| Qdrant snapshots (RWO block, node-local) | 500Gi | 3 peers | 1500Gi |
| Ingest scratch `ingest-work` (`INGEST_WORK_SIZE`) | 100Gi | 1 | 100Gi |
| OpenObserve data (when tracing is on) | 10Gi | 1 | 10Gi |
| Open WebUI data `rag-openwebui-data` (`OPENWEBUI_STORAGE_SIZE`, Open WebUI is on by default) | 10Gi | 1 | 10Gi |
| **Provisioned PVC capacity** | | | **3120Gi = 3.05TiB** |

The optional feedback claim (`FEEDBACK_STORAGE_SIZE`, default 10Gi, unmeasured,
only with `FEEDBACK_ENABLED`) is not in this total.

Qdrant alone is `3 * (500Gi + 500Gi) = 3000Gi = 2.93TiB`, not 500Gi. The
read-only corpus PVC is caller-owned and not counted. This is provisioned
capacity, not usable logical capacity:

- With 6 shards, replication factor 3 on 3 peers, every peer stores one copy of
  every shard. The logical corpus (corpus plus `__completions` collection) is
  therefore bounded by **one** peer's data claim (500Gi), not by 1500Gi.
  Let `S` be one generation's on-disk size on a single peer.
- Alias publication keeps the retired generation until the operator removes it,
  so a refresh peaks at `S_old + S_new` plus WAL and optimizer scratch on the
  same claim: the data claim must hold at least `2 * S` with headroom, i.e. `S`
  stays well below 250Gi at the default size.
- Each node-local snapshot of a generation is about `S` on that peer's snapshot
  claim: the retained snapshots (pre-change, pre-upgrade, safety) satisfy
  `retained * S` below 500Gi. Off-cluster copies do not free the claim until the
  snapshot is deleted. `python -m rosetta.ingest.generations list` shows
  every peer's snapshots with exact sizes; snapshots of retained generations
  are deleted only by its guarded snapshot-only disposal
  ([retained generations](ingest.md#retained-generations)), which frees the
  snapshot claim and never the data claim.
- Sizing math, not measurement: measured per-point footprint, headroom, RPO/RTO
  and replica policy are site decisions. Do not provision at exactly the
  estimate (`.agents/skills/qdrant-sizing`).
- Claim expansion needs a StorageClass with `allowVolumeExpansion: true`. The
  StatefulSet's `volumeClaimTemplates` are immutable, so a larger value in the
  chart does not resize existing claims; the procedure is in the
  [upgrade and recovery runbook](install_and_ops.md#upgrade-and-recovery-runbook).

### Collection distribution and placement

**Production default (checked in, non-secret):** 6 logical shards,
replication factor 3, write consistency 2, across the three Qdrant peers,
applied to both the corpus collection and its paired completion/control
collection. `scripts/airgap/collection-policy.env` carries the tuple;
`scripts/airgap/common.sh` loads it with explicit caller > operator file >
preset precedence, and `airgap.env.example` documents concrete values. This
is the **production default**, distinct from the verifier's stricter
`--production` claim. The loader validates the complete *effective* tuple
after merging: all three keys present, positive integers, W <= RF. It does
not force every caller to exactly 6/3/2 — a partial override inherits the
remaining preset values, and local, CI and one-node lanes select 1/1/1
explicitly (the explicit operator environment in `.github/workflows/e2e.yml`) as
a deliberate non-HA profile, never inferred from the available node count.
Generic `QDRANT_*` Settings stay optional for local compatibility, but
unset values cannot qualify the production path.

**Failure contract:** one unavailable peer at a time (planned or
unplanned). RF=3/W=2 keeps acknowledged writes available with one peer
gone; two surviving copies are *degraded*, not healthy, and a new
generation must not cut over until every shard has three ACTIVE copies
again. Do not change RF/W automatically during failure. RF=3 is not
tolerance of simultaneous failures, shared-storage loss, or loss of the
platform model/gateway tier. Capacity follows: RF=3 stores three physical
copies of the logical generation plus snapshots and staging, so a peer is
never sized as one third of the corpus.

The deploy launcher refuses a missing or unreadable
`charts/qdrant-openshift.values.yaml` before running Helm or cluster commands.

**Placement is a hard requirement:** `charts/qdrant-openshift.values.yaml` sets
required pod anti-affinity across `kubernetes.io/hostname`. A capacity
squeeze leaves a peer Pending with a diagnostic instead of silently
colocating. The PDB (`maxUnavailable: 1`) limits voluntary disruption only
and is not a copy count; maintenance waits for full shard recovery before
the next eviction/restart. The chart's selector is release-independent
(`app.kubernetes.io/name: qdrant`), so **one Qdrant Helm release per
namespace** is the architecture: generations are collections inside that
one release, never a second release deployed as a "repair generation". A
release rename or blue/green release replacement needs a deliberate
maintenance plan; it does not behave like a rolling StatefulSet update.
Hostname separation is not yet proof of independent hypervisor/rack/storage.

**Verified state:** `scripts/verify_placement.py` is read-only and checks
actual placement for every durable collection of the active generation —
the alias-resolved physical corpus collection plus its paired control
collection — not pod count or configured values. `QDRANT_URL` is the
**entry endpoint** (often a load-balanced Service): it supplies inventory,
the alias binding and configured-policy reads, and is never counted as a
peer identity. Every `--peer-url` is an authoritative **direct peer**
endpoint; each one must report its own peer id, the same cluster
membership and a working consensus thread, and only those endpoints'
local-shard reports count as copies. The entry endpoint's own cluster view
must agree with the peers as well, so a Service routed to a different
cluster cannot certify it. An alternating Service therefore cannot become
an extra replica, and three addresses that all reach one peer cannot
satisfy RF3. The alias -> physical-generation binding is captured
with the inventory and re-read across every reachable endpoint after
observation; a generation that moves mid-inspection is retried and then
refused, never certified stale.

```sh
# Production qualification: owner decision, every expected peer direct.
QDRANT_URL=http://qdrant:6333 QDRANT_SHARD_NUMBER=6 \
QDRANT_REPLICATION_FACTOR=3 QDRANT_WRITE_CONSISTENCY_FACTOR=2 \
python3 scripts/verify_placement.py --production \
    --peer-url http://qdrant-0.qdrant-headless:6333 \
    --peer-url http://qdrant-1.qdrant-headless:6333 \
    --peer-url http://qdrant-2.qdrant-headless:6333

# Explicit single-node profile (1/1/1, labeled non-HA).
QDRANT_URL=http://127.0.0.1:6333 \
python3 scripts/verify_placement.py --expect-single-node
```

Run it from the cluster network, in a pod labelled `app: ingest` (the
[Qdrant policy](#qdrant-networkpolicy) refuses the bastion pod). In the ingest image the script ships at
`/app/scripts/verify_placement.py` while the image entrypoint runs
ingestion, so a read-only diagnostic Job must override the command
explicitly (run that image's `python3 /app/scripts/verify_placement.py
--production --peer-url ...` with the same `QDRANT_*` environment instead
of the ingest entrypoint); do not assume the agent image or a bastion has
the same script/dependency layout. The operator runbook for inspection,
mutation, abort, retry, and recovery ownership is
[install and operations](install_and_ops.md#5-day-2-operations--maintenance).

It examines cluster membership/consensus on every direct peer, the
configured S/RF/W per required collection on every reachable peer, every
logical shard's distinct ACTIVE copies, transfers/recovery states, and
refuses to count a replica merely because another peer reports it.
Observations deduplicate by `(collection, shard_id, peer_id)`; observed
peer ids outside the reported member set, contradictory identities and
shard ids outside the declared shard set are refusals, not ignored data.
Unknown/unreadable metadata is unverifiable, never green. Outcomes:
healthy, degraded (a positively established loss of exactly one known
member), recovering, unverifiable, unservable, and the explicit non-HA
profile. Exit 0 verifies healthy or the declared non-HA profile; exit 1
refuses everything else. `--allow-degraded` (never combined with
`--production`) turns only that single-member-loss state into exit 0 for
operational continuation; missing membership, stopped/unknown consensus,
duplicate/anonymous identities, missing collections and incomplete
observations stay nonzero. The verifier observes placement only — it
performs no read or write request, so `healthy` is not read availability,
write acknowledgement, or RPO/RTO evidence. Exit 2 is a usage or
contradictory/incomplete claim. The final `VERDICT:` line is the
machine-readable outcome. Moving replicas is the later migration slice;
this command never mutates. Publication eligibility is enforced in process
as well as by this command: the cutover gate requires RF ACTIVE copies per
shard on the staging pair through direct peer endpoints (`QDRANT_PEER_URLS`,
[publication contract](ingest.md#publication-contract)) and refuses while
degraded. `QDRANT_PEER_URLS` flows operator -> mapper -> chart
`ingest.peerUrls` -> ingest Job environment.

**Peer endpoints are set with the policy:** any policy other than 1/1/1,
the 6/3/2 preset included, needs `QDRANT_PEER_URLS` (every peer's direct
REST URL, comma-separated; `airgap.env.example` shows the form for the
vendored chart's headless Service) in the same `airgap.env` that selects
it, on a first install as on every later one. With the list empty or
holding only blanks, `airgap:validate` and `airgap:ingest` refuse with one
fixed message before any render or cluster change, and the ingest refuses
on the same condition before it walks the corpus, parses or embeds
anything ([publication contract](ingest.md#publication-contract)); without
that refusal the run would embed the whole corpus and then refuse at the
placement gate. A one-node install selects 1/1/1 and needs no list.

**Disposable local proof:** `scripts/qdrant_cluster.py` starts the pinned
image as three loopback peers and `tests/test_ha_cluster.py`
(`sh scripts/tools/run-task.sh qa:ha`) asserts real 6/3/2 placement, a
false-HA (RF1) corpus+control refusal, degraded reads and healthy rejoin
after stopping one peer, exact corpus **and seeded control-record**
ids/payloads through survivors and again on every peer after rejoin, and
the publication cutover gate over real staging pairs (healthy 6/3/2
passes; RF1 and control-only-mismatched staging refused) and the in-process
ACTIVE-copy gate (refuses while one peer is down, passes again after
rejoin). Each
scenario creates its own corpus+control pair, so it runs alone or in any
order. Rejoin requires ACTIVE placement on three distinct peers, then exact
corpus/control reads within the existing 60-second convergence waits before
re-qualifying; ACTIVE placement alone is not data catch-up. Three
containers on one host prove distributed software behavior, not
independent-worker or site tolerance. Existing one-node Kind lanes and
the three-worker lifecycle lane are not distributed acceptance. The lane
further demonstrates W=2 acknowledged writes under one-peer loss (exact
corpus/control read-back via survivors and on every peer after rejoin),
identical-ID retry convergence, and 2+1 partition behavior (minority writes
never acknowledge; majority writes stay exact; healed peers converge to one
exact state, so retries must reuse identical IDs and identical content).

<a id="distributed-recovery"></a>
#### Distributed recovery boundary

Qdrant collection snapshots are node-specific and do not carry aliases, so
a snapshot recipe cannot prove that every shard of a 6/3/2 collection was
captured or restored. Update publications therefore never use collection
snapshots to prepare staging: `qdrant_io.clone_collection` copies every point (id, named
vectors, payload) and completion marker through the points API into a new
collection created with the selected policy, and refuses unless the copy
holds exactly the source's point ids; the cutover gates then verify the
staging pair's distribution and placement. The one exception is the
[server-side copy](#server-side-copy) key (off by default): each peer then
recovers each staging shard from its own stream of the serving shard, shard by
shard and peer by peer, never a collection snapshot, and the run proves the
copy on every peer before it uses it. A physical collection squatting
on the alias name (the pre-publication layout) is unsupported and refused,
never migrated; deploy and validate refuse it before any change. Its
migration stages are retired ([ADR-0021](adr/0021-retire-flat-collection-migration.md)):
the refusal names 5bdf0ece as the last release with them, and a direct upgrade
is supported from release 2cd8f67d or later
([install and operations](install_and_ops.md#upgrade-from-a-legacy-flat-collection)). Supported recovery from lost distributed storage is
still a fresh complete generation rebuilt from the protected originals
(accepted downtime). Node-addressed restore, replacement-peer
join and replica repair stay unqualified until site evidence exists. The
safety snapshot taken at alias swap is node-local on a distributed source:
it is not a restore point; the retained superseded physical collection is
the rollback.

<a id="site-qualification"></a>
#### Site qualification procedure (external, not run by CI)

Run by the authorized site operator against the exact bundle/configuration
that will serve users. Evidence goes to the approved venue (never git:
credentials, hostnames, private corpus content stay out of the repository);
record the exact image digests, chart values, `QDRANT_*`/`QDRANT_PEER_URLS`
values, and the commit SHA of this repository. Any FAIL blocks a production-HA
claim; do not lower RF/W, colocate peers, or relabel a one-node setup to pass.

| Step | Action | Evidence to capture | Pass / fail |
|---|---|---|---|
| 1 Placement map | `kubectl get pods -o wide -l app.kubernetes.io/name=qdrant` and `kubectl get nodes -L topology.kubernetes.io/zone,kubernetes.io/hostname`; map peer id (from `/cluster`) -> pod -> worker -> storage volume/backing device | Table peer/pod/worker/zone/PV/storage class | PASS: 3 distinct workers; the site names the independent failure domain (hypervisor/rack/storage array) each worker sits in. FAIL: any two peers share a worker or an undeclared domain; hostname separation alone is recorded as "distinct hosts, domain unproven" |
| 2 Storage | `df`/PVC capacity and used per peer for data and snapshots; storage class access mode and semantics (RWO block, not shared NFS) | Capacity/used/headroom per peer; storage class YAML | PASS: RWO block on each peer, headroom >= sizing below with margin for staging plus retained generation. FAIL: shared storage between peers, or headroom below one extra generation |
| 3 Policy and placement | `scripts/verify_placement.py --production` with `QDRANT_URL` the Service and three direct `--peer-url`s, for the live alias and for each staging pair before cutover | Full verifier output including the `VERDICT:` line and exit code | PASS: exit 0, VERDICT healthy, 6/3/2 on corpus and control. FAIL: any other verdict (degraded/recovering/unverifiable/unservable) |
| 4 Fresh and update generations | Canonical Task/launcher ingest from the protected originals into an empty alias; re-run it unchanged (steady-state re-verify) and restart the ingest Job; then change one source document and run it again (update publication) | Job logs (`action: publish`, `staging_mode`), points count, second-run no-op log, update-run alias target | PASS: first publication succeeds, repeat re-verifies read-only, restart is a no-op, the update publishes a new 6/3/2 generation (`staging_mode: cloned`) while the superseded one is retained, counts equal across all three peers. FAIL: any snapshot/recover path reached (other than the per-shard recover calls of the [server-side copy](#server-side-copy) key, when the site set it), the update refuses, or counts differ |
| 5 Exact data | Per peer (direct URL) scroll the corpus and control collections and compare point ids, payload hashes and vector checksums against the first peer; run the golden/real-corpus retrieval check through the alias | Per-peer id/payload/vector digests, retrieval report | PASS: digests identical on all peers, retrieval within the accepted baseline. FAIL: any divergence |
| 6 Write acknowledgement | Through the entry Service, upsert a marker batch with `wait=true` (W=2), record the acknowledgement; repeat while exactly one peer is stopped by the site | Ack responses, marker ids, read-back from every peer after rejoin | PASS: acknowledged writes succeed with one peer down and every acknowledged id is present exactly on all three peers after rejoin (RPO 0 target). Unacknowledged/ambiguous writes are retried with identical ids and converge without duplicates. FAIL: any acknowledged write missing |
| 7 Peer loss | One authorized peer loss at a time (pod delete or node cordon+drain; never storage destruction): measure time to first successful search through the entry Service, then verifier with `--allow-degraded` | Timestamps, search results, degraded verdict output | PASS (targets, not SLAs until measured here): reads recover within the recorded bound (target 60 s); verdict `degraded` not `unverifiable`. FAIL: reads unavailable beyond the bound, or any verdict besides degraded |
| 8 Rejoin | Restore the peer; poll the verifier (strict) until healthy, then repeat step 5 exact-data comparison and one ordinary read plus one ordinary publication re-run | Time to healthy (target 180 s on the small fixture; record the site-sized value), step 5 digests | PASS: healthy and digests identical. ACTIVE alone is not convergence (step 5 is required). FAIL: not healthy within the agreed window, or digests differ |
| 9 Sequential maintenance | Evict peers one by one, waiting for step 8 before the next | Per-eviction verifier output | PASS: no shard ever has fewer than 2 ACTIVE copies; never two peers down. FAIL: PDB-only reliance without recovery wait |
| 10 Replacement and restore | Only if the site wants to qualify it: replacement of a peer with empty storage through the supported remove-shards/join procedure, and node-addressed restore, each with step 5 digests plus control/alias/inventory reconciliation | Procedure transcript, digests | Not required for the frozen-generation POC. Until recorded PASS, the supported recovery is a fresh rebuild with accepted downtime |
| 11 Report | Fill the venue record: topology, storage/headroom, read/write behavior, measured recovery times, objectives accepted or waived | Signed site record | A missing step is recorded as not run, never as pass |

Steps 6-9 are destructive-adjacent and need explicit site authorization; this
repository performs none of them.

<a id="sizing-note"></a>
#### Sizing note and HA-scope decision

Measured input: the 2026-10-02 full re-ingest (`manuals_b5c1756`, 452 docs)
holds 190,440 points of 1024-d dense vectors. The dense vector is
190,440 x 1024 x 4 B = 0.78 GB float32 (0.73 GiB) and about 0.20 GB as int8
scalar quantization (the collection's configured quantization). Dense and
sparse vectors are `on_disk`. Payload text, the BM25 sparse vector and the
HNSW graph are **not yet measured**: record the real per-peer
`data` usage from step 2 above before relying on any total.

| Quantity | Value |
|---|---|
| Logical dense vectors, float32 / int8 | 0.78 GB / 0.20 GB |
| Points per shard at 6 shards | about 31,700 |
| Copies at RF3 on 3 peers | every peer stores every shard: one full copy per peer; cluster total 3 x logical (dense 2.3 GB float32) |
| During an update publication | live plus staging coexist (about 2 x per peer) plus retained superseded generations until the operator removes them |
| Configured per peer | 500 Gi data, 500 Gi snapshots, 16 Gi RAM request / 32 Gi limit |

Even with 3 retained generations the dense vectors are a few GB per peer,
under 1 % of the configured data volume and well under the RAM request, so
the current 6/3/2 topology is not capacity constrained; the sizing margin is
large and a smaller request/limit is possible but is a site capacity decision
after real per-peer usage is measured, not a change made here.

**Maintainer decision requested (HA scope; no change is made in code).**
Replicas buy availability; shards buy scale. With 3 peers and RF3, every
peer already holds every shard, so the 6 shards add no availability and no
storage spreading today: they only fix the maximum spread for a future
peer-count increase (shards can move to up to 6 distinct peers) and give
about 31,700-point units for transfer/recovery. At the measured size one
shard per peer would suffice. Options:

1. Keep 6/3/2 (current decision). Shard-count headroom is kept; a later
   change from any other shard count needs a rebuilt generation.
2. Move to fewer shards (for example 3/3/2) at the next full rebuild: smaller
   per-collection overhead and fewer recovery units, loses headroom beyond
   3 peers. A shard-layout change is a distinct physical generation, never an
   in-place edit, and never an embedding-model change.
3. Keep availability scope explicit: RF3/W2 tolerates one peer at a time;
   it does not tolerate simultaneous failures, shared-storage loss or loss of the
   platform model/gateway tier.

Recommendation: option 1 unless the corpus is expected to stay near its
present size for the lifetime of the deployment and the maintainer prefers
fewer recovery units; either way site steps 1-9 apply unchanged. No
topology default changes until the maintainer records the decision.

## 6. Images and pins

`images.txt` is the digest contract: the cluster must run exactly these
bytes. Combined tag+digest refs are invalid — digest-only form is the pin.

- Base is UBI 9 `python-314-minimal` (CPython 3.14 GIL, digest-pinned);
  builds use `--no-index` from the baked wheelhouse (never PyPI) with BM25
  weights baked to `/opt/bm25`; `mock_vllm.py` is excluded via
  `.dockerignore` so the CI mock never ships; images run as UID 1000
  (non-root), agent serving uvicorn on 8080, ingest entrypointing
  `run_ingest`. Amendment 2026-12-08 (maintainer's decision): builds use
  `--no-index` from the wheelhouse mounted for the install step only; the
  image holds no copy of it.
- `qdrant-client` in the lockfile must track the 1.19 server and chart.
  `sh scripts/tools/run-task.sh artifacts:chart-fetch` pulls latest unpinned — a drift risk if re-run without
  a `--version` pin; the committed tgz is the contract.
- New runtime deps require a connected-host wheelhouse refresh before an
  air-gap cut: a `requirements.lock.txt` bump (e.g. `jinja2` +
  `python-multipart` for ADR-0004) means `sh scripts/tools/run-task.sh artifacts:wheelhouse artifacts:bm25` plus
  a connected image rebuild/push and a fresh pack. The air-gap images
  install only from the baked wheelhouse (`--no-index`). Amendment 2026-12-08
  (maintainer's decision): the air-gap images install only from the wheelhouse
  mounted for the install step (`--no-index`); the image holds no copy of it.
- The console sidecar (`ose-oauth-proxy`) is retired (ADR-0018): `images.txt`
  no longer pins it and pack refuses a re-added pin, so bundles carry no
  `oauth-proxy-image.tar` and no `oauth_proxy`, `oauth_proxy_digest` or
  `oauth_proxy_config_digest` MANIFEST fields, and `pack.sh` pulls nothing
  from `registry.redhat.io`. `load.sh` no longer pushes
  `openshift4/ose-oauth-proxy`; a copy already in Quay is the site's to prune.
- OpenObserve OSS and otelcol-contrib are pinned and bundled by
  [ADR-0006](adr/0006-openobserve-traces-metrics-backend.md). Their
  digests live in [`images.txt`](../images.txt), the deployment constant owner;
  never copy them into prose. A bump of either changes `images.txt`, the
  `licenses/inventory.json` bind, `load.sh` and `image_identity.sh` together.
  OpenObserve is AGPL-3.0, otelcol-contrib Apache-2.0
  ([licensing](licensing.md)).
- `METRICS_ENABLED=true` additionally renders/applies
  the first-party chart ServiceMonitor so the OpenShift UWM stack scrapes
  `/metrics` (prerequisite and sizing in `docs/install_and_ops.md`), except
  while z/OS dataset reads are on ([D3(c) amendment](#zos-read-deploy)) or tool
  research lists a Splunk or GitLab tool. `SERVICEMONITOR_ENABLED` (chart
  `metrics.serviceMonitor.enabled`) decides the ServiceMonitors apart from
  `/metrics`: unset follows `METRICS_ENABLED`, `false` serves `/metrics` and
  renders no ServiceMonitor (for a site whose platform scrapes another way), and
  `true` while `METRICS_ENABLED` is not `true` is refused.
- Application transfer uses the signed bundle and verified `skopeo` loading
  path above; this repository ships no alternate mirroring configuration.

<a id="quay-image-roles"></a>
### Quay image roles and platform compatibility

Application images are built once in the connected factory and promoted as the
tested bytes through the signed bundle. The air-gapped GitLab never builds,
rebuilds or tags an application image; it only runs the gates. A gap release
(ADR-0009 §5) builds nothing either: it reuses the base upstream release's
image layers and is packed in the bastion, never by a GitLab job. Every path below
is relative to an operator registry path and contains no hostname; operators set
the real values in `airgap.env` (`INTERNAL_REGISTRY`, written by `load.sh`) and in
GitLab CI/CD project variables (`CI_APPROVED_REGISTRY`, read only by
`.gitlab-ci.yml`; not marked protected, because branches and merge requests need it). The two may name different Quay organizations: runtime images
and CI tooling have different owners and pull credentials.

| Role | Path under the registry | Identity | Written by | Read by |
|---|---|---|---|---|
| Agent | `rosetta-agent:<IMAGE_SHA>` | packed config digest, then deployed by registry manifest digest | `load.sh` | cluster pods |
| Ingest | `rosetta-ingest:<IMAGE_SHA>` | as the agent | `load.sh` | ingest Job |
| Qdrant | `qdrant/qdrant:v1.19.2-unprivileged` | tag (the vendored chart cannot render a digest); running `imageID` compared | `load.sh` | cluster pods |
| OpenObserve OSS (ADR-0006) | `openobserve/openobserve:v1.2.0` | packed config digest at its registry tag; the chart references it by tag and the running pod's `imageID` is compared with the verified registry digest | `load.sh` | cluster pods when tracing is on with an empty `tracing.endpoint` |
| otelcol-contrib (ADR-0006) | `otel/opentelemetry-collector-contrib:0.160.0` | as OpenObserve | `load.sh` | cluster pod (`Deployment/otelcol`, container `otelcol`) beside OpenObserve when `METRICS_ENABLED=true` |
| Open WebUI front end (default on, ADR-0007/ADR-0008) | `rosetta-openwebui:v0.13.4-slim` | as the agent; absent while `images.txt` says `sha256:PENDING` (the factory records the pushed manifest digest of the image built from `images/openwebui/Containerfile`, the recipe the `scripts/openwebui/` dev environment and acceptance lane also build); the upstream `open-webui/open-webui:v0.13.4-slim` line is factory build provenance, never pushed | `load.sh` | cluster pod (`Deployment/rag-openwebui`, container `openwebui`) when `openwebui.enabled` |
| Open WebUI allow-list proxy (ADR-0007 E1, **Verifier-owned** where the workflow builds or mirrors images) | `nginxinc/nginx-unprivileged:1.30.6-alpine` | pinned by digest in `images.txt`; bundled as `openwebui-proxy-image.tar` exactly when the Open WebUI member is | `load.sh` | cluster pod (`Deployment/rag-openwebui`, container `proxy`) when `openwebui.enabled` |
| Charts (ADR-0016) | `rosetta-charts:<IMAGE_SHA>` | manifest digest in the signed MANIFEST | `load.sh`, only with `ARGOCD_PROJECT` set | Argo CD |
| CI job image | `qdrant-pdf-rag-devkit@<kit pin digest>`: the dev workspace image (next row) | the default `CI_PYTHON_IMAGE` names the digest in `scripts/tools/devkit-pin.txt` (a unit test keeps them equal); leave the project variable unset | `scripts/devkit/install.sh`, as the next row | GitLab runner: every job. The former `ci/python:3.14` role is retired |
| Dev workspace image (ADR-0009 §8) | `qdrant-pdf-rag-devkit:<kit key>` | manifest digest in `scripts/tools/devkit-pin.txt`, recorded with its key in one pin PR after the factory pushes the image for that key (a kit-input change merges with the pin untouched; kit packing and the release gate refuse a stale pin; `sha256:PENDING` is refused); built from `images/Containerfile.devkit` by `.github/workflows/devkit.yml`; carried by the separate dev kit, never a release-bundle member or an `images.txt` line | the first push from Windows ([`docs/runbooks/devkit-windows.md`](runbooks/devkit-windows.md)), then `scripts/devkit/install.sh` in the bastion | bastion, dev pod and runner jobs, from the templates and runner configurations in `deploy/workspace/` (contract: `deploy/workspace/contract.json`); the coding agents on the gap orchestration VM under rootless Podman ([agents VM](agents-vm.md)) |
| Dev workspace RPM image (ADR-0009 §8) | `qdrant-pdf-rag-devkit-rpms:<RPM key>` | its reference by digest in `images/devkit-rpms-pin.txt` and in the `FROM` of `images/Containerfile.devkit`, both recorded in one pin PR after the factory pushes the image for that key; the key tag is set once, and main builds nothing while it exists | `.github/workflows/devkit-rpm-image.yml` from `images/Containerfile.devkit-rpms`, on the connected side only | the dev workspace image build; never transferred on its own, since the kit image contains its layers |
| CI job services | `qdrant/qdrant@sha256:<registry digest>` (`CI_QDRANT_IMAGE`) and `openobserve/openobserve@sha256:<registry digest>` (`CI_OPENOBSERVE_IMAGE`) | the manifest digest the CI registry path shows, never a tag; the defaults in `.gitlab-ci.yml` are the packed digests of the bundle | `load.sh` when `CI_APPROVED_REGISTRY` is `INTERNAL_REGISTRY`; otherwise `sh scripts/airgap/ci_service_images.sh <CI_APPROVED_REGISTRY>` | GitLab runner: Qdrant for `setup-services`, `sim`, `gate-l1`, `load` and `agent-probes`; OpenObserve for `setup-services` and `agent-probes` |

The CI job services are the same two images as the runtime Qdrant and
OpenObserve, named by digest. `images.txt` pins the digest of a list of
platforms. The bundle carries the one linux/amd64 image of that list, so a
registry that `load.sh` filled never shows the `images.txt` digest; it shows
the image's own (`qdrant_digest` and `openobserve_digest` in the MANIFEST).
The defaults of `CI_QDRANT_IMAGE` and `CI_OPENOBSERVE_IMAGE` are those
digests. A registry that refuses the OCI format stores Qdrant converted, under
another digest: such a site sets the variable.

After `load.sh`, on the bastion, one command does what is left:

```sh
sh scripts/airgap/ci_service_images.sh <CI_APPROVED_REGISTRY>
```

It copies both images into the CI path when that is another path than
`INTERNAL_REGISTRY`, checks each against the MANIFEST where it is read and
where it is written, and prints which variables to set and which to leave unset.
The CI pull-only robot must be able to read both repositories and the runner's
`allowed_services` must cover them. `tests/test_ci_gitlab_parity.py` refuses a
tag, and refuses a default whose `images.txt` pin has moved.
[ADR-0009 §4](adr/0009-gap-fork.md#4-release-import-procedure), step 1
("Job services"), says when the command is due before an import is pushed.
Registry-side tag immutability, retention and scanning remain Quay policy,
not repository behavior.

Release pipelines run from a protected tag: the tag pipeline runs the same jobs as
a merge-request pipeline, and `setup` fails a tag pipeline whose ref is not
protected. Protect the release tag pattern and limit creation to release owners in
GitLab; the repository cannot enforce that setting. `CI_APPROVED_REGISTRY` has no
default, so with it unset the job images do not resolve and every job fails to
start. The tag name pattern is an operator choice.

Platform compatibility profile. These are requirements to verify, not recorded
site facts. The site records the installed value, the person who supplied it and
the date in its protected release record; unknown rows block only their dependent
lane, and an unknown executor is never assumed to provide Docker, privileged
containers, a writable host or cluster access.

| Area | Requirement | Used by |
|---|---|---|
| GitLab | 17.0 or later, with every feature in the [17.0 feature audit](#gitlab-170-feature-audit); the site does not disclose its minor version and nothing here depends on it | all pipelines |
| Runner | Tags `gate` (ready merge request and tag pipelines) and `wip` (branch and draft merge request pipelines), or one tag for all from the project variable `CI_RUNNER_TAG`; linux-amd64; an executor that starts job and service images from the approved registry with a service alias; reads `CI_TASK_ARCHIVE` and `CI_BM25_CACHE_DIR` from the runner's read-only volume ([how to fill it](runbooks/gitlab-pipeline.md#3-fill-the-runners-volume-once)); a runner helper image of its own version from the site registry, which no bundle of this repository brings; the pull Secret in the runner's own namespace; maximum job timeout at least 40 minutes; no route to PyPI, Docker Hub or GitHub | all GitLab jobs |
| Python packages | none acquired: the dev kit job image holds the dev lock installed, and `prepare_python.py --kit` installs only the checkout, with no index | `.py-base` |
| Quay | Release version recorded; Docker v2 API reachable by `skopeo`; a push identity for the seven runtime paths (five without the Open WebUI pair); pull access for cluster and runner; the registry host and path prefix (`INTERNAL_REGISTRY`) may differ from upstream, the paths under it are fixed | `load.sh`, runner |
| OpenShift | Namespace-scoped deployer; `restricted-v2` SCC with no `anyuid`; RWO block storage for Qdrant (NFS only for the read-only corpus); ClusterIP-only Qdrant; no Route to the agent or Qdrant | deploy, ingest |
| Models | Platform-owned HTTP gateway and per-leg Secret references; no models hosted here | agent, ingest |

Site qualification of the actual versions and permissions is separate site work and
is not claimed by this table.

<a id="gitlab-170-feature-audit"></a>
#### GitLab 17.0 feature audit

Every GitLab feature the repository depends on, checked against the GitLab
docs at tag `v17.0.0-ee` (`gitlab-org/gitlab`, `doc/`). Nothing reads a feature
introduced after 17.0. `tests/test_ci_gitlab_parity.py` refuses
`CI_MERGE_REQUEST_DRAFT` (17.10), and `.gitlab/CODEOWNERS` uses no `!` exclusion
(17.10 behind a flag, 17.11 GA).

| Feature | Used by | Version note in the 17.0 docs | 17.0 doc (`doc/` path) |
|---|---|---|---|
| `workflow:rules` with `variables`; `rules:if` with `==`, `!=`, `== null`, `=~ /re/i` and `&&` | `.gitlab-ci.yml` | documented, no later note | `ci/yaml/index.md#workflowrules`, `ci/jobs/job_rules.md#compare-a-variable-to-a-regular-expression` |
| `workflow:auto_cancel:on_new_commit`, `workflow:rules:auto_cancel` | `.gitlab-ci.yml` | GA in 16.10 | `ci/yaml/index.md#workflowauto_cancelon_new_commit` |
| `interruptible`, also on trigger jobs | every job, `lanes` | trigger jobs from 16.8 | `ci/yaml/index.md#interruptible` |
| `default` (`image`, `interruptible`, `tags`), `extends`, `stages`, `variables`, `GIT_DEPTH` | `.gitlab-ci.yml` | documented, no later note | `ci/yaml/index.md#default` |
| `tags`, `image` and `services:name` with CI/CD variables; a literal `services:alias`; two services in one job | all jobs, `sim`, `gate-l1`, `load`, `agent-probes` | documented, no later note | `ci/yaml/index.md#tags`, `#services` |
| Job `variables` passed to the job's service containers; a variable value that references `CI_COMMIT_SHA` (no persisted variable) | `agent-probes` (OpenObserve settings; no `services:variables`, `command` or `entrypoint`) | documented, no later note | `ci/services/index.md#passing-cicd-variables-to-services`, `ci/variables/index.md#use-cicd-variables-in-other-variables` |
| `parallel: N`, `needs`, `timeout`, `artifacts` (`paths`, `when`, `reports:junit`) | `test`, `lanes`, every job | documented, no later note | `ci/yaml/index.md#parallel`, `#timeout`, `#artifactsreportsjunit` |
| `trigger:include:artifact`, `trigger:strategy: depend`, `trigger:forward:yaml_variables` | `lanes` | `forward` GA in 15.1 | `ci/yaml/index.md#triggerforward`, `ci/pipelines/downstream_pipelines.md` |
| Draft detection by title (`Draft:`, `[Draft]`, `(Draft)`, any case) through `CI_MERGE_REQUEST_TITLE` | `workflow:rules` | documented, no later note | `user/project/merge_requests/drafts.md`; `lib/gitlab/regex/merge_requests.rb` (`merge_request_draft`), read by `MergeRequest#draft?` in `app/models/merge_request.rb` |
| Predefined variables: `CI_PIPELINE_SOURCE`, `CI_COMMIT_TAG`, `CI_COMMIT_BRANCH`, `CI_COMMIT_SHA`, `CI_COMMIT_REF_PROTECTED`, `CI_DEFAULT_BRANCH`, `CI_OPEN_MERGE_REQUESTS`, `CI_MERGE_REQUEST_TITLE`, `CI_MERGE_REQUEST_IID`, `CI_MERGE_REQUEST_SOURCE_BRANCH_SHA`, `CI_MERGE_REQUEST_TARGET_BRANCH_SHA`, `CI_MERGE_REQUEST_DIFF_BASE_SHA`, `CI_NODE_INDEX`, `CI_NODE_TOTAL`, `CI_PROJECT_DIR`, `CI_PROJECT_ID`, `CI_PROJECT_PATH`, `CI_PIPELINE_ID`, `CI_JOB_URL`, `CI_API_V4_URL`, `CI_SERVER_URL` | `.gitlab-ci.yml`, `scripts/gap/ci_status.py` | documented, no later note | `ci/variables/predefined_variables.md` |
| CODEOWNERS: sections, optional `^[Section]`, `[Section][N]`, default section owners, `*` and path entries, user and group owners | `.gitlab/CODEOWNERS` | documented, no later note | `user/project/codeowners/reference.md` |
| REST: `GET /projects/:id`, `/pipelines` (`sha`, `order_by`, `sort`), `/pipelines/:id`, `/pipelines/:id/jobs`, `/pipelines/:id/bridges`, `/repository/commits/:sha`, `/repository/commits/:sha/merge_requests`, `/merge_requests/:iid` (`head_pipeline`), `/jobs/:id/artifacts`, `/jobs/:id/artifacts/*path` | `scripts/gap/ci_status.py` (`read_api`) | documented, no later note | `api/projects.md`, `api/pipelines.md`, `api/jobs.md`, `api/commits.md`, `api/merge_requests.md`, `api/job_artifacts.md` |
| REST: `POST /projects/:id/merge_requests/:iid/notes` | `gate-l1` (optional `GITLAB_TOKEN`) | documented, no later note | `api/notes.md` |
| Settings: protected branch with **Require approval from code owners** and approval rules (Premium); merge method **Merge commit**; squash **Do not allow**; **Pipelines must succeed**; protected tags with **Allowed to create**; **Auto-cancel redundant pipelines**; project access token scope `read_api` | ADR-0009 §6, this section | documented, no later note | `user/project/protected_branches.md`, `user/project/merge_requests/methods/index.md`, `user/project/merge_requests/squash_and_merge.md`, `user/project/protected_tags.md`, `ci/pipelines/settings.md`, `user/project/settings/project_access_tokens.md` |

### Shared LiteLLM configuration

`GATEWAY_BASE_URL=https://sample-api/v1` illustrates the shared API-base
convention; replace the example URL with the platform endpoint. The operator
loader resolves unset `EMBED_BASE_URL`, `LLM_BASE_URL`, `RERANK_BASE_URL` and
`CONTEXT_LLM_BASE_URL` to it before rendering. Explicit operation-specific
URLs take precedence. A caller value beats the operator file for the same
setting. With no shared setting, the explicit per-operation URLs apply
(`EMBED_BASE_URL` is required). Clients append operation
paths without adding another `/v1`.

Model settings are opaque gateway aliases: for example `EMBED_MODEL=embedding-v1`
and `LLM_MODEL_REASONING=code`. No upstream-name lookup or intent-based routing
is performed. Reranking and contextual embedding remain opt-in and require
their own configured model aliases when used. Embedding dimension and immutable
revision remain explicit; switching an alias's underlying representation still
requires the existing deliberate migration.

`GATEWAY_API_KEY_SECRET_KEY=api-key` selects one data key in the Secret named by
`GATEWAY_API_KEY_SECRET`. Helm exposes that same Secret reference through the
existing per-operation runtime variables, including contextual ingestion.
Direct Helm users set `gateway.apiKeySecretKey`; an empty value keeps the
default per-leg data keys. The API key value never enters Helm values or `airgap.env`.

## 7. CI inventory

GitHub runs unit, sim, gates, bench, load, the path-filtered multi-peer HA
lane (three-peer placement/peer-loss fixture), connected E2E,
and the dry-run gate; air-gap GitLab runs hygiene, lint/types, the unit suite
in four shards, hazards, the sim tier, gate-l1, the load tier and the agent
probes only (no e2e, deploy, multi-peer docker, GHCR, or
PDFs/tokens/hostnames in file). Before them, in every pipeline but a branch
pipeline's child, `setup` checks what the site must provide and names every
fault with its fix, and `setup-services` starts both service images and asks
them; a failure stops the rest
([guide: what you see, cause, fix](runbooks/gitlab-pipeline.md)). `load` runs GitHub's `qa:load` Task and
`agent-probes` GitHub's `tests/live_agent_probes.py` selection, each under
GitHub's timeout, with Qdrant, and for the probes OpenObserve, as job services
in place of local Docker containers; the site
registry paths are `qdrant/qdrant` and `openobserve/openobserve`, which the
CI pull robot and the runner's `allowed_services` must cover
([image roles](#quay-image-roles) has the command). A variable written in
`.gitlab-ci.yml` reaches every container of a job pod, so the Qdrant service
receives the `ZO_*` settings too. A project or group variable reaches the job
only, never a service: GitLab marks it non-public, and the runner passes a
service the public ones and its own `environment`. So Qdrant's paths below
`/tmp`, which it needs under OpenShift's random user, are set in the file
(`.qdrant-service`).
Each of the two jobs takes about two minutes on GitHub's hosted runners; their
time on one CPU of the `gate` slot is not measured here: the branch pipeline
of an import runs both on `wip`, and their durations from it are written in
the release record
([ADR-0009 §4](adr/0009-gap-fork.md#4-release-import-procedure), step 2).
`scripts/gitlab_lanes.py` is the one map from classifier lane to GitLab job:
`eval_retrieval` is produced by `gate-l1`, as on GitHub, and `ha` and
`packaging` are NOT RUN. Merge request and
tag pipelines run every GitLab lane on the `gate` runner tag, a draft merge
request (by its title) every lane on `wip`; branch pipelines
run on `wip` and select lanes with the fail-closed classifier through a child
pipeline (`agent-probes` also for the inputs GitHub's own selector names in
`agent-probes.yml`, read from that file); a newer commit cancels the older
pipeline on the same ref, never a tag pipeline (ADR-0009 section 2). GitLab
unit, sim, load and probe
reports reject any skipped or xfailed test (`scripts/check_junit_clean.py`).
`setup`, `test`, `load` and `agent-probes` refuse an ambient `PYTEST_ADDOPTS` or
`PYTEST_PLUGINS`, no job sets a pytest option as a variable, and no job
retries. The `load` and `agent-probes` reports must also hold exactly the
tests that an independent collection of the job's selection yields, and the
probe report the named witnesses GitHub's acceptance requires of that lane
(`LANE_WITNESSES` in `scripts/acceptance_evidence.py` owns the names);
`tests/test_ci_gitlab_parity.py` pins the correspondence and failure propagation. Job meaning stays aligned across the two files; only e2e-scale jobs
live in `.github/workflows/e2e.yml`.

- `ci.yml`/`load.yml`/`ha.yml`/`agent-probes.yml` run on
  `pull_request` and nightly (`schedule`, staggered UTC) plus
  `workflow_dispatch`, never on push to `main`;
  candidate acceptance reads only `pull_request`-event runs. Triggers, path
  allow-lists, sharding and job wiring are owned by the workflow files.
  `agent-context.yml` has no path filter (root-only AGENTS changes still run
  `qa:context`); `bench.yml` is the only docs-path-ignore lane.
- `e2e.yml` builds images on PRs but pushes only on main push/schedule/dispatch;
  its `build` job is an all-success join, and packaging/acceptance/rehearsal
  consume only verified bundle artifacts. Heavy jobs (`airgap-package`,
  `airgap-acceptance`, `kind-live-rehearsal`, `airgap-rehearsal`) are
  nightly/dispatch only; PRs never touch the lab cluster. The lab OpenShift
  rehearsal stays secret-gated, and a skipped lab job supplies no OpenShift
  verification.
- Policy: least-privilege permissions, timeouts, a top-level concurrency group
  (cancel-in-progress on PRs; main runs share `ci-main` and never cancel) and
  SHA-pinned third-party actions. `load.yml`/`ha.yml` fail closed
  on skips (`qa:ha` requires at least one pass). `coverage.yml` is advisory and never a
  required check. `bench.yml` is never a PR gate and keeps its measurement
  phases sequential. No GPU work is added, and neither the runner nor path
  classification authorizes new network access or cluster operations.
- CI installs the pinned host Task into `.tools/bin` and dispatches through
  `run-task.sh`, checksum-verified, with no public download; offline GitLab
  links the dev kit image's Task and Helm after checking them against their
  pins, and mounts the approved Task archive for the artifact tests. See
  [tool preparation](task-runner.md#installation).
- Pinned third-party versions live in-repo (kubectl + sha256, helm, kind, node
  image); the local-path provisioner manifest is pinned to a source commit and
  sha256-verified.
- The local vLLM launcher resolves (never probes) flags from the `serve` Budget
  profile; values are owned by `install_and_ops.md` §3.6 and
  `src/rosetta/serve/`.

### Release rehearsal lanes and fixes

All acceptance lanes consume `sneakernet-bundle-<full-sha>` from the same factory
run, verify its outer checksum, extract into a fresh directory and bootstrap its
repository. Each Kind lane has its own runner and disposable cluster. Diagnostics
include actual runner CPU, RAM and disk capacity; cleanup runs even after failure.

| Job / lane | Real services and assertions |
|---|---|
| `airgap-acceptance` | Static dry-run (no cluster, no egress block): fresh bundle integrity/bootstrap, manifest SHA, explicit shared-reasoning and embedding-only configurations, and both pull-secret render branches |
| `kind-pipeline` | Authenticated registry, real product containers, real LiteLLM/PostgreSQL, synthetic ingest, search and application streams |
| `kind-gateway-chat-{upstream,malformed,truncated}` | Three isolated clusters, one reasoning fault each through real LiteLLM, application failure contracts and healthy recovery |
| `kind-gateway-embed-{upstream,malformed,dimension}` | Three isolated clusters, one embedding fault each through real LiteLLM and healthy recovery |
| `kind-gateway-auth` | Wrong/missing credentials, untrusted CA, hostname mismatch and reasoning deadline, followed by healthy gateway/application recovery |
| `kind-lifecycle-chart` | Three-worker Kind; [every chart option against the API server](testing.md#chart-options), then the first-party chart fresh/repeat/update/failure/rollback/redeploy sequence with PVC guards, then the next ordinary pipeline, all behind the egress boundary |
| `kind-lifecycle` | Independent three-worker Kind; synthetic snapshot recovery, PVC identity, Qdrant/agent/OpenObserve replacement, old trace persistence and repeat pipeline |
| `kind-shared-gateway` | Same live pipeline/probe/contracts/smoke but through the shared `GATEWAY_BASE_URL` fallback and the single `api-key` Secret data-key; explicit per-operation URLs stay unset so fallback is exercised |
| `kind-rerank` | Same live pipeline behind the egress boundary with `RERANK_ENABLED=true` through the test gateway: the minted per-leg `rerank-api-key` reaches the pod through its Secret reference, the gateway refuses a wrong, absent or other-leg key on both rerank routes, one scoped search is one stand-in call, the score route being unavailable is served by the rerank route, a scoped search with rerank on differs from rerank off only by the stand-in's scores (gateway call count the causal check), and with every rerank route down non-identifier search answers in its fused order, marked `rerank_failed`, while `/healthz` is 200 with `rerank: false`, then recovers |
| `kind-gap-rehearsal` | Has run green on `main`; the workflow still lets it fail. A green run on the upstream commit that a gap release is based on is required before a gap release that replaces a layer is promoted (a gap commit never runs on GitHub). Same live pipeline, then a gap release of the same bundle with one visible `src/` change: packed, signed with a key generated in the job, verified, bootstrapped into a second workspace and rehearsed (`airgap:load`, `airgap:deploy`) in a second namespace while the first keeps serving; the change is read from the running agent; three refusals; then the same release is promoted into the first namespace from a third workspace, rolled back to the base release from the base's own workspace (base image ids, base version, `airgap:smoke`) and deployed again; and each layer-replaced image is compared with a factory build of the same commit. Steps, the meaning of "equal" and the limits: [gap release runbook](runbooks/gap-release.md#kind-rehearsal-lane-and-factory-differential) |
| Manual release Kind lane | Both real models through the authenticated TLS gateway on the same signed bundle ([release gate](release-verification.md)); SCC, Service CA, Routes, node pulls and egress are verified on the site |

<a id="kind-rerank-lane"></a>
#### Rerank rehearsal (`kind-rerank`)

Owners: `scripts/ci/test-gateway.yaml` (the `mock-rerank` model and the
`/v1/score` pass-through, shaped like `scripts/run_local_gateway.sh`),
`scripts/ci/mint_gateway_keys.py` (a real key scoped to `mock-rerank`),
`scripts/mock_vllm.py` (the stand-in and its request counters) and
`scripts/ci/rerank_rehearsal.sh`. Only this lane sets `RERANK_ENABLED=true`
(per-leg keys, `RERANK_BASE_URL` the test gateway, `RERANK_MODEL=mock-rerank`);
every other lane keeps rerank off and its expected results.

The stand-in scores candidate *i* of *n* as *(i+1)/n*, so reranking exactly
reverses the order the agent hands over.

What the lane proves: the Deployment carries a distinct per-leg rerank key from
its Secret reference; the real gateway accepts it on `/v1/score` and
`/v1/rerank` and refuses a wrong, absent or other-leg key before the stand-in
sees a request; with `score_first` one scoped search is one `/v1/score` call and
a score route that is unavailable is served by `/v1/rerank` with the same
scores; a scoped `/v1/search` with rerank on is the exact reversal of the same
search with rerank off (same candidates, fusion scores unchanged, stand-in call
count 1 versus 0); with every rerank route unavailable, non-identifier search
answers in its fused order with `rerank_failed: true` and no rerank score, identifier lookups
carry no such mark (they bypass rerank), and `/healthz` is `200` with `rerank: false`;
the leg and the next search recover when the routes return. Both endpoint
orders and their fallbacks are pinned in `tests/test_rerank.py`.

What stays site-only: the real rerank endpoint, its key and TLS, its model and
latency, and ranking quality (golden-set evaluation owns that; the stand-in
carries no relevance signal). The lane's assertions run only in a `workflow_dispatch` or `main`
Kind run; the same scripts' logic is covered hermetically by
`tests/test_ci_gateway.py`.

<a id="kind-egress-boundary"></a>
#### Egress boundary in the Kind lanes

Every Kind lane bootstraps the signed bundle and runs the operator flow (image
import, validate, deploy, ingest, smoke, application contracts, fault and
lifecycle sequences) with public egress blocked by the kernel packet filter,
not by mocking. `scripts/ci/egress_gate.sh` owns the rules and
`scripts/ci/egress_probe.py` owns the probe.

- **Before the boundary** (public network allowed): tool installs, the Kind
  node image, the registry image, the provisioner and the platform stand-ins'
  third-party images (real LiteLLM and PostgreSQL; the provisioner's helper
  image is pre-pulled on every node). These stand in for what the platform
  already provides in the gap. The helper scripts come from a separate
  checkout, never from the operator workspace.
- **Behind the boundary**: bundle verification, extraction and `bootstrap.sh`
  (a fresh workspace from the bundle only), every later operator step, and all
  pods. Host processes run with a dedicated primary group whose `iptables`
  OUTPUT owner-match accepts only loopback and the Kind network and REJECTs
  everything else, DNS included. A `DOCKER-USER` rule REJECTs traffic leaving
  the Kind network, which covers node image pulls and pod egress. Only bundle
  images, loaded into the lane's authenticated TLS registry, can be pulled.
- **Not blocked**: the GitHub runner agent, the Docker daemon and its embedded
  resolver (a pod can resolve a public name but cannot connect), the setup
  steps, and the post-mortem and teardown steps. IPv6 is gated only when
  `ip6tables` exists (a warning otherwise). This is a rehearsal boundary, not a
  security control; gated commands run with `no_new_privs` so they cannot lift it.
- **Proof in each run**: a public-reachability control before the gate; a probe
  that must fail for public addresses and names, and a failed public download,
  behind it; the registry and API controls that must still succeed; the same
  blocked probe from the mock-vLLM pod and the application pod, with an
  in-cluster control; and non-zero REJECT packet counters for both rule
  classes. `egress_gate.sh run` refuses to start when the rules are absent.
  Pod egress is also denied in the cluster: the boundary step applies a default-deny
  egress NetworkPolicy (kindnet, the Kind CNI, enforces egress) to the lane namespace
  allowing only cluster DNS, pods of that namespace and the API server (a
  CI-only manifest; the product chart has no egress option). The host rules alone
  were seen to miss a pod connect to a public address.
  Because that policy stops pod connects before the host, a probe from each Kind
  node's own network namespace (outside NetworkPolicy) exercises the host rule, so
  `require-hits nodes` proves the host and node-forward rules; the pod-level
  NetworkPolicy is proven by the pod probes only (no counter). The
  `kind-lifecycle-chart` lane's `$NS-chart` namespace has no egress policy and
  relies on the host rules alone.
  The counters and rules are retained as `diagnostics/egress-gate-*.txt`.
- **Maintenance**: a step added after the boundary must use the gated `shell:`
  or be listed as post-mortem in `tests/test_egress_gate.py`. A new public
  dependency of the operator flow fails the lane by design; supply it from the
  bundle or the platform stand-ins, never by loosening the rules.

The `kind-lifecycle-chart` lane behind the boundary is the single A to repeat A
to B to failed B to rollback sequence: the injected failed B fails at the image
pull against the internal registry, rollback restores A, B is redeployed, A is
redeployed explicitly, and the next ordinary `pipeline.sh` deploy then succeeds.
A and B differ by one rollout mark on the same signed images and chart;
two separately signed releases and the hotfix import loop remain open site work.

Only computation behind LiteLLM is deterministic in the Kind lanes. The existing
`mock_vllm.py` uses explicit model IDs, 1024-dimensional embeddings, an explicit
`EMBED_MODEL_REVISION` stand-in (`mock-embed@ci`), synthetic
citation output and controlled faults. Mock citations establish interface
behavior, not answer quality. The mock, CI deployment helpers and gateway module
are excluded from application images and production manifests.

The rehearsal now configures **both** embedding and reasoning URLs through the
real test gateway. The `pipeline`, gateway fault and lifecycle lanes keep
explicit per-operation URLs and per-leg Secret keys; the `shared-gateway` lane
instead sets only `GATEWAY_BASE_URL` and `GATEWAY_API_KEY_SECRET_KEY=api-key`
(one virtual key for both mock models) so `common.sh` fallback and the shared
Secret reference are exercised live. Service existence is awaited before readiness checks. Fault
transitions wait for the requested mock state through the actual upstream Service,
so a rollout's success cannot leave a test hitting the old backend state.
The gateway's configuration and strict-finish module share a projected volume;
there is no nested read-only `subPath` mount to fail during container creation.

`scripts/ci/check_gateway_rendering.py` checks the selected source mode and
parses the final rendered Kubernetes YAML through `kubectl patch --local`
with an empty merge patch. It matches each resource/container/env identity:
agent LLM/embed/rerank and ingest embed/context URLs and mandatory Secret
name/data-key references, including dormant legs. Quote formatting is not
an invariant: the rehearsal's local ingest resource patch can remove quotes
without changing a reference. Missing/duplicate consumers, wrong precedence,
wrong model aliases, optional or plaintext keys, and unresolved placeholders
fail with an attributable nonsecret message. The gate's required
`--context-model` expectation compares both the operator source and ingest
`CONTEXT_LLM_MODEL`, independently of the reasoning alias. The shared-gateway
lane explicitly expects an empty dormant context alias; configured aliases
must round-trip exactly, including delimiters and whitespace. Its retained JSON
projects only five consumer identities, sanitized endpoint locations, Secret reference
names/keys, and fixed errors; no Secret data or unrestricted env/YAML dump.
Local decoding has a 30-second timeout; diagnostic reference/host strings are
bounded to 253 characters, with credential/query/fragment and nonstandard path
data omitted from endpoint projections. These are CI diagnostic controls, not
new model-operation timeouts or production defaults.
The following reasoning/complete-stream and application-contract steps still
must run successfully on the same final candidate bundle. Local rendering or
synthetic signed-handoff tests do not supply that final-tree Kind evidence.

`probe_gateway.py --require-reasoning --stream` fails when reasoning is absent,
the stream reports an error, no successful finish arrives, or `[DONE]` is missing.
The local/CI `strict_openai` provider rejects missing provider finish state before
LiteLLM can turn it into a successful finish. This is the approved gateway-only
LiteLLM import exception. Served model IDs and application contracts remain the
same; production's platform gateway must provide equivalent protection.

The production SCC fixes remove fixed Qdrant/OpenObserve identities and make the
application's required work paths group-0 writable. OpenObserve uses `Recreate`
for its single RWO volume, avoiding concurrent-writer locks during redeployment.

### Image identity across archive and registry formats

Record the requested upstream pin, platform/archive manifest digest, image config
digest, loaded registry manifest digest and actual pod `imageID`. The bundle's
OCI archives keep the registry's manifest bytes, but a manifest-list pin is not
the platform digest, and a registry may re-serialize a pushed manifest, so
those manifest digests can differ. Verify the archive signature/checksums and
its manifest against the bundle first, then verify identical image config/rootfs
diffIDs across the load, and the running digest against the loaded registry.
Do not compare an archive digest blindly to a registry digest or accept a tag
alone. Capture every loaded image (seven with the Open WebUI pair).
Implemented, as one chain bound to the signed MANIFEST:

1. `pack.sh` records `<image>_config_digest` for every bundled image (seven with the Open WebUI pair) next to the
   archive `<image>_digest`, both read from the verified OCI layout. `load.sh`
   re-reads every archive the same way and refuses one whose blobs, digest or
   config differ (before any push), then reads each pushed tag back and requires
   the packed config digest and layer count; it prints `ref@registry-manifest-digest`.
2. `deploy.sh` (every entry path: after `load`, `pipeline.sh --skip-load`,
   standalone `airgap:deploy`) and `ingest.sh` read the registry tag back
   **before any cluster change** and require a single-image manifest with the
   packed config digest. Missing tag, swapped tag, manifest list, or a MANIFEST
   without `<image>_config_digest` (older bundle: repack) stop with a fixed
   message and no mutation. The check shares `load.sh`'s read-back options
   (`SKOPEO_ARGS` access options, `INSECURE_REGISTRY`) and needs `skopeo` and
   `python3`. `image_manifest.py` owns config-digest and layer structure parsing
   for pack/load/deploy/ingest; load additionally binds the archive manifest
   checksum and compares layer counts across serialization.
3. OpenObserve and otelcol stay tag-referenced and, like Qdrant (step 4), are compared with
   the running pods. The agent, ingest, Open WebUI and proxy images are then rendered
   as `repository@sha256:<registry manifest digest>` (`IMAGE_DIGEST_<ROLE>` →
   `map_values.py` → `images.<name>.digest`; the chart keeps the SHA tag only as
   the informational release identity). The digest only ever comes from this
   verification, never from the caller's environment.
4. The vendored Qdrant chart cannot render a digest (it appends
   `-unprivileged` to the tag and semver-compares the tag), and vendored-tree
   edits are not allowed. It stays tag-referenced; its verified digest is
   compared with the running pods instead. After rollout, `check_pod_images.py`
   binds each role to the named release Deployment/StatefulSet and container,
   using controller UIDs, selectors, the current Deployment ReplicaSet revision
   or StatefulSet update revision. It requires every desired replica's regular
   and applicable init-container repository and `imageID`, including completed
   init containers; unrelated Jobs, terminating old Pods and Pods that have ended (evicted,
   completed) cannot supply or invalidate this evidence. The deployer needs namespace-scoped list access to
   Deployments, StatefulSets, ReplicaSets and Pods. Missing workload/controller/status, a wrong
   repository, digest or replica count fails the deploy
   before the legacy-resource cleanup. Residual: between the read-back and the
   Qdrant pod pull, a tag could still move; the post-rollout check detects it
   after pods started, it cannot prevent it.
5. Dry-run and runs without a reachable packed MANIFEST (connected
   development) keep tag-only references and print a notice; they are not
   release-verified.
6. `prove.sh` repeats steps 2 and 4 after the deploy, read-only, for every enabled
   role and the ingest image, and refuses to run them without a packed MANIFEST
   ([prove](#prove)).

Not covered: signature/provenance of images beyond the signed MANIFEST, and any
registry-side tag immutability (a platform control).

<a id="deployment-policy"></a>
## Deployment maintenance policy

Hard boundaries from the root guide remain binding. CPython is 3.14 GIL;
Qdrant server and chart track 1.19.2 (client 1.19.0; server and client agree on major.minor, the chart matches the server; maintainer, 2026-10-23) and the unprivileged image. The connected
main factory is the only product image builder. App references use one exact
`ghcr.io/<owner-lowercase>/rosetta-{ingest,agent}:<full-git-sha>` across tag,
push, render, pack and load (retag local `rosetta/*` images before push).
Never short SHAs, latest product tags, `helm repo add` or builds in the gap.
Tests explicitly supply pending/recorded Open WebUI pins; do not assume the
production pin is pending. Lockfile/pin bumps are dedicated changes; refresh wheelhouse/BM25 on CPython 3.14
and rebuild connected images. Do not add unused dependencies or unpublished
extras such as `types-httpx2`; LiteLLM remains outside product dependencies.

The platform owns production models/gateway/Splunk/GPU operators. Local model
and gateway launchers stay out of product images/Helm/air-gap paths. The sole
LiteLLM import exception is `scripts/gateway/strict_finish.py` inside the pinned
local/CI gateway image: observe upstream finish, close the stream, fail closed
when state is unavailable, retain clean-EOF fault checks on pin bumps. Production
protection remains the platform's responsibility.

Preserve separate CI/prod Qdrant values and sizing. CI synthetic hash jobs never become
prod ingest; production has no EMBED_MODE key, RWO block data/work storage,
read-only caller corpus and three agent replicas. Every data claim the chart keeps
(`helm.sh/resource-policy: keep`) also carries
`argocd.argoproj.io/sync-options: Prune=false,Delete=false`: Argo CD honours the keep
policy when an Application is deleted, not when a sync prunes
([ADR-0016](adr/0016-argo-cd-pinned-to-signed-release.md) D3); and
`argocd.argoproj.io/compare-options: IgnoreExtraneous`, so a kept claim whose feature is off
does not hold the Application OutOfSync. The evaluation claim is also out of the health check
(`argocd.argoproj.io/ignore-healthcheck: "true"`): on a class that binds at first use it stays
Pending until the first night. Without Argo CD nothing reads them. Qdrant chart IDs are explicitly
null; OpenObserve uses project-assigned IDs and `Recreate` for its single local-mode writer.
Agent and ingest image roots (source and baked BM25 snapshot included) are
read-only; only `/tmp` and ingest's existing `/work` mount accept writes.
The embedding runtime's usage telemetry is forced off: importing `rosetta`
sets `ORT_DISABLE_TELEMETRY=1` (`src/rosetta/__init__.py`) before onnxruntime
can load, whatever the environment says, so no agent, ingest or tool process writes
its device id or usage-event queue and none is sent. That holds for every process
that imports the package first (`python -m`, the console script, the scripts that
import it); a package module started by its file path is not covered, and nothing
in the repository starts one that way.
Never repair admission with `anyuid`. Verify an old trace survives replacement.

The agent's unauthenticated HTTP port is namespace-scoped by default through
the chart's ingress NetworkPolicy (rules, escape hatches and site-gated proof:
[compatibility decisions](#agent-networkpolicy)).
Never replace it with a Qdrant or agent Route, `anyuid` or a cluster-scoped
grant; a site that cannot use it sets `AGENT_NETWORK_POLICY=false` and records
its own restriction.

Keep placeholders in git, render fails closed on leftover tokens, quote scalar
environment values, and wire PULL_SECRET to Qdrant **and** agent/ingest. Deploy
and ingest arguments reject unknown flags before operations. Snapshot administration
runs in a temporary maintenance Job using the ingest image, the write-key Secret and the
pod label `app: ingest` ([Qdrant policy](#qdrant-networkpolicy)); serving remains read-only. The Argo CD pilot restore
([ADR-0016](adr/0016-argo-cd-pinned-to-signed-release.md) D10,
proposed) uploads from the bastion through a port-forward instead, with
this Job as the fallback. Jobs are deleted before re-apply because they are
immutable. TLS bundles retain every required trust root and mount only into the
application containers; missing ConfigMap/key fails closed. Gateway secrets use
per-leg Secret references, never plaintext keys in airgap.env.

Install/bootstrap, pipeline, migration and recovery recipes stay in their existing
owners: [install](install_and_ops.md), [ingest](ingest.md#publication-contract),
[local recovery](local-real-corpus.md), [release gate](release-verification.md).
Qdrant 1.19 snapshot file URIs must be under the configured snapshot directory;
require completed recovery, provenance/count/dimension and vector compatibility
before an alias. Never mix synthetic cleanup with preserved real-corpus resources.
Transfer the identical tested bundle; missing/failed release-gate checks block
promotion. Sizing-only overrides do not establish SCC, residency or distributed HA.

The air-gapped GitLab is a downstream fork ([ADR-0009](adr/0009-gap-fork.md)).
Production deploys only a verified signed release: outside dry-run, validate,
load, deploy and ingest refuse any other checkout (the
[executing-checkout guard](#4-signing-and-provenance), F1). Its connected
opt-out (`AIRGAP_UNVERIFIED_CHECKOUT=1`, accepted only with `CI_REHEARSAL=1`)
is never used in the air gap. The dev
workspace image is built only by the connected factory and reaches the site in
the separate signed dev kit, never in the release bundle
([image role](#quay-image-roles); kit licence check:
[licensing: dev kit](licensing.md#dev-kit)).
The bastion, dev and runner-job pods run that image from
[`deploy/workspace/`](../deploy/workspace/contract.json), and the
[isolation proof](#workspace-isolation-proof) records their
isolation. Gap releases follow the
[gap release runbook](runbooks/gap-release.md) and build nothing: every base
image layer is reused byte for byte, except that `scripts/gap/image_layers.py`
rewrites whichever of the `src/` and image-bound `scripts/` layers the tagged
commit changed, from that commit's git objects, after rebuilding the base
release's two layers byte for byte
([layer replacement](runbooks/gap-release.md#layer-replacement), ADR-0009 §5).

<a id="trace-backend"></a>
## Trace and metrics backend: OpenObserve (ADR-0006)

OpenObserve OSS is the only bundled backend; Jaeger is gone from the chart (an approved
default change). With `tracing.enabled=true` and an empty `tracing.endpoint` the chart
renders a single-node Deployment (local mode, replicas 1, `Recreate`, RWO PVC
`openobserve-data`, `openobserve.storage.size` default 10Gi, kept on uninstall), a ClusterIP
Service on 5080 (no Route or Ingress) and a NetworkPolicy: no egress, and calls from this
namespace only (`AGENT_NETWORK_POLICY=false` lifts the second). The pod is restricted-v2
(non-root, no fixed IDs, drop ALL, seccomp RuntimeDefault, read-only root) and sets
`ZO_TELEMETRY=false`, `ZO_MODEL_PRICING_ENABLED=false`, `ZO_MMDB_DISABLE_DOWNLOAD=true`.
Egress is denied (DNS included) by the policy as well as by those settings; the policy needs an
enforcing CNI. The console is reached by port-forward only.

Settings (tracing off needs none of them):

- `images.openobserve` (`v1.2.0`) and `images.otelcol` (`0.160.0`): repository plus tag, like the
  other images; the digest pin lives in `images.txt` and is enforced at pack/load.
- `openobserve.runAsId` (operator key `OPENOBSERVE_RUN_AS_ID`, default unset): on plain Kubernetes such as the Kind lanes the image runs as root, so set one non-root id used as runAsUser/runAsGroup/fsGroup; leave unset on OpenShift, where restricted-v2 assigns the identity.
- `openobserve.retentionDays` (operator key `OPENOBSERVE_RETENTION_DAYS`, 3 to 3650, default 14): days traces and
  metrics are kept; older days are deleted for good ([retention](observability.md#openobserve-retention)). Set in the
  operator file or the environment; the task command line refuses it.
- `openobserve.credentialsSecretName` (default `openobserve-credentials`; an emptied name fails the
  render): the Secret must exist at deploy time (`deploy.sh` checks it) with keys
  `root-user-email`, `root-user-password`, `otlp-headers` (`Authorization=Basic <b64>`, read by the
  agent and ingest Job as `OTEL_EXPORTER_OTLP_HEADERS`) and `metrics-auth` (`Basic <b64>`, read by
  the collector). No credential value is in values or the ConfigMap. `deploy.sh` refuses a weak password before any mutation (`E_OPENOBSERVE_WEAK_PASSWORD`, value never printed). OpenObserve refuses to start with a weak root password (measured on v1.1.2 and v1.2.0): `root-user-password` must be 8-128 characters with a lowercase letter, an uppercase letter, a digit and a special character.

After the rollout the deploy loads the dashboard "Model performance"; a failure there is one warning, never a
failed deploy ([dashboard](observability.md#model-performance-dashboard)).

`tracing.endpoint` set is the generic OTLP/HTTP escape hatch: the agent exports there, and no
OpenObserve or collector renders. Export stays fail-open.

**Metrics collector.** With `metrics.enabled=true` (and the bundled OpenObserve) the chart adds a
stateless `otelcol-contrib` Deployment (no PVC, nothing listens, same hardening). It scrapes
`/metrics` on port 8080 of every agent pod every 15s and forwards over OTLP/HTTP to
`http://openobserve:5080/api/default` with `Authorization` from `metrics-auth`.
It finds the pods with a name lookup every 15 s: the headless `Service/rag-agent-pods` answers with the
address of each one, so the collector needs no right on the Kubernetes API.
- **The feedback service** ([when it is on](#feedback-service)) is read too, every 60 s, for its purge counts (`service_instance_id="rag-feedback:8080"`). The
  collector's pod mounts key `service-token` of `FEEDBACK_SECRET` as a file and reads it at every scrape; the ConfigMap
  names only the path. A wrong token shows as `401 Unauthorized` in the collector's log.
- **One instance per pod.** Every series carries `service_instance_id="<pod address>:8080"`. Sum over it
  after `rate()`, never before: `sum by (outcome) (rate(rag_requests_total[5m]))`. Series stored by a release
  that scraped through `Service/rag-agent` carry `rag-agent:8080` and mix the pods; do not compare across that upgrade.
- **Rollout, another replica count.** A new pod is there within a minute, and one that is gone ends within about 30 s. A
  pod that finishes its last answers accepts no scrape, so its last counts are missing and the
  collector logs `Failed to scrape Prometheus endpoint` for it until it is gone. That is expected.
- **A pod that is not ready is scraped too** (`publishNotReadyAddresses`): while Qdrant is away no pod is
  ready, and that is when the failures count.
- Only the collector uses this Service. Callers use `rag-agent`, and a Route to either is
  refused before a deploy.
- The collector pod carries a checksum of its configuration, so a deploy that changes it replaces the pod.

`NetworkPolicy/otelcol-egress` allows only OpenObserve 5080, the agent 8080, the feedback service 8080 when it is on, and cluster DNS
(`openshift-dns`, `kube-system`), never the internet. `metrics.collector.enabled=false` skips it
(platform forwarding); `true` without metrics and the bundled backend fails the render.

**Disk-full headroom and the required site alert (S7).** A full `openobserve-data` volume makes
OpenObserve acknowledge writes (HTTP 200) while silently dropping records (400 acknowledged, 159
stored on v1.1.2). The product has no in-app signal for it: `zo_node_disk_usage` measures the
node root filesystem, not the data volume, and `ZO_DISK_CIRCUIT_BREAKER_ENABLED` refused nothing in
the v1.1.2 test (ADR-0006). Two controls are therefore required, and the chart ships no
PrometheusRule (it would depend on user-workload monitoring, which ADR-0006 replaces).
- **Headroom.** The retention budget is about 90 bytes per span: 14 days at the ADR-0002 bound is
  about 0.6 GB (6% of the 10Gi default; 30% with a 5x margin for less repetitive real spans).
  Keep `openobserve.storage.size` so the budget stays at or below 30% of the volume; re-measure on
  the site and grow the PVC before the budget passes that.
  Metrics come on top: for three agent pods of about 1,250 series each, 14 days took 0.2 GB with nearly idle counters and
  0.8 GB with every series changing at every scrape (2 to 8% of 10Gi; computed from two hours of synthetic
  scrapes on v1.2.0, 0.6 and 2.6 bytes per value). One pod took 0.04 and 0.2 GB. It grows with the number
  of pods; the new instance names after a rollout took no extra space.
- **Alert (site-owned).** Alert on the platform's kubelet volume metrics for PVC `openobserve-data`:
  `kubelet_volume_stats_used_bytes / kubelet_volume_stats_capacity_bytes` above 0.70 (the margin
  between the 30% budget and a full volume), routed to the site's on-call destination. This is a
  required item on the site-check list below the ADR-0006 open checks.

<a id="openobserve-going-back"></a>
**Going back from v1.2.0.** The first start of v1.2.0 upgrades `openobserve-data` for good, and v1.1.2 then exits at every
start on it. The release before would deploy the agent and then fail at the wait for `deploy/openobserve`, before Open WebUI
and the image check. Before you deploy that release, stop OpenObserve and give it a volume it can read:
- **Without the history** (traces and metrics only; nothing else is on this volume): `oc scale deploy/openobserve
  --replicas=0`, wait until its pod is gone, `oc delete pvc openobserve-data`, then `airgap:deploy` from the earlier
  release, which creates an empty volume.
- **With the history up to the upgrade:** possible only from a [copy](#openobserve-copy) (or a snapshot) of `openobserve-data`
  taken before the upgrade with OpenObserve scaled to 0. Put it back with the restore block there, then deploy.

<a id="openobserve-copy"></a>
**Copy the volume before the upgrade** (optional; only to keep traces and metrics for a way back). Run it on the bastion in the
running release's workspace, right before the new release's `airgap:deploy`. The pod uses the agent image, which has Python but no
`tar`. While OpenObserve is down the agent answers as usual, and the traces and metrics of that time are lost.
**There is a copy only if the last line is `COPY OK`.** Any failed step, and a copy that is empty, cut short or different from
the volume, ends with `STOP`, and no `openobserve-data.tar` is written.

```sh
( set -eu; umask 077
trap '[ $? -eq 0 ] || echo "STOP: this run made NO usable copy of openobserve-data. Do not deploy the new release yet." >&2' EXIT
[ ! -e openobserve-data.tar ] || { echo "openobserve-data.tar exists already: move it and openobserve-data.list away together first" >&2; exit 1; }
OO_IMG=$(oc -n "$NAMESPACE" get deploy rag-agent -o jsonpath='{.spec.template.spec.containers[0].image}')
OO_PULL=$(oc -n "$NAMESPACE" get deploy rag-agent -o jsonpath='{.spec.template.spec.imagePullSecrets[0].name}')
[ -n "$OO_IMG" ] || { echo "the agent image name is empty" >&2; exit 1; }
OO_PULL_ITEM=
[ -z "$OO_PULL" ] || OO_PULL_ITEM="{name: \"$OO_PULL\"}"
cat > oo-copy.py <<'EOF'
import os, sys, tarfile
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
    for name in sorted(os.listdir("/data")):
        if name != "lost+found":  # root-only on block volumes
            tar.add("/data/" + name, name)
EOF
cat > oo-list.py <<'EOF'
# One line per folder and file (with its SHA-256), then the number of files: of the volume, or of the tar named on the command line.
import hashlib, os, sys, tarfile
def digest(stream):
    h = hashlib.sha256()
    while block := stream.read(1 << 20):
        h.update(block)
    return h.hexdigest()
def refuse(error):
    raise error
def volume():
    for top, dirs, files in os.walk("/data", onerror=refuse):
        dirs[:] = [d for d in dirs if os.path.join(top, d) != "/data/lost+found"]
        for name in dirs:
            yield "dir " + os.path.relpath(os.path.join(top, name), "/data")
        for name in files:
            with open(os.path.join(top, name), "rb") as f:
                yield digest(f) + " " + os.path.relpath(f.name, "/data")
def archive(path):
    with tarfile.open(path) as tar:
        for entry in tar:
            yield ("dir " if entry.isdir() else digest(tar.extractfile(entry)) + " ") + entry.name
lines = sorted(archive(sys.argv[1]) if len(sys.argv) > 1 else volume())
count = sum(not line.startswith("dir ") for line in lines)
if not count:
    sys.exit("no files found")
print(*lines, "files " + str(count), sep="\n")
EOF
cat > oo-restore.py <<'EOF'
import os, shutil, sys, tarfile
for entry in list(os.scandir("/data")):
    if entry.name != "lost+found":
        shutil.rmtree(entry.path) if entry.is_dir(follow_symlinks=False) else os.unlink(entry.path)
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as tar:
    tar.extractall("/data", filter="fully_trusted")
EOF
cat > oo-copy-pod.yaml <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: openobserve-copy
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  enableServiceLinks: false
  imagePullSecrets: [$OO_PULL_ITEM]
  securityContext: {runAsNonRoot: true, seccompProfile: {type: RuntimeDefault}}
  containers:
    - name: copy
      image: "$OO_IMG"
      command: ["sleep", "3600"]
      securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
      resources: {requests: {cpu: 50m, memory: 64Mi}, limits: {cpu: 500m, memory: 256Mi}}
      volumeMounts: [{name: data, mountPath: /data}]
  volumes:
    - name: data
      persistentVolumeClaim: {claimName: openobserve-data}
EOF
oc -n "$NAMESPACE" scale deploy/openobserve --replicas=0
oc -n "$NAMESPACE" wait --for=delete pod -l app=openobserve --timeout=180s
oc -n "$NAMESPACE" apply -f oo-copy-pod.yaml
oc -n "$NAMESPACE" wait --for=condition=Ready pod/openobserve-copy --timeout=180s
oc -n "$NAMESPACE" exec openobserve-copy -- python3 -I -c "$(cat oo-list.py)" > openobserve-data.list
oc -n "$NAMESPACE" exec openobserve-copy -- python3 -I -c "$(cat oo-copy.py)" > openobserve-data.part
python3 -I oo-list.py openobserve-data.part > openobserve-data.check
cmp openobserve-data.list openobserve-data.check
oc -n "$NAMESPACE" delete pod openobserve-copy --wait=true
mv openobserve-data.part openobserve-data.tar
echo "COPY OK: $(tail -n 1 openobserve-data.list), $(wc -c < openobserve-data.tar) bytes in openobserve-data.tar" )
```

- **After `STOP`:** `oc -n "$NAMESPACE" delete pod openobserve-copy --ignore-not-found`, then either run the block again or start
  OpenObserve with `oc -n "$NAMESPACE" scale deploy/openobserve --replicas=1`. After `COPY OK` the new release's deploy starts it; if it
  stays at 0/0, run the same scale command.
- The file is as large as the used part of the volume (check the bastion's disk first). It also holds OpenObserve's own accounts: keep
  it and `openobserve-data.list` at mode 0600, and delete them when no way back is planned.

**Restore**, in the same folder, before the earlier release's `airgap:deploy`. It checks the copy before it empties the volume, and the
volume afterwards. Deploy only after `RESTORE OK`; after `STOP`, delete the pod as above and repeat the block:

```sh
( set -eu; umask 077
trap '[ $? -eq 0 ] || echo "STOP: openobserve-data is NOT restored. Do not deploy the earlier release yet." >&2' EXIT
python3 -I oo-list.py openobserve-data.tar > openobserve-data.check
cmp openobserve-data.list openobserve-data.check
oc -n "$NAMESPACE" scale deploy/openobserve --replicas=0
oc -n "$NAMESPACE" wait --for=delete pod -l app=openobserve --timeout=180s
oc -n "$NAMESPACE" apply -f oo-copy-pod.yaml
oc -n "$NAMESPACE" wait --for=condition=Ready pod/openobserve-copy --timeout=180s
oc -n "$NAMESPACE" exec -i openobserve-copy -- python3 -I -c "$(cat oo-restore.py)" < openobserve-data.tar
oc -n "$NAMESPACE" exec openobserve-copy -- python3 -I -c "$(cat oo-list.py)" > openobserve-data.check
cmp openobserve-data.list openobserve-data.check
oc -n "$NAMESPACE" delete pod openobserve-copy --wait=true
echo "RESTORE OK: $(tail -n 1 openobserve-data.check)" )
```

<a id="openobserve-does-not-start"></a>
**When v1.2.0 does not start during the upgrade.** The deploy stops after 120 s with `rollout of deploy/openobserve did not succeed` and
prints the pods, the warnings and the last log lines. The release is applied by then and the agent is ready and answers; only traces
and metrics are lost while OpenObserve is down. The steps after that wait did not run (the other rollout waits, the running-image check,
the clean-up, the dashboard, the Open WebUI function and prompts), so **the deploy must be run again** once this is settled:
1. Look at the state: `oc -n "$NAMESPACE" get pods -l app=openobserve` and `oc -n "$NAMESPACE" describe pod -l app=openobserve`. If the
   pod has become ready in the meantime, run `airgap:deploy` again and you are done.
2. Correct what the log or the events name, then run `airgap:deploy` again: a full volume, a refused root password, an image that cannot
   be pulled, no pod at all with `exceeded quota` in `oc -n "$NAMESPACE" get events` (the namespace needs 2Gi of `limits.memory` for
   this pod), or `OOMKilled` (report that one with the log: the memory limit is not an operator key).
3. If it still does not start, choose one:
   - **Give up the history:** scale to 0, wait until the pod is gone, `oc -n "$NAMESPACE" delete pvc openobserve-data`, and run
     `airgap:deploy` again. It creates an empty volume.
   - **Finish the release without tracing:** set `OTEL_EXPORTER_OTLP_ENDPOINT=off` in `airgap.env` and run `airgap:deploy` again. This removes
     OpenObserve and its collector and keeps the claim, so you can remove the line later.
   - **Go back to the earlier release:** as above. The volume may already be upgraded, so restore the copy or start empty.

Both blocks ran as written in containers, with a stand-in for `oc`: v1.1.2 started on an empty volume and on the restored copy, and
failed, empty and cut-short reads ended with `STOP`. The cluster steps are not rehearsed.

<a id="docs-front-end"></a>
## Docs front end: Open WebUI (ADR-0007)

**Naming.** *Rosetta* is the project's one name
([ADR-0024](adr/0024-one-name-rosetta.md)): the Open WebUI model users pick, the Route host
(suggested example `rosetta.apps.<cluster-domain>`, a placeholder), the AD FS client name, the
user docs, the Python package, the chart, the images and the operations CLI. Identifiers stored or read
outside one release keep their former names, among them the Pipe (Function) ID
`mainframe_rag_docs`, the Helm release name, the namespace default and the bundle file name;
ADR-0024 lists each with its reason. Open WebUI's own
branding stays unmodified (ADR-0007 L1).

Open WebUI is the main docs platform and is **on by default**
(ADR-0008), the only front end: there is no UI fallback (ADR-0018). It is a front end for the docs corpus and a
client of the agent: its only models are the repository docs Pipe's three answer levels
over `/v1/chat` ([answer levels](#owui-answer-levels)). It
holds no gateway key and no model connection (unless a team tool is enabled:
[Splunk gateway](#splunk-gateway-deploy), [GitLab gateway](#gitlab-gateway-deploy)), and it does no retrieval of its own. The image pin
is recorded in `images.txt`; the 2026-10-24 Kind trials are interim and partial
(runs 1-2 of the Kind qualification, not a clean pass; open residuals are listed
in the trial records), and every pin import re-runs the ADR-0007 conditions
(ADR-0008 item 2). The environment variable
names, uvicorn TLS arguments, Functions API used by the Pipe installer and chat table layout
used by the purge are those of the pinned v0.13.4 build (re-read for that pin; the tables the purge
reads did not change from v0.12.3). The `openwebui` container also sets `ORT_DISABLE_TELEMETRY=1`,
unconditionally: it is onnxruntime's opt-out from usage telemetry, set because the image carries its
own Python packages and whether its onnxruntime loads, and at which version, has not been inspected
(the init container and the purge sidecar on that image run repository scripts that import neither).

**Enabling it at a site (default).** A site that does nothing gets Open WebUI, so the deploy
refuses until the site supplies every required input. Both layers refuse before any cluster change:

- `airgap.env` layer (`validate.sh`, `map_values.py`): refuses with one fixed message that names the
  missing keys (never values), from `OPENWEBUI_SECRET`, `OPENWEBUI_HOST`,
  `OPENWEBUI_OIDC_PROVIDER_URL`, `OPENWEBUI_OIDC_CLIENT_ID`, `OPENWEBUI_OIDC_ALLOWED_ROLES`,
  `OPENWEBUI_OIDC_ADMIN_ROLES`, `OPENWEBUI_IDP_EGRESS_CIDRS`, and
  names the opt-out `OPENWEBUI_ENABLED=false`. `ROUTE_DESTINATION_CA_FILE` is not an operator input on
  the live path (deploy fetches the service CA); only a dry-run render of the Route needs it.
- Chart layer (direct `helm template/upgrade`): the same eight inputs as chart values
  (`openwebui.secretName`, `host`, `oidc.providerUrl`, `oidc.clientId`, `oidc.allowedRoles`,
  `oidc.adminRoles`, `idpEgress.cidrs`, `route.destinationCA`); the render fails with a fixed message
  naming the missing values and `--set openwebui.enabled=false`. The schema also refuses an absent or null `oidc.groupClaim`, `oidc.rolesClaim` and `idpEgress.port`
  (a null port would otherwise render an egress rule open to all TCP ports). A half-configured Open WebUI is
  never rendered, and there is no placeholder host or local-login fallback.
- Opt out: `OPENWEBUI_ENABLED=false` in `airgap.env` (the mapper writes `openwebui.enabled: false`)
  or `--set openwebui.enabled=false`. The opt-out render is byte-identical to a chart without Open
  WebUI (tested).
- Test inputs: `charts/rosetta/ci/openwebui-site-values.yaml` holds obviously fake values
  (`example.invalid`, TEST-NET CIDR) for lint and render tests, `artifacts:app-helm-*` and the
  `airgap:dryrun` stand-ins (with `openwebui-route-ca.pem` as the route CA). Never use them at a site.

<a id="openwebui-automations-off"></a>
**Scheduled prompts and the calendar are off.** `ENABLE_AUTOMATIONS=false` and `ENABLE_CALENDAR=false` are fixed in the
chart; v0.13.4 turns both on by default. With automations on, its scheduler sends a stored prompt to a model with
nobody there, as the prompt's owner and with the groups of their last sign-in, and the 30-day purge knows none of the
tables that automations and calendars fill ([ADR-0007](adr/0007-open-webui-docs-front-end.md) V2 and S2,
[ADR-0010](adr/0010-team-tools-on-open-webui.md) TD8). Before, only the proxy's allow-list kept both
from being used through the UI. Off, the scheduler claims no automation and sends no calendar alert, both APIs answer 403,
the UI does not show them and no model is given their tools.

**Upgrade: scheduled prompts that exist stop.** They stop without a notice to their owner, and nothing is deleted: the rows
stay on the claim. With this chart they could only be made in a chat with a Team model whose Builtin Tools are on: scheduled
prompts by an admin, calendar events by any user. This reads whether there are any, before or after the upgrade. It changes
nothing and prints how many each owner has, by e-mail address:

```sh
oc -n "$NAMESPACE" exec deploy/rag-openwebui -c chat-purge -- python3 -I -c '
import sqlite3
db = sqlite3.connect("file:/app/backend/data/webui.db?mode=ro", uri=True)
for what, rows in (("scheduled prompts", "automation WHERE is_active"), ("calendar events", "calendar_event WHERE NOT is_cancelled")):
    print(what + ":", db.execute("SELECT (SELECT email FROM user WHERE id = user_id), count(*) FROM " + rows + " GROUP BY user_id").fetchall() or "none")'
```

There is no key for it. To keep them at a site, run
`oc -n "$NAMESPACE" set env deploy/rag-openwebui -c openwebui ENABLE_AUTOMATIONS=true ENABLE_CALENDAR=true` after each
`airgap:deploy`, which sets both to `false` again; the pod restarts, and a prompt that came due meanwhile runs once at once.
Such a site departs from ADR-0007 V2 and S2 as described above.

<a id="openwebui-shutdown"></a>
**How the Open WebUI pod stops.** Open WebUI writes an answer in a task that its own stop does not wait for: with SIGTERM
alone the answer is cut. So the `openwebui` container has a preStop hook (`wait_answers.py`), which waits while the pod
has a connection open that it made itself (to the agent, or to a gateway for a Team model) and for 5 s after the last one.
Its limit is the longest turn (the larger of `requestDeadlineSeconds` (with 0, `route.timeoutSeconds`) and
`TOOL_RESEARCH_DEADLINE_S`) plus 5 s; the pod's grace period is that turn plus 30 s. No key is needed: it follows the
deadlines.

- With no answer being written a stop takes about 7 s. With one it takes as long as the answer, at most 300 s as shipped.
- There is one pod, and the new one starts after the old one has ended, so during that wait nobody can open Open WebUI.
  `airgap:deploy` waits that much longer for the rollout and says so in one line with the longest wait, "Open WebUI: waiting
  for the old pod to end, at most 300 s: it may be finishing answers. Nobody can log in until the new pod is ready."
- The longest turn does not include a [chat summary](agent.md#chat-auto-compact), which an ordinary answer may be followed
  by for as long again. A stop that reaches its limit then loses the summary alone: the answer is complete and stored, and
  the summary is due again after the next one.
- The deploy that brings this in still stops the old pod in the old way (30 s, no hook).
- To stop at once and lose the answers being written: `oc -n "$NAMESPACE" delete pod -l app=rag-openwebui --grace-period=1`.

**Upgrade consequence for existing sites.** A site upgrading from a release that predates this
default and whose `airgap.env` has no `OPENWEBUI_*` keys fails validation at the next
`airgap:validate`/`airgap:deploy`, before any cluster change, and keeps running the previous
release. Either supply the inputs and the Secret (procedure below) or set `OPENWEBUI_ENABLED=false`
to keep today's render unchanged. Scripts and CI that call `map_values.py` or `helm template`
directly need the same choice. The image pin must also be recorded and bundled (step 1 below) before
an enabled deploy can pass.

**What `OPENWEBUI_ENABLED=true` (`openwebui.enabled`) renders.** With it off, the render is
byte-identical to a release without it (tested). The chart owns the objects and their
hardening (`Deployment/rag-openwebui` with the chat-purge sidecar, `Service`, reencrypt
`Route`, `NetworkPolicy/rag-openwebui`, the Pipe ConfigMap, the optional IdP CA
ConfigMap); [ADR-0007](adr/0007-open-webui-docs-front-end.md) owns every condition those
objects must satisfy, and [openwebui-dev.md#gate-map](openwebui-dev.md#gate-map) maps each
gate to its proof. Two site-facing consequences: the ingress NetworkPolicy is the
zero-egress control (it needs an enforcing CNI, and the site provides that evidence), and
the Route-exposure preflight refuses any other Route in front of `rag-openwebui` whether
the front end is on or off.

IdP CA (optional, `OPENWEBUI_IDP_CA_FILE` / `openwebui.oidc.caBundle`): when the IdP's
TLS certificate comes from an enterprise CA (usual for AD FS), the PEM becomes
`ConfigMap/rag-openwebui-idp-ca` and a `ca-trust` init step mounts one combined bundle via
`SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` for sign-in and token refresh; a changed CA rolls
the pod. Without it, sign-in fails at the server-side discovery call; a public-CA IdP needs
nothing. Mapping, the chart render and the init step each refuse an unreadable, blank,
non-certificate or corrupted bundle with fixed text without printing the value, so a bad
bundle cannot yield a Ready pod whose sign-ins fail. Token exchange stays disabled
(`ENABLE_OAUTH_TOKEN_EXCHANGE=false`), and so does the ID-token cookie
(`ENABLE_OAUTH_ID_TOKEN_COOKIE=false`, [below](#adfs-ldap-only-rule-form)). With the Splunk
or GitLab gateway on and `GATEWAY_CA_CONFIGMAP` set, Open WebUI trusts that bundle instead:
the IdP CA goes into it, and `OPENWEBUI_IDP_CA_FILE` left set makes the render refuse.

**What the identity team registers.** One confidential OIDC client on the organisation's IdP
(AD FS, or Keycloak in front of it):
- Redirect URI: `https://<OPENWEBUI_HOST>/oauth/oidc/callback`. Scopes: `OPENWEBUI_OIDC_SCOPES`,
  default `openid email profile groups offline_access` (the IdP must permit every scope; for
  `offline_access` or its refresh-token equivalent: without a refresh token Open WebUI deletes the
  session near token expiry and can fall back to an older session's token, per the Kind trial).
  Client authentication by client secret.
- The **ID token** must carry the e-mail claim (`OPENWEBUI_OIDC_EMAIL_CLAIM`, default `email`),
  the group claim (`OPENWEBUI_OIDC_GROUP_CLAIM`, default `groups`) and the roles claim
  (`OPENWEBUI_OIDC_ROLES_CLAIM`, default `roles`). Open WebUI v0.13.4 reads them from the ID
  token. It calls userinfo only when the e-mail or username claim (`OPENWEBUI_OIDC_USERNAME_CLAIM`,
  default `name`) is missing there, and userinfo wins on a conflict. AD FS userinfo returns only
  `sub`, so AD FS issues these claims through issuance rules (below).
- Group values must be **names, not SIDs** (AD FS "Token-Groups - Unqualified Names"; in Keycloak,
  a group-membership mapper with full group path off). Groups are re-synced on every login.
- Roles claim values: `OPENWEBUI_OIDC_ALLOWED_ROLES` lists the roles whose holders become Open
  WebUI users (all employees in the pilot). `OPENWEBUI_OIDC_ADMIN_ROLES` lists the roles of the
  named owners who are Open WebUI admins. Admins can still read chats through the database or a
  Function (ADR-0007 S3), so keep that group small.
- The roles claim must be in **every** ID token. The IdP issues the baseline value `signed-in`
  to every user it authenticates, plus the group roles. Open WebUI v0.13.4 recomputes the role
  at every sign-in only when the claim is present: if the claim is missing, an existing user
  keeps the stored role, so a removed admin stays admin. Neither role list may contain
  `signed-in` or `*`; validate and the chart refuse both. An IdP that cannot issue a constant
  value uses the group claim as the roles claim instead (AD FS variant
  [below](#adfs-ldap-only-rule-form)).
- The team hands over: the discovery URL (`https://<idp>/.well-known/openid-configuration`), the
  client id, the client secret (it goes into the Secret, never `airgap.env`), and the IdP's IPv4
  CIDRs and port for the egress policy. If an enterprise CA issued the IdP's TLS certificate, they
  also hand over that CA's PEM certificate(s) for `OPENWEBUI_IDP_CA_FILE`.

**Register Open WebUI with AD FS.** AD FS 2016 or later. Placeholders: `<adfs-host>` is the
federation service host and `<host>` is `OPENWEBUI_HOST`. Statements marked *(confirm on the test
client)* are AD FS behaviour that could not be checked from a source here. The Open WebUI
statements come from the v0.13.4 source in the pinned image.
1. **Client.** Create an application group with a server application, which is a confidential
   client authenticated by a generated shared secret. Add a Web API whose identifier is the
   client id, so it can carry the scopes and rules below *(confirm on the test client)*. A
   suggested names are `rosetta` (production) and `rosetta-test` (test client); they are only suggestions. The redirect URI is exactly
   `https://<host>/oauth/oidc/callback`. The client id goes into `OPENWEBUI_OIDC_CLIENT_ID`, and
   the secret goes into the Secret as `oidc-client-secret`.
2. **Scopes.** Permit `openid`, `profile`, `email` and `allatclaims`, and set
   `OPENWEBUI_OIDC_SCOPES=openid profile email allatclaims`. AD FS puts the claims from
   issuance rules into the access token. They reach the ID token, which Open WebUI reads, only
   when `allatclaims` is requested *(confirm on the test client)*. Leave out `groups`, which is
   not an AD FS scope. Add `offline_access` only if AD FS accepts it for this client and returns a
   refresh token (see above) *(confirm on the test client)*.
3. **Claim rules** on the Web API. Each outgoing claim type is the plain name Open WebUI reads.
   AD FS then emits that name as the JWT claim name *(confirm on the test client)*.
   - E-mail: Open WebUI refuses a sign-in without the e-mail claim (HTTP 400). It reads one
     top-level claim, lowercases it and does not check its format. AD FS emits no `email` claim
     without a rule *(confirm on the test client)*. The usual choice is the UPN: map the LDAP
     attribute User-Principal-Name to `upn` and set `OPENWEBUI_OIDC_EMAIL_CLAIM=upn`.
   - Name: map Display-Name to `name`, the default `OPENWEBUI_OIDC_USERNAME_CLAIM`. When the name
     is missing, Open WebUI uses the e-mail as the display name and also calls userinfo.
   - Groups: map Token-Groups - Unqualified Names to the claim named in
     `OPENWEBUI_OIDC_GROUP_CLAIM` (`groups`). These are names, not SIDs. Several values arrive as
     a list. A single string value is split on `;`.
   - Roles, baseline first. Add a custom rule that issues the baseline to every authenticated
     user: `=> issue(Type = "roles", Value = "signed-in");`. Its `Type` is the
     `OPENWEBUI_OIDC_ROLES_CLAIM` name. Then add one "Send Group Membership as a Claim" rule per
     AD group, with the same outgoing type and a value listed in `OPENWEBUI_OIDC_ALLOWED_ROLES`
     (for example `docs-user`) or in `OPENWEBUI_OIDC_ADMIN_ROLES` (for example `docs-admin`).
     Several values arrive as a list. A single string is split on `,`. *(Confirm on the test
     client that the custom rule's type is emitted as `roles` in the ID token.)*
   - **What happens at each sign-in.** Open WebUI v0.13.4 recomputes the role from the claim at
     every sign-in (`utils/oauth.py` `get_user_role`, called from the callback for an existing
     user). The cases are pinned by a test in the pinned image:
     - An admin role is present: the user becomes `admin`.
     - Otherwise an allowed role is present: the user becomes `user`, so a removed admin is
       demoted.
     - Only `signed-in` is present: sign-in is refused. Open WebUI raises 403 internally and the
       callback answers with a redirect to `/auth?error=...` and no session cookie
       (`utils/oauth.py` `handle_callback`), so the browser shows an error on the sign-in page.
     - No claim at all: an existing user keeps the stored role, and a new user is `pending`.
       The baseline rule exists to prevent this case.
   - **Revocation window.** The IdP change takes effect at the next sign-in. A session that is
     already open stays valid until it expires (`JWT_EXPIRES_IN`, 8 hours). v0.13.x also has
     renewable refresh-token sessions (`/api/v1/auths/sessions`, 90 days by default) that the IdP
     never re-checks; the proxy refuses that API and the chart pins `SESSION_EXPIRES_IN=8h`,
     so the 8-hour bound holds. An admin can end every session of an account at once
     (Admin > Users, edit the user, "Sign out all devices": `POST /api/v1/users/{id}/sessions/revoke`;
     the user's API keys stay active); v0.13.4 stores that revocation in the database
     (`auth.session_stamp`, checked on every session token), so it works without Redis
     *(source reading at v0.13.4, not yet exercised live)*. A refused sign-in
     does not change the stored role. That user's API keys therefore keep their old role until
     the next successful sign-in, or with no time limit for someone who never signs in again.
     To remove an admin at once, also demote or delete the account in the Open WebUI admin UI.
     That takes effect on the next request, because the role is read from the database on each
     request. If the account owns the installer's admin API key, rotate the key.
<a id="adfs-ldap-only-rule-form"></a>
**Variant: a self-service rule form that offers only LDAP-attribute rules.** Some AD FS
deployments give the application owner a form with fixed LDAP attribute queries only: no custom
rules and no group-to-constant-value rules. The `signed-in` baseline and the role-value rules of
step 3 then cannot be issued. Steps 1, 2 and 4 to 6 are unchanged; step 3 becomes:
- **Rules.** User-Principal-Name to `upn` and Display-Name to `name`, as in step 3. For groups,
  use the **domain-qualified** group-membership query (`tokenGroups(domainQualifiedName)`,
  values `DOMAIN\group`).
- **Settings.** `OPENWEBUI_OIDC_ROLES_CLAIM` equals `OPENWEBUI_OIDC_GROUP_CLAIM`: the group claim
  is the roles claim. `OPENWEBUI_OIDC_ALLOWED_ROLES` and `OPENWEBUI_OIDC_ADMIN_ROLES` are
  domain-qualified AD group names. Single-quote each list in `airgap.env`, for example
  `OPENWEBUI_OIDC_ADMIN_ROLES='DOMAIN\docs-admins'`. A backslash outside single
  quotes is refused (fixed message, value not shown). Names are comma-separated with no spaces. Open WebUI
  v0.13.4 compares them exactly and case-sensitively with the claim values (`utils/oauth.py`
  `get_user_role`; the configured names are trimmed, the claim values are not), so copy the case
  the token carries.
- **Why domain-qualified.** Group membership spans the forest and its trusts. A bare name such as
  `docs-admins` also matches a same-named group in any other domain whose users can sign in
  through this AD FS: that fails open, as a silent admin grant, and admins can read chats. A
  lost backslash fails closed: `DOMAIN\docs-admins` becomes `DOMAINdocs-admins`, which matches
  nobody. Bare names (the unqualified query) are an exception for a forest with one domain and
  no trusts, which the identity team must confirm in writing.
- **Revocation.** Token-Groups always includes the user's primary group (Domain Users), so the
  claim is present in every token. A user in neither docs group carries only values that match
  no configured role and is refused (redirected to `/auth?error=...` without a session), so the
  guarantee above still holds without a
  baseline. The chart's refusal of `*` and `signed-in` stays. A group literally named `*` cannot
  be configured, and a claim value `*` matches nothing (only a configured `*` is a wildcard).
- <a id="user-group-names"></a>**Groups that permit something** ([user groups](agent.md#user-groups)), in
  either form of the claim rules:
  - *Names.* A group name in the operator's configuration is compared exactly with the group's name in
    Open WebUI, which must be the claim's value. Use domain-qualified names where the forest has several
    domains or a trust, for the reason above. A name with a backslash is single-quoted in `airgap.env`.
  - *Condition.* The identity provider must always send at least one group value. A sign-in with a
    missing or empty group claim succeeds for a returning user and keeps every stored group, also those
    the person has lost (run on the pinned image). Token-Groups meets the condition through the
    primary group, in both forms above. Another identity provider needs a rule that adds a constant value.
  - *Prove it at the site* before the first group permits anything: put a test account in the group at the
    identity provider, sign in, and see the group on the account in Admin > Users. Remove the account
    from that group at the identity provider, sign out and in again, and see that Open WebUI no longer
    lists it. Repeat after every change of the claim rules.
  - *Cut access at once.* Remove the person from the group at the identity provider first, or the next
    sign-in adds it back. Then an admin removes them from the group in Open WebUI, which applies to their
    next question, and ends their sessions ("Sign out all devices").
- **Token size.** Every group of the user is in the ID token. By default Open WebUI v0.13.4
  also sets the raw ID token as the `oauth_id_token` browser cookie on the sign-in callback
  (`utils/oauth.py` `handle_callback`). The pod's allow-list proxy reads that response header into
  nginx's default `proxy_buffer_size` of one 4 KiB page, so a large token failed the sign-in with
  HTTP 502 (measured on the pinned nginx image and the chart's config). Nothing reads the cookie
  back, so the chart sets `ENABLE_OAUTH_ID_TOKEN_COOKIE=false`. The callback
  headers are then about 800 bytes whatever the token size, and Open WebUI keeps the token in its
  database (`models/oauth_sessions.py`). One step still carries the whole token: sign-out (below)
  puts it in the IdP logout URL. AD FS runs on Windows http.sys, which by default limits the
  request line and headers to 16384 bytes (Microsoft's http.sys registry documentation; not
  verified here). The claims check warns above 8000 bytes; above that, confirm sign-out on the
  test client. No size remedy is needed for sign-in. If sign-out to the IdP fails for a very
  large token, the Rosetta session is already gone: the sign-out response deletes its cookies
  before the redirect. Do not shrink the group claim: in this form the shorter queries either
  give bare names (fail open, above) or drop the primary group, and so lose the claim that
  revocation relies on.
- **Sign-out.** Open WebUI v0.13.4 (`routers/auths.py` `signout`) deletes its session cookies and,
  for an OIDC session, sends the browser to the IdP's `end_session_endpoint` from discovery with
  `id_token_hint` taken from the server-side OAuth session (not from a cookie). Whether AD FS then
  ends its own SSO session is AD FS behaviour *(confirm on the test client)*. The chart has no
  Redis, and v0.13.4 revokes a single session token only through Redis (`utils/auth.py`
  `invalidate_token`); its database revocation covers only refresh-token sessions, which the
  browser sign-in does not create and the proxy refuses. Sign-out therefore removes the browser's
  Rosetta session, but a copied session token stays valid until it expires (8 hours) unless an
  admin revokes the account's sessions (Revocation window, above).
- **Logs.** A refused sign-in makes Open WebUI log a warning that lists the user's roles claim
  values, that is, all their group names (v0.13.4 `get_user_role`). This is identity metadata in
  the pod log, not chat content.
- **Check.** Run the [claims check](#adfs-claims-check) in role-list mode before deploying. In
  step 6, the refusal of the account in no docs group shows that the group claim arrives.

4. **CA.** If the enterprise CA issued the AD FS TLS certificate, export that CA (root and any
   intermediate) as PEM and set `OPENWEBUI_IDP_CA_FILE`. Without it, Open WebUI cannot reach the
   discovery URL. With a Team gateway on and `GATEWAY_CA_CONFIGMAP` set, add the CA to that
   bundle instead and leave `OPENWEBUI_IDP_CA_FILE` unset: the render refuses both
   ([Splunk gateway](#splunk-gateway-deploy)).
5. **Egress.** Set `OPENWEBUI_IDP_EGRESS_CIDRS` to the IPv4 addresses that `<adfs-host>` resolves
   to from the cluster, and `OPENWEBUI_IDP_EGRESS_PORT` (443). Open WebUI calls discovery, token,
   JWKS and, when needed, userinfo there.
6. **Verify.** First fetch
   `https://<adfs-host>/adfs/.well-known/openid-configuration` from the bastion (with
   `--cacert` set to the CA file). It must return JSON whose `scopes_supported` includes
   `allatclaims`. This URL is `OPENWEBUI_OIDC_PROVIDER_URL`. After deploy, sign in once with a
   test account that is in an allowed-role group and in one docs group. The account must appear
   in the Open WebUI admin user list with its UPN and the `user` role, not `pending`. It must also
   be a member of that group; the chart does not create groups from the claim, so create the
   group first. This shows that the ID token carried the e-mail, role and group claims. Then
   prove revocation: sign in with a test account that is in no role group. It must be refused
   (a redirect to `/auth?error=...` with no session cookie, shown as an error on the sign-in
   page). That shows the baseline claim arrives. Next, remove
   a test admin from the admin group, keeping it in the user group. At its next sign-in it must
   show the `user` role.

**Site procedure.**
1. On the connected side, build the derived image from `images/openwebui/Containerfile` (upstream
   slim digest plus one ownership layer), push it, and record its manifest digest in `images.txt`. Then pack and load: the bundle carries `openwebui-image.tar` only once the pin is
   recorded, and validate/deploy refuse `OPENWEBUI_ENABLED=true` while the pin is
   `sha256:PENDING` or does not match the chart and the bundle.
2. Create the Secret (`OPENWEBUI_SECRET`) with `webui-secret-key` (`openssl rand -hex 32`) and
   `oidc-client-secret`. Deploy checks that both keys are present before any mutation.
3. Set the `OPENWEBUI_*` keys in `airgap.env` (see `airgap.env.example`) and run
   `sh scripts/tools/run-task.sh airgap:deploy`. Deploy verifies the registry image
   and then the running pod's digest (`check_pod_images`, role `openwebui`), waits for the
   rollout (schema migrations at first start), and verifies the Route.
4. First admin: a member of an admin role signs in once, creates an API key in Open WebUI, and
   adds it to the Secret as `admin-api-key`. Re-run `airgap:deploy`. The pod does not roll when
   the Pipe ConfigMap changes, and the kubelet refreshes the mounted files about once a minute,
   so deploy first waits up to 180 s until the mounted Pipe, shared prompts (`prompts.json`) and
   both installers hash to this release's files. If they still differ, it installs nothing and fails: wait a minute, then
   re-run. If the files cannot be read in the pod at all (exec refused, pod not running), it
   fails with kubectl's error instead. A rollback to a release without this wait (2cd8f67d)
   can still end with the installer's `mounted docs Pipe does not match the repository file`
   refusal; re-run deploy after a minute. The installer then runs inside the pod with the key on stdin. It refuses a mounted Pipe whose sha256 differs from the
   repository file, sends the key only to the pod's own serving certificate, proves it is an
   admin key on the admin-only Function listing (a refused key, including a non-admin one,
   fails there and nothing is written), creates the Function when the listing lacks it (v0.13.4
   answers an absent Function with 401, so a 401 on the Function itself never decides) or
   updates it, reads it back by hash and activates it. Without the key, deploy prints
   `docs Pipe NOT installed`: a first install offers no model, and an upgrade goes on answering with the Pipe
   it had, whose chats may then be [missing from the feedback store](agent.md#temporary-chats).
   With ratings on (`openwebui.ratings.enabled`, which follows `feedback.enabled`
   when unset since the [default changes](#default-changes-1274); `airgap.env` `OPENWEBUI_RATINGS_ENABLED`) the same
   run also installs the hash-checked rating Action, active and global, and prints
   `rating Action installed`. Turned off again, the next run deletes it and prints `rating
   Action removed`. Explicit true requires the feedback store.
   Contract: [Open WebUI ratings](agent.md#openwebui-ratings).
5. Give all signed-in users read access to each Rosetta model (one per answer level, below) in
   the Open WebUI admin UI (the default visibility is an open Kind-trial item). Then sign in as an ordinary user and ask one
   question: citations show as source chips.

<a id="owui-answer-depth"></a><a id="owui-answer-levels"></a>
**Answer levels.** The model picker of Open WebUI holds three Rosetta entries, whatever is switched on and however many
models are served: Rosetta – Low, Rosetta – Medium and Rosetta – High ([ids and descriptions](#owui-model-rows)).
What a level means is the site's setting ([the `levels` block](#answer-levels)); what the agent does with it, live tools
included, is in the [agent contract](agent.md#answer-levels). The ids are those of the earlier depth entries, so grants and chats stay.
`DEFAULT_MODELS` (chart, fixed) selects Medium for new chats.

- **Grants.** Open WebUI shows a model only with its own read grant: grant all three to the docs group. Whoever had the
  three depth entries needs nothing. A user who was granted only an entry that is gone (research, tool research, State of
  play, a further model) sees **no** Rosetta model until the three are granted.
- **Names.** A new site sees these names at once. A site that comes from an earlier release changes them
  [once by hand](#owui-model-rows); until then the three levels work under their earlier names.
- **Chats of an entry that is gone.** Opened in the browser, such a chat selects the user's own default model or
  `DEFAULT_MODELS` (seen in v0.13.4, with the row of the entry kept and deleted alike), and the next message goes there. "Continue response" on an old answer looks up that answer's own model, finds none and does nothing: send a
  new message. A browser tab that was open during the upgrade says "Model not selected" or "Model not found" until it is
  loaded again. API callers must use one of the three ids.
- **Hiding or removing further entries.** Team models ([ADR-0010](adr/0010-openwebui-team-tools-mcp.md)) are made by hand,
  and the deploy never removes one. In the list of models (step 1 [below](#owui-model-rows)), *More Options* (the three dots) has *Hide Model*: it leaves the picker, its settings and grants stay, and *Show Model* brings it
  back. The switch beside it turns the model off for everybody. *Delete* in Workspace → Models removes the row and its grants, never a
  chat. In all three cases a chat that used the model selects the default model when it is opened, and its earlier answers stay
  (source reading of v0.13.4, not observed live). A Team model whose
  tools are now used at the three levels is no longer needed for them: hide it first, delete it after some weeks. Do not turn
  off or delete one of the three: a deleted row comes back without its grants when an admin grants it again.
- **Going back.** An earlier release lists its own entries again; the three keep the names they were given by hand until an admin
  changes them back, and an entry whose row was deleted needs its grants again.
- Every level shares the Pipe's `TIMEOUT_S` and the agent's request deadline (270 s, sized at medium effort). An answer at
  High may end as the fixed deadline text; the site eval measures how often.

<a id="owui-model-rows"></a>
**Once after the upgrade: rename the three models by hand.** Open WebUI keeps a row for each model that an admin gave to a
group, and shows the row's name in place of the Pipe's. The deploy cannot change a row: its API key may call only the
Functions and Prompts APIs ([ADR-0007](adr/0007-open-webui-docs-front-end.md)). When it has updated the docs Pipe it prints a
line that points here. A new site needs none of this: there an admin gives the three to the group (steps 1, 2, 5 and 6), and the rows get
the new names. A description shows only when an admin types it (step 4).

| Model id | Name | Description | Name until now |
|---|---|---|---|
| `mainframe_rag_docs.quick` | Rosetta – Low | For simple questions. | Rosetta – quick |
| `mainframe_rag_docs.standard` | Rosetta – Medium | For most questions. | Rosetta |
| `mainframe_rag_docs.thorough` | Rosetta – High | For hard questions. Takes longer. | Rosetta – thorough |

The steps are those of the pinned Open WebUI v0.13.4 in English.

1. Sign in to Open WebUI as an admin. Click your picture at the bottom left, then **Settings**. In the list on the left,
   under **Admin** and **AI**, click **Models**. The address `/admin/settings/models` opens the same list.
2. In the row of the first model click the pencil (**Edit**). The model id stands in grey under the name: find it in the table.
3. Click the name, delete it and type or paste the table's name.
4. Click the line **Description**. When it says *Custom* at the right, a field is open below it: type the description there.
5. Click **Access** at the top right. The access list must hold the group of your docs users with **READ**. If it does not: click
   **Add Access**, tick the group, click **Add**. Close the window with the cross.
6. Click **Save & Update** at the bottom right. "Model updated successfully" appears and the list comes back.
7. Do steps 2 to 6 for the other two models.
8. Optional: delete the rows of the entries that are gone. In the list, click **Available** (right of the search field)
   and choose **Unavailable**. In the row of each of these click the three dots (**More Options**), **Delete**, and **Delete** again: "Rosetta – research",
   "Rosetta – tool research", "State of play", and "Rosetta – " with the name of a further model. Delete nothing else there.
9. Sign in as an ordinary user of the group, or load the page again. The picker shows exactly Rosetta – Low, Rosetta – Medium and Rosetta – High.

**If step 8 is not done,** nothing is wrong: a row whose entry the Pipe no longer lists is in nobody's picker, and is seen only by an admin under
*Unavailable*. It keeps its grants for the case that you go back to the earlier release, so wait with it until you are sure.
Deleting a row deletes its grants and never a chat.

**Retention (ADR-0007 S2).** The window is `OPENWEBUI_RETENTION_DAYS` (`openwebui.retentionDays`),
default **30 days**. An explicit null fails the render.
- The chat-purge sidecar runs hourly. In one transaction it deletes the chats last updated before
  the window, their share-link snapshots and every snapshot older than the window (a chat that
  lives on is left unshared: its link stops working and its share grants go), every row that
  references a deleted chat by `chat_id`, and file records with their uploads. Deletion runs with `secure_delete`;
  the sidecar then truncates the WAL and runs `VACUUM`, so the text is gone from the claim's
  files. Users may also delete their own chats. A release with a changed purge script restarts the pod.
- An unexpected table layout or a timestamp that is not epoch seconds refuses to delete
  anything. A busy database or a failed vacuum is a failed run. Each run logs one line of counts.
  Failures are retried after 5 minutes and counted in `rag-openwebui-data/.mainframe-rag-purge.json`
  (`consecutive_failures`, `total_failures`, `last_success`). The sidecar reloads the file on
  start, so a pod restart does not reset the counters; the next successful run sets
  `consecutive_failures` back to 0. Alert on `consecutive_failures` above 0 for more than a day.
- Backups of `rag-openwebui-data` hold chat text. They are protected records that never leave
  the enterprise, and their retention follows the same window: at most 30 days plus one backup
  cycle.
- Stale chat folders go in the same transaction: a folder last updated before the window
  that, after the run's chat deletions, no chat or other row (an automation, for example) names in
  `folder_id` and no folder names as its parent. A folder of unknown age (NULL `updated_at`) is
  never purged, as the chat and file age rules never select a row of unknown age (maintainer
  decision 2026-11-16). Nested stale folders go in the same run, leaves
  first, counted as `folders`. Renaming, moving, expanding or collapsing a folder refreshes its
  age; filing a chat in it does not. A folder in use, and its ancestors, keep their name, system
  prompt text, icon and background image (ADR-0007 S2).

**Share links and temporary chats (ADR-0007 S2).** Chart values under `openwebui.chats`,
all off by default; there is no `airgap.env` key for them yet.
- These values set the default user permissions. An admin can still change a group's permissions
  in the Open WebUI admin UI, and v0.13.4 combines them most-permissive over the defaults.
- `share` (`USER_PERMISSIONS_CHAT_SHARE`): users may share a chat as a link `/s/<token>`. The link
  is a snapshot copy of the chat, opens only after sign-in, and only for its owner and the users or
  groups the owner grants in the share dialog. In v0.13.4's "continue" mode, the owner instead lets
  grantees read and write the live chat. `shareWithAllUsers`
  (`USER_PERMISSIONS_CHAT_ALLOW_PUBLIC_SHARING`) also lets the owner open it to every signed-in
  user. The no-auth "anyone" grant (`USER_PERMISSIONS_CHAT_ALLOW_OPEN_SHARING`) is pinned off in
  the defaults; an admin can still grant it, or enable it for a group (ADR-0007 R3 residual).
  Community sharing stays off. A snapshot is purged with its chat, or on its own once it is older
  than the window.
- Temporary chats (`USER_PERMISSIONS_CHAT_TEMPORARY`, pinned on) are never saved: the server
  writes no chat row for a `temporary:` chat id. Since v0.13.x an answer in a temporary chat also
  needs the browser's live socket registration, which the pod holds in memory (the chart has no
  Redis). A pod restart (deploy, rollout, eviction) therefore loses every open temporary chat: the
  conversation cannot continue and its text is gone; the user starts a new one (source
  reading at v0.13.4). The feedback store does not record them either
  ([contract](agent.md#temporary-chats)), so with `temporaryEnforced` on it stays almost empty.
  `temporaryEnforced`
  (`USER_PERMISSIONS_CHAT_TEMPORARY_ENFORCED`) stops non-admins from starting a saved chat: the
  server refuses to create or import one. Admins are exempt, and a chat saved earlier can still be
  continued and stays until the purge. To enforce for one group only, leave this off and set the group's permission in the
  Open WebUI admin UI; v0.13.4 combines group permissions most-permissive, so any one group that
  enforces it enforces it for its members.

<a id="owui-chat-images"></a>
**Pasted images (ADR-0007 amendment 2026-11-17).** Off by default. A screenshot pasted
in a **temporary chat** travels inline as a data URL. The reasoning model reads it once to feed
retrieval and sees it again with the answer call ([agent contract](agent.md#chat-images)).
Nothing is uploaded or stored, and E1 adds no route. A paste in a saved chat still gets Open WebUI's "no permission to upload" toast.
- **Off (the default).** The default render's one pasted-image change is a single Open WebUI variable,
  `DEFAULT_MODEL_METADATA={"capabilities":{"vision":false}}`. Every model, the Rosetta entries
  included, is declared not image-capable, so the browser refuses a paste up front. Without it,
  the paste was silently dropped. The Pipe's fixed "images are not read" notice is the
  backstop. The proxy config is unchanged byte for byte.
- **Step 0, from the agent pod (required before turning it on):**

  ```sh
  oc -n "$NAMESPACE" exec deploy/rag-agent -c agent -- \
    python3 /app/scripts/probe_gateway.py --probe-image
  ```

  It draws a per-run 6-digit nonce into a synthetic 400x130 PNG (800x260 for the 2x call). It
  makes up to five requests, each bounded by `CHAT_IMAGE_READ_TIMEOUT_S` (`--timeout`
  overrides). It prints one JSON row of numbers and flags, then `PASS` or
  `FAIL not-configured|unreachable|refused <status>|no-reply|accepted-but-not-read`. It exits 0
  only when the model returned the drawn digits. `accepted-but-not-read` means the gateway
  answered without the image. `no-reply` with `finish_reason` `length` means raise
  `--max-tokens` (default 1024). The `/tokenize` columns never change the exit code.
  `image_tokens` is what one image costs. The agent prices each image at
  `LLM_IMAGE_TOKEN_RESERVE` (default 6144, an estimate; 256..65536). If `image_tokens` exceeds
  it, set `LLM_IMAGE_TOKEN_RESERVE` in `airgap.env` to the measured figure, rounded up
  (`models.reasoning.imageTokenReserve`; unset renders no variable), before turning images on.
- **Turning it on.** Add one `airgap.env` line, `CHAT_IMAGES_ENABLED=true`
  (`models.reasoning.chatImagesEnabled`), and re-run `airgap:deploy`. It sets the agent's
  `CHAT_IMAGES_ENABLED`. In Open WebUI it sets the Pipe switch `RAG_CHAT_IMAGES`, the browser
  caps and one dismissible banner (`WEBUI_BANNERS`; the wording is a draft for the maintainer to
  approve). Turning it off reverses each of these.
- **Caps chain** (each hop admits what the next accepts):

  | Hop | Per image | Per message | Pixels |
  |---|---|---|---|
  | Browser (`RAG_FILE_MAX_SIZE`, `RAG_FILE_MAX_COUNT`, `FILE_IMAGE_COMPRESSION_*`), checked before the paste | 5 MB (MiB) | 3 | downscaled to 2048 px, aspect kept |
  | Agent (`CHAT_IMAGE_MAX_BYTES`, `_COUNT`, `_PIXELS`), latest user message only | 5242880 bytes | 3 | 4194304 |

  The agent row is the only one an operator sets (`airgap.env` keys,
  chart `models.reasoning.chatImageMaxBytes`/`chatImageMaxCount`/`chatImageMaxPixels`;
  unset renders no variable). The browser caps, the docs Pipe valves
  (`MAX_IMAGE_BYTES`, `MAX_IMAGES`) and the proxy body cap stay at the
  defaults: a lower agent value refuses a larger image with the fixed
  `unsupported_image` text, and a higher one has no effect on Open WebUI
  chats (a direct `/v1/chat*` API caller does get it).

  The proxy adds an exact `location = /api/chat/completions` with `client_max_body_size 55m`,
  only while images are on. Every other path keeps 1m. The browser resends every earlier image
  of a temporary chat each turn, so 55m holds the 1 MiB text cap plus 8 images base64-encoded
  (53.3 MiB). Past it the user sees Open WebUI's generic error. The location repeats the
  allow-list check and every directive of `location /`. nginx spools such a body to the proxy's
  `/tmp` emptyDir (no size limit, node ephemeral storage) until the streamed answer ends, about
  55 MiB per in-flight image turn at most. The maintainer accepted this buffering on 2026-11-17
  (no `proxy_request_buffering off`).
- **Admin edits.** With `ENABLE_PERSISTENT_CONFIG=false` these settings are not stored. The
  environment applies at every start, and an admin-UI edit lasts only until the next restart
  (ADR-0007 C1).

<a id="owui-research-mode"></a>
**Research mode (ADR-0013 D5).** Off by default. One `airgap.env` line,
`RESEARCH_MODE_ENABLED=true` (chart `models.reasoning.researchModeEnabled`), sets
the agent's `RESEARCH_MODE_ENABLED` (its bounded follow-up searches, [agent
contract](agent.md#research-mode)), which the [answer level](#owui-answer-levels) High then uses. Unset (the default)
renders no variable; an explicit `false` renders it as `"false"`. The Open WebUI objects are the same in each case.
- **Before turning it on.** A site pilot is opt-in use, not measurement: it needs the stand-in
  run that shows the bounds hold and trap and abstain behaviour are unchanged (ADR-0013 point 9).
  The agent refuses to start unless `REQUEST_DEADLINE_S` is above zero and its stage budget plus
  one search's per-leg timeouts stays below it; the chart's 270 s passes with the defaults.
  Validate, and deploy before any change, refuse a selection outside that bound with a fixed
  message that shows the seconds in effect, so the rollout is never started with it. They refuse
  an `ANSWER_HIT_LIMIT` at or above [the packed cap](#research-packed-cap) the same way. The
  stage budget is the [site tunable](#site-tunables) `RESEARCH_STAGE_BUDGET_S` as the agent
  pod will hold it (30 s unset). One search's timeouts are the agent's own 60 s embed and
  30 s Qdrant timeouts, and with `RERANK_ENABLED` on the site tunable `RERANK_TIMEOUT_S`
  (5 s unset) for each of its rerank requests but one, at least one, also when `RERANK_CONCURRENCY` sends several at once: there are
  ceil(`RERANK_CANDIDATES` / `RERANK_BATCH_SIZE`) of them as the pod will hold the keys, 2
  unset and at most 38, so one timeout is counted unset (one request's timeout is not counted). Neither of
  the first two has a key for the agent pod (`EMBED_TIMEOUT_S` is the ingest Job's). So the default budget needs a
  `REQUEST_DEADLINE_S` above 120 (125 with rerank), and the 900 s ceiling one above 990
  (995 with rerank), which needs [`ROUTE_TIMEOUT_S`](#route-timeout) raised above that
  deadline. Under the default 300 s route the largest budget that starts is 208 s (203 s
  with rerank), and every budget below 180 s (175 s with rerank) starts at the chart's 270 s.
- <a id="research-select"></a>**Keeping candidate selection.** The measured site tunable
  `RESEARCH_SELECT_ENABLED` (`true`/`false`, unset false) lets a research turn keep
  candidate selection while `ANSWER_SELECT_ENABLED` is on: the first search is the
  selected list, and the follow-up hits append after it. Off, research turns bypass
  selection as before and nothing changes. The selection call spends the stage budget
  (`RESEARCH_STAGE_BUDGET_S`), whose clock then starts before it, so the start-up bound
  above is unchanged and a slow call leaves less time for planning, never a longer turn
  ([agent contract](agent.md#research-mode)). A nightly evaluation counts the extra call.
- **Search and planning bounds.** Measured [site tunables](#site-tunables) of the agent:
  - `RESEARCH_MAX_SEARCHES` (1 to 7, default 3): searches of a turn, the first included; a
    round makes at most one, so the ceiling is the round ceiling plus one.
  - `RESEARCH_PLAN_MAX_EXCERPTS` (1 to 64, default 16): excerpts shown to the planning call.
  - `RESEARCH_PLAN_EXCERPT_CHARS` (100 to 4000, default 2000): characters of each of them.
- **What users see.** Nothing to choose. An answer at High that needed follow-up searches says "Searched the documentation N
  times" in its final status (the agent's count, first search included); the queries are never shown.
- **What it costs.** At High, for a question that does not use live tools: at least one planning call before the first word,
  and up to `RESEARCH_MAX_ROUNDS` of them, each with a search. Without `RESEARCH_SELECT_ENABLED` they take the place of the candidate selection
  call. Low and Medium are unchanged. A turn that runs the tool stage does its own manuals searches and never research
  mode's as well. A site that lists only `manuals_search` has no live source, so its follow-up searches come from research mode.
- **Turning it off.** Remove the line (or set `false`) and re-run `airgap:deploy`. High then searches once.

<a id="state-of-play"></a>
**State of play.** Off by default. One site tunable, `STATE_OF_PLAY_ENABLED=true` in
`airgap.env` (chart `tunables.agent.STATE_OF_PLAY_ENABLED`, [site tunables](#site-tunables)),
sets both sides: the agent's switch for the `state_of_play` field ([agent
contract](agent.md#state-of-play)) and, with Open WebUI on, `RAG_STATE_OF_PLAY=true` on the Open
WebUI pod. A user then types `State of play` as a message of its own, at any level, in the chat to be written up; it is
not in the model picker. Unset or `false` renders no Open WebUI variable, so the Open WebUI objects
and every Pipe request are unchanged; `false` renders the agent variable as `"false"`.
- **Tell the users.** Nothing on the screen offers it, so say in the team's own guide what to type.
- **Answer length.** `STATE_OF_PLAY_MAX_TOKENS` (200..4000, unset 900, the rehearsed value)
  caps the draft's text; the thinking reserve is added to it. It stops a runaway draft; the
  draft's length is the prompt's job.
- **z/OS readings.** `STATE_OF_PLAY_ZOS_STRIP_ENABLED` (unset: off). Off, a chat that holds a
  z/OS observation gets the fixed refusal and no draft; a chat that holds a Splunk or GitLab
  observation gets it with the key on or off. On, each answer that read from z/OS is
  replaced, before the model call, by a line naming what was read and when; what a later answer
  quoted from a reading is not taken out and can reach the draft, and a person may commit the
  draft to the team's repository. Turn it on only while every reader of that repository may read
  every allowlisted library ([ADR-0012](adr/0012-zos-dataset-read-pilot.md), amendment of
  2026-12-10). The lines it writes are proposed, pending the maintainer.
- **Sharing a draft.** The draft is not shared with anybody. Sharing a chat, the draft included, is
  the separate chart value `openwebui.chats.share` ("Share links and temporary chats" above),
  off by default.

<a id="caller-model-keys"></a>
**Model keys of users and departments.** Off by default; proposed
([ADR-0026](adr/0026-callers-model-key.md)). With `CALLER_MODEL_KEYS_ENABLED=true` in `airgap.env`
(a [site tunable](#site-tunables)) a question's reasoning-model calls carry the user's own LiteLLM
key, else their department's, never the site's; a user with neither gets a text that says how to enter
a key ([contract](agent.md#caller-model-keys)). The one key also gives the agent a TLS port, sends Open
WebUI's calls there and makes Open WebUI encrypt stored Function settings. Unset, no pod or request
changes. It needs OpenShift's service CA; without Open WebUI the agent refuses every question.
- **Before you turn it on.**
  - The key crosses the network twice, to the agent and from the agent to LiteLLM, and both ways must
    be encrypted. The switch brings the first. For the second `LLM_BASE_URL` (or `GATEWAY_BASE_URL`)
    must begin with `https://`, with `GATEWAY_CA_CONFIGMAP` for a certificate of a site CA. With an
    `http://` address `airgap:validate` and `airgap:deploy` stop before any change, and no key lifts that.
  - In LiteLLM give every key a budget and an expiry, and allow it the Rosetta model. The key alone
    decides what its holder may use.
  - Back up the Secret key `webui-secret-key` with Open WebUI's database: it decrypts the stored settings.
  - For department keys, prove the [group condition](#user-group-names) and create the Secret
    `rag-group-statement` ([how](#tool-groups)) first: `DEPARTMENT_KEY_GROUPS` turns the signed
    [group statement](agent.md#user-groups) on, also with no live source. Validate and deploy refuse
    without that Secret.
- **Department keys.** Put each key in a file and create the Secret, one data key per department:
  `oc create secret generic rag-department-keys --from-file=storage=./storage.key`. Then map the
  groups, in single quotes: `DEPARTMENT_KEY_GROUPS='CORP\storage-team=storage,CORP\network=network'`.
  A user in two listed groups gets the first one. The agent alone mounts the Secret. `airgap:validate`
  and `airgap:deploy` refuse a mapped entry that is absent or empty. To replace a key, update the
  Secret: the next questions use it once the kubelet has refreshed the mount, without a restart. A new
  entry also needs its pair in the mapping and a deploy. A renamed group matches nobody until the
  mapping follows.
- **A user's own key.** In a chat: Controls, Valves, type Functions, Rosetta, field *Model Key*, save.
  Entering another key replaces it, and clearing the field removes it; the department key is then used.
  A key that LiteLLM refuses is reported to the user and is not replaced by the department's. Users
  need Open WebUI's chat controls and chat valves permissions, which are on by default.
- **A changed `webui-secret-key`** makes every stored Function setting unreadable: each user who saved a
  key is told that it is lost and enters it again, and the Pipe's own valves return to their defaults.
- **The certificate.** The agent reads its serving certificate at start. After the platform has replaced
  it, run `oc rollout restart deployment/rag-agent` before the old one expires; past that, every question
  ends with the "could not be reached" text. Open WebUI reads the service CA for each call.
- **What does not change.** Open WebUI shows one model list to everybody, whatever a key allows; a user
  whose key does not allow the model is told so. Team models, chat titles and tags use Open WebUI's own
  connection and the site's key. The scheduled site evaluation, `airgap:qualify-tools`,
  search and ingest use the site's keys.
  A client that asks the agent directly, such as the `answer` command of the operations CLI or an
  acceptance check's direct turn, brings no key and gets `model_key_missing`.
- **Back out.** Remove both keys and re-run `airgap:deploy`; do this before going back to an earlier
  release, which does not know them. Answers then use the site's key again. Stored keys stay in Open
  WebUI's database, encrypted, until the user saves the Rosetta settings again; to end their use
  for certain, revoke them in LiteLLM. Settings that were encrypted stay readable with the
  switch off and in the earlier release while `webui-secret-key` is the same. Delete the Secret
  `rag-department-keys` by hand.

<a id="research-packed-cap"></a>
**Packed-excerpt cap of research mode and tool research (ADR-0013 D4; ADR-0017 D2).** One
optional `airgap.env` key, `RESEARCH_MAX_PACKED_EXCERPTS` (an integer from 1 to 256; a
measured [site tunable](#site-tunables) of the agent), sets the agent's
`research_max_packed_excerpts`: the most retrieved excerpts a turn holds once research mode's
follow-up searches, or tool research's manuals searches, have added theirs. Both modes read
the one Setting, whichever switch is on ([agent contract](agent.md#research-mode)). The
agent's default is 24, set from a measurement on the stand-in model; the key exists so a site
can try another value on its own model without a new image. Unset (the default) renders no
variable, so the agent keeps 24 and manifests, release values and the output of validate and
deploy are unchanged.
- **What the number does.** The first search's excerpts are never dropped or reordered, so a
  turn holds at most the larger of the cap and the first search's own count. A value at or
  below that count adds nothing. With `ANSWER_HIT_LIMIT` (16 by default) at or above the cap,
  a first search that returns its full count would leave a follow-up search nothing to add, so
  with research mode on validate, deploy and the agent's start-up refuse the pair:
  `RESEARCH_MODE_ENABLED=true needs RESEARCH_MAX_PACKED_EXCERPTS above ANSWER_HIT_LIMIT`
  and the two numbers in effect (24 beside 16 leaves the follow-up searches 8). A nightly
  evaluation arm that would make the pair closes `arm_not_applicable`. With research mode off
  nothing is refused: a listed `manuals_search` then has no place after a full first search. Neighbour-expansion excerpts are not counted, and the prompt budget still trims
  from the tail.
- **Trying a value at a site.** With research mode on, set for example
  `RESEARCH_MAX_PACKED_EXCERPTS=32` in `airgap.env`, run `airgap:validate` (the summary names
  the key and its value under "Site tunables set", and names it again as a measured key away
  from its default) and `airgap:deploy`, which rolls the agent out.
  `oc -n "$NAMESPACE" set env deploy/rag-agent --list | grep RESEARCH_MAX_PACKED_EXCERPTS`
  shows the value the pod runs with. Ask the same questions before and after.
- **What to watch.**
  - *How many excerpts the searches added.* A tool-research answer states it per search: its
    ledger line ends `(excerpts found: N, added: M, in the answer: K)`, and `K` below `M` means
    the prompt budget trimmed some. A research-mode answer shows only "Research mode: N
    searches"; its trace has `rag.research_new_hits` per round and
    `rag.research_stop_reason` (`packed_cap` when the cap ended the loop).
  - *Prompt size against the model window.* Each excerpt is at most 4,000 characters, so the
    retrieved excerpts of a turn reach 4,000 times the cap (256,000 characters at 64, 1,024,000 at 256) before
    neighbour expansion adds its own. What does not fit `LLM_MAX_MODEL_LEN` is trimmed from
    the tail, later searches first: the response's `evidence_omitted` counts it, and in the
    trace `rag.hits` minus `rag.evidence` is the same number. A cap whose added excerpts are
    mostly trimmed buys nothing.
  - *Time.* A larger prompt takes the model longer to read; the request deadline is unchanged.
- **Going back.** Remove the line and re-run `airgap:deploy`. The variable is no longer
  rendered and the agent starts with 24 again; nothing else changes.
- **Tool research.** The key bounds tool research only through `manuals_search`
  ([below](#owui-tool-research)). Where that tool is not listed, the site observes the key
  through research mode alone, and the ledger's "in the answer" count is out of reach there.

<a id="identifier-lookups"></a>
**Identifier lookups of a long pasted message.** Off by default. Five optional `airgap.env`
keys, all [site tunables](#site-tunables) of the agent: `IDENTIFIER_LOOKUPS_ENABLED`
(`true`/`false`), `IDENTIFIER_LOOKUPS_MAX` (1 to 64, default 24),
`IDENTIFIER_LOOKUPS_CONCURRENCY` (1 to 16, default 4), `IDENTIFIER_LOOKUPS_BUDGET_S` (1 to
60, default 10) and `IDENTIFIER_LOOKUPS_PACKED_EXCERPTS` (1 to 64, default 32). Unset (the
default) renders no variable: manifests, release values, the output of validate and deploy,
and every answer are unchanged.
- **What it does.** A Docs message longer than the query length (2,000 characters) that
  holds more identifiers than its retrieval query carries (a pasted job log) gets one exact
  lookup per identifier, in the order they appear, and the answer opens with a line such as
  `No supplied excerpt has an entry for: IEASYS00, DFS058I. Not checked (too many
  identifiers or out of time): 12.` ([agent contract](agent.md#long-messages)). The line
  claims nothing about the collection: an entry stored under a family form (`IEASYSxx` for
  `IEASYS00`) is not an entry for the pasted identifier, so that identifier is named. No model call is added.
- **What the numbers do.** `IDENTIFIER_LOOKUPS_MAX` lookups per message at most, later
  identifiers counted as not checked; `IDENTIFIER_LOOKUPS_CONCURRENCY` Qdrant reads at
  a time; after `IDENTIFIER_LOOKUPS_BUDGET_S` the lookups still running are dropped and the
  answer goes on. A failed lookup is counted the same way and never fails the answer. `IDENTIFIER_LOOKUPS_PACKED_EXCERPTS` bounds the retrieved excerpts a turn
  holds once the lookups have added theirs, by research mode's rule
  ([packed cap](#research-packed-cap)): 32 beside 16 ordinary hits leaves 16 for entries.
- **Time.** The budget adds at most its own seconds before the answer starts. Nothing
  compares it with `REQUEST_DEADLINE_S` (270 s in the chart; the budget's maximum is 60 s):
  keep it well below a deadline you lower, or a long paste can end in `deadline_exceeded`.
- **Trying it at a site.** Set `IDENTIFIER_LOOKUPS_ENABLED=true`, run `airgap:validate`
  (it names the key under "Site tunables set" and as a measured key away from its default)
  and `airgap:deploy`. Paste a real job log in a Docs chat and compare the answer with the
  key unset.
- **What to watch.** The trace of a turn that looked up carries
  `rag.identifier_lookup_identifiers`, `_searches`, `_absent`, `_failed` and `_added` (counts
  only; no log line or metric changes). A larger prompt takes the model longer to read, and
  `evidence_omitted` in the response counts excerpts the prompt budget trimmed.
- **Going back.** Remove the lines and re-run `airgap:deploy`.

<a id="currency-line"></a>
**The currency line.** Off by default. One optional `airgap.env` key, a
[site tunable](#site-tunables) of the agent: `ANSWER_CURRENCY_LINE_ENABLED`
(`true`/`false`). Unset renders no variable: manifests, release values, the
output of validate and deploy, and every answer are unchanged. With it on, a
chat answer that cites a document whose stored chunks carry the unified
form's header ends with one line per such document, such as ``Document
SITE-PROC-BACKUP-2026: version `3.2`, owner `Storage team`, status `current`.``
(each value an inline code span)
([agent contract](agent.md#the-currency-line)). The values come from the
cited chunks' own stored header; no model call or other read is added. The
line is only as good as the header: run the book check before ingest
([install and ops](install_and_ops.md), "The site book check"). Going back:
remove the line and re-run `airgap:deploy`.

<a id="script-places"></a>
**The first places of a request for a script** (accepted 2026-12-25). Off by default. One optional `airgap.env` key, a
[site tunable](#site-tunables) of the agent: `ANSWER_SCRIPT_PLACES_ENABLED` (`true`/`false`, default `false`). Unset renders no
variable: manifests, release values, the output of validate and deploy, and every answer are unchanged.
- **What it does.** Only for a message that asks for a new script, such as "Write a JCL job that ...". A name in the message (a step, a
  member, an abend code) no longer narrows the search. The first excerpts are kept for up to two sections of your own guidance,
  one of your approved scripts and one whole example from a manual. They replace the last excerpts, so the number of
  excerpts does not grow. The prompt says which excerpts they are and what each kind is for: the guidance is followed for how a
  script is written, the approved script keeps its structure, the example serves for syntax only
  ([agent contract](agent.md#script-places)).
- **What it leaves alone.** A question about a script that exists ("Why does my JCL end with S0C4?", "Fix this job") is answered as
  with the key off. "Rewrite this JCL so that ..." with the code in the message gets the guidance only. A request for a language
  without a folder, such as COBOL, PL/I, CLIST or SQL, gets only the guidance that names no language. With
  `ANSWER_CODING_MODE_ENABLED=false` the key does nothing.
- **Known limits.** A request that names two languages, or one beside code in another, gets no approved script, no example and no
  guidance for a language, only the guidance that names none, in English and in Hebrew alike. That includes a conversion such as "Convert
  this job to REXX". A job or a step counts as JCL and an exec as REXX, also when it is only mentioned, and SQL, COBOL, PL/I and CLIST
  count too: "Write a job that runs this exec", "Write a job that runs this SQL query". A name counts in any case, in the plural and
  beside any sign ("REXX/ISPF", "our JCLs", "MY.JCL.LIB"), and so does a C that stands alone ("a job in class C") (accepted 2026-12-25). A
  new script in no named language beside code ("Write a script that runs this") gets the same. Name only the language you want, as in "a REXX exec" or "a program
  in C" ("a script (REXX)" and "a program in c" leave it open), and put code between lines of three backticks: outside them a word in the
  code, such as "job", can count as a language. The wrong language is still possible, because the program counts names
  and does not read what is said of them. It takes the only one named in "REXX is no option. Write a script", "Write a program that is
  called from REXX" and "Write a CSECT that C programs call", and that of the code in `תכתוב שני צעדים שמריצים את זה`. Guidance and an
  approved script in that language may then be shown to the model. The request itself always reaches the model unchanged.
- **Where it looks.** In two kinds of folders of the corpus: `house/guidance/<date>/` for guidance, and
  `site/scripts-jcl/<date>/`, `site/scripts-rexx/<date>/`, `site/scripts-hlasm/<date>/` and `site/scripts-c/<date>/` for approved
  scripts, one script a document ([how to make them](install_and_ops.md#approved-scripts)). Without these folders only the manual
  example gets a place. New documents need an ordinary ingest; the index is not rebuilt.
- **An approved script is copied, and guidance is followed.** The model is told so. Put only guidance in the folder that every
  script may follow. Put only scripts on the shelf that a
  reviewer accepts as they are. One is sent only when it is close to the request, and only whole: at most 8 passages in the index, so few headings, and 12,000 characters with
  its title, which is 145 lines of 80 columns, and more lines when they are shorter. Make
  the documents with the [tool](install_and_ops.md#approved-scripts) (proposed 2026-12-25): a script is sent only when its text is shown to
  be that of the file you added. When a script
  that was found is not sent, the agent's log has one line,
  `approved script not placed (its text in the index does not equal the file; possible causes: blank lines, blanks at line ends, a table or long text above the script, heading marks or repeated headings, no closed code block); passage <id>`
  for example. The check cannot say which of these it is, and it may be another. Make the document again with the tool, then
  run an ordinary ingest. Scripts added before this release
  are checked in the same way.
- **Cost.** One more question to the embedding endpoint and one or two more requests to Qdrant. No model call.
- **Trying it at a site.** Set `ANSWER_SCRIPT_PLACES_ENABLED=true`, run `airgap:validate` and `airgap:deploy`. Ask for five scripts that
  your team wrote before, with the key off and on, and compare the answers with the real ones. Begin with "Write a ..." and name one
  language: other wordings may not be read as a request for a script, and then nothing changes. `script_guidance`, `script_shelf` and
  `script_example` in the response show how many excerpts of each kind the prompt had.
- **What is not measured.** The answers of a model. Measured is only what stands among the excerpts.
- **Going back.** Remove the line and re-run `airgap:deploy`.

<a id="script-check"></a>
**The form check of scripts.** Off by default. One optional `airgap.env` key, a [site tunable](#site-tunables)
of the agent: `ANSWER_SCRIPT_CHECK_ENABLED` (`true`/`false`). Unset renders no variable: manifests,
release values, the output of validate and deploy, and every answer are unchanged. With it on, the
JCL, REXX, HLASM and C blocks of a coding answer are checked for their form: columns and
continuation, names, quotes, pairs such as DO and END, labels. The answer ends with a section that
says what was checked, what was not and why, and what was found in which line
([agent contract](agent.md#script-check)). The scripts are not changed, and nothing is compiled, run
or submitted: a script without a finding can still be wrong, and every script still needs a review.
- **After a finding.** Correct the line yourself, or ask in the chat: "fix the script". The next
  prompt holds the findings, and that answer is checked again. A bare "fix this" gets the findings
  into the prompt too, but its answer is not checked: the message does not say that it is about code.
- **Cost.** No model call; some milliseconds of processor time for each answer with a script.
- **Trying it.** Set it in a development deployment, re-run `airgap:validate` and `airgap:deploy`, and
  ask for scripts of the kind your team writes. Paste a working script of your own and ask for a small
  change: a finding in a line that works today is a false alarm; please report it. `script_checks` and
  `script_findings` in the answer's log line count them.
- **Going back.** Remove the line and re-run `airgap:deploy`. Earlier chat answers keep their section.

<a id="excerpt-numbers"></a>
**Excerpt numbers in the answer text.** Off by default. One optional `airgap.env` key, a
[site tunable](#site-tunables) of the agent: `ANSWER_EXCERPT_NUMBERS_ENABLED` (`true`/`false`). Unset
renders no variable: manifests, release values, the output of validate and deploy and every prompt
are unchanged; a reference the model writes without being asked is shown in a chat as `[#3]`, so that
it does not link to another source ([with the key off](agent.md#plain-excerpt-numbers)). With it on,
the answer prompt asks for the excerpt's number after each statement. The reader sees `[#3]`, or
`[17: not a supplied excerpt]` for a number that names none, and a chat answer lists what the numbers name before its `Citations:` list, which is made and
checked as before. Nothing checks that the numbered excerpt supports the statement
([agent contract](agent.md#excerpt-numbers)).
- **Trying it.** Set it in a development deployment, re-run `airgap:validate` and
  `airgap:deploy`, and ask the same questions with and without it. Does each number lead to a page
  that says what the sentence says, and does every answer still end in its `Citations:` list? A
  model that leaves the list out gives an unverified draft. It may also be listed in
  `SITE_EVAL_ARMS`; [what that comparison cannot show](eval.md#excerpt-number-arm).
- **Going back.** Remove the line and re-run `airgap:deploy`. Earlier chat answers keep the numbers
  they were shown with.

<a id="selection-by-need"></a>
**Selection by need.** Off by default. One optional key, a [site tunable](#site-tunables) of the agent:
`ANSWER_SELECT_BY_NEED_ENABLED` (`true`/`false`); with a models file it is set there, per model
(`evidence.select_by_need`), and refused in `airgap.env`. That suits it: whether a model keeps to the reply form depends on the model. It needs
`ANSWER_SELECT_ENABLED`, no re-ingest and no further model call. The selection call then lists what the
question needs and picks excerpts for each need, and a question for which two needs or more each have an
excerpt of their own is answered from what was picked instead of a list always filled to `ANSWER_HIT_LIMIT`
([agent contract](agent.md#selection-by-need)). The maintainer approved the new instructions
to the model on 2026-12-23.
- **Which questions to ask.** About 20 real ones, each with and without the key, in a development
  deployment: 8 with several parts ("how do I define it, who may start it, and what does it log"), 4
  comparisons, 4 simple ones, 2 in Hebrew, 2 with a part that the manuals do not cover. None should
  name a message or member: such a question is not selected from without `ANSWER_SELECT_IDENTIFIERS_ENABLED`.
- **Which counts to read**, in the terminal response of each:

  | Count | What it should be |
  |---|---|
  | `select_needs` | 2 or more for a question with several parts, 1 for a simple one. 0: the model ignored the form |
  | `select_needs_empty` | above 0 for a part that the manuals do not cover, else mostly 0 |
  | `select_fallback` | absent. `invalid_output` more often than without the key: the model does not keep to the form |
  | `prompt_tokens` | lower on questions with several parts that were found, about the same on simple ones and where only one part was found |

- **Then read the answers** to the questions with several parts side by side: is each part answered, from the
  right page? Fewer excerpts are only worth having when no part is lost.
- **When to keep it on.** Fallbacks are no more frequent than without the key, `select_needs` is 2 or more on most
  questions with several parts, no answer lost a part it had, and some gained one. Otherwise turn it off,
  or set it only for the model that passes. `ANSWER_SELECT_CANDIDATES=100` is worth trying with
  it: first change one key, then the other.
- **As an evaluation arm.** `SITE_EVAL_ARMS=ANSWER_SELECT_BY_NEED_ENABLED:true` shows whether the model keeps to
  the form and whether anything is lost. It cannot show the gain: a
  [generated question](eval.md#scheduled-evaluation-at-a-site) is written from one passage and mostly has one need.
- **Going back.** Remove the line and re-run `airgap:deploy`.

<a id="read-whole"></a>
**Read whole.** Off by default. Eight optional `airgap.env` keys, all [site
tunables](#site-tunables) of the agent. Unset (the default) renders no variable: manifests,
release values, the output of validate and deploy, and every answer are unchanged.
- **What it does.** With `READ_WHOLE_ENABLED=true`, an answer whose hits come from a text
  document (a migrated Markdown or plain-text procedure) or from a member of a converted
  library packs every chunk of that document or member, in document order, instead of the
  hit and its near neighbours, and opens with a line such as `Documents read whole: 1 of 3;
  too long: 1; not read in time: 0; not found or incomplete: 1.`
  ([agent contract](agent.md#read-whole)). A document counts as read whole only when the
  store's count of its chunks equals what was fetched and every section's chunk numbers run
  unbroken (each occurrence of a repeated heading starts again at 0, as ingest writes it). A
  Markdown file whose title is followed directly by a heading with no text and then by one of
  the same or a higher level is not read whole: the agent contract says why. Manual sections are not read whole. Nothing changes at ingest; the stage needs no
  re-embed, but text documents are recognised only in a generation built by a release with
  text-document ingest (an older one offers library members only).
- **The keys, with their ranges and why the ceilings are there.**
  - `READ_WHOLE_TOKEN_BUDGET` (1024 to 786432, default 65536): prompt tokens all documents read
    whole may take, by the packer's estimate. The ceiling is three quarters of the largest
    window the answer path accepts (1,048,576), so the question, the other excerpts, the
    history and the output reserves keep room; set it below the site's own
    `LLM_MAX_MODEL_LEN` less those reserves, or the prompt's trim cuts the documents again
    (the line then counts them as too long).
  - `READ_WHOLE_MAX_DOCUMENTS` (1 to 16, default 4): documents among an answer's hits it tries,
    companions apart; the rest count as too long and are never read (their length is not
    measured). Each tried document is
    counted and then fetched only when its count is within `READ_WHOLE_MAX_CHUNKS`, so this
    bounds the store's load per answer; 16 documents at the chunk ceiling would be far past
    any window.
  - `READ_WHOLE_MAX_CHUNKS` (1 to 1024, default 256): chunks of one document; a longer one is
    packed as before. 1024 chunks of about 1,000 tokens fill the largest window, and the
    order proof reads at most 1,024 chunks per section.
  - `READ_WHOLE_PAGE_SIZE` (8 to 256, default 64): points per Qdrant read. 256 points of
    stored text are about 1 MB in one response; smaller pages mean more round trips.
  - `READ_WHOLE_BUDGET_S` (1 to 60, default 10): seconds the stage may take before the
    answer starts (latency the user waits through); see the arithmetic below.
  - `READ_WHOLE_LIBRARIES` (up to 64 document ids, comma-separated): the `--name` values of
    libraries converted with `text_to_pdf library` (each id at most 128 characters).
    Nothing stored marks a converted library, so a library not listed is read as a manual (not
    whole); a manual listed here is read by top-level section.
  - `READ_WHOLE_COMPANIONS` (up to 16 names, comma-separated; `DOC_ID` for a text document,
    `LIBRARY(MEMBER)` for a member, for example the members that define system symbols; in
    `airgap.env` single-quote a list that holds a member name: an unquoted `(` stops every task):
    read after the hits' own documents when an answer read a member whole, from the budget left,
    each once; one already read with a hit is not read or counted again. Unset: none.
- **Store requests per answer, worst case.** One identity read, then for each document tried
  (at most `READ_WHOLE_MAX_DOCUMENTS` among the hits plus one per companion) one count and at
  most `ceil((READ_WHOLE_MAX_CHUNKS + 1) / READ_WHOLE_PAGE_SIZE)` scrolls: `1 + (D + C) x (1 +
  ceil((K + 1) / P))`. At the defaults with no companions that is 1 + 4 x (1 + 5) = 25; at
  every ceiling (16 documents, 16 companions, 1024 chunks, pages of 8) 1 + 32 x 130 = 4161, and
  `READ_WHOLE_BUDGET_S` ends the stage first. Each fetched document holds at most
  `READ_WHOLE_MAX_CHUNKS + 1` payloads.
- **Time, against the request deadline.** The stage starts after retrieval, selection,
  identifier lookups and expansion, at `t` seconds into the request, and ends by
  `t + min(READ_WHOLE_BUDGET_S, (REQUEST_DEADLINE_S - t) / 2)`: the prompt build and the model
  keep at least half of what was left, and at least `REQUEST_DEADLINE_S - t - 60` s at the
  ceiling. At the chart's 270 s (under the 300 s route), with the default 10 s and a `t` of a
  few seconds, the answer keeps about 250 s, and the stage can never run past the deadline.
  With no request deadline set (`REQUEST_DEADLINE_S` unset or 0), `READ_WHOLE_BUDGET_S` alone
  bounds the stage. The order proof is linear in a document's chunks (about 4 ms for 1,024 on
  the build host), so the bound holds. What the stage cannot shorten is the model's own
  reading of a longer prompt, which the probe below measures. A slow model still ends in
  `deadline_exceeded` as before.
- **What this host could not show.** Answer quality, and the time to the first token, with a
  prompt of several hundred thousand tokens on the site model; and Qdrant's own speed on the
  unindexed `heading_path` filter inside one `source_rev` (the local store has no index
  behaviour to measure). The tests prove the packing, the order, the bounds and the line on
  generated documents with a scripted model.
- **The site probe (one document, read-only).** In the agent pod:
  `python -m rosetta.eval.read_whole_probe --document <doc id> [--member <MEMBER>]`;
  from the operator host, `DOCUMENT=<doc id> [MEMBER=<MEMBER>] sh scripts/airgap/read_whole_probe.sh`
  runs that once through `exec` (Task entry: `sh scripts/tools/run-task.sh airgap:read-whole-probe
  DOCUMENT=<doc id> [MEMBER=<MEMBER>]`). It reads the serving generation with the pod's read-only key,
  reads that one document (or member) whole with the pod's other `READ_WHOLE_*` values, asks
  one fixed question and prints one JSON line: `chunks_stored` (the store's count),
  `chunks_packed` and `read_whole` (of the named document or member alone),
  `companions_read` and `companion_chunks` (what the pod's `READ_WHOLE_COMPANIONS` brought,
  reported apart), `prompt_tokens`, `stage_ms`, `first_token_ms`, `total_ms`, `finish`, and
  12-hex digests of the document name, the release (`IMAGE_SHA`) and the model id; then a
  summary line. No question, answer or document text. Exit 0 when read whole and finished
  `stop`, 1 otherwise, 2 for a refused name, 3 for a probe error.
- **Trying it at a site.** The probe reads the pod's own `READ_WHOLE_*` values (only the
  switch is forced on; with `MEMBER` the named document is also read as a library), and with the switch off no answer reads them. So first set the
  budget, chunk ceiling and library list with `READ_WHOLE_ENABLED` unset, run
  `airgap:validate` (it names them as measured keys away from their default) and
  `airgap:deploy`: answers do not change. Then probe one long procedure, and only then set
  `READ_WHOLE_ENABLED=true`, deploy again and ask questions whose answer sits far apart in
  one procedure. Turning it on by default is a later decision, made
  on site measurements of the probe and of answers.
- **What to watch.** Spans carry `rag.read_whole_*` counts; `evidence_omitted` counts
  excerpts the prompt trimmed. **Going back.** Remove the lines and re-run `airgap:deploy`.

<a id="document-front"></a>
**Document front.** Off by default. One optional `airgap.env` key, a
[site tunable](#site-tunables) of the agent: `ANSWER_DOCUMENT_FRONT_CHUNKS` (0 to 128, default
0, off). Unset renders no variable: manifests, release values, the output of validate and
deploy, and every answer are unchanged.
- **What it does.** A question that names one stored manual by its document number and nothing
  inside it ("What does SC99-0001 cover?") gets that manual's first N chunks, in reading order,
  beside its ranked hits: the title page, overview and summary, which the question's own words
  rarely rank. A question that also names a message id, a member, a system or abend code, or a
  name in capitals that is not in the manual's title keeps its hits and prompt
  ([agent contract](agent.md#document-front)). No model call and no search is added: at most one
  Qdrant read, on questions naming one document only.
- **What it does not recognise.** A return, reason or sense code given as a plain number ("return
  code 8"), a page or chapter number, and a parameter or data set name typed in lower or mixed
  case do not count as names. A question about one of them in one manual still gets the front
  chunks, which take prompt room and may not help it.
- **What it needs.** A generation that stores the reading position
  ([ingest](ingest.md#reading-position)); on an older one the key adds nothing and
  `front_added` is 0. The key itself needs no re-ingest.
- **The number.** 20 is a first value to try, about 20,000 prompt tokens. The ranked hits keep
  their room at any value: front chunks take only what the prompt has left, the first chunk
  first, so a small `LLM_MAX_MODEL_LEN` gets fewer of them. In a chat they come before the turns
  older than the previous exchange: a large number on a small window leaves out more of those. 128
  bounds the read.
- **Trying it at a site.** Set `ANSWER_DOCUMENT_FRONT_CHUNKS=20`, run `airgap:validate` (it names
  the key as a measured key away from its default) and `airgap:deploy`. Ask what a manual covers,
  naming it by number, and compare the answer with the key unset. `front_added` in the response
  says how many chunks were added; at 0 the trace's `rag.document_front_reason` says why.
- **What is not measured.** Whether answers improve. The scheduled site evaluation cannot show
  it: its questions are written from one passage by a model that is not shown the document's
  number, so the key is not one `SITE_EVAL_ARMS` may set. Compare two answer passes over
  questions that name a manual.
- **Going back.** Remove the line and re-run `airgap:deploy`.

<a id="not-filed"></a>
**Not filed** (accepted 2026-12-24). Off by default. One optional `airgap.env` key, a [site tunable](#site-tunables) of the
agent: `ANSWER_NOT_FILED_ENABLED` (`true`/`false`, default `false`). Unset renders no variable: manifests, release values, the
output of validate and deploy, and every answer are unchanged.
- **What it does.** Each message identifier, completion code and manual number of a question is looked up in the whole
  index. One that no page documents is named in a line before the answer, `Not in the indexed manuals: IEF999X.`, and the
  model is told not to explain it beyond what the question, a pasted text or a live read says. A question about nothing else gets the titles of the nearest pages instead of excerpts
  ([agent contract](agent.md#not-filed)).
- **When it says nothing.** The identifier is mentioned anywhere in the index in any spelling, a manual prints a range that holds
  it (`IEF450I to IEF459I`) or a form that could stand for it (`IEA49xx`; not `IEFxxxI`, which names no message), a lookup failed or took more than 2 s, or the
  word may be a job, volume or member name.
- **What the line means.** The manuals that this site ingested do not hold it. The message may exist: a newer release, a
  product whose manual is not ingested, or an application of the site.
- **Cost.** At most three more requests to Qdrant before the answer, only for a question that names an identifier. No model
  call and no new ingest.
- **Trying it at a site.** Set `ANSWER_NOT_FILED_ENABLED=true`, run `airgap:validate` and `airgap:deploy`. Ask about a
  message that exists, then about the same one with a number that does not. No line on the second may be right: see above.
  Completion codes seldom get a line, since manuals print ranges and forms of most of them.
- **What to watch.** The feedback report counts the answers with such a line (`not_filed`) and with a lookup that failed
  (`not_filed_lookup_failed`). Look up some of the named identifiers in the manuals by hand: one that is there
  is a defect; report it.
- **What is not measured.** Answers of the site's own model, and the time of the lookups on the site's index.
- **Going back.** Remove the line and re-run `airgap:deploy`.

<a id="near-passages"></a>
**Near passages.** Off by default. One optional `airgap.env` key, a [site tunable](#site-tunables)
of the agent: `ANSWER_NEAR_TOKENS` (0 to 32000, default 0, off); in a models file
`evidence.near_tokens`, per model. Unset renders no variable: manifests, release values, the
output of validate and deploy, and every answer are unchanged.
- **What it does.** Of the passages at most 8 places before or after a hit in the same manual, the ones closest in
  meaning to the question are added to the prompt, best first, until this many tokens are used
  ([agent contract](agent.md#near-passages)). The hits and their neighbours stay. No model call and no new
  embedding.
- **Not together with the reading window.** The window adds the text around the hits whatever the question is.
  `airgap:validate` and `airgap:deploy` refuse `ANSWER_NEAR_TOKENS` above 0 with `ANSWER_WINDOW_ENABLED=true`.
- **What it needs.** A generation that stores the reading position ([ingest](ingest.md#reading-position)). On an
  older one it adds nothing, `near_added` is 0 and the agent logs `near_passages_no_positions` once. The key
  itself needs no re-ingest.
- **Cost.** At most the number, in prompt tokens, per answer (by the agent's own estimate). In Qdrant: one read of
  the hits, one small read per manual among them, one scoring request and reads of at most 32 texts, usually one or two and
  at worst 8 at 16 hits and 50 at 100, all within the Setting `evidence_timeout_s` (10 s, no operator key). A failure leaves the answer with its hits.
- **A small window.** The hits keep their room at any value; what does not fit is left out, lowest score first.
  In a chat a high value takes room from the older turns, as the reading window does.
- **Trying it at a site.** Set `ANSWER_NEAR_TOKENS=6000`, run `airgap:validate` and `airgap:deploy`, and ask a
  question whose answer goes on past the passage found. `near_added` in the response says how many passages
  joined; at 0 the trace's `rag.near_reason` says why. Or compare it on generated questions with the hit limit and the
  window: `SITE_EVAL_ARMS=ANSWER_NEAR_TOKENS:6000,ANSWER_HIT_LIMIT:32,ANSWER_WINDOW_ENABLED:true`
  ([site evaluation](#scheduled-site-evaluation)).
- **What is not measured.** Answers of the site's own model.
- **Going back.** Remove the line and re-run `airgap:deploy`.

<a id="reading-window"></a>
**Reading window.** Off by default. Four optional `airgap.env` keys, all [site
tunables](#site-tunables) of the agent. Unset (the default) renders no variable: manifests,
release values, the output of validate and deploy, and every answer are unchanged.
- **What it does.** With `ANSWER_WINDOW_ENABLED=true` (and neighbour expansion on, its
  default), each retrieved hit whose document stores a reading position on every point gets
  the chunks just before and after it in the document's reading order, across pages and
  sections, instead of the near neighbours the two-page walk can prove
  ([agent contract](agent.md#reading-window)). A hit in a document without the position keeps
  the walk. **It needs a generation built by a release that stores the position**
  ([ingest](ingest.md#reading-position)): that release changes the rules version, so the
  site rebuilds its generation once (an ordinary ingest of the old one is refused until it
  is rebuilt with `--reingest`); on an older generation the key changes nothing.
- **The keys, with their ranges and why the ceilings are there.**
  - `ANSWER_WINDOW_PER_SIDE` (1 to 32, default 8): chunks read before and after each hit. One
    read per hit returns at most 2N+1 payloads, so 32 keeps a read within 65 points, the
    walk's own read limit.
  - `ANSWER_WINDOW_BUDGET` (0 to 1024, default 256): window chunks one answer adds, nearest
    first and then by hit rank; 0 adds none. 1,024 chunks of about 1,000 tokens fill the
    largest window. The prompt budget bounds them again: packing gives the retrieved hits
    and every other entry their room first and drops the farthest window chunks first, so a
    small `LLM_MAX_MODEL_LEN` gets a smaller window, never fewer retrieved hits.
  - `ANSWER_WINDOW_HITS` (1 to 100, default 8): how many of the best-ranked hits, in the order
    the answer packs them, get a window; the rest keep the walk, and a retrieved hit is still
    never displaced. 100 is the hit limit's own ceiling; at or above the number of hits, every
    hit gets one. In the lab replay at 8 a side and a cap of 256, windows around the best 8
    hits reached about as many fact pages as windows around every hit at half the added tokens.
- **Store requests per answer, worst case.** One identity read, one probe per distinct
  document of a windowed hit and one range read per windowed hit: `1 + D + H` with `D <= H`, so
  33 at the default 16 hits and 201 at 100 hits; the range reads return at most
  `H x (2N + 1)` payloads (272 at the defaults, 6,500 at every ceiling). All run under
  the Setting `evidence_timeout_s` (10 s, no operator key) as the walk's reads do; a timeout
  packs the hits as found.
- **Prompt size.** Measured in a lab on public manuals, 8 a side with a cap of 256 moved the
  median prompt from about 18k to about 109k tokens: set it for a site that serves a large
  window, and expect the model's reading of the longer prompt to lengthen the answer's time.
- **What this host could not show.** Answer quality and time to the first token on the site
  model, and Qdrant's speed on the new integer index at the site's size. The tests prove the
  reads, the order, the cap and the prompt budget on generated documents and on the pinned
  Qdrant server. Going back: unset the key and re-run `airgap:deploy`.

<a id="owui-tool-research"></a>
**Tool-directed research (ADR-0017 D10).** Off by default, with no tier configured.
`airgap.env` keys: `TOOL_RESEARCH_ENABLED=true` (chart `toolResearch.enabled`) is the mode
switch, and `TOOL_RESEARCH_TOOLS` (chart `toolResearch.tools`) holds one name per tool switched
on, comma-separated. The catalogue is the agent's: `dataset_read`, `manuals_search`,
`splunk_search`, `read_file`, `read_job_log`, `member_list`, `job_status`, `jes_spool_read`, `splunk_explore`, `dataset_list` and `dataset_lines` (`config.TOOL_RESEARCH_TOOL_NAMES`; the
operator scripts and the chart each keep a copy, and tests fail when the three differ). A tool
with no scenarios in the site qualification command (ADR-0017 D8, D10;
`config.TOOL_RESEARCH_QUALIFIED_TOOLS`, copied in the operator scripts) cannot be listed:
validate, deploy and the agent's start-up refuse it. One chart block
sets both sides: the agent's `TOOL_RESEARCH_ENABLED` and `TOOL_RESEARCH_TOOLS` ([agent
contract](agent.md#tool-directed-research)) and, with Open WebUI on, `RAG_TOOL_RESEARCH=true` on
the Open WebUI pod, which makes the docs Pipe send the mode's secret with every question. No entry is added: at every
[answer level](#owui-answer-levels) the agent offers the live sources that the user's groups permit, and answers everybody
else from the manuals. With the mode off no manifest,
release value or script output changes, whatever the keys below hold.
- **The mode's own secret.** The agent takes a tool-research request only with the mode's
  secret and one audit tag, and that secret is not the z/OS read's: `TOOL_RESEARCH_PIPE_SECRET`
  (chart `toolResearch.pipeSecret.secretName`) names an operator-created Secret with data key
  `pipe-secret`, at least 32 of A-Z a-z 0-9 _ - with no newline, required whenever a tool is
  listed. The agent pod reads it as `TOOL_RESEARCH_ENTRY_SECRET` while the mode is on, and the
  Open WebUI pod as `RAG_TOOL_RESEARCH_ENTRY_SECRET` only while a tool is listed. The docs
  Pipe sends it in the header pair the z/OS read uses (`X-Zos-Pipe-Secret` beside the audit
  tag), with every question and in the read secret's place. Without it, or with a wrong one, a question is answered from the
  manuals. The agent compares a request that carries the `tool_research` field (an API client's) with this secret alone, so
  the read's secret on such a request is refused as a wrong one is (that this also holds for an explicit `false` is the build's rule, pending the maintainer's approval, ADR-0017 D4). So `manuals_search` needs nothing of the z/OS read: no bridge,
  no z/OS service user, `ZOS_READ_ENABLED` as it is. `dataset_read` still needs z/OS reads
  on with every guard, and those guards and the tool list are all a read in the mode needs:
  the mode's secret admits the request, and a z/OS read inside the turn asks for no second
  secret.
- **What stops a z/OS read while tool research is on.** At the answer levels the docs Pipe sends the mode's secret, and that secret also admits the
  ordinary read of a data set that a question names, whether `dataset_read` is on the tool list or not. So changing or
  deleting the value of `ZOS_READ_PIPE_SECRET` stops no read of the docs Pipe's users. Three things do, each followed by
  `airgap:deploy`: taking a group out of `ZOS_TOOL_GROUPS`, for its users;
  `ZOS_READ_ENABLED=false`, for everybody (validate accepts it only once `dataset_read`, `member_list`, `dataset_list`, `dataset_lines`, `job_status` and
  `jes_spool_read` are off `TOOL_RESEARCH_TOOLS`); and revoking the mode's own secret, which stops every live read of the docs Pipe's users, and no answer. Taking
  `dataset_read` off the tool list only stops the reads that the model names.
- **The audit-tag key.** Every tool call's audit line carries one tag. With z/OS reads on the
  key is the read's (`ZOS_READ_AUDIT_SECRET`), so a user has the same tag on both paths:
  leave `TOOL_RESEARCH_AUDIT_SECRET` empty (naming the read's Secret and data key again is
  accepted; any other is refused). With z/OS reads off and Open WebUI on,
  `TOOL_RESEARCH_AUDIT_SECRET` (chart `toolResearch.auditKey.secretName`; data key
  `TOOL_RESEARCH_AUDIT_SECRET_KEY`, default `audit-key`) is required: printable ASCII from at
  least 32 random bytes, as for the read's key. The Open WebUI pod reads it as
  `RAG_TOOL_RESEARCH_AUDIT_KEY`.
- **The general Splunk search (`splunk_explore`).** Listed only beside `splunk_search`, whose rules below it shares, and
  with `backend.catalogue` in `SPLUNK_GATEWAY_CONFIG_FILE`; validate, deploy and the chart refuse it otherwise. Writing the catalogue,
  trying it and switching it off: [team tools](team-tools.md#splunk-explore).
- **The Splunk search (`splunk_search`, ADR-0017 D4).** The agent becomes the Splunk gateway's
  second caller, `service:rag-agent`, and runs the gateway's fixed SMF templates
  ([team tools](team-tools.md#splunk-agent-caller)) and, when the site marks any, the site's
  own templates marked `offer_to_agent` in the gateway configuration (step 5 of the
  [gateway steps](#splunk-gateway-deploy); none by default). Keys: `TOOL_RESEARCH_SPLUNK_SECRET` (chart
  `toolResearch.splunk.secretName`) names an operator-created Secret with data key
  `agent-secret` (at least 32 of A-Z a-z 0-9 _ -), the agent's own bearer at the gateway, read
  by the agent and the gateway pods; it is never `SPLUNK_GATEWAY_SECRET`, the mode's or a z/OS
  read's Secret. `TOOL_RESEARCH_SPLUNK_SMF30`, `TOOL_RESEARCH_SPLUNK_SMF14_15` and
  `TOOL_RESEARCH_SPLUNK_SMF62_64` (chart `toolResearch.splunk.smf.*`) are the site's names for
  each SMF source, comma-separated `name=value`: `index` (one of the gateway's
  `backend.allowed_indexes`), `sourcetype`, `retention_days` (1 to 366), `job`, and for SMF 30
  `step`, `procstep`, `program`, `completion`, `abend`, `subtype`, for the others `dataset`
  and `record_type`, and optionally `system` in both, which turns on the
  [searches over data set use](team-tools.md#splunk-data-set-use) (SMF 62 also `opened` and `opened_value`). SMF 30 takes three more, all optional ([what they do](team-tools.md#splunk-agent-caller)):
  `job_number`, the field that holds the JES job identifier (SMF30JNM), so that two runs of one job can be told apart;
  `subtype_value` when a step-end record's subtype is not written `4`, and `good_code`, for example
  `good_code=0000`, which makes the failed-steps search faster (copy it from one good step's record
  in Splunk). For the names themselves there is no default: a source left unset offers none of its templates, and
  one source or one template of the site's own with `offer_to_agent` is required. While `splunk_search` is listed (and only then) the chart renders
  the agent's `TOOL_RESEARCH_SPLUNK_URL` and secret, the gateway's `SPLUNK_GATEWAY_AGENT_SECRET`,
  its `smf.json` names file, and an ingress rule for agent pods on the gateway's
  NetworkPolicy. Validate, deploy and the chart refuse `splunk_search` without the Splunk gateway
  (`SPLUNK_GATEWAY_ENABLED=true`), without the Secret, with neither an SMF block nor such a template, with a block whose keys
  or values fall outside those rules or an index the gateway may not search, or with `AGENT_NETWORK_POLICY=false` or
  `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES` set: the caller paths of ADR-0012 D3 guard (c)
  are closed for this tool as for z/OS reads, so with it listed no agent ServiceMonitor is
  deployed and no monitoring namespace reaches the agent port (metrics stay on in-namespace).
  Whenever `TOOL_RESEARCH_SPLUNK_SECRET` is set, listed or not, validate and deploy
  also refuse a missing Secret or key, an `agent-secret` outside the shape (`E_TOOL_RESEARCH_SPLUNK_SECRET`) and, in bearer
  mode, one equal to Open WebUI's bearer (`E_TOOL_RESEARCH_SPLUNK_SECRET_REUSED`); no value or
  site name is shown. The call ceiling and timeout are site tunables
  (`TOOL_RESEARCH_MAX_SPLUNK_CALLS`, `TOOL_RESEARCH_SPLUNK_TIMEOUT_S`). For the SMF templates the
  planning prompt says to search one day unless the question needs a longer window, and to search
  again with more days when nothing is found. The second search counts against
  `TOOL_RESEARCH_MAX_SPLUNK_CALLS`: at 1 there is none, and an empty first search stays
  the answer. A release that changes this prompt needs a new
  [qualification](eval.md#tool-research-qualification) run for each model. The gateway-wide caps now
  count both callers: size them for both.
  <a id="splunk-searches-per-turn"></a>`TOOL_RESEARCH_MAX_SPLUNK_CALLS` takes 1 to 8 (default 2).
  Before setting 3 or more, look at the shared Splunk user's own search quota: its role's
  `srchJobsQuota` and disk quota hold every caller's searches together, and dashboards or
  alerts running as that user count too. The gateway starts at most 3 searches at once for the
  agent, or the site's `limits.max_concurrent_total` ([Splunk side](#splunk-gateway-deploy)), whatever this key says; a
  further one waits for a slot. ADR-0017 D6 offers no Splunk tool before the [long
  answer check](#long-answer-check) and an approved operation deadline, and validate, deploy, the chart and the agent's
  start-up refuse `splunk_search` until both hold: `LONG_ANSWER_CHECK_PASSED=true` (chart
  `toolResearch.splunk.pacedCheck`) and an operation deadline above 300 s. The recorded check lifts D6's interim rule, so the
  operation deadline's bound is the Route's ([paced lift](agent.md#tool-research-paced-lift)).
  To switch the tool on, in order: set `ROUTE_TIMEOUT_S` to 302 or more, deploy, and pass the check; set
  `LONG_ANSWER_CHECK_PASSED=true` and
  `TOOL_RESEARCH_DEADLINE_S` above 300 and below the route (the mode's own deadline, so no other
  request's deadline changes), with the keys above, and deploy; run the
  [qualification](eval.md#tool-research-qualification) with the tool; then add
  `splunk_search` to `TOOL_RESEARCH_TOOLS`, validate and deploy. Without the record the keys
  above can be set and are written, and render nothing. Field names in the SMF keys follow the gateway's one rule
  (`site_field_names` in `src/rosetta/gateways/smf_templates.json`): validate and deploy
  refuse exactly the names the gateway refuses (search keywords, index and time modifiers, the
  templates' own names except a field's own output name); the chart checks the shape only, so on a
  helm-direct install a refused name renders and the gateway then refuses to start. The agent reads the
  gateway's template list once at start-up: restart the agent after the gateway is Ready (as for
  the z/OS bridge), or the mode starts with an empty catalogue and is refused. Rotation: change
  the Secret, then restart the agent and the gateway.
- **The GitLab reads (`read_file`, `read_job_log`, ADR-0017 D4; ADR-0014 D4 as amended).** The
  agent becomes the GitLab gateway's second caller, `service:rag-agent`, served only these two
  tools: one text file of a project by its exact path, or the end of one CI job's log. Keys:
  `TOOL_RESEARCH_GITLAB_SECRET` (chart `toolResearch.gitlab.secretName`) names an
  operator-created Secret with data key `agent-secret` (at least 32 of A-Z a-z 0-9 _ -), the
  agent's own bearer at the gateway, read by the agent and the gateway pods; it is never
  `GITLAB_GATEWAY_SECRET`, `TOOL_RESEARCH_SPLUNK_SECRET`, the mode's or a z/OS read's Secret.
  While `read_file` or `read_job_log` is listed (and only then) the chart renders the agent's
  `TOOL_RESEARCH_GITLAB_URL` and secret, the gateway's `GITLAB_GATEWAY_AGENT_SECRET`, and an
  ingress rule for agent pods on the gateway's NetworkPolicy. Validate, deploy and the chart
  refuse either tool without the GitLab gateway (`GITLAB_GATEWAY_ENABLED=true`), with
  `AGENT_NETWORK_POLICY=false` or `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES` set (the caller
  paths of ADR-0012 D3 guard (c) are closed as for z/OS reads, so with a GitLab read listed no
  agent ServiceMonitor is deployed and no monitoring namespace reaches the agent port), without
  the Secret, with the Secret named as another of those Secrets,
  or without `OPENWEBUI_OIDC_ALLOWED_ROLES`. No name or value is shown. The call ceiling and timeout are site tunables
  (`TOOL_RESEARCH_MAX_GITLAB_CALLS`, `TOOL_RESEARCH_GITLAB_TIMEOUT_S`). The call ceiling
  takes 1 to 12 (default 2). More reads are
  reachable only together with `TOOL_RESEARCH_MAX_STEPS` (default 6, at most 30; each read takes a
  planning call), `TOOL_RESEARCH_MAX_SOURCE_CALLS` (all sources together, default 12, at most 30) and `TOOL_RESEARCH_STAGE_BUDGET_S`
  (default 20 s, one budget for the whole stage, checked before each call): at 20 s six steps
  fit only if each takes under 3.3 s, and one read may wait its 30 s timeout
  ([rounds that fit](agent.md#rounds-that-fit), arithmetic only). The gateway, not the key, protects GitLab: the
  agent is one caller there, held to 4 calls in flight and 120 a minute for all its users
  together, and a turn reads one file or log at a time (with [several reads per step](#reads-per-step)
  on, `TOOL_RESEARCH_GITLAB_IN_FLIGHT` more). A read over the calls in flight waits for a slot; one that
  got none in half its time (`busy`), or is over the rate (`rate_limited`), is an `unavailable`
  observation, counted and not retried, so at six
  reads a turn about 20 turns a minute read before reads come back unavailable. The
  gateway-wide caps count both callers: size them for both. More observations need more of the
  model window: each block's header and frame sit outside the share its text is cut to, so a
  turn holding the most blocks needs about 2,300 tokens of room after the reserves (about 1,600
  before the wider ceilings, by the fallback count on synthetic text); below that the answer is
  refused with `prompt_budget_exceeded` instead of cut. No block is dropped whole today. The
  shipped window leaves far more; a site that serves a window near the reserves should keep the
  call keys low. Whenever `TOOL_RESEARCH_GITLAB_SECRET` is set,
  listed or not, validate and deploy read the Secret before any change and refuse a missing
  Secret or key, an `agent-secret` outside the shape (`E_TOOL_RESEARCH_GITLAB_SECRET`), in bearer
  mode one equal to Open WebUI's bearer, and in either mode one equal to the gateway's
  `gitlab-token` (`E_TOOL_RESEARCH_GITLAB_SECRET_REUSED`): the agent holds a caller credential for
  the gateway, never a GitLab token. No value is shown. The agent checks the shape again when it
  starts and the gateway the difference from Open WebUI's bearer. A helm-direct install skips
  validate: there a Secret that does not exist, or has no `agent-secret` key, leaves the one
  gateway pod unable to start, which takes the Team model's GitLab tools down too: create it
  before deploying. The agent reads the tools the gateway lists for it once at
  start-up: restart the agent after the gateway is Ready, or its catalogue is empty and every
  tool-research turn is refused until it restarts. Rotation: change the Secret, then restart the agent and the gateway.
- **Refused by validate, deploy and the chart render**, with fixed messages and before any change:
  a tool without the mode switch; a name outside the catalogue (also while the mode is off);
  a z/OS tool (`dataset_read`, `member_list`, `dataset_list`, `dataset_lines`, `job_status`, `jes_spool_read`) without
  `ZOS_READ_ENABLED=true`; a z/OS tool that the
  bridge's `ZOS_READ_ENABLED_TOOLS` (`dataset_read` when unset) does not name, which would leave the
  agent nothing to offer: add the tool to that list or remove it from `TOOL_RESEARCH_TOOLS`; a
  tool without `TOOL_RESEARCH_PIPE_SECRET`;
  that Secret named as any z/OS read Secret or as the audit-key Secret; with z/OS reads on,
  a `TOOL_RESEARCH_AUDIT_SECRET` that is not the read's; with z/OS reads off and Open WebUI
  on, a tool without `TOOL_RESEARCH_AUDIT_SECRET`. Validate and deploy also read the Secrets
  before any change: a missing or empty key, a `pipe-secret` value outside the shape
  (`E_TOOL_RESEARCH_PIPE_SECRET`), and the value of the z/OS read's Pipe secret
  (`E_TOOL_RESEARCH_PIPE_SECRET_REUSED`) are refused; no value is shown. The two values are
  compared on live runs with the mode on (`TOOL_RESEARCH_ENABLED=true`; not in a dry run), whenever both
  `TOOL_RESEARCH_PIPE_SECRET` and `ZOS_READ_PIPE_SECRET` are set,
  with z/OS reads on or off, because both travel in one header: two named Secrets that hold
  one value are refused with reads off too, not only once reads are switched on. While
  `ZOS_READ_PIPE_SECRET` is unset, or names a Secret that does not exist yet, there is no
  value to compare, and the first run that has both values is the one that refuses an equal
  pair. The mode alone, with
  no tool, is accepted without any Secret and lists no entry. The z/OS tool's guards are the
  z/OS read's own, so
  every refusal of [z/OS reads](#zos-read-deploy) applies unchanged: the groups in
  `ZOS_TOOL_GROUPS`, no Route to the agent (the chart renders none and the Route exposure
  check refuses one, ADR-0018), the agent NetworkPolicy on with no extra namespace,
  the Pipe secret and the audit key.
- **When the entry is listed.** Only while the agent can run the mode: the mode on, a tool
  listed, and every listed z/OS tool registered by the bridge (each listed z/OS tool in `ZOS_READ_ENABLED_TOOLS`; `member_list` there also needs
  `ZOS_READ_LIBRARY_ALLOWLIST`, and `job_status` or `jes_spool_read` there a JES prefix list, unless
  [the security product decides](#zos-no-lists)). The bridge may register `member_list` with it unlisted
  here: the agent starts cleanly and never calls it. `manuals_search` is the agent's own retrieval and needs no
  registration. The mode alone is accepted and lists no entry: the agent then offers nothing
  and refuses every tool-research turn. A list with a z/OS tool the bridge's list does not name
  is refused (above), because the agent offers the whole list or none of it.
- <a id="tool-research-job-tools"></a>**The job tools** (`job_status`, `jes_spool_read`; ADR-0017
  and ADR-0012 amendments proposed 2026-12-20, pending the maintainer). Off unless listed; no key of
  their own. To turn them on: name them in `ZOS_READ_ENABLED_TOOLS` with
  `ZOS_READ_JES_JOBNAME_PREFIXES` and/or `ZOS_READ_JES_OWNER_PREFIXES` (the jobs the read-only
  id may look at), run the site probe with `--job-id <JOBnnnnn>` of one such job (below), then
  add them to `TOOL_RESEARCH_TOOLS`, run `sh scripts/airgap/qualify_tools.sh --tools
  job_status,jes_spool_read`, and `airgap:deploy`. A status and a log of one job are two z/OS
  calls, which is the default `TOOL_RESEARCH_MAX_ZOS_CALLS` (2, at most 20), and step 0 counts
  as one when `dataset_read` is listed: a job question usually needs the key raised, to 4 for
  example. What they read: one exact job's status line (by id, or by exact name and owner), and
  one exact job's `JESMSGLG` or `JESYSMSG`, the DD found in the bridge's own listing of the
  job, a long log cut to its first and last lines. What they never read: `JESJCL`, `SYSPRINT`,
  `SYSOUT` or any other spool file, a job off the prefix lists, a wildcard or prefix listing of
  jobs; nothing is submitted, held, released or purged. The agent sends a job only when the
  question, an excerpt or the text of a read this turn made names it (never the earlier-reads
  list or a read's target); the bridge's prefix lists decide the rest.
  **Check first:** whether a site's FTP server answers `SITE FILETYPE=JES` for the read-only id
  (some JES3 systems, or an id without the JES interface, do not) is known only once the probe
  has run. Where it does not, the site
  probe's `zos.jes_interface_level2` check reads `fail` with reason `jes_refused` and the
  server's reply code (the other JES checks `inconclusive`), and every job call of a turn reads
  `unavailable`, stated in the answer's read list as "the z/OS JES interface is unavailable":
  take the tools off `TOOL_RESEARCH_TOOLS` until the z/OS team enables the JES interface for the
  id. When `zos.jes_filters` reads `fail` (`not_confirmed`; accepted 2026-12-25), the read-only id may not
  change the filters in `settings`: a question by name and owner then shows only the jobs that z/OS still lists, as a list that
  may be incomplete, or reads `unavailable`; ask by the job id. The security product decides that (RACF: READ to `ISFCMD.FILTER.OWNER`, `ISFCMD.FILTER.PREFIX`
  and `ISFCMD.DSP.*` in class `SDSF`). `zos.jes_spool_mapping` reports whether the id the listing gives `JESMSGLG` holds the job
  log on this server; when it does not, keep `jes_spool_read` off. Its `job_id_form` (`JOB+5`,
  `J+7`) and `completion_form` (`code`, `text`, `none`, `not_understood`) say how this server writes that
  job's row. [What a job list leaves out](agent.md#zos-job-list) is said in it. The server's own limit on
  one list (`JESENTRYLIMIT`, 200 entries unless the z/OS team changed it) is theirs to raise.
- <a id="dataset-list"></a>**Finding a library by a pattern** (`dataset_list`; ADR-0012 and ADR-0017 amendments accepted 2026-12-24).
  Off unless listed; no key of its own. The planner may then ask for the names that fit a pattern such as
  `PAY1.**.PARMLIB`, list the members of one of them, and read one.
  - *To turn it on:* add `dataset_list` to `ZOS_READ_ENABLED_TOOLS` and to `TOOL_RESEARCH_TOOLS` (best together with
    `member_list` and `dataset_read`), and set `TOOL_RESEARCH_MAX_ZOS_CALLS` to 4 or more: each list and each read is one call, and
    the default of 2 ends before the read. Run `sh scripts/airgap/qualify_tools.sh --tools
    dataset_read,member_list,dataset_list`, then `airgap:deploy`.
  - *What a user can ask:* the first qualifier must be written out. A pattern such as `*.PARMLIB` is refused before any call.
  - *What a user sees:* with [lists](#zos-read-deploy), only names that the lists permit, and how many others fit, without their names.
    Where [the security product decides](#zos-no-lists), **every cataloged name that fits, also of data sets that the z/OS user may not
    read**; reading one is still decided by the security product. If names say too much at your site, leave the tool off or keep the lists.
  - *What z/OS does:* it searches the catalog and reads the volume entry of each name found. Nothing is recalled or mounted: the bridge switches both off for the
    session first, and sends no list if z/OS does not confirm it. The answer then says that the read was not used, and the bridge's log has
    `mcp bridge: SITE <setting> unconfirmed`: ask the z/OS team why the FTP server refuses that setting.
  - *Bounds:* `zos.max_listing_lines` and `zos.max_read_bytes` of [limits.yaml](#limits-file), and 8 of the 15 seconds of a call. A list
    that was cut says so. If that happens often, ask with a narrower pattern.
  - *Refused lists:* where the security product decides, z/OS gives one reply for "nothing fits" and "not permitted", so a list that brings nothing counts as one
    [refused name](#zos-no-lists).
  - *First test:* ask "which data sets fit <first qualifier>.**.PARMLIB?" with a first qualifier of yours, and compare the names with
    ISPF option 3.4 for the same pattern. A line "Lines left out" means that the server writes a row in a form the bridge does not know: send the
    number and the kind of data set, not the names.
  - *To turn it off:* remove the name from both keys and re-run `airgap:deploy`.
- <a id="dataset-lines"></a>**Looking inside a long data set** (`dataset_lines`; ADR-0012 and ADR-0017 amendments accepted 2026-12-24).
  Off unless listed; no key of its own. The planner may then ask for the lines of one data set or
  member that hold a text, or for its lines from a number on, where an ordinary read returns only the start.
  - *To turn it on:* add `dataset_lines` to `ZOS_READ_ENABLED_TOOLS` and to `TOOL_RESEARCH_TOOLS`, together with `dataset_read`.
    Each search is one z/OS call, so set `TOOL_RESEARCH_MAX_ZOS_CALLS` to 4 or more: the default of 2 is one read and one search. Run
    `sh scripts/airgap/qualify_tools.sh --tools dataset_read,dataset_lines`, then `airgap:deploy`.
  - *What may be searched:* exactly what `dataset_read` may read, by the same lists or the same security product, with the same user. No
    data set is recalled that a read would not recall. Passwords and keys are hidden as in a read, and a search does not find them.
  - *What is looked for:* 1 to 3 plain texts of 2 to 64 characters. Upper and lower case count as the same, and no character is a wildcard.
    A text with characters outside the bridge's code page (`ZOS_FTP_ENCODING`) is refused before z/OS is asked. The answer never says that a text
    is missing where that cannot be judged: when lines hold characters outside that code page, or when a text that was not found is
    right-to-left or holds a character that the answer then names: `the characters ! | ¢ [ ] ^ and ¬ may arrive from z/OS as other ones`.
    *Known limit:* with a Turkish, Greek or Central European code page, `cp1252` or `iso8859-15`, a few accented letters typed as a letter
    and a separate accent are not found when the data set holds them in the other case; the answer then says that the text is missing.
  - *What comes back:* each line that holds a text, with its number and the 3 lines before and after it, up to 200 lines or
    the room of `zos.max_read_bytes`; then how far was looked, how many lines were found and where to go on.
  - *How far it looks:* FTP sends a data set only from its start, so each search reads from line 1, up to `zos.max_log_scan_bytes` of
    [limits.yaml](#limits-file) (16 MiB, about 200,000 lines of 80 characters) and for 8 of the 15 seconds of a call. A search that
    stopped there says so, and does not say that the text is missing. If answers often stop at the bytes, raise that limit; if they
    stop at the time, raise `ZOWE_MCP_TIMEOUT_S`.
  - *What z/OS sees:* one logon and one read for each search, as for a read. A search that stops early closes the connection; it sends no
    `ABOR`, and the next call logs on as every call does. The FTP server may write a message about a transfer that did not end.
  - *First test:* take a listing of which you know a line far down, ask for a word of that line, and compare the number and the text with
    ISPF. Then ask for a word that is not there: the answer must name the last line of the data set as looked through.
  - *To turn it off:* remove the name from both keys and re-run `airgap:deploy`.
- **Before turning it on.** Each tool is switched on only after its qualification receipt
  (ADR-0017 D8), and a change of `TOOL_RESEARCH_PLAN_EFFORT` needs a new one
  ([planning effort](#tool-research-plan-effort)): `sh scripts/airgap/qualify_tools.sh --tools <the tools to be listed>` (Task entry:
  `sh scripts/tools/run-task.sh airgap:qualify-tools -- --tools <the tools to be listed>`), read-only,
  works with the mode still off, and exits 0 only when every row meets the thresholds
  ([tool-research qualification](eval.md#tool-research-qualification)). Exit 0 is necessary,
  not sufficient. Still owed before the switch: the maintainer's approval of the thresholds
  (until then every receipt says `thresholds` `proposed`, and an exit 0 qualifies nothing);
  the [long answer check](#long-answer-check) at the site (D8), recorded with the receipt; and, before the run, the agent container's memory
  headroom, because the run loads a second agent app in that container (about 165 MB measured
  in process with a mock model; a container that runs out of memory restarts, serving
  included). The run calls the site's model about 20 times per pass on the pod's own gateway
  key. For `dataset_read` only: z/OS reads are deployed and their probes
  pass ([z/OS reads](#zos-read-deploy)). The manuals search needs none of that. The agent
  refuses to start unless `REQUEST_DEADLINE_S` is above zero and its stage budget (20 s) and
  the answer reserve (232 s) together stay strictly below it, whatever tools are listed.
  Validate, and deploy before any change, refuse a selection outside that bound with a fixed
  message that names the keys, so the rollout is never started with it. A
  `REQUEST_DEADLINE_S` from 253 to 299 passes, the chart's 270 s (the key unset) included,
  with `dataset_read`, `manuals_search`, both, or no tool. Those figures are the defaults:
  the stage budget, the reserve and the mode's own deadline are [site tunables](#site-tunables)
  (`TOOL_RESEARCH_STAGE_BUDGET_S`, `TOOL_RESEARCH_ANSWER_RESERVE_S`,
  `TOOL_RESEARCH_DEADLINE_S`), and the check reads each as the agent pod will hold it, the
  operator's value when the key is set and the agent's default otherwise
  (`tunables.effective`; tests drive this rule and the agent's own with one table). Its
  refusal shows the seconds in effect. With `TOOL_RESEARCH_DEADLINE_S` set, the sum must stay
  strictly below that deadline instead, and the refusal names that key. A sum that reaches
  the highest deadline that can be set (299 s, or one second below `ROUTE_TIMEOUT_S` with
  `LONG_ANSWER_CHECK_PASSED=true`) fits under none, so its refusal names the two keys
  of the sum and advises no deadline. With `TOOL_RESEARCH_DEADLINE_S` set and `REQUEST_DEADLINE_S=0`
  (no request deadline), the refusal asks for a request deadline above 0; when
  `TOOL_RESEARCH_DEADLINE_S` is itself at or below the sum, the next run refuses again and
  names that key.
  The rule is ADR-0017 D2's, decided 2026-12-08.
- **Manuals and z/OS ceilings.** Measured [site tunables](#site-tunables) of the agent:
  - `TOOL_RESEARCH_MAX_ZOS_CALLS` (1 to 20, default 2): z/OS calls of a turn, dataset reads,
    member lists, line searches and data set lists alike, step 0's included.
  - `TOOL_RESEARCH_MAX_SOURCE_CALLS` (1 to 30, default 12): the reads of z/OS, Splunk and GitLab
    together, step 0's included. For a turn of many reads raise this key, the source's own,
    `TOOL_RESEARCH_MAX_STEPS` and `TOOL_RESEARCH_STAGE_BUDGET_S` together: the budget ends a turn
    whatever the other three allow, and the time kept for the answer is never spent on reads.
    More reads do not bring more refused names: the bridge's count of them stands
    (`zos.max_refused_names` of [limits.yaml](#limits-file)).
  - `TOOL_RESEARCH_MAX_SEARCHES` (1 to 4, default 2): model-written manuals searches of a
    turn, apart from the first retrieval.
  - `TOOL_RESEARCH_LISTING_ROWS` (1 to 100, default 50): rows kept of one `member_list` result, newest changed
    first, or of one `dataset_list` result, by name; later planning calls and the answer see the same rows.
- **How long a turn investigates.** No tool timeout is counted at start-up, because a call
  still running when the answer's reserved time begins is no longer awaited: the answer
  lists it as not finished and is written from what is held. The investigation therefore has
  `REQUEST_DEADLINE_S` less 233 s (the default reserve and its 1 s guard) from the start of
  the request, the first retrieval included: 37 s at 270, 66 s at 299, 20 s at 253. A read may take the bridge timeout (15 s). A
  search may take its embed and Qdrant timeouts (60 + 30 s, and 5 s more with rerank on),
  longer than the investigation at any accepted deadline, so a search that slow is always
  cut. A search whose embed or Qdrant call fails or times out before that point still ends
  the turn with the fixed retrieval failure, as a failed first search does
  ([agent contract](agent.md#tool-directed-research)).
- **Turning it on.** Create the entry's Secret, without the trailing newline that the
  preflight refuses:
  `openssl rand -hex 32 | tr -d '\n' | oc -n <ns> create secret generic tools-pipe --from-file=pipe-secret=/dev/stdin`,
  and set `TOOL_RESEARCH_PIPE_SECRET=tools-pipe`. With z/OS reads off, also create the
  audit-tag key
  (`openssl rand -hex 32 | oc -n <ns> create secret generic tools-audit --from-file=audit-key=/dev/stdin`)
  and set `TOOL_RESEARCH_AUDIT_SECRET=tools-audit`. Set `TOOL_RESEARCH_ENABLED=true` and
  `TOOL_RESEARCH_TOOLS` to `dataset_read`, `manuals_search` or both, comma-separated
  (`TOOL_RESEARCH_TOOLS=dataset_read,manuals_search`), run `airgap:validate` (the summary
  gains a "Tool research" line with the tool list) and `airgap:deploy`.
- **A deployment that already lists a tool.** It must add one thing: the mode's
  Secret (the first command above) and `TOOL_RESEARCH_PIPE_SECRET`. Until then validate and
  deploy stop before any change with "TOOL_RESEARCH_TOOLS lists a tool without
  TOOL_RESEARCH_PIPE_SECRET: ... Create the Secret (key pipe-secret) and set it, or clear
  TOOL_RESEARCH_TOOLS". The guards and the tag stay as they were; what stops a
  tool-research read changes (above), and with `manuals_search` alone listed a
  tool-research turn no longer makes the read an ordinary turn makes: it reads a dataset
  only while `dataset_read` is listed. This rule is the build's, pending the maintainer's approval (ADR-0017 D4). During that deploy, between the agent's
  rollout and the install of the new docs Pipe, questions are answered as before the deploy.
- **Check after.** In this order:
  1. The agent rollout finishes (`oc -n "$NAMESPACE" rollout status deploy/rag-agent`). A pod
     that does not start names the refused Setting in its log.
  2. Both sides carry the switch:
     `oc -n "$NAMESPACE" set env deploy/rag-agent --list | grep TOOL_RESEARCH` shows the mode,
     the tool list and `TOOL_RESEARCH_ENTRY_SECRET` as a reference to the Secret (never its
     value), and the same command on `deploy/rag-openwebui` shows `RAG_TOOL_RESEARCH=true`
     and `RAG_TOOL_RESEARCH_ENTRY_SECRET` as the same reference.
  3. The agent's start-up log line `tool_research_catalogue` has `tools` equal to `listed`.
     With `tools=0` and a tool listed the line also carries `reason`, one fixed word
     ([agent](agent.md#tool-directed-research)): `bridge_tools_unreadable` means the bridge's
     tool list could not be read when the agent started, `zos_tool_not_registered` that it does
     not register a listed tool (a deployment made outside validate); the mode stays refused until the
     agent restarts (`oc -n "$NAMESPACE" rollout restart deploy/rag-agent` once `rag-mcp-ftp`
     is Ready). With `manuals_search` alone no bridge is asked.
  4. A signed-in user in a permitted group asks, at any level, about an allowlisted dataset. The answer starts
     with the agent's list of calls, and the final status carries the z/OS observation part. A user outside the groups gets an
     answer from the manuals to the same question. When the permitted user does too, repeat checks 1 to 3 and look at
     [the groups](#tool-groups): the answer itself does not say why nothing was read. For a user outside a source's groups the agent's log does, in codes
     (`"action":"tool_permission"` with `source` and `reason`, or `"action":"user_groups"`).
- **Rotating the mode's secret.** Both pods read it from their environment at start. Replace
  the value (same shape, no newline; never the z/OS read's value):
  `openssl rand -hex 32 | tr -d '\n' | oc -n <ns> create secret generic tools-pipe --from-file=pipe-secret=/dev/stdin --dry-run=client -o yaml | oc -n <ns> apply -f -`,
  then `oc -n <ns> rollout restart deploy/rag-agent deploy/rag-openwebui` and wait for both.
  Between the two restarts the values differ: every question is answered, and nothing live is read. Run `airgap:validate` after replacing the
  value: it refuses the z/OS read's value here. Rotating the z/OS read's Pipe secret
  ([z/OS reads](#zos-read-deploy)) does not touch tool research: the docs Pipe does not send that secret while a tool is
  listed, so users keep reading z/OS through that window (above).
  Rotating the mode's audit-tag key (z/OS reads off) breaks the link to earlier tags; restart
  `deploy/rag-openwebui` only.
- **Turning it off.** Remove both keys (or set `TOOL_RESEARCH_ENABLED=false` and clear
  `TOOL_RESEARCH_TOOLS`) and re-run `airgap:deploy`. The three levels stay and answer from the manuals. Turning z/OS reads off needs
  `dataset_read` removed from `TOOL_RESEARCH_TOOLS` first, and, when `manuals_search` stays
  listed, `TOOL_RESEARCH_AUDIT_SECRET` set; validate refuses otherwise. Naming the read's
  former audit Secret and data key there keeps each user's tag; a new key starts new tags.

<a id="live-evidence"></a>
**Live evidence in the answer prompt.** Off by default. One optional `airgap.env` key, a
[site tunable](#site-tunables) of the agent: `ANSWER_OBSERVATION_EVIDENCE_ENABLED`
(`true`/`false`). Unset renders no variable: manifests, release values, the output of
validate and deploy, and every prompt are unchanged. With it on, an answer prompt that holds a
live observation (a z/OS read, a Splunk search or a GitLab read, from tool research or a
Docs-chat z/OS read) states the excerpts and the observations together as its evidence, so the
model may answer from an observation that no excerpt explains instead of declining; an
observation is still never a citation, and an answer resting on observations alone stays an
unverified draft ([agent contract](agent.md#live-evidence)). A turn without an observation is
unchanged. Before switching it on, run the
[qualification](eval.md#tool-research-qualification) with the key set in the agent's
environment: the rows where only the observation answers then gate the run. Going back:
remove the line and re-run `airgap:deploy`.

<a id="tool-research-without-excerpts"></a>
**Tool research when the manuals have nothing.** Off by default. One optional `airgap.env`
key, a [site tunable](#site-tunables) of the agent: `TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED`
(`true`/`false`), which needs `ANSWER_OBSERVATION_EVIDENCE_ENABLED=true`: validate, the
mapper and the agent's start-up refuse it true without that key
(`TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED=true needs ANSWER_OBSERVATION_EVIDENCE_ENABLED=true`),
since only that key's wording lets an answer rest on what was read alone. Unset renders no
variable, and every turn, prompt, call and client text is unchanged. With it on and a source
tool (`dataset_read`, `member_list`, `dataset_list`, `dataset_lines`, `job_status`, `jes_spool_read`, `splunk_search`, `read_file`, `read_job_log`) in
`TOOL_RESEARCH_TOOLS`, a tool-research turn whose first retrieval finds no usable excerpt still
makes step 0 and plans, a model-written manuals search that adds nothing no longer ends the
loop while a source can still be called (the search is then not offered again in that turn),
and a turn that read text is answered from it, with no citation (an empty z/OS member, GitLab
file or job log, or a list that matched nothing, is no text, whatever cap lines the
bridge, the gateway or the agent added; a Splunk search with no row is a finding). A turn whose reads brought
no text ends with the same no-evidence text as with the key off, opened by the list of the
reads it made ([agent contract](agent.md#tool-directed-research)). With `manuals_search` the only tool
listed the key changes nothing. Cost: a question the manuals cannot answer now takes up to
`TOOL_RESEARCH_MAX_STEPS` planning calls and its source calls, within the same ceilings and
stage budget. Before switching it on, run the
[qualification](eval.md#tool-research-qualification) with both keys set: the rows with no
excerpt then gate the run. Going back: remove the line and re-run `airgap:deploy`.

<a id="earlier-reads"></a>
**Earlier reads named to the tool-research planner.** Off by default. Two optional
`airgap.env` keys, [site tunables](#site-tunables) of the agent:
`TOOL_RESEARCH_EARLIER_READS_ENABLED` (`true`/`false`) and
`TOOL_RESEARCH_EARLIER_READS_MAX` (1 to 24, default 12). Unset renders no variable:
manifests, release values, the output of validate and deploy, and every prompt are unchanged.
With the first on, each planning call of a follow-up tool-research turn also lists the reads
that earlier answers of the chat state in their ledgers (source, tool, target, outcome, time and [age](agent.md#reading-age)),
at most the second key's count of the newest, so the planner can read again a member an earlier
answer read without the user typing its name. Names and outcomes only: no earlier read's text,
which a follow-up still has to read again. The list authorises nothing: the tool list, the
ceilings and each source's allowlist decide every read as before
([agent contract](agent.md#tool-directed-research)); only reads of tools, Splunk templates and
GitLab projects this request offers are listed. Where the security product alone decides which
data sets are read, a listed data set counts as named by the user, so the planner may ask for it,
or for another member of that library, again (accepted 2026-12-25). The cost is a longer planning prompt on
follow-ups (one line per listed read, computed once per turn), and at most one more prompt count
per planning step: when the prompt with the list does not fit, the prompt without it is counted
and sent, and that count is never started once the stage budget is spent. With
`LLM_TOKEN_COUNT_SOURCE` counting by request, that is at most one more tokenizer request per
planning step. Before
switching it on, run the [qualification](eval.md#tool-research-qualification) with the key set
in the agent's environment: its follow-up rows then gate the run. Going back: remove the lines
and re-run `airgap:deploy`.

<a id="reads-per-step"></a>
**Several reads per tool-research planning step.** Off by default
([ADR-0017](adr/0017-tool-directed-research.md#proposed-amendment-several-reads-per-planning-step),
proposed, pending the maintainer). Five optional `airgap.env` keys, [site tunables](#site-tunables)
of the agent. Unset renders no variable: manifests, release values, the output of validate and
deploy, every prompt and every call are unchanged.

- `TOOL_RESEARCH_READS_PER_STEP` (1 to 8, default 1). Above 1 the planning prompt offers a second
  reply form that names up to that many reads, and the reads of one step run at the same time.
  A question several reads deep then needs a planning call per level instead of one per read.
  Every ceiling stands: `TOOL_RESEARCH_MAX_STEPS` and the per-source call ceilings bound a turn
  as before, and each read of a step counts.
- `TOOL_RESEARCH_ZOS_IN_FLIGHT` and `TOOL_RESEARCH_SEARCHES_IN_FLIGHT` (default 2),
  `TOOL_RESEARCH_SPLUNK_IN_FLIGHT` and `TOOL_RESEARCH_GITLAB_IN_FLIGHT` (default 1), each 1 to 8:
  the further reads of tool-research steps one agent pod has in flight per source, for all its
  users together. The first read of a step takes no slot, so a step of one read is made as with
  the first key at 1, whatever other users ask; each further read of the step waits its turn,
  no longer than the stage budget leaves, and is not made when that runs out. What the keys
  bound is what several reads per step add, per pod and per source; beside it every concurrent
  turn may have one more read in flight, as today, and nothing here bounds those.
  A further z/OS read keeps its slot until the agent's request to the bridge has ended (the
  bridge answered or failed, or the agent's client gave up: each wait of the request is at
  most `ZOWE_MCP_TIMEOUT_S`, default 15 s, and a connection that cannot be made is tried
  `HTTP_CONNECT_RETRIES` more times), not until its turn stops waiting for it (the
  read's timeout, the answer reserve, a client that left). The bridge closes the FTP session
  before it answers, so one pod never has more of the agent's requests to the bridge for further
  reads in flight than the key. The cost is that one read that hangs holds back the further
  z/OS reads of that pod
until its request ends: they wait, are not made when their stage's time runs out, and steps
  of one read go on. The agent then logs
  `tool research zos read outlived its step and keeps its slot of further reads until it ends (N of K kept so)`.
  Two things stay outside the key. The reads that take no slot (a step's first read, also one
  a turn left behind) are not counted, as with the first key at 1. And a bridge call ends at its
  own total deadline, the agent's timeout counted from the call's arrival at the bridge
  ([call deadline](#zos-call-deadline)), so its session outlives the agent's request only by the
  request's transit and the close; leave headroom under the FTP server's limit for that moment
  and for a server slow to end sessions closed on it. Splunk, GitLab and manuals
  reads give their slot back when the turn stops waiting: the agent cancels those requests
  itself and the gateways count the calls in flight themselves. The keys are read at start
  and used only with the first key above 1. What the defaults rest on: a z/OS read is one FTP
  session of the bridge's user, so keep that key times the agent pods, plus one session for
  each turn expected at once (a turn that left counts too),
under the site FTP server's sessions for one user, with headroom: on a stalled server a session
  outlives its request, and the further reads' sessions were measured at about twice the key,
  briefly three times in one run; the Splunk gateway holds the agent to 3 searches in
  flight (or the site's `max_concurrent_total`) and the GitLab gateway to 4 calls, for all pods and every read, first or further. A call
  over that waits at the gateway for at most half its time and then comes back as a
  `busy` observation that counts and is not retried. So these two keys no longer keep the
  gateways under their limits; they say how much of a queue one pod may build. Keep each at
  or under its gateway's limit: with one user at a time 2 or 3 lets the searches of a step run
  together, with many the default keeps the waits short.

Turn it on: set `TOOL_RESEARCH_READS_PER_STEP=3` (or another value) and re-run `airgap:deploy`.
Before that, run the [qualification](eval.md#tool-research-qualification) with the key set in the
agent's environment: its rows of several levels then gate the run and its valid-action rate
counts the new reply form. Check it: ask a tool-research question that needs several members; the
answer's ledger lists the reads in the order the planner named them, the turn's `turn_calls` log
line shows several tool entries with the same `step`, and its planning entries are fewer than its
reads ([turn record](agent.md#turn-record)). Turn it off: remove the line and re-run
`airgap:deploy`; the in-flight keys then do nothing.

<a id="source-call-times"></a>
**Where the time of the live reads goes.** One line per source, over whatever log you give it: the calls, the median
and the slowest time, and the part that took most of it. Numbers and fixed words only:

```sh
oc logs deploy/rag-agent --since=24h | oc exec -i deploy/rag-agent -- python3 -m rosetta.agent.turn_record
```

`oc logs deploy/...` reads one pod; with several, read them with the pods' label. "Not stated" is time no part
covers. A search that was refused and asked again shows as pauses; its `cause` is in the gateway's log
([logs](team-tools.md)).

<a id="tool-research-replan"></a>
**A tool-research step that made no call is planned again.** Off by default. One optional
`airgap.env` key, a [site tunable](#site-tunables) of the agent: `TOOL_RESEARCH_REPLAN_ENABLED`
(`true`/`false`). Unset renders no variable: manifests, release values, the output of validate
and deploy, and every prompt are unchanged. With it on, a planning reply that is not a valid
action, or whose every read the agent refused (a tool that is not offered, arguments that are not
permitted, a repeated read or search, a query a screen refuses but the trap screen, a tool whose
limit was reached), no longer ends the investigation while steps and stage time remain: the next
planning call is told, per such step, the fixed sentence the answer's ledger would state, and
plans again. Once in a row: a second such step ends the turn as it does today. Each replan is one
more planning call inside `TOOL_RESEARCH_MAX_STEPS`, `TOOL_RESEARCH_STAGE_BUDGET_S` and the
answer reserve; the trap screen's refusal and every bound still end the turn
([agent contract](agent.md#tool-directed-research)). Before switching it on, run the
[qualification](eval.md#tool-research-qualification) with the key off and with it on and
compare. Turn it off: remove the line and re-run `airgap:deploy`.

<a id="tool-research-guidance"></a>
**The tool-research planner is told the site's z/OS names and what was wrong with a request.** Off by
default. One optional `airgap.env` key, a measured [site tunable](#site-tunables) of the agent:
`TOOL_RESEARCH_GUIDANCE_ENABLED` (`true`/`false`). Unset renders no variable and every prompt is
unchanged. With it on:

- The planner sees the names of `ZOS_READ_LIBRARY_ALLOWLIST` and `ZOS_READ_DATASET_ALLOWLIST` that fit
  the question, at most eight, in your order. Only a member of `ZOS_TOOL_GROUPS` gets them. There is no
  second list to keep. Put the library the system searches first, first.
- After a wildcard, a name off the lists or a member that was not found it is told exactly that, with up
  to three close names, and goes on. Three such requests a turn that sent nothing to z/OS cost no read;
  a member that was not found does, and so does a job outside your job name prefixes. To try several libraries, raise `TOOL_RESEARCH_MAX_ZOS_CALLS` (2 by default).
- An answer whose z/OS read failed names what the lists offer.
- What may be read does not change: the bridge and the security product decide each read.
- With `ZOS_READ_DATASET_ALLOWLIST=security-product` there is no list, so names come from a
  [site map](#site-map) or not at all; the texts and the corrections work either way.

The names then stand in the agent pod's environment, as they do in the bridge's, and in the prompts sent to
the model. `TOOL_RESEARCH_REPLAN_ENABLED` has no effect while this is on. Before switching it on, run the
[qualification](eval.md#tool-research-qualification) with it off and on. To test it, ask for a member that is
only in your own library, naming the kind of library alone ("prog00 from parmlib"). Turn it off: remove
the line and re-run `airgap:deploy`.

<a id="tool-research-notes"></a>
**The tool-research planner sees the lines that matter and keeps notes.** Off by default. One optional
`airgap.env` key, a measured [site tunable](#site-tunables) of the agent: `TOOL_RESEARCH_NOTES_ENABLED`
(`true`/`false`). Unset renders no variable and every prompt is unchanged. With it on:

- Of a long read the planner sees the start and the lines that match the question, its own notes or another
  read, with how many lines are missing. Without it, it sees the first 4,000 characters. Every line of a read
  has its number there, which costs a few tokens a line.
- It may keep short notes on lines it was shown and sees them in its later steps. Nobody else sees them: not
  the reader, the answer model, the feedback store or a log.
- After a further search, the new excerpts are shown to it first.
- When the answer cannot hold every read whole, each gets a fair share, and the lines that match are kept. The
  lines of a cut read are marked as in the planner's view.

It makes no further read and moves no limit; planning replies become a little longer
(`TOOL_RESEARCH_PLAN_MAX_TOKENS`). Before switching it on, run the [qualification](eval.md#tool-research-qualification)
with it off and on. To test it, ask about a member whose deciding line stands near its end, and a
question that needs several long members; compare the reads made and the answer with the key off. Turn it off:
remove the line and re-run `airgap:deploy`.

<a id="investigation"></a>
**An investigation of one problem.** Off by default. One optional `airgap.env` key, a measured
[site tunable](#site-tunables) of the agent: `INVESTIGATION_READS` (0 to 30, 0 is off): the most reads of one round.
It needs tool research with a z/OS, Splunk or GitLab tool; without one the key does nothing, and validate says so in a notice. With it above 0, a
person at the [answer level](#owui-answer-levels) High starts a message with the word investigate (at Low and Medium the status above the answer says that an investigation needs High). The answer then shows a log of the possible causes and of every read
as it happens, and ends with a report whose lines come from those reads. `more` starts the next round, and `more: look at the volume` steers it
([how it works](agent.md#investigation)).

- **Time.** A round runs until `TOOL_RESEARCH_DEADLINE_S` less `TOOL_RESEARCH_ANSWER_RESERVE_S`. At the defaults that is
  short: raise the deadline, for example to 900, below `ROUTE_TIMEOUT_S`; from 300 on it needs the [long answer check](#long-answer-check). A round holds its place among the requests for all that time.
- **Load.** One read at a time, at most 20 of them z/OS reads. A Splunk search of a round leaves one place of the gateway free;
  with a total of one place it gets none. A round makes up to 20 model calls, each with the texts of the last step.
- **To test it,** set 10, deploy, and ask about a past problem whose cause is known: check the cause, that each line of the report stands
  in its member (one that says "of the part read" has another number there), and what is listed as not checked.
- **What it cannot do:** a wrong cause with lines that fit it can still get the best word. The report says so.
- **Turn it off:** remove the line and re-run `airgap:deploy`.

<a id="site-map"></a>
**A site map tells tool research where your libraries are.** Off without a file. The file names your systems
and their system symbols, your kinds of library (parmlib, proclib, ...) in search order, the members a site
job writes command replies to, and a few lines of conventions. It says where to look and permits nothing: the
bridge and the security product decide each read. It is the main source of names where
`ZOS_READ_DATASET_ALLOWLIST=security-product`; with lists, a library also has to be on them.

1. Copy `docs/site-map.example.yaml` to `site-map.yaml` beside `airgap.env` and write your names. Write them as in
   JCL, with symbols (`OPS.&SYSNAME..PARMLIB`: a period ends the symbol, so two stand before the next qualifier).
   Put a name that starts with `&` in quotes. A substring of a symbol is refused: give that text a symbol of its
   own in the file. Take the values from `D SYMBOLS` on each system.
2. In `airgap.env` set `SITE_MAP_FILE=site-map.yaml` and `TOOL_RESEARCH_GUIDANCE_ENABLED=true`. The file holds your
   library names: keep it where `airgap.env` is kept, not in a public place.
3. Run `airgap:validate`. Only validate and deploy check the file; ingest and the generations job do not read it. A file it cannot take is refused with the place in it. A name whose symbol a system does
   not define is a `WARN` line and is not used on that system.
4. Deploy, then check it in the pod:

   ```sh
   oc exec deploy/rag-agent -c agent -- python3 -m rosetta.agent.site_map_check
   oc exec deploy/rag-agent -c agent -- python3 -m rosetta.agent.site_map_check --read --system SYSA
   ```

   The first form asks z/OS for nothing. `--read` lists each library once and needs `member_list` in
   `ZOS_READ_ENABLED_TOOLS`. It prints places in the file, never a name. It stops after two libraries that were
   not given and says how to go on, because a name that does not exist or may not be read counts against a limit
   that all chats share. While the bridge still has to learn the site's name form (`auto`), one such name can cost
   up to four commands: read one library that works first, or set the form.
5. Ask "show me prog00 from parmlib". The list of reads under the answer shows the library that was read.

**What users see.** They may write the kind of library alone. A full name they write is read as written, and nothing
takes its place. When a model asks for the library a manual names (`SYS1.<KIND>`, or a name you list under the kind's
`manual_names`), the site's own is read instead, and the answer says so. A library that one of your own procedures
names is read as asked. If a question names no system, the last one the user named in that chat is meant, else your
`default_system`; without one the answer asks. At most three systems and six kinds are
shown for one question, and the text says how many more fit. Under the reads the answer says of which system the names
from the file are, and when that is the default. A system the file does not have is seen there: check that line. A library that was read or listed
since the bridge started does not count against the limit on refused names, until three members in a row were
not given from it, so a search through your usual libraries is safe. To let a turn try three libraries, set `TOOL_RESEARCH_MAX_ZOS_CALLS=3` or more (2 by default).

**Daily facts.** With `facts` in the file the planner knows the members in which a site job stores the replies to
`D IPLINFO`, `D SYMBOLS` and the like: one library per system, one member per command. The first line has to give
the system, the command, and the date and time with the offset from UTC (`SYSA D IPLINFO 2026-12-23T06:00+02:00`, or
`Z` for UTC); the rest is the reply as it came. The answer then says how old the reply is and when it is older than
`old_after_hours`; without such a time it says that the age is not known. Rosetta reads these members like any other and
never issues a command. The z/OS user needs READ to that library.

**Measure it.** [Score the first read](eval.md#site-map-first-read) with your own questions, per model, before and
after. Turn it off: remove `SITE_MAP_FILE` and re-run `airgap:deploy`.

<a id="tool-research-follow"></a>
**A job is read together with the members it uses.** Off by default. One optional `airgap.env` key, a
measured [site tunable](#site-tunables) of the agent: `TOOL_RESEARCH_FOLLOW_ENABLED` (`true`/`false`). It needs
tool research with `dataset_read` listed. With it on, one read of a question may bring a member and the members it
uses: procedures, INCLUDE and control members, the members a LOADxx or IEASYSxx names, the REXX members a REXX calls
([what is followed](agent.md#members-together)). The answer shows one line, and under it each name with
the place where it stands and whether it was read.

- **What z/OS sees.** At most 12 reads for such a call, one after another, each with its own logon and each decided by
  the bridge and the security product as before. The call counts as one under `TOOL_RESEARCH_MAX_ZOS_CALLS`, so a question
  makes 13 z/OS reads at most with the default of 2, and 17 with 6. Members counted, one question never makes more than 20
  z/OS reads and 30 live reads in all; the call takes fewer members when less is left. It ends at the first refused logon and at the second refused name.
  If the following of names itself fails, the answer says so and uses the one member; the agent's log then has `tool research follow call failed`.
- **Set `ZOS_FTP_MAX_SESSIONS` with it**, for example to 2 ([session cap](#zos-session-cap)). Without it there is no limit
  over all questions together, and no queue in which another person's read goes first.
- **Where the security product decides** ([no lists](#zos-no-lists)), also list `member_list` in `TOOL_RESEARCH_TOOLS` and `ZOS_READ_ENABLED_TOOLS`. z/OS gives
  one reply for a member that is missing and one that may not be read. With member lists, a procedure that
  stands in the third library of a `JCLLIB` is found with 5 logons, and each further one takes 1; nine names missing in one library
  take one try and one list. Without them, the call stops after two such replies.
- **How much was used.** The answer says of each member whether the model got it in full, in part, or not at all because there was
  no room. If members are often left out, the job is too large for the model's window: ask about one procedure of it.
- **Time.** The members share `TOOL_RESEARCH_STAGE_BUDGET_S` (20 s by default) with the planning calls. Names left when it
  ends are listed as not reached. Raise it if you see that often.
- **With a [site map](#site-map)** procedures are also looked for in your PROCLIB libraries, REXX members are found, and
  system symbols have values. Without one only `JCLLIB ORDER` and full names lead on.

Before switching it on, run the [qualification](eval.md#tool-research-qualification) with it off and on. To test it, ask
"which control members does the job in YOUR.JCL(JOBNAME) use?" and compare the list under the answer with the job. Turn it off:
remove the line and re-run `airgap:deploy`.

<a id="tool-research-plan-effort"></a>
**The reasoning effort of tool-research planning.** One optional `airgap.env` key, a measured
[site tunable](#site-tunables) of the agent: `TOOL_RESEARCH_PLAN_EFFORT` (`lowest`, `low`,
`medium`, `high` or `xhigh`). Unset, or `lowest`, every planning call of a tool-research turn
is sent at the lowest effort `LLM_REASONING_EFFORTS` lists, as before; unset renders no variable,
so manifests, release values, the output of validate and deploy, and every request are unchanged.
Set to an effort, every planning call (the first attempt and its length retry) is sent at it, and
its prompt-fit count and retry cap are taken at it. The answer call, research mode's planning,
answer selection and every other auxiliary call keep their efforts; `LLM_REASONING_EFFORTS` would
move the quick answer depth and those calls too. An effort `LLM_REASONING_EFFORTS` does not list,
and any effort with `LLM_EFFORT_TRANSPORT=none` (which sends none), is refused by validate,
deploy and the agent's start-up with a fixed message that names the keys; the chart schema refuses
a word outside the five. What a higher effort changes inside a planning call: its reasoning counts
against `TOOL_RESEARCH_PLAN_MAX_TOKENS` (default 8,192), and each call can take longer, while every
planning call of a turn shares `TOOL_RESEARCH_STAGE_BUDGET_S` (default 20 s). So a turn can end
with a reply cut by the length limit (`malformed_reply`, or `plan_length` with
`LLM_LENGTH_RETRY_ENABLED`), with `plan_timeout`, or stop planning early when the stage budget is
spent; if it does, raise those two keys. The start-up bound (stage budget plus answer reserve strictly
below the operation deadline) still holds. Nothing here is measured. A change of the key needs a
new [qualification](eval.md#tool-research-qualification) run: its receipt states the planning
effort (`plan_effort`). Turn it off: remove the line and re-run `airgap:deploy`.

**Patch policy and advisory switch-off (ADR-0007 P1).** The maintainer owns patching. Agents
prepare a monthly import of the latest upstream release as a dedicated pin-bump PR, carrying the
base and derived digests, the licence record, the re-run of every ADR-0007 condition, and an
upgrade of a PVC copy. Upstream fixes land only on its latest release. If a published High or
Critical advisory affects the running pin and stays unpatched for **14 days**, switch the front end
off with the rollback flag below until a qualified import is deployed.

**Rollback (K1).** Set `OPENWEBUI_ENABLED=false` and re-run `airgap:deploy`. Helm removes the
Deployment, Service, Route, NetworkPolicy and ConfigMap. The claim `rag-openwebui-data` is kept
(`helm.sh/resource-policy: keep`), and nothing purges it while the front end is off. The agent
is unchanged. A database that a
newer pin has migrated rolls back only through the copy of the volume taken before the upgrade.
Open WebUI runs its database migrations at start (`ENABLE_DB_MIGRATIONS`, default on): the
first v0.13.4 start adds tables (comments, notifications, refresh-token sessions, chat view
state) and columns, and the older image cannot open the result. Before the first start of a new
pin, take that copy with [copy-out](#owui-copy-out); roll back with
[restore](#owui-restore). To retire the front end
for good, delete the claim explicitly (`oc delete pvc rag-openwebui-data`); no deploy path does
that.

<a id="owui-copy-restore"></a>
**Copy-out and restore across a database migration.** K1 keeps the claim but cannot undo
a migration. To roll back across an upgrade that migrates the database, restore a copy of the
volume taken before the upgrade. The procedure needs only namespace-admin `oc` rights, the Open
WebUI image the Deployment already runs (it is in the registry), and the bastion's disk. Release
A is the running release and B the upgrade. Run both blocks on the bastion with `NAMESPACE`
set as in A's `airgap.env` and `A_WORKSPACE` naming A's workspace, the one the
[upgrade runbook](install_and_ops.md#upgrade-and-recovery-runbook) keeps for rollback.

- **Data handling.** The copy holds chat text. Keep it on the bastion in A's workspace, mode 0600
  (the blocks set `umask 077`), and never move it out of the enterprise. Delete it when the
  upgrade is signed off and no rollback is planned, or after `OPENWEBUI_RETENTION_DAYS` (see
  Retention above) at the latest.
- **Why not a VolumeSnapshot.** It needs a VolumeSnapshotClass that namespace-admin may use, and a
  site may not have one. The copy works on any RWO claim.

<a id="owui-copy-out"></a>
**Copy out** (upgrade runbook step 3, right before B's `airgap:deploy`; Open WebUI stays down
until B's deploy starts it):

```sh
umask 077
cd "$A_WORKSPACE"
OW_IMG=$(oc -n "$NAMESPACE" get deploy rag-openwebui -o jsonpath='{.spec.template.spec.containers[?(@.name=="openwebui")].image}')
OW_PULL=$(oc -n "$NAMESPACE" get deploy rag-openwebui -o jsonpath='{.spec.template.spec.imagePullSecrets[0].name}')
echo "image=$OW_IMG pull=$OW_PULL"          # the image must be non-empty; pull is empty only if the deploy uses no pull secret
OW_PULL_ITEM=
[ -z "$OW_PULL" ] || OW_PULL_ITEM="{name: \"$OW_PULL\"}"
oc -n "$NAMESPACE" scale deploy/rag-openwebui --replicas=0
oc -n "$NAMESPACE" wait --for=delete pod -l app=rag-openwebui --timeout=900s   # a running answer ends first
cat > owui-copy-pod.yaml <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: rag-openwebui-copy
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  enableServiceLinks: false
  imagePullSecrets: [$OW_PULL_ITEM]
  securityContext: {runAsNonRoot: true, seccompProfile: {type: RuntimeDefault}}
  containers:
    - name: copy
      image: "$OW_IMG"
      command: ["sleep", "3600"]
      securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
      resources: {requests: {cpu: 50m, memory: 64Mi}, limits: {cpu: 500m, memory: 256Mi}}
      volumeMounts: [{name: data, mountPath: /data}]
  volumes:
    - name: data
      persistentVolumeClaim: {claimName: rag-openwebui-data}
EOF
oc -n "$NAMESPACE" apply -f owui-copy-pod.yaml
oc -n "$NAMESPACE" wait --for=condition=Ready pod/rag-openwebui-copy --timeout=180s
oc -n "$NAMESPACE" exec rag-openwebui-copy -- tar -C /data --exclude=./lost+found -cf - . > owui-data-A.tar   # block volumes have a root-only lost+found the pod cannot read
oc -n "$NAMESPACE" exec rag-openwebui-copy -- sh -c 'cd /data && sha256sum webui.db' > owui-db-A.sha256.pod
tar -xOf owui-data-A.tar ./webui.db | sha256sum
cat owui-db-A.sha256.pod                     # the two hashes must be equal
oc -n "$NAMESPACE" delete pod rag-openwebui-copy --wait=true
```

- If anything above fails, **stop and resume A**:
  `oc -n "$NAMESPACE" delete pod rag-openwebui-copy --ignore-not-found`, then
  `oc -n "$NAMESPACE" scale deploy/rag-openwebui --replicas=1`.
- B's `airgap:deploy` starts Open WebUI again, with 1 replica. If `rag-openwebui` still shows
  0/0 after the deploy, run `oc -n "$NAMESPACE" scale deploy/rag-openwebui --replicas=1`. The
  scale command is only a fallback: in the rehearsals the deploy brought it back to 1/1 by itself.

<a id="owui-restore"></a>
**Restore** (rollback, upgrade runbook step 4, before A's `airgap:deploy`):

```sh
umask 077
cd "$A_WORKSPACE"
oc -n "$NAMESPACE" scale deploy/rag-openwebui --replicas=0
oc -n "$NAMESPACE" wait --for=delete pod -l app=rag-openwebui --timeout=900s   # a running answer ends first
# Reuse owui-copy-pod.yaml from the copy-out (A's image; it has tar).
oc -n "$NAMESPACE" apply -f owui-copy-pod.yaml
oc -n "$NAMESPACE" wait --for=condition=Ready pod/rag-openwebui-copy --timeout=180s
oc -n "$NAMESPACE" exec rag-openwebui-copy -- sh -c 'find /data -mindepth 1 -maxdepth 1 ! -name lost+found -exec rm -rf {} +'
oc -n "$NAMESPACE" exec -i rag-openwebui-copy -- tar -C /data --strip-components=1 -xf - < owui-data-A.tar   # strip the "./" root entry: the pod cannot change the mount root's mode
oc -n "$NAMESPACE" exec rag-openwebui-copy -- sh -c 'cd /data && sha256sum webui.db'   # must equal owui-db-A.sha256.pod
oc -n "$NAMESPACE" delete pod rag-openwebui-copy --wait=true
```

- **If any step of the restore fails, stop. Do not deploy A**, because A cannot start on a
  partly restored or migrated database. Repeat the restore from the start; it empties the volume
  first. Open WebUI stays down meanwhile, and the agent is unaffected.

Then run A's `airgap:deploy` from A's workspace (upgrade runbook step 4). A's Open WebUI must
start cleanly. A "Can't locate revision" exit means the restore is incomplete: repeat the
restore.

**What the rehearsal covers.** `kind-openwebui-operator` runs both blocks as written, under
`set -eu` (it stops at the first failing command, as the stop rules require of the operator),
with a restricted-v2 UID stand-in for the helper pod as for Open WebUI
([acceptance lane](openwebui-dev.md#acceptance-lane)). A chat written after the copy-out is gone
after the restore, and every chat recorded before it is back. On Kind a plain `-xf` fails on the
mount root's mode as at a site (2026-11-24 rehearsal), so `--strip-components=1` is exercised.
Kind's volumes have no `lost+found`
(`--exclude=./lost+found` is covered only by a stub test with an unreadable `lost+found`).
B is the same release there, so the lane does not exercise a migration.

**Allow-list proxy (ADR-0007 E1).** Open WebUI disables some features in its UI
only: `/api/v1/files` stores uploads with uploads off (found in a Kind trial of ADR-0007 V1), the
`/api/v1/retrieval/process/*` routes check no feature flag, and knowledge and audio rest on
permissions that admins bypass. The server also decodes percent-encoding before routing, so a
raw-path Route cannot block `/api/v1/%66iles/` or `/api/v1%2Ffiles/`. The pod therefore runs
an `nginx-unprivileged` sidecar (`proxy`, pinned in `images.txt`, bundled with the Open WebUI
image as `openwebui-proxy-image.tar`) as its only listener. Open WebUI listens on
`127.0.0.1:8080`. The Service, Route and probes target the proxy on 8443; the config is
`charts/rosetta/files/openwebui/proxy.nginx.conf`, shipped verbatim in
`ConfigMap/rag-openwebui-proxy`. It decides on nginx's decoded, normalised `$uri`
(`merge_slashes on`), forwards the original request line, and answers `403 denied` for
everything outside the allow-list. Access logs are off.

Chat folders (`ENABLE_FOLDERS=true`) pass: the folder page `/folders/<id>`, and the folder
API by id (hex and hyphens; v0.13.4 ids are uuid4) for list and create, read, delete, rename and
settings, move, expand, mark read, the owner's chat list (`/{id}/shared/chats`, which the
folder page uses) and, since v0.13.x, the folder page's filters (`/{id}/tags`,
`/{id}/users`) and a chat's status on the folder board (`/{id}/chats/{chat id}/status`), all
behind the folder's own read check. Folder sharing stays off. The proxy refuses
the grant route `/api/v1/folders/{id}/access/update` (gated on the sharing permission since
v0.13.x, refused here regardless), the shared-folder list `/api/v1/folders/shared`
(the sidebar treats that refusal as an empty list) and a folder's automations.

v0.13.x routes the proxy refuses: the refresh-token session API
`/api/v1/auths/sessions*` (an explicit deny ahead of the allowed `auths` prefix; nginx takes the
first matching entry), Tether (`/api/v1/tether`, which has no admin switch), comments
(`/api/v1/comments`), video generation (`/api/v1/videos`) and the notifications inbox
(`/api/v1/notifications`). The chart also pins `ENABLE_COMMENTS`, `ENABLE_NOTIFICATIONS`,
`ENABLE_VIDEO_GENERATION`, `ENABLE_TOOL_PERMISSIONS_AUTO` and `ENABLE_TOOL_SEARCH` to `false`
(the last two call an external endpoint by default); comment and notification rows would sit
outside the chat purge. v0.13.4 also adds routes under prefixes the proxy already admits, each
access-checked by the server (the v0.13.4 re-audit lists them): a chat's view state, parameters,
tag colour and search snippet for its owner or reader, resuming one's own temporary chat, and
admin-only rotation or deletion of another user's API key. An admin can therefore mint a key in
another admin's name; the key still works only on the installer's endpoints (below). A folder's system prompt reaches the docs
Pipe as a system turn, and the Pipe drops it. Its knowledge entries resolve to nothing, because
no file, knowledge collection or note can exist (ADR-0007 V1).

Site acceptance, with `$C` a signed-in user's session cookie and `$H` the Route host. Every
request must return `403` (or `400` for the null byte) and must store nothing:

```sh
for p in /api/v1/files/ /api/v1/files /API/v1/files/ //api/v1/files/ /api/v1/./files/ \
         /api/v1/%66iles/ /api/v1%2Ffiles/ /api/v1/files%2F /%61pi/v1/files/ \
         /api/v1/chats/%2e%2e/files/ /api/v1/%2566iles/ /api/v1/files%00 \
         /api/v1/retrieval/process/text /api/v1/knowledge/ /api/v1/audio/transcriptions \
         /openai/chat/completions /ollama/api/chat /api/v1/utils/code/execute \
         /api/v1/prompts/create /api/v1/prompts/list \
         /api/v1/prompts/id/00000000-0000-4000-8000-000000000000/access/update \
         /api/v1/auths/sessions /api/v1/auths/sessions/refresh /api/v1/tether/connect \
         /api/v1/comments/ /api/v1/notifications/inbox/count \
         /api/v1/folders/shared \
         /api/v1/folders/00000000-0000-4000-8000-000000000000/access/update; do
  printf '%s ' "$p"; curl -sk -o /dev/null -w '%{http_code}\n' -X POST -b "$C" "https://$H$p"
done
```

Then sign in and open a chat: a conversation must answer through each Rosetta model.

**Re-audit the allow-list on every Open WebUI import (ADR-0007 P1).** Each import PR must (1) list
the router prefixes and handlers of the new release (`main.py` `include_router`, each
router's feature and permission checks) and sort them into server-enforced and UI-only; (2) record
the table in the PR; (3) add nothing to the allow-list that is UI-only for a disabled feature;
(4) re-run the nginx config test (`tests/test_openwebui_proxy_nginx.py`, pinned image) and the
curl checks above; and (5) re-run a browser trace of the pilot flows (sign-in, chat, admin
pages, Pipe install) to catch a path the UI newly needs. A UI error on a denied path is the
signal to decide, not to widen the list by default.

**Admin API key (installer).** The Pipe and shared-prompt installers need one admin key. The
chart sets `ENABLE_API_KEYS=true`, `USER_PERMISSIONS_FEATURES_API_KEYS=false` (users cannot
create keys; admins bypass the permission) and `ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS=true` with
`API_KEYS_ALLOWED_ENDPOINTS=/api/v1/functions,/api/v1/prompts`, so a key works only on the
Functions and Prompts APIs. Rotate or delete the key after an install if you prefer, but
put one back before each upgrade: without it `deploy.sh` prints the explicit not-done notices and
leaves the old Pipe and prompts in place. The settings are pending run-2 of the Kind
qualification.

**Shared prompts.** The chat `/` commands are repository-owned templates in
`charts/rosetta/files/openwebui/prompts.json` (`{"prompts": [{"command", "name",
"content"}]}`; commands are lowercase words joined by hyphens, plain text only). To change them,
edit the file and re-run `airgap:deploy`; an empty list removes them all. After the docs Pipe,
deploy runs `provision_prompts.py` in the pod with the admin key on stdin and the repository
hashes of the file and of itself. It refuses a mounted copy that is not this release's (the
ConfigMap mount can trail the release by a minute: wait, then re-run) and an invalid file, proves
the key on the admin-only Function listing, and then converges: it creates, updates and removes
the prompts it manages (marked in their metadata) and never writes any other prompt. A
repository command held by a prompt it does not manage fails the deploy before any write. Every
signed-in user gets read access only; since v0.12.4 the update route ignores sharing, so the
installer restores that read grant through `/api/v1/prompts/id/{id}/access/update`. Users cannot create or import prompts
(`USER_PERMISSIONS_WORKSPACE_PROMPTS_ACCESS` and `_IMPORT` are pinned to `false`; stored XSS
through prompts was CVE-2025-64495). The proxy admits the installer's prompt calls only from the
pod's loopback (ADR-0007 E1), so the Route reaches no prompt write and the admin workspace
cannot edit them either. The listing shows users the installing admin as the owner. Without the
admin key deploy prints `shared prompts NOT provisioned`.

**Requirements.** The Route API (OpenShift; deploy refuses the front end without it) and an
enforcing CNI. The Kind lanes do not enable the front end yet: an e2e run with it enabled needs
a test IdP and the docs Pipe.

<a id="tool-groups"></a>
## Who may use a live tool: one group list for each source

z/OS reads, the Splunk gateway and the GitLab gateway each have one key that names the Open WebUI
groups whose members may use the source. It is the only place that says so.

| Source, when it is on | Key |
|---|---|
| `ZOS_READ_ENABLED=true` | `ZOS_TOOL_GROUPS`, or `groups` of each entry of the [systems file](#systems-file) |
| `SPLUNK_GATEWAY_ENABLED=true` | `SPLUNK_TOOL_GROUPS` |
| `GITLAB_GATEWAY_ENABLED=true` | `GITLAB_TOOL_GROUPS` |

Unset permits nobody. A key holds up to 8 comma-separated [group names](#user-group-names), for example
`SPLUNK_TOOL_GROUPS='CORP\mainframe-team'`. Sign-in (`OPENWEBUI_OIDC_ALLOWED_ROLES`) may be wider: other
people chat with the documents and use no live tool.

**Two ways lead to a source, and both read the same key.**
- *The agent* asks for the user's group on every request
  ([how](agent.md#tool-groups)). It cannot do that without the signed statement of the user's
  groups, whose key is in the Secret `rag-group-statement`.
- *A Team model* calls the Splunk or GitLab gateway from Open WebUI, and the agent does not see it. Between a
  person outside the group and the source stand Open WebUI's grant on the tool server, which the pod
  sets from the key when it starts, and the gateway's NetworkPolicy, which admits only the Open WebUI
  pod and the agent. This way exists only while `TEAM_MODEL_EGRESS_CIDRS` is set. A site that uses no
  Team model leaves it empty, and Open WebUI then has no tool server and no network path to a gateway.

**Refused before any change** by validate, deploy and the chart, naming keys and never groups:
- a source that is on without its key;
- a value of `OPENWEBUI_OIDC_ADMIN_ROLES` that is not in the key of every source that is on. An Open WebUI
  admin can install code in that pod and grant themselves any tool, so an admin outside the group
  would reach the source. Write the admin role into the key even when no Open WebUI group has its name;
- in oidc mode, a gateway configuration whose `auth.allowed_groups` holds a name outside the key;
- `rag-group-statement` missing, malformed, or equal to a value in another Secret that `airgap.env` names
  (`E_GROUP_STATEMENT_SECRET`, `E_GROUP_STATEMENT_SECRET_REUSED`; validate and deploy only);
- `openwebui.chats.share` or `openwebui.chats.shareWithAllUsers` while a source is on for only some of the
  sign-in roles.

**Chats that hold live text.** An answer built from a live read stays in its owner's chat until the
[retention purge](#docs-front-end). While a source is on for only some of the sign-in roles, the proxy
in the Open WebUI pod refuses the share routes, also for links made earlier. A person who leaves
the group can still read their old chats, and nothing new is read for them. A member can copy or export
what they read: no setting prevents that. An Open WebUI admin can read the database.

**Site procedure.** Do it before you open sign-in to people outside the group.
1. *Name the groups.* Take the group names from the identity team and prove the group claim with a test
   account, as [group names](#user-group-names) says. The identity provider must always send at least
   one group. Then, as an Open WebUI admin, create each group in Admin > Users > Groups, with exactly
   the name that the claim sends and the key will hold. Sign-in never creates a group, and it puts a member
   into one only at their next sign-in after the group exists. While the group does not exist, its
   members are refused like everybody else.
2. *Create the Secret.*

   ```sh
   openssl rand -hex 32 | tr -d '\n' | oc -n "$NAMESPACE" create secret generic rag-group-statement --from-file=statement-key=/dev/stdin
   ```
3. *Set the keys*, take out `ZOS_READ_APPROVED_ROLES`, `SPLUNK_GATEWAY_APPROVED_ROLES`,
   `GITLAB_GATEWAY_APPROVED_ROLES` and `TEAM_TOOLS_GROUP_ID` (each is refused with its successor), and run
   `airgap:validate`, then `airgap:deploy`. Keep sign-in as narrow as it was.
4. *Remove earlier shares.* If chat sharing was ever on, have each member delete their shared links
   in Open WebUI, or delete the shared chats. The proxy closes the share
   routes, but a chat that was shared for joint use stays open to its grantee under the chat's own address.
5. *With a Team model*, restart `deploy/rag-openwebui` if a group of step 1 was created after the pod
   started, and check the names:

   ```sh
   oc -n "$NAMESPACE" exec deploy/rag-openwebui -c openwebui -- python3 /opt/rosetta/openwebui/tool_grants.py --check
   ```

   Every group must say `one group, granted`. An admin role that is no group says `no group has this name, and
   an admin role needs none`, which is as good. The command exits 0 when every name says one of the two, else 1. Any
   other name with no group, or with two, grants nothing. A
   group created, renamed or replaced later counts from the next restart, which the check says.
6. *Test with two accounts*, neither an admin.
   - Inside the group: a question about something live shows its tool calls, and one naming a data set
     starts with the `z/OS read of` line, at every level.
   - Outside: the same questions give the documentation answer, which does not mention live tools. The agent log has
     `"action":"tool_permission","outcome":"refused"` with reason `not_in_group`. No Team model and no tool server
     is in the account's menus.
   - If the inside account is refused with `no_groups`, read the `user_groups` line beside it: its
     `reason` is explained in [user groups](agent.md#user-groups).
7. *Open sign-in* to the others only now.

**Take access away at once.** For one person, follow "Cut access at once" under
[group names](#user-group-names); it applies to their next question on both ways. For everybody, scale the source down:
`oc scale deploy/rag-mcp-ftp --replicas=0` (or `rag-splunk-gateway`, `rag-gitlab-gateway`). Then set its
`*_ENABLED=false` and deploy, because the next deploy would start it again.

<a id="splunk-gateway-deploy"></a>
## Team tools: Splunk gateway (ADR-0015)

The [Splunk gateway](team-tools.md#splunk-gateway) is a read-only team tool
offered by default through its own Team model on the Open WebUI instance
([ADR-0010](adr/0010-team-tools-on-open-webui.md) TD1; the Docs models stay
tool-free; [a default, not a lock](#team-models-both-gateways)). It is **off by
default**: `SPLUNK_GATEWAY_ENABLED` in `airgap.env`
(strict boolean, `teamTools.splunk.enabled`). With it off, none of the objects
or settings below render, and every other object is byte-identical to a render
without them.

**What `SPLUNK_GATEWAY_ENABLED=true` renders.**
- `ConfigMap/rag-splunk-gateway` with `config.json` (the site's gateway
  configuration, step 5) and `ca-bundle.crt` (step 2), mounted read-only at
  `/etc/mainframe-rag/splunk-gateway`. A change to either rolls the pod.
- `Deployment/rag-splunk-gateway`: `python3 -m rosetta.gateways.splunk` on the
  agent image (TD2), port 8080, `/healthz` probes, hardened like the agent
  (`restricted-v2`, read-only root, no service-account token, `/tmp` emptyDir).
  Environment: `GATEWAY_CONFIG_FILE`, `SPLUNK_AUTH_MODE`, `SPLUNK_MCP_TOKEN` (Secret
  key `splunk-mcp-token`), and `SPLUNK_GATEWAY_BEARER_SECRET` (`bearer-secret`,
  bearer mode) or the optional `SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET`
  (`token-exchange-client-secret`, oidc mode). Replicas are fixed at 1 with the
  `Recreate` strategy: the gateway-wide caps of ADR-0015 D10
  (`max_concurrent_total` 3, `rate_per_minute_total` 60) and the per-caller limits
  live in process memory, so a second pod, or a surge pod during a rollout, would
  double them.
- `Service/rag-splunk-gateway`: ClusterIP on 8080. No Route.
- `NetworkPolicy/rag-splunk-gateway`, rendered with the gateway whatever
  `AGENT_NETWORK_POLICY` says. Ingress only from the Open WebUI pods
  (`app: rag-openwebui`) on 8080: ADR-0014 D4 guard (a), which ADR-0015 D7 applies
  to bearer mode B2; and from them only while `TEAM_MODEL_EGRESS_CIDRS` is set. Egress only to cluster DNS, `SPLUNK_EGRESS_CIDRS` on
  `SPLUNK_EGRESS_PORT` (default 8089) and, in oidc mode,
  `SPLUNK_GATEWAY_IDP_EGRESS_CIDRS` on `SPLUNK_GATEWAY_IDP_EGRESS_PORT` (default
  443). It needs an enforcing CNI, which the site shows, as for the agent policy.
- Open WebUI side, only while `TEAM_MODEL_EGRESS_CIDRS` is set (a Team model;
  [the two ways](#tool-groups)). This is the only case in which Open WebUI holds a model
  connection and a tool server (ADR-0010's amendments to ADR-0007 V2):
  - `ENABLE_OPENAI_API=true` with one LiteLLM connection, `models.reasoning.baseUrl`
    (`LLM_BASE_URL`, or `GATEWAY_BASE_URL`), limited to `LLM_MODEL_REASONING` with the
    prefix `team`: the one model id `team.<LLM_MODEL_REASONING>`. With the GitLab
    gateway on as well, each gateway has its own connection entry and model id instead
    ([both gateways on](#team-models-both-gateways)). A connection model
    without a database row is visible to admins only (step 9). Its key is Open WebUI's
    own per-leg key, data key `openwebui-llm-api-key` in the Secret
    `GATEWAY_API_KEY_SECRET` (TD3), always: the shared key `GATEWAY_API_KEY_SECRET_KEY`
    is never used for the Team model, even when it is set, and `teamTools.model.apiKeySecretKey` naming the shared key or
    another model leg's key is refused at render. When LiteLLM's
    certificate comes from the site CA (`GATEWAY_CA_CONFIGMAP`), Open WebUI trusts that
    complete bundle (`SSL_CERT_FILE`, as the agent does). `OPENWEBUI_IDP_CA_FILE` is
    then refused when the chart renders (in `airgap:validate` and `airgap:deploy`, before
    any cluster change), and the IdP CA goes into the same bundle.
  - `ENABLE_TOOL_SERVERS=true` and `TOOL_SERVER_CONNECTIONS` with one MCP entry,
    `http://rag-splunk-gateway:8080/mcp`, id `splunk` (tool id `server:mcp:splunk`).
    In bearer mode it sends the bearer secret, which the chart fills in from the
    Secret through a dependent environment variable (`$(ROSETTA_SPLUNK_GATEWAY_KEY)`), so
    the rendered manifest holds no secret. In oidc mode it is `system_oauth`: the
    signed-in user's access token. The entry grants read to the groups in
    `SPLUNK_TOOL_GROUPS` (step 6), whose ids the pod looks up when it starts. `ENABLE_TOOLS`
    (workspace Python tools) stays `false`. In v0.13.4 `ENABLE_TOOL_SERVERS` also
    turns on Tether; the proxy already refuses `/api/v1/tether`.
  - `TASK_MODEL` and `TASK_MODEL_EXTERNAL` stay empty and every `ENABLE_*_GENERATION`
    setting `false` (TD8).
  - `NetworkPolicy/rag-openwebui` adds egress to the gateway pods on 8080 and to
    `TEAM_MODEL_EGRESS_CIDRS` on `TEAM_MODEL_EGRESS_PORT` (default 443).
  - With `ENABLE_PERSISTENT_CONFIG=false`, an admin-UI edit of the connection or the
    tool server lasts only until the next restart. Model rows (step 9) are kept in
    the database.
  - Open WebUI's MCP client first asks for `server/discover`; the gateway answers
    "method not found" and the client falls back to `initialize` *(source reading of
    v0.13.4, not yet exercised live)*.

**Refused combinations.** Both layers refuse before any cluster change, with a fixed
message that names keys and never values:
- `airgap.env` layer (`validate.sh`, `map_values.py`): `SPLUNK_GATEWAY_ENABLED=true`
  without `OPENWEBUI_ENABLED=true`, `LLM_BASE_URL` (or `GATEWAY_BASE_URL`),
  `LLM_MODEL_REASONING`, `GATEWAY_API_KEY_SECRET`, `SPLUNK_GATEWAY_SECRET`,
  `SPLUNK_GATEWAY_CONFIG_FILE`, `SPLUNK_GATEWAY_CA_FILE`, `SPLUNK_TOOL_GROUPS` or `SPLUNK_EGRESS_CIDRS`,
  without `TEAM_MODEL_EGRESS_CIDRS` unless `TOOL_RESEARCH_TOOLS` lists `splunk_search`, or in oidc mode without
  `SPLUNK_GATEWAY_IDP_EGRESS_CIDRS`; an auth mode other than `oidc` or `bearer`; a CA
  file holding anything but PEM certificates; a configuration file that is not one
  JSON object, whose `gateway` is not `splunk`, whose `backend.ca_file` is not
  `/etc/mainframe-rag/splunk-gateway/ca-bundle.crt`, whose `backend.timeout_s` is
  not in (0, 60) and below `limits.tool_timeout_s`, that has no `auth` section in
  oidc mode, or whose `token_exchange.client_secret_env` is not
  `SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET`. Before any mutation `deploy.sh` also
  requires the Secret keys `splunk-mcp-token` (and `bearer-secret` in bearer mode,
  matching `[A-Za-z0-9_-]{32,}`, never printed). With a Team model on, `airgap:validate` and `airgap:deploy`
  require `openwebui-llm-api-key` in `GATEWAY_API_KEY_SECRET` whatever
  `GATEWAY_API_KEY_SECRET_KEY` says, and refuse with `E_TEAM_MODEL_KEY` without it.
- Chart layer (direct `helm template/upgrade`): the same checks on the
  `teamTools.*` values, `openwebui.enabled`, `models.reasoning.baseUrl`,
  `models.reasoning.model` and `gateway.apiKeySecretName`, except the timeout rule;
  an empty or null port or `teamTools.model.apiKeySecretKey` is refused too. The
  missing-inputs message also names the off switch. The gateway checks the rest of
  its configuration at start (exit 2, step 7).
- Both layers, in either mode: no `SPLUNK_TOOL_GROUPS`, or an admin role outside it
  ([who may use a live tool](#tool-groups)).

**Caller mode (`SPLUNK_GATEWAY_AUTH_MODE`, default `oidc`).** The default stays `oidc`;
the pilot sets `SPLUNK_GATEWAY_AUTH_MODE=bearer`
explicitly in `airgap.env` (step 7).
- `bearer` (named exception B2, the pilot posture): Open WebUI presents one shared
  secret ([bearer mode](team-tools.md#service-bearer)). The gateway sees one caller,
  `service:openwebui`: its limits cover the whole instance, and per-person
  attribution is only Open WebUI's chat history. In this mode the gateway knows no
  user, so two guards decide who reaches the Splunk token; validate, deploy and render enforce both.
  - Guard (a) is the NetworkPolicy above, rendered whenever the gateway is.
  - Guard (b) is `SPLUNK_TOOL_GROUPS` ([who may use a live tool](#tool-groups)). On a Team model's way
    Open WebUI is the only control in front of Splunk, and an admin can widen the grant: that is why
    every admin role must be in the key.

    A site lists a group after the E1 premise review (ADR-0015's open site check 5) has confirmed that
    every member can search the same indexes with their own account. What no refusal can see stays a
    site record: who is in the group, and the Team model's own grant, which is set in Open WebUI
    (step 9) and not rendered.
- `oidc`: the gateway verifies each user's own token
  ([caller verification](team-tools.md#caller-verification)). It needs these
  identity inputs: single-audience gateway tokens (ADR-0010 TD6) through RFC 8693
  token exchange (AD FS on-behalf-of would need a `TokenExchanger` addition first),
  the configuration's `auth` section and the IdP egress. The token-exchange client secret is optional: Secret key
  `token-exchange-client-secret`, read as `SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET`.
  The IdP CA is not wired for the gateway: its JWKS and token-endpoint calls trust
  only the agent image's trust store (`OPENWEBUI_IDP_CA_FILE` reaches Open WebUI
  only). An IdP whose certificate an enterprise CA issued therefore cannot serve
  oidc mode yet.

**Site procedure.** Steps 1 to 3 need the Splunk owner and the platform team; this
is the site procedure for the service-account role.
1. **Splunk side (Splunk owner).**
   - Create a dedicated token user for the gateway.
   - Give it one role that holds exactly the team's indexes, for search only, with
     no write capabilities, plus the capability `mcp_tool_execute`.
   - Issue an encrypted MCP token for that user in the Splunk MCP Server app, with an
     expiry. Rotation: issue a new token, update `splunk-mcp-token` in the Secret
     (step 4) and restart the gateway (`oc rollout restart deploy/rag-splunk-gateway`).
     The token is read only at start, and a Secret change does not roll the pod.
   - Search quota: the role's `srchJobsQuota` (Splunk's default 3) covers every
     caller together, because every search runs as this one user. The gateway-wide
     cap `limits.max_concurrent_total` defaults to the same 3, and the agent's own cap follows it.
     To let more searches run at once, first look up the role's `srchJobsQuota`. Then set the key
     below it, leaving room for every dashboard and alert that runs as this user; a total above the
     quota only brings refusals. Raise `limits.rate_per_minute_total` with it, for example to 90: the agent alone may use
     60 a minute, the default for all callers, and faster turns reach it sooner. What is above 60 is
     left to Open WebUI's searches. The caps are per pod, and the chart runs one. validate does not
     check these two keys; the gateway refuses to start unless each is a positive whole number.
   - E1 premise: the Splunk owner confirms that every team-group member can search the
     same indexes with their own account. Record it at the site and re-check it when
     the team or the indexes change. If it fails, stop: per-user tokens need a new
     decision (ADR-0015, E1).
2. **CA bundle.** The PEM certificate(s) of the CA that issued the management port's
   certificate, as a file named by `SPLUNK_GATEWAY_CA_FILE`. The chart mounts it as
   `ca-bundle.crt`; verification is always on.
3. **Egress.** The management port's IPv4 CIDRs and port (8089 by default) go into
   `SPLUNK_EGRESS_CIDRS` and `SPLUNK_EGRESS_PORT`. LiteLLM's CIDRs and port go into
   `TEAM_MODEL_EGRESS_CIDRS` and `TEAM_MODEL_EGRESS_PORT`, only if you want a Team model. In oidc mode, the IdP's
   go into `SPLUNK_GATEWAY_IDP_EGRESS_CIDRS` and `SPLUNK_GATEWAY_IDP_EGRESS_PORT`.
   NetworkPolicy matches the address and port after Service translation: when LiteLLM
   (or Splunk) is an in-cluster Service, list its pods' CIDRs and target port, not the
   ClusterIP and Service port.
4. **Secrets.** Create the Secret named by `SPLUNK_GATEWAY_SECRET` with
   `splunk-mcp-token` (step 1) and, in bearer mode, `bearer-secret` from
   `openssl rand -hex 32` without its trailing newline (it must match `[A-Za-z0-9_-]{32,}`; it is placed inside a
   JSON string). To rotate the bearer secret, update it and restart both
   `deploy/rag-splunk-gateway` and `deploy/rag-openwebui`. The platform issues Open
   WebUI's own LiteLLM per-leg key (ADR-0010 go-live input 2); add it as
   `openwebui-llm-api-key` to the Secret named by `GATEWAY_API_KEY_SECRET`, also when
   `GATEWAY_API_KEY_SECRET_KEY` names a shared key: the Team model never uses that one.
   No value goes into `airgap.env`.
5. **Gateway configuration.** Start from
   [deploy/gateways/splunk-gateway.example.json](../deploy/gateways/splunk-gateway.example.json)
   and set every section ([backend keys](team-tools.md#splunk-gateway)):
   - `gateway`: `splunk`.
   - `auth`: oidc mode only (issuer, audience, JWKS URL, the team group); leave it out
     in bearer mode. `token_exchange`, when used, names
     `SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET` in `client_secret_env`.
   - `limits`: a key set here wins over the gateway's defaults. The example's
     `rate_per_minute` 30 and `max_concurrent_per_user` 1 would apply to the whole
     instance in bearer mode; leave them out to keep the bearer defaults (3 in
     flight, 60 a minute), or set them deliberately; they do not apply to the agent. `max_concurrent_total`,
     which is also the agent's cap, and `rate_per_minute_total` follow step 1.
   - `backend`: `base_url` (the management port); `ca_file` exactly
     `/etc/mainframe-rag/splunk-gateway/ca-bundle.crt`, where the chart mounts the CA
     (any other path is refused); `timeout_s` below `limits.tool_timeout_s`;
     `tool_name`, `query_argument`, `extra_arguments`, `result_source`,
     `result_path`, `search_prefix` and `attribution_comment` from the site probe
     (step 8); `allowed_indexes`; `allowed_macros`, `allow_unverified_macros` and
     `macro_source`; and the `templates`, each with `indexes`, `index_param` or
     `index_from_macro`.

   <a id="splunk-agent-site-template"></a>
   **A site template for tool research (optional).** With `splunk_search` listed for tool
   research, a template marked `"offer_to_agent": true` is offered to the agent, beside the SMF
   templates or alone, after a gateway and an agent restart; unmarked templates stay the Team model's
   only ([bounds](team-tools.md#splunk-agent-templates)). Mark only a template whose every result
   all tool-research users may read. From a search that works in Splunk to a template, with invented
   index and field names:

   1. Take the search as you run it:
      `(index=app_batch OR index=app_online) earliest=-4h ((sourcetype="batch:end" smf.JOB="PAY#01") OR
      (sourcetype="online:abend" TRANID="TX01")) | eval feed=... | stats count AS abends BY feed`.
   2. Take out `index=` and `earliest=`: the gateway writes them from `indexes` and the call.
   3. Put each value that changes in braces, inside double quotes, and give it a type. `mvs_name` is a job,
      step or program name (it may hold `#`, `$` and `@`), `mvs_dataset` a full data set name.
   4. Save it as `abends_by_feed.json`:

   ```json
   {
     "name": "abends_by_feed",
     "description": "Abend counts of one job and one transaction, one row per feed.",
     "indexes": ["app_batch", "app_online"],
     "search": "(sourcetype=\"batch:end\" smf.JOB=\"{job}\") OR (sourcetype=\"online:abend\" TRANID=\"{tran}\") | eval feed=if(sourcetype=\"online:abend\", \"online\", \"batch\") | stats count AS abends BY feed",
     "params": {
       "job": {"type": "mvs_name", "description": "The batch job name."},
       "tran": {"type": "identifier", "description": "The transaction id."}
     },
     "max_window_s": 86400,
     "offer_to_agent": true,
     "lag_s": 600,
     "example": {"job": "PAY#01", "tran": "TX01", "earliest": "-4h", "latest": "now"}
   }
   ```

   5. [Check it](team-tools.md#splunk-check-templates), before any deploy or restart. The first command needs no
      cluster, but the project's Python packages (the development environment), which a bastion does not have; the second
      checks it in the gateway pod, once the gateway runs, and with `--run` also runs the example:

   ```sh
   PYTHONPATH=src .venv/bin/python -m rosetta.gateways.splunk --check-templates abends_by_feed.json
   oc exec -i deploy/rag-splunk-gateway -- \
     python3 -m rosetta.gateways.splunk --check-templates - --run < abends_by_feed.json
   ```

      The commands name every fault and its place, and print the composed search to paste into Splunk. Repeat until it is right and fast.
   6. Add it to `backend.templates` (and its indexes to `allowed_indexes`), check the whole file the same way and deploy.
      Up to 12 may be marked unless the site raises the number (to at most 200:
      [how many, and what the model then sees](team-tools.md#splunk-agent-templates)). validate prints the share of the
      window they take. After adding templates, run the [tool qualification](eval.md#tool-research-qualification) again for each model,
      and ask one question for each new template: the run plays the repository's templates, not yours.

   For counts over long windows, a [counting template](team-tools.md#splunk-counting-templates) is faster when the fields are
   indexed; `--run` says whether they are.

   The model then chooses `abends_by_feed` and gives `job`, `tran`, `earliest` and `latest`;
   the gateway composes the search. **`default_earliest`** (optional, for example
   `"default_earliest": "-4h"`) has no effect on the agent's searches by itself, because the model
   always gives `earliest`. When you write it on a marked template, the planning prompt also
   says `Use "earliest": "-4h" unless the question needs a longer window.`, with your value; when
   you leave it out, nothing is said and the built-in `-1h` is not shown. Set it to the start
   most questions need: a shorter window is the surest way to a faster search. The agent
   reads it at its start, so restart the agent once the gateway is Ready. The key needs no new
   [qualification](eval.md#tool-research-qualification) run, which plays the repository's own
   templates and not yours: ask one question that leaves the time open and read the window in the
   answer's list of searches. A marked template outside the bounds stops the gateway at
   start (exit 2, `config_error`); the agent's start-up line
   `tool_research_splunk_site_templates` counts the templates it offered and names any it could not
   with the check that failed (a warning). The site probe's `splunk.agent_templates` check runs each example once.

   The file is site configuration: keep it at the site and never commit it to this
   repository. Set `SPLUNK_GATEWAY_CONFIG_FILE` to its path.
6. **Groups.** Set `SPLUNK_TOOL_GROUPS` and create the Secret `rag-group-statement`, as
   [who may use a live tool](#tool-groups) says, steps 1 to 4. The names must equal the IdP group
   claim's values, so that Open WebUI's group sync fills the groups at each sign-in.
7. **Enable.** Set `SPLUNK_GATEWAY_ENABLED=true` and `SPLUNK_GATEWAY_AUTH_MODE=bearer`
   (B2, the pilot; unset means `oidc`) or `oidc`. Then run `sh scripts/tools/run-task.sh airgap:validate` and
   `sh scripts/tools/run-task.sh airgap:deploy`. The gateway serves only after its
   start-up backend check passes. Exit 2 (configuration) or 3 (backend refused) makes
   the pod restart (`CrashLoopBackOff`), and it never becomes Ready. Read the reason
   in the one log line `{"action":"splunk_gateway_start","decision":...}`
   (`oc logs deploy/rag-splunk-gateway`): exit 2 logs `config_error` with a detail
   that names keys and template positions, exit 3 a reason from the
   [start-up check](team-tools.md#splunk-gateway) table. `airgap:deploy` waits for the
   gateway last, after the docs Pipe and shared prompts are installed: a gateway that
   is not Ready within 330 s fails the deploy with a fixed message, the docs front end
   already deployed, and a later `airgap:deploy` after the fix (or with
   `SPLUNK_GATEWAY_ENABLED=false`) completes it.
8. **Site probe.** In a running pod:

   ```sh
   oc exec deploy/rag-splunk-gateway -- python3 -m rosetta.gateways.splunk \
     --site-probe --receipt /tmp/splunk-probe.json
   ```

   When the pod crash-loops, run it in a debug copy instead. `--keep-labels=true`
   keeps the pod label, so the gateway NetworkPolicy admits its egress *(not yet run
   at a site)*:

   ```sh
   oc debug deploy/rag-splunk-gateway --keep-labels=true -- \
     python3 -m rosetta.gateways.splunk --site-probe
   ```

   Each check prints `pass`, `fail` or `inconclusive` with a reason
   ([site probe](team-tools.md#splunk-gateway)). What to change:
   - `splunk.initialize` fail: the URL, CA, egress or token (`upstream_*`), or a
     server outside 2025-06-18 and 2025-03-26 (`protocol_unsupported`; needs a client
     change).
   - `splunk.startup_check` fail: `tool_missing` sets `tool_name`,
     `query_argument_missing` sets `query_argument`, and `extra_argument_missing` or
     `required_argument_unset` sets `extra_arguments`. The site-private line shows
     the tool's input schema.
   - `splunk.macros` fail: fix or drop the named macro, or adjust `macro_source`
     from the knowledge-object tool's schema on the site-private line.
     `inconclusive unverified` means the definitions were unreadable and
     `allow_unverified_macros` is set: the role is then the only bound on macros.
   - `splunk.result_shape` fail `rows_not_found`: set `result_source` and
     `result_path` from the result's key shape on the site-private line.
   - `splunk.comment` fail: the guardrail refused the TD5 comment; set
     `attribution_comment` to false (attribution is then only the decision log).
   - `splunk.search_prefix` fail `prefix_mismatch`: flip `search_prefix`.
     `inconclusive no_events` means the first allowed index had no event in 24 hours;
     re-run when it has one.
   - `splunk.composed_search` fail: a composed tool search does not run or its rows
     are not found; fix the items above first.

   Exit codes: 0 when no check failed (an `inconclusive` check still exits 0, so read
   every line), 1 when one failed, 2 on a configuration error, 3 on an unexpected
   error. The last line, `site_private_detail`, can carry site names in schema text:
   it stays at the site. Repeat steps 5, 7 and 8 until the probe passes.
9. **Team model (admin UI).** Open WebUI cannot create a model from the environment
   or a file, so an admin does this once. In Admin > Settings > Models, edit the
   connection model `team.<LLM_MODEL_REASONING>` itself, which stores an override row
   (with the GitLab gateway on as well the model is `team-splunk.<LLM_MODEL_REASONING>`:
   [both gateways on](#team-models-both-gateways)):
   - name, for example "Team – Splunk", and a description;
   - tools: Splunk (`server:mcp:splunk`) and no other tool server, because each tool
     set has its own Team model (ADR-0010 TD1, ADR-0011 D4);
   - Advanced Params, Function Calling: Native (TD8);
   - Features: Builtin Tools off (stored as `capabilities.builtin_tools: false`; the
     labels are those of v0.13.4's English interface, a source reading);
   - access: the team group only.

   Do not build a separate custom model on top of it: that would need a read grant
   on the base model, which lets team users chat with the bare model id.

   <a id="team-model-builtin-tools"></a>
   Builtin Tools off removes Open WebUI's own tools from a Team model's browser turns.
   With the switch on, which is Open WebUI's default, v0.13.4 adds its own tools to every
   browser turn of a native-mode model (`utils/tools.py`, `get_builtin_tools`; a
   source reading, and no lane runs a browser turn). With this chart's settings they
   are: `search_chats` and `view_chat`, which read the titles, questions and answers
   of the user's other chats, the other Team model's included (not the raw tool
   output); `search_users` (names and e-mail addresses of this instance's users); the
   knowledge-base readers; the clock tools; `ask_user`; the task tools, which write the
   chat's own row; and, for an admin, skill tools. The calendar and automation tools are
   absent: the chart turns both features off ([below](#openwebui-automations-off)). Turned off, the gateway's tools are unaffected (they come
   from the chat's tool ids, not from this switch), and a Team model no longer knows the
   current time unless the user gives it; Splunk time ranges are relative to now, so the
   templates do not need it. A file attached to a Team chat no longer reaches the model
   (read for files that are not images; only an admin can attach one: upload is off for
   users). It is an admin step because no environment setting does it
   for Team models only: `DEFAULT_MODEL_METADATA` applies to every model, the Docs
   entries included, and a stored row's own value wins over it.

   Native function calling is the model's default, not a lock (accepted by the
   maintainer, 2026-11-25): in v0.13.4 a request's `params.function_calling` wins over
   the model's (`main.py`), and the chat's own advanced parameters can send it (the
   exact menu is a site check). With `legacy` Open WebUI selects tools by prompt
   instead: one more
   completion to the Team model for each message (the task model falls back to the
   chat model, `TASK_MODEL_EXTERNAL` being empty), which carries the tool
   descriptions and the conversation, and a tool call parsed from text. What Splunk
   runs stays bounded by the gateway (templates only, checked parameters, caps), and
   the extra call goes to the same model through the same key; the cost is that
   call and TD8's "no task calls" holding only for chats that keep the default. The
   allow-list proxy cannot see request bodies, so nothing refuses it.

   **Verify who sees the tool** (ADR-0010 T4). Use two accounts that are not
   admins (an admin sees every model and tool server): one in the team group, one
   outside it. Signed in as each, open `https://<OPENWEBUI_HOST>/api/models` and
   `https://<OPENWEBUI_HOST>/api/v1/tools/` in the same browser (the session cookie
   authenticates; the proxy admits both paths), and the chat's model menu:
   - team user: `team.<LLM_MODEL_REASONING>` is listed, its `info.meta.toolIds` is
     `["server:mcp:splunk"]`, and `/api/v1/tools/` lists `server:mcp:splunk`. In a
     chat with the Team model, one template question gives a tool call with rows
     (whether the chat preselects the tool is a site check; otherwise enable it in
     the chat's tool menu);
   - non-team user: neither the Team model nor `server:mcp:splunk` is listed;
   - both: every Docs model entry has no `toolIds`; for the non-team user a Docs
     chat's tool menu is empty. A team user can still pick the Splunk tool in a Docs
     chat's tool menu (v0.13.4 lists tools by grant, not by model, and does not refuse
     a tool for the Pipe): what that chat does is a site check.

   Any other result means a grant is wrong: check the group names ([step 5](#tool-groups)) or the
   model's access, and check again. Then, signed in as an admin, whose `/api/models`
   lists every model, check that the Team model's `info.meta.capabilities.builtin_tools`
   is `false`. The Kind `openwebui` lane runs the same checks
   with this step done through the admin API ([team tools](openwebui-dev.md#team-tools-lane)).
   The lane's checks never run at a site: there, these listings are the check.
   Grant the Team model to the groups in `SPLUNK_TOOL_GROUPS` only, never to everyone.
10. **Rollback.** Set `SPLUNK_GATEWAY_ENABLED=false` and re-run `airgap:deploy`. Helm
    removes the gateway objects, and Open WebUI loses the connection and the tool
    server. The Team model row stays in the database but cannot answer (no
    connection); delete it in the admin UI if wanted. The Docs models are unaffected.
    With the GitLab gateway still on, the model ids change as well
    ([both gateways on](#team-models-both-gateways)).
11. **Go-live checklist.** Before team members use it:
    - ADR-0010 go-live inputs 1 (identity, oidc mode only), 2 (Open WebUI's LiteLLM
      key and tool-call parsing), 3 as amended by ADR-0015 (steps 1 to 5 and 8), 5
      (quota and CIDRs, [sizing](#3-render-pipeline)) and 6 (below);
    - ADR-0015's open site checks 1 to 8, with the probe receipt;
    - TD8 acceptance: the task settings read back off, the Team model reads back
      `function_calling: native`, and `/api/v1/tasks/...` gets the proxy's 403;
    - the security or data owner's confirmation that ADR-0007 S3 covers tool output
      in chats (go-live item 6).

<a id="gitlab-gateway-deploy"></a>
## Team tools: GitLab gateway (ADR-0014)

The [GitLab gateway](team-tools.md#gitlab-gateway) reads the site GitLab's REST v4 API
with one read-only team token ([ADR-0014](adr/0014-gitlab-team-token-gateway.md) E4). It is
offered the way the [Splunk gateway](#splunk-gateway-deploy) is: by default through its own
Team model on Open WebUI, and no Docs model has a tool attached
([a default, not a lock](#team-models-both-gateways)). It is **off by default**:
`GITLAB_GATEWAY_ENABLED` in `airgap.env` (strict boolean, `teamTools.gitlab.enabled`).
With it off, none of the objects or settings below render, and every other object is
byte-identical to a render without them. Either gateway can be on alone, or both.

**What `GITLAB_GATEWAY_ENABLED=true` renders.** The Splunk gateway's objects and rules,
for this gateway:
- `ConfigMap/rag-gitlab-gateway` with `config.json` (step 5) and `ca-bundle.crt`
  (step 2), mounted read-only at `/etc/mainframe-rag/gitlab-gateway`. A change to either
  rolls the pod.
- `Deployment/rag-gitlab-gateway`: `python3 -m rosetta.gateways.gitlab` on the agent
  image, port 8080, `/healthz` probes, `restricted-v2` hardening, one replica with
  `Recreate` (its per-caller limits live in process memory). Environment:
  `GATEWAY_CONFIG_FILE`, `GITLAB_AUTH_MODE`, `GITLAB_TOKEN` (Secret key `gitlab-token`),
  and `GITLAB_GATEWAY_BEARER_SECRET` (`bearer-secret`, bearer mode) or the optional
  `GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET` (`token-exchange-client-secret`, oidc mode).
- `Service/rag-gitlab-gateway`: ClusterIP on 8080. No Route.
- `NetworkPolicy/rag-gitlab-gateway`, rendered whatever `AGENT_NETWORK_POLICY` says.
  Ingress only from the Open WebUI pods on 8080 (ADR-0014 D4 guard (a)). Egress only to
  cluster DNS, `GITLAB_GATEWAY_EGRESS_CIDRS` on `GITLAB_GATEWAY_EGRESS_PORT` (default 443)
  and, in oidc mode, `GITLAB_GATEWAY_IDP_EGRESS_CIDRS` on `GITLAB_GATEWAY_IDP_EGRESS_PORT`
  (default 443). No Vault egress (ADR-0014 D5).
- Open WebUI side: the LiteLLM connection, model id `team.<LLM_MODEL_REASONING>`, key and
  settings that the Splunk gateway has alone ([above](#splunk-gateway-deploy)), and this
  gateway's `TOOL_SERVER_CONNECTIONS` entry,
  `http://rag-gitlab-gateway:8080/mcp`, id `gitlab` (tool id `server:mcp:gitlab`). In bearer
  mode its key is `$(ROSETTA_GITLAB_GATEWAY_KEY)`, filled from the Secret by the kubelet; in
  oidc mode it is `system_oauth`. `NetworkPolicy/rag-openwebui` adds egress to the gateway
  pods on 8080.

<a id="team-models-both-gateways"></a>
**Both gateways on: one Team model per tool set.** Each tool set has its own Team model
(ADR-0010 TD1), and step 9 attaches one tool server to each. ADR-0011 D4 gives the reason
for separate models: tool output is untrusted. A new chat with a Team model then starts
with that model's tools only, which is a default and not a lock (below).
- *What renders.* Open WebUI lists two tool servers, Splunk first, and one connection
  entry per gateway instead of the single one. Both entries go to the same LiteLLM
  endpoint (`OPENAI_API_BASE_URLS` names it twice) with the same own key
  `openwebui-llm-api-key`, each limited to `LLM_MODEL_REASONING`. v0.13.4 pairs keys with
  URLs by position and gives a missing key the empty string, so the one Secret key is
  repeated through the dependent variable `ROSETTA_TEAM_MODEL_KEY`; a key that held `;`
  would be split and LiteLLM would refuse it. The model ids are
  `team-splunk.<LLM_MODEL_REASONING>` (the Splunk Team model) and
  `team-gitlab.<LLM_MODEL_REASONING>` (the GitLab Team model);
  `team.<LLM_MODEL_REASONING>` exists only while exactly one gateway is on. Each
  gateway's objects are those it renders alone. *(The two entries are a source reading of
  v0.13.4, `routers/openai.py`, pinned by the chart's tests; not yet exercised live.)*
- *Grants.* Each tool-server entry is granted to its own key's groups, `SPLUNK_TOOL_GROUPS` or
  `GITLAB_TOOL_GROUPS`, and step 9 grants each Team model to the same groups. ADR-0015 E1 (Splunk)
  and ADR-0014 E4 (GitLab) must hold for each key's groups: every member can read the Splunk indexes
  or the allowlisted GitLab projects with their own account.
- *A default, not a lock (accepted by the maintainer, 2026-12-08).*
  Two Team models separate the tool sets by default: a new chat with one Team model starts
  with that model's tools only. The server enforces only the grant on each tool server, and
  every team user holds both grants, so a team user can bring the two sets together. They
  meet in one chat in at least four ways: the chat's tool menu (ticking the other tool server); both
  Team models selected for one chat; a prefilled link that pre-ticks tool servers and fills
  the prompt (the user still sends it); and changing the model, or `@`-mentioning the other
  one, in a chat whose history holds the other tool's output (the tools are swapped, the
  stored output is replayed to the new model). Nothing refuses these, and text injected
  through one tool's output can then steer the other tool set, within what its gateway
  allows. This is accepted because both tool sets are read-only, bounded by their gateways,
  and return only what that user may already read (ADR-0015 E1 and ADR-0014 E4, which the
  site attests for the team group). A lock is to be revisited before any tool that writes.
- *Why nothing refuses them.* In v0.13.4 the browser chooses a chat's tool ids, the server
  takes them from the request and checks each tool server's grant, and tools are listed by
  grant, not by model (`Chat.svelte`, `utils/middleware.py`; a source reading). The chart
  does not set `USER_PERMISSIONS_CHAT_MULTIPLE_MODELS` (on by default), and the allow-list
  proxy does not inspect request bodies. With Builtin Tools off
  ([step 9](#team-model-builtin-tools)) a Team model does not, by default, read the user's
  other chats itself. Tell team members to keep each tool set in its own chat, with one Team model;
  that is advice, and nothing enforces it.
- *Going from one gateway to two, or back.* The model ids change at that deploy, so
  repeat step 9 for the new ids. With both gateways on, `airgap:deploy` prints one fixed
  line that names the two ids and this section; it prints at every such deploy, because
  deploy does not see model rows. A row stored under an id that is no longer a connection
  model stays in the database and v0.13.4 does not list it (`utils/models.py` applies an
  override row only to a connection model of the same id); it is applied again, tools and
  grant as stored, when that id returns, so check it then. A chat stored under an old id
  no longer finds its model: it opens on the user's default model (the pinned default is
  a Docs entry) and keeps its stored tool output, which is replayed to whichever Team
  model the user picks next (the fourth way above). A chat on the earlier single Team
  model with both tool servers holds both tools' output. Tell team members to start new
  chats.

**Refused combinations.** As for Splunk, both layers refuse before any cluster change with
fixed messages that name keys, never values:
- `airgap.env` layer (`validate.sh`, `map_values.py`): `GITLAB_GATEWAY_ENABLED=true`
  without `OPENWEBUI_ENABLED=true`, `LLM_BASE_URL` (or `GATEWAY_BASE_URL`),
  `LLM_MODEL_REASONING`, `GATEWAY_API_KEY_SECRET`, `GITLAB_GATEWAY_SECRET`,
  `GITLAB_GATEWAY_CONFIG_FILE`, `GITLAB_GATEWAY_CA_FILE`, `GITLAB_GATEWAY_EGRESS_CIDRS` or
  `TEAM_MODEL_EGRESS_CIDRS`, or in oidc mode without `GITLAB_GATEWAY_IDP_EGRESS_CIDRS`; an
  auth mode other than `oidc` or `bearer`; a CA file holding anything but PEM
  certificates; a configuration file that is not one JSON object, whose `gateway` is not
  `gitlab`, whose `backend.ca_file` is not `/etc/mainframe-rag/gitlab-gateway/ca-bundle.crt`
  (the gateway alone would fall back to the system trust store; the chart always mounts the
  site CA), whose `backend.max_job_log_read_s` is not in (0, 120] and below
  `limits.tool_timeout_s` (defaults 20 and 30: the gateway's own start-up rule), that has
  no `auth` section in oidc mode, or whose `token_exchange.client_secret_env` is not
  `GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET`. Before any mutation `deploy.sh` requires the
  Secret keys `gitlab-token` (and `bearer-secret` in bearer mode, matching
  `[A-Za-z0-9_-]{32,}`, never printed; `E_GITLAB_GATEWAY_BEARER_SECRET`), and
  `openwebui-llm-api-key` in `GATEWAY_API_KEY_SECRET` (`E_TEAM_MODEL_KEY`).
- Chart layer (direct `helm template/upgrade`): the same checks on `teamTools.gitlab.*` and
  the shared Team model values, except the job-log rule; an empty or null port is refused.
- Both layers, in either mode: no `GITLAB_TOOL_GROUPS`, or an admin role outside it
  ([who may use a live tool](#tool-groups)).

**Caller mode (`GITLAB_GATEWAY_AUTH_MODE`, default `oidc`).** The modes are Splunk's.
`bearer` is ADR-0014 exception B1, the pilot posture: the gateway sees one caller,
`service:openwebui`, and its default limits become 4 calls in flight and 120 a minute for
the whole instance. `oidc` needs the same identity inputs as Splunk's oidc mode, with the
configuration's `auth` audience naming this gateway. In bearer mode the gateway knows no
user, so two guards decide who reaches the team token; validate, deploy and render enforce both:
- Guard (a) is the NetworkPolicy above, rendered whenever the gateway is.
- Guard (b) is `GITLAB_TOOL_GROUPS` ([who may use a live tool](#tool-groups)). An Open WebUI admin reaches a
  tool server and the Team model whatever is granted, so every admin role must be in the key.

  A site lists a group after the E4 premise review (step 1) has confirmed that every member may read
  every allowlisted project. What no refusal can see stays a site record: who is in the group, and the
  Team model's own grant, which is set in Open WebUI (step 9) and not rendered.

**Site procedure.** Step 1 needs the GitLab group owner, steps 2 and 3 the platform team.
1. **GitLab side (group owner).**
   - Create a group access token on the team's group: role Reporter, scope `read_api`
     only, with an expiry. The gateway refuses to start with any scope outside
     `read_api` and `read_repository`, without `read_api`, or with an inactive or revoked
     token (exit 3, [team token](team-tools.md#gitlab-gateway)).
   - Rotation: issue a new token, update `gitlab-token` in the Secret (step 4) and run
     `oc rollout restart deploy/rag-gitlab-gateway`. The token is read and its scopes
     checked only at start.
   - E4 premise: every team-group member can read every allowlisted project (step 5)
     with their own GitLab account. Record it at the site and re-check it when the team
     or the allowlists change. If it fails, stop: per-user tokens need a new decision
     (ADR-0014 D1).
2. **CA bundle.** The PEM certificate(s) of the CA that issued GitLab's HTTPS certificate,
   as a file named by `GITLAB_GATEWAY_CA_FILE`. The chart mounts it as `ca-bundle.crt`.
3. **Egress.** GitLab's IPv4 CIDRs and HTTPS port go into `GITLAB_GATEWAY_EGRESS_CIDRS` and
   `GITLAB_GATEWAY_EGRESS_PORT`; in oidc mode the IdP's into
   `GITLAB_GATEWAY_IDP_EGRESS_CIDRS` and `GITLAB_GATEWAY_IDP_EGRESS_PORT`. The team model's
   `TEAM_MODEL_EGRESS_*` are shared with Splunk. Policies match the address after Service
   translation, as in Splunk's step 3.
4. **Secrets.** Create the Secret named by `GITLAB_GATEWAY_SECRET` with `gitlab-token`
   (step 1) and, in bearer mode, `bearer-secret` from `openssl rand -hex 32` without its trailing newline. To rotate
   the bearer secret, update it and restart both `deploy/rag-gitlab-gateway` and
   `deploy/rag-openwebui`. Open WebUI's own LiteLLM key `openwebui-llm-api-key` goes into
   the Secret named by `GATEWAY_API_KEY_SECRET`, as in Splunk's step 4. No value goes into
   `airgap.env`.
5. **Gateway configuration.** Start from
   [deploy/gateways/gitlab-gateway.example.json](../deploy/gateways/gitlab-gateway.example.json)
   ([backend keys](team-tools.md#gitlab-gateway)):
   - `gateway`: `gitlab`.
   - `auth`: oidc mode only; leave it out in bearer mode.
   - `limits`: leave out `rate_per_minute` and `max_concurrent_per_user` to keep the
     bearer defaults, or set them deliberately; `tool_timeout_s` must stay above
     `backend.max_job_log_read_s`.
   - `backend`: `base_url` (GitLab's https origin), `ca_file` exactly
     `/etc/mainframe-rag/gitlab-gateway/ca-bundle.crt`, and `allowed_groups` and
     `allowed_projects` cut so that the E4 premise holds (step 1). GitLab holds the
     team's tooling, configuration and CI repositories; source code stays on z/OS.

   Keep the file at the site, never in this repository, and set
   `GITLAB_GATEWAY_CONFIG_FILE` to its path.
6. **Groups.** Set `GITLAB_TOOL_GROUPS`, as in Splunk's step 6.
7. **Enable.** Set `GITLAB_GATEWAY_ENABLED=true` and `GITLAB_GATEWAY_AUTH_MODE=bearer`
   (B1, the pilot; unset means `oidc`) or `oidc`, then run
   `sh scripts/tools/run-task.sh airgap:validate` and
   `sh scripts/tools/run-task.sh airgap:deploy`. The gateway serves only after its
   start-up token check passes; exit 2 (configuration) or 3 (token refused) restarts the
   pod, and it never becomes Ready. Read the reason in the one log line
   `{"action":"gitlab_gateway_start","decision":...}`
   (`oc logs deploy/rag-gitlab-gateway`). `airgap:deploy` waits for it after the docs
   Pipe, prompts and the Splunk gateway: not Ready within 330 s fails the deploy with a
   fixed message, the docs front end already deployed.
8. **Site probe.** In the running pod, with the gateway's own configuration and token:

   ```sh
   oc exec deploy/rag-gitlab-gateway -- python3 -m rosetta.gateways.gitlab \
     --site-probe --job <allowlisted project>:<job id with a long log> \
     --issue <allowlisted project>:<iid with label or state changes> \
     --receipt /tmp/gitlab-probe.json
   ```

   When the pod crash-loops, run it in a debug copy that keeps the pod label, so the
   gateway NetworkPolicy admits its egress *(not yet run at a site)*:
   `oc debug deploy/rag-gitlab-gateway --keep-labels=true -- python3 -m
   rosetta.gateways.gitlab --site-probe`. The receipt holds one line per check with
   counts and fixed reasons, never paths, ids, text or the token. What to change
   ([ADR-0014 open site checks](adr/0014-gitlab-team-token-gateway.md#open-site-checks-before-go-live)):
   - `gitlab.token_scopes` fail: issue the token again with `read_api` only (step 1).
   - `gitlab.version` `inconclusive`: a GitLab major other than 17; a human decides.
   - `gitlab.job_trace_stream` fail: raise `max_job_log_read_bytes` or
     `max_job_log_read_s` (below `limits.tool_timeout_s`), or check the egress.
   - `gitlab.issue_notes_filter` `filter_refused`: the site GitLab refuses the notes
     filter, and `list_issue_notes` without `include_system` fails there until the gateway
     stops sending it (a code change; ADR-0014 site check 5). Record it.

   Exit codes: 0 when no check failed (read every `inconclusive` line), 1 when one failed,
   2 on a configuration or target error, 3 on an unexpected error. Repeat steps 5, 7
   and 8 until the probe passes.
9. **Team model (admin UI).** One Team model per tool set
   ([both gateways on](#team-models-both-gateways)); never attach both tool servers to
   one model.
   - *This gateway alone.* Edit the connection model `team.<LLM_MODEL_REASONING>` as in
     Splunk's step 9, with the name "Team – GitLab" and the tool GitLab
     (`server:mcp:gitlab`) and no other tool server.
   - *Both gateways on.* Do Splunk's step 9 once for each connection model:
     `team-splunk.<LLM_MODEL_REASONING>` is "Team – Splunk" with the tool Splunk
     (`server:mcp:splunk`) only, and `team-gitlab.<LLM_MODEL_REASONING>` is
     "Team – GitLab" with the tool GitLab (`server:mcp:gitlab`) only. Each has native
     function calling, Builtin Tools off and access for the team group only.

   Verify who sees the tools as in Splunk's step 9. The team user lists each Team model,
   and its `info.meta.toolIds` is exactly that model's one tool server
   (`["server:mcp:splunk"]` or `["server:mcp:gitlab"]`). The non-team user lists no
   Team model and no tool server. Signed in as an admin, whose `/api/models` lists every
   model, check that no entry lists both tool servers and that each Team model's
   `info.meta.capabilities.builtin_tools` is `false`. At a site this look is the whole
   check, and nothing refuses an admin who attaches both tool servers to one model. The
   Kind `openwebui` lane's `team-model-one-tool-set` and `team-model-builtin-tools-off`
   checks run in the lane only, on the lane's own one-gateway row: they fail a listing in
   which any model carries more than one tool server, or a Team model has Builtin Tools on
   ([team tools](openwebui-dev.md#team-tools-lane)).
   Grant each Team model to its key's groups only, never to everyone.
10. **Rollback.** Set `GITLAB_GATEWAY_ENABLED=false` and re-run `airgap:deploy`. Helm
    removes the four gateway objects and Open WebUI loses the GitLab tool server; the
    Splunk gateway's objects, when on, and the Docs models are unaffected. With Splunk
    still on, its Team model id returns to `team.<LLM_MODEL_REASONING>`: do Splunk's step 9
    for that id ([both gateways on](#team-models-both-gateways)). With Splunk off too, Open
    WebUI also loses the LiteLLM connection, as in Splunk's step 10.
11. **Go-live checklist.** ADR-0014's open site checks 1 to 5 with the probe receipt;
    the E4 premise record (step 1); the Team models' grants (step 9); and the Splunk procedure's
    TD8 acceptance and go-live item 6, which apply to each Team model.

<a id="configuration-contract"></a>
<a id="zos-read-deploy"></a>
## Read-only z/OS dataset reads: the FTP bridge (ADR-0012)

The read-only FTP bridge serves the Docs-path z/OS reads that
[ADR-0012](adr/0012-zos-dataset-read-pilot.md) approves for the pilot. The
agent plans those reads and the Docs models stay tool-free
([agent: source observations](agent.md#source-observations)). It is **off by
default**: `ZOS_READ_ENABLED` in `airgap.env` (strict boolean,
`zosRead.enabled`). With it off, none of the objects or settings below
render, and every other object is byte-identical to a render without them.
One owner validates the keys and refusals for `validate.sh`, `airgap:config
check` and `map_values.py`: `model_config.zos_read_config`. The chart
repeats the refusals for a direct `helm` render in
`rosetta.zosReadEnabled` (`_helpers.tpl`).

**What `ZOS_READ_ENABLED=true` renders** (`templates/zos-bridge.yaml`).
- `Deployment/rag-mcp-ftp` (label `app: rag-mcp-ftp`, container `bridge`). It runs
  `python3 -m rosetta.mcp --transport http --host 0.0.0.0 --port 8081`
  on the **agent image**, so it adds no image and no pin, and `deploy.sh` checks
  that its pod runs the verified agent digest (role `zos_bridge`). It has
  `/healthz` probes and is hardened like the agent (`restricted-v2`, read-only
  root, no service-account token, `/tmp` emptyDir). Replicas are fixed at 1
  with `Recreate`, because the logon-failure breaker (D9) is per pod and
  the site's security product permits the ID from the bridge's source address
  ([below](#zos-source-address)). Environment: `MCP_FTP_HOST`,
  `MCP_FTP_PORT`, `MCP_FTP_TRANSPORT_MODE`, `MCP_FTP_PLAIN_ACCEPTED` (plain
  only) or `MCP_FTP_CA_FILE` (ftps only), `MCP_FTP_ENCODING`,
  `MCP_DATASET_ALLOWLIST`, `MCP_LIBRARY_ALLOWLIST` (only when
  `ZOS_READ_LIBRARY_ALLOWLIST` is set), `MCP_ENABLED_TOOLS`, the optional JES prefix
  lists, `MCP_DATASET_ATTRIBUTES` (only when `ZOS_READ_DATASET_ATTRIBUTES=true`),
  `MCP_FTP_DATASET_FORM` and `MCP_FTP_MEMBER_FORM` (each only when its
  `ZOS_FTP_*_FORM` key is set; see [name forms](#zos-name-forms)),
  `MCP_FTP_MAX_SESSIONS` (only when `ZOS_FTP_MAX_SESSIONS` is above 0; see
  [session cap](#zos-session-cap))
  and `MCP_NODE_IP` (the node's address, from the downward API's
  `status.hostIP`, which the probes print). With `ZOS_BRIDGE_NODES` set
  (`zosRead.nodeNames`) the pod also gets a required node affinity on
  `kubernetes.io/hostname` for exactly those names; empty (the default), no
  affinity renders and the scheduler places the pod as before. The credentials are Secret references only: `MCP_FTP_USER` and
  `MCP_FTP_PASSWORD` (keys `ftp-user` and `ftp-password`, the dedicated
  READ-only ID, Secret `ZOS_READ_SECRET`) and `MCP_BRIDGE_AUTH_TOKEN` (key
  `bridge-token` of its own Secret, `ZOS_BRIDGE_TOKEN_SECRET`). The chart
  never renders `--mock` or `MCP_MOCK_DIR`.
- `ConfigMap/rag-mcp-ftp` (ftps only): the site CA (`ZOS_FTP_CA_FILE`'s
  content), mounted read-only at `/etc/rosetta/mcp-ftp`. A change rolls the pod.
- `Service/rag-mcp-ftp`: ClusterIP on 8081. There is no Route.
- `NetworkPolicy/rag-mcp-ftp`, rendered whenever the bridge is. Ingress comes
  only from agent pods (`app: rag-agent`) on 8081, and callers also present the
  bearer (D4). Egress goes only to cluster DNS and `ZOS_FTP_HOST_IP`/32 on
  `ZOS_FTP_PORT` (default 21) and `ZOS_FTP_PASSIVE_PORTS`. It needs an
  enforcing CNI.
- Open WebUI (when on) gets `RAG_ZOS_AUDIT_TAG=true` and `RAG_ZOS_AUDIT_KEY`
  from `ZOS_READ_AUDIT_SECRET` / `ZOS_READ_AUDIT_SECRET_KEY` (default `audit-key`)
  by Secret reference. This holds exactly when the agent's reads are on, dry
  run included. The docs Pipe then adds a keyed, non-authorizing audit tag of
  the Open WebUI user id to every agent call (ADR-0012 D3(d); the Pipe side is
  `files/openwebui/docs_pipe.py`). The key is
  printable ASCII only, hex or base64 of at least 32 random bytes (site
  procedure, step 2). The Pipe refuses a shorter key and then answers nothing;
  so do raw binary bytes. `RAG_ZOS_AUDIT_TAG` is always the exact string `true`;
  no value or setting renders it otherwise.
  **Reads need a release whose docs Pipe carries the audit tag.** With
  Open WebUI on, the chart refuses reads unless the Pipe it ships
  (`files/openwebui/docs_pipe.py`) contains the string literal
  `"RAG_ZOS_AUDIT_TAG"` that the audit tag code defines; without that code the Pipe would
  ignore both variables and the reads would be unattributed.
- The Pipe secret, in a Secret of its own (`ZOS_READ_PIPE_SECRET`,
  `zosRead.pipeSecret.secretName`, data key `pipe-secret`): Open WebUI (when
  on) gets it as `RAG_ZOS_PIPE_SECRET` and the agent as
  `ZOWE_MCP_PIPE_SECRET`, both by Secret reference to the same key. The Pipe
  sends it on each agent call; the agent plans a read (live or dry run) only
  for a request that carries it, and any other request is answered exactly
  as with reads off. The value is at least 32 characters, each
  `A-Z a-z 0-9 _ -`, like the bridge bearer. Its readers are the two pods, the
  readers of the Secret and Open WebUI admins (Functions run code).
- The agent gets `ZOWE_MCP_ENABLED=true`,
  `ZOWE_MCP_BASE_URL=http://rag-mcp-ftp:8081`, `ZOWE_MCP_AUTH_TOKEN` (the same
  `bridge-token` reference, from `ZOS_BRIDGE_TOKEN_SECRET`), `ZOWE_MCP_PIPE_SECRET`
  (above) and `ZOWE_MCP_DRY_RUN` (`ZOS_READ_DRY_RUN`). It
  never references the Secret that holds the z/OS ID.
- The chart does **not** render the `EgressIP` (`k8s.ovn.org/v1`, cluster
  scoped). Cluster-admin creates exactly one, with its `podSelector` scoped to
  `app: rag-mcp-ftp`, and the site binds the ID to that address in its
  security product (D4, D8(b); RACF example: a terminal alias). The label is
  part of that site contract.

<a id="zos-session-cap"></a>
**Session cap (`ZOS_FTP_MAX_SESSIONS`, off by default).** The bridge logs on
as one ID for every chat user and opens one FTP session for each call it runs,
as many at once as it has worker threads. For a site whose FTP server limits
the sessions of one user, `ZOS_FTP_MAX_SESSIONS=N` (`zosRead.ftp.maxSessions`,
1 to 32; the pod gets `MCP_FTP_MAX_SESSIONS`) makes the serving bridge process
hold at most N FTP sessions open at any instant. Unset or 0, nothing renders,
the bridge keeps no limit and no request, answer or log line changes.

- **A session** is one control connection with the data connection of its
  current transfer. A call takes a slot after the policy check and before its
  connection is opened, and gives it back once `QUIT` was tried and the
  socket is closed: after a read, a refused logon, a failed transfer, and a
  `QUIT` that got no answer alike. Every tool call is counted, the spool
  stream and the extra commands of a name form `auto` included (they run on
  the call's own session).
- **The wait.** A call that finds no slot waits in the bridge, in the order
  calls reach the cap, until `MCP_FTP_TIMEOUT_S` (15 s, or a longer `ZOWE_MCP_TIMEOUT_S`) after its request
  arrived. Time queued for a worker thread counts, and the wait for the logon
  slot (D9) takes what is left of the same deadline, so a call opens its
  connection within one FTP timeout of arriving or not at all. A call out of
  time opens nothing and is answered `timeout`, the code of a slow FTP step.
  Unless the FTP timeout is set by hand, both equal `ZOWE_MCP_TIMEOUT_S`, so
  the agent's own client mostly gives up at the same instant, before it
  reads that answer, and records `timeout` too: whichever ends first, the turn
  states that the z/OS bridge timed out. So does a call the bridge's
  [call deadline](#zos-call-deadline) ends. A bridge the agent cannot connect to is
  `upstream_error` ("the z/OS bridge call failed"). Once a call has its session, each
  step (connect, each reply, each data read) waits up to the FTP
  timeout, and the whole call ends at its call deadline; `QUIT`, and the `ABOR` of a read
  stopped at a cap, have 1 s in all each (`ftp_backend.QUIT_WAIT_S`), and the spool stream has
  shorter totals of its own (`MCP_FTP_SPOOL_STREAM_MAX_S`,
  `MCP_FTP_SPOOL_STREAM_MAX_BYTES`). A server that stops answering in a
  transfer keeps a slot for up to one FTP timeout and a second after its last byte (the
  data wait, then the `QUIT` wait) or until the call deadline, whichever
  comes first; one that keeps sending a byte now and then keeps it until the
  call deadline (in its logon's `PASS` reply, until one FTP timeout after the
  deadline), no longer. N such sessions make every other call answer
  `timeout` until they end: with a cap, a stalled server costs waiting calls
  instead of sessions.
- **A caller that left.** The agent gives up at its own timeout
  (`ZOWE_MCP_TIMEOUT_S`, 15 s) and closes its request. Under the cap the
  bridge sees that: a waiting call whose caller is gone is woken, leaves the
  line and opens no session, and the check is repeated right before the
  connection is opened. A call already in its session finishes it, by its
  call deadline at the latest.
- **Threads.** A waiting call holds one of the bridge's worker threads (32 at
  most, fewer where the process sees fewer than 28 CPUs). When all are held,
  further calls queue for a thread under the same deadline. `/healthz` uses no
  worker thread and answers as before; a call's `mcp tools/call` line is
  written when it gets its thread, before it waits for a slot.
- **What it bounds.** The cap bounds the connections the BRIDGE holds open (for
  at most each call's deadline; a call cut while the reply to its logon's `PASS`
  is awaited holds its session and its slot up to one FTP timeout longer, the
  one cost of counting a refused logon that arrives late), not
  what a stalled FTP server still counts as logged on after the bridge closed
  its side. A healthy server may also count a closed session for a moment
  after the bridge opened the next one. The bound is per bridge process. The
  chart runs one (`replicas: 1`, `Recreate`, one process), and a rollout
  ends the old pod before it starts the new one; a pod that was deleted,
  evicted or cut off with its node may still be ending while its replacement
  starts. `--site-probe` and `--probe` are processes of their own, one
  connection each, outside the count; so is anything else that logs on with
  the same ID.
- **Sizing.** Take the server's limit of sessions for one user, subtract one
  for a probe run and whatever else uses the ID, and set N at or below the
  rest. Leave more room where the server is slow to end sessions that were
  closed on it: until it ends them it counts them on top of the N the bridge
  opened since. Too little room does not make a call wait: the server refuses
  the next logon, and when it answers that with anything but `421` the bridge
  [stops all logons](#zos-logon-stop) until an operator acts. Against the agent: each agent replica has at most
  `TOOL_RESEARCH_ZOS_IN_FLIGHT` further reads and one first read for each
  request in flight (`REQUEST_MAX_CONCURRENT`), so with N at or above that
  sum over the agent replicas no read waits for a slot while the server
  answers; below it, the reads above N wait and, past the FTP timeout, come
  back unavailable (the wait, above).
- **In the log** (stderr, counts only): `mcp bridge: ftp session wait limit=N
  open=N waiting=K` when a call starts to wait, `mcp bridge: ftp session wait
  timed out limit=N open=N waiting=K` when one runs out of time, and `mcp
  bridge: ftp session not opened, caller left limit=N open=N waiting=K`. The
  bridge has no metrics endpoint; these lines are the record.

<a id="zos-call-deadline"></a>
**Call deadline (no key of its own).** Each tool call that passes the bridge's
policy check runs under one total deadline: the agent's z/OS read timeout
`ZOWE_MCP_TIMEOUT_S` (15 to 120 s, default 15), counted from the moment the call
reaches the bridge, before it queues for a worker thread or a session slot. The
chart renders that tunable into the bridge as `MCP_FTP_CALL_TIMEOUT_S` (always,
with reads on: the agent's default 15 s when the tunable is unset), so the agent's
wait and the bridge's deadline cannot differ. A bridge started without the value
(by hand, the probes) applies no total deadline: it cannot know how long its
caller waits, and a deadline shorter than that wait would cut calls the caller
still waits for. The waits inside a call follow the value (`bridge.ftp_waits`): one FTP step
may take all of it, and the reading of one job log 8/15 of it, so 15 s and 8 s at the default and
60 s and 32 s at 60; `MCP_FTP_TIMEOUT_S` and `MCP_FTP_SPOOL_STREAM_MAX_S` in the bridge's environment
go first. Raise the key when long job logs come back without their end. A
server that keeps sending a byte now and then restarts those waits, never the
deadline. When it passes, the bridge shuts down the call's control connection and
the data connection of its transfer (a read blocked on either ends at once),
closes the session, gives its slot back under the cap and answers `timeout`
("FTP operation timed out"), whatever the cut reads returned. A result that was complete
before it is kept: the close that follows can neither replace it nor hold it back for more than a second. The agent has
stopped waiting by then (its wait started before the request reached the
bridge), so it misses no answer it could still have read; either way it records
`timeout`, as above. The cut does
end work whose result only the bridge keeps, and two such results are kept. A
read's [name form](#zos-name-forms) under `auto` is learned when the server
accepts its `RETR`, before any cut. The reply to a `PASS` already sent is still
read past the deadline, up to the deadline plus one `MCP_FTP_TIMEOUT_S` in all,
so a refused logon is counted by the logon breaker (D9) and later calls send no
credentials; the cut is obeyed at the next command or at that bound, and of cut
logons that got no reply the second in a row [stops further ones](#zos-logon-stop). A listing under `auto` still
learns only from a listing it read (see name forms). A connection attempt under way at the deadline is
not cut: it ends within its own wait and logs on to nothing. A stdio bridge
started with the value runs each call under it from when it reads the call;
`--probe` and `--site-probe` have none. After every call, whatever ended it, the bridge closes
the FTP control connection itself once `QUIT` was tried, answered or not (the log then says `mcp bridge: FTP
session closed without an answer to QUIT`). A read stopped at a cap sends `ABOR` first; when that gets no answer
the connection is closed without a `QUIT` (the line then ends in `ABOR`) and the cut result is still returned. A bridge
given a value at or below its spool stream total (`MCP_FTP_SPOOL_STREAM_MAX_S`,
at least 8 s unless set) refuses to start with `call_timeout_s must be above spool_stream_max_s`
(only a value set by hand can be that low: the chart renders 15 s or more).

<a id="zos-source-address"></a>
**The source address the z/OS side sees: two topologies.** The site's security
product (RACF, ACF2 or Top Secret) permits the read-only ID's logon from the
bridge's source address, and the site firewall admits that address to the LPAR.
Topology A is ADR-0012 D4 as accepted. Topology B is
[ADR-0012's amendment (proposed 2026-12-11)](adr/0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-11-worker-node-addresses-as-a-second-source-address-topology):
it is not in effect until the maintainer accepts it.

| | A: dedicated egress address (recommended) | B: worker-node addresses |
|---|---|---|
| Source address | The one `EgressIP` scoped to `app: rag-mcp-ftp` | Normally the address of the node the pod runs on (OVN-Kubernetes translates pod traffic to it); on a node with several interfaces it may differ from `status.hostIP`, so the site confirms it at the first logon |
| Platform prerequisite | Cluster-admin creates the `EgressIP` | None |
| What the site permits | That one address | The address of every worker the bridge may run on: every schedulable worker, or only the nodes in `ZOS_BRIDGE_NODES` |
| Where a captured password can be used from | Only the bridge's one address | Any workload, in any namespace, on a permitted worker node |
| What reaches the z/OS FTP ports (TCP 21, `PASSIVEDATAPORTS`) | Only the bridge | Every workload on a permitted node, for a logon with any user ID; the chart's NetworkPolicy limits only this release's pods |
| A node added later | Not admitted: it has another address | Admitted without any record in this repository when its address falls in a permitted range; the acceptance names the range and who reviews additions |
| Transport | Plain FTP sends the password and the read text in clear text in both topologies. Plain transport is its own recorded acceptance (`ZOS_FTP_PLAIN_ACCEPTED`, D5), independent of the topology; verified FTPS (`ZOS_FTP_TRANSPORT_MODE=ftps`, pinned, no fallback) protects both in transit | Same as A |
| Who accepts it | The security owner (D4, D5) | The security owner, in writing, with the permitted addresses, range or pinned nodes, recorded at the site before the first live read; the platform owner re-records them when a node is added, replaced or re-addressed |
| Cost | A cluster-scoped object from the platform team | With `ZOS_BRIDGE_NODES` set and every named node drained, tainted or removed, the pod stays Pending and reads are unavailable until a named node returns or the key changes |

Without `ZOS_BRIDGE_NODES` a permitted set narrower than every schedulable
worker fails the first time the pod lands elsewhere. **Symptom of a node missing
from the permitted set:** the z/OS side refuses the logon (FTP 530), and the bridge
[stops all logons](#zos-logon-stop). Compare the node address the probes print (step 4)
with the permitted set, fix the set or the pin, and only then let logons start again.

<a id="zos-logon-stop"></a>
**A refused logon stops all logons (D9).** Security products suspend a user after a few refused passwords in a
row, and everybody reads with this one user. So the bridge sends no logon after a refused one, however long it
waits, until an operator acts. Every reply to the user name or password other than success counts as a refusal,
an address that is not permitted included; only `421` (service not available) does not. The security product may
also have counted a logon whose answer the bridge did not record: the server did not reply, or the container or the site
probe was stopped during it. So the bridge counts each logon before it sends it, and the second in a row without
an answer stops the logons too. Only a good logon or an operator clears the count.

*What you see.* The pod `rag-mcp-ftp` is running and not Ready (`0/1`), and `GET /healthz` answers
`"logon_breaker_open": true`. Users read "the z/OS logon is blocked" and get the documentation answer.
`airgap:deploy` reports the bridge as not Ready if it did not replace the pod. At the latest at the next
read, the pod's log says which of three it is:

| The line starts | Check |
|---|---|
| `mcp bridge: the z/OS FTP logon was refused` | The password and the user, as below |
| `mcp bridge: two z/OS FTP logons in a row ended without a recorded answer` | Why the container restarted (`oc describe pod`), whether a site probe was cut off, whether the FTP server answers; then as below, since either logon may have been refused |
| `mcp bridge: the count of z/OS FTP logons cannot be read or written` | The pod's `/tmp` volume: full or read-only. Nothing was refused; once it can be written, the next read logs on again |

*What to do.* Do not restart the pod to try again: each new pod sends the password once more. Ask the
security team whether a logon was refused, why, and whether the user is suspended. Then:
1. correct the Secret in `ZOS_READ_SECRET` if the password was wrong or had expired;
2. `oc -n "$NAMESPACE" rollout restart deploy/rag-mcp-ftp`, which also reads the new Secret;
3. run the site probe once, at once (step 4 below). Its one logon is the test of the password. The probe and the bridge in
   that pod keep one count and log on one at a time: a refusal stops both.

Do the same after every password change, and before you turn `ZOS_READ_DRY_RUN` off for the first time.
Change the password in the Secret at the same time as on z/OS, and before it expires.

*How many refused passwords there can be.* Ask the security team for the limit of this user and what resets its count.
What this release sends without a good logon in between must stay fewer than that limit. One pod sends two at most:

| Event | Passwords sent |
|---|---|
| Bridge pod with a refused password, whatever users ask, however often the container restarts, a site probe in the same moment included | 1 |
| The same after one logon without a recorded answer: no reply, or the container or the probe was stopped during it | 2 |
| Each new pod with the same password: a restart, a deploy that changes the pod, a drained node, at worst a node that lost power | Starts at zero: 1 more at the first read, 2 at most |
| `POST /admin/reset-logon-breaker` (503 `not_reset`: a logon is under way or the count cannot be written; nothing changed) | As a new pod |
| `--probe`, start-up, validate, deploy, the tool qualification, the other name forms of one read | 0 |

With a [systems file](#systems-file) each connector has its own user, count and stop (`rag-mcp-ftp-NAME`), and one stopped connector stops no other. A pod
is replaced, never run beside its successor (`Recreate`, 1 replica). Only while an entry gets another name, or a site moves between the
single keys and the file, do an old and a new pod hold one password for a moment.

*The check before a deploy* (accepted 2026-12-25). Before any change `airgap:validate` and `airgap:deploy` ask each running pod with the label `app: rag-mcp-ftp`,
whatever settings made it: from file to file, from the file to the single keys and back, with an older operator file or release that has this check. They refuse (`E_ZOS_LOGON_STOPPED`) when
one has stopped its logons, its Secret was not written since that pod started, and a new pod would hold that password, also under another Secret's name.
- *A pod that goes away* (reads off, `enabled: false`, an entry taken out): the deploy keeps the Secret's name and the time in the ConfigMap `rag-zos-logon-stops`,
  so the refusal still comes when the entry or the reads come back. Writing the Secret clears it. If the password was right and the security team resumed
  the user, delete that ConfigMap.
- *What refuses nothing:* a connector that does not answer, or a list or Secret that cannot be read. Each is named. A site that only uses the single keys gets a notice and
  the deploy goes on as before.
- *What the check does not see:* a pod that the cluster moves or that you restart by hand (a moved pod may try a refused password once more), and the
  scripts of a release from before the check. Before you go back to one, correct the password first.

A second release that uses the same z/OS user counts for itself. If the pod can move to another node by itself
while the limit is that low, set `ZOS_READ_ENABLED=false` until the password is corrected.

**What the bridge may read (D2, as amended 2026-12-09).** Two lists, both empty
by default; reads on need at least one, or the word that [leaves it to the security product](#zos-no-lists).
- `ZOS_READ_DATASET_ALLOWLIST` (`zosRead.datasetAllowlist`): exact
  sequential dataset or `DSN(MEMBER)` names. A request is read only when its
  name equals an entry.
- `ZOS_READ_LIBRARY_ALLOWLIST` (`zosRead.libraryAllowlist`): exact library
  (partitioned dataset) names, such as a PROCLIB or a PARMLIB, with no member.
  A request for `LIB(MEMBER)` is read when `LIB` equals an entry, for any
  member name that passes the bridge's name rule. The entry is a whole name,
  never a prefix: `SYS1.PROC` does not admit `SYS1.PROCLIB(X)`, and a name
  one qualifier longer or shorter is a different dataset. A request for the
  bare library is refused (no `NLST` listing), and an entry with a member,
  wildcard, quote or relative generation is refused at validate and render.

In `airgap.env`, write each of the two lists and the two JES prefix lists
once, on one line (optionally `export` and leading blanks), as one literal:
unquoted text without blanks or parentheses, one single-quoted string or one double-quoted
string, followed by the line end or by blanks and an optional `#` comment
(a `#` right after a closing quote is not a comment, so that line is refused).
Single-quote a value that holds `$` or parentheses, for example
`ZOS_READ_LIBRARY_ALLOWLIST='TEAM.A$#B.LIB'` or
`ZOS_READ_DATASET_ALLOWLIST='SYS1.PARMLIB(IEASYS00)'`: unquoted, both stop every
task, like any line that is [no plain setting](#settings-file). For these four
keys a second line for the same key and a value spread over lines are refused too,
so the bridge gets the names that the file shows. A value that comes only from the
process environment is not checked for its form.

Either way each read is one `RETR` of one named member or dataset, with the
same size, decoding, screening, breaker and audit rules, and the same fixed
messages and codes. Names are upper-cased, so case is not a different dataset.
Every member of a listed library, including one added later, is readable by
every member of the groups in `ZOS_TOOL_GROUPS`: list a library only when each of
them may read all of it with their own ID (the D3(a) premise review covers both lists).

<a id="zos-no-lists"></a>
**No lists: the security product alone decides** (accepted 2026-12-23,
[ADR-0012's amendment](adr/0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-22-tool-groups-and-no-name-lists)).
Write the one word `security-product` as the value, and what the z/OS user may read is what z/OS lets that user
read:
- `ZOS_READ_DATASET_ALLOWLIST=security-product` for data sets, libraries and member listings;
  `ZOS_READ_LIBRARY_ALLOWLIST` must then be empty;
- `ZOS_READ_JES_JOBNAME_PREFIXES=security-product` for the job tools; `ZOS_READ_JES_OWNER_PREFIXES` must then be empty.

An empty or missing list never means this: validate, deploy, the chart and the bridge refuse it, so losing
a line in `airgap.env` widens nothing. Validate and deploy print which case is in force for each kind.
Every other bound stays: read verbs only, no job submission, no wildcard in a read, one exact validated name for each
read, the size, rate, session and logon limits, and the pinned egress.

*What the z/OS user needs, and must not have.* Everybody in `ZOS_TOOL_GROUPS` reads with this one user, so ask the
security team for:
- READ on the data sets the group may read, and nothing with UPDATE, CONTROL or ALTER;
- no access to a library or data set that holds passwords, keys or personal data, the security
  product's own data sets, and copies or dumps of any of these;
- no job submission, no operator command, no TSO or other logon than FTP from the
  [bridge's source address](#zos-source-address);
- for the job tools, only the output this group may read. Job output often holds parameters and data.

Ask them also after how many violations the product suspends this user, over what time, and what
it counts: a logon, a refused data set, or each attempt.

*Refused names.* Most FTP servers answer the same for a data set that does not exist and one the user may not read, and the
user sees one line for both: "was not found, or the z/OS user may not read it". Because every such attempt may
count against the shared user, the bridge limits names, not only calls, for each kind that has no list:
- a refused data set or member is not sent again for 10 minutes;
- after 4 refused names from one person, or 12 from everybody, within 15 minutes, a *new* name
  is not sent until the window has passed. A name that was read successfully lately keeps working, for the same person and
  for others. The user reads that no new name is sent for up to 15 minutes.
- A data set or library name that the model proposes must stand in the question or in text already read in
  the turn, so the model cannot try names of its own.

The numbers are fixed. If the product's threshold is lower, or it counts per attempt and
the [name forms](#zos-name-forms) are `auto` (which may send up to four commands for one refused name before it has learned the
form), set the lists, or set both name forms, before you use this mode.
After the security team corrects a permission, clear the 10-minute memory with
`oc -n "$NAMESPACE" rollout restart deploy/rag-mcp-ftp`.

<a id="systems-file"></a>
**Several z/OS systems: one connector for each z/OS user** (accepted 2026-12-25,
[ADR-0012's amendment](adr/0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-24-several-zos-systems)).
Off without the file; a site that sets only the `ZOS_*` keys above renders and answers as before.

1. Copy `docs/systems.example.yaml` to `systems.yaml` beside `airgap.env` and write one entry for each z/OS service user.
   Systems that share their catalog and their security database can stand in one entry; each system stands in one entry only.
2. Create two Secrets for each entry, as in [the bridge's list](#zos-read-deploy): the z/OS user (`ftp-user`, `ftp-password`) and
   the connector's own token (`bridge-token`). The file holds their names, never a value. The docs Pipe's secret and audit
   key stay one for the deployment.
3. In `airgap.env` set `ZOS_SYSTEMS_FILE=systems.yaml` and remove the keys that the file replaces: `ZOS_READ_SECRET`,
   `ZOS_BRIDGE_TOKEN_SECRET`, `ZOS_TOOL_GROUPS`, the four name lists and the `ZOS_FTP_*` keys of the table. Both together are refused.
4. Run `airgap:validate`, then `airgap:deploy`. Both print the file's name, its SHA-256 and one line for each connector.
5. Run the [site probe](#zos-read-deploy) once in each connector's pod (`deploy/rag-mcp-ftp-prod` and so on).

| Field of an entry | Rule of | |
|---|---|---|
| `systems` | | 1 to 16 names of 1 to 8 characters, as users write them |
| `groups` | `ZOS_TOOL_GROUPS` | 1 to 8 Open WebUI groups that may use this connector; every admin role must be in every entry. All entries together name at most 8 different groups |
| `user_secret`, `token_secret` | `ZOS_READ_SECRET`, `ZOS_BRIDGE_TOKEN_SECRET` | a Secret of its own each; one that stands twice, or two that hold one password or one token, are refused |
| `ftp.host`, `host_ip`, `port`, `passive_ports`, `transport`, `plain_accepted`, `ca_file`, `encoding`, `dataset_form`, `member_form`, `max_sessions` | the `ZOS_FTP_*` key of that name | as for a site with one system |
| `connection` | | `ftp` (when left out) or `zosmf`: [over z/OSMF](#zosmf). The other connection's block may stay in the file and renders nothing |
| `zosmf.host`, `host_ip`, `port`, `ca_file`, `code_page` | | for `connection: zosmf` |
| `hints` | | up to 12, each a `name` (44 characters) and what the site `says` of it (160) |
| `enabled` | | `false` leaves the connector out of the next deploy and touches no other |

- **What is read is decided on z/OS alone.** No entry takes a list of names, libraries or jobs: each connector works as with
  [`security-product`](#zos-no-lists), so read there first what each z/OS user needs and must not have. A hint tells the model what
  to prefer and may be repeated in the answer. It refuses nothing, and **everybody in the entry's groups can see it**.
- **One list of systems.** With a [site map](#site-map) the names here must be names of the map, and the map states the
  default system; other names, symbols and libraries stay there. Without a map `default_system` may stand here.
- **What users see.** A user is offered only the systems of connectors that permit one of the user's groups. Every name in an answer carries its
  system (`SYSA:OPS.PROCLIB(PAY)`), and a name that was not found was not found on that system. Without a system in the question the
  [agent decides or asks](agent.md#several-zos-systems).
- **What each entry renders:** `Deployment`, `Service` and `NetworkPolicy` `rag-mcp-ftp-NAME` (and the CA's `ConfigMap`). The rule admits
  that connector to DNS and its own `host_ip` only. All pods keep the label `app: rag-mcp-ftp`, so one `EgressIP` on it gives them all one source address;
  for an address of its own use the label `zos-connector: NAME` as well.
- **One that is down stops no other.** The agent starts without it, and deploy, which waits for each, names those that are not Ready and leaves the rest running.
- **Moving between the single keys and the file,** in either direction, starts new pods. The [check](#zos-logon-stop) refuses it while a logon is stopped.
- **Long chats.** The summary of a long chat, and the docs Pipe when it leaves old messages out (`RAG_ZOS_SYSTEMS=true` on the Open WebUI pod, set by the chart), carry the system that the user named last.
  A summary from before this release, or from before the file, does not: the next question that names no system is asked back once.
- **While a deploy runs** (accepted 2026-12-25) agent and docs Pipe can be of two releases, and only chats so long that old messages are left out notice it. *Upgrade:* the Pipe is installed last.
  Until then such a chat is read on the default system when the messages still sent name none; the answer says which system it read. *Going back* to a release from before the file: until the Open WebUI
  pod is replaced, such a chat can get "The request was refused as invalid. Shorten or rephrase the question and retry."; the same question works after the deploy. Without the file the field is never sent.
- **Running jobs** is off. An entry with a `jobs` block can order them on [one test system](#zos-jobs).

<a id="zos-jobs"></a>
**Assemble and disassemble on a z/OS test system, on a user's order** (accepted 2026-12-25,
[ADR-0027](adr/0027-jobs-on-a-test-system.md)). Off without a `jobs` block in the [systems file](#systems-file); an entry without it runs no job.
A permitted user writes "assemble this on SYST" with a source, or "disassemble member X of library Y on SYST", and gets the report.
What users can write and what they read is in [the agent's contract](agent.md#zos-jobs).

*First set-up, in this order.* Steps 1 to 3 need the z/OS team; nothing is sent to z/OS before step 6.

1. **Choose one path for the service to write under,** such as `DEMO.WORK`. Every source, result and finished record is a data set below it, deleted after a day. If its first
   part is a name of its own (no user ID), it needs a catalog of its own (an alias in the master catalog), or z/OS refuses the first data set.
   Nothing below the path may ever be in a link list, an APF list or a procedure library.
2. **Have the security team extend the profile of the entry's z/OS user,** or make a user and an entry only for jobs. It needs: create, read, write and delete under
   the path; read for the macro libraries and for the load libraries that people will disassemble; submit on the test system only, as itself,
   for the job names chosen in step 3; with `results: spool` also list, read and delete the output of its own jobs. [Over z/OSMF](#zosmf-jobs) it needs a little more. The whole list, with what
   to refuse, is in [the ADR](adr/0027-jobs-on-a-test-system.md#what-rests-on-the-sites-profile-alone). **This profile alone decides what a job may touch;** nothing here repeats it.
3. **Write the JOB statement** with the people who run the test system. Start from `src/rosetta/zos_jobs/templates/job-statement.example`, whose comments say what
   each value costs or gains. `@JOB@` stands where the job's name goes and `@ID@` where the id goes. Name the test system there if other systems could run the job.
4. **Create the group of users** at the identity provider, and [bring it to Open WebUI](#user-group-names) as for the other tools. Permission to read data sets does not count here.
5. **Add the block** to the entry, as `docs/systems.example.yaml` shows, then run `airgap:validate`. An error names the line of the file, also inside the JOB statement. Then `airgap:deploy`.
6. **Look at the finished job; nothing is sent:**
   `CONNECTOR=test CHECK=jcl sh scripts/airgap/zos_jobs.sh` (and with `KIND=disassemble`). `CONNECTOR` is the entry's name in the file. Show it to the z/OS team.
7. **Run the self-test:** `CONNECTOR=test CHECK=self-test sh scripts/airgap/zos_jobs.sh`. It creates, reads and deletes one data set, sends one job that copies a
   line, reads its output and deletes it. Each stage is one line, and the first that failed says what to look at. Exit code 0 means that all passed. It takes up to 2 minutes.
8. **Order one assembly in the chat** as a member of the group, then ask as a colleague for "result of" its id. Somebody outside the group who orders one must be told that jobs are not open.

| Field of `jobs` | Default | |
|---|---|---|
| `enabled` | none, must be set | `false` keeps the checked block and runs nothing |
| `groups` | none, must be set | who may order jobs **and read and delete everybody's** |
| `prefix` | none | the path of step 1 |
| `volume` | none | where the source is expected; another volume is reported and stops nothing |
| `job_prefix` | none | one to four characters; the rest of a job's name comes from its id |
| `job_card` | none | the JOB statement of step 3, as a block text (`|`) |
| `system` | the entry's only system | needed when the entry names several: the one that `ftp.host`, or `zosmf.host`, reaches |
| `results` | `data_sets` | or `spool`: outputs stay in the job's output class, which the connection must be able to read. [Over z/OSMF](#zosmf-jobs) choose `spool` |
| `max_kept` | 20, or 60 with `spool` | jobs kept at once, at most 200. In data sets one job holds up to 56 tracks of the work volume for a day |
| `macro_libraries` | `SYS1.MACLIB`, `SYS1.MODGEN` | what an assembly gets when the order names none |
| `step_libraries` | none | where the assembler and disassembler are, if not in the link list |
| `code_page` | `IBM-1047` | of source and results |
| `volume_hints` | none | what the report says when a source lands on that volume, for example that another system shares it |

- **Everybody in the block's groups sees every job** that this service sent there: result, listing, log and source, and may delete it. If two groups stand in one block, they see each other's.
  The list "jobs on SYST" does not say who sent a job.
- **Readers can see them too, with results in data sets.** The read tools of the same entry can read what lies under the path, for the entry's reading groups. If that is
  not wanted, give jobs an entry with a z/OS user of its own. In the same way the reading groups can read whatever is permitted to the user for the sake of jobs.
- **When no more jobs are taken** because as many are kept as may be: somebody deletes one in the chat ("jobs on SYST", then "delete" and its id), or the oldest go after a day.
- **Sessions.** An order keeps one FTP session of the connector until its job ends, for up to 45 seconds; it does not log on again for each look, because every logon sends the
  password. By default there is no limit. If you set `ftp.max_sessions`, take what reads alone need (2, or more with [reads at the same time](#reads-per-step)) and add one for each order that may wait at the
  same time: 5 for three people. With too few, a call waits up to the FTP timeout; an order then answers that all sessions are in use and nothing was sent, and a read that it timed out.
- **One prefix for each system** if systems share disks or a catalog: with the same one, each lists, counts and deletes the jobs of the other. The file cannot show that, so `airgap:validate` prints a NOTE for
  every prefix that two blocks have.
- **No password in `job_card`.** The JOB statement stands in the connector's `Deployment`, for everybody who may read that.
- **With `ZOS_READ_DRY_RUN=true`** no order reaches z/OS, and the user reads that.
- **After a refused logon** jobs and reads of this entry stop together, because they share the user: [logon stop](#zos-logon-stop).
- **Two people, one job.** While somebody reads a result, a delete of it is refused with the request to try again.
- **An order is never sent twice by the service.** If a connection breaks after the submit, the answer says that it is not known whether the job ran, and how to look.
- **Log lines.** The agent writes `"action":"job_order"` with outcome, system, id and audit tag; the connector writes `zos jobs: …` with system, id, job number and state. No source and no listing is logged.
- **To turn it off,** set `enabled: false` or remove the block, and deploy. Data sets that are left are then deleted by nobody: delete the jobs in the chat first, or have them deleted under the path.

<a id="zosmf"></a>
**Reading a system over z/OSMF instead of FTP** (accepted 2026-12-25,
[ADR-0012's amendment](adr/0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-24-reading-over-zosmf)).
z/OSMF is z/OS's own HTTPS service. Each entry of the [systems file](#systems-file) chooses its connection; left out it is `ftp`, and nothing changes.
**It was built from IBM's books and tested only with a stand-in, never with a real z/OSMF.** So start with a test system and with the site check below.

```yaml
  test:
    connection: zosmf          # ftp when left out: the one word to change, and to change back
    zosmf:
      host: syst.example.invalid
      host_ip: 192.0.2.35
      ca_file: zos-ca.pem
    ftp: {...}                 # may stay for the way back; it renders nothing
```

| Field of `zosmf` | |
|---|---|
| `host` | the name in the server's certificate |
| `host_ip` | the one IPv4 address that the network rule admits; may be left out when `host` is that address |
| `port` | 443 when left out; the rule admits this port only, and no passive ports |
| `ca_file` | the certificate authority as PEM. Required: the certificate and its name are always checked, and nothing turns that off |
| `code_page` | the EBCDIC code page of texts, such as `IBM-1047`; left out, z/OSMF's own default |

*Before you change the word.*
1. The platform team starts z/OSMF with its REST services for data sets and files and for jobs, and gives name, address, port and authority.
2. The security team permits the service user what IBM's z/OSMF configuration guide lists for these two services; for data sets that includes a TSO segment, because z/OSMF
   reads them in a TSO address space of that user. Ask whether the user can then also log on at a terminal, and close that if so. Which data sets and jobs may be read stays decided by the
   security product alone.
3. The firewall admits the bridge to the new port. Leave the FTP rule until you no longer need the way back.
4. Change the word, run `airgap:validate` and `airgap:deploy`. The names `rag-mcp-ftp-NAME`, the label and the Secret with its keys `ftp-user` and `ftp-password` stay.
5. Run the site check once. It only reads, logs on once at most, and not at all while logons are stopped:

```sh
oc -n "$NAMESPACE" exec deploy/rag-mcp-ftp-NAME -- python3 -m rosetta.mcp --site-probe \
  --dataset 'LIBRARY(MEMBER)' --library LIBRARY --job-id JOBnnnnn --migrated A.MIGRATED.DATASET --receipt /tmp/receipt.jsonl
```

The receipt holds counts, closed words and the numbers of refused answers, never a name, a text or a password. `inconclusive` means: not named, or answered in a way the bridge does not know.

| Check | What it proves |
|---|---|
| `zosmf.tls` | the certificate, before any password is sent |
| `zosmf.token` | the one logon |
| `zosmf.info` | that the token is taken, and which release answers |
| `zosmf.entry`, `zosmf.read` | the data set is listed as on disk; its text can be read |
| `zosmf.members` | the member list of the library |
| `zosmf.recall_refused` | a migrated data set stays migrated when it is asked for. Ask the storage team to confirm it |
| `zosmf.jobs`, `zosmf.spool` | the job, its files and its `JESMSGLG` |

*What is the same.* Tools, limits, screening, frames, the audit tag and what users read. **One refused logon [stops all logons](#zos-logon-stop)** of the user: the bridge, the site check and both
connections keep one count in the pod, and the check before a deploy also refuses a change of the connection while a refused password is unchanged. Nothing is recalled from migration or mounted from tape.

*What differs.*
- One logon serves all calls until z/OSMF ends its token; then the bridge logs on once more. FTP logs on for each call.
- At most 4 calls are served at once by each connector, because z/OSMF reads data sets in TSO address spaces, of which z/OS admits few. Further calls wait as under [the session limit](#zos-session-cap).
  The first read after a pause may be slow: the address space starts.
- Messages and log lines say "z/OS" where those of the FTP connection say "FTP".
- A canceled job is listed as `CANCELED`. A job number that is not there gives "No matching jobs.".
- Lines end in one byte and not in two, so a cut read shows a few lines more and counts of bytes differ.
- [Jobs](#zos-jobs) go the way the reads go: [jobs over z/OSMF](#zosmf-jobs) (proposed 2026-12-25).

*When it does not work.* The log names an answer by numbers only:
- `mcp bridge: the z/OSMF logon got no token: status=401 returnCode=8 reasonCode=28`: the password was refused. Reason 12: it has expired; 28: the user is revoked; others: password or permission. Go on as
  under [the stop](#zos-logon-stop); do not try again first.
- `mcp bridge: no usable answer from z/OSMF: ...`: an answer did not prove itself, so the request failed; nothing of it was shown, and "not found" was not said. It had another status, `field=Content-Type` (not text or JSON as asked,
  such as a logon page of a proxy), another shape (`field=body`), or it was a part, or had rows that cannot be read, from which nothing can be concluded (`field=rows`, `moreRows` or the field of a row). Send the line to the maintainer: it holds no name.
- `mcp bridge: z/OSMF answer not understood: ...`: a part of an answer was not understood, or a text came without a proven end; what was left out is said in the result. Send this line too.
- `mcp bridge: z/OSMF did not confirm: ...`: a step of a [job](#zosmf-jobs) got another answer than its confirmation. A submit with `category=6 rc=8 reason=1`: the job is there. A new data set with
  `category=8 rc=900 reason=7`: not permitted, no space or a wrong volume. A deletion with `category=6 rc=12 reason=3` or `category=9`: no CIM server, or no permission for it.
- `tls_error` in the site check: the authority in `ca_file` did not sign the certificate, or the name in it is not `host`. No password was sent.

*The way back.* Write `connection: ftp`, or take the line out, and deploy.

<a id="zosmf-jobs"></a>
**Jobs over z/OSMF** (proposed 2026-12-25, [why so](adr/0027-jobs-on-a-test-system.md#amendment-proposed-2026-12-25-jobs-over-zosmf)). With `connection: zosmf` an enabled [`jobs` block](#zos-jobs) sends its jobs over z/OSMF too.
**It has never run against a real z/OSMF.** Set `results: spool`: z/OSMF then says how each step ended, so a JCL error is told at once. To delete output, the user also needs ALTER for `CANCEL.node.user.job` (class JESJOBS)
and the CIM server with its jobs provider; without them the output stays, and the person who asked is told.

*In the first hour at a real z/OSMF,* on a test system, after the site check. Where it goes otherwise, send the maintainer the log lines that begin with `mcp bridge:`; they hold no name.
1. `CHECK=jcl` and `CHECK=self-test` ([steps 6 and 7](#zos-jobs)) say `ok` at every stage, also when `MSGCLASS` is a held class.
2. Assemble a source with `[ ] ^ # @ $` in a comment. On z/OS the stored bytes must be those of `code_page`; a wrong page reads back the same, so only a look there shows it.
3. The return codes in a report are those of the job's log.
4. Cancel a job that waits and one that runs: neither is told as still running.
5. `delete` a job: "was deleted" comes only after it is gone. Note how long that takes, and which status it shows until then.
6. No log line has `field=Content-Length`. With one, z/OSMF does not say where a text ends, and an output counts as whole only by its number of lines.
7. After a day, compare the log lines with `a submit` with the jobs on z/OS: every job that is there was found (`submitted=yes`).

**Refused combinations.** Both layers refuse before any cluster change, with a
fixed message that names keys and never values (roles, dataset names,
addresses and paths are never shown):
- D3 guard (b): with Open WebUI on, no `ZOS_TOOL_GROUPS`, or a value of
  `OPENWEBUI_OIDC_ADMIN_ROLES` that is missing from it ([who may use a live tool](#tool-groups)).
  Matching is exact and case-sensitive.
- The word `security-product` beside a list of the same kind, or inside a list.
- Open WebUI off: `OPENWEBUI_ENABLED=false` with reads on is accepted only
  with `ZOS_READ_DRY_RUN=true`. Without the Pipe there is no sign-in role list
  and no audit tag, so live reads would have neither.
- D3 guard (c): `AGENT_NETWORK_POLICY=false` or any
  `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES`. No Route reaches the agent
  (ADR-0018): the retired-key refusal of `AGENT_ROUTE`, on or off, replaces
  the former Route condition.
- D3(c) amendment (ADR-0012), not a refusal:
  with `METRICS_ENABLED=true` and reads on, `rag-agent-ingress` admits no
  monitoring namespace to the agent port and the agent `ServiceMonitor` is not
  rendered (a leftover one is cleaned up like any disabled monitor), so no
  object points at a port it cannot reach. validate and deploy print the
  notice "the platform (UWM) scrape of the agent is disabled while z/OS reads
  are on". `/metrics` stays on for in-namespace scrapes: the bundled
  collector keeps working. With reads off, both renders are unchanged.
- D3(d): no `ZOS_READ_AUDIT_SECRET` while Open WebUI is on, because the Pipe
  would fail closed for every Docs answer. The chart (so `airgap:deploy` too)
  also refuses while its shipped Pipe lacks the audit-tag code (above). `ZOS_READ_AUDIT_SECRET` equal to
  `ZOS_READ_SECRET` is also refused: the Open WebUI pod never references the
  Secret that holds the z/OS ID. validate and deploy check that the key is
  present; the Pipe checks its length.
- D4: no `ZOS_READ_SECRET` or no `ZOS_BRIDGE_TOKEN_SECRET`, or a bearer
  Secret equal to `ZOS_READ_SECRET` or `ZOS_READ_AUDIT_SECRET` (the bearer
  has its own Secret, rotation and readers). The bridge's NetworkPolicy has no
  off switch. `validate.sh` and `deploy.sh` also check that
  `ZOS_READ_SECRET` has `ftp-user` and `ftp-password`, that
  `ZOS_BRIDGE_TOKEN_SECRET` has `bridge-token`, and that `bridge-token` is
  at least 32 characters of `A-Z a-z 0-9 _ -` (`E_ZOS_BRIDGE_TOKEN`).
- Pipe secret: no `ZOS_READ_PIPE_SECRET` whenever reads are on (Open WebUI off and
  dry runs included: a dry run without Open WebUI then needs a direct caller
  that holds the secret), or one equal to `ZOS_READ_SECRET`,
  `ZOS_BRIDGE_TOKEN_SECRET` or `ZOS_READ_AUDIT_SECRET` (each pod references
  only what it needs, and the secret has its own rotation and readers).
  `validate.sh` and `deploy.sh` check that it has `pipe-secret` and that
  the value is at least 32 characters of `A-Z a-z 0-9 _ -` with no newline
  (`E_ZOS_PIPE_SECRET`); the value is never shown.
- `ZOS_BRIDGE_NODES`: a name that is not a `kubernetes.io/hostname` label
  value (1 to 63 letters, digits, `-`, `_` or `.`, beginning and ending with
  a letter or digit); checked reads on or off, and the message never shows the
  name.
- A `ZOS_*` name in `airgap.env` or the environment that is not one of the
  keys in `airgap.env.example` (`E_ZOS_UNKNOWN_KEY`, validate and deploy; in the file a close name is refused as
  [any misspelt key](#unknown-keys) first):
  a misspelt `ZOS_READ_DRY_RUN` must not leave a planned dry run live.
- D5: `ZOS_FTP_TRANSPORT_MODE` unset or other than `ftps`/`plain`, so there is
  no default and no fallback. `plain` without `ZOS_FTP_PLAIN_ACCEPTED=true`
  (the site security owner's written acceptance) is refused, and so is `ftps`
  without a `ZOS_FTP_CA_FILE` that holds only loadable PEM certificates.
- D2 and D7: a dataset name that is not exact (wildcard, quote, relative
  generation), a library entry that names a member, `ZOS_READ_ENABLED_TOOLS`
  outside `dataset_read`, `job_status`, `jes_spool_read`, `member_list`, `dataset_list` and `dataset_lines`
  (`uss_read` stays unapproved), JES tools without a jobname or owner prefix,
  and `member_list` without `ZOS_READ_LIBRARY_ALLOWLIST`. The word [`security-product`](#zos-no-lists)
  satisfies the last two as well: in `ZOS_READ_JES_JOBNAME_PREFIXES` for the JES tools, in
  `ZOS_READ_DATASET_ALLOWLIST` for `member_list`. The name, prefix and tool rules are the bridge's
  own, pinned against `rosetta.mcp.bridge` in `tests/test_map_values.py`. With tool research
  on, `TOOL_RESEARCH_TOOLS` may name only z/OS tools this list holds (its default set when unset);
  any other is refused ([tool-directed research](#owui-tool-research)).
- Missing both `ZOS_READ_DATASET_ALLOWLIST` and `ZOS_READ_LIBRARY_ALLOWLIST`
  (the message names `ZOS_READ_DATASET_ALLOWLIST`, as it did before the library
  list), or missing `ZOS_FTP_HOST`, `ZOS_FTP_HOST_IP` (it defaults to an
  IPv4 `ZOS_FTP_HOST`) or `ZOS_FTP_PASSIVE_PORTS`. An IPv4 host
  that differs from `ZOS_FTP_HOST_IP` is refused: the bridge reaches one host.
- A `ZOS_READ_DATASET_ALLOWLIST`, `ZOS_READ_LIBRARY_ALLOWLIST`,
  `ZOS_READ_JES_JOBNAME_PREFIXES` or `ZOS_READ_JES_OWNER_PREFIXES` value that the
  env file sets twice or spreads over lines, reads on or off. The message names the
  key, the line and the file, and never shows the value.
- `FEEDBACK_ENABLED=true` is **not** refused (D6, Option 7A): the agent
  suppresses the answer record on observation-bearing turns instead, unless
  [live turns are kept](#feedback-live-and-failed).

Shapes are checked even while the switch is off, so a typo does not wait for
the day reads are enabled. The ingest and generations renders force
`ZOS_READ_ENABLED=false`, as they do for Open WebUI and the Splunk gateway,
and turn tool research off with its tool list cleared.

**Site procedure** (ADR-0012 D8). Steps 1 to 3 do not contact z/OS. Step 4's
probes do: `--probe` connects without a logon, `--site-probe` logs on once.
1. Get the written approvals from the source owner and the security owner,
   and record which transport is accepted. Record the premise review (D3(a)):
   every member of the groups in `ZOS_TOOL_GROUPS` may read, with their own ID, all that
   the z/OS user can through the bridge. Repeat it whenever the
   groups, the allowlists or the z/OS user's permissions change. JES tools stay out of
   `ZOS_READ_ENABLED_TOOLS` until the site has recorded D4's JES guardrails.
   Record the [source-address topology](#zos-source-address). A: cluster-admin
   creates the `EgressIP` scoped to `app: rag-mcp-ftp`, and the site binds
   the READ-only ID to that address in its security product (RACF example:
   registering a terminal alias and binding the ID to it). B (proposed, needs
   the maintainer's acceptance of the amendment first): the security owner's
   written acceptance names the permitted node addresses; set
   `ZOS_BRIDGE_NODES` to pin the bridge to those nodes, or permit every
   schedulable worker. Either way the site opens the firewall from the
   permitted addresses to the LPAR on TCP 21 and `PASSIVEDATAPORTS`.
2. Create the Secrets (never in `airgap.env` or git). The password is typed after `read`, so it is in no shell history:
   `read -rs PW; printf %s "$PW" | oc -n <ns> create secret generic zos-read --from-literal=ftp-user=... --from-file=ftp-password=/dev/stdin; unset PW`;
   the bridge bearer in its own Secret:
   `openssl rand -hex 32 | tr -d '\n' | oc -n <ns> create secret generic zos-bridge --from-file=bridge-token=/dev/stdin`;
   and, for the docs Pipe's audit tag, a key of printable ASCII only (hex or base64 of at least
   32 random bytes; raw random bytes make the Pipe fail closed for every Docs answer), created so
   the value never appears in git, argv or shell history:
   `openssl rand -hex 32 | oc -n <ns> create secret generic zos-audit --from-file=audit-key=/dev/stdin`;
   and the Pipe secret in a third Secret, without the trailing newline that the
   preflight refuses:
   `openssl rand -hex 32 | tr -d '\n' | oc -n <ns> create secret generic zos-pipe --from-file=pipe-secret=/dev/stdin`.
3. Set the `ZOS_*` keys (see `airgap.env.example`), with
   `ZOS_READ_DRY_RUN=true` first. Then run `airgap:validate` and `airgap:deploy`.
   `deploy.sh` waits up to 180 s for `deploy/rag-mcp-ftp`. The bridge connects
   to z/OS per call, never at start, so a bridge that is not Ready is a pod or
   setting fault, or its [logons are stopped](#zos-logon-stop); its `mcp bridge:` log line says which.
4. In the bridge pod, run the logon-free transport probe
   (`python -m rosetta.mcp --probe`), then the read-only site probe
   (`--site-probe --dataset <allowlisted member> --receipt /tmp/receipt.jsonl`; with `member_list` in `ZOS_READ_ENABLED_TOOLS` add `--library <allowlisted library>`, with a JES tool `--job-id <JOBnnnnn>` of a job the JES prefix allowlists admit).
   The site probe makes one logon per run. Record the receipt (ids, codes and
   counts only) and set `ZOS_FTP_ENCODING` from `zos.stat_sbdataconn`.
   When the data set check is refused (a 5xx reply) in the configured name form,
   the probe tries the other known forms once each on the same target (up to
   four `RETR`s for a member, two for a data set, the configured one included).
   This holds with the keys unset too: a member the server refuses in every form
   now costs the probe four `RETR`s where earlier releases sent three, since the
   known member forms gained `//'{dsn}'({member})`. When one form reads, the probe
   records `zos.dataset_name_form` and prints that form's
   `airgap.env` line to stderr ([name forms](#zos-name-forms)). The check's own
   verdict stays the configured form's. With the key set to `auto`, the check
   reads as the bridge would, each known form in order until one reads; its
   verdict is that read's, and `zos.dataset_name_form` (with `configured=auto`)
   names the form that read, whose `airgap.env` line is printed so the form can
   be pinned. The probe never prints the word `auto` as a name.
   Before it connects, each probe prints the pod's node address to stderr, for
   example `mcp bridge probe: node address 192.0.2.17: the source address the
   z/OS side normally sees when the bridge has no dedicated egress address`
   (nothing when `MCP_NODE_IP` is unset). Under topology B check it against
   the permitted set before the site probe's one logon; under A the z/OS side
   sees the `EgressIP` instead. Neither the `--probe` JSON line nor the
   receipt carries it.
   <a id="zos-name-forms"></a>**Name forms.** `ZOS_FTP_DATASET_FORM` and
   `ZOS_FTP_MEMBER_FORM` (`zosRead.ftp.datasetForm`, `zosRead.ftp.memberForm`)
   say how the bridge writes a name on the FTP wire, for every read and listing;
   the verbs stay in code. Unset, the forms are `'{dsn}'` and `'{dsn}({member})'`
   (the whole name in one pair of quotes), and every command is unchanged. A data
   set form is `'{dsn}'`, optionally after `//`; a member form puts `({member})`
   right after `{dsn}` inside the quotes or right after the closing quote,
   optionally after `//`; at most 32 characters. Any other form, `{dsn}` unquoted
   or after `/` included, is refused at validate and render and by the bridge at
   start-up, naming the key. The placeholders take only names the allowlists
   admit, so a form never reaches another data set. Write a value double-quoted,
   as the probe prints it, for example `ZOS_FTP_MEMBER_FORM="'{dsn}'({member})"`.
   Either key may instead be `auto`: the bridge then finds the form itself. For
   each kind on its own (data set, member), until a form has succeeded, a read,
   an entry `LIST` or a member `LIST` sends its name in each known form in a
   fixed order (the default first), once each, on the same session. It moves on
   only when the server permanently refused the `RETR` or `LIST` that carries
   the name, before any data of that transfer arrived, with a reply outside the
   53x family (logon, account and security states). Anything else ends the call
   as with a fixed form and today's answer: a refused `TYPE`, `PASV`, `EPSV`
   or `SITE`, a final reply after the data, a 53x reply, a timeout, a transient
   reply, a socket or TLS failure. The first success that names the target fixes the form, and
   from then on every command is one command and a refusal is final. For a read
   that success is the server's accept of its `RETR` (the transfer opened): the
   form is fixed then, whatever the transfer does next (cut by the
   [call deadline](#zos-call-deadline), failed, or stopped at the byte ceiling, as
   a read stopped at its ceiling always learned without the server's final
   reply). An entry or member `LIST` fixes it only from a listing it has read
   that names the target, so a listing slower than the agent's wait ends in
   `timeout` under either form and, under `auto`, sends its name in each known
   form on every try until one listing has been read; pinning the form removes
   that. When every
   known form is refused, the answer is `not_found` if any form was refused as
   not found (550), else the default form's answer, and nothing is learned. What it
   costs: until a form has succeeded, each read of a missing or refused name
   sends one command per known form (two for a data set, four for a member), and
   z/OS may log each refused request for the service user. Per operation, at
   most (named `RETR` and `LIST` commands, counted from transcripts, before a
   form is learned / after): a data set read 2 / 1, or 3 / 2 with
   `ZOS_READ_DATASET_ATTRIBUTES` on; a member read 4 / 1, or 6 / 2 with it on;
   `member_list` 6 / 2; `dataset_list` 2 / 1; `dataset_lines` as a read; one site probe run under `auto` (entry, read and
   member-list checks) 11. The learned form is
   held by the bridge process and is learned again after a restart. Under
   `auto` the bridge log adds one line per call, `mcp bridge: name forms
   member=<form name> commands=<n>`, with the closed name of the form each kind
   last sent (the one used when the command succeeded; the last refused when all
   were refused) and the number of name-bearing commands, never a data set name. The site probe stays the way to see which
   form the server takes; pin that form to return to one command per read.
5. With the dry run still on, ask one Docs question that names the member in
   Open WebUI (through the docs Pipe), and check that the agent logs a planned
   read (a `live_fetch` line with `degraded: dry_run` and an `audit_tag`). A
   question sent to the agent directly, without the Pipe secret and an audit
   tag, plans nothing and logs no `live_fetch` line: use that as the
   check that the gate is on. Without Open WebUI (a dry run only), the caller
   sends both `X-Zos-Pipe-Secret` (read from the Secret inside the
   namespace, never typed or put in argv) and a 64-hex `X-Zos-Audit-Tag`. Then set `ZOS_READ_DRY_RUN=false`,
   redeploy, and make the first live read of an allowlisted member **on a test
   LPAR** (D8(c)). Record ids, the outcome and bytes only.
6. Runbook rule (D3(c)): Open WebUI admins do not share chats that carry z/OS
   observations. Reads stay with signed-in team members.

**Rotating the Pipe secret**. Both pods read it from their
environment at start, so a new value takes effect only after a restart:
1. Replace the value (same shape, no newline), for example
   `openssl rand -hex 32 | tr -d '\n' | oc -n <ns> create secret generic zos-pipe --from-file=pipe-secret=/dev/stdin --dry-run=client -o yaml | oc -n <ns> apply -f -`.
2. `oc -n <ns> rollout restart deploy/rag-agent deploy/rag-openwebui`, then wait
   for both (`oc -n <ns> rollout status deploy/rag-agent` and
   `oc -n <ns> rollout status deploy/rag-openwebui`).

Run `airgap:validate` after replacing the value: with tool research on it refuses
the [tool-research secret](#owui-tool-research)'s value here
(`E_TOOL_RESEARCH_PIPE_SECRET_REUSED`); the pods themselves start with one value
in both.

Between the two restarts the values differ, so no ordinary read is planned: Docs
answers continue as with reads off, and nothing is refused or logged. With [tool research](#owui-tool-research) on
the docs Pipe does not use this secret, and users read through the window. In that
window a follow-up in a chat that already carries a z/OS observation also
gets the reads-off answer, without the observation marker line; such a turn
is still kept out of the feedback store while its history holds the marker,
but if later trimming drops the marked turns, a following turn can be
recorded, as with reads off. The order does not matter; keep the gap short.

**Upgrade.** With reads on, the bridge pod rolls once on the upgrade that
adds its `MCP_NODE_IP` variable (the node address the probes print), whether
`ZOS_BRIDGE_NODES` is set or not; with reads off nothing about the bridge renders.

**Rollback.** With tool research on, first remove the z/OS tools (`dataset_read`, `member_list`, `dataset_list`, `dataset_lines`, `job_status`, `jes_spool_read`) from
`TOOL_RESEARCH_TOOLS`, or validate refuses; a tool left on the list then needs
`TOOL_RESEARCH_AUDIT_SECRET` while Open WebUI is on ([tool-directed research](#owui-tool-research)). Then
`ZOS_READ_ENABLED=false` and `airgap:deploy`: the release
prunes the bridge objects (four with ftps, three with plain; none holds data), the agent's `ZOWE_MCP_*`
settings and Open WebUI's `RAG_ZOS_AUDIT_*` and `RAG_ZOS_PIPE_SECRET` settings. `ZOS_READ_DRY_RUN=true` stops live calls but keeps the bridge running
for the probes.

**Evidence.** Render and refusal tests are in
`tests/test_helm_chart_contracts.py` (`test_zos_*`) and
`tests/test_map_values.py` (`test_zos_*`, including the mapper-to-helm-to-bridge
round trip). Stage-script tests are in `tests/test_airgap_deploy_sh.py` and
`tests/test_airgap_validate_sh.py`. The Kind lane runs the bridge in `--mock`
mode, injected lane-side and never by the chart.

## Operator configuration propagation contract

**Status:** implemented paths with shell/runtime test evidence; live deployment
acceptance remains separately required. **Authority:** the current model-ownership agreement. **Decision owners:** `common.sh`
override/require/normalization helpers, `validate.sh`, deploy/ingest renderers and
`config.Settings` / `representation.require_attested_revision`.

**Producer → state → consumers:** operator setting → `scripts/airgap/operator_keys.py`
registry → `airgap.env.example` and explicit environment → `OPERATOR_ENV_KEYS`
snapshot/restore and `export_operator_env` around file loading → `require_env`
plus blank/preflight validation → generated Helm values → schema validation and
chart rendering → both agent and ingest environments → Settings and
operation-specific interpretation. Trace every step for a newly required input;
an example alone or agent-only render is insufficient.

**Adding an operator key:**
1. Add one `OperatorKey` entry in `scripts/airgap/operator_keys.py` with its
   section, type (`bool`/`int`/`float`/`enum`/`str`/`path`/`secret-ref`),
   default, bounds or allowed values, one-line description, and
   surfaces (`shell_snapshot`, `task_bridge`, `example`, `preflight`, `mapper`
   + `helm_path`, `chart_env`, `qdrant_helm`), and its birth fields (below).
2. Add the runtime `Settings` field (when applicable), mapper/validation logic
   (`scripts/airgap/model_config.py` / `scripts/airgap/map_values.py`), and
   chart values/schema/template wiring.
3. Sync the derived surfaces:
   - Replace `OPERATOR_ENV_KEYS` in `scripts/airgap/common.sh` with the output
     of `python3 -I scripts/airgap/operator_keys.py --operator-env-keys` (no
     manual `export` list edits are needed; `export_operator_env` loops over
     `OPERATOR_ENV_KEYS`).
   - Add the commented or active example line under the matching `# --- ... ---`
     section in `airgap.env.example` (preserving hand-written prose).
   - Refresh `tests/fixtures/extension-surface.json` via
     `.venv/bin/python scripts/extension_surface.py --write`.
   - For the Verifier-owned `taskfiles/airgap.yml`, apply the exact output of
     `python3 -I scripts/airgap/operator_keys.py --taskfile-bridge` and include
     that diff in the PR body for the maintainer's Verifier decision.
4. Run `python3 -I scripts/airgap/operator_keys.py --check` and
   `tests/test_airgap_operator_config.py` — any missing or unregistered surface
   fails closed.

<a id="key-birth-rule"></a>
**The birth rule.** Every registry entry, an `OperatorKey` or a `Tunable`, says why it
exists in `lifecycle`: `site-fact` (only the site knows it), `interlock` (a guard the site
sets on purpose), `switch` (a whole subsystem on or off), `capacity` (sizing, timing,
ceilings), `rollout` (a behaviour shipped off or on until evidence settles it), `compat`
(keeps an older behaviour alive) or `derived` (follows another key when unset). A
`rollout` or `compat` key is temporary, so it also names `exit_evidence` (the evidence
that ends it) and `review_by` (a date, `YYYY-MM-DD`: the first release cut from that date
reviews it). `--check` refuses an entry without them and names the entry, its file and each
missing field. No key is born `derived` (the existing ones are listed in `DERIVED_KEYS`):
derive the value from its source key instead. A key that has ended leaves through `RETIRED_KEYS` and a
[release note](release-notes.md). Before adding a key, say why an existing key, a derived
value or a fixed rule cannot do the job.

<a id="keys-every-site-sets"></a>
**Keys every site sets.** An entry with `site_sets=True` is one of the short list printed at
the top of `airgap.env.example` (generated by `--write`, names only) and first in
`airgap:config show`. A live (uncommented) example line must belong to such a key, so the list
and the example's filled lines cannot drift apart; every other key may stay unset.

<a id="settings-preset"></a>
**Settings preset: five measured settings in one line.** Off by default. `SETTINGS_PRESET` in `airgap.env` names a
list of search and reading settings that were measured together. Unset, the release runs as shipped.

| Key | What it decides | as shipped | `recommended` | `deep-reading` |
|---|---|---|---|---|
| `RETRIEVE_IDENTIFIER_FILL_ENABLED` | for a question that names an identifier: whether places that its exact hits leave free are filled | `false` | `true` | `true` |
| `RETRIEVE_MAX_CHUNKS_PER_DOC` | how many hits one manual may hold | `5` | `10` | `10` |
| `RETRIEVE_SPLIT_MERGE` | how the two sides of a comparison become one list | `by_document` | `by_evidence` | `by_evidence` |
| `ANSWER_SELECT_CANDIDATES` | how many passages the model chooses from | `40` | `80` | `80` |
| `ANSWER_NEAR_TOKENS` | how much further text around the hits an answer reads, in tokens | `0` | `6000` | `12000` |

- **What it brings.** On our test questions more of the facts that an answer needs reach the model. The answers
  themselves were not measured, and more text is not always a better answer. To compare them at your site, let one
  [evaluation arm](#scheduled-site-evaluation) go back:
  `SITE_EVAL_ARMS=ANSWER_NEAR_TOKENS:0+ANSWER_SELECT_CANDIDATES:40+RETRIEVE_IDENTIFIER_FILL_ENABLED:false+RETRIEVE_MAX_CHUNKS_PER_DOC:5`.
  An arm cannot hold `RETRIEVE_SPLIT_MERGE`, and one that repeats a value of the preset is refused.
- **What it costs.** The prompt gets longer: the answer call reads up to the last row's tokens of further text, the selection
  call 40 more passages. So the first word can come later.
- **Use it.** Set `SETTINGS_PRESET=recommended` and run `airgap:validate` and `airgap:deploy`. Both print one line,
  `Preset recommended: 5 keys, none overridden`, and `airgap:config -- show` marks each value `[set (preset recommended)]`.
- **Override one key.** Write the key as usual, in `airgap.env` or in `models.yaml` for that model alone. Your value wins, and the
  line says so: `1 overridden (ANSWER_NEAR_TOKENS)`. To have the shipped value of one key, write it
  (`ANSWER_NEAR_TOKENS=0`); an empty `KEY=` counts as not set.
- **Go back.** Remove the line and run `airgap:deploy`. No index is built and nothing stored changes.
- **Where it is resolved.** The scripts turn the name into ordinary keys before anything reads one: the shell wins, then `airgap.env` or
  `models.yaml`, then the preset, then the shipped value. Pods, chart, drift check and answers never see the name.
- **What it needs.** Near reading needs a generation that stores the [reading position](ingest.md#reading-position); on an older one it adds
  nothing, and the other four keys work. Beside `ANSWER_WINDOW_ENABLED=true` a preset is refused until you write `ANSWER_NEAR_TOKENS=0`.
- **After an upgrade.** A later release changes what a preset sets only with a line in the [release notes](release-notes.md).

<a id="evidence-supply"></a>
**Sending the answer model more of what retrieval found.** Every key here is off or at its
release default when unset. [`SETTINGS_PRESET`](#settings-preset) sets steps 2, 4 and 7 together. Otherwise change one
step at a time and compare it on the site's own model,
for example as a [`SITE_EVAL_ARMS`](#scheduled-site-evaluation) arm (the document front takes
none); more text is not always a better answer. A token is about four characters of English prose, and tables, dumps and
Hebrew take more; a chunk is at most about 3,500 characters, so count about 1,000 tokens each.

| Order | Key | What it does | Prompt cost |
|---|---|---|---|
| 1 | `ANSWER_HIT_LIMIT` (to 100) | more retrieved excerpts in the answer prompt | about 1,000 tokens per extra hit in the answer call |
| 2 | `RETRIEVE_MAX_CHUNKS_PER_DOC` (to 100) | more of one manual among the same number of hits | none: it changes which hits hold the places |
| 3 | `RETRIEVE_PREFETCH_LIMIT`, or `RERANK_CANDIDATES` while the reranker runs | a deeper pool to fill those places from | none in a model prompt; the reranker scores more texts |
| 4 | `ANSWER_SELECT_CANDIDATES` (to 100) | more candidates the selection call chooses from | about 250 tokens per extra candidate in the selection call, at 600 characters each |
| 5 | `ANSWER_SELECT_EXCERPT_CHARS` (to 8192) | how much of each candidate that call reads | candidates x extra characters / 4 tokens in the selection call; the check that decides whether the prompt fits counts more, about half a token per character of prose and up to one for dumps |
| 6 | `ANSWER_DOCUMENT_FRONT_CHUNKS` (to 128) | the first chunks of a manual, for a question that names that manual and nothing inside it ([document front](#document-front)) | about 1,000 tokens per chunk, on those questions only |
| 7 | `ANSWER_NEAR_TOKENS` (to 32000) | of the text around the hits, the passages closest to the question ([near passages](#near-passages)); instead of step 8 | at most that many tokens in the answer call |
| 8 | `ANSWER_WINDOW_ENABLED` and its sizes | the text around the best hits ([reading window](#reading-window)) | at most `ANSWER_WINDOW_HITS` x 2 x `ANSWER_WINDOW_PER_SIDE` chunks, and at most `ANSWER_WINDOW_BUDGET`, about 1,000 tokens each |

- **Selection turns itself off** when `ANSWER_HIT_LIMIT` reaches `ANSWER_SELECT_CANDIDATES` (40
  unset): nothing is left to choose. To keep it at 60 hits, set the candidates above 60 as well.
  `airgap:validate` prints a notice; `ANSWER_SELECT_ENABLED=false` says that it is meant.
- **Depth alone spreads out.** A deeper pool or a higher hit limit under the same per-manual cap gives
  the new places to further manuals. Raise `RETRIEVE_MAX_CHUNKS_PER_DOC` with it when the answers lie in
  one manual. `RETRIEVE_MAX_CHUNKS_PER_PAGE` still holds each page to its own cap.
- **The pool bounds the list.** Without the reranker one retrieval returns at most twice
  `RETRIEVE_PREFETCH_LIMIT` hits, fewer where the two legs agree, so 100 hits need it above its default
  40. While the reranker runs, `RERANK_CANDIDATES` is the pool: keep it at or above the larger of the
  hit limit and the candidate count, or the rest of the list is unscored.
- **Research mode** needs [`RESEARCH_MAX_PACKED_EXCERPTS`](#research-packed-cap) above
  `ANSWER_HIT_LIMIT`, or the agent does not start; raise both together.
- **The window is the last bound.** What does not fit `LLM_MAX_MODEL_LEN` is dropped from the tail
  (`evidence_omitted` in the response), window chunks first. A selection prompt that does not fit makes no
  call: the response says `select_fallback: prompt_budget` and the turn packs the retrieval order. For
  example, 100 candidates at 3,500 characters do not fit a 131,072-token window by that check, so every
  such turn runs without selection; look for the label before judging a longer excerpt.
- **`DENSE_QUERY_INSTRUCTION`** changes what is found, not how much of it is sent, and costs the
  answer model nothing ([tuning keys](retrieval.md#tuning-keys)). Measure it apart from the steps above.

<a id="site-tunables"></a>
**Site tunables.** `scripts/airgap/operator_keys.py` stays the one registry of operator keys; `scripts/airgap/tunables.py` is where a new tunable is declared, and each declaration becomes an entry of that one registry.
A tunable is a bounded application Setting that a site may change without a new release. Its
key is the Setting's environment name. Its entry holds the type, the operator range or
choices, the default, the pods that read it, its class and one line of description. Two
things are written by hand beside the entry, both named under "Adding one" below: the
Setting's row in the Settings catalogue of [agent.md](agent.md), and the Setting's name in
the not-yet-keyed list of `tests/test_tunables_registry.py`, which it leaves. Everything
else follows from the entry.
- **What one entry gives.** `airgap:validate`, `airgap:config -- check` and the values mapper
  refuse a value outside the entry, before any change, with one fixed message that shows no
  value: `KEY must be an integer from A to B`, `KEY must be a number from A to B`,
  `KEY must be true/false`, `KEY must be one of a, b` or, for a text key, `KEY must be`
  followed by the shape it takes (`QUERY_HEBREW_PREFIXES must be one to 40 prefixes of one
  or two Hebrew letters, separated by commas`). The mapper writes
  `tunables.<pod>.<KEY>` only for a key that is set, and one block shared by the pod templates
  (`rosetta.tunablesEnv`) renders the variable into each pod the entry lists: the agent
  Deployment, the ingest Job, or both. A generations Job gets none. With no tunable set, no
  values file, no manifest and no output of validate, deploy, ingest or the dry run differs;
  `airgap:config -- show` gains one row per key with its default, and prints a set value as
  typed.
- **One spelling.** An integer is plain decimal digits with an optional leading minus, a
  number is a plain decimal with an optional fraction, a boolean is exactly `true` or
  `false`, a text key's value matches its entry's pattern whole (the chart schema holds the
  same pattern), and `KEY=` is unset. Digits are the ASCII ones; leading zeros are taken and
  rendered plainly (`0024` renders 24). `+24`, `24.0` for an integer, `1_0`, an exponent
  and a value with a blank or a line end are refused. The scripts are stricter than the
  application's own parser and never looser: every value they accept is the value the pod
  starts with, and every value the application would refuse for that key alone they refuse
  first. Three start-up rules of the application compare a tunable with other keys: research
  mode's stage budget and rerank timeout against the request deadline ([research mode](#owui-research-mode)),
  its packed cap against `ANSWER_HIT_LIMIT` ([packed cap](#research-packed-cap)),
  and tool research's stage budget and answer reserve against its deadline
  ([tool research](#owui-tool-research)). Validate and the mapper refuse those combinations
  too, before any change. One switch needs another (`needs` in its entry):
  `TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED=true` without `ANSWER_OBSERVATION_EVIDENCE_ENABLED=true`
  is refused by validate, the mapper and the agent's start-up with
  `TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED=true needs ANSWER_OBSERVATION_EVIDENCE_ENABLED=true`
  ([without excerpts](#tool-research-without-excerpts)). `FEEDBACK_LIVE_AND_FAILED_ENABLED` needs
  `FEEDBACK_ENABLED` in the same way ([live and failed turns](#feedback-live-and-failed)).
- **A direct Helm caller.** Validate and the mapper refuse the text form; the chart sees a
  YAML value and refuses one of the wrong type or outside the range, a key the registry does
  not declare and a pod the entry does not list, and its refusal shows the number. So a
  values file may spell an integer `24.0`, `1e1`, `0x18` or `+24`, and `0024` there is
  octal 20; `--set` takes `24` and `+24` and refuses the other forms as text. Whatever the
  chart accepts is in range and is rendered as a plain number, which the pod starts with.
- **Where to set one.** In the operator file (`airgap.env`) or the caller's environment, like
  any operator key. The task command line does not carry a tunable: Task bridges only the
  keys declared by hand in `operator_keys.py`. Given there
  (`sh scripts/tools/run-task.sh airgap:deploy KEY=value`), a tunable is refused, never
  dropped: pack, load, validate, deploy, ingest, generations, pipeline, smoke and the legacy
  retirement refuse it in the check that refuses retired keys, before any change, and
  `airgap:config` before it prints anything, each once, with
  `KEY is a site tunable, which the task command line does not carry: set it in the operator file (airgap.env) or the environment`.
- **Operator range.** It lies inside the Setting's own range and is listed beside the key in
  the generated block of `airgap.env.example`. No value in it switches a guard off or means
  "no limit" (one exception, by the maintainer's decision of 2026-12-10:
  `STATE_OF_PLAY_ZOS_STRIP_ENABLED`, under its premise, [state of play](#state-of-play)); where the Setting's default does (`TOOL_RESEARCH_DEADLINE_S`, whose 0 keeps the
  request deadline), the key has no spelling for it and unset keeps it.
- **What validate and deploy print.** With any tunable set, one line
  `Site tunables set: KEY=value, ...`. An entry's class is `operational` (a timeout, retry
  count or switch a site sets for its own infrastructure) or `measured` (a limit or planning
  size whose default was chosen by measurement). With a measured key away from its default a
  second line follows:
  `Measured site tunables away from their default: KEY, ... (not the configuration the release was evaluated with)`.
  With none set, nothing is printed. A set key is listed whether or not the current
  configuration reads it (a research-mode key while the mode is off, for one); a line of its own then says that it
  [has no effect](#no-effect), and why.
- **Adding one.** Add one `Tunable` entry in `scripts/airgap/tunables.py`, with its
  [birth fields](#key-birth-rule) and, when it waits for another key, `acts_with`, read from the code that uses it. Then run
  `python3 -I scripts/airgap/operator_keys.py --write`, which regenerates the
  `OPERATOR_ENV_KEYS` list, the example block and the chart schema's `tunables` subtree
  (`--check` fails when any of them drifts; the generated regions are never edited by hand),
  and `.venv/bin/python scripts/extension_surface.py --write` (a `--check` drift line names
  the generator to run). `tests/test_tunables_registry.py` proves every entry from the
  registry, so a tunable adds no test, template line or shell function of its own. The two
  hand edits: delete the Setting's name from that file's `UNKEYED` list when it is listed
  there as not yet keyed (the completeness test fails with the name until then), and name
  the key in the Setting's row of the Settings catalogue in [agent.md](agent.md).

<a id="search-fixes-rollout"></a>
**Hebrew prefix variants and dotted-name phrases (default off).** Two query-side search
fixes, each a measured agent key with no model call ([retrieval](retrieval.md#hebrew-prefix-variants)
§§7b, 7c, with the numbers measured on generated documents on a dev host).
`QUERY_HEBREW_PREFIX_VARIANTS_ENABLED=true` needs nothing else; `QUERY_HEBREW_PREFIXES`
tunes it. The phrase match needs the index first: set
`INGEST_TEXT_PHRASE_INDEX_ENABLED=true`, deploy, run an ordinary ingest (a live generation
without the index gets a carried generation: no re-embed, no model calls when carry
applies, a second generation's storage until the superseded one is disposed of, and again
after each hand re-point to a generation without the index), and confirm that a later
ingest run logged `action: text_phrase_index` with `index: present`. Then set
`RETRIEVE_NAME_PHRASE_ENABLED=true` and deploy. If the generation being served has no index
(the order skipped, or a hand re-point), a phrase request the server refuses makes the
search the ordinary one and each such search logs a `name_phrase_fallback` warning (error
type only); a server that scans instead answers more slowly, and past
`RETRIEVE_NAME_PHRASE_TIMEOUT_MS` (2000 by default) the search is again the ordinary one with
that warning (expected from the client, proved by the sim lane, not observed on the dev
host). A crash while a carried generation
is being copied is finished by the next ordinary run, which then carries; run it again
([interrupted copy](#interrupted-copy)). Turning a key off is
the rollback; the index stays and search does not read it while the agent key is off (its
memory and build time on a production-size collection are not measured).

<a id="name-sweep-rollout"></a>
**Where-used by exact name (default off).** `POST /v1/where-used` reads the same index
([retrieval](retrieval.md#name-sweep) §7d): publish an ingest run with
`INGEST_TEXT_PHRASE_INDEX_ENABLED=true` as above; without the index the route refuses with
`name_sweep_index_missing` and scans nothing. Before turning the route on, compare counts in
the agent pod with `python -m rosetta.tools.name_sweep_count NAME --doc-id <the
converted library>` against the operator's own ISPF search of that library (counts and states
only; it needs no route key; exit codes in retrieval §7d). The sweep also finds each
`QUERY_HEBREW_PREFIXES` prefix written straight onto the name. Then set `NAME_SWEEP_ENABLED=true` and deploy;
`NAME_SWEEP_MAX_CHUNKS` and `NAME_SWEEP_TIMEOUT_S` bound one sweep.
Unsetting the key removes the route.

Maintenance modes follow the same path:
`INGEST_REINGEST`, `INGEST_RETIRE_DOCS` and `INGEST_AUTHORIZE_FROM_CATALOG` are `OPERATOR_ENV_KEYS` validated by
`scripts/airgap/ingest.sh` and rendered into the ingest Job args (`INGEST_RETIRE_DOCS` accepts comma- or newline-separated
`DOCID[@SOURCEREV]` entries and preserves interior whitespace in product/version labels;
`INGEST_AUTHORIZE_FROM_CATALOG=true` maps to `ingest.authorizeFromCatalog` and renders
`--authorize-from-catalog`, which lets a retirement name a revision the live build published and
committed after the local inventory was lost. It is valid only with `INGEST_RETIRE_DOCS`: the values
mapper refuses it alone with `INGEST_AUTHORIZE_FROM_CATALOG requires INGEST_RETIRE_DOCS`, and the
chart schema and template refuse it too. See
[ingest refresh lineage](ingest.md#9-orchestration-run_ingestpy-inventorypy));
alias publication is the only ingest mode (the Job carries no mode switch, the
chart schema refuses `ingest.aliasPublish`, and the values mapper refuses any
non-empty `INGEST_ALIAS_PUBLISH`, a retired key), and the shared ingest-work progress path is fixed so one authorized
publisher at a time is enforceable (host-local target lock, no distributed
lock claim). Replacing the immutable Job waits (up to 300 s) for foreground deletion of its
prior pods before applying the replacement; a deletion failure aborts the
launcher, and a Job that has not finished is never replaced without its uid
([replacement](#ingest-job-replacement)). The scratch PVC and its durable progress remain intact. The log
overlay follows successive retry pods and stops its owned stream when the Job
wait returns; Job completion, not log activity, determines success. SIGTERM or
SIGINT to the launcher terminates and reaps its local wait, poll and log children
and exits with status 143 or 130. Cancellation does not delete the cluster Job:
`job/ingest` in the selected namespace may still be running, and the next launch is
refused until it has ended. CI uses
explicit synthetic values, never an attestation bypass. No
real registry, URL, token or private environment file enters git or the transfer
artifact.

**Collection distribution policy:** `QDRANT_SHARD_NUMBER`,
`QDRANT_REPLICATION_FACTOR` and `QDRANT_WRITE_CONSISTENCY_FACTOR` follow the
same operator path — concrete example values, `OPERATOR_ENV_KEYS`
snapshot/restore, Task `TASK_*` bridges (pinned equal by
`test_bridge_set_matches_operator_keys`), effective-tuple validation in
`validate.sh`/`ingest.sh`, rendered only into the ingest Job (the agent
never creates collections, so the agent render deliberately excludes them).
Precedence is explicit caller > operator file > checked-in production default
(`scripts/airgap/collection-policy.env`, 6/3/2); partial overrides
inherit the remaining preset values (explicit 1/1/1 is the supported
one-node profile, never inferred). Values reach
`Settings` and both collection constructors verbatim; shard defaults are not
reconstructed from pod count or an assumed server default. Live placement
verification exists (`scripts/verify_placement.py`,
[collection policy](#collection-policy)) and the cutover gate enforces
ACTIVE copies in process (`publish.verify_staging_placement`, fed by the
`QDRANT_PEER_URLS` operator setting);
snapshot-gated migration of existing collections and the recorded
node-loss/site qualification remain later slices.

Set `QDRANT_PEER_URLS` to a comma-separated list of non-secret direct REST
endpoints reachable from the ingest Job. The shell and Task launchers preserve
caller-over-file precedence and the exact string through mapper
`ingest.peerUrls` to the Job environment. The runtime parser trims each entry;
the existing placement gate requires distinct, reachable peers with the
required ACTIVE copies on both collections. No peer endpoints are inferred
from the Service or replica count. An unset list remains unconfigured and
cannot certify RF>1 placement, so validation and the ingest refuse it up
front (above). Peer clients use the existing ingest credential;
the serving Deployment does not receive this writer-side setting.

**Agent and Qdrant ingress policies:** `AGENT_NETWORK_POLICY` (default true) and
`AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES` (default empty) follow the same path:
`airgap.env.example`, `OPERATOR_ENV_KEYS` snapshot/restore and the Task
`TASK_*` bridge, validation by the one owner (`model_config.network_policy`,
used by `validate.sh` and `map_values.py`), generated `networkPolicy.enabled` /
`networkPolicy.allowedNamespaces`, schema validation, and the chart template.
It renders only into the application release (the ingest Job render does not
depend on it). The compatibility decisions above own the rules of both policies.

**Feedback service:** `FEEDBACK_ENABLED` (default false),
`FEEDBACK_SECRET`, `FEEDBACK_STORAGE_SIZE` (default 10Gi) and
`FEEDBACK_RETENTION_DAYS` (default 180) follow the same path:
`airgap.env.example`, `OPERATOR_ENV_KEYS` and the Task `TASK_*` bridge (pinned
equal by `test_bridge_set_matches_operator_keys`), the one validation owner
(`model_config.feedback_config`, used by `validate.sh` and `map_values.py`),
generated `feedback.*` values (emitted only when enabled, with the protected
`resources.feedback`), schema validation and the chart templates. Storage class
reuses `STORAGE_CLASS`; the purge cadence and retry ladder are protected defaults
in the service, not keys. Rules and lifecycle:
[feedback service](#feedback-service).

**Absent/blank semantics:** `common.sh` currently gives non-empty explicit env
precedence and otherwise permits file/default resolution; required attestation
rejects whitespace. Runtime bearer auth intentionally omits a header for an
absent/empty/whitespace key. These are different owners/meanings: do not globally
normalize blanks without tracing both consumers. `map_values.py observability()`
is the one owner of the observability decisions across stages: the
unset=bundled-OpenObserve, http(s)=external collector and off/none/false/0=disabled tracing policy,
whether the bundled OpenObserve and otelcol deploy (`OTEL_BUNDLED`: tracing on and an empty endpoint)
and whether the ServiceMonitor deploys (explicit flag, else the parent leg;
a backend for a disabled leg fails closed). The shell stages `eval` its
`--bundle-decisions` (`common.sh resolve_observability`) and the release renders
the same booleans, so deploy/smoke/validate gates and the chart cannot disagree.
Any explicit `http(s)` URL is an intentional platform-owned collector: the chart renders
neither OpenObserve nor otelcol then, and deploy skips their Secret, identity, render and
rollout steps.

**Preconditions/failures/lifetime:** platform-supplied model/dimension/revision and
per-leg credentials must match the deployment. Gateway aliases are mutable and
cannot attest weights. Secrets reach pods via Secret refs; rotations require the
runbook's restart/verification. Local `GATEWAY_ENV_FILE` is launcher-owned and
provides gateway URLs/model IDs/keys plus `EMBED_MODEL_REVISION`. The local gateway
accepts `GATEWAY_EMBED_MODEL_REVISION` as an opaque, caller-attested immutable
weight identity and shell-quotes it in that private handoff. The local stack
sources the exported value unchanged for both ingest and serving. Unset or empty
input retains the existing `local:<model-id>` simulation label; that label does
not attest immutable weights. Set the matching `DENSE_DIM` explicitly for another
embedding model; the gateway does not infer dimensions or alter collections.
Explicit CLI/Task/env model or endpoint overrides must apply or fail; ambiguous
model discovery fails closed. No new production value is invented here.

**Evidence:** `tests/test_airgap_validate_sh.py`, `test_airgap_deploy_sh.py`,
`test_airgap_ingest_sh.py`, `test_airgap_pipeline_sh.py`, `test_config.py` and
`test_representation_gate.py`. `test_local_gateway_sh.py` also exercises the real
gateway handoff through local-stack ingest and serving process launches, including
exact opaque revision round-trips across shell-significant text and whitespace.
Render tests prove wiring under their fixtures;
real trust/identity/model readiness still needs the application-pod gateway probe
and release acceptance. `/healthz` plus search does not prove reasoning readiness.
Known metadata/publication gaps and broader CI enforcement remain open.

<a id="limits-file"></a>
### Limits file

Some limits are constants of the release and have no key in `airgap.env`. When one of them stops your
users, change it in one YAML file:

1. Copy `limits.yaml.example` to `limits.yaml` beside `airgap.env`. The copy is all comments and changes nothing.
2. Take the comment sign away from the group and from the limit you change, for example:

   ```yaml
   splunk:
     max_templates: 40
   ```
3. Set `LIMITS_FILE=limits.yaml` in `airgap.env`, then run `airgap:validate` and `airgap:deploy`. Both print
   the file's name, its SHA-256 and every changed limit with its default and what reads it.

To go back, remove the limit from the file, or remove `LIMITS_FILE` and move the file away, and deploy again.
Keep `openobserve.storage_size` once the volume has grown: a volume never shrinks, so without the line the deploy
asks for the release's 10Gi again and fails.

- **Only what you change.** A limit left out keeps its default. A line that writes the default is the same as
  no line. Without the key nothing here applies and the rendered objects are the ones of the release.
- **Restarts.** A changed limit goes to the pods that read it, and to no other pod. The next deploy restarts
  those only (last column of the table). Each of them logs one line at start with the names of its changed
  limits, `{"action": "limits_changed", "limits": [...]}`.
- **One place.** A setting that has a key in `airgap.env` stays there: written in this file it is refused, with
  the key's name. A limit of this file is refused in `airgap.env` and in the environment.
- **Refused before a deploy.** An unknown name, a value of the wrong type or outside its range, a limit written
  twice, and a value that breaks a rule with another setting are refused with the file's name, the line and the
  limit, never with the value. The pods judge their own rules once more at start. What only makes a limit
  useless, or could stop an ingest or an answer in the middle, is printed by `airgap:validate` as a notice.
- **Not measured.** The table says so where the highest value was reasoned and never run. Go there in steps.
- **By its name only.** The key names a `limits*.yaml` file beside the operator file, not a path. A `limits.yaml`
  that lies there while the key is unset is refused, because somebody expects it to count.
- **PyYAML.** With the key set, the host's Python needs PyYAML, as for the [models file](#models-file), and the
  YAML is taken as strictly.

What protects the z/OS account, a security boundary or stored content is either not in this file or can only
be lowered there. `src/rosetta/limits.py` is the one table; `scripts/airgap/operator_keys.py --write` generates
the example, `scripts/airgap/limits.schema.json` for an editor, the chart's schema and this reference from it:

<!-- limits.yaml: generated by operator_keys.py --write, do not edit -->

| Limit | Default | Range | What it limits | When it is reached | Why not more | Moves with | Restarts |
|---|---|---|---|---|---|---|---|
| `chat.kept_citations` | 40 | 10 to 400 | Manual pages that the summary of a long chat keeps by name. | Nothing is shown. An older page is no longer in the summary, so a later question can lose sight of it. | A summary of 400 pages is about 80000 characters in the chat and in the prompt; more is a list nobody reads. The highest value is not measured. | CHAT_COMPACT_AT_TOKENS: a quarter of it is the room for the whole summary in a prompt. Pages beyond the default 40 take only what is free there. | rag-agent |
| `chat.kept_names_chars` | 2000 | 500 to 20000 | Characters of the names (data sets, jobs, members) that the summary of a long chat keeps. | Nothing is shown. At the default about 90 data set names are kept, the most used and the newest first. | At 20000 it is about 900 names. A summary is read before every answer, so do not raise it where chats seldom name things. The highest value is not measured. | CHAT_COMPACT_AT_TOKENS: a quarter of it is the room for the whole summary in a prompt. Names beyond the default 2000 characters take only what is free there. | rag-agent |
| `chat.message_max_chars` | 131072 | 1000 to 500000 | Characters of one chat message, a pasted log for example; without CHAT_COMPACT_AT_TOKENS also of the whole chat. | "This message is longer than the documentation service accepts", with the limit; older messages of a chat are left out to fit it. | Each open request holds its text in memory. The proxy in front of Open WebUI takes 8 bytes for each character (1 MiB at the default): a temporary or an edited chat sends a message more than once, and a Hebrew character is 2 bytes. | LLM_MAX_MODEL_LEN: of a message that does not fit the window only the start and the end are used. REQUEST_MAX_BODY_BYTES must hold 4 bytes for each character. | rag-agent and rag-openwebui |
| `deploy.rollout_wait_s` | 0 | 0 to 7200 | The least time in seconds that the deploy waits for each workload to become ready. Kubernetes then also lets a workload stand still for ten times as long before it calls it failed, because the waits follow each other. 0 keeps both as the release has them (waits of 120 to 990 as shipped). | "rollout of ... did not succeed within ...", or the same for a gateway or Argo CD: the release is applied, and the later steps of the deploy did not run. | Two hours for one workload is a fault, not a slow start. A high value only delays the message of a deploy that failed. The highest value is not measured. | Nothing. | nothing: no pod starts again |
| `generations.wait_s` | 3600 | 600 to 82800 | Seconds that the generations command waits for its Job. | The command stops waiting and reports a failure, although the Job may still be running. | The Job itself ends after 24 hours. While old data is disposed of the agent is stopped, so this is also the longest time without answers. The highest value is not measured. | Nothing. | nothing: the deploy scripts read it |
| `gitlab.max_read_bytes` | 65536 | 65536 to 1048576 | Bytes of one GitLab file or job log that the agent keeps. | The answer says that only part of the text was read; the rest cannot be asked for. | The GitLab gateway reads at most 1 MiB of a file unless its file says more. Without a large model window a higher value changes nothing. | backend.max_file_bytes and limits.max_result_bytes of the GitLab gateway file; reads.window_share. | rag-agent |
| `guidance.max_kinds` | 6 | 1 to 40 | Kinds of library of the site map that the model is shown for one question. | The model is not shown the names of the further kinds, so it does not read there by itself. | A site map holds at most 40 kinds. Every kind shown is one more line for the model to weigh. The highest value is not measured. | Nothing. | rag-agent |
| `guidance.max_systems` | 3 | 1 to 16 | Systems of the site map that the model is shown when a question names several. | The model is not shown the names of the further systems, so it does not read there by itself. | Each system adds its own list of names, up to guidance.max_kinds lines. More than 16 systems in one question is a question to split. The highest value is not measured. | guidance.max_kinds. | rag-agent |
| `ingest.index_build_wait_s` | 7200 | 600 to 172800 | Seconds that an ingest waits, after everything is stored, for Qdrant to finish its search indexes. | "the new generation's indexes were not built in time": the ingest fails at its end; running it again continues. | Two days. If Qdrant is stuck, a higher value only hides it. The highest value is not measured. | ingest.job_deadline_s must be longer. | the next ingest Job |
| `ingest.job_deadline_s` | 86400 | 3600 to 604800 | Seconds after which the cluster stops an ingest Job. | The Job is Failed with DeadlineExceeded; the release keeps answering from the old data. | One week. A stuck Job holds the ingest volume and the endpoint for that long. The highest value is not measured. | INGEST_TIMEOUT: how long the command waits for the Job. | the next ingest Job |
| `ingest.job_retries` | 1 | 0 to 10 | Times the cluster starts the ingest again after it failed. Finished documents are not embedded again. | The Job is Failed after the last try, and nothing is published. | After ten tries the fault is not a passing one. Every try reads the whole corpus list again. The highest value is not measured. | ingest.job_deadline_s: all tries together must end within it. | the next ingest Job |
| `ingest.scan_page_size` | 1000 | 100 to 10000 | Stored passages that an ingest reads from Qdrant in one request, while it checks and copies. | Too high, Qdrant or the ingest runs out of memory, or a read times out. Lower it then. | One passage is about 56 KB on the wire at 4096 dimensions, so 10000 are about 560 MB for each reader. Raise it only with memory to spare. The highest value is not measured. | INGEST_SEAL_READERS and INGEST_COPY_STREAMS multiply it, in Qdrant too; INGEST_MEMORY_LIMIT; QDRANT_INGEST_TIMEOUT_S. | the next ingest Job |
| `ingest.upsert_streams` | 4 | 1 to 8 | Writes to Qdrant that an ingest has under way at the same time. | Nothing is shown. Lower it when a Qdrant pod runs short of memory during an ingest. | Each stream holds one batch in the ingest and one write in Qdrant. Where the embedding endpoint is the slow part, more of them gain nothing. The highest value is not measured. | Nothing. | the next ingest Job |
| `openobserve.memory_limit` | 2Gi | 512Mi to 32Gi | Memory limit of the OpenObserve pod, which holds logs, metrics and traces. | The pod restarts with OOMKilled and the dashboard is away for a minute. | It counts against the quota of the namespace. 32Gi is more than a pod that keeps 10Gi of data can use. The highest value is not measured. | Nothing. | openobserve |
| `openobserve.storage_size` | 10Gi | 5Gi to 10Ti | Size of the volume for logs, metrics and traces. It can only grow. | OpenObserve drops new records without a message, and the dashboard stops at that time. | It counts against the storage quota. An existing volume grows only if its storage class allows it. It never shrinks: once the volume has grown, a smaller size, or taking this line out, makes the deploy fail. The highest value is not measured. | OPENOBSERVE_RETENTION_DAYS and tracing.sample_ratio. | nothing: the volume grows |
| `plan.excerpt_chars` | 1000 | 300 to 8000 | Characters of each manual excerpt that the model sees while it chooses the next read. | Nothing is shown. The model sees only a part of a longer excerpt, so it can miss a name in the rest. | An excerpt is seldom longer than 8000 characters. Every planning call reads all of it again, so each step becomes slower. The highest value is not measured. | plan.excerpts multiplies it; LLM_MAX_MODEL_LEN. | rag-agent |
| `plan.excerpts` | 8 | 8 to 64 | Manual excerpts that the model sees while it chooses the next read. | Nothing is shown. The model chooses without the further excerpts; the answer can still use them. | 64 excerpts of 1000 characters are about 18000 tokens, and every planning call reads all of them again, so each step becomes slower. The highest value is not measured. | ANSWER_HIT_LIMIT: there are no more excerpts than it gives. plan.excerpt_chars multiplies it. | rag-agent |
| `reads.planner_chars` | 4000 | 2000 to 60000 | Characters of each live read that the model sees while it chooses the next read. | Nothing is shown. The model sees only a part of a longer result, so it can miss a name in the rest. How much of the result the answer uses is a limit of its own, reads.window_share. | With 12 reads 60000 characters each are about 200000 tokens. Every planning call reads all of it again, so each step becomes slower. The highest value is not measured. | TOOL_RESEARCH_LISTING_ROWS: a member list is cut to the smaller of the two, at about 60 characters a row. | rag-agent |
| `reads.window_share` | 0.25 | 0.1 to 0.6 | Part of the model's free window that all live reads of one answer share. | The answer says of a read that only part of it was used, or that it was left out for space. | A long question may take half of the window, so above 0.6 nothing is left for the manuals. Raise it for deep reads of members, not for ordinary questions. The highest value is not measured. | LLM_MAX_MODEL_LEN. It bounds zos.max_read_bytes, gitlab.max_read_bytes and splunk.max_result_bytes. | rag-agent |
| `rerank.passage_chars` | 3000 | 1000 to 10000 | Characters of each passage that the reranker is given; a passage it refuses is sent once more at two thirds. | Nothing is shown. A fact later in a passage does not count for the order of the results. | A stored passage has at most 8191 bytes, so 10000 characters hold any of them whole. A Hebrew or a listing token is about 1.2 characters: 3000 characters need a reranker window of 2500 tokens. A passage beyond the window is refused or cut there. The highest value is not measured. | The window of the served reranker, RERANK_BATCH_SIZE and RERANK_TIMEOUT_S. | rag-agent |
| `search.embed_wait_s` | 10 | 1 to 60 | Seconds after which an embedding endpoint that has not answered counts as away. With WORD_SEARCH_FALLBACK_ENABLED on it is the wait of each question and of the readiness check; with it off, of the readiness check alone. | With the fallback on: "At least one search for this answer could use only the words of the question", and the pod stays ready. With it off: three readiness checks in a row that fail take the pod out of service. | After a minute the user has gone. The readiness check ends after 11 seconds in all, so with the fallback off a value above 10 changes nothing. The highest value is not measured. | WORD_SEARCH_FALLBACK_ENABLED. | rag-agent |
| `search.message_identifiers` | 12 | 12 to 100 | Message ids, abend codes and member names of a pasted log that are searched in the manuals. | Nothing is shown. Names beyond this number are not searched. Message ids are taken first, then abend codes, then member names. | The searched text is cut to EMBED_MAX_INPUT_CHARS and 100 names fit it. Many names in one search make each of them weaker: ask in two questions instead. The highest value is not measured. | ANSWER_HIT_LIMIT: more names need more excerpts. | rag-agent |
| `search.qdrant_timeout_s` | 30 | 5 to 120 | Seconds that the agent waits for one search in Qdrant. | "search failed", or an answer without excerpts. | A search that needs two minutes is a fault of Qdrant, not a slow one. It must end before the answer's own deadline. The highest value is not measured. | REQUEST_DEADLINE_S and, with research mode, its stage budget. | rag-agent |
| `splunk.max_result_bytes` | 65536 | 65536 to 1048576 | Bytes of one Splunk result that the agent keeps. | The answer says that rows were left out. | 1000 rows of 1000 bytes are 1 MiB. Without a large model window a higher value changes nothing. | limits.max_result_bytes of the Splunk gateway file; reads.window_share. | rag-agent |
| `splunk.max_rows` | 200 | 50 to 1000 | Rows of one Splunk result that the agent keeps. | The answer says that rows were left out. | The Splunk gateway takes at most 1000 rows. A search that counts gives a better answer than more rows. | backend.max_rows and limits.max_rows of the Splunk gateway file; splunk.max_result_bytes. | rag-agent |
| `splunk.max_templates` | 12 | 1 to 200 | Search templates of the Splunk gateway file that may be offered to the agent. | The Splunk gateway refuses its file and does not start. | Every planning call names every offered template: those that fit the question best in whole, the others shortened. With many similar templates the model chooses the wrong one more often. The highest value is not measured. | LLM_MAX_MODEL_LEN. | rag-agent and rag-splunk-gateway |
| `tracing.sample_ratio` | 1 | 0 to 1, can only be lowered | Part of the requests of which a trace is stored; 1 is all, 0 none. | A question whose trace you look for was not stored. | 1 is all of them. Lower it only when the volume of OpenObserve fills; logs and metrics stay complete. | openobserve.storage_size and OPENOBSERVE_RETENTION_DAYS. | rag-agent and rag-splunk-gateway and rag-gitlab-gateway and rag-mcp-ftp and the next ingest Job |
| `zos.max_listing_lines` | 10000 | 1000 to 50000 | Lines the z/OS bridge reads of one library's directory, one for each member, or of one data set list, one for each name. | The model is told that the bridge stopped reading after this many lines, so members or names may be missing. The answer says that only part of the list was used. | 50000 lines are about 4 MB in the bridge. The list must still arrive within the time of one z/OS call. The highest value is not measured. | ZOWE_MCP_TIMEOUT_S. | rag-mcp-ftp |
| `zos.max_log_scan_bytes` | 16777216 | 1048576 to 67108864 | Bytes of one job log that the z/OS bridge reads through to find its end, and of one data set that dataset_lines looks through. | Of a longer log only the start is shown; of a longer data set the lines after that are not looked at. The answer says so. | The bridge reads for a part of ZOWE_MCP_TIMEOUT_S (8 seconds at its default), so on most lines a higher value alone changes nothing. Every byte is read from z/OS each time. | `ZOWE_MCP_TIMEOUT_S`: the bridge reads for a part of that time. | rag-mcp-ftp |
| `zos.max_read_bytes` | 262144 | 65536 to 950000 | Bytes of one z/OS member, data set or job log that is read. | The answer says that only part of the text was read; the rest can be asked for only with dataset_lines. | The agent takes at most 1000000 bytes with the frame around the text. Without a large model window a higher value changes nothing. | reads.window_share. | rag-agent and rag-mcp-ftp |
| `zos.max_refused_names` | 12 | 1 to 12, can only be lowered | Names that z/OS may refuse for all users together in 15 minutes, where the security product decides what may be read. | "too many names were refused": z/OS reads stop for up to 15 minutes, for everybody. | It protects the shared z/OS user from being suspended, so it can only be lowered. Keep it below the number of violations at which your security product acts. | zos.max_refused_names_per_person must not be higher. | rag-mcp-ftp |
| `zos.max_refused_names_per_person` | 4 | 1 to 4, can only be lowered | The same for one user. | "too many names were refused", for that user only. | It protects the shared z/OS user from being suspended, so it can only be lowered. | zos.max_refused_names. | rag-mcp-ftp |

<!-- end of limits.yaml -->

### Models file

The settings that follow from a served reasoning model (its name, window, reserves, efforts,
request form, images, and how much text is packed into its window) can live in one YAML file
instead of `airgap.env`, for up to five models at once. The first model is the default one. Copy `models.yaml.example` to `models.yaml` beside the operator file,
set `LLM_MODELS_FILE=models.yaml` there, and take the model settings out of it.
Without the key nothing here applies.

- **One source.** While the key is set, every setting in the table below is refused by name in
  `airgap.env`, also one the file leaves unset: it would be the former model's. In the process
  environment only the file's own value passes, because a stage started by a stage inherits it.
  Site settings are refused in the file: Secret names, addresses, storage, ingest, limits and
  the switches of whole features stay in `airgap.env`.
- **Never by accident.** The key names a `models*.yaml` file beside the operator file, not a
  path. A missing file is refused, and so is a `models.yaml` that lies there while the key is
  unset. The deploy prints the file's name and SHA-256.
- **One dictionary.** Each field sets one operator key. `scripts/airgap/operator_keys.py --write`
  generates `scripts/airgap/models.schema.json`, the example and the table from the registry's
  `model_field`; `models_file.py` enforces that schema, and an editor can check the file against it.
- **Strict YAML.** One document of plain mappings, lists and values, at most 64 KiB. Anchors,
  aliases, merge keys, tags, unknown and repeated fields are refused, and so is a value whose type
  is only suggested: `on` is no boolean, `1e6` and `"100"` are no whole numbers, a text such as
  `no` or `1.5` needs quotes. A refusal names the line, the field and its key, never a value.
- **Resolved once.** `common.sh` turns the file into the ordinary keys before anything reads
  one, so validation, the values mapper, the deploy, the probes, the gateways and
  `airgap:config` see one configuration, and every rule between keys holds as before.
  `airgap:config show` marks such a key `[set (models.yaml)]`. A [settings preset](#settings-preset)
  fills a field that a model leaves out.
- **PyYAML.** Every stage that loads the operator configuration then needs the host's Python to
  have PyYAML installed, also the stages that did without it: config, validate, pack, load,
  ingest, generations, smoke, the evaluations and the retirement job. A per-user install does not count.

`airgap:validate` and `airgap:deploy` print the model's settings and what they change against
the running agent (of `extra_body` only the field names, since it takes free text).

<a id="served-window"></a>**The served window.** With a models file and without one, both check the
window (`window` here, else `LLM_MAX_MODEL_LEN` or its default). A script run in the agent pod asks the endpoint's `GET /v1/models` for the model. Only `max_model_len`, which a vLLM server reports about itself,
decides: below `window` it stops the deploy before any change. LiteLLM's `max_input_tokens` never
does, because LiteLLM can fill it from its table of public models when the alias has a public name;
one below `window` is printed for the operator to look at. That, no such field, no answer within
10 seconds, another endpoint than the running agent's, no agent yet and a dry run are reported as
`Served window: NOT verified` with the reason, never as a pass. A live deploy then asks once more
from the new pod; a window found too large there fails the deploy after the release is in place.
With `LLM_MODEL_REASONING` empty there is no model to ask about.

**Several models.** One agent serves them all ([agent](agent.md#served-models)); limits towards z/OS,
Splunk and GitLab stay single. Users do not choose among models: Open WebUI shows three [answer levels](#owui-answer-levels), and
the `levels` block below says which model answers at each. Without the block all three use the first model.

- A model must be in this file **and** allowed by the gateway key. The file says which models Rosetta
  offers and how each is run; the key decides who may use one. The levels are the same for everyone,
  so a level whose model a person's key does not allow is listed and its answers fail.
- When the order changes, every level that names no model follows the new first model; the deploy shows this as a
  change of `LLM_MODEL_ID`.
- Validation checks the rules between keys for each model and names the one that breaks a rule. The
  gateway probe of `airgap:prove` and the pipeline asks every model for a chat; `--model-id` limits
  `probe_gateway.py` to one. The smoke test prints what the endpoint lists for each.

<a id="answer-levels"></a>
**What Low, Medium and High mean.** An optional block beside `models`:

```yaml
levels:
  low:    {effort: quick, plan_steps: 2}
  medium: {effort: standard}
  high:   {effort: thorough}
```

This is the default, written out. Each level takes three fields, each optional:

| Field | Sets | Values | Default |
|---|---|---|---|
| `model` | the model that answers | the id of a served model of this file | the first one |
| `effort` | which of the model's `reasoning` settings | quick, standard, thorough | as above |
| `plan_steps` | planning calls of one question at most, when live tools are used | 1 to 30 | Low 2, else the site's limit |

- `plan_steps` never raises `TOOL_RESEARCH_MAX_STEPS`. The limits on reads per question
  (`TOOL_RESEARCH_MAX_ZOS_CALLS` and the like) are the same at every level.
- The effort words are the model's: "thorough" is whatever `reasoning.thorough` of that model says. Two levels with the same
  model and effort are allowed.
- Validate, deploy and the agent's start-up refuse a wrong block with the same rule and name the line. A disabled model cannot
  be named.
- With several models served, validate and deploy name each model that no level uses: nobody reaches it from the picker. It stays
  usable by API clients that name it.
- A changed block takes effect at the next deploy, and the users see no difference in the picker.

To change a model, edit the file (or point the key at another one) and run `airgap:validate` and
`airgap:deploy`; to go back, restore the former file and deploy again. Nothing of the former
model stays. A release before this one does not know the key: move the settings back into
`airgap.env` before returning to it. The agent's logs, answer records and the feedback report
name the model by its id in the file (`model_id`), never by its served name.

<!-- models.yaml fields: generated by operator_keys.py --write, do not edit -->

| Field | Sets | Values | Default |
|---|---|---|---|
| `label` | the model's readable name | text | its id |
| `description` | one plain line about the model, shown by the deployment | text | none |
| `enabled` | `false`: the settings are kept and checked, and the model is not served | true, false | true |
| `model` | `LLM_MODEL_REASONING` | text | required |
| `window` | `LLM_MAX_MODEL_LEN` | 512 to 1048576 | required |
| `output.reserve` | `LLM_RESERVED_OUTPUT_TOKENS` | 128 to 65536 | 2560 |
| `output.ceiling` | `LLM_ANSWER_OUTPUT_CEILING` | 1 to 131072 | unset keeps the cap at LLM_RESERVED_OUTPUT_TOKENS plus the path's thinking reserve |
| `output.state_of_play` | `STATE_OF_PLAY_MAX_TOKENS` | 200 to 4000 | 900 |
| `reasoning.reserve.simple` | `LLM_THINKING_RESERVE_TOKENS_SIMPLE` | 0 to 65536 | 8192 |
| `reasoning.reserve.complex` | `LLM_THINKING_RESERVE_TOKENS_COMPLEX` | 0 to 65536 | 8192 |
| `reasoning.standard.simple` | `LLM_REASONING_EFFORT_SIMPLE` | low, medium, high, xhigh | medium |
| `reasoning.standard.complex` | `LLM_REASONING_EFFORT_COMPLEX` | low, medium, high, xhigh | medium |
| `reasoning.efforts` | `LLM_REASONING_EFFORTS` | list of low, medium, high, xhigh | low,medium,xhigh |
| `reasoning.quick` | `LLM_REASONING_EFFORT_QUICK` | lowest, low, medium, high, xhigh | lowest |
| `reasoning.thorough` | `LLM_REASONING_EFFORT_THOROUGH` | highest, low, medium, high, xhigh | highest |
| `request.extra_body` | `LLM_EXTRA_BODY` | mapping | none |
| `request.effort_transport` | `LLM_EFFORT_TRANSPORT` | top_level, chat_template, none | top_level |
| `request.token_count` | `LLM_TOKEN_COUNT_SOURCE` | tokenize, completion_usage, auto, estimate | auto |
| `request.large_prompt_budget` | `LLM_LARGE_PROMPT_BUDGET_ENABLED` | true, false | false |
| `history.turns` | `CHAT_MAX_TURNS` | 1 to 200 | 10 |
| `history.turn_chars` | `CHAT_MAX_PRIOR_TURN_CHARS` | 200 to 200000 | 60000 |
| `evidence.hits` | `ANSWER_HIT_LIMIT` | 1 to 100 | 16 |
| `evidence.per_manual` | `RETRIEVE_MAX_CHUNKS_PER_DOC` | 1 to 100 | 5 |
| `evidence.select_candidates` | `ANSWER_SELECT_CANDIDATES` | 2 to 100 | 40 |
| `evidence.select_excerpt_chars` | `ANSWER_SELECT_EXCERPT_CHARS` | 100 to 8192 | 600 |
| `evidence.select_by_need` | `ANSWER_SELECT_BY_NEED_ENABLED` | true, false | false |
| `evidence.expand_budget` | `ANSWER_EXPAND_BUDGET` | 1 to 128 | 16 |
| `evidence.window_budget` | `ANSWER_WINDOW_BUDGET` | 0 to 1024 | 256 |
| `evidence.near_tokens` | `ANSWER_NEAR_TOKENS` | 0 to 32000 | 0 |
| `evidence.document_front` | `ANSWER_DOCUMENT_FRONT_CHUNKS` | 0 to 128 | 0 |
| `evidence.research_excerpts` | `RESEARCH_MAX_PACKED_EXCERPTS` | 1 to 256 | 24 |
| `evidence.excerpt_numbers` | `ANSWER_EXCERPT_NUMBERS_ENABLED` | true, false | false |
| `evidence.identifier_excerpts` | `IDENTIFIER_LOOKUPS_PACKED_EXCERPTS` | 1 to 64 | 32 |
| `evidence.whole_read_tokens` | `READ_WHOLE_TOKEN_BUDGET` | 1024 to 786432 | 65536 |
| `images.enabled` | `CHAT_IMAGES_ENABLED` | true, false | false |
| `images.token_reserve` | `LLM_IMAGE_TOKEN_RESERVE` | 256 to 65536 | 6144 |
| `max_concurrent` | `LLM_MAX_CONCURRENT` | 1 to 1000 | unset leaves only the total |
| `tools` | `LLM_TOOLS` | list of dataset_read, manuals_search, splunk_search, read_file, read_job_log, member_list, job_status, jes_spool_read, splunk_explore, dataset_list, dataset_lines | unset gives the model every tool the site allows |
| `modes` | `LLM_MODES` | list of research, coding | unset gives the model every mode the site has on |
| `temperature` | `LLM_TEMPERATURE` | 0 to 2 | 0.2 |
| `planning.research_excerpts` | `RESEARCH_PLAN_MAX_EXCERPTS` | 1 to 64 | 16 |
| `planning.research_excerpt_chars` | `RESEARCH_PLAN_EXCERPT_CHARS` | 100 to 4000 | 2000 |
| `planning.research_tokens` | `RESEARCH_PLAN_MAX_TOKENS` | 32 to 32768 | 8192 |
| `planning.tool_tokens` | `TOOL_RESEARCH_PLAN_MAX_TOKENS` | 32 to 32768 | 8192 |
| `planning.tool_effort` | `TOOL_RESEARCH_PLAN_EFFORT` | lowest, low, medium, high, xhigh | lowest |
| `compact_at` | `CHAT_COMPACT_AT_TOKENS` | 32000 to 1000000 | unset keeps the last CHAT_MAX_TURNS messages, each cut to CHAT_MAX_PRIOR_TURN_CHARS |

<!-- end of the models.yaml fields -->

`reasoning.standard: medium` is short for the same effort on a simple and on a complex question.

**A model that is not served.** `enabled: false` keeps a model in the file: its settings are checked like
the others' (a [window without room](#window-reserves) is only a warning), and no answer level can name it; it has no client in the agent and no probe. The first enabled model
is the default; the deployment names the disabled ones and says when that changes the default. The levels that name no model go on
with the new default without a word. A file in which every model is
disabled is refused.

**Description.** The deployment prints `description` beside the model. Users do not see it.

**Modes.** `modes` only narrows what `airgap.env` has on: `research` (`RESEARCH_MODE_ENABLED`) and `coding`
(`ANSWER_CODING_MODE_ENABLED`). Without the field the model has the site's modes; an empty list gives it
neither: High then searches once for a model without `research`. Live
tools are not a mode of this list: `tools: []` is the one way to take them away.

**Tools of a model.** `tools` only narrows what `airgap.env` allows: `TOOL_RESEARCH_TOOLS` with
`TOOL_RESEARCH_ENABLED=true`, and `dataset_read` with `ZOS_READ_ENABLED=true`. Validate, `airgap:config check` and the deploy refuse a tool that
is not allowed there; so switching tool research or z/OS reads off also needs the tool taken out of each
model's list. Ingest and the generations commands do not check it. A level whose model has no live tool answers from the manuals.

A tool [qualification](eval.md#tool-research-qualification) holds for one model at its efforts. Run it for
each: `sh scripts/airgap/qualify_tools.sh --model-id <id> --tools <its tools>`. The deployment does not
know the receipts. For each model with tools it prints this command, and nothing stops a model that has not
passed: users get its tools as soon as it is deployed. Until a model's run has passed, give it `tools: []`.

<a id="scheduled-site-evaluation"></a>
### Scheduled site evaluation (default OFF)

The chart can run the evaluation of [docs/eval.md](eval.md#scheduled-evaluation-at-a-site)
on a schedule ([ADR-0020](adr/0020-scheduled-site-evaluation.md), proposed). Decided by the
maintainer on 2026-12-08, and only these: unreviewed generated questions are asked and
scored for ranking only; a result is only a candidate recommendation for a site key he
applies by hand; he reviews the sealed check set at his next visit; and the load defaults,
each a site key in the table: one call at a time, a 2-second pause, 600 model calls a night,
a 4-hour window from 01:30, stop after three failed calls in a row. Each limit holds at
whatever value its key is set to. Everything else in this section (the bounds, the row
count, the ceiling's floor of 102, the pod, the commands, the records, the gate's rules
below) is as built and awaits his decision; the evidence a recommendation needs and the
release list of arms are built with the design study's values and are proposed, pending
the maintainer ([eval](eval.md#scheduled-evaluation-at-a-site)). Nine operator keys on the classic registry
path (`scripts/airgap/operator_keys.py`); an unset key renders nothing, and validate refuses
a value outside its range with a fixed message that does not show the value. Chart values:
`siteEval.{enabled,start,windowMinutes,maxCalls,pauseSeconds,rows,concurrency,stopAfterFailures,arms}`.

| Key | Type, range | Default | Meaning |
|---|---|---|---|
| `SITE_EVAL_ENABLED` | bool | false | renders the CronJob and its claim, both `rag-site-eval` |
| `SITE_EVAL_START` | HH:MM | 01:30 | daily start, on the cluster's CronJob clock |
| `SITE_EVAL_WINDOW_MINUTES` | int 30..720 | 240 | no generator call or answer starts after the end of the scheduled window, and the night's agent process is killed there |
| `SITE_EVAL_MAX_CALLS` | int 102..20000 | 600 | model calls per night (question generation, answers at their upper bound when the prompt fits, agent starts), charged before they start, over every pod of the night; a prompt the agent must trim adds one uncounted 1-token count request per trim round, up to the agent's own round limit |
| `SITE_EVAL_PAUSE_S` | number 0..60 | 2 | pause after every generator call and every answer |
| `SITE_EVAL_ROWS` | int 48..400 | 200 | rows per comparison; a change closes the open comparison |
| `SITE_EVAL_CONCURRENCY` | int 1..4 | 1 | answers in flight at once, never more than the stop allows; question generation stays one call at a time; above `REQUEST_MAX_CONCURRENT` (when that is set) validate refuses it |
| `SITE_EVAL_STOP_AFTER_FAILURES` | int 1..10 | 3 | failed calls in a row (generator calls and answers, every step) that end the night as `endpoint_pressure`; no more are started |
| `SITE_EVAL_ARMS` | arm list, at most 12 arms of 1..4 `KEY:value`; `default`; `none` | unset: no arm (as `none`) | arms compared with the serving configuration, one per comparison, in order: `+` between the `KEY:value` pairs of one arm, `,` between arms (`SITE_EVAL_ARMS=ANSWER_HIT_LIMIT:32,ANSWER_SELECT_ENABLED:false`); an arm may set depth, chunks per manual and per page, selection, `ANSWER_SELECT_CANDIDATES`, `ANSWER_SELECT_IDENTIFIERS_ENABLED`, `ANSWER_SELECT_BY_NEED_ENABLED`, `ANSWER_SELECT_EXCERPT_CHARS` and `ANSWER_SELECT_TIMEOUT_S` (whole seconds), `ANSWER_EXCERPT_NUMBERS_ENABLED`, neighbour expansion, `ANSWER_NEAR_TOKENS`, the reading window (`ANSWER_WINDOW_ENABLED`, `_PER_SIDE`, `_HITS`, `_BUDGET`), `READ_WHOLE_ENABLED`, the efforts and thinking reserves, rerank, `RERANK_CANDIDATES`, `RERANK_IDENTIFIERS_ENABLED`, `RETRIEVE_IDENTIFIER_FILL_ENABLED`, `RETRIEVE_HEADING_ENTRIES_ENABLED`, research mode, its limits and `RESEARCH_SELECT_ENABLED` (the list is `ARM_KEYS`; what shows each in the rows, and when an arm closes as not applicable: [eval](eval.md#scheduled-evaluation-at-a-site)); `default` for the release list (proposed, pending the maintainer); `none` for no arm. The value is letters, digits and `_ : + ,` only (`PATTERN` in `src/rosetta/eval/site_arms.py`), so it needs no quotes. Write it without a blank: `airgap.env` is data and nothing in it is run ([settings file](#settings-file)). Validate and deploy refuse before anything is rendered (`scripts/airgap/site_eval_arms.py`, the first step of the shared preflight render; `airgap:config check` reports the same), naming the arm by position and never the value: the grammar (the old `KEY=value;…` form included), a key that is not an operator key or not on the allow-list (`src/rosetta/eval/site_arms.py`), a value outside its key's range, a value equal to the serving one, `RERANK_ENABLED=true` without `RERANK_BASE_URL` (the reranker's URL, model and key may be set while serving keeps `RERANK_ENABLED` off: [rerank depth arms](eval.md#rerank-depth-arms)), a research-mode key (a limit, or `RESEARCH_SELECT_ENABLED`, which acts on research turns only) while research mode stays off, research mode on without `REQUEST_DEADLINE_S` above 0, an effort `LLM_REASONING_EFFORTS` does not list. The value reaches the CronJob as typed: the night reads a padded integer or pairs in any order as the same arm, with the same ledger name, so a canonical rewrite would protect nothing that refusal before the render does not. Ingest and generations neither check it nor carry it in their values: neither renders the CronJob, and a step that does not use a key does not fail on it. Nothing is ever applied |

**The pod.** One CronJob (`concurrencyPolicy: Forbid`) whose Job runs
`python -m rosetta.eval.site_night --root /lab` in the agent image, container
`site-eval`, with the agent Deployment's environment (one shared template), the
`SITE_EVAL_*` entries and no API token, the ingest Job's
restricted security context and read-only root, `/tmp` as emptyDir and the agent's
resources. A Job deadline of the window plus 20 minutes bounds it (below); exit 3 fails the
Job without a second pod (`podFailurePolicy`), and a night whose pods started five times
ends `failed` / `interrupted` (disruptions do not count toward the Job's back-off). A Job the CronJob created is named
`rag-site-eval-<minutes since the Unix epoch of its scheduled time>`; any other name is a
Job started by hand, and such a Job only rehearses. A Job created by hand under a
scheduled-form name (`kubectl create job --from=cronjob/rag-site-eval
rag-site-eval-<minutes>`) is read as scheduled and runs a full night; only the rehearse
command below is the supported way to start a run. The deploy starts no run.

**Credentials.** Of the agent environment's Secret references the pod keeps an
allow-list only: `QDRANT_API_KEY` (the read-only key) and, when
`GATEWAY_API_KEY_SECRET` is set, `LLM_API_KEY`, `EMBED_API_KEY` and `RERANK_API_KEY`.
The feedback token, the z/OS bridge token and Pipe secret, the tool-research secret,
the trace-export headers and any reference added to the agent's list later are not rendered
into it. Plain values stay:
they are the serving settings the night compares.

**Check (read-only).** `sh scripts/airgap/site_eval.sh status` prints the schedule, the
claim, every kept Job's state, each pod's exit code and receipt, the cluster's reason
for a night that got no pod, and the page from the newest pod. It needs view on the
namespace and creates nothing. Its output is text-free. With the key off it prints one
line and exits 0.

**Switch-on.** Set `SITE_EVAL_ENABLED=true` and deploy. Then
`sh scripts/airgap/site_eval.sh rehearse`: it creates one Job from the CronJob under a
name that is not a scheduled one (`rag-site-eval-rehearse-<UTC time>`), prints the name
and returns. That run only rehearses (up to 20 passages sampled, 2 questions, each asked
in both runs). Read it with the check above: `ran` / `rehearsed`, or `failed` with its
reason, or the cluster's reason for no pod. Rehearse again after a fix. It is the only
command that starts a run by hand; no command starts a full night by hand.

<a id="site-eval-disposal"></a>
**Load (as built; awaits the maintainer's decision, the defaults excepted).** Every
generator call and every answer of every step (the rehearsal, question generation, answers)
passes one gate before it starts, which refuses it when the failed calls in a row have reached
`SITE_EVAL_STOP_AFTER_FAILURES`, when the window has ended, or when its upper-bound cost
would pass `SITE_EVAL_MAX_CALLS`. A generator call is one completion; an answer is one
request to the night's own agent process, charged at the calls it can make when its prompt
fits (the selection call when selection is on, one prompt count when the agent can count
through a completion, the streamed answer and its one permitted recovery request: 4, or 5
with `LLM_STREAM`); the pause follows each generator call and each answer, not each
request inside an answer. Each run of an arm's comparison is charged at what its own
process can send, and each process start at its own count: with s = 2 under `LLM_STREAM`
(else 1) and c = 1 when the agent can count through a completion (else 0), an answer is
2 + c, plus s when selection is on (an arm that turns selection off is charged 2 + c); a
research turn (a research-mode arm's run whose process has the mode on, asked over
`/v1/chat`) runs no selection and is 2 + c + `RESEARCH_MAX_ROUNDS` × (c + s), one prompt
count and one planning call per round, plus s when selection is on and
[`RESEARCH_SELECT_ENABLED`](#research-select) keeps it on research turns. An arm of depth, chunks per manual, expansion,
effort or thinking reserve sends the same requests as the serving configuration (a deeper
pack makes trim rounds likelier, which stay uncounted, below). With `LLM_STREAM`,
selection and counts through completions on: 5 per answer, 3 with selection off, 9 with
research mode at 2 rounds, 6 at 1. The agent counts through a completion under
`LLM_TOKEN_COUNT_SOURCE=completion_usage`, and under `auto` once `/tokenize` is found not
served; the night cannot know which beforehand, so under `auto` it charges the count even
where the gateway serves `/tokenize`. Under `auto` each agent process start is charged one
call (its start-up count), through the same gate, with no pause after it; a start that
returns leaves the failed calls in a row as they were. A `/tokenize` request, the start-up
probe included, is not a completion and is not charged. A prompt the agent
must trim adds one uncounted 1-token count request per trim round, up to the agent's own
round limit (4 + 2 per packed excerpt): the ceiling is exact in model requests when prompts
fit, and not otherwise. The model calls inside an answer (selection, the agent's prompt
counts, the answer and its recovery) are the agent's: the night kills its agent process
(SIGKILL to its process group, start-up included) at the window's end, so none of them
starts after it; an answer cut there is not asked (no unit, not a failed call, its charge
stays) and a later night asks it. A failed answer counts one toward the stop however many
of its calls failed. Failures in a
row count across generation, both runs and the
boundary between them. With `SITE_EVAL_CONCURRENCY` above 1 the night asks answers in
batches: with f failed calls in a row, at most `SITE_EVAL_STOP_AFTER_FAILURES` − f are in
flight, and no more than the ceiling allows, so neither limit is passed at any width (at a
stop of 1, answers go one at a time). Each slot pauses after its call; answers that started
together may end in any order, so a batch with a success leaves its failures as the count
in a row. Generation stays one call at a time at every value.

The admitted calls are charged in `nights/<job>/calls.jsonl` before they start and settled
when they end, so the calls of a night over all its pods never pass the ceiling when prompts
fit (trimmed prompts: above): a killed
pod can lose a charged call, never make an uncharged one. The cost of a kill is at most one
part of question generation (10 passages, 20 calls at the defaults) or one batch of
answers (4 calls at the defaults, 16 at four in flight) or one agent start (1 call), and a charge never settled counts
as that many failed calls in a row: an unsettled batch of w answers adds w, so a kill during a
batch that reaches the stop (any batch or agent start at a stop of 1) ends that night as `endpoint_pressure`. The agent's embedding and rerank requests, its start-up checks other
than the prompt count, the model listing and the store reads are not completions and are not
counted; the listing and the store are read only while the window is open, and an agent
process starts only when the gate would admit its start and its first answer. No request is sent twice by a transport: the
reasoning-model clients have no transport retries, and the agent's embedding, rerank and
store clients retry only a connection that was never made (`HTTP_CONNECT_RETRIES`). A
failed call is never made again by the night (a failed answer is a unit on file; a passage
whose call failed is asked again, as a new gated call, only once the sample order is spent).

A generator call admitted before the window's end may finish after it (answers are cut at
the end). A generated question is read within `ANSWER_TIMEOUT_S` per frame with no total
the night enforces, and with `LLM_STREAM` its one recovery request can start after the end
(one request at most), so the Job's deadline, the window plus 20 minutes, is the hard
bound: a call still in flight then is killed with the pod, its charge is on file, and
the next night records the night `interrupted`. Validate refuses a ceiling below 102: the
rehearsal's upper bound with `LLM_STREAM`, selection and prompt counts through completions
on is 102 calls (20 passages × 4, 4 answers × 5, 2 agent starts × 1, computed by the night's
code), and a smaller ceiling could never pass it. The window binds before the ceiling once a call takes more than
about 22 seconds (240 minutes over 600 calls, less the pause). The pod uses the agent's
gateway key; a separate key with its own limits is the platform's to issue.

**How many nights a comparison takes (as built; awaits the maintainer's decision).** At the
defaults (`LLM_STREAM` off, selection on, calls under about 22 seconds), 4 nights after the
rehearsal at a usable-question rate of 0.5, 6 at 0.25 and 9 at 0.10 (the floor the passage
budget is sized for: 12 answered passages per row); with `LLM_STREAM` on, 6, 9 and 16. The
receipt's `rate` is the measured rate. A night of an idle plan, or one waiting after two
comparisons (or two rehearsals) ended too small, is `idle`, exits 0 and makes no model
call; after six waiting nights one probe comparison opens, bounded at 20 passages' worth
of calls until it keeps a row (or the rehearsal is tried again)
([eval](eval.md#scheduled-evaluation-at-a-site)).

**Rank sweep (started by a person, never by a schedule or a deploy).**
`sh scripts/airgap/rank_sweep.sh --generated` compares rerank depths, caps and blends by
ranking alone, on the questions the claim already holds; `--questions FILE --state FILE` does
it on the operator's own, in an agent pod, and needs no evaluation key. What it measures, the
row format, limits and reading its result: [eval](eval.md#rank-sweep). `RERANK_ENABLED` may
stay off; `RERANK_BASE_URL` and `RERANK_MODEL` must be set. `--generated` creates one Job,
`rag-site-eval-ranksweep-<UTC time>`, from the CronJob: the same pod without the reasoning
model's key, one attempt, a deadline of `--minutes` plus 15. It refuses while an evaluation, ingest or
generations Job is unfinished. A night that starts while it runs waits for the claim where the
claim cannot be mounted twice, so start it well before `SITE_EVAL_START`; until the next night,
`site_eval.sh status` shows this Job's pod as the newest, without a page. Disposal waits for it as for a night. With
`--questions` a second Python process runs inside one serving agent pod, in that container's
memory limit, for as long as the sweep takes: run it in quiet hours.

**Disposal.** `generations.sh dispose --execute` refuses while the CronJob exists, or a
Job or pod labelled `app=rag-site-eval` has not ended, or it cannot read them: the
evaluation is a reader of the corpus that the agent selector does not see. Set `SITE_EVAL_ENABLED=false`, deploy, wait for a running night to
end, dispose, then turn the key on again and deploy. Nothing runs until the next
scheduled start.

**Claim.** `rag-site-eval`, 1 Gi, RWO, mounted at `/lab`,
`helm.sh/resource-policy: keep` like the chart's other data claims. Turning the key off
removes the CronJob and keeps the claim; deleting the claim by hand deletes the ledger and
the generated questions. It holds `ledger.jsonl`, `nights/<job>/calls.jsonl`,
`nights/<job>/units.jsonl`, the generated-question parts under `gold/` (mode 0600, the
only files with question text) and, once a rank sweep ran, `rank-sweep/<identity>.jsonl` (mode
0600: digests, scores and ranks). No answer, excerpt or prompt text is written anywhere.

<a id="ci-policy"></a>
## CI and reviewer maintenance policy

Keep root `.gitlab-ci.yml` and GitHub `ci.yml`; shared product hygiene/test meaning
changes together. GitLab merge-request and protected-tag pipelines run every lane;
branch pipelines run the lanes `scripts/review_tooling.py` selects, as a
child pipeline. GitLab uses images from the operator-set CI_APPROVED_REGISTRY (never the
GitLab registry), the `gate`/`wip` runner tags (CI_RUNNER_TAG overrides both)
and no package source. No public network, GHCR or deploy/pack/image-build in
GitLab.
GitLab CI runs in its own CI namespace through the site's GitLab Runner Operator,
never in the production namespace, and holds no production deploy authority or
signing key ([ADR-0009 §2](adr/0009-gap-fork.md#2-isolation-of-development-from-the-live-release)).
Its runner configurations are `deploy/workspace/runner-{gate,wip}.example.toml`.
The job image is this repository's dev workspace image (ADR-0009 §8): the
default `CI_PYTHON_IMAGE` is `$CI_APPROVED_REGISTRY/qdrant-pdf-rag-devkit` by the
digest in `scripts/tools/devkit-pin.txt`, which
`tests/test_ci_gitlab_parity.py` keeps equal to the pin. Leave the project
variable unset, so each branch runs on the kit for its own dev lock. Jobs use the
image's installed environment (`prepare_python.py --kit`) and its Task and Helm
(`scripts/devkit/link-tools.sh`, which checks each binary against its pin), and
the Python jobs fail closed on any other image. `CI_TASK_ARCHIVE` stays: the artifact tests and
the doctor read the Task archive, which the image does not hold. `CI_HELM_ARCHIVE`
is retired and refused by `setup`; `PIP_FIND_LINKS` and `PIP_INDEX_URL` are no
longer read ([release notes](release-notes.md)).
The offline context check runs in hygiene and in a small GitHub context
workflow; GitLab/GitHub gate parity and the lint ruleset are separate concerns.
Coverage ratchets and a real internal-runner pipeline run are not part of it.

Third-party actions use full SHA pins; document runtime downloads outside that
pin. Runtime artifacts need pinned versions and in-repo SHA256 verification;
never unpinned curl-to-shell in secret/id-token jobs. Invoke pinned tools by
absolute path. Policy requires every job to declare least-privilege permissions,
bounded timeouts, concurrency with a run-ID fallback, secret/fork guards where relevant,
and third-party sharing off. Existing enforcement gaps are not permission to
claim compliance.

Rehearsal lanes bootstrap the same downloaded bundle in fresh directories behind the
[egress boundary](#kind-egress-boundary); never
repack. Bracket every injected fault with healthy control/recovery. Retire the
old mock pod and verify requested state through its Service from the gateway pod;
readiness alone cannot prove which fault is served. Project gateway config/modules
through one volume, without nested read-only subPath mounts. Wait for an
authenticated certificate-verified Service read before key creation; only transient
connection startup is retried within the setup deadline, never key/model requests.
Streams need content, successful finish and DONE; faults/truncation fail.

Connected E2E stays in `e2e.yml`, with ephemeral namespaces and always-run cleanup.


<a id="default-changes-1274"></a>
### Default changes: answer-quality features on

The answer-quality features ship on by
default. Each stays an operator setting, so a site that measures harm
switches it off in `airgap.env` and redeploys; no new release is needed.
Unset keeps the new default; the line in the last column restores the
behaviour before this change.

| Setting | Before | Now | Old behaviour |
|---|---|---|---|
| `CHAT_FOLLOWUP_ANCHOR_ENABLED` | false | true | `CHAT_FOLLOWUP_ANCHOR_ENABLED=false` |
| `CHAT_MAX_PRIOR_TURN_CHARS` (60000 since the [later change](#default-change-earlier-messages)) | 1000 | 4000 | `CHAT_MAX_PRIOR_TURN_CHARS=1000` |
| `LLM_TOKEN_COUNT_SOURCE` | `tokenize` | `auto` | `LLM_TOKEN_COUNT_SOURCE=tokenize` |
| `OPENWEBUI_RATINGS_ENABLED` (chart `openwebui.ratings.enabled`) | off (no `airgap.env` key) | follows `FEEDBACK_ENABLED` | `OPENWEBUI_RATINGS_ENABLED=false` |
| `LLM_MAX_MODEL_LEN` (ceiling 131072 -> 262144) | 32768 | 262144 | the served window, e.g. `LLM_MAX_MODEL_LEN=32768` |
| `ANSWER_HIT_LIMIT` | 8 | 16 | `ANSWER_HIT_LIMIT=8` |
| `RETRIEVE_MAX_CHUNKS_PER_DOC` (also `/v1/search`) | 3 | 5 | `RETRIEVE_MAX_CHUNKS_PER_DOC=3` |

- **Window.** 32768 was the Colab stand-in's window. The 262144 default
  assumes a served window of at least 256k: a
  site whose model serves less sets `LLM_MAX_MODEL_LEN` to it. Excerpt
  caps, reserves and the request-size guard are unchanged, so prompts do
  not grow with the window except a long pasted message, which is kept
  whole up to the request-size guard instead of being shortened, and
  `max_tokens` stays the reserve cap (never window minus prompt).
- **Condensation (retired).** `CHAT_CONDENSE_ENABLED` and chart value
  `models.reasoning.condenseEnabled` are retired; follow-up anchoring
  (`CHAT_FOLLOWUP_ANCHOR_ENABLED`, default on) replaced query condensation.
- **Count calls.** Where the gateway serves `/tokenize`, `auto` counts with it
  exactly as `tokenize` did. Where it does not, each answer's verified count
  is one 1-token completion (about one short gateway call per answer,
  [cost](agent.md#token-count-sources)). Confirm the reasoning key's rate
  limit and quota first.
- **Ratings.** Unset `OPENWEBUI_RATINGS_ENABLED` renders no chart value, and
  the chart turns ratings on exactly when the feedback store is on.
  `OPENWEBUI_RATINGS_ENABLED=true` without `FEEDBACK_ENABLED=true` is refused
  (mapper and chart). Ratings have not yet run on a live Open WebUI
  ([status](agent.md#openwebui-ratings)).

<a id="default-change-earlier-messages"></a>
### Default change: earlier chat messages up to 60,000 characters

| Setting (chart `models.reasoning.*`) | Before | Now | Old behaviour |
|---|---|---|---|
| `CHAT_MAX_PRIOR_TURN_CHARS` (`chatMaxPriorTurnChars`; `history.turn_chars` in `models.yaml`) | 4000 | 60000 | `CHAT_MAX_PRIOR_TURN_CHARS=4000` |

A script of an earlier turn reaches the next question whole when the window has room for it, so the
model can correct the code it wrote; otherwise it is shortened, with a mark, never below the 4,000
characters sent before. A site that sets the key keeps its value. An answer that fitted before still
fits ([earlier messages](agent.md#earlier-messages)). What it costs: longer prompts in long chats,
so a later first word where the model server does not reuse the chat's beginning, and on a window of
32k or 64k some extra prompt counts.

<a id="default-changes-1368"></a>
### Default changes: candidate selection and neighbour expansion on

Every new
answer-quality feature ships on. Candidate selection and neighbour
expansion become on by default and get an operator key each, so the
site runs one ablation arm per feature ([eval.md](eval.md#select-arm)) and
switches off one that hurts in `airgap.env`, with no new release. Unset keeps
the new default; the last column restores the behaviour before this change.

| Setting (chart `models.reasoning.*`) | Before | Now | Old behaviour |
|---|---|---|---|
| `ANSWER_SELECT_ENABLED` (`answerSelectEnabled`) | off (no key) | on | `ANSWER_SELECT_ENABLED=false` |
| `ANSWER_EXPAND_ENABLED` (`answerExpandEnabled`) | off (no key) | on | `ANSWER_EXPAND_ENABLED=false` |

- **Selection cost.** One extra lowest-effort reasoning call per answer or chat
  turn whose question names no identifier and is not a trap, over
  a 40-hit retrieval (`answer_select_candidates`, about 1,000 characters per
  candidate in that prompt; the measured site tunable `ANSWER_SELECT_EXCERPT_CHARS` sets the 600
  of them that are the candidate's own text). Confirm the reasoning key's rate limit and
  quota first. A failed, timed-out or unusable selection packs the retrieval
  order instead and never fails the turn by itself; the call counts against
  the request deadline, which still ends the whole turn on a slow model
  ([candidate selection](agent.md#candidate-selection)).
- <a id="select-timeout"></a>**Bounding the selection call.** The operational site tunable
  `ANSWER_SELECT_TIMEOUT_S` (whole seconds, 1 to 299; unset: no bound of its own, as
  before) caps an ordinary turn's selection call. A call still running then is cancelled,
  its connection to the model endpoint is closed, and the turn packs the retrieval order,
  as a failed selection does, logging `candidate selection failed (TimeoutError); packing
  the retrieval order`. With or without the key, the terminal response of a turn whose selection
  fell back carries `select_fallback` (`timeout`, `model_error`, `invalid_output`, `prompt_budget` or
  `stage_budget`), and the trace's `rag.select_reason` is `timeout` for a cut call. A
  research turn that keeps selection uses the smaller of this key and
  `RESEARCH_STAGE_BUDGET_S` for the call and keeps its whole stage budget. The request
  deadline still bounds the turn; a key at or above what is left of it never fires. No
  default is proposed: choose a value from the site's own selection-call times.
- **Expansion cost.** No model call: one Qdrant read of the hit ids and up to
  one scroll per distinct page among the hits, with the serving key. At most
  16 neighbours join a turn's prompt (`answer_expand_budget`), so prompts
  grow ([neighbour expansion](agent.md#neighbour-expansion)).
- **Image limits.** `CHAT_IMAGE_MAX_BYTES` (5242880), `CHAT_IMAGE_MAX_COUNT`
  (3) and `CHAT_IMAGE_MAX_PIXELS` (4194304) become operator keys
  (`chatImageMaxBytes`, `chatImageMaxCount`, `chatImageMaxPixels`) with
  their values unchanged. They set the agent hop only
  ([caps chain](#owui-chat-images)).
- **Unchanged.** `CHAT_IMAGES_ENABLED` and `FEEDBACK_ENABLED` stay off;
  rerank stays off.

### Local follow-up and tokenizer acceptance

`CHAT_CONDENSE_ENABLED` and `models.reasoning.condenseEnabled` are retired
(`RETIRED_KEYS` refuses any non-empty value; follow-up anchoring replaced query
condensation). The chat history caps `CHAT_MAX_TURNS` and
`CHAT_MAX_PRIOR_TURN_CHARS` map to `models.reasoning.chatMaxTurns` and
`chatMaxPriorTurnChars`; unset renders neither variable, so the pod keeps the
application defaults (10 and 60000; 4000 before the [default change](#default-change-earlier-messages)). `CHAT_FOLLOWUP_ANCHOR_ENABLED` maps to
`models.reasoning.followupAnchorEnabled` and renders only when set; unset keeps
the application default, on since the [default changes](#default-changes-1274). The
[site tunable](#site-tunables) `CHAT_FOLLOWUP_TOPIC_ENABLED` (`true`/`false`, unset: off)
makes that anchor the latest earlier message that says what it is about, so a chat keeps its
topic past two short follow-ups in a row ([rules](agent.md#follow-up-topic)); going back:
remove the line and re-run `airgap:deploy`. Its effect on answers is not measured, and the
site night asks single questions, so no arm of it can show the key. The site tunable
`CHAT_COMPACT_AT_TOKENS` (32000 to 1000000, unset: off) replaces both history caps: a chat is
kept whole until an answer's prompt, without the text of its live reads, reaches that size, then its older part becomes a summary
the model writes ([chat auto-compact](agent.md#chat-auto-compact)). For a 262,144-token window
and the default reserves, 235000 fits; `airgap:validate` names the highest value that does. With a
[models file](#models-file) each model has its own value there, `compact_at`. Raise
`REQUEST_DEADLINE_S` only if the summary often fails: it is also the summary's own time limit. A
summary keeps its request slot for up to that long after the answer; with `REQUEST_MAX_CONCURRENT`
set, other questions queue meanwhile and then get a 503. The
[site tunable](#site-tunables) `PROMPT_ORDER` (`retrieval`, `stable_cache` or `chat_first`, unset:
`retrieval`) places the question after the excerpts when set to `stable_cache`
([prompt assembly](agent.md#4-prompt-assembly-and-budgets)); no row field of the site night
shows it either, so compare two paired answer evaluations before keeping it. `chat_first` is for
long chats and has [its own paragraph](#prompt-order-chat-first). Site ablation
arms: [docs/eval.md](eval.md#at-a-site). The retrieval depth
inputs `ANSWER_HIT_LIMIT` (hits per answer and chat
retrieval; `/v1/search` keeps its caller's limit) and
`RETRIEVE_MAX_CHUNKS_PER_DOC` (chunks kept per manual, `/v1/search` included)
map to `models.reasoning.answerHitLimit` and `retrieveMaxChunksPerDoc`; unset
renders neither, so the pod keeps the defaults, 16 and 5 since the [default changes](#default-changes-1274) (8 and 3 before). `ANSWER_CODING_MODE_ENABLED`
maps to `models.reasoning.codingModeEnabled` and renders only when set;
unset keeps the pod's on default, and `ANSWER_CODING_MODE_ENABLED=false` in
`airgap.env` is the one-line per-site revert of the coding prompts and the
coding route to the complex path (the `coding-off` arm). It does not revert the
coding-mode code-fence tags (`c`, `metalc`, `asm`, `hlasm`, `assembler`, `clist` kept
as `script`), which apply to every answer. `ANSWER_SPL_MODE_ENABLED`
maps to `models.reasoning.splModeEnabled` and renders only when set; unset
keeps the pod's off default, and `ANSWER_SPL_MODE_ENABLED=true` in `airgap.env`
enables SPL mode (taking precedence over coding mode when both match; the `spl`
code-fence tag applies to every answer regardless of the setting). `ANSWER_SELECT_ENABLED` and
`ANSWER_EXPAND_ENABLED` map to `models.reasoning.answerSelectEnabled` and
`answerExpandEnabled` and render only when set; unset keeps the pod's on default
([default changes](#default-changes-1368)). `CHAT_IMAGES_ENABLED` maps to
`models.reasoning.chatImagesEnabled` and renders only when set; unset keeps the pod's off
default and the Open WebUI render's images off ([pasted images](#owui-chat-images)). When qualifying pronoun-only
chat follow-ups, require a grounded answer with the anchoring default.
The local gateway's authenticated `/tokenize` passthrough enforces the per-leg
key's model allowlist. Use `probe_gateway.py --require-tokenizer --stream
--require-reasoning` and the [strict local check](local-real-corpus.md#4-verify-and-retain-the-complete-live-stack)
for local full-stack acceptance. Platform-owned gateways may instead support
the documented estimator fallback; that is not exact prompt-budget evidence.

<a id="prompt-order-chat-first"></a>
**Answers in long chats that begin sooner: `PROMPT_ORDER=chat_first`** (off by default, proposed
2026-12-24). The instructions for one kind of question (code, SPL, a live read) stand at the very
beginning of the prompt. When the next question is of another kind the beginning changes, and the
model server reads the whole chat again before it writes the first word. With `chat_first` these
instructions open the last message instead, and the beginning stays the same
([what is sent](agent.md#chat-first)).

- **What it needs.** A model server that keeps the beginnings of prompts and has room to keep a long
  chat until the next question (vLLM calls it prefix caching and does it by default), and a gateway
  that sends every question of a chat to the same replica of the model. Ask the platform team about
  both. Without them nothing breaks and nothing gets faster.
- **Only long chats gain.** Set `CHAT_COMPACT_AT_TOKENS` as well. Without it only the last 10
  messages are sent, the oldest drops out with every question, and almost everything is read again
  in any order. Single questions and `/v1/answer` gain nothing.
- **Answers were not compared yet.** A model can keep less strictly to an instruction in a message
  than to one in the system text. Before you keep the value, ask the same questions in the same long
  chats with both orders and read the answers: are the manual pages cited, is what the pages do not
  confirm marked `VERIFY`, is the answer in the language of the question? The answer evaluation's
  [`--sessions`](eval.md#answer-eval) asks prepared chats of up to 131,072 characters each.
- **To see whether it is faster:** in a long chat, ask one kind of question and then another, with
  and without the value, and compare `ttft_ms` of the `answer` call in the
  [turn record](agent.md#turn-record).
- **To go back:** take the line out and run `airgap:deploy`. Nothing is stored in this order, so open
  chats go on.

The pipeline's final banner reports only the stages it executed. Dry runs say
live acceptance **NOT RUN**; a skipped ingest stays **NOT RUN**. Successful
smoke stages do not certify grounded answers, chat follow-ups or an exact
production release. Complete the applicable live-stack acceptance separately.

<a id="adfs-claims-check"></a>
## AD FS claims check (bastion, before any Open WebUI deploy)

`scripts/openwebui/adfs_claims_check.py` proves, from the air-gapped bastion, that the AD FS
client for Open WebUI issues the claims the chart reads. It is stdlib-only (`python3 -I`),
talks only to the AD FS host, and checks `iss`, `aud`, `nonce`, `exp` and the claim
expectations. It prints claim **names**, the roles claim's JSON type and value **count**, the ID
token size in bytes, yes/no answers and, in role-list mode, the **configured** roles that
matched. It never prints tokens, the secret, other claim values or identity, and
every failure is one fixed line with a distinct exit code (2 usage, 3 TLS, 4 network, 5 callback, 6 token, 7 ID
token, 8 claims, 10 access token). The ID token signature is **not** verified; this is a diagnostic only.

Claim names are flags with the chart defaults: `--email-claim` (`email`), `--username-claim`
(`name`), `--group-claim` (`groups`) and `--roles-claim` (`roles`). When a configured claim is
absent, the script names the closest claim name the token carries (a rule form may emit its rule
names or URIs as claim types). It always ends with the `OPENWEBUI_OIDC_*` lines for
`airgap.env` that match what it found, with any value holding a backslash single-quoted.

```sh
python3 -I scripts/openwebui/adfs_claims_check.py \
  --issuer https://<adfs-host>/adfs --client-id <client-id> \
  --client-secret-file <file> --ca-bundle <ca.pem> \
  --roles-claim roles --email-claim upn --username-claim name \
  --baseline-role signed-in
```

Flags also read `ADFS_ISSUER`, `ADFS_CLIENT_ID`, `ADFS_CLIENT_SECRET_FILE`, `ADFS_CA_BUNDLE`,
`ADFS_ROLES_CLAIM`, `ADFS_GROUP_CLAIM`, `ADFS_EMAIL_CLAIM`, `ADFS_USERNAME_CLAIM`,
`ADFS_BASELINE_ROLE`, `ADFS_ALLOWED_ROLES`, `ADFS_ADMIN_ROLES`,
`ADFS_SCOPES` (default `openid profile email allatclaims`), `ADFS_CALLBACK_PORT` (8400), `ADFS_REDIRECT_URI` and `ADFS_TOTAL_TIMEOUT` (300).
The secret is never an argument: without `--client-secret-file` it is prompted for. The
script prints an authorize URL; open it in a browser that can reach AD FS and the bastion's
loopback (for example through an SSH port forward of the callback port), sign in, and the
script listens once on `http://127.0.0.1:<port>/callback` (180 s). Run it with a test account
in a role group (expect exit 0), then with `--expect-baseline-only` and an account in no role
group (the baseline must be the only value). `--decode-only <file>` analyses a saved ID token
offline with the same output rules.

**Role-list mode** ([LDAP-attribute-only rule form](#adfs-ldap-only-rule-form)). Pass the role
lists as configured; they are checked like validate and the chart check them:

```sh
python3 -I scripts/openwebui/adfs_claims_check.py --paste \
  --redirect-uri https://<openwebui-host>/oauth/oidc/callback \
  --issuer https://<adfs-host>/adfs --client-id <client-id> \
  --client-secret-file <file> --ca-bundle <ca.pem> \
  --email-claim upn --username-claim name --group-claim groups --roles-claim groups \
  --allowed-roles 'DOMAIN\docs-users' --admin-roles 'DOMAIN\docs-admins'
```

It reports whether the claim is a list or a string (split on `,`), which configured roles
matched, and the predicted Open WebUI v0.13.4 outcome: `admin`, `user` or refused (a redirect
to `/auth?error=...` with no session cookie). Run it
with a docs-group account (expect exit 0), then with `--expect-refused` and an account in
neither docs group: it passes only if the claim is present and the prediction is a refusal.
It fails when a configured role differs from a claim value only by letter case, a domain
prefix or a removed backslash, or when the configured names are bare and the token's are
domain-qualified (or the reverse); it names only the configured role. It warns on bare
configured names, and when a bare name occurs in the token under more than one domain prefix
(the count only). It warns when the ID token is above 8000 bytes (see "Token size" above).

**Paste mode (the default recommendation when the localhost redirect is not registered).**
It needs only the real redirect URI and works before Open WebUI exists:

```sh
python3 -I scripts/openwebui/adfs_claims_check.py --paste \
  --redirect-uri https://<openwebui-host>/oauth/oidc/callback  # plus the flags above
```

It prints the authorize URL and starts no listener. Sign in; AD FS then redirects to the
not-yet-deployed host and the router shows an error page. That is expected: copy the full
address from the address bar (it holds `?code=...&state=...`) and paste it at the hidden
prompt. Paste immediately: the code expires in minutes, and the whole run is bounded by
`--total-timeout` (300 s). The script requires the scheme, host and path to equal
`--redirect-uri`, checks the state, exchanges with the same URI, and never echoes the pasted
URL or code.

**Listener mode.** Without `--paste` the script sends `http://localhost:8400/callback`.
Register that second redirect URI on the **test** client only, next to
`https://<host>/oauth/oidc/callback`, and remove it when the check is done; the production
client keeps only the HTTPS callback.

**Access-token mode (team tools).** `--access-token` runs the same flow
(or `--decode-only` on a saved access token) and reports on the **access token** in the token
response: the token Open WebUI forwards to the team-tool gateways, never the ID token. AD FS
issues it for `urn:microsoft:userinfo` when the client requests no other resource, and every
gateway refuses that token. Run it before any gateway work at the site:

```sh
python3 -I scripts/openwebui/adfs_claims_check.py --paste --access-token \
  --redirect-uri https://<openwebui-host>/oauth/oidc/callback \
  --issuer https://<adfs-host>/adfs --client-id <client-id> \
  --client-secret-file <file> --ca-bundle <ca.pem> \
  --group-claim groups --team-group 'DOMAIN\team-group' [--gateway-audience <gateway-aud>]
```

It prints claim names, the JWT `alg` and whether it has a key id, the `aud` count with yes/no
for `urn:microsoft:userinfo` and for the client ID, which of the discovery `access_token_issuer`
or `issuer` (or `--expect-iss`) the token's `iss` equals (set the gateway issuer to that one;
AD FS access tokens usually carry `.../adfs/services/trust`), whether `sub` is present, the lifetime in seconds, whether
a refresh token was issued, and the group claim's type, count and form. Token values (`aud`,
`iss`, `sub`, groups) are never printed; only the **configured** team group and gateway
audiences are named, with present/absent. It then prints one fixed line,
`access token verdict: <code>`, most severe first, and exits 0 for `ok` and 10 otherwise:

| Verdict | Meaning |
|---|---|
| `absent` | the token response carries no access token |
| `opaque` | not a JWT; no gateway can verify it |
| `too_large` | above the gateways' 32 KiB token limit (many groups) |
| `userinfo_audience` | issued for `urn:microsoft:userinfo`; every gateway refuses it |
| `unsupported_alg` | not RS256 (the gateway default), or no key id |
| `claims_missing` | no usable `sub`, `iss`, `aud` or `exp`, a non-string `aud` member, or a non-numeric `iat` or `nbf` |
| `issuer_mismatch` | `iss` equals neither discovery issuer field (or `--expect-iss`) |
| `expired` | `exp` is at least 30 s past (the gateways' clock leeway) |
| `not_yet_valid` | `nbf` or `iat` is more than 30 s ahead: clock skew between AD FS and the cluster |
| `no_groups` | the group claim (`--group-claim`, default `groups`) holds no non-empty string |
| `team_group_missing` | `--team-group` is not among the groups (a case or domain near miss is hinted) |
| `gateway_audience_missing` | `aud` names none of the `--gateway-audience` values |
| `issuer_unchecked` | everything else passed, but `--decode-only` had no `--expect-iss` |
| `team_group_unchecked` | everything else passed, but no `--team-group` was given |
| `audience_unchecked` | everything else passed, but no `--gateway-audience` was given |
| `ok` | a gateway configured with this issuer, audience and group can verify it |

`ok` needs every gateway check to have run: a check without its input gives the matching
`*_unchecked` code (exit 10), never `ok`. Time checks follow the gateways' verifier (PyJWT,
the 30 s `leeway_s` default of `tool_auth.GatewayAuthConfig`), in the live flow and offline
alike, with this host's clock standing in for the gateway's: a saved token that has expired
since gives `expired`, so analyse a fresh one.

`audience_unchecked` (exit 10) means the token can serve only as the subject token of a
token exchange, for example when its `aud` is the client ID; extra audiences
on the token need `--gateway-audience` and `ok`. It warns
when the lifetime is under 600 s (Open WebUI refreshes 300 s before expiry) and when no
refresh token is issued. `--team-group` also reads `ADFS_TEAM_GROUP` in this mode
only. The ID-token role flags, `--expect-refused` and `--expect-baseline-only` are refused with
`--access-token`; `--expect-iss` is taken with `--decode-only` only (the live flow compares the
discovery issuer fields). Record the verdict code and counts in the site packet, never the token.

Tests: `tests/test_adfs_claims_check.py` (a fake TLS AD FS, canary leak assertions).

<a id="workspace-isolation-proof"></a>
## Workspace isolation proof (bastion, ADR-0009 §2)

`scripts/devkit/isolation_proof.py` proves the F9 isolation of the production and CI
namespaces. It is standard library only, runs on the bastion as the operator (namespace
admin in both namespaces) and reaches the cluster only through `oc` (`--kubectl` picks
another client). Roles, ServiceAccounts, allowed Secrets and egress classes come from
`deploy/workspace/contract.json`; site values come from a parameter file (`KEY=VALUE`
lines, `--param` overrides): the two templates' parameters plus the runner configuration's
`PULL_SECRET` and `REGISTRY_PATH`, and `RUNNER_TOKEN_SECRET`. Probe pods run
`DEVKIT_REPOSITORY@DEVKIT_DIGEST`.

```sh
python3 -I scripts/devkit/isolation_proof.py \
  --contract deploy/workspace/contract.json --param-file <workspace.params> \
  --runner-config <gate config.toml> --runner-config <wip config.toml> \
  --probe --output <record.json>
```

The JSON record goes with the dated `gap/records/` entry for the proof.

It records:

- each F9 ServiceAccount's `can-i --list` in both namespaces against a fixed, versioned
  baseline in the script (`BASELINE_VERSION`: the Kubernetes and OpenShift self-review,
  discovery and default `system:authenticated` rules, and the `get` on the four OIDC
  issuer discovery URLs that `system:service-account-issuer-discovery` grants every
  ServiceAccount). Any other rule is a violation,
  whichever binding or group granted it; a site whose defaults differ fails closed until
  a reviewed PR changes the baseline;
- a negative matrix asked outright of each F9 ServiceAccount in both namespaces: secret
  read and write, configmap writes, pod create, patch, update, delete, exec, attach,
  port-forward, proxy and ephemeral containers, service proxy, workload creates
  (deployments, statefulsets, jobs, cronjobs, replica and daemon sets, replication
  controllers, DeploymentConfigs), NetworkPolicy writes, `runners.apps.gitlab.com`, token
  requests, impersonation, and Role and RoleBinding writes. The operator's own
  `get secrets` is the positive control;
- every pod's class, and the workspace and manager pods' Secret references, mounted and
  image-pull checked separately: an injected `<serviceaccount>-dockercfg-<suffix>` only as
  the pod's own pull Secret, and GitLab Runner's own labels and per-job pull Secrets
  (`runner-<token>-project-<id>-concurrent-<n>...`, same prefix as the pod, image pull
  only) on runner job pods only; the manager label selector must match no workspace pod
  and no runner `pod_labels`;
- the runner configuration against an allow-list: every key of the file, of each
  `[[runners]]` entry and of `[runners.kubernetes]` (with `pod_security_context`) must be
  listed and hold an allowed value, so `pod_spec` patches, annotations, node
  selectors, `*_overwrite_*` and any unknown key are refused. `volumes` may hold only the
  read-only claim `mfr-runner-inputs` of the contract, and `environment` only its three
  Qdrant paths;
- the egress policies: in the CI namespace exactly the contract's policies, each equal to
  its rendered form, and nothing else; in the production namespace every policy that
  selects the bastion (its contract labels or a live bastion pod's) must be one of its
  contract policies;
- on every egress rule that selects a workspace or manager pod: no empty `to`, no
  `0.0.0.0/0` or `::/0`, no empty `namespaceSelector`, and no ipBlock over the pod or
  Service network. The networks come from `network.config.openshift.io/cluster`; when the
  operator cannot read it, pass them with `--cluster-network CIDR`, or the check stays
  `unchecked` and the result inconclusive;
- the agent ingress policies;
- with `--probe`, TCP and DNS outcomes from probe pods carrying the labels of a live pod
  of each role (for runner jobs without a live job: the role label, the runner
  configuration's `pod_labels` and GitLab Runner's default labels), minus the keys a
  workload controller owns (`pod-template-hash`, `controller-revision-hash`,
  `statefulset.kubernetes.io/pod-name`, `apps.kubernetes.io/pod-index`, `job-name`,
  `controller-uid`, `batch.kubernetes.io/*`). Each probe pod's controller reference
  (`blockOwnerDeletion: false`) is the run's `mfr-proof-owner-<run>` ConfigMap in its
  namespace, so no ReplicaSet, StatefulSet or Job adopts it and then deletes it or the
  real pod; the operator therefore needs configmap create and delete in both namespaces.
  The run is marked by an annotation, never a label on these pods.

  A blocked result counts only for a target the **control** reached: a pod in the production
  namespace, labelled `app: ingest` as the release's own ingest pods, so the release's default
  [Qdrant policy](#qdrant-networkpolicy) admits it. A block says different things by target:
  - **Qdrant and the agent** (`prod_qdrant`, `prod_agent`): the target answers in production and the
    role cannot reach it. It does not say which side refused, because the release's ingress
    policies refuse a CI pod too, and Qdrant's also the bastion.
  - **The listener** (`prod_listener`): the role's own egress policies hold without that help. It is
    a pod the run starts in the production namespace, which accepts and closes connections on the Qdrant and
    agent ports, with a NetworkPolicy of its own that opens it, and no other pod, to every
    source. So no ingress policy, the site's included, can explain a block there. An
    egress rule that names only the Qdrant or agent pods does not show at the listener; the static
    egress check refuses it.
  - **The other classes**: the address answers from production, so the block is the role's egress.

  The operator needs NetworkPolicy create and delete in the production namespace, and its quota
  room for three probe pods. A DNS probe that comes back
  `unresolved` is looked up once more after `DNS_RETRY_DELAY_S` (2 s) and the result is
  marked `retried`; no other outcome is retried. A CIDR wider than one
  address is not probed; give such a class a `--probe-host CLASS=HOST`.

The record holds verbs, resources, object names and outcomes, never a Secret value, token
or env value.

Exit 0 means proven, 1 a violation, 2 a usage or environment error, an inconclusive
result, or a run without `--probe` (verdict `static-only`, never the full proof). Run one
proof at a time: each run first deletes probe objects (`mfr-proof-*` pods and
NetworkPolicies and `mfr-proof-owner-*` ConfigMaps with the annotation `isolation-proof.mainframe-rag.io/run`)
that an earlier run left, and removes its own on every exit, SIGTERM and SIGHUP included;
only a SIGKILL leaves them for the next run, and deleting a leftover owner ConfigMap also
garbage-collects its probe pods and the listener's policy.
Tests: `tests/test_isolation_proof.py` (a stub `oc`, canary leak assertions).

**Kind lane** (`kind-workspace-isolation`, [workflow](../.github/workflows/workspace-isolation.yml),
`scripts/ci/workspace_isolation_kind.sh`, task `local:workspace:isolation-kind`). It runs
the proof with `--probe` against real NetworkPolicies: Kind's default CNI (kindnetd, pinned
kind v0.32.0) enforces them. The lane renders both templates with the pinned `oc process
--local` and applies them, with stand-ins for what the site provides: a real Qdrant with the
vendored chart's labels and an agent HTTP stand-in, behind copies of the chart's default agent and
Qdrant ingress policies (`tests/test_helm_chart_contracts.py` holds them to the chart), registry, GitLab and
LiteLLM listeners at their own /32 addresses outside the cluster, CoreDNS moved to an
`openshift-dns` namespace behind the kube-dns Service, a runner-manager pod and a runner
job pod named and labelled as GitLab Runner makes them. The
UBI Python base from `images.txt` stands in for the dev kit image. The proof must report
`proven`; with `mfr-dev-egress` deleted, and with an extra CI allow policy to the production
namespace on 6333, it must fail on both the static policy check and the live probe (at the listener); restored, it must
report `proven` again. It runs on pull requests that change the proof, the templates, the
contract or the lane, nightly on main, and on dispatch.
A green lane does not prove what only the site can:
- OVN-Kubernetes semantics (post-DNAT matching, cross-node paths, a shared VIP for GitLab
  and the registry);
- OpenShift DNS (the 5353 path) and `restricted-v2` admission;
- the real GitLab Runner Operator, its manager labels, and TLS to the real endpoints.

A stand-in that is down answers "refused", which counts as a reach. Those are proven only
by the recorded site run of `isolation_proof.py --probe` (ADR-0009 §2).
