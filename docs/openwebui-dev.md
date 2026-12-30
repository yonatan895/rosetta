# Open WebUI dev environment and acceptance lane

How to run the docs front end (Open WebUI over the agent, [ADR-0007](adr/0007-open-webui-docs-front-end.md)) on a local Kind cluster,
and what the Kind lanes prove about it. The chart owns what is deployed, the [docs Pipe](../charts/rosetta/files/openwebui/docs_pipe.py)
the way to an answer, [deploy.md](deploy.md#docs-front-end) the steps at a site. Scripts: `scripts/openwebui/`.

Both entry points render the chart and the Pipe from the **working tree**. `values.yaml` there fills every input that a site must
give. The test identity provider (Dex), the router and the assigned user id are stand-ins; no product manifest has a path for Kind.

<a id="dev-environment"></a>
## Dev environment

A long-lived cluster with Open WebUI, three test users and the local agent lane behind it, at `https://owui.localhost/`.

```sh
sh scripts/openwebui/dev.sh [--dry-run] up|ready|status|urls|down|agent-down
sh scripts/openwebui/dev.sh images|agent-up|cluster|deploy|relay|provision|smoke   # single steps
sh scripts/tools/run-task.sh local:openwebui:dev-up    # also dev-dry-run, dev-down, acceptance
```

- `--dry-run` checks tools, pins, the render, ports, memory and the lock without Docker or a cluster. Give it an `OWUI_STATE` of its own.
- `up` adds up the memory of both models, the stack and the node first and exits 75 when it is short, or when the heavy lock is held.
- `down` deletes only a cluster that this script created. `agent-down` stops the models and the agent and keeps the index.
- State, passwords and keys are private files in `$OWUI_STATE` (`~/.local/share/mainframe-rag/openwebui-dev`). Secrets travel in files and
  on stdin, never on a command line.
- The agent runs from `AGENT_SRC`, by default this tree. After a change of a rule module start it with `INGEST=always`: the index must be
  embedded again.
- The local certificate authority is limited to `localhost` names, so importing it into a browser vouches for nothing else.
- `pins.txt` holds the images that only this environment uses; all others come from `images.txt`.

<a id="acceptance-lane"></a>
## Acceptance lane

Lane `openwebui` of the job `kind-live-rehearsal` in `e2e.yml`, nightly on main and by dispatch, never on a pull request. It deploys the
bundle with mock models and drawn documents, closes the network, and uses Open WebUI as two signed-in users.

```sh
sh scripts/openwebui/acceptance.sh images   # before the network closes: the pinned images; OWUI_BUILD=1 builds instead (dev only)
sh scripts/openwebui/acceptance.sh deploy
sh scripts/openwebui/acceptance.sh run
```

`KIND_NAME`, `APP_NS` and `OWUI_STATE` must be set. `acceptance.py` collects, `checks.py` judges; every rule there has a counterexample in
its tests. The results (ids and states only) are in `diagnostics/openwebui/` of the run; when the test IdP or the router was not
ready, `apply-support.log` there holds their pods, events and logs. A failed lane is a fault of the product or of
the lane: never weaken a rule to make it pass.

| Subject | What must hold |
|---|---|
| container | the assigned user id, no root, the restricted shape |
| network | the pod reaches the agent and the identity provider and nothing else: no public address, Qdrant, gateway or API server |
| data | no vector store, uploads or retrieval rows after use |
| models | users see exactly the three answer levels of the Pipe, in order; no sign-up, no password login; an old chat goes on with the default level |
| answers | a saved turn has text, an end and sources with documents |
| administration | an edit in the admin page works until the next restart and is never stored |
| restart | chats, the Pipe and the grant survive; the next chat answers |
| clean-up | an old chat and an orphaned upload are gone from every file, a new chat stays, the next one answers |
| logs | no question, password or key in any log |
| blocked paths | the proxy answers 403; allowed paths work |
| the agent beside it | its own API answers before and after a restart of Open WebUI |

<a id="team-tools-lane"></a>
### Team tools

The same lane goes on with Splunk ([ADR-0010](adr/0010-team-tools-on-open-webui.md)): `acceptance.sh team-tools`. The real gateway talks to a
fake Splunk server with invented data. It proves:

- the agent's client gets rows from the gateway, marked as untrusted and redacted; another secret is refused;
- nobody sees a model beside the Rosetta entries, or a tool server, and the row of a Team model that an earlier release left in the
  database answers nothing;
- only the agent reaches the gateway, and the gateway reaches Splunk but not the model gateway, the agent or the API server;
- no key or token in any log.

By hand at a site stays a question whose answer the model takes from Splunk itself ([the tool](deploy.md#owui-splunk-search)).

<a id="zos-read-lane"></a>
### z/OS dataset reads

`acceptance.sh zos-read` ([ADR-0012](adr/0012-zos-dataset-read-pilot.md)) puts the chart's bridge into mock mode with invented members and asks
the agent as the Pipe would. It proves: an allowed read is complete; one outside the list is denied without text; the next ordinary
question is answered as usual; without the Pipe's secret, or for a user outside `ZOS_TOOL_GROUPS`, there is no read; the bridge refuses a
missing or wrong bearer; both directions of the network policy.

Limit: the probes of what the bridge must not reach use names, so a failing name lookup would look like a block.

`acceptance.sh zos-c` goes on from there with the [decompiler](deploy.md#decompiler) from the bundle. It proves: the bridge gives the C of an
invented program, checked against its machine code; only the bridge reaches the pod, which does not reach the agent; its log names no program.

<a id="operator-lane"></a>
### Operator-deploy lane

Lane `openwebui-operator` of the same job runs the site's own commands on the bootstrapped bundle, with the `OPENWEBUI_*` keys in
`airgap.env`, in the order of the [site procedure](deploy.md#docs-front-end):

1. `acceptance.sh operator prepare` adds the stand-ins for Route, service certificates, assigned user id and identity provider.
2. `airgap:pipeline` must verify the Route and report `docs Pipe NOT installed`.
3. `operator admin` signs in, stores the API key and deploys again, which installs the Pipe. `operator run` then makes the checks of the
   lane above.
4. Switched off (`OPENWEBUI_ENABLED=false`) and on again: no object is left in between, and the storage, the chats, the grant and the
   next answer are all there afterwards.
5. The [copy-out and restore](deploy.md#owui-copy-restore) blocks of `deploy.md` run as written. The restored database is the copy byte for byte,
   and a chat written after the copy is gone.

<a id="slow-model"></a>
### Slow model

`acceptance.sh operator paced` checks that nothing on the path cuts a silent model: the stand-in thinks for 150 s without a word, then
writes for 90 s. The same question goes through the browser's path, the API for a saved chat and the OpenAI-compatible stream; each must
end with its source. Real models are timed in the [release gate](release-verification.md#openwebui-pass).

| Part of the path | Its limit |
|---|---|
| Route | 300 s without data (`ROUTE_TIMEOUT_S`) |
| allow-list proxy | 600 s without data, or the Route's limit when that is longer |
| Open WebUI | none for the Pipe's stream |
| Pipe to agent | 300 s for one read, 10 s to connect |
| agent, whole request | 270 s (`REQUEST_DEADLINE_S`): the limit that decides |
| agent to model gateway | 300 s for one read |
| model gateway | 6000 s in our pinned one; a site's own is the platform's |

The agent writes a comment after every 15 s without data until the first word of the answer
([stream first](agent.md#3-streaming-sse)). The Pipe does not pass it on, so everything in front of the Pipe sees the whole silence.

With a Route limit and a deadline above 300 s, a model that falls silent for 300 s in mid-answer ends in one of two ways. Either the
text so far stays and "The reasoning model did not respond in time. Retry in a moment." follows, or the Pipe replaces it by "The
documentation service could not be reached. Retry; if it persists, contact the operators."

<a id="slow-model-tools"></a>
### Slow model with tool research

The last step but two of the operator lane: `acceptance.sh operator tools-prepare`, `tools-env` (prints the lines for `airgap.env`), the operator's
own `airgap:validate` and `airgap:deploy`, then `paced-tools`. Four slow turns run at once: a tool-research question through Open WebUI, and a
tool-research, an ordinary and a research-mode turn straight at the agent. It proves:

- the response starts within 2 s, and no gap before the first word is longer than 20 s;
- each search, read and planning step is shown when it starts and when it ends, in order, before the answer begins;
- the answer arrives whole and cited, and no turn is sent twice;
- when the first search fails, the user reads the fixed error text and `Request failed`, and the stream still ends properly.

### A menu of models

The last step but one of the operator lane: `acceptance.sh operator menu-file` prints a `models.yaml` with a [menu](deploy.md#model-menu) of two
entries over the one stand-in model; after the operator's own `airgap:deploy`, `menu` proves that an ordinary user sees these two and no
answer level, that `/effort` and `/context` stand in the `/` menu, and that each model, a level set with `/effort` and a chat from
before the menu are answered.

### A goal

The last step of the operator lane, and the only one of any lane with the worker of [goals](deploy.md#goals). `acceptance.sh operator
goals-prepare` makes its Secrets, `goals-file` prints the `systems.yaml` that takes the place of the keys for one z/OS system. After the
operator's own `airgap:deploy`, `goals` gives one goal with `/goal` in Open WebUI and proves that:

- the worker takes it and searches the manuals, one step after another, as `/progress` shows;
- the task goes on by itself after its worker's pod was killed at work, with the steps that it had;
- `/stop` stops it, `/resume` lets it go on, and after `/steer` it ends in a report that names a passage.

The stand-in model asks for a search each time until its user writes that the report is due. No z/OS answers: the connector runs as it is
deployed, but at an address that nobody has. So no program of a goal and none of its reads of z/OS are proven on a cluster.

### Not proven here

The real identity provider, router, certificate service and security constraints; the quality and speed of real models; the browser's
own socket; the site's network plug-in. No other lane deploys Open WebUI: they set `OPENWEBUI_ENABLED=false`.

The job `image-openwebui` (nightly and by dispatch) builds `images/openwebui/Containerfile` and pushes it under the commit's SHA. The
version tag is set once and never moved. Its digest goes into `images.txt` in a pull request of its own.

<a id="gate-map"></a>
### ADR-0007 gate to evidence map

Which check covers which condition of the ADR. A green lane does not cover the parts marked "site".

| Gate | Covered by |
|---|---|
| C1 admin edits end with a restart | lane |
| V1 no second vector store | lane, chart tests; site: memory and notes refused |
| V2 answers only through the agent | Pipe tests, lane, the installer's refusal of other Functions; site: as many agent requests as user turns |
| V3 contract with the agent | Pipe tests, lane |
| R1 no root, restricted | lane, chart tests, `images.txt` |
| R2 offline, no egress | lane, chart tests; site: nothing fetched by the browser from outside |
| R3 identity | lane (groups, role withdrawn, no password login, private certificate authority), chart tests; site: session end, no way in but the Route |
| E1 allow-list proxy | lane, `tests/test_openwebui_proxy_nginx.py` with the real image |
| S1 one replica on RWO block storage | lane, chart tests, validate refuses NFS; site: that it is block storage |
| S2 clean-up after 30 days | lane, script tests |
| S3 backups and admin access | site only |
| S4 no content in logs | lane |
| L1 licence | licence tests, [licensing](licensing.md); the image layer changes ownership only |
| P1 patches | the pull request that changes a pin runs this lane on the new digest |
| K1 off by one switch | operator lane, chart tests |
