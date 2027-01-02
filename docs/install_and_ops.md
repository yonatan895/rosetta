# Rosetta: Installation, Deployment & Operations Guide

This guide is for the person who installs Rosetta, runs it and upgrades it, also at a site without internet. What a single
setting does is in [deploy.md](deploy.md).

| You want to | Go to |
|---|---|
| install Rosetta at a site | [chapter 4](#4-standard-deployment-architecture-air-gap-production--local-cluster-testing), from top to bottom |
| upgrade, or go back to the release before | [upgrade and recovery runbook](#upgrade-and-recovery-runbook) |
| add, change or remove documents | [adding documents](#adding-documents), [retire and delete](#retire-and-delete) |
| find out why it does not answer | [health](#51-health-check-api), [troubleshooting](#53-common-troubleshooting-scenarios) |
| run it on your own machine | [chapter 3](#3-local-development--simulation-workflow) |

## 1. System Overview & Boundaries

Rosetta answers questions about mainframe manuals and shows the passages it used. These are its parts, by the names that
`oc get pods` shows:

| Part | What it does |
|---|---|
| `ingest` (a Job) | Reads the documents from a read-only volume into Qdrant, then ends |
| `qdrant-0` to `qdrant-2` | Hold the index: three copies, on block storage |
| `rag-agent` (three pods) | Searches the index, asks the models and answers. It needs no GPU |
| `rag-openwebui` | The web page that people use |
| `openobserve`, `otelcol` | Traces and metrics |

- **A site builds nothing.** The connected `main` branch builds the images, tagged with the full commit SHA; the site loads
  them from a signed bundle.
- **Qdrant's volumes are block storage, never NFS**, because its files need the guarantees of a local disk.
- **The platform team runs the model servers and their gateway.** Rosetta only calls them.

## 2. Prerequisites

What must be there before you start.

### Local Development

Linux or WSL2, CPython 3.14 with the GIL (not `3.14t`), Docker or Podman, `git`, `curl`, `tar` and `sha256sum`.

### Disconnected / Air-Gapped Bastion

The easiest bastion is the `mfr-bastion` pod of the [dev kit](runbooks/devkit-windows.md), which has all of this at the right
versions. Another host needs:

| Tool | Know this |
|---|---|
| `oc` 4.12 or later, or `kubectl` | Its account manages workloads in the namespace under `restricted-v2` |
| Helm 4.3.0 | The charts are files of the bundle: never run `helm repo add` at a site |
| `python3` with PyYAML | Load, deploy and every stage that reads a [models](deploy.md#models-file) or [limits](deploy.md#limits-file) file need it. Install it for the whole host: a per-user install does not count |
| `skopeo` | It unpacks images in `/var/tmp`. If that is small or not writable, give it [another folder](deploy.md#bundle-image-format) |
| `git`, a POSIX shell, `tar`, `sha256sum`, `openssl` | For `bootstrap.sh`, which brings the Task runner itself |

## 3. Local Development & Simulation Workflow

This chapter runs Rosetta on your own machine, for development. Tasks start with `sh scripts/tools/run-task.sh <task>`;
`--list` shows them all. A release is accepted with [a guide of its own](release-verification.md).

### 3.1 Setup Environment

```bash
# 1. Clone repository
git clone https://github.com/yonatan895/rosetta.git
cd rosetta

# 2. Install the pinned host runner (connected host only)
sh scripts/tools/install-task.sh

# 3. Bootstrap virtual environment and install locked dependencies
sh scripts/tools/run-task.sh dev:setup PY=python3.14

# 4. Download and cache BM25 model weights locally (first run downloads
# Qdrant/bm25 via FastEmbed — needs HuggingFace reachability; afterwards the
# weights live in bundles/bm25-weights and are baked into images)
sh scripts/tools/run-task.sh artifacts:bm25
```

The first runs download much more: the Qdrant image, and about 29 GB for the model server. Google's Gemma models need their
approval on Hugging Face before a token works.

### 3.2 Code Quality & Unit Tests

`qa:check` runs Ruff, mypy and the unit tests and stops at the first failure. `qa:lint`, `qa:typecheck` and `qa:unit` run one
of them; name files after `--`, for example `qa:unit -- tests/test_agent_context.py -q`. Which checks a change needs is in
[live-stack.md](live-stack.md#verification-minimums).

### 3.3 Integration Simulation Tier

`qa:sim` makes documents, reads them into a Qdrant container and asks the agent, with a stand-in for the model. `qa:load` does
the same with many requests at once. `local:qdrant:up` starts a Qdrant on port 6333 that stays, until `local:qdrant:down`.

### 3.4 Retrieval Evaluation Gates & Quality Tiers

`eval:gate-l1` is the check of search that every pull request must pass. The other measurements, what each needs and what its
numbers mean are in [eval.md](eval.md). `eval:baseline` and `eval:bench-baseline` record a new baseline: only in a pull
request of its own.

### 3.5 Ask from the terminal

`local:ask` answers with a model, `local:query` only shows what the search finds. Without settings they use the Qdrant at
`http://localhost:6333`, the collection `mainframe_manuals`, a stand-in for the embeddings (`EMBED_MODE=hash`) and a local
model that they find by themselves. Your own settings win.

```bash
# 1. Interactive conversational Q&A assistant (Reasoning LLM + Qdrant retrieval)
sh scripts/tools/run-task.sh local:ask

# 2. Ask a single question directly on the command line
sh scripts/tools/run-task.sh local:ask QUERY="What is message ICH408I?"

# 3. Query a specific collection
sh scripts/tools/run-task.sh local:ask QUERY="What is message IEA500I?" COLLECTION=local_vllm_test_corpus

# 4. Launch pure retrieval debugger REPL (inspect rank scores and chunk payloads without calling LLM)
sh scripts/tools/run-task.sh local:query

# 5. Inspect a single query in pure search mode
sh scripts/tools/run-task.sh local:query QUERY="IEA500I" COLLECTION=local_vllm_test_corpus

# 6. Export query results to self-contained HTML or JSON
PYTHONPATH=. .venv/bin/python scripts/query_demo.py --answer --query "IEA500I" --format html --out bundles/answer-IEA500I.html
PYTHONPATH=. .venv/bin/python scripts/query_demo.py --answer --query "IEA500I" --format json --out bundles/answer-IEA500I.json
```

`:mode` switches between search and answer while it runs.

### 3.6 Local vLLM Inference & GPU Acceleration (RTX 5060 / 8GB VRAM)

One 8 GB graphics card holds a reasoning and an embedding model, each in its own container.
[`scripts/run_local_vllm.sh`](../scripts/run_local_vllm.sh) starts them, and each command keeps its terminal. The sizes come
from the profiles in `rosetta.serve`, which are checked before the start; `GPU_MEM`, `MAX_LEN` and `SEQS` override them.

**The reasoning model, port 8000:**

```bash
# Offline weights directory (recommended):
MODEL=/path/to/models/gemma-4-E4B-it-qat-mobile-ct sh scripts/tools/run-task.sh local:llm

# Or via HuggingFace Hub:
HF_TOKEN="<your-token>" MODEL=google/gemma-4-E4B-it-qat-mobile-ct sh scripts/tools/run-task.sh local:llm
```

**The embedding model, port 8001:**

```bash
# Offline weights directory (recommended):
MODEL=/path/to/models/Qwen3-Embedding-0.6B sh scripts/tools/run-task.sh local:embed

# Or via HuggingFace Hub:
MODEL=Qwen/Qwen3-Embedding-0.6B sh scripts/tools/run-task.sh local:embed
```

| You want | Set for every command | Start in this order |
|---|---|---|
| Good answers | nothing (`LOCAL_RT_8GB`) | `local:llm`, `local:embed`. There is no room for a third model |
| All three kinds of model | `BUDGET_PROFILE=TRIPLE_8GB` | `local:llm` with `MODEL=Qwen/Qwen2.5-0.5B-Instruct SEQS=1`, `local:embed`, `local:rerank` (port 8002). The answers are poor: only for testing the wiring |
| Search with reranking, no answers | `BUDGET_PROFILE=RANK_EMBED_8GB` | `local:embed`, `local:rerank` |

- **Whoever uses the reranker** also needs
  `RERANK_ENABLED=true RERANK_BASE_URL=http://127.0.0.1:4000/v1 RERANK_MODEL=BAAI/bge-reranker-v2-m3`. With `EMBED_MODE=hash`
  the model is never asked.
- **The launcher refuses (exit 75)** when the host has less free memory than the container's fixed cap (`HOST_MEM_MB`) plus
  `HOST_MEM_HEADROOM_MB` (2048), or is already under heavy memory or disk load. `FORCE_START=1` skips that check, never the
  cap.
- **For one reasoning model alone** use `GPU_MEM=0.85`.

### 3.7 The whole stack on one machine

`local:stack` starts the parts of a site on one machine, with the real gateway in front of your local models. It reports up
only after a search, a chat and a trace have worked. Docker, `.venv` and the two model servers of
[§3.6](#36-local-vllm-inference--gpu-acceleration-rtx-5060--8gb-vram) must be there first.

```bash
# Full stack: Qdrant -> OpenObserve -> gateway -> probe -> (optional ingest) -> agent -> smoke -> trace check
RERANK_ENABLED=false sh scripts/tools/run-task.sh local:stack
RERANK_ENABLED=false CORPUS_DIR=output/demo-pdfs sh scripts/tools/run-task.sh local:stack     # also ingest through the gateway
LOCAL_STACK_DRYRUN=1 sh scripts/tools/run-task.sh local:stack            # ordered plan only; no docker/network
```

- **Ctrl-C** stops the agent, the gateway and OpenObserve. Qdrant stays until `local:qdrant:down`.
- **Ports:** agent 8080 (`LOCAL_AGENT_PORT`), gateway 4000 (`GATEWAY_PORT`), OpenObserve 5080 (`O2_PORT`), Qdrant 6333.
- **Keys** are written to a file of mode 600 outside the repository (`GATEWAY_ENV_FILE`, by default
  `/tmp/local-stack-gateway-<port>.env`). Never commit it.
- **Single parts:** `local:openobserve:up`, `local:gateway:up`, each with its `:down`, and `local:agent`. Export the keys that
  the gateway prints, then test it with `scripts/probe_gateway.py --require-reasoning --stream`. `GATEWAY_RESET_KEYS=1` makes
  new keys. A 404 for `/tokenize` is normal behind the gateway.

### 3.8 Local End-to-End Verification

`local:check` asks a running stack one question and one follow-up, and wants sources, a complete stream and a fresh trace
([the command](local-real-corpus.md#4-verify-and-retain-the-complete-live-stack)). `eval:answers` scores the quality of the
answers on the same stack ([rules](testing.md#answer-tier)).

### 3.9 Exporting Standalone Model Weights for Offline Bastions

The bundle never contains model weights: the platform team chooses, copies and serves them. This example downloads the two
models of §3.6 at fixed revisions ([those of a release rehearsal](release-verification.md#pinned-models)):

```bash
# 1. Download Gemma-4 Reasoning Model:
.venv/bin/python -c '
from pathlib import Path
from huggingface_hub import snapshot_download

target_dir = Path.home() / "models" / "gemma-4-E4B-it-qat-mobile-ct"
target_dir.mkdir(parents=True, exist_ok=True)
snapshot_download(
    repo_id="google/gemma-4-E4B-it-qat-mobile-ct",
    revision="3624117cf04528e099519f93839f0f0b7a18913d",
    local_dir=str(target_dir),
)
'

# 2. Download Qwen3-Embedding-0.6B Dense Embedder:
.venv/bin/python -c '
from pathlib import Path
from huggingface_hub import snapshot_download

target_dir = Path.home() / "models" / "Qwen3-Embedding-0.6B"
target_dir.mkdir(parents=True, exist_ok=True)
snapshot_download(
    repo_id="Qwen/Qwen3-Embedding-0.6B",
    revision="97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3",
    local_dir=str(target_dir),
)
'
```

### 3.10 Managing Collections & Real-World Ingest

This reads documents of your own into a local index. Start the gateway, load its `GATEWAY_ENV_FILE` into the shell ([check it
first](live-stack.md#local-environment)), set `RERANK_ENABLED=false`, and run one ingest at a time:

```bash
EMBED_MODE=vllm \
DENSE_DIM=1024 \
QDRANT_URL=http://localhost:6333 \
QDRANT_COLLECTION=mainframe_manuals \
.venv/bin/python -m rosetta.ingest.run_ingest \
  --src /path/to/manuals \
  --progress /path/to/manuals/inventory.jsonl \
  --workers 4
```

**New and changed files:** put them into the same folder and run the same command again, with the same `--progress` file. Only
they are embedded. After a change of the extraction rules, or after an interrupted build, the command refuses: add
`--reingest`, which keeps the documents that the interrupted build had finished (`LOCAL_INGEST_REINGEST=1` for `local:stack`).

```bash
# Interactive reasoning assistant:
EMBED_MODE=vllm \
DENSE_DIM=1024 \
QDRANT_URL=http://localhost:6333 \
.venv/bin/python scripts/query_demo.py --answer --query "Your question here"
```

### 3.11 Cross-Encoder Reranker (Optional, Default Off)

A reranker puts the passages that the search found into a better order, at the cost of one more model call ([how it
works](retrieval.md)). At a site, [test it](#rerank-probe) before you turn it on. Locally:

```bash
# Enable against a scorer endpoint (default order tries vLLM /v1/score,
# then falls back to /v1/rerank; set RERANK_ENDPOINT_ORDER=rerank_first
# for gateways — see probe_gateway.py below):
RERANK_ENABLED=true \
RERANK_BASE_URL=http://localhost:4000/v1 \
RERANK_MODEL=BAAI/bge-reranker-v2-m3 \
sh scripts/tools/run-task.sh local:agent
```

## 4. Standard Deployment Architecture (Air-Gap Production & Local Cluster Testing)

This chapter takes a release from the connected host to a running site. Production OpenShift and a local Kind cluster run the
same five stages: `airgap:validate`, `airgap:load`, `airgap:deploy`, `airgap:ingest`, `airgap:smoke`. `airgap:pack` builds the
bundle before them, on the connected host. To upgrade a site that already runs, start with the [upgrade and recovery
runbook](#upgrade-and-recovery-runbook).

### 4.1 Packaging on the Connected Host (Image Factory)

This step makes the one file that crosses to the site. Only the connected `main` branch builds images; the bundle takes them
from the registry by the full commit SHA.

**From CI.** Dispatch the `e2e.yml` workflow by hand on `main` and approve its `release-signing` environment, once for the decompiler's image and once for the bundle. It packs the
commit that `main` points to at that moment, and only that run signs with the release key ([who holds
it](deploy.md#4-signing-and-provenance)). The artifact `sneakernet-bundle-<sha>` holds the tarball, its digest, `MANIFEST.txt`
and `PACKING_RECORD.txt` for 90 days. Other runs pack too, marked `signed: ephemeral`: never take one to a site.

**By hand**, on a connected Linux host, from a commit of `main` whose images CI has published:

```bash
git clone https://github.com/yonatan895/rosetta.git
cd rosetta
git checkout "$IMAGE_SHA"  # Set to the full published-main SHA matching built GHCR images
sh scripts/tools/install-task.sh  # Explicit connected runner provisioning

# Custodied release key supplied through the approved credential process.
# CI reads PEM bytes from SNEAKERNET_SIGNING_KEY; the local pack command
# takes the PATH to a protected PEM file.
SNEAKERNET_SIGNING_KEY=/secure/release-signing.pem \
SNEAKERNET_KEY_TRUSTED=true sh scripts/tools/run-task.sh airgap:pack
```

Pack stops when a tracked file is changed, or when a base image in `images/Containerfile.*` is not the one that `images.txt`
and the dependency lock pin. It writes `dist/qdrant-pdf-rag-<sha>.tar` and the same name with `.sha256` ([what is
inside](deploy.md#4-signing-and-provenance)). Two settings save downloads:

- `AIRGAP_TASK_ARCHIVE=<absolute path>`: a Task archive you already have, instead of the installer's `.tools/cache`.
- `AIRGAP_REFDOCS_CACHE=<directory>`: the upstream documents, about 1.4 GB, [that you already have](deploy.md#reference-docs).

`AIRGAP_DECOMPILER_IMAGE=<registry path>/rosetta-decompiler:<tag>` adds the [decompiler's](deploy.md#decompiler) image; the release
workflow sets it. `python3 scripts/airgap/decompiler_image.py` prints the tag. Unset, the bundle is without the image.

**The signing key** is made once, in a protected directory:

```sh
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out signing.pem
openssl pkey -in signing.pem -pubout -out signing.pub
```

Store the private file as the secret `SNEAKERNET_SIGNING_KEY` of the GitHub environment `release-signing` and keep a safe
copy. Give `signing.pub` to the operators by another way than the bundle: it is what they check the bundle with.

### 4.2 Transfer & Automated Bootstrap

This step carries the tested bundle to the site and unpacks it into a workspace of its own. First complete [the release
gate](release-verification.md) and [its record](release-record.md) for exactly this tarball: a missing or failed check blocks
the transfer. Never rebuild or repack it afterwards. If a scanner stops single files, [some may stay
behind](deploy.md#lean-transfer).

On the bastion, once the tarball and its `.sha256` file have arrived:

```bash
# 1. Verify tarball integrity BEFORE unpacking
export BUNDLE=/absolute/path/to/qdrant-pdf-rag-FULL_SHA.tar
export SNEAKERNET_TRUSTED_PUB=/secure/trusted-release-signing.pub
cd "$(dirname "$BUNDLE")"
sha256sum -c "$(basename "$BUNDLE").sha256"

# 2. Extract tarball and run the automated bootstrap script:
mkdir /absolute/path/to/new-candidate
cd /absolute/path/to/new-candidate
tar -xf "$BUNDLE"
sh bootstrap.sh

# 3. Enter the initialized workspace:
cd qdrant-pdf-rag
```

`bootstrap.sh` checks the signature and every file, clones the code, compares its commit with the manifest and installs the
pinned Task runner, all without a network. It creates `airgap.env` only where there is none. When it refuses or was
interrupted, read [signing and provenance](deploy.md#4-signing-and-provenance) before you try again.

`sh scripts/tools/run-task.sh --list` shows every task. The documents of this release, with the upstream ones, start at
`dist/reference-docs/INDEX.md`.

**The keys you trust** are plain files outside every workspace and bundle, for example in `/work/anchors/`:

| Setting | File | It accepts |
|---|---|---|
| `SNEAKERNET_TRUSTED_PUB` | `/work/anchors/upstream.pub` | bundles packed on the connected host |
| `SNEAKERNET_GAP_TRUSTED_PUB` | `/work/anchors/gap.pub` | [releases made at the site](runbooks/gap-release.md), once their key exists |

Set them in the shell or in the workspace's `airgap.env`; `scripts/gap/release.sh` reads only the shell. Every stage that
touches the cluster refuses without the key for the origin that the bundle's `MANIFEST.txt` names (`upstream` or `gap`), with
one key in both settings, or with a link to a key.

- **Each release has its own workspace** and its own `airgap.env`. `bootstrap.sh` never moves an existing workspace to another
  release: unpack into a new directory, or give `AIRGAP_WORKSPACE` a new name.
- **Going back** uses the earlier bundle in its own workspace, never its files in a newer checkout. If an older key signed
  that release, its `airgap.env` names the older public key. A bundle from before the `oci-archive` format needs [its own
  scripts](deploy.md#bundle-image-format).

### 4.3 Configure Environment & Pre-Flight Validation

This step prepares the namespace, the Secrets and `airgap.env`, and then checks them without changing the cluster.
[`airgap.env.example`](../airgap.env.example), from which bootstrap wrote your `airgap.env`, names every setting;
[deploy.md](deploy.md#configuration-contract) explains them. Never commit the file. A value exported in the shell wins over
the file ([precedence](deploy.md#2-environment-precedence)), so never use the shell of a local test here.

**1. Namespace.** It must exist before validate and deploy, which look for the Secrets in it. Use the name that `NAMESPACE`
has in `airgap.env`:

```sh
export NAMESPACE=mainframe-rag
oc create namespace "$NAMESPACE" --dry-run=client -o yaml | oc apply -f -
```

**2. Storage.** `STORAGE_CLASS` must be block storage that one node mounts at a time (RWO): NFS is refused for Qdrant's data
and snapshots. For the shipped layout of the collection (6 shards, 3 copies) set `QDRANT_PEER_URLS` to the direct addresses of
the three Qdrant pods, in the form the example shows ([why](deploy.md#collection-policy)). Have a claim ready for the
documents too, `CORPUS_PVC`. `QDRANT_EXTRA_VALUES` and `INGEST_EXTRA_PATCH` are for
[rehearsals](release-verification.md#deploy-candidate), not for a site.

**3. Model endpoints.** The platform team supplies the addresses, names and keys. Where an address is empty,
`GATEWAY_BASE_URL` is used.

| For | Address | Model | Know this |
|---|---|---|---|
| Answers and chat | `LLM_BASE_URL` | `LLM_MODEL_REASONING` | Without a model only search works. Set `LLM_MAX_MODEL_LEN` to the window that the platform serves ([how it is checked](deploy.md#served-window)). |
| Embeddings | `EMBED_BASE_URL` | `EMBED_MODEL`, `DENSE_DIM`, `EMBED_MODEL_REVISION` | `DENSE_DIM` is the served width (4096 for Qwen3-Embedding-8B). `EMBED_MODEL_REVISION` names the exact model behind the alias. Changing any of the three means a full rebuild of the index. |
| Reranking, off by default | `RERANK_BASE_URL` | `RERANK_MODEL` | Use the gateway's rerank address, not the server behind it. [Test it first](#rerank-probe). |

Create the key Secret and the ConfigMap of CA certificates. That file must hold every root certificate that the pods need,
because it replaces the usual ones:

```bash
# Files are mode 600, supplied through the platform credential process.
oc -n "$NAMESPACE" create secret generic gateway-api-keys \
  --from-file=api-key=/secure/gateway/api-key
oc -n "$NAMESPACE" create configmap gateway-ca \
  --from-file=ca-bundle.crt=/secure/gateway/ca-bundle.crt
```

Then set `GATEWAY_API_KEY_SECRET=gateway-api-keys`, `GATEWAY_API_KEY_SECRET_KEY=api-key` and `GATEWAY_CA_CONFIGMAP=gateway-ca`
in `airgap.env`; without them the release uses no key and no CA. To use a key for each endpoint, leave
`GATEWAY_API_KEY_SECRET_KEY` out and give the Secret the entries `llm-api-key`, `embed-api-key` and `rerank-api-key`. After a
change of a key, restart the agent: `oc -n "$NAMESPACE" rollout restart deployment/rag-agent`.

**4. Registry.** Its administrator creates every repository that load pushes to ([the list](deploy.md#quay-image-roles)) and
lets your account write to them: no script creates one. This host and the cluster's nodes must trust its certificate. Log in,
then make the namespace's pull Secret from the same file:

```sh
umask 077
export REGISTRY_AUTH_FILE=/secure/registry-auth.json
skopeo login --authfile "$REGISTRY_AUTH_FILE" registry.example.test:5000
oc -n "$NAMESPACE" create secret generic internal-registry-pull-secret \
  --type=kubernetes.io/dockerconfigjson \
  --from-file=.dockerconfigjson="$REGISTRY_AUTH_FILE"
```

Set `PULL_SECRET=internal-registry-pull-secret` and `INSECURE_REGISTRY=false` in `airgap.env`.

**5. Tracing and Open WebUI are on by default.** Give each its Secret, or switch it off:

| Feature | Create | Or set |
|---|---|---|
| Tracing | Secret `openobserve-credentials` ([its keys](deploy.md#trace-backend)) | `OTEL_EXPORTER_OTLP_ENDPOINT=off` |
| Open WebUI | its Secret and `OPENWEBUI_*` settings ([steps](deploy.md#docs-front-end)) | `OPENWEBUI_ENABLED=false` |

**6. Validate.** Do this again after every change of `airgap.env`:

```bash
sh scripts/tools/run-task.sh airgap:validate
```

It checks tools, settings, storage classes and Secrets, and changes nothing. What it was not allowed to read it calls
unverified. Whether OpenShift admits the pods shows only at the deploy. To check your settings without a cluster, put
`AIRGAP_DRYRUN=1` in front. This one runs the whole path on fixed example values, also without a cluster:

```bash
sh scripts/tools/run-task.sh airgap:dryrun
```

### 4.4 Load Images & Deploy Stack

This step installs the release. The first time, go stage by stage: that proves the gateway, streaming included, before hours
of ingest.

```bash
# 1. Verify internal member checksums and push images to internal registry
sh scripts/tools/run-task.sh airgap:load

# 2. Deploy Qdrant 3-replica cluster and Agent deployment
sh scripts/tools/run-task.sh airgap:deploy

# 3. Require both real platform legs and a successful streaming finish
# from the application's network, trust store and Secret-backed identity.
oc -n "$NAMESPACE" exec deploy/rag-agent -c agent -- \
  python3 /app/scripts/probe_gateway.py --require-reasoning --stream

# 3a. Optional: which request arguments the served model honours
# (effort, thinking on/off) and its tokens per second. One JSON row per
# candidate, no prompt or answer text; set the result with LLM_EXTRA_BODY /
# LLM_EFFORT_TRANSPORT (docs/agent.md#model-request-arguments).
oc -n "$NAMESPACE" exec deploy/rag-agent -c agent -- \
  python3 /app/scripts/probe_gateway.py --probe-args

# 3b. Optional, for a gateway without /tokenize: whether a 1-token
# completion's usage.prompt_tokens counts the prompt (present, stable, larger
# with one more turn) and a cold and a warm count time. Numbers only. Select
# the source with LLM_TOKEN_COUNT_SOURCE (docs/agent.md#token-count-sources).
oc -n "$NAMESPACE" exec deploy/rag-agent -c agent -- \
  python3 /app/scripts/probe_gateway.py --probe-count

# 4. Only after that probe passes:
sh scripts/tools/run-task.sh airgap:ingest CORPUS_PVC=<corpus pvc>
sh scripts/tools/run-task.sh airgap:smoke
```

The probe of step 3 exits non-zero when a needed endpoint fails, and says why. When it prints
`recommendation: RERANK_ENDPOINT_ORDER=...`, set that and deploy again. A missing `/tokenize` is no failure: the agent then
estimates the number of tokens.

Later, one command does all stages, with the ingest when `CORPUS_PVC` is set:

```bash
# Execute validate -> load -> deploy -> gateway probe -> (optional ingest) -> smoke in sequence:
sh scripts/tools/run-task.sh airgap:pipeline

# Or with ingest:
CORPUS_PVC=my-corpus-pvc sh scripts/tools/run-task.sh airgap:pipeline
```

Its gateway probe does not test streaming. Without a published corpus `/v1/search` answers `503 representation_unavailable`,
and smoke reports `INFRASTRUCTURE READY (Corpus not yet ingested)`: that is no acceptance.

**Check the rollout:**

```bash
oc -n "$NAMESPACE" get pods -w
oc -n "$NAMESPACE" get pvc
```

- Three Qdrant pods (`qdrant-0` to `qdrant-2`) and three `rag-agent` pods run.
- Every claim is `Bound` on block storage. The bastion's own claim `mfr-bastion-work` may be in the list.
- Before the first ingest `/healthz` answers `200` with `"representation": "empty"`. Run smoke after the ingest: until then it
  says `SKIP: nothing ingested yet`.

**When OpenShift refuses a pod or a volume cannot be written, stop.** All pods run under `restricted-v2` with the IDs that
OpenShift assigns; a refusal needs a fix in the release and a new bundle. Never grant `anyuid`, use another project's IDs, or
put a security change into `QDRANT_EXTRA_VALUES`. That also holds for encryption between the Qdrant pods (`enable_tls`), which
is off on purpose: without a certificate they crash at the start.

The installation is accepted only after the [site checks](#site-openshift-acceptance); a passing Kind cluster does not replace
them.

### 4.4.1 Tracing (active by default)

Traces show where a slow or failed question lost its time. The agent and the ingest Job send them to the OpenObserve that the
release installs. The platform's model servers are not included; calls to them carry `traceparent`, so that their own
monitoring can join in.

| `airgap.env` | Effect |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT=off` | No tracing; OpenObserve and its collector are not installed |
| `OTEL_EXPORTER_OTLP_ENDPOINT=https://...` | Traces go to that backend instead; smoke then needs `TRACE_QUERY_URL`, `TRACE_QUERY_USER` and `TRACE_QUERY_PASSWORD` |
| `OTEL_DEPLOYMENT_ENVIRONMENT=prod` | Marks every trace, so that two sites can share one backend. The release's commit is always there, as `service.version` |
| `OTEL_SERVICE_NAME=...` | Renames the service, `rosetta-agent` by default |

Look at traces and at the dashboard [Model performance](observability.md#model-performance-dashboard) through a forwarded
port, because OpenObserve has no Route. Then open `http://localhost:5080`:

```bash
oc -n "$NAMESPACE" port-forward svc/openobserve 5080:5080
```

### 4.4.2 Upgrading from a release with the agent Route

These steps are for a site whose running release still has the console Route `rag-agent`. No Route reaches the agent any more;
people come in through Open WebUI, and [who else may reach port 8080](deploy.md#agent-networkpolicy) is a setting.

1. See whether the Route is there: `oc -n "$NAMESPACE" get route rag-agent`.
2. Remove `AGENT_ROUTE` from `airgap.env`: with any value, validate and deploy refuse.
3. Deploy. It deletes the Route and what belonged to it, or names the command where it may not.
4. Keep the Secret `rag-agent-oauth-cookie` until the new release is accepted, because going back needs it. Then delete it;
   the next validate or deploy refuses while it is there: `oc -n "$NAMESPACE" delete secret rag-agent-oauth-cookie`.

### 4.4.3 Answer-feedback service (optional, default off, ADR-0005)

With this service the team can see which answers people rated bad. It keeps every finished answer with its question, except
those of temporary chats, on its own volume only ([rules and settings](deploy.md#feedback-service)).

1. Create the token Secret once. Its value never goes into `airgap.env` or git:

   ```sh
   oc -n "$NAMESPACE" create secret generic rag-feedback-token \
     --from-literal=service-token="$(openssl rand -hex 32)"
   ```

2. Set `FEEDBACK_ENABLED=true` and `FEEDBACK_SECRET=rag-feedback-token`, then validate and deploy. Open WebUI restarts and
   [tells its users](deploy.md#feedback-notice) that text is kept.
3. Check that all three are there and the pod is ready, then rate an answer in Open WebUI:

   ```sh
   oc -n "$NAMESPACE" get statefulset/rag-feedback pvc/rag-feedback-data networkpolicy/rag-feedback-ingress
   ```

4. To turn it off, set `FEEDBACK_ENABLED=false` and deploy. The volume and its text stay, and nothing purges them any more
   ([retention and backups](deploy.md#feedback-service)). To delete them for good:
   `oc -n "$NAMESPACE" delete pvc rag-feedback-data`.
5. To change the token, replace the Secret's value and restart both sides:
   `oc -n "$NAMESPACE" rollout restart statefulset/rag-feedback deployment/rag-agent`.

#### Exporting and importing feedback records (ADR-0005)

An export is one file of questions, answers and comments, for a backup or for the reports below. No purge reaches it: write it
outside any git work tree, never paste, attach or upload it, and delete it when done (`shred -u FILE`).

**Export**, while the service runs:

```sh
(umask 077; oc -n "$NAMESPACE" exec rag-feedback-0 -- \
  python -m rosetta.feedback.exchange export --db /data/feedback.sqlite3 --out - \
  > feedback-export.jsonl)
```

| Add | To include | Then |
|---|---|---|
| `--with-live-and-failed` | [live and failed turns](deploy.md#feedback-live-and-failed) | delete the file within 90 days |
| `--with-replay` | [earlier messages of a chat](deploy.md#feedback-replay) | |

A file with either never goes to the coding agents' machine. Without them the export says how many it left out. If the last
line is missing, the file is incomplete and import refuses it (`no_trailer`): export again.

**Import.** Stop the service first, because the import does not reliably notice another writer:

1. `oc -n "$NAMESPACE" scale statefulset/rag-feedback --replicas=0`, and wait until its pod is gone.
2. Start a pod of your own with the agent's image and the same security settings that mounts `rag-feedback-data` at `/data`,
   and copy the file into it.
3. In that pod run `python -m rosetta.feedback.exchange import --in FILE --db /data/feedback.sqlite3`. It refuses a store that
   already holds records unless you add `--merge`. Then a conflict refuses the import with exit 2; `--keep-existing` keeps the
   store's own version.
4. Delete the pod and every copy of the file, and scale back with `--replicas=1`. The first purge, about 30 seconds later,
   removes what is past its time.

<a id="replay-rated-answers"></a>
#### Asking badly rated questions again (ADR-0005)

After a change of model, settings, release or index, this shows whether the answers that people rated bad are different now.
It asks each question twice: with the excerpts of then, which tests only the model and its instructions, and with a new
search. It stores nothing and reads no z/OS, Splunk or GitLab. It needs `exec` on the namespace and at least two model answers
for each case. To have the chat and the excerpts of then, set [`FEEDBACK_REPLAY_ENABLED=true`](deploy.md#feedback-replay)
before people rate.

1. The report, without any text, for the newest 20 answers rated bad:

   ```sh
   sh scripts/airgap/replay_rated.sh
   ```

   `LIMIT=50` takes more; `CASE=<answer reference>` takes one, whatever its rating. `as then` counts the sources that were
   also supplied then; `right document` says where the document named in the comment stands now.
2. The old and new answers side by side, on the terminal or in a new private file, which you delete after reading:

   ```sh
   ANSWERS=screen CASE=<answer reference> sh scripts/airgap/replay_rated.sh
   ANSWERS="$HOME/replay.txt" sh scripts/airgap/replay_rated.sh
   ```

3. Judge by reading. No model judges, and no case becomes an evaluation question by itself.

<a id="compare-configurations"></a>
#### Comparing two configurations on live questions

With the feedback service on, each answer's record names the configuration that produced it, so two configurations can be
compared on real use. To compare two models, put both into one [models file](deploy.md#models-file) and let users choose: that
needs no second deployment.

1. Deploy configuration A. Note its digest beside a copy of that `airgap.env`, from the line the agent writes when it starts:

   ```sh
   oc -n "$NAMESPACE" logs deployment/rag-agent | grep settings_away_from_default
   ```

2. Let people work until the group is large enough: the report marks fewer than 30 answers or ratings `low_n`.
3. Change the settings, validate, deploy, and note the new digest. If it did not change, no setting that shapes an answer did.
   Another address under the same model name does not change it.
4. When B has run as long, [export](#exporting-and-importing-feedback-records-adr-0005) and make the report outside any git
   work tree. Read **By settings digest**:

   ```sh
   (umask 077; oc -n "$NAMESPACE" exec -i deploy/rag-agent -c agent -- \
     python3 -m rosetta.feedback.report --in - < feedback-export.jsonl > feedback-report.md)
   ```

   On a machine with the development environment `feedback:report` does the same.

Change one thing at a time: a group that differs in two settings, a release or an index cannot say which one mattered.
Alternate A, B, A, B over comparable days when you can, since the questions differ from week to week. Export before A's
records expire. The report only helps to choose what to measure: the [evaluation](eval.md) asks both configurations the same
questions.

### 4.4.4 Read-only z/OS dataset reads (optional, default off, ADR-0012)

`ZOS_READ_ENABLED=true` lets the Docs chat read z/OS data sets through a read-only bridge, `rag-mcp-ftp`. It takes preparation
outside Rosetta: written approval, a fixed outgoing address (`EgressIP`) from the cluster's administrators, a rule in the z/OS
security product that ties the z/OS user to that address, and firewall rules. [The procedure](deploy.md#zos-read-deploy) has
the Secrets, the test before it goes live, the refusals and the way back. Start with `ZOS_READ_DRY_RUN=true`. Only members of
the groups in `ZOS_TOOL_GROUPS` get answers from it ([how](deploy.md#tool-groups)).

### 4.4.5 Tool-directed research (optional, default off, ADR-0017)

`TOOL_RESEARCH_ENABLED=true` lets the model look into the sources named in `TOOL_RESEARCH_TOOLS` while it answers, within
fixed limits, and shows each call to the user. `manuals_search` alone needs no z/OS, Splunk or GitLab. [The
steps](deploy.md#owui-tool-research) have the tools, what each needs, the Secrets, the checks and the switch-off.

### 4.4.6 Testing a reranker before you turn it on (optional)

<a id="rerank-probe"></a>
This probe shows whether the reranker's scores are those of the model's own public card, and what to change if not. Set
`RERANK_BASE_URL` and `RERANK_MODEL`, deploy, and run it before you set `RERANK_ENABLED=true`. Validate and
deploy then say that `RERANK_MODEL` has no effect on the service; the probe uses it all the same:

```bash
kubectl -n "$NAMESPACE" exec deploy/rag-agent -- \
  python3 /app/scripts/probe_gateway.py --probe-rerank
```

It sends the card's example and one or two passages of the longest length that the product sends. It prints one row of numbers
and one verdict, and exits 0 only on `PASS`. It knows Qwen3-Reranker 0.6B, 4B and 8B, zerank-2 and bge-reranker-v2-m3; when
`RERANK_MODEL` has another name, add `--rerank-card qwen3-reranker-8b`, for example.

| Verdict | What to do |
|---|---|
| `PASS` | Nothing |
| `FAIL prompt` | Set `RERANK_PROMPT` to the value it names; `none` means that the server adds the prompt itself, or that the model has none |
| `FAIL other-scores` | No form of the prompt fits: ask the platform team which model is served and how it was started. Qwen3-Reranker's original weights need vLLM's `--hf_overrides` |
| `FAIL long-passage` | The server's window is too small, or it cuts passages without saying so: ask for a larger window and no cutting, or lower `rerank.passage_chars` ([limits file](deploy.md#limits-file)) |
| `FAIL no-scores` | The endpoint gave no usable scores; the row has the HTTP status or the error type |
| `FAIL unknown-model`, `FAIL not-configured` | Add `--rerank-card`; set the two keys |

**What it cannot see.** A pass says that the model gets its input in the right form, not that it ranks your questions well.
The probe's question is short, so a window that is a little too small can still pass: ask the platform team for the window. A
strongly quantized model can fail although its prompt is right; `off_by` in the row says by how much (a wrong prompt moves a
score by about 10).

### 4.5 Corpus Ingestion

This step reads the documents into a new index and, when all is well, puts that index into service. The gateway probe of [the
deploy](#44-load-images--deploy-stack) must have passed.

**1. Fill the corpus volume.** The ingest Job mounts it read-only, so copy through a pod of your own that mounts it writable,
here at `/corpus`. `oc cp` needs `tar` in the pod, which the agent and ingest images do not have; this uses their Python
instead. [Which documents, and how to prepare them](#adding-documents).

```sh
tar -C /work/corpus -cf - . | oc -n "$NAMESPACE" exec -i <pod> -- python3 -c \
  'import sys,tarfile; tarfile.open(fileobj=sys.stdin.buffer,mode="r|").extractall("/corpus",filter="data")'
```

**2. Start the ingest** in a session that survives a disconnect, because a large corpus takes hours:

```bash
sh scripts/tools/run-task.sh airgap:ingest CORPUS_PVC=mainframe-manuals-pvc
```

The command waits as long as the Job itself may run, 24 hours. If `airgap.env` has an `INGEST_TIMEOUT` line, take it out: it
only ends the waiting sooner.

**3. Watch it:**

```bash
oc -n "$NAMESPACE" logs -f job/ingest
```

| Line in the log | What it means |
|---|---|
| `files_left_out` | How many files have a type that ingest does not read (`.docx`, `.markdown`, `.html`), with a few names ([list](ingest.md#files-left-out)). No such line: none was left out |
| `embed_wait` | [The embedding endpoint is busy](#ingest-endpoint-busy); the Job goes on by itself |
| `index_build` with `waiting` | All documents are in and Qdrant builds its search structures, once a minute for up to two hours. The Job does not hang ([why it waits](deploy.md#deferred-optimizers)) |

Then run `sh scripts/tools/run-task.sh airgap:smoke`. After the run this line shows again what was left out:

```bash
oc -n "$NAMESPACE" logs job/ingest | grep files_left_out
```

<a id="ingest-still-running"></a>
**The command stopped, the Job did not.** `stopped waiting: job/ingest` (exit 124) means that only the command gave up. Watch
the Job as above and start no other: a second ingest is refused until `oc -n "$NAMESPACE" get job ingest` shows it Complete or
Failed. To stop it on purpose and start again, run the command that the refusal prints ([what it
does](deploy.md#ingest-job-replacement)).

<a id="ingest-endpoint-busy"></a>
**The embedding endpoint is busy.** `"action":"embed_wait"` means that it answered 429 (too many requests) and the Job waits
`seconds` before it asks again. Leave it running. A request that gets no other answer for 5 minutes gives up: its document
fails and the run ends without publishing. Run the same ingest again when the endpoint answers: it embeds only what is
missing. The very first ingest, with nothing published yet, needs `INGEST_REINGEST=true` for that.

- **Lines `"action":"embed_request"` with `"status":429`** say that documents are failing: the ingest sends far more requests
  at once than the endpoint takes. Do not wait for the end. Delete the Job, lower `EMBED_REQUEST_STREAMS` or `INGEST_WORKERS`,
  and run the same ingest again.
- **Was the endpoint the brake?** At the end compare `worker_seconds` of the `embed_waits` line with `total_seconds` of the
  `stages` line times `INGEST_WORKERS`. If waiting is a large part, lower one of the two keys or ask the platform team for a
  higher limit.
- **With `INGEST_DENSE_REUSE=reuse`** look at the first `"action":"dense_reuse"` line before you leave a long rebuild alone:
  `"result":"fresh"` means that every passage is embedded again, for example because the endpoint was busy during the check. A
  build that was interrupted stops there instead and keeps what it has (proposed).

<a id="adding-documents"></a>
#### 4.5.1 Adding documents to the corpus

How a document gets into the index: name it, convert it if it needs that, check it, ingest it. Ingest reads PDFs and UTF-8
text files. The converters below run inside the gap on local files, without a network.

| Source | Way in | Document id | Title | Heading path |
|---|---|---|---|---|
| PDF | as it is | form number in the name or on the first four pages, else the file stem | Title property, else the first line of page 1 | bookmarks |
| Markdown (`.md`), any script | as it is ([rules](#text-documents)) | file stem | first `#` heading | `##`, `## > ###` |
| Plain text (`.txt`) | as it is, with `INGEST_TEXT_TXT_ENABLED=true` | file stem | the id | the id |
| Member library: macros, samples, JCL, REXX, HLASM, C | `text_to_pdf library` | `--name` | `--title` | member name |
| Markdown as a PDF, only for a corpus that already holds such PDFs | `text_to_pdf markdown`, printable Latin-1 only | file stem | the H1 | H2, H2 > H3 |
| Word document | `docx_to_pdf.ps1`, on Windows with Word | file stem | Title property | Heading 1-3 |
| Word procedure, moved once to Markdown | `docx_unify`, then as Markdown | `--doc-id` | the title line | H2, H2 > H3 |

##### Names, folders and headings

- **The file name is the document id**, and every citation starts with it: letters and digits joined by `-`, `_` or `.`, at
  least two parts, at most 100 characters, no IBM form number, such as `SITE-MACLIB-SYSA-20261117`. Other content under the
  same name is a new revision of that document; a new export gets a new name.
- **A form number wins in a PDF.** An IBM form number (`SA23-1385-07`) on the first four pages becomes the id instead of the
  file name. Move it behind page 4.
- **Folders:** `<corpus root>/<vendor>/<product>/<version>/<file>`, exactly four levels, such as `site/macros/<sysname>/`,
  `house/guidance/<date>/` or `site/procedures/<year>/`. They give the vendor, product and version labels; at another depth
  these are guessed or missing. Keep `ibm`, `bmc`, `ca-`, `broadcom`, `precisely` and `red-hat` out of your own folder and
  file names: they set the vendor label.
- **Title:** no comma and no page mark (`p.`, `pp.`), which break a citation. A Word document takes it from its Title property
  (File > Info > Properties).
- **Headings make the citation path.** In Word use the built-in Heading 1-3 styles, with "Page break before" on Heading 1 and
  2 where the exact section matters: the text at the top of a page is filed under the first heading on that page. A heading
  named Contents, Figures, Tables, Summary of changes, Index, Notices, Copyright, Trademarks or Bibliography loses its section
  in a PDF, and a Markdown file that has one is refused.
- **Licensing.** Library contents (MACLIB, MODGEN, SAMPLIB, PROCLIB) are licensed with the site's z/OS: convert, store and
  ingest them inside the gap only. Neither they, nor internal documents, nor PDFs made from them go into git, an issue, a
  release or a kit.

**Access labels (optional)** give the documents of a folder a label ([rules](ingest.md#access-labels)). **Alone they protect
nothing:** until you say [who may read which manuals](deploy.md#manual-access), every user finds and reads every document in the index. The
file `access-labels.conf` in the corpus root:

```text
# label, then its folders, relative to this file
[label-one]
vendor-a/product-b
vendor-c
```

A document in no listed folder has the label `everyone`. After a change run an ordinary ingest: it embeds nothing, but needs
room for one more generation, and its `access_labels` log line counts the documents of each label. When the log says
`"result": "outdated"`, run it once more. To remove all labels, empty the file; do not delete it.

<a id="approved-scripts"></a>
**Approved scripts** (proposed). A tool makes one document for each script from its member, and says `ready` only when the
product reads the script back whole ([what it is used for](deploy.md#script-places)). It never changes code. It leaves out
blanks at line ends and sequence numbers, and writes a comment line where the index would lose an empty one.

1. Put the approved members into one folder, as text ([how](#member-libraries-and-markdown-guides-to-pdf)).
2. Run the tool. It writes into this folder only. Where the checkout's Python packages are:
   `python3 -m rosetta.tools.approved_scripts "$MEMBERS"`. In the agent pod:

   ```bash
   tar -C "$MEMBERS" -cf - . | oc -n "$NAMESPACE" exec -i deploy/rag-agent -- \
     python3 -m rosetta.tools.approved_scripts - | tar -C "$MEMBERS" -xf -
   ```

3. Give each script a title (the words of a request for it) and a purpose (the same in other words) in `approved-scripts.txt`
   in the folder.
4. Run the tool again and do what its lines say, until every member is `ready`. It does not notice every password: read each
   member before you ingest it.
5. Copy `ready/site` into the corpus root and run an ordinary [ingest](#place-ingest-and-verify). Keep the folder for later
   changes.

##### Member libraries and Markdown guides to PDF

Download the members as text (FTP in ASCII mode, IND$FILE or the site's usual transfer): one folder per library, one file per
member, named after it (`IEFBR14` or `iefbr14.txt`). Convert in the dev workspace pod
(`PYTHONPATH=<checkout>/src python3 -m ...`) or in a project venv inside the gap: the bastion's `python3` lacks the
application packages.

```bash
python3 -m rosetta.tools.text_to_pdf library \
  --src /work/export/sys1.maclib \
  --out-dir /work/corpus/site/macros/sysa \
  --corpus-root /work/corpus \
  --name SITE-MACLIB-SYSA-20261117 \
  --title "Site export - SYS1.MACLIB macro sources (not IBM documentation)" \
  --strip-sequence          # only for 80-column records with sequence numbers
python3 -m rosetta.tools.text_to_pdf markdown \
  --src /work/guides/HOUSE-AI-DRAFT-JCL-STANDARDS.md \
  --out-dir /work/corpus/house/guidance/2026-11-17 --corpus-root /work/corpus
```

A refusal (exit 2) names the member and line, never the text, and mostly the option that helps; `--help` lists them all. What
the tool writes has passed ingest's own parser. On a large library it says on stderr how far it is. Columns are kept, except the leading blanks of the first line after a blank
record. In Markdown, typographic quotes and dashes become ASCII.

##### Word documents to PDF

On Windows with Word and PowerShell 5.1:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\corpus\docx_to_pdf.ps1 `
  -SourceDir D:\docs\word -OutDir D:\docs\pdf
```

It opens each document read-only, exports the heading bookmarks and the Title, and warns about what would spoil an id or a
citation. It skips a `.doc` and `.docx` with the same stem, and a PDF that exists unless `-Force` is given. Exit 1: a file
failed or was skipped. Exit 3: Word is not available.

Then check the PDFs with ingest's own parser, before they enter the corpus:

```bash
python3 -m rosetta.tools.text_to_pdf check /work/docs/pdf/*.pdf
```

It prints one line per file with the id, the number of bookmarks and the problems. Exit 2: a file has a problem, such as an id
other than the file stem or a title with a comma. Missing bookmarks and headings that ingest skips are only notices.

##### Word procedures, moved once to Markdown

For procedures that the site maintains as Markdown in its own GitLab from then on: Word stops being the source. The tool needs
no Word, network or model. Save a `.doc`, encrypted or macro file as `.docx` first.

```bash
D=/work/migrate/batch1   # one folder per batch: near-duplicates are looked for across it
python3 -m rosetta.tools.docx_unify extract /work/word/backup.docx --out $D/backup.lines.json
python3 -m rosetta.tools.docx_unify propose $D/backup.lines.json --out $D/backup.roles.txt
# fill or correct backup.roles.txt (the gap's coding agent or a person), then:
python3 -m rosetta.tools.docx_unify render $D/backup.lines.json --roles $D/backup.roles.txt \
  --doc-id SITE-PROC-BACKUP-2026 --out-dir $D --owner "Operations team" --status current
python3 -m rosetta.tools.docx_unify check $D/SITE-PROC-BACKUP-2026.md \
  --lines $D/backup.lines.json --roles $D/backup.roles.txt
```

1. **extract** reads the document into numbered lines. A picture becomes a marker (`[image without text: ...]` or
   `[image, alternative text: ...]`), tracked changes count as accepted, and comments, hidden and deleted text are left out
   and counted.
2. **propose** gives each line a role. The top of the file lists the roles and says how to correct one. After a new
   extraction, `propose --keep OLD.roles.txt` carries your corrections over; exit 1 names the lines whose role was lost.
3. **render** writes `DOC-ID.md` and `DOC-ID.report.json`.
4. **check** proves, before the first edit, that every word of the source stands in the Markdown, once and on its line. Later
   edits show as missing and extra words; the merge request reviews them.
5. **Read the report.** It holds counts and line numbers, never text. The document's owner approves the outline and what
   `needs_person_because` lists:

| Reason | What to do |
|---|---|
| `image_only_lines` | write the instruction in the picture as text |
| `text_not_carried`, `unknown_elements`, `census_unbalanced` | compare with Word and add the missing words: SmartArt, charts, equations and computed fields are not read |
| `unrendered_numbering`, `empty_numbered_items` | take the list numbers from Word: a number that the tool cannot prove is written as `-` |
| `lines_joined`, `leading_blanks_dropped` | compare the columns of samples with Word |
| `near_duplicates` | read both documents and keep one |
| `inferred_headings`, `steps_outside_a_procedure`, `title_...` | correct the roles and render again |

Exit codes: 0 pass, 1 a check failed, 2 refused, 3 internal error. For a batch, do all documents in one folder, run the [site
book check](#site-book-check) on it, then copy each `DOC-ID.md` with its `DOC-ID.report.json` into the corpus. Nothing else
goes there: the `.lines.json` and `.roles.txt` files hold the document's text for you alone. If your umask is 077, run
`chmod a+r` on the two files, or the ingest Job cannot read them. Never make a PDF of this Markdown: the converter keeps the
escape marks and joins lines.

**The header block** opens every such document. A value comes from the option of `render` (`--help`), else for owner and
version from the Word document's properties, else from `header_defaults` in the settings file (`--settings site.json`, the
same for extract, propose and render; [all its keys](../src/rosetta/tools/docx_unify/structure.py)), else it reads
`not stated`:

```text
# <title>
Document: <doc id>   Kind: <procedure | runbook | reference | form>   Area: <area>
Audience: <who>   Owner: <named person or team>   Status: <current | superseded | unknown>
Reviewed: <date>   Review by: <date>   Source: <file name>, sha256 <hex>, migrated <date>
Version: <the document's version>
English title: <one line>
English summary: <one line>
Property <name>: <value>
Header: <running head line>
Footer: <running foot line>

<the body: the source's words, in order, and closed scaffolding only>
```

When you edit it, change values only. Keep the labels, their order, one blank after a colon and exactly three blanks between
two fields. An empty value is `not stated`, a date is `YYYY-MM-DD`, a value has at most 200 characters, and the block ends at
the first empty line. Ingest stores the values with every passage ([fields](ingest.md#text-documents-text_docpy)), and the
[currency line](deploy.md#currency-line) shows three of them. A block out of this form is stored as text without fields; the
document is not refused for it.

##### Text documents

A `.md` or `.txt` file is stored as it is written, in any script ([what is removed](ingest.md#text-documents-text_docpy)).

- **Headings.** `#`, `##` and `###` make the citation path, and each starts a new page: `p. PDF n` is the section's number in
  the file. Deeper and underlined headings are text. Outside a fenced block every line `# comment` is a heading.
- **Backslashes.** One backslash before `#`, `>`, `|`, a fence or another backslash at the start of a line is a Markdown
  escape and is dropped: `\\server\share` is stored as `\server\share`.
- **Every `.md` file in the corpus is a document**, `NOTES.MD` too, with any password in it. A name of one part (`README.md`)
  is refused, and one refused file fails the run. Move such files out, or set `INGEST_TEXT_MD_ENABLED=false` to ingest PDFs
  only. Switching a suffix off while such documents are published is a removal: [retire them](#retire-and-delete).
- **One document, one file.** A text file and a PDF with the same stem are refused (`text_pdf_same_stem`), and so are two text
  files with the same content (`text_same_bytes`). To replace a PDF by its text, remove the PDF and retire its id in one run,
  without the text file in the corpus, then place the text file for the next run.
- **Limits:** UTF-8 only, `INGEST_MAX_TEXT_BYTES` (default 8 MiB) per file, `INGEST_MAX_TEXT_LINE_CHARS` (default 16,384) per
  line.

Check them before you place them, with the release that will ingest them:

```bash
find /work/docs/md -type f \( -iname '*.md' -o -iname '*.txt' \) \
  -exec python3 -m rosetta.tools.text_check plan {} +
```

`result` is `ok`, `refused` (with the reason in `refusal`) or `review_secret_like_lines`: read those lines, because ingest
does not look for credentials. `header_block` is `recognised`, `near_form` (one blank too many or too few), `not_recognised`
or `plain_text`. Exit 0 only when every file is `ok`. If the site sets the two limits, export them first: the check reads its
own environment.

<a id="site-book-check"></a>
**The site book check** looks at a folder of unified documents before ingest: which have an owner, a version and a status, and
which procedure is there twice. Ingest does not depend on it.

```bash
python3 -m rosetta.tools.book_check /work/corpus/site/procedures \
  --listing /work/book-listing.jsonl [--settings /work/migrate/site.json]
```

It prints counts; exit 1 means findings, 2 refused, 3 an internal error. The listing has one line for each document with its
title, owner and version: keep it on your machine, outside the folder checked.

- Documents with the same title are one procedure. The highest version is `highest_version` and the others are `superseded`;
  versions that are not numbers joined by dots are `not_compared`.
- Documents that share only the Word file name are `possibly_same_procedure_as`: read both.
- `in_property_line_only` counts documents whose Word properties hold an owner or version that the header does not state:
  render them again.

##### Place, ingest and verify

1. Copy the files into their folders on the corpus volume and run `sh scripts/tools/run-task.sh airgap:ingest`. Only new and
   changed files are parsed and embedded. A site book in GitLab is pulled into its corpus folder first.
2. **When a file is refused,** nothing is published. Remove or rename it and run again. If that run stops with
   `publish state records staging … for different inputs`, [remove the unfinished build](#remove-an-unpublished-build), then
   run again. Remove it only after that message: a run with unchanged files continues the build instead.
3. **When a file cannot be read** (`UnreadableFile`), nothing was written. Make it readable, or remove it (and retire it if it
   was published), and run again.
4. **Check that the text is stored,** in the agent pod; no copy of the file stays there:

   ```bash
   oc -n "$NAMESPACE" exec -i deploy/rag-agent -- \
     python3 -m rosetta.tools.text_check stored - --name SITE-BACKUP-PROC-1.md \
     < /work/corpus/site/procedures/2026/SITE-BACKUP-PROC-1.md
   ```

   `pass`: the index holds this file, line for line. `not_stored`: the id is not in the index. `other_revision`: the file
   changed since the last ingest. `fail`: passages or lines differ. For a Hebrew document `right_to_left_lines` and
   `right_to_left_lines_stored` must be equal. Exit 0 only on `pass`. With `--questions QUESTIONS.txt`, one on a line, it also
   counts how many words of your questions occur in the document.
5. **Retire an older export.** When `SITE-MACLIB-SYSA-20261117` replaces `SITE-MACLIB-SYSA-20260501`, remove the old file from
   the corpus volume, set `INGEST_RETIRE_DOCS=SITE-MACLIB-SYSA-20260501` in `airgap.env` for that one run, then clear it. A
   missing file alone removes nothing: the run refuses ([the procedure with its checks](#retire-and-delete)).

##### What the re-embed means

A release that changes the extraction rules makes the whole index stale, PDFs included, and its agent refuses the old one:
follow [upgrade across a rules change](#upgrade-across-a-rules-change). Before that run, list the text files that ingest will
take:

```bash
find /work/corpus \( -name '.*' -o -name __MACOSX -o -name lost+found \) -prune \
  -o -type f \( -iname '*.md' -o -iname '*.txt' \) -print
```

Move out every file that is not a document, and each Markdown source that lies beside the PDF made from it, or the run stops
at `text_pdf_same_stem`.

### 4.6 Verification & Smoke Testing

These commands only read. They show that the deployed release is the one that answers, and that it finds something:

```bash
# After a deploy of a signed release, with a corpus ingested. The last line is the verdict.
sh scripts/airgap/prove.sh

# One search from inside the cluster, with words of your own if you like
sh scripts/tools/run-task.sh airgap:smoke
QUERY="IEA500I operator message" sh scripts/tools/run-task.sh airgap:smoke
```

[What `prove.sh` checks](deploy.md#prove). The [placement check](#placement-check) shows whether every copy of an index is
where it should be: run it before you accept a new one.

<a id="site-openshift-acceptance"></a>
#### Site OpenShift acceptance (before go-live)

These checks decide whether users may come in. Nothing proves them earlier, because the [release
gate](release-verification.md) has no OpenShift. Any failure stops the go-live and needs a fix in the release: never `anyuid`,
a disabled SCC, or a values file that only the site has.

Save the evidence before pods are replaced: ids, states, codes and digests, never Secrets, tokens, cookies or chat text. Where
a check needs rights beyond the namespace, the platform team gives the evidence; write down who gave it.

```sh
oc -n "$NAMESPACE" get pods -o custom-columns='NAME:.metadata.name,SCC:.metadata.annotations.openshift\.io/scc,UID:.spec.securityContext.runAsUser,GROUP:.spec.securityContext.fsGroup'
oc get namespace "$NAMESPACE" -o jsonpath='{.metadata.annotations.openshift\.io/sa\.scc\.uid-range}{"\n"}{.metadata.annotations.openshift\.io/sa\.scc\.supplemental-groups}{"\n"}'
```

| Check | Passed when |
|---|---|
| SCC and IDs | Every product pod and the finished ingest Job shows `restricted-v2` and IDs from the namespace's ranges. Where a pod's fields are empty, look at its containers or run `id` in it. |
| Images | The image checks of `prove.sh` pass for every enabled role ([what it compares](deploy.md#prove)). |
| Routes | No Route leads to the agent, Qdrant or OpenObserve. |
| Certificates | A browser and a command-line client accept the Route's certificate without a bypass. `rag-openwebui` is `reencrypt`, leads to the proxy's port 8443 and trusts the Service CA. |
| Agent port | `rag-agent:8080` and a pod's address answer from this namespace and fail from another one that is not listed. The pods stay Ready; with metrics on, the platform's scrape works. |
| Qdrant ports | 6333 works from an agent pod. 6333, 6334 and each peer's 6335 fail from a debug pod here and from another namespace. The placement check is healthy before and after one peer restarts. |
| z/OS bridge, if on | From an agent pod `rag-mcp-ftp:8081/healthz` answers and `/mcp` without the token gives 401; a debug pod reaches nothing. The `EgressIP` selects only `app: rag-mcp-ftp`. The [probe's receipts](deploy.md#zos-read-deploy) are kept. |
| Feedback, if on | From an agent pod `rag-feedback:8080/healthz` answers and a data request without the token gives 401. The ingest pod, a debug pod and another namespace reach nothing. |
| Goals, if on | From an agent pod `rag-goals:8080/healthz` answers and an order to `/orders` without the token is refused. Nothing else reaches the pod. |
| Site policies | `oc -n "$NAMESPACE" get networkpolicy` shows the release's policies, or `AGENT_NETWORK_POLICY=false` is a written decision. No other policy selects these pods and allows more: policies add up. |
| Outgoing traffic | A public IP address answers from each kind of pod at first, and no longer once the namespace denies all but DNS, Qdrant, OpenObserve, sign-in and gateway. Ingest, streaming, search, tracing and sign-in still work. |
| Image pulls | For an image that no node has, a pull from a public registry fails and a pull from the internal registry works. An image that is already on the node proves neither. |

##### Open WebUI go-live checks

The same rules hold for the front end, a gate of [ADR-0007](adr/0007-open-webui-docs-front-end.md) in brackets. [Its settings
and the AD FS client](deploy.md#docs-front-end) come first.

| Check | Passed when |
|---|---|
| IDs (R1) | `rag-openwebui` runs under `restricted-v2`; `id` in the container shows a user from the namespace's range and group 0. |
| Route (R3) | `rag-openwebui` is `reencrypt` with the host of `OPENWEBUI_HOST`, and no other Route leads to its Service. |
| Sign-in (R3) | An account of the allowed role comes in as `user`, an admin as `admin`; one without a role is refused (`/auth?error=...`). The [claims check](deploy.md#adfs-claims-check) passed before the deploy. |
| A role taken away (R3) | The steps below. |
| Models (V2) | Users and admins see only Rosetta's three answer levels: no other model, connection or tool. Sign-up and password login are refused. |
| Answer (V3) | A user's question streams to its end and shows its sources. `/healthz` and a direct `/v1/chat` still answer afterwards. |
| Outgoing traffic (R2) | From the pod, by IP address: the agent, DNS and the IdP answer; a public address, the API server, Qdrant, the gateway and a pod of another namespace do not. |
| Blocked paths (E1) | The loop under "Site acceptance" in [deploy.md](deploy.md#docs-front-end), run through the real Route, gives 403 for every path (400 for the null byte) and stores nothing. A chat still answers. |
| Storage (S1) | `oc -n "$NAMESPACE" get pvc rag-openwebui-data` shows `Bound`, `RWO` and a block storage class. |
| Backups (S3) | Their owner confirms: kept at most 30 days plus one backup cycle, no longer than `OPENWEBUI_RETENTION_DAYS`, and never outside the organisation. |
| Session (R3) | The session token ends after about 8 hours (`JWT_EXPIRES_IN` in the Deployment). |
| No copies of documents (V1) | The data directory has no vector store and nothing in `uploads/`. |
| Clean-up of chats (S2) | The state file of the chat-purge container shows `consecutive_failures` 0 and a recent `last_success`. |
| Switching off (K1) | After a deploy with `OPENWEBUI_ENABLED=false` its objects are gone, the claim is still there and the agent works. Switched on again, the next chat works. |

**A role taken away.** A change at the IdP counts only from the next sign-in:

1. Take a test user out of the role group and sign in again: refused, or `user` for an admin who is still in the user group.
2. Give a test admin a key for `/api/v1/functions`, take the admin out of every role group and sign in again. The sign-in is
   refused, but the key still works: this is a known limit.
3. Demote or delete that account in Open WebUI's admin page. Now the key is refused.
4. If that admin made the installer's `admin-api-key`, [replace it](deploy.md#docs-front-end).

### 4.7 Local Cluster Testing Standard (Kind + Local Registry)

Kind, a Kubernetes cluster inside Docker, runs the same scripts, images and charts as a site, with small sizes and one Qdrant
pod. Use it to try a change of the deployment. To set one up, with real models if you like, follow [the Kind
guide](local-kind.md); to accept a release, follow [the release gate](release-verification.md).

**It does not prove** OpenShift's SCC, Routes, Service CA or network isolation: those are [site
checks](#site-openshift-acceptance). Nothing made only for Kind may reach production: no mock model, no test gateway, no fixed
volume group.

The same test in CI, on published `main` ([exact recipe](../.github/workflows/e2e.yml)). It promotes nothing:

```sh
gh workflow run e2e.yml --ref main
gh run list --workflow e2e.yml --branch main --limit 5
# Set RUN_ID to the dispatched run, then wait and retain its diagnostics.
gh run watch "$RUN_ID" --exit-status
gh run download "$RUN_ID" --dir /path/outside/git/rehearsal-evidence
```

A cluster of your own needs its own cluster name, registry name and port. Never delete or reuse the cluster and volumes that
are kept for development. To look at yours, run `kubectl -n "$NAMESPACE" port-forward svc/rag-agent 8080:8080` and open
`http://localhost:8080/healthz`.

<a id="gap-fork"></a>
### 4.8 Air-gapped GitLab fork (ADR-0009)

The GitLab inside the gap holds a fork of this repository, with releases of its own if needed
([decision](adr/0009-gap-fork.md)). Where to go:

| To | Go to |
|---|---|
| bring the development tools in | [dev kit on Windows](runbooks/devkit-windows.md); its key is published with the [release record](release-record.md#sign-off-and-handoff) |
| run the bastion, the dev pod and runner jobs, and prove that they are kept apart | [`deploy/workspace/`](../deploy/workspace/contract.json) and the [isolation proof](deploy.md#workspace-isolation-proof), whose record goes to `gap/records/` |
| import an upstream release | `scripts/gap/import_release.sh` in the fork's clone (`--help`), with the [rules for a stop and a second run](adr/0009-gap-fork.md#4-release-import-procedure) |
| make a release inside the gap | [gap release runbook](runbooks/gap-release.md) |
| run the pipeline | [GitLab pipeline runbook](runbooks/gitlab-pipeline.md) |

---

## 5. Day-2 Operations & Maintenance

This chapter is for a site that runs: how to see that it is well, how to ask it by hand, and what to do when it is not.
Changing the release or the index is in the [runbook](#upgrade-and-recovery-runbook) and in [retire and
delete](#retire-and-delete).

### 5.1 Health Check API

`/healthz` says whether a pod can answer questions: 200 is well, 503 takes the pod out of service. `/livez` only says that the
process runs. A model endpoint that is merely slow takes no pod out ([time limits](agent.md#readiness-time)).

```bash
curl -s http://rag-agent.mainframe-rag.svc:8080/healthz
```

```json
{
  "status": "ok",
  "qdrant": true,
  "embed": true,
  "representation": "compatible",
  "rerank": null
}
```

| `representation` | Meaning | What to do |
|---|---|---|
| `compatible`, `record_only_drift` | The index fits this release | Nothing |
| `empty` | Nothing is ingested yet. The pod counts as ready, so that the first ingest can run | [Ingest](#45-corpus-ingestion) |
| `reembed_required`, `pending` | The index was built with another embedding model or other rules, or its rebuild did not finish | [Build it again](#upgrade-across-a-rules-change) |
| `legacy` | Data from before an index had a record of how it was built | [Move to a new collection](#upgrade-from-a-legacy-flat-collection) |
| `unknown` | The records in Qdrant cannot be read | Look at the Qdrant pods |

- **`503 qdrant_unready`** or `"qdrant": false`: look at the Qdrant pods and their volumes, first with
  `oc -n "$NAMESPACE" logs qdrant-0`.
- **`"rerank": false`**: the reranker does not answer. The pod stays in service and [questions go on without
  it](agent.md#rerank-failed). `null` means that reranking is off.
- **`serving_warning`** is there only when the index that answers has been marked for deletion ([what to
  do](#retire-and-delete)).

### 5.2 Agent Endpoints

With these requests you try the agent without Open WebUI; where [manuals are limited](deploy.md#manual-access-ask), sign them. [Fields, streams and error codes](agent.md) are its contract. From a
pod of the namespace the address is `http://rag-agent:8080`; from the bastion, forward the port first:

```bash
oc -n "$NAMESPACE" port-forward svc/rag-agent 8080:8080 &
URL=http://localhost:8080

# Search: ranked passages with their sources, without a model
curl -X POST "$URL/v1/search" \
  -H "Content-Type: application/json" \
  -d '{"query": "IEA500I IOSCMDS COMMAND REJECTED", "limit": 5}'

# One answer from the manuals
curl -X POST "$URL/v1/answer" \
  -H "Content-Type: application/json" \
  -d '{
    "query": "How do I resolve IEA500I command rejected?",
    "product": "z/OS",
    "version": "3.1"
  }'

# A chat; the caller sends the whole conversation each time
curl -X POST "$URL/v1/chat" \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "How do I resolve IEA500I command rejected?"}]}'
```

Add `?stream=true` to get an answer or a chat as it is written. `/v1/chat/completions` takes the same chat in the OpenAI form.

**`rosetta-ops`** asks the same for a script and tells by its exit code whether the answer was verified
([contract](agent.md#ops-cli)):

```bash
export ROSETTA_URL=http://localhost:8080
rosetta-ops health
rosetta-ops search "IEA500I" --product z/OS --version 3.1 --format json
rosetta-ops answer "How do I resolve IEA500I?" --stream --format json
echo $?   # 0 ok, 3 answer not verified, 4 unauthorized, 5 unavailable, 6 bad response
```

For an `https` address add `--ca-file <bundle>`. A key comes only from `ROSETTA_API_KEY` or a file, never from an argument.
Where the command is not installed, use `python -m rosetta.ops` with `PYTHONPATH=src`.

### 5.3 Common Troubleshooting Scenarios

Most refusals say themselves what to do. These do not:

| You see | What to do |
|---|---|
| `x509: certificate signed by unknown authority` from `skopeo` or an image pull | Install the registry's CA: on this host for `skopeo`, on the nodes for a pull. Check the name in the certificate. Never switch the check off. |
| `Multi-Attach error for volume` at `job/ingest` | Another pod still holds the corpus volume: delete that pod, or use a volume that many nodes may read. |
| `401 Invalid API key or JWT` after Qdrant was installed again | The agent still has the old key: `oc -n "$NAMESPACE" rollout restart deployment/rag-agent`, wait for it, then run smoke. |
| After going back, every question gives `503 representation_unavailable` and ingest stops with `invalid or unsupported build control record` | The index has a seal the older release cannot read; nothing is damaged. Install the newer release, set `INGEST_SEAL_SCHEMA=1`, publish once, go back ([steps](ingest.md#seal-schema-going-back)). |
| No space left in `airgap:pack` or `airgap:load` | Every pack leaves its tarball in `dist/`. Delete the older `qdrant-pdf-rag-<sha>.tar` files; keep the one that `dist/MANIFEST.txt` names. |
| `this checkout is a gap release`, `gap release rehearsal refused` or `the gap promotion marker (...) does not hold here` | A release made inside the gap runs only as a declared rehearsal or promotion ([steps 7 and 8](runbooks/gap-release.md)). Never edit `dist/gap-promotion.txt`. |

<a id="54-qdrant-632-topology-operations-issue-360"></a>
### 5.4 Qdrant topology operations

What you may do to the Qdrant peers, and what never. In the [layout of a site](deploy.md#collection-policy) every shard has a
copy on each of three peers. One peer at a time may be down: questions are still answered, but publish nothing new until every
shard is ACTIVE on three peers again.

<a id="placement-check"></a>**Placement check** (read-only, any time). Run it in a pod of the ingest image that is labelled
`app: ingest` ([network rule](deploy.md#qdrant-networkpolicy)) and has `QDRANT_API_KEY` from the Secret `qdrant-apikey`. Give
the pod this command in place of the image's own, which would start an ingest:

```bash
QDRANT_URL=http://qdrant:6333 QDRANT_SHARD_NUMBER=6 \
QDRANT_REPLICATION_FACTOR=3 QDRANT_WRITE_CONSISTENCY_FACTOR=2 \
  python3 /app/scripts/verify_placement.py --production \
    --peer-url http://qdrant-0.qdrant-headless:6333 \
    --peer-url http://qdrant-1.qdrant-headless:6333 \
    --peer-url http://qdrant-2.qdrant-headless:6333
```

Exit 0 is healthy, 1 is refused or not verifiable, 2 is a wrong call. With `QDRANT_COLLECTION=<data collection>` it checks an
index before its switch. `--allow-degraded` (never with `--production`) accepts the loss of one peer, to go on working and
never as an acceptance.

**Never**, because lost data has no other source than a new build:

- Never delete a collection or an alias by hand. Only the commands of [retire and delete](#retire-and-delete) do it, after
  their own checks.
- Never lower the number of copies or of confirmed writes, and never change the shard count of a collection that exists.
  Another shard count takes a new index.
- Never stop, wipe and restart a peer: the others refuse a new peer at its address while the old one still holds shards.
  Replacing a peer is not proven here; [build again](#recover-data) instead.

**Maintenance** goes one peer at a time. Before the next peer, the placement check passes and exact reads work on every peer:
a peer that comes back reports ACTIVE before its data is complete ([observed](records/2026-12-02-operations-observations.md)).

<a id="upgrade-and-recovery-runbook-issue-272"></a>
#### Upgrade and recovery runbook

The way from the release that serves now (A) to a new one (B), and back. `$KC` is `oc` or `kubectl`, `$NAMESPACE` the namespace.
Each release has its own workspace and its own `airgap.env`: run a command from the workspace that the step names, and never
mix them. The scripts call one built index
a generation. Steps 0 to 3 come before every upgrade. The release notes of B say which upgrade follows:

| The release notes of B | Take |
|---|---|
| do not ask for a new index | [upgrade without re-ingest](#upgrade-without-reingest) |
| say that every document is embedded again; also when you change `EMBED_MODEL`, `EMBED_MODEL_REVISION` or `DENSE_DIM` | [upgrade across a rules change](#upgrade-across-a-rules-change) |

**0. Look before you start.** Stop when one of these does not hold:

- `sh scripts/tools/run-task.sh airgap:validate` exits 0 in A's workspace.
- The [placement check](#placement-check) passes: every shard is ACTIVE.
- No ingest Job runs: `$KC -n "$NAMESPACE" get job ingest`.
- The snapshot volume of each peer has room for one more copy of the index ([arithmetic](deploy.md#sizing-note)).

**1. Snapshot every peer and copy the files off the cluster.** A snapshot holds only the shards of its own peer and lies in the
same cluster as the data. `G` is the data collection that `sh scripts/airgap/generations.sh list` shows as `LIVE` (`physical`). The key is the
writer key: do not print it.

```sh
G=<physical>
(
set -eu   # the first error ends the block, before SNAPSHOTS.sha256 is written
: "${G:?is empty}"
KEY=$($KC -n "$NAMESPACE" get secret qdrant-apikey -o jsonpath='{.data.api-key}' | base64 -d)
for peer in 0 1 2; do
  $KC -n "$NAMESPACE" port-forward "pod/qdrant-$peer" 6333:6333 >/dev/null & pf=$!
  trap 'kill "$pf"' EXIT
  sleep 3
  curl -fsS -H "api-key: $KEY" -o "$G-peer$peer.aliases.json" http://127.0.0.1:6333/aliases
  for c in "$G" "${G}__completions"; do
    name=$(curl -fsS -X POST -H "api-key: $KEY" "http://127.0.0.1:6333/collections/$c/snapshots" \
      | python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["name"])')
    curl -fsS -H "api-key: $KEY" -o "$c-peer$peer.snapshot" \
      "http://127.0.0.1:6333/collections/$c/snapshots/$name"
  done
  kill "$pf"; trap - EXIT
done
sha256sum "$G"*-peer*.snapshot > SNAPSHOTS.sha256   # keep with the commit of the bundle and the aliases
)
```

Without a new `SNAPSHOTS.sha256` there is no backup: correct the error and run the block again. Copy the six files off the
cluster and run `sha256sum -c SNAPSHOTS.sha256` there: a copy that was not checked is no backup. Do it before the next ingest: with [`INGEST_DROP_OLD_SNAPSHOTS`](deploy.md#drop-old-snapshots) on, that one deletes the data snapshots
in the cluster. The files contain the text of the manuals, so store them like the corpus and never in git. That a whole index can
be restored from them is not proven here ([recovery boundary](deploy.md#distributed-recovery)): the sure way back is a new index
from the documents.

**2. Prove that a copy can be restored,** once before you rely on it and never over the source. On a scratch Qdrant, restore
both files of one peer into new collection names. Compare the number of points, some exact searches, some texts and vectors,
and the whole `__completions` collection with the source. Then delete the scratch collections. Data without its
`__completions` collection is no recovery.

**3. Prepare B.** Make a new workspace with [`bootstrap.sh`](#42-transfer--automated-bootstrap) from B's signed bundle; never
update A's. Then:

- Copy A's `airgap.env` and leave `IMAGE_SHA` empty. `airgap:validate` names every key that B no longer takes, and what it now
  needs: a decision about Open WebUI, for example, or [the groups that may use a live tool](deploy.md#tool-groups).
- *When A has Team models,* do [one agent](deploy.md#one-agent) first: eight keys go, and the sign-in needs its CA in
  `OPENWEBUI_IDP_CA_FILE`. Without it nobody can sign in. `airgap:validate` and `airgap:deploy` only warn; check f of `prove.sh`
  finds it, after the deploy.
- *When A runs [goals](deploy.md#goals-earlier),* let the tasks finish or stop them before the upgrade: B may not go on with them.
- Read the default changes in B's release notes and in [deploy.md](deploy.md#default-changes-1274): each has the line that keeps
  the old behaviour. Set `LLM_MAX_MODEL_LEN` to the window that your model server serves when that is less than 262144.
- Keep the way back: A's workspace, A's `airgap.env` and A's image tags in the registry.
- When B brings a new version of Open WebUI, run the [copy-out](deploy.md#owui-copy-out) right before B's deploy: the first start
  changes the database, and A's Open WebUI cannot start on it afterwards.
- Keep the `ingest-work` volume. It holds the record of what is ingested.

<a id="upgrade-without-reingest"></a>
##### Upgrade without re-ingest

B serves the index that A built. Do not use `airgap:pipeline` here: with `CORPUS_PVC` set it also runs an ingest. From B's
workspace:

```sh
sh scripts/tools/run-task.sh airgap:validate   # go/no-go line below
sh scripts/tools/run-task.sh airgap:load
sh scripts/tools/run-task.sh airgap:deploy
sh scripts/airgap/prove.sh   # last line: "PROVED ..." under its receipt, or "NOT PROVED: stopped at <check>"
```

- **Go on after `airgap:validate`** only when it exits 0 and prints
  `==> Stored layout: mainframe_manuals is an alias with a build-bound publication` and nothing more on that line. When the line
  goes on with `built under other extraction rules`, take the other upgrade. Validate changes nothing.
- **After the deploy** the last line of `prove.sh` is `PROVED`, or the release is not accepted. While pods are still being
  replaced it says `NOT PROVED`: wait and run it again. Then do step 6.
- **With Splunk, GitLab or z/OS tools on,** nothing needs a restart. The agent offers the tools of each source within a minute after its
  pod is Ready. Check g of `prove.sh` waits for that up to 90 seconds; a source that it names then does not answer.
- `sh scripts/airgap/apply.sh` can take the place of the deploy and the proof: it shows what will change and asks first
  ([one command](deploy.md#one-command)).
- Each of these commands can be repeated. **The way back** is step 4.

##### Upgrade across a rules change

B's agent refuses an index that was built under other extraction rules or with another embedding model. So B's index is built
first, while A answers. The switch to it and B's deploy follow in one short step, when you are at the console.

Before the build:

- Make room: at the end Qdrant holds A's index and B's. Dispose of what `sh scripts/airgap/generations.sh list` shows as
  `disposable` ([how](#retire-and-delete)); A's own stays.
- The corpus holds the same documents as before. Take out text files that are no documents ([list them](#what-the-re-embed-means)).
  Do not move a manual to another folder: its labels change with the folder, and the run refuses. Retire it and add it again
  afterwards.
- Choose quiet hours: every question uses the embedding endpoint that the build keeps busy. `INGEST_WORKERS=1` keeps chat quicker
  and the build longer. With an A from before 2026-12-23 look at `$KC -n "$NAMESPACE" get pods -l app=rag-agent` in the first minutes:
  its pods can drop out while the endpoint is slow.
- Try it first in a test namespace: a folder of 20 to 30 manuals shows as much as the whole corpus.
- Work in a session that survives a disconnect.

```sh
# B's workspace; in airgap.env: INGEST_REINGEST=true, CORPUS_PVC=<pvc>,
# INGEST_HOLD_BEFORE_SWITCH=true, and no INGEST_TIMEOUT line (or at least 86400)
sh scripts/tools/run-task.sh airgap:validate
sh scripts/tools/run-task.sh airgap:pipeline   # the build: ends HELD, nothing deployed
# later, at the console: remove INGEST_HOLD_BEFORE_SWITCH (keep INGEST_REINGEST=true)
sh scripts/tools/run-task.sh airgap:pipeline   # the short step: switch, then B's deploy
```

- **The build** ends with `HELD before the switch`. A answers meanwhile, for as long as you like. Running it again embeds nothing.
- **Until the switch** change nothing under the corpus and run no ingest from A's workspace. A message of A's ingest suggests
  removing the publish state file: do not, it throws the build away.
- **The short step** embeds nothing. It reads the corpus and the new index once, takes a snapshot of A's index unless
  [`INGEST_DROP_OLD_SNAPSHOTS`](deploy.md#drop-old-snapshots) is on, moves the alias and deploys B. Until B's first agent pod is Ready, users read "The documentation index is not available right now. Retry later."
- **In one run:** without `INGEST_HOLD_BEFORE_SWITCH` the first pipeline builds, switches and deploys. When its deploy fails,
  nobody gets an answer until someone acts: use it only for a short build with you at the console.
- **Open WebUI:** B's deploy replaces its only pod. Until the new one is Ready its page shows an error (`502` or `503`).
- **Fewer embeddings:** `INGEST_DENSE_REUSE=reuse` (off by default) keeps the stored vector of every chunk whose text did not
  change ([dense reuse](deploy.md#dense-reuse)).

When it stops:

| You see | Who answers | Do |
|---|---|---|
| `E_REEMBED_NOT_DEPLOYED` | A | With exit 124 only the launcher stopped waiting: look whether `job/ingest` still runs. Else correct the cause and run the same pipeline again: it goes on where it stopped |
| `publish state records staging … for different inputs` | A | The corpus or a setting is not the one of the build. Put it back, or [remove the build](#remove-an-unpublished-build) and start again |
| `E_DEPLOY_AFTER_SWITCH`, or your session was lost after the switch | nobody | Correct the cause and run the same pipeline again with the same `airgap.env`: it deploys B and embeds nothing. If that takes time, first step 3 of [going back](#going-back): A's pods that still run answer again. Later go [forward](#retrying-after-going-back) |

Afterwards, with B serving:

1. Remove `INGEST_REINGEST` from `airgap.env`. To embed everything again on purpose later, run one ordinary ingest first and then
   one with the key.
2. Run `sh scripts/airgap/prove.sh` and do step 6.
3. Never run A's ingest again. It copies B's index before it refuses, and blocks B's next ingest until you
   [remove the copy](#remove-an-unpublished-build).
4. A's index stays: it alone is the way back. A snapshot of it for each run that reached the switch stays too, unless
   [`INGEST_DROP_OLD_SNAPSHOTS`](deploy.md#drop-old-snapshots) is on, but nothing needs it. Both can go when a later index has
   replaced B's ([retire and delete](#retire-and-delete)).

<a id="going-back"></a>**Going back to A.** The alias moves before A's deploy, because A's agent refuses B's index and would never become Ready.
When nobody gets an answer already, do step 3 before step 2.

**With [limited manuals](deploy.md#manual-access), an A that does not know `MANUAL_ACCESS_FILE` opens every document to every user,** and
nothing refuses it. Before step 3 [take the service away from the limited groups](deploy.md#manual-access-off).

1. No ingest Job runs.
2. When B names [authors of site tools](deploy.md#site-tool-drafts-off), an admin first takes the permission for API keys from their group in Open WebUI. The next `try` then says that the key is refused.
   When B had brought OpenObserve v1.2.0 and A has v1.1.2, give it [a volume that A can read](deploy.md#openobserve-going-back)
   now, while B still answers. When B had brought a new version of Open WebUI, run its [restore](deploy.md#owui-restore).
3. From B's workspace, with the name that the pipeline printed (else the newest `RETAINED` line of `generations.sh list`):
   `sh scripts/airgap/retire_legacy.sh --rollback --confirm mainframe_manuals --to <A's generation>`
4. At once, from A's workspace: `sh scripts/tools/run-task.sh airgap:deploy`. From step 3 until A's first Ready pod nobody gets an
   answer.

Without a running agent pod, open `$KC -n "$NAMESPACE" port-forward svc/qdrant 16333:6333` in a second session and add
`--qdrant-url http://127.0.0.1:16333` to step 3. Add no documents while A serves again: its ingest refuses and changes nothing.

<a id="retrying-after-going-back"></a>**Forward to B again.** B's index is kept, so nothing is embedded.

1. Remove `INGEST_REINGEST` from B's `airgap.env`: with it, an ingest would embed the whole corpus once more.
2. From B's workspace run the command of step 3 above with `--to <B's generation>`, the one that B's `airgap:deploy` names when it
   refuses.
3. From B's workspace: `sh scripts/tools/run-task.sh airgap:deploy`.

After each move of the alias `DENSE_QUANTIZATION` must name the form of the index that serves now, or the next ingest builds one
more ([forms](deploy.md#dense-quantization)).

<a id="distrusted-reuse-build"></a>**When you distrust an index built with `INGEST_DENSE_REUSE=reuse`** (`sh scripts/airgap/generations.sh list
--format json` shows `dense_reuse` for it), build one with every vector new. Qdrant needs room for a third index. While B serves,
from B's workspace:

1. Run one ordinary `airgap:ingest` without `INGEST_REINGEST`. It embeds nothing and closes the last re-embed.
2. Set `INGEST_REINGEST=true` and `INGEST_DENSE_REUSE=fresh` and run `airgap:ingest` again. It builds the new index and switches.
3. Remove `INGEST_REINGEST`.

To let A serve meanwhile, [go back to A](#going-back) first. Then do step 2 from B's workspace with
`INGEST_HOLD_BEFORE_SWITCH=true` as well, so that the run ends with `publish_held` and does not switch while nobody is there.
Remove the hold key, run `airgap:ingest` again and at once `airgap:deploy`, because A answers nothing after the switch. Then
remove `INGEST_REINGEST`.

##### Steps 4 to 6: go back, recover, accept

**4. Back to A on the same index,** after an upgrade without re-ingest. First finish an ingest of B that stopped halfway (the first
line of `generations.sh list` says `sidecar present`), or [remove its build](#remove-an-unpublished-build): if A does not know the
version of its state file, every ingest of A stops with `unrecognized publish state`. Heed the warning and do step 2 of
[going back](#going-back). Then, from A's workspace, with A's own `airgap.env`, `sh scripts/tools/run-task.sh airgap:deploy`. A deploy never moves data back and
never changes a volume. When B built its own index, use all of [going back](#going-back).

<a id="restart-after-going-back"></a>**With live tools on, restart the agent after going back,** by either way, once the pods of the sources are Ready:
`oc -n "$NAMESPACE" rollout restart deploy/rag-agent`. This holds for a release that does not ask
[late sources](agent.md#what-a-turn-is-offered) again: it reads the tool lists only when it starts, and offers no live tool when one source
did not answer then.

With goals on, the deploy and `prove.sh` of an earlier release can end with `internal: no verified digest for goals` (the task
says exit 201). That is a fault of their last check: everything is applied, and A serves. Look that every pod is Ready, ask a
question, and [restart the agent](#restart-after-going-back) when live tools are on.

<a id="recover-data"></a>**5. Data is damaged or lost.** Write down when the downtime began.

| What is lost | Do |
|---|---|
| The index that serves, while an older one is whole | Move the alias to a `RETAINED` index of `generations.sh list` and deploy the release that built it, as in [going back](#going-back). Never to a `RETIRING` or `RETIRED` one: its data is being deleted or gone |
| The storage of a peer, or every index | Build again from the original documents: empty volumes, `airgap:pipeline` with `CORPUS_PVC`, then steps 0 and 6. Restoring all peers from snapshots is not proven here |
| The `ingest-work` volume | Questions are still answered, but an ordinary ingest refuses (`fails verification … operator intervention required`). Run one with `INGEST_REINGEST=true`: it embeds the whole corpus again |

**6. Accept what serves now.** The [placement check](#placement-check) passes. Then, from the workspace of the release that serves
now:

```sh
sh scripts/airgap/prove.sh
```

A release without `prove.sh` runs `sh scripts/tools/run-task.sh airgap:smoke` instead. Then read some documents exactly on every peer,
do what the receipt [leaves to a person](deploy.md#prove), and write down the downtime, the `PROVED` line with its receipt and the
checksums of the snapshots.

##### Qdrant version and volumes

**A new Qdrant version** comes with a release. Data can be read across one minor version only, so take one minor version at a time,
the latest patch of each. Take step 1's snapshot first. Only one peer may be down at a time: wait until every shard has recovered
before the next, and see at the end that every peer reports the new version. The old image cannot read data that a newer minor
version wrote: the way back is the snapshot in an empty cluster
([more](../.agents/skills/qdrant-version-upgrade/SKILL.md)).

**A larger Qdrant volume** needs a StorageClass with `allowVolumeExpansion: true`. Patch each claim, `qdrant-storage-qdrant-N` and
`qdrant-snapshots-qdrant-N`:

```sh
$KC -n "$NAMESPACE" patch pvc qdrant-storage-qdrant-N -p '{"spec":{"resources":{"requests":{"storage":"<new>"}}}}'
```

Wait until `FileSystemResizePending` is gone; a pod may need a restart. Leave `QDRANT_DATA_SIZE` and `QDRANT_SNAPSHOT_SIZE` at the
sizes of the first installation, because the deploy refuses other values. Do not delete the StatefulSet: validate and deploy then
refuse too. A volume never shrinks.

**Not run on OpenShift yet, as far as this repository records:** the snapshot with its copy off the cluster, the restore, the
rollback, a Qdrant minor version and a larger volume. Rehearse each one at the site before you rely on it. On Kind an upgrade
without a new index and its rollback
[passed](records/2026-12-02-operations-observations.md#upgrade-rollback-and-re-upgrade-without-a-new-index).

<a id="upgrade-from-a-legacy-flat-collection-issue-1070"></a>
#### Upgrade from a legacy flat collection

What to do when `airgap:validate` or `airgap:deploy` refuses the way the index is stored. Both look at it through a running agent
pod, before they change anything.

| Code | Meaning | Do |
|---|---|---|
| `E_LEGACY_COLLECTION`, `E_ROLLED_BACK` | The index has the layout of release d53595e, without an alias. This release cannot move it | Run the migration of release 5bdf0ece from that release's workspace, by its runbook, then upgrade from there. From release 2cd8f67d on a direct upgrade works ([ADR-0021](adr/0021-retire-flat-collection-migration.md)) |
| `E_LAYOUT_UNVERIFIED` | No running `rag-agent` pod could read Qdrant, or Qdrant's StatefulSet is gone | Bring one agent pod of the release that serves to Ready, or the StatefulSet back, and repeat |
| `E_UNBOUND_PUBLICATION`, `E_NO_CONTRACT` | The alias names an index without its complete records | Move the alias to a `RETAINED` index as in [going back](#going-back). With none left, [build again](#recover-data) |

<a id="retire-and-delete"></a>
### 5.5 Retire documents and delete vectors

How to take a document out of search, and how to delete what is stored of it. Never just delete a file from the corpus volume
and run an ingest: the run refuses. There are two different ends:

- **Not served:** no search, answer or list of sources returns the document. Paths 1 to 3, without an outage.
- **Not stored:** no Qdrant file on the cluster holds its text. Path 5, which takes more runs.

| You want to | Path |
|---|---|
| Stop serving a whole document | 1 |
| Stop serving one revision, because the new one comes from another folder or with other labels | 2 |
| Replace a document by a changed file at the same path, or by a reissue with a new form number | 3 |
| Free the storage of old indexes and their snapshots | 4 |
| Remove the text from storage too | 1 or 2, then 5 |

#### The checks

Three read-only checks from the bastion. After a switch wait five seconds first: the agent looks which index serves only that often.

**Check S (sources)** lists the documents of the index that serves. Give one document id, or none for all.

```sh
oc -n "$NAMESPACE" exec -i deploy/rag-agent -- python3 - SITE-DOC-ID <<'EOF'
import json, os, sys, urllib.parse, urllib.request
from rosetta.tools.signed import signed
base = os.environ.get("AGENT", "http://localhost:8080")
want = sys.argv[1] if len(sys.argv) > 1 else None
cursor, n = None, 0
while True:
    q = {"limit": "50"} | ({"cursor": cursor} if cursor else {})
    url = base + "/v1/sources?" + urllib.parse.urlencode(q)
    with urllib.request.urlopen(urllib.request.Request(url, *signed(url)), timeout=30) as r:
        page = json.load(r)
    if cursor is None:
        print("BUILD", page["build_id"])
    for s in page["sources"]:
        if want in (None, s["doc_id"]):
            n += 1
            print("SOURCE", s["doc_id"], s["source_revision"], "chunks", s["chunk_count"])
    cursor = page["next_cursor"]
    if cursor is None:
        break
print("TOTAL", n)
EOF
```

**Check Q (search)** counts the hits of one document. Search for a few words that only this document has, and keep them out of
tickets.

```sh
oc -n "$NAMESPACE" exec -i deploy/rag-agent -- python3 - "a few words" SITE-DOC-ID <<'EOF'
import json, os, sys, urllib.request
from rosetta.tools.signed import signed
url = os.environ.get("AGENT", "http://localhost:8080") + "/v1/search"
words, doc = sys.argv[1], sys.argv[2]
req = urllib.request.Request(url, *signed(url, {"query": words, "limit": 40}))
with urllib.request.urlopen(req, timeout=30) as r:
    hits = json.load(r)["hits"]
print("HITS", len(hits), "FROM", doc, sum(h["doc_id"] == doc for h in hits))
EOF
```

**Check G (generations)** is `sh scripts/airgap/generations.sh list`: one line per index with its `build` id, its collection
(`physical`), points and snapshots. `LIVE` serves, `RETAINED` served before, `SEALED` was built and never switched to, `RETIRED` has
been deleted, `NOT_MANAGED` has no build record. The line ends with `disposable` or with why it is protected.

#### Path 1: stop serving a whole document

1. Run Check S without an id and keep the output. Run Check Q for the document.
2. Move the file out of the corpus volume. Do not run an ingest yet.
3. In `airgap.env` set `INGEST_RETIRE_DOCS=<doc id>` (several: with commas) and run
   `sh scripts/tools/run-task.sh airgap:ingest`. The log, `oc -n "$NAMESPACE" logs job/ingest`, shows `"action":"publish_retire"`
   with `"removed":{"<doc id>":1}` and then `"action":"publish"` with the new collection. Nothing is embedded when nothing else
   changed.
4. Remove `INGEST_RETIRE_DOCS`. If it stays, the next run refuses with `has no approved history`.
5. Check S for the document ends with `TOTAL 0` and Check Q with `FROM <doc> 0`. Check S without an id shows every other document as
   before.
6. Run `airgap:ingest` once more: `"result":"already_live"`, and nothing is written.

**A file that comes back is served again,** and nothing refuses it: the log only has a line `retired_document_returned`. Keep the file
out of every copy of the corpus, and run Check S after a restore.

**Take it back.** Before the switch: with `INGEST_HOLD_BEFORE_SWITCH=true` in step 3 the run ends with `publish_held` and the document
is still served. To go on, remove only the hold key and run again. To give up, [remove the held build](#remove-an-unpublished-build),
put the file back and run an ordinary ingest. After the switch: put the file back and run an ordinary ingest. Never use
`retire_legacy.sh --rollback` for this: it serves the document again, and every later ingest refuses.

**What stays stored:** the index before and any snapshot of it, the text in the files of the new index
([path 5](#path-5-gone-from-storage-too)), and the id, title and checksum of the document in the control records.

#### Path 2: stop serving one revision

For a document id whose new revision comes from another folder or with other labels.

1. Run Check S for the document and copy the old revision: the text after the document id, for example `ibm|z/os|3.1|<sha256>`.
2. Move the old file out and put the new one in its folder. Both at once refuse with `revision collision`.
3. Set `INGEST_RETIRE_DOCS='<doc id>@<old revision>'`, in single quotes because of the `|`, and run `airgap:ingest`.
4. Remove the key. Check S shows one line for the document, with the new revision. Then do step 6 of path 1.

When the inventory on `ingest-work` was lost, set `INGEST_AUTHORIZE_FROM_CATALOG=true` too for that run. To take it back, swap the
files back and retire the new revision in one run.

#### Path 3: replace a document in place

Run an ordinary ingest, without a key: it removes the old revision, or the old document id, in the same run. What stays stored is
the same as in path 1.

#### Retire in a rules-change rebuild

To retire documents in an [upgrade across a rules change](#upgrade-across-a-rules-change), run Check S and Check Q before it, move the
files out and set `INGEST_RETIRE_DOCS` beside `INGEST_REINGEST=true`; keep both until the switch, then do steps 4 to 6 of path 1. The new
index never holds the retired text, so path 5 then needs one more index and not two. To give a held build up,
[remove it](#remove-an-unpublished-build), put the files back and build again with `INGEST_REINGEST=true`.

#### Refusals and recovery

A refusal fails the ingest Job with one last log line; search keeps the index it has. These need more than the line says:

| Last log line contains | Do |
|---|---|
| `refused_before_embedding` | See [below](#refused-before-embedding) |
| `unmarked residue detected`, or `representation migration incomplete: N completion marker(s) remain` | A served document is missing from the folder and is not retired. [Remove the build](#remove-an-unpublished-build), then put the file back or retire it, and run again |
| `publish state records staging …` | An earlier run did not finish. Give it the files and the `INGEST_RETIRE_DOCS` that it had, and it goes on. Or [remove the build](#remove-an-unpublished-build). Do not only delete the state file: the collections would stay |
| `has no approved history` | The id is wrong or already retired, or the key was left in. Look with Check S and remove the key |
| `still present in the walked corpus` | The file is still in the folder, perhaps under another name. Move it out |
| `exists from an unrecorded unfinished build` | [Remove the build](#remove-an-unpublished-build) and run again |
| `stored build content does not match its seal` | The stored index changed after it was finished. Not published yet: [remove it](#remove-an-unpublished-build) and ingest again. The serving index: search goes on, and the next ingest with a changed document repairs it, but embeds every document, like a full build |

After a run that was killed, run the same ingest again: it goes on where it stopped.

<a id="refused-before-embedding"></a>
**Refused before embedding.** The ingest looks first for what would make its end refuse, and then stops with
`refused_before_embedding` before it embeds or writes anything. Above the last line of the log
(`$KC -n "$NAMESPACE" logs job/ingest`) stands one line per reason; it names the document or file, and its `do` says what to change. Correct
all of them, then run the same ingest again.

- **Look at the folder first.** `not_in_folder` for many documents mostly means that the folder is not mounted or not complete. Retire
  nothing while files are missing by accident.
- **`other_labels`** means that the file moved to a folder with another vendor, product or version. Move it back, or retire the stored
  revision in this run: the document is then stored with its new labels.
- **`file_refused` without an `error`:** run the same ingest again first, because a file share can fail for a moment.
- **`settings`** is about the copies and peers of Qdrant ([policy](deploy.md#collection-policy)).
- **`INGEST_RETIRE_DOCS='<document id>@<revision>'`** stands in `do` as `airgap.env` takes it. Keep the single quotes; join several entries
  with commas inside one pair. Copy an id or revision with letters outside ASCII from Check S. Remove the key after the run.
- **`An unfinished build is recorded: abandon it first`** means: [remove that build](#remove-an-unpublished-build).

<a id="remove-an-unpublished-build"></a>
**Remove a build that was never published** (proposed). An ingest that was refused, stopped, or held and given up leaves a build that
nothing serves and that takes the room of an index. Check G says of it `dispose-unpublished removes it`, or
`the publish state records it: the next ingest finishes it`; such a one can be given up in the same way.

1. `sh scripts/airgap/generations.sh dispose-unpublished --collection <name>`, with the name from Check G, prints what goes and
   `PLAN DIGEST <digest>`. It changes nothing.
2. Run it again with `--execute --plan-digest <digest>`. The agent stays up. The last line is
   `DONE <name> is removed; the serving build and every published one are as they were`. After a run that stopped, begin again at 1.
3. Run the next ingest with the files and keys that you want. The removed build cannot be brought back.

`E_SIDECAR` means that the publish state cannot be read (Check G: `sidecar unreadable`). Ask first whether another release wrote it.
Otherwise delete the finished `job/ingest`, start a pod that mounts the claim `ingest-work`, delete `publish-<alias>.json` there, delete
the pod, and begin at 1.

#### Path 4: free the storage of old generations

Every ingest that switches keeps the index before it and, unless [`INGEST_DROP_OLD_SNAPSHOTS`](deploy.md#drop-old-snapshots) is
on, a snapshot of that index. Delete them one by one, when no ingest runs.

1. In Check G choose a `RETAINED` line that ends with `disposable`. The newest `RETAINED` one is always protected (`KEEP_N`).
2. Only its snapshots, those made by hand too, without an outage:
   `sh scripts/airgap/generations.sh dispose-snapshots --build-id <uuid>` prints the plan; add `--execute` to do it. The index
   stays as a way back.
3. The whole index: `sh scripts/airgap/generations.sh dispose --build-id <uuid>` prints the plan and `PLAN DIGEST <digest>`. Run it
   again with `--execute --plan-digest <digest> --recovery-ref <ticket>`. **Outage:** the agent is stopped while this runs and
   started again after it ([how](deploy.md#data-disposal-launcher)). The last line begins with `DONE build <uuid> is retired`.
4. Check G shows `RETIRED`, and Check S and Check Q work as before.

There is no way back after `--execute`. If it is interrupted, run the same command again; after a kill first remove its
[change lock](deploy.md#change-lock). The control records stay: ids, titles and checksums, never text. Codes of a refusal:
[data disposal](ingest.md#data-disposal).

#### Path 5: gone from storage too

Paths 1 and 2 copy the index and delete the points of the document from the copy. Qdrant keeps deleted text in the files of that
copy, and every older index still holds it. So the retiring index and every one before it must go, and because the newest
`RETAINED` one is protected, two more indexes must be built first.

1. Finish path 1 or 2 and write down the `BUILD` line of Check S: the retiring build.
2. Set `INGEST_COPY_SERVER_SIDE` to `false`, or remove it, for every run of this path: that kind of copy carries deleted text along
   ([server-side copy](ingest.md#server-side-copy)).
3. Build an index: an ordinary ingest with any other change of the corpus, or one with `INGEST_REINGEST=true`, which embeds
   everything. An unchanged corpus builds nothing.
4. Build one more in the same way. After an `INGEST_REINGEST` run, first run one ordinary ingest without the key. Not needed when the
   document was retired in a [rules-change rebuild](#retire-in-a-rules-change-rebuild).
5. Dispose of every `RETAINED` index that is `disposable`, as in step 3 of path 4.
6. [Remove every build that was never published](#remove-an-unpublished-build), then run an ordinary ingest: `already_live`.
7. **It is done only when** Check G shows the retiring build and every build before it as `RETIRED`, and no `SEALED` and no `NOT_MANAGED`
   line. Only a retiring build from a rules-change rebuild may stay.

**Other places still hold the document:** its id and title in the control records and the ingest inventory; Open WebUI chats and
[rated answers](adr/0005-answer-feedback-data-boundary.md) that quoted it; the cache of context notes beside the inventory when
`CONTEXTUAL_EMBED_ENABLED` was on; and every copy of the corpus volume.
