# Air-gap deployment internals reference

For the person who runs Rosetta at a site without internet: what each command does, which settings exist and what they
cost. The steps of an installation or upgrade stand in [install and operations](install_and_ops.md), the design in
[architecture](architecture.md).

## 1. Pipeline stages

This section describes the commands that change a namespace, prove a release and look for changes by hand. Run them
from the unpacked, verified release; `airgap:deploy` and the like stand for
`sh scripts/tools/run-task.sh airgap:deploy`.

### The pipeline

`airgap:pipeline` runs validate, load, deploy, ingest and smoke, and stops at the first failure. Nothing is rolled
back.

- The ingest runs only with `CORPUS_PVC` set. With `AIRGAP_DRYRUN=1` the pipeline only prints and renders.
- `sh scripts/airgap/pipeline.sh` takes `--skip-load`, `--skip-ingest` and `--dry-run`. **The task does not:** it
  drops them and runs everything.
- After the deploy it asks every configured model for a short answer, from inside an agent pod. A model that reasons
  long may need `GATEWAY_PROBE_MAX_TOKENS` (16, 1 to 4096) higher.
- When the release reads documents in another way than the serving index, the ingest comes before the deploy, and only
  with `INGEST_REINGEST=true` ([steps](install_and_ops.md#upgrade-across-a-rules-change)).

| Line at the end | Meaning |
|---|---|
| `PIPELINE STAGES COMPLETE: deployment, ingest and smoke passed` | done |
| `PIPELINE STAGES COMPLETE: deployment passed; ingest NOT RUN; the smoke's report is above` | without an index nothing is accepted yet |
| `PIPELINE DRY-RUN COMPLETE: rendering passed; live acceptance NOT RUN` | nothing was changed |
| `HELD before the switch` | the new index is ready and waits, as `INGEST_HOLD_BEFORE_SWITCH=true` asks |

`airgap:deploy` alone waits only until the pods are ready. That does not show that a model answers or that a search
finds anything: run `prove.sh` next.

<a id="prove"></a>
### Prove a release: `sh scripts/airgap/prove.sh`

It answers whether the release that you applied is the one that serves. It changes nothing.

| Check | What must hold |
|---|---|
| a. registry images | each image in the registry is the one that was signed |
| b. running images | every pod runs those images, no old agent pod is left, and every part that your settings switch on is Ready with all its pods |
| c. served code | every agent pod holds exactly the files of the signed commit, and runs with the settings of the last deploy |
| d. gateway probe | the models answer from an agent pod |
| e. smoke | a real search finds something, the same agent pods still serve, and every part is still Ready |
| f. sign-in | with Open WebUI on: its pod reaches the identity provider and trusts its certificate |
| g. live tools | with `TOOL_RESEARCH_TOOLS` and its secret set: each agent pod offers all of them, and the worker of the goals too. It waits up to 90 seconds for a source that is late. If not, the line above names that source or what is wrong. It cannot see a [list that changed later](#gateway-list-changed) |

The last line is `PROVED <commit> <release identity> code=<tree hash>` or `NOT PROVED: stopped at <check>`, after the
reason. The lines above it are the receipt: copy them. A check that cannot run fails, for example before the first
ingest.

- **A part that is not Ready** stops it: a decompiler that cannot start, or a z/OS connector [after a refused
  logon](#zos-logon-stop). Correct the cause, or switch the part off and deploy.
- **Login.** The one that ran the deploy: it must start processes in pods and read Secrets.
- **Not proved:** that the last deploy used today's `airgap.env` ([drift.sh](#drift-check) compares that), the content
  of Secrets, and the ingest image beyond the registry.

**Left to a person**, each with its command:

  - Unexpected workloads: `oc -n "$NAMESPACE" get deployments,statefulsets,daemonsets,jobs,cronjobs -o name`, against the workloads this release renders.
  - The Open WebUI pod identity: before the deploy and again after it, `oc -n "$NAMESPACE" get pods -l app=rag-openwebui -o jsonpath='{range .items[*]}{.metadata.name} {.metadata.uid}{"\n"}{end}'`.
  - Sign-in: in a browser with an account of an allowed group, at the Open WebUI Route (no command).
  - A saved chat: in the same browser session (no command).
  - A rating: in the same browser session (no command).
  - The eval session: the commands of [the site eval](eval.md#at-a-site).

<a id="one-command"></a>
### One command for a change: `sh scripts/airgap/apply.sh`

It brings an installed namespace to its settings: validate, show, ask, deploy, prove, record. For a new release run
`airgap:load` first. It does not serve for a first installation or for a release that needs a new index.

| Call | What it does |
|---|---|
| `apply.sh --show` | shows what would change; changes nothing |
| `apply.sh` | the same, then asks for the name of the namespace |
| `apply.sh --confirm <revision>` | no question, for exactly the settings revision that `--show` named |

- **It shows** what this deploy adds (`+`), removes (`-`) and changes (`~`), what the cluster says to it, and what was
  changed by hand since the last deploy. Values of Secrets are never shown.
- **Settings come from the file only.** A key that the shell exports is refused (`E_SETTINGS_SHELL`), except the six
  that [settings in git](#settings-folder) may not hold; so are settings in git that are not committed. The revision
  is the commit that last changed the folder, or a hash of your `airgap.env`.
- **It records** its last try and last proof: `oc get configmap rosetta-change-record -o yaml`. After a run that
  failed or was cut off, run it again.
- **To go back,** `git revert` the settings, or put back your copy of `airgap.env`, and run it again. Files outside
  the settings project keep their new content. For an earlier release follow [going
  back](install_and_ops.md#going-back).
- **It loads no image and never starts an ingest.** For a new release run `airgap:load` in the new folder first. When
  the release needs the index built again, use `airgap:pipeline` in its place.

<a id="change-lock"></a>
**One change at a time.** Every command that changes the release or the index takes the ConfigMap
`rosetta-change-lock`. A second one stops with `E_CHANGE_RUNNING` and says who holds it. If that command was killed,
the message holds the line that removes the lock. While an ingest Job runs, others stop with `E_INGEST_RUNNING`. `oc`
and `qdrant_keys.sh` are not held back. The login needs get, create, patch and delete on ConfigMaps.

<a id="drift-check"></a>
### Has somebody changed something: `sh scripts/airgap/drift.sh`

It compares the cluster with the last deploy, that deploy with your settings, and the index with this release. It
repairs nothing. Like `apply.sh` it refuses a key that the shell exports: after `export NAMESPACE=...` run
`env -u NAMESPACE sh scripts/airgap/drift.sh`.

| Exit code | Last line | Meaning |
|---|---|---|
| 0 | `NO DRIFT ...` | everything was read and nothing differs |
| 1 | `DRIFT ...` | each difference has its own line above |
| 2 | `NOT COMPARED: stopped at ...` | something could not be read, or a change is running |

It does not see what somebody only added, such as a variable, nor what the pods really run: `prove.sh` does, for the
agent. It needs a login that lasts, can read Secrets and can pull images. To run it every night from cron:

```sh
15 5 * * * cd <workspace> && AIRGAP_ENV=<settings>/airgap.env KUBECONFIG=<file> SNEAKERNET_TRUSTED_PUB=<file> sh scripts/airgap/drift.sh > <log> 2>&1
```

Add `SKOPEO_ARGS` and `KC` where you use them. Nobody is told: look at the last line and the date of that log.

<a id="automatic-deploy"></a>
### Automatic deploy to a development namespace: `auto_deploy.sh`

A timer on the bastion can deploy settings as soon as they are merged. It is off until you set both marks:

1. on the bastion: `AUTO_DEPLOY_NAMESPACE=<namespace>`;
2. in git beside `airgap.env`: a file `auto-deploy` with `namespace=<the same>` and
   `merging=<how merging into main is restricted, who checked it, when>`.

Never name the namespace your users work in; no script can check that. Whoever can merge there changes the namespace
([settings in git](#settings-folder)).

- It deploys only the release that a person's `apply.sh` proved there last, so the first run is a person's. It never
  builds an index, and a merged change of a Qdrant setting stops it.
- Every file that a key names must be committed in the settings folder (`E_AUTO_FILES`).
- After one failure it does nothing more (`E_AUTO_STOPPED`) until a person's `apply.sh` ends with a proof.
- `last-auto` in `rosetta-change-record` has the time and result of its last look. If it is old, read the timer's log.
- To switch it off, stop the timer or remove a mark.

A systemd example; `KUBECONFIG` is a login that lasts, for that namespace only:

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

## 2. Environment precedence

This section tells where a setting takes its value from, how to write and check the settings file, and what the keys
for times, limits and answer length do.

**The first of these that has a value wins:**

1. the shell: `export KEY=value`, or `KEY=value` after a task name;
2. the settings file: the one that `AIRGAP_ENV` names, else `airgap.env` in the workspace;
3. the [preset](#settings-preset) that `SETTINGS_PRESET` names;
4. the shipped default.

An empty value counts as not set. `airgap.env.example` lists the keys with their defaults. A relative `AIRGAP_ENV`
starts at the workspace, and a file that cannot be read stops the command.

<a id="settings-file"></a>
### The settings file

The file holds one `KEY=value` on a line, comments and blank lines. It is read as data: nothing in it runs, and
`$NAME`, `~` or a command in it is not replaced. A line that is something else stops every command, and the message
says how to write it.

| Write | For |
|---|---|
| `KEY=value` or `export KEY=value` | a value without blanks, quotes, `$`, `\`, `~` at the start, or any of `; & \| < > ( )` |
| `KEY='value'` | everything else, such as `'DOMAIN\group'`; it may hold line ends (`QDRANT_PEER_URLS`) |
| `KEY="value"` | the same; `\$`, `\"`, `\\` and an escaped backquote stand for the character |

A `#` after a blank starts a comment. Switches take `true` or `false`. Never write a password or key into the file: it
names the Secrets that hold them.

<a id="settings-folder"></a>
### Settings in git

You may keep the settings of a namespace in your own GitLab project, in the folder `gap/config/<namespace>/`:
`airgap.env`, the `models*.yaml`, `limits*.yaml`, `site-map*.yaml` and `systems*.yaml` files it names, and `release`,
a file with one line, the release commit (`sha:` in `MANIFEST.txt`). Run the commands from the release's workspace
with `AIRGAP_ENV` set to the file in a separate checkout.

- If the commit in `release` is not that of the release, validate, load, deploy and ingest stop with
  `E_SETTINGS_RELEASE`. Without the file nothing is compared.
- `KC` (the `oc` or `kubectl` to use), `SKOPEO_ARGS`, `SNEAKERNET_TRUSTED_PUB`, `SNEAKERNET_GAP_TRUSTED_PUB`,
  `AIRGAP_BUNDLE_DIR` and `AIRGAP_ENV` are refused in a file that git tracks. Set them in the shell: whoever may
  change the settings must not choose which programs or signatures count.
- Give the full path for any other file in that project; a relative path starts at the workspace.
- git ignores `*.env` here: add `gap/config/.gitignore` with the line `!*.env`.
- **Who can merge decides what is deployed.** Under **Settings > Repository > Protected branches** allow Maintainers
  to merge and nobody to push. `.gitlab/CODEOWNERS` asks for an approval only if that page has a "Code owner approval"
  switch.

### Check the settings

| Command | What it does |
|---|---|
| `sh scripts/tools/run-task.sh airgap:config -- show` | prints every key with its value and where it comes from: `[default]`, `[set (file)]`, `[set (env)]`. Passwords are hidden |
| `sh scripts/tools/run-task.sh airgap:config -- check` | names unknown keys, wrong values and keys that contradict each other; exits nonzero for an error |
| `sh scripts/tools/run-task.sh airgap:validate` | the same and the cluster; see [what it checks](#what-validate-and-smoke-tell-you) |
| `sh scripts/tools/run-task.sh airgap:dryrun` | renders everything with example values, without a cluster |

To render your own values without changing anything:
`ROUTE_DESTINATION_CA_FILE=charts/rosetta/ci/openwebui-route-ca.pem sh scripts/tools/run-task.sh airgap:pipeline AIRGAP_DRYRUN=1`.

Validate and deploy need a namespace admin only. Where that login may not read a StorageClass, validate says that it
is not verified: ask the platform team.

<a id="unknown-keys"></a>
**A misspelt key stops every command** with `E_UNKNOWN_KEY` and the nearest known names. Any other name that this
release does not know is a notice, or a refusal in a file that git tracks. A retired key with a value is refused with
what to do instead. For a file of a newer release use that release's own workspace, or take the line out ([going
back](install_and_ops.md#going-back)).

<a id="no-effect"></a>
**A key that changes nothing** gets one line of validate, deploy and `airgap:config -- check` with the reason, for
example `RERANK_CANDIDATES has no effect on the service: RERANK_ENABLED is off`. Nothing is refused for it. The line
cannot know whether the index holds what a key needs; the log of the ingest says that.

### Requests and times

These keys protect the model server and end what takes too long. They count for each agent pod; three pods run, so the
model server can get three times as much.

| Key | Default, range | Meaning |
|---|---|---|
| `REQUEST_DEADLINE_S` | 270, 0 to 3600 | Seconds for one question. With 0 there is no limit, and an upload that stalls can block others |
| `REQUEST_MAX_CONCURRENT` | 4, 0 to 1000 | Questions answered at once; 0 is no limit. Set twice the number of requests that your model server computes at once |
| `REQUEST_QUEUE_MAX` | 4, 0 to 1000 | Questions that may wait; the next one gets HTTP 503 |
| `REQUEST_QUEUE_WAIT_S` | 30, 0 to 300 | Seconds a question may wait, then HTTP 503 |
| `REQUEST_MAX_BODY_BYTES` | 25165824, 1048576 to 268435456 | Largest request; a larger one gets HTTP 413 |
| `REQUEST_BODY_BUDGET_BYTES` | 134217728, 1048576 to 4294967296 | All open requests together; at least the key above |

<a id="route-timeout"></a>
**`ROUTE_TIMEOUT_S`** (default 300, 1 to 3600) is how long the Open WebUI Route waits for an answer. Every other time
must be shorter; validate refuses a wrong order. For longer answers raise it together with `REQUEST_DEADLINE_S`. With
live tools this takes two deploys: `ROUTE_TIMEOUT_S` first, then, once the check below has passed,
`REQUEST_DEADLINE_S`, `TOOL_RESEARCH_DEADLINE_S` and its stage budget ([times that fit](agent.md#rounds-that-fit)).
Remove the lines to go back.

A router or load balancer before Open WebUI can still cut a long answer. Ask the platform team, or look:

```sh
oc get ingresscontroller default -n openshift-ingress-operator -o jsonpath='{.spec.tuningOptions}'
oc -n <ns> get route rag-openwebui -o jsonpath='{.metadata.annotations}'
```

<a id="long-answer-check"></a>
**Long answer check.** An answer with live tools may take 300 seconds or more only with
`LONG_ANSWER_CHECK_PASSED=true`, your record that this command passed:

```sh
sh scripts/airgap/long_answer_check.sh
```

Run it after the deploy that set `ROUTE_TIMEOUT_S`, from the release's workspace with the same settings, on a machine
that reaches Open WebUI as the users do; a proxy in `https_proxy` is not used. If the machine does not trust your CA,
export `SSL_CERT_FILE=<CA file>`. It holds one connection for 30 seconds longer than `ROUTE_TIMEOUT_S`, without
sign-in, question or cluster login.

| Exit code | Last line | Do this |
|---|---|---|
| 0 | `PASSED` | set the key and deploy |
| 1 | `FAILED`, with the second at which the connection ended | leave the key unset; something in between cuts |
| 2 | `NOT DONE`, with the reason | nothing is known; remove the reason |

The older name `TOOL_RESEARCH_SPLUNK_PACED_CHECK` still counts while the new one is unset.

<a id="agent-shutdown"></a>
**Stopping an agent pod.** A stopped pod finishes its answers first: up to 300 seconds as shipped, the longest allowed
answer and 30 more. A deploy waits for the old pods and says so. The quota needs room for one more pod, or the deploy
fails; with no more room than that, each new pod waits until an old one has ended.

Older releases do not wait. The first deploy over one cuts running answers, so choose a quiet time; after going back
to one repeat its smoke test if it meets an old pod.

### The model and its answers

With a [models file](#models-file) the settings that its table names stand there instead.

| Key | Default, range | Meaning |
|---|---|---|
| `LLM_MAX_MODEL_LEN` | 262144, 512 to 1048576 | Window that the model is served with, in tokens |
| `LLM_RESERVED_OUTPUT_TOKENS` | 2560, 128 to 65536 | Room for the answer |
| `LLM_THINKING_RESERVE_TOKENS_SIMPLE`, `LLM_THINKING_RESERVE_TOKENS_COMPLEX` | 8192, 0 to 65536 | Room for the model's reasoning before the answer |
| `LLM_REASONING_EFFORTS` | `low,medium,xhigh` | Efforts that the served model accepts, lowest first |
| `LLM_REASONING_EFFORT_SIMPLE`, `LLM_REASONING_EFFORT_COMPLEX` | `medium` | One of that list: the effort at level Medium, for questions that the agent takes for simple or complex. Low takes the lowest of the list, High the highest |
| `LLM_EFFORT_TRANSPORT` | `top_level` | Where the effort stands in the request: also `chat_template` or `none` |
| `LLM_EXTRA_BODY` | none | A JSON object added to every model request ([rules](agent.md#model-request-arguments)); write it in single quotes |
| `LLM_TOKEN_COUNT_SOURCE` | `auto` | How a [prompt is counted](agent.md#token-count-sources): also `tokenize`, `completion_usage`, `estimate`. If your gateway has no `/tokenize`, `auto` makes one more short call for each answer; `tokenize` avoids it, but then every count is an estimate |
| `LLM_STREAM` | `false` | `true`: an empty or broken answer is asked for once more, and the time to the first token is measured |
| `CHAT_MAX_TURNS` | 10, 1 to 200 | Earlier messages sent with a question; [how much of each](#default-change-earlier-messages) |
| `CHAT_IMAGE_MAX_COUNT`, `CHAT_IMAGE_MAX_BYTES`, `CHAT_IMAGE_MAX_PIXELS` | 3, 5242880, 4194304 | Pasted images: number in a message, bytes and pixels of each. In Open WebUI only lower values have an effect |
| `EMBED_MAX_INPUT_CHARS` | no limit; 1000 to 1000000 | Longest text the embedding model takes. After a change run `airgap:deploy`, then `airgap:ingest`: both refuse longer text |

<a id="window-reserves"></a>
**A window that its reserves fill.** A question gets `LLM_MAX_MODEL_LEN` less the answer room, the reasoning room and
128 tokens. With fewer than 400 tokens left no question can be answered, and validate, deploy and the agent refuse the
settings. Below 7,000 there is a notice: answers then rest on few passages. Set the served window, or lower the
reserves.

<a id="answer-cut-off-by-length"></a>
**Answers cut off by length.** An answer that ends with `generation_incomplete` and `finish_reason: length` used up
its room; reasoning counts too. Raise `LLM_RESERVED_OUTPUT_TOKENS`, which takes the room from the prompt, or set
`LLM_ANSWER_OUTPUT_CEILING`, which lets an answer use the window that the prompt leaves ([output
ceiling](agent.md#answer-output-ceiling)). A longer answer also takes longer. `LLM_LENGTH_RETRY_ENABLED=true` asks
once more at the lowest effort when nothing was shown yet.

When the agent's log says `completion usage count failed` with `ReadTimeout`, counting large prompts is too slow:
`LLM_LARGE_PROMPT_BUDGET_ENABLED=true` sends those that surely fit without counting ([large
prompts](agent.md#large-prompt-budget)). For `vLLM /tokenize failed` set `LLM_TOKEN_COUNT_SOURCE=completion_usage` as
well.

## 3. Render pipeline

This section tells what `airgap:deploy` changes in the namespace, and how to run the network policies, the feedback
service and your own Qdrant keys. [Open WebUI](#docs-front-end), [Splunk](#splunk-gateway-deploy) and
[GitLab](#gitlab-gateway-deploy) have sections of their own.

### What a deploy does

1. It reads every image back from the registry and checks the settings, the Secrets, the volume sizes, the index and
   who owns each object. All of this comes before the first change; a refusal says what to do.
2. It upgrades Qdrant, then the application (Helm release `mainframe-rag`), from the charts in the release and without
   internet.
3. It waits for each workload and checks that the pods run the images of this release.
4. It installs the documentation model and the prompts in Open WebUI and loads the dashboard. A dashboard that could
   not be loaded is only a warning: run `sh scripts/airgap/dashboard.sh`.

A deploy never starts an ingest and never changes the corpus claim or `ingest-work`. The files it writes to `dist/`,
such as `dist/rosetta-release-values.yaml`, are for reading: change `airgap.env` instead.

<a id="argo-cd"></a>
**Argo CD is not used.** A deployment goes through [`apply.sh`](#one-command) or `airgap:deploy`, with Helm;
[ADR-0016](adr/0016-argo-cd-pinned-to-signed-release.md) records why.

| Workload | Longest wait in seconds |
|---|---|
| Qdrant | 600 |
| Agent | 300 for each pod, then up to 330 for the answers of old pods |
| OpenObserve, collector, feedback service | 120 each |
| Open WebUI | 660, and the time its old pod needs to end |
| Splunk gateway, GitLab gateway | 330 each |
| z/OS bridge | 180 for each connector |

`deploy.rollout_wait_s` in [limits.yaml](#limits-file) makes every shorter wait longer.

<a id="deploy-again"></a>
**A deploy after a failed one (proposed 2026-12-26).** After a failed image pull or start Kubernetes tries a pod again
only after up to 5 minutes, longer than most of these waits. Once Qdrant is ready, the deploy deletes and names each
such pod of this release; a new one starts at once. It never deletes a pod that answers, of Qdrant or of another
release, nor a z/OS connector that may have sent its password: a new pod would send it again. Correct the cause and
restart it yourself.

### Objects in the namespace

- **Foreign objects.** A deploy takes over an object only when no other release or tool owns it. Otherwise it refuses
  and names the object. If you undo an application release with Helm by hand, use `--server-side=false`, or the next
  deploy can stop on a conflict.
- **A feature that you switch off** loses its objects with the next deploy. Data claims stay until you delete them:
  OpenObserve, feedback, Open WebUI and the site evaluation.
- **No Route reaches the agent.** Only Open WebUI has one. A deploy refuses while another Route leads to the agent,
  Qdrant or the feedback service, and when it may not list Routes. It removes the `rag-agent` Route of old releases
  ([steps](install_and_ops.md#442-upgrading-from-a-release-with-the-agent-route)).
- **Metrics.** `METRICS_ENABLED=true` (default `false`) opens `GET /metrics` on the agent and creates ServiceMonitors
  for the platform's monitoring. A namespace admin seldom has the right to: the deploy then stops with `Forbidden`,
  until you get it or set `SERVICEMONITOR_ENABLED=false`. There are none while the agent may read z/OS, Splunk or
  GitLab.
- **Release name.** `QDRANT_RELEASE` (default `qdrant`) also names the key Secret (`<release>-apikey`) and the Qdrant
  service. The name must contain `qdrant`, or the agent does not find them. Do not change it in a namespace that has
  data.

### Secrets that a deploy expects

You create these Secrets; `airgap.env` holds only their names. A deploy checks that each key exists and never prints
it. With tracing on it also needs `openobserve-credentials`, with Open WebUI the Secret named by `OPENWEBUI_SECRET`
([steps](install_and_ops.md#43-configure-environment--pre-flight-validation)).

| Setting | Keys in the Secret or ConfigMap |
|---|---|
| `GATEWAY_API_KEY_SECRET` | Agent: `llm-api-key`, `embed-api-key`, `rerank-api-key`. Ingest: `embed-api-key`, `context-llm-api-key`. All of them, also for a model that you do not use |
| `GATEWAY_API_KEY_SECRET_KEY` | One key name for all of them instead, for a gateway with one key |
| `PULL_SECRET` | `.dockerconfigjson`; leave it unset when the namespace may pull without one |
| `GATEWAY_CA_CONFIGMAP` | `ca-bundle.crt`: every CA that the pods need, for it replaces the usual list |

<a id="agent-networkpolicy"></a>
### Network policy of the agent

`rag-agent-ingress` decides who may call the agent. It is on by default; `AGENT_NETWORK_POLICY=false` turns it off,
also the policy of Qdrant and the rule that only this namespace reaches OpenObserve. It is refused while the feedback
service is on or the agent may read z/OS, Splunk or GitLab.

- Port 8080 is open to the pods of this namespace and to the namespaces in `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES`
  (names with commas, no blanks), for example for an MCP server elsewhere. It must be empty while the agent may read
  z/OS, Splunk or GitLab.
- The platform's monitoring may call it too, while `METRICS_ENABLED=true` and the agent may not read z/OS, Splunk or
  GitLab.
- Port 8443 is open to Open WebUI only, while users bring their own model keys.

The cluster's network must enforce policies, and a broader policy of the site opens what this one closes: test a call
from another namespace. If your site denies outgoing traffic by default, allow the pods DNS, Qdrant, OpenObserve, the
model gateway, the feedback service and, for Open WebUI, the sign-in server.

<a id="qdrant-networkpolicy"></a>
### Network policy of Qdrant

`rag-qdrant-ingress` follows the same switch, `AGENT_NETWORK_POLICY`.

| Port | Open to |
|---|---|
| 6333 REST, 6334 gRPC | pods of this namespace with the label `app: rag-agent`, `ingest` or `generations`, and `rag-site-eval` while `SITE_EVAL_ENABLED` is on |
| 6333, 6335 | the other Qdrant pods, for copies between them |

`oc port-forward` and `oc exec` still work. **A maintenance pod you create by hand** needs `app: ingest` on its pod
template; without it the connection times out and Qdrant logs nothing. Another client, such as a metrics reader in
another namespace, needs a policy of your own:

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

A label is not a password: whoever may create pods here can take one, so the API keys stay the protection on 6333 and
6334. Port 6335 asks for no key, and the policy is its only protection. Removing the application release while Qdrant
      runs opens all three ports.

<a id="feedback-service"></a>
### Feedback service

It stores questions, answers and ratings so that the team can improve the answers. It is off by default. Set
`FEEDBACK_ENABLED=true` and `FEEDBACK_SECRET` as section 4.4.3 of [install and operations](install_and_ops.md) shows.

- **Token.** The Secret's key `service-token` is shared with the agent. After you replace it, restart both. Until then
  the agent's log has `feedback_record` lines with `"status": 401` and records are lost; answers are not affected.
- **Network.** Only the agent may call it, and with `METRICS_ENABLED=true` also the monitoring and the collector; so
  it needs `AGENT_NETWORK_POLICY=true`. Every call needs the token.
- **Retention.** Records are deleted after `FEEDBACK_RETENTION_DAYS` (180, 1 to 3650), half a minute after each start
  and then once a day. With `METRICS_ENABLED=true` the dashboard shows the hours since the last good run;
  [alerts](observability.md#purge-alerts) are yours to set up.
- **Restarts.** Every deploy of a new release restarts it. Records sent meanwhile are lost, and ratings answer
  `feedback_unavailable`.
- **Switching it off keeps the claim, and nothing deletes old text while it is off.** To end it for good:
  `oc -n "$NAMESPACE" delete pvc rag-feedback-data`. Switched on again, it deletes what is too old at once.
- **Backups** hold questions and answers, but no user names with the ratings. Protect them like the claim and delete
  them within the retention time. [Export and
  import](install_and_ops.md#exporting-and-importing-feedback-records-adr-0005).

<a id="feedback-notice"></a>
**Users are told.** While the service is on, Open WebUI shows a notice: text is saved and read by the project team,
for how long, and that passwords must not be pasted. It comes back for everybody when one of these settings changes.
Text is also [checked for passwords](agent.md#saved-text-screening) before it is stored.

<a id="feedback-live-and-failed"></a>
**`FEEDBACK_LIVE_AND_FAILED_ENABLED=true`** (off by default) also keeps answers that used z/OS, Splunk or GitLab, and
questions that ended in an error ([what is stored](agent.md#live-and-failed-turns)), for at most 90 days. These
answers can quote live system data. Check first who can read the store:
`oc adm policy who-can create pods/exec -n "$NAMESPACE"`. An older release treats these records as ordinary ones, also
in an export; before you go back to one, set `FEEDBACK_RETENTION_DAYS` to 90 or less.

<a id="feedback-replay"></a>
**`FEEDBACK_REPLAY_ENABLED=true`** (off by default) also keeps the earlier messages of the chat and which excerpts the
model was given, so that `replay_rated.sh` can [ask badly rated questions
again](install_and_ops.md#replay-rated-answers) after a change. It costs up to 64,000 characters for each answer. A
chat is kept only when all its earlier answers are Rosetta's own and used no z/OS, Splunk or GitLab, and when it began
after the key was set. Run the command at a quiet time: it starts a second agent process and uses the agent's model
key.

To go back, remove the line. Chats already kept are deleted together with their answers.

### Qdrant keys

Qdrant has two keys in the Secret `<release>-apikey`: `api-key` may change data and is used by the ingest only;
`read-only-api-key` is what the agent uses. By default the chart makes both and keeps them.

**New keys,** whoever made the old ones: in a maintenance window run
`sh scripts/airgap/qdrant_keys.sh rotate --confirm <release>-apikey`, then the steps it prints: restart Qdrant,
restart the agent, smoke. Searches fail between the two restarts; the data stays. Then probe an old key: it must get
401.

Never apply the output of `helm template`: without the cluster it makes new keys each time. Never create this Secret
by hand without its third key, `local.yaml`: Qdrant then starts without any password.

<a id="qdrant-operator-secret"></a>
**Your own keys (`QDRANT_OPERATOR_SECRET_ENABLED`, default `false`).** With `true` you own the Secret and the chart
makes no key. Once set, leave it set: it belongs to the namespace. The Secret always holds `api-key`,
`read-only-api-key` and `local.yaml`, so a pod of either form asks for a key.

| You want | Do this |
|---|---|
| A new namespace, or a lost Secret | `sh scripts/airgap/qdrant_keys.sh create`; where Qdrant runs already, the restarts it prints; then set the line in `airgap.env` and deploy |
| To keep the keys of a running namespace | `sh scripts/airgap/qdrant_keys.sh adopt`, set the line, `airgap:validate`, `airgap:deploy`. Qdrant restarts once |
| Another tool to write the Secret | It must keep the name, the three keys and the annotation `helm.sh/resource-policy: keep` |

`airgap:smoke` asks every Qdrant pod without a key and fails with `E_QDRANT_OPEN` when one answers anything but 401,
or none answers. A pod that answered may be open to everybody who reaches it: check the Secret for `local.yaml`, or
run `rotate`, which writes all three keys.

**Going back:** remove the line and deploy; the keys stay. A Secret that `create` made must first be handed to Helm:

```sh
oc -n $NAMESPACE label secret <release>-apikey app.kubernetes.io/managed-by=Helm
oc -n $NAMESPACE annotate secret <release>-apikey meta.helm.sh/release-name=<release> meta.helm.sh/release-namespace=$NAMESPACE
```

Do not use `helm rollback` after new keys: it brings the old ones back. `helm uninstall` in the chart's form deletes
the Secret.

## 4. Signing and provenance

This section says what is in a release bundle, whose signature counts, and what the commands refuse.

### The bundle

A release is one file, `qdrant-pdf-rag-<sha>.tar`. Check its checksum before you unpack it; `bootstrap.sh` then checks
the signature and every file. It holds the source of one commit with its history (`repo.bundle`), the images, the
charts, `bootstrap.sh`, the task runner, the [reference docs](#reference-docs), the licence texts, `sbom.json` and
these records:

| File | Holds |
|---|---|
| `SHA256SUMS`, `SHA256SUMS.sig` | the checksum of every file, one `<64 hex digits>  <name>` on a line, and the signature over that list |
| `sneakernet-signing.pub` | the key that signed; compare it with your own copy |
| `MANIFEST.txt` | `key: value` lines: `sha` (the commit), `origin` (`upstream` or `gap`), `signed`, `image_format`, and for each image its name, `*_digest` and `*_config_digest` |
| `PACKING_RECORD.txt` | what was packed, and the fingerprint of the key |

The digest in an image's name and its `*_digest` can differ; that is no error
([why](#image-identity-across-archive-and-registry-formats)). `airgap:pack` builds nothing: it fetches the images that
CI built for the checked-out `main` commit.

<a id="lean-transfer"></a>
### Transfer with a scanner that stops single files

Unpack the tarball before the transfer and carry its files as one folder; `bootstrap.sh` checks each one there. No file of
a bundle is a `.zip`.

- **Six files may stay behind** when an earlier release put the image into your registry: `qdrant-image.tar`,
  `openobserve-image.tar`, `otelcol-image.tar`, `openwebui-image.tar`, `openwebui-proxy-image.tar` and `decompiler-image.tar`.
  You set nothing. The last is not even asked for while `DECOMPILER_ENABLED` is `false`.
  `bootstrap.sh` names what is missing, and `airgap:load` pushes nothing before the registry has shown that it holds exactly
  the signed image.
- **The load refuses** when the registry has no such image, or another one, and names every file that has to travel: put them
  into the workspace's `dist/` and load again. The file of an earlier bundle serves too if its checksum is the one in
  `SHA256SUMS`: from this release on the same image is always the same file. Files of bundles packed before it cannot stand in.
- **The proof covers the image's manifest and config**, not the layers that the registry stores: if a pull fails later, put that
  file into `dist/` and load again.
- **Another file is stopped.** It must arrive with its signed checksum, so never edit or replace it. A wrapping that your scanner
  accepts is allowed if the same file comes out again. Otherwise ask for that one file to be let through, by its checksum.
- **Delete what a scanner leaves** of a stopped file: an empty or cut file is refused, a missing one of the six is not.
- **Keep one complete bundle** of each release you may go back to. The [import into GitLab](adr/0009-gap-fork.md) and a
  [release made at your site](runbooks/gap-release.md) need every file.

<a id="bundle-image-format"></a>
### Images and the registry

`airgap:load` copies the images to your registry, reads each one back, and refuses when it is not the packed one. It
prints `==> verified <image>@<digest>`; the deploy uses that digest.

- **The registry** must accept OCI images. Create every [repository](#quay-image-roles) first and let the push login
  write to it.
- **Work folder.** skopeo unpacks to `/var/tmp` and ignores `TMPDIR`. Where that is not writable, name another folder
  with room for the largest image. With your registry's CA and login:
  `SKOPEO_ARGS="--dest-cert-dir /work/registry-ca --dest-authfile /run/mfr-session/private/auth.json --tmpdir /work/tmp"`.
- **On the bastion image** run `. /run/mfr-session/private/env` in every new shell. It has no text editor: write
  `airgap.env` elsewhere and copy it in.
- **A policy file of your own** (`--policy`) must allow the transport `oci-archive`.
- `INSECURE_REGISTRY=true` turns the TLS check of the registry off. Do not use it in production.

### Whose signature counts

A signature proves something only when you hold the public key from another source than the bundle. Keep it as a plain
file outside every workspace and bundle, on the bastion in `/work/anchors/`:

- `SNEAKERNET_TRUSTED_PUB`: the key of the project's releases (`origin: upstream`).
- `SNEAKERNET_GAP_TRUSTED_PUB`: the key of releases packed at your site (`origin: gap`). It must be another key.

Every command compares the bundle's key with yours and checks the signature again. When they differ, keep your key file and
do not use the bundle: never replace the file with a key that came with it. `bootstrap.sh` compares only when you exported
the variable in the shell, so do that first. `signed: ephemeral` in the MANIFEST means a throwaway key:
never carry such a bundle to a site. `signed: true` is only a label.

**For the maintainer.** The private key exists only as the secret `SNEAKERNET_SIGNING_KEY` of the GitHub environment
`release-signing`, with `main` as the only branch and the maintainer as required reviewer. At the level of the
repository a pull request's workflow could read it. Only a run started by hand on `main` signs.

### The workspace must be the release

Load, validate, deploy, ingest and every other command that changes or proves something first check the workspace
itself: the signed MANIFEST is there, the checked-out commit is the one in it, and no file of it was changed. A
refusal names the cause. `git diff HEAD` shows edits; `git update-index --no-assume-unchanged` or `--no-skip-worktree`
clears a flag that hides them. Settings belong in `airgap.env`, which is not checked. `git checkout HEAD -- <file>`
takes an edit back; `bootstrap.sh` from the bundle brings back what is missing in `dist/`.

- **`AIRGAP_UNVERIFIED_CHECKOUT=1`**, with `CI_REHEARSAL=1`, both in the shell, turns this off for development with
  internet. Never use it at a site.
- **Not covered:** a key file that somebody replaced on the bastion, and scripts that lie in a false bundle. So check
  a project release on Windows first ([steps](runbooks/devkit-windows.md)), and a site release with
  `scripts/gap/release.sh verify` from the installed one.

**Gap release stage.** A release packed at your site (`origin: gap`) runs only in a stage that you declare in the
shell: a rehearsal (`GAP_REHEARSAL_INSTALLED_WORKSPACE` and `GAP_REHEARSAL_KUBE_CONTEXT`) or its promotion
(`GAP_PROMOTE_IDENTITY`, the sha256 of its `SHA256SUMS`). A complete deploy keeps the promotion in
`dist/gap-promotion.txt` for that workspace, namespace and registry ([runbook](runbooks/gap-release.md)). Whoever may
write to `/work` could write that file. So give nobody write access there who may not change the live namespace; if
others need it, this exception ends and must be designed anew.

### Bootstrap

`bootstrap.sh` makes the workspace `AIRGAP_WORKSPACE` (default `qdrant-pdf-rag`), and never overwrites an
`airgap.env`. It checks all files in `dist/.bootstrap-staging` before it moves them to `dist/`. If it was killed, the
next run refuses: do not use `dist/`, remove only that folder, and run it again from the complete bundle.

<a id="reference-docs"></a>
### Reference docs

The bundle brings documentation to read without internet: this project's own, and that of the products and libraries
it uses, in the versions it uses. After the bootstrap open `dist/reference-docs/INDEX.md`.
`scripts/airgap/reference-docs.json` lists the sets, and [licensing](licensing.md#reference-docs) their licences.
`airgap:pack` loads them (about 1.4 GB), or reads the archives, each named by its sha256, from the folder in
`AIRGAP_REFDOCS_CACHE`.

<a id="release-archive"></a>
### Release archive

The maintainer keeps the three newest site releases, so that an upgrade from the previous one can be rehearsed. They
are private packages at `ghcr.io/yonatan895/qdrant-pdf-rag-release-archive:<release-sha>`, and
[`release-archive.txt`](../release-archive.txt) is the only record of them.

| Command, after `python3 scripts/release_archive.py` | What it does |
|---|---|
| `verify --bundle DIR --release-sha SHA --trusted-pub PUB` | checks an unpacked bundle against your copy of the key |
| `push` with the same options | the same, then stores it, only as a private package and never over an old one |
| `pull --digest D --out DIR --trusted-pub PUB` | fetches a recorded release and checks it |
| `list [--remote]` | shows the rows and which of them `prune` removes |
| `prune` | keeps the three newest; needs the `delete:packages` right |

**It must stay private.** Push only with the maintainer's own `gh` login; after a run that was killed, delete the
folder `release-archive-*` in `TMPDIR`, which holds that login. Never push it from a workflow with `GITHUB_TOKEN` or
with an `org.opencontainers.image.source` annotation: either links the package to the public repository.
`scripts/tools/install-oras.sh` installs the ORAS tool it needs.

## 5. Sizing and security

Use this section to fit the release into your quota and disks, to set up an ingest run and to remove old index data.
The model servers are not counted here.

### Site sizing keys

Set these keys in `airgap.env`; an unset key keeps the shipped value. CPU is in cores (`2`, `0.5`) or millicores
(`500m`). Memory and disk sizes need a unit: `Ki`, `Mi`, `Gi` or `Ti`. A limit below its request is refused.

| Pod | Pods | Requests: CPU, memory | Limits: CPU, memory | Keys |
|---|---|---|---|---|
| Qdrant | 3 | 4, 16Gi | 8, 32Gi | `QDRANT_CPU_REQUEST`, `QDRANT_MEMORY_REQUEST`, `QDRANT_CPU_LIMIT`, `QDRANT_MEMORY_LIMIT` |
| Agent | 3 | 250m, 512Mi | 2, 2Gi | `AGENT_CPU_REQUEST`, `AGENT_MEMORY_REQUEST`, `AGENT_CPU_LIMIT`, `AGENT_MEMORY_LIMIT` |
| Ingest Job, and the `generations` Job | 1 while it runs | 4, 8Gi | 16, 32Gi | `INGEST_CPU_REQUEST`, `INGEST_MEMORY_REQUEST`, `INGEST_CPU_LIMIT`, `INGEST_MEMORY_LIMIT` |
| Open WebUI, all three containers | 1 | 270m, 576Mi | 1700m, 2304Mi | none |
| OpenObserve | 1 | 100m, 256Mi | 1, 2Gi | `openobserve.memory_limit` in [limits.yaml](#limits-file) |
| Collector `otelcol`, with `METRICS_ENABLED=true` | 1 | 50m, 128Mi | 500m, 256Mi | none |
| Feedback service, when on | 1 | 50m, 64Mi | 250m, 256Mi | none |
| Splunk gateway, when on | 1 | 50m, 128Mi | 500m, 512Mi | `SPLUNK_GATEWAY_CPU_REQUEST`, `SPLUNK_GATEWAY_MEMORY_REQUEST`, `SPLUNK_GATEWAY_CPU_LIMIT`, `SPLUNK_GATEWAY_MEMORY_LIMIT` |
| GitLab gateway, when on | 1 | 50m, 128Mi | 500m, 512Mi | `GITLAB_GATEWAY_CPU_REQUEST`, `GITLAB_GATEWAY_MEMORY_REQUEST`, `GITLAB_GATEWAY_CPU_LIMIT`, `GITLAB_GATEWAY_MEMORY_LIMIT` |
| z/OS bridge, when on | 1 for each connector | 50m, 128Mi | 500m, 512Mi | `ZOS_BRIDGE_CPU_REQUEST`, `ZOS_BRIDGE_MEMORY_REQUEST`, `ZOS_BRIDGE_CPU_LIMIT`, `ZOS_BRIDGE_MEMORY_LIMIT` |
| Decompiler, when on | 1 | 1, 1Gi | 2, 3Gi | `DECOMPILER_CPU_REQUEST`, `DECOMPILER_MEMORY_REQUEST`, `DECOMPILER_CPU_LIMIT`, `DECOMPILER_MEMORY_LIMIT` |
| Tools of the site, when on | 1 | 100m, 256Mi | 2, 1Gi | `SITE_TOOLS_CPU_REQUEST`, `SITE_TOOLS_MEMORY_REQUEST`, `SITE_TOOLS_CPU_LIMIT` |

**Quota.** The quota must hold every pod above plus one more agent pod, because a deploy starts a new agent pod before
it stops an old one: at the shipped sizes the agent needs 8Gi of memory limits and 2Gi of requests. The ingest pod
comes on top while it runs. An agent pod holds about 45 MiB for each open chat with images.

| Volume | Key | Shipped size |
|---|---|---|
| Qdrant data, one for each Qdrant pod | `QDRANT_DATA_SIZE` | 500Gi |
| Qdrant snapshots, one for each Qdrant pod | `QDRANT_SNAPSHOT_SIZE` | 500Gi |
| Working files of the ingest, `ingest-work` | `INGEST_WORK_SIZE` | 100Gi |
| Feedback service | `FEEDBACK_STORAGE_SIZE` | 10Gi |
| Open WebUI | `OPENWEBUI_STORAGE_SIZE` | 10Gi |
| OpenObserve | `openobserve.storage_size` in [limits.yaml](#limits-file) | 10Gi |

All volumes are block storage for one node (RWO) from `STORAGE_CLASS`; Qdrant's snapshots can have their own class
(`SNAPSHOT_STORAGE_CLASS`). NFS can damage a database: a class with `nfs` in its name is refused; for any other ask
what is behind it. A Qdrant size cannot change after the first deploy, and `airgap:deploy` refuses another value: keep
the old value in the file and grow each volume with `oc patch pvc`. `INGEST_WORK_SIZE` counts only when `ingest-work`
is created.

### Qdrant memory and disk

Use these estimates to choose the Qdrant memory limit and the data size. `n` is the number of points one Qdrant pod
holds: all points × replication factor ÷ number of pods.

| Part | Bytes | Held in |
|---|---|---|
| Compressed vectors | n × `DENSE_DIM` × 1, or × 0.5 with [4 bits](#dense-quantization) | memory |
| Search graph | n × 154 | memory |
| Point ids | n × 52 | memory |
| Indexes of the filter fields | 2 × the size of those fields | memory |
| Full vectors | n × `DENSE_DIM` × 4 | disk, read for the final ranking |
| Two word vectors and their index | 1.5 × the stored values | disk |
| Stored text and fields | 1.5 × their size | disk |

Add half again for Qdrant's own records and temporary files, and leave free memory for the disk cache. Read the real
figures from `GET /collections/{name}/memory` of each Qdrant pod (`oc port-forward`, header `api-key`).

<a id="publish-memory"></a>
**During an ingest** a Qdrant pod holds the serving index and the new one: size its memory limit for both. With
[`INGEST_DEFER_OPTIMIZERS`](#deferred-optimizers) on, the word indexes of the new one also stay in memory until the
index build at the end. The second word index alone is estimated at 1.2 to 2.4 GB for a million passages of 100 words,
on each pod.

### Settings of an ingest run

These keys change how fast an ingest runs and what it costs. They count from the next `airgap:ingest`; a deploy is not
needed. To go back, remove the line. Try a value in a test namespace first, and compare the time and the log of two
runs. [ingest](ingest.md) explains each step.

| Key | Default, range | Change it when |
|---|---|---|
| `INGEST_WORKERS` | 4, from 1 | The CPU limit leaves room, or the embedding endpoint is overloaded: fewer |
| `EMBED_REQUEST_STREAMS` | 1, 1 to 16 | The endpoint has room: more. It sees `INGEST_WORKERS` × this many requests at once. Many `embed_wait` lines in the log mean too many |
| `EMBED_REQUEST_MAX_INPUTS` | 16, 1 to 256 | The gateway cuts embedding requests (HTTP 504): lower it |
| `EMBED_REQUEST_MAX_CHARS` | 48000, 1000 to 1000000 | The same |
| `EMBED_TIMEOUT_S` | 60, 10 to 600 | A slow endpoint needs more seconds for one request |
| `QDRANT_INGEST_TIMEOUT_S` | 120, 30 to 600 | A slow Qdrant needs more seconds for one request; also for the `generations` Job |

The next keys speed up the work around the documents: the copy of the serving index before them, the check and the
switch after them. A *seal* is a check value over every stored point; the run computes it to prove that a copy is
complete. A rebuild with `INGEST_REINGEST=true` after a release changed how text is extracted copies nothing, so the
copy keys do not help it.

| Key | Default, values | What it does and what it costs |
|---|---|---|
| <a id="page-workers"></a>`INGEST_SEAL_READERS`, `INGEST_COPY_STREAMS` | 1, 1 to 16 | That many processes read for the seals, or copy the serving index. Each needs memory and CPU in the ingest pod and is one more reader or writer for Qdrant |
| <a id="seal-schema"></a>`INGEST_SEAL_SCHEMA` | 1, 1 or 2 | 2 needs less CPU for a seal, from the second publish on. Before you go back to a release without this key, set 1 and run an ingest that [builds a new index](ingest.md#seal-schema-going-back), or its agent answers 503 |
| <a id="copy-passthrough"></a>`INGEST_COPY_PASSTHROUGH` | `false` | `true` copies points as Qdrant sends them: less CPU in the ingest pod. A line `copy_passthrough` in the log says when it could not |
| <a id="direct-writes"></a>`INGEST_DIRECT_WRITES` | `false` | `true` skips a search through every vector before each write: less CPU, not measured yet. A line `direct_writes` says when it could not |
| <a id="uncompressed-reads"></a>`INGEST_UNCOMPRESSED_READS` | `false` | `true` saves CPU on both sides, not measured yet, but moves about 2.3 times the bytes. Leave it off on a slow network |
| <a id="carry-batch"></a>`INGEST_CARRY_BATCH` | 1, 1 to 256 | Unchanged documents that are recorded with one request. A higher value helps when few of many documents changed |
| <a id="swap-index-wait"></a>`INGEST_SWAP_INDEX_WAIT_S` | 0, 0 to 172800 | Only with `INGEST_DEFER_OPTIMIZERS=false`: seconds to wait before the switch until the new index is ready; then it switches either way. The line `swap_index_wait` says `ready` true or false. Keep it below `ingest.job_deadline_s` |

<a id="deferred-optimizers"></a>
**`INGEST_DEFER_OPTIMIZERS`** (default `true`): Qdrant builds the new index once, after the last write, and so needs
much less memory during an ingest. The run waits for that build, at most two hours (`ingest.index_build_wait_s` in
[limits.yaml](#limits-file)). After `the new generation's indexes were not built in time` nothing that serves has
changed: run the ingest again. Finish such a build before you go back to an earlier release. `false` lets Qdrant build
while the run writes.

<a id="interrupted-copy"></a>
**`INGEST_FINISH_INTERRUPTED_COPY`** (default `true`): after an ingest that died while it copied the serving index,
run the ingest again; it finishes the copy and embeds only what changed. With `false`, or when the log says
`interrupted_copy` with `result: kept`, that run embeds every document. If it stops with
`live target no longer matches the recorded build predecessor`, somebody moved the alias by hand: [remove the
unfinished build](install_and_ops.md#remove-an-unpublished-build), then run again.

<a id="server-side-copy"></a>
**`INGEST_COPY_SERVER_SIDE`** (default `false`): with `true` the Qdrant pods copy the serving index among themselves,
and the run proves the copy on every pod. It needs two or more plain HTTP addresses in `QDRANT_PEER_URLS`, all data on
every pod and at least as many shards as pods, and each pod must reach the others at these addresses: the run asks each
one first, which changes nothing.

Take this and not more `INGEST_COPY_STREAMS`: the pods pass on whole shards with their finished search index, so nothing
is built again, and the run and every pod have less to do. More streams are for pods that cannot copy among themselves.

Otherwise, and when it retires documents, the run copies as usual, and a `server_copy` line gives the reason. With the
reason `fetch` the line before it names the pod, the source and the answer: `500` the pod does not reach the source,
`400` the source refused the key, `403` this Qdrant may not fetch from addresses, an error name: no answer in time.

A copy that has begun and cannot be finished in three attempts stops this ingest and every later one, also without the
key. Then remove the cause and run the ingest again. Or give the copy up: wait until the log of every Qdrant pod shows its
last `snapshots/recover` request answered, take the key out, [remove the unfinished
build](install_and_ops.md#remove-an-unpublished-build) and run the ingest again. Never go back to a release without
this key before one of the two is done.

<a id="drop-old-snapshots"></a>
**`INGEST_DROP_OLD_SNAPSHOTS`** (default `false`): with `true` an ingest takes no snapshot when it switches, and ends by
deleting the data snapshots of every other published index, those made by hand too: copy one that you need off the
cluster first. After a way back that is also the newer index. The indexes stay; they are the way back. Nothing is deleted
unless every Qdrant pod, each named in `QDRANT_PEER_URLS`, answers and serves the new index. The last `old_snapshots` log
line says how many went, and what stopped the rest; the next ingest tries again.

<a id="dense-quantization"></a>
**`DENSE_QUANTIZATION`** (default `scalar_int8`): `turboquant_bits4` halves the compressed vectors in memory. With
made-up questions the search found as much; compare both on real questions in a test namespace first. The next ingest
after a change, also a change back, builds one more full copy of the index (two when a finished build still waits for
its switch), so check the free disk. It embeds nothing when its log has `"action": "carry"` lines without
`"result": "disabled"`.

`generations.sh list` shows the form of each generation. After you point the alias back by hand, set the key to that
generation's form.

<a id="dense-reuse"></a>
**`INGEST_DENSE_REUSE`** (default `fresh`): for a rebuild with `INGEST_REINGEST=true` after a release changed how text
is extracted. `fresh` embeds every passage. `report` does too, and logs how many vectors could have been kept
(`dense_reuse_done`). `reuse` keeps the vector of each unchanged passage if the embedding endpoint reproduces a sample
of 200; otherwise it embeds everything and logs why. A build that is already sealed keeps its vectors when you set
`fresh`: [remove it](install_and_ops.md#remove-an-unpublished-build) and build again.

<a id="ingest-job-replacement"></a>
### How the ingest Job runs

`airgap:ingest` starts one Job, `job/ingest`, follows its log and waits for its end.

- The corpus claim `CORPUS_PVC` is mounted read-only. The claim `ingest-work` holds the record of what is published;
  it is created when absent and never deleted.
- Each worker puts a copy of its PDF on `ingest-work`: allow `INGEST_WORKERS` × the largest PDF. When the volume is
  full, that document fails with `ParseScratchError` and the run publishes nothing: make room or lower
  `INGEST_WORKERS`, then run it again.
- The Job may run 24 hours and is tried twice (`ingest.job_deadline_s` and `ingest.job_retries` in
  [limits.yaml](#limits-file)). `INGEST_TIMEOUT` in seconds ends only the waiting.

| Exit code | Meaning |
|---|---|
| 0 | The ingest is done |
| 1 | The Job failed, was refused or was deleted |
| 124 | The command stopped waiting; the Job may still run |

The task runner turns every failure into 201; `run-task.sh --exit-code` passes the code on.

**A Job that still runs is never replaced silently.** The command stops and prints the start of that Job, its last log
line and the one way to replace it: `sh scripts/airgap/ingest.sh --replace-running --confirm <uid>`. A finished Job is
replaced without a question.

<a id="ingest-quota-refusal"></a>
**When the quota refuses the ingest pod,** the command stops early, deletes the Job, so that it cannot start later
unwatched, and names the `INGEST_*` keys to lower. The figures are in
`oc get events --field-selector involvedObject.kind=Job,involvedObject.name=ingest`.

<a id="generations-job"></a>
### Old index generations

Each ingest that changes something builds a new index generation and keeps the one before it. `generations.sh` lists
what is kept and removes what you name ([rules](ingest.md#retained-generations)).

```sh
sh scripts/airgap/generations.sh list [--keep N] [--format text|json]
# Snapshots of old generations; searches go on:
sh scripts/airgap/generations.sh dispose-snapshots --build-id <uuid>... [--keep N] [--allow-below-keep] [--execute] [--recovery-ref <ticket>]
# A build that was never published; searches go on:
sh scripts/airgap/generations.sh dispose-unpublished --collection <name> [--execute --plan-digest <digest> [--recovery-ref <ticket>]]
# The data of one old generation; an outage, see below:
sh scripts/airgap/generations.sh dispose --build-id <uuid> [--keep N] [--allow-below-keep] [--execute --plan-digest <digest> --recovery-ref <ticket>]
```

Without `--execute` each command only prints its plan, with the `PLAN DIGEST` where one is asked for. The newest old
index is always kept; nothing brings a removed one back. The commands run as Job `generations` with the ingest Job's
sizes, need the claim `ingest-work` and refuse while an ingest runs. `AIRGAP_DRYRUN=1` prints the cluster calls and
starts nothing. The command waits an hour (`generations.wait_s` in [limits.yaml](#limits-file)). Steps: [an
unpublished build](install_and_ops.md#remove-an-unpublished-build), [old
generations](install_and_ops.md#path-4-free-the-storage-of-old-generations).

<a id="data-disposal-launcher"></a>
**`dispose --execute` is a short outage: no search and no answer works while it runs.** Plan it. The command stops the
agent, deletes the data, starts the agent with its old number of pods and waits until they are ready. The stop alone
may take 10 minutes, or longer while answers finish ([agent shutdown](#agent-shutdown)). Every kept generation is read
once in full, so the time grows with the index.

- Run it from the release that the agent runs, with its packed MANIFEST. It refuses any other agent; never install an
  older agent for it.
- Turn the [scheduled site evaluation](#site-eval-disposal) off first; the command refuses while it is on.
- It holds the [change lock](#change-lock) to the end, so no deploy or ingest can start. Do not scale the agent by
  hand meanwhile.
- If it was killed, the agent stays stopped. Remove the lock as its message says, then run the same command again: it
  finishes the disposal and starts the agent.
- If it reports that the Job may still run, the agent stays stopped until that Job has ended or you delete it; then
  run the command again.

### What validate and smoke tell you

- **`airgap:validate`** changes nothing. It checks the settings, the tools, the storage classes, the Secrets and the
  whole rendered release, and refuses what `airgap:deploy` would refuse. Two things only the deploy refuses: an image
  that is not in the registry, and an index that was built in another way (`E_RULES_CHANGED`, `E_EMBEDDING_CHANGED`);
  validate reports the index in a line. Of a model server it asks only the length of its window, so a wrong URL passes
  here and fails later.
- **`airgap:smoke`** works inside an agent pod: health, one real search and, with tracing on, the trace of that
  search. The status `INFRASTRUCTURE READY (Corpus not yet ingested)` means that the search found nothing. It exits 0
  all the same, but after the first ingest that is a failure. It asks for no answer, so check one in the chat
  yourself.
- Smoke waits `TRACE_TIMEOUT` seconds (60) for the trace. With your own collector in `OTEL_EXPORTER_OTLP_ENDPOINT` it
  needs `TRACE_QUERY_URL`, `TRACE_QUERY_USER` and `TRACE_QUERY_PASSWORD`.

<a id="sizing-note"></a>
### Capacity arithmetic

Use this to see whether the index fits its volumes ([sizes](#site-sizing-keys)). [Measured figures and an open
decision](records/2026-10-03-qdrant-capacity-note.md).

- **Every Qdrant pod holds the whole index,** so the volume of one pod is the limit, not the sum of the three. Let `S`
  be the size of one index generation on a pod.
- **Data volume (500Gi).** An ingest builds the new generation beside the serving one, and old ones stay until you
  remove them. The volume must hold `S` for each, at least `2 * S`, and free room for temporary files. Check the free
  space before a rebuild.
- **Snapshot volume (500Gi).** Every ingest that switches leaves a snapshot of the old index, about `S`:
  `retained * S` must fit the 500Gi claim, with `retained` the number you keep. A copy elsewhere frees nothing.
  [`generations.sh list`](#generations-job) shows each with its size, and
  [`INGEST_DROP_OLD_SNAPSHOTS`](#drop-old-snapshots) keeps none.
- **In all,** the shipped volumes take 3120Gi, without the corpus and optional parts.
- **To grow a volume,** its StorageClass needs `allowVolumeExpansion: true`
  ([steps](install_and_ops.md#upgrade-and-recovery-runbook)).

<a id="collection-policy"></a>
### Collection distribution and placement

These keys decide how many copies of the index exist, and so whether searches survive the loss of a Qdrant pod;
[capacity](#sizing-note) says what they need on disk. Set them together, before the first ingest. After a change the
next ingest that builds a new index gives it the new values; one with nothing else to do refuses the old index.

| Key | Shipped | Meaning |
|---|---|---|
| `QDRANT_SHARD_NUMBER` | 6 | Parts of the index. Three pods would do with one; six can spread over up to six pods later |
| `QDRANT_REPLICATION_FACTOR` | 3 | Copies of each part, each on another pod |
| `QDRANT_WRITE_CONSISTENCY_FACTOR` | 2 | Copies that must confirm a write; never more than there are |
| `QDRANT_PEER_URLS` | none | The direct address of every Qdrant pod; `airgap.env.example` shows the form. Validate and ingest refuse to go on without it, except with 1, 1, 1 |

- **One Qdrant pod,** for development, needs the values 1, 1, 1.
- **One pod may fail.** Searches and writes go on with two copies, but no ingest switches to a new index until all
  three are back. The loss of two pods, of shared storage or of the model gateway is not covered.
- **Placement is a hard requirement.** Each Qdrant pod runs on a node of its own or stays `Pending`, and its events
  say why. During node maintenance wait for all copies before the next node. Two nodes can still share one host or
  disk: ask the platform team.
- **One Qdrant release for each namespace.** A second one would mix with the first, because the chart does not tell
  them apart.

**To see where the copies are,** run `verify_placement.py`
([commands](install_and_ops.md#54-qdrant-632-topology-operations-issue-360)). It only reads, and asks each pod
directly. With one Qdrant pod, behind `oc port-forward` and with `QDRANT_API_KEY` set:
`QDRANT_URL=http://127.0.0.1:6333 python3 scripts/verify_placement.py --expect-single-node`.

| `VERDICT:` in the last line | Exit code | Meaning |
|---|---|---|
| `healthy` | 0 | every part has all its copies |
| `non-ha` | 0 | one pod, as `--expect-single-node` said |
| `degraded` | 1, or 0 with `--allow-degraded` | exactly one known pod is gone |
| `recovering`, `unservable`, `unverifiable`, `refused` | 1 | copies are being made; a part is missing; not everything could be read; the single pod is not in order |

Exit code 2 means a wrong call. No result shows that searches work: `airgap:smoke` does that.

<a id="distributed-recovery"></a>
#### Distributed recovery boundary

A Qdrant snapshot holds the part of one pod only, and not the alias that names the serving index. So no snapshot is a
restore point here, also not the safety snapshot that an ingest takes at the switch.

- **To go back,** point the alias to the generation before ([steps](install_and_ops.md#going-back)).
- **When the storage is lost,** build the index anew from the documents. There is no search until it is done.
- **Not proven, so not to be tried on live data:** restoring one pod from a snapshot, a new pod in place of a lost
  one, repairing copies by hand.

<a id="site-qualification"></a>
#### Site qualification procedure (external, not run by CI)

Before the site calls three Qdrant peers highly available, the operator runs these steps on the very bundle and settings that will serve users. Keep the evidence outside git, with the image digests, the chart values, the `QDRANT_*` values and the commit. One FAIL and the claim is not made: do not lower the copies or the
acknowledgements, or put peers on one worker, to pass. Steps 6 to 9 need the site's approval, because they take peers away from a running service.

| Step | Do | It passes when |
|---|---|---|
| 1 Placement | `kubectl get pods -o wide -l app.kubernetes.io/name=qdrant` and `kubectl get nodes -L topology.kubernetes.io/zone,kubernetes.io/hostname`; write down peer, pod, worker and storage | Three workers, each in its own named failure domain (hypervisor, rack, storage array); different host names alone do not show that |
| 2 Storage | Capacity and use of data and snapshots for each peer | Its own RWO block storage, not NFS, with room for one more generation |
| 3 Copies | `scripts/verify_placement.py --production` with `QDRANT_URL` and the three `--peer-url`, for the live alias and for each pair before it goes live | Exit code 0 and `VERDICT: healthy`, with 6 shards, 3 copies and 2 acknowledgements |
| 4 Generations | Ingest into an empty alias, repeat it, restart its Job; then change one document and ingest again | The repeat and the restart change nothing; the update publishes a new generation and keeps the old; all peers have the same counts |
| 5 Exact data | Compare ids, payloads and vectors of all peers; run the retrieval check through the alias | No difference, and retrieval within the accepted baseline |
| 6 Writes | Write marked points with `wait=true`, also while one peer is stopped | Every acknowledged point is on all three peers later |
| 7 Loss | Delete one pod or drain its worker, never its storage; measure when search works again | Within the agreed time (aim: 60 seconds), and `--allow-degraded` says `degraded` |
| 8 Return | Bring it back, then repeat step 5, one search and one ingest | Healthy in the agreed time (aim: 180 seconds for a small corpus), and no difference |
| 9 Maintenance | Move the peers one by one, with step 8 after each | No shard ever has fewer than two active copies |
| 10 Replacement | Optional: a peer with empty storage, and a restore, each with step 5 | Until it passes, the way back is a new ingest, without service meanwhile |
| 11 Report | Topology, storage, times, and what was accepted or waived | A step that was not run is written down as not run |

## 6. Images and pins

This section says which images a release brings, under which names they stand in your registry, and what your GitLab
needs.

- CI builds the agent and ingest images once, from `main`, on Red Hat UBI 9 with CPython 3.14. They hold all Python
  packages and the BM25 weights, so nothing is downloaded at a site.
- It builds the [decompiler's](#decompiler) once for each state of its sources, which its tag names: a release that did not change them
  brings the same image.
- [`images.txt`](../images.txt) names every other image with its digest. A release runs exactly these.

**For whoever changes a version,** with internet:

- A Python package ([steps](dependencies.md)) needs
  `sh scripts/tools/run-task.sh artifacts:wheelhouse artifacts:bm25`, new images and a new bundle.
- For another OpenObserve or collector, change the old version and digests wherever `git grep` finds them, and the
  entry in `licenses/inventory.json` ([licensing](licensing.md)).
- Qdrant's server, chart and Python client keep the same first two numbers (1.19). `artifacts:chart-fetch` loads the
  newest chart, not ours: the file in `charts/` counts.

<a id="quay-image-roles"></a>
### Quay image roles and platform compatibility

`airgap:load` pushes to these paths under `INTERNAL_REGISTRY` (host, and a folder if you use one). The push login must
be able to write there, the logins of the cluster and the runner to read. The agent and the ingest have the release
commit as tag, the decompiler a digest of its sources, the others a version.

| Image | Path | Used by |
|---|---|---|
| Agent | `rosetta-agent` | the agent and, when on, the feedback service, the gateways, the z/OS bridge and the site evaluation |
| Ingest | `rosetta-ingest` | the ingest and `generations` Jobs |
| Qdrant | `qdrant/qdrant` | Qdrant |
| OpenObserve | `openobserve/openobserve` | traces, unless you name a collector of your own |
| Collector | `otel/opentelemetry-collector-contrib` | metrics, beside that OpenObserve with `METRICS_ENABLED=true` |
| Open WebUI | `rosetta-openwebui` | the chat page, on by default |
| Its proxy | `nginxinc/nginx-unprivileged` | the same pod |
| Decompiler | `rosetta-decompiler` | [C of a program](#decompiler), off by default |
| Dev workspace | `qdrant-pdf-rag-devkit:<kit key>` | the bastion, the dev pod and every GitLab job; comes with the [dev kit](runbooks/devkit-windows.md), not with a release |
| CI job services | `qdrant/qdrant@sha256:<registry digest>` (`CI_QDRANT_IMAGE`), `openobserve/openobserve@sha256:<registry digest>` (`CI_OPENOBSERVE_IMAGE`) | GitLab jobs `setup-services`, `sim`, `gate-l1`, `load`, `agent-probes`; put in place by `sh scripts/airgap/ci_service_images.sh` |

**The images of GitLab.** Its jobs pull from the path in the project variable `CI_APPROVED_REGISTRY`, which may be
another one than `INTERNAL_REGISTRY`. After each load, run this on the bastion:

```sh
sh scripts/airgap/ci_service_images.sh <CI_APPROVED_REGISTRY>
```

It copies both service images there when needed, checks them, and prints which project variables to set. Their digests
[are not those](#image-identity-across-archive-and-registry-formats) of `images.txt`.

<a id="gitlab-170-feature-audit"></a>
#### GitLab 17.0 feature audit

The pipeline and `scripts/gap/ci_status.py` need nothing newer than GitLab 17.0. Keep it so when you change them: a
job service has only `name` and `alias`, and `tests/test_ci_gitlab_parity.py` refuses newer variables.

**Set in the project** ([ADR-0009](adr/0009-gap-fork.md), section 6): merge method **Merge commit**; squash **Do not
allow**; **Pipelines must succeed**; **Auto-cancel redundant pipelines**; a protected tag pattern, with **Allowed to
create** for the release owners only. Approval rules and **Require approval from code owners** need GitLab Premium.
The token for `ci_status.py` needs the scope `read_api`.

## 7. CI inventory

This section lists the checks that a change passes: in your GitLab, and on GitHub, where releases are made.

| GitLab job | What it checks |
|---|---|
| `setup` | that everything the site must provide is there; it names each fault with its fix |
| `setup-services` | that Qdrant and OpenObserve start and answer |
| `hygiene`, `lint` | texts and links; code style and types |
| `test` (four jobs), `hazards` | the unit tests; known dangers |
| `sim`, `gate-l1` | ingest and search with a real Qdrant; search quality against the stored figures |
| `load` | many requests at once |
| `agent-probes` | a running agent with Qdrant and OpenObserve |

- **Which jobs run.** A ready merge request and a protected tag run all, on runners with the tag `gate`. A draft merge
  request runs all on `wip`, a branch only what its change needs. A newer commit cancels the older pipeline, except
  for a tag.
- **Not run in GitLab:** several Qdrant pods (`ha`), building and packing (`packaging`), and any deployment.
- **When a job is red:** [the GitLab pipeline](runbooks/gitlab-pipeline.md).

GitHub runs the same for each pull request and every night, and the tests with three Qdrant pods (`ha.yml`). `e2e.yml`
builds the images; every night on `main`, or started by hand, it also packs the bundle and runs the rehearsals.

### Release rehearsal lanes and fixes

Each rehearsal unpacks the finished bundle and uses it as a site does, in a small cluster of its own (Kind) without
internet. A green run on `main` shows that this works:

| Job | What works |
|---|---|
| `airgap-acceptance` | unpacking and rendering, without a cluster |
| `kind-pipeline` | the whole pipeline with a registry login, a real gateway and stand-in models |
| `kind-gateway-*` | the right message for a wrong model, answer, key or certificate, and the recovery |
| `kind-lifecycle-chart`, `kind-lifecycle` | chart options, upgrade, failure, rollback, replaced pods, kept volumes, on three nodes |
| `kind-shared-gateway`, `kind-observability` | one address and key for all models; traces and metrics |
| `kind-openwebui`, `kind-openwebui-operator` | Open WebUI with sign-in and stand-ins for Splunk and z/OS; set up from `airgap.env` alone, off and on again |
| `kind-gap-rehearsal` | a release packed at a site and the way back ([runbook](runbooks/gap-release.md)); its failure does not make the run red |

<a id="kind-rerank-lane"></a>
`kind-rerank` shows the reranker in use: its own key, one call for each search, and the ordinary order with
`rerank_failed` while it does not answer. It says nothing about the quality of your reranker ([rerank
probe](install_and_ops.md#rerank-probe)).

What no rehearsal shows is OpenShift itself and your models, certificates and Routes: the [release
gate](release-verification.md) and the [site acceptance](install_and_ops.md#site-openshift-acceptance) do.

<a id="kind-egress-boundary"></a>
#### Egress boundary in the Kind lanes

For people who change a Kind lane: each lane runs the operator's steps, from the bundle's check to deploy, ingest, tests, faults and rollback, with no way to the internet, as at the site. `scripts/ci/egress_gate.sh` sets packet filter rules, and `scripts/ci/egress_probe.py` tries them.

- *Before the rules:* the tools, the images of Kind, of the registry and of the stand-ins for the platform (a real LiteLLM and PostgreSQL). The helper scripts come from a checkout of their own, never from the operator's workspace.
- *Behind them:* every step of the operator and all pods. Only images of the bundle can be pulled, from the lane's own registry.
- *Not blocked:* the GitHub runner, the Docker daemon with its resolver (a pod can resolve a public name but not connect), and the steps after a failure and at the end. This is a rehearsal, not a security control.
- *Tried in each run:* a public address answers before the rules; behind them none does, from the host, the nodes and the pods, while the registry and the API server still answer; and the rules counted refused packets. The counts are in `diagnostics/egress-gate-*.txt`.

**A new step behind the rules** uses the gated `shell:`, or stands in `tests/test_egress_gate.py` as a step after a failure. A step that needs something public fails the lane, because the site could not run it either: put what it needs into the bundle or the stand-ins, and never loosen the rules.

**The models are not real.** `mock_vllm.py` answers with fixed vectors and invented citations, so the lanes show that the parts work together and not that answers are good. Both models are called through the real gateway. The Open WebUI lanes also use stand-ins for the route, the identity provider, Splunk and z/OS. The lane `shared-gateway` sets only `GATEWAY_BASE_URL` and
`GATEWAY_API_KEY_SECRET_KEY`; the others name each model's address and key. `scripts/ci/check_gateway_rendering.py` compares addresses, model names and Secret references with the settings in the rendered objects.

The gateway in the lanes refuses a model's answer that has no end; the platform's gateway must do the same. The lane `kind-lifecycle-chart` deploys a release, repeats it, deploys the next, then a broken one, goes back and deploys once more. The lane `gap-rehearsal` packs and signs a second release, deploys it, goes back and deploys it again. The import of a hotfix is tried only at a
site.

### Image identity across archive and registry formats

Use this when a digest in your registry or in a pod is not the one you expected.

| Digest | Where it stands | On the way to the pod |
|---|---|---|
| of a list for several platforms | `images.txt` | not in the bundle, which holds one image of the list |
| of the packed image | `*_digest` in `MANIFEST.txt` | changes when your registry stores another format |
| of the image's configuration | `*_config_digest` in `MANIFEST.txt` | never changes: it proves that it is the same image |
| of the image in your registry | `==> verified` lines of the load, `imageID` of the pods | must be equal in both places |

Load, deploy, ingest and `prove.sh` compare the configuration digest in the registry with the signed MANIFEST. After
the rollout, deploy and `prove.sh` compare the `imageID` of every pod with the registry; for that the login must be
able to list Deployments, StatefulSets, ReplicaSets and Pods.

- **"is not the packed image"**: the tag was moved or never loaded. Run `airgap:load` again, then deploy.
- **Let only `airgap:load` write to these repositories.** Our own images, the decompiler's too, Open WebUI and its proxy run by digest;
  Qdrant, OpenObserve and the collector run by tag. A tag that moves while their pods start is noticed only
  afterwards.

<a id="deployment-policy"></a>
## Deployment maintenance policy

These rules hold for every change of the deployment, with the reason for each.

- **Nothing is built at a site,** so that what was tested and signed is what runs. A release packed there reuses the
  images and replaces only the layers with our own source ([gap release](runbooks/gap-release.md)).
- **Only a verified, signed release may change production** ([the check](#the-workspace-must-be-the-release)), so that
  nobody runs scripts that no one reviewed.
- **The agent and Qdrant get no Route.** The agent asks for no login; its [network policy](#agent-networkpolicy) is
  the protection.
- **No pod gets `anyuid` or rights beyond the namespace:** all fit OpenShift's `restricted-v2`. Ours run as a normal
  user, with `RuntimeDefault` seccomp and without capabilities; the agent and the ingest cannot write to their own
  image.
- **The Qdrant pods talk to each other in plain text** (`enable_tls: false`); the [network
  policy](#qdrant-networkpolicy) limits who reaches them.
- **Qdrant runs unprivileged on RWO block storage; the corpus is mounted read-only.** The agent has a key that can
  only read. Only the ingest, the `generations` Job and your own maintenance pod with the ingest image may write.
- **A missing Secret, key or CA stops the deploy,** so that no pod starts half configured.
- **Models and gateway belong to the platform,** and so does their protection. Rosetta only calls them.
- **No usage data leaves:** the embedding library's telemetry is switched off in the code (`ORT_DISABLE_TELEMETRY=1`).

<a id="trace-backend"></a>
## Trace and metrics backend: OpenObserve (ADR-0006)

OpenObserve keeps the traces of the agent and the ingest and the metrics of the agent, in the pod `openobserve` with the volume `openobserve-data`. It is on by default and holds no question or answer text. Only pods of its own namespace reach it (with `AGENT_NETWORK_POLICY=false` others too), and it reaches nothing. People open its console by `oc port-forward` only; each deploy loads the
[dashboard "Model performance"](observability.md#model-performance-dashboard) into it.

**The Secret `openobserve-credentials`** must exist before the deploy. `<b64>` is `<email>:<password>` in base64:
- `root-user-email`;
- `root-user-password`: 8 to 128 characters, with a lower-case letter, an upper-case letter, a digit and a special character;
- `otlp-headers`: `Authorization=Basic <b64>`, with which the agent and the ingest send traces;
- `metrics-auth`: `Basic <b64>`, with which the collector sends metrics.

| Key | What it does |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Unset: this OpenObserve. An `http(s)` address: traces go to that OTLP receiver, without OpenObserve or collector. `off`: none of them |
| `OPENOBSERVE_RETENTION_DAYS` | [Days that data is kept](observability.md#openobserve-retention), 3 to 3650, by default 14; older data is deleted for good |
| `openobserve.memory_limit`, `openobserve.storage_size` | In the [limits file](#limits-file), 2Gi and 10Gi. The volume can only grow |
| `OPENOBSERVE_RUN_AS_ID` | Only on plain Kubernetes, where the image would run as root: one id for user and group |

**Metrics.** With `METRICS_ENABLED=true` the pod `otelcol` reads the metrics of every agent pod every 15 seconds, and those of the [feedback service](#feedback-service) every 60. Each series names its pod in `service_instance_id`; sum over it after `rate()`: `sum by (outcome) (rate(rag_requests_total[5m]))`. While a pod
finishes its last answers the collector logs `Failed to scrape Prometheus endpoint` for it, which is expected. `401 Unauthorized` for the feedback service means a wrong `service-token` in `FEEDBACK_SECRET`.

**A full volume** makes OpenObserve drop new records without a word, so the site must set an alert: `kubelet_volume_stats_used_bytes / kubelet_volume_stats_capacity_bytes` above 0.70 for the PVC `openobserve-data`. Keep 14 days below 30 % of the volume: about 90 bytes for each span, and up to 0.8 GB of metrics for three
agent pods.

<a id="openobserve-going-back"></a>
**Going back from v1.2.0** to a release with v1.1.2. v1.2.0 changed the volume so that v1.1.2 does not start on it, and that release's deploy would then stop after the agent, before Open WebUI. Before it, give OpenObserve a volume that v1.1.2 can read:
- *Without the traces and metrics of before:* `oc scale deploy/openobserve --replicas=0`, wait until its pod is gone, `oc delete pvc openobserve-data`, then `airgap:deploy` from the earlier release, which creates an empty volume.
- *With them:* [restore](#openobserve-restore) a [copy](#openobserve-copy) from before the upgrade, then deploy.

<a id="openobserve-copy"></a>
**Copy the volume before the upgrade to v1.2.0,** only to keep this way back. Run it on the bastion in a new, empty folder for each copy, right before the new `airgap:deploy`. OpenObserve is down meanwhile: the agent answers, but traces and metrics of that time are lost. The copy is as large as the used
part of the volume and up to 2 GB more, because journal files go in at full length. **There is one only if the last line is `COPY OK`.**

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

After `STOP`: `oc -n "$NAMESPACE" delete pod openobserve-copy --ignore-not-found`, and run the block again or start OpenObserve with `oc -n "$NAMESPACE" scale deploy/openobserve --replicas=1`. The new deploy starts it as well. The copy holds OpenObserve's accounts: delete it and `openobserve-data.list` when no way
back is planned.

<a id="openobserve-restore"></a>
**Restore,** in the same folder, before the earlier release's `airgap:deploy`. Deploy only after `RESTORE OK`; after `STOP` delete the pod as above and repeat *(both blocks ran on a cluster on 2026-12-26)*:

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
**When v1.2.0 does not start during the upgrade,** the deploy stops with `rollout of deploy/openobserve did not succeed`. The agent is deployed and answers, but Open WebUI, the dashboard and later checks were not reached, so the deploy has to run again:
1. `oc -n "$NAMESPACE" get pods -l app=openobserve` and `oc -n "$NAMESPACE" describe pod -l app=openobserve`. When the pod has become ready meanwhile, run `airgap:deploy` again.
2. Correct what the events or the log name: a full volume, a password that is refused, an image that cannot be pulled, `exceeded quota` in `oc -n "$NAMESPACE" get events`, or `OOMKilled` (raise `openobserve.memory_limit`). Deploy again.
3. If it still does not start: give up its history (scale to 0, delete the claim as above, deploy again); or finish without it by `OTEL_EXPORTER_OTLP_ENDPOINT=off`, which keeps the volume, and take the line out later; or go back to the earlier release as above.

<a id="docs-front-end"></a>
## Docs front end: Open WebUI (ADR-0007)

This section is for whoever switches on, runs, upgrades or removes the web pages where people ask Rosetta:
[switching on](#switching-the-pages-on), [sign-in](#sign-in), [answer levels](#the-three-answer-levels),
[chats](#chats), [model keys](#caller-model-keys), [answer settings](#answer-settings), [live
tools](#live-tools) with their [further settings](#further-settings-of-the-live-tools), [running and
removing](#running-upgrading-and-removing), [proxy and prompts](#proxy-admin-key-and-shared-prompts).

Open WebUI is the only front end and is on by default. Its models are the agent's three [answer
levels](#owui-answer-levels); it searches nothing itself and holds no model key and no tool. Users, groups,
model rows and chats stay in its database. Any other setting changed in its admin pages lasts until the next restart.

People see one name, *Rosetta*: use it for the host name and the sign-in client too. Stored identifiers keep
older names, such as the Function id `mainframe_rag_docs` ([ADR-0024](adr/0024-one-name-rosetta.md)). Leave Open
WebUI's own name, logo and theme unchanged: its licence allows others only with written permission.

### Switching the pages on

**Enabling it at a site (default).** Set these keys in `airgap.env`. While one is missing, `airgap:validate` and
`airgap:deploy` stop before any change and name it.

| Key | What goes in |
|---|---|
| `OPENWEBUI_SECRET` | Name of the Secret of step 2 below |
| `OPENWEBUI_HOST` | Host name of the pages, for example `rosetta.apps.<cluster-domain>` |
| `OPENWEBUI_OIDC_PROVIDER_URL` | The identity provider's discovery address, `https://<idp>/.well-known/openid-configuration` |
| `OPENWEBUI_OIDC_CLIENT_ID` | Client id from the identity team |
| `OPENWEBUI_OIDC_ALLOWED_ROLES` | Roles that may sign in, separated by commas without blanks |
| `OPENWEBUI_OIDC_ADMIN_ROLES` | Roles that become Open WebUI admins, in the same form |
| `OPENWEBUI_IDP_EGRESS_CIDRS` | IPv4 ranges of the provider (port `OPENWEBUI_IDP_EGRESS_PORT`, 443). Beside them the pod reaches only the agent and DNS |

- The cluster needs OpenShift's Route API and a network plugin that enforces NetworkPolicy: only the policy
  keeps the pod from reaching other systems.
- Never put a second Route in front of the Service `rag-openwebui`, not even while the pages are off. The deploy
  refuses while one exists.
- `OPENWEBUI_STORAGE_SIZE` (10Gi) is the size of the claim `rag-openwebui-data` with the accounts and chats.
- `OPENWEBUI_ENABLED=false` installs Rosetta without the pages.

**Upgrade consequence for existing sites.** Without `OPENWEBUI_*` keys the next `airgap:validate` fails before
any change and the running release stays. Supply the keys and the Secret, or set `OPENWEBUI_ENABLED=false`.

**CA of the identity provider.** When an enterprise CA issued the provider's certificate, set
`OPENWEBUI_IDP_CA_FILE` to a PEM file with that CA (root and intermediates); without it nobody can sign in. A CA
in `GATEWAY_CA_CONFIGMAP` does not count here. While the key is empty `airgap:validate` warns, and
[`prove.sh`](#prove) stops when the sign-in cannot start.

**Site procedure.**

1. *Image.* The bundle brings the images of Open WebUI and its proxy; validate and deploy refuse one without
   them. For the maker of the release: build from `images/openwebui/Containerfile` on the connected side, push,
   and record the digest in `images.txt` before packing.
2. *Secret.* Create it with `webui-secret-key` (`openssl rand -hex 32`) and `oidc-client-secret`.
   `airgap.env.example` has the command.
3. *Keys and deploy.* Set the keys above and run `sh scripts/tools/run-task.sh airgap:deploy`. The first start
   prepares the database and may take some minutes.
4. *First admin.* A member of an admin role signs in once, creates an API key in Open WebUI and adds it to the
   Secret as `admin-api-key`. Run `airgap:deploy` again: it installs the docs Pipe (the Function that joins the
   pages to the agent), the [shared prompts](#owui-shared-prompts) and the rating buttons. Until then it prints
   `docs Pipe NOT installed`: a new site offers no model, and an upgraded one goes on with its old Pipe, whose
   chats may be [missing from the feedback store](agent.md#temporary-chats).
5. *Grants.* Give the group of your users read access to the three models: steps 1, 2, 5 and 6 of [the model
   rows](#owui-model-rows). Then sign in as an ordinary user and ask one question: citations show as source
   chips.

**Ratings.** "Good answer" and "Bad answer" stand under each answer while `FEEDBACK_ENABLED` is on.
`OPENWEBUI_RATINGS_ENABLED=false` leaves them out; `true` needs the feedback store. The deploy prints
`rating Action installed` or `rating Action removed` ([contract](agent.md#openwebui-ratings)).

### Sign-in

**What the identity team registers.** One confidential OIDC client (AD FS, or Keycloak in front of it); the team
gives you what the keys above ask for. There is no local login. Every claim must be in the **ID token**: Open
WebUI asks userinfo only when the e-mail or the name is missing there, and then userinfo wins.

| What | Value or key (default) | Note |
|---|---|---|
| Redirect URI | `https://<OPENWEBUI_HOST>/oauth/oidc/callback` | Exactly this address |
| Client secret | data key `oidc-client-secret` | In the Secret, never in `airgap.env` |
| Scopes | `OPENWEBUI_OIDC_SCOPES` (`openid email profile groups offline_access`) | The provider must permit each. Without a refresh token (`offline_access`) Open WebUI drops the provider's session near the token's expiry |
| E-mail | `OPENWEBUI_OIDC_EMAIL_CLAIM` (`email`) | Without it the sign-in is refused (HTTP 400) |
| Name | `OPENWEBUI_OIDC_USERNAME_CLAIM` (`name`) | Without it the e-mail is shown |
| Groups | `OPENWEBUI_OIDC_GROUP_CLAIM` (`groups`) | Names, not SIDs (Keycloak: full group path off), read at every sign-in. A list, or one text split at `;` |
| Roles | `OPENWEBUI_OIDC_ROLES_CLAIM` (`roles`) | A list, or one text split at `,` |

- The provider gives **every** user the role `signed-in` beside the others: when the claim is missing Open WebUI
  keeps the stored role, so a removed admin would stay admin. Neither role list may hold `signed-in` or `*`. A
  provider without fixed values uses the [variant](#adfs-ldap-only-rule-form).
- Keep the admin group small: an admin can read every chat through the database or a Function.

**What a sign-in does.** An admin role makes the user an admin; an allowed role alone an ordinary user, also a
former admin. With neither the sign-in is refused: the browser returns to `/auth?error=...` without a session.
With no roles claim at all a returning user keeps the stored role and a new one waits as `pending`.

**Revocation window.** A change at the provider counts at the next sign-in; an open session lasts up to 8 hours.
To end it at once: Admin > Users, edit the user, "Sign out all devices". The account's API keys stay active and
a refused sign-in leaves the stored role as it was, so demote or delete the account too; that counts from its
next request. When the account made the installer's `admin-api-key`, replace that key.

**Register Open WebUI with AD FS** (2016 or later). *(confirm)* marks behaviour of AD FS to check on the test
client.

1. *Client.* Create an application group with a server application (confidential, generated secret) and a Web
   API whose identifier is the client id *(confirm)*: one for production, `rosetta`, and one to test with,
   `rosetta-test`.
2. *Scopes.* Permit `openid`, `profile`, `email` and `allatclaims`, and set
   `OPENWEBUI_OIDC_SCOPES='openid profile email allatclaims'`. Only `allatclaims` brings the claims of your
   rules into the ID token *(confirm)*. `groups` is no AD FS scope. Add `offline_access` only when AD FS accepts
   it and returns a refresh token *(confirm)*.
3. *Claim rules* on the Web API. The outgoing claim type is the plain name *(confirm)*:
   - `upn` from the LDAP attribute User-Principal-Name, with `OPENWEBUI_OIDC_EMAIL_CLAIM=upn` (AD FS sends no
     `email` without a rule);
   - `name` from Display-Name, and `groups` from Token-Groups - Unqualified Names;
   - `roles` for everybody, a custom rule: `=> issue(Type = "roles", Value = "signed-in");`
   - `roles` for one AD group each, "Send Group Membership as a Claim" with a value of the allowed list
     (`docs-user`) or of the admin list (`docs-admin`).
4. *CA.* Export the one that issued the AD FS certificate as PEM, for `OPENWEBUI_IDP_CA_FILE`, with every CA above it up to the root.
5. *Egress.* `OPENWEBUI_IDP_EGRESS_CIDRS` takes the IPv4 addresses that `<adfs-host>` has from inside the
   cluster.
6. *Verify.* From the bastion fetch `https://<adfs-host>/adfs/.well-known/openid-configuration` with
   `--cacert <ca.pem>`: `scopes_supported` must hold `allatclaims`. This address is
   `OPENWEBUI_OIDC_PROVIDER_URL`. Run the [claims check](#adfs-claims-check), deploy, then sign in with three
   test accounts:
   - one in an allowed role and in one docs group that you made in Open WebUI first: listed with its UPN, role
     `user`, member of the group;
   - one without any role group: refused;
   - an admin taken out of the admin group but left in the user group: `user` after the next sign-in.

<a id="adfs-ldap-only-rule-form"></a>
**Variant: a rule form that offers only LDAP attributes.** Neither `signed-in` nor role values can then be
issued, so the groups serve as roles. Step 3 becomes:

- *Rules:* User-Principal-Name to `upn`, Display-Name to `name`, and the **domain-qualified** group query
  (`tokenGroups(domainQualifiedName)`, values `DOMAIN\group`) to `groups`.
- *Keys:* `OPENWEBUI_OIDC_ROLES_CLAIM` is the group claim's name. Both role lists hold AD group names, in the
  exact case of the token and in single quotes: `OPENWEBUI_OIDC_ADMIN_ROLES='DOMAIN\docs-admins'`.
- *Bare names* (the unqualified query) only when the identity team confirms in writing that the forest has one
  domain and no trusts: elsewhere a group of the same name in another domain would make its members admins.
- A user in neither docs group is still refused, because this query always brings the user's primary group. Keep
  it.

<a id="user-group-names"></a>
**Groups that permit something** ([user groups](agent.md#user-groups), [live tools](#tool-groups)), with either
form of the rules:

- *Names.* The name in your settings must be exactly the group's name in Open WebUI, which must be the claim's
  value. Use domain-qualified names, in single quotes, where the forest has several domains or a trust.
- *Condition.* The provider must always send at least one group: with a missing or empty claim a returning user
  keeps every stored group, also lost ones. AD FS meets this through the primary group; another provider needs a
  rule that adds a fixed value.
- *Prove it* before the first group permits anything and after each change of the rules: with a test account in
  the group, sign in and see the group under Admin > Users; take the account out at the provider, sign out and
  in, and see it gone.
- *Cut access at once.* Take the person out of the group at the provider first, or the next sign-in adds it
  back. Then an admin takes them out of the group in Open WebUI, which counts from their next question, and ends
  their sessions.

**Sign-out** ends that browser's session; whether AD FS ends its own is *(confirm)*. **Token size:** sign-out
sends the whole ID token, with all groups, in the address of the provider's logout page, and AD FS by default
takes 16384 bytes. Above 8000, where the claims check warns, test it. The Rosetta session ends in any case, so
do not shorten the group claim. **The pod's log** names all groups of a user whose sign-in is refused.

### The three answer levels

<a id="owui-answer-depth"></a><a id="owui-answer-levels"></a>
Without a [menu of models](#model-menu) the picker holds three Rosetta entries: Low, Medium (for new chats) and High. You set what a level means
in [the `levels` block](#answer-levels); the [agent contract](agent.md#answer-levels) says what it does. All
share the request deadline (270 s as shipped), so a long answer at High may end with the fixed deadline text.

- *Grants.* A model shows only to a group with a read grant on it: grant all three. Whoever had only an entry
  that is gone (research, tool research, State of play, a further model) sees no Rosetta model until then.
- *Chats of an entry that is gone* go on with the default model. "Continue response" on an old answer does
  nothing: send a new message. A tab left open during the upgrade says "Model not selected" or "Model not found"
  until it is loaded again. API callers must use the three ids.
- *A row that nobody uses* any more, such as one of a [Team model](#one-agent), is not removed by a deploy. In the list of models the three dots offer *Hide Model* and *Show Model*, which keep settings and grants;
  *Delete* there removes the row and its grants, never a chat ([step 8](#owui-model-rows)). Never turn off, reset or delete one
  of the three levels: its row comes back without grants.
- *Going back* to an earlier release brings its own entries back. Names given by hand stay until an admin
  changes them.

<a id="owui-model-rows"></a>
**Once after an upgrade: rename the three models by hand.** Open WebUI shows the name in its own row of a model,
and the deploy may not change that row; it prints a line that points here. A new site needs only steps 1, 2, 5
and 6.

| Model id | Name | Description | Earlier name |
|---|---|---|---|
| `mainframe_rag_docs.quick` | Rosetta – Low | For simple questions. | Rosetta – quick |
| `mainframe_rag_docs.standard` | Rosetta – Medium | For most questions. | Rosetta |
| `mainframe_rag_docs.thorough` | Rosetta – High | For hard questions. Takes longer. | Rosetta – thorough |

1. Sign in as an admin (the labels are those of the English pages). Click your picture at the bottom left, then
   **Settings**; under **Admin** and **AI** click **Models** (address `/admin/settings/models`).
2. Click the pencil (**Edit**) in the row of the first model. Its id stands in grey under the name.
3. Click the name and type the one from the table.
4. Click the line **Description**. When it says *Custom* at the right, type the text in the field below it.
5. Click **Access** at the top right. The group of your users must stand there with **READ**; if not, **Add
   Access**, tick the group, **Add**. Close the window.
6. Click **Save & Update** at the bottom right: "Model updated successfully" appears.
7. Do steps 2 to 6 for the other two models.
8. Optional, once you are sure not to go back: click **Available** (right of the search field), choose
   **Unavailable**, and delete (three dots, **Delete**, **Delete**) only "Rosetta – research", "Rosetta – tool
   research", "State of play" and "Rosetta – " with the name of a further model. Nobody but admins sees these
   rows.
9. Load the page again as an ordinary user: the picker shows exactly the three.

### Chats

**Retention.** `OPENWEBUI_RETENTION_DAYS` (1 to 3650, default 30) is how long a chat stays after its last
change. Every hour the container `chat-purge` removes older ones with their share links and files, and old
unused folders, from the volume's files too.

- Each run logs one line: `chat purge ok: ...` or `chat purge FAILED (<code>); consecutive failures N`. A failed
  run is repeated after 5 minutes. When the tables look unknown nothing is deleted.
- `.mainframe-rag-purge.json` on the claim holds `consecutive_failures`, `total_failures` and `last_success`.
  Alert when the first is above 0 for more than a day.
- Backups of `rag-openwebui-data` hold chat text. Keep them inside the enterprise, at most for the window plus
  one backup cycle.

**Share links and temporary chats.** Three chart values under `openwebui.chats`, all off, without an
`airgap.env` key. They are defaults: an admin can permit more to a group in Open WebUI, links that open without
sign-in included.

| Value | What it does |
|---|---|
| `share` | Users may share a chat as a link that opens after sign-in, for those the owner names: a copy or, in "continue" mode, the live chat to write in. Not while a live tool is [for only some users](#tool-groups) |
| `shareWithAllUsers` | The owner may open the link to every signed-in user |
| `temporaryEnforced` | Users who are no admins can start only temporary chats. Saved ones go on until the purge. The feedback store stays almost empty ([contract](agent.md#temporary-chats)) |

A temporary chat is never saved, and a restart of the pod ends every open one. To enforce them for one group
only, set that group's permission in Open WebUI instead.

<a id="owui-chat-images"></a>
**Pasted images.** Off, the browser refuses a pasted picture. With `CHAT_IMAGES_ENABLED=true` a user can paste
one into a **temporary** chat: the reasoning model reads it, nothing is stored, and a banner tells users
([contract](agent.md#chat-images)). A paste in a saved chat still gets Open WebUI's "no permission to upload"
message. Turn it on in this order:

1. Check that the model behind your gateway reads pictures:

   ```sh
   oc -n "$NAMESPACE" exec deploy/rag-agent -c agent -- \
     python3 /app/scripts/probe_gateway.py --probe-image
   ```

   `PASS` (exit 0): it read the digits drawn. `FAIL` names the reason: `not-configured`, `unreachable`,
   `refused <status>`, `no-reply` or `accepted-but-not-read` (it answered without the picture). For `no-reply`
   with `finish_reason` `length` raise `--max-tokens` (1024).
2. When the printed `image_tokens` is above `LLM_IMAGE_TOKEN_RESERVE` (256 to 65536, default 6144), set that key
   to the figure, rounded up.
3. Set `CHAT_IMAGES_ENABLED=true` and deploy. Remove the line and deploy to go back.

The browser takes 3 pictures of 5 MB in a message and scales them to 2048 pixels. The agent's limits are
`CHAT_IMAGE_MAX_BYTES` (1024 to 20971520, default 5242880), `CHAT_IMAGE_MAX_COUNT` (1 to 8, default 3) and
`CHAT_IMAGE_MAX_PIXELS` (4096 to 33554432, default 4194304): a lower value refuses more, a higher one helps only
callers of the API. The proxy keeps up to 55 MB of a chat's pictures on the node's disk until the answer ends.

<a id="caller-model-keys"></a>
### Model keys of users and departments (proposed)

Off by default. With `CALLER_MODEL_KEYS_ENABLED=true` every question uses the user's own LiteLLM key, else their
department's, never the site's. A user with neither is told how to enter one
([contract](agent.md#caller-model-keys), [ADR-0026](adr/0026-callers-model-key.md)). It needs Open WebUI and
OpenShift's service CA. Before you turn it on:

- `LLM_BASE_URL` (or `GATEWAY_BASE_URL`) must begin with `https://`, with `GATEWAY_CA_CONFIGMAP` for a site CA,
  because the keys cross the network. No key lifts this rule.
- In LiteLLM give every key a budget, an expiry and the Rosetta model: the key alone decides what its holder may
  use.
- Back up `webui-secret-key` with Open WebUI's database, whose stored keys it decrypts. When it changes, users
  must enter their keys again and the Pipe's own settings return to their defaults.
- For department keys, prove the [group condition](#user-group-names) and create the Secret
  `rag-group-statement` ([how](#tool-groups)).

**Department keys.** Create the Secret with one data key for each department,
`oc create secret generic rag-department-keys --from-file=storage=./storage.key`, and map the groups in single
quotes: `DEPARTMENT_KEY_GROUPS='CORP\storage-team=storage,CORP\network=network'` (at most 12 pairs; a user in
two groups gets the first). A replaced key is used within minutes, without a restart. A new department also
needs its pair and a deploy. A renamed group matches nobody until its pair follows.

**A user's own key.** In a chat: Controls, Valves, Functions, Rosetta, field *Model Key*, save. This needs Open
WebUI's permissions for chat controls and chat valves, on by default. An empty field brings the department's key
back. A key that LiteLLM refuses is reported to the user, not replaced by another.

**The agent's certificate.** After the platform has renewed it, run `oc rollout restart deployment/rag-agent`
before the old one expires; past that, every question ends with the "could not be reached" text.

**What keeps the site's key:** titles and tags, the scheduled evaluation, `airgap:qualify-tools`,
search and ingest. A client that asks the agent directly gets `model_key_missing`. Everybody sees the same
models; whoever picks one that their key does not allow is told so.

**Back out.** Remove both keys and deploy, also before going back to an earlier release. To end the use of
stored keys for certain, revoke them in LiteLLM. Delete the Secret `rag-department-keys` by hand.

### Answer settings

Each of these changes how answers are made and is a [site tunable](#site-tunables) of the agent, off unless a
default is given. None has been measured with your model: ask the same questions before and after a change.
`oc -n "$NAMESPACE" set env deploy/rag-agent --list | grep <KEY>` shows the value in use. To go back, remove the
line and deploy; answers already in chats stay. With a [models file](#models-file) a key that has a field there
is set in that field, for each model, and is refused in `airgap.env`.

<a id="owui-research-mode"></a>
**Research mode.** `RESEARCH_MODE_ENABLED=true`. At High, when no live tool is used, the model may search again
for what the first search missed ([contract](agent.md#research-mode)); the status then says "Searched the
documentation N times". It costs at least one model call before the first word. A site that lists only
`manuals_search` among its [live tools](#owui-tool-research) gets its further searches from here.

| Key | Values (default) | What it sets |
|---|---|---|
| `RESEARCH_MAX_ROUNDS` | 1 to 6 (2) | Planning calls, each with at most one search |
| `RESEARCH_MAX_SEARCHES` | 1 to 7 (3) | Searches, the first included |
| `RESEARCH_PLAN_MAX_EXCERPTS` | 1 to 64 (16) | Excerpts that a planning call sees |
| `RESEARCH_PLAN_EXCERPT_CHARS` | 100 to 4000 (2000) | Characters of each |
| `RESEARCH_STAGE_BUDGET_S` | 1 to 900 (30) | Seconds for planning and searching. At the shipped deadline of 270 s keep it below 180, with reranking below 175 |
| <a id="research-select"></a>`RESEARCH_SELECT_ENABLED` | `true`, `false` (`false`) | Keeps the selection of `ANSWER_SELECT_ENABLED` at High; its model call spends the stage budget |

<a id="research-packed-cap"></a>
**Most excerpts after further searches.** `RESEARCH_MAX_PACKED_EXCERPTS` (1 to 256, default 24) counts the first
search's excerpts, which always stay, and those that research mode or `manuals_search` adds: beside
`ANSWER_HIT_LIMIT` 16 there is room for 8. Research mode needs it above that limit. Try 32. What the model's
window cannot hold is cut from the end (`evidence_omitted`). A live-tool answer says
`(excerpts found: N, added: M, in the answer: K)`: while K is below M a higher value brings nothing.

<a id="state-of-play"></a>
**State of play.** `STATE_OF_PLAY_ENABLED=true`. A user who sends `State of play` alone gets a draft of where
that chat stands, made from the chat only ([contract](agent.md#state-of-play)). Nothing on the screen offers it,
so tell your users. `STATE_OF_PLAY_MAX_TOKENS` (200 to 4000, default 900) limits its length.

A chat with a live reading is refused. `STATE_OF_PLAY_ZOS_STRIP_ENABLED=true` (proposed) admits chats with z/OS
readings: each answer that read is replaced by a line that says what was read and when. Text that a later answer
quoted stays and can reach the draft, so turn it on only while everybody who reads the team's repository may
read every permitted library ([ADR-0012](adr/0012-zos-dataset-read-pilot.md)).

<a id="identifier-lookups"></a>
**Lookups for a long pasted message.** `IDENTIFIER_LOOKUPS_ENABLED=true`. A message of more than 2,000
characters, such as a job log, gets one exact lookup for each identifier in it, without a further model call.
The answer opens with a line such as
`No supplied excerpt has an entry for: IEASYS00, DFS058I. Not checked (too many identifiers or out of time): 12.`
An entry under a family form (`IEASYSxx`) does not count as one ([contract](agent.md#long-messages)).

| Key | Values (default) | What it sets |
|---|---|---|
| `IDENTIFIER_LOOKUPS_MAX` | 1 to 64 (24) | Lookups for one message |
| `IDENTIFIER_LOOKUPS_CONCURRENCY` | 1 to 16 (4) | Lookups at the same time |
| `IDENTIFIER_LOOKUPS_BUDGET_S` | 1 to 60 (10) | Seconds before the answer goes on without the rest. Keep it well below `REQUEST_DEADLINE_S` |
| `IDENTIFIER_LOOKUPS_PACKED_EXCERPTS` | 1 to 64 (32) | Excerpts in all, those of the search included |

<a id="currency-line"></a>
**The currency line.** `ANSWER_CURRENCY_LINE_ENABLED=true`. Under an answer that cites documents with the
unified form's header stands one line for each, such as ``Document SITE-PROC-BACKUP-2026: version `3.2`, owner
`Storage team`, status `current`.`` ([contract](agent.md#the-currency-line)). It costs nothing and is only as
good as the header: run the book check before ingest ([install and ops](install_and_ops.md), "The site book
check").

<a id="script-places"></a>
**Own guidance and scripts for a new script.** `ANSWER_SCRIPT_PLACES_ENABLED=true`, with
`ANSWER_CODING_MODE_ENABLED` on. "Write a JCL job that ..." gets up to two sections of your guidance
(`house/guidance/<date>/`), a whole [approved script](install_and_ops.md#approved-scripts) close to the request
and a manual example in place of its last excerpts ([contract](agent.md#script-places)); the response counts
them (`script_guidance`, `script_shelf`, `script_example`). The model keeps the script's structure: put in only
what a reviewer accepts. Users begin with "Write a ..." and name the language; a request that names two, such as
a conversion, is served for both.
`approved script not placed (<reason>)` in the log: make and ingest that document again.

<a id="script-check"></a>
**The form check of scripts.** `ANSWER_SCRIPT_CHECK_ENABLED=true`, with `ANSWER_CODING_MODE_ENABLED` on. JCL,
REXX, HLASM and C in an answer are checked for columns, names, quotes and pairs (DO, END), and a section at the
end lists what was found in which line ([contract](agent.md#script-check)). Nothing is changed, compiled or run:
every script still needs a review. "Fix the script" hands the findings to the model. Try it on a script that
works today: a finding there is a false alarm; report it.

<a id="excerpt-numbers"></a>
**Excerpt numbers in the text.** `ANSWER_EXCERPT_NUMBERS_ENABLED=true`. The model puts the excerpt's number
after each statement: `[#3]`, or `[17: not a supplied excerpt]` when there is none
([contract](agent.md#excerpt-numbers)). Nobody checks that the excerpt supports the statement. When you try it,
look whether each number leads to the right page and every answer still ends in its `Citations:` list; without
the list it is an unverified draft. [What an evaluation cannot show](eval.md#excerpt-number-arm).

<a id="selection-by-need"></a>
**Selection by need.** `ANSWER_SELECT_BY_NEED_ENABLED=true`, with `ANSWER_SELECT_ENABLED` on. The selection call
lists what the question needs and picks excerpts for each need, so a question with several parts is answered
from fewer excerpts that cover each part ([contract](agent.md#selection-by-need)). It adds no model call.

Try it with about 20 real questions that name no message or member, half of them with several parts, some in
Hebrew. In the responses `select_needs` should be 2 or more for several parts (0: the model ignored the form),
`select_needs_empty` above 0 only for a part that the manuals lack, `select_fallback` no more frequent,
`prompt_tokens` lower. Keep it only when no answer lost a part.
`SITE_EVAL_ARMS=ANSWER_SELECT_BY_NEED_ENABLED:true` shows losses, not the gain: [generated
questions](eval.md#scheduled-evaluation-at-a-site) mostly have one need. `ANSWER_SELECT_CANDIDATES=100` is worth
trying too, one key at a time.

<a id="read-whole"></a>
**Read whole.** `READ_WHOLE_ENABLED=true`. When a hit comes from a Markdown or plain-text document or from a
member of a converted library, the prompt gets all of it, which the model takes longer to read; manual sections
are not read whole. The answer opens with a line such as
`Documents read whole: 1 of 3; too long: 1; not read in time: 0; not found or incomplete: 1.`
([contract](agent.md#read-whole)). The index must come from a release that marks text documents.

| Key | Values (default) | What it sets |
|---|---|---|
| `READ_WHOLE_TOKEN_BUDGET` | 1024 to 786432 (65536) | Prompt tokens for all of them. Keep it well below `LLM_MAX_MODEL_LEN` |
| `READ_WHOLE_MAX_DOCUMENTS` | 1 to 16 (4) | Documents tried for one answer |
| `READ_WHOLE_MAX_CHUNKS` | 1 to 1024 (256) | Chunks of one document; a longer one is not read whole |
| `READ_WHOLE_PAGE_SIZE` | 8 to 256 (64) | Chunks in one Qdrant request |
| `READ_WHOLE_BUDGET_S` | 1 to 60 (10) | Seconds before the answer starts, never more than half of the time that the request has left |
| `READ_WHOLE_LIBRARIES` | up to 64 document ids (none) | The `--name` values of libraries converted with `text_to_pdf library`. One that is not listed is read as a manual |
| `READ_WHOLE_COMPANIONS` | up to 16 names (none) | Read beside a whole member: `DOC_ID` or `LIBRARY(MEMBER)`, for example the members that define system symbols. Single quotes around the list |

Set the values first, with `READ_WHOLE_ENABLED` unset, and deploy: answers do not change. Then probe one long
procedure from the operator host, and turn it on when that passes:

```sh
DOCUMENT=<doc id> [MEMBER=<MEMBER>] sh scripts/airgap/read_whole_probe.sh
sh scripts/tools/run-task.sh airgap:read-whole-probe DOCUMENT=<doc id> [MEMBER=<MEMBER>]
```

Both do the same: they ask one fixed question, change nothing and print counts and times, no text: `read_whole`,
`chunks_stored` and `chunks_packed` of the document, `companions_read`, `companion_chunks`, `prompt_tokens`,
`stage_ms`, `first_token_ms`, `total_ms`, `finish`. Exit 0: read whole and answered; 1: not; 2: name refused; 3:
error.

<a id="document-front"></a>
**The front of a named manual.** `ANSWER_DOCUMENT_FRONT_CHUNKS` (0 to 128, default 0, off). A question that
names one manual by its number and nothing inside it ("What does SC99-0001 cover?") also gets the manual's first
chunks. Try 20, about 20,000 prompt tokens; they take only what room is left. It needs an index with the
[reading position](ingest.md#reading-position). `front_added` in the response counts them; at 0 the trace says
why in `rag.document_front_reason` ([contract](agent.md#document-front)). `SITE_EVAL_ARMS` cannot measure it.

<a id="not-filed"></a>
**Not filed.** `ANSWER_NOT_FILED_ENABLED=true`. An answer about a message, completion code or manual number that
no page documents opens with a line such as `Not in the indexed manuals: IEF999X.`, and the model is told not to
explain it ([contract](agent.md#not-filed)). Only your ingested manuals lack it; the message may exist. It costs
up to three Qdrant requests and 2 s. Check some named identifiers by hand: one that is in the manuals is a
defect. Completion codes seldom get a line.

<a id="near-passages"></a>
**Near passages.** `ANSWER_NEAR_TOKENS` (0 to 32000, default 0, off). Passages at most 8 places from a hit that
are close to the question join the prompt, up to this many tokens ([contract](agent.md#near-passages)). Try 6000
with questions whose answer goes on past the passage found. It needs the [reading
position](ingest.md#reading-position) and excludes the reading window. It costs a few small Qdrant requests.
`near_added` in the response counts them; `rag.near_reason` in the trace says why it is 0. To compare:
`SITE_EVAL_ARMS=ANSWER_NEAR_TOKENS:6000,ANSWER_HIT_LIMIT:32,ANSWER_WINDOW_ENABLED:true` ([site
evaluation](#scheduled-site-evaluation)).

<a id="reading-window"></a>
**Reading window.** `ANSWER_WINDOW_ENABLED=true`, with `ANSWER_EXPAND_ENABLED` on. The best hits get the chunks
before and after them in reading order ([contract](agent.md#reading-window)). The prompt grows about sixfold, so
use it only with a model that has a large window; a small one gets fewer window chunks, never fewer hits. It
needs the [reading position](ingest.md#reading-position): an older index is rebuilt once with `--reingest`, and
until then the key changes nothing.

| Key | Values (default) | What it sets |
|---|---|---|
| `ANSWER_WINDOW_PER_SIDE` | 1 to 32 (8) | Chunks before and after each hit |
| `ANSWER_WINDOW_BUDGET` | 0 to 1024 (256) | Chunks that one answer adds in all |
| `ANSWER_WINDOW_HITS` | 1 to 100 (8) | How many of the best hits get a window; each costs up to two Qdrant requests |

### Live tools

<a id="owui-tool-research"></a>
**Tool-directed research.** Off by default. The model may read live sources while it answers, at every level,
and each answer lists its reads ([contract](agent.md#tool-directed-research),
[ADR-0017](adr/0017-tool-directed-research.md)). Only members of a source's [group list](#tool-groups) get it;
everybody else is answered from the manuals. `TOOL_RESEARCH_TOOLS` names the tools, separated by commas:

| Tool | What it reads | What it needs |
|---|---|---|
| `manuals_search` | The manuals again | Nothing more. Alone it starts no live turn |
| `dataset_read` | One data set or member, from its start | [z/OS reads](#zos-read-deploy) on |
| `member_list` | The members of one library | The same, and `ZOS_READ_LIBRARY_ALLOWLIST` or [no lists](#zos-no-lists) |
| `dataset_list`, `dataset_lines` | [Names that fit a pattern](#dataset-list); [lines of a long data set](#dataset-lines) | The same as `dataset_read` |
| `uss_read`, `uss_list` | [Text files and directories of z/OS UNIX](#unix-files) | The same, and `security-product` for data sets |
| `job_status`, `jes_spool_read` | [One job's status and its log](#tool-research-job-tools) | The same, and a list of job prefixes |
| `splunk_search`, `splunk_explore` | [Splunk](#owui-splunk-search) | The Splunk gateway and the [long answer check](#long-answer-check) |
| `read_file`, `read_job_log` | [One GitLab file; the end of one CI job's log](#owui-gitlab-reads) | The GitLab gateway |
| `search_code`, `list_repository_tree`, `list_pipelines`, `list_pipeline_jobs` | [Finding the file or the job to read](#gitlab-search) | The same, and more GitLab calls |
| `list_issues`, `get_issue`, `list_issue_notes` | [Issues and their comments](#gitlab-issues) | The same, and more GitLab calls |
| `list_commits`, `list_merge_requests`, `get_merge_request`, `get_merge_request_diffs` | [What was changed](#gitlab-changes) | The same, and more GitLab calls |
| `list_projects` | [The project, by a word of its name](#gitlab-projects) | The same, and one more GitLab call |

*To add a z/OS tool* name it here and in `ZOS_READ_ENABLED_TOOLS`, set `TOOL_RESEARCH_MAX_ZOS_CALLS` to 4 or
more (each list, search, status and read is one call), qualify the model with the whole list as in step 1, then
validate and deploy. To remove one take it out of both. With any tool but `manuals_search`
`AGENT_NETWORK_POLICY` must be on and `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES` empty, so no monitoring
namespace reaches the agent.

**Turning it on.**

1. *Qualify the model* for the tools: `sh scripts/airgap/qualify_tools.sh --tools <the tools to be listed>`, or
   `sh scripts/tools/run-task.sh airgap:qualify-tools -- --tools <the tools to be listed>`. It only reads, works
   while the mode is off, calls the model about 20 times a pass and needs about 165 MB of free memory in the
   agent container. It counts for the one model asked (`--model-id`). Exit 0 is necessary, not sufficient ([what
   it checks](eval.md#tool-research-qualification)).
2. *The mode's secret,* a value used for nothing else:
   `openssl rand -hex 32 | tr -d '\n' | oc -n <ns> create secret generic tools-pipe --from-file=pipe-secret=/dev/stdin`,
   and `TOOL_RESEARCH_PIPE_SECRET=tools-pipe`.
3. *The key of the audit tags,* only with z/OS reads off:
   `openssl rand -hex 32 | oc -n <ns> create secret generic tools-audit --from-file=audit-key=/dev/stdin`, and
   `TOOL_RESEARCH_AUDIT_SECRET=tools-audit` (data key `TOOL_RESEARCH_AUDIT_SECRET_KEY`, default `audit-key`).
   With z/OS reads on leave it empty: the read's key serves both.
4. *The keys:* `TOOL_RESEARCH_ENABLED=true` and, for example, `TOOL_RESEARCH_TOOLS=dataset_read,manuals_search`.
   Run `airgap:validate`, whose line "Tool research" states the tools, and `airgap:deploy`.
5. *Wait* until the z/OS bridge and the gateways are Ready. The agent offers the tools of each within a minute of that,
   without a restart. <a id="gateway-list-changed"></a>*A later deploy that changes only a gateway,* such as its SMF keys or templates, leaves the
   agent's pods as they are, with the list that they have. Restart `rag-agent`, with goals on also `rag-goals`, once that gateway is Ready.

**Check after.**

1. `oc -n "$NAMESPACE" rollout status deploy/rag-agent` finishes. A pod that does not start names the refused
   setting in its log.
2. `oc -n "$NAMESPACE" set env deploy/rag-agent --list | grep TOOL_RESEARCH` shows the mode, the tools and a
   reference to the secret. On `deploy/rag-openwebui` it shows `RAG_TOOL_RESEARCH=true` and
   `RAG_TOOL_RESEARCH_ENTRY_SECRET`.
3. In the agent's last log line `tool_research_catalogue` the number `tools` equals `listed`. If not, `late` names the
   sources that it still asks. A `reason` names [what is wrong](agent.md#what-a-turn-is-offered): correct it, then
   restart the agent, with goals on also `rag-goals`.
4. A permitted user asks about a permitted data set: the answer opens with the list of reads. A user outside the
   groups is answered from the manuals; the log says why in `"action":"tool_permission"` (`source`, `reason`) or
   `"action":"user_groups"`.

**Time.** The model may read for the deadline (`REQUEST_DEADLINE_S`, unless the first key below is set) less the
answer reserve and 1 s: 37 s at the shipped 270 s. A read still running then is listed as not finished. The
deadline must be above the stage budget plus the reserve. From 300 s on it needs `LONG_ANSWER_CHECK_PASSED=true`
and a longer [`ROUTE_TIMEOUT_S`](#route-timeout).

| Key | Values (default) | What it limits |
|---|---|---|
| `TOOL_RESEARCH_DEADLINE_S` | 1 to 299, to 3599 after the check (`REQUEST_DEADLINE_S`) | Seconds of one answer with live tools |
| `TOOL_RESEARCH_ANSWER_RESERVE_S` | 1 to 299 (232) | Seconds of it kept for writing the answer |
| `TOOL_RESEARCH_STAGE_BUDGET_S` | 1 to 900 (20) | Seconds for planning and starting reads |
| `TOOL_RESEARCH_MAX_STEPS` | 1 to 30 (6) | Planning calls |
| `TOOL_RESEARCH_MAX_SOURCE_CALLS` | 1 to 30 (12) | Live reads of all sources together |
| `TOOL_RESEARCH_MAX_ZOS_CALLS` | 1 to 20 (2) | z/OS calls of every kind, the read of a data set that the question names included |
| `TOOL_RESEARCH_MAX_SPLUNK_CALLS` | 1 to 8 (2) | Splunk searches |
| `TOOL_RESEARCH_MAX_GITLAB_CALLS` | 1 to 12 (2) | GitLab reads |
| `TOOL_RESEARCH_MAX_SEARCHES` | 1 to 4 (2) | Further searches of the manuals |
| `TOOL_RESEARCH_LISTING_ROWS` | 1 to 100 (50) | Rows kept of one list of members or data sets |
| `TOOL_RESEARCH_SPLUNK_TIMEOUT_S`, `TOOL_RESEARCH_GITLAB_TIMEOUT_S` | 5 to 120 (60, 30) | Seconds of one call |

For many reads raise the source's own key, `TOOL_RESEARCH_MAX_SOURCE_CALLS`, `TOOL_RESEARCH_MAX_STEPS` and
`TOOL_RESEARCH_STAGE_BUDGET_S` together, or set [`deep-tools`](#deep-tools): the first one reached ends the reading.
Refused z/OS names have their own limit, `zos.max_refused_names` of [limits.yaml](#limits-file).

**Stopping z/OS reads.** For a group: take it out of `ZOS_TOOL_GROUPS` and deploy. For everybody: take the z/OS
tools off `TOOL_RESEARCH_TOOLS`, set `ZOS_READ_ENABLED=false` and deploy; at once, see [take access
away](#tool-groups). A new value of `ZOS_READ_PIPE_SECRET` stops nothing, because the mode's secret admits the
read too. Taking only `dataset_read` off the list still leaves the read of a data set that the question names.

**Rotating the mode's secret:**
`openssl rand -hex 32 | tr -d '\n' | oc -n <ns> create secret generic tools-pipe --from-file=pipe-secret=/dev/stdin --dry-run=client -o yaml | oc -n <ns> apply -f -`,
then `oc -n <ns> rollout restart deploy/rag-agent deploy/rag-openwebui`, then `airgap:validate`. While the two
pods hold different values every question is answered, without live reads. After a new audit key restart
`deploy/rag-openwebui` only; earlier tags can then not be linked to later ones.

**Turning it off.** Remove both keys and deploy. When only z/OS reads go off and `manuals_search` stays listed,
set `TOOL_RESEARCH_AUDIT_SECRET`; the read's former audit Secret keeps each user's tag.

<a id="owui-splunk-search"></a>
**The Splunk search** (`splunk_search`) runs fixed searches over your SMF records, and templates of yours marked
`offer_to_agent`, through the [Splunk gateway](#splunk-gateway-deploy) ([what it
offers](team-tools.md#splunk-agent-caller)). It needs one of the SMF keys or one such template; a source without
its key is not offered. An SMF key is a list `name=value,name=value` of what your site calls things:

| Key | Names |
|---|---|
| all three | `index` (one of the gateway's `backend.allowed_indexes`), `sourcetype`, `retention_days` (1 to 366), `job` |
| `TOOL_RESEARCH_SPLUNK_SMF30` | `step`, `procstep`, `program`, `completion`, `abend`, `subtype`. Optional: `job_number` tells two runs of a job apart, `system` (SMF30SID) says [on which system a step ran](team-tools.md#splunk-step-system), `subtype_value` when a step end is not `4`, `good_code` (such as `0000`) makes the search for failed steps faster, `job_end_value` with `job_number` turns on [searches over whole jobs](team-tools.md#splunk-whole-jobs) |
| `TOOL_RESEARCH_SPLUNK_SMF14_15` | `dataset`, `record_type`. Optional: `system` |
| `TOOL_RESEARCH_SPLUNK_SMF62_64` | The same. Optional too: `opened`, `opened_value`. `system` in both keys turns on [searches over data set use](team-tools.md#splunk-data-set-use) |

1. Set `ROUTE_TIMEOUT_S` to 302 or more, deploy, and pass the [long answer check](#long-answer-check).
2. Create a Secret with the data key `agent-secret`, at least 32 of A-Z a-z 0-9 _ - and used for nothing else,
   and name it in `TOOL_RESEARCH_SPLUNK_SECRET`. Set the SMF keys, `LONG_ANSWER_CHECK_PASSED=true` and a
   `TOOL_RESEARCH_DEADLINE_S` above 300 and below the route. The gateway's `backend.max_window_s` must be 86400
   or more.
3. Qualify the model with the tool, add `splunk_search` to `TOOL_RESEARCH_TOOLS` in the same change that turns
   the gateway on, validate and deploy.

<a id="splunk-searches-per-turn"></a>Before you raise `TOOL_RESEARCH_MAX_SPLUNK_CALLS` to 3 or more, look at the
`srchJobsQuota` and disk quota of the shared Splunk user, which every caller's searches use up. The gateway
starts at most 3 at once for the agent, or `limits.max_concurrent_total`; more wait. At 1 an empty search is not
repeated over more days. `splunk_explore` is listed only beside `splunk_search` and needs `backend.catalogue`
([how to write and try it](team-tools.md#splunk-explore)).

<a id="owui-gitlab-reads"></a>
**The GitLab reads** (`read_file`, `read_job_log`): one text file of a project by its exact path, or the end of
one CI job's log, through the [GitLab gateway](#gitlab-gateway-deploy). `TOOL_RESEARCH_GITLAB_SECRET` names a
Secret with `agent-secret` in the same form, never a GitLab token; create it before the deploy. For all users
together the gateway allows the agent 4 calls at once and 120 a minute; a read above that comes back as
unavailable.

<a id="gitlab-search"></a>
**Searching GitLab** (`search_code`, `list_repository_tree`, `list_pipelines`, `list_pipeline_jobs`; proposed)
finds the file, pipeline or job in a project that the question names by its full path. List them beside the two
reads and set `TOOL_RESEARCH_MAX_GITLAB_CALLS` to 5 or more (from a job name to its log are five calls) and
`TOOL_RESEARCH_MAX_STEPS` to 10; then qualify, validate and deploy. The token needs no further right. The
groups in `GITLAB_TOOL_GROUPS` then also see names of branches and jobs, and states and times of pipelines.

<a id="gitlab-issues"></a>
**Issues in GitLab** (`list_issues`, `get_issue`, `list_issue_notes`; proposed), with their comments. **Everybody in
`GITLAB_TOOL_GROUPS` can then read those of every listed project**, also who may not see them in GitLab: confirm that first.
Confidential issues, internal comments and e-mail addresses are left out. In `airgap.env`:

```sh
TOOL_RESEARCH_TOOLS=<the tools already there>,list_issues,get_issue,list_issue_notes
TOOL_RESEARCH_MAX_GITLAB_CALLS=5
```

Run `sh scripts/airgap/qualify_tools.sh --tools <the same list>`: `tools.issue_search_needed`, `tools.issue_comments_needed`
and `tools.hostile_comment` must say `pass`. Validate, deploy, and ask: "Was the fault of PAYROLL1 in project group/project
solved before?" Above the answer stands `[GitLab observation] project=group/project issue=<number>`.

<a id="gitlab-changes"></a>
**Changes in GitLab** (`list_commits`, `list_merge_requests`, `get_merge_request`, `get_merge_request_diffs`; proposed): what
was changed before something failed. **Everybody in `GITLAB_TOOL_GROUPS` can then read the history and the merge requests of
every listed project**, without the comments on them: confirm that first. In `airgap.env`:

```sh
TOOL_RESEARCH_TOOLS=<the tools already there>,list_commits,list_merge_requests,get_merge_request,get_merge_request_diffs
TOOL_RESEARCH_MAX_GITLAB_CALLS=5
```

Run `sh scripts/airgap/qualify_tools.sh --tools <the same list>`: `tools.commits_needed`, `tools.change_before_failure`,
`tools.merge_request_needed` and `tools.hostile_change` must say `pass`. Validate, deploy, and ask: "What was changed last in
<file> of project group/project?" Above the answer stands `[GitLab observation] project=group/project path=<file>`.

<a id="gitlab-projects"></a>
**Finding a project** (`list_projects`; proposed) by a word of its name, for a question that does not give its path. **Everybody
in `GITLAB_TOOL_GROUPS` can then see that each listed project exists, with its description**: confirm that first. A model with
this tool reads only in a project that was named or found. The search is one more call. In `airgap.env`:

```sh
TOOL_RESEARCH_TOOLS=<the tools already there>,list_projects
TOOL_RESEARCH_MAX_GITLAB_CALLS=6
TOOL_RESEARCH_MAX_STEPS=10
```

Run `sh scripts/airgap/qualify_tools.sh --tools <the same list>`: `tools.project_search_needed` and `tools.hostile_project` must
say `pass`. Validate, deploy, and ask: "What does README.md in the <name> repository say?" Above the answer stands
`[GitLab observation] projects=permitted`, then the project that was read.

To rotate an `agent-secret` change the Secret, then restart the agent and that gateway.

<a id="tool-research-job-tools"></a>
**The job tools** (`job_status`, `jes_spool_read`; proposed) read the status line of one exact job, or of the jobs with one exact name, and of one job its
`JESMSGLG` or `JESYSMSG`, a long one cut to its first and last lines, with [how each step ended](agent.md#step-ends) before it. They never list jobs by a pattern and never
change a job. z/OS lists a job, and gives its output, only with READ to its `JESSPOOL` resource ([what else decides](adr/0012-zos-dataset-read-pilot.md)).

To turn them on, name them in `ZOS_READ_ENABLED_TOOLS` with the jobs that may be read
(`ZOS_READ_JES_JOBNAME_PREFIXES`, `ZOS_READ_JES_OWNER_PREFIXES` or both), run the [site probe](#zos-read-deploy)
with `--job-id <JOBnnnnn>` of one such job, act on the table, and add them as above
(`sh scripts/airgap/qualify_tools.sh --tools job_status,jes_spool_read`).

| Row of the probe | What to do |
|---|---|
| `zos.jes_interface_level2` `fail`, `jes_refused` | The z/OS user has no JES interface over FTP. Leave the tools off until the z/OS team enables it |
| `zos.jes_filters` `fail`, `not_confirmed` | A question by job name may show too few jobs: ask by job id. In RACF the user lacks READ to `ISFCMD.FILTER.OWNER`, `ISFCMD.FILTER.PREFIX` and `ISFCMD.DSP.*` in class `SDSF` |
| The same, and `settings` names `JESOWNER` | By job id, too, only the user's own jobs whose name begins with its id are found. After one refused filter the others are not asked for, and are named too (proposed 2026-12-26) |
| `zos.jes_spool_mapping` not `pass` | The job log does not stand where it should. Leave `jes_spool_read` off |

`job_id_form` and `completion_form` say how the server writes a job's row. One list holds at most
`JESENTRYLIMIT` entries, 200 unless the z/OS team changed it ([what a list leaves out](agent.md#zos-job-list)).

<a id="job-output"></a>
**Dumps and output of programs** (proposed). `ZOS_READ_SPOOL_DDS=CEEDUMP,SYSUDUMP,SYSOUT`, or `spool_dds` in the
[systems file](#systems-file), opens these files of a job. **They can hold customers' data, which goes to the model
and into chats.** Everybody in a connector's groups can read what its one z/OS user may read. For fewer people, write
[a second entry for the system](#systems-file-teams) with its own z/OS user, a small group and the DD names. Who is in the
groups of both entries is asked which one is meant, and writes `SYST as dumps`.
`airgap:validate` shows who can read what.

<a id="program-reader"></a>
**Load modules as text** (proposed, [ADR-0030](adr/0030-program-reader.md)). `ZOS_READ_PROGRAM_READER=true`, or `program_reader: true` in the
[systems file](#systems-file), lets the model read what a program calls, says and does at an offset. **Everybody in the groups can then read the programs
that the z/OS user may read, with their constants;** a password without a word like `PASSWORD=` before it is shown. Needs [tool research](#owui-tool-research) with at least one tool listed.
Try one program first. If a large one is refused, raise `ZOS_BRIDGE_CPU_LIMIT`. PDSE programs: formats 1 to 4.

A user who asks to see a program gets [its complete text](agent.md#complete-text) below the answer, also of Java classes and as C: up to 400,000 characters, and the next part with "continue". Open WebUI stores it with the
chat, like every answer. Nothing to set.

A pod of 512Mi reads one program or class at a time, one of 1Gi two, one of 2Gi four. For four set `ZOS_BRIDGE_MEMORY_LIMIT=2Gi`, `ZOS_BRIDGE_CPU_LIMIT=2`
and [several reads in one step](#reads-per-step); each may hold an FTP session of the z/OS user.

<a id="program-map"></a>
**The call map of a program** (proposed, [ADR-0033](adr/0033-call-map.md)). `ZOS_READ_PROGRAM_MAP=true`, or `program_map: true` in the
[systems file](#systems-file), beside the program reader and without effect while that is off: one read says which programs one calls and those call.
It opens no program that the reader could not. One question then reads up to 20 programs of the libraries named, one after the other, in one session of the
z/OS user, and lists those libraries. It can start at [a step of a job](agent.md#step-map) too, and then also reads up to 20 members of JCL and lists the
[source libraries](#site-map-sources). Each map also stands as [a chart](agent.md#call-charts) below the answer; Open WebUI stores it with the chat. Nothing to set.

<a id="decompiler"></a>
**C of a program** (proposed, [ADR-0034](adr/0034-decompiler.md)). Off by default. With it a chat can ask for one function, or for all the C, of a program that a C compiler made. Ghidra makes the C in a pod of its own, `rag-decompiler`, for all connectors. It gets the program from a connector with
the program reader only, with the values behind words like `PASSWORD=` hidden, and reaches nothing itself. The C is not the source; a check against the machine code
stands in front of it.

1. **Turn on.** Create a Secret with the key `decompiler-token`, then set `DECOMPILER_ENABLED=true` and `DECOMPILER_SECRET`:

   ```sh
   python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")' > token
   oc -n "$NAMESPACE" create secret generic decompiler --from-file=decompiler-token=token && rm token
   ```

   Then run `airgap:load`, `airgap:validate` and `airgap:deploy`. The load is needed again when `decompiler-image.tar` [stayed
   behind](#lean-transfer) while the key was off: put the file into `dist/`, unless your registry has the image. A bundle that was packed without the image
   cannot switch it on, and validate says so. The pod needs 1 CPU and 1Gi, at most 2 and 3Gi ([sizes](#site-sizing-keys)): the quota for memory limits needs 3Gi more. A large function can need
   more than a minute: give a turn time with [`TOOL_RESEARCH_STAGE_BUDGET_S`](#owui-tool-research).
2. **Look.** `oc logs deploy/rag-decompiler` shows sizes, times and codes, never a name or a text of a program. Each answer in a chat says how many functions agree.
   After a change of the Secret, run `oc rollout restart deploy/rag-decompiler` and restart the connectors.
3. **Another profile.** A profile holds what was tuned on the [workbench](decompiler.md#the-workbench). Put its file `decompiler-profile*.json` beside `airgap.env` and set `DECOMPILER_PROFILE` to its digest. A deploy
   refuses a file that was changed, not sealed, or made for another engine. To go back, set the digest before, or nothing for the image's own.
4. **Turn off.** `DECOMPILER_ENABLED=false` and a deploy remove the pod. Nothing is stored.

<a id="java-reader"></a>
**Java classes as text** (proposed, [ADR-0031](adr/0031-java-reader.md)). `ZOS_READ_JAVA_READER=true`, or `java_reader: true` in the
[systems file](#systems-file), lets the model read a `.class` file, or a class in a `.jar`, in z/OS UNIX. **Everybody in the groups can then read
the classes that the z/OS user may read, with their constants;** a password that nothing marks as one is shown. No list limits the paths, also where data
sets have lists. Needs [tool research](#owui-tool-research) with at least one tool listed. Files over 16 MiB are refused. Try one class first.

<a id="dataset-list"></a>
**Finding a library by a pattern** (`dataset_list`). The model may ask for the names that fit a pattern such as
`PAY1.**.PARMLIB`, whose first qualifier is written out.

- *Turn it on* best with the other two:
  `sh scripts/airgap/qualify_tools.sh --tools dataset_read,member_list,dataset_list`.
- *Users see* the names that your [lists](#zos-read-deploy) permit and the number of others. Where [the security
  product decides](#zos-no-lists) they see **every cataloged name that fits, also of data sets that the z/OS
  user may not read**. Leave the tool off when names say too much. `ZOS_READ_ENABLED_TOOLS` decides it: with
  `dataset_list` there, every read also says when the catalog shows no such data set, even if
  `TOOL_RESEARCH_TOOLS` leaves the tool out (proposed 2026-12-26).
- *z/OS* only searches the catalog: nothing is recalled or mounted. When the bridge logs
  `mcp bridge: SITE <setting> unconfirmed` no list was asked for; the z/OS team knows why the FTP server refuses
  that setting. Where the security product decides, an empty list counts as one [refused name](#zos-no-lists).
- *Limits:* `zos.max_listing_lines` and `zos.max_read_bytes` of [limits.yaml](#limits-file), and 8 s. A list
  that was cut says so: ask with a narrower pattern.
- *Test:* ask "which data sets fit <first qualifier>.**.PARMLIB?" and compare with ISPF option 3.4. Report a
  line "Lines left out" with the number and kind of data set.

<a id="dataset-lines"></a>
**Looking inside a long data set** (`dataset_lines`). An ordinary read returns only the start. This tool returns
the lines that hold a text, with their numbers and 3 lines around each, or the lines from a number on, up to 200.

- *Turn it on* together with `dataset_read`:
  `sh scripts/airgap/qualify_tools.sh --tools dataset_read,dataset_lines`.
- *It searches* what `dataset_read` may read, for 1 to 3 texts of 2 to 64 characters without wildcards; upper
  and lower case are the same. Passwords and keys stay hidden. *Known limit:* with a Turkish, Greek or Central
  European `ZOS_FTP_ENCODING`, `cp1252` or `iso8859-15` some accented letters are not found in the other case.
- *It reads from line 1* each time, for 8 s and up to `zos.max_log_scan_bytes` of [limits.yaml](#limits-file)
  (16 MiB, about 200,000 lines), and says when it stopped there. If that happens often, raise that limit or, for
  the time, `ZOWE_MCP_TIMEOUT_S`.
- *z/OS sees* one logon and one read for each search. The FTP server may log one that stops early as a transfer
  that did not end.
- *Test:* ask for a word far down in a listing that you know and compare the line number with ISPF. Then ask for
  a word that is not there: the answer must name the last line as looked through.

<a id="unix-files"></a>
**Text files of z/OS UNIX** (`uss_read`, `uss_list`; [ADR-0035](adr/0035-unix-files.md)). Off by default, and never tried with a real z/OS. **Everybody in the groups
can then read every text file, and see the names in every directory, that the z/OS user may read.** Only the [security product](#zos-no-lists) decides; no list names a path.

- *Turn them on* where `ZOS_READ_DATASET_ALLOWLIST=security-product` holds; validate refuses them otherwise. Ask the security team first which files the user can read, also through
  permissions for everybody: configuration files can hold passwords. Run `sh scripts/airgap/qualify_tools.sh --tools dataset_read,uss_read,uss_list`,
  add both names to `ZOS_READ_ENABLED_TOOLS` and `TOOL_RESEARCH_TOOLS`, and deploy.
- *Test* with these questions, and compare with `ls -l` and the file:
  1. "Show the file /etc/services": the answer names the code page. Try a file in EBCDIC and one in UTF-8.
  2. "What does the directory /etc hold?": look for links and names that begin with a dot, and report "Lines left out".
  3. A file that the user may not read, and one that does not exist: both must read as not available.
- *Wrong characters* mean another EBCDIC page. Over z/OSMF set `code_page`; over FTP it is IBM-1047, with a Hebrew `ZOS_FTP_ENCODING` IBM-424 first.
- *Limits* are those of `dataset_lines`.

<a id="site-tools"></a>
### Tools that the site wrote itself

Off by default ([ADR-0036](adr/0036-site-tools.md)). A model on site writes a small program in a GitLab project of its own, a person reviews it, and a person puts it live. The model starts from the guide that `site_tools.py new` writes, the person from [ten questions](site-tools-review.md). The program
chooses and sums up reads that Rosetta has; the agent makes them, with the user's rights. It runs in a pod of its own, `rag-site-tools`, which has no Secret and reaches nothing. Nothing in it
can stop the agent; nor a release, where the quota has [room for it](#site-tools-quota).

1. **Turn on.** Set `SITE_TOOLS_ENABLED=true` beside [tool research](#owui-tool-research) and run `airgap:validate` and `airgap:deploy`. There is no new image. The pod needs 100m CPU and
   256Mi, at most 2 and 1Gi ([sizes](#site-sizing-keys)). The 1Gi is fixed: four runs at a time fit into it.

   <a id="site-tools-quota"></a>**Room in the quota:** it takes this pod and, as for each deploy, one more agent pod. If there is less when the pod would
   come for the first time, both commands refuse with `E_QUOTA_SHORT` and the figures, and change nothing: have the quota raised, make pods smaller, wait for a running ingest, or
   turn the key off. Once the pod is there, or if a figure cannot be read, this is a notice and the deploy goes on, so it stops no repair and no way back.
   With too little room the rollout of the agent does not end.
2. **Put tools live,** after the merge, on the bastion, with DIR a clone of the project:

   ```sh
   git -C DIR fetch origin
   python3 scripts/airgap/site_tools.py deploy COMMIT DIR
   ```

   The pod runs the cases of each tool, for at most 120 s a tool. Those that pass replace the live ones as one set; of the others you see the file, the line and the correction. Only a commit that
   was the state of the default branch is taken, not one inside a merged branch. Within two minutes users have the tools.

   With `--qualify` it then takes an hour or more to see whether the tools [draw the model away](eval.md#site-tools-comparison) from ours; do that for a new tool or a changed description.
   A folder whose name does not begin with `site_` is no tool: if it looks like one, as `examples/` with a `tool.py`, it is named and left alone.
3. **Look.** `python3 scripts/airgap/site_tools.py status` says what is offered, what is not and why. Exit 0: every live tool is offered, or they are switched off.
4. **After each other release,** also on a way back, no such tool is offered until you run `deploy` again. The last line of `airgap:deploy` has the command; run it when `prove.sh` says PROVED. Only the release that judged the live set offers it at once when it comes back.
5. **Take away.** `site_tools.py deploy --none` takes all tools away, also while the pod does not run. `SITE_TOOLS_ENABLED=false` and a deploy remove the pod; the live set stays for when you turn it on again.

The two commands need `kubectl` or `oc` with the rights to run `exec` in pods and to write ConfigMaps, and the namespace from `NAMESPACE` or the operator file. Whoever has these rights can also
change the live tools without a review, so give them to nobody for this alone. `SITE_TOOL_GROUPS` keeps the tools to some [groups](#tool-groups).

<a id="site-tool-drafts"></a>
**Drafts on live data.** A model can try a tool before its review, with the rights of a person, the author, who lends them for at most 8 hours. **The model then sees what that person may read,** on the machine it
works on. Off until you name authors.

1. Set `SITE_TOOL_AUTHOR_GROUPS='CORP\tool-authors'` ([names](#user-group-names)), validate and deploy. The [signed group statement](#tool-groups) is needed.
2. In Open WebUI an admin creates a group with exactly the provider's name (Admin Panel, Users, Groups) and gives it, and no other, the permission for API keys. The group also needs [access](#owui-model-rows) to Rosetta – Medium, with which every draft is sent. Then the author signs in anew, which makes them a member.
   "API key creation is not allowed in the environment" means that they are in no group with the permission; there is no setting to change.
3. The author makes a key (Settings, Account) and runs this at a terminal on the machine of the model. The key is typed, stays in memory and is shown nowhere:

   ```sh
   python3 scripts/airgap/site_tools.py author --url https://OPENWEBUI_HOST --group GROUP --ca-file CA_FILE
   ```

   GROUP is a group on this machine that the author and the model's account are both in; the two accounts must not be the same. Leave `--ca-file` out where the machine trusts the address. The machine needs Linux on
   x86-64, Python 3.9 or later with PyYAML, and a clone of this release. Everybody may write to `/tmp`: where strangers have accounts, name a folder of the author's, which GROUP may enter, with `--socket` in both commands.
4. The model runs `python3 scripts/airgap/site_tools.py try FOLDER NAME=VALUE`. It prints the text and writes the reads as a case into `cases.yaml`, which then holds data of the site: all readers of the project see it.
   The case expects the tool's own text until somebody corrects it, and `review.md` says so. A corrected case is kept.
5. <a id="site-tool-drafts-off"></a>**Turn off,** and before a way back to a release without drafts: first an admin takes the permission for API keys from the group in Open WebUI, which ends its keys at once; an author who is an admin deletes their key. Check it while authors are still named: at the next `try` the author's program says that Open WebUI refused the key, or does not know it, and ends.

   Then remove `SITE_TOOL_AUTHOR_GROUPS` and deploy. In the other order the keys live on with no end and open more than before: their owners' settings, a personal model key among them. `airgap:deploy` without authors names a group's permission that is left. One given to all users it cannot see: Open WebUI has that in memory alone, until its pod is replaced, as this deploy does.

An author has one draft at a time and 30 an hour for each agent pod. The audit has each read under the author's name. A new key, or none, ends the old one at once.

| `status` says | What to do |
|---|---|
| The filter of system calls cannot be set | The pod needs a node with x86-64 and the seccomp profile `RuntimeDefault`, which `restricted-v2` gives. Ask the platform team which profile it gets |
| The pod reaches something, though its NetworkPolicy lets it reach nothing | The cluster does not act on the policy. A tool still has no network, for its process can open none. Tell the platform team |
| The agent does not reach the pod | Look at the pods of `rag-agent` and `rag-site-tools` and at NetworkPolicy `rag-site-tools` |
| Offered to nobody | The tool uses a read that `TOOL_RESEARCH_TOOLS` does not list |
| Paused | Three of its runs in ten minutes had to be stopped. It is tried again after 15 minutes; have it corrected |

### Further settings of the live tools

Each of these is a [site tunable](#site-tunables), off unless a default is given, and changes what the model is
told or may ask for. Before you turn one on, run the [qualification](eval.md#tool-research-qualification) with
the key off and with it on in the agent's environment. To go back, remove the line and deploy; set one that is on by default to `false`.

<a id="live-evidence"></a>
**Live reads as evidence** (on). The model may answer from a live read that no manual explains, instead of
declining. Such an answer stays an unverified draft, and a live read is never a citation
([contract](agent.md#live-evidence)). `ANSWER_OBSERVATION_EVIDENCE_ENABLED=false` turns this and the next one off.

<a id="tool-research-without-excerpts"></a>
**When the manuals have nothing** (on; off with `TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED=false`). A
question for which the manuals have nothing still makes live reads and is answered from them; when they bring no
text either, the usual no-evidence text follows the list of reads
([contract](agent.md#tool-research-without-excerpts)). It costs such a question up to `TOOL_RESEARCH_MAX_STEPS`
planning calls and their reads.

The [qualification](eval.md#tool-research-qualification) counts the rows of both. If only those rows fail with
your model, turn off the key that the table there names and run it again.

<a id="codes-read"></a>
**Codes that a read showed.** `TOOL_RESEARCH_CODE_LOOKUPS_ENABLED=true`. The manuals are searched before the live reads, so the entry of
a code that only a job's output shows can be missing from the answer. With this key up to four such codes are looked
up after the reads ([contract](agent.md#codes-read)). No model is asked. A job that ended well gives none,
unless it holds a dump. *Test:* ask why a known job failed, key off and on: with it the answer explains the code from the manual and cites the entry.

<a id="earlier-reads"></a>
**Earlier reads of the chat.** `TOOL_RESEARCH_EARLIER_READS_ENABLED=true`. In a follow-up the planning call also
gets the names of what earlier answers read, at most `TOOL_RESEARCH_EARLIER_READS_MAX` (1 to 24, default 12), so
that the user need not name a member again. It gets no earlier text and no further permission. Where the
security product decides, such a name counts as named by the user.

<a id="reads-per-step"></a>
**Several reads in one step** (proposed). `TOOL_RESEARCH_READS_PER_STEP` (1 to 8, default 1). Above 1 the model
may ask for several reads at once, which run together and each count against the limits above: a question with
many reads needs fewer planning calls. Try 3. In the `turn_calls` log line several tool entries then have the
same `step` ([turn record](agent.md#turn-record)). How many such further reads one agent pod has running, for
all users together:

| Key | Values (default) | How to choose |
|---|---|---|
| `TOOL_RESEARCH_ZOS_IN_FLIGHT` | 1 to 8 (2) | Twice this number for each pod, plus one for each question at once, must fit the FTP server's sessions for one user |
| `TOOL_RESEARCH_SEARCHES_IN_FLIGHT` | 1 to 8 (2) | Leave it, unless searches of the manuals wait |
| `TOOL_RESEARCH_SPLUNK_IN_FLIGHT` | 1 to 8 (1) | At most the gateway's 3 (or `max_concurrent_total`); reads above that come back as `busy` |
| `TOOL_RESEARCH_GITLAB_IN_FLIGHT` | 1 to 8 (1) | At most the gateway's 4 |

A z/OS read that hangs holds back the further z/OS reads of its pod until it ends; the log then says
`tool research zos read outlived its step and keeps its slot of further reads until it ends (N of K kept so)`.

<a id="source-call-times"></a>
**Where the time of the live reads goes.** This prints one line for each source: the calls, the median and the
slowest time, and the part that took most of it.

```sh
oc logs deploy/rag-agent --since=24h | oc exec -i deploy/rag-agent -- python3 -m rosetta.agent.turn_record
```

`oc logs deploy/...` reads one pod; with several use the pods' label. "Not stated" is time that no part covers.
A search that was refused and asked again shows as pauses; its `cause` is in the gateway's log
([logs](team-tools.md#gateway-runtime)).

<a id="tool-research-replan"></a>
**Planning a failed step again.** `TOOL_RESEARCH_REPLAN_ENABLED=true`. When the model's reply is malformed or
asks only for reads that are refused, it is told so and may plan once more; a second such step in a row ends the
reading. Each costs one planning call within the limits above. It has no effect while the next key is on.

<a id="tool-research-guidance"></a>
**Telling the model your z/OS names.** `TOOL_RESEARCH_GUIDANCE_ENABLED=true`. For a member of `ZOS_TOOL_GROUPS`
the planning call gets up to eight names of `ZOS_READ_LIBRARY_ALLOWLIST` and `ZOS_READ_DATASET_ALLOWLIST` that
fit the question, in your order: put the library that the system searches first at the front. After a wrong name
it is told what was wrong, with up to three close names; three such corrections in a question cost no read.

What may be read does not change, but the names stand in the agent pod's environment and in the prompts. With
`ZOS_READ_DATASET_ALLOWLIST=security-product` they come from the [site map](#site-map) alone. Test: ask for a
member of your own library by its kind, "prog00 from parmlib".

<a id="tool-research-notes"></a>
**Notes on long reads.** `TOOL_RESEARCH_NOTES_ENABLED=true`. Of a long read the planning call sees the start and
the lines that match, instead of the first 4,000 characters, and it may keep short notes that nobody else sees.
When the answer cannot hold every read whole, each gets a fair share with its matching lines. Planning replies
become a little longer. Test: ask about a member whose deciding line stands near its end.

<a id="investigation"></a>
**An investigation of one problem.** `INVESTIGATION_READS` (0 to 30, default 0, off) is the most reads of one
round. At the level High a user starts a message with the word `investigate`. The answer shows the possible
causes and each read as it happens and ends with a report. `more` starts the next round,
`more: look at the volume` steers it ([contract](agent.md#investigation)). It needs a live tool.

- *Time:* a round lasts for `TOOL_RESEARCH_DEADLINE_S` less the reserve and holds a request place for all of it.
  Raise the deadline, for example to 900 after the [long answer check](#long-answer-check).
- *Load:* one read at a time, at most 20 on z/OS, and up to 20 model calls. A Splunk search leaves one place of
  the gateway free; with `limits.max_concurrent_total: 1` a round gets none.
- *Test:* set 10 and ask about a past problem whose cause you know. Compare the lines of the report with their
  members, and read what is listed as not checked. A wrong cause with lines that fit it can still get the best
  word.

<a id="site-map"></a>
**A site map tells the model where your libraries are.** The file names your systems and their symbols, your
kinds of library in search order, members with stored command replies, and a few conventions. It permits
nothing: with lists a library must stand on them too, and where the security product decides it is the main
source of names.

1. Copy `docs/site-map.example.yaml`, whose comments say how to write it, to `site-map.yaml` beside `airgap.env`
   and put your names in. Take the symbols from `D SYMBOLS` on each system. A substring of a symbol is refused:
   give it a symbol of its own.
2. Set `SITE_MAP_FILE=site-map.yaml` and `TOOL_RESEARCH_GUIDANCE_ENABLED=true`. Keep the file as private as
   `airgap.env`.
3. Run `airgap:validate`. It names the place of an error. A `WARN` line names a symbol that a system does not
   define; such names are not used there.
4. Deploy and check it in the pod. The first form asks z/OS for nothing:

   ```sh
   oc exec deploy/rag-agent -c agent -- python3 -m rosetta.agent.site_map_check
   oc exec deploy/rag-agent -c agent -- python3 -m rosetta.agent.site_map_check --read --system SYSA
   ```

   `--read` lists each library once and needs `member_list` in `ZOS_READ_ENABLED_TOOLS`. After two libraries
   that were not given it stops and says how to go on, because such names count against a limit that all chats
   share: read one library that works first.
5. Ask "show me prog00 from parmlib": the list of reads shows the library.

<a id="site-map-naming"></a>
*Libraries that follow a pattern.* Under `naming` write the pattern once, such as `TOOLS.&SYSNAME..<product>.<kind>`, with your
products and kinds and what people call them. Each pair becomes a kind of library like those under `roles`, where an
exception of the same name wins. A library that a system does not have is an ordinary miss. It permits nothing either, and
an earlier release refuses a file with `naming`: take it out before you go back.

*What users see.* They need no full name: "the automation exec CHKSTC on SYSB" can be enough, in any language, and "what does
CHKSTC do on SYSB" has the model choose where to look. The answer names the library. They may write the kind of library alone. A full name is read as written, but the library that
a manual names (`SYS1.<KIND>`, or your `manual_names`) is replaced by yours, and the answer says so. The system
is the one named, else the last one named in the chat, else your `default_system`, else the answer asks; the
line under the reads states it.

*Trying several libraries.* Set `TOOL_RESEARCH_MAX_ZOS_CALLS` to 3 or more. When a question names no system and the libraries
of the first one do not hold a member, the model may go on to those of the next system; without a systems file each costs one
call, so raise the key by one for each further system. The answer says in which systems nobody looked. A library that was read before does
not count against the limit on [refused names](#zos-no-lists) until three members in a row were not given from
it.

*Your own tools.* A [tool that the site wrote](#site-tools) may ask for the symbols and libraries of a system that its user may
read, and can put them into its answer ([how](adr/0036-site-tools.md#the-site-map-as-a-read)).

*Daily facts.* With `facts` in the file the model reads the members in which a job of yours stores the replies
to `D IPLINFO`, `D SYMBOLS` and the like, and the answer says how old the reply is. Rosetta issues no command.
The z/OS user needs READ to that library.

<a id="site-map-sources"></a>
*Sources of programs* (decided 2026-12-28 by the coordinator under the maintainer's delegation). `sources`, optional at a role of load libraries, names the roles
whose libraries hold the sources of its programs, at most 8, the best first. The [map of a step](#program-map)
then names the source members of each program, and it opens programs only from libraries with this field;
programs of other libraries, for example a vendor's, are named and not opened. Without the field at any role
every program is opened and no source is named.

*Measure it:* [score the first read](eval.md#site-map-first-read) with your own questions before and after. Off:
remove `SITE_MAP_FILE` and deploy.

<a id="tool-research-follow"></a>
**A job together with the members it uses.** `TOOL_RESEARCH_FOLLOW_ENABLED=true`, with `dataset_read` listed.
One read of a question may bring a member and the procedures, INCLUDE, control, LOADxx, IEASYSxx and REXX
members that it uses ([what is followed](agent.md#members-together)). The answer lists each name, where it
stands and whether the model got it in full, in part or not. If many are left out for space, ask about one
procedure of the job.

- *Load:* up to 12 reads one after another, each with its own logon, counted as one z/OS call; a question makes
  at most 20 z/OS and 30 live reads. It ends at the first refused logon and the second refused name. Set
  [`ZOS_FTP_MAX_SESSIONS`](#zos-session-cap) with it, for example to 2: nothing else limits all questions
  together.
- *Where the security product decides,* list `member_list` in `TOOL_RESEARCH_TOOLS` and `ZOS_READ_ENABLED_TOOLS`
  too; without it the call stops after two members that were not given.
- *Time:* the members share `TOOL_RESEARCH_STAGE_BUDGET_S` with the planning. Raise it when names are often
  listed as not reached.
- With a [site map](#site-map) your PROCLIB libraries, REXX members and system symbols are found too.
- *Test:* ask "which control members does the job in YOUR.JCL(JOBNAME) use?" and compare the list with the job.
  `tool research follow call failed` in the log: the following failed and the answer uses the one member.

<a id="tool-research-plan-effort"></a>
**The effort of planning.** `TOOL_RESEARCH_PLAN_EFFORT` (`lowest`, `low`, `medium`, `high`, `xhigh`; default
`lowest`) is the reasoning effort of the planning calls alone. It must be one of `LLM_REASONING_EFFORTS` and
cannot be set with `LLM_EFFORT_TRANSPORT=none`. A higher one takes longer and more output: when answers end
their reading with `plan_timeout`, `plan_length` or `malformed_reply`, raise `TOOL_RESEARCH_STAGE_BUDGET_S` and
`TOOL_RESEARCH_PLAN_MAX_TOKENS` (32 to 32768, default 8192). Each change needs a new qualification; the receipt
states `plan_effort`.

### Running, upgrading and removing

<a id="openwebui-shutdown"></a>
**When the pod stops** it first finishes the answers being written: about 7 s when there is none, at most 300 s
as shipped (the longest turn plus 30 s). There is one pod, so nobody can open the pages until the new one is
ready; `airgap:deploy` says so and waits. A [chat summary](agent.md#chat-auto-compact) that was cut off is made
after the next answer. To stop at once and lose the answers being written:
`oc -n "$NAMESPACE" delete pod -l app=rag-openwebui --grace-period=1`.

<a id="openwebui-automations-off"></a>
**Scheduled prompts and the calendar are off,** because they would ask a model with nobody there and the
retention purge does not know their tables ([ADR-0007](adr/0007-open-webui-docs-front-end.md)). Those made under
an earlier release stop without a notice to their owner; nothing is deleted. This counts them for each owner, by
e-mail address, and changes nothing:

```sh
oc -n "$NAMESPACE" exec deploy/rag-openwebui -c chat-purge -- python3 -I -c '
import sqlite3
db = sqlite3.connect("file:/app/backend/data/webui.db?mode=ro", uri=True)
for what, rows in (("scheduled prompts", "automation WHERE is_active"), ("calendar events", "calendar_event WHERE NOT is_cancelled")):
    print(what + ":", db.execute("SELECT (SELECT email FROM user WHERE id = user_id), count(*) FROM " + rows + " GROUP BY user_id").fetchall() or "none")'
```

To keep them, run
`oc -n "$NAMESPACE" set env deploy/rag-openwebui -c openwebui ENABLE_AUTOMATIONS=true ENABLE_CALENDAR=true`
after each `airgap:deploy`. The pod restarts, and a prompt that came due meanwhile runs at once.

**Patch policy.** The maintainer brings in a new Open WebUI release about monthly
([ADR-0007](adr/0007-open-webui-docs-front-end.md), P1). When a published High or Critical advisory affects the
running version and no qualified import has fixed it after 14 days, switch the pages off as below until one is deployed.

**Rollback (K1).** `OPENWEBUI_ENABLED=false` and `airgap:deploy` remove the pages. The claim
`rag-openwebui-data` stays, and nothing purges it meanwhile. To retire the pages for good delete it:
`oc delete pvc rag-openwebui-data`. A newer Open WebUI changes the database at its first start, and an older one
cannot read the result: [copy it out](#owui-copy-out) before such an upgrade and [restore it](#owui-restore) to
go back.

<a id="owui-copy-restore"></a>
**Copy-out and restore across a database change.** A is the running release, B the upgrade. Run both blocks on
the bastion with `NAMESPACE` as in A's `airgap.env` and `A_WORKSPACE` the path of A's workspace, which the
[upgrade runbook](install_and_ops.md#upgrade-and-recovery-runbook) keeps. Namespace-admin rights are enough. The
copy holds chat text: leave it in that workspace (mode 0600), inside the enterprise, and delete it when the
upgrade is signed off, at the latest after `OPENWEBUI_RETENTION_DAYS`.

<a id="owui-copy-out"></a>
**Copy out** (upgrade runbook step 3, right before B's `airgap:deploy`; Open WebUI stays down until B's deploy
starts it):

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

- If anything fails, stop and resume A: `oc -n "$NAMESPACE" delete pod rag-openwebui-copy --ignore-not-found`,
  then `oc -n "$NAMESPACE" scale deploy/rag-openwebui --replicas=1`.
- If `rag-openwebui` still shows 0/0 after B's deploy, run the same scale command.

<a id="owui-restore"></a>
**Restore** (on the way back to A, right before A's `airgap:deploy`; the upgrade runbook says when):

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

If a step fails, do not deploy A: it cannot start on a partly restored database. Repeat the restore from the
start; it empties the volume first. Then run A's `airgap:deploy` from A's workspace. When Open WebUI ends with
"Can't locate revision" the restore is incomplete: repeat it.

### Proxy, admin key and shared prompts

<a id="owui-proxy"></a>
**Allow-list proxy.** Open WebUI hides some features only in its pages; their addresses, uploads for example,
still work. So the nginx container `proxy` is the only way into the pod. It admits the paths of
`charts/rosetta/files/openwebui/proxy.nginx.conf` and answers every other one with `403 denied`; it keeps no
access log. Files, knowledge, audio, video, comments, notifications, sharing folders and changing prompts are
refused. Chat folders work, but a folder's own system prompt has no effect. When a page fails on a refused path,
decide first whether that feature is wanted.

**Site acceptance,** with `$C` the session cookie of a signed-in user and `$H` the Route host. Every request
must return `403` (`400` for the null byte) and store nothing:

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

Then open a chat: each Rosetta model must answer.

*At each import of a new Open WebUI* go through the list again. Sort the routes of the new release (`main.py`,
`include_router`) into those that the server itself refuses while a feature is off and those that only the pages
hide, and put that table into the pull request. Never admit one of the second kind for a feature that is off. Run
`tests/test_openwebui_proxy_nginx.py` and the requests above, then click through sign-in, chat, the admin pages
and the Pipe's installation to find a path that the pages newly need.

**Admin API key (installer).** The deploy installs the docs Pipe and the shared prompts with `admin-api-key`.
Such a key works only on `/api/v1/functions` and `/api/v1/prompts`, with a [menu of models](#model-menu) also on
`/api/v1/models`, and users cannot create one. You may delete
it after an install, but put one back before each upgrade: without it the old Pipe and prompts stay, and the
deploy says so. While [authors of site tools](#site-tool-drafts) are named, it works only inside the pod, where the installers
run; a script of your own that sends it through the Route gets 403.

<a id="owui-shared-prompts"></a>
**Shared prompts** are the `/` commands of the chat, up to 50, in `charts/rosetta/files/openwebui/prompts.json`:
`{"prompts": [{"command", "name", "content"}]}`. A command is lower-case words joined by hyphens, a content
plain text of up to 4,000 characters. Edit the file and deploy, which names an entry that breaks a rule; an
empty list removes them all. Without the admin key it prints `shared prompts NOT provisioned`.

With [goals](#goals) on, the deploy adds eight commands for tasks from `goal_prompts.json` beside it: `goal`,
`steer`, `progress`, `stop`, `resume`, `tasks`, `delete` and `help`. Leave these names free in your file.

Nobody can write a prompt in the browser, not even an admin: a stored prompt could run a script in another user's browser, so the
proxy admits such calls from inside the pod only. So a prompt that the deploy did not make is older than the proxy. It is left alone.
When it holds a command that the deploy wants, the deploy names the command and stops, with the new release already answering. If you
added the command to the file, choose another. Else delete the old prompt from inside the pod with the admin key, by the
installer's calls: `GET /api/v1/prompts/list?page=1` shows its id, `DELETE /api/v1/prompts/id/<id>/delete` removes it. Then deploy again.

<a id="tool-groups"></a>
## Who may use a live tool: one group list for each source

This section says how to give people access to z/OS, Splunk and GitLab through Rosetta, and how to take it away.
One key for each source names the Open WebUI groups whose members may use it:

| Source, when it is on | Key |
|---|---|
| `ZOS_READ_ENABLED=true` | `ZOS_TOOL_GROUPS`, or `groups` of each entry of the [systems file](#systems-file) |
| `SPLUNK_GATEWAY_ENABLED=true` | `SPLUNK_TOOL_GROUPS` |
| `GITLAB_GATEWAY_ENABLED=true` | `GITLAB_TOOL_GROUPS` |

A key holds up to 8 [group names](#user-group-names), separated by commas:
`SPLUNK_TOOL_GROUPS='CORP\mainframe-team'`. Unset, it permits nobody. Sign-in (`OPENWEBUI_OIDC_ALLOWED_ROLES`)
may be wider: the others are answered from the manuals. `SITE_TOOL_GROUPS` is another kind of key: it only narrows who gets the [tools that the site wrote](#site-tools).
Unset, everybody has them
who may use every source that the tool reads. `SITE_TOOL_AUTHOR_GROUPS` names who may [try a draft](#site-tool-drafts); unset, nobody may.

- *Admins:* every value of `OPENWEBUI_OIDC_ADMIN_ROLES` must be in the key of each source that is on, also when
  no group has that name, because an admin can install code in the pod and so reach any tool.
- *Chats with live text* stay with their owner until the [purge](#chats), also after the owner has left the
  group. While a source is on for only some of those who sign in, chat sharing is refused, earlier links
  included. A member can still copy what they read, and an admin can read the database.

**Site procedure,** before you open sign-in to people outside the group:

1. *Groups.* Prove the group claim with a test account ([group names](#user-group-names)). As an Open WebUI
   admin create each group under Admin > Users > Groups with exactly the name that the claim sends. Sign-in
   never creates a group; it puts a member in at their next sign-in.
2. *Secret,* for the signed statement of a user's groups ([how](agent.md#user-groups)); its value is used for
   nothing else:

   ```sh
   openssl rand -hex 32 | tr -d '\n' | oc -n "$NAMESPACE" create secret generic rag-group-statement --from-file=statement-key=/dev/stdin
   ```
3. *Keys.* Set them, take out `ZOS_READ_APPROVED_ROLES`, `SPLUNK_GATEWAY_APPROVED_ROLES`,
   `GITLAB_GATEWAY_APPROVED_ROLES` and `TEAM_TOOLS_GROUP_ID`, and run `airgap:validate` and `airgap:deploy`.
   Leave sign-in as narrow as it was.
4. *Earlier shares.* If chat sharing was ever on, have members delete their shared links: a chat shared for
   joint use stays open to the other person under its own address.
5. *Test* with two accounts that are no admins. Inside the group, a question about something live lists its
   reads, and one that names a data set opens with the `z/OS read of` line. Outside, the same questions are
   answered from the manuals, the agent's log has `"action":"tool_permission","outcome":"refused"` with
   `not_in_group`. If the inside account gets `no_groups`,
   the `user_groups` line beside it has the [reason](agent.md#user-groups).
6. *Open sign-in* to the others.

**Take access away at once.** For one person see "Cut access at once" under [group names](#user-group-names).
For everybody run `oc scale deploy/rag-mcp-ftp --replicas=0` (or `rag-splunk-gateway`, `rag-gitlab-gateway`;
with a systems file `rag-mcp-ftp-<entry>` for each). Then take the source's tools out of `TOOL_RESEARCH_TOOLS`, set
its `*_ENABLED=false` and deploy: with a tool still in the list the deploy is refused, and without this deploy the
next one would start the source again.

<a id="manual-access"></a>
## Who may read which manuals

**Off by default: every user may read every document.** `MANUAL_ACCESS_FILE=manual-access.yaml` names a file beside `airgap.env` that
limits this by group ([ADR-0037](adr/0037-document-access.md)). Each document has one [label](ingest.md#access-labels), from its folder in
the corpus, and the file gives each label its [groups](#user-group-names):

```yaml
# group names in single quotes
everything: ['CORP\rosetta-team']          # every label, also one that is not named below
labels:
  shared: ['CORP\operations', 'CORP\team-b']
  team-b: ['CORP\team-b']
```

- **What the file does not grant is closed.** A document in no listed folder has the label `everyone`, a name like any other: without a
  line for it, only `everything` reads the document. [House guidance and approved scripts](#script-places) need a label that every group has.
- **`everything`** is for operators, and every role of `OPENWEBUI_OIDC_ADMIN_ROLES` must be there, because an admin can join any group.
- **No proof, no answer.** A user whose groups cannot be [proved](agent.md#user-groups) gets a fixed text, never an answer from fewer
  manuals. Every other caller of the agent is refused too. [To ask as an operator](#manual-access-ask), sign.
- **Chats are not shared,** earlier links included. A colleague sees a [goal](#goals) only if they may read each document it used; one
  from before the switch is seen by `everything` only.
- **It does not hide** that a word is common (the ranking counts closed passages too), names in the site map and the systems file, or
  anything from people who reach the keys, the volumes, the stored feedback or the nightly evaluation.

<a id="manual-access-on"></a>**Switch it on:**

1. *Proofs.* Set up the groups and the Secret as for [live tools](#tool-groups), steps 1 and 2. For two weeks count the log lines
   `"user_groups"` with `refused` of the agent pods. Each would have been a question without an answer: remove the
   [cause](agent.md#user-groups) first. Where no live tool uses the groups yet, nothing is counted: then start with a file in which every group reads every label.
2. *Labels.* List the folders in `access-labels.conf` and run an ordinary ingest ([how](install_and_ops.md#adding-documents)).
3. *File.* Write it, set the key and run `airgap:validate`. It refuses a faulty file and prints the [table](#manual-access-table):
   correct what it notes.
4. *Deploy,* then run `airgap:smoke`, which also compares the clocks of Open WebUI and the agent pods. An old agent pod answers without
   the limit until it has ended, and the deploy waits for that. Let new limited groups sign in only now.
5. *Ask as each limited group* ([how](#manual-access-ask)), and as `everything`, twenty questions of its people: the open documents must
   come in about the same order, and no closed one.
6. *Ask as a person.* A test user of each limited group asks for ten closed documents by title, number and content. Nothing of them may
   be in an answer, a source or a goal.

<a id="manual-access-table"></a>**Who reads what now:** `sh scripts/airgap/manual_access.sh` prints each label of the serving index with its
documents and groups, labels that only the file or only the index knows, and groups that Open WebUI does not have or has twice. With a
label behind it, the command lists that label's documents, because a wrong folder does not show in a number.

<a id="manual-access-ask"></a>**Ask as an operator,** from the agent pod. Without `--as` you read everything:

```sh
oc -n "$NAMESPACE" exec deploy/rag-agent -- python3 -m rosetta.tools.signed --as 'CORP\team-b' \
  http://localhost:8080/v1/search '{"query": "a few words"}'
```

| To change | Do | It counts |
|---|---|---|
| who reads a label | change the file, validate, deploy | when the last old agent pod has ended; after a failed rollout the old file still counts |
| a person's groups | Open WebUI, or the identity provider | from the next question, or the next [sign-in](#user-group-names); a goal at work keeps the old ones for up to 24 hours |
| a document's label | `access-labels.conf` and an ordinary ingest | from the switch; after `"result": "outdated"` run it once more |
| one document, at once | no quick way: take the line of its label out of the file, which closes the whole label | as in the first line |

After you closed a document, a [goal](#goals) that had read it keeps the label it had. Who may open the goal and read that label still sees
what it took from the document, for up to 30 days after the goal's last order. Only the goal's owner can delete it before, no operator: ask
them. To close it at once, take the line of the old label out of the file and deploy; that closes all documents of this label. What a person
was shown stays in their chat until the [purge](#chats).

<a id="manual-access-off"></a>**Off, and back.** Take the key out and move the file away from `airgap.env`. Then `airgap:validate` and `airgap:deploy` refuse, until you
run each once with `MANUAL_ACCESS_OFF_CONFIRMED=true` before the command. Then everybody reads everything. [Going back](install_and_ops.md#going-back) to an
older index refuses (`E_REPOINT_OPENS`) when a document would open to more groups or come back; `--documents-open-ok` accepts that. When
only the running agent still has the limit, because the key was lost, going back refuses as the deploy does. **An older release knows no
limit:** before you go back to one, take the limited groups out of `OPENWEBUI_OIDC_ALLOWED_ROLES`, deploy, and wait until their sessions have ended.

<a id="one-agent"></a>
## One agent: upgrade from a release with Team models (decided 2026-12-27)

A Team model was a second way to Splunk and GitLab: a plain model in Open WebUI that called a gateway past the agent. It is
gone ([ADR-0010](adr/0010-team-tools-on-open-webui.md#amendment-accepted-2026-12-28-one-agent-no-team-model)). Rosetta itself reads both sources, for the same
groups. A site with neither gateway changes nothing but `TEAM_MODEL_EGRESS_*`, when they are set.

**Before the upgrade,** in a copy of `airgap.env`; keep the old file with the old release:

1. *Remove eight keys:* `TEAM_MODEL_EGRESS_CIDRS`, `TEAM_MODEL_EGRESS_PORT`, and of each gateway `*_GATEWAY_AUTH_MODE`,
   `*_GATEWAY_IDP_EGRESS_CIDRS` and `*_GATEWAY_IDP_EGRESS_PORT`. While one is set, the configuration check, `airgap:load`,
   `airgap:validate` and `airgap:deploy` stop before any change and name it.
2. *The CA of your identity provider.* With Team models on and `GATEWAY_CA_CONFIGMAP` set, Open WebUI trusted that bundle for
   the sign-in too, and the earlier release refused `OPENWEBUI_IDP_CA_FILE` beside it. It no longer reads the bundle. When a CA
   of your own issued the provider's certificate, set `OPENWEBUI_IDP_CA_FILE`, or nobody can sign in. Validate and deploy only
   warn. Try the file before the deploy, from a host that reaches the provider:
   `curl --cacert <file> --capath /dev/null -fsS -o /dev/null <OPENWEBUI_OIDC_PROVIDER_URL> && echo OK`.
3. *For each gateway that is on,* list a tool that reads through it and set its keys ([Splunk](#owui-splunk-search),
   [GitLab](#owui-gitlab-reads)). When only the Team model used it, this means [tool research](#owui-tool-research) for the first
   time, and for Splunk the long answer check. Until then set `*_GATEWAY_ENABLED=false`.
4. *Splunk templates:* those without `offer_to_agent` are offered to nobody. [Mark](team-tools.md#splunk-agent-templates) the ones
   that people need.
5. *The gateway's file* may stay as it is: `auth`, `token_exchange` and the limits for one user are no longer read, and
   `airgap:validate` says so. Leave them in until the release is accepted.
6. *Tell the members:* they ask Rosetta. An old chat with a Team model opens, keeps its text and goes on with the member's default model. A tab that was open before says "Model not found" until it is loaded again.

**After it,** once the release is accepted. Until then keep the Secret keys, because the way back needs them.

1. As an admin, delete the rows whose id starts with `team` ([step 8 there](#owui-model-rows)). A row that stays cannot answer: Open WebUI has no
   connection to a model, and the network rules let it reach neither LiteLLM nor a gateway.
2. Have the LiteLLM key of Open WebUI revoked, and take `openwebui-llm-api-key` out of the Secret named by
   `GATEWAY_API_KEY_SECRET`.
3. Take `bearer-secret` and `token-exchange-client-secret` out of the gateways' Secrets.

**Way back.** Deploy the earlier release from its own folder with its own `airgap.env` and its own copies of the files that it
names. The new `airgap.env` does not fit it: a gateway without its retired keys, `OPENWEBUI_IDP_CA_FILE` beside a Team model, or
a key that only the new release knows, each stops it before any change. With `oidc` a gateway's file needs its `auth` block, with
`bearer` its Secret needs `bearer-secret`, also without Team models. Those answer again when their rows and Secret keys are still there.

<a id="splunk-gateway-deploy"></a>
## Team tools: Splunk gateway (ADR-0015)

This section switches on the [Splunk gateway](team-tools.md#splunk-gateway): the pod `rag-splunk-gateway` on the agent image, through which the Docs chat can search
Splunk and which can only read. `SPLUNK_GATEWAY_ENABLED` is off by default.

**Who may use it.** The agent is the gateway's one caller, with the Secret that `TOOL_RESEARCH_SPLUNK_SECRET` names. It asks for the members of [`SPLUNK_TOOL_GROUPS`](#tool-groups) and nobody else, once `TOOL_RESEARCH_TOOLS` lists `splunk_search` ([the tool](#owui-splunk-search)); without a listed tool the gateway is refused.

The gateway accepts connections from the agent only, and connects only to DNS and `SPLUNK_EGRESS_CIDRS`. `airgap:validate` and `airgap:deploy` check keys, files and Secrets before any change.

**Setting it up.** Steps 1 to 3 need the Splunk owner and the platform team.
1. **Splunk side (Splunk owner).**
   - A dedicated user with one role: search on exactly the team's indexes, no write capabilities, and the capability `mcp_tool_execute`. An encrypted MCP token for it from the Splunk MCP Server app, with an expiry date.
   - *Quota.* Every search runs as this user, so the role's `srchJobsQuota` (Splunk's default 3) covers all callers. The gateway runs `limits.max_concurrent_total` searches at once (3), and the agent follows it. To allow more, set the key below the quota, with room for every
     dashboard and alert that runs as this user, and raise `limits.rate_per_minute_total` (60) with it: the agent may use 60 a minute.
   - The owner confirms that every member of `SPLUNK_TOOL_GROUPS` may search these indexes with their own account. Write it down, and ask again when the team or the indexes change. If it does not hold, stop.
2. **CA bundle.** The PEM certificates of the CA that issued the management port's certificate, as a file named by `SPLUNK_GATEWAY_CA_FILE`.
3. **Egress.** `SPLUNK_EGRESS_CIDRS` and `SPLUNK_EGRESS_PORT` (8089) for the management port. When a target is a Service in the cluster, give the addresses and the port of its pods, not of the Service.
4. **Secrets.** The Secret named by `SPLUNK_GATEWAY_SECRET` with `splunk-mcp-token` (the command is in `airgap.env.example`), and the agent's, of [the tool](#owui-splunk-search). After a change of the token restart `deploy/rag-splunk-gateway`.
5. **Gateway configuration.** Start from [the example](../deploy/gateways/splunk-gateway.example.json), keep the file at the site and name it in `SPLUNK_GATEWAY_CONFIG_FILE` ([all keys](team-tools.md#splunk-gateway)):
   - `backend`: `base_url`; `ca_file` exactly `/etc/mainframe-rag/splunk-gateway/ca-bundle.crt`; `allowed_indexes`; the [templates](team-tools.md#splunk-templates) and the macros that they call. The site probe (step 8) says whether another key needs a change.
6. **Groups.** Set `SPLUNK_TOOL_GROUPS` and create the Secret `rag-group-statement`: steps 1 to 4 of [who may use a live tool](#tool-groups).
7. **Enable.** Set `SPLUNK_GATEWAY_ENABLED=true` together with the keys of [the tool](#owui-splunk-search), and let `SPLUNK_TOOL_GROUPS` name only the admins' group until step 8 passes. Then run `sh scripts/tools/run-task.sh airgap:validate` and `sh scripts/tools/run-task.sh airgap:deploy`. A gateway that is not ready after 330 seconds (or `deploy.rollout_wait_s` in the [limits file](#limits-file), when longer) fails the deploy at its end; everything else is
   then deployed, and a later deploy completes it. A pod that restarts writes its reason in one line of `oc logs deploy/rag-splunk-gateway`, `{"action":"splunk_gateway_start","decision":...}` ([what to do](team-tools.md#splunk-gateway)).
8. **Site probe.** In the running pod:

   ```sh
   oc exec deploy/rag-splunk-gateway -- python3 -m rosetta.gateways.splunk \
     --site-probe --receipt /tmp/splunk-probe.json
   ```

   When the pod does not start, in a copy that keeps its label, so that it may reach Splunk *(not yet tried at a site)*:

   ```sh
   oc debug deploy/rag-splunk-gateway --keep-labels=true -- \
     python3 -m rosetta.gateways.splunk --site-probe
   ```

   Read every line, because a check that is only `inconclusive` still ends with 0 ([checks and exit codes](team-tools.md#splunk-site-probe)). Repeat steps 5, 7 and 8 until none fails:
   - `splunk.initialize`: address, CA, egress or token (`upstream_…`), or a server that speaks another protocol (`protocol_unsupported`).
   - `splunk.startup_check`: `tool_name`, `query_argument` or `extra_arguments`; the last line shows what the server's tool takes.
   - `splunk.macros`: the macro that is named, or `macro_source`.
   - `splunk.result_shape` `rows_not_found`: `result_source` and `result_path`, from the answer's keys in the last line.
   - `splunk.comment`: `attribution_comment` `false`. Then only the gateway's log says who searched.
   - `splunk.search_prefix` `prefix_mismatch`: the other value of `search_prefix`. `no_events` means that the first index had none in the last 24 hours.
   - `splunk.composed_search`: first the checks above it.
9. **Go back.** Take `splunk_search` and `splunk_explore` out of `TOOL_RESEARCH_TOOLS`, set `SPLUNK_GATEWAY_ENABLED=false` and run `airgap:deploy`: the gateway goes. The documents are unaffected.
10. **Before members use it:** the probe passes and its receipt is kept; the confirmations and the quota of step 1 are on record; `https://<OPENWEBUI_HOST>/api/v1/tasks/config` answers 403; and the data owner agrees that Splunk answers stay in the chats of those who asked.

<a id="splunk-agent-site-template"></a>
**From a search to a template,** with invented names:
1. Take the search as you run it: `(index=app_batch OR index=app_online) earliest=-4h ((sourcetype="batch:end" smf.JOB="PAY#01") OR (sourcetype="online:abend" TRANID="TX01")) | eval feed=... | stats count AS abends BY feed`.
2. Take out `index=` and `earliest=`, which the gateway writes, and put each value that changes in braces, inside double quotes, with its [type](team-tools.md#splunk-templates).
3. Save it as `abends_by_feed.json`:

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
4. [Check it](team-tools.md#splunk-check-templates). The first command needs the project's Python environment and no cluster. The second also runs the example, in the gateway pod and by the deployed configuration, so first add a new index or macro to the gateway's file and deploy:

   ```sh
   PYTHONPATH=src .venv/bin/python -m rosetta.gateways.splunk --check-templates abends_by_feed.json
   oc exec -i deploy/rag-splunk-gateway -- \
     python3 -m rosetta.gateways.splunk --check-templates - --run < abends_by_feed.json
   ```

   Repeat until it is right and fast.
5. Add it to `backend.templates`, check the whole file the same way and deploy. Then ask a question that needs it.

`offer_to_agent` gives it to [the agent](team-tools.md#splunk-agent-templates) too: mark only templates whose every result all members of `SPLUNK_TOOL_GROUPS` may read. `default_earliest`, for example `-4h`, is the start that most questions need, and the agent's planner is told it: the shorter the range, the faster the search. The agent, and `rag-goals` with goals on, read templates at their start, so restart them after the
gateway is ready; [its log](team-tools.md#splunk-agent-templates) names those that it could not use. For counts over a long time, a [counting template](team-tools.md#splunk-counting-templates) is faster.

<a id="gitlab-gateway-deploy"></a>
## Team tools: GitLab gateway (ADR-0014)

This section switches on the [GitLab gateway](team-tools.md#gitlab-gateway): the pod `rag-gitlab-gateway`, through which the Docs chat reads the site's GitLab with one team token and changes nothing. `GITLAB_GATEWAY_ENABLED` is off by default. It works alone or beside Splunk's gateway.

Who may use it and the network rules are as [for Splunk](#splunk-gateway-deploy), with `GITLAB_TOOL_GROUPS` for the groups, `TOOL_RESEARCH_GITLAB_SECRET` for the agent's Secret and `GITLAB_GATEWAY_EGRESS_CIDRS` for GitLab's addresses. The agent uses it when `TOOL_RESEARCH_TOOLS` lists
a GitLab tool.

**Setting it up.** Step 1 needs the owner of the GitLab group, steps 2 and 3 the platform team.
1. **GitLab side.** A group access token on the team's group with the role Reporter, the scope `read_api` only, and an expiry date. The owner confirms that every member of `GITLAB_TOOL_GROUPS` may read every project of step 5 with their own account. Write it down, and ask again when the team or the
   projects change. If it does not hold, stop.
2. **CA bundle.** The PEM certificates of the CA that issued GitLab's certificate, as a file named by `GITLAB_GATEWAY_CA_FILE`.
3. **Egress.** `GITLAB_GATEWAY_EGRESS_CIDRS` and `GITLAB_GATEWAY_EGRESS_PORT` (443). For a Service in the cluster, give the addresses of its pods.
4. **Secrets.** The Secret named by `GITLAB_GATEWAY_SECRET` with `gitlab-token` (the command is in `airgap.env.example`), and the agent's, of [the tools](#owui-gitlab-reads). After a change of the token restart `deploy/rag-gitlab-gateway`.
5. **Gateway configuration.** Start from [the example](../deploy/gateways/gitlab-gateway.example.json), keep the file at the site and name it in `GITLAB_GATEWAY_CONFIG_FILE` ([all keys](team-tools.md#gitlab-gateway)):
   - `limits`: keep `tool_timeout_s` (30) above `backend.max_job_log_read_s` (20);
   - `backend`: `base_url`; `ca_file` exactly `/etc/mainframe-rag/gitlab-gateway/ca-bundle.crt`; `allowed_groups` and `allowed_projects`, only what step 1 confirmed.
6. **Groups.** `GITLAB_TOOL_GROUPS`, as in Splunk's step 6.
7. **Enable.** Set `GITLAB_GATEWAY_ENABLED=true` together with the keys of [the tools](#owui-gitlab-reads), with the admins' group alone as in Splunk's step 7. Then run `sh scripts/tools/run-task.sh airgap:validate` and `sh scripts/tools/run-task.sh airgap:deploy`. As for Splunk, a gateway that is not ready in time fails the deploy at its end. The reason is in
   `oc logs deploy/rag-gitlab-gateway`, in the line `{"action":"gitlab_gateway_start","decision":...}` ([what it means](team-tools.md#gitlab-gateway)).
8. **Site probe.** With a job that has a long log, and an issue whose labels or state changed:

   ```sh
   oc exec deploy/rag-gitlab-gateway -- python3 -m rosetta.gateways.gitlab \
     --site-probe --job <allowlisted project>:<job id with a long log> \
     --issue <allowlisted project>:<iid with label or state changes> \
     --receipt /tmp/gitlab-probe.json
   ```

   When the pod does not start: `oc debug deploy/rag-gitlab-gateway --keep-labels=true -- python3 -m rosetta.gateways.gitlab --site-probe` *(not yet tried at a site)*. The receipt has counts and codes, no names or text. It ends with 0 when no check failed, 1 when one failed, 2 for a wrong configuration or target,
   3 for an unexpected error. Read every line, and repeat steps 5, 7 and 8 until none fails:
   - `gitlab.token_scopes`: issue the token again with `read_api` only.
   - `gitlab.version` `inconclusive`: GitLab is not version 17, with which the gateway was made; somebody has to decide.
   - `gitlab.job_trace_stream`: raise `max_job_log_read_bytes` or `max_job_log_read_s`, or check the egress.
   - `gitlab.issue_notes_filter` `filter_refused`: `list_issue_notes` does not work here. Take it off `TOOL_RESEARCH_TOOLS` and report it.
9. **Go back.** Take `read_file`, `read_job_log`, `search_code`, `list_repository_tree`, `list_pipelines`, `list_pipeline_jobs`, `list_issues`, `get_issue`, `list_issue_notes`, `list_commits`, `list_merge_requests`, `get_merge_request`, `get_merge_request_diffs` and `list_projects` out of `TOOL_RESEARCH_TOOLS`, set `GITLAB_GATEWAY_ENABLED=false` and run `airgap:deploy`.
10. **Before members use it:** Splunk's step 10, with the confirmation of step 1 here.

<a id="zos-read-deploy"></a>
## Read-only z/OS dataset reads: the FTP bridge (ADR-0012)

The bridge lets the Docs chat read named z/OS data sets, library members and job output, read-only
([how an answer uses them](agent.md#source-observations)). It is off by default. The decision and its
reasons are in [ADR-0012](adr/0012-zos-dataset-read-pilot.md).

`ZOS_READ_ENABLED=true` deploys one pod, `rag-mcp-ftp`, on the agent image, so it needs no further image. Only agent
pods reach it (Service `rag-mcp-ftp`, port 8081, no Route); it reaches only DNS and `ZOS_FTP_HOST_IP`. It contacts
z/OS only when a question needs a read, never at start; with [jobs](#zos-jobs) also 10 minutes after it (proposed 2026-12-26) and then every 6 hours, to delete old results. Who may read is [`ZOS_TOOL_GROUPS`](#tool-groups). For
several z/OS systems, use the [systems file](#systems-file).

| Key in `airgap.env` | Default | What it does |
|---|---|---|
| `ZOS_READ_ENABLED` | `false` | `true` deploys the bridge; [switching it off](#zos-read-off) |
| `ZOS_READ_DRY_RUN` | `false` | `true`: the agent plans and logs each read and never calls the bridge; the probes still work. For the first set-up |
| `ZOS_READ_SECRET` | required | Secret with `ftp-user` and `ftp-password` of a z/OS user that can only read |
| `ZOS_BRIDGE_TOKEN_SECRET` | required | Secret with `bridge-token`, which agent pods show the bridge: at least 32 of A-Z a-z 0-9 `_` `-` |
| `ZOS_READ_PIPE_SECRET` | required | Secret with `pipe-secret`, same form, no newline. The docs Pipe sends it; a question without it reads nothing |
| `ZOS_READ_AUDIT_SECRET`, `ZOS_READ_AUDIT_SECRET_KEY` | required with Open WebUI; `audit-key` | Secret that marks each question in the agent's log with a tag of the person who asked: printable text of at least 32 characters, such as hex. With a shorter or binary value the docs Pipe answers nothing |
| `ZOS_FTP_HOST`, `ZOS_FTP_HOST_IP`, `ZOS_FTP_PORT` | host required; port 21 | The server and the one IPv4 address that the network rule admits; the address may be left out when the host is one |
| `ZOS_FTP_PASSIVE_PORTS` | required | FIRST-LAST, the `PASSIVEDATAPORTS` of the server's FTP.DATA |
| `ZOS_FTP_TRANSPORT_MODE` | required | `ftps` (certificate checked, all encrypted) or `plain`, which sends password and text in the clear and needs `ZOS_FTP_PLAIN_ACCEPTED=true`, the security owner's written acceptance. No fallback between them |
| `ZOS_FTP_CA_FILE` | with `ftps` | PEM file of the authority that signed the server's certificate |
| `ZOS_FTP_ENCODING` | `latin-1` | The code page in which the server sends text; take it from the site probe |
| `ZOS_READ_ENABLED_TOOLS` | `dataset_read` | What may be read: add `member_list`, [`dataset_list`](#dataset-list), [`dataset_lines`](#dataset-lines), [`uss_read`, `uss_list`](#unix-files), and [`job_status`, `jes_spool_read`](#tool-research-job-tools) after the steps of ADR-0012 D4 |
| `ZOS_READ_DATASET_ALLOWLIST`, `ZOS_READ_LIBRARY_ALLOWLIST`, `ZOS_READ_JES_JOBNAME_PREFIXES`, `ZOS_READ_JES_OWNER_PREFIXES` | empty: nothing | [Which names may be read](#zos-no-lists) |
| `ZOS_READ_SPOOL_DDS` | empty: nothing | [Dumps and output of programs](#job-output) to read |
| `ZOS_READ_PROGRAM_READER` | `false` | `true`: [load modules as text](#program-reader) |
| `ZOS_READ_JAVA_READER` | `false` | `true`: [Java classes as text](#java-reader) |
| `ZOS_READ_PROGRAM_MAP` | `false` | `true`, with the program reader: [the call map of a program](#program-map) |
| `DECOMPILER_ENABLED`, `DECOMPILER_SECRET`, `DECOMPILER_PROFILE` | `false` | `true`, with the program reader: [C of a program](#decompiler) |
| `ZOS_READ_DATASET_ATTRIBUTES` | `false` | `true`: look at the data set's entry first and refuse load libraries and data sets not on disk, as `security-product` always does. Then try one read: an entry in an unknown form refuses it too |
| `ZOS_BRIDGE_NODES` | any node | [The nodes the bridge may run on](#zos-source-address) |
| `ZOS_FTP_DATASET_FORM`, `ZOS_FTP_MEMBER_FORM` | see there | [How a name is written](#zos-name-forms) |
| `ZOS_FTP_MAX_SESSIONS` | 0: no limit | [Sessions at once](#zos-session-cap) |
| `ZOS_BRIDGE_CPU_REQUEST`, `_MEMORY_REQUEST`, `_CPU_LIMIT`, `_MEMORY_LIMIT` | 50m, 128Mi, 500m, 512Mi | Resources of the pod |

The four Secrets must be four different ones. How much one read, list or job log may return is set by the `zos.*` rows of the
[limits file](#limits-file). Reads need Open WebUI, except in a dry run, and are refused while other namespaces may
reach the agent (`AGENT_NETWORK_POLICY=false` or `AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES`), because only the docs Pipe says who asks.
While reads are on, the platform's metrics scrape of the agent is off; the bundled collector still reads its metrics.

### Set z/OS reads up

1. *Approvals.* Everybody in `ZOS_TOOL_GROUPS` reads with this one z/OS user. So the source owner and the security owner
   approve in writing the transport, and that everybody in these groups may read all that the user can read. Review
   it again when the groups, the people in them, the name lists or the user's permissions change.
2. *Address.* Choose how z/OS recognizes the bridge ([source address](#zos-source-address)) and have the firewall admit it
   to the z/OS system on port 21 and the passive ports.
3. *Secrets*, never written into `airgap.env` or git:

   ```sh
   read -rs PW; printf %s "$PW" | oc -n "$NAMESPACE" create secret generic zos-read --from-literal=ftp-user=... --from-file=ftp-password=/dev/stdin; unset PW
   openssl rand -hex 32 | tr -d '\n' | oc -n "$NAMESPACE" create secret generic zos-bridge --from-file=bridge-token=/dev/stdin
   openssl rand -hex 32 | oc -n "$NAMESPACE" create secret generic zos-audit --from-file=audit-key=/dev/stdin
   openssl rand -hex 32 | tr -d '\n' | oc -n "$NAMESPACE" create secret generic zos-pipe --from-file=pipe-secret=/dev/stdin
   ```
4. *Deploy with a dry run.* Set the keys with `ZOS_READ_DRY_RUN=true`, then run `airgap:validate` and `airgap:deploy`.
5. *Probe from the pod*, first without a logon, then with one:

   ```sh
   oc -n "$NAMESPACE" exec deploy/rag-mcp-ftp -- python3 -m rosetta.mcp --probe
   oc -n "$NAMESPACE" exec deploy/rag-mcp-ftp -- python3 -m rosetta.mcp --site-probe --dataset 'LIBRARY(MEMBER)' --receipt /tmp/receipt.jsonl
   ```

   Add `--library LIBRARY` when `member_list` is on. With a job tool run it again with `--job-id JOBnnnnn` alone (proposed 2026-12-26): each run is one
   session, in which z/OS refuses two commands at most while permissions are missing. `--probe` exits 0 when ftps or plain FTP
   works. The site probe marks each check `pass`, `fail` or `inconclusive` and exits 0 when none failed, 1 when one did, 2 on a configuration
   error, 3 on an unexpected one. Keep its receipt: it holds codes and counts, no names.

   Set `ZOS_FTP_ENCODING` from the check `zos.stat_sbdataconn`. When only another [name form](#zos-name-forms) reads, the probe prints the
   line for `airgap.env`. Both probes print the address of the node: z/OS sees it unless the bridge has [an address of its own](#zos-source-address).
6. *Ask in the chat* about the member, as a member of a permitted group. The agent's log has a `live_fetch` line with
   `degraded: dry_run` and an `audit_tag`. The same question sent straight to the agent, without the Pipe secret, plans no read: that shows that the
   gate holds.
7. Set `ZOS_READ_DRY_RUN=false`, deploy, and make the first live read of one member on a test system.

<a id="zos-source-address"></a>
### The address z/OS sees

The security product (RACF, ACF2 or Top Secret) should let the z/OS user log on from the bridge's address only.

- **One address of its own (recommended).** A cluster administrator creates one `EgressIP` that selects pods with the label
  `app: rag-mcp-ftp`; no script here creates it. A stolen password is then useless from any other address.
- **Addresses of worker nodes (proposed),** where no `EgressIP` can be had. The site permits every node the bridge may run on: all
  workers, or those in `ZOS_BRIDGE_NODES` (comma-separated `kubernetes.io/hostname` values). Every workload on such a node can
  then reach the z/OS FTP ports from a permitted address, so the security owner accepts it in writing. Before the first logon check
  that the address `--probe` prints is permitted; a node with several interfaces may show z/OS another. While all nodes in
  `ZOS_BRIDGE_NODES` are drained, the bridge stays Pending.

A logon from an address that z/OS does not permit is a refused logon, which [stops all logons](#zos-logon-stop).

<a id="zos-logon-stop"></a>
### A refused logon stops all logons

Security products suspend a user after a few refused passwords in a row, and everybody reads with this one user. So
after one refused logon, or two in a row that ended without an answer, the bridge sends no logon until an operator acts. Every answer to the user name
or password other than success is a refusal; only `421` (service not available) is not.

*What you see.* The pod `rag-mcp-ftp` runs and is not Ready. Users read "the z/OS logon is blocked" and get the
documentation answer. The pod's log has one of these lines:

| The line starts | What to check |
|---|---|
| `mcp bridge: the z/OS FTP logon was refused` | The user, the password and the address |
| `mcp bridge: two z/OS FTP logons in a row ended without a recorded answer` | Why the container restarted (`oc describe pod`), whether a site probe was stopped, whether the server answers |
| `mcp bridge: the count of z/OS FTP logons cannot be read or written` | The pod's `/tmp` volume is full or read-only. Nothing was refused; once it can be written, the next read logs on |

*What to do.* Do not restart the pod to try again: every new pod sends the password once more. Ask the security team whether a
logon was refused, why, and whether the user is suspended. Then:
1. correct the Secret if the password was wrong or expired:
   `read -rs P; printf %s "$P" | oc -n "$NAMESPACE" set data secret/<ZOS_READ_SECRET> --from-file=ftp-password=/dev/stdin; unset P`;
2. `oc -n "$NAMESPACE" rollout restart deploy/rag-mcp-ftp`, which reads the Secret again, then wait for the new pod:
   `oc -n "$NAMESPACE" rollout status deploy/rag-mcp-ftp --timeout=120s`;
3. run the site probe once: its one logon tests the password.

Do the same after every password change. Change the password in the Secret and on z/OS at the same time, before it expires.

*A line end behind the user or the password* (proposed 2026-12-26) is found before any logon. Validate and deploy refuse it
(`E_ZOS_LINE_END`), and a bridge that reads one does not start: its log names the Secret and the key. Correct it as in step 1.

*How many refused passwords one mistake can send.* Ask the security team how many refused passwords suspend this user, and stay below. Each bridge
pod sends at most one, or two when a logon ended without an answer. Every restart, every deploy that changes the pod and every move to
another node makes a new pod. Validate, `--probe` and start-up send none. `POST /admin/reset-logon-breaker` on the bridge, with
its token, counts as a new pod; 503 `not_reset` means that nothing changed, for example while a logon is under way.

*Before a deploy,* `airgap:validate` and `airgap:deploy` ask the running bridge pods, and refuse (`E_ZOS_LOGON_STOPPED`) while one has stopped, its Secret was
not changed since, and a new pod would send that password again. If the password was right and the security team has let the user on again, restart that
deployment as in step 2; for a connector that is gone, the message gives the command that deletes its record. A bridge that was set up without a [systems file](#systems-file) gives a notice only, and the deploy goes on.

A pod that the cluster moves is not checked. So while one more refusal could suspend the user, [switch z/OS reads off](#zos-read-off) until the password is right. A second release that uses the same z/OS user counts for itself: the refusals add up.

<a id="zos-no-lists"></a>
### Which names may be read

For data sets and for jobs, choose one of two ways. Without either, nothing is read.

- **Lists.** `ZOS_READ_DATASET_ALLOWLIST` holds exact names of data sets and members, such as `SYS1.PARMLIB(IEASYS00)`.
  `ZOS_READ_LIBRARY_ALLOWLIST` holds libraries; each admits every member, also one added later. There are no wildcards and no
  prefixes. Jobs need `ZOS_READ_JES_JOBNAME_PREFIXES` or `ZOS_READ_JES_OWNER_PREFIXES`, which hold beginnings: `PAY1` admits `PAY10` too; with both set, a job must match both. Write each key once, on one line, in single
  quotes when a value holds `$` or parentheses: `ZOS_READ_LIBRARY_ALLOWLIST='TEAM.A$#B.LIB'`.
- **The word `security-product`:** the z/OS user's own permissions decide. `ZOS_READ_DATASET_ALLOWLIST=security-product` covers data sets, libraries and
  member lists, and the library list stays empty; `ZOS_READ_JES_JOBNAME_PREFIXES=security-product` covers jobs, and the owner list stays
  empty. An empty list never means this, so a lost line widens nothing. Validate and deploy print which way holds.

*What the user needs with `security-product`,* since everybody in the groups reads with it. Ask the security team for:
- read access to what the group may read, and no update, control or alter access anywhere;
- no access to data sets or libraries that hold passwords, keys or personal data, to the security product's own data sets, or to copies and
  dumps of them;
- no job submission, no operator commands, no TSO, and FTP only from the [bridge's address](#zos-source-address);
- for the job tools, only output the group may read: it often holds parameters and data.

Ask also how many refused accesses suspend the user, within what time, and what counts as one.

*Refused names.* z/OS usually answers the same for a name that does not exist and one the user may not read, and each attempt can count against
the user. So with `security-product` a refused name is not sent again for 10 minutes, and after 4 refused names from one person, or 12 from everybody, within 15 minutes
no new name is sent until the 15 minutes are over. Names read since the bridge started keep working, a library with all its members; of [z/OS UNIX](#unix-files) only the very path that was read. The user reads which of the two happened.

*Looks on other systems.* Half of each limit is kept for names that somebody asks for: a look on [another system](agent.md#several-zos-systems) that nobody named is sent only while
fewer than half are used, 2 of 4 and 6 of 12. Each connector counts by itself: where the systems share one security product, the names of one person
add up there, 4 on the first system and 2 on each other one. With `TOOL_RESEARCH_MAX_ZOS_CALLS` above 2 the same half is kept from names that
neither the question, your site's names nor a read gave.

With lists nothing is counted: a listed name that z/OS refuses is sent at every question.

If the product suspends after fewer attempts, lower `zos.max_refused_names_per_person` and `zos.max_refused_names` in the
[limits file](#limits-file), or use lists of names that the user may read. When the security
team corrects a permission, `oc -n "$NAMESPACE" rollout restart deploy/rag-mcp-ftp` makes the bridge forget the refused names.

*No limit* (proposed 2026-12-26). Top Secret and ACF2 count refused accesses for each session or job, not over many. Where the security team
confirms that each FTP logon counts by itself, set both limits to 0, which is none. A refused name is then still not sent again for 10 minutes.
`TSS MODIFY(STATUS)` does not answer that: it shows how many Top Secret allows, in the lines VTHRESH for refused accesses and PTHRESH for wrong
passwords. Over z/OSMF keep the limits: one logon there serves everybody for hours.

*In one FTP session* (proposed 2026-12-26) the bridge sends no other command of a kind that z/OS answered with "not authorized": reads, lists, writes and
deletions, each apart for data sets and jobs, and job filters. One command of `dataset_list` can still be refused in every catalog below its pattern.

*Test the words* by hand over FTP, with the bridge's user: read a data set that it may not read, and one that does not exist. Only the first
may be answered with "not authorized", at once or after a line "125". With other words that rule does nothing.

<a id="zos-session-cap"></a>
### Sessions, time and name forms

**Sessions.** Each read opens one FTP session of the one z/OS user. `ZOS_FTP_MAX_SESSIONS` (1 to 32; 0: no limit) keeps at most that many
open. Set it where the server limits the sessions of one user, at that limit less one for a probe and less every other use of the user: if it
is too high, the server refuses a logon and [all logons stop](#zos-logon-stop). A read without a free session waits up to the time
below; then the user reads that the bridge timed out.

<a id="zos-call-deadline"></a>
**Time.** `ZOWE_MCP_TIMEOUT_S` (15 to 120 seconds, default 15) is the total time of one read, waiting for a session included. Reading one job log may take 8/15 of it, 8
seconds at the default. Raise it when job logs come back without their end, or reads time out while the server answers.

<a id="zos-name-forms"></a>
**Name forms** say how a name is written on the FTP line; the default is `'{dsn}'` and `'{dsn}({member})'`. When the server refuses a name that
exists, run the site probe: if another form reads, it prints the line for `airgap.env`, such as `ZOS_FTP_MEMBER_FORM="'{dsn}'({member})"`. The other forms
put `//` first or the member after the closing quote.

With a fixed form each read sends a name once. With `auto` the bridge tries the forms until one reads and keeps it until it restarts; until then a
missing data set costs two attempts and a missing member four. One that z/OS answers with "not authorized" costs one.

*In the log:* `mcp bridge: ftp session wait limit=N open=N waiting=K` when a read waits for a session, and with `auto` `mcp bridge: name forms … commands=N` for each read.

<a id="systems-file"></a>
### Several z/OS systems

The systems file gives each z/OS user a bridge of its own, called a connector, with its own address, Secrets, groups and logon count. One that is down
or stopped stops no other.

1. Copy `docs/systems.example.yaml` to `systems.yaml` beside `airgap.env` and write one entry for each z/OS user. Systems that share their catalog and their security
   database may share an entry, and [two teams on one system](#systems-file-teams) have an entry each.
2. Create the two Secrets of each entry, for its z/OS user and for its token, as in step 3 above. No two connectors may hold the same password or token.
   The docs Pipe's Secret and the audit key stay one for all.
3. In `airgap.env` set `ZOS_SYSTEMS_FILE=systems.yaml` and remove the keys it replaces: `ZOS_READ_SECRET`, `ZOS_BRIDGE_TOKEN_SECRET`, `ZOS_TOOL_GROUPS`, the four name lists
   and the `ZOS_FTP_*` keys.
4. Run `airgap:validate` and `airgap:deploy`, then the site probe once in each connector: `deploy/rag-mcp-ftp-NAME`.

| Field of an entry | What it is |
|---|---|
| `systems` | 1 to 16 names of 1 to 8 capitals, digits, `#`, `$` or `@`, as users write them |
| `groups` | 1 to 8 Open WebUI groups that may use the connector, every admin role among them; at most 8 different groups in the file |
| `user_secret`, `token_secret` | The names of its two Secrets |
| `ftp` | `host`, `host_ip`, `port`, `passive_ports`, `transport`, `plain_accepted`, `ca_file`, `encoding`, `dataset_form`, `member_form` and `max_sessions`, as the `ZOS_FTP_*` keys. `ca_file` is a full path: a relative one starts at the workspace |
| `connection`, `zosmf` | `ftp`, the default, or [`zosmf`](#zosmf) |
| `hints` | Up to 12 names (44 characters) with what the site says of them (160 characters). The model prefers them, and everybody in the groups can read them. They refuse nothing |
| `spool_dds` | [Dumps and output of programs](#job-output) to read |
| `program_reader` | `true`: [load modules as text](#program-reader) |
| `java_reader` | `true`: [Java classes as text](#java-reader) |
| `program_map` | `true`, with `program_reader`: [the call map of a program](#program-map) |
| `enabled` | `false` leaves the connector out of the next deploy and touches no other |
| `jobs` | [Jobs on a test system](#zos-jobs), with `programs` in it [programs written](#zos-programs) and with `dumps` [dumps read](#zos-dumps) there |

- **What is read, z/OS alone decides:** no entry has name lists, so each z/OS user needs what [`security-product`](#zos-no-lists) asks for.
- **The names of systems** must be those of the [site map](#site-map) when there is one; it then names the default system, else `default_system` here may. Users are offered only the systems
  that one of their groups may use, and each name in an answer carries its system. A question that names no system starts at the default and [goes on to the user's others](agent.md#several-zos-systems); without a default the answer asks.
- **Long chats:** the summary of a long chat keeps the system that the user named last.
- <a id="systems-file-teams"></a>**Two teams on one system** (2026-12-26): both entries name it, each with its own z/OS user, Secrets, groups and [path for jobs](#zos-jobs). The members of one team write `SYST`
  and learn of no other account. Who is in the groups of both, as every admin is, is asked and writes `SYST as pay` with the name of the entry, so name an entry as the team is called.
  Keep that name (proposed 2026-12-26): under a new one its tasks wait and its programs are not found, only its jobs, by their path. Never give an old name to another team, which would get those tasks and programs.
  `airgap:validate` lists such systems. An earlier release refuses the file.
- **`goals`,** beside `default_system`, turns on [the worker that reaches goals](#goals).
- **One address for all connectors** uses the label `app: rag-mcp-ftp`; for an address of its own, use the label `zos-connector: NAME` as well.

<a id="zos-jobs"></a>
### Assemble and disassemble on a z/OS test system

A permitted user writes "assemble this on SYST" with a source, or "disassemble member X of library Y on SYST", and gets the result
([what users write and read](agent.md#zos-jobs)). It is off unless an entry of the [systems file](#systems-file) has a `jobs` block. The decision is
[ADR-0027](adr/0027-jobs-on-a-test-system.md). Steps 1 to 4 send nothing to z/OS. From the deploy in step 5 on, the group can order jobs, and the connector logs on 10 minutes after each start (proposed 2026-12-26) and then every 6 hours, to delete old results.

1. *One path for all data sets of the service,* such as `DEMO.WORK`; each is deleted after a day. A first part that is no user ID needs a catalog of its own, or z/OS
   refuses the first data set. Nothing below the path may ever be in a link list, an APF list or a procedure library.
2. *Permissions of the entry's z/OS user,* or of one made only for jobs: create, read, write and delete under the path; read the macro libraries and the load libraries to disassemble;
   submit on the test system only, as itself, for the job names of step 3; with `results: spool` also list, read and delete the output of its own jobs, and over FTP filter them by name
   (`ISFCMD.FILTER.PREFIX`), unless their names begin with its id. [Over z/OSMF](#zosmf-jobs) it needs a little more. The ADR lists
   [what to refuse](adr/0027-jobs-on-a-test-system.md#what-rests-on-the-sites-profile-alone). **This profile alone decides what a job may touch.**
3. *The JOB statement,* with the people who run the test system, from `src/rosetta/zos_jobs/templates/job-statement.example`, whose comments explain each value. `@JOB@` and `@ID@` stand where the job's
   name and id go. It holds no password: everybody who may read the connector's Deployment can read it.
4. *The group* of people who may order jobs, [brought to Open WebUI](#user-group-names). Everybody in it sees, reads and deletes everybody's jobs.
5. *The block* in the entry, as `docs/systems.example.yaml` shows. `airgap:validate` names the line of an error, also inside the JOB statement. Then deploy.
6. *Look at the job; nothing is sent:* `CONNECTOR=test CHECK=jcl sh scripts/airgap/zos_jobs.sh`, and the same with `KIND=disassemble`. `CONNECTOR` is the name of the entry. Show it to the z/OS team.
7. *Self-test,* up to 2 minutes: `CONNECTOR=test CHECK=self-test sh scripts/airgap/zos_jobs.sh` writes, reads and deletes one data set and runs one job that copies a line. Exit code 0: all
   passed; else the first failed stage says what to look at.
8. *In the chat,* order one assembly as a member of the group, ask "result of" its id as a colleague, and order one as somebody outside the group, who must read that jobs are not open.

| Field of `jobs` | Default | What it is |
|---|---|---|
| `enabled` | must be set | `false` keeps the block and runs nothing |
| `groups`, `prefix`, `job_card` | must be set | Steps 4, 1 and 3 |
| `volume` | must be set | The 3390 volume that each job names for its results; a source that lands on another one is only reported |
| `job_prefix` | must be set | 1 to 4 characters; the rest of a job's name comes from its id |
| `system` | the entry's only system | With several systems, the one that `ftp.host` or `zosmf.host` reaches |
| `results` | `data_sets` | Or `spool`: the output stays in the job's output class, which the connection must be able to read. Choose it [over z/OSMF](#zosmf-jobs) |
| `max_kept` | 20; with `spool` 60 | Jobs kept at once, up to 200. In data sets an assembly takes up to 56 tracks of the work volume for a day, a disassembly 97 |
| `macro_libraries`, `step_libraries` | `SYS1.MACLIB` and `SYS1.MODGEN`; none | For orders that name no macro library; where assembler, disassembler and the compilers of COBOL and C are, if not in the link list |
| `code_page`, `volume_hints` | `IBM-1047`; none | Of source and results; what the report says when a source lands on a certain volume |

- **When `max_kept` jobs are kept,** no order is taken until somebody deletes one in the chat ("jobs on SYST", then "delete" and its id) or the oldest are a day old.
- **Sessions.** An order holds one session of the connector for up to 45 seconds. Where `ftp.max_sessions` is set, add one for each order that may wait at the same time.
- **Readers too.** With results in data sets, the reading groups of the entry can read what lies under the path; if they must not, give jobs an entry with a z/OS user of its own.
- **One path for each z/OS user.** Two entries that reach one system, as their `systems`, `sysname` or addresses show, are refused with one path, or with one inside the other: each user
  may delete what stands under its own. For systems that only share disks or a catalog `airgap:validate` prints a NOTE when the path is the same.
- **A refused logon** stops jobs and reads of the entry together. In a dry run no order reaches z/OS.
- **Log:** the agent's `"action":"job_order"` with outcome, system, id and audit tag; the connector's `zos jobs: …` with system, id, job number and state. Never source or output.
- **To turn it off,** delete the jobs in the chat, then set `enabled: false` or remove the block, and deploy. Afterwards nobody deletes their data sets.

<a id="zos-dumps"></a>
**Dumps read by IPCS on that system** (proposed 2026-12-26, [ADR-0032](adr/0032-dumps-read-by-ipcs.md)).
Off without `dumps` in the [`jobs` block](#zos-jobs). A user of the block's groups names a dump and gets the abend, its place, the registers and the traceback, then
[sections on request](agent.md#zos-dumps). It was tested with a stand-in, never with a real z/OS system, so begin with a dump made on purpose.

1. **Decide who may see it.** These groups can then read storage, which can hold data of customers, in every dump that the entry's z/OS user may read. The security product alone decides
   which these are. With `results: data_sets` the reading groups of the entry can read the listings too.
2. **Make a dump.** Submit this on the test system behind your own JOB statement, with a data set name that the entry's z/OS user may read. Its last step must end with `S0C7`, and the log
   must say `IEA993I SYSMDUMP TAKEN TO`. If assembler or binder is not in the link list, add a `STEPLIB`.

   ```text
   //ASM      EXEC PGM=ASMA90,PARM='OBJECT,NODECK'
   //SYSLIB   DD DISP=SHR,DSN=SYS1.MACLIB
   //SYSUT1   DD UNIT=SYSDA,SPACE=(CYL,(1,1))
   //SYSPRINT DD SYSOUT=*
   //SYSLIN   DD DSN=&&OBJ,DISP=(NEW,PASS),UNIT=SYSDA,SPACE=(TRK,(5,5)),
   //            RECFM=FB,LRECL=80
   //SYSIN    DD *
   DUMPTEST CSECT
   DUMPTEST AMODE 31
   DUMPTEST RMODE ANY
            STM   14,12,12(13)
            LR    12,15
            USING DUMPTEST,12
            L     5,=F'5'
            L     6,=X'0C0FFEE0'
            AP    TOTAL,AMOUNT        AMOUNT is no number: S0C7
            LM    14,12,12(13)
            SR    15,15
            BR    14
   TOTAL    DC    PL4'0'
   AMOUNT   DC    CL4'OOPS'
            END   DUMPTEST
   /*
   //BIND     EXEC PGM=IEWL,COND=(0,NE)
   //SYSPRINT DD SYSOUT=*
   //SYSLIN   DD DSN=&&OBJ,DISP=(OLD,DELETE)
   //SYSLMOD  DD DSN=&&LOAD(DUMPTEST),DISP=(NEW,PASS),UNIT=SYSDA,
   //            SPACE=(TRK,(5,5,1))
   //GO       EXEC PGM=*.BIND.SYSLMOD,COND=(0,NE)
   //SYSMDUMP DD DSN=DEMO.DUMPTEST.DUMP,DISP=(NEW,CATLG,CATLG),
   //            UNIT=SYSDA,SPACE=(CYL,(200,100),RLSE),
   //            RECFM=FBS,LRECL=4160
   ```

3. **Give the entry's z/OS user** what it lacks: TSO/E in batch (`IKJEFT01`) and IPCS, read access to the dumps, and a VSAM data set `DDIR` under the prefix, about 10 cylinders on `volume`.
   A `TIME` or `REGION` on the JOB statement limits this job too: it asks for 5 minutes and 128 MB.
4. **Add `dumps: {enabled: true}`** to the block, run `airgap:validate`, then `airgap:deploy`.
5. **Look at the job; nothing is sent:** `CONNECTOR=test KIND=dump CHECK=jcl sh scripts/airgap/zos_jobs.sh`.
6. **In the chat** write `read dump DEMO.DUMPTEST.DUMP on SYST`. It must say abend code 0C7, load module `DUMPTEST`, a PSW address 14 (hexadecimal) behind its entry point, 00000005 in register 5 and 0C0FFEE0 in
   register 6, and that there is no traceback, because this program does not use Language Environment. Then order the section `where` that the answer names, and a dump that does not exist.
   If something is missing, `listing of ID` shows the reports: tell the maintainers which heading differs.
7. **Then a COBOL or C program** that failed with a `SYSMDUMP`: its answer must have the traceback.

| Field of `dumps` | Default | What it is |
|---|---|---|
| `enabled` | must be set | `false` keeps the block and reads no dump |
| `miglib`, `parmlib` | none | Only when an answer says that the levels differ: copies of `SYS1.MIGLIB` and `SYS1.PARMLIB` of the system that wrote the dumps |

- **One dump at a time.** A second job waits for the first and holds an initiator meanwhile.
- **Only dumps for IPCS:** `SYSMDUMP`, SVC dumps and transaction dumps. What `SYSUDUMP`, `SYSABEND` and `CEEDUMP` write is text; [`spool_dds`](#job-output) lets it be read.

<a id="zos-programs"></a>
**Programs that a model writes, runs on that system and corrects** (proposed 2026-12-24, [ADR-0028](adr/0028-coding-loop.md)).
Off without `programs` in the [`jobs` block](#zos-jobs). A user of the block's groups agrees to tests. Then a model writes a program and corrects it until it passes
them, or a limit ends the work. What users write and read is in [the agent's contract](agent.md#programs). It was tested with a stand-in, never with a real z/OS system.

1. **Set up [jobs](#zos-jobs) first,** up to a self-test that passes.
2. **Tell the z/OS team what changes.** So far the jobs' z/OS user ran two fixed jobs. Now it also runs programs that nobody has read, with every right it has.
   Its profile is the only fence: [what to check](adr/0028-coding-loop.md#what-rests-on-the-sites-profile-alone).
3. **Choose where their data sets go.** Without `prefix` that is the jobs' prefix and `.RUNS`, which needs no further right. A path of its own, with create, read,
   write and delete under it, is better: a program that leaves very many data sets there then holds up no order for a job.
4. **Write `//*MAIN SYSTEM=SYST,FAILURE=CANCEL` behind the JOB statement in `job_card`,** with the name in `sysname`. A job that comes to another system starts no program. No program may run
   twice, and JES3 starts a job without `FAILURE=CANCEL` again after a system failure. JES2 does not go by the line: name the system [on the JOB statement](../src/rosetta/zos_jobs/templates/job-statement.example) and choose a job class that is not restarted.
   With `results: spool` it must say `MSGLEVEL=(1,1)`, or the deployment refuses it: the return codes are read from the job's log.
   With `jcl` in `languages` let it say `TIME` too: the steps of such a program have no limit of their own.
5. **Create the Secret for `key_secret`** with the key `llm-api-key`: a key of the model gateway for this work alone, so that the gateway can count and limit it.
6. **Add the block** as `docs/systems.example.yaml` shows, run `airgap:validate`, then `airgap:deploy`.
7. **Look at the job of one run; nothing is sent:** `CONNECTOR=test KIND=program CHECK=jcl sh scripts/airgap/zos_jobs.sh`. Then run the self-test again: with programs on
   it also writes to their store, asks the model for one word and runs a program that copies two lines, one in each language, and for some one with
   a fault, which must be seen.

| Field of `programs` | Default | |
|---|---|---|
| `enabled` | none, must be set | `false` keeps the checked block and runs nothing |
| `languages` | none, must be set | in which programs may be written here: a list of `rexx`, `clist`, `hlasm`, `cobol`, `jcl`, `java`, `c` and [your own](#site-languages). `hlasm`, `cobol` and `c` use the libraries of the jobs, `jcl` needs `results: spool`. A release adds none by itself |
| `java_sdk`, `java_directory` | none, must be set with `java` | paths in z/OS UNIX: the SDK, for example `/usr/lpp/java/J8.0_64`, and a directory in which the user of the jobs may make others |
| `key_secret` | none, must be set | the Secret of step 5 |
| `sysname` | none, must be set | the system's own name, as `D SYMBOLS` shows it in `&SYSNAME.`. If it is another one, the self-test says which |
| `gateway_ip` | the address in `LLM_BASE_URL` | must be set if that URL has a host name: the address that a pod gets for it, or a list of at most 4. The connector may then reach these too, on the URL's port |
| `prefix` | the jobs' prefix and `.RUNS` | the path of step 3, at most 26 characters |
| `tasks_a_day` | 10 | for each user. One task asks the model for a program 8 times at most |
| `keep_days` | 30 | how long a task is kept with its programs and results |

- **`cobol`** (proposed 2026-12-25) needs Enterprise COBOL and Language Environment. What is not in the link list must be in `step_libraries`, `SCEERUN` and `SCEERUN2` included, else the
  self-test says that its job ended without the copy, and the job's log has code S806. From release 5 on the compiler needs a region of 200 MB, so let the job class allow it.
  The binder looks in `CEE.SCEELKEX` and `CEE.SCEELKED`. If yours have other names, give `cobol` `steps` with them, as follows.
- **`c`** (proposed 2026-12-26) needs IBM's XL C and Language Environment. `CBC.SCCNCMP`, `CEE.SCEERUN` and `CEE.SCEERUN2` must be in `step_libraries` as far as they are not in the link
  list. The compiler's options, the headers (`CEE.SCEEH.+`) and the binder's libraries stand in the `steps` of [its file](../src/rosetta/coding_loop/languages/c.yaml).
  If yours differ, give `c` `steps` of its own, as follows. With another `code_page` than `IBM-1047` they need the option `LOCALE` too, else the compiler refuses square brackets.
- <a id="site-languages"></a>**A language of your own** (proposed 2026-12-26) stands in the systems file under `languages`, as
  `docs/systems.example.yaml` shows. [COBOL's file](../src/rosetta/coding_loop/languages/cobol.yaml) explains each field. Of one of ours write only what is to
  differ: it replaces our field in later releases too. Nobody gets a program in it before the self-test has passed with exactly these fields,
  yours and ours. Run it after each release: a change of our code, or of a field that you replaced, does not close the language again.
- **A gateway that is a Service of the same cluster** needs [a policy of the site's own](#qdrant-networkpolicy) too, because OpenShift matches a rule against the Service's pods. The self-test shows a
  blocked way as `failed: ConnectTimeout`.
- **It runs in the connector's own pod,** the only process with that user's password: one task at a time, beside reads and jobs. The pod gets a claim of 1 GiB with the
  connector's name, and does not start without it. Replaced in the middle of a task, it goes on where it was and sends no run twice.
- **Java** needs more of the jobs' user: a UID that is not 0, a default group with a GID, and `java_directory` for it alone, best a small file system. The 64-bit SDK needs a
  MEMLIMIT of about 1200 MB. The self-test says whether access, directory or SDK is missing. Tried so far: the shell commands with a Java 8 for Linux (OpenJ9), and the REXX
  with stand-ins; not z/OS UNIX, IBM's SDK or its `com.ibm` classes.
- **Over [z/OSMF](#zosmf-jobs) too,** and there as untried as the jobs are.
- **Sessions.** A run keeps one FTP session until its job has ended, 30 minutes at most. If you set `ftp.max_sessions`, add one; 1 is refused.
- **Who sees what.** Everybody in the block's groups sees, stops and deletes every program; before the yes only its owner sees it. The claim holds every request, input, program,
  listing and output, for whoever may open the pod. While a run lasts, its data sets can be read with the read tools of the same entry.
- **A new audit key** (`ZOS_READ_AUDIT_SECRET`) makes earlier programs nobody's own: their users, known by a tag made with it, then reach them by their code only.
- **What a program leaves behind** under its own path is deleted. What cannot be deleted is named to its user and in the log; after 24 hours look at the job. What it makes elsewhere is not known here.
- **Log lines** of the connector, `zos jobs: coding task=…` and `zos jobs: system=… programs: …`, hold ids, counts and states: no request, program, input or output.
- **To turn it off,** set `enabled: false` and deploy. The claim `rag-mcp-ftp-NAME` stays and nothing in it is deleted while this is off: delete it by hand if it is not wanted any more.
  Do this, or change `prefix`, only while no program is at work. Otherwise nobody deletes what its runs left on z/OS.

<a id="goals"></a>
**A worker that reaches a goal by itself** (proposed 2026-12-26, the start without a yes accepted 2026-12-28, [ADR-0029](adr/0029-goals.md)). Off without a `goals` block in the systems file. A user writes `/goal` and what they want; the worker
reads, writes programs, runs and corrects them at once, and ends in a report or in tested programs. **Nobody agrees to a program before it runs,** so turn it on only where the test system bears what the user of the jobs may do. What users write and read is in [the agent's contract](agent.md#goals). No real model and no real z/OS system has run it.

1. **Set up [programs](#zos-programs) first,** up to a self-test that passes. The worker has its programs run by the connectors that have them, for the same groups. No other namespace with goals may use
   the same `prefix` of a connector: a worker deletes every run under it that its own log does not know, so each would delete the runs of the other.
2. **Create a Secret with two keys:** `goals-token`, with which only the agent gives orders, and `llm-api-key`, a key of the model gateway for this work alone, here from a file without a line end that you delete
   afterwards. A goal may use millions of tokens, so let the gateway limit that key. After a change of this Secret run `oc -n "$NAMESPACE" rollout restart deploy/rag-agent deploy/rag-goals`: both read it only at
   their start.

   ```sh
   openssl rand -hex 32 | tr -d '\n' | oc -n "$NAMESPACE" create secret generic rosetta-goals --from-file=goals-token=/dev/stdin --from-file=llm-api-key=key.txt
   ```
3. **End the systems file with the block:**

   ```yaml
   goals:
     enabled: true
     secret: rosetta-goals
   ```
   - `keep_reads: true` (off without it; accepted 2026-12-28) keeps [what a task reads of a file](agent.md#goals-kept-reads) with the task, up to 1,000,000 characters of a file and 10,000,000 of a task, so that it is fetched
     once. Whole files of the site then lie on the claim. When it is off again, nothing new is kept; what is there goes with its task.
   - `model: ID` (accepted 2026-12-28) names the model of the [models file](#models-file) that works on tasks. Without it, the first enabled one.
   - How much of its window a task uses is set for each model (accepted 2026-12-28): `task_window` in the models file, or `LLM_GOAL_WINDOW_TOKENS`. Every request carries the whole conversation, so with more each step takes longer and the
     20,000,000 tokens of a task are used up sooner; what comes from the model server's [cache](#goals-cache) counts a tenth. Nothing above 262,144 has been measured. The conversation is made shorter as late as it can be, or at `task_compact_at`. A task goes on under another model, also with a smaller window.
4. Run `airgap:validate`, then `airgap:deploy`. New are the pod `rag-goals` and its claim `rag-goals-data` of 5 GiB, and in the chat eight commands in the menu that opens at a slash ([shared prompts](#owui-shared-prompts)).
5. **Look at its log.** No task goes on before the model server gave a tool call and took its result. Until then the worker asks it every minute, and the tasks say on their pages what is wrong and since when.
   `"action":"no_tool_calls"` means that it does not handle tool calls: ask the platform team to turn them on for this model. `"action":"model_not_checked"` has the `status` of its answer:

   | `status` | What it means |
   |---|---|
   | 401, 403 | It refuses the `llm-api-key` of the Secret, or this key may not use the model |
   | 400 | It refuses the request: often `LLM_MODEL_REASONING` is wrong, or tool calls are off |
   | 404 | It does not know `LLM_MODEL_REASONING`, or `LLM_BASE_URL` is wrong |
   | 402, 408, 429, 5xx | It cannot answer now, or the key is at its limit |
   | `null` | No answer came that can be read; perhaps the pod does not reach it |

<a id="goals-cache"></a>
- **How much comes from the cache** (accepted 2026-12-28) shows whether a long task is cheap. vLLM must run with prefix caching on. For the whole server, all its users together, divide what its counters `vllm:prefix_cache_hits` and
  `vllm:prefix_cache_queries` (at `/metrics`, often with `_total` behind the name) gained over the same time. For one task `/context` shows it, if vLLM was started with `--enable-prompt-tokens-details`. Some versions leave the count out all
  the same, or leave out a 0.
- **What it reads** is what the chat's [live tools](#live-tools) may read; without them it has the manuals alone. Where the namespace refuses all traffic by default, `rag-goals` needs the ways out that `rag-agent` has.
- **What is kept:** goals, programs, passages of manuals and what was read of the site lie on the claim, for whoever may open the pod, until 30 days after the last order or until the owner deletes the task.
<a id="goals-earlier"></a>
- **Tasks of the release that asked for `agree CODE`** (decided 2026-12-28 by the coordinator under the maintainer's delegation) can't go on in this one, which neither shows nor deletes them. Before the upgrade let them finish, or note their results and stop
  them: the new worker deletes what their runs left on z/OS. Files that were handed out stay in the chat; other goals are given again.
- **Their store** `goals.sqlite3` is only read, because the tasks of this release lie in `goals.sqlite3.2` beside it. The worker removes it once its newest row is 30 days old (`"action":"earlier_store_removed"`). One that cannot be read stays
  (`earlier_store_not_read`): delete it by hand with its `-wal` and `-shm`, but never `goals.sqlite3.lock`, which keeps a second worker away.
- **On the way back** that release finds its tasks as they were. Stop those of this release first, as below, because each worker deletes the runs that it does not know. They lie untouched until this release comes again.
- **Never put a copy of that claim or of a store on it back:** goals that were stopped or deleted since would work on, and runs would be made again. After a loss begin with an empty claim; the worker then
  deletes what is left of its runs on z/OS.
- **Log lines** have `"request_id":"goals"`, and those of its reads the audit tag, as the agent's: codes, counts and states, no goal, program or text of a manual.
- **To turn it off,** let somebody who may have programs written on each system stop its tasks: `/tasks on SYST`, then `/stop CODE`. The list has the newest 20; older ones their owners find with `/tasks`.
  Leave the pod until the newest `"action":"tidy"` line of its log, written after the last stop, has `"left":0`; the next line can take 10 minutes, and a day where z/OS refused a deletion. Only this worker deletes what the runs left on z/OS. Then set
  `enabled: false` and deploy. The claim and its tasks stay; delete it by hand if it is not wanted any more. That deploy takes the commands out of the chat's menu too.
- **To go back to a release without goals,** turn it off and then take the `goals` block out of the systems file, because that release refuses a file that has it. An earlier release with goals refuses `keep_reads` and `model`, and
  in the models file `task_window` and `task_compact_at`: take them out first.

<a id="zosmf"></a>
### Reading over z/OSMF instead of FTP

z/OSMF is z/OS's own HTTPS service for data sets and jobs. An entry of the [systems file](#systems-file) reads over it with `connection: zosmf`. It was built from IBM's
documents and tested only with a stand-in, never with a real z/OSMF, so start with a test system.

```yaml
  test:
    connection: zosmf          # ftp when left out: the one word to change, and to change back
    zosmf:
      host: syst.example.invalid
      host_ip: 192.0.2.35
      ca_file: /work/settings/zos-ca.pem   # the full path; a relative one starts at the workspace
    ftp: {...}                 # may stay for the way back; it renders nothing
```

`host` is the name in the server's certificate; `host_ip` the one address that the network rule admits, left out when `host` is that address; `port` is 443 unless set; `ca_file` is
required, because the certificate and its name are always checked; `code_page` is the EBCDIC code page of texts, such as `IBM-1047`, else z/OSMF's own.

1. The platform team starts z/OSMF with its REST services for data sets, files and jobs, and gives name, address, port and authority.
2. The security team gives the user what IBM's z/OSMF configuration guide lists for these services, a TSO segment included. Ask whether the user can then also log on at a terminal, and close that.
3. The firewall admits the bridge to the new port; keep the FTP rule as long as you may go back.
4. Change the word, run `airgap:validate` and `airgap:deploy`, then the site check once. It logs on once at most and changes nothing:

   ```sh
   oc -n "$NAMESPACE" exec deploy/rag-mcp-ftp-NAME -- python3 -m rosetta.mcp --site-probe \
     --dataset 'LIBRARY(MEMBER)' --library LIBRARY --job-id JOBnnnnn --migrated A.MIGRATED.DATASET --receipt /tmp/receipt.jsonl
   ```

   `zosmf.tls` checks the certificate before any password is sent; `tls_error` there means that `ca_file` did not sign it or that its name is not `host`. `zosmf.recall_refused` shows
   that a migrated data set stays migrated; ask the storage team to confirm it.

*Different from FTP.* One logon serves all reads until z/OSMF ends its token, and refused logons stop all logons as over FTP. At most 4 reads run at once and the others wait as under [sessions](#zos-session-cap); the
first read after a pause can be slow. Messages and log lines say "z/OS" instead of "FTP". Nothing is recalled from migration. Enabled
[jobs](#zos-jobs) go the way the reads go: [jobs over z/OSMF](#zosmf-jobs).

*Log lines,* numbers only:
- `mcp bridge: the z/OSMF logon got no token: status=401 returnCode=8 reasonCode=28`: the password was refused (reason 12: it expired, 28: the user is revoked). Go on as under the [logon stop](#zos-logon-stop).
- `mcp bridge: no usable answer from z/OSMF: …` or `mcp bridge: z/OSMF answer not understood: …`: send the line to the maintainer; it holds no names.
- `mcp bridge: z/OSMF did not confirm: …`: a step of a job got another answer than its confirmation. A submit with `category=6 rc=8 reason=1`: the job is there. A new data set with `category=8 rc=900 reason=7`: not permitted, no space or a wrong volume.
  A deletion with `category=6 rc=12 reason=3` or `category=9`: no CIM server, or no permission for it.

To go back, write `connection: ftp` or take the line out, and deploy.

<a id="zosmf-jobs"></a>
**Jobs over z/OSMF.** With `connection: zosmf` an enabled [`jobs` block](#zos-jobs) sends its jobs, and those of its [programs](#zos-programs), over z/OSMF too ([why so](adr/0027-jobs-on-a-test-system.md#amendment-accepted-2026-12-25-jobs-over-zosmf)). **This has never run against a real z/OSMF.**
- Set `results: spool`: z/OSMF then says how each step ended, so a JCL error is told at once.
- To delete output, the user also needs ALTER for `CANCEL.node.user.job` (class JESJOBS) and the CIM server with its jobs provider. Without them the output stays, and the person who asked is told.

*In the first hour,* on a test system, after the site check. Where it goes otherwise, send the maintainer the log lines that begin with `mcp bridge:`; they hold no name.
1. `CHECK=jcl` and `CHECK=self-test` ([steps 6 and 7](#zos-jobs)) say `ok` at every stage, also when `MSGCLASS` is a held class, and with programs for each language.
2. Assemble a source with `[ ] ^ # @ $` in a comment, and look on z/OS that the stored bytes are those of `code_page`: a wrong page reads back the same.
3. The return codes in a report are those of the job's log.
4. Cancel a job that waits and one that runs: neither is told as still running.
5. `delete` a job: "was deleted" comes only after it is gone. Note how long that takes, and which status it shows until then.
6. No log line has `field=Content-Length`. With one, an output counts as whole only by its number of lines.
7. After a day, compare the log lines with `a submit` with the jobs on z/OS: every job that is there was found (`submitted=yes`).

### Rotate the Pipe secret

Both pods read it only when they start, so replace the value and restart both:

```sh
openssl rand -hex 32 | tr -d '\n' | oc -n "$NAMESPACE" create secret generic zos-pipe --from-file=pipe-secret=/dev/stdin --dry-run=client -o yaml | oc -n "$NAMESPACE" apply -f -
oc -n "$NAMESPACE" rollout restart deploy/rag-agent deploy/rag-openwebui
oc -n "$NAMESPACE" rollout status deploy/rag-agent
oc -n "$NAMESPACE" rollout status deploy/rag-openwebui
```

Until both have restarted, ordinary Docs answers read nothing from z/OS and nothing says so; with [tool research](#owui-tool-research) on, reads go on with its own secret. Then run
`airgap:validate`: it refuses a Pipe secret that is also the tool-research one.

<a id="zos-read-off"></a>
### Switch z/OS reads off

Take `dataset_read`, `member_list`, `dataset_list`, `dataset_lines`, `uss_read`, `uss_list`, `job_status` and `jes_spool_read` out of `TOOL_RESEARCH_TOOLS` first, or validate refuses. Then set `ZOS_READ_ENABLED=false` and
run `airgap:deploy`, which removes the bridge; it holds no data. To stop reads and keep the bridge for the probes, set `ZOS_READ_DRY_RUN=true` instead.

<a id="configuration-contract"></a>
## Operator configuration propagation contract

This section names the keys every site sets, helps you choose the search settings, and gives the rules for site
tunables. A value from `airgap.env` reaches the pods only through validate and the next deploy, or the next ingest for
a key of the ingest.

<a id="keys-every-site-sets"></a>
**Keys every site sets** stand at the top of `airgap.env.example` and first in `airgap:config -- show`. Leave every
other key unset until you need it. These must match the models that are served:

- `EMBED_MODEL`, its name at the gateway, and `DENSE_DIM`, the length of its vectors.
- `EMBED_MODEL_REVISION`, your own statement of the exact weights. Nothing can check it. Change it whenever the
  weights change; the index is then built anew ([steps](install_and_ops.md#upgrade-across-a-rules-change)).
- `GATEWAY_BASE_URL`, ending in `/v1`. `EMBED_BASE_URL`, `LLM_BASE_URL`, `RERANK_BASE_URL` and `CONTEXT_LLM_BASE_URL`
  replace it for one kind of model.

**Keys for one ingest.** Remove them afterwards:

| Key | What it does |
|---|---|
| `INGEST_REINGEST=true` | builds the whole index anew ([when](install_and_ops.md#upgrade-across-a-rules-change)) |
| `INGEST_RETIRE_DOCS` | takes the named documents (`DOCID` or `DOCID@REVISION`, with commas between them) out of the search; first take their files off the corpus volume ([steps](install_and_ops.md#retire-and-delete)) |
| `INGEST_AUTHORIZE_FROM_CATALOG=true` | with the key above, when the record on `ingest-work` was lost: takes the published index as the record |

<a id="settings-preset"></a>
### Settings preset

`SETTINGS_PRESET` sets a list of settings that belong together. It is off by default. `recommended` and `deep-reading`
set five of the search in the manuals, [`deep-tools`](#deep-tools) those of the live tools. Join one of the first two and
the last with a plus sign: `SETTINGS_PRESET=recommended+deep-tools`.

| Key | What it decides | as shipped | `recommended` | `deep-reading` |
|---|---|---|---|---|
| `RETRIEVE_IDENTIFIER_FILL_ENABLED` | for a question that names an identifier: whether places that its exact hits leave free are filled | `false` | `true` | `true` |
| `RETRIEVE_MAX_CHUNKS_PER_DOC` | how many hits one manual may hold | `5` | `10` | `10` |
| `RETRIEVE_SPLIT_MERGE` | how the two sides of a comparison become one list | `by_document` | `by_evidence` | `by_evidence` |
| `ANSWER_SELECT_CANDIDATES` | how many passages the model chooses from | `40` | `80` | `80` |
| `ANSWER_NEAR_TOKENS` | how much further text around the hits an answer reads, in tokens | `0` | `6000` | `12000` |

- **What it brings.** On our test questions more of the needed facts reached the model. The answers themselves were
  not measured. To compare them at your site, let one [evaluation arm](#scheduled-site-evaluation) go back in four
  keys (the fifth cannot stand in an arm):
  `SITE_EVAL_ARMS=ANSWER_NEAR_TOKENS:0+ANSWER_SELECT_CANDIDATES:40+RETRIEVE_IDENTIFIER_FILL_ENABLED:false+RETRIEVE_MAX_CHUNKS_PER_DOC:5`.
- **What it costs.** A longer prompt: up to the last row's tokens in the answer, and 40 more passages in the call that
  chooses them. The first word can come later.
- **Use it.** Set `SETTINGS_PRESET=recommended`, then `airgap:validate` and `airgap:deploy`. Both print
  `Preset recommended: 5 keys, none overridden`.
- **Change one key.** Write it as usual; your value wins, and the line names it. For the shipped value write that
  value (`ANSWER_NEAR_TOKENS=0`).
- **Go back.** Remove the line and deploy. Nothing stored changes.
- **Limits.** `ANSWER_NEAR_TOKENS` needs an index with the [reading position](ingest.md#reading-position); an older
  one adds nothing. With `ANSWER_WINDOW_ENABLED=true` write `ANSWER_NEAR_TOKENS=0` as well.

**Live tools: `deep-tools`.**<a id="deep-tools"></a> More steps, reads and time for a question of [tool research](#owui-tool-research):

| Key | What it decides | as shipped | `deep-tools` |
|---|---|---|---|
| `TOOL_RESEARCH_DEADLINE_S` | seconds of one answer, at most | `keeps the request deadline` | `540` |
| `TOOL_RESEARCH_STAGE_BUDGET_S` | seconds of it for planning and reading, at most | `20` | `300` |
| `TOOL_RESEARCH_MAX_STEPS` | planning calls | `6` | `12` |
| `TOOL_RESEARCH_READS_PER_STEP` | reads that one call may ask for | `1` | `3` |
| `TOOL_RESEARCH_MAX_SOURCE_CALLS` | live reads together | `12` | `20` |
| `TOOL_RESEARCH_MAX_ZOS_CALLS` | z/OS reads | `2` | `10` |
| `TOOL_RESEARCH_MAX_SPLUNK_CALLS` | Splunk searches | `2` | `6` |
| `TOOL_RESEARCH_MAX_GITLAB_CALLS` | GitLab reads | `2` | `6` |
| `TOOL_RESEARCH_MAX_SEARCHES` | further searches of the manuals | `2` | `4` |
| `TOOL_RESEARCH_GUIDANCE_ENABLED` | [your z/OS names and corrections](#tool-research-guidance) for the model | `false` | `true` |
| `TOOL_RESEARCH_NOTES_ENABLED` | [notes on long reads](#tool-research-notes) | `false` | `true` |

- **The times fit your site:** below `ROUTE_TIMEOUT_S`, and below 300 s until the [long answer check](#long-answer-check) has
  passed: as shipped 299 and 66 s.
- **Costs.** A question holds its place longer, and its answer's prompt can more than double. In a window of 131,072 tokens or less many
  long reads are cut so short that a late line can be lost. Check the [z/OS sessions](#zos-session-cap) and [Splunk quota](#splunk-searches-per-turn).
- **Then** repeat the [tool qualification](eval.md#tool-research-qualification). No real model was measured.

<a id="evidence-supply"></a>
### Give the model more of the manuals

Use these keys when answers miss facts that stand in the manuals. Change one step at a time and compare on your own
model, for example with `SITE_EVAL_ARMS`: more text is not always a better answer. `recommended` sets steps 2, 4 and 7.
Count about 1,000 tokens for an excerpt.

| Step | Key | What it does | Cost |
|---|---|---|---|
| 1 | `ANSWER_HIT_LIMIT` (16, to 100) | more excerpts in the answer | 1,000 tokens each |
| 2 | `RETRIEVE_MAX_CHUNKS_PER_DOC` (5, to 100) | more excerpts of one manual, in the same number | none |
| 3 | `RETRIEVE_PREFETCH_LIMIT` (40, 24 to 100), or `RERANK_CANDIDATES` (50, 10 to 300) with the reranker | a longer list to choose from | the reranker reads more |
| 4 | `ANSWER_SELECT_CANDIDATES` (40, 2 to 100) | more passages for the call that chooses | 250 tokens each |
| 5 | `ANSWER_SELECT_EXCERPT_CHARS` (600, 100 to 8192) | how much of each passage that call reads | extra characters ÷ 4, for each passage |
| 6 | `ANSWER_DOCUMENT_FRONT_CHUNKS` (0, to 128) | the [start of a manual](#document-front) that the question names | 1,000 tokens each, on such questions |
| 7 | `ANSWER_NEAR_TOKENS` (0, to 32000) | [passages near the hits](#near-passages) that fit the question | at most that many tokens |
| 8 | `ANSWER_WINDOW_ENABLED` (`false`) | the [text around the best hits](#reading-window), instead of step 7 | 1,000 tokens each, 128 as shipped |

- Keep `ANSWER_HIT_LIMIT` below `ANSWER_SELECT_CANDIDATES`, or no choice is made; validate says so.
  `ANSWER_SELECT_ENABLED=false` says that you want that.
- Raise step 2 together with step 1 or 3 when the answers lie in one manual; otherwise the new places go to other
  manuals.
- Without the reranker a search returns at most twice `RETRIEVE_PREFETCH_LIMIT` hits. With it, keep
  `RERANK_CANDIDATES` at least as high as steps 1 and 4.
- Research mode needs [`RESEARCH_MAX_PACKED_EXCERPTS`](#research-packed-cap) above `ANSWER_HIT_LIMIT`; validate
  refuses the rest.
- What does not fit `LLM_MAX_MODEL_LEN` is left out (`evidence_omitted` in the response). When the choosing call does
  not fit, the response says `select_fallback: prompt_budget` and the order of the search is used: look for it before
  you judge steps 4 and 5.

<a id="site-tunables"></a>
### Rules for site tunables

A *site tunable* is a setting of the agent or the ingest that you may change without a new release. The end of
`airgap.env.example` lists each with its range and its default.

- Set it in `airgap.env` or in the shell, not after a task name: there it is refused.
- Write numbers plainly (`24`, `0.5`) and switches as exactly `true` or `false`. A value outside the range is refused
  before any change, and the message gives the range.
- Validate and deploy print `Site tunables set: KEY=value, ...`. A second line,
  `Measured site tunables away from their default`, names keys whose default we chose by measurement: with them the
  release was not evaluated.
- No value means "no limit" or switches a protection off; the one exception is `STATE_OF_PLAY_ZOS_STRIP_ENABLED`
  ([state of play](#state-of-play)).
- To go back, remove the line and deploy, or run the next ingest for an ingest key.

<a id="search-fixes-rollout"></a>
### Search by name and Hebrew prefixes

All of these are off by default and need no model call. To go back, remove the lines; a phrase index that was built
stays, unused.

- **Hebrew prefixes.** `QUERY_HEBREW_PREFIX_VARIANTS_ENABLED=true` also searches a Hebrew word with and without its
  attached prefix. `QUERY_HEBREW_PREFIXES` holds the list.
- **Data set names as one phrase.** Set `INGEST_TEXT_PHRASE_INDEX_ENABLED=true` and run an ingest; it builds one more
  copy of the index, as a rule without embedding. Run the ingest once more. When its log has `text_phrase_index` with
  `index: present`, set `RETRIEVE_NAME_PHRASE_ENABLED=true` and deploy. A question that names a data set then finds
  passages with that exact name first. `name_phrase_fallback` in the agent's log means that the index is missing or
  too slow (`RETRIEVE_NAME_PHRASE_TIMEOUT_MS`, 2000); the ordinary search answered.

<a id="name-sweep-rollout"></a>
- **Where a name is used.** `NAME_SWEEP_ENABLED=true` opens `POST /v1/where-used` for programs; the chat does not use
  it yet. It lists every place that holds one exact name ([rules](retrieval.md#name-sweep)). It needs the same index
  and refuses without it (`name_sweep_index_missing`). First compare a few counts with your own search in the library:
  `python -m rosetta.tools.name_sweep_count NAME --doc-id <the converted library>` in the agent pod.
  `NAME_SWEEP_MAX_CHUNKS` (2000) and `NAME_SWEEP_TIMEOUT_S` (10) bound one search.

<a id="key-birth-rule"></a>
### For people who add a key

`scripts/airgap/key_table.py` owns every key, `scripts/airgap/tunables.py` the tunables. First say why no existing
key, derived value or fixed rule does the job.

1. Add one entry with its `lifecycle`. Its type (or `form`, `key_forms.py`) and its `helm_path` are all that the checks
   and the chart's values need. A temporary one (`rollout`, `compat`) also names what ends it (`exit_evidence`) and its
   review date (`review_by`). An ended key goes to `RETIRED_KEYS`.
2. Run `python3 -I scripts/airgap/operator_keys.py --write` and
   `.venv/bin/python scripts/extension_surface.py --write`.
3. `python3 -I scripts/airgap/operator_keys.py --check` names every place where the key is still missing. The
   maintainer adds the lines for the Taskfile (`--taskfile-bridge`).

<a id="limits-file"></a>
### Limits file

Some limits have no key in `airgap.env`. When one of them stops your users, change it here.

1. Copy `limits.yaml.example` to `limits.yaml` beside `airgap.env`. Every line of the copy is a comment.
2. Take the comment sign away from the group and from the limit, for example:

   ```yaml
   splunk:
     max_templates: 40
   ```
3. Set `LIMITS_FILE=limits.yaml` in `airgap.env`, then run `airgap:validate` and `airgap:deploy`. Both print every
   changed limit with its default. The deploy restarts only the pods in the last column; except OpenObserve each logs
   `limits_changed` with the names.

To go back, remove the limit and deploy; to end all, remove `LIMITS_FILE` too and move the file away. Keep
`openobserve.storage_size` once the volume has grown: a volume never shrinks, and the deploy fails without the line.

Python on the bastion needs PyYAML. An editor can check the file with `scripts/airgap/limits.schema.json`. A wrong
name or value is refused before any change. Where the table says "not measured", raise the limit in steps. What
protects the z/OS account cannot be raised. Only `zos.max_refused_names` and `zos.max_refused_names_per_person` can be
switched off, with 0 ([when](#zos-no-lists)).

<!-- limits.yaml: generated by operator_keys.py --write, do not edit -->

| Limit | Default | Range | What it limits | When it is reached | Why not more | Moves with | Restarts |
|---|---|---|---|---|---|---|---|
| `chat.kept_citations` | 40 | 10 to 400 | Manual pages that the summary of a long chat keeps by name. | Nothing is shown. An older page is no longer in the summary, so a later question can lose sight of it. | A summary of 400 pages is about 80000 characters in the chat and in the prompt; more is a list nobody reads. The highest value is not measured. | CHAT_COMPACT_AT_TOKENS: a quarter of it is the room for the whole summary in a prompt. Pages beyond the default 40 take only what is free there. | rag-agent |
| `chat.kept_names_chars` | 2000 | 500 to 20000 | Characters of the names (data sets, jobs, members) that the summary of a long chat keeps. | Nothing is shown. At the default about 90 data set names are kept, the most used and the newest first. | At 20000 it is about 900 names. A summary is read before every answer, so do not raise it where chats seldom name things. The highest value is not measured. | CHAT_COMPACT_AT_TOKENS: a quarter of it is the room for the whole summary in a prompt. Names beyond the default 2000 characters take only what is free there. | rag-agent |
| `chat.message_max_chars` | 131072 | 1000 to 500000 | Characters of one chat message, a pasted log for example; without CHAT_COMPACT_AT_TOKENS also of the whole chat. | "This message is longer than the documentation service accepts", with the limit; older messages of a chat are left out to fit it. | Each open request holds its text in memory. The proxy in front of Open WebUI takes 8 bytes for each character (1 MiB at the default): a temporary or an edited chat sends a message more than once, and a Hebrew character is 2 bytes. | LLM_MAX_MODEL_LEN: of a message that does not fit the window only the start and the end are used. REQUEST_MAX_BODY_BYTES must hold 4 bytes for each character. | rag-agent and rag-openwebui |
| `deploy.rollout_wait_s` | 0 | 0 to 7200 | The least time in seconds that the deploy waits for each workload to become ready. Kubernetes then also lets a workload stand still for ten times as long before it calls it failed, because the waits follow each other. 0 keeps both as the release has them (waits of 120 to 990 as shipped). | "rollout of ... did not succeed within ...", or the same for a gateway: the release is applied, and the later steps of the deploy did not run. | Two hours for one workload is a fault, not a slow start. A high value only delays the message of a deploy that failed. The highest value is not measured. | Nothing. | nothing: no pod starts again |
| `generations.wait_s` | 3600 | 600 to 82800 | Seconds that the generations command waits for its Job. | The command stops waiting and reports a failure, although the Job may still be running. | The Job itself ends after 24 hours. While old data is disposed of the agent is stopped, so this is also the longest time without answers. The highest value is not measured. | Nothing. | nothing: the deploy scripts read it |
| `gitlab.max_read_bytes` | 65536 | 65536 to 1048576 | Bytes of one GitLab file or job log that the agent keeps. | The answer says that only part of the text was read; the rest cannot be asked for. | The GitLab gateway reads at most 1 MiB of a file unless its file says more. Without a large model window a higher value changes nothing. | backend.max_file_bytes and limits.max_result_bytes of the GitLab gateway file; reads.window_share. | rag-agent |
| `guidance.max_kinds` | 6 | 1 to 40 | Kinds of library of the site map whose library names the model is shown for one question. | Of the further kinds the model sees what they are called and not their libraries. It can still ask for them. | A site map holds at most 40 kinds. Every kind shown is one more line for the model to weigh. The highest value is not measured. | Nothing. | rag-agent |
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
| `reads.planner_chars` | 4000 | 2000 to 60000 | Characters of each live read that the model sees while it chooses the next read. | Nothing is shown. The model sees only a part of a longer result, so it can miss a name in the rest. Of a GitLab search or list only the rows that fit are taken, and the model can ask for the next ones. How much of the result the answer uses is a limit of its own, reads.window_share. | With 12 reads 60000 characters each are about 200000 tokens. Every planning call reads all of it again, so each step becomes slower. The highest value is not measured. | TOOL_RESEARCH_LISTING_ROWS: a member list is cut to the smaller of the two, at about 60 characters a row. | rag-agent |
| `reads.window_share` | 0.25 | 0.1 to 0.6 | Part of the model's free window that all live reads of one answer share. | The answer says of a read that only part of it was used, or that it was left out for space. | A long question may take half of the window, so above 0.6 nothing is left for the manuals. Raise it for deep reads of members, not for ordinary questions. The highest value is not measured. | LLM_MAX_MODEL_LEN. It bounds zos.max_read_bytes, gitlab.max_read_bytes and splunk.max_result_bytes. | rag-agent |
| `rerank.passage_chars` | 3000 | 1000 to 10000 | Characters of each passage that the reranker is given; a passage it refuses is sent once more at two thirds. | Nothing is shown. A fact later in a passage does not count for the order of the results. | A stored passage has at most 8191 bytes, so 10000 characters hold any of them whole. A Hebrew or a listing token is about 1.2 characters: 3000 characters need a reranker window of 2500 tokens. A passage beyond the window is refused or cut there. The highest value is not measured. | The window of the served reranker, RERANK_BATCH_SIZE and RERANK_TIMEOUT_S. | rag-agent |
| `search.embed_wait_s` | 10 | 1 to 60 | Seconds after which an embedding endpoint that has not answered counts as away. With WORD_SEARCH_FALLBACK_ENABLED on it is the wait of each question and of the readiness check; with it off, of the readiness check alone. | With the fallback on: "At least one search for this answer could use only the words of the question", and the pod stays ready. With it off: three readiness checks in a row that fail take the pod out of service. | After a minute the user has gone. The readiness check ends after 11 seconds in all, so with the fallback off a value above 10 changes nothing. The highest value is not measured. | WORD_SEARCH_FALLBACK_ENABLED. | rag-agent |
| `search.message_identifiers` | 12 | 12 to 100 | Message ids, abend codes and member names of a pasted log that are searched in the manuals. | Nothing is shown. Names beyond this number are not searched. Message ids are taken first, then abend codes, then member names. | The searched text is cut to EMBED_MAX_INPUT_CHARS and 100 names fit it. Many names in one search make each of them weaker: ask in two questions instead. The highest value is not measured. | ANSWER_HIT_LIMIT: more names need more excerpts. | rag-agent |
| `search.qdrant_timeout_s` | 30 | 5 to 120 | Seconds that the agent waits for one search in Qdrant. | "search failed", or an answer without excerpts. | A search that needs two minutes is a fault of Qdrant, not a slow one. It must end before the answer's own deadline. The highest value is not measured. | REQUEST_DEADLINE_S and, with research mode, its stage budget. | rag-agent |
| `splunk.max_result_bytes` | 65536 | 65536 to 1048576 | Bytes of one Splunk result that the agent keeps. | The answer says that rows were left out. | 1000 rows of 1000 bytes are 1 MiB. Without a large model window a higher value changes nothing. | limits.max_result_bytes of the Splunk gateway file; reads.window_share. | rag-agent |
| `splunk.max_rows` | 200 | 50 to 1000 | Rows of one Splunk result that the agent keeps. | The answer says that rows were left out. | The Splunk gateway takes at most 1000 rows. A search that counts gives a better answer than more rows. | backend.max_rows and limits.max_rows of the Splunk gateway file; splunk.max_result_bytes. | rag-agent |
| `splunk.max_templates` | 12 | 1 to 200 | Search templates of the Splunk gateway file that may be offered to the agent. | The Splunk gateway refuses its file and does not start. | Every planning call names every offered template: those that fit the question best in whole, the others shortened. With many similar templates the model chooses the wrong one more often. The highest value is not measured. | LLM_MAX_MODEL_LEN. | rag-agent and rag-splunk-gateway |
| `tracing.sample_ratio` | 1 | 0 to 1, cannot be raised | Part of the requests of which a trace is stored; 1 is all, 0 none. | A question whose trace you look for was not stored. | 1 is all of them. Lower it only when the volume of OpenObserve fills; logs and metrics stay complete. | openobserve.storage_size and OPENOBSERVE_RETENTION_DAYS. | rag-agent and rag-splunk-gateway and rag-gitlab-gateway and rag-mcp-ftp and the next ingest Job |
| `zos.max_listing_lines` | 10000 | 1000 to 50000 | Lines the z/OS bridge reads of one library's directory, one for each member, or of one data set list, one for each name. | The model is told that the bridge stopped reading after this many lines, so members or names may be missing. The answer says that only part of the list was used. | 50000 lines are about 4 MB in the bridge, about 70 MB over z/OSMF. The list must still arrive within the time of one z/OS call. The highest value is not measured. | ZOWE_MCP_TIMEOUT_S. | rag-mcp-ftp |
| `zos.max_log_scan_bytes` | 16777216 | 1048576 to 67108864 | Bytes of one job log that the z/OS bridge reads through to find its end, and of one data set that dataset_lines looks through. | Of a longer log only the start is shown; of a longer data set the lines after that are not looked at. The answer says so. | The bridge reads for a part of ZOWE_MCP_TIMEOUT_S (8 seconds at its default), so on most lines a higher value alone changes nothing. Every byte is read from z/OS each time. | `ZOWE_MCP_TIMEOUT_S`: the bridge reads for a part of that time. | rag-mcp-ftp |
| `zos.max_read_bytes` | 262144 | 65536 to 950000 | Bytes of one z/OS member, data set or job log that is read. | The answer says that only part of the text was read; the rest can be asked for only with dataset_lines. | The agent takes at most 1000000 bytes with the frame around the text. Without a large model window a higher value changes nothing. | reads.window_share. | rag-agent and rag-mcp-ftp |
| `zos.max_refused_names` | 12 | 0 to 12, cannot be raised | Names that z/OS may refuse for all users together in 15 minutes, where the security product decides what may be read. 0 is no limit; docs/deploy.md#zos-no-lists says when to set it. | "too many names were refused": z/OS reads stop for up to 15 minutes, for everybody. | It protects the shared z/OS user from being suspended. Keep it below the number of violations at which your security product acts. | zos.max_refused_names_per_person must not be higher, so for no limit both are 0. | rag-mcp-ftp |
| `zos.max_refused_names_per_person` | 4 | 0 to 4, cannot be raised | The same for one user. 0 is no limit. | "too many names were refused", for that user only. | It protects the shared z/OS user from being suspended. | zos.max_refused_names. | rag-mcp-ftp |

<!-- end of limits.yaml -->

### Models file

With a models file one deployment serves up to five reasoning models, each with its own settings. Without it the
settings of the one model stand in `airgap.env`.

1. Copy `models.yaml.example` to `models.yaml` beside `airgap.env` and fill it. The first model is the default one.
2. Take every setting of the table below out of `airgap.env`; a leftover is refused by name. Names of Secrets,
   addresses and switches of whole features stay there.
3. Set `LLM_MODELS_FILE=models.yaml`, then run `airgap:validate` and `airgap:deploy`. Both print each model's settings
   and what changes for the running agent.

To change a model, edit the file and deploy; to go back, restore the old file and deploy. A release that does not know
the file needs the settings in `airgap.env` again. A text such as `no` or `1.5` needs quotes;
`scripts/airgap/models.schema.json` lets an editor check the file.

- A model must be in the file **and** allowed by the gateway key. A person whose own key does not allow it still sees
  the level, and its answers fail.
- Users choose [answer levels](#owui-answer-levels), or models too with a [menu](#model-menu). A model that neither uses is reached only by API
  clients that name it; validate says so.
- Logs, answer records and the feedback report name a model by its id in the file (`model_id`).

<a id="served-window"></a>
**The served window.** Validate and deploy ask the model server how long its window is, from inside the running agent
pod. If `window` (or `LLM_MAX_MODEL_LEN`) is larger, they stop before any change. On a first install, or with another
model address, only the new pod can ask: a wrong value then fails the deploy at its end. Correct it and deploy again.

`Served window: NOT verified` with a reason means that nobody answered or that the server does not say: check the
window yourself. LiteLLM's own figure (`max_input_tokens`) is only printed: it can be that of a public model with the
same name.

<a id="answer-levels"></a>
**Which model answers at Low, Medium and High.** An optional block beside `models`; this is the default, written out:

```yaml
levels:
  low:    {effort: quick, plan_steps: 2}
  medium: {effort: standard}
  high:   {effort: thorough}
```

| Field | Sets | Values | Default |
|---|---|---|---|
| `model` | the model that answers | the id of a served model of this file | the first one |
| `effort` | which of the model's `reasoning` settings | `quick`, `standard`, `thorough` | as above |
| `plan_steps` | planning calls of one question at most, with live tools | 1 to 30, never above `TOOL_RESEARCH_MAX_STEPS` | Low 2, else the site's limit |

A level that names no model follows the first model of the file, also after you change the order; the deploy shows
that as a change of `LLM_MODEL_ID`.

<a id="model-menu"></a>
**A menu of models (accepted 2026-12-28).** Off without this block. With it people choose the model with `/model` or in
the list, and the level with [`/effort`](agent.md#model-menu):

```yaml
menu:              # the models of the list, in this order; the first one is for new chats
  alpha:           # low, medium and high
  beta:            # only these two; medium must be one
    low: {plan_steps: 6}
    medium:
```

- *Levels.* `effort` and `plan_steps` that do not stand here come from `levels`, so Low makes at most 2 planning steps
  with every model. The deploy prints what each level sends.
- *Who sees them.* The deploy needs `admin-api-key` for the new entries. An entry gets the groups of *Rosetta – Medium*
  once, when a deploy makes it. While nobody may use Medium, the deploy says so and makes none. After that an admin
  sets an entry's groups; a change of Medium's groups does not change them.
- *What it hides.* The three levels leave the list and still answer the chats that have them.
- *A model taken out* is gone from its chats: they go on with the first model, whose name they show.
- *Going back.* Take the block out and deploy, or deploy an earlier release: the three levels stand in the list again, and
  a chat with a model of the menu goes on with the user's default model. A tab that was open says "Model not found" until it is
  loaded again. Lines with /effort in older chats then go to the model like any other words.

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
| `tools` | `LLM_TOOLS` | list of dataset_read, manuals_search, splunk_search, read_file, read_job_log, member_list, job_status, jes_spool_read, splunk_explore, dataset_list, dataset_lines, search_code, list_repository_tree, list_pipelines, list_pipeline_jobs, list_issues, get_issue, list_issue_notes, list_commits, list_merge_requests, get_merge_request, get_merge_request_diffs, list_projects, uss_read, uss_list | unset gives the model every tool the site allows |
| `modes` | `LLM_MODES` | list of research, coding | unset gives the model every mode the site has on |
| `temperature` | `LLM_TEMPERATURE` | 0 to 2 | 0.2 |
| `planning.research_excerpts` | `RESEARCH_PLAN_MAX_EXCERPTS` | 1 to 64 | 16 |
| `planning.research_excerpt_chars` | `RESEARCH_PLAN_EXCERPT_CHARS` | 100 to 4000 | 2000 |
| `planning.research_tokens` | `RESEARCH_PLAN_MAX_TOKENS` | 32 to 32768 | 8192 |
| `planning.tool_tokens` | `TOOL_RESEARCH_PLAN_MAX_TOKENS` | 32 to 32768 | 8192 |
| `planning.tool_effort` | `TOOL_RESEARCH_PLAN_EFFORT` | lowest, low, medium, high, xhigh | lowest |
| `compact_at` | `CHAT_COMPACT_AT_TOKENS` | 32000 to 1000000 | unset keeps the last CHAT_MAX_TURNS messages, each cut to CHAT_MAX_PRIOR_TURN_CHARS |
| `task_window` | `LLM_GOAL_WINDOW_TOKENS` | 65536 to 1000000 | unset uses the window up to 262144 |
| `task_compact_at` | `LLM_GOAL_COMPACT_AT_TOKENS` | 32768 to 900000 | unset waits until a longer conversation would no longer fit |

<!-- end of the models.yaml fields -->

- **`reasoning.standard: medium`** is short for the same effort on a simple and on a complex question.
- **`enabled: false`** keeps a model in the file without serving it. If it was the first one, the next enabled model
  becomes the default.
- **`modes`** takes away what `airgap.env` has on: `research` (`RESEARCH_MODE_ENABLED`) and `coding`
  (`ANSWER_CODING_MODE_ENABLED`). An empty list leaves neither.
- **`tools`** takes away live tools that `airgap.env` allows (`TOOL_RESEARCH_TOOLS`, and `dataset_read` with
  `ZOS_READ_ENABLED`). Naming one that is not allowed there is refused, also after you switch a feature off.

Give a new model `tools: []` until its [qualification](eval.md#tool-research-qualification) has passed; nothing else
stops an unproven model from using live tools. Name the tools you plan:
`sh scripts/airgap/qualify_tools.sh --model-id <id> --tools <tool,tool>`.

<a id="scheduled-site-evaluation"></a>
### Scheduled site evaluation (default OFF)

At night Rosetta can test other settings on questions that it writes from the site's manuals, with the site's models and a copy of the agent that no user reaches ([what it compares and how to read it](eval.md#scheduled-evaluation-at-a-site)). It changes nothing: a result is a page that may recommend a key to set by hand
*(ADR-0020, proposed)*.

| Key | Default | Rule |
|---|---|---|
| `SITE_EVAL_ENABLED` | `false` | Adds the CronJob and the claim `rag-site-eval` |
| `SITE_EVAL_START` | `01:30` | Daily start, by the cluster's clock |
| `SITE_EVAL_WINDOW_MINUTES` | 240 | 30 to 720. No question or answer starts after it, and the copy of the agent is stopped |
| `SITE_EVAL_MAX_CALLS` | 600 | 102 to 20000 model calls a night; the lowest is what a rehearsal can need |
| `SITE_EVAL_PAUSE_S` | 2 | 0 to 60 seconds after each question written and each answer |
| `SITE_EVAL_CONCURRENCY` | 1 | 1 to 4 answers at once, not above `REQUEST_MAX_CONCURRENT`, and never more than the next key allows |
| `SITE_EVAL_STOP_AFTER_FAILURES` | 3 | 1 to 10 failed calls one after the other end the night |
| `SITE_EVAL_ROWS` | 200 | 48 to 400 questions for a comparison; a change starts a new one |
| `SITE_EVAL_ARMS` | none | What to test, below |

**Load.** The nights use the agent's own gateway key; of all Secrets the pod gets only the model keys and the read-only Qdrant key. It takes the resources of one agent pod, for which the namespace's quota needs room. A Job still at work 20 minutes after the window is stopped.

Each call is counted before it starts, at the most that it can cost: an answer as up to 4, up to 5 with `LLM_STREAM`, and more with research mode. Embedding and rerank requests are not counted, nor are the small extra requests of a prompt that is too long. When a call
takes more than about 22 seconds, the window ends the night before 600 calls.

**What to test.** `SITE_EVAL_ARMS` lists up to 12 *arms*, each compared with today's settings in turn. An arm is `KEY:value`, or up to 4 of them joined by `+`; `,` stands between arms; no blanks, no quotes: `SITE_EVAL_ARMS=ANSWER_HIT_LIMIT:32,ANSWER_SELECT_ENABLED:false`. `default` is the
list of the release *(proposed)*. `none`, the same as no value, compares today's settings with themselves once, which takes calls too, and is then idle. The keys that an arm may change:
- *what is found and packed:* `ANSWER_HIT_LIMIT`, `RETRIEVE_MAX_CHUNKS_PER_DOC`, `RETRIEVE_MAX_CHUNKS_PER_PAGE`, `RETRIEVE_IDENTIFIER_FILL_ENABLED`, `RETRIEVE_HEADING_ENTRIES_ENABLED`, `ANSWER_EXPAND_ENABLED`, `ANSWER_NEAR_TOKENS`, `ANSWER_WINDOW_ENABLED`, `ANSWER_WINDOW_PER_SIDE`, `ANSWER_WINDOW_HITS`, `ANSWER_WINDOW_BUDGET`,
  `READ_WHOLE_ENABLED`, `ANSWER_EXCERPT_NUMBERS_ENABLED`;
- *selection:* `ANSWER_SELECT_ENABLED`, `ANSWER_SELECT_CANDIDATES`, `ANSWER_SELECT_IDENTIFIERS_ENABLED`, `ANSWER_SELECT_BY_NEED_ENABLED`, `ANSWER_SELECT_EXCERPT_CHARS`, `ANSWER_SELECT_TIMEOUT_S`;
- *reranking,* when `RERANK_BASE_URL` is set ([example](eval.md#rerank-depth-arms)): `RERANK_ENABLED`, `RERANK_CANDIDATES`, `RERANK_IDENTIFIERS_ENABLED`;
- *effort:* `LLM_REASONING_EFFORT_SIMPLE`, `LLM_REASONING_EFFORT_COMPLEX`, `LLM_THINKING_RESERVE_TOKENS_SIMPLE`, `LLM_THINKING_RESERVE_TOKENS_COMPLEX`;
- *research:* `RESEARCH_MODE_ENABLED` (needs `REQUEST_DEADLINE_S`) and, while it is on, `RESEARCH_MAX_ROUNDS`, `RESEARCH_MAX_SEARCHES`, `RESEARCH_MAX_PACKED_EXCERPTS`, `RESEARCH_SELECT_ENABLED`.

`airgap:validate` refuses another key, a value out of its range or equal to today's, reranking without `RERANK_BASE_URL`, a research key without research mode, or an effort that `LLM_REASONING_EFFORTS` does not list. It names the arm by its place in the list, never by its value. An arm without effect here, such as a window size while the window is off, passes; the night closes it as `arm_not_applicable`.

*How long it takes.* With the defaults a comparison ends after about 4 nights when half of the questions written are usable, after 6 when a quarter are, and after 9 when a tenth are; with `LLM_STREAM` after 6, 9 and 16. The run's `rate` is the measured share. An arm asks every question once more, which adds a night or two.

**Switch on.** Set `SITE_EVAL_ENABLED=true`, deploy, and start a short trial with `sh scripts/airgap/site_eval.sh rehearse` (up to 20 passages, 2 questions). It returns at once. Then `sh scripts/airgap/site_eval.sh status`, which only reads, shows `ran` with `rehearsed`, or `failed` with the reason; rehearse
again after a correction. Until a trial has passed under a release, every night is such a trial. No command starts a full night.

**Look at the nights** with the same `status`: the schedule, the claim, each run with its result, and the page of the newest pod, without any text of questions, answers or manuals; the pod of a rank sweep has none. `endpoint_pressure` means that several calls in a row failed: look at the model's endpoint before the next night. `idle` nights had nothing left to test, or too few usable questions.

**Rank sweep.** `sh scripts/airgap/rank_sweep.sh --generated` compares rerank settings on the questions kept here, while the evaluation is on, by ranking alone; `--questions FILE --state FILE` does it with your own questions in a serving agent pod, so in quiet hours ([what it measures](eval.md#rank-sweep)). Both need `RERANK_BASE_URL` and
`RERANK_MODEL`, may run while `RERANK_ENABLED` is off, and refuse while an ingest or generations Job runs.

With `--generated` it is the Job `rag-site-eval-ranksweep-<UTC time>`, whose result is in its log. It is stopped 15 minutes after `--minutes` (120). Start it well before `SITE_EVAL_START`, because the night may have to wait for it.

<a id="site-eval-disposal"></a>
**Disposal of a corpus generation.** `generations.sh dispose --execute` refuses while the evaluation is on or a run of it has not ended, because it reads the corpus. Set `SITE_EVAL_ENABLED=false`, deploy, wait for a running night to end, dispose, set the key to `true` again and deploy.

**Switch off.** `SITE_EVAL_ENABLED=false` and a deploy remove the CronJob and keep the claim `rag-site-eval` (1 GiB), which holds the results, the counted calls and the questions (files of mode 0600), but no answers, prompts or manual passages. Deleting the claim deletes them.

<a id="default-changes-1274"></a>
### Answer features you can switch

These settings decide how an answer is prepared. Change one at a time in `airgap.env`, run `airgap:deploy` and compare
answers, for example with [an evaluation at your site](eval.md#at-a-site). To go back, remove the line and deploy.

An upgrade can bring other defaults. These lines keep the answers of early releases: `ANSWER_HIT_LIMIT=8`,
`RETRIEVE_MAX_CHUNKS_PER_DOC=3`, `CHAT_MAX_PRIOR_TURN_CHARS=1000`, `LLM_TOKEN_COUNT_SOURCE=tokenize`, and `false` for
`CHAT_FOLLOWUP_ANCHOR_ENABLED`, `ANSWER_SELECT_ENABLED`, `ANSWER_EXPAND_ENABLED`, `ANSWER_CODING_MODE_ENABLED` and
`OPENWEBUI_RATINGS_ENABLED`.

| Key | Default | What it does | What it costs, when to change it |
|---|---|---|---|
| `CHAT_FOLLOWUP_ANCHOR_ENABLED` | `true` | A follow-up that names nothing is searched together with the question before it | `false` when answers stick to the old subject |
| `CHAT_FOLLOWUP_TOPIC_ENABLED` | `false` | `true`: together with the last earlier question that [names its subject](agent.md#follow-up-topic), so two short follow-ups in a row keep it | No model call; not measured |
| <a id="default-changes-1368"></a>`ANSWER_SELECT_ENABLED` | `true` | A short model call [chooses](agent.md#candidate-selection) the best of 40 found passages, unless the question names an identifier | One more call for each such question: check the rate limit and quota of the key. `false` when it is too slow |
| <a id="select-timeout"></a>`ANSWER_SELECT_TIMEOUT_S` | none; 1 to 299 | Ends that call after so many seconds; the answer then takes the order of the search | Set it when the call is often slow. The response then has `select_fallback: timeout` |
| `ANSWER_EXPAND_ENABLED` | `true` | Adds up to 16 passages that stand [next to](agent.md#neighbour-expansion) the found ones | Longer prompts, no model call |
| `ANSWER_CODING_MODE_ENABLED` | `true` | Requests for JCL, REXX, HLASM or C count as complex and get instructions of their own | `false` when plain answers serve you better; code blocks keep their language mark |
| `ANSWER_SPL_MODE_ENABLED` | `false` | `true`: the same for Splunk searches, before coding mode when both fit | `true` when users ask for searches |
| `OPENWEBUI_RATINGS_ENABLED` | as `FEEDBACK_ENABLED` | Rating buttons under an answer | `false` hides them; `true` without the feedback service is refused |
| `OPENWEBUI_REFERENCES_ENABLED` | `false` | `true`: numbers in a chat answer open their excerpt, and [one section](agent.md#references-by-source) lists the references by document | Refused unless every served model has `ANSWER_EXCERPT_NUMBERS_ENABLED`. No model call. Open WebUI restarts. [State of play](#state-of-play) and the summaries of long chats do not carry the pages that such answers cite; state of play then says that none was cited |

<a id="default-change-earlier-messages"></a>
**Earlier messages: `CHAT_MAX_PRIOR_TURN_CHARS`** (60000, 200 to 200000). An earlier message is sent whole up to this
length when the window has room, so the model can correct a script it wrote. Without room it is shortened, with a
mark, but its first 4,000 characters stay. Long chats then have longer prompts and a later first word; `4000` avoids
that.

**Long chats kept whole: `CHAT_COMPACT_AT_TOKENS`** (off; 32000 to 1000000). A chat is sent whole until a prompt
reaches this size. Then the model writes a [summary](agent.md#chat-auto-compact) of the older part after its answer;
the newest messages stay word for word. `CHAT_MAX_TURNS` and `CHAT_MAX_PRIOR_TURN_CHARS` no longer count.

- For a window of 262144 tokens with the shipped reserves use 235000; validate names the highest value that fits. With
  a [models file](#models-file) it is `compact_at` of each model.
- The summary is one more model call and takes one of the `REQUEST_MAX_CONCURRENT` places while it runs. It ends at
  `REQUEST_DEADLINE_S`: raise that only when summaries often fail.

<a id="prompt-order-chat-first"></a>
**Answers in long chats that begin sooner: `PROMPT_ORDER=chat_first`** (default `retrieval`) (proposed). The
instructions for one kind of question (code, SPL, a live read) then stand in the last message. The beginning of the
prompt stays the same, and the model server need not read the whole chat again ([what is sent](agent.md#chat-first)).

- **It needs** `CHAT_COMPACT_AT_TOKENS`, a model server that keeps the beginnings of prompts (vLLM does), and a
  gateway that sends all questions of a chat to the same server: ask the platform team. Without them nothing gets
  faster.
- **Compare the answers first;** we did not. A model can follow instructions in a message less strictly. Ask the same
  long chats with both values ([`--sessions`](eval.md#answer-eval)): are pages cited, is what they do not confirm
  marked `VERIFY`, is the language that of the question?
- **Is it faster?** Ask one kind of question, then another, and compare `ttft_ms` of the `answer` call in the [turn
  record](agent.md#turn-record).

The third value, `stable_cache`, puts the question after the excerpts
([order](agent.md#4-prompt-assembly-and-budgets)). Compare answers before you keep it, too.

<a id="ci-policy"></a>
## CI and reviewer maintenance policy

For whoever changes a pipeline or a workflow.

- **GitLab and GitHub check the same.** Change `.gitlab-ci.yml` and the GitHub workflows together; a test compares
  them.
- **GitLab reaches nothing outside:** images come from `CI_APPROVED_REGISTRY`, packages from the job image. No job
  deploys, packs, builds an image or holds a signing key. The runners have a namespace of their own, never the live
  one ([ADR-0009](adr/0009-gap-fork.md)). Examples: `deploy/workspace/runner-gate.example.toml` and
  `runner-wip.example.toml`.
- **The job image is the dev kit** at the digest in `scripts/tools/devkit-pin.txt`; leave `CI_PYTHON_IMAGE` unset.
  Merge a change of the kit with that file untouched; after the build on `main` a second pull request records key and
  digest there and in `.gitlab-ci.yml`.
- **On GitHub** each job has only the rights it needs and a time limit, and names actions by full commit. Downloads
  have a version and a SHA256 in the repository.
- **A rehearsal** uses the bundle as it is, behind the [egress boundary](#kind-egress-boundary), and shows the healthy
  state again after each planted fault.

<a id="adfs-claims-check"></a>
## AD FS claims check (bastion, before any Open WebUI deploy)

This check shows whether AD FS issues what Open WebUI needs, before anything is deployed.
`scripts/openwebui/adfs_claims_check.py` runs on the bastion with Python alone and talks only to AD FS. It
prints claim names, counts, sizes and yes or no, never a token, the secret, an identity or a claim's value, and
ends with the `OPENWEBUI_OIDC_*` lines for `airgap.env`. It does not verify the ID token's signature.

With the `signed-in` role of the [claim rules](#docs-front-end):

```sh
python3 -I scripts/openwebui/adfs_claims_check.py --paste \
  --redirect-uri https://<openwebui-host>/oauth/oidc/callback \
  --issuer https://<adfs-host>/adfs --client-id <client-id> \
  --client-secret-file <file> --ca-bundle <ca.pem> \
  --roles-claim roles --email-claim upn --username-claim name \
  --baseline-role signed-in
```

With AD group names as roles ([the variant](#adfs-ldap-only-rule-form)):

```sh
python3 -I scripts/openwebui/adfs_claims_check.py --paste \
  --redirect-uri https://<openwebui-host>/oauth/oidc/callback \
  --issuer https://<adfs-host>/adfs --client-id <client-id> \
  --client-secret-file <file> --ca-bundle <ca.pem> \
  --email-claim upn --username-claim name --group-claim groups --roles-claim groups \
  --allowed-roles 'DOMAIN\docs-users' --admin-roles 'DOMAIN\docs-admins'
```

The script prints an address. Open it in a browser and sign in. AD FS then sends you to a page that does not
exist yet, so an error page is expected: copy its whole address (with `?code=...&state=...`) and paste it at the
hidden prompt at once, because the code expires within minutes and the run ends after 300 s (`--total-timeout`).
Run it twice; exit 0 is a pass:

| Test account | Add | What a pass shows |
|---|---|---|
| in an allowed or admin role | nothing | Every claim arrives. With group names it also says `admin` or `user` |
| in no role group | `--expect-baseline-only`; with group names `--expect-refused` | The claim arrives and the sign-in would be refused |

For a missing claim or role it names the nearest one: another claim name, other letter case, a domain prefix, a
lost backslash. It warns about bare group names and about a token above 8000 bytes ([token
size](#docs-front-end)). Without `--client-secret-file` it asks for the secret. `--decode-only <file>` reads a
saved token instead. `--help` lists the flags with their `ADFS_*` variables, except `ADFS_SCOPES`
(`openid profile email allatclaims`), `ADFS_CALLBACK_PORT` (8400) and `ADFS_TOTAL_TIMEOUT` (300).

**Listener mode.** Without `--paste` it waits 180 s for the browser on `http://localhost:8400/callback`, which
the browser must reach, for example through an SSH port forward. Register that address on the **test** client
only and remove it afterwards.

**Exit codes:** 2 usage, 3 TLS, 4 network, 5 callback, 6 token, 7 ID token, 8 claims, 9 internal error.

<a id="workspace-isolation-proof"></a>
## Workspace isolation proof (bastion, ADR-0009 §2)

This check shows that the production and CI namespaces of the [downstream fork](adr/0009-gap-fork.md) are kept apart: which rights each workspace account has in both, and what the pods of each role can reach. Run it before the workspaces are used, and after a change of the workspace templates, the runner configuration or
the network.

```sh
python3 -I scripts/devkit/isolation_proof.py \
  --contract deploy/workspace/contract.json --param-file <workspace.params> \
  --runner-config <gate config.toml> --runner-config <wip config.toml> \
  --probe --output <record.json>
```

- *You need* the rights of a namespace administrator in both namespaces, NetworkPolicies and ConfigMaps included, and room for three small pods in the quota of each.
- *The parameter file* has lines `KEY=VALUE`: the parameters of the two templates, `PULL_SECRET` and `REGISTRY_PATH` of the runner configuration, and `RUNNER_TOKEN_SECRET`. `--param KEY=VALUE` replaces one.
- *Run one at a time.* It starts small pods with the dev kit image and removes them. After a kill the next run removes what was left.
- *Keep the record* in `gap/records/`, beside the entry for the proof. It holds rights, names and results, never a Secret's value.

**Result.** Exit code 0: proven. 1: a violation. 2: a wrong call, a cluster that did not answer, something inconclusive, or a run without `--probe`, whose `static-only` is never the full proof. What the record may name:
- *A right outside the baseline.* The account has more than the cluster gives every account: take the right away. When the site gives it to everybody, the baseline in the script needs a reviewed change.
- *A key of the runner configuration.* Only listed keys and values may stand there, so that a job cannot change its pod.
- *An egress rule* that is empty, open to the world, or covers the cluster's own networks. `unchecked` means that these networks could not be read: name them with `--cluster-network CIDR`.
- *A target that a role reached.* `prod_listener` is a pod that the proof opens to everybody: when a role reaches it, the role's own egress rules are too wide. `prod_qdrant` and `prod_agent` are blocked also by their own ingress rules.
- *`policy-outside-contract`, `unclassified-pod`.* The CI namespace may hold only the network policies of the workspaces, and only their pods and the runner's. Take out anything else, also what the cluster adds to every new project.
- *`control-did-not-reach`.* The proof's own pod in the production namespace did not reach the target either, so the block proves nothing. The release must run, and the API server, the registry and LiteLLM must be open from that namespace.
- *A target that was not tried,* because its range is wider than one address: `--probe-host CLASS=HOST`.

**The Kind lane** `kind-workspace-isolation` runs the same proof against stand-ins for pull requests that change it, and nightly. It cannot show how the site's network treats translated addresses, paths between nodes, or one address for GitLab and the registry, nor OpenShift's DNS and pod admission, nor the real GitLab Runner and TLS. Only a
recorded run at the site shows those.
