# ADR-0009: The air-gapped GitLab is a downstream fork; one pinned dev workspace image

- **Status:** accepted 2026-11-13, last amended 2026-12-25. This shorter wording changes no decision (proposed).
- **Labels:** Q1, Q2 and Q5 are the maintainer's answers of 2026-10-27, Q3, Q4 and Q6 to Q9 the coordinator's defaults
  of that day; D2, D3 and D4 are decisions of the same day; D-1 to D-10 those on isolation and the dev kit (2026-10-28
  to 31). "§5 D1" to "§5 D12" belong to the design of the gap release (2026-11-21); §5 itself writes them without "§5".
- **Pieces of work:** F1 and F2 §1, F3 §3, F4 §6, F5 §8, F6 §5, F7 §4, F8 the owner documents, F9 and F11 §2, F10 §9.
  All are built except what [Not built yet](#not-built-yet) lists.
- **Owners of the procedures:** [the fork on site](../install_and_ops.md#gap-fork), [gap
  releases](../runbooks/gap-release.md), [the dev kit on Windows](../runbooks/devkit-windows.md), [the GitLab
  pipeline](../runbooks/gitlab-pipeline.md), [CI](../deploy.md#7-ci-inventory). The import's steps are in §4 here.

## Context

Why one shared history cannot work.

- Releases reach the gap as signed bundles, and practically nothing leaves it (D4 of 2026-10-27). Commits made in the
  gap never return, so a single history cannot exist.
- The air-gapped environment **is** production, and development continues there, with less capable models that have
  first-hand context but no internet.
- The gap cannot build a test environment from a release: it brings no dev wheels, no Helm and no Python 3.14.
- Review, acceptance and the Verifier exist only on GitHub. The gap's GitLab has approval rules, CODEOWNERS and project
  access tokens.
- An operator's workstation may be Windows without WSL and with only `oc`.

## Decision

The air-gapped GitLab is a downstream fork: its `main` is upstream's release merges plus commits made in the gap, and
only signed releases reach production.

- Gap work lives in a reserved **site layer** (§3), so that every release merges cleanly.
- Gap code reaches production only as a **signed gap release** (§5), never from a checkout.
- Development, CI and rehearsal are **isolated** from the live release (§2).
- CODEOWNERS and approvals stand in for the Verifier (§6).
- A separate signed **dev kit** brings one pinned workspace image for the bastion, the dev pod and the runner jobs (§8).
  The fresh install needs it.

**Refused.**

- *One shared history:* impossible while nothing leaves the gap.
- *Rebasing gap commits onto each release:* it rewrites the published `main` and needs force-pushes.
- *Importing releases as unrelated snapshots:* each import becomes a diff of the whole tree, and ancestry and blame are
  lost.
- *Deploying gap code from a checkout* (Q1): unsigned, unrehearsed, and beside the live service.

### The delivery path (2026-12-08)

Ten decisions on how releases are made. Points 5 to 8 and 10 hold now. Points 1 to 4 and 9 are not built: each takes
effect with the change that builds it, and until then the text of §1, §5 and §8 is the rule.

1. A release is a signed commit on a named runtime image. Upstream and gap releases use one path.
2. Upstream CI assembles its app images with the tool that replaces layers in a gap release.
3. The agent and the ingest share one app image.
4. The signature moves to one statement file.
5. One release may change the images' bytes without a change of source, so that they get smaller: the wheels are mounted
   for the install step and not kept. A repeatable build of the runtime is not part of this.
6. When an upstream release must be rehearsed: §5.
7. The release driver does not become permanent.
8. [ADR-0016](0016-argo-cd-pinned-to-signed-release.md) (Argo CD) and a separate deployer stay off this path;
   `airgap:deploy` is the way to deploy. The mode that handed its apply to Argo CD was removed on 2026-12-25, and with
   it the key `ARGOCD_PROJECT`, the bundle member `charts-image.tar` and the MANIFEST fields `charts_digest` and
   `charts_config_digest`.
9. The dev kit becomes a runtime image under the same statement.
10. No prompt or rule data is loaded outside a release, and there is no signed channel for evidence out of the gap. A
    change of a prompt or a rule is a release.

## 1. One-way flow and release trust

What may run in the gap, and what proves it.

- **Sources.** Upstream's `main` is the only source of upstream releases. They enter only as the signed bundle that the
  [release gate](../release-verification.md) accepted. A gap release is the only other source of production code.
- **Only a verified release runs** (F1). Outside a dry run validate, load, deploy, ingest and the retiring of legacy
  data refuse every checkout whose bundle signature does not verify against a configured key, whose commit is not the
  bundle's, or that holds a tracked or hidden change ([the guard](../deploy.md#4-signing-and-provenance)). So a plain
  clone of the fork changes nothing.
- **One key for each origin** (F2). The signed MANIFEST says `origin: upstream` or `origin: gap` and is verified only
  with that origin's key (`SNEAKERNET_TRUSTED_PUB`, `SNEAKERNET_GAP_TRUSTED_PUB`). Both files lie outside the checkout
  and the bundle, and may not hold the same key. The import takes only `origin: upstream`.
- **The opt-out** `AIRGAP_UNVERIFIED_CHECKOUT=1` is for connected development and CI. It works only together with
  `CI_REHEARSAL=1` and is never used in the gap; rehearsals there use signed gap releases.
- **Outbound.** Nothing here moves code out of the gap. A defect of upstream leaves it only as the organisation permits,
  at most as a description without site data.

## 2. Isolation of development from the live release

How work in the gap is kept away from the service that people use (last changed 2026-12-24).

- **Two namespaces** (2026-10-30). The **production namespace** holds the live release and the bastion. The **CI
  namespace**, which the platform team creates, holds the GitLab runner manager, its job pods and the dev pod. The
  manager can read every Secret of its namespace and enter every pod, and a Role cannot narrow that. So nothing in the
  CI namespace holds a right in production, the gap signing key or a credential that pushes images.
- **A move** of the service to another cluster is a fresh install of the identical signed release, with a client of its
  own at the identity provider, and never an upgrade in place. Every rule here holds there from the first day. The old
  namespace then stays for rehearsals. A namespace that began without these rules is torn down, not repaired.
- **Roles.** Each has a ServiceAccount of its own. Bastion, dev pod and runner jobs have no rights in the cluster and
  may reach only what the table names ([manifests](../../deploy/workspace/contract.json)).

  | Role | Namespace | May reach |
  |---|---|---|
  | bastion | production | the API server at the addresses in the site's settings (D-3), with the operator's session (§8); the site registry; GitLab, read-only; DNS |
  | dev pod | CI | GitLab, the LiteLLM endpoint with a key of its own, DNS |
  | runner job | CI | GitLab, DNS |
  | runner manager | CI | the API server, GitLab, DNS |

- **Labels.** Workspace pods carry only the label of their role, never `app` or `app.kubernetes.io/*`. Network rules and
  Services of the product select on those, so such a label could let a workspace pod into production.
- **Network.** Everything outbound is denied unless the table permits it; in the CI namespace that rule covers every
  pod. Production Qdrant and the agent refuse from their side too, but a site can switch that off, so the outbound rule
  must hold alone. `networkPolicy.allowedNamespaces` never lists the CI namespace.
- **The runner** (D-1) starts each job in a new pod, and job code never sees the manager's credentials. A job cannot
  override its account, namespace or permitted images, runs nothing privileged, and mounts one read-only volume without
  secrets.
- **Two runner queues** (F11). `gate` has one slot, for merge requests that are ready and for tags; `wip` has three, for
  branches and drafts. So agents' work never waits in front of a merge. No job on any runner builds or signs a release.
- **Agents** run in the dev pod and on a [machine of their own](../agents-vm.md) outside OpenShift. They reach CI only
  through GitLab. The dev pod has no rights in its namespace, because who may create a pod can mount every Secret there.
- **The dev pod's two Secrets.** `mfr-dev-gitlab` (D-4) is the token of a bot with the Developer role and the scopes
  `read_repository`, `write_repository` and `read_api`, never `api`: it cannot approve, merge into `main` or change a
  rule. It ends after about 90 days and is renewed. `mfr-dev-litellm` is the coding agents' own key, issued by the
  platform team with its own limit, budget and record, so a runaway agent or a leak never touches serving.
- **Other credentials.** No workspace pod of the production namespace mounts a Secret. Images are pulled with a robot
  that can only pull.
- **The agents' machine** (2026-12-04) has a token of the same kind. Only its [GitLab
  broker](../agents-vm/gitlab-broker.md#gitlab-broker) holds it, because agent code can read every file of its own
  container. Agents push `agents/<name>` branches, forward only, and open drafts; a person marks them ready. Their CI
  files and tests reach the `wip` runners with no person between, so the isolation proof must hold before anybody relies
  on their pushes.
- **Quotas** (D-5). Both namespaces limit requests and limits, so every container sets both. Jobs no longer share a
  quota with production and may run beside an ingest.
- **The proof.** `isolation_proof.py` covers both namespaces ([how to run it](../deploy.md#workspace-isolation-proof)):
  what each account may do and is refused; which Secrets each pod mounts; that no job can override the runner's
  settings; what each role really reaches, with the API server, production Qdrant and the agent among the targets,
  beside a pod that the release admits and a listener that no rule guards; and that `networkPolicy.allowedNamespaces`
  does not list the CI namespace. The site keeps the record in `gap/records/`.
- **Test data.** Tests and development never write to the production collection or alias. The dev pod and each job have
  a Qdrant of their own, and a rehearsal its own release and volumes. A second collection in the production Qdrant is no
  way out: the chart fixes the collection's name.

**Settings in git and an automatic deploy** (2026-12-24). A namespace's settings may live in `gap/config/<namespace>/`,
and one command by a person brings the namespace to them ([deploy](../deploy.md#automatic-deploy)).

- For one named development namespace, never the live one, a scheduler on the bastion's host may run the same command
  without a person. It needs two marks: one on that host, and one in the settings folder that says how merging into
  `main` is restricted.
- It uses a login of its own for that namespace alone. That login can read every Secret there and start any pod, so no
  Secret of the live service may be stored there. It lies in a file that only the bastion's user reads, never in a pod
  or in GitLab.
- A release, a change of Qdrant or of the index, and every deploy to the live namespace stay with a person. A nightly
  comparison reports and never repairs.

**Refused.**

- *CI in the production namespace with the runner manager as trusted code* (decided 2026-10-28, replaced two days
  later): it could have read every production Secret, and no admission rule sees a read.
- *A runner manager run by the platform team:* the CI namespace confines ours already.
- *The product's LiteLLM key for coding agents:* a shared limit and budget, coding traffic hidden in the product's
  records, and a leak that forces a rotation in production.
- *A GitLab credential held only in memory:* replaced by the token with few scopes.

## 3. Site layer

The paths that belong to the fork (Q8). `site/` is taken: it is the public website.

| Path | Holds |
|---|---|
| `gap/README.md` | The entry point after AGENTS.md: the maintainer group, the named approvers, where site inputs live. Never call it `AGENTS.md`: the context check would demand it upstream |
| `gap/patches.md` | The ledger of gap patches: the title `# Gap patches`, then for each patch `## GL#NNN <full commit sha>` and one `- path: <path>` line for each upstream path it changes, the newest last. Any other heading is refused |
| `gap/config/` | The site's settings without secrets (Q2), such as its `airgap.env` and `workspace.env`. Secrets are named, never written. No `CI_REHEARSAL` keys |
| `gap/records/` | Dated records (`YYYY-MM-DD-<slug>.md`): imports, gap releases, go-live checks, isolation proofs, incidents. Never in `docs/records/` |
| `gap/runbooks/` | Procedures of the site that upstream cannot know |
| `gap/dev/` | Notes for development at the site |
| `.gitlab/CODEOWNERS` | Generated (§6) |
| `.gitlab/issue_templates/`, `.gitlab/merge_request_templates/` | The gap's forms |

- **Everything else belongs to upstream,** the workspace manifests in `deploy/workspace/` included, because the fresh
  install needs them on the first day.
- **Upstream never tracks `gap/` or `.gitlab/`** (F3). A check fails on GitHub when one exists, and the import refuses
  such a release.
- **AGENTS.md's hard boundaries hold here too,** apart from Q2.
- **A gap patch** is one commit that changes upstream's paths. It needs an approved GitLab issue, the trailer
  `Gap-Patch: GL#NNN` and its section in the ledger, in the same merge request. A path that the Verifier owns gets a
  commit of its own (D2). It reaches production only inside a gap release.

## 4. Release import procedure

How an upstream release enters the fork. [`scripts/gap/import_release.sh`](../../scripts/gap/import_release.sh) does the
work, and its `--help` lists the inputs. Agents never push `main`.

**The fork is created once,** by the gap maintainer:

1. Check the first release's tarball against its `.sha256`, unpack it and run its `sh bootstrap.sh` with
   `SNEAKERNET_TRUSTED_PUB` set. There is no fork yet, so this is the bundle's own code; every later import verifies
   with the fork's code first.
2. Push its history to the empty GitLab project.
3. Commit `gap/README.md`, a `gap/patches.md` with only its title line, and the `.gitlab/CODEOWNERS` that
   `python3 -I scripts/gap_codeowners.py write --group @<group> --approver @<user>` writes, with the trailer
   `Upstream-Release: <SHA>`.
4. Then protect `main` (§6).

**Every later import** runs from the fork clone:

```sh
export SHA=<40-hex sha from the tarball name qdrant-pdf-rag-<SHA>.tar>
export BUNDLE=/abs/path/qdrant-pdf-rag-$SHA.tar
export SNEAKERNET_TRUSTED_PUB=/abs/path/trusted-release-signing.pub
export FORK=/abs/path/gitlab-clone
export R=/abs/path/releases/$SHA
sh "$FORK/scripts/gap/import_release.sh"
```

- **It verifies** the bundle against the required key; there is no trust on first use. It refuses a release that is
  older, already imported or not a descendant of the last import, and one that brings `gap/` or `.gitlab/`.
- **It sets every gap patch aside, merges, and applies the patches again** in the ledger's order. So a conflict in the
  merge is always unexpected and stops the import. A patch that conflicts now, or has become empty, stays aside.
- **It proves the result:** outside the site layer the fork equals the release and exactly the patches of the ledger.
- **Success** ends with `IMPORT READY <SHA>` and the command to push. The script never pushes.
- **A stop** is one `STOP:` line with the cause and the next action. If that is a report, open or update the GitLab
  issue `Release import <SHA> stopped` with the last 20 lines.
- **Run the same command again** after a stop. It clears what is unfinished and loses nothing: changes that were not
  committed become a named stash, and commits that the script did not make, yours included, a named branch.
- **Never** run it again after the push; correct the branch with new commits. Never use `git rebase`, `--force`, `-X
  ours`, `-X theirs` or `--squash`, and never edit a path of upstream to make a check pass.

After `IMPORT READY`:

1. Do these by hand.
   - **Dev kit.** If `agent_doctor` refuses the kit, it names the one to request. Stop until that is installed.
   - **CODEOWNERS.** Run `python3 -I scripts/gap_codeowners.py refresh` and commit the file. The `hygiene` job fails
     while it is old.
   - **Keys.** Bring the changes of `$R/env-keys.diff` into `gap/config/`, in a commit of their own.
   - **Extension surface.** Change every use of a name that `$R/release-notes.diff` lists as removed or renamed (§9).
   - **Set-aside patches.** For each line of `$R/issue-notes.txt` reopen the GitLab issue, or comment on it, with the
     note. A patch that was not applied is reworked as a new one, or retired.
   - **Job services.** When the release adds or changes a job service image (a `services` reference in `.gitlab-ci.yml`,
     or the default of its variable), run `sh scripts/airgap/ci_service_images.sh <CI_APPROVED_REGISTRY>` on the
     bastion, after that release's `airgap:load` and before the push ([deploy](../deploy.md#quay-image-roles)). It
     prints which project variables to set. Without the image every pipeline fails and nothing can merge.
2. Push with the printed command, `git -C "$FORK" push origin "import/$SHA"`, and let that branch's pipeline finish
   before step 3: it runs on `wip`, so it waits in front of nobody's merge.
   - Every job must be green, `load` and `agent-probes` included; write how long these two took in the release record.
   - A job that cannot be made green holds the import until an upstream release comes without that job, its row in the
     lane map and their pins. Never remove or soften it in the gap. Report it upstream as far as the organisation
     permits.
3. Open a draft named `Import upstream release <SHA>` that gives `SHA`, `PREV` (the last import, from the newest
   `Upstream-Release:` trailer on `main`), `$R/reapplied.txt` and the commits of step 1.
4. The approvals of §6 apply, and the gap maintainer merges with a merge commit. A squashed or rebased import loses
   upstream's ancestry and makes every later import conflict. Remove `$R` after the merge. A branch from before the
   import may then fail with `expected job load did not run` until it takes the new `main`.

## 5. Gap releases

How code written in the gap reaches production (last changed 2026-12-08). D1 to D12 are this section's own decisions.
The commands and refusals are in the [runbook](../runbooks/gap-release.md). AGENTS.md's "No builds in the gap without an
approved issue" stays, and that issue is the gate.

1. **Authorise** (D4). An approved GitLab issue names the commit, a merge commit on `main`. The gap maintainer puts a
   protected annotated tag on it with one line `Gap-Release: GL#<n>`. The authorisation is the signer, who reads the
   printed commit and the release's identity.
2. **Build nothing** (D1, D2). The release takes the image layers of its upstream base byte for byte. Only the two
   layers with `src/` and `scripts/` may be replaced, from the tagged commit, after the tool has rebuilt the base's own
   two and so proved itself. When neither layer changes, all layers are the base's and this proof is left out, because nothing new
   is made (the maintainer, 2026-12-03). What changed since the base must stay inside an allow-list. A lock, a pin, a Containerfile
   or a licence input goes upstream.
3. **Pack and sign.** Packing runs on the bastion, from the installed signed release, in a session without credentials
   for cluster or registry. The bundle has upstream's layout, the reference documents of its base (D7) and exactly the
   tagged history (D10). It says `origin: gap` and what it is based on. The sha256 of its list of checksums is the
   release's **identity**.
   - Signing happens outside the bastion, which never holds a private key (D3). Preferred: an RSA-3072 key that never
     leaves the site's Vault. Without Vault: a key with a passphrase, in a signing pod without network that is deleted
     afterwards.
   - The key is a trust anchor of its own (Q4). Its public key lies outside the fork (`/work/anchors/gap.pub`), so no
     merge request can change it.
4. **Verify and record** (D5). The installed release checks the bundle, its base, the allow-list, the ledger and every
   member before anything from it runs. The [record](../gap-release-record.md) goes to `gap/records/`. A required check
   that was not run blocks the release.
5. **Rehearse** (D6) in a namespace for rehearsals, with a Qdrant and volumes of its own. Never in the production
   namespace, not even as a second release: the names of the release and its objects are fixed. The [go-live
   checks](../install_and_ops.md#site-openshift-acceptance) pass there.
6. **Promote** the identical release, without packing it again.
7. **Roll back** to the previous signed release, from its own kept workspace and bundle; the data follow the [recovery
   runbook](../install_and_ops.md#upgrade-and-recovery-runbook). Keep both, and the base of every kept gap release,
   until the new one has passed its go-live checks.

- **An upstream release** (2026-12-08) is rehearsed first in the same way when its runtime differs from the installed
  one (base image, locks, Containerfile, wheels, BM25 weights), or when it needs a re-embed. Others may go straight to
  production. The notes that come with a release say which case it is.
- **After a gap release** (D8) an upstream release is promoted only if it contains every patch of the ledger, or the
  record says which patch was dropped.
- **Replaced layers** need a green run of the `kind-gap-rehearsal` lane on the base commit (2026-12-03).
- **Deferred** (D9): a check by a machine that a release was rehearsed. The record shows it, and no release driver or
  separate deployer is added for it.
- D11: no pipeline job builds or signs. D12: releases without and with replaced layers came as two reviews.

## 6. Governance in the gap

Who approves in the gap, where GitHub's Verifier cannot run.

- **Settings,** recorded once in `gap/records/`: `main` is protected and nobody pushes to it; a merge needs a successful
  pipeline and the approvals below; merges are merge commits, never squashed.
- **CODEOWNERS** (Q5) is written by `scripts/gap_codeowners.py`. Group and approvers are arguments, so no site's name
  enters upstream. The file keeps to the syntax of GitLab 17.0, the oldest version supported.
  - **Every path except `gap/`** needs an approval of the gap maintainer group. `gap/records/` needs a named approver
    instead, because a record is the proof that a release was rehearsed (proposed; in the code since 2026-12-08).
  - **The protected list** also needs a second, named approver. It holds what the Verifier protects upstream, the gap's
    own gates, and every file that a script reads or runs when it packs, signs or verifies a release or a kit (the
    maintainer, 2026-11-02). An
    approver is a person, never a group; one person may give both approvals (2026-10-31). A reference that the derivation of
    the list cannot resolve fails, unless it was reviewed by name.
  - **No shadow code.** A file that only the group approved must not slip into those scripts. So their Python runs
    isolated (`python3 -I`). Since the maintainer's decision of 2026-11-14 every place from which one of their modules
    could be loaded is on the list, and a compiled
    Python file is refused anywhere.
  - **What the list cannot see:** a path that a script builds while it runs, files that it reads through a directory,
    text that `eval` runs, and code from outside the repository.
- **"Required verification met"** means three things. The latest pipeline of the merge request is green, with every job
  run and no test skipped. The approvals are there. The text of the merge request names, for each
  [live-stack](../live-stack.md#verification-minimums) row that the change selects, the GitLab job that proved it, or
  NOT RUN.
- **Rows without a GitLab job** (browser, HA, packaging, semantic evaluation) are NOT RUN for now (Q7), and that is not
  a pass. A change that selects one is verified only by the rehearsal of a gap release.
- **The Verifier's programs** stay in the tree, unchanged and inert, because they need GitHub. The second named approval
  takes the Verifier's place.
- **AGENTS.md in the gap:** "PR" means MR, and "yonatan895" means the gap maintainer group. Agents open drafts. They are
  neither code owners nor approvers, and never approve, mark ready or merge.

## 7. Issue references

GitHub's issues are public. The dev kit brings an offline copy of them, renewed with each kit (Q9).

- Text written after this record says `GH#NNN` for a GitHub issue and `GL#NNN` for a GitLab issue of the gap (Q6).
- A bare `#NNN` in a committed file is older and means GitHub. It is not rewritten, because that would conflict on
  import. In GitLab's own issues and merge requests it is GitLab's.

## 8. Dev workspace image and dev kit (D3)

How the tools for development and operation reach a site (last changed 2026-12-05).

- **One image** (`images/Containerfile.devkit`) serves the bastion, the dev pod and the runner jobs, under
  `restricted-v2` with any non-root user. It holds CPython 3.14 (GIL), Task and Helm, the locked dev environment, `oc`
  in the version that the platform team names (D-6b), `skopeo`, the session login and the coding agents' tools, all
  pinned. So work at the site installs no dependency and builds no image.
- **It is built on the connected side only.** The gap verifies the kit and copies the image into its registry.
- **RPMs** come from an image of their own, pinned by digest. The public repositories serve only the newest build of
  each package, so a rebuild from an exact list soon fails. A check on GitHub looks every week whether each pinned
  package is still served. A security update of an RPM is a deliberate change of the
  list. That the pinned image came from its recipe rests on the factory, which never moves a tag; no check of the kit
  reads that tag yet. GPL-licensed RPMs are accepted.
- **The kit's key** (Q3) is one SHA-256 over the pinned inputs, which `scripts/devkit_key.py` lists.
  `scripts/tools/devkit-pin.txt` records it with the image's digest, and the GitLab jobs run exactly that image. An old
  pin is refused when a kit is packed and by the release gate, not in a dependency PR (D-8). `agent_doctor` refuses a
  kit that does not fit the lock and names the one to request.
- **The kit** is a signed folder of plain files, apart from the release bundle: the image, its licences and SBOM, the
  tools and runbook for Windows, the installer, the scripts for the agents' machine and the copy of the issues. It has
  no archive at the top, because a site's transfer may forbid that, and no links, because they are unsafe. The dev
  wheels are in it only as the installed environment (D-7). A text in the copy of the issues that looks like a credential
  stops the packing.
- **Its signature** is made with the connected release key (Q4).
- **When** (D-9). A release brings a new kit only when the key changes, and its MANIFEST names the key it needs. Under
  the same key a kit may be signed again for a newer copy of the issues.
- **The bastion** has no rights in the cluster (D-2) and mounts no Secret. When a session starts, the operator's `oc` on
  Windows pipes in two credentials: the short-lived login token (D-3) and the registry robot's. Both stay in memory, and
  a logout or the end of the pod removes them.
- **From Windows** the [runbook](../runbooks/devkit-windows.md) verifies the kit, pushes the image, creates the bastion,
  copies the kit into it and installs. The first image must come this way, because no image at the site has `oc` and
  `skopeo` before it. If Windows cannot push, a pod of the previous release does.
- **Trust anchor.** A verifier inside the kit cannot vouch for itself. So the connected side publishes two SHA-256
  fingerprints on GitHub: that of the kit's signed list of checksums and that of the release bundle. The operator brings
  the first 16 characters of each by another way than the transfer, and checks both before anything is pushed and before
  a token reaches a pod. The kit is checked with the text below, which is published with the anchor and never taken from
  the kit.
- **Proof** has three parts (D-6): Linux CI, a Windows job on GitHub, and steps that the site records.
- **Space** (D-10): 30 GiB for the bastion's volume and 20 GiB for the dev pod's. An import needs about three times the
  size of the release, on the dev pod's volume.

**Refused.** *The kit inside every release bundle:* each release would carry the tools over the slow transfer. *Building
the dev environment in the gap from wheels:* it needs an interpreter that is not there, and it is a build without an
issue.

### The anchor bootstrap (verbatim)

`scripts/devkit/pack.sh` prints this text with the anchor, and the release record publishes both. The operator sets
`$Kit` (the kit's folder) and `$Anchor` (the 16 characters), pastes these three lines into Windows PowerShell 5.1 and
goes on only after the `PASS:` line. This copy is the authority; the runbook's copy must be identical.

<!-- devkit-anchor-bootstrap -->
```powershell
$r=Get-Item -LiteralPath $Kit -Force;$f=Join-Path $r.FullName 'SHA256SUMS';$w=New-Object 'Collections.Generic.Dictionary[string,string]';$e=$null;if($r.Attributes -match 'ReparsePoint'){$e='the kit directory (link)'}elseif(-not(Test-Path -LiteralPath $f -PathType Leaf)){$e='SHA256SUMS (missing)'}elseif((Get-FileHash -Algorithm SHA256 -LiteralPath $f).Hash.Substring(0,16) -ne "$Anchor".Trim()){$e='SHA256SUMS (fingerprint is not the anchor)'}else{foreach($l in [IO.File]::ReadAllLines($f)){$p=$l -split '  ',2;if($p.Count -ne 2 -or $p[0] -cnotmatch '^[0-9a-f]{64}$' -or $w.ContainsKey($p[1])){$e='SHA256SUMS (malformed)';break};$w[$p[1]]=$p[0]}}
if(-not $e){$b=$r.FullName.TrimEnd('\','/').Length+1;foreach($i in Get-ChildItem -LiteralPath $r.FullName -Recurse -Force){$n=$i.FullName.Substring($b).Replace('\','/');if($i.Attributes -match 'ReparsePoint'){$e="$n (link)";break};if($i.PSIsContainer -or $n -cin 'SHA256SUMS','SHA256SUMS.sig','SHA256SUMS.sha256'){continue};if(-not $w.ContainsKey($n)){$e="$n (not in SHA256SUMS)";break};if((Get-FileHash -Algorithm SHA256 -LiteralPath $i.FullName).Hash -ne $w[$n]){$e="$n (differs)";break};[void]$w.Remove($n)};if(-not $e -and $w.Count){$e="$(@($w.Keys)[0]) (missing)"}}
if($e){"FAIL: $e. Do not use this kit: transfer it again, and report it if this repeats."}else{'PASS: the kit matches the anchor and SHA256SUMS exactly.'}
```

## 9. Extension surface (open question 2, decided)

The names that the gap builds on are a **public API**, limited to this list. Without that promise an import would show a
broken name only when a patch or a site's setting fails.

| Category | What belongs to it |
|---|---|
| `airgap.env` keys | every key that `airgap.env.example` shows, and the retired ones |
| Chart values | those that a site's configuration sets |
| Tasks and flags | every task of `task --list`, the flags of the `airgap:` scripts, the inputs of the import |
| `gap/` paths | the table of §3 |
| Release bundle | the names of the tarball, its members and the fields of its MANIFEST |
| Tools that a site writes | [contract 1](0036-site-tools.md#versions), with the commands of `site_tools.py` |

- **An item is removed or renamed** only with both a way over and a `- removed` line in the [release
  notes](../release-notes.md). The way over: the old name still works, or it is refused with a fixed message that names
  the new one.
- **Retirement without a successor** (2026-12-03) needs an accepted decision record that names the item; the note then
  reads `` - removed `<category>:<item>`; retired by ADR-NNNN ``. An input that somebody can still supply keeps a fixed
  refusal, and a test names it; the text of a Helm schema alone does not count. A retired task needs nothing more, because calling it fails already.
- **Enforced** by `scripts/extension_surface.py`, which reads the list from the code, and by a snapshot in the tests. A
  gap patch that changes the surface changes the snapshot too. The contract for a site's tools has its own snapshot and
  enforcer, `tests/test_site_tool_contract.py`: within its number nothing goes, with or without a release note.
- **Not part of it:** the protected list and the arguments of the CODEOWNERS generator, the inputs of the kit's key, the
  message of `agent_doctor`, and the `Upstream-Release:` trailer.

## Not built yet

- The check for §5 D8, which must exist before the first import over an installed gap release, and a program that writes
  the table of checks in a gap release's record; people fill it in now.
- The check for §5 D9, and points 1 to 4 and 9 of the [delivery path](#the-delivery-path-2026-12-08).
- What only a site can record: a gap release that it has run (F6), its isolation proof, GitLab's settings, and a
  pipeline on its own runner. Whether the cluster's Secrets are encrypted at rest is a question to the platform team.
- The rest of F8: the [bootstrap guide](../install_and_ops.md#gap-fork) points to §4 and §5 and does not hold them
  itself yet.

## Consequences

- Development in the gap has first-hand context, but less capable models do it, on the cluster of the live service, and
  what is learned there does not flow back.
- Every import sets each gap patch aside and applies it again: two commits for each patch. One that the release breaks
  stays aside until its issue is reworked.
- "The pipeline is green" means something only when it runs on a real runner, with the tests and limits that GitHub's
  has.
