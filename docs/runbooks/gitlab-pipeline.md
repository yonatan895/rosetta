# The GitLab pipeline: what you see, the cause, the fix

For the person who sets up the runner in the gap, or who looks at a red pipeline. The pipeline is
[`.gitlab-ci.yml`](../../.gitlab-ci.yml). Its rules are in
[ADR-0009 §2](../adr/0009-gap-fork.md#2-isolation-of-development-from-the-live-release).

**Do not edit `.gitlab-ci.yml` to make it work.** What differs between sites is a project variable or a
runner setting, and the next import brings the file's text back.

**Read a red pipeline in this order:**

1. A job with no script line in its log never started. Look at the pod, not at the job:
   `oc get events -n <CI_NAMESPACE> --sort-by=.lastTimestamp`
2. `setup` lists everything that is missing or wrong at once, each with its fix.
3. `setup-services` shows whether Qdrant and OpenObserve start and answer.
4. Only then look at the other jobs.

## 1. What you see, cause, fix

The first group stops a job before its first line, so no check of ours can report it.

| What you see | Cause | Fix |
|---|---|---|
| The job stays "pending" or "stuck" | No runner has the tag `gate` or `wip` | Give the two runners these tags in GitLab. With one runner, set the project variable `CI_RUNNER_TAG` to its tag |
| Events: `ErrImagePull` or `ImagePullBackOff` with `unauthorized` or `authentication required` | The pull Secret is missing in the runner's **own** namespace, or is for another registry path. A Secret of another namespace does not count | Create the pull-only robot's Secret in the CI namespace (`oc get secret <PULL_SECRET> -n <CI_NAMESPACE>` must find it) and name it in `image_pull_secrets` |
| `error looking up service account ... not found` | The CI namespace was made by hand, without the account that the runner examples name in `service_account` | `oc create serviceaccount mfr-runner-job -n <CI_NAMESPACE>`. It needs no rights |
| Events: `manifest unknown` or `not found` for `qdrant-pdf-rag-devkit` | The kit image is not under `CI_APPROVED_REGISTRY` at the digest in `scripts/tools/devkit-pin.txt` | Install that kit (`scripts/devkit/install.sh`). Leave `CI_PYTHON_IMAGE` unset |
| The same for the `gitlab-runner-helper` image | **Our bundles do not bring this image.** It is GitLab's, and must have the version of the runner itself | Copy `registry.gitlab.com/gitlab-org/gitlab-runner/gitlab-runner-helper:x86_64-v<runner version>`, or the helper that came with the site's GitLab Runner Operator, into the site registry the way the site brings in GitLab. Name it in `helper_image` by digest |
| Only `setup-services` and the Qdrant jobs fail with `image pull failed` and `manifest unknown` | The service image is not under the CI path, or the registry shows another digest | On the bastion: `sh scripts/airgap/ci_service_images.sh <CI_APPROVED_REGISTRY>`. Set what it prints |
| `InvalidImageName`, or an image name that starts with `/` | `CI_APPROVED_REGISTRY` is not set, or is marked "protected" and the branch is not | Set it as a project variable without the mark: registry and path, no slash at the end |
| `The "..." image is not present on list of allowed images` (or `services`), `disallowed image` | `allowed_images` or `allowed_services` of the runner does not cover the path | Set both to `<CI_APPROVED_REGISTRY>/**/*` |
| `timed out waiting for pod to start` | The first job of a node waits for the kit image, which is large | `poll_timeout = 900` in the runner configuration |
| `exceeded quota`; exit code 137; `Evicted` | Quota, memory or local disk is too small for the pod | Change the requests and limits of the runner, or the quota |
| `Could not resolve host`, or the clone hangs | Network policy: job pods need the label `role=runner` of our example | Keep `pod_labels` as in the example |
| `x509: certificate signed by unknown authority` | GitLab uses a private certificate authority | Name its certificate in the `ca` field of the Runner resource |
| `setup`: "CI_TASK_ARCHIVE ..." or "CI_BM25_CACHE_DIR ..." | The runner's volume is missing, empty or from another release | [Section 3](#3-fill-the-runners-volume-once) |
| `setup`: ".gitlab/CODEOWNERS is missing" | A release never brings this file; the fork writes its own | `python3 -I scripts/gap_codeowners.py write --group @GROUP --approver @USER`, then commit it. After an import: `refresh` instead of `write` |
| `setup`: "shares no history with the default branch" | The release was uploaded as new files, not imported | Import with `sh scripts/gap/import_release.sh` |
| `setup`: "is not a protected tag" | The tag pattern is not protected | Settings > Repository > Protected tags, then run the pipeline again |
| `setup`: "PYTEST_ADDOPTS or PYTEST_PLUGINS is set", "CI_HELM_ARCHIVE is retired" | An old variable of the project or its group | Delete it |
| `setup-services`: "Qdrant does not answer"; in an older release `not ready within 60s` | Qdrant could not write. OpenShift runs it as a random user, and its own folder belongs to user 1000 | This release sets the paths itself: look at the container's log ([section 4](#4-read-the-log-of-a-service-container)). Older release: [section 5](#5-an-older-release) |
| "execution took longer than ... seconds" | The job reached its time limit. The four `test` jobs come closest: they need most of their 30 minutes on one CPU | The job container needs one whole CPU as request and limit. The maximum job timeout of the runner and of the project must be at least 40 minutes. If a `test` job still reaches 30 minutes, report its duration upstream |

A project variable does **not** reach a service container: setting Qdrant's paths there changes nothing.

## 2. Before the first pipeline

1. Runners: `deploy/workspace/runner-gate.example.toml` and `runner-wip.example.toml`. The pull Secret is in
   the same namespace.
2. Kit image, helper image and the two service images are under `CI_APPROVED_REGISTRY`. After `airgap:load`:
   `sh scripts/airgap/ci_service_images.sh <CI_APPROVED_REGISTRY>`
3. The volume of [section 3](#3-fill-the-runners-volume-once).
4. Project variables, not "protected": `CI_APPROVED_REGISTRY`, `CI_TASK_ARCHIVE`, `CI_BM25_CACHE_DIR`, and what the
   command of step 2 printed.
5. `.gitlab/CODEOWNERS` is committed, and the release tags are protected.
6. **Is that file enforced?** `setup` and `hygiene` prove only that it is there and current. GitLab asks the code owners
   only on a paid tier. Look at Settings > Repository > Protected branches: a switch "Code owner approval" must be there
   and on for `main`. Without it the file is only text: set "Allowed to merge" to Maintainers and "Allowed to push" to
   No one.

## 3. Fill the runner's volume once

Five jobs read the pinned Task archive (16 MB) and `sim` reads the BM25 cache (under 1 MB). Both hold no secret. The
job pods see the volume read-only. Repeat this only when `setup` says that a file is of another release. Every step can
be run again: the result is the same.

`ci.env` is the parameter file of the CI namespace. Add `RUNNER_INPUTS_STORAGE_CLASS` to it. The volume is
`ReadWriteMany` (NFS is fine). Set `RUNNER_INPUTS_ACCESS_MODE=ReadWriteOnce` only when all job pods run on one node.

**The namespace was made by hand and there is no `ci.env`?** Write one with these five lines. The filling pod needs nothing
else: it runs under the namespace's default account and gets no token.

```sh
CI_NAMESPACE=<CI_NAMESPACE>
DEVKIT_REPOSITORY=<CI_APPROVED_REGISTRY>/qdrant-pdf-rag-devkit
DEVKIT_DIGEST=<the sha256:... digest in scripts/tools/devkit-pin.txt>
PULL_SECRET=<PULL_SECRET>
RUNNER_INPUTS_STORAGE_CLASS=<storage class>
```

```sh
CI=<CI_NAMESPACE>
oc -n "$CI" delete pod mfr-runner-inputs --ignore-not-found
oc process --local -f deploy/workspace/runner-inputs.template.yaml --param-file=ci.env --ignore-unknown-parameters | oc apply -f -
oc -n "$CI" wait --for=condition=Ready pod/mfr-runner-inputs --timeout=900s

# 1. The Task archive, from the unpacked bundle.
oc -n "$CI" exec -i mfr-runner-inputs -- sh -c 'cat > /opt/mfr-inputs/task_linux_amd64.tar.gz' < task_linux_amd64.tar.gz

# 2. The BM25 cache, out of the running agent of this release. "oc cp" loses the links inside it, so a tar stream.
#    The old folder bm25 goes first: two snapshots side by side are refused.
oc -n "$NAMESPACE" exec deploy/rag-agent -c agent -- python -c 'import sys, tarfile
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as out:
    out.add("/opt/bm25", arcname="bm25")' > bm25.tar
oc -n "$CI" exec -i mfr-runner-inputs -- sh -c 'rm -rf /opt/mfr-inputs/bm25 && tar -xf - --no-same-owner --no-same-permissions -C /opt/mfr-inputs' < bm25.tar
rm bm25.tar

# 3. The pod is no longer needed; the volume stays. The isolation proof expects it gone.
oc -n "$CI" delete pod mfr-runner-inputs
```

Then set the project variables `CI_TASK_ARCHIVE=/opt/mfr-inputs/task_linux_amd64.tar.gz` and
`CI_BM25_CACHE_DIR=/opt/mfr-inputs/bm25`, and keep the `volumes.pvc` lines of the runner examples. `setup` checks both
files against the checksums of the commit.

## 4. Read the log of a service container

GitLab does not show it by default. Start the pipeline by hand (Build > Pipelines > New pipeline) with the variable
`CI_DEBUG_SERVICES` = `true`: the lines of Qdrant and OpenObserve then stand in the job log. Use it for one run only,
because a service's log can hold variables that GitLab masks elsewhere.

## 5. An older release

A release whose `.gitlab-ci.yml` has no `setup` job names the service images by a digest that the bundle does not
bring, and does not set Qdrant's paths. The paths can be repaired in the runner, under `[[runners]]`:

```toml
environment = ["QDRANT__STORAGE__STORAGE_PATH=/tmp/qdrant/storage", "QDRANT__STORAGE__SNAPSHOTS_PATH=/tmp/qdrant/snapshots", "QDRANT__STORAGE__TEMP_PATH=/tmp/qdrant/temp"]
```

Take the line out after the import of a release with `setup`. The isolation proof accepts exactly this line.

## 6. Check by hand

In the kit image, inside the checkout, with the project variables exported:

```sh
sh scripts/gitlab_setup.sh check
```

It prints the same list as the job, never a variable's value, and changes nothing.
