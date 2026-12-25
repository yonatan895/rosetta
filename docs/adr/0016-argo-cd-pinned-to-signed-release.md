# ADR-0016: Deployment through the platform's Argo CD, pinned to the signed release commit

- **Status:** deferred (withdrawn from delivery path, 2026-12-08 / 2026-12-12;
  confirmed 2026-12-19), except for the amendment of 2026-12-22 below. The
  D6 flow was never accepted onto the delivery path.
  **Amendment ACCEPTED 2026-12-22 (maintainer's decision), for a new
  development namespace only:** `airgap:deploy` can hand its apply to Argo CD,
  off by default. "Amendment (2026-12-22)" at the end is the design in force;
  it replaces D2, D6, the prune rule of D3, the release rollback of D8 and
  maintainer decisions 1 and 3. Helm stays the default and the path of every
  other namespace.
  Amendment 2026-12-08 (maintainer's decision): this record stays off the
  delivery path; the delivery decisions in ADR-0009 do not depend on it.
  Amendment 2026-12-12 (maintainer's decision): a reopening of the pilot was
  considered and withdrawn the same day; this record stays deferred and off
  the delivery path. The count under "Considered options" is the reason.
  Prerequisite pull requests are listed in D11. The coordinator's recommendation (central controller, one set of Applications
  per namespace, manual sync, prune off, pilot on a new namespace) was
  accepted in principle on 2026-11-25. Maintainer decisions 2026-11-25:
  1. *(Replaced 2026-12-22, P3: `airgap.env` stays the one record.)*
     **Where deployed settings live (D6).** Each Application's
     `targetRevision` is pinned to the signed release commit already in the
     fork, and the per-namespace settings live in the Application spec. The
     Application manifests themselves are kept as non-secret site
     configuration in the fork's site layer, `gap/config/<cluster>/<namespace>/`
     (ADR-0009 §3, Q2), so each namespace's settings stay versioned. The
     bastion applies them.
  2. **The weaker gate is accepted for the dev pilot (D6, G1),** with two
     measures and one open question: namespace RBAC limits who may edit
     Applications; the post-sync verify step checks that `targetRevision`
     equals the recorded signed sha; and whether the platform project can
     enforce commit-signature verification stays an open site question
     (input 10). Production
     adoption needs that question answered (D10).
  3. *(Replaced 2026-12-22, P3: the charts artifact holds it unpacked.)*
     **The vendored Qdrant chart** is also kept as an unpacked directory
     beside the archive, in its own prerequisite pull request, with a check
     that the directory is byte-identical to the archive's contents (D11
     item 1).
  4. **The Qdrant key Secret is operator-created** by a bastion task;
     rotation is that task plus a restart (D4). D4 notes the fit with the
     site Vault.
  5. **The pilot restores its corpus by upload through a port-forward**
     (D10). The pilot doubles as the first cross-cluster restore rehearsal.
  6. **The Kind lane with a disposable Argo CD** is added, non-gating until
     the pilot passes (D11).
  7. **The own-instance fallback (D1)** is recorded, not approved.

  Accepting this record deploys nothing and changes no default:
  `airgap:deploy` stays the only deploy path outside the pilot namespace
  until the pilot's exit criteria (D10) are recorded. It **amends**
  [ADR-0009](0009-gap-fork.md) and two passages of [`docs/deploy.md`](../deploy.md), as "Amendments" lists. Site
  names stay off GitHub: this record writes `<cluster>` and `<namespace>`.
- **Context:**
  - `airgap:deploy` installs two Helm releases in each namespace, the vendored Qdrant chart and our own, from the
    bastion (the pod from which an operator deploys). Nothing shows at one place which release and which settings each
    namespace runs.
  - A platform team may offer one central Argo CD, which applies through an account of its own in our namespaces. We
    cannot change its configuration, only what our Applications say.
  - The Qdrant chart makes new keys whenever it is rendered without a cluster, and Argo CD renders that way.
  - Much of a deploy is no apply: checks before it, and waits, image checks and provisioning after it.
  - The signed bundle is the gate for what may run, and Argo CD reads its charts from somewhere else.
- **Labels:** D1 to D11 are the design of 2026-11-25, P1 to P8 that of 2026-12-22. The maintainer's decisions 1 to 7 of
  2026-11-25 stand in D6 (1 and 2), D11 (3 and 6), D4 (4), D10 (5) and D1 (7). This shorter wording changes no decision
  (proposed).

## Decision

Every namespace is deployed by `airgap:deploy` with Helm; this record keeps what was proposed for the platform's Argo
CD, why it was withdrawn, and when to look at it again.

## What was proposed

Two designs, told as they were proposed. The status above says what became of them.

### The design of 2026-11-25

The platform's Argo CD applies both charts in every namespace, from the commit that was signed.

- **D1, the platform's central Argo CD.** We run none of our own. It would hold a standing token with admin rights in
  the deployment namespace, while [ADR-0009](0009-gap-fork.md#2-isolation-of-development-from-the-live-release) keeps
  that power in an operator's session. It would also cost quota and upgrades. If the central one cannot serve us, an own
  one in a namespace for tools is the recorded fallback. It is not approved.
- **D2, two Applications in each namespace,** one for each chart, with today's Helm release names, so that no object
  gets another name. A person syncs them by hand, Qdrant first.
- **D3, tracking by label.** Argo CD marks each object that it applies with `app.kubernetes.io/instance`. Selectors and
  pods keep the Helm release name, so nothing that cannot change is touched.
  - The mark must never equal a Helm release name. Else Argo CD would take the Qdrant volumes for its own objects that
    the release dropped, and offer to delete them. The mark contains `_`, which no release name can.
  - What is made outside Argo CD never carries the mark: Secrets, ingest and maintenance Jobs with their volumes, the
    bastion.
  - There is no automated sync, no repair by itself and no pruning; the operator deletes what a release dropped. Argo CD
    honours Helm's keep policy when an Application is deleted, not when a sync prunes. So before any pruning, every
    volume claim that must stay says so in Argo CD's own terms.
  - The Qdrant chart's ServiceMonitor stays off, because its selector would no longer match.
- **D4, no key made by the chart.** The operator creates the Secret with the Qdrant keys before the first deploy, and
  the chart renders none. Name and content are the chart's, so every reader stays as it is, and a Vault could write the
  same Secret later. Rotating is that command and an explicit restart. Without Argo CD the chart's own Secret stays the
  default.
- **D5, ignore rules** stand in the Application. Each names the object, the path and who changes it. A difference that
  nobody can explain stops the pilot.
- **D6, pinned to the signed commit.** Both Applications name the full sha of the signed MANIFEST, never a branch or a
  tag, so the release is first imported into the fork. Their manifests are settings of the site without secrets:
  reviewed and merged under `gap/config/<cluster>/<namespace>/`, and applied by the bastion only when they equal, byte
  for byte, what it makes again from the verified bundle.
- **D7, no Secret in git or in Argo CD.** Operators make every Secret, and the charts name it.
- **D8, later work stays with the operator:** ingest, publication, removal of old data, snapshots, restore, copies of
  Open WebUI, provisioning. It gets on with Argo CD because its objects carry no mark and nothing syncs by itself. Such
  a task never edits an object that Argo CD manages. A rollback is the same flow from the previous release's workspace.
- **D9, one bastion for each cluster,** in a namespace for tools that holds no deployment. Each gets the same tarball,
  and its trust anchor by another way, never from the other bastion or from GitLab. The records of both must name the
  same release and the same image digests.
- **D10, the pilot** is a fresh copy in a new namespace on a second cluster.
  - Its corpus comes as a snapshot, uploaded from the bastion through a port-forward; a maintenance Job is the fallback.
    Data, completions and the record of the publication come back together or not at all. No restore across clusters has
    been rehearsed, so this would be the first.
  - It passes when Argo CD's render equals Helm's, a second sync changes nothing, the restore and an ordinary ingest
    work, and an upgrade, a rollback and a key rotation have been done.
  - Then the existing development namespace moves, in a window and with an approved issue.
  - Production is a fresh install after both have run one release cycle. It needs an answer to G1 first.
- **D11, the order of the work:** one pull request for each piece, among them an unpacked copy of the Qdrant chart that
  is checked against the archive, and a test lane with a disposable Argo CD, which blocks nothing until the pilot has
  passed.

### The design of 2026-12-22

`airgap:deploy` stays the one command and hands only its apply to Argo CD, in a new development namespace. It was a
first version to learn from, so two things alone were strict: without its key nothing changes, and no path loses data,
keys or volumes.

- **P1, one command.** Every check before the apply stays. In place of the two Helm upgrades the script applies one
  Application, asks for one sync, waits at most ten minutes for the answer, and goes on with its usual waits, image
  checks and provisioning. Nobody needs a login, a command line or a button of Argo CD.
- **P2, one Application with two sources** (replaces D2). It is called `rosetta` and lives in the deployment namespace;
  its sources are the two charts, with today's Helm release names. Helm does not wait between its two upgrades either,
  so no order is lost. The values file goes in as text, so its nulls survive, and each Helm flag as the field of the
  same meaning. There is no second mapping of settings.
- **P3, pinned by content** (replaces D6 and the unpacked chart of D11). The charts are one OCI artifact, built from the
  committed charts when a release is packed. It is a member of the signed bundle, and the signed MANIFEST has its
  digest.
  - Both sources name that digest, and the deploy fails unless the sync reports it. A gap release builds the artifact
    again for its own commit.
  - Nobody commits or carries a manifest: `airgap.env` stays the one record of a namespace's settings.
  - The first design had refused an OCI source, because the central Argo CD needs a credential for the registry and a
    tag is no signed content. The digest answers the second.
- **P4, a sync only applies** (replaces the pruning rule of D3). A deploy asks for each sync, and that sync also removes
  what the release no longer has. There is no automated sync, no repair by itself, no wave, hook, `PruneLast` or
  finalizer. `PruneLast` would wait until every object is healthy, and a volume claim that no pod has used yet never is.
- **P5, one writer.** Without the key the deploy refuses objects that Argo CD tracks. With it, the deploy refuses an
  Application `rosetta` that deploys something else, and one whose sync still runs. Helm's release records of a
  namespace that moved stay, and nothing reads them.
- **P6, an existing namespace is not moved.** The steps were proven only so that the mode can be left again. The way in
  is one release deployed twice: first with Helm and the operator's own key Secret (D4), then with Argo CD.
- **P7, rollback** is the previous release's own `airgap:deploy`, as without Argo CD (narrows D8). A release that does
  not know this mode needs the way back first.
- **P8, one key.** `ARGOCD_PROJECT`, the name of the platform's project, selects the mode; unset means Helm. No setting
  that exists could supply that name.

**What a trial showed,** on a disposable cluster with Argo CD 3.1 that was not OpenShift: both Helm versions render the
same objects; a second deploy changes nothing; when a deploy fails, the old agent pods go on answering; the way back to
Helm restarts no pod. When the Application is deleted with its objects, volumes and Qdrant keys stay. An environment
variable that somebody adds by hand is neither shown nor repaired by Argo CD.

## Why it was withdrawn

- **The first design needs more hands** (2026-12-12). For one deploy it takes at least four commands that write to the
  cluster and nine decisions by a person, and four files that the operator edits or carries. Helm takes one, two and
  one. And Argo CD would replace only the two Helm upgrades.
- **The second needs no more hands than Helm, but no step goes away.** It gives one view of every deployed object, with
  its revision and any difference from the release. Verification, image loading, Secrets, configuration, checks,
  provisioning and ingest stay on the bastion.
- **Two ways to apply are a cost.** So the second design came with a rule for its end: when nobody uses the view after a
  few releases, the mode is deleted; when every namespace has moved, the Helm path is.
- **The gate gets weaker** (G1).

## When to look at it again

When three site runs of the one deploy path exist, the platform enforces the integrity of our sources, and the Helm path
could be deleted everywhere. The platform team then answers first:

- Which version of Argo CD runs, does it watch our namespaces, and under which project?
- Can the project enforce signatures for our source? Argo CD 3.1 can for Git only, so the signed commit in the fork is
  the source to open again for production.
- Who may edit Applications in our namespaces?
- May the project use an OCI source, with which credential and certificate authority?
- Does the platform add automated sync, repair, time windows or a finalizer?
- May its account change and delete every kind of object in our charts?
- Do the names fit? Namespace and Application name together may have 62 characters.

## Guarantees

What a namespace under the second design could rely on.

| Guarantee | Rests on | Who can change that | Limit |
|---|---|---|---|
| G1. Argo CD applies only what the verified release holds | The bastion checks the signature; the Application names the digest | Whoever may edit Applications in the namespace | Argo CD checks no signature. An edited Application is refused by `prove.sh` and set back by the next deploy, but not prevented |
| G2. Argo CD deletes no data | The options on the kept claims; the mark that equals no release name | Admins of the namespace; the platform | Deleting the Application with its objects stops the service. Volumes and the Qdrant keys stay |
| G3. A sync never changes the Qdrant keys | No Secret in the render | A release | None known |
| G4. No Secret is in git or in an Application | Operators make them; charts only name them | Operators | None known |
| G5. Argo CD neither adopts nor removes what later work makes | No mark on those objects; nothing syncs by itself | A release | None known |
| G6. Both clusters run the same release | D9 | The connected side; the keeper of the anchor | First design only |

**G1 is weaker than with Helm,** where the guard refuses unverified code before it acts. This was accepted for a
development namespace. For production it stays open and needs a decision of its own.

## Refused

- *An Argo CD of our own:* see D1.
- *Two Applications with an order between them* (2026-12-22): a second sync and a second wait for an order that Helm
  does not have.
- *Automated sync and repair:* a change would no longer follow a verified deploy, and a repair would hide who changed
  what.
- *Committed Application manifests* (2026-12-22): a second copy of `airgap.env`, and a merge request for each deploy. *Manifests
  only on the bastion* (2026-11-25): nothing in git would say which settings a namespace runs.
- *The signed commit in the fork as the source* (2026-12-22): the release must be imported first, and the Qdrant chart
  must stand unpacked in the tree.
- *A deploy commit or tag in the fork with rendered values:* the bastion would need a credential that writes to GitLab,
  and the deployed commit would differ from the signed one.
- *One umbrella chart, or an Application that makes the others (app of apps):* the first changes the release names. With
  the second a merge in the fork, not the check on the bastion, would move the deployment.
- *The chart's own key Secret, with its content ignored:* Argo CD would manage a Secret, and one missing rule would
  change the keys.
- *One bastion for two clusters:* it would hold the credentials of both.
- *Snapshots through Qdrant itself, by a Route or from a URL:* there is no Route to Qdrant, and it would need new ways
  out.
- *Snapshots through GitLab's package registry:* not now. Manual text would then lie in GitLab, which needs a decision
  of its own.
- *Ingest instead of a restore for the pilot:* the pilot should be a copy, and the rehearsal of the restore is owed
  anyway.
