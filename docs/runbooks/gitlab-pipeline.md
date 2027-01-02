# The GitLab pipeline: what you see, the cause, the fix

For the person who sets up the runner in the gap, or who looks at a red pipeline ([`.gitlab-ci.yml`](../../.gitlab-ci.yml);
its rules: [ADR-0009 §2](../adr/0009-gap-fork.md#2-isolation-of-development-from-the-live-release)). **Never edit
`.gitlab-ci.yml` to make it work:** what differs between sites is a project variable or a runner setting, and the next import
brings the file's text back.

**Read a red pipeline in this order:**

1. A job with no script line in its log never started. Look at the pod:
   `oc get events -n <CI_NAMESPACE> --sort-by=.lastTimestamp`, then section 1.
2. `setup` lists everything that is missing or wrong at once, each with its fix. Do what it says.
3. `setup-services` shows whether Qdrant and OpenObserve start and answer.
4. Only then look at the other jobs.

## 1. What you see, cause, fix

These stop a job before its first line, or are not named by `setup`.

| What you see | Cause | Fix |
|---|---|---|
| The job stays "pending" or "stuck" | No runner has the tag `gate` or `wip` | Give the two runners these tags. With one runner, set the project variable `CI_RUNNER_TAG` to its tag |
| `ErrImagePull` or `ImagePullBackOff` with `unauthorized` or `authentication required` | The pull Secret is missing in the runner's **own** namespace, or is for another registry path | Create the pull-only robot's Secret in the CI namespace and name it in `image_pull_secrets` |
| `error looking up service account ... not found` | The namespace was made by hand | `oc create serviceaccount mfr-runner-job -n <CI_NAMESPACE>`. It needs no rights |
| `manifest unknown` or `not found` for `qdrant-pdf-rag-devkit` | The kit image is not under `CI_APPROVED_REGISTRY` at the digest in `scripts/tools/devkit-pin.txt` | Install that kit (`scripts/devkit/install.sh`). Leave `CI_PYTHON_IMAGE` unset |
| The same for `gitlab-runner-helper` | **Our bundles do not bring this image.** It is GitLab's and must have the runner's own version | Bring `registry.gitlab.com/gitlab-org/gitlab-runner/gitlab-runner-helper:x86_64-v<runner version>` in the way the site brings in GitLab. Name it in `helper_image` by digest |
| Only `setup-services` and the Qdrant jobs fail with `image pull failed` | The service image is not under the CI path, or has another digest there | On the bastion: `sh scripts/airgap/ci_service_images.sh <CI_APPROVED_REGISTRY>`. Set what it prints |
| `InvalidImageName`, or an image name that starts with `/` | `CI_APPROVED_REGISTRY` is not set, or is marked "protected" and the branch is not | Set it without the mark: registry and path, no slash at the end |
| `... image is not present on list of allowed images`, `disallowed image` | The runner's lists do not cover the path | Set `allowed_images` and `allowed_services` to `<CI_APPROVED_REGISTRY>/**/*` |
| `timed out waiting for pod to start` | The first job of a node waits for the large kit image | `poll_timeout = 900` in the runner configuration |
| `exceeded quota`; exit code 137; `Evicted` | Quota, memory or local disk is too small for the pod | Change the runner's requests and limits, or the quota. In `test` and `hazards` fewer [processes](#7-the-tests-take-long) need less memory |
| `Could not resolve host`, or the clone hangs | Network policy: job pods need the label `role=runner` | Keep `pod_labels` as in the example |
| `x509: certificate signed by unknown authority` | GitLab uses a private certificate authority | Name its certificate in the `ca` field of the Runner resource |
| `setup-services`: "Qdrant does not answer"; in an older release `not ready within 60s` | Qdrant could not write | [Its log](#4-read-the-log-of-a-service-container). Older release: [section 5](#5-an-older-release) |
| "execution took longer than ... seconds" | The job reached its time limit. The four `test` jobs come closest, with 30 minutes | Give the job container [more CPU](#7-the-tests-take-long), one whole CPU at least, and allow jobs at least 40 minutes in the runner and the project. If it still happens, report the duration upstream |

A project variable does **not** reach a service container: setting Qdrant's paths there changes nothing.

## 2. Before the first pipeline

1. Runners from `deploy/workspace/runner-gate.example.toml` and `runner-wip.example.toml`, with the pull Secret in the same
   namespace.
2. The kit image, the helper image and the two service images are under `CI_APPROVED_REGISTRY`. For the last two, after
   `airgap:load`: `sh scripts/airgap/ci_service_images.sh <CI_APPROVED_REGISTRY>`
3. The volume of [section 3](#3-fill-the-runners-volume-once).
4. Project variables, not "protected": `CI_APPROVED_REGISTRY`, `CI_TASK_ARCHIVE`, `CI_BM25_CACHE_DIR`, and what the command of
   step 2 printed.
5. `.gitlab/CODEOWNERS` is committed, and the release tags are protected.
6. **Is that file enforced?** GitLab asks the code owners only on a paid tier, and no job can see that. In Settings >
   Repository > Protected branches a switch "Code owner approval" must be on for `main`. Without it the file is only text: set
   "Allowed to merge" to Maintainers and "Allowed to push" to No one.

## 3. Fill the runner's volume once

Jobs read the pinned Task archive and the BM25 cache from this volume, read-only; neither holds a secret. Repeat it only when
`setup` says that a file is of another release. Every step can be run again.

`ci.env` is the parameter file of the CI namespace; add `RUNNER_INPUTS_STORAGE_CLASS` to it. The volume is `ReadWriteMany`
(NFS is fine). Set `RUNNER_INPUTS_ACCESS_MODE=ReadWriteOnce` only when all job pods run on one node. If the namespace was made
by hand and there is no `ci.env`, these five lines are enough:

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
`CI_BM25_CACHE_DIR=/opt/mfr-inputs/bm25`, and keep the `volumes.pvc` lines of the runner examples. `setup` checks both files
against the checksums of the commit.

## 4. Read the log of a service container

GitLab does not show it by default. Start the pipeline by hand (Build > Pipelines > New pipeline) with the variable
`CI_DEBUG_SERVICES` = `true`: the lines of Qdrant and OpenObserve then stand in the job log. Use it for one run only, because
that log can hold variables that GitLab masks elsewhere.

## 5. An older release

A release whose `.gitlab-ci.yml` has no `setup` job names service images that the bundle does not bring, and does not set
Qdrant's paths. Set the paths in the runner, under `[[runners]]`, and take the line out after the import of a release with
`setup`. The isolation proof accepts exactly this line:

```toml
environment = ["QDRANT__STORAGE__STORAGE_PATH=/tmp/qdrant/storage", "QDRANT__STORAGE__SNAPSHOTS_PATH=/tmp/qdrant/snapshots", "QDRANT__STORAGE__TEMP_PATH=/tmp/qdrant/temp"]
```

## 6. Check by hand

In the kit image, inside the checkout, with the project variables exported: `sh scripts/gitlab_setup.sh check`. It prints the
same list as the job, never a variable's value, and changes nothing.

## 7. The tests take long

**Queue or run?** The page of a job shows both on the right: "Queued" is the wait for a free runner, "Duration" the run.

- Long in the queue: the runner has too few slots for the jobs. A runner with one slot runs the jobs of a pipeline one after
  the other, so a pipeline takes the sum of their durations.
- Long in the run: the job has too little CPU. A `test` job names its number of test processes in the line
  `unit shard ...`. The logs of the tests follow only when all its processes have ended.

**How many processes.** Without a setting a `test` job runs one process for each whole CPU of its limit (`cpu_limit` in the
runner), at most four, and no more than one for each GiB of its memory limit after the first. `hazards` plants as many
faults at a time. So first give the jobs CPU. The project variable `CI_TEST_PROCESSES` (1 to 8) sets the number by hand: for a runner without a
CPU limit, where it is 1, or to lower it after exit code 137. More processes than CPUs save nothing.

One `test` job in the kit image, with a memory limit of 5 GiB and about 1.8 GB of disk (the third job takes about a minute more):

| CPU limit | Processes | Duration | Memory in use | With the page cache |
|---|---|---|---|---|
| 1 | 1 | 7 to 9 minutes | 1.0 GiB | 2.8 GiB |
| 1 | 2 | 9 minutes | 1.5 GiB | 3.4 GiB |
| 2 | 2 | 4 to 5 minutes | 1.5 to 2.0 GiB | 3.4 GiB |
| 4 | 4 | 3 minutes | 2.5 to 3.1 GiB | 4.7 GiB |

The page cache is no need: the system takes it back before it ends a process. `hazards` takes 133, 81 and 52 seconds with
1, 2 and 4 CPUs, and at most 1 GiB.
