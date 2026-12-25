# ADR-0016: Deployment through the platform's Argo CD, pinned to the signed release commit

- **Status:** deferred, except the first version of 2026-12-22, which is accepted for a new development namespace only
  and is off by default. The wider design of 2026-11-25 stays off the delivery path (decided 2026-12-08 and 2026-12-12,
  confirmed 2026-12-19). This shorter wording changes no decision (proposed).
- **Labels:** P1 to P8 are the first version. D1 to D11 and the maintainer's decisions 1 to 7 belong to the wider
  design.
- **Owners:** what an operator sets, sees and is refused: [deploy](../deploy.md#argo-cd). The Qdrant keys:
  [deploy](../deploy.md#qdrant-operator-secret). The delivery path: [ADR-0009](0009-gap-fork.md#decision).

## Context

Why Argo CD was considered, and what stood in its way.

- `airgap:deploy` installs two Helm releases in each namespace, the vendored Qdrant chart and our own, from the bastion
  (the pod from which an operator deploys). Nothing shows at one place which release and which settings each namespace
  runs.
- A platform team may offer one central Argo CD, which applies through an account of its own in our namespace. We cannot
  change its configuration, only what our Application says.
- The Qdrant chart makes new keys whenever it is rendered without a cluster, and Argo CD renders that way.
- Much of a deploy is no apply: checks before it, and waits, image checks and provisioning after it.
- The signed bundle is the gate for what may run, and Argo CD reads its charts from somewhere else.

## Decision

In a new development namespace that names the platform's project, `airgap:deploy` lets the platform's Argo CD apply the
release; everywhere else Helm applies it, as before.

### The first version (2026-12-22)

What is accepted. It is there to learn from, so only two things are strict: without the key nothing changes, and no path
loses data, keys or volumes.

- **P1, one command.** Every check before the apply stays. In place of the two Helm upgrades the script applies one
  Application, asks for one sync, waits at most ten minutes for the answer, and goes on with its usual waits, image
  checks and provisioning. Nobody needs a login, a command line or a button of Argo CD.
- **P2, one Application with two sources** (replaces D2: two Applications, synced by hand in order). `rosetta` lives in
  the deployment namespace; its sources are the two charts, with today's Helm release names. Helm does not wait between
  its two upgrades either, so no order is lost. The values file goes in as text, so its nulls survive, and each Helm
  flag as the field of the same meaning. There is no second mapping of settings.
- **P3, pinned by content** (replaces D6 and the maintainer's decisions 1 and 3: a pin to the signed commit in the fork,
  committed manifests, and an unpacked Qdrant chart in the repository). The charts are one OCI artifact, built from the
  committed charts when a release is packed. It is a member of the signed bundle, and the signed MANIFEST has its
  digest.
  - Both sources name that digest, and the deploy fails unless the sync reports it.
  - A gap release builds the artifact again for its own commit.
  - Nobody commits or carries a manifest: `airgap.env` stays the one record of a namespace's settings.
- **P4, a sync only applies** (replaces D3's "prune off"). A deploy asks for each sync, and that sync also removes what
  the release no longer has. There is no automated sync, no repair by itself, no wave, hook, `PruneLast` or finalizer.
  `PruneLast` would wait until every object is healthy, and a volume claim that no pod has used yet never is.
- **P5, one writer.** Without the key the deploy refuses objects that Argo CD tracks. With it, the deploy refuses an
  Application `rosetta` that deploys something else, and one whose sync still runs. Helm's release records of a
  namespace that moved stay, and nothing reads them.
- **P6, an existing namespace is not moved.** The steps are proven only so that the mode can be left again ([the way
  back](../deploy.md#argo-cd)). The way in is one release deployed twice: first with Helm and the operator's own key
  Secret (D4), then with Argo CD.
- **P7, rollback** is the previous release's own `airgap:deploy`, as without Argo CD (narrows D8). A release that does
  not know this mode needs the way back first.
- **P8, one key.** `ARGOCD_PROJECT`, the name of the platform's project, selects the mode; unset means Helm. No setting
  that exists could supply that name.

**What it gives** is one view of every deployed object, with its revision and any difference from the release. No step
of the deploy goes away: verification, image loading, Secrets, configuration, checks, provisioning and ingest stay on
the bastion.

**How it ends.** Two ways to apply are a cost. If nobody uses the view after a few releases, the mode is deleted. If
every namespace has moved, the Helm path is deleted.

### What also holds in this mode

The parts of the wider design on which the first version rests.

- **D1, the platform's central Argo CD.** We run none of our own. It would hold a standing token with admin rights in
  the deployment namespace, while [ADR-0009](0009-gap-fork.md#2-isolation-of-development-from-the-live-release) keeps
  that power in an operator's session. It would also cost quota and upgrades. If the central one cannot serve us, an own
  one in a namespace for tools is the recorded fallback. It is not approved (decision 7).
- **D3, tracking by label.** The platform's Argo CD must track objects by label ([check this
  first](../deploy.md#argo-cd)): it marks each object that it applies with `app.kubernetes.io/instance`. Selectors and
  pods keep the Helm release name, so nothing that cannot change is touched.
  - The mark must never equal a Helm release name. Else Argo CD would take the Qdrant volumes for its own objects that
    the release dropped, and offer to delete them. The mark contains `_`, which no release name can.
  - What is made outside Argo CD never carries the mark: Secrets, ingest and maintenance Jobs with their volumes, the
    bastion.
  - Argo CD honours Helm's keep policy when an Application is deleted, not when a sync removes objects. So every claim
    that must stay says so in Argo CD's own terms too.
  - The Qdrant chart's ServiceMonitor stays off, because its selector would no longer match.
- **D4, no key made by the chart** (decision 4). The operator creates the Secret with the Qdrant keys before the first
  deploy, and the chart renders none. Name and content are the chart's, so every reader stays as it is, and a Vault
  could write the same Secret later. Rotating is that command and an explicit restart. Without Argo CD the chart's own
  Secret stays the default.
- **D7, no Secret in git or in Argo CD.** Operators make every Secret, and the charts name it.
- **D8, later work stays with the operator:** ingest, publication, removal of old data, snapshots, restore, copies of
  Open WebUI, provisioning. It gets on with Argo CD because its objects carry no mark and nothing syncs by itself. Such
  a task never edits an object that Argo CD manages.

### Deferred with the wider design

What was worked out in 2026-11 and is not accepted. A second development cluster and production would start here.

- **D5, ignore rules.** They stand in the Application, and each names the object, the path and who changes it. A
  difference that nobody can explain stops the pilot. The first version sets none.
- **D9, one bastion for each cluster,** in a namespace for tools that holds no deployment. Each gets the same tarball,
  and its trust anchor by another way, never from the other bastion or from GitLab. The records of both must name the
  same release and the same image digests.
- **D10, the pilot** is a fresh copy in a new namespace on a second cluster.
  - Its corpus comes as a snapshot, uploaded from the bastion through a port-forward (decision 5); a maintenance Job is
    the fallback. Data, completions and the record of the publication come back together or not at all. No restore
    across clusters has been rehearsed yet, so this would be the first.
  - It passes when Argo CD's render equals Helm's, a second sync changes nothing, the restore and an ordinary ingest
    work, and an upgrade, a rollback and a key rotation have been done.
  - Then the existing development namespace moves, in a window and with an approved issue.
  - Production is a fresh install after both have run one release cycle. It needs an answer to G1 first (decision 2).
- **D11, the order of the work:** one pull request for each piece, and a test lane with a disposable Argo CD, which
  blocks nothing until the pilot has passed (decision 6).

**Why it was withdrawn** (2026-12-12). For one deploy it needs at least four commands that write to the cluster and nine
decisions by a person, and four files that the operator edits or carries. Helm needs one, two and one; so does the first
version. And Argo CD would replace only the two Helm commands. It is looked at again when three site runs of the one
deploy path exist, the platform enforces the integrity of our sources, and the Helm path could be deleted everywhere.

## Guarantees

What a namespace in this mode can rely on.

| Guarantee | Rests on | Who can change that | Limit |
|---|---|---|---|
| G1. Argo CD applies only what the verified release holds | The bastion checks the signature; the Application names the digest | Whoever may edit Applications in the namespace | Argo CD checks no signature. An edited Application is refused by `prove.sh` and set back by the next deploy, but not prevented |
| G2. Argo CD deletes no data | The options on the kept claims; the mark that equals no release name | Admins of the namespace; the platform | Deleting the Application with its objects stops the service. Volumes and the Qdrant keys stay |
| G3. A sync never changes the Qdrant keys | No Secret in the render | A release | None known |
| G4. No Secret is in git or in an Application | Operators make them; charts only name them | Operators | None known |
| G5. Argo CD neither adopts nor removes what later work makes | No mark on those objects; nothing syncs by itself | A release | None known |
| G6. Both clusters run the same release | D9 | The connected side; the keeper of the anchor | Deferred with D9 |

**G1 is weaker than without Argo CD,** where the guard refuses unverified code before it acts. This is accepted for a
development namespace. For production it is open and needs a decision of its own: Argo CD 3.1 can enforce signatures for
sources in Git only, and this source is an OCI artifact.

## What this record changes in others

- [ADR-0009](0009-gap-fork.md#2-isolation-of-development-from-the-live-release): in a namespace of this mode the
  platform's controller also writes workloads. Its other amendments (bastion in a namespace for tools, settings by
  cluster and namespace) are deferred with D9 and D6.

## Refused

- *An Argo CD of our own:* see D1.
- *Two Applications with an order between them:* a second sync and a second wait for an order that Helm does not have.
- *Automated sync and repair:* a change would no longer follow a verified deploy, and a repair would hide who changed
  what.
- *Committed Application manifests:* a second copy of `airgap.env`, and a merge request for each deploy.
- *The signed commit in the fork as the source:* the release must be imported first, and the Qdrant chart must stand
  unpacked in the tree. It would allow enforced signatures, so it is the option to open again for production.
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

## Consequences

- Each release carries one more artifact.
- The controller, its Helm version and the project belong to the platform, which can change them without us. Argo CD
  then renders our charts with another Helm version than the one that we test.
