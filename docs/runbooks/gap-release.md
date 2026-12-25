# Gap release runbook (ADR-0009 §5)

How a commit on the protected `main` of the site's fork becomes a signed release that the installed release has checked before
anyone deploys it. Nothing is built inside the gap: a gap release is the base upstream release with your changed files put in.
[The decisions behind it](../adr/0009-gap-fork.md#5-gap-releases); [the record you fill in](../gap-release-record.md).

| Step | Where | It is done when |
|---|---|---|
| 1 Authorise | GitLab | the protected tag `gap-release-<n>` exists |
| 2 Pack | bastion, logged out | `PACKED <sha> <identity>` |
| 3 Sign | outside the bastion | `SHA256SUMS.sig` exists |
| 4 Assemble | bastion | the tarball and its `.sha256` exist |
| 5 Verify | bastion | `VERIFIED <sha> <identity>` |
| 6 Record | merge request | the record is on `main`, still `BLOCKED` |
| 7 Rehearse | rehearsal namespace | the go-live checks pass there |
| 8 Promote | live namespace | the go-live checks pass there |
| 9 Roll back | the earlier workspace | the earlier release serves |
| 10 Retire a workspace | its own directory | `dist/gap-promotion.txt` is gone |

## What a gap release can carry

- **Yes:** the site's own files (`gap/`, `.gitlab/`), `charts/rosetta/`, `deploy/`, the tasks, `.gitlab-ci.yml`,
  `airgap.env.example`, documents, tests, evals and the agents' files, and code under `src/` and `scripts/` ([layer
  replacement](#layer-replacement)).
- **No, report it upstream:** lock files, pins, Containerfiles, licence inputs, the definitions of the reference documents, a
  chart inside the chart (`charts/`, `Chart.lock`), and Open WebUI's `docs_pipe.py` and `rating_action.py`. They would bring
  in software without a record of its origin and licence, or are not shown to be safe here.
- **Look yourself** at a changed `dependencies:` in `Chart.yaml`: the list checks paths, not contents.

`sh scripts/gap/release.sh classify --repo <GitLab URL> --tag gap-release-<n> --base-sha <base sha>` shows the verdict for
each changed path ([the list](../../scripts/gap/allowlist.py)).

## Layer replacement

When a file under `src/` or `scripts/` changed, pack replaces that one layer in both app images; every other byte stays the
base release's. It first rebuilds the base's own layer and compares. If that fails, the tool no longer matches how the images
are built: nothing is packed, and the change goes upstream. Each refusal is one `STOP:` line
([`image_layers.py`](../../scripts/gap/image_layers.py)).

After the load the registry shows another manifest digest for a replaced image than `MANIFEST.txt` does, because the push
compresses the layer. That is no fault: the deploy checks the digest of the configuration, which stays the same.

## Before the first release

- **Every command runs from the workspace of the installed release**, so a change of these tools works only one release later.
- **The base bundle is still there**, tarball and `.sha256`. It is the upstream release of the fork's last import: the newest
  `Upstream-Release:` line in the history of `main`.
- **A read-only GitLab login** reaches the bastion through git's own credential store in the session directory, which is only
  in memory. Never put it into the URL.
- **The anchors are set in the shell.** `release.sh` does not read them from `airgap.env`:

  ```sh
  export SNEAKERNET_TRUSTED_PUB=/work/anchors/upstream.pub
  export SNEAKERNET_GAP_TRUSTED_PUB=/work/anchors/gap.pub
  export TMPDIR=/work/tmp   # bundles unpack to GBs; the pod's /tmp is small
  ```

## Key ceremony (once; again on rotation)

The gap maintainer makes the signing key. The bastion never holds a private key, a passphrase or a login that can sign,
because every admin of the namespace can reach into it.

**With Vault (preferred).**

1. Create a transit key `rsa-3072` that cannot be exported. Only the named key holders may call `<mount>/sign/<key>`.
2. On the maintainer's workstation read the public key. It prints `PUBKEY v<n> <sha256>`, the key's version and fingerprint:

  ```sh
  VAULT_ADDR=https://vault.site.example VAULT_TOKEN=... \
    python3 -I sign_vault.py vault-pubkey --key-name <key> --out gap.pub
  ```

3. Test the key from where signing will run, with a fixed test message:

  ```sh
  VAULT_ADDR=https://vault.site.example VAULT_TOKEN=... \
    python3 -I sign_vault.py vault-probe --key-name <key> --receipt vault-probe.jsonl
  ```

   Exit 0 means that no check failed, 1 that one did, 2 a wrong setting, 3 an unexpected stop. The receipt holds no address,
   key name or token. Its `fingerprint_sha256` must be the one of step 2, and no line may say `inconclusive`: a login that may
   only sign gets that, so use the one that read the public key.
4. Add Vault's address to the site values of the [isolation proof](../deploy.md#workspace-isolation-proof) (`VAULT_CIDRS`,
   `VAULT_PORT`). The proof then requires that no workspace pod, the bastion included, can reach it. Leave the line out only
   when there is no Vault.

**Without Vault.** Anyone who can `exec` into the signing pod while it runs can take the key and the passphrase, and every
namespace admin can: that is why Vault is preferred. Start the [signing pod](../../deploy/workspace/sign.template.yaml), which can reach nothing and holds no Secret:

```sh
sh scripts/gap/release.sh render-role --template sign --param-file <file> | oc apply -f -
```

Make the key in it, keep only the encrypted file in the site's secret store and the passphrase with the key holder, and delete
the pod:

  ```sh
  openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -aes-256-cbc -out gap-release.key.enc
  openssl pkey -in gap-release.key.enc -pubout -out gap.pub
  ```

**Either way:** install `gap.pub` as `/work/anchors/gap.pub`, never over an existing file. Record its fingerprint in
`gap/records/` with a merge request that the named approver approves. Carry the fingerprint outside the bastion too, because
an upstream release has no `gap/` to read it from.

## Release steps

Each release has its own directory, `/work/gap-release/<tag>/`. A command writes a file once, or stops with one `STOP:` line:
fix the cause and run the same command again.

1. **Authorise.** The approver approves a GitLab issue that names the full commit. The gap maintainer puts the protected
   annotated tag `gap-release-<n>` on it. The commit must be a merge commit in the first-parent history of `main`, and the
   tag's message must have exactly one line `Gap-Release: GL#<issue>`. Never move a wrong tag: leave it and take the next
   number.
2. **Pack,** in the bastion, without a login to the cluster or the registry: run `mfr-session-logout` first.

   ```sh
   sh scripts/gap/release.sh pack --tag gap-release-<n> --remote <read-only GitLab URL> \
     --base-bundle /work/<base>/qdrant-pdf-rag-<base sha>.tar \
     --work-dir /work/gap-release/gap-release-<n>
   ```

   It checks the base bundle, the tag, the changed paths and the list of patches in `gap/patches.md`, then writes `out/` with
   `SHA256SUMS` and prints both key fingerprints and `PACKED <sha> <identity>`. Compare the fingerprints with the recorded
   ones. The identity is the sha256 of `SHA256SUMS`. This takes [about half a
   minute](../records/2026-12-02-operations-observations.md#cost-of-packing-a-gap-release).
3. **Sign,** outside the bastion. Copy `SHA256SUMS` out, compute its sha256 yourself, and compare it with the printed identity
   and the commit with the issue: this look is the authorisation. Take `scripts/gap/sign_vault.py` from the installed
   workspace. With Vault, on the workstation:

     ```sh
     VAULT_ADDR=https://vault.site.example VAULT_TOKEN=... \
       python3 -I sign_vault.py vault-sign --key-name <key> --sums SHA256SUMS \
       --expected-identity <identity> --verify-pub gap.pub --out SHA256SUMS.sig
     ```

   - *When the workstation cannot reach Vault:* use a pod that reaches only Vault and DNS
     ([template](../../deploy/workspace/sign-vault.template.yaml)), started with
     `sh scripts/gap/release.sh render-role --template sign-vault --param-file <file> | oc apply -f -`. Pipe the maintainer's
     token in for the one call, then delete the pod.
   - *Without Vault:* pipe `SHA256SUMS`, the encrypted key and `sign_vault.py` into the signing pod. Run this with
     `oc exec -it`, since it asks for the passphrase, pipe the signature out and delete the pod:

     ```sh
     python3 -I sign_vault.py key-sign --sums SHA256SUMS --key gap-release.key.enc \
       --expected-identity <identity> --verify-pub gap.pub --out SHA256SUMS.sig
     ```

   Copy `SHA256SUMS.sig` into `/work/gap-release/<tag>/`.
4. **Assemble,** in the bastion. From here on another `SHA256SUMS` for this tag is refused:

   ```sh
   sh scripts/gap/release.sh assemble --work-dir /work/gap-release/gap-release-<n> \
     --signature /work/gap-release/gap-release-<n>/SHA256SUMS.sig
   ```

5. **Verify,** in any bastion session. It only reads:

   ```sh
   sh scripts/gap/release.sh verify --bundle /work/gap-release/gap-release-<n>/qdrant-pdf-rag-<sha>.tar \
     --base-bundle /work/<base>/qdrant-pdf-rag-<base sha>.tar --scratch-dir /work/tmp \
     [--remote <read-only GitLab URL>]
   ```

   It checks the installed release, the signature, the code, the base bundle, the changed paths and every file of the bundle.
   It prints the paths that belong to upstream and are changed, and `VERIFIED <sha> <identity>`. With `--remote` the tag must
   still name this commit.
6. **Record.** Copy the [template](../gap-release-record.md) to `gap/records/YYYY-MM-DD-gap-release-<n>.md`, fill it from
   `request.txt` and the output so far, and merge it with the named approver's approval. It starts as
   `Promotion decision: BLOCKED`.
7. **Rehearse,** in a namespace kept for this, never in the live one. Make a new workspace from the signed bundle with
   [`bootstrap.sh`](../install_and_ops.md#42-transfer--automated-bootstrap) and both anchors. Put its own `NAMESPACE` and
   `INTERNAL_REGISTRY` into its `airgap.env`, not into the shell. Log in to the rehearsal cluster. From the installed
   workspace, in this shell, close the namespace's outgoing traffic
   ([template](../../deploy/workspace/rehearsal-egress.template.yaml)) and check that nothing points at the live site:

   ```sh
   sh scripts/gap/release.sh render-role --template rehearsal-egress --param-file <file> | oc apply -f -
   sh scripts/gap/release.sh rehearse-check --rehearsal-workspace <rehearsal workspace> \
     --rehearsal-namespace <ns> --prod-namespace <live ns> \
     --rehearsal-registry <rehearsal INTERNAL_REGISTRY> --prod-registry <live INTERNAL_REGISTRY> \
     --kube-context <the rehearsal cluster's context name> \
     --candidate-manifest <bundle>/MANIFEST.txt --installed-manifest dist/MANIFEST.txt
   ```

   A `STOP: rehearsal refused:` line, here or later, names what points at the live site. Put it right in the rehearsal
   workspace's `airgap.env` or in the shell, never by declaring a promotion. Only this check proves that the namespace is
   empty at the start.

   Then declare the rehearsal in the same shell, never in `airgap.env`, and run the pipeline from the rehearsal workspace:

   ```sh
   export GAP_REHEARSAL_INSTALLED_WORKSPACE=<installed workspace>
   export GAP_REHEARSAL_KUBE_CONTEXT=<the rehearsal cluster's context name>
   sh scripts/tools/run-task.sh airgap:pipeline
   ```

   Every stage that writes refuses a gap release without a declaration, and compares the namespace, the registry and the login
   again. After the [go-live checks](../install_and_ops.md#site-openshift-acceptance) uninstall both Helm releases, delete the
   namespace's volumes and Jobs, and confirm that it is empty.
8. **Promote** only when every required row of the record is `PASS` or `INHERITED` and the approver has signed. Make a new
   workspace for the live namespace from the same signed files, and declare the identity that the record names:

   ```sh
   GAP_PROMOTE_IDENTITY=<record's release identity> sh scripts/tools/run-task.sh airgap:pipeline
   ```

   A deploy that finished its rollout writes `dist/gap-promotion.txt`; from then on the stages of this workspace need no
   declaration. A failed or dry-run deploy writes nothing. Keep the previous release's workspace and bundle, and the base
   bundle, until the go-live checks pass.
   - *The file holds* only for this bundle, this path, this `NAMESPACE` and this `INTERNAL_REGISTRY`. When
     `dist/gap-promotion.txt` "does not hold here", the message names what differs: put that right, or run the promotion's
     deploy with `GAP_PROMOTE_IDENTITY` again.
   - *Never write it by hand, and never copy a promoted workspace.* It lets everyone with this workspace deploy again. That is
     acceptable only while nobody can write to `/work` who may not change the live namespace. If that changes, ask for a new
     decision before the next gap release.
9. **Roll back** to the previous signed release from its own workspace and bundle. When that is a gap release too, its own
   `dist/gap-promotion.txt` allows it; if that no longer holds, declare its identity as in step 8.
10. **Retire a gap workspace** that was given up or replaced and will not be used to go back: run
    `rm -f dist/gap-promotion.txt` in it, and confirm with `ls dist/gap-promotion.txt` that the file is gone. The workspace
    that you keep for going back keeps its file.

## Kind rehearsal lane and factory differential

The lane `kind-gap-rehearsal` of [`e2e.yml`](../../.github/workflows/e2e.yml) runs these steps every night on a throwaway
cluster ([script](../../scripts/ci/gap_rehearsal.sh)). It changes one line of `src/`, packs, signs, verifies, rehearses in a
second namespace, promotes, goes back to the base release and deploys the gap release again. After each step it checks which
image the pods run and what they answer. It also builds the same commit in the ordinary way and compares every file of the
images with those that pack made.

- **Before a gap release that replaces a layer is promoted, this lane must be green on the base commit**, the upstream release
  that it is built on. A green run on another commit does not count, and the gap commit itself never reaches GitHub.
- **Read the job, not the workflow:** the workflow stays green when this job fails. The proof is the job's own success with
  its `gap rehearsal proved:` lines, also in `proved.txt` of its evidence.
- **It does not show** Vault signing, the bastion's separate sessions, a changed `scripts/` layer, the ingest image at work,
  an ingest or the go-live checks in the rehearsal namespace, a way back over changed data or a changed Open WebUI database, a
  way back to a gap release, the feedback service, the z/OS bridge and the gateways, and whatever OpenShift and the site's
  registry add.

## Not yet in the pipeline

These are still done by hand: the table of checks in the record; the check of the first upstream import after a gap release,
which is only recorded; and the statement that a promoted bundle was rehearsed, for which the record is the only evidence.
