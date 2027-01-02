# Release notes

Owner: this file announces changes to the upstream/gap extension surface
([ADR-0009 §9](adr/0009-gap-fork.md#9-extension-surface-open-question-2-decided)).
A gap import diffs it between two releases. Append one section per change,
newest last; never rewrite a published entry.

```text
## YYYY-MM-DD GH#NNN <title>

<What changed and what the operator or gap maintainer does.>

- removed `<category>:<item>`; replaced by `<new>`; migration: <kind> in `<path>`
- removed `<category>:<item>`; retired by ADR-NNNN
```

- One `- removed` line for each item that leaves the surface, including a
  task or flag kept only as a refusing stub. Omit `; replaced by ...` only
  for a retired key that nothing replaces.
- `<category>` is a key of `tests/fixtures/extension-surface.json`, and
  `<item>` is exactly as it appears there.
- `<kind>` and `<path>` name the migration in the category's owner file:
  - `retired-key` in `scripts/airgap/model_config.py`: a `RETIRED_KEYS`
    entry whose message names the new key;
  - `refusal` in the taskfile or script: the stub that refuses the old task
    or flag with a fixed message naming the new one;
  - `refusal` in another owner: a fixed refusal line naming both names
    (see ADR-0009 §9).
- `retired by ADR-NNNN` removes an item with no successor; the ADR must be
  accepted and name the item (a dotted parent names a chart value). A retired task needs nothing else. Any other retired item is an
  input, so its owner keeps an executable fixed refusal naming it, and a test
  names it (ADR-0009 §9).
- `tests/test_extension_surface.py` checks every line against the code. An
  added item needs no entry.

## Entries

## 2026-10-30 GH#1118 Deploy refuses an unverified checkout

Outside dry-run, `airgap:load`, `airgap:deploy`, `airgap:ingest` and
`airgap:validate` (and so `airgap:pipeline`) now run only from a verified
signed release: the checkout `bootstrap.sh` made from the signed bundle, with
`SNEAKERNET_TRUSTED_PUB` set to the release signing public key obtained out of
band. A plain clone, a missing anchor, a signature the anchor does not verify,
HEAD other than the MANIFEST sha, or a tracked or hidden change is refused
with a fixed message. Dry-run is unchanged. Operators export
`SNEAKERNET_TRUSTED_PUB` for every stage, not only `bootstrap.sh`. Connected
developers and the connected CI and Kind lanes that run these stages from a
plain checkout set `AIRGAP_UNVERIFIED_CHECKOUT=1` together with
`CI_REHEARSAL=1` in the process environment (never in `airgap.env`, never in
the air gap). See [deploy §4](deploy.md#4-signing-and-provenance).

## 2026-10-31 GH#1118 Retire-legacy refuses an unverified checkout

Outside dry-run, `airgap:retire-legacy` (`scripts/airgap/retire_legacy.sh`,
which uses the Qdrant writer key) now runs the same verified-release guard as
load, deploy, ingest and validate, before any cluster or Qdrant contact. Run
it from the checkout `bootstrap.sh` made from the signed bundle, with
`SNEAKERNET_TRUSTED_PUB` exported. The connected opt-out is unchanged:
`AIRGAP_UNVERIFIED_CHECKOUT=1` only together with `CI_REHEARSAL=1` in the
process environment, never in the air gap.

## 2026-10-31 GH#1118 GitLab CI runs on the dev kit image

The default `CI_PYTHON_IMAGE` in `.gitlab-ci.yml` is now the dev workspace
image, `$CI_APPROVED_REGISTRY/qdrant-pdf-rag-devkit` by the digest in
`scripts/tools/devkit-pin.txt` (ADR-0009 §8). Install the kit image there
(`scripts/devkit/install.sh --registry <CI_APPROVED_REGISTRY>/qdrant-pdf-rag-devkit`)
and leave the project variable `CI_PYTHON_IMAGE` unset; a Python job (lint,
test, hazards, sim, gate-l1) on any other image fails with a fixed message. Jobs use the image's installed dev
environment and its Task and Helm, so these GitLab CI/CD variables are retired:

- `CI_HELM_ARCHIVE`: the `hygiene` job refuses it with a fixed message naming
  `scripts/devkit/link-tools.sh`. Delete the project variable. To rerun a
  pipeline for a ref older than this change, pass it as a variable of that run
  only.
- `PIP_FIND_LINKS` and `PIP_INDEX_URL`: no longer read, and not refused, since
  pip itself honours them and a platform may set them for other projects. No
  GitLab job installs a package any more.

`CI_TASK_ARCHIVE` is unchanged and still required for `test`, `sim` and
`hazards`: the image holds the Task binary only, and the artifact tests and the
doctor read the archive. These variables are not items of the derived
extension surface, so this entry has no `- removed` line.

## 2026-10-31 GH#1174 Offline reference docs in the release bundle

The bundle gains the required signed member `reference-docs.tar.gz` and three
MANIFEST fields (`reference_docs`, `reference_docs_sha256`,
`reference_docs_sets`). `bootstrap.sh` verifies it and unpacks it to
`dist/reference-docs/` (start at `INDEX.md`): this repository's docs at the
release commit and 38 version-matched upstream doc sets. Nothing to do for the
gap maintainer; `dist/reference-docs/` is untracked, like the other members.

## 2026-10-31 GH#1118 Release origin and the gap trust anchor

The signed bundle MANIFEST now declares its release origin, `origin: upstream`
(`pack.sh`; a gap release will declare `origin: gap`). Outside dry-run the
live stages accept a bundle only when its signature verifies with the anchor
for that origin: `SNEAKERNET_TRUSTED_PUB` for upstream, as before, and the new
operator key `SNEAKERNET_GAP_TRUSTED_PUB` for gap releases. A MANIFEST without
an `origin:` line is refused, so roll back to a release packed before this
change with that release's own bootstrap and scripts in its own workspace.
Keep both anchors as plain files in `/work/anchors/` on the bastion, never
inside a workspace or bundle and never as links, and never point the two
variables at the same key: each is refused with a fixed message.
`bootstrap.sh` applies the same rule when an anchor is set, the release import
accepts only `origin: upstream` under the same anchor rules, and
`scripts/devkit/install.sh` refuses an upstream anchor that is the gap key
(compared as keys, so a PEM and a DER copy of one key are refused). Both anchors are listed, commented out, in
`airgap.env.example`. Nothing is removed.

## 2026-11-17 GH#1255 Open WebUI answer depth: grant each Rosetta entry

The docs Pipe is now a manifold. Open WebUI lists three models instead of one:
`mainframe_rag_docs.standard` "Rosetta" (the default and the old behaviour),
`mainframe_rag_docs.quick` "Rosetta – quick" (`low` effort) and
`mainframe_rag_docs.thorough` "Rosetta – thorough" (`xhigh` effort, which the
default `LLM_REASONING_EFFORTS` offers). The old model id `mainframe_rag_docs`
is gone, and its read grant does not carry over. The site admin does the
following ([deploy step 5](deploy.md#owui-answer-depth)):

1. Run `airgap:deploy` as usual. It installs the new Pipe; no new
   `airgap.env` key is needed.
2. Immediately after the deploy, in the Open WebUI admin UI, grant read
   access to all three entries, quick and thorough included, to the same
   users or groups that had the old Rosetta model (maintainer decision
   2026-11-16: no entry is held back until a later probe). Until then,
   ordinary users see no model.
3. As an ordinary user, open a chat started before the upgrade. It switches
   to "Rosetta"; send one question and check the citations.

API callers that used `mainframe_rag_docs` must switch to an entry id. Some
thorough answers may end at the 270 s request deadline; thorough is visible
from the upgrade on, and the site eval measures how often that happens
afterwards. Nothing is removed from the
extension surface.

## 2026-11-17 GH#1289 Answer depth follows the offered efforts: grant all three entries

The Rosetta entries no longer carry a fixed effort. The docs Pipe sends a
symbolic depth and the agent resolves it from its own `LLM_REASONING_EFFORTS`:
quick is the lowest offered effort, thorough the highest, and standard the
configured simple/complex default, as before. A site offering
`low,medium,high` answers thorough at `high`; once the platform offers `xhigh`,
thorough uses it with no repackage. The site admin does the following
([answer depth](deploy.md#owui-answer-depth)):

1. Run `airgap:deploy` as usual; the Pipe and the agent upgrade together (an
   agent older than this change refuses the depth). No new `airgap.env` key.
2. Grant read access to all three entries, thorough included, whatever
   `LLM_REASONING_EFFORTS` offers. The interim advice to hold back thorough
   on a site without `xhigh` no longer applies.

API callers of `/v1/chat` may send `reasoning_depth` (`quick`, `standard`,
`thorough`) or the unchanged `reasoning_effort`, not both. Nothing is removed
from the extension surface.

## 2026-11-17 GH#1287 Pasted images in temporary chats, off by default

Open WebUI users can paste screenshots into a temporary chat once the site
turns images on; the reasoning model reads each image to search the manuals
and sees it when answering. Nothing changes until a site opts in: off, Rosetta
is declared not image-capable and requests for messages without attachments
are byte-identical to before. The docs Pipe still drops Open WebUI's
`<attached_files>` text, which appears only when a file is attached, and
uploads are off.
Two new optional `airgap.env` keys ([pasted images](deploy.md#owui-chat-images)):

1. Run `probe_gateway.py --probe-image` in the agent pod. Turn images on only
   after it prints `PASS`.
2. If its `image_tokens` is above 6144, set `LLM_IMAGE_TOKEN_RESERVE` to that
   figure, rounded up (256..65536).
3. Set `CHAT_IMAGES_ENABLED=true` and run `airgap:deploy`. The transcription
   call uses the lowest effort `LLM_REASONING_EFFORTS` offers, so no effort
   setting changes.

Nothing is removed from the extension surface.

## 2026-11-24 GH#1368 Answer selection and neighbour expansion on by default; five new keys

Candidate selection (#1309) and neighbour expansion (#1314) are on by default
(maintainer decision 2026-11-22, confirmed 2026-11-24). Every answer, chat and
console turn whose question names no identifier and is not a trap makes one
extra lowest-effort reasoning call over a 40-hit retrieval (none when there
are no more candidates than packed hits), and the packed hits' neighbours
within two pages join the prompt. Five new optional `airgap.env` keys
([default changes](deploy.md#default-changes-1368)):

1. `ANSWER_SELECT_ENABLED` and `ANSWER_EXPAND_ENABLED` (unset: on). Set one
   `false` and run `airgap:deploy` to switch that feature off (one site
   ablation arm each).
2. `CHAT_IMAGE_MAX_BYTES` (5242880), `CHAT_IMAGE_MAX_COUNT` (3) and
   `CHAT_IMAGE_MAX_PIXELS` (4194304): the agent's pasted-image limits, values
   unchanged. The browser and Pipe caps stay, so in Open WebUI only a lower
   value takes effect.

Confirm the reasoning key's rate limit and quota before the upgrade.
`CHAT_IMAGES_ENABLED`, `FEEDBACK_ENABLED` and rerank stay off. Nothing is
removed from the extension surface.

## 2026-11-25 GH#1077 Splunk team-tool gateway in the chart, off by default

The chart can deploy the Splunk gateway (ADR-0015) and register it in Open
WebUI as a tool server for a Team model. Nothing changes until a site opts in:
off, the render is unchanged. Enabling it adds one small pod
(`rag-splunk-gateway`) and gives Open WebUI one LiteLLM connection, limited to
the reasoning model, and the gateway as a tool server. New optional
`airgap.env` keys: `SPLUNK_GATEWAY_ENABLED`, `SPLUNK_GATEWAY_AUTH_MODE`,
`SPLUNK_GATEWAY_SECRET`, `SPLUNK_GATEWAY_CONFIG_FILE`, `SPLUNK_GATEWAY_CA_FILE`,
`SPLUNK_EGRESS_CIDRS`, `SPLUNK_EGRESS_PORT`, `SPLUNK_GATEWAY_IDP_EGRESS_CIDRS`,
`SPLUNK_GATEWAY_IDP_EGRESS_PORT`, the four `SPLUNK_GATEWAY_*` sizing keys,
`TEAM_TOOLS_GROUP_ID`, `TEAM_MODEL_EGRESS_CIDRS` and `TEAM_MODEL_EGRESS_PORT`.
To turn it on, follow the [site procedure](deploy.md#splunk-gateway-deploy):

1. The Splunk owner creates the token user, its role (the team's indexes,
   search only, `mcp_tool_execute`) and an encrypted MCP token.
2. Create the gateway Secret, add Open WebUI's LiteLLM key
   `openwebui-llm-api-key` to the `GATEWAY_API_KEY_SECRET` Secret (always, also with a
   shared `GATEWAY_API_KEY_SECRET_KEY`: validate and deploy refuse without it), and write
   the gateway configuration and the Splunk CA file at the site. Set the
   Splunk and LiteLLM egress CIDRs (and the IdP's in oidc mode).
3. Create the team group in Open WebUI and set `TEAM_TOOLS_GROUP_ID` to its id.
4. Set `SPLUNK_GATEWAY_ENABLED=true` (and `SPLUNK_GATEWAY_AUTH_MODE=bearer` for the
   pilot; the default stays `oidc`), run `airgap:deploy` and the site probe.
5. An admin turns the connection model into the Team model in the admin UI.

Nothing is removed from the extension surface.

## 2026-11-28 GH#1294 Read-only z/OS dataset reads: the FTP bridge in the chart, off by default

The chart can deploy the read-only z/OS FTP bridge (`rag-mcp-ftp`, ADR-0012) on
the agent image and point the agent's Docs-path reads at it. Until a site opts
in, nothing changes and the render stays as it was. New optional
`airgap.env` keys: `ZOS_READ_ENABLED`, `ZOS_READ_DRY_RUN`, `ZOS_READ_SECRET`,
`ZOS_BRIDGE_TOKEN_SECRET`, `ZOS_READ_AUDIT_SECRET`, `ZOS_READ_AUDIT_SECRET_KEY`,
`ZOS_READ_APPROVED_ROLES`, `ZOS_READ_DATASET_ALLOWLIST`, `ZOS_READ_ENABLED_TOOLS`,
`ZOS_READ_JES_JOBNAME_PREFIXES`, `ZOS_READ_JES_OWNER_PREFIXES`, `ZOS_FTP_HOST`,
`ZOS_FTP_HOST_IP`, `ZOS_FTP_PORT`, `ZOS_FTP_PASSIVE_PORTS`,
`ZOS_FTP_TRANSPORT_MODE`, `ZOS_FTP_PLAIN_ACCEPTED`, `ZOS_FTP_CA_FILE`,
`ZOS_FTP_ENCODING` and the four `ZOS_BRIDGE_*` sizing keys. The new chart
values are under `zosRead`. Turning it on needs the site prerequisites and
probes in the [site procedure](deploy.md#zos-read-deploy). Validate and deploy
refuse unless every Open WebUI sign-in and admin role is approved, and, with Open
WebUI on, unless the docs Pipe's audit-tag key Secret is set. They also
refuse with the console Route on, the agent NetworkPolicy off, or extra agent
namespaces, with Open WebUI off unless it is a dry run, with a `ZOS_*` name
that is not a key, and, with Open WebUI on, until the shipped docs Pipe carries
the audit tag (a release that contains #1397). With reads on and
`METRICS_ENABLED=true`, the agent admits no monitoring namespace and no agent
ServiceMonitor renders (ADR-0012 D3(c) amendment); in-namespace metrics stay.

Nothing is removed from the extension surface.

## 2026-12-02 GH#1400 z/OS dataset reads only for requests carrying the docs Pipe's secret

With z/OS reads on, the agent now plans a read only for a request that
carries a secret the docs Pipe holds (and its audit tag); any other caller
gets the ordinary manuals answer (ADR-0012 D3(e)). New `airgap.env` key
`ZOS_READ_PIPE_SECRET` (chart value `zosRead.pipeSecret.secretName`): an
operator-created Secret with data key `pipe-secret` (at least 32 characters
of A-Z a-z 0-9 _ -, no newline), referenced by the agent and Open WebUI. A
site with `ZOS_READ_ENABLED=true` must create it and set the key before the
next deploy: validate and deploy refuse reads on without it, with the key
missing or misshapen, or when it names another z/OS Secret. Rotation and the
recipe are in the [site procedure](deploy.md#zos-read-deploy). Nothing
changes with reads off.

## 2026-12-03 ADR-0019 The four local:colab tasks are retired

The Colab G4 lane is retired ([ADR-0019](adr/0019-retire-colab-pipeline.md)),
and its four development tasks leave with no successor. They never ran in the
gap or at the site; nothing there changes.

- removed `task_names:local:colab:initialize-fresh`; retired by ADR-0019
- removed `task_names:local:colab:prepare`; retired by ADR-0019
- removed `task_names:local:colab:run`; retired by ADR-0019
- removed `task_names:local:colab:stop`; retired by ADR-0019

## 2026-12-08 ADR-0017 A streaming chat turn that fails after its headers is HTTP 200

A streaming `/v1/chat*` turn now starts its response before its first
retrieval, so a retrieval failure, the deadline, a failed image read or an
unhandled fault before the answer is an error frame in a 200 stream, no
longer a 502, 504 or 500 ([metric contract](metric-contract.md#error-attribution-split-verified)).

- Operators: an alert or dashboard keyed on the HTTP status of `/v1/chat*` (a router or ingress 5xx rate, an access-log 5xx count, uvicorn's "Exception in ASGI application" line) no longer sees these failures; key it on `rag_requests_total{outcome!="ok"}` or on the agent's own log lines, which are unchanged.

## 2026-12-08 Site tunables: seventeen application Settings get operator keys

Seventeen bounded application Settings are now operator keys, the
[site tunables](deploy.md#site-tunables). Each key is the Setting's
environment name, is set in `airgap.env` or the environment, and is rendered
into the pods that read it only when it is set: `CHAT_STREAM_PROGRESS_ENABLED`,
`HTTP_CONNECT_RETRIES`, `RESEARCH_MAX_PACKED_EXCERPTS`, `RESEARCH_MAX_ROUNDS`,
`RESEARCH_MAX_SEARCHES`, `RESEARCH_PLAN_EXCERPT_CHARS`,
`RESEARCH_PLAN_MAX_EXCERPTS`, `RESEARCH_PLAN_MAX_TOKENS`,
`RESEARCH_STAGE_BUDGET_S`, `TOOL_RESEARCH_ANSWER_RESERVE_S`,
`TOOL_RESEARCH_DEADLINE_S`, `TOOL_RESEARCH_MAX_SEARCHES`,
`TOOL_RESEARCH_MAX_STEPS`, `TOOL_RESEARCH_MAX_ZOS_CALLS`,
`TOOL_RESEARCH_PLAN_MAX_TOKENS`, `TOOL_RESEARCH_STAGE_BUDGET_S`,
`ZOWE_MCP_TIMEOUT_S`. With none of them set, no values file, manifest or
output of validate, deploy, ingest or the dry run differs, apart from the
research-mode refusal in the last point below.

What an operator may notice:

- A value already present for one of these names in `airgap.env` or the
  environment was inert in earlier releases: nothing read it. It now applies.
  Validate and deploy refuse it with a fixed message when it is outside the
  key's range, and otherwise render it into the pod and list it under
  `Site tunables set:`. Before the first deploy of this release, look for
  these names in `airgap.env` and in the deploy shell's environment, and remove
  any that is not meant.
- `airgap:config -- show` gains one section,
  `[Site tunables (bounded; unset keeps the application default)]`, with one
  row per key: 19 lines with nothing set (a blank line, the heading and 17
  default rows). Nothing is removed from its output.
- A tunable given as `KEY=value` on an `airgap:*` task command line is refused
  with a fixed message that names the key; the command line never carried these
  names.
- With `RESEARCH_MODE_ENABLED=true`, validate and deploy now refuse, before
  any change, a request deadline the agent would refuse to start with:
  `REQUEST_DEADLINE_S` must be above the research stage budget plus the timeouts
  of one search (above 120 at the defaults, 125 with rerank on). Earlier
  releases accepted such a selection and the agent pods then exited at start-up.
  The chart's 270 s (the key unset) passes with every stage budget
  ([research mode](deploy.md#owui-research-mode)).

Nothing is removed from the extension surface.

## 2026-12-08 ADR-0011 Both team gateways on: one Team model per tool set

With `SPLUNK_GATEWAY_ENABLED=true` and `GITLAB_GATEWAY_ENABLED=true` together,
the site procedure used to put both tool servers on the one Team model
`team.<LLM_MODEL_REASONING>`. ADR-0010 TD1 and ADR-0011 D4 require one Team
model per tool set, so that a new chat with one Team model starts with that
model's tools only. With both gateways on, the chart now renders one
LiteLLM connection entry per gateway (the same endpoint and the same
`openwebui-llm-api-key`), and the model ids are
`team-splunk.<LLM_MODEL_REASONING>` and `team-gitlab.<LLM_MODEL_REASONING>`.
A site that runs the Splunk gateway in bearer mode: its next validate or deploy also
needs the new key of the Splunk section below (`SPLUNK_GATEWAY_APPROVED_ROLES`).
No `airgap.env` key or chart value is added by this change. With one gateway or none, every
render and script output is unchanged and `team.<LLM_MODEL_REASONING>` stays.

A site that runs both gateways, at its next `airgap:deploy`:

1. *What disappears.* The model id `team.<LLM_MODEL_REASONING>` leaves the
   model menu for everyone: its row stays in the database, not listed and
   applied to nothing. Until step 2 only admins see the two new connection
   models, so team members have no Team model. The deploy points at the admin
   step in one fixed line. It prints at every deploy with both gateways on,
   whether or not the step is done, because deploy does not see Open WebUI's
   model rows:

   ```text
   ==> Notice: both team gateways are on, so each tool set has its own Team model: team-splunk.<LLM_MODEL_REASONING> and team-gitlab.<LLM_MODEL_REASONING>. An admin edits each once, with its one tool server and Builtin Tools off (docs/deploy.md#team-models-both-gateways); deploy does not see model rows, so this line prints every time
   ```
2. *What to create.* In Admin > Settings > Models, edit
   `team-splunk.<LLM_MODEL_REASONING>` into "Team – Splunk" with the tool Splunk
   only, and `team-gitlab.<LLM_MODEL_REASONING>` into "Team – GitLab" with the
   tool GitLab only; each with native function calling, Builtin Tools off
   (under Features) and access for the team group only
   ([step 9](deploy.md#gitlab-gateway-deploy)).
3. *What to check.* Signed in as an admin, whose `/api/models` lists every
   model, check that no model lists both `server:mcp:splunk` and
   `server:mcp:gitlab`, and that each Team model's
   `info.meta.capabilities.builtin_tools` is `false`. No script checks this at a
   site: the acceptance checks run in the Kind lane only.
4. *Old chats.* A chat on `team.<LLM_MODEL_REASONING>` stays stored and opens
   on the user's default model. It continues to hold both tools' output, which
   is replayed to whichever model the user picks next. Tell team members to
   start new chats with the new models.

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
Details: [both gateways on](deploy.md#team-models-both-gateways).

Builtin Tools off is new in step 9 for a site with one gateway too: edit
`team.<LLM_MODEL_REASONING>` once and turn it off. No deploy line says so with
one gateway. With the switch on, Open WebUI's default, a Team model's browser
turn also carries Open WebUI's own tools, among them readers of the user's
other chats and tools that write the user's Open WebUI calendar and task
list; off, the model also loses Open WebUI's clock tools, its ask-the-user
prompt and its task list, and a file an admin attaches (checked for files that
are not images) no longer reaches the model ([why](deploy.md#team-model-builtin-tools)).

A site that runs one gateway and turns on the second later gets the same change
of model ids at that deploy, and does steps 2 to 4 then. A row stored under
`team.<LLM_MODEL_REASONING>` is applied again, tools and grant as stored, if
the site returns to one gateway: check that it then names one tool server.

Nothing is removed from the extension surface.

## 2026-12-08 ADR-0015 Splunk gateway in bearer mode refuses a deployment people outside the team could reach

With `SPLUNK_GATEWAY_ENABLED=true` and `SPLUNK_GATEWAY_AUTH_MODE=bearer`,
validate, deploy and a direct chart render now refuse, before any cluster
change, a configuration that does not meet the bearer-mode guard (ADR-0015 D7,
ADR-0014 D4 guard (b)), as they already do for the GitLab gateway. New optional
`airgap.env` key `SPLUNK_GATEWAY_APPROVED_ROLES` (chart value
`teamTools.splunk.approvedRoles`): the Open WebUI roles approved as team roles
for this gateway, comma-separated, exact names.

A site that already runs the Splunk gateway in bearer mode must set the key
before its next `airgap:validate` or `airgap:deploy`:

1. List every `OPENWEBUI_OIDC_ADMIN_ROLES` value in
   `SPLUNK_GATEWAY_APPROVED_ROLES`, after confirming at the site that every
   holder is a team member (the E1 premise).
2. If `TEAM_TOOLS_GROUP_ID` is empty, list every `OPENWEBUI_OIDC_ALLOWED_ROLES`
   value as well.
3. If an admin role is held outside the team, it cannot be approved: narrow
   `OPENWEBUI_OIDC_ADMIN_ROLES` to team roles, or run the gateway in oidc mode.

Until then validate and deploy stop with a fixed message that names the key and
no role; the running release is not touched. A role listed for the GitLab
gateway (`GITLAB_GATEWAY_APPROVED_ROLES`) or for z/OS reads
(`ZOS_READ_APPROVED_ROLES`) does not count for Splunk. Nothing changes with the
gateway off or in oidc mode. The [site procedure](deploy.md#splunk-gateway-deploy)
has the two accepted forms. Nothing is removed from the extension surface.

## 2026-12-08 ADR-0017 Tool research is admitted on a Pipe secret of its own

The agent now takes a tool-research request only with a secret of the mode's
own, not the z/OS read's (ADR-0017 D4). The docs Pipe sends it, with the
user's audit tag, in the header pair the z/OS read uses, on the tool-research
entry's calls only; the other entries send what they sent before. So the
manuals search can run with z/OS reads off. New `airgap.env` keys:

- `TOOL_RESEARCH_PIPE_SECRET` (chart value
  `toolResearch.pipeSecret.secretName`): an operator-created Secret with data
  key `pipe-secret` (at least 32 characters of A-Z a-z 0-9 _ -, no newline),
  referenced by the agent and Open WebUI. Required whenever
  `TOOL_RESEARCH_TOOLS` lists a tool. Its value must not be the z/OS read's
  Pipe secret: on live runs with the mode on (not in a dry run), validate and
  deploy compare the two whenever both keys are set, with z/OS reads on or
  off, and refuse one value in both (`E_TOOL_RESEARCH_PIPE_SECRET_REUSED`).
- `TOOL_RESEARCH_AUDIT_SECRET` and `TOOL_RESEARCH_AUDIT_SECRET_KEY` (chart
  values `toolResearch.auditKey.secretName` and `toolResearch.auditKey.key`,
  default data key `audit-key`): the audit-tag key for the mode while z/OS
  reads are off, required then with a tool listed. With z/OS reads on the tag
  key stays the read's (`ZOS_READ_AUDIT_SECRET`) and this key stays empty, so
  a user has one tag on every audit line.

**A site that already runs the mode** (`TOOL_RESEARCH_ENABLED=true` with a
tool listed) must create the Secret and set `TOOL_RESEARCH_PIPE_SECRET` before
its next deploy; the recipe is in the
[site procedure](deploy.md#owui-tool-research). Until then validate and deploy
stop before any change with:

```text
TOOL_RESEARCH_TOOLS lists a tool without TOOL_RESEARCH_PIPE_SECRET: the agent answers a tool-research request only with the entry's own Pipe-held secret (ADR-0017 D4). Create the Secret (key pipe-secret) and set it, or clear TOOL_RESEARCH_TOOLS
```

During that deploy, between the agent's rollout and the install of the new
docs Pipe, the tool-research entry answers its fixed text ("Tool research is
not available in this deployment. Choose another Rosetta model and retry.");
every other entry is unaffected.

**What changes for the z/OS read.** A z/OS read made inside a tool-research
turn no longer asks for the z/OS read's Pipe secret. Revoking the z/OS Pipe
secret no longer stops a tool-research read. Switching z/OS reads off, or
removing `dataset_read` from the tool list, does. The read's other guards are
unchanged and still refuse at validate, render and deploy: the approved roles,
no agent Route, the agent NetworkPolicy with no extra namespace, and the audit
key. The ordinary Docs read is unchanged and still needs
`ZOS_READ_PIPE_SECRET`. With `manuals_search` alone listed, a tool-research
turn reads no dataset, also with z/OS reads on. This rule is the build's, pending the maintainer's approval (ADR-0017 D4).

Nothing is removed from the extension surface.

## 2026-12-09 The docs Pipe and the rating Action have one copy, in the chart

`integrations/openwebui/docs_pipe.py` and `integrations/openwebui/rating_action.py`
are gone; `integrations/` no longer exists. Their byte-identical copies
`charts/mainframe-rag/files/openwebui/docs_pipe.py` and `rating_action.py` are
now the only ones, and every reader uses them: the chart, the Open WebUI dev and
acceptance lanes, the two-turn evaluator (it refuses with
`FAIL: Open WebUI Pipe not loadable (charts/mainframe-rag/files/openwebui/docs_pipe.py in the evaluator checkout)`
when the file is missing) and the tests. No byte of either file and no rendered
object changes; the deployed Function and its sha256 are the same.

**Gap maintainer.** A gap patch or merge request that edits
`integrations/openwebui/` must move its edit to the chart path. The release
allow-list now refuses the two chart files by name, with the reason the
`integrations/` directory had, so a gap release still cannot change the Pipe
or the Action ([gap release runbook](runbooks/gap-release.md)).

Nothing is removed from the extension surface.

## 2026-12-09 ADR-0018 Agent Route and OAuth sidecar retired

No Route reaches the agent any more (ADR-0018).
The chart no longer renders the `rag-agent` Route, its ServiceAccount, the
oauth-proxy sidecar, Service port 8443 or the router's NetworkPolicy rule, and
the bundle no longer carries the sidecar image. Open WebUI and `/ui` inside
the cluster are unchanged. Before upgrading:

1. Check for an agent Route: `oc -n <namespace> get route rag-agent`. If it
   exists, deploy deletes the chart-owned Route before the release; a Route of
   that name the release does not own is refused.
2. Remove `AGENT_ROUTE` from `airgap.env`. Any value, `false` included,
   now stops validate and deploy before any cluster call.
3. Run `airgap:deploy`. After the rollout it deletes the service-CA Secret
   `rag-agent-tls`. If the old release mounted `rag-agent-oauth-cookie`,
   deploy keeps it, because a rollback to the previous bundle needs it, and
   prints its delete command.
4. Once this release is accepted, delete the cookie Secret
   (`oc -n <namespace> delete secret rag-agent-oauth-cookie`). The next
   validate or deploy refuses while it exists and no release mounts it. The
   registry copy of `openshift4/ose-oauth-proxy` is yours to prune.

- removed `airgap_env_keys:AGENT_ROUTE`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `chart_values:mainframe-rag:route.enabled`; retired by ADR-0018
- removed `chart_values:mainframe-rag:images.oauthProxy.digest`; retired by ADR-0018
- removed `chart_values:mainframe-rag:images.oauthProxy.pullPolicy`; retired by ADR-0018
- removed `chart_values:mainframe-rag:images.oauthProxy.repository`; retired by ADR-0018
- removed `chart_values:mainframe-rag:images.oauthProxy.tag`; retired by ADR-0018
- removed `bundle_layout:member oauth-proxy-image.tar`; retired by ADR-0018
- removed `bundle_layout:manifest oauth_proxy`; retired by ADR-0018
- removed `bundle_layout:manifest oauth_proxy_digest`; retired by ADR-0018
- removed `bundle_layout:manifest oauth_proxy_config_digest`; retired by ADR-0018

## 2026-12-09 ADR-0018 The operator console is removed

The agent no longer serves the operator console: `/ui` and every path under
it answer the standard 404 envelope, and the chart value `ui.enabled` and the
agent's `UI_ENABLED` setting are gone. Open WebUI is the only front end;
`/v1/answer`, `/v1/chat`, `/v1/chat/completions`, `/v1/search` and
`/v1/feedback` are unchanged. Feedback records the console wrote stay
readable, reportable and exportable until retention drops them. The RED
metrics no longer carry `endpoint="console"`; a dashboard that filters on it
shows an empty series.

The operator's one edit: remove `UI_ENABLED` from `airgap.env`. Any
non-empty value, `false` included, now stops validate, deploy and prove
before any cluster call with the retired-key message:

```text
retired airgap.env keys are set and no longer read; apply the migration or empty/remove each key before any cluster change:
  UI_ENABLED (retired in 8a5e606): remove it; the operator console was removed and Open WebUI is the only front end
```

Release values that still set `ui.enabled` are refused by the values mapper
and by the chart schema.

- removed `airgap_env_keys:UI_ENABLED`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `chart_values:mainframe-rag:ui.enabled`; retired by ADR-0018
## 2026-12-08 Ingest takes text documents beside PDFs; every corpus is re-embedded once

Ingest now walks UTF-8 Markdown (`.md`) files beside PDFs and stores their
text as written, in any script
([adding documents](install_and_ops.md#adding-documents),
[ingest §2](ingest.md#2-parsing-and-metadata-ibm_pdfpy)). Four site tunables
are added, read by the ingest Job only: `INGEST_TEXT_MD_ENABLED` (default
true), `INGEST_TEXT_TXT_ENABLED` (default false), `INGEST_MAX_TEXT_BYTES` and
`INGEST_MAX_TEXT_LINE_CHARS`.

What an operator does:

- **Re-embed, before the deploy.** The extraction rules version changes, so a
  corpus written by an earlier release refuses an ordinary ingest, and this
  release's agent refuses that corpus. Build the new generation first:
  set `INGEST_REINGEST=true`, `CORPUS_PVC` and `INGEST_TIMEOUT=86400` and run
  `airgap:pipeline`, which ingests while the earlier release answers, then
  deploys ([upgrade across a rules change](install_and_ops.md#upgrade-across-a-rules-change)).
  For a long re-embed add the new key `INGEST_HOLD_BEFORE_SWITCH=true` (ingest
  Job, default false, a fifth new row under the site tunables heading): the run builds, seals and verifies the new generation
  and stops before the switch with nothing deployed, the earlier release still
  answering; later, at the console, the same pipeline without the key embeds
  nothing, verifies the build again, switches and deploys. Change nothing
  under the corpus between the two runs: a changed corpus is refused. A rerun
  after the switch (a run killed before the deploy) deploys and embeds
  nothing; going back refuses a generation that never served. An ordinary
  ingest of this release while the earlier generation serves is refused before
  any write (no publish-state file, no copy), so the earlier release's own
  ingest keeps working.
  `airgap:deploy` alone refuses (`E_RULES_CHANGED`) before any change; after going
  back, with this release's generation kept, it and `airgap:pipeline` name the forward
  re-point instead and build nothing.
  Answers stop from the alias switch until this release's agent is Ready
  (minutes). Remove `INGEST_REINGEST` afterwards. Both generations stay in
  Qdrant; going back is `retire_legacy.sh --rollback --to <earlier generation>`,
  then the earlier release's deploy. No PDF's chunks or chunk ids change,
  and no stored field of a PDF other than `rules_v`.
- **Look for `.md` files under the corpus root before that run.** Each one is
  now a document. A note whose name can be a doc id (two or more parts, such
  as `meeting-notes.md`) is ingested and citable; only a name that cannot be
  a doc id (one part such as `README.md`, a blank or a Hebrew letter in the
  name) is refused and fails the run. Move out every `.md` that is not a
  document, or set `INGEST_TEXT_MD_ENABLED=false` to keep ingesting PDFs
  only.
- **A Markdown source beside the PDF converted from it** (same stem) stops the
  run before anything is written (`text_pdf_same_stem`, naming both files).
  For the upgrade run, move the `.md` out of the corpus: the PDF stays as it
  is. To store the text instead, after the upgrade, remove the `.pdf` and
  retire its doc id in an ordinary run with the `.md` still out of the
  corpus, then place the `.md` again in the next run
  ([adding documents](install_and_ops.md#adding-documents)).
- **Header-block fields.** A Markdown document that opens with the Word
  migration tool's header block stores its Kind, Area, Audience, Owner,
  Status, Reviewed, Review by and Source values, and its English title and
  summary lines when present, as fields on every chunk (`header_kind` ...
  `header_english_summary`) as well as text, with Source also split into
  its file name, digest and migration date when that date is as the tool
  writes it (`YYYY-MM-DD` or `not stated`). Every chunk of a text document
  records how it was read (`text_kind`). `text_check plan` reports per file
  whether the block was recognised (or is one stray blank from it,
  `near_form`), whether Source splits, and how many fields it gives. Nothing
  filters, ranks, answers or cites with them yet. They ride this re-embed, so
  a later index or filter on the keys as stored needs none; a change to their
  names, form, values or recognition would need another. A document without
  the block in exactly that form stores no field and is ingested as before
  ([ingest §2](ingest.md#2-parsing-and-metadata-ibm_pdfpy), "Header block
  fields").
- `airgap:config -- show` gains four rows under the site tunables heading.

Nothing is removed from the extension surface. The text-to-PDF converter is
unchanged.

## 2026-12-09 Identifiers from a chunk's heading and beside Hebrew letters; embed recipe under the rules version

What an operator does:

- **Re-embed.** The extraction rules version changes. This rides the one
  re-embed the text-document change already needs: run the first ingest of
  this release with `INGEST_REINGEST=true`. No chunk text, chunk id, ordinal or
  `chunk_type` changes.
- **What changes.** A chunk's `message_ids` and `members` also hold the
  identifier its own outline leaf (a bookmark or a Markdown heading) names,
  when the leaf names exactly one; a chunk of a text document with no outline
  leaf of its own takes the document's file name instead, under the same
  rule. A converted member library's chunks carry the member's name, a member
  stored as its own text file (`SITE-PARMLIB-IEASYS03.txt`) carries its
  name, and a message entry's later chunks the entry's id. A range heading
  (`ID - ID`), a PDF's title, a cut title and the lead lines of a PDF without
  an outline add nothing. A question naming a member
  now finds the member through the identifier filter also when a manual chunk
  names it; before, the member's own chunks were filtered out. On the local
  manuals 172 of 235,086 chunks gain an identifier
  ([ingest §4](ingest.md#4-chunking-chunkpy)).
- **Identifiers beside Hebrew.** A message id, member or completion code
  written straight after a Hebrew letter (`בIEASYS00`, `הIEA500I`) is now
  read, in stored chunks and in questions alike. Only a Hebrew letter does
  this: beside any other letter or digit (accented Latin, other scripts) an
  identifier is not read, as before, and Hebrew points are not letters. Every identifier read before
  is still read; on the local manuals no chunk changes
  ([retrieval Appendix A](retrieval.md#appendix-a--identifier-patterns)).
- **The embedded string's recipe is now under the rules version.** No
  embedded string changes; a later edit to the recipe changes the extraction
  rules version, so it can no longer be resumed into a collection built with
  the old one ([ingest §9](ingest.md#9-orchestration-run_ingestpy-inventorypy)).

Nothing is removed from the extension surface.

## 2026-12-09 Site tunable DENSE_QUANTIZATION: the dense quantization of a new generation

One new [site tunable](deploy.md#site-tunables) of the ingest Job,
`DENSE_QUANTIZATION` (`scalar_int8`, the default, or `turboquant_bits4`),
selects the dense quantization a new data generation is created with. Unset, the
collections an ingest run creates are the same INT8 ones as before. See
[dense quantization](deploy.md#dense-quantization).

What an operator may notice:

- Every publish run logs one more line, `action: dense_quantization`, with the live
  generation's form and the selected one, and a second after a cutover with the
  published generation's form. A held build, and a recorded build switching in a form
  the key no longer asks for, log a third before the hold or the switch, naming the
  `candidate` and its form. Existing lines are unchanged.
- The key's decisions come after the existing ones
  ([what a publish run builds](ingest.md#what-a-publish-run-builds)): across an
  extraction-rules change the re-embed creates the new generation in the key's form,
  one build, and nothing is carried from the other rules' generation; with
  `INGEST_REINGEST` still set after its re-embed published, a key change builds by
  clone and carry and embeds nothing (the run logs `reingest_spent` with the `build`
  it starts). After a hand re-point to a generation of the other form, set
  the key to that form before the next ingest run, or the run builds the key's form
  again.
- `generations.sh list` prints a `DENSE_QUANTIZATION <form>` line under each
  generation and a `dense_quantization` field in its JSON form.
- With the key set to a form the live generation does not have, an ingest run over an
  unchanged corpus builds and publishes a new generation instead of re-verifying the
  live one. Every change of the key builds one more full-size generation (a copy of
  live), two if changed while a candidate is held; each stays until disposed of.
- With the key unset, a publish run reads the collection configuration up to three
  more times than before (once on a recheck, twice on a fresh publish, three times on
  a publish that clones): reads only.

## 2026-12-09 ADR-0021 The flat-collection migration stages are retired

`airgap:retire-legacy` (`scripts/airgap/retire_legacy.sh`) keeps only going
back across an extraction-rules change: `--rollback --confirm mainframe_manuals
--to <generation>`, unchanged. The stages that migrated release d53595e's plain
collection, and `--rollback` without `--to`, refuse before any cluster call
with `E_LEGACY_RETIRED`. The preflight's `E_LEGACY_COLLECTION` and
`E_ROLLED_BACK` keep their codes and opening sentences; their remedy now names
5bdf0ece as the last release with the migration. A direct upgrade is supported
from release 2cd8f67d or later. Nothing to do on an install that serves a
generation.

- removed `script_flags:retire_legacy.sh --stage`; retired by ADR-0021
- removed `script_flags:retire_legacy.sh --space-verified`; retired by ADR-0021
- removed `script_flags:retire_legacy.sh --no-keep-ok`; retired by ADR-0021

## 2026-12-09 Identifier lookups of a long pasted message, off by default

Five new [site tunables](deploy.md#site-tunables) of the agent,
`IDENTIFIER_LOOKUPS_ENABLED`, `IDENTIFIER_LOOKUPS_MAX`, `IDENTIFIER_LOOKUPS_CONCURRENCY`,
`IDENTIFIER_LOOKUPS_BUDGET_S` and `IDENTIFIER_LOOKUPS_PACKED_EXCERPTS`, switch on and bound
one exact lookup per identifier of a long pasted message and the line that opens such an
answer: `No supplied excerpt has an entry for: <identifiers>.` and
`Not checked (too many identifiers or out of time): <count>.`, each only when it applies
([identifier lookups](deploy.md#identifier-lookups)). Unset, no
values file, manifest, answer or output of validate and deploy differs.

What an operator may notice:

- A value already present for one of these names in `airgap.env` or the environment now
  applies; remove any that is not meant before the first deploy of this release.
- `airgap:config -- show` lists five more rows under the site tunables section.

Nothing is removed from the extension surface.

## 2026-12-09 ADR-0012 A library on the z/OS read allowlist admits each of its members by exact name

ADR-0012 is accepted, and its D2 is amended: beside the exact list, a new
optional `airgap.env` key `ZOS_READ_LIBRARY_ALLOWLIST` (chart value
`zosRead.libraryAllowlist`, bridge variable `MCP_LIBRARY_ALLOWLIST`) names
whole libraries, such as a PROCLIB or a PARMLIB, by exact partitioned dataset
name. A request for one named member of a listed library, `LIB(MEMBER)`, is
read; the bare library, a listing, a wildcard, a prefix match and any other
name are still refused, and each read is still one `RETR`. An entry that names
a member, a wildcard, a quote or a relative generation is refused at validate
and render. With z/OS reads on, at least one of the two lists is required; with both
empty the refusal message is unchanged. Unset, nothing changes: the key is
empty by default, the bridge Deployment renders as before, and the existing
exact list works as it did. Every member of a listed library, including one
added later, is readable by every sign-in holder: list a library only after
the premise review ([what the bridge may read](deploy.md#zos-read-deploy)).

Validate and deploy now refuse an `airgap.env` whose
`ZOS_READ_DATASET_ALLOWLIST`, `ZOS_READ_LIBRARY_ALLOWLIST`,
`ZOS_READ_JES_JOBNAME_PREFIXES` or `ZOS_READ_JES_OWNER_PREFIXES` value,
after sourcing, differs from the one literal written on its one assignment
line, with reads on or off: `sh` changed such a value while sourcing the file
(`TEAM.A$#B.LIB` became `TEAM.A0B.LIB`), so the bridge got a name the
operator never wrote. Before the next run, write each of these values once,
on one line, single-quoted when it holds `$`; forms that worked before are now
refused: a list spread over several lines (even single-quoted), a
`readonly` assignment, a trailing `;`, two assignments on one line, a
self-default such as `KEY="${KEY:-...}"`, and a `#` glued to the closing
quote (which `sh` folded into the name). Values from the process
environment alone are not checked.

Nothing is removed from the extension surface.

## 2026-12-10 The site book: Word properties into the header, a Version field, the book check and the currency line

The Word tool (`docx_unify`) fills Owner and the new Version line from the
Word document's properties: the settings key `header_properties` lists, per
field, the property names to try in order (custom properties by name; `core:`
for the core creator, lastModifiedBy, revision and version). The defaults are
`Owner`, `Document owner` and two Hebrew names for Owner, and `Version`,
`Document version`, two Hebrew spellings and `core:version` for Version. A
render option still wins; a property wins over `header_defaults`. The report's
`header_from` says where each value came from. The lines file keeps only the
core properties the mapping names (by default the version, never who made or
last saved the file unless mapped). Extract each document again, with the
settings file the render uses: a lines file from an earlier release carries
no core property values.

The unified form gains a `Version:` line after the three field lines, and
ingest stores it as `header_version` on every chunk. The extraction rules
version changes: the next release re-embeds every corpus, as the upgrade
across a rules change describes ([install and ops](install_and_ops.md#upgrade-across-a-rules-change)).
A block without the Version line keeps its other fields. Render with this
release's tool only for this release's ingest: an earlier ingest reads a block
holding the Version line as out of form and stores none of its fields.

`python -m mainframe_rag.tools.book_check FOLDER --listing FILE` reads a
folder of unified documents before ingest and prints counts of owned,
versioned and stated-status documents, of procedures present twice (equal
titles; the highest version current, the others superseded) and of documents
that only share a Source file name (possibly one procedure, never ordered).
The listing names what links each pair. Read-only and never an ingest gate.

Site tunable `ANSWER_CURRENCY_LINE_ENABLED` (off by default): a chat answer
citing a document with a stored header ends with one code-written line per
such document, its version, owner and status, each shown as stored in an
inline code span, before the citations ([deploy](deploy.md#currency-line)).
Unset, nothing changes.

Nothing is removed from the extension surface.

## 2026-12-10 Tables stored as tables; the Job watcher ends when stopped; the status names live sources

Ingest types a run of table rows as `table` and splits it between rows. Each
further chunk of a table opens with the table's first row; a table written one
row per paragraph carries none. A blank line ends a table. A row of at most
3,500 characters is never split, and a longer row is cut by size
([ingest](ingest.md)). A document without table rows is stored as before.
The extraction rules version changes. This rides the one re-embed the
text-document change already needs
([install and ops](install_and_ops.md#upgrade-across-a-rules-change)).
Known limit: bar-delimited text that is not a table (long ASCII boxes,
in-stream records delimited by bars, shell pipelines with a bar at both line
ends) is typed `table` too; no text is lost.

The watcher of a one-shot Job (`airgap:ingest`, a generation build) no longer
hangs when a stop, or the Job's end, arrives while one of its helper processes
is starting. Exit codes and operator messages are unchanged. At a stop the
launcher writes a small record, `dist/<job>-stopping.<launcher pid>`, and
removes it when it ends; a launcher killed outright can leave one behind, and
a record whose launcher is no longer running can be deleted.

The Docs chat's final status states every live source whose text reached the
prompt, per source, with a count from two: "Includes a Splunk observation —
live text, not a manual citation", "Includes 2 z/OS observations — live text,
not manual citations". A single z/OS read reads as before; two z/OS reads
showed "a z/OS observation" and now show the count. A turn whose calls brought
no text adds nothing ([agent](agent.md#openwebui-docs-pipe)).

Nothing is removed from the extension surface.

## 2026-12-10 Several dense embed requests in flight per ingest worker, off by default

A new site tunable of the ingest Job, `EMBED_REQUEST_STREAMS` (1..16,
default 1), sets how many dense embed requests each ingest worker keeps in
flight; the embedding endpoint then sees up to `INGEST_WORKERS` times that
many ([ingest](ingest.md), [deploy](deploy.md#site-tunables)). Unset or 1
sends one request at a time, as before. Vectors, their order, chunk identity
and the rules version are unchanged, so it needs no re-embed. A failed request
still fails the document, with no retry.

Nothing is removed from the extension surface.

## 2026-12-10 Every stored point records the digest of what it embedded

Each chunk point stores one new payload field, `dense_input_sha256`: the
SHA-256 of the exact string the dense embedder was sent for it, contextual
prefix included when one was used
([ingest](ingest.md#dense-input-digest)). It is a record only: nothing
filters, ranks or decides on it, it is never logged, and no vector, point id,
chunk key, `chunk_type` or default changes. The rule saying which leg takes the
contextual prefix moves into the rules module that builds the embedded string.
The extraction rules version changes, because the stored payload and that
module change. This rides the one re-embed the text-document change already
needs ([install and ops](install_and_ops.md#upgrade-across-a-rules-change)); a
generation built before it is refused by an ordinary ingest and rebuilt by
`--reingest`, as for any rules change. Stored vectors are not reused across
rules versions: every rules change still re-embeds every chunk.

Nothing is removed from the extension surface.

## 2026-12-11 A stored reading position, and a reading window around each hit (off)

Every chunk point stores one more payload field, `reading_position`: the chunk's place in
its document's reading order, 0 to n-1, across sections and pages
([ingest](ingest.md#reading-position)). It is integer-indexed and changes no point id,
vector, `chunk_type`, chunk key or default. It shares one rules-version change with the
dense-input digest above, approved by the maintainer as one change: an ordinary ingest of a
generation built before it is refused until `--reingest` rebuilds it, and the site
re-embeds once for both.

Four site tunables, off by default: `ANSWER_WINDOW_ENABLED`, `ANSWER_WINDOW_PER_SIDE` (1 to
32, default 8), `ANSWER_WINDOW_BUDGET` (0 to 1024, default 256) and `ANSWER_WINDOW_HITS` (1 to
100, default 8). On, one of the first `ANSWER_WINDOW_HITS` retrieved hits, in packing order,
whose document stores the position on every point gets the chunks within N positions either
side, read by one filtered query, instead of the two-page walk; the hit's product and version
scope still holds, and a document without the position keeps the walk. The prompt budget
never gives a window chunk a retrieved hit's room, and drops the farthest first
([agent](agent.md#reading-window), [deploy](deploy.md#reading-window)). Off, every answer is
unchanged.

Nothing is removed from the extension surface.

## 2026-12-11 Tag characters are not stored

Ingest no longer stores the Unicode tag block (U+E0000-E007F), invisible
characters that can spell text no reader sees
([ingest](ingest.md#text-documents-text_docpy)). The page-text sanitizer drops
them from every PDF page, title, bookmark, page label and text document; Hebrew
text, the direction marks, variation selectors and the soft hyphen are stored as
before. A text document's headings, fences, escapes and header block are read
as before, with the tags in place, so a line that starts with a mark only once
its tags are gone stays text. Markdown comments are stored as text, as before.
Ingest logs one `hidden_text_dropped` line with the count for a document that
had tags, and `text_check plan` reports it; the dropped text is never logged.
The rule is fixed, not a site key. A document without tag characters stores the
same chunk ids, chunk types, payload and vectors as before. The extraction
rules version changes; this rides the same re-embed as the stored dense-input
digest ([install and ops](install_and_ops.md#upgrade-across-a-rules-change)).

Nothing is removed from the extension surface.

## 2026-12-11 Research turns may keep candidate selection, off by default

A new measured site tunable of the agent, `RESEARCH_SELECT_ENABLED` (default
false), lets a research-mode turn keep candidate selection while
`ANSWER_SELECT_ENABLED` is on. The turn's first search is then the selected
list, the planning call reads it in that order and follow-up hits append after
it. Selection still bypasses for its other reasons (an identifier or abend
code, a trap, tool research, too few candidates). The selection call spends
the research stage budget (`RESEARCH_STAGE_BUDGET_S`), so the start-up bound
on `REQUEST_DEADLINE_S` is unchanged; a call the budget cuts packs the fused
order, with the new selection reason `stage_budget` on the root span
([agent](agent.md#research-mode), [deploy](deploy.md#research-select)).
Unset, research turns behave exactly as before. A nightly evaluation charges
the selection call to research turns when the key is on. The rule change is
proposed as an amendment of ADR-0013 D1.

Nothing is removed from the extension surface.

## 2026-12-08 GitLab team gateway, off by default

A read-only GitLab gateway with one team token (ADR-0014), offered through its
own Team model like the Splunk gateway. Fourteen `GITLAB_GATEWAY_*` keys;
`GITLAB_GATEWAY_ENABLED` is off by default. To switch it on, follow
[deploy](deploy.md#gitlab-gateway-deploy). With every key at its default nothing
renders and no behaviour changes.

Nothing is removed from the extension surface.

## 2026-12-09 One read-only command proves the serving release

`sh scripts/airgap/prove.sh` tells you whether the release you applied is the
one serving ([deploy](deploy.md#prove)). Run it after each deploy as the
namespace login that deployed. That login needs `pods/exec` and `list`/`get` on
Secrets. Nothing else changes.

Nothing is removed from the extension surface.

## 2026-12-09 Scheduled site evaluation, off by default

With `SITE_EVAL_ENABLED=true` the chart adds a nightly CronJob that measures
answer quality at the site and never applies anything (ADR-0020). It has eight
more `SITE_EVAL_*` keys for its window, load limits and arms
([deploy](deploy.md#scheduled-site-evaluation),
[eval](eval.md#scheduled-evaluation-at-a-site)). Unset renders nothing, and no
behaviour changes.

Nothing is removed from the extension surface.

## 2026-12-10 Wider ceilings for existing tunables; the trim loop stops sooner

The ranges of answer-path Settings are raised, among them the model window
(up to 1,048,576), output reserves, excerpts, prior-turn characters, research
and tool-research rounds, 900 s stage budgets and six z/OS reads
([ceilings](agent.md#answer-path-ceilings)). `ANSWER_SELECT_CANDIDATES`,
`ANSWER_EXPAND_BUDGET` and `ANSWER_EXPAND_PER_HIT` become site tunables. No
default changes, and no action is needed. One change applies at the defaults: a
prompt whose count does not fall over three trim rounds gets the same
`prompt_budget_exceeded` refusal sooner.

Nothing is removed from the extension surface.

## 2026-12-10 Whole-document reading, off by default

With `READ_WHOLE_ENABLED=true`, an answer packs the whole text document a hit
comes from. A converted library's members are read whole only when the library
is listed in `READ_WHOLE_LIBRARIES` (unset: none); an unlisted manual is not, and
a manual listed there is read by section ([libraries](deploy.md#read-whole)). Seven more `READ_WHOLE_*` keys bound it
([deploy](deploy.md#read-whole), [agent](agent.md#read-whole)). It needs no
re-embed. Unset renders nothing, and every answer is unchanged.

Nothing is removed from the extension surface.

## 2026-12-10 State of play, off by default

`STATE_OF_PLAY_ENABLED=true` adds the docs Pipe entry "State of play", which
writes an unverified draft of a chat. An admin grants the entry after the
deploy. `STATE_OF_PLAY_MAX_TOKENS` and `STATE_OF_PLAY_ZOS_STRIP_ENABLED` tune
it ([deploy](deploy.md#state-of-play), [agent](agent.md#state-of-play)). Unset
renders nothing and the docs Pipe is unchanged; an API request that carries the
field gets the fixed refusal `state_of_play_disabled`.

Nothing is removed from the extension surface.

## 2026-12-10 Name phrase index and the name sweep, off by default

`INGEST_TEXT_PHRASE_INDEX_ENABLED=true` makes the next ingest run build a
generation with a full-text index on the stored text. It needs no re-embed
([ingest](ingest.md#dotted-name-phrase-index)). After that run publishes,
`RETRIEVE_NAME_PHRASE_ENABLED` matches data set names as a phrase
([retrieval](retrieval.md#dotted-name-phrase)), and `NAME_SWEEP_ENABLED`
serves `POST /v1/where-used` ([rollout](deploy.md#name-sweep-rollout)). Unset,
nothing is built or served and no behaviour changes.

Nothing is removed from the extension surface.

## 2026-12-10 ROUTE_TIMEOUT_S: the Open WebUI Route timeout is a site key

`ROUTE_TIMEOUT_S` (1..3600, unset 300) sets the Route timeout. Validate keeps
every deadline below it ([deploy](deploy.md#route-timeout)). Raise it first
whenever you set a request deadline of 300 s or more. Unset, every render is
unchanged.

Nothing is removed from the extension surface.

## 2026-12-11 Hebrew question keys, off by default

Five agent keys change how Hebrew questions are read.
`QUERY_HEBREW_PREFIX_VARIANTS_ENABLED`, `QUERY_HEBREW_PREFIXES` and
`QUERY_HEBREW_VARIANT_MAX_TERMS` add attached-prefix forms to the sparse query
([retrieval](retrieval.md#hebrew-prefix-variants)).
`QUERY_HEBREW_MARKERS_ENABLED` reads Hebrew comparison and complexity words
([agent](agent.md#query-complexity)), and `QUERY_HEBREW_TRAP_SCREEN_ENABLED`
Hebrew trap wordings ([retrieval](retrieval.md#5-injection-screen)).
Unset, every question is read as before.

Nothing is removed from the extension surface.

## 2026-12-11 The candidate-selection prompt's text changed

Candidate selection is on by default, so this applies with no key set. The
selection prompt now frames the candidates as untrusted data, not instructions,
and neutralises frame delimiters in them and in the searched question
([selection](agent.md#candidate-selection)). No key changes the text and no
action is needed.

Nothing is removed from the extension surface.

## 2026-12-12 Site search templates may be offered to tool research, off by default

A Splunk gateway template may now carry `"offer_to_agent": true`: the gateway
then also serves it to the agent's caller, and tool research's `splunk_search`
offers it beside the four SMF templates, under a heading that says the site's
operators wrote it. The model names the template, its typed parameters and a
window (`earliest`, `latest`); the gateway composes the search, as for the
Team model. A marked template must stay inside fixed bounds (identifier, enum
and integer parameters only, at most 6, bounded descriptions, an `example`
argument set, no macro call while `allow_unverified_macros` is true, at most 12
marked), checked when the configuration loads: one
outside them stops the gateway (exit 2, `config_error`). `lag_s` (optional)
lets the agent say that the end of a window may be incomplete. Ledger and audit
lines name the template and window only, never a parameter value. The site
probe gains `splunk.agent_templates` while a template is marked, and the
agent logs `tool_research_splunk_site_templates` once at start-up while one is
listed ([team tools](team-tools.md#splunk-agent-templates),
[deploy](deploy.md#splunk-agent-site-template)). Without a mark, every listing,
prompt, response and log line is unchanged. The rule is proposed as an
amendment of ADR-0017 (S13) and ADR-0015.

Nothing is removed from the extension surface.

## 2026-12-12 Candidate selection's call may be bounded, off by default

The operational site tunable `ANSWER_SELECT_TIMEOUT_S` (whole seconds, 1 to 299)
bounds an ordinary turn's candidate-selection call: a call still running then is
cancelled and the turn packs the retrieval order, as a failed selection does.
While it is set, a turn whose selection fell back adds `select_fallback` (its
fixed reason label) to the terminal response, and the trace's
`rag.select_reason` is `timeout` for a cut call. A research turn keeping
selection takes the smaller of the key and `RESEARCH_STAGE_BUDGET_S`. A
scheduled-evaluation arm may set it. Unset, every request and response is
unchanged ([deploy](deploy.md#select-timeout),
[selection](agent.md#candidate-selection)).

Nothing is removed from the extension surface.

## 2026-12-12 The answer evaluation may keep rejected citation lines privately, off by default

`python -m mainframe_rag.eval.answers --stream --citation-capture PATH` (single-turn
rows) writes a new private file (mode 0600, outside any git work tree) holding each
answer's raw model text, its supplied excerpts' citation strings and the three
rejection counters, and adds counts of rejected citation lines per class to the
report, summary, `--export` and trend manifest. `python -m
mainframe_rag.eval.citation_classes PATH` prints those counts from the file. Keep the
file with the private report; it never leaves the site. Without the flag every output
is unchanged ([eval](eval.md#citation-capture)).

Nothing is removed from the extension surface.

## 2026-12-12 Answer text: nothing is removed for looking like a citation

The JSON answer (`/v1/answer`, its `answer` field, also in the stream's final
event) and buffered chat now show every line of the model's text outside its own
citation section. A body line that looks like a citation but is not a supplied
one is no longer removed: it is shown and still counted
(`cites_rejected_unmapped` or `cites_rejected_fragment`). Citations,
verification states, abstention and the three counters keep their values; no
field, message, prompt or default changes. The validated `citations` field and
the closing `**Citations:**` list are the only checked part
([citation validation](agent.md#5-citation-validation)). Readers and scripts that
relied on the body holding only supplied citation lines read the closing list
instead.

Nothing is removed from the extension surface.

## 2026-12-12 ZOS_BRIDGE_NODES pins the z/OS bridge to named nodes; the bridge rolls once

A new z/OS read key, `ZOS_BRIDGE_NODES` (`zosRead.nodeNames`, a comma list
of node names, empty by default), gives the bridge pod a required node affinity
on `kubernetes.io/hostname` for exactly those names. It serves topology B of
the [source address](deploy.md#zos-source-address), a proposed amendment of
ADR-0012 that is not in effect until the maintainer accepts it. A name that is
not a `kubernetes.io/hostname` label value is refused with reads on or off.
With every named node drained, tainted or removed, the pod stays Pending and
reads are unavailable until a named node returns or the key changes. Empty, no
affinity renders and the pod is scheduled as before.

With reads on, the bridge pod rolls once on this upgrade, whether the key is set
or not: it gains the `MCP_NODE_IP` variable (the node's address, from
`status.hostIP`), which the bridge's probes print. With reads off nothing about
the bridge renders.

Nothing is removed from the extension surface.

## 2026-12-12 The agent's connection counts now bound the model client and the shared pools

`HTTP_MAX_CONNECTIONS` and `HTTP_MAX_KEEPALIVE_CONNECTIONS` (200 and 100, the
defaults unchanged) now bound the reasoning-model client's pools and the
agent's two shared HTTP pools (the embedder, tokenizer and reranker use the
sync one). Before, those pools ran on the HTTP library's own limits, 100
connections and 20 kept alive, whatever the settings said, so with no key set
the effective caps rise to 200 and 100. The evaluation commands that build the
model client, the scheduled site evaluation among them, take the same counts.
A call past the cap waits for a free connection within its own timeout
([agent](agent.md#6-lifespan-pools-timeouts)). Neither setting is an operator
key; no action is needed. The Qdrant pools are unchanged.

Nothing is removed from the extension surface.

## 2026-12-12 INGEST_DENSE_REUSE=report measures dense reuse, default fresh

A new operational site tunable of the ingest Job, `INGEST_DENSE_REUSE`:
`fresh` (the default, the behaviour before) or `report`. `report` embeds and
stores every chunk exactly as `fresh` does and, in a `--reingest` build
attempt only, also measures what taking the live generation's stored dense
vectors would save and logs it (`dense_reuse`, `dense_reuse_doc`,
`dense_reuse_done`). The key is not part of the manifest, the rules version or
the generation's name, so setting or unsetting it never starts a build.
`reuse` is not in this release: validate refuses it, and the ingest pod given
it directly refuses to start with
`INGEST_DENSE_REUSE=reuse is not available in this release: set fresh or report`
([deploy](deploy.md#dense-reuse), [ingest](ingest.md#dense-reuse)).

Nothing is removed from the extension surface.

## 2026-12-12 Stage counts in answer responses; select_offered with no key set

The terminal response of `/v1/answer` and the chat routes (the JSON body, the
stream's `final` event, the chat finish chunk) gains up to three integer
counts, each only on a turn where its stage ran: `select_offered` (candidates
offered to the selection call, pinned hits excluded), `window_added` (chunks
the reading window appended) and `read_whole_documents` (documents or members
read whole) ([agent](agent.md#1-endpoints)). Candidate selection is on by
default, so with no key set an answer whose selection call was made now
carries `select_offered`; a turn where selection makes no call does not
([selection](agent.md#candidate-selection)). The reading window and whole
reading stay off by default, so their counts appear only when switched on. A
client that rejects unknown response keys must accept these. No key changes.

Nothing is removed from the extension surface.

## 2026-12-12 member_list for tool research; TOOL_RESEARCH_LISTING_ROWS

`TOOL_RESEARCH_TOOLS` (chart `toolResearch.tools`) accepts `member_list`, the
bridge's member listing, beside the other tools; it needs `ZOS_READ_ENABLED=true` and, for
the docs Pipe to list the entry, `member_list` in `ZOS_READ_ENABLED_TOOLS` with a library
list. New optional measured key `TOOL_RESEARCH_LISTING_ROWS` (chart
`tunables.agent.TOOL_RESEARCH_LISTING_ROWS`, default 50, 1..100): the member rows one
listing shows the planning call. A bridge that registers `member_list` no longer makes the
agent log `zowe_mcp_unreachable` at start-up. The refusals of a z/OS tool listed with z/OS
reads off now name both z/OS tools. The qualification receipt continues a tool list longer
than one value in `tools_2` ([agent](agent.md#tool-directed-research)).

Nothing is removed from the extension surface.

## 2026-12-12 Tool research refuses a z/OS tool the bridge does not register

Validate, deploy and the chart render now refuse a `TOOL_RESEARCH_TOOLS` (chart
`toolResearch.tools`) that names `dataset_read` or `member_list` while the bridge's
`ZOS_READ_ENABLED_TOOLS` (chart `zosRead.enabledTools`; `dataset_read` when unset) does not
name it. Before, the pair was accepted, the docs Pipe's entry was silently not listed, and the
agent offered no tool and refused every tool-research turn. The fixed message names both keys;
add the tool to `ZOS_READ_ENABLED_TOOLS`, or remove it from `TOOL_RESEARCH_TOOLS`
([deploy](deploy.md#owui-tool-research)). A selection whose two lists agree renders and
validates as before. The agent's start-up line `tool_research_catalogue` adds `reason`, one
fixed word, while its catalogue is empty with a tool listed; an offered catalogue's line is
unchanged ([agent](agent.md#tool-directed-research)).

Nothing is removed from the extension surface.

## 2026-12-12 ZOS_READ_DATASET_ATTRIBUTES: the z/OS bridge confirms a data set on disk before a read, off by default

A new z/OS read key, `ZOS_READ_DATASET_ATTRIBUTES` (chart
`zosRead.datasetAttributes`, false by default), gives the bridge
`MCP_DATASET_ATTRIBUTES=true`, rendered only when true. The bridge then reads
the named data set's directory entry (`LIST '<DSN>'`) before each
`dataset_read` and returns its `recfm`, `lrecl`, `blksize`, `dsorg` and
`location` (closed values or `unknown`) with the read. Two new outcomes
refuse a read before any `RETR`: a data set of undefined record format (a
load library) is `not_text`, which the agent reports as `denied`, and one
whose entry does not confirm it on disk is `not_online`, which the agent
reports as `unavailable`; neither is read or recalled.

The check fails closed, so it depends on one site input, the shape of the z/OS
FTP server's reply to that `LIST`: a read is sent only when the whole reply,
blank lines aside, is exactly one known directory header and one full row for
the exact name with a volume serial. Any other shape makes every read
`not_online`. Confirm the shape before users rely on the key: with the key
true, `--site-probe --dataset <allowlisted member>` records
`zos.dataset_entry` (closed values and reply codes only), which passes only
when the entry confirms the data set on disk. When it does not, the probe
makes no read and `zos.dataset_read_ascii` is inconclusive with
`not_confirmed_on_disk`. The key is part of a proposed amendment of ADR-0012
and ADR-0003, pending the maintainer
([deploy](deploy.md#zos-read-deploy)). Unset or false, nothing new renders and
every read is unchanged.

Nothing is removed from the extension surface.

## 2026-12-12 The z/OS bridge's member listing; site probe --library and --prefix

`ZOS_READ_ENABLED_TOOLS` (chart `zosRead.enabledTools`) may now name
`member_list`, the bridge's listing of one library's members, registered only
when named; it needs `ZOS_READ_LIBRARY_ALLOWLIST`, and validate and the chart
render refuse it without one. Tool research's use of it is the `member_list`
entry above. The bridge's site probe gains two options:
`--site-probe --library <LIB> [--prefix <P>]`, with `<LIB>` an exact entry of
the library list and `<P>` 1 to 8 member-name characters, records the new
check `zos.member_list`: the library's entry (location and closed
attributes) and, only when the library is on disk, the listing's form and its
counts (`rows`, `rows_with_changed`, `rows_left_out`,
`rows_outside_prefix`), never a member name. It passes only when the server's
listing is in a form the bridge reads and keeps a row; an unrecognised form or
an empty listing is inconclusive (`unrecognized_listing`, `empty_listing`).
Run it before naming `member_list` in `ZOS_READ_ENABLED_TOOLS`. The
probe's other new check is `zos.dataset_entry` (the entry above).
`--prefix` without `--library` is refused, and `--library` or `--prefix`
without `--site-probe` exits 2. Without `--library`, and with the key off,
the receipt holds the checks it held before. The listing is part of the same proposed amendment of
ADR-0012, ADR-0003 and ADR-0017, pending the maintainer
([deploy](deploy.md#zos-read-deploy)).

Nothing is removed from the extension surface.

## 2026-12-12 Tool qualification receipt: what a Splunk check missed, cut planning calls, the model that answered

`sh scripts/airgap/qualify_tools.sh` (`python -m
mainframe_rag.eval.tool_qualification`) prints new receipt fields only; the
pass rule, thresholds, rows, exit codes, every earlier field and the receipt's
`schema` (1) are unchanged, and each new field follows every earlier field
of its record. Per row, when its `splunk` check failed: one
`splunk_miss_<part>` count per part that missed (`no_call`, `template`,
`target`, `outcome`, `rows`, `extra_call`), searches compared in order.
`tools.valid_actions` gains `budget_cut`, the planning calls cancelled
before any reply in a turn that stopped `stage_budget`, and `invalid`, the
other calls that were no valid action; the valid-action rate and its
threshold still count every planning call. `tools.run` gains
`served_model`, the digest of the model name the upstream reported in its
planning replies, made as `model` is from the configured name (so equal to
it when the upstream names the configured model; `unknown` when no reply
named one), and `served_names`, how many distinct names
([eval](eval.md#tool-research-qualification)).

Nothing is removed from the extension surface.

## 2026-12-12 One name: Rosetta (package, chart, images, operations CLI)

The project is renamed to Rosetta wherever a name is written and read inside one release
([ADR-0024](adr/0024-one-name-rosetta.md), which maps every former name to the new one and
lists the kept names with their reasons). The Python package is `rosetta`, the chart
`charts/rosetta`, the images `rosetta-agent`, `rosetta-ingest` and `rosetta-openwebui`
(formerly `qdrant-pdf-rag-agent`, `qdrant-pdf-rag-ingest` and `qdrant-pdf-rag-openwebui`; the
Open WebUI image keeps its digest), and the repository address
`github.com/yonatan895/rosetta`. Kept: the Helm release name and the `NAMESPACE` default, the
Open WebUI ids, the bundle file name, the `AIRGAP_WORKSPACE` default directory, the
gateway CA paths and every other name ADR-0024 lists. No operator key is renamed.

What the operator does:

- Before `airgap:load`, create the registry repositories `rosetta-agent`, `rosetta-ingest`
  and `rosetta-openwebui` under `INTERNAL_REGISTRY` and give the push account Write on them. Keep
  the former repositories: `helm rollback` pulls the previous images from them. A missing
  repository fails the push before anything is deployed.
- Leave `NAMESPACE` and the Helm release alone: the deploy upgrades the same release in the
  same namespace.
- The extraction-rules version moves once, because six rule modules import the package by
  name; chunk ids and payloads are otherwise unchanged. Ingest and publish a generation with
  this release before its agent serves; until then the agent reports `reembed_required`.
- The `OTEL_SERVICE_NAME` defaults are now `rosetta-agent` and `rosetta-ingest` (formerly
  `mainframe-rag-agent` and `mainframe-rag-ingest`), the tracer and meter scope (the metric
  label `otel_scope_name`) is `rosetta`, and logger names start with `rosetta.`. A saved
  search or dashboard that filters on a former name stops matching new data; change it. A site
  that sets `OTEL_SERVICE_NAME` itself keeps its value.
- The operations CLI is `rosetta-ops` with `ROSETTA_URL` and `ROSETTA_API_KEY` (formerly
  `mainframe-rag-ops`, `MAINFRAME_RAG_URL` and `MAINFRAME_RAG_API_KEY`). This release still
  accepts each former name and prints one fixed line to stderr; the next release refuses it
  with the same line ([agent](agent.md#operations-cli-rosetta-ops)).
- Open WebUI needs nothing beyond its new repository: its ids are unchanged and the installer updates the Function's
  content in place; the chat-images notice shows once more to people who had dismissed it.
- Fixed operator-facing refusal texts that name a moved path now name `charts/rosetta/...`
  or `src/rosetta/...`: among them the layout refusal of `scripts/airgap/common.sh`
  (`E_LAYOUT_UNVERIFIED`), the Splunk SMF-templates refusal of `scripts/airgap/model_config.py`
  and the `SITE_EVAL_ARMS` refusal of `scripts/airgap/site_eval_arms.py`.

For developers: reinstall each existing virtualenv once (`pip install -e .`; the installed
distribution was named `mainframe-rag`). The judge identity moves once: the two judge pins and the judge evidence rule digest
(`JUDGE_EVIDENCE_RULE`, sha256 `73249387…` to `71fed519…`, recorded in every L2 metrics block
and L4 reference) each hash renamed module bytes, so evaluation records graded before this
change do not compare with records graded after it, and `eval.quality` reports faithfulness
not compared against a reference recorded under the former digest (a baseline break). The release licence approval is recorded again, because the Open WebUI image name is
inside the licence inventory. An in-flight branch is carried over by running `scripts/rename_to_rosetta.py` on it
(ADR-0024).

Nothing is removed from the extension surface.

## 2026-12-13 Word tool documents readable by ingest; the book check skips roles files

`python -m rosetta.tools.docx_unify render` now creates `DOC-ID.md`
and `DOC-ID.report.json` as any new file is created, 0666 less the umask
(0644 under umask 022), as `text_to_pdf` creates its PDFs; they were
owner-only (0600), so the ingest Job, running as another user, reported the
document unreadable and published nothing. The lines and roles files stay
owner-only. Rendering again with the same content changes no byte, reads
`unchanged`, and gives a document and report an earlier version wrote
owner-only the new mode (a file already so is not written); or run
`chmod a+r` on them. Converted bytes are
unchanged. `python -m rosetta.tools.book_check` no longer counts the
Word tool's roles files (names ending `.roles.txt`) as documents, so it runs
on the tool's batch folder; its receipt for documents is unchanged. The
procedure's order: render and check in the batch folder, book check on it,
then copy each document and its report into the corpus
([install and ops](install_and_ops.md), "Word procedure documents").

## 2026-12-13 Ingest stops before staging when a corpus file is unreadable

A publish run whose corpus scan finds any file it cannot read now logs the
fixed `UnreadableFile` error line for each such file and exits 1, and writes
nothing: no inventory record, publish state, staging generation or embedding
request. Before, only a corpus with no readable file stopped there: otherwise the
run embedded and staged the readable files, did not publish, and after the file
was fixed the next run, `--reingest` too, was refused for different inputs until
the state file was removed by hand. Make the file readable, or remove it (with
`--retire-doc` when it was published), and run again: the ordinary run publishes.
The inventory no longer receives an `UnreadableFile` record from a publish run,
also when every file is unreadable: that record replaced a published file's
approved record, so the next run failed live verification, or refused
`--retire-doc`, although the file was back unchanged. A build left by an earlier release in that state still needs the
`publish-<alias>.json` removal ([ingest §9](ingest.md#9-orchestration-run_ingestpy-inventorypy)).
A dry run is unchanged. A corpus without unreadable files publishes exactly as
before.

## 2026-12-13 A distributed collection policy without QDRANT_PEER_URLS is refused before the ingest starts

With a collection distribution policy other than 1/1/1 (the 6/3/2 preset
included) and `QDRANT_PEER_URLS` empty or holding only blanks,
`airgap:validate` and `airgap:ingest` now refuse with one fixed message
naming the key, before any render or cluster change, and the ingest itself
refuses on the same condition before it walks the corpus, parses or embeds
anything (it used to embed the whole corpus and then refuse to publish). Set
`QDRANT_PEER_URLS` to every Qdrant peer's direct REST URL in `airgap.env`
on a first install, in the form `airgap.env.example` shows; a one-node
install selects 1/1/1. Configurations with the list set, 1/1/1, and dry runs
of the ingest are unchanged ([deploy](deploy.md#collection-policy)).

Nothing is removed from the extension surface.

## 2026-12-15 A z/OS member read names the member inside the quoted data set name

The z/OS bridge's `dataset_read` of a library member, and the site probe's
data set check (`--site-probe --dataset LIB(MEMBER)`), now send the whole
fully qualified name inside one pair of quotes, `RETR 'LIB(MEMBER)'`, the
form z/OS FTP reads. They used to send `RETR 'LIB'(MEMBER)`, with the member
after the closing quote, which z/OS FTP refuses, so member reads failed.
Sequential reads (`RETR 'DSN'`), member listings,
the allowlists, the names a request may give, tool texts and error messages
are unchanged; no setting changes. The test-only mock z/OS (`--mock`) now
refuses the old form as a malformed name, with a 501 reply.

Nothing is removed from the extension surface.

## 2026-12-16 Seal readers, copy streams and an index wait for publish runs

Three new operational site tunables of the ingest Job, each off at its default, so a
release that only adds them publishes exactly as before:

- `INGEST_SEAL_READERS` (1 to 16, default 1): worker processes that read the pages of each
  content seal pass of a publish run (the carry guard, the publication seal and its checks).
- `INGEST_COPY_STREAMS` (1 to 16, default 1): worker processes that copy the pages of the
  staging data copy. The control-collection copy stays in the ingest process.
- `INGEST_SWAP_INDEX_WAIT_S` (0 to 7200, default 0): seconds the run may wait, just before
  the alias switch, for the new data collection to report green; it switches either way and
  logs `action: swap_index_wait`. At 0 nothing is read or logged.

Seals, receipts, the copy's exact id-set check and every existing message are unchanged; a
fanned-out pass logs one `seal_read` or `copy` line. Try a value in a test namespace and
size the ingest pod for the extra processes first
([deploy](deploy.md#page-workers), [ingest](ingest.md#page-workers)).

Nothing is removed from the extension surface.

## 2026-12-16 The z/OS bridge's name forms on the FTP wire are site keys

`ZOS_FTP_DATASET_FORM` and `ZOS_FTP_MEMBER_FORM` (chart
`zosRead.ftp.datasetForm` and `zosRead.ftp.memberForm`, bridge
`MCP_FTP_DATASET_FORM` and `MCP_FTP_MEMBER_FORM`) set how the bridge writes
a data set and a member name in every `RETR` and `LIST`. Unset, nothing
renders and every command is unchanged: `'{dsn}'` and `'{dsn}({member})'`.
A form may only quote the one validated name, optionally after `//`, with the
member in parentheses inside or right after the quotes; anything else is
refused at validate, render and bridge start-up. When the site probe's data
set check is refused in the configured form, the probe tries the other known
forms once each and prints the `airgap.env` line of the one that read. Set a
key only from that line ([deploy](deploy.md#zos-name-forms)).

Nothing is removed from the extension surface.

## 2026-12-16 The z/OS bridge can find its FTP name form at run time

`ZOS_FTP_DATASET_FORM` and `ZOS_FTP_MEMBER_FORM` (chart `zosRead.ftp.datasetForm` and
`zosRead.ftp.memberForm`, bridge `MCP_FTP_DATASET_FORM` and `MCP_FTP_MEMBER_FORM`) now also
accept `auto`. For each kind on its own, until a form has succeeded, a read or listing sends
its one name in each known form in a fixed order, once each, on the same session, and moves on
only when the `RETR` or `LIST` carrying the name is itself permanently refused before any data,
with a reply outside the 53x family; the first success fixes the form for the bridge
process, and every command after it is one command again. Until then a missing or refused name
costs one command per known form (two for a data set, four for a member), each a request z/OS
may log; at most six named commands for a member read with attributes on or a `member_list`.
The form is learned again after a restart. Unset or fixed keys send exactly the same read and
listing commands as before. The one change with the keys unset: the known member forms gain the
member after the closing quote after `//`, so when a member is refused in every form the site
probe now sends four `RETR`s instead of three, and may name that fourth form. Under `auto` the probe reads as the
bridge would and prints the line of the form that read, to pin it
([deploy](deploy.md#zos-name-forms), ADR-0012 D2 as amended).

## 2026-12-16 Wider per-turn ceilings for tool research's GitLab reads and source calls

`TOOL_RESEARCH_MAX_GITLAB_CALLS` now takes 1 to 6 (was 1 to 2), and one tool-research turn may
make up to 12 source calls in total (was 6). Defaults are unchanged (2 GitLab reads, 6 planning
calls), as are the other ceilings (z/OS 6, Splunk 2, 12 planning calls, 4 searches), so a site
that sets no key sees no change. A site that already raised `TOOL_RESEARCH_MAX_ZOS_CALLS`,
`TOOL_RESEARCH_MAX_STEPS` or `TOOL_RESEARCH_MAX_SEARCHES` does see one without touching a key: the
old total of 6 no longer ends its turns, so a turn can make more source calls than before (up to
its per-source keys and its steps) and then ends on the step or per-source limit, with that
limit's sentence in the ledger. Lower the per-source keys to keep the earlier bound. Each source call after step 0 takes a planning call: six GitLab
reads also need `TOOL_RESEARCH_MAX_STEPS` of at least 6 and a stage budget that lets the sixth
start. The GitLab gateway's own limits for the agent (4 calls in flight, 120 a minute for all
its users) still apply; a read over them is an `unavailable` observation
([deploy](deploy.md#owui-tool-research), ADR-0017 D2 as amended 2026-12-16).

## 2026-12-16 Live observations as stated evidence in the answer prompt

`ANSWER_OBSERVATION_EVIDENCE_ENABLED` (off by default), a new measured site tunable of the
agent: with it on, an answer prompt that holds a live observation (z/OS, Splunk, GitLab) states
the excerpts and the observations together as its evidence, in a protocol that closes the
system prompt and in its instruction and closing lines, so an answer may rest on an
observation that no excerpt explains. Unset, nothing renders and every prompt is unchanged, as
it is with the key on and no observation in the prompt. Citations, the verification state and
the ledger are unchanged ([deploy](deploy.md#live-evidence)). The tool qualification gains
three rows where only the observation answers; they gate a run only with the key on and are
otherwise reported, marked `gate` `report` on the receipt
([eval](eval.md#tool-research-qualification)).

Nothing is removed from the extension surface.

## 2026-12-16 Tool research when the manuals have nothing

`TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED` (off by default), a new measured site tunable of the
agent. Unset, nothing changes: no variable renders, and every turn, prompt, call and client
text is as before. To turn it on, set `TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED=true` together
with `ANSWER_OBSERVATION_EVIDENCE_ENABLED=true` in `airgap.env` and re-run `airgap:deploy`;
validate, the mapper and the agent refuse it true without the evidence key. With a source tool
in `TOOL_RESEARCH_TOOLS`, a tool-research question the manuals cannot answer then still gets
step 0 and planning calls, a model-written manuals search that adds nothing no longer ends the
investigation while a source can still be called, and an answer from what was read alone has
no citation and is an unverified draft (insufficient evidence when the model declines). A z/OS
or GitLab read counts only when its own text, as far as the model window keeps it, holds a
non-blank character, so an empty member, file or job log does not, even past a byte cap whose
notice line the bridge, the gateway or the agent adds; a listing counts only with a member, so
one that matched none does not; a Splunk search that completed with no row counts, as its "no
rows in this window" finding. A turn whose reads brought no text (not found, denied, empty) may still have
made step 0, planning calls and source calls; it ends with the same no-evidence text as before,
opened by the list of the reads it made, the lines an answered turn shows. A turn that made no
source call ends exactly as before. Cost: such a question now takes planning calls (up to
`TOOL_RESEARCH_MAX_STEPS`) and source calls, within the same ceilings and stage budget, where
it took none. To turn it off, remove the line and re-run `airgap:deploy`
([deploy](deploy.md#tool-research-without-excerpts)). The tool qualification gains two rows
with no excerpt; they gate a run only with the key on and are otherwise reported, and its
bounds check no longer counts an allowed read's command beside a denied listing of the same
library as a command sent after a denial ([eval](eval.md#tool-research-qualification)).

## 2026-12-16 Earlier reads named to the tool-research planner

`TOOL_RESEARCH_EARLIER_READS_ENABLED` (off by default) and `TOOL_RESEARCH_EARLIER_READS_MAX`
(1 to 24, default 12), new measured site tunables of the agent. Unset, nothing renders and
every prompt is unchanged, as it is with the key on for a first turn or a chat whose earlier
answers state no read. With it on, each planning call of a follow-up tool-research turn lists
the reads that earlier answers' ledgers state (source, tool, target, outcome and time, names and
outcomes only), so a follow-up such as "read that member again" can be planned without the
user typing the name. Turn it on by setting the key in `airgap.env` and re-running
`airgap:deploy`; turn it off by removing the line and deploying again. The cost is a longer
planning prompt on follow-ups, one line per listed read, and at most one more prompt count per
planning step: a prompt the list does not fit is sent without it. What it does not do: it does not carry an earlier read's text (a follow-up reads again),
does not change the answer prompt, and authorises no read: the tool list, the ceilings and each
source's allowlist decide every call as before ([deploy](deploy.md#earlier-reads), ADR-0017 D1
as proposed). The tool qualification gains three follow-up rows; two gate a run only with the
key on, and the third is always reported ([eval](eval.md#tool-research-qualification)).

Nothing is removed from the extension surface.

## 2026-12-17 Carried documents' markers in batches

`INGEST_CARRY_BATCH` (1 to 256, default 1), a new operational site tunable of the ingest
Job. Unset, an incremental publish writes and sweeps each carried document's marker on its
own, exactly as before: four Qdrant calls per carried document, so the carry step grows
with the corpus, not with what changed. Set it (for example to 64) to write the markers of
that many carried documents in one request, then read and sweep them in one read and one
delete: about three calls per chunk, and fewer when a chunk's estimated request size
reaches `ingest_copy_request_bytes`. The markers, the published generation and its
content seal are the same at every value; the run's `carry` log lines are unchanged.
What to expect: on a single-node lab server with 4096-dimension markers the carry step took
about a fifth of its unbatched time at 64, and no less at 256 (the request bodies, not the
call count, then set its time); a replicated cluster's waited writes cost more per call, so
try a value in a test namespace first. After a crash inside a chunk, the rerun publishes with up
to one inert ancestor marker per document of that chunk (one at a time leaves at most
one), and the next carry removes them; nothing is removed by hand. To turn it off, remove
the line and re-run `airgap:deploy` ([deploy](deploy.md#carry-batch),
[ingest](ingest.md#carry-batch)).

Nothing is removed from the extension surface.

## 2026-12-17 Every ingest run logs the wall time of each stage

The ingest Job log now shows where a run spends its time. As each stage starts the run logs
`{"action":"stage_start","stage":...}`; as it completes, one `{"action":"stage",...}` line (its name, wall seconds and counts such as documents,
points and embedding requests), and when the run ends it logs one `{"action":"stages",...}`
summary listing the stages in order with their seconds, the run's total and the seconds no
stage covered. A run that raises, exits non-zero or is interrupted from the keyboard still logs
its summary, at WARNING, naming the stage it failed in by name only. A killed run (SIGTERM,
SIGKILL, an evicted pod) logs no summary; its last `stage_start` line shows the stage it was
in. The copy stage also gives the summed seconds and count of its reads and its writes. The
document stage also gives the seconds parse workers and upsert streams
spent on parsing, contextual prefixes, dense and sparse embedding, writes, verification and
completion markers. The lines are always on and need no key; they add about forty lines to a
run's log and change nothing the run reads, writes, embeds or publishes, and no existing line
changes. To read them after a run:

```sh
oc -n "$NAMESPACE" logs job/ingest | grep -E '"action":"stage(s|_start)?"'
```

The stages, what slows each and the keys that affect it are in
[ingest](ingest.md#stage-timing).

Nothing is removed from the extension surface.

## 2026-12-17 A rerun after an interrupted copy finishes it instead of re-embedding everything

`INGEST_FINISH_INTERRUPTED_COPY`, a new operational site tunable of the ingest Job, on by
default. A publish run first copies the serving generation into the new one, then carries
every unchanged document. Until now, a run that died during that copy (the Job, or one of its
copy streams) made the next run re-embed the whole corpus, unless the operator first deleted
the half-made generation, its control collection and the publish state file. Now, with no key
set, the next ordinary run finishes the copy in place, logs `action: interrupted_copy` with
`result: finished`, carries every unchanged document and embeds only new or changed ones;
it publishes the same content an uninterrupted run would. After an interrupted copy: run the
ingest again, and leave the publish state file where it is. The rerun leaves the copy alone
and re-embeds every document, as before, when it cannot show the leftover is that unfinished
copy (a forced build, a build write in it, a point the serving generation does not hold); it
then logs `result: kept` with a `reason`. An error while it proves or finishes the copy
(Qdrant, a timeout, a lost copy stream) stops the run, logs `result: failed` and ends with
the fixed message `the interrupted staging copy could not be finished; nothing was deleted: run the ingest again`: nothing is deleted, and running the ingest again finishes the
copy. Hands are still needed after a hand re-point of the serving alias between the crash and
the rerun, which refuses as before: delete the unfinished generation, its `__completions`
control collection and the publish state file together, then run again
([ingest](ingest.md#interrupted-copy)). To back it out, set
`INGEST_FINISH_INTERRUPTED_COPY=false` in `airgap.env` and re-run `airgap:deploy`; setting or
unsetting it never starts a build.

## 2026-12-17 Dense reuse can keep stored vectors across a rules change, off by default

The operational site tunable `INGEST_DENSE_REUSE` of the ingest Job takes a third value,
`reuse` ([ingest](ingest.md#dense-reuse), [deploy](deploy.md#dense-reuse),
[ADR-0023](adr/0023-dense-reuse-across-rules-change.md), proposed). Unset, `fresh` and
`report` embed, store and write exactly as before; nothing changes for a site that does not
set it, except that `report` now keeps only its figures, not a document's fresh vectors, until
the document ends. Before this release the ingest pod refused `reuse` at start-up; that
refusal is gone.

- **What it does.** A `--reingest` build across an extraction-rules change takes the live
  generation's stored dense vector for each chunk whose point id and dense input digest match,
  embeds only the rest and recomputes every sparse vector. It does so only when live's
  declared embedder and settings equal the build's and the embedding endpoint reproduces a
  sample of 200 stored inputs; otherwise the whole run embeds and says why. No point id, chunk
  key, `chunk_type`, stored field, manifest field or rules version changes.
- **To use it.** Set `INGEST_DENSE_REUSE=reuse` in `airgap.env` beside `INGEST_REINGEST=true`
  for the build of an upgrade across a rules change
  ([upgrade](install_and_ops.md#upgrade-across-a-rules-change)). A live generation built
  before the dense input digest was stored has nothing to take: the run embeds everything
  (`reason: no_digest`).
- **To check it.** The Job's `action: dense_reuse` line says `result: reuse` or
  `result: fresh` with a `reason`, and a new build's `dense_reuse` stage line its seconds;
  `dense_reuse_doc` and `dense_reuse_done` give the counts;
  the published generation's receipt keeps a `dense_reuse` object (source, counts, guard
  figures, chain), which `generations.sh list --format json` shows.
- **To go back.** Remove the key (or set `fresh`): a build not yet sealed drops its markers and
  embeds every document at its next run. A build already sealed and held keeps the vectors it
  was built with and switches as built when the hold key is removed, whatever the key says;
  to drop it, abandon it by removing the publish-state file on `ingest-work`
  ([abandon step](install_and_ops.md#upgrade-across-a-rules-change); the abandoned build stays
  in Qdrant, which `generations.sh list` shows as `SEALED` (`NOT_RETAINED`) and
  `generations.sh dispose` refuses (`E_NOT_DISPOSABLE`), and it holds a full collection's
  storage until it and its `__completions` companion are deleted directly in Qdrant with the
  writer credentials), then run the `INGEST_REINGEST=true` build again with `fresh`, which
  embeds every document. A published generation is not touched. To replace a
  published reuse-built generation, follow
  [a distrusted reuse build](install_and_ops.md#distrusted-reuse-build); it costs one full
  embed and room for a third generation.
## 2026-12-17 Answer output ceiling, off by default

`LLM_ANSWER_OUTPUT_CEILING` (1 to 131072, the two reserves' highest sum, unset by default), a new measured site tunable
of the agent, for answers that end `generation_incomplete` with `finish_reason: length`
because reasoning spent the output cap. Unset, nothing renders and every answer request is
byte-identical: the cap stays `LLM_RESERVED_OUTPUT_TOKENS` plus the path's thinking reserve.
Set, that sum stays what the prompt budget holds out, so packing does not change, and the cap
sent rises to the room the counted prompt leaves in the window, up to the key's value and never
below the sum. A turn carrying images keeps the sum, because an image's cost is a reserve, not a
count. An estimator-only prompt is priced by its byte upper bound, as before; where that
bound leaves less than the sum, the answer still runs without a cap, as it does today
([agent](agent.md#answer-output-ceiling), [deploy](deploy.md#answer-cut-off-by-length)).
A site that sets it keeps two preconditions: `LLM_MAX_MODEL_LEN` must not exceed the window the
endpoint serves, and the value must not exceed the endpoint's own output limit.
Turn it on by setting the key in `airgap.env` and re-running `airgap:deploy`; off by removing
the line and deploying again. Cost: a long generation may run longer before it ends, so keep the
value within what the served decode rate delivers inside `answer_timeout_s` and the request or
tool-research deadlines; above that a runaway answer ends as a timeout instead of a length finish.
The value for a site is left to measurement there; without the key, raising
`LLM_RESERVED_OUTPUT_TOKENS` remains the way to give answers more room (it also takes prompt
space). Planning calls keep their own caps (`TOOL_RESEARCH_PLAN_MAX_TOKENS`,
`RESEARCH_PLAN_MAX_TOKENS`).

Nothing is removed from the extension surface.

## 2026-12-17 Length recovery for cut answers and planning replies

Two new site tunables of the agent. `LLM_LENGTH_RETRY_ENABLED` (measured, off by default)
asks a final answer that ended with `finish_reason: length` before any of its text was shown
once more, with the same messages and cap at the lowest offered effort (not when that effort was
already used or efforts are not sent), when at least half of the turn's time bound is left, in
its own time that ends before the turn's deadline; a retry that fails or brings no answer text
leaves the first cut answer, as with the key off; and asks a tool-research or research-mode planning reply cut the same
way, that does not parse, once more at twice its cap (at most 32768 and the room the prompt
leaves), inside the stage's time. A second cut planning reply ends the loop with the new stop
reason `plan_length`; with the key off the loop ends as `malformed_reply`, as before.
`ANSWER_CUT_OFF_LINE_ENABLED` (operational, on by default) ends an answer that was cut after
some of its text was shown with a blank line and the fixed line
`[The answer was cut off at the length limit before it finished.]`; such an answer stays
`generation_incomplete`, and an answer that does not end on length is unchanged. Neither line
reaches a prompt, also when a client sends it back in chat history
([agent](agent.md#length-recovery)). Turn the retry on by setting the key in `airgap.env` and
re-running `airgap:deploy`; turn the line off with `ANSWER_CUT_OFF_LINE_ENABLED=false`.
Cost: one more model call on a cut turn, inside the time the turn or stage has left.

Nothing is removed from the extension surface.

## 2026-12-17 Every turn records its model and tool calls

Each `/v1/answer` and `/v1/chat*` turn now writes one `turn_calls` log line (logger
`rosetta.turn_calls`, INFO) and one `model.call` or `tool.call` span per call: every model call
(answer, planning, selection, condensing, image read, state of play, prompt count) and every
retrieval, search and source read, in order, with its duration, tokens, cap, effort, time to
first token, a closed finish class and an outcome class, then the turn's wall time split into
model, tool and unattributed time ([agent](agent.md#turn-record)). Numbers and closed words
only; no prompt, body, timeout or stop changes. It is always on, with no key. A site that
forwards agent logs sees one more INFO line per turn; one that keeps only WARNING and above
sees none. The tool qualification's records and the answer evaluation's rows and summary gain
the split ([eval](eval.md#tool-research-qualification)).

Nothing is removed from the extension surface.

## 2026-12-17 Several reads per tool-research planning step, off by default

`TOOL_RESEARCH_READS_PER_STEP` (1 to 8, default 1), a new measured site tunable of the agent, and
four operational ones for the further reads (every read of a step after its first) one agent pod
has in flight per source: `TOOL_RESEARCH_ZOS_IN_FLIGHT` and `TOOL_RESEARCH_SEARCHES_IN_FLIGHT`
(default 2), `TOOL_RESEARCH_SPLUNK_IN_FLIGHT` and `TOOL_RESEARCH_GITLAB_IN_FLIGHT` (default 1),
each 1 to 8. Unset, nothing renders and every
prompt, call, ledger and log line is as before. With the first key above 1 the tool-research
planner may name up to that many reads in one reply (a z/OS member, a Splunk search, a GitLab
file and a manuals search together, for example); the agent checks each alone, runs them at the
same time (the first at once, the others inside the in-flight limits), and states them in the
order named. A step of one read never waits for another user's reads. A further z/OS read
keeps its in-flight slot until the agent's request to the bridge has ended (each wait of it at
most `ZOWE_MCP_TIMEOUT_S`), also when its turn stopped waiting for it, so a pod never has more
of the agent's requests to the bridge for such reads in flight than `TOOL_RESEARCH_ZOS_IN_FLIGHT`;
one read that hangs holds
back that pod's further z/OS reads for that long, and the agent logs
`tool research zos read outlived its step and keeps its slot of further reads until it ends (N of K kept so)`.
A bridge call that outlasts the agent's timeout (an FTP server that stops answering, at the
default timeouts) still keeps its FTP session after that
([deploy](deploy.md#reads-per-step) names what stays outside the key). A question several
reads deep then takes one planning call per level instead of one per read. Every ceiling is
unchanged, and a read the agent refuses beside reads that ran no longer ends the turn's
investigation: it is counted (`refused_reads` in the response summary, `refused` in the
`turn_calls` line). The planning prompt gains one clause above 1 only; it is proposed text,
pending the maintainer.

Turn it on by setting `TOOL_RESEARCH_READS_PER_STEP` (3 is a reasonable first value) in
`airgap.env` and re-running `airgap:deploy`, after a qualification run with the key set. Check it
in the `turn_calls` line of a question that needs several members: several tool entries share one
`step`. Turn it off by removing the line and deploying again ([deploy](deploy.md#reads-per-step),
ADR-0017 as proposed). The z/OS bridge client now builds its HTTP client once when calls arrive
together. The tool qualification gains two rows of several levels; they gate a run only with the
key above 1 and are otherwise reported ([eval](eval.md#tool-research-qualification)).

## 2026-12-17 A second content seal schema, INGEST_SEAL_SCHEMA, off by default

`INGEST_SEAL_SCHEMA` (1 or 2, default 1), a new operational site tunable of the ingest Job.
A publish reads every point with its vectors for the carry guard and again for the
publication seal, and until now the ingest process spent most of that time writing each
vector out as JSON text only to hash it. At 2 a new seal covers the same content (point id,
whole payload, every named vector) with each vector as its 32-bit values in a framed byte
form. Nothing is rounded: a value counts as 32 bits only when it is exactly what Qdrant
serves for a stored 32-bit value; any other list of numbers is hashed as text, as at 1, and
the pass counts those in its stage line (`text_vectors`, 0 in normal operation).

The key decides only the schema of a NEW seal. A stored seal records its schema and is
always checked in it, so with the key at either value generations sealed at either value
keep serving, verifying, carrying and being carried from; a build sealed and stopped before
the switch is published by the rerun as it was sealed; changing the key never starts a
build and never re-embeds. The first publish after turning it on still runs the carry guard
in the serving generation's schema; the saving on both passes starts with the second
publish. With no key set, seals, requests and log lines are unchanged.

**Turning it on.** Set the key to 2 only once every agent runs this release. An agent of an
earlier release that is still running when the first schema 2 generation is published
refuses requests (503, as under Going back) once its cached gate verdict expires.

**Going back.** A release from before this key cannot read a seal of schema 2. Run against
such a generation, the previous releases answer every search and answer request with 503
`the retrieval generation is not available`, stop every ingest run (steady, incremental and
`--reingest`) with `invalid or unsupported build control record`, and list retained
schema 2 builds as `not_managed` (`INVALID_RECEIPT`). Nothing is damaged and the newer
release works again at once. Before going back to an earlier release while the key is 2:
set `INGEST_SEAL_SCHEMA=1` (or remove the line), re-run `airgap:deploy`, and publish once
with a run that builds a generation (one added or changed document, or `--reingest`; a run
over an unchanged corpus re-seals nothing). The earlier release then serves and ingests
over that generation ([ingest](ingest.md#seal-schema-going-back),
[install and operations](install_and_ops.md#53-common-troubleshooting-scenarios)).

Nothing is removed from the extension surface.

## 2026-12-17 The staging copy can move points without decoding them

`INGEST_COPY_PASSTHROUGH`, a new operational site tunable of the ingest Job, off by default.
An incremental publish starts by copying the serving generation into the new one; today that
copy turns every point into client objects and encodes it again to write it, which costs more
client CPU than moving the bytes. With the key on, the copy (its data, its control records and
the finishing step of an interrupted copy) reads each page through the same client and
credentials and writes each point as the bytes Qdrant sent. The copy publishes the same
content: its exact id-set check and the carry guard's content seal are unchanged, and each copy
path keeps its acknowledged writes. A page in a shape the passthrough was not proven on is
copied the decoded way, from that page on, with one
`{"action": "copy_passthrough", "result": "decoded", "reason": ...}` line and a count in the
`copy` stage line (`passthrough_fallbacks`); a collection with
custom sharding is always copied that way. What to expect, from a lab measurement on one host
(an incremental publish over 102,000 points; medians of three runs): the copy stage about 2.6
times faster with one copy stream and about 1.9 times faster with four, the whole publish about
a fifth shorter (part of the write gain is fewer, fuller write requests from the exact sizing);
the copy then waits mostly on the server. Try it in a test
namespace first ([ingest](ingest.md#copy-passthrough)); to back it out, remove the line and
re-run `airgap:deploy`. Setting or unsetting it never starts a build.

Nothing is removed from the extension surface.

## 2026-12-18 Ingest writes can skip the client's local-inference search

`INGEST_DIRECT_WRITES`, a new operational site tunable of the ingest Job, off by default.
Before every write, the Qdrant client library searches each point for documents to embed
locally, walking every value of every vector; ingest never writes such documents, and an early
lab profile on synthetic 4096-dimension points suggested that search costs about three times the
client CPU of the write itself. With the
key on, every point write of an ingest run (new documents, the decoded staging copy, completion
markers, receipt, manifest, catalog) goes one layer down in the same client: the same request,
acknowledgement and errors, without the search. A client it cannot do this through (local
mode, gRPC, or a later client release whose internals moved) writes as before after one
`{"action": "direct_writes", "result": "client_upsert", "reason": ...}` line. The intended saving is the Job's CPU (the same profile suggested about three quarters of a point
write's client CPU), and wall time only where that thread limits a run, mainly the decoded
staging copy; neither has been measured on a run yet. Time a publish with the key off and with it
on, in a test namespace first, before keeping it on ([ingest](ingest.md#direct-writes)); to back it out, remove the line
and re-run `airgap:deploy`. Setting or unsetting it never starts a build.

Nothing is removed from the extension surface.

## 2026-12-18 Ingest can read Qdrant answers uncompressed

`INGEST_UNCOMPRESSED_READS`, a new operational site tunable of the ingest Job, off by default.
The ingest Job's Qdrant clients ask for gzip-compressed answers by default; for the full reads
with vectors of an incremental publish (the staging copy, the carry guard's seal, the
publication seal) that is compression on Qdrant and decompression in the Job for every point.
With the key on, the Job's clients send the header the agent's client always
sends (`Accept-Encoding: identity`): the same content, for more bytes on the network: about 2.3
times for reads with vectors (55 kB against 24 kB per 4096-dimension point, lab measurement).
The intended effect is less CPU on both sides; it has not been measured on a run yet. Seals and
the passthrough copy are unchanged. Time a publish with the key off and with it on before keeping
it on: on a slow or metered path between the Job and Qdrant it can make a publish slower
([deploy](deploy.md#uncompressed-reads)); to back it out, remove the line and re-run
`airgap:deploy`. Setting or unsetting it never starts a build.

Nothing is removed from the extension surface.

## 2026-12-19 Retire INGEST_ALIAS_PUBLISH and CHAT_CONDENSE_ENABLED

`INGEST_ALIAS_PUBLISH` and `CHAT_CONDENSE_ENABLED` are retired operator keys in `RETIRED_KEYS`:
any non-empty value now refuses at validate, deploy, ingest and smoke before any cluster change.
In-place ingest was already retired and alias-published generations are always used, so remove
`INGEST_ALIAS_PUBLISH` from `airgap.env`. Follow-up anchoring (`CHAT_FOLLOWUP_ANCHOR_ENABLED`,
on by default) replaced model-based follow-up query condensation, so remove
`CHAT_CONDENSE_ENABLED` from `airgap.env` and `models.reasoning.condenseEnabled` from any Helm
values overlay.

- removed `airgap_env_keys:CHAT_CONDENSE_ENABLED`; replaced by `CHAT_FOLLOWUP_ANCHOR_ENABLED`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `chart_values:mainframe-rag:models.reasoning.condenseEnabled`; replaced by `models.reasoning.followupAnchorEnabled`; migration: refusal in `scripts/airgap/map_values.py`

## 2026-12-19 A cap on the z/OS bridge's concurrent FTP sessions, off by default

`ZOS_FTP_MAX_SESSIONS` (chart `zosRead.ftp.maxSessions`, bridge environment
`MCP_FTP_MAX_SESSIONS`), a new key of the z/OS bridge, unset by default. The bridge logs on
as one ID for every chat user and opens one FTP session for each call it runs; a site whose
FTP server limits the sessions of one user had no bound to set. With the key at N (1 to 32)
the serving bridge process holds at most N FTP sessions open at any instant. A call takes a
slot before its connection is opened and gives it back once `QUIT` was tried and the socket
is closed. A call with no slot waits in the bridge until the FTP timeout (15 s) after its
request arrived and is then answered `timeout`; at the shipped timeouts (the agent's
`ZOWE_MCP_TIMEOUT_S` is also 15 s) the agent's own client gives up at the same instant and
records the call as failed (`upstream_error`, the turn's `unavailable` outcome), and with
`ZOWE_MCP_TIMEOUT_S` above 15 s it reads the bridge's `timeout`. A waiting call whose caller
gave up opens no session. The cap bounds the
connections the bridge holds open, not what a stalled FTP server still counts as logged on
after the bridge closed its side, and it is per bridge process. Set N from the server's
limit of sessions for one user, less one for a probe run and whatever else uses the ID
([deploy](deploy.md#zos-session-cap) has the sizing rule, the wait and the three log lines).
Unset or 0, nothing renders, the bridge keeps no limit and every request, answer and log
line is unchanged. To back it out, remove the line and re-run `airgap:deploy`; setting or
unsetting it never starts a build.

## 2026-12-19 The z/OS bridge ends each call at the agent's timeout and closes its FTP socket after every call

Two changes of default behaviour of the z/OS bridge, approved by the maintainer, with no new
key. First, a total deadline per tool call: the agent's `ZOWE_MCP_TIMEOUT_S` (default 15 s),
counted from the call's arrival at the bridge, the wait for a session slot included. Until now
each FTP step waited up to `MCP_FTP_TIMEOUT_S` and every byte restarted the wait, so a server
that kept sending a byte now and then held a session (and, under the session cap, its slot)
without end, long after the agent had stopped waiting. Now the bridge cuts the call at the
deadline, closes the session and answers `timeout`; the agent, which has stopped waiting by
then, records the call as it records any abandoned call (mostly `upstream_error` at equal
timeouts, sometimes `timeout`; the turn's `unavailable` outcome). Two results only the bridge
keeps are still taken from a cut call: under `auto` a read's name form is learned when the server
accepts its `RETR`, and the reply to a `PASS` already sent is read up to one
`MCP_FTP_TIMEOUT_S` past the deadline, so a refused logon still trips the logon breaker (such a
call holds its session, and its slot under the cap, that much longer). A listing under `auto`
learns only from a listing it read: one slower than the agent's wait answers `timeout` and sends
its name in each known form on every try until one is read; pinning the form removes that. A
bridge given a call deadline at or below `MCP_FTP_SPOOL_STREAM_MAX_S` (only by hand) refuses
to start with `call_timeout_s must be above spool_stream_max_s`. A call whose read finished but whose `QUIT` reply keeps
trickling past the deadline is now answered `timeout` too. The chart renders the agent's
tunable (15 s when unset) into the bridge as `MCP_FTP_CALL_TIMEOUT_S`; a bridge started
without that value (by hand) applies no total deadline, as before. Second, the bridge closes the FTP control connection itself after every call once
`QUIT` was tried, answered or not; a socket whose `QUIT` got no answer was before left open
until the runtime freed it (with the session cap set it was already closed). Answers, FTP
commands and log lines of every other call are unchanged. To back out, roll back the release;
nothing is stored.

Nothing is removed from the extension surface.

## 2026-12-19 A tool-research step that made no call can be planned again

`TOOL_RESEARCH_REPLAN_ENABLED`, a new measured site tunable of the agent, off by default. Today a
planning reply that is not a valid action, or whose every read is refused, ends the investigation
with steps and time left. With the key on, the next planning call is told which kind of step made
no call (by the ledger's own fixed sentence, never the model's text) and plans again, once in a
row and inside the step, stage and answer-reserve bounds; the trap screen's refusal and every
bound still end the turn, and refused reads are counted in the response summary and the turn
record at one read per step too. Unset, every prompt and response is as before (ADR-0017,
amendment of 2026-12-19). Run the tool-research qualification
with the key off and on before setting it ([deploy](deploy.md#tool-research-replan)). To back it
out, remove the line and re-run `airgap:deploy`.

Nothing is removed from the extension surface.

## 2026-12-19 Retire five operator keys nobody needs to set

`QDRANT_TAG`, `QDRANT_STORAGE_SIZE`, `NAME_SWEEP_MAX_PAGES`, `QUERY_HEBREW_VARIANT_MAX_TERMS` and
`ANSWER_CUT_OFF_LINE_ENABLED` are retired operator keys in `RETIRED_KEYS`: any non-empty value now
refuses at validate, deploy, ingest and smoke before any cluster change, naming the key and what to do.
For a site that leaves them unset, each surviving value is the default it had, with one exception:
a site with `NAME_SWEEP_MAX_CHUNKS` above 2048 (see below).

- `QDRANT_TAG` (in every signed cut since 2026-11-02): the Qdrant chart tag is always derived from
  `QDRANT_IMAGE`, the pin `load.sh` pushes. Delete the line. A site that set a tag other than the
  one in `QDRANT_IMAGE` now deploys the `QDRANT_IMAGE` tag: put the tag it wants in `QDRANT_IMAGE`.
  A tag that cannot be derived is refused as `QDRANT_IMAGE must be an image whose tag is ...`.
- `QDRANT_STORAGE_SIZE` (a rehearsal shorthand, in every signed cut since 2026-11-02): set each of
  `QDRANT_DATA_SIZE` and `QDRANT_SNAPSHOT_SIZE` that is not already set to its value, then delete
  it (a size key already set kept its value over the shorthand, and keeps it).
- `NAME_SWEEP_MAX_PAGES` (since the 2026-12-13 cut): a name sweep reads pages of 128 candidates, so
  its page bound follows from `NAME_SWEEP_MAX_CHUNKS` (16 pages at the default 2000). Delete the line;
  to keep the bound it set, keep `NAME_SWEEP_MAX_CHUNKS` at most 128 times its value. This changes
  one case even for a site that never set it: before, the unset page bound of 16 stopped a sweep at
  2048 candidates; now a site with `NAME_SWEEP_MAX_CHUNKS` above 2048 (up to 5000) sweeps up to that
  many, so its where-used counts, coverage line and response size can grow. To keep the old bound,
  set `NAME_SWEEP_MAX_CHUNKS` to at most 2048.
- `QUERY_HEBREW_VARIANT_MAX_TERMS` (since the 2026-12-13 cut): the Hebrew prefix variants add at
  most 1024 terms to one sparse query, as by default. Delete the line; a site that set another value
  gets 1024.
- `ANSWER_CUT_OFF_LINE_ENABLED` (in no signed cut): an answer cut by the length limit after some text
  was shown always ends with the cut-off line; there is no switch to turn it off (a site that set it
false gets the line). Delete the line.

The agent also stops reading `COMPARATIVE_SPLIT_ENABLED` (the comparative split is always on, as by
default) and `QDRANT_SNAPSHOTS_DIR` (the evaluation harness's own snapshot path) from its environment;
neither was an operator key.

- removed `airgap_env_keys:QDRANT_TAG`; replaced by `QDRANT_IMAGE`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:QDRANT_STORAGE_SIZE`; replaced by `QDRANT_DATA_SIZE`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:NAME_SWEEP_MAX_PAGES`; replaced by `NAME_SWEEP_MAX_CHUNKS`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:QUERY_HEBREW_VARIANT_MAX_TERMS`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:ANSWER_CUT_OFF_LINE_ENABLED`; migration: retired-key in `scripts/airgap/model_config.py`

## 2026-12-19 The staging copy can be made by the Qdrant peers

`INGEST_COPY_SERVER_SIDE`, a new operational site tunable of the ingest Job, off by default.
An incremental publish starts by copying the serving generation into the new one, point by
point through the ingest Job. With the key on, the Job creates the new generation as before
and then asks each Qdrant peer to recover each of its shards from that peer's own stream of
the serving shard (one request per peer and shard, peers side by side); no data point passes
through the Job. The writer key travels in the body of each of those requests, to the same
peer that already receives it as a header, and is never logged. The run uses the copy only
after it has proven it on every peer: every replica Active, every local shard count and the
id set equal to the serving generation's. The control records, the carry guard's content seal
and the cutover gates are unchanged, and the run publishes the same content.

It runs only on the layout it was proven on: two or more endpoints in `QDRANT_PEER_URLS`,
plain HTTP, every peer holding every shard (replication factor equal to the peer count), and
a new generation configured as the serving one. Anything else is copied through the points
API as before, with one `{"action": "server_copy", "result": "fallback", "reason": ...}` line
and `server_copy_fallbacks: 1` in the `copy` stage line. Each peer must be able to fetch its
own URL as `QDRANT_PEER_URLS` writes it; the run cannot read that in advance, so try the key
in a test namespace first.

A run stopped during the copy leaves a mark in the publish state file. The next run, with the
key on or removed, repeats the copy and proves it before anything else. A copy that cannot be
completed is tried three times; then the run stops with
`the server-side staging copy could not be completed; nothing was deleted: run the ingest again`
and deletes nothing. A release from before this key does not know the mark: finish or abandon
a stopped copy before going back to one ([ingest](ingest.md#server-side-copy),
[deploy](deploy.md#server-side-copy)). This reverses, for this key only, the earlier rule that
an update publication never uses a snapshot to prepare staging: the copy is per shard and per
peer, never a collection snapshot. To back the key out, remove the line and re-run
`airgap:deploy`. Setting or unsetting it never starts a build.

Nothing is removed from the extension surface.

## 2026-12-20 The reasoning effort of tool-research planning is a site key

`TOOL_RESEARCH_PLAN_EFFORT`, a new measured site tunable of the agent (`lowest`, `low`,
`medium`, `high` or `xhigh`). Unset or `lowest`, every tool-research planning call is sent at
the lowest effort `LLM_REASONING_EFFORTS` lists, as before, and every request is unchanged. Set
to an effort that list holds, every planning call of a turn (and its length retry) is sent at it,
and its prompt-fit count and retry cap are taken at it; the answer, research mode's planning and
every other auxiliary call keep their efforts. An unlisted effort, or any effort with
`LLM_EFFORT_TRANSPORT=none`, is refused at validate, deploy and start-up. A higher effort spends
more of `TOOL_RESEARCH_PLAN_MAX_TOKENS` and of the shared `TOOL_RESEARCH_STAGE_BUDGET_S`: raise
them with it. Run the tool-research qualification again after changing it; its receipt states
`plan_effort` ([deploy](deploy.md#tool-research-plan-effort)). To back it out, remove the line and
re-run `airgap:deploy`.

Nothing is removed from the extension surface.

## 2026-12-17 Chunks stay within the size limit; every corpus is re-embedded

A code statement longer than the chunk limit, 3,500 characters (a long DD
concatenation, an EXEC statement continued over many cards), was stored
whole as one chunk, which could pass the embedding model's window and fail
that document's ingest. It is now cut between cards into pieces of at most
3,500 characters, never inside a card; each piece of a JCL statement after
the first opens with a copy of the statement's first card, so every piece
still names its DD or EXEC, and an answer packs whole cards of it
([ingest](ingest.md#4-chunking-chunkpy)). A single line longer than the
limit (a long PARM card, a REXX literal, a console or SYSIN line, a line of a
code entry) and a table row longer than it are cut at a blank, else after a
delimiter, else at the limit. A paragraph longer than the limit (a page or a
member stored without blank lines, such as a keyword or data set list) is
cut at a line end instead of every 3,500 characters, so its statements and
words are no longer cut in two. The overlap that opens a chunk with the end
of the one before it now starts at a word, never inside one. A JCL or REXX
listing is no longer typed `table` because its continuation cards are
indented: it is `narrative`, as a listing without indents already was; a
table of bar rows stays `table`. No chunk is now longer than 3,902 characters
(the limit, the 400-character overlap and a separator), whatever the
document holds. In a REXX region a quote left open (an apostrophe in a word) now
ends at its line end, as REXX strings do, instead of gluing the rest of the
region into one statement. A paragraph of prose is no longer read as REXX
because its lines start with "Do", "Call" or "Return" and a clause ends with
";", or because it mentions "/*": it is chunked as prose, while code inside
prose (two or more lines that read as code) and a `/* REXX` header still
count. The last piece of a long paragraph, when shorter than 400
characters, now joins the piece before it instead of standing alone, and a short block
before a long paragraph is stored with it instead of alone and then again. A chunk of text with more than one byte a character (pointed
Hebrew, Hebrew presentation forms) under a long title and heading is also
cut where its whole embedded string would pass 8,191 bytes, so no embedded
string can pass the embedding model's 8,192-token window, whatever the
script.

**Re-embed.** The extraction rules version changes: the next ingest
re-embeds every corpus, as the upgrade across a rules change describes
([install and ops](install_and_ops.md#upgrade-across-a-rules-change)).
Every chunk is embedded again unless the build sets `INGEST_DENSE_REUSE=reuse`
([ingest](ingest.md#dense-reuse)): then a chunk whose embedded string is
byte-identical under both rule sets keeps its stored vector, and every other
chunk, each piece of a cut statement included, is embedded. Reuse needs a live
generation whose points store the dense-input digest and a passing sample check;
otherwise the build embeds everything.

Nothing is removed from the extension surface.

## 2026-12-20 Tool research can read a job's status and its job log

`TOOL_RESEARCH_TOOLS` (chart `toolResearch.tools`) accepts `job_status` and `jes_spool_read`, the
bridge's job status and job log reads, as z/OS tools of tool research. Off unless listed; no new
key. They need what the bridge's JES tools need: each listed in `ZOS_READ_ENABLED_TOOLS` with a
JES jobname or owner prefix list, which validate, deploy and the chart render check before any
change, and the site probe with `--job-id` first. The planner may ask for one exact job's status
(by id, or by exact name and owner) and for one exact job's `JESMSGLG` or `JESYSMSG` by its DD
name, and only for a job the question, an excerpt or the text of a read made this turn names
(the earlier-reads list names none). Each call is a z/OS
call of the existing ceiling (default 2, at most 6): a job question usually needs
`TOOL_RESEARCH_MAX_ZOS_CALLS` raised. Whether a site's FTP server answers the JES interface for
the read-only id (some JES3 systems do not) is known only once the probe has run; when it does
not, the probe's
`zos.jes_interface_level2` reads `fail` (`jes_refused`) and every job call reads `unavailable`
([deploy](deploy.md#tool-research-job-tools)).

`jes_spool_read` on the bridge also takes `ddname` (`JESMSGLG` or `JESYSMSG`) in place of
`spool_id`; a call by `spool_id` is unchanged. The z/OS refusal messages of tool research in
validate, deploy, the chart and the agent's start-up now name all four z/OS tools, and the
catalogue refusal lists the two new names. With neither tool listed every request is unchanged.
The planner is shown one line per listed tool; ADR-0017 and ADR-0012 record the catalogue
and the read by DD name. To back them out, remove them from `TOOL_RESEARCH_TOOLS` and re-run
`airgap:deploy`.

Nothing is removed from the extension surface.

## 2026-12-20 Ingest says when a retired document comes back

A document retired with `--retire-doc` (`INGEST_RETIRE_DOCS`) whose file is put back in the
corpus is still ingested and served again by the next ordinary run, as before. Now the run that
makes its generation live (the switch, the run that finishes a stopped switch, or the release of
a held build) logs one WARNING line per such document, `action: retired_document_returned` with
its `path`, `doc_id`, `alias` and `physical`, and its `publish` line carries
`retired_returned` (only when not zero). A run that fails before the switch says nothing; the
run that then publishes says it, once per generation going live. Nothing is refused and the exit
code is unchanged: to keep the document out, remove its file and retire it again
([ingest §9](ingest.md#9-orchestration-run_ingestpy-inventorypy)). Not reported: a retired
revision while its document still serves another revision, and anything when the progress log
was lost. A run with no returned document logs exactly as before.

Nothing is removed from the extension surface.

## 2026-12-20 Retrieval and rerank tuning values are site keys

Sixteen new site tunables of the agent, each the operator key of the Setting of its own name
and each defaulting to the value this release was evaluated with, so a deployment that sets
none of them sends the same Qdrant and rerank requests and returns the same hits. Measured:
`RETRIEVE_PREFETCH_LIMIT` (24..100, 40: the per-leg depth without the reranker, a new
Setting; the constant stays the depth without settings), `RRF_K` (1..100, 60), the four
`RRF_WEIGHT_*` and the two `RRF_SPARSE_BOOST_*` (1..10), `DENSE_HNSW_EF` (64..512, 128),
`DENSE_QUANT_RESCORE` (true), `DENSE_QUANT_OVERSAMPLING` (1..4, 2),
`RETRIEVE_MAX_CHUNKS_PER_PAGE` (1..10, 1), `RERANK_CANDIDATES` (10..100, 50) and
`RERANK_FUSION_ALPHA` (0..1, 1). Operational: `RERANK_TIMEOUT_S` (1..30, 5) and
`RERANK_BATCH_SIZE` (8..128, 32). They are there to be measured at a deployment, which then
graduates each value to the default or retires the key (review from 2027-02-01); no gain is
expected from any of them ([retrieval](retrieval.md#tuning-keys)). What to measure, per group,
with the capture and replay of [eval](eval.md#61-record-replay-ab-tune-prod-ranking-from-local):
- `RRF_K`, the `RRF_WEIGHT_*` and the `RRF_SPARSE_BOOST_*`: recall and MRR per query kind of
  the replay rows over one capture, `--grid rrf` or the key exported in the replay's shell.
- `RETRIEVE_PREFETCH_LIMIT` and `RETRIEVE_MAX_CHUNKS_PER_PAGE`: the same replay over a capture
  recorded at least as deep as the prefetch value; the deeper prefetch also costs Qdrant reads.
- `RERANK_CANDIDATES` and `RERANK_FUSION_ALPHA`: the `--grid rerank` rows and the default
  grid's alpha and `rerank100` rows over cross-encoder-scored pools (the shell's alpha moves no
  row); live, the rerank endpoint's load grows with the candidates.
- `DENSE_HNSW_EF`, `DENSE_QUANT_RESCORE` and `DENSE_QUANT_OVERSAMPLING`: one capture per value,
  the key set in the capture's shell, compared through the production row, and Qdrant latency.
- `RERANK_TIMEOUT_S` and `RERANK_BATCH_SIZE`: no ranking effect; only timeouts and the rerank
  time in the trace, live. With research mode and
rerank on, the agent, validate and deploy count `RERANK_TIMEOUT_S` in research mode's start-up
rule once per sequential rerank request of one search (ceil(`RERANK_CANDIDATES` /
`RERANK_BATCH_SIZE`)) but one, at least one: one timeout with the keys unset, as before, and every
request the keys add; one request's timeout stays uncounted. A search's trace names the values it ran with. To back a key out, remove its line
and re-run `airgap:deploy`.

Nothing is removed from the extension surface.

## 2026-12-20 A re-embed across an extraction-rules change copies no point of the serving generation

A `--reingest` (`INGEST_REINGEST=true`) over a generation built under other extraction rules
re-embeds every document, so it no longer copies the serving generation's points into the new
generation before replacing them. The run reads the serving generation's point payloads once
(no text, no vector), logs `action: rebuild_copy` with `result: skipped`, and its `copy`
stage line says `mode: uncopied`; each point of the new generation is written once, and the
published generation holds what the copying build published. A document the serving
generation holds that is neither in the corpus nor retired still stops the build before the
switch, with the same message. A serving generation the run cannot account for point by point
(a point without a rules version or a revision, or without a completion marker) is copied as
before (`result: copied` with its `reason`). Ordinary runs, a repair on unchanged rules and a
forced build after another change copy as before. On such a re-embed `INGEST_COPY_STREAMS`,
`INGEST_COPY_PASSTHROUGH` and `INGEST_COPY_SERVER_SIDE` have no points to copy; an ordinary
rerun of a re-embed stopped before its contract is committed is refused with
`representation drift on extraction_rules` or `has an unfinished representation migration`
where it said `extraction-rules mismatch` (stopped after that, an ordinary rerun finishes it)
([ingest](ingest.md#rebuild-copy),
[upgrade across a rules change](install_and_ops.md#upgrade-across-a-rules-change)).

There is no key: the only way back to the copying build is the earlier release. An earlier
release never resumes a re-embed this release started without the copy: until the new
generation is sealed, the publish state file carries `uncopied` and version 3, which an
earlier release refuses (`unrecognized publish state`) with or without `INGEST_REINGEST`,
before it writes anything in Qdrant. Finish the re-embed with this release, or
abandon it to go on with the earlier one: remove the state file, then delete the unfinished
generation and its `__completions` companion in Qdrant with the writer credentials (the
earlier release never writes into that leftover: its forced run refuses it, or builds its own
generation by copy beside it). A build that copies never writes `uncopied`. While its
writes run with the optimizers deferred (the next entry, on by default) its state file is
version 3 as well, until its index build has ended; a finished publish leaves no state
file ([publish state version](ingest.md#publish-state-version)).

Nothing is removed from the extension surface.

## 2026-12-21 A publish writes its new generation with the Qdrant optimizers off

`INGEST_DEFER_OPTIMIZERS`, a new operational site tunable of the ingest Job, **on by default**
(a rollout key, reviewed from 2027-02-01). While a Qdrant collection's optimizers run, a peer's
heap grows with every point written into one shard and is given back only when the writes
stop; a publish that copies the serving generation into a new one, or builds one from the
corpus, writes every point in one go. A run now turns the optimizers of the new generation's
data collection off before its first point write into it, turns them back on when its writes
are over and waits, in a new `index_build` stage before `gates`, until every peer it reads
reports the collection green (at most two hours). Nothing is certified, sealed, held or
switched before that. The serving generation and the control collections are never changed,
and the published points, payloads, vectors, payload indexes and configuration are the same
as with the key off ([what was measured](ingest.md#deferred-optimizers-measured),
[sizing](deploy.md#publish-memory)).

**This changes every publish.** Until now a run certified, sealed and switched while the new
generation could still report `yellow`, and its indexes were finished after the switch
(unless `INGEST_SWAP_INDEX_WAIT_S` was set). Now every building run waits for built indexes
before the gates: it has one more stage, which took 25 s to 75 s at 51,000 to 102,000 points
in a lab (the whole run was 1 s to 26 s longer in four paired runs at 51,000 points) and is
not measured at a site's size, and it switches to a generation that is already `green`. The
wait ends by itself after two hours with the alias unmoved.

What an operator sees: one more stage line (`index_build`), one `action: optimizers` log
line when the optimizers go off, one `action: index_build` line a minute while the run waits
and one at the end of the wait, and the new data collection `yellow` in Qdrant while the run
writes and until the wait ends. A run stopped in between needs nothing by hand: run
the ingest again with the publish state file in place; the rerun turns the optimizers back on
whatever the key says by then. A run that ends with
`the new generation's indexes were not built in time; nothing was deleted and the alias did
not move: run the ingest again` changed nothing that serves; the rerun waits again and embeds
nothing again. While a build's optimizers are off its publish state file is version 3
([ingest](ingest.md#publish-state-version)): a release from before this key refuses it
(`unrecognized publish state`) instead of sealing a generation that never indexes, so finish
a stopped build with this release before going back to one ([ingest](ingest.md#deferred-optimizers),
[deploy](deploy.md#deferred-optimizers)).

To back it out, set `INGEST_DEFER_OPTIMIZERS=false` and re-run `airgap:deploy`: every Qdrant
request of a publish is then the same as before this key existed. Setting or unsetting the key
never starts a build.

Nothing is removed from the extension surface.

## 2026-12-22 A site can measure its own reranker at any depth and on identifier questions

No default changes. With none of these keys set, this entry changes only searches that already rerank
(the two changes below); the day's other changes without a key are in the later entries.
- `RERANK_CANDIDATES` accepts 10 to 300 (it was 10 to 100; default 50). One search sends
  ceil(`RERANK_CANDIDATES` / `RERANK_BATCH_SIZE`) rerank requests one after another, and each
  leg reads that many points. Research mode's start-up rule counts the added requests as before
  and refuses a combination that does not fit `REQUEST_DEADLINE_S`. Pool capture (`DEPTH`)
  and replay reach 300 as well, with a `rerank300` row.
- `RERANK_IDENTIFIERS_ENABLED` (measured, default false): with `RERANK_ENABLED=true`, a question
  that names an identifier is reranked too. A trap question never is, and the identifier filter
  is unchanged.
- `SITE_EVAL_ARMS` may set `RERANK_CANDIDATES`, `RERANK_IDENTIFIERS_ENABLED` and
  `RETRIEVE_MAX_CHUNKS_PER_PAGE`. Each must show in the night's rows or its comparison closes void,
  and the two rerank keys close not applicable while the candidate does not rerank. The
  reranker's URL, model and key can be set with `RERANK_ENABLED` off, so such an arm runs with
  serving unchanged ([example](eval.md#rerank-depth-arms)). A unit gains the counts
  `rerank_depth`, `reranked_identifiers` and `page_repeats`.
- The terminal response of a turn that reranked adds the counts `rerank_passes`,
  `rerank_scored` and, for an identifier question, `rerank_identifier_passes`
  ([agent](agent.md#1-endpoints)). A turn that did not rerank gains none of them.

Two changes apply to any search that reranks (`RERANK_ENABLED=true`), with no key:
- On a comparison question the reranker orders each side's hits and the sides take turns; a
  chunk both sides' searches returned goes to the side that ranks it higher. Before, the
  reranker's order alone decided. This does not guarantee both sides: when one side has few
  chunks of its own and the reranker prefers the other, a side can still have few or no places
  among the first hits, at any depth. Check comparison questions separately before keeping
  rerank on ([retrieval](retrieval.md#rerank-dispatch)).
- `RERANK_CANDIDATES` below the number of hits asked for no longer shortens the list: the
  unscored rest follows in fused order ([retrieval](retrieval.md#rerank-dispatch)).

Pool replay follows both, and its reranked rows now diversify over every scored hit, as live
search does, instead of the first ones returned: their numbers are not comparable with earlier
replays.

To back a key out, remove its line and re-run `airgap:deploy`. A release before this one refuses
`RERANK_CANDIDATES` above 100 and does not know `RERANK_IDENTIFIERS_ENABLED`: take both out
before going back.

Nothing is removed from the extension surface.

## 2026-12-22 A site can compare rerank depths and caps by ranking alone

New operator command `sh scripts/airgap/rank_sweep.sh`, started by a person; no key, default or
chart object is added, and a deploy never starts it. It ranks the questions the scheduled
evaluation stored (`--generated`), or the operator's own (`--questions FILE --state FILE`),
under rerank off and depths 50 to 300 with different caps, blends and the identifier key, and
prints how often the right passage is found and the `airgap.env` lines of the best setting.
`RERANK_ENABLED` may stay off; the reranker's URL and model must be set. The result is
ranking evidence only, not proof that answers improve ([eval](eval.md#rank-sweep),
[deploy](deploy.md#scheduled-site-evaluation)).

Nothing is removed from the extension surface.

## 2026-12-22 A site can send the answer model more of what retrieval already found

No default changes. With none of these keys set, this entry changes only the wider
`/v1/search` limit, the refusal and the points under "These apply with no key". [Which key to try first, how they interact and what each costs](deploy.md#evidence-supply).
- `RETRIEVE_MAX_CHUNKS_PER_DOC` accepts 1 to 100 (it was 1 to 10; default 5), and `/v1/search`
  accepts a `limit` up to 100 (it was 40).
- `ANSWER_SELECT_EXCERPT_CHARS` (new, measured, 100 to 8192, default 600): the characters of each
  candidate the selection call reads. Above 600, a selection prompt that does not fit
  `LLM_MAX_MODEL_LEN` makes no call: the turn packs the retrieval order and the response says
  `select_fallback: prompt_budget`. `SITE_EVAL_ARMS` may set it.
- `DENSE_QUERY_INSTRUCTION` (new, measured, unset keeps the release's sentence): the task sentence an
  instruction-aware embedding model reads before each dense query. Documents are embedded without
  it, so **no re-ingest is needed** ([tuning keys](retrieval.md#tuning-keys)).

**A new start-up refusal.** With `RESEARCH_MODE_ENABLED=true` (off by default), `ANSWER_HIT_LIMIT` must be
below `RESEARCH_MAX_PACKED_EXCERPTS` (24 unset); validate, the mapper and the agent refuse it
otherwise. Before, research mode ended without its first follow-up search. Raise the cap above the hit limit
before upgrading. Evaluation arms that raise the hit limit to the cap or over it are not
applicable at such a site until then.

These apply with no key:
- Research mode reads the neighbours of a follow-up's hits by that follow-up's own identifiers,
  with any number of rounds. With two or more follow-up rounds it also keeps places for the later
  ones and shows the planner the newest search's excerpts first, so a turn can make more planning calls.
- With `LLM_LENGTH_RETRY_ENABLED=true`, a streamed answer cut after only blank text is asked
  again, as a buffered one is.

To back a key out, remove its line and re-run `airgap:deploy`. A release before this one refuses
`RETRIEVE_MAX_CHUNKS_PER_DOC` above 10 and does not know the two new keys: take them out before
going back.

Nothing is removed from the extension surface.

## 2026-12-22 A chat keeps its topic past two short follow-ups, off by default

Site tunable `CHAT_FOLLOWUP_TOPIC_ENABLED` (off by default). With it on, a follow-up is also
searched as the latest earlier message that says what it is about, instead of the previous
one whatever it was; a follow-up holding only an identifier and pointing words ("and what about
IEA501I?") gets that search too. A question that names an identifier and asks something of its
own is searched alone, and so is a complete question that points at nothing earlier and shares
no word with the earlier one; the rule reads words, so a short new question can still be tied to
the old topic, as without the key ([agent](agent.md#follow-up-topic)). Unset, a follow-up is anchored on
the previous message as before (what else changed for searches is in the next entry). Take the key
out before going back a release. To try it, set the key,
re-run `airgap:deploy`, ask a question, then "why?", then "can you show an example?", and
check that the sources of the last answer are about the first question.

Nothing is removed from the extension surface.

## 2026-12-22 What a chat searches, logs and records changes without a key

- **Machine names are not completion codes.** In a chat follow-up, S390, S370 and S3270 are no longer
  read as an abend code. "and on S390?" is now a follow-up like any other: the earlier question is
  searched too, where before the message was searched alone (more Qdrant queries on such a turn).
- **A Hebrew question beside a long paste stays in the search.** A Hebrew line that asks something and
  holds a Latin name or message id is searched together with what the paste names (a word rule: a very
  short line can still be left out); before, only the
  paste's names were ([agent](agent.md#long-messages)).
- **Hebrew coding requests**, only where `QUERY_HEBREW_MARKERS_ENABLED=true` is already set: a Hebrew
  request to write, fix or explain code takes the coding prompt, as the English one does.
- **Every answer names its configuration.** The answer log line and the feedback record gain
  `settings_digest` and `corpus_build`, `/metrics` gains `rag_settings_info`, and the feedback report
  gains a group per digest ([agent](agent.md#settings-digest),
  [comparing two configurations](install_and_ops.md#compare-configurations)). A digest names no
  setting's value and holds no secret or address.

Nothing is removed from the extension surface.

## 2026-12-22 The answer prompt's block order is a site key

Site tunable `PROMPT_ORDER` (`retrieval`, the default, or `stable_cache`) sets the existing
`prompt_order` setting. `stable_cache` puts an instruction line first and the question after
the excerpts, just before the closing instructions ([agent](agent.md#4-prompt-assembly-and-budgets)).
Unset, this key moves nothing in a prompt. Take the key out before going back a release. Which order gives better answers is not measured:
compare two passes of the same questions per order before keeping a change.

Nothing is removed from the extension surface.

## 2026-12-22 Answers keep their citations and code; select_fallback with no key set

Responses change without a key ([agent §5](agent.md#5-citation-validation)):

- **Citations.** A listed citation that differs from exactly one supplied citation only in dash
  form, surrounding white space or closing punctuation validates as that one, and so does a
  supplied citation on the `Citations:` line itself. The answer log gains `cites_repaired`
  when there are any.
- **Code.** In `/v1/answer` and buffered chat a block's first line keeps its indentation and
  `cobol` and `sql` blocks stay in `answer` in their fences. A stream's text deltas are unchanged;
  `answer` and `script` in its last frame change the same way. A script fence inside a list item loses
  the fence's own indentation, and a fence with a blank after its tag is read as a script.
- **Candidate selection.** A reply with its array in a code fence, or before a full stop, is used.
  A turn whose selection call fell back carries `select_fallback` with or without
  `ANSWER_SELECT_TIMEOUT_S`, and an unusable reply logs
  `candidate selection failed (invalid_output); packing the retrieval order`. A client that
  rejects unknown response keys must accept `select_fallback` ([stage counts](agent.md#1-endpoints)).

Nothing is removed from the extension surface.

## 2026-12-22 The free places of an identifier question can be filled, and a comparison merged by evidence, by key

Both keys are off or at today's behaviour by default. With neither set, this entry changes only the
two corrections below; the day's other changes without a key are in the entries above.
- `RETRIEVE_IDENTIFIER_FILL_ENABLED` (measured, default false): a question that names an
  identifier first keeps, in their order, the hits of the search without the key that carry at
  least one identifier exactly as the question names it. The places they leave free go to the
  documented form of a numbered member (`IEASYSxx` for `IEASYS00`), then to the relaxed filter that
  already answers an empty exact search. When those first hits fill every place, the result is the
  one without the key. A chunk
  annotated only with other codes is never admitted, and a trap question is never filled. A list
  whose free places were filled goes through candidate selection with those first hits kept, which
  adds one search and one selection call to such a turn
  ([retrieval](retrieval.md#identifier-fill), [agent](agent.md#candidate-selection)). To try it,
  set it in a development deployment and ask a question naming a message and its completion code,
  or list `RETRIEVE_IDENTIFIER_FILL_ENABLED:true` in `SITE_EVAL_ARMS`: the terminal response of a
  filled turn carries `identifier_filled`, and a unit gains the count `filled`.
- `RETRIEVE_SPLIT_MERGE` (measured, `by_document` or `by_evidence`, default `by_document`): with
  `by_evidence` the two sides of a comparison take turns for two manuals each and the rest ranks by
  evidence ([retrieval](retrieval.md#multi-path)). To try it, set it and ask for the difference
  between two products; pool replay follows the key too.

Two corrections apply with no key:
- `X vs. Y` is split into its two sides like `X vs Y`.
- A reason code written as its own value in a question (`REASON CODE X'008'`, `RSN=X'008'`) no
  longer filters the search as a completion code. The prompt's resolved-code line still names it as
  one; changing that line awaits the maintainer's decision
  ([retrieval](retrieval.md#identifier-patterns)).

To back a key out, remove its line and re-run `airgap:deploy`. A release before this one does not
know either key: take both out before going back.

Nothing is removed from the extension surface.

## 2026-12-22 SMF30 and similar names are no longer read as members; identifier questions can use selection, by key

One correction applies with no key ([retrieval](retrieval.md#identifier-patterns)):
- A question's `SMF`, `SVC`, `CICS`, `IMS`, `MVS` or `ZOS` followed by two digits (`SMF30`, `SVC99`,
  `CICS56`) no longer filters the search to chunks that list that name as a member. Manuals mostly
  spell these in words ("record type 30"), and the filter left those chunks out. A question that names
  only such a name is now an ordinary question: `query_kind` is `nl`, both search legs weigh as
  for any other question, the reranker (when on) and candidate selection run,
  and its neighbours are added without the identifier rule. That is one selection call more on such a
  turn at the default settings. Beside a real identifier, only that identifier filters. As a follow-up
  such a question is still searched alone; an earlier question that names only such a name is no
  longer pinned when the next one is anchored to it.
- The name stays a member when it is written as one: `SYS1.PROCLIB(CICS01)`, `member CICS01`. In a
  message over 2,000 characters (`query_max_chars`) the search holds the name alone, so there the form with the
  library does not keep it a member.
  `IEASYS00`, `PROG01`, `SMFPRM00` and every other stem are read as before.
- With `IDENTIFIER_LOOKUPS_ENABLED` on, such a name in a long message gets no lookup of its own and
  is not named in the line about identifiers without an entry.

Stored data and the extraction rules version are unchanged: no ingest run is needed.

New key, off by default; unset, it changes nothing:
- `ANSWER_SELECT_IDENTIFIERS_ENABLED` (measured, default false): with `ANSWER_SELECT_ENABLED` on, a
  question that names an identifier goes through candidate selection when its list is full. Each place
  goes only to a hit that carries the same named identifiers as the hit that held it, so a chunk that
  carries the identifier is never replaced by one that does not. A trap question, an anchored
  follow-up, and a code no stored field can match keep the bypass, and so does every such question
  when `ANSWER_HIT_LIMIT` is at or above `ANSWER_SELECT_CANDIDATES`. A list whose free places
  `RETRIEVE_IDENTIFIER_FILL_ENABLED` filled is chosen from as that key already does, whether or not
  this one is on. With `RERANK_IDENTIFIERS_ENABLED` both searches of the turn are reranked. Such a turn
  makes one more search and the selection call
  ([agent](agent.md#candidate-selection)). To try it, set it in a development deployment and ask a
  question naming one message that many chunks mention, or list
  `ANSWER_SELECT_IDENTIFIERS_ENABLED:true` in `SITE_EVAL_ARMS`: the terminal response of a turn that
  made the call carries `select_identifier_calls`, and a unit gains the count `selected_identifiers`.

To back the key out, remove its line and re-run `airgap:deploy`. A release before this one does not
know it: take it out before going back.

Nothing is removed from the extension surface.

## 2026-12-22 A question about a whole manual can read the manual's first chunks, by key

With the key unset, requests, prompts, answers and response keys do not change. One recorded value
does: the settings digest on answers' log lines and feedback records is a new one, as with any
release that adds a counted setting ([agent](agent.md#settings-digest)).
- `ANSWER_DOCUMENT_FRONT_CHUNKS` (new, measured, 0 to 128, default 0, off): a question that names
  exactly one stored document by its number, and no message id, member, system or abend code, or
  name in capitals that is not in that document's title, product, version or vendor, gets the
  document's first chunks in reading order beside its ranked hits. They take only the prompt room
  the other excerpts leave (in a chat, before turns older than the previous exchange), are cited
  like any excerpt, and add one Qdrant read and no model call
  ([agent](agent.md#document-front), [deploy](deploy.md#document-front)). A return or reason code
  given as a plain number and a parameter typed in lower or mixed case are not recognised: such a
  question still gets the front chunks. With the key set, the terminal response of a question that
  names one document carries `front_added`; a client that rejects unknown response keys must
  accept it.
- **No re-ingest is needed** on a generation that stores the reading position. On an older one
  the key adds nothing.
- To try it, set 20 in a development deployment and ask what a manual covers, naming its number.
  Whether answers improve is not measured, and `SITE_EVAL_ARMS` cannot set the key: the
  evaluation's question writer is not shown a document's number.

To back the key out, remove its line and re-run `airgap:deploy`. A release before this one does
not know it: take it out before going back.

Nothing is removed from the extension surface.

## 2026-12-22 A timed-out count of a large prompt no longer stops counting for ordinary prompts

A prompt is large from 128 KiB of text ([large prompts](agent.md#large-prompt-budget)).

One change applies with no key set. When the token count of a large prompt times out (a read or
write timeout, or HTTP 408 or 504), the agent stops counting large prompts for the next 60 s and
still counts smaller ones; before, it counted none. So in that minute the endpoint gets count
requests for smaller prompts that it did not get before, and such a prompt can now be verified:
its `budget_verified` can be `true`, excerpts or older turns can be trimmed because the measured
count is higher than the estimate (or the prompt refused with `422` when nothing can be trimmed), and
its output cap follows the measured count. The agent's
warning for such a timeout keeps its text, so it does not say that only large prompts are estimated
in that minute. A timeout on a smaller prompt, and any
other failure, still stops counting for all, so an endpoint that hangs is asked at most twice in a
window instead of once. No timeout, window length, default or prompt wording changes, and until a
large prompt's count has timed out every request is as before.

Two changes need `LLM_LARGE_PROMPT_BUDGET_ENABLED` (new, measured, default false):
- Where a completion counts prompts (an endpoint without `/tokenize`, or
  `LLM_TOKEN_COUNT_SOURCE=completion_usage`), a large prompt is not counted when its size in bytes
  proves that it fits with its output cap. The answer request is the one a count would
  have led to; its `budget_verified` is `false`, because no server measured it.
- An answer prompt of any size that was not counted, and whose size in bytes leaves less room than
  the full output cap but at least half of it, is sent with that room as `max_tokens`; without the
  key it is sent with none. An answer longer than that room then ends as `finish_reason: length`.
  With less room than half it still carries no cap, so on a window that a prompt's bytes nearly
  fill or exceed, an answer whose count failed still relies on the endpoint's own limit.

With the key on, `LLM_MAX_MODEL_LEN` must not exceed the window the endpoint serves: a prompt that
is not counted is not trimmed to a smaller one. To try the key, set it in a development deployment
whose endpoint has no `/tokenize` and ask a question with a large `ANSWER_HIT_LIMIT`: the count
request for a proven prompt is gone from the endpoint's log and the answer request keeps its
`max_tokens`. It is not a `SITE_EVAL_ARMS` key.

To back the key out, remove its line and re-run `airgap:deploy`. A release before this one does not
know it: take it out before going back.

Nothing is removed from the extension surface.

## 2026-12-22 The docs Pipe can state a user's groups to the agent, off by default

- With the chart value `groupStatement.secretName` set, the docs Pipe sends the names of the user's
  Open WebUI groups with each question, signed for that question, and the agent checks them
  ([user groups](agent.md#user-groups)). By itself this permits nothing and changes no answer.
- With the value empty, the default, both pods and every request are as before. The installed docs
  Pipe is a new file, so `airgap:deploy` installs it again.
- Going back to a release before this one: remove `groupStatement` from your values first; that
  release's chart does not know it.

Nothing is removed from the extension surface.

## 2026-12-22 Several reasoning models, each with its settings in one file, models.yaml, by key

With `LLM_MODELS_FILE` unset this entry changes three things: a `models.yaml` that lies beside the
operator file is refused, because it would not count; an API request that carries the new field
`model_id` is refused, because no model has an id; and every `settings_digest` is a new value, because
more settings are counted, so digests from before this release match none after it. The rendered manifests are the same but for the
source of the Open WebUI Pipe and its digest; the requests to the model and the prompts are the same.

- `LLM_MODELS_FILE` (default unset): the name of a `models*.yaml` file beside `airgap.env` that holds the
  reasoning model's id, readable name, served name, window, reserves, efforts, request form, image
  support and evidence depth ([models file](deploy.md#models-file)). Start from
  `models.yaml.example`. While it is set those settings are refused in `airgap.env`, and every stage
  that reads the operator configuration needs PyYAML on the host.
- The task command line does not carry the key: set it in `airgap.env` or the environment.
- With the key set, `airgap:validate` and `airgap:deploy` print the model's settings, what changes
  against the running agent, and whether the model server reports a window (`max_model_len`) at least
  as large as the configured one. A larger configured window stops the deploy; without that report, a
  gateway's own token limits included, the window is shown as not verified.
- With the key set, answer logs, feedback records and the feedback report carry `model_id`.
- The file may hold up to five models, and one agent serves the enabled ones
  ([agent](agent.md#served-models), ADR-0025, proposed). The first is the default and keeps the Open WebUI entries of
  today; each further one adds one entry, "Rosetta – <label>", and one for each of research and tool
  research that its settings name. An admin must grant each new entry to the docs group once. A model must be in the file and allowed by the gateway key.
- `max_concurrent` of a model limits how many requests a replica answers with it at a time, inside
  `REQUEST_MAX_CONCURRENT`. The limits towards z/OS, Splunk and GitLab are shared by all models.
- Two served models with the same label are refused. The agent listens before the token count checks of
  the models after the first have ended, and estimates their counts until then. The scheduled site
  evaluation starts its agent with the first model only.
- With more than one model the agent asks the endpoint's model list once a minute, and `/healthz` and
  the smoke test show what it says of each. The gateway probe asks every model;
  `probe_gateway.py --model-id` asks one.
- `reasoning.quick` and `reasoning.thorough` of a model name the effort of those two depths. Auxiliary calls
  keep the lowest effort the model lists.
- `tools` of a model limits the live tools it may use, among those the site allows; an empty list gives
  it none. A further model that names a listed tool adds a tool-research entry. A tool the site does not allow is
  refused by validate, `airgap:config check` and the deploy, not by ingest or the generations commands. The deploy prints for each
  model how to qualify its tools, and nothing stops a model that has not passed; `qualify_tools.sh` takes `--model-id`, and its receipt names the model.
- `modes` of a model limits research and coding mode in the same way, `temperature` sets its answer
  temperature, and `enabled: false` keeps its settings in the file without serving it. `description` is a
  line that the deployment prints; Open WebUI does not show it.
- `/v1/answer` and `/v1/chat*` take `model_id`, a model's id in the file; another id is refused with
  `model_not_served`.

To try it, copy the example, keep the models you serve, move the model settings into it, set the key and run
`airgap:validate`. To back it out, move the settings back into `airgap.env`, remove the key and the
file, and deploy again. A release before this one does not know the key.

Nothing is removed from the extension surface.

## 2026-12-22 z/OS and GitLab reads redact more forms of logon secrets

No key turns this on or off: it extends the redaction these reads already had, and a deployment with
both z/OS reads and the GitLab gateway off sees no change. Text the z/OS bridge returns from a data
set or a job log now also has `[REDACTED]` in place of logon secrets that batch input writes without
a password keyword ([agent](agent.md#source-observations-live-zos-state) lists the recognised kinds
under the bridge's screening) and in place of VSAM and ACF2 password operands. A password operand is
now redacted up to its closing bracket: every value of a list, a value whose quotes are doubled inside
a quoted JCL value, and values on up to five further cards of a continued statement. The GitLab
gateway applies the same logon rules to file text, search matches, diffs, titles, descriptions, notes
and job logs ([team tools](team-tools.md#gitlab-gateway)), and redacts literal password operands of
RACF, ACF2, Top Secret, TSO and IDCAMS commands there. What an operator can notice:

- Inside a recognised logon a user id, a port or a sequence number can be redacted with the secret,
  and so can a line that only looks like part of a logon. A logon at the start of the
  input of an FTP client step keeps only the first word of its first line, which may be a host or a
  user id. The recognised
  subcommands after the logon stay as they were.
- Each line of a redacted value has its own `[REDACTED]`, so the number of lines stays the same. A
  continuation mark or a card number behind a value goes with it.
- In GitLab text a rare line of ordinary source can be redacted too, mostly the first line of a
  search match or a line of a diff, where the lines around it are not known. A value that only names
  a variable stays, and line numbers stay right.
- The last part of a windowed z/OS job log can start a few lines later inside the extra text the
  bridge reads for this purpose, so that no value is shown apart from what marks it as a secret.
- A prompt that carries such a line carries `[REDACTED]` there, so an answer cannot quote the secret.
  The source on z/OS or in GitLab is only read, never changed.

It recognises a closed list of common utilities. The sign-on commands of other subsystems and products
and abbreviated keywords are among what it does not recognise: a password in a data set or a repository
these tools may read is still best moved out of it. No setting, prompt text, stored chunk or rules
version changes, and no re-ingest is needed.

Nothing is removed from the extension surface.

## 2026-12-22 A long chat is summarised instead of cut, by key

`CHAT_COMPACT_AT_TOKENS` (32000 to 1000000, unset: off), a new measured site tunable: a chat is kept
whole until an answer's prompt reaches that many tokens. After that answer the reasoning model writes
a summary of the older messages, the newest stay word for word, and the chat goes on
([agent](agent.md#chat-auto-compact)).

- One key sets both sides: while it is set, `CHAT_MAX_TURNS` and `CHAT_MAX_PRIOR_TURN_CHARS` have no
  effect, and the size limit of a chat in the agent and in the docs Pipe rises to 8 characters a
  token. `airgap:validate` refuses a threshold that `LLM_MAX_MODEL_LEN` cannot hold beside the output
  and thinking reserves and names the highest that fits.
- The summary is stored in the chat, folded under one line at the end of the answer that caused it.
  It is never a citation source. If it cannot be written, the answer stands and one line says so.
- No question that is answered with the key unset is refused with it set. When a long question and
  live reads fill the window, the last exchange is shortened first, then the summary; an answer
  written without the whole summary says so in one line.
- The model is asked at its lowest offered effort. A summary cut by the length limit is asked for once
  more with more room; if it is cut again, the newest messages it was given stay word for word.
- Under the summary the agent lists names that people and answers used themselves. The list leaves out
  passwords by where they stand and names found only in pasted logs. It is a help, not a guarantee.
- A password that the model copied into its summary is replaced by `(credential removed)` where a
  password operand, a logon line or a sentence about a password announces it. Others can stay.
  Ordinary operands such as `KEY=` keep their values.
- In Open WebUI the answer, its sources, verdict and reference are shown before the summary starts,
  so Stop during the summary loses the summary only. The rating Action finds the reference before a
  summary too, so `airgap:deploy` installs a changed Action.
- A tool-research answer and a buffered one write the summary only in the time their own deadline has
  left; with under 30 seconds left a later answer writes it.
- A stream client sees, after the finish chunk of such an answer, `compacting` progress frames and one
  more content delta before `[DONE]`. An answer that is followed by a summary holds its admission slot
  until the summary is written.
- To try it, set a low value (32000) in a development deployment, hold a long chat and watch for the
  line; the `chat_compact` log line has the counts. No arm of the site night can show the key. How well
  summaries keep a real chat's facts is not measured.

With the key unset, prompts, requests, responses and stream frames are unchanged, with two exceptions:
a chat that already holds such a summary, or a line about one, has it taken out before the answer is
built; and an earlier message without text of its own is passed over, where it failed the question.

To back it out, remove the line and re-run `airgap:deploy`. A release before this one does not know the
key, so take it out before going back, and its Pipe sends stored summaries as chat text.

Nothing is removed from the extension surface.

## 2026-12-22 Live tools are permitted by group, and the z/OS name lists can be left to the security product

With Splunk, GitLab and z/OS reads all off, the default, every request, prompt and manifest is as
before, except that a key named in the `- removed` lines below is refused. With a source on, act before
you deploy ([who may use a live tool](deploy.md#tool-groups)):

- **Three new keys.** `SPLUNK_TOOL_GROUPS`, `GITLAB_TOOL_GROUPS` and `ZOS_TOOL_GROUPS` name the Open
  WebUI groups whose members may use a source. Unset permits nobody, so `airgap:validate` and
  `airgap:deploy` refuse a source that is on without its key, before any change. Each key must hold every
  `OPENWEBUI_OIDC_ADMIN_ROLES` value; sign-in may be wider.
- **The agent asks on every read.** It permits a source only to a user whose signed group statement
  names one of the groups. Everybody else gets the documentation answer; tool research that has no tool
  left for the user says so in one fixed line. A refusal is logged as `tool_permission` with the source
  and a fixed reason, never with a group name.
- **A new Secret.** Create `rag-group-statement` (key `statement-key`) first. Validate and deploy refuse
  it missing, malformed, or equal to a value in another Secret that `airgap.env` names.
- **Team models.** A Team model's tool server is granted to the same groups, by name: the Open WebUI
  pod looks up their ids when it starts, and a name with no group or with two grants nothing.
  `TEAM_MODEL_EGRESS_CIDRS` set turns the Team model on, as today. Left empty while tool research lists a
  tool of each gateway that is on, there is no Team model and Open WebUI cannot reach a gateway.
- **Chat sharing.** While a source is on for only some of the sign-in roles, the chart refuses
  `openwebui.chats.share` and `openwebui.chats.shareWithAllUsers`, and the proxy refuses share links,
  also those made before.
- **z/OS lists.** `ZOS_READ_DATASET_ALLOWLIST` and `ZOS_READ_JES_JOBNAME_PREFIXES` also take the one word
  `security-product`: no list, and the z/OS user's own permissions decide
  ([no lists](deploy.md#zos-no-lists)). An empty value is refused as before, and an existing list keeps
  its meaning. Without a data set list the bridge stops sending new names after repeated refusals.
- **A refused z/OS logon stops all logons.** The bridge used to try again every 15 minutes, which could
  get the shared user suspended. Now it sends none until an operator corrects the Secret and replaces the pod; the pod
  shows not Ready meanwhile ([what to do](deploy.md#zos-logon-stop)). Each logon is counted before it is sent, so
  a container stopped during one keeps the count; two such logons in a row also stop, and the log line says which it was. `MCP_FTP_LOGON_COOLDOWN_S` is gone; the chart never set it.
- **`/v1/answer` no longer reads z/OS.** It has no signed-in user. The chat routes keep the read.

Going back to a release before this one: first take the three `*_TOOL_GROUPS` keys and the word
`security-product` out of `airgap.env`, or use the file saved before the upgrade. The earlier
`airgap:validate` and `airgap:deploy` stop at `ZOS_TOOL_GROUPS` with `E_ZOS_UNKNOWN_KEY`, also with z/OS reads
off. Then put the lists and the four removed keys back and deploy; that release refuses to run a source
without them.

- removed `airgap_env_keys:ZOS_READ_APPROVED_ROLES`; replaced by `ZOS_TOOL_GROUPS`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:SPLUNK_GATEWAY_APPROVED_ROLES`; replaced by `SPLUNK_TOOL_GROUPS`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:GITLAB_GATEWAY_APPROVED_ROLES`; replaced by `GITLAB_TOOL_GROUPS`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:TEAM_TOOLS_GROUP_ID`; replaced by `SPLUNK_TOOL_GROUPS`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `chart_values:mainframe-rag:zosRead.approvedRoles`; replaced by `tunables.agent.ZOS_TOOL_GROUPS`; migration: refusal in `scripts/airgap/map_values.py`
- removed `chart_values:mainframe-rag:teamTools.splunk.approvedRoles`; replaced by `tunables.agent.SPLUNK_TOOL_GROUPS`; migration: refusal in `scripts/airgap/map_values.py`
- removed `chart_values:mainframe-rag:teamTools.gitlab.approvedRoles`; replaced by `tunables.agent.GITLAB_TOOL_GROUPS`; migration: refusal in `scripts/airgap/map_values.py`
- removed `chart_values:mainframe-rag:teamTools.groupId`; replaced by `tunables.agent.SPLUNK_TOOL_GROUPS`; migration: refusal in `scripts/airgap/map_values.py`

## 2026-12-22 Excerpt numbers in the answer text, off by default

With the key unset, prompts are unchanged, and chat answers change only as the next entry says; the
settings digest in logs, metrics and feedback records changes, because the settings it covers have
one more key.
`ANSWER_EXCERPT_NUMBERS_ENABLED` (new, measured, `true`/`false`, default false) is a site tunable of
the agent
([agent](agent.md#excerpt-numbers), [deploy](deploy.md#excerpt-numbers)). With it on:

- The closing block of the answer prompt asks for the excerpt's number after each statement and
  still asks for the `Citations:` section, which is made and validated as before.
- A reader sees `[#3]`. A number that names no supplied excerpt is shown as
  `[17: not a supplied excerpt]` and counted in the answer log (`excerpt_numbers_unsupplied`).
- A chat answer lists what its numbers name, marked as not checked, before the `Citations:` list.
- The numbers are taken out of earlier answers in a chat prompt and in a state of play.
- Only a number that stands as a reference changes; an index such as `TBL[3]` and what looks like code
  stay as the model wrote them.
- An earlier answer that held nothing but numbers is left out of the next prompt.

To try it, set it in a development deployment and ask the same questions with and without it, or
list `ANSWER_EXCERPT_NUMBERS_ENABLED:true` in `SITE_EVAL_ARMS`; that comparison shows whether citing
suffers, not whether the numbers are right ([eval](eval.md#excerpt-number-arm)). To back it out,
remove the line and re-run `airgap:deploy`. A release before this one does not know the key: take
it out before going back.

The answer evaluation now reads `[#3]` in an answer as `[3]`; only an answer that holds the shown
form with the key off is read differently than before. The Open WebUI function also hides a line of
the model's own `Citations:` section that opens with the shown form, as it hides one with `[3]`.

Nothing is removed from the extension surface.

## 2026-12-22 A plain excerpt number no longer links to another source

This changes some chat answers with no key set. A model sometimes writes the number of an excerpt,
`[3]`, after a statement. Open WebUI linked it to the third entry of its own source list, which can be
another source, and hid a number past the end of that list
([agent](agent.md#plain-excerpt-numbers)). In a chat answer now:

- A number that stands as a reference and labels a supplied excerpt is shown as `[#3]`, or
  `[#3, #5]` for two, and is no link. A reference stands at the start of a line, after a blank or an
  opening bracket, or after another reference.
- Everything else stays as the model wrote it: code, an index such as `TBL[3]`, a number directly
  after a word or a full stop, a number on a line indented by four or more blanks (a nested list),
  and a number that labels no supplied excerpt. Open WebUI may still link these.
- A list of small numbers in plain text outside code marks, such as `steps: [1, 2]`, reads like a
  reference and is shown as `steps: [#1, #2]` when both label a supplied excerpt.

A number that linked to the right source is no link now either. The `Citations:` list, its check, the
source cards, the rating and `/v1/answer` are unchanged. Prompts are unchanged, but for a `[#3]` that
the model itself wrote in an earlier answer, which enters the next prompt as `[3]`. The answer
text does not say what `[#3]` names; the source panel shows `[3]` before a source whose first
supplied excerpt it is, and `ANSWER_EXCERPT_NUMBERS_ENABLED` adds a list. Answers already stored in
a chat keep their old form and links. There is nothing to set; to go back, deploy the release before.

Nothing is removed from the extension surface.

## 2026-12-22 With several models, long chats and live tools follow the model that is asked

- With `LLM_MODELS_FILE` set, `CHAT_COMPACT_AT_TOKENS`, `LLM_LARGE_PROMPT_BUDGET_ENABLED`,
  `ANSWER_DOCUMENT_FRONT_CHUNKS` and `ANSWER_EXCERPT_NUMBERS_ENABLED` are fields of a model (`compact_at`,
  `request.large_prompt_budget`, `evidence.document_front`, `evidence.excerpt_numbers`) and are refused in `airgap.env`.
- Each model summarises a long chat at its own `compact_at`, and writes the summary itself. The size limit
  of a chat, for every model with `compact_at`, follows the largest one.
- A chat changed to a model with a smaller threshold is answered from the newest messages that fit, says that earlier ones
  were not sent, and is summarised after that answer. Changed back to the larger model, the chat is
  sent whole again while it is under that model's threshold ([agent](agent.md#chat-auto-compact)).
- With `CHAT_COMPACT_AT_TOKENS` set, also with one model, a response whose prompt had no room for older
  exchanges carries their number as `turns_omitted`, and Open WebUI shows "Earlier messages in this chat were not sent".
- A live tool needs both the model's `tools` and the user's groups ([agent](agent.md#tool-groups)). The line "Live tools
  are not permitted for your account" is shown only where the model has a live tool.
- Excerpt numbers can be on for one model and off for another in the same chat. A model with them on gets
  the earlier answers and the summary without numbers; one with them off gets the earlier answers as their models wrote them,
  without the list and the words of the option ([agent](agent.md#excerpt-numbers)).

With none of these keys set, nothing in this entry applies, except that a list or words of the excerpt-number
option that an earlier answer still holds no longer enter the next prompt.

To back it out, remove `compact_at` and `excerpt_numbers` from the models and deploy again.

Nothing is removed from the extension surface.

## 2026-12-22 A question can use the user's or the department's model key, off by default

- `CALLER_MODEL_KEYS_ENABLED` (operational, default false): with `true`, the reasoning-model calls of a
  question carry the LiteLLM key the user entered in the Rosetta settings of Open WebUI, else the key of
  the user's department, and never the site's. A user with neither, or with a key LiteLLM refuses, gets
  a text that says what to do. Open WebUI then stores Function settings encrypted and calls the agent
  over TLS ([deploy](deploy.md#caller-model-keys), [contract](agent.md#caller-model-keys)).
- `DEPARTMENT_KEY_GROUPS` (operational, unset by default): which Open WebUI group uses which entry of
  the Secret `rag-department-keys`. It needs the switch above and Open WebUI, and turns the signed group
  statement on, whose Secret `rag-group-statement` you create first.
- The switch needs an `https://` address of the reasoning model (`LLM_BASE_URL` or `GATEWAY_BASE_URL`).
  With `http://`, `airgap:validate`, `airgap:deploy` and the agent's start refuse it.
- With neither set, both pods and every request are as before. The installed docs Pipe and rating
  action are new files, so `airgap:deploy` installs them again.
- To try it: in a development deployment set the switch, ask a question without a key and read the
  text, enter a key under Controls, Valves, Functions, Rosetta and ask again. The agent's log line of the
  turn says `"model_key": "personal"`.
- Going back to a release before this one: take both keys out and deploy first. Keys that users saved
  stay in Open WebUI's database, encrypted; revoke them in LiteLLM.

Nothing is removed from the extension surface.

## 2026-12-22 Passages stay with their own section and identifier; one rebuild of the index

This release changes the extraction rules, so the index is built once more. There is no key for
the corrections; what changes in answers after the rebuild:

- **Continued entries.** A manual prints a message id or completion code once, at the start of its entry.
  The later parts of a long entry (system action, operator and programmer response, reason codes) now
  carry the id too. A question that names `ABC123I` or `S0C4` used to leave them out; now it
  reaches them. This holds for PDF manuals with an outline. Where a passage may belong to another entry
  or subject, and in text documents, it carries no id, as before
  ([ingest](ingest.md#4-chunking-chunkpy)).
- **JES3, JES2 and XL C/C++ messages.** `IAT6140`, `$HASP395` (also written `HASP395`) and `CCN3012` are
  read as message ids, in the manuals and in questions, with or without a severity letter
  ([patterns](retrieval.md#appendix-a--identifier-patterns)). A question that names one is now answered from
  the passages that carry it. Give the id as the manual prints it: a severity letter that the manual does not
  print makes another id.
- **A message and a completion code in one question.** For a pasted line such as `ABC450I PAYROLL STEP1 -
  ABEND=SB37`, the passages of the message and those of the code are now both found when no passage carries
  both. A job, step or data set name in the line (`STEP01`) changes nothing in that. This one is in the
  search, not in the index; it still starts with the rebuilt index, because the new release answers from no
  other. Every other question, also one that names a parmlib member beside a message or a code, is searched
  as before
  ([filters](retrieval.md#2-prefetch-and-filters)).
- **Text above a heading.** When a section ends on the page where the next one starts, its last lines were stored
  and cited under the next heading: the operator response of one message under the message after it. They now
  stay with their own section. Citations change with it: such a passage names its own section, and its page
  range includes the shared page. Where the page does not print the next title clearly, the page stays as it was
  ([ingest](ingest.md#4-chunking-chunkpy)).
- **Index pages.** The printed index of a book (words with page numbers) is no longer stored, so a search no
  longer finds it and it takes no place among the results. This needs an `Index` bookmark with at least three
  letter headings below it, and pages that read as an index. Notices, comment forms and an appendix behind the
  index are stored, under the index's heading when they have no bookmark, and so is every page in doubt. Still
  not stored, as before: contents pages and other skipped front matter, running heads and feet, page numbers.
  Text documents have no index rule ([the exact rule](ingest.md#4-chunking-chunkpy)). The ingest log has a line
  `"action":"index_pages_left_out"` per manual with the number of pages and the first and last of them; the
  `done` line has the total.
- **Page numbers.** Only the page's own number is removed. The numbers of a table at the foot of a page, such
  as return codes, stay in the text.
- **Headings.** A topic whose title ends in "index" or "notice", and a topic whose long title wraps on a page
  shared with others, is stored and cited under its own title, no longer under the one before. When the page
  does not show clearly where the title stands, the page stays whole, as before.
- **Page breaks inside a line.** The words on both sides of a form feed no longer run together.

What to do: one rebuild with `INGEST_REINGEST=true`
([upgrade across a rules change](install_and_ops.md#upgrade-across-a-rules-change)). The whole day, in this order:

1. Before the build: check the free disk for two generations and the added memory (the entry on headings without
   text). Leave every file where it is: a manual that moves to another folder or gets another vendor, product or
   version before or during the rebuild stops it after all the embedding (the entry on document numbers says how to move one later).
2. In `airgap.env`: `OPENOBSERVE_RETENTION_DAYS`, if you want to keep more than 14 days of traces and metrics.
   The deploy deletes older ones for good.
3. Check `admin-api-key` in the Open WebUI Secret (the entry on temporary chats), any other client of Qdrant
   (the entry on its ports), and `limits.max_concurrent_total` and `default_earliest` in the Splunk gateway's
   configuration.
4. `airgap:validate`, then the build. `revision collision` at its start means two files with one document number.
5. The switch and the deploy. Then take `INGEST_REINGEST` out.
6. With `splunk_search`, a GitLab read or a z/OS tool listed: when the gateways and the bridge are Ready, run
   `oc -n "$NAMESPACE" rollout restart deploy/rag-agent` once, and wait for
   `oc -n "$NAMESPACE" rollout status deploy/rag-agent`. The agent reads their tool lists only at its start.
7. `sh scripts/airgap/prove.sh`, then the tool qualification once for each model.

About the build itself:

1. To keep the embedding work that can be kept, set `INGEST_DENSE_REUSE=reuse` for this build. Expect that about
   half of the passages are embedded again: those whose text or heading changed, or that got a new chunk id.
   Without the key all of them are; the `action: dense_reuse_done` line gives the counts.
   It needs a serving index that stores the dense-input digest; from an older one the run embeds everything
   and its first `action: dense_reuse` line says why.
2. To see the share for your own manuals first, run the rebuild in a test namespace with
   `INGEST_DENSE_REUSE=report`. That run costs a full embed, as without the key, and logs what `reuse` would have saved
   ([dense reuse](deploy.md#dense-reuse)).
3. Take `INGEST_REINGEST` out again after the switch. A second forced rebuild under the same rules reuses nothing:
   it embeds every passage again, also with `INGEST_DENSE_REUSE=reuse`.
4. Do not use chunk ids that were saved from an earlier index, in notes or as `gold_chunk_ids` of evaluation
   questions. An id is made from the source, the heading, the page and the position, so most saved ids still exist,
   but many now name another text: a list of expected ids then scores against the wrong passages, without an
   error. Generate or mark those questions again on the rebuilt index before comparing a night's rows with an
   earlier one.

Until the switch the running release answers from its own index as before. An agent never answers from an
index built by other rules: it does not start on it, or answers with the fixed 503
`representation_unavailable`. So the new identifiers never filter an old index, and going back means the
alias first and then the earlier release, as the upgrade guide says.

Nothing is removed from the extension surface.

## 2026-12-22 Every document stores an access label, which protects nothing yet

- Every stored chunk has `access_label`. It is `everyone` unless `access-labels.conf` in the corpus root
  gives the document's folder another label ([ingest](ingest.md#access-labels),
  [operator steps](install_and_ops.md#adding-documents)).
- **No search, answer, page read or listing looks at the label.** Every user still reads every document in
  the index. Restricted documents stay out of the corpus until a later release limits them.
- The field changes the extraction rules, so the first ingest of this release is a `--reingest`
  (`INGEST_REINGEST=true`). With `INGEST_DENSE_REUSE=reuse` the label itself causes no new embedding.
- Later, a changed label needs an ordinary ingest: a copy of the serving generation, no embedding.
- A listed folder that is missing or holds no document any more stops the ingest before any write: correct
  the file when you move documents.
- There is no operator key. Without the file ingest is as before but for the default label.
- Going back to the release before: its agent refuses a generation of these rules, so put its own
  generation back first, as after any rules change.

Nothing is removed from the extension surface.

## 2026-12-22 Qdrant's ports are closed to every pod that is not a client or a peer

- `airgap:deploy` now also creates `NetworkPolicy/rag-qdrant-ingress`, on by default with the agent's
  policy (`AGENT_NETWORK_POLICY`). Qdrant's 6333 and 6334 answer only the agent, ingest, generations and
  site evaluation pods of the release's namespace, and the peer port 6335, which asks for no key, only
  the other Qdrant peers ([rules](deploy.md#qdrant-networkpolicy)).
- Before you deploy, look for anything else that connects to Qdrant directly: a platform scrape of its
  `/metrics`, a tool in another namespace, a maintenance pod of your own. Give a maintenance pod the
  label `app: ingest`, and the others a policy of the site's own; the section above has the text of one.
- Port-forwards, `oc exec` into an agent pod, ingest, the generations commands and a rolling restart of
  Qdrant work as before. No pod restarts because of the policy.
- To back it out: set `AGENT_NETWORK_POLICY=false`, which also removes
  the agent's policy and is refused with the feedback service, z/OS reads or live tool research on. To leave this
  release, follow [going back](install_and_ops.md#going-back): the alias first, then the release before.

Nothing is removed from the extension surface.

## 2026-12-22 The scheduled site evaluation can be deployed

- With `SITE_EVAL_ENABLED=true` the API server refused the `rag-site-eval` CronJob, because one condition of its
  pod failure policy had no `status`. `airgap:deploy` then stopped halfway: the agent already had its new settings,
  and the steps after the Helm release did not run. The chart now states the value.
- With the key off, its default, nothing changes. After a deploy that stopped this way, deploy this release, or
  take the key out and deploy again.

Nothing is removed from the extension surface.

## 2026-12-22 A site template's default_earliest is shown to the agent's planner

- When a template marked `offer_to_agent` has `default_earliest` in the gateway configuration, the planning
  prompt now says after that template's window `Use "earliest": "-4h" unless the question needs a longer
  window.`, with the value you wrote. Before, the key had no effect on the agent's searches.
- **If you already set the key on such a template, its planning prompt changes with this release.** Check
  that the value is the start most questions need, or remove the key. A template without it
  keeps every byte; the built-in `-1h` is not shown.
- The model still states `earliest` and `latest` in every search, and a question can ask for a longer
  window up to `max_window_s`.
- Restart the agent once the gateway is Ready: it reads the templates only at its start. This key
  needs no new tool qualification run, since the run does not play a site's own templates
  ([deploy](deploy.md#splunk-agent-site-template)).

To go back, remove the key and restart the gateway and the agent.

Nothing is removed from the extension surface.

## 2026-12-22 Temporary chats are no longer kept in the feedback store

- With `FEEDBACK_ENABLED=true`, the question and answer of a turn in an Open WebUI temporary chat were stored
  like any other. From this release they are not. The answer shows no "Answer reference" line, and the rating
  buttons say that it cannot be rated. Ordinary chats are recorded and rated as before.
- **Turns of temporary chats recorded by earlier releases stay in the store** until they are older than
  `FEEDBACK_RETENTION_DAYS` (default 180). Nothing in a record says which chat it came from, so they cannot be
  found and removed on their own. Exports, backups and volume snapshots taken before hold them too.
- **Before the upgrade, check that the Open WebUI Secret still holds `admin-api-key`.** Without it the deploy
  succeeds, prints `docs Pipe NOT installed` and leaves the old Pipe in place. Until the new Pipe is in, the
  new agent records no chat turn at all, ordinary ones included, because the old Pipe does not say which chats
  are temporary. The answers themselves are not affected, but what was not recorded cannot be added later.
- The agent shows that state: a warning in its log that starts `chat turns are answered but not saved in the
  feedback store` (at the first such turn, then at most once an hour with their number), and the outcome
  `unstated` on `rag.feedback.records`. To end it, add the key and run `airgap:deploy` again.
- A script that calls `/v1/chat` directly gets the same answers but no record, unless it sends the header
  `X-Rosetta-Chat: ordinary`. `/v1/answer` is recorded as before.
- A site that enforces temporary chats (`openwebui.chats.temporaryEnforced`) collects almost no records or ratings.
- Going back to an earlier release: until its own Pipe is installed again, a temporary chat is refused as invalid.
  After that, that release records temporary chats again.

Nothing is removed from the extension surface.

## 2026-12-22 The planner is told to search one day of SMF records first

- With `splunk_search` listed, the planning prompt now says of the built-in searches' `days`:
  `Use 1 unless the question needs a longer window; if nothing is found, search again with more
  days.` Before, the only number it showed was the longest window, which invites a search of all of it.
- **The planning prompt changes for every model that has `splunk_search`: run the
  [tool qualification](eval.md#tool-research-qualification) again for each one.** The run's row
  `splunk_empty` now asks for 30 days, the longest its fixture allows, because a model that searches
  again as told would have failed the old 3-day question. Receipts from before carry another
  `scenarios` digest.
- The second, longer search counts against `TOOL_RESEARCH_MAX_SPLUNK_CALLS` (default 2). If you set it
  to 1, an empty one-day search is not followed by a longer one: set 2 again, or expect more answers
  that say "not seen in the window". Every answer still states the window it searched.
- No limit and no key changes, and the sentence is not shown when no built-in search is offered or none
  may search more than one day. No gain has been measured. A site's own templates have their
  `default_earliest` for this.

There is no key for the sentence. To go back, follow [going back](install_and_ops.md#going-back): the alias first, then the release before.

Nothing is removed from the extension surface.

## 2026-12-22 The built-in SMF 30 searches fit more sites and say when the feed looks empty

- `TOOL_RESEARCH_SPLUNK_SMF30` takes two more names, both optional. `subtype_value` is what the subtype
  field holds on a step-end record, for a site where it is not `4`. `good_code` is the completion code of
  a good step as the records write it, zeros only (`0000` or `0`): the failed-steps search then drops
  good steps before its pipeline and returns the same rows. Without them each search keeps every byte.
- When one of these searches finds nothing, the gateway now also looks for one step end of any job in
  the last day. If there is none, the answer's list of searches says that the empty result does not show
  that nothing ran or failed, and that the site's SMF names or feed may need a check
  ([contract](team-tools.md#splunk-step-ends)). An empty search can cost one more search.
- The site probe has a new check, `splunk.smf_step_ends`, when the SMF 30 names are set.
- To try it: set `good_code`, deploy, ask which steps failed today, and compare the rows and the
  time with the same search without the key. To see the warning, set a wrong `subtype_value` in a development
  deployment and ask again.

To go back, remove the two names and deploy. There is no key for the check of an empty search.

Nothing is removed from the extension surface.

## 2026-12-22 Splunk templates can be written and checked at the site

- New command: `python -m rosetta.gateways.splunk --check-templates FILE` checks templates with no running
  gateway and no deploy. It names every fault with its place and prints the composed search to paste into Splunk; `--run` runs each
  example, and `--compare` shows the rows a faster form loses against a slow one
  ([contract](team-tools.md#splunk-check-templates), [worked example](deploy.md#splunk-agent-site-template)).
- Any template may now carry an `example`, so that `--run` can try a template of the Team model too. The gateway checks it at its start.
- A template offered to the agent may take `mvs_name` and `mvs_dataset` parameters: names with `#`, `$` and
  `@`, and full data set names. Templates of the Team model may use them too.
- Tool research can run on the site's own templates alone: `splunk_search` no longer needs a
  `TOOL_RESEARCH_SPLUNK_SMF…` key when a template has `"offer_to_agent": true`.
- Field names in those keys may hold dots (`smf.JOB`).
- The refusals of `splunk_search` with nothing to search with, of a field name, and of a parameter type
  have new texts. Nothing changes for a configuration that uses none of this.

To go back, remove the new types, dotted names, any `example` on a template without `offer_to_agent` and the own-templates-only setting before deploying the release before this one: it refuses them.

Nothing is removed from the extension surface.

## 2026-12-22 Splunk counting templates

- A site template may carry a `tstats` object: filters and the fields to count by. The gateway writes the whole
  command, the index, the time range and the row limit ([contract](team-tools.md#splunk-counting-templates)).
  `tstats` stays refused in every search text and macro.
- It counts indexed fields only. A filter over a field that is not indexed finds nothing, without an error, so each answer says
  that no row is no proof. Run `--check-templates FILE --run` first: it names each field that is not indexed.
- An excluding filter (`"not": true`) counts only events that hold the field. A step without a completion code is
  left out of a count of failed steps; the check says how many such events the example's window has.
- `no_indexed_value` in a row: the index holds no value of that field for those events.
- To try it: write one beside an ordinary template that counts the same, and run the check with `--compare`.
- No gain has been measured. Nothing changes without such a template.

To go back, remove the templates with a `tstats` object: the release before this one refuses to start with them.

Nothing is removed from the extension surface.

## 2026-12-22 The built-in SMF 30 searches show the job number

- To turn it on, add one name to `TOOL_RESEARCH_SPLUNK_SMF30` and deploy: `job_number=<field>`, the Splunk field that
  holds SMF30JNM, the JES job identifier.
- The steps of a job and the failed steps then show a `job_number` column, so a failed run and its rerun can be told
  apart. The search for jobs that ran a program keeps one row per job and adds `different_job_numbers` and `last_job_number`.
- A record without a number shows `unknown`. Numbers are reused: a run is the job name, the number and the time
  together, and the model reads that before the rows ([contract](team-tools.md#splunk-job-numbers)).
- Without the name nothing changes and nothing is refused. The check command, run in the gateway pod, says that it is missing.
- To try it: ask for the failed steps of a job that was rerun, and look for two numbers. If every row shows `unknown`,
  the field name is wrong.

To go back, remove the name before deploying the release before this one: it refuses a name it does not know.

## 2026-12-22 Tool research keeps its answer when a search fails, and waits its turn at a full source

- **A follow-up search of the manuals that fails no longer ends the answer.** The reads beside it are kept,
  the ledger says "the search failed", and the answer is written from what was found. It is not tried again
  in that answer; when nothing else is left to do, the last line says "a follow-up search of the manuals failed". When the first search of a question fails, the question still fails as before.
- **A Splunk or GitLab call over the gateway's limit of calls at once waits for a free slot** instead of
  being refused at once, for at most half of its own time. Users of Open WebUI and the agent take turns, and a
  user whose many reads fill the queue gives up the newest of them to a user who has none. The
  limits themselves and the calls per minute are unchanged. An answer can take longer where a read was
  refused before ([limits](team-tools.md)).
- A call whose user has left no longer holds its place in the GitLab gateway. A Splunk search that is
  already running holds it until it has ended.
- **A Splunk, GitLab or gateway address that does not answer fails in about five seconds** (ten when it accepts the
  connection and stalls later), not after the whole time of the call. It now reads "Splunk is unavailable", "GitLab is
  unavailable" or "the Splunk gateway call failed" ("the GitLab gateway call failed") where it read "timed out"; in
  Open WebUI's own tools "the backend is unavailable" where it read "the backend did not answer in time". The turn's log line marks reads made while
  a source looked dead (`would_skip`, [turn record](agent.md#turn-record)); no read is skipped.
- **A z/OS host that does not answer is reported as "the z/OS bridge timed out"**, in ordinary answers too. At the
  shipped limits it mostly read "the z/OS bridge call failed", which now means that the bridge itself could
  not be reached or answered with an error. Nothing is asked of z/OS that was not asked before.
- `TOOL_RESEARCH_MAX_SPLUNK_CALLS` takes 1 to 4 (before: 1 to 2; default 2). To use 3 or 4, look at the
  search quota of the shared Splunk user first ([deploy](deploy.md#splunk-searches-per-turn)), set the key and run
  `airgap:deploy`. To have the searches of one step run together, set `TOOL_RESEARCH_SPLUNK_IN_FLIGHT` too.
- `TOOL_RESEARCH_SPLUNK_IN_FLIGHT` and `TOOL_RESEARCH_GITLAB_IN_FLIGHT` work as before. They no longer have to
  keep the pods together under the gateway's limit, because the gateway lets a call wait.
- The agent and the two gateways come from one image and are deployed together. With an older one beside a newer
  one, calls work as before without the stated time, but a short call that waits ends as timed out, not as busy.
- To go back, set the key to 1 or 2 first, because the release before refuses 3 and 4. Then
  follow [going back](install_and_ops.md#going-back): the alias first, then the release before.

Nothing is removed from the extension surface.

## 2026-12-22 Splunk searches are asked again when Splunk is full, and the log says where the time went

- **A Splunk search that Splunk did not take is asked again** by the Splunk gateway: when the connection was
  refused, Splunk said at once that it was overloaded, or its limit of searches at once was reached. Up to three more
  tries with growing random pauses, inside the time the search has anyway. A search that timed out or may have run is
  never repeated, and an address that does not answer still costs about five seconds. z/OS and GitLab reads are not repeated ([Splunk gateway](team-tools.md#splunk-gateway)).
- The gateway's log line of a failed call names the reason in one word (`cause`), for example
  `search_quota` or `disk_quota`. The texts users read are unchanged.
- **The turn's log line splits the time of each live read** into waiting, connection and logon, the source's work and
  transfer, with Splunk's own run time when its server returns it ([turn record](agent.md#turn-record)). One command
  sums it up per source ([deploy](deploy.md#source-call-times)).
- To try it: ask a question that needs a Splunk search, then run that command.
- **More searches at once, when Splunk allows them.** A site that has written `limits.max_concurrent_total` in
  the Splunk gateway's configuration now sets the agent's own limit with it, up or down; before, the agent stayed at 3. **If
  the key is there already, check it before the upgrade.** Without it, 3 and 3 stay. To raise it, look up
  `srchJobsQuota` of the token user's role first and raise `rate_per_minute_total` too
  ([Splunk side](deploy.md#splunk-gateway-deploy)).
- There is no new key. The agent, the gateways and the bridge can be of different releases: the times are then
  missing, nothing else. To go back, follow [going back](install_and_ops.md#going-back): the alias first, then the release before.

Nothing is removed from the extension surface.

## 2026-12-22 Ingest refuses to delete from the collection that serves

- A publish run with `--retire-doc` (`INGEST_RETIRE_DOCS`) reads the Qdrant aliases once more before it
  removes the approved documents from the new collection. If that collection is an alias, or an alias
  points at it, the run stops with a message that ends in `nothing was removed`. A build whose
  settings do not name its own new collection, or name the served one, stops with `nothing was deleted`.
- No known run did this; the checks are there so that a later mistake cannot. Nothing to do or set.
  If you ever see either message, keep the log and do not delete anything by hand.

Nothing is removed from the extension surface.

## 2026-12-22 OpenObserve keeps 14 days, and has a dashboard of the models' performance

- **After this upgrade OpenObserve deletes traces and metrics older than 14 days, for good.** Until now nothing
  set a limit and it kept them for 3650 days. The first deletion runs within about an hour of the deploy.
- **To keep more, set `OPENOBSERVE_RETENTION_DAYS` in `airgap.env` before you deploy** (3 to 3650;
  `OPENOBSERVE_RETENTION_DAYS=3650` keeps what you have). Then watch the volume `openobserve-data`: when it is full,
  records are lost without an error ([retention](observability.md#openobserve-retention)).
- With the bundled OpenObserve on, `airgap:deploy` now loads the dashboard "Model performance": speed, failures,
  tokens, window use and citation check per model, tool times, and the request ids of the failed and slowest turns
  ([dashboard](observability.md#model-performance-dashboard)). Each deploy replaces it, so make your changes in
  a copy with another title. If the load fails, the deploy still succeeds and prints the command that repeats it,
  `sh scripts/airgap/dashboard.sh`; a load that hangs is stopped.
- The deploy prints one line with the days in force: `OpenObserve keeps traces and metrics for 14 days
  (OPENOBSERVE_RETENTION_DAYS); older data is deleted`.
- The `turn_calls` log line has three more fields, `model_id`, `settings_digest` and `context_window`; the turn's
  root span has the model id, the settings digest and the result of the citation check, and each model call's
  span the model's configured name and window ([turn record](agent.md#turn-record)). No question, answer or user is recorded.
- With an external collector there is no dashboard and no limit from us, but the log line and the spans it receives
  have the new values too: model id and name, settings digest, window and result of the citation check. With tracing off
  only the log line changes. In both cases `OPENOBSERVE_RETENTION_DAYS` is refused: leave it out.

To go back, follow [going back](install_and_ops.md#going-back): the alias first, then the release before. If you set `OPENOBSERVE_RETENTION_DAYS` in `airgap.env`, take it out: the
release before does not know the key, warns about it and sets no limit. What was deleted stays deleted, and the
dashboard stays until you delete it.

## 2026-12-23 A cut or failed read is never proof that something does not exist

- **The answer model is now told of each live read that brought nothing** (not found, refused, busy, timed out,
  failed), in the words of the list the user sees, and that it proves nothing. Before, only the user saw it. This
  holds for the one z/OS read of an ordinary question too.
- The models are told not to say "none", "all" or a number from a cut z/OS read, Splunk search or GitLab read, and the
  planner to ask for a narrower read when it needs the rest ([outcomes](agent.md#source-result)).
- **A z/OS or GitLab job log that was shortened now says so**: `outcome: truncated. Only part of the text was used.`
  It read `complete` before, so expect the word more often; the text read is the same. The response's `observations` state it too.
- **A cut Splunk result now says that more rows may have matched, or that part of a row is missing.** It said that more
  rows matched, also when only a field was shortened or the rows just reached the cap.
- A member list whose directory held unreadable lines says that members may be missing. One shown with every member no
  longer reads `truncated` because a full prompt cut its closing line.
- **The planning prompt and tool lines change: run the [tool qualification](eval.md#tool-research-qualification)
  again for each model**, once for this release. Earlier changes in it ask for the same run.
- The added words take some 30 to 160 tokens of an answer prompt for a cut or a failed read, so a long read in a small
  window can lose a few lines more. The effect on answers has not been measured.
- To try it: ask an ordinary question that names a data set that does not exist. The answer should not say that something
  is missing at the site because of that read.
- There is no key. A question that reads no source, with tool research off, sends the same prompt as before. To go back,
  follow [going back](install_and_ops.md#going-back): the alias first, then the release before.

## 2026-12-23 Word search keeps NOT and IF, and finds "data set" and "dataset" alike

This changes the words stored for the word search (BM25), so it takes effect with the rebuild of the index that
this release needs anyway. It embeds nothing again, moves no chunk id and has no key.

- **Words of JCL, REXX and commands.** `IF`, `THEN`, `WHILE`, `UNTIL`, `AND`, `OR`, `NOT`, `NO`, `ON`, `OFF`,
  `ALL`, `ANY` and `HAVING` written in capitals are now search words. Before, the word search dropped them, so a
  pasted line such as `IF (S1.RC = 0 AND NOT ABEND) THEN` lost its operators. In small letters they are still
  dropped as filler. `DO`, `WHEN` and `WHERE` are still dropped in every spelling.
- **"data set" and "dataset"** (also "data-set" and the plurals) find each other.
- **A Hebrew letter written against a name** (`בPARMLIB`) no longer hides the name from the word search.
- To try it on the rebuilt index: search once for "dataset" and once for "data set" with the same other words,
  and paste one line of JCL that holds `IF` and `NOT`.
- An agent of this release does not answer from an index built before it, and an earlier agent does not
  answer from the new index ([the words](ingest.md#bm25-words)).

Nothing is removed from the extension surface.

## 2026-12-23 The selection call can pick excerpts for each thing a question needs, by key

With the key unset, requests, prompts, answers and response keys do not change. One recorded value
does: the settings digest on answers' log lines and feedback records is a new one, as with any
release that adds a counted setting ([agent](agent.md#settings-digest)).
- `ANSWER_SELECT_BY_NEED_ENABLED` (new, measured, default false): the candidate-selection call lists what
  the question needs and the excerpts for each need. Every need gets its best excerpt before any gets its
  second. When two needs or more each have an excerpt of their own, the question is answered from what was
  picked, filled only to 8 excerpts, never more than `ANSWER_HIT_LIMIT`; every other question is packed as
  before, also one whose second need found nothing. It is still one call at the
  lowest effort, and no ingest run is needed ([agent](agent.md#selection-by-need)).
- With the key set, a turn whose selection reply could be read carries `select_needs` and
  `select_needs_empty` in its terminal response. A client that rejects unknown response keys must
  accept them first.
- The maintainer approved the new instructions to the model on 2026-12-23.
- To try it: set it in a development deployment, re-run `airgap:validate` and `airgap:deploy`, and ask the
  questions of the [test page](deploy.md#selection-by-need), which says what each count should be and when
  to keep the key on. With a models file set it there, per model (`evidence.select_by_need`):
  in `airgap.env` it is then refused. `SITE_EVAL_ARMS` may set it.
- To go back: remove the line, or the model's field, and re-run `airgap:deploy`. Before going back to an
  earlier release, take it out of the models file and out of `SITE_EVAL_ARMS`: that release refuses it there.

Nothing is removed from the extension surface.

## 2026-12-23 A manual is cited under the number and release on its cover

- **The document number is the one the cover states.** Before, it was the number the first pages repeat most, so some
  manuals were cited under the number of the edition they replace. A manual whose cover states no single number, a file
  named by its form number and a document without any number keep the id they had.
- **The release a manual is shown with is its own, or none.** Before, it was the first release the first pages name, often
  that of a required product. Now two places in the manual must state it. The folder layout and `--version` still win.
- This needs the rebuild with `--reingest` that this release asks for. With `INGEST_DENSE_REUSE=reuse` only the manuals whose
  number changed are embedded again for it: the release is stored beside the embedded text, which keeps the old value.
- **The rebuild can stop at its start with `revision collision`:** two files have the same number on their covers. The message
  names both, nothing was embedded or written, and the served documents stay as they are. If they are copies of one manual, remove
  the file whose old number goes away and set `INGEST_RETIRE_DOCS=<that old number>` for this rebuild; without it the build
  refuses at its end when both were served until now. If they
  are two editions or volumes, rename each file so that its name starts with its own form number. Then run it again.
- A question that gives an old number with its edition (`-00`) no longer finds that manual by number; the number without the
  edition finds every edition. Your own evaluation rows that expect an old number need the new one.
- A search limited to a `version` no longer returns a manual without a confirmed release. The `vendor/product/version`
  folders set it, **but do not move a file before or during this rebuild**: the build would embed everything and then
  refuse to finish (`representation migration incomplete`). After the switch, for each such manual: take the file out
  and run an ingest with `INGEST_RETIRE_DOCS=<its document id>`; clear that key, put the file into its folder and run an
  ordinary ingest. Only that manual is embedded, and it is not found between the two runs. Moving it in one step is
  refused (`unmarked residue detected`). Release 2.5 written as `2.5`,
  `V2R5` or `Version 2 Release 5` is one release.
- To drop the old number, only run the rebuild: it replaces the manual. `--retire-doc` with the old number is refused
  at the start (`still present in the walked corpus`) while the manual's file is in the folder.
- The edition line is stored too; nothing shows it yet. The page number printed on the page is stored for the citations
  (the entry on printed pages below).

There is no key. To go back, serve the generation before the rebuild with the release before. Nothing is removed from the extension surface.

## 2026-12-23 A heading that holds no text of its own can be found, by key

Many chapters have a title and no text, only topics below it. No passage is such a chapter, so a question in the
words of its title often missed it. The rebuild that this release needs anyway now also stores the words of these
headings, on the first passage below each ([ingest](ingest.md#heading-entries)).

- **Off by default.** `RETRIEVE_HEADING_ENTRIES_ENABLED` (measured, default false). While it is off, nothing reads
  the new words, and a search gives the results it would give without them.
- With `true`, a question that matches such a heading finds the first passage below it, cited as itself. The
  heading is never shown, cited or sent to the model. A search makes the same number of requests and no
  model call ([retrieval](retrieval.md#heading-entries)).
- **What it costs, also while off:** a second word index on every Qdrant replica. These are estimates, not measured.
  On disk: about 2 KB for a passage of 100 different words, 2 GB for a million of them; during the rebuild both
  generations exist, so check the free space first ([storage](deploy.md#sizing-note)). In memory: during the rebuild, until
  the new generation's index is built, 1.2 to 2.4 GB more for a million such passages ([memory](deploy.md#publish-memory)).
  No passage is embedded for it and no point is added. The rebuild takes a little longer; how much has not been measured.
- To try it: after the rebuild, set the key to `true` and deploy, then ask for a chapter by its title. To compare
  it on your own questions first, list `RETRIEVE_HEADING_ENTRIES_ENABLED:true` in `SITE_EVAL_ARMS`. Write some
  of the questions by hand in the words of chapter titles: generated questions are made from a passage's text, so
  they hardly show what this key does.
- To go back, take the key out and deploy. No rebuild is needed for that. Before going back to an earlier release,
  take it out of `SITE_EVAL_ARMS` too: that release refuses it there.

Nothing is removed from the extension surface.

## 2026-12-23 A citation names the printed page and the PDF page

A manual's printed page numbers often start after the cover and the contents, so the page a citation named was not the
number on the page.

- **What a reader sees:** `p. 25 (PDF page 47)` in place of `p. PDF 47`, or of `p. 47` where 47 was only the PDF page. Look
  for 25 on the page, or go to page 47 in the PDF viewer. A passage over two pages reads `p. 25–26 (PDF page 47–48)`. The
  source list, the search results and the excerpts the model reads use the same text.
- **Nothing changes** where the two numbers are the same, where the printed number could not be read with certainty
  ([when it is stored](ingest.md#printed-page)), and where the PDF itself names its pages as printed (`p. 1-17`).
- It needs the rebuild that this release asks for. Until then citations read as before.
- Saved answers, feedback and exports keep the text they were stored with. When the model writes a citation with
  only one of the two pages, it still counts as that passage's citation, and the full text is shown. It does not count
  when another passage it was given, under the same heading, could be meant too.
- A client that reads the page out of the citation text must accept the new form. The page fields of a result are unchanged.

There is no key. To go back, follow [going back](install_and_ops.md#going-back): the alias first, then the release before.
Nothing is removed from the extension surface.

## 2026-12-22 Kept data claims tell Argo CD not to prune or delete them

The claims the chart keeps across an uninstall (`rag-feedback-data`, `openobserve-data`,
`rag-openwebui-data`, `rag-site-eval`) gain the annotations
`argocd.argoproj.io/sync-options: Prune=false,Delete=false` and
`argocd.argoproj.io/compare-options: IgnoreExtraneous`; `rag-site-eval` also gains
`argocd.argoproj.io/ignore-healthcheck: "true"` ([deploy](deploy.md#deployment-policy)).
The next deploy adds them to each existing claim in place: no pod restarts, and no claim's size, class,
binding or data changes. Without Argo CD nothing reads them. There is nothing to set.

Nothing is removed from the extension surface.

## 2026-12-22 The operator can own the Qdrant key Secret, off by default

- `QDRANT_OPERATOR_SECRET_ENABLED` (operational, default false; `airgap.env` or the environment, not the task
  command line): with `true` the Qdrant chart renders no Secret and generates no key, and Qdrant reads both keys
  from the Secret `<release>-apikey` that you made. The name and the data keys are the same as before.
- `scripts/airgap/qdrant_keys.sh` makes that Secret (`create`), keeps the one a running namespace already has
  with the same keys (`adopt`), and replaces both keys (`rotate`). `create` and `rotate` print the restart order.
  The Secret always holds the chart's own `local.yaml` too, so no pod restarts without a key.
- To try it in a namespace that runs: `sh scripts/airgap/qdrant_keys.sh adopt`, set the key, `airgap:validate`,
  `airgap:deploy`. Qdrant restarts once with the same keys. Without `adopt` both refuse before any change, because
  Helm would delete the Secret.
- With the key unset nothing changes: the same chart values and the same render.
- With the key set or not, `airgap:smoke` (and so `airgap:pipeline` and `airgap:prove`) now asks every Qdrant pod
  for its collections without a key. It fails with `E_QDRANT_OPEN` when a pod answers anything but 401, or no pod
  answers, and prints one new line when they refuse.
- Going back: remove the key and deploy; the keys stay ([deploy](deploy.md#qdrant-operator-secret)).

Nothing is removed from the extension surface.

## 2026-12-22 A development namespace can be deployed through the platform's Argo CD, off by default

- `ARGOCD_PROJECT` (rollout, unset by default; `airgap.env` or the environment, not the task command line): with the
  platform's project name, `airgap:deploy` hands both charts to Argo CD as the Application `rosetta` in place of the
  two Helm upgrades. The command, its checks and its waits stay the same. A first version, for a new development
  namespace only; it needs `QDRANT_OPERATOR_SECRET_ENABLED=true`.
- Each bundle gains `charts-image.tar` (about 0.5 MB): the charts of that commit as one OCI artifact, in the signed
  MANIFEST (`charts_digest`, `charts_config_digest`). `airgap:load` pushes it, to the new registry repository
  `rosetta-charts`, only while the key is set.
- With the key unset nothing changes: the same render, the same Helm commands, the same images loaded.
- To try it, and the way back to Helm: [deploy](deploy.md#argo-cd).

Nothing is removed from the extension surface.

## 2026-12-23 A form check of the scripts in an answer, off by default

A script the model writes can have a fault of form that a reader only finds when the job fails: a missing comma, text past
column 71, a DO without its END. A new key lets the agent point at such faults before you run the script.

- **New key:** `ANSWER_SCRIPT_CHECK_ENABLED` (`false`). With it on, the JCL, REXX, HLASM and C blocks of a coding answer are checked
  by fixed rules, and the answer ends with a section **Form check of the scripts**: what was checked, what was not and why, and each
  finding with its line. There is no further model call.
- **What it does not do:** it changes no script and does not say that one is right. Nothing is compiled, run or submitted, so review
  every script as before. A rule that cannot be sure, for example because a macro is not in the answer, is left out and named.
- **"Fix the script"** in the next message is an ordinary question: the prompt holds the findings as a short note, and the new
  answer is checked again. The answer to a bare "fix this" is not checked.
- To try it: set the key to `true` in a development deployment, deploy, and ask for scripts of the kind your team writes
  ([deploy](deploy.md#script-check)). To go back, take the key out and deploy.
- With the key off nothing changes in prompts and answers. The `settings_digest` of the log lines has a new value, because it
  counts every setting that shapes an answer.

Nothing is removed from the extension surface.

## 2026-12-23 The agent can say which jobs used a data set and which data sets a job used, by name

- **Off until you name a field.** Add `system=<the field that holds the SMF system identifier>` to both
  `TOOL_RESEARCH_SPLUNK_SMF14_15` and `TOOL_RESEARCH_SPLUNK_SMF62_64` and deploy, then restart the agent once the Splunk
  gateway is Ready. With one of the two, validate says which key lacks it. Without either, every search is as before.
- With it, `dataset-use` takes the place of `jobs-by-dataset`, and `job-datasets` is new
  ([rows and limits](team-tools.md#splunk-data-set-use)). Both read SMF 14, 15 and 62 and no longer type 64.
- Optional in `TOOL_RESEARCH_SPLUNK_SMF62_64`: `opened=`, the field that says whether a VSAM open succeeded, and
  `opened_value=`, what it holds when it did (`1` when left out). Without `opened` each VSAM row reads `vsam_open_unconfirmed`.
- **Turning it on changes the planning prompt: run the [tool qualification](eval.md#tool-research-qualification) again
  for each model that has `splunk_search`.** Then ask for one data set and one job whose use you know.
- Not tested on a real Splunk.

To go back, take the new names out and deploy: do it before going back to an earlier release, which refuses them.

Nothing is removed from the extension surface.

## 2026-12-23 The feedback store can keep live and failed turns, by key

Until now the store kept finished answers from the manuals only. An answer that used z/OS, Splunk or GitLab, every later
answer in that chat, and a question that ended in an error left nothing behind.

- **Off by default.** `FEEDBACK_LIVE_AND_FAILED_ENABLED` (default false, needs `FEEDBACK_ENABLED=true`). While it is off, no
  such turn is kept.
- With `true` the store also keeps those answers, with the list of reads (source, name, result, time, size), and failed
  questions with their error code. **The text a source returned is never stored**, but an answer is stored with
  what it quotes. Not kept: temporary chats, a turn the user stopped, and the part of an answer that broke off.
- These records are kept for 90 days, or `FEEDBACK_RETENTION_DAYS` when that is shorter.
- The notice of the next entry then says that these are kept too. Answers that used a live source show their reference and can be
  rated.
- **Before turning it on**, check who may open a shell in the store's pod or read its volume: they can read these answers
  ([deploy](deploy.md#feedback-live-and-failed)).
- An export leaves these records out and says how many. For a backup add `--with-live-and-failed`. The report shows them in a
  section of their own.
- To try it: set the key, deploy, ask a question that reads a source, rate the answer, then export with the flag and make the report:
  the section "Live and failed turns" counts it.
- To go back, take the key out and deploy; the records expire by themselves. An earlier release opens the store and treats them as
  ordinary records, so set `FEEDBACK_RETENTION_DAYS=90` or less while on it.

Nothing is removed from the extension surface.

## 2026-12-23 Saved answers are screened for passwords, and users are told that they are saved

For every site with `FEEDBACK_ENABLED=true`, from this deploy on. There is no key for either.

- **Passwords:** each question, answer, script and rating comment is screened before it is stored, and what is recognised as a
  password is replaced by a mark. A password that nothing announces, such as one alone on a line, is not found. Only the stored
  copy changes, so an export can show a mark where the user saw a manual's own `PASSWORD(...)` example.
- **Records stored before are not screened.** They expire with `FEEDBACK_RETENTION_DAYS`. To be rid of them sooner, lower it:
  the purge deletes for good, ratings included.
- A text that cannot be screened, or that would take so long that running answers wait for it, is not stored. It is counted in
  `rag.feedback.records` as `failed`.
- **A notice appears in Open WebUI:** questions, answers and ratings are saved and read by the project team, for how many days,
  whether that includes answers that used z/OS, Splunk or GitLab, and not to paste passwords. Tell your users before the
  deploy if they do not know that text is kept. A user can dismiss it; it goes when the store is switched off
  ([deploy](deploy.md#feedback-notice)).
- To go back, deploy the release before: it stores text unscreened and shows no notice. Nothing else has to be undone.

Nothing is removed from the extension surface.

## 2026-12-23 An embedding reply that does not match its request is refused

- The agent and ingest now check that the embedding endpoint returned exactly one vector for each text. Before, a reply with a
  repeated or wrong number could store a vector under another text, without an error.
- Such a reply now fails the ingest call or the question with `EmbedReplyMismatch` in the log. We have not seen one so
  far. If one appears, look at the embedding endpoint or the gateway in front of it.
- Stored vectors stay valid, and no key changes.

## 2026-12-23 Tool research knows the site's own library names and recovers from a wrong request

Asked for a parmlib member, the planner often read the library a manual names and could not recover when that was
refused.

- **Off by default.** `TOOL_RESEARCH_GUIDANCE_ENABLED` (measured, default false). While it is off, every prompt and
  answer is as before.
- With `true`, the planner sees the names of your two z/OS lists that fit the question. After a request that brought
  nothing it is told what was wrong and which of your names are close. Up to three requests that were refused before
  anything was sent cost no read.
- An answer whose z/OS read failed says which of your names can be asked for.
- What may be read does not change. Only users in `ZOS_TOOL_GROUPS` get the names.
- To try it: set the key, deploy, and ask for a member of one of your own libraries by its kind, such as "prog00 from
  parmlib". Run the tool-research qualification with it off and on first ([deploy](deploy.md#tool-research-guidance)).
- To go back, take the line out and deploy.

Nothing is removed from the extension surface.

## 2026-12-23 A site map tells tool research where your libraries are

- **Off without a file.** `SITE_MAP_FILE` names a `site-map*.yaml` file beside `airgap.env`; it needs
  `TOOL_RESEARCH_GUIDANCE_ENABLED=true`. Without it every prompt and answer is as before.
- The file holds your systems with their symbols, your kinds of library in search order and the members with daily
  command replies. Symbols are filled in before anything is asked for. It is meant for sites where the security
  product alone decides, and it permits nothing.
- With it, "prog00 from parmlib" is read from your first parmlib. A library name a model took from a manual is
  replaced by yours, and the answer says so. A full name the user wrote is what is read. After a miss the model is
  given your next library.
- The answer says of which system the names are: the one in the question, the last one the user named in the chat, or
  your default. A stored command reply comes with its age.
- Answers that write JCL or advice in tool research are given your library names, as your convention.
- To try it: copy `docs/site-map.example.yaml`, fill it in, run `airgap:validate`, deploy, and run the check command
  ([deploy](deploy.md#site-map)). [Score the first read](eval.md#site-map-first-read) with it on and off.
- To go back, take `SITE_MAP_FILE` out and deploy.
- For the GitLab fork: `src/rosetta/site_map.py` runs on the bastion, so it is on the protected list
  (`python3 -I scripts/gap_codeowners.py refresh` after the import).

## 2026-12-23 Answers while the embedding endpoint is away

A question needs the embedding endpoint for the search by meaning. While that endpoint was unavailable, every question failed
and the agent's pod went out of service.

- **Off by default.** `WORD_SEARCH_FALLBACK_ENABLED` (measured, default false). While it is off, nothing changes.
- With `true`, such a question is answered from the word search alone. The answer opens with "At least one search for
  this answer could use only the words of the question, so relevant passages may be missing.", every response carries `word_search_only: true`, and an
  answer without excerpts does not say that the manuals lack the subject. The pod stays ready, with `embed: false` in
  `/healthz`. The full search returns by itself, at most 40 s after the endpoint does.
- An unknown host name, a refused certificate, a wrong key, a wrong vector dimension, too long a question and a Qdrant
  failure are reported as before.
- **A wrong port, or `http://` to a TLS port, looks like an endpoint that is away:** the new pod becomes ready and gives limited
  answers. `airgap:deploy` accepts that; `airgap:smoke` refuses it, because it now also fails when `/healthz` shows
  `embed: false`. With the key on, run it after each deploy
  ([which wrong settings are told apart](retrieval.md#word-search-fallback)).
- **What it costs:** with the key on, a question waits about 10 s for its vector while the endpoint is away, at worst about 31 s
  (38 s with `HTTP_CONNECT_RETRIES=5`), not 60 s for each attempt. An endpoint that needs more than 10 s to begin its reply
  gives a word search.
- To see it: such requests have the outcome `word_search_only` on the panel "Turns that did not end well, by reason".
- To try it: set the key to `true` and deploy. In a development namespace, make the embedding endpoint unreachable, ask a
  question and look for the opening line; restore the endpoint, ask again after 40 s, and the line is gone.
- To go back, take the key out and deploy.

Nothing is removed from the extension surface.

## 2026-12-23 More of the text around a hit, chosen by the question

The passage a search finds often stands beside the one that completes it: the steps after the overview, the note
after the table.

- **Off by default.** `ANSWER_NEAR_TOKENS` (measured, 0 to 32000, default 0; `evidence.near_tokens` for one model of a
  models file). While it is 0, nothing changes.
- Above 0, of the passages at most 8 places from a hit in the same manual, those closest in meaning to the question are
  added to the prompt, best first, until that many tokens are used. The hits and their neighbours stay, and each added
  passage has its own citation. No model call and no new embedding.
- It cannot be on together with `ANSWER_WINDOW_ENABLED`: validate, deploy and the agent refuse the pair.
- It needs a generation that stores the reading position; on an older one it adds nothing and says so once in the log.
  While the embedding endpoint is away it adds nothing.
- To see it: `near_added` in the response, and `near_passages` with its passages and tokens in the turn record.
- To try it: set `ANSWER_NEAR_TOKENS=6000`, validate and deploy, and ask a question whose answer goes on past the passage
  found. To compare it with a higher hit limit and the window on generated questions, name all three in
  `SITE_EVAL_ARMS` ([deploy](deploy.md#near-passages)).
- To go back, take the key out and deploy.

Nothing is removed from the extension surface.

## 2026-12-23 One general Splunk search, over the sources your site opens

The Splunk templates answer only what somebody foresaw. With this tool the model can ask Splunk other questions: the largest groups, a
count over time, first and last seen, two periods compared, what happened round one moment.

- **Off by default, and it sees nothing until you write a list.** It needs a **catalogue** (`backend.catalogue` in
  `SPLUNK_GATEWAY_CONFIG_FILE`): the sources, their fields and what they mean. Every field is hidden until the file opens it. No new key.
- The model never writes search text. The gateway composes each search from checked parts, and refuses one that would read
  more than 2,000,000 events (`max_events` in the file), with what may pass. Where only a filter makes a search small enough, it asks the index for
  the number first.
- An answer says which time range was searched, how many events a filter could not test, and for no rows whether the systems
  asked for had any event at all. A comparison leaves out a system that sent nothing in one of its periods, and names it.
- When such a search is used, the answer model reads one rule for all Splunk results: no rows means only that the search found nothing, and it
  says so when nothing can be concluded. With template searches only, its prompt is as before.
- Numbers are compared as numbers: 12 finds `0012`. State a field's width with `digits` so that the index can answer.
- **To try it:** in the gateway pod run `python -m rosetta.gateways.splunk --draft-catalogue` for the one source you ask about most, read and
  correct the proposal, run `--check-catalogue FILE --run`, and deploy. Qualify with
  `--tools splunk_search,splunk_explore`, then add `splunk_explore` to `TOOL_RESEARCH_TOOLS` (beside `splunk_search`), validate and deploy. Ask 20
  past questions whose answers you know. Every step, and when to switch it off again: [team tools](team-tools.md#splunk-explore).
- A wrong catalogue stops the Splunk gateway, templates included, so validate and deploy refuse it with the gateway's own check.
- Where a planning step's prompt does not hold the tool's lines, that step shows field names only, or does not offer the tool; planning goes on. One log line a
  turn, `tool_research_splunk_explore_does_not_fit`, says so.
- To go back, take `splunk_explore` off `TOOL_RESEARCH_TOOLS` and deploy.

Nothing is removed from the extension surface.

## 2026-12-23 A chat keeps its earlier scripts whole, and "fix it" is a request about the code

**A default changes: `CHAT_MAX_PRIOR_TURN_CHARS` is 60000, not 4000.** It is how much of each earlier chat message the
model is sent. At 4,000 characters a longer script reached the next question without its end, so the model could not correct it
and often returned it unchanged.

- **To keep the old behaviour** set `CHAT_MAX_PRIOR_TURN_CHARS=4000` in `airgap.env` (or `history.turn_chars: 4000` for one
  model in `models.yaml`) and deploy. A site that sets the key already keeps its value. With `CHAT_COMPACT_AT_TOKENS` set the key
  has no effect, as before.
- No question is refused and no earlier message is left out because of it: when the window has no room, the longest messages are
  cut first, around their code and with a mark, and never below the 4,000 characters sent before
  ([the rule](agent.md#earlier-messages)). The request-size limit of 131,072 characters stays.
- Long chats send longer prompts, so the first word can come later. On a window of 32k or 64k some questions need a few more
  prompt counts. Search and tool planning are the same.

Two more changes need no key:

- After an answer or a message with a script or program, "fix it", "line 120 gives ASMA044E", "still the same error" or "add error
  handling" now gets the coding instructions and the reasoning effort for code, as "fix the script" did
  ([code follow-ups](agent.md#code-follow-ups)). A question about something else does not, and an operator command or a single
  statement in an answer is no program. Hebrew messages are read this way only
  with `QUERY_HEBREW_MARKERS_ENABLED=true`. `ANSWER_CODING_MODE_ENABLED=false` turns it off with the rest of coding mode.
- When such a request is answered with exactly the code of the previous answer, the reader is told "The code below is the same as
  in the previous answer." In Open WebUI it opens the status above the answer when the answer has ended; a buffered
  `/v1/chat` response has it as its first line; both carry `same_code: true` ([rule](agent.md#same-code)).
- To see it: paste a script of more than 4,000 characters, ask for a change near its end, then write "fix it".

## 2026-12-23 A new ingest no longer deletes one that is still running

`airgap:ingest` deleted `job/ingest` before it created its own, also when that Job was still working. A launcher
that had stopped waiting reported a failure, and running the command again then cost the hours already spent.

- **A Job that has not finished refuses the new run** before any change. The refusal names when the Job started, its last
  log line, how to watch it, and the one command that replaces it:
  `sh scripts/airgap/ingest.sh --replace-running --confirm <uid>`. A Job that cannot be read refuses too. A Job that is
  Complete or Failed is replaced as before. `airgap:pipeline` gets the same refusal from its ingest stage.
- **The end of the wait is no longer reported as a failed Job.** The launcher says that it stopped waiting, that the Job
  may still run until its own deadline, and what to do. It exits 124; a Job that failed still gives 1. `airgap:pipeline`
  ends with the same code; through the task runner, `run-task.sh --exit-code` shows it. A Job that completes at that
  moment counts as completed.
- **Without `INGEST_TIMEOUT` the launcher now waits as long as the Job itself may run** (24 hours), not one hour. A value that
  is set is still obeyed, with one line saying that the Job may run on afterwards. **Take the line `INGEST_TIMEOUT=3600` out of
  your `airgap.env`:** the example file shipped it as an active setting, so a file copied from it still ends the wait after
  one hour. The example no longer sets it. Run a long ingest in a session that survives a disconnect.
- A value that is not a whole number of seconds is now refused before anything changes.
- **Until this release is installed,** check `oc -n "$NAMESPACE" get job ingest` before you start an ingest again: the
  releases before it delete the running Job without a word.
- A script of your own that starts an ingest over a running one on purpose now needs the command above
  ([replacement](deploy.md#ingest-job-replacement)).

Nothing is removed from the extension surface.

## 2026-12-23 Ingest says which files it left out

Ingest reads `.pdf`, `.md` and, when switched on, `.txt`. Files of any other type were left out without a word.

- One line now counts them by type and names up to five: `"action": "files_left_out"`. A dry run prints it too.
- To see it after an ingest: `oc -n "$NAMESPACE" logs job/ingest | grep files_left_out`. No line means that none was left out.
  Word documents and other types become readable through the converters
  ([adding documents](install_and_ops.md#adding-documents)).
- The exit code, what is stored and the extraction rules are unchanged: no rebuild.

## 2026-12-23 A lost connection no longer costs the question

- When an agent pod ended before the first word of an answer, the user got "The documentation service could not be
  reached". Now the question is asked once more by itself, under the status "The connection was lost. Asking once more."
  It is not asked again after an error of the agent, after answer text, in the second half of the turn's time, or when a
  z/OS read had begun ([rules](agent.md#asking-once-more)).
- The Open WebUI pod now lets a running answer end before it stops. A restart or deploy can therefore take up to the longest
  turn longer (300 s as shipped), and Open WebUI cannot be opened in that time
  ([deploy](deploy.md#openwebui-shutdown)). The deploy that brings this in still cuts running answers.
- No key: both follow `requestDeadlineSeconds` and `TOOL_RESEARCH_DEADLINE_S`.
- The deploy says when it waits: "Open WebUI: waiting for the old pod to end, at most 300 s: it may be finishing answers. Nobody
  can log in until the new pod is ready."
- To see it, at a quiet time, because it cuts everybody's running answers: ask "Rosetta – thorough" a question that names
  no data set and, before the first word of the answer, run
  `oc -n "$NAMESPACE" delete pod -l app=rag-agent --grace-period=1`. The status "The connection was lost. Asking once more."
  appears. All agent pods are gone then, so the second call usually ends with "The documentation service could not be
  reached". With one pod deleted instead of all, the answer follows when that pod was the one answering, one time in three.
  Without `--grace-period=1` a pod has time to finish and nothing is seen.

Nothing is removed from the extension surface.

## 2026-12-23 A chat says how old its live readings are

- In a chat that holds an earlier z/OS, Splunk or GitLab reading, the model is now told the time (UTC) and the age of each
  such reading, and to state it. Before, it could give last week's member as today's.
- The user sees one line after the answer's status, such as "This chat holds a z/OS reading made 3 days ago. It may have
  changed." It appears from an age of one hour, and always when the age is not known
  ([rules](agent.md#reading-age)).
- A chat without such a reading is answered as before, byte for byte. No key.
- With `TOOL_RESEARCH_EARLIER_READS_ENABLED` on, the planner's list of earlier reads carries the ages too: run its
  [qualification](eval.md#tool-research-qualification) again.
- For API clients: the final response has `earlier_readings` (counts and ages in seconds) for such a chat.
- To see it: open a chat of yesterday that read a member and ask a follow-up question.

Nothing is removed from the extension surface.

## 2026-12-23 Open WebUI's scheduled prompts and calendar are off

- The chart sets `ENABLE_AUTOMATIONS=false` and `ENABLE_CALENDAR=false`, which Open WebUI v0.13.4 turns on by default. The
  proxy already refused both; now the features themselves are off
  ([why](deploy.md#openwebui-automations-off)). Users see no change, except that a Team model with Builtin Tools on
  loses Open WebUI's calendar tools, and an admin its automation tools.
- **Upgrade:** scheduled prompts that exist stop without a notice to their owner; nothing is deleted. Only an admin could
  have made one, in a chat with a Team model whose Builtin Tools are on, and any user a calendar event there. A read-only
  command shows how many there are and whose; a second one keeps the feature at a site that wants it, after each deploy
  ([both](deploy.md#openwebui-automations-off)).
- Fixed values, no key.

## 2026-12-23 Live reads say what they left out, and jobs numbered above 99999 are found

Some z/OS and Splunk results looked complete although a part was missing. No key is added.

- **Job numbers.** z/OS writes a job's id as `JOB` and five digits or as `J` and seven: from 100000 on, and on some
  systems for every job. Rosetta read only the first form, so such a job was "No matching jobs." and its id was refused.
  Both forms are now found, accepted in a question and used for the log, and `JOB12345` finds a job listed as `J0012345`.
- **Job lists.** A list opens with a counted line when the z/OS server stopped it at its own limit, when lines could not be
  read as jobs, and when started tasks, TSO sessions or job groups were left out. The answer's list of reads then says that
  only a part was used.
- **Completion.** Text that is not a known code, such as `RC unknown`, is shown as z/OS lists it. It was dropped before,
  and `CC 0012` was shown as `RC=CC`.
- **Empty searches for job steps.** The check that the SMF feed is alive now uses all the time that is left (it stopped after
  10 s). When it cannot be made, the result and the answer's list of searches say so.
- **Longer z/OS reads.** `ZOWE_MCP_TIMEOUT_S` above 15 now also lengthens the waits inside the read: at 60 s a job log is read
  for up to 32 s instead of 8 s. At the default nothing changes. A z/OS server that stops answering then also holds its
  session longer ([deploy](deploy.md#zos-call-deadline)).
- **A finished z/OS read is no longer lost at the end of its session.** When the z/OS server did not answer `QUIT`, the last
  command, a complete read was replaced by "timed out" after the whole wait, at the default too. It is now answered
  within about a second, and the bridge's log has the line `mcp bridge: FTP session closed without an answer to QUIT`.
  The same holds for a job list, data set, file or member list cut at its size limit when the server does not answer
  `ABOR`: the cut result is returned, marked as cut as before, and the line ends in `ABOR`.
- **Site map.** When a question names more systems, or fits more kinds of library, than are shown, the text says how many.
- The site probe's `zos.jes_spool_mapping` line names the form of the job id and of the completion on your system.
- To see it: run the site probe with `--job-id`, then ask for the status of a job with a number above 99999.

Nothing is removed from the extension surface.

## 2026-12-23 Answers survive a deploy, passages survive a failed model, and two wrong settings are refused

- **A deploy lets running answers finish.** A stopped agent pod may now take the longest turn plus 30 s (300 s as shipped)
  and refuses nothing in its first 5 s. **A deploy may therefore wait:** it ends when the old pods are gone, and says so.
  In a full namespace quota each new pod starts after an old one, and the deploy goes on waiting while that
  moves ([deploy](deploy.md#agent-shutdown)). The first deploy of this release still cuts answers after 30 s, because the
  old pods keep their old limit.
- **A slow endpoint no longer takes the agent out of service.** The readiness probe waits 12 s instead of 1 s, and
  `/healthz` answers within 11 s (`503 health_timeout`). An endpoint that is away still makes the pods unready (an
  embedding endpoint does not with `WORD_SEARCH_FALLBACK_ENABLED` on), and never restarts them
  ([readiness time](agent.md#readiness-time)).
- **When the model fails, the passages stay.** Under the unchanged error text the chat now shows "No answer was completed.
  These passages were found for your question:", the citations and the passages as sources. Live readings are not in it.
  An API client finds them as `supplied_evidence` in the same error frame
  ([passages of a failed answer](agent.md#passages-of-a-failed-answer)).
- **A window that its reserves fill is refused** by `airgap:validate`, the deploy and the agent's start, for every model
  that is served, with the numbers. No setting that answers questions today is refused; a tight one gets a notice, and a
  disabled model without room a warning ([window](deploy.md#window-reserves)).
- **A misspelt key in `airgap.env` stops every command that changes or proves something** (validate, load, deploy, ingest,
  generations, prove, smoke and the rest) with `E_UNKNOWN_KEY`, its name and the nearest known keys. Run `airgap:validate` before the upgrade: a line that has been misspelt for long shows up now.
  It stops only for a name that is close to a key and that nothing can use. Any other unknown name is a notice, and
  variables that skopeo, helm and similar tools read are not mentioned ([rules](deploy.md#unknown-keys)).
- No key is added, and nothing is ingested again. To go back, deploy the release before from its own workspace: everything
  above goes with it, and nothing stored has to be undone. That release does not wait for these pods, which may finish
  answers for 5 minutes more: if its rollout, smoke test or `airgap:prove` fails in that time, run it again.


## 2026-12-23 One request reads a job together with the members it uses

- **Off by default.** `TOOL_RESEARCH_FOLLOW_ENABLED` (measured, default false). While it is off, nothing changes. It needs
  tool research with `dataset_read` listed.
- With `true`, a question about a job no longer takes one planning step for each member. The agent's code follows the names in
  the JCL: procedures, INCLUDE and control members; also the members a LOADxx or IEASYSxx names, and REXX calls.
- The answer shows one line, such as "Read PAYD010 and 8 members it uses, all in full. 1 not found: PROD.INCLUDE(PAYOLD).", and under it a list
  that opens: each name, whether the model got it in full, in part or not at all, why not, and the member and line where it stands.
- A name with a symbol that has no known value, or in a library that is not known, is listed and never guessed.
- **What it costs z/OS:** at most 12 reads for each such call, one after another, once a question. With them counted, one question never
  makes more than 20 z/OS reads and 30 live reads in all. Every read is checked and logged like any other. Set `ZOS_FTP_MAX_SESSIONS` with it, for example to 2.
- Where the security product decides what may be read, list `member_list` too: a job whose procedures stand in a later library is then
  followed, and of the members that are only missing at most one counts against the person.
- To try it: set the key to `true`, deploy, and ask which control members a job uses
  ([deploy](deploy.md#tool-research-follow)). It works better with a site map.

## 2026-12-23 A chat's summary keeps what was found in live reads

Only with `CHAT_COMPACT_AT_TOKENS` (or a model's `compact_at`) set. Unset, nothing changes.

- **Findings stay.** An answer that used a live read of z/OS, Splunk or GitLab was in the summary by the name of the read
  only. Now what it concluded is in the summary too, each line with the source and time of the read. Copied text stays
  out: a code block, or three or more copied lines (JCL, a log, JSON, a script), is replaced by a count of lines; short
  quotations and the answer's own lists and small tables stay.
- That rule looks at the shape of lines. Text of a read that an answer repeats in sentences or as its own list goes into the summary.
- When it is not certain which read a finding came from, it says so: "a live read, which one and when is not known". An
  earlier finding that the model puts in other words loses its source and time in this way.
- A conclusion that a later message corrected is not kept as a finding; the summary keeps the correction.
- Follow-up answers are told that a finding is what was read then, not the present state and no evidence.
- **The summary comes later in chats with live reads.** Their text no longer counts toward the threshold, because the next
  question does not send it again. A chat about the manuals alone is summarised when it was before. When older messages
  do not fit beside the reads, that answer is written without them, the reader is told so as before, and a summary follows at once.
- **Turns with tools that all end late.** A tool-research turn started no summary with less than 30 s of its deadline left, so
  a chat of such turns could lose more and more of its older messages. A turn that had to leave messages out is now followed
  by the summary whatever time is left, for up to one more `REQUEST_DEADLINE_S`, as other questions are. The answer is
  complete before that. The turn holds its request slot until the summary ends.
- No configured value becomes invalid: `airgap:validate` refuses and accepts the same thresholds.
- Summaries already stored in chats stay valid. The next summary of such a chat keeps findings from then on.
- To try it: set a low threshold (32000) in a development deployment, ask several questions that read a member, wait for the
  line about the summary, open it and look for "Findings". Then ask what was found earlier.
- How well a model writes and uses findings is not measured.
- To go back, take the key out and deploy.

## 2026-12-23 More Splunk templates for the agent

- **The number of templates marked `offer_to_agent` is the site's.** It stays 12 until you raise `splunk.max_templates`
  in the limits file (1 to 200; `TOOL_RESEARCH_MAX_SPLUNK_TEMPLATES` in the gateway and agent pods). Above it the gateway
  does not start, as before, and validate now says so before a deploy.
- With 12 or fewer that fit the model's window nothing changes in a prompt. With more, each planning step shows the twelve best matching templates whole and
  every other by its name and the first sentence of its description. The model may call any of them; a call without the right
  parameters brings the whole line back and makes no search ([how it works](team-tools.md#splunk-agent-templates)).
- An `enum` of a marked template may hold 64 values (was 16), and a gateway file 256 templates (was 64).
- **After adding templates, run the tool qualification again for each model.** It plays the repository's templates, not yours, so also ask
  one question for each new template and read which one the answer names.
- **validate and deploy now run the gateway's own check of `SPLUNK_GATEWAY_CONFIG_FILE`.** A file that would stop the gateway stops the deploy,
  with the template's name and the failed check. A file that passed validate before and is refused now would not have started the gateway.
  The Splunk server and the macros' definitions are still checked only when the gateway starts.
- validate and `--check-templates` say how many templates are marked. validate also gives the least and the most tokens they can take of the
  smallest model window, refuses what cannot fit, warns about what may not, and refuses a gateway file above 1,000,000 bytes.
- When a planning step's prompt does not hold the templates, that step shows fewer whole lines (12 down to 4), then the others by name
  only, and only then leaves out the last of the file, at the end all of them. Their length no longer stops planning; on a small window with a slow token counter it can still end earlier. One
  log line a turn, `tool_research_splunk_templates_do_not_fit`, gives the numbers of the shortest list.
- The agent's start-up line `tool_research_splunk_site_templates` now names the templates it leaves out and the check each failed. With
  more than 12 templates it also warns when it asks for fewer rows than `max_rows` allows.
- To try it: raise the number, mark a thirteenth template, run validate, deploy, restart the agent once the gateway is Ready, and ask a
  question that only the new template answers.
- To go back, unmark templates until 12 are left, cut enums to 16 values and the file to 64 templates, then take the number out.

Nothing is removed from the extension surface.

## 2026-12-23 Tool research sees the lines that matter and keeps notes

In tool research the model that plans the next read saw the first 4,000 characters of each read and nothing of its own
earlier conclusions. The first long read of a turn could take the answer's room from the others.

- **Off by default.** `TOOL_RESEARCH_NOTES_ENABLED` (measured, default false). While it is off, nothing changes.
- With `true`, it sees the start of a long read and the lines that match the question, with their numbers and
  how many are missing. It may keep short notes on lines it was shown and sees them in later steps. After a further
  search it sees the new excerpts first.
- The answer gives every read a fair share of the room when not all fit whole, and keeps the lines that match.
- No read is added and no limit moves. The notes are not shown to the reader or the answer model, and are not logged or stored.
- To try it: run the [qualification](eval.md#tool-research-qualification) with the key off and on, then ask about a member
  whose deciding line stands near its end ([deploy](deploy.md#tool-research-notes)).
- To go back, take the key out and deploy.

Nothing is removed from the extension surface.

## 2026-12-23 The GitLab pipeline starts on OpenShift, and says what is missing

Three faults of ours stopped the pipeline in the gap: Qdrant could not write its data as OpenShift's random user, the file
named the service images by a digest that the bundle never brings, and the runner examples had no place for two files that
the jobs need. Start with [the guide](runbooks/gitlab-pipeline.md): what you see, the cause, the fix.

- **Two new first jobs.** `setup` checks variables, runner files, kit image, code owners and tag protection, and names every
  fault at once with its fix. `setup-services` starts Qdrant and OpenObserve and asks them. If one fails, nothing else runs.
- **Qdrant writes below `/tmp`** in every job. No setting is needed.
- **Service images** are named by the digests that `airgap:load` pushes. After the load, run
  `sh scripts/airgap/ci_service_images.sh <CI_APPROVED_REGISTRY>` on the bastion: it copies them to the CI path when that is
  another one, and prints whether `CI_QDRANT_IMAGE` and `CI_OPENOBSERVE_IMAGE` must be set.
- **Runner examples** mount one read-only volume, `mfr-runner-inputs`, and wait 900 seconds for a pod. The isolation proof
  accepts exactly this volume.
- `CI_TASK_ARCHIVE` and `CI_BM25_CACHE_DIR` are now needed by every pipeline, because `setup` checks both.
- The refusals of an unprotected tag and of `CI_HELM_ARCHIVE` moved from `hygiene` to `setup`.

**If you repaired the pipeline by hand, undo this after the import:**

- Your edits in `.gitlab-ci.yml`: take the release's file whole. If an edit is listed in `gap/patches.md`, retire it there.
- Your own Qdrant or OpenObserve digests: set the two variables above instead, only if the command prints them.
- A copy of the images under the `images.txt` digest: no longer used.
- `QDRANT__STORAGE__...` project variables: delete them, they never reached Qdrant. The same names in the runner's
  `environment`: take the line out.
- Your own volume or ConfigMap for the Task archive and the BM25 files: it may stay when it is read-only and the two variables
  point into it, but the isolation proof accepts only `mfr-runner-inputs`.
- Keep the pull Secret in the runner's namespace, the runner tags and your resource limits.

Then run `python3 -I scripts/gap_codeowners.py refresh` and commit: `scripts/gitlab_setup.sh` is now a protected file.

Nothing is removed from the extension surface.

## 2026-12-23 limits.yaml for limits without a key

Some limits were constants of the release, so a site that reached one had to wait for the next release.

- **Off until you write it.** One optional file, `limits.yaml` beside `airgap.env`, named by the new key `LIMITS_FILE`.
  Without it, and for every limit it leaves out, nothing changes.
- Copy `limits.yaml.example`, take the comment sign away from what you change, set `LIMITS_FILE=limits.yaml`, run
  `airgap:validate` and `airgap:deploy`. [The table](deploy.md#limits-file) says for each limit what it is, its default
  and range, what a user notices when it is reached, and which pods restart.
- A wrong name, type or value, and a contradiction with another setting, are refused before anything is deployed, with
  the line.
- With the key set, the host's Python needs PyYAML.
- To go back, take the limit out of the file, or remove the key and move the file away, and deploy. The one exception is
  `openobserve.storage_size`: a volume that has grown never shrinks, so keep that line.
- Longer lists of names and pages in the summary of a long chat (`chat.kept_names_chars`, `chat.kept_citations`) take only
  room that is free in the prompt; `airgap:validate` says when CHAT_COMPACT_AT_TOKENS leaves too little.
- `chat.message_max_chars` also sets the largest request that the proxy in front of Open WebUI takes, and
  `deploy.rollout_wait_s` also how long Kubernetes lets a workload stand still before it calls it failed.
- What it holds: how much of a live read, a manual excerpt, a chat message or a long chat the model sees; rows, bytes and
  templates of Splunk; bytes of GitLab files, z/OS members and job logs; how long an ingest, its Job and the deploy
  commands wait; the size and memory of OpenObserve; the part of requests that is traced. The two counts of refused z/OS
  names can only be lowered.
- For the GitLab fork: `scripts/airgap/limits_file.py` and `src/rosetta/limits.py` run on the bastion, so they are on the
  protected list (`python3 -I scripts/gap_codeowners.py refresh` after the import). A `limits.yaml` is ignored by git.

Nothing is removed from the extension surface.

## 2026-12-23 More live reads in one answer

- The highest values of four keys go up and no default changes: `TOOL_RESEARCH_MAX_STEPS` to 30, `TOOL_RESEARCH_MAX_ZOS_CALLS`
  to 20, `TOOL_RESEARCH_MAX_SPLUNK_CALLS` to 8, `TOOL_RESEARCH_MAX_GITLAB_CALLS` to 12.
- New key `TOOL_RESEARCH_MAX_SOURCE_CALLS` (1 to 30, default 12): the reads of z/OS, Splunk and GitLab together, a fixed 12 so
  far. For long investigations raise it together with the source's own key, the steps and
  `TOOL_RESEARCH_STAGE_BUDGET_S`; `airgap:validate` says which of them still holds an answer back.
- `INGEST_SWAP_INDEX_WAIT_S` now takes up to 172800 seconds. It must stay below the deadline of the ingest Job, 86400 seconds
  unless `ingest.job_deadline_s` of `limits.yaml` says more.

## 2026-12-24 An investigation of one problem, with its reads and causes shown

Tool research answers one question from a few reads. It does not keep several possible causes side by side or say what would rule one out.

- **Off by default.** `INVESTIGATION_READS` (measured, default 0). At 0 nothing changes. It needs a z/OS, Splunk or GitLab tool of tool research.
- Above 0, a message at the answer level High that starts with the word investigate starts a round. The answer shows a log while it works: the
  possible causes, each read, and the lines noted for or against a cause. Then comes a report: the cause with "Best supported by the checks",
  "Likely" or "Not found", each statement with the line it stands on, the other causes, and what was not checked.
- At Low and Medium such a message is answered as an ordinary question. A user who could start an investigation at High is told so in the status above the answer:
  "This was answered as an ordinary question: an investigation needs Rosetta – High."
- `more` or `continue` goes on from there, alone or with a colon and your own words (`more: look at the volume`). Any other message is an ordinary question.
- Code copies every line and decides the word, from lines read in that round. It cannot tell a wrong cause whose lines fit, so read them before a change.
- If a round comes to no report, the ordinary answer follows from the same reads.
- No permission widens: every read is checked, limited and logged as before.
- To try it: set 10 and a longer `TOOL_RESEARCH_DEADLINE_S`, deploy, and ask about a past problem whose cause is known
  ([deploy](deploy.md#investigation)). To go back, take the key out and deploy.

## 2026-12-23 The settings file is read as data

Until now the scripts ran `airgap.env` as shell text. They now read it, and run nothing in it.

- **A file of plain `KEY=value` lines works as before**, with the same quotes, comments, `export` and Windows line ends, and
  what the shell sets still wins. Every example file of a former release reads the same, but the first, which used `${REGISTRY_INTERNAL}`.
- **A line that is something else stops every stage before anything runs**: `$NAME`, `$(command)`, `;`, `~/`, `readonly`, a
  backslash outside single quotes, a second command. The message names all such lines at once, with what to change, and no
  value ([forms and changes](deploy.md#settings-file)). Run `airgap:validate` before the upgrade.
- **Settings can live in git**, one folder for each namespace, with the release they belong to in a file `release`. A command from
  another release's workspace then stops with `E_SETTINGS_RELEASE` ([settings in git](deploy.md#settings-folder)). In a file that git
  tracks, `KC`, `SKOPEO_ARGS`, the two trust keys and `AIRGAP_BUNDLE_DIR` are refused: export them in the shell. An `airgap.env` that is
  not in git keeps them, with a notice from `airgap:validate`.
- A role list or z/OS name list in several quoted pieces (`'A','B'`) is now accepted: its value is exact.
- No key is added. To go back, use the older release's workspace; it reads the same file.

Nothing is removed from the extension surface.

## 2026-12-24 One command for a change, one change at a time, and a check for drift

- **`sh scripts/airgap/apply.sh`** checks the settings, shows what a deploy would change, asks, deploys, proves and records the result.
  `--show` only looks. Settings come from the file: a key that the shell exports is refused by name (`E_SETTINGS_SHELL`). The commands you use now, and their order, stay as they are ([one command](deploy.md#one-command)).
- **deploy, ingest, the pipeline and `retire_legacy.sh --rollback` exclude each other now.** The second one stops with
  `E_CHANGE_RUNNING` or `E_INGEST_RUNNING` before any change. **The login needs get, create and delete on ConfigMaps** of the
  namespace. A command that was killed outright leaves its lock; the message has the line that removes it
  ([one change at a time](deploy.md#change-lock)).
- **Two more stops before a deploy:** another `EMBED_MODEL`, `EMBED_MODEL_REVISION` or `DENSE_DIM` than the live index was built with
  (`E_EMBEDDING_CHANGED`; the pipeline builds the new index first), and a Helm record that a killed deploy left "pending"
  (`E_HELM_PENDING`, with the remedy).
- **`sh scripts/airgap/drift.sh`** compares the cluster with the last deploy and with the settings, and changes nothing. Exit 0 is the same, 1 is
  different, 2 is not compared. It may run every night ([drift](deploy.md#drift-check)).
- **`auto_deploy.sh` is off** and nothing starts it. A site can let it deploy merged settings to one development namespace
  ([automatic deploy](deploy.md#automatic-deploy)); ADR-0009 is amended for it.
- To try it: run `apply.sh --show` after an ordinary deploy. It must say "no change" for both parts.
- No key is added. To go back, use the older release's workspace. It does not know the lock, so let no newer command run beside it.

Nothing is removed from the extension surface.

## 2026-12-24 The model picker holds Low, Medium and High

- Open WebUI lists three Rosetta models and no other, whatever is switched on: "Rosetta – Low" (the former "Rosetta – quick"),
  "Rosetta – Medium" (the former "Rosetta") and "Rosetta – High" (the former "Rosetta – thorough"). The ids behind them are the
  same, so grants and chats stay. The entries for research, tool research and State of play, and those of further models, are gone.
- **After the deploy, once: an admin renames the three models by hand.** Until then users see the three levels under their earlier names,
  and they work. Signed in to Open WebUI: your picture at the bottom left, **Settings**, under **Admin** and **AI** click **Models**. For
  each of the three click the pencil, change the name, click the line **Description** and type the description, check the
  group under **Access**, click **Save & Update**. The names, the descriptions and every click are in [the steps](deploy.md#owui-model-rows). The deploy prints a line that
  points there. A new site has nothing to rename.
- The rows of the entries that are gone are in nobody's picker. An admin can delete them (in the same list: **Available**, **Unavailable**, the
  three dots, **Delete**) or leave them.
- A user who was granted only an entry that is gone needs a grant on the three, or sees no Rosetta model. Tell users to load an
  open browser tab again. A chat of an entry that is gone goes on at the user's default model.
- **A grant no longer limits tools or models.** Until now only users with a grant on the tool-research entry, or on the entry of a further model, could use the
  tools or that model. Now everyone with a grant on a level can: the groups in `ZOS_TOOL_GROUPS`, `SPLUNK_TOOL_GROUPS` and
  `GITLAB_TOOL_GROUPS` decide who may use a tool, and the model keys of the department or the user decide about a model that the site put on a level. Check these before the deploy if a grant was
  your limit.
- Live tools need no entry: at every level the agent offers the sources that the user's groups permit (`ZOS_TOOL_GROUPS`,
  `SPLUNK_TOOL_GROUPS`, `GITLAB_TOOL_GROUPS`) and answers everybody else from the manuals. The rules are in
  [ADR-0017](adr/0017-tool-directed-research.md).
- A data set that a question names is read as before at every level, also when `dataset_read` is not in `TOOL_RESEARCH_TOOLS`. While tool
  research is on, that read is admitted by the mode's secret: revoking `ZOS_READ_PIPE_SECRET` alone does not stop it
  ([what does](deploy.md#owui-tool-research)).
- With `RESEARCH_MODE_ENABLED=true`, High makes the follow-up searches of the former research entry.
- State of play, where it is switched on, is asked for with a message that says only `State of play`.
- The models file takes an optional `levels` block: model, effort and planning steps of each level
  ([deploy](deploy.md#answer-levels)). Without it nothing has to be changed. With several models served, `airgap:validate` names each
  model that no level uses.
- An answer that could have used a live tool and read nothing is now kept in the feedback store and can be rated.
- The Open WebUI pod no longer has `RAG_RESEARCH_MODE` and `RAG_MODELS`; `RAG_LEVELS` is new and set by the chart.
- To go back, deploy the earlier release. An entry whose row was deleted needs its grants again, and the names of the three are
  changed back by hand.
- For the GitLab fork: `src/rosetta/levels.py` runs on the bastion, so it is on the protected list
  (`python3 -I scripts/gap_codeowners.py refresh` after the import).

## 2026-12-23 OpenObserve 1.2.0, and what going back needs

- The bundled OpenObserve moves from v1.1.2 to v1.2.0, for upstream security fixes. Traces, metrics and the dashboard stay:
  the first start upgrades the volume `openobserve-data` by itself. You do nothing, and there is no key.
- **That upgrade of the volume cannot be undone:** v1.1.2 does not start on it. To keep the traces and metrics when
  you go back, [copy the volume](deploy.md#openobserve-copy) before this upgrade. If v1.2.0 does not start, see
  [what to do](deploy.md#openobserve-does-not-start).
- **Check the namespace quota before the deploy: OpenObserve's memory limit rises from 1Gi to 2Gi**, because v1.2.0 needs up to about
  twice the memory. The namespace needs 1Gi more free in `limits.memory`; requests and CPU stay. The rollout needs no more than that: the
  old pod stops before the new one starts (`Recreate`). If the quota is short, the old pod is gone, the new one is refused, and the deploy
  stops at OpenObserve; the agent keeps answering.
- To go back, follow [going back](install_and_ops.md#going-back), and before you deploy the release before, give OpenObserve
  a volume that release can read ([steps](deploy.md#openobserve-going-back)). Otherwise that deploy fails at
  OpenObserve, after the agent.

Nothing is removed from the extension surface.

## 2026-12-24 A job list drops no word of a row, and reads a limit notice before the heading

- **Rows without a job class.** An unknown completion such as `FLUSHED` was taken for the class and left out. It is now shown after
  `completion as listed:`, as in rows with a class. When a row does not settle whether a word is the class or the completion, it is
  shown after `class or completion as listed:`. A single character that stands outside the
  class column is no longer left out either: `F RC=0000` there is shown after `completion as listed:`. All other rows that were
  understood read as before.
- **The z/OS server's limit on a list** (`JESENTRYLIMIT`) is now also read when its notice stands before the heading line, so the
  list no longer counts as complete. In a list by name and owner, any other line of text before the heading is counted as one that could
  not be read, and the list then counts as a part, also when no job matched.
- Nothing has to be set. To see it: ask for the status of jobs by name and owner when more jobs match than the server lists.

Nothing is removed from the extension surface.

## 2026-12-24 Metrics of every agent pod

- With `METRICS_ENABLED=true` and the bundled OpenObserve, the collector now scrapes every agent pod. Until now it reached one
  of them at random every 15 s and stored all of them as one series, so rates were wrong and metrics came and went.
- You do nothing, and there is no key. The deploy adds one Service, `rag-agent-pods` (no address of its own, for the collector
  only), and replaces the collector pod once. If the namespace has a quota for Services, it needs room for one more.
- The collector still has no right on the Kubernetes API.
- **Your own queries and dashboards on `rag_*` metrics:** each pod is a series of its own, `service_instance_id="<pod address>:8080"`.
  Sum over it: `sum by (outcome) (rate(rag_requests_total[5m]))`. Older data is stored as `rag-agent:8080`; do not compare across the upgrade.
  The dashboard "Model performance" reads traces and does not change.
- Metrics take more space: with three agent pods 0.2 to 0.8 GB for 14 days, where one series set took 0.04 to 0.2 GB
  ([headroom](deploy.md#trace-backend)).
- To go back, deploy the earlier release; it removes the Service and replaces the collector pod.

Nothing is removed from the extension surface.

## 2026-12-24 A check for long answers, and clearer messages

- **Correction: undo your edits in `.gitlab-ci.yml` before the import, not after it.** This replaces the first point of "undo this after the
  import" in the entry "The GitLab pipeline starts on OpenShift, and says what is missing". `scripts/gap/import_release.sh` stops on an edit that is
  not listed in `gap/patches.md`. Revert the edits on `main` through a merge request, so that the file is the one of the release you imported
  last; if an edit is listed in `gap/patches.md`, take its entry out in the same merge request. The other points stay: do them after the import.
- **Correction: the deploying login also needs `patch` on ConfigMaps for `apply.sh`,** beside get, create and delete. The entry "One command for a
  change" named only those three.
- **New command: `sh scripts/airgap/long_answer_check.sh`.** It shows whether the Route and the proxies before Open WebUI carry an answer longer
  than 300 seconds. It holds one browser connection for 30 seconds longer than `ROUTE_TIMEOUT_S` and prints one verdict. No sign-in, no
  question, no change ([long answer check](deploy.md#long-answer-check)).
- **New key `LONG_ANSWER_CHECK_PASSED`**, the new name of `TOOL_RESEARCH_SPLUNK_PACED_CHECK`, because every long answer of tool research needs it, not
  only one with Splunk. The former name still counts, and `airgap:config check` says that it is the former one. You need not change anything.
- `airgap:validate` prints a notice when `INVESTIGATION_READS` is above 0 and no z/OS, Splunk or GitLab tool is listed.
- A pipeline that builds the new index first, as planned, no longer prints a line with FAIL before it does so. It says
  "Not deployed yet, as planned". When a setting for that is missing, it stops with FAIL as before.
- To go back to an earlier release, write the former name of the key again: that release does not know the new one.

Nothing is removed from the extension surface.

## 2026-12-24 A reranker that fails no longer stops the answers, and can be checked

For sites with `RERANK_ENABLED=true`, or that think about a reranker. With it off nothing changes.

- **A question is answered when the reranker fails or is late.** Until now such a question ended with an error and the agent pods
  became unready. Now the search keeps its order from before the reranker, and the pods stay ready. That
  order is close to the one with the reranker off, not exactly it, because more passages were read for the reranker. Late means longer than a quarter of
  `REQUEST_DEADLINE_S` for one search (67.5 s at 270).
- **To see it:** such requests have the outcome `rerank_failed` on the panel "Turns that did not end well, by reason", every response carries
  `rerank_failed: true`, and `/healthz` shows `rerank: false`. The reader of the answer is not told. An alert on unready pods no
  longer covers the reranker: watch the outcome. `airgap:smoke` and `check_live.py` still refuse a deployment whose reranker is down, and an evaluation
  counts such an answer as an error.
- **`RERANK_CONCURRENCY`** (1 to 8, default 1): how many rerank requests of one search run at the same time. Raise it only as far as the platform
  team agrees: each agent pod sends at most this many times the searches it is scoring. While requests of a failed search still run, new
  searches are not scored and are marked `rerank_failed` too ([the exact bound](retrieval.md#rerank-in-flight)).
- **`RERANK_PROMPT`** (`none`, `qwen3_reranker`, `zerank2`, default `none`): the words that the model expects around question and passage. Some
  rerankers give wrong scores without them, and also when they are there twice.
- **One command says which value is right:** `probe_gateway.py --probe-rerank` in an agent pod, before `RERANK_ENABLED=true`
  ([steps](install_and_ops.md#rerank-probe)).
- A site that sets neither key sends the same requests as before and gets the same order from a reranker that answers in time.

Nothing is removed from the extension surface.

## 2026-12-24 An ingest that cannot be published stops before it embeds

- An ingest now looks at its start for what would make its end refuse: a served document whose file is gone, was
  moved to a folder that gives it other labels, or was relabelled; a file that cannot be opened, has a name that cannot be a document id or is
  over a bound on bytes, pages or line length; and collection distribution values that do not fit. It stops with
  `refused_before_embedding` before the first embedding request and before it writes anything. Until now a rebuild
  said so only after it had embedded the whole corpus.
- The Job log names every document, file and setting, each with what to do
  ([steps](install_and_ops.md#refused-before-embedding)). There is no build to abandon after such a refusal, unless an
  earlier run left one. When ten or more served documents, or more than half, are missing, it says first to check that
  the document folder is mounted.
- One file that cannot be opened used to be recorded as that file's error while the other documents were embedded, and
  the run then ended unpublished. It now stops the run first.
- The checks at the end stay. If your monitoring searches for `unmarked residue` or `representation migration
  incomplete`, add `refused_before_embedding`.
- There is no key, and nothing stored changes: no new ingest is needed.

Nothing is removed from the extension surface.

## 2026-12-24 An ingest waits when the embedding endpoint is busy

- When the embedding endpoint answers 429 (too many requests), an ingest now waits and sends the same request again. Until
  now the document failed at once, and a short burst left the run unpublished after hours of work.
- It waits as long as the endpoint asks (`Retry-After`), 60 seconds at most at a time; without that, from 1 second up to 30.
  All requests of the worker pause together. A request that waited 5 minutes fails as before, and if the endpoint
  answered nothing in that time, the worker's next requests fail without a wait until one is answered.
- The Job log shows one `embed_wait` line per wait and one `embed_waits` sum at the end
  ([what to do](install_and_ops.md#ingest-endpoint-busy)). For an endpoint that is often busy, lower
  `EMBED_REQUEST_STREAMS` or `INGEST_WORKERS` as before.
- Only 429, and only in the ingest: a question still fails at once. There is no key, and nothing stored changes: no new
  ingest is needed.

Nothing is removed from the extension surface.

## 2026-12-24 Finding a z/OS library by a pattern (off by default)

- New z/OS tool `dataset_list`: when a question gives only the first qualifier and a part of a library's name, the agent can ask z/OS
  for the names that fit, for example `PAY1.**.PARMLIB`, and then read the right one. The first qualifier must be written out. Nothing is
  recalled from tape or mounted.
- It is off until you add the name to `ZOS_READ_ENABLED_TOOLS` and `TOOL_RESEARCH_TOOLS`; there is no new key. Set
  `TOOL_RESEARCH_MAX_ZOS_CALLS` to 4 or more with it. Steps, first test and going back:
  [finding a library by a pattern](deploy.md#dataset-list).
- **Before you switch it on where the security product decides what is read:** users of `ZOS_TOOL_GROUPS` then see every name that fits, also of
  data sets that the z/OS user may not read. With name lists they see only names on the lists, and how many others fit.
- A member prefix may now also be written as `PROG*`.

Nothing is removed from the extension surface.

## 2026-12-24 Looking inside a long z/OS data set (off by default)

- New z/OS tool `dataset_lines`: the agent can look through a long data set or member for a text and gets the lines that hold it, with their
  numbers and the lines around them, or read it on from a line. Until now it saw only the start. Useful for listings, SYSLOG kept in
  a data set and large members.
- It reads only what `dataset_read` may read, and hides passwords and keys as a read does. Every answer says how far was looked;
  "not found" is said only when all of it was.
- It is off until you add the name to `ZOS_READ_ENABLED_TOOLS` and `TOOL_RESEARCH_TOOLS`; there is no new key. Set
  `TOOL_RESEARCH_MAX_ZOS_CALLS` to 4 or more with it. Steps, first test and going back:
  [looking inside a long data set](deploy.md#dataset-lines).
- The limit `zos.max_log_scan_bytes` now also bounds how much of a data set one search looks through. Its default stays.

Nothing is removed from the extension surface.

## 2026-12-24 An identifier that is not in the manuals is named

- **Off by default.** `ANSWER_NOT_FILED_ENABLED` (new, measured, `true`/`false`): when a question names a message identifier,
  completion code or manual number that no indexed page holds, the answer opens with "Not in the indexed manuals: …" and the
  model is told not to explain it beyond what the question, a pasted text or a live read says. A question about nothing else gets
  page titles instead of excerpts.
- It says nothing when a lookup failed or was late, when the word may be something else, such as a job or a volume, or when a
  manual prints a range that holds the identifier or a form that could stand for it (`IEA49xx`). Completion codes seldom get a line.
- To try it: set the key, validate and deploy, and ask about a message with a number that does not exist
  ([steps](deploy.md#not-filed)). No new ingest is needed.
- To see it: `not_filed` in the response and the answer log line, and the outcomes `not_filed` and `not_filed_lookup_failed` in the
  feedback report.
- To go back, remove the key and deploy.

Nothing is removed from the extension surface.

## 2026-12-24 A message number is found with or without its type letter

- A question may name a message as the console shows it or as the manual prints it: `QQZAB1234` now finds the entry that the manual
  prints as `QQZAB1234I`, and the other way round. Until now such a question often got an answer without the message's own entry.
- A long question that names a message exactly as printed no longer misses the entry that its search had already found.
- A question that names a manual gets the entry of that manual; when the search finds nothing in the named manual and goes on without it, an entry of another manual can appear.
- You do nothing: there is no key, and the index is not rebuilt.
- A question whose message number the search does not find as written costs one more read of Qdrant. If that read fails, the
  answer is the one of before, and the agent's log has one warning, `printed_form_fallback`.
- The rule: [retrieval](retrieval.md#printed-forms).

Nothing is removed from the extension surface.

## 2026-12-24 A completion code is found beside a step, job or member name

- A question such as `abend S0C4 in STEP01` now gets the passages that explain the code first. Until now the search
  looked for passages that fit the code and the name together, and the explanation of the code was often missing.
- This replaces the sentence of 2026-12-22 that a question with a member beside a code is searched as before.
- The other places are filled as before. `abend S0C4 after a change of IEASYSxx` gets the explanation of the code and the
  passages on the member; the code takes at most half the places.
- You do nothing: there is no key, and the index is not rebuilt.
- Only a question that names a completion code beside such a name, and no message, costs one more read of Qdrant. If that
  read fails, the answer is the one of before, and the agent's log has one warning, `code_entry_fallback`.
- The rule: [retrieval](retrieval.md#2-prefetch-and-filters).

Nothing is removed from the extension surface.

## 2026-12-24 Data set names and codes in a question are read as they are written

- With z/OS reads on, a data set name in backticks or in a pasted DD statement (`DSN=`) is now read; a name with a generation after it, `NAME (-1)`, is refused instead of reading `NAME`.
- `RSN X'008'` and `return code X'008'` are no longer searched as completion code 008; `abended with return code X'0C4'` still is one.
- A question with a four-digit abend, such as `abend 4038`, now gets the same choice of passages as a question without a code, because the search reads no code in it.

Nothing is removed from the extension surface.

## 2026-12-24 Small traps for operators removed

- **The context window is checked without a models file too.** `airgap:validate` and `airgap:deploy` ask the model server for
  its window and stop before any change when `LLM_MAX_MODEL_LEN` (unset: 262144) is larger. A server that does not state its
  window gives the line `Served window: NOT verified` and stops nothing ([served window](deploy.md#served-window)).
- **An evicted pod no longer stops a deploy, prove or a disposal.** A pod that has ended stays in the list, but runs nothing. Only
  pods that run or are to run are now compared with the release's images. A pod that waits with a wrong image is still refused.
- **A changed chat purge script restarts Open WebUI.** Until now the old script ran on until something else restarted the pod.
  **The Open WebUI pod restarts once with this upgrade,** also when nothing else about it changed.
- **A killed ingest no longer leaves copies of manuals behind for good.** They stayed on the `ingest-work` volume. The next ingest
  removes them and writes `parse_leftovers_removed` with their number to the Job log; it never touches those of an ingest that
  is running. You do nothing, and no new ingest is needed for it.
- **The alert for the feedback purge.** The one suggested in two documents fired after every restart of the feedback service. If you
  copied it, replace it with the three in [purge alerts](observability.md#purge-alerts).
- **A disposal and a deploy no longer run at the same time.** `generations.sh dispose` and `dispose-snapshots` with `--execute` now
  take the [change lock](deploy.md#change-lock) that deploy and ingest use: the second one stops with `E_CHANGE_RUNNING` and changes
  nothing. The login needs get, create and delete on ConfigMaps, as for a deploy. After a disposal that was killed outright,
  remove its lock with the command in that message, then run the same disposal again: only then does the agent come back.
  A Job that runs on after its command has stopped holds no lock: wait until it has ended before you deploy.

Nothing is removed from the extension surface.

## 2026-12-24 An order for a script is read as one, whatever its wording

- "Write a REXX exec ..." was read as a request for code, but "I need JCL that copies a VSAM file", "Metal C function int f(...) that
  ...", "REXX: a small exec that ..." and "Sort this by column 1. JCL please." were not. They are now, in the chat and in
  `/v1/answer`. The message must order a new script, say what it must do, and ask nothing.
- What changes for such a message: it gets the instructions for code, as "Write a ..." does, so the answer has another style. The
  settings for hard questions apply to it too (`LLM_REASONING_EFFORT_COMPLEX` and the like); by default they are the same as for any
  other question. Where the script check is on, it checks these answers too. No instruction text changed.
- A question stays a question: "Do I need JCL to define a GDG base?", "JCL to COBOL symbol passing". So does a report: "JCL to sort a
  file ends with ICE046A", "Our exec reads DD INPUT and returns 8". Beside a message identifier or a completion code the message must
  say more of what the script does; "Write a ..." does not have to.
- An instruction to an operator stays a question too: "Delete a job from the output queue", "I need steps to recover a catalog".
- Some orders are still not recognised: those that do not name the script ("same idea, but run REPORT when UPDATE ends with 4"),
  "how about a REXX that ...", and "add a step that ..." without the job in the message. Start with
  "Write a ..." then. A few remarks may be taken for an order, for example "we need a job that runs every night to be moved".
- Where the first places of a request for a script are on: a request that names two languages gets guidance and a script for both, and the
  request decides which is written: "Write a job that runs this exec", "Convert this job to REXX". A job or a step counts as JCL, an exec
  as REXX.
- Hebrew orders ("תן לי REXX שקורא קובץ", "JCL להעתקת ספרייה") are read this way only with `QUERY_HEBREW_MARKERS_ENABLED=true`.
- There is no key for this alone. `ANSWER_CODING_MODE_ENABLED=false` in `airgap.env` and a deploy turn coding mode off as a whole,
  also for "Write a ...", and with it the script check.
- To see it: ask "JCL to copy a data set". It is now handled as "Write JCL to copy a data set" is.
- The rule: [agent](agent.md#script-wanted).

Nothing is removed from the extension surface.

## 2026-12-24 The dashboard shows whether saved questions and answers are still deleted

- **Who this is for:** sites with `FEEDBACK_ENABLED=true`, `METRICS_ENABLED=true` and the bundled OpenObserve. For all others nothing changes, except that with
  metrics on, the line about the feedback service in `airgap:validate` and `airgap:deploy` now also names platform monitoring, which could reach it before too.
- The feedback service deletes saved questions and answers when their time is over. Until now a site that has only the bundled
  OpenObserve was not told when that stopped working. The collector now reads the service's own counts, and the dashboard "Model performance" has one
  more panel at the end, "Clean-up of saved questions and answers: hours since it last worked". Up to about 25 is normal. Above 48,
  old ones may still be stored: see `oc -n "$NAMESPACE" logs statefulset/rag-feedback`.
- You do nothing, and there is no key. The deploy replaces the collector pod once. That pod now mounts the token of `FEEDBACK_SECRET`, and the
  policy `rag-feedback-ingress` admits it on port 8080 ([network](deploy.md#feedback-service)).
- OpenObserve cannot send an alert. A site with platform monitoring can set up
  [three rules](observability.md#purge-alerts) there; the panel's own query does not work on it. The rules do not find a
  clean-up that keeps failing while the pod restarts more often than every two hours: only the panel shows that.
- To go back, deploy the earlier release.

Nothing is removed from the extension surface.

## 2026-12-24 A z/OS job is not called absent when the search for it was refused

For sites with `job_status` or `jes_spool_read` in `ZOS_READ_ENABLED_TOOLS`, and for `member_list`. No key is added.

- **Refused filters.** When the read-only z/OS user may not search by owner, job name or status, z/OS keeps its old filter and
  still answers with the code for success. Rosetta then searched only that user's own jobs and could answer "No matching jobs."
  about a job that exists. Jobs that z/OS lists and that fit the question are now shown, under the line "This list may be
  incomplete, because z/OS did not confirm the filter: JESOWNER.". With no such job the question ends as `jes_unavailable`; in the
  chat, "the z/OS JES interface is unavailable". A job asked for by its number is still found where the user may see it;
  after a refused `JESOWNER` only if it is the user's own and its name begins with the user's id. The bridge's log has the line `mcp bridge: job filters not confirmed: JESOWNER`, with the names of the filters.
- **No job matches.** When z/OS says so, the answer is "No matching jobs.". It was a failure or a timeout before.
- **Member lists.** When lines of a library's directory could not be read and no member can be shown, the list says "No matching
  member is shown." and how many lines were left out. It said "No member matches." before.
- To see it: run the site probe with `--job-id`. Its new line `zos.jes_filters` reads `fail` when the user may not search; the
  z/OS team decides whether it should ([deploy](deploy.md#tool-research-job-tools)).

Nothing is removed from the extension surface.

## 2026-12-24 Several z/OS systems, off by default

- **New: `ZOS_SYSTEMS_FILE`.** A site that reads more than one z/OS system names them in one file, with one entry for each z/OS service
  user. Each entry gets a connector of its own: its own password, token, network rule, groups and stop after a refused logon. One that
  is down or refused does not stop the others. Start with `docs/systems.example.yaml` and the [procedure](deploy.md#systems-file).
- **You do nothing if you read one system.** Without the key the rendered objects, the prompts and the answers are the same as before.
- **What users see with the file.** Every z/OS name carries its system, as in `SYSA:OPS.PROCLIB(PAY)`. If the question names no system, the answer says which one was
  read and why, or asks which one is meant. Users see only the systems open to their groups.
- **What may be read is decided by the security product alone.** The file takes no lists of names. A hint tells the model what to prefer and
  never refuses a read.
- **Users can paste a name as an answer shows it,** `SYSA:OPS.PROCLIB(PAY)`, in any case and in quotes.
- **In a long chat** the system named last is kept when old messages are summarised or left out. A chat with a summary from an earlier release asks once which system is meant.
- **Deploy checks for a stopped logon first:** a new pod would send a password again that z/OS has refused. The check covers the way back to the single-system keys, and it
  still knows of the refusal after reads were turned off or an entry was left out. A moved pod may still try once more ([logon stop](deploy.md#zos-logon-stop)). With the
  single-system keys only, a deploy goes on as before and prints a notice.
- To turn it off: remove `ZOS_SYSTEMS_FILE`, set the single-system keys again, move the file away, and deploy. If deploy refuses because z/OS had refused a logon, correct the password first.

Nothing is removed from the extension surface.

## 2026-12-24 Badly rated questions can be asked again after a change

- **One command shows what a change did to the answers people rated bad.** `sh scripts/airgap/replay_rated.sh` asks them again on the
  running build, once with the excerpts of then and once with a new search, and prints a table without any text. With `ANSWERS=screen` or
  `ANSWERS=<new file>` it also shows the old and new answers for a person to judge
  ([runbook](install_and_ops.md#replay-rated-answers)).
- **Off by default.** `FEEDBACK_REPLAY_ENABLED` (default false, needs `FEEDBACK_ENABLED=true`) keeps with each answer the earlier messages of
  its chat and which excerpts the model was given. While it is off, records, prompts and the rendered manifests are as before; the command works,
  but asks each question without its chat and only with a new search.
- **Never kept:** temporary chats, and any chat whose earlier answers are not all proven to be Rosetta's own and without z/OS, Splunk or
  GitLab. The command says so for such a case and asks the question alone.
- **Exports of a large store** no longer need memory in proportion to it: records are read and written one by one beside the
  running service, and the scheduled purge is not held up. An export that ends early has no last line, and an import refuses it.
- **Users are told:** with the key on, the notice in Open WebUI has one more sentence.
- To see it: turn the key on, deploy, ask a question and a follow-up, rate the second answer Bad, then run the command.
- **Exports:** an ordinary export leaves the chat messages out and says so; add `--with-replay` for a backup.
- **Going back** to an earlier release: take the key out of `airgap.env` first. The store opens there as it is.
- The rules: [agent](agent.md#replay-part), [deploy](deploy.md#feedback-replay), ADR-0005 (amendment).

Nothing is removed from the extension surface.

## 2026-12-24 A data set that an earlier answer read can be read again

For sites with `TOOL_RESEARCH_EARLIER_READS_ENABLED` on where the security product alone decides which data sets are read. No key is added.

- **What was wrong.** The planner was told that a data set in the list of earlier reads counts as named in the question. The check of its
  choice did not count it, so a follow-up that did not repeat the name often ended with "the model asked for a read with arguments that are
  not permitted". This showed most in long chats, after older messages were summarised.
- **Now** a data set or library in that list counts as named, with any member of it. Of a pattern in the list
  only the first qualifier counts. With several z/OS systems it counts only on the system it
  was read on. Text that only looks like the list adds no name, and the list still names no job.
- **What may be read** is decided as before by the bridge and the security product.
- You do nothing. With the key off, and at sites that keep a list of data sets, nothing changes.

Nothing is removed from the extension surface.

## 2026-12-24 Assemble and disassemble on a z/OS test system, off by default

- **New, for a site that allows it: users can order a job in the chat.** "Assemble this on SYST" with a source, or "disassemble member X of library Y on
  SYST", runs one job on the test system and answers with the return code, the assembler's messages by line, or the source. "Listing of", "log of" and "source of" its id show more.
- **You do nothing if you do not want it.** Without a `jobs` block in the systems file nothing changes, on z/OS or in any prompt or object.
- **To try it:** follow the [first set-up](deploy.md#zos-jobs). It needs one path to write under, a wider z/OS profile, your own JOB statement and a group of users.
  `scripts/airgap/zos_jobs.sh` prints the finished job without sending it, and runs a self-test that says which step fails.
- **What you should know first:** everybody in the group sees and can delete everybody's jobs; what a job may touch is decided by the z/OS profile alone;
  an order goes to z/OS once, and if a connection breaks the answer says that it is not known whether the job ran.
- To turn it off: `enabled: false` in the block, and deploy.

Nothing is removed from the extension surface.

## 2026-12-25 z/OS can be read over z/OSMF, off by default

- **New: `connection: zosmf`** in an entry of the systems file, with a `zosmf` block (host, address, port, certificate authority, code page). That system is then read over z/OSMF, z/OS's own HTTPS service,
  instead of FTP: one port, always verified TLS, and one logon for many reads. Left out, the entry reads over FTP as before.
- **You do nothing if you stay on FTP.** Rendered objects, messages, prompts and log lines are the same as before.
- **Tested only with a stand-in, never with a real z/OSMF.** Begin with a test system and run the read-only site check first ([procedure](deploy.md#zosmf)).
- **What may be read is still decided by the security product alone,** and one refused logon still stops the user, on both connections together.
- **What users see:** the same answers. Error messages of such a system say "z/OS" and not "FTP".
- To go back: take the line `connection: zosmf` out and deploy. Leave the `ftp` block and its firewall rule in place until you are sure.

Nothing is removed from the extension surface.

## 2026-12-25 A model writes a REXX program and tests it on a z/OS test system, off by default (proposed 2026-12-24)

- **New, for a site that allows it.** A user writes "new rexx program on SYST" and under it what the program is to do. The answer shows the tests, and the user agrees to them or changes them.
  Then a model writes the program, each version runs on the test system once for each test, and the model corrects it by what was found, until all tests pass or a limit ends the work.
- **You do nothing if you do not want it.** Without `programs` in the `jobs` block of the systems file nothing changes, on z/OS or in any prompt, answer or object.
- **To try it:** follow the [first set-up](deploy.md#zos-programs). It needs [jobs](deploy.md#zos-jobs) that work, a gateway key of its own and a claim of 1 GiB.
- **What you should know first:** programs that nobody has read run with every right of the jobs' z/OS user, so its profile is the only fence. "Passes" speaks of the agreed tests and of nothing else.
  It was tested with a stand-in, never with a real z/OS system.
- To turn it off: `enabled: false` under `programs`, and deploy. The claim stays.

Nothing is removed from the extension surface.

## 2026-12-24 Fewer reads lost to a wrong tool name, a missing member or an old job

For sites with tool research or investigations on. No key is added.

- **Splunk templates.** The model sometimes writes a template's name where the tool's name belongs. The request was refused as an unknown
  tool. Now it runs as that template's search, with the same groups, templates, limits and checks of the values. Any other unknown name is still refused.
- **Libraries.** A read of a library without a member said "was not found, or the z/OS user may not read it". Where the bridge has looked at the data
  set's entry (`ZOS_READ_DATASET_ATTRIBUTES=true`, or no list of data sets), it now says "this is a library, so one member of it must be named". There is no further logon, and it
  is no refused name. Elsewhere the text is as before.
- **Job logs that are gone.** Where the security product decides about jobs, the log of a job that JES does not list now reads "JES lists no job with
  this number for the z/OS user; its output is most likely no longer on the spool". It no longer brings an investigation closer to its end after two refused names. A name that z/OS
  refuses still does, and a refused logon still ends it at once.
- **Unchanged:** the bridge still counts such a job log among a person's 4 refused names in 15 minutes.
- You do nothing. The bridge and the agent come from the same release.

Nothing is removed from the extension surface.

## 2026-12-24 A request for a script starts from your own rules and examples (off by default)

- **New key:** `ANSWER_SCRIPT_PLACES_ENABLED` (`false`, measured). With it on, a message that asks for a new script in JCL,
  REXX, HLASM or C is no longer searched like a question: a step name or an abend code in it does not narrow the search. A question
  about a script that exists ("Why does my JCL end with S0C4?") is answered as before, and "Rewrite this JCL so that ..." with the
  code in the message gets your guidance only.
- The first excerpts are then up to two sections of your guidance (`house/guidance/<date>/`), one of your approved scripts
  (`site/scripts-jcl/<date>/` and the same for `rexx`, `hlasm` and `c`) and one whole example from a manual. They replace the last
  excerpts. Without these folders only the manual example is placed. The prompt says which excerpts these are: the model is told to
  follow the guidance for how a script is written, to keep the structure of the approved script and to use the manual example for
  syntax only.
- An approved script is sent whole or not at all: at most 12,000 characters, which is 145 lines of 80 columns. Use comment
  lines instead of blank lines and leave no blanks at the end of a line: a script is sent only when its text is shown to be that of the
  file you added ([why](deploy.md#script-places)). The agent's log says when a script was found and not sent, and names the known causes.
- The four `scripts-` folders are new names with a meaning. If you keep other documents in folders of these names, move them before
  you turn the key on.
- Known limits: two approved scripts for one request share the room of one, so the longer can be left out. Three languages, or one without
  a folder (COBOL, SQL), get only the guidance that names none. A language that is ruled out and is the only one named ("REXX is no
  option. Write a script") can still be taken.
- To try it: set the key, validate and deploy, and ask for a few scripts that your team wrote before. Begin with "Write a ..."
  ([steps](deploy.md#script-places)). The index is not rebuilt; approved scripts need an ordinary ingest.
- With the key off nothing changes in prompts and answers. The `settings_digest` of the log lines has a new value, because it
  counts every setting that shapes an answer.
- To go back, remove the key and deploy.

Nothing is removed from the extension surface.

## 2026-12-25 Answers in long chats can begin sooner, off by default (proposed 2026-12-24)

For sites that keep long chats whole with `CHAT_COMPACT_AT_TOKENS`. No key is added: `PROMPT_ORDER` takes a third value, `chat_first`.

- **What was slow.** The instructions for one kind of question (code, SPL, a live read) stand at the very beginning of the prompt. When the next question
  was of another kind, the model server read the whole chat again before it wrote the first word.
- **With `PROMPT_ORDER=chat_first`** these instructions open the last message and the beginning of a chat stays the same. A model server that keeps the
  beginnings of prompts then reads only what is new. The prompt has the same words and the same length as before.
- **You do nothing if you do not want it.** With the key unset, or set to `retrieval` or `stable_cache`, every prompt is the same as before.
- **It needs** a model server that keeps the beginnings of prompts, and a gateway that sends every question of a chat to the same replica of the model
  ([what to check](deploy.md#prompt-order-chat-first)). Short chats and single questions gain nothing.
- **Answers were not compared yet.** A model can keep less strictly to an instruction in a message than to one in the system text. Compare the answers of long
  chats in both orders before you keep the value.
- To go back: take the line out and deploy.

Nothing is removed from the extension surface.

## 2026-12-25 A setting that has no effect says so (proposed 2026-12-24)

- **New: one line for each key that is set and changes nothing**, with the reason, from `airgap:config -- check`, `airgap:validate` and `airgap:deploy`. For example:
  `RERANK_CANDIDATES has no effect on the service: RERANK_ENABLED is off`. Nothing is refused for it, and no exit code changes ([rules](deploy.md#no-effect)).
  The notice about `INVESTIGATION_READS` without a z/OS, Splunk or GitLab tool is now such a line.
- **A model window without room for any question is refused before the deployment**, for the site and for each model. Until now a window that left
  1 to 399 tokens beside the reserves passed with a notice, the agent started, and every question was refused ([window](deploy.md#window-reserves)).
- **Unknown names in the operator file** are now one notice together, not one each.
- You do nothing. The first run may name keys that you set long ago: switch their feature on, or take them out.

Nothing is removed from the extension surface.

## 2026-12-25 One line for five measured search and reading settings, off by default (proposed 2026-12-24)

- **New, optional: `SETTINGS_PRESET`** in `airgap.env`, `recommended` or `deep-reading`. It sets five existing keys to values that were
  measured together. `deep-reading` reads up to twice as much further text ([keys, values and the shipped ones](deploy.md#settings-preset)).
- **You do nothing if you do not want it.** Without the line every rendered object and every prompt is as before.
- **What it brings:** on our test questions more of the facts that an answer needs reach the model. The answers themselves were not measured.
  The prompt gets longer, so the first word can come later.
- **To try it:** set `SETTINGS_PRESET=recommended`, run `airgap:validate` and `airgap:deploy`. No index is built.
- **A key that you write yourself wins,** and `airgap:config -- show` says where each value comes from.
- **To go back:** remove the line and deploy. An earlier release does not know the key: it says so, ignores the line and runs as shipped.
- **A new notice in `airgap:validate`,** with or without a preset: when `ANSWER_HIT_LIMIT` is at or above `ANSWER_SELECT_CANDIDATES`, the
  call that lets the model choose its passages never runs. That was so before; now it is said.
- **What a preset sets** changes in a later release only with a line here.

Nothing is removed from the extension surface.

## 2026-12-25 A build that was given up is removed with one command, and small faults corrected (proposed 2026-12-24)

No key is added and no default changes. You do nothing, but for the first point when you need it.

- **Removing a build that never served.** A refused or abandoned ingest leaves a full copy of the corpus on the Qdrant disks. Now
  `sh scripts/airgap/generations.sh dispose-unpublished --collection NAME` shows what it would remove, and the same command with
  `--execute --plan-digest DIGEST` removes the build, its snapshots and its record on the work volume. It refuses a build that is or ever was
  published, and no reader stops. It replaces the deletions by hand that earlier guides described
  ([runbook](install_and_ops.md#remove-an-unpublished-build)).
- **Interrupted ingest with `INGEST_DENSE_REUSE`.** One failed request in the sample check of a resumed build made it embed every document again.
  Now nothing is dropped: the ingest stops and says so, and the same ingest run again goes on.
- **First installation.** Before the first ingest the smoke test names the next step and no longer fails, and the pipeline's last line says that the
  ingest did not run.
- **z/OS job logs over FTP.** A log was called absent although only part of the job's list could be read. It is now a failed read. A log that a listed
  job does not have no longer counts among a person's 4 refused names in 15 minutes.
- **Chat.** When an answer breaks off before its first word, the second try is shown while it is written. A z/OS connector that takes no connection
  holds a question for one timeout, not three. A very long list on one line no longer stops the other chats of the pod for seconds.
  "Differences between" and "vs." are read as a comparison, as "difference between" was.
- **Dashboard.** A library read without a member counts as `empty`, no longer as `unavailable`.
- **Tools for operators.** The rank sweep prints its comparison although one question always fails.

Nothing is removed from the extension surface.

## 2026-12-25 A tool makes the documents of approved scripts (proposed 2026-12-25)

`python3 -m rosetta.tools.approved_scripts` makes the documents for the `scripts-` folders from your members; you write a title and a purpose
for each ([steps](install_and_ops.md#approved-scripts)). It says `ready` or what to do, and points at lines that may show a user id or a
password. It does not find every one: read each member first.

Nothing is removed from the extension surface.

## 2026-12-25 A name after a Hebrew prefix is read as a name (proposed 2026-12-25)

- A Hebrew prefix may touch a data set, job, system, message or book number, or stand before it with a hyphen or a maqaf:
  `ב-PROD.X.JCL(ABC)` reads `PROD.X.JCL(ABC)`. Such a read was refused. A name that stands in no text still is.
- You do nothing. English is read as before.

Nothing is removed from the extension surface.

## 2026-12-25 Jobs can go over z/OSMF too, off by default (proposed 2026-12-25)

- An entry with `connection: zosmf` may now have an enabled `jobs` block, with programs too. **It has never run against a real z/OSMF:** begin with the [list for the first hour](deploy.md#zosmf-jobs).
- A deletion can be answered with "was asked for": then ask again.
- With FTP nothing changes.

Nothing is removed from the extension surface.

## 2026-12-25 OpenObserve is open to its own namespace only (proposed 2026-12-25)

Pods of other namespaces no longer reach OpenObserve on port 5080. Traces, metrics, the dashboard and the console through
`port-forward` work as before, and no pod restarts. For a sender in another namespace, add a policy of your own: policies add
up. `AGENT_NETWORK_POLICY=false` lifts the rule. [Going back](install_and_ops.md#going-back) as usual.

Nothing is removed from the extension surface.

## 2026-12-25 A command that cannot reach Qdrant keeps its own exit code (proposed 2026-12-25)

When Qdrant is away, a short command such as the listing of generations could rarely end with exit code 134 instead of its own, or
with a library's warning behind its message. It now keeps both. The library's version warnings no longer appear: a release brings
client and server together, and deploy checks the image.

Nothing is removed from the extension surface.

## 2026-12-25 The names of the live tools stand in one file

You do nothing: keys, defaults, refusals and rendered objects are as before. For the GitLab fork:
`src/rosetta/tool_names.py` runs on the bastion, so it is on the protected list
(`python3 -I scripts/gap_codeowners.py refresh` after the import).

Nothing is removed from the extension surface.

## 2026-12-25 Searching GitLab from a question, off by default (proposed 2026-12-24)

Four more names for `TOOL_RESEARCH_TOOLS` find the GitLab file or job that a question does not name exactly:
`search_code`, `list_repository_tree`, `list_pipelines`, `list_pipeline_jobs` ([how to try them](deploy.md#gitlab-search)).
Without them nothing changes but two texts: refusals about the GitLab tools' settings name all six, and the gateway's
start-up line counts six tools for the agent.

Nothing is removed from the extension surface.

## 2026-12-25 Pasted JCL and dumps are read right; a password in a model address is refused (proposed 2026-12-24)

- **Chat.** A step named `S010`, in pasted JCL or in a question, is no completion code; the codes of a pasted dump are read. A line of
  a long paste that opens with a message number and asks something is searched. The reply to a message that only looks like a job
  order also comes behind a greeting.
- **Live reads.** A gateway that has no free place now says "other tool calls are still running; try again shortly", and the note beside
  a Splunk search for the use of data sets names what SMF 14 and 15 records hold.
- The rank sweep prints no settings when no combination was shown to be better.
- **Check first:** a model address in `airgap.env` that holds a user name or password is refused.
- An ingest no longer logs each request to the store.

No key, default or index changes.

Nothing is removed from the extension surface.

## 2026-12-25 Argo CD is no longer an option for a deploy (proposed 2026-12-25)

- **Check first:** if `airgap.env` names `ARGOCD_PROJECT`, remove the line. The deploy refuses it before any change. If Argo CD deployed
  this namespace, first go back to Helm with the release that did, by the section "argo-cd" of its own `docs/deploy.md`.
- Every deploy goes through Helm, as before. The next one takes Argo CD's annotations off the kept volume claims; volumes and data stay.
- A bundle no longer holds `charts-image.tar`.
- For the GitLab fork: `python3 -I scripts/gap_codeowners.py refresh` after the import.

- removed `airgap_env_keys:ARGOCD_PROJECT`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `bundle_layout:member charts-image.tar`; retired by ADR-0009
- removed `bundle_layout:manifest charts_digest`; retired by ADR-0009
- removed `bundle_layout:manifest charts_config_digest`; retired by ADR-0009

## 2026-12-25 A model can write HLASM programs too, off by default (proposed 2026-12-25)

- Where a model writes programs on a test system, `languages: [rexx, hlasm]` adds HLASM: a user writes "new hlasm program on SYST".
  Each version is assembled, bound and run, and corrected by the messages or by the statement at which it failed.
- Run the [self-test](deploy.md#zos-programs) first: no real z/OS system has run this. Without `hlasm` in the list no such program runs.

Nothing is removed from the extension surface.

## 2026-12-25 A C or PL/I program that speaks of REXX is no example of REXX (proposed 2026-12-25)

- With `ANSWER_SCRIPT_PLACES_ENABLED` on, such a program from a manual could stand in the prompt as an example of REXX. It is passed over now.
- You do nothing. With the key off, as shipped, nothing changes.

Nothing is removed from the extension surface.

## 2026-12-25 A model can write JCL programs too, off by default (proposed 2026-12-25)

- With `jcl` in `languages` a user writes "new jcl program on SYST" for one step or more. It is corrected from JCL errors, missing data sets and return codes.
- It needs `results: spool`, and `TIME` in `job_card`, because such steps have no limit of their own. Run the [self-test](deploy.md#zos-programs) first: no real z/OS system has run this.

Nothing is removed from the extension surface.

## 2026-12-25 A model can write CLIST programs too, off by default (proposed 2026-12-25)

- With `clist` in `languages` a user writes "new clist program on SYST". It runs in batch TSO/E. A version with a statement or command that
  TSO/E did not take does not pass, even if it ends with 0.
- Run the [self-test](deploy.md#zos-programs) first: no real z/OS system has run this.

Nothing is removed from the extension surface.

## 2026-12-25 A model can write COBOL programs too, off by default (proposed 2026-12-25)

- With `cobol` in `languages` a user writes "new cobol program on SYST". Each version is compiled, bound and run, and corrected by the messages of the compiler or of Language Environment.
- Run the [self-test](deploy.md#zos-programs) first: no real z/OS system has run this.

Nothing is removed from the extension surface.

## 2026-12-25 A model can write Java programs too, off by default (proposed 2026-12-25)

- With `java` in `languages` a user writes "new java program on SYST". The system's own Java 8 compiles and runs it, and it is corrected from the messages.
- It needs `java_sdk`, `java_directory` and access to z/OS UNIX. Run the [self-test](deploy.md#zos-programs) first, which says what is missing: no real z/OS system has run this.

Nothing is removed from the extension surface.

## 2026-12-25 The foot of a page no longer stands in a program that the model reads (proposed 2026-12-25)

- Where a program in a manual runs over a page break, the model read the chapter's title as a line of it and could copy it. This
  title, and the topic's beside it, is now [left out](agent.md#listing-titles) for the model.
- You do nothing. Stored text, search and citations stay as they are; no ingest is needed.

Nothing is removed from the extension surface.

## 2026-12-26 A deploy says when the JOB statement names another test system (proposed 2026-12-26)

- `job_card` may name the system on its `//*MAIN` line, as the example now does. A deploy prints a NOTE when that is not the name of the
  system in the same block, because the jobs would run on the other one. Nothing is refused.
- You do nothing, unless the NOTE is right.

Nothing is removed from the extension surface.

## 2026-12-26 Buttons for jobs and programs, and "my tasks" (proposed 2026-12-26)

- Where jobs on a test system are on, the orders that fit an answer stand under it as buttons. A press sends the order as if the user had
  typed it.
- "my tasks" lists a user's programs on all systems, and the newest jobs apart.
- You do nothing: the deploy installs the docs Pipe as always.

Nothing is removed from the extension surface.

## 2026-12-26 Hebrew sentences about passwords are read in their own order of words (proposed 2026-12-26)

- The summary of a long chat, and the stored copy of questions, answers and rating comments, lose passwords that such sentences
  announce. One that a sentence leaves open can stay. What was taken out before still is.
- You do nothing. Records that are already stored stay as they are.

Nothing is removed from the extension surface.

## 2026-12-26 A site can describe a language of its own for programs (proposed 2026-12-26)

- `languages` in the systems file describes a language that only you have, or what is to differ in one of ours ([how](deploy.md#site-languages)).
  Without it nothing changes. It opens when its self-test has passed.
- REXX, CLIST and COBOL are such files of ours now (`src/rosetta/coding_loop/languages/`), so a correction of one is a change of text.
- For CLIST and COBOL too, a message against the program now counts behind line 2,001 of a data set, and no test passes where that data set is
  missing or longer than 2 MB.

Nothing is removed from the extension surface.

## 2026-12-26 Rosetta can work on a goal until its programs are tested, off by default (proposed 2026-12-26)

- With a `goals` block in the systems file a user writes "new task on SYST" and what they want to have. Rosetta reads, proposes programs and tests, and after the user's yes writes and runs them.
- It needs [programs](deploy.md#zos-programs) on that system and a Secret of its own ([set-up](deploy.md#goals)). No real model and no real z/OS system has run this.
- Without the block six things are new for single programs: more words for a yes get the line to write, a stop may have words behind its code, with a question mark, as in `delete program CODE?`, a message agrees to, stops
  and deletes nothing, tests that were not taken are named, tests may have names in every alphabet, and a record of `OUT` over 133 characters fails its test instead of being cut ([details](agent.md#goals)).
- Take the block out before you go back to an earlier release, which refuses a file with it.

Nothing is removed from the extension surface.

## 2026-12-26 Reads of several z/OS names at once no longer hold each other up (proposed 2026-12-26)

- Where the security product decides, a good name was told "too many names were refused" while others were still on their way. Now it waits for them. The limits are the same, and you do nothing.

Nothing is removed from the extension surface.

## 2026-12-26 Unused programs for measurements and upkeep are gone (proposed 2026-12-26)

- Gone are release acceptance, the triage of missed questions, the failure and packing reports, review sheets, the builder of the
  question sets, two coverage measures, the rename script, and a search server that the chart never started.
- You do nothing: no deploy, ingest or answer uses them.

Nothing is removed from the extension surface.

## 2026-12-26 Every fault of the settings is named at once (proposed 2026-12-26)

- `airgap:validate` stopped at the first wrong value in `airgap.env`. Now it prints a `FAIL:` line for each. What only the config check
  judges, such as `METRICS_ENABLED=maybe`, still gives a `WARNING:` line and exit code 0. Some checks still come
  alone: first what it needs before that, such as `NAMESPACE`; last `SITE_EVAL_ARMS` and what only the chart refuses.
- You do nothing: no key, default or message has changed. Five small things differ:
- A key that is wrong itself gets its own line only. What depends on it is checked when it is right.
- Some numbers may have more zeros in front: `ZOS_FTP_MAX_SESSIONS=008` was refused and means 8 now.
- `airgap:config -- check` refuses `EMBED_TIMEOUT_S=0600`, as the deploy always did, and no longer breaks off at an endless number.
- A wrong value under the old name `TOOL_RESEARCH_SPLUNK_PACED_CHECK` beside the new one stops a deploy and an ingest too, as `airgap:validate` always did.
- `dist/rosetta-release-values.yaml` holds the same values in another order.

Nothing is removed from the extension surface.

## 2026-12-26 An answer says when the catalog shows no such data set (proposed 2026-12-26)

- Where the security product decides and `dataset_list` is in `ZOS_READ_ENABLED_TOOLS`, a read says so in place of "not found, or may not be read".
  It counts as a refused name as before.
- The two limits on refused names may be 0, which is none ([when](deploy.md#zos-no-lists)). You do nothing.

Nothing is removed from the extension surface.

## 2026-12-26 An FTP session no longer repeats what z/OS refused (proposed 2026-12-26)

- After "not authorized" a session sends no other command of that kind. Before, an order that may not see its own job asked for it every second, and a
  cleaning asked for each old data set. [Test the words](deploy.md#zos-no-lists) once by hand.
- Old output of jobs on the spool goes with the cleaning, no longer with the next order. The first cleaning comes 10 minutes after the connector starts,
  the others every 6 hours as before.
- Run the site probe for a job by itself ([step 5](deploy.md#zos-read-deploy)).

Nothing is removed from the extension surface.

## 2026-12-26 An ingest reads the new index once instead of twice (proposed 2026-12-26)

- What an ingest takes unchanged from the serving index is now proven by the same read that seals the new one. The full read before the first
  document is gone. The log shows the stages `seal` (passages, before the checks) and `receipt` (control records, after the source catalog).
- If a passage taken over is not the one that was sealed, the log says `"action":"carry","result":"refused"`, and the same run embeds the documents
  that differ before it switches; all that it took over when the serving index itself has changed ([how](ingest.md#carry-proof)). Before, a vector
  that changed in the new index after the copy went live unnoticed.
- Until that proof the publish state file is version 4, which an earlier release refuses. Before you go back to one, finish the ingest or
  [remove the unfinished build](install_and_ops.md#remove-an-unpublished-build).

Nothing is removed from the extension surface.

## 2026-12-26 A read of Qdrant that fails no longer costs a finished build (proposed 2026-12-26)

- If Qdrant did not answer at the moment when an ingest read under which model and rules an index was built, the ingest took it for an index
  without that record. The unfinished build could then only be continued with `INGEST_REINGEST=true`, which embeds everything. Now the ingest
  stops, and the same command goes on where it was.
- You do nothing.

Nothing is removed from the extension surface.

## 2026-12-26 A document damaged while an index is built costs that document, not the build (proposed 2026-12-26)

- If a page number or a title was damaged in the new index after the ingest had checked the document, the ingest ended at the source
  catalog, and so did every later one. Now it ends with the name of the document's file, and the same command embeds that document alone.
- In a build that embeds everything, the last check used what had been read before the index build. Now it reads the passages again, without
  their vectors.
- You do nothing.

Nothing is removed from the extension surface.

## 2026-12-26 The extra processes of an ingest need less memory (proposed 2026-12-26)

- With `INGEST_SEAL_READERS` or `INGEST_COPY_STREAMS` above 1, each of these processes kept pages in memory that it was done with, several
  times what it needs. The ingest pod could be stopped for want of memory. Now a process lets go of each page at once.
- You do nothing.

Nothing is removed from the extension surface.

## 2026-12-26 An access label that breaks in a new index is found before the switch (proposed 2026-12-26)

- If a stored access label broke after the ingest had set it, the index went live with the wrong label. Now the ingest ends with
  `an access label did not read back from …; run again`, and the same command sets the label and embeds nothing. No search looks at labels yet.
- What to do after `stored build content does not match its seal` stands in the [table of last log lines](install_and_ops.md#refusals-and-recovery).
- You do nothing.

Nothing is removed from the extension surface.

## 2026-12-26 An ingest can delete the snapshots of older indexes (proposed 2026-12-26)

- New key `INGEST_DROP_OLD_SNAPSHOTS`, off by default: an ingest takes no snapshot at its switch and deletes those of every other published index,
  those made by hand too ([what it does](deploy.md#drop-old-snapshots)). The indexes stay.
- Corrected in the [upgrade guide](install_and_ops.md#upgrade-across-a-rules-change): the index alone is the way back, not a snapshot of it.
- You do nothing.

Nothing is removed from the extension surface.

## 2026-12-26 A deploy after a failed one starts hanging pods again (proposed 2026-12-26)

- After a deploy that failed on a wrong image, Secret or setting, the next one could fail too, with the cause gone: Kubernetes tries such a
  pod again only after up to 5 minutes. Now the deploy deletes [these pods](deploy.md#deploy-again), and new ones start at once.
- You do nothing if your login may delete pods, as a namespace admin may.

Nothing is removed from the extension surface.

## 2026-12-26 A line end behind a z/OS password is found before any logon (proposed 2026-12-26)

- With a line end in `ftp-user` or `ftp-password` the z/OS bridge started, reported a refused logon at the first question and stopped all
  reads. Now validate and deploy refuse such a Secret (`E_ZOS_LINE_END`), and the bridge does not start with it. The message names the key
  ([what to do](deploy.md#zos-logon-stop)).
- Where z/OS reads work today you do nothing.

Nothing is removed from the extension surface.

## 2026-12-26 Dumps and output of a job's programs can be read (proposed 2026-12-26)

- New key `ZOS_READ_SPOOL_DDS`, or `spool_dds` in the systems file, off by default. Read first [who can then read them](deploy.md#job-output).
- You do nothing.

Nothing is removed from the extension surface.

## 2026-12-26 A model can write C programs too, off by default (proposed 2026-12-26)

- With `c` in `languages` a user writes "new c program on SYST". `listing of program CODE` then shows the source and the instructions that IBM's compiler made of it.
- Run the [self-test](deploy.md#zos-programs) first: no real z/OS system has run this.
- The chat no longer checks a C block that begins with a `//` comment as JCL.

Nothing is removed from the extension surface.

## 2026-12-26 Several teams can use one z/OS system, each with its own z/OS account

- A system may stand in several entries of `systems.yaml` ([set-up](deploy.md#systems-file-teams)). The user's groups choose the account; who has several is asked, and writes `SYST as pay`.
- Changed: `airgap:validate` refuses two entries that reach one system and write under one path, or one inside the other. Before, equal paths gave a NOTE.
- With one entry for each system you do nothing.

Nothing is removed from the extension surface.

## 2026-12-26 Load modules can be read as text (proposed 2026-12-26)

- New key `ZOS_READ_PROGRAM_READER`, or `program_reader` in the systems file, off by default: the model can look into a compiled program and find the place that
  failed. Read first [who can then read what](deploy.md#program-reader).
- A program by a COBOL compiler before version 5 is told as COBOL, with offsets for the names, which are not in it.

Nothing is removed from the extension surface.

## 2026-12-26 IPCS can read a dump on a test system, off by default (proposed 2026-12-26)

- With `dumps` in the `jobs` block of the systems file a user writes "read dump PAY.DUMP.D361 on SYST" and gets the abend, its place, the registers and the traceback.
- Read first [who can then see storage](deploy.md#zos-dumps), and begin with the dump made on purpose there: no real z/OS system has run this.
- You do nothing.

Nothing is removed from the extension surface.

## 2026-12-26 Java classes can be read as text (proposed 2026-12-26)

- New key `ZOS_READ_JAVA_READER`, or `java_reader` in the systems file, off by default: the model can look into a compiled Java class in z/OS UNIX and find
  the line of a stack trace. Read first [who can then read what](deploy.md#java-reader).
- You do nothing.

Nothing is removed from the extension surface.

## 2026-12-27 One read gives the call map of a program (proposed 2026-12-27)

- New key `ZOS_READ_PROGRAM_MAP`, or `program_map` in the systems file, off by default and without effect without the program reader: [which programs one calls](deploy.md#program-map).
- A second question about an unchanged program is answered faster: z/OS still sends it, and the connector no longer reads it anew for ten minutes.
- You do nothing.

Nothing is removed from the extension surface.

## 2026-12-27 Issues and changes of GitLab in answers, off by default (proposed 2026-12-27)

- Tool research can read issues with their comments, and what was changed before a failure. Read first who can then see [the issues](deploy.md#gitlab-issues) and
  [the changes](deploy.md#gitlab-changes).
- You do nothing if you do not want it. The gateway's start-up line then counts thirteen tools (`agent_tools`), not six, and a refusal names thirteen.

Nothing is removed from the extension surface.

## 2026-12-27 A read of a job's log first says how each step ended (proposed 2026-12-27)

- For sites with `jes_spool_read` in `ZOS_READ_ENABLED_TOOLS`: before the log stand its steps with return code, abend or "not executed", and [how much of the file this rests on](agent.md#step-ends).
- These lines take their room from the same limit, at most 2,000 bytes. z/OS sends nothing more than before.
- You do nothing.

Nothing is removed from the extension surface.

## 2026-12-27 A GitLab project can be found by its name, off by default (proposed 2026-12-27)

- With `list_projects` a question need not give the full path of a project. Read first [who can then see what](deploy.md#gitlab-projects).
- You do nothing if you do not want it. The gateway's start-up line then counts fourteen tools (`agent_tools`), and a refusal names fourteen.

Nothing is removed from the extension surface.

## 2026-12-27 An answer says which requests of the model were not carried out (proposed 2026-12-27)

- Below the list of live reads a line can count requests that the agent refused before anything was sent, with the reasons. Until now only the response field `refused_reads` had them.
- `refused_reads` counts each of them whatever keys are set. Until now it needed a further key.
- You do nothing. A program that reads the list must accept one more line without a number.

Nothing is removed from the extension surface.

## 2026-12-27 One agent: the Team model is gone (decided 2026-12-27)

- Only the agent reads Splunk and GitLab now. Ask there; the plain model without the manuals is no longer offered.
- With a gateway on, do [the steps](deploy.md#one-agent) before the upgrade: eight keys leave `airgap.env`, and `validate` names each one that is still set.

- removed `airgap_env_keys:TEAM_MODEL_EGRESS_CIDRS`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:TEAM_MODEL_EGRESS_PORT`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:SPLUNK_GATEWAY_AUTH_MODE`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:SPLUNK_GATEWAY_IDP_EGRESS_CIDRS`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:SPLUNK_GATEWAY_IDP_EGRESS_PORT`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:GITLAB_GATEWAY_AUTH_MODE`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:GITLAB_GATEWAY_IDP_EGRESS_CIDRS`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `airgap_env_keys:GITLAB_GATEWAY_IDP_EGRESS_PORT`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `chart_values:mainframe-rag:teamTools.gitlab.authMode`; retired by ADR-0010
- removed `chart_values:mainframe-rag:teamTools.gitlab.idpEgress.cidrs`; retired by ADR-0010
- removed `chart_values:mainframe-rag:teamTools.gitlab.idpEgress.port`; retired by ADR-0010
- removed `chart_values:mainframe-rag:teamTools.model.egress.cidrs`; retired by ADR-0010
- removed `chart_values:mainframe-rag:teamTools.model.egress.port`; retired by ADR-0010
- removed `chart_values:mainframe-rag:teamTools.splunk.authMode`; retired by ADR-0010
- removed `chart_values:mainframe-rag:teamTools.splunk.idpEgress.cidrs`; retired by ADR-0010
- removed `chart_values:mainframe-rag:teamTools.splunk.idpEgress.port`; retired by ADR-0010

## 2026-12-27 Users choose model and effort in the chat, off by default (accepted 2026-12-28)

- With a `menu` in `models.yaml` the list shows your models, `/model` changes the model and `/effort` the level of a chat. Read first
  [what it hides and who sees it](deploy.md#model-menu).
- You do nothing if you do not want it. The settings digest of every answer changes once, because a setting was added.

Nothing is removed from the extension surface.

## 2026-12-27 `/context` shows how full a chat is (accepted 2026-12-28)

- The `/` menu has one entry more, for the [window, what fills it, and the next summary](agent.md#context-command) of a chat.
- Rename a shared prompt `/context` of your own before the deploy, which stops otherwise. Older answers have no numbers.

Nothing is removed from the extension surface.

## 2026-12-27 Goals start at once and are steered with slash commands (accepted 2026-12-28)

- With the `goals` block, `/goal` starts the work without a yes, and `/steer`, `/stop` and `/resume` guide it. It can end in a report ([details](agent.md#goals)).
- `/context` shows [how full its context is](agent.md#goals-context). Tokens from the model server's cache count a tenth of the limit.
- The typed lines `new task on`, `answer task` and `agree` for tasks are gone. One that names a task is answered with the command that takes its place. A task that was started under an earlier release can't go on in this one ([what to do before](deploy.md#goals-earlier))
  (decided 2026-12-28 by the coordinator under the maintainer's delegation).
- The deploy stops where a saved prompt of yours has a [command's name](deploy.md#owui-shared-prompts).

Nothing is removed from the extension surface.

## 2026-12-27 A goal fetches a file once, off by default (accepted 2026-12-28)

- With `keep_reads: true` in the `goals` block of the systems file a task looks again at [what it has read](agent.md#goals-kept-reads) without a new transfer.
- `model` there names the model for tasks, and `task_window` in the models file how much of its window a task uses. Read first [what that costs](deploy.md#goals).
- Without them only this changes: a long task is [compacted later](agent.md#goals), and keeps its newest steps.

Nothing is removed from the extension surface.

## 2026-12-28 The call map can start at a step of a job (decided 2026-12-28)

- Where the call map is switched on, a question about one step gives [its programs, their sources and its DD statements](agent.md#step-map), and what could not be found.
- Write [`sources`](deploy.md#site-map-sources) into your site map first: without it no source is named.
- A member that a job replaces by `SYSOUT=` is no longer read.

Nothing is removed from the extension surface.

## 2026-12-28 Programs of a PDSE are read (decided 2026-12-28)

- Where the program reader is on, it and the call map now read [program objects of formats 1 and 2](agent.md#program-reader), the form in a PDSE. You change nothing.
- One that is refused is named with format and reason. What this rests on and what is not proven: [ADR-0030](adr/0030-program-reader.md), decision 10.

Nothing is removed from the extension surface.

## 2026-12-29 The program tool names the right instruction for the offset of a dump (decided 2026-12-29)

- For an offset from a CEE message or a CEEDUMP the text of `zos_program_text` took the instruction in front of the failed one for the cause of a program
  check. It now tells [which offset means which](agent.md#program-reader), and shows the fields of both. You do nothing.

Nothing is removed from the extension surface.

## 2026-12-29 Images that your registry holds need not travel (decided 2026-12-29)

- Leave out the file of any of [the images that may stay behind](deploy.md#lean-transfer) that an earlier release loaded. You set nothing: `airgap:load` goes on only when the registry
  holds exactly the signed image.
- These files are now the same in every bundle that has the same image. The reference docs hold no `.zip` any more.

Nothing is removed from the extension surface.

## 2026-12-29 An answer that was cut is no failed program (decided 2026-12-29)

- For [programs](agent.md#programs) and the tests of [goals](agent.md#goals): where the model reached the length limit, mostly while it still thought, it is asked again and goes on from
  what it had thought. If that is cut too, the text names `LLM_THINKING_RESERVE_TOKENS_COMPLEX`. No limit has changed, and you do nothing.

Nothing is removed from the extension surface.

## 2026-12-29 The check of the site map goes on past large and migrated libraries (decided 2026-12-29)

- `site_map_check --read` took each library with more than one member for a fault and stopped with exit code 3. Such a library is now `OK`.
  One that is not on disk is `NOT GIVEN`, and the run goes on. You do nothing.

Nothing is removed from the extension surface.

## 2026-12-29 The planner searches seven days for a job that is named

- The line of `splunk_search` now says 7 days for a job when the question gives no number of days, and one day for everything else, as before
  ([why](adr/0017-tool-directed-research.md)). These searches read more records: look at their run time in Splunk once.
- The planning prompt changes for every model that has `splunk_search`: run the [tool qualification](eval.md#tool-research-qualification) again.

Nothing is removed from the extension surface.

## 2026-12-29 The program tool knows the line DATA AT PSW

- That line of a symptom dump begins 6 bytes in front of the PSW. Copied as it stands into `bytes_at_psw`, `zos_program_text` answered that another version
  of the program had run. It now finds the bytes there and says so. You do nothing.

Nothing is removed from the extension surface.

## 2026-12-29 A job number that was used again

- When the number asked about now belongs to a job of another name, the model is told to look for the job by its name. In a test with one invented case it
  found the right run 4 of 4 times, before 1 of 4; twice it named both failures and did not decide for one.
- The planning prompt changes for every model that has `job_status`: run the [tool qualification](eval.md#tool-research-qualification) again.

Nothing is removed from the extension surface.

## 2026-12-29 The draft of a Splunk source names the step that called a procedure

- A new draft calls the field SMF30PSN `calling_step`, no longer `proc_step`: it holds the job's step, not the procedure's. Catalogues in use stay as they are.

Nothing is removed from the extension surface.

## 2026-12-29 Job steps from Splunk come with their runs counted

- Before the rows of `smf_job_steps` the model now reads how many job numbers they hold, from when to when, and how often each step ended with each
  code. In a test it had counted wrong, and had called a code a failure that the step ends with every night. You do nothing.

Nothing is removed from the extension surface.

## 2026-12-29 The place of a failure says where the dump shows its values

- `zos_program_text` names for the instruction at a failing place the register and distance of each value, and the heading of a CEEDUMP that shows it. It
  says when S0C7 cannot come from an instruction. You do nothing.

Nothing is removed from the extension surface.

## 2026-12-29 Reads of a job say more of what they do not show

- A list of a job's files says when its JCL, `JESJCL`, is there and not read. To let it be read, add it to [`ZOS_READ_SPOOL_DDS`](deploy.md#job-output).
- A read of program output says which number a `SQLCODE` like `00000018J` is (-181), and what the parts of the package name of -805 are. One of
  `JESJCL` says which number is the statement's.
- The lines before `JESMSGLG` no longer speak of tables that an exit wrote; those before `JESYSMSG` say what ran after the last step that did not end with 0000.

Nothing is removed from the extension surface.

## 2026-12-29 Rows of job steps say which step called the procedure

- The searches `smf_job_steps` and `smf_failed_steps` show the field `procstep` as `calling_step`, no longer as `proc_step`. The old name was wrong,
  and answers exchanged the two steps. Your setting stays; [check your fields once](team-tools.md#splunk-step-names).
- A program of yours that reads these rows from the gateway needs the new name.
- The model also reads whether the last run ended otherwise than those before it.

Nothing is removed from the extension surface.

## 2026-12-29 A job is found by its name alone

- `job_status` no longer needs the owner beside the job name. So a chat also finds a job that still runs or never started. What may be
  listed does not change: [your lists, where you keep them, and z/OS](adr/0012-zos-dataset-read-pilot.md) decide. A list says how many jobs
  your lists left out.
- A name that only a manual's excerpt gives is not looked up.
- The planning prompt changes for every model that has `job_status`: run the [tool qualification](eval.md#tool-research-qualification) again.

Nothing is removed from the extension surface.

## 2026-12-29 C of a compiled program, off by default

- New keys `DECOMPILER_ENABLED`, `DECOMPILER_SECRET`, `DECOMPILER_PROFILE` and four for its size: a chat can ask for one function of a C program
  [as C](deploy.md#decompiler), made by Ghidra in a pod of its own. Needs the program reader. Off, nothing changes.
- The planning prompt changes where you switch it on: run the [tool qualification](eval.md#tool-research-qualification) again.

Nothing is removed from the extension surface.

## 2026-12-29 Programs of newer compilers are read

- Where the program reader is on, it and the call map also read [program objects of formats 3 and 4](agent.md#program-reader), as the compilers of C, C++ and COBOL 5 and 6 make them.
  COBOL 5 and 6 is told as instructions. You do nothing.
- What this rests on and what is not proven: [ADR-0030](adr/0030-program-reader.md), decision 10.

Nothing is removed from the extension surface.

## 2026-12-29 A question that names no z/OS system finds the right one

- What Rosetta does not find on the system it chose, it looks for on the user's other ones, in the same step. The answer says where it was found
  and where nobody looked ([how](agent.md#several-zos-systems)). Nothing to set; with one system nothing changes.
- These looks use at most half of the [refused names](deploy.md#zos-no-lists). At a site with several systems the planning prompt changes: after the
  upgrade ask some questions that name no system.

Nothing is removed from the extension surface.

## 2026-12-29 The SMF 30 searches can show the system

- To turn it on, add `system=<field>` to `TOOL_RESEARCH_SPLUNK_SMF30`, the Splunk field that holds SMF30SID, and deploy. The rows then show on
  which system a step ran, and z/OS is read there first ([contract](team-tools.md#splunk-step-system)).
- Without it nothing changes and nothing is refused; the check command says that it is missing.

Nothing is removed from the extension surface.

## 2026-12-30 A late source takes away only its own tools

- Until now no live tool was offered when one source did not answer at the start of the agent. Now only the tools of that source are
  missing, and they come [without a restart](agent.md#what-a-turn-is-offered), at most a minute after it answers. The worker of the goals does the same.
- After an upgrade the agent needs no restart for this any more. Two cases still need one: a deploy that changed only a gateway, such as its SMF keys or templates
  ([why](deploy.md#gateway-list-changed)), and [going back to an earlier release](install_and_ops.md#restart-after-going-back).

Nothing is removed from the extension surface.

## 2026-12-30 `prove.sh` asks whether every part serves

- It says `PROVED` only when each part that your settings switch on is Ready, and a new check asks each agent pod for its live tools
  ([checks](deploy.md#prove)). A z/OS connector that stopped after a refused logon now stops it too, and with it `apply.sh`.
- That check waits up to 90 seconds for a source that is late, and then names it.

Nothing is removed from the extension surface.

## 2026-12-30 Missing live tools and missing C are told

- An answer to a question for live state names in one line the sources whose [live tools were away](agent.md#answer-levels). Only a user who
  may use them reads it.
- The list of reads no longer calls the C of a program complete when [no C was made](agent.md#decompiler). You do nothing.

Nothing is removed from the extension surface.

## 2026-12-30 A library that z/OS refuses by its name alone is read

- Over FTP some libraries answered `LIST 'NAME'` with 550, and then neither their members nor their list could be read. The bridge now
  [asks for the members as well](agent.md#what-the-zos-bridge-does) before it gives up, without recalling an archived library. You do nothing.

Nothing is removed from the extension surface.

## 2026-12-30 The codes of a live read are looked up, as a setting

- `TOOL_RESEARCH_CODE_LOOKUPS_ENABLED` (off): after the live reads the message and abend codes beside a failure are looked up in the manuals, so that
  the answer can explain and cite them ([setting](deploy.md#codes-read)). Without it nothing changes.

Nothing is removed from the extension surface.

## 2026-12-30 The tool qualification runs with every setting of the site

- `qualify_tools.sh` could not pass at a site with a systems file (`catalogue_refused`, or every z/OS row failed), with a `menu` or `levels` in the
  models file (exit 3), or with a reranker or near passages on (every row failed). The run now
  [leaves out or takes these settings](eval.md#tool-research-qualification). You do nothing.

Nothing is removed from the extension surface.

## 2026-12-30 Who asks to see a program gets all of it

- Where programs, C or Java classes are read, a user who asks for a program's text, source or listing gets [the complete text](agent.md#complete-text)
  folded below the answer, up to 400,000 characters, and the next part with "continue". If something is missing, its first lines say what. It is Rosetta's or the decompiler's text, not the source. Nothing to set.
- The decompiler's image is a new one: transfer it with this release. With the older one a function's C ends at 400,000 characters, and that is said.
- The planning prompt changes where these readers are on: run the [tool qualification](deploy.md#owui-tool-research) again.

Nothing is removed from the extension surface.

## 2026-12-30 An answer may rest on live data alone, by default

- `ANSWER_OBSERVATION_EVIDENCE_ENABLED` and `TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED` are now on. When z/OS, Splunk or GitLab answers a
  question and the manuals do not, Rosetta answers from what it read, says so and cites nothing
  ([settings](deploy.md#live-evidence)). Where no live source is switched on, nothing changes.
- **Before you use it:** run the [tool qualification](eval.md#tool-research-qualification). It now counts the rows of both settings. If only
  those fail with your model, set `ANSWER_OBSERVATION_EVIDENCE_ENABLED=false`, which turns both off, and run it again.
- Lines that set one of them to `true` may go.
- The model is now told which values a [Splunk template of the site](team-tools.md#splunk-agent-templates) searched for, so it can say
  what the rows are about. Users and logs still see only the template's name and window.

Nothing is removed from the extension surface.

## 2026-12-30 Text files and directories of z/OS UNIX can be read, off by default

- Two new tools, `uss_read` and `uss_list`, for sites where the security product decides which data sets are read. Without them nothing changes.
- Read first [who can then read what](deploy.md#unix-files), and try them with a test system: no real z/OS has answered them.
- The [Java reader](deploy.md#java-reader) did not count refused files in a directory from which it had read another one, so more of them could reach z/OS than the
  [limit of refused names](deploy.md#zos-no-lists) allows. Now each refused path counts. You do nothing.

Nothing is removed from the extension surface.

## 2026-12-30 A call map is also shown as a chart

- With [call maps](deploy.md#program-map) on (`ZOS_READ_PROGRAM_MAP=true`, or `program_map: true` in the systems file, beside the program reader), each answer that used one has
  [a chart](agent.md#call-charts) folded below it. Rosetta draws it, not the model. A chart that does not show everything says "NOT COMPLETE" and why. Nothing else to set.

Nothing is removed from the extension surface.

## 2026-12-30 Tools of a site can be written for more reads

- The [contract](adr/0036-site-tools.md#the-contract) of site tools now has z/OS UNIX files, call maps, GitLab files and code search, the manuals and the general Splunk search. `site_tools.py new` lists them.
- As before, such tools can be written and checked, not put live. You do nothing.

Nothing is removed from the extension surface.

## 2026-12-31 The agent can call the tools of a site

- With `SITE_TOOLS_URL` the agent offers the tools of the [runner](adr/0036-site-tools.md) at that address and makes their reads, with the user's rights. No chart value or operator key sets it yet, so nothing changes. You do nothing.
- `site_tools.py check` now refuses `system` as an argument of `splunk_search`, with file, line and correction: no Splunk search ever took it there. A search that takes a system has it among its `parameters`.

Nothing is removed from the extension surface.

## 2026-12-31 One line for a deeper tool loop, off by default

- `SETTINGS_PRESET=deep-tools` gives a question more steps, reads and time ([values and costs](deploy.md#deep-tools)). It is off by
  default. Repeat the tool qualification: no real model was measured.
- With more than 2 reads of a source, also set by yourself, one that is silent twice in a row or refuses the logon is closed;
  guessed z/OS names use half of those allowed.

Nothing is removed from the extension surface.

## 2026-12-31 Tools that a site wrote can be put live

- `SITE_TOOLS_ENABLED=true` adds the pod `rag-site-tools`, which runs the code of [tools that the site wrote](deploy.md#site-tools). `site_tools.py deploy` puts those of a reviewed commit live, `status` says what is offered, and `deploy --none` takes them away. The quota for memory limits needs 1Gi more. When it is short, `airgap:validate` and `airgap:deploy` refuse to bring the pod for the first time; later they only say so.
- After each release such tools are not offered until `deploy` runs again; the last line of `airgap:deploy` has the command.
- One run of a tool now has 192 MB instead of 256 MB. Off by default: without the key you do nothing.

Nothing is removed from the extension surface.

## 2026-12-31 A model on site can try a tool on live data before its review

- `SITE_TOOL_AUTHOR_GROUPS` names the groups whose members may lend a model their right to [try drafts](deploy.md#site-tool-drafts), with `site_tools.py author` and `try`. Off by default. Before you unset it or go back a release, take the permission for API keys from the group in Open WebUI ([turn off](deploy.md#site-tool-drafts-off)).
- With it an API key from outside the pod opens nothing but drafts. The deploy's installers run inside; a script of your own that uses an admin's key through the Route is refused.

Nothing is removed from the extension surface.

## 2026-12-31 A guide for the model that writes a site's tool, and a test of what it costs

- `site_tools.py new` writes `GUIDE.md` beside the tools. Whoever approves one has [ten questions](site-tools-review.md); `review.md` shows what a tool says when half of one read is held back, each in turn. A `GUIDE.md` of your own stays.
- `site_tools.py deploy … --qualify` shows whether live tools draw the model away from ours ([how](eval.md#site-tools-comparison)). Without it nothing changes.
- A total over a report read in several parts, to its end, is no longer called incomplete, unless something in a part was cut or could not be read.

Nothing is removed from the extension surface.

## 2027-01-01 Clearer words for the tools that a site writes

- After a tool listed a directory below the one you named, the answer may read the files listed there.
- `try`, `status` and `deploy --qualify` of `site_tools.py` say what is missing or not known; a lost row counts also when the model goes away after it.
- Authors of drafts need [access to Rosetta – Medium](deploy.md#site-tool-drafts). Without tools of your own nothing changes.
- A comment such as `SECOND PASS: READ THE FILE` in a text from z/OS is shown whole. Before, the word behind `PASS:` was hidden as if it were a password.
- More written forms of passwords are hidden in texts from z/OS.

Nothing is removed from the extension surface.

## 2027-01-01 Repairs for the tools that a site writes, after a rehearsed installation

- [Going back](install_and_ops.md#going-back) begins with the authors' permission for API keys, and how to see that a key is refused.
- `site_tools.py status` names the command that shows why a tool did not pass, and ends with 0 when the tools are switched off. With `--qualify` a tool that did not pass does not change the exit code.
- The author's program ends when its key is refused. Without tools of your own you do nothing.

Nothing is removed from the extension surface.

## 2027-01-01 JCL, REXX and skeletons are read by stricter rules

- A read with its members says what it searched a text for, and that it did not search one that is neither JCL, a system's start member nor REXX. Names in quoted texts and comments of REXX are no calls.
- An ISPF skeleton is named as one and gets no steps. A `PARM` over two lines is read whole.
- Fewer ordinary lines, and more written forms of passwords, are hidden.

Nothing is removed from the extension surface.

## 2027-01-01 What a site's own tools rely on is protected

- Within contract 1 an update takes nothing away from the [tools that a site writes](adr/0036-site-tools.md#versions), and narrows nothing: reads and their fields, kinds of arguments, modules, sizes, the keys of the files, the commands of `site_tools.py`. Things are only added.
- Something else needs a new number, with one release of notice before it. You do nothing.

Nothing is removed from the extension surface.

## 2027-01-01 A site can say which groups read which manuals

- `MANUAL_ACCESS_FILE` names a file that gives each [access label](ingest.md#access-labels) its Open WebUI groups ([runbook](deploy.md#manual-access)). Off by default: every user reads every document, and you do nothing.
- Once it is on, take the service away from the limited groups before you go back to a release without this key.
- `sh scripts/airgap/retire_legacy.sh` has the new option `--documents-open-ok`.

Nothing is removed from the extension surface.

## 2027-01-02 The review page no longer says of a good tool that its program fails

- Where half of a read is held back, `site_tools.py check` counts only the reads that a call then makes. A right tool with many reads seemed to fail. Run it again for a `review.md` that is still open.
- `GUIDE.md` now says which systems a tool may read and when guessed names are no longer sent. `new` writes it again.

Nothing is removed from the extension surface.

## 2027-01-02 Two searches over whole jobs, off until you name the job end

- Rosetta can list the runs of a job, and the jobs that ended badly and how often ([what they count](team-tools.md#splunk-whole-jobs)).
- To turn them on, give `TOOL_RESEARCH_SPLUNK_SMF30` `job_number` and `job_end_value=5`, and `started` and `bad_code_from` if you like. Deploy, and run the site probe. Otherwise you do nothing.

Nothing is removed from the extension surface.

## 2027-01-02 A site's own tool can use the site map

- A tool that the site writes can ask for the symbols and libraries of one system with the new read `site_map`, so it can follow a symbol in a shared procedure. The answer says that the operators wrote it.
- `new` writes the new `GUIDE.md`. Earlier releases refuse a tool that declares this read. Other tools do not change.

Nothing is removed from the extension surface.

## 2027-01-02 References in a chat can be grouped by their source

- With `OPENWEBUI_REFERENCES_ENABLED=true` a number in an answer opens its excerpt with one click, and one section at the end lists the [references by document](agent.md#references-by-source).
- It needs `ANSWER_EXCERPT_NUMBERS_ENABLED=true`, in a models file `evidence.excerpt_numbers: true` for every served model. Otherwise the deployment is refused.
- Off by default: answers look as before, and you do nothing.
- With or without the key, a supplied citation that the model wrote with an excerpt number beside it, `... p. 210 [4]`, now counts. Before, such an answer could stay an unverified draft.

Nothing is removed from the extension surface.

## 2027-01-02 The GitLab test jobs use the CPU they have

- A `test` job of GitLab runs one test process for each whole CPU of its limit, at most four, instead of one; `hazards` likewise. Give these jobs two CPUs and 3 GiB, or four and 5 GiB ([what is slow](runbooks/gitlab-pipeline.md#7-the-tests-take-long)).
- `CI_TEST_PROCESSES` sets another number.
- After the import run `python3 -I scripts/gap_codeowners.py refresh` and commit: one more script is protected.

Nothing is removed from the extension surface.

## 2027-01-02 Ask for a member without the full name of its library

- With a [site map](deploy.md#site-map) the model knows every kind of library you have, so "the automation exec CHKSTC on SYSB" can find it. The answer names the library.
- Under `naming` you can write [a pattern](deploy.md#site-map-naming) instead of each library. Optional: your file works as it is.
- Before you go back to an earlier release, take `naming` out.

Nothing is removed from the extension surface.
