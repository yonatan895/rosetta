# Repository Task runner

How to call the repository's commands, what must be prepared first, and what each input means. What a change must verify:
[live-stack](live-stack.md#verification-minimums).

<a id="scope"></a>
## Scope and entry point

All commands start with one script, from any folder:

```sh
sh scripts/tools/run-task.sh --list
sh scripts/tools/run-task.sh qa:unit --summary
sh scripts/tools/run-task.sh qa:unit -- tests/test_agent_context.py -q
```

- **`--list`** shows every task, **`<task> --summary`** says what it needs and does. Neither installs, starts or reads
  anything private.
- **After `--`** come arguments for the program behind the task. They pass through a shell: never put text from others there.
- **Allowed runner options:** `--list`, `--list-all`, `--json`, `--no-status`, `--nested`, `--summary`, `--help`, `--version`,
  `--exit-code`, `--dry`, `--silent`, `--color=true|false`. Others, `TASK_...=` arguments and a `.taskrc.yml` of your own are
  refused, because they could change what a task does; the message names the fix.
- **`--dry` only prints the commands.** It proves nothing.
- **Exit codes:** a failed task is not 0. With `--exit-code` you get the program's own code, as `dev:doctor`'s 0, 1 or 2.

<a id="installation"></a>
## Installation

Linux or WSL2 on x86_64 only. Every download is fixed by hash, nothing needs `sudo`, and all of it lands in the checkout.
Checks never install: when something is missing, they name the command.

| Needed | With internet | In the gap |
|---|---|---|
| Task | `sh scripts/tools/install-task.sh` | `bootstrap.sh` installs it, or `sh scripts/tools/install-task.sh --archive /absolute/path/task_linux_amd64.tar.gz` |
| Helm, for the chart tests | `sh scripts/tools/install-helm.sh` | `sh scripts/tools/install-helm.sh --archive /approved/tools/helm-v4.3.0-linux-amd64.tar.gz` |
| Python 3.14 with the dev packages | `sh scripts/tools/run-task.sh dev:setup` | the dev kit ([dependencies](dependencies.md)) |
| BM25 files, for `sim` | `sh scripts/tools/run-task.sh artifacts:bm25` | copied in; name the folder in `SIM_BM25_CACHE_DIR`, in GitLab in `CI_BM25_CACHE_DIR` |
| Qdrant's image, for `sim`, `load` and `ha` | `sh scripts/tools/run-task.sh artifacts:qdrant` | the site's registry, at the same digest |

Check what is ready with `sh scripts/tools/run-task.sh dev:doctor`; `PROFILE=sim`, `load`, `ha` or `deploy` asks for more. It
proves that the tools are there, not that the application works.

**In the gap's development pod** the dev kit image holds Python, Task, Helm and `oc`. Link them into the checkout. The archive
is for the tests that read it:

```sh
sh scripts/devkit/link-tools.sh --task-archive <the bundle's task_linux_amd64.tar.gz>
```

**In a new worktree** link the main checkout's `.tools` and set `SIM_BM25_CACHE_DIR`, since `bundles/` is not in Git. Then
either run `dev:setup` there, or use the main environment with this worktree's code first:

```sh
PYTHONPATH=<worktree>/src sh scripts/tools/run-task.sh qa:local -- \
  --python <main>/.venv/bin/python --pass-env PYTHONPATH -- tests/...
```

`sh scripts/tools/check-worktree-qa.sh` tries both ways. `qa:local` keeps its evidence outside the worktree ([local
verification](testing.md#local-verification)).

**Set `ORT_DISABLE_TELEMETRY=1`** in a shell that runs Python code of your own with `fastembed` or `qdrant_client`:
onnxruntime otherwise sends usage events that hold local paths. The repository's own programs and pytest set it.

<a id="gap-ci-status"></a>
### CI status in the gap

After a push in the gap, wait for GitLab's answer:

```sh
export MFR_GITLAB_URL=https://<gitlab host> MFR_GITLAB_PROJECT=<group>/<name>
python3 scripts/gap/ci_status.py --wait
```

It reads a `read_api` token from `/etc/mfr/dev-gitlab/token` (Secret `mfr-dev-gitlab`), prints each job and the names of
failed tests, and never a log. `--json` prints one object. While a merge request is open for the commit, only its own pipeline
counts.

| Exit code | Meaning |
|---|---|
| 0 | every required lane ran and passed |
| 1 | a job failed |
| 2 | no pipeline yet, or still running after `--timeout` (3600 seconds) |
| 3 | wrong use, network or login |
| 4 | `PASSED-UNVERIFIED`: all that ran passed, but a needed lane has no GitLab job, so this pipeline does not prove it |

<a id="inputs"></a>
## Inputs

Write `NAME=value` after the task. It wins over the same variable in the shell. An empty value
means the default, except for `PY`, `PROFILE` and `EMBED_MODE`: there it fails.

| Input | For | Meaning |
|---|---|---|
| `PY` | `qa:`, `dev:` and others | The Python interpreter; usually `python3` |
| `PROFILE` | `dev:doctor` | `unit` (default), `sim`, `load`, `ha`, `deploy` |
| `EMBED_MODE`, `VENUE` | `eval:` | `hash` and `dev` by default, for development only; a real result needs `vllm` ([evaluation](eval.md)) |
| `AGENT_URL` | `eval:answers` | An agent that runs already; without it the agent runs inside the test |
| `WHEELHOUSE` | `qa:deps` | The folder with the wheels to check ([dependencies](dependencies.md#offline-candidate-lock-check-required-before-approval)) |
| `SERVED_NAME` | `local:llm`, `local:embed`, `local:rerank` | The model's name for the gateway. Needed when `MODEL` is a folder |
| `CONTAINER_NAME` | the same | A name for the container. A name in use stops the start and replaces nothing |
| `OUT` | `qa:hazards` | A new folder for the evidence of [this check](testing.md#critical-historical-hazard-sensitivity) |
| Settings of a site | `airgap:` | Better in `airgap.env`. A setting that a task does not take is refused, never dropped ([precedence](deploy.md#2-environment-precedence)) |
| Keys and passwords | all | In the environment only, never as `NAME=value` |

`local:check` asks a running agent real questions and reads their traces. It fails when an answer has no source or a stream is
cut. The login of OpenObserve comes from `TRACE_QUERY_USER` and `TRACE_QUERY_PASSWORD`:

```sh
sh scripts/tools/run-task.sh local:check -- --agent URL --trace-url URL \
  --query '...' --followup '...' --report /private/new-report.json
```

<a id="safety"></a>
## Safety boundaries

- **A check never changes the environment.** `qa:deps` installs into a folder that it deletes again.
- **`airgap:dryrun`** renders and checks everything with invented site values and touches no cluster. It does not accept a
  release.
- **`dev:clean`** deletes `.venv`, the caches, `bundles`, `output/` and what is in `dist/` except `*.tar*`. It leaves
  `.tools/` and everything outside the checkout.
- **Two setups or builds at once** must not share a folder.
- **Images are built with internet only,** never in the gap: `artifacts:image ROLE=agent IMAGE_NAME=... IMAGE_TAG=...`, or
  `ROLE=ingest`, from the prepared folder `BUNDLE_DIR`.

<a id="freshness"></a>
## Prepared files

`artifacts:wheelhouse` and `artifacts:bm25` check every byte against the pins each time, download only what is missing or
wrong, and replace the old files after the new ones passed. A failed download keeps the old files. Stop programs that read the
folder first: the files are replaced one by one. After an interruption run the same task again. A folder with files of another
kind is refused; choose a new one.
