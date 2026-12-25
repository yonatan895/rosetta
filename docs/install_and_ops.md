# Rosetta: Installation, Deployment & Operations Guide

This guide provides end-to-end instructions for installing, configuring, deploying, and operating the **Rosetta** system in both local development environments and air-gapped OpenShift clusters.

---

## 1. System Overview & Boundaries

Rosetta is a citation-first retrieval-augmented generation engine designed for ~100 GB of born-digital mainframe PDF manuals.

```
┌──────────────────────────────────────────────────────────────────┐
│ Air-Gapped OpenShift Cluster                                     │
│                                                                  │
│  ┌──────────────┐   Upsert Batch    ┌─────────────────────────┐  │
│  │ Ingest Job   │──────────────────▶│ Qdrant Cluster          │  │
│  │ (One-Shot)   │                   │ 3 Replicas / RWO Block  │  │
│  └──────┬───────┘                   └────────────▲────────────┘  │
│         │ Read PDFs                              │ Query (gRPC)  │
│  ┌──────┴───────┐                   ┌────────────┴────────────┐  │
│  │ Corpus PVC   │                   │ Agent Service           │  │
│  │ (Read-Only)  │                   │ (FastAPI / No GPU)      │  │
│  └──────────────┘                   └────────────┬────────────┘  │
│                                                  │ Outbound HTTP │
│                                     ┌────────────┼────────────┐  │
│                                     ▼            ▼            ▼  │
│                                vLLM Embed     vLLM Chat    Splunk│
│                                (Dense)        (Reasoning)  (REST)│
└──────────────────────────────────────────────────────────────────┘
```

### Key Operational Rules
- **Air-Gap Image Factory:** The air-gap environment never builds images. Connected `main` builds container images with the locked wheels installed and BM25 weights baked in, tagging them with the full 40-character Git SHA.
- **Data Storage:** Qdrant persistent volumes **must** use RWO block storage (NFS-looking `STORAGE_CLASS` values are refused; the snapshot storage class falls back to it but is refused separately when NFS-looking).
- **Inference Separation:** The platform team owns the model servers and gateway. Agent and ingest consume its authenticated HTTP endpoints; this product does not deploy that tier.

---

## 2. Prerequisites

### Local Development
- **Operating System:** Linux / WSL2 (linux-amd64 pinned Task artifact)
- **Python:** CPython **3.14 GIL** (`python3.14 --version`). Do not use free-threading (`3.14t`).
- **Container Runtime:** Docker or Podman (for running integration simulation tests).
- **Tools:** `git`, `curl`, POSIX shell, `tar`, `sha256sum`; the pinned Task runner is installed explicitly below.

### Disconnected / Air-Gapped Bastion
- **Bastion pod:** from the fresh install on (ADR-0009 §8) the bastion is the
  `mfr-bastion` pod on the dev workspace image, which carries the tools below
  at their pins. Create it from the signed dev kit with
  [`docs/runbooks/devkit-windows.md`](runbooks/devkit-windows.md); see
  [air-gapped GitLab fork](#gap-fork).
- **Host runner:** signed bundle bootstrap installs verified Task into `.tools/bin/task`; no Make, preinstalled Task, Go, application Python or internet is needed for bootstrap. Keep `git`, POSIX shell, `tar`, `sha256sum` and `openssl` available for its verification steps.
- **OpenShift Client:** `oc` (v4.12+) or `kubectl`.
- **Helm:** checksum-pinned **4.3.0**, as used by [the deployment workflow](../.github/workflows/e2e.yml); the launcher requires Helm 4. Transfer the verified client with the operator tools. Both `charts/rosetta` and `charts/qdrant-1.19.2.tgz` are local; do **not** run `helm repo add` in the air gap.
- **Rendering:** host `python3` with its standard library and the `yaml` module (PyYAML) for release-value serialization, render and ownership checks. Bootstrap itself does not require Python; load and deployment do. With a [models file](deploy.md#models-file), a site map or a [limits file](deploy.md#limits-file) every stage that reads the operator configuration needs both. No application packages or runtime dependency downloads are needed on the bastion.
- **Image Tooling:** `skopeo` (for loading the bundle's `oci-archive` image members into the internal registry). skopeo ignores `TMPDIR` for `oci-archive` and uses `/var/tmp` unless `--tmpdir` is given: add `--tmpdir /work/tmp` to `SKOPEO_ARGS` when `/var/tmp` is not writable. `load.sh` checks that directory (exists, writable, room for the largest member) before the first push. Let a restrictive `--policy` file admit the `oci-archive` transport ([image format](deploy.md#bundle-image-format)).
- **Cluster Permissions:** Access to create/manage workloads in the target namespace with `restricted-v2` SCC.

---

## 3. Local Development & Simulation Workflow

For the release rehearsal with both real models, use
[release-verification.md](release-verification.md). It owns the pinned model
views, gateway, TLS registry and Kind cluster setup and the local sizing.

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

Fresh-machine heavylift to budget for: the venv install, the BM25 download above, the Qdrant image pull on first `sh scripts/tools/run-task.sh qa:sim`, and the `vllm-openai` pull on first `sh scripts/tools/run-task.sh local:llm` (or `local:embed` / `local:rerank`) (the pinned `v0.28.0` image is ≈29 GB). The `HF_TOKEN` path in §3.6 additionally needs gated-repo approval (e.g. Gemma) before the token works — request access first.

### 3.2 Code Quality & Unit Tests

`sh scripts/tools/run-task.sh qa:check` runs Ruff, mypy and the unit suite in
that order and stops at the first failure. Run one step alone with `qa:lint`,
`qa:typecheck` or `qa:unit`; pass focused paths after `--` (for example
`qa:unit -- tests/test_agent_context.py -q`). CI alone runs the full unit
suite; test design is owned by [testing.md](testing.md#evidence-design).

### 3.3 Integration Simulation Tier

`sh scripts/tools/run-task.sh qa:sim` spins up the pinned unprivileged Qdrant
container, parses runtime-generated synthetic PDFs, ingests them and exercises
the agent API against the deterministic mock LLM. `sh scripts/tools/run-task.sh qa:load`
runs the same composition under concurrency and asserts absolute contracts (no
errors, SSE integrity, citation parity, fixed envelopes, determinism, abort
survival, TTFT floor); its obligations and verification weight are owned by
[eval.md §8](eval.md#benchmarks) and
[live-stack.md §0](live-stack.md#verification-minimums), and its `LOAD_*` knobs
are defined in `tests/test_load_tier.py`. A persistent local
Qdrant on 6333 is `local:qdrant:up` / `local:qdrant:down`.

### 3.4 Retrieval Evaluation Gates & Quality Tiers

Tier map, thresholds, gate semantics, venue rules and the paraphrase no-echo
contract are owned by [eval.md](eval.md) (§1–§6); the rungs a change class owes
are owned by [live-stack.md](live-stack.md#verification-minimums) (§0, §3).
Runnable entries (prefix `sh scripts/tools/run-task.sh`):

| Task | Purpose |
|---|---|
| `eval:gate-l1` | Required PR check: runtime synthetic hash corpus into an ephemeral Qdrant simulator; fails closed on query failure or metric regression and posts the PR delta. |
| `eval:paraphrase` | Scores `evals/paraphrase.jsonl` against the mode-keyed paraphrase baselines; generate the runtime corpus and dedicated collection first (recipe in [eval.md §6](eval.md#paraphrase)); not wired into CI. |
| `eval:retrieval` / `eval:baseline` | Score the golden set, or re-record the mode-keyed baseline (dedicated PR). |
| `eval:bench` / `eval:bench-baseline` | Benchmark resources/latency, or re-record the baseline (dedicated PR). |
| `eval:harness:l2` / `eval:harness:l3` | Live-GPU tiers, run in the RC window (or a dedicated GPU runner / nightly); standing-red debt is RC debt. |

Mode selection, mismatch/skip semantics and baseline rules: eval.md §2/§8.

### 3.5 Developer Reporting & Interactive Query Assistant (`sh scripts/tools/run-task.sh local:ask` / `sh scripts/tools/run-task.sh local:query`)

Rosetta provides interactive terminal REPLs and single-command CLI utilities for inspecting retrieval results and testing LLM reasoning. Local developer defaults (`EMBED_MODE=hash`, `ALLOW_HASH_MODE=true`, `QDRANT_URL=http://localhost:6333`, and auto-detection of local vLLM models) are applied automatically:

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

#### Local Development Environment Defaults

Local query/answer tooling sets its own defaults only when inputs are unset:
`QDRANT_URL=http://localhost:6333`, collection `mainframe_manuals`, and hash
embedding with `ALLOW_HASH_MODE=true` unless a model endpoint is configured.
Explicit environment and CLI values always win. Production settings and their
defaults are owned by the [agent Settings catalog](agent.md#7-settings-catalog);
operator keys by [`airgap.env.example`](../airgap.env.example); local 8 GB lane
pins by `scripts/local_lane_budget.sh` (§3.6).

#### REPL Controls & Options
* **Interactive Mode Switch (`:mode`)**: Type `:mode` inside the REPL to toggle dynamically between `search` (pure vector/BM25 retrieval preview) and `answer` (retrieval + LLM reasoning generation).
* **Citation Status Indicators**: The output clearly indicates whether citations were parsed from a formal `Citations:` section (`[explicit Citations: section]`) or resolved from inline bracketed references (`[inferred from excerpt [1, 2]]`).
* **Formatted Scripts**: JCL and REXX scripts produced by the reasoning model are automatically extracted and syntax-highlighted in terminal output and rendered inside copy-friendly code blocks in HTML exports.

---

### 3.6 Local vLLM Inference & GPU Acceleration (RTX 5060 / 8GB VRAM)

The repository provides a hardened launcher script ([`scripts/run_local_vllm.sh`](../scripts/run_local_vllm.sh)) and Task launch commands for serving local reasoning and dense embedding models via Docker with NVIDIA GPU pass-through:

#### Key Launcher Features
* **Pinned Container Image**: Defaults to `vllm/vllm-openai:v0.28.0` (built with CUDA 12.8+, supporting NVIDIA Blackwell architectures like the RTX 5060 Laptop GPU and Gemma-4). The pinned tag implements every flag the script passes — v0.28.0 removed `--task`, so the embed branch passes `--runner pooling --convert embed`.
* **Dual-Model 8GB VRAM Co-Residency** (defaults resolved from the `rosetta.serve` Budget `LOCAL_RT_8GB` profile — single source of truth, not script constants; the launcher preflights the full co-resident pack with `--check-pack` before starting either server):
  - **Reasoning Model (Port 8000)**: `GPU_MEM=0.64` (~5.2 GB VRAM allocation).
  - **Embedding Model (Port 8001)**: `GPU_MEM=0.33` with `--enforce-eager` (~2.7 GB VRAM budget; measured 1.29 GiB spare KV at startup). Explicit `GPU_MEM=`/`MAX_LEN=`/`SEQS=`/`ROLE=` always win.
  - Verify actual residency and long inputs on the selected GPU. Eager execution removes compilation/CUDA-graph workspace, but allocations alone do not establish fit.
  - *Solo Runs*: For dedicated reasoning benchmarks, `GPU_MEM=0.85 sh scripts/tools/run-task.sh local:llm` restores maximum KV cache capacity.
* **8GB VRAM Optimizations**:
  - `--limit-mm-per-prompt '{"image":0,"audio":0}'` rejects those modalities; it does not establish the memory saving.
  - `--max-num-seqs 1`: Bounds concurrent sequence allocation to prevent out-of-memory spikes.
  - `--enable-prefix-caching`: on for the LOCAL reasoning server (Budget `prefix_cache`; vLLM already caches by default — the pin guards flips); off for embed.
  - `--max-num-batched-tokens` (embed server): capped at the Budget window so the memory-profiling peak stays bounded; it does not follow a `MAX_LEN` operator override (erring small is the safe side).
  - `MAX_LEN=4096` for **both** servers: the reasoning prompt budget requires it, and a 2048 embed window was rejected by tokenizer sweep — the worst-case embedded string (chunk header + a `SECTION_MAX_CHARS=3500` body with the 400-char split seed) measures ~2,043 tokens at ~2.0 chars/token on syntax-dense text. `tests/test_embed_budget.py` bounds every embedded string at 5,885 characters by construction, at most 5,886 tokens for ASCII text: that proves an 8,192-token window, not this local 4,096 one, where the largest real manual input measured 3,507 tokens.
* **Gemma-4 Support**: Automatically configures `--tool-call-parser gemma4`, `--reasoning-parser gemma4`, and `--chat-template /vllm-workspace/examples/tool_chat_template_gemma4.jinja`.
* **Task launch contract**: `local:llm`, `local:embed` and `local:rerank` pass the role and repository venv `BUDGET_PYTHON` per invocation; a missing `.venv` fails with an explicit setup instruction. Re-run the tokenizer sweep before changing chunk constants or the embed-text header.
* **Embedding Model Detection**: Model names matching `*embed*`/`*Embed*` (e.g. `Qwen/Qwen3-Embedding-0.6B`) derive `ROLE=embed` (overridable; `sh scripts/tools/run-task.sh local:llm` (or `local:embed` / `local:rerank`) passes `ROLE` explicitly) and get the Budget pooling-runner serving shape automatically.
* **Host-RAM cap and admission check**: every container runs with `--memory=<N>m --memory-swap=<N>m` (equal values: no swap), so a runaway is OOM-killed inside its own cgroup instead of thrashing the host. `<N>` is the Budget per-role `host_mem_mb` (`BUDGET_HOST_MEM_MB`: embed 3700, reasoning 6400 for the 4B model (an unmeasured estimate) or 4500 for the 0.5B stand-in, rerank 4700); `HOST_MEM_MB=<MiB>` overrides it and is required for a profile that declares none. Before `docker run` the launcher refuses (exit 75, fixed message, nothing started) when `MemAvailable` < cap + `HOST_MEM_HEADROOM_MB` (default 2048) or when memory or IO PSI `some avg10` is >= `HOST_PSI_MAX` (default 10). `FORCE_START=1` skips only that admission check (the cap still applies). The `/proc/meminfo` and `/proc/pressure` paths are `HOST_MEMINFO` and `HOST_PSI_DIR` (tests stub them); a missing PSI file skips that check with a notice. The GPU `GPU_MEM` fractions are unchanged and are a ceiling on total device use including co-tenant servers. Local profiles still take the compiled reasoning path unless the profile sets eager; changing that alters GPU sizing and needs the budget owner's measurements.
* **WSL2 Compatibility**: Exports `VLLM_WSL2_ENABLE_PIN_MEMORY=1` for host memory stability.
* **Safe Secrets**: Passes `HF_TOKEN` via `-e HF_TOKEN` without exposing secret tokens on command-line argument lists.

#### Starting Local vLLM Servers

**1. Start the Reasoning Model Server (Port 8000):**
```bash
# Offline weights directory (recommended):
MODEL=/path/to/models/gemma-4-E4B-it-qat-mobile-ct sh scripts/tools/run-task.sh local:llm

# Or via HuggingFace Hub:
HF_TOKEN="<your-token>" MODEL=google/gemma-4-E4B-it-qat-mobile-ct sh scripts/tools/run-task.sh local:llm
```

**2. Start the Dense Embedding Server (Port 8001):**
```bash
# Offline weights directory (recommended):
MODEL=/path/to/models/Qwen3-Embedding-0.6B sh scripts/tools/run-task.sh local:embed

# Or via HuggingFace Hub:
MODEL=Qwen/Qwen3-Embedding-0.6B sh scripts/tools/run-task.sh local:embed
```

#### Serving configurations (pick one pack per 8GB card)

One server per Task invocation (each blocks its shell — run each in its own terminal or background it). `BUDGET_PROFILE` selects the pack; the launcher preflights the full pack (`--check-pack`) and fails closed on deficits. Explicit `GPU_MEM=`/`MAX_LEN=`/`SEQS=` always win over resolved values.

| Goal | Profile (default `LOCAL_RT_8GB`) | Commands | Notes |
|---|---|---|---|
| Answer quality (big reasoning + embedding) | `LOCAL_RT_8GB` | `sh scripts/tools/run-task.sh local:llm` (:8000, E4B) + `sh scripts/tools/run-task.sh local:embed` (:8001) | Default pair. No room for a third leg (measured 7.0 GB resident). |
| Full topology (reasoning + embedding + ranking) | `TRIPLE_8GB` | Above with `MODEL=Qwen/Qwen2.5-0.5B-Instruct GPU_MEM=0.20 MAX_LEN=4096 SEQS=1` on :8000, plus `sh scripts/tools/run-task.sh local:rerank` (:8002) | 0.5B answers are weak — plumbing/rerank coverage only. E4B triple demonstrably does not fit; resolve refuses it. |
| Retrieval + ranking, no LLM | `RANK_EMBED_8GB` | `sh scripts/tools/run-task.sh local:embed` (:8001) + `sh scripts/tools/run-task.sh local:rerank` (:8002) | Rerank A/B and `--rerank` evals without spending VRAM on reasoning. |
| Reasoning + ranking (no vLLM embed) | — | Unsupported | Hash embed mode pins `HashReranker` by design (determinism), so a GPU reranker is unreachable there. |

Reranked search also needs `RERANK_ENABLED=true RERANK_BASE_URL=http://127.0.0.1:4000/v1 RERANK_MODEL=BAAI/bge-reranker-v2-m3` on the consumer side (`query-demo`, eval `--rerank`, agent env). Launch order on a cold card: reasoning → embed → rerank (a 4k-context server fails KV init against leftovers; the profiles declare this allocation order).

#### Local Production Simulation (`sh scripts/tools/run-task.sh local:stack`)

The ownership contract is explicit: in production the platform team owns the model tier (vLLM + LiteLLM) and this repo owns Qdrant + ingest + retrieval + the agent, reaching every model leg only over the gateway HTTP contract. `sh scripts/tools/run-task.sh local:stack` reproduces that **complete topology on one machine** — pinned Qdrant + OpenObserve + the real LiteLLM gateway (digest-pinned) in front of the enabled local vLLM backends + the FastAPI agent — and probes every leg through the gateway **and verifies a trace landed in OpenObserve** before declaring the stack up. Agent and ingest never call vLLM directly, so the wire contract under test is the production one.

Prerequisites: Docker, `.venv`, reasoning on :8000 and embeddings on :8001. Start reranking on :8002 only when enabled. The current two-model rehearsal explicitly uses `RERANK_ENABLED=false`. Qdrant is started via `sh scripts/tools/run-task.sh local:qdrant:up` (the pinned-image owner) when unreachable; `sh scripts/tools/run-task.sh local:qdrant:down` stops it.

```bash
# Full stack: Qdrant -> OpenObserve -> gateway -> probe -> (optional ingest) -> agent -> smoke -> trace check
RERANK_ENABLED=false sh scripts/tools/run-task.sh local:stack
RERANK_ENABLED=false CORPUS_DIR=output/demo-pdfs sh scripts/tools/run-task.sh local:stack     # also ingest through the gateway
LOCAL_STACK_DRYRUN=1 sh scripts/tools/run-task.sh local:stack            # ordered plan only; no docker/network
```

Tracing is part of the stack, not a flag: the agent and (when `CORPUS_DIR` is set) the ingest run export OTLP to OpenObserve, and a `v1.search` span must land before the stack reports up. OpenObserve reuses an instance already answering on its port (an operator-managed one is left alone) or starts the digest-pinned owner (`scripts/run_local_openobserve.sh`); the real local LiteLLM gateway also exports its spans there so the gateway hop appears in the waterfall. Gateway spans leave the gateway only through an attribute allowlist (`scripts/gateway/trace_privacy.py`): operation, model, token usage, HTTP/DB status and error type are kept; request/response content, API-key-derived metadata, `hidden_params`, key-management records, exception text, events and status descriptions are dropped, and `turn_off_message_logging` / `redact_user_api_key_info` are set for every logging callback. An owned OpenObserve runs in a container capped at `O2_MEMORY` (default `1g`, no swap) with its data in the named volume `O2_VOLUME`; a reused one keeps whatever bounds it was started with. The OpenObserve **browser UI** is at `http://127.0.0.1:5080`.

The up sequence smoke-checks `POST /v1/search` and `POST /v1/chat` (HTTP 200).

On exit (Ctrl-C) the agent, the gateway, and an owned OpenObserve stop; Qdrant stays for `sh scripts/tools/run-task.sh local:qdrant:down`. Ports: agent 8080 (`LOCAL_AGENT_PORT`), gateway 4000 (`GATEWAY_PORT`), OpenObserve UI and OTLP 5080 (`O2_PORT`), Qdrant `QDRANT_URL` (default `http://127.0.0.1:6333`). Ephemeral keys are written mode 600 to a temp env file (`GATEWAY_ENV_FILE`, default `/tmp/local-stack-gateway-<port>.env`) — never inside the repo, never committed.

The gateway contract the stack exercises:

* **One origin per leg, model-id routing**: `EMBED_BASE_URL`, `LLM_BASE_URL`, and `RERANK_BASE_URL` all point at `http://localhost:4000/v1`; the requested `model` id selects the backend.
* **Per-leg Bearer virtual keys**: the agent/ingest `*_API_KEY` values are LiteLLM virtual keys; missing/unknown keys get 401 on every route (including the rerank legs), so key wiring is exercised for real.
* **Both rerank legs**: native `/v1/rerank` via the `hosted_vllm/` provider, plus a `/v1/score` pass-through to the vLLM backend (LiteLLM has no native score route). `scripts/probe_gateway.py` prints the recommended `RERANK_ENDPOINT_ORDER` after probing both.
* **Tokenizer**: `/tokenize` stays 404 behind the gateway — the agent pins its in-process estimator after one warning (expected, not a fault).

For single-component debugging, `sh scripts/tools/run-task.sh local:openobserve:up` / `sh scripts/tools/run-task.sh local:openobserve:down` manage just the trace backend, and `sh scripts/tools/run-task.sh local:gateway:up` keeps the gateway in the foreground (`sh scripts/tools/run-task.sh local:gateway:down` stops it and its key store); then export the printed keys and run `scripts/probe_gateway.py --require-reasoning --stream` and `sh scripts/tools/run-task.sh local:agent` yourself. The key store is a throwaway Postgres container + named volume (LiteLLM `/key/generate` needs a database): env-passed keys survive restarts, minted keys rotate per start (`GATEWAY_RESET_KEYS=1` wipes the store). `scripts/run_local_gateway.sh` owns gateway config rendering; the LiteLLM image is pinned by digest there. The model/gateway launcher is local-only. CI supplies its own gateway deployment and deterministic model computation; neither deployment belongs on a product path. The shared strict-finish module has a gateway-only LiteLLM import exception and is excluded from application images.

---

### 3.7 Reasoning Performance, Query Complexity & Context Budgeting

Complexity classification, adaptive budgets, and the truncation analysis
live in `architecture.md` §4.4 (design) and `agent.md` §4 (knobs) — one
rule, one owner. Operational upshot: simple lookups stay fast and cheap;
complex diagnostics/procedures think longer and cost more GPU time. Tune
via the `LLM_REASONING_EFFORT_*` / `PROMPT_MAX_CONTEXT_CHARS*` Settings
(`agent.md` §7), never by editing prompts.

---

### 3.8 Local End-to-End Verification

The secondary `qa:vllm-e2e` command and its script are retired. Use the
[canonical supervisor](live-stack.md#full-local-simulation) with its private
gateway handoff, explicit model revision and selected dimension (commands in
[§3.6](#36-local-vllm-inference--gpu-acceleration-rtx-5060--8gb-vram)).

Check an existing stack with `sh scripts/tools/run-task.sh local:check --
--agent URL --trace-url URL --query TEXT --followup TEXT --report PATH`; the
[retained-stack runbook](local-real-corpus.md#4-verify-and-retain-the-complete-live-stack)
owns endpoint and private-report selection. It requires grounded first and
follow-up answers, complete SSE and a fresh search trace (`--trace-backend` per
[observability](observability.md#backend-status)); OpenObserve credentials come
from `TRACE_QUERY_USER` and `TRACE_QUERY_PASSWORD`. Representation changes use
the [snapshot-gated ingestion migration](ingest.md#metadata-contract). For
semantic answer quality on the configured live GPU stack, run
`sh scripts/tools/run-task.sh eval:answers` under the
[answer-tier contract](testing.md#answer-tier).

#### Streaming Reasoning on the Local Stack

`local:agent` starts the agent with `LLM_STREAM=true` for TTFT measurement
(production default `false`).
The frame contract (`token*` → exactly one `final`; `error` ends without
`final`), the chat contracts and a streamed probe are owned by
[agent.md](agent.md) §1/§3 and [§5.2](#52-agent-endpoints).

### 3.9 Exporting Standalone Model Weights for Offline Bastions

This is a separate platform-team model handoff, outside the application bundle.
The platform team chooses and verifies model revisions, mirrors weights, and owns
serving and gateway acceptance. The product consumes the resulting URLs, model
IDs, dimensions and per-leg keys. For the exact pinned local model views used in
the rehearsal, follow [the release guide](release-verification.md#pinned-models).

The following export uses the measured local revisions as an example. Production
model selection remains with the platform team:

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

---

### 3.10 Managing Collections & Real-World Ingest

When working with runtime-supplied PDF corpora, start the real gateway, source
its private `GATEWAY_ENV_FILE`, and export `RERANK_ENABLED=false` for the two-model
configuration. The examples inherit the gateway URLs, served model IDs and
per-leg keys and `EMBED_MODEL_REVISION` from that handoff; keep model computation
behind the gateway. Follow [the environment handoff checks](live-stack.md#local-environment)
first. The generated local revision label is a simulation label, never production
weight attestation. Before modifying existing data, read the
[publication/reader limitations](ingest.md#publication-contract); serialize writers
and drain readers for any maintenance that writes outside publication. These commands are operator actions,
not prerequisites for a documentation change.

#### 1. Initial Ingestion with Dense Embeddings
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

#### 2. Incremental Ingestion: Adding New PDFs Without Re-ingesting
Rosetta supports native **idempotent incremental ingestion** via the inventory tracking file (`--progress inventory.jsonl`):

* **SHA-256 + rules-version detection**: On every run, `run_ingest` computes the SHA-256 digest of each discovered PDF and re-verifies the inventory `(sha256, rules_v, manifest_digest)` binding against Qdrant: a skip needs a valid per-revision completion (`completion.is_revision_committed` — marker for this target generation plus verified points), never a sampled point.
* **Verified skipping**: Inventory matches avoid parsing/embedding only after the target generation's completion and stored points verify; inventory status alone is insufficient.
* **Extraction-rules changes**: a stored point whose `rules_v` differs is deleted and re-ingested; a non-empty collection written by a different rules version fails closed unless `--reingest` is passed (details in `docs/ingest.md` §9).
* **Deterministic UUID5 Point IDs**: New chunks are assigned deterministic UUID5 keys and inserted directly into the existing Qdrant collection without deleting or modifying previously indexed vectors.
* **Corrupted / Partial File Safety**: An interrupted or failed build never publishes a partial corpus. Its staging contract stays `pending`, so an ordinary re-run refuses before any parse; resume it with `--reingest`, which reuses that build's verified document checkpoints and reprocesses the rest (`docs/ingest.md` §9). The local stack exposes this as an explicit per-run choice (`LOCAL_INGEST_REINGEST=1`).

**How to add new manuals:**
Simply drop the new PDFs into your manuals directory (or specify a new `--src` directory) and re-run with the same `QDRANT_COLLECTION` and `--progress` path:

```bash
# Ingest only newly added or modified PDFs:
EMBED_MODE=vllm \
DENSE_DIM=1024 \
QDRANT_URL=http://localhost:6333 \
QDRANT_COLLECTION=mainframe_manuals \
.venv/bin/python -m rosetta.ingest.run_ingest \
  --src /path/to/new_manuals \
  --progress /path/to/manuals/inventory.jsonl \
  --workers 4
```

#### 3. Querying with Live Models
```bash
# Interactive reasoning assistant:
EMBED_MODE=vllm \
DENSE_DIM=1024 \
QDRANT_URL=http://localhost:6333 \
.venv/bin/python scripts/query_demo.py --answer --query "Your question here"
```

---

### 3.11 Cross-Encoder Reranker (Optional, Default Off)

Dispatch, bypass rules, and failure mapping live in `retrieval.md` §6;
knob defaults live in `agent.md` §7. Ships default-off — retrieval is
identical to the hybrid+RRF baseline until explicitly enabled:

```bash
# Enable against a scorer endpoint (default order tries vLLM /v1/score,
# then falls back to /v1/rerank; set RERANK_ENDPOINT_ORDER=rerank_first
# for gateways — see probe_gateway.py below):
RERANK_ENABLED=true \
RERANK_BASE_URL=http://localhost:4000/v1 \
RERANK_MODEL=BAAI/bge-reranker-v2-m3 \
sh scripts/tools/run-task.sh local:agent
```

A site's reranker is checked with [the rerank probe](#rerank-probe) before it is switched on.

---

## 4. Standard Deployment Architecture (Air-Gap Production & Local Cluster Testing)

The hardened 5-stage deployment pipeline (`airgap:validate` -> `airgap:load` -> `airgap:deploy` -> `airgap:ingest` -> `airgap:smoke`; `airgap:pack` is the connected-host pre-step that builds the sneakernet bundle) is the **canonical deployment standard across the entire project**. Both production air-gapped OpenShift and local testing environments adhere to this pipeline (using the same scripts and Helm charts, with adapted sizing and SCC for local test clusters).

### 4.1 Packaging on the Connected Host (Image Factory)

The sneakernet archive is packaged on the connected host. Connected `main` is the only image factory.

> [!TIP]
> **Automated CI Packaging:** A nightly `e2e.yml` run (02:17 UTC, current `main` HEAD) or a manual dispatch triggers the `airgap-package` job once container images have been built and pushed to GHCR; merges to `main` alone no longer package a bundle. Any authenticated GitHub user with read access to the repository can download the pre-packaged `sneakernet-bundle-<sha>` artifact (containing `qdrant-pdf-rag-<sha>.tar`, digest, `PACKING_RECORD.txt`, and `MANIFEST.txt`, retained for 90 days) directly from GitHub Actions runs. The artifact is stored uncompressed (`compression-level: 0`; the download is byte-identical). Pull request runs intentionally skip this packaging job. Only a manual `workflow_dispatch` on `main` signs with the custodied key (`release-signing` environment, required reviewer; [custody](deploy.md)). Nightly and branch bundles are `signed: ephemeral` (plumbing only, no trust) and not promotable. To get a bundle for a specific commit, dispatch `e2e.yml` on it. A failed nightly run shows on the Actions page and in GitHub's scheduled-workflow failure email.

To build the package manually on a connected Linux workstation:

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

`airgap:pack` refuses to sign unless the working tree is the clean checked-out
commit (no tracked staged or unstaged change, no assume-unchanged/skip-worktree
flag; untracked `airgap.env` and `dist/` are fine) and every
`images/Containerfile.*` `FROM` digest equals the base pin in `images.txt` and
the dependency lock (`python3 scripts/image_inventory.py --check-containerfiles`);
every `COPY/ADD --from` and `RUN --mount ...from=` must name an earlier build stage or
the `wheelhouse`/`bm25` build contexts.

A maintainer creates the signing key once in a protected directory, for example
with `openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out signing.pem`,
and exports its public half with `openssl pkey -in signing.pem -pubout -out signing.pub`.
Store the private PEM as the GitHub `SNEAKERNET_SIGNING_KEY` secret through the
approved credential process; distribute the exact public PEM independently to
operators. Back up the private key securely. A throwaway key tests signing
mechanics only and does not authorize release transfer. Without a configured
secret CI may label a package `signed: ephemeral`; reject it for promotion.

Packaging needs no Red Hat registry login since the agent sidecar was
retired (ADR-0018); the `REDHAT_REGISTRY_*` secrets can be removed.

This generates `dist/qdrant-pdf-rag-<sha>.tar` and its digest
`dist/qdrant-pdf-rag-<sha>.tar.sha256`. The bundle holds the git bundle, the app
images, the vendored Qdrant/OpenObserve/otelcol images, the Helm chart, `bootstrap.sh`, the signed
manifests/SBOM/notices, the pinned host runner and the offline reference docs.
Pack reuses the installer's `.tools/cache`, or an explicit
`AIRGAP_TASK_ARCHIVE=<absolute path>`, for that runner archive. The reference
docs step downloads about 1.4 GB of pinned upstream doc archives (deleted after
use) unless `AIRGAP_REFDOCS_CACHE=<directory>` holds them named by sha256, in
which case it never downloads. [Deploy §4](deploy.md#4-signing-and-provenance)
owns the member contract and provenance rules; do not restate them here.

### 4.2 Transfer & Automated Bootstrap

Before production transfer, complete [the release gate](release-verification.md)
and [verification record](release-record.md) against the published-main
bundle. Missing or failed checks block transfer. Send the identical tested
tarball; do not rebuild or repack after verification. The steps below are also
used for the fresh local Kind bootstrap rehearsal.

Transfer the tarball and checksum file via approved sneakernet media to the air-gapped bastion host:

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

Keep `SNEAKERNET_TRUSTED_PUB` exported for every later stage: outside dry-run,
load, deploy, ingest, validate and retire-legacy refuse to run without it,
and refuse any checkout that is not this verified signed release
([deploy §4](deploy.md#4-signing-and-provenance)).

**Where the anchors live.** On the bastion, keep the release trust
anchors as plain files in `/work/anchors/`, outside every workspace and bundle
directory: `upstream.pub` (the upstream release key; `oc cp` it in after the
Windows anchor check) and, once the gap release key exists, `gap.pub`
(ADR-0009 §5). Point `SNEAKERNET_TRUSTED_PUB=/work/anchors/upstream.pub` and
`SNEAKERNET_GAP_TRUSTED_PUB=/work/anchors/gap.pub` at them, in the process
environment or the workspace `airgap.env` (`scripts/gap/release.sh` reads
the process environment only). Bootstrap refuses an `origin: gap` bundle
when `SNEAKERNET_GAP_TRUSTED_PUB` is unset. Each bundle's signed MANIFEST
declares `origin: upstream` or `origin: gap`, and the live stages and
`bootstrap.sh` accept only the matching anchor's signature. An anchor that is a
link, lies inside the checkout or bundle, or holds the same key as the other
anchor (in any encoding) is refused; the release import applies the same
rules, and the dev kit install refuses one key in both roles. Each workspace has its own `airgap.env`, so a rollback to a
release signed by a since-rotated key points that workspace's
`SNEAKERNET_TRUSTED_PUB` at the old public key.

The `bootstrap.sh` script verifies the bundle signature and every member
checksum, clones `repo.bundle`, verifies HEAD against the manifest, installs the
bundled pinned Task without network access or preinstalled Make/Task, seeds
`airgap.env` only when absent, stages `dist/` before promotion, and unpacks the
verified reference docs to `qdrant-pdf-rag/dist/reference-docs/`: open
`INDEX.md` there for this repository's docs and the version-matched upstream
docs, readable with any text viewer or browser ([reference docs](deploy.md#reference-docs)). The trust
chain, staging/interruption recovery, refusal messages and the executing-checkout
guard are owned by [deploy §4](deploy.md#4-signing-and-provenance); read them
before a recovery attempt. A rerun never advances an existing workspace to a new
release: check out the approved bundle SHA deliberately (or use a fresh
`AIRGAP_WORKSPACE`) first.

After bootstrap use `sh scripts/tools/run-task.sh --list` for discovery.
Rollback uses the previous approved bundle and its own bootstrap/command
contract in a separate workspace; an older bundle may still use Make. Never
combine its assets with a newer checkout ([format change](deploy.md#bundle-image-format)).

### 4.3 Configure Environment & Pre-Flight Validation

Edit `airgap.env` to configure your cluster environment:

> [!NOTE]
> Environment precedence (explicit env beats file, `AIRGAP_ENV` path beats
> local `./airgap.env`) lives in [deploy.md §2](deploy.md#2-environment-precedence).
> Two re-run notes: `VAR=x sh scripts/tools/run-task.sh airgap:validate` overrides a stale key, but a bare
> `sh scripts/tools/run-task.sh airgap:validate` reuses whatever the file still holds — re-run
> `sh scripts/tools/run-task.sh airgap:validate` after editing `airgap.env` before touching the cluster.

Every operator key, with its placeholder and constraints, is catalogued in
[`airgap.env.example`](../airgap.env.example): registry, namespace, storage
classes, sizing, image roles, model endpoints and budgets, request bounds,
tracing, ingress NetworkPolicy, feedback, Open WebUI, ingest and
collection policy. Bootstrap seeds `airgap.env` from it; fill the site values
there and never commit that file. With the 6/3/2 collection policy (the
preset), also set `QDRANT_PEER_URLS` to the three Qdrant peers' direct URLs,
in the form the example shows; `airgap:validate` refuses an empty list
([collection policy](deploy.md#collection-policy)). Open WebUI is on by default: set its required `OPENWEBUI_*` inputs and create its Secret (keys `webui-secret-key` and `oidc-client-secret`; [deploy.md](deploy.md#docs-front-end)), or set `OPENWEBUI_ENABLED=false`; with neither, `airgap:validate` refuses. Propagation and validation are owned by the
[configuration contract](deploy.md#configuration-contract).

#### Platform model endpoints (reasoning / embed / optional rerank)

The platform team supplies embedding and reasoning endpoints and, when enabled,
a reranker. Set the actual model IDs and dimensions in `airgap.env`; the example
placeholders above are not deployment values. Keep reranking disabled unless
the site explicitly enables it:

All model IDs below may be platform aliases. `GATEWAY_BASE_URL` supplies missing
per-operation API bases. With `GATEWAY_API_KEY_SECRET_KEY` set, that shared data
key replaces every per-leg key named in the table; leaving it unset keeps the
default per-leg keys.

| Role | URL key | Model key | Notes |
|---|---|---|---|
| Reasoning (answer and chat) | `LLM_BASE_URL` | `LLM_MODEL_REASONING` | Empty model = answers stay disabled. `LLM_MAX_MODEL_LEN` defaults to 262144 and must not exceed the served context: set it to the served window when the platform serves less. A deploy stops when the endpoint states a smaller window ([served window](deploy.md#served-window)); many gateways state none, and nothing in the request path can read it through the gateway (tokenizer uses the server `/tokenize`, estimator fallback otherwise). Auth: `llm-api-key` from the `GATEWAY_API_KEY_SECRET` Secret (unset = keyless). |
| Embed (`/v1/search`, ingest) | `EMBED_BASE_URL` (defaults to `GATEWAY_BASE_URL`) | `EMBED_MODEL` + `DENSE_DIM` + `EMBED_MODEL_REVISION` | `DENSE_DIM` is required and fail-closed: it must equal the served native dim (4096 for Qwen3-Embedding-8B). Collections are created at that width; a mismatch against an existing collection refuses with `DimMismatchError`. `EMBED_MODEL_REVISION` is the operator-declared immutable model/config revision (a gateway alias is mutable and a dimension is not an identity): blank/whitespace-only values fail pre-flight and refuse agent/ingest startup, and a revision change requires a deliberate `--reingest` migration. Auth: `embed-api-key` from the same Secret; the ingest Job reads it too. |
| Rerank (optional, default off) | `RERANK_BASE_URL` (defaults to `GATEWAY_BASE_URL`, then `EMBED_BASE_URL`) | `RERANK_MODEL` | Served via a vLLM pooling server (`--runner pooling`, `/v1/score`; TEI `/v1/rerank` fallback). Use the platform gateway rerank leg and its model ID; do not configure a direct-backend consumer shortcut. Lifespan logs a loud warning (never a refusal) when the endpoint is unreachable at startup. Auth: `rerank-api-key` from the same Secret. Leg order: run `probe_gateway.py` below to decide — `score_first` whenever the score leg answers (even on a gateway exposing both legs), `rerank_first` only when the score leg is unavailable. |

Set the namespace to the same value chosen in `airgap.env` and create it if the
site has not already provisioned it. Do not source a local-development handoff in
this operator shell. Environment exports override `airgap.env`.

```sh
export NAMESPACE=mainframe-rag
oc create namespace "$NAMESPACE" --dry-run=client -o yaml | oc apply -f -
```

Create the key Secret **before** `sh scripts/tools/run-task.sh airgap:deploy`
(one shared data key as selected above, used by agent and ingest); set `GATEWAY_API_KEY_SECRET=gateway-api-keys`, `GATEWAY_API_KEY_SECRET_KEY=api-key` and `GATEWAY_CA_CONFIGMAP=gateway-ca` in `airgap.env`, otherwise the release references no key and mounts no CA:

```bash
# Files are mode 600, supplied through the platform credential process.
oc -n "$NAMESPACE" create secret generic gateway-api-keys \
  --from-file=api-key=/secure/gateway/api-key
oc -n "$NAMESPACE" create configmap gateway-ca \
  --from-file=ca-bundle.crt=/secure/gateway/ca-bundle.crt
```

Supply a complete CA bundle containing every required root: `SSL_CERT_FILE`
replaces the client's default bundle. Mounting this ConfigMap makes agent and
ingest trust the gateway; node registry trust and browser ingress trust remain
separate. Test correct CA, wrong CA and hostname mismatch from actual pods.

`sh scripts/tools/run-task.sh airgap:validate` verifies the Secret exists (and, with `GATEWAY_API_KEY_SECRET` set, refuses a missing namespace; `airgap:deploy` first reads the Secrets and ConfigMaps it checks in the namespace, so with the defaults, Open WebUI on and bundled tracing, it refuses a missing namespace before its own create step: create the namespace first, as above) and refuses plaintext `*_API_KEY` values in `airgap.env`. Rotate by updating the Secret, then rollout-restart the agent (or re-run the ingest Job).

With tracing on (the default, §4.4.1), also create the Secret `openobserve-credentials` with the keys `root-user-email`, `root-user-password`, `otlp-headers` and `metrics-auth`, in the formats given in [deploy.md](deploy.md#trace-backend): validate and deploy refuse without it (`E_OPENOBSERVE_CREDENTIALS`) and refuse a weak `root-user-password` (`E_OPENOBSERVE_WEAK_PASSWORD`).

#### Pre-Flight Validation (`sh scripts/tools/run-task.sh airgap:validate`)

Before modifying any cluster state, run the pre-flight validation check to verify tools, required variables, storage class compliance (refusing NFS for the data and snapshot classes), strict operator booleans, and required keys. A denied (Forbidden) cluster read is reported as unverified, never as absent or as a non-OpenShift cluster. It prints OpenShift SCC guidance but does not verify SCC permissions:

```bash
sh scripts/tools/run-task.sh airgap:validate
```

To execute the validation and rendering path without cluster credentials on fixed stand-in values (they override `airgap.env` for the registry, namespace, storage class, embedding and Open WebUI keys; check your own values with `AIRGAP_DRYRUN=1 sh scripts/tools/run-task.sh airgap:validate`):
```bash
sh scripts/tools/run-task.sh airgap:dryrun
```

Before loading, the registry administrator must configure authenticated TLS,
install its CA for the loader and cluster nodes, and prove an uncached node pull.
Create every repository `airgap:load` pushes, the fixed paths under
`INTERNAL_REGISTRY` in [image roles](deploy.md#quay-image-roles), and give the
push identity Write on them: no script creates a repository.
Authenticate the loader into a protected `REGISTRY_AUTH_FILE` using the approved
registry credentials and its installed CA. For example, set the real registry
authority (without a repository suffix) and let Skopeo prompt:

```sh
umask 077
export REGISTRY_AUTH_FILE=/secure/registry-auth.json
skopeo login --authfile "$REGISTRY_AUTH_FILE" registry.example.test:5000
```

Then create the namespace pull Secret without putting passwords in argv:

```sh
oc -n "$NAMESPACE" create secret generic internal-registry-pull-secret \
  --type=kubernetes.io/dockerconfigjson \
  --from-file=.dockerconfigjson="$REGISTRY_AUTH_FILE"
```

Set `PULL_SECRET=internal-registry-pull-secret` and `INSECURE_REGISTRY=false` in `airgap.env`; validate and deploy then require the Secret's `.dockerconfigjson` key, so run `sh scripts/tools/run-task.sh airgap:validate` again after creating it. Provision the operator-supplied corpus PVC
before deployment. Use production storage and sizing;
`QDRANT_EXTRA_VALUES`, `INGEST_EXTRA_PATCH` and the tiny rehearsal claims are local
rehearsal overrides. [The release guide](release-verification.md#deploy-candidate) owns those values.

### 4.4 Load Images & Deploy Stack

Operators can either run the complete automated pipeline in one command or execute each stage individually:

#### Option A: Unified Pipeline Orchestrator (Recommended)

```bash
# Execute validate -> load -> deploy -> gateway probe -> (optional ingest) -> smoke in sequence:
sh scripts/tools/run-task.sh airgap:pipeline

# Or with ingest:
CORPUS_PVC=my-corpus-pvc sh scripts/tools/run-task.sh airgap:pipeline
```

On a first install give it `CORPUS_PVC`: until the first publish `/v1/search` answers
`503 representation_unavailable`, so in a run without ingest the smoke stage does not search.
It reports `Status: INFRASTRUCTURE READY (Corpus not yet ingested)`, which is no acceptance.
The pipeline probes configured legs before ingest, but its built-in probe does
not request the stricter streaming check. For first production acceptance use
the modular sequence below so `--require-reasoning --stream` passes before ingest.
Later repeat the full pipeline with identical configuration. Require a nonempty
search, explicit cited answer, contextual follow-up and every streaming interface,
verified Route certificates and
persisted traces before declaring the installation operational. Preserve the
site's SCC, identity, storage, registry and network acceptance evidence
([site OpenShift acceptance](#site-openshift-acceptance)); a local Kind pass does
not replace it.

#### Option B: Step-by-Step Modular Execution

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

#### OpenShift Security Context Constraints (SCC) Note

The production and CI OpenShift values explicitly remove the chart's fixed UID,
GID and fsGroup defaults. `restricted-v2` assigns the namespace identity and
volume group. OpenObserve also leaves IDs to admission. Application images make
only their cache and work directories group-0 writable.

Require actual `restricted-v2` admission and successful data, snapshot,
ingest-work and trace volume writes under
[site OpenShift acceptance](#site-openshift-acceptance).
An admission or storage failure blocks promotion and requires a fix in the
owning production configuration followed by a new bundle and verification.
Do not grant `anyuid`, substitute another project's IDs, or hide security
changes in `QDRANT_EXTRA_VALUES`.

#### Qdrant Inter-Node Gossip (p2p TLS) Note
In `charts/qdrant-openshift.values.yaml`, `config.cluster.p2p.enable_tls: false` is set because cluster gossip is plaintext on the CNI; we do not mount `./tls/cert.pem` (avoiding crashloops on startup).

Verify pod statuses and readiness:
```bash
oc -n "$NAMESPACE" get pods -w
oc -n "$NAMESPACE" get pvc
```

Acceptance Criteria:
- 3 Qdrant StatefulSet pods Running (`qdrant-0`, `qdrant-1`, `qdrant-2`).
- 3 Agent pods Running (`rag-agent-...`).
- All PVCs `Bound` with block storage class. When the bastion runs in this
  namespace ([dev kit runbook](runbooks/devkit-windows.md)), the list also holds its
  `mfr-bastion-work` claim.
- Before the first ingest the checks are these, the gateway probe and `/healthz`
  (`200`, `"representation": "empty"`). `airgap:smoke` does not search until the
  first publish (it says `SKIP: nothing ingested yet`) and belongs after `airgap:ingest`.
- Security Context: running unprivileged under `restricted-v2` SCC.

### 4.4.1 Tracing (active by default)

Tracing is **on by default**: leaving `OTEL_EXPORTER_OTLP_ENDPOINT` unset
selects the bundled OpenObserve OSS backend (ADR-0006; the only trace
backend, Jaeger is retired), and `sh scripts/tools/run-task.sh airgap:deploy`
renders and installs it (with its otelcol collector when `METRICS_ENABLED=true`) from `charts/rosetta`,
wires the export into the agent and the ingest Job, and checks both images
against the packed digests (registry read-back before the release, running pods
after rollout). To disable tracing and skip both workloads, set
`OTEL_EXPORTER_OTLP_ENDPOINT=off` (also `none`, `false`, or `0`) in
`airgap.env`. A custom `http(s)` origin is passed through unchanged; anything
else fails closed before a manifest is rendered. `JAEGER_ENABLED` and
`JAEGER_QUERY_URL` no longer exist and are refused when set. `sh scripts/tools/run-task.sh airgap:validate` prints the
resolved mode.

This traces **this repo's components only** (agent, retrieval, ingest); the
platform team's model tier keeps its own monitoring. Outbound model calls
carry W3C `traceparent` so their gateway can correlate its spans with ours
when it is tracing-enabled — nothing from this repo configures or deploys
their monitoring.

The sneakernet bundle always carries the OpenObserve and otelcol images (`images.txt` is a
pack-wide contract — every pin with a recorded digest is mirrored on every
pack; the optional Open WebUI pins are skipped while `sha256:PENDING`), so the
default-on path works in a disconnected install. The endpoint may be given
with or without the `/v1/traces` path — the agent accepts both.
`sh scripts/tools/run-task.sh airgap:smoke` proves a `v1.search` span landed before reporting
acceptance (before the first publish, and for a published generation whose search finds no hits, it reports tracing `SKIPPED (nothing ingested — no request traced yet)`, so trace arrival is not verified). With no manual env, smoke queries `http://openobserve:5080` and reads
the credentials from the `openobserve-credentials` Secret at run time (never
printed); `TRACE_QUERY_URL`, `TRACE_QUERY_USER` and `TRACE_QUERY_PASSWORD` override.

**Bundle size.** Jaeger v2.20.0 leaves the bundle and OpenObserve v1.2.0
plus otelcol-contrib 0.160.0 enter it. By compressed layer sizes for
linux/amd64 (read with `skopeo inspect --raw`; OpenObserve v1.2.0 from its pulled image's
manifest): Jaeger -50.2 MB,
OpenObserve +180.1 MB, otelcol +110.8 MB, net +240.7 MB. The
bundle's `oci-archive` members keep those compressed registry blobs, so the
bundle grows by about the same amount.

Every exported span carries deploy identity as resource attributes:
`service.version` is the packed `IMAGE_SHA` for the agent Deployment, and
`deployment.environment` comes from the optional
`OTEL_DEPLOYMENT_ENVIRONMENT` in `airgap.env` (e.g. `prod`; omitted when
unset) — so traces from lab and prod sharing one backend stay
unambiguous. The ingest Job sets `IMAGE_SHA` to its image tag, the same packed
SHA, so its spans carry `service.version` too. The agent also honors the standard
`OTEL_RESOURCE_ATTRIBUTES` mapping underneath these explicit keys, and joins
an upstream W3C `traceparent` when the caller sends one.

View traces and the dashboard "Model performance" the deploy loads
([dashboard and retention](observability.md#model-performance-dashboard); port-forward only, since OpenObserve has no
public Route, like Qdrant):

```bash
oc -n "$NAMESPACE" port-forward svc/openobserve 5080:5080
# open http://localhost:5080, service "rosetta-agent" (rename via OTEL_SERVICE_NAME
# in airgap.env — deploy.sh renders it, and strips the entry when unset so the
# agent default stands)
```

Backend posture (single-replica debug-grade, sample-all retention math,
exemplar deferral) is recorded in `docs/adr/0002-otel-backend-posture.md`.

### 4.4.2 Upgrading from a release with the agent Route

No Route reaches the agent (ADR-0018). The agent port 8080 stays ClusterIP-only,
reachable to in-cluster tools of the release namespace and of
`AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES`; other namespaces are denied by the
default-on `rag-agent-ingress` NetworkPolicy (set `AGENT_NETWORK_POLICY=false`
to opt out; [rules](deploy.md#agent-networkpolicy)). Users reach the product
through the Open WebUI Route.

A site that ran the OAuth console Route upgrades in four steps:

1. Check for the Route first: `oc -n "$NAMESPACE" get route rag-agent`.
2. Remove `AGENT_ROUTE` from `airgap.env`. It is a retired key: any
   non-empty value, `true` or `false`, makes validate and deploy refuse
   before any cluster call.
3. Deploy. Before the release, deploy deletes the chart-owned Route
   `rag-agent`; a Route of that name the release does not own is refused, as
   is any other Route reaching the agent, Qdrant or feedback Services. The
   ServiceAccount `rag-agent` goes with the disabled-object cleanup. After a
   successful rollout deploy deletes the service-CA serving Secret
   `rag-agent-tls` when the service CA issued it for `rag-agent` and the
   Service no longer requests it; otherwise it stays with a notice, or deploy
   fails naming the command.
4. Deploy never deletes the cookie Secret `rag-agent-oauth-cookie`. On the
   first upgrade the running release still mounts it: validate and deploy
   pass, and after the rollout deploy prints the delete command. A rollback
   to the previous bundle needs that Secret, so delete it only once the new
   release is accepted:
   `oc -n "$NAMESPACE" delete secret rag-agent-oauth-cookie`. Once no release
   mounts it, the next validate or deploy refuses until it is deleted; a
   Secret check that cannot be read refuses too.

> **Connected-host follow-up before an air-gap cut:** a `requirements.lock.txt`
> bump (e.g. the `jinja2` + `python-multipart` pins the console needs) requires
> `sh scripts/tools/run-task.sh artifacts:wheelhouse artifacts:bm25` plus a connected image rebuild/push and a
> fresh pack — air-gap images install only from that wheelhouse, at build time.

### 4.4.3 Answer-feedback service (optional, default off, ADR-0005)

With it on, the agent keeps every finalized answer, those of temporary chats excepted, as a quality record, and
Open WebUI's rating Action rates answers through `/v1/feedback`. The records hold
question and answer text, so they live only in the feedback service's own claim.
Rules, lifecycle and limits: [deploy.md](deploy.md#feedback-service).

1. Create the token Secret once, in the release namespace. The value never goes
   into `airgap.env`, values or git:

   ```sh
   oc -n "$NAMESPACE" create secret generic rag-feedback-token \
     --from-literal=service-token="$(openssl rand -hex 32)"
   ```

2. Set `FEEDBACK_ENABLED=true` and `FEEDBACK_SECRET=rag-feedback-token` (and, if
   wanted, `FEEDBACK_STORAGE_SIZE` and `FEEDBACK_RETENTION_DAYS`), then run
   `airgap:validate` and `airgap:deploy`. Validation refuses a missing Secret
   name or key, a malformed size or retention, and `AGENT_NETWORK_POLICY=false`
   before anything changes. The deploy waits for `statefulset/rag-feedback`.
   Open WebUI restarts with a [notice](deploy.md#feedback-notice) that text is saved and read.
3. Check: `oc -n "$NAMESPACE" get statefulset,pvc,networkpolicy rag-feedback
   rag-feedback-data rag-feedback-ingress`; the pod is Ready; rate an answer in
   Open WebUI and confirm the next ordinary answer is recorded (rating it
   succeeds). With `METRICS_ENABLED=true` the service's
   `rag_feedback_purge_total{outcome="truncated"}` rises after the first purge
   (about 30 s after the pod starts); `deferred` or `error` series that keep
   growing mean expired text may still be on the volume. With the bundled OpenObserve
   the dashboard "Model performance" has a panel for it, "Clean-up of saved questions and answers"
   ([what it shows](observability.md#model-performance-dashboard)).
4. Disabling (`FEEDBACK_ENABLED=false`) removes the workload but **keeps the
   claim and its content, and nothing purges while it is off**. To retire the
   feature for good, delete the claim yourself: `oc -n "$NAMESPACE" delete pvc
   rag-feedback-data`. Any backup or snapshot of the claim also holds question
   and answer text and must expire within the retention window.
5. Rotating the token: replace the Secret value, then restart both sides:
   `oc -n "$NAMESPACE" rollout restart statefulset/rag-feedback deployment/rag-agent`.
   The bundled metrics collector needs no restart: it reads the new value within a few minutes.

#### Exporting and importing feedback records (ADR-0005)

An export holds question, answer and comment text. It is created inside the
pod, so the content travels only over the `oc exec` stream into a file you
create with `umask 077`, outside any git work tree. It escapes the 180-day
purge, so **you delete it** when done (`shred -u FILE` or equivalent); the
header records `exported_at` and `retention_days`. Never paste, attach or
upload it.

- **Export** (service running; read-only, takes no write lock):

  ```sh
  (umask 077; oc -n "$NAMESPACE" exec rag-feedback-0 -- \
    python -m rosetta.feedback.exchange export --db /data/feedback.sqlite3 --out - \
    > feedback-export.jsonl)
  ```

  It leaves out the records of [live and failed turns](deploy.md#feedback-live-and-failed) and says how many. For a
  backup, or the team's own analysis, add `--with-live-and-failed`; such a file never goes to the coding agents' machine
  and is deleted within those records' 90 days.
  It reads and writes one record at a time, so its memory does not grow with the
  store. It holds the answers recorded when it started, less any that the purge
  removes meanwhile, with their ratings of that moment. A file without its last
  line, the trailer, is incomplete (import refuses it with `no_trailer`): export again. While it lists the
  answers, a purge that fires can add one `deferred` count; the retry ladder converges.
- **Import into an empty store** (a new claim or a Postgres-move rehearsal): the
  target must not be served. Copy the file into a pod that mounts the claim
  with the service stopped, then run `... exchange import --in FILE --db
  /data/feedback.sqlite3`. A non-empty target is refused.
- **`--merge` into a populated store:** first stop the writer. Stopping it is
  the control against a second writer on the live store. The import's
  exclusive-lock probe (refusal `store_in_use`) is only a backstop: it sees a
  connection held at that moment, not one started afterwards, and is unreliable
  across hosts or NFS: `oc -n "$NAMESPACE"
  scale statefulset/rag-feedback --replicas=0`, wait for the pod to end, run
  the import from a one-off pod mounting `rag-feedback-data` with the
  application image and the same restricted security context, delete that pod,
  then `--replicas=1`. Conflicts refuse the import (exit 2); rerun with
  `--keep-existing` only if keeping the target's rows is intended. Rows past the
  retention window (`expired` in the counts) are removed by the first purge
  after restart (about 30 s).
- Stdout of import is counts only. Delete the file and any copy afterwards.
- **Earlier chat messages** ([kept for a replay](deploy.md#feedback-replay)) are left out too, and the export says for how many
  answers. For a backup add `--with-replay`; such a file never goes to the coding agents' machine.

<a id="replay-rated-answers"></a>
#### Asking badly rated questions again (ADR-0005)

After a change of model, settings, release or index, this shows whether the answers that people rated bad are different now.
It needs `exec` on the namespace and at least two model answers for each case, more with a research level, candidate selection or
an answer that is asked again for its length. They are paid with the agent's own model key. Each case is asked with the excerpts of then, which tests
the model and its instructions alone, and with its own search. To have the chat and the excerpts of then, set
[`FEEDBACK_REPLAY_ENABLED=true`](deploy.md#feedback-replay) before people rate.

1. The report, without any text, for the newest 20 answers rated bad:

   ```sh
   sh scripts/airgap/replay_rated.sh
   ```

   `LIMIT=50` takes more, `CASE=<answer reference>` takes one, whatever its rating. In the table, `as then` counts the sources that were supplied
   then too, and `right document` says where the document that the rating's comment names stands now. A note says when something could
   not be compared, for example after an index rebuild.
2. The old and new answers side by side, for one person to judge, on the terminal or in a new private file:

   ```sh
   ANSWERS=screen CASE=<answer reference> sh scripts/airgap/replay_rated.sh
   ANSWERS="$HOME/replay.txt" sh scripts/airgap/replay_rated.sh
   ```

   The file holds questions and answers: read it, then delete it (`shred -u FILE`). Never paste, attach or upload it.
3. Judge by reading. A model does not judge, and a case does not become an evaluation question by itself.

Nothing is stored by this, and z/OS, Splunk and GitLab are not read.

<a id="compare-configurations"></a>
#### Comparing two configurations on live questions

The configuration is whatever `airgap.env` held at the deploy, the same for every user. With
the feedback service on, each answer's record names the configuration that produced it.

Two models are two configurations, each with its own digest. Put both in one
[models file](deploy.md#models-file) and users choose between them; the report then also lists
`model_id`, and no second deployment is needed.

1. Deploy configuration A. Read its digest and the keys it stands for from the start-up line,
   and note them beside a copy of that `airgap.env` (a text key is named without its value; once
   the pod's log has rotated, find the line in the platform's log store):

   ```sh
   oc -n "$NAMESPACE" logs deployment/rag-agent | grep settings_away_from_default
   ```

2. Let people work until the group is large enough: the report marks one below 30 answers, or
   30 ratings, `low_n`.
3. Change the keys in `airgap.env`, run `airgap:validate` and `airgap:deploy`, and note the new
   digest. The digest must differ; if it does not, no key that shapes an answer changed. An
   address is not in it: another endpoint under the same model name keeps the digest.
4. When B has collected as long, [export](#exporting-and-importing-feedback-records-adr-0005), make the
   report outside any git work tree, and read **By settings digest**:

   ```sh
   (umask 077; oc -n "$NAMESPACE" exec -i deploy/rag-agent -c agent -- \
     python3 -m rosetta.feedback.report --in - < feedback-export.jsonl > feedback-report.md)
   ```

   It runs in the agent pod because the report needs the application's Python packages, which a bastion
   does not have, and the small feedback pod is serving. It reads the export from its input, not the live store, and writes nothing in the pod. The task
   `feedback:report` does the same on a machine with the development environment (`.venv`).

Change one thing at a time: a group that differs in two keys, a release or a corpus build
cannot say which one mattered (the report lists the releases and corpus builds in each group).
Alternate when you can, A, B, A, B over comparable days, because groups from different weeks
differ in their questions too; answers under one digest from separate deploys add up in one
group. Records follow `FEEDBACK_RETENTION_DAYS`, so export before A expires. Turns that read
z/OS, Splunk or GitLab, turns of temporary chats and turns that failed are never in the comparison, kept or not. The report is
monitoring, not a pass rate: use it to choose what to measure with the
[evaluation](eval.md), which asks both configurations the same questions.

### 4.4.4 Read-only z/OS dataset reads (optional, default off, ADR-0012)

`ZOS_READ_ENABLED=true` deploys the read-only FTP bridge `rag-mcp-ftp`, which
runs on the agent image (no new image or pin), and points the agent's Docs-path
reads at it. Before turning it on, the site needs written approvals, an
`EgressIP` that cluster-admin scopes to `app: rag-mcp-ftp`, a RACF terminal
binding and firewall rules. Then create the Secret `zos-read` (keys
`ftp-user` and `ftp-password`) and the bearer Secret `zos-bridge` (key
`bridge-token`, `ZOS_BRIDGE_TOKEN_SECRET`) and set the `ZOS_*` keys of
`airgap.env.example`, starting with `ZOS_READ_DRY_RUN=true`. Validate and deploy also need the Secret
`rag-group-statement` (key `statement-key`), with which Open WebUI signs the user's groups for the agent;
its name is fixed and it has no key in `airgap.env`. [Who may use a live tool](deploy.md#tool-groups) has the
command and the groups to create first. Another Secret
(`ZOS_READ_AUDIT_SECRET`, key `audit-key`: printable ASCII only, e.g.
`openssl rand -hex 32 | oc -n "$NAMESPACE" create secret generic zos-audit --from-file=audit-key=/dev/stdin`) holds the docs
Pipe's audit-tag key, which validate and deploy require while Open WebUI is on. Another Secret
(`ZOS_READ_PIPE_SECRET`, key `pipe-secret`, at least 32 characters of `A-Z a-z 0-9 _ -` with no
newline, e.g. `openssl rand -hex 32 | tr -d '\n' | oc -n "$NAMESPACE" create secret generic zos-pipe --from-file=pipe-secret=/dev/stdin`)
holds the docs Pipe's secret, which validate and deploy require whenever reads are on: the agent
makes the ordinary Docs read only for requests that carry it (a read made in tool-directed
research is admitted by that mode's own secret, §4.4.5). Validate and deploy
refuse without `ZOS_TOOL_GROUPS`, the groups whose members may use the reads, and while an Open WebUI admin role is
missing from it ([who may use a live tool](deploy.md#tool-groups)). They also refuse with
`AGENT_NETWORK_POLICY=false` or extra agent namespaces, and when the transport is
not pinned; with Open WebUI off they accept only a dry run, and with it on
they need a release whose docs Pipe carries the audit tag. The procedure, the probes, the refusals and the rollback
(`ZOS_READ_ENABLED=false`) are in [deploy: z/OS reads](deploy.md#zos-read-deploy).

### 4.4.5 Tool-directed research (optional, default off, ADR-0017)

Operator keys add one Docs-chat entry whose answers may read from the listed
tools, within fixed bounds, showing each call. `TOOL_RESEARCH_ENABLED=true` is
the mode switch. `TOOL_RESEARCH_TOOLS` holds one name per tool switched on,
comma-separated; the catalogue is `dataset_read`, `member_list`, `dataset_list` and `dataset_lines`, which need
`ZOS_READ_ENABLED=true` (§4.4.4) and inherit its approvals and refusals,
`splunk_search`, `read_file` and `read_job_log`, which need their gateway
([deploy: tool-directed research](deploy.md#owui-tool-research)), and
`manuals_search`, which needs nothing of the z/OS read: a site can offer it
with z/OS reads off, no bridge and no z/OS service user. The mode has a secret
of its own: `TOOL_RESEARCH_PIPE_SECRET` names an operator-created Secret (data
key `pipe-secret`), required with any tool listed; with z/OS reads off,
`TOOL_RESEARCH_AUDIT_SECRET` names the Secret of the audit-tag key. That secret
admits the turn and a z/OS read made in it: revoking the z/OS Pipe secret does
not stop a tool-research read; `ZOS_READ_ENABLED=false`, or all of them off
`TOOL_RESEARCH_TOOLS`, does. Validate and
deploy refuse a tool without the mode, a name outside the catalogue, a tool
without the entry's Secret or without an audit-tag key, one of these three without
z/OS reads or without its name in `ZOS_READ_ENABLED_TOOLS`, and a selection the agent would not start with. With the mode off,
nothing changes. The Secrets' creation and rotation, the entry's listing rule,
the checks after switching on, the model grant and the switch-off are in
[deploy: tool-directed research](deploy.md#owui-tool-research).

### 4.5 Corpus Ingestion

#### Gateway readiness probe

After `sh scripts/tools/run-task.sh airgap:deploy` and before ingesting, prove the platform
gateway answers every configured leg from inside the cluster (same network
as the agent — the bastion itself may not reach it). `sh scripts/tools/run-task.sh airgap:pipeline`
runs this probe automatically after deployment; the following command is for
modular deployment and diagnosis:

```bash
# Embed + reasoning + rerank reachability, dim match, auth diagnosis:
kubectl -n "$NAMESPACE" exec deploy/rag-agent -- \
  python3 /app/scripts/probe_gateway.py --require-reasoning --stream
# Requires a successful finish and [DONE]; stream errors fail the probe.
```

The probe exits nonzero when a required leg fails (a 401 names the missing
`*_API_KEY`; a dim mismatch fails — ingest would refuse it too) and prints
the recommended `RERANK_ENDPOINT_ORDER` (`score_first` whenever the score leg
answers — a gateway exposing both legs still gets `score_first`;
`rerank_first` only when the score leg is unavailable). Set the
recommendation in `airgap.env` and re-run `sh scripts/tools/run-task.sh airgap:deploy` before
ingesting. A missing `/tokenize` is informational only — the agent pins
its in-process estimator (expected behind LiteLLM).

<a id="rerank-probe"></a>
**Rerank probe.** It tells whether the reranker's scores are those of the model's own public card, and what to change if
not. Set `RERANK_BASE_URL` and `RERANK_MODEL`, deploy, and run it before `RERANK_ENABLED=true`:

```bash
kubectl -n "$NAMESPACE" exec deploy/rag-agent -- \
  python3 /app/scripts/probe_gateway.py --probe-rerank
```

It sends the example of the card (one question, two passages) with the configured `RERANK_PROMPT`, without a prompt and with
the card's, then one or two passages of the longest length the product sends. It prints one JSON row of numbers and one
verdict, and exits 0 only on `PASS`. Cards: Qwen3-Reranker 0.6B, 4B and 8B, zerank-2, bge-reranker-v2-m3; when `RERANK_MODEL` is
another name, add `--rerank-card` (`qwen3-reranker-8b`, for example).

| Verdict | What to do |
|---|---|
| `PASS` | nothing; the scores fit the card as the product is configured |
| `FAIL prompt` | set `RERANK_PROMPT` to the value it names. `none` means that the server adds the prompt itself or that the model has none |
| `FAIL other-scores` | no form of the prompt fits: ask the platform team which model is served and how it was started. Qwen3-Reranker's original weights need vLLM's `--hf_overrides`, which vLLM documents and the model cards do not |
| `FAIL long-passage` | the server's window is too small for a passage, or it cuts passages without saying so: ask for a larger window and no truncation, or lower `rerank.passage_chars` ([limits file](deploy.md#limits-file)) |
| `FAIL no-scores` | the endpoint gave no usable scores: the row holds the HTTP statuses or the error type |
| `FAIL unknown-model`, `FAIL not-configured` | add `--rerank-card`; set the two keys |

Scores may differ from the card by 2 before the 0 to 1 form (number formats differ by up to 0.3, a wrong prompt by about 10),
so a strongly quantized model can fail although its prompt is right: the row's `off_by` shows by how much. A pass says that
the model gets its input in the right form. It says nothing about the quality on the site's own questions.

What the probe cannot see: a server that cuts silently and whose window is only a little too small (less than about a tenth) for
the probe's long passage; and a long question, which takes room of its own: the probe's question is short, so a window that passes can
still be too small for a long question with a long passage. Ask the platform team for the window and for how the server treats
longer input.

To fill the corpus claim from the bastion, go through a pod of your own that mounts it
writable (the ingest Job mounts it read-only). The agent
and ingest images have no `tar`, so `oc cp` into a pod running either fails; stream
the archive into the pod's Python instead (`/corpus` being the pod's mount of the claim):

```sh
tar -C /work/corpus -cf - . | oc -n "$NAMESPACE" exec -i <pod> -- python3 -c \
  'import sys,tarfile; tarfile.open(fileobj=sys.stdin.buffer,mode="r|").extractall("/corpus",filter="data")'
```

Once the manual PDF corpus PVC is provisioned and populated:

```bash
# Launch one-shot ingest Job against corpus PVC. The launcher waits as long as the Job
# itself may run (deadline 86400 s). Run it in a session that survives a disconnect.
# An INGEST_TIMEOUT line in airgap.env (earlier examples shipped 3600) ends the wait
# sooner, with exit 124 while the Job runs on: take the line out.
sh scripts/tools/run-task.sh airgap:ingest CORPUS_PVC=mainframe-manuals-pvc
```

Files of a type that ingest does not read (`.docx`, `.markdown`, `.html`) are left out
without an error. This line counts them, by type, with a few names
([what it shows](ingest.md#files-left-out)); no line means that none was left out:
```bash
oc -n "$NAMESPACE" logs job/ingest | grep files_left_out
```

<a id="ingest-still-running"></a>
**The launcher stopped, the Job did not.** `stopped waiting: job/ingest ... has not
finished` means that only the launcher gave up; the Job works on. Follow it below and
do not start another. A second `airgap:ingest` (or `airgap:pipeline` with
`CORPUS_PVC`) is refused while the Job runs and says when it started, its last log
line and how to watch it; once `oc -n "$NAMESPACE" get job ingest` shows it Complete
or Failed, the next run replaces it as usual. To stop a running Job on purpose and
start a new one, run the command the refusal prints
(`sh scripts/airgap/ingest.sh --replace-running --confirm <uid>`): the uid is that
one Job's, so the same command from the shell history never stops a later one.

Monitor ingest progress:
```bash
oc -n "$NAMESPACE" logs -f job/ingest
```

<a id="ingest-endpoint-busy"></a>
**The embedding endpoint is busy.** `"action":"embed_wait"` in the log means that the endpoint
answered 429 (too many requests) and a worker is waiting `seconds` before it asks again. Leave
the Job running: it goes on by itself. At the end `"action":"embed_waits"` sums the waits
(`worker_seconds`, over all workers); compare it with `total_seconds` of the `stages` line, times
`INGEST_WORKERS`, to see whether the endpoint was the brake. If it was, set a lower
`EMBED_REQUEST_STREAMS` or `INGEST_WORKERS` for the next run, or ask the platform team for a
higher limit on the embedding key. After 5 minutes without an answer a request gives up: its
document fails, `gave_up` counts it, and the run ends unpublished. Run the same ingest again
when the endpoint answers: it embeds only the documents that are missing
(a first ingest, with nothing published yet, needs `INGEST_REINGEST=true` for that).
An endpoint that takes far fewer requests at once than the ingest sends still fails documents, only
slowly: when `"action":"embed_request"` lines with `"status":429` appear, do not wait for the end, but
delete the Job, set a lower `EMBED_REQUEST_STREAMS` or `INGEST_WORKERS` and run the same ingest again.
With `INGEST_DENSE_REUSE=reuse` the sample check at the start gives up after 5 minutes too, and a new build
then embeds every passage again: look at the first `"action":"dense_reuse"` line (`"result":"fresh"`)
before you leave a long rebuild alone. A build that was interrupted stops there instead and keeps what it
has finished (proposed 2026-12-24): run the same ingest again when the endpoint answers.

<a id="adding-documents"></a>
#### 4.5.1 Adding documents to the corpus

How a document gets into the index: name it, convert it if it needs that, check it, ingest it. Ingest reads PDFs and UTF-8
text files. The converters below work inside the gap on local files, without a network connection.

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

- **The file name is the document id**, and every citation starts with it. Use letters and digits joined by `-`, `_` or `.`:
  at least two parts, at most 100 characters, no IBM form number, such as `SITE-MACLIB-SYSA-20261117`. The same name with
  other content is a new revision of the same document; a new export gets a new name.
- **A form number wins in a PDF.** An IBM form number (`SA23-1385-07`) on the first four pages becomes the id instead of the
  file name, and the document is filed as that manual. Move it behind page 4.
- **Folders:** `<corpus root>/<vendor>/<product>/<version>/<file>`, exactly four levels, such as `site/macros/<sysname>/`,
  `house/guidance/<date>/` or `site/procedures/<year>/`. They give the product and version labels; at another depth these are
  guessed from the text or missing. Keep `ibm`, `bmc`, `ca-`, `broadcom`, `precisely` and `red-hat` out of your own folder and
  file names: they set the vendor label.
- **Title:** no comma and no page mark (`p.`, `pp.`), which break a citation. Set the Title property of a Word document
  (File > Info > Properties).
- **Headings make the citation path.** In Word use the built-in Heading 1-3 styles, with "Page break before" on Heading 1 and
  2 where the exact section matters: the text at the top of a page is filed under the first heading on that page. A heading
  named Contents, Figures, Tables, Summary of changes, Index, Notices, Copyright, Trademarks or Bibliography loses its section
  in a PDF, and a Markdown file that has one is refused.
- <a id="approved-scripts"></a>**Approved scripts:** one Markdown document for each script, in `site/scripts-jcl/<date>/`,
  `site/scripts-rexx/<date>/`, `site/scripts-hlasm/<date>/` or `site/scripts-c/<date>/`. The title says what the script does, in
  the words that a request would use; one `##` heading in other words and the script in a fenced block follow. Stay within
  12,000 characters (145 lines of 80 columns), write comment lines instead of blank lines, and leave no blanks at the end of a
  line: any other script is found by a question but not copied ([script places](deploy.md#script-places)).
- **Licensing.** Library contents (MACLIB, MODGEN, SAMPLIB, PROCLIB) are licensed with the site's z/OS, and internal documents
  belong to the site. Convert, store and ingest them inside the gap only. Neither they nor the PDFs made from them go into git,
  an issue, a release or a kit.

**Access labels (optional).** A file `access-labels.conf` in the corpus root gives the documents of a folder a label:

```text
# label, then its folders, relative to this file
[label-one]
vendor-a/product-b
vendor-c
```

- **A label protects nothing yet.** Every user finds and reads every document in the index: keep a document that not everyone
  may read out of the corpus. A document in no listed folder has the label `everyone`.
- A dry run checks the file: its `access_labels` log line counts the documents of each label. When you move documents, correct
  the file too, because a listed folder that is missing or empty is refused ([rules](ingest.md#access-labels)).
- To change a label, edit the file and run an ordinary ingest. It embeds nothing, but needs room for one more generation. When
  its log says `"result": "outdated"`, run it once more. To remove all labels, empty the file; do not delete it.

##### Member libraries and Markdown guides to PDF

Download the members as text (FTP in ASCII mode, IND$FILE or the site's usual transfer): one folder per library, one file per
member, named after it (`IEFBR14` or `iefbr14.txt`). Convert where the checkout and its Python packages are, in the dev
workspace pod (`PYTHONPATH=<checkout>/src python3 -m ...`) or in a project venv inside the gap. The bastion's `python3` has no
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

| Option | Meaning |
|---|---|
| `--columns N` | record length, default 80; a longer line is refused |
| `--shop-names` | take file names as they are; without it each must be a member name (1-8 of `A-Z 0-9 @ # $`, no digit first) |
| `--encoding` | input encoding, default UTF-8; an ASCII export is often `latin-1` or `cp1252` |
| `--creation-date YYYY-MM-DD` | a fixed date in the PDF; without it there is none, and the same input always gives the same sha256 |
| `--replace` | overwrite an output that has other content |
| `--allow-secret-like` | convert although lines look like credentials (`PASSWORD=...`), after you have read them |

A refusal (exit 2) names the member and line, never the text. Refused are characters outside printable Latin-1, underlined
headings, links and subfolders, and more than 8 MiB in a member, 256 MiB or 20,000 members in a library, or 50,000 pages. What
it writes has passed ingest's own parser. Columns are kept, except the leading blanks of the first line after a blank record. In
Markdown, typographic quotes and dashes become ASCII.

##### Word documents to PDF

On Windows with Word and PowerShell 5.1:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\corpus\docx_to_pdf.ps1 `
  -SourceDir D:\docs\word -OutDir D:\docs\pdf
```

It opens each document read-only and exports the heading bookmarks and the Title. It warns about a missing heading style, an
unusable Title or file name, and a form number in the text. It skips a `.doc` and `.docx` with the same stem, and a PDF that
exists unless `-Force` is given. Exit 1: a file failed or was skipped. Exit 3: Word is not available.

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
   `[image, alternative text: ...]`), tracked changes count as accepted, and comments, hidden and deleted text are left out and
   counted.
2. **propose** writes one line for each: `number key ROLE explicit|inferred rule | preview`. Correct a wrong `ROLE` and write
   `person` or `model` as its rule. Roles are `TITLE SECTION PROC PRE_LABEL STEP_LABEL PRE WARN STEP SUB TEXT`, for tables
   `T_STEPS T_LAYOUT T_DATA T_BOX`. After a new extraction, `propose --keep OLD.roles.txt` carries your corrections over; exit 1
   names the lines whose role was lost.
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

Exit codes: 0 pass, 1 a check failed, 2 refused, 3 internal error. For a batch, do all documents in one folder, run the
[site book check](#site-book-check) on it, then copy each `DOC-ID.md` with its `DOC-ID.report.json`, and nothing else, into the
corpus. The `.lines.json` and `.roles.txt` files hold the document's text for you alone. If your umask is 077, run
`chmod a+r` on the two files, or the ingest Job cannot read them. Do not turn this Markdown into a PDF: the converter keeps the
escape marks and joins lines.

**Header values** come from `--kind`, `--area`, `--audience`, `--owner`, `--status`, `--reviewed`, `--review-by`, `--migrated`,
`--version`, `--english-title` and `--english-summary`. Without the option, owner and version come from the Word document's
properties, then every field from `header_defaults` in the settings, else it reads `not stated`. The settings file
(`--settings site.json`, the same for extract, propose and render) can also map Word styles to roles (`style_roles`). All its
keys and defaults: `src/rosetta/tools/docx_unify/structure.py`.

**The header block** opens every such document:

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

- **Headings.** `#`, `##` and `###` make the citation path, and each starts a new page: `p. PDF n` is the section's number in the
  file. Deeper and underlined headings are text. Outside a fenced block every line `# comment` is a heading.
- **Backslashes.** One backslash before `#`, `>`, `|`, a fence or another backslash at the start of a line is a Markdown escape
  and is dropped: `\\server\share` is stored as `\server\share`.
- **Every `.md` file in the corpus is a document**, `NOTES.MD` too: a note named `meeting-notes.md` becomes citable, with any
  password in it. A name of one part (`README.md`) is refused, and one refused file fails the run. Move such files out, or set
  `INGEST_TEXT_MD_ENABLED=false` to ingest PDFs only. Switching a suffix off while such documents are published is a removal:
  [retire them](#retire-and-delete).
- **One document, one file.** A text file and a PDF with the same stem are refused (`text_pdf_same_stem`), and so are two text
  files with the same content (`text_same_bytes`). To replace a PDF by its text, remove the PDF and retire its id in one
  run, without the text file in the corpus, then place the text file for the next run.
- **Limits:** UTF-8 only, `INGEST_MAX_TEXT_BYTES` (default 8 MiB) per file, `INGEST_MAX_TEXT_LINE_CHARS` (default 16,384) per line.

Check them before you place them, with the release that will ingest them:

```bash
find /work/docs/md -type f \( -iname '*.md' -o -iname '*.txt' \) \
  -exec python3 -m rosetta.tools.text_check plan {} +
```

One line per file, never text. `result` is `ok`, `refused` (with the reason in `refusal`) or `review_secret_like_lines`: read
those lines, because ingest does not look for credentials. `header_block` is `recognised`, `near_form` (one blank too many or
too few), `not_recognised` or `plain_text`. Exit 0 only when every file is `ok`. If the site sets the two limits, export them
first: the check reads its own environment.

<a id="site-book-check"></a>
**The site book check** looks at a folder of unified documents before ingest: which have an owner, a version and a status, and
which procedure is there twice. It is for people; ingest does not depend on it.

```bash
python3 -m rosetta.tools.book_check /work/corpus/site/procedures \
  --listing /work/book-listing.jsonl [--settings /work/migrate/site.json]
```

It prints counts. The listing has one line for each document with its title, owner and version: keep it on your machine, outside
the folder checked. Exit 0: nothing found; 1: findings; 2: refused; 3: internal error.

- Documents with the same title are one procedure. The highest version is `highest_version` and the others are `superseded`;
  versions that are not numbers joined by dots are `not_compared`.
- Documents that share only the Word file name are `possibly_same_procedure_as`: read both.
- `in_property_line_only` counts documents whose Word properties hold an owner or version that the header does not state: render
  them again.

##### Place, ingest and verify

1. Copy the files into their folders on the corpus volume and run `sh scripts/tools/run-task.sh airgap:ingest`. Only new and
   changed files are parsed and embedded. A site book in GitLab is pulled into its corpus folder first; a new version under
   the same id replaces the old one, under a new id the old one stays until you retire it.
2. **When a file is refused,** nothing is published. Remove or rename it and run again. If that run stops with `publish state
   records staging … for different inputs`, [remove the unfinished build](#remove-an-unpublished-build), then run again. Remove
   it only after that message: a run with unchanged files continues the build instead.
3. **When a file cannot be read** (`UnreadableFile`), nothing was written. Make it readable, or remove it (and retire it if it was
   published), and run again.
4. **Check that the text is stored,** in the agent pod; no copy of the file stays there:

   ```bash
   oc -n "$NAMESPACE" exec -i deploy/rag-agent -- \
     python3 -m rosetta.tools.text_check stored - --name SITE-BACKUP-PROC-1.md \
     < /work/corpus/site/procedures/2026/SITE-BACKUP-PROC-1.md
   ```

   `pass`: the index holds this file, line for line. `not_stored`: the id is not in the index. `other_revision`: the file changed
   since the last ingest. `fail`: passages or lines differ. For a Hebrew document `right_to_left_lines` and
   `right_to_left_lines_stored` must be equal. Exit 0 only on `pass`.
5. **Retire an older export.** When `SITE-MACLIB-SYSA-20261117` replaces `SITE-MACLIB-SYSA-20260501`, remove the old file from
   the corpus volume, set `INGEST_RETIRE_DOCS=SITE-MACLIB-SYSA-20260501` in `airgap.env` for that one run, then clear it. A
   missing file alone removes nothing: the run refuses. The procedure with its checks: [retire documents](#retire-and-delete).

`text_check stored FILE --questions QUESTIONS.txt` (one question per line) also counts how many words of your questions occur in
the document. A Hebrew word with a prefix letter is another word than the bare one. Outside the agent pod, export
`BM25_CACHE_DIR`, the folder of the pinned BM25 weights.

##### What the re-embed means

A release that changes the extraction rules makes the whole index stale, PDFs included, and its agent refuses the old one: follow
[upgrade across a rules change](#upgrade-across-a-rules-change). Before that run, list the text files that ingest will take:

```bash
find /work/corpus \( -name '.*' -o -name __MACOSX -o -name lost+found \) -prune \
  -o -type f \( -iname '*.md' -o -iname '*.txt' \) -print
```

Move out every file that is not a document, and each Markdown source that lies beside the PDF made from it, or the run stops at
`text_pdf_same_stem`.

### 4.6 Verification & Smoke Testing

```bash
# After a deploy of a signed release, with a corpus ingested: one read-only
# command for the image digests, the agent's rollout, the served code, the pod
# template, the gateway probe and the smoke (deploy.md#prove). Its last line is
# the verdict.
sh scripts/airgap/prove.sh

# Run in-cluster smoke search
sh scripts/tools/run-task.sh airgap:smoke

# Or query specific message IDs:
QUERY="IEA500I operator message" sh scripts/tools/run-task.sh airgap:smoke
```

**Collection placement:** before accepting a generation, run
the read-only verifier from a pod labelled `app: ingest`
([Qdrant policy](deploy.md#qdrant-networkpolicy)) against every expected Qdrant
peer (see [the collection policy contract](deploy.md#collection-policy)).
`QDRANT_URL` is the entry/Service endpoint used for inventory and the alias
binding; the `--peer-url` endpoints are the authoritative direct peers:

```bash
QDRANT_URL=http://qdrant:6333 QDRANT_SHARD_NUMBER=6 \
QDRANT_REPLICATION_FACTOR=3 QDRANT_WRITE_CONSISTENCY_FACTOR=2 \
python3 scripts/verify_placement.py --production \
    --peer-url http://qdrant-0.qdrant-headless:6333 \
    --peer-url http://qdrant-1.qdrant-headless:6333 \
    --peer-url http://qdrant-2.qdrant-headless:6333
```

In the ingest image the script is at `/app/scripts/verify_placement.py` and
the entrypoint runs ingestion; run it as an explicit read-only command
override (never as an ingest Job): point the container command at
`python3 /app/scripts/verify_placement.py --production --peer-url ...` with
the same `QDRANT_*` environment.

`VERDICT: healthy` with exit 0 is the production qualification outcome and
is placement evidence only (no read/write probe). `degraded` (exit 0 only
with `--allow-degraded`, never with `--production`) means one known member
is lost and is operational continuation, not qualification. A one-node
rehearsal labels itself `VERDICT: non-ha` with `--expect-single-node` and
never counts as distributed acceptance.

<a id="site-openshift-acceptance"></a>
#### Site OpenShift acceptance (before go-live)

The [release gate](release-verification.md) has no local OpenShift lane, so these
checks are **not run before transfer**. Run them on the site after the pipeline,
against the transferred bundle, before users get access. Any failure blocks
go-live and requires a fix in the owning production configuration and a new
candidate; never grant `anyuid`, disable SCC, or hide a security fix in a
site-only values file. Record evidence before replacing pods, so their original
admission and image IDs stay attributable. Checks that need cluster-scoped access
beyond the namespace record the platform team's evidence and owner instead.

| Check | Required evidence |
|---|---|
| SCC and identities | Every product pod and completed ingest Job has `openshift.io/scc` exactly `restricted-v2`; namespace UID/group ranges, admitted security contexts and actual process IDs match; no `anyuid` grant. A denied pod or unwritable volume blocks go-live. |
| Images | Each running container's `imageID` matches the loaded release artifacts under [the image-identity procedure](deploy.md#image-identity-across-archive-and-registry-formats). `prove.sh` checks a and b are that evidence for every enabled role, and its receipt lists the digests ([prove](deploy.md#prove)). |
| Route exposure | No Route reaches the agent (`oc -n "$NAMESPACE" get route rag-agent` finds none, ADR-0018). No direct public API, Jaeger or Qdrant Route. |
| Certificates | Browser and CLI verify the Route hostname and ingress chain without bypass. The `rag-openwebui` Route is `reencrypt`, targets the proxy's `https` port (8443) and trusts the Service CA; the serving Secret matches its service identity. |
| Agent ingress | `oc -n "$NAMESPACE" get networkpolicy rag-agent-ingress` exists (or `AGENT_NETWORK_POLICY=false` is a recorded site decision). Pods stay Ready after it is applied (probes). From a pod in a **different, unlisted** namespace, `rag-agent:8080` and the pod IP `:8080` fail while the same call from this namespace succeeds; a UWM scrape of `/metrics` succeeds when metrics are on. Record that the monitoring namespaces carry the `network.openshift.io/policy-group` label (cluster-scoped read: platform evidence) and that no site allow-all policy selects the agent pods (policies are additive and would void the restriction). Repository tests prove the rendered rules only, not enforcement. |
| Qdrant ingress | `oc -n "$NAMESPACE" get networkpolicy rag-qdrant-ingress` exists (or `AGENT_NETWORK_POLICY=false` is a recorded site decision). From a debug pod in this namespace and from a pod in another one, `<release>:6333`, `:6334` and each peer pod IP `:6335` fail; from an agent pod `:6333` succeeds and `:6335` fails. `verify_placement.py --production` in a pod labelled `app: ingest` is healthy, before and after one peer is restarted. The Qdrant pods stay Ready after the policy is applied, and an `oc port-forward` to Qdrant still answers. Record that no site policy that also selects the Qdrant pods allows more. |
| z/OS bridge (only with `ZOS_READ_ENABLED`) | `oc -n "$NAMESPACE" get networkpolicy rag-mcp-ftp` exists and no `Route` names `rag-mcp-ftp`. From an agent pod, `rag-mcp-ftp:8081/healthz` answers and an `/mcp` request without the bearer is 401. From a debug pod in the namespace, `rag-mcp-ftp:8081` fails. The bridge pod runs the agent digest. Record the cluster-admin `EgressIP` (its `podSelector` is `app: rag-mcp-ftp` only) and the D8 probe receipts with ids, codes and counts only ([deploy](deploy.md#zos-read-deploy)). Repository tests prove the rendered rules, not their enforcement. |
| Feedback ingress (only with `FEEDBACK_ENABLED`) | `oc -n "$NAMESPACE" get networkpolicy rag-feedback-ingress` exists. From an agent pod, `rag-feedback:8080/healthz` answers; from the ingest Job pod, a debug pod and a pod in another namespace, `rag-feedback:8080` and the pod IP fail; an unauthenticated request to an agent-reachable data route is 401. The claim `rag-feedback-data` is Bound on the intended block class and the pod writes it under `restricted-v2`. Record that no site allow-all policy selects the feedback pod (policies are additive) and, for a default-deny egress site, that agent to feedback is allowed. Repository tests prove the rendered rules only, not enforcement. |
| Egress | Prove a public TCP destination is reachable from each application policy context first; after the namespace default-deny egress policy with narrow DNS, Qdrant, OpenObserve, IdP and gateway allows, a bounded direct-IP connection to that address fails while DNS and gateway calls succeed. Repeat ingest, gateway streaming probe, retrieval, tracing, Open WebUI sign-in, cited answers and stream endings under the policy. An unresolved name or invalid certificate is not evidence of blocking. |
| Node pulls | An uncached public image pull fails and an uncached internal-registry pull succeeds, recorded with digests and events. A cached image proves neither; NetworkPolicy success does not imply node isolation. |

```sh
oc -n "$NAMESPACE" get pods -o custom-columns='NAME:.metadata.name,SCC:.metadata.annotations.openshift\.io/scc,UID:.spec.securityContext.runAsUser,GROUP:.spec.securityContext.fsGroup'
oc get namespace "$NAMESPACE" -o jsonpath='{.metadata.annotations.openshift\.io/sa\.scc\.uid-range}{"\n"}{.metadata.annotations.openshift\.io/sa\.scc\.supplemental-groups}{"\n"}'
```

Pod-level fields may be empty when a container has its own context; inspect both
and run `id` where the image provides it. Save only sanitized resource metadata;
never archive Secret YAML, token-bearing login commands or browser cookies.

##### Open WebUI go-live checks

Open WebUI is the default-on main docs platform ([ADR-0008](adr/0008-open-webui-main-docs-platform.md)),
and every [ADR-0007](adr/0007-open-webui-docs-front-end.md) condition is a release
gate, so each check below blocks go-live on failure. A failure also blocks a site
that keeps it on. The same rules apply as above: no `anyuid`, no site-only fix, and
evidence holds ids, states and counts, never chat text, tokens or Secret content.
The Kind acceptance lane stands in for the IdP, Route and SCC, so none of these
checks is proven before the site run. Inputs and the AD FS client are described in
[the Open WebUI section of deploy.md](deploy.md#docs-front-end): the paragraphs
"Enabling it at a site (default)" and "Register Open WebUI with AD FS".

| Check (gate) | Required evidence |
|---|---|
| Admission with an arbitrary UID (R1) | The `rag-openwebui` pod and its sidecars carry `openshift.io/scc` exactly `restricted-v2`. `id` in the container shows a UID from the namespace range with group 0, not an image-fixed UID. No `anyuid` grant. |
| Own Route only (R3) | `oc -n "$NAMESPACE" get route` lists `rag-openwebui` as `reencrypt`, with the `OPENWEBUI_HOST` host. No other Route points at the `rag-openwebui` Service. Browser and CLI verify the certificate without bypass. |
| AD FS sign-in, user and admin (R3) | A test account in the allowed-role group signs in and appears in the admin user list with role `user` (not `pending`). A test account in the admin group signs in and has role `admin`. A test account in no role group is refused (a redirect to `/auth?error=...`, no session). With the [LDAP-attribute-only rule form](deploy.md#adfs-ldap-only-rule-form) the role lists are domain-qualified group names, single-quoted in `airgap.env`. Record the claims check in role-list mode before the deploy: exit 0 for a docs-group account, and exit 0 with `--expect-refused` for an account in neither docs group. Record the ID token size of the test account with the most groups. Above 8000 bytes, show that sign-out of that account returns to the IdP without an error. |
| Role revocation (R3) | Two tests. **User:** remove a test user from the role group and sign in again: expect a refusal (`/auth?error=...`, no session) when no role group is left, or demotion to `user` for an admin who stays in the user group. **Admin holding a Functions-API key:** (1) the test admin holds a key allowed on `/api/v1/functions`; show it works (for example a listing of Functions answers 200). (2) Remove that admin from the admins group and every role group. (3) Sign in again: expect a refusal (`/auth?error=...`, no session), while the stored role stays admin. (4) Show the key still works. This is the documented residual: the IdP change applies only at the next successful sign-in, and the chart restricts keys to admins and to `/api/v1/functions` and `/api/v1/prompts`, so a removed admin keeps Functions-API admin until demoted. (5) Demote or delete the account in the Open WebUI admin UI. (6) Show the key is now refused. (7) If that admin owned the installer's `admin-api-key`, rotate it (deploy.md, "Admin API key (installer)"). Record ids and status codes only. |
| Docs model only (V2) | A signed-in user and an admin see only the Rosetta models, the three answer levels of the docs Pipe. No other model, connection, tool or tool server is listed. Signup and password login are refused. |
| Answer with citations (V3) | An ordinary user asks one corpus question. The answer streams to the end and shows source chips with documents. The agent's `/healthz` and a direct `/v1/chat` turn still answer afterwards. |
| Egress probe from the pod (R2) | From inside the pod, bounded direct-IP TCP attempts, with the tool the image provides as under the Egress row above. Reachable: the agent Service, cluster DNS and the IdP addresses. Blocked: a public address, the API server, Qdrant, the gateway and a pod in another namespace. Record that no policy grants this pod egress beyond the chart's allow-list (agent, DNS, IdP): list the policies that select the pod (`oc -n "$NAMESPACE" get networkpolicy -o yaml`, names and egress rules only); a namespace default-deny that also selects it is expected and adds nothing. Namespace-admin can run the pod-side attempts and read the namespace policies. The API-server and other-namespace targets, and node-level flows, need platform evidence from the network team. |
| Blocked endpoints at the router (E1) | With `$C` a signed-in user's session cookie and `$H` the Route host, run the POST loop from the "Allow-list proxy" paragraph of [deploy.md](deploy.md#docs-front-end) through the real router and Route (the paragraph's "Site acceptance" block, not a port-forward). Every path must return `403` (`400` for the null byte), and nothing may be stored. An ordinary chat must still answer through the Docs model. |
| Storage class (S1) | `oc -n "$NAMESPACE" get pvc rag-openwebui-data -o jsonpath='{.status.phase} {.spec.accessModes} {.spec.storageClassName}{"\n"}'` shows `Bound`, `ReadWriteOnce` and the intended class. The class is block storage, never NFS: `oc get storageclass` and its provisioner need cluster-read, otherwise platform evidence from the storage team. |
| Backup retention (S3, site only) | Platform evidence from the backup owner: backups of `rag-openwebui-data` are kept at most 30 days (plus one backup cycle), match `OPENWEBUI_RETENTION_DAYS`, and stay inside the enterprise. Namespace-admin cannot see the backup system. |
| Session lifetime (R3) | After sign-in, the session token expires in about 8 hours (`JWT_EXPIRES_IN`): decode the session token's `exp` against `iat` (claims only, never the token itself), or confirm the setting in the pod's rendered environment (`oc -n "$NAMESPACE" get deploy rag-openwebui -o yaml`, name and value of `JWT_EXPIRES_IN` only). |
| No vector store or uploads (V1) | After the answer above, the data directory on the claim has no vector store directory, no vector tables and no `uploads/` content. List names and counts only. |
| Retention purge scheduled (S2) | The chat-purge sidecar is running and its state file on the claim reports `consecutive_failures` 0 and a recent `last_success`. `OPENWEBUI_RETENTION_DAYS` matches the site decision (default 30). |
| Rollback leaves the PVC (K1) | Set `OPENWEBUI_ENABLED=false` and re-run `airgap:deploy`. The Deployment, Service, Route, NetworkPolicy and ConfigMap are gone, `rag-openwebui-data` is still Bound, and the agent is unaffected. Then set it back to `true` and re-deploy; the next ordinary chat succeeds. |

Record the platform team's evidence and owner for any step that needs cluster-scoped
access.

##### Upgrading an existing site

A site that moves from a release without Open WebUI **must** choose before the next
`airgap:validate` or `airgap:deploy`: set the `OPENWEBUI_*` inputs and create their
Secret, or set `OPENWEBUI_ENABLED=false`. With neither, validation refuses before any
cluster change and the running release is untouched (fail closed, ADR-0008 items 3
and 4). Follow the "Upgrade consequence for existing sites" paragraph of
[deploy.md](deploy.md#docs-front-end), and review the new keys in `airgap.env.example`.

A site that has z/OS reads, the Splunk gateway or the GitLab gateway on must say who may use
each before the next `airgap:validate`: create the groups in Open WebUI and the Secret
`rag-group-statement`, set `ZOS_TOOL_GROUPS`, `SPLUNK_TOOL_GROUPS` or `GITLAB_TOOL_GROUPS`, and take out the
retired keys that validate names ([procedure](deploy.md#tool-groups)). Without them, validate and deploy
refuse before any change.

A site whose model picker shows "Rosetta – quick", "Rosetta" and "Rosetta – thorough" after the deploy: an Open WebUI admin
renames the three once by hand ([steps](deploy.md#owui-model-rows)).

`airgap:pipeline` also ingests when `CORPUS_PVC` is set. For an upgrade that keeps its index, run
`airgap:validate`, `airgap:load` and `airgap:deploy` one by one instead.

If the new release changes the extraction rules version, the stored corpus is stale:
a non-empty collection written by a different rules version refuses an ordinary ingest.
Re-ingest it with `--reingest` (see "Extraction-rules changes" in
[section 3.10](#310-managing-collections--real-world-ingest) and
[ingest.md section 9](ingest.md#9-orchestration-run_ingestpy-inventorypy)) before go-live,
and confirm `/healthz` reports the representation ready.

### 4.7 Local Cluster Testing Standard (Kind + Local Registry)

For a clean local deployment with real models and an optional full corpus
checkpoint, start with [the fresh Kind guide](local-kind.md).

To test the deployment scripts and Kubernetes manifests locally without access to an OpenShift cluster, the project standardizes on **Kind** (Kubernetes-in-Docker) paired with a local registry container on port 5000.

Kind is also the release rehearsal: production release transfer requires
[the release gate](release-verification.md). OpenShift SCC, Route, Service
CA and isolation checks are not exercised in Kind; they run on the site under
[site OpenShift acceptance](#site-openshift-acceptance).

> [!NOTE]
> Local cluster testing exercises the identical packaging scripts, container archives, Helm charts as production, but with adapted sizing and security contexts (1-replica Kind + mock/local vLLM rather than 3-replica OpenShift `restricted-v2`).

The executable recipe for the current test environment is the
[`kind-live-rehearsal` matrix](../.github/workflows/e2e.yml), with lane details in
[deploy.md](deploy.md#release-rehearsal-lanes-and-fixes). To reproduce the complete
CI environment, dispatch the existing workflow on published `main` and inspect
all three lanes plus bundle acceptance:

```sh
gh workflow run e2e.yml --ref main
gh run list --workflow e2e.yml --branch main --limit 5
# Set RUN_ID to the dispatched run, then wait and retain its diagnostics.
gh run watch "$RUN_ID" --exit-status
gh run download "$RUN_ID" --dir /path/outside/git/rehearsal-evidence
```

This runs the connected main factory; it does not promote a bundle. All lanes
use that run's published bundle instead of repacking it independently. For local
Kind debugging, follow those same steps from a fresh bootstrap, using a **new
uniquely named** disposable cluster and registry. If port 5000 or a cluster name
belongs to the preserved development environment, choose a separate port/name
and update the loader, node registry trust and image authority consistently.
Do not delete, overwrite or reuse the preserved cluster's volumes.

The current recipe differs from older HTTP/direct-mock examples:

1. A digest-pinned registry uses TLS, bcrypt authentication and explicit node
   trust. The loader's protected auth file supplies the Kubernetes pull Secret.
2. `EMBED_BASE_URL`/`LLM_BASE_URL` point through the real TLS test gateway. `scripts/ci/deploy_test_gateway.sh` owns the test
   LiteLLM/PostgreSQL deployment, CA and virtual-key Secrets.
3. Only model computation uses `scripts/mock_vllm.py`, mounted from the fresh
   bundle's checkout. Set `MOCK_DIM=1024`, `EMBED_MODEL=mock-embed`,
   `LLM_MODEL_REASONING=mock-reasoning`, `DENSE_DIM=1024`,
   `EMBED_MODEL_REVISION=mock-embed@ci` and
   `RERANK_ENABLED=false`; consumer URLs are `https://test-gateway:4000/v1`.
   Set `GATEWAY_API_KEY_SECRET=test-gateway-keys` and
   `GATEWAY_CA_CONFIGMAP=test-gateway-ca`.
4. Use the production deployment pipeline with small test resource overrides,
   and the loaded candidate ingest image to generate the
   corpus. Kind needs its own volume-group override because it has no SCC.
   Never copy that fixed group into the OpenShift production values.
5. `application_contracts.py` checks real application responses and stream
   endings. `gateway_faults.sh` verifies injected failures through LiteLLM and
   recovery. `check_lifecycle.sh` verifies snapshot restore, replacement/PVCs
   and persistence of an existing trace; repeat the pipeline afterward.

The exact setup YAML, image/tool pins, resource patches, authenticated registry
configuration, corpus generator and cleanup are kept together in the workflow.
The release rehearsal uses [the release guide's generator](release-verification.md#synthetic-corpus).
No mock or test gateway belongs in production manifests or application images.

Access Kind privately with `kubectl -n "$NAMESPACE" port-forward svc/rag-agent
8080:8080` and check `http://localhost:8080/healthz`. Kind supplies no OpenShift
Route, Service CA or SCC evidence. Only remove the newly created disposable
cluster after retaining diagnostics and synthetic recovery evidence.

The release gate's real-model Kind lane uses the same original bundle, the two
current GPU models through the authenticated TLS gateway, and a separate
real-vector collection; it must pass alongside CI.

<a id="gap-fork"></a>
### 4.8 Air-gapped GitLab fork (ADR-0009)

The air-gapped GitLab is a downstream fork of this repository.
[ADR-0009](adr/0009-gap-fork.md) owns the decisions; this section lists what
exists on `main` and points at it.

- **Dev kit.** The dev workspace image reaches the site in a signed dev kit,
  separate from the release bundle. The connected side packs it with
  `scripts/devkit/pack.sh` and publishes its anchor with the release record
  ([release record](release-record.md#sign-off-and-handoff)). On site, follow
  [`docs/runbooks/devkit-windows.md`](runbooks/devkit-windows.md): it checks
  the kit against the anchor on Windows, pushes the image, creates the bastion
  and runs the kit's verifier (`scripts/devkit/install.sh`) there.
- **Workspace pods and isolation.** The bastion, dev pod and runner-job
  manifests are in [`deploy/workspace/`](../deploy/workspace/contract.json).
  The [isolation proof](deploy.md#workspace-isolation-proof) checks them, and
  its record goes in `gap/records/`.
- **Release import** ([ADR-0009 §4](adr/0009-gap-fork.md#4-release-import-procedure)).
  Run `scripts/gap/import_release.sh` from the fork clone. Its `--help` lists
  the inputs, and ADR §4 gives the stop and rerun rules and the steps after
  `IMPORT READY`.
- **Gap releases** ([ADR-0009 §5](adr/0009-gap-fork.md#5-gap-releases)).
  Follow the [gap release runbook](runbooks/gap-release.md). An approved
  GitLab issue names the commit and the gap maintainer creates a protected
  tag on it. `scripts/gap/release.sh pack` runs in the bastion from the
  installed signed release, in a session with no `oc` token or registry auth
  (run `mfr-session-logout` first), and builds nothing: the image layers are
  the base upstream release's. The signature is made outside the bastion,
  with a Vault-held key from the maintainer's workstation or, without Vault,
  in a zero-egress signing pod. `release.sh verify` checks the signed bundle
  from the installed release before rehearsal in a dedicated rehearsal
  namespace and promotion. Increment 1 releases only changes that replace no
  image layer; a `src/` change still reaches production through an upstream
  release.

---

## 5. Day-2 Operations & Maintenance

### 5.1 Health Check API

The agent exposes `/healthz` for the OpenShift readiness probe and
`/livez` for liveness (contract: `agent.md` §1 — `ok`/`degraded`/
`503 qdrant_unready`/`503 health_timeout`, upstream bodies stay server-side). The probe waits
12 s and `/healthz` answers within 11 s, so a slow dependency alone does not make a pod
unready (`agent.md#readiness-time`). `/healthz` is a
real readiness failure (HTTP 503) whenever the served generation is not
validated compatible — including `reembed_required`, `legacy`, a `pending`
migration, or unreadable metadata; `empty` stays ready so the
deploy -> ingest bootstrap can complete. A reranker that fails its cached probe shows as `rerank: false` and does not
make the pod unready (`agent.md#rerank-failed`). `/livez` is process-only.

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

### 5.2 Agent Endpoints

Endpoint shapes, error envelopes, SSE framing, and timing headers live in
`agent.md` (§1–§3) — one rule, one owner. Copy-paste probes:

#### `POST /v1/search`
Retrieves ranked manual chunks with normalized citations without invoking an LLM.

```bash
curl -X POST http://rag-agent:8080/v1/search \
  -H "Content-Type: application/json" \
  -d '{"query": "IEA500I IOSCMDS COMMAND REJECTED", "limit": 5}'
```

#### `POST /v1/answer`
Executes hybrid retrieval, constructs a citation-grounded prompt, and queries the reasoning LLM.

```bash
curl -X POST http://rag-agent:8080/v1/answer \
  -H "Content-Type: application/json" \
  -d '{
    "query": "How do I resolve IEA500I command rejected?",
    "product": "z/OS",
    "version": "3.1"
  }'
```

#### `POST /v1/chat` and `POST /v1/chat/completions`
Multi-turn chat over the same shared core as `/v1/answer`; the client owns the
history. Request/response fields and the OpenAI-compatible SSE contract live in
`agent.md` §1/§3.

```bash
curl -X POST http://rag-agent:8080/v1/chat \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "How do I resolve IEA500I command rejected?"}]}'
```

#### Streaming (`?stream=true`)
Both the query parameter and the body field (`"stream": true`) enable
server-sent events; the query parameter wins when both are set. Frame
contract (`token*` → exactly one `final`; `error` ends without `final`):
`agent.md` §3.

Citation validation runs on the accumulated text exactly as in JSON mode: the citations in the `final` event are byte-identical to the non-streaming response for the same request.

#### Operations CLI (`rosetta-ops`)
A read-only client of `/healthz`, `/v1/search` and `/v1/answer` for operators
and scripts; contract, exit codes and secret handling live in
`agent.md` ([Operations CLI](agent.md#ops-cli)). Credentials come only from the
environment or a file, never an argument:

```bash
export ROSETTA_URL=https://rag-agent.example.com
export ROSETTA_API_KEY="$(cat /run/secrets/rag-key)"   # optional
rosetta-ops health --ca-file /etc/gateway-ca/ca-bundle.crt
rosetta-ops search "IEA500I" --product z/OS --version 3.1 --format json
rosetta-ops answer "How do I resolve IEA500I?" --stream --format json
echo $?   # 0 ok, 3 answer not verified, 4 unauthorized, 5 unavailable, 6 bad response
```

Without an installed console script use `python -m rosetta.ops ...`
(`PYTHONPATH=src`).

### 5.3 Common Troubleshooting Scenarios

| Issue | Symptom | Remediation |
|---|---|---|
| **Dimension Mismatch** | Ingest/Search fails with 400 dimension mismatch | Verify `DENSE_DIM` in `airgap.env` matches `EMBED_MODEL` on vLLM. |
| **Qdrant Unready** | `/healthz` returns `503 qdrant_unready` | Check Qdrant pod logs (`oc logs qdrant-0`); check block PVC mount. |
| **NFS Storage Refusal** | `sh scripts/tools/run-task.sh airgap:deploy` fails validation | Set `STORAGE_CLASS` to an RWO block driver (Ceph RBD / SAN / EBS). |
| **Hash Mode in Prod** | Scripts fail closed with `EMBED_MODE=hash forbidden` | Remove `EMBED_MODE` from production environment; provide valid vLLM endpoint. |
| **Registry Certificate Error** | `skopeo copy` fails with `x509: certificate signed by unknown authority` | Install the registry CA in the loader's trust store and configure node trust separately. Verify the certificate hostname; do not disable TLS verification for release or production acceptance. The Kind HTTP registry is a development-only exception. |
| **OpenShift SCC Rejection** | Pod `qdrant-0` fails with `unable to validate against any security context constraint` | Block promotion, capture admission evidence, and fix project-range compatibility in the owning production configuration. Verify PVC writes under `restricted-v2`; never grant `anyuid`. See [site OpenShift acceptance](#site-openshift-acceptance). |
| **PVC Multi-Attach Error** | `job/ingest` fails with `Multi-Attach error for volume` on corpus PVC | Ensure any previous writer pod has released the PVC, or use a ReadOnlyMany volume. |
| **Qdrant P2P CrashLoop** | Pod `qdrant-0` fails with `No such file or directory` looking for `cert.pem` | Ensure `config.cluster.p2p.enable_tls: false` in `values.yaml` (gossip is plaintext on CNI without `./tls/cert.pem`). |
| **K8s Manifest Integer/Boolean Error** | `Invalid value: "string", expected integer/boolean` | Ensure numeric/boolean env vars (`DENSE_DIM`, `INGEST_WORKERS`, `RERANK_ENABLED`) are explicitly quoted in rendered manifests. |
| **Degraded `/healthz` Smoke Failure** | `sh scripts/tools/run-task.sh airgap:smoke` exits 1 with `FAIL: /healthz probe did not report ok` | Pre-flight probe failed closed (non-`ok` body or non-200). Check Qdrant and vLLM connectivity, then the `representation` field: `reembed_required`/`pending` needs `--reingest`, `legacy` needs a new collection (unsupported stored data); `unknown` means the metadata store is unreachable. Requests refuse with `503 representation_unavailable` while this holds. |
| **Qdrant 401 After Reinstall** | `/v1/search` fails with `401 Invalid API key or JWT` after Qdrant was reinstalled or re-`helm upgrade`d | The chart regenerates the `<release>-apikey` secret on reinstall while running agent pods keep the old key in env. Roll the agent: `kubectl -n <ns> rollout restart deploy/rag-agent` and wait for rollout before smoking again. |
| **Stale dist/ MANIFEST** | `airgap:validate` / `airgap:deploy` / `airgap:ingest` / `airgap:dryrun` fail with `IMAGE_SHA=<sha> does not match packed MANIFEST sha` | `dist/` is gitignored build output that persists across checkouts — the MANIFEST inside is from an older pack (only `pack` regenerates it; the other steps just read it). Repack at the current HEAD, or clear the stale `dist/` before re-running. |
| **Checkout/manifest mismatch** | `airgap:validate` / `airgap:deploy` / `airgap:ingest` / `airgap:load` fail with `executing checkout HEAD does not match the packed MANIFEST sha` | The scripts run from a different checkout than the packed bundle (e.g. old code with a new `dist/`, or `IMAGE_SHA` overridden to the new SHA while old code executes). Run from the approved bundle checkout — overriding `IMAGE_SHA` alone never changes which code executes. Skipped only in `AIRGAP_DRYRUN=1` previews. |
| **Unverified checkout** | `airgap:validate` / `airgap:load` / `airgap:deploy` / `airgap:ingest` / `airgap:retire-legacy` fail with `checkout is not a verified signed release (no packed MANIFEST)`, `no release trust anchor is configured` or `packed MANIFEST declares no release origin` | Outside dry-run these run only from the checkout `bootstrap.sh` made from the signed bundle, with `SNEAKERNET_TRUSTED_PUB` set to the release key obtained out of band ([deploy §4](deploy.md#4-signing-and-provenance)). Rerun `bootstrap.sh` from the signed bundle and export the anchor for the bundle's `origin:` (`SNEAKERNET_TRUSTED_PUB` for upstream, `SNEAKERNET_GAP_TRUSTED_PUB` for gap; plain files in `/work/anchors/`, never inside the checkout or bundle). A connected developer or CI lane may instead set `AIRGAP_UNVERIFIED_CHECKOUT=1` with `CI_REHEARSAL=1` in the process environment; never in the air gap. A dry-run with a packed MANIFEST stops on a missing or malformed `origin:` line too. |
| **Undeclared gap release stage** | `airgap:load` / `airgap:deploy` / `airgap:ingest` / `airgap:retire-legacy` fail with `this checkout is a gap release (origin: gap)`, `gap release rehearsal refused` after a `STOP: rehearsal refused:` line, or `the gap promotion marker (dist/gap-promotion.txt) does not hold here` | A gap bundle runs only as a declared rehearsal or promotion. Export `GAP_REHEARSAL_INSTALLED_WORKSPACE` and `GAP_REHEARSAL_KUBE_CONTEXT` to rehearse it or `GAP_PROMOTE_IDENTITY` (the record's release identity) to promote it, in the process environment ([gap release runbook](runbooks/gap-release.md) steps 7 and 8). The `STOP` line names what points at the live target; in a rehearsal workspace fix it in its `airgap.env` or the shell, never by declaring a promotion. A promotion deploy that completes its rollout records the promotion in `dist/gap-promotion.txt`, so later stages from that workspace and a rollback to it need no export while that file holds; a failed or dry-run promotion and the other stages record nothing. The marker refusal (it names the first field that differs) means a workspace copied or moved to another path, an edited file, another bundle or another `NAMESPACE`/`INTERNAL_REGISTRY`: fix the target, or run the promotion deploy again with `GAP_PROMOTE_IDENTITY` exported (its completed rollout records it again), never by editing the file. Remove the file from an abandoned or superseded workspace that will not be used for rollback (runbook step 10). |
| **Earlier release over a generation sealed in seal schema 2** | After going back to a release from before `INGEST_SEAL_SCHEMA`: every search and answer request returns 503 `representation_unavailable` (`the retrieval generation is not available`), every ingest run (steady, incremental, `--reingest`) stops with `invalid or unsupported build control record`, and the generations listing shows retained builds under `not_managed` with `INVALID_RECEIPT` (their disposal: `E_UNKNOWN_BUILD`) | The serving generation was sealed with `INGEST_SEAL_SCHEMA=2`, which that release cannot read. Nothing is damaged. Install the newer release again (it reads both seal schemas), set `INGEST_SEAL_SCHEMA=1` or remove the line, re-run `airgap:deploy`, and publish with a run that builds a generation (one added or changed document, the rest carries; or `--reingest`); a run over an unchanged corpus builds nothing and re-seals nothing. Then go back: the earlier release serves that generation and ingests over it. Do this before any planned going back while the key is 2. Retained generations sealed at 2 stay unmanaged for the earlier release: dispose of them with the newer release first, or leave them ([ingest](ingest.md#seal-schema-going-back)). |
| **Stale airgap.env IMAGE_SHA** | `airgap:pack` fails with `IMAGE_SHA=<sha> is not the checked-out commit` (`airgap:load` with `IMAGE_SHA=<sha> does not match the packed MANIFEST sha`) right after checking out a new SHA | `airgap.env` is gitignored local state from a previous rehearsal — its `IMAGE_SHA` no longer matches HEAD. Explicit env beats the file (`IMAGE_SHA=$(git rev-parse HEAD) sh scripts/tools/run-task.sh airgap:pack`), or update the file. |
| **Stale dist/ tarballs fill disk** | `pack`/`load` fail with no-space errors after several rehearsals | Every pack leaves a ~1.5 GB `qdrant-pdf-rag-<sha>.tar` in gitignored `dist/`; only the MANIFEST-pinned one is live. Delete superseded tarballs (keep the `.tar.sha256` of the live one) — pack never prunes. |
| **Kind ErrImagePull on localhost:5000** | mock/corpus-gen pods fail with `dial tcp [::1]:5000: connect: connection refused` | The Kind `containerdConfigPatches` in §4.7 must mirror **both** `localhost:5000` and `airgap-registry:5000` to the registry container — one key per naming family used by the manifests. Recreate the cluster with the documented config (containerd mirrors are set at creation). |
| **Retired console Route leftovers** | `airgap:validate` / `airgap:deploy` refuse on any `AGENT_ROUTE` value (retired key), a Route `rag-agent` the release does not own, or an unused `rag-agent-oauth-cookie` Secret | Follow §4.4.2: remove the key, remove or retarget the foreign Route, and delete the cookie Secret once the release is accepted (the refusal names the command). |

<a id="54-qdrant-632-topology-operations-issue-360"></a>
### 5.4 Qdrant topology operations

What you may do to the Qdrant peers, and what never. Production runs 3 peers on 3 workers, 6 shards, 3 copies of every
shard and 2 confirmed copies for each write ([policy](deploy.md#collection-policy)). One peer at a time may be down:
questions are still answered, but publish nothing new until every shard is ACTIVE on three peers again.

<a id="placement-check"></a>**Placement check** (read-only, any time), in a pod labelled `app: ingest`
([network rule](deploy.md#qdrant-networkpolicy)):

```bash
QDRANT_URL=http://qdrant:6333 QDRANT_SHARD_NUMBER=6 \
QDRANT_REPLICATION_FACTOR=3 QDRANT_WRITE_CONSISTENCY_FACTOR=2 \
  python3 scripts/verify_placement.py --production \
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
a peer that comes back reports ACTIVE before its data is complete.

<a id="upgrade-and-recovery-runbook-issue-272"></a>
#### Upgrade and recovery runbook

The way from the release that serves now (A) to a new one (B), and back. `$KC` is `oc` or `kubectl`, `$NS` the namespace.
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
- No ingest Job runs: `$KC -n "$NS" get job ingest`.
- The snapshot volume of each peer has room for one more copy of the index ([arithmetic](deploy.md#collection-policy)).

**1. Snapshot every peer and copy the files off the cluster.** A snapshot holds only the shards of its own peer and lies in the
same cluster as the data. `G` is the data collection that `sh scripts/airgap/generations.sh list` shows as `LIVE` (`physical`). The key is the
writer key: do not print it.

```sh
G=<physical>
KEY=$($KC -n "$NS" get secret qdrant-apikey -o jsonpath='{.data.api-key}' | base64 -d)
for peer in 0 1 2; do
  $KC -n "$NS" port-forward "pod/qdrant-$peer" 6333:6333 >/dev/null & pf=$!
  sleep 3
  curl -fsS -H "api-key: $KEY" -o "$G-peer$peer.aliases.json" http://127.0.0.1:6333/aliases
  for c in "$G" "${G}__completions"; do
    name=$(curl -fsS -X POST -H "api-key: $KEY" "http://127.0.0.1:6333/collections/$c/snapshots" \
      | python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["name"])')
    curl -fsS -H "api-key: $KEY" -o "$c-peer$peer.snapshot" \
      "http://127.0.0.1:6333/collections/$c/snapshots/$name"
  done
  kill "$pf"
done
sha256sum "$G"*-peer*.snapshot > SNAPSHOTS.sha256   # keep with the commit of the bundle and the aliases
```

Copy the six files off the cluster and run `sha256sum -c SNAPSHOTS.sha256` there: a copy that was not checked is no backup.
They contain the text of the manuals, so store them like the corpus and never in git.

**2. Prove that a copy can be restored,** once before you rely on it and never over the source. On a scratch Qdrant, restore
both files of one peer into new collection names. Compare the number of points, some exact searches, some texts and vectors,
and the whole `__completions` collection with the source. Then delete the scratch collections. Data without its
`__completions` collection is no recovery.

**3. Prepare B.** Make a new workspace with [`bootstrap.sh`](#42-transfer--automated-bootstrap) from B's signed bundle; never
update A's. Then:

- Copy A's `airgap.env` and leave `IMAGE_SHA` empty. `airgap:validate` names every key that B no longer takes.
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
  and the build longer. With an A from before 2026-12-23 look at `$KC -n "$NS" get pods -l app=rag-agent` in the first minutes:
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
- **The short step** embeds nothing. It reads the corpus and the new index once, takes a snapshot of A's index, moves the alias
  and deploys B. From the switch until B's first agent pod is Ready, users read "The documentation index is not available right
  now. Retry later."
- **In one run:** without `INGEST_HOLD_BEFORE_SWITCH` the first pipeline builds, switches and deploys. Use that only for a short
  build with you at the console: when the deploy fails after the switch, nobody gets an answer until someone acts.
- **Fewer embeddings:** `INGEST_DENSE_REUSE=reuse` (off by default) keeps the stored vector of every chunk whose text did not
  change ([dense reuse](deploy.md#dense-reuse)).

When it stops:

| You see | Who answers | Do |
|---|---|---|
| `E_REEMBED_NOT_DEPLOYED` | A | With exit 124 only the launcher stopped waiting: look whether `job/ingest` still runs. Else correct the cause and run the same pipeline again: it goes on where it stopped |
| `publish state records staging … for different inputs` | A | The corpus or a setting is not the one of the build. Put it back, or [remove the build](#remove-an-unpublished-build) and start again |
| `E_DEPLOY_AFTER_SWITCH`, or your session was lost after the switch | nobody | Correct the cause and run the same pipeline again with the same `airgap.env`: it deploys B and embeds nothing. Or go back |

Afterwards, with B serving:

1. Remove `INGEST_REINGEST` from `airgap.env`. To embed everything again on purpose later, run one ordinary ingest first and then
   one with the key.
2. Run `sh scripts/airgap/prove.sh` and do step 6.
3. With Splunk, GitLab or z/OS tools on: when their gateways are Ready, run
   `oc -n "$NAMESPACE" rollout restart deploy/rag-agent`, because the agent reads their tool lists only when it starts. Its log
   line `tool_research_catalogue` must have `tools` equal to `listed`.
4. Never run A's ingest again. It copies B's index before it refuses, and blocks B's next ingest until you
   [remove the copy](#remove-an-unpublished-build).
5. A's index and one snapshot of it for each run that reached the switch stay: they are the way back. They can go when a later
   index has replaced B's ([retire and delete](#retire-and-delete)).

<a id="going-back"></a>**Going back to A.** The alias moves first, because A's agent refuses B's index and would never become Ready.

1. No ingest Job runs.
2. When B had brought a new version of Open WebUI, run its [restore](deploy.md#owui-restore).
3. From B's workspace, with the name that the pipeline printed (else the newest `RETAINED` line of `generations.sh list`):
   `sh scripts/airgap/retire_legacy.sh --rollback --confirm mainframe_manuals --to <A's generation>`
4. At once, from A's workspace: `sh scripts/tools/run-task.sh airgap:deploy`. From step 3 until A's first Ready pod nobody gets an
   answer.

Without a running agent pod, open `$KC -n "$NS" port-forward svc/qdrant 16333:6333` in a second session and add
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

To let A serve meanwhile, go back to A first. Then, from B's workspace:

1. Set both keys and `INGEST_HOLD_BEFORE_SWITCH=true` and run `airgap:ingest` until its log says `publish_held`. Without the hold key
   it would switch at the end, at any hour, and A would stop answering.
2. Remove the hold key, run `airgap:ingest` again and at once `airgap:deploy`: from the switch on A answers nothing.
3. Remove `INGEST_REINGEST`.

##### Steps 4 to 6: go back, recover, accept

**4. Back to A on the same index,** after an upgrade without re-ingest: from A's workspace, with A's own `airgap.env`,
`sh scripts/tools/run-task.sh airgap:deploy`. When B had brought a new Open WebUI, run its [restore](deploy.md#owui-restore) before that
deploy. A deploy never moves data back and never changes a volume. When B built its own index, use [going back](#going-back).

<a id="recover-data"></a>**5. Data is damaged or lost.** Write down when the downtime began.

| What is lost | Do |
|---|---|
| The index that serves, while an older one is whole | Move the alias to a `RETAINED` index of `generations.sh list` and deploy the release that built it, as in [going back](#going-back). Never to a `RETIRING` or `RETIRED` one: its data is being deleted or gone |
| The storage of a peer, or every index | Build again from the original documents: empty volumes, `airgap:pipeline` with `CORPUS_PVC`, then steps 0 and 6. Restoring all peers from snapshots is not proven here |
| The `ingest-work` volume | Questions are still answered, but an ordinary ingest refuses (`fails verification … operator intervention required`). Run one with `INGEST_REINGEST=true`: it embeds the whole corpus again |

**6. Accept what serves now.**

```sh
python3 scripts/verify_placement.py --production --peer-url ...   # 6/3/2, three peers
sh scripts/airgap/prove.sh   # from the workspace of the release now serving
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
$KC -n "$NS" patch pvc qdrant-storage-qdrant-N -p '{"spec":{"resources":{"requests":{"storage":"<new>"}}}}'
```

Wait until `FileSystemResizePending` is gone; a pod may need a restart. Leave `QDRANT_DATA_SIZE` and `QDRANT_SNAPSHOT_SIZE` at the
sizes of the first installation, because the deploy refuses other values. Do not delete the StatefulSet: validate and deploy then
refuse too. A volume never shrinks.

**Not run on OpenShift yet, as far as this repository records:** the snapshot with its copy off the cluster, the restore, the
rollback, a Qdrant minor version and a larger volume. Rehearse each one at the site before you rely on it.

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
base = os.environ.get("AGENT", "http://localhost:8080")
want = sys.argv[1] if len(sys.argv) > 1 else None
cursor, n = None, 0
while True:
    q = {"limit": "50"} | ({"cursor": cursor} if cursor else {})
    with urllib.request.urlopen(base + "/v1/sources?" + urllib.parse.urlencode(q), timeout=30) as r:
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
base = os.environ.get("AGENT", "http://localhost:8080")
words, doc = sys.argv[1], sys.argv[2]
req = urllib.request.Request(base + "/v1/search", data=json.dumps({"query": words, "limit": 40}).encode(),
                             headers={"Content-Type": "application/json"})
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

**What stays stored:** the index before and its snapshot, the text in the files of the new index ([path 5](#path-5-gone-from-storage-too)),
and the id, title and checksum of the document in the control records.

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

After a run that was killed, run the same ingest again: it goes on where it stopped.

<a id="refused-before-embedding"></a>
**Refused before embedding.** The ingest looks first for what would make its end refuse, and then stops with
`refused_before_embedding` before it embeds or writes anything. Above the last line of the log
(`$KC -n "$NS" logs job/ingest`) stands one line per reason; it names the document or file, and its `do` says what to change. Correct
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

Every ingest that switches keeps the index before it and a snapshot of that index. Delete them one by one, when no ingest runs.

1. In Check G choose a `RETAINED` line that ends with `disposable`. The newest `RETAINED` one is always protected (`KEEP_N`).
2. Only its snapshots, without an outage: `sh scripts/airgap/generations.sh dispose-snapshots --build-id <uuid>` prints the plan; add
   `--execute` to do it. The index stays as a way back.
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
